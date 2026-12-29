"""Private worktree, write-ahead launch intent, and one-run intake for adoption."""
from contextlib import ExitStack
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

from acceptance_cli import GIT_OVERRIDES, REV_RE, archon, git_path, require, validate_run_uuid
from journal_commit import require_safe_file
import linked_run as lr
from provider_routing import parse_run_id_from_output
import workflow_config as wc


CLAIMS = lr.ADOPTION_DIR_NAME
RECORD = 'execute-plan-adoption.json'
INTENT = 'execute-plan-adoption-intent.json'
INTAKE = 'execute-plan-adoption-intake.json'
RESULT = 'execute-plan-adoption-launch.json'
RUNTIME = 'execute-plan-runtime'
_ID = re.compile(r'[0-9a-f]{24}')
_TOKEN = re.compile(r'[0-9a-f]{64}')


def _digest(doc):
    return hashlib.sha256(json.dumps(doc, sort_keys=True, separators=(',', ':'), allow_nan=False,
                                     ensure_ascii=False).encode('utf-8')).hexdigest()


def context_token(ctx):
    """Digest the complete canonical JSON preview, excluding only its own token."""
    return _digest({key: value for key, value in ctx.items() if key != 'token'})


def _seal(record):
    return {**record, 'digest': _digest(record)}


def _read(path):
    require_safe_file(path, f'unsafe private adoption file: {path}')
    doc = lr.read_json_file(path, required=False, label='private adoption file')
    require(doc is None and not path.exists() or isinstance(doc, dict), f'invalid private adoption file: {path}')
    return doc


