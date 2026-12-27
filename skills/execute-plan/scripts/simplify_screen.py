"""Read-only admission screen for committed implementation changes.

The caller validates the checkpoint and guards against a dirty or advanced checkout.
"""
from fnmatch import fnmatchcase
import os
from pathlib import PurePosixPath
import re
import subprocess


_REGULAR_OR_ABSENT = {'000000', '100644', '100755'}
_NON_CODE_SUFFIXES = frozenset('''
    .md .mdx .markdown .rst .txt .adoc .csv .tsv .json .jsonl .toml .yaml .yml
    .ini .cfg .conf .env .properties .lock .xml
    .png .gif .jpg .jpeg .webp .ico .svg .pdf .woff .woff2 .ttf .mp3 .mp4
'''.split())
_NON_CODE_NAMES = frozenset({
    '.gitignore', '.gitattributes', '.env', 'go.sum',
    'license', 'copying', 'notice', 'authors', 'changelog', 'readme',
})
_RISK_GLOBS = (
    '*auth*', '*secret*', '*credential*', '*crypto*', '*password*', '*token*',
    '*payment*', '*billing*', '*persist*', '*migration*', '*schema*', '*concurren*',
    'lock*', '*_lock*', '*-lock*', '*locking*', '*mutex*', '*permission*', '*trust*',
    '*workflow*', '*hook*', '*contract*', 'public*', 'api', 'api.*', '*openapi*',
)
_GATE = re.compile(rb'\b(?:require_canonical_plan|check_blocking_before_stage|verify_module_commit)\b')
_DIFF = ('diff', '--no-ext-diff', '--no-textconv', '--no-renames', '--no-color',
         '--ignore-submodules=none', '--diff-algorithm=myers', '--no-indent-heuristic', '--no-relative')


def _git(*args, input=None, allowed=(0,)):
    result = subprocess.run(['git', '--literal-pathspecs', *args], input=input, capture_output=True)
    if result.returncode not in allowed:
        raise ValueError(f'git {args[0]} failed: {result.stderr.decode(errors="replace").strip()}')
    return result


def coverage_base(base, impl_head, simplified_through):
    """Narrow only to a full commit ID on the inclusive module ancestry chain."""
    if simplified_through is None:
        return base, None
    if (not isinstance(simplified_through, str) or len(simplified_through) != len(impl_head)
            or len(impl_head) not in (40, 64) or not re.fullmatch('[0-9a-fA-F]+', simplified_through)):
        return base, 'simplified_through is not a full object ID'
    oid = simplified_through.lower()
    kind = _git('cat-file', '--batch-check=%(objecttype)', input=(oid + '\n').encode()).stdout
    if kind != b'commit\n':
        return base, 'simplified_through is not an available commit'
    for older, newer in ((base, oid), (oid, impl_head)):
        if _git('merge-base', '--is-ancestor', older, newer, allowed=(0, 1)).returncode:
            return base, 'simplified_through is outside the module ancestry range'
    return oid, None


def iter_changes(start, end, *, history=False):
    """Yield raw changes between trees, or against every parent of every appended commit."""
    # With renames off each raw record has exactly one unquoted, NUL-delimited path.
    options = (*_DIFF[1:], '--raw', '-z', '--no-abbrev')
    if history:
        # Endpoint diffs hide reverted edits. -m also exposes changes introduced by merge resolution.
        args = ('log', '--format=', '--no-notes', '--no-show-signature', '--no-decorate', '--root', '-m',
                *options, f'{start}..{end}')
    else:
        args = ('diff', *options, start, end)
    raw = _git(*args, '--').stdout
    fields = iter(raw.split(b'\0'))
    for header in fields:
        if header:
            old, new, before, after, status = header[1:].decode('ascii').split()
            yield os.fsdecode(next(fields)), old, new, before, after, status


def has_shebang_blob(oid):
    """Return True if a Git blob starts with a shebang prefix."""
    # A documentation or asset blob may be large. Drain it without buffering it in memory.
    with subprocess.Popen(['git', 'cat-file', 'blob', oid], stdout=subprocess.PIPE) as proc:
        prefix = proc.stdout.read(2)
        while proc.stdout.read(65536):
            pass
        if proc.wait():
            raise ValueError(f'cannot inspect blob {oid}')
    return prefix == b'#!'


