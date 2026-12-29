"""Implementation, reconciliation, simplification, and fix verification gates."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile

from git_scene import check_split_index, hash_path_entry, index_entries_digest
import simplify_gates as sg
import stage_blockers as sb
import verification_evidence as ve


def _require(condition, message):
    if not condition:
        raise ValueError(message)


@contextmanager
def _gate_outage_boundary(d, *, stage, scope, base, head, raw_receipt=None, process=None,
                          recheck_stored=False, on_outage=None):
    """Uniformly convert any Git/IO/evidence-inspection outage inside a gate body into a structured blocker."""
    try:
        yield
    except sb.BlockerPersistenceError:
        raise
    except (ve.EvidenceInspectionError, OSError, subprocess.SubprocessError) as exc:
        if on_outage is not None:
            on_outage(exc)
            return
        if recheck_stored:
            raise ValueError(f'evidence inspection blocked during stored receipt recheck: {exc}') from exc
        _inspection_blocked(d, {'scope': scope, 'base': base}, stage, raw_receipt, process, exc, head=head)


def _write_verification(d, scope, base, rev, ran, reported, *, evidence=None):
    d.store('verification', dict(scope=scope, base=base, sha=rev,
                                 **d.pm.verification_record(ran, reported, evidence=evidence)))


def record_verify_exception(d, exc, *, stage, module, base, fix_digest=None, raw_receipt=None, head=None, sealed_fix=False):
    """Only a completed failing command can establish eligibility for explicit rework."""
    if isinstance(exc, subprocess.CalledProcessError):
        command = shlex.join(exc.cmd) if isinstance(exc.cmd, (list, tuple)) else str(exc.cmd)
        code, stdout, stderr = exc.returncode, exc.stdout, exc.stderr
        failed = code > 0
        reason = f'verification command failed (exit {code}): {command}'
    else:
        command, code = getattr(exc, 'filename', None), 126 if isinstance(exc, PermissionError) else 127
        stdout, stderr, failed = None, str(exc), False
        reason = f'verification command unavailable: {exc}'
    return sb.record_stage_blocker(
        d, stage=stage, module=module, base=base, raw_receipt=raw_receipt, reason=reason,
        category='verification_failed' if failed else 'environment_unavailable',
        failed_fix_digest=fix_digest if failed and not sealed_fix else None,
        unblock_condition=('Keep HEAD and sealed edits unchanged. Do not commit. If repairing the environment alone '
                           'suffices, run resume-stage and resume the workflow to retry verification. Otherwise preserve '
                           'the failed edits separately, restore the clean reviewed checkout and supply a full replacement '
                           'review via recovery-context and supply-review before running resume-stage.' if sealed_fix else None),
        process=dict(exit_code=code, command=command, stdout=stdout, stderr=stderr, log_path=None),
        head=head,
    )


def _run_verify_with_diagnostics(d, paths, *, stage, module, base, raw_receipt=None, prefix='implementation blocked', head=None):
    try:
        return d.verify(paths)
    except (OSError, subprocess.CalledProcessError) as exc:
        rec = record_verify_exception(d, exc, stage=stage, module=module, base=base, raw_receipt=raw_receipt, head=head)
        raise ValueError(sb.format_blocker_error(rec, d.file_for('stage-blocker'), prefix=prefix)) from exc


def _deferred_recheck_paths(d, scope):
    adoption = d.adoption_state() if hasattr(d, 'adoption_state') else None
    if not isinstance(adoption, dict):
        return set()
    paths = set()
    for pending in adoption.get('recheck') or ():
        if isinstance(pending, dict) and pending.get('deferred_for') == scope:
            entry_paths = set(pending.get('paths') or ())
            _require(entry_paths and not any(d.protected(p) for p in entry_paths),
                     'invalid adopted module verification scope')
            paths |= entry_paths
    return paths


def _protected_hits(d, scope, base, rev, paths):
    hits = set(sb.protected_paths_for(d, paths))
    adoption = d.adoption_state() if hasattr(d, 'adoption_state') else None
    if adoption:
        check_base = adoption['audit'] if (adoption.get('active') or {}).get('scope') == scope else base
        post_base = d.git_paths(*d.TREE_PATHS, check_base, rev)
        hits |= set(sb.protected_paths_for(d, post_base))
    return sorted(hits)


def _check_module_commit(d, scope, base, rev, *, stage, raw_receipt, process, run_checks=True, recovery_paths=(), saved_checks=None, record_blocker=True):
    """Apply checkout guards even when reusing an unchanged commit's checks."""
    def stop(reason, category='unknown_state', prefix=None, *, drop_handoff=False):
        if not record_blocker:
            raise ValueError(f'{prefix or reason}: {reason}' if prefix and prefix != reason else reason)
        pending_key = ('impl-handoff' if stage == 'modules.impl_verified'
                       else ('simplify-screen' if stage == 'modules.simplify_verified' else None))
        done_key = ('impl-verified' if stage == 'modules.impl_verified'
                    else ('verified' if stage == 'modules.simplify_verified' else None))
        pending = (sb.optional_artifact(d, pending_key) or {}) if pending_key else {}
        matching_pending = bool(
            pending_key and pending.get('pending_head') == rev and pending.get('pending_receipt') == raw_receipt
        )
        flagged = []
        if stage in ('modules.impl_verified', 'modules.impl_reconcile_verified'):
            pending_flags = ([c for c in pending.get('settled_decision_conflicts', [])
                              if isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged']
                             if (stage == 'modules.impl_verified' and matching_pending) else [])
            _, receipt_flags = sb.extract_well_formed_conflicts(raw_receipt)
            flagged = sb.merge_conflicts(pending_flags, receipt_flags)
        verif_intact = stage != 'modules.simplify_verified'
        if not verif_intact and matching_pending and isinstance(pending.get('impl_head'), str):
            try:
                verif_intact = d.pm.saved_verification(
                    sb.optional_artifact(d, 'verification'), scope, base, pending['impl_head'],
                ) is not None
            except (OSError, ValueError):
                verif_intact = False
        dropping_handoff = bool(
            drop_handoff and pending_key and matching_pending and verif_intact and not d.file_for(done_key).exists()
        )
        blocker = sb.record_stage_blocker(d, stage=stage, module=scope, category=category,
                                          reason=reason, raw_receipt=raw_receipt, process=process, base=base,
                                          flagged_conflicts=(flagged or None), head=rev,
                                          gate_retryable=not drop_handoff,
                                          ignore_pending_handoff=dropping_handoff)
        if dropping_handoff:
            try:
                d.file_for(pending_key).unlink(missing_ok=True)
            except OSError as exc:
                raise sb.BlockerPersistenceError(f"{exc}; diagnostics={d.file_for('stage-blocker')}") from exc
        raise ValueError(sb.format_blocker_error(blocker, d.file_for('stage-blocker'), prefix=prefix or reason))

    simplify = stage == 'modules.simplify_verified'
    try:
        dirty = d.dirty()
        anc = subprocess.run(['git', 'merge-base', '--is-ancestor', base, 'HEAD'], capture_output=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        stop(f'cannot inspect module checkout: {exc}', 'environment_unavailable')
    if dirty:
        actor = 'simplifier' if simplify else 'implementer'
        stop(f'the {actor} must commit its work and return a clean tree', drop_handoff=True)
    if anc.returncode not in (0, 1):
        stop(f'cannot inspect module ancestry (exit {anc.returncode})', 'environment_unavailable')
    if anc.returncode == 1:
        stop('HEAD is not descended from module base; inspect commit history before continuing',
             prefix='implementation blocked', drop_handoff=True)
    try:
        paths = d.cumulative()
        protected_hits = _protected_hits(d, scope, base, rev, paths)
    except (OSError, subprocess.CalledProcessError) as exc:
        stop(f'cannot enumerate committed paths: {exc}', 'environment_unavailable')
    if not paths or protected_hits:
        reason = ('empty implementation: no net changes committed beyond module base'
                  if not paths else f'modified protected workflow/plan artifacts: {", ".join(protected_hits)}')
        prefix = 'implementation blocked' if protected_hits and stage == 'modules.impl_verified' else 'empty implementation or modified workflow/plan artifacts'
        stop(reason, 'verification_failed', prefix, drop_handoff=True)
    # A protected commit needs a corrective commit, not replay of a missing proof file.
    if stage in ('modules.impl_verified', 'modules.impl_reconcile_verified') and run_checks and raw_receipt.get('handoff'):
        try:
            sg.inspect_proof_files(raw_receipt['handoff']['proof_tests'], tree=rev)
        except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError) as exc:
            if not record_blocker:
                raise ValueError(f'evidence inspection blocked: {exc}') from exc
            _inspection_blocked(d, d.load('scope'), stage, raw_receipt, process, exc, head=rev)
        except ValueError as exc:
            prefix = 'reconciliation blocked' if stage == 'modules.impl_reconcile_verified' else 'implementation blocked'
            stop(str(exc), prefix=prefix)
    try:
        deferred_paths = _deferred_recheck_paths(d, scope)
    except (OSError, subprocess.CalledProcessError) as exc:
        stop(f'cannot load deferred adoption recheck scope: {exc}', 'environment_unavailable')
    except ValueError as exc:
        stop(str(exc), 'verification_failed', drop_handoff=True)
    ran = None
    if saved_checks is not None:
        try:
            expected_checks = ['git diff --check', *map(shlex.join, d.selected_checks(paths | deferred_paths))]
        except (OSError, subprocess.CalledProcessError) as exc:
            stop(f'cannot load verification checks: {exc}', 'environment_unavailable')
        if saved_checks == expected_checks:
            ran = saved_checks
    if ran is None and run_checks:
        verify_paths = paths | set(recovery_paths) | deferred_paths
        if record_blocker:
            ran = _run_verify_with_diagnostics(
                d, verify_paths,
                stage=stage, module=scope, base=base, raw_receipt=raw_receipt,
                prefix='simplify blocked' if simplify else 'implementation blocked',
                head=rev,
            )
        else:
            try:
                ran = d.verify(verify_paths)
            except (OSError, subprocess.CalledProcessError) as exc:
                raise ValueError(f'verification failed during stored receipt recheck: {exc}') from exc
    try:
        d.require_branch()
        if d.head() != rev or d.dirty():
            raise ValueError('verification changed the implementation')
        adoption = d.adoption_state() if hasattr(d, 'adoption_state') else None
        d.require_canonical_plan(adoption['approved'] if adoption else rev)
    except (OSError, subprocess.CalledProcessError) as exc:
        stop(str(exc), 'environment_unavailable')
    except ValueError as exc:
        stop(str(exc), 'verification_failed', drop_handoff=True)
    return ran


def verify_module_commit(
    d,
    scope,
    base,
    rev,
    *,
    skills,
    reported_verification,
    resolution,
    raw_receipt=None,
    process=None,
):
    """Publish a single-phase verification for legacy Python callers."""
    ran = _check_module_commit(d, scope, base, rev, stage='modules.verified',
                               raw_receipt=raw_receipt, process=process)
    d.store('implemented', [scope, skills])
    _write_verification(d, scope, base, rev, ran, reported_verification)
    d.store('verified', [scope, base, rev])
    d.file_for('stage-resume').unlink(missing_ok=True)
    sb.clear_active_blocker(
        d,
        resolution=resolution,
        expected_stages=('modules.implement', 'modules.verified'),
    )
    return ran


def run_implemented(d, receipt, *, process=None):
    """Validate implementation receipt, persist blocker diagnostics on any stop, and verify commit."""
    d.require_branch()
    rev = d.head()
    if d.pending_review('code'):
        d.recovered_report()
    scope_ctx = d.load('scope')
    scope, base = scope_ctx['scope'], scope_ctx['base']

    parsed, skills, _ = _work_receipt(d, receipt, scope, base, rev, 'modules.verified', process)
    verification_text = parsed['verification']
    verify_module_commit(
        d,
        scope,
        base,
        rev,
        skills=skills,
        reported_verification=verification_text,
        resolution='verified',
        raw_receipt=parsed,
        process=process,
    )
    return 'verified'


def _work_receipt(d, receipt, scope, base, rev, gate, process, *, reconcile=False, record_blocker=True):
    """Share executor failure reporting, without imposing new fields on legacy callers."""
    simplify = gate == 'modules.simplify_verified'
    agent = 'modules.simplify' if simplify else ('modules.impl_reconcile' if reconcile else 'modules.implement')
    actor = 'simplifier' if simplify else ('evidence reconciler' if reconcile else 'implementer')
    label = 'simplify' if simplify else ('implementation reconciliation' if reconcile else 'implementation')
    parsed, raw_text, parse_error = sb.parse_raw_receipt(receipt)

    raw_blocking_q, flagged_conflicts = (
        sb.extract_well_formed_conflicts(parsed) if (gate != 'modules.verified' and not simplify) else ([], [])
    )

    def stop(reason, category='unknown_state', stage=gate, **kwargs):
        if not record_blocker:
            raise ValueError(f'{label} blocked: {reason}')
        merged_q = list(dict.fromkeys(list(kwargs.get('questions') or []) + sb.receipt_questions(parsed) + raw_blocking_q))
        if merged_q:
            category = 'human_decision_required'
            kwargs = {**kwargs, 'questions': merged_q}
        sb.fail_stage(d, prefix=f'{label} blocked', stage=stage, module=scope, category=category,
                      reason=reason, raw_receipt=parsed, process=process, base=base,
                      flagged_conflicts=(flagged_conflicts if not simplify else None), head=rev,
                      reconcile_attempt=reconcile, **kwargs)

    if parse_error is not None:
        stop(f'{actor} returned no usable structured receipt: {parse_error}', stage=agent, raw_output=raw_text)
    try:
        blocker = sb.validate_blocker_payload(parsed.get('blocker'))
    except ValueError as exc:
        stop(f'invalid blocker payload in {label} receipt: {exc}', stage=agent)

    handoff = None
    status = parsed.get('status')
    if gate != 'modules.verified':
        try:
            skills = sg.validate_receipt(d, parsed, simplify=simplify, blocker_fields=sb.BLOCKER_FIELDS)
            if not simplify:
                handoff = sg.handoff(d, parsed, scope, base, rev, inspect_files=False, resolve=False)
        except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError) as exc:
            if not record_blocker:
                raise ValueError(f'evidence inspection blocked: {exc}') from exc
            _inspection_blocked(d, {'scope': scope, 'base': base}, gate, parsed, process, exc, head=rev)
        except ValueError as exc:
            stop(str(exc))
        if handoff:
            flagged_conflicts = [c for c in handoff['settled_decision_conflicts']
                                 if c['routing'] == 'proceeded-and-flagged']
            conflict_questions = [f"{c['decision']}: {c['evidence']}" for c in handoff['settled_decision_conflicts']
                                  if c['routing'] == 'blocker']
            if conflict_questions:
                explicit_q = list((blocker or {}).get('questions') or [])
                merged_q = list(dict.fromkeys(explicit_q + conflict_questions))
                stop_reason = (f"{blocker['reason']}; blocking settled decision conflicts"
                               if blocker and blocker.get('reason') else 'blocking settled decision conflicts')
                stop(stop_reason, 'human_decision_required',
                     stage=(agent if status != 'complete' else gate), questions=merged_q)

    text = parsed.get('summary' if simplify else 'verification')
    text = text if isinstance(text, str) else ''
    if status == 'complete' and blocker is not None:
        stop(f'contradictory {label} receipt: status=complete with non-null blocker')
    if status != 'complete':
        if blocker is not None:
            stop(stage=agent, **blocker)
        reason = text.strip() or f'{actor} returned status={status!r} without details'
        stop(reason, sb.classify_text_blocker(reason, default='unknown_state'), stage=agent)
    if parsed.get('not_published') is not True:
        stop(f'{actor} reported not_published=false (publication or push guard violated)', 'verification_failed',
             gate_retryable=False)
    if not text.strip():
        stop(f'{actor} reported status=complete without verification evidence', 'missing_input')
    if gate == 'modules.verified':
        try:
            skills = d.used(parsed)
        except ValueError as exc:
            stop(str(exc), 'missing_input')
    return parsed, skills, handoff


