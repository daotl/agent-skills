"""Recovery, claim rollback, boundary, and continuation-inheritance tests for provider switching."""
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


class ProviderSwitchRecoveryTests(ProviderSwitchTestBase):
    def test_pre_switch_fix_receipt_commits_cleanly_while_post_switch_review_enforces_peer(self):
        # 1. canonical_report normalizes null optional subfields inside role_routes entries (#9)
        self.assertEqual(
            d.canonical_report({
                'findings': [],
                'role_routes': [{'role': 'r1', 'provider': 'agy', 'model': 'm1', 'effort': None, 'reused': None}],
            }),
            d.canonical_report({
                'findings': [],
                'role_routes': [{'role': 'r1', 'provider': 'agy', 'model': 'm1'}],
            }),
        )

        # 2. Parent runs code_review on pi/openai/gpt-6.3-astra with independent antigravity peer,
        # saves fix-receipt, then fails in fix_code -> switch to agy/gemini-4-neon-high (#1).
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
            Path('u1.txt').write_text('v0\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c_sha = d.begin('code')
            pre_switch_report = self._report(
                findings=['fix edge case'],
                external_review={
                    'status': 'completed',
                    'usable_receipt': True,
                    'provider': 'antigravity',
                    'route': 'agy/gemini-4-neon-high',
                },
            )
            rep = d.review_receipt('code', c_sha, pre_switch_report)
            self.assertEqual(d.review_action(c_sha, rep), 'fix')

        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.review_code.fix_code',
                error='OpenAI subscription quota exhausted (insufficient_quota)',
            )
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch at fix_code to agy',
        ])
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
            self.assertEqual(d.code_route(), 'fix')
            saved_fix = d.load('fix-receipt')
            self.assertTrue(saved_fix['pre_switch_review'])
            self.assertEqual(saved_fix['pre_switch_switch_id'], sw_id)
            Path('u1.txt').write_text('v1 fixed\n', encoding='utf-8')
            # Must NOT crash with peer-coincidence error or falsely mark pre-switch independent review as same-family!
            self.assertEqual(finish_code(d, c_sha, d.fix_receipt(), 'fixed edge case'), 'again')
            journal_r1 = d.code_journal().read_text(encoding='utf-8')
            self.assertIn('External review: completed (provider=antigravity; route=agy/gemini-4-neon-high; usable_receipt=true)', journal_r1)
            self.assertNotIn(d.SAME_FAMILY_PEER_NOTE, journal_r1)

            # In round 2 (new HEAD, post-switch), unidentified/generic peer routes still fail,
            # while a same-family completed peer passes when require_independent_peer is not set
            # and records the non-independent note in the committed journal.
            c2 = d.begin('code')
            with self.assertRaisesRegex(ValueError, 'generic router'):
                d.review_receipt('code', c2, self._report(external_review={
                    'status': 'completed',
                    'usable_receipt': True,
                    'provider': 'pi',
                    'route': None,
                }))
            d.file_for('recovery').unlink()

            coinciding_report = self._report(external_review={
                'status': 'completed',
                'usable_receipt': True,
                'provider': 'antigravity',
                'route': 'agy/gemini-4-neon-high',
            })
            r2 = d.review_receipt('code', c2, coinciding_report)
            self.assertEqual(d.review_action(c2, r2), 'clean')
            journal_r2 = d.code_journal().read_text(encoding='utf-8')
            self.assertIn(
                f'External review: {d.SAME_FAMILY_PEER_NOTE} (status=completed; provider=antigravity; route=agy/gemini-4-neon-high; usable_receipt=true)',
                journal_r2,
            )

            # When require_independent_peer: true is enabled, the same post-switch coinciding peer MUST be rejected!
            sw_doc = d.load('switch')
            sw_doc['peer_eligibility']['require_independent_peer'] = True
            d.store('switch', sw_doc)
            with self.assertRaisesRegex(ValueError, 'coincides with active execution route'):
                d.validate_report(coinciding_report)

    def test_yaml_injection_blocked_and_probe_runs_only_after_token_verification(self):
        # 1. Forged token with YAML newline injection in provider/model/effort is rejected in decode_token (#3)
        fake_digest = 'a' * 64
        for bad_payload in (
            {'provider': 'agy\nnodes: []', 'model': 'm1', 'effort': 'high', 'scope': 'remaining'},
            {'provider': 'agy', 'model': 'm1\nprovider: pi', 'effort': 'high', 'scope': 'remaining'},
            {'provider': 'agy', 'model': 'm1', 'effort': 'high\nextra: 1', 'scope': 'remaining'},
            {'provider': ' agy ', 'model': 'm1', 'effort': 'high', 'scope': 'remaining'},
        ):
            forged = pi.encode_token(bad_payload, fake_digest)
            with self.assertRaises(ValueError):
                pi.decode_token(forged)

        # 2. Direct defense-in-depth in inspect_archon_adapters and default_live_probe (#3)
        with self.assertRaises(ValueError):
            pp.inspect_archon_adapters('agy\nnodes: []')
        with self.assertRaises(ValueError):
            pp.default_live_probe({'provider': 'agy', 'model': 'm1\nfoo: bar', 'effort': 'high'}, {})

        # 3. switch-provider --probe rejects forged/stale token BEFORE running probe_fn (#3)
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
        forged_tok = pi.encode_token(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'},
            '0' * 64,
        )
        probe_calls = []

        def _track_probe(req, adapter, **_kw):
            probe_calls.append(req)
            return {
                'probed': True, 'ok': True, 'provider': req['provider'],
                'model': req['model'], 'effort': req.get('effort'), 'structured_output': True, 'error': None,
            }

        bad_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', forged_tok, '--reason', 'forged token probe check', '--probe',
        ])
        with self.assertRaisesRegex(ValueError, 'switch context changed'):
            ps.execute_switch(
                d, bad_args,
                archon_fn=self._fake_archon(runs),
                adapter_inspector=_agy_ready_adapter,
                probe_fn=_track_probe,
            )
        self.assertEqual(probe_calls, [])

        # Valid token with --probe runs probe_fn once after verification
        good_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'valid token probe check', '--probe',
        ])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, good_args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            probe_fn=_track_probe,
            logs_fn=self._ok_logs(),
        )
        self.assertEqual(res['status'], 'verified')
        self.assertEqual(len(probe_calls), 1)

    def test_uncommitted_plan_acceptance_rejected_before_switch(self):
        # Recording accept-plan without resuming to commit acceptance-commit must fail closed (#4)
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
            with self.assertRaises(ValueError):
                d.review_receipt('plan', p_sha, self._report(coverage_complete=False, blockers=['timeout']))
            acc_ctx = d.acceptance_context()
            d.accept_plan(acc_ctx['token'], 'Human accepted draft', 'Nex', 'Pi assistant')
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='review_plan.plan_receipt', error='insufficient_quota',
            )
        }
        with self.assertRaisesRegex(ValueError, 'recorded uncommitted plan acceptance'):
            ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )

    def test_final_review_round2_and_inter_module_boundary_and_legacy_scope_and_chained_peer(self):
        # 1. Inter-module boundary after U1 advance() before U2 select() (#11 Case A)
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
            Path('u1.txt').write_text('u1\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c1 = d.begin('code')
            r1 = d.review_receipt('code', c1, self._report())
            self.assertEqual(d.review_action(c1, r1), 'clean')
            self.assertEqual(d.advance('U1'), 'again')
            # Scope artifact still points at U1!
            self.assertEqual(d.load('scope')['scope'], 'U1')

        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='paused',
            )
        }
        ctx_boundary, st_boundary = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_boundary['eligible'])
        self.assertEqual(ctx_boundary['resume_plan']['active_scope'], 'U5,U2')
        self.assertEqual(ctx_boundary['resume_plan']['resume_mode'], 'switch_module_implement')
        self.assertIsNone(st_boundary['verified'])

        # 2. Legacy 6-key scope normalized to unified 14-key scope for child select() (#11 Case B)
        with patch.dict(os.environ, env_root):
            prev_u1_scope = d.load('scope')
            partition = d.load('partition')
            u2_base = d.head()
            legacy = ic.legacy_module_scope(partition, 1, u2_base, plan_str=str(self.plan))
            d.store('scope', legacy)
        ctx_leg, st_leg = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_leg['eligible'])
        self.assertIn('allowed_scope', st_leg['scope_ctx'])
        self.assertEqual(st_leg['scope_ctx']['refs'], ['U5', 'U2'])

        # 3. Complete U5,U2 and commit round 1 findings in final-plan review -> switch in round 2 (#5)
        with patch.dict(os.environ, env_root):
            d.store('scope', prev_u1_scope)
            d.select()
            Path('u2.txt').write_text('u2\n', encoding='utf-8')
            d.git('add', 'u2.txt')
            d.git('commit', '-qm', 'implement U5,U2')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c2 = d.begin('code')
            r2 = d.review_receipt('code', c2, self._report())
            self.assertEqual(d.review_action(c2, r2), 'clean')
            self.assertEqual(d.advance('U5,U2'), 'done')
            self.assertEqual(d.final_scope(), 'required')
            f1 = d.begin('code')
            rf1 = d.review_receipt('code', f1, self._report(findings=['final round 1 finding']))
            self.assertEqual(d.review_action(f1, rf1), 'fix')
            Path('u2.txt').write_text('u2 fixed final r1\n', encoding='utf-8')
            self.assertEqual(finish_code(d, f1, rf1, 'fixed final r1'), 'again')
            # Store strict peer policy in partial-review for chained switch test (#14)
            d.store('partial-review', {
                'schema_version': 1, 'kind': 'code', 'scope': 'final-plan',
                'base': d.load('scope')['base'], 'head': d.head(),
                'review_policy': {
                    'reuse_across_route_switch': True,
                    'require_independent_peer': True,
                    'configured_peer': {'provider': 'antigravity', 'model': None},
                },
                'roster': [], 'roles': [],
            })

        runs[ROOT_RUN] = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='final_review.code_receipt', error='insufficient_quota',
        )
        ctx_f2, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_f2['eligible'])
        self.assertEqual(ctx_f2['resume_plan']['resume_mode'], 'switch_final')
        self.assertEqual(ctx_f2['resume_plan']['used_rounds'], 1)
        self.assertEqual(ctx_f2['resume_plan']['remaining_rounds'], 19)
        self.assertTrue(ctx_f2['peer_eligibility']['require_independent_peer'])

        # Execute switch #1, seed child, then perform chained switch #2 WITHOUT partial-review (#14)
        _, _, child_art, _ = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
            reason='final r2 switch', failed_node='final_review.code_receipt',
        )
        self.assertFalse((child_art / 'execute-plan-partial-review.json').exists())
        ctx_chain, _ = ps.inspect_switch(
            d, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-medium', 'medium', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_chain['peer_eligibility']['require_independent_peer'])
        self.assertEqual(ctx_chain['peer_eligibility']['configured_peer']['provider'], 'antigravity')
        self.assertEqual(ctx_chain['peer_eligibility']['status'], 'blocked_independent_required')

    def test_claim_rollback_safety_crash_recovery_and_detached_launch(self):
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
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'

        # 1. Detached launch timeout with NO child created rolls back claim (#17)
        det_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'detached timeout test', '--detach',
        ])
        self.assertTrue(det_args.detach)
        seen_timeouts = []

        def _timeout_run(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                seen_timeouts.append(kw.get('timeout'))
                raise subprocess.TimeoutExpired(cmd, 60)
            raise AssertionError(cmd)

        with self.assertRaises(subprocess.TimeoutExpired):
            ps.execute_switch(
                d, det_args,
                archon_fn=self._fake_archon(runs),
                run_fn=_timeout_run,
                adapter_inspector=_agy_ready_adapter,
            )
        self.assertEqual(seen_timeouts, [60])
        self.assertFalse(claim_path.exists())

        # 2. Fresh launch where archon workflow get raises timeout during verify_switch_routing MUST keep claim & launch.json (#6 Path A)
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        get_calls = {'n': 0}
        base_archon = self._fake_archon(runs)

        def _flaky_get_archon(*a):
            if a[:3] == ('workflow', 'get', SWITCH_CHILD_RUN):
                get_calls['n'] += 1
                raise ValueError('Archon lookup timed out; check the run status before retrying')
            return base_archon(*a)

        args_a = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'lookup timeout preserves claim',
        ])
        with self.assertRaisesRegex(ValueError, 'Archon lookup timed out'):
            ps.execute_switch(
                d, args_a,
                archon_fn=_flaky_get_archon,
                run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
                adapter_inspector=_agy_ready_adapter,
            )
        self.assertTrue(claim_path.exists())
        sw_id = json.loads(claim_path.read_text())['switch_id']
        sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / sw_id
        self.assertTrue((sw_dir / 'launch.json').is_file())
        self.assertEqual(json.loads((sw_dir / 'launch.json').read_text())['child_run_id'], SWITCH_CHILD_RUN)

        # 3. Crash-recovery retry with --detach and pending provider event keeps running child without cancelling (#8)
        det_retry = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'lookup timeout preserves claim', '--detach',
        ])
        res_pending = ps.execute_switch(
            d, det_retry,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: '',
        )
        self.assertEqual(res_pending['status'], 'pending_routing_verification')
        self.assertTrue(res_pending['recovered_existing_child'])
        self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'running')

        # 3b. Non-detached retry while recovered child is still starting with zero routing mismatches keeps it alive
        res_pending_fg = ps.execute_switch(
            d, args_a,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: '',
        )
        self.assertEqual(res_pending_fg['status'], 'pending_routing_verification')
        self.assertTrue(res_pending_fg['recovered_existing_child'])
        self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'running')

        # 4. Crash-recovery retry when child misroutes and cancel fails MUST retain claim
        def _cancel_fail_run(cmd, **kw):
            if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='refused')
            return subprocess.CompletedProcess(cmd, 0)

        with self.assertRaisesRegex(ValueError, 'kept single-writer claim'):
            ps.execute_switch(
                d, args_a,
                archon_fn=self._fake_archon(runs),
                run_fn=_cancel_fail_run,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(provider='pi', model='openai/gpt-6.3-astra', effort='medium'),
            )
        self.assertTrue(claim_path.exists())

        # 5. Crash-recovery retry on paused child preserves zero-mismatch pause; mismatch calls abandon & rolls back
        runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': 'paused'}
        abandoned = []

        def _abandon_ok_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                abandoned.append(cmd[3])
                runs[cmd[3]] = {**runs[cmd[3]], 'status': 'cancelled'}
                return subprocess.CompletedProcess(cmd, 0)
            raise AssertionError(f'unexpected cmd for paused child: {cmd}')

        res_paused = ps.execute_switch(
            d, args_a, archon_fn=self._fake_archon(runs), run_fn=_abandon_ok_run,
            adapter_inspector=_agy_ready_adapter, logs_fn=lambda _id: '',
        )
        self.assertEqual((res_paused['status'], abandoned, claim_path.exists()), ('paused', [], True))
        with self.assertRaisesRegex(ValueError, 'routing error'):
            ps.execute_switch(
                d, args_a, archon_fn=self._fake_archon(runs), run_fn=_abandon_ok_run,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(provider='pi', model='openai/gpt-6.3-astra', effort='medium'),
            )
        self.assertEqual((abandoned, claim_path.exists()), ([SWITCH_CHILD_RUN], False))

        # 6. Fresh detached launch with metadata_only_pending_provider_event succeeds as pending_routing_verification (#8)
        runs.pop(SWITCH_CHILD_RUN, None)
        res_det = ps.execute_switch(
            d, det_args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=lambda _id: '',
        )
        self.assertEqual(res_det['status'], 'pending_routing_verification')
        self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'running')

    def test_evidence_reuse_guards_stop_diagnosis_quota_and_fallback_discovery(self):
        old_r = {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'}
        new_r = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}

        # 1. evaluate_review_evidence guards (#8)
        ev = pr.evaluate_review_evidence(
            {
                'kind': 'code', 'scope': 'U5', 'base': 'a' * 40, 'head': 'b' * 40, 'patch_sha256': 'p' * 64,
                'review_policy': {'reuse_across_route_switch': True},
                'roster': ['r_mismatch', 'r_locked', 'r_peer_coincides', 'r_ok'],
                'roles': [
                    {'role': 'r_mismatch', 'status': 'completed', 'route': old_r,
                     'input_binding': {'patch_sha256': '0' * 64}},
                    {'role': 'r_locked', 'status': 'completed', 'route': old_r, 'route_locked': True},
                    {'role': 'r_peer_coincides', 'status': 'completed',
                     'route': {'provider': 'antigravity', 'model': 'gemini-4-neon-high'},
                     'is_independent_peer': True},
                    {'role': 'r_ok', 'status': 'completed', 'route': old_r},
                ],
            },
            expected_kind='code', expected_scope='U5', expected_base='a' * 40,
            expected_head='b' * 40, expected_patch_sha256='p' * 64, old_route=old_r, new_route=new_r,
        )
        reasons = {r['role']: r['reason'] for r in ev['rerun_roles']}
        self.assertEqual(reasons['r_mismatch'], 'input_or_patch_mismatch')
        self.assertEqual(reasons['r_locked'], 'review_contract_disallows_cross_route_reuse')
        self.assertEqual(reasons['r_peer_coincides'], 'peer_coincides_with_new_primary_route')
        self.assertEqual([r['role'] for r in ev['reusable_roles']], ['r_ok'])

        ev_no_reuse = pr.evaluate_review_evidence(
            {
                'kind': 'code', 'scope': 'U5', 'base': 'a' * 40, 'head': 'b' * 40, 'patch_sha256': 'p' * 64,
                'review_policy': {'reuse_across_route_switch': False},
                'roster': ['r_ok'],
                'roles': [{'role': 'r_ok', 'status': 'completed', 'route': old_r}],
            },
            expected_kind='code', expected_scope='U5', expected_base='a' * 40,
            expected_head='b' * 40, expected_patch_sha256='p' * 64, old_route=old_r, new_route=new_r,
        )
        self.assertEqual(ev_no_reuse['rerun_roles'][0]['reason'], 'review_contract_disallows_cross_route_reuse')

        # 2. Stale kind=='plan' recovery.json does NOT hijack downstream quota diagnosis (#12) & shared quota classifier (#20)
        art_dir = self.root / 'diag_art'
        art_dir.mkdir()
        (art_dir / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'plan', 'scope': 'plan', 'reason': 'plan review incomplete',
            'report': {'decisions': ['Old resolved plan question?']},
        }), encoding='utf-8')
        stale_run = self._archon_run(
            ROOT_RUN, artifacts=art_dir, home=self.parent_home, status='failed',
            first_node='modules.review_code.code_review',
            error='credit exhausted; resets at: 2026-12-15T12:00:00Z',
        )
        diag_stale = pp.diagnose_stop(stale_run, stale_run['terminal_record'], art_dir)
        self.assertEqual(diag_stale['category'], 'quota_exhausted')
        self.assertEqual(diag_stale['reset_at'], '2026-12-15T12:00:00Z')
        self.assertEqual(diag_stale['decisions'], [])
        # Shared quota classifier rejects unrelated 'quota' word and matches credit exhausted / billing_limit
        self.assertFalse(lr.is_quota_failure('failed to mount quota_dir=/tmp/x'))
        self.assertTrue(lr.is_quota_failure('billing_limit reached'))
        self.assertTrue(rw._is_quota_failure('out of quota for workspace'))

        # 3. Table-driven diagnose_stop categories and _extract_reset_time (#18)
        (art_dir / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'code', 'scope': {'scope': 'U1'}, 'reason': 'blocked review',
            'report': {'decisions': ['Use sync or async API?']},
        }), encoding='utf-8')
        dec_run = self._archon_run(
            ROOT_RUN, artifacts=art_dir, home=self.parent_home, status='failed',
            first_node='modules.review_code.code_receipt',
            error='review incomplete (insufficient_quota); recovery: /tmp/execute-plan-recovery.json',
        )
        diag_dec = pp.diagnose_stop(dec_run, dec_run['terminal_record'], art_dir)
        self.assertEqual(diag_dec['category'], 'human_decision_required')
        self.assertEqual(diag_dec['decisions'], ['Use sync or async API?'])

        (art_dir / 'execute-plan-recovery.json').unlink()
        (art_dir / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked', 'stage': 'modules.implement', 'module': 'U1',
            'category': 'human_decision_required', 'decision_questions': ['Keep legacy endpoint?'],
            'reason': 'human decision needed',
        }), encoding='utf-8')
        blk_run = self._archon_run(
            ROOT_RUN, artifacts=art_dir, home=self.parent_home, status='failed',
            first_node='modules.implement', error='insufficient_quota',
        )
        diag_blk = pp.diagnose_stop(blk_run, blk_run['terminal_record'], art_dir)
        self.assertEqual(diag_blk['category'], 'human_decision_required')
        self.assertEqual(diag_blk['decisions'], ['Keep legacy endpoint?'])
        (art_dir / 'execute-plan-stage-blocker.json').unlink()

        for err_msg, expected_cat, expected_retry in (
            ('provider agy is not installed', 'adapter_unavailable', False),
            ('unstructured code review output: invalid review receipt', 'invalid_response', False),
            ('connection reset by peer (ECONNRESET)', 'transient_disconnect', True),
        ):
            r_doc = self._archon_run(
                ROOT_RUN, artifacts=art_dir, home=self.parent_home, status='failed',
                first_node='modules.implement', error=err_msg,
            )
            dg = pp.diagnose_stop(r_doc, r_doc['terminal_record'], art_dir)
            self.assertEqual(dg['category'], expected_cat)
            self.assertEqual(dg['retry_original_safe'], expected_retry)

        cancelled_doc = self._archon_run(ROOT_RUN, artifacts=art_dir, home=self.parent_home, status='cancelled')
        self.assertEqual(pp.diagnose_stop(cancelled_doc, cancelled_doc['terminal_record'], art_dir)['category'], 'cancelled')
        self.assertEqual(
            pp.extract_reset_time({'attention': {'resumeAt': '2026-12-16T01:02:03Z'}}, []),
            '2026-12-16T01:02:03Z',
        )
        self.assertEqual(
            pp.extract_reset_time({'metadata': {'usage_limit': {'reset_at': '2026-12-16T04:05:06Z'}}}, []),
            '2026-12-16T04:05:06Z',
        )

        # 4. Shared extract_ai_configuration_route parses static metadata diagnostically; real JSONL mismatch cancels
        meta_run = {
            'id': SWITCH_CHILD_RUN, 'status': 'cancelled',
            'metadata': {'ai_configuration': {'assistants': {'pi': {'model': 'openai/gpt-6.3-astra', 'model_reasoning_effort': 'medium'}}}},
        }
        self.assertEqual(pr.extract_ai_configuration_route(meta_run), ('pi', 'openai/gpt-6.3-astra', 'medium'))
        meta_proof = prout.verify_switch_routing(SWITCH_CHILD_RUN, new_r, old_r, archon_fn=lambda *a: meta_run, logs_fn=lambda _id: '')
        self.assertEqual((meta_proof['verified'], meta_proof['status'], meta_proof['metadata_differs_from_expected']),
                         (False, 'metadata_only_pending_provider_event', True))
        with self.assertRaisesRegex(ValueError, 'routing error'):
            prout.verify_switch_routing(SWITCH_CHILD_RUN, new_r, old_r, archon_fn=lambda *a: meta_run,
                                        logs_fn=self._ok_logs(provider='pi', model='openai/gpt-6.3-astra', effort='medium'))

        # 5. locate_child_run non-JSON fallbacks and nested JSONL parser (#21)
        sw_dir = self.root / 'locate_sw'
        sw_dir.mkdir()
        self.assertEqual(
            prout.locate_child_run(sw_dir, '0' * 24, 'proj', stdout_text=f'Started\nrunId: {SWITCH_CHILD_RUN}\n'),
            SWITCH_CHILD_RUN,
        )
        fake_runs_dir = self.root / 'fake_runs'
        (fake_runs_dir / SECOND_CHILD_RUN).mkdir(parents=True)
        (fake_runs_dir / SECOND_CHILD_RUN / 'execute-plan-switch.json').write_text(
            json.dumps({'switch_id': 'a' * 24}), encoding='utf-8'
        )
        self.assertEqual(
            prout.locate_child_run(sw_dir, 'a' * 24, 'proj', runs_dir=fake_runs_dir, before_runs=set()),
            SECOND_CHILD_RUN,
        )
        self.assertEqual(
            prout.locate_child_run(
                sw_dir, 'b' * 24, 'proj',
                archon_fn=lambda *a: {'runs': [{'id': SWITCH_CHILD_RUN, 'codebase_id': 'proj', 'metadata': {'inputs': {'switch': 'b' * 24}}}]},
            ),
            SWITCH_CHILD_RUN,
        )
        nested_events = prout.extract_provider_events_from_logs(json.dumps({
            'step': 'modules.implement',
            'execution': {
                'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'reasoning_effort': 'high'},
                'node': {'id': 'implement'},
                'lifecycle': {'status': 'completed'},
            },
            'ts': '2026-12-15T01:00:00Z',
        }) + '\n')
        self.assertEqual(len(nested_events), 1)
        self.assertEqual(nested_events[0]['provider'], 'agy')
        self.assertEqual(nested_events[0]['model'], 'gemini-4-neon-high')
        self.assertEqual(nested_events[0]['effort'], 'high')
        self.assertEqual(nested_events[0]['node_id'], 'implement')

        # 6. partial_review nested inside recovery artifact is discovered by inspect_switch (#8)
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
            Path('u1.txt').write_text('u1\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c1 = d.begin('code')
            p_sha = pi.compute_authoritative_patch_digest(d, d.load('scope')['base'], c1)
            d.store('recovery', {
                'kind': 'code', 'sha': c1, 'scope': d.load('scope'), 'reason': 'quota',
                'partial_review': {
                    'kind': 'code', 'scope': 'U1', 'base': d.load('scope')['base'],
                    'head': c1, 'patch_sha256': p_sha,
                    'roster': ['r1', 'r2'],
                    'roles': [{'role': 'r1', 'status': 'completed', 'route': old_r}],
                },
            })
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.review_code.code_receipt',
                error='insufficient_quota; recovery: /tmp/execute-plan-recovery.json',
            )
        }
        ctx_nested, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_nested['evidence_reuse']['has_partial_evidence'])
        self.assertEqual(ctx_nested['evidence_reuse']['reuse_count'], 1)
        self.assertEqual(ctx_nested['evidence_reuse']['rerun_count'], 1)

    def test_continue_review_from_switch_final_and_switch_module_implement(self):
        # 1. Continuation from switch_module_implement exhausting modules.review_code (#19)
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.implement', error='insufficient_quota',
            )
        }
        ctx_imp, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args_imp = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx_imp['token'], '--reason', 'switch implement',
        ])
        child1_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res_imp = ps.execute_switch(
            d, args_imp,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child1_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw1_id = res_imp['switch_id']
        sw1_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw1_id / 'runtime'
        env_c1 = dict(
            os.environ, ARTIFACTS_DIR=str(child1_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw1_rt), INPUTS_SWITCH=sw1_id,
        )
        with patch.dict(os.environ, env_c1), patch.object(d, 'HOME', sw1_rt):
            d.init()
            d.select()
            Path('u1.txt').write_text('u1\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c_ex = d.begin('code')
            r_ex = d.review_receipt('code', c_ex, self._report(findings=['round 20 finding']))
            self.assertEqual(d.review_action(c_ex, r_ex), 'fix')
            Path('u1.txt').write_text('u1 r20\n', encoding='utf-8')
            self.assertEqual(finish_code(d, c_ex, r_ex, 'fixed r20'), 'again')
        runs[SWITCH_CHILD_RUN] = {
            **self._archon_run(
                SWITCH_CHILD_RUN, artifacts=child1_art, home=sw1_rt, status='failed',
                first_node='modules.review_code', error='Loop exceeded max iterations (20)', switch=sw1_id,
            ),
            'terminal_record': {
                'run_id': SWITCH_CHILD_RUN, 'status': 'failed',
                'first_failed_node': 'modules.review_code',
                'nodes': [
                    {'node_id': 'modules', 'state': 'failed', 'failure_kind': 'child_failed', 'error': 'child failed at iteration 1'},
                    {'node_id': 'modules.review_code', 'state': 'failed', 'failure_kind': 'max_iterations', 'error': 'Loop exceeded max iterations (20)'},
                ],
                'artifacts': {'root': str(child1_art)},
            },
            'loop_rounds': [
                {
                    'loop_group_path': [{'groupId': 'modules', 'iteration': 1}, {'groupId': 'review_code', 'iteration': it}],
                    'nodes': [{'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'again'}],
                }
                for it in range(1, 21)
            ],
        }
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon(runs)):
            cont_ctx, cont_state = rc_cont.inspect_run(d, SWITCH_CHILD_RUN, 5)
        self.assertEqual(cont_ctx['target_kind'], 'module')
        self.assertEqual(cont_ctx['scope'], 'U1')
        self.assertEqual(cont_ctx['used_rounds'], 20)
        self.assertEqual(cont_state['inherited_route']['provider'], 'agy')

        # 2. Complete U1 and U2, switch into switch_final after 1 round, exhaust final_review -> continue-review (#19)
        with patch.dict(os.environ, env_c1), patch.object(d, 'HOME', sw1_rt):
            c1 = d.begin('code')
            r1 = d.review_receipt('code', c1, self._report())
            self.assertEqual(d.review_action(c1, r1), 'clean')
            self.assertEqual(d.advance('U1'), 'again')
            d.select()
            Path('u2.txt').write_text('u2\n', encoding='utf-8')
            d.git('add', 'u2.txt')
            d.git('commit', '-qm', 'implement U2')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['ce-work']})
            c2 = d.begin('code')
            r2 = d.review_receipt('code', c2, self._report())
            self.assertEqual(d.review_action(c2, r2), 'clean')
            self.assertEqual(d.advance('U5,U2'), 'done')
            self.assertEqual(d.final_scope(), 'required')
            f1 = d.begin('code')
            rf1 = d.review_receipt('code', f1, self._report(findings=['final r1']))
            self.assertEqual(d.review_action(f1, rf1), 'fix')
            Path('u2.txt').write_text('u2 f1\n', encoding='utf-8')
            self.assertEqual(finish_code(d, f1, rf1, 'fixed f1'), 'again')
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child1_art, home=sw1_rt, status='failed',
            first_node='final_review.code_receipt', error='insufficient_quota', switch=sw1_id,
        )
        ctx_sf, _ = ps.inspect_switch(
            d, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-medium', 'medium', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args_sf = ps.arguments('switch-provider', [
            '--run', SWITCH_CHILD_RUN, '--context', ctx_sf['token'], '--reason', 'switch final',
        ])
        child2_art = self.archon_root / 'artifacts' / 'runs' / SECOND_CHILD_RUN
        res_sf = ps.execute_switch(
            d, args_sf,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(
                runs, SECOND_CHILD_RUN, child2_art, model='gemini-4-neon-medium', effort='medium',
            ),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(model='gemini-4-neon-medium', effort='medium'),
        )
        sw2_id = res_sf['switch_id']
        sw2_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw2_id / 'runtime'
        env_c2 = dict(
            os.environ, ARTIFACTS_DIR=str(child2_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw2_rt), INPUTS_SWITCH=sw2_id,
        )
        with patch.dict(os.environ, env_c2), patch.object(d, 'HOME', sw2_rt):
            d.init()
            self.assertEqual(d.final_scope(), 'required')
            f2 = d.begin('code')
            rf2 = d.review_receipt('code', f2, self._report(findings=['final r20']))
            self.assertEqual(d.review_action(f2, rf2), 'fix')
            Path('u2.txt').write_text('u2 f20\n', encoding='utf-8')
            self.assertEqual(finish_code(d, f2, rf2, 'fixed f20'), 'again')
        runs[SECOND_CHILD_RUN] = {
            **self._archon_run(
                SECOND_CHILD_RUN, artifacts=child2_art, home=sw2_rt, status='failed',
                first_node='final_review', error='Loop exceeded max iterations (19)', switch=sw2_id,
            ),
            'terminal_record': {
                'run_id': SECOND_CHILD_RUN, 'status': 'failed',
                'first_failed_node': 'final_review',
                'nodes': [{'node_id': 'final_review', 'state': 'failed', 'failure_kind': 'max_iterations', 'error': 'Loop exceeded max iterations (19)'}],
                'artifacts': {'root': str(child2_art)},
            },
            'loop_rounds': [
                {
                    'loop_group_path': [{'groupId': 'final_review', 'iteration': it}],
                    'nodes': [{'node_id': 'final_review.code_result', 'state': 'completed', 'output': 'again'}],
                }
                for it in range(1, 20)
            ],
        }
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon(runs)):
            cont_sf, cont_sf_state = rc_cont.inspect_run(d, SECOND_CHILD_RUN, 4)
        self.assertEqual(cont_sf['target_kind'], 'final')
        self.assertEqual(cont_sf['used_rounds'], 20)
        self.assertEqual(cont_sf['new_total_budget'], 24)
        self.assertEqual(cont_sf_state['inherited_route']['model'], 'gemini-4-neon-medium')

    def test_dirty_fix_stage_blocker_requires_resume_stage_and_rollback_preserves_mutated_checkout_and_external_lock(self):
        # 1. Dirty fix_code stage with active stage-blocker refuses switch until resume-stage --from fix_code runs!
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
            Path('u1.txt').write_text('u1 partial fix\n', encoding='utf-8')
            sd.record_stage_blocker(
                d, stage='modules.review_code.fix_code', module='U1',
                category='verification_failed', reason='tests failed during fix',
                base=d.load('scope')['base'],
            )
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.review_code.fix_code', error='insufficient_quota',
            )
        }
        with self.assertRaisesRegex(ValueError, 'dirty fix stage has an active blocker.*resume-stage'):
            ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
        with patch.dict(os.environ, env_root):
            sd.resume_stage_cli(d, ['--from', 'fix', '--note', 'resume fix on gemini'])
        ctx, st = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx['eligible'])
        self.assertEqual(ctx['resume_plan']['first_unfinished_stage'], 'modules.review_code.fix_code')
        self.assertIsNotNone(st['stage_resume'])
        self.assertEqual(st['stage_resume']['resume_from'], 'modules.fix_code')

        # 2. Launch lock lives outside switch_dir (by-parent/<run>.launch.lock) so rollback cleans switch_dir cleanly (#8),
        #    AND mutating checkout (worktree or HEAD) before routing failure blocks rollback and preserves claim/switch_dir!
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'rollback mutation guard',
        ])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        def _mutate_worktree_and_misroute(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'run']:
                Path('u1.txt').write_text('child mutated worktree before cancel\n', encoding='utf-8')
            return self._make_fake_dispatch(
                runs, SWITCH_CHILD_RUN, child_art, status='running',
            )(cmd, **kw)

        with self.assertRaisesRegex(ValueError, 'routing error'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=_mutate_worktree_and_misroute,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=self._ok_logs(provider='pi', model='openai/gpt-6.3-astra', effort='medium'),
            )
        # Lock file lives under by-parent/, NOT inside switch_dir!
        ext_lock = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.launch.lock'
        self.assertTrue(ext_lock.exists())
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        self.assertTrue(claim_path.exists())
        sw_id = json.loads(claim_path.read_text())['switch_id']
        sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / sw_id
        self.assertTrue(sw_dir.is_dir())
        self.assertFalse((sw_dir / 'launch.lock').exists())
        self.assertTrue((sw_dir / 'launch.json').is_file())

    def test_launch_lock_race_detached_polling_post_wait_fail_and_claim_mutual_exclusion(self):
        # 1. Verify #11: launch lock blocks fresh switch cleanly before claim or billable probe
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs = {ROOT_RUN: self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='failed', first_node='modules.implement', error='quota')}
        ctx, _ = ps.inspect_switch(d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining', archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
        args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'lock race', '--probe'])
        probes = []
        with ps._try_launch_lock(d, ps._parent_launch_lock_path(self.gitdir, ROOT_RUN)):
            with self.assertRaisesRegex(ValueError, 'already launching in another process'):
                ps.execute_switch(d, args, archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
                                  probe_fn=lambda *a, **kw: probes.append(1) or {'probed': True, 'ok': True})
        self.assertEqual(probes, [])
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

        # 2. Detached multi-iteration polling transitions pending -> verified on second poll
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        polls = {'n': 0}
        def _two_poll_logs(_id):
            polls['n'] += 1
            return '' if polls['n'] == 1 else self._ok_logs()(_id)
        det_args = ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'poll', '--detach'])
        res_det = ps.execute_switch(
            d, det_args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running'),
            adapter_inspector=_agy_ready_adapter, logs_fn=_two_poll_logs, poll_timeout=1.0, poll_interval=0.0,
        )
        self.assertEqual(polls['n'], 2)
        self.assertEqual(res_det['status'], 'verified')

        # 3. Cross-claim exclusion (mismatched token + require_unclaimed) & linked-mode mutual exclusion
        bad_tok = pi.encode_token({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'}, 'f' * 64)
        with self.assertRaisesRegex(ValueError, 'already has a provider switch'):
            ps.execute_switch(d, ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', bad_tok, '--reason', 'dup']), archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
        with self.assertRaisesRegex(ValueError, 'already has a provider switch'):
            lr.require_unclaimed(self.gitdir, ROOT_RUN)
        with patch.dict(os.environ, {**env_root, 'INPUTS_SWITCH': 'a' * 24, 'INPUTS_JUMP': 'b' * 24}):
            with self.assertRaisesRegex(ValueError, 'cannot be combined'):
                d.init()

        # 4. Foreground post-wait non-zero exit raises ValueError while preserving claim
        claim_p = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        shutil.rmtree(self.gitdir / ps.SWITCH_DIR_NAME / json.loads(claim_p.read_text())['switch_id'], ignore_errors=True)
        claim_p.unlink()
        def _wait_err_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(cmd, 2, stdout='', stderr='wait failed')
            return self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running')(cmd, **kw)
        with self.assertRaisesRegex(ValueError, 'waiting for switched child run .* failed with code 2'):
            ps.execute_switch(d, ps.arguments('switch-provider', ['--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'wait err']),
                              archon_fn=self._fake_archon(runs), run_fn=_wait_err_run, adapter_inspector=_agy_ready_adapter, logs_fn=self._ok_logs())

    def test_chained_switch_preserves_partial_review_and_provenance(self):
        orig_cfg = {'assistant': 'claude', 'assistants': {'claude': {'model': 'claude-opus-4-6', 'effort': 'high'}}}
        roles = [
            {'role': 'correctness', 'status': 'completed'},
            {'role': 'adversarial-peer', 'status': 'completed', 'is_independent_peer': True, 'route': {'provider': 'agy', 'model': 'gemini-4-neon-high'}},
            {'role': 'testing', 'status': 'running'},
        ]
        runs, _, _, _ = self._setup_u1_partial_code_review(roles, ai_configuration=orig_cfg)
        ctx1, _, c1_art, _ = self._exec_and_seed_switch(runs, ROOT_RUN, SWITCH_CHILD_RUN, 'pi', 'openai/gpt-6.3-astra', 'medium', reason='hop1')
        self.assertEqual([r['role'] for r in ctx1['evidence_reuse']['reusable_roles']], ['correctness', 'adversarial-peer'])
        self.assertFalse((c1_art / 'execute-plan-partial-review.json').exists())
        self.assertTrue((c1_art / 'execute-plan-switch-evidence.json').is_file())
        ctx2, _, c2_art, _ = self._exec_and_seed_switch(runs, SWITCH_CHILD_RUN, SECOND_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high', reason='hop2')
        self.assertEqual(ctx2['route']['old']['provider'], 'pi')
        self.assertEqual(ctx2['evidence_reuse']['reusable_roles'][0]['role'], 'correctness')
        self.assertEqual(ctx2['evidence_reuse']['reusable_roles'][0]['original_route'], {'provider': 'claude', 'model': 'claude-opus-4-6', 'effort': 'high'})
        self.assertEqual({r['role']: r['reason'] for r in ctx2['evidence_reuse']['rerun_roles']}['adversarial-peer'], 'peer_coincides_with_new_primary_route')
        c2_ev = json.loads((c2_art / 'execute-plan-switch-evidence.json').read_text(encoding='utf-8'))
        self.assertEqual((c2_ev['old_route']['provider'], c2_ev['evidence_old_route']['provider']), ('pi', 'claude'))
        ctx3, _ = ps.inspect_switch(d, SECOND_CHILD_RUN, 'pi', 'openai/gpt-6.3-astra', 'medium', 'remaining', archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter)
        self.assertEqual({r['role']: r['original_route']['provider'] for r in ctx3['evidence_reuse']['reusable_roles']}, {'correctness': 'claude', 'adversarial-peer': 'agy'})

    def test_chained_switch_non_review_fix_code_ignores_and_clears_stale_switch_evidence(self):
        self._run_chained_non_review_switch(mode='fix_code')

    def test_chained_switch_non_review_size_modules_ignores_and_clears_stale_switch_evidence(self):
        self._run_chained_non_review_switch(mode='size_modules')

    def test_post_rollback_retry_mints_distinct_switch_id_and_skips_stale_run(self):
        self._assert_post_rollback_retry_does_not_collide_with_stale_run()

if __name__ == '__main__':
    unittest.main()
