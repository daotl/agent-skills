"""Read-only checkout observation and identity shared by stage diagnostics and fix gates."""
import hashlib
import json
import os
from pathlib import Path
import subprocess

import workflow_config as wc


def _git_readonly(d, *args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], text=True).rstrip('\n')


def _git_paths_readonly(d, *args):
    raw = subprocess.check_output(['git', '--no-optional-locks', *args])
    return {os.fsdecode(name) for name in raw.split(b'\0') if name}


def active_scope(d):
    if d.file_for('scope').exists():
        try:
            saved = d.load('scope')
            if isinstance(saved, dict):
                return saved
        except (OSError, ValueError):
            return None
    return None


def _trusted_plan_dir_prefix(d):
    """Resolve plan directory prefix from persisted run state without trusting tampered config."""
    if d.file_for('plan').exists():
        try:
            plan_str = d.load('plan')
            if isinstance(plan_str, str) and plan_str.strip():
                parent = str(Path(plan_str).parent)
                if parent and parent != '.':
                    return parent.rstrip('/') + '/'
        except (OSError, ValueError):
            pass
    try:
        return str(d.plan_dir()).rstrip('/') + '/'
    except (OSError, ValueError):
        return 'docs/plans/'


def _trusted_extra_protected(d):
    """Read extra protected globs from the immutable approved revision when available."""
    rev = os.environ.get('INPUTS_REV')
    if rev:
        try:
            return wc.protected_globs(d.committed_config(rev), d.CONFIG)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        return d.extra_protected()
    except (OSError, ValueError):
        return []


def _is_protected_path(d, path_str, plan_prefix, extra_globs):
    return wc.is_protected_path(path_str, plan_prefix, extra_globs, ce_config=d.CE_CONFIG)


def _driver_journals_for_committed(d, scope):
    """Return driver-owned journal paths already allowed in committed history for review/final scopes."""
    if not scope:
        return set()
    in_final = scope.get('scope') == 'final-plan'
    module_verified = False
    if not in_final and d.file_for('verified').exists():
        try:
            verified = d.load('verified')
            module_verified = isinstance(verified, list) and bool(verified) and verified[0] == scope.get('scope')
        except (OSError, ValueError):
            module_verified = False
    if not (in_final or module_verified):
        return set()
    try:
        code_j, mod_j = wc.plan_journal_paths(d.load('plan'))
        return {str(code_j), str(mod_j)}
    except (OSError, ValueError, KeyError):
        return set()


def observe_git_state(d, base=None):
    """Read-only snapshot of branch, HEAD, commits ahead of base, and worktree state."""
    scope = active_scope(d)
    if base is None and scope:
        base = scope.get('base')
    branch = _git_readonly(d, 'branch', '--show-current')
    head_sha = _git_readonly(d, 'rev-parse', 'HEAD')
    staged = sorted(_git_paths_readonly(d, 'diff', '--cached', '--no-renames', '--name-only', '-z'))
    unstaged = sorted(_git_paths_readonly(d, 'diff', '--no-renames', '--name-only', '-z'))
    untracked = sorted(_git_paths_readonly(d, 'ls-files', '--others', '--exclude-standard', '-z'))
    base_is_ancestor = False
    commits_ahead = None
    committed = []
    if isinstance(base, str) and base.strip():
        anc = subprocess.run(['git', '--no-optional-locks', 'merge-base', '--is-ancestor', base, head_sha],
                             capture_output=True)
        if anc.returncode == 0:
            base_is_ancestor = True
            commits_ahead = int(_git_readonly(d, 'rev-list', '--count', f'{base}..{head_sha}'))
            committed = sorted(_git_paths_readonly(d, 'diff', '--no-renames', '--name-only', '-z', base, head_sha))
    changed = sorted(set(committed) | set(staged) | set(unstaged) | set(untracked))

    plan_prefix = _trusted_plan_dir_prefix(d)
    extra_globs = _trusted_extra_protected(d)
    driver_journals = _driver_journals_for_committed(d, scope)
    if scope and hasattr(d, 'adoption_state') and (adoption := d.adoption_state()):
        active = adoption.get('active') or {}
        if (scope.get('scope'), base) == (active.get('scope'), active.get('base')) or scope.get('scope') == 'final-plan':
            plan = Path(d.load('plan'))
            historical_metadata = {str(plan), str(plan.with_name(plan.stem + '-review.md'))}
            changed_after_approval = _git_paths_readonly(
                d, '--literal-pathspecs', 'diff', '--no-renames', '--name-only', '-z',
                adoption['approved'], head_sha, '--', *sorted(historical_metadata))
            driver_journals |= historical_metadata - changed_after_approval
            journal_paths = {str(p) for p in wc.plan_journal_paths(plan)}
            changed_since_audit = _git_paths_readonly(
                d, '--literal-pathspecs', 'diff', '--no-renames', '--name-only', '-z',
                adoption['audit'], head_sha, '--', *sorted(journal_paths))
            driver_journals |= journal_paths - changed_since_audit
    working_set = set(staged) | set(unstaged) | set(untracked)
    protected_candidates = working_set | (set(committed) - driver_journals)
    protected_paths = sorted(
        p for p in protected_candidates if _is_protected_path(d, p, plan_prefix, extra_globs)
    )
    return {
        'branch': branch,
        'head': head_sha,
        'base': base,
        'base_is_ancestor': base_is_ancestor,
        'commits_ahead': commits_ahead,
        'dirty': bool(staged or unstaged or untracked),
        'staged_paths': staged,
        'unstaged_paths': unstaged,
        'untracked_paths': untracked,
        'committed_paths': committed,
        'changed_paths': changed,
        'protected_paths': protected_paths,
    }


