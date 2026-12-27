"""Exercise the actual module lifecycle, including the read-only screening CLI."""
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_execute_plan as fixture
import test_implement_context as context

d = fixture.d


class SimplifyStageTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    proposal = fixture.ExecutePlanTest.proposal
    _commit_plan_and_config = context.ImplementContextTest._commit_plan_and_config

    def start(self, *, ce=True, source='answer = 42\n' * 10):
        rev = self._commit_plan_and_config(context.MULTI_UNIT_PLAN,
                                           'template = "compound-engineering"\n' if ce else None)
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        ctx = d.select()
        self.assertEqual(d.implementation_route(), 'implement')
        Path('parser.py').write_text(source)
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement parser')
        handoff = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[
            dict(decision='parser', evidence='verified', routing='proceeded-and-flagged')]) if ce else None
        ev = [dict(
            target='U1',
            behavior_changed=True,
            existing_tests_inspected=[],
            tests_added_or_changed=[],
            tests_reused_unchanged=[],
            red_or_characterization=None,
            commands_run=[dict(command='python3 -m py_compile parser.py', outcome='ok', status='passed')],
            exception_reason='minimal fixture module',
        )]
        d.impl_verified(dict(status='complete', not_published=True, behavior_change=True,
                             verification='tested', verification_evidence=ev,
                             skills=['compound-engineering 1 (ce-work)'] if ce else [], blocker=None, handoff=handoff))
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.implementation_route(), 'simplify')
        return ctx

    def test_generic_read_only_screen_then_skip(self):
        with patch.object(d, 'verify', wraps=d.verify) as verify:
            self.start(ce=False)
            before = {p: p.read_bytes() for p in self.out.iterdir() if p.is_file()}
            result = subprocess.check_output([sys.executable, str(d.HOME / 'scripts/execute_plan.py'), 'simplify-screen'])
            self.assertEqual(json.loads(result)['action'], 'skip')
            self.assertEqual(before, {p: p.read_bytes() for p in self.out.iterdir() if p.is_file()})
            self.assertEqual(d.simplify_route(), 'skip')
            d.simplify_skip()
            self.assertEqual(d.load('simplify')['status'], 'skipped')
            self.assertEqual(d.implementation_route(), 'review')
            self.assertEqual(d.simplify_skip(), 'verified')  # replay after promotion
            self.assertEqual(verify.call_count, 1)

    def test_advance_drops_checkpoint_but_keeps_journal(self):
        ctx = self.start(ce=False)
        d.simplify_route()
        d.simplify_skip()
        sha = d.begin('code')
        self.assertEqual(d.review_action(sha, fixture.ExecutePlanTest.report(self)), 'clean')
        self.assertEqual(d.advance(ctx['scope']), 'again')
        self.assertIn('Simplify: skipped', d.code_journal().read_text())
        self.assertFalse(d.file_for('impl-handoff').exists())
        d.select()
        Path('cli.py').write_text('pass\n')
        d.git('add', 'cli.py')
        d.git('commit', '-qm', 'CLI')
        d.impl_verified(dict(
            status='complete', not_published=True, behavior_change=True,
            verification='tests',
            verification_evidence=[dict(
                target='U2,U3',
                behavior_changed=True,
                existing_tests_inspected=[],
                tests_added_or_changed=[],
                tests_reused_unchanged=[],
                red_or_characterization=None,
                commands_run=[dict(command='python3 -m py_compile cli.py', outcome='ok', status='passed')],
                exception_reason='minimal fixture module',
            )],
            skills=[], blocker=None, handoff=None,
        ))
        self.assertEqual(d.simplify_route(), 'skip')

    def test_no_op_reuses_checks(self):
        self.run_pass(False)

    def test_applied_requires_fresh_checks(self):
        self.run_pass(True)

    def run_pass(self, changed):
        with patch.object(d, 'verify', wraps=d.verify) as verify:
            ctx = self.start()
            original = d.head()
            self.assertEqual(d.simplify_route(), 'run')
            with self.assertRaises(ValueError):
                d.simplify_skip()
            prompt = d.workflow_stage('simplify')
            self.assertIn(f"{ctx['base']}..{original}", prompt)
            self.assertIn('size-cutoff:30', prompt)
            if changed:
                Path('parser.py').write_text('answer = 42\n')
                d.git('commit', '-qam', 'remove duplicates')
            d.simplified(dict(status='complete', not_published=True, changed=changed, mode_used='single-pass',
                              summary='checked', skills=['compound-engineering 1 (ce-simplify-code)'], blocker=None))
            self.assertEqual(verify.call_count, 2 if changed else 1)
        self.assertEqual(d.load('verified'), [ctx['scope'], ctx['base'], d.head()])
        self.assertEqual(d.implementation_route(), 'review')
        self.assertIn('proceeded-and-flagged', d.workflow_stage('code_review'))
        self.assertIn('Simplify: ' + ('applied' if changed else 'no_op'), d.versions('code', ctx['scope'], {}))
        self.assertIn('Settled conflict: proceeded-and-flagged', d.versions('code', ctx['scope'], {}))
        self.assertEqual(len(d.load('implemented')[1]), 2)

    def test_interrupted_retry_does_not_reuse_failed_handoff(self):
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['false'])):
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                self.start(ce=False)
        self.assertTrue(d.file_for('impl-handoff').exists())
        d.sd.prepare_stage_resume(d, resume_from='implement')
        Path('parser.py').write_text('answer = 42\n')
        d.git('commit', '-qam', 'repair')
        d.sd.record_stage_blocker(d, stage='modules.implement', category='unknown_state', reason='interrupted')
        self.assertEqual(d.sd.prepare_stage_resume(d)['resume_from'], 'modules.implement')
        self.assertEqual(d.implementation_route(), 'implement')

    def test_interrupted_waiver_cannot_dispatch(self):
        self.start()
        d.simplify_route()
        args = ['--skip-simplify', '--note', 'explicit waiver', '--authorized-by', 'Alice', '--context']
        token = d.sd.stage_status(d)['context']
        store = d.store

        def crash(key, value):
            if key == 'verified':
                raise OSError('interrupted')
            store(key, value)

        with patch.object(d, 'store', side_effect=crash), self.assertRaises(OSError):
            d.sd.resume_stage_cli(d, args + [token])
        for op in (d.simplify_route, d.implementation_route, lambda: d.workflow_stage('simplify')):
            with self.assertRaisesRegex(ValueError, 'waiver'):
                op()
        status = d.sd.stage_status(d)
        with self.assertRaises(ValueError):
            d.sd.resume_stage_cli(d, args + [token])
        d.sd.resume_stage_cli(d, args + [status['context']])
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.load('simplify')['status'], 'skipped_by_human')

    def test_resume_interrupted_promotion(self):
        self.start()
        d.simplify_route()
        Path('parser.py').write_text('answer = 42\n')
        d.git('commit', '-qam', 'refactor')
        store = d.store

        def crash(key, value):
            if key == 'simplify':
                raise OSError('stopped before publishing result')
            store(key, value)

        with patch.object(d, 'store', side_effect=crash), self.assertRaises(OSError):
            d.simplified(dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                              summary='checked', skills=['ce-simplify-code 1'], blocker=None))
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'modules.simplify_verified')
        with self.assertRaises(ValueError):
            d.sd.prepare_stage_resume(d, resume_from='simplify')
        d.sd.prepare_stage_resume(d)
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.load('simplify')['status'], 'applied')

    def test_reject_existing_unsafe_proof_paths(self):
        from simplify_gates import _proof_path
        Path('unsafe;name.py').touch()
        Path('folder').mkdir()
        for name in ('unsafe;name.py', 'folder/../unsafe;name.py', 'folder/../' + str(self.plan)):
            self.assertTrue(Path(name).is_file())
            with self.assertRaisesRegex(ValueError, 'unsafe proof_tests'):
                _proof_path(name)

    def test_changed_config_cannot_redirect_simplification(self):
        self.start()
        d.simplify_route()
        saved = d.load('simplify-screen')
        Path(d.CONFIG).write_text('[stages]\nsimplify = "changed method"\n')
        d.git('commit', '-qam', 'unexpected configuration change')
        for op in (d.implementation_route, d.simplify_route, lambda: d.workflow_stage('simplify')):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, 'protected'):
                op()
        self.assertEqual(d.load('simplify-screen'), saved)
        self.assertFalse(d.file_for('verified').exists())

    def test_resume_checks_actual_configuration_not_only_git_status(self):
        self.start()
        d.simplify_route()
        d.sd.prepare_stage_resume(d, resume_from='simplify')
        d.git('update-index', '--assume-unchanged', d.CONFIG)
        Path(d.CONFIG).write_text('[stages]\nsimplify = "unexpected method"\n')
        self.assertFalse(d.dirty())
        for op in (d.implementation_route, d.simplify_route, lambda: d.workflow_stage('simplify')):
            with self.subTest(op=op), self.assertRaisesRegex(ValueError, 'changed since approved'):
                op()

    def test_review_cannot_start_before_promotion(self):
        self.start()
        with self.assertRaisesRegex(ValueError, 'verified'):
            d.begin('code')

    def test_human_waiver_before_screen_node_retains_evidence(self):
        ctx = self.start()
        token = d.sd.stage_status(d)['context']
        d.sd.resume_stage_cli(d, ['--skip-simplify', '--context', token, '--note', 'approved',
                                  '--authorized-by', 'Owner', '--executed-by', 'Assistant'])
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.load('simplify-screen')['action'], 'run')
        self.assertIn('skipped_by_human', d.versions('code', ctx['scope'], {}))

    def test_explicit_retry_after_failed_checks_can_return_to_simplifier(self):
        self.start()
        self.assertEqual(d.simplify_route(), 'run')
        Path('parser.py').write_text('answer = 42\n')
        d.git('commit', '-qam', 'partial refactor')
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['false'])):
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                d.simplified(dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                                  summary='checked', skills=['ce-simplify-code 1'], blocker=None))
        self.assertFalse(d.file_for('verified').exists())
        d.sd.prepare_stage_resume(d, resume_from='simplify', note='repair failing check')
        self.assertEqual(d.simplify_route(), 'run')
        self.assertIn('impl_head', d.workflow_stage('simplify'))

    def test_agent_and_driver_blocker_attribution(self):
        import run_watch as rw
        blocker = {'stage': 'modules.simplify', 'module': 'U1'}
        self.assertTrue(rw.stage_blocker_applies('modules.simplify', '', blocker, 'U1'))
        self.assertFalse(rw.stage_blocker_applies('modules.simplify', '', blocker, 'U2'))
        self.assertTrue(rw.stage_blocker_applies('modules.simplify_verified', 'diagnostics=x', blocker, 'U1'))
        self.assertFalse(rw.stage_blocker_applies('modules.simplify_verified', '', blocker, 'U1'))

    def test_dirty_or_blocked_checkpoint_cannot_skip(self):
        ctx = self.start(ce=False)
        self.assertEqual(d.simplify_route(), 'skip')
        Path('dirty').touch()
        with self.assertRaises(ValueError):
            d.simplify_skip()
        Path('dirty').unlink()
        d.sd.record_stage_blocker(d, stage='modules.simplify', module=ctx['scope'],
                                  category='human_decision_required', reason='ask', questions=['Why?'], base=ctx['base'])
        for operation in (d.implementation_route, d.simplify_route, d.simplify_skip):
            with self.assertRaisesRegex(ValueError, 'human'):
                operation()
        self.assertFalse(d.file_for('verified').exists())
