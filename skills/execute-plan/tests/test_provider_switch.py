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
        if dest.exists():
            shutil.rmtree(dest)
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

            # Round 17 clean closes U5 — stale partial-review reuse instructions must NOT persist!
            r17_sha = d.begin('code')
            r17_prompt = d.workflow_stage('code_review')
            self.assertNotIn('execute-plan-switch-evidence.json', r17_prompt)
            self.assertFalse(d.file_for('switch-evidence').exists())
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
            self.assertNotIn('execute-plan-switch-evidence.json', d.workflow_stage('code_review'))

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

        # 4. Simulated crash immediately after claiming (when archon workflow run is invoked)
        args = ps.arguments('switch-provider', [
            '--run', JUMP_RUN, '--context', token,
            '--authorized-by', 'Nex', '--executed-by', 'Pi assistant',
            '--reason', 'crash recovery test',
        ])
        launch_count = {'count': 0}

        def _crash_on_launch(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                raise RuntimeError('simulated process crash right after claim')
            return subprocess.run(cmd, **kw)

        with self.assertRaisesRegex(RuntimeError, 'simulated process crash'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=_crash_on_launch,
                adapter_inspector=_agy_ready_adapter,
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
        # Misrouted switch rolled back parent claim so operator is not wedged and can re-inspect!
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{JUMP_RUN}.json'
        self.assertFalse(claim_path.exists())
        retry_ctx, _ = ps.inspect_switch(
            d, JUMP_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(retry_ctx['eligible'])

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
        self.assertTrue(any('switch-context' in opt for opt in triaged['recovery_options']))
        self.assertTrue(any('switch-provider' in opt for opt in triaged['recovery_options']))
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


class ProviderSwitchHardeningTests(ProviderSwitchTestBase):
    def _make_fake_dispatch(self, runs, child_run_id, child_artifacts, *, provider='agy', model='gemini-4-neon-high',
                            effort='high', status='running', returncode=0, stdout_override=None, stderr_text=''):
        def _fake_run(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                rid = cmd[3]
                if rid in runs:
                    runs[rid] = {**runs[rid], 'status': 'cancelled', 'completed_at': '2026-12-14T11:00:00.000Z'}
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'cancel']:
                rid = cmd[3]
                if rid in runs:
                    runs[rid] = {**runs[rid], 'status': 'cancelled'}
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_artifacts.mkdir(parents=True, exist_ok=True)
                runs[child_run_id] = self._archon_run(
                    child_run_id,
                    artifacts=child_artifacts,
                    home=Path(sw_home),
                    status=status,
                    switch=sw_id,
                    ai_configuration={'assistant': provider, 'assistants': {provider: {'model': model, 'effort': effort}}},
                )
                out = stdout_override if stdout_override is not None else json.dumps({'runId': child_run_id})
                return subprocess.CompletedProcess(cmd, returncode, stdout=out, stderr=stderr_text)
            return subprocess.run(cmd, **kw)
        return _fake_run

    def _ok_logs(self, provider='agy', model='gemini-4-neon-high', effort='high'):
        return lambda _id: json.dumps({
            'node_id': 'stage.node', 'provider': provider, 'model': model, 'effort': effort, 'ok': True,
        }) + '\n'

    def test_real_inspect_archon_adapters_and_build_pinned_runtime_reject_unknown_provider_and_missing_auth(self):
        # 1. Archon v0.19.0 returns exit 0 with WARNING [provider] Unknown provider: 'agy'
        def _archon_v019_unknown_agy(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout="WARNING [provider] Node 'probe': Unknown provider: 'agy'. Available: pi\n",
                    stderr='',
                )
            if cmd[:3] == ['archon', 'ai', 'default']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Default: pi\nProviders: pi\n', stderr='')
            if cmd[:2] == ['archon', 'doctor']:
                return subprocess.CompletedProcess(cmd, 0, stdout='AI credentials: connected\n', stderr='')
            raise AssertionError(cmd)

        adapter = ps.inspect_archon_adapters(
            'agy', model='gemini-4-neon-high', effort='high',
            run_fn=_archon_v019_unknown_agy,
            which_fn=lambda name: '/opt/homebrew/bin/agy' if name == 'agy' else None,
        )
        self.assertTrue(adapter['cli_reachable'])
        self.assertFalse(adapter['workflow_adapter_available'])
        self.assertEqual(adapter['installed_providers'], ['pi'])

        pf = ps.preflight_route(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'},
            ['code_review'],
            run_fn=_archon_v019_unknown_agy,
            which_fn=lambda name: '/opt/homebrew/bin/agy' if name == 'agy' else None,
        )
        self.assertFalse(pf['passed'])
        self.assertFalse(pf['workflow_adapter_available'])

        # 2. Installed provider with missing AI credentials fails auth check!
        def _archon_no_auth(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Valid\n', stderr='')
            if cmd[:3] == ['archon', 'ai', 'default']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Default: pi\nProviders: pi\n', stderr='')
            if cmd[:2] == ['archon', 'doctor']:
                return subprocess.CompletedProcess(cmd, 0, stdout='AI credentials: none connected\n', stderr='')
            raise AssertionError(cmd)

        pf_no_auth = ps.preflight_route(
            {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium', 'scope': 'remaining'},
            ['code_review'],
            run_fn=_archon_no_auth,
            which_fn=lambda name: '/usr/local/bin/pi',
        )
        self.assertFalse(pf_no_auth['passed'])
        self.assertIn('authentication', pf_no_auth['unsupported_capabilities'])

        # 3. Empty Providers: line rejects provider even if validate prints no warning
        def _archon_empty_providers(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok\n', stderr='')
            if cmd[:3] == ['archon', 'ai', 'default']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Providers:\n', stderr='')
            if cmd[:2] == ['archon', 'doctor']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok\n', stderr='')
            raise AssertionError(cmd)

        adapter_empty = ps.inspect_archon_adapters('agy', run_fn=_archon_empty_providers, which_fn=lambda _n: None)
        self.assertFalse(adapter_empty['workflow_adapter_available'])

        # 4. build_pinned_runtime rejects provider warning when route is set
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, 'unavailable provider'):
                wc.build_pinned_runtime(
                    d.HOME, d.TEMPLATES, d.WORKFLOWS, Path(tmp) / 'rt',
                    {'plan_review': 10, 'code_review': 10, 'final_review': 10},
                    route={'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    run_fn=_archon_v019_unknown_agy,
                )

    def test_review_schema_allows_role_routes_and_rejects_control_chars(self):
        wf_text = (d.WORKFLOWS / wc.WORKFLOW_SUBPATH).read_text(encoding='utf-8')
        self.assertIn('external_review, role_routes]', wf_text)
        self.assertIn('role_routes:', wf_text)
        # Validate bundled workflow YAML schema via Archon (with a routed copy so empty ARCHON_HOME validates schema)
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = Path(tmp) / 'assets' / '.archon' / 'workflows'
            wf_dir.mkdir(parents=True)
            routed = wc.render_workflow_route(wf_text, {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'})
            (wf_dir / 'execute-plan.yaml').write_text(routed, encoding='utf-8')
            val_env = {**os.environ, 'ARCHON_HOME': tmp, 'DATABASE_URL': '', 'ARCHON_TELEMETRY_DISABLED': '1'}
            val = subprocess.run(
                ['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(Path(tmp) / 'assets')],
                capture_output=True, text=True, env=val_env,
            )
            self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
            self.assertNotIn('unknown key', (val.stdout + val.stderr).lower())
            self.assertNotIn('schema', (val.stdout + val.stderr).lower())
        # Verify the actual YAML output_format: &review block declares strict-mode nullable role_routes
        # and both plan_review and code_review reference it (&review / *review).
        block_start = wf_text.index('output_format: &review')
        block_end = wf_text.index('        - id: plan_receipt', block_start)
        review_schema_block = wf_text[block_start:block_end]
        self.assertIn('additionalProperties: false', review_schema_block)
        self.assertIn(
            'required: [coverage_complete, findings, blockers, missing_tasks, decisions, prerequisites, summary, skills, external_review, role_routes]',
            review_schema_block,
        )
        rr_start = review_schema_block.index('role_routes:')
        rr_block = review_schema_block[rr_start:]
        self.assertIn("type: [array, 'null']", rr_block)
        self.assertIn('additionalProperties: false', rr_block)
        self.assertIn('required: [role, provider, model, effort, reused]', rr_block)
        self.assertIn('output_format: *review', wf_text)
        # CWE-93: newlines/control characters in role_routes fields rejected by validate_role_routes
        for field in ('role', 'provider', 'model', 'effort'):
            bad = {'role': 'correctness', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'reused': False}
            bad[field] = 'ok\n## U1 @ deadbeef'
            with self.assertRaisesRegex(ValueError, 'control characters or newlines'):
                d.validate_role_routes([bad])
        # format_role_routes collapses whitespace defensively on all fields
        formatted = d.format_role_routes({'role_routes': [
            {'role': 'r1', 'provider': 'agy\nfoo', 'model': 'm1\tbar', 'effort': 'high\r\nbaz', 'reused': True},
        ]})
        self.assertNotIn('\n', formatted)
        self.assertNotIn('\r', formatted)
        self.assertIn('r1=agy foo/m1 bar@high baz [reused]', formatted)

    def test_peer_independence_blocks_omitted_not_run_null_split_route_and_google_gemini(self):
        primary = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        # google/gemini vendor->family mapping and split provider/route detection
        self.assertTrue(ps.routes_coincide(primary, {'provider': 'google', 'model': None}))
        self.assertTrue(ps.routes_coincide(primary, {'provider': 'pi', 'route': 'google/gemini-4-neon-high'}))
        self.assertTrue(ps.routes_coincide(primary, {'provider': 'pi', 'route': 'antigravity'}))
        self.assertFalse(ps.routes_coincide(primary, {'provider': 'claude', 'route': 'claude/claude-opus-4'}))

        # Validate execute_plan.validate_report enforces strict peer independence against bypass shapes
        env_art = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
                       INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env_art):
            d.store('switch', {
                'resolved_route': primary,
                'peer_eligibility': {'require_independent_peer': True},
            })
            # Omitted external_review rejected
            with self.assertRaisesRegex(ValueError, 'independent cross-model coverage is mandatory'):
                d.validate_report(self._report())
            # not_run external_review rejected
            with self.assertRaisesRegex(ValueError, 'independent cross-model coverage is mandatory'):
                d.validate_report(self._report(external_review={'status': 'not_run', 'usable_receipt': False}))
            # completed with null provider and route rejected
            with self.assertRaisesRegex(ValueError, 'must identify peer provider or route'):
                d.validate_report(self._report(external_review={
                    'status': 'completed', 'usable_receipt': True, 'provider': None, 'route': None,
                }))
            # completed with split provider='pi' + route='google/gemini-4-neon-high' rejected
            with self.assertRaisesRegex(ValueError, 'coincides with active execution route'):
                d.validate_report(self._report(external_review={
                    'status': 'completed', 'usable_receipt': True, 'provider': 'pi', 'route': 'google/gemini-4-neon-high',
                }))
            # Genuinely independent peer passes
            d.validate_report(self._report(external_review={
                'status': 'completed', 'usable_receipt': True, 'provider': 'claude', 'route': 'claude/claude-opus-4',
            }))

    def test_switch_sizing_end_to_end_chained_and_rejects_unreviewed_commit(self):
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
            reviewed_sha = d.head()

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='size_modules', error='quota exhausted at size_modules',
        )
        runs = {ROOT_RUN: run_doc}

        # An extra unreviewed commit modifying a protected file after acceptance MUST be rejected!
        Path('AGENTS.md').write_text('sneaky override\n', encoding='utf-8')
        d.git('add', 'AGENTS.md')
        d.git('commit', '-qm', 'unreviewed sneaky commit')
        try:
            with self.assertRaises(ValueError):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
        finally:
            d.git('reset', '--hard', '-q', reviewed_sha)

        # Clean switch_sizing executes end-to-end: inspect -> execute -> seed_switch (worktree_digest!) -> sizing_base
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch at sizing'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            self.assertEqual(d.run_mode(), 'switch_sizing')
            self.assertEqual(d.sizing_base(), reviewed_sha)

        # Chained switch_sizing reads reviewed_sha_for_sizing and rejects drifted HEAD
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=sw_rt,
            status='failed', first_node='size_modules', error='quota again', switch=sw_id,
        )
        ctx2, _ = ps.inspect_switch(
            d, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'medium', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx2['eligible'])
        self.assertEqual(ctx2['resume_plan']['resume_mode'], 'switch_sizing')

        args2 = ps.arguments('switch-provider', ['--run', SWITCH_CHILD_RUN, '--context', ctx2['token'], '--reason', 'chained sizing'])
        child2_art = self.archon_root / 'artifacts' / 'runs' / SECOND_CHILD_RUN
        res2 = ps.execute_switch(
            d, args2,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SECOND_CHILD_RUN, child2_art, effort='medium'),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(effort='medium'),
        )
        sw2_id = res2['switch_id']
        sw2_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw2_id / 'runtime'
        env_child2 = dict(
            os.environ, ARTIFACTS_DIR=str(child2_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw2_rt), INPUTS_SWITCH=sw2_id,
        )
        with patch.dict(os.environ, env_child2), patch.object(d, 'HOME', sw2_rt):
            d.init()
            self.assertEqual(d.run_mode(), 'switch_sizing')
            self.assertEqual(d.sizing_base(), reviewed_sha)
            d.prepare({'modules': [{'refs': ['U1', 'U5', 'U2'], 'reason': 'all', 'acceptance': 'ok'}]}, reviewed_sha)
            self.assertEqual(d.modules_route(), 'run')

    def test_switch_module_implement_preserves_stage_resume_end_to_end(self):
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 ok'},
            {'refs': ['U5', 'U2'], 'reason': 'rest', 'acceptance': 'rest ok'},
        ]
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            d.prepare({'modules': groups}, d.head())
            d.select()
            Path('wip.txt').write_text('partial impl\n', encoding='utf-8')
            sd.resume_stage_cli(d, ['--from', 'implement', '--note', 'continue U1 on gemini'])

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.implement', error='quota exhausted',
        )
        runs = {ROOT_RUN: run_doc}
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_module_implement')
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch during implement'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            self.assertEqual(d.run_mode(), 'switch_module_implement')
            self.assertEqual(d.modules_route(), 'run')
            self.assertEqual(d.select()['scope'], 'U1')
            self.assertEqual(d.implementation_route(), 'implement')
            self.assertIn('continue U1 on gemini', d.workflow_stage('implement'))
            self.assertEqual(Path('wip.txt').read_text(encoding='utf-8'), 'partial impl\n')

    def test_switch_final_code_review_fix_code_and_preserved_commit_guards(self):
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 ok'},
            {'refs': ['U5', 'U2'], 'reason': 'rest', 'acceptance': 'rest ok'},
        ]
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            d.prepare({'modules': groups}, d.head())
            for scope_file in ('u1.txt', 'u5.txt'):
                d.select()
                Path(scope_file).write_text(f'{scope_file} v0\n', encoding='utf-8')
                d.git('add', scope_file)
                d.git('commit', '-qm', f'impl {scope_file}')
                d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report())
                self.assertEqual(d.review_action(c_sha, rep), 'clean')
                d.advance(d.load('scope')['scope'])
            last_mod_head = d.head()

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='final_review.code_review', error='quota exhausted at final review',
        )
        runs = {ROOT_RUN: run_doc}

        # 1. Switch at final-plan BEFORE final_scope() ran (parent still holds U5,U2 scope.json -> tests #1 worktree_digest!)
        ctx_pre, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_pre['eligible'])
        self.assertEqual(ctx_pre['resume_plan']['resume_mode'], 'switch_final')

        # 2. Enter final_scope(), then verify an unverified extra commit beyond last module MUST be rejected!
        with patch.dict(os.environ, env_root):
            self.assertEqual(d.final_scope(), 'required')
        Path('extra.txt').write_text('unverified\n', encoding='utf-8')
        d.git('add', 'extra.txt')
        d.git('commit', '-qm', 'unverified extra')
        try:
            with self.assertRaisesRegex(ValueError, 'unverified commits'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
        finally:
            d.git('reset', '--hard', '-q', last_mod_head)

        # 3. Clean switch at final-plan code_review -> seed_switch -> modules_route -> final_scope
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_final')
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch at final review'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            self.assertEqual(d.run_mode(), 'switch_final')
            self.assertEqual(d.modules_route(), 'skip')
            self.assertEqual(d.final_scope(), 'required')
            f_sha = d.begin('code')
            f_rep = d.review_receipt('code', f_sha, self._report(findings=['final integration issue']))
            self.assertEqual(d.review_action(f_sha, f_rep), 'fix')
            Path('u5.txt').write_text('u5.txt final fix wip\n', encoding='utf-8')

        # 3. Switch again during final_review.fix_code -> child enters fix_code directly!
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=sw_rt,
            status='failed', first_node='final_review.fix_code', error='quota at final fix', switch=sw_id,
        )
        ctx2, _ = ps.inspect_switch(
            d, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'medium', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx2['eligible'])
        self.assertEqual(ctx2['resume_plan']['first_unfinished_stage'], 'final_review.fix_code')
        args2 = ps.arguments('switch-provider', ['--run', SWITCH_CHILD_RUN, '--context', ctx2['token'], '--reason', 'switch at final fix'])
        child2_art = self.archon_root / 'artifacts' / 'runs' / SECOND_CHILD_RUN
        res2 = ps.execute_switch(
            d, args2,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SECOND_CHILD_RUN, child2_art, effort='medium'),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(effort='medium'),
        )
        sw2_id = res2['switch_id']
        sw2_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw2_id / 'runtime'
        env_child2 = dict(
            os.environ, ARTIFACTS_DIR=str(child2_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw2_rt), INPUTS_SWITCH=sw2_id,
        )
        with patch.dict(os.environ, env_child2), patch.object(d, 'HOME', sw2_rt):
            d.init()
            self.assertEqual(d.final_scope(), 'required')
            self.assertEqual(d.code_route(), 'fix')
            self.assertEqual(d.finish('code', f_sha, d.fix_receipt(), 'fixed final issue'), 'again')
            # After committing fix, HEAD advanced -> .fix_code shortcut must NOT stay armed!
            self.assertEqual(d.code_route(), 'review')

    def test_plan_review_switch_budget_chaining_dirty_guard_and_accept_plan(self):
        # Parent has plan_review limit = 3; does 1 findings round (2 remaining)
        self._install_runtime(self.parent_home, {'plan_review': 3, 'code_review': 20, 'final_review': 20})
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p1 = d.begin('plan')
            self.plan.write_text('### U1. First (v1)\n### U5. Fifth\n### U2. Second\n', encoding='utf-8')
            r1 = d.review_receipt('plan', p1, self._report(findings=['clarify U1']))
            self.assertEqual(d.finish('plan', p1, r1), 'again')
            self.assertEqual(d.plan_route(), 'review')

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='review_plan.plan_review', error='quota exhausted in plan review',
        )
        runs = {ROOT_RUN: run_doc}

        # Unprotected uncommitted non-plan edit MUST be rejected during plan review (#9)
        Path('stray_non_plan.txt').write_text('oops\n', encoding='utf-8')
        try:
            with self.assertRaisesRegex(ValueError, 'outside plan file'):
                ps.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                )
        finally:
            Path('stray_non_plan.txt').unlink()

        # Clean switch during plan review: 1 used of 3 -> 2 remaining!
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'normal')
        self.assertEqual(ctx['resume_plan']['used_rounds'], 1)
        self.assertEqual(ctx['resume_plan']['remaining_rounds'], 2)

        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch in plan review'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt), patch.object(d, 'WORKFLOWS', sw_rt / 'assets'):
            d.init()
            self.assertEqual(d.run_mode(), 'normal')
            self.assertEqual(d.plan_max_iterations(), 2)
            # Round 1 on child (cumulative round 2 of 3) must NOT exhaust yet!
            p2 = d.begin('plan')
            self.plan.write_text('### U1. First (v2)\n### U5. Fifth\n### U2. Second\n', encoding='utf-8')
            r2 = d.review_receipt('plan', p2, self._report(findings=['clarify U5']))
            self.assertEqual(d.finish('plan', p2, r2), 'again')
            self.assertEqual(d.plan_loop_result(), 'again')
            self.assertEqual(d.plan_route(), 'review')

            # Chained switch from child during plan review: 2 used of 3 -> 1 remaining (not double-subtracted!)
            runs[SWITCH_CHILD_RUN] = self._archon_run(
                SWITCH_CHILD_RUN, artifacts=child_art, home=sw_rt,
                status='failed', first_node='review_plan.plan_review', error='quota again', switch=sw_id,
            )
            ctx_chain, _ = ps.inspect_switch(
                d, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'medium', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
            self.assertEqual(ctx_chain['resume_plan']['used_rounds'], 2)
            self.assertEqual(ctx_chain['resume_plan']['current_budget'], 3)
            self.assertEqual(ctx_chain['resume_plan']['remaining_rounds'], 1)

            # Round 2 on child (cumulative round 3 of 3) exhausts budget and allows accept-plan!
            p3 = d.begin('plan')
            self.plan.write_text('### U1. First (v3)\n### U5. Fifth\n### U2. Second\n', encoding='utf-8')
            r3 = d.review_receipt('plan', p3, self._report(findings=['minor nit']))
            self.assertEqual(d.finish('plan', p3, r3), 'again')
            with self.assertRaisesRegex(ValueError, 'plan review exhausted'):
                d.plan_loop_result()
            acc_ctx = d.acceptance_context()
            self.assertEqual(acc_ctx['review_rounds'], 3)
            d.accept_plan(acc_ctx['token'], 'accept switched plan draft', 'Nex', 'Pi assistant')
            self.assertEqual(d.plan_route(), 'accepted_by_human')

        # Verify acceptance_cli.resolve() accepts switched plan-review child runtime
        import acceptance_cli as acli
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=sw_rt,
            status='failed', first_node='review_plan.plan_review', error='plan review failed', switch=sw_id,
        )
        with patch.object(acli, 'archon', side_effect=self._fake_archon(runs)):
            driver_path, resolved_art, _, _ = acli.resolve(SWITCH_CHILD_RUN)
            self.assertEqual(driver_path, sw_rt / 'scripts' / 'execute_plan.py')
            self.assertEqual(resolved_art, child_art)

    def test_linked_continue_review_and_jump_after_switch_preserve_route_and_peer_policy(self):
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 ok'},
            {'refs': ['U2'], 'reason': 'second', 'acceptance': 'U2 ok'},
        ]
        self._install_runtime(self.parent_home, {'plan_review': 10, 'code_review': 2, 'final_review': 2})
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.plan.write_text('### U1. First\n### U2. Second\n', encoding='utf-8')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'two units')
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
            # Commit 1 findings round (1 remaining out of 2)
            c1 = d.begin('code')
            r1 = d.review_receipt('code', c1, self._report(findings=['fix 1']))
            d.review_action(c1, r1)
            Path('u1.txt').write_text('v1\n', encoding='utf-8')
            d.finish('code', c1, r1, 'fixed 1')
            # Add CE peer policy coinciding with agy
            d.store('partial-review', {
                'kind': 'code', 'scope': 'U1', 'base': d.load('scope')['base'], 'head': d.head(),
                'patch_sha256': ps.compute_authoritative_patch_digest(d, d.load('scope')['base'], d.head())[0],
                'review_policy': {'require_independent_peer': True, 'configured_peer': {'provider': 'antigravity'}},
                'roles': [],
            })

        root_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.review_code.code_review', error='quota exhausted',
        )
        runs = {ROOT_RUN: root_doc}
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch to agy'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            c2 = d.begin('code')
            r2 = d.review_receipt('code', c2, self._report(
                findings=['fix 2'],
                external_review={'status': 'completed', 'usable_receipt': True, 'provider': 'claude', 'route': 'claude/claude-opus-4'},
            ))
            d.review_action(c2, r2)
            Path('u1.txt').write_text('v2\n', encoding='utf-8')
            d.finish('code', c2, r2, 'fixed 2')

        # Switched child exhausts remaining 1 round -> continue-review MUST preserve agy/gemini-4-neon-high@high!
        child_exhausted = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=sw_rt,
            status='failed', first_node='continued_module_review',
            error='exceeded max iterations (1)', switch=sw_id,
        )
        child_exhausted['terminal_record']['nodes'] = [{
            'node_id': 'continued_module_review', 'state': 'failed',
            'failure_kind': 'max_iterations', 'error': 'exceeded max iterations (1)',
        }]
        child_exhausted['loop_rounds'] = [{
            'loop_group_path': [{'groupId': 'continued_module_review', 'iteration': 1}],
            'nodes': [{'node_id': 'continued_module_review.code_result', 'state': 'completed', 'output': 'again'}],
        }]
        runs[SWITCH_CHILD_RUN] = child_exhausted

        real_run = subprocess.run

        def _cont_run(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            return real_run(cmd, **kw)

        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon(runs)), \
                patch.object(lr.subprocess, 'run', side_effect=_cont_run):
            cont_ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', SWITCH_CHILD_RUN, '--add-rounds', '3')
            rc_cont.dispatch(
                d, 'continue-review', '--run', SWITCH_CHILD_RUN, '--add-rounds', '3',
                '--context', cont_ctx['token'], '--reason', 'add 3 rounds on gemini',
            )
        cont_claim = json.loads((self.gitdir / lr.CONT_DIR_NAME / 'by-parent' / f'{SWITCH_CHILD_RUN}.json').read_text())
        cont_id = cont_claim['continuation_id']
        cont_rt = self.gitdir / lr.CONT_DIR_NAME / cont_id / 'runtime'
        self.assertEqual(wc.read_pinned_route(cont_rt / 'assets'), {
            'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high',
        })
        # Seed continuation grandchild and verify peer_eligibility + Execution route are still enforced!
        cont_art = self.archon_root / 'artifacts' / 'runs' / SECOND_CHILD_RUN
        cont_art.mkdir(parents=True)
        env_cont = dict(
            os.environ, ARTIFACTS_DIR=str(cont_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(cont_rt), INPUTS_CONTINUATION=cont_id,
        )
        with patch.dict(os.environ, env_cont), patch.object(d, 'HOME', cont_rt):
            d.init()
            with self.assertRaisesRegex(ValueError, 'independent cross-model coverage is mandatory'):
                d.validate_report(self._report())
            self.assertIn('Execution route: agy/gemini-4-neon-high', d.versions('code', 'U1', self._report()))

        # Also verify jump from the continuation grandchild preserves the switched route!
        runs[SECOND_CHILD_RUN] = self._archon_run(
            SECOND_CHILD_RUN, artifacts=cont_art, home=cont_rt,
            status='paused', continuation=cont_id,
        )
        with patch.object(sj, 'archon', side_effect=self._fake_archon(runs)), \
                patch.object(lr.subprocess, 'run', side_effect=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='') if cmd[0] == 'archon' else real_run(cmd, **kw)):
            sj.dispatch(d, 'jump', '--run', SECOND_CHILD_RUN, '--to', 'U2:implement', '--authorized-by', 'Nex', '--reason', 'skip U1')
        jump_claim = json.loads((self.gitdir / lr.JUMP_DIR_NAME / 'by-parent' / f'{SECOND_CHILD_RUN}.json').read_text())
        jump_rt = self.gitdir / lr.JUMP_DIR_NAME / jump_claim['jump_id'] / 'runtime'
        self.assertEqual(wc.read_pinned_route(jump_rt / 'assets'), {
            'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high',
        })

    def test_routing_verification_static_metadata_second_event_effort_foreground_failure_and_paused_abandon_recovery(self):
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self._report()))
            d.prepare({'modules': [{'refs': ['U1', 'U5', 'U2'], 'reason': 'all', 'acceptance': 'ok'}]}, d.head())
            d.select()
            Path('a.txt').write_text('v0\n', encoding='utf-8')
            d.git('add', 'a.txt')
            d.git('commit', '-qm', 'impl')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})

        # 1. verify_switch_routing: static metadata alone is NOT verified=True
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        child_art.mkdir(parents=True, exist_ok=True)
        child_doc = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=self.parent_home, status='running',
            ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
        )
        runs = {SWITCH_CHILD_RUN: child_doc}
        proof_meta = ps.verify_switch_routing(
            SWITCH_CHILD_RUN,
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: '',
        )
        self.assertFalse(proof_meta['verified'])
        self.assertEqual(proof_meta['status'], 'metadata_only_pending_provider_event')

        # 2. Missing effort when explicit effort requested is NOT verified=True
        proof_no_effort = ps.verify_switch_routing(
            SWITCH_CHILD_RUN,
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: json.dumps({'provider': 'agy', 'model': 'gemini-4-neon-high', 'ok': True}) + '\n',
        )
        self.assertFalse(proof_no_effort['verified'])
        self.assertEqual(proof_no_effort['status'], 'effort_unverified')

        # 3. Misrouting on SECOND provider event cancels child and raises routing error
        cancelled = []
        two_events = (
            json.dumps({'node_id': 'n1', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True}) + '\n'
            + json.dumps({'node_id': 'n2', 'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium', 'ok': True}) + '\n'
        )
        with self.assertRaisesRegex(ValueError, 'routing error.*n2'):
            ps.verify_switch_routing(
                SWITCH_CHILD_RUN,
                {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
                archon_fn=self._fake_archon(runs),
                logs_fn=lambda _id: two_events,
                run_fn=lambda cmd, **kw: (cancelled.append(cmd[3]), subprocess.CompletedProcess(cmd, 0))[1],
            )
        self.assertEqual(cancelled, [SWITCH_CHILD_RUN])

        # 4. Foreground non-zero exit still verifies routing AND surfaces child_run_id + stderr!
        parent_paused = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused',
        )
        runs[ROOT_RUN] = parent_paused
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'paused abandon recovery'])

        # Simulate crash AFTER abandoning paused parent (parent transitions paused -> cancelled!)
        def _crash_after_abandon(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                runs[ROOT_RUN] = {**runs[ROOT_RUN], 'status': 'cancelled', 'completed_at': '2026-12-14T11:30:00.000Z'}
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                raise RuntimeError('crash right after abandon')
            return subprocess.run(cmd, **kw)

        with self.assertRaisesRegex(RuntimeError, 'crash right after abandon'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs), run_fn=_crash_after_abandon,
                adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs(),
            )
        self.assertEqual(runs[ROOT_RUN]['status'], 'cancelled')

        # Retry with the SAME token recovers pending claim across paused->cancelled and handles foreground exit 1 diagnostics!
        runs.pop(SWITCH_CHILD_RUN, None)
        with self.assertRaisesRegex(ValueError, f'{SWITCH_CHILD_RUN}.*exit.*1.*review blocker detail'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=self._make_fake_dispatch(
                    runs, SWITCH_CHILD_RUN, child_art, status='failed', returncode=1,
                    stderr_text='review blocker detail',
                ),
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(),
            )

    def test_switch_during_recovered_code_fix_strips_recovery_token_and_scopes_fix_shortcut(self):
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 ok'},
            {'refs': ['U5', 'U2'], 'reason': 'rest', 'acceptance': 'rest ok'},
        ]
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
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
            # Blocked review -> supply-review with findings -> review_action persists _recovery_token in fix-receipt
            with self.assertRaises(ValueError):
                d.review_receipt('code', c_sha, self._report(coverage_complete=False, blockers=['timeout']))
            rec_tok = d.recovery_context()
            supplied = self._report(findings=['recovered finding on u1.txt'])
            d.supply_review(rec_tok, supplied)
            rec_rep = d.review_receipt('code', c_sha, supplied)
            self.assertIn('_recovery_token', rec_rep)
            self.assertEqual(d.review_action(c_sha, rec_rep), 'fix')
            self.assertIn('_recovery_token', d.load('fix-receipt')['report'])

        run_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.review_code.fix_code', error='quota at fix_code',
        )
        runs = {ROOT_RUN: run_doc}
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch recovered fix'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            # Child must NOT crash on stale _recovery_token!
            self.assertEqual(d.code_route(), 'fix')
            self.assertNotIn('_recovery_token', d.fix_receipt())
            Path('u1.txt').write_text('v1 fixed\n', encoding='utf-8')
            self.assertEqual(d.finish('code', c_sha, d.fix_receipt(), 'fixed'), 'again')
            # In round 2 (new HEAD), even if fix-receipt exists without stage-resume, shortcut MUST NOT fire!
            c2 = d.begin('code')
            d.store('fix-receipt', {'scope': 'U1', 'base': d.load('scope')['base'], 'sha': c2, 'report': self._report(findings=['f2'])})
            self.assertEqual(d.code_route(), 'review')

    def test_run_watch_quota_options_under_recovery_and_stage_blocker_and_default_live_probe(self):
        # 1. Quota failure with active recovery AND with active stage_blocker still recommends switch-context/switch-provider
        opts_rec = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_receipt', 'quota exhausted', 'node_failed',
            recovery_active={'kind': 'code', 'reason': 'quota_exhausted', 'report': {'blockers': ['quota']}},
            stage_blocker_active=None,
            has_decisions=False,
        )
        self.assertTrue(any('switch-context' in o for o in opts_rec))
        self.assertTrue(any('switch-provider' in o for o in opts_rec))

        opts_blk = rw._failure_recovery_options(
            ROOT_RUN, 'modules.fix_code', 'insufficient_quota', 'node_failed',
            recovery_active=None,
            stage_blocker_active={'stage': 'modules.fix_code', 'reason': 'insufficient_quota'},
            has_decisions=False,
        )
        self.assertTrue(any('switch-context' in o for o in opts_blk))
        self.assertTrue(any('switch-provider' in o for o in opts_blk))

        # 2. _default_live_probe executes minimal synthetic Archon workflow and parses observed event
        def _probe_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'run']:
                self.assertIn('--folder', cmd)
                self.assertIn('--json', cmd)
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({'runId': SWITCH_CHILD_RUN, 'status': 'completed', 'output': {'probe_ok': True}}),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'logs']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True}) + '\n',
                    stderr='',
                )
            raise AssertionError(cmd)

        probe_res = ps._default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            run_fn=_probe_run,
        )
        self.assertTrue(probe_res['probed'])
        self.assertTrue(probe_res['ok'])
        self.assertEqual(probe_res['provider'], 'agy')
        self.assertEqual(probe_res['model'], 'gemini-4-neon-high')
        self.assertEqual(probe_res['effort'], 'high')
        self.assertTrue(probe_res['structured_output'])


if __name__ == '__main__':
    unittest.main()
