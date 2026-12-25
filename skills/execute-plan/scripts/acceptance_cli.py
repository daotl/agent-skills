"""Operator entry point: resolve a stopped Archon 0.18 run before loading its pinned driver."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

from plan_acceptance import NOT_RUN_CLASS_ERROR, PREFLIGHT_CONFLICT, preflight_conflict
from workflow_config import plan_exhaustion_messages, read_pinned_limit


UNSUPPORTED = 'unsupported run: this run lacks the new pinned plan-acceptance runtime or intake record; old runs cannot be migrated'
GIT_OVERRIDES = frozenset({
    'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE',
    'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE',
})
REV_RE = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')


def require(value, message):
    if not value:
        raise ValueError(message)


def validate_run_uuid(raw):
    try:
        valid = str(UUID(raw)) == raw
    except ValueError:
        valid = False
    require(valid, '--run needs a full canonical Archon run UUID')
    return raw


def decision_options(parser, required=False, *, reason_help=None, authorized_help='human who authorized this exact plan'):
    parser.add_argument('--reason', required=required, help=reason_help)
    parser.add_argument('--authorized-by', help=authorized_help)
    parser.add_argument('--executed-by', help='agent acting for that human; omit both names for direct execution')


def actors(args):
    a, e = args.authorized_by, args.executed_by
    if a is None and e is None:
        args.authorized_by = args.executed_by = 'direct-human'
    else:
        require(a and e and a.strip() and e.strip() and a.strip() != e.strip() and
                'direct-human' not in (a.strip(), e.strip()),
                'on-behalf execution requires distinct --authorized-by HUMAN and --executed-by AGENT')


def approval(argv):
    parser = argparse.ArgumentParser(prog='execute_plan.py approve PLAN REV', allow_abbrev=False)
    parser.add_argument('--accept-plan', action='store_true', help='explicitly accept this revision without plan review')
    decision_options(parser)
    args = parser.parse_args(argv)
    if not args.accept_plan:
        require(not argv, 'approval decision options require --accept-plan')
        return None
    require(args.reason and args.reason.strip(), '--accept-plan requires a nonempty --reason')
    actors(args)
    return dict(reason=args.reason, authorized_by=args.authorized_by, executed_by=args.executed_by)


def arguments(command, argv):
    parser = argparse.ArgumentParser(prog=f'execute_plan.py {command}', allow_abbrev=False,
        description='Run from the exact stopped execute-plan worktree root. For product decisions add a new prose line outside fences: Decision: <question> => <answer> (copy the exact question, including internal whitespace).')
    parser.add_argument('--run', required=True, help='full Archon workflow run UUID')
    if command == 'accept-plan':
        parser.add_argument('--context', required=True)
        decision_options(parser, required=True)
    args = parser.parse_args(argv)
    validate_run_uuid(args.run)
    if command == 'accept-plan':
        actors(args)
        require(args.context.strip() and args.reason.strip(), 'nonempty context and reason required')
    return args


def archon(*args):
    try:
        p = subprocess.run(['archon', *args, '--json'], capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Archon lookup timed out; check the run status before retrying') from exc
    require(p.returncode == 0, p.stderr.strip() or p.stdout.strip() or 'Archon lookup failed')
    return json.loads(p.stdout)


def git_path(cwd, flag):
    return Path(subprocess.check_output(['git', '-C', str(cwd), 'rev-parse', '--path-format=absolute', flag], text=True).rstrip('\n')).resolve()


def absolute(value):
    require(isinstance(value, str) and Path(value).is_absolute(), 'Archon returned an invalid path')
    return Path(value).resolve()


def _is_plan_blocker_stop(error, artifacts):
    blocker_path = artifacts / 'execute-plan-stage-blocker.json'
    plan_commit_path = artifacts / 'execute-plan-plan-commit.json'
    if plan_commit_path.exists() or not blocker_path.is_file() or blocker_path.is_symlink():
        return False
    if 'diagnostics=' not in error and 'diagnostics: ' not in error:
        return False
    try:
        blocker = json.loads(blocker_path.read_text())
    except (OSError, ValueError):
        return False
    return isinstance(blocker, dict) and str(blocker.get('stage') or '').startswith('review_plan.')


def stopped(run, record, artifacts, max_plan_rounds=None):
    failed = [n for n in record['nodes'] if n['state'] == 'failed']
    first = record['first_failed_node']
    eligible = 'not stopped at an eligible plan-review failure or confirmed final findings round'
    require(first in ('review_plan.plan_review', 'review_plan.plan_receipt', 'review_plan.plan_sha',
                      'review_plan.plan_result', 'review_plan.plan_route', 'review_plan.plan_method'), eligible)
    nodes = {n['node_id']: n for n in failed}
    require(len(failed) == 2 and set(nodes) == {'review_plan', first} and
            nodes['review_plan']['failure_kind'] == 'child_failed', 'ambiguous stopped review node')
    error = nodes[first].get('error', '')
    require(isinstance(error, str), 'invalid Archon failure error')
    recovery = artifacts / 'execute-plan-recovery.json'
    reason = 'plan review failed'
    provenance = {}
    if first == 'review_plan.plan_receipt':
        # A stale recovery file must not mask a later unrelated Git/hook failure at the same node.
        semantic_recovery = ('; recovery: ' in error
                             and 'execute-plan-recovery.json; inspect the receipt' in error
                             and recovery.is_file())
        blocker_stop = _is_plan_blocker_stop(error, artifacts)
        require(semantic_recovery or blocker_stop, 'not a semantic review-receipt stop')
        reason = 'semantic review-receipt stop' if semantic_recovery else 'blocked plan review receipt'
        message = error.rstrip().removeprefix("Bash node 'plan_receipt' failed [exit 1]: ")
        detail, _, tail = message.partition('; recovery: ')
        if detail == NOT_RUN_CLASS_ERROR:
            reported = tail.partition('; inspect the receipt')[0]
            require(Path(reported).name == recovery.name and not recovery.is_symlink()
                    and absolute(reported) == recovery.resolve(), 'preflight recovery path mismatch')
            provenance['failure_category'] = PREFLIGHT_CONFLICT
    elif first in ('review_plan.plan_route', 'review_plan.plan_method'):
        if _is_plan_blocker_stop(error, artifacts):
            reason = 'blocked plan review stage'
        elif (not (artifacts / 'execute-plan-plan-commit.json').exists()
              and recovery.is_file() and not recovery.is_symlink()):
            if 'review inputs changed; repeat recovery review' in error and (artifacts / 'execute-plan-replacement.json').is_file():
                reason = 'stale replacement review'
            elif first == 'review_plan.plan_method' and 'blocked review: inspect recovery artifact and supply a fresh review' in error:
                reason = 'missing replacement review'
            else:
                raise ValueError(eligible)
        else:
            raise ValueError(eligible)
    elif first == 'review_plan.plan_sha':
        message = error.rstrip().removeprefix("Bash node 'plan_sha' failed [exit 1]: ")
        require(recovery.is_file() and not recovery.is_symlink(), eligible)
        # Archon may retain an unresolved root (e.g. /var instead of /private/var on macOS).
        prefix = 'inspect interrupted draft and re-review; recovery: '
        if message.startswith(prefix):
            reported = Path(message.removeprefix(prefix))
            require(reported.name == recovery.name and absolute(str(reported)) == recovery, eligible)
            reason = 'interrupted plan draft'
        elif message == 'review inputs changed; repeat recovery review':
            require((artifacts / 'execute-plan-replacement.json').is_file(), eligible)
            reason = 'stale replacement review'
        else:
            require(message == 'blocked review: inspect recovery artifact and supply a fresh review', eligible)
            reason = 'missing replacement review'
    elif first == 'review_plan.plan_result':
        # Replay can reach the final commit before the final iteration. The pinned driver verifies the chain.
        require(type(max_plan_rounds) is int and max_plan_rounds >= 1, eligible)
        matched = [msg for msg in plan_exhaustion_messages(max_plan_rounds) if error.rstrip().endswith(msg)]
        require(bool(matched), eligible)
        reason = matched[0]
        rounds = {}
        for round_ in run['loop_rounds']:
            path = round_['loop_group_path']
            if len(path) == 1 and path[0]['groupId'] == 'review_plan':
                iteration = path[0]['iteration']
                require(type(iteration) is int and 1 <= iteration <= max_plan_rounds and iteration not in rounds, eligible)
                rounds[iteration] = round_['nodes']
        require(rounds and any(
            n['state'] == 'completed' and (n['node_id'], n.get('output')) in (
                ('review_plan.plan_commit', 'again'), ('review_plan.plan_route', 'exhausted'))
            for n in rounds[max(rounds)]), eligible)
    # Archon replaces completed_at on each terminal transition. Never expose raw agent stderr.
    completed = run.get('completed_at')
    require(isinstance(completed, str) and completed.strip(), 'missing Archon terminal timestamp')
    try:
        datetime.fromisoformat(completed)
    except ValueError:
        raise ValueError('invalid Archon terminal timestamp') from None
    return dict(node_id=first, reason=reason, completed_at=completed, **provenance,
                error_sha256=hashlib.sha256(error.encode()).hexdigest())


def resolve_run(run_id, *, allowed_statuses=('failed',), status_message=None,
                missing_marker_message=UNSUPPORTED, archon_fn=None, check_runtime=None):
    """Resolve and validate common Archon run, worktree, project, and intake bindings."""
    call_archon = archon if archon_fn is None else archon_fn
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    run = call_archon('workflow', 'get', run_id, '--verbose')
    require(run['id'] == run_id and run['workflow_name'] == 'execute-plan', 'not the exact execute-plan run')
    cwd = Path.cwd().resolve()
    require(cwd == absolute(run['working_path']) == git_path(cwd, '--show-toplevel'), 'invoke from the exact run worktree root')
    gitdir = git_path(cwd, '--absolute-git-dir')
    common = git_path(cwd, '--git-common-dir')
    require(gitdir != common, 'not an isolated execute-plan worktree')
    inputs = run['metadata']['inputs']
    source = run['metadata']['workflow_source']
    runtime_info = check_runtime(gitdir, inputs, source) if check_runtime is not None else None
    require(isinstance(inputs['rev'], str) and bool(REV_RE.fullmatch(inputs['rev'])),
            'run was not dispatched from the pinned runtime')
    projects = [p for p in call_archon('project', 'list')['projects'] if p['id'] == run['codebase_id'] and p['kind'] == 'repo']
    require(len(projects) == 1, 'run has no unique registered repository')
    project = absolute(projects[0]['default_cwd'])
    require(git_path(project, '--show-toplevel') == project and git_path(project, '--git-common-dir') == common,
            'run project and current repository differ')
    status = run.get('status')
    if status not in allowed_statuses:
        if status == 'running':
            pause_meta = run.get('metadata', {}).get('operator_pause')
            if isinstance(pause_meta, dict) and pause_meta.get('requested'):
                raise ValueError('run is still running (pause requested); wait until archon workflow status shows it paused')
        raise ValueError(status_message or f'run status {status!r} is not eligible (expected {", ".join(allowed_statuses)})')
    expected_artifacts = absolute(run['output_root']) / 'artifacts' / 'runs' / run_id
    record = run.get('terminal_record')
    if status == 'failed':
        require(isinstance(record, dict) and record['run_id'] == run_id and record['status'] == 'failed',
                'no exact terminal failure record')
        artifacts = absolute(record['artifacts']['root'])
        require(artifacts == expected_artifacts and artifacts.is_dir(), 'run artifact root mismatch or missing')
    else:
        if isinstance(record, dict):
            require(record.get('run_id') == run_id and record.get('status') == status,
                    'terminal record disagrees with run status')
            rec_artifacts = (record.get('artifacts') or {}).get('root')
            if rec_artifacts is not None:
                require(absolute(rec_artifacts) == expected_artifacts, 'run artifact root mismatch or missing')
        artifacts = expected_artifacts
        require(artifacts.is_dir(), 'run artifact root mismatch or missing')
    marker = artifacts / 'execute-plan-run.json'
    require(marker.is_file() and not marker.is_symlink(), missing_marker_message)
    import artifact_store as astore
    identity = astore.load_typed(artifacts, 'run', required=True)
    art_dir_val = identity.get('artifacts_dir')
    ws_val = identity.get('workspace')
    git_dir_val = identity.get('git_dir')
    require(
        identity.get('run_id') == run_id
        and isinstance(art_dir_val, str) and absolute(art_dir_val) == artifacts
        and isinstance(ws_val, str) and absolute(ws_val) == cwd
        and isinstance(git_dir_val, str) and absolute(git_dir_val) == gitdir
        and identity.get('rev') == inputs['rev']
        and identity.get('plan') == inputs['plan'],
        'run intake binding mismatch',
    )
    return run, record, cwd, gitdir, common, projects[0]['id'], artifacts, inputs, runtime_info


def resolve_failed_run(run_id, *, failed_message, missing_marker_message=UNSUPPORTED,
                       archon_fn=None, check_runtime=None):
    """Resolve and validate a failed Archon run and its worktree/project/intake bindings."""
    return resolve_run(
        run_id,
        allowed_statuses=('failed',),
        status_message=failed_message,
        missing_marker_message=missing_marker_message,
        archon_fn=archon_fn,
        check_runtime=check_runtime,
    )


def resolve(run_id):
    def _check_runtime(gitdir, inputs, source):
        if inputs.get('switch') is not None:
            import linked_run as lr
            home, parent_kind, _ = lr.resolve_parent_runtime(gitdir, inputs, source)
            require(parent_kind == 'switch', 'run was not dispatched from a pinned switch runtime')
            driver = home / 'scripts' / 'execute_plan.py'
            require((home / 'scripts' / 'acceptance_cli.py').is_file() and driver.is_file(), UNSUPPORTED)
            return home, driver
        home = gitdir / 'execute-plan-runtime'
        driver = home / 'scripts' / 'execute_plan.py'
        require((home / 'scripts' / 'acceptance_cli.py').is_file() and driver.is_file(), UNSUPPORTED)
        require(absolute(inputs['home']) == home and absolute(source['origin']) == home / 'assets',
                'run was not dispatched from the pinned runtime')
        return home, driver

    run, record, _, _, _, _, artifacts, inputs, (home, driver) = resolve_failed_run(
        run_id,
        failed_message='run is not stopped at a failed plan-review stage',
        check_runtime=_check_runtime,
    )
    max_plan_rounds = (read_pinned_limit(home / 'assets', 'review_plan', UNSUPPORTED)
                       if record.get('first_failed_node') == 'review_plan.plan_result' else None)
    return driver, artifacts, inputs, stopped(run, record, artifacts, max_plan_rounds=max_plan_rounds)


def dispatch(command, *argv):
    args = arguments(command, argv)
    try:
        driver, artifacts, inputs, failure = resolve(args.run)
    except (KeyError, TypeError) as exc:
        raise ValueError(f'incomplete Archon run or intake metadata: {exc}') from exc
    # Diagnose a legacy retry without changing the failure provenance used for acceptance.
    conflict = failure.get('failure_category') == PREFLIGHT_CONFLICT
    if failure['node_id'] == 'review_plan.plan_sha' and failure['reason'] == 'missing replacement review':
        saved = json.loads((artifacts / 'execute-plan-recovery.json').read_bytes())
        conflict = (isinstance(saved, dict) and saved.get('kind') == saved.get('scope') == 'plan'
                    and preflight_conflict(saved.get('report'), saved.get('reason')))
    # The installed entrypoint may have changed since dispatch. Load the run's own driver and sibling modules.
    env = dict(os.environ, ARTIFACTS_DIR=str(artifacts), INPUTS_REV=inputs['rev'], INPUTS_PLAN=inputs['plan'], INPUTS_HOME=str(driver.parents[1]))
    params = [] if command == 'acceptance-context' else [args.context, args.reason, args.authorized_by, args.executed_by]
    # -I excludes the worktree, inherited PYTHONPATH and user site packages. Never pass user text as Python source.
    invoke = '''import json, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import execute_plan as d
import acceptance_cli as cli
if not (hasattr(d, 'acceptance_status') and hasattr(d, 'accept_plan')):
    sys.exit(sys.argv[3])
try:
    args, run_id, driver, artifacts, inputs, failure, conflict = json.load(sys.stdin)
    if conflict and not hasattr(cli, 'PREFLIGHT_CONFLICT'):
        version = d.version() if hasattr(d, 'version') else 'unknown'
        sys.exit(f'unsupported pinned runtime {version}: cannot accept contradictory not_run peer evidence. '
                 'Resolve prerequisites, obtain a complete review of the current draft with recovery-context '
                 'and supply-review, then resume the same run. For an edited draft, independently verify and report '
                 'the findings addressed by those edits before re-reviewing the new HEAD. '
                 'Do not edit the snapshot or recovery JSON.')
    if sys.argv[2] == 'acceptance-context':
        result = d.acceptance_status(failure)
    else:
        expected = (Path(driver), Path(artifacts), inputs, failure)
        def check(current):
            if current != expected:
                raise ValueError('run changed before acceptance')
        result = d.accept_plan(*args, failure=failure, revalidate=lambda: check(cli.resolve(run_id)))
    print(json.dumps(result))
except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
    sys.exit(str(exc))
'''
    p = subprocess.run([sys.executable, '-IB', '-c', invoke, str(driver.parent), command, UNSUPPORTED],
                       input=json.dumps([params, args.run, str(driver), str(artifacts), inputs, failure, conflict]), capture_output=True, text=True, env=env)
    require(p.returncode == 0, p.stderr.strip() or 'pinned driver failed')
    return json.loads(p.stdout)
