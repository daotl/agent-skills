"""Verify, retry, and recheck adopted evidence checkpoints without re-importing code."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from acceptance_cli import archon, require, resolve_run, validate_run_uuid
import adoption_ledger as ledger
from adoption_run import validate_seeded
import linked_run as lr
import plan_modules as pm
from plan_acceptance import run_identity, validate_git
import simplify_gates as sg
import stage_blockers as sb
import verification_evidence as ve


def _verify_scope(d, marker, active):
    require(not d.dirty() and d.head() == marker['audit'], 'adoption verification checkout changed')
    scope = d.load('scope')
    require((scope['scope'], scope['base']) == (active['scope'], active['base']), 'adoption scope changed')
    if active['scope'] != 'final-plan':
        require(scope.get('refs') == active['scope'].split(','), 'adoption module context changed')
    d.require_canonical_plan(marker['approved'])
    patch = ledger.patch_summary(d, active['base'], d.head(), set(active['patch']['excludes']))
    require(patch['sha256'] == active['patch']['sha256'] and patch['paths'] == active['patch']['paths'],
            'adoption patch changed after preview')
    paths = set(patch['paths'])
    require(paths and not any(d.protected(p) for p in paths), 'empty adoption patch or protected-path changes')
    return scope, paths


def _recheck_completed(d, marker):
    immediate = [pending for pending in (marker.get('recheck') or []) if not pending.get('deferred_for')]
    if not immediate or d.file_for('adoption-recheck').exists():
        return
    require(d.head() == marker['audit'] and not d.dirty(), 'adoption recheck checkout changed')
    plan = Path(d.load('plan'))
    checked = {}
    for pending in immediate:
        paths = set(pending['paths'])
        require(paths and not any(d.protected(p) for p in paths), 'invalid adopted module verification scope')
        checked[pending['scope']] = d.verify(paths, base=pending['base'],
                                             pathspec=ledger.pathspec(ledger.review_exclusions(plan)))
        require(d.head() == marker['audit'] and not d.dirty(), 'adoption recheck modified the checkout')
    d.store('adoption-recheck', {'head': marker['audit'], 'checks': checked})


def _needs_evidence(selected):
    return (selected['scope'] != 'final-plan' and selected.get('first_stage') != 'implement'
            and (not (selected.get('verification') or {}).get('evidence') or selected.get('needs_simplify')))


def receipt_blocker_matches(blocker, error, artifacts):
    """Bind a modern evidence rejection to the failing gate's own diagnostic."""
    detail = f"; stage=adoption_verified; module={blocker.get('module')}; attempt={blocker.get('attempt')};"
    diagnostic = f"; diagnostics={artifacts / 'execute-plan-stage-blocker.json'}"
    return (blocker.get('status') == 'blocked' and blocker.get('category') == 'missing_input'
            and type(blocker.get('attempt')) is int and isinstance(error, str)
            and detail in error and diagnostic in error)


def receipt_rejection(artifacts, node, error, terminal):
    """Recognize a driver rejection, not an environment failure or an unanswered decision."""
    if node != 'adoption_verified':
        return None
    blocker = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    if blocker is not None:
        if (isinstance(blocker, dict) and blocker.get('stage') == 'adoption_verified'
                and blocker.get('resume_from') == 'adoption_evidence'
                and receipt_blocker_matches(blocker, error, artifacts)):
            return {'reason': blocker['reason'], 'blocker': blocker}
        return None
    if legacy_receipt_rejected(node, error, terminal):
        return {'reason': error, 'blocker': None}
    return None


def legacy_receipt_rejected(node, error, terminal):
    """Recognize the semantic errors from 0.11.1, which did not write a blocker."""
    if node != 'adoption_verified' or not isinstance(terminal, dict) or not isinstance(error, str):
        return False
    nodes = terminal.get('nodes')
    if not isinstance(nodes, list) or not all(isinstance(entry, dict) for entry in nodes):
        return False
    return (any(n.get('node_id') == 'adoption_evidence' and n.get('state') == 'completed' for n in nodes)
            and any(n.get('node_id') == node and n.get('state') == 'failed'
                    and n.get('failure_kind') == 'exec_failed' for n in nodes)
            and bool(re.search(r'(?:existing_tests_inspected|tests_reused_unchanged|tests_added_or_changed) path |'
                               r'code files changed while claiming behavior_change=false|behavior_change=true requires |'
                               r'verification_evidence (?:missing active plan unit|must be a list)', error)))