def _gate_context(d, resume):
    d.require_branch()
    ctx = d.load('scope')
    sb.require_no_pending_waiver(d)
    if not resume:
        sb.check_blocking_before_stage(d, ctx)
    _require(ctx['scope'] != 'final-plan', 'module verification requires an active module')
    _require(not d.pending_review('code'), 'cannot verify during a pending code review')
    return ctx, ctx['scope'], ctx['base'], d.head()


def _bind_gate_input(d, key, data, receipt, head, *, resume, replay):
    """Only explicit agent redispatch may replace an earlier attempt's saved input."""
    prior = d.load(key) if d.file_for(key).exists() else {}
    _require(isinstance(prior, dict), f'invalid {key} artifact')
    # Redispatch clears old bindings in prepare_stage_resume. A resume marker is never overwrite authority.
    pending = (not sb.PENDING_INPUT.isdisjoint(prior)
               or (key == 'impl-handoff' and d.file_for(key).exists()))
    if resume or replay or pending:
        _require(prior.get('pending_head') == head and prior.get('pending_receipt') == receipt
                 and all(k in prior and prior[k] == v for k, v in data.items()),
                 f'{key} pending receipt does not match the active scope, base, impl_head and HEAD')
    if not replay:
        raw_resume = sb.optional_artifact(d, 'stage-resume')
        if key in ('impl-handoff', 'simplify-screen'):
            # The attempt boundary must outlive stage-resume, retired before the gate marker.
            source = raw_resume or sb.optional_artifact(d, 'stage-blocker') or {}
            start = prior.get('writer_start') if pending else sb.writer_start(source)
            if start:
                data = {**data, 'writer_start': start}
            retained = (sb.scoped_inherited_skills(d, source, data['scope'], data['base'], head,
                                                   simplify=(key == 'simplify-screen'))
                        or prior.get('inherited_skills'))
            if retained:
                data = {**data, 'inherited_skills': retained}
        if key == 'impl-handoff':
            # Bind decisions and bounded prior observations with the pending input before retiring the checkpoint.
            checkpoint = sb.scoped_instructions(d, raw_resume, 'implement', data['scope'], data['base'], head)
            instructions = prior.get('instructions')
            answers_decision = bool(prior.get('instructions_answers_decision'))
            if checkpoint:
                instructions = '\n' + sb.decision_context(checkpoint) + '\nImplementation decision: ' + checkpoint['note']
                if checkpoint.get('supplemental_note'):
                    instructions += '\n' + checkpoint['supplemental_note']
                answers_decision = bool(checkpoint.get('answers_decision'))
            if instructions:
                data = {**data, 'instructions': instructions}
                if answers_decision:
                    data['instructions_answers_decision'] = True
            prior_obs = (sb.scoped_inherited_observations(d, raw_resume, data['scope'], data['base'], head)
                         or prior.get('prior_observations'))
            if prior_obs:
                data = {**data, 'prior_observations': prior_obs}
        elif key == 'impl-reconcile':
            source = raw_resume or sb.optional_artifact(d, 'stage-blocker') or {}
            start = prior.get('writer_start') if pending else (sb.writer_start(source) or data.get('prior_head'))
            if start:
                data = {**data, 'writer_start': start}
            checkpoint = sb.scoped_instructions(d, raw_resume, 'impl_reconcile', data['scope'], data['base'], head)
            rec_instr = sb.project_instructions(checkpoint) if checkpoint else prior.get('reconcile_instructions')
            if rec_instr:
                data = {**data, 'reconcile_instructions': rec_instr}
        d.store(key, {**data, 'pending_head': head, 'pending_receipt': receipt})


