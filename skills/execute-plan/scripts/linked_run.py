"""Shared linked-run locking, validation, claim publication, and dispatch helpers."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from acceptance_cli import REV_RE, absolute, archon, require, validate_run_uuid
import artifact_store as astore
import plan_modules as pm
import workflow_config as wc


_UNSET = object()


CONT_DIR_NAME = 'execute-plan-continuations'
JUMP_DIR_NAME = 'execute-plan-jumps'
SWITCH_DIR_NAME = 'execute-plan-switches'
ADOPTION_DIR_NAME = 'execute-plan-adoptions'
CHILD_RUN_LOCK_NAME = 'execute-plan-child-runs.lock'
CHILD_ID_RE = re.compile(r'^[0-9a-f]{16,64}$')
IMMUTABLE_CONT_KEYS = (
    'continuation_id', 'parent_run_id', 'root_run_id', 'target_kind', 'scope',
    'base', 'head', 'prior_limit', 'used_rounds', 'additional_rounds',
    'new_total_budget', 'original_limits', 'has_modules_state',
)
IMMUTABLE_JUMP_KEYS = (
    'jump_id', 'parent_run_id', 'root_run_id', 'target', 'target_kind',
    'target_scope', 'target_stage', 'skipped_modules', 'from_head',
    'original_limits', 'has_modules_state', 'prior_resolved_count',
)
IMMUTABLE_SWITCH_KEYS = (
    'switch_id', 'parent_run_id', 'root_run_id', 'scope', 'resume_mode',
    'first_unfinished_stage', 'head', 'original_limits', 'has_modules_state',
    'requested_route', 'resolved_route',
)
ABANDON_TIMEOUT_SECONDS = 30
COMMIT_INTENT_KEYS = ('partition-commit', 'plan-commit', 'acceptance-commit', 'code-commit', 'jump-commit')
GIT_FAILURE_MARKER = 'inspect git status before continuing:'
_PREPARED_COMMIT_DRIFT_RE = re.compile(
    r'(?:inspect git status before continuing:|'
    r'no longer matches|changed since (?:preparation|approved revision)|'
    r'committed plan changed after review|'
    r'preserved commits modify protected workflow/plan artifacts|'
    r'plan missing or symlinked|jump record does not match|'
    r'partition differs from explicit plan-modules|'
    r'staged (?:review journal|modules file) differs from expected evidence|'
    r'working plan text differs from reviewed Git blob|'
    r'pending (?:clean )?(?:partition|code|plan|jump) [^;\n]*disagrees?|'
    r'accepted decision and pending commit disagree|accepted checkout changed|'
    r'stopped review evidence changed|accepted bytes or mode do not match|'
    r'accepted plan staging changed unexpected index entries|'
    r'cannot apply a plan decision after downstream work|'
    r'decision does not match reviewed HEAD|decision context changed before commit|'
    r'workspace changed outside the plan|'
    r'startup acceptance requires the (?:untouched approved checkout|exact committed plan bytes)|'
    r'working journal differs from prior evidence|staged plan differs from the proposed draft|'
    r'interrupted draft differs from the complete receipt|Git filters would change the accepted bytes|'
    r'unsafe review journal path|review history does not start at the approved revision|'
    r'unexpected commit in plan review history|review round does not match current HEAD|'
    r'invalid pending (?:partition|code|plan|jump) commit|invalid sizing switch|'
    r'HEAD does not match the pending (?:partition|code|plan|jump) commit|'
    r'plan review has not concluded|commit hook changed reviewed contents|'
    r'may have invoked a hook|left isolated implementation branch|'
    r'not on the expected jump branch|Git operation in progress|'
    r'hidden or conflicted index entries|not the run worktree root|'
    r'Git repository override|Restore the matching prepared|'
    r'Prepared (?:partition|plan|plan acceptance|fix|clean review|jump) commit)',
    re.I,
)


def is_prepared_commit_drift_error(node_error):
    """Return True iff node_error reports a driver prepare-validation or git-replay failure."""
    return isinstance(node_error, str) and bool(_PREPARED_COMMIT_DRIFT_RE.search(node_error))


def is_module_review_switch_mode(mode):
    """Return True when a provider switch resumes module review (with or without simplify first)."""
    return mode in ('switch_module_review', 'switch_module_simplify')


def is_continued_module_switch_mode(mode):
    """Return True when a provider switch uses the continued_module_review loop."""
    return mode in ('switch_module_review', 'switch_adoption_evidence', 'switch_module_simplify')


def has_seeded_fix(active):
    """Return True when an adopted active scope carries a fix_report that verify() seeds as fix-receipt."""
    return isinstance(active, dict) and bool(active.get('fix_report')) and not active.get('needs_simplify')
QUOTA_ERROR_RE = re.compile(
    r'\b(quota(?:_|\s+)exhausted|insufficient[_ ]quota|usage[_ ]limit|usage\s+limit|'
    r'subscription[_ ]limit|subscription\s+limit|credit(?:s)?\s+exhausted|'
    r'billing[_ ]limit|out of quota|rate limit.*subscription|exceeded your current quota)\b|'
    r'额度耗尽|配额耗尽|配额用尽|配额|订阅额度',
    re.I,
)


def is_quota_failure(node_error='', *, attention=None, recovery=None, stage_blocker=None, extra_texts=()):
    """Canonical quota-exhaustion classifier shared by run_watch and provider_switch."""
    if isinstance(attention, dict) and attention.get('kind') == 'usage_limit':
        return True
    texts = [node_error] if isinstance(node_error, str) else []
    if isinstance(attention, dict) and isinstance(attention.get('message'), str):
        texts.append(attention['message'])
    if isinstance(recovery, dict):
        if isinstance(recovery.get('reason'), str):
            texts.append(recovery['reason'])
        report = recovery.get('report')
        if isinstance(report, dict):
            ext = report.get('external_review')
            if isinstance(ext, dict):
                if ext.get('failure_class') == 'quota_exhausted':
                    return True
                if isinstance(ext.get('failure_reason'), str):
                    texts.append(ext['failure_reason'])
            for key in ('blockers', 'missing_tasks'):
                vals = report.get(key)
                if isinstance(vals, list):
                    texts.extend(v for v in vals if isinstance(v, str))
    if isinstance(stage_blocker, dict) and stage_blocker.get('status') == 'blocked':
        if isinstance(stage_blocker.get('reason'), str):
            texts.append(stage_blocker['reason'])
    for item in extra_texts:
        if isinstance(item, str) and item.strip():
            texts.append(item)
    combined = '\n'.join(t for t in texts if isinstance(t, str) and t.strip())
    return bool(QUOTA_ERROR_RE.search(combined))


def classify_pending_commit_intent(commit_intents, effective_head, *, worktree_missing=False,
                                   partition_exists=False, jump_exists=False,
                                   blocker_unknown_state=False, acceptance_pending=None):
    """Classify pending write-ahead commit intents ('prepared_replay' | 'hook_or_drift' | None)."""
    head_valid = isinstance(effective_head, str) and bool(REV_RE.fullmatch(effective_head))
    state = None
    for intent_key, (exists, intent) in commit_intents.items():
        if not exists:
            continue
        if not isinstance(intent, dict):
            return 'hook_or_drift'
        parent = intent.get('parent')
        if not isinstance(parent, str) or not REV_RE.fullmatch(parent):
            return 'hook_or_drift'
        if 'prepare' in intent:
            if (not blocker_unknown_state and isinstance(intent.get('prepare'), dict)
                    and head_valid and parent == effective_head):
                state = state or 'prepared_replay'
            else:
                return 'hook_or_drift'
        elif head_valid:
            if parent == effective_head:
                return 'hook_or_drift'
        elif not worktree_missing:
            if intent_key in ('partition-commit', 'plan-commit', 'acceptance-commit') and partition_exists:
                continue
            if intent_key == 'jump-commit' and jump_exists:
                continue
            return 'hook_or_drift'
    if acceptance_pending is not None and not partition_exists:
        acc_exists, acc_doc = acceptance_pending
        if acc_exists:
            ac_exists, _ = commit_intents.get('acceptance-commit', (False, None))
            if not ac_exists:
                ctx = acc_doc.get('context') if isinstance(acc_doc, dict) else None
                acc_head = ctx.get('head') if isinstance(ctx, dict) else None
                if (blocker_unknown_state or not head_valid
                        or not isinstance(acc_head, str) or not REV_RE.fullmatch(acc_head)
                        or acc_head != effective_head):
                    return 'hook_or_drift'
                state = state or 'prepared_replay'
    return state


def check_no_pending_commit_intent(artifacts, head, *, action_label='operation'):
    """Refuse linked-run transitions while the parent has a pending uncommitted journal intent."""
    for intent_key in COMMIT_INTENT_KEYS:
        intent = read_artifact(artifacts, intent_key, required=False)
        if intent is not None:
            require(isinstance(intent, dict), f'invalid parent {intent_key} artifact')
            if classify_pending_commit_intent({intent_key: (True, intent)}, head) is not None:
                raise ValueError(
                    f'parent run has a pending uncommitted {intent_key}; '
                    f'inspect git status and the commit outcome before {action_label}'
                )


def read_inherited_route_context(parent_home, stored_parent=None):
    """Read an active execution route and peer-independence policy to preserve across linked child runs."""
    wf_route = wc.read_pinned_route(parent_home / 'assets')
    route = None
    if wf_route.get('provider') and wf_route.get('model'):
        route = {
            'provider': wf_route['provider'],
            'model': wf_route['model'],
            'effort': wf_route.get('effort'),
        }
    peer_eligibility = None
    route_lineage = None
    if isinstance(stored_parent, dict):
        if stored_parent.get('_kind') == 'switch':
            peer_eligibility = stored_parent.get('peer_eligibility')
            route_lineage = {
                'switch_id': stored_parent.get('switch_id'),
                'old_route': stored_parent.get('old_route'),
                'authorization': stored_parent.get('authorization'),
            }
            if route is None:
                res = stored_parent.get('resolved_route')
                if isinstance(res, dict) and res.get('provider') and res.get('model'):
                    route = {
                        'provider': res['provider'],
                        'model': res['model'],
                        'effort': res.get('effort'),
                    }
        else:
            peer_eligibility = stored_parent.get('inherited_peer_eligibility')
            route_lineage = stored_parent.get('inherited_route_lineage')
            if route is None and isinstance(stored_parent.get('inherited_route'), dict):
                inh = stored_parent['inherited_route']
                if inh.get('provider') and inh.get('model'):
                    route = {
                        'provider': inh['provider'],
                        'model': inh['model'],
                        'effort': inh.get('effort'),
                    }
    return route, peer_eligibility, route_lineage


def verified_adoption_route(gitdir, home, stored_parent):
    """Inherited switches need committed runtime routing and an actual matching event."""
    route, _, lineage = read_inherited_route_context(home, stored_parent)
    switch_id = (lineage or {}).get('switch_id')
    if not switch_id:
        require(not stored_parent or stored_parent.get('_kind') != 'switch', 'missing switch route lineage')
        return route, None
    require(CHILD_ID_RE.fullmatch(switch_id), 'invalid inherited switch ID')
    root = no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / switch_id)
    record = read_json_file(root / 'record.json', label='inherited switch record')
    claim = read_json_file(root / 'claimed-run.json', label='inherited switch intake')
    proof = read_json_file(root / 'proof.json', label='inherited switch routing proof')
    expected = record.get('resolved_route') or {}
    run_id = claim.get('run_id')
    error = 'inherited switch route lacks matching routing proof; inspect it or pass an explicit adoption route'
    require(record.get('switch_id') == switch_id and run_id == proof.get('child_run_id')
            and bool(run_id) and route is not None and all(expected.get(k) == v for k, v in route.items()), error)
    if proof.get('verified') is not True:
        proof = _refresh_route_proof(root, switch_id, claim, route)
    observed = proof.get('observed_route') or {}
    require(proof.get('verified') is True and all(v is None or observed.get(k) == v for k, v in route.items()), error)
    # Bind only stable routing evidence, not a mutable status or log count.
    return route, {'child_run_id': run_id, 'switch_id': switch_id, 'observed_route': observed}


def _refresh_route_proof(root, switch_id, claim, route):
    """A detached switch may log its first matching event after returning."""
    from provider_routing import evaluate_run_routing, fetch_workflow_logs
    run_id = claim['run_id']
    child = archon('workflow', 'get', run_id, '--verbose')
    metadata = child.get('metadata') or {}
    inputs = metadata.get('inputs') or {}
    source = metadata.get('workflow_source') or {}
    runtime = root / 'runtime'
    require(child.get('id') == run_id and child.get('workflow_name') == 'execute-plan'
            and child.get('working_path') == claim.get('workspace') and inputs.get('switch') == switch_id
            and inputs.get('home') == str(runtime) and source.get('origin') == str(runtime / 'assets'),
            'cannot prove the exact inherited switch child')
    return evaluate_run_routing(child, fetch_workflow_logs(run_id), route)

def inherited_route_fields(source):
    """Return optional inherited route/peer fields to persist in linked records and artifacts."""
    if not isinstance(source, dict) or source.get('inherited_route') is None:
        return {}
    return {
        'inherited_route': source['inherited_route'],
        'inherited_peer_eligibility': source.get('inherited_peer_eligibility'),
        'inherited_route_lineage': source.get('inherited_route_lineage'),
    }


def no_symlink_components(root, rel):
    cur = root
    for part in rel.parts:
        cur = cur / part
        require(not cur.is_symlink(), f'symlinked path not allowed: {cur}')
    return cur


def read_json_file(path, *, required=True, label='artifact'):
    require(not path.is_symlink(), f'symlinked {label}: {path}')
    if not path.exists():
        require(not required, f'missing {label}: {path.name}')
        return None
    require(path.is_file(), f'non-regular {label}: {path}')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f'invalid {label} {path.name}: {exc}') from exc


def read_artifact(artifacts, key, *, required=True):
    return astore.load_typed(artifacts, key, required=required)


def publish_seeded_child(
    d,
    *,
    pre_partition_writes=(),
    prepare_fn=None,
    post_prepare_writes=(),
    partition=None,
    terminal_key,
    terminal_doc,
):
    """Publish linked child-run artifacts in canonical crash-safe order: downstream -> partition -> terminal marker."""
    for key, value in pre_partition_writes:
        d.store(key, value)
    if prepare_fn is not None:
        prepare_fn()
    for key, value in post_prepare_writes:
        d.store(key, value)
    if partition is not None:
        d.store('partition', partition)
    d.store(terminal_key, terminal_doc)


@contextmanager
def child_run_lock(d, gitdir, dir_name=None):
    """Serialize all linked child-run operations (jump and continue-review) on one shared worktree lock."""
    lock_path = no_symlink_components(gitdir, Path(CHILD_RUN_LOCK_NAME))
    with d.exclusive_file_lock(lock_path, 'a+b'):
        if dir_name is not None:
            root = no_symlink_components(gitdir, Path(dir_name))
            root.mkdir(parents=True, exist_ok=True)
            yield root
        else:
            yield gitdir


def parent_claim_path(gitdir, dir_name, parent_run_id):
    by_parent = no_symlink_components(gitdir, Path(dir_name) / 'by-parent')
    return by_parent / f'{parent_run_id}.json'


def retired_switch_dir(gitdir, switch_id):
    require(isinstance(switch_id, str) and CHILD_ID_RE.fullmatch(switch_id), 'invalid provider switch claim')
    return no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / f'{switch_id}.retired')


def retired_switch_claim(gitdir, claim):
    """Only an exact, atomically retired switch can stop blocking its parent."""
    sid = claim.get('switch_id') if isinstance(claim, dict) else None
    if not isinstance(sid, str) or not CHILD_ID_RE.fullmatch(sid):
        return None
    retired = retired_switch_dir(gitdir, sid)
    return retired if read_json_file(retired / 'rollback.json', required=False) == claim else None


def pending_adoption_retry(gitdir, parent_run_id):
    """Expose the existing dispatch without disclosing its token or changing it."""
    try:
        validate_run_uuid(parent_run_id if isinstance(parent_run_id, str) else '')
    except ValueError:
        return None
    path = parent_claim_path(gitdir, SWITCH_DIR_NAME, parent_run_id)
    claim = read_json_file(path, required=False, label='provider switch claim')
    if not isinstance(claim, dict) or retired_switch_claim(gitdir, claim) is not None:
        return None
    sid = claim.get('switch_id')
    if not isinstance(sid, str) or not CHILD_ID_RE.fullmatch(sid):
        return None
    switch_dir = no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / sid)
    record = read_json_file(switch_dir / 'record.json', required=False, label='provider switch record')
    if not (isinstance(record, dict) and record.get('parent_run_id') == parent_run_id
            and record.get('switch_id') == sid and record.get('token') == claim.get('token')
            and (record.get('adoption_resume') or {}).get('receipt_retry')):
        return None
    intake = read_json_file(switch_dir / 'claimed-run.json', required=False, label='retry intake claim')
    child = intake.get('run_id') if isinstance(intake, dict) else None
    try:
        child = validate_run_uuid(child if isinstance(child, str) else '')
    except ValueError:
        child = None
    return {'switch_id': sid, 'child_run_id': child if child != parent_run_id else None}


def require_unclaimed(gitdir, parent_run_id, *, ignore_switch_id=None):
    for dir_name, kind_label, id_key, child_noun in (
        (JUMP_DIR_NAME, 'stage jump', 'jump_id', 'child run'),
        (CONT_DIR_NAME, 'continuation', 'continuation_id', 'continuation run'),
        (SWITCH_DIR_NAME, 'provider switch', 'switch_id', 'switched run'),
        (ADOPTION_DIR_NAME, 'progress adoption', 'adoption_id', 'adopted run'),
    ):
        claim = parent_claim_path(gitdir, dir_name, parent_run_id)
        if claim.exists() or claim.is_symlink():
            existing = read_json_file(claim, required=True, label=f'{kind_label} claim')
            cid = existing.get(id_key, 'unknown') if isinstance(existing, dict) else 'unknown'
            if dir_name == SWITCH_DIR_NAME and (cid == ignore_switch_id and ignore_switch_id is not None
                                                 or retired_switch_claim(gitdir, existing) is not None):
                continue
            raise ValueError(
                f'run {parent_run_id} already has a {kind_label} ({cid}); inspect that {child_noun} instead'
            )


def _clean_actor(raw, flag):
    require(isinstance(raw, str), f'{flag} must be a string')
    require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in raw),
            f'{flag} cannot contain control characters or newlines')
    return pm.collapse(raw)


def jump_actors(args):
    """Validate linked-transition attribution: direct human (omitted or --authorized-by alone) or distinct on-behalf pair."""
    auth, exec_by = args.authorized_by, args.executed_by
    if auth is None and exec_by is None:
        args.authorized_by = 'direct-human'
        args.executed_by = 'direct-human'
        args.execution = 'direct-human'
        return
    if auth is not None and exec_by is None:
        clean_auth = _clean_actor(auth, '--authorized-by')
        require(clean_auth and clean_auth != 'direct-human',
                '--authorized-by must be a nonempty human name (omit it for anonymous direct-human)')
        args.authorized_by = clean_auth
        args.executed_by = clean_auth
        args.execution = 'direct-human'
        return
    if auth is None and exec_by is not None:
        raise ValueError('--executed-by requires --authorized-by HUMAN')
    clean_auth = _clean_actor(auth, '--authorized-by')
    clean_exec = _clean_actor(exec_by, '--executed-by')
    require(clean_auth and clean_exec and clean_auth != clean_exec
            and 'direct-human' not in (clean_auth, clean_exec),
            'on-behalf execution requires distinct --authorized-by HUMAN and --executed-by AGENT')
    args.authorized_by = clean_auth
    args.executed_by = clean_exec
    args.execution = 'on-behalf'


def publish_claim(claim_path, claim_bytes, *, already_claimed_message):
    """Atomically create a parent-run claim without leaving a truncated file on crash."""
    with tempfile.TemporaryDirectory(dir=claim_path.parent) as tmp:
        pending = Path(tmp) / 'claim.json'
        pending.write_bytes(claim_bytes)
        try:
            os.link(pending, claim_path)
        except FileExistsError:
            raise ValueError(already_claimed_message) from None


def existing_run_branch(d, plan, rev):
    """The adopted branch remains the same when that run starts a linked child."""
    expected = d.branch(plan, rev)
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    path = gitdir / 'execute-plan-adoption.json'
    if not (path.exists() or path.is_symlink()):
        return expected
    from adoption_launch import branch_for, inspect_record
    record = inspect_record(gitdir)
    require(isinstance(record, dict), 'missing adoption launch record')
    require(record.get('plan') == str(plan) and record.get('rev') == rev and record.get('gitdir') == str(gitdir),
            'adoption launch record differs from the approved branch')
    require(record.get('branch') == branch_for(d, plan, rev, record.get('id')),
            'adoption launch record contains the wrong branch')
    return record['branch']


def resolve_parent_runtime(gitdir, inputs, source):
    cont_id = inputs.get('continuation')
    jump_id = inputs.get('jump')
    switch_id = inputs.get('switch')
    adopt_id = inputs.get('adoption')
    require(sum(x is not None for x in (cont_id, jump_id, switch_id, adopt_id)) <= 1,
            'parent run cannot combine continuation, jump, and switch inputs')
    if cont_id is not None:
        require(isinstance(cont_id, str) and bool(CHILD_ID_RE.fullmatch(cont_id)),
                'invalid parent continuation identifier')
        rel = Path(CONT_DIR_NAME) / cont_id / 'runtime'
        expected_home = no_symlink_components(gitdir, rel)
        parent_kind, parent_child_id = 'continuation', cont_id
    elif jump_id is not None:
        require(isinstance(jump_id, str) and bool(CHILD_ID_RE.fullmatch(jump_id)),
                'invalid parent jump identifier')
        rel = Path(JUMP_DIR_NAME) / jump_id / 'runtime'
        expected_home = no_symlink_components(gitdir, rel)
        parent_kind, parent_child_id = 'jump', jump_id
    elif switch_id is not None:
        require(isinstance(switch_id, str) and bool(CHILD_ID_RE.fullmatch(switch_id)),
                'invalid parent switch identifier')
        rel = Path(SWITCH_DIR_NAME) / switch_id / 'runtime'
        expected_home = no_symlink_components(gitdir, rel)
        parent_kind, parent_child_id = 'switch', switch_id
    else:
        expected_home = no_symlink_components(gitdir, Path('execute-plan-runtime'))
        if adopt_id is None:
            parent_kind, parent_child_id = 'original', None
        else:
            require(isinstance(adopt_id, str) and bool(CHILD_ID_RE.fullmatch(adopt_id)), 'invalid parent adoption identifier')
            parent_kind, parent_child_id = 'adoption', adopt_id
    home = absolute(inputs['home'])
    origin = absolute(source['origin'])
    require(home == expected_home and origin == expected_home / 'assets',
            'run was not dispatched from a pinned runtime in this worktree')
    require((home / 'scripts' / 'execute_plan.py').is_file(), 'pinned parent runtime is incomplete')
    return home, parent_kind, parent_child_id


def validate_limits_dict(limits, *, label='parent run metadata'):
    require(isinstance(limits, dict) and set(limits) == set(wc.LOOP_SECTIONS)
            and all(wc.valid_limit(limits[k]) for k in wc.LOOP_SECTIONS),
            f'invalid original review limits in {label}')


def validate_parent_chain(gitdir, parent_home, artifacts, parent_kind, parent_child_id, run_id):
    """Cross-verify parent continuation/jump/switch artifact against its private stored record."""
    parent_cont = read_artifact(artifacts, 'continuation', required=False)
    parent_jump = read_artifact(artifacts, 'jump', required=False)
    parent_switch = read_artifact(artifacts, 'switch', required=False)
    if parent_kind == 'original':
        require(parent_cont is None and parent_jump is None and parent_switch is None,
                'unexpected continuation, jump, or switch artifact on non-linked run')
        original_limits = {
            'plan_review': wc.read_pinned_limit(parent_home / 'assets', 'review_plan'),
            'code_review': wc.read_pinned_limit(parent_home / 'assets', 'review_code'),
            'final_review': wc.read_pinned_limit(parent_home / 'assets', 'final_review'),
        }
        return run_id, original_limits, None

    if parent_kind == 'adoption':
        marker = read_artifact(artifacts, 'adoption', required=True)
        from adoption_launch import inspect_record, _proofs
        record = inspect_record(gitdir)
        require(not any((parent_cont, parent_jump, parent_switch)) and isinstance(marker, dict)
                and isinstance(record, dict) and record.get('id') == marker.get('id') == parent_child_id
                and _proofs(record) == run_id
                and marker.get('active') == record['context'].get('active')
                and marker.get('require_independent_peer') == record['context'].get('require_independent_peer'),
                'parent adoption artifact mismatch')
        active = record['context'].get('active') or {}
        original_limits = record['context']['original_limits']
        validate_limits_dict(original_limits, label='adoption metadata')
        return run_id, original_limits, {
            '_kind': 'adoption', 'target_kind': 'final' if active.get('scope') == 'final-plan' else 'module',
            'scope': active.get('scope'), 'first_stage': active.get('first_stage'),
            'used_rounds': active.get('used_rounds', 0),
            'prior_resolved_count': len(record['context']['completed']) + len(record['context']['skipped']),
            'inherited_peer_eligibility': {'require_independent_peer': marker.get('require_independent_peer', False)},
        }

    if parent_kind == 'continuation':
        artifact = parent_cont
        other_artifacts = [('jump', parent_jump), ('switch', parent_switch)]
        dir_name, id_key, immutable_keys = CONT_DIR_NAME, 'continuation_id', IMMUTABLE_CONT_KEYS
    elif parent_kind == 'jump':
        artifact = parent_jump
        other_artifacts = [('continuation', parent_cont), ('switch', parent_switch)]
        dir_name, id_key, immutable_keys = JUMP_DIR_NAME, 'jump_id', IMMUTABLE_JUMP_KEYS
    elif parent_kind == 'switch':
        artifact = parent_switch
        other_artifacts = [('continuation', parent_cont), ('jump', parent_jump)]
        dir_name, id_key, immutable_keys = SWITCH_DIR_NAME, 'switch_id', IMMUTABLE_SWITCH_KEYS
    else:
        raise ValueError(f'unknown parent kind: {parent_kind}')

    for other_kind, other_artifact in other_artifacts:
        require(other_artifact is None, f'unexpected {other_kind} artifact on {parent_kind} run')
    require(isinstance(artifact, dict) and artifact.get(id_key) == parent_child_id,
            f'parent {parent_kind} artifact mismatch')
    stored = read_json_file(
        no_symlink_components(gitdir, Path(dir_name) / parent_child_id / 'record.json'),
        required=True, label=f'parent {parent_kind} record',
    )
    require(isinstance(stored, dict), f'invalid stored parent {parent_kind} record')
    for key in immutable_keys:
        require(key in stored and artifact.get(key) == stored[key],
                f'parent {parent_kind} {key} disagrees with stored {parent_kind} record')
    if parent_kind == 'switch' and (checkpoint := stored.get('adoption_resume')) is not None:
        require(read_artifact(artifacts, 'adoption') == checkpoint['marker']
                and read_artifact(artifacts, 'adoption-commit') == checkpoint['intent'],
                'switched adoption checkpoint disagrees with lineage')
        from verification_evidence import adoption_retry_diagnostics
        expected = adoption_retry_diagnostics(checkpoint.get('receipt_retry'))
        require(read_artifact(artifacts, 'adoption-evidence-retry', required=False) == expected,
                'switched adoption evidence retry differs from lineage')
    validate_limits_dict(stored['original_limits'], label=f'{parent_kind} metadata')
    if parent_kind == 'continuation':
        require(type(stored['used_rounds']) is int and stored['used_rounds'] >= 1
                and wc.valid_limit(stored['additional_rounds'])
                and stored['new_total_budget'] == stored['used_rounds'] + stored['additional_rounds'],
                'invalid round accounting in stored parent continuation record')
        require(isinstance(stored.get('completed'), dict),
                'invalid completed map in stored parent continuation record')
    return stored['root_run_id'], dict(stored['original_limits']), {'_kind': parent_kind, **stored}


def canonical_plan_matches(plan, reviewed_sha, head, *, action_label='operation'):
    reviewed_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{reviewed_sha}:{plan}'])
    head_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{head}:{plan}'])
    require(head_blob == reviewed_blob, f'committed plan changed after review; {action_label} refused')
    draft = plan.read_bytes()
    require(draft == reviewed_blob or (b'\r' not in reviewed_blob and draft == reviewed_blob.replace(b'\n', b'\r\n')),
            'working plan text differs from reviewed Git blob; inspect the checkout')


def validate_skipped_entry(scope, entry):
    """Validate one skipped_by_human entry consistently across jump, continuation, and driver."""
    require(isinstance(entry, dict)
            and entry.get('status') == pm.SKIPPED_STATUS
            and isinstance(entry.get('jump_commit'), str) and bool(REV_RE.fullmatch(entry['jump_commit']))
            and isinstance(entry.get('from_head'), str) and bool(REV_RE.fullmatch(entry['from_head'])),
            f'invalid {pm.SKIPPED_STATUS} entry for {scope}')
    return entry['jump_commit']


def resolve_ordered_modules(scopes, completed, skipped, *, validate_completed_shas=False):
    """Return ordered scope -> boundary SHA map for a contiguous partition prefix of completed/skipped modules."""
    require(isinstance(completed, dict), 'invalid parent completed map')
    require(isinstance(skipped, dict), 'invalid parent skipped map')
    require(not (set(completed) & set(skipped)),
            'module cannot be both completed and skipped_by_human')
    resolved = {}
    for scope in scopes:
        if scope in completed:
            done_sha = completed[scope]
            if validate_completed_shas:
                require(isinstance(done_sha, str) and bool(REV_RE.fullmatch(done_sha)),
                        f'invalid completed commit for {scope}')
            resolved[scope] = done_sha
        elif scope in skipped:
            resolved[scope] = validate_skipped_entry(scope, skipped[scope])
        else:
            break
    require(len(resolved) == len(completed) + len(skipped),
            'completed and skipped modules do not form a contiguous partition prefix')
    return resolved


def validate_partition_and_progress(d, rev, partition, completed, skipped, head):
    require(isinstance(partition, dict) and isinstance(partition.get('reviewed_sha'), str)
            and bool(REV_RE.fullmatch(partition['reviewed_sha'])),
            'invalid parent partition metadata')
    groups = partition.get('modules')
    require(isinstance(groups, list) and 1 <= len(groups) <= 32, 'invalid parent partition modules')
    scopes = []
    for group in groups:
        require(isinstance(group, dict)
                and isinstance(group.get('refs'), list) and group['refs']
                and all(isinstance(r, str) and r.strip() for r in group['refs'])
                and all(isinstance(group.get(k), str) and group[k].strip() for k in ('reason', 'acceptance')),
                'invalid module entry in parent partition')
        scopes.append(','.join(group['refs']))
    require(len(set(scopes)) == len(scopes), 'duplicate module scopes in parent partition')

    reviewed_sha = partition['reviewed_sha']
    d.git('merge-base', '--is-ancestor', rev, reviewed_sha)
    if 'partition_sha' in partition:
        p_sha = partition['partition_sha']
        require(isinstance(p_sha, str) and bool(REV_RE.fullmatch(p_sha)),
                'invalid partition_sha in parent partition')
        p_meta = d.git('show', '--no-show-signature', '-s', '--format=%P%n%s', p_sha).splitlines()
        legacy = p_meta == [reviewed_sha, pm.PARTITION_SUBJECT]
        adopted = ('historical_base' in partition and len(p_meta) == 2 and p_meta[0] == reviewed_sha
                   and re.fullmatch(r'execute-plan: adopt prior run progress [0-9a-f]{24}', p_meta[1]))
        require(legacy or adopted, 'parent partition_sha does not match the recorded partition commit')
    base_sha = d.partition_base(partition)
    if 'historical_base' in partition:
        require('partition_sha' in partition and isinstance(partition['historical_base'], str)
                and REV_RE.fullmatch(partition['historical_base']), 'invalid historical partition base')
        base_sha = partition['historical_base']
        d.git('merge-base', '--is-ancestor', base_sha, p_sha)
    d.git('merge-base', '--is-ancestor', base_sha, head)

    resolved = resolve_ordered_modules(scopes, completed, skipped, validate_completed_shas=True)
    prev_sha = base_sha
    for boundary_sha in resolved.values():
        d.git('merge-base', '--is-ancestor', prev_sha, boundary_sha)
        d.git('merge-base', '--is-ancestor', boundary_sha, head)
        prev_sha = boundary_sha

    return groups, scopes, resolved, base_sha


def validate_modules_state(artifacts, plan, rev, partition, groups, scopes, completed, skipped, head):
    modules_state = read_artifact(artifacts, 'modules-state', required=False)
    _, modules_path = wc.plan_journal_paths(plan)
    require(not modules_path.is_symlink(), 'symlinked modules status file')
    if modules_state is None:
        require(not modules_path.exists(),
                'missing execute-plan-modules-state.json while modules status file exists')
        return None, False

    require(isinstance(modules_state, dict) and modules_path.is_file(),
            'missing or invalid committed modules status state')
    require(modules_state.get('plan_name') == plan.name
            and modules_state.get('approved_sha') == rev
            and modules_state.get('reviewed_sha') == partition['reviewed_sha'],
            'modules status state disagrees with approved plan or reviewed commit')
    state_mods = modules_state.get('modules')
    require(isinstance(state_mods, list) and len(state_mods) == len(groups),
            'modules status state disagrees with partition modules')
    for mod, scope in zip(state_mods, scopes):
        require(isinstance(mod, dict) and mod.get('scope') == scope,
                'modules status state scope order disagrees with partition')
        if scope in completed:
            require(mod.get('status') == 'completed' and isinstance(mod.get('reviewed_sha'), str),
                    f'modules status state disagrees with completed module {scope}')
        elif scope in skipped:
            require(mod.get('status') == pm.SKIPPED_STATUS
                    and mod.get('reviewed_sha') is None
                    and mod.get('verification') is None
                    and isinstance(mod.get('skip'), dict),
                    f'modules status state disagrees with {pm.SKIPPED_STATUS} module {scope}')
        else:
            require(mod.get('status') == 'pending',
                    f'modules status state marks unfinished module {scope} as {mod.get("status")!r}')
    whole = modules_state.get('whole_plan')
    require(isinstance(whole, dict) and whole.get('status') == 'pending',
            'modules status state already marks whole-plan acceptance as passed')

    prior_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{head}:{modules_path}'])
    expected_prior = pm.render_with_prior(modules_state, prior_blob,
                                          'committed modules file differs from recorded run state')
    require(prior_blob == expected_prior, 'committed modules file differs from recorded run state')
    return modules_state, True


def _git_blob_oid(treeish, path_str):
    entry = subprocess.check_output(
        ['git', '--literal-pathspecs', 'ls-tree', '-z', treeish, '--', path_str]
    ).rstrip(b'\0')
    if not entry:
        return None
    header = entry.split(b'\t', 1)[0].decode('ascii')
    mode, obj_type, oid = header.split(' ', 2)
    require(obj_type == 'blob' and mode in ('100644', '100755'),
            f'protected journal path {path_str} is not a regular file in {treeish}')
    return oid


def _find_committed_findings_tree(d, code_commit, active_scope, current_base, head, *, min_parent=None, scope_base=None):
    """Return code_commit['tree'] iff code_commit is a completed driver findings commit in current_base..head."""
    if not active_scope or not isinstance(code_commit, dict):
        return None
    expected_scope_base = current_base if scope_base is None else scope_base
    subject = f'code review ({active_scope}): apply findings'
    if (code_commit.get('result') != 'again'
            or 'prepare' in code_commit
            or (code_commit.get('scope'), code_commit.get('base')) != (active_scope, expected_scope_base)
            or code_commit.get('subject') != subject):
        return None
    parent = code_commit.get('parent')
    tree = code_commit.get('tree')
    if not (isinstance(parent, str) and REV_RE.fullmatch(parent)
            and isinstance(tree, str) and REV_RE.fullmatch(tree)):
        return None
    floor = min_parent or current_base
    if subprocess.run(['git', 'merge-base', '--is-ancestor', floor, parent], capture_output=True).returncode != 0:
        return None
    if subprocess.run(['git', 'merge-base', '--is-ancestor', parent, head], capture_output=True).returncode != 0:
        return None
    for line in d.git('rev-list', '--format=%P%x00%T%x00%s', f'{parent}..{head}').split('\n'):
        if not line or line.startswith('commit '):
            continue
        if line.split('\0', 2) == [parent, tree, subject]:
            return tree
    return None


def adoption_journal_base(d, partition, current_base, head):
    """Adoption can append the journals after the retained module's historical base."""
    if 'historical_base' not in partition:
        return current_base
    audit = partition['partition_sha']
    if subprocess.run(['git', 'merge-base', '--is-ancestor', audit, current_base],
                      capture_output=True).returncode == 0:
        return current_base
    require_approved_ancestor(d, current_base, audit)
    require_approved_ancestor(d, audit, head)
    return audit


