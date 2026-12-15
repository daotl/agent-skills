"""Round 6 regression tests for provider-switch startup, pause, wait, recovery, digest, and sizing lifecycle."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import linked_run as lr
import provider_inspect as pi
import provider_preflight as pp
import provider_route as pr
import provider_routing as prout
import provider_switch as ps
import run_watch as rw
import stage_diagnostics as sd
import stage_jump as sj

from provider_switch_fixture import (
    ROOT_RUN,
    SWITCH_CHILD_RUN,
    ProviderSwitchTestBase,
    _agy_ready_adapter,
)


class ProviderSwitchLifecycleTests(ProviderSwitchTestBase):
    def _clear_switch_claim(self, parent_run_id):
        claim_p = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{parent_run_id}.json'
        if claim_p.exists():
            sw_id = json.loads(claim_p.read_text(encoding='utf-8'))['switch_id']
            claim_p.unlink()
            shutil.rmtree(self.gitdir / ps.SWITCH_DIR_NAME / sw_id, ignore_errors=True)

    def _setup_stopped_implement_run(self):
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN,
                artifacts=self.parent_artifacts,
                home=self.parent_home,
                status='failed',
                first_node='modules.implement',
                error='OpenAI subscription quota exhausted (insufficient_quota)',
            )
        }
        return env_root, runs

    def test_startup_static_parent_ai_configuration_waits_for_jsonl_events_and_run_watch_no_false_alert(self):
        """#1: Unmutated parent ai_configuration during bash startup nodes must not false-cancel or false-alert."""
        _, runs = self._setup_stopped_implement_run()
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        # 1. Foreground startup: poll 1 has empty logs while child still carries parent's old pi/openai ai_configuration;
        #    poll 2 emits matching agy/gemini-4-neon-high JSONL event -> succeeds without cancelling.
        polls = {'n': 0}
        cancelled = []

        def _fg_startup_run(cmd, **kw):
            if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                cancelled.append(cmd)
                raise AssertionError(f'must not cancel healthy startup child: {cmd}')
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                if '--timeout' in cmd:
                    return subprocess.CompletedProcess(
                        cmd, 3,
                        stdout=json.dumps({'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'deadline'}),
                        stderr='',
                    )
                runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': 'completed'}
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'attention',
                        'attention': {'kind': 'terminal', 'runId': SWITCH_CHILD_RUN, 'status': 'completed'},
                    }),
                    stderr='',
                )
            return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running')(cmd, **kw)

        def _startup_logs(_id):
            polls['n'] += 1
            return '' if polls['n'] == 1 else self._ok_logs()(_id)

        fg_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'archon 0.19 startup test',
        ])
        res = ps.execute_switch(
            d, fg_args,
            archon_fn=self._fake_archon(runs),
            run_fn=_fg_startup_run,
            adapter_inspector=_agy_ready_adapter,
            logs_fn=_startup_logs,
            fg_wait_step=1,
        )
        self.assertEqual(res['status'], 'verified')
        self.assertEqual(cancelled, [])
        self.assertGreaterEqual(polls['n'], 2)
        # Verify fixture really kept parent's unmutated pi/openai ai_configuration on the switched child.
        self.assertEqual(runs[SWITCH_CHILD_RUN]['metadata']['ai_configuration']['assistant'], 'pi')

        # 2. run_watch.inspect_run during startup (empty JSONL logs, old parent ai_configuration) must NOT false-alert,
        #    while an actual misrouted JSONL event still raises technical_failure + cancel guidance.
        runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': 'running'}
        (child_art / 'execute-plan-switch.json').write_text(json.dumps({
            'switch_id': res['switch_id'],
            'parent_run_id': ROOT_RUN,
            'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
            'resolved_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            'resume_mode': 'switch_module_implement',
            'first_unfinished_stage': 'modules.implement',
        }), encoding='utf-8')
        triaged_startup = rw.inspect_run(
            SWITCH_CHILD_RUN,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: '',
        )
        self.assertEqual(triaged_startup['notification_kind'], 'running')
        self.assertFalse(triaged_startup['technical_details']['provider_switch']['routing_verified'])
        self.assertNotIn('routing_mismatch', triaged_startup['technical_details']['provider_switch'])

        triaged_misroute = rw.inspect_run(
            SWITCH_CHILD_RUN,
            archon_fn=self._fake_archon(runs),
            logs_fn=self._ok_logs(provider='pi', model='openai/gpt-6.3-astra', effort='medium'),
        )
        self.assertEqual(triaged_misroute['notification_kind'], 'technical_failure')
        self.assertIn('routing_mismatch', triaged_misroute['technical_details']['provider_switch'])

    def test_clean_implement_stage_resume_checkpoint_preserved_across_switch(self):
        """#2: resume-stage --from implement --note on a clean checkout with 0 commits ahead preserves stage-resume."""
        env_root, runs = self._setup_stopped_implement_run()
        note = 'Use streaming parser instead of buffering full payload'
        with patch.dict(os.environ, env_root):
            base = d.load('scope')['base']
            sd.record_stage_blocker(
                d, stage='modules.implement', module='U1',
                category='human_decision_required', reason='parser strategy undecided',
                questions=['Buffer or stream?'], base=base,
            )
            sd.resume_stage_cli(d, ['--from', 'implement', '--note', note])
            self.assertFalse(d.file_for('stage-blocker').exists())
            self.assertTrue(d.file_for('stage-resume').exists())

        ctx, st = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_module_implement')
        self.assertIsNotNone(st['stage_resume'])
        self.assertEqual(st['stage_resume']['note'], note)

        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'preserve implement stage-resume',
        ])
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
            seeded_resume = d.load('stage-resume')
            self.assertEqual(seeded_resume['note'], note)
            self.assertEqual(seeded_resume['resume_from'], 'modules.implement')

    def test_paused_child_before_first_provider_event_preserved_on_detach_and_recovery(self):
        """#3: Healthy paused child with zero mismatch is preserved on --detach and recovery; failed/misrouted abandons."""
        _, runs = self._setup_stopped_implement_run()
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        abandoned = []

        def _track_abandon(cmd, **kw):
            if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                abandoned.append(cmd)
                runs[cmd[3]] = {**runs[cmd[3]], 'status': 'cancelled'}
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='paused')(cmd, **kw)

        det_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'detach paused startup', '--detach',
        ])
        res_det = ps.execute_switch(
            d, det_args,
            archon_fn=self._fake_archon(runs),
            run_fn=_track_abandon,
            adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: '',
        )
        self.assertEqual(res_det['status'], 'paused')
        self.assertEqual(abandoned, [])
        self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'paused')
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        self.assertTrue(claim_path.exists())
        sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / res_det['switch_id']
        self.assertTrue((sw_dir / 'launch.json').is_file())

        # Crash-recovery retry on the same healthy paused child preserves it as status='paused' without abandoning.
        res_rec = ps.execute_switch(
            d, det_args,
            archon_fn=self._fake_archon(runs),
            run_fn=_track_abandon,
            adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: '',
        )
        self.assertEqual(res_rec['status'], 'paused')
        self.assertTrue(res_rec['recovered_existing_child'])
        self.assertEqual(abandoned, [])

        # Paused child whose provider event failed (provider_event_failed) DOES abandon and roll back claim.
        failed_log = json.dumps({
            'type': 'node_error', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'error': 'boom',
        }) + '\n'
        with self.assertRaisesRegex(ValueError, 'routing verification failed'):
            ps.execute_switch(
                d, det_args,
                archon_fn=self._fake_archon(runs),
                run_fn=_track_abandon,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=lambda _id: failed_log,
            )
        self.assertEqual(len(abandoned), 1)
        self.assertEqual(abandoned[0][:3], ['archon', 'workflow', 'abandon'])
        self.assertFalse(claim_path.exists())

    def test_foreground_owner_lost_aborted_and_active_unrecognized_wait_never_cancel_or_fake_verified(self):
        """#4: Foreground owner_lost/aborted/unrecognized zero-exit waits on active child raise ValueError without cancelling."""
        _, runs = self._setup_stopped_implement_run()
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        for wait_res in ('owner_lost', 'aborted'):
            for mode_label, logs_fn in (('verified', self._ok_logs()), ('pending', lambda _id: '')):
                with self.subTest(wait_res=wait_res, mode=mode_label):
                    self._clear_switch_claim(ROOT_RUN)
                    runs.pop(SWITCH_CHILD_RUN, None)
                    stop_calls = []

                    def _wait_returns(cmd, _wr=wait_res, **kw):
                        if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                            stop_calls.append(cmd)
                            raise AssertionError(f'must not cancel active child on {_wr}: {cmd}')
                        if cmd[:3] == ['archon', 'workflow', 'wait']:
                            return subprocess.CompletedProcess(
                                cmd, 0,
                                stdout=json.dumps({'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': _wr}),
                                stderr='',
                            )
                        return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running')(cmd, **kw)

                    fg_args = ps.arguments('switch-provider', [
                        '--run', ROOT_RUN, '--context', ctx['token'], '--reason', f'{wait_res} {mode_label}',
                    ])
                    with self.assertRaises(ValueError) as cm:
                        ps.execute_switch(
                            d, fg_args,
                            archon_fn=self._fake_archon(runs),
                            run_fn=_wait_returns,
                            adapter_inspector=_agy_ready_adapter,
                            logs_fn=logs_fn,
                        )
                    msg = str(cm.exception)
                    self.assertIn(SWITCH_CHILD_RUN, msg)
                    self.assertIn(wait_res, msg)
                    self.assertIn('running', msg)
                    self.assertIn('inspect-run', msg)
                    self.assertIn(f'watch-run --run {SWITCH_CHILD_RUN}', msg)
                    self.assertIn('archon workflow abandon', msg)
                    self.assertIn('archon workflow resume', msg)
                    self.assertEqual(stop_calls, [])
                    self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'running')
                    claim_p = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
                    self.assertTrue(claim_p.exists())
                    sw_id = json.loads(claim_p.read_text(encoding='utf-8'))['switch_id']
                    self.assertTrue((self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'launch.json').is_file())

        # Unrecognized zero-exit wait with wait_state=None while child stays active must NOT return status='verified'.
        self._clear_switch_claim(ROOT_RUN)
        runs.pop(SWITCH_CHILD_RUN, None)

        def _wait_unrecognized(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(cmd, 0, stdout='{}', stderr='')
            return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running')(cmd, **kw)

        fg_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'unrecognized active wait',
        ])
        with self.assertRaisesRegex(ValueError, f'{SWITCH_CHILD_RUN}.*running.*watch-run'):
            ps.execute_switch(
                d, fg_args,
                archon_fn=self._fake_archon(runs),
                run_fn=_wait_unrecognized,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(),
            )

    def test_recovered_existing_child_foreground_failure_and_pause_parity(self):
        """#5: Recovered existing child mirrors foreground failure/cancellation errors and paused status."""
        _, runs = self._setup_stopped_implement_run()
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        det_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'recovery parity', '--detach',
        ])
        fg_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'recovery parity',
        ])
        res_init = ps.execute_switch(
            d, det_args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running'),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        self.assertEqual(res_init['status'], 'verified')

        for term_status in ('failed', 'cancelled'):
            runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': term_status}
            with self.assertRaisesRegex(ValueError, f'{SWITCH_CHILD_RUN}.*status={term_status}'):
                ps.execute_switch(
                    d, fg_args,
                    archon_fn=self._fake_archon(runs),
                    adapter_inspector=_agy_ready_adapter,
                    logs_fn=self._ok_logs(),
                )
            det_rec = ps.execute_switch(
                d, det_args,
                archon_fn=self._fake_archon(runs),
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(),
            )
            self.assertEqual(det_rec['status'], 'verified')
            self.assertEqual(det_rec['proof']['child_status'], term_status)

        runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': 'paused'}
        for args_try in (fg_args, det_args):
            paused_rec = ps.execute_switch(
                d, args_try,
                archon_fn=self._fake_archon(runs),
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(),
            )
            self.assertEqual(paused_rec['status'], 'paused')
            self.assertTrue(paused_rec['recovered_existing_child'])

    def test_true_stale_token_digest_and_seed_switch_worktree_drift_at_allowed_dirty_stage(self):
        """#6: Mutating dirty file at allowed-dirty fix_code stage exercises token digest and seed_switch drift guards."""
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
            Path('u1.txt').write_text('u1 v0\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c_sha = d.begin('code')
            rep = d.review_receipt('code', c_sha, self._report(findings=['fix u1.txt']))
            self.assertEqual(d.review_action(c_sha, rep), 'fix')
            Path('u1.txt').write_text('u1 partial fix v1\n', encoding='utf-8')

        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.review_code.fix_code', error='insufficient_quota',
            )
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertTrue(ctx['worktree_state']['dirty'])

        # 1. Edit dirty file after switch-context -> trips exact token-digest comparison, NOT dirty guard.
        Path('u1.txt').write_text('u1 partial fix v2\n', encoding='utf-8')
        stale_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'stale worktree digest test',
        ])
        with self.assertRaisesRegex(ValueError, 'switch context changed since inspection'):
            ps.execute_switch(
                d, stale_args,
                archon_fn=self._fake_archon(runs),
                adapter_inspector=_agy_ready_adapter,
            )

        # 2. Re-inspect at v2, execute_switch to claim/stage, then edit dirty file before seed_switch -> trips drift guard.
        ctx2, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        ok_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx2['token'], '--reason', 'seed drift test', '--detach',
        ])
        res = ps.execute_switch(
            d, ok_args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_id = res['switch_id']
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime'
        Path('u1.txt').write_text('u1 drifted after authorization\n', encoding='utf-8')
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=sw_id,
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            with self.assertRaisesRegex(ValueError, 'worktree changed after provider switch authorization'):
                d.init()

    def test_switch_sizing_budget_consistency_with_distinct_plan_and_code_limits(self):
        """#7: switch_sizing reports code_review budget with 0 used rounds instead of mixing plan_review budget."""
        cfg = Path('.execute-plan/config.toml')
        cfg.write_text(
            'template = "compound-engineering"\n\n'
            '[plan_review]\nmax_iterations = 5\n\n'
            '[code_review]\nmax_iterations = 20\n\n'
            '[final_review]\nmax_iterations = 20\n\n'
            '[[verify]]\npaths = ["*.txt"]\nrun = ["true"]\n',
            encoding='utf-8',
        )
        d.git('add', str(cfg))
        d.git('commit', '-qm', 'set distinct plan_review=5 and code_review=20')
        self.approved_rev = d.head()
        self.branch = d.branch(self.plan, self.approved_rev)
        d.git('checkout', '-qb', self.branch)
        self._install_runtime(self.parent_home, {'plan_review': 5, 'code_review': 20, 'final_review': 20})

        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p1 = d.begin('plan')
            self.plan.write_text(self.plan.read_text(encoding='utf-8') + '\nClarified U1.\n', encoding='utf-8')
            r1 = d.review_receipt('plan', p1, self._report(findings=['clarify U1']))
            self.assertEqual(d.finish('plan', p1, r1, 'clarified U1'), 'again')
            p2 = d.begin('plan')
            r2 = d.review_receipt('plan', p2, self._report())
            self.assertEqual(d.finish('plan', p2, r2), 'clean')

        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='size_modules', error='insufficient_quota',
            )
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        rp = ctx['resume_plan']
        self.assertEqual(rp['resume_mode'], 'switch_sizing')
        self.assertEqual(rp['current_budget'], 20)
        self.assertEqual(rp['used_rounds'], 0)
        self.assertEqual(rp['remaining_rounds'], 20)
        self.assertTrue(any('20 remaining of 20 total; 0 committed findings round(s) used' in c for c in ctx['conditions']))

    def test_camelcase_reasoning_effort_and_linked_run_actor_decoupling(self):
        """Residual cleanups: camelCase reasoningEffort/modelReasoningEffort verify cleanly; jump_actors lives in linked_run."""
        expected = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        for key in ('reasoningEffort', 'modelReasoningEffort'):
            row = json.dumps({
                'type': 'node_complete',
                'execution': {
                    'node': {'id': 'modules.implement'},
                    'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', key: 'high'},
                    'lifecycle': {'status': 'completed'},
                },
            }) + '\n'
            events = prout.extract_provider_events_from_logs(row)
            self.assertEqual(len(events), 1)
            self.assertEqual(events[0]['effort'], 'high')
            summary = prout.summarize_route_events(events, expected)
            self.assertTrue(summary['verified'])
            self.assertEqual(summary['observed_route']['effort'], 'high')

        self.assertIs(sj.jump_actors, lr.jump_actors)
        self.assertIs(sj._clean_actor, lr._clean_actor)
        self.assertNotIn('stage_jump', ps.__dict__)

    def test_archon_v019_binding_model_dict_routing_verification_probe_and_watch(self):
        """R7 #1 + watch_run gap: Archon v0.19.0 nested binding.model dict works across routing, live probe, and watch_run."""
        expected = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}

        def _row(row_type, status, provider, model_obj, effort='high', node_id='modules.implement'):
            return json.dumps({
                'type': row_type,
                'execution': {
                    'node': {'id': node_id},
                    'binding': {'provider': provider, 'model': model_obj, 'effort': effort},
                    'lifecycle': {'status': status},
                },
            })

        # 1. node_start with resolved.source == 'unavailable' is pending (no false mismatch).
        start_log = _row('node_start', 'started', 'agy', {
            'requested': 'gemini-4-neon-high',
            'resolved': {'source': 'unavailable', 'reason': 'not_reported'},
        }) + '\n'
        ev_start = prout.evaluate_run_routing({'id': SWITCH_CHILD_RUN, 'status': 'running'}, start_log, expected)
        self.assertIsNone(ev_start['mismatch'])
        self.assertEqual(ev_start['status'], 'started_pending_provider_event')

        # 2. node_complete with resolved.source == 'provider' matching AND resolved.source == 'unavailable' both verify.
        for label, model_obj in (
            ('provider_match', {'requested': 'gemini-4-neon-high', 'resolved': {'source': 'provider', 'value': 'gemini-4-neon-high'}}),
            ('unavailable_fallback', {'requested': 'gemini-4-neon-high', 'resolved': {'source': 'unavailable', 'reason': 'not_reported'}}),
        ):
            with self.subTest(label=label):
                ok_log = start_log + _row('node_complete', 'completed', 'agy', model_obj) + '\n'
                ev_ok = prout.evaluate_run_routing({'id': SWITCH_CHILD_RUN, 'status': 'completed'}, ok_log, expected)
                self.assertTrue(ev_ok['verified'])
                self.assertEqual(ev_ok['status'], 'verified')
                self.assertEqual(ev_ok['observed_route']['model'], 'gemini-4-neon-high')

        # 3. Mismatched resolved.value OR mismatched requested both trigger routing_mismatch.
        for label, bad_obj in (
            ('resolved_mismatch', {'requested': 'gemini-4-neon-high', 'resolved': {'source': 'provider', 'value': 'openai/gpt-6.3-astra'}}),
            ('requested_mismatch', {'requested': 'openai/gpt-6.3-astra', 'resolved': {'source': 'provider', 'value': 'gemini-4-neon-high'}}),
            ('requested_mismatch_unavail', {'requested': 'openai/gpt-6.3-astra', 'resolved': {'source': 'unavailable', 'reason': 'not_reported'}}),
        ):
            with self.subTest(label=label):
                bad_log = _row('node_complete', 'completed', 'agy', bad_obj) + '\n'
                ev_bad = prout.evaluate_run_routing({'id': SWITCH_CHILD_RUN, 'status': 'completed'}, bad_log, expected)
                self.assertEqual(ev_bad['status'], 'routing_mismatch')
                self.assertIsNotNone(ev_bad['mismatch'])

        # 4. default_live_probe parses Archon v0.19.0 binding.model dict cleanly.
        probe_log = start_log + _row('node_complete', 'completed', 'agy', {
            'requested': 'gemini-4-neon-high',
            'resolved': {'source': 'provider', 'value': 'gemini-4-neon-high'},
        }, node_id='probe') + '\n'

        def _fake_probe_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'run']:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'ok': True, 'runId': SWITCH_CHILD_RUN, 'result': 'attention',
                        'attention': {'kind': 'terminal', 'status': 'completed'},
                    }),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'get']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({'id': SWITCH_CHILD_RUN, 'status': 'completed', 'nodes': [{'output': {'probe_ok': True}}]}),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'logs']:
                return subprocess.CompletedProcess(cmd, 0, stdout=probe_log, stderr='')
            raise AssertionError(cmd)

        obs = pp.default_live_probe(expected, _agy_ready_adapter('agy'), run_fn=_fake_probe_run)
        self.assertTrue(obs['probed'])
        self.assertIsNone(obs['error'])
        self.assertEqual(obs['model'], 'gemini-4-neon-high')
        self.assertTrue(obs['structured_output'])

        # 5. run_watch.inspect_run and run_watch.watch_run handle v0.19.0 dict logs (match & mismatch on deadline/terminal).
        _, runs = self._setup_stopped_implement_run()
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        child_art.mkdir(parents=True, exist_ok=True)
        (child_art / 'execute-plan-switch.json').write_text(json.dumps({
            'switch_id': 'sw123456',
            'parent_run_id': ROOT_RUN,
            'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
            'resolved_route': expected,
            'resume_mode': 'switch_module_implement',
            'first_unfinished_stage': 'modules.implement',
        }), encoding='utf-8')
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=self.parent_home, status='running', switch='sw123456',
        )
        ok_dict_log = _row('node_complete', 'completed', 'agy', {
            'requested': 'gemini-4-neon-high',
            'resolved': {'source': 'provider', 'value': 'gemini-4-neon-high'},
        }) + '\n'
        triaged_ok = rw.inspect_run(SWITCH_CHILD_RUN, archon_fn=self._fake_archon(runs), logs_fn=lambda _id: ok_dict_log)
        self.assertEqual(triaged_ok['notification_kind'], 'running')
        self.assertTrue(triaged_ok['technical_details']['provider_switch']['routing_verified'])

        bad_dict_log = _row('node_complete', 'completed', 'agy', {
            'requested': 'gemini-4-neon-high',
            'resolved': {'source': 'provider', 'value': 'openai/gpt-6.3-astra'},
        }) + '\n'

        def _wait_deadline(cmd, **kw):
            return subprocess.CompletedProcess(
                cmd, 3,
                stdout=json.dumps({'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'deadline'}),
                stderr='',
            )

        watched_bad = rw.watch_run(
            SWITCH_CHILD_RUN, timeout=5, run_fn=_wait_deadline,
            archon_fn=self._fake_archon(runs), logs_fn=lambda _id: bad_dict_log,
        )
        self.assertEqual(watched_bad['notification_kind'], 'technical_failure')
        self.assertIn('routing_mismatch', watched_bad['technical_details']['provider_switch'])

    def test_archon_doctor_skipped_vault_warns_and_allows_live_probe_with_default_inspector(self):
        """R7 #2 + testing gap: skipped AI credentials warns without suppressing --probe; default inspector warns on catalog."""
        probed = {'calls': 0}

        def _doctor_no_vault(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Valid\n', stderr='')
            if cmd[:3] == ['archon', 'ai', 'default']:
                return subprocess.CompletedProcess(cmd, 0, stdout='Default: agy\nProviders: agy\n', stderr='')
            if cmd[:2] == ['archon', 'doctor']:
                return subprocess.CompletedProcess(cmd, 0, stdout='○ AI credentials: none connected\n', stderr='')
            raise AssertionError(cmd)

        def _fake_probe(req, _adapter, **_kw):
            probed['calls'] += 1
            return {
                'ok': True, 'probed': True, 'provider': req['provider'], 'model': req['model'],
                'effort': req.get('effort'), 'structured_output': True, 'error': None,
            }

        req = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'}
        pf = pp.preflight_route(
            req, ['implement', 'code_review'], probe=True,
            run_fn=_doctor_no_vault, which_fn=lambda _n: '/usr/local/bin/agy', probe_fn=_fake_probe,
        )
        self.assertTrue(pf['passed'])
        self.assertEqual(probed['calls'], 1)
        by_name = {c['name']: c for c in pf['checks']}
        self.assertEqual(by_name['authentication']['status'], 'warn')
        self.assertEqual(by_name['model_catalog']['status'], 'warn')
        self.assertEqual(by_name['live_probe']['status'], 'pass')

        # Default adapter_inspector + failing --probe rejects invalid model/unstructured output cleanly.
        pf_fail = pp.preflight_route(
            req, ['code_review'], probe=True,
            run_fn=_doctor_no_vault, which_fn=lambda _n: '/usr/local/bin/agy',
            probe_fn=lambda r, _a, **_kw: {
                'probed': True, 'provider': r['provider'], 'model': r['model'],
                'effort': r.get('effort'), 'structured_output': False, 'error': 'model not found', 'note': 'fail',
            },
        )
        self.assertFalse(pf_fail['passed'])
        self.assertIn('live_probe', pf_fail['unsupported_capabilities'])

    def test_suffixed_generic_routers_multi_segment_routes_symlink_ce_dir_and_dead_constant_removed(self):
        """R7 #3, #5, #9: suffixed/nested generic routers & multi-segment same-vendor routes blocked; symlinked .compound-engineering ignored."""
        for opaque in (
            {'provider': 'pi-cli', 'route': None},
            {'provider': 'custom-router', 'route': None},
            {'provider': 'pi', 'route': 'pi/custom/pi'},
            {'provider': 'pi', 'route': 'pi/custom/pi-cli'},
        ):
            with self.subTest(opaque=opaque):
                self.assertTrue(pr.is_underspecified_generic_router(opaque))
                self.assertTrue(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, opaque))

        self.assertFalse(pr.is_underspecified_generic_router({'provider': 'pedagogy', 'route': None}))
        self.assertFalse(pr.is_underspecified_generic_router({'provider': 'pi', 'route': 'claude/claude-opus-4'}))
        self.assertFalse(pr.routes_coincide(
            {'provider': 'pi-cli', 'model': 'openai/gpt-6.3-astra'},
            {'provider': 'pi-cli', 'route': 'claude/claude-opus-4'},
        ))
        self.assertTrue(pr.routes_coincide(
            {'provider': 'agy', 'model': 'gemini-4-neon-high'},
            {'provider': 'pi', 'route': 'pi/custom/google/neon-high'},
        ))
        self.assertTrue(pr.routes_coincide(
            {'provider': 'pi', 'model': 'openai/gpt-6.3-astra'},
            {'provider': 'pi', 'route': 'pi/custom/openai/astra'},
        ))

        # End-to-end validate_switched_external_review rejects both opaque wrappers and multi-segment same-vendor routes.
        strict_ctx = ({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'require_independent_peer': True}, True)
        with self.assertRaisesRegex(ValueError, 'generic router'):
            pr.validate_switched_external_review(
                d, {'status': 'completed', 'provider': 'pi-cli', 'route': None}, route_context=strict_ctx,
            )
        with self.assertRaisesRegex(ValueError, 'generic router'):
            pr.validate_switched_external_review(
                d, {'status': 'completed', 'provider': 'pi', 'route': 'pi/custom/pi'}, route_context=strict_ctx,
            )
        with self.assertRaisesRegex(ValueError, 'coincides with active execution route'):
            pr.validate_switched_external_review(
                d, {'status': 'completed', 'provider': 'pi', 'route': 'pi/custom/google/neon-high'}, route_context=strict_ctx,
            )

        # #9: Dead strict local_fallback constant removed; strict policy rejects local_fallback via STRICT_REQUIRED.
        self.assertFalse(hasattr(pr, 'PEER_POLICY_STRICT_LOCAL_FALLBACK'))
        with self.assertRaisesRegex(ValueError, 'independent cross-model coverage is mandatory'):
            pr.validate_switched_external_review(
                d, {'status': 'local_fallback', 'provider': None, 'route': None}, route_context=strict_ctx,
            )

        # #5: Symlinked .compound-engineering parent directory is NOT followed by _read_ce_peer_config().
        with tempfile.TemporaryDirectory() as ext_dir:
            ext_path = Path(ext_dir)
            (ext_path / 'config.yaml').write_text('review_peer: claude\nrequire_independent_peer: true\n', encoding='utf-8')
            ce_dir = Path('.compound-engineering')
            if ce_dir.exists() or ce_dir.is_symlink():
                shutil.rmtree(ce_dir) if ce_dir.is_dir() and not ce_dir.is_symlink() else ce_dir.unlink()
            os.symlink(ext_path, ce_dir)
            try:
                self.assertIsNone(pr._read_ce_peer_config())
            finally:
                ce_dir.unlink()

    def test_foreground_pending_wait_errors_and_malformed_exit3_preserve_live_child_without_spinning(self):
        """R7 #4 & #6: Pending-verification non-zero wait, unrecognized zero-exit wait, and malformed exit-3 preserve child."""
        _, runs = self._setup_stopped_implement_run()
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        cases = [
            ('nonzero_wait_pending', 2, '', 'wait backend error', 'failed with code 2'),
            ('unrecognized_zero_pending', 0, '{}', '', 'returned without terminal or attention state'),
            ('malformed_exit3_not_json', 3, 'not-json', '', 'failed with code 3'),
            ('malformed_exit3_wrong_runid', 3, json.dumps({'ok': True, 'runId': ROOT_RUN, 'result': 'deadline'}), '', 'failed with code 3'),
            ('malformed_exit3_ok_false', 3, json.dumps({'ok': False, 'runId': SWITCH_CHILD_RUN, 'result': 'deadline'}), '', 'failed with code 3'),
        ]
        for label, w_rc, w_out, w_err, expected_rx in cases:
            with self.subTest(label=label):
                self._clear_switch_claim(ROOT_RUN)
                runs.pop(SWITCH_CHILD_RUN, None)
                wait_calls = {'n': 0}
                stop_calls = []

                def _fake_wait_run(cmd, _rc=w_rc, _out=w_out, _err=w_err, **kw):
                    if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                        stop_calls.append(cmd)
                        raise AssertionError(f'must not cancel live pending child on {label}: {cmd}')
                    if cmd[:3] == ['archon', 'workflow', 'wait']:
                        wait_calls['n'] += 1
                        if wait_calls['n'] > 1:
                            raise AssertionError(f'exit-3 spin loop detected in {label}')
                        return subprocess.CompletedProcess(cmd, _rc, stdout=_out, stderr=_err)
                    return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running')(cmd, **kw)

                fg_args = ps.arguments('switch-provider', [
                    '--run', ROOT_RUN, '--context', ctx['token'], '--reason', f'fg wait {label}',
                ])
                with self.assertRaisesRegex(ValueError, expected_rx) as cm:
                    ps.execute_switch(
                        d, fg_args,
                        archon_fn=self._fake_archon(runs),
                        run_fn=_fake_wait_run,
                        adapter_inspector=_agy_ready_adapter,
                        logs_fn=lambda _id: '',
                        fg_wait_step=1,
                    )
                self.assertIn(SWITCH_CHILD_RUN, str(cm.exception))
                self.assertIn(f'watch-run --run {SWITCH_CHILD_RUN}', str(cm.exception))
                self.assertEqual(wait_calls['n'], 1)
                self.assertEqual(stop_calls, [])
                self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'running')
                claim_p = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
                self.assertTrue(claim_p.exists())
                sw_id = json.loads(claim_p.read_text(encoding='utf-8'))['switch_id']
                self.assertTrue((self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'launch.json').is_file())

    def test_abandoned_pause_recovery_rejects_omitted_bound_field_mutation_and_launch_lock_symlink(self):
        """R7 #8 & #10: Abandoned-pause recovery verifies full canonical binding; symlinked per-parent launch lock rejected."""
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='paused', first_node='modules.implement',
            )
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'paused abandon full binding test',
        ])

        def _crash_after_abandon(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                runs[ROOT_RUN] = {**runs[ROOT_RUN], 'status': 'cancelled', 'completed_at': '2026-12-14T12:00:00.000Z'}
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                raise RuntimeError('crash right after abandon')
            return subprocess.run(cmd, **kw)

        with self.assertRaisesRegex(RuntimeError, 'crash right after abandon'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs), run_fn=_crash_after_abandon,
                adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs(),
            )

        # Mutate a previously omitted bound field (attempt.first_failed_node) after parent abandonment -> MUST reject!
        runs[ROOT_RUN] = {
            **runs[ROOT_RUN],
            'terminal_record': {
                'run_id': ROOT_RUN,
                'status': 'cancelled',
                'first_failed_node': 'modules.review_code.code_review',
            },
        }
        with self.assertRaisesRegex(ValueError, 'switch context changed since inspection'):
            ps.execute_switch(
                d, args, archon_fn=self._fake_archon(runs),
                adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs(),
            )

        # #10: Symlinked per-parent .launch.lock file is rejected before opening!
        self._clear_switch_claim(ROOT_RUN)
        runs[ROOT_RUN] = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.implement', error='insufficient_quota',
        )
        ctx_sym, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        by_parent = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent'
        by_parent.mkdir(parents=True, exist_ok=True)
        lock_link = by_parent / f'{ROOT_RUN}.launch.lock'
        lock_link.unlink(missing_ok=True)
        with tempfile.TemporaryDirectory() as ext_dir:
            target = Path(ext_dir) / 'outside.lock'
            target.write_text('', encoding='utf-8')
            os.symlink(target, lock_link)
            try:
                sym_args = ps.arguments('switch-provider', [
                    '--run', ROOT_RUN, '--context', ctx_sym['token'], '--reason', 'symlink launch lock test',
                ])
                with self.assertRaisesRegex(ValueError, 'symlinked path not allowed'):
                    ps.execute_switch(
                        d, sym_args, archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                    )
            finally:
                lock_link.unlink(missing_ok=True)

    def test_delimiter_only_peer_ids_rejected_in_validate_report_and_assess_peer_eligibility(self):
        """R8 #1: Delimiter-only peer IDs fail closed in validate_report() and assess_peer_eligibility()."""
        active_route = {'provider': 'agy', 'model': 'gemini-4-neon-high'}
        strict_ctx = (active_route, {'require_independent_peer': True}, True)

        def _receipt(ext):
            rep = self._report()
            rep['external_review'] = {'status': 'completed', 'usable_receipt': True, **ext}
            return rep

        for ext, expected_msg in (
            ({'provider': '/'}, pr.PEER_POLICY_MISSING_ID),
            ({'route': '///'}, pr.PEER_POLICY_MISSING_ID),
            ({'provider': '---'}, pr.PEER_POLICY_MISSING_ID),
            ({'provider': '---', 'route': '///'}, pr.PEER_POLICY_MISSING_ID),
            ({'provider': 'pi', 'route': 'pi/-'}, pr.PEER_POLICY_GENERIC_ROUTER),
            ({'provider': 'custom', 'route': '---'}, pr.PEER_POLICY_GENERIC_ROUTER),
        ):
            with self.subTest(ext=ext):
                with self.assertRaisesRegex(ValueError, expected_msg.replace('(', r'\(').replace(')', r'\)')):
                    d.validate_report(_receipt(ext), route_context=strict_ctx)

        # Valid independent peer still passes validate_report().
        items, _summary = d.validate_report(
            _receipt({'provider': 'claude', 'route': 'claude/claude-opus-4'}),
            route_context=strict_ctx,
        )
        self.assertEqual(items, [])

        # assess_peer_eligibility ignores delimiter-only configured peers instead of marking them independent.
        for bad_peer in (
            {'provider': '/', 'require_independent_peer': False},
            {'provider': '///', 'require_independent_peer': True},
            {'provider': '---', 'model': '///', 'require_independent_peer': True},
        ):
            with self.subTest(bad_peer=bad_peer):
                elig = pr.assess_peer_eligibility(active_route, ce_peer=bad_peer)
                self.assertEqual(elig['status'], 'not_configured')
                self.assertIsNone(elig['configured_peer'])
                self.assertIsNone(elig['independent'])
                self.assertEqual(elig['require_independent_peer'], bad_peer['require_independent_peer'])

        elig_rec = pr.assess_peer_eligibility(
            active_route,
            ce_peer={},
            partial_review={'review_policy': {'configured_peer': {'provider': '///'}, 'require_independent_peer': True}},
            recovery={'external_review': {'status': 'completed', 'provider': '---', 'route': '///'}},
        )
        self.assertEqual(elig_rec['status'], 'not_configured')
        self.assertIsNone(elig_rec['configured_peer'])
        self.assertTrue(elig_rec['require_independent_peer'])

        elig_pi_dash = pr.assess_peer_eligibility(
            active_route,
            ce_peer={'provider': 'pi', 'model': 'pi/-', 'require_independent_peer': True},
        )
        self.assertEqual(elig_pi_dash['status'], 'blocked_independent_required')
        self.assertFalse(elig_pi_dash['independent'])
        self.assertTrue(elig_pi_dash['coincides_with_primary'])

    def test_unverifiable_peer_evidence_and_model_only_generic_routers_fail_closed(self):
        """R9 #1 & #2: Independent peer reuse requires verifiable non-generic route; model-only generic routers rejected."""
        old_route = {'provider': 'openai', 'model': 'gpt-6.3-astra'}
        new_route = {'provider': 'agy', 'model': 'gemini-4-neon-high'}
        roles = [
            {'role': 'peer_omitted', 'status': 'completed', 'is_independent_peer': True},
            {'role': 'peer_nondict', 'status': 'completed', 'route': 'claude/claude-opus-4', 'is_independent_peer': True},
            {'role': 'peer_delim', 'status': 'completed', 'route': {'provider': '/', 'model': '///'}, 'is_independent_peer': True},
            {'role': 'peer_generic', 'status': 'completed', 'route': {'provider': None, 'model': 'pi'}, 'is_independent_peer': True},
            {'role': 'peer_same', 'status': 'completed', 'route': {'provider': 'agy', 'model': 'gemini-4-neon-high'}, 'is_independent_peer': True},
            {'role': 'peer_valid', 'status': 'completed', 'route': {'provider': 'claude', 'model': 'claude-opus-4'}, 'is_independent_peer': True},
        ]
        ev = pr.evaluate_review_evidence(
            {'kind': 'code', 'scope': 'U1', 'base': 'b1', 'head': 'h1', 'patch_sha256': 'p1', 'roles': roles},
            expected_kind='code', expected_scope='U1', expected_base='b1', expected_head='h1',
            expected_patch_sha256='p1', old_route=old_route, new_route=new_route,
        )
        self.assertEqual([r['role'] for r in ev['reusable_roles']], ['peer_valid'])
        reasons = {r['role']: r['reason'] for r in ev['rerun_roles']}
        for role in ('peer_omitted', 'peer_nondict', 'peer_delim', 'peer_generic'):
            self.assertEqual(reasons[role], 'peer_route_unverifiable')
        self.assertEqual(reasons['peer_same'], 'peer_coincides_with_new_primary_route')

        for generic in (
            {'provider': None, 'model': 'pi'},
            {'provider': '///', 'model': 'custom'},
            {'provider': None, 'model': 'pi-cli'},
        ):
            with self.subTest(generic=generic):
                self.assertTrue(pr.is_underspecified_generic_router(generic))
                self.assertTrue(pr.routes_coincide(new_route, generic))
                elig = pr.assess_peer_eligibility(new_route, ce_peer={**generic, 'require_independent_peer': True})
                self.assertEqual(elig['status'], 'blocked_independent_required')
                self.assertFalse(elig['independent'])
                self.assertTrue(elig['coincides_with_primary'])
                elig_soft = pr.assess_peer_eligibility(new_route, ce_peer={**generic, 'require_independent_peer': False})
                self.assertEqual(elig_soft['status'], 'reassess_required')
        self.assertFalse(pr.is_underspecified_generic_router({'provider': None, 'model': 'deepseek-r1'}))

    def test_evaluate_review_evidence_rejects_missing_code_patch_sha256(self):
        old_r, new_r = {'provider': 'openai', 'model': 'gpt-6.3-astra'}, {'provider': 'agy', 'model': 'gemini-4-neon-high'}
        for missing in (None, ''):
            roles = [
                {'role': 'correctness', 'status': 'completed', 'input_binding': {'scope': 'U1', 'base': 'b1', 'head': 'h1'}},
                {'role': 'testing', 'status': 'completed', 'input_binding': {'scope': 'U1', 'base': 'b1', 'head': 'h1', 'patch_sha256': missing}},
            ]
            partial = {'kind': 'code', 'scope': 'U1', 'base': 'b1', 'head': 'h1', 'roles': roles, **({} if missing is None else {'patch_sha256': missing})}
            ev = pr.evaluate_review_evidence(
                partial, expected_kind='code', expected_scope='U1', expected_base='b1', expected_head='h1',
                expected_patch_sha256=missing, old_route=old_r, new_route=new_r,
            )
            self.assertEqual(ev['reusable_roles'], [])
            self.assertEqual({r['role']: r['reason'] for r in ev['rerun_roles']}, {'correctness': 'input_or_patch_mismatch', 'testing': 'input_or_patch_mismatch'})


if __name__ == '__main__':
    unittest.main()
