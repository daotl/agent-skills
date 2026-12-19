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
            with self.assertRaisesRegex(ValueError, 'fix|dirty'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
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

            # Without pending fields or blocker, dirty non-test work.py hits test-only scope guard in read_reconcile_evidence.
            Path('work.py').write_text('VALUE = 2\n')
            with self.assertRaisesRegex(ValueError, 'outside test-only recovery scope: work.py'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.git('checkout', '--', 'work.py')

            # Paired (#5): dirty valid recovery test exercises provider_inspect dirty-checkout guard until resumed.
            Path('test_work.py').write_text('import work\nassert work.VALUE == 1\nassert True\n')
            with self.assertRaisesRegex(
                ValueError,
                'dirty or uncertain module checkout; inspect with stage-status and run resume-stage before switching provider',
            ):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
            dirty_ctx, dirty_state = ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
            self.assertTrue(dirty_ctx['worktree_state']['dirty'])
            self.assertEqual(dirty_state['stage_resume']['target'], 'impl_reconcile')
            self.assertEqual(dirty_ctx['resume_plan']['first_unfinished_stage'], 'modules.impl_reconcile')
            d.file_for('stage-resume').unlink()
            Path('test_work.py').unlink()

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
            with self.assertRaisesRegex(ValueError, 'recorded fix decision in fix-evidence requires resume-stage --from fix'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            # Positive (#1): editing the worktree on the same reviewed HEAD MUST preserve the scoped human
            # decision from fix-evidence across bare resume-stage --from fix, while unresumed switch-provider rejects.
            Path('work.py').write_text('VALUE = 3\n')
            with self.assertRaisesRegex(ValueError, 'recorded fix decision in fix-evidence requires resume-stage --from fix'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            sd.prepare_stage_resume(d, resume_from='fix')
            self.assertEqual(d.load('stage-resume').get('note'), 'keep public signature')
            decided_ctx, decided_state = ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
            self.assertEqual(decided_ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')
            self.assertEqual(decided_state['stage_resume']['note'], 'keep public signature')
            # Negative (#8): non-dict or non-'blocked' stage-blocker artifact at fix stage MUST fail closed on switch.
            for bad_blk, pat in (
                (['corrupt'], 'invalid stage blocker'),
                ({'stage': 'modules.fix_code', 'module': 'U1', 'category': 'environment_unavailable',
                  'status': 'resolved', 'retry_policy': {'safe_to_retry': True}}, 'active blocker'),
            ):
                d.store('stage-blocker', bad_blk)
                with self.subTest(bad_blk=bad_blk), self.assertRaisesRegex(ValueError, pat):
                    ps.inspect_switch(
                        d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                        archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                    )
            d.file_for('stage-blocker').unlink()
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

    def test_switch_rejects_transient_implement_blocker_with_note_and_ignores_blank_fix_notes(self):
        env_root = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.implement', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env_root):
            ctx = d.select()
            base = ctx['base']
            # 1 (#1): Resumed modules.implement with --note that hits transient error MUST block switch-provider.
            sd.prepare_stage_resume(d, resume_from='implement', note='keep v1 contract')
            rec = sd.record_stage_blocker(
                d, stage='modules.implement', module=ctx['scope'], base=base,
                category='environment_unavailable', reason='rate limit 429', retryable=True,
            )
            self.assertFalse(rec['retry_policy']['safe_to_retry'])
            with self.assertRaisesRegex(ValueError, 'blocked module|resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            # Even if safe_to_retry were forced True on disk, blocker.instructions still rejects switch-provider.
            d.store('stage-blocker', {**rec, 'retry_policy': {**rec['retry_policy'], 'safe_to_retry': True}})
            with self.assertRaisesRegex(ValueError, 'blocked module|resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.file_for('stage-blocker').unlink()

            # 2 (#9): Whitespace-only fix-evidence['instructions'] MUST NOT spuriously block switch-provider.
            Path('work.py').write_text('VALUE = 1\n')
            Path('test_work.py').write_text('import work\nassert work.VALUE == 1\n')
            d.git('add', 'work.py', 'test_work.py')
            d.git('commit', '-qm', 'implement U1')
            d.implemented(dict(status='complete', not_published=True, verification='ok'))
            reviewed = d.begin('code')
            self.assertEqual(d.review_action(reviewed, self._report(findings=['fix bug'])), 'fix')
            d.store('fix-evidence', {
                'scope': ctx['scope'], 'base': base, 'sha': reviewed,
                'worktree_digest': sd.worktree_digest(d), 'instructions': {'note': '   '},
            })
            ok_ctx, _ = ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
            self.assertEqual(ok_ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')

    def test_switch_guards_final_fix_capture_pending_and_attempt_blocker(self):
        env_root = self._init_parent_module()
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.implement', error='insufficient_quota',
        )}
        with patch.dict(os.environ, env_root):
            # 1 (#8): Active impl-reconcile carrying attempt_blocker without stage-blocker blocks switch.
            ctx = d.select()
            base = ctx['base']
            Path('work.py').write_text('VALUE = 1\n')
            Path('test_work.py').write_text('import work\nassert work.VALUE == 1\n')
            d.git('add', 'work.py', 'test_work.py')
            d.git('commit', '-qm', 'implement U1')
            handoff = dict(
                simplified_through=d.head(), proof_tests=['test_work.py'],
                settled_decision_conflicts=[],
            )
            self.assertEqual(d.impl_verified(make_impl_receipt(
                behavior_change=True, verification='ok', evidence=[], handoff=handoff,
            )), 'reconcile')
            rec = d.load('impl-reconcile')
            d.store('impl-reconcile', {**rec, 'attempt_blocker': {
                'category': 'missing_input', 'reason': 'still incomplete',
            }})
            with self.assertRaisesRegex(ValueError, 'attempt_blocker|incomplete|resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.store('impl-reconcile', rec)
            self.assertEqual(d.impl_verified(make_impl_receipt(
                behavior_change=True, verification='ok', handoff=handoff,
                evidence=[make_entry('U1', added=['test_work.py'], commands=[('python3 test_work.py', 'exit 0')])],
            ), reconcile=True), 'impl-verified')
            self.assertEqual(d.simplify_route(), 'skip')
            d.simplify_skip()
            c1 = d.begin('code')
            self.assertEqual(d.review_action(c1, self._report()), 'clean')
            self.assertEqual(d.advance('U1'), 'again')

            # Complete second module (U5/U2) cleanly to enter final-plan review!
            ctx2 = d.select()
            Path('u2.py').write_text('Y = 2\n')
            Path('test_u2.py').write_text('import u2\nassert u2.Y == 2\n')
            d.git('add', 'u2.py', 'test_u2.py')
            d.git('commit', '-qm', 'implement U5 U2')
            d.implemented(dict(status='complete', not_published=True, verification='ok'))
            c2 = d.begin('code')
            self.assertEqual(d.review_action(c2, self._report()), 'clean')
            self.assertEqual(d.advance(ctx2['scope']), 'done')
            self.assertEqual(d.final_scope(), 'required')

            f_ctx = d.load('scope')
            f_base = f_ctx['base']
            f_head = d.begin('code')
            f_report = self._report(findings=['fix final issue'])
            self.assertEqual(d.review_action(f_head, f_report), 'fix')

            # 2 (#8): capture_digest (lock['capture_pending']=True) blocks ps.inspect_switch in final_review.fix_code!
            saved_fix = d.load('fix-receipt')
            d.store('fix-receipt', {**saved_fix, 'capture_digest': sd.worktree_digest(d)})
            with self.assertRaisesRegex(ValueError, 'incomplete|resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.store('fix-receipt', saved_fix)

            # 3 (#8): Stale modules.fix_code blocker at final-plan scope is rejected; clean final_review.fix_code passes.
            stale_blk = sd.record_stage_blocker(
                d, stage='modules.fix_code', module='final-plan', base=f_head,
                category='environment_unavailable', reason='rate limit 429', retryable=True,
            )
            self.assertTrue(stale_blk['retry_policy']['safe_to_retry'])
            with self.assertRaisesRegex(ValueError, 'active blocker|resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            d.file_for('stage-blocker').unlink()

            # 4 (#6): final_review.fix_code unlocked fix-evidence decision guard (before locking fix-receipt),
            # then locked snapshot guard, then active --rework-fix guard!
            sd.prepare_stage_resume(d, resume_from='fix', note='keep final API')
            Path('work.py').write_text('VALUE = 9\n')
            Path('test_final.py').write_text('import work\nassert work.VALUE == 9\n')
            ev_text = d.check_fix(f_head, make_fix_receipt(verification_evidence=[make_entry(
                'final-plan', added=['test_final.py'], commands=[('python3 test_final.py', 'exit 0')],
            )]))
            self.assertFalse(d.file_for('stage-resume').exists())
            self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
            with self.assertRaisesRegex(ValueError, 'recorded fix decision in fix-evidence requires resume-stage --from fix'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            # Now lock fix-receipt via failed evidence check and assert the locked snapshot guard.
            with self.assertRaises(ValueError):
                d.check_fix(f_head, make_fix_receipt())
            d.file_for('stage-blocker').unlink()
            with self.assertRaisesRegex(ValueError, 'evidence-only fix requires resume-stage'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
            sd.prepare_stage_resume(d, resume_from='fix')
            ev_text = d.check_fix(f_head, make_fix_receipt(verification_evidence=[make_entry(
                'final-plan', added=['test_final.py'], commands=[('python3 test_final.py', 'exit 0')],
            )]))
            import subprocess
            with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=['false'])]), \
                 self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', f_head, f_report, ev_text)
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='alice', note='fix final regression')
            with self.assertRaisesRegex(ValueError, 'active rework authorization cannot transfer'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )


if __name__ == '__main__':
    unittest.main()
