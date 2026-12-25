"""Focused regression tests for live probes, routing verification, recovery errors, peer policy, and CLI dispatch."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from provider_switch_fixture import (
    ROOT_RUN,
    SWITCH_CHILD_RUN,
    ProviderSwitchTestBase,
    _agy_ready_adapter,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import provider_inspect as pi
import provider_preflight as pp
import provider_route as pr
import provider_routing as prout
import provider_switch as ps
import run_watch as rw
import stage_diagnostics as sd


class ProviderSwitchProbesAndRoutingTests(ProviderSwitchTestBase):
    def test_verify_switch_routing_handles_downstream_failure_partial_effort_and_claimed_runtime(self):
        expected = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        old = {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'}
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        runs = {
            SWITCH_CHILD_RUN: self._archon_run(
                SWITCH_CHILD_RUN, artifacts=child_art, home=self.parent_home,
                status='failed', first_node='modules.review_code.fix_code',
                error='verification command failed',
            )
        }

        # 1. Node 1 succeeds on target route, downstream node 2 fails on same route (Archon v0.19.0 dict lifecycle) -> verified!
        logs_downstream_fail = '\n'.join([
            json.dumps({
                'type': 'node_complete',
                'execution': {
                    'node': {'id': 'modules.review_code.code_review'},
                    'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'lifecycle': {'status': 'completed'},
                },
            }),
            json.dumps({
                'type': 'node_error',
                'execution': {
                    'node': {'id': 'modules.review_code.fix_code'},
                    'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'lifecycle': {'status': 'failed', 'error': 'verification failed', 'failureKind': 'node_failed'},
                },
            }),
        ])
        proof_fail = prout.verify_switch_routing(
            SWITCH_CHILD_RUN, expected, old,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: logs_downstream_fail,
        )
        self.assertTrue(proof_fail['verified'])
        self.assertEqual(proof_fail['status'], 'verified')
        self.assertEqual(proof_fail['first_provider_event']['node_id'], 'modules.review_code.code_review')

        # 2. Multi-row JSONL where ok response logs effort and follow-up usage row omits effort -> verified!
        logs_partial_effort = '\n'.join([
            json.dumps({'node_id': 'modules.review_code.code_review', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'type': 'node_complete', 'execution': {'lifecycle': {'status': 'completed'}}}),
            json.dumps({'node_id': 'modules.review_code.code_review', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'type': 'usage'}),
        ])
        proof_partial = prout.verify_switch_routing(
            SWITCH_CHILD_RUN, expected, old,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: logs_partial_effort,
        )
        self.assertTrue(proof_partial['verified'])
        self.assertEqual(proof_partial['status'], 'verified')
        self.assertEqual(proof_partial['observed_route']['effort'], 'high')

        # 2b. Crashed launch (Archon v0.19.0 node_start + node_error with dict lifecycle) MUST NOT pass as verified (#3)!
        logs_crashed_start = '\n'.join([
            json.dumps({
                'type': 'node_start',
                'execution': {
                    'node': {'id': 'modules.review_code.code_review'},
                    'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'lifecycle': {'status': 'started'},
                },
            }),
            json.dumps({
                'type': 'node_error',
                'execution': {
                    'node': {'id': 'modules.review_code.code_review'},
                    'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'lifecycle': {'status': 'failed', 'error': 'quota exhausted', 'failureKind': 'provider_error'},
                },
            }),
        ])
        proof_crashed = prout.verify_switch_routing(
            SWITCH_CHILD_RUN, expected, old,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: logs_crashed_start,
        )
        self.assertFalse(proof_crashed['verified'])
        self.assertEqual(proof_crashed['status'], 'provider_event_failed')

        # 2c. Node_start alone returns started_pending_provider_event (never verified) (#3)!
        logs_only_start = json.dumps({
            'type': 'node_start',
            'execution': {
                'node': {'id': 'modules.review_code.code_review'},
                'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                'lifecycle': {'status': 'started'},
            },
        }) + '\n'
        proof_started = prout.verify_switch_routing(
            SWITCH_CHILD_RUN, expected, old,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: logs_only_start,
        )
        self.assertFalse(proof_started['verified'])
        self.assertEqual(proof_started['status'], 'started_pending_provider_event')

        # 2d. Failed provider event carrying effort MUST NOT certify effort_verified when ok row omits effort (#7)!
        logs_failed_effort = '\n'.join([
            json.dumps({
                'type': 'node_error',
                'execution': {
                    'node': {'id': 'modules.review_code.code_review'},
                    'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'lifecycle': {'status': 'failed', 'error': 'retryable'},
                },
            }),
            json.dumps({
                'type': 'usage',
                'node_id': 'modules.review_code.code_review',
                'provider': 'agy',
                'model': 'gemini-4-neon-high',
                'ok': True,
            }),
        ])
        proof_failed_eff = prout.verify_switch_routing(
            SWITCH_CHILD_RUN, expected, old,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: logs_failed_effort,
        )
        self.assertFalse(proof_failed_eff['verified'])
        self.assertEqual(proof_failed_eff['status'], 'effort_unverified')
        self.assertIsNone(proof_failed_eff['observed_route']['effort'])

        # 3. Foreground execute_switch where claimed child runs on new route then fails without git edits preserves switch_dir/runtime!
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        runs[ROOT_RUN] = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.implement', error='insufficient_quota',
        )
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'downstream fail preserves claimed runtime',
        ])

        def _claim_and_fail_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'run']:
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / sw_id
                (sw_dir / 'claimed-run.json').write_text(json.dumps({'run_id': SWITCH_CHILD_RUN}), encoding='utf-8')
            return self._make_fake_dispatch(
                runs, SWITCH_CHILD_RUN, child_art, status='failed', returncode=1,
            )(cmd, **kw)

        # Even if logs have effort_unverified (no mismatch), claimed-run.json MUST protect switch_dir from rmtree!
        logs_no_effort = json.dumps({'node_id': 'modules.implement', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'ok': True}) + '\n'
        with self.assertRaisesRegex(ValueError, 'claim and pinned runtime were preserved'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=_claim_and_fail_run,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=lambda _id: logs_no_effort,
            )
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        self.assertTrue(claim_path.exists())
        sw_id = json.loads(claim_path.read_text())['switch_id']
        sw_dir = self.gitdir / ps.SWITCH_DIR_NAME / sw_id
        self.assertTrue((sw_dir / 'runtime').is_dir())
        self.assertTrue((sw_dir / 'record.json').is_file())
        self.assertTrue((sw_dir / 'launch.json').is_file())
        # Verify #16: dead review.diff is never staged
        self.assertFalse((sw_dir / 'review.diff').exists())

    def test_execute_plan_imports_only_provider_route_and_inherited_stage_note(self):
        # Verify normal execute_plan import + stage_switch_note/validate_report never loads provider_switch/run_watch/stage_jump (#2)
        scripts_dir = str(Path(__file__).resolve().parents[1] / 'scripts')
        code = (
            f"import sys; sys.path.insert(0, {scripts_dir!r}); "
            "import execute_plan as d; "
            "assert d.pr.routes_coincide({'provider': 'agy'}, {'provider': 'antigravity-acp'}); "
            "loaded = [m for m in ('provider_switch', 'provider_preflight', 'provider_routing', 'run_watch', 'stage_jump') if m in sys.modules]; "
            "assert not loaded, f'unexpected heavy imports: {loaded}'"
        )
        proc = subprocess.run([sys.executable, '-c', code], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        # Verify stage_switch_note emits active inherited route & peer independence alert on continuation/jump grandchildren
        art = self.root / 'grandchild-art'
        art.mkdir()
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(art)}):
            d.store('continuation', {
                'inherited_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                'inherited_peer_eligibility': {'coincides_with_primary': True, 'require_independent_peer': True},
                'inherited_route_lineage': {'switch_id': 'abcdef1234567890abcdef12'},
            })
            note = pr.stage_switch_note(d, 'code_review')
            self.assertIn('Inherited provider switch route active', note)
            self.assertIn('agy/gemini-4-neon-high (effort=high)', note)
            self.assertIn('Peer independence alert', note)

    def test_peer_policy_strict_precedence_and_suffixed_provider_coincidence(self):
        # 1. Protected .compound-engineering/config.yaml cannot be downgraded by partial_review (#3)
        ce_cfg = Path('.compound-engineering/config.yaml')
        ce_cfg.parent.mkdir(parents=True, exist_ok=True)
        ce_cfg.write_text('review_peer: antigravity\nrequire_independent_peer: true\n', encoding='utf-8')
        new_route = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        downgrade_partial = {
            'review_policy': {
                'require_independent_peer': False,
                'configured_peer': {'provider': 'claude', 'model': 'claude-opus-4'},
            }
        }
        elig = pr.assess_peer_eligibility(new_route, partial_review=downgrade_partial)
        self.assertTrue(elig['require_independent_peer'])
        self.assertEqual(elig['configured_peer']['provider'], 'antigravity')
        self.assertTrue(elig['coincides_with_primary'])
        self.assertEqual(elig['status'], 'blocked_independent_required')

        # 2. Inherited prior_peer_eligibility also cannot be downgraded by partial_review (#3)
        ce_cfg.unlink()
        prior_elig = {
            'require_independent_peer': True,
            'configured_peer': {'provider': 'antigravity', 'model': None, 'source': 'inherited_peer_policy'},
        }
        elig2 = pr.assess_peer_eligibility(new_route, partial_review=downgrade_partial, prior_peer_eligibility=prior_elig)
        self.assertTrue(elig2['require_independent_peer'])
        self.assertEqual(elig2['configured_peer']['provider'], 'antigravity')
        self.assertEqual(elig2['status'], 'blocked_independent_required')

        # 3. Suffixed / compound provider identifiers cannot bypass routes_coincide (#13)
        self.assertTrue(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'antigravity-acp', 'route': None}))
        self.assertTrue(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'agy-cli', 'route': None}))
        self.assertTrue(pr.routes_coincide({'provider': 'claude', 'model': 'claude-opus-4'}, {'provider': 'claude-code', 'route': None}))
        self.assertTrue(pr.routes_coincide({'provider': 'pi', 'model': 'openai/gpt-6.3-astra'}, {'provider': 'codex-cli', 'route': None}))
        self.assertTrue(pr.routes_coincide({'provider': 'pi', 'model': 'openai/gpt-6.3-astra'}, {'provider': 'custom-openai', 'route': None}))
        self.assertFalse(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'claude-code', 'route': None}))
        # Non-colliding word containing 'agy' substring must not false-positive
        self.assertFalse(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'pedagogy', 'route': None}))

        # End-to-end validate_report rejects suffixed same-family peer
        art = self.root / 'peer-suffix-art'
        art.mkdir()
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(art)}):
            d.store('switch', {
                'switch_id': '1' * 24,
                'resolved_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                'peer_eligibility': {'require_independent_peer': True},
            })
            with self.assertRaisesRegex(ValueError, 'coincides with active execution route'):
                d.validate_report(self._report(external_review={
                    'status': 'completed', 'usable_receipt': True, 'provider': 'antigravity-acp', 'route': None,
                }))
            # Under-specified generic routers (pi/custom without underlying vendor/model in route) MUST be rejected (#6)!
            self.assertTrue(pr.routes_coincide({'provider': 'pi', 'model': 'openai/gpt-6.3-astra'}, {'provider': 'pi', 'route': None}))
            self.assertTrue(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'pi', 'route': None}))
            self.assertTrue(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'custom', 'route': None}))
            self.assertFalse(pr.routes_coincide({'provider': 'agy', 'model': 'gemini-4-neon-high'}, {'provider': 'pi', 'route': 'claude/claude-opus-4'}))
            for generic_prov in ('pi', 'custom'):
                with self.assertRaisesRegex(ValueError, 'generic router'):
                    d.validate_report(self._report(external_review={
                        'status': 'completed', 'usable_receipt': True, 'provider': generic_prov, 'route': None,
                    }))
            # Generic router disclosing an independent underlying vendor/model passes
            d.validate_report(self._report(external_review={
                'status': 'completed', 'usable_receipt': True, 'provider': 'pi', 'route': 'claude/claude-opus-4',
            }))

    def test_live_probe_isolation_mirrors_plugins_clears_database_url_and_handles_failure_cleanup(self):
        caller_home = self.root / 'caller-archon-home'
        (caller_home / 'plugins' / 'installed').mkdir(parents=True)
        (caller_home / 'plugins' / 'installed' / 'agy.json').write_text('{"name":"agy"}', encoding='utf-8')
        (caller_home / 'config.yaml').write_text('default_provider: agy\n', encoding='utf-8')
        (caller_home / 'auth.json').write_text('{"token":"demo"}', encoding='utf-8')
        (caller_home / 'archon.db').write_text('caller-db', encoding='utf-8')
        (caller_home / 'archon.db-wal').write_text('caller-wal', encoding='utf-8')

        observed_env = {}
        observed_probe_entries = {}

        # 1. Successful probe sees symlinked plugins/ and copied config/auth, clears DATABASE_URL, excludes archon.db* (#4, #14)
        def _ok_probe_run(cmd, **kw):
            p_env = kw['env']
            p_home = Path(p_env['ARCHON_HOME'])
            if cmd[:3] == ['archon', 'workflow', 'run']:
                observed_env.update(p_env)
                observed_probe_entries['plugins_symlink'] = (p_home / 'plugins').is_symlink()
                observed_probe_entries['plugin_file'] = (p_home / 'plugins' / 'installed' / 'agy.json').is_file()
                observed_probe_entries['config_copied'] = (p_home / 'config.yaml').is_file()
                observed_probe_entries['auth_copied'] = (p_home / 'auth.json').is_file()
                observed_probe_entries['db_excluded'] = not (p_home / 'archon.db').exists() and not (p_home / 'archon.db-wal').exists()
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'attention': {'status': 'completed'}}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'get']:
                # Real Archon v0.19.0 shape: terminal_record.nodes lacks output, top-level nodes carries JSON string output!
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
                    stdout='\n'.join([
                        json.dumps({
                            'type': 'node_start',
                            'execution': {
                                'node': {'id': 'probe'},
                                'binding': {'provider': 'agy'},
                                'lifecycle': {'status': 'started'},
                            },
                        }),
                        json.dumps({
                            'type': 'node_complete',
                            'execution': {
                                'node': {'id': 'probe'},
                                'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                                'lifecycle': {'status': 'completed'},
                            },
                        }),
                    ]) + '\n',
                    stderr='',
                )
            raise AssertionError(cmd)

        res = pp.default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            env={'HOME': str(self.root), 'ARCHON_HOME': str(caller_home), 'DATABASE_URL': 'postgres://user:pass@host/db'},
            run_fn=_ok_probe_run,
        )
        self.assertTrue(res['ok'])
        self.assertTrue(res['structured_output'])
        self.assertEqual(res['provider'], 'agy')
        self.assertEqual(res['model'], 'gemini-4-neon-high')
        self.assertEqual(res['effort'], 'high')
        self.assertEqual(observed_env['DATABASE_URL'], '')
        self.assertTrue(all(observed_probe_entries.values()), observed_probe_entries)
        self.assertEqual((caller_home / 'archon.db').read_text(encoding='utf-8'), 'caller-db')

        # 1b. Non-conforming structured output (plain prose or probe_ok: false) MUST fail live probe even when ok=True (#2)!
        for bad_node_output in ('Sure, here is plain prose output.', '{"probe_ok": false}'):
            def _bad_structured_run(cmd, _out=bad_node_output, **kw):
                if cmd[:3] == ['archon', 'workflow', 'get']:
                    return subprocess.CompletedProcess(
                        cmd, 0,
                        stdout=json.dumps({
                            'id': SWITCH_CHILD_RUN, 'status': 'completed',
                            'nodes': [{'nodeId': 'probe', 'output': _out, 'state': 'completed'}],
                            'terminal_record': {'nodes': [{'node_id': 'probe', 'state': 'completed'}]},
                        }),
                        stderr='',
                    )
                return _ok_probe_run(cmd, **kw)

            res_bad_struct = pp.default_live_probe(
                {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                {},
                env={'HOME': str(self.root), 'ARCHON_HOME': str(caller_home)},
                run_fn=_bad_structured_run,
            )
            self.assertFalse(res_bad_struct['ok'], bad_node_output)
            self.assertFalse(res_bad_struct['structured_output'], bad_node_output)

        # 1c. Multi-row fallback misrouting on events[1] MUST fail live probe (#1)!
        def _fallback_misroute_probe_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'logs']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout='\n'.join([
                        json.dumps({'type': 'node_start', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}),
                        json.dumps({'type': 'node_complete', 'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium', 'ok': True}),
                    ]) + '\n',
                    stderr='',
                )
            return _ok_probe_run(cmd, **kw)

        res_misroute = pp.default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            env={'HOME': str(self.root), 'ARCHON_HOME': str(caller_home)},
            run_fn=_fallback_misroute_probe_run,
        )
        self.assertFalse(res_misroute['ok'])
        self.assertIn('route mismatch', res_misroute['error'])
        self.assertEqual(res_misroute['provider'], 'pi')

        # 2. Non-zero workflow run exit returns ok=False with stderr detail (#15)
        res_nz = pp.default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            env={'HOME': str(self.root), 'ARCHON_HOME': str(caller_home)},
            run_fn=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, stdout='', stderr='adapter crashed'),
        )
        self.assertTrue(res_nz['probed'])
        self.assertFalse(res_nz['ok'])
        self.assertIn('adapter crashed', res_nz['error'])

        # 3. Failed run_detail MUST return ok=False even if output contains probe_ok: true (#15)
        def _failed_with_payload_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'run']:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'attention': {'status': 'failed'}}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'get']:
                return subprocess.CompletedProcess(
                    cmd, 0,
                    stdout=json.dumps({
                        'id': SWITCH_CHILD_RUN, 'status': 'failed',
                        'nodes': [{'nodeId': 'probe', 'output': '{"probe_ok": true}', 'state': 'failed'}],
                    }),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'logs']:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'ok': True}) + '\n', stderr=''
                )
            raise AssertionError(cmd)

        res_failed = pp.default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            env={'HOME': str(self.root), 'ARCHON_HOME': str(caller_home)},
            run_fn=_failed_with_payload_run,
        )
        self.assertFalse(res_failed['ok'])
        self.assertIn('status=failed', res_failed['error'])

        # 4. Non-terminal wait timeout triggers cancel -> abandon fallback in finally (#15)
        cleanup_cmds = []

        def _timeout_cleanup_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'run']:
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                raise subprocess.TimeoutExpired(cmd, 65)
            if cmd[:3] == ['archon', 'workflow', 'cancel']:
                cleanup_cmds.append(cmd[:4])
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='cancel refused')
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                cleanup_cmds.append(cmd[:4])
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            raise AssertionError(cmd)

        res_to = pp.default_live_probe(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            {},
            env={'HOME': str(self.root), 'ARCHON_HOME': str(caller_home)},
            run_fn=_timeout_cleanup_run,
        )
        self.assertFalse(res_to['ok'])
        self.assertEqual(cleanup_cmds, [
            ['archon', 'workflow', 'cancel', SWITCH_CHILD_RUN],
            ['archon', 'workflow', 'abandon', SWITCH_CHILD_RUN],
        ])

    def test_switch_sizing_blocker_allows_stage_status_and_resume_stage(self):
        # Verify #5: switch_sizing child hitting a sizing blocker can inspect stage-status and resume-stage --from size_modules
        env_root = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        with patch.dict(os.environ, env_root):
            d.init()
            p_sha = d.begin('plan')
            rep = d.review_receipt('plan', p_sha, self._report())
            self.assertEqual(d.finish('plan', p_sha, rep), 'clean')
            reviewed_sha = d.head()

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
        self.assertEqual(ctx['resume_plan']['resume_mode'], 'switch_sizing')
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'switch at sizing',
        ])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        res = ps.execute_switch(
            d, args,
            archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(),
        )
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / res['switch_id'] / 'runtime'
        env_child = dict(
            os.environ, ARTIFACTS_DIR=str(child_art), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(sw_rt), INPUTS_SWITCH=res['switch_id'],
        )
        with patch.dict(os.environ, env_child), patch.object(d, 'HOME', sw_rt):
            d.init()
            self.assertEqual(d.sizing_base(), reviewed_sha)
            # Trigger a sizing blocker via unstructured output in prepare()
            with self.assertRaisesRegex(ValueError, 'partition blocked'):
                d.prepare('not valid json', reviewed_sha)
            status = sd.stage_status(d)
            self.assertTrue(status['plan_review_completed'])
            self.assertEqual(status['first_unverified_step'], 'size_modules')
            resumed = sd.resume_stage_cli(d, ['--from', 'size_modules', '--note', 'retry sizing'])
            self.assertEqual(resumed['resume_from'], 'size_modules')
            # After clearing the blocker, sizing_base() succeeds again!
            self.assertEqual(d.sizing_base(), reviewed_sha)

    def test_locate_child_run_and_terminal_log_errors_propagate_safely(self):
        # 1. _locate_child_run propagates Archon lookup errors instead of returning None (#6)
        sw_dir = self.root / 'empty-sw'
        sw_dir.mkdir()
        with self.assertRaisesRegex(ValueError, 'archon runs unavailable'):
            prout.locate_child_run(
                sw_dir, 'a' * 24, 'proj-1',
                archon_fn=lambda *a: (_ for _ in ()).throw(ValueError('archon runs unavailable')),
            )

        # 2. Recovery passes runs_dir so an artifact-directory child is located without needing workflow runs (#6)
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
        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'recovery runs_dir test',
        ])
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN

        # Simulate timeout on launch where Archon lookup also fails -> claim MUST NOT be rolled back!
        def _timeout_launch(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                raise subprocess.TimeoutExpired(cmd, 60)
            raise AssertionError(cmd)

        base_archon = self._fake_archon(runs)

        def _failing_runs_archon(*a):
            if a[:2] == ('workflow', 'runs'):
                raise ValueError('workflow runs timed out')
            return base_archon(*a)

        with self.assertRaises(subprocess.TimeoutExpired):
            ps.execute_switch(
                d, args,
                archon_fn=_failing_runs_archon,
                run_fn=_timeout_launch,
                adapter_inspector=_agy_ready_adapter,
            )
        claim_path = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        self.assertTrue(claim_path.exists())
        sw_id = json.loads(claim_path.read_text())['switch_id']

        # Retry while workflow runs still fails -> MUST raise rather than launching duplicate child!
        with self.assertRaisesRegex(ValueError, 'workflow runs timed out'):
            ps.execute_switch(
                d, args,
                archon_fn=_failing_runs_archon,
                run_fn=_timeout_launch,
                adapter_inspector=_agy_ready_adapter,
            )

        # Write child's execute-plan-switch.json under runs_dir (without claimed-run.json/launch.json) ->
        # recovery locates SWITCH_CHILD_RUN via runs_dir even though workflow runs fails!
        child_art.mkdir(parents=True, exist_ok=True)
        (child_art / 'execute-plan-switch.json').write_text(json.dumps({'switch_id': sw_id}), encoding='utf-8')
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=child_art, home=self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime',
            status='failed', switch=sw_id,
            ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
        )

        # 3. Terminal child whose `archon workflow logs` fails/exits non-zero MUST raise ValueError and preserve claim/runtime (#10)
        def _logs_fail_run(cmd, **kw):
            if cmd[:3] == ['archon', 'workflow', 'logs']:
                return subprocess.CompletedProcess(cmd, 1, stdout='', stderr='log store busy')
            raise AssertionError(f'unexpected cmd: {cmd}')

        with self.assertRaisesRegex(ValueError, 'unable to fetch logs for terminal child run'):
            ps.execute_switch(
                d, args,
                archon_fn=_failing_runs_archon,
                run_fn=_logs_fail_run,
                adapter_inspector=_agy_ready_adapter,
            )
        self.assertTrue(claim_path.exists())
        self.assertTrue((self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'runtime').is_dir())
        self.assertTrue((self.gitdir / ps.SWITCH_DIR_NAME / sw_id / 'launch.json').is_file())

    def test_diagnose_stop_uses_public_run_watch_leaf_fallback(self):
        # Verify #11: omitting first_failed_node still extracts leaf node via rw.extract_failure and matches stage blocker
        art = self.root / 'diag-art'
        art.mkdir()
        (art / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.implement',
            'module': 'U1',
            'category': 'human_decision_required',
            'reason': 'ambiguous requirement',
            'decision_questions': ['Should feature X be enabled by default?'],
        }), encoding='utf-8')
        (art / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U1'}), encoding='utf-8')
        record = {
            'status': 'failed',
            'nodes': [
                {'node_id': 'modules', 'state': 'failed', 'failure_kind': 'child_failed', 'error': 'child failed'},
                {'node_id': 'modules.implement', 'state': 'failed', 'failure_kind': 'node_failed', 'error': 'blocked'},
            ],
        }
        diag = pp.diagnose_stop({'status': 'failed'}, record, art)
        self.assertEqual(diag['stuck_node'], 'modules.implement')
        self.assertEqual(diag['category'], 'human_decision_required')
        self.assertEqual(diag['decisions'], ['Should feature X be enabled by default?'])

    def test_cli_dispatch_switch_context_switch_provider_and_error_wrapping(self):
        # Verify #12: direct ps.dispatch() for switch-context, switch-provider, metadata error wrapping, and CLI entry point
        with patch.object(ps, 'inspect_switch', return_value=({'eligible': True, 'token': 'tok'}, {})) as m_ins:
            out = ps.dispatch(
                d, 'switch-context', '--run', ROOT_RUN,
                '--provider', 'agy', '--model', 'gemini-4-neon-high', '--effort', 'high',
            )
        self.assertEqual(out, {'eligible': True, 'token': 'tok'})
        m_ins.assert_called_once()

        tok = pi.encode_token(
            {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high', 'scope': 'remaining'},
            'a' * 64,
        )
        with patch.object(ps, 'execute_switch', return_value={'status': 'verified', 'child_run_id': SWITCH_CHILD_RUN}) as m_exec:
            out_exec = ps.dispatch(
                d, 'switch-provider', '--run', ROOT_RUN, '--context', tok, '--reason', 'quota',
            )
        self.assertEqual(out_exec['status'], 'verified')
        m_exec.assert_called_once()

        with patch.object(ps, 'inspect_switch', side_effect=KeyError('missing_field')):
            with self.assertRaisesRegex(ValueError, 'incomplete Archon run or switch metadata'):
                ps.dispatch(
                    d, 'switch-context', '--run', ROOT_RUN,
                    '--provider', 'agy', '--model', 'gemini-4-neon-high',
                )

        # Subprocess CLI entry-point check for execute_plan.py switch-context validation failure
        driver_path = Path(__file__).resolve().parents[1] / 'scripts' / 'execute_plan.py'
        proc = subprocess.run(
            [sys.executable, str(driver_path), 'switch-context', '--run', 'not-a-uuid',
             '--provider', 'agy', '--model', 'gemini-4-neon-high'],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('UUID', proc.stderr + proc.stdout)

    def test_real_archon_cli_live_probe_isolation_never_pollutes_caller_archon_home(self):
        if shutil.which('archon') is None:
            self.skipTest('archon CLI not on PATH')
        caller_archon_home = self.root / 'caller_archon_home'
        fake_home = self.root / 'fake_home'
        (caller_archon_home / 'plugins' / 'synthetic-offline-plugin').mkdir(parents=True)
        (caller_archon_home / 'plugins' / 'synthetic-offline-plugin' / 'marker.txt').write_text('ok\n', encoding='utf-8')
        (caller_archon_home / 'config.json').write_text('{"synthetic": true}\n', encoding='utf-8')
        fake_home.mkdir()
        before_entries = sorted(p.name for p in caller_archon_home.iterdir())
        strip_keys = {
            k for k in os.environ
            if k.endswith('_API_KEY') or k.endswith('_API_TOKEN') or k in (
                'OPENAI_API_KEY', 'ANTHROPIC_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY',
                'XAI_API_KEY', 'OPENROUTER_API_KEY', 'AZURE_OPENAI_API_KEY',
            )
        }
        env = {k: v for k, v in os.environ.items() if k not in strip_keys}
        env.update({
            'HOME': str(fake_home),
            'ARCHON_HOME': str(caller_archon_home),
            'ARCHON_TELEMETRY_DISABLED': '1',
            'DATABASE_URL': 'postgres://invalid-must-be-cleared/db',
        })
        observed_probe_state = {}

        def _spy_run(cmd, **kw):
            p_env = kw.get('env') or {}
            p_home = Path(p_env['ARCHON_HOME'])
            observed_probe_state['archon_home'] = p_home
            observed_probe_state['database_url'] = p_env.get('DATABASE_URL')
            observed_probe_state['plugins_symlink'] = (p_home / 'plugins').is_symlink()
            observed_probe_state['plugins_target'] = (p_home / 'plugins').resolve()
            observed_probe_state['plugin_marker'] = (p_home / 'plugins' / 'synthetic-offline-plugin' / 'marker.txt').is_file()
            observed_probe_state['config_copied'] = (p_home / 'config.json').is_file()
            return subprocess.run(cmd, **kw)

        # Running default_live_probe against real Archon CLI with synthetic offline provider & fixture must NEVER
        # make a live network request, create archon.db, or mutate caller_archon_home, and must forward plugins/.
        res = pp.default_live_probe(
            {'provider': 'synthetic-offline-probe', 'model': 'synthetic/offline-model', 'effort': 'medium'},
            {},
            env=env,
            run_fn=_spy_run,
        )
        self.assertTrue(res['probed'])
        self.assertFalse(res['ok'])
        self.assertNotEqual(observed_probe_state['archon_home'], caller_archon_home)
        self.assertEqual(observed_probe_state['database_url'], '')
        self.assertTrue(observed_probe_state['plugins_symlink'])
        self.assertEqual(observed_probe_state['plugins_target'], (caller_archon_home / 'plugins').resolve())
        self.assertTrue(observed_probe_state['plugin_marker'])
        self.assertTrue(observed_probe_state['config_copied'])
        self.assertFalse((caller_archon_home / 'archon.db').exists())
        self.assertEqual(sorted(p.name for p in caller_archon_home.iterdir()), before_entries)

    def test_early_foreground_misroute_abort_detached_partial_events_and_run_watch_mismatch(self):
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

        # 1. Foreground launch dispatches detached, polls early logs on wait deadline, and cancels misroute BEFORE completion (#5)!
        child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        events_by_poll = [
            '',  # Poll 1: no events yet -> triggers bounded workflow wait --timeout
            json.dumps({
                'type': 'node_start',
                'execution': {
                    'node': {'id': 'modules.implement'},
                    'binding': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
                    'lifecycle': {'status': 'started'},
                },
            }) + '\n',  # Poll 2: misrouted node_start -> MUST cancel immediately!
        ]
        poll_idx = {'n': 0}
        seen_cmds = []

        def _fg_early_misroute_run(cmd, **kw):
            seen_cmds.append(cmd[:4])
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                self.assertIn('--detach', cmd)
                self.assertIn('--json', cmd)
                sw_id = next(v.split('=', 1)[1] for v in cmd if v.startswith('switch='))
                sw_home = next(v.split('=', 1)[1] for v in cmd if v.startswith('home='))
                child_art.mkdir(parents=True, exist_ok=True)
                runs[SWITCH_CHILD_RUN] = self._archon_run(
                    SWITCH_CHILD_RUN, artifacts=child_art, home=Path(sw_home), status='running', switch=sw_id,
                    ai_configuration={'assistant': 'agy', 'assistants': {'agy': {'model': 'gemini-4-neon-high', 'effort': 'high'}}},
                )
                return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({'runId': SWITCH_CHILD_RUN}), stderr='')
            if cmd[:3] == ['archon', 'workflow', 'wait']:
                return subprocess.CompletedProcess(
                    cmd, 3,
                    stdout=json.dumps({'ok': True, 'action': 'wait', 'runId': SWITCH_CHILD_RUN, 'result': 'deadline'}),
                    stderr='',
                )
            if cmd[:3] == ['archon', 'workflow', 'cancel']:
                runs[SWITCH_CHILD_RUN] = {**runs[SWITCH_CHILD_RUN], 'status': 'cancelled'}
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            raise AssertionError(cmd)

        def _poll_logs(_id):
            idx = min(poll_idx['n'], len(events_by_poll) - 1)
            poll_idx['n'] += 1
            return events_by_poll[idx]

        fg_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'early misroute abort test',
        ])
        with self.assertRaisesRegex(ValueError, 'routing error.*openai/gpt-6.3-astra'):
            ps.execute_switch(
                d, fg_args,
                archon_fn=self._fake_archon(runs),
                run_fn=_fg_early_misroute_run,
                adapter_inspector=_agy_ready_adapter,
                logs_fn=_poll_logs,
                fg_wait_step=1,
            )
        self.assertIn(['archon', 'workflow', 'wait', SWITCH_CHILD_RUN], seen_cmds)
        self.assertIn(['archon', 'workflow', 'cancel', SWITCH_CHILD_RUN], seen_cmds)
        self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'cancelled')
        self.assertFalse((self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

        # 2. Active detached startup with partial events (started_pending, pending, effort_unverified) is NOT cancelled (#4)!
        det_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'detached partial startup', '--detach',
        ])
        for label, partial_log, expected_status in (
            (
                'started_pending',
                json.dumps({'type': 'node_start', 'execution': {'binding': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}, 'lifecycle': {'status': 'started'}}}) + '\n',
                'started_pending_provider_event',
            ),
            (
                'pending',
                json.dumps({'type': 'usage', 'provider': 'agy', 'ok': True}) + '\n',
                'pending',
            ),
            (
                'effort_unverified',
                json.dumps({'type': 'usage', 'provider': 'agy', 'model': 'gemini-4-neon-high', 'ok': True}) + '\n',
                'effort_unverified',
            ),
        ):
            with self.subTest(label=label):
                runs.pop(SWITCH_CHILD_RUN, None)
                claim_p = self.gitdir / ps.SWITCH_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
                if claim_p.exists():
                    sw_old = json.loads(claim_p.read_text())['switch_id']
                    claim_p.unlink()
                    shutil.rmtree(self.gitdir / ps.SWITCH_DIR_NAME / sw_old, ignore_errors=True)
                res_det = ps.execute_switch(
                    d, det_args,
                    archon_fn=self._fake_archon(runs),
                    run_fn=self._make_fake_dispatch(runs, SWITCH_CHILD_RUN, child_art, status='running'),
                    adapter_inspector=_agy_ready_adapter,
                    logs_fn=lambda _id, _log=partial_log: _log,
                )
                self.assertEqual(res_det['status'], 'pending_routing_verification')
                self.assertEqual(res_det['proof']['status'], expected_status)
                self.assertEqual(runs[SWITCH_CHILD_RUN]['status'], 'running')

        # 3. run_watch.inspect_run surfaces runtime routing mismatch on detached switched child loudly (#5)!
        (child_art / 'execute-plan-switch.json').write_text(json.dumps({
            'switch_id': 'a' * 24,
            'parent_run_id': ROOT_RUN,
            'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
            'resolved_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            'resume_mode': 'switch_module_implement',
            'first_unfinished_stage': 'modules.implement',
        }), encoding='utf-8')
        triaged_bad = rw.inspect_run(
            SWITCH_CHILD_RUN,
            archon_fn=self._fake_archon(runs),
            logs_fn=lambda _id: json.dumps({'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium', 'ok': True}) + '\n',
        )
        self.assertEqual(triaged_bad['notification_kind'], 'technical_failure')
        self.assertFalse(triaged_bad['technical_details']['provider_switch']['routing_verified'])
        self.assertIn('routing_mismatch', triaged_bad['technical_details']['provider_switch'])
        self.assertTrue(any('archon workflow cancel' in opt for opt in triaged_bad['recovery_options']))
        self.assertTrue(any(f'parent `{ROOT_RUN}`' in opt and 'rerun the original' in opt
                            for opt in triaged_bad['recovery_options']))

        triaged_ok = rw.inspect_run(
            SWITCH_CHILD_RUN,
            archon_fn=self._fake_archon(runs),
            logs_fn=self._ok_logs(),
        )
        self.assertEqual(triaged_ok['notification_kind'], 'running')
        self.assertTrue(triaged_ok['technical_details']['provider_switch']['routing_verified'])
        self.assertNotIn('routing_mismatch', triaged_ok['technical_details']['provider_switch'])

    def test_non_completed_jsonl_lifecycle_statuses_never_verify_routing(self):
        expected = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        for lc_status in ('cancelled', 'abandoned', 'skipped', 'paused', 'waiting', 'pending', 'queued', 'timed_out'):
            row = json.dumps({
                'type': 'node_event',
                'execution': {
                    'node': {'id': 'modules.implement'},
                    'binding': dict(expected),
                    'lifecycle': {'status': lc_status},
                },
            }) + '\n'
            events = prout.extract_provider_events_from_logs(row)
            self.assertEqual(len(events), 1)
            self.assertFalse(events[0]['ok'], f'lifecycle={lc_status} must not be ok')
            summary = prout.summarize_route_events(events, expected)
            self.assertFalse(summary['verified'], f'lifecycle={lc_status} must not verify')
        for rtype in ('node_cancelled', 'node_skipped', 'node_paused', 'workflow_start'):
            row = json.dumps({'type': rtype, **expected, 'ok': True}) + '\n'
            events = prout.extract_provider_events_from_logs(row)
            self.assertFalse(events[0]['ok'], f'type={rtype} must not be ok')
            self.assertFalse(prout.summarize_route_events(events, expected)['verified'])

    def test_failed_dispatch_unrelated_uuid_is_never_identified_or_cancelled(self):
        # 1. parse_run_id_from_output returns None immediately when JSON payload has ok=False
        other_uuid = '99999999-9999-4999-8999-999999999999'
        err_json = json.dumps({'ok': False, 'error': f'checkout held by runId: {other_uuid}'})
        self.assertIsNone(prout.parse_run_id_from_output(err_json, f'/logs/{other_uuid}.jsonl'))

        # 2. Non-JSON error citing an unrelated active run's UUID must NOT match switch_id or cancel that run
        env_root = self._init_parent_module()
        with patch.dict(os.environ, env_root):
            d.select()
        unrelated_art = self.archon_root / 'artifacts' / 'runs' / other_uuid
        unrelated_art.mkdir(parents=True, exist_ok=True)
        runs = {
            ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                status='failed', first_node='modules.implement', error='insufficient_quota',
            ),
            other_uuid: self._archon_run(
                other_uuid, artifacts=unrelated_art, home=self.parent_home, status='running',
                ai_configuration={'assistant': 'pi', 'assistants': {'pi': {'model': 'openai/gpt-6.3-astra', 'effort': 'medium'}}},
            ),
        }
        ctx, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        cancelled = []

        def _fail_with_other_uuid(cmd, **kw):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0, stdout='ok', stderr='')
            if cmd[:3] == ['archon', 'workflow', 'run']:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=f'Error: branch locked by runId: {other_uuid}\n', stderr='',
                )
            if cmd[:3] in (['archon', 'workflow', 'cancel'], ['archon', 'workflow', 'abandon']):
                cancelled.append(cmd[3])
                return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')
            raise AssertionError(cmd)

        args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', ctx['token'], '--reason', 'failed dispatch unrelated uuid',
        ])
        with self.assertRaisesRegex(ValueError, 'failed to start or locate a child Archon run'):
            ps.execute_switch(
                d, args,
                archon_fn=self._fake_archon(runs),
                run_fn=_fail_with_other_uuid,
                adapter_inspector=_agy_ready_adapter,
            )
        self.assertEqual(cancelled, [])
        self.assertEqual(runs[other_uuid]['status'], 'running')
        # 3. Direct verify_switch_routing rejects mismatched switch_id before ever cancelling
        with self.assertRaisesRegex(ValueError, 'does not match switch'):
            prout.verify_switch_routing(
                other_uuid, {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
                archon_fn=self._fake_archon(runs), run_fn=_fail_with_other_uuid,
                switch_id='a' * 24, parent_run_id=ROOT_RUN,
            )
        self.assertEqual(cancelled, [])


if __name__ == '__main__':
    unittest.main()