def _evidence_boundary(artifacts, marker, ctx):
    boundary = {k: lr.read_artifact(artifacts, k, required=(k != 'skipped'))
                for k in ('partition', 'completed', 'skipped', 'scope', 'modules-state')}
    require(boundary['completed'] == ctx['completed'] and (boundary['skipped'] or {}) == ctx['skipped']
            and boundary['partition']['modules'] == ctx['partition']['modules']
            and boundary['partition']['partition_sha'] == marker['audit'],
            'adoption prefix changed before evidence recovery')
    return boundary


def inspect_evidence_switch(d, artifacts, diagnosis, *, retry=None):
    """Replay only the committed adoption, allowing one fresh receipt after rejection."""
    if diagnosis.get('stuck_node') not in ('adoption_evidence', 'adoption_verified'):
        return None
    spent = lr.read_artifact(artifacts, 'adoption-evidence-retry', required=False)
    carried = None
    if spent is not None:
        # A second rejection spends the retry. A retry collector that failed before producing a
        # receipt (quota, adapter, disconnect) may switch routes, carrying the same retry forward.
        require(diagnosis['stuck_node'] == 'adoption_evidence' and retry is None,
                'adoption evidence receipt retry already used; inspect the last blocker')
        carried = spent.get('reason') if isinstance(spent, dict) else None
        require(isinstance(carried, str) and ve.adoption_retry_diagnostics(carried) == spent,
                'adoption evidence retry record cannot be carried to another route')
    if diagnosis['stuck_node'] == 'adoption_verified' and retry is None:
        return None
    require(retry is not None or diagnosis.get('category') in ('quota_exhausted', 'adapter_unavailable', 'transient_disconnect'),
            'adoption evidence failure needs inspection before switching providers')
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    if carried is not None and (sw := lr.read_artifact(artifacts, 'switch', required=False)) is not None:
        received = _retry_receipt_file(gitdir, sw['switch_id'])
        require(not received.exists(), 'adoption evidence retry already delivered a receipt')
    marker = lr.read_artifact(artifacts, 'adoption')
    intent = lr.read_artifact(artifacts, 'adoption-commit')
    require(marker.get('active') and not marker['final_clean'] and _needs_evidence(marker['active'])
            and not any(lr.read_artifact(artifacts, key, required=False) is not None for key in (
                'adoption-verified', 'verified', 'impl-verified', 'recovery', 'stage-resume')),
            'adoption evidence switch requires an unfinished evidence checkpoint')
    blocker = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    require((retry is not None and blocker == retry['blocker']) or blocker is None,
            'resolve the active stage blocker before switching adoption evidence')
    if blocker is not None:
        observed = blocker.get('observed_git', {})
        checked = blocker.get('checked_adoption')
        checkpoint = {'id': marker['id'], 'audit': marker['audit'], 'scope': marker['active']['scope'],
                      'base': marker['active']['base']}
        # A secondary Git observation can fail after the driver checked the exact audit and patch.
        # Revalidate that same checkpoint below; never substitute it for a known different/dirty checkout.
        observation_failed = (observed.get('head') == 'unknown' and observed.get('dirty') is None
                              and observed.get('inspection_error') and checked == checkpoint)
        require(blocker.get('module') == checkpoint['scope'] and observed.get('base') == checkpoint['base']
                and (observation_failed or (observed.get('head') == checkpoint['audit'] and observed.get('dirty') is False)),
                'evidence rejection no longer matches the adoption')
    from adoption_launch import inspect_record
    record = inspect_record(gitdir)
    require(record is not None and record['id'] == marker['id'], 'missing original adoption authorization')
    validate_seeded(d, marker, record=record, intent=intent)
    _verify_scope(d, marker, marker['active'])
    boundary = _evidence_boundary(artifacts, marker, record['context'])
    receipt_retry = retry['reason'] if retry else carried
    return {'marker': marker, 'intent': intent, 'record_digest': record['digest'],
            'boundary': boundary, **({'receipt_retry': receipt_retry} if receipt_retry else {})}