def trusted_code_log_blob(d, artifacts, plan, active_scope, current_base, head, *, stored_parent=None,
                          scope_base=None, journal_base=None):
    """Determine the trusted driver-authored blob OID (or None) for <name>-code-review.md in current_base..head."""
    code_log = str(wc.plan_journal_paths(plan)[0])
    expected_scope_base = current_base if scope_base is None else scope_base
    baseline_treeish = journal_base or current_base
    if (active_scope
            and isinstance(stored_parent, dict)
            and (
                (stored_parent.get('_kind') == 'continuation'
                 and stored_parent.get('target_kind') in ('module', 'final')
                 and stored_parent.get('scope') == active_scope
                 and stored_parent.get('base') == expected_scope_base)
                or (stored_parent.get('_kind') == 'switch'
                    and stored_parent.get('active_scope') == active_scope
                    and stored_parent.get('base') == expected_scope_base)
            )):
        cont_head = stored_parent.get('head')
        if (isinstance(cont_head, str) and REV_RE.fullmatch(cont_head)
                and subprocess.run(['git', 'merge-base', '--is-ancestor', baseline_treeish, cont_head],
                                   capture_output=True).returncode == 0
                and subprocess.run(['git', 'merge-base', '--is-ancestor', cont_head, head],
                                   capture_output=True).returncode == 0):
            baseline_treeish = cont_head

    code_commit = read_artifact(artifacts, 'code-commit', required=False)
    findings_tree = _find_committed_findings_tree(
        d, code_commit, active_scope, current_base, head,
        min_parent=baseline_treeish, scope_base=expected_scope_base,
    )
    if findings_tree is not None:
        baseline_treeish = findings_tree
    return _git_blob_oid(baseline_treeish, code_log)


