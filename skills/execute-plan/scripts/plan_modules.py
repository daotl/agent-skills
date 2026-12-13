"""Deterministic Markdown companion file (<name>-plan-modules.md) for module partition and progress."""
import copy
import hashlib
from pathlib import Path
import re
import subprocess

from journal_commit import require_safe_file


PARTITION_SUBJECT = 'plan modules: record partition'
MODULES_FILTER_ERROR = 'Git filter changes module status evidence; inspect attributes'


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def collapse(text):
    return ' '.join(text.split())


def inline_code(text):
    ticks = max((len(m[0]) for m in re.finditer(r'`+', text)), default=0) + 1
    fence = '`' * ticks
    pad = ' ' if text.startswith('`') or text.endswith('`') else ''
    return f'{fence}{pad}{text}{pad}{fence}'


def table_cell(text):
    return text.replace('|', r'\|')


def gfm_anchor(heading):
    # GitHub Flavored Markdown anchor: lowercase, keep alphanumeric/space/'-'/'_', spaces -> '-'.
    text = heading.strip().lower()
    return ''.join(ch for ch in text if ch.isalnum() or ch in (' ', '-', '_')).replace(' ', '-')


def review_link(journal_name, scope, reviewed, *, short_label=False):
    target = f'./{journal_name}#{gfm_anchor(f"{scope} @ {reviewed}")}'
    if short_label:
        return f'[code-review]({target})'
    return f'[{journal_name} ({inline_code(f"{scope} @ {reviewed[:12]}")})]({target})'


def _valid_checks(ran):
    return isinstance(ran, list) and bool(ran) and all(isinstance(x, str) and x.strip() for x in ran)


def normalize_checks(ran):
    return [collapse(x) for x in ran] if _valid_checks(ran) else ['git diff --check']


def verification_record(driver, reported=None):
    return {
        'driver': normalize_checks(driver),
        'reported': collapse(reported) if isinstance(reported, str) and reported.strip() else None,
    }


def saved_verification(saved, scope, base, reviewed):
    if (isinstance(saved, dict)
            and (saved.get('scope'), saved.get('base'), saved.get('sha')) == (scope, base, reviewed)
            and _valid_checks(saved.get('driver'))):
        return verification_record(saved['driver'], saved.get('reported'))
    return None


def format_verification(verification):
    record = verification_record((verification or {}).get('driver'), (verification or {}).get('reported'))
    checks = ', '.join(inline_code(cmd) for cmd in record['driver'])
    summary = f'Driver checks passed ({checks})'
    if record['reported']:
        summary += f"; reported: {record['reported']}"
    return summary


def verified_staged_modules(tree, path, content, state):
    staged = subprocess.check_output(['git', 'cat-file', 'blob', f'{tree}:{path}'])
    rendered = render_run(state).encode()
    _require(staged in (content, content.replace(b'\r\n', b'\n')) and staged.endswith(rendered),
             'staged modules file differs from expected evidence')
    committed_prefix = staged[:-len(rendered)]
    return {
        **state,
        'prefix_len': len(committed_prefix),
        'prefix_sha256': hashlib.sha256(committed_prefix).hexdigest(),
    }


def initial_state(plan, run_id, approved_sha, reviewed_sha, code_journal_name, groups, prefix):
    plan = Path(plan)
    if not prefix:
        separator = ''
    elif prefix.endswith((b'\n\n', b'\r\n\r\n')):
        separator = '---\n\n'
    elif prefix.endswith(b'\n'):
        separator = '\n---\n\n'
    else:
        separator = '\n\n---\n\n'
    return {
        'run_id': run_id,
        'plan': str(plan),
        'plan_name': plan.name,
        'code_journal': code_journal_name,
        'approved_sha': approved_sha,
        'reviewed_sha': reviewed_sha,
        'include_title': not bool(prefix),
        'separator': separator,
        'prefix_len': len(prefix),
        'prefix_sha256': hashlib.sha256(prefix).hexdigest(),
        'modules': [
            {
                'scope': ','.join(group['refs']),
                'refs': list(group['refs']),
                'reason': collapse(group['reason']),
                'acceptance': collapse(group['acceptance']),
                'status': 'pending',
                'reviewed_sha': None,
                'verification': None,
            }
            for group in groups
        ],
        'whole_plan': {
            'required': len(groups) > 1,
            'status': 'pending',
            'reviewed_sha': None,
            'verification': None,
            'scope': None,
        },
    }


def record_completion(state, scope, reviewed, verification):
    updated = copy.deepcopy(state)
    record = verification_record((verification or {}).get('driver'), (verification or {}).get('reported'))
    if scope == 'final-plan':
        updated['whole_plan'] = {
            'required': updated['whole_plan']['required'],
            'status': 'passed',
            'reviewed_sha': reviewed,
            'verification': record,
            'scope': 'final-plan',
        }
        return updated
    matched = [m for m in updated['modules'] if m['scope'] == scope]
    if len(matched) != 1:
        raise ValueError(f'unknown module scope for status update: {scope}')
    mod = matched[0]
    mod['status'] = 'completed'
    mod['reviewed_sha'] = reviewed
    mod['verification'] = record
    if not updated['whole_plan']['required']:
        updated['whole_plan'] = {
            'required': False,
            'status': 'passed',
            'reviewed_sha': reviewed,
            'verification': record,
            'scope': scope,
        }
    return updated