def evidence_switch_stage(checkpoint, pending, scope, limit):
    active = checkpoint['marker']['active']
    require(pending and pending[0] == active['scope'], 'adoption evidence scope differs from the active module')
    remaining = pending[1:]
    required = ['adoption_evidence', 'code_review', 'fix_code', 'final_review']
    if active.get('needs_simplify'):
        required.append('simplify')
    if remaining:
        required.append('implement')
    used = active['used_rounds']
    iterations = limit - used + bool(active.get('fix_report'))
    require(iterations >= 1, 'adopted review round budget is exhausted')
    return dict(resume_mode='switch_adoption_evidence', first_unfinished_stage='adoption_evidence',
                adoption_resume=checkpoint, active_scope=active['scope'], base_sha=active['base'],
                required_stages=required, remaining_modules=remaining, used_rounds=used,
                current_budget=limit, remaining_rounds=iterations, scope_ctx=scope)


def seed_evidence_switch(d, gitdir, checkpoint):
    from adoption_launch import inspect_record
    auth = inspect_record(gitdir)
    require(auth is not None and auth['digest'] == checkpoint['record_digest'], 'original adoption authorization changed')
    marker, intent = checkpoint['marker'], checkpoint['intent']
    validate_seeded(d, marker, record=auth, intent=intent)
    d.store('adoption-commit', intent)
    d.store('adoption', marker)
    if checkpoint.get('receipt_retry'):
        d.store('adoption-evidence-retry', ve.adoption_retry_diagnostics(checkpoint['receipt_retry']))


def validate_resumed_evidence(d, marker, *, include_non_retry=False):
    from adoption_launch import inspect_record
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    sw = d.load('switch')
    path = lr.no_symlink_components(gitdir, Path(lr.SWITCH_DIR_NAME) / sw['switch_id'] / 'record.json')
    stored = lr.read_json_file(path)
    checkpoint = stored['adoption_resume']
    auth = inspect_record(gitdir)
    require(auth is not None and auth['digest'] == checkpoint['record_digest']
            and marker == checkpoint['marker'] and d.load('adoption-commit') == checkpoint['intent'],
            'switched adoption checkpoint changed')
    retry = sb.optional_artifact(d, 'adoption-evidence-retry')
    expected = ve.adoption_retry_diagnostics(checkpoint.get('receipt_retry'))
    require(retry == expected, 'switched adoption evidence retry differs from authorization')
    validate_seeded(d, marker, record=auth, intent=checkpoint['intent'])
    return stored if expected is not None or include_non_retry else None


def _retry_receipt_file(gitdir, switch_id):
    require(isinstance(switch_id, str) and lr.CHILD_ID_RE.fullmatch(switch_id), 'invalid adoption retry switch')
    return lr.no_symlink_components(gitdir, Path(lr.SWITCH_DIR_NAME) / switch_id / 'retry-receipt.json')


