"""Human-authorized stage jump with explicit skipped_by_human audit trail."""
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
    archon,
    require,
    resolve_run,
    validate_run_uuid,
)
from journal_commit import (
    build_append_prep,
    build_replace_prep,
    check_append_state,
    check_git_blob,
    check_replace_state,
    finalize_staged_commit,
    finish_append_file,
    finish_replace_file,
    prepare_append_file,
    prepare_replace_file,
    raise_if_hook_pending,
    require_safe_file,
    stage_prepared_files,
    validate_append_prep,
    validate_replace_prep,
    verify_committed_intent,
)
from plan_acceptance import run_identity, validate_git
import plan_modules as pm
import workflow_config as wc


JUMP_DIR_NAME = 'execute-plan-jumps'
CONT_DIR_NAME = 'execute-plan-continuations'
SKIPPED_STATUS = pm.SKIPPED_STATUS
_ID_RE = re.compile(r'^[0-9a-f]{16,64}$')
_IMMUTABLE_JUMP_KEYS = (
    'jump_id', 'parent_run_id', 'root_run_id', 'target', 'target_kind',
    'target_scope', 'target_stage', 'skipped_modules', 'from_head',
    'original_limits', 'has_modules_state', 'prior_resolved_count',
)
_IMMUTABLE_CONT_KEYS = (
    'continuation_id', 'parent_run_id', 'root_run_id', 'target_kind', 'scope',
    'base', 'head', 'prior_limit', 'used_rounds', 'additional_rounds',
    'new_total_budget', 'original_limits', 'has_modules_state',
)
_COMMIT_INTENT_KEYS = ('partition-commit', 'plan-commit', 'acceptance-commit', 'code-commit', 'jump-commit')


def jump_actors(args):
    """Validate jump attribution: direct human (omitted or --authorized-by alone) or distinct on-behalf pair."""
    auth, exec_by = args.authorized_by, args.executed_by
    if auth is None and exec_by is None:
        args.authorized_by = 'direct-human'
        args.executed_by = 'direct-human'
        args.execution = 'direct-human'
        return
    if auth is not None and exec_by is None:
        clean_auth = auth.strip()
        require(clean_auth and clean_auth != 'direct-human',
                '--authorized-by must be a nonempty human name (omit it for anonymous direct-human)')
        args.authorized_by = clean_auth
        args.executed_by = clean_auth
        args.execution = 'direct-human'
        return
    if auth is None and exec_by is not None:
        raise ValueError('--executed-by requires --authorized-by HUMAN')
    clean_auth, clean_exec = auth.strip(), exec_by.strip()
    require(clean_auth and clean_exec and clean_auth != clean_exec
            and 'direct-human' not in (clean_auth, clean_exec),
            'on-behalf execution requires distinct --authorized-by HUMAN and --executed-by AGENT')
    args.authorized_by = clean_auth
    args.executed_by = clean_exec
    args.execution = 'on-behalf'


def arguments(command, argv):
    description = (
        'Run from the exact stopped/paused execute-plan worktree root. '
        + ('Inspect human-authorized stage jump preconditions and issue a binding context token (read-only).'
           if command == 'jump-context'
           else 'Authorize and launch a linked run jumping to a later stage, recording skipped_by_human in Git audit logs.')
    )
    parser = argparse.ArgumentParser(
        prog=f'execute_plan.py {command}',
        allow_abbrev=False,
        description=description,
    )
    parser.add_argument('--run', required=True, help='full canonical Archon workflow run UUID')
    parser.add_argument('--to', dest='target', required=True,
                        help='target stage (<module-scope>:implement or final-plan:review)')
    if command == 'jump':
        parser.add_argument('--context', help='optional binding token from jump-context')
        parser.add_argument('--reason', required=True, help='human reason for skipping earlier unfinished module(s)')
        parser.add_argument('--authorized-by', help='human who authorized this stage jump')
        parser.add_argument('--executed-by', help='agent executing on behalf of that human (omit for direct human)')
    args = parser.parse_args(argv)
    validate_run_uuid(args.run)
    require(isinstance(args.target, str) and args.target.strip(), '--to target must be nonempty')
    args.target = args.target.strip()
    if command == 'jump':
        jump_actors(args)
        require(isinstance(args.reason, str) and args.reason.strip(), 'nonempty --reason required')
        args.reason = args.reason.strip()
        if args.context is not None:
            require(isinstance(args.context, str) and args.context.strip(), '--context cannot be empty')
            args.context = args.context.strip()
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
def _jump_lock(d, gitdir):
    root = _no_symlink_components(gitdir, Path(JUMP_DIR_NAME))
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / '.lock'
    require(not lock_path.is_symlink(), 'symlinked jump lock')
    with d.exclusive_file_lock(lock_path, 'a+b'):
        yield root


def _parent_claim_path(gitdir, dir_name, parent_run_id):
    by_parent = _no_symlink_components(gitdir, Path(dir_name) / 'by-parent')
    return by_parent / f'{parent_run_id}.json'


