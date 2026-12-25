"""Out-of-worktree temporary review directory policy and safe prompt formatting."""
from contextlib import ExitStack
import os
from pathlib import Path
import stat
import subprocess


PRIMARY_TEMP_BASE = '/tmp'

_BIDI_AND_LINE_SEPS = frozenset({
    '\u200e', '\u200f',
    '\u2028', '\u2029',
    '\u202a', '\u202b', '\u202c', '\u202d', '\u202e',
    '\u2066', '\u2067', '\u2068', '\u2069',
})
_SHELL_META_CHARS = frozenset('$|&;<>()*?[]{}!\\"\'`')


def has_unsafe_review_chars(value):
    """Return True if value contains C0/DEL/C1 controls, surrogates, BiDi/line separators, or backticks."""
    for ch in value:
        code = ord(ch)
        if (
            code < 32
            or code == 127
            or (0x80 <= code <= 0x9F)
            or (0xD800 <= code <= 0xDFFF)
            or ch in _BIDI_AND_LINE_SEPS
            or ch == '`'
        ):
            return True
    return False


def format_review_path(path_str):
    """Quote a path or token value only when it contains whitespace or quotes."""
    if not any(ch.isspace() or ch in '"\'' for ch in path_str):
        return path_str
    escaped = path_str.replace('\\', '\\\\').replace('"', '\\"')
    return f'"{escaped}"'


def is_safe_review_temp_base(raw_base):
    """Validate an absolute temp base directory path against prompt-injection and shell metacharacters."""
    if not isinstance(raw_base, str) or not raw_base or not os.path.isabs(raw_base):
        return False
    if has_unsafe_review_chars(raw_base):
        return False
    return not any(ch in _SHELL_META_CHARS for ch in raw_base)


def _stat_id(path):
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)


def _ancestor_stat_ids(path):
    ids = set()
    for cur in (path, *path.parents):
        sid = _stat_id(cur)
        if sid is not None:
            ids.add(sid)
    return ids