def _retire_gate_sources(d, key, stages, resume_targets):
    resume = sb.optional_artifact(d, 'stage-resume')
    if isinstance(resume, dict) and resume.get('target') in resume_targets:
        d.file_for('stage-resume').unlink(missing_ok=True)
    sb.clear_active_blocker(d, resolution=key, expected_stages=stages)


def _publish_gate(d, key, marker, stages, *, resume_targets=()):
    # _bind_gate_input already persisted all stage-resume fields into the durable stage carrier.
    resume = sb.optional_artifact(d, 'stage-resume')
    if isinstance(resume, dict) and (not resume_targets or resume.get('target') in resume_targets):
        d.file_for('stage-resume').unlink(missing_ok=True)
    d.store(key, marker)
    sb.clear_active_blocker(d, resolution=key, expected_stages=stages)


def _merge_handoff_proofs(handoff, *extra_sources, protected_fn):
    proof_tests, unrep = ve.merge_proof_records(
        (handoff['proof_tests'], handoff.get('has_unrepresentable_proof_tests')),
        *extra_sources,
    )
    if unrep:
        # The prompt cannot represent every path; the verification gate still needs exact names.
        exact = set(handoff.get('exact_proof_tests', handoff['proof_tests']))
        for paths, _ in extra_sources:
            exact.update(paths or ())
        proof_tests = sorted(exact)
    empty = set()
    regular = ve.regular_tree_paths(handoff['impl_head'], proof_tests, empty=empty)
    proof_tests = [p for p in proof_tests if p in regular and p not in empty
                   and ve.is_proof_candidate(p, tree=handoff['impl_head'], protected_fn=protected_fn)]
    if unrep:
        return {**handoff, 'proof_tests': [], 'has_unrepresentable_proof_tests': True,
                'exact_proof_tests': proof_tests}
    validated = sg.validate_proof_paths(proof_tests)
    if validated != handoff['proof_tests']:
        return {**handoff, 'proof_tests': validated}
    return handoff


def _apply_evidence_proof_tests(handoff, ev, *, protected_fn=None):
    return _merge_handoff_proofs(handoff, (
        ev.get('exact_proof_tests', ev.get('proof_tests')),
        ev.get('has_unrepresentable_proof_tests') or ev.get('incomplete_proof'),
    ), protected_fn=protected_fn)


def _restore_merged_handoff(d, handoff, parsed, scope, base, rev):
    prior_handoff = sb.optional_artifact(d, 'impl-handoff')
    if (isinstance(prior_handoff, dict)
            and (prior_handoff.get('scope'), prior_handoff.get('base'), prior_handoff.get('impl_head'))
            == (scope, base, rev)
            and prior_handoff.get('pending_head') == rev
            and prior_handoff.get('pending_receipt') == parsed):
        saved_conflicts = prior_handoff.get('settled_decision_conflicts')
        if isinstance(saved_conflicts, list) and saved_conflicts != handoff['settled_decision_conflicts']:
            current_keys = {(c['decision'], c['evidence'], c['routing']) for c in handoff['settled_decision_conflicts']}
            saved_keys = {(c['decision'], c['evidence'], c['routing']) for c in saved_conflicts if isinstance(c, dict)}
            extras = [c for c in saved_conflicts if isinstance(c, dict)
                      and (c.get('decision'), c.get('evidence'), c.get('routing')) not in current_keys]
            if current_keys <= saved_keys and all(c.get('routing') == 'proceeded-and-flagged' for c in extras):
                handoff = {**handoff, 'settled_decision_conflicts': saved_conflicts}
        saved_v = sb.optional_artifact(d, 'verification')
        saved_ev = saved_v.get('evidence') if d.pm.matches_verification(saved_v, scope, base, rev) else None
        if not isinstance(saved_ev, dict) and any(prior_handoff.get(k) != handoff.get(k) for k in (
                'proof_tests', 'has_unrepresentable_proof_tests', 'exact_proof_tests')):
            saved_ev = _validate_module_evidence(d, d.load('scope'), parsed, base, rev)
        if isinstance(saved_ev, dict):
            candidate = _apply_evidence_proof_tests(handoff, saved_ev, protected_fn=d.protected)
            if (prior_handoff.get('proof_tests') == candidate['proof_tests']
                    and bool(prior_handoff.get('has_unrepresentable_proof_tests'))
                    == bool(candidate.get('has_unrepresentable_proof_tests'))
                    and prior_handoff.get('exact_proof_tests') == candidate.get('exact_proof_tests')):
                return candidate
    return handoff


def _reconcile_handoff(d, handoff, prior_handoff, ev):
    # Evidence-only reconciliation cannot edit production code, so it must never
    # introduce or advance simplified_through beyond the implementation checkpoint.
    merged = sg.resolve_coverage({**handoff, 'simplified_through': prior_handoff['simplified_through']})
    merged['settled_decision_conflicts'] = sb.merge_conflicts(
        prior_handoff['settled_decision_conflicts'], merged['settled_decision_conflicts'])
    prior_proof = prior_handoff.get('exact_proof_tests', prior_handoff['proof_tests'])
    prior_proof = [p for p in prior_proof if ve.is_existing_regular_file(p)]
    return _merge_handoff_proofs(
        merged, (prior_proof, prior_handoff.get('has_unrepresentable_proof_tests')),
        (ev.get('exact_proof_tests', ev.get('proof_tests')),
         ev.get('has_unrepresentable_proof_tests') or ev.get('incomplete_proof')),
        protected_fn=d.protected,
    )


def _inspection_blocked(d, ctx, gate, parsed, process, exc, *, head=None):
    sb.fail_stage(d, prefix='evidence inspection blocked', stage=gate, module=ctx['scope'],
                  category='environment_unavailable', reason=str(exc), raw_receipt=parsed,
                  process=process, base=ctx['base'], head=head)


def _validate_module_evidence(d, ctx, parsed, base, rev, recovered=(), deleted=(), prior_proof=(), *, collect_shape_issues=False):
    try:
        paths = d.cumulative()
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ve.EvidenceInspectionError(f'cannot enumerate committed paths: {exc}') from exc
    return ve.validate_complete(
        parsed,
        paths,
        base=base,
        head=rev,
        recovery_paths=recovered, recovery_deletions=deleted, prior_proof=prior_proof,
        refs=ctx.get('refs'),
        excluded_refs=[ref for group in ctx.get('other_modules', []) for ref in group['refs']],
        require_unit_coverage=True,
        protected_fn=d.protected,
        collect_shape_issues=collect_shape_issues,
    )


def _publish_impl_verification(d, *, scope, base, rev, ran, parsed, ev, final_handoff,
                               skills, stages):
    _write_verification(d, scope, base, rev, ran, parsed['verification'], evidence=ev)
    prior = sb.optional_artifact(d, 'impl-handoff')
    carry = ({k: prior[k] for k in ('instructions', 'instructions_answers_decision', 'prior_observations',
                                    'inherited_skills', 'writer_start')
              if k in prior}
             if isinstance(prior, dict) and prior.get('pending_head') == rev and prior.get('pending_receipt') == parsed
             else {})
    d.store('impl-handoff', {**final_handoff, **carry, 'pending_head': rev, 'pending_receipt': parsed})
    d.store('implemented', [scope, skills])
    _publish_gate(d, 'impl-verified', [scope, base, rev], stages, resume_targets=('implement', 'impl_reconcile'))