def _require_unclaimed(gitdir, parent_run_id):
    for dir_name, kind_label, id_key in (
        (JUMP_DIR_NAME, 'stage jump', 'jump_id'),
        (CONT_DIR_NAME, 'continuation', 'continuation_id'),
    ):
        claim = _parent_claim_path(gitdir, dir_name, parent_run_id)
        if claim.exists() or claim.is_symlink():
            existing = _read_json_file(claim, required=True, label=f'{kind_label} claim')
            cid = existing.get(id_key, 'unknown') if isinstance(existing, dict) else 'unknown'
            raise ValueError(
                f'run {parent_run_id} already has a {kind_label} ({cid}); inspect that child run instead'
            )


def _resolve_parent_runtime(gitdir, inputs, source):
    cont_id = inputs.get('continuation')
    jump_id = inputs.get('jump')
    require(not (cont_id is not None and jump_id is not None),
            'parent run cannot combine continuation and jump inputs')
    if cont_id is not None:
        require(isinstance(cont_id, str) and bool(_ID_RE.fullmatch(cont_id)),
                'invalid parent continuation identifier')
        rel = Path(CONT_DIR_NAME) / cont_id / 'runtime'
        expected_home = _no_symlink_components(gitdir, rel)
        parent_kind, parent_child_id = 'continuation', cont_id
    elif jump_id is not None:
        require(isinstance(jump_id, str) and bool(_ID_RE.fullmatch(jump_id)),
                'invalid parent jump identifier')
        rel = Path(JUMP_DIR_NAME) / jump_id / 'runtime'
        expected_home = _no_symlink_components(gitdir, rel)
        parent_kind, parent_child_id = 'jump', jump_id
    else:
        expected_home = _no_symlink_components(gitdir, Path('execute-plan-runtime'))
        parent_kind, parent_child_id = 'original', None
    home = absolute(inputs['home'])
    origin = absolute(source['origin'])
    require(home == expected_home and origin == expected_home / 'assets',
            'run was not dispatched from a pinned runtime in this worktree')
    require((home / 'scripts' / 'execute_plan.py').is_file(), 'pinned parent runtime is incomplete')
    return home, parent_kind, parent_child_id


def _validate_limits_dict(limits):
    require(isinstance(limits, dict) and set(limits) == set(wc.LOOP_SECTIONS)
            and all(wc.valid_limit(limits[k]) for k in wc.LOOP_SECTIONS),
            'invalid original review limits in parent run metadata')


def _validate_parent_chain(gitdir, parent_home, artifacts, parent_kind, parent_child_id, run_id):
    """Cross-verify parent continuation/jump artifact against its private stored record."""
    parent_cont = _read_artifact(artifacts, 'continuation', required=False)
    parent_jump = _read_artifact(artifacts, 'jump', required=False)
    if parent_kind == 'original':
        require(parent_cont is None and parent_jump is None,
                'unexpected continuation or jump artifact on non-linked run')
        original_limits = {
            'plan_review': wc.read_pinned_limit(parent_home / 'assets', 'review_plan'),
            'code_review': wc.read_pinned_limit(parent_home / 'assets', 'review_code'),
            'final_review': wc.read_pinned_limit(parent_home / 'assets', 'final_review'),
        }
        return run_id, original_limits

    if parent_kind == 'continuation':
        require(parent_jump is None, 'unexpected jump artifact on continuation run')
        require(isinstance(parent_cont, dict) and parent_cont.get('continuation_id') == parent_child_id,
                'parent continuation artifact mismatch')
        stored = _read_json_file(
            _no_symlink_components(gitdir, Path(CONT_DIR_NAME) / parent_child_id / 'record.json'),
            required=True, label='parent continuation record',
        )
        require(isinstance(stored, dict), 'invalid stored parent continuation record')
        for key in _IMMUTABLE_CONT_KEYS:
            require(key in stored and parent_cont.get(key) == stored[key],
                    f'parent continuation {key} disagrees with stored continuation record')
        _validate_limits_dict(stored['original_limits'])
        return stored['root_run_id'], dict(stored['original_limits'])

    require(parent_cont is None, 'unexpected continuation artifact on jump run')
    require(isinstance(parent_jump, dict) and parent_jump.get('jump_id') == parent_child_id,
            'parent jump artifact mismatch')
    stored = _read_json_file(
        _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / parent_child_id / 'record.json'),
        required=True, label='parent jump record',
    )
    require(isinstance(stored, dict), 'invalid stored parent jump record')
    for key in _IMMUTABLE_JUMP_KEYS:
        require(key in stored and parent_jump.get(key) == stored[key],
                f'parent jump {key} disagrees with stored jump record')
    _validate_limits_dict(stored['original_limits'])
    return stored['root_run_id'], dict(stored['original_limits'])


