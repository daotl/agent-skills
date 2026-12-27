"""Checkpoint evidence readers and transfer helpers for provider switching and review continuation."""
from acceptance_cli import REV_RE, require
import linked_run as lr
import stage_blockers as sb


SIMPLIFY_ARTIFACTS = ('impl-handoff', 'impl-verified', 'simplify-screen', 'simplify')
_CARRIED_MODULE_ARTIFACTS = (*SIMPLIFY_ARTIFACTS, 'impl-reconcile')


def _artifact_fields(record, artifact_names):
    return {key: record[key] for name in artifact_names
            if (key := name.replace('-', '_')) in record}


def simplify_fields(record):
    """Extract only simplification/implementation checkpoint fields (for review continuation)."""
    return _artifact_fields(record, SIMPLIFY_ARTIFACTS)


def seed_simplify(d, record):
    """Seed only simplification/implementation checkpoint artifacts into a child run."""
    for key, value in simplify_fields(record).items():
        d.store(key.replace('_', '-'), value)


def module_checkpoint_fields(record):
    """Extract all carried module checkpoint fields, including active impl-reconcile state."""
    return _artifact_fields(record, _CARRIED_MODULE_ARTIFACTS)


def seed_module_checkpoints(d, record):
    """Seed all carried module checkpoint artifacts (including impl-reconcile) into a switched child run."""
    for key, value in module_checkpoint_fields(record).items():
        d.store(key.replace('_', '-'), value)


def read_reconcile_evidence(d, artifacts, scope, base, head):
    """Validate an active impl-reconcile checkpoint before switching provider."""
    rec = lr.read_artifact(artifacts, 'impl-reconcile', required=False)
    if rec is None:
        return {}
    validated = sb.load_ready_reconcile(
        d,
        rec,
        scope=scope,
        base=base,
        head=head,
        rev_re=REV_RE,
        ancestry_check=lambda older, newer: lr.require_approved_ancestor(d, older, newer),
        test_only_guidance='inspect stage-status and run resume-stage --from implement before switching provider',
        pending_message='pending impl-reconcile gate; inspect stage-status and run resume-stage before switching provider',
    )
    return {'impl_reconcile': validated}


def read_simplify_evidence(d, artifacts, scope, base, head, implemented, verification, *, review):
    """Validate the original checkpoint even when later fixes advanced the review HEAD."""
    fields = {}
    for name in SIMPLIFY_ARTIFACTS:
        value = lr.read_artifact(artifacts, name, required=False)
        if value is not None:
            fields[name.replace('-', '_')] = value
    if not fields:  # Legacy parent, or implementation has not finished yet.
        return {}

    handoff = fields.get('impl_handoff')
    require(isinstance(handoff, dict), 'missing implementation checkpoint handoff')
    impl = handoff.get('impl_head')
    require(isinstance(impl, str) and REV_RE.fullmatch(impl) and impl != base
            and fields.get('impl_verified') == [scope, base, impl],
            'missing or mismatched implementation checkpoint; inspect stage-status and run resume-stage')
    require(isinstance(implemented, list) and len(implemented) == 2 and implemented[0] == scope
            and isinstance(implemented[1], list) and all(isinstance(s, str) for s in implemented[1])
            and d.pm.saved_verification(verification, scope, base, head if review else impl),
            'implementation checkpoint lacks matching skills or verification')
    lr.require_approved_ancestor(d, base, impl)
    effective = handoff.get('effective_base')
    require(isinstance(effective, str) and REV_RE.fullmatch(effective)
            and isinstance(handoff.get('proof_tests'), list)
            and isinstance(handoff.get('settled_decision_conflicts'), list)
            and all(isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged'
                    for c in handoff['settled_decision_conflicts']), 'invalid implementation handoff')
    if effective != base:
        lr.require_approved_ancestor(d, base, effective)
        lr.require_approved_ancestor(d, effective, impl)
    for key in ('impl_handoff', 'simplify_screen', 'simplify'):
        if key in fields:
            doc = fields[key]
            require(isinstance(doc, dict) and (doc.get('scope'), doc.get('base'), doc.get('impl_head'))
                    == (scope, base, impl), f'mismatched {key} checkpoint')
    screen = fields.get('simplify_screen')
    if screen is not None:
        require(screen.get('action') in ('run', 'skip'), 'invalid simplify screen')
    outcome = fields.get('simplify')
    if review:
        require(screen is not None and outcome is not None, 'incomplete simplify checkpoint for review')
        result = outcome.get('head')
        status = outcome.get('status')
        require(isinstance(result, str) and REV_RE.fullmatch(result)
                and status in ('skipped', 'no_op', 'applied', 'skipped_by_human')
                and (status == 'applied') == (result != impl), 'invalid simplify outcome')
        lr.require_approved_ancestor(d, impl, result)
        lr.require_approved_ancestor(d, result, head)
    else:
        require(outcome is None and (screen is None or sb.PENDING_INPUT.isdisjoint(screen)),
                'pending simplify gate; inspect stage-status and run resume-stage before switching provider')
        lr.require_approved_ancestor(d, impl, head)
    return fields


def resolve_final_findings_verification(artifacts, scope_name, base_sha, head, verification, *, code_commit=None):
    """Require matching verification for a completed findings commit that recorded structured verification."""
    if code_commit is None:
        code_commit = lr.read_artifact(artifacts, 'code-commit', required=False)
    has_committed_v = (
        isinstance(code_commit, dict)
        and code_commit.get('result') == 'again'
        and (code_commit.get('scope'), code_commit.get('base')) == (scope_name, base_sha)
        and 'prepare' not in code_commit
        and 'verification' in code_commit
    )
    if verification is not None:
        require(isinstance(verification, dict)
                and verification.get('scope') == scope_name
                and verification.get('base') == base_sha
                and verification.get('sha') == head,
                'parent verification artifact disagrees with verified HEAD')
        if has_committed_v:
            expected_v = {'scope': scope_name, 'base': base_sha, 'sha': head, **code_commit['verification']}
            require(verification == expected_v,
                    'parent verification artifact disagrees with last committed findings verification')
        return verification
    if has_committed_v:
        require(False,
                'missing parent verification artifact for verified findings commit; '
                'run code-route to restore verification before continuing or switching')
    return None
