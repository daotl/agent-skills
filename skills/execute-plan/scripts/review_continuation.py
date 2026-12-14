"""Explicit continuation after code_review or final_review exhausts max_iterations."""
import argparse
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

from acceptance_cli import (
    GIT_OVERRIDES,
    REV_RE,
    absolute,
    actors,
    archon,
    decision_options,
    require,
    resolve_failed_run,
    validate_run_uuid,
)
from journal_commit import verify_committed_intent
from plan_acceptance import run_identity, validate_git
import plan_modules as pm
import workflow_config as wc


CONT_DIR_NAME = 'execute-plan-continuations'
JUMP_DIR_NAME = 'execute-plan-jumps'
_CONT_ID_RE = re.compile(r'^[0-9a-f]{16,64}$')
_POS_INT_RE = re.compile(r'^[1-9][0-9]*$')
_OUTER_ITER_RE = re.compile(r'at iteration ([1-9][0-9]*)\b')
_IMMUTABLE_PARENT_KEYS = (
    'continuation_id', 'parent_run_id', 'root_run_id', 'target_kind', 'scope',
    'base', 'head', 'prior_limit', 'used_rounds', 'additional_rounds',
    'new_total_budget', 'original_limits', 'has_modules_state',
)
_IMMUTABLE_JUMP_KEYS = (
    'jump_id', 'parent_run_id', 'root_run_id', 'target', 'target_kind',
    'target_scope', 'target_stage', 'skipped_modules', 'from_head',
    'original_limits', 'has_modules_state', 'prior_resolved_count',
)


def parse_add_rounds(raw):
    require(isinstance(raw, str) and bool(_POS_INT_RE.fullmatch(raw)),
            '--add-rounds must be a positive integer')
    value = int(raw)
    require(wc.valid_limit(value),
            f'--add-rounds must be an integer between 1 and {wc.MAX_SAFE_ITERATIONS}')
    return value


def arguments(command, argv):
    description = (
        'Run from the exact stopped execute-plan worktree root. '
        + ('Inspect continuation eligibility and issue a binding context token (read-only).'
           if command == 'continue-review-context'
           else 'Authorize and launch a linked continuation run with additional review rounds.')
    )
    parser = argparse.ArgumentParser(
        prog=f'execute_plan.py {command}',
        allow_abbrev=False,
        description=description,
    )
    parser.add_argument('--run', required=True, help='full canonical Archon workflow run UUID')
    parser.add_argument('--add-rounds', required=True, help='positive integer number of additional review rounds')
    if command == 'continue-review':
        parser.add_argument('--context', required=True, help='binding token from continue-review-context')
        decision_options(
            parser,
            required=True,
            reason_help='reason for authorizing these additional review rounds',
            authorized_help='human who authorized these additional review rounds',
        )
    args = parser.parse_args(argv)
    validate_run_uuid(args.run)
    args.add_rounds = parse_add_rounds(args.add_rounds)
    if command == 'continue-review':
        actors(args)
        require(args.context.strip() and args.reason.strip(), 'nonempty context and reason required')
    return args


def _no_symlink_components(root, rel):
    cur = root
    for part in rel.parts:
        cur = cur / part
        require(not cur.is_symlink(), f'symlinked path not allowed: {cur}')
    return cur


def _read_json_file(path, *, required=True, label='artifact'):
    require(not path.is_symlink(), f'symlinked {label}: {path}')
    if not path.exists():
        require(not required, f'missing {label}: {path.name}')
        return None
    require(path.is_file(), f'non-regular {label}: {path}')
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f'invalid {label} {path.name}: {exc}') from exc


def _read_artifact(artifacts, key, *, required=True):
    return _read_json_file(artifacts / f'execute-plan-{key}.json', required=required, label=f'run artifact {key}')


@contextmanager
def _continuation_lock(d, gitdir):
    root = _no_symlink_components(gitdir, Path(CONT_DIR_NAME))
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / '.lock'
    require(not lock_path.is_symlink(), 'symlinked continuation lock')
    with d.exclusive_file_lock(lock_path, 'a+b'):
        yield root


def _parent_claim_path(gitdir, parent_run_id):
    by_parent = _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / 'by-parent')
    return by_parent / f'{parent_run_id}.json'


