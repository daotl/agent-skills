"""Low-level write-ahead Git staging, file recovery, and staged-tree helpers."""
import hashlib
import os
import re
import stat
import subprocess


def require_safe_file(path, error, *, required=False, expected_links=1):
    """Reject symlinks, symlinked ancestors, non-regular files, and unexpected hardlink counts."""
    ok = not path.is_symlink() and path.resolve() == path.absolute()
    if ok and (required or path.exists()):
        ok = path.is_file() and path.stat().st_nlink == expected_links
    if not ok:
        raise ValueError(error)


def check_git_blob(d, path, content, error='Git filter changes committed evidence; inspect attributes'):
    """Hash content through Git attributes and verify no clean filter alters evidence bytes."""
    blob = subprocess.check_output(
        ['git', 'hash-object', '-w', '--path', str(path), '--stdin'], input=content
    ).decode().strip()
    stored = subprocess.check_output(['git', 'cat-file', 'blob', blob])
    d.require(stored in (content, content.replace(b'\r\n', b'\n')), error)
    return blob


def matches_staged_tree(d, candidate, tree, expected):
    """Verify only expected paths changed from candidate to tree, matching each mode and optional blob."""
    entries = {str(path): spec for path, spec in expected.items()}
    if d.git_paths('diff', '--no-renames', '--name-only', '-z', candidate, tree) != set(entries):
        return False
    for path_str, (git_mode, blob) in entries.items():
        line = d.git('--literal-pathspecs', 'ls-tree', tree, '--', path_str)
        if not line:
            return False
        header = line.split('\t', 1)[0]
        if blob is not None:
            if header != f'{git_mode} blob {blob}':
                return False
        else:
            parts = header.split()
            if len(parts) < 2 or parts[0] != git_mode or parts[1] != 'blob':
                return False
    return True


def build_append_prep(d, path, data, entry, *, blob=None, extra=None):
    """Build the write-ahead prepare dictionary for creating or appending a tracked file."""
    mode = path.stat().st_mode if data is not None else None
    entry_bytes = entry.encode() if isinstance(entry, str) else entry
    entry_text = entry if isinstance(entry, str) else entry.decode()
    prep = {
        'candidate': d.git('write-tree'),
        'entry': entry_text,
        'mode': mode,
        'git_mode': d.plan_git_mode(path) if mode is not None else '100644',
        'before_size': len(data or b''),
        'before': hashlib.sha256(data).hexdigest() if data is not None else None,
        'after': hashlib.sha256((data or b'') + entry_bytes).hexdigest(),
    }
    if blob is not None:
        prep['blob'] = blob
    if data is None:
        prep['journal_id'] = os.urandom(16).hex()
    if extra:
        prep.update(extra)
    return prep


def validate_append_prep(d, prep, error, *, require_blob=False):
    """Validate the common write-ahead append prepare dictionary fields."""
    d.require(isinstance(prep, dict)
              and isinstance(prep.get('candidate'), str)
              and isinstance(prep.get('entry'), str)
              and isinstance(prep.get('git_mode'), str)
              and (not require_blob or isinstance(prep.get('blob'), str))
              and type(prep.get('before_size')) is int and prep['before_size'] >= 0
              and isinstance(prep.get('after'), str)
              and (prep.get('before') is None or isinstance(prep.get('before'), str))
              and (prep.get('mode') is None if prep.get('before') is None else type(prep.get('mode')) is int),
              error)


def inspect_pending_append(d, path, parent, prep, tmp_prefix, error):
    """Validate our new-file temp link when before is None without mutating disk."""
    if prep['before'] is not None:
        return None, False, False
    journal_id = prep.get('journal_id')
    d.require(path.resolve() == path.absolute()
              and isinstance(journal_id, str) and re.fullmatch('[0-9a-f]{32}', journal_id), error)
    pending = path.with_name(tmp_prefix + journal_id + '.tmp')
    if not (pending.is_symlink() or pending.exists()):
        return pending, False, False
    d.require(not pending.is_symlink() and pending.is_file() and d.head() == parent, error)
    if path.exists():
        d.require(pending.samefile(path) and hashlib.sha256(pending.read_bytes()).hexdigest() == prep['after'], error)
        return pending, True, True
    d.require(pending.stat().st_nlink == 1 and prep['entry'].encode().startswith(pending.read_bytes()), error)
    return pending, True, False


def prepare_append_file(d, path, parent, prep, tmp_prefix, error):
    """Validate and clean up our own new-file temp link when before is None."""
    pending, exists, _ = inspect_pending_append(d, path, parent, prep, tmp_prefix, error)
    if exists:
        pending.unlink()
    return pending


def check_append_state(d, path, prep, error):
    """Verify path is untouched, a valid partial append prefix, or already at after."""
    data = path.read_bytes() if path.exists() else None
    digest = hashlib.sha256(data).hexdigest() if data is not None else None
    entry = prep['entry'].encode()
    written = 0
    if digest not in (prep['before'], prep['after']):
        size = prep['before_size']
        d.require(data is not None and prep['before'] is not None and len(data) >= size
                  and hashlib.sha256(data[:size]).hexdigest() == prep['before']
                  and entry.startswith(data[size:]), error)
        written = len(data) - size
    if data is not None:
        d.require(path.stat().st_mode == prep['mode'] if prep['mode'] is not None else
                  not path.stat().st_mode & 0o111, error)
    return data, digest, entry, written


