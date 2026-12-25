"""Tests for diagnosable, resumable stage blockers (structured and unstructured executors)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d  # noqa: E402
import stage_diagnostics as sd  # noqa: E402


DRIVER = Path(__file__).resolve().parents[1] / 'scripts' / 'execute_plan.py'
WORKFLOW_YAML = Path(__file__).resolve().parents[1] / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml'


class StageDiagnosticsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        isolate_fixture_env(os.environ)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = Path.cwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, old)
        d.git('init', '-qb', 'fixture')
        d.git('config', 'user.name', 'Test')
        d.git('config', 'user.email', 'test@example.invalid')
        self.plan = Path('docs/dev/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        Path(d.CE_CONFIG).parent.mkdir()
        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\n')
        self.plan.write_text('### U1. First unit\n\n### U2. Second unit\n')
        d.git('add', '.')
        d.git('commit', '-qm', 'initial plan')
        self.sha = d.git('rev-parse', 'HEAD')
        d.git('switch', '-qc', d.branch(self.plan, self.sha))
        out = tempfile.TemporaryDirectory(dir=Path(tmp.name).parent)
        self.addCleanup(out.cleanup)
        self.out = Path(out.name)
        mod = patch.dict(
            os.environ,
            INPUTS_PLAN=str(self.plan),
            INPUTS_REV=self.sha,
            ARTIFACTS_DIR=str(self.out),
        )
        mod.start()
        self.addCleanup(mod.stop)
        d.init()

    def report(self, **changes):
        return dict(
            {
                'coverage_complete': True,
                'findings': [],
                'blockers': [],
                'missing_tasks': [],
                'decisions': [],
                'prerequisites': [],
                'summary': 'clean review',
                'skills': ['fixture-reviewer 1.0'],
            },
            **changes,
        )

    def complete_plan_review_and_partition(self, *groups):
        """Run clean plan review and module partition once; return partition SHA."""
        plan_sha = d.begin('plan')
        rcpt = d.review_receipt('plan', plan_sha, self.report())
        self.assertEqual(d.finish('plan', plan_sha, rcpt), 'clean')
        rev = d.sizing_base()
        modules = [
            {'refs': g.split(','), 'reason': f'scope {g}', 'acceptance': f'{g} passes'}
            for g in (groups or ('U1', 'U2'))
        ]
        d.prepare({'modules': modules}, rev)
        return d.load('partition')['partition_sha']

    def run_cli(self, *args, stdin_text=None):
        return subprocess.run(
            [sys.executable, str(DRIVER), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=os.environ,
        )

    def test_distinct_failure_modes_never_conflate_into_vague_error(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()

        # 1. Explicit structured missing_input blocker
        blocked_receipt = {
            'status': 'blocked',
            'not_published': True,
            'verification': 'missing fixtures/token.json',
            'skills': ['worker 1.0'],
            'blocker': {
                'category': 'missing_input',
                'reason': 'Required input fixtures/token.json is absent',
                'questions': [],
                'unblock_condition': 'Provide fixtures/token.json and resume modules.implement',
                'retryable': False,
            },
        }
        with self.assertRaisesRegex(ValueError, r'implementation blocked \[missing_input / 输入缺失\]'):
            d.implemented(blocked_receipt)
        rec1 = d.load('stage-blocker')
        self.assertEqual(rec1['category'], 'missing_input')
        self.assertEqual(rec1['stage'], 'modules.implement')
        self.assertEqual(rec1['module'], 'U1,U2')
        self.assertEqual(rec1['attempt'], 1)
        self.assertEqual(rec1['reason'], 'Required input fixtures/token.json is absent')
        self.assertEqual(rec1['resume_from'], 'modules.implement')
        self.assertFalse(rec1['retry_policy']['safe_to_retry'])
        self.assertEqual(rec1['raw_receipt'], blocked_receipt)
        self.assertTrue(Path(rec1['evidence_file']).is_file())

        # 2. not_published=False -> distinct verification_failed (not conflated with blocked or missing verification)
        with self.assertRaisesRegex(ValueError, r'implementation blocked \[verification_failed / 验证失败\].*not_published=false'):
            d.implemented({'status': 'complete', 'not_published': False, 'verification': 'tests passed', 'skills': []})
        rec2 = d.load('stage-blocker')
        self.assertEqual(rec2['category'], 'verification_failed')
        self.assertEqual(rec2['stage'], 'modules.verified')
        self.assertEqual(rec2['attempt'], 1)
        self.assertEqual(len(rec2['history']), 1)
        self.assertEqual(rec2['history'][0]['category'], 'missing_input')

        # 3. Missing verification string -> distinct missing_input
        with self.assertRaisesRegex(ValueError, r'implementation blocked \[missing_input / 输入缺失\].*without verification evidence'):
            d.implemented({'status': 'complete', 'not_published': True, 'verification': '   ', 'skills': []})
        rec3 = d.load('stage-blocker')
        self.assertEqual(rec3['category'], 'missing_input')
        self.assertEqual(rec3['stage'], 'modules.verified')
        self.assertEqual(rec3['attempt'], 2)

        # 4. Contradictory complete + non-null blocker -> unknown_state
        with self.assertRaisesRegex(ValueError, r'implementation blocked \[unknown_state / 状态不明，需检查\].*contradictory'):
            d.implemented({
                'status': 'complete',
                'not_published': True,
                'verification': 'ok',
                'skills': [],
                'blocker': {
                    'category': 'environment_unavailable',
                    'reason': 'contradiction',
                    'questions': [],
                    'unblock_condition': None,
                    'retryable': None,
                },
            })
        self.assertFalse(d.file_for('verified').exists())

    def test_retry_policy_only_allows_bounded_transient_env_on_clean_tree(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()

        transient = {
            'status': 'blocked',
            'not_published': True,
            'verification': 'registry 503 timeout',
            'skills': [],
            'blocker': {
                'category': 'environment_unavailable',
                'reason': 'Transient upstream registry 503 timeout',
                'questions': [],
                'unblock_condition': None,
                'retryable': True,
            },
        }
        # Attempt 1 & 2 on clean tree -> safe_to_retry True
        for expected_attempt in (1, 2):
            with self.assertRaises(ValueError):
                d.implemented(transient)
            rec = d.load('stage-blocker')
            self.assertEqual(rec['attempt'], expected_attempt)
            self.assertTrue(rec['retry_policy']['safe_to_retry'])
            self.assertEqual(rec['retry_policy']['max_retries'], sd.MAX_SAFE_RETRIES)

        # Attempt 3 exceeds safe retry budget -> safe_to_retry False
        with self.assertRaises(ValueError):
            d.implemented(transient)
        rec3 = d.load('stage-blocker')
        self.assertEqual(rec3['attempt'], 3)
        self.assertFalse(rec3['retry_policy']['safe_to_retry'])
        self.assertIn('budget exhausted', rec3['retry_policy']['retry_reason'])

        # Persistent environment error (not installed) -> never safe_to_retry
        with self.assertRaises(ValueError):
            d.implemented({
                'status': 'blocked',
                'not_published': True,
                'verification': 'cargo: command not found',
                'skills': [],
                'blocker': {
                    'category': 'environment_unavailable',
                    'reason': 'cargo: command not found',
                    'questions': [],
                    'unblock_condition': 'Install Rust toolchain',
                    'retryable': False,
                },
            })
        self.assertFalse(d.load('stage-blocker')['retry_policy']['safe_to_retry'])

        # Dirty tree makes even transient environment error non-retryable
        Path('partial.txt').write_text('wip\n')
        with self.assertRaises(ValueError):
            d.implemented(transient)
        dirty_rec = d.load('stage-blocker')
        self.assertFalse(dirty_rec['retry_policy']['safe_to_retry'])
        self.assertTrue(dirty_rec['observed_git']['dirty'])
        self.assertEqual(dirty_rec['observed_git']['untracked_paths'], ['partial.txt'])

        # Non-ancestor HEAD (base_is_ancestor=False) is never safe_to_retry
        non_anc_policy = sd.compute_retry_policy(
            'environment_unavailable',
            {
                'protected_paths': [],
                'base': 'a' * 40,
                'base_is_ancestor': False,
                'dirty': False,
                'commits_ahead': None,
            },
            attempt=1,
            retryable_hint=True,
            reason='Transient 503 timeout',
        )
        self.assertFalse(non_anc_policy['safe_to_retry'])

    def test_scope_read_failure_cannot_consume_decision(self):
        self.complete_plan_review_and_partition('U1,U2')
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.select')
        d.select()
        load = d.load
        for failure in (OSError('offline'), []):
            def read(key):
                if key != 'scope':
                    return load(key)
                if isinstance(failure, Exception):
                    raise failure
                return failure

            with patch.object(d, 'load', read):
                sd.record_stage_blocker(d, stage='modules.implement', module='U1,U2',
                                        category='human_decision_required', reason='choose')
                with self.assertRaisesRegex(ValueError, 'restore.*scope'):
                    sd.prepare_stage_resume(d, note='KEEP_V1')
                self.assertTrue(d.file_for('stage-blocker').exists())
        sd.prepare_stage_resume(d, note='KEEP_V1')
        self.assertIn('KEEP_V1', d.workflow_stage('implement'))

    def test_review_decision_survives_resume_and_quota_retry_until_findings_are_accepted(self):
        self.complete_plan_review_and_partition('U1,U2')
        ctx = d.select()
        Path('feature.txt').write_text('feature')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'implement feature')
        d.implemented(dict(status='complete', not_published=True, verification='ok'))
        reviewed = d.begin('code')
        stage = 'modules.review_code.code_review'
        sd.record_stage_failure_cli(d, [stage, '--question', 'Keep legacy mode?'])
        with self.assertRaisesRegex(ValueError, 'needs --note'):
            sd.prepare_stage_resume(d)
        sd.prepare_stage_resume(d, note='Keep it for v1')
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                self.assertEqual(d.begin('code'), reviewed)
                prompt = d.workflow_stage('code_review')
                self.assertIn('Keep legacy mode?', prompt)
                self.assertIn('Keep it for v1', prompt)
            if not attempt:
                sd.record_stage_failure_cli(d, [stage, '--reason', 'quota exhausted'])
                sd.prepare_stage_resume(d)
        checkpoint = d.load('stage-resume')
        self.assertEqual((checkpoint['module'], checkpoint['base'], checkpoint['head']),
                         (ctx['scope'], ctx['base'], reviewed))
        with self.assertRaisesRegex(ValueError, 'review incomplete'):
            d.review_receipt('code', reviewed, self.report(missing_tasks=['reviewer offline']))
        fresh = self.report(findings=['fix a bug'])
        d.supply_review(d.recovery_context(), fresh)
        receipt = d.review_receipt('code', reviewed, fresh)
        replay = d.workflow_stage('code_review')
        self.assertIn('Keep legacy mode?', replay)
        self.assertIn('Keep it for v1', replay)
        self.assertEqual(d.review_action(reviewed, receipt), 'fix')
        self.assertFalse(d.file_for('stage-resume').exists())

    def test_human_decision_blocker_surfaces_questions_and_gates_resume(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()

        with self.assertRaisesRegex(ValueError, r'human_decision_required.*questions=Should token expiry be 15m or 24h\?'):
            d.implemented({
                'status': 'blocked',
                'not_published': True,
                'verification': 'Need token TTL choice',
                'skills': [],
                'blocker': {
                    'category': 'human_decision_required',
                    'reason': 'Plan leaves OAuth token TTL unspecified',
                    'questions': ['Should token expiry be 15m or 24h?', 'Should refresh rotation be strict?'],
                    'unblock_condition': None,
                    'retryable': False,
                },
            })

        rec = d.load('stage-blocker')
        self.assertEqual(rec['category'], 'human_decision_required')
        self.assertEqual(rec['decision_questions'], [
            'Should token expiry be 15m or 24h?',
            'Should refresh rotation be strict?',
        ])
        self.assertFalse(rec['retry_policy']['safe_to_retry'])

        # Blind re-dispatch is blocked until the human records a decision
        with self.assertRaisesRegex(ValueError, r'resume blocked pending human decision'):
            d.implementation_route()

        # resume-stage without --note is also rejected for human_decision_required
        with self.assertRaisesRegex(ValueError, r'needs --note'):
            sd.prepare_stage_resume(d)

        # Recording the human decision unblocks resume and passes the decision to implement stage text
        resumed = sd.prepare_stage_resume(d, resume_from='implement', note='Use 15m TTL with strict refresh rotation')
        self.assertEqual(resumed['resume_from'], 'modules.implement')
        self.assertEqual(d.implementation_route(), 'implement')
        stage_text = d.workflow_stage('implement')
        self.assertIn('Use 15m TTL with strict refresh rotation', stage_text)

    def test_acceptance_structured_blocker_executor_resumes_preserving_edits_and_completed_stages(self):
        """Acceptance executor #1: structured blocker -> supply input -> resume without re-running plan/partition or overwriting edits."""
        calls = {'plan_review': 0, 'size_modules': 0, 'implement': 0, 'code_review': 0}

        # Complete plan review and module partition once
        plan_sha = d.begin('plan')
        calls['plan_review'] += 1
        d.finish('plan', plan_sha, d.review_receipt('plan', plan_sha, self.report()))
        sizing_sha = d.sizing_base()
        calls['size_modules'] += 1
        d.prepare(
            {'modules': [
                {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'u1 ok'},
                {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'u2 ok'},
            ]},
            sizing_sha,
        )

        # Structured test executor: blocks on attempt 1 due to missing external input after writing partial work
        required_input = self.out / 'external-schema.json'

        def structured_executor():
            calls['implement'] += 1
            if not required_input.exists():
                # Partial work created before discovering missing input
                Path('u1.txt').write_text('partial-preserved-work\n')
                return {
                    'status': 'blocked',
                    'not_published': True,
                    'verification': 'blocked waiting for external-schema.json',
                    'skills': ['structured-executor 1.0'],
                    'blocker': {
                        'category': 'missing_input',
                        'reason': 'external-schema.json not found',
                        'questions': [],
                        'unblock_condition': 'Create external-schema.json and resume U1 implementation',
                        'retryable': False,
                    },
                }
            # On resume, verify prior partial edit was NOT overwritten, then append and commit
            self.assertEqual(Path('u1.txt').read_text(), 'partial-preserved-work\n')
            Path('u1.txt').write_text(Path('u1.txt').read_text() + 'completed-with-schema\n')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'complete U1 after unblocking')
            return {
                'status': 'complete',
                'not_published': True,
                'verification': 'u1 tests pass with external-schema.json',
                'skills': ['structured-executor 1.0'],
                'blocker': None,
            }

        # Run U1 attempt 1 -> blocked
        ctx = d.select()
        self.assertEqual(ctx['scope'], 'U1')
        self.assertEqual(d.implementation_route(), 'implement')
        with self.assertRaisesRegex(ValueError, r'implementation blocked \[missing_input / 输入缺失\]'):
            d.implemented(structured_executor())

        # Diagnostics preserved; U1 NOT verified and NOT completed
        status = sd.stage_status(d)
        self.assertTrue(status['plan_review_completed'])
        self.assertTrue(status['partition_completed'])
        self.assertEqual(status['completed_modules'], [])
        self.assertIsNone(status['verified'])
        self.assertEqual(status['first_unverified_step'], 'modules.implement')
        self.assertEqual(status['active_blocker']['category'], 'missing_input')
        self.assertTrue(status['observed_git']['dirty'])
        self.assertEqual(status['observed_git']['untracked_paths'], ['u1.txt'])
        with self.assertRaises(ValueError):
            d.advance('U1')
        self.assertIn('- Status: Pending', Path('docs/dev/plans/feature-plan-modules.md').read_text())

        # Blind resume without inspecting dirty tree fails closed
        with self.assertRaisesRegex(ValueError, 'dirty module'):
            d.implementation_route()

        # Supply missing input, inspect & prepare resume (preserving u1.txt untouched!)
        required_input.write_text('{"version": 1}\n')
        res = self.run_cli('resume-stage', '--from', 'implement', '--note', 'external-schema.json supplied')
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(Path('u1.txt').read_text(), 'partial-preserved-work\n')

        # Resume directly from modules loop (no re-run of plan review or partitioning!)
        self.assertEqual(d.select()['scope'], 'U1')
        self.assertEqual(d.implementation_route(), 'implement')
        self.assertIn('Preserve', d.workflow_stage('implement').replace('preserve', 'Preserve'))
        self.assertEqual(d.implemented(structured_executor()), 'verified')

        # Still NOT marked completed before code review passes!
        with self.assertRaises(ValueError):
            d.advance('U1')

        # Code review passes cleanly -> only now is U1 marked completed
        reviewed = d.begin('code')
        calls['code_review'] += 1
        self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
        self.assertEqual(d.advance('U1'), 'again')

        self.assertEqual(calls, {'plan_review': 1, 'size_modules': 1, 'implement': 2, 'code_review': 1})
        self.assertEqual(Path('u1.txt').read_text(), 'partial-preserved-work\ncompleted-with-schema\n')
        modules_doc = Path('docs/dev/plans/feature-plan-modules.md').read_text()
        self.assertEqual(modules_doc.count('- Status: Completed'), 1)
        # U2 and Whole-plan acceptance both stay Pending until U2 and final review complete.
        self.assertEqual(modules_doc.count('- Status: Pending'), 2)

    def test_acceptance_unstructured_exit_code_and_log_executor_dirty_and_committed_resume(self):
        """Acceptance executor #2: unstructured exit-code + log-only executor -> unknown_state -> resume without overwriting or skipping verification/review."""
        # Configure a real driver verification rule that checks an environment marker file
        env_ready = self.out / 'env-ready.flag'
        check_script = self.out / 'verify_env.py'
        check_script.write_text(
            'from pathlib import Path\n'
            'import sys\n'
            f'if not Path({str(env_ready)!r}).exists():\n'
            '    print("ENV ERROR: runtime dependency missing", file=sys.stderr)\n'
            '    sys.exit(2)\n'
            'print("verify_env ok")\n'
        )
        Path('.execute-plan').mkdir()
        Path(d.CONFIG).write_text(
            f'[[verify]]\npaths = ["*.txt"]\nrun = [{json.dumps(sys.executable)}, {json.dumps(str(check_script))}]\n'
        )
        d.git('add', d.CONFIG)
        d.git('commit', '-qm', 'add verify config')
        new_sha = d.head()
        os.environ['INPUTS_REV'] = new_sha
        d.git('switch', '-qc', d.branch(self.plan, new_sha))
        d.init()

        calls = {'plan_review': 0, 'size_modules': 0, 'implement': 0}

        plan_sha = d.begin('plan')
        calls['plan_review'] += 1
        d.finish('plan', plan_sha, d.review_receipt('plan', plan_sha, self.report()))
        sizing_sha = d.sizing_base()
        calls['size_modules'] += 1
        d.prepare(
            {'modules': [
                {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'u1 ok'},
                {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'u2 ok'},
            ]},
            sizing_sha,
        )

        # --- Sub-scenario A: Unstructured executor exits non-zero with plain log & partial dirty edit on U1 ---
        d.select()
        self.assertEqual(d.implementation_route(), 'implement')
        calls['implement'] += 1
        Path('u1.txt').write_text('unstructured-partial-edit\n')
        log_file = self.out / 'raw-executor.log'
        log_file.write_text('step 1 ok\nFATAL: backend daemon socket missing (exit 42)\n')

        # Record failure via CLI (simulating an executor that has only exit code + log file, no JSON)
        rec_proc = self.run_cli(
            'record-stage-failure', 'modules.implement',
            '--exit-code', '42',
            '--log-file', str(log_file),
        )
        self.assertEqual(rec_proc.returncode, 0, rec_proc.stderr)
        rec = json.loads(rec_proc.stdout)
        self.assertEqual(rec['category'], 'unknown_state')
        self.assertEqual(rec['category_label'], '状态不明，需检查')
        self.assertEqual(rec['process']['exit_code'], 42)
        self.assertIn('backend daemon socket missing', rec['process']['stdout'])
        self.assertTrue(Path(rec['evidence_file']).is_file())
        self.assertTrue(rec['observed_git']['dirty'])
        self.assertEqual(rec['observed_git']['untracked_paths'], ['u1.txt'])
        self.assertFalse(rec['retry_policy']['safe_to_retry'])
        # Never guessed success or marked completed
        self.assertFalse(d.file_for('verified').exists())
        with self.assertRaises(ValueError):
            d.advance('U1')

        # Blind re-dispatch fails closed due to dirty worktree
        with self.assertRaisesRegex(ValueError, 'dirty module checkout'):
            d.implementation_route()

        # An explicit retry must preserve both the previous stop and any new raw output.
        retry = self.run_cli('resume-stage', '--from', 'implement', '--note', 'inspected preserved edits')
        self.assertEqual(retry.returncode, 0, retry.stderr)
        raw_impl = self.run_cli('impl-verified', stdin_text='plain stdout crash log\nno json here\n')
        self.assertNotEqual(raw_impl.returncode, 0)
        self.assertIn('unknown_state', raw_impl.stderr)
        self.assertIn('状态不明，需检查', raw_impl.stderr)
        blocker_after_raw = d.load('stage-blocker')
        self.assertEqual(blocker_after_raw['category'], 'unknown_state')
        self.assertIn('plain stdout crash log', blocker_after_raw['raw_output'])
        self.assertEqual(len(blocker_after_raw['history']), 1)

        # Operator inspects scene, fixes environment, resumes from implement WITHOUT overwriting u1.txt
        status_proc = self.run_cli('stage-status')
        self.assertEqual(status_proc.returncode, 0, status_proc.stderr)
        status_json = json.loads(status_proc.stdout)
        self.assertEqual(status_json['first_unverified_step'], 'modules.implement')
        self.assertEqual(status_json['active_blocker']['category'], 'unknown_state')

        env_ready.write_text('ok\n')
        resume_proc = self.run_cli('resume-stage', '--from', 'implement', '--note', 'daemon restored')
        self.assertEqual(resume_proc.returncode, 0, resume_proc.stderr)
        self.assertEqual(Path('u1.txt').read_text(), 'unstructured-partial-edit\n')

        # Same executor continues from preserved u1.txt, commits, passes verification and clean review
        self.assertEqual(d.select()['scope'], 'U1')
        self.assertEqual(d.implementation_route(), 'implement')
        calls['implement'] += 1
        Path('u1.txt').write_text(Path('u1.txt').read_text() + 'u1-finished\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'finish U1')
        self.assertEqual(d.implemented({'status': 'complete', 'not_published': True, 'verification': 'u1 ok'}), 'verified')
        self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')
        self.assertEqual(d.advance('U1'), 'again')

        # --- Sub-scenario B: Unstructured executor commits U2 cleanly, then verification/exit fails before verified ---
        env_ready.unlink()  # Break environment again
        d.select()
        self.assertEqual(d.implementation_route(), 'implement')
        calls['implement'] += 1
        Path('u2.txt').write_text('u2-committed-work\n')
        d.git('add', 'u2.txt')
        d.git('commit', '-qm', 'implement U2')
        u2_commit = d.head()

        # Verification command fails (exit 2) -> verification_failed with captured exit code & stderr
        with self.assertRaisesRegex(ValueError, r'implementation blocked \[verification_failed / 验证失败\]'):
            d.impl_verified(dict(status='complete', not_published=True, behavior_change=False,
                                 verification='ran locally', verification_evidence=[],
                                 skills=[], blocker=None, handoff=None))
        v_rec = d.load('stage-blocker')
        self.assertEqual(v_rec['category'], 'verification_failed')
        self.assertEqual(v_rec['process']['exit_code'], 2)
        self.assertIn('runtime dependency missing', v_rec['process']['stderr'])
        self.assertEqual(v_rec['observed_git']['commits_ahead'], 1)
        self.assertFalse(v_rec['observed_git']['dirty'])
        self.assertIsNone(sd.stage_status(d)['verified'])

        # Attempting resume-stage --from verified while environment is still broken MUST fail closed
        still_broken = self.run_cli('resume-stage', '--from', 'verified')
        self.assertNotEqual(still_broken.returncode, 0)
        self.assertIsNone(sd.stage_status(d)['verified'])

        # Fix environment, then resume directly from verified (does NOT re-run implement, plan_review, or size_modules!)
        env_ready.write_text('restored\n')
        verified_res = self.run_cli('resume-stage', '--from', 'verified', '--note', 'env restored')
        self.assertEqual(verified_res.returncode, 0, verified_res.stderr)
        verified_json = json.loads(verified_res.stdout)
        self.assertEqual(verified_json['status'], 'impl_verified')
        self.assertEqual(verified_json['next_step'], 'modules.simplify_route')
        with patch.dict(os.environ):
            os.environ.pop('INPUTS_REV')
            os.environ.pop('INPUTS_PLAN')
            status = self.run_cli('stage-status')
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)['impl_verified'][2], u2_commit)
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        self.assertEqual(d.head(), u2_commit)
        self.assertEqual(Path('u2.txt').read_text(), 'u2-committed-work\n')

        # implementation_route now goes straight to review (skipping implement!)
        self.assertEqual(d.select()['scope'], 'U2')
        self.assertEqual(d.implementation_route(), 'review')
        # Still cannot mark U2 completed before clean code review
        with self.assertRaises(ValueError):
            d.advance('U2')

        # Complete code review cleanly -> U2 completes without re-running implement, plan_review, or size_modules
        self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')
        self.assertEqual(d.advance('U2'), 'done')
        self.assertEqual(calls, {'plan_review': 1, 'size_modules': 1, 'implement': 3})

    def test_worktree_tamper_after_resume_stage_fails_closed(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        Path('wip.txt').write_text('inspected-version\n')
        with self.assertRaises(ValueError):
            d.implemented({'status': 'blocked', 'not_published': True, 'verification': 'missing env var'})
        sd.prepare_stage_resume(d, resume_from='implement')
        # Modify worktree after resume-stage without re-inspecting -> must fail closed!
        Path('wip.txt').write_text('unexpected-uninspected-change\n')
        with self.assertRaisesRegex(ValueError, 'inspected worktree changed since resume-stage'):
            d.implementation_route()

    def test_new_blocker_invalidates_prior_stage_resume_checkpoint(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        # First stop on clean tree -> resume-stage writes stage-resume checkpoint
        with self.assertRaises(ValueError):
            d.implemented('non-json crash output')
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertTrue(d.file_for('stage-resume').exists())
        # Second attempt hits human_decision_required on the SAME clean tree -> must invalidate old checkpoint!
        with self.assertRaises(ValueError):
            d.implemented({
                'status': 'blocked',
                'not_published': True,
                'verification': 'need confirmation',
                'skills': [],
                'blocker': {
                    'category': 'human_decision_required',
                    'reason': 'Choose pagination strategy',
                    'questions': ['Cursor or offset pagination?'],
                    'unblock_condition': None,
                    'retryable': False,
                },
            })
        self.assertFalse(d.file_for('stage-resume').exists())
        with self.assertRaisesRegex(ValueError, 'resume blocked pending human decision'):
            d.implementation_route()

    def test_final_review_fix_blocker_supports_resume_stage(self):
        self.complete_plan_review_and_partition('U1', 'U2')
        for unit in ('U1', 'U2'):
            d.select()
            target = Path(f'{unit.lower()}.txt')
            target.write_text(f'{unit}\n')
            d.git('add', str(target))
            d.git('commit', '-qm', f'implement {unit}')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': f'{unit} ok'})
            self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')
            d.advance(unit)
        self.assertEqual(d.final_scope(), 'required')
        # Round 1 fix commit so code-commit exists, then Round 2 fix_code blocks with dirty edits!
        r1_sha = d.begin('code')
        r1_report = self.report(findings=['round 1 integration fix'])
        self.assertEqual(d.review_action(r1_sha, r1_report), 'fix')
        Path('u1.txt').write_text('U1 round 1 fix\n')
        ev = d.check_fix(r1_sha, dict(complete=True, behavior_change=False, evidence='round 1 ok',
                                     verification_evidence=[], blocker=None))
        self.assertEqual(d.finish('code', r1_sha, r1_report, ev), 'again')

        reviewed = d.begin('code')
        r2_report = self.report(findings=['integration fix'])
        self.assertEqual(d.review_action(reviewed, r2_report), 'fix')
        Path('u1.txt').write_text('U1 integration fix wip\n')
        with self.assertRaisesRegex(ValueError, r'fix blocked \[environment_unavailable'):
            d.check_fix(reviewed, {
                'complete': False,
                'behavior_change': False,
                'evidence': 'integration runner unavailable',
                'verification_evidence': [],
                'blocker': {
                    'category': 'environment_unavailable',
                    'reason': 'Integration test daemon unavailable',
                    'questions': [],
                    'unblock_condition': None,
                    'retryable': False,
                },
            })
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'final_review.fix_code')
        # Blind final_scope and code_route fail closed before resume-stage
        with self.assertRaises(ValueError):
            d.final_scope()
        resumed = sd.prepare_stage_resume(d, note='Apply final integration fix')
        self.assertEqual(resumed['resume_from'], 'final_review.fix_code')
        self.assertEqual(Path('u1.txt').read_text(), 'U1 integration fix wip\n')
        # Drive the full resumed workflow route: final_scope -> code_route=='fix' -> fix_sha/fix_receipt -> workflow_stage('fix') -> check_fix -> finish!
        self.assertEqual(d.final_scope(), 'required')
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(d.fix_sha(), reviewed)
        self.assertEqual(d.fix_receipt(), r2_report)
        self.assertIn('Apply final integration fix', d.workflow_stage('fix'))
        ev = d.check_fix(reviewed, {
            'complete': True, 'behavior_change': False, 'evidence': 'integration fixed',
            'verification_evidence': [], 'blocker': None,
        })
        self.assertEqual(ev, 'integration fixed')
        self.assertEqual(d.finish('code', reviewed, r2_report, ev), 'again')
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertFalse(d.file_for('fix-receipt').exists())

    def test_retry_budget_and_non_retryable_enforced_at_implementation_route(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()

        # Clean-tree unknown_state blocks blind re-dispatch until resume-stage
        with self.assertRaises(ValueError):
            d.implemented('not valid json')
        with self.assertRaisesRegex(ValueError, 'resume blocked pending scene inspection'):
            d.implementation_route()
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.implementation_route(), 'implement')

        # Clean-tree missing_input blocks blind re-dispatch (non-retryable)
        with self.assertRaises(ValueError):
            d.implemented({
                'status': 'blocked',
                'not_published': True,
                'verification': 'missing api token',
                'skills': [],
                'blocker': {
                    'category': 'missing_input',
                    'reason': 'API_TOKEN missing',
                    'questions': [],
                    'unblock_condition': None,
                    'retryable': False,
                },
            })
        with self.assertRaisesRegex(ValueError, 'automatic retry not permitted'):
            d.implementation_route()
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.implementation_route(), 'implement')

    def test_transient_retry_budget_enforced_at_implementation_route(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        transient = {
            'status': 'blocked',
            'not_published': True,
            'verification': 'upstream 503',
            'skills': [],
            'blocker': {
                'category': 'environment_unavailable',
                'reason': 'Transient upstream 503 timeout',
                'questions': [],
                'unblock_condition': None,
                'retryable': True,
            },
        }
        for _ in (1, 2):
            with self.assertRaises(ValueError):
                d.implemented(transient)
            self.assertEqual(d.implementation_route(), 'implement')
        with self.assertRaises(ValueError):
            d.implemented(transient)
        with self.assertRaisesRegex(ValueError, 'automatic retry not permitted'):
            d.implementation_route()

    def test_tampered_config_still_reports_protected_paths_and_blocks_resume(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        # Corrupt working-tree .execute-plan/config.toml (invalid TOML) — protected_paths MUST NOT fail open to []!
        Path('.execute-plan').mkdir(exist_ok=True)
        Path(d.CONFIG).write_text('not valid [ toml ===\n')
        obs = sd.observe_git_state(d)
        self.assertIn(d.CONFIG, obs['protected_paths'])
        with self.assertRaises(ValueError):
            d.implemented({
                'status': 'blocked',
                'not_published': True,
                'verification': '503 timeout',
                'skills': [],
                'blocker': {
                    'category': 'environment_unavailable',
                    'reason': 'Transient 503 timeout',
                    'questions': [],
                    'unblock_condition': None,
                    'retryable': True,
                },
            })
        rec = d.load('stage-blocker')
        self.assertIn(d.CONFIG, rec['observed_git']['protected_paths'])
        self.assertFalse(rec['retry_policy']['safe_to_retry'])
        with self.assertRaisesRegex(ValueError, r'protected path\(s\) modified'):
            sd.prepare_stage_resume(d, resume_from='implement')
        # Restoring protected file allows resume
        Path(d.CONFIG).unlink()
        Path('.execute-plan').rmdir()
        resumed = sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(resumed['resume_from'], 'modules.implement')

    def test_unstructured_prepare_and_review_receipt_and_scope_guards(self):
        # 1. Plan review unstructured output records both recovery and stage-blocker, cleared on replay
        plan_sha = d.begin('plan')
        proc_plan = self.run_cli('review-receipt', 'plan', plan_sha, stdin_text='plain non-json plan review crash\n')
        self.assertNotEqual(proc_plan.returncode, 0)
        self.assertEqual(d.load('stage-blocker')['stage'], 'review_plan.plan_receipt')
        self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')
        self.assertTrue(d.file_for('recovery').exists())
        token = d.recovery_context()
        fresh = self.report()
        d.supply_review(token, fresh)
        effective = d.review_receipt('plan', plan_sha, fresh)
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.finish('plan', plan_sha, effective), 'clean')

        # 2. size_modules unstructured output -> sizing_base blocks until resume-stage --from size_modules
        sizing_sha = d.sizing_base()
        proc_prep = self.run_cli('prepare', sizing_sha, stdin_text='truncated { json')
        self.assertNotEqual(proc_prep.returncode, 0)
        self.assertEqual(d.load('stage-blocker')['stage'], 'size_modules')
        self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')
        with self.assertRaisesRegex(ValueError, 'resume blocked pending scene inspection'):
            d.sizing_base()
        resumed_size = sd.prepare_stage_resume(d)
        self.assertEqual(resumed_size['resume_from'], 'size_modules')
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.sizing_base(), sizing_sha)

        d.prepare({'modules': [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'u1 ok'},
            {'refs': ['U2'], 'reason': 'second', 'acceptance': 'u2 ok'},
        ]}, sizing_sha)
        d.select()

        # 3. Scope guard: final_review target rejected during active module U1
        with self.assertRaisesRegex(ValueError, 'final_review resume requires active final-plan'):
            sd.prepare_stage_resume(d, resume_from='final_review.code_review')

        # 4. Partial commit from modules.implement unknown_state defaults to modules.implement (not modules.verified)
        Path('u1.txt').write_text('partial commit\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'partial u1')
        with self.assertRaises(ValueError):
            d.implemented('crash mid implement')
        self.assertEqual(d.load('stage-blocker')['resume_from'], 'modules.implement')

        # Clean commits alone never substitute for a bound implementation receipt.
        bad_blocker = d.load('stage-blocker')
        bad_blocker['raw_receipt'] = {'skills': [123]}
        d.store('stage-blocker', bad_blocker)
        with self.assertRaisesRegex(ValueError, 'saved complete receipt'):
            sd.prepare_stage_resume(d, resume_from='verified')
        sd.prepare_stage_resume(d, resume_from='implement')
        d.impl_verified(dict(status='complete', not_published=True, behavior_change=False,
                             verification='checked', verification_evidence=[],
                             skills=[], blocker=None, handoff=None))
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()

        # Already verified module cannot be forced back to --from implement OR --from verified (even if dirty!)
        with self.assertRaisesRegex(ValueError, 'already verified'):
            sd.prepare_stage_resume(d, resume_from='implement')
        with self.assertRaisesRegex(ValueError, 'already verified'):
            sd.prepare_stage_resume(d, resume_from='verified')
        Path('u1.txt').write_text('dirty edit after verified\n')
        with self.assertRaisesRegex(ValueError, 'already verified'):
            sd.prepare_stage_resume(d, resume_from='implement')
        Path('u1.txt').write_text('partial commit\n')

        # modules.select and modules.next_module preconditions fail closed when unmet
        with self.assertRaisesRegex(ValueError, 'unfinished module scope is active'):
            sd.prepare_stage_resume(d, resume_from='modules.select')
        with self.assertRaisesRegex(ValueError, 'missing clean review receipt'):
            sd.prepare_stage_resume(d, resume_from='modules.next_module')

        # 5. Unstructured code_receipt records recovery + stage-blocker; supply-review replay unblocks routes & clears blocker
        reviewed = d.begin('code')
        proc_code = self.run_cli('review-receipt', 'code', reviewed, stdin_text='raw code review crash\n')
        self.assertNotEqual(proc_code.returncode, 0)
        self.assertEqual(d.load('stage-blocker')['stage'], 'modules.review_code.code_receipt')
        with self.assertRaisesRegex(ValueError, 'blocked review'):
            sd.prepare_stage_resume(d, resume_from='review')
        code_token = d.recovery_context()
        supplied_fix = self.report(findings=['fix u1 after recovery'])
        d.supply_review(code_token, supplied_fix)
        # Replay routes succeed without being blocked by the stale code_receipt stage-blocker!
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'review')
        replayed = d.review_receipt('code', reviewed, supplied_fix)
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.review_action(reviewed, replayed), 'fix')
        # If fix_code stops with dirty edits while pending_review('code') is still active, resume works cleanly!
        Path('u1.txt').write_text('partial recovery fix\n')
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, {
                'complete': False, 'behavior_change': False, 'evidence': 'missing env',
                'verification_evidence': [], 'blocker': None,
            })
        sd.prepare_stage_resume(d, resume_from='fix', note='env ready')
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'fix')

    def test_module_fix_code_blocker_gates_routes_and_resumes_through_code_route(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        Path('u1.txt').write_text('v1\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'v1')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok'})
        reviewed = d.begin('code')
        findings_report = self.report(findings=['fix bug'])
        self.assertEqual(d.review_action(reviewed, findings_report), 'fix')

        # Clean-tree fix_code human_decision_required blocker blocks implementation_route, code_route, and workflow_stage('fix')
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, {
                'complete': False,
                'behavior_change': False,
                'evidence': 'need choice',
                'verification_evidence': [],
                'blocker': {
                    'category': 'human_decision_required',
                    'reason': 'Choose status code',
                    'questions': ['409 or 422?'],
                    'unblock_condition': None,
                    'retryable': False,
                },
            })
        with self.assertRaisesRegex(ValueError, 'resume blocked pending human decision'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'resume blocked pending human decision'):
            d.code_route()
        with self.assertRaisesRegex(ValueError, 'resume blocked pending human decision'):
            d.workflow_stage('fix')

        # Valid review_receipt does NOT clear a fix_code blocker!
        d.review_receipt('code', reviewed, findings_report)
        self.assertEqual(d.load('stage-blocker')['stage'], 'modules.fix_code')

        # Resume with decision & dirty edit -> goes straight to fix_code via code_route() == 'fix'
        Path('u1.txt').write_text('v1-wip\n')
        sd.prepare_stage_resume(d, resume_from='fix', note='Return 422')
        self.assertEqual(d.select()['scope'], 'U1,U2')
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(d.fix_sha(), reviewed)
        self.assertEqual(d.fix_receipt(), findings_report)
        self.assertIn('Return 422', d.workflow_stage('fix'))
        ev = d.check_fix(reviewed, {
            'complete': True, 'behavior_change': False, 'evidence': 'returned 422',
            'verification_evidence': [], 'blocker': None,
        })
        self.assertEqual(d.finish('code', reviewed, findings_report, ev), 'again')

    def test_finish_verify_failure_records_diagnostics_and_plan_unstructured_supports_acceptance(self):
        # 1. Unstructured plan_receipt stop works with acceptance_context and accept_plan
        plan_sha = d.begin('plan')
        proc_plan = self.run_cli('review-receipt', 'plan', plan_sha, stdin_text='garbled plan output\n')
        self.assertNotEqual(proc_plan.returncode, 0)
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['origin'], 'no review receipt (unstructured plan review output)')
        d.accept_plan(ctx['token'], 'accepting plan after unstructured output', 'maintainer', 'agent')
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertFalse(d.file_for('stage-blocker').exists())

        # 2. finish('code') verify() failure records stage-blocker with staged_paths and exit code
        d.prepare({'modules': [{'refs': ['U1', 'U2'], 'reason': 'all', 'acceptance': 'ok'}]}, d.sizing_base())
        d.select()
        Path('u1.txt').write_text('v1\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'v1')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok'})
        reviewed = d.begin('code')
        findings_report = self.report(findings=['fix trailing space'])
        self.assertEqual(d.review_action(reviewed, findings_report), 'fix')
        Path('u1.txt').write_text('bad trailing space  \n')
        Path('temp_extra.txt').write_text('temp file to revert later\n')
        ev = d.check_fix(reviewed, dict(complete=True, behavior_change=False, evidence='attempted fix',
                                       verification_evidence=[], blocker=None))
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, findings_report, ev)
        rec = d.load('stage-blocker')
        self.assertEqual(rec['stage'], 'modules.fix_code')
        self.assertEqual(rec['category'], 'verification_failed')
        # Live index stays clean so a resumed fixer can revert/delete files without unstaging!
        self.assertEqual(rec['observed_git']['staged_paths'], [])
        self.assertEqual(rec['observed_git']['unstaged_paths'], ['u1.txt'])
        self.assertEqual(rec['observed_git']['untracked_paths'], ['temp_extra.txt'])
        sd.prepare_stage_resume(d, resume_from='fix', note='remove trailing whitespace and temp file')
        self.assertEqual(d.code_route(), 'fix')
        Path('temp_extra.txt').unlink()
        Path('u1.txt').write_text('clean fix\n')
        ev = d.check_fix(reviewed, {
            'complete': True, 'behavior_change': False, 'evidence': 'whitespace fixed',
            'verification_evidence': [], 'blocker': None,
        })
        self.assertEqual(d.finish('code', reviewed, findings_report, ev), 'again')

    def test_classify_text_blocker_and_record_stage_failure_cli_options(self):
        self.assertEqual(sd.classify_text_blocker('Need product decision: choose option A or B'), 'human_decision_required')
        self.assertEqual(sd.classify_text_blocker('missing required credential API_KEY'), 'missing_input')
        self.assertEqual(sd.classify_text_blocker('network connection refused'), 'environment_unavailable')
        self.assertEqual(sd.classify_text_blocker('pytest verification failed with exit code 1'), 'verification_failed')
        self.assertEqual(sd.classify_text_blocker('something opaque happened'), 'unknown_state')

        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        out_f = self.out / 'out.log'
        err_f = self.out / 'err.log'
        out_f.write_text('stdout trace\n')
        err_f.write_text('stderr boom\n')
        proc = self.run_cli(
            'record-stage-failure', 'modules.implement',
            '--exit-code', '7',
            '--stdout-file', str(out_f),
            '--stderr-file', str(err_f),
            '--category', 'human_decision_required',
            '--reason', 'Need schema choice',
            '--question', 'Use v1 or v2?',
            '--unblock-condition', 'Answer schema choice',
            '--retryable', 'false',
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec = json.loads(proc.stdout)
        self.assertEqual(rec['category'], 'human_decision_required')
        self.assertEqual(rec['decision_questions'], ['Use v1 or v2?'])
        self.assertEqual(rec['process']['exit_code'], 7)
        self.assertIn('stdout trace', rec['process']['stdout'])
        self.assertIn('stderr boom', rec['process']['stderr'])

        # Structured blocker via --stdin-receipt preserves fields
        structured = json.dumps({
            'blocker': {
                'category': 'missing_input',
                'reason': 'Missing fixture file',
                'questions': [],
                'unblock_condition': 'Add fixture',
                'retryable': False,
            }
        })
        proc2 = self.run_cli('record-stage-failure', 'modules.implement', '--stdin-receipt', stdin_text=structured)
        self.assertEqual(proc2.returncode, 0, proc2.stderr)
        active = json.loads(proc2.stdout)
        self.assertEqual(json.loads(Path(active['evidence_file']).read_text())['category'], 'missing_input')
        self.assertEqual(active['category'], 'human_decision_required')
        self.assertEqual(active['decision_questions'], ['Use v1 or v2?'])

    def test_record_stage_failure_malformed_blocker_and_verify_permission_error_and_nested_dir_digest(self):
        # Missing / non-executable verify script -> environment_unavailable (exit 126/127)
        non_exec = self.out / 'no_exec.sh'
        non_exec.write_text('#!/bin/sh\necho hi\n')
        non_exec.chmod(0o644)
        Path('.execute-plan').mkdir()
        Path(d.CONFIG).write_text(f'[[verify]]\npaths = ["*.txt"]\nrun = [{json.dumps(str(non_exec))}]\n')
        d.git('add', d.CONFIG)
        d.git('commit', '-qm', 'add non-exec verify')
        new_sha = d.head()
        os.environ['INPUTS_REV'] = new_sha
        d.git('switch', '-qc', d.branch(self.plan, new_sha))
        d.init()
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        Path('a.txt').write_text('hello\n')
        d.git('add', 'a.txt')
        d.git('commit', '-qm', 'add a')
        with self.assertRaisesRegex(ValueError, r'environment_unavailable'):
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok'})
        rec = d.load('stage-blocker')
        self.assertEqual(rec['category'], 'environment_unavailable')
        self.assertIn(rec['process']['exit_code'], (126, 127))
        # On modules.verified + environment_unavailable, determine_resume_from defaults to modules.verified!
        self.assertEqual(rec['resume_from'], 'modules.verified')

        # record-stage-failure with malformed stdin blocker payload falls back to unknown_state (never crashes!)
        malformed = json.dumps({'blocker': {'category': 'bogus_cat', 'reason': 'bad'}})
        proc = self.run_cli('record-stage-failure', 'modules.implement', '--exit-code', '9', '--stdin-receipt', stdin_text=malformed)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        rec_bad = json.loads(proc.stdout)
        self.assertEqual(rec_bad['category'], 'unknown_state')
        self.assertIn('invalid blocker payload', rec_bad['reason'])

        # worktree_digest detects edits inside nested untracked directories
        nested_dir = Path('nested_dir')
        nested_dir.mkdir()
        (nested_dir / 'sub.txt').write_text('v1\n')
        d1 = sd.worktree_digest(d)
        (nested_dir / 'sub.txt').write_text('v2\n')
        d2 = sd.worktree_digest(d)
        self.assertNotEqual(d1, d2)

    def test_check_fix_edge_cases(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        Path('u1.txt').write_text('v1\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'v1')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok'})
        reviewed = d.begin('code')

        # Stale HEAD
        with self.assertRaisesRegex(ValueError, 'stale fix receipt'):
            d.check_fix('0' * 40, {
                'complete': True, 'behavior_change': False, 'evidence': 'ok',
                'verification_evidence': [], 'blocker': None,
            })
        # Contradictory complete=True + blocker
        with self.assertRaisesRegex(ValueError, 'contradictory fix receipt'):
            d.check_fix(reviewed, {
                'complete': True,
                'behavior_change': False,
                'evidence': 'ok',
                'verification_evidence': [],
                'blocker': {'category': 'missing_input', 'reason': 'x', 'questions': [], 'unblock_condition': None, 'retryable': None},
            })
        # A real dirty candidate must reach the blank-evidence check, not the no-edits guard.
        d.review_action(reviewed, self.report(findings=['fix u1.txt']))
        Path('u1.txt').write_text('v2\n')
        with self.assertRaisesRegex(ValueError, 'without fix/verification evidence'):
            d.check_fix(reviewed, {
                'complete': True, 'behavior_change': False, 'evidence': '   ',
                'verification_evidence': [], 'blocker': None,
            })
        self.assertTrue(sd.stage_status(d)['fix_recovery']['evidence_only'])
        # Invalid blocker payload
        with self.assertRaisesRegex(ValueError, 'invalid blocker payload'):
            d.check_fix(reviewed, {
                'complete': False, 'behavior_change': False, 'evidence': 'x',
                'verification_evidence': [], 'blocker': {'category': 'nope', 'reason': 'x'},
            })
        # complete=False without blocker -> classified from evidence
        with self.assertRaisesRegex(ValueError, r'environment_unavailable'):
            d.check_fix(reviewed, {
                'complete': False, 'behavior_change': False, 'evidence': 'service unavailable: timeout',
                'verification_evidence': [], 'blocker': None,
            })

    def test_check_fix_records_diagnostics_for_blocked_and_unstructured_fixer(self):
        self.complete_plan_review_and_partition('U1,U2')
        d.select()
        Path('u1.txt').write_text('v1\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'v1')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok'})
        reviewed = d.begin('code')

        self.assertEqual(d.review_action(reviewed, self.report(findings=['fix u1.txt'])), 'fix')
        # Structured blocked fix_code
        Path('u1.txt').write_text('partial-fix\n')
        with self.assertRaisesRegex(ValueError, r'fix blocked \[human_decision_required / 需人工决定\]'):
            d.check_fix(reviewed, {
                'complete': False,
                'behavior_change': False,
                'evidence': 'cannot choose API error code',
                'verification_evidence': [],
                'blocker': {
                    'category': 'human_decision_required',
                    'reason': 'Review asks to change HTTP status code',
                    'questions': ['Return 409 Conflict or 422 Unprocessable Entity?'],
                    'unblock_condition': None,
                    'retryable': False,
                },
            })
        rec = d.load('stage-blocker')
        self.assertEqual(rec['stage'], 'modules.fix_code')
        self.assertEqual(rec['decision_questions'], ['Return 409 Conflict or 422 Unprocessable Entity?'])
        self.assertTrue(rec['observed_git']['dirty'])
        self.assertEqual(Path('u1.txt').read_text(), 'partial-fix\n')

        # Unstructured non-JSON fix_code output
        proc = self.run_cli('check-fix', reviewed, stdin_text='segfault in fixer\n')
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('unknown_state', proc.stderr)
        active = d.load('stage-blocker')
        self.assertEqual(json.loads(Path(active['evidence_file']).read_text())['category'], 'unknown_state')
        self.assertEqual(active['category'], 'human_decision_required')

        # A later diagnostic is not an answer, even if another worker claims completion.
        self.assertEqual(d.load('stage-blocker')['decision_questions'], rec['decision_questions'])
        with self.assertRaisesRegex(ValueError, 'decision'):
            d.check_fix(reviewed, {'complete': True, 'behavior_change': False, 'evidence': 'fixed',
                                   'verification_evidence': [], 'blocker': None})
        sd.prepare_stage_resume(d, resume_from='fix', note='Return 409')
        # Valid complete fix_code returns evidence and clears active blocker
        ev = d.check_fix(reviewed, {
            'complete': True, 'behavior_change': False, 'evidence': 'fixed and tested',
            'verification_evidence': [], 'blocker': None,
        })
        self.assertEqual(ev, 'fixed and tested')
        self.assertFalse(d.file_for('stage-blocker').exists())

    def test_workflow_yaml_blocker_schema_matches_openai_strict_mode(self):
        wf_text = WORKFLOW_YAML.read_text(encoding='utf-8')
        # Verify implement & fix_code output_format schemas follow OpenAI/Codex strict mode.
        self.assertIn('required: [complete, behavior_change, evidence, verification_evidence, blocker]', wf_text)
        self.assertIn(
            'required: [status, not_published, behavior_change, verification, verification_evidence, skills, blocker, handoff]',
            wf_text,
        )
        self.assertIn('verification_evidence: &verification_evidence', wf_text)
        self.assertIn('verification_evidence: *verification_evidence', wf_text)
        self.assertIn('output_format: &implement_receipt', wf_text)
        self.assertIn('output_format: *implement_receipt', wf_text)
        self.assertIn('- id: impl_reconcile', wf_text)
        self.assertIn('- id: impl_reconcile_verified', wf_text)
        self.assertIn('blocker: &stage_blocker', wf_text)
        self.assertIn('blocker: *stage_blocker', wf_text)
        self.assertIn('required: [category, reason, questions, unblock_condition, retryable]', wf_text)
        self.assertIn(
            'enum: [' + ', '.join(sd.BLOCKER_CATEGORIES) + ']',
            wf_text,
        )
        self.assertIn('- id: fix_verified', wf_text)
        self.assertIn('depends_on: [fix_code]', wf_text)
        self.assertIn('execute_plan.py" check-fix "$sha"', wf_text)
        self.assertIn('depends_on: [fix_verified]', wf_text)
        self.assertIn('evidence=$fix_verified.output', wf_text)
        self.assertIn('- id: resume_fix', wf_text)
        self.assertIn('- id: start_fix', wf_text)
        self.assertIn('- id: fix_sha', wf_text)
        self.assertIn('- id: fix_context', wf_text)

        # Every output_format object schema in execute-plan.yaml must be strict-mode safe.
        lines = wf_text.splitlines()
        objects = []
        for idx, raw in enumerate(lines):
            stripped = raw.lstrip()
            if not stripped.startswith(('type: object', "type: [object, 'null']", 'type: [object, "null"]')):
                continue
            indent = len(raw) - len(stripped)
            req, props, additional_props = [], {}, None
            in_props, props_indent = False, None
            for cur in lines[idx + 1:]:
                if not cur.strip() or cur.lstrip().startswith('#'):
                    continue
                cur_indent = len(cur) - len(cur.lstrip())
                if cur_indent < indent:
                    break
                cur_s = cur.lstrip()
                if cur_indent == indent and cur_s.startswith('additionalProperties:'):
                    additional_props = cur_s.split(':', 1)[1].strip()
                elif cur_indent == indent and cur_s.startswith('required:'):
                    inner = cur_s.split('[', 1)[1].rsplit(']', 1)[0]
                    req = [x.strip().strip("'\"") for x in inner.split(',') if x.strip()]
                    in_props = False
                elif cur_indent == indent and cur_s == 'properties:':
                    in_props = True
                    props_indent = None
                elif in_props:
                    if props_indent is None:
                        props_indent = cur_indent
                    if cur_indent == props_indent and ':' in cur_s:
                        key, val = cur_s.split(':', 1)
                        props[key.strip()] = val.strip()
                    elif cur_indent < props_indent:
                        in_props = False
            objects.append((req, props, additional_props))

        blocker_objs = [o for o in objects if 'category' in o[1] and 'unblock_condition' in o[1]]
        self.assertEqual(len(blocker_objs), 1)
        req, props, additional_props = blocker_objs[0]
        self.assertEqual(additional_props, 'false')
        self.assertEqual(set(req), set(props))
        self.assertEqual(set(props), set(sd.BLOCKER_FIELDS))

        import verification_evidence as ve
        for field in ('proof_tests', 'routing', 'mode_used', 'red_or_characterization', 'outcome'):
            matches = [o for o in objects if field in o[1]]
            self.assertEqual(len(matches), 1, field)
            required, properties, additional = matches[0]
            self.assertEqual(additional, 'false')
            self.assertEqual(set(required), set(properties))
            if field == 'red_or_characterization':
                self.assertEqual(set(properties), set(ve.ENTRY_FIELDS))
            elif field == 'outcome':
                self.assertEqual(set(properties), set(ve.COMMAND_FIELDS))
        impl_objs = [o for o in objects if 'handoff' in o[1]]
        self.assertEqual(len(impl_objs), 1)
        self.assertEqual(impl_objs[0][2], 'false')
        self.assertEqual(set(impl_objs[0][0]), set(impl_objs[0][1]))

        fix_objs = [o for o in objects if 'complete' in o[1] and 'evidence' in o[1]]
        self.assertEqual(len(fix_objs), 1)
        self.assertEqual(fix_objs[0][2], 'false')
        self.assertEqual(set(fix_objs[0][0]), set(fix_objs[0][1]))


if __name__ == '__main__':
    unittest.main()