def run_impl_verified(d, receipt, *, process=None, resume=False):
    """Validate a strict implementation receipt and publish the checkpoint (or route to 1-shot reconciliation)."""
    ctx, scope, base, rev = _gate_context(d, resume)
    gate = 'modules.impl_verified'
    parsed, skills, handoff = _work_receipt(d, receipt, scope, base, rev, gate, process, reconcile=False)

    reconcile_rec = None
    replay_action = None
    with _gate_outage_boundary(d, stage=gate, scope=scope, base=base, head=rev, raw_receipt=parsed, process=process):
        replay = d.file_for('impl-verified').exists()

        # Idempotent replay when already routed to impl-reconcile (finish any interrupted cleanup).
        if not replay and d.file_for('impl-reconcile').exists() and not d.file_for('stage-resume').exists():
            rec = d.load('impl-reconcile')
            if (isinstance(rec, dict) and rec.get('scope') == scope and rec.get('base') == base
                    and rec.get('prior_head') == rev and rec.get('prior_receipt') == parsed
                    and sb.PENDING_INPUT.isdisjoint(rec)):
                _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed,
                                     process=process, run_checks=False)
                replay_action = 'reconcile'

        if replay_action is None:
            try:
                if replay:
                    _require(d.require_impl_checkpoint()['impl_head'] == rev, 'cannot replace a verified implementation')
                else:
                    _require(not d.file_for('verified').exists(), 'cannot restart implementation after verification')
                    _require(
                        not d.file_for('impl-reconcile').exists(),
                        'active impl-reconcile state; run impl-verified --reconcile or resume-stage --from implement',
                    )
                if not replay:
                    inherited = sb.scoped_inherited_conflicts(d, sb.optional_artifact(d, 'stage-resume'), scope, base, rev)
                    if inherited:
                        handoff = {**handoff, 'settled_decision_conflicts': sb.merge_conflicts(inherited, handoff['settled_decision_conflicts'])}
                handoff = _restore_merged_handoff(d, handoff, parsed, scope, base, rev)
                _bind_gate_input(d, 'impl-handoff', handoff, parsed, rev, resume=resume, replay=replay)
                handoff = sg.resolve_coverage(handoff)
                if replay:
                    saved = d.load('impl-handoff')
                    _require(all(saved.get(k) == handoff[k] for k in ('effective_base', 'fallback_note')),
                             'verified handoff coverage changed')
            except ve.EvidenceInspectionError:
                raise
            except (ValueError, KeyError) as exc:
                sb.fail_stage(d, prefix='implementation blocked', stage=gate, module=scope, category='unknown_state',
                              reason=str(exc), raw_receipt=parsed, process=process, base=base, head=rev)

            ran = _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed,
                                       process=process, run_checks=not replay)
            if replay:
                replay_action = 'impl-verified'
            else:
                bound_handoff = d.load('impl-handoff')
                skills = list(dict.fromkeys(bound_handoff.get('inherited_skills', []) + skills))
                try:
                    ev = _validate_module_evidence(d, ctx, parsed, base, rev)
                except ve.EvidenceValidationError as exc:
                    instructions = bound_handoff.get('instructions', '')
                    reconcile_rec = {
                        'scope': scope,
                        'base': base,
                        'prior_head': rev,
                        'ran': ran,
                        'issues': exc.issues,
                        'prior_receipt': parsed,
                        'prior_handoff': handoff,
                        'prior_skills': skills,
                        'instructions': instructions,
                    }
                    if bound_handoff.get('instructions_answers_decision'):
                        reconcile_rec['instructions_answers_decision'] = True
                    if bound_handoff.get('prior_observations'):
                        reconcile_rec['prior_observations'] = bound_handoff['prior_observations']
                else:
                    if bound_handoff.get('prior_observations'):
                        ev['observation_history'] = bound_handoff['prior_observations']
                    final_handoff = _apply_evidence_proof_tests(handoff, ev, protected_fn=d.protected)

    if replay_action == 'reconcile':
        d.file_for('impl-handoff').unlink(missing_ok=True)
        sb.clear_active_blocker(d, resolution='impl_reconcile', expected_stages=('modules.implement', gate))
        return 'reconcile'
    if replay_action == 'impl-verified':
        _retire_gate_sources(d, 'impl-verified', ('modules.implement', gate), ('implement',))
        return 'impl-verified'

    if reconcile_rec is not None:
        # All stage-resume facts are already durable in bound_handoff; retire it before publishing impl-reconcile
        # so an interrupted handoff never looks like an explicit return to implement.
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.store('impl-reconcile', reconcile_rec)
        sb.clear_active_blocker(d, resolution='impl_reconcile', expected_stages=('modules.implement', gate))
        d.file_for('impl-handoff').unlink(missing_ok=True)
        return 'reconcile'

    _publish_impl_verification(
        d, scope=scope, base=base, rev=rev, ran=ran, parsed=parsed, ev=ev,
        final_handoff=final_handoff,
        skills=skills, stages=('modules.implement', gate),
    )
    return 'impl-verified'


def run_impl_reconcile_verified(d, receipt, *, process=None, resume=False, recheck_stored=False):
    """Validate a 1-shot evidence reconciliation receipt, preserve prior_head ancestry, and publish the checkpoint."""
    ctx, scope, base, rev = _gate_context(d, resume)
    gate = 'modules.impl_reconcile_verified'
    prefix = 'implementation reconciliation blocked'
    active = sb.optional_artifact(d, 'impl-reconcile')
    _require(not isinstance(active, dict) or not active.get('attempt_blocker'),
             'reconciliation blocked; run resume-stage --from impl_reconcile')
    parsed, skills, handoff = _work_receipt(d, receipt, scope, base, rev, gate, process,
                                            reconcile=True, record_blocker=not recheck_stored)

    def unknown_fail(exc):
        if recheck_stored:
            raise ValueError(f'{prefix}: {exc}') from exc
        sb.fail_stage(d, prefix=prefix, stage=gate, module=scope, category='unknown_state',
                      reason=str(exc), raw_receipt=parsed, process=process, base=base, head=rev)

    replay_done = False
    reconcile_ev_exc = None
    with _gate_outage_boundary(d, stage=gate, scope=scope, base=base, head=rev, raw_receipt=parsed,
                               process=process, recheck_stored=recheck_stored):
        replay = d.file_for('impl-verified').exists()
        if replay:
            try:
                _require(d.require_impl_checkpoint()['impl_head'] == rev, 'cannot replace a verified implementation')
                prior_handoff = sb.optional_artifact(d, 'impl-handoff')
                _require(
                    isinstance(prior_handoff, dict)
                    and prior_handoff.get('scope') == scope
                    and prior_handoff.get('base') == base
                    and prior_handoff.get('impl_head') == rev
                    and prior_handoff.get('pending_head') == rev
                    and prior_handoff.get('pending_receipt') == parsed,
                    'impl-handoff pending receipt does not match the active scope, base, impl_head and HEAD',
                )
            except ve.EvidenceInspectionError:
                raise
            except (ValueError, KeyError) as exc:
                unknown_fail(exc)
            _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed,
                                 process=process, run_checks=False)
            replay_done = True
        else:
            try:
                _require(not d.file_for('verified').exists(), 'cannot restart implementation after verification')
                _require(d.file_for('impl-reconcile').exists(), 'missing impl-reconcile state for reconciliation gate')
                original_rec = d.load('impl-reconcile')
                rec = sb.validate_reconcile_identity(
                    d, original_rec, scope=scope, base=base, rev_re=d._REV_RE,
                )
                rec_base = {k: v for k, v in rec.items() if k not in sb.PENDING_INPUT}
                if recheck_stored:
                    # Keep recheck_stored strictly read-only on impl-reconcile.json and stage-blocker.json
                    # until all validations and checks succeed, so crashes/outages never wedge resume.
                    bound_rec = dict(rec)
                else:
                    _bind_gate_input(d, 'impl-reconcile', rec_base, parsed, rev, resume=resume, replay=False)
                    bound_rec = d.load('impl-reconcile')
                    rec_base = {k: v for k, v in bound_rec.items() if k not in sb.PENDING_INPUT}
                sb.require_reconcile_ancestry(base, rec['prior_head'], rev)
                sb.require_prior_coverage(rec)
                handoff = sg.resolve_coverage(handoff)
            except ve.EvidenceInspectionError:
                raise
            except (ValueError, KeyError) as exc:
                unknown_fail(exc)

            head_changed = rev != rec['prior_head']
            recovered = surviving = deleted = ()
            if head_changed:
                non_test = sb.disallowed_reconcile_paths(d, rec, rev)
                recovered, surviving, deleted = ve.recovery_changes(rec['prior_head'], rev)
                if non_test:
                    if recheck_stored:
                        raise ValueError(f'{prefix}: {ve.rejection_reason(non_test)}')
                    if parsed.get('verification_evidence'):
                        rec_base['latest_attempt'] = parsed
                    d.store('impl-reconcile', rec_base)
                    sb.fail_stage(
                        d, prefix=prefix, stage=gate, module=scope, category='verification_failed',
                        reason=ve.rejection_reason(non_test), raw_receipt=parsed, process=process, base=base, head=rev,
                        unblock_condition=(
                            'Inspect prior_head..HEAD; evidence reconciliation may only append minimal missing tests. '
                            'If production code must change, run resume-stage --from implement to rework and re-verify the module.'
                        ),
                    )
            # Bind validated attempt skills/conflicts only after ancestry and test-only checks pass,
            # anchored to the appended commit so idle or reverted attempts are never credited,
            # and persist BEFORE _check_module_commit / _validate_module_evidence so failures keep them.
            raw_resume = sb.optional_artifact(d, 'stage-resume')
            start = bound_rec.get('writer_start') or (raw_resume or {}).get('head') or rec['prior_head']
            committed_skills = sb._committed_writer_skills(d, skills, start, rev)
            resumed_flagged = sb.scoped_inherited_conflicts(d, raw_resume, scope, base, rev)
            new_flagged = [c for c in handoff['settled_decision_conflicts']
                           if isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged']
            mutated_rec = False
            if committed_skills:
                rec_base['attempt_skill_commits'] = sb.merge_commit_skills(
                    rec_base.get('attempt_skill_commits'), rev, committed_skills,
                )
                mutated_rec = True
            if resumed_flagged:
                r_head = (raw_resume or {}).get('head')
                if isinstance(r_head, str) and d._REV_RE.fullmatch(r_head) and r_head != rec['prior_head']:
                    rec_base['attempt_conflict_commits'] = sb.merge_commit_conflicts(
                        rec_base.get('attempt_conflict_commits'), r_head, resumed_flagged,
                    )
                else:
                    rec_base['attempt_conflicts'] = sb.merge_conflicts(
                        rec_base.get('attempt_conflicts', []), resumed_flagged,
                    )
                mutated_rec = True
            if new_flagged:
                if head_changed:
                    rec_base['attempt_conflict_commits'] = sb.merge_commit_conflicts(
                        rec_base.get('attempt_conflict_commits'), rev, new_flagged,
                    )
                else:
                    rec_base['attempt_conflicts'] = sb.merge_conflicts(
                        rec_base.get('attempt_conflicts', []), new_flagged,
                    )
                mutated_rec = True
            if mutated_rec and not recheck_stored:
                d.store('impl-reconcile', {**bound_rec, **rec_base})
            ran = _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed, process=process,
                                       recovery_paths=recovered, saved_checks=None if head_changed else rec.get('ran'),
                                       record_blocker=not recheck_stored)

            try:
                prior = rec['prior_handoff']
                ev = _validate_module_evidence(d, ctx, parsed, base, rev, surviving, deleted,
                                               prior.get('exact_proof_tests', prior['proof_tests']))
            except ve.EvidenceValidationError as exc:
                reconcile_ev_exc = exc
            else:
                try:
                    conflicts = sb.merge_conflicts(sb.reconcile_surviving_conflicts(d, rec_base, rev), handoff['settled_decision_conflicts'])
                    handoff['settled_decision_conflicts'] = conflicts
                    final_handoff = _reconcile_handoff(d, handoff, rec['prior_handoff'], ev)
                except ve.EvidenceInspectionError:
                    raise
                except ValueError as exc:
                    unknown_fail(exc)

                history = [slot for slot in sb.collect_reconcile_observations(rec_base) if slot != ev['entries']]
                if history:
                    ev['observation_history'] = history
                final_skills = list(dict.fromkeys(rec['prior_skills'] + sb.reconcile_surviving_skills(d, rec_base, rev) + skills))

    if replay_done:
        _retire_gate_sources(d, 'impl-verified', ('modules.implement', 'modules.impl_verified', 'modules.impl_reconcile', gate),
                             ('implement', 'impl_reconcile'))
        d.file_for('impl-reconcile').unlink(missing_ok=True)
        return 'impl-verified'

    if reconcile_ev_exc is not None:
        if recheck_stored:
            raise ValueError(f'stored reconciliation receipt still fails verification_evidence: {reconcile_ev_exc}') from reconcile_ev_exc
        # Keep the bound input until the blocker itself prevents automatic redispatch.
        blocker = sb.record_stage_blocker(
            d,
            stage='modules.impl_reconcile',
            module=scope,
            category='missing_input',
            reason=f'verification_evidence still incomplete after reconciliation: {reconcile_ev_exc}',
            unblock_condition=(
                'Inspect base..HEAD and the missing verification_evidence details, run relevant checks '
                '(adding minimal missing tests as an appended commit only if a test gap exists), '
                'then run resume-stage --from impl_reconcile and resume.'
            ),
            raw_receipt=parsed,
            process=process,
            base=base,
            head=rev,
            evidence_only_recovery=True,
        )
        if parsed.get('verification_evidence'):
            rec_base['latest_attempt'] = parsed
            rec_base['latest_attempt_head'] = rev
        d.store('impl-reconcile', {**rec_base, 'issues': reconcile_ev_exc.issues})
        raise ValueError(sb.format_blocker_error(
            blocker, d.file_for('stage-blocker'), prefix='implementation evidence reconciliation blocked',
        )) from reconcile_ev_exc
    _publish_impl_verification(
        d, scope=scope, base=base, rev=rev, ran=ran, parsed=parsed, ev=ev,
        final_handoff=final_handoff, skills=final_skills,
        stages=('modules.implement', 'modules.impl_verified', 'modules.impl_reconcile', gate),
    )
    d.file_for('impl-reconcile').unlink(missing_ok=True)
    return 'impl-verified'


