"""Recovery matrix and human waiver against the local module fixture."""
from pathlib import Path
import unittest
from unittest.mock import patch

import test_stage_diagnostics as fixture
from test_stage_diagnostics import d, sd


class SimplifyResumeTest(unittest.TestCase):
    report = fixture.StageDiagnosticsTest.report

    def setUp(self):
        fixture.StageDiagnosticsTest.setUp(self)
        fixture.StageDiagnosticsTest.complete_plan_review_and_partition(self)
        self.ctx = d.select()
        self.commit('implement')
        self.binding = dict(scope='U1', base=self.ctx['base'], impl_head=d.head())
        self.screen = dict(self.binding, action='run', reason='code')
        self.enterContext(patch.object(d, 'stage', return_value='simplify'))
        self.enterContext(patch.object(d, 'simplify_config', return_value={'enabled': True}, create=True))
        self.enterContext(patch.object(d, 'simplify_screen', return_value=self.screen, create=True))
        self.check = self.enterContext(patch.object(d, 'require_impl_checkpoint', create=True,
                                                     side_effect=lambda: d.load('impl-handoff')))

    def commit(self, text):
        Path('source.py').write_text(f'# {text}\n')
        d.git('add', 'source.py')
        d.git('commit', '-qm', text)

    def checkpoint(self):
        d.store('impl-handoff', self.binding)
        d.store('impl-verified', list(self.binding.values()))
        d.store('simplify-screen', self.screen)

    def waive(self, *extra, context=None):
        token = context or sd.stage_status(d)['context']
        return sd.resume_stage_cli(d, ['--skip-simplify', '--context', token, '--note', 'Human requested',
                                       '--authorized-by', 'Alice', *extra])

    def test_no_checkpoint_requires_complete_receipt(self):
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.implement')
        for target in ('verified', 'impl_verified', 'simplify', 'simplify_verified'):
            with self.subTest(target=target), self.assertRaises(ValueError):
                sd.prepare_stage_resume(d, resume_from=target)
        with self.assertRaises(ValueError):
            self.waive(context='stale')
        receipt = dict(status='complete', not_published=True, blocker=None)
        d.store('impl-handoff', dict(self.binding, pending_head=d.head(), pending_receipt=receipt))
        with patch.object(sd, 'run_impl_verified', create=True, side_effect=ValueError('gate failed')) as gate:
            for target in ('verified', 'impl_verified'):
                with self.assertRaisesRegex(ValueError, 'gate failed'):
                    sd.prepare_stage_resume(d, resume_from=target)
                gate.assert_called_with(d, receipt, resume=True)
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_partial_work_resumes_simplify(self):
        self.checkpoint()
        for target in ('implement', 'impl_verified', 'simplify_verified'):
            with self.assertRaises(ValueError):
                sd.prepare_stage_resume(d, resume_from=target)
        self.assertEqual(sd.prepare_stage_resume(d, resume_from='verified')['resume_from'], 'modules.simplify')
        self.assertFalse(d.file_for('verified').exists())
        self.commit('partial simplify')
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.simplify')
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='verified')
        Path('source.py').write_text('unfinished')
        sd.record_stage_blocker(d, stage='modules.simplify', category='unknown_state', reason='stopped')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
        sd.prepare_stage_resume(d, resume_from='simplify')
        self.assertTrue(sd.matching_stage_resume(d, self.ctx, 'simplify')['dirty'])
        self.assertEqual(Path('source.py').read_text(), 'unfinished')

    def test_failed_gate_requires_bound_receipt(self):
        self.checkpoint()
        self.commit('changed')
        receipt = dict(status='complete', not_published=True, changed=True, blocker=None)
        d.store('simplify-screen', dict(self.screen, pending_head=d.head(), pending_receipt=receipt))
        for category, default in [('verification_failed', 'modules.simplify'),
                                  ('environment_unavailable', 'modules.simplify_verified')]:
            sd.record_stage_blocker(d, stage='modules.simplify_verified', category=category, reason='timeout')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], default)
            with patch.object(sd, 'run_simplify_verified', create=True, side_effect=ValueError('gate failed')) as gate:
                with self.assertRaisesRegex(ValueError, 'gate failed'):
                    sd.prepare_stage_resume(d, resume_from=None if category == 'environment_unavailable' else 'simplify_verified')
                gate.assert_called_once_with(d, receipt, resume=True)
        self.commit('different')
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='simplify_verified')
        self.assertFalse(d.file_for('verified').exists())

    def test_checkpoint_validation_failure_stops_resume(self):
        self.checkpoint()
        self.check.side_effect = ValueError('lost ancestry')
        for target in (None, 'implement', 'simplify', 'verified'):
            with self.assertRaisesRegex(ValueError, 'unknown_state'):
                sd.prepare_stage_resume(d, resume_from=target)

    def test_required_pass_waiver(self):
        self.checkpoint()
        token = sd.stage_status(d)['context']
        with patch.object(d, 'store', wraps=d.store) as writes:
            self.waive(context=token)
        self.assertEqual([c.args[0] for c in writes.call_args_list], ['simplify', 'verified'])
        self.assertEqual(d.load('verified'), list(self.binding.values()))
        outcome = d.load('simplify')
        self.assertEqual(outcome['status'], 'skipped_by_human')
        self.assertEqual(outcome['authorized_by'], outcome['executed_by'])
        self.assertEqual(outcome['context'], token)
        with self.assertRaises(ValueError):
            self.waive(context=token)

    def test_delegated_waiver_and_stale_context(self):
        self.checkpoint()
        old = sd.stage_status(d)['context']
        sd.record_stage_blocker(d, stage='modules.simplify', category='environment_unavailable', reason='quota')
        with self.assertRaises(ValueError):
            self.waive(context=old)
        self.waive('--executed-by', 'agent')
        self.assertEqual(d.load('simplify')['executed_by'], 'agent')
        self.assertFalse(d.file_for('stage-blocker').exists())

    def test_waiver_requires_pending_method_and_exclusive_run(self):
        self.checkpoint()
        token = sd.stage_status(d)['context']
        with d.exclusive_file_lock(d.file_for('run'), lock_at_eof=True):
            with self.assertRaises(BlockingIOError):
                self.waive(context=token)
        with patch.object(d, 'simplify_config', return_value={'enabled': False}):
            with self.assertRaises(ValueError):
                self.waive(context=token)
        receipt = dict(status='complete', not_published=True, changed=False, blocker=None)
        d.store('simplify-screen', dict(self.screen, pending_head=d.head(), pending_receipt=receipt))
        with self.assertRaises(ValueError):
            self.waive(context=token)
        self.assertFalse(d.file_for('verified').exists())

    def test_invalid_waivers_never_promote(self):
        self.checkpoint()
        token = sd.stage_status(d)['context']
        for args in (['--authorized-by', 'Alice'], ['--note', 'skip']):
            with self.assertRaises(ValueError):
                sd.resume_stage_cli(d, ['--skip-simplify', '--context', token, *args])
        for args in (('--from', 'verified'), ('--executed-by', 'Alice')):
            with self.assertRaises(ValueError):
                self.waive(*args)
        Path('untracked').touch()
        with self.assertRaises(ValueError):
            self.waive(context=token)
        Path('untracked').unlink()
        for category in ('human_decision_required', 'unknown_state', 'verification_failed'):
            sd.record_stage_blocker(d, stage='modules.simplify', category=category, reason='stopped')
            with self.assertRaises(ValueError):
                self.waive()
        sd.clear_active_blocker(d)
        self.commit('advanced')
        with self.assertRaises(ValueError):
            self.waive()
        self.assertFalse(d.file_for('simplify').exists())
        self.assertFalse(d.file_for('verified').exists())


if __name__ == '__main__':
    unittest.main()
