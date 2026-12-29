"""Deterministic Markdown companion file (<name>-plan-modules.md) for module partition and progress."""
import copy
import hashlib
from pathlib import Path
import re
import subprocess

from journal_canonicalize import canonicalize_summary_line
from journal_commit import require_safe_file
import verification_evidence as ve


PARTITION_SUBJECT = 'plan modules: record partition'
MODULES_FILTER_ERROR = 'Git filter changes module status evidence; inspect attributes'
SKIPPED_STATUS = 'skipped_by_human'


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


def audit_link(journal_name, heading, *, short_label=False, display_label=None):
    target = f'./{journal_name}#{gfm_anchor(heading)}'
    if short_label:
        return f'[skip-audit]({target})'
    label = display_label or heading
    return f'[{journal_name} ({inline_code(label)})]({target})'


def _valid_checks(ran):
    return isinstance(ran, list) and bool(ran) and all(isinstance(x, str) and x.strip() for x in ran)


def normalize_checks(ran):
    return list(ran) if _valid_checks(ran) else ['git diff --check']


def verification_record(driver, reported=None, *, evidence=None):
    record = {
        'driver': normalize_checks(driver),
        'reported': collapse(reported) if isinstance(reported, str) and reported.strip() else None,
    }
    if isinstance(evidence, dict) and type(evidence.get('behavior_change')) is bool:
        record['evidence'] = evidence
    return record


def matches_verification(saved, scope, base, reviewed):
    return (isinstance(saved, dict)
            and (saved.get('scope'), saved.get('base'), saved.get('sha')) == (scope, base, reviewed))


def saved_verification(saved, scope, base, reviewed):
    if matches_verification(saved, scope, base, reviewed) and _valid_checks(saved.get('driver')):
        return verification_record(saved['driver'], saved.get('reported'), evidence=saved.get('evidence'))
    return None


def verification_matches_journal(recorded, verification, scope, base, reviewed):
    """Compare recorded review verification against journal fields while validating optional scope/base/sha bindings."""
    if not isinstance(recorded, dict):
        return False
    expected_binding = {'scope': scope, 'base': base, 'sha': reviewed}
    present_binding = set(recorded) & set(expected_binding)
    if present_binding not in (set(), set(expected_binding)):
        return False
    if any(recorded[k] != expected_binding[k] for k in present_binding):
        return False
    journal_fields = {k: v for k, v in recorded.items() if k not in expected_binding}
    return journal_fields == verification


def carried_section_recorded(journal_text, title, expected_section, *, verification=None):
    """Verify a carried clean review's pre-adoption module journal section structurally."""
    heading = f'\n### {title}\n'
    if heading not in expected_section:
        return False
    evidence = verification.get('evidence') if isinstance(verification, dict) else None
    ver_prefix = None
    if isinstance(verification, dict) and isinstance(evidence, dict):
        base_evidence = {**evidence, 'superseded': [], 'observation_history': []}
        if ve.format_summary(base_evidence) is not None:
            ver_prefix = f"- Verification: {format_verification({**verification, 'evidence': base_evidence})}; "

    def _section_parts(raw_text):
        lines = [ln for ln in raw_text.splitlines() if ln.strip()]
        ver_lines = [ln for ln in lines if ln.startswith('- Verification: ')]
        if len(ver_lines) != 1:
            return None
        has_acceptance = any(ln.startswith('- Acceptance: ') for ln in lines)
        exact_lines = [ln for ln in lines if not ln.startswith(('- Acceptance: ', '- Verification: '))]
        return has_acceptance, canonicalize_summary_line(ver_lines[0], evidence=evidence, prefix=ver_prefix), exact_lines

    expected = _section_parts(expected_section.split(heading, 1)[1])
    if expected is None:
        return False
    needs_acceptance, expected_ver, exact_lines = expected
    for part in journal_text.split(heading)[1:]:
        candidate = _section_parts(part.split('\n### ', 1)[0])
        if candidate is None:
            continue
        has_acceptance, cand_ver, cand_exact = candidate
        if (not needs_acceptance or has_acceptance) and cand_ver == expected_ver and cand_exact == exact_lines:
            return True
    return False


def format_verification(verification):
    record = verification_record(
        (verification or {}).get('driver'),
        (verification or {}).get('reported'),
        evidence=(verification or {}).get('evidence'),
    )
    # Keep argument whitespace intact; only the Markdown report needs a single line.
    checks = ', '.join(inline_code(re.sub(r'[\r\n\v\f\x1c-\x1e\x85\u2028\u2029]', r'\\n', cmd))
                       for cmd in record['driver'])
    summary = f'Driver checks passed ({checks})'
    if record['reported']:
        summary += f"; reported: {record['reported']}"
    ev_summary = ve.format_summary(record.get('evidence'))
    if ev_summary:
        summary += f'; evidence: {ev_summary}'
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
    record = verification_record(
        (verification or {}).get('driver'),
        (verification or {}).get('reported'),
        evidence=(verification or {}).get('evidence'),
    )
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


