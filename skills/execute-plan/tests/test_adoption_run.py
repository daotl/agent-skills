"""Replay the driver gates from a synthetic adopted prefix without starting agents."""
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import test_adoption_ledger as fixtures
from verification_fixture import make_entry, make_impl_receipt
import adoption_ledger as ledger
import adoption_run as adoption
import execute_plan as d


class AdoptionReplayTest(unittest.TestCase):
    setUp = fixtures.AdoptionLedgerTest.setUp
    commit = fixtures.AdoptionLedgerTest.commit
    sources = fixtures.AdoptionLedgerTest.sources

    def _replay(self):
        Path('module.py').write_text('x = 2\n')
        Path('test_module.py').write_text('from module import x\nassert x == 2\n')
        self.commit('outside fix to U2')
        self.plan.write_text(self.plan.read_text().replace('Three.', 'Three, amended.'))
        self.commit('accepted updated plan')
        dest = d.head()
        ctx = ledger.select_prefix(d, self.plan, dest, self.sources(), 'U2:review')
        self.assertTrue(ctx['available'])
        ctx.update(plan=str(self.plan), rev=dest, source_runs=[], linked=None)
        run_id = '11111111-1111-4111-8111-111111111111'
        adoption_id = '1234567890abcdef12345678'
        gitdir = Path(d.git('rev-parse','--absolute-git-dir')).resolve()
        artifacts = gitdir / 'fixture-artifacts'
        artifacts.mkdir()
        runtime = d.HOME
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': dest, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(runtime), 'INPUTS_ADOPTION': adoption_id, 'WORKFLOW_RUN_ID': run_id,
        }))
        d.git('switch','-qc',d.branch(self.plan,dest)+'-'+adoption_id)
        auth = {'authorized_by':'human','executed_by':'agent','reason':'fixed', 'execution':'on-behalf'}
        self.record = dict(id=adoption_id, context=ctx, authorization=auth)
        self.enterContext(patch('adoption_launch.read_record',return_value=self.record))
        self.enterContext(patch('adoption_launch.claim_intake'))
        return dest

    def test_adopted_module_verifies_then_gets_a_fresh_review_and_advances(self):
        dest = self._replay()
        self.assertEqual(d.init(), str(self.plan))
        audit = d.head()
        self.assertNotEqual(audit, dest)
        self.assertEqual(d.run_mode(), 'adopt_module')
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.load('scope')['base'], self.base)
        self.assertEqual(d.load('partition')['reviewed_sha'], dest)
        self.assertEqual(set(d.skipped_modules()), {'U1','U5'})
        for path in ledger.journal_paths(self.plan):
            self.assertIn('Adopt prior run progress', Path(path).read_text())
        self.assertEqual(adoption.verification_route(d), 'evidence')
        with self.assertRaisesRegex(ValueError, 'current evidence'):
            adoption.verify(d)
        d.subprocess.run([sys.executable, '-B', 'test_module.py'], check=True)
        evidence = make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                                                          commands=[('python3 test_module.py','passed')])])
        self.assertEqual(adoption.verify(d, json.dumps(evidence)), 'verified')
        self.assertEqual(d.load('verified'), ['U2', self.base, audit])
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.begin('code'), audit)
        diff = d.review_patch_path().read_text()
        self.assertIn('x = 2', diff)
        self.assertNotIn('Three, amended.', diff)
        clean = dict(coverage_complete=True, blockers=[], findings=[], summary='Current tree clean')
        with self.assertRaisesRegex(ValueError, 'omitted a disposition'):
            d.review_action(audit, clean)
        fid, = adoption.findings_ids(adoption.active(d))
        clean['summary'] += f'\nAdopted finding {fid}: resolved by the imported change and fresh verification.'
        self.assertEqual(d.review_action(audit, clean), 'clean')
        self.assertEqual(d.advance_continued(), 'again')
        self.assertEqual(d.select()['scope'], 'U3')
        self.assertEqual(d.implementation_route(), 'implement')

    def test_intake_retries_after_audit_without_a_second_commit(self):
        dest = self._replay()
        with patch.object(d, 'store', wraps=d.store) as store:
            def crash(key, value):
                if key == 'adoption':
                    raise OSError('fixture lost intake after commit')
                d_store(key, value)
            d_store = store._mock_wraps
            store.side_effect = crash
            with self.assertRaisesRegex(OSError, 'lost intake'):
                d.init()
        audit = d.head()
        self.assertNotEqual(audit, dest)
        d.init()
        self.assertEqual(d.head(), audit)
        self.assertEqual(d.git('rev-list','--count',f'{dest}..HEAD'), '1')

    def test_intake_retries_after_staging_the_exact_audit(self):
        dest = self._replay()
        with patch('adoption_run._land_audit', side_effect=OSError('fixture stopped before commit')):
            with self.assertRaisesRegex(OSError, 'before commit'):
                d.init()
        self.assertEqual(d.head(), dest)
        d.init()
        self.assertEqual(d.git('rev-list', '--count', f'{dest}..HEAD'), '1')

    def test_audit_hook_failure_does_not_publish_any_checkpoint(self):
        dest = self._replay()
        hook = Path(d.git('rev-parse','--git-path','hooks/pre-commit'))
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaises(d.subprocess.CalledProcessError):
            d.init()
        self.assertEqual(d.head(), dest)
        self.assertFalse(d.file_for('adoption').exists())
        with self.assertRaisesRegex(ValueError, 'previously failed'):
            d.init()

    def test_token_parsing_is_strict(self):
        with self.assertRaisesRegex(ValueError, 'invalid adoption token'):
            adoption._decode('adopt1.!')
