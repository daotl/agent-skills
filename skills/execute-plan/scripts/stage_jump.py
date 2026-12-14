"""Human-authorized stage jump with explicit skipped_by_human audit trail."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess

from acceptance_cli import (
    GIT_OVERRIDES,
    absolute,
    archon,
    require,
    resolve_run,
    validate_run_uuid,
)
from journal_commit import (
    build_append_prep,
    build_replace_prep,
    check_git_blob,
    raise_if_hook_pending,
    require_safe_file,
    verify_committed_intent,
)
import linked_run as lr
from plan_acceptance import run_identity, validate_git
import plan_modules as pm
from review_commits import stage_journal_and_modules_commit
import workflow_config as wc


JUMP_DIR_NAME = lr.JUMP_DIR_NAME
SKIPPED_STATUS = pm.SKIPPED_STATUS
_COMMIT_INTENT_KEYS = ('partition-commit', 'plan-commit', 'acceptance-commit', 'code-commit', 'jump-commit')


def _clean_actor(raw, flag):
    require(isinstance(raw, str), f'{flag} must be a string')
    require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in raw),
            f'{flag} cannot contain control characters or newlines')
    return pm.collapse(raw)


def jump_actors(args):
    """Validate jump attribution: direct human (omitted or --authorized-by alone) or distinct on-behalf pair."""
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
        parser.add_argument(
            '--context',
            help='binding token from jump-context (required for on-behalf execution; optional for direct human)',
        )
        parser.add_argument('--reason', required=True, help='human reason for skipping earlier unfinished module(s)')
        parser.add_argument('--authorized-by', help='human who authorized this stage jump')
        parser.add_argument('--executed-by', help='agent executing on behalf of that human (omit for direct human)')
    args = parser.parse_args(argv)
    validate_run_uuid(args.run)
    require(isinstance(args.target, str) and args.target.strip(), '--to target must be nonempty')
    args.target = args.target.strip()
    if command == 'jump':
        jump_actors(args)
        require(args.execution != 'on-behalf' or args.context is not None,
                'on-behalf jump requires --context TOKEN from jump-context')
        require(isinstance(args.reason, str) and args.reason.strip(), 'nonempty --reason required')
        args.reason = args.reason.strip()
        if args.context is not None:
            require(isinstance(args.context, str) and args.context.strip(), '--context cannot be empty')
            args.context = args.context.strip()
    return args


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
        check_runtime=lr.resolve_parent_runtime,
    )
    lr.require_unclaimed(gitdir, run_id)

    rev = inputs['rev']
    validate_git(d)
    require(not d.dirty(),
            'working tree or index is dirty; commit, stash, or clean uncommitted changes before jumping')
    plan = d.plan_path(inputs['plan'])
    expected_branch = d.branch(plan, rev)
    require(d.git('branch', '--show-current') == expected_branch,
            'not on the run branch for this plan and revision')
    d.git('cat-file', '-e', f'{rev}:{plan}')

    plan_art = lr.read_artifact(artifacts, 'plan', required=True)
    require(plan_art == str(plan), 'parent plan artifact disagrees with run inputs')
    partition = lr.read_artifact(artifacts, 'partition', required=False)
    require(partition is not None,
            'jump requires a completed module partition; finish or accept plan review and sizing first')
    completed = lr.read_artifact(artifacts, 'completed', required=False)
    if completed is None:
        completed = {}
    prior_skipped = lr.read_artifact(artifacts, 'skipped', required=False)
    if prior_skipped is None:
        prior_skipped = {}
    head = d.head()

    for intent_key in _COMMIT_INTENT_KEYS:
        intent = lr.read_artifact(artifacts, intent_key, required=False)
        if intent is not None:
            require(isinstance(intent, dict), f'invalid parent {intent_key} artifact')
            if 'prepare' in intent or head == intent.get('parent'):
                raise ValueError(
                    f'parent run has a pending uncommitted {intent_key}; '
                    'inspect git status and the commit outcome before jumping'
                )

    groups, scopes, resolved, part_base = lr.validate_partition_and_progress(
        d, rev, partition, completed, prior_skipped, head
    )
    resolved_keys = list(resolved)
    resolved_count = len(resolved_keys)
    current_base = resolved[resolved_keys[-1]] if resolved_keys else part_base

    lr.canonical_plan_matches(plan, partition['reviewed_sha'], head, action_label='jump')
    root_run_id, original_limits, stored_parent = lr.validate_parent_chain(
        gitdir, parent_home, artifacts, parent_kind, parent_child_id, run_id
    )

    code_log, mod_log = wc.plan_journal_paths(plan)
    target_kind, target_scope, target_stage, target_idx = parse_target(target_raw, scopes, groups)
    normalized_target = f'{target_scope}:{target_stage}'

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

    clean_art = lr.read_artifact(artifacts, 'clean', required=False)
    if (isinstance(clean_art, list) and len(clean_art) == 3
            and clean_art[0] in skipped_modules and clean_art[2] == head):
        raise ValueError(
            f'module {clean_art[0]} already has a clean review commit at HEAD; '
            'resume the run to advance it instead of skipping it'
        )

    active_scope = scopes[resolved_count]
    code_log_blob = lr.trusted_code_log_blob(
        d, artifacts, plan, active_scope, current_base, head, stored_parent=stored_parent
    )
    lr.validate_preserved_commits_and_config(
        d, plan, rev, part_base, current_base, head, expected_code_log_blob=code_log_blob
    )

    if target_kind == 'final':
        net_code = d.git_paths('diff', '--name-only', '-z', part_base, head,
                               '--', '.', f':(exclude){code_log}', f':(exclude){mod_log}')
        require(bool(net_code),
                'cannot jump to final-plan:review with no committed code changes since partition base')

    modules_state, has_modules_state = lr.validate_modules_state(
        artifacts, plan, rev, partition, groups, scopes, completed, prior_skipped, head
    )

    require_safe_file(code_log, 'unsafe or symlinked code review journal')
    heading = jump_log_heading(normalized_target, head)
    if code_log.exists():
        history = code_log.read_text(encoding='utf-8')
        require(f'\n## {heading}\n' not in history, 'this exact jump is already recorded in the code review journal')

    current_scope_art = lr.read_artifact(artifacts, 'scope', required=False)
    current_scope = current_scope_art.get('scope') if isinstance(current_scope_art, dict) else None
    preserved_commits = int(d.git('rev-list', '--count', f'{current_base}..{head}'))

    parent_status = run['status']
    pause_meta = run.get('metadata', {}).get('operator_pause')
    parent_stopped_at = (
        run.get('completed_at')
        or (pause_meta.get('pausedAt') if isinstance(pause_meta, dict) else None)
        or run.get('last_activity_at')
    )

    active_blocker = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    pending_recovery = lr.read_artifact(artifacts, 'recovery', required=False)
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
        'code_log_blob': code_log_blob,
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
        'code_log_blob': code_log_blob,
        'parent_evidence': parent_evidence,
        'prior_resolved_count': resolved_count + len(skipped_modules),
    }
    return context, state


def execute_jump(d, args):
    """Validate, atomically claim, snapshot, abandon paused slot if needed, and launch the jump run."""
    return lr.stage_and_dispatch_child_run(
        d,
        dir_name=JUMP_DIR_NAME,
        kind_label='stage jump',
        input_key='jump',
        inspect_fn=lambda: inspect_jump(d, args.run, args.target),
        expected_context=args.context,
        context_mismatch_message='jump context changed since inspection; re-run jump-context and confirm again',
        id_seed_fn=lambda ctx: f"{ctx['token']}:{args.reason}:{args.authorized_by}:{args.executed_by}",
        limits_fn=lambda ctx: (ctx['original_limits'], None),
        build_record_fn=lambda jump_id, ctx, state, created_at: {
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
            'code_log_blob': state['code_log_blob'],
            'original_limits': ctx['original_limits'],
            'partition': state['partition'],
            'completed': state['completed'],
            'prior_skipped': state['prior_skipped'],
            'modules_state': state['modules_state'],
            'has_modules_state': state['has_modules_state'],
            'parent_evidence': state['parent_evidence'],
            'prior_resolved_count': state['prior_resolved_count'],
        },
        build_claim_fn=lambda jump_id, ctx, created_at: {
            'jump_id': jump_id,
            'parent_run_id': ctx['run_id'],
            'root_run_id': ctx['root_run_id'],
            'target': ctx['target'],
            'skipped_modules': ctx['skipped_modules'],
            'token': ctx['token'],
            'created_at': created_at,
        },
        already_claimed_message='run already has a stage jump; inspect that child run instead',
        summary_fn=lambda jump_id, ctx, runtime: (
            f"Jump: {jump_id}\nParent run: {ctx['run_id']} ({ctx['parent_status']})\n"
            f"Target: {ctx['target']}\n"
            f"Skipped ({SKIPPED_STATUS}): {', '.join(ctx['skipped_modules'])}\n"
            f"Authorized by: {args.authorized_by} ({args.execution})\n"
            f"Pinned runtime: {runtime}"
        ),
        abandon_run_id_fn=lambda ctx: ctx['run_id'] if ctx['parent_status'] == 'paused' else None,
        ensure_ascii=False,
    )


def _build_jump_audit_entry(d, record, heading):
    auth = record['authorization']
    auth_by = pm.collapse(auth['authorized_by'])
    exec_by = pm.collapse(auth['executed_by'])
    execution = pm.collapse(auth['execution'])
    if execution == 'on-behalf' and exec_by != auth_by:
        actor_line = f'{auth_by} (executed by {exec_by})'
    else:
        actor_line = f'{auth_by} ({execution})'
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
    return stage_journal_and_modules_commit(
        d, intent, intent_key='jump-commit', tmp_prefix='.execute-plan-jump-',
        error='pending jump commit no longer matches; inspect the checkout',
        require_modules=False,
    )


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
    require(isinstance(jump_id, str) and bool(lr.CHILD_ID_RE.fullmatch(jump_id)), 'invalid jump identifier')
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
    jump_dir = lr.no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / jump_id)
    expected_runtime = lr.no_symlink_components(gitdir, Path(JUMP_DIR_NAME) / jump_id / 'runtime').resolve()
    require(d.HOME.resolve() == expected_runtime
            and absolute(os.environ['INPUTS_HOME']) == expected_runtime,
            'stage jump must run from its private pinned runtime')

    record = lr.read_json_file(jump_dir / 'record.json', required=True, label='jump record')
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

    require(isinstance(record.get('from_head'), str) and bool(lr.REV_RE.fullmatch(record['from_head']))
            and isinstance(record.get('current_base'), str) and bool(lr.REV_RE.fullmatch(record['current_base']))
            and 'code_log_blob' in record
            and (record['code_log_blob'] is None
                 or (isinstance(record['code_log_blob'], str) and bool(lr.REV_RE.fullmatch(record['code_log_blob'])))),
            'jump record is missing a valid commit or code_log_blob baseline')

    head = d.head()
    lr.canonical_plan_matches(plan, record['partition']['reviewed_sha'], head, action_label='jump')
    part_base = d.partition_base(record['partition'])
    pre_jump_head = (
        record['from_head']
        if (d.file_for('jump-commit').exists() and head != record['from_head'])
        else head
    )
    lr.validate_preserved_commits_and_config(
        d, plan, rev, part_base, record['current_base'], pre_jump_head,
        expected_code_log_blob=record['code_log_blob'],
    )
    if head != pre_jump_head:
        lr.require_config_unchanged(d, rev, head)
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
