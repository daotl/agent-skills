"""Unit and seam tests for explicit continuation after code_review/final_review max_iterations exhaustion."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import check_fixture_fix, finish_code, isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import implement_context as ic
import review_continuation as rc_cont
import workflow_config as wc
from verification_fixture import VerificationEvidenceBase, make_entry, make_fix_receipt


ROOT_RUN = '11111111-1111-4111-8111-111111111111'
CHILD_RUN = '22222222-2222-4222-8222-222222222222'
CHILD_RUN_2 = '33333333-3333-4333-8333-333333333333'
LEGACY_030_YAML = (
    'name: execute-plan\n'
    'nodes:\n'
    '  - id: review_plan\n'
    '    loop_group:\n'
    '      max_iterations: 5\n'
    '  - id: modules\n'
    '    loop_group:\n'
    '      max_iterations: 32\n'
    '      nodes:\n'
    '        - id: review_code\n'
    '          loop_group: &code_review_loop\n'
    '            max_iterations: 5\n'
    '            nodes: []\n'
    '  - id: final_review\n'
    '    loop_group: *code_review_loop\n'
)


class FixPublicationTest(VerificationEvidenceBase):
    def interrupt_publication(self, *, after_add):
        Path('test_guard.py').write_text('assert True\n')
        reviewed, report = self._start_fix()
        d.git('add', 'parser.py')  # The original index need not be empty.
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        d.sd.prepare_stage_resume(d, resume_from='fix')
        Path('test_parser.py').write_text('assert True\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py'])])
        evidence = d.check_fix(reviewed, receipt)
        guard = dict(paths=['*.py'], run=['git', 'diff', '--quiet', '--', 'test_guard.py'])
        self.enterContext(patch.object(d, 'checks', return_value=[guard]))
        git = d.git

        def interrupt(*args):
            if args[:3] == ('--literal-pathspecs', 'add', '-A'):
                if after_add:
                    git(*args)
                raise KeyboardInterrupt
            return git(*args)

        with patch.object(d, 'git', interrupt), self.assertRaises(KeyboardInterrupt):
            d.finish('code', reviewed, report, evidence)
        staged = d.git_paths('diff', '--cached', '--name-only', '-z')
        self.assertEqual(staged, {'parser.py', 'test_parser.py'} if after_add else {'parser.py'})
        return reviewed, report, receipt

    def test_resume_original_index_before_add(self):
        reviewed, report, receipt = self.interrupt_publication(after_add=False)
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, receipt)), 'again')

    def test_resume_exact_candidate_after_add(self):
        reviewed, report, receipt = self.interrupt_publication(after_add=True)
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, receipt)), 'again')

    def check_guard_drift(self, *, after_add, staged):
        reviewed, report, _ = self.interrupt_publication(after_add=after_add)
        Path('test_guard.py').write_text('assert False\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py', 'test_guard.py'])])
        if staged:
            d.git('add', 'test_guard.py')
            with self.assertRaisesRegex(ValueError, 'changed the index'):
                d.check_fix(reviewed, receipt)
        else:
            evidence = d.check_fix(reviewed, receipt)
            with self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', reviewed, report, evidence)
        self.assertEqual(d.head(), reviewed)

    def test_unstaged_test_drift_fails_configured_guard(self):
        self.check_guard_drift(after_add=False, staged=False)

    def test_reject_worker_staging_before_add(self):
        self.check_guard_drift(after_add=False, staged=True)

    def test_reject_replaced_candidate_blob_after_add(self):
        reviewed, _, receipt = self.interrupt_publication(after_add=True)
        Path('test_parser.py').write_text('assert False\n')
        d.git('add', 'test_parser.py')
        with self.assertRaisesRegex(ValueError, 'changed the index'):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.head(), reviewed)

    def test_reject_worker_staging_after_add(self):
        self.check_guard_drift(after_add=True, staged=True)


class ReviewContinuationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo)
        isolate_fixture_env(os.environ)

        d.git('init', '-q', '-b', 'main')
        d.git('config', 'user.email', 'test@example.invalid')
        d.git('config', 'user.name', 'Test')
        self.plan = Path('docs/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text('### U1. First\n### U2. Second\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'initial plan')
        self.approved_rev = d.head()

        self.branch = d.branch(self.plan, self.approved_rev)
        self.ws = self.root / 'repo-execute-plan-runs' / self.branch.split('/')[1]
        self.ws.parent.mkdir(parents=True, exist_ok=True)
        d.git('worktree', 'add', '-qb', self.branch, str(self.ws), self.approved_rev)
        os.chdir(self.ws)

        self.gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
        self.parent_home = self.gitdir / 'execute-plan-runtime'
        self._install_runtime(self.parent_home, {'plan_review': 5, 'code_review': 5, 'final_review': 5})

        self.archon_root = self.root / 'archon' / 'workspaces' / 'repo'
        self.parent_artifacts = self.archon_root / 'artifacts' / 'runs' / ROOT_RUN
        self.parent_artifacts.mkdir(parents=True)

        self.project = {'id': 'proj-1', 'kind': 'repo', 'default_cwd': str(self.repo)}

    def _install_runtime(self, dest, limits, extra_nodes=None, *, raw_yaml=None):
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(d.HOME / 'SKILL.md', dest)
        for src, name in ((d.HOME / 'scripts', 'scripts'), (d.TEMPLATES, 'templates'), (d.WORKFLOWS, 'assets')):
            shutil.copytree(src, dest / name, ignore=shutil.ignore_patterns('__pycache__'))
        wf = dest / 'assets' / wc.WORKFLOW_SUBPATH
        wf.chmod(wf.stat().st_mode | 0o200)
        if raw_yaml is not None:
            wf.write_text(raw_yaml, encoding='utf-8')
        else:
            wf.write_text(wc.render_workflow_yaml(wf.read_text(encoding='utf-8'), limits, extra_nodes=extra_nodes),
                          encoding='utf-8')

    def _report(self, findings=(), summary='review summary'):
        return dict(
            coverage_complete=True,
            findings=list(findings),
            blockers=[],
            summary=summary,
            skills=['reviewer 1.0'],
            missing_tasks=[],
            decisions=[],
            prerequisites=[],
        )

    def _claimed_cont_id(self, parent_run_id):
        claim = self.gitdir / rc_cont.CONT_DIR_NAME / 'by-parent' / f'{parent_run_id}.json'
        return json.loads(claim.read_text(encoding='utf-8'))['continuation_id']

    def _setup_module_exhausted(self, *, legacy_no_modules=False, rounds=5, single_module=False,
                                mid_review_accept=False):
        """Drive U1 through implementation + `rounds` findings commits, stopping at max_iterations."""
        if single_module:
            self.plan.write_text('### U1. Only\n')
            d.git('add', str(self.plan))
            d.git('commit', '-qm', 'single module plan')
            self.approved_rev = d.head()
            new_branch = d.branch(self.plan, self.approved_rev)
            d.git('branch', '-m', new_branch)
            self.branch = new_branch
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            d.init()
            if mid_review_accept:
                # Simulate mid-review plan stop + accept-plan leaving kind=='plan' recovery & acceptance-commit.
                p_sha = d.begin('plan')
                bad_rep = {**self._report(findings=['minor ambiguity']), 'coverage_complete': False,
                           'blockers': ['timeout']}
                with self.assertRaises(ValueError):
                    d.review_receipt('plan', p_sha, bad_rep)
                ctx = d.acceptance_context()
                d.accept_plan(ctx['token'], 'accept plan risks', 'alice', 'agent')
                self.assertEqual(d.plan_route(), 'accepted_by_human')
                self.assertTrue((self.parent_artifacts / 'execute-plan-recovery.json').exists())
            else:
                p_sha = d.begin('plan')
                d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            reviewed_sha = d.head()
            groups = [{'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'U1 works'}]
            if not single_module:
                groups.append({'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'U2 works'})
            if legacy_no_modules:
                d.store('partition', {'reviewed_sha': reviewed_sha, 'modules': groups})
                d.store('completed', {})
            else:
                d.prepare({'modules': groups}, reviewed_sha)
            d.select()
            Path('u1.txt').write_text('v0\n')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
            for i in range(1, rounds + 1):
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report(findings=[f'issue {i}']))
                self.assertEqual(d.review_action(c_sha, rep), 'fix')
                Path('u1.txt').write_text(f'v{i}\n')
                self.assertEqual(finish_code(d, c_sha, rep, f'fixed {i}'), 'again')
        return d.head()

    def _setup_final_exhausted(self, *, rounds=5):
        """Complete U1 and U2, then drive final-plan through `rounds` findings commits."""
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            reviewed_sha = d.head()
            groups = [
                {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'U1 works'},
                {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'U2 works'},
            ]
            d.prepare({'modules': groups}, reviewed_sha)
            for fname, scope in (('u1.txt', 'U1'), ('u2.txt', 'U2')):
                d.select()
                Path(fname).write_text('impl\n')
                d.git('add', fname)
                d.git('commit', '-qm', f'implement {scope}')
                d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report())
                self.assertEqual(d.review_action(c_sha, rep), 'clean')
                d.advance(scope)
            self.assertEqual(d.final_scope(), 'required')
            for i in range(1, rounds + 1):
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report(findings=[f'integration {i}']))
                self.assertEqual(d.review_action(c_sha, rep), 'fix')
                Path('integrated.txt').write_text(f'v{i}\n')
                self.assertEqual(finish_code(d, c_sha, rep, f'integrated fix {i}'), 'again')
        return d.head()

    def _archon_run(self, run_id, *, first_node, prior_limit, artifacts, home,
                    outer_iteration=1, continuation=None, status='failed',
                    failure_kind='max_iterations', last_output='again'):
        if first_node == 'modules.review_code':
            nodes = [
                {'node_id': 'modules', 'state': 'failed', 'failure_kind': 'child_failed',
                 'error': f"Loop-group node 'modules' failed at iteration {outer_iteration}"},
                {'node_id': 'modules.review_code', 'state': 'failed', 'failure_kind': failure_kind,
                 'error': f"Loop-group node 'review_code' exceeded max iterations ({prior_limit}) without a passing 'until_bash' check"},
            ]
            loop_rounds = [
                {'loop_group_path': [{'groupId': 'modules', 'iteration': outer_iteration},
                                     {'groupId': 'review_code', 'iteration': i}],
                 'nodes': [{'node_id': 'modules.review_code.code_result', 'state': 'completed',
                            'output': last_output if i == prior_limit else 'again'}]}
                for i in range(1, prior_limit + 1)
            ]
        else:
            nodes = [
                {'node_id': first_node, 'state': 'failed', 'failure_kind': failure_kind,
                 'error': f"Loop-group node '{first_node}' exceeded max iterations ({prior_limit}) without a passing 'until_bash' check"},
            ]
            loop_rounds = [
                {'loop_group_path': [{'groupId': first_node, 'iteration': i}],
                 'nodes': [{'node_id': f'{first_node}.code_result', 'state': 'completed',
                            'output': last_output if i == prior_limit else 'again'}]}
                for i in range(1, prior_limit + 1)
            ]
        inputs = {'plan': str(self.plan), 'rev': self.approved_rev, 'home': str(home)}
        if continuation is not None:
            inputs['continuation'] = continuation
        return {
            'id': run_id,
            'workflow_name': 'execute-plan',
            'status': status,
            'completed_at': '2026-12-13T18:00:00.000Z',
            'working_path': str(self.ws),
            'codebase_id': self.project['id'],
            'output_root': str(self.archon_root),
            'metadata': {
                'inputs': inputs,
                'workflow_source': {'origin': str(home / 'assets')},
            },
            'terminal_record': {
                'run_id': run_id,
                'status': status,
                'first_failed_node': first_node,
                'nodes': nodes,
                'artifacts': {'root': str(artifacts)},
            },
            'loop_rounds': loop_rounds,
        }

    def _fake_archon(self, runs_by_id):
        def _call(*args):
            if args[:2] == ('workflow', 'get'):
                return runs_by_id[args[2]]
            if args[:2] == ('project', 'list'):
                return {'projects': [self.project]}
            raise AssertionError(f'unexpected archon call: {args}')
        return _call

    def _ok_subprocess(self, dispatched=None):
        real_run = subprocess.run

        def _run(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                if dispatched is not None:
                    dispatched['cmd'] = cmd
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, **kwargs)
        return _run

    def test_arguments_validation(self):
        for bad_rounds in ('0', '-1', '+5', '1.5', 'true', 'abc', str(wc.MAX_SAFE_ITERATIONS + 1)):
            with self.subTest(bad_rounds=bad_rounds), self.assertRaises(ValueError):
                rc_cont.arguments('continue-review-context', ['--run', ROOT_RUN, '--add-rounds', bad_rounds])
        with self.assertRaises(ValueError):
            rc_cont.arguments('continue-review-context', ['--run', 'not-a-uuid', '--add-rounds', '5'])
        with self.assertRaises(ValueError):
            rc_cont.arguments('continue-review', [
                '--run', ROOT_RUN, '--add-rounds', '5', '--context', '   ', '--reason', 'ok',
            ])
        with self.assertRaises(ValueError):
            rc_cont.arguments('continue-review', [
                '--run', ROOT_RUN, '--add-rounds', '5', '--context', 'tok', '--reason', 'ok',
                '--authorized-by', 'alice',
            ])
        args = rc_cont.arguments('continue-review', [
            '--run', ROOT_RUN, '--add-rounds', '15', '--context', 'tok', '--reason', 'continue',
            '--authorized-by', 'alice', '--executed-by', 'agent',
        ])
        self.assertEqual((args.add_rounds, args.authorized_by, args.executed_by), (15, 'alice', 'agent'))

    def test_module_continuation_end_to_end_cross_run_claim_and_duplicate_rejection(self):
        head = self._setup_module_exhausted(rounds=5)
        run_doc = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                   artifacts=self.parent_artifacts, home=self.parent_home)
        parent_wf_before = (self.parent_home / 'assets' / wc.WORKFLOW_SUBPATH).read_text(encoding='utf-8')

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
            ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '15')

        self.assertEqual((ctx['target_kind'], ctx['scope'], ctx['head']), ('module', 'U1', head))
        self.assertEqual((ctx['prior_limit'], ctx['used_rounds'], ctx['additional_rounds'], ctx['new_total_budget']),
                         (5, 5, 15, 20))
        self.assertEqual(ctx['original_limits'], {'plan_review': 5, 'code_review': 5, 'final_review': 5})
        self.assertEqual((ctx['completed_modules'], ctx['remaining_modules']), ([], ['U2']))

        # Wrong token fails before creating lock or claim.
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
            with self.assertRaisesRegex(ValueError, 'context changed'):
                rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '15',
                                 '--context', 'wrong-token', '--reason', 'add 15')
        self.assertFalse((self.gitdir / rc_cont.CONT_DIR_NAME).exists())

        dispatched = {}
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess(dispatched)):
            ret = rc_cont.dispatch(
                d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '15',
                '--context', ctx['token'], '--reason', 'continue U1 up to 20',
                '--authorized-by', 'alice', '--executed-by', 'agent',
            )
        self.assertIsNone(ret)
        cont_id = self._claimed_cont_id(ROOT_RUN)
        rec = json.loads((self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'record.json').read_text(encoding='utf-8'))
        self.assertEqual(rec['authorization'], {
            'reason': 'continue U1 up to 20',
            'authorized_by': 'alice',
            'executed_by': 'agent',
            'execution': 'on-behalf',
        })
        self.assertEqual((self.parent_home / 'assets' / wc.WORKFLOW_SUBPATH).read_text(encoding='utf-8'),
                         parent_wf_before)
        child_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        self.assertEqual(wc.read_pinned_limit(child_runtime / 'assets', 'continued_module_review'), 15)
        self.assertEqual(wc.read_pinned_limit(child_runtime / 'assets', 'review_code'), 5)
        self.assertEqual(wc.read_pinned_limit(child_runtime / 'assets', 'final_review'), 5)
        self.assertIn(f'continuation={cont_id}', dispatched['cmd'])

        # Duplicate continuation for the same stopped parent run is rejected.
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
            with self.assertRaisesRegex(ValueError, 'already has a continuation'):
                rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '15')

        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_CONTINUATION=cont_id)

        # Running seed_continuation with unauthorized d.HOME / INPUTS_HOME fails closed.
        with patch.dict(os.environ, {**child_env, 'INPUTS_HOME': str(self.parent_home)}):
            with self.assertRaisesRegex(ValueError, 'private pinned runtime'):
                d.init()

        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            self.assertEqual(d.init(), str(self.plan))
            # Idempotent intake retry for the same child run succeeds.
            self.assertEqual(d.init(), str(self.plan))

            # Before HEAD advances, a DIFFERENT child run attempting to reuse cont_id is rejected by claimed-run.json.
            other_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN_2
            other_artifacts.mkdir(parents=True)
            with patch.dict(os.environ, {**child_env, 'ARTIFACTS_DIR': str(other_artifacts)}):
                with self.assertRaisesRegex(ValueError, 'continuation authorization belongs to a different run'):
                    d.init()
            # Combining INPUTS_STARTUP and INPUTS_CONTINUATION is also rejected.
            with patch.dict(os.environ, {**child_env, 'INPUTS_STARTUP': 'abc'}):
                with self.assertRaisesRegex(ValueError, 'cannot be combined'):
                    d.init()

            self.assertEqual(d.run_mode(), 'continue_module')
            with self.assertRaisesRegex(ValueError, 'not completed with a clean review'):
                d.modules_route()
            self.assertEqual(d.code_route(), 'review')
            c_sha = d.begin('code')
            self.assertEqual(c_sha, head)
            rep = d.review_receipt('code', c_sha, self._report())
            self.assertEqual(d.review_action(c_sha, rep), 'clean')
            self.assertEqual(d.advance_continued(), 'again')
            self.assertEqual(d.modules_route(), 'run')
            next_ctx = d.select()
            self.assertEqual(next_ctx['scope'], 'U2')
            self.assertEqual(next_ctx['base'], d.head())

    def test_chained_same_module_and_later_module_exhaustion(self):
        self._setup_module_exhausted(rounds=5)
        run1 = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                artifacts=self.parent_artifacts, home=self.parent_home)

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run1})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx1 = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '2')
            rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '2',
                             '--context', ctx1['token'], '--reason', 'add 2')
        cont1 = self._claimed_cont_id(ROOT_RUN)
        child1_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont1 / 'runtime'
        child1_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child1_artifacts.mkdir(parents=True)
        child1_env = dict(os.environ, ARTIFACTS_DIR=str(child1_artifacts),
                          INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                          INPUTS_HOME=str(child1_runtime), INPUTS_CONTINUATION=cont1)

        with patch.object(d, 'HOME', child1_runtime), patch.dict(os.environ, child1_env):
            d.init()
            # Round 6 has findings, round 7 is clean -> U1 closes, U2 runs in modules (Archon outer iteration 1!) and exhausts 5 rounds!
            sha6 = d.begin('code')
            rep6 = d.review_receipt('code', sha6, self._report(findings=['issue 6']))
            self.assertEqual(d.review_action(sha6, rep6), 'fix')
            self.assertEqual(d.code_route(), 'fix')
            d.sd.resume_stage_cli(d, ['--from', 'fix', '--note', 'KEEP_V1_ONLY'])
            Path('u1.txt').write_text('v6\n')
            checked = check_fixture_fix(d, sha6, rep6, 'fixed 6')
            # Interrupted between check-fix and finish: the continued loop re-enters at code-route.
            self.assertFalse(d.file_for('stage-resume').exists())
            self.assertEqual(d.load('fix-evidence')['instructions']['note'], 'KEEP_V1_ONLY')
            for command in (d.code_route, d.fix_sha, lambda: d.workflow_stage('fix')):
                with self.subTest(command=command), self.assertRaisesRegex(ValueError, 'resume-stage --from fix'):
                    command()
            d.sd.resume_stage_cli(d, ['--from', 'fix'])
            self.assertEqual(d.code_route(), 'fix')
            self.assertEqual(d.fix_sha(), sha6)
            self.assertIn('KEEP_V1_ONLY', d.workflow_stage('fix'))
            self.assertEqual(d.finish('code', sha6, rep6, checked), 'again')

            sha7 = d.begin('code')
            rep7 = d.review_receipt('code', sha7, self._report())
            self.assertEqual(d.review_action(sha7, rep7), 'clean')
            self.assertEqual(d.advance_continued(), 'again')
            self.assertEqual(d.modules_route(), 'run')

            # U2 enters modules loop at outer iteration 1 (while len(completed) == 1!) and exhausts 5 rounds.
            u2_ctx = d.select()
            self.assertEqual(u2_ctx['scope'], 'U2')
            Path('u2.txt').write_text('u2-v0\n')
            d.git('add', 'u2.txt')
            d.git('commit', '-qm', 'implement U2')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
            for i in range(1, 6):
                s = d.begin('code')
                r = d.review_receipt('code', s, self._report(findings=[f'u2 issue {i}']))
                self.assertEqual(d.review_action(s, r), 'fix')
                Path('u2.txt').write_text(f'u2-v{i}\n')
                self.assertEqual(finish_code(d, s, r, f'u2 fix {i}'), 'again')

        # Archon records outer_iteration=1 for U2 inside child1!
        run_u2 = self._archon_run(CHILD_RUN, first_node='modules.review_code', prior_limit=5,
                                  artifacts=child1_artifacts, home=child1_runtime,
                                  outer_iteration=1, continuation=cont1)
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({CHILD_RUN: run_u2})):
            ctx_u2 = rc_cont.dispatch(d, 'continue-review-context', '--run', CHILD_RUN, '--add-rounds', '10')
        self.assertEqual(ctx_u2['root_run_id'], ROOT_RUN)
        self.assertEqual(ctx_u2['scope'], 'U2')
        self.assertEqual(ctx_u2['used_rounds'], 5)  # U2's own 5 rounds, NOT U1's rounds!
        self.assertEqual(ctx_u2['new_total_budget'], 15)
        self.assertEqual(ctx_u2['completed_modules'], ['U1'])

        # Tampering mutable ARTIFACTS_DIR/execute-plan-continuation.json against private record.json is rejected.
        cont_art = child1_artifacts / 'execute-plan-continuation.json'
        saved_art = cont_art.read_text(encoding='utf-8')
        tampered = json.loads(saved_art)
        tampered['original_limits']['code_review'] = 99
        cont_art.write_text(json.dumps(tampered), encoding='utf-8')
        try:
            with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({CHILD_RUN: run_u2})):
                with self.assertRaisesRegex(ValueError, 'disagrees with stored continuation record'):
                    rc_cont.dispatch(d, 'continue-review-context', '--run', CHILD_RUN, '--add-rounds', '10')
        finally:
            cont_art.write_text(saved_art, encoding='utf-8')

    def test_single_module_and_chained_final_review_continuation(self):
        # Single-module continuation skips modules and final_scope cleanly.
        self._setup_module_exhausted(rounds=5, single_module=True)
        run1 = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                artifacts=self.parent_artifacts, home=self.parent_home)
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run1})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '3')
            rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '3',
                             '--context', ctx['token'], '--reason', 'single module continue')
        cont_id = self._claimed_cont_id(ROOT_RUN)
        child_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_CONTINUATION=cont_id)
        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            d.init()
            sha = d.begin('code')
            rep = d.review_receipt('code', sha, self._report())
            self.assertEqual(d.review_action(sha, rep), 'clean')
            self.assertEqual(d.advance_continued(), 'done')
            self.assertEqual(d.modules_route(), 'skip')
            self.assertEqual(d.final_scope(), 'skip')

    def test_final_scope_replay_keeps_first_findings_until_explicit_review_restart(self):
        sha = self._setup_final_exhausted(rounds=0)
        with patch.dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
                        INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home)):
            self.assertEqual(d.code_route(), 'review')
            self.assertEqual(d.begin('code'), sha)
            report = d.review_receipt('code', sha, self._report(findings=['integration']))
            self.assertEqual(d.review_action(sha, report), 'fix')
            self.assertEqual(d.final_scope(), 'required')
            self.assertEqual(d.code_route(), 'fix')
            self.assertEqual(d.fix_receipt(), report)
            d.sd.resume_stage_cli(d, ['--from', 'review', '--note', 'retry review'])
            self.assertEqual(d.final_scope(), 'required')
            self.assertEqual(d.code_route(), 'review')

    def _inspect_review_switch(self, run_id, node, **inputs):
        import provider_switch as ps
        from provider_switch_fixture import _agy_ready_adapter

        run = self._archon_run(run_id, first_node=node, prior_limit=1,
                               artifacts=Path(os.environ['ARTIFACTS_DIR']), home=Path(os.environ['INPUTS_HOME']))
        run['metadata']['inputs'].update(inputs)
        run['error'] = 'quota exceeded'
        _, state = ps.inspect_switch(
            d, run_id, 'pi', 'openai/gpt-6.3-astra', 'medium', 'remaining',
            archon_fn=self._fake_archon({run_id: run}), adapter_inspector=_agy_ready_adapter,
        )
        return state

    def test_module_switch_requires_receipt_for_pending_fix(self):
        self._setup_module_exhausted(rounds=0)
        self._assert_pending_fix_switch('modules.fix_code')

    def test_final_switch_requires_receipt_for_pending_fix(self):
        self._setup_final_exhausted(rounds=0)
        self._assert_pending_fix_switch('final_review.fix_code')

    def _assert_pending_fix_switch(self, stage):
        def inspect():
            return self._inspect_review_switch(ROOT_RUN, stage)

        with patch.dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
                        INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home)):
            self.assertTrue(inspect()['binding']['first_unfinished_stage'].endswith('.code_review'))
            sha = d.begin('code')
            self.assertEqual(d.review_action(sha, self._report(findings=['fix API'])), 'fix')
            receipt = d.load('fix-receipt')
            d.sd.record_stage_blocker(d, stage=stage, category='human_decision_required',
                                      reason='choose API', questions=['Keep v1?'])
            with self.assertRaisesRegex(ValueError, 'active blocker'):
                inspect()
            for pending in ('stage-blocker', 'stage-resume'):
                with self.subTest(pending=pending):
                    self.assertTrue(d.file_for(pending).exists())
                    d.file_for('fix-receipt').unlink()
                    with self.assertRaisesRegex(ValueError, 'restore.*fix-receipt'):
                        inspect()
                d.store('fix-receipt', receipt)
                if pending == 'stage-blocker':
                    d.sd.prepare_stage_resume(d, resume_from='fix', note='KEEP_V1_ONLY')
            self.assertEqual(inspect()['stage_resume']['note'], 'KEEP_V1_ONLY')

    def _assert_final_child_verification(self, **inputs):
        def inspect():
            return self._inspect_review_switch(CHILD_RUN, 'final_review.code_review', **inputs)

        saved = d.load('verification')
        self.assertEqual(inspect()['verification'], saved)
        d.file_for('verification').unlink()
        with self.subTest(transfer=inputs), self.assertRaisesRegex(ValueError, 'restore.*verification'):
            inspect()
        with self.assertRaisesRegex(ValueError, 'restore.*verification'):
            d.begin('code')
        # Legacy seeds did not declare an inherited verification requirement.
        key = next(iter(inputs))
        seed = d.load(key)
        self.assertTrue(seed['has_verification'])
        d.store(key, {k: v for k, v in seed.items() if k != 'has_verification'})
        self.assertIsNone(inspect()['verification'])
        d.store(key, seed)
        d.store('verification', {**saved, 'sha': saved['base']})
        with self.assertRaisesRegex(ValueError, 'verification'):
            inspect()
        with self.assertRaisesRegex(ValueError, 'restore.*verification'):
            d.workflow_stage('code_review')
        with self.assertRaisesRegex(ValueError, 'restore.*verification'):
            d.finish('code', d.head(), self._report())
        d.store('verification', saved)
        self.assertEqual(d.begin('code'), saved['sha'])
        self.assertIn('synthetic Git fixture files', d.workflow_stage('code_review'))

    def test_final_review_chained_continuation(self):
        self._setup_final_exhausted(rounds=5)
        run1 = self._archon_run(ROOT_RUN, first_node='final_review', prior_limit=5,
                                artifacts=self.parent_artifacts, home=self.parent_home)
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run1})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx1 = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '2')
            self.assertEqual((ctx1['target_kind'], ctx1['scope'], ctx1['used_rounds'], ctx1['new_total_budget']),
                             ('final', 'final-plan', 5, 7))
            rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '2',
                             '--context', ctx1['token'], '--reason', 'continue final +2')
        cont1 = self._claimed_cont_id(ROOT_RUN)
        child1_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont1 / 'runtime'
        self.assertEqual(wc.read_pinned_limit(child1_runtime / 'assets', 'final_review'), 2)
        self.assertEqual(wc.read_pinned_limit(child1_runtime / 'assets', 'review_code'), 5)

        child1_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child1_artifacts.mkdir(parents=True)
        child1_env = dict(os.environ, ARTIFACTS_DIR=str(child1_artifacts),
                          INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                          INPUTS_HOME=str(child1_runtime), INPUTS_CONTINUATION=cont1)
        with patch.object(d, 'HOME', child1_runtime), patch.dict(os.environ, child1_env):
            d.init()
            self.assertEqual(d.run_mode(), 'continue_final')
            self.assertEqual(d.modules_route(), 'skip')
            self.assertEqual(d.final_scope(), 'required')
            self._assert_final_child_verification(continuation=cont1)
            for i in (6, 7):
                sha = d.begin('code')
                rep = d.review_receipt('code', sha, self._report(findings=[f'integration {i}']))
                self.assertEqual(d.review_action(sha, rep), 'fix')
                Path('integrated.txt').write_text(f'v{i}\n')
                self.assertEqual(finish_code(d, sha, rep, f'integrated fix {i}'), 'again')

        # Chained final_review -> final_review accumulates used_rounds (5 + 2 = 7).
        run2 = self._archon_run(CHILD_RUN, first_node='final_review', prior_limit=2,
                                artifacts=child1_artifacts, home=child1_runtime, continuation=cont1)
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({CHILD_RUN: run2})):
            ctx2 = rc_cont.dispatch(d, 'continue-review-context', '--run', CHILD_RUN, '--add-rounds', '3')
        self.assertEqual((ctx2['root_run_id'], ctx2['target_kind'], ctx2['used_rounds'], ctx2['new_total_budget']),
                         (ROOT_RUN, 'final', 7, 10))

    def test_legacy_030_yaml_alias_and_mid_review_plan_acceptance(self):
        # Replace parent_home workflow with actual pre-0.4.1 YAML (`loop_group: *code_review_loop`) + no modules file.
        shutil.rmtree(self.parent_home)
        self._install_runtime(self.parent_home, None, raw_yaml=LEGACY_030_YAML)
        self._setup_module_exhausted(legacy_no_modules=True, rounds=5, mid_review_accept=True)
        run_doc = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                   artifacts=self.parent_artifacts, home=self.parent_home)

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '5')
            self.assertEqual(ctx['original_limits'], {'plan_review': 5, 'code_review': 5, 'final_review': 5})
            rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '5',
                             '--context', ctx['token'], '--reason', 'legacy 0.3.0 + mid-review accept continue')
        cont_id = self._claimed_cont_id(ROOT_RUN)
        child_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_CONTINUATION=cont_id)
        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            d.init()
            sha = d.begin('code')
            rep = d.review_receipt('code', sha, self._report())
            self.assertEqual(d.review_action(sha, rep), 'clean')
            self.assertEqual(d.advance_continued(), 'again')
            self.assertFalse(d.modules_journal().exists())
            d.select()
            Path('u2.txt').write_text('impl\n')
            d.git('add', 'u2.txt')
            d.git('commit', '-qm', 'implement U2')
            d.implemented(dict(status='complete', not_published=True, verification='ok'))
            self.assertEqual(d.review_action(d.begin('code'), self._report()), 'clean')
            d.advance('U2')
            self.assertEqual(d.final_scope(), 'required')
            sha = d.begin('code')
            self.assertIn('Authoritative code-review patch', d.workflow_stage('code_review'))
            self.assertEqual(d.review_action(sha, self._report()), 'clean')

    def test_legacy_six_key_scope_artifact_continuation_and_next_module_upgrade(self):
        head = self._setup_module_exhausted(rounds=5)
        partition = json.loads((self.parent_artifacts / 'execute-plan-partition.json').read_text(encoding='utf-8'))
        expected_base = d.partition_base(partition)
        legacy_scope = ic.legacy_module_scope(partition, 0, expected_base, plan_str=str(self.plan))
        self.assertEqual(set(legacy_scope), {'scope', 'reason', 'acceptance', 'base', 'plan', 'review_plan'})

        scope_path = self.parent_artifacts / 'execute-plan-scope.json'
        scope_path.write_text(json.dumps(legacy_scope), encoding='utf-8')
        run_doc = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                   artifacts=self.parent_artifacts, home=self.parent_home)

        # Tampered 6-key legacy scope is still rejected.
        bad_legacy = {**legacy_scope, 'reason': 'tampered reason'}
        scope_path.write_text(json.dumps(bad_legacy), encoding='utf-8')
        try:
            with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
                with self.assertRaisesRegex(ValueError, 'disagrees with expected review scope'):
                    rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '5')
        finally:
            scope_path.write_text(json.dumps(legacy_scope), encoding='utf-8')

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '5')
            self.assertEqual((ctx['target_kind'], ctx['scope'], ctx['head']), ('module', 'U1', head))
            self.assertEqual((ctx['completed_modules'], ctx['remaining_modules']), ([], ['U2']))
            rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '5',
                             '--context', ctx['token'], '--reason', 'continue legacy 6-key scope run')

        cont_id = self._claimed_cont_id(ROOT_RUN)
        child_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_CONTINUATION=cont_id)

        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            d.init()
            self.assertEqual(d.run_mode(), 'continue_module')
            sha = d.begin('code')
            self.assertEqual(sha, head)
            rep = d.review_receipt('code', sha, self._report())
            self.assertEqual(d.review_action(sha, rep), 'clean')
            self.assertEqual(d.advance_continued(), 'again')
            self.assertEqual(d.modules_route(), 'run')

            next_ctx = d.select()
            self.assertEqual(next_ctx['scope'], 'U2')
            self.assertEqual(next_ctx['approved_sha'], self.approved_rev)
            self.assertEqual((next_ctx['module_index'], next_ctx['module_count']), (2, 2))
            self.assertEqual(next_ctx['other_modules'][0]['scope'], 'U1')
            self.assertEqual(next_ctx['other_modules'][0]['status'], 'completed')
            self.assertEqual(d.module_context(), next_ctx)

    def test_pre_launch_dispatch_failure_rolls_back_claim(self):
        self._setup_module_exhausted(rounds=5)
        run_doc = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                   artifacts=self.parent_artifacts, home=self.parent_home)
        real_run = subprocess.run

        def fail_spawn(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                raise FileNotFoundError('archon binary unavailable')
            return real_run(cmd, **kwargs)

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(subprocess, 'run', side_effect=fail_spawn):
            ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '5')
            with self.assertRaises(FileNotFoundError):
                rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '5',
                                 '--context', ctx['token'], '--reason', 'spawn fails')

        # Claim was cleanly rolled back because Archon never created a child run.
        self.assertFalse((self.gitdir / rc_cont.CONT_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

        # If Archon creates a run directory before failing, the claim MUST be preserved.
        def fail_after_start(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                (self.archon_root / 'artifacts' / 'runs' / CHILD_RUN).mkdir(parents=True)
                raise subprocess.CalledProcessError(1, cmd)
            return real_run(cmd, **kwargs)

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(subprocess, 'run', side_effect=fail_after_start):
            with self.assertRaises(subprocess.CalledProcessError):
                rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '5',
                                 '--context', ctx['token'], '--reason', 'fails mid-run')
        self.assertTrue((self.gitdir / rc_cont.CONT_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

    def test_rejection_cases(self):
        head = self._setup_module_exhausted(rounds=5)
        base_run = self._archon_run(ROOT_RUN, first_node='modules.review_code', prior_limit=5,
                                    artifacts=self.parent_artifacts, home=self.parent_home)

        def check_rejected(run_doc, pattern):
            with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
                with self.assertRaisesRegex(ValueError, pattern):
                    rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '5')

        # 1. Non-exhaustion failures.
        for bad_node in ('review_plan.plan_result', 'modules.review_code.code_commit',
                         'modules.review_code.code_receipt', 'modules.implement'):
            bad = json.loads(json.dumps(base_run))
            bad['terminal_record']['first_failed_node'] = bad_node
            check_rejected(bad, 'max_iterations')

        bad = json.loads(json.dumps(base_run))
        bad['terminal_record']['nodes'][1]['failure_kind'] = 'node_failed'
        check_rejected(bad, 'max_iterations')

        bad = json.loads(json.dumps(base_run))
        bad['loop_rounds'][-1]['nodes'][0]['output'] = 'clean'
        check_rejected(bad, 'max_iterations')

        bad = json.loads(json.dumps(base_run))
        bad['loop_rounds'] = bad['loop_rounds'][:-1]
        check_rejected(bad, 'max_iterations')

        # 2. Dirty working tree & staged index.
        Path('u1.txt').write_text('dirty\n')
        try:
            check_rejected(base_run, 'dirty')
            d.git('add', 'u1.txt')
            check_rejected(base_run, 'dirty')
        finally:
            d.git('checkout', 'HEAD', '--', 'u1.txt')

        # 3. Missing verified record, code recovery artifact, or unaccepted plan recovery artifact.
        verified_path = self.parent_artifacts / 'execute-plan-verified.json'
        saved_verified = verified_path.read_text(encoding='utf-8')
        verified_path.unlink()
        try:
            check_rejected(base_run, 'missing run artifact verified')
        finally:
            verified_path.write_text(saved_verified, encoding='utf-8')

        rec_path = self.parent_artifacts / 'execute-plan-recovery.json'
        for rec_payload in ({'kind': 'code'}, {'kind': 'plan'}):
            rec_path.write_text(json.dumps(rec_payload), encoding='utf-8')
            try:
                check_rejected(base_run, 'pending recovery')
            finally:
                rec_path.unlink()

        # 4. Tampered verification artifact vs code_commit.
        ver_path = self.parent_artifacts / 'execute-plan-verification.json'
        saved_ver = ver_path.read_text(encoding='utf-8')
        tampered_ver = json.loads(saved_ver)
        tampered_ver['reported'] = 'forged evidence'
        ver_path.write_text(json.dumps(tampered_ver), encoding='utf-8')
        try:
            check_rejected(base_run, 'disagrees with last committed findings verification')
        finally:
            ver_path.write_text(saved_ver, encoding='utf-8')

        # 5. Scope mismatch.
        scope_path = self.parent_artifacts / 'execute-plan-scope.json'
        saved_scope = scope_path.read_text(encoding='utf-8')
        tampered = json.loads(saved_scope)
        tampered['base'] = self.approved_rev
        scope_path.write_text(json.dumps(tampered), encoding='utf-8')
        try:
            check_rejected(base_run, 'disagrees with expected review scope')
        finally:
            scope_path.write_text(saved_scope, encoding='utf-8')

        # 6. Symlinked continuation directory rejected.
        outside = self.root / 'outside-dir'
        outside.mkdir()
        (self.gitdir / rc_cont.CONT_DIR_NAME).symlink_to(outside)
        try:
            check_rejected(base_run, 'symlinked path')
        finally:
            (self.gitdir / rc_cont.CONT_DIR_NAME).unlink()

        # 7. HEAD changed (extra commit).
        Path('extra.txt').write_text('extra\n')
        d.git('add', 'extra.txt')
        d.git('commit', '-qm', 'unrelated commit')
        try:
            check_rejected(base_run, 'mismatched verified commit')
        finally:
            d.git('reset', '--hard', '-q', head)

        # 8. Committed plan changed after review — reaches _canonical_plan_matches even if verified/code-commit match HEAD.
        scope_obj = json.loads(saved_scope)
        cc_path = self.parent_artifacts / 'execute-plan-code-commit.json'
        saved_cc = cc_path.read_text(encoding='utf-8')
        self.plan.write_text(self.plan.read_text() + 'tampered\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', f"code review ({scope_obj['scope']}): apply findings")
        tampered_head = d.head()
        tampered_tree = d.git('rev-parse', f'{tampered_head}^{{tree}}')
        verified_path.write_text(json.dumps([scope_obj['scope'], scope_obj['base'], tampered_head]), encoding='utf-8')
        cc_path.write_text(json.dumps({
            'parent': head,
            'tree': tampered_tree,
            'subject': f"code review ({scope_obj['scope']}): apply findings",
            'result': 'again',
            'scope': scope_obj['scope'],
            'base': scope_obj['base'],
        }), encoding='utf-8')
        try:
            check_rejected(base_run, 'committed plan changed after review')
        finally:
            verified_path.write_text(saved_verified, encoding='utf-8')
            cc_path.write_text(saved_cc, encoding='utf-8')
            d.git('reset', '--hard', '-q', head)

    def test_v2r2_13_final_missing_verification_blocks_inspect_run_and_inspect_switch(self):
        import provider_switch as ps
        from provider_switch_fixture import _agy_ready_adapter

        # 1. provider_inspect.inspect_switch during active final-plan review (1 findings commit, 4 rounds left)
        sw_head = self._setup_final_exhausted(rounds=1)
        run_doc_switch = self._archon_run(
            ROOT_RUN, first_node='final_review.code_review', prior_limit=5,
            artifacts=self.parent_artifacts, home=self.parent_home,
        )
        run_doc_switch['error'] = 'quota exceeded'
        v_path = self.parent_artifacts / 'execute-plan-verification.json'
        saved_v = v_path.read_text(encoding='utf-8')
        v_path.unlink()
        try:
            with self.assertRaisesRegex(ValueError, 'missing parent verification artifact.*code-route'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon({ROOT_RUN: run_doc_switch}),
                    adapter_inspector=_agy_ready_adapter,
                )
        finally:
            v_path.write_text(saved_v, encoding='utf-8')
        sw_ctx, sw_state = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon({ROOT_RUN: run_doc_switch}),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertEqual((sw_state['scope_ctx']['scope'], sw_ctx['head']), ('final-plan', sw_head))
        self.assertEqual(sw_state['verification']['sha'], sw_head)
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', sw_ctx['token'], '--reason', 'quota'])
        with ps.lr.child_run_lock(d, self.gitdir, ps.SWITCH_DIR_NAME) as root:
            sw_id, sw_dir, _ = ps._stage_and_claim_switch(
                d, root, self.gitdir, sw_ctx, sw_state, args, os.environ, self._ok_subprocess())
        runtime = sw_dir / 'runtime'
        child = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child.mkdir(parents=True)
        with patch.object(d, 'HOME', runtime), patch.dict(
                os.environ, ARTIFACTS_DIR=str(child), INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                INPUTS_HOME=str(runtime), INPUTS_SWITCH=sw_id):
            d.init()
            self.assertEqual(d.final_scope(), 'required')
            self._assert_final_child_verification(switch=sw_id)

        # 2. review_continuation.inspect_run on exhausted final-plan review (5 findings commits)
        self.setUp()
        cont_head = self._setup_final_exhausted(rounds=5)
        run_doc = self._archon_run(
            ROOT_RUN, first_node='final_review', prior_limit=5,
            artifacts=self.parent_artifacts, home=self.parent_home,
        )
        v_path = self.parent_artifacts / 'execute-plan-verification.json'
        saved_v = v_path.read_text(encoding='utf-8')
        v_path.unlink()
        try:
            with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
                with self.assertRaisesRegex(ValueError, 'missing parent verification artifact.*code-route'):
                    rc_cont.inspect_run(d, ROOT_RUN, 1)
        finally:
            v_path.write_text(saved_v, encoding='utf-8')
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
            cont_ctx, _ = rc_cont.inspect_run(d, ROOT_RUN, 1)
            self.assertEqual((cont_ctx['target_kind'], cont_ctx['head']), ('final', cont_head))


if __name__ == '__main__':
    unittest.main()
