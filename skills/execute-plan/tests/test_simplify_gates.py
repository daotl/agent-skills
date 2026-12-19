"""Two-phase receipt gates with isolated artifacts and simulated Git snapshots."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d  # noqa: E402
import stage_blockers as sb  # noqa: E402
import stage_gates as stg  # noqa: E402
import test_simplify_stage as stage_fixture
from verification_fixture import VerificationEvidenceBase


class SimplifyReviewTest(VerificationEvidenceBase):
    def test_handoff_required_before_review_or_findings(self):
        ctx = stage_fixture.SimplifyStageTest.start(self)
        token = d.sd.stage_status(d)['context']
        d.sd.resume_stage_cli(d, ['--skip-simplify', '--context', token, '--note', 'approved',
                                  '--authorized-by', 'Owner', '--executed-by', 'Assistant'])
        reviewed = d.begin('code')
        handoff = d.load('impl-handoff')
        d.file_for('impl-handoff').unlink()
        for action in (d.implementation_route, lambda: d.begin('code'), lambda: d.workflow_stage('code_review'),
                       lambda: d.review_action(reviewed, self.report(findings=['fix']))):
            with self.subTest(action=action), self.assertRaisesRegex(ValueError, 'restore.*impl-handoff'):
                action()
        self.assertFalse(d.file_for('fix-receipt').exists())
        for mismatch in (dict(scope='U2'), dict(base=reviewed), dict(impl_head=ctx['base'])):
            d.store('impl-handoff', {**handoff, **mismatch})
            with self.subTest(mismatch=mismatch), self.assertRaisesRegex(ValueError, 'restore.*impl-handoff'):
                d.begin('code')
        d.file_for('impl-handoff').write_text('{')
        with self.assertRaisesRegex(ValueError, 'restore.*impl-handoff'):
            d.workflow_stage('code_review')
        d.store('impl-handoff', handoff)
        self.assertEqual(d.begin('code'), reviewed)
        self.assertIn('proceeded-and-flagged', d.workflow_stage('code_review'))

    def test_waiver_required_through_review_and_publication(self):
        ctx = stage_fixture.SimplifyStageTest.start(self)
        token = d.sd.stage_status(d)['context']
        d.sd.resume_stage_cli(d, ['--skip-simplify', '--context', token, '--note', 'approved',
                                  '--authorized-by', 'Owner', '--executed-by', 'Assistant'])
        reviewed = d.begin('code')
        waiver = d.load('simplify')
        d.file_for('simplify').unlink()
        with self.assertRaisesRegex(ValueError, 'restore.*simplify'):
            d.review_action(reviewed, self.report())
        self.assertEqual(d.head(), reviewed)
        d.file_for('simplify').write_text('{')
        with self.assertRaisesRegex(ValueError, 'restore.*simplify'):
            d.begin('code')
        for mismatch in (dict(scope='U2'), dict(base=reviewed), dict(impl_head=ctx['base']),
                         dict(head=ctx['base']), dict(status='applied', head=ctx['base'])):
            with self.subTest(mismatch=mismatch):
                d.store('simplify', {**waiver, **mismatch})
                with self.assertRaisesRegex(ValueError, 'simplify'):
                    d.begin('code')
        d.store('simplify', waiver)
        self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
        self.assertEqual(d.advance(ctx['scope']), 'again')
        journal = d.code_journal().read_text()
        self.assertIn('Simplify: skipped_by_human (approved; Owner; Assistant)', journal)
        self.assertIn('Settled conflict: proceeded-and-flagged | parser | verified', journal)


class SimplifyGatesTest(unittest.TestCase):
    def setUp(self):
        out = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, ARTIFACTS_DIR=out, INPUTS_REV=''))
        self.enterContext(patch.dict(sys.modules, simplify_screen=SimpleNamespace(
            coverage_base=lambda base, head, through: (base, 'invalid' if through else None))))
        self.enterContext(patch.object(stg.subprocess, 'run', return_value=SimpleNamespace(returncode=0)))
        self.enterContext(patch.object(sb, 'observe_git_state', return_value=dict(
            head='impl', base='base', base_is_ancestor=True, dirty=False, changed_paths=[], protected_paths=[], commits_ahead=1)))
        for name, value in dict(require_branch=None, require_canonical_plan=None, pending_review=False,
                                stage_adapter=None, config={}, extra_protected=[], head='impl', dirty=False,
                                cumulative=['src.py'], verify=['git diff --check']).items():
            self.enterContext(patch.object(d, name, return_value=value))
        self.enterContext(patch.object(d, 'require_impl_checkpoint', create=True,
                                       side_effect=lambda: d.load('impl-handoff')))
        d.store('plan', 'docs/plans/example.md')
        d.store('scope', dict(scope='module', base='base'))
        self.ev = [dict(
            target='module',
            behavior_changed=True,
            existing_tests_inspected=[],
            tests_added_or_changed=[],
            tests_reused_unchanged=[],
            red_or_characterization=None,
            commands_run=[dict(command='pytest -q', outcome='1 passed', status='passed')],
            exception_reason='fixture unit without test file on disk',
        )]
        self.impl = dict(status='complete', not_published=True, behavior_change=True,
                         verification='tests passed', verification_evidence=self.ev,
                         skills=['work 1'], blocker=None, handoff=None)
        self.simplify = dict(status='complete', not_published=True, changed=False, mode_used='single-pass',
                             summary='checked', skills=['ce-simplify-code 1'], blocker=None)

    def start_simplify(self):
        stg.run_impl_verified(d, self.impl)
        self.assertEqual(d.load('impl-verified'), ['module', 'base', 'impl'])
        self.assertFalse(d.file_for('verified').exists())
        d.store('simplify-screen', dict(scope='module', base='base', impl_head='impl', action='run', reason='risk'))

    def test_resumed_simplify_cannot_replace_an_interrupted_input(self):
        self.start_simplify()
        d.store('stage-resume', dict(target='simplify', scope='module', module='module', base='base'))
        with patch.object(stg, '_check_module_commit', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            stg.run_simplify_verified(d, self.simplify)
        with self.assertRaisesRegex(ValueError, 'pending receipt'):
            stg.run_simplify_verified(d, {**self.simplify, 'summary': 'replacement'})
        self.assertEqual(d.load('simplify-screen')['pending_receipt'], self.simplify)
        self.assertEqual(stg.run_simplify_verified(d, self.simplify, resume=True), 'verified')

    def test_ce_plugin_provenance_and_replay(self):
        self.start_simplify()
        receipt = dict(self.simplify, skills=['compound-engineering 1.2.3 (ce-simplify-code)'])
        self.assertEqual(stg.run_simplify_verified(d, receipt), 'verified')
        self.assertEqual(stg.run_simplify_verified(d, receipt), 'verified')
        d.verify.assert_called_once()

    def test_simplify_blocker_preserves_agent_diagnostics(self):
        self.start_simplify()
        blocker = dict(category='human_decision_required', reason='which API?', questions=['which API?'],
                       retryable=False, unblock_condition=None)
        receipt = dict(self.simplify, status='blocked', skills=[], mode_used=None, blocker=blocker)
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            stg.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('stage-blocker')['stage'], 'modules.simplify')
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            stg.run_simplify_verified(d, self.simplify)
        self.assertFalse(d.file_for('verified').exists())

    def test_unbound_resume_rejected(self):
        self.start_simplify()
        with self.assertRaisesRegex(ValueError, 'pending receipt'):
            stg.run_simplify_verified(d, self.simplify, resume=True)
        self.assertFalse(d.file_for('verified').exists())

    def test_broken_checkpoint_ancestry_is_diagnosed(self):
        self.start_simplify()
        d.require_impl_checkpoint.side_effect = ValueError('HEAD not descended from impl_head')
        with self.assertRaisesRegex(ValueError, 'unknown_state.*impl_head'):
            stg.run_simplify_verified(d, self.simplify)
        self.assertFalse(d.file_for('verified').exists())

    def test_custom_mode(self):
        self.start_simplify()
        d.config.return_value = {'stages': {'simplify': 'custom'}}
        receipt = dict(self.simplify, skills=['custom 1'], mode_used=None)
        self.assertEqual(stg.run_simplify_verified(d, receipt), 'verified')

    def test_no_op(self):
        self.start_simplify()
        stg.run_simplify_verified(d, self.simplify)
        d.verify.assert_called_once_with(['src.py'])
        self.assertEqual(d.load('verified'), ['module', 'base', 'impl'])
        self.assertEqual(d.load('simplify')['status'], 'no_op')
        self.assertEqual(d.load('implemented'), ['module', ['work 1', 'ce-simplify-code 1']])

    def test_applied_writes_provenance_before_marker_and_replays(self):
        self.start_simplify()
        d.head.return_value = 'next'
        d.cumulative.return_value = ['src.py', 'other.py']
        receipt = dict(self.simplify, changed=True)
        store = d.store

        def interrupt(key, value):
            if key == 'verified':
                raise OSError('interrupted')
            store(key, value)

        with patch.object(d, 'store', side_effect=interrupt), self.assertRaises(OSError):
            stg.run_simplify_verified(d, receipt)
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.load('simplify')['status'], 'applied')
        self.assertEqual(d.load('verification')['sha'], 'next')
        d.verify.assert_called_with(['src.py', 'other.py'])
        stg.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('verified'), ['module', 'base', 'next'])
        self.assertEqual(d.load('implemented'), ['module', ['work 1', 'ce-simplify-code 1']])

    def test_signal_gate_simplify(self):
        import subprocess
        self.start_simplify()
        d.head.return_value = 'next'
        d.verify.side_effect = subprocess.CalledProcessError(-15, ['pytest'])
        receipt = dict(self.simplify, changed=True)
        with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            stg.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('simplify-screen')['pending_receipt'], receipt)
        d.verify.side_effect = None
        self.assertEqual(stg.run_simplify_verified(d, receipt, resume=True), 'verified')

    def test_failed_check_binds_retry(self):
        d.verify.side_effect = FileNotFoundError('missing test runner')
        with self.assertRaisesRegex(ValueError, 'modules.impl_verified'):
            stg.run_impl_verified(d, self.impl)
        self.assertFalse(d.file_for('impl-verified').exists())
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], self.impl)
        d.verify.side_effect = None
        stg.run_impl_verified(d, self.impl, resume=True)
        self.start_simplify()
        d.head.return_value = 'next'
        receipt = dict(self.simplify, changed=True)
        d.verify.side_effect = FileNotFoundError('missing test runner')
        with self.assertRaisesRegex(ValueError, 'modules.simplify_verified'):
            stg.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('simplify-screen')['pending_head'], 'next')
        self.assertEqual(d.load('simplify-screen')['reason'], 'risk')
        d.verify.side_effect = None
        d.head.return_value = 'changed'
        with self.assertRaises(ValueError):
            stg.run_simplify_verified(d, receipt, resume=True)
        self.assertFalse(d.file_for('verified').exists())

    def test_malformed_receipts_and_unsafe_paths(self):
        handoff = dict(proof_tests=[], settled_decision_conflicts=[], simplified_through=None)
        d.stage_adapter.return_value = 'ce-work'
        invalid = [self.impl, dict(self.impl, extra=True), {k: v for k, v in self.impl.items() if k != 'handoff'}]
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                stg.run_impl_verified(d, bad)
            d.file_for('stage-blocker').unlink()
        for unsafe_path in ('../outside', '/etc/passwd', 'test`exit', 'a\\b'):
            with self.subTest(unsafe_path=unsafe_path), self.assertRaisesRegex(ValueError, 'unsafe proof_tests path'):
                stg.run_impl_verified(d, dict(self.impl, handoff=dict(handoff, proof_tests=[unsafe_path])))
            d.file_for('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'existing non-symlink files'):
            stg.run_impl_verified(d, dict(self.impl, handoff=dict(handoff, proof_tests=['not-present'])))
        d.file_for('stage-blocker').unlink()
        d.verify.assert_not_called()
        self.assertFalse(d.file_for('impl-verified').exists())

        self.assertEqual(d.load('impl-handoff')['pending_receipt']['handoff']['proof_tests'], ['not-present'])
        # New independent receipt below: retire the bound input as explicit redispatch does.
        d.file_for('impl-handoff').unlink()
        # An existing non-token POSIX filename such as 'test;exit' is accepted safely and fails closed to proof_tests=[].
        work = self.enterContext(tempfile.TemporaryDirectory())
        prev_cwd = os.getcwd()
        os.chdir(work)
        try:
            Path('test;exit').write_text('assert True\n')
            self.assertEqual(
                stg.run_impl_verified(d, dict(self.impl, handoff=dict(handoff, proof_tests=['test;exit']))),
                'impl-verified',
            )
            saved = d.load('impl-handoff')
            self.assertEqual(saved['proof_tests'], [])
            self.assertTrue(saved['has_unrepresentable_proof_tests'])
        finally:
            os.chdir(prev_cwd)

    def test_conflicts_gate_and_normalize(self):
        item = dict(decision='pin', evidence='diff', routing='blocker')
        handoff = dict(proof_tests=[], settled_decision_conflicts=[item], simplified_through='invalid')
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            stg.run_impl_verified(d, dict(self.impl, handoff=handoff))
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            stg.run_impl_verified(d, self.impl)
        d.file_for('stage-blocker').unlink()
        item['routing'] = 'proceeded_and_flagged'
        stg.run_impl_verified(d, dict(self.impl, handoff=handoff))
        saved = d.load('impl-handoff')
        self.assertEqual(saved['fallback_note'], 'invalid')
        self.assertEqual(saved['settled_decision_conflicts'][0]['routing'], 'proceeded-and-flagged')

    def test_reject_invalid_simplify(self):
        self.start_simplify()
        for changes in [dict(changed=True), dict(changed=0), dict(mode_used=None), dict(skills=[]),
                        dict(summary=' '), dict(not_published=False), dict(extra=True)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                stg.run_simplify_verified(d, dict(self.simplify, **changes))
            d.file_for('stage-blocker').unlink()
        for dirty, paths in [(True, ['src.py']), (False, []), (False, ['docs/plans/example.md'])]:
            d.dirty.return_value = dirty
            d.cumulative.return_value = paths
            with self.subTest(dirty=dirty, paths=paths), self.assertRaises(ValueError):
                stg.run_simplify_verified(d, self.simplify)
            d.file_for('stage-blocker').unlink()
        self.assertFalse(d.file_for('verified').exists())

    def test_legacy_helper_still_promotes(self):
        self.impl.pop('handoff')
        self.impl.pop('blocker')
        stg.run_implemented(d, self.impl)
        self.assertEqual(d.load('verified'), ['module', 'base', 'impl'])
        self.assertFalse(d.file_for('impl-verified').exists())
        self.assertEqual(d._review_verification(d.load('scope'), 'impl'), d.load('verification'))


if __name__ == '__main__':
    unittest.main()
