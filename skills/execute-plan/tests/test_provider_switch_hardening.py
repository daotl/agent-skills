"""Hardening, chaining, peer-policy, and workflow-transition tests for provider switching."""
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

from fixture_env import finish_code
from provider_switch_fixture import (
    JUMP_RUN,
    ROOT_RUN,
    SECOND_CHILD_RUN,
    SWITCH_CHILD_RUN,
    ProviderSwitchTestBase,
    _agy_ready_adapter,
    _pi_only_with_standalone_agy_cli,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import implement_context as ic
import linked_run as lr
import provider_inspect as pi
import provider_preflight as pp
import provider_route as pr
import provider_routing as prout
import provider_switch as ps
import review_continuation as rc_cont
import run_watch as rw
import stage_diagnostics as sd
import stage_jump as sj
import workflow_config as wc


class ProviderSwitchHardeningTests(ProviderSwitchTestBase):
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

        adapter = pp.inspect_archon_adapters(
            'agy', model='gemini-4-neon-high', effort='high',
            run_fn=_archon_v019_unknown_agy,
            which_fn=lambda name: '/opt/homebrew/bin/agy' if name == 'agy' else None,
        )
        self.assertTrue(adapter['cli_reachable'])
        self.assertFalse(adapter['workflow_adapter_available'])
        self.assertEqual(adapter['installed_providers'], ['pi'])

        pf = pp.preflight_route(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'},
            ['code_review'],
            run_fn=_archon_v019_unknown_agy,
            which_fn=lambda name: '/opt/homebrew/bin/agy' if name == 'agy' else None,
        )
        self.assertFalse(pf['passed'])
        self.assertFalse(pf['workflow_adapter_available'])

        # 2. Installed provider with skipped Archon vault AI credentials warns without failing or suppressing --probe
        def _archon_no_vault_auth(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Valid\n', stderr='')
            if cmd[:3] == ['archon', 'ai', 'default']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Default: pi\nProviders: pi\n', stderr='')
            if cmd[:2] == ['archon', 'doctor']:
                return subprocess.CompletedProcess(cmd, 0, stdout='○ AI credentials: none connected\n', stderr='')
            raise AssertionError(cmd)

        pf_no_vault = pp.preflight_route(
            {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium', 'scope': 'remaining'},
            ['code_review'],
            run_fn=_archon_no_vault_auth,
            which_fn=lambda name: '/usr/local/bin/pi',
        )
        self.assertTrue(pf_no_vault['passed'])
        self.assertNotIn('authentication', pf_no_vault['unsupported_capabilities'])
        auth_chk = next(c for c in pf_no_vault['checks'] if c['name'] == 'authentication')
        self.assertEqual(auth_chk['status'], 'warn')
        self.assertIn('--probe', auth_chk['detail'])

        # 3. Empty Providers: line rejects provider even if validate prints no warning
        def _archon_empty_providers(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok\n', stderr='')
            if cmd[:3] == ['archon', 'ai', 'default']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Providers:\n', stderr='')
            if cmd[:2] == ['archon', 'doctor']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok\n', stderr='')
            raise AssertionError(cmd)

        adapter_empty = pp.inspect_archon_adapters('agy', run_fn=_archon_empty_providers, which_fn=lambda _n: None)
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
        routed = wc.render_workflow_route(wf_text, {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'})
        self.assert_valid_workflow_schema(routed)
        # Verify the actual YAML output_format: &review block declares strict-mode nullable role_routes
        # and both plan_review and code_review reference it (&review / *review).
        block_start = wf_text.index('output_format: &review')
        block_end = wf_text.index('        - id: plan_receipt', block_start)
        review_schema_block = wf_text[block_start:block_end]
        self.assertIn('additionalProperties: false', review_schema_block)
        self.assertIn(
            'required: [coverage_complete, findings, blockers, missing_tasks, decisions, prerequisites, summary, skills, artifact_failure, external_review, role_routes]',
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
        self.assertTrue(pr.routes_coincide(primary, {'provider': 'google', 'model': None}))
        self.assertTrue(pr.routes_coincide(primary, {'provider': 'pi', 'route': 'google/gemini-4-neon-high'}))
        self.assertTrue(pr.routes_coincide(primary, {'provider': 'pi', 'route': 'antigravity'}))
        self.assertFalse(pr.routes_coincide(primary, {'provider': 'claude', 'route': 'claude/claude-opus-4'}))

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

        with patch.dict(os.environ, env_root):
            d.sd.record_stage_blocker(d, stage='size_modules', category='human_decision_required',
                                      reason='grouping', questions=['Keep U5 with U1?'])
            with self.assertRaisesRegex(ValueError, 'sizing blocker'):
                ps.inspect_switch(d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                                  archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
            d.sd.prepare_stage_resume(d, note='Keep U5 with U1')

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
            self.assertIn('Keep U5 with U1', d.workflow_stage('size_modules'))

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
            self.assertEqual(finish_code(d, f_sha, d.fix_receipt(), 'fixed final issue'), 'again')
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
            finish_code(d, c1, r1, 'fixed 1')
            # Add CE peer policy coinciding with agy
            d.store('partial-review', {
                'kind': 'code', 'scope': 'U1', 'base': d.load('scope')['base'], 'head': d.head(),
                'patch_sha256': pi.compute_authoritative_patch_digest(d, d.load('scope')['base'], d.head()),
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
            finish_code(d, c2, r2, 'fixed 2')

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
        proof_meta = prout.verify_switch_routing(
            SWITCH_CHILD_RUN,
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: '',
        )
        self.assertFalse(proof_meta['verified'])
        self.assertEqual(proof_meta['status'], 'metadata_only_pending_provider_event')

        # 2. Missing effort when explicit effort requested is NOT verified=True
        proof_no_effort = prout.verify_switch_routing(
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
            prout.verify_switch_routing(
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
            self.assertEqual(finish_code(d, c_sha, d.fix_receipt(), 'fixed'), 'again')
            # In round 2 (new HEAD), the round-1 switch shortcut MUST NOT stay armed!
            c2 = d.begin('code')
            self.assertFalse(d._has_switched_fix_shortcut(d.load('scope')))
            self.assertEqual(d.code_route(), 'review')
            # A fresh pending fix-receipt at c2 routes a plain restart to fix under C4 (not via switch shortcut).
            d.store('fix-receipt', {'scope': 'U1', 'base': d.load('scope')['base'], 'sha': c2, 'report': self._report(findings=['f2'])})
            self.assertFalse(d._has_switched_fix_shortcut(d.load('scope')))
            self.assertEqual(d.code_route(), 'fix')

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

        # 2. _default_live_probe executes minimal synthetic Archon workflow in isolated ARCHON_HOME
        seen_envs = []

        def _probe_run(cmd, **kw):
            seen_envs.append((cmd[:3], kw.get('env', {}).get('ARCHON_HOME')))
            if cmd[:3] == ['archon', 'workflow', 'run']:
                self.assertIn('--folder', cmd)
                self.assertIn('--detach', cmd)
                self.assertIn('--json', cmd)
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({'ok': True, 'action': 'run', 'detached': True, 'runId': SWITCH_CHILD_RUN}),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'attention',
                        'attention': {'kind': 'terminal', 'runId': SWITCH_CHILD_RUN, 'status': 'completed'},
                    }),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'get']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'id': SWITCH_CHILD_RUN,
                        'status': 'completed',
                        'nodes': [{'nodeId': 'probe', 'output': '{"probe_ok": true}', 'state': 'completed'}],
                        'terminal_record': {'nodes': [{'node_id': 'probe', 'state': 'completed'}]},
                    }),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'logs']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'step': 'probe',
                        'type': 'node_complete',
                        'execution': {
                            'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                            'node': {'id': 'probe'},
                            'lifecycle': {'status': 'completed'},
                        },
                        'ts': '2026-12-15T00:00:00Z',
                    }) + '\n',
                    stderr='',
                )
            raise AssertionError(cmd)

        probe_res = pp.default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            env={'HOME': str(self.root), 'ARCHON_HOME': str(self.archon_root)},
            run_fn=_probe_run,
        )
        self.assertTrue(probe_res['probed'])
        self.assertTrue(probe_res['ok'])
        self.assertEqual(probe_res['provider'], 'agy')
        self.assertEqual(probe_res['model'], 'gemini-4-neon-high')
        self.assertEqual(probe_res['effort'], 'high')
        self.assertTrue(probe_res['structured_output'])
        # Every Archon subprocess must run inside an isolated ephemeral ARCHON_HOME, never the caller's ARCHON_HOME!
        self.assertTrue(seen_envs)
        for _prefix, env_home in seen_envs:
            self.assertIsNotNone(env_home)
            self.assertNotEqual(env_home, str(self.archon_root))

    def test_pre_partition_switch_rejects_rewound_or_divergent_head(self):
        self._assert_pre_partition_non_ancestor_head_rejected()

    def test_stale_partial_review_cleaned_and_cannot_shadow_or_leak_policy(self):
        self._assert_stale_partial_review_cleanup_and_non_shadowing()


if __name__ == '__main__':
    unittest.main()
