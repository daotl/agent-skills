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
import stage_diagnostics as sd  # noqa: E402


class SimplifyGatesTest(unittest.TestCase):
    def setUp(self):
        out = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, ARTIFACTS_DIR=out, INPUTS_REV=''))
        self.enterContext(patch.dict(sys.modules, simplify_screen=SimpleNamespace(
            coverage_base=lambda base, head, through: (base, 'invalid' if through else None))))
        self.enterContext(patch.object(sd.subprocess, 'run', return_value=SimpleNamespace(returncode=0)))
        self.enterContext(patch.object(sd, 'observe_git_state', return_value=dict(
            head='impl', base='base', base_is_ancestor=True, dirty=False, changed_paths=[], protected_paths=[], commits_ahead=1)))
        for name, value in dict(require_branch=None, require_canonical_plan=None, pending_review=False,
                                stage_adapter=None, config={}, extra_protected=[], head='impl', dirty=False,
                                cumulative=['src.py'], verify=['git diff --check']).items():
            self.enterContext(patch.object(d, name, return_value=value))
        self.enterContext(patch.object(d, 'require_impl_checkpoint', create=True,
                                       side_effect=lambda: d.load('impl-handoff')))
        d.store('plan', 'docs/plans/example.md')
        d.store('scope', dict(scope='module', base='base'))
        self.impl = dict(status='complete', not_published=True, verification='tests passed',
                         skills=['work 1'], blocker=None, handoff=None)
        self.simplify = dict(status='complete', not_published=True, changed=False, mode_used='single-pass',
                             summary='checked', skills=['ce-simplify-code 1'], blocker=None)

    def start_simplify(self):
        sd.run_impl_verified(d, self.impl)
        self.assertEqual(d.load('impl-verified'), ['module', 'base', 'impl'])
        self.assertFalse(d.file_for('verified').exists())
        d.store('simplify-screen', dict(scope='module', base='base', impl_head='impl', action='run', reason='risk'))

    def test_ce_plugin_provenance_and_replay(self):
        self.start_simplify()
        receipt = dict(self.simplify, skills=['compound-engineering 1.2.3 (ce-simplify-code)'])
        self.assertEqual(sd.run_simplify_verified(d, receipt), 'verified')
        self.assertEqual(sd.run_simplify_verified(d, receipt), 'verified')
        d.verify.assert_called_once()

    def test_simplify_blocker_preserves_agent_diagnostics(self):
        self.start_simplify()
        blocker = dict(category='human_decision_required', reason='which API?', questions=['which API?'],
                       retryable=False, unblock_condition=None)
        receipt = dict(self.simplify, status='blocked', skills=[], mode_used=None, blocker=blocker)
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            sd.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('stage-blocker')['stage'], 'modules.simplify')
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            sd.run_simplify_verified(d, self.simplify)
        self.assertFalse(d.file_for('verified').exists())

    def test_unbound_resume_rejected(self):
        self.start_simplify()
        with self.assertRaisesRegex(ValueError, 'pending receipt'):
            sd.run_simplify_verified(d, self.simplify, resume=True)
        self.assertFalse(d.file_for('verified').exists())

    def test_broken_checkpoint_ancestry_is_diagnosed(self):
        self.start_simplify()
        d.require_impl_checkpoint.side_effect = ValueError('HEAD not descended from impl_head')
        with self.assertRaisesRegex(ValueError, 'unknown_state.*impl_head'):
            sd.run_simplify_verified(d, self.simplify)
        self.assertFalse(d.file_for('verified').exists())

    def test_custom_mode(self):
        self.start_simplify()
        d.config.return_value = {'stages': {'simplify': 'custom'}}
        receipt = dict(self.simplify, skills=['custom 1'], mode_used=None)
        self.assertEqual(sd.run_simplify_verified(d, receipt), 'verified')

    def test_no_op(self):
        self.start_simplify()
        sd.run_simplify_verified(d, self.simplify)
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
            sd.run_simplify_verified(d, receipt)
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.load('simplify')['status'], 'applied')
        self.assertEqual(d.load('verification')['sha'], 'next')
        d.verify.assert_called_with(['src.py', 'other.py'])
        sd.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('verified'), ['module', 'base', 'next'])
        self.assertEqual(d.load('implemented'), ['module', ['work 1', 'ce-simplify-code 1']])

    def test_failed_check_binds_retry(self):
        d.verify.side_effect = FileNotFoundError('missing test runner')
        with self.assertRaisesRegex(ValueError, 'modules.impl_verified'):
            sd.run_impl_verified(d, self.impl)
        self.assertFalse(d.file_for('impl-verified').exists())
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], self.impl)
        d.verify.side_effect = None
        sd.run_impl_verified(d, self.impl, resume=True)
        self.start_simplify()
        d.head.return_value = 'next'
        receipt = dict(self.simplify, changed=True)
        d.verify.side_effect = FileNotFoundError('missing test runner')
        with self.assertRaisesRegex(ValueError, 'modules.simplify_verified'):
            sd.run_simplify_verified(d, receipt)
        self.assertEqual(d.load('simplify-screen')['pending_head'], 'next')
        self.assertEqual(d.load('simplify-screen')['reason'], 'risk')
        d.verify.side_effect = None
        d.head.return_value = 'changed'
        with self.assertRaises(ValueError):
            sd.run_simplify_verified(d, receipt, resume=True)
        self.assertFalse(d.file_for('verified').exists())

    def test_malformed_receipts_and_unsafe_paths(self):
        handoff = dict(proof_tests=[], settled_decision_conflicts=[], simplified_through=None)
        d.stage_adapter.return_value = 'ce-work'
        invalid = [self.impl, dict(self.impl, extra=True), {k: v for k, v in self.impl.items() if k != 'handoff'}]
        for path in ('../outside', '/etc/passwd', 'test;exit', 'not-present'):
            invalid.append(dict(self.impl, handoff=dict(handoff, proof_tests=[path])))
        for bad in invalid:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sd.run_impl_verified(d, bad)
            d.file_for('stage-blocker').unlink()
        d.verify.assert_not_called()
        self.assertFalse(d.file_for('impl-verified').exists())

    def test_conflicts_gate_and_normalize(self):
        item = dict(decision='pin', evidence='diff', routing='blocker')
        handoff = dict(proof_tests=[], settled_decision_conflicts=[item], simplified_through='invalid')
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            sd.run_impl_verified(d, dict(self.impl, handoff=handoff))
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            sd.run_impl_verified(d, self.impl)
        d.file_for('stage-blocker').unlink()
        item['routing'] = 'proceeded_and_flagged'
        sd.run_impl_verified(d, dict(self.impl, handoff=handoff))
        saved = d.load('impl-handoff')
        self.assertEqual(saved['fallback_note'], 'invalid')
        self.assertEqual(saved['settled_decision_conflicts'][0]['routing'], 'proceeded-and-flagged')

    def test_reject_invalid_simplify(self):
        self.start_simplify()
        for changes in [dict(changed=True), dict(changed=0), dict(mode_used=None), dict(skills=[]),
                        dict(summary=' '), dict(not_published=False), dict(extra=True)]:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                sd.run_simplify_verified(d, dict(self.simplify, **changes))
            d.file_for('stage-blocker').unlink()
        for dirty, paths in [(True, ['src.py']), (False, []), (False, ['docs/plans/example.md'])]:
            d.dirty.return_value = dirty
            d.cumulative.return_value = paths
            with self.subTest(dirty=dirty, paths=paths), self.assertRaises(ValueError):
                sd.run_simplify_verified(d, self.simplify)
            d.file_for('stage-blocker').unlink()
        self.assertFalse(d.file_for('verified').exists())

    def test_legacy_helper_still_promotes(self):
        self.impl.pop('handoff')
        self.impl.pop('blocker')
        sd.run_implemented(d, self.impl)
        self.assertEqual(d.load('verified'), ['module', 'base', 'impl'])
        self.assertFalse(d.file_for('impl-verified').exists())


if __name__ == '__main__':
    unittest.main()
