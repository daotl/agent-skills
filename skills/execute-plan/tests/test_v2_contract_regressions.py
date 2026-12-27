"""Paired positive/negative regression tests for Contract v2 R1 findings (V2R1-1 through V2R1-16)."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from verification_fixture import VerificationEvidenceBase, d, make_entry, make_fix_receipt, make_impl_receipt, sd
import provider_checkpoint as pc
import simplify_gates as sg
import stage_blockers as sb
import verification_evidence as ve


class V2ContractRegressionsTest(VerificationEvidenceBase):
    def test_r5_sizing_decision_survives_retry_until_partition(self):
        rev = d.begin('plan')
        d.finish('plan', rev, d.review_receipt('plan', rev, self.report()))
        base = d.sizing_base()
        self.assertNotIn('Operator note', d.workflow_stage('size_modules'))
        sd.record_stage_blocker(d, stage='size_modules', category='human_decision_required',
                                reason='grouping', questions=['Separate U2?'])
        sd.prepare_stage_resume(d, note='Split U2')
        self.assertIn('Split U2', d.workflow_stage('size_modules'))
        with self.assertRaisesRegex(ValueError, 'partition blocked'):
            d.prepare('{', base)
        sd.prepare_stage_resume(d, note='retry')
        self.assertIn('Split U2', d.workflow_stage('size_modules'))
        d.prepare(self.proposal('U1', 'U2'), base)
        self.assertFalse(d.file_for('stage-resume').exists())

    def _ce_module(self):
        return self._start_module(
            config_text='template = "compound-engineering"\n',
            partition=('U1', 'U2,U3'),
        )

    def test_v2r1_1_pending_findings_recovery_module_and_final(self):
        for final in (False, True):
            with self.subTest(final=final):
                self.setUp()
                reviewed, _ = self._start_fix(final)
                # Interrupted after review_action('fix') before any working-tree edits.
                d.git('checkout', '--', 'parser.py')
                self.assertFalse(d.dirty())
                expected_stage = 'final_review.fix_code' if final else 'modules.fix_code'
                self.assertEqual(sd.stage_status(d)['first_unverified_step'], expected_stage)
                # Plain restart on a clean tree with an accepted pending fix-receipt routes to fix (C4), preserving findings!
                self.assertEqual(d.code_route(), 'fix')
                resumed = sd.prepare_stage_resume(d)
                self.assertEqual(resumed['resume_from'], expected_stage)
                self.assertTrue(d.file_for('fix-receipt').exists())
                self.assertEqual(d.code_route(), 'fix')
                # Explicit --from review still clears fix-receipt and routes to review.
                sd.prepare_stage_resume(d, resume_from='review')
                self.assertFalse(d.file_for('fix-receipt').exists())
                self.assertEqual(d.code_route(), 'review')

    def test_v2r1_2_commands_run_status_gates_impl_and_fix(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        # Negative: failed-only and not_run-only rejected at impl_verified.
        for bad_status in ('failed', 'not_run'):
            d.file_for('impl-reconcile').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
            receipt = make_impl_receipt(evidence=[make_entry(
                'U1', added=['test_parser.py'], commands=[('pytest -q', 'did not pass', bad_status)],
            )])
            self.assertEqual(d.impl_verified(receipt), 'reconcile')
        # Positive: red-then-green accepted at impl_verified.
        d.file_for('impl-reconcile').unlink(missing_ok=True)
        d.file_for('impl-handoff').unlink(missing_ok=True)
        green = make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            red='initial failure before fix',
            commands=[('pytest -q', 'exit 1', 'failed'), ('pytest -q', '1 passed', 'passed')],
        )])
        self.assertEqual(d.impl_verified(green), 'impl-verified')

        # Same contract at check_fix.
        self.setUp()
        reviewed, _ = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        for bad_status in ('failed', 'not_run'):
            bad_fix = make_fix_receipt(verification_evidence=[make_entry(
                'U1', added=['test_parser.py'], commands=[('pytest -q', 'not passing', bad_status)],
            )])
            with self.assertRaisesRegex(ValueError, 'passing commands_run'):
                d.check_fix(reviewed, bad_fix)
            sd.prepare_stage_resume(d, resume_from='fix')
        good_fix = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', 'exit 1', 'failed'), ('pytest -q', '1 passed', 'passed')],
        )])
        self.assertEqual(d.check_fix(reviewed, good_fix), 'fixed regression')

    def test_v2r1_3_and_5_stopped_reconcile_preserves_blocking_and_flagged_conflicts(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        handoff_empty = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[])
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'], handoff=handoff_empty,
        )), 'reconcile')

        # Negative: blocked receipt carrying BOTH a blocker conflict AND a proceeded-and-flagged conflict.
        mixed_handoff = dict(
            simplified_through=None,
            proof_tests=[],
            settled_decision_conflicts=[
                dict(decision='API shape', evidence='contradicts spec', routing='blocker'),
                dict(decision='log format', evidence='kept legacy', routing='proceeded-and-flagged'),
            ],
        )
        blocked_receipt = make_impl_receipt(
            status='blocked',
            skills=['compound-engineering 1 (ce-work)'],
            blocker=dict(category='environment_unavailable', reason='quota hit', questions=[], unblock_condition=None, retryable=True),
            handoff=mixed_handoff,
        )
        with self.assertRaisesRegex(ValueError, 'human_decision_required|API shape'):
            d.impl_verified(blocked_receipt, reconcile=True)
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['category'], 'human_decision_required')
        self.assertTrue(any('API shape: contradicts spec' in q for q in blocker['decision_questions']))
        # Flagged conflict persisted in impl-reconcile['attempt_conflicts'].
        rec = d.load('impl-reconcile')
        self.assertEqual(len(rec.get('attempt_conflicts', [])), 1)
        self.assertEqual(rec['attempt_conflicts'][0]['decision'], 'log format')

        # Positive: after answering decision, follow-up receipt omitting flag still preserves flag -> simplify runs!
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='keep current API')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        clean_reconcile = make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )
        self.assertEqual(d.impl_verified(clean_reconcile, reconcile=True), 'impl-verified')
        saved_handoff = d.load('impl-handoff')
        self.assertEqual([c['decision'] for c in saved_handoff['settled_decision_conflicts']], ['log format'])
        self.assertEqual(d.simplify_route(), 'run')

    def test_v2r1_4_fix_proof_validated_against_candidate_tree(self):
        reviewed, _ = self._start_fix()
        # Configure a content-emptying Git clean filter on *.py tests.
        d.git('config', 'filter.strip.clean', 'true')
        d.git('config', 'filter.strip.smudge', 'cat')
        Path('.gitattributes').write_text('test_parser.py filter=strip\n')
        d.git('add', '.gitattributes')
        d.git('commit', '-qm', 'add filter')
        reviewed = d.head()
        d.store('verified', ['U1', d.load('scope')['base'], reviewed])
        d.store('fix-receipt', dict(scope='U1', base=d.load('scope')['base'], sha=reviewed, report=self.report(findings=['fix'])))
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('assert True\n')
        # Negative: working file is nonempty, but candidate tree blob is 0 bytes due to clean filter!
        receipt = make_fix_receipt(verification_evidence=[make_entry('U1', added=['test_parser.py'])])
        with self.assertRaisesRegex(ValueError, 'empty test'):
            d.check_fix(reviewed, receipt)
        # Positive: content-preserving clean filter succeeds, while untracked inspected path is still rejected.
        d.git('config', 'filter.strip.clean', 'cat')
        sd.prepare_stage_resume(d, resume_from='fix')
        bad_inspected = make_fix_receipt(verification_evidence=[make_entry(
            'U1', inspected=['test_parser.py'], added=['test_parser.py'],
        )])
        with self.assertRaisesRegex(ValueError, 'Git-tracked test'):
            d.check_fix(reviewed, bad_inspected)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.check_fix(reviewed, receipt), 'fixed regression')

    def test_v2r1_6_returning_to_implement_preserves_flagged_conflicts(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        flagged = [dict(decision='cache TTL', evidence='used 60s', routing='proceeded-and-flagged')]
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=flagged),
        )), 'reconcile')
        # Return to implement while prior commit stays in ancestry.
        sd.prepare_stage_resume(d, resume_from='implement')
        prompt = d.workflow_stage('implement')
        self.assertIn('cache TTL', prompt)
        # Next worker appends commit without repeating the flag.
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'rework')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['cache TTL'])
        self.assertEqual(d.simplify_route(), 'run')

        # Path 2: pending impl-handoff (stopped before impl-verified) -> resume-stage --from implement also preserves flags.
        self.setUp()
        ctx2 = self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        pending_receipt = make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=[], exception='only test', commands=[('pytest -q', 'ok')])],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=flagged),
        )
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])), \
                self.assertRaises(ValueError):
            d.impl_verified(pending_receipt)
        self.assertTrue(d.file_for('impl-handoff').exists())
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertFalse(d.file_for('impl-handoff').exists())
        self.assertIn('cache TTL', d.workflow_stage('implement'))
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'rework2')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['cache TTL'])

        # Positive boundary: if HEAD is reset back to base, inherited conflicts do NOT leak.
        self.assertEqual(sb.scoped_inherited_conflicts(
            d, {'module': ctx2['scope'], 'base': ctx2['base'], 'target': 'implement',
                'head': d.head(), 'inherited_conflicts': flagged},
            ctx2['scope'], ctx2['base'], ctx2['base'],
        ), [])

    def test_v2r1_7_evidence_only_fix_enforces_frozen_index(self):
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('test_parser.py').write_text('assert True\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry('U1', added=['test_parser.py'])])
        # Negative: worker stages frozen edit or new test during evidence-only recovery -> rejected!
        d.git('add', 'parser.py', 'test_parser.py')
        with self.assertRaisesRegex(ValueError, 'index'):
            d.check_fix(reviewed, receipt)
        # Positive: restoring original staging allows check_fix to pass.
        d.git('restore', '--staged', 'parser.py', 'test_parser.py')
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.check_fix(reviewed, receipt), 'fixed regression')

    def test_v2r1_8_refresh_preserves_answered_human_decision(self):
        reviewed, _ = self._start_fix()
        decision_fix = make_fix_receipt(
            complete=False,
            blocker=dict(category='human_decision_required', reason='choose API', questions=['keep v1?'],
                         unblock_condition=None, retryable=False),
        )
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, decision_fix)
        sd.prepare_stage_resume(d, resume_from='fix', note='keep public API')
        self.assertTrue(d.load('stage-resume').get('answers_decision'))
        # Same-HEAD refresh with a technical note must NOT overwrite the decision answer!
        sd.prepare_stage_resume(d, resume_from='fix', note='quota restored')
        cp = d.load('stage-resume')
        self.assertEqual(cp['note'], 'keep public API')
        self.assertIn('quota restored', cp['supplemental_note'])
        prompt = d.workflow_stage('fix')
        self.assertIn('keep public API', prompt)
        self.assertIn('quota restored', prompt)

        # Positive contrast: ordinary (non-decision) operator note stays replaceable on same-HEAD refresh.
        self.setUp()
        reviewed2, _ = self._start_fix()
        env_fix = make_fix_receipt(
            complete=False,
            blocker=dict(category='environment_unavailable', reason='timeout', questions=[],
                         unblock_condition=None, retryable=True),
        )
        with self.assertRaises(ValueError):
            d.check_fix(reviewed2, env_fix)
        sd.prepare_stage_resume(d, resume_from='fix', note='first tech note')
        self.assertFalse(d.load('stage-resume').get('answers_decision'))
        sd.prepare_stage_resume(d, resume_from='fix', note='updated tech note')
        self.assertEqual(d.load('stage-resume')['note'], 'updated tech note')

    def test_v2r1_9_final_findings_verification_resolver(self):
        base, head = 'a' * 40, 'b' * 40
        v_payload = {'ran': ['git diff --check'], 'reported': 'ok', 'evidence': {'entries': []}}
        code_commit = {'result': 'again', 'scope': 'final-plan', 'base': base, 'verification': v_payload}
        # Negative: missing verification artifact when committed findings intent recorded verification fails closed.
        with self.assertRaisesRegex(ValueError, 'missing parent verification artifact.*code-route'):
            pc.resolve_final_findings_verification(
                self.out, 'final-plan', base, head, None, code_commit=code_commit,
            )
        # Positive: matching verification succeeds.
        good_v = {'scope': 'final-plan', 'base': base, 'sha': head, **v_payload}
        self.assertEqual(
            pc.resolve_final_findings_verification(self.out, 'final-plan', base, head, good_v, code_commit=code_commit),
            good_v,
        )
        # Positive: legacy intent without verification still passes when verification is None.
        legacy_commit = {'result': 'again', 'scope': 'final-plan', 'base': base}
        self.assertIsNone(
            pc.resolve_final_findings_verification(self.out, 'final-plan', base, head, None, code_commit=legacy_commit)
        )


    def test_v2r1_10_failed_ordinary_fix_preserves_historical_observations(self):
        reviewed, report = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], red='saw red assertion on initial run',
        )])
        ev_text = d.check_fix(reviewed, receipt)
        # Ordinary (unlocked) fix fails driver verification!
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])), \
                self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, ev_text)
        saved_fix = d.load('fix-receipt')
        self.assertNotIn('non_test_snapshot', saved_fix)  # Unlocked fix must stay unlocked!
        self.assertTrue(saved_fix.get('prior_verification_evidence'))
        self.assertEqual(
            saved_fix['prior_verification_evidence'][0]['red_or_characterization'],
            'saw red assertion on initial run',
        )
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('prior_verification_evidence', d.workflow_stage('fix'))
        # Replaying without red observation still preserves original red observation in final verification.
        receipt2 = make_fix_receipt(verification_evidence=[make_entry('U1', added=['test_parser.py'])])
        ev_text2 = d.check_fix(reviewed, receipt2)
        self.assertEqual(d.finish('code', reviewed, report, ev_text2), 'again')
        final_ev = d.load('verification')['evidence']
        self.assertTrue(final_ev.get('observation_history'))
        self.assertIn('saw red assertion on initial run', ve.format_summary(final_ev))

    def test_v2r1_11_missing_implemented_fails_closed_and_simplify_journal_unnested(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        flagged = [dict(decision='retries', evidence='capped at 3', routing='proceeded-and-flagged')]
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=flagged),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'run')
        self.assertEqual(d.simplified(dict(
            status='complete', not_published=True, changed=False, mode_used='single-pass',
            summary='ok', skills=['ce-simplify-code 1'], blocker=None,
        )), 'verified')
        # Negative: missing implemented artifact fails closed in implementation_route() and begin('code').
        saved_impl = d.load('implemented')
        d.file_for('implemented').unlink()
        with self.assertRaisesRegex(ValueError, 'missing implemented artifact'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'missing implemented artifact'):
            d.begin('code')
        # Even directly calling versions() without implemented still includes Simplify + Settled conflict!
        ver_text = d.versions('code', 'U1', self.report())
        self.assertIn('Simplify: no_op', ver_text)
        self.assertIn('Settled conflict: proceeded-and-flagged | retries | capped at 3', ver_text)
        # Positive: restoring implemented allows route & review to succeed.
        d.store('implemented', saved_impl)
        self.assertEqual(d.implementation_route(), 'review')

    def test_v2r1_12_handoff_proof_paths_reject_empty_blobs(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_real.py').write_text('assert True\n')
        Path('test_empty.py').write_text('')
        d.git('add', 'parser.py', 'test_real.py', 'test_empty.py')
        d.git('commit', '-qm', 'impl')
        receipt = make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_real.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_real.py', 'test_empty.py'], settled_decision_conflicts=[]),
        )
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_real.py'])

    def test_v2r1_13_ce_simplified_through_requires_ce_simplify_code_skill(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        head = d.head()
        # Negative: claiming simplified_through=HEAD with only ce-work drops the contradictory claim!
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=head, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertIsNone(d.load('impl-handoff')['simplified_through'])
        # Positive: claiming simplified_through=HEAD WITH ce-simplify-code is accepted!
        self.setUp()
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        head = d.head()
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)', 'compound-engineering 1 (ce-simplify-code)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=head, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['simplified_through'], head)
        self.assertEqual(d.simplify_route(), 'skip')

        # Reconciler path: original had no coverage -> reconciler claims HEAD with only ce-work -> dropped -> simplify runs!
        self.setUp()
        self._ce_module()
        Path('parser.py').write_text(''.join(f'def f{i}():\n    return {i}\n' for i in range(40)))
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        head2 = d.head()
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=head2, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        ), reconcile=True), 'impl-verified')
        self.assertIsNone(d.load('impl-handoff')['simplified_through'])
        self.assertEqual(d.simplify_route(), 'run')

        # Reconciler path: original HAD legitimate ce-simplify-code coverage -> reconciler reports only ce-work and claims HEAD -> inherits prior coverage!
        self.setUp()
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        prior_head = d.head()
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)', 'compound-engineering 1 (ce-simplify-code)'],
            handoff=dict(simplified_through=prior_head, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        head3 = d.head()
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=head3, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        ), reconcile=True), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['simplified_through'], prior_head)

    def test_v2r1_14_decision_questions_preserve_exact_whitespace(self):
        q1 = "preserve literal 'a  b'?"
        q2 = "preserve literal 'a b'?"
        q3 = "line 1\n  line 2"
        payload = sb.validate_blocker_payload(dict(
            category='human_decision_required', reason='clarify whitespace',
            questions=[q1, q2, q3], unblock_condition=None, retryable=False,
        ))
        self.assertEqual(payload['questions'], [q1, q2, q3])
        rec = sb.record_stage_blocker(
            d, stage='modules.implement', category='human_decision_required',
            reason='clarify whitespace', questions=[q1, q2, q3],
        )
        self.assertEqual(rec['decision_questions'], [q1, q2, q3])

    def test_v2r1_15_validate_reconcile_identity_no_redundant_receipt_reparse(self):
        ctx = self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        rec = d.load('impl-reconcile')
        with patch.object(sg, 'validate_receipt', side_effect=AssertionError('should not re-validate')), \
                patch.object(sg, 'handoff', side_effect=AssertionError('should not rebuild handoff')):
            validated = sb.validate_reconcile_identity(d, rec, scope=ctx['scope'], base=ctx['base'], rev_re=d._REV_RE)
        self.assertEqual(validated['prior_head'], rec['prior_head'])



    def test_v2r2_1_technical_reblock_preserves_answered_decision(self):
        reviewed, _ = self._start_fix()
        decision_fix = make_fix_receipt(
            complete=False,
            blocker=dict(category='human_decision_required', reason='choose API', questions=['keep v1?'],
                         unblock_condition=None, retryable=False),
        )
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, decision_fix)
        sd.prepare_stage_resume(d, resume_from='fix', note='keep public API')
        self.assertTrue(d.load('stage-resume').get('answers_decision'))
        # Technical blocker strikes -> stage-resume is deleted, blocker must preserve answers_decision!
        quota_fix = make_fix_receipt(
            complete=False,
            blocker=dict(category='environment_unavailable', reason='quota hit', questions=[],
                         unblock_condition=None, retryable=True),
        )
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, quota_fix)
        self.assertTrue(d.load('stage-blocker').get('instructions', {}).get('answers_decision'))
        # Plain resume + subsequent technical note refresh must NOT clobber the answered decision!
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertTrue(d.load('stage-resume').get('answers_decision'))
        sd.prepare_stage_resume(d, resume_from='fix', note='quota restored')
        cp = d.load('stage-resume')
        self.assertEqual(cp['note'], 'keep public API')
        self.assertIn('quota restored', cp['supplemental_note'])
        self.assertIn('keep public API', d.workflow_stage('fix'))

        # Positive control: ordinary (non-decision) technical note remains replaceable after technical reblock.
        self.setUp()
        reviewed2, _ = self._start_fix()
        with self.assertRaises(ValueError):
            d.check_fix(reviewed2, quota_fix)
        sd.prepare_stage_resume(d, resume_from='fix', note='first tech note')
        self.assertFalse(d.load('stage-resume').get('answers_decision'))
        with self.assertRaises(ValueError):
            d.check_fix(reviewed2, quota_fix)
        sd.prepare_stage_resume(d, resume_from='fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='second tech note')
        self.assertEqual(d.load('stage-resume')['note'], 'second tech note')

    def test_v2r2_2_implement_reconcile_implement_preserves_answered_decision(self):
        self._ce_module()
        blocked = make_impl_receipt(
            status='blocked', skills=['compound-engineering 1 (ce-work)'],
            blocker=dict(category='human_decision_required', reason='format?', questions=['json or yaml?'],
                         unblock_condition=None, retryable=False),
            handoff=None,
        )
        with self.assertRaises(ValueError):
            d.impl_verified(blocked)
        sd.prepare_stage_resume(d, resume_from='implement', note='use json')
        self.assertTrue(d.load('stage-resume').get('answers_decision'))
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        handoff_empty = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[])
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'], handoff=handoff_empty,
        )), 'reconcile')
        self.assertTrue(d.load('impl-reconcile').get('instructions_answers_decision'))
        # Return to implement, then refresh with technical note -> decision must stay protected!
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertTrue(d.load('stage-resume').get('answers_decision'))
        sd.prepare_stage_resume(d, resume_from='implement', note='quota restored')
        cp = d.load('stage-resume')
        self.assertIn('use json', cp['note'])
        self.assertIn('quota restored', cp['supplemental_note'])
        self.assertIn('use json', d.workflow_stage('implement'))

        # Positive control: non-decision technical note across implement->reconcile->implement remains replaceable.
        self.setUp()
        self._ce_module()
        tech_blocked = make_impl_receipt(
            status='blocked', skills=['compound-engineering 1 (ce-work)'],
            blocker=dict(category='environment_unavailable', reason='timeout', questions=[],
                         unblock_condition=None, retryable=True),
            handoff=None,
        )
        with self.assertRaises(ValueError):
            d.impl_verified(tech_blocked)
        sd.prepare_stage_resume(d, resume_from='implement', note='tech note 1')
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'], handoff=handoff_empty,
        )), 'reconcile')
        self.assertFalse(d.load('impl-reconcile').get('instructions_answers_decision'))
        sd.prepare_stage_resume(d, resume_from='implement')
        sd.prepare_stage_resume(d, resume_from='implement', note='tech note 2')
        self.assertEqual(d.load('stage-resume')['note'], 'tech note 2')

    def test_v2r2_3_malformed_receipt_preserves_blocking_settled_decision(self):
        for reconcile in (False, True):
            for bad_kind in ('missing_status', 'dot_slash_proof'):
                with self.subTest(reconcile=reconcile, bad_kind=bad_kind):
                    self.setUp()
                    self._ce_module()
                    Path('parser.py').write_text('x = 1\n')
                    d.git('add', 'parser.py')
                    d.git('commit', '-qm', 'impl')
                    if reconcile:
                        self.assertEqual(d.impl_verified(make_impl_receipt(
                            skills=['compound-engineering 1 (ce-work)'],
                            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
                        )), 'reconcile')
                    malformed = make_impl_receipt(
                        skills=['compound-engineering 1 (ce-work)'],
                        evidence=[make_entry('U1', added=['test_parser.py'])],
                        handoff=dict(
                            simplified_through=None,
                            proof_tests=['./test_parser.py'] if bad_kind == 'dot_slash_proof' else [],
                            settled_decision_conflicts=[
                                dict(decision='auth mode', evidence='conflicts with plan', routing='blocker'),
                            ],
                        ),
                    )
                    if bad_kind == 'missing_status':
                        del malformed['verification_evidence'][0]['commands_run'][0]['status']
                    with self.assertRaisesRegex(ValueError, 'human_decision_required|auth mode'):
                        d.impl_verified(malformed, reconcile=reconcile)
                    blocker = d.load('stage-blocker')
                    self.assertEqual(blocker['category'], 'human_decision_required')
                    self.assertIn('auth mode: conflicts with plan', blocker['decision_questions'])
                    # Resume without --note must be blocked!
                    with self.assertRaisesRegex(ValueError, 'human decision|--note'):
                        sd.prepare_stage_resume(d, resume_from=('impl_reconcile' if reconcile else 'implement'))
                    # Negative control: same malformed receipt WITHOUT blocking conflict records unknown_state.
                    self.setUp()
                    self._ce_module()
                    Path('parser.py').write_text('x = 1\n')
                    d.git('add', 'parser.py')
                    d.git('commit', '-qm', 'impl')
                    malformed['handoff']['settled_decision_conflicts'] = []
                    with self.assertRaises(ValueError):
                        d.impl_verified(malformed)
                    self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')

    def test_v2r2_4_green_then_red_rejected_red_then_green_accepted(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        green_then_red = make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', '1 passed', 'passed'), ('pytest -q', '1 failed', 'failed')],
        )])
        self.assertEqual(d.impl_verified(green_then_red), 'reconcile')
        red_then_green = make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', '1 failed', 'failed'), ('pytest -q', '1 passed', 'passed')],
        )])
        self.assertEqual(d.impl_verified(red_then_green, reconcile=True), 'impl-verified')

        # Same contract at check_fix.
        self.setUp()
        reviewed, _ = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        bad_fix = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', '1 passed', 'passed'), ('pytest -q', '1 failed', 'failed')],
        )])
        with self.assertRaisesRegex(ValueError, 'passing commands_run'):
            d.check_fix(reviewed, bad_fix)
        sd.prepare_stage_resume(d, resume_from='fix')
        good_fix = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', '1 failed', 'failed'), ('pytest -q', '1 passed', 'passed')],
        )])
        self.assertEqual(d.check_fix(reviewed, good_fix), 'fixed regression')

    def test_v2r2_5_reblocked_implement_preserves_inherited_flagged_conflicts(self):
        ctx = self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        flagged = [dict(decision='retry cap', evidence='used 3', routing='proceeded-and-flagged')]
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=flagged),
        )), 'reconcile')
        # Resume implement without --note -> stage-resume holds inherited_conflicts, no note!
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(len(d.load('stage-resume')['inherited_conflicts']), 1)
        # Technical blocker strikes (deletes stage-resume) -> blocker must retain inherited_conflicts!
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(
                status='blocked', skills=['compound-engineering 1 (ce-work)'],
                blocker=dict(category='environment_unavailable', reason='quota hit', questions=[],
                             unblock_condition=None, retryable=True),
                handoff=None,
            ))
        self.assertEqual(len(d.load('stage-blocker')['inherited_conflicts']), 1)
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertIn('retry cap', d.workflow_stage('implement'))
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['retry cap'])
        self.assertEqual(d.simplify_route(), 'run')
        # Boundary: resetting to base drops inherited_conflicts on blocker too.
        self.assertEqual(sb.scoped_inherited_conflicts(
            d, {'module': ctx['scope'], 'stage': 'modules.implement', 'observed_git': {'base': ctx['base'], 'head': d.head()},
                'inherited_conflicts': flagged},
            ctx['scope'], ctx['base'], ctx['base'],
        ), [])

    def test_v2r2_6_stopped_initial_implement_preserves_flagged_conflicts(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        mixed = make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=[], exception='pending', commands=[('pytest -q', 'ok')])],
            handoff=dict(
                simplified_through=None, proof_tests=[],
                settled_decision_conflicts=[
                    dict(decision='API shape', evidence='unclear', routing='blocker'),
                    dict(decision='error code', evidence='used 422', routing='proceeded-and-flagged'),
                ],
            ),
        )
        with self.assertRaises(ValueError):
            d.impl_verified(mixed)
        self.assertEqual([c['decision'] for c in d.load('stage-blocker')['inherited_conflicts']], ['error code'])
        sd.prepare_stage_resume(d, resume_from='implement', note='keep shape')
        self.assertIn('error code', d.workflow_stage('implement'))
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'finish')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['error code'])
        self.assertEqual(d.simplify_route(), 'run')

    def test_v2r2_7_gate_replay_succeeds_with_inherited_conflicts(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        flagged = [dict(decision='timeout', evidence='5s default', routing='proceeded-and-flagged')]
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=flagged),
        )), 'reconcile')
        sd.prepare_stage_resume(d, resume_from='implement')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        receipt = make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )
        # First attempt binds impl-handoff with inherited conflict, then fails verifier transiently!
        with patch.object(d, 'verify', side_effect=OSError('verifier temporarily unavailable')), \
                self.assertRaises(ValueError):
            d.impl_verified(receipt)
        self.assertTrue(d.file_for('impl-handoff').exists())
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_verified')
        # Default resume replays impl_verified with the SAME receipt and succeeds!
        resumed = sd.prepare_stage_resume(d)
        self.assertEqual(resumed['status'], 'impl_verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['timeout'])
        self.assertEqual(d.simplify_route(), 'run')

    def test_v2r2_8_fix_evidence_bound_to_candidate_tree(self):
        reviewed, report = self._start_fix()
        d.git('config', 'filter.dyn.clean', 'cat')
        d.git('config', 'filter.dyn.smudge', 'cat')
        Path('.gitattributes').write_text('test_parser.py filter=dyn\n')
        d.git('add', '.gitattributes')
        d.git('commit', '-qm', 'add filter')
        reviewed = d.head()
        d.store('verified', ['U1', d.load('scope')['base'], reviewed])
        d.store('fix-receipt', dict(scope='U1', base=d.load('scope')['base'], sha=reviewed, report=report))
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('assert True\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry('U1', added=['test_parser.py'])])
        ev_text = d.check_fix(reviewed, receipt)
        self.assertTrue(d.load('fix-evidence').get('candidate_tree'))
        # Simulate clean filter output changing between check-fix and finish (working bytes & index unchanged!).
        d.git('config', 'filter.dyn.clean', 'true')
        with self.assertRaisesRegex(ValueError, 'candidate tree changed'):
            d.finish('code', reviewed, report, ev_text)
        # Restoring filter lets finish succeed cleanly!
        d.git('config', 'filter.dyn.clean', 'cat')
        self.assertEqual(d.finish('code', reviewed, report, ev_text), 'again')

    def test_v2r2_9_renderers_include_and_deduplicate_by_command_status(self):
        structured = {
            'behavior_change': True,
            'has_code_diff': True,
            'entries': [make_entry(
                'U1', added=['test_parser.py'],
                commands=[
                    ('pytest -q', 'done', 'failed'),
                    ('pytest -q', 'done', 'passed'),
                    ('ruff check', 'skipped', 'not_run'),
                ],
            )],
        }
        summary = ve.format_summary(structured)
        review_ctx = ve.format_code_review_context(structured)
        for text in (summary, review_ctx):
            self.assertIn('[failed]', text)
            self.assertIn('[passed]', text)
            self.assertIn('[not_run]', text)
        self.assertIn('pytest -q [failed] => done', summary)
        self.assertIn('pytest -q [passed] => done', summary)

    def test_v2r2_10_non_code_supplied_entries_reject_failed_only(self):
        self._start_module()
        Path('README.md').write_text('# Updated docs\n')
        d.git('add', 'README.md')
        d.git('commit', '-qm', 'docs only')
        # Empty verification_evidence on docs-only behavior_change=False stays allowed.
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=False, evidence=[])), 'impl-verified')
        # Supplied failed-only entry on docs-only diff must be rejected at both impl_verified and check_fix!
        self.setUp()
        self._start_module()
        Path('README.md').write_text('# Updated docs\n')
        d.git('add', 'README.md')
        d.git('commit', '-qm', 'docs only')
        bad_docs = make_impl_receipt(behavior_change=False, evidence=[make_entry(
            'U1', behavior_changed=False, commands=[('mdlint README.md', 'exit 1', 'failed')],
        )])
        self.assertEqual(d.impl_verified(bad_docs), 'reconcile')
        ok_docs = make_impl_receipt(behavior_change=False, evidence=[make_entry(
            'U1', behavior_changed=False, commands=[('mdlint README.md', 'ok', 'passed')],
        )])
        self.assertEqual(d.impl_verified(ok_docs, reconcile=True), 'impl-verified')

        self.setUp()
        reviewed, _ = self._start_fix()
        d.git('checkout', '--', 'parser.py')
        Path('README.md').write_text('# Fix docs\n')
        bad_fix_docs = make_fix_receipt(behavior_change=False, verification_evidence=[make_entry(
            'U1', behavior_changed=False, commands=[('mdlint README.md', 'exit 1', 'failed')],
        )])
        with self.assertRaisesRegex(ValueError, 'passing commands_run'):
            d.check_fix(reviewed, bad_fix_docs)

    def test_v2r2_11_blocked_initial_implement_observations_reach_prompt_and_review(self):
        ctx = self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'partial impl')
        blocked = make_impl_receipt(
            status='blocked', skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', red='initial red failure on parse("")', commands=[('pytest -q', '1 failed', 'failed')])],
            blocker=dict(category='environment_unavailable', reason='timeout', questions=[],
                         unblock_condition=None, retryable=True),
            handoff=None,
        )
        with self.assertRaises(ValueError):
            d.impl_verified(blocked)
        sd.prepare_stage_resume(d, resume_from='implement')
        prompt = d.workflow_stage('implement')
        self.assertIn('initial red failure on parse', prompt)
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        ev = d.load('verification')['evidence']
        self.assertTrue(ev.get('observation_history'))
        self.assertLessEqual(len(ev['observation_history']), 2)
        self.assertIn('initial red failure on parse', ve.format_summary(ev))
        # Boundary: reset to base drops prior_observations.
        self.assertEqual(sb.scoped_inherited_observations(
            d, {'module': ctx['scope'], 'base': ctx['base'], 'target': 'implement',
                'head': d.head(), 'prior_observations': ev['observation_history']},
            ctx['scope'], ctx['base'], ctx['base'],
        ), [])

    def test_v2r2_12_prompts_and_docs_match_commands_run_status_schema(self):
        skill_root = Path(__file__).resolve().parent.parent
        yaml_text = (skill_root / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml').read_text(encoding='utf-8')
        cfg_text = (skill_root / 'references' / 'configuration.md').read_text(encoding='utf-8')
        self.assertNotIn('{command, outcome})', yaml_text)
        self.assertNotIn('[{command, outcome}]', yaml_text)
        self.assertNotIn('`{command, outcome}`', cfg_text)
        self.assertGreaterEqual(yaml_text.count('{command, outcome, status}'), 3)
        self.assertIn('`{command, outcome, status}`', cfg_text)



    def test_v2r3_1_passed_then_not_run_rejected_not_run_then_passed_accepted(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        # Negative: passed then not_run for the same command must be rejected at impl_verified!
        stale_pass = make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', '1 passed', 'passed'), ('pytest -q', 'skipped after edit', 'not_run')],
        )])
        self.assertEqual(d.impl_verified(stale_pass), 'reconcile')
        # Positive: not_run then passed for the same command is accepted!
        fresh_pass = make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', 'deferred', 'not_run'), ('pytest -q', '1 passed', 'passed')],
        )])
        self.assertEqual(d.impl_verified(fresh_pass, reconcile=True), 'impl-verified')

        # Same contract at check_fix.
        self.setUp()
        reviewed, _ = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        bad_fix = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', '1 passed', 'passed'), ('pytest -q', 'not re-run', 'not_run')],
        )])
        with self.assertRaisesRegex(ValueError, 'passing commands_run'):
            d.check_fix(reviewed, bad_fix)
        sd.prepare_stage_resume(d, resume_from='fix')
        good_fix = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', 'deferred', 'not_run'), ('pytest -q', '1 passed', 'passed')],
        )])
        self.assertEqual(d.check_fix(reviewed, good_fix), 'fixed regression')

    def test_v2r3_2_dirty_checkout_rejection_preserves_flagged_conflicts(self):
        ctx = self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        # Leave dirty tree when calling impl_verified with a proceeded-and-flagged conflict!
        Path('parser.py').write_text('x = 2\n')
        flagged = [dict(decision='cache policy', evidence='used in-memory', routing='proceeded-and-flagged')]
        with self.assertRaisesRegex(ValueError, 'clean tree'):
            d.impl_verified(make_impl_receipt(
                skills=['compound-engineering 1 (ce-work)'],
                evidence=[make_entry('U1', added=['test_parser.py'])],
                handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=flagged),
            ))
        self.assertEqual([c['decision'] for c in d.load('stage-blocker')['inherited_conflicts']], ['cache policy'])
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertIn('cache policy', d.workflow_stage('implement'))
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'commit dirty edit')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['cache policy'])
        self.assertEqual(d.simplify_route(), 'run')
        # Reset to base cleanly drops conflicts.
        self.assertEqual(sb.scoped_inherited_conflicts(
            d, {'module': ctx['scope'], 'base': ctx['base'], 'target': 'implement',
                'head': d.head(), 'inherited_conflicts': flagged},
            ctx['scope'], ctx['base'], ctx['base'],
        ), [])

    def test_v2r3_3_return_from_reconcile_to_implement_preserves_observations(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        # Initial impl carries an original red observation but fails completeness (no test file) -> impl-reconcile.
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', red='orig red error on parse', commands=[('pytest -q', 'failed', 'failed')])],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        # Reconcile attempt fails with a latest red observation -> recorded as latest_attempt.
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(
                skills=['compound-engineering 1 (ce-work)'],
                evidence=[make_entry('U1', red='latest red observation', commands=[('pytest -q', 'failed', 'failed')])],
                handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
            ), reconcile=True)
        # Return from impl-reconcile to implement -> BOTH original and latest observations reach prompt & verification!
        sd.prepare_stage_resume(d, resume_from='implement')
        prompt = d.workflow_stage('implement')
        self.assertIn('orig red error on parse', prompt)
        self.assertIn('latest red observation', prompt)
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        summary = ve.format_summary(d.load('verification')['evidence'])
        self.assertIn('orig red error on parse', summary)
        self.assertIn('latest red observation', summary)

    def test_v2r3_4_interrupted_reconcile_decision_blocker_protects_answer(self):
        for target in ('impl_reconcile', 'implement'):
            with self.subTest(target=target):
                self.setUp()
                self._ce_module()
                Path('parser.py').write_text('x = 1\n')
                d.git('add', 'parser.py')
                d.git('commit', '-qm', 'impl')
                self.assertEqual(d.impl_verified(make_impl_receipt(
                    skills=['compound-engineering 1 (ce-work)'],
                    handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
                )), 'reconcile')
                # Simulate interruption right after storing attempt_blocker on impl-reconcile (before stage-blocker written).
                rec = d.load('impl-reconcile')
                rec['attempt_blocker'] = dict(category='human_decision_required', reason='scope?', questions=['use local only?'])
                d.store('impl-reconcile', rec)
                d.file_for('stage-blocker').unlink(missing_ok=True)
                sd.prepare_stage_resume(d, resume_from=target, note='use local only')
                self.assertTrue(d.load('stage-resume').get('answers_decision'))
                # Technical refresh must NOT overwrite the answered decision!
                sd.prepare_stage_resume(d, resume_from=target, note='quota restored')
                cp = d.load('stage-resume')
                self.assertIn('use local only', cp['note'])
                self.assertIn('quota restored', cp['supplemental_note'])

        # Control: interrupted non-decision technical attempt_blocker stays replaceable.
        self.setUp()
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        rec = d.load('impl-reconcile')
        rec['attempt_blocker'] = dict(category='environment_unavailable', reason='timeout', questions=[])
        d.store('impl-reconcile', rec)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='tech 1')
        self.assertFalse(d.load('stage-resume').get('answers_decision'))
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='tech 2')
        self.assertEqual(d.load('stage-resume')['note'], 'tech 2')

    def test_v2r3_5_interrupted_impl_publication_keeps_decisions_and_observations(self):
        for resume_mode in ('impl_verified', 'implement'):
            with self.subTest(resume_mode=resume_mode):
                self.setUp()
                self._ce_module()
                Path('parser.py').write_text('x = 1\n')
                d.git('add', 'parser.py')
                d.git('commit', '-qm', 'impl')
                blocked = make_impl_receipt(
                    status='blocked', skills=['compound-engineering 1 (ce-work)'],
                    evidence=[make_entry('U1', red='preserved red obs', commands=[('pytest -q', 'failed', 'failed')])],
                    blocker=dict(category='human_decision_required', reason='api?', questions=['sync?'],
                                 unblock_condition=None, retryable=False),
                    handoff=None,
                )
                with self.assertRaises(ValueError):
                    d.impl_verified(blocked)
                sd.prepare_stage_resume(d, resume_from='implement', note='keep sync API')
                Path('test_parser.py').write_text('assert True\n')
                d.git('add', 'test_parser.py')
                d.git('commit', '-qm', 'finish')
                good = make_impl_receipt(
                    skills=['compound-engineering 1 (ce-work)'],
                    evidence=[make_entry('U1', added=['test_parser.py'])],
                    handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
                )
                real_store = d.store

                def crash_on_impl_verified(key, value):
                    if key == 'impl-verified':
                        raise KeyboardInterrupt('crash before impl-verified')
                    return real_store(key, value)

                with patch.object(d, 'store', side_effect=crash_on_impl_verified), self.assertRaises(KeyboardInterrupt):
                    d.impl_verified(good)
                self.assertFalse(d.file_for('impl-verified').exists())
                if resume_mode == 'impl_verified':
                    sd.prepare_stage_resume(d, resume_from='impl_verified')
                    self.assertIn('preserved red obs', ve.format_summary(d.load('verification')['evidence']))
                else:
                    sd.prepare_stage_resume(d, resume_from='implement')
                    cp = d.load('stage-resume')
                    self.assertTrue(cp.get('answers_decision'))
                    self.assertIn('keep sync API', cp['note'])
                    self.assertIn('preserved red obs', d.workflow_stage('implement'))

    def test_v2r3_6_dirty_at_base_blocked_observations_and_clean_reset(self):
        self._ce_module()
        # Dirty work at base (not committed yet) + blocked receipt with red observation and flagged conflict.
        Path('parser.py').write_text('x = 1\n')
        blocked = make_impl_receipt(
            status='blocked', skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', red='uncommitted dirty red obs', commands=[('pytest -q', 'failed', 'failed')])],
            blocker=dict(category='environment_unavailable', reason='timeout', questions=[],
                         unblock_condition=None, retryable=True),
            handoff=dict(
                simplified_through=None, proof_tests=[],
                settled_decision_conflicts=[dict(decision='dirty flag', evidence='kept', routing='proceeded-and-flagged')],
            ),
        )
        with self.assertRaises(ValueError):
            d.impl_verified(blocked)
        self.assertTrue(d.load('stage-blocker').get('prior_observations'))
        self.assertTrue(d.load('stage-blocker').get('inherited_conflicts'))
        # Resuming while dirty work is preserved keeps both in prompt and final verification!
        sd.prepare_stage_resume(d, resume_from='implement')
        prompt = d.workflow_stage('implement')
        self.assertIn('uncommitted dirty red obs', prompt)
        self.assertIn('dirty flag', prompt)
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'commit dirty work')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertIn('uncommitted dirty red obs', ve.format_summary(d.load('verification')['evidence']))
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['dirty flag'])

        # Negative boundary: clean reset at base drops dirty-at-base observations & conflicts!
        self.setUp()
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        with self.assertRaises(ValueError):
            d.impl_verified(blocked)
        Path('parser.py').unlink()
        sd.prepare_stage_resume(d, resume_from='implement')
        cp = d.load('stage-resume')
        self.assertNotIn('prior_observations', cp)
        self.assertNotIn('inherited_conflicts', cp)

    def test_v2r3_7_whitespace_only_tests_rejected_as_proof(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_blank.py').write_text('\n')
        Path('test_real.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_blank.py', 'test_real.py')
        d.git('commit', '-qm', 'impl')
        # Negative: whitespace-only test rejected as added proof!
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_blank.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_blank.py'], settled_decision_conflicts=[]),
        )), 'reconcile')
        # Positive: real test passes, and whitespace-only test is also stripped from handoff proof_tests!
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_real.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_blank.py', 'test_real.py'], settled_decision_conflicts=[]),
        ), reconcile=True), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_real.py'])
        # Negative: whitespace-only reused test also rejected at check_fix!
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        reviewed = d.begin('code')
        d.review_action(reviewed, self.report(findings=['fix']))
        Path('parser.py').write_text('x = 2\n')
        with self.assertRaisesRegex(ValueError, 'empty test'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry('U1', reused=['test_blank.py'])]))

    def test_v2r3_8_summary_preserves_chronological_transitions_and_latest_on_truncation(self):
        # pass -> fail -> pass must show final [passed], not drop the second pass!
        ev1 = {'behavior_change': True, 'has_code_diff': True, 'entries': [make_entry(
            'U1', added=['test_parser.py'],
            commands=[
                ('pytest -q', 'ok', 'passed'),
                ('pytest -q', 'err', 'failed'),
                ('pytest -q', 'ok', 'passed'),
            ],
        )]}
        s1 = ve.format_summary(ev1)
        self.assertIn('pytest -q [passed] => ok, pytest -q [failed] => err, pytest -q [passed] => ok', s1)
        # Consecutive identical entries collapse cleanly.
        ev2 = {'behavior_change': True, 'has_code_diff': True, 'entries': [make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', 'ok', 'passed'), ('pytest -q', 'ok', 'passed')],
        )]}
        self.assertEqual(ve.format_summary(ev2).count('pytest -q [passed] => ok'), 1)
        # Truncation with >3 entries preserves the latest result of a displayed command!
        ev3 = {'behavior_change': True, 'has_code_diff': True, 'entries': [make_entry(
            'U1', added=['test_parser.py'],
            commands=[
                ('pytest -q', 'ok', 'passed'),
                ('pytest -q', 'err', 'failed'),
                ('ruff check', 'ok', 'passed'),
                ('pytest -q', 'ok2', 'passed'),
            ],
        )]}
        s3 = ve.format_summary(ev3)
        self.assertTrue(s3.endswith('pytest -q [passed] => ok2') or 'pytest -q [passed] => ok2' in s3)

    def test_v2r3_9_plain_restart_before_fix_edit_routes_to_fix(self):
        reviewed, _ = self._start_fix()
        d.git('checkout', '--', 'parser.py')
        self.assertFalse(d.dirty())
        self.assertFalse(d.file_for('stage-resume').exists())
        # Plain restart (no resume-stage) routes to fix instead of discarding findings!
        self.assertEqual(d.code_route(), 'fix')
        self.assertTrue(d.file_for('fix-receipt').exists())
        # Explicit resume-stage --from review still clears fix-receipt and routes to review.
        sd.prepare_stage_resume(d, resume_from='review')
        self.assertFalse(d.file_for('fix-receipt').exists())
        self.assertEqual(d.code_route(), 'review')

    def test_v2r3_10_resuming_after_accepted_check_fix_preserves_prior_observations(self):
        reviewed, report = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        first_receipt = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], red='first accepted red observation',
        )])
        self.assertEqual(d.check_fix(reviewed, first_receipt), 'fixed regression')
        # Interrupted before finish -> resumed fix prompt must reference prior fix-evidence observations!
        sd.prepare_stage_resume(d, resume_from='fix')
        prompt = d.workflow_stage('fix')
        self.assertIn('execute-plan-fix-evidence.json', prompt)
        # Replacing with a second receipt that omits red observation still carries the first observation into verification!
        second_receipt = make_fix_receipt(verification_evidence=[make_entry('U1', added=['test_parser.py'])])
        ev_text = d.check_fix(reviewed, second_receipt)
        self.assertEqual(d.finish('code', reviewed, report, ev_text), 'again')
        self.assertIn('first accepted red observation', ve.format_summary(d.load('verification')['evidence']))



    def test_v2r4_1_merge_evidence_preserves_pass_fail_pass_chronology(self):
        # Pass -> fail -> pass through real check_fix + finish rounds must preserve final pass!
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('pytest -q', 'ok', 'passed')])],
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        # Round 1: same passing entry -> adjacent duplicate collapsed cleanly!
        r1 = d.begin('code')
        rep1 = self.report(findings=['round 1'])
        d.review_action(r1, rep1)
        Path('parser.py').write_text('x = 2\n')
        ev1 = d.check_fix(r1, make_fix_receipt(verification_evidence=[
            make_entry('U1', reused=['test_parser.py'], commands=[('pytest -q', 'ok', 'passed')]),
        ]))
        self.assertEqual(d.finish('code', r1, rep1, ev1), 'again')
        # Round 2: failing + passing command -> distinct entry appended.
        r2 = d.begin('code')
        rep2 = self.report(findings=['round 2'])
        d.review_action(r2, rep2)
        Path('parser.py').write_text('x = 3\n')
        ev2 = d.check_fix(r2, make_fix_receipt(verification_evidence=[
            make_entry('U1', reused=['test_parser.py'], commands=[
                ('pytest -q', 'err', 'failed'), ('pytest -q -k smoke', 'ok', 'passed'),
            ]),
        ]))
        self.assertEqual(d.finish('code', r2, rep2, ev2), 'again')
        # Round 3: identical passing entry as Round 1 -> MUST NOT be dropped by global dedup!
        r3 = d.begin('code')
        rep3 = self.report(findings=['round 3'])
        d.review_action(r3, rep3)
        Path('parser.py').write_text('x = 4\n')
        ev3 = d.check_fix(r3, make_fix_receipt(verification_evidence=[
            make_entry('U1', reused=['test_parser.py'], commands=[('pytest -q', 'ok', 'passed')]),
        ]))
        self.assertEqual(d.finish('code', r3, rep3, ev3), 'again')
        merged = d.load('verification')['evidence']
        self.assertEqual(merged['entries'][-1]['commands_run'], [
            {'command': 'pytest -q', 'outcome': 'ok', 'status': 'passed'},
        ])
        self.assertTrue(ve.matches_receipt(merged, d.load('impl-handoff')['pending_receipt']))
        # Control: consecutive identical entries still collapse cleanly.
        m_dup = ve.merge_evidence(merged, {'behavior_change': True, 'has_code_diff': True,
                                           'entries': [{k: v for k, v in merged['entries'][-1].items() if k != 'has_code_diff'}]})
        self.assertEqual(len(m_dup['entries']), len(merged['entries']))

    def test_v2r4_2_unlocked_fix_observations_survive_retries_and_switch(self):
        import provider_inspect as pi_mod

        for mode in ('truncated', 'env_blocker', 'empty_evidence'):
            with self.subTest(mode=mode):
                self.setUp()
                reviewed, report = self._start_fix()
                Path('test_parser.py').write_text('assert True\n')
                first = make_fix_receipt(verification_evidence=[make_entry(
                    'U1', added=['test_parser.py'], red='RED_FIRST_OBS',
                )])
                self.assertEqual(d.check_fix(reviewed, first), 'fixed regression')
                sd.prepare_stage_resume(d, resume_from='fix')
                if mode == 'truncated':
                    with self.assertRaises(ValueError):
                        d.check_fix(reviewed, 'truncated non-json')
                elif mode == 'env_blocker':
                    with self.assertRaises(ValueError):
                        d.check_fix(reviewed, make_fix_receipt(
                            complete=False, evidence='', verification_evidence=[],
                            blocker=dict(category='environment_unavailable', reason='quota',
                                         questions=[], unblock_condition=None, retryable=True),
                        ))
                else:
                    with self.assertRaises(ValueError):
                        d.check_fix(reviewed, make_fix_receipt(verification_evidence=[]))
                sd.prepare_stage_resume(d, resume_from='fix')
                second = make_fix_receipt(verification_evidence=[make_entry('U1', added=['test_parser.py'])])
                ev_text = d.check_fix(reviewed, second)
                self.assertEqual(d.finish('code', reviewed, report, ev_text), 'again')
                summary = ve.format_summary(d.load('verification')['evidence'])
                self.assertIn('RED_FIRST_OBS', summary)

        # Provider switch export transfers accepted unlocked fix observations without transferring commit authorization.
        self.setUp()
        reviewed, _ = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        first = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], red='RED_SWITCH_OBS',
        )])
        self.assertEqual(d.check_fix(reviewed, first), 'fixed regression')
        # Unchanged replay must NOT present current receipt as its own history!
        self.assertEqual(d.check_fix(reviewed, first), 'fixed regression')
        self.assertEqual(d.load('fix-evidence')['observation_history'], [])
        # Switch export preserves accepted observations on preserved_fix_receipt (without candidate_tree/commit auth).
        ctx = d.load('scope')
        obs = sd.observe_git_state(d, base=ctx['base'])
        preserved, _ = pi_mod._preserve_fix_stage_state(
            d, obs, None, None, ctx,
            review_route={'provider': 'pi', 'model': 'm1', 'effort': 'high'},
            review_peer_eligibility={}, review_was_switched=False,
        )
        self.assertEqual(preserved['prior_verification_evidence'][0]['red_or_characterization'], 'RED_SWITCH_OBS')
        self.assertNotIn('candidate_tree', preserved)

    def test_v2r4_3_reconcile_replay_preserves_prior_history_without_self(self):
        def setup_reconcile():
            self.setUp()
            self._ce_module()
            Path('parser.py').write_text('x = 1\n')
            d.git('add', 'parser.py')
            d.git('commit', '-qm', 'impl')
            self.assertEqual(d.impl_verified(make_impl_receipt(
                skills=['compound-engineering 1 (ce-work)'],
                evidence=[make_entry('U1', red='RED_ORIG', commands=[('pytest -q', 'fail', 'failed')])],
                handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
            )), 'reconcile')
            with self.assertRaises(ValueError):
                d.impl_verified(make_impl_receipt(
                    skills=['compound-engineering 1 (ce-work)'],
                    evidence=[make_entry('U1', red='RED_LATEST', commands=[('pytest -q', 'fail', 'failed')])],
                    handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
                ), reconcile=True)
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
            Path('test_parser.py').write_text('assert True\n')
            d.git('add', 'test_parser.py')
            d.git('commit', '-qm', 'add test')
            return make_impl_receipt(
                skills=['compound-engineering 1 (ce-work)'],
                evidence=[make_entry('U1', added=['test_parser.py'], red='GREEN_CUR')],
                handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
            )

        # Uninterrupted control.
        good = setup_reconcile()
        self.assertEqual(d.impl_verified(good, reconcile=True), 'impl-verified')
        control_history = d.load('verification')['evidence']['observation_history']
        self.assertEqual([h[0]['red_or_characterization'] for h in control_history], ['RED_ORIG', 'RED_LATEST'])

        # Interrupted before impl-verified, then default resume replay -> MUST match uninterrupted history!
        good = setup_reconcile()
        real_store = d.store

        def crash_before_impl_verified(key, value):
            if key == 'impl-verified':
                raise KeyboardInterrupt('crash before impl-verified')
            return real_store(key, value)

        with patch.object(d, 'store', side_effect=crash_before_impl_verified), self.assertRaises(KeyboardInterrupt):
            d.impl_verified(good, reconcile=True)
        sd.prepare_stage_resume(d)
        replay_history = d.load('verification')['evidence']['observation_history']
        self.assertEqual(replay_history, control_history)

    def test_v2r4_4_cli_record_stage_failure_preserves_flagged_conflicts(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        flagged = [dict(decision='cli-conflict', evidence='kept', routing='proceeded-and-flagged')]
        blocked = make_impl_receipt(
            status='blocked', skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            blocker=dict(category='environment_unavailable', reason='timeout', questions=[],
                         unblock_condition=None, retryable=True),
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=flagged),
        )
        proc = subprocess.run(
            [sys.executable, str(Path(d.__file__).resolve()), 'record-stage-failure',
             'modules.implement', '--category', 'environment_unavailable',
             '--reason', 'timeout', '--stdin-receipt'],
            input=json.dumps(blocked), text=True, capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual([c['decision'] for c in d.load('stage-blocker')['inherited_conflicts']], ['cli-conflict'])
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['cli-conflict'])
        self.assertEqual(d.simplify_route(), 'run')

    def test_v2r4_5_git_outage_preserves_known_head_and_fails_closed_when_unknown(self):
        ctx = self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        impl_sha = d.head()
        flagged = [dict(decision='outage-flag', evidence='kept', routing='proceeded-and-flagged')]
        blocked = make_impl_receipt(
            status='blocked', skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', red='OUTAGE_OBS', added=['test_parser.py'])],
            blocker=dict(category='environment_unavailable', reason='timeout', questions=[],
                         unblock_condition=None, retryable=True),
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=flagged),
        )
        # Injected OSError during blocker persistence at impl_verified: gate passes known rev -> preserved!
        with patch.object(sb, 'observe_git_state', side_effect=OSError('transient git outage')):
            with self.assertRaises(ValueError):
                d.impl_verified(blocked)
        self.assertEqual(d.load('stage-blocker')['observed_git']['head'], impl_sha)
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual([c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']], ['outage-flag'])
        self.assertIn('OUTAGE_OBS', ve.format_summary(d.load('verification')['evidence']))
        self.assertEqual(d.simplify_route(), 'run')

        # Negative: if head truly was 'unknown' AND blocker holds audit data, resume fails closed rather than dropping!
        self.setUp()
        ctx = self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        with patch.object(sb, 'observe_git_state', side_effect=OSError('cli outage')):
            sb.record_stage_blocker(
                d, stage='modules.implement', module=ctx['scope'], base=ctx['base'],
                category='environment_unavailable', reason='cli outage', raw_receipt=blocked,
            )
        self.assertEqual(d.load('stage-blocker')['observed_git']['head'], 'unknown')
        with self.assertRaisesRegex(ValueError, 'head=unknown'):
            sd.prepare_stage_resume(d, resume_from='implement')

    def test_v2r4_6_reconcile_production_edit_rejection_preserves_latest_observations(self):
        self._ce_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', red='RED_ORIG', commands=[('pytest -q', 'fail', 'failed')])],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        # Reconciler improperly edits production code AND reports RED_RECON observation.
        Path('parser.py').write_text('x = 2\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'bad prod edit')
        with self.assertRaisesRegex(ValueError, 'non-test|reconciliation'):
            d.impl_verified(make_impl_receipt(
                skills=['compound-engineering 1 (ce-work)'],
                evidence=[make_entry('U1', red='RED_RECON', commands=[('pytest -q', 'fail', 'failed')])],
                handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
            ), reconcile=True)
        # Prescribed recovery: --from implement preserves BOTH RED_ORIG and RED_RECON!
        sd.prepare_stage_resume(d, resume_from='implement')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['compound-engineering 1 (ce-work)'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        summary = ve.format_summary(d.load('verification')['evidence'])
        self.assertIn('RED_ORIG', summary)
        self.assertIn('RED_RECON', summary)

    def test_v2r4_7_interrupted_reconcile_publication_preserves_human_decision(self):
        for target in ('impl_reconcile', 'implement'):
            with self.subTest(target=target):
                self.setUp()
                self._ce_module()
                Path('parser.py').write_text('x = 1\n')
                d.git('add', 'parser.py')
                d.git('commit', '-qm', 'impl')
                self.assertEqual(d.impl_verified(make_impl_receipt(
                    skills=['compound-engineering 1 (ce-work)'],
                    handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
                )), 'reconcile')
                with self.assertRaises(ValueError):
                    d.impl_verified(make_impl_receipt(
                        status='blocked', skills=['compound-engineering 1 (ce-work)'],
                        blocker=dict(category='human_decision_required', reason='sync?', questions=['keep sync?'],
                                     unblock_condition=None, retryable=False),
                        handoff=None,
                    ), reconcile=True)
                sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='KEEP_SYNC')
                Path('test_parser.py').write_text('assert True\n')
                d.git('add', 'test_parser.py')
                d.git('commit', '-qm', 'add test')
                good = make_impl_receipt(
                    skills=['compound-engineering 1 (ce-work)'],
                    evidence=[make_entry('U1', added=['test_parser.py'])],
                    handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
                )
                real_store = d.store

                def crash_before_impl_verified(key, value):
                    if key == 'impl-verified':
                        raise KeyboardInterrupt('crash before impl-verified')
                    return real_store(key, value)

                with patch.object(d, 'store', side_effect=crash_before_impl_verified), self.assertRaises(KeyboardInterrupt):
                    d.impl_verified(good, reconcile=True)
                self.assertFalse(d.file_for('stage-resume').exists())
                sd.prepare_stage_resume(d, resume_from=target)
                cp = d.load('stage-resume')
                self.assertTrue(cp.get('answers_decision'))
                self.assertIn('KEEP_SYNC', cp['note'])
                prompt = d.workflow_stage(target)
                self.assertEqual(prompt.count('KEEP_SYNC'), 1)

    def test_v2r4_8_rework_fix_human_decision_protected_from_technical_note(self):
        reviewed, _ = self._start_fix()
        Path('test_parser.py').write_text('assert True\n')
        # Force evidence-only lock with verification_failed so --rework-fix is authorized.
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[]))
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.check_fix(reviewed, make_fix_receipt(
            verification_evidence=[make_entry('U1', added=['test_parser.py'])],
        )), 'fixed regression')
        # Simulate driver verification failure on locked candidate to authorize --rework-fix.
        fe = d.load('fix-evidence')
        sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', base=d.load('scope')['base'],
            category='verification_failed', reason='check failed', failed_fix_digest=fe['worktree_digest'],
        )
        sd.prepare_stage_resume(d, resume_from='fix', rework_by='human-op', note='KEEP_PUBLIC_API')
        self.assertTrue(d.load('stage-resume').get('answers_decision'))
        # Accept check_fix (retiring rework_by), then issue a technical resume note on same HEAD -> MUST NOT overwrite!
        self.assertEqual(d.check_fix(reviewed, make_fix_receipt(
            verification_evidence=[make_entry('U1', added=['test_parser.py'])],
        )), 'fixed regression')
        sd.prepare_stage_resume(d, resume_from='fix', note='Quota restored')
        cp = d.load('stage-resume')
        self.assertTrue(cp.get('answers_decision'))
        self.assertEqual(cp['note'], 'KEEP_PUBLIC_API')
        self.assertIn('Quota restored', cp.get('supplemental_note', ''))

        # Control: ordinary technical resume note without rework/decision stays replaceable.
        self.setUp()
        self._start_fix()
        sd.prepare_stage_resume(d, resume_from='fix', note='Tech 1')
        self.assertFalse(d.load('stage-resume').get('answers_decision'))
        sd.prepare_stage_resume(d, resume_from='fix', note='Tech 2')
        self.assertEqual(d.load('stage-resume')['note'], 'Tech 2')

    def test_v2r4_9_from_review_refuses_to_discard_fix_human_decision(self):
        reviewed, _ = self._start_fix()
        # Clean tree + human_decision_required blocker at fix_code -> --from review MUST fail!
        d.git('checkout', '--', 'parser.py')
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt(
                complete=False, evidence='', verification_evidence=[],
                blocker=dict(category='human_decision_required', reason='v1 or v2?',
                             questions=['keep v1?'], unblock_condition=None, retryable=False),
            ))
        with self.assertRaisesRegex(ValueError, 'human fix decision|resume-stage --from fix'):
            sd.prepare_stage_resume(d, resume_from='review', note='KEEP_V1')
        # Even after answering via --from fix --note KEEP_V1, --from review MUST still refuse to discard it!
        sd.prepare_stage_resume(d, resume_from='fix', note='KEEP_V1')
        with self.assertRaisesRegex(ValueError, 'human fix decision|resume-stage --from fix'):
            sd.prepare_stage_resume(d, resume_from='review')

        # Control: clean tree with NO human decision still allows --from review.
        self.setUp()
        self._start_fix()
        d.git('checkout', '--', 'parser.py')
        res = sd.prepare_stage_resume(d, resume_from='review')
        self.assertEqual(res['resume_from'], 'modules.review_code')

    def test_v2r4_10_command_spacing_normalization_for_latest_status(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        # Negative: pass then fail with extra unquoted spacing -> rejected!
        self.assertEqual(d.impl_verified(make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[('pytest -q', 'ok', 'passed'), ('pytest   -q', 'err', 'failed')],
        )])), 'reconcile')
        # Positive: distinct quoted spacing remains distinct commands!
        self.assertEqual(d.impl_verified(make_impl_receipt(evidence=[make_entry(
            'U1', added=['test_parser.py'],
            commands=[("pytest -k 'a  b'", 'ok', 'passed'), ("pytest -k 'a b'", 'err', 'failed')],
        )]), reconcile=True), 'impl-verified')

    def test_v2r4_11_formatting_only_text_rejected_for_command_outcome_and_exemption(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl')
        # Formatting-only backticks for command/outcome/exception_reason must fail!
        self.assertEqual(d.impl_verified(make_impl_receipt(
            behavior_change=False,
            evidence=[make_entry('U1', behavior_changed=False, commands=[('```', '```', 'passed')],
                                 exception='```')],
        )), 'reconcile')
        # Backtick-wrapped vague command must also fail!
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(
                evidence=[make_entry('U1', added=['test_parser.py'], commands=[('`tested`', 'ok', 'passed')])],
            ), reconcile=True)
        # Positive: real visible command & outcome accepted!
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('pytest -q', '1 passed', 'passed')])],
        ), reconcile=True), 'impl-verified')

    def test_v2r4_12_check_fix_classifies_candidate_tree_not_disk_encoding(self):
        self._start_module()
        # Configure working-tree-encoding=UTF-16 for *.txt so disk bytes start with UTF-16 BOM, not b'#!'.
        Path('.gitattributes').write_text('*.txt working-tree-encoding=UTF-16\n')
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', '.gitattributes', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl with gitattributes')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'])],
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        reviewed = d.begin('code')
        d.review_action(reviewed, self.report(findings=['fix']))
        # Write UTF-16 encoded shell script on disk; Git converts candidate tree blob to UTF-8 starting with #!/bin/sh!
        Path('setup.txt').write_bytes('#!/bin/sh\necho hi\n'.encode('utf-16'))
        with self.assertRaisesRegex(ValueError, 'verification_evidence|exception_reason'):
            d.check_fix(reviewed, make_fix_receipt(behavior_change=False, verification_evidence=[]))
        # Positive control: UTF-16 plain documentation (no shebang) allowed with behavior_change=False!
        self.setUp()
        self._start_module()
        Path('.gitattributes').write_text('*.txt working-tree-encoding=UTF-16\n')
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', '.gitattributes', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl with gitattributes')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'])],
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        reviewed = d.begin('code')
        d.review_action(reviewed, self.report(findings=['fix']))
        Path('setup.txt').write_bytes('plain documentation note\n'.encode('utf-16'))
        self.assertEqual(d.check_fix(reviewed, make_fix_receipt(
            behavior_change=False, verification_evidence=[],
        )), 'fixed regression')


if __name__ == '__main__':
    unittest.main()