def _check_retry_owner_locked(d, gitdir, marker, *, raw_receipt=None, require_existing_receipt=False, include_non_retry=False):
    """Validate linked-run switch ownership and retry receipt binding while child_run_lock is held."""
    switch_input = os.environ.get('INPUTS_SWITCH')
    if not d.file_for('switch').exists():
        require(not switch_input and not d.file_for('adoption-evidence-retry').exists(),
                'missing adoption retry switch authorization')
        return
    sw = d.load('switch')
    require(not switch_input or switch_input == sw['switch_id'], 'adoption retry differs from workflow switch input')
    run = run_identity(d)
    require(d.load('run') == run, 'adoption retry run marker does not match this artifact directory')
    run_id = run['run_id']
    stored = validate_resumed_evidence(d, marker, include_non_retry=include_non_retry)
    if stored is None:
        return
    received = _retry_receipt_file(gitdir, sw['switch_id'])
    parent_claim = lr.read_json_file(lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, stored['parent_run_id']),
                                     label='adoption retry parent claim')
    require(isinstance(parent_claim, dict) and parent_claim.get('switch_id') == sw['switch_id']
            and parent_claim.get('token') == stored['token'], 'adoption retry parent claim changed')
    incoming = lr.read_json_file(received.parent / 'claimed-run.json', label='adoption retry intake claim')
    require(incoming == run, 'adoption evidence retry intake belongs to a different run or artifact directory')
    lr.require_unclaimed(gitdir, run_id)
    if raw_receipt is not None and d.file_for('adoption-evidence-retry').exists():
        data = raw_receipt if isinstance(raw_receipt, str) else json.dumps(raw_receipt, sort_keys=True)
        receipt = {'run_id': run_id, 'digest': hashlib.sha256(data.encode()).hexdigest()}
        prior = lr.read_json_file(received, required=False, label='adoption retry receipt')
        if prior is None:
            require(not require_existing_receipt, 'saved adoption retry has no bound collector receipt')
            from provider_routing import require_adoption_collector_route
            require_adoption_collector_route(run_id, stored['resolved_route'])
            lr.publish_claim(received, json.dumps(receipt).encode(),
                             already_claimed_message='adoption evidence retry already delivered a receipt')
        else:
            require(prior == receipt, 'adoption evidence retry already delivered a different receipt')


def _check_retry_owner(d, marker, *, raw_receipt=None):
    """Use the linked-run claim as the handoff: only the leaf may deliver a receipt."""
    if not d.file_for('switch').exists():
        require(not os.environ.get('INPUTS_SWITCH') and not d.file_for('adoption-evidence-retry').exists(),
                'missing adoption retry switch authorization')
        return
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    with lr.child_run_lock(d, gitdir):
        _check_retry_owner_locked(d, gitdir, marker, raw_receipt=raw_receipt)


def verification_route(d):
    d.require_branch()
    marker = d.load('adoption')
    selected = marker['active']
    if not selected or marker['final_clean'] or selected.get('first_stage') == 'implement':
        return 'checks'
    _verify_scope(d, marker, selected)
    if _needs_evidence(selected):
        _check_retry_owner(d, marker)
        return 'evidence'
    return 'checks'


def _correction_candidate(receipt):
    return (isinstance(receipt, dict) and receipt.get('status') == 'complete' and receipt.get('not_published') is True
            and receipt.get('blocker') is None and not sb.extract_well_formed_conflicts(receipt)[0])


def _validate_evidence_receipt(d, ctx, audit, raw_receipt):
    scope, base = ctx['scope'], ctx['base']
    receipt, _, _ = sb.parse_raw_receipt(raw_receipt)
    if not _correction_candidate(receipt):
        # Operational stops and human decisions are not evidence corrections.
        if (isinstance(receipt, dict) and receipt.get('status') == 'complete'
                and receipt.get('not_published') is True and receipt.get('blocker') is None):
            questions, flagged = sb.extract_well_formed_conflicts(receipt)
            if questions:
                sb.fail_stage(d, prefix='adoption evidence blocked', stage='modules.adoption_verified',
                              module=scope, base=base, head=audit, raw_receipt=receipt,
                              category='human_decision_required', reason='blocking settled decision conflicts',
                              questions=questions, flagged_conflicts=(flagged or None))
        d.stg._work_receipt(d, raw_receipt, scope, base, audit, 'modules.adoption_verified', None)
        raise ValueError('not a completed, unpublished adoption evidence receipt')
    issues = []
    skills = ve.capture_issues(issues, sg.validate_impl_receipt_envelope, d, receipt)
    handoff = ve.capture_issues(issues, sg.handoff, d, receipt, scope, base, audit)
    structured = ve.capture_issues(issues, d.stg._validate_module_evidence, d, ctx, receipt, base, audit,
                                   collect_shape_issues=True)
    if issues:
        raise ve.EvidenceValidationError(dict.fromkeys(issues))
    return receipt, skills, handoff, structured


_PINNED_RUST_SYM_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*$')