def _canonical_plan_matches(plan, reviewed_sha, head):
    reviewed_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{reviewed_sha}:{plan}'])
    head_blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{head}:{plan}'])
    require(head_blob == reviewed_blob, 'committed plan changed after review; jump refused')
    draft = plan.read_bytes()
    require(draft == reviewed_blob or (b'\r' not in reviewed_blob and draft == reviewed_blob.replace(b'\n', b'\r\n')),
            'working plan text differs from reviewed Git blob; inspect the checkout')


def _validate_partition_and_progress(d, rev, partition, completed, skipped, head):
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
    overlap = set(completed) & set(skipped)
    require(not overlap, 'parent run marks module(s) as both completed and skipped_by_human')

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
                    and entry.get('status') == SKIPPED_STATUS
                    and isinstance(entry.get('jump_commit'), str) and bool(REV_RE.fullmatch(entry['jump_commit']))
                    and isinstance(entry.get('from_head'), str) and bool(REV_RE.fullmatch(entry['from_head'])),
                    f'invalid skipped_by_human entry for {scope}')
            resolved[scope] = entry['jump_commit']
        else:
            break
    require(len(resolved) == len(completed) + len(skipped),
            'parent completed and skipped modules do not match partition prefix')

    prev_sha = base_sha
    for done_scope, boundary_sha in resolved.items():
        d.git('merge-base', '--is-ancestor', prev_sha, boundary_sha)
        d.git('merge-base', '--is-ancestor', boundary_sha, head)
        prev_sha = boundary_sha

    return groups, scopes, resolved, base_sha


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
    for mod, scope in zip(state_mods, scopes):
        require(isinstance(mod, dict) and mod.get('scope') == scope,
                'modules status state scope order disagrees with partition')
        if scope in completed:
            require(mod.get('status') == 'completed' and isinstance(mod.get('reviewed_sha'), str),
                    f'modules status state disagrees with completed module {scope}')
        elif scope in skipped:
            require(mod.get('status') == SKIPPED_STATUS
                    and mod.get('reviewed_sha') is None
                    and mod.get('verification') is None
                    and isinstance(mod.get('skip'), dict),
                    f'modules status state disagrees with {SKIPPED_STATUS} module {scope}')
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


def parse_target(raw, scopes, groups):
    """Parse --to <scope>:<stage> into (target_kind, target_scope, target_stage, target_idx)."""
    scope_part, sep, stage_part = raw.rpartition(':')
    scope_part, stage_part = scope_part.strip(), stage_part.strip()
    require(sep == ':' and bool(scope_part) and bool(stage_part),
            f'invalid --to target {raw!r}; expected <module-scope>:implement or final-plan:review')

    if scope_part == 'final-plan':
        require(stage_part == 'review',
                f"final-plan jump target only supports 'final-plan:review' (got {raw!r})")
        require(len(scopes) > 1, 'single-module plans have no separate final-plan review stage')
        return 'final', 'final-plan', 'review', len(scopes)

    if scope_part not in scopes:
        for group, scope in zip(groups, scopes):
            if scope_part in group['refs']:
                raise ValueError(
                    f"target {scope_part!r} is part of grouped module {scope!r}; specify '{scope}:implement'"
                )
        raise ValueError(
            f"unknown jump target module {scope_part!r}; available modules: {', '.join(scopes)}"
        )
    require(stage_part == 'implement',
            f"module jump target only supports '<module>:implement' (got {raw!r}); "
            'use resume-stage or continue-review for in-module verification or review')
    return 'module', scope_part, 'implement', scopes.index(scope_part)


def jump_log_heading(target, from_head):
    return f'jump to {target} @ {from_head} — {SKIPPED_STATUS}'


def jump_commit_subject(target):
    return f'execute-plan: jump to {target} ({SKIPPED_STATUS})'


