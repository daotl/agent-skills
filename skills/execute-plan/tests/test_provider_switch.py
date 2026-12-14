"""Acceptance, unit, concurrency, crash-recovery, and seam tests for provider_switch."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import linked_run as lr
import provider_switch as ps
import review_continuation as rc_cont
import run_watch as rw
import stage_diagnostics as sd
import stage_jump as sj
import workflow_config as wc


ROOT_RUN = '11111111-1111-4111-8111-111111111111'
JUMP_RUN = '22222222-2222-4222-8222-222222222222'
SWITCH_CHILD_RUN = '33333333-3333-4333-8333-333333333333'
SECOND_CHILD_RUN = '44444444-4444-4444-8444-444444444444'


def _agy_ready_adapter(provider, *, model=None, effort=None, **_kwargs):
    if provider == 'agy':
        return {
            'provider': 'agy',
            'cli_reachable': True,
            'cli_path': '/usr/local/bin/agy',
            'workflow_adapter_available': True,
            'installed_providers': ['pi', 'agy'],
            'adapter_source': 'archon-provider:agy',
            'authenticated': True,
            'auth_detail': 'agy authenticated',
            'models': ['gemini-4-neon-high', 'gemini-4-neon-medium'],
            'supported_efforts': {'gemini-4-neon-high': ['medium', 'high']},
            'capabilities': {
                'noninteractive': True,
                'structured_output': True,
                'read_only': True,
                'write_tools': True,
                'shell_exec': True,
            },
            'supported_execution_paths': ['linked_snapshot'],
        }
    return {
        'provider': provider,
        'cli_reachable': provider == 'pi',
        'cli_path': '/usr/local/bin/pi' if provider == 'pi' else None,
        'workflow_adapter_available': provider == 'pi',
        'installed_providers': ['pi'],
        'adapter_source': 'archon-provider:pi' if provider == 'pi' else None,
        'authenticated': provider == 'pi',
        'auth_detail': 'pi authenticated' if provider == 'pi' else None,
        'models': ['openai/gpt-6.3-astra', 'custom-openai/gemini-4-neon-xhigh'] if provider == 'pi' else None,
        'supported_efforts': {'openai/gpt-6.3-astra': ['low', 'medium'], 'custom-openai/gemini-4-neon-xhigh': ['xhigh']},
        'capabilities': {
            'noninteractive': True,
            'structured_output': True,
            'read_only': True,
            'write_tools': True,
            'shell_exec': True,
        },
        'supported_execution_paths': ['linked_snapshot'] if provider == 'pi' else [],
    }


def _pi_only_with_standalone_agy_cli(provider, *, model=None, effort=None, **_kwargs):
    if provider == 'agy':
        return {
            'provider': 'agy',
            'cli_reachable': True,
            'cli_path': '/opt/homebrew/bin/agy',
            'workflow_adapter_available': False,
            'installed_providers': ['pi'],
            'adapter_source': None,
            'authenticated': None,
            'auth_detail': None,
            'models': None,
            'supported_efforts': None,
            'capabilities': {
                'noninteractive': False,
                'structured_output': False,
                'read_only': False,
                'write_tools': False,
                'shell_exec': False,
            },
            'supported_execution_paths': [],
        }
    return _agy_ready_adapter(provider, model=model, effort=effort)


class ProviderSwitchTestBase(unittest.TestCase):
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
        self.plan.write_text('### U1. First\n### U5. Fifth\n### U2. Second\n', encoding='utf-8')
        cfg = Path('.execute-plan/config.toml')
        cfg.parent.mkdir(parents=True)
        cfg.write_text(
            'template = "compound-engineering"\n\n'
            '[plan_review]\nmax_iterations = 10\n\n'
            '[code_review]\nmax_iterations = 20\n\n'
            '[final_review]\nmax_iterations = 20\n\n'
            '[[verify]]\npaths = ["*.txt"]\nrun = ["true"]\n',
            encoding='utf-8',
        )
        d.git('add', str(self.plan), str(cfg))
        d.git('commit', '-qm', 'initial plan and config')
        self.approved_rev = d.head()

        self.branch = d.branch(self.plan, self.approved_rev)
        self.ws = self.root / 'repo-execute-plan-runs' / self.branch.split('/')[1]
        self.ws.parent.mkdir(parents=True, exist_ok=True)
        d.git('worktree', 'add', '-qb', self.branch, str(self.ws), self.approved_rev)
        os.chdir(self.ws)

        self.gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
        self.parent_home = self.gitdir / 'execute-plan-runtime'
        self._install_runtime(self.parent_home, {'plan_review': 10, 'code_review': 20, 'final_review': 20})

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

    def _report(self, findings=(), summary='review summary', **extra):
        rep = dict(
            coverage_complete=True,
            findings=list(findings),
            blockers=[],
            summary=summary,
            skills=['compound-engineering 3.40.0 (ce-code-review)'],
            missing_tasks=[],
            decisions=[],
            prerequisites=[],
        )
        rep.update(extra)
        return rep

    def _archon_run(
        self,
        run_id,
        *,
        artifacts,
        home,
        status='failed',
        first_node='modules.review_code.code_receipt',
        error='OpenAI subscription quota exhausted (insufficient_quota)',
        continuation=None,
        jump=None,
        switch=None,
        ai_configuration=None,
        attention=None,
    ):
        inputs = {'plan': str(self.plan), 'rev': self.approved_rev, 'home': str(home)}
        if continuation is not None:
            inputs['continuation'] = continuation
        if jump is not None:
            inputs['jump'] = jump
        if switch is not None:
            inputs['switch'] = switch
        if ai_configuration is None:
            ai_configuration = {
                'assistant': 'pi',
                'assistants': {
                    'pi': {
                        'model': 'openai/gpt-6.3-astra',
                        'effort': 'medium',
                    }
                },
            }
        metadata = {
            'inputs': inputs,
            'workflow_source': {'origin': str(home / 'assets')},
            'ai_configuration': ai_configuration,
        }
        if status == 'paused':
            metadata['operator_pause'] = {
                'requested': {'at': '2026-12-14T10:00:00.000Z', 'via': 'cli'},
                'pausedAt': '2026-12-14T10:01:00.000Z',
            }
        terminal_record = None
        if status == 'failed':
            nodes = [{'node_id': first_node, 'state': 'failed', 'failure_kind': 'node_failed', 'error': error}]
            if '.' in first_node:
                parent_group = first_node.split('.', 1)[0]
                nodes.insert(0, {'node_id': parent_group, 'state': 'failed', 'failure_kind': 'child_failed', 'error': 'child failed'})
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
        doc = {
            'id': run_id,
            'workflow_name': 'execute-plan',
            'status': status,
            'working_path': str(self.ws),
            'codebase_id': self.project['id'],
            'output_root': str(self.archon_root),
            'completed_at': '2026-12-14T10:05:00.000Z' if status in ('failed', 'cancelled') else None,
            'last_activity_at': '2026-12-14T10:05:00.000Z',
            'metadata': metadata,
            'terminal_record': terminal_record,
            'loop_rounds': [],
        }
        if attention is not None:
            doc['attention'] = attention
        return doc

    def _fake_archon(self, runs_by_id):
        def _call(*args):
            if args[:2] == ('workflow', 'get'):
                run_id = args[2]
                if run_id not in runs_by_id:
                    raise ValueError(f'unknown run {run_id}')
                return runs_by_id[run_id]
            if args[:2] == ('workflow', 'runs'):
                return {'runs': list(runs_by_id.values())}
            if args[:2] == ('project', 'list'):
                return {'projects': [self.project]}
            raise AssertionError(f'unexpected archon call: {args}')
        return _call

    def _setup_agentgateway_u5_round16(self, *, require_independent_peer=False, configured_peer_provider=None):
        """Build the exact Agentgateway fixture:
        - Plan accepted_by_human (not clean)
        - Partitioned into U1, U5, U2
        - U1 skipped_by_human via stage jump
        - U5 implemented, verified, 15 committed findings rounds (out of 20), interrupted at round 16
          after 4 of 12 local reviewer roles saved valid results.
        """
        groups = [
            {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'U1 works'},
            {'refs': ['U5'], 'reason': 'fifth unit', 'acceptance': 'U5 works'},
            {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'U2 works'},
        ]
        env_root = dict(
            os.environ,
            ARTIFACTS_DIR=str(self.parent_artifacts),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            # Mid-review human acceptance (accepted_by_human)
            p_sha = d.begin('plan')
            bad_plan = self._report(findings=['minor risk'], coverage_complete=False, blockers=['timeout'])
            with self.assertRaises(ValueError):
                d.review_receipt('plan', p_sha, bad_plan)
            acc_ctx = d.acceptance_context()
            d.accept_plan(acc_ctx['token'], 'Human accepted plan draft and risks', 'Nex', 'Pi assistant')
            self.assertEqual(d.plan_route(), 'accepted_by_human')
            reviewed_sha = d.head()
            d.prepare({'modules': groups}, reviewed_sha)

        # Jump U1 -> U5:implement (recording U1 as skipped_by_human)
        root_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')
        recorded_jump = {}
        real_run = subprocess.run

        def _jump_run(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                recorded_jump['cmd'] = cmd
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, **kwargs)

        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: root_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=_jump_run):
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                        '--authorized-by', 'Nex', '--reason', 'U1 already completed previously')

        jump_claim = json.loads((self.gitdir / sj.JUMP_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').read_text())
        jump_id = jump_claim['jump_id']
        jump_runtime = self.gitdir / sj.JUMP_DIR_NAME / jump_id / 'runtime'
        jump_artifacts = self.archon_root / 'artifacts' / 'runs' / JUMP_RUN
        jump_artifacts.mkdir(parents=True)

        env_jump = dict(
            os.environ,
            ARTIFACTS_DIR=str(jump_artifacts),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(jump_runtime),
            INPUTS_JUMP=jump_id,
        )
        with patch.dict(os.environ, env_jump), patch.object(d, 'HOME', jump_runtime):
            d.init()
            self.assertEqual(d.run_mode(), 'jump_module')
            u5_ctx = d.select()
            self.assertEqual(u5_ctx['scope'], 'U5')
            u5_base = u5_ctx['base']
            Path('u5.txt').write_text('u5 v0\n', encoding='utf-8')
            d.git('add', 'u5.txt')
            d.git('commit', '-qm', 'implement U5')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok',
                           'skills': ['compound-engineering 3.40.0 (ce-work)']})
            # 15 committed findings rounds
            for i in range(1, 16):
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report(findings=[f'U5 finding round {i}']))
                self.assertEqual(d.review_action(c_sha, rep), 'fix')
                Path('u5.txt').write_text(f'u5 v{i}\n', encoding='utf-8')
                self.assertEqual(d.finish('code', c_sha, rep, f'fixed round {i}'), 'again')

            # Round 16 begins, produces authoritative patch, then stops at code_receipt with 4/12 valid results
            r16_head = d.begin('code')
            patch_sha, _ = ps.compute_authoritative_patch_digest(d, u5_base, r16_head)
            partial_roles = []
            for idx in range(1, 5):
                partial_roles.append({
                    'role': f'local-reviewer-{idx}',
                    'status': 'completed',
                    'route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
                    'input_binding': {
                        'scope': 'U5',
                        'base': u5_base,
                        'head': r16_head,
                        'patch_sha256': patch_sha,
                    },
                    'summary': f'role {idx} clean',
                    'findings': [],
                    'artifact_path': f'/tmp/ce-r16-role-{idx}.json',
                })
            for idx in range(5, 13):
                partial_roles.append({
                    'role': f'local-reviewer-{idx}',
                    'status': 'interrupted' if idx == 5 else 'not_started',
                    'route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
                })
            review_policy = {'reuse_across_route_switch': True, 'require_independent_peer': require_independent_peer}
            if configured_peer_provider is not None:
                review_policy['configured_peer'] = {'provider': configured_peer_provider, 'model': None}
            d.store('partial-review', {
                'schema_version': 1,
                'kind': 'code',
                'scope': 'U5',
                'base': u5_base,
                'head': r16_head,
                'patch_sha256': patch_sha,
                'review_policy': review_policy,
                'roster': [f'local-reviewer-{i}' for i in range(1, 13)],
                'roles': partial_roles,
            })
            # Quota failure leaves blocked receipt in recovery.json
            blocked_rep = self._report(
                coverage_complete=False,
                blockers=['OpenAI subscription quota exhausted after 4 of 12 roles'],
                missing_tasks=[f'local-reviewer-{i}: quota_exhausted' for i in range(5, 13)],
            )
            with self.assertRaises(ValueError):
                d.review_receipt('code', r16_head, blocked_rep)

        jump_run_doc = self._archon_run(
            JUMP_RUN,
            artifacts=jump_artifacts,
            home=jump_runtime,
            status='failed',
            first_node='modules.review_code.code_receipt',
            error='OpenAI subscription quota exhausted (insufficient_quota)',
            jump=jump_id,
        )
        return {
            'jump_id': jump_id,
            'jump_runtime': jump_runtime,
            'jump_artifacts': jump_artifacts,
            'jump_run_doc': jump_run_doc,
            'u5_base': u5_base,
            'r16_head': r16_head,
            'patch_sha': patch_sha,
        }


class ProviderSwitchAcceptanceTests(ProviderSwitchTestBase):
    def test_u5_round16_quota_exhaustion_preserves_four_roles_runs_eight_and_fix_on_gemini_high(self):
        fx = self._setup_agentgateway_u5_round16()
        runs = {JUMP_RUN: fx['jump_run_doc']}

        # 1. Read-only switch-context preview
        ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertIsNotNone(ctx['token'])
        self.assertEqual(ctx['stop_diagnosis']['category'], 'quota_exhausted')
        self.assertFalse(ctx['stop_diagnosis']['retry_original_safe'])
        self.assertIsNone(ctx['stop_diagnosis']['reset_at'])  # Never fabricated when provider gave none
        self.assertEqual(ctx['route']['old']['provider'], 'pi')
        self.assertEqual(ctx['route']['old']['model'], 'openai/gpt-6.3-astra')
        self.assertEqual(ctx['route']['old']['effort'], 'medium')
        self.assertEqual(ctx['route']['requested'], {
            'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining',
        })
        self.assertEqual(ctx['route']['resolved']['provider'], 'agy')
        self.assertEqual(ctx['route']['resolved']['model'], 'gemini-4-neon-high')
        self.assertEqual(ctx['route']['resolved']['effort'], 'high')
        self.assertFalse(ctx['route']['observed']['probed'])
        self.assertEqual(ctx['patch_sha256'], fx['patch_sha'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_module_review')
        self.assertEqual(ctx['resume_plan']['active_scope'], 'U5')
        self.assertEqual(ctx['resume_plan']['used_rounds'], 15)
        self.assertEqual(ctx['resume_plan']['remaining_rounds'], 5)  # Round 16 not counted as findings round
        self.assertEqual(ctx['resume_plan']['skipped_modules'], ['U1'])
        self.assertEqual(ctx['resume_plan']['remaining_modules'], ['U2'])
        self.assertTrue(ctx['resume_plan']['plan_accepted_by_human'])
        # Partial review reuse: 4 original roles preserved with original provenance, 8 remaining on Gemini High
        ev = ctx['evidence_reuse']
        self.assertTrue(ev['has_partial_evidence'])
        self.assertTrue(ev['mixed_model_review'])
        self.assertEqual(ev['reuse_count'], 4)
        self.assertEqual(ev['rerun_count'], 8)
        self.assertEqual(
            [r['role'] for r in ev['reusable_roles']],
            ['local-reviewer-1', 'local-reviewer-2', 'local-reviewer-3', 'local-reviewer-4'],
        )
        for reused in ev['reusable_roles']:
            self.assertEqual(reused['original_route'], {
                'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium',
            })
        self.assertEqual(
            [r['role'] for r in ev['rerun_roles']],
            [f'local-reviewer-{i}' for i in range(5, 13)],
        )
        # Switch-context wrote nothing to disk
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME).exists())

        # 2. Execute switch-provider (with exact CLI syntax from specification!)
        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN,
            '--context', ctx['token'],
            '--authorized-by', 'Nex',
            '--executed-by', 'Pi assistant',
            '--reason', 'OpenAI subscription quota exhausted; use native Gemini 4 Neon High for remaining work.',
        ])
        dispatched = {}
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        def _fake_run(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                dispatched['cmd'] = cmd
                # Extract switch id and runtime from cmd
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_artifacts.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN,
                    artifacts=child_artifacts,
                    home=Path(sw_home),
                    status='running',
                    switch=sw_id,
                    ai_configuration={
                        'assistant': 'agy',
                        'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}},
                    },
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            return subprocess.run(cmd, **kwargs)

        def _fake_logs(run_id):
            self.assertEqual(run_id, SWITCH_CHILD_RUN)
            return json.dumps({
                'node_id': 'continued_module_review.code_review',
                'provider': 'agy',
                'model': 'gemini-4-neon-high',
                'effort': 'high',
                'type': 'provider_complete',
                'timestamp': '2026-12-14T10:10:00.000Z',
                'ok': True,
            }) + '\n'

        result = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=_fake_run,
            adapter_inspector=_agy_ready_adapter,
            logs_fn=_fake_logs,
        )
        self.assertEqual(result['child_run_id'], SWITCH_CHILD_RUN)
        self.assertTrue(result['proof']['verified'])
        self.assertEqual(result['proof']['observed_route'], {
            'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high',
        })
        self.assertEqual(result['watcher_reattach'], f'watch-run --run {SWITCH_CHILD_RUN}')

        # Verify child's pinned workflow YAML routes ALL nodes (review, fix_code, U2 implement, final_review) to Gemini High
        # and keeps exact remaining_rounds=5 on continued_module_review and 20 on later modules/final!
        sw_id = result['switch_id']
        sw_runtime = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        sw_wf_text = (sw_runtime / 'assets' / wc.WORKFLOW_SUBPATH).read_text(encoding='utf-8')
        self.assertEqual(wc.read_workflow_route(sw_wf_text), {
            'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high',
        })
        self.assertEqual(wc.read_workflow_max_iterations(sw_wf_text, 'continued_module_review'), 5)
        self.assertEqual(wc.read_workflow_max_iterations(sw_wf_text, 'review_code'), 20)
        self.assertEqual(wc.read_workflow_max_iterations(sw_wf_text, 'final_review'), 20)

        # Verify real Archon validates the route-rendered workflow YAML (no schema/syntax errors!)
        with tempfile.TemporaryDirectory() as ah_tmp:
            val_env = {**os.environ, 'ARCHON_HOME': ah_tmp, 'DATABASE_URL': '', 'ARCHON_TELEMETRY_DISABLED': '1'}
            val = subprocess.run(
                ['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(sw_runtime / 'assets')],
                capture_output=True, text=True, env=val_env,
            )
            self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
            self.assertNotIn('unknown key', (val.stdout + val.stderr).lower())

        # 3. Seed and execute inside child run: round 16 review -> fix_code (on Gemini High!) -> round 17 clean -> advance U5 -> U2!
        env_child = dict(
            os.environ,
            ARTIFACTS_DIR=str(child_artifacts),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(sw_runtime),
            INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_runtime):
            d.init()
            self.assertEqual(d.run_mode(), 'switch_module_review')
            self.assertEqual(d.code_route(), 'review')
            c_sha = d.begin('code')
            self.assertEqual(c_sha, fx['r16_head'])
            # Stage method (ce-code-review) is preserved, with switch & partial-evidence guidance attached
            review_prompt = d.workflow_stage('code_review')
            self.assertIn('ce-code-review', review_prompt)
            self.assertIn('execute-plan-switch-evidence.json', review_prompt)
            self.assertIn('agy/gemini-4-neon-high', review_prompt)

            # Mixed-model receipt preserving original 4 roles under OpenAI and 8 roles under Gemini High
            role_routes = [
                {'role': f'local-reviewer-{i}', 'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium', 'reused': True}
                for i in range(1, 5)
            ] + [
                {'role': f'local-reviewer-{i}', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'reused': False}
                for i in range(5, 13)
            ]
            r16_rep = d.review_receipt('code', c_sha, self._report(
                findings=['round 16 edge case found by Gemini High'],
                role_routes=role_routes,
            ))
            self.assertEqual(d.review_action(c_sha, r16_rep), 'fix')
            # Next fix node also carries Gemini High switch context
            fix_prompt = d.workflow_stage('fix')
            self.assertIn('agy/gemini-4-neon-high', fix_prompt)
            Path('u5.txt').write_text('u5 v16 fixed by gemini high\n', encoding='utf-8')
            self.assertEqual(d.finish('code', c_sha, r16_rep, 'fixed round 16 on Gemini High'), 'again')

            # Round 17 clean closes U5
            r17_sha = d.begin('code')
            r17_rep = d.review_receipt('code', r17_sha, self._report(summary='U5 round 17 clean'))
            self.assertEqual(d.review_action(r17_sha, r17_rep), 'clean')
            self.assertEqual(d.advance_continued(), 'again')
            self.assertEqual(d.modules_route(), 'run')

            # Journal records Execution route and mixed-model Role routes provenance!
            journal_text = d.code_journal().read_text(encoding='utf-8')
            self.assertIn('Execution route: agy/gemini-4-neon-high (effort=high;', journal_text)
            self.assertIn('authorized_by=Nex', journal_text)
            self.assertIn('local-reviewer-1=pi/openai/gpt-6.3-astra@medium [reused]', journal_text)
            self.assertIn('local-reviewer-5=agy/gemini-4-neon-high@high', journal_text)

            # U1 remains skipped_by_human, U5 Completed, next module is U2!
            mods_doc = d.modules_journal().read_text(encoding='utf-8')
            self.assertIn('skipped_by_human', mods_doc)
            u2_ctx = d.select()
            self.assertEqual(u2_ctx['scope'], 'U2')

    def test_preflight_distinguishes_standalone_cli_from_missing_workflow_adapter(self):
        fx = self._setup_agentgateway_u5_round16()
        runs = {JUMP_RUN: fx['jump_run_doc']}

        ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_pi_only_with_standalone_agy_cli,
        )
        self.assertFalse(ctx['eligible'])
        self.assertIsNone(ctx['token'])
        self.assertTrue(ctx['preflight']['cli_reachable'])
        self.assertEqual(ctx['preflight']['cli_path'], '/opt/homebrew/bin/agy')
        self.assertFalse(ctx['preflight']['workflow_adapter_available'])
        self.assertEqual(ctx['preflight']['installed_providers'], ['pi'])
        self.assertIsNone(ctx['route']['resolved']['provider'])
        self.assertTrue(any('does not register an Archon workflow provider' in s for s in ctx['actionable_instructions']))
        # Failed preflight changed nothing and left parent resumable
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME).exists())

        # Attempting switch-provider with a forged token when preflight fails must refuse cleanly
        forged_tok = ps.encode_token(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'},
            'a' * 64,
        )
        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN, '--context', forged_tok,
            '--authorized-by', 'Nex', '--reason', 'try without adapter',
        ])
        with self.assertRaisesRegex(ValueError, 'preflight failed.*does not register an Archon workflow provider'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                adapter_inspector=_pi_only_with_standalone_agy_cli,
            )
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{JUMP_RUN}.json').exists())

    def test_preflight_rejects_missing_model_unsupported_effort_and_missing_capabilities_without_substitution(self):
        fx = self._setup_agentgateway_u5_round16()
        runs = {JUMP_RUN: fx['jump_run_doc']}

        # 1. Missing model on pi (never substitute custom-openai/gemini-4-neon-xhigh or original model)
        ctx_missing, _ = ps.inspect_switch(
            d, JUMP_RUN, 'pi', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertFalse(ctx_missing['eligible'])
        self.assertIsNone(ctx_missing['token'])
        self.assertIsNone(ctx_missing['route']['resolved']['model'])
        self.assertIn('model:gemini-4-neon-high', ctx_missing['preflight']['unsupported_capabilities'])

        # 2. Unsupported effort (requesting high on custom-openai/gemini-4-neon-xhigh which only supports xhigh -> refuse, never substitute xhigh!)
        ctx_effort, _ = ps.inspect_switch(
            d, JUMP_RUN, 'pi', 'custom-openai/gemini-4-neon-xhigh', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertFalse(ctx_effort['eligible'])
        self.assertIsNone(ctx_effort['token'])
        self.assertIsNone(ctx_effort['route']['resolved']['effort'])
        self.assertIn('effort:high', ctx_effort['preflight']['unsupported_capabilities'])

        # 3. Adapter unable to produce structured_output or lacking write_tools for remaining stages
        def _read_only_no_schema(provider, **_kwargs):
            base = _agy_ready_adapter(provider)
            base['capabilities'] = {
                'noninteractive': True,
                'structured_output': False,
                'read_only': True,
                'write_tools': False,
                'shell_exec': False,
            }
            return base

        ctx_caps, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_read_only_no_schema,
        )
        self.assertFalse(ctx_caps['eligible'])
        self.assertIn('structured_output', ctx_caps['preflight']['unsupported_capabilities'])
        self.assertIn('write_tools', ctx_caps['preflight']['unsupported_capabilities'])

        # 4. Live probe catching silent effort substitution (requested high, observed xhigh -> reject!)
        def _bad_probe(requested, adapter, **_kwargs):
            return {
                'probed': True,
                'ok': True,
                'provider': 'agy',
                'model': 'gemini-4-neon-high',
                'effort': 'xhigh',
                'structured_output': True,
            }

        ctx_probe, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            probe=True,
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
            probe_fn=_bad_probe,
        )
        self.assertFalse(ctx_probe['eligible'])
        self.assertEqual(ctx_probe['route']['observed']['effort'], 'xhigh')
        self.assertIn('live_probe', ctx_probe['preflight']['unsupported_capabilities'])

    def test_stale_token_rejected_on_head_worktree_or_route_change_and_concurrency_crash_recovery(self):
        fx = self._setup_agentgateway_u5_round16()
        runs = {JUMP_RUN: fx['jump_run_doc']}

        ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        token = ctx['token']

        # 1. Changing selected route after preview is refused immediately
        with self.assertRaisesRegex(ValueError, 'differs from preview token'):
            ps.arguments('switch-provider', [
                '--run', JUMP_RUN, '--context', token,
                '--effort', 'medium', '--reason', 'changed effort after preview',
            ])

        # 2. Changing worktree after preview invalidates token (dirty at code review)
        Path('stray.txt').write_text('uncommitted\n', encoding='utf-8')
        try:
            args = ps.arguments('switch-provider', [
                '--run', JUMP_RUN, '--context', token, '--reason', 'stale worktree',
            ])
            with self.assertRaisesRegex(ValueError, 'dirty'):
                ps.execute_switch(d, args, archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
        finally:
            Path('stray.txt').unlink()

        # 3. Changing HEAD / patch after preview invalidates token
        orig_head = d.head()
        Path('u5.txt').write_text('extra commit\n', encoding='utf-8')
        d.git('add', 'u5.txt')
        d.git('commit', '-qm', 'mutate head')
        try:
            args = ps.arguments('switch-provider', [
                '--run', JUMP_RUN, '--context', token, '--reason', 'stale head',
            ])
            with self.assertRaises(ValueError):
                ps.execute_switch(d, args, archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
        finally:
            d.git('reset', '--hard', '-q', orig_head)

        # 4. Simulated crash immediately after claiming (before archon workflow run launches)
        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN, '--context', token,
            '--authorized-by', 'Nex', '--executed-by', 'Pi assistant',
            '--reason', 'crash recovery test',
        ])
        launch_count = {'count': 0}

        def _crash_after_claim(sw_id, sw_dir):
            raise RuntimeError('simulated process crash right after claim')

        with self.assertRaisesRegex(RuntimeError, 'simulated process crash'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0) if cmd[:3] == ['archon', 'validate', 'workflows'] else subprocess.run(cmd, **kw),
                adapter_inspector=_agy_ready_adapter,
                after_claim_hook=_crash_after_claim,
            )
        # Claim exists, no child launched yet
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{JUMP_RUN}.json'
        self.assertTrue(claim_path.exists())
        claimed_sw_id = json.loads(claim_path.read_text())['switch_id']

        # Retry with the SAME token recovers the exact pending transition and launches ONCE!
        barrier = threading.Event()
        release = threading.Event()

        def _slow_launch(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                launch_count['count'] += 1
                barrier.set()
                release.wait(timeout=5)
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
                child_art.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN, artifacts=child_art, home=Path(sw_home), status='running', switch=sw_id,
                    ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            return subprocess.run(cmd, **kw)

        def _ok_logs(_run_id):
            return json.dumps({
                'node_id': 'continued_module_review.code_review',
                'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True,
            }) + '\n'

        # 5. Concurrent switch request while recovery launch is in flight -> at most ONE child runs!
        results = {}
        errors = []

        def _winner():
            try:
                results['winner'] = ps.execute_switch(
                    d, args, archon_fn=self._fake_archon(runs), run_fn=_slow_launch,
                    adapter_inspector=_agy_ready_adapter, logs_fn=_ok_logs,
                )
            except BaseException as exc:
                errors.append(('winner', exc))

        t1 = threading.Thread(target=_winner)
        t1.start()
        self.assertTrue(barrier.wait(timeout=5))

        # Second concurrent caller must fail because launch.lock is held!
        with self.assertRaisesRegex(ValueError, 'already launching'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs), run_fn=_slow_launch,
                adapter_inspector=_agy_ready_adapter, logs_fn=_ok_logs,
            )
        release.set()
        t1.join(timeout=5)
        self.assertEqual(errors, [])
        self.assertEqual(launch_count['count'], 1)
        self.assertEqual(results['winner']['switch_id'], claimed_sw_id)
        self.assertTrue(results['winner']['recovered_pending_claim'])

        # 6. Retry AFTER child launched locates the exact same child without launching a second one!
        located = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs), run_fn=_slow_launch,
            adapter_inspector=_agy_ready_adapter, logs_fn=_ok_logs,
        )
        self.assertEqual(launch_count['count'], 1)
        self.assertTrue(located['recovered_existing_child'])
        self.assertEqual(located['child_run_id'], SWITCH_CHILD_RUN)

    def test_primary_peer_coincidence_enforces_independence_or_fallback_never_fabricated_receipt(self):
        # Case A: optional independent peer -> coincidence flagged; fabricated completed receipt rejected;
        # genuinely independent peer accepted; authorized local_fallback accepted with explicit label.
        fx = self._setup_agentgateway_u5_round16(require_independent_peer=False, configured_peer_provider='antigravity')
        runs = {JUMP_RUN: fx['jump_run_doc']}
        ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertTrue(ctx['peer_eligibility']['coincides_with_primary'])
        self.assertFalse(ctx['peer_eligibility']['independent'])
        self.assertEqual(ctx['peer_eligibility']['status'], 'reassess_required')

        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN, '--context', ctx['token'],
            '--authorized-by', 'Nex', '--reason', 'peer coincidence test',
        ])
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        def _run_ok(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_artifacts.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN, artifacts=child_artifacts, home=Path(sw_home), status='running', switch=sw_id,
                    ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            return subprocess.run(cmd, **kw)

        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs), run_fn=_run_ok, adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: json.dumps({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True}) + '\n',
        )
        sw_id = res['switch_id']
        sw_runtime = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ,
            ARTIFACTS_DIR=str(child_artifacts),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(sw_runtime),
            INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_runtime):
            d.init()
            c_sha = d.begin('code')
            # Fabricated same-model/same-provider "completed" external receipt is REJECTED!
            fake_ext = {
                'status': 'completed',
                'usable_receipt': True,
                'provider': 'antigravity',
                'route': 'antigravity',
            }
            with self.assertRaisesRegex(ValueError, 'coincides with active execution route'):
                d.review_receipt('code', c_sha, self._report(external_review=fake_ext))
            d.file_for('recovery').unlink()

            # Genuinely independent peer (claude) IS accepted!
            indep_ext = {
                'status': 'completed',
                'usable_receipt': True,
                'provider': 'claude',
                'route': 'claude/claude-opus-4',
            }
            valid_indep = d.review_receipt('code', c_sha, self._report(external_review=indep_ext))
            self.assertEqual(valid_indep['external_review']['provider'], 'claude')

            # Authorized local_fallback is also accepted and records explicit fallback label
            fallback_ext = {
                'status': 'local_fallback',
                'usable_receipt': False,
                'provider': 'antigravity',
                'route': 'antigravity',
                'failure_class': 'other',
                'failure_reason': 'peer coincided with primary agy/gemini-4-neon-high',
            }
            valid_fb = d.review_receipt('code', c_sha, self._report(external_review=fallback_ext))
            self.assertEqual(d.review_action(c_sha, valid_fb), 'clean')
            self.assertIn(d.LOCAL_FALLBACK_NOTE, d.code_journal().read_text(encoding='utf-8'))

            # Case B: when strict independent peer is mandatory, local_fallback MUST block!
            sw_doc = d.load('switch')
            sw_doc['peer_eligibility']['require_independent_peer'] = True
            d.store('switch', sw_doc)
            with self.assertRaisesRegex(ValueError, 'independent cross-model coverage is mandatory'):
                d.validate_report(self._report(external_review=fallback_ext))

    def test_routing_misdirection_to_old_provider_cancels_child_and_raises_routing_error(self):
        fx = self._setup_agentgateway_u5_round16()
        runs = {JUMP_RUN: fx['jump_run_doc']}
        ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN, '--context', ctx['token'], '--reason', 'verify misrouting guard',
        ])
        cancelled = []
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        def _run_dispatch(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'cancel']:
                cancelled.append(cmd[3])
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_artifacts.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN, artifacts=child_artifacts, home=Path(sw_home), status='running', switch=sw_id,
                    ai_configuration={'assistant': 'pi', 'assistants': {'pi': {'model': 'openai/gpt-6.3-astra', 'effort': 'medium'}}},
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            return subprocess.run(cmd, **kw)

        # First provider event still goes to old OpenAI route!
        misrouted_logs = lambda _id: json.dumps({
            'node_id': 'continued_module_review.code_review',
            'provider': 'pi',
            'model': 'openai/gpt-6.3-astra',
            'effort': 'medium',
            'ok': True,
        }) + '\n'

        with self.assertRaisesRegex(ValueError, 'routing error.*openai/gpt-6.3-astra'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=_run_dispatch,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=misrouted_logs,
            )
        self.assertEqual(cancelled, [SWITCH_CHILD_RUN])

    def test_preserves_second_project_defaults_and_gates_and_refreshes_recovery_token(self):
        fx = self._setup_agentgateway_u5_round16()
        cfg_before = Path('.execute-plan/config.toml').read_text(encoding='utf-8')
        # Create an independent second project with its own config
        second_proj = self.root / 'second-project'
        (second_proj / '.execute-plan').mkdir(parents=True)
        second_cfg = second_proj / '.execute-plan' / 'config.toml'
        second_cfg.write_text('plan_dir = "docs/plans"\n', encoding='utf-8')

        runs = {JUMP_RUN: fx['jump_run_doc']}
        ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN, '--context', ctx['token'], '--reason', 'isolation and token refresh check',
        ])
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        def _run_ok(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_artifacts.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN, artifacts=child_artifacts, home=Path(sw_home), status='running', switch=sw_id,
                    ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            return subprocess.run(cmd, **kw)

        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs), run_fn=_run_ok, adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: json.dumps({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True}) + '\n',
        )
        # Repo config and second project untouched
        self.assertEqual(Path('.execute-plan/config.toml').read_text(encoding='utf-8'), cfg_before)
        self.assertEqual(second_cfg.read_text(encoding='utf-8'), 'plan_dir = "docs/plans"\n')

        # Old recovery token from parent cannot be used after switch; recovery_context binds active route
        env_parent = dict(
            os.environ,
            ARTIFACTS_DIR=str(fx['jump_artifacts']),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(fx['jump_runtime']),
        )
        with patch.dict(os.environ, env_parent):
            old_rec_token = d.recovery_context()

        sw_id = res['switch_id']
        sw_runtime = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ,
            ARTIFACTS_DIR=str(child_artifacts),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(sw_runtime),
            INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_runtime):
            d.init()
            c_sha = d.begin('code')
            # Switch cannot mark an incomplete review clean
            with self.assertRaises(ValueError):
                d.review_receipt('code', c_sha, self._report(coverage_complete=False, blockers=['still blocked']))
            new_rec_token = d.recovery_context()
            self.assertNotEqual(new_rec_token, old_rec_token)
            # Supplying with old token fails; supplying with refreshed token succeeds
            with self.assertRaises(ValueError):
                d.supply_review(old_rec_token, self._report())
            d.supply_review(new_rec_token, self._report())

    def test_stopped_fix_preserves_findings_and_edits_and_dirty_implement_requires_stage_recovery(self):
        # 1. Stopped fix stage preserves fix-receipt and non-protected edits
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 ok'},
            {'refs': ['U2'], 'reason': 'second', 'acceptance': 'U2 ok'},
        ]
        env_root = dict(
            os.environ,
            ARTIFACTS_DIR=str(self.parent_artifacts),
            INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan),
            INPUTS_HOME=str(self.parent_home),
        )
        self.plan.write_text('### U1. First\n### U2. Second\n', encoding='utf-8')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'two unit plan')
        self.approved_rev = d.head()
        self.branch = d.branch(self.plan, self.approved_rev)
        d.git('branch', '-m', self.branch)
        env_root['INPUTS_REV'] = self.approved_rev

        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            d.prepare({'modules': groups}, d.head())
            d.select()
            Path('u1.txt').write_text('v0\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'impl U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
            c_sha = d.begin('code')
            rep = d.review_receipt('code', c_sha, self._report(findings=['fix bug in u1.txt']))
            self.assertEqual(d.review_action(c_sha, rep), 'fix')
            # Partial fix edit left in worktree when quota ran out during fix_code
            Path('u1.txt').write_text('v0 partially fixed\n', encoding='utf-8')

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.review_code.fix_code',
            error='OpenAI quota exhausted during fix_code',
        )
        runs = {ROOT_RUN: run_doc}
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_module_review')
        self.assertEqual(ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')

        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'resume fix on gemini'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        def _run_ok(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_art.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN, artifacts=child_art, home=Path(sw_home), status='running', switch=sw_id,
                    ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            return subprocess.run(cmd, **kw)

        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs), run_fn=_run_ok, adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: json.dumps({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True}) + '\n',
        )
        sw_id = res['switch_id']
        sw_runtime = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_runtime), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_runtime):
            d.init()
            # Enters fix directly with accepted findings & preserved edits intact!
            self.assertEqual(d.code_route(), 'fix')
            self.assertEqual(d.fix_sha(), c_sha)
            self.assertEqual(d.fix_receipt()['findings'], ['fix bug in u1.txt'])
            self.assertEqual(Path('u1.txt').read_text(encoding='utf-8'), 'v0 partially fixed\n')
            # Complete the fix and run normal commit gate
            Path('u1.txt').write_text('v1 fully fixed\n', encoding='utf-8')
            self.assertEqual(d.finish('code', c_sha, d.fix_receipt(), 'verified fix'), 'again')
            # Next iteration reviews the new fix commit (not stuck in fix)
            self.assertEqual(d.code_route(), 'review')

    def test_dirty_implement_requires_stage_recovery_and_sizing_switch_skips_plan_review(self):
        # 1. Post-acceptance sizing stop switches directly to switch_sizing without restarting plan review
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            with self.assertRaises(ValueError):
                d.review_receipt('plan', p_sha, self._report(coverage_complete=False, blockers=['quota']))
            acc_ctx = d.acceptance_context()
            d.accept_plan(acc_ctx['token'], 'accept plan before sizing', 'Nex', 'Pi assistant')
            self.assertEqual(d.plan_route(), 'accepted_by_human')

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='size_modules', error='quota exhausted at size_modules',
        )
        runs = {ROOT_RUN: run_doc}
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_sizing')
        self.assertEqual(ctx['resume_plan']['first_unfinished_stage'], 'size_modules')
        self.assertTrue(ctx['resume_plan']['plan_accepted_by_human'])

        # 2. Dirty implement without stage-resume is refused until stage recovery runs
        with patch.dict(os.environ, env_root):
            d.prepare({'modules': [{'refs': ['U1', 'U5', 'U2'], 'reason': 'all', 'acceptance': 'ok'}]}, d.head())
            d.select()
            Path('wip.txt').write_text('uncommitted work\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'stage-status.*resume-stage'):
            ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )

    def test_run_watch_recommends_provider_switch_on_quota_without_auto_switching(self):
        fx = self._setup_agentgateway_u5_round16()
        runs = {JUMP_RUN: fx['jump_run_doc']}
        triaged = rw.inspect_run(JUMP_RUN, archon_fn=self._fake_archon(runs))
        self.assertEqual(triaged['notification_kind'], 'technical_failure')
        # Also test direct usage_limit attention wait
        paused_usage = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused',
        )
        triaged_att = rw.inspect_run(
            ROOT_RUN,
            wait_event={'result': 'attention', 'attention': {'kind': 'usage_limit', 'resumeAt': '2026-12-15T00:00:00Z'}},
            archon_fn=self._fake_archon({ROOT_RUN: paused_usage}),
        )
        self.assertEqual(triaged_att['notification_kind'], 'attention')
        self.assertTrue(any('switch-context' in opt for opt in triaged_att['recovery_options']))
        self.assertTrue(any('switch-provider' in opt for opt in triaged_att['recovery_options']))


if __name__ == '__main__':
    unittest.main()