def _require_unclaimed(gitdir, parent_run_id):
    claim = _parent_claim_path(gitdir, parent_run_id)
    if claim.exists() or claim.is_symlink():
        existing = _read_json_file(claim, required=True, label='continuation claim')
        cid = existing.get('continuation_id', 'unknown') if isinstance(existing, dict) else 'unknown'
        raise ValueError(
            f'run {parent_run_id} already has a continuation ({cid}); inspect that continuation run instead'
        )
    jump_claim = _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / 'by-parent') / f'{parent_run_id}.json'
    if jump_claim.exists() or jump_claim.is_symlink():
        existing = _read_json_file(jump_claim, required=True, label='stage jump claim')
        jid = existing.get('jump_id', 'unknown') if isinstance(existing, dict) else 'unknown'
        raise ValueError(
            f'run {parent_run_id} already has a stage jump ({jid}); inspect that child run instead'
        )


def _resolve_parent_runtime(gitdir, inputs, source):
    has_cont = 'continuation' in inputs and inputs['continuation'] is not None
    has_jump = 'jump' in inputs and inputs['jump'] is not None
    require(not (has_cont and has_jump), 'parent run cannot combine continuation and jump inputs')
    if has_cont:
        cont_id = inputs['continuation']
        require(isinstance(cont_id, str) and bool(_CONT_ID_RE.fullmatch(cont_id)),
                'invalid parent continuation identifier')
        rel = Path(CONT_DIR_NAME) / cont_id / 'runtime'
        expected_home = _no_symlink_components(gitdir, rel)
        parent_link = ('continuation', cont_id)
    elif has_jump:
        jump_id = inputs['jump']
        require(isinstance(jump_id, str) and bool(_CONT_ID_RE.fullmatch(jump_id)),
                'invalid parent jump identifier')
        rel = Path(JUMP_DIR_NAME) / jump_id / 'runtime'
        expected_home = _no_symlink_components(gitdir, rel)
        parent_link = ('jump', jump_id)
    else:
        expected_home = _no_symlink_components(gitdir, Path('execute-plan-runtime'))
        parent_link = (None, None)
    home = absolute(inputs['home'])
    origin = absolute(source['origin'])
    require(home == expected_home and origin == expected_home / 'assets',
            'run was not dispatched from a pinned runtime in this worktree')
    require((home / 'scripts' / 'execute_plan.py').is_file(), 'pinned parent runtime is incomplete')
    return home, parent_link


def _validate_limits_dict(limits):
    require(isinstance(limits, dict) and set(limits) == set(wc.LOOP_SECTIONS)
            and all(wc.valid_limit(limits[k]) for k in wc.LOOP_SECTIONS),
            'invalid original review limits in continuation metadata')


def _validate_parent_chain(gitdir, parent_home, artifacts, parent_link, run_id):
    """Cross-verify parent continuation/jump artifact against its private stored record."""
    link_kind, link_id = parent_link
    parent_cont = _read_artifact(artifacts, 'continuation', required=False)
    parent_jump = _read_artifact(artifacts, 'jump', required=False)
    if link_kind is None:
        require(parent_cont is None and parent_jump is None,
                'unexpected continuation or jump artifact on non-continuation run')
        original_limits = {
            'plan_review': wc.read_pinned_limit(parent_home / 'assets', 'review_plan'),
            'code_review': wc.read_pinned_limit(parent_home / 'assets', 'review_code'),
            'final_review': wc.read_pinned_limit(parent_home / 'assets', 'final_review'),
        }
        return run_id, original_limits, None

    if link_kind == 'jump':
        require(parent_cont is None, 'unexpected continuation artifact on jump run')
        require(isinstance(parent_jump, dict) and parent_jump.get('jump_id') == link_id,
                'parent jump artifact mismatch')
        stored_jump = _read_json_file(
            _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / link_id / 'record.json'),
            required=True, label='parent jump record',
        )
        require(isinstance(stored_jump, dict), 'invalid stored parent jump record')
        for key in _IMMUTABLE_JUMP_KEYS:
            require(key in stored_jump and parent_jump.get(key) == stored_jump[key],
                    f'parent jump {key} disagrees with stored jump record')
        _validate_limits_dict(stored_jump['original_limits'])
        return stored_jump['root_run_id'], dict(stored_jump['original_limits']), {'_kind': 'jump', **stored_jump}

    require(parent_jump is None, 'unexpected jump artifact on continuation run')
    require(isinstance(parent_cont, dict) and parent_cont.get('continuation_id') == link_id,
            'parent continuation artifact mismatch')
    stored_parent = _read_json_file(
        _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / link_id / 'record.json'),
        required=True, label='parent continuation record',
    )
    require(isinstance(stored_parent, dict), 'invalid stored parent continuation record')
    for key in _IMMUTABLE_PARENT_KEYS:
        require(key in stored_parent and parent_cont.get(key) == stored_parent[key],
                f'parent continuation {key} disagrees with stored continuation record')
    _validate_limits_dict(stored_parent['original_limits'])
    require(type(stored_parent['used_rounds']) is int and stored_parent['used_rounds'] >= 1
            and wc.valid_limit(stored_parent['additional_rounds'])
            and stored_parent['new_total_budget'] == stored_parent['used_rounds'] + stored_parent['additional_rounds'],
            'invalid round accounting in stored parent continuation record')
    require(isinstance(stored_parent.get('completed'), dict), 'invalid completed map in stored parent continuation record')
    return stored_parent['root_run_id'], dict(stored_parent['original_limits']), {'_kind': 'continuation', **stored_parent}