def require_approved_ancestor(d, rev, head):
    """Verify HEAD is descended from the approved revision."""
    try:
        d.git('merge-base', '--is-ancestor', rev, head)
    except subprocess.CalledProcessError as exc:
        raise ValueError(
            f'HEAD {str(head)[:12]} is not a descendant of approved revision {str(rev)[:12]}; inspect the checkout'
        ) from exc


def require_config_unchanged(d, rev, head):
    """Verify committed and working execute-plan config match the approved revision."""
    trusted_cfg = d.committed_config(rev)
    require(d.committed_config(head) == trusted_cfg and d.config() == trusted_cfg,
            f'{d.CONFIG} changed since approved revision {rev[:12]}; inspect the checkout')
    return trusted_cfg


def validate_preserved_commits_and_config(d, plan, rev, part_base, current_base, head, *,
                                          expected_code_log_blob=_UNSET, journal_base=None, adoption=False):
    """Verify committed/working config integrity and reject protected-path edits in preserved commits."""
    trusted_cfg = require_config_unchanged(d, rev, head)
    extra_globs = wc.protected_globs(trusted_cfg, d.CONFIG)

    plan_prefix = wc.plan_prefix(plan)
    code_log_path, mod_log_path = wc.plan_journal_paths(plan)
    code_log, mod_log = str(code_log_path), str(mod_log_path)
    allowed_prior_journals = {code_log, mod_log}

    protected_base = rev if adoption else part_base
    committed_paths = d.git_paths(*d.TREE_PATHS, protected_base, head)
    if not adoption and current_base and current_base != part_base:
        committed_paths |= d.git_paths(*d.TREE_PATHS, current_base, head)
    protected_hits = sorted(
        p for p in committed_paths
        if p not in allowed_prior_journals and wc.is_protected_path(p, plan_prefix, extra_globs, ce_config=d.CE_CONFIG)
    )
    require(not protected_hits,
            f'preserved commits modify protected workflow/plan artifacts: {", ".join(protected_hits)}')

    # Journal paths may legitimately differ across part_base..current_base (prior driver commits),
    # but in current_base..head mod_log must remain untouched and code_log must match its trusted baseline.
    journal_base = journal_base or current_base
    require(_git_blob_oid(head, mod_log) == _git_blob_oid(journal_base, mod_log),
            f'preserved commits modify protected workflow/plan artifacts: {mod_log}')
    expected_code_blob = (
        _git_blob_oid(journal_base, code_log)
        if expected_code_log_blob is _UNSET
        else expected_code_log_blob
    )
    require(_git_blob_oid(head, code_log) == expected_code_blob,
            f'preserved commits modify protected workflow/plan artifacts: {code_log}')