def run_simplify_verified(d, receipt, *, process=None, resume=False):
    """Promote a matching no-op or a reverified descendant, never just a commit."""
    _, scope, base, rev = _gate_context(d, resume)
    gate = 'modules.simplify_verified'
    parsed, skills, _ = _work_receipt(d, receipt, scope, base, rev, gate, process)

    replay_done = False
    with _gate_outage_boundary(d, stage=gate, scope=scope, base=base, head=rev, raw_receipt=parsed, process=process):
        replay = d.file_for('verified').exists()
        try:
            implementation = d.require_impl_checkpoint()
            impl_head = implementation['impl_head']
            binding = dict(scope=scope, base=base, impl_head=impl_head)
            screen = sb.optional_artifact(d, 'simplify-screen')
            _require(isinstance(screen, dict) and screen.get('action') == 'run'
                     and all(screen.get(k) == v for k, v in binding.items()),
                     'missing or stale simplify-screen run decision')
            changed = rev != impl_head
            _require(parsed['changed'] == changed, 'simplify changed must agree with HEAD != impl_head')
            outcome = dict(**binding, head=rev, status='applied' if changed else 'no_op',
                           reason=parsed['summary'], mode_used=parsed['mode_used'])
            if replay:
                _require(d.load('verified') == [scope, base, rev] and sb.optional_artifact(d, 'simplify') == outcome,
                         'cannot replace an existing verification or simplify outcome')
            if replay or not changed:
                _require(d.pm.saved_verification(d.load('verification'), scope, base, rev),
                         'missing matching verification evidence')
            _bind_gate_input(d, 'simplify-screen', screen, parsed, rev, resume=resume, replay=replay)
        except ve.EvidenceInspectionError:
            raise
        except (ValueError, KeyError) as exc:
            sb.fail_stage(d, prefix='simplify blocked', stage=gate, module=scope, category='unknown_state',
                          reason=str(exc), raw_receipt=parsed, process=process, base=base, head=rev)
        ran = _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed,
                                   process=process, run_checks=changed and not replay)
        if replay:
            replay_done = True
        else:
            if changed:
                prior_ev = (sb.optional_artifact(d, 'verification') or {}).get('evidence')
                proof = set(implementation.get('exact_proof_tests', implementation.get('proof_tests', [])))
                for entry in (prior_ev or {}).get('entries', []):
                    proof.update(ve.evidence_path(p) for p in entry['tests_added_or_changed'])
                    proof.update(ve.evidence_path(p) for p in entry['tests_reused_unchanged'])
                surviving = ve.regular_tree_paths(impl_head, proof)
                lost = surviving and surviving.intersection(d.git_paths(*d.TREE_PATHS, impl_head, rev))
                def _fail_simplify_drop_screen(reason):
                    blocker = sb.record_stage_blocker(
                        d, stage=gate, module=scope, category='verification_failed',
                        reason=reason, raw_receipt=parsed, process=process, base=base, head=rev,
                        gate_retryable=False, ignore_pending_handoff=True,
                    )
                    try:
                        d.file_for('simplify-screen').unlink(missing_ok=True)
                    except OSError as exc:
                        raise sb.BlockerPersistenceError(f"{exc}; diagnostics={d.file_for('stage-blocker')}") from exc
                    raise ValueError(sb.format_blocker_error(blocker, d.file_for('stage-blocker'), prefix='simplify blocked'))

                if lost:
                    _fail_simplify_drop_screen('restore changed proof tests: ' + ', '.join(sorted(lost)))
                if isinstance(prior_ev, dict) and not prior_ev.get('has_code_diff'):
                    if ve.diff_has_code(d.cumulative(), base=base, head=rev):
                        _fail_simplify_drop_screen(
                            'simplify cannot introduce code changes on a non-code implementation without '
                            'verification_evidence; preserve HEAD and run resume-stage --from simplify '
                            'before reverting the code edits',
                        )
                _write_verification(d, scope, base, rev, ran, parsed['summary'], evidence=prior_ev)
            retained = d.load('simplify-screen').get('inherited_skills', [])
            merged = list(dict.fromkeys(d.load('implemented')[1] + retained + skills))
    if replay_done:
        _retire_gate_sources(d, 'verified', ('modules.simplify', gate), ('simplify',))
        return 'verified'
    d.store('implemented', [scope, merged])
    d.store('simplify', outcome)
    _publish_gate(d, 'verified', [scope, base, rev], ('modules.simplify', gate), resume_targets=('simplify',))
    return 'verified'


def _fix_snapshot(d, original):
    """Freeze every original edit and the live index. Only additional unstaged regular test paths may vary on retry."""
    files = {}
    for path in sorted(d.dirty()):
        if (original is not None and path not in original['files']
                and ve.is_reconciliation_test(path) and ve.is_existing_regular_file(path)
                and ve.regular_in_tree('HEAD', path, allow_absent=True)):
            continue
        files[path] = hash_path_entry(Path(path))
    return {'files': files, 'index': index_entries_digest()}


def fix_recovery_paths(saved, changes):
    snapshot = saved.get('non_test_snapshot')
    return changes - snapshot['files'].keys() if snapshot else ()


def check_fix_snapshot(d, *, capture=None, resume=False):
    """Keep the original scene on the findings receipt, independent of transient resume state."""
    saved = sb.optional_artifact(d, 'fix-receipt')
    if saved and 'capture_digest' in saved:
        _require(resume and saved['capture_digest'] == sb.worktree_digest(d),
                 'restore the unchanged original fix and run resume-stage --from fix to retry snapshot capture')
        saved.pop('capture_digest')
        capture = (sb.optional_artifact(d, 'stage-blocker') or {}).get('raw_receipt') or {}
    elif not saved or 'non_test_snapshot' not in saved:
        _require(not sb.fix_lock_required(d), 'missing fix-receipt snapshot; restore the original checkpoint before resuming')
        if not saved or capture is None:
            return False
    ctx = d.load('scope')
    _require((saved['scope'], saved['base'], saved['sha']) == (ctx['scope'], ctx['base'], d.head()),
             'stale fix receipt for evidence-only recovery')
    original = saved.get('non_test_snapshot')
    if original is None:
        check_split_index(d)
    current = _fix_snapshot(d, original)
    if 'non_test_snapshot' in saved:
        before, after = original['files'], current['files']
        changed = [p for p in before if before[p] != after.get(p)]
        _require(not changed, 'evidence-only recovery changed non-test files or original test edits; '
                 'restore frozen paths: ' + ', '.join(changed))
        extra = {p: ve.recovery_path_issue(p) or 'not a regular test file on both sides'
                 for p in after.keys() - before.keys()}
        _require(not extra, 'evidence-only recovery changed non-test files: ' + ve.rejection_reason(extra))
        _require(current['index'] == original['index']
                 or (saved.get('publication_staging') and current['index'] == saved.get('publication_index')),
                 'evidence-only recovery changed the index; restore the exact original staging '
                 'for frozen fix paths without discarding working-tree edits')
    if capture is not None:
        saved.setdefault('non_test_snapshot', current)
        sb.save_fix_observations(d, saved, capture.get('verification_evidence'))
    return True