def _sync_dir(path):
    if os.name != 'nt':
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _publish(path, payload):
    """Idempotent write-once publication; flush file and directory before proceeding."""
    existing = _read(path)
    if existing is not None:
        require(existing == payload, f'conflicting private adoption file: {path}')
    else:
        fd, name = tempfile.mkstemp(dir=path.parent, prefix='.adoption-')
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                json.dump(payload, stream, sort_keys=True, ensure_ascii=False, allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            # Callers hold the corresponding launch, parent, or proof lock.
            os.replace(name, path)
        finally:
            Path(name).unlink(missing_ok=True)
    _sync_dir(path.parent)


def _lock(d, path, mode='a+b', **kwargs):
    require_safe_file(path, f'unsafe adoption lock: {path}', required=mode == 'rb')
    return d.exclusive_file_lock(path, mode, **kwargs)


def _git(workspace, *args):
    return subprocess.check_output(['git', '-C', str(workspace), *args], text=True).rstrip('\n')


def _valid_id(adoption_id):
    require(isinstance(adoption_id, str) and _ID.fullmatch(adoption_id), 'invalid adoption identifier')


def _validate_context(ctx, token, authorization):
    require(isinstance(ctx, dict) and isinstance(token, str) and _TOKEN.fullmatch(token)
            and ctx.get('token') == token and context_token(ctx) == token,
            'adoption context changed; inspect again before authorizing')
    require(isinstance(authorization, dict) and ctx.get('authorization') == authorization,
            'adoption authorization does not match the preview')
    plan = ctx.get('plan')
    require(isinstance(plan, str) and plan and not Path(plan).is_absolute() and '..' not in Path(plan).parts,
            'invalid relative adoption plan path')
    require(isinstance(ctx.get('rev'), str) and REV_RE.fullmatch(ctx['rev']), 'invalid adoption revision')


def branch_for(d, plan, rev, adoption_id):
    _valid_id(adoption_id)
    return d.branch(plan, rev) + '-' + adoption_id


def _location(d, ctx):
    adoption_id = ctx['token'][:24]
    branch = branch_for(d, ctx['plan'], ctx['rev'], adoption_id)
    common = Path(ctx['common'])
    primary = d.main_checkout(common)
    anchor = primary or common
    # Reuse the normal approvals' run root, but do not share their single-use branches.
    workspace = anchor.parent / (anchor.name + '-execute-plan-runs') / branch.split('/', 1)[1]
    return adoption_id, branch, workspace


def _parent_writer(cwd, gitdir, linked):
    # Resolve the marker via Archon rather than trusting a caller-supplied artifact path.
    run_id = linked['run_id']
    run = archon('workflow', 'get', run_id, '--verbose')
    require(run.get('id') == run_id and run.get('workflow_name') == 'execute-plan'
            and Path(run.get('working_path', '')).resolve() == cwd,
            'linked adoption parent does not own the destination checkout')
    require(run.get('status') in ('failed', 'cancelled', 'paused', 'completed'),
            'linked adoption parent is not stopped')
    output = Path(run.get('output_root', ''))
    require(output.is_absolute(), 'linked adoption parent has no run output root')
    marker = output.resolve() / 'artifacts' / 'runs' / run_id / 'execute-plan-run.json'
    if linked.get('artifacts') is not None:
        require(Path(linked['artifacts']).resolve() == marker.parent, 'linked adoption parent artifacts changed')
    identity = _read(marker)
    require(identity and identity.get('run_id') == run_id
            and identity.get('git_dir') == str(gitdir) and identity.get('workspace') == str(cwd)
            and identity.get('artifacts_dir') == str(marker.parent), 'linked adoption parent intake mismatch')
    return marker, run.get('codebase_id')


def _reserve_parent(gitdir, parent, reservation):
    claim = lr.parent_claim_path(gitdir, CLAIMS, parent)
    existing = _read(claim)
    if existing is None:
        lr.require_unclaimed(gitdir, parent)
        claim.parent.mkdir(parents=True, exist_ok=True)
        _sync_dir(claim.parent.parent)
        _sync_dir(gitdir)
    require(existing is None or existing == reservation, f'run {parent} already has an adoption claim')
    _publish(claim, reservation)


def _release_parent(gitdir, parent, reservation):
    claim = lr.parent_claim_path(gitdir, CLAIMS, parent)
    if _read(claim) == reservation:
        claim.unlink(missing_ok=True)
        _sync_dir(claim.parent)


def _stage(d, ctx, authorization, adoption_id, branch, workspace, root, parent, parent_gitdir, env):
    cwd, common = Path(ctx['destination']), Path(ctx['common'])
    reservation = dict(adoption_id=adoption_id, token=ctx['token'], parent_run_id=parent,
                       branch=branch, workspace=str(workspace))
    slot = root / (adoption_id + '.json')
    existing = _read(slot)
    if existing is None:
        require(not (workspace.exists() or workspace.is_symlink())
                and not _git(cwd, 'branch', '--list', branch), 'adoption branch or worktree already exists unclaimed')
    require(existing is None or existing == reservation, 'adoption launch reservation mismatch')
    hook_failure = root / (adoption_id + '-checkout-failed.json')
    failed_doc = _read(hook_failure)
    if failed_doc is not None:
        if parent and failed_doc == reservation:
            _release_parent(parent_gitdir, parent, reservation)
        raise ValueError('adoption worktree creation failed; inspect its Git hook outcome before retrying')
    if parent:
        _reserve_parent(parent_gitdir, parent, reservation)
    _publish(slot, reservation)

    repository_intent = root / (adoption_id + '-intent.json')
    intent = _read(repository_intent)
    if intent is not None:
        # This fence survives worktree removal. Never recreate a lost dispatched checkout.
        require(workspace.is_dir(), 'adoption checkout is missing; launch intent retained, no redispatch')
        gitdir = _worktree_gitdir(workspace, common, branch)
        record = _read(gitdir / RECORD)
        require(record is not None and record.get('context') == ctx and record.get('authorization') == authorization
                and record.get('gitdir') == str(gitdir) and record.get('workspace') == str(workspace)
                and record.get('digest') == _digest({k: v for k, v in record.items() if k != 'digest'})
                and intent == _read(gitdir / INTENT) == _intent(record), 'adoption launch intent mismatch')
        return record, False

    cfg = d.committed_config(ctx['rev'])
    rendered_limits = ctx.get('render_limits')
    extra_nodes = ctx.get('extra_nodes')
    limits = dict(wc.loop_limits(cfg, d.CONFIG), **(rendered_limits or {}))
    primary = d.main_checkout(common)
    project, expected = d.archon_project(common, primary, workspace, ctx['rev'], env)
    require(not ctx.get('project_id') or ctx['project_id'] == project, 'adoption destination project changed')
    require(workspace.resolve() == workspace, 'symlinked adoption worktree path')
    if not workspace.exists():
        workspace.parent.mkdir(parents=True, exist_ok=True)
        # A crash while adding a worktree can leave its branch without a checkout.
        branch_exists = _git(cwd, 'branch', '--list', branch)
        if branch_exists:
            require(_git(cwd, 'rev-parse', f'refs/heads/{branch}') == ctx['rev'],
                    'reserved adoption branch no longer matches the approved revision')
        args = [str(workspace), branch] if branch_exists else ['-b', branch, str(workspace), ctx['rev']]
        try:
            _git(cwd, 'worktree', 'add', *args)
        except subprocess.CalledProcessError:
            _publish(hook_failure, reservation)
            if parent:
                _release_parent(parent_gitdir, parent, reservation)
            raise

    gitdir = _worktree_gitdir(workspace, common, branch)
    runtime = lr.no_symlink_components(gitdir, Path(RUNTIME))
    require(_git(workspace, 'rev-parse', 'HEAD') == ctx['rev']
            and not _git(workspace, '--no-optional-locks', 'status', '--porcelain'),
            'adoption worktree no longer matches the clean approved revision')
    require(d.project_identity({'executionCwd': str(workspace)}, env) == expected,
            'adoption worktree remote differs from the approved remote')
    route = (ctx.get('routing') or {}).get('override')
    if not runtime.exists():
        with tempfile.TemporaryDirectory(dir=gitdir) as tmp:
            snapshot = wc.build_pinned_runtime(
                d.HOME, d.TEMPLATES, d.WORKFLOWS, Path(tmp) / 'runtime', limits,
                extra_nodes=extra_nodes, route=route,
                rewrite=bool(rendered_limits or extra_nodes or wc.has_loop_overrides(cfg)),
                env=env, run_fn=subprocess.run if route else partial(subprocess.run, stdout=sys.stderr),
            )
            snapshot.rename(runtime)
    require(runtime.is_dir(), 'private adoption runtime is missing')
    if route is not None:
        require(wc.read_pinned_route(runtime / 'assets') == route, 'private adoption runtime route changed')
    record = _seal(dict(schema=1, id=adoption_id, branch=branch, context=ctx, authorization=authorization,
                        plan=ctx['plan'], rev=ctx['rev'], common=str(common), workspace=str(workspace),
                        gitdir=str(gitdir), runtime=str(runtime), runtime_fingerprint=_runtime_fingerprint(runtime),
                        project_id=project, parent_run_id=parent))
    _publish(gitdir / RECORD, record)
    # After this point not even a failed Archon response proves non-acceptance.
    _publish(gitdir / INTENT, _intent(record))
    _publish(repository_intent, _intent(record))
    return record, True


def _worktree_gitdir(workspace, common, branch):
    require(git_path(workspace, '--show-toplevel') == workspace
            and git_path(workspace, '--git-common-dir') == common,
            'adoption checkout is not a worktree of the bound repository')
    gitdir = git_path(workspace, '--absolute-git-dir')
    require(gitdir.parent == common / 'worktrees' and _git(workspace, 'branch', '--show-current') == branch,
            'adoption checkout has the wrong private Git directory or branch')
    return gitdir


def _runtime_fingerprint(runtime):
    paths = {}
    for root, dirs, files in os.walk(runtime, followlinks=False):
        root = Path(root)
        for name in dirs:
            require(not (root / name).is_symlink(), 'symlinked pinned adoption runtime')
        if '__pycache__' in root.relative_to(runtime).parts:
            continue
        for name in files:
            path = root / name
            require_safe_file(path, 'unsafe pinned adoption runtime file', required=True)
            paths[str(path.relative_to(runtime))] = hashlib.sha256(path.read_bytes()).hexdigest()
    require('scripts/execute_plan.py' in paths, 'incomplete pinned adoption runtime')
    return _digest(paths)


def _intent(record):
    return dict(id=record['id'], record_digest=record['digest'])


def _run_binding(doc, record):
    return {**_intent(record), 'run_id': doc['run_id']}


def _validate_run_id(run_id, record):
    require(isinstance(run_id, str) and run_id != record['parent_run_id'], 'invalid adopted run identity')
    return validate_run_uuid(run_id)


def _proofs(record):
    gitdir = Path(record['gitdir'])
    ids = set()
    for name in (INTAKE, RESULT):
        doc = _read(gitdir / name)
        if doc is not None:
            require('run_id' in doc and doc == _run_binding(doc, record), 'adoption run marker mismatch')
            ids.add(_validate_run_id(doc['run_id'], record))
    require(len(ids) <= 1, 'adoption is bound to a different run')
    return next(iter(ids), None)


def _record_launch(d, record, run_id):
    gitdir = Path(record['gitdir'])
    with _lock(d, gitdir / 'execute-plan-adoption-proof.lock'):
        require(_proofs(record) in (None, run_id), 'adoption is bound to a different run')
        _publish(gitdir / RESULT, _run_binding({'run_id': run_id}, record))
    return {**record, 'run_id': run_id}


def _matches_run(run, record):
    if not isinstance(run, dict):
        return False
    meta = run.get('metadata') or {}
    inputs = meta.get('inputs') or {}
    source = meta.get('workflow_source') or {}
    return (run.get('workflow_name') == 'execute-plan' and run.get('codebase_id') == record['project_id']
            and run.get('working_path') == record['workspace'] and source.get('origin') == str(Path(record['runtime']) / 'assets')
            and all(inputs.get(key) == value for key, value in {
                'adoption': record['id'], 'plan': record['plan'], 'rev': record['rev'], 'home': record['runtime'],
            }.items()))


def _reconcile(record):
    known = _proofs(record)
    if known is not None:
        return known
    recent = archon('workflow', 'runs', '--all', '--limit', '50')
    require(isinstance(recent, dict) and isinstance(recent.get('runs'), list), 'invalid Archon run list')
    matches = {_validate_run_id(run.get('id'), record) for run in recent['runs'] if _matches_run(run, record)}
    require(len(matches) <= 1, 'multiple Archon runs match the same adoption intent')
    return next(iter(matches), None)


def _dispatch(record, env):
    cmd = ['archon', 'workflow', 'run', 'execute-plan', '--project', record['project_id'],
           '--cwd', record['workspace'], '--no-worktree', '--workflow-source', str(Path(record['runtime']) / 'assets'),
           '--input', f"plan={record['plan']}", '--input', f"rev={record['rev']}", '--input', f"home={record['runtime']}",
           '--input', f"adoption={record['id']}", '--detach', '--json']
    proc = subprocess.run(cmd, env=env, timeout=60, capture_output=True, text=True)
    proc.check_returncode()
    return parse_run_id_from_output(proc.stdout)


def _dispatched_record(d, common, cwd, token, authorization, parent):
    root = lr.no_symlink_components(common, Path(CLAIMS))
    adoption_id = token[:24]
    intent = _read(root / (adoption_id + '-intent.json'))
    if intent is None:
        return None
    slot = _read(root / (adoption_id + '.json'))
    require(slot and slot.get('token') == token and slot.get('parent_run_id') == parent,
            'adoption launch reservation mismatch')
    workspace = Path(slot['workspace'])
    require(workspace.is_dir(), 'adoption checkout is missing; launch intent retained, no redispatch')
    gitdir = _worktree_gitdir(workspace, common, slot['branch'])
    record = inspect_record(gitdir)
    require(record is not None and record['workspace'] == str(workspace)
            and record['context']['destination'] == str(cwd)
            and record['parent_run_id'] == parent, 'adoption launch record identity mismatch')
    _validate_context(record['context'], token, authorization)
    require(_location(d, record['context']) == (adoption_id, slot['branch'], workspace)
            and intent == _read(gitdir / INTENT) == _intent(record), 'adoption launch intent mismatch')
    return record


def _known_launch(d, record):
    run_id = _reconcile(record)
    require(run_id is not None, f"adoption {record['id']} launch acceptance is uncertain; intent retained, no redispatch")
    return _record_launch(d, record, run_id)


def launch(d, ctx, token, authorization, *, linked=None):
    """Recompute the preview under the existing writer/child locks and a repository launch lock."""
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    cwd = Path.cwd().resolve()
    require(git_path(cwd, '--show-toplevel') == cwd, 'adoption must start from the destination checkout root')
    common = git_path(cwd, '--git-common-dir')
    require(isinstance(token, str) and _TOKEN.fullmatch(token), 'invalid adoption context token')
    parent_id = validate_run_uuid(linked.get('run_id', '')) if linked is not None else None
    repository_lock = common / 'execute-plan-adoption-launch.lock'
    intent_file = lr.no_symlink_components(common, Path(CLAIMS) / (token[:24] + '-intent.json'))
    if intent_file.exists():
        with _lock(d, repository_lock):
            record = _dispatched_record(d, common, cwd, token, authorization, parent_id)
            require(record is not None, 'adoption launch intent disappeared')
            return _known_launch(d, record)
    env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}
    with ExitStack() as stack:
        parent = parent_gitdir = parent_project = None
        if linked is not None:
            parent = validate_run_uuid(linked.get('run_id', ''))
            parent_gitdir = git_path(cwd, '--absolute-git-dir')
            require(Path(linked['gitdir']) == parent_gitdir and parent_gitdir != common,
                    'linked adoption must start from the exact stopped destination worktree')
            marker, parent_project = _parent_writer(cwd, parent_gitdir, linked)
            stack.enter_context(_lock(d, marker, 'rb', lock_at_eof=True))
            stack.enter_context(lr.child_run_lock(d, parent_gitdir))
        else:
            require(not _git(cwd, 'branch', '--show-current').startswith('execute-plan/'),
                    'use linked adoption from an execute-plan worktree')
        stack.enter_context(_lock(d, repository_lock))
        if record := _dispatched_record(d, common, cwd, token, authorization, parent):
            return _known_launch(d, record)

        preview = ctx()
        _validate_context(preview, token, authorization)
        require(preview.get('common') == str(common) and preview.get('destination') == str(cwd)
                and preview['rev'] == _git(cwd, 'rev-parse', 'HEAD'), 'adoption destination changed since preview')
        bound = preview.get('linked')
        if parent:
            require(isinstance(bound, dict) and bound.get('run_id') == parent
                    and bound.get('gitdir') == str(parent_gitdir)
                    and bound.get('artifacts') == str(marker.parent), 'linked adoption destination run changed')
            require(parent_project and preview.get('project_id') == bound.get('project_id') == parent_project,
                    'linked adoption destination project changed')
        else:
            require(bound is None, 'linked adoption context requires a stopped destination run')
        adoption_id, branch, workspace = _location(d, preview)
        root = lr.no_symlink_components(common, Path(CLAIMS))
        root.mkdir(exist_ok=True)
        _sync_dir(common)
        record, fresh = _stage(d, preview, authorization, adoption_id, branch, workspace,
                               root, parent, parent_gitdir, env)

        run_id = error = None
        if fresh:
            try:
                run_id = _dispatch(record, env)
                if run_id is not None:
                    _validate_run_id(run_id, record)
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                run_id, error = None, exc
        if run_id is None:
            try:
                run_id = _reconcile(record)
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                error = exc
        if run_id is None:
            raise ValueError(f'adoption {adoption_id} launch acceptance is uncertain; intent retained, '
                             f'no redispatch; retry the same token to reconcile ({workspace})') from error
        return _record_launch(d, record, run_id)


