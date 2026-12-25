"""Unit and end-to-end seam tests for human-authorized stage jump (skipped_by_human)."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import finish_code

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import review_continuation as rc_cont
import stage_diagnostics as sd
import stage_jump as sj
import workflow_config as wc


ROOT_RUN = '11111111-1111-4111-8111-111111111111'
CHILD_RUN = '22222222-2222-4222-8222-222222222222'
CHILD_RUN_2 = '33333333-3333-4333-8333-333333333333'
CHILD_RUN_3 = '44444444-4444-4444-8444-444444444444'


class StageJumpTestBase(unittest.TestCase):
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
        self.plan.write_text('### U1. First\n### U5. Fifth\n### U2. Second\n')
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

    def _install_runtime(self, dest, limits):
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(d.HOME / 'SKILL.md', dest)
        for src, name in ((d.HOME / 'scripts', 'scripts'), (d.TEMPLATES, 'templates'), (d.WORKFLOWS, 'assets')):
            shutil.copytree(src, dest / name, ignore=shutil.ignore_patterns('__pycache__'))
        wf = dest / 'assets' / wc.WORKFLOW_SUBPATH
        wf.chmod(wf.stat().st_mode | 0o200)
        wf.write_text(wc.render_workflow_yaml(wf.read_text(encoding='utf-8'), limits), encoding='utf-8')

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

    def _setup_partitioned_run(self, groups=None, *, u1_commits=True, u1_review_round=True,
                               legacy_no_modules=False, plan_text=None):
        if plan_text is not None:
            self.plan.write_text(plan_text)
            d.git('add', str(self.plan))
            d.git('commit', '-qm', 'custom plan')
            self.approved_rev = d.head()
            new_branch = d.branch(self.plan, self.approved_rev)
            d.git('branch', '-m', new_branch)
            self.branch = new_branch
        if groups is None:
            groups = [
                {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'U1 works'},
                {'refs': ['U5'], 'reason': 'fifth unit', 'acceptance': 'U5 works'},
                {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'U2 works'},
            ]
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            reviewed_sha = d.head()
            if legacy_no_modules:
                d.store('partition', {'reviewed_sha': reviewed_sha, 'modules': groups})
                d.store('completed', {})
            else:
                d.prepare({'modules': groups}, reviewed_sha)
            if u1_commits:
                d.select()
                Path('u1.txt').write_text('imported U1 code\n')
                d.git('add', 'u1.txt')
                d.git('commit', '-qm', 'implement U1')
                d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
                if u1_review_round:
                    c_sha = d.begin('code')
                    rep = d.review_receipt('code', c_sha, self._report(findings=['minor nit']))
                    self.assertEqual(d.review_action(c_sha, rep), 'fix')
                    Path('u1.txt').write_text('imported U1 code refined\n')
                    self.assertEqual(finish_code(d, c_sha, rep, 'refined U1'), 'again')
        return d.head()

    def _archon_run(self, run_id, *, artifacts, home, status='paused', continuation=None, jump=None,
                    pause_requested=False, first_node='modules.review_code', prior_limit=5, outer_iteration=1):
        inputs = {'plan': str(self.plan), 'rev': self.approved_rev, 'home': str(home)}
        if continuation is not None:
            inputs['continuation'] = continuation
        if jump is not None:
            inputs['jump'] = jump
        metadata = {
            'inputs': inputs,
            'workflow_source': {'origin': str(home / 'assets')},
        }
        if status == 'paused':
            metadata['operator_pause'] = {
                'requested': {'at': '2026-12-14T06:00:00.000Z', 'via': 'cli'},
                'pausedAt': '2026-12-14T06:01:00.000Z',
            }
        elif pause_requested:
            metadata['operator_pause'] = {
                'requested': {'at': '2026-12-14T06:00:00.000Z', 'via': 'cli'},
            }
        terminal_record = None
        loop_rounds = []
        if status == 'failed':
            if first_node == 'modules.review_code':
                nodes = [
                    {'node_id': 'modules', 'state': 'failed', 'failure_kind': 'child_failed',
                     'error': f"Loop-group node 'modules' failed at iteration {outer_iteration}"},
                    {'node_id': 'modules.review_code', 'state': 'failed', 'failure_kind': 'max_iterations',
                     'error': f"Loop-group node 'review_code' exceeded max iterations ({prior_limit}) without a passing 'until_bash' check"},
                ]
                loop_rounds = [
                    {'loop_group_path': [{'groupId': 'modules', 'iteration': outer_iteration},
                                         {'groupId': 'review_code', 'iteration': i}],
                     'nodes': [{'node_id': 'modules.review_code.code_result', 'state': 'completed',
                                'output': 'again'}]}
                    for i in range(1, prior_limit + 1)
                ]
            else:
                nodes = [{'node_id': first_node, 'state': 'failed', 'failure_kind': 'node_failed', 'error': 'stopped'}]
            terminal_record = {
                'run_id': run_id,
                'status': 'failed',
                'first_failed_node': first_node,
                'nodes': nodes,
                'artifacts': {'root': str(artifacts)},
            }
        elif status == 'cancelled':
            terminal_record = {
                'run_id': run_id,
                'status': 'cancelled',
                'first_failed_node': None,
                'nodes': [],
                'artifacts': {'root': str(artifacts)},
            }
        return {
            'id': run_id,
            'workflow_name': 'execute-plan',
            'status': status,
            'completed_at': None if status in ('paused', 'running') else '2026-12-14T06:02:00.000Z',
            'last_activity_at': '2026-12-14T06:01:00.000Z',
            'working_path': str(self.ws),
            'codebase_id': self.project['id'],
            'output_root': str(self.archon_root),
            'metadata': metadata,
            'terminal_record': terminal_record,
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

    def _ok_subprocess(self, recorded=None):
        real_run = sj.subprocess.run

        def _run(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                if recorded is not None:
                    recorded.setdefault('abandoned', []).append(cmd[3])
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                if recorded is not None:
                    recorded['cmd'] = cmd
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, **kwargs)
        return _run

    def _claimed_jump_id(self, parent_run_id):
        claim = self.gitdir / sj.JUMP_DIR_NAME / 'by-parent' / f'{parent_run_id}.json'
        return json.loads(claim.read_text(encoding='utf-8'))['jump_id']


class StageJumpTest(StageJumpTestBase):
    def test_arguments_and_actor_validation(self):
        # User's exact direct-human form: --authorized-by alone, without --executed-by or --context.
        args = sj.arguments('jump', [
            '--run', ROOT_RUN, '--to', 'U5:implement',
            '--authorized-by', 'Nex',
            '--reason', 'U1 已在此前运行中完成，人工授权跳过',
        ])
        self.assertEqual((args.target, args.authorized_by, args.executed_by, args.execution, args.context),
                         ('U5:implement', 'Nex', 'Nex', 'direct-human', None))

        # Anonymous direct-human form (both actor flags omitted).
        anon = sj.arguments('jump', ['--run', ROOT_RUN, '--to', 'U5:implement', '--reason', 'skip U1'])
        self.assertEqual((anon.authorized_by, anon.executed_by, anon.execution),
                         ('direct-human', 'direct-human', 'direct-human'))

        # On-behalf execution with distinct human + agent and binding context token.
        agent = sj.arguments('jump', [
            '--run', ROOT_RUN, '--to', 'U5:implement', '--context', 'tok123',
            '--authorized-by', 'Nex', '--executed-by', 'Antigravity', '--reason', 'skip U1',
        ])
        self.assertEqual((agent.authorized_by, agent.executed_by, agent.execution, agent.context),
                         ('Nex', 'Antigravity', 'on-behalf', 'tok123'))

        # Reject invalid actor combinations, missing on-behalf --context, control chars/newlines, and empty values.
        for bad in (
            ['--run', 'not-a-uuid', '--to', 'U5:implement', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', '   ', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--reason', '   '],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--context', '  ', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--executed-by', 'Agent', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--authorized-by', 'Nex', '--executed-by', 'Nex', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--authorized-by', 'direct-human', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--authorized-by', 'Nex', '--executed-by', 'Antigravity', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--authorized-by', 'Nex\n## U1 @ deadbeef', '--reason', 'ok'],
            ['--run', ROOT_RUN, '--to', 'U5:implement', '--context', 'tok123',
             '--authorized-by', 'Nex', '--executed-by', 'Agent\r\n## fake', '--reason', 'ok'],
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sj.arguments('jump', bad)

        # Defense in depth: _build_jump_audit_entry collapses any embedded newlines in actor names.
        entry = sj._build_jump_audit_entry(d, {
            'jump_id': '0' * 24,
            'parent_run_id': ROOT_RUN,
            'root_run_id': ROOT_RUN,
            'target': 'U5:implement',
            'target_kind': 'module',
            'target_scope': 'U5',
            'target_stage': 'implement',
            'skipped_modules': ['U1'],
            'from_head': 'a' * 40,
            'current_base': 'b' * 40,
            'created_at': '2026-12-14T00:00:00+00:00',
            'authorization': {
                'status': sj.SKIPPED_STATUS,
                'reason': 'skip\n## forged',
                'authorized_by': 'Nex\n## U1 @ ' + 'a' * 40,
                'executed_by': 'Bot\r\n## U2 @ ' + 'a' * 40,
                'execution': 'on-behalf',
            },
        }, f"jump to U5:implement @ {'a' * 40} — {sj.SKIPPED_STATUS}")
        self.assertEqual([ln for ln in entry.splitlines() if ln.startswith('## ')],
                         [f"## jump to U5:implement @ {'a' * 40} — {sj.SKIPPED_STATUS}"])

    def test_jump_from_paused_u1_to_u5_implement_preserves_u1_records_skipped_by_human_and_completes_rest(self):
        from_head = self._setup_partitioned_run(u1_commits=True, u1_review_round=True)
        run_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')
        parent_wf_before = (self.parent_home / 'assets' / wc.WORKFLOW_SUBPATH).read_text(encoding='utf-8')

        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
            ctx = sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')

        self.assertEqual(ctx['parent_status'], 'paused')
        self.assertEqual(ctx['target'], 'U5:implement')
        self.assertEqual(ctx['skipped_modules'], ['U1'])
        self.assertEqual(ctx['completed_modules'], [])
        self.assertEqual(ctx['remaining_modules'], ['U5', 'U2'])
        self.assertEqual(ctx['preserved_commits_ahead_of_base'], 2)  # implement U1 + findings fix round

        recorded = {}
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess(recorded)):
            ret = sj.dispatch(
                d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                '--authorized-by', 'Nex',
                '--reason', 'U1 已在此前运行中完成，人工授权跳过',
            )
        self.assertIsNone(ret)
        self.assertEqual(recorded['abandoned'], [ROOT_RUN])
        jump_id = self._claimed_jump_id(ROOT_RUN)
        self.assertIn(f'jump={jump_id}', recorded['cmd'])
        # Parent pinned workflow snapshot untouched.
        self.assertEqual((self.parent_home / 'assets' / wc.WORKFLOW_SUBPATH).read_text(encoding='utf-8'),
                         parent_wf_before)

        child_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_JUMP=jump_id)

        # Unauthorized runtime home rejected.
        with patch.dict(os.environ, {**child_env, 'INPUTS_HOME': str(self.parent_home)}):
            with self.assertRaisesRegex(ValueError, 'private pinned runtime'):
                d.init()

        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            self.assertEqual(d.init(), str(self.plan))
            jump_commit = d.head()
            self.assertEqual(d.git('rev-parse', 'HEAD^'), from_head)
            self.assertEqual(d.git('log', '-1', '--format=%s'),
                             'execute-plan: jump to U5:implement (skipped_by_human)')
            self.assertEqual(
                set(d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()),
                {'docs/plans/feature-code-review.md', 'docs/plans/feature-plan-modules.md'},
            )
            # Idempotent retry of intake does not create a second commit.
            self.assertEqual(d.init(), str(self.plan))
            self.assertEqual(d.head(), jump_commit)

            # A different child run cannot reuse the jump authorization.
            other_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN_2
            other_artifacts.mkdir(parents=True)
            with patch.dict(os.environ, {**child_env, 'ARTIFACTS_DIR': str(other_artifacts)}):
                with self.assertRaisesRegex(ValueError, 'jump authorization belongs to a different run'):
                    d.init()

            # Combining jump with startup or continuation fails closed.
            with patch.dict(os.environ, {**child_env, 'INPUTS_CONTINUATION': 'abcdef0123456789'}):
                with self.assertRaisesRegex(ValueError, 'cannot be combined'):
                    d.init()

            # U1 imported code preserved untouched.
            self.assertEqual(Path('u1.txt').read_text(), 'imported U1 code refined\n')

            # Audit trail in plan-modules.md marks U1 as skipped_by_human (never Completed or fake verification).
            mod_doc = Path('docs/plans/feature-plan-modules.md').read_text(encoding='utf-8')
            self.assertIn('| 1 | `U1` | `skipped_by_human` | — | [skip-audit](./feature-code-review.md#', mod_doc)
            self.assertIn('- Status: `skipped_by_human` (human-authorized jump; not verified or code-reviewed)', mod_doc)
            self.assertIn('U1 已在此前运行中完成，人工授权跳过', mod_doc)
            self.assertIn('`Nex` (direct-human)', mod_doc)
            self.assertNotIn('- Status: Completed', mod_doc)
            self.assertIn('- Whole-plan acceptance: Pending', mod_doc)

            # Audit trail in code-review.md records skipped_by_human + JSON decision evidence.
            review_doc = Path('docs/plans/feature-code-review.md').read_text(encoding='utf-8')
            expected_heading = f'## jump to U5:implement @ {from_head} — skipped_by_human'
            self.assertIn(expected_heading, review_doc)
            self.assertIn('This is an explicit human-authorized skip, not a passing verification or clean code review.',
                          review_doc)
            decision_line = [ln for ln in review_doc.splitlines() if ln.startswith('    {')][-1]
            decision = json.loads(decision_line.strip())
            self.assertEqual(decision['status'], 'skipped_by_human')
            self.assertEqual(decision['skipped_modules'], ['U1'])
            self.assertEqual(decision['target'], 'U5:implement')
            self.assertEqual(decision['authorization']['authorized_by'], 'Nex')

            # Artifacts separate completed vs skipped honestly.
            self.assertEqual(d.load('completed'), {})
            self.assertEqual(list(d.load('skipped')), ['U1'])
            self.assertEqual(d.load('skipped')['U1']['status'], 'skipped_by_human')
            self.assertEqual(d.load('skipped')['U1']['jump_commit'], jump_commit)
            self.assertEqual(d.load('skipped')['U1']['from_head'], from_head)

            # stage-status distinguishes completed_modules vs skipped_modules.
            status = sd.stage_status(d)
            self.assertEqual(status['completed_modules'], [])
            self.assertEqual(status['skipped_modules'], ['U1'])

            # Workflow routing enters modules directly at U5:implement.
            self.assertEqual(d.run_mode(), 'jump_module')
            self.assertEqual(d.modules_route(), 'run')

            u5_ctx = d.select()
            self.assertEqual(u5_ctx['scope'], 'U5')
            self.assertEqual(u5_ctx['base'], jump_commit)
            self.assertEqual(d.implementation_route(), 'implement')

            # U5 normal implement -> verify -> findings -> fix -> clean review.
            Path('u5.txt').write_text('u5 v1\n')
            d.git('add', 'u5.txt')
            d.git('commit', '-qm', 'implement U5')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'u5 tests ok', 'skills': ['worker 1.0']})
            u5_sha1 = d.begin('code')
            diff_text = (child_artifacts / 'execute-plan-review.diff').read_text(encoding='utf-8')
            self.assertIn('u5.txt', diff_text)
            self.assertNotIn('u1.txt', diff_text)
            rep1 = d.review_receipt('code', u5_sha1, self._report(findings=['fix u5 edge case']))
            self.assertEqual(d.review_action(u5_sha1, rep1), 'fix')
            Path('u5.txt').write_text('u5 v2\n')
            self.assertEqual(finish_code(d, u5_sha1, rep1, 'fixed u5 edge case'), 'again')
            u5_sha2 = d.begin('code')
            rep2 = d.review_receipt('code', u5_sha2, self._report())
            self.assertEqual(d.review_action(u5_sha2, rep2), 'clean')
            self.assertEqual(d.advance('U5'), 'again')
            # Replaying modules_route after U5 completes remains valid and idempotent.
            self.assertEqual(d.modules_route(), 'run')

            # U2 normal implement -> verify -> clean review.
            u2_ctx = d.select()
            self.assertEqual(u2_ctx['scope'], 'U2')
            Path('u2.txt').write_text('u2 v1\n')
            d.git('add', 'u2.txt')
            d.git('commit', '-qm', 'implement U2')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'u2 tests ok', 'skills': ['worker 1.0']})
            u2_sha = d.begin('code')
            rep_u2 = d.review_receipt('code', u2_sha, self._report())
            self.assertEqual(d.review_action(u2_sha, rep_u2), 'clean')
            self.assertEqual(d.advance('U2'), 'done')

            # Whole-plan integration review runs normally across U1 + U5 + U2.
            self.assertEqual(d.final_scope(), 'required')
            final_sha = d.begin('code')
            final_diff = (child_artifacts / 'execute-plan-review.diff').read_text(encoding='utf-8')
            for fname in ('u1.txt', 'u5.txt', 'u2.txt'):
                self.assertIn(fname, final_diff)
            rep_final = d.review_receipt('code', final_sha, self._report())
            self.assertEqual(d.review_action(final_sha, rep_final), 'clean')

            # Final modules doc keeps U1 as skipped_by_human, U5 & U2 as Completed, and whole-plan Passed.
            final_mod_doc = Path('docs/plans/feature-plan-modules.md').read_text(encoding='utf-8')
            self.assertEqual(final_mod_doc.count('- Status: `skipped_by_human`'), 1)
            self.assertEqual(final_mod_doc.count('- Status: Completed'), 2)
            self.assertIn('- Whole-plan acceptance: Passed', final_mod_doc)
            self.assertEqual(list(d.load('completed')), ['U5', 'U2'])
            self.assertEqual(list(d.load('skipped')), ['U1'])

    def test_multi_module_skip_then_continue_review_then_jump_to_final_plan(self):
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 works'},
            {'refs': ['U2'], 'reason': 'second', 'acceptance': 'U2 works'},
            {'refs': ['U3'], 'reason': 'third', 'acceptance': 'U3 works'},
            {'refs': ['U4'], 'reason': 'fourth', 'acceptance': 'U4 works'},
        ]
        self._setup_partitioned_run(
            groups=groups,
            u1_commits=True,
            u1_review_round=False,
            plan_text='### U1. First\n### U2. Second\n### U3. Third\n### U4. Fourth\n',
        )
        run1 = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='cancelled')

        # 1) Jump from U1 over BOTH U1 and U2 directly to U3:implement.
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run1})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx1 = sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U3:implement')
            self.assertEqual(ctx1['skipped_modules'], ['U1', 'U2'])
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U3:implement', '--context', ctx1['token'],
                        '--authorized-by', 'Nex', '--executed-by', 'Agent', '--reason', 'skip U1 and U2')

        jump1 = self._claimed_jump_id(ROOT_RUN)
        jump1_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump1 / 'runtime'
        jump1_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        jump1_artifacts.mkdir(parents=True)
        env1 = dict(os.environ, ARTIFACTS_DIR=str(jump1_artifacts),
                    INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                    INPUTS_HOME=str(jump1_runtime), INPUTS_JUMP=jump1)

        with patch.object(d, 'HOME', jump1_runtime), patch.dict(os.environ, env1):
            d.init()
            self.assertEqual(d.select()['scope'], 'U3')
            Path('u3.txt').write_text('u3 v0\n')
            d.git('add', 'u3.txt')
            d.git('commit', '-qm', 'implement U3')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': []})
            # Exhaust 5 review rounds on U3.
            for i in range(1, 6):
                s = d.begin('code')
                r = d.review_receipt('code', s, self._report(findings=[f'u3 issue {i}']))
                self.assertEqual(d.review_action(s, r), 'fix')
                Path('u3.txt').write_text(f'u3 v{i}\n')
                self.assertEqual(finish_code(d, s, r, f'u3 fix {i}'), 'again')

        # 2) Continue U3 code review from the jumped run (jump -> continue-review!).
        run2 = self._archon_run(CHILD_RUN, artifacts=jump1_artifacts, home=jump1_runtime,
                                status='failed', jump=jump1, first_node='modules.review_code',
                                prior_limit=5, outer_iteration=1)
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({CHILD_RUN: run2})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            cont_ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', CHILD_RUN, '--add-rounds', '3')
            self.assertEqual(cont_ctx['root_run_id'], ROOT_RUN)
            self.assertEqual(cont_ctx['scope'], 'U3')
            self.assertEqual(cont_ctx['skipped_modules'], ['U1', 'U2'])
            self.assertEqual(cont_ctx['completed_modules'], [])
            rc_cont.dispatch(d, 'continue-review', '--run', CHILD_RUN, '--add-rounds', '3',
                             '--context', cont_ctx['token'], '--reason', 'add 3 rounds for U3')

        cont_claim = self.gitdir / rc_cont.CONT_DIR_NAME / 'by-parent' / f'{CHILD_RUN}.json'
        cont_id = json.loads(cont_claim.read_text(encoding='utf-8'))['continuation_id']
        cont_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        cont_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN_2
        cont_artifacts.mkdir(parents=True)
        env2 = dict(os.environ, ARTIFACTS_DIR=str(cont_artifacts),
                    INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                    INPUTS_HOME=str(cont_runtime), INPUTS_CONTINUATION=cont_id)

        with patch.object(d, 'HOME', cont_runtime), patch.dict(os.environ, env2):
            d.init()
            self.assertEqual(list(d.load('skipped')), ['U1', 'U2'])
            s = d.begin('code')
            r = d.review_receipt('code', s, self._report())
            self.assertEqual(d.review_action(s, r), 'clean')
            self.assertEqual(d.advance_continued(), 'again')
            self.assertEqual(d.modules_route(), 'run')

        # 3) Now jump from the continuation run over U4 directly to final-plan:review!
        run3 = self._archon_run(CHILD_RUN_2, artifacts=cont_artifacts, home=cont_runtime,
                                status='paused', continuation=cont_id)
        with patch.object(sj, 'archon', side_effect=self._fake_archon({CHILD_RUN_2: run3})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess()):
            ctx3 = sj.dispatch(d, 'jump-context', '--run', CHILD_RUN_2, '--to', 'final-plan:review')
            self.assertEqual(ctx3['root_run_id'], ROOT_RUN)
            self.assertEqual(ctx3['skipped_modules'], ['U4'])
            self.assertEqual(ctx3['completed_modules'], ['U3'])
            self.assertEqual(ctx3['previously_skipped_modules'], ['U1', 'U2'])
            sj.dispatch(d, 'jump', '--run', CHILD_RUN_2, '--to', 'final-plan:review',
                        '--authorized-by', 'Nex', '--reason', 'skip U4 and run whole-plan review')

        jump2 = self._claimed_jump_id(CHILD_RUN_2)
        jump2_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump2 / 'runtime'
        jump2_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN_3
        jump2_artifacts.mkdir(parents=True)
        env3 = dict(os.environ, ARTIFACTS_DIR=str(jump2_artifacts),
                    INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                    INPUTS_HOME=str(jump2_runtime), INPUTS_JUMP=jump2)

        with patch.object(d, 'HOME', jump2_runtime), patch.dict(os.environ, env3):
            d.init()
            self.assertEqual(d.run_mode(), 'jump_final')
            self.assertEqual(d.modules_route(), 'skip')
            # Before final_scope writes execute-plan-scope.json, stage-status and resume-stage
            # (both default and explicit --from) must agree on final_review.code_review.
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'final_review.code_review')
            for kw in ({}, {'resume_from': 'final_review.code_review'}, {'resume_from': 'review'}):
                resumed = sd.prepare_stage_resume(d, **kw)
                self.assertEqual(resumed['status'], 'ready')
                self.assertEqual(resumed['resume_from'], 'final_review.code_review')
                self.assertEqual(resumed['module'], 'final-plan')
            # Dirty working tree still fails closed before final_scope.
            Path('dirty-before-final.txt').write_text('dirty\n', encoding='utf-8')
            try:
                with self.assertRaisesRegex(ValueError, 'working tree must be clean'):
                    sd.prepare_stage_resume(d)
            finally:
                Path('dirty-before-final.txt').unlink()
            self.assertEqual(d.final_scope(), 'required')
            s = d.begin('code')
            r = d.review_receipt('code', s, self._report())
            self.assertEqual(d.review_action(s, r), 'clean')

            doc = Path('docs/plans/feature-plan-modules.md').read_text(encoding='utf-8')
            self.assertEqual(doc.count('- Status: `skipped_by_human`'), 3)  # U1, U2, U4
            self.assertEqual(doc.count('- Status: Completed'), 1)           # U3
            self.assertIn('- Whole-plan acceptance: Passed', doc)

    def test_write_ahead_crash_recovery_and_rejected_hook(self):
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        run_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='cancelled')
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess()):
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                        '--authorized-by', 'Nex', '--reason', 'crash test')

        jump_id = self._claimed_jump_id(ROOT_RUN)
        child_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_JUMP=jump_id)

        real_store = d.store

        def crash_before_jump_store(key, value):
            if key == 'jump':
                raise KeyboardInterrupt
            real_store(key, value)

        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            with patch.object(d, 'store', side_effect=crash_before_jump_store), self.assertRaises(KeyboardInterrupt):
                d.init()
            landed = d.head()
            self.assertFalse(d.file_for('jump').exists())
            # Retry recovers exact landed commit without duplicating it.
            self.assertEqual(d.init(), str(self.plan))
            self.assertEqual(d.head(), landed)
            self.assertTrue(d.file_for('jump').exists())

    def test_rejected_hook_on_jump_commit_is_not_retried(self):
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        run_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='cancelled')
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess()):
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                        '--authorized-by', 'Nex', '--reason', 'hook test')

        jump_id = self._claimed_jump_id(ROOT_RUN)
        child_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        hooks = self.root / 'hooks'
        hooks.mkdir()
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\necho rejected >> "$0.count"\nexit 1\n')
        hook.chmod(0o755)
        d.git('config', 'core.hooksPath', str(hooks))

        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_JUMP=jump_id)
        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            with self.assertRaises(ValueError):
                d.init()
            with self.assertRaisesRegex(ValueError, 'hook'):
                d.init()
        self.assertEqual((hooks / 'pre-commit.count').read_text().splitlines(), ['rejected'])

    def test_rejection_cases_and_legacy_run(self):
        head = self._setup_partitioned_run(u1_commits=False, u1_review_round=False)
        paused = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')

        def check_rejected(run_doc, target, pattern):
            with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
                with self.assertRaisesRegex(ValueError, pattern):
                    sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', target)

        # 1. Running (pause requested) and completed runs are rejected.
        running = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                                   status='running', pause_requested=True)
        check_rejected(running, 'U5:implement', 'pause requested')
        completed_run = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                                         status='completed')
        check_rejected(completed_run, 'U5:implement', 'paused, failed, or cancelled')

        # 2. Invalid targets, current module without skip, empty code for final-plan:review.
        check_rejected(paused, 'U5', 'expected <module-scope>:implement')
        check_rejected(paused, 'U5:review', "only supports '<module>:implement'")
        check_rejected(paused, 'U99:implement', 'unknown jump target module')
        check_rejected(paused, 'U1:implement', 'already positioned at module U1')
        check_rejected(paused, 'final-plan:implement', "only supports 'final-plan:review'")
        check_rejected(paused, 'final-plan:review', 'no committed code changes')

        # 3. Wrong --context token fails before creating lock directory.
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})):
            with self.assertRaisesRegex(ValueError, 'context changed'):
                sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                            '--context', 'bad-token', '--reason', 'skip U1')
        self.assertFalse((self.gitdir / sj.JUMP_DIR_NAME).exists())

        # 4. Dirty working tree rejected.
        Path('dirty.txt').write_text('uncommitted\n')
        try:
            check_rejected(paused, 'U5:implement', 'dirty')
        finally:
            Path('dirty.txt').unlink()

        # 5. Pending uncommitted code-commit rejected.
        cc_path = self.parent_artifacts / 'execute-plan-code-commit.json'
        cc_path.write_text(json.dumps({'parent': head, 'prepare': {}}), encoding='utf-8')
        try:
            check_rejected(paused, 'U5:implement', 'pending uncommitted code-commit')
        finally:
            cc_path.unlink()

        # 6. Missing partition rejected.
        part_path = self.parent_artifacts / 'execute-plan-partition.json'
        saved_part = part_path.read_text(encoding='utf-8')
        part_path.unlink()
        try:
            check_rejected(paused, 'U5:implement', 'completed module partition')
        finally:
            part_path.write_text(saved_part, encoding='utf-8')

        # 7. Symlinked jump directory rejected.
        outside = self.root / 'outside'
        outside.mkdir()
        (self.gitdir / sj.JUMP_DIR_NAME).symlink_to(outside)
        try:
            check_rejected(paused, 'U5:implement', 'symlinked path')
        finally:
            (self.gitdir / sj.JUMP_DIR_NAME).unlink()

        # 8. Grouped module ref gives helpful message.
        part_obj = json.loads(saved_part)
        part_obj['modules'] = [
            {'refs': ['U1'], 'reason': 'r1', 'acceptance': 'a1'},
            {'refs': ['U5', 'U2'], 'reason': 'r2', 'acceptance': 'a2'},
        ]
        part_path.write_text(json.dumps(part_obj), encoding='utf-8')
        try:
            check_rejected(paused, 'U2:implement', "part of grouped module 'U5,U2'")
        finally:
            part_path.write_text(saved_part, encoding='utf-8')

        # 9. Real clean review commit at HEAD (awaiting advance) hits the clean-review resume guard
        # rather than a false protected-path tamper error.
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            d.select()
            Path('u1.txt').write_text('clean U1 code\n')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
            c_sha = d.begin('code')
            rep = d.review_receipt('code', c_sha, self._report(findings=[]))
            self.assertEqual(d.review_action(c_sha, rep), 'clean')
        check_rejected(paused, 'U5:implement', 'already has a clean review commit')

        # 10. All modules resolved with a final-plan findings commit hits the all-resolved guard
        # rather than a false protected-path tamper error.
        with patch.dict(os.environ, env):
            d.advance('U1')
            for mod_name in ('U5', 'U2'):
                d.select()
                Path(f'{mod_name.lower()}.txt').write_text(f'{mod_name} code\n')
                d.git('add', f'{mod_name.lower()}.txt')
                d.git('commit', '-qm', f'implement {mod_name}')
                d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
                m_sha = d.begin('code')
                m_rep = d.review_receipt('code', m_sha, self._report(findings=[]))
                self.assertEqual(d.review_action(m_sha, m_rep), 'clean')
                d.advance(mod_name)
            d.final_scope()
            f_sha = d.begin('code')
            f_rep = d.review_receipt('code', f_sha, self._report(findings=['final nit']))
            self.assertEqual(d.review_action(f_sha, f_rep), 'fix')
            Path('u2.txt').write_text('U2 refined\n')
            self.assertEqual(finish_code(d, f_sha, f_rep, 'fix final nit'), 'again')
        check_rejected(paused, 'final-plan:review', 'all modules are already resolved')

    def test_legacy_run_without_modules_file(self):
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False, legacy_no_modules=True)
        run_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess()):
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                        '--authorized-by', 'Nex', '--reason', 'legacy skip U1')
        jump_id = self._claimed_jump_id(ROOT_RUN)
        child_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump_id / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_JUMP=jump_id)
        with patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
            d.init()
            self.assertFalse(d.modules_journal().exists())
            self.assertIn('skipped_by_human', d.code_journal().read_text(encoding='utf-8'))
            self.assertEqual(d.select()['scope'], 'U5')


if __name__ == '__main__':
    unittest.main()
