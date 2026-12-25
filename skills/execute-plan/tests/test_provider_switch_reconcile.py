"""Provider-switch tests for active impl-reconcile checkpoint carry-over and fail-closed guards."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from provider_switch_fixture import (
    ProviderSwitchTestBase,
    ROOT_RUN,
    SWITCH_CHILD_RUN,
    _agy_ready_adapter,
    ps,
)
from verification_fixture import d, make_entry, make_fix_receipt, make_impl_receipt
import stage_diagnostics as sd


class ReconcileProviderSwitchTest(ProviderSwitchTestBase):
    def test_dirty_fix_switch_retains_evidence_lock(self):
        env = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.review_code.fix_code', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env):
            d.select()
            path = Path('work.py')
            path.write_text('VALUE = 1\n')
            d.git('add', str(path))
            d.git('commit', '-qm', 'implement U1')
            d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
            reviewed = d.begin('code')
            report = d.review_receipt('code', reviewed, self._report(findings=['fix work.py']))
            d.review_action(reviewed, report)
            path.write_text('VALUE = 2\n')
            observation = make_entry(added=['wrong_path.py'], red='expected 2, got 1')
            with self.assertRaisesRegex(ValueError, 'missing_input'):
                d.check_fix(reviewed, make_fix_receipt(verification_evidence=[observation]))
            snapshot = d.load('fix-receipt')['non_test_snapshot']
            sd.prepare_stage_resume(d, resume_from='fix')
            saved = d.load('fix-receipt')
            d.file_for('fix-receipt').unlink()
            d.git('restore', str(path))
            with self.assertRaisesRegex(ValueError, 'evidence-only'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            path.write_text('VALUE = 2\n')
            d.store('fix-receipt', saved)
        _, result, child, runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        with patch.dict(os.environ, env, ARTIFACTS_DIR=str(child), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', runtime):
            self.assertEqual(d.load('fix-receipt')['non_test_snapshot'], snapshot)
            prompt = d.workflow_stage('fix')
            self.assertIn('Evidence-only recovery', prompt)
            self.assertIn('prior_verification_evidence', prompt)
            self.assertEqual(d.load('fix-receipt')['prior_verification_evidence'], [observation])
            Path('test_work.py').write_text('import work\nassert work.VALUE == 2\n')
            receipt = make_fix_receipt(verification_evidence=[make_entry(added=['test_work.py'])])
            path.write_text('VALUE = 3\n')
            with self.assertRaisesRegex(ValueError, 'changed non-test files'):
                d.check_fix(reviewed, receipt)
            path.write_text('VALUE = 2\n')
            self.assertEqual(d.check_fix(reviewed, receipt), receipt['evidence'])

    def test_switch_preserves_impl_reconcile_and_resumes_directly(self):
        env = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.impl_reconcile', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env):
            ctx = d.select()
            base = ctx['base']
            Path('work.py').write_text('VALUE = 1\n')
            d.git('add', 'work.py')
            d.git('commit', '-qm', 'implement U1')
            handoff = {'simplified_through': None, 'proof_tests': [], 'settled_decision_conflicts': []}
            self.assertEqual(d.impl_verified(make_impl_receipt(
                behavior_change=True, verification='ok', evidence=[], handoff=handoff,
            )), 'reconcile')
            self.assertTrue(d.file_for('impl-reconcile').exists())
            # Unresumed stage-blocker on modules.impl_reconcile blocks switch until resume-stage clears it.
            sd.record_stage_blocker(
                d, stage='modules.impl_reconcile', module=ctx['scope'],
                category='environment_unavailable', reason='quota exhausted',
                base=base,
            )
            with self.assertRaisesRegex(ValueError, 'blocked module; inspect stage-status'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='switch provider after quota')

        preview = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )[0]
        self.assertEqual(preview['resume_plan']['first_unfinished_stage'], 'modules.impl_reconcile')
        self.assertEqual(preview['resume_plan']['resume_mode'], 'switch_module_implement')
        self.assertIn('implement', preview['resume_plan']['required_stages'])

        _, result, child, runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        self.assertEqual(
            json.loads((child / 'execute-plan-impl-reconcile.json').read_text()),
            json.loads((self.parent_artifacts / 'execute-plan-impl-reconcile.json').read_text()),
        )
        with patch.dict(os.environ, env, ARTIFACTS_DIR=str(child), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', runtime):
            self.assertEqual(d.implementation_route(), 'reconcile')
            self.assertIn('Evidence-only reconciliation', d.workflow_stage('impl_reconcile'))
            Path('test_work.py').write_text('import work\nassert work.VALUE == 1\n')
            d.git('add', 'test_work.py')
            d.git('commit', '-qm', 'append reconcile test in switched child')
            self.assertEqual(d.impl_verified(make_impl_receipt(
                behavior_change=True,
                verification='python3 test_work.py passed',
                evidence=[make_entry('U1', added=['test_work.py'], commands=[('python3 test_work.py', 'exit 0')])],
                handoff=handoff,
            ), reconcile=True), 'impl-verified')
            self.assertFalse(d.file_for('impl-reconcile').exists())
            self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_work.py'])

    def test_switch_without_stage_resume_carries_appended_reconcile_commit_and_reruns_verify(self):
        env = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.impl_reconcile', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env):
            d.select()
            Path('work.py').write_text('VALUE = 1\n')
            d.git('add', 'work.py')
            d.git('commit', '-qm', 'implement U1')
            handoff = {'simplified_through': None, 'proof_tests': [], 'settled_decision_conflicts': []}
            self.assertEqual(d.impl_verified(make_impl_receipt(
                behavior_change=True, verification='ok', evidence=[], handoff=handoff,
            )), 'reconcile')
            # Interrupted reconcile already appended a valid test commit (head > prior_head) with no stage-resume!
            Path('test_work.py').write_text('import work\nassert work.VALUE == 1\n')
            d.git('add', 'test_work.py')
            d.git('commit', '-qm', 'append test before quota exhaustion')
            self.assertFalse(d.file_for('stage-resume').exists())

        _, result, child, runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        with patch.dict(os.environ, env, ARTIFACTS_DIR=str(child), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', runtime), \
                patch.object(d, 'verify', wraps=d.verify) as verify_mock:
            self.assertEqual(d.implementation_route(), 'reconcile')
            self.assertEqual(d.impl_verified(make_impl_receipt(
                behavior_change=True,
                verification='python3 test_work.py passed',
                evidence=[make_entry('U1', added=['test_work.py'], commands=[('python3 test_work.py', 'exit 0')])],
                handoff=handoff,
            ), reconcile=True), 'impl-verified')
            # Because HEAD > prior_head, [[verify]] MUST re-run in the switched child!
            self.assertEqual(verify_mock.call_count, 1)

    def test_switch_rejects_pending_reconcile_blocker_ancestry_and_dirty_checkout(self):
        import provider_inspect as pi

        env = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.impl_reconcile', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env):
            ctx = d.select()
            base = ctx['base']
            Path('work.py').write_text('VALUE = 1\n')
            d.git('add', 'work.py')
            d.git('commit', '-qm', 'implement U1')
            head = d.head()
            handoff = dict(proof_tests=[], settled_decision_conflicts=[], simplified_through=None)
            self.assertEqual(d.impl_verified(make_impl_receipt(handoff=handoff)), 'reconcile')
            original = d.load('impl-reconcile')
            sd.prepare_stage_resume(d, resume_from='implement', note='return to implementation')
            d.store('impl-reconcile', original)  # interrupted after stage-resume publication
            with self.assertRaisesRegex(ValueError, 'resume-stage --from implement'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.file_for('stage-resume').unlink()
            d.store('impl-reconcile', {**original, 'prior_handoff': {**original['prior_handoff'], 'impl_head': base}})
            with self.assertRaisesRegex(ValueError, 'checkpoint'):
                pi.read_reconcile_evidence(d, self.parent_artifacts, ctx['scope'], base, head)
            d.store('impl-reconcile', {
                **original,
                'pending_head': head,
                'pending_receipt': {'status': 'complete', 'not_published': True, 'blocker': None},
            })
            with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
                pi.read_reconcile_evidence(d, self.parent_artifacts, ctx['scope'], base, head)

            for partial in ({'pending_head': None}, {'pending_receipt': None},
                            {'pending_head': head}, {'pending_receipt': {}},
                            {'pending_head': None, 'pending_receipt': None}):
                d.store('impl-reconcile', {**original, **partial})
                with self.subTest(partial=partial):
                    self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
                    with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
                        d.implementation_route()
                    with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
                        pi.read_reconcile_evidence(d, self.parent_artifacts, ctx['scope'], base, head)
            # Non-retryable missing_input blocker on modules.impl_reconcile blocks provider switch.
            d.store('impl-reconcile', original)
            sd.record_stage_blocker(
                d, stage='modules.impl_reconcile', module=ctx['scope'],
                category='missing_input', reason='verification_evidence incomplete',
                base=base,
            )
            with self.assertRaisesRegex(ValueError, 'blocked module; inspect stage-status'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.file_for('stage-blocker').unlink()

            # Without pending fields or blocker, dirty checkout still blocks provider switch!
            Path('work.py').write_text('VALUE = 2\n')
            with self.assertRaisesRegex(ValueError, 'dirty or uncertain module checkout'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.git('checkout', '--', 'work.py')

            # Appending a non-test code commit ahead of prior_head during impl_reconcile blocks provider switch!
            Path('work.py').write_text('VALUE = 2\n')
            d.git('add', 'work.py')
            d.git('commit', '-qm', 'unverified prod rewrite during reconcile')
            with self.assertRaisesRegex(ValueError, r'outside.*work.py.*unrecognized test'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.git('reset', '--hard', head)

            # Amending prior_head breaks ancestry and is rejected by ps.inspect_switch via read_reconcile_evidence!
            Path('work.py').write_text('VALUE = 3\n')
            d.git('add', 'work.py')
            d.git('commit', '--amend', '-qm', 'rewritten U1')
            with self.assertRaisesRegex(ValueError, 'not a descendant'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )

    def test_switch_fix_guardrails_blockers_decisions_and_rework(self):
        env = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.fix_code', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env):
            ctx = d.select()
            base = ctx['base']
            Path('work.py').write_text('VALUE = 1\n')
            Path('test_work.py').write_text('import work\nassert work.VALUE == 1\n')
            d.git('add', 'work.py', 'test_work.py')
            d.git('commit', '-qm', 'implement U1')
            d.implemented(dict(status='complete', not_published=True, verification='ok'))
            reviewed = d.begin('code')
            report = self._report(findings=['fix bug'])
            self.assertEqual(d.review_action(reviewed, report), 'fix')

            # 1 (#6): Clean retryable environment_unavailable blocker WITH instructions MUST be rejected;
            # without instructions it succeeds (clean transient stop at reviewed HEAD, attempt 1).
            rec = sd.record_stage_blocker(
                d, stage='modules.fix_code', module=ctx['scope'], base=reviewed,
                category='environment_unavailable', reason='rate limit 429', retryable=True,
            )
            self.assertTrue(rec['retry_policy']['safe_to_retry'])
            d.store('stage-blocker', {**rec, 'instructions': {'note': 'preserve API'}})
            with self.assertRaisesRegex(ValueError, 'active blocker|resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.store('stage-blocker', rec)
            ok_ctx, _ = ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
            self.assertEqual(ok_ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')
            d.file_for('stage-blocker').unlink()

            # 2 (#2): Clean fix checkout with non-retryable blockers MUST be rejected by ps.inspect_switch.
            for category, retryable in (
                ('missing_input', False),
                ('verification_failed', False),
                ('unknown_state', False),
                ('environment_unavailable', False),
            ):
                with self.subTest(category=category, retryable=retryable):
                    rec = sd.record_stage_blocker(
                        d, stage='modules.fix_code', module=ctx['scope'], base=base,
                        category=category, reason=f'{category} stop',
                    )
                    if not retryable:
                        rec['retry_policy']['safe_to_retry'] = False
                        d.store('stage-blocker', rec)
                    with self.assertRaisesRegex(ValueError, 'active blocker|resume-stage'):
                        ps.inspect_switch(
                            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                        )
                    d.file_for('stage-blocker').unlink()

            # 3 (#3): Unlocked fix with recorded human decision stored only in fix-evidence after check_fix
            # MUST be rejected until resume-stage --from fix re-materializes stage-resume.
            sd.prepare_stage_resume(d, resume_from='fix', note='keep public signature')
            Path('work.py').write_text('VALUE = 2\n')
            Path('test_work.py').write_text('import work\nassert work.VALUE == 2\n')
            fix_receipt = make_fix_receipt(verification_evidence=[make_entry(
                'U1', added=['test_work.py'], commands=[('python3 test_work.py', 'exit 0')],
            )])
            d.check_fix(reviewed, fix_receipt)
            self.assertFalse(d.file_for('stage-resume').exists())
            self.assertEqual(d.load('fix-evidence')['instructions'], {'note': 'keep public signature'})
            with self.assertRaisesRegex(ValueError, 'resume-stage --from fix'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            sd.prepare_stage_resume(d, resume_from='fix')
            # Public ps.inspect_switch now succeeds and carries the preserved decision on stage_resume.
            decided_ctx, _ = ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
            self.assertEqual(decided_ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')
            d.file_for('fix-evidence').unlink()
            d.file_for('stage-resume').unlink()

            # 4 (#6): Active --rework-fix authorization MUST be rejected through public ps.inspect_switch.
            with self.assertRaises(ValueError):
                d.check_fix(reviewed, make_fix_receipt())  # locks fix-receipt
            sd.prepare_stage_resume(d, resume_from='fix')
            import subprocess
            ev_text = d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(
                'U1', added=['test_work.py'], commands=[('python3 test_work.py', 'exit 0')],
            )]))
            with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=['false'])]), \
                 self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', reviewed, report, ev_text)
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='alice', note='fix real regression')
            with self.assertRaisesRegex(ValueError, 'active rework authorization cannot transfer'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )


if __name__ == '__main__':
    unittest.main()
