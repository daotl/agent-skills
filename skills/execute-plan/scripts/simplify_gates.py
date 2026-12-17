"""Strict receipt and handoff validation for the two-phase module gates."""
from pathlib import Path
import re


def _keys(obj, names, label):
    if not isinstance(obj, dict) or set(obj) != set(names):
        raise ValueError(f'{label} requires exactly {", ".join(sorted(names))}')


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be a nonempty string')
    return value.strip()


def validate_receipt(d, receipt, *, simplify, blocker_fields):
    fields = {'status', 'not_published', 'skills', 'blocker'}
    fields.update(('changed', 'mode_used', 'summary') if simplify else ('verification', 'handoff'))
    _keys(receipt, fields, 'simplify receipt' if simplify else 'implementation receipt')
    status = receipt['status']
    if status not in ('complete', 'blocked', 'failed') or type(receipt['not_published']) is not bool:
        raise ValueError('invalid status or not_published')
    if receipt['blocker'] is not None:
        _keys(receipt['blocker'], blocker_fields, 'blocker')
        if not isinstance(receipt['blocker']['questions'], list):
            raise ValueError('blocker.questions must be a list')
    elif status == 'blocked':
        raise ValueError('blocked receipt requires a blocker')
    skills = d.used(receipt)
    if not simplify:
        _text(receipt['verification'], 'verification')
        return skills
    _text(receipt['summary'], 'summary')
    if type(receipt['changed']) is not bool:
        raise ValueError('changed must be a boolean')
    mode = receipt['mode_used']
    if mode not in ('single-pass', 'full-team', 'preflight', None):
        raise ValueError('invalid mode_used')
    if status == 'complete':
        if not skills:
            raise ValueError('simplify skills must identify the invoked method')
        if 'simplify' not in d.config().get('stages', {}):
            invoked = any(s.split()[0].split(':')[-1] == 'ce-simplify-code'
                          or (s.startswith('compound-engineering ') and s.endswith(' (ce-simplify-code)'))
                          for s in skills)
            if mode is None or not invoked:
                raise ValueError('built-in simplify requires mode_used and ce-simplify-code invocation provenance')
    return skills


def _proof_path(path):
    # These names become individual proof-test: tokens in another agent's prompt.
    if (not isinstance(path, str) or not re.fullmatch(r'[A-Za-z0-9_./+-]+', path)
            or path.startswith('-') or any(p in ('', '.', '..') for p in path.split('/'))):
        raise ValueError(f'unsafe proof_tests path: {path!r}')
    candidate = Path(path)
    if any(p.is_symlink() for p in (candidate, *candidate.parents)) or not candidate.is_file():
        raise ValueError(f'proof_tests must name existing non-symlink files: {path!r}')
    return path


def handoff(d, receipt, scope, base, head):
    from simplify_screen import coverage_base

    data = receipt['handoff']
    if data is None:
        if receipt['status'] == 'complete' and d.stage_adapter('implement') == 'ce-work':
            raise ValueError('completed ce-work implementation requires handoff')
        data = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[])
    _keys(data, ('simplified_through', 'proof_tests', 'settled_decision_conflicts'), 'handoff')
    through = data['simplified_through']
    if through is not None and not isinstance(through, str):
        raise ValueError('simplified_through must be a string or null')
    if not isinstance(data['proof_tests'], list) or not isinstance(data['settled_decision_conflicts'], list):
        raise ValueError('proof_tests and settled_decision_conflicts must be lists')
    conflicts = []
    for item in data['settled_decision_conflicts']:
        _keys(item, ('decision', 'evidence', 'routing'), 'settled_decision_conflicts entry')
        routing = item['routing']
        if routing == 'proceeded_and_flagged':
            routing = 'proceeded-and-flagged'
        if routing not in ('blocker', 'proceeded-and-flagged'):
            raise ValueError('invalid settled decision conflict routing')
        conflicts.append(dict(decision=_text(item['decision'], 'decision'),
                              evidence=_text(item['evidence'], 'evidence'), routing=routing))
    effective_base, note = coverage_base(base, head, through)
    return dict(scope=scope, base=base, impl_head=head, simplified_through=through,
                effective_base=effective_base, fallback_note=note,
                proof_tests=[_proof_path(p) for p in data['proof_tests']], settled_decision_conflicts=conflicts)
