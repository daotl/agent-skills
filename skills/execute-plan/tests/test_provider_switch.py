"""Acceptance tests for provider switching and safe resume."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
import provider_switch as ps
import review_continuation as rc_cont
import run_watch as rw
import stage_diagnostics as sd
import stage_jump as sj
import workflow_config as wc


class ProviderSwitchAcceptanceTests(ProviderSwitchTestBase):
    def _stopped_review(self, *, final=False):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        for unit in ('U1', 'U5,U2'):
            d.select()
            Path('feature.txt').write_text(unit)
            d.git('add', 'feature.txt')
            d.git('commit', '-qm', f'implement {unit}')
            d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
            if not final:
                break
            self.assertEqual(d.review_action(d.begin('code'), self._report()), 'clean')
            d.advance(unit)
        if final:
            self.assertEqual(d.final_scope(), 'required')
        reviewed = d.begin('code')
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='final_review.code_review' if final else 'modules.review_code.code_receipt',
        )}
        return runs, reviewed

    def _review_switch_preview(self, runs):
        return ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )[0]

    def test_review_switch_refuses_pending_receipt_decisions_not_quota_or_replacement(self):
        runs, reviewed = self._stopped_review()
        self.assertIsNotNone(self._review_switch_preview(runs)['token'])
        with self.assertRaisesRegex(ValueError, 'review incomplete'):
            d.review_receipt('code', reviewed, self._report(decisions=['Keep legacy mode?']))
        with self.assertRaisesRegex(ValueError, 'supply-review|supply a fresh review'):
            self._review_switch_preview(runs)
        d.supply_review(d.recovery_context(), self._report(summary='Keep legacy mode; reviewed again'))
        self.assertIsNotNone(self._review_switch_preview(runs)['token'])

    def test_final_review_switch_requires_answer_and_seeds_it_in_child_prompt(self):
        runs, reviewed = self._stopped_review(final=True)
        sd.record_stage_failure_cli(d, ['final_review.code_review', '--question', 'Keep legacy mode?'])
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self._review_switch_preview(runs)
        sd.prepare_stage_resume(d, note='Keep it for v1')
        sd.record_stage_failure_cli(d, ['final_review.code_review', '--reason', 'quota exhausted'])
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self._review_switch_preview(runs)
        sd.prepare_stage_resume(d)  # Reuse the recorded decision, not a second answer.
        _, result, artifacts, runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        with patch.dict(os.environ, ARTIFACTS_DIR=str(artifacts), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', runtime):
            self.assertEqual(d.final_scope(), 'required')
            self.assertEqual(d.begin('code'), reviewed)
            prompt = d.workflow_stage('code_review')
            self.assertIn('Keep legacy mode?', prompt)
            self.assertIn('Keep it for v1', prompt)
            self.assertEqual(d.review_action(reviewed, d.review_receipt('code', reviewed, self._report())), 'clean')
            self.assertFalse(d.file_for('stage-resume').exists())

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
            if cmd[:3] == ['archon', 'workflow', 'run']:
                dispatched['cmd'] = cmd
            return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_artifacts)(cmd, **kwargs)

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

        self.assert_valid_workflow_schema(sw_wf_text)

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
            self.assertEqual(finish_code(d, c_sha, r16_rep, 'fixed round 16 on Gemini High'), 'again')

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
        forged_tok = pi.encode_token(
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

        # 3. Changing HEAD / patch through an inspect-eligible transition invalidates token digest itself
        orig_head = d.head()
        ver_path = fx['jump_artifacts'] / 'execute-plan-verified.json'
        orig_ver = ver_path.read_text(encoding='utf-8')
        Path('u5.txt').write_text('extra commit\n', encoding='utf-8')
        d.git('add', 'u5.txt')
        d.git('commit', '-qm', 'mutate head')
        ver_path.write_text(json.dumps(['U5', fx['u5_base'], d.head()]), encoding='utf-8')
        try:
            args = ps.arguments('switch-provider', [
                '--run', JUMP_RUN, '--context', token, '--reason', 'stale head',
            ])
            with self.assertRaisesRegex(ValueError, 'switch context changed since inspection'):
                ps.execute_switch(d, args, archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
        finally:
            ver_path.write_text(orig_ver, encoding='utf-8')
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
            if cmd[:3] == ['archon', 'workflow', 'run']:
                launch_count['count'] += 1
                barrier.set()
                release.wait(timeout=5)
            return self._make_fake_dispatch(
                runs, SWITCH_CHILD_RUN, self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN,
            )(cmd, **kw)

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
        # Case A: optional independent peer -> coincidence flagged; same-family completed peer is allowed
        # and recorded as non-independent, while missing/generic peer routes, failed reviews, and unusable
        # receipts remain rejected; genuinely independent peer and authorized local_fallback remain accepted.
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

        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_artifacts),
            adapter_inspector=_agy_ready_adapter,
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
            # Unidentified route, generic router, failed review, and unusable receipt MUST still be rejected.
            for bad_ext, pattern in (
                ({'status': 'completed', 'usable_receipt': True, 'provider': None, 'route': None}, 'must identify peer'),
                ({'status': 'completed', 'usable_receipt': True, 'provider': 'pi', 'route': None}, 'generic router'),
                ({'status': 'completed', 'usable_receipt': False, 'provider': 'antigravity', 'route': 'antigravity'}, 'without a usable receipt'),
                ({'status': 'failed', 'usable_receipt': False, 'provider': 'antigravity', 'failure_reason': 'offline'}, 'external review failed'),
            ):
                with self.subTest(bad_ext=bad_ext):
                    with self.assertRaisesRegex(ValueError, pattern):
                        d.review_receipt('code', c_sha, self._report(external_review=bad_ext))
                    d.file_for('recovery').unlink()

            # Same-family completed peer IS allowed when require_independent_peer is not set,
            # and its journal formatting explicitly notes it is non-independent.
            same_family_ext = {
                'status': 'completed',
                'usable_receipt': True,
                'provider': 'antigravity',
                'route': 'antigravity',
            }
            valid_same = d.review_receipt('code', c_sha, self._report(external_review=same_family_ext))
            self.assertEqual(valid_same['external_review']['provider'], 'antigravity')
            same_line = d.format_external_review(valid_same)
            self.assertIn(f'External review: {d.SAME_FAMILY_PEER_NOTE}', same_line)
            self.assertIn('status=completed', same_line)

            # Genuinely independent peer (claude) IS accepted without the same-family note.
            indep_ext = {
                'status': 'completed',
                'usable_receipt': True,
                'provider': 'claude',
                'route': 'claude/claude-opus-4',
            }
            valid_indep = d.review_receipt('code', c_sha, self._report(external_review=indep_ext))
            self.assertEqual(valid_indep['external_review']['provider'], 'claude')
            indep_line = d.format_external_review(valid_indep)
            self.assertTrue(indep_line.startswith('External review: completed ('))
            self.assertNotIn(d.SAME_FAMILY_PEER_NOTE, indep_line)

            # Authorized local_fallback is also accepted and records explicit fallback label.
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

            # Case B: when strict independent peer is mandatory, BOTH coinciding peer and local_fallback MUST block!
            sw_doc = d.load('switch')
            sw_doc['peer_eligibility']['require_independent_peer'] = True
            d.store('switch', sw_doc)
            with self.assertRaisesRegex(ValueError, 'coincides with active execution route'):
                d.validate_report(self._report(external_review=same_family_ext))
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
                if cmd[3] in runs:
                    runs[cmd[3]] = {**runs[cmd[3]], 'status': 'cancelled'}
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

        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_artifacts),
            adapter_inspector=_agy_ready_adapter,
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
            sw_orig = d.load('switch')
            d.store('switch', {**sw_orig, 'resolved_route': {**sw_orig['resolved_route'], 'model': 'gemini-4-neon-medium'}})
            self.assertNotEqual(d.recovery_context(), new_rec_token)
            d.store('switch', sw_orig)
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

        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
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
            self.assertEqual(finish_code(d, c_sha, d.fix_receipt(), 'verified fix'), 'again')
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

    def test_peer_policy_plan_stop_allows_accept_plan_recovery(self):
        # Verify #1: switched plan-review stop caused by peer-policy rejection stays eligible for acceptance-context / accept-plan
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            d.store('partial-review', {
                'schema_version': 1, 'kind': 'plan', 'scope': 'plan', 'base': self.approved_rev, 'head': p_sha,
                'review_policy': {'require_independent_peer': True, 'configured_peer': {'provider': 'antigravity'}},
                'roster': ['correctness'], 'roles': [],
            })
            with self.assertRaises(ValueError):
                d.review_receipt('plan', p_sha, self._report(coverage_complete=False, blockers=['quota']))
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='review_plan.plan_receipt', error='insufficient_quota',
            )
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch plan'])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            self.assertEqual(d.plan_route(), 'review')
            c_sha = d.begin('plan')
            coinciding_rep = self._report(
                findings=['peer coincides'],
                external_review={
                    'status': 'local_fallback', 'provider': 'antigravity',
                    'usable_receipt': False, 'failure_reason': 'peer coincides with primary',
                },
            )
            with self.assertRaisesRegex(ValueError, 'independent cross-model coverage is mandatory'):
                d.review_receipt('plan', c_sha, coinciding_rep)
            acc_ctx = d.acceptance_context()
            self.assertEqual(acc_ctx['review']['origin'], 'stopped plan review receipt')
            d.accept_plan(acc_ctx['token'], 'Accept plan despite peer policy stop', 'Nex', 'Pi assistant')
            self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_foreground_switch_preserves_healthy_child_on_non_terminal_attention_and_pause(self):
        # Verify #3: foreground wait exit 0 on non-terminal attention / operator pause keeps child alive without cancel
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.implement', error='insufficient_quota',
            )
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        started_log = json.dumps({
            'type': 'node_start',
            'execution': {
                'node': {'id': 'modules.implement'},
                'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                'lifecycle': {'status': 'started'},
            },
        }) + '\n'
        for label, wait_payload, post_status, expected_status in (
            (
                'attention',
                {'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'attention',
                 'attention': {'kind': 'permission_request', 'message': 'approve tool'}},
                'running', 'attention',
            ),
            (
                'paused',
                {'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'paused'},
                'paused', 'paused',
            ),
        ):
            with self.subTest(label=label):
                runs.pop(SWITCH_CHILD_RUN, None)
                claim_p = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
                if claim_p.exists():
                    sw_old = json.loads(claim_p.read_text())['switch_id']
                    claim_p.unlink()
                    shutil.rmtree(self.gitdir / ps.SWITCH_DIR_NAME / sw_old, ignore_errors=True)
                child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
                stop_cmds = []

                def _wait_non_terminal(cmd, **kw):
                    if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                        stop_cmds.append(cmd)
                        raise AssertionError(f'must not stop healthy child: {cmd}')
                    if cmd[:3] == ['archon', 'workflow', 'wait']:
                        runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': post_status}
                        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(wait_payload), stderr='')
                    return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running')(cmd, **kw)

                args = ps.arguments('switch-provider', [
                    '--run', ROOT_RUN, '--context', ctx['token'], '--reason', f'fg {label}',
                ])
                res = ps.execute_switch(
                    d, args, archon_fn=self._fake_archon(runs), run_fn=_wait_non_terminal,
                    adapter_inspector=_agy_ready_adapter, logs_fn=lambda _id: started_log, fg_wait_step=1,
                )
                self.assertEqual(res['status'], expected_status)
                self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], post_status)
                self.assertEqual(stop_cmds, [])
                sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / res['switch_id']
                self.assertTrue((sw_dir / 'launch.json').is_file())
                self.assertTrue((sw_dir / 'proof.json').is_file())

    def test_chained_fix_preserves_unknown_route_and_plan_prose_does_not_set_accepted(self):
        # Verify #14: accepted_by_human in plan-review prose must NOT set plan_accepted_by_human=True
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            rep = d.review_receipt('plan', p_sha, self._report(summary='Mentions accepted_by_human in review prose'))
            self.assertEqual(d.finish('plan', p_sha, rep), 'clean')
            d.prepare({'modules': [{'refs': ['U1'], 'reason': 'u1', 'acceptance': 'ok'},
                                   {'refs': ['U5', 'U2'], 'reason': 'rest', 'acceptance': 'ok'}]}, d.head())
            d.select()
            Path('u1.txt').write_text('u1\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'impl u1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c_sha = d.begin('code')
            fix_rep = d.review_receipt('code', c_sha, self._report(
                findings=['fix u1'], external_review={'status': 'completed', 'provider': 'agy', 'usable_receipt': True},
            ))
            self.assertEqual(d.review_action(c_sha, fix_rep), 'fix')
        # Unknown original route metadata (empty ai_configuration) -> first switch records review_route=None
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.review_code.fix_code', error='quota',
                ai_configuration={},
            )
        }
        ctx1, st1 = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertFalse(ctx1['resume_plan']['plan_accepted_by_human'])
        self.assertIsNone(st1['fix_receipt']['review_route'])
        args1 = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx1['token'], '--reason', 'sw1'])
        child1_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res1 = ps.execute_switch(
            d, args1, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child1_art),
            adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs(),
        )
        sw1_rt = self.gitdir / ps.SWITCH_DIR_NAME / res1['switch_id'] / 'runtime'
        env_c1 = dict(
            os.environ, ARTIFACTS_DIR=str(child1_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw1_rt), INPUTS_SWITCH=res1['switch_id'],
        )
        with patch.dict(os.environ, env_c1), patch.object(d, 'HOME', sw1_rt):
            d.init()
        # Verify #6: second fix-stage switch must keep review_route=None (not overwrite with intermediate agy route!)
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child1_art, home=sw1_rt, status='failed',
            first_node='modules.review_code.fix_code', error='quota', switch=res1['switch_id'],
            ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
        )
        _, st2 = ps.inspect_switch(
            d, SWITCH_CHILD_RUN, 'pi', 'openai/gpt-6.3-astra', 'medium', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(st2['fix_receipt']['pre_switch_review'])
        self.assertIsNone(st2['fix_receipt']['review_route'])

if __name__ == '__main__':
    unittest.main()