def _capture_digest(d, saved, observed=None):
    if not isinstance(saved, dict) or sb.fix_lock_state(d, saved)['locked']:
        return {}
    try:
        digest = sb.worktree_digest(d, observed)
    except (OSError, subprocess.CalledProcessError):
        return dict(unblock_condition='Preserve this checkout and restore the original checkpoint from backup before resuming.')
    return dict(fix_capture={'capture_digest': digest},
                unblock_condition='Keep the original fix and index unchanged; restore Git access and run resume-stage --from fix.')


def _capture_completed_fix(d, saved):
    # Preserve any existing lock (non_test_snapshot, capture_digest, or missing_snapshot)
    # rather than minting a conflicting snapshot on outage re-entry.
    capture = {}
    try:
        if sb.fix_lock_state(d, saved)['locked']:
            return dict(evidence_only_recovery=True, fix_capture=capture)
        try:
            check_split_index(d)
        except ValueError as exc:
            return dict(evidence_only_recovery=False, category='unknown_state', reason=str(exc))
        capture['non_test_snapshot'] = _fix_snapshot(d, None)
        return dict(evidence_only_recovery=True, fix_capture=capture)
    except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError) as exc:
        return dict(evidence_only_recovery=True, category='environment_unavailable',
                    reason=f'cannot capture original fix snapshot: {exc}', **_capture_digest(d, saved))