def inspect_jump(d, run_id, target_raw):
    """Validate all human-authorized jump preconditions and return (context_dict, internal_state)."""
    run, record, cwd, gitdir, common, project_id, artifacts, inputs, (parent_home, parent_kind, parent_child_id) = resolve_run(
        run_id,
        allowed_statuses=('failed', 'paused', 'cancelled'),
        status_message='run must be paused, failed, or cancelled before jumping (pause or stop it first)',
        missing_marker_message='missing run artifact run: execute-plan-run.json',
        archon_fn=archon,
        check_runtime=_resolve_parent_runtime,
    )
    _require_unclaimed(gitdir, run_id)

    rev = inputs['rev']
    validate_git(d)
    require(not d.dirty(),
            'working tree or index is dirty; commit, stash, or clean uncommitted changes before jumping')
    plan = d.plan_path(inputs['plan'])
    expected_branch = d.branch(plan, rev)
    require(d.git('branch', '--show-current') == expected_branch,
            'not on the run branch for this plan and revision')
    d.git('cat-file', '-e', f'{rev}:{plan}')

    plan_art = _read_artifact(artifacts, 'plan', required=True)
    require(plan_art == str(plan), 'parent plan artifact disagrees with run inputs')
    partition = _read_artifact(artifacts, 'partition', required=False)
    require(partition is not None,
            'jump requires a completed module partition; finish or accept plan review and sizing first')
    completed = _read_artifact(artifacts, 'completed', required=False)
    if completed is None:
        completed = {}
    prior_skipped = _read_artifact(artifacts, 'skipped', required=False)
    if prior_skipped is None:
        prior_skipped = {}
    head = d.head()

    for intent_key in _COMMIT_INTENT_KEYS:
        intent = _read_artifact(artifacts, intent_key, required=False)
        if intent is not None:
            require(isinstance(intent, dict), f'invalid parent {intent_key} artifact')
            if 'prepare' in intent or head == intent.get('parent'):
                raise ValueError(
                    f'parent run has a pending uncommitted {intent_key}; '
                    'inspect git status and the commit outcome before jumping'
                )

    groups, scopes, resolved, part_base = _validate_partition_and_progress(
        d, rev, partition, completed, prior_skipped, head
    )
    _canonical_plan_matches(plan, partition['reviewed_sha'], head)
    root_run_id, original_limits = _validate_parent_chain(
        gitdir, parent_home, artifacts, parent_kind, parent_child_id, run_id
    )

    target_kind, target_scope, target_stage, target_idx = parse_target(target_raw, scopes, groups)
    normalized_target = f'{target_scope}:{target_stage}'
    resolved_keys = list(resolved)
    resolved_count = len(resolved_keys)

    if target_kind == 'module':
        if target_scope in completed:
            raise ValueError(f'module {target_scope} is already completed; cannot jump backwards')
        if target_scope in prior_skipped:
            raise ValueError(f'module {target_scope} is already marked {SKIPPED_STATUS}; cannot jump backwards')
        if target_idx == resolved_count:
            raise ValueError(
                f'run is already positioned at module {target_scope}; '
                'use archon workflow resume or resume-stage instead of jump'
            )
        require(target_idx > resolved_count, f'invalid jump target {normalized_target}')
        skipped_modules = scopes[resolved_count:target_idx]
        remaining_modules = scopes[target_idx:]
    else:
        require(resolved_count < len(scopes),
                'all modules are already resolved; use archon workflow resume or continue-review for final-plan review')
        skipped_modules = scopes[resolved_count:]
        remaining_modules = []
        code_log = d.plan_dir() / (plan.name[:-len('-plan.md')] + '-code-review.md')
        mod_log = plan.with_name(plan.stem + '-modules.md')
        net_code = d.git_paths('diff', '--name-only', '-z', part_base, head,
                               '--', '.', f':(exclude){code_log}', f':(exclude){mod_log}')
        require(bool(net_code),
                'cannot jump to final-plan:review with no committed code changes since partition base')

    clean_art = _read_artifact(artifacts, 'clean', required=False)
    if (isinstance(clean_art, list) and len(clean_art) == 3
            and clean_art[0] in skipped_modules and clean_art[2] == head):
        raise ValueError(
            f'module {clean_art[0]} already has a clean review commit at HEAD; '
            'resume the run to advance it instead of skipping it'
        )

    modules_state, has_modules_state = _validate_modules_state(
        artifacts, plan, rev, partition, groups, scopes, completed, prior_skipped, head
    )

    code_log = d.plan_dir() / (plan.name[:-len('-plan.md')] + '-code-review.md')
    require_safe_file(code_log, 'unsafe or symlinked code review journal')
    heading = jump_log_heading(normalized_target, head)
    if code_log.exists():
        history = code_log.read_text(encoding='utf-8')
        require(f'\n## {heading}\n' not in history, 'this exact jump is already recorded in the code review journal')

    current_scope_art = _read_artifact(artifacts, 'scope', required=False)
    current_scope = current_scope_art.get('scope') if isinstance(current_scope_art, dict) else None
    current_base = resolved[resolved_keys[-1]] if resolved_keys else part_base
    preserved_commits = int(d.git('rev-list', '--count', f'{current_base}..{head}'))

    parent_status = run['status']
    pause_meta = run.get('metadata', {}).get('operator_pause')
    parent_stopped_at = (
        run.get('completed_at')
        or (pause_meta.get('pausedAt') if isinstance(pause_meta, dict) else None)
        or run.get('last_activity_at')
    )

    active_blocker = _read_artifact(artifacts, 'stage-blocker', required=False)
    pending_recovery = _read_artifact(artifacts, 'recovery', required=False)
    parent_evidence = {
        'status': parent_status,
        'stopped_at': parent_stopped_at,
        'current_scope': current_scope,
        'preserved_commits_ahead_of_base': preserved_commits,
        'had_stage_blocker': isinstance(active_blocker, dict),
        'stage_blocker_category': active_blocker.get('category') if isinstance(active_blocker, dict) else None,
        'had_pending_recovery': isinstance(pending_recovery, dict),
        'pending_recovery_kind': pending_recovery.get('kind') if isinstance(pending_recovery, dict) else None,
    }

    binding = {
        'run_id': run_id,
        'root_run_id': root_run_id,
        'parent_status': parent_status,
        'parent_stopped_at': parent_stopped_at,
        'workspace': str(cwd),
        'git_dir': str(gitdir),
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'target': normalized_target,
        'target_kind': target_kind,
        'target_scope': target_scope,
        'target_stage': target_stage,
        'skipped_modules': skipped_modules,
        'head': head,
        'current_base': current_base,
        'original_limits': original_limits,
        'partition': partition,
        'completed': completed,
        'prior_skipped': prior_skipped,
        'has_modules_state': has_modules_state,
        'modules_state': modules_state,
    }
    token = hashlib.sha256(json.dumps(binding, sort_keys=True).encode('utf-8')).hexdigest()

    skipped_list = ', '.join(skipped_modules)
    conditions = [
        f'Preserves all commits up to {head} ({preserved_commits} commit(s) ahead of {current_base[:12]}) without reverting or rewriting Git history.',
        f'Records {SKIPPED_STATUS} for module(s) [{skipped_list}] in {code_log.name}'
        + (f' and {plan.stem}-modules.md' if has_modules_state else '')
        + ' without claiming verification or code review passed.',
        (f'Starts {normalized_target} with the jump audit commit as its clean base; {target_scope} and all subsequent modules run normal implementation, verification, code review, fixes, and whole-plan integration review.'
         if target_kind == 'module'
         else 'Skips remaining unfinished modules and runs full final-plan integration review and driver verification over the combined change.'),
        'Preserves the parent run, its pinned snapshot, and all prior commits and review logs.'
        + (' Abandons the paused parent run slot before launching the linked jump run.' if parent_status == 'paused' else ''),
    ]
    context = {
        'token': token,
        'run_id': run_id,
        'root_run_id': root_run_id,
        'parent_status': parent_status,
        'parent_stopped_at': parent_stopped_at,
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'head': head,
        'current_scope': current_scope,
        'current_base': current_base,
        'preserved_commits_ahead_of_base': preserved_commits,
        'target': normalized_target,
        'target_kind': target_kind,
        'target_scope': target_scope,
        'target_stage': target_stage,
        'skipped_modules': skipped_modules,
        'completed_modules': list(completed),
        'previously_skipped_modules': list(prior_skipped),
        'remaining_modules': remaining_modules,
        'original_limits': original_limits,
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
        'prior_skipped': prior_skipped,
        'modules_state': modules_state,
        'has_modules_state': has_modules_state,
        'parent_evidence': parent_evidence,
        'prior_resolved_count': resolved_count + len(skipped_modules),
    }
    return context, state