def _validate_parent_recovery(d, artifacts, reviewed_sha):
    """Reject pending code/uncommitted recovery while allowing committed pre-partition plan-acceptance evidence."""
    rec = _read_artifact(artifacts, 'recovery', required=False)
    rep = _read_artifact(artifacts, 'replacement', required=False)
    if rec is None and rep is None:
        return
    # Mid-review accept-plan intentionally retains kind=='plan' recovery/replacement artifacts as audit evidence.
    if rec is not None:
        require(isinstance(rec, dict) and rec.get('kind') == 'plan',
                'stopped run has pending recovery artifact; resolve recovery instead of continuing')
    acceptance = _read_artifact(artifacts, 'acceptance', required=False)
    acc_commit = _read_artifact(artifacts, 'acceptance-commit', required=False)
    require(isinstance(acceptance, dict) and isinstance(acc_commit, dict)
            and acc_commit.get('result') == d.ACCEPTED
            and 'prepare' not in acc_commit
            and isinstance(acc_commit.get('parent'), str) and bool(REV_RE.fullmatch(acc_commit['parent'])),
            'stopped run has pending recovery artifact; resolve recovery instead of continuing')
    d.git('merge-base', '--is-ancestor', acc_commit['parent'], reviewed_sha)


def _exhausted_code_failure(run, record, parent_home, completed_count, stored_parent):
    first = record.get('first_failed_node')
    eligible = 'not stopped at a code-review or final-review max_iterations exhaustion'
    require(first in ('modules.review_code', 'continued_module_review', 'final_review'), eligible)
    failed = [n for n in record.get('nodes', []) if isinstance(n, dict) and n.get('state') == 'failed']
    nodes = {n['node_id']: n for n in failed}
    if first == 'modules.review_code':
        target_kind = 'module'
        yaml_node = 'review_code'
        require(len(failed) == 2 and set(nodes) == {'modules', 'modules.review_code'}
                and nodes['modules'].get('failure_kind') == 'child_failed'
                and nodes['modules.review_code'].get('failure_kind') == 'max_iterations',
                eligible)
    else:
        target_kind = 'module' if first == 'continued_module_review' else 'final'
        yaml_node = first
        require(len(failed) == 1 and set(nodes) == {first}
                and nodes[first].get('failure_kind') == 'max_iterations',
                eligible)

    prior_limit = wc.read_pinned_limit(parent_home / 'assets', yaml_node)
    error = nodes[first].get('error', '')
    require(isinstance(error, str) and f'exceeded max iterations ({prior_limit})' in error, eligible)

    loop_rounds = run.get('loop_rounds')
    require(isinstance(loop_rounds, list), eligible)
    if first == 'modules.review_code':
        if stored_parent is not None:
            require(stored_parent.get('target_kind') == 'module', eligible)
            if stored_parent.get('_kind') == 'jump':
                max_outer = completed_count - stored_parent['prior_resolved_count'] + 1
            else:
                parent_resolved = len(stored_parent['completed']) + len(stored_parent.get('skipped') or {})
                max_outer = completed_count - parent_resolved
            require(max_outer >= 1, eligible)
        else:
            max_outer = completed_count + 1
        by_outer = {}
        for entry in loop_rounds:
            path = entry.get('loop_group_path')
            if (isinstance(path, list) and len(path) == 2
                    and isinstance(path[0], dict) and path[0].get('groupId') == 'modules'
                    and isinstance(path[1], dict) and path[1].get('groupId') == 'review_code'):
                outer_it = path[0].get('iteration')
                inner_it = path[1].get('iteration')
                require(type(outer_it) is int and 1 <= outer_it <= max_outer, eligible)
                require(type(inner_it) is int and 1 <= inner_it <= prior_limit, eligible)
                bucket = by_outer.setdefault(outer_it, {})
                require(inner_it not in bucket, eligible)
                bucket[inner_it] = entry.get('nodes', [])
        require(bool(by_outer), eligible)
        active_outer = max(by_outer)
        outer_err = nodes['modules'].get('error', '')
        if isinstance(outer_err, str):
            m = _OUTER_ITER_RE.search(outer_err)
            if m:
                require(int(m[1]) == active_outer, eligible)
        rounds = by_outer[active_outer]
    else:
        rounds = {}
        for entry in loop_rounds:
            path = entry.get('loop_group_path')
            if isinstance(path, list) and len(path) == 1 and isinstance(path[0], dict) and path[0].get('groupId') == first:
                it = path[0].get('iteration')
                require(type(it) is int and 1 <= it <= prior_limit and it not in rounds, eligible)
                rounds[it] = entry.get('nodes', [])

    require(set(rounds) == set(range(1, prior_limit + 1)), eligible)
    result_node = f'{first}.code_result'
    require(any(
        isinstance(n, dict) and n.get('node_id') == result_node
        and n.get('state') == 'completed' and n.get('output') == 'again'
        for n in rounds[prior_limit]
    ), eligible)

    completed_at = run.get('completed_at')
    require(isinstance(completed_at, str) and completed_at.strip(), 'missing Archon terminal timestamp')
    try:
        datetime.fromisoformat(completed_at)
    except ValueError:
        raise ValueError('invalid Archon terminal timestamp') from None

    failure = {
        'node_id': first,
        'yaml_node': yaml_node,
        'failure_kind': 'max_iterations',
        'prior_limit': prior_limit,
        'completed_at': completed_at,
        'error_sha256': hashlib.sha256(error.encode('utf-8')).hexdigest(),
    }
    return target_kind, prior_limit, failure