def hash_path_entry(path):
    if path.is_symlink():
        return ['symlink', os.readlink(path)]
    if path.is_file():
        return ['file', path.stat().st_mode, hashlib.sha256(path.read_bytes()).hexdigest()]
    if path.is_dir():
        nested = {}
        for root, dirs, files in os.walk(path):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            for name in files:
                child = root_path / name
                rel = str(child.relative_to(path))
                nested[rel] = hash_path_entry(child)
            for name in list(dirs):
                child = root_path / name
                if child.is_symlink():
                    rel = str(child.relative_to(path))
                    nested[rel] = ['symlink', os.readlink(child)]
                    dirs.remove(name)
        return ['dir', nested]
    return ['missing']


def check_split_index(d, unstaged=None):
    """Never replace staged work with a different working copy of the same path."""
    staged = d.git_paths('diff', '--cached', '--no-renames', '--name-only', '-z')
    if staged and unstaged is None:
        unstaged = (d.git_paths('diff', '--no-renames', '--name-only', '-z') |
                    d.git_paths('ls-files', '--others', '--exclude-standard', '-z'))
    if split := staged.intersection(unstaged or ()):
        raise ValueError('staged paths conflict with candidate diff; reconcile staged and unstaged changes before retrying: '
                         + ', '.join(sorted(split)))


def index_entries_digest(env=None):
    raw = subprocess.check_output(['git', '--no-optional-locks', 'ls-files', '--stage', '-z'], env=env)
    return hashlib.sha256(raw).hexdigest()


def worktree_digest(d, observed=None):
    """Strictly read-only cryptographic digest binding HEAD, index stages, and working-tree bytes."""
    obs = observed or observe_git_state(d)
    # ls-files --stage -z is read-only and survives unmerged conflict stages (unlike write-tree).
    index_digest = index_entries_digest()
    working_files = {}
    for rel in sorted(set(obs['unstaged_paths']) | set(obs['untracked_paths'])):
        working_files[rel] = hash_path_entry(Path(rel))
    payload = {
        'branch': obs['branch'],
        'head': obs['head'],
        'base': obs['base'],
        'index_digest': index_digest,
        'staged_paths': obs['staged_paths'],
        'unstaged_paths': obs['unstaged_paths'],
        'untracked_paths': obs['untracked_paths'],
        'working_files': working_files,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def protected_paths_for(d, paths):
    """Return sorted paths from paths that violate the approved protected-path policy."""
    plan_prefix = _trusted_plan_dir_prefix(d)
    extra_globs = _trusted_extra_protected(d)
    return sorted(p for p in paths if _is_protected_path(d, p, plan_prefix, extra_globs))