def _publish_claim(claim_path, claim_bytes):
    with tempfile.TemporaryDirectory(dir=claim_path.parent) as tmp:
        pending = Path(tmp) / 'claim.json'
        pending.write_bytes(claim_bytes)
        try:
            os.link(pending, claim_path)
        except FileExistsError:
            raise ValueError('run already has a stage jump; inspect that child run instead') from None


def execute_jump(d, args):
    """Validate, atomically claim, snapshot, abandon paused slot if needed, and launch the jump run."""
    pre_ctx, pre_state = inspect_jump(d, args.run, args.target)
    if args.context is not None:
        require(pre_ctx['token'] == args.context,
                'jump context changed since inspection; re-run jump-context and confirm again')

    gitdir = pre_state['gitdir']
    with _jump_lock(d, gitdir) as jump_root:
        ctx, state = inspect_jump(d, args.run, args.target)
        if args.context is not None:
            require(ctx['token'] == args.context,
                    'jump context changed since inspection; re-run jump-context and confirm again')

        env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}
        jump_id = hashlib.sha256(
            f"{ctx['token']}:{args.reason}:{args.authorized_by}:{args.executed_by}".encode('utf-8')
        ).hexdigest()[:24]
        jump_dir = _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / jump_id)
        require(not jump_dir.exists(), f'stage jump {jump_id} already exists')

        with tempfile.TemporaryDirectory(dir=jump_root) as tmp:
            staged_dir = Path(tmp) / 'staged'
            staged_dir.mkdir()
            wc.build_pinned_runtime(
                d.HOME, d.TEMPLATES, d.WORKFLOWS, staged_dir / 'runtime', ctx['original_limits'],
                rewrite=True, env=env, run_fn=subprocess.run,
            )

            created_at = datetime.now(timezone.utc).isoformat()
            record = {
                'jump_id': jump_id,
                'parent_run_id': ctx['run_id'],
                'root_run_id': ctx['root_run_id'],
                'token': ctx['token'],
                'created_at': created_at,
                'authorization': {
                    'status': SKIPPED_STATUS,
                    'reason': args.reason,
                    'authorized_by': args.authorized_by,
                    'executed_by': args.executed_by,
                    'execution': args.execution,
                },
                'target': ctx['target'],
                'target_kind': ctx['target_kind'],
                'target_scope': ctx['target_scope'],
                'target_stage': ctx['target_stage'],
                'skipped_modules': ctx['skipped_modules'],
                'plan': ctx['plan'],
                'rev': ctx['rev'],
                'branch': ctx['branch'],
                'from_head': ctx['head'],
                'current_base': ctx['current_base'],
                'original_limits': ctx['original_limits'],
                'partition': state['partition'],
                'completed': state['completed'],
                'prior_skipped': state['prior_skipped'],
                'modules_state': state['modules_state'],
                'has_modules_state': state['has_modules_state'],
                'parent_evidence': state['parent_evidence'],
                'prior_resolved_count': state['prior_resolved_count'],
            }
            (staged_dir / 'record.json').write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding='utf-8')

            claim_dir = _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / 'by-parent')
            claim_dir.mkdir(parents=True, exist_ok=True)
            claim_path = claim_dir / f"{ctx['run_id']}.json"
            claim_bytes = json.dumps({
                'jump_id': jump_id,
                'parent_run_id': ctx['run_id'],
                'root_run_id': ctx['root_run_id'],
                'target': ctx['target'],
                'skipped_modules': ctx['skipped_modules'],
                'token': ctx['token'],
                'created_at': created_at,
            }).encode('utf-8')

            staged_dir.rename(jump_dir)
            try:
                _publish_claim(claim_path, claim_bytes)
            except BaseException:
                shutil.rmtree(jump_dir, ignore_errors=True)
                raise

        runtime = jump_dir / 'runtime'
        runs_dir = state['runs_dir']
        before_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()

    print(
        f"Jump: {jump_id}\nParent run: {ctx['run_id']} ({ctx['parent_status']})\n"
        f"Target: {ctx['target']}\n"
        f"Skipped ({SKIPPED_STATUS}): {', '.join(ctx['skipped_modules'])}\n"
        f"Authorized by: {args.authorized_by} ({args.execution})\n"
        f"Pinned runtime: {runtime}",
        flush=True,
    )

    if ctx['parent_status'] == 'paused':
        try:
            subprocess.run(['archon', 'workflow', 'abandon', ctx['run_id']], check=True, env=env)
        except BaseException:
            with _jump_lock(d, gitdir):
                claim_path.unlink(missing_ok=True)
                shutil.rmtree(jump_dir, ignore_errors=True)
            raise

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
             '--input', f'jump={jump_id}'],
            check=True, env=env,
        )
    except OSError:
        with _jump_lock(d, gitdir):
            claim_path.unlink(missing_ok=True)
            shutil.rmtree(jump_dir, ignore_errors=True)
        raise
    except BaseException:
        claimed = (jump_dir / 'claimed-run.json').exists()
        after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
        if not claimed and after_runs <= before_runs:
            with _jump_lock(d, gitdir):
                if not (jump_dir / 'claimed-run.json').exists():
                    claim_path.unlink(missing_ok=True)
                    shutil.rmtree(jump_dir, ignore_errors=True)
        raise
    return None