def stage_and_claim_child_run(
    d,
    *,
    root,
    gitdir,
    dir_name,
    kind_label,
    id_seed,
    render_limits,
    extra_nodes,
    route,
    parent_run_id,
    build_record_fn,
    build_claim_fn,
    already_claimed_message,
    env,
    run_fn,
    ensure_ascii=False,
):
    """Stage a pinned runtime, write record.json, rename into dir_name/<child_id>, and atomically publish the parent claim."""
    child_id = hashlib.sha256(id_seed.encode('utf-8')).hexdigest()[:24]
    child_dir = no_symlink_components(gitdir, Path(dir_name) / child_id)
    require(not child_dir.exists(), f'{kind_label} {child_id} already exists')

    with tempfile.TemporaryDirectory(dir=root) as tmp:
        staged_dir = Path(tmp) / 'staged'
        staged_dir.mkdir()
        wc.build_pinned_runtime(
            d.HOME, d.TEMPLATES, d.WORKFLOWS, staged_dir / 'runtime', render_limits,
            extra_nodes=extra_nodes, route=route, rewrite=True, env=env, run_fn=run_fn,
        )

        created_at = datetime.now(timezone.utc).isoformat()
        record = build_record_fn(child_id, created_at)
        (staged_dir / 'record.json').write_text(
            json.dumps(record, indent=2, ensure_ascii=ensure_ascii),
            encoding='utf-8',
        )

        claim_dir = no_symlink_components(gitdir, Path(dir_name) / 'by-parent')
        claim_dir.mkdir(parents=True, exist_ok=True)
        claim_path = claim_dir / f'{parent_run_id}.json'
        claim_bytes = json.dumps(build_claim_fn(child_id, created_at)).encode('utf-8')

        staged_dir.rename(child_dir)
        try:
            publish_claim(claim_path, claim_bytes, already_claimed_message=already_claimed_message)
        except BaseException:
            shutil.rmtree(child_dir, ignore_errors=True)
            raise
    return child_id, child_dir, claim_path