def _canonical_plan_matches(plan, reviewed_sha, head):
    reviewed_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{reviewed_sha}:{plan}'])
    head_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{head}:{plan}'])
    require(head_blob == reviewed_blob, 'committed plan changed after review; continuation refused')
    draft = plan.read_bytes()
    require(draft == reviewed_blob or (b'\r' not in reviewed_blob and draft == reviewed_blob.replace(b'\n', b'\r\n')),
            'working plan text differs from reviewed Git blob; inspect the checkout')


def _validate_partition(d, rev, partition, completed, skipped, head):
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
        require(p_meta == [reviewed_sha, pm.PARTITION_SUBJECT],
                'parent partition_sha does not match the recorded partition commit')
    base_sha = d.partition_base(partition)
    d.git('merge-base', '--is-ancestor', base_sha, head)

    require(isinstance(completed, dict), 'invalid parent completed map')
    require(isinstance(skipped, dict), 'invalid parent skipped map')
    require(not (set(completed) & set(skipped)), 'parent run marks module(s) as both completed and skipped_by_human')
    resolved = {}
    for scope in scopes:
        if scope in completed:
            done_sha = completed[scope]
            require(isinstance(done_sha, str) and bool(REV_RE.fullmatch(done_sha)),
                    f'invalid completed commit for {scope}')
            resolved[scope] = done_sha
        elif scope in skipped:
            entry = skipped[scope]
            require(isinstance(entry, dict)
                    and entry.get('status') == pm.SKIPPED_STATUS
                    and isinstance(entry.get('jump_commit'), str) and bool(REV_RE.fullmatch(entry['jump_commit'])),
                    f'invalid skipped_by_human entry for {scope}')
            resolved[scope] = entry['jump_commit']
        else:
            break
    require(len(resolved) == len(completed) + len(skipped),
            'parent completed modules do not match partition prefix')
    prev_sha = base_sha
    for done_scope, done_sha in resolved.items():
        d.git('merge-base', '--is-ancestor', prev_sha, done_sha)
        d.git('merge-base', '--is-ancestor', done_sha, head)
        prev_sha = done_sha
    return groups, scopes, resolved


def _validate_modules_state(artifacts, plan, rev, partition, groups, scopes, completed, skipped, head):
    modules_state = _read_artifact(artifacts, 'modules-state', required=False)
    modules_path = plan.with_name(plan.stem + '-modules.md')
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
    for idx, (mod, scope) in enumerate(zip(state_mods, scopes)):
        require(isinstance(mod, dict) and mod.get('scope') == scope,
                'modules status state scope order disagrees with partition')
        if scope in completed:
            require(mod.get('status') == 'completed' and isinstance(mod.get('reviewed_sha'), str),
                    f'modules status state disagrees with completed module {scope}')
        elif scope in skipped:
            require(mod.get('status') == pm.SKIPPED_STATUS
                    and mod.get('reviewed_sha') is None
                    and mod.get('verification') is None,
                    f'modules status state disagrees with skipped_by_human module {scope}')
        else:
            require(mod.get('status') == 'pending',
                    f'modules status state marks unfinished module {scope} as completed')
    whole = modules_state.get('whole_plan')
    require(isinstance(whole, dict) and whole.get('status') == 'pending',
            'modules status state already marks whole-plan acceptance as passed')

    prior_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{head}:{modules_path}'])
    expected_prior = pm.render_with_prior(modules_state, prior_blob,
                                          'committed modules file differs from recorded run state')
    require(prior_blob == expected_prior, 'committed modules file differs from recorded run state')
    return modules_state, True