def _build_jump_audit_entry(d, record, heading):
    auth = record['authorization']
    if auth['execution'] == 'on-behalf' and auth['executed_by'] != auth['authorized_by']:
        actor_line = f"{auth['authorized_by']} (executed by {auth['executed_by']})"
    else:
        actor_line = f"{auth['authorized_by']} ({auth['execution']})"
    decision_payload = {
        'status': SKIPPED_STATUS,
        'jump_id': record['jump_id'],
        'parent_run_id': record['parent_run_id'],
        'root_run_id': record['root_run_id'],
        'target': record['target'],
        'target_kind': record['target_kind'],
        'target_scope': record['target_scope'],
        'target_stage': record['target_stage'],
        'skipped_modules': record['skipped_modules'],
        'from_head': record['from_head'],
        'current_base': record['current_base'],
        'created_at': record['created_at'],
        'authorization': auth,
        'parent_evidence': record.get('parent_evidence'),
    }
    return (
        f'\n## {heading}\n\n'
        f'Versions: execute-plan {d.version()}\n'
        f'Action: {SKIPPED_STATUS} (human-authorized stage jump)\n'
        f"Skipped modules: {', '.join(record['skipped_modules'])}\n"
        f"Target stage: {record['target']}\n"
        f'Authorized by: {actor_line}\n'
        f"Reason: {pm.collapse(auth['reason'])}\n\n"
        'This is an explicit human-authorized skip, not a passing verification or clean code review. '
        'Decision and run evidence:\n\n'
        + '    ' + json.dumps(decision_payload, sort_keys=True, ensure_ascii=False) + '\n'
    )