def is_structural_code_path(path):
    """Return True for config/workflow/hook/OpenAPI paths that always carry structural risk."""
    name = PurePosixPath(path.lower())
    return (
        'workflows' in name.parts
        or 'hooks' in name.parts
        or name.name == '.gitlab-ci.yml'
        or (name.suffix in {'.yaml', '.yml', '.json'} and 'openapi' in name.name)
    )


def _is_code_path_name(path):
    """Return True when path name/suffix indicates code rather than non-code data or docs."""
    name = PurePosixPath(path.lower())
    return name.suffix not in _NON_CODE_SUFFIXES and name.name not in _NON_CODE_NAMES


def classify_change(
    path, old, new, before, after, status, *,
    code_name_fn=_is_code_path_name, structural_fn=is_structural_code_path, deferred_blobs=None,
):
    """Return (is_code, structural_risk) without dereferencing special modes."""
    modes = {old, new}
    if status not in ('A', 'D', 'M') or not modes <= _REGULAR_OR_ABSENT:
        return True, True
    if '100755' in modes:
        return True, old != new
    if structural_fn(path):
        return True, True
    if code_name_fn(path):
        return True, False
    # Even an apparent document can be a script, including on the deleted side.
    for mode, oid in ((old, before), (new, after)):
        if mode == '000000':
            continue
        if deferred_blobs is not None:
            deferred_blobs.add(oid.encode('ascii'))
        elif has_shebang_blob(oid):
            return True, False
    return False, False


def _measure(start, end, path, status, changed_blob):
    # A literal file path can match descendants on the opposite side of a
    # file/directory swap. They have the opposite status and their own records.
    patch = _git(*_DIFF, '--unified=0', f'--diff-filter={status}', start, end, '--', path).stdout
    in_hunk = False
    total = 0
    risk = False
    for line in patch.split(b'\n'):
        if line.startswith(b'@@ '):
            in_hunk = True
        elif in_hunk and line.startswith((b'+', b'-')) and line[1:].strip():
            total += 1
            if _GATE.search(line[1:]) or b'\0' in line:
                risk = True
    # A changed blob with no textual hunk is binary or otherwise unclassifiable.
    return total, risk or (changed_blob and not in_hunk)


def _risk_path(path, custom, is_code):
    if any(fnmatchcase(path, pattern) for pattern in custom):
        return True
    return is_code and any(fnmatchcase(part, pattern)
                           for part in path.lower().split('/') for pattern in _RISK_GLOBS)


def screen(base, impl_head, simplified_through, conflicts, config):
    start, note = coverage_base(base, impl_head, simplified_through)
    code, non_code, risks = [], [], []
    total = 0
    if not config['enabled']:
        action, reason = 'skip', 'disabled'
    elif start == impl_head and simplified_through is not None and note is None:
        action, reason = 'skip', 'already_simplified'
    else:
        for path, old, new, before, after, status in iter_changes(start, impl_head):
            is_code, risk = classify_change(path, old, new, before, after, status)
            if is_code:
                code.append(path)
                if {old, new} <= _REGULAR_OR_ABSENT:
                    lines, gate = _measure(start, impl_head, path, status, before != after)
                    total += lines
                    risk |= gate
            else:
                non_code.append(path)
            if risk or _risk_path(path, config['risk_paths'], is_code):
                risks.append(path)
        if risks:
            action, reason = 'run', 'risk_match'
        elif not code:
            action, reason = 'skip', 'non_code_diff'
        elif any(item['routing'] == 'proceeded-and-flagged' for item in conflicts):
            action, reason = 'run', 'flagged_conflict'
        elif total < config['min_lines']:
            action, reason = 'skip', 'below_threshold'
        else:
            action, reason = 'run', 'threshold_met'
    return {
        'base': base, 'effective_base': start, 'impl_head': impl_head, 'fallback_note': note,
        'action': action, 'reason': reason, 'total_code_lines': total, 'min_lines': config['min_lines'],
        'size_cutoff': config['size_cutoff'], 'code_files': sorted(code),
        'non_code_files': sorted(non_code), 'risk_matches': sorted(risks),
    }
