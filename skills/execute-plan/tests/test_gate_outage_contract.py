"""Parameterized Git/IO outage contract tests across all 4 verification gates in stage_gates.py."""
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from verification_fixture import (
    VerificationEvidenceBase,
    make_entry,
    make_fix_receipt,
    make_impl_receipt,
)

import execute_plan as d  # noqa: E402
import stage_blockers as sb  # noqa: E402
import stage_diagnostics as sd  # noqa: E402
import stage_gates as stg  # noqa: E402
import verification_evidence as ve  # noqa: E402


class GateOutageContractTests(VerificationEvidenceBase):
    def _make_config(self):
        return (
            'template = "compound-engineering"\n\n'
            '[simplify]\nenabled = true\nmin_lines = 1\n\n'
            '[[verify]]\npaths = ["*.py"]\nrun = ["true"]\n'
        )

    def test_impl_and_reconcile_and_simplify_gate_outage_boundaries(self):
        self._start_module(config_text=self._make_config())
        Path('app.py').write_text('val = 1\n', encoding='utf-8')
        Path('test_app.py').write_text('import app\nassert app.val == 1\n', encoding='utf-8')
        d.git('add', 'app.py', 'test_app.py')
        d.git('commit', '-qm', 'impl U1')
        impl_rcpt = make_impl_receipt(
            skills=['impl 1.0'],
            evidence=[make_entry('U1', added=['test_app.py'], commands=(('python3 test_app.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_app.py'], settled_decision_conflicts=[]),
        )

        # 1. run_impl_verified outage matrix: OSError, CalledProcessError, EvidenceInspectionError
        # V2R30-1: pre-bind outage -> resume_from='modules.implement' (NOT 'modules.impl_verified'),
        # post-bind clean outage -> 'modules.impl_verified', dirty outage -> 'modules.implement',
        # observe_git_state outage -> 'unknown_state'; all match stage_status and prepare_stage_resume!
        for target_mod, attr, exc, pre_bind in (
            (stg, '_restore_merged_handoff', OSError('fs glitch'), True),
            (ve, 'validate_complete', ve.EvidenceInspectionError('git blob unreadable'), False),
            (d, 'protected', subprocess.CalledProcessError(128, ['git', 'ls-files']), False),
        ):
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
            with patch.object(target_mod, attr, side_effect=exc):
                with self.assertRaises(ValueError):
                    d.impl_verified(impl_rcpt)
            blk = d.load('stage-blocker')
            self.assertEqual(blk['category'], 'environment_unavailable', f'failed for {attr}: {blk}')
            expected_rf = 'modules.implement' if pre_bind else 'modules.impl_verified'
            self.assertEqual(blk['resume_from'], expected_rf, f'wrong resume_from for {attr}: {blk}')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], expected_rf)
            if pre_bind:
                with self.assertRaisesRegex(ValueError, 'requires a saved complete receipt'):
                    sd.prepare_stage_resume(d, resume_from='modules.impl_verified')
                self.assertEqual(sd.prepare_stage_resume(d, resume_from=expected_rf)['resume_from'], expected_rf)
                d.file_for('stage-resume').unlink(missing_ok=True)
        # V2R30-1: dirty checkout outage before _check_module_commit -> modules.implement (not modules.impl_verified)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.file_for('impl-handoff').unlink(missing_ok=True)
        dirty_tmp = Path('dirty_outage_tmp.txt')
        dirty_tmp.write_text('wip\n', encoding='utf-8')
        try:
            with patch.object(stg.sg, 'resolve_coverage', side_effect=ve.EvidenceInspectionError('git down')):
                with self.assertRaises(ValueError):
                    d.impl_verified(impl_rcpt)
            blk_dirty = d.load('stage-blocker')
            self.assertEqual(blk_dirty['category'], 'environment_unavailable')
            self.assertEqual(blk_dirty['resume_from'], 'modules.implement')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        finally:
            dirty_tmp.unlink(missing_ok=True)
        # V2R31-4: post-bind outage in run_impl_verified at HEAD == base (commits_ahead == 0) MUST route to
        # modules.implement (NOT illegal modules.impl_verified), and at non-ancestor HEAD MUST route to unknown_state!
        saved_impl_head = d.head()
        mod_base = d.load('scope')['base']
        d.git('reset', '--hard', '-q', mod_base)
        try:
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
            with patch.object(stg.sg, 'resolve_coverage', side_effect=ve.EvidenceInspectionError('git down at base')):
                with self.assertRaises(ValueError):
                    d.impl_verified(impl_rcpt)
            blk_zero = d.load('stage-blocker')
            self.assertEqual(blk_zero['category'], 'environment_unavailable')
            self.assertEqual(blk_zero['resume_from'], 'modules.implement')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
            self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.implement')
            d.file_for('stage-resume').unlink(missing_ok=True)
            # V2R33-5 (AN-V2R33-2): drop_handoff=True on modules.impl_verified (empty impl AND verification-mutated tree)
            # MUST NOT recommend impossible `resume-stage --from modules.impl_verified`, while clean verify failure DOES!
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
            with self.assertRaisesRegex(ValueError, 'empty implementation'):
                d.impl_verified(impl_rcpt)
            blk_empty = d.load('stage-blocker')
            self.assertFalse(d.file_for('impl-handoff').exists())
            self.assertIn('resume-stage --from implement', blk_empty['unblock_condition'])
            self.assertNotIn('--from modules.impl_verified', blk_empty['unblock_condition'])
            # Non-ancestor HEAD (commits_ahead is None, base_is_ancestor is False) -> unknown_state!
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
            cur_branch = d.git('branch', '--show-current')
            d.git('checkout', '--orphan', 'orphan-v2r31', '-q')
            Path('orphan.txt').write_text('x\n', encoding='utf-8')
            d.git('add', 'orphan.txt')
            d.git('commit', '-qm', 'orphan commit')
            orphan_sha = d.head()
            d.git('checkout', '-B', cur_branch, orphan_sha, '-q')
            d.git('branch', '-D', 'orphan-v2r31')
            with patch.object(stg.sg, 'resolve_coverage', side_effect=ve.EvidenceInspectionError('git down off-base')):
                with self.assertRaises(ValueError):
                    d.impl_verified(impl_rcpt)
            blk_off = d.load('stage-blocker')
            self.assertEqual(blk_off['category'], 'environment_unavailable')
            self.assertEqual(blk_off['resume_from'], 'unknown_state')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
            # V2R32-4: non-ancestor HEAD MUST also classify as unknown_state when agent is None (no impl-handoff)
            # AND when impl-reconcile + stage-resume(target='implement') exist!
            d.file_for('impl-handoff').unlink(missing_ok=True)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            self.assertEqual(sb.determine_resume_from(d, 'modules.implement', sb.observe_git_state(d)), 'unknown_state')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
            d.store('impl-reconcile', {
                'scope': 'U1', 'base': mod_base, 'prior_head': saved_impl_head, 'writer_start': saved_impl_head,
                'prior_receipt': impl_rcpt, 'prior_handoff': impl_rcpt['handoff'],
            })
            d.store('stage-resume', {'target': 'implement', 'module': 'U1', 'base': mod_base, 'head': orphan_sha})
            self.assertEqual(sb.determine_resume_from(d, 'modules.impl_reconcile', sb.observe_git_state(d)), 'unknown_state')
            d.file_for('impl-reconcile').unlink(missing_ok=True)
            d.file_for('stage-resume').unlink(missing_ok=True)
        finally:
            d.git('reset', '--hard', '-q', saved_impl_head)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
            d.file_for('stage-resume').unlink(missing_ok=True)

        # V2R33-5, V2R34-1, V2R34-5 & V2R34-6: gate_retryable + drop_handoff + bound-pending-receipt parity!
        # 1) Pre-bind _work_receipt (not_published=False) and CLI record-stage-failure without bound impl-handoff on clean
        #    commits_ahead >= 1 MUST NOT emit impossible `--from modules.impl_verified`!
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.file_for('impl-handoff').unlink(missing_ok=True)
        with self.assertRaisesRegex(ValueError, 'not_published=false'):
            d.impl_verified({**impl_rcpt, 'not_published': False})
        blk_np = d.load('stage-blocker')
        self.assertEqual(blk_np['category'], 'verification_failed')
        self.assertFalse(d.file_for('impl-handoff').exists())
        self.assertNotIn('--from modules.impl_verified', blk_np['unblock_condition'])
        d.file_for('stage-blocker').unlink(missing_ok=True)
        sd.record_stage_failure_cli(
            d, ['modules.impl_verified', '--module', 'U1', '--category', 'verification_failed', '--reason', 'manual fail'],
        )
        self.assertNotIn('--from modules.impl_verified', d.load('stage-blocker')['unblock_condition'])
        d.file_for('stage-blocker').unlink(missing_ok=True)
        # 2) Clean commits_ahead >= 1 + drop_handoff=True (d.verify creates a clean extra commit):
        #    blocker['resume_from'] MUST equal post-unlink stage_status ('modules.implement') AND omit `--from modules.impl_verified`!
        def _commit_verify(*_args, **_kwargs):
            d.git('commit', '--allow-empty', '-qm', 'verify side-effect commit')
            return ['true']
        try:
            with patch.object(d, 'verify', side_effect=_commit_verify):
                with self.assertRaisesRegex(ValueError, 'verification changed the implementation'):
                    d.impl_verified(impl_rcpt)
            blk_cv = d.load('stage-blocker')
            self.assertFalse(d.file_for('impl-handoff').exists())
            self.assertIs(blk_cv['observed_git']['dirty'], False)
            self.assertGreaterEqual(blk_cv['observed_git']['commits_ahead'], 1)
            self.assertEqual(blk_cv['resume_from'], 'modules.implement')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
            self.assertIn('resume-stage --from implement', blk_cv['unblock_condition'])
            self.assertNotIn('--from modules.impl_verified', blk_cv['unblock_condition'])
        finally:
            d.git('reset', '--hard', '-q', saved_impl_head)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
        # 3) Unit check: gate_retryable=True with dirty=True omits `--from modules.impl_verified`!
        self.assertNotIn(
            '--from modules.impl_verified',
            sb.default_unblock_condition(
                'verification_failed', {'dirty': True, 'protected_paths': [], 'commits_ahead': 1},
                stage='modules.impl_verified', resume_from='modules.implement', gate_retryable=True,
            ),
        )
        # 4) Dirty verification-mutated tree (drop_handoff=True) omits `--from modules.impl_verified`!
        def _dirty_verify(*_args, **_kwargs):
            Path('verify_side_effect.tmp').write_text('dirty\n', encoding='utf-8')
            return ['true']
        try:
            with patch.object(d, 'verify', side_effect=_dirty_verify):
                with self.assertRaisesRegex(ValueError, 'verification changed the implementation'):
                    d.impl_verified(impl_rcpt)
            blk_mut = d.load('stage-blocker')
            self.assertFalse(d.file_for('impl-handoff').exists())
            self.assertIn('resume-stage --from implement', blk_mut['unblock_condition'])
            self.assertNotIn('--from modules.impl_verified', blk_mut['unblock_condition'])
        finally:
            Path('verify_side_effect.tmp').unlink(missing_ok=True)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('impl-handoff').unlink(missing_ok=True)
        # 5) Positive control: clean verify command failure (drop_handoff=False, bound impl-handoff, commits_ahead >= 1) retains `--from modules.impl_verified`!
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])):
            with self.assertRaises(ValueError):
                d.impl_verified(impl_rcpt)
        blk_vf_ok = d.load('stage-blocker')
        self.assertTrue(d.file_for('impl-handoff').exists())
        self.assertIn('resume-stage --from modules.impl_verified', blk_vf_ok['unblock_condition'])
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.file_for('impl-handoff').unlink(missing_ok=True)

        # V2R30-1: observe_git_state failure during _inspection_blocked -> resume_from='unknown_state'
        d.file_for('stage-blocker').unlink(missing_ok=True)
        with patch.object(ve, 'validate_complete', side_effect=ve.EvidenceInspectionError('git down')), \
                patch.object(sb, 'observe_git_state', side_effect=OSError('git binary vanished')):
            with self.assertRaises(ValueError):
                d.impl_verified(impl_rcpt)
        self.assertEqual(d.load('stage-blocker')['resume_from'], 'unknown_state')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.file_for('impl-handoff').unlink(missing_ok=True)

        # Route to impl-reconcile by submitting receipt without verification_evidence.
        weak_rcpt = make_impl_receipt(
            skills=['impl 1.0'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )
        self.assertEqual(d.impl_verified(weak_rcpt), 'reconcile')
        # V2R19-10 (T-2): Post-boundary replay cleanup OSError in run_impl_verified(reconcile) MUST NOT create a blocker.
        with patch.object(sb, 'clear_active_blocker', side_effect=OSError('replay cleanup boom')):
            with self.assertRaisesRegex(OSError, 'replay cleanup boom'):
                d.impl_verified(weak_rcpt)
        self.assertFalse(d.file_for('stage-blocker').exists())
        saved_ir = d.load('impl-reconcile')
        Path('test_app_extra.py').write_text('import app\nassert app.val == 1\n', encoding='utf-8')
        d.git('add', 'test_app_extra.py')
        d.git('commit', '-qm', 'add missing test')
        rec_rcpt = make_impl_receipt(
            skills=['rec 1.0'],
            evidence=[make_entry('U1', added=['test_app_extra.py'], commands=(('python3 test_app_extra.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_app_extra.py'], settled_decision_conflicts=[]),
        )

        # 2. run_impl_reconcile_verified outage matrix (normal + recheck_stored read-only mode)
        for target_mod, attr, exc in (
            (sb, 'disallowed_reconcile_paths', ve.EvidenceInspectionError('diff down')),
            (sb, '_committed_writer_skills', subprocess.CalledProcessError(128, ['git', 'log'])),
            (sb, 'reconcile_surviving_skills', OSError('git gone')),
        ):
            d.file_for('stage-blocker').unlink(missing_ok=True)
            with patch.object(target_mod, attr, side_effect=exc):
                with self.assertRaises(ValueError):
                    d.impl_verified(rec_rcpt, reconcile=True)
            self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
            # recheck_stored=True MUST raise ValueError WITHOUT mutating stage-blocker.json!
            d.file_for('stage-blocker').unlink(missing_ok=True)
            with patch.object(target_mod, attr, side_effect=exc):
                with self.assertRaisesRegex(ValueError, 'stored receipt recheck'):
                    stg.run_impl_reconcile_verified(d, rec_rcpt, recheck_stored=True)
            self.assertFalse(d.file_for('stage-blocker').exists())

        # Complete reconcile and enter simplify stage.
        d.file_for('stage-blocker').unlink(missing_ok=True)
        # V2R19-10 (T-2): Post-boundary reconcile_ev_exc isolation in run_impl_reconcile_verified.
        weak_rec_rcpt = make_impl_receipt(
            skills=['rec 1.0'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )
        d.store('impl-reconcile', saved_ir)
        orig_store = d.store
        def _fail_reconcile_store(key, value):
            if key == 'impl-reconcile' and isinstance(value, dict) and 'pending_receipt' not in value:
                raise OSError('disk full on impl-reconcile')
            return orig_store(key, value)
        with patch.object(d, 'store', side_effect=_fail_reconcile_store):
            with self.assertRaisesRegex(OSError, 'disk full on impl-reconcile'):
                d.impl_verified(weak_rec_rcpt, reconcile=True)
        blk_ev = d.load('stage-blocker')
        self.assertEqual(blk_ev['category'], 'missing_input')
        self.assertTrue(blk_ev.get('evidence_only_recovery'))

        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('impl-reconcile', saved_ir)
        with patch.object(sb, '_write_evidence_file', side_effect=[OSError('ev write failed'), None]):
            with self.assertRaises(sb.BlockerPersistenceError):
                d.impl_verified(weak_rec_rcpt, reconcile=True)
        blk_bp = d.load('stage-blocker')
        self.assertEqual(blk_bp['category'], 'missing_input')
        self.assertTrue(blk_bp.get('evidence_only_recovery'))

        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('impl-reconcile', saved_ir)
        # V2R20-7 & V2R21-3: Untrusted impl_reconcile worker claiming ce-simplify-code MUST NOT advance
        # simplified_through from None (or partial c1) to HEAD!
        forged_rec_rcpt = {
            **rec_rcpt,
            'skills': ['rec 1.0', 'ce-simplify-code 1.0'],
            'handoff': {**rec_rcpt['handoff'], 'simplified_through': d.head()},
        }
        self.assertEqual(d.impl_verified(forged_rec_rcpt, reconcile=True), 'impl-verified')
        self.assertIsNone(d.load('impl-handoff')['simplified_through'])
        self.assertEqual(d.load('impl-handoff')['effective_base'], saved_ir['base'])
        # Paired positive control: valid prior_handoff['simplified_through'] (c1) is preserved, never advanced to HEAD.
        c1 = saved_ir['prior_head']
        prior_with_c1 = {**saved_ir['prior_handoff'], 'simplified_through': c1}
        merged_c1 = stg._reconcile_handoff(
            d, {**d.load('impl-handoff'), 'simplified_through': d.head()}, prior_with_c1, {'entries': []},
        )
        self.assertEqual(merged_c1['simplified_through'], c1)

        # Restore clean reconcile state and publish with non-forged rec_rcpt for replay cleanup OSError checks.
        for nm in ('impl-handoff', 'impl-verified', 'implemented', 'verification'):
            d.file_for(nm).unlink(missing_ok=True)
        d.store('impl-reconcile', saved_ir)
        self.assertEqual(d.impl_verified(rec_rcpt, reconcile=True), 'impl-verified')
        # Post-boundary replay cleanup OSError in run_impl_reconcile_verified and run_impl_verified(impl-verified).
        with patch.object(sb, 'clear_active_blocker', side_effect=OSError('replay reconcile boom')):
            with self.assertRaisesRegex(OSError, 'replay reconcile boom'):
                d.impl_verified(rec_rcpt, reconcile=True)
        self.assertFalse(d.file_for('stage-blocker').exists())
        with patch.object(sb, 'clear_active_blocker', side_effect=OSError('replay impl boom')):
            with self.assertRaisesRegex(OSError, 'replay impl boom'):
                d.impl_verified(rec_rcpt)
        self.assertFalse(d.file_for('stage-blocker').exists())

        self.assertEqual(d.simplify_route(), 'run')
        Path('app.py').write_text('val = 1  # clean\n', encoding='utf-8')
        d.git('add', 'app.py')
        d.git('commit', '-qm', 'simplify app')
        simp_rcpt = dict(
            status='complete', not_published=True, changed=True, mode_used='single-pass',
            summary='simplified', skills=['ce-simplify-code 1.0'], blocker=None,
        )

        # V2R20-4: Missing simplify-screen.json inside _gate_outage_boundary MUST record unknown_state (not environment_unavailable)!
        saved_screen = d.load('simplify-screen')
        d.file_for('simplify-screen').unlink()
        d.file_for('stage-blocker').unlink(missing_ok=True)
        with self.assertRaisesRegex(ValueError, 'missing or stale simplify-screen'):
            d.simplified(simp_rcpt)
        self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')
        d.store('simplify-screen', saved_screen)

        # 3. run_simplify_verified outage matrix (V2R30-1: persistent checkpoint outage -> unknown_state,
        # transient pre-bind outage -> modules.simplify, post-bind clean outage -> modules.simplify_verified)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('simplify-screen', saved_screen)
        with patch.object(d, 'require_impl_checkpoint', side_effect=subprocess.CalledProcessError(128, ['git', 'rev-parse'])):
            with self.assertRaises(ValueError):
                d.simplified(simp_rcpt)
        blk_s_pers = d.load('stage-blocker')
        self.assertEqual(blk_s_pers['category'], 'environment_unavailable')
        self.assertEqual(blk_s_pers['resume_from'], 'unknown_state')
        # Transient pre-bind outage (checkpoint readable on blocker recording, no pending_head bound yet) -> modules.simplify!
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('simplify-screen', saved_screen)
        real_req_ckpt = d.require_impl_checkpoint
        with patch.object(d, 'require_impl_checkpoint',
                          side_effect=[subprocess.CalledProcessError(128, ['git', 'rev-parse']), real_req_ckpt()]):
            with self.assertRaises(ValueError):
                d.simplified(simp_rcpt)
        blk_s_pre = d.load('stage-blocker')
        self.assertEqual(blk_s_pre['category'], 'environment_unavailable')
        self.assertEqual(blk_s_pre['resume_from'], 'modules.simplify')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
        with self.assertRaisesRegex(ValueError, 'requires a saved complete receipt'):
            sd.prepare_stage_resume(d, resume_from='modules.simplify_verified')
        self.assertEqual(sd.prepare_stage_resume(d, resume_from='modules.simplify')['resume_from'], 'modules.simplify')
        d.file_for('stage-resume').unlink(missing_ok=True)
        # Post-bind clean outages -> modules.simplify_verified!
        for target_mod, attr, exc in (
            (ve, 'regular_tree_paths', ve.EvidenceInspectionError('tree unreadable')),
            (d, 'git_paths', OSError('git missing')),
        ):
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)
            with patch.object(target_mod, attr, side_effect=exc):
                with self.assertRaises(ValueError):
                    d.simplified(simp_rcpt)
            blk_s = d.load('stage-blocker')
            self.assertEqual(blk_s['category'], 'environment_unavailable')
            self.assertEqual(blk_s['resume_from'], 'modules.simplify_verified', f'wrong simplify resume_from for {attr}: {blk_s}')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify_verified')

        # V2R35-1 (P1 C4) & T-V2R35-1: modules.simplify_verified drop_handoff=True MUST drop simplify-screen.json
        # and avoid deadlocking recovery in unknown_state, while unbound vs bound verification_failed retryability holds.
        saved_simp_head = d.head()
        saved_impl_ckpt_head = saved_screen['impl_head']
        # a) Unbound record-stage-failure on modules.simplify_verified MUST omit `--from modules.simplify_verified`
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('simplify-screen', saved_screen)
        sd.record_stage_failure_cli(
            d, ['modules.simplify_verified', '--module', 'U1', '--category', 'verification_failed', '--reason', 'manual fail'],
        )
        self.assertNotIn('--from modules.simplify_verified', d.load('stage-blocker')['unblock_condition'])
        # b) Clean post-bind d.verify CalledProcessError keeps simplify-screen and retains `--from modules.simplify_verified`
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('simplify-screen', saved_screen)
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])):
            with self.assertRaises(ValueError):
                d.simplified(simp_rcpt)
        blk_s_vf = d.load('stage-blocker')
        self.assertTrue(d.file_for('simplify-screen').exists())
        self.assertIn('resume-stage --from modules.simplify_verified', blk_s_vf['unblock_condition'])
        # c) _commit_verify side-effect commit (drop_handoff=True) MUST drop simplify-screen, record modules.simplify,
        #    omit `--from modules.simplify_verified`, and allow resume-stage --from simplify (even after reset to impl_head)!
        try:
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)
            with patch.object(d, 'verify', side_effect=_commit_verify):
                with self.assertRaisesRegex(ValueError, 'verification changed the implementation'):
                    d.simplified(simp_rcpt)
            blk_s_cv = d.load('stage-blocker')
            self.assertFalse(d.file_for('simplify-screen').exists())
            self.assertEqual(blk_s_cv['resume_from'], 'modules.simplify')
            self.assertNotIn('--from modules.simplify_verified', blk_s_cv['unblock_condition'])
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
            self.assertEqual(sd.prepare_stage_resume(d, resume_from='simplify')['resume_from'], 'modules.simplify')
            d.file_for('stage-resume').unlink(missing_ok=True)
            d.git('reset', '--hard', '-q', saved_impl_ckpt_head)
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
            self.assertEqual(sd.prepare_stage_resume(d, resume_from='simplify')['resume_from'], 'modules.simplify')
            self.assertEqual(d.simplify_route(), 'run')
        finally:
            d.git('reset', '--hard', '-q', saved_simp_head)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('stage-resume').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)
        # d) Dirty worktree during modules.simplify_verified (drop_handoff=True): committing dirty work before
        #    resume-stage --from simplify MUST NOT deadlock in unknown_state!
        try:
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)
            Path('app.py').write_text('val = 1  # dirty during simplify\n', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'must commit its work and return a clean tree'):
                d.simplified(simp_rcpt)
            self.assertFalse(d.file_for('simplify-screen').exists())
            d.git('add', 'app.py')
            d.git('commit', '-qm', 'commit dirty simplify work')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
            self.assertEqual(sd.prepare_stage_resume(d, resume_from='simplify')['resume_from'], 'modules.simplify')
        finally:
            d.git('reset', '--hard', '-q', saved_simp_head)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('stage-resume').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)
        # e) Protected path committed during simplify: require_impl_checkpoint rejects before binding pending_head,
        #    so reverting the protected commit before resume-stage --from simplify recovers cleanly without unknown_state!
        try:
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)
            plan_path = Path(d.load('scope')['plan'])
            orig_plan = plan_path.read_text(encoding='utf-8')
            plan_path.write_text(orig_plan + '\n<!-- simplify unauthorized edit -->\n', encoding='utf-8')
            d.git('add', str(plan_path))
            d.git('commit', '-qm', 'unauthorized plan touch in simplify')
            with self.assertRaisesRegex(ValueError, 'protected paths changed since implementation'):
                d.simplified(simp_rcpt)
            self.assertTrue(sb.PENDING_INPUT.isdisjoint(d.load('simplify-screen')))
            d.git('reset', '--hard', '-q', saved_simp_head)
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
            self.assertEqual(sd.prepare_stage_resume(d, resume_from='simplify')['resume_from'], 'modules.simplify')
        finally:
            d.git('reset', '--hard', '-q', saved_simp_head)
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.file_for('stage-resume').unlink(missing_ok=True)
            d.store('simplify-screen', saved_screen)

        # Complete simplify and assert post-boundary replay cleanup OSError creates NO blocker.
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.simplified(simp_rcpt)
        # V2R20-4 (replay): Missing simplify.json during replay MUST record unknown_state (not environment_unavailable)!
        saved_simp = d.load('simplify')
        d.file_for('simplify').unlink()
        with self.assertRaisesRegex(ValueError, 'cannot replace an existing verification or simplify outcome'):
            d.simplified(simp_rcpt)
        self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')
        d.store('simplify', saved_simp)
        d.file_for('stage-blocker').unlink(missing_ok=True)

        with patch.object(sb, 'clear_active_blocker', side_effect=OSError('replay simplify boom')):
            with self.assertRaisesRegex(OSError, 'replay simplify boom'):
                d.simplified(simp_rcpt)
        self.assertFalse(d.file_for('stage-blocker').exists())

        # V2R20-2 (site 1): Post-publish impl-handoff unlink OSError inside _check_module_commit MUST raise BlockerPersistenceError!
        d.file_for('impl-verified').unlink()
        d.file_for('verified').unlink()
        d.file_for('impl-handoff').unlink(missing_ok=True)
        orig_plan_impl = self.plan.read_text(encoding='utf-8')
        self.plan.write_text(orig_plan_impl + '\n# bad\n', encoding='utf-8')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'touch plan')
        bad_impl_rcpt = make_impl_receipt(
            skills=['impl 1.0'],
            handoff=dict(simplified_through=None, proof_tests=['test_app.py'], settled_decision_conflicts=[]),
        )
        orig_unlink = Path.unlink
        def _deny_handoff_unlink(p, *args, **kwargs):
            if p.name == 'execute-plan-impl-handoff.json':
                raise PermissionError('unlink denied on impl-handoff')
            return orig_unlink(p, *args, **kwargs)
        try:
            with patch.object(Path, 'unlink', _deny_handoff_unlink):
                with self.assertRaises(sb.BlockerPersistenceError):
                    d.impl_verified(bad_impl_rcpt)
            self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')
        finally:
            d.git('reset', '--hard', 'HEAD~1')

    def test_check_fix_outage_boundary_locks_completed_dirty_candidates(self):
        self._start_module(config_text=self._make_config())
        Path('app.py').write_text('val = 1\n', encoding='utf-8')
        Path('test_app.py').write_text('import app\nassert app.val == 1\n', encoding='utf-8')
        d.git('add', 'app.py', 'test_app.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            evidence=[make_entry('U1', added=['test_app.py'], commands=(('python3 test_app.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_app.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'run')
        d.simplified(dict(
            status='complete', not_published=True, changed=False, mode_used='single-pass',
            summary='no-op', skills=['ce-simplify-code 1.0'], blocker=None,
        ))
        h0 = d.begin('code')
        report = {
            'coverage_complete': True, 'missing_tasks': [], 'prerequisites': [],
            'blockers': [], 'decisions': [], 'findings': ['fix val'], 'summary': 'fix val', 'skills': ['rev 1.0'],
        }
        self.assertEqual(d.review_action(h0, report), 'fix')
        Path('app.py').write_text('val = 2\n', encoding='utf-8')
        good_fix = make_fix_receipt(
            behavior_change=True,
            verification_evidence=[make_entry('U1', reused=['test_app.py'], commands=(('python3 test_app.py', 'ok'),))],
        )

        # Every outage site inside run_check_fix MUST convert to environment_unavailable AND lock the completed fix!
        for target_mod, attr, exc in (
            (sb, 'protected_paths_for', OSError('stat failed')),
            (d, '_matching_fix_receipt', subprocess.CalledProcessError(128, ['git', 'diff'])),
            (stg, 'check_fix_snapshot', ve.EvidenceInspectionError('snapshot unreadable')),
            (ve, 'validate_complete', ve.EvidenceInspectionError('tree unreadable')),
            (sb, 'worktree_digest', subprocess.CalledProcessError(128, ['git', 'status'])),
        ):
            d.file_for('stage-blocker').unlink(missing_ok=True)
            fr = {k: v for k, v in d.load('fix-receipt').items() if k not in ('non_test_snapshot', 'capture_digest')}
            d.store('fix-receipt', fr)
            with patch.object(target_mod, attr, side_effect=exc):
                with self.assertRaises(ValueError):
                    d.check_fix(h0, good_fix)
            blk = d.load('stage-blocker')
            self.assertEqual(blk['category'], 'environment_unavailable', f'failed for {attr}: {blk}')
            self.assertTrue(blk.get('evidence_only_recovery'), f'missing lock for {attr}: {blk}')
            fc = blk.get('fix_capture') or {}
            self.assertTrue(
                bool(fc.get('non_test_snapshot')) or bool(fc.get('capture_digest')),
                f'missing fix_capture for {attr}: {blk}',
            )

        # V2R18-9: Paired negative controls on _on_fix_outage locking predicate (complete=False+dirty, complete=True+clean).
        incomplete_fix = make_fix_receipt(complete=False, behavior_change=False, evidence='in progress', verification_evidence=[])
        d.file_for('stage-blocker').unlink(missing_ok=True)
        fr = {k: v for k, v in d.load('fix-receipt').items() if k not in ('non_test_snapshot', 'capture_digest')}
        d.store('fix-receipt', fr)
        with patch.object(stg, 'check_fix_snapshot', side_effect=ve.EvidenceInspectionError('snapshot down')):
            with self.assertRaises(ValueError):
                d.check_fix(h0, incomplete_fix)
        blk_inc = d.load('stage-blocker')
        self.assertEqual(blk_inc['category'], 'environment_unavailable')
        self.assertFalse(blk_inc.get('evidence_only_recovery'))
        self.assertFalse(blk_inc.get('fix_capture'))

        Path('app.py').write_text('val = 1\n', encoding='utf-8')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        with patch.object(stg, 'check_fix_snapshot', side_effect=ve.EvidenceInspectionError('snapshot down')):
            with self.assertRaises(ValueError):
                d.check_fix(h0, good_fix)
        blk_clean = d.load('stage-blocker')
        self.assertEqual(blk_clean['category'], 'environment_unavailable')
        self.assertFalse(blk_clean.get('evidence_only_recovery'))
        self.assertFalse(blk_clean.get('fix_capture'))

        # V2R18-1: Post-publish OSError in record_stage_blocker MUST NOT overwrite protected-path verification_failed
        # or freeze protected paths into non_test_snapshot!
        Path('app.py').write_text('val = 2\n', encoding='utf-8')
        orig_plan = self.plan.read_text(encoding='utf-8')
        self.plan.write_text(orig_plan + '\n# protected edit\n', encoding='utf-8')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        with patch.object(sb, '_write_evidence_file', side_effect=[OSError('disk full'), None]):
            with self.assertRaises(sb.BlockerPersistenceError):
                d.check_fix(h0, good_fix)
        blk_prot = d.load('stage-blocker')
        self.assertEqual(blk_prot['category'], 'verification_failed')
        self.assertFalse(blk_prot.get('evidence_only_recovery'))
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        self.plan.write_text(orig_plan, encoding='utf-8')

        # V2R19-10 (T-1a): Pre-publish OSError inside fail_fix after lock_forbidden=True (protected-path & split-index)
        # enters _on_fix_outage and MUST NOT lock protected paths or invalid split-index candidates!
        orig_store_fix = d.store
        for label, setup_fn, cleanup_fn in (
            (
                'protected_path',
                lambda: self.plan.write_text(orig_plan + '\n# protected edit\n', encoding='utf-8'),
                lambda: self.plan.write_text(orig_plan, encoding='utf-8'),
            ),
            (
                'split_index',
                lambda: (Path('app.py').write_text('val = 2\n', encoding='utf-8'), d.git('add', 'app.py'),
                         Path('app.py').write_text('val = 3\n', encoding='utf-8')),
                lambda: (d.git('reset', '-q', 'HEAD', '--', 'app.py'), Path('app.py').write_text('val = 2\n', encoding='utf-8')),
            ),
        ):
            d.file_for('stage-blocker').unlink(missing_ok=True)
            d.store('fix-receipt', fr)
            setup_fn()
            try:
                fired = {'n': 0}
                def _fail_first_blocker_store(key, value):
                    if key == 'stage-blocker' and fired['n'] == 0:
                        fired['n'] += 1
                        raise OSError('transient write fail')
                    return orig_store_fix(key, value)
                with patch.object(d, 'store', side_effect=_fail_first_blocker_store):
                    with self.assertRaises(ValueError):
                        d.check_fix(h0, good_fix)
                blk_lf = d.load('stage-blocker')
                self.assertEqual(blk_lf['category'], 'environment_unavailable', f'{label}: {blk_lf}')
                self.assertFalse(blk_lf.get('evidence_only_recovery'), f'{label} must stay unlocked: {blk_lf}')
                self.assertNotIn('non_test_snapshot', d.load('fix-receipt'), label)
            finally:
                cleanup_fn()

        # V2R19-2 (T-1b): BlockerPersistenceError in prepare_fix_candidate (split index) MUST propagate without
        # overwriting the durable unknown_state blocker or locking fix-receipt!
        Path('app.py').write_text('val = 2\n', encoding='utf-8')
        d.git('add', 'app.py')
        Path('app.py').write_text('val = 3\n', encoding='utf-8')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        try:
            with patch.object(sb, '_write_evidence_file', side_effect=[OSError('disk full'), None]):
                with self.assertRaises(sb.BlockerPersistenceError):
                    d.check_fix(h0, good_fix)
            blk_split = d.load('stage-blocker')
            self.assertEqual(blk_split['category'], 'unknown_state')
            self.assertFalse(blk_split.get('evidence_only_recovery'))
            self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        finally:
            d.git('reset', '-q', 'HEAD', '--', 'app.py')
            Path('app.py').write_text('val = 2\n', encoding='utf-8')

        # V2R19-3: Locked rework probe (complete=False, blocker=verification_failed) MUST propagate BlockerPersistenceError
        # and MUST NOT load stale/missing stage-blocker.json when verify_candidate fails before publishing a blocker!
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        with patch.object(ve, 'validate_complete', side_effect=ve.EvidenceInspectionError('lock it')):
            with self.assertRaises(ValueError):
                d.check_fix(h0, good_fix)
        locked_fr = d.load('fix-receipt')
        self.assertIn('non_test_snapshot', locked_fr)
        rework_probe_fix = make_fix_receipt(
            complete=False, behavior_change=False, evidence='tests failed', verification_evidence=[],
            blocker={'category': 'verification_failed', 'reason': 'pytest failed', 'questions': [], 'unblock_condition': 'fix test', 'retryable': False},
        )
        # (3A) Post-publish BlockerPersistenceError propagates cleanly out of _gate_outage_boundary.
        d.file_for('stage-blocker').unlink(missing_ok=True)
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])), \
             patch.object(sb, '_write_evidence_file', side_effect=[OSError('disk full'), None]):
            with self.assertRaises(sb.BlockerPersistenceError):
                d.check_fix(h0, rework_probe_fix)
        self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')

        # (3B) Pre-publish OSError in verify_candidate with stale prior stage-blocker MUST NOT report stale blocker!
        stale_blk = {
            'status': 'blocked', 'stage': 'modules.fix_code', 'module': 'U1', 'category': 'unknown_state',
            'reason': 'STALE_PRIOR_BLOCKER', 'observed_git': {'head': h0, 'dirty': True, 'commits_ahead': 0, 'changed_paths': [], 'protected_paths': []},
            'resume_from': 'modules.fix_code', 'unblock_condition': 'stale', 'decision_questions': [],
        }
        d.store('stage-blocker', stale_blk)
        fired_rw = {'n': 0}
        def _fail_first_rw_store(key, value):
            if key == 'stage-blocker' and fired_rw['n'] == 0:
                fired_rw['n'] += 1
                raise OSError('pre-publish disk glitch')
            return orig_store_fix(key, value)
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])), \
             patch.object(d, 'store', side_effect=_fail_first_rw_store):
            with self.assertRaises(ValueError) as rw_ctx:
                d.check_fix(h0, rework_probe_fix)
        self.assertNotIn('STALE_PRIOR_BLOCKER', str(rw_ctx.exception))
        self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')

        # V2R20-1: _capture_completed_fix MUST preserve existing capture_digest and missing_snapshot locks on outage re-entry!
        orig_digest = sb.worktree_digest(d)
        # (1A) capture_digest lock active: mutating app.py + pre-publish outage MUST NOT mint non_test_snapshot!
        d.store('fix-receipt', {**fr, 'capture_digest': orig_digest})
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'modules.fix_code', 'module': 'U1', 'category': 'environment_unavailable',
            'reason': 'prior outage', 'evidence_only_recovery': True,
            'observed_git': {'head': h0, 'dirty': True, 'commits_ahead': 0, 'changed_paths': ['app.py'], 'protected_paths': []},
            'resume_from': 'modules.fix_code', 'unblock_condition': 'restore', 'decision_questions': [],
        })
        Path('app.py').write_text('val = 999\n', encoding='utf-8')
        with patch.object(d, '_matching_fix_receipt', side_effect=OSError('transient disk error')):
            with self.assertRaises(ValueError):
                d.check_fix(h0, good_fix)
        fr_after_cd = d.load('fix-receipt')
        self.assertEqual(fr_after_cd.get('capture_digest'), orig_digest)
        self.assertNotIn('non_test_snapshot', fr_after_cd)
        # (1B) missing_snapshot lock active: pre-publish outage MUST NOT mint non_test_snapshot!
        d.store('fix-receipt', fr)
        with patch.object(d, '_matching_fix_receipt', side_effect=OSError('transient disk error')):
            with self.assertRaises(ValueError):
                d.check_fix(h0, good_fix)
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        self.assertTrue(sb.fix_lock_state(d, d.load('fix-receipt'))['missing_snapshot'])
        Path('app.py').write_text('val = 2\n', encoding='utf-8')

        # V2R20-3: Unlocked split-index + pre-candidate outage MUST persist unknown_state blocker (not escape uncaught ValueError)!
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        Path('app.py').write_text('val = 2\n', encoding='utf-8')
        d.git('add', 'app.py')
        Path('app.py').write_text('val = 3\n', encoding='utf-8')
        try:
            with patch.object(d, '_matching_fix_receipt', side_effect=OSError('git read error')):
                with self.assertRaises(ValueError):
                    d.check_fix(h0, good_fix)
            blk_si = d.load('stage-blocker')
            self.assertEqual(blk_si['category'], 'unknown_state')
            self.assertFalse(blk_si.get('evidence_only_recovery'))
            self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        finally:
            d.git('reset', '-q', 'HEAD', '--', 'app.py')
            Path('app.py').write_text('val = 2\n', encoding='utf-8')

        # V2R20-2 (sites 2 & 3): Post-publish fix-evidence unlink OSError inside record_failure and _prepare_candidate
        # MUST raise BlockerPersistenceError and preserve durable stage-blocker.json!
        orig_unlink_fix = Path.unlink
        # Site 2: record_failure L1071 after protected-path verification_failed
        self.plan.write_text(orig_plan + '\n# protected edit\n', encoding='utf-8')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        def _deny_fe_unlink(p, *args, **kwargs):
            if p.name == 'execute-plan-fix-evidence.json':
                raise PermissionError('unlink denied on fix-evidence')
            return orig_unlink_fix(p, *args, **kwargs)
        try:
            with patch.object(Path, 'unlink', _deny_fe_unlink):
                with self.assertRaises(sb.BlockerPersistenceError):
                    d.check_fix(h0, good_fix)
            self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')
        finally:
            self.plan.write_text(orig_plan, encoding='utf-8')

        # Site 3: _prepare_candidate except BaseException (2nd fix-evidence unlink fails after split-index unknown_state)
        Path('app.py').write_text('val = 2\n', encoding='utf-8')
        d.git('add', 'app.py')
        Path('app.py').write_text('val = 3\n', encoding='utf-8')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        fe_calls = {'n': 0}
        def _deny_second_fe_unlink(p, *args, **kwargs):
            if p.name == 'execute-plan-fix-evidence.json':
                fe_calls['n'] += 1
                if fe_calls['n'] == 2:
                    raise PermissionError('2nd unlink denied on fix-evidence')
            return orig_unlink_fix(p, *args, **kwargs)
        try:
            with patch.object(Path, 'unlink', _deny_second_fe_unlink):
                with self.assertRaises(sb.BlockerPersistenceError):
                    d.check_fix(h0, good_fix)
            self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')
        finally:
            d.git('reset', '-q', 'HEAD', '--', 'app.py')
            Path('app.py').write_text('val = 2\n', encoding='utf-8')

        # V2R18-2: Post-validation cleanup OSError in run_check_fix MUST NOT delete fix-evidence or re-lock fix-receipt!
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', fr)
        with patch.object(sb, 'clear_active_blocker', side_effect=OSError('history write failed')):
            with self.assertRaisesRegex(OSError, 'history write failed'):
                d.check_fix(h0, good_fix)
        self.assertTrue(d.file_for('fix-evidence').exists())
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))


if __name__ == '__main__':
    unittest.main()