def _require_runtime_selector_support(home, structured):
    """Ensure the untouched pinned runtime that Archon will resume can parse and strip every persisted :: selector."""
    selectors = []
    for entry in structured.get('entries', []):
        for field in ve.TEST_PATH_FIELDS:
            for ref in entry.get(field, []):
                path, sym = ve.split_test_ref(ref)
                if sym is not None:
                    selectors.append((ref, path, sym))
    if not selectors:
        return
    ve_file = lr.no_symlink_components(Path(home), Path('scripts') / 'verification_evidence.py')
    require(ve_file.is_file(), 'pinned runtime verification_evidence.py is missing; switch onto the upgraded runtime')
    try:
        source = ve_file.read_text(encoding='utf-8')
    except OSError as exc:
        raise ValueError(f'cannot read pinned runtime verification_evidence.py: {exc}') from exc
    if 'def split_test_ref(' in source:
        return
    if 'def split_rust_test_ref(' in source:
        unsupported = [ref for ref, path, sym in selectors
                       if not (path.endswith('.rs') and _PINNED_RUST_SYM_RE.fullmatch(sym))]
        require(not unsupported,
                'pinned runtime only supports Rust .rs::ident selectors and cannot safely resume these selectors '
                f'({", ".join(unsupported[:3])}); use switch-context or resume-stage --from adoption_evidence '
                'to continue on the upgraded runtime')
        return
    raise ValueError(
        'pinned runtime does not support :: test selectors in verification_evidence; '
        'use switch-context or resume-stage --from adoption_evidence to continue on the upgraded runtime'
    )


def _run_and_publish_verification(d, marker, active, ctx, paths, *, existing, expects_evidence,
                                  receipt, structured, skills, handoff, record_verify_failure):
    scope, base, audit = ctx['scope'], ctx['base'], marker['audit']
    if not existing or expects_evidence:
        stage = 'final_review.adoption_verified' if scope == 'final-plan' else 'modules.adoption_verified'
        if record_verify_failure:
            d.sd.check_blocking_before_stage(d, ctx, stage_prefix=stage)
        try:
            ran = d.verify(paths)
        except (OSError, subprocess.CalledProcessError) as exc:
            if record_verify_failure:
                d.stg.record_verify_exception(d, exc, stage=stage, module=scope, base=base)
            raise
        _verify_scope(d, marker, active)
        reported = receipt['verification'] if receipt else 'Destination checks rerun; source receipts are historical.'
        existing = pm.verification_record(ran, reported, evidence=structured)
    d.store('verification', {**existing, 'scope': scope, 'base': base, 'sha': audit})
    if scope != 'final-plan':
        d.store('implemented', [scope, skills or active.get('skills', [])])
    if active.get('needs_simplify'):
        d.store('impl-handoff', {**handoff, 'pending_receipt': receipt, 'pending_head': audit})
        d.store('impl-verified', [scope, base, audit])
    else:
        d.store('verified', [scope, base, audit])
    if active.get('fix_report') and not active.get('needs_simplify'):
        report = active['fix_report']
        d.validate_report(report)
        d.store('fix-receipt', dict(scope=scope, base=base, sha=audit, report=report))
    d.store('adoption-verified', [scope, base, audit])
    return 'verified'