def render_run(state):
    lines = []
    if state['include_title']:
        lines.append(f"# {state['plan_name']} — Modules")
        lines.append('')
    lines.append(f"## Run {inline_code(state['run_id'])}")
    lines.append('')
    lines.append(f"- Plan: [{state['plan_name']}](./{state['plan_name']})")
    lines.append(f"- Plan commit: {inline_code(state['reviewed_sha'])}")
    if state['approved_sha'] != state['reviewed_sha']:
        lines.append(f"- Approved commit: {inline_code(state['approved_sha'])}")
    lines.append(f"- Archon run: {inline_code(state['run_id'])}")
    lines.append('- Order: ' + ' → '.join(m['scope'] for m in state['modules']))
    whole = state['whole_plan']
    lines.append(f"- Whole-plan acceptance: {'Passed' if whole['status'] == 'passed' else 'Pending'}")
    lines.append('')
    lines.append('| # | Module | Status | Reviewed Commit | Review Log |')
    lines.append('|---|---|---|---|---|')
    for i, mod in enumerate(state['modules'], 1):
        if mod['status'] == 'completed':
            status = 'Completed'
            sha_cell = inline_code(mod['reviewed_sha'][:12])
            log_cell = table_cell(review_link(state['code_journal'], mod['scope'], mod['reviewed_sha'], short_label=True))
        else:
            status = 'Pending'
            sha_cell = '—'
            log_cell = '—'
        lines.append(f"| {i} | {table_cell(inline_code(mod['scope']))} | {status} | {sha_cell} | {log_cell} |")
    for i, mod in enumerate(state['modules'], 1):
        lines.append('')
        lines.append(f"### {i}. {mod['scope']}")
        lines.append('')
        lines.append(f"- Status: {'Completed' if mod['status'] == 'completed' else 'Pending'}")
        lines.append(f"- Reason: {mod['reason']}")
        lines.append(f"- Acceptance: {mod['acceptance']}")
        if mod['status'] == 'completed':
            lines.append(f"- Reviewed commit: {inline_code(mod['reviewed_sha'])}")
            lines.append(f"- Verification: {format_verification(mod['verification'])}")
            lines.append(f"- Review log: {review_link(state['code_journal'], mod['scope'], mod['reviewed_sha'])}")
    lines.append('')
    lines.append('### Whole-plan acceptance')
    lines.append('')
    if whole['status'] == 'passed':
        label = 'Passed' if whole['required'] else 'Passed (covered by single-module review)'
        link_scope = whole.get('scope') or ('final-plan' if whole['required'] else state['modules'][0]['scope'])
        lines.append(f'- Status: {label}')
        lines.append(f"- Reviewed commit: {inline_code(whole['reviewed_sha'])}")
        lines.append(f"- Verification: {format_verification(whole['verification'])}")
        lines.append(f"- Review log: {review_link(state['code_journal'], link_scope, whole['reviewed_sha'])}")
    else:
        note = ('integration review required after all modules complete'
                if whole['required'] else 'covered by single-module whole-plan review')
        lines.append(f'- Status: Pending ({note})')
    return state['separator'] + '\n'.join(lines) + '\n'


def render_with_prior(state, prior_blob, error):
    """Validate recorded prefix metadata against prior_blob and return full rendered bytes."""
    prefix_len = state.get('prefix_len')
    _require(type(prefix_len) is int and prefix_len >= 0
             and isinstance(state.get('prefix_sha256'), str), error)
    _require(len(prior_blob) >= prefix_len, error)
    prefix = prior_blob[:prefix_len]
    _require(hashlib.sha256(prefix).hexdigest() == state['prefix_sha256'], error)
    return prefix + render_run(state).encode()


def prepare_update(path, state, reviewed, scope, verification):
    """Validate committed modules file against run state and compute next content and state."""
    require_safe_file(path, 'unsafe or missing modules file', required=True)
    prior = subprocess.check_output(['git', 'cat-file', 'blob', f'{reviewed}:{path}'])
    working = path.read_bytes()
    _require(working == prior or working.replace(b'\r\n', b'\n') == prior,
             'working modules file differs from committed state')
    mismatch = 'committed modules file differs from recorded run state'
    expected_prior = render_with_prior(state, prior, mismatch)
    _require(prior == expected_prior, mismatch)
    next_state = record_completion(state, scope, reviewed, verification)
    content = prior[:state['prefix_len']] + render_run(next_state).encode()
    return content, next_state
