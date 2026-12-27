"""Strict receipt and handoff validation for the two-phase module gates."""
import verification_evidence as ve


def _keys(obj, names, label):
    if not isinstance(obj, dict) or set(obj) != set(names):
        raise ValueError(f'{label} requires exactly {", ".join(sorted(names))}')


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'{label} must be a nonempty string')
    return value.strip()


def validate_receipt(d, receipt, *, simplify, blocker_fields):
    fields = {'status', 'not_published', 'skills', 'blocker'}
    fields.update(
        ('changed', 'mode_used', 'summary')
        if simplify
        else ('behavior_change', 'verification', 'verification_evidence', 'handoff')
    )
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
        if type(receipt['behavior_change']) is not bool:
            raise ValueError('behavior_change must be a boolean')
        if not isinstance(receipt['verification_evidence'], list):
            raise ValueError('verification_evidence must be a list')
        if status == 'complete':
            ve.validate_shape(receipt)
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
            if mode is None or not has_ce_simplify_skill(skills):
                raise ValueError('built-in simplify requires mode_used and ce-simplify-code invocation provenance')
    return skills


def has_ce_simplify_skill(skills):
    return any(s.split()[0].split(':')[-1] == 'ce-simplify-code'
               or (s.startswith('compound-engineering ') and s.endswith(' (ce-simplify-code)'))
               for s in skills)


def _proof_path(path):
    # These names become individual proof-test: tokens in another agent's prompt.
    if not ve.is_proof_token_path(path):
        raise ValueError(f'unsafe proof_tests path: {path!r}')
    if not ve.is_existing_regular_file(path):
        raise ValueError(f'proof_tests must name existing non-symlink files: {path!r}')
    return path


def inspect_proof_files(paths):
    for raw in paths:
        path = ve.evidence_path(raw)
        if not ve.is_existing_regular_file(path):
            raise ValueError(f'proof_tests must name existing non-symlink files: {raw!r}')


def validate_proof_paths(paths):
    return list(dict.fromkeys(_proof_path(p) for p in paths))


def resolve_coverage(handoff):
    from simplify_screen import coverage_base

    try:
        base, note = coverage_base(handoff['base'], handoff['impl_head'], handoff['simplified_through'])
    except (OSError, ValueError) as exc:
        raise ve.EvidenceInspectionError(f'cannot inspect handoff coverage: {exc}') from exc
    return {**handoff, 'effective_base': base, 'fallback_note': note}


def handoff(d, receipt, scope, base, head, *, inspect_files=True, resolve=True):

    data = receipt['handoff']
    if data is None:
        if receipt['status'] == 'complete' and d.stage_adapter('implement') == 'ce-work':
            raise ValueError('completed ce-work implementation requires handoff')
        data = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[])
    _keys(data, ('simplified_through', 'proof_tests', 'settled_decision_conflicts'), 'handoff')
    through = data['simplified_through']
    if through is not None and not isinstance(through, str):
        raise ValueError('simplified_through must be a string or null')
    if through is not None and d.stage_adapter('implement') == 'ce-work' and not has_ce_simplify_skill(d.used(receipt)):
        through = None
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
    handoff_tokens = [ve.evidence_path(p) for p in data['proof_tests']]
    for path in handoff_tokens:
        if not ve.is_safe_repo_path(path):
            raise ValueError(f'unsafe proof_tests path: {path!r}')
    has_unrepresentable = not all(map(ve.is_proof_token_path, handoff_tokens))
    if inspect_files:
        inspect_proof_files(handoff_tokens)
    result = dict(
        scope=scope, base=base, impl_head=head, simplified_through=through,
        proof_tests=[] if has_unrepresentable else list(dict.fromkeys(handoff_tokens)),
        settled_decision_conflicts=conflicts,
    )
    if has_unrepresentable:
        result['has_unrepresentable_proof_tests'] = True
        result['exact_proof_tests'] = list(dict.fromkeys(handoff_tokens))
    return resolve_coverage(result) if resolve else result