def inspect_record(gitdir):
    """Read and verify a durable private launch record without requiring the active runtime."""
    record = _read(Path(gitdir) / RECORD)
    if record is None:
        return None
    digest = record.get('digest')
    require(digest == _digest({k: v for k, v in record.items() if k != 'digest'}), 'adoption record digest mismatch')
    ctx = record.get('context')
    require(isinstance(ctx, dict), 'missing adoption context')
    _validate_context(ctx, ctx.get('token'), record.get('authorization'))
    require(record.get('gitdir') == str(gitdir), 'adoption record belongs to a different worktree')
    return record


def read_record(d, adoption_id):
    """Validate the write-ahead authorization from inside its exact pinned worktree."""
    _valid_id(adoption_id)
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    workspace = Path.cwd().resolve()
    common = git_path(workspace, '--git-common-dir')
    gitdir = git_path(workspace, '--absolute-git-dir')
    require(gitdir.parent == common / 'worktrees', 'adoption intake requires a private worktree')
    record = inspect_record(gitdir)
    require(record is not None, 'missing private adoption authorization record')
    ctx = record['context']
    branch = branch_for(d, ctx['plan'], ctx['rev'], adoption_id)
    runtime = lr.no_symlink_components(gitdir, Path(RUNTIME))
    require(record.get('schema') == 1 and record.get('id') == adoption_id == ctx['token'][:24]
            and record.get('branch') == branch and record.get('gitdir') == str(gitdir)
            and record.get('common') == ctx.get('common') == str(common)
            and record.get('plan') == ctx['plan'] and record.get('rev') == ctx['rev']
            and record.get('workspace') == str(workspace) and record.get('runtime') == str(runtime),
            'adoption authorization does not match this worktree')
    _worktree_gitdir(workspace, common, branch)
    require(runtime.is_dir() and _runtime_fingerprint(runtime) == record.get('runtime_fingerprint')
            and d.HOME.resolve() == runtime
            and os.environ.get('INPUTS_HOME', str(runtime)) == str(runtime)
            and os.environ.get('INPUTS_PLAN', record['plan']) == record['plan']
            and os.environ.get('INPUTS_REV', record['rev']) == record['rev'],
            'adoption intake must use its pinned runtime and approved inputs')
    repository_intent = common / CLAIMS / (adoption_id + '-intent.json')
    require(_read(gitdir / INTENT) == _read(repository_intent) == _intent(record),
            'missing or mismatched adoption launch intent')
    return record


def claim_intake(d, record, identity):
    """Bind trusted intake identity before writing any adoption audit or seeded progress."""
    require(read_record(d, record['id']) == record, 'private adoption authorization changed')
    run_id = _validate_run_id(identity.get('run_id'), record)
    require(all(identity.get(key) == record[field] for key, field in (
        ('workspace', 'workspace'), ('git_dir', 'gitdir'), ('plan', 'plan'), ('rev', 'rev'), ('branch', 'branch'),
    )), 'adoption intake run marker does not match the authorization')
    gitdir = Path(record['gitdir'])
    with _lock(d, gitdir / 'execute-plan-adoption-proof.lock'):
        require(_proofs(record) in (None, run_id), 'adoption authorization belongs to a different run')
        _publish(gitdir / INTAKE, _run_binding(identity, record))