def _resume_jump_prepare(d, intent):
    """Continue only our exact jump audit journal and modules-file update; never reset user edits."""
    d.require_branch()
    error = 'pending jump commit no longer matches; inspect the checkout'
    path = d.code_journal()
    has_modules = intent.get('modules_state') is not None
    mpath = d.modules_journal()
    prep = intent.get('prepare')
    validate_append_prep(d, prep, error)
    if has_modules:
        validate_replace_prep(d, prep, error, prefix='modules_')
    d.require(d.head() == intent['parent']
              and prep['candidate'] == d.git('rev-parse', f"{intent['parent']}^{{tree}}"), error)

    pending = prepare_append_file(d, path, intent['parent'], prep, '.execute-plan-jump-', error)
    if has_modules:
        next_state = intent['modules_state']
        prior = subprocess.check_output(['git', 'cat-file', 'blob', f"{intent['parent']}:{mpath}"])
        mbytes = pm.render_with_prior(next_state, prior, error)
        m_pending = prepare_replace_file(d, mpath, intent['parent'], mbytes, prep,
                                         '.execute-plan-modules-', error, prefix='modules_')
    else:
        next_state = None
        mbytes = None
        m_pending = None

    require_safe_file(path, error)
    allowed_dirty = {str(path), str(mpath)} if has_modules else {str(path)}
    d.require(d.head() == intent['parent'] and d.dirty() <= allowed_dirty, error)
    data, digest, entry, written = check_append_state(d, path, prep, error)
    if has_modules:
        _, mdigest = check_replace_state(d, mpath, prep, error, prefix='modules_')
    else:
        mdigest = None

    candidate = prep['candidate']
    stage_spec = {path: (prep['git_mode'], None)}
    if has_modules:
        stage_spec[mpath] = (prep['modules_git_mode'], None)

    def write_files():
        finish_append_file(d, path, pending, data, digest, entry, written, prep, error)
        if has_modules:
            finish_replace_file(d, mpath, m_pending, mdigest, mbytes, prep, error, prefix='modules_')

    def verify_tree(tree):
        journal_bytes = path.read_bytes()
        d.require(hashlib.sha256(journal_bytes).hexdigest() == prep['after'], error)
        staged_journal = subprocess.check_output(['git', 'cat-file', 'blob', f'{tree}:{path}'])
        d.require(staged_journal in (journal_bytes, journal_bytes.replace(b'\r\n', b'\n')),
                  'staged review journal differs from expected evidence')
        if has_modules:
            content = mpath.read_bytes()
            d.require(hashlib.sha256(content).hexdigest() == prep['modules_after'], error)
            return pm.verified_staged_modules(tree, mpath, content, next_state)
        return None

    files_ready = (digest == prep['after']) and (not has_modules or mdigest == prep['modules_after'])
    after_digests = [(path, prep['after'])] + ([(mpath, prep['modules_after'])] if has_modules else [])
    expected, state = stage_prepared_files(
        d, candidate, stage_spec, files_ready, write_files, error,
        verify_tree=verify_tree, after_digests=after_digests,
    )
    final_intent = {k: v for k, v in intent.items() if k != 'prepare'} | {
        'tree': expected,
        'modules_state': state,
    }
    finalize_staged_commit(d, 'jump-commit', final_intent, intent['parent'], expected, intent['subject'])
    return state


def _commit_jump_audit(d, record):
    """Prepare, resume, or verify the write-ahead Git commit recording skipped_by_human."""
    subject = jump_commit_subject(record['target'])
    heading = jump_log_heading(record['target'], record['from_head'])
    state = None
    if d.file_for('jump-commit').exists():
        intent = d.load('jump-commit')
        d.require(isinstance(intent, dict)
                  and intent.get('parent') == record['from_head']
                  and intent.get('subject') == subject
                  and intent.get('jump_id') == record['jump_id']
                  and intent.get('target') == record['target']
                  and intent.get('skipped_modules') == record['skipped_modules'],
                  'pending jump commit disagrees with jump record')
        if d.head() == intent['parent']:
            if 'prepare' not in intent:
                raise_if_hook_pending(d, intent, 'jump', subject, 'pending jump commit disagrees with jump record')
        else:
            verify_committed_intent(d, intent, subject,
                                    'HEAD does not match the pending jump commit; inspect the checkout')
            state = intent.get('modules_state')
            return state, d.head()
    else:
        d.require(d.head() == record['from_head'], 'jump HEAD no longer matches the authorized commit')
        d.require(not d.dirty(), 'dirty jump start')
        path = d.code_journal()
        require_safe_file(path, 'unsafe review journal path')
        if path.exists():
            prior = subprocess.check_output(['git', 'cat-file', 'blob', f"{record['from_head']}:{path}"])
            working = path.read_bytes()
            d.require(working == prior or working.replace(b'\r\n', b'\n') == prior,
                      'working code review journal differs from committed state')
            d.require(f'\n## {heading}\n' not in working.decode('utf-8'),
                      'jump audit entry is already recorded in code review journal')
            data = working
        else:
            data = None
        entry = _build_jump_audit_entry(d, record, heading)
        check_git_blob(d, path, (data or b'') + entry.encode('utf-8'),
                       'Git filter changes review journal evidence; inspect attributes')

        if record.get('has_modules_state') and record.get('modules_state') is not None:
            mpath = d.modules_journal()
            auth = record['authorization']
            skip_info = {
                'head': record['from_head'],
                'target': record['target'],
                'authorized_by': auth['authorized_by'],
                'executed_by': auth['executed_by'],
                'execution': auth['execution'],
                'reason': auth['reason'],
                'jump_id': record['jump_id'],
                'parent_run_id': record['parent_run_id'],
                'recorded_at': record['created_at'],
                'log_heading': heading,
            }
            mbytes, next_state = pm.prepare_skip_update(
                mpath, record['modules_state'], record['from_head'], record['skipped_modules'], skip_info
            )
            check_git_blob(d, mpath, mbytes, pm.MODULES_FILTER_ERROR)
            prep = build_append_prep(d, path, data, entry,
                                     extra=build_replace_prep(d, mpath, mbytes, prefix='modules_'))
        else:
            next_state = None
            prep = build_append_prep(d, path, data, entry)

        intent = {
            'parent': record['from_head'],
            'subject': subject,
            'jump_id': record['jump_id'],
            'target': record['target'],
            'skipped_modules': record['skipped_modules'],
            'prepare': prep,
            'modules_state': next_state,
        }
        d.store('jump-commit', intent)

    try:
        state = _resume_jump_prepare(d, intent)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise d.git_failure(exc) from exc
    return state, d.head()


