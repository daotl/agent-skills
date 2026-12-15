"""Round 6 regression tests for provider-switch startup, pause, wait, recovery, digest, and sizing lifecycle."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import linked_run as lr
import provider_inspect as pi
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


if __name__ == '__main__':
    unittest.main()