def fix_candidate(changes):
    """Build a candidate tree in a temporary index without mutating live .git/index."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, 'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
        subprocess.run(['git', 'read-tree', 'HEAD'], env=env, check=True)
        subprocess.run(['git', '--literal-pathspecs', 'add', '-A', '--', *sorted(changes)], env=env, check=True)
        return subprocess.check_output(['git', 'write-tree'], env=env, text=True).strip()


def verify_candidate(d, changes, candidate, verify_stage, scope, base, before_digest, *, published=None):
    try:
        paths = d.cumulative() | changes | _deferred_recheck_paths(d, scope)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        category = 'verification_failed' if isinstance(exc, ValueError) else 'environment_unavailable'
        rec = sb.record_stage_blocker(d, stage=verify_stage, module=scope, base=base,
                                      category=category,
                                      reason=f'cannot collect Git verification paths: {exc}')
        if published is not None:
            published.append(rec)
        raise
    try:
        return d.verify(paths, candidate)
    except (OSError, subprocess.CalledProcessError) as exc:
        if verify_stage.endswith('.fix_code'):
            saved_fix = sb.optional_artifact(d, 'fix-receipt')
            saved_fe = sb.optional_artifact(d, 'fix-evidence')
            entries = (saved_fe or {}).get('evidence', {}).get('entries') if isinstance(saved_fe, dict) else None
            if isinstance(saved_fix, dict) and isinstance(entries, list) and entries:
                sb.save_fix_observations(d, saved_fix, entries)
        rec = record_verify_exception(d, exc, stage=verify_stage, fix_digest=before_digest, module=scope, base=base,
                                      sealed_fix=bool(before_digest and d.rf.active(d)))
        if published is not None:
            published.append(rec)
        raise


def validate_fix_for_commit(d, scope, base, reviewed, before_digest, candidate_tree=None):
    saved_fe = d.load('fix-evidence')
    _require(isinstance(saved_fe, dict) and (saved_fe.get('scope'), saved_fe.get('base'), saved_fe.get('sha'))
             == (scope, base, reviewed) and isinstance(saved_fe.get('evidence'), dict),
             'stale or mismatched fix-evidence artifact; re-run fix verification before committing')
    _require(saved_fe.get('worktree_digest') == before_digest,
             'working tree changed since check-fix; re-run fix verification before committing')
    if candidate_tree is not None:
        _require(saved_fe.get('candidate_tree') == candidate_tree,
                 'candidate tree changed since check-fix; re-run fix verification before committing')
    return saved_fe, saved_fe['evidence']


def finalize_fix_verification(d, reviewed, changes, saved_fe, fix_ev, before_digest, ran, evidence, prior_ev):
    _require(d.head() == reviewed and sb.worktree_digest(d) == before_digest,
             'verification changed the candidate; inspect the checkout before committing')
    if saved_fe.get('observation_history'):
        fix_ev['observation_history'] = saved_fe['observation_history']
    cumulative_ev = ve.merge_evidence(ve.retire_proof(prior_ev, changes, reviewed), fix_ev)
    return d.pm.verification_record(ran, evidence, evidence=cumulative_ev)


def prepare_fix_candidate(d, changes, scope, base, *, fail_fix=None):
    def reject(reason, category='unknown_state', *, capture=False):
        if fail_fix is not None:
            fail_fix(reason, category, capture=capture)
        stage = 'final_review.fix_code' if scope == 'final-plan' else 'modules.fix_code'
        sb.fail_stage(d, prefix='fix blocked', stage=stage, module=scope, base=base,
                      category=category, reason=reason)

    working_mismatch = False
    split_error = None
    outage_error = None
    candidate = actual = None
    try:
        working_mismatch = d.working_changes() != changes
        if not working_mismatch:
            try:
                check_split_index(d)
            except ValueError as exc:
                split_error = str(exc)
        if not working_mismatch and split_error is None:
            candidate = fix_candidate(changes)
            actual = d.git_paths(*d.TREE_PATHS, 'HEAD', candidate)
    except sb.BlockerPersistenceError:
        raise
    except (OSError, subprocess.CalledProcessError) as exc:
        outage_error = exc
    if working_mismatch:
        reject('working-tree changes disagree with staged paths; inspect the index before resuming')
    if split_error is not None:
        reject(split_error)
    if outage_error is not None:
        reject(f'cannot prepare verification index: {outage_error}', 'environment_unavailable', capture=True)
    if changes != actual:
        reject('working paths disagree with candidate diff; reconcile staged and unstaged changes: '
               + ', '.join(sorted(changes ^ actual)))
    return candidate


def fix_digest(result, reported):
    # Workflow stdout transport may strip surrounding whitespace from the reported summary.
    summary = reported.strip() if isinstance(reported, str) else reported
    return hashlib.sha256(json.dumps([result, summary], sort_keys=True).encode()).hexdigest()


def run_check_fix(d, reviewed, raw_fix, *, process=None, executor_failure=None, publish=True):
    """Validate fix_code output, recording rich blocker diagnostics on failure or unstructured output."""
    d.require_branch()
    scope_ctx = d.load('scope')
    scope, base = scope_ctx['scope'], scope_ctx['base']
    stage_name = 'final_review.fix_code' if scope == 'final-plan' else 'modules.fix_code'
    parsed, raw_text, parse_error = sb.parse_raw_receipt(raw_fix)
    if d.head() != reviewed:
        sb.fail_stage(
            d, prefix='stale fix receipt; HEAD changed during fix', stage=stage_name,
            raw_receipt=parsed, raw_output=raw_text if parse_error else None,
            module=scope, category='unknown_state', process=process, base=base, head=reviewed,
            reason=f'stale fix receipt: expected HEAD {reviewed}, observed {d.head()}',
        )

    def _safe_fix_receipt():
        try:
            cand = sb.optional_artifact(d, 'fix-receipt')
        except (OSError, ValueError):
            return None
        if (isinstance(cand, dict)
                and (cand.get('scope'), cand.get('base'), cand.get('sha')) == (scope, base, reviewed)):
            return cand
        return None

    # A retry can arrive before resume-stage finishes a blocker-first transfer.
    # Avoid invoking d._matching_fix_receipt() (which may call d.dirty()) before the dirty()-outage fallback.
    active = sb.optional_artifact(d, 'stage-blocker') or {}
    needs_replay_fix = (active.get('stage') == stage_name and active.get('module') == scope
                        and d.file_for('fix-receipt').exists())
    if needs_replay_fix:
        safe_fix = _safe_fix_receipt()
        if safe_fix is not None:
            sb.replay_blocked_fix(d, safe_fix, active, prior_fe=sb.optional_artifact(d, 'fix-evidence'))
    saved = None
    prior_fe = None
    if d.file_for('fix-evidence').exists():
        prior_fe = d.load('fix-evidence')
        saved = _safe_fix_receipt()

    def record_failure(*, capture=False, **failure):
        if capture:
            failure.update(_capture_completed_fix(d, saved))
        if executor_failure is not None:
            if 'reason' in failure:
                failure['reason'] = f"{executor_failure['reason']}; {failure['reason']}"
                if sb.needs_decision(executor_failure):
                    failure['category'] = 'human_decision_required'
                    failure['questions'] = executor_failure['questions'] or [executor_failure['reason']]
            failure = {**executor_failure, **failure}
        rec = sb.record_stage_blocker(d, stage=stage_name, module=scope, raw_receipt=parsed,
                                      process=process, base=base, head=reviewed, **failure)
        try:
            d.file_for('fix-evidence').unlink(missing_ok=True)
        except OSError as exc:
            raise sb.BlockerPersistenceError(f"{exc}; diagnostics={d.file_for('stage-blocker')}") from exc
        return rec

    def fail_fix(reason, category, **kwargs):
        rec = record_failure(reason=reason, category=category, **kwargs)
        raise ValueError(sb.format_blocker_error(rec, d.file_for('stage-blocker'), prefix='fix blocked'))

    for attempt in range(2):
        try:
            changes = d.dirty()
            break
        except (OSError, subprocess.CalledProcessError) as exc:
            if attempt:
                lock_on_err = bool(parsed and parsed.get('complete') is True)
                fallback = {}
                if lock_on_err:
                    try:
                        obs = sb.observe_git_state(d, base=base)
                    except (OSError, subprocess.SubprocessError):
                        obs = None
                    if obs is not None:
                        if obs.get('protected_paths'):
                            fail_fix('restore protected paths before resuming the fix', 'verification_failed')
                        if not obs.get('dirty'):
                            lock_on_err = False
                        else:
                            fix_art = saved if isinstance(saved, dict) else _safe_fix_receipt()
                            fallback = _capture_digest(d, fix_art, obs)
                fail_fix(f'cannot inspect fix paths: {exc}', 'environment_unavailable',
                         evidence_only_recovery=lock_on_err, **fallback)
    lock_forbidden = False
    publish_fix_evidence = None
    publish_evidence_text = None

    def _on_fix_outage(exc):
        nonlocal saved
        lock_on_err = (not lock_forbidden) and bool(parsed and parsed.get('complete') is True and changes)
        if lock_on_err and not isinstance(saved, dict):
            saved = _safe_fix_receipt()
        if lock_on_err and isinstance(saved, dict):
            fail_fix(f'cannot validate fix receipt: {exc}', 'environment_unavailable', capture=True)
        fail_fix(f'cannot validate fix receipt: {exc}', 'environment_unavailable',
                 evidence_only_recovery=lock_on_err)

    with _gate_outage_boundary(d, stage=stage_name, scope=scope, base=base, head=reviewed,
                               raw_receipt=parsed, process=process, on_outage=_on_fix_outage):
        if sb.protected_paths_for(d, changes):
            lock_forbidden = True
            fail_fix('restore protected paths before resuming the fix', 'verification_failed')

        if needs_replay_fix or prior_fe is not None:
            saved = d._matching_fix_receipt(inspect_snapshot=False)
            if prior_fe is not None:
                _require(not prior_fe.get('evidence_only_recovery') or 'non_test_snapshot' in saved,
                         'missing fix-receipt snapshot; restore the original checkpoint')

        if parse_error is not None:
            fail_fix(f'fixer returned no usable structured receipt: {parse_error}', 'unknown_state',
                     raw_output=raw_text or '')

        try:
            locked = check_fix_snapshot(d)
        except ve.EvidenceInspectionError:
            raise
        except ValueError as exc:
            fail_fix(str(exc), 'unknown_state',
                     unblock_condition=f'{exc}; run resume-stage --from fix after correction')

        def _prepare_candidate():
            nonlocal lock_forbidden
            def _reject_candidate(reason, category='unknown_state', *, capture=False, **kwargs):
                nonlocal lock_forbidden
                if not capture:
                    lock_forbidden = True
                fail_fix(reason, category, capture=capture and not lock_forbidden, **kwargs)
            try:
                return prepare_fix_candidate(d, changes, scope, base, fail_fix=_reject_candidate if completed else None)
            except BaseException as exc:
                try:
                    d.file_for('fix-evidence').unlink(missing_ok=True)
                except OSError as unlink_exc:
                    if isinstance(exc, (ValueError, sb.BlockerPersistenceError)):
                        raise sb.BlockerPersistenceError(
                            f"{unlink_exc}; diagnostics={d.file_for('stage-blocker')}"
                        ) from unlink_exc
                    raise
                raise

        completed = parsed.get('complete') is True
        if completed and not publish:
            d.rf.check_delivery(d, parsed.get('evidence'))
        candidate_tree = None
        if completed and changes:
            if saved is None:
                saved = d._matching_fix_receipt(inspect_snapshot=False)
            # Reject no-op paths before freezing a snapshot the operator could not repair.
            candidate_tree = _prepare_candidate()

        # A failed executor can supply observations, never commit-ready evidence.
        if executor_failure is not None:
            return record_failure(capture=completed and changes)

        def stop(reason, category='unknown_state', **kwargs):
            # All rejected completed candidates share one lock boundary regardless of which field was invalid.
            fail_fix(reason, category, capture=completed and changes, **kwargs)

        try:
            blocker_info = sb.validate_blocker_payload(parsed.get('blocker'))
        except ValueError as exc:
            stop(f'invalid blocker payload in fix receipt: {exc}')
        if completed and blocker_info is not None:
            stop('contradictory fix receipt: complete=true with non-null blocker')
        if completed and not changes:
            stop('fixer reported complete without edits; resume-stage --from fix to apply findings', 'missing_input')

        fix_fields = {'complete', 'behavior_change', 'evidence', 'verification_evidence', 'blocker'}
        if (set(parsed) != fix_fields or type(parsed.get('complete')) is not bool
                or type(parsed.get('behavior_change')) is not bool
                or not isinstance(parsed.get('verification_evidence'), list)):
            stop(f'fix receipt requires exactly {", ".join(sorted(fix_fields))} with boolean complete/behavior_change and list verification_evidence')

        evidence = parsed.get('evidence') if isinstance(parsed.get('evidence'), str) else ''
        if completed and evidence.strip():
            if sb.needs_decision(active):
                if prior_fe is not None:
                    sb.archive_fix_evidence_observations(d, prior_fe=prior_fe)
                    d.file_for('fix-evidence').unlink(missing_ok=True)
                raise ValueError(sb.format_blocker_error(
                    active, d.file_for('stage-blocker'), prefix='resume blocked pending human decision'))
            recovered = fix_recovery_paths(saved, changes)
            try:
                structured = ve.validate_complete(
                    parsed, changes, tree=candidate_tree, diff_base=reviewed,
                    protected_fn=d.protected, recovery_paths=recovered)
            except ve.EvidenceInspectionError:
                raise
            except ValueError as exc:
                category, reason = 'unknown_state', f'invalid verification_evidence in fix receipt: {exc}'
                guidance = None
                if isinstance(exc, ve.EvidenceValidationError):
                    category, reason = 'missing_input', f'fix verification_evidence incomplete: {exc}'
                    guidance = ('Preserve the uncommitted fix edits without rewriting them; inspect the diff, run relevant checks '
                                '(adding minimal regression tests only if a test gap exists), then run resume-stage --from fix '
                                'and supply complete behavior_change and verification_evidence.')
                stop(reason, category, unblock_condition=guidance)
            digest = sb.worktree_digest(d)
            checkpoint = (sb.scoped_instructions(d, sb.optional_artifact(d, 'stage-resume'), 'fix_code', scope, base, reviewed)
                          or sb.fix_instructions(d, scope, base, {'head': reviewed}))
            instructions = sb.project_instructions(checkpoint)
            if (isinstance(prior_fe, dict)
                    and (prior_fe.get('scope'), prior_fe.get('base'), prior_fe.get('sha'),
                         prior_fe.get('worktree_digest'), prior_fe.get('candidate_tree'),
                         prior_fe.get('evidence_only_recovery'))
                    == (scope, base, reviewed, digest, candidate_tree, locked)
                    and prior_fe.get('evidence') == structured):
                publish_fix_evidence = ({**prior_fe, 'instructions': instructions}
                                        if prior_fe.get('instructions', {}) != instructions else None)
                publish_evidence_text = evidence
            else:
                saved = sb.archive_fix_evidence_observations(d, prior_fe=prior_fe) or saved
                history = [saved[key] for key in ('prior_verification_evidence', 'latest_verification_evidence')
                           if saved.get(key) and saved.get(key) != structured['entries']]
                if locked:
                    sb.save_fix_observations(d, saved, structured['entries'])
                history.extend(saved.get('rework_history', []))
                publish_fix_evidence = dict(
                    instructions=instructions, observation_history=history, scope=scope, base=base,
                    sha=reviewed, worktree_digest=digest, candidate_tree=candidate_tree,
                    evidence_only_recovery=locked, evidence=structured,
                )
                publish_evidence_text = evidence
        elif completed:
            stop('fixer reported complete=true without fix/verification evidence', 'missing_input')
        elif blocker_info is not None:
            # A question is a decision stop, not a request for an automatic rework probe.
            if locked and blocker_info['category'] == 'verification_failed' and not sb.receipt_questions(parsed):
                # Only a failure of configured driver checks can support rework. No commit-ready evidence here.
                _require(changes, 'inconsistent locked candidate')
                if prior_fe is not None:
                    sb.archive_fix_evidence_observations(d, prior_fe=prior_fe)
                    prior_fe = None
                if parsed['verification_evidence']:
                    sb.save_fix_observations(d, d._matching_fix_receipt(), parsed['verification_evidence'])
                digest = sb.worktree_digest(d)
                prior_notes = (sb.scoped_instructions(d, sb.optional_artifact(d, 'stage-resume'), 'fix_code', scope, base, reviewed)
                               or sb.fix_instructions(d, scope, base, {'head': reviewed}))
                candidate = _prepare_candidate()
                d.store('fix-evidence', dict(
                    instructions=sb.project_instructions(prior_notes),
                    scope=scope, base=base, sha=reviewed, worktree_digest=digest,
                    candidate_tree=candidate, evidence_only_recovery=True,
                ))
                published = []
                try:
                    verify_candidate(d, changes, candidate, stage_name, scope, base, digest, published=published)
                except sb.BlockerPersistenceError:
                    raise
                except (OSError, subprocess.CalledProcessError) as exc:
                    if not published:
                        raise
                    raise ValueError(sb.format_blocker_error(published[-1], d.file_for('stage-blocker'), prefix='fix blocked')) from exc
            stop(**blocker_info)
        else:
            reason = evidence.strip() or 'fixer returned complete=False without details'
            category = sb.classify_text_blocker(reason, default='unknown_state')
            stop(reason, category, questions=[reason] if category == 'human_decision_required' else [])

    if publish_fix_evidence is not None:
        d.store('fix-evidence', publish_fix_evidence)
    accepted = publish_fix_evidence if publish_fix_evidence is not None else prior_fe
    d.store('fix-receipt', {**d.load('fix-receipt'), 'accepted_fix': fix_digest(accepted, publish_evidence_text)})
    if publish:
        d.file_for('stage-resume').unlink(missing_ok=True)
        sb.clear_active_blocker(d, resolution='fix_verified')
    return publish_evidence_text


def check_receipt_readonly(d, *argv, receipt_text=None):
    """Read-only pre-submit self-check for implement, impl_reconcile, or fix receipts.

    Never mutates ARTIFACTS_DIR, Git index/objects, or retry budgets.
    """
    import sys

    usage = 'usage: check-receipt <implement|impl_reconcile|fix> [--sha <rev>] [--file <path>]'
    _require(argv, usage)
    stage = argv[0]
    _require(stage in ('implement', 'impl_reconcile', 'fix'), usage)
    explicit_sha = None
    file_path = None
    idx = 1
    while idx < len(argv):
        flag = argv[idx]
        if flag == '--sha' and idx + 1 < len(argv):
            explicit_sha = argv[idx + 1]
            idx += 2
        elif flag == '--file' and idx + 1 < len(argv):
            file_path = argv[idx + 1]
            idx += 2
        else:
            raise ValueError(usage)
    if stage != 'fix' and explicit_sha is not None:
        raise ValueError('--sha is only supported for check-receipt fix')

    if receipt_text is None:
        raw_input = Path(file_path).read_text(encoding='utf-8') if file_path else sys.stdin.read()
    else:
        raw_input = receipt_text

    issues = []
    warnings = []
    reclassified = []

    parsed, _, parse_error = sb.parse_raw_receipt(raw_input)
    if parse_error is not None:
        return dict(ok=False, stage=stage, read_only=True,
                    issues=[f'invalid receipt JSON: {parse_error}'],
                    reclassified_tests=[], warnings=[])

    def _finish():
        if reclassified:
            refs = ', '.join(r['ref'] for r in reclassified)
            warnings.append(
                'auto-reclassified modified-file test(s) from tests_reused_unchanged to tests_added_or_changed '
                f'({refs}); move them to tests_added_or_changed before submitting '
                '(note: auto-reclassified entries only attest the file changed, not that new/changed tests were written)'
            )
        return dict(
            ok=not issues,
            stage=stage,
            read_only=True,
            issues=issues,
            reclassified_tests=reclassified,
            warnings=warnings,
        )

    try:
        d.require_branch()
        ctx = d.load('scope')
        scope, base = ctx['scope'], ctx['base']
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        issues.append(str(exc))
        return _finish()

    if stage in ('implement', 'impl_reconcile'):
        reconcile = stage == 'impl_reconcile'
        if scope == 'final-plan':
            issues.append('module verification requires an active module')
            return _finish()
        rev = d.head()
        try:
            blocker_info = sb.validate_blocker_payload(parsed.get('blocker'))
        except ValueError as exc:
            issues.append(f'invalid blocker payload: {exc}')
            blocker_info = None
        try:
            sg.validate_receipt(d, parsed, simplify=False, blocker_fields=sb.BLOCKER_FIELDS)
        except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
            issues.append(str(exc))
            return _finish()
        status = parsed.get('status')
        if status != 'complete':
            if parsed.get('behavior_change') is not False:
                issues.append('blocked/failed receipt must set behavior_change to false')
            if blocker_info is None:
                warnings.append(f'status={status!r} has null blocker; populate blocker details if stopping intentionally')
            else:
                warnings.append(f'non-complete receipt ({status}) validated with blocker category={blocker_info["category"]}')
            if parsed.get('verification_evidence'):
                try:
                    ve.validate_shape(parsed)
                except ValueError as exc:
                    issues.append(str(exc))
            return _finish()
        if blocker_info is not None:
            issues.append('contradictory receipt: status=complete with non-null blocker')
        if parsed.get('not_published') is not True:
            issues.append('not_published must be true for completed verification')
        if not isinstance(parsed.get('verification'), str) or not parsed['verification'].strip():
            issues.append('status=complete requires non-empty verification summary')
        handoff = None
        try:
            handoff = sg.handoff(d, parsed, scope, base, rev, inspect_files=False, resolve=False)
        except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
            issues.append(str(exc))
        if handoff:
            blocking_c = [c for c in handoff['settled_decision_conflicts'] if c['routing'] == 'blocker']
            if blocking_c:
                issues.append('blocking settled_decision_conflicts cannot be submitted with status=complete')
            if handoff.get('proof_tests'):
                try:
                    sg.inspect_proof_files(handoff['proof_tests'])
                except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
                    issues.append(str(exc))
        dirty = d.dirty()
        if dirty:
            issues.append('working tree is dirty; commit your work and leave a clean tree before submitting')
        anc = subprocess.run(['git', 'merge-base', '--is-ancestor', base, 'HEAD'], capture_output=True)
        if anc.returncode != 0:
            issues.append('HEAD is not descended from module base')
        paths = d.cumulative()
        protected_hits = _protected_hits(d, scope, base, rev, paths)
        if not paths:
            issues.append('empty implementation: no net changes committed beyond module base')
        if protected_hits:
            issues.append(f'modified protected workflow/plan artifacts: {", ".join(protected_hits)}')
        recovered, deleted, prior_proof = (), (), ()
        if reconcile:
            rec = sb.optional_artifact(d, 'impl-reconcile')
            if not isinstance(rec, dict):
                issues.append('missing impl-reconcile state artifact')
                return _finish()
            try:
                sb.validate_reconcile_state(d, rec, scope=scope, base=base, head=rev, rev_re=d._REV_RE)
                sb.require_reconcile_test_only(d, rec, rev)
                if rev != rec['prior_head']:
                    _, recovered, deleted = ve.recovery_changes(rec['prior_head'], rev)
                prior = rec['prior_handoff']
                prior_proof = prior.get('exact_proof_tests', prior['proof_tests'])
            except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
                issues.append(str(exc))
                return _finish()
        try:
            ev = _validate_module_evidence(d, ctx, parsed, base, rev, recovered, deleted, prior_proof)
            reclassified.extend(ev.get('reclassified_tests', []))
        except ve.EvidenceValidationError as exc:
            issues.extend(exc.issues)
        except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
            issues.append(str(exc))
        return _finish()

    # stage == 'fix'
    saved = sb.optional_artifact(d, 'fix-receipt')
    reviewed = explicit_sha or (saved.get('sha') if isinstance(saved, dict) else None) or d.head()
    if d.head() != reviewed:
        issues.append(f'HEAD ({d.head()[:12]}) does not match reviewed commit ({reviewed[:12]}); fix_code must leave edits uncommitted')
    changes = d.dirty()
    protected_hits = sb.protected_paths_for(d, changes)
    if protected_hits:
        issues.append(f'modified protected workflow/plan artifacts: {", ".join(protected_hits)}')
    fix_fields = {'complete', 'behavior_change', 'evidence', 'verification_evidence', 'blocker'}
    if (set(parsed) != fix_fields or type(parsed.get('complete')) is not bool
            or type(parsed.get('behavior_change')) is not bool
            or not isinstance(parsed.get('verification_evidence'), list)):
        issues.append(
            f'fix receipt requires exactly {", ".join(sorted(fix_fields))} '
            'with boolean complete/behavior_change and list verification_evidence'
        )
        return _finish()
    try:
        blocker_info = sb.validate_blocker_payload(parsed.get('blocker'))
    except ValueError as exc:
        issues.append(f'invalid blocker payload: {exc}')
        blocker_info = None
    completed = parsed['complete'] is True
    if not completed:
        if parsed['behavior_change'] is not False:
            issues.append('incomplete fix receipt must set behavior_change to false')
        if blocker_info is None:
            warnings.append('complete=false has null blocker; populate blocker details if stopping intentionally')
        else:
            warnings.append(f'incomplete fix receipt validated with blocker category={blocker_info["category"]}')
        if parsed['verification_evidence']:
            try:
                ve.validate_shape(parsed)
            except ValueError as exc:
                issues.append(str(exc))
        return _finish()
    if blocker_info is not None:
        issues.append('contradictory fix receipt: complete=true with non-null blocker')
    if not isinstance(parsed.get('evidence'), str) or not parsed['evidence'].strip():
        issues.append('complete=true requires non-empty evidence summary')
    if not changes:
        issues.append('fixer reported complete without edits')
        return _finish()
    if isinstance(saved, dict) and 'non_test_snapshot' in saved:
        try:
            check_fix_snapshot(d, capture=None, resume=False)
        except (OSError, subprocess.CalledProcessError, ValueError) as exc:
            issues.append(str(exc))
    recovered = fix_recovery_paths(saved, changes) if isinstance(saved, dict) else ()
    try:
        ev = ve.validate_complete(
            parsed, changes, tree=None, diff_base=reviewed,
            protected_fn=d.protected, recovery_paths=recovered,
        )
        reclassified.extend(ev.get('reclassified_tests', []))
    except ve.EvidenceValidationError as exc:
        issues.extend(exc.issues)
    except (ve.EvidenceInspectionError, OSError, subprocess.CalledProcessError, ValueError) as exc:
        issues.append(str(exc))
    return _finish()