def record_skip(state, skipped_scopes, skip_info):
    """Record human-authorized skipped_by_human status without claiming verification or review passed."""
    _require(isinstance(skipped_scopes, list) and bool(skipped_scopes), 'skipped_scopes must be a non-empty list')
    _require(isinstance(skip_info, dict)
             and isinstance(skip_info.get('head'), str) and bool(skip_info['head'].strip())
             and isinstance(skip_info.get('target'), str) and bool(skip_info['target'].strip())
             and isinstance(skip_info.get('authorized_by'), str) and bool(skip_info['authorized_by'].strip())
             and isinstance(skip_info.get('executed_by'), str) and bool(skip_info['executed_by'].strip())
             and isinstance(skip_info.get('execution'), str) and bool(skip_info['execution'].strip())
             and isinstance(skip_info.get('reason'), str) and bool(skip_info['reason'].strip())
             and isinstance(skip_info.get('log_heading'), str) and bool(skip_info['log_heading'].strip()),
             'invalid skip audit metadata')
    updated = copy.deepcopy(state)
    normalized = {
        'status': SKIPPED_STATUS,
        'head': skip_info['head'],
        'target': collapse(skip_info['target']),
        'authorized_by': collapse(skip_info['authorized_by']),
        'executed_by': collapse(skip_info['executed_by']),
        'execution': collapse(skip_info['execution']),
        'reason': collapse(skip_info['reason']),
        'log_heading': skip_info['log_heading'],
    }
    if isinstance(skip_info.get('jump_id'), str) and skip_info['jump_id'].strip():
        normalized['jump_id'] = skip_info['jump_id'].strip()
    if isinstance(skip_info.get('parent_run_id'), str) and skip_info['parent_run_id'].strip():
        normalized['parent_run_id'] = skip_info['parent_run_id'].strip()
    if isinstance(skip_info.get('recorded_at'), str) and skip_info['recorded_at'].strip():
        normalized['recorded_at'] = skip_info['recorded_at'].strip()

    by_scope = {m['scope']: m for m in updated['modules']}
    for scope in skipped_scopes:
        _require(scope in by_scope, f'unknown module scope for skip update: {scope}')
        mod = by_scope[scope]
        _require(mod.get('status') == 'pending', f'module {scope} cannot be marked {SKIPPED_STATUS} from status {mod.get("status")!r}')
        mod['status'] = SKIPPED_STATUS
        mod['reviewed_sha'] = None
        mod['verification'] = None
        mod['skip'] = dict(normalized)
    return updated


def _format_skip_actor(skip):
    auth = skip['authorized_by']
    exec_by = skip['executed_by']
    if skip.get('execution') == 'on-behalf' and exec_by != auth:
        return f'{inline_code(auth)} (executed by {inline_code(exec_by)})'
    return f'{inline_code(auth)} ({skip.get("execution", "direct-human")})'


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
        elif mod['status'] == SKIPPED_STATUS:
            skip = mod['skip']
            status = inline_code(SKIPPED_STATUS)
            sha_cell = '—'
            log_cell = table_cell(audit_link(state['code_journal'], skip['log_heading'], short_label=True))
        else:
            status = 'Pending'
            sha_cell = '—'
            log_cell = '—'
        lines.append(f"| {i} | {table_cell(inline_code(mod['scope']))} | {status} | {sha_cell} | {log_cell} |")
    for i, mod in enumerate(state['modules'], 1):
        lines.append('')
        lines.append(f"### {i}. {mod['scope']}")
        lines.append('')
        if mod['status'] == 'completed':
            lines.append('- Status: Completed')
        elif mod['status'] == SKIPPED_STATUS:
            lines.append(f'- Status: {inline_code(SKIPPED_STATUS)} (human-authorized jump; not verified or code-reviewed)')
        else:
            lines.append('- Status: Pending')
        lines.append(f"- Reason: {mod['reason']}")
        lines.append(f"- Acceptance: {mod['acceptance']}")
        if mod['status'] == 'completed':
            lines.append(f"- Reviewed commit: {inline_code(mod['reviewed_sha'])}")
            lines.append(f"- Verification: {format_verification(mod['verification'])}")
            lines.append(f"- Review log: {review_link(state['code_journal'], mod['scope'], mod['reviewed_sha'])}")
        elif mod['status'] == SKIPPED_STATUS:
            skip = mod['skip']
            lines.append(
                f"- Skip authorization: {_format_skip_actor(skip)}; "
                f"target: {inline_code(skip['target'])}; commit at jump: {inline_code(skip['head'])}"
            )
            lines.append(f"- Skip reason: {skip['reason']}")
            short_head = skip['head'][:12]
            display = f"jump to {skip['target']} @ {short_head}"
            lines.append(f"- Audit log: {audit_link(state['code_journal'], skip['log_heading'], display_label=display)}")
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


def _validate_committed_modules(path, state, rev):
    require_safe_file(path, 'unsafe or missing modules file', required=True)
    prior = subprocess.check_output(['git', 'cat-file', 'blob', f'{rev}:{path}'])
    working = path.read_bytes()
    _require(working == prior or working.replace(b'\r\n', b'\n') == prior,
             'working modules file differs from committed state')
    mismatch = 'committed modules file differs from recorded run state'
    expected_prior = render_with_prior(state, prior, mismatch)
    _require(prior == expected_prior, mismatch)
    return prior


def prepare_update(path, state, reviewed, scope, verification):
    """Validate committed modules file against run state and compute next content and state."""
    prior = _validate_committed_modules(path, state, reviewed)
    next_state = record_completion(state, scope, reviewed, verification)
    content = prior[:state['prefix_len']] + render_run(next_state).encode()
    return content, next_state


def prepare_skip_update(path, state, head_sha, skipped_scopes, skip_info):
    """Validate committed modules file against run state and record skipped_by_human entries."""
    prior = _validate_committed_modules(path, state, head_sha)
    next_state = record_skip(state, skipped_scopes, skip_info)
    content = prior[:state['prefix_len']] + render_run(next_state).encode()
    return content, next_state