def verify(d, raw_receipt=None):
    """Run normal mandatory verification on imported code without asking an implementer to replay it."""
    d.require_branch()
    marker = d.load('adoption')
    active = marker['active']
    _recheck_completed(d, marker)
    if not active or marker['final_clean'] or active.get('first_stage') == 'implement':
        return 'skip'
    ctx, paths = _verify_scope(d, marker, active)
    scope, base, audit = ctx['scope'], ctx['base'], marker['audit']
    if d.file_for('adoption-verified').exists():
        require(d.load('adoption-verified') == [scope, base, audit], 'adoption verification changed')
        return 'verified'
    existing = active.get('verification')
    structured = skills = handoff = receipt = None
    expects_evidence = _needs_evidence(active)
    require(expects_evidence == (raw_receipt is not None), 'adoption needs a current evidence receipt before verification')
    if expects_evidence:
        sb.check_blocking_before_stage(d, ctx, stage_prefix='adoption_verified')
        _check_retry_owner(d, marker, raw_receipt=raw_receipt)

        def reject_content(reason, rejected):
            attempted = d.file_for('adoption-evidence-retry').exists()
            sb.fail_stage(d, prefix='adoption evidence receipt rejected', stage='adoption_verified',
                          module=scope, base=base, category='missing_input', reason=reason,
                          raw_receipt=rejected, retryable=False, optional_evidence_file=True,
                          checked_adoption={'id': marker['id'], 'audit': audit, 'scope': scope, 'base': base},
                          resume_from='unknown_state' if attempted else 'adoption_evidence',
                          unblock_condition=(
                              ('The one evidence retry is exhausted. ' if attempted else
                               'For a still-invalid receipt, collect fresh evidence once: resume-stage --from '
                               'adoption_evidence --run RUN_ID or use switch-context. ')
                              + 'After upgrading the driver, recheck the saved receipt with resume-stage --from '
                              'adoption_verified --run RUN_ID; do not replay it directly with Archon.'))

        try:
            receipt, skills, handoff, structured = _validate_evidence_receipt(d, ctx, audit, raw_receipt)
        except ve.EvidenceValidationError as exc:
            reject_content(str(exc), sb.parse_raw_receipt(raw_receipt)[0])
    return _run_and_publish_verification(
        d, marker, active, ctx, paths, existing=existing, expects_evidence=expects_evidence,
        receipt=receipt, structured=structured, skills=skills, handoff=handoff, record_verify_failure=True,
    )


def _saved_collector_output(run_id, run, stop):
    nodes = stop.get('nodes', [])
    require(stop.get('first_failed_node') == 'adoption_verified'
            and any(n.get('node_id') == 'adoption_verified' and n.get('state') == 'failed'
                    and n.get('failure_kind') == 'exec_failed' for n in nodes)
            and any(n.get('node_id') == 'adoption_evidence' and n.get('state') == 'completed' for n in nodes),
            'run did not stop at the adoption receipt gate after collecting evidence')
    results = [e for e in run.get('events', []) if e.get('event_type') == 'node_completed'
               and e.get('step_name') == 'adoption_evidence']
    require(len(results) == 1 and results[0].get('workflow_run_id') == run_id,
            'no unique completed collector output for this run')
    raw = results[0]['data'].get('node_output')
    parsed, _, error = sb.parse_raw_receipt(raw)
    require(isinstance(raw, str) and not error and _correction_candidate(parsed),
            'saved collector output is not a complete, unpublished evidence receipt')
    return raw, parsed


def _require_saved_rejection(d, stop, artifacts, marker, parsed):
    gate = next(n for n in stop['nodes'] if n.get('node_id') == 'adoption_verified' and n.get('state') == 'failed')
    blocker = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    active = marker['active']
    require(active and not marker['final_clean'] and _needs_evidence(active), 'not an adopted evidence checkpoint')
    checkpoint = dict(id=marker['id'], audit=marker['audit'], scope=active['scope'], base=active['base'])
    if blocker is None and d.file_for('adoption-verified').exists():
        return  # Verification passed on an earlier invocation but Archon resume was interrupted.
    require(isinstance(blocker, dict) and receipt_blocker_matches(blocker, gate.get('error'), artifacts)
            and not blocker.get('decision_questions') and blocker.get('raw_receipt') == parsed
            and blocker.get('checked_adoption') == checkpoint,
            'saved rejection does not bind this receipt to the adoption checkpoint')
    observed = blocker['observed_git']
    require(observed.get('base') == checkpoint['base'] and (
        (observed.get('head') == checkpoint['audit'] and observed.get('dirty') is False)
        or (observed.get('head') == 'unknown' and observed.get('dirty') is None and observed.get('inspection_error'))),
        'saved rejection is from a different or dirty checkout')