def inspect_run(d, run_id, add_rounds):
    """Validate all continuation preconditions and return (context_dict, internal_state)."""
    run, record, cwd, gitdir, common, project_id, artifacts, inputs, (parent_home, parent_link) = resolve_failed_run(
        run_id,
        failed_message='run is not stopped in failed state',
        missing_marker_message='missing run artifact run: execute-plan-run.json',
        archon_fn=archon,
        check_runtime=_resolve_parent_runtime,
    )
    _require_unclaimed(gitdir, run_id)

    rev = inputs['rev']

    validate_git(d)
    require(not d.dirty(), 'working tree or index is dirty; clean the checkout before continuing')
    plan = d.plan_path(inputs['plan'])
    expected_branch = d.branch(plan, rev)
    require(d.git('branch', '--show-current') == expected_branch, 'not on the run branch for this plan and revision')
    d.git('cat-file', '-e', f'{rev}:{plan}')

    plan_art = _read_artifact(artifacts, 'plan', required=True)
    require(plan_art == str(plan), 'parent plan artifact disagrees with run inputs')
    partition = _read_artifact(artifacts, 'partition', required=True)
    completed = _read_artifact(artifacts, 'completed', required=True)
    skipped = _read_artifact(artifacts, 'skipped', required=False)
    if skipped is None:
        skipped = {}
    head = d.head()
    groups, scopes, resolved = _validate_partition(d, rev, partition, completed, skipped, head)
    resolved_keys = list(resolved)
    _validate_parent_recovery(d, artifacts, partition['reviewed_sha'])

    root_run_id, original_limits, stored_parent = _validate_parent_chain(
        gitdir, parent_home, artifacts, parent_link, run_id
    )
    target_kind, prior_limit, failure = _exhausted_code_failure(
        run, record, parent_home, len(resolved_keys), stored_parent
    )

    scope_ctx = _read_artifact(artifacts, 'scope', required=True)
    if target_kind == 'module':
        idx = len(resolved_keys)
        require(idx < len(groups), 'no unfinished module to continue')
        previous = scopes[idx - 1] if idx else None
        expected_base = resolved[previous] if idx else d.partition_base(partition)
        group = groups[idx]
        expected_scope = {
            'scope': scopes[idx],
            'reason': group['reason'],
            'acceptance': group['acceptance'],
            'base': expected_base,
            'plan': str(plan),
            'review_plan': str(plan) if len(groups) == 1 else None,
        }
        remaining_modules = scopes[idx + 1:]
    else:
        require(len(groups) > 1 and resolved_keys == scopes,
                'final review continuation requires all modules to be completed')
        expected_scope = {
            'scope': 'final-plan',
            'base': d.partition_base(partition),
            'plan': str(plan),
            'review_plan': str(plan),
        }
        d.git('merge-base', '--is-ancestor', resolved[scopes[-1]], head)
        remaining_modules = []

    require(scope_ctx == expected_scope, 'parent scope artifact disagrees with expected review scope')
    scope_name = scope_ctx['scope']
    base_sha = scope_ctx['base']

    verified = _read_artifact(artifacts, 'verified', required=True)
    require(verified == [scope_name, base_sha, head],
            'missing or mismatched verified commit record for current HEAD')
    clean = _read_artifact(artifacts, 'clean', required=False)
    require(clean != [scope_name, base_sha, head],
            'current HEAD already has a clean review receipt')

    code_commit = _read_artifact(artifacts, 'code-commit', required=True)
    subject = f'code review ({scope_name}): apply findings'
    require(isinstance(code_commit, dict)
            and code_commit.get('result') == 'again'
            and (code_commit.get('scope'), code_commit.get('base')) == (scope_name, base_sha)
            and code_commit.get('subject') == subject
            and 'prepare' not in code_commit
            and isinstance(code_commit.get('parent'), str) and bool(REV_RE.fullmatch(code_commit['parent'])),
            'last code-review commit is not a completed findings round for this scope')
    verify_committed_intent(d, code_commit, subject,
                            'HEAD does not match the last verified findings commit; inspect the checkout', head)
    d.git('merge-base', '--is-ancestor', base_sha, code_commit['parent'])
    d.git('merge-base', '--is-ancestor', base_sha, head)

    _canonical_plan_matches(plan, partition['reviewed_sha'], head)

    code_log = d.plan_dir() / (plan.name[:-len('-plan.md')] + '-code-review.md')
    require(not code_log.is_symlink(), 'symlinked code review journal')
    if code_log.exists():
        history = code_log.read_text(encoding='utf-8')
        require(f'\n## {scope_name} @ {head}\n' not in history,
                'current HEAD already has a recorded review entry')

    modules_state, has_modules_state = _validate_modules_state(
        artifacts, plan, rev, partition, groups, scopes, completed, skipped, head
    )

    implemented = _read_artifact(artifacts, 'implemented', required=False)
    if target_kind == 'module' and implemented is not None:
        require(isinstance(implemented, list) and len(implemented) == 2 and implemented[0] == scope_name,
                'parent implemented artifact disagrees with active module')
    elif target_kind == 'final':
        implemented = None

    verification = _read_artifact(artifacts, 'verification', required=False)
    if verification is not None:
        require(isinstance(verification, dict)
                and verification.get('scope') == scope_name
                and verification.get('base') == base_sha
                and verification.get('sha') == head,
                'parent verification artifact disagrees with verified HEAD')
        if 'verification' in code_commit:
            expected_v = {'scope': scope_name, 'base': base_sha, 'sha': head, **code_commit['verification']}
            require(verification == expected_v,
                    'parent verification artifact disagrees with last committed findings verification')

    if stored_parent is not None and stored_parent.get('_kind') == 'continuation':
        same_continued_scope = (
            failure['node_id'] == 'continued_module_review'
            or (failure['node_id'] == 'final_review' and stored_parent['target_kind'] == 'final')
        )
        used_rounds = (stored_parent['used_rounds'] + prior_limit) if same_continued_scope else prior_limit
    else:
        used_rounds = prior_limit

    new_total_budget = used_rounds + add_rounds
    require(wc.valid_limit(new_total_budget),
            f'total review budget cannot exceed {wc.MAX_SAFE_ITERATIONS}')

    binding = {
        'run_id': run_id,
        'root_run_id': root_run_id,
        'workspace': str(cwd),
        'git_dir': str(gitdir),
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'target_kind': target_kind,
        'node_id': failure['node_id'],
        'scope_ctx': scope_ctx,
        'head': head,
        'prior_limit': prior_limit,
        'used_rounds': used_rounds,
        'additional_rounds': add_rounds,
        'original_limits': original_limits,
        'completed': completed,
        'skipped': skipped,
        'partition': partition,
        'code_commit': code_commit,
        'failure': failure,
        'implemented': implemented,
        'verification': verification,
        'has_modules_state': has_modules_state,
        'modules_state': modules_state,
    }
    token = hashlib.sha256(json.dumps(binding, sort_keys=True).encode('utf-8')).hexdigest()

    next_round = used_rounds + 1
    target_label = f'module {scope_name}' if target_kind == 'module' else 'final integration review'
    conditions = [
        f'Starts round {next_round} of {target_label} from verified commit {head} without re-running implementation.',
        f'Adds {add_rounds} review round(s) on top of {used_rounds} used round(s) (new total budget: {new_total_budget}).',
        'Preserves the stopped parent run, its pinned snapshot, all prior commits, and existing review logs.',
        'Advances only after a fresh zero-finding review receipt for the current HEAD.',
    ]
    context = {
        'token': token,
        'run_id': run_id,
        'root_run_id': root_run_id,
        'target_kind': target_kind,
        'node_id': failure['node_id'],
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'scope': scope_name,
        'base': base_sha,
        'head': head,
        'prior_limit': prior_limit,
        'used_rounds': used_rounds,
        'additional_rounds': add_rounds,
        'new_total_budget': new_total_budget,
        'original_limits': original_limits,
        'completed_modules': list(completed),
        'skipped_modules': list(skipped),
        'remaining_modules': remaining_modules,
        'completed_at': failure['completed_at'],
        'conditions': conditions,
    }
    state = {
        'cwd': cwd,
        'gitdir': gitdir,
        'common': common,
        'project_id': project_id,
        'runs_dir': artifacts.parent,
        'partition': partition,
        'completed': completed,
        'skipped': skipped,
        'scope_ctx': scope_ctx,
        'verified': verified,
        'implemented': implemented,
        'verification': verification,
        'modules_state': modules_state,
        'has_modules_state': has_modules_state,
        'failure': failure,
    }
    return context, state