def _forbidden_boundaries(driver, env):
    boundaries = []
    seen = set()

    def _add(raw_path):
        if not raw_path:
            return
        try:
            resolved = Path(raw_path).resolve()
        except OSError:
            return
        if resolved not in seen:
            seen.add(resolved)
            boundaries.append(resolved)

    try:
        top = driver.git('rev-parse', '--show-toplevel')
        git_dir = driver.git('rev-parse', '--absolute-git-dir')
        common = Path(driver.git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
        _add(top)
        _add(git_dir)
        _add(common)
        _add(driver.main_checkout(common))
        worktrees = driver.git('worktree', 'list', '--porcelain', '-z')
        for entry in worktrees.split('\0'):
            if entry.startswith('worktree '):
                _add(entry.removeprefix('worktree '))
    except (OSError, subprocess.CalledProcessError):
        _add(Path.cwd())
    _add(env.get('ARTIFACTS_DIR'))
    _add(driver.HOME)

    boundary_ids = set()
    boundary_ancestor_ids = set()
    nonexistent_anchors = []
    for boundary in boundaries:
        bid = _stat_id(boundary)
        if bid is not None:
            boundary_ids.add(bid)
            boundary_ancestor_ids.update(_ancestor_stat_ids(boundary))
        else:
            for parent in boundary.parents:
                pid = _stat_id(parent)
                if pid is not None:
                    boundary_ancestor_ids.update(_ancestor_stat_ids(parent))
                    try:
                        rel_parts = boundary.relative_to(parent).parts
                    except ValueError:
                        rel_parts = ()
                    nonexistent_anchors.append((pid, rel_parts))
                    break

    return boundaries, boundary_ids, boundary_ancestor_ids, nonexistent_anchors


def _base_dir_safe_owner_and_mode(base_st, uid):
    if not stat.S_ISDIR(base_st.st_mode):
        return False
    world_writable = bool(base_st.st_mode & stat.S_IWOTH)
    sticky = bool(base_st.st_mode & stat.S_ISVTX)
    if base_st.st_uid == uid:
        return (not world_writable) or sticky
    return base_st.st_uid == 0 and sticky


def _trusted_ancestor_dir(st, uid):
    if not stat.S_ISDIR(st.st_mode) or st.st_uid not in (0, uid):
        return False
    return (not bool(st.st_mode & stat.S_IWOTH)) or bool(st.st_mode & stat.S_ISVTX)


def _verify_trusted_ancestors(base_dir, base_resolved, uid, *, max_symlinks=40):
    """Verify every traversed path component (including chained symlinks) and resolved ancestor is trusted."""
    root = Path(base_dir.anchor or '/')
    try:
        root_st = os.lstat(root)
    except OSError:
        return False
    if not _trusted_ancestor_dir(root_st, uid):
        return False

    pending = list(base_dir.parts[1:])
    cur = root
    hops = 0
    while pending:
        part = pending.pop(0)
        if not part or part == '.':
            continue
        if part == '..':
            cur = cur.parent
            try:
                cur_st = os.lstat(cur)
            except OSError:
                return False
            if not _trusted_ancestor_dir(cur_st, uid):
                return False
            continue
        nxt = cur / part
        try:
            st = os.lstat(nxt)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            if st.st_uid not in (0, uid):
                return False
            hops += 1
            if hops > max_symlinks:
                return False
            try:
                target = Path(os.readlink(nxt))
            except OSError:
                return False
            if target.is_absolute():
                cur = Path(target.anchor or '/')
                pending = list(target.parts[1:]) + pending
            else:
                pending = list(target.parts) + pending
            continue
        if not _trusted_ancestor_dir(st, uid):
            return False
        cur = nxt

    for anc in base_resolved.parents:
        try:
            anc_st = os.lstat(anc)
        except OSError:
            return False
        if stat.S_ISLNK(anc_st.st_mode) or not _trusted_ancestor_dir(anc_st, uid):
            return False
    return True


def _has_non_os_symlink_prefix(base_dir):
    """Return True if base_dir or any non-root-owned top-level ancestor is a symlink."""
    root = Path(base_dir.anchor or '/')
    cur = root
    for part in base_dir.parts[1:]:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return True
        if stat.S_ISLNK(st.st_mode):
            if not (cur.parent == root and st.st_uid == 0):
                return True
    return False


def _overlaps_boundaries(base_resolved, base_id, resolved, leaf, leaf_id, boundary_info):
    boundaries, boundary_ids, boundary_ancestor_ids, nonexistent_anchors = boundary_info
    for boundary in boundaries:
        if resolved.is_relative_to(boundary) or boundary.is_relative_to(resolved):
            return True
    base_ancestors = _ancestor_stat_ids(base_resolved)
    if base_ancestors & boundary_ids:
        return True
    if leaf_id is not None:
        if leaf_id in boundary_ids or leaf_id in boundary_ancestor_ids:
            return True
    for anc_id, rel_parts in nonexistent_anchors:
        if anc_id == base_id and rel_parts and rel_parts[0].casefold() == leaf.casefold():
            return True
        if leaf_id is not None and anc_id == leaf_id:
            return True
    return False


def _validate_temp_root(raw_base, uid, boundary_info, *, is_primary):
    if not is_safe_review_temp_base(raw_base):
        return None
    base_dir = Path(raw_base)
    try:
        base_resolved = base_dir.resolve(strict=True)
        if not is_safe_review_temp_base(str(base_resolved)):
            return None
        if not _verify_trusted_ancestors(base_dir, base_resolved, uid):
            return None
        base_st = os.lstat(base_resolved)
        if stat.S_ISLNK(base_st.st_mode) or not _base_dir_safe_owner_and_mode(base_st, uid):
            return None
        base_id = (base_st.st_dev, base_st.st_ino)
        leaf = f'compound-engineering-{uid}'
        resolved = base_resolved / leaf
        leaf_id = None
        try:
            leaf_st = os.lstat(resolved)
        except FileNotFoundError:
            if not os.access(base_resolved, os.W_OK | os.X_OK):
                return None
        else:
            if (
                stat.S_ISLNK(leaf_st.st_mode)
                or not stat.S_ISDIR(leaf_st.st_mode)
                or leaf_st.st_uid != uid
                or bool(leaf_st.st_mode & stat.S_IWOTH)
                or not os.access(resolved, os.W_OK | os.X_OK)
            ):
                return None
            leaf_id = (leaf_st.st_dev, leaf_st.st_ino)
    except OSError:
        return None
    if _overlaps_boundaries(base_resolved, base_id, resolved, leaf, leaf_id, boundary_info):
        return None
    if is_primary:
        display = str(Path(os.path.normpath(raw_base)) / leaf) + '/'
    else:
        display_base = (
            base_resolved
            if ('..' in base_dir.parts or _has_non_os_symlink_prefix(base_dir))
            else Path(os.path.normpath(raw_base))
        )
        display = str(display_base / leaf) + '/'
    return display, resolved, base_id


def inspect_review_temp_roots(driver, env=None, *, primary_base=None):
    """Inspect primary /tmp and optional $TMPDIR CE scratch roots for the current user."""
    if not hasattr(os, 'getuid'):
        return {
            'roots': [],
            'primary_allowed': False,
            'tmpdir_set': False,
            'tmpdir_allowed': False,
            'tmpdir_rejected': False,
        }
    active_env = os.environ if env is None else env
    uid = os.getuid()
    boundary_info = _forbidden_boundaries(driver, active_env)
    primary = PRIMARY_TEMP_BASE if primary_base is None else primary_base

    roots = []
    seen_resolved = set()
    seen_base_ids = set()
    primary_allowed = False
    tmpdir_allowed = False
    tmpdir_rejected = False

    validated_primary = _validate_temp_root(primary, uid, boundary_info, is_primary=True)
    if validated_primary is not None:
        display, resolved, base_id = validated_primary
        seen_resolved.add(resolved)
        seen_base_ids.add(base_id)
        roots.append(display)
        primary_allowed = True

    raw_tmpdir = active_env.get('TMPDIR')
    tmpdir_set = isinstance(raw_tmpdir, str) and bool(raw_tmpdir)
    if tmpdir_set:
        validated_tmp = _validate_temp_root(raw_tmpdir, uid, boundary_info, is_primary=False)
        if validated_tmp is None:
            tmpdir_rejected = True
        else:
            display, resolved, base_id = validated_tmp
            tmpdir_allowed = True
            if resolved not in seen_resolved and base_id not in seen_base_ids:
                seen_resolved.add(resolved)
                seen_base_ids.add(base_id)
                roots.append(display)

    return {
        'roots': roots,
        'primary_allowed': primary_allowed,
        'tmpdir_set': tmpdir_set,
        'tmpdir_allowed': tmpdir_allowed,
        'tmpdir_rejected': tmpdir_rejected,
    }


def allowed_review_temp_roots(driver, env=None, *, primary_base=None):
    """Return validated out-of-worktree CE temporary review root directories for the current user."""
    return inspect_review_temp_roots(driver, env=env, primary_base=primary_base)['roots']


def _owned_directory(st):
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & stat.S_IWOTH


def private_run_identity(driver, run_dir):
    """Bind the CE jobs root, skill directory and private run without following symlinks."""
    if not is_safe_review_temp_base(run_dir):
        return None
    path = Path(run_dir)
    root = path.parent.parent
    if path.name == '..' or path.parent.name != 'ce-code-review' or root not in map(Path, allowed_review_temp_roots(driver)):
        return None
    identity = []
    try:
        for directory in (root, path.parent, path):
            st = directory.lstat()
            if not _owned_directory(st):
                return None
            if directory == path and stat.S_IMODE(st.st_mode) != 0o700:
                return None
            identity.append([st.st_dev, st.st_ino])
    except OSError:
        return None
    return identity


def create_private_review_run(driver, *, previous_run=None):
    """Prefer validated TMPDIR, trying an alternative first after a failed run."""
    roots = [Path(root) for root in reversed(allowed_review_temp_roots(driver))]
    if isinstance(previous_run, str):
        roots.sort(key=lambda root: root == Path(previous_run).parent.parent)
    for root in roots:
        try:
            with ExitStack() as stack:
                flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
                parent = None
                for component in (root, 'ce-code-review'):
                    try:
                        os.mkdir(component, mode=0o700, dir_fd=parent)
                    except FileExistsError:
                        pass
                    parent = os.open(component, flags, dir_fd=parent)
                    stack.callback(os.close, parent)
                    if not _owned_directory(os.fstat(parent)):
                        raise PermissionError('unsafe CE directory')
                leaf = os.urandom(16).hex()
                os.mkdir(leaf, mode=0o700, dir_fd=parent)
                # Linux may propagate setgid even for mode 0700.
                child = os.open(leaf, flags, dir_fd=parent)
                stack.callback(os.close, child)
                if os.fstat(child).st_mode & stat.S_ISGID:
                    os.fchmod(child, 0o700)
        except OSError:
            continue
        run_dir = str(root / 'ce-code-review' / leaf)
        identity = private_run_identity(driver, run_dir)
        if identity is not None:
            return run_dir, identity
    return None


def review_temp_dir_note(driver, name, env=None, *, primary_base=None):
    """Render the out-of-worktree CE temporary review directory policy note for workflow_stage."""
    worktree_rule = (
        'repository worktree edits remain restricted to the plan file only (no commits or review-log edits)'
        if name == 'plan_review'
        else 'the repository worktree remains strictly read-only (no repository writes, untracked files, or commits)'
    )
    info = inspect_review_temp_roots(driver, env=env, primary_base=primary_base)
    roots = info['roots']
    if not roots:
        return (
            f'\nOut-of-worktree CE temporary review directory policy: {worktree_rule}, and external peer '
            'read-only permissions are never loosened on permission denial. No safe user-owned, non-symlink '
            'scratch directory under /tmp/compound-engineering-$(id -u)/ or '
            '$TMPDIR/compound-engineering-$(id -u)/ was validated outside the repository worktree; do not '
            'write inside the repository worktree and report a prerequisite blocker if the configured '
            'review skill requires a scratch directory.'
        )

    formatted = ', '.join(format_review_path(root) for root in roots)
    if info['primary_allowed'] and info['tmpdir_allowed']:
        scope_detail = 'matching /tmp/compound-engineering-$(id -u)/ or $TMPDIR/compound-engineering-$(id -u)/'
    elif info['primary_allowed'] and info['tmpdir_rejected']:
        scope_detail = (
            'matching /tmp/compound-engineering-$(id -u)/; do NOT fall back to '
            '$TMPDIR/compound-engineering-$(id -u)/ because TMPDIR failed out-of-worktree safety validation—'
            'report a prerequisite blocker if the validated root is unavailable'
        )
    elif info['primary_allowed']:
        scope_detail = 'matching /tmp/compound-engineering-$(id -u)/'
    else:
        scope_detail = (
            'matching $TMPDIR/compound-engineering-$(id -u)/; do NOT use '
            '/tmp/compound-engineering-$(id -u)/ because /tmp failed safety validation—'
            'report a prerequisite blocker if the validated root is unavailable'
        )
    return (
        f'\nOut-of-worktree CE temporary review directory policy: {worktree_rule}, and external peer '
        'read-only permissions are never loosened on permission denial. Temporary review artifacts for '
        'Compound Engineering review skills are permitted ONLY outside the repository worktree under '
        f'user-owned, non-symlink directories: {formatted} ({scope_detail}). '
        'Validation checks the parent driver environment only; it neither grants nor guarantees access '
        'to the review orchestrator and does not guarantee child reviewer write access.'
    )