def resume_saved_evidence(d, run_id):
    """Recheck the recorded outcome with this driver; let Archon resume its original snapshot."""
    run_id = validate_run_uuid(run_id)

    def with_events(*args):
        return archon(*args, '--events') if args[:2] == ('workflow', 'get') else archon(*args)

    def resolve(*, events=False):
        return resolve_run(run_id, archon_fn=with_events if events else archon, check_runtime=lr.resolve_parent_runtime,
                           status_message='adoption evidence recheck requires the exact failed run')

    try:
        _, _, _, _, _, _, artifacts, _, _ = resolve()
        # Bind the writer lock before reading or publishing receipts. The active run scene
        # is read again under the lock, not taken from the initial lookup.
        with d.exclusive_file_lock(artifacts / 'execute-plan-run.json', 'rb', lock_at_eof=True):
            run, stop, _, gitdir, _, _, live_artifacts, inputs, runtime = resolve(events=True)
            require(live_artifacts == artifacts, 'run artifact directory changed before evidence recheck')
            home, kind, child_id = runtime
            require(kind in ('adoption', 'switch'), 'not a pinned adoption or adoption switch runtime')
            env = {**{f'INPUTS_{key.upper()}': None for key in ('adoption', 'switch', 'jump', 'continuation')},
                   'ARTIFACTS_DIR': str(artifacts), 'INPUTS_HOME': str(home), 'INPUTS_REV': inputs['rev'],
                   'INPUTS_PLAN': inputs['plan'], f'INPUTS_{kind.upper()}': child_id}
            saved = {key: os.environ.get(key) for key in env}
            try:
                for key, value in env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                with lr.child_run_lock(d, gitdir):
                    lr.require_unclaimed(gitdir, run_id)
                    validate_git(d)
                    require(d.load('run') == run_identity(d), 'adoption run identity changed before evidence recheck')
                    lr.validate_parent_chain(gitdir, home, artifacts, kind, child_id, run_id)
                    head = d.head()
                    lr.check_no_pending_commit_intent(artifacts, head, action_label='rechecking adoption evidence')
                    lr.require_config_unchanged(d, inputs['rev'], head)
                    from adoption_launch import inspect_record
                    marker = lr.read_artifact(artifacts, 'adoption')
                    authorization = inspect_record(gitdir)
                    require(authorization is not None and authorization['id'] == marker['id'],
                            'missing original adoption authorization')
                    validate_seeded(d, marker, record=authorization, intent=lr.read_artifact(artifacts, 'adoption-commit'))
                    raw, parsed = _saved_collector_output(run_id, run, stop)
                    _require_saved_rejection(d, stop, artifacts, marker, parsed)
                    d.require_branch()
                    active = marker['active']
                    ctx, paths = _verify_scope(d, marker, active)
                    scope, base, audit = ctx['scope'], ctx['base'], marker['audit']
                    _check_retry_owner_locked(d, gitdir, marker, raw_receipt=raw,
                                              require_existing_receipt=True, include_non_retry=True)
                    if d.file_for('adoption-verified').exists():
                        require(d.load('adoption-verified') == [scope, base, audit], 'adoption verification changed')
                    else:
                        # Leave the saved receipt, rejection and retry budget unchanged if still invalid.
                        receipt, skills, handoff, structured = _validate_evidence_receipt(d, ctx, audit, raw)
                        _require_runtime_selector_support(home, structured)
                        _recheck_completed(d, marker)
                        _run_and_publish_verification(
                            d, marker, active, ctx, paths, existing=active.get('verification'), expects_evidence=True,
                            receipt=receipt, structured=structured, skills=skills, handoff=handoff,
                            record_verify_failure=False,
                        )
                    sb.clear_active_blocker(d, resolution='saved_receipt_rechecked', expected_stages=('adoption_verified',))
            finally:
                for key, value in saved.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
            recovery = f'inspect the same run and retry `archon workflow resume {run_id}` if it is still stopped'
            try:
                resumed = subprocess.run(['archon', 'workflow', 'resume', run_id, '--detach'],
                                         capture_output=True, text=True, timeout=60)
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise ValueError(f'saved receipt verified, but Archon resume was not confirmed: {exc}; {recovery}') from exc
            require(resumed.returncode == 0, f'saved receipt verified, but Archon resume failed: {resumed.stderr.strip()}; {recovery}')
            return dict(status='resumed', run_id=run_id, audit=marker['audit'], scope=marker['active']['scope'])
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError(f'incomplete adoption recovery metadata: {exc}') from exc
