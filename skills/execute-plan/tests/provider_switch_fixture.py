"""Shared test fixtures and fake Archon helpers for provider-switch test suites."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import finish_code, isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import provider_inspect as pi
import provider_routing as prout
import provider_switch as ps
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
    def assert_valid_workflow_schema(self, text):
        # Empty Archon homes have no agy plugin. Validate a copy with a built-in
        # provider, leaving the pinned route and the rest of the YAML untouched.
        with tempfile.TemporaryDirectory() as tmp:
            assets = Path(tmp) / 'assets'
            workflow = assets / wc.WORKFLOW_SUBPATH
            workflow.parent.mkdir(parents=True)
            self.assertEqual(text.count('\nprovider: agy\n'), 1)
            workflow.write_text(text.replace('\nprovider: agy\n', '\nprovider: opencode\n'), encoding='utf-8')
            result = subprocess.run(
                ['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(assets)],
                capture_output=True, text=True,
                env={**os.environ, 'ARCHON_HOME': tmp, 'DATABASE_URL': '', 'ARCHON_TELEMETRY_DISABLED': '1'},
            )
            output = result.stdout + result.stderr
            self.assertEqual(result.returncode, 0, output)
            self.assertNotIn('unknown key', output.lower())
            self.assertNotIn('schema', output.lower())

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

    def _make_fake_dispatch(self, runs, child_run_id, child_artifacts, *, provider='agy', model='gemini-4-neon-high',
                            effort='high', status='running', returncode=0, stdout_override=None, stderr_text='',
                            ai_configuration=None):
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
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                rid = cmd[3]
                if rid in runs and runs[rid].get('status') in ('running', 'pending', 'queued'):
                    runs[rid] = {**runs[rid], 'status': 'completed', 'completed_at': '2026-12-14T11:05:00.000Z'}
                final_status = runs[rid]['status'] if rid in runs else 'completed'
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'ok': True, 'action': 'wait', 'runId': rid, 'result': 'attention',
                        'attention': {'kind': 'terminal', 'runId': rid, 'status': final_status},
                    }),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_artifacts.mkdir(parents=True, exist_ok=True)
                # Preserve parent's unmutated global ai_configuration by default (matching Archon v0.19.0).
                runs[child_run_id] = self._archon_run(
                    child_run_id,
                    artifacts=child_artifacts,
                    home=Path(sw_home),
                    status=status,
                    switch=sw_id,
                    ai_configuration=ai_configuration,
                )
                if stdout_override is not None:
                    out = stdout_override
                elif '--json' in cmd:
                    out = json.dumps({'runId': child_run_id})
                else:
                    out = f'Running workflow: execute-plan\nrunId: {child_run_id}\n'
                return subprocess.CompletedProcess(cmd, returncode, stdout=out, stderr=stderr_text)
            return subprocess.run(cmd, **kw)
        return _fake_run

    def _ok_logs(self, provider='agy', model='gemini-4-neon-high', effort='high'):
        return lambda _id: json.dumps({
            'node_id': 'stage.node', 'provider': provider, 'model': model, 'effort': effort, 'ok': True,
        }) + '\n'

    def _init_parent_module(self, groups=None):
        groups = groups or [
            {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'U1 works'},
            {'refs': ['U5', 'U2'], 'reason': 'remaining units', 'acceptance': 'U5 and U2 work'},
        ]
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            rep = d.review_receipt('plan', p_sha, self._report())
            self.assertEqual(d.finish('plan', p_sha, rep), 'clean')
            d.prepare({'modules': groups}, d.head())
        return env_root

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
            p_sha = d.begin('plan')
            bad_plan = self._report(findings=['minor risk'], coverage_complete=False, blockers=['timeout'])
            with self.assertRaises(ValueError):
                d.review_receipt('plan', p_sha, bad_plan)
            acc_ctx = d.acceptance_context()
            d.accept_plan(acc_ctx['token'], 'Human accepted plan draft and risks', 'Nex', 'Pi assistant')
            self.assertEqual(d.plan_route(), 'accepted_by_human')
            reviewed_sha = d.head()
            d.prepare({'modules': groups}, reviewed_sha)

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
            for i in range(1, 16):
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report(findings=[f'U5 finding round {i}']))
                self.assertEqual(d.review_action(c_sha, rep), 'fix')
                Path('u5.txt').write_text(f'u5 v{i}\n', encoding='utf-8')
                self.assertEqual(finish_code(d, c_sha, rep, f'fixed round {i}'), 'again')

            r16_head = d.begin('code')
            patch_sha = pi.compute_authoritative_patch_digest(d, u5_base, r16_head)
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

    def _setup_u1_partial_code_review(self, roles, *, roster=None, ai_configuration=None, review_policy=None):
        """Implement U1, start code review, store partial-review, and return (runs, base, head, patch_sha)."""
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
            Path('u1.txt').write_text('u1\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            head = d.begin('code')
            base = d.load('scope')['base']
            patch_sha = pi.compute_authoritative_patch_digest(d, base, head)
            partial_doc = {
                'schema_version': 1, 'kind': 'code', 'scope': 'U1',
                'base': base, 'head': head, 'patch_sha256': patch_sha,
                'roster': roster or [r['role'] for r in roles],
                'roles': roles,
            }
            if review_policy is not None:
                partial_doc['review_policy'] = review_policy
            d.store('partial-review', partial_doc)
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.review_code.code_receipt',
                error='insufficient_quota', ai_configuration=ai_configuration,
            ),
        }
        return runs, base, head, patch_sha

    def _run_chained_non_review_switch(self, *, mode):
        """Run Switch 1 with partial evidence, advance into fix_code or size_modules, and assert Switch 2 stays clean."""
        policy = {'require_independent_peer': True, 'configured_peer': {'provider': 'claude'}}
        roles = [{'role': 'correctness', 'status': 'completed'}, {'role': 'testing', 'status': 'running'}]
        if mode == 'fix_code':
            runs, _base, head, _patch = self._setup_u1_partial_code_review(roles, review_policy=policy)
            _, res1, c1_art, sw1_rt = self._exec_and_seed_switch(
                runs, ROOT_RUN, SWITCH_CHILD_RUN, 'pi', 'openai/gpt-6.3-astra', 'medium',
                reason='hop1-fix', failed_node='modules.review_code.fix_code',
            )
            ev1 = c1_art / 'execute-plan-switch-evidence.json'
            self.assertTrue(ev1.is_file())
            stale_ev = ev1.read_text(encoding='utf-8')
            env1 = dict(
                os.environ, ARTIFACTS_DIR=str(c1_art), INPUTS_REV=self.approved_rev,
                INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw1_rt), INPUTS_SWITCH=res1['switch_id'],
            )
            with patch.dict(os.environ, env1), patch.object(d, 'HOME', sw1_rt):
                rep = self._report(
                    findings=['fix bug'],
                    external_review={'status': 'completed', 'usable_receipt': True, 'provider': 'claude', 'route': 'claude/claude-opus-4'},
                )
                self.assertEqual(d.review_action(head, rep), 'fix')
            self.assertFalse(ev1.exists())
            expected_stage = 'modules.review_code.fix_code'
        else:
            env_root = dict(
                os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
            )
            with patch.dict(os.environ, env_root):
                d.init()
                d.store('partial-review', {
                    'schema_version': 1, 'kind': 'plan', 'scope': 'plan',
                    'base': self.approved_rev, 'head': self.approved_rev,
                    'review_policy': policy, 'roster': ['correctness', 'testing'], 'roles': roles,
                })
            runs = {
                ROOT_RUN: self._archon_run(
                    ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                    status='failed', first_node='review_plan.plan_receipt', error='insufficient_quota',
                ),
            }
            _, res1, c1_art, sw1_rt = self._exec_and_seed_switch(
                runs, ROOT_RUN, SWITCH_CHILD_RUN, 'pi', 'openai/gpt-6.3-astra', 'medium',
                reason='hop1-plan', failed_node='size_modules',
            )
            ev1 = c1_art / 'execute-plan-switch-evidence.json'
            self.assertTrue(ev1.is_file())
            stale_ev = ev1.read_text(encoding='utf-8')
            env1 = dict(
                os.environ, ARTIFACTS_DIR=str(c1_art), INPUTS_REV=self.approved_rev,
                INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw1_rt), INPUTS_SWITCH=res1['switch_id'],
            )
            with patch.dict(os.environ, env1), patch.object(d, 'HOME', sw1_rt):
                d.begin('plan')
                with self.assertRaises(ValueError):
                    d.review_receipt('plan', self.approved_rev, self._report(coverage_complete=False, blockers=['blocked']))
                acc_ctx = d.acceptance_context()
                d.accept_plan(acc_ctx['token'], 'accept plan risk', 'direct-human', 'direct-human')
                self.assertEqual(d.apply_plan_acceptance(self.approved_rev), d.ACCEPTED)
            self.assertFalse(ev1.exists())
            expected_stage = 'size_modules'

        # Re-plant stale switch-evidence to also verify provider_inspect gates non-review stages independently.
        ev1.write_text(stale_ev, encoding='utf-8')
        ctx2, state2 = ps.inspect_switch(
            d, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertEqual(ctx2['resume_plan']['first_unfinished_stage'], expected_stage)
        self.assertFalse(ctx2['evidence_reuse']['has_partial_evidence'])
        self.assertIsNone(state2['partial_review'])
        self.assertTrue(ctx2['peer_eligibility']['require_independent_peer'])
        self.assertEqual(ctx2['peer_eligibility']['configured_peer']['provider'], 'claude')
        _, _, c2_art, _ = self._exec_and_seed_switch(
            runs, SWITCH_CHILD_RUN, SECOND_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
            reason=f'hop2-{mode}', failed_node=expected_stage,
        )
        self.assertFalse((c2_art / 'execute-plan-switch-evidence.json').exists())

    def _exec_and_seed_switch(
        self, runs, parent_id, child_id, provider, model, effort,
        *, reason='chained switch', failed_node='modules.review_code.code_receipt',
    ):
        """Inspect, execute, seed, and mark failed a switched child run in the fake Archon fixture."""
        ctx, _ = ps.inspect_switch(
            d, parent_id, provider, model, effort, 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', [
            '--run', parent_id, '--context', ctx['token'], '--reason', reason,
        ])
        child_art = self.archon_root / 'artifacts' / 'runs' / child_id
        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(
                runs, child_id, child_art, provider=provider, model=model, effort=effort,
            ),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(provider=provider, model=model, effort=effort),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_c = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_c), patch.object(d, 'HOME', sw_rt):
            d.init()
        runs[child_id] = self._archon_run(
            child_id, artifacts=child_art, home=sw_rt,
            status='failed', first_node=failed_node, error='insufficient_quota', switch=sw_id,
        )
        return ctx, res, child_art, sw_rt

    def _assert_pre_partition_non_ancestor_head_rejected(self):
        """Verify both inspect_switch and seed_switch reject rewound and divergent pre-partition HEADs."""
        earlier_rev = self.approved_rev
        os.chdir(self.repo)
        self.plan.write_text(self.plan.read_text(encoding='utf-8') + 'approved v2\n', encoding='utf-8')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'approve v2')
        approved_v2 = d.head()

        d.git('checkout', '-q', '--detach', earlier_rev)
        self.plan.write_text(self.plan.read_text(encoding='utf-8') + 'divergent plan\n', encoding='utf-8')
        plan_log = self.plan.with_name(self.plan.stem + '-review.md')
        plan_log.write_text('# divergent journal\n', encoding='utf-8')
        d.git('add', str(self.plan), str(plan_log))
        d.git('commit', '-qm', 'divergent plan and journal only')
        divergent_rev = d.head()
        d.git('checkout', '-q', 'main')

        branch2 = d.branch(self.plan, approved_v2)
        ws2 = self.root / 'repo-execute-plan-runs' / branch2.split('/')[1]
        d.git('worktree', 'add', '-qb', branch2, str(ws2), approved_v2)
        os.chdir(ws2)

        self.approved_rev = approved_v2
        self.branch = branch2
        self.ws = ws2
        self.gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
        self.parent_home = self.gitdir / 'execute-plan-runtime'
        self._install_runtime(self.parent_home, {'plan_review': 10, 'code_review': 20, 'final_review': 20})

        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
            INPUTS_REV=approved_v2, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='review_plan.plan_receipt', error='insufficient_quota',
            ),
        }

        for label, bad_head in (('rewound', earlier_rev), ('divergent', divergent_rev)):
            d.git('reset', '-q', '--hard', bad_head)
            with self.subTest(stage='inspect_switch', case=label):
                with self.assertRaisesRegex(ValueError, 'not a descendant of approved revision'):
                    ps.inspect_switch(
                        d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                        archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                    )

        d.git('reset', '-q', '--hard', approved_v2)
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'ancestry'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        child_art.mkdir(parents=True, exist_ok=True)
        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(
                runs, SWITCH_CHILD_RUN, child_art, provider='agy', model='gemini-4-neon-high', effort='high',
            ),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(provider='agy', model='gemini-4-neon-high', effort='high'),
        )
        sw_id = res['switch_id']
        sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / sw_id
        sw_rt = sw_dir / 'runtime'
        rec_path = sw_dir / 'record.json'
        rec = json.loads(rec_path.read_text(encoding='utf-8'))

        for label, bad_head in (('rewound', earlier_rev), ('divergent', divergent_rev)):
            d.git('reset', '-q', '--hard', bad_head)
            rec['head'] = bad_head
            rec_path.write_text(json.dumps(rec, indent=2), encoding='utf-8')
            env_child = dict(
                os.environ, ARTIFACTS_DIR=str(child_art),
                INPUTS_REV=approved_v2, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
            )
            with self.subTest(stage='seed_switch', case=label):
                with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
                    with self.assertRaisesRegex(ValueError, 'not a descendant of approved revision'):
                        ps.seed_switch(d, self.plan, approved_v2, sw_id)
                self.assertFalse((sw_dir / 'claimed-run.json').exists())
                self.assertFalse((child_art / 'execute-plan-switch.json').exists())

    def _assert_stale_partial_review_cleanup_and_non_shadowing(self):
        """Verify execute_plan unlinks partial-review across transitions and inspect_switch prevents shadowing/policy leaks."""
        self.plan.write_text('### U1. First\n### U2. Second\n', encoding='utf-8')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'two unit plan for partial-review cleanup')
        self.approved_rev = d.head()
        self.branch = d.branch(self.plan, self.approved_rev)
        d.git('checkout', '-qb', self.branch)
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
            INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        old_r = {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'}
        groups = [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 ok'},
            {'refs': ['U2'], 'reason': 'second', 'acceptance': 'U2 ok'},
        ]
        stale_policy = {'require_independent_peer': True, 'configured_peer': {'provider': 'antigravity'}}
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            p_rep = d.review_receipt('plan', p_sha, self._report())
            d.store('partial-review', {'kind': 'plan', 'scope': 'plan', 'base': self.approved_rev, 'head': p_sha, 'review_policy': stale_policy, 'roles': []})
            d.finish('plan', p_sha, p_rep)
            self.assertFalse(d.file_for('partial-review').exists())
            d.prepare({'modules': groups}, d.head())
            d.select()
            Path('u1.txt').write_text('u1\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'impl U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            u1_base = d.load('scope')['base']
            c1 = d.begin('code')
            u1_stale_patch = pi.compute_authoritative_patch_digest(d, u1_base, c1)
            r1 = d.review_receipt('code', c1, self._report(findings=['fix u1']))
            d.store('partial-review', {'kind': 'code', 'scope': 'U1', 'base': u1_base, 'head': c1, 'patch_sha256': u1_stale_patch, 'roles': []})
            self.assertEqual(d.review_action(c1, r1), 'fix')
            self.assertFalse(d.file_for('partial-review').exists())
            Path('u1.txt').write_text('u1 fixed\n', encoding='utf-8')
            d.store('partial-review', {'kind': 'code', 'scope': 'U1', 'base': u1_base, 'head': c1, 'patch_sha256': u1_stale_patch, 'roles': []})
            self.assertEqual(finish_code(d, c1, r1, 'fixed u1'), 'again')
            self.assertFalse(d.file_for('partial-review').exists())
            c2 = d.begin('code')
            r2 = d.review_receipt('code', c2, self._report())
            self.assertEqual(d.review_action(c2, r2), 'clean')
            d.store('partial-review', {'kind': 'code', 'scope': 'U1', 'base': u1_base, 'head': c2, 'roles': []})
            self.assertEqual(d.advance('U1'), 'again')
            self.assertFalse(d.file_for('partial-review').exists())
            d.store('partial-review', {'kind': 'code', 'scope': 'U1', 'base': u1_base, 'head': c2, 'roles': []})
            d.select()
            self.assertFalse(d.file_for('partial-review').exists())
            Path('u2.txt').write_text('u2\n', encoding='utf-8')
            d.git('add', 'u2.txt')
            d.git('commit', '-qm', 'impl U2')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c3 = d.begin('code')
            r3 = d.review_receipt('code', c3, self._report())
            self.assertEqual(d.review_action(c3, r3), 'clean')
            self.assertEqual(d.advance('U2'), 'done')
            d.store('partial-review', {'kind': 'code', 'scope': 'U2', 'base': u1_base, 'head': c3, 'roles': []})
            self.assertEqual(d.final_scope(), 'required')
            self.assertFalse(d.file_for('partial-review').exists())
            f_head = d.begin('code')
            f_base = d.load('scope')['base']
            f_patch = pi.compute_authoritative_patch_digest(d, f_base, f_head)
            stale_same_stage = {
                'schema_version': 1, 'kind': 'code', 'scope': 'U1', 'base': u1_base, 'head': c1,
                'patch_sha256': u1_stale_patch, 'review_policy': stale_policy,
                'roster': ['stale-role'], 'roles': [{'role': 'stale-role', 'status': 'completed', 'route': old_r}],
            }
            fresh_partial = {
                'schema_version': 1, 'kind': 'code', 'scope': 'final-plan', 'base': f_base, 'head': f_head,
                'patch_sha256': f_patch, 'roster': ['correctness', 'testing'],
                'roles': [{'role': 'correctness', 'status': 'completed', 'route': old_r}],
            }
            d.store('partial-review', stale_same_stage)
            d.store('recovery', {'kind': 'code', 'sha': f_head, 'scope': d.load('scope'), 'reason': 'quota', 'partial_review': fresh_partial})
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='final_review.code_receipt', error='insufficient_quota',
            ),
        }
        ctx1, st1 = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertEqual([r['role'] for r in ctx1['evidence_reuse']['reusable_roles']], ['correctness'])
        self.assertEqual(ctx1['peer_eligibility']['status'], 'not_configured')
        self.assertEqual(st1['partial_review']['scope'], 'final-plan')

        # Cross-stage kind=='plan' partial-review after partition is ignored (no shadowing, no policy leak)
        with patch.dict(os.environ, env_root):
            d.file_for('recovery').unlink(missing_ok=True)
            d.store('partial-review', {
                'schema_version': 1, 'kind': 'plan', 'scope': 'plan', 'base': self.approved_rev, 'head': self.approved_rev,
                'review_policy': stale_policy, 'roster': ['plan-role'], 'roles': [{'role': 'plan-role', 'status': 'completed'}],
            })
        ctx2, st2 = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertFalse(ctx2['evidence_reuse']['has_partial_evidence'])
        self.assertEqual(ctx2['peer_eligibility']['status'], 'not_configured')
        self.assertIsNone(st2['partial_review'])

        # Stale same-stage partial-review alone reports input_or_patch_mismatch without leaking policy or seeding state
        with patch.dict(os.environ, env_root):
            d.store('partial-review', stale_same_stage)
        ctx3, st3 = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx3['evidence_reuse']['has_partial_evidence'])
        self.assertEqual(ctx3['evidence_reuse']['reuse_count'], 0)
        self.assertEqual({r['role']: r['reason'] for r in ctx3['evidence_reuse']['rerun_roles']}, {'stale-role': 'input_or_patch_mismatch'})
        self.assertEqual(ctx3['peer_eligibility']['status'], 'not_configured')
        self.assertIsNone(st3['partial_review'])

    def _assert_post_rollback_retry_does_not_collide_with_stale_run(self):
        """Post-rollback retries mint distinct switch_ids and locate_child_run ignores before_runs."""
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.implement', error='insufficient_quota',
            ),
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'same retry reason', '--detach',
        ])
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        child1_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        with self.assertRaisesRegex(ValueError, 'routing error'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs),
                run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child1_art, status='running'),
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(provider='pi', model='openai/gpt-6.3-astra', effort='medium'),
            )
        self.assertFalse(claim_path.exists())
        self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'cancelled')
        first_sw_id = runs[SWITCH_CHILD_RUN]['metadata']['inputs']['switch']
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / first_sw_id).exists())

        # Direct unit assertion: locate_child_run(..., before_runs={old_id}) skips old_id even if inputs.switch matches.
        self.assertEqual(
            prout.locate_child_run(
                self.gitdir / ps.SWITCH_DIR_NAME / first_sw_id, first_sw_id, self.project['id'],
                archon_fn=self._fake_archon(runs), parent_run_id=ROOT_RUN,
            ),
            SWITCH_CHILD_RUN,
        )
        for rdir in (self.archon_root / 'artifacts' / 'runs', None):
            self.assertIsNone(
                prout.locate_child_run(
                    self.gitdir / ps.SWITCH_DIR_NAME / first_sw_id, first_sw_id, self.project['id'],
                    archon_fn=self._fake_archon(runs), runs_dir=rdir,
                    before_runs={SWITCH_CHILD_RUN}, parent_run_id=ROOT_RUN,
                )
            )

        # (a) Retrying with the SAME token and reason under transient launch failures mints distinct switch_ids & rolls back cleanly.
        seen_ids = []

        def _transient_fail(mode):
            def _run(cmd, **kw):
                if cmd[:3] == ['archon', 'validate', 'workflows']:
                    return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
                if cmd[:3] == ['archon', 'workflow', 'run']:
                    seen_ids.append(next(v.split('=', 1)[1] for v in cmd if v.startswith('switch=')))
                    if mode == 'timeout':
                        raise subprocess.TimeoutExpired(cmd, 60)
                    return subprocess.CompletedProcess(cmd, 1, stdout=json.dumps({'ok': False}), stderr='')
                return subprocess.run(cmd, **kw)
            return _run

        with self.assertRaisesRegex(ValueError, 'launch failed'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs),
                run_fn=_transient_fail('ok_false'), adapter_inspector=_agy_ready_adapter,
            )
        self.assertNotEqual(seen_ids[-1], first_sw_id)
        self.assertFalse(claim_path.exists())
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / seen_ids[-1]).exists())

        with self.assertRaises(subprocess.TimeoutExpired):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs),
                run_fn=_transient_fail('timeout'), adapter_inspector=_agy_ready_adapter,
            )
        self.assertNotIn(seen_ids[-1], {first_sw_id, seen_ids[0]})
        self.assertFalse(claim_path.exists())
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / seen_ids[-1]).exists())

        # (b) Crash-after-claim recovery on a retried switch never matches the stale rolled-back Archon run.
        def _crash_after_claim(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                seen_ids.append(next(v.split('=', 1)[1] for v in cmd if v.startswith('switch=')))
                raise RuntimeError('simulated crash after claim')
            return subprocess.run(cmd, **kw)

        with self.assertRaisesRegex(RuntimeError, 'simulated crash after claim'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs),
                run_fn=_crash_after_claim, adapter_inspector=_agy_ready_adapter,
            )
        self.assertTrue(claim_path.exists())
        crashed_sw_id = json.loads(claim_path.read_text(encoding='utf-8'))['switch_id']
        self.assertEqual(crashed_sw_id, seen_ids[-1])
        self.assertNotEqual(crashed_sw_id, first_sw_id)
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / crashed_sw_id / 'launch.json').exists())

        child2_art = self.archon_root / 'artifacts' / 'runs' / SECOND_CHILD_RUN
        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SECOND_CHILD_RUN, child2_art, status='running'),
            adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs(),
        )
        self.assertEqual(res['switch_id'], crashed_sw_id)
        self.assertEqual(res['child_run_id'], SECOND_CHILD_RUN)
        self.assertEqual(res['status'], 'verified')
        self.assertFalse(res.get('recovered_existing_child', False))
        self.assertEqual(runs[SECOND_CHILD_RUN]['metadata']['inputs']['switch'], crashed_sw_id)