def stage_and_dispatch_child_run(
    d,
    *,
    dir_name,
    kind_label,
    input_key,
    inspect_fn,
    expected_context,
    context_mismatch_message,
    id_seed_fn,
    limits_fn,
    build_record_fn,
    build_claim_fn,
    already_claimed_message,
    summary_fn,
    abandon_run_id_fn=None,
    route_fn=None,
    ensure_ascii=False,
    run_fn=None,
):
    """Pre-check, acquire shared lock, stage pinned runtime, publish claim, and launch linked Archon run."""
    run_fn = subprocess.run if run_fn is None else run_fn
    pre_ctx, pre_state = inspect_fn()
    if expected_context is not None:
        require(pre_ctx['token'] == expected_context, context_mismatch_message)

    gitdir = pre_state['gitdir']
    with child_run_lock(d, gitdir, dir_name) as root:
        ctx, state = inspect_fn()
        if expected_context is not None:
            require(ctx['token'] == expected_context, context_mismatch_message)

        env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}
        render_limits, extra_nodes = limits_fn(ctx)
        child_route = route_fn(ctx, state) if route_fn is not None else None
        child_id, child_dir, claim_path = stage_and_claim_child_run(
            d,
            root=root,
            gitdir=gitdir,
            dir_name=dir_name,
            kind_label=kind_label,
            id_seed=id_seed_fn(ctx),
            render_limits=render_limits,
            extra_nodes=extra_nodes,
            route=child_route,
            parent_run_id=ctx['run_id'],
            build_record_fn=lambda cid, created_at: build_record_fn(cid, ctx, state, created_at),
            build_claim_fn=lambda cid, created_at: build_claim_fn(cid, ctx, created_at),
            already_claimed_message=already_claimed_message,
            env=env,
            run_fn=run_fn,
            ensure_ascii=ensure_ascii,
        )

        runtime = child_dir / 'runtime'
        runs_dir = state['runs_dir']
        before_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()

    def _rollback_claim(*, verify_unclaimed=False):
        with child_run_lock(d, gitdir):
            if verify_unclaimed and (child_dir / 'claimed-run.json').exists():
                return
            claim_path.unlink(missing_ok=True)
            shutil.rmtree(child_dir, ignore_errors=True)

    try:
        print(summary_fn(child_id, ctx, runtime), flush=True)

        abandon_run_id = abandon_run_id_fn(ctx) if abandon_run_id_fn is not None else None
        if abandon_run_id:
            run_fn(
                ['archon', 'workflow', 'abandon', abandon_run_id],
                check=True, env=env, timeout=ABANDON_TIMEOUT_SECONDS,
            )
    except BaseException:
        _rollback_claim()
        raise

    try:
        run_fn(
            ['archon', 'workflow', 'run', 'execute-plan',
             '--project', state['project_id'],
             '--cwd', str(state['cwd']),
             '--no-worktree',
             '--workflow-source', str(runtime / 'assets'),
             '--input', f"plan={ctx['plan']}",
             '--input', f"rev={ctx['rev']}",
             '--input', f'home={runtime}',
             '--input', f'{input_key}={child_id}'],
            check=True, env=env,
        )
    except OSError:
        _rollback_claim()
        raise
    except BaseException:
        claimed = (child_dir / 'claimed-run.json').exists()
        after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
        if not claimed and after_runs <= before_runs:
            _rollback_claim(verify_unclaimed=True)
        raise
    return None