def finish_append_file(d, path, pending, data, digest, entry, written, prep, error):
    """Complete creating or appending path to match prep['after']."""
    if digest == prep['after']:
        return
    if data is None:
        with pending.open('xb') as tmp:
            tmp.write(entry)
        os.link(pending, path)  # Fail rather than overwrite a concurrent edit.
        pending.unlink()
    else:
        with path.open('ab') as f:
            f.write(entry[written:])
    d.require(hashlib.sha256(path.read_bytes()).hexdigest() == prep['after'], error)


def build_replace_prep(d, path, content, *, prefix=''):
    """Build the write-ahead prepare dictionary for atomically replacing an existing tracked file."""
    return {
        f'{prefix}mode': path.stat().st_mode,
        f'{prefix}git_mode': d.plan_git_mode(path),
        f'{prefix}before': hashlib.sha256(path.read_bytes()).hexdigest(),
        f'{prefix}after': hashlib.sha256(content).hexdigest(),
        f'{prefix}id': os.urandom(16).hex(),
    }


def validate_replace_prep(d, prep, error, *, prefix=''):
    """Validate the write-ahead replace prepare dictionary fields."""
    d.require(isinstance(prep, dict)
              and type(prep.get(f'{prefix}mode')) is int
              and isinstance(prep.get(f'{prefix}git_mode'), str)
              and isinstance(prep.get(f'{prefix}before'), str)
              and isinstance(prep.get(f'{prefix}after'), str)
              and isinstance(prep.get(f'{prefix}id'), str)
              and re.fullmatch('[0-9a-f]{32}', prep[f'{prefix}id']),
              error)


def prepare_replace_file(d, path, parent, content, prep, tmp_prefix, error, *, prefix=''):
    """Validate target path and clean up our own replace temp file if present."""
    require_safe_file(path, error, required=True)
    d.require(hashlib.sha256(content).hexdigest() == prep[f'{prefix}after'], error)
    pending = path.with_name(tmp_prefix + prep[f'{prefix}id'] + '.tmp')
    if pending.is_symlink() or pending.exists():
        d.require(not pending.is_symlink() and pending.is_file()
                  and pending.stat().st_nlink == 1 and d.head() == parent
                  and content.startswith(pending.read_bytes()), error)
        pending.unlink()
    return pending


def check_replace_state(d, path, prep, error, *, prefix=''):
    """Verify path matches either before or after digest and its recorded mode."""
    data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    d.require(digest in (prep[f'{prefix}before'], prep[f'{prefix}after'])
              and path.stat().st_mode == prep[f'{prefix}mode'], error)
    return data, digest


def finish_replace_file(d, path, pending, digest, content, prep, error, *, prefix=''):
    """Atomically replace path with content and preserve its recorded mode."""
    if digest == prep[f'{prefix}after']:
        return
    with pending.open('xb') as tmp:
        tmp.write(content)
    os.chmod(pending, stat.S_IMODE(prep[f'{prefix}mode']))
    os.replace(pending, path)
    d.require(hashlib.sha256(path.read_bytes()).hexdigest() == prep[f'{prefix}after']
              and path.stat().st_mode == prep[f'{prefix}mode'], error)


def stage_prepared_files(d, candidate, stage_spec, files_ready, write_files, error,
                         *, staged=None, verify_tree=None, after_digests=None):
    """Two-phase write-ahead staging: verify pre-staged tree or finish file writes and git add."""
    if staged is None:
        staged = d.git('write-tree')
    if staged != candidate:
        d.require(files_ready and matches_staged_tree(d, candidate, staged, stage_spec), error)
        if verify_tree is not None:
            verify_tree(staged)
    write_files()
    if staged == candidate:
        d.git('--literal-pathspecs', 'add', '--', *(str(p) for p in stage_spec))
    expected = d.git('write-tree')
    d.require(matches_staged_tree(d, candidate, expected, stage_spec), error)
    for path, expected_digest in (after_digests or ()):
        d.require(hashlib.sha256(path.read_bytes()).hexdigest() == expected_digest, error)
    verified = verify_tree(expected) if verify_tree is not None else None
    return expected, verified


def _head_matches_commit(d, parent, tree, subject, rev='HEAD'):
    return (not d.dirty()
            and d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', rev).splitlines() ==
            [parent, tree, subject])


def raise_if_hook_pending(d, intent, kind, subject, invalid_error):
    """Reject automatic retry once staging has completed and a hook may have run."""
    d.require(isinstance(intent.get('tree'), str), invalid_error)
    raise ValueError(f'{kind} commit may have invoked a hook; inspect git status and the hook outcome. '
                     f"Do not retry automatically. Expected staged tree: {intent['tree']}; "
                     f"commit subject: {subject!r}. Only complete that exact commit after inspection.")


def verify_committed_intent(d, intent, subject, error, rev='HEAD'):
    """Verify that rev matches the exact parent, tree, and subject of a post-stage commit intent."""
    d.require('prepare' not in intent and isinstance(intent.get('tree'), str)
              and _head_matches_commit(d, intent.get('parent'), intent['tree'], subject, rev), error)


def finalize_staged_commit(d, key, final_intent, parent, expected, subject, *, verify=None):
    """Store the post-stage commit intent, run git commit, and verify hook integrity."""
    if key is not None:
        d.store(key, final_intent)
    d.git('commit', '-q', '-s', '-m', subject)
    ok = verify() if verify is not None else _head_matches_commit(d, parent, expected, subject)
    d.require(ok, 'commit hook changed reviewed contents; review again')