def seed_jump(d, plan, rev, jump_id):
    """Consume a private jump authorization inside intake, commit skipped_by_human audit, and seed child artifacts."""
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    require(isinstance(jump_id, str) and bool(_ID_RE.fullmatch(jump_id)), 'invalid jump identifier')
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
    jump_dir = _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / jump_id)
    expected_runtime = _no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / jump_id / 'runtime').resolve()
    require(d.HOME.resolve() == expected_runtime
            and absolute(os.environ['INPUTS_HOME']) == expected_runtime,
            'stage jump must run from its private pinned runtime')

    record = _read_json_file(jump_dir / 'record.json', required=True, label='jump record')
    require(isinstance(record, dict)
            and record.get('jump_id') == jump_id
            and record.get('plan') == str(plan)
            and record.get('rev') == rev
            and record.get('branch') == d.branch(plan, rev),
            'jump record does not match the approved plan or branch')
    require(d.git('branch', '--show-current') == record['branch'], 'not on the expected jump branch')

    d.store('plan', str(plan))
    identity = run_identity(d)
    d.store('run', identity)

    # Only retries of this exact Archon run's intake may reuse the private jump authorization.
    d.claim_run_authorization(jump_dir / 'claimed-run.json',
                              'jump authorization belongs to a different run')

    _canonical_plan_matches(plan, record['partition']['reviewed_sha'], d.head())
    updated_modules_state, jump_commit = _commit_jump_audit(d, record)

    # Never carry over scope, verified, implemented, verification, clean, recovery, replacement,
    # code-commit, fix-receipt, stage-blocker, or stage-resume from the parent run.
    if not d.file_for('jump').exists():
        skipped_map = dict(record.get('prior_skipped') or {})
        for scope in record['skipped_modules']:
            skipped_map[scope] = {
                'status': SKIPPED_STATUS,
                'jump_id': record['jump_id'],
                'parent_run_id': record['parent_run_id'],
                'target': record['target'],
                'from_head': record['from_head'],
                'jump_commit': jump_commit,
                'recorded_at': record['created_at'],
                'authorization': record['authorization'],
            }
        d.store('partition', record['partition'])
        d.store('completed', record['completed'])
        d.store('skipped', skipped_map)
        if record.get('has_modules_state') and updated_modules_state is not None:
            d.store('modules-state', updated_modules_state)
        d.store('jump', {
            'jump_id': record['jump_id'],
            'parent_run_id': record['parent_run_id'],
            'root_run_id': record['root_run_id'],
            'authorization': record['authorization'],
            'target': record['target'],
            'target_kind': record['target_kind'],
            'target_scope': record['target_scope'],
            'target_stage': record['target_stage'],
            'skipped_modules': record['skipped_modules'],
            'from_head': record['from_head'],
            'jump_commit': jump_commit,
            'original_limits': record['original_limits'],
            'has_modules_state': record['has_modules_state'],
            'prior_resolved_count': record['prior_resolved_count'],
        })
    return str(plan)


def dispatch(d, command, *argv):
    args = arguments(command, argv)
    try:
        if command == 'jump-context':
            ctx, _ = inspect_jump(d, args.run, args.target)
            return ctx
        return execute_jump(d, args)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f'incomplete Archon run or jump metadata: {exc}') from exc