def _continuation_limits(target_kind, original_limits, add_rounds):
    limits = dict(original_limits)
    if target_kind == 'module':
        return limits, {'continued_module_review': add_rounds}
    limits['final_review'] = add_rounds
    return limits, {'continued_module_review': original_limits['code_review']}


def _publish_claim(claim_path, claim_bytes):
    """Atomically create a parent-run claim without leaving a truncated file on crash."""
    with tempfile.TemporaryDirectory(dir=claim_path.parent) as tmp:
        pending = Path(tmp) / 'claim.json'
        pending.write_bytes(claim_bytes)
        try:
            os.link(pending, claim_path)
        except FileExistsError:
            raise ValueError('run already has a continuation; inspect that continuation run instead') from None


def continue_review(d, args):
    """Validate, atomically claim, snapshot, and dispatch a linked continuation run."""
    # Pre-check read-only before creating any lock directory in gitdir.
    pre_ctx, pre_state = inspect_run(d, args.run, args.add_rounds)
    require(pre_ctx['token'] == args.context,
            'continuation context changed since inspection; re-run continue-review-context and confirm again')

    gitdir = pre_state['gitdir']
    with _continuation_lock(d, gitdir) as cont_root:
        ctx, state = inspect_run(d, args.run, args.add_rounds)
        require(ctx['token'] == args.context,
                'continuation context changed since inspection; re-run continue-review-context and confirm again')

        env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}
        cont_id = hashlib.sha256(
            f"{ctx['token']}:{args.reason}:{args.authorized_by}:{args.executed_by}".encode('utf-8')
        ).hexdigest()[:24]
        cont_dir = _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / cont_id)
        require(not cont_dir.exists(), f'continuation {cont_id} already exists')

        render_limits, extra_nodes = _continuation_limits(
            ctx['target_kind'], ctx['original_limits'], ctx['additional_rounds']
        )

        # Stage and validate everything inside cont_root (same filesystem as cont_dir) before claiming.
        with tempfile.TemporaryDirectory(dir=cont_root) as tmp:
            staged_dir = Path(tmp) / 'staged'
            staged_dir.mkdir()
            wc.build_pinned_runtime(
                d.HOME, d.TEMPLATES, d.WORKFLOWS, staged_dir / 'runtime', render_limits,
                extra_nodes=extra_nodes, rewrite=True, env=env, run_fn=subprocess.run,
            )

            created_at = datetime.now(timezone.utc).isoformat()
            record = {
                'continuation_id': cont_id,
                'parent_run_id': ctx['run_id'],
                'root_run_id': ctx['root_run_id'],
                'token': ctx['token'],
                'created_at': created_at,
                'authorization': {
                    'reason': args.reason,
                    'authorized_by': args.authorized_by,
                    'executed_by': args.executed_by,
                    'execution': 'direct-human' if args.authorized_by == 'direct-human' else 'on-behalf',
                },
                'target_kind': ctx['target_kind'],
                'node_id': ctx['node_id'],
                'plan': ctx['plan'],
                'rev': ctx['rev'],
                'branch': ctx['branch'],
                'scope': ctx['scope'],
                'base': ctx['base'],
                'head': ctx['head'],
                'prior_limit': ctx['prior_limit'],
                'used_rounds': ctx['used_rounds'],
                'additional_rounds': ctx['additional_rounds'],
                'new_total_budget': ctx['new_total_budget'],
                'original_limits': ctx['original_limits'],
                'partition': state['partition'],
                'completed': state['completed'],
                'skipped': state['skipped'],
                'scope_ctx': state['scope_ctx'],
                'verified': state['verified'],
                'implemented': state['implemented'],
                'verification': state['verification'],
                'modules_state': state['modules_state'],
                'has_modules_state': state['has_modules_state'],
                'failure': state['failure'],
            }
            (staged_dir / 'record.json').write_text(json.dumps(record, indent=2), encoding='utf-8')

            claim_dir = _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / 'by-parent')
            claim_dir.mkdir(parents=True, exist_ok=True)
            claim_path = claim_dir / f"{ctx['run_id']}.json"
            claim_bytes = json.dumps({
                'continuation_id': cont_id,
                'parent_run_id': ctx['run_id'],
                'root_run_id': ctx['root_run_id'],
                'token': ctx['token'],
                'created_at': created_at,
            }).encode('utf-8')

            # Move the complete continuation directory into place first, then atomically publish the claim.
            staged_dir.rename(cont_dir)
            try:
                _publish_claim(claim_path, claim_bytes)
            except BaseException:
                shutil.rmtree(cont_dir, ignore_errors=True)
                raise

        runtime = cont_dir / 'runtime'
        runs_dir = state['runs_dir']
        before_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()

    print(
        f"Continuation: {cont_id}\nParent run: {ctx['run_id']}\n"
        f"Target: {ctx['target_kind']} ({ctx['scope']})\n"
        f"Rounds: +{ctx['additional_rounds']} (used {ctx['used_rounds']} -> budget {ctx['new_total_budget']})\n"
        f"Pinned runtime: {runtime}",
        flush=True,
    )
    try:
        subprocess.run(
            ['archon', 'workflow', 'run', 'execute-plan',
             '--project', state['project_id'],
             '--cwd', str(state['cwd']),
             '--no-worktree',
             '--workflow-source', str(runtime / 'assets'),
             '--input', f"plan={ctx['plan']}",
             '--input', f"rev={ctx['rev']}",
             '--input', f'home={runtime}',
             '--input', f'continuation={cont_id}'],
            check=True, env=env,
        )
    except OSError:
        # Subprocess never started; safely roll back the unstarted continuation claim.
        with _continuation_lock(d, gitdir):
            claim_path.unlink(missing_ok=True)
            shutil.rmtree(cont_dir, ignore_errors=True)
        raise
    except BaseException:
        # Roll back only if intake never claimed this continuation AND Archon created no new run directory.
        claimed = (cont_dir / 'claimed-run.json').exists()
        after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
        if not claimed and after_runs <= before_runs:
            with _continuation_lock(d, gitdir):
                if not (cont_dir / 'claimed-run.json').exists():
                    claim_path.unlink(missing_ok=True)
                    shutil.rmtree(cont_dir, ignore_errors=True)
        raise
    return None


def seed_continuation(d, plan, rev, cont_id):
    """Consume a private continuation authorization inside intake and seed child run artifacts."""
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    require(isinstance(cont_id, str) and bool(_CONT_ID_RE.fullmatch(cont_id)), 'invalid continuation identifier')
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
    cont_dir = _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / cont_id)
    expected_runtime = _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / cont_id / 'runtime').resolve()
    require(d.HOME.resolve() == expected_runtime
            and absolute(os.environ['INPUTS_HOME']) == expected_runtime,
            'continuation must run from its private pinned runtime')

    record = _read_json_file(cont_dir / 'record.json', required=True, label='continuation record')
    require(isinstance(record, dict)
            and record.get('continuation_id') == cont_id
            and record.get('plan') == str(plan)
            and record.get('rev') == rev
            and record.get('branch') == d.branch(plan, rev),
            'continuation record does not match the approved plan or branch')
    require(d.git('branch', '--show-current') == record['branch'], 'not on the expected continuation branch')
    require(not d.dirty(), 'dirty continuation start')
    require(d.head() == record['head'], 'continuation HEAD no longer matches the authorized verified commit')
    _canonical_plan_matches(plan, record['partition']['reviewed_sha'], record['head'])

    d.store('plan', str(plan))
    identity = run_identity(d)
    d.store('run', identity)

    # Only retries of this exact Archon run's intake may reuse the private continuation authorization.
    d.claim_run_authorization(cont_dir / 'claimed-run.json',
                              'continuation authorization belongs to a different run')

    # Never carry over clean, recovery, replacement, or code-commit artifacts from the parent run.
    if not d.file_for('continuation').exists():
        d.store('partition', record['partition'])
        d.store('completed', record['completed'])
        if record.get('skipped'):
            d.store('skipped', record['skipped'])
        d.store('scope', record['scope_ctx'])
        d.store('verified', record['verified'])
        if record.get('implemented') is not None:
            d.store('implemented', record['implemented'])
        if record.get('verification') is not None:
            d.store('verification', record['verification'])
        if record.get('has_modules_state') and record.get('modules_state') is not None:
            d.store('modules-state', record['modules_state'])
        d.store('continuation', {
            'continuation_id': record['continuation_id'],
            'parent_run_id': record['parent_run_id'],
            'root_run_id': record['root_run_id'],
            'authorization': record['authorization'],
            'target_kind': record['target_kind'],
            'scope': record['scope'],
            'base': record['base'],
            'head': record['head'],
            'prior_limit': record['prior_limit'],
            'used_rounds': record['used_rounds'],
            'additional_rounds': record['additional_rounds'],
            'new_total_budget': record['new_total_budget'],
            'original_limits': record['original_limits'],
            'has_modules_state': record['has_modules_state'],
        })
    return str(plan)


def dispatch(d, command, *argv):
    args = arguments(command, argv)
    try:
        if command == 'continue-review-context':
            ctx, _ = inspect_run(d, args.run, args.add_rounds)
            return ctx
        return continue_review(d, args)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f'incomplete Archon run or continuation metadata: {exc}') from exc
