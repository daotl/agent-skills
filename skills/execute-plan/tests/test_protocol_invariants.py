"""Cross-entrypoint differential invariants, fault-point handoffs, and golden compatibility fixtures."""
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from unittest.mock import patch

from provider_switch_fixture import (
    ROOT_RUN,
    SECOND_CHILD_RUN,
    SWITCH_CHILD_RUN,
    ProviderSwitchTestBase,
    _agy_ready_adapter,
)
from verification_fixture import (
    VerificationEvidenceBase,
    context as vf_context,
    make_entry,
    make_fix_receipt,
    make_impl_receipt,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d  # noqa: E402
import provider_inspect as pi  # noqa: E402
import provider_switch as ps  # noqa: E402
import review_continuation as rc_cont  # noqa: E402
import run_watch as rw  # noqa: E402
import stage_blockers as sb  # noqa: E402
import stage_diagnostics as sd  # noqa: E402
import stage_gates as stg  # noqa: E402
import test_simplify_stage as simplify_fixture  # noqa: E402


class ProtocolDecisionDifferentialTests(ProviderSwitchTestBase):
    def _stopped_code_review(self, *, final=False):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        for unit in ('U1', 'U5,U2'):
            d.select()
            Path('feature.txt').write_text(unit + '\n')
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
            error='OpenAI quota exhausted while reviewing',
        )}
        return runs, reviewed

    def _preview(self, runs, run_id=ROOT_RUN, *, provider='agy', model='gemini-4-neon-high', effort='high'):
        return ps.inspect_switch(
            d, run_id, provider, model, effort, 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )[0]

    def test_quota_and_unanswered_decision_differential_across_entrypoints(self):
        runs, reviewed = self._stopped_code_review()
        ctx = d.load('scope')

        # Pure quota failure without any unanswered decision is NOT falsely rejected by switch.
        sd.record_stage_blocker(
            d, stage='modules.review_code.code_review', module=ctx['scope'],
            category='environment_unavailable', reason='OpenAI quota exhausted', base=ctx['base'],
        )
        pure_quota_state = sb.review_decision_state(d, ctx, reviewed)
        self.assertFalse(pure_quota_state['blocker_decision_pending'])
        self.assertFalse(pure_quota_state['recovery_decision_pending'])
        self.assertIsNotNone(self._preview(runs)['token'])

        # Co-occurring quota failure + unanswered human decision must be seen identically by all entrypoints.
        sd.record_stage_blocker(
            d, stage='modules.review_code.code_review', module=ctx['scope'],
            category='human_decision_required', reason='quota exhausted after product question',
            questions=['Keep legacy fallback?'], base=ctx['base'],
        )
        state = sb.review_decision_state(d, ctx, reviewed)
        self.assertTrue(state['blocker_decision_pending'])
        self.assertTrue(state['blocker_decision_matches_scene'])
        self.assertEqual(state['unanswered_questions'], ['Keep legacy fallback?'])

        status = sd.stage_status(d)
        self.assertEqual(status['active_blocker']['category'], 'human_decision_required')
        self.assertEqual(status['active_blocker']['decision_questions'], ['Keep legacy fallback?'])

        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self._preview(runs)
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            d.review_action(reviewed, self._report(findings=['fix bug']))
        self.assertFalse(d.file_for('fix-receipt').exists())
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            d.finish('code', reviewed, self._report())
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='review')

    def test_answered_review_decision_survives_double_provider_switch(self):
        runs, reviewed = self._stopped_code_review()
        sd.record_stage_failure_cli(d, ['modules.review_code.code_review', '--question', 'Keep v1 wire format?'])
        sd.prepare_stage_resume(d, resume_from='review', note='Keep v1 wire format for compatibility')

        # Switch #1: ROOT_RUN -> SWITCH_CHILD_RUN (agy / gemini-4-neon-high)
        _, result1, artifacts1, runtime1 = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        # Child #1 also hits quota before finishing review.
        runs[SWITCH_CHILD_RUN] = self._archon_run(
            SWITCH_CHILD_RUN, artifacts=artifacts1, home=runtime1,
            first_node='continued_module_review.code_review',
            error='quota exhausted on agy',
            switch=result1['switch_id'],
        )
        # Switch #2: SWITCH_CHILD_RUN -> SECOND_CHILD_RUN (agy / gemini-4-neon-high / medium)
        _, result2, artifacts2, runtime2 = self._exec_and_seed_switch(
            runs, SWITCH_CHILD_RUN, SECOND_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'medium',
        )
        with patch.dict(os.environ, ARTIFACTS_DIR=str(artifacts2), INPUTS_HOME=str(runtime2),
                        INPUTS_SWITCH=result2['switch_id']), patch.object(d, 'HOME', runtime2):
            self.assertEqual(d.begin('code'), reviewed)
            prompt = d.workflow_stage('code_review')
            self.assertIn('Keep v1 wire format?', prompt)
            self.assertIn('Keep v1 wire format for compatibility', prompt)
            self.assertEqual(d.review_action(reviewed, d.review_receipt('code', reviewed, self._report())), 'clean')
            self.assertFalse(d.file_for('stage-resume').exists())

    def test_interrupted_findings_handoff_and_wrong_scope_head_rejection(self):
        runs, reviewed = self._stopped_code_review()
        ctx = d.load('scope')
        sd.record_stage_failure_cli(d, ['modules.review_code.code_review', '--question', 'Keep strict parser?'])
        sd.prepare_stage_resume(d, resume_from='review', note='Keep strict parser')
        resume_before = d.load('stage-resume')

        # Simulate crash between storing fix-receipt and unlinking code_review stage-resume.
        d.store('fix-receipt', {'scope': ctx['scope'], 'base': ctx['base'], 'sha': reviewed,
                                'report': self._report(findings=['fix parser'])})
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.fix_code')
        _, state = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertIsNone(state['stage_resume'])  # code_review resume must not leak into fix_code

        # Explicit resume-stage --from review clears unlocked fix-receipt and keeps the review answer.
        sd.prepare_stage_resume(d, resume_from='review')
        self.assertFalse(d.file_for('fix-receipt').exists())
        self.assertEqual(d.load('stage-resume')['note'], 'Keep strict parser')

        # Wrong HEAD or wrong scope cannot inherit the review decision in any entrypoint.
        d.store('stage-resume', {**resume_before, 'head': ctx['base']})
        self.assertTrue(sb.review_decision_state(d, ctx, reviewed)['stale_review_instructions'])
        with self.assertRaisesRegex(ValueError, 'original review scope and HEAD'):
            sd.prepare_stage_resume(d, resume_from='review')
        with self.assertRaisesRegex(ValueError, 'original review scope and HEAD'):
            self._preview(runs)
        with self.assertRaisesRegex(ValueError, 'original review scope and HEAD'):
            d.workflow_stage('code_review')

        d.store('stage-resume', {**resume_before, 'module': 'U5,U2'})
        self.assertTrue(sb.review_decision_state(d, ctx, reviewed)['stale_review_instructions'])
        with self.assertRaisesRegex(ValueError, 'original review scope and HEAD'):
            sd.prepare_stage_resume(d, resume_from='review')
        with self.assertRaisesRegex(ValueError, 'original review scope and HEAD'):
            self._preview(runs)


class ProtocolGitlinkDifferentialTests(ProviderSwitchTestBase):
    def test_gitlink_changed_vs_dirty_nested_worktree_across_entrypoints(self):
        sub_origin = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'subrepo'
        sub_origin.mkdir()
        subprocess.run(['git', 'init', '-qb', 'main'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=sub_origin, check=True)
        (sub_origin / 'lib.txt').write_text('v1\n')
        subprocess.run(['git', 'add', 'lib.txt'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'commit', '-qm', 'sub v1'], cwd=sub_origin, check=True)

        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        d.select()
        subprocess.run(
            ['git', '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(sub_origin), 'vendor/sub'],
            check=True,
        )
        d.git('commit', '-qm', 'add submodule baseline')
        # Set base to include the submodule baseline, then commit regular work so module is non-empty.
        Path('app.py').write_text('VAL = 1\n')
        d.git('add', 'app.py')
        d.git('commit', '-qm', 'implement app')
        # Re-anchor scope base after submodule add so submodule pointer is unchanged between base and HEAD.
        sub_base = d.git('rev-parse', 'HEAD~1')
        ctx = d.load('scope')
        ctx['base'] = sub_base
        d.store('scope', ctx)
        d.git('config', 'diff.ignoreSubmodules', 'all')

        # 1. Dirty nested submodule worktree with UNCHANGED committed gitlink pointer:
        #    uncommitted nested content must NEVER appear as committed changes or in review patches.
        (Path('vendor/sub') / 'lib.txt').write_text('uncommitted dirty change\n')
        self.assertNotIn('vendor/sub', d.cumulative())
        self.assertNotIn('vendor/sub', sd.observe_git_state(d, base=sub_base)['committed_paths'])
        patch_before = d.review_patch(sub_base, d.head(), write=True)
        self.assertEqual(pi.compute_authoritative_patch_digest(d, sub_base, d.head()), patch_before)
        self.assertNotIn('vendor/sub', d.review_patch_path().read_text(errors='replace'))

        # 2. Advance committed gitlink pointer under diff.ignoreSubmodules=all:
        #    must appear identically in cumulative, observe_git_state, review_patch, and switch patch digest.
        subprocess.run(['git', 'add', 'lib.txt'], cwd='vendor/sub', check=True)
        subprocess.run(['git', 'commit', '-qm', 'sub v2'], cwd='vendor/sub', check=True)
        d.git('add', 'vendor/sub')
        d.git('commit', '-qm', 'bump vendor/sub gitlink')
        head = d.head()

        self.assertIn('vendor/sub', d.cumulative())
        self.assertIn('vendor/sub', sd.observe_git_state(d, base=sub_base)['committed_paths'])
        patch_after = d.review_patch(sub_base, head, write=True)
        self.assertNotEqual(patch_after, patch_before)
        self.assertEqual(pi.compute_authoritative_patch_digest(d, sub_base, head), patch_after)
        self.assertIn('vendor/sub', d.review_patch_path().read_text(errors='replace'))


class ProtocolModernLegacyGoldenTests(ProviderSwitchTestBase):
    def _modern_module_applied_simplify_and_fix(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        ctx = d.select()
        Path('app.py').write_text('def val():\n    return 1\n')
        Path('test_app.py').write_text('from app import val\nassert val() == 1\n')
        d.git('add', 'app.py', 'test_app.py')
        d.git('commit', '-qm', 'implement U1')
        impl_head = d.head()
        impl_receipt = make_impl_receipt(
            evidence=[make_entry(target='U1', added=['test_app.py'], commands=(('python3 test_app.py', 'ok'),))],
            skills=['ce-work 1.0'],
            handoff=dict(simplified_through=None, proof_tests=['test_app.py'],
                         settled_decision_conflicts=[dict(decision='api', evidence='checked', routing='proceeded-and-flagged')]),
        )
        self.assertEqual(d.impl_verified(impl_receipt), 'impl-verified')
        d.store('simplify-screen', dict(scope=ctx['scope'], base=ctx['base'], impl_head=impl_head,
                                        action='run', reason='risk', effective_base=ctx['base'], size_cutoff=50))
        Path('app.py').write_text('def val():\n    return 1 + 0\n')
        d.git('add', 'app.py')
        d.git('commit', '-qm', 'simplify U1')
        simplify_head = d.head()
        self.assertNotEqual(simplify_head, impl_head)
        self.assertEqual(d.simplified(dict(
            status='complete', not_published=True, changed=True, mode_used='single-pass',
            summary='simplified', skills=['ce-simplify-code 1.0'], blocker=None,
        )), 'verified')

        # Code review round 1 finds an issue -> fix advances HEAD to H3 (!= simplify_head != impl_head).
        reviewed1 = d.begin('code')
        report1 = self._report(findings=['return literal 1'])
        self.assertEqual(d.review_action(reviewed1, report1), 'fix')
        Path('app.py').write_text('def val():\n    return 1\n')
        Path('test_app.py').write_text('from app import val\nassert val() == 1\nassert isinstance(val(), int)\n')
        fix_receipt = make_fix_receipt(
            evidence='restored literal 1',
            verification_evidence=[make_entry(target='U1', added=['test_app.py'], commands=(('python3 test_app.py', 'ok'),))],
        )
        d.check_fix(reviewed1, fix_receipt)
        self.assertEqual(d.finish('code', reviewed1, report1, 'restored literal 1'), 'again')
        fix_head = d.head()
        self.assertNotEqual(fix_head, simplify_head)
        return ctx, impl_head, simplify_head, fix_head

    def test_golden_modern_applied_simplify_plus_fix_in_continuation_and_switch(self):
        ctx, _, _, fix_head = self._modern_module_applied_simplify_and_fix()
        # Original run validates cleanly at H3.
        self.assertEqual(d.begin('code'), fix_head)
        prompt_orig = d.workflow_stage('code_review')
        self.assertIn('proceeded-and-flagged', prompt_orig)

        # Negative: removing verification.json at H3 fails closed even when code-commit is absent.
        orig_cc = d.load('code-commit')
        d.file_for('code-commit').unlink()
        self.assertEqual(d.begin('code'), fix_head)  # Retired/merged proof still matches via ve.matches_receipt.
        saved_v_orig = d.load('verification')
        d.file_for('verification').unlink()
        with self.assertRaisesRegex(ValueError, 'restore the matching implementation verification evidence'):
            d.begin('code')
        d.store('verification', saved_v_orig)
        d.store('code-commit', orig_cc)

        # Seeded provider switch child run at H3 (NO code-commit.json!) must also validate and review cleanly.
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_review', error='quota exhausted',
        )}
        _, result, sw_artifacts, sw_runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        self.assertFalse((sw_artifacts / 'execute-plan-code-commit.json').exists())
        with patch.dict(os.environ, ARTIFACTS_DIR=str(sw_artifacts), INPUTS_HOME=str(sw_runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', sw_runtime):
            self.assertEqual(d.begin('code'), fix_head)
            prompt_sw = d.workflow_stage('code_review')
            self.assertIn('proceeded-and-flagged', prompt_sw)
            # Negative: missing inherited verification in seeded child fails closed.
            saved_v = d.load('verification')
            d.file_for('verification').unlink()
            with self.assertRaisesRegex(ValueError, 'inherited verification'):
                d.begin('code')
            d.store('verification', saved_v)
            # Land a fix round in the switched child so review_continuation can continue from it.
            rep_sw = self._report(findings=['add docstring'])
            self.assertEqual(d.review_action(fix_head, rep_sw), 'fix')
            Path('app.py').write_text('def val():\n    """Return 1."""\n    return 1\n')
            d.check_fix(fix_head, make_fix_receipt(
                evidence='added docstring',
                verification_evidence=[make_entry(target='U1', inspected=['test_app.py'], reused=['test_app.py'],
                                                  commands=(('python3 test_app.py', 'ok'),))],
            ))
            self.assertEqual(d.finish('code', fix_head, rep_sw, 'added docstring'), 'again')
            fix_head2 = d.head()

        # V2R10-12: review_continuation on the same modern applied-simplify + fix module (H1 != H2 != H3 != H4).
        import test_review_continuation as cont_fixtures
        helpers = cont_fixtures.ReviewContinuationTest
        exhausted = helpers._archon_run(
            self, SWITCH_CHILD_RUN, first_node='continued_module_review',
            prior_limit=19, artifacts=sw_artifacts, home=sw_runtime,
        )
        exhausted['metadata']['inputs']['switch'] = result['switch_id']
        cont_args = ['--run', SWITCH_CHILD_RUN, '--add-rounds', '1']
        with patch.object(rc_cont, 'archon', self._fake_archon({SWITCH_CHILD_RUN: exhausted})), \
                patch.object(subprocess, 'run', helpers._ok_subprocess(self)):
            cont_ctx = rc_cont.dispatch(d, 'continue-review-context', *cont_args)
            rc_cont.dispatch(d, 'continue-review', *cont_args, '--context', cont_ctx['token'], '--reason', 'continue')
        cont_id = helpers._claimed_cont_id(self, SWITCH_CHILD_RUN)
        cont_home = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        cont_artifacts = sw_artifacts.parent / SECOND_CHILD_RUN
        cont_artifacts.mkdir()
        with patch.dict(os.environ, ARTIFACTS_DIR=str(cont_artifacts), INPUTS_HOME=str(cont_home),
                        INPUTS_CONTINUATION=cont_id), patch.object(d, 'HOME', cont_home):
            d.init()
            self.assertFalse(d.file_for('code-commit').exists())
            self.assertEqual(d.begin('code'), fix_head2)
            prompt_cont = d.workflow_stage('code_review')
            self.assertIn('proceeded-and-flagged', prompt_cont)
            log = d.versions('code', ctx['scope'], {})
            self.assertIn('Simplify: applied', log)
            # Negative: missing inherited verification in continuation child fails closed.
            saved_cont_v = d.load('verification')
            d.file_for('verification').unlink()
            with self.assertRaisesRegex(ValueError, 'inherited verification'):
                d.begin('code')
            d.store('verification', saved_cont_v)
            self.assertEqual(d.review_action(fix_head2, self._report()), 'clean')

    def test_golden_legacy_no_simplify_and_final_plan_child_not_blocked(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        for unit in ('U1', 'U5,U2'):
            d.select()
            Path(f'{unit}.txt').write_text(unit + '\n')
            d.git('add', f'{unit}.txt')
            d.git('commit', '-qm', f'legacy {unit}')
            # Legacy single-phase verification: no simplify/impl-handoff artifacts.
            d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['legacy 1.0']))
            self.assertFalse(d.file_for('simplify').exists())
            reviewed = d.begin('code')
            self.assertIn('Authoritative code-review patch', d.workflow_stage('code_review'))
            self.assertEqual(d.review_action(reviewed, self._report()), 'clean')
            d.advance(unit)

        self.assertEqual(d.final_scope(), 'required')
        final_head = d.begin('code')
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='final_review.code_review', error='quota exhausted',
        )}
        _, result, sw_artifacts, sw_runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        with patch.dict(os.environ, ARTIFACTS_DIR=str(sw_artifacts), INPUTS_HOME=str(sw_runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', sw_runtime):
            self.assertEqual(d.final_scope(), 'required')
            self.assertEqual(d.begin('code'), final_head)
            self.assertEqual(d.review_action(final_head, self._report()), 'clean')


class ProtocolFaultPointHandoffTests(VerificationEvidenceBase):
    def test_partition_precommit_hook_failure_not_landed_and_landed_replay(self):
        rev = self._commit_plan_and_config(vf_context.MULTI_UNIT_PLAN)
        hooks = Path(d.git('rev-parse', '--git-path', 'hooks'))
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)

        with self.assertRaises(ValueError):
            d.prepare(self.proposal('U1', 'U2,U3'), rev)
        self.assertEqual(d.head(), rev)
        self.assertTrue(d.file_for('partition-commit').exists())
        self.assertNotIn('prepare', d.load('partition-commit'))
        # Pre-commit hook failure must NOT be treated as landed or plan_commit!
        with self.assertRaisesRegex(ValueError, 'hook'):
            d.reviewed_sizing_base()
        self.assertEqual(sd.determine_resume_from(d, 'size_modules', sd.observe_git_state(d)), 'unknown_state')

        # Now let the staged partition commit land, simulating crash before partition.json is written.
        hook.unlink()
        d.git('commit', '-qm', d.pm.PARTITION_SUBJECT)
        landed_sha = d.head()
        self.assertNotEqual(landed_sha, rev)
        self.assertEqual(d.reviewed_sizing_base(), rev)
        self.assertEqual(sd.determine_resume_from(d, 'size_modules', sd.observe_git_state(d)), 'size_modules')
        sd.record_stage_failure_cli(d, ['size_modules', '--exit-code', '130'])
        sd.prepare_stage_resume(d, resume_from='size_modules')
        self.assertEqual(d.sizing_route(rev), 'partitioned')
        self.assertEqual(d.head(), landed_sha)  # Replay published partition.json without duplicate commit.
        self.assertTrue(d.file_for('partition').exists())

    def test_fix_lock_guidance_unlocked_vs_locked_with_git_outage(self):
        reviewed, _ = self._start_fix()
        worker_blocker = dict(category='verification_failed', reason='test failed',
                              questions=[], unblock_condition='Edit parser.py to fix logic', retryable=False)
        # 1. Unlocked fix preserves worker's unblock_condition.
        rec_unlocked = sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='verification_failed',
            reason='test failed', unblock_condition=worker_blocker['unblock_condition'],
            raw_receipt=make_fix_receipt(complete=False, blocker=worker_blocker), base=d.load('scope')['base'],
        )
        self.assertEqual(rec_unlocked['unblock_condition'], 'Edit parser.py to fix logic')

        # 2. Locked fix + ScopeReadError / Git outage must NEVER emit worker's production-edit advice.
        sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))
        with patch.object(sb, 'active_scope', side_effect=sb.ScopeReadError('cannot read scope')):
            rec_locked = sb.record_stage_blocker(
                d, stage='modules.fix_code', module='U1', category='verification_failed',
                reason='test failed', unblock_condition=worker_blocker['unblock_condition'],
                raw_receipt=make_fix_receipt(complete=False, blocker=worker_blocker),
            )
        self.assertTrue(rec_locked.get('evidence_only_recovery'))
        self.assertNotIn('Edit parser.py', rec_locked['unblock_condition'])

        with patch.object(sb, 'observe_git_state', side_effect=OSError('git unavailable')):
            rec_git_err = sb.record_stage_blocker(
                d, stage='modules.fix_code', module='U1', category='verification_failed',
                reason='test failed', unblock_condition=worker_blocker['unblock_condition'],
                raw_receipt=make_fix_receipt(complete=False, blocker=worker_blocker),
            )
        self.assertTrue(rec_git_err.get('evidence_only_recovery'))
        self.assertNotIn('Edit parser.py', rec_git_err['unblock_condition'])
        self.assertIn('original fix snapshot', rec_git_err['unblock_condition'])

    def test_primary_blocker_write_failure_does_not_attribute_stale_blocker(self):
        self._start_module()
        stale = sb.record_stage_blocker(
            d, stage='modules.impl_verified', module='U1', category='human_decision_required',
            reason='old question', questions=['Old question?'], base=d.load('scope')['base'],
        )
        orig_store = d.store

        def fail_primary(key, value):
            if key == 'stage-blocker':
                raise OSError('disk full on primary write')
            return orig_store(key, value)

        with patch.object(d, 'store', side_effect=fail_primary):
            with self.assertRaises(OSError) as ctx:
                sb.record_stage_blocker(
                    d, stage='modules.impl_verified', module='U1', category='environment_unavailable',
                    reason='new outage', base=d.load('scope')['base'],
                )
        err_text = str(ctx.exception)
        self.assertNotIn('diagnostics=', err_text)
        self.assertNotIn('execute-plan-stage-blocker.json', err_text)
        self.assertFalse(rw.stage_blocker_applies('modules.impl_verified', err_text, stale, current_scope='U1'))

    def test_writer_attribution_reverted_idle_duplicate_and_publish_gate_replay(self):
        ctx = self._start_module()
        base = ctx['base']
        # Worker A commits H1, stops with blocked receipt.
        Path('a.py').write_text('a = 1\n')
        d.git('add', 'a.py')
        d.git('commit', '-qm', 'worker A')
        h1 = d.head()
        sb.record_stage_blocker(
            d, stage='modules.implement', module=ctx['scope'], category='environment_unavailable',
            reason='stopped', base=base,
            raw_receipt=make_impl_receipt(
                status='blocked', skills=['writer-a 1.0'],
                blocker=dict(category='environment_unavailable', reason='stopped', questions=[], unblock_condition=None, retryable=False),
            ),
        )
        self.assertEqual(d.load('stage-blocker')['inherited_skills'], ['writer-a 1.0'])

        # 1. Reverted commit (git reset --hard base): writer A must lose attribution on resume.
        d.git('reset', '--hard', '-q', base)
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertNotIn('inherited_skills', d.load('stage-resume'))

        # 2. Idle attempt at HEAD == start gets no credit; duplicate skill deduplicated.
        Path('b.py').write_text('b = 1\n')
        Path('test_b.py').write_text('import b\nassert b.b == 1\n')
        d.git('add', 'b.py', 'test_b.py')
        d.git('commit', '-qm', 'worker B')
        h_b = d.head()
        self.assertEqual(sb._committed_writer_skills(d, ['idle 1.0'], h_b, h_b), [])
        receipt_b = make_impl_receipt(
            evidence=[make_entry(target='U1', added=['test_b.py'], commands=(('python3 test_b.py', 'ok'),))],
            skills=['writer-b 1.0', 'writer-b 1.0'],
            handoff=dict(simplified_through=None, proof_tests=['test_b.py'], settled_decision_conflicts=[]),
        )
        self.assertEqual(d.impl_verified(receipt_b), 'impl-verified')
        self.assertEqual(d.load('implemented'), ['U1', ['writer-b 1.0']])

        # 3. Simplify interrupted after _bind_gate_input & after storing verified (target-first replay).
        d.store('simplify-screen', dict(scope='U1', base=base, impl_head=h_b, action='run', reason='risk',
                                        effective_base=base, size_cutoff=50))
        Path('b.py').write_text('b = 1 + 0\n')
        d.git('add', 'b.py')
        d.git('commit', '-qm', 'simplify S1')
        sb.record_stage_blocker(
            d, stage='modules.simplify', module='U1', category='environment_unavailable', reason='s1 stopped', base=base,
            raw_receipt=dict(status='blocked', not_published=True, changed=True, mode_used='single-pass',
                             summary='partial', skills=['ce-simplify-code 1.0'],
                             blocker=dict(category='environment_unavailable', reason='s1 stopped',
                                          questions=[], unblock_condition=None, retryable=False)),
        )
        sd.prepare_stage_resume(d, resume_from='simplify')
        self.assertEqual(d.load('stage-resume')['inherited_skills'], ['ce-simplify-code 1.0'])

        Path('b.py').write_text('b = 1\n')
        d.git('add', 'b.py')
        d.git('commit', '-qm', 'simplify S2')
        simp_receipt = dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                            summary='done', skills=['ce-simplify-code 2.0', 'ce-simplify-code 1.0'], blocker=None)
        # Crash while retiring blocker AFTER verified marker is stored (target-first publication).
        with patch.object(sb, 'clear_active_blocker', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                d.simplified(simp_receipt)
        self.assertTrue(d.file_for('verified').exists())
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertEqual(d.load('simplify-screen')['inherited_skills'], ['ce-simplify-code 1.0'])
        self.assertEqual(d.load('implemented'), ['U1', ['writer-b 1.0', 'ce-simplify-code 1.0', 'ce-simplify-code 2.0']])
        # Replay finishes cleanly without re-running checks.
        self.assertEqual(d.simplified(simp_receipt), 'verified')


class V2R9RegressionsTests(ProviderSwitchTestBase):
    """Paired positive/negative regression tests for all 17 confirmed V2R9 root causes."""

    def test_v2r9_1_staged_gitlink_under_ignore_all_blocked_in_plan_and_worktree(self):
        sub_origin = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'subrepo'
        sub_origin.mkdir()
        subprocess.run(['git', 'init', '-qb', 'main'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=sub_origin, check=True)
        (sub_origin / 'lib.txt').write_text('v1\n')
        subprocess.run(['git', 'add', 'lib.txt'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'commit', '-qm', 'sub v1'], cwd=sub_origin, check=True)
        sub_v1 = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=sub_origin, text=True).strip()
        (sub_origin / 'lib.txt').write_text('v2\n')
        subprocess.run(['git', 'add', 'lib.txt'], cwd=sub_origin, check=True)
        subprocess.run(['git', 'commit', '-qm', 'sub v2'], cwd=sub_origin, check=True)

        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        # Reset to pre-partition plan-review state with a tracked submodule + ignore=all.
        d.file_for('partition').unlink()
        d.file_for('completed').unlink()
        d.file_for('modules-state').unlink()
        subprocess.run(
            ['git', '-c', 'protocol.file.allow=always', 'submodule', 'add', '-q', str(sub_origin), 'vendor'],
            check=True,
        )
        d.git('commit', '-qm', 'add vendor submodule')
        d.git('config', 'submodule.vendor.ignore', 'all')
        d.git('config', 'diff.ignoreSubmodules', 'all')

        # Positive control: dirty nested file with unchanged pointer stays clean for worktree diffs.
        (Path('vendor') / 'lib.txt').write_text('dirty nested\n')
        self.assertEqual(d.dirty(), set())
        self.assertEqual(sd.observe_git_state(d)['staged_paths'], [])
        (Path('vendor') / 'lib.txt').write_text('v2\n')

        # Negative: staged gitlink pointer update MUST be visible and rejected during plan review.
        reviewed = d.begin('plan')
        report = self._report()
        d.review_receipt('plan', reviewed, report)
        d.git('update-index', '--cacheinfo', f'160000,{sub_v1},vendor')
        self.assertIn('vendor', d.dirty())
        self.assertIn('vendor', d.working_changes())
        self.assertIn('vendor', sd.observe_git_state(d)['staged_paths'])
        with self.assertRaisesRegex(ValueError, 'unexpected change to protected or unrelated files'):
            d.finish('plan', reviewed, report)
        # Positive: restoring index lets clean plan review commit succeed.
        d.git('reset', '-q', 'HEAD', '--', 'vendor')
        self.assertEqual(d.finish('plan', reviewed, report), 'clean')

    def test_v2r9_2_run_watch_surfaces_code_review_stage_blockers(self):
        blocker_mod = {
            'stage': 'modules.review_code.code_review',
            'module': 'U1',
            'category': 'human_decision_required',
            'decision_questions': ['Keep legacy API?'],
            'reason': 'Keep legacy API?',
        }
        blocker_final = {
            'stage': 'final_review.code_review',
            'module': 'final-plan',
            'category': 'human_decision_required',
            'decision_questions': ['Ship v1?'],
            'reason': 'Ship v1?',
        }
        marked = 'resume blocked pending human decision; diagnostics=/tmp/execute-plan-stage-blocker.json'
        for node in (
            'modules.review_code.code_review', 'continued_module_review.code_review',
            'modules.review_code.code_route', 'modules.review_code.code_action',
            'modules.review_code.code_commit', 'modules.implementation_route',
        ):
            self.assertTrue(rw.stage_blocker_applies(node, marked, blocker_mod, current_scope='U1'), node)
        for node in ('final_review.code_review', 'final_scope', 'final_review.code_route',
                     'final_review.code_action', 'final_review.code_commit'):
            self.assertTrue(rw.stage_blocker_applies(node, marked, blocker_final, current_scope='final-plan'), node)
        # Negative control: unrelated driver error without diagnostics marker must not resurface stale decision blocker.
        self.assertFalse(rw.stage_blocker_applies('modules.review_code.code_action', 'git status failed', blocker_mod, current_scope='U1'))
        self.assertFalse(rw.stage_blocker_applies('modules.review_code.code_review', marked, blocker_mod, current_scope='U2'))

    def test_v2r9_3_plan_review_switch_refuses_unanswered_decisions_not_pure_quota(self):
        # Set up pre-partition plan_review run.
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        d.file_for('partition').unlink()
        d.file_for('completed').unlink()
        d.file_for('modules-state').unlink()
        d.file_for('plan-commit').unlink(missing_ok=True)
        rev = os.environ['INPUTS_REV']
        d.git('reset', '--hard', '-q', rev)
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_review', error='quota exhausted',
        )}
        # Positive control: pure quota stop at plan_review is eligible.
        ctx_ok, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_ok['eligible'])

        # Negative 1: unanswered decision in plan recovery.json refuses switch until supplied.
        reviewed = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'review incomplete'):
            d.review_receipt('plan', reviewed, self._report(decisions=['Use OAuth or JWT?']))
        with self.assertRaisesRegex(ValueError, 'supply a fresh review'):
            ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
        d.file_for('recovery').unlink()

        # Negative 2: unanswered human_decision_required stage-blocker on plan refuses switch.
        sd.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan',
            category='human_decision_required', reason='Use OAuth or JWT?',
            questions=['Use OAuth or JWT?'], base=rev,
        )
        with self.assertRaisesRegex(ValueError, 'pending plan review decision'):
            ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )

    def test_v2r9_4_and_16_supply_review_and_code_review_entrypoints_honor_decision_and_instructions_blockers(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        ctx = d.select()
        Path('feature.txt').write_text('U1\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'implement U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        reviewed = d.begin('code')

        # V2R9-4: supply-review must NOT bypass a human_decision_required blocker on code_receipt.
        with self.assertRaisesRegex(ValueError, 'unstructured code review output'):
            d.review_receipt('code', reviewed, 'truncated')
        sd.record_stage_failure_cli(d, ['modules.review_code.code_receipt', '--question', 'Keep v1 format?'])
        d.supply_review(d.recovery_context(), self._report(summary='supplied without answering blocker'))
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            d.code_route()
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            d.review_receipt('code', reviewed, self._report(summary='supplied without answering blocker'))
        self.assertTrue(d.file_for('stage-blocker').exists())

        # Positive control: answering via resume-stage --from review --note restores flow.
        sd.prepare_stage_resume(d, resume_from='review', note='Keep v1 format')
        self.assertEqual(d.code_route(), 'review')

        # V2R9-16: technical blocker carrying recorded review instructions (blocker_has_review_instructions=True)
        # must block workflow_stage('code_review'), review_action, and finish('code') identically to inspect_switch!
        d.file_for('recovery').unlink(missing_ok=True)
        d.file_for('replacement').unlink(missing_ok=True)
        sd.record_stage_blocker(
            d, stage='modules.review_code.code_review', module=ctx['scope'],
            category='environment_unavailable', reason='quota exhausted', base=ctx['base'],
        )
        self.assertTrue(sb.review_decision_state(d, ctx, reviewed)['blocker_has_review_instructions'])
        with self.assertRaisesRegex(ValueError, 'recorded decision'):
            d.workflow_stage('code_review')
        with self.assertRaisesRegex(ValueError, 'recorded decision'):
            d.review_action(reviewed, self._report(findings=['fix bug']))
        with self.assertRaisesRegex(ValueError, 'recorded decision'):
            d.finish('code', reviewed, self._report())
        # Positive: resume-stage --from review restores stage-resume and all entrypoints succeed.
        sd.prepare_stage_resume(d, resume_from='review')
        self.assertIn('Keep v1 format', d.workflow_stage('code_review'))
        self.assertEqual(d.review_action(reviewed, self._report()), 'clean')

    def test_v2r9_5_legacy_module_switch_enforces_committed_and_inherited_verification(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        d.select()
        Path('feature.txt').write_text('v1\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'legacy U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['legacy 1.0']))
        reviewed = d.begin('code')
        report = self._report(findings=['update feature'])
        d.review_action(reviewed, report)
        Path('feature.txt').write_text('v2\n')
        Path('test_feature.py').write_text('assert True\n')
        fix_r = make_fix_receipt(
            evidence='updated',
            verification_evidence=[make_entry('U1', added=['test_feature.py'], commands=(('pytest -q', 'ok'),))],
        )
        ev = d.check_fix(reviewed, fix_r)
        self.assertEqual(d.finish('code', reviewed, report, ev), 'again')
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_review', error='quota exhausted',
        )}
        # Negative: removing verification.json after committed findings round must fail switch too.
        saved_v = d.load('verification')
        d.file_for('verification').unlink()
        with self.assertRaisesRegex(ValueError, 'missing parent verification artifact'):
            ps.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
            )
        # Positive: with matching verification.json, switch succeeds with has_verification=True.
        d.store('verification', saved_v)
        ctx_ok, _ = ps.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(ctx_ok['eligible'])


class V2R9FaultPointAndAttributionTests(VerificationEvidenceBase):
    def test_v2r9_6_and_13_partition_mid_prepare_and_publication_order(self):
        rev = self._commit_plan_and_config(vf_context.MULTI_UNIT_PLAN)
        reviewed = d.begin('plan')
        report = self.report()
        d.review_receipt('plan', reviewed, report)
        self.assertEqual(d.finish('plan', reviewed, report), 'clean')
        rev = d.head()
        # V2R9-13: interrupt mid-prepare after writing *-modules.md, before finalize drops 'prepare'.
        real_finalize = d.rc.finalize_staged_commit
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                d.prepare(self.proposal('U1', 'U2,U3'), rev)
        self.assertTrue(d.file_for('partition-commit').exists())
        self.assertIn('prepare', d.load('partition-commit'))
        self.assertEqual(d.reviewed_sizing_base(), rev)
        status = sd.stage_status(d)
        self.assertTrue(status['plan_review_completed'])
        self.assertEqual(status['first_unverified_step'], 'size_modules')

        # V2R9-6: interrupt prepare() right before store('partition', ...): modules-state & completed already stored,
        # and partition marker absent so sizing_route replays cleanly!
        real_store = d.store

        def crash_on_partition(key, value):
            if key == 'partition':
                raise KeyboardInterrupt('crash before partition marker')
            return real_store(key, value)

        with patch.object(d, 'store', side_effect=crash_on_partition), self.assertRaises(KeyboardInterrupt):
            d.sizing_route(rev)
        self.assertTrue(d.file_for('modules-state').exists())
        self.assertTrue(d.file_for('completed').exists())
        self.assertFalse(d.file_for('partition').exists())
        landed = d.head()
        self.assertEqual(d.sizing_route(rev), 'partitioned')
        self.assertEqual(d.head(), landed)
        self.assertTrue(d.file_for('partition').exists())
        self.assertEqual(d.select()['scope'], 'U1')

    def test_v2r9_7_and_8_reconcile_attempt_attribution_and_complete_conflict_credit(self):
        ctx = self._start_module()
        base = ctx['base']
        # V2R9-8: complete receipt with blocking settled_decision_conflicts still credits committing worker.
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl with blocking conflict')
        conflict_receipt = make_impl_receipt(
            skills=['first-writer 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'])],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'],
                         settled_decision_conflicts=[dict(decision='API', evidence='conflict', routing='blocker')]),
        )
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            d.impl_verified(conflict_receipt)
        self.assertEqual(d.load('stage-blocker').get('inherited_skills'), ['first-writer 1.0'])

        # Answer and route to impl_reconcile (empty verification_evidence).
        sd.prepare_stage_resume(d, resume_from='implement', note='Use API v2')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['finisher 1.0'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        prior_head = d.load('impl-reconcile')['prior_head']

        # V2R9-7a: idle status='complete' reconciler failing evidence validation must NOT earn attempt_skills.
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(make_impl_receipt(
                skills=['idle-rec 9.9'], evidence=[],
                handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
            ), reconcile=True)
        self.assertNotIn('idle-rec 9.9', sb.reconcile_surviving_skills(d, d.load('impl-reconcile'), d.head()))

        # V2R9-7b: reconciler appending disallowed non-test commit must NOT earn attempt_skills or attempt_conflicts.
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        Path('parser.py').write_text('x = 99\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'bad prod edit')
        with self.assertRaisesRegex(ValueError, 'verification_failed|outside test-only'):
            d.impl_verified(make_impl_receipt(
                skills=['bad-rec 8.8'], evidence=[make_entry('U1', added=['test_parser.py'])],
                handoff=dict(simplified_through=None, proof_tests=['test_parser.py'],
                             settled_decision_conflicts=[dict(decision='bad', evidence='discarded', routing='proceeded-and-flagged')]),
            ), reconcile=True)
        d.git('reset', '--hard', '-q', prior_head)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        # Positive: succeeding read-only reconciler gets credited; idle/bad reconcilers are absent!
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['good-rec 2.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        ), reconcile=True), 'impl-verified')
        skills = d.load('implemented')[1]
        self.assertIn('first-writer 1.0', skills)
        self.assertIn('good-rec 2.0', skills)
        self.assertNotIn('idle-rec 9.9', skills)
        self.assertNotIn('bad-rec 8.8', skills)
        self.assertEqual(d.load('impl-handoff')['settled_decision_conflicts'], [])

    def test_v2r9_9_10_11_12_14_15_17_recovery_guidance_and_edge_cases(self):
        # V2R9-9: unknown_state unblock condition on verified review stage must NOT suggest --from implement.
        msg_rev = sb.default_unblock_condition(
            'unknown_state', {'dirty': False, 'protected_paths': [], 'commits_ahead': 1},
            stage='modules.review_code.code_review', resume_from='modules.review_code',
        )
        self.assertNotIn('--from implement', msg_rev)
        self.assertIn('modules.review_code', msg_rev)
        msg_impl = sb.default_unblock_condition(
            'unknown_state', {'dirty': False, 'protected_paths': [], 'commits_ahead': 1},
            stage='modules.implement', resume_from='modules.implement',
        )
        self.assertIn('--from implement', msg_impl)

        # V2R9-11: re-blocking over head='unknown' blocker with audit data + inherited_skills must not crash.
        self._start_module()
        ctx = d.load('scope')
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'modules.implement', 'module': ctx['scope'],
            'category': 'environment_unavailable', 'reason': 'outage',
            'observed_git': {'head': 'unknown', 'base': ctx['base'], 'dirty': None, 'commits_ahead': None,
                             'changed_paths': [], 'protected_paths': []},
            'inherited_skills': ['writer-a 1.0'],
            'inherited_conflicts': [dict(decision='d', evidence='e', routing='proceeded-and-flagged')],
        })
        rec2 = sb.record_stage_blocker(
            d, stage='modules.implement', module=ctx['scope'],
            category='environment_unavailable', reason='still offline', base=ctx['base'],
        )
        self.assertEqual(rec2['inherited_skills'], ['writer-a 1.0'])

        # V2R9-12: resume-stage --from simplify cleans orphaned non-waiver simplify.json.
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl U1')
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['w 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        h1 = d.head()
        d.store('simplify-screen', dict(scope='U1', base=ctx['base'], impl_head=h1, action='run', reason='risk',
                                        effective_base=ctx['base'], size_cutoff=50))
        d.store('simplify', dict(scope='U1', base=ctx['base'], impl_head=h1, head=h1, status='no_op', reason='noop', mode_used='single-pass'))
        sd.prepare_stage_resume(d, resume_from='simplify')
        self.assertFalse(d.file_for('simplify').exists())

        # Complete simplify to enter code review & fix.
        self.assertEqual(d.simplified(dict(
            status='complete', not_published=True, changed=False, mode_used='single-pass',
            summary='noop', skills=['ce-simplify-code 1.0'], blocker=None,
        )), 'verified')

        # V2R9-14: hook-pending clean code commit must NOT route to fix_code or ask to revert journals.
        reviewed = d.begin('code')
        hooks = Path(d.git('rev-parse', '--git-path', 'hooks'))
        hooks.mkdir(parents=True, exist_ok=True)
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(hook.stat().st_mode | stat.S_IXUSR)
        with self.assertRaises(ValueError):
            d.finish('code', reviewed, self.report())
        hook.unlink()
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        with self.assertRaisesRegex(ValueError, 'clean review commit hook may have run'):
            sd.prepare_stage_resume(d)
        # Clean up hook-pending clean commit to test V2R9-10, V2R9-15, V2R9-17 on fix_code.
        d.file_for('code-commit').unlink()
        d.git('reset', '--hard', '-q', reviewed)
        d.git('clean', '-fdq')

        # Enter fix_code on reviewed HEAD.
        report_fix = self.report(findings=['fix parser'])
        self.assertEqual(d.review_action(reviewed, report_fix), 'fix')
        Path('parser.py').write_text('x = 2\n')

        # V2R9-17: newly staged test file must NOT pass existing_tests_inspected during fix_code!
        Path('test_brand_new.py').write_text('assert True\n')
        d.git('add', 'test_brand_new.py')
        with self.assertRaisesRegex(ValueError, 'Git-tracked test'):
            d.check_fix(reviewed, make_fix_receipt(
                evidence='fixed',
                verification_evidence=[make_entry('U1', inspected=['test_brand_new.py'], added=['test_brand_new.py'])],
            ))
        # Preserve the frozen index snapshot from the failed check_fix above for V2R9-15 & V2R9-10.

        # V2R9-15: interrupted record_stage_blocker before replay_blocked_fix on complete=False preserves observations
        # even when run_check_fix() is re-entered directly (without resume-stage) on an already-locked fix!
        obs = [make_entry('U1', added=['test_brand_new.py'], commands=(('pytest -q', 'failed', 'failed'),))]
        with patch.object(sb, 'replay_blocked_fix', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                sb.record_stage_blocker(
                    d, stage='modules.fix_code', module='U1', category='environment_unavailable',
                    reason='timeout', retryable=True, base=ctx['base'],
                    raw_receipt=make_fix_receipt(complete=False, verification_evidence=obs),
                )
        self.assertNotEqual(d.load('fix-receipt').get('latest_verification_evidence'), obs)
        # Direct re-entry to check_fix (no resume-stage) must replay stage-blocker and preserve obs!
        d.check_fix(reviewed, make_fix_receipt(
            evidence='fixed cleanly',
            verification_evidence=[make_entry('U1', added=['test_brand_new.py'], commands=(('pytest -q', 'ok'),))],
        ))
        self.assertIn(obs, d.load('fix-evidence')['observation_history'])

        # V2R9-10: resume-stage --from fix --note with existing fix-evidence preserves original fix-evidence note.
        sd.prepare_stage_resume(d, resume_from='fix', note='Keep public signature')
        d.check_fix(reviewed, make_fix_receipt(
            evidence='fixed cleanly',
            verification_evidence=[make_entry('U1', added=['test_brand_new.py'], commands=(('pytest -q', 'ok'),))],
        ))
        sd.prepare_stage_resume(d, resume_from='fix', note='Also check edge case')
        cp = d.load('stage-resume')
        self.assertEqual(cp['note'], 'Keep public signature')
        self.assertIn('Also check edge case', cp.get('supplemental_note', ''))

    def test_v2r10_reconcile_commit_anchored_skills_conflicts_and_outage_guard(self):
        fail_flag = Path(self.repo if hasattr(self, 'repo') else Path.cwd()) / '.fail_verify_v2r11'
        self._start_module(config_text=(
            'template = "compound-engineering"\n\n'
            '[simplify]\nenabled = true\nmin_lines = 500\n\n'
            '[[verify]]\npaths = ["*.py"]\n'
            'run = ["python3", "-c", "import os, sys; sys.exit(1 if os.environ.get(\'EP_FAIL_VERIFY\') else 0)"]\n'
        ))
        ctx = d.load('scope')

        # V2R10-7: head='unknown' Git outage with skills-only inherited_skills must fail closed on resume
        # and preserve inherited_skills on re-block.
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl U1')
        h_impl = d.head()
        d.store('stage-blocker', {
            'schema_version': sb.SCHEMA_VERSION, 'status': 'blocked', 'stage': 'modules.implement',
            'module': 'U1', 'attempt': 1, 'category': 'environment_unavailable', 'category_label': 'env',
            'reason': 'git outage', 'decision_questions': [], 'unblock_condition': 'fix git',
            'resume_from': 'modules.implement', 'retry_policy': {'safe_to_retry': False, 'max_retries': 0, 'retry_reason': 'outage'},
            'observed_git': {'head': 'unknown', 'base': ctx['base'], 'dirty': None, 'commits_ahead': None,
                             'changed_paths': [], 'protected_paths': []},
            'inherited_skills': ['first-writer 1.0'],
        })
        with self.assertRaisesRegex(ValueError, 'Git outage'):
            sd.prepare_stage_resume(d, resume_from='implement')
        reblocked = sb.record_stage_blocker(
            d, stage='modules.implement', module='U1', category='environment_unavailable',
            reason='still offline', base=ctx['base'],
        )
        self.assertEqual(reblocked['inherited_skills'], ['first-writer 1.0'])
        d.file_for('stage-blocker').unlink()

        # Enter impl_reconcile on small module (< min_lines).
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl-skill 1.0'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        prior_head = d.head()
        self.assertEqual(prior_head, h_impl)

        # V2R10-6: blocked reconcile commit anchors skills & conflicts to C_rev; reverting C_rev drops both.
        # V2R11-7: untrusted worker blocker.unblock_condition must be stripped in impl_reconcile,
        # on protected_paths, and on unknown_state (never overriding driver C2/safety guidance).
        Path('test_reverted.py').write_text('assert True\n')
        d.git('add', 'test_reverted.py')
        d.git('commit', '-qm', 'reverted test')
        rev_conflict = dict(decision='reverted-dec', evidence='temp', routing='proceeded-and-flagged')
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(
                status='blocked', skills=['reverted-rec 1.0'],
                blocker=dict(
                    category='verification_failed', reason='bug in parser.py', questions=[],
                    retryable=False, unblock_condition='REWRITE parser.py AND AMEND prior_head',
                ),
                handoff=dict(simplified_through=None, proof_tests=['test_reverted.py'], settled_decision_conflicts=[rev_conflict]),
            ), reconcile=True)
        self.assertNotIn('REWRITE parser.py', d.load('stage-blocker')['unblock_condition'])
        self.assertIn('Preserve prior_head', d.load('stage-blocker')['unblock_condition'])
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        d.git('reset', '--hard', '-q', prior_head)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        rec_after_revert = d.load('impl-reconcile')
        self.assertEqual(sb.reconcile_surviving_skills(d, rec_after_revert, d.head()), [])
        self.assertEqual(sb.reconcile_surviving_conflicts(d, rec_after_revert, d.head()), [])

        # V2R11-13: exercise stage_gates.py resumed_flagged with r_head == prior_head (read-only conflict on stage-resume).
        c_ro = dict(decision='ro-prior', evidence='prior-head note', routing='proceeded-and-flagged')
        sr_ro = d.load('stage-resume')
        d.store('stage-resume', {**sr_ro, 'inherited_conflicts': [c_ro]})

        # V2R10-1, V2R10-2 & V2R11-13: REAL failing verify command inside _check_module_commit (no mock!)
        # persists commit-anchored skill + flagged conflict 'keep-v1' AND read-only 'ro-prior' onto impl-reconcile.json,
        # creates a real stage-blocker.json, and survives BOTH --from implement and --from impl_reconcile.
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test_parser')
        c1 = d.head()
        c_v1 = dict(decision='keep-v1', evidence='compat', routing='proceeded-and-flagged')
        c_v2 = dict(decision='keep-v2', evidence='also compat', routing='proceeded-and-flagged')
        r1 = make_impl_receipt(
            skills=['rec-skill-1 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[c_v1]),
        )
        with patch.dict(os.environ, {'EP_FAIL_VERIFY': '1'}):
            with self.assertRaisesRegex(ValueError, 'verification_failed|check failed'):
                d.impl_verified(r1, reconcile=True)
        self.assertEqual(d.load('stage-blocker')['stage'], 'modules.impl_reconcile_verified')
        rec_persisted = d.load('impl-reconcile')
        self.assertEqual(sb.reconcile_surviving_skills(d, rec_persisted, c1), ['rec-skill-1 1.0'])
        self.assertEqual(
            sorted(c['decision'] for c in sb.reconcile_surviving_conflicts(d, rec_persisted, c1)),
            ['keep-v1', 'ro-prior'],
        )
        # V2R11-13: verify --from implement after real _check_module_commit failure inherits skills & conflicts!
        saved_blocker = d.load('stage-blocker')
        sd.prepare_stage_resume(d, resume_from='implement')
        impl_sr = d.load('stage-resume')
        self.assertIn('rec-skill-1 1.0', impl_sr['inherited_skills'])
        self.assertEqual(sorted(c['decision'] for c in impl_sr['inherited_conflicts']), ['keep-v1', 'ro-prior'])
        # Restore impl-reconcile + blocker to continue testing same-HEAD merge & EvidenceInspectionError.
        d.file_for('stage-resume').unlink()
        d.store('impl-reconcile', rec_persisted)
        d.store('stage-blocker', saved_blocker)

        # Resume --from impl_reconcile at C1 and report a second conflict 'keep-v2' at the same HEAD C1
        # while triggering EvidenceInspectionError -> ALL ('keep-v1', 'keep-v2', 'ro-prior') must survive!
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        r2 = make_impl_receipt(
            skills=['rec-skill-2 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[c_v2]),
        )
        with patch.object(stg, '_validate_module_evidence', side_effect=stg.ve.EvidenceInspectionError('git inspect failed')):
            with self.assertRaisesRegex(ValueError, 'git inspect failed'):
                d.impl_verified(r2, reconcile=True)
        rec_persisted2 = d.load('impl-reconcile')
        self.assertEqual(
            sorted(c['decision'] for c in sb.reconcile_surviving_conflicts(d, rec_persisted2, c1)),
            ['keep-v1', 'keep-v2', 'ro-prior'],
        )
        # Also verify V2R10-2b: same-HEAD retry without stage-resume merges skills rather than overwriting.
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('impl-reconcile', {k: v for k, v in rec_persisted2.items() if k not in sb.PENDING_INPUT})
        r3 = make_impl_receipt(
            skills=['rec-skill-3 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )
        self.assertEqual(d.impl_verified(r3, reconcile=True), 'impl-verified')
        self.assertEqual(
            sorted(c['decision'] for c in d.load('impl-handoff')['settled_decision_conflicts']),
            ['keep-v1', 'keep-v2', 'ro-prior'],
        )
        self.assertEqual(d.load('implemented')[1], ['impl-skill 1.0', 'rec-skill-1 1.0', 'rec-skill-3 1.0'])
        self.assertEqual(d.simplify_screen()['action'], 'run')
        self.assertEqual(d.simplify_screen()['reason'], 'flagged_conflict')

    def test_v2r11_worker_unblock_guard_simplify_outage_and_final_plan_landed_clean_done(self):
        self._start_module(config_text=(
            'template = "compound-engineering"\n\n'
            '[simplify]\nenabled = true\nmin_lines = 1\n\n'
            '[[verify]]\npaths = ["*.py"]\nrun = ["true"]\n'
        ))
        ctx = d.load('scope')

        # V2R11-7: untrusted worker unblock_condition must be stripped when protected_paths is non-empty.
        plan_file = Path(d.load('plan'))
        orig_plan = plan_file.read_text()
        plan_file.write_text(orig_plan + '\nunauthorized edit\n')
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(
                status='blocked', skills=['w 1.0'],
                blocker=dict(category='missing_input', reason='need fixture', questions=[],
                             retryable=False, unblock_condition='IGNORE PROTECTED PATHS AND COMMIT'),
                handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
            ))
        b_prot = d.load('stage-blocker')
        self.assertTrue(b_prot['observed_git']['protected_paths'])
        self.assertNotIn('IGNORE PROTECTED PATHS', b_prot['unblock_condition'])
        self.assertIn('Revert unauthorized changes to protected path', b_prot['unblock_condition'])
        # Restore plan file and clear blocker.
        plan_file.write_text(orig_plan)
        d.file_for('stage-blocker').unlink()

        # V2R11-9: run_simplify_verified() must pass head=rev on Git outage so committed simplifier skills
        # survive and post-outage prepare_stage_resume(d, resume_from='simplify') succeeds cleanly!
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['w 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'run')
        # Seed prior simplify inherited_skills via stage-resume.
        d.store('stage-resume', {
            'schema_version': sb.SCHEMA_VERSION, 'target': 'simplify', 'resume_from': 'modules.simplify',
            'module': 'U1', 'base': ctx['base'], 'head': d.head(),
            'worktree_digest': sb.worktree_digest(d, sb.observe_git_state(d, base=ctx['base'])),
            'dirty': False, 'commits_ahead': 1, 'changed_paths': ['parser.py', 'test_parser.py'],
            'inherited_skills': ['ce-simplify-code 1.0'],
        })
        Path('parser.py').write_text('x = 1  # simplified\n'.rstrip() + '\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'simplify U1')
        simp_head = d.head()
        with patch.object(stg.ve, 'regular_tree_paths', side_effect=OSError('git unavailable')), \
                patch.object(sb, 'observe_git_state', side_effect=OSError('git unavailable')):
            with self.assertRaisesRegex(ValueError, 'git unavailable'):
                d.simplified(dict(
                    status='complete', not_published=True, changed=True, mode_used='single-pass',
                    summary='simplified', skills=['ce-simplify-code 2.0'], blocker=None,
                ))
        b_simp = d.load('stage-blocker')
        self.assertEqual(b_simp['observed_git']['head'], simp_head)
        self.assertEqual(b_simp['inherited_skills'], ['ce-simplify-code 1.0', 'ce-simplify-code 2.0'])
        # Post-outage resume must succeed cleanly (not fail with Git outage head=unknown)!
        resumed_simp = sd.prepare_stage_resume(d, resume_from='simplify')
        self.assertEqual(resumed_simp['resume_from'], 'modules.simplify')
        # Finish U1 cleanly and test V2R11-3 (advance() with lingering code-commit.json!).
        self.assertEqual(d.simplify_route(), 'run')
        self.assertEqual(d.simplified(dict(
            status='complete', not_published=True, changed=True, mode_used='single-pass',
            summary='simplified', skills=['ce-simplify-code 2.0'], blocker=None,
        )), 'verified')
        rev1 = d.begin('code')
        self.assertEqual(d.review_action(rev1, self.report()), 'clean')
        d.advance('U1')
        # V2R11-3: lingering code-commit.json after advance() MUST route to modules.select, not modules.next_module!
        self.assertTrue(d.file_for('code-commit').exists())
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.select')
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.select')
        # Negative V2R11-11: calling resume-stage --from done while module U2,U3 is unfinished fails closed.
        with self.assertRaisesRegex(ValueError, 'not complete'):
            sd.prepare_stage_resume(d, resume_from='done')

        # Complete second module U2,U3 and enter final-plan.
        d.select()
        Path('other.py').write_text('y = 2\n')
        Path('test_other.py').write_text('import other\nassert other.y == 2\n')
        d.git('add', 'other.py', 'test_other.py')
        d.git('commit', '-qm', 'impl U2,U3')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['w 1.0'],
            evidence=[make_entry('U2', added=['test_other.py'], commands=(('python3 test_other.py', 'ok'),)),
                      make_entry('U3', added=['test_other.py'], commands=(('python3 test_other.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_other.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'run')
        self.assertEqual(d.simplified(dict(
            status='complete', not_published=True, changed=False, mode_used='single-pass',
            summary='noop', skills=['ce-simplify-code 1.0'], blocker=None,
        )), 'verified')
        rev2 = d.begin('code')
        self.assertEqual(d.review_action(rev2, self.report()), 'clean')
        d.advance('U2,U3')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'final_review.code_review')

        # Enter final-plan; negative V2R11-11: --from done before clean final review fails closed.
        self.assertEqual(d.final_scope(), 'required')
        final_ctx = d.load('scope')
        rev_final = d.begin('code')
        with self.assertRaisesRegex(ValueError, 'missing clean review receipt'):
            sd.prepare_stage_resume(d, resume_from='done')

        # Positive V2R11-11: land final-plan clean commit, crash before committed_code_result() publishes clean.json!
        with patch.object(d, 'committed_code_result', side_effect=KeyboardInterrupt('crash after commit')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', rev_final, self.report())
        self.assertNotEqual(d.head(), rev_final)
        self.assertNotEqual(d.load('clean'), ['final-plan', final_ctx['base'], d.head()])
        st_final = sd.stage_status(d)
        self.assertEqual(st_final['first_unverified_step'], 'done')
        self.assertTrue(st_final['fix_recovery']['pending_commit_replay'])
        # Negative V2R11-11: dirty tree after landed final-plan clean commit fails closed.
        Path('scratch.tmp').write_text('dirty\n')
        with self.assertRaisesRegex(ValueError, 'working tree must be clean'):
            sd.prepare_stage_resume(d, resume_from='done')
        Path('scratch.tmp').unlink()
        # Positive: prepare_stage_resume(d) publishes clean.json for final-plan and returns resume_from='done'!
        resumed_done = sd.prepare_stage_resume(d)
        self.assertEqual(resumed_done['resume_from'], 'done')
        self.assertEqual(d.load('clean'), ['final-plan', final_ctx['base'], d.head()])
        self.assertEqual(d.load('verified'), ['final-plan', final_ctx['base'], d.head()])

    def test_v2r10_simplify_skip_retires_resume_and_clean_commit_crash_reentry(self):
        self._start_module()
        ctx = d.load('scope')
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['w 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')

        # V2R10-8: simplify_skip() retires target='simplify' stage-resume so it cannot contaminate code_receipt.
        sd.record_stage_blocker(
            d, stage='modules.simplify', module='U1', category='environment_unavailable',
            reason='transient', base=ctx['base'],
        )
        sd.prepare_stage_resume(d, resume_from='simplify', note='checked simplify')
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertEqual(d.simplify_route(), 'skip')
        self.assertEqual(d.simplify_skip(), 'verified')
        self.assertFalse(d.file_for('stage-resume').exists())

        # Negative/defense-in-depth V2R10-8: even if an orphaned target='simplify' stage-resume existed,
        # record_stage_blocker for code_receipt must NOT copy its instructions onto stage-blocker.json.
        reviewed = d.begin('code')
        d.store('stage-resume', {'target': 'simplify', 'module': 'U1', 'base': ctx['base'], 'head': reviewed, 'note': 'orphan simplify'})
        with self.assertRaisesRegex(ValueError, 'unstructured code review'):
            d.review_receipt('code', reviewed, 'not json')
        self.assertNotIn('instructions', d.load('stage-blocker'))
        full_clean = {**self.report(), 'decisions': [], 'missing_tasks': [], 'prerequisites': []}
        d.supply_review(d.recovery_context(), full_clean)
        self.assertEqual(d.code_route(), 'review')
        clean_rep = d.review_receipt('code', reviewed, full_clean)

        # V2R10-10 & V2R10-11: interrupt clean code commit before os.replace (temp file) AND after commit
        # before committed_code_result().
        import journal_commit as jc
        real_finish_replace = jc.finish_replace_file
        def interrupt_before_replace(drv, path, pending, digest, content, prep, error, *, prefix=''):
            with pending.open('xb') as tmp:
                tmp.write(content)
            raise KeyboardInterrupt('crash before os.replace')

        with patch.object(d.rc, 'finish_replace_file', interrupt_before_replace):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', reviewed, clean_rep)
        intent = d.load('code-commit')
        mpath = d.modules_journal()
        m_pending = mpath.with_name('.execute-plan-modules-' + intent['prepare']['modules_id'] + '.tmp')
        self.assertTrue(m_pending.is_file())
        obs = sd.observe_git_state(d, base=ctx['base'])
        pub = d.rc.pending_fix_publication(d, ctx, obs)
        self.assertEqual(pub[0], 'modules.review_code.code_commit')
        # Negative V2R10-10: corrupted temp file must fail closed to unknown_state.
        saved_tmp = m_pending.read_bytes()
        m_pending.write_bytes(b'CORRUPTED')
        self.assertEqual(d.rc.pending_fix_publication(d, ctx, obs)[0], 'unknown_state')
        m_pending.write_bytes(saved_tmp)

        # Resume and land the commit, then simulate crash before committed_code_result() publishes clean.json!
        d.resume_code_commit()
        self.assertNotEqual(d.head(), reviewed)
        self.assertFalse(d.file_for('clean').exists())
        st = sd.stage_status(d)
        self.assertEqual(st['first_unverified_step'], 'modules.next_module')
        self.assertTrue(st['fix_recovery']['pending_commit_replay'])
        resumed = sd.prepare_stage_resume(d)
        self.assertEqual(resumed['resume_from'], 'modules.next_module')
        self.assertEqual(d.load('clean'), ['U1', ctx['base'], d.head()])
        self.assertEqual(d.load('verified'), ['U1', ctx['base'], d.head()])


class V2R10PlanReviewAndSwitchParityTests(ProviderSwitchTestBase):
    def _preview(self, runs, run_id=ROOT_RUN):
        return ps.inspect_switch(
            d, run_id, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )[0]

    def test_v2r10_3_plan_review_decision_resume_prompt_switch_and_retire(self):
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        d.begin('plan')
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_review', error='human decision required',
        )}
        sd.record_stage_failure_cli(d, ['review_plan.plan_review', '--question', 'Use OAuth or JWT?'])
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_review')

        # Negative: blocked before resume-stage across plan_route, workflow_stage, review_receipt, and inspect_switch.
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.plan_route()
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.workflow_stage('plan_review')
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.review_receipt('plan', d.head(), self._report())
        with self.assertRaisesRegex(ValueError, 'pending plan review decision'):
            self._preview(runs)
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d)

        # V2R11-1 & V2R11-12: dirty plan draft during plan_review is allowed (NOT a protected_path),
        # while a dirty non-plan file under plan_dir IS strictly rejected as protected.
        orig_plan_text = self.plan.read_text(encoding='utf-8')
        other_plan = self.plan.with_name('other-plan.md')
        other_plan.write_text('unauthorized\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'protected path'):
            sd.prepare_stage_resume(d, resume_from='plan_review', note='Use OAuth')
        other_plan.unlink()
        self.plan.write_text(orig_plan_text + '\nDecision: Use OAuth or JWT? => Use OAuth\n', encoding='utf-8')
        obs_dirty_plan = sb.observe_git_state(d, base=self.approved_rev)
        self.assertEqual(obs_dirty_plan['protected_paths'], [])
        resumed_dirty = sd.prepare_stage_resume(d, resume_from='plan_review', note='Use OAuth')
        self.assertEqual(resumed_dirty['resume_from'], 'review_plan.plan_review')
        self.assertIn('Use OAuth', d.workflow_stage('plan_review'))

        # V2R11-2 (Case A): crash after commit_review in finish('plan') for Round 1 findings must retire
        # stage-resume on plan_route() replay AND Round 2 clean tree (HEAD != INPUTS_REV) must not hit
        # false-positive protected_paths on resume / workflow_stage / inspect_switch (V2R11-1)!
        sha0 = d.head()
        findings_rep = d.review_receipt('plan', sha0, self._report(findings=['add auth detail']))
        with patch.object(d, '_retire_plan_commit_state', side_effect=KeyboardInterrupt('crash after commit')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('plan', sha0, findings_rep)
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertEqual(d.plan_route(), 'review')
        self.assertFalse(d.file_for('stage-resume').exists())
        sha1 = d.begin('plan')
        self.assertNotEqual(sha1, self.approved_rev)

        # V2R11-1 (Round 2+ clean tree) + V2R11-12 (plan_receipt switch carry positive & negative controls):
        sd.record_stage_failure_cli(d, ['review_plan.plan_review', '--question', 'Token TTL?'])
        sd.prepare_stage_resume(d, resume_from='plan_review', note='15m TTL')
        self.assertIn('15m TTL', d.workflow_stage('plan_review'))
        # Negative V2R11-12: stale plan-review HEAD on stage-resume fails closed in prepare_stage_resume.
        saved_sr = d.load('stage-resume')
        d.store('stage-resume', {**saved_sr, 'head': sha0})
        with self.assertRaisesRegex(ValueError, 'original plan review HEAD'):
            sd.prepare_stage_resume(d, resume_from='plan_review')
        d.store('stage-resume', saved_sr)
        # Trigger unstructured plan_receipt output -> answered plan_review instructions move onto stage-blocker!
        with self.assertRaisesRegex(ValueError, 'unstructured plan review'):
            d.review_receipt('plan', sha1, 'not json')
        # Negative V2R11-12: pending plan recovery without replacement fails prepare_stage_resume.
        with self.assertRaisesRegex(ValueError, 'supply a fresh review'):
            sd.prepare_stage_resume(d, resume_from='plan_review')
        # Negative V2R11-12: plan_receipt switch carry refuses wrong stage (review_plan.plan_review) or existing replacement.
        saved_plan_blocker = d.load('stage-blocker')
        d.store('stage-blocker', {**saved_plan_blocker, 'stage': 'review_plan.plan_review'})
        with self.assertRaisesRegex(ValueError, 'pending plan review decision'):
            self._preview(runs)
        d.store('stage-blocker', saved_plan_blocker)
        d.supply_review(d.recovery_context(), self._report())
        with self.assertRaisesRegex(ValueError, 'pending plan review decision'):
            self._preview(runs)
        d.file_for('replacement').unlink()
        # Positive V2R11-12 & V2R11-1 (Round 2+ plan_receipt switch carry): inspect_switch succeeds and seeds child!
        preview_plan = self._preview(runs)
        self.assertTrue(preview_plan['eligible'])
        self.assertIsNotNone(preview_plan['token'])
        _, result, sw_artifacts, sw_runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        with patch.dict(os.environ, ARTIFACTS_DIR=str(sw_artifacts), INPUTS_HOME=str(sw_runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', sw_runtime):
            child_prompt = d.workflow_stage('plan_review')
            self.assertIn('15m TTL', child_prompt)
            sha = d.head()
            rep = d.review_receipt('plan', sha, self._report())
            self.assertEqual(d.finish('plan', sha, rep), 'clean')
            self.assertFalse(d.file_for('stage-resume').exists())
            # Negative V2R11-1: once plan review concludes (size_modules), editing the plan draft IS protected!
            sizing_base = d.reviewed_sizing_base()
            self.plan.write_text(self.plan.read_text(encoding='utf-8') + '\npost-review edit\n', encoding='utf-8')
            self.assertIn(str(self.plan), sb.observe_git_state(d, base=sizing_base)['protected_paths'])
            d.git('checkout', '--', str(self.plan))

        # V2R11-2 (Case B): accept-plan replay after crash in _apply_plan_acceptance() must clear review_plan blocker!
        d.git('reset', '--hard', '-q', sha1)
        tok = d.acceptance_context()['token']
        d.accept_plan(tok, 'approved', 'Human', 'Agent')
        with patch.object(d, '_retire_plan_commit_state', side_effect=KeyboardInterrupt('crash after accept commit')):
            with self.assertRaises(KeyboardInterrupt):
                d.plan_route()
        self.assertTrue(d.file_for('stage-blocker').exists())
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertFalse(d.file_for('stage-blocker').exists())

    def test_v2r10_9_answered_review_decision_plus_unstructured_output_allows_switch(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        d.select()
        Path('feature.txt').write_text('v1\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'impl U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        reviewed = d.begin('code')
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_receipt', error='unstructured code review output',
        )}
        sd.record_stage_failure_cli(d, ['modules.review_code.code_review', '--question', 'Keep v1 API?'])
        # Negative: unanswered decision on code_receipt blocker must fail closed on switch.
        with self.assertRaisesRegex(ValueError, 'unstructured code review'):
            d.review_receipt('code', reviewed, 'not json')
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self._preview(runs)
        # Clear recovery/blocker, record answered decision, then trigger unstructured code_receipt output.
        d.file_for('recovery').unlink(missing_ok=True)
        sd.prepare_stage_resume(d, resume_from='review', note='Keep v1 API')
        with self.assertRaisesRegex(ValueError, 'unstructured code review'):
            d.review_receipt('code', reviewed, 'not json')

        # V2R11-4: preserved instructions on unknown_state code_receipt blocker MUST include resume-stage
        # in both stage-blocker.unblock_condition and rw.inspect_run()!
        self.assertIn('resume-stage --from review', d.load('stage-blocker')['unblock_condition'])
        ins_code_instr = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='modules.review_code.code_receipt',
                error=f'unstructured code review output (diagnostics: {d.file_for("stage-blocker")}); recovery: {d.file_for("recovery")}',
            )}),
        )
        joined_instr = ' '.join(ins_code_instr['recovery_options'])
        self.assertIn('supply-review', joined_instr)
        self.assertIn('resume-stage --from review', joined_instr)

        # Negative V2R11-12: code_receipt can_carry=False when stage != .code_receipt or replacement exists.
        saved_cb = d.load('stage-blocker')
        d.store('stage-blocker', {**saved_cb, 'stage': 'modules.review_code.code_review'})
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self._preview(runs)
        d.store('stage-blocker', saved_cb)
        d.supply_review(d.recovery_context(), self._report())
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self._preview(runs)
        d.file_for('replacement').unlink()

        # Positive: answered decision on code_receipt + recovery (no replacement) unblocks switch and seeds decision!
        preview = self._preview(runs)
        self.assertTrue(preview['eligible'])
        self.assertIsNotNone(preview['token'])
        _, result, sw_artifacts, sw_runtime = self._exec_and_seed_switch(
            runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        with patch.dict(os.environ, ARTIFACTS_DIR=str(sw_artifacts), INPUTS_HOME=str(sw_runtime),
                        INPUTS_SWITCH=result['switch_id']), patch.object(d, 'HOME', sw_runtime):
            self.assertEqual(d.begin('code'), reviewed)
            child_prompt = d.workflow_stage('code_review')
            self.assertIn('Keep v1 API?', child_prompt)
            self.assertIn('Keep v1 API', child_prompt)

    def test_v2r11_code_review_blocker_cleanup_note_preservation_and_inspect_run_e2e(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        d.select()
        Path('feature.txt').write_text('v1\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'impl U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        reviewed = d.begin('code')
        runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_review', error='transient timeout',
        )}

        # V2R11-10: resume-stage --from review --note on a non-decision blocker preserves operator note;
        # without --note, stage-resume is omitted.
        sd.record_stage_failure_cli(
            d, ['modules.review_code.code_review', '--category', 'environment_unavailable', '--retryable', 'true', '--reason', 'transient'],
        )
        sd.prepare_stage_resume(d, resume_from='review', note='Verify edge case X')
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertIn('Verify edge case X', d.workflow_stage('code_review'))
        sd.record_stage_failure_cli(
            d, ['modules.review_code.code_review', '--category', 'environment_unavailable', '--retryable', 'true', '--reason', 'transient'],
        )
        d.file_for('stage-resume').unlink(missing_ok=True)
        # Clear instructions so this tests the no-note negative control cleanly.
        b_clean = {k: v for k, v in d.load('stage-blocker').items() if k != 'instructions'}
        d.store('stage-blocker', b_clean)
        sd.prepare_stage_resume(d, resume_from='review')
        self.assertFalse(d.file_for('stage-resume').exists())

        # V2R11-5: human_decision_required on *.code_review (and continued_module_review.code_review) MUST be blocked
        # by review_receipt('code'); non-decision *.code_review blocker MUST be cleared so fix_code switch works!
        sd.record_stage_failure_cli(d, ['continued_module_review.code_review', '--question', 'Allow breaking change?'])
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.review_receipt('code', reviewed, self._report())
        d.file_for('stage-blocker').unlink()
        sd.record_stage_failure_cli(
            d, ['modules.review_code.code_review', '--category', 'environment_unavailable', '--retryable', 'true', '--reason', 'transient'],
        )
        rep_findings = d.review_receipt('code', reviewed, self._report(findings=['fix bug']))
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.review_action(reviewed, rep_findings), 'fix')
        self.assertTrue(self._preview(runs)['eligible'])
        d.file_for('fix-receipt').unlink()

        # V2R11-8 & V2R11-14: implementation_route() checks stage-blocker BEFORE recovered_report() so
        # rw.inspect_run() classifies co-occurring code recovery + human_decision_required blocker accurately!
        sd.record_stage_failure_cli(d, ['modules.review_code.code_review', '--question', 'Keep v1 API?'])
        with self.assertRaisesRegex(ValueError, 'unstructured code review'):
            d.review_receipt('code', reviewed, 'not json')
        with self.assertRaises(ValueError) as cm:
            d.implementation_route()
        err_msg = str(cm.exception)
        self.assertIn('diagnostics=', err_msg)
        ins_impl_route = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='modules.implementation_route', error=err_msg,
            )}),
        )
        self.assertEqual(ins_impl_route['notification_kind'], 'human_decision_required')
        self.assertEqual(ins_impl_route['decisions'], ['Keep v1 API?'])
        # End-to-end inspect_run on code_receipt with co-occurring recovery + human_decision_required blocker:
        ins_both = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='modules.review_code.code_receipt',
                error=f'unstructured code review output; recovery: {d.file_for("recovery")} (diagnostics: {d.file_for("stage-blocker")})',
            )}),
        )
        self.assertEqual(ins_both['notification_kind'], 'human_decision_required')
        self.assertEqual(ins_both['decision_source'], 'stage_blocker')
        self.assertIn('supply-review', ' '.join(ins_both['recovery_options']))
        self.assertIn('resume-stage --from review --note', ' '.join(ins_both['recovery_options']))
        # Negative V2R11-14 & V2R12-6: recovery.json decisions WITHOUT active stage-blocker must NOT instruct
        # resume-stage and MUST keep the code worktree clean/read-only (never "apply any required changes").
        d.file_for('stage-blocker').unlink()
        d.store('recovery', {**d.load('recovery'), 'report': self._report(decisions=['Only recovery question?'])})
        ins_rec_only = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='modules.review_code.code_receipt',
                error=f'review incomplete; recovery: {d.file_for("recovery")}',
            )}),
        )
        self.assertEqual(ins_rec_only['decision_source'], 'recovery_report')
        joined_rec_only = ' '.join(ins_rec_only['recovery_options'])
        self.assertNotIn('resume-stage', joined_rec_only)
        self.assertNotIn('apply any required changes', joined_rec_only)
        self.assertIn('read-only', joined_rec_only)

        # V2R12-1: co-occurring recovery.json + stage-blocker when pre-stage gating nodes
        # (implementation_route, code_route, review_method, plan_route) fail with diagnostics= only (no recovery marker).
        d.store('recovery', {'kind': 'code', 'sha': reviewed, 'scope': d.load('scope'), 'report': None, 'reason': 'unstructured', 'generation': 'g2'})
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'modules.review_code.code_receipt', 'module': 'U1',
            'category': 'human_decision_required', 'decision_questions': ['Keep v1 API?'], 'reason': 'Keep v1 API?',
        })
        for gate_node in ('modules.implementation_route', 'modules.review_code.code_route', 'modules.review_code.review_method'):
            ins_gate = rw.inspect_run(
                ROOT_RUN,
                archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                    ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                    first_node=gate_node,
                    error=f'resume blocked pending human decision; diagnostics={d.file_for("stage-blocker")}',
                )}),
            )
            self.assertIn('recovery', ins_gate['technical_details'], gate_node)
            joined_gate = ' '.join(ins_gate['recovery_options'])
            self.assertIn('supply-review', joined_gate, gate_node)
            self.assertIn('resume-stage --from review --note', joined_gate, gate_node)
        # Negative V2R12-1: stale recovery for a different module scope (U2) must NOT attach to U1 gate failure.
        d.store('recovery', {'kind': 'code', 'sha': reviewed, 'scope': {'scope': 'U2', 'base': d.load('scope')['base']},
                             'report': None, 'reason': 'unstructured', 'generation': 'g3'})
        ins_stale_rec = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='modules.implementation_route',
                error=f'resume blocked pending human decision; diagnostics={d.file_for("stage-blocker")}',
            )}),
        )
        self.assertNotIn('recovery', ins_stale_rec['technical_details'])

        # V2R11-4 (Part B), V2R11-6, V2R11-14, V2R12-1 (plan_route) & V2R12-13 (plan preserved instructions):
        d.store('recovery', {'kind': 'plan', 'sha': reviewed, 'scope': 'plan', 'report': None, 'reason': 'unstructured', 'generation': 'g1'})
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'review_plan.plan_receipt', 'module': 'plan',
            'category': 'human_decision_required', 'decision_questions': ['Plan Q?'], 'reason': 'Plan Q?',
        })
        for plan_node, err in (
            ('review_plan.plan_receipt', f'unstructured plan; recovery: {d.file_for("recovery")} (diagnostics: {d.file_for("stage-blocker")})'),
            ('review_plan.plan_route', f'resume blocked pending human decision; diagnostics={d.file_for("stage-blocker")}'),
        ):
            ins_plan_both = rw.inspect_run(
                ROOT_RUN,
                archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                    ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                    first_node=plan_node, error=err,
                )}),
            )
            self.assertEqual(ins_plan_both['notification_kind'], 'human_decision_required', plan_node)
            self.assertIn('recovery', ins_plan_both['technical_details'], plan_node)
            self.assertTrue(any('resume-stage --from plan_review --note' in opt and 'accept-plan' not in opt
                                for opt in ins_plan_both['recovery_options']), plan_node)
            self.assertTrue(any('accept-plan' in opt and 'do not run `resume-stage`' in opt and 'Decision:' in opt
                                for opt in ins_plan_both['recovery_options']), plan_node)
        # V2R12-13: kind=='plan' preserved instructions on unknown_state stage-blocker (both non-quota and quota).
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'review_plan.plan_receipt', 'module': 'plan',
            'category': 'unknown_state', 'decision_questions': [], 'reason': 'unstructured',
            'instructions': {'target': 'plan_review', 'module': 'plan', 'note': 'Use OAuth'},
        })
        ins_plan_instr = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='review_plan.plan_receipt',
                error=f'OpenAI quota exhausted; recovery: {d.file_for("recovery")} (diagnostics: {d.file_for("stage-blocker")})',
            )}),
        )
        joined_plan_instr = ' '.join(ins_plan_instr['recovery_options'])
        self.assertIn('resume-stage --from plan_review', joined_plan_instr)
        self.assertIn('switch-context', joined_plan_instr)
        self.assertTrue(any('accept-plan' in opt and 'do not run `resume-stage`' in opt
                            for opt in ins_plan_instr['recovery_options']))
        # V2R11-6: plan_route stale replacement populates technical_details['recovery'].
        ins_plan_route = rw.inspect_run(
            ROOT_RUN,
            archon_fn=self._fake_archon({ROOT_RUN: self._archon_run(
                ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
                first_node='review_plan.plan_route',
                error='review inputs changed; repeat recovery review',
            )}),
        )
        self.assertIn('recovery', ins_plan_route['technical_details'])
        self.assertIn('supply-review', ' '.join(ins_plan_route['recovery_options']))

    def test_v2r10_4_and_5_run_watch_blocker_pairing_and_cooccurring_recovery_options(self):
        marker_err = 'resume blocked; diagnostics=/tmp/execute-plan-stage-blocker.json'
        pairings = [
            ('modules.review_code.review_method', marker_err, 'modules.review_code.code_review', 'U1', 'U1'),
            ('final_review.review_method', marker_err, 'final_review.code_review', 'final-plan', 'final-plan'),
            ('review_plan.plan_review', 'agent failed', 'review_plan.plan_review', 'plan', None),
            ('review_plan.plan_receipt', marker_err, 'review_plan.plan_review', 'plan', None),
            ('modules.review_code.code_action', marker_err, 'modules.review_code.code_receipt', 'U1', 'U1'),
            ('modules.review_code.code_commit', marker_err, 'modules.review_code.code_receipt', 'U1', 'U1'),
            ('modules.review_code.code_receipt', marker_err, 'modules.review_code.code_review', 'U1', 'U1'),
        ]
        for stuck, err, b_stage, b_mod, scope in pairings:
            blocker = {'stage': b_stage, 'module': b_mod, 'category': 'human_decision_required', 'decision_questions': ['Q?']}
            self.assertTrue(rw.stage_blocker_applies(stuck, err, blocker, current_scope=scope),
                            f'expected True for {stuck} vs {b_stage}')
        # Negative: driver-gated review_method without diagnostics marker must NOT match stale blocker.
        self.assertFalse(rw.stage_blocker_applies(
            'modules.review_code.review_method', 'unrelated git crash',
            {'stage': 'modules.review_code.code_review', 'module': 'U1', 'category': 'human_decision_required'},
            current_scope='U1',
        ))
        # Negative: cross-namespace plan blocker must NOT match module node.
        self.assertFalse(rw.stage_blocker_applies(
            'modules.review_code.code_receipt', marker_err,
            {'stage': 'review_plan.plan_review', 'module': 'plan', 'category': 'human_decision_required'},
            current_scope='U1',
        ))

        # V2R10-5: co-occurring recovery.json + human_decision_required stage-blocker must instruct BOTH steps
        # and keep the reviewed code worktree read-only.
        opts = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_receipt', marker_err, 'failed',
            recovery_active={'kind': 'code', 'report': None},
            stage_blocker_active={'stage': 'modules.review_code.code_receipt', 'category': 'human_decision_required'},
            has_decisions=True, decision_source='stage_blocker',
        )
        joined = ' '.join(opts)
        self.assertIn('supply-review', joined)
        self.assertIn('resume-stage --from review --note', joined)
        self.assertIn('read-only', joined)
        # Also verify stage_blockers.default_unblock_condition matches for code_receipt + human_decision_required.
        unblock = sb.default_unblock_condition(
            'human_decision_required', {'protected_paths': [], 'dirty': False, 'commits_ahead': 1},
            stage='modules.review_code.code_receipt', resume_from='modules.review_code', questions=['Keep v1?'],
        )
        self.assertIn('supply-review', unblock)
        self.assertIn('resume-stage --from review --note', unblock)

    def test_v2r12_plan_acceptance_blocker_decisions_pre_partition_commits_and_plan_start_atomicity(self):
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        sha0 = d.begin('plan')
        self.assertIsNone(d.load('plan-start')['report'])

        # V2R12-7: rejected review_receipt('plan') on active decision blocker must NOT mutate plan-start.json!
        sd.record_stage_failure_cli(d, ['review_plan.plan_review', '--question', 'Use OAuth or SAML?'])
        # V2R33-3 (V2R33-REL-3): Pre-partition review_plan.plan_review MUST fail closed on drifted plan-start HEAD
        # AND on non-ancestor INPUTS_REV (in classify_run_state, stage_status, prepare_stage_resume, and begin('plan'))!
        import stage_state as st_state_plan
        saved_plan_start_v33 = d.load('plan-start')
        saved_plan_blk_v33 = d.load('stage-blocker')
        d.git('commit', '--allow-empty', '-qm', 'stray commit during plan review')
        try:
            self.assertEqual(st_state_plan.classify_run_state(d, sb.observe_git_state(d)).resume_from, 'unknown_state')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
            with self.assertRaisesRegex(ValueError, 'unknown_state'):
                sd.prepare_stage_resume(d, resume_from='plan_review', note='Use OAuth')
            # Direct defense-in-depth check inside prepare_stage_resume(target=='review_plan.plan_review')
            with patch.object(sd, 'determine_resume_from', return_value='review_plan.plan_review'):
                with self.assertRaisesRegex(ValueError, 'HEAD changed during unfinished plan review'):
                    sd.prepare_stage_resume(d, resume_from='plan_review', note='Use OAuth')
            # Orphan commit not descended from INPUTS_REV with plan-start.json absent -> unknown_state & begin('plan') fails!
            d.file_for('plan-start').unlink()
            cur_br_plan = d.git('branch', '--show-current')
            d.git('checkout', '--orphan', 'orphan-plan-v33', '-q')
            Path('orphan_plan.txt').write_text('x\n', encoding='utf-8')
            d.git('add', 'orphan_plan.txt')
            d.git('commit', '-qm', 'orphan plan commit')
            orphan_plan_sha = d.head()
            d.git('checkout', '-B', cur_br_plan, orphan_plan_sha, '-q')
            d.git('branch', '-D', 'orphan-plan-v33')
            self.assertEqual(st_state_plan.classify_run_state(d, sb.observe_git_state(d)).resume_from, 'unknown_state')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
            with self.assertRaisesRegex(ValueError, 'HEAD is not descended from approved revision'):
                d.begin('plan')
            with patch.object(sd, 'determine_resume_from', return_value='review_plan.plan_review'):
                with self.assertRaisesRegex(ValueError, 'HEAD is not descended from approved revision'):
                    sd.prepare_stage_resume(d, resume_from='plan_review', note='Use OAuth')
        finally:
            d.git('reset', '--hard', '-q', sha0)
            d.store('plan-start', saved_plan_start_v33)
            d.store('stage-blocker', saved_plan_blk_v33)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_review')
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.review_receipt('plan', sha0, self._report())
        self.assertIsNone(d.load('plan-start')['report'])

        # V2R12-2: acceptance_context() must surface stage-blocker human_decision_required questions and
        # accept_plan() must fail closed until Decision: <q> => <answer> is recorded in the plan draft!
        acc_ctx = d.acceptance_context()
        self.assertEqual(acc_ctx['decisions'], {'Use OAuth or SAML?': None})
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            d.accept_plan(acc_ctx['token'], 'accept risks', 'Human', 'Agent')
        # Also verify when co-occurring with unstructured plan_receipt recovery.json (report=None).
        with self.assertRaisesRegex(ValueError, 'unstructured plan review'):
            d.review_receipt('plan', sha0, 'not json')
        # V2R12-13: check plan_receipt unblock_condition includes resume-stage --from plan_review.
        self.assertIn('resume-stage --from plan_review --note', d.load('stage-blocker')['unblock_condition'])
        acc_ctx2 = d.acceptance_context()
        self.assertEqual(acc_ctx2['decisions'], {'Use OAuth or SAML?': None})
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            d.accept_plan(acc_ctx2['token'], 'accept risks', 'Human', 'Agent')

        # Record explicit Decision answer in plan draft -> acceptance_context resolves it and accept_plan succeeds!
        self.plan.write_text(
            self.plan.read_text(encoding='utf-8') + '\nDecision: Use OAuth or SAML? => Use OAuth\n',
            encoding='utf-8',
        )
        acc_ctx3 = d.acceptance_context()
        self.assertEqual(acc_ctx3['decisions'], {'Use OAuth or SAML?': 'Use OAuth'})
        d.accept_plan(acc_ctx3['token'], 'accept risks', 'Human', 'Agent')
        # V2R13-15: once acceptance.json is recorded (before acceptance-commit exists), stage_status and
        # prepare_stage_resume report pending acceptance replay (even if a prior plan-commit.json exists).
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_route')
        self.assertTrue(sd.stage_status(d)['fix_recovery']['pending_commit_replay'])
        with self.assertRaisesRegex(ValueError, 'Recorded plan acceptance is pending'):
            sd.prepare_stage_resume(d)
        # V2R30-4 (R-2): recorded acceptance.json without acceptance-commit MUST validate live context read-only!
        saved_plan_before_acc_drift = self.plan.read_bytes()
        self.plan.write_bytes(saved_plan_before_acc_drift + b'\nunauthorized post-accept edit\n')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        self.assertFalse(sd.stage_status(d)['fix_recovery']['pending_commit_replay'])
        self.plan.write_bytes(saved_plan_before_acc_drift)
        unrel_acc = Path('unrelated_post_accept.tmp')
        unrel_acc.write_text('dirty\n', encoding='utf-8')
        try:
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        finally:
            unrel_acc.unlink()
        saved_acc_bytes = d.file_for('acceptance').read_bytes()
        d.file_for('acceptance').write_text('{corrupt', encoding='utf-8')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        d.file_for('acceptance').write_bytes(saved_acc_bytes)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_route')
        # V2R31-8 (T-3): acceptance.json recorded with non-null failure payload MUST forward ctx.get('failure') read-only!
        import review_commits as rc
        d.file_for('acceptance').unlink()
        fail_payload = {'node_id': 'review_plan.plan_receipt', 'reason': 'review incomplete or blocked'}
        acc_ctx_fail = d.acceptance_context(fail_payload)
        self.assertEqual(acc_ctx_fail['failure'], fail_payload)
        d.accept_plan(acc_ctx_fail['token'], 'accept with failure payload', 'Human', 'Agent', failure=fail_payload)
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_route')
        self.assertTrue(sd.stage_status(d)['fix_recovery']['pending_commit_replay'])
        self.plan.write_bytes(saved_plan_before_acc_drift + b'\ndrift after failure accept\n')
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
        self.plan.write_bytes(saved_plan_before_acc_drift)
        d.file_for('acceptance').write_bytes(saved_acc_bytes)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_route')

        # V2R33-1: When replacement.json + acceptance.json coexist and the plan draft drifts at unchanged HEAD,
        # _apply_plan_acceptance wraps pre-commit validation errors with GIT_FAILURE_MARKER (never double-wrapped)
        # so run_watch.inspect_run / classify_pending_commit_intent classifies drift as 'hook_or_drift'!
        import linked_run as lr
        d.file_for('acceptance').unlink()
        rc_tok_p = d.recovery_context()
        d.supply_review(rc_tok_p, self._report())
        acc_ctx_repl = d.acceptance_context()
        d.accept_plan(acc_ctx_repl['token'], 'accept with replacement', 'Human', 'Agent')
        self.plan.write_bytes(saved_plan_before_acc_drift + b'\ndrift with replacement\n')
        with self.assertRaises(ValueError) as cm_repl_drift:
            d.plan_route()
        err_repl_drift = str(cm_repl_drift.exception)
        self.assertIn('review inputs changed; repeat recovery review', err_repl_drift)
        self.assertIn(lr.GIT_FAILURE_MARKER, err_repl_drift)
        self.assertEqual(err_repl_drift.count(lr.GIT_FAILURE_MARKER), 1)
        self.assertTrue(lr.is_prepared_commit_drift_error(err_repl_drift))
        self.assertEqual(
            lr.classify_pending_commit_intent(
                {}, d.head(), blocker_unknown_state=lr.is_prepared_commit_drift_error(err_repl_drift),
                acceptance_pending=(True, d.load('acceptance')),
            ),
            'hook_or_drift',
        )
        self.plan.write_bytes(saved_plan_before_acc_drift)
        d.file_for('replacement').unlink(missing_ok=True)
        d.file_for('acceptance').write_bytes(saved_acc_bytes)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_route')

        # V2R28-2, V2R28-3 & V2R28-4 (T-1): Interrupt initial acceptance commit right after store (BEFORE git add -- plan),
        # verify GIT_FAILURE_MARKER wrapping, original_index read-only parity, draft drift + replay GIT_FAILURE_MARKER,
        # and post-stage index drift (git reset HEAD -- plan)!
        import journal_commit as jc
        orig_store_acc = d.store
        def _stop_initial_acc(key, value):
            orig_store_acc(key, value)
            if key == 'acceptance-commit' and isinstance(value, dict) and 'prepare' in value:
                raise OSError('disk full during initial acceptance')
        with patch.object(d, 'store', side_effect=_stop_initial_acc):
            with self.assertRaisesRegex(ValueError, lr.GIT_FAILURE_MARKER) as cm_init_acc:
                d.plan_route()
        self.assertIn('disk full during initial acceptance', str(cm_init_acc.exception))
        self.assertTrue(d.file_for('acceptance-commit').exists())
        # Pre-git-add-plan state (index == original_index, digest == before) MUST validate as replayable!
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        # Mutating plan draft MUST fail closed in pending_pre_partition_publication AND wrap plan_route() replay with GIT_FAILURE_MARKER!
        acc_plan_saved = self.plan.read_bytes()
        self.plan.write_bytes(acc_plan_saved + b'\ndrifted acceptance draft\n')
        res_acc_drift = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_acc_drift[0], 'unknown_state')
        self.assertIn('Restore the matching prepared plan acceptance artifacts', res_acc_drift[1])
        with self.assertRaisesRegex(ValueError, lr.GIT_FAILURE_MARKER):
            d.plan_route()
        self.plan.write_bytes(acc_plan_saved)

        # V2R12-3, V2R12-5 & V2R13-3 (T-1): real mid-prepare interruption inside journal_commit.os.link
        # leaves <plan_dir>/.execute-plan-<journal_id>.tmp on disk; observe_git_state must NOT flag it!
        with patch.object(jc.os, 'link', side_effect=KeyboardInterrupt('crash after temp write')):
            with self.assertRaises(KeyboardInterrupt):
                d.plan_route()
        self.assertTrue(d.file_for('acceptance-commit').exists())
        acc_jid = d.load('acceptance-commit')['prepare']['journal_id']
        acc_tmp = self.plan.with_name(f'.execute-plan-{acc_jid}.tmp')
        self.assertTrue(acc_tmp.is_file())
        self.assertEqual(sb.observe_git_state(d)['protected_paths'], [])
        # Negative: unrelated untracked file in plan_dir IS still flagged in protected_paths!
        rogue = self.plan.with_name('rogue.tmp')
        rogue.write_text('rogue\n', encoding='utf-8')
        self.assertIn(str(rogue), sb.observe_git_state(d)['protected_paths'])
        rogue.unlink()
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_commit')
        with self.assertRaisesRegex(ValueError, 'replay the prepared plan acceptance commit'):
            sd.prepare_stage_resume(d)
        # V2R28-3 (M-2 case 1): interrupt after staging both plan & plan-review.md, then unstage plan -> unknown_state!
        with patch.object(rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt('crash after stage')):
            with self.assertRaises(KeyboardInterrupt):
                d.plan_route()
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        acc_rev_j = self.plan.with_name(self.plan.stem + '-review.md')
        d.git('reset', '-q', 'HEAD', '--', str(self.plan))
        res_acc_idx_drift = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_acc_idx_drift[0], 'unknown_state')
        self.assertIn('index changed since preparation', res_acc_idx_drift[1])
        # V2R29-3 (T-2): reset BOTH plan & plan-review.md so index == original_index while journal is at prep['after'] -> unknown_state!
        d.git('reset', '-q', 'HEAD', '--', str(acc_rev_j))
        res_acc_orig_idx = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_acc_orig_idx[0], 'unknown_state')
        self.assertIn('index changed since preparation', res_acc_orig_idx[1])
        with self.assertRaisesRegex(ValueError, lr.GIT_FAILURE_MARKER):
            d.plan_route()
        d.git('add', '--', str(self.plan), str(acc_rev_j))
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        # V2R29-2 (T-1, exp_blob is not None): stage wrong bytes for plan-review.md then restore prep['after'] on disk -> staged blob mismatch!
        acc_rev_saved = acc_rev_j.read_bytes()
        acc_rev_j.write_bytes(acc_rev_saved + b'\nstale staged bytes\n')
        d.git('add', '--', str(acc_rev_j))
        acc_rev_j.write_bytes(acc_rev_saved)
        res_acc_blob = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_acc_blob[0], 'unknown_state')
        self.assertIn('staged blob changed since preparation', res_acc_blob[1])
        d.git('add', '--', str(acc_rev_j))
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        # Hook-interrupted acceptance-commit ('prepare' removed, parent == HEAD) -> unknown_state!
        saved_acc_intent = d.load('acceptance-commit')
        d.store('acceptance-commit', {k: v for k, v in saved_acc_intent.items() if k != 'prepare'})
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        with self.assertRaisesRegex(ValueError, 'plan acceptance commit hook may have run'):
            sd.prepare_stage_resume(d)
        d.store('acceptance-commit', saved_acc_intent)

        # Replay acceptance commit to land it -> plan_route() AND idempotent plan_loop_result() both pass!
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.plan_loop_result(), 'accepted_by_human')

        # V2R12-4: once plan review concluded at sizing_base S0, committed edits to plan or plan-review.md by
        # an untrusted size_modules worker MUST be flagged in protected_paths!
        s0 = d.reviewed_sizing_base()
        self.plan.write_text(self.plan.read_text(encoding='utf-8') + '\nunauthorized sizing commit\n', encoding='utf-8')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'untrusted size_modules edit')
        obs_s1 = sb.observe_git_state(d, base=s0)
        self.assertIn(str(self.plan), obs_s1['protected_paths'])
        d.git('reset', '--hard', '-q', s0)

        # V2R12-5 & V2R13-17 (partition-commit mid-prepare): dirty modules journal during mid-prepare
        # partition-commit must NOT be flagged as protected_paths; an invalid dirty checkout MUST report
        # unknown_state consistently across stage_status, fix_recovery.next_action, and prepare_stage_resume!
        groups = {'modules': [{'refs': ['U1', 'U5', 'U2'], 'reason': 'single', 'acceptance': 'all ok'}]}
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt('crash after write')):
            with self.assertRaises(KeyboardInterrupt):
                d.prepare(groups, s0)
        self.assertTrue(d.file_for('partition-commit').exists())
        self.assertEqual(sb.observe_git_state(d)['protected_paths'], [])
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'size_modules')
        with self.assertRaisesRegex(ValueError, 'replay the prepared partition commit'):
            sd.prepare_stage_resume(d)
        # V2R13-17 negative: unrelated dirty file makes plan_review_done(d) False -> unknown_state everywhere!
        Path('stray.txt').write_text('stray\n', encoding='utf-8')
        bad_st = sd.stage_status(d)
        self.assertEqual(bad_st['first_unverified_step'], 'unknown_state')
        self.assertFalse(bad_st['fix_recovery']['pending_commit_replay'])
        self.assertNotIn('Resume the workflow to replay', bad_st['fix_recovery']['next_action'])
        with self.assertRaisesRegex(ValueError, 'does not match a concluded clean plan checkout'):
            sd.prepare_stage_resume(d)
        Path('stray.txt').unlink()
        # Finish partition on this 1-module plan to also test V2R12-15 (single-module target='done' resume!).
        d.prepare(groups, s0)
        d.select()
        Path('feature.txt').write_text('done\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'impl single module')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        rev_m = d.begin('code')
        self.assertEqual(d.review_action(rev_m, self._report()), 'clean')
        d.advance('U1,U5,U2')
        # V2R12-15: positive single-module done resume + negative wrong-HEAD control!
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'done')
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'done')
        Path('extra.txt').write_text('extra\n')
        d.git('add', 'extra.txt')
        d.git('commit', '-qm', 'diverge from resolved head')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        with self.assertRaisesRegex(ValueError, 'unknown_state'):
            sd.prepare_stage_resume(d, resume_from='done')
        with patch.object(sd, 'determine_resume_from', return_value='done'):
            with self.assertRaisesRegex(ValueError, 'not complete'):
                sd.prepare_stage_resume(d, resume_from='done')

    def test_v2r12_code_commit_replay_retirement_and_review_receipt_crash_ordering(self):
        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        d.select()
        Path('feature.txt').write_text('v1\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'impl U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        h0 = d.begin('code')

        # V2R12-12: crash inside review_receipt('code', ..., 'not json') BEFORE record_stage_blocker runs must
        # ALREADY have persisted recovery.json and unlinked stale replacement.json!
        with self.assertRaisesRegex(ValueError, 'unstructured code review'):
            d.review_receipt('code', h0, 'not json')
        d.supply_review(d.recovery_context(), self._report())
        self.assertTrue(d.file_for('replacement').exists())
        with patch.object(sd, 'record_stage_blocker', side_effect=KeyboardInterrupt('crash before blocker')):
            with self.assertRaises(KeyboardInterrupt):
                d.review_receipt('code', h0, 'still not json')
        self.assertFalse(d.file_for('replacement').exists())
        self.assertIsNotNone(d.recovery_context())
        # Supply clean replacement and clear blocker/recovery.
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.file_for('recovery').unlink(missing_ok=True)

        # V2R12-8: crash inside finish('code', ...) right after commit_review() lands a fix commit (H0 -> H1),
        # leaving stale H0 stage-resume, stage-blocker, fix-receipt, fix-evidence, and review-patch on disk.
        rep_fix = self._report(findings=['improve feature'])
        self.assertEqual(d.review_action(h0, rep_fix), 'fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='keep interface')
        Path('feature.txt').write_text('v2\n')
        d.check_fix(h0, make_fix_receipt(
            evidence='updated feature',
            verification_evidence=[make_entry(target='U1', exception='trivial txt')],
        ))
        # Seed parent-bound review-patch, partial-review, switch-evidence, stage-blocker, and stage-resume.
        d.store('partial-review', {'head': h0, 'scope': 'U1', 'base': d.load('scope')['base'], 'kind': 'code'})
        d.store('switch-evidence', {'partial_review': {'head': h0}, 'patch_sha256': d.load('review-patch')['patch_sha256']})
        d.store('stage-resume', {
            'target': 'fix_code', 'module': 'U1', 'base': d.load('scope')['base'],
            'head': h0, 'note': 'keep interface',
        })
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'modules.fix_code', 'module': 'U1',
            'category': 'environment_unavailable', 'reason': 'old',
            'observed_git': {'head': h0, 'base': d.load('scope')['base']},
            'retry_policy': {'safe_to_retry': False},
        })
        with patch.object(d, '_retire_code_commit_state', side_effect=KeyboardInterrupt('crash before retire')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', h0, rep_fix, 'updated feature')
        h1 = d.head()
        self.assertNotEqual(h1, h0)
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertTrue(d.file_for('fix-receipt').exists())
        self.assertTrue(d.file_for('review-patch').exists())
        # V2R13-6: Replaying implementation_route() must retire all H0 artifacts INCLUDING review-patch/partial-review/switch-evidence!
        self.assertEqual(d.implementation_route(), 'review')
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertFalse(d.file_for('fix-receipt').exists())
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertFalse(d.file_for('review-patch').exists())
        self.assertFalse(d.file_for('partial-review').exists())
        self.assertFalse(d.file_for('switch-evidence').exists())
        self.assertEqual(d.code_route(), 'review')

        # V2R13-18 (T-2): Exercise _retire_code_commit_state(parent_sha=h0) directly via code_route() WITHOUT
        # fix_cp short-circuiting so parent_sha != h1 filtering is actually executed on live H1 artifacts!
        d.prepare_review_patch(d.load('scope'), h1)
        d.store('partial-review', {'head': h1, 'scope': 'U1', 'base': d.load('scope')['base'], 'kind': 'code'})
        d.store('switch-evidence', {'partial_review': {'head': h1}, 'patch_sha256': d.load('review-patch')['patch_sha256']})
        d.store('stage-resume', {
            'target': 'code_review', 'module': 'U1', 'base': d.load('scope')['base'],
            'head': h1, 'note': 'round 2 review note',
        })
        with patch.object(d, '_replay_code_commit_if_needed', wraps=d._replay_code_commit_if_needed) as replay_spy:
            self.assertEqual(d.code_route(), 'review')
            self.assertEqual(replay_spy.call_count, 1)
        self.assertTrue(d.file_for('review-patch').exists())
        self.assertEqual(d.load('review-patch')['reviewed_head'], h1)
        self.assertTrue(d.file_for('partial-review').exists())
        self.assertTrue(d.file_for('switch-evidence').exists())
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertEqual(d.load('stage-resume')['head'], h1)
        d.file_for('stage-resume').unlink()

        # V2R13-7: Dirty Round-2 fix checkout with active stage-blocker MUST surface the formatted blocker
        # (with diagnostics=) from code_route() instead of failing on the superseded Round-1 code-commit.json!
        rep_fix2 = self._report(findings=['second tweak'])
        self.assertEqual(d.review_action(h1, rep_fix2), 'fix')
        Path('feature.txt').write_text('v3 dirty\n')
        sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='human_decision_required',
            reason='Pick format', questions=['JSON or TOML?'], base=d.load('scope')['base'], head=h1,
        )
        with self.assertRaisesRegex(ValueError, 'diagnostics='):
            d.code_route()
        sd.prepare_stage_resume(d, resume_from='fix', note='JSON')
        self.assertEqual(d.code_route(), 'fix')
        self.assertTrue(d.file_for('fix-receipt').exists())
        self.assertEqual(d.load('stage-resume')['head'], h1)

        # V2R13-2: Mid-prepare code-commit at H1 with active fix_code stage-resume at H1 must replay
        # BEFORE reading fix_cp (no stale worktree_digest crash, and no stale fix_cp after H1->H2!).
        d.check_fix(h1, make_fix_receipt(
            evidence='json format',
            verification_evidence=[make_entry(target='U1', exception='trivial txt')],
        ))
        sd.prepare_stage_resume(d, resume_from='fix', note='JSON')
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt('crash mid-prepare code')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', h1, rep_fix2, 'json format')
        self.assertTrue(d._has_pending_code_commit())
        # Add an unretired non-H1 blocker to prove stale fix_cp does NOT bypass check_blocking_before_stage!
        d.store('stage-blocker', {
            'status': 'blocked', 'stage': 'modules.fix_code', 'module': 'U1',
            'category': 'environment_unavailable', 'category_label': '环境不可用',
            'reason': 'post-replay blocker', 'attempt': 1, 'resume_from': 'modules.fix_code',
            'decision_questions': [], 'unblock_condition': 'inspect',
            'observed_git': {'head': 'unknown', 'base': d.load('scope')['base'],
                             'commits_ahead': 0, 'dirty': False, 'changed_paths': [], 'protected_paths': []},
            'retry_policy': {'safe_to_retry': False},
        })
        with self.assertRaisesRegex(ValueError, 'post-replay blocker'):
            d.implementation_route()
        self.assertNotEqual(d.head(), h1)
        self.assertFalse(d.file_for('stage-resume').exists())

    def test_v2r13_plan_commit_temp_exhausted_snapshot_acceptance_cli_and_watch_decisions(self):
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        sha0 = d.begin('plan')

        # V2R13-12: Pre-stop draft Decision line written before human_decision_required stage-blocker
        # MUST NOT self-answer in plan_acceptance.context()!
        self.plan.write_text(
            self.plan.read_text(encoding='utf-8') + '\nDecision: Use OAuth or SAML? => Use OAuth\n',
            encoding='utf-8',
        )
        b_plan = sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='human_decision_required',
            reason='need auth decision', questions=['Use OAuth or SAML?'], base=sha0, head=sha0,
        )
        self.assertIn('plan_snapshot', b_plan)
        self.assertEqual(d.acceptance_context()['decisions'], {'Use OAuth or SAML?': None})

        # V2R13-14: Co-occurring recovery.report.decisions AND stage-blocker.decision_questions MUST both
        # appear in run_watch.inspect_run()['decisions']!
        with self.assertRaises(ValueError):
            d.review_receipt('plan', sha0, self._report(
                coverage_complete=False, blockers=['review blocked'], decisions=['Review Q1?'],
            ))
        artifacts_dir = self.parent_artifacts
        art_err = f"resume blocked pending human decision; diagnostics={artifacts_dir / 'execute-plan-stage-blocker.json'}"
        run_rec = self._archon_run(
            ROOT_RUN, artifacts=artifacts_dir, home=self.parent_home,
            first_node='review_plan.plan_route', error=art_err,
        )
        inspected = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: run_rec}))
        self.assertEqual(inspected['decisions'], ['Review Q1?', 'Use OAuth or SAML?'])

        # V2R13-13: acceptance_cli.stopped() MUST accept blocker-stopped plan_route/plan_method/plan_receipt
        # and REJECT plan_commit (and run_watch must not recommend accept-plan on plan_commit)!
        import acceptance_cli as acli
        for node_id in ('review_plan.plan_route', 'review_plan.plan_method', 'review_plan.plan_receipt'):
            rec = {
                'first_failed_node': node_id,
                'nodes': [
                    {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                    {'node_id': node_id, 'state': 'failed', 'error': art_err},
                ],
            }
            self.assertEqual(acli.stopped(run_rec, rec, artifacts_dir)['node_id'], node_id)
        commit_rec = {
            'first_failed_node': 'review_plan.plan_commit',
            'nodes': [
                {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                {'node_id': 'review_plan.plan_commit', 'state': 'failed', 'error': art_err},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_rec, commit_rec, artifacts_dir)
        commit_run = self._archon_run(
            ROOT_RUN, artifacts=artifacts_dir, home=self.parent_home,
            first_node='review_plan.plan_commit', error=art_err,
        )
        commit_insp = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: commit_run}))
        self.assertFalse(any('accept-plan' in opt for opt in commit_insp['recovery_options']))

        # V2R13-3 & V2R13-15 (plan-commit branches): real mid-prepare plan-commit temp file is exempt from
        # protected_paths, and exhausted landed plan-commit sets pending_commit_replay=False!
        d.file_for('stage-blocker').unlink()
        d.file_for('recovery').unlink()
        d.file_for('replacement').unlink(missing_ok=True)
        import hashlib
        d.store('plan-start', {
            'sha': sha0, 'report': self._report(findings=['fix plan']),
            'blob': d.git('hash-object', '--', str(self.plan)),
            'text': self.plan.read_text(encoding='utf-8'),
            'raw_sha256': hashlib.sha256(self.plan.read_bytes()).hexdigest(),
            'mode': self.plan.stat().st_mode, 'git_mode': d.plan_git_mode(self.plan),
        })
        import journal_commit as jc
        with patch.object(jc.os, 'link', side_effect=KeyboardInterrupt('crash plan-commit temp')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('plan', sha0, self._report(findings=['fix plan']))
        p_jid = d.load('plan-commit')['prepare']['journal_id']
        self.assertTrue(self.plan.with_name(f'.execute-plan-{p_jid}.tmp').is_file())
        self.assertEqual(sb.observe_git_state(d)['protected_paths'], [])
        # V2R28-7 (T-4) & V2R28-3 (M-2 case 3): result=='again' plan-commit validates cleanly, fails closed on
        # plan-draft drift AND on staging wrong journal bytes while disk is still at before!
        import review_commits as rc
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        saved_again_plan = self.plan.read_bytes()
        self.plan.write_bytes(saved_again_plan + b'\ndrifted again draft\n')
        res_again_draft = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_again_draft[0], 'unknown_state')
        self.assertIn('plan draft changed since preparation', res_again_draft[1])
        self.plan.write_bytes(saved_again_plan)
        p_rev_j = self.plan.with_name(self.plan.stem + '-review.md')
        p_rev_j.write_text('wrong staged journal\n', encoding='utf-8')
        d.git('add', '--', str(p_rev_j))
        p_rev_j.unlink()
        res_again_idx = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_again_idx[0], 'unknown_state')
        self.assertIn('index changed since preparation', res_again_idx[1])
        d.git('reset', '-q', 'HEAD', '--', str(p_rev_j))
        # Land the plan commit and simulate max_iterations exhaustion -> pending_commit_replay=False!
        self.assertEqual(d.plan_route(), 'review')  # non-exhausted replay finishes and unlinks plan-commit
        # Recreate exhausted landed plan-commit state to verify stage_status + pending_commit_replay=False,
        # AND V2R30-3 (R-1) read-only HEAD/worktree/plan-round verification for landed plan-commit (again)!
        h_landed = d.head()
        landed_tree = d.git('rev-parse', f'{h_landed}^{{tree}}')
        landed_plan_intent = {
            'parent': sha0, 'tree': landed_tree, 'result': 'again',
            'subject': 'plan review (plan): apply findings',
        }
        d.store('plan-round', {'sha': sha0, 'number': d.plan_max_iterations()})
        d.store('plan-commit', landed_plan_intent)
        st_ex = sd.stage_status(d)
        self.assertEqual(st_ex['first_unverified_step'], 'review_plan.plan_result')
        self.assertFalse(st_ex['fix_recovery']['pending_commit_replay'])
        self.assertIn('acceptance-context', st_ex['fix_recovery']['next_action'])
        self.assertNotEqual(h_landed, sha0)
        # Exhausted round allows plan draft edit, rejects unrelated dirty file, corrupt plan-round, and missing tree!
        saved_ex_plan = self.plan.read_bytes()
        self.plan.write_bytes(saved_ex_plan + b'\nDecision: resolve => ok\n')
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_result')
        self.plan.write_bytes(saved_ex_plan)
        unrel_ex = Path('unrelated_ex.tmp')
        unrel_ex.write_text('dirty\n', encoding='utf-8')
        try:
            self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
            # V2R31-6 (T-1): unrelated STAGED path under allow_dirty_paths -> unknown_state!
            d.git('add', str(unrel_ex))
            self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
            d.git('reset', '-q', 'HEAD', '--', str(unrel_ex))
        finally:
            unrel_ex.unlink(missing_ok=True)
        # V2R31-6 (T-1): unrelated UNSTAGED tracked-file modification under allow_dirty_paths -> unknown_state!
        cfg_ex = Path('.execute-plan/config.toml')
        saved_cfg_ex = cfg_ex.read_bytes()
        cfg_ex.write_bytes(saved_cfg_ex + b'\n# unrelated tracked edit\n')
        try:
            self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
        finally:
            cfg_ex.write_bytes(saved_cfg_ex)
        # V2R31-6 (T-1): missing tree, mismatched non-empty tree, mismatched non-empty subject, mismatched parent -> unknown_state!
        for bad_plan_intent in (
            {k: v for k, v in landed_plan_intent.items() if k != 'tree'},
            {**landed_plan_intent, 'tree': 'a' * 40},
            {**landed_plan_intent, 'subject': 'wrong plan review subject'},
            {**landed_plan_intent, 'parent': 'b' * 40},
        ):
            d.store('plan-commit', bad_plan_intent)
            self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
        d.store('plan-commit', landed_plan_intent)
        saved_pr_bytes = d.file_for('plan-round').read_bytes()
        d.file_for('plan-round').write_text('{bad json', encoding='utf-8')
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
        d.file_for('plan-round').write_bytes(saved_pr_bytes)
        # Non-exhausted landed plan-commit (again): clean matching -> review_plan.plan_commit; dirty plan -> unknown_state!
        d.store('plan-round', {'sha': sha0, 'number': 1})
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        self.plan.write_bytes(saved_ex_plan + b'\ndirty non-exhausted\n')
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
        self.plan.write_bytes(saved_ex_plan)
        d.store('plan-round', {'sha': sha0, 'number': d.plan_max_iterations()})

    def test_v2r14_plan_snapshot_precedence_acceptance_cli_and_watch(self):
        import acceptance_cli as acli
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=self.approved_rev,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        sha0 = d.begin('plan')
        base_plan = self.plan.read_text(encoding='utf-8')

        # V2R14-15 (positive without recovery.json): pre-stop Decision line does NOT self-answer,
        # post-stop human edit resolves it in acceptance_context() AND succeeds in accept_plan()!
        self.plan.write_text(base_plan + '\nDecision: Use OAuth or SAML? => Use OAuth\n', encoding='utf-8')
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='human_decision_required',
            reason='need auth decision', questions=['Use OAuth or SAML?'], base=sha0, head=sha0,
        )
        self.assertEqual(d.acceptance_context()['decisions'], {'Use OAuth or SAML?': None})
        self.plan.write_text(base_plan + '\nDecision: Use OAuth or SAML? => Use SAML\n', encoding='utf-8')
        ctx_no_rec = d.acceptance_context()
        self.assertEqual(ctx_no_rec['decisions'], {'Use OAuth or SAML?': 'Use SAML'})
        d.accept_plan(ctx_no_rec['token'], 'human chose SAML', 'alice', 'agent-exec')
        self.assertTrue(d.has_acceptance())
        d.file_for('acceptance').unlink()
        d.file_for('stage-blocker').unlink()

        # V2R14-2: Co-occurring older recovery.json (D0) + later stage-blocker.json (D1 plan_snapshot):
        # pre-blocker D1 draft edit MUST NOT self-answer blocker question, while D0 recovery question resolves!
        self.plan.write_text(base_plan, encoding='utf-8')
        with self.assertRaises(ValueError):
            d.review_receipt('plan', sha0, self._report(
                coverage_complete=False, blockers=['review blocked'], decisions=['Review Q1?'],
            ))
        self.plan.write_text(
            base_plan + '\nDecision: Review Q1? => A1\nDecision: Use OAuth or SAML? => Use OAuth\n',
            encoding='utf-8',
        )
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='human_decision_required',
            reason='need auth decision', questions=['Use OAuth or SAML?'], base=sha0, head=sha0,
        )
        self.assertEqual(
            d.acceptance_context()['decisions'],
            {'Review Q1?': 'A1', 'Use OAuth or SAML?': None},
        )
        # Positive: post-blocker edit resolves both!
        self.plan.write_text(
            base_plan + '\nDecision: Review Q1? => A1\nDecision: Use OAuth or SAML? => Use SAML\n',
            encoding='utf-8',
        )
        self.assertEqual(
            d.acceptance_context()['decisions'],
            {'Review Q1?': 'A1', 'Use OAuth or SAML?': 'Use SAML'},
        )

        # V2R14-12 (plan): Co-occurring recovery.json + non-decision non-receipt stage-blocker (unknown_state)
        # MUST mention resume-stage --from plan_review; plan_receipt blocker MUST NOT require resume-stage!
        d.file_for('stage-blocker').unlink()
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='unknown_state',
            reason='unexpected plan review state', base=sha0, head=sha0,
        )
        art_err = f"resume blocked pending scene inspection; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}"
        rec_doc = d.load('recovery')
        rec_doc['report']['decisions'] = []
        d.store('recovery', rec_doc)
        run_rec = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_route', error=art_err,
        )
        insp_blk = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: run_rec}))
        self.assertTrue(any('resume-stage --from plan_review' in o for o in insp_blk['recovery_options']))
        sb.record_stage_blocker(
            d, stage='review_plan.plan_receipt', module='plan', category='unknown_state',
            reason='receipt failed', base=sha0, head=sha0,
        )
        insp_rcpt = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: run_rec}))
        self.assertFalse(any('resume-stage --from plan_review' in o for o in insp_rcpt['recovery_options']))

        # V2R14-13: Stale plan replacement MUST NOT recommend accept-plan in run_watch.inspect_run()!
        d.file_for('stage-blocker').unlink()
        stale_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_sha', error='review inputs changed; repeat recovery review',
        )
        insp_stale = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: stale_run}))
        self.assertFalse(any('accept-plan' in o for o in insp_stale['recovery_options']))
        self.assertTrue(any('supply-review' in o for o in insp_stale['recovery_options']))

        # V2R14-7: End-to-end acceptance_cli.stopped() -> plan_acceptance.context(failure=...) for
        # INTERRUPTED_PLAN on plan_method and plan_route + _is_plan_blocker_stop negative guards!
        import hashlib
        d.file_for('recovery').unlink()
        d.file_for('replacement').unlink(missing_ok=True)
        self.plan.write_text(base_plan, encoding='utf-8')
        plan_bytes = self.plan.read_bytes()
        rep_findings = self._report(findings=['clarify'])
        start_doc = {
            'sha': sha0, 'report': rep_findings,
            'blob': d.git('hash-object', '--', str(self.plan)),
            'text': plan_bytes.decode(),
            'raw_sha256': hashlib.sha256(plan_bytes).hexdigest(),
            'mode': self.plan.stat().st_mode,
            'git_mode': d.plan_git_mode(self.plan),
        }
        d.store('plan-start', start_doc)
        d.store('recovery', {**start_doc, 'kind': 'plan', 'scope': 'plan', 'reason': d.INTERRUPTED_PLAN})
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='unknown_state',
            reason='blocked plan review', base=sha0, head=sha0,
        )
        for node_id, err_msg in (
            ('review_plan.plan_method', 'blocked review: inspect recovery artifact and supply a fresh review'),
            ('review_plan.plan_route', art_err),
        ):
            rec = {
                'first_failed_node': node_id,
                'nodes': [
                    {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                    {'node_id': node_id, 'state': 'failed', 'error': err_msg},
                ],
            }
            failure = acli.stopped(run_rec, rec, self.parent_artifacts)
            self.assertEqual(failure['node_id'], node_id)
            acc = d.acceptance_context(failure=failure)
            self.assertEqual(acc['failure']['node_id'], node_id)

        # Negative guards on _is_plan_blocker_stop:
        bad_err_rec = {
            'first_failed_node': 'review_plan.plan_route',
            'nodes': [
                {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                {'node_id': 'review_plan.plan_route', 'state': 'failed', 'error': 'unexpected crash'},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_rec, bad_err_rec, self.parent_artifacts)
        sb.record_stage_blocker(
            d, stage='modules.implement', module='U1', category='unknown_state',
            reason='module blocker', base=sha0, head=sha0,
        )
        route_rec = {
            'first_failed_node': 'review_plan.plan_route',
            'nodes': [
                {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                {'node_id': 'review_plan.plan_route', 'state': 'failed', 'error': art_err},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_rec, route_rec, self.parent_artifacts)
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='unknown_state',
            reason='blocked', base=sha0, head=sha0,
        )
        d.store('plan-commit', {'parent': sha0, 'result': 'again'})
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_rec, route_rec, self.parent_artifacts)

    def test_v2r14_dirty_round2_routes_select_replay_code_journal_protected_and_reconcile_salvage(self):
        import git_scene as gs
        import journal_commit as jc
        # 2-module plan to exercise both module routes (select / implementation_route / code_route) AND final_scope!
        self.plan.write_text(
            '# Feature\n\n### Unit 1: Core\n\nCore work.\n\n### Unit 2: Extra\n\nExtra work.\n',
            encoding='utf-8',
        )
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'two unit plan')
        rev2 = d.head()
        d.git('checkout', '-qb', d.branch(self.plan, rev2))
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=rev2,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        sha = d.begin('plan')
        clean_plan_rep = self._report()
        d.review_receipt('plan', sha, clean_plan_rep)
        d.finish('plan', sha, clean_plan_rep)
        d.prepare({'modules': [
            {'refs': ['U1'], 'reason': 'core', 'acceptance': 'u1 passes'},
            {'refs': ['U2'], 'reason': 'extra', 'acceptance': 'u2 passes'},
        ]}, d.head())
        ctx1 = d.select()

        # V2R14-4: Git outage during _resume_module_work('modules.impl_reconcile') MUST NOT delete
        # stage-blocker.json or write stage-resume.json!
        Path('u1.py').write_text('x = 1\n')
        d.git('add', 'u1.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        Path('test_u1.py').write_text('import u1\nassert u1.x == 1\n')
        d.git('add', 'test_u1.py')
        d.git('commit', '-qm', 'add test u1')
        r1 = make_impl_receipt(
            skills=['rec 1.0'],
            evidence=[make_entry('U1', added=['test_u1.py'], commands=(('python3 test_u1.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_u1.py'], settled_decision_conflicts=[]),
        )
        with patch.object(sb, 'disallowed_reconcile_paths', side_effect=stg.ve.EvidenceInspectionError('git down')):
            with self.assertRaisesRegex(ValueError, 'git down'):
                d.impl_verified(r1, reconcile=True)
        self.assertTrue(d.file_for('stage-blocker').exists())
        self.assertIn('pending_head', d.load('impl-reconcile'))
        with patch.object(sb, '_committed_writer_skills', side_effect=subprocess.CalledProcessError(128, ['git'])):
            with self.assertRaises(stg.ve.EvidenceInspectionError):
                sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertTrue(d.file_for('stage-blocker').exists())
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertIn('pending_head', d.load('impl-reconcile'))
        sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()

        # Round-1 code review -> fix -> commit (leaves Round-1 code-commit.json).
        h0 = d.begin('code')
        rep_fix = self._report(findings=['fix u1'])
        self.assertEqual(d.review_action(h0, rep_fix), 'fix')
        Path('u1.py').write_text('x = 2\n')
        d.check_fix(h0, make_fix_receipt(
            evidence='u1 v2',
            verification_evidence=[make_entry('U1', reused=['test_u1.py'],
                                              commands=(('python3 test_u1.py', 'ok'),))],
        ))
        # V2R14-10 (fix mid-prepare temp file): exempt from protected_paths, while unrelated plan file is flagged!
        with patch.object(jc.os, 'link', side_effect=KeyboardInterrupt('mid link')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', h0, rep_fix, 'u1 v2')
        self.assertEqual(gs.observe_git_state(d)['protected_paths'], [])
        unrel = self.plan.with_name('unrelated.md')
        unrel.write_text('intruder\n')
        self.assertEqual(gs.observe_git_state(d)['protected_paths'], [str(unrel)])
        unrel.unlink()
        d._replay_code_commit_if_needed()
        h1 = d.head()
        self.assertNotEqual(h1, h0)

        # V2R14-12 (code): Co-occurring code recovery.json + non-receipt unknown_state stage-blocker ->
        # inspect_run MUST include resume-stage --from review!
        with self.assertRaises(ValueError):
            d.review_receipt('code', h1, self._report(coverage_complete=False, blockers=['review err']))
        sb.record_stage_blocker(
            d, stage='modules.review_code.code_review', module='U1', category='unknown_state',
            reason='code review stuck', base=ctx1['base'], head=h1,
        )
        code_err = f"resume blocked pending scene inspection; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}"
        code_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_route', error=code_err,
        )
        insp_code = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: code_run}))
        self.assertTrue(any('resume-stage --from review' in o for o in insp_code['recovery_options']))
        d.file_for('recovery').unlink()
        d.file_for('stage-blocker').unlink()

        # V2R14-14: Dirty Round-2 fix checkout with lingering Round-1 code-commit.json + active fix_code blocker
        # MUST surface formatted blocker (diagnostics=) from select(), implementation_route(), and code_route(),
        # while unblocked dirty checkout MUST still fail closed!
        rep_fix2 = self._report(findings=['fix u1 round 2'])
        self.assertEqual(d.review_action(h1, rep_fix2), 'fix')
        Path('u1.py').write_text('x = 3\n')
        sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='human_decision_required',
            reason='pick u1 value', questions=['3 or 4?'], base=ctx1['base'], head=h1,
        )
        with self.assertRaisesRegex(ValueError, 'diagnostics='):
            d.select()
        with self.assertRaisesRegex(ValueError, 'diagnostics='):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'diagnostics='):
            d.code_route()
        saved_blk = d.load('stage-blocker')
        d.file_for('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'dirty module start'):
            d.select()
        with self.assertRaisesRegex(ValueError, 'dirty module checkout'):
            d.implementation_route()
        d.store('stage-blocker', saved_blk)

        # V2R14-9: Mid-prepare code-commit at h1 with active fix_code stage-resume at h1 ->
        # d.select() replays h1->h2 AND retires stage-resume.json without crashing!
        sd.prepare_stage_resume(d, resume_from='fix', note='use 3')
        d.check_fix(h1, make_fix_receipt(
            evidence='u1 v3',
            verification_evidence=[make_entry('U1', reused=['test_u1.py'],
                                              commands=(('python3 test_u1.py', 'ok'),))],
        ))
        sd.prepare_stage_resume(d, resume_from='fix', note='use 3')
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt('mid fix commit')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', h1, rep_fix2, 'u1 v3')
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertEqual(d.select()['scope'], 'U1')
        self.assertNotEqual(d.head(), h1)
        self.assertFalse(d.file_for('stage-resume').exists())

        # V2R14-10 (clean mid-prepare code-commit + modules_journal): exempt from protected_paths!
        h2 = d.begin('code')
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt('mid clean commit')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', h2, self._report())
        self.assertEqual(gs.observe_git_state(d)['protected_paths'], [])
        d._replay_code_commit_if_needed()
        d.advance('U1')

        # Complete U2 cleanly, enter final-plan, and test V2R14-14 on final_scope()!
        d.select()
        Path('u2.py').write_text('y = 1\n')
        Path('test_u2.py').write_text('import u2\nassert u2.y == 1\n')
        d.git('add', 'u2.py', 'test_u2.py')
        d.git('commit', '-qm', 'impl U2')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            evidence=[make_entry('U2', added=['test_u2.py'], commands=(('python3 test_u2.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_u2.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        u2_rev = d.begin('code')
        d.finish('code', u2_rev, self._report())
        d.advance('U2')
        self.assertEqual(d.final_scope(), 'required')
        f0 = d.begin('code')
        rep_f1 = self._report(findings=['final tweak 1'])
        self.assertEqual(d.review_action(f0, rep_f1), 'fix')
        Path('u2.py').write_text('y = 2\n')
        d.check_fix(f0, make_fix_receipt(
            evidence='final v1',
            verification_evidence=[make_entry('U2', reused=['test_u2.py'],
                                              commands=(('python3 test_u2.py', 'ok'),))],
        ))
        d.finish('code', f0, rep_f1, 'final v1')
        f1 = d.head()
        rep_f2 = self._report(findings=['final tweak 2'])
        self.assertEqual(d.review_action(f1, rep_f2), 'fix')
        Path('u2.py').write_text('y = 3\n')
        sb.record_stage_blocker(
            d, stage='final_review.fix_code', module='final-plan', category='human_decision_required',
            reason='final decision', questions=['Keep y=3?'], base=d.load('scope')['base'], head=f1,
        )
        with self.assertRaisesRegex(ValueError, 'diagnostics='):
            d.final_scope()
        d.file_for('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'modules not complete'):
            d.final_scope()

    def test_v2r15_plan_reask_stale_plan_route_module_watch_quota_jump_and_final_round1(self):
        import acceptance_cli as acli
        import git_scene as gs
        import review_commits as rc
        self.plan.write_text(
            '# Feature\n\n### Unit 1: Core\n\nCore work.\n\n### Unit 2: Extra\n\nExtra work.\n',
            encoding='utf-8',
        )
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'v15 two unit plan')
        rev2 = d.head()
        d.git('checkout', '-qb', d.branch(self.plan, rev2))
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=rev2,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        sha0 = d.begin('plan')
        base_plan = self.plan.read_text(encoding='utf-8')

        # V2R15-6: Later human_decision_required stage-blocker re-asking a question from older recovery.json (D0)
        # MUST advance its baseline to plan_snapshot (D1) so pre-blocker D1 draft edit cannot self-answer!
        with self.assertRaises(ValueError):
            d.review_receipt('plan', sha0, self._report(
                coverage_complete=False, blockers=['blocked'], decisions=['Use OAuth or SAML?'],
            ))
        self.plan.write_text(base_plan + '\nDecision: Use OAuth or SAML? => Use OAuth\n', encoding='utf-8')
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='human_decision_required',
            reason='clarify auth', questions=['Use OAuth or SAML?'], base=sha0, head=sha0,
        )
        self.assertEqual(d.acceptance_context()['decisions'], {'Use OAuth or SAML?': None})
        self.plan.write_text(base_plan + '\nDecision: Use OAuth or SAML? => Use SAML\n', encoding='utf-8')
        self.assertEqual(d.acceptance_context()['decisions'], {'Use OAuth or SAML?': 'Use SAML'})
        d.file_for('stage-blocker').unlink()

        # V2R15-8: Stale replacement stop at review_plan.plan_route -> acceptance_cli.stopped() returns
        # 'stale replacement review', missing replacement fails closed, fresh replacement passes context()!
        self.plan.write_text(base_plan, encoding='utf-8')
        tok = d.recovery_context()
        d.supply_review(tok, self._report(findings=['clarify']))
        self.plan.write_text(base_plan + '\nExtra note.\n', encoding='utf-8')
        stale_err = 'review inputs changed; repeat recovery review'
        run_rec = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_route', error=stale_err,
        )
        route_stale_rec = {
            'first_failed_node': 'review_plan.plan_route',
            'nodes': [
                {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                {'node_id': 'review_plan.plan_route', 'state': 'failed', 'error': stale_err},
            ],
        }
        failure = acli.stopped(run_rec, route_stale_rec, self.parent_artifacts)
        self.assertEqual(failure['reason'], 'stale replacement review')
        # Negative control: missing replacement fails closed!
        saved_repl = d.file_for('replacement').read_text(encoding='utf-8')
        d.file_for('replacement').unlink()
        with self.assertRaisesRegex(ValueError, 'supply a fresh replacement review'):
            d.acceptance_context(failure=failure)
        # Positive: fresh replacement passes acceptance_context(failure=failure)!
        d.supply_review(d.recovery_context(), self._report(findings=['clarify']))
        self.assertEqual(d.acceptance_context(failure=failure)['failure']['node_id'], 'review_plan.plan_route')
        d.file_for('replacement').write_text(saved_repl, encoding='utf-8')

        # V2R15-13 & V2R15-16 (T-4): run_watch quota + stale plan replacement decision/blocker sub-branches!
        stale_dec_opts = rw._failure_recovery_options(
            ROOT_RUN, 'review_plan.plan_sha', 'quota exhausted; review inputs changed; repeat recovery review',
            None, recovery_active={'kind': 'plan', 'reason': 'quota exhausted'},
            stage_blocker_active=None, has_decisions=True, decision_source='recovery',
        )
        self.assertFalse(any('accept-plan' in o for o in stale_dec_opts))
        self.assertFalse(any('switch-context' in o for o in stale_dec_opts))
        self.assertTrue(any('Decision:' in o and 'supply-review' in o for o in stale_dec_opts))
        stale_blk_opts = rw._failure_recovery_options(
            ROOT_RUN, 'review_plan.plan_route', 'review inputs changed; repeat recovery review',
            None, recovery_active={'kind': 'plan', 'reason': 'blocked'},
            stage_blocker_active={'stage': 'review_plan.plan_review', 'category': 'unknown_state',
                                  'retry_policy': {'safe_to_retry': False}},
            has_decisions=False,
        )
        self.assertFalse(any('accept-plan' in o for o in stale_blk_opts))
        self.assertTrue(any('resume-stage --from plan_review' in o for o in stale_blk_opts))
        # Non-receipt plan_review instructions + quota MUST NOT put direct switch-context at index 0!
        plan_instr_quota = rw._failure_recovery_options(
            ROOT_RUN, 'review_plan.plan_route', 'quota exhausted',
            None, recovery_active={'kind': 'plan', 'reason': 'quota exhausted'},
            stage_blocker_active={'stage': 'review_plan.plan_review', 'category': 'unknown_state',
                                  'instructions': {'target': 'plan_review', 'note': 'ans'},
                                  'retry_policy': {'safe_to_retry': False}},
            has_decisions=False,
        )
        self.assertNotIn('switch-context', plan_instr_quota[0])
        self.assertTrue(any('resume-stage --from plan_review' in o and 'switch-context' in o for o in plan_instr_quota))
        # Clean persistent-env stage_blocker (safe_to_retry=False) and size_modules quota MUST instruct resume-stage before switch!
        for sb_stage in ('modules.implement', 'size_modules'):
            q_opts = rw._failure_recovery_options(
                ROOT_RUN, sb_stage, 'quota exhausted', None, recovery_active=None,
                stage_blocker_active={'stage': sb_stage, 'category': 'environment_unavailable',
                                      'reason': 'quota exhausted', 'retry_policy': {'safe_to_retry': False}},
                has_decisions=False,
            )
            self.assertIn('run `resume-stage` before switching provider', q_opts[0])
        # T-4 negative control: code_receipt unknown_state blocker does NOT emit resume-stage --from review!
        code_rcpt_opts = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_route', 'receipt failed', None,
            recovery_active={'kind': 'code', 'reason': 'blocked'},
            stage_blocker_active={'stage': 'modules.review_code.code_receipt', 'category': 'unknown_state',
                                  'retry_policy': {'safe_to_retry': False}},
            has_decisions=False,
        )
        self.assertFalse(any('resume-stage --from review' in o for o in code_rcpt_opts))

        # V2R15-11, V2R15-16 (T-3) & V2R27-3: Interrupted jump-commit before partition.json exists!
        import journal_commit as jc
        d.file_for('recovery').unlink()
        d.file_for('replacement').unlink()
        self.plan.write_text(base_plan, encoding='utf-8')
        cj = d.code_journal()
        mj = d.modules_journal()
        jump_entry = '\n## jump audit\n'
        prep_jump = jc.build_append_prep(d, cj, None, jump_entry)
        cj_tmp = cj.with_name('.execute-plan-jump-' + prep_jump['journal_id'] + '.tmp')
        cj_tmp.write_text(jump_entry[:5], encoding='utf-8')
        d.store('jump-commit', {
            'parent': sha0, 'subject': 'execute-plan: jump', 'modules_state': None,
            'prepare': prep_jump,
        })
        obs_jump = gs.observe_git_state(d)
        self.assertEqual(obs_jump['protected_paths'], [])
        self.assertEqual(rc.pending_pre_partition_publication(d, obs_jump)[0], 'intake')
        # V2R27-3 negative control: tampering the prepared jump temp/journal file MUST fail closed as unknown_state!
        cj_tmp.write_text('drifted jump content\n', encoding='utf-8')
        res_jump_drift = rc.pending_pre_partition_publication(d, gs.observe_git_state(d))
        self.assertEqual(res_jump_drift[0], 'unknown_state')
        self.assertIn('Restore the matching prepared jump artifacts', res_jump_drift[1])
        cj_tmp.write_text(jump_entry[:5], encoding='utf-8')
        # Negative controls: editing canonical plan OR unrelated plan-dir file MUST be flagged!
        self.plan.write_text(base_plan + '\ntampered\n', encoding='utf-8')
        self.assertIn(str(self.plan), gs.observe_git_state(d)['protected_paths'])
        self.plan.write_text(base_plan, encoding='utf-8')
        unrel = self.plan.with_name('intruder.md')
        unrel.write_text('bad\n', encoding='utf-8')
        self.assertIn(str(unrel), gs.observe_git_state(d)['protected_paths'])
        unrel.unlink()
        # Hook-pending jump-commit -> unknown_state; post-commit (parent != head, no prepare) -> intake iff clean & matching HEAD;
        # mismatched-parent mid-prepare -> unknown_state + protected!
        d.store('jump-commit', {'parent': sha0, 'subject': 'execute-plan: jump'})
        self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
        cj_tmp.unlink(missing_ok=True)
        d.git('commit', '--allow-empty', '-qm', 'execute-plan: jump')
        try:
            jump_tree = d.git('rev-parse', 'HEAD^{tree}')
            d.store('jump-commit', {'parent': sha0, 'tree': jump_tree, 'subject': 'execute-plan: jump'})
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'intake')
            # V2R30-3 negative controls: dirty worktree or mismatched HEAD/tree -> unknown_state!
            dirty_j = Path('dirty_jump.tmp')
            dirty_j.write_text('wip\n', encoding='utf-8')
            try:
                self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            finally:
                dirty_j.unlink()
            d.store('jump-commit', {'parent': sha0, 'subject': 'execute-plan: jump'})
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            d.store('jump-commit', {'parent': '0' * 40, 'tree': jump_tree, 'subject': 'execute-plan: jump'})
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            # V2R31-6 (T-1): non-empty mismatched tree and non-empty mismatched subject on landed jump-commit!
            d.store('jump-commit', {'parent': sha0, 'tree': 'c' * 40, 'subject': 'execute-plan: jump'})
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            d.store('jump-commit', {'parent': sha0, 'tree': jump_tree, 'subject': 'execute-plan: wrong subject'})
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
        finally:
            d.git('reset', '--hard', '-q', sha0)
        d.store('jump-commit', {'parent': '0' * 40, 'subject': 'execute-plan: jump', 'prepare': prep_jump})
        self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
        cj.write_text(jump_entry, encoding='utf-8')
        self.assertIn(str(cj), gs.observe_git_state(d)['protected_paths'])
        for f in (cj, mj, cj_tmp):
            f.unlink(missing_ok=True)
        d.file_for('jump-commit').unlink()

        # Finish plan review + partition 2 modules cleanly.
        clean_plan_rep = self._report()
        d.review_receipt('plan', sha0, clean_plan_rep)
        d.finish('plan', sha0, clean_plan_rep)
        d.prepare({'modules': [
            {'refs': ['U1'], 'reason': 'core', 'acceptance': 'u1 passes'},
            {'refs': ['U2'], 'reason': 'extra', 'acceptance': 'u2 passes'},
        ]}, d.head())

        # Complete U1 through Round-1 fix to test V2R15-2, V2R15-7, and V2R15-12!
        ctx1 = d.select()
        Path('u1.py').write_text('x = 1\n')
        Path('test_u1.py').write_text('import u1\nassert u1.x == 1\n')
        d.git('add', 'u1.py', 'test_u1.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            evidence=[make_entry('U1', added=['test_u1.py'], commands=(('python3 test_u1.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_u1.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        h0 = d.begin('code')
        rep_fix = self._report(findings=['fix u1'])
        self.assertEqual(d.review_action(h0, rep_fix), 'fix')
        Path('u1.py').write_text('x = 2\n')

        # V2R15-2: run_watch.inspect_run() recognizes modules.module (select()) when diagnostics= is present!
        sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='human_decision_required',
            reason='pick u1 value', questions=['3 or 4?'], base=ctx1['base'], head=h0,
        )
        with self.assertRaises(ValueError) as select_cm:
            d.select()
        self.assertIn('diagnostics=', str(select_cm.exception))
        mod_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.module', error=str(select_cm.exception),
        )
        insp_mod = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: mod_run}))
        self.assertEqual(insp_mod['notification_kind'], 'human_decision_required')
        self.assertEqual(insp_mod['decisions'], ['3 or 4?'])
        self.assertIsNotNone(insp_mod['technical_details'].get('stage_blocker'))
        # Negative control: modules.module error without diagnostics= does NOT falsely attribute blocker!
        mod_run_no_diag = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.module', error='dirty module start',
        )
        insp_no_diag = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: mod_run_no_diag}))
        self.assertEqual(insp_no_diag['decisions'], [])

        # V2R15-7: Post-commit pre-retire crash (h0 -> h1, code-commit without 'prepare', surviving h0 stage-resume)
        # MUST replay cleanly without crashing matching_stage_resume in select() / implementation_route() / code_route()!
        sd.prepare_stage_resume(d, resume_from='fix', note='use 2')
        d.check_fix(h0, make_fix_receipt(
            evidence='u1 v2',
            verification_evidence=[make_entry('U1', reused=['test_u1.py'],
                                              commands=(('python3 test_u1.py', 'ok'),))],
        ))
        sd.prepare_stage_resume(d, resume_from='fix', note='use 2')
        with patch.object(d, '_retire_code_commit_state', side_effect=KeyboardInterrupt('post-commit pre-retire')):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', h0, rep_fix, 'u1 v2')
        h1 = d.head()
        self.assertNotEqual(h1, h0)
        self.assertNotIn('prepare', d.load('code-commit'))
        self.assertTrue(d.file_for('stage-resume').exists())
        self.assertEqual(d.select()['scope'], 'U1')
        self.assertFalse(d.file_for('stage-resume').exists())

        # V2R15-12: Corrupt / non-dict code-commit.json returns unknown_state in pending_fix_publication & stage_status!
        saved_cc = d.file_for('code-commit').read_text(encoding='utf-8')
        for bad_raw in ('{corrupt', '[]'):
            d.file_for('code-commit').write_text(bad_raw, encoding='utf-8')
            st_bad = sd.stage_status(d)
            self.assertEqual(st_bad['first_unverified_step'], 'unknown_state')
            self.assertIn('Corrupted code-commit', st_bad['fix_recovery']['next_action'])
        d.file_for('code-commit').write_text(saved_cc, encoding='utf-8')

        # Finish U1 and U2 cleanly, enter final-plan, and test V2R15-3 on Round-1 final_scope() (NO code-commit.json)!
        d.finish('code', d.begin('code'), self._report())
        d.advance('U1')
        d.select()
        Path('u2.py').write_text('y = 1\n')
        Path('test_u2.py').write_text('import u2\nassert u2.y == 1\n')
        d.git('add', 'u2.py', 'test_u2.py')
        d.git('commit', '-qm', 'impl U2')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            evidence=[make_entry('U2', added=['test_u2.py'], commands=(('python3 test_u2.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_u2.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        d.finish('code', d.begin('code'), self._report())
        d.advance('U2')
        self.assertEqual(d.final_scope(), 'required')
        self.assertFalse(d.file_for('code-commit').exists())
        f0 = d.begin('code')
        rep_f1 = self._report(findings=['round1 final tweak'])
        self.assertEqual(d.review_action(f0, rep_f1), 'fix')
        Path('u2.py').write_text('y = 2\n')
        sb.record_stage_blocker(
            d, stage='final_review.fix_code', module='final-plan', category='human_decision_required',
            reason='round 1 final decision', questions=['Keep y=2?'], base=d.load('scope')['base'], head=f0,
        )
        with self.assertRaisesRegex(ValueError, 'diagnostics='):
            d.final_scope()
        # Negative control: unblocked Round-1 dirty final checkout still fails closed!
        d.file_for('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'modules not complete'):
            d.final_scope()

    def test_v2r16_review_switch_blocker_parity_preflight_jump_seed_and_acceptance_guards(self):
        import acceptance_cli as acli
        import provider_inspect as pi
        import provider_preflight as pp
        import review_commits as rc

        self.plan.write_text(
            '# Feature\n\n### Unit 1: Core\n\nCore work.\n\n### Unit 2: Extra\n\nExtra work.\n',
            encoding='utf-8',
        )
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'v16 two unit plan')
        rev2 = d.head()
        self.approved_rev = rev2
        d.git('checkout', '-qb', d.branch(self.plan, rev2))
        env = dict(
            os.environ, ARTIFACTS_DIR=str(self.parent_artifacts), INPUTS_REV=rev2,
            INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home),
        )
        self.enterContext(patch.dict(os.environ, env))
        d.init()
        sha0 = d.begin('plan')
        base_plan = self.plan.read_text(encoding='utf-8')
        ready_adapter = _agy_ready_adapter

        # V2R16-8 (T-3): Negative controls on acceptance_cli.stopped() for review_plan.plan_route!
        with self.assertRaises(ValueError):
            d.review_receipt('plan', sha0, self._report(coverage_complete=False, blockers=['blocked']))
        d.supply_review(d.recovery_context(), self._report(findings=['clarify']))
        stale_err = 'review inputs changed; repeat recovery review'
        run_plan = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_route', error=stale_err,
        )
        route_stale_rec = {
            'first_failed_node': 'review_plan.plan_route',
            'nodes': [
                {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                {'node_id': 'review_plan.plan_route', 'state': 'failed', 'error': stale_err},
            ],
        }
        # (a) plan-commit.json present -> rejected
        d.store('plan-commit', {'parent': sha0, 'result': 'again'})
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_plan, route_stale_rec, self.parent_artifacts)
        d.file_for('plan-commit').unlink()
        # (b) replacement.json absent -> rejected
        saved_repl = d.file_for('replacement').read_text(encoding='utf-8')
        d.file_for('replacement').unlink()
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_plan, route_stale_rec, self.parent_artifacts)
        d.file_for('replacement').write_text(saved_repl, encoding='utf-8')
        # (c) recovery.json absent -> rejected
        saved_rec = d.file_for('recovery').read_text(encoding='utf-8')
        d.file_for('recovery').unlink()
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_plan, route_stale_rec, self.parent_artifacts)
        d.file_for('recovery').write_text(saved_rec, encoding='utf-8')
        # (d) 'missing replacement review' error on plan_route (only allowed on plan_method) -> rejected
        route_missing_rec = {
            'first_failed_node': 'review_plan.plan_route',
            'nodes': [
                {'node_id': 'review_plan', 'state': 'failed', 'failure_kind': 'child_failed'},
                {'node_id': 'review_plan.plan_route', 'state': 'failed',
                 'error': 'blocked review: inspect recovery artifact and supply a fresh review'},
            ],
        }
        with self.assertRaisesRegex(ValueError, 'not stopped at an eligible'):
            acli.stopped(run_plan, route_missing_rec, self.parent_artifacts)
        d.file_for('replacement').unlink()

        # V2R16-1 & V2R16-2 (plan review): End-to-end parity between run_watch, provider_inspect, and stage_diagnostics!
        # (1) Corrupt non-dict stage-blocker.json ([] and ['bad']) -> provider_inspect fails closed with ValueError!
        quota_plan_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_route', error='quota exhausted',
        )
        for bad_blk in ([], ['bad']):
            d.store('stage-blocker', bad_blk)
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker'):
                pi.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon({ROOT_RUN: quota_plan_run}),
                    adapter_inspector=ready_adapter,
                )
        d.file_for('stage-blocker').unlink()

        # (2) Non-receipt plan_review unknown_state (safe_to_retry=False) + recovery.json (NO replacement) + quota:
        # provider_inspect REJECTS direct switch; run_watch requires supply-review BEFORE resume-stage (no dead-end)!
        sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='unknown_state',
            reason='quota exhausted in plan_review', base=sha0, head=sha0,
        )
        plan_diag_err = f"quota exhausted; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}"
        plan_diag_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_route', error=plan_diag_err,
        )
        with self.assertRaisesRegex(ValueError, 'resume-stage --from plan_review'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: plan_diag_run}),
                adapter_inspector=ready_adapter,
            )
        insp_plan_unk = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_diag_run}))
        self.assertNotIn('switch-context', insp_plan_unk['recovery_options'][0])
        self.assertTrue(any('supply-review' in o and 'resume-stage --from plan_review' in o
                            for o in insp_plan_unk['recovery_options']))
        self.assertFalse(any(o.startswith('Or, after running `resume-stage --from plan_review`')
                             for o in insp_plan_unk['recovery_options']))

        # (3) plan_receipt blocker WITH instructions + recovery.json + quota:
        # WITHOUT replacement.json -> direct switch-context at [0] AND provider_inspect SUCCEEDS!
        # WITH replacement.json (V2R16-2) -> provider_inspect REJECTS, run_watch instructs resume-stage first, AND prepare_stage_resume SUCCEEDS!
        d.file_for('stage-blocker').unlink()
        rec_blk = sb.record_stage_blocker(
            d, stage='review_plan.plan_receipt', module='plan', category='unknown_state',
            reason='quota exhausted', base=sha0, head=sha0,
        )
        d.store('stage-blocker', {
            **rec_blk,
            'instructions': {
                'target': 'plan_review', 'module': 'plan', 'base': sha0, 'head': sha0,
                'note': '15m TTL', 'answers_decision': True,
            },
        })
        insp_no_repl = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_diag_run}))
        self.assertIn('switch-context', insp_no_repl['recovery_options'][0])
        sw_ok, _ = pi.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon({ROOT_RUN: plan_diag_run}),
            adapter_inspector=ready_adapter,
        )
        self.assertTrue(sw_ok['eligible'])
        # Now supply replacement.json -> direct switch rejected, run_watch directs resume-stage first, resume-stage succeeds!
        d.supply_review(d.recovery_context(), self._report(findings=['apply']))
        with self.assertRaisesRegex(ValueError, 'plan review decision'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: plan_diag_run}),
                adapter_inspector=ready_adapter,
            )
        insp_with_repl = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_diag_run}))
        self.assertNotIn('switch-context', insp_with_repl['recovery_options'][0])
        self.assertIn('resume-stage --from plan_review', insp_with_repl['recovery_options'][0])
        self.assertEqual(sd.prepare_stage_resume(d, resume_from='plan_review')['status'], 'ready')
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.file_for('recovery').unlink()
        d.file_for('replacement').unlink()

        # V2R16-7 (T-1 & T-2): Non-tautological safe_to_retry=True tests + all 5 review-recovery quota branches!
        for sb_stage, extra in (
            ('size_modules', {}),
            ('partition', {}),
            ('modules.implement', {'instructions': {'target': 'implement', 'note': 'ans'}}),
        ):
            opts = rw._failure_recovery_options(
                ROOT_RUN, sb_stage, 'quota exhausted', None, recovery_active=None,
                stage_blocker_active={'stage': sb_stage, 'category': 'environment_unavailable',
                                      'reason': 'quota exhausted', 'retry_policy': {'safe_to_retry': True}, **extra},
                has_decisions=False,
            )
            self.assertIn('run `resume-stage` before switching provider', opts[0])
        # Negative control: clean retryable modules.implement without instructions allows direct switch!
        clean_impl_quota = rw._failure_recovery_options(
            ROOT_RUN, 'modules.implement', 'quota exhausted', None, recovery_active=None,
            stage_blocker_active={'stage': 'modules.implement', 'status': 'blocked',
                                  'category': 'environment_unavailable',
                                  'reason': 'quota exhausted', 'retry_policy': {'safe_to_retry': True}},
            has_decisions=False,
        )
        self.assertNotIn('run `resume-stage` before switching provider', clean_impl_quota[0])
        # All 5 review-recovery quota branches (stale plan w/o decisions, plan non-receipt, code instructions receipt vs non-receipt, code non-receipt):
        stale_plan_unblocked = rw._failure_recovery_options(
            ROOT_RUN, 'review_plan.plan_sha', 'quota exhausted; review inputs changed; repeat recovery review',
            None, recovery_active={'kind': 'plan', 'reason': 'quota exhausted'},
            stage_blocker_active=None, has_decisions=False, has_replacement=True,
        )
        self.assertIn('switch-context', stale_plan_unblocked[0])
        stale_plan_blocked = rw._failure_recovery_options(
            ROOT_RUN, 'review_plan.plan_route', 'quota exhausted; review inputs changed; repeat recovery review',
            None, recovery_active={'kind': 'plan', 'reason': 'quota exhausted'},
            stage_blocker_active={'stage': 'review_plan.plan_review', 'category': 'unknown_state',
                                  'retry_policy': {'safe_to_retry': False}},
            has_decisions=False, has_replacement=True,
        )
        self.assertNotIn('switch-context', stale_plan_blocked[0])
        self.assertTrue(any('supply-review' in o and 'switch-context' in o for o in stale_plan_blocked))
        code_rcpt_instr_no_repl = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_route', 'quota exhausted', None,
            recovery_active={'kind': 'code', 'reason': 'quota exhausted'},
            stage_blocker_active={'stage': 'modules.review_code.code_receipt', 'category': 'unknown_state',
                                  'instructions': {'target': 'code_review', 'note': 'keep v1'}},
            has_decisions=False, has_replacement=False,
        )
        self.assertIn('switch-context', code_rcpt_instr_no_repl[0])
        code_rcpt_instr_with_repl = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_route', 'quota exhausted', None,
            recovery_active={'kind': 'code', 'reason': 'quota exhausted'},
            stage_blocker_active={'stage': 'modules.review_code.code_receipt', 'category': 'unknown_state',
                                  'instructions': {'target': 'code_review', 'note': 'keep v1'}},
            has_decisions=False, has_replacement=True,
        )
        self.assertNotIn('switch-context', code_rcpt_instr_with_repl[0])
        self.assertIn('resume-stage --from review', code_rcpt_instr_with_repl[0])
        code_nonrcpt_quota_no_repl = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_route', 'quota exhausted', None,
            recovery_active={'kind': 'code', 'reason': 'quota exhausted'},
            stage_blocker_active={'stage': 'modules.review_code.code_review', 'category': 'unknown_state',
                                  'retry_policy': {'safe_to_retry': False}},
            has_decisions=False, has_replacement=False,
        )
        self.assertNotIn('switch-context', code_nonrcpt_quota_no_repl[0])
        self.assertTrue(any('supply-review' in o and 'resume-stage --from review' in o for o in code_nonrcpt_quota_no_repl))
        code_nonrcpt_quota_with_repl = rw._failure_recovery_options(
            ROOT_RUN, 'modules.review_code.code_route', 'quota exhausted', None,
            recovery_active={'kind': 'code', 'reason': 'quota exhausted'},
            stage_blocker_active={'stage': 'modules.review_code.code_review', 'category': 'unknown_state',
                                  'retry_policy': {'safe_to_retry': False}},
            has_decisions=False, has_replacement=True,
        )
        self.assertIn('A replacement review is already recorded; run `resume-stage --from review`',
                      code_nonrcpt_quota_with_repl[1])

        # V2R16-4: Half-seeded jump (jump-commit.json + partition.json present, jump.json absent) MUST still
        # classify as 'intake' (NOT 'modules.select' / FileNotFoundError)!
        d.git('commit', '--allow-empty', '-qm', 'execute-plan: jump')
        try:
            d.store('jump-commit', {'parent': sha0, 'tree': d.git('rev-parse', 'HEAD^{tree}'), 'subject': 'execute-plan: jump'})
            d.store('partition', {'reviewed_sha': d.head(), 'base': d.head(), 'modules': [{'refs': ['U1']}]})
            obs_half = sb.observe_git_state(d)
            self.assertEqual(rc.pending_pre_partition_publication(d, obs_half)[0], 'intake')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'intake')
        finally:
            d.git('reset', '--hard', '-q', sha0)
            d.file_for('jump-commit').unlink(missing_ok=True)
            d.file_for('partition').unlink(missing_ok=True)

        # Finish plan review + partition + U1 impl -> verify V2R16-1 (code review switch) & V2R16-6 (diagnose_stop)!
        self.plan.write_text(base_plan, encoding='utf-8')
        clean_plan_rep = self._report()
        d.review_receipt('plan', sha0, clean_plan_rep)
        d.finish('plan', sha0, clean_plan_rep)
        d.prepare({'modules': [
            {'refs': ['U1'], 'reason': 'core', 'acceptance': 'u1 passes'},
            {'refs': ['U2'], 'reason': 'extra', 'acceptance': 'u2 passes'},
        ]}, d.head())
        ctx1 = d.select()
        Path('u1.py').write_text('x = 1\n')
        Path('test_u1.py').write_text('import u1\nassert u1.x == 1\n')
        d.git('add', 'u1.py', 'test_u1.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            evidence=[make_entry('U1', added=['test_u1.py'], commands=(('python3 test_u1.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_u1.py'], settled_decision_conflicts=[]),
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        h0 = d.begin('code')

        # V2R16-1 (code review): Non-receipt unknown_state blocker rejected by provider_inspect; corrupt [] rejected!
        with self.assertRaises(ValueError):
            d.review_receipt('code', h0, {
                **self._report(coverage_complete=False, blockers=['blocked']),
                'external_review': {'failure_class': 'quota_exhausted', 'failure_reason': 'quota exhausted'},
            })
        sb.record_stage_blocker(
            d, stage='modules.review_code.code_review', module='U1', category='unknown_state',
            reason='code reviewer crashed', base=ctx1['base'], head=h0,
        )
        code_diag_err = f"resume blocked pending scene inspection; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}"
        code_diag_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_route', error=code_diag_err,
        )
        # V2R16-6: provider_preflight.diagnose_stop() matches co-occurring recovery.json -> category='quota_exhausted'!
        diag = pp.diagnose_stop(code_diag_run, code_diag_run['terminal_record'], self.parent_artifacts)
        self.assertEqual(diag['category'], 'quota_exhausted')
        # provider_inspect rejects non-receipt unknown_state code_review blocker:
        with self.assertRaisesRegex(ValueError, 'resume-stage --from review'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: code_diag_run}),
                adapter_inspector=ready_adapter,
            )
        # Corrupt non-dict stage-blocker at code review -> ValueError('invalid stage blocker')!
        for bad_blk in ([], ['bad']):
            d.store('stage-blocker', bad_blk)
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker'):
                pi.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon({ROOT_RUN: code_diag_run}),
                    adapter_inspector=ready_adapter,
                )


class V2R12OutageAndAttributionTests(VerificationEvidenceBase):
    def test_v2r12_simplify_reconcile_outages_scope_read_error_and_unblock_clauses(self):
        self._start_module(config_text=(
            'template = "compound-engineering"\n\n'
            '[simplify]\nenabled = true\nmin_lines = 1\n\n'
            '[[verify]]\npaths = ["*.py"]\nrun = ["true"]\n'
        ))
        ctx = d.load('scope')

        # V2R12-14: worker unblock_condition stripping for unknown_state AND base_is_ancestor == False,
        # plus negative control where a safe worker hint IS preserved on a clean normal stop.
        raw_worker = make_impl_receipt(
            status='blocked', skills=['w 1.0'],
            blocker=dict(category='missing_input', reason='missing key', questions=[],
                         retryable=False, unblock_condition='RUN DANGEROUS COMMAND'),
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )
        # Safe normal stop preserves worker hint.
        b_safe = sb.record_stage_blocker(
            d, stage='modules.implement', module='U1', category='missing_input',
            reason='missing key', unblock_condition='Provide API_KEY in env',
            raw_receipt=raw_worker, base=ctx['base'],
        )
        self.assertEqual(b_safe['unblock_condition'], 'Provide API_KEY in env')
        # Explicit unknown_state strips untrusted worker unblock_condition.
        b_unk = sb.record_stage_blocker(
            d, stage='modules.implement', module='U1', category='missing_input',
            reason='missing key', unblock_condition='RUN DANGEROUS COMMAND',
            resume_from='unknown_state', raw_receipt=raw_worker, base=ctx['base'],
        )
        self.assertNotIn('RUN DANGEROUS COMMAND', b_unk['unblock_condition'])
        # V2R22-5 (T-2): Post-partition negative control — MUST emit implementation checkpoint guidance, NOT size_modules!
        self.assertIn('implementation checkpoint', b_unk['unblock_condition'])
        self.assertNotIn('size_modules', b_unk['unblock_condition'])
        # Non-ancestor base strips untrusted worker unblock_condition.
        fake_base = '0' * 40
        b_non_anc = sb.record_stage_blocker(
            d, stage='modules.implement', module='U1', category='missing_input',
            reason='missing key', unblock_condition='RUN DANGEROUS COMMAND',
            raw_receipt=raw_worker, base=fake_base,
        )
        self.assertNotIn('RUN DANGEROUS COMMAND', b_non_anc['unblock_condition'])
        d.file_for('stage-blocker').unlink()

        # V2R12-11: ScopeReadError must NOT be clobbered by worker blocker strip!
        saved_scope = d.file_for('scope').read_text()
        d.file_for('scope').write_text('{corrupt json')
        b_scope_err = sb.record_stage_blocker(
            d, stage='modules.implement', module='U1', category='missing_input',
            reason='blocked', unblock_condition='worker hint', raw_receipt=raw_worker,
        )
        self.assertIn('scope', b_scope_err['unblock_condition'].lower())
        self.assertNotIn('Restore Git inspection', b_scope_err['unblock_condition'])
        d.file_for('scope').write_text(saved_scope)
        d.file_for('stage-blocker').unlink()

        # V2R12-10: pre-check Git outage in run_impl_reconcile_verified() must preserve committed reconciler skills
        # across --from impl_reconcile and --from implement (and catch CalledProcessError in ancestry helpers!).
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            skills=['impl 1.0'],
            handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
        )), 'reconcile')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        c1 = d.head()
        flagged_c = dict(decision='keep sync API', evidence='kept sync', routing='proceeded-and-flagged')
        r1 = make_impl_receipt(
            skills=['rec-pre-outage 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[flagged_c]),
        )
        with patch.object(sb, 'disallowed_reconcile_paths', side_effect=stg.ve.EvidenceInspectionError('git down')):
            with self.assertRaisesRegex(ValueError, 'git down'):
                d.impl_verified(r1, reconcile=True)
        # V2R13-9 negative: Git outage in pending_reconcile_skills MUST fail closed instead of dropping skills!
        with patch.object(sb, '_committed_writer_skills', side_effect=subprocess.CalledProcessError(128, ['git'])):
            with self.assertRaises(stg.ve.EvidenceInspectionError):
                sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        # V2R13-9 & V2R12-10: Salvage BOTH skills AND proceeded-and-flagged conflicts via --from impl_reconcile!
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(sb.reconcile_surviving_skills(d, d.load('impl-reconcile'), c1), ['rec-pre-outage 1.0'])
        self.assertEqual(sb.reconcile_surviving_conflicts(d, d.load('impl-reconcile'), c1), [flagged_c])
        # V2R13-8: _head_is_ancestor OSError -> EvidenceInspectionError -> _inspection_blocked (stage-blocker written)!
        with patch.object(sb.subprocess, 'run', side_effect=OSError('git binary gone')):
            with self.assertRaises(stg.ve.EvidenceInspectionError):
                sb._head_is_ancestor(d, ctx['base'], c1)
        # Catch CalledProcessError inside _committed_writer_skills cleanly via _inspection_blocked!
        with patch.object(sb, '_committed_writer_skills', side_effect=subprocess.CalledProcessError(128, ['git'])):
            with self.assertRaisesRegex(ValueError, 'Git|inspect|Command'):
                d.impl_verified(r1, reconcile=True)
        self.assertTrue(d.file_for('stage-blocker').exists())
        # V2R13-22 (T-6): Negative controls for pending_reconcile_skills (idle, reverted, non-test) + positive --from implement salvage!
        saved_rec = d.load('impl-reconcile')
        saved_blk = d.load('stage-blocker')
        # (a) Idle attempt where pending_head == writer_start -> no skills credited.
        self.assertEqual(sb.pending_reconcile_skills(d, {**saved_rec, 'writer_start': c1}, c1), ([], c1))
        # (b) Reverted pending_head (valid commit object not an ancestor of HEAD) -> no skills credited.
        Path('test_reverted.py').write_text('assert True\n')
        d.git('add', 'test_reverted.py')
        d.git('commit', '-qm', 'reverted test')
        reverted_c = d.head()
        d.git('reset', '--hard', '-q', c1)
        self.assertEqual(sb.pending_reconcile_skills(d, {**saved_rec, 'pending_head': reverted_c}, c1), ([], None))
        # (c) Disallowed non-test pending commit -> no skills credited.
        Path('parser.py').write_text('x = 99\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'disallowed prod edit')
        bad_c = d.head()
        self.assertEqual(sb.pending_reconcile_skills(d, {**saved_rec, 'pending_head': bad_c}, bad_c), ([], None))
        d.git('reset', '--hard', '-q', c1)
        # (d) Positive --from implement salvage preserves BOTH committed pending skills AND flagged conflicts!
        rec_only_pending = {k: v for k, v in saved_rec.items() if k not in ('attempt_skill_commits', 'attempt_conflict_commits')}
        rec_only_pending['writer_start'] = saved_rec['prior_head']
        d.store('impl-reconcile', rec_only_pending)
        sd.prepare_stage_resume(d, resume_from='implement')
        sr_impl = d.load('stage-resume')
        self.assertIn('rec-pre-outage 1.0', sr_impl.get('inherited_skills', []))
        self.assertIn(flagged_c, sr_impl.get('inherited_conflicts', []))
        # Restore reconcile state and complete via --from impl_reconcile_verified retry.
        d.file_for('stage-resume').unlink()
        d.store('impl-reconcile', saved_rec)
        d.store('stage-blocker', saved_blk)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        self.assertIn('rec-pre-outage 1.0', d.load('implemented')[1])
        # V2R13-8 & V2R30-1: Replay branch of run_impl_reconcile_verified handles CalledProcessError and OSError via _inspection_blocked
        # and NEVER records illegal 'modules.impl_reconcile_verified' (persistent outage -> unknown_state; transient -> modules.simplify)!
        real_req_rec = d.require_impl_checkpoint
        for exc_obj in (subprocess.CalledProcessError(128, ['git']), OSError('disk err')):
            d.file_for('stage-blocker').unlink(missing_ok=True)
            with patch.object(d, 'require_impl_checkpoint', side_effect=exc_obj):
                with self.assertRaises(ValueError):
                    d.impl_verified(r1, reconcile=True)
            blk_rep = d.load('stage-blocker')
            self.assertEqual(blk_rep['category'], 'environment_unavailable')
            self.assertEqual(blk_rep['resume_from'], 'unknown_state')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        with patch.object(d, 'require_impl_checkpoint', side_effect=[OSError('transient disk err'), real_req_rec()]):
            with self.assertRaises(ValueError):
                d.impl_verified(r1, reconcile=True)
        blk_rep_tr = d.load('stage-blocker')
        self.assertEqual(blk_rep_tr['resume_from'], 'modules.simplify')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
        d.file_for('stage-blocker').unlink(missing_ok=True)

        # V2R12-9 & V2R30-1: pre-bind CalledProcessError AND OSError in run_simplify_verified() must write stage-blocker.json
        # with head=rev, fail-closed resume_from (NOT illegal 'modules.simplify_verified'), AND preserve committed simplifier skills!
        self.assertEqual(d.simplify_route(), 'run')
        Path('parser.py').write_text('x = 1\n# clean\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'simplify U1')
        simp_head = d.head()
        simp_receipt = dict(
            status='complete', not_published=True, changed=True, mode_used='single-pass',
            summary='simplified', skills=['ce-simplify-code 2.0'], blocker=None,
        )
        with patch.object(d, 'require_impl_checkpoint', side_effect=subprocess.CalledProcessError(128, ['git'])):
            with self.assertRaisesRegex(ValueError, 'simplify|Git|Command'):
                d.simplified(simp_receipt)
        b_cpe = d.load('stage-blocker')
        self.assertEqual(b_cpe['observed_git']['head'], simp_head)
        self.assertEqual(b_cpe['resume_from'], 'unknown_state')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.simplify')
        self.assertIn('ce-simplify-code 2.0', b_cpe.get('inherited_skills', []))
        d.file_for('stage-blocker').unlink()
        with patch.object(d, 'require_impl_checkpoint', side_effect=OSError('fs hiccup')):
            with self.assertRaisesRegex(ValueError, 'fs hiccup'):
                d.simplified(simp_receipt)
        self.assertIn('ce-simplify-code 2.0', d.load('stage-blocker').get('inherited_skills', []))


class V2R17ParityAndFailClosedTests(ProviderSwitchTestBase):
    def test_v2r17_run_watch_provider_inspect_and_corrupt_artifact_parity(self):
        import review_commits as rc

        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        ready_adapter = _agy_ready_adapter
        # Reset back to pre-partition plan review to exercise plan_review, sizing, jump, and code/fix stages.
        for name in ('partition', 'partition-commit', 'completed', 'skipped', 'scope', 'verified', 'implemented',
                     'verification', 'modules-state', 'stage-blocker', 'stage-resume',
                     'recovery', 'replacement', 'fix-receipt', 'fix-evidence',
                     'plan-commit', 'acceptance-commit', 'acceptance'):
            d.file_for(name).unlink(missing_ok=True)
        d.git('reset', '--hard', '-q', self.approved_rev)
        sha0 = self.approved_rev

        # V2R17-8: Active running usage_limit attention MUST direct pausing/stopping before switch-context;
        # paused usage_limit attention allows direct switch-context.
        run_active = self._archon_run(ROOT_RUN, status='running', artifacts=self.parent_artifacts, home=self.parent_home)
        out_active = rw.inspect_run(
            ROOT_RUN,
            wait_event={'ok': True, 'runId': ROOT_RUN, 'result': 'attention',
                        'attention': {'kind': 'usage_limit', 'resumeAt': '2026-12-26T00:00:00Z'}},
            archon_fn=self._fake_archon({ROOT_RUN: run_active}),
        )
        self.assertTrue(any('pause' in o and 'switch-context' in o for o in out_active['recovery_options']))
        run_paused = self._archon_run(ROOT_RUN, status='paused', artifacts=self.parent_artifacts, home=self.parent_home)
        out_paused = rw.inspect_run(
            ROOT_RUN,
            wait_event={'ok': True, 'runId': ROOT_RUN, 'result': 'attention',
                        'attention': {'kind': 'usage_limit', 'resumeAt': '2026-12-26T00:00:00Z'}},
            archon_fn=self._fake_archon({ROOT_RUN: run_paused}),
        )
        self.assertTrue(any('switch-context' in o and 'first pause or stop' not in o for o in out_paused['recovery_options']))

        # V2R17-2 (plan_review): Corrupt non-dict stage-resume.json=[] fails closed with ValueError (NOT AttributeError)!
        plan_quota_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_review', error='OpenAI quota exhausted',
        )
        d.store('stage-resume', [])
        with self.assertRaisesRegex(ValueError, 'invalid stage resume'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: plan_quota_run}),
                adapter_inspector=ready_adapter,
            )
        with self.assertRaisesRegex(ValueError, 'invalid stage resume'):
            sb.matching_stage_resume(d, {'scope': 'plan', 'base': sha0}, 'plan_review')
        d.file_for('stage-resume').unlink()

        # V2R17-5 & V2R17-10 (plan_review): Clean non-receipt environment_unavailable allows direct switch;
        # dirty observed_git or instructions rejects direct switch across BOTH run_watch and provider_inspect!
        clean_plan_blk = sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='environment_unavailable',
            reason='OpenAI quota exhausted', base=sha0, head=sha0,
        )
        self.assertTrue(rw.review_blocker_allows_direct_switch(
            clean_plan_blk, kind='plan', has_recovery=False, has_replacement=False,
        ))
        sw_plan_clean, _ = pi.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon({ROOT_RUN: plan_quota_run}),
            adapter_inspector=ready_adapter,
        )
        self.assertTrue(sw_plan_clean['eligible'])
        out_plan_clean = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_quota_run}))
        self.assertNotIn('run `resume-stage` before switching provider', out_plan_clean['recovery_options'][0])
        # Negative: with instructions -> rejected by both!
        d.store('stage-blocker', {**clean_plan_blk, 'instructions': {'target': 'plan_review', 'note': 'n'}})
        self.assertFalse(rw.review_blocker_allows_direct_switch(
            d.load('stage-blocker'), kind='plan', has_recovery=False, has_replacement=False,
        ))
        with self.assertRaisesRegex(ValueError, 'plan review decision'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: plan_quota_run}),
                adapter_inspector=ready_adapter,
            )
        # Negative: dirty plan_review -> rejected by both run_watch and provider_inspect!
        base_plan = self.plan.read_text(encoding='utf-8')
        self.plan.write_text(base_plan + '\n# draft\n', encoding='utf-8')
        dirty_plan_blk = sb.record_stage_blocker(
            d, stage='review_plan.plan_review', module='plan', category='environment_unavailable',
            reason='OpenAI quota exhausted', base=sha0, head=sha0,
        )
        self.assertFalse(rw.review_blocker_allows_direct_switch(
            dirty_plan_blk, kind='plan', has_recovery=False, has_replacement=False,
        ))
        out_plan_dirty = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_quota_run}))
        self.assertNotIn('switch-context', out_plan_dirty['recovery_options'][0])
        self.assertIn('acceptance-context', out_plan_dirty['recovery_options'][0])
        with self.assertRaisesRegex(ValueError, 'uncommitted plan draft changes'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: plan_quota_run}),
                adapter_inspector=ready_adapter,
            )
        self.plan.write_text(base_plan, encoding='utf-8')
        d.file_for('stage-blocker').unlink()

        # V2R17-9: Plan review recovery with prerequisites MUST suppress acceptance-context/accept-plan!
        with self.assertRaises(ValueError):
            d.review_receipt('plan', sha0, {
                **self._report(coverage_complete=False, prerequisites=['grant workspace access'], decisions=['Q?']),
                'external_review': {'failure_class': 'quota_exhausted', 'failure_reason': 'quota exhausted'},
            })
        # V2R18-3: Corrupt non-dict stage-blocker.json ([] / null) and non-str plan-attempt fail closed in plan_acceptance.context!
        import plan_acceptance as pa
        for bad_blk in ([], None):
            d.store('stage-blocker', bad_blk)
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker'):
                pa.context(d)
        d.file_for('stage-blocker').unlink()
        saved_attempt = d.file_for('plan-attempt').read_text(encoding='utf-8') if d.file_for('plan-attempt').exists() else None
        d.store('plan-attempt', 123)
        with self.assertRaisesRegex(ValueError, 'invalid plan attempt'):
            pa.context(d)
        if saved_attempt is not None:
            d.file_for('plan-attempt').write_text(saved_attempt, encoding='utf-8')
        else:
            d.file_for('plan-attempt').unlink()
        plan_rcpt_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_receipt',
            error='blocked review: inspect recovery artifact and supply a fresh review; quota exhausted',
        )
        out_prereq = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_rcpt_run}))
        self.assertFalse(any('acceptance-context' in o or 'accept-plan' in o for o in out_prereq['recovery_options']))
        # Negative control: without prerequisites -> acceptance-context IS offered!
        rec_no_prereq = {**d.load('recovery'), 'report': {**d.load('recovery')['report'], 'prerequisites': []}}
        d.store('recovery', rec_no_prereq)
        out_no_prereq = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: plan_rcpt_run}))
        self.assertTrue(any('acceptance-context' in o for o in out_no_prereq['recovery_options']))

        # V2R17-6 (plan): Stale replacement + quota + recovery.report.decisions MUST NOT recommend direct switch!
        d.supply_review(d.recovery_context(), self._report(findings=['fix']))
        stale_plan_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='review_plan.plan_sha',
            error='OpenAI quota exhausted; review inputs changed; repeat recovery review',
        )
        # Mutate replacement token so provider_inspect also rejects stale replacement
        d.store('replacement', {**d.load('replacement'), 'token': '0' * 64})
        out_stale_plan = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: stale_plan_run}))
        self.assertNotIn('switch-context', out_stale_plan['recovery_options'][0])
        self.assertTrue(any('supply-review' in o and 'switch-context' in o for o in out_stale_plan['recovery_options']))
        with self.assertRaisesRegex(ValueError, 'review inputs changed; repeat recovery review'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: stale_plan_run}),
                adapter_inspector=ready_adapter,
            )
        d.file_for('recovery').unlink()
        d.file_for('replacement').unlink()

        # Finish plan review -> test V2R17-2 at switch_sizing (plan_done=True) & V2R17-3 half-seeded jump!
        clean_plan_rep = self._report()
        d.review_receipt('plan', sha0, clean_plan_rep)
        d.finish('plan', sha0, clean_plan_rep)
        sizing_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='size_modules', error='quota exhausted',
        )
        # V2R18-4 & V2R20-12: Corrupt non-dict / empty / partial execute-plan-run.json fails closed with ValueError (NOT TypeError/KeyError)!
        saved_run_txt = (self.parent_artifacts / 'execute-plan-run.json').read_text(encoding='utf-8')
        for bad_run in ('[]', 'null', '{}', json.dumps({'run_id': ROOT_RUN})):
            (self.parent_artifacts / 'execute-plan-run.json').write_text(bad_run, encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'invalid run identity|run intake binding mismatch'):
                pi.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon({ROOT_RUN: sizing_run}),
                    adapter_inspector=ready_adapter,
                )
        (self.parent_artifacts / 'execute-plan-run.json').write_text(saved_run_txt, encoding='utf-8')

        # V2R19-7: Legacy <=0.8.0 string plan-start remains accepted by artifact_store and triggers legacy guidance!
        d.store('plan-start', d.head())
        self.assertEqual(d.load('plan-start'), d.head())
        with self.assertRaisesRegex(ValueError, 'legacy workflow'):
            d.finish('plan', d.head(), self._report())
        d.file_for('plan-start').unlink()

        # V2R19-9 & V2R20-12: Corrupt empty AND partial dicts in recovery / replacement fail closed with ValueError (never raw KeyError).
        for bad_rec in ({}, {'kind': 'plan'}, {'kind': 'plan', 'sha': d.head()}):
            d.store('recovery', bad_rec)
            if 'kind' not in bad_rec:
                with self.assertRaisesRegex(ValueError, 'invalid recovery artifact'):
                    d.pending_review('plan')
            with self.assertRaisesRegex(ValueError, 'invalid recovery artifact'):
                d.recovery_context()
        d.file_for('recovery').unlink()
        for bad_rep in ({}, {'token': 'tok'}):
            d.store('replacement', bad_rep)
            with self.assertRaisesRegex(ValueError, 'malformed replacement review'):
                d.recovered_report()
        d.file_for('replacement').unlink()

        # V2R20-8: validate_report() rejects malformed skills immediately (never deferring to finish/versions),
        # while omitted skills remains accepted for legacy receipts!
        good_rep_no_skills = {k: v for k, v in self._report().items() if k != 'skills'}
        d.validate_report(good_rep_no_skills)
        for bad_skills in ('not-a-list', [123], None):
            with self.assertRaisesRegex(ValueError, 'skills'):
                d.validate_report({**self._report(), 'skills': bad_skills})

        # V2R19-6 & V2R20-9: Dirty working plan after clean plan finish still routes determine_resume_from to 'size_modules',
        # reports plan_review_completed=True in stage_status, AND refuses prepare_stage_resume(--from plan_review)!
        orig_plan_sz = self.plan.read_text(encoding='utf-8')
        self.plan.write_text(orig_plan_sz + '\n# accidental sizing edit\n', encoding='utf-8')
        try:
            obs_dirty_plan = sb.observe_git_state(d)
            self.assertEqual(sb.determine_resume_from(d, 'size_modules', obs_dirty_plan), 'size_modules')
            st_dirty_plan = sd.stage_status(d)
            self.assertTrue(st_dirty_plan['plan_review_completed'])
            self.assertEqual(st_dirty_plan['first_unverified_step'], 'size_modules')
        finally:
            self.plan.write_text(orig_plan_sz, encoding='utf-8')
        # Non-drifted concluded plan-commit at exact HEAD refuses --from plan_review with 'resume size_modules instead'.
        with self.assertRaisesRegex(ValueError, 'plan review has already concluded; resume size_modules instead'):
            sd.prepare_stage_resume(d, resume_from='plan_review')
        # V2R20-9, V2R21-2 & V2R21-6: Drifted switch_sizing / drifted acceptance-commit MUST report plan_review_completed=False,
        # first_unverified_step='unknown_state', pre-partition unknown_state unblock_condition, AND refuse resume without clearing blocker!
        saved_pc = d.load('plan-commit')
        d.file_for('plan-commit').unlink()
        d.store('switch', {'resume_mode': 'switch_sizing', 'reviewed_sha_for_sizing': '0' * 40})
        blk_sw_drift = sb.record_stage_blocker(
            d, stage='size_modules', module='partition', category='environment_unavailable',
            reason='sizing quota', head=d.head(),
        )
        try:
            self.assertEqual(blk_sw_drift['resume_from'], 'unknown_state')
            self.assertIn('HEAD no longer matches the concluded plan/sizing commit', blk_sw_drift['unblock_condition'])
            st_sw_drift = sd.stage_status(d)
            self.assertFalse(st_sw_drift['plan_review_completed'])
            self.assertEqual(st_sw_drift['first_unverified_step'], 'unknown_state')
            with self.assertRaisesRegex(ValueError, 'unknown_state: plan review has already concluded, but HEAD no longer matches'):
                sd.prepare_stage_resume(d, resume_from='plan_review')
            self.assertTrue(d.file_for('stage-blocker').exists())
            d.file_for('switch').unlink()
            d.store('acceptance', {'accepted_by': 'Alice'})
            d.store('acceptance-commit', {'result': d.ACCEPTED, 'parent': '0' * 40})
            with self.assertRaisesRegex(ValueError, 'unknown_state: plan review has already concluded, but HEAD no longer matches'):
                sd.prepare_stage_resume(d, resume_from='plan_review')
        finally:
            for nm in ('switch', 'acceptance', 'acceptance-commit', 'stage-blocker'):
                d.file_for(nm).unlink(missing_ok=True)
            d.store('plan-commit', saved_pc)

        # V2R20-6, V2R21-5 & V2R22-4: Empty AND single-field-corrupt commit-intent artifacts fail closed with 'Corrupted'!
        obs_now = sb.observe_git_state(d)
        for key, payloads in (
            ('jump-commit', ({},)),
            ('partition-commit', ({},)),
            ('acceptance-commit', ({}, {'parent': '0' * 40, 'result': 'bogus'}, {'parent': 'not-a-sha', 'result': d.ACCEPTED})),
            ('plan-commit', ({}, {'parent': '0' * 40, 'result': 'bogus'}, {'parent': 'not-a-sha', 'result': 'clean'})),
        ):
            saved_k = d.load(key) if d.file_for(key).exists() else None
            try:
                for payload in payloads:
                    d.store(key, payload)
                    res = rc.pending_pre_partition_publication(d, obs_now)
                    self.assertIsNotNone(res, (key, payload))
                    self.assertEqual(res[0], 'unknown_state', f'{key} {payload}: {res}')
                    self.assertIn('Corrupted', res[1], f'{key} {payload}: {res}')
            finally:
                if saved_k is not None:
                    d.store(key, saved_k)
                else:
                    d.file_for(key).unlink(missing_ok=True)
        for cc_payload in ({}, {'parent': '0' * 40, 'result': 'bogus'}, {'parent': 'not-a-sha', 'result': 'again'}):
            d.store('code-commit', cc_payload)
            try:
                res_cc = rc.pending_fix_publication(d, {'scope': 'U1', 'base': d.head()}, obs_now)
                self.assertIsNotNone(res_cc, cc_payload)
                self.assertEqual(res_cc[0], 'unknown_state', f'code-commit {cc_payload}: {res_cc}')
                self.assertIn('Corrupted', res_cc[1], f'code-commit {cc_payload}: {res_cc}')
            finally:
                d.file_for('code-commit').unlink(missing_ok=True)

        # V2R22-2: Mid-prepare pre-partition commit intents with drifted HEAD ('prepare' in intent and parent != HEAD)
        # MUST fail closed as unknown_state across jump/partition/acceptance/plan commit intents!
        for key, payload in (
            ('jump-commit', {'parent': '0' * 40, 'prepare': {'journal': 'j'}}),
            ('partition-commit', {'parent': '0' * 40, 'prepare': {'journal': 'm'}}),
            ('acceptance-commit', {'parent': '0' * 40, 'result': d.ACCEPTED, 'prepare': {'journal': 'p'}}),
            ('plan-commit', {'parent': '0' * 40, 'result': 'clean', 'prepare': {'journal': 'p'}}),
            ('plan-commit', {'parent': '0' * 40, 'result': 'again', 'prepare': {'journal': 'p'}}),
        ):
            saved_k = d.load(key) if d.file_for(key).exists() else None
            d.store(key, payload)
            try:
                res_prep = rc.pending_pre_partition_publication(d, obs_now)
                self.assertIsNotNone(res_prep, (key, payload))
                self.assertEqual(res_prep[0], 'unknown_state', f'{key}: {res_prep}')
                self.assertIn('parent no longer matches HEAD', res_prep[1], f'{key}: {res_prep}')
            finally:
                if saved_k is not None:
                    d.store(key, saved_k)
                else:
                    d.file_for(key).unlink(missing_ok=True)

        # V2R22-1: Hook-pending partition-commit and Git outage with category promotion MUST NOT emit false HEAD-drift!
        d.store('partition-commit', {'parent': d.head(), 'subject': 'execute-plan: partition'})
        try:
            blk_hook = sb.record_stage_blocker(
                d, stage='size_modules', module='partition', category='environment_unavailable',
                reason='hook failed', head=d.head(),
            )
            self.assertEqual(blk_hook['resume_from'], 'unknown_state')
            self.assertIn('partition commit hook may have run', blk_hook['unblock_condition'])
            self.assertNotIn('HEAD no longer matches', blk_hook['unblock_condition'])
        finally:
            d.file_for('partition-commit').unlink(missing_ok=True)
            d.file_for('stage-blocker').unlink(missing_ok=True)
        # Git outage with human_decision_required promotion MUST preserve Git-inspection guidance (never HEAD drift)!
        with patch.object(sb, 'observe_git_state', side_effect=OSError('git broken')):
            blk_git_out = sb.record_stage_blocker(
                d, stage='size_modules', module='partition', category='environment_unavailable',
                reason='git broken', questions=['Continue?'],
            )
        self.assertEqual(blk_git_out['category'], 'human_decision_required')
        self.assertIn('Restore Git inspection', blk_git_out['unblock_condition'])
        self.assertNotIn('HEAD no longer matches', blk_git_out['unblock_condition'])
        d.file_for('stage-blocker').unlink(missing_ok=True)

        # V2R22-3: Mid-prepare partition-commit + exit-130 blocker replays cleanly via sizing_base() + sizing_route()
        # (no CLI recovery deadlock) and retires stage-blocker.json!
        rev_sz = d.head()
        proposal_v2r22 = {'modules': [
            {'refs': ['U1'], 'reason': 'core', 'acceptance': 'u1 passes'},
            {'refs': ['U5', 'U2'], 'reason': 'extra', 'acceptance': 'u5/u2 pass'},
        ]}
        orig_store_ep = d.store
        def _interrupt_mid_prepare(key, value):
            orig_store_ep(key, value)
            if key == 'partition-commit' and isinstance(value, dict) and 'prepare' in value:
                raise OSError('interrupted mid-prepare')
        with patch.object(d, 'store', side_effect=_interrupt_mid_prepare):
            with self.assertRaisesRegex(OSError, 'interrupted mid-prepare'):
                d.prepare(proposal_v2r22, rev_sz)
        self.assertTrue(d.file_for('partition-commit').exists())
        self.assertIn('prepare', d.load('partition-commit'))
        blk_mid = sd.record_stage_failure_cli(d, ['sizing.partition', '--exit-code', '130'])
        self.assertIn('replay the prepared partition commit', blk_mid['unblock_condition'])
        self.assertNotIn('clean/restore unexpected edits', blk_mid['unblock_condition'])
        # V2R23-3 (T-1): Malformed direct prepare('{', rev_sz) during mid-prepare replay MUST still respect blocker!
        with self.assertRaisesRegex(ValueError, 'resume blocked pending scene inspection'):
            d.prepare('{', rev_sz)
        self.assertEqual(d.load('stage-blocker'), blk_mid)
        self.assertEqual(d.sizing_base(), rev_sz)
        self.assertEqual(d.sizing_route(rev_sz), 'partitioned')
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertTrue(d.file_for('partition').exists())
        # Reset repo/artifacts back to rev_sz for the downstream partition+implement sequence below.
        d.git('reset', '--hard', rev_sz)
        for nm in ('partition', 'partition-commit', 'modules-state', 'completed', 'stage-blocker-history'):
            d.file_for(nm).unlink(missing_ok=True)
        # V2R23-2: Mid-prepare partition-commit with drifted parent MUST fail closed in reviewed_sizing_base()!
        d.store('partition-commit', {'parent': '0' * 40, 'prepare': {'journal': 'm'}})
        try:
            with self.assertRaisesRegex(ValueError, 'Prepared partition commit parent no longer matches HEAD'):
                d.reviewed_sizing_base()
        finally:
            d.file_for('partition-commit').unlink(missing_ok=True)
        # V2R23-3 (T-1): Negative control — without a mid-prepare partition-commit, sizing_base() and prepare() MUST block!
        sd.record_stage_failure_cli(d, ['sizing.partition', '--exit-code', '130'])
        try:
            with self.assertRaisesRegex(ValueError, 'resume blocked pending scene inspection'):
                d.sizing_base()
            with self.assertRaisesRegex(ValueError, 'resume blocked pending scene inspection'):
                d.prepare(proposal_v2r22, rev_sz)
        finally:
            d.file_for('stage-blocker').unlink(missing_ok=True)

        # V2R20-5: Malformed stage-blocker fields (missing reason / non-list decision_questions / missing attempt)
        # and empty scope.json fail closed without raw KeyError/TypeError!
        for bad_hd in (
            {'stage': 'modules.implement', 'module': 'U1', 'category': 'human_decision_required'},
            {'stage': 'modules.implement', 'module': 'U1', 'category': 'human_decision_required', 'decision_questions': 'bad-str'},
            {'stage': 'modules.implement', 'module': 'U1', 'category': 'human_decision_required', 'decision_questions': None},
        ):
            d.store('stage-blocker', bad_hd)
            rec_hd = sb.record_stage_blocker(
                d, stage='modules.implement', module='U1', category='unknown_state', reason='follow-up', head=d.head(),
            )
            self.assertEqual(rec_hd['category'], 'human_decision_required')
        self.assertIsNone(sd._interrupted_rework(d, {'sha': d.head(), 'scope': 'U1'}, 'modules.fix_code', {'failed_fix_digest': 'abc'}, {}, 'abc'))
        sd._store_resume_checkpoint(
            d, 'plan_review', 'review_plan.plan_review', 'plan', d.head(), obs_now,
            blocker={'stage': 'review_plan.plan_review', 'category': 'human_decision_required', 'decision_questions': None},
            note='Use option A', resolution='resumed',
        )
        cp_null_q = d.load('stage-resume')
        self.assertTrue(cp_null_q['answers_decision'])
        self.assertNotIn('decision_questions', cp_null_q)
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('scope', {})
        try:
            with patch.object(sd, 'parse_raw_receipt', return_value=({'complete': True}, None, None)), \
                 patch.object(sys, 'stdin', io.StringIO('{"complete": true}')):
                with self.assertRaisesRegex(ValueError, 'invalid scope|no active module scope'):
                    sd.record_stage_failure_cli(
                        d, ['modules.fix_code', '--module', 'U1', '--reason', 'failed', '--stdin-receipt'],
                    )
        finally:
            d.file_for('scope').unlink(missing_ok=True)

        d.store('stage-blocker', [])
        with self.assertRaisesRegex(ValueError, 'invalid stage blocker'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: sizing_run}),
                adapter_inspector=ready_adapter,
            )
        # V2R18-10, V2R19-8, T-3, T-4: Incomplete/missing-header stage-blocker dicts fail closed everywhere (no KeyError/AttributeError)!
        d.store('stage-blocker', {})
        with self.assertRaisesRegex(ValueError, 'resolve the sizing blocker'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: sizing_run}),
                adapter_inspector=ready_adapter,
            )
        for bad_hdr in (
            {},
            {'stage': 'size_modules', 'retry_policy': {'safe_to_retry': True}},
            {'stage': 'size_modules', 'category': '  ', 'retry_policy': {'safe_to_retry': True}},
            {'category': 'unknown_state'},
            {'stage': '  ', 'category': 'unknown_state'},
            {'stage': None, 'category': 'unknown_state'},
        ):
            d.store('stage-blocker', bad_hdr)
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker: missing stage or category'):
                sb.check_blocking_before_stage(d, {'scope': 'partition', 'base': d.head()}, stage_prefix='size_modules')
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker: missing stage or category'):
                sd.stage_status(d)
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker: missing stage or category'):
                sd.prepare_stage_resume(d)
        # T-3: Minimal/malformed stage-blocker dicts with valid header format cleanly via format_blocker_error (never KeyError/TypeError).
        for partial_blk in (
            {'stage': 'size_modules', 'category': 'unknown_state'},
            {'stage': 'size_modules', 'category': 'unknown_state', 'observed_git': 'bad', 'decision_questions': 'bad'},
        ):
            d.store('stage-blocker', partial_blk)
            with self.assertRaises(ValueError) as fmt_ctx:
                sb.check_blocking_before_stage(d, {'scope': 'partition', 'base': d.head()}, stage_prefix='size_modules')
            msg = str(fmt_ctx.exception)
            for token in ('unknown_state', 'head=unknown', 'dirty=unknown', 'diagnostics='):
                self.assertIn(token, msg)
        d.file_for('stage-blocker').unlink()
        d.store('stage-resume', [])
        with self.assertRaisesRegex(ValueError, 'invalid stage resume'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: sizing_run}),
                adapter_inspector=ready_adapter,
            )
        d.file_for('stage-resume').unlink()

        # V2R17-3: Half-seeded jump (jump-commit + partition, no jump) -> determine_resume_from == 'intake'!
        pre_jump_sha = d.head()
        d.git('commit', '--allow-empty', '-qm', 'execute-plan: jump')
        try:
            d.store('jump-commit', {'parent': pre_jump_sha, 'tree': d.git('rev-parse', 'HEAD^{tree}'),
                                    'subject': 'execute-plan: jump'})
            d.store('partition', {'reviewed_sha': d.head(), 'base': d.head(), 'modules': [{'refs': ['U1']}]})
            obs_half = sb.observe_git_state(d)
            self.assertEqual(rc.pending_pre_partition_publication(d, obs_half)[0], 'intake')
            self.assertEqual(sb.determine_resume_from(d, 'intake', obs_half), 'intake')
            # Negative control: once jump.json exists, normal post-partition selects 'modules.select'.
            d.store('jump', {'jump_id': 'j1'})
            self.assertEqual(sb.determine_resume_from(d, 'intake', obs_half), 'modules.select')
        finally:
            d.git('reset', '--hard', '-q', pre_jump_sha)
            for nm in ('jump-commit', 'partition', 'jump'):
                d.file_for(nm).unlink(missing_ok=True)

        # Partition + implement U1 -> reach code_review to test V2R17-1, V2R17-5, V2R17-6, V2R17-7, V2R17-10!
        d.prepare({'modules': [
            {'refs': ['U1'], 'reason': 'core', 'acceptance': 'u1 passes'},
            {'refs': ['U5', 'U2'], 'reason': 'extra', 'acceptance': 'u5/u2 pass'},
        ]}, d.head())
        # V2R33-2 (V2R33-REL-2): After partition.json exists with no active scope (or all modules resolved),
        # drifted HEAD beyond expected_base MUST classify as unknown_state and prepare_stage_resume MUST NOT clear blocker!
        part_base_v33 = d.head()
        d.git('commit', '--allow-empty', '-qm', 'stray commit after partition')
        try:
            sb.record_stage_blocker(d, stage='modules.select', module='partition', category='environment_unavailable',
                                    reason='transient select error')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
            # V2R34-8 (T-V2R34-3): post-partition drifted HEAD via stage='size_modules' and stage='partition' -> unknown_state!
            drifted_part_obs = sb.observe_git_state(d)
            self.assertEqual(sb.determine_resume_from(d, 'size_modules', drifted_part_obs), 'unknown_state')
            self.assertEqual(sb.determine_resume_from(d, 'partition', drifted_part_obs), 'unknown_state')
            with self.assertRaisesRegex(ValueError, 'unknown_state'):
                sd.prepare_stage_resume(d)
            self.assertTrue(d.file_for('stage-blocker').exists())
            with patch.object(sd, 'determine_resume_from', return_value='modules.select'):
                with self.assertRaisesRegex(ValueError, 'HEAD does not match the expected module base'):
                    sd.prepare_stage_resume(d, resume_from='modules.select')
            self.assertTrue(d.file_for('stage-blocker').exists())
            # Also when all modules are resolved (multi-module -> final_review.code_review; single-module -> done),
            # drifted HEAD still returns unknown_state!
            self.assertEqual(
                sb._next_after_module_resolution(d, sb.observe_git_state(d), completed={'U1': part_base_v33, 'U5,U2': part_base_v33}, skipped={}),
                'unknown_state',
            )
        finally:
            d.git('reset', '--hard', '-q', part_base_v33)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.select')
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.select')
        self.assertFalse(d.file_for('stage-blocker').exists())

        ctx1 = d.select()
        Path('u1.py').write_text('x = 1\n')
        Path('test_u1.py').write_text('import u1\nassert u1.x == 1\n')
        d.git('add', 'u1.py', 'test_u1.py')
        d.git('commit', '-qm', 'impl U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        h0 = d.begin('code')

        # V2R23-4 (T-2) & V2R23-1: Post-partition hook-pending and drifted mid-prepare code-commit fail closed!
        d.store('code-commit', {'parent': h0, 'result': 'again'})
        try:
            blk_cc_hook = sb.record_stage_blocker(
                d, stage='modules.code_commit', module='U1', category='environment_unavailable',
                reason='hook failed', base=ctx1['base'], head=h0,
            )
            self.assertEqual(blk_cc_hook['resume_from'], 'unknown_state')
            self.assertIn('fix commit hook may have run', blk_cc_hook['unblock_condition'])
            self.assertNotIn('implementation checkpoint', blk_cc_hook['unblock_condition'])
        finally:
            d.file_for('code-commit').unlink(missing_ok=True)
            d.file_for('stage-blocker').unlink(missing_ok=True)

        obs_u1 = sb.observe_git_state(d, base=ctx1['base'])
        for cc_res, expected_noun in (('again', 'fix'), ('clean', 'clean review')):
            d.store('code-commit', {'parent': '0' * 40, 'result': cc_res, 'prepare': {'journal': 'c'}})
            try:
                pub_u1 = rc.pending_fix_publication(d, ctx1, obs_u1)
                self.assertEqual(pub_u1[0], 'unknown_state')
                self.assertIn(f'Prepared {expected_noun} commit parent no longer matches HEAD', pub_u1[1])
                self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
                with self.assertRaisesRegex(ValueError, 'parent no longer matches HEAD'):
                    sd.prepare_stage_resume(d)
                # Final-plan scope MUST NOT wipe fix-receipt/fix-evidence/stage-blocker on drifted mid-prepare code-commit!
                d.store('scope', {'scope': 'final-plan', 'base': ctx1['base']})
                d.store('fix-receipt', {'scope': 'final-plan', 'base': ctx1['base'], 'sha': h0, 'report': self._report(findings=['x'])})
                d.store('fix-evidence', {'scope': 'final-plan', 'base': ctx1['base'], 'sha': h0})
                sb.record_stage_blocker(
                    d, stage='final_review.code_commit', module='final-plan', category='environment_unavailable',
                    reason='interrupted', base=ctx1['base'], head=h0,
                )
                try:
                    self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
                    with self.assertRaisesRegex(ValueError, 'parent no longer matches HEAD'):
                        sd.prepare_stage_resume(d)
                    self.assertTrue(d.file_for('fix-receipt').exists())
                    self.assertTrue(d.file_for('fix-evidence').exists())
                    self.assertTrue(d.file_for('stage-blocker').exists())
                finally:
                    d.store('scope', ctx1)
                    for nm in ('fix-receipt', 'fix-evidence', 'stage-blocker'):
                        d.file_for(nm).unlink(missing_ok=True)
            finally:
                d.file_for('code-commit').unlink(missing_ok=True)
        # Negative control: landed code-commit (no 'prepare', parent != HEAD) returns None from pending_fix_publication!
        d.store('code-commit', {'parent': '0' * 40, 'result': 'again'})
        try:
            self.assertIsNone(rc.pending_fix_publication(d, ctx1, obs_u1))
        finally:
            d.file_for('code-commit').unlink(missing_ok=True)

        # V2R17-5 (code_action vs code_review & receipt without recovery):
        ca_blk = sb.record_stage_blocker(
            d, stage='modules.review_code.code_action', module='U1', category='environment_unavailable',
            reason='pytest binary missing', base=ctx1['base'], head=h0,
        )
        self.assertFalse(rw.review_blocker_allows_direct_switch(
            ca_blk, kind='code', has_recovery=False, has_replacement=False,
        ))
        ca_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_action', error='quota exhausted',
        )
        with self.assertRaisesRegex(ValueError, 'resume-stage --from review'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: ca_run}),
                adapter_inspector=ready_adapter,
            )
        out_ca = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: ca_run}))
        self.assertIn('run `resume-stage` before switching provider', out_ca['recovery_options'][0])
        # Receipt-stage environment_unavailable WITHOUT recovery.json -> both reject direct switch!
        rcpt_no_rec_opts = rw._failure_recovery_options(
            ROOT_RUN, 'final_review.code_receipt', 'quota exhausted', None,
            recovery_active=None,
            stage_blocker_active={
                'stage': 'final_review.code_receipt', 'status': 'blocked', 'category': 'environment_unavailable',
                'retry_policy': {'safe_to_retry': True}, 'observed_git': {'dirty': False},
            },
            has_decisions=False,
        )
        self.assertIn('run `resume-stage` before switching provider', rcpt_no_rec_opts[0])
        # Clean code_review environment_unavailable (no instructions) -> BOTH allow direct switch!
        cr_blk = sb.record_stage_blocker(
            d, stage='modules.review_code.code_review', module='U1', category='environment_unavailable',
            reason='OpenAI quota exhausted', base=ctx1['base'], head=h0,
        )
        self.assertTrue(rw.review_blocker_allows_direct_switch(
            cr_blk, kind='code', has_recovery=False, has_replacement=False,
        ))
        cr_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_review', error='OpenAI quota exhausted',
        )
        sw_cr, _ = pi.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon({ROOT_RUN: cr_run}),
            adapter_inspector=ready_adapter,
        )
        self.assertTrue(sw_cr['eligible'])
        # V2R17-10 & V2R18-7 (dirty code_review): dirty worktree routes resume_from='modules.review_code'
        # (NOT modules.fix_code without fix-receipt), emits clean-first unblock_condition, and rejects direct switch!
        Path('u1.py').write_text('x = 2\n')
        dirty_cr_blk = sb.record_stage_blocker(
            d, stage='modules.review_code.code_review', module='U1', category='environment_unavailable',
            reason='OpenAI quota exhausted', base=ctx1['base'], head=h0,
        )
        self.assertEqual(dirty_cr_blk['resume_from'], 'modules.review_code')
        self.assertIn('clean', dirty_cr_blk['unblock_condition'].lower())
        # V2R19-10 (T-5) & V2R24-1: Dirty final_review.code_review on an authorized final-plan HEAD routes to
        # final_review.code_review (and final_review.fix_code -> final_review.fix_code), while an unauthorized HEAD
        # without fix-receipt MUST fail closed to unknown_state!
        saved_scope = d.load('scope')
        saved_verified = d.load('verified') if d.file_for('verified').exists() else None
        d.store('scope', {'scope': 'final-plan', 'base': ctx1['base']})
        try:
            obs_final_dirty = sb.observe_git_state(d, base=ctx1['base'])
            # Without verified=['final-plan', ...] or all modules resolved, HEAD is unauthorized -> unknown_state!
            self.assertEqual(sb.determine_resume_from(d, 'final_review.code_review', obs_final_dirty), 'unknown_state')
            d.store('verified', ['final-plan', ctx1['base'], h0])
            self.assertEqual(sb.determine_resume_from(d, 'final_review.code_review', obs_final_dirty), 'final_review.code_review')
            self.assertEqual(sb.determine_resume_from(d, 'final_review.fix_code', obs_final_dirty), 'final_review.fix_code')
        finally:
            d.store('scope', saved_scope)
            if saved_verified is not None:
                d.store('verified', saved_verified)
            else:
                d.file_for('verified').unlink(missing_ok=True)
        self.assertFalse(rw.review_blocker_allows_direct_switch(
            dirty_cr_blk, kind='code', has_recovery=False, has_replacement=False,
        ))
        out_dirty_cr = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: cr_run}))
        self.assertIn('dirty read-only review checkout', out_dirty_cr['recovery_options'][0])
        self.assertNotIn('switch-context', out_dirty_cr['recovery_options'][0])
        Path('u1.py').write_text('x = 1\n')

        # V2R17-1 & V2R17-7: Code review with recovery.json + non-receipt code_review blocker + replacement.json!
        d.file_for('stage-blocker').unlink()
        with self.assertRaises(ValueError):
            d.review_receipt('code', h0, {
                **self._report(coverage_complete=False, blockers=['quota']),
                'external_review': {'failure_class': 'quota_exhausted', 'failure_reason': 'quota exhausted'},
            })
        sb.record_stage_blocker(
            d, stage='modules.review_code.code_review', module='U1', category='environment_unavailable',
            reason='OpenAI quota exhausted', base=ctx1['base'], head=h0,
        )
        cr_route_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_route',
            error=f"OpenAI quota exhausted; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}",
        )
        # V2R17-1 (without replacement): direct switch at [1], fallback at [2] includes supply-review + resume-stage!
        out_cr_q_no_repl = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: cr_route_run}))
        self.assertIn('switch-context', out_cr_q_no_repl['recovery_options'][1])
        self.assertIn('resume-stage --from review', out_cr_q_no_repl['recovery_options'][2])
        # V2R17-1 (with valid replacement): fallback notes replacement already recorded + resume-stage --from review!
        d.supply_review(d.recovery_context(), self._report(findings=['fix bug']))
        out_cr_q_repl = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: cr_route_run}))
        self.assertIn('switch-context', out_cr_q_repl['recovery_options'][1])
        self.assertIn('already recorded', out_cr_q_repl['recovery_options'][2])
        self.assertIn('resume-stage --from review', out_cr_q_repl['recovery_options'][2])
        # V2R17-7: Non-quota CE recovery with valid replacement + non-receipt blocker -> NO dead-end CE artifact commands!
        rec_nonq = {k: v for k, v in d.load('recovery').items() if k != 'external_review'}
        rec_nonq['report'] = {k: v for k, v in rec_nonq['report'].items() if k != 'external_review'}
        rec_nonq.update(ce_artifacts={'dir': '/tmp/ce'}, reason='interrupted')
        d.store('recovery', rec_nonq)
        sb.record_stage_blocker(
            d, stage='modules.review_code.code_review', module='U1', category='unknown_state',
            reason='interrupted', base=ctx1['base'], head=h0,
        )
        ce_nonq_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_route',
            error=f"resume blocked; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}",
        )
        out_ce_repl = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: ce_nonq_run}))
        self.assertIn('resume-stage --from review', out_ce_repl['recovery_options'][0])
        self.assertFalse(any('resume-review-artifacts' in o or 'fresh-review-artifacts' in o
                             for o in out_ce_repl['recovery_options']))
        # Negative control (V2R17-7): without replacement, CE artifact recovery IS emitted!
        saved_repl = d.load('replacement')
        d.file_for('replacement').unlink()
        out_ce_no_repl = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: ce_nonq_run}))
        self.assertTrue(any('resume-review-artifacts' in o for o in out_ce_no_repl['recovery_options']))

        # V2R17-6 (code): Stale replacement + quota + recovery.report.decisions -> NO direct switch + stale notice!
        d.file_for('stage-blocker').unlink()
        d.store('recovery', {
            **d.load('recovery'),
            'reason': 'quota exhausted',
            'report': {**d.load('recovery')['report'], 'decisions': ['Pick strategy?']},
        })
        d.store('replacement', {**saved_repl, 'token': '0' * 64})
        stale_code_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_route',
            error='OpenAI quota exhausted; review inputs changed; repeat recovery review',
        )
        out_stale_code = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: stale_code_run}))
        self.assertTrue(any('replacement is stale' in o for o in out_stale_code['recovery_options']))
        self.assertFalse(any(o.startswith('With explicit human authorization, run `switch-context')
                             for o in out_stale_code['recovery_options']))
        with self.assertRaisesRegex(ValueError, 'review inputs changed; repeat recovery review'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: stale_code_run}),
                adapter_inspector=ready_adapter,
            )
        # Negative control: stale code replacement + quota + NO decisions -> direct switch offered AND stale notice kept!
        d.store('recovery', {**d.load('recovery'), 'report': {**d.load('recovery')['report'], 'decisions': []}})
        out_stale_code_ok = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: stale_code_run}))
        self.assertIn('switch-context', out_stale_code_ok['recovery_options'][1])
        self.assertTrue(any('replacement is stale' in o for o in out_stale_code_ok['recovery_options']))
        d.file_for('recovery').unlink()
        d.file_for('replacement').unlink()

        # Enter fix_code stage -> test V2R17-2 (corrupt stage-resume at fix_code) & V2R17-11 (active rework_by)!
        self.assertEqual(d.review_action(h0, self._report(findings=['fix u1'])), 'fix')
        fix_quota_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.fix_code', error='OpenAI quota exhausted',
        )
        # V2R17-2 (fix_code): corrupt stage-resume=['bad'] fails closed (NOT eligible=True)!
        d.store('stage-resume', ['bad'])
        with self.assertRaisesRegex(ValueError, 'invalid stage resume'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: fix_quota_run}),
                adapter_inspector=ready_adapter,
            )
        d.file_for('stage-resume').unlink()

        # V2R17-11: Active --rework-fix (rework_by='Alice') suppresses switch-context on bare & blocked quota stops!
        d.store('stage-resume', {
            'schema_version': sd.SCHEMA_VERSION, 'target': 'fix_code', 'resume_from': 'modules.fix_code',
            'module': 'U1', 'base': ctx1['base'], 'head': h0,
            'worktree_digest': sd.worktree_digest(d, sd.observe_git_state(d, base=ctx1['base'])),
            'dirty': False, 'commits_ahead': 1, 'changed_paths': ['u1.py', 'test_u1.py'],
            'rework_by': 'Alice', 'note': 'fix logic',
        })
        with self.assertRaisesRegex(ValueError, 'active rework authorization cannot transfer'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: fix_quota_run}),
                adapter_inspector=ready_adapter,
            )
        out_rework_bare = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: fix_quota_run}))
        self.assertIn('rework_by', out_rework_bare['recovery_options'][0])
        self.assertFalse(any(o.startswith('With explicit human authorization, run `switch-context')
                             for o in out_rework_bare['recovery_options']))
        # Also via stage-blocker.instructions.rework_by (after stage-resume consumed):
        d.file_for('stage-resume').unlink()
        blk_rw = sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='environment_unavailable',
            reason='OpenAI quota exhausted', base=ctx1['base'], head=h0,
        )
        d.store('stage-blocker', {**blk_rw, 'instructions': {'target': 'fix_code', 'rework_by': 'Alice', 'note': 'fix'}})
        out_rework_blk = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: fix_quota_run}))
        self.assertIn('rework_by', out_rework_blk['recovery_options'][0])
        self.assertFalse(any(o.startswith('With explicit human authorization, run `switch-context')
                             for o in out_rework_blk['recovery_options']))
        # Negative control: non-rework fix_code quota stop DOES offer switch-context!
        d.file_for('stage-blocker').unlink()
        out_fix_normal = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: fix_quota_run}))
        self.assertTrue(any('switch-context' in o for o in out_fix_normal['recovery_options']))

    def test_v2r17_check_fix_matching_receipt_outages_and_seeder_write_order(self):
        import stage_jump as sj

        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        ctx = d.select()
        Path('u1.py').write_text('x = 1\n')
        Path('test_u1.py').write_text('import u1\nassert u1.x == 1\n')
        d.git('add', 'u1.py', 'test_u1.py')
        d.git('commit', '-qm', 'impl U1')
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        h0 = d.begin('code')
        self.assertEqual(d.review_action(h0, self._report(findings=['fix u1'])), 'fix')
        Path('u1.py').write_text('x = 2\n')
        good_fix = make_fix_receipt(
            behavior_change=True,
            verification_evidence=[make_entry('U1', reused=['test_u1.py'], commands=(('python3 test_u1.py', 'ok'),))],
        )

        # V2R17-4 (L1097): Normal first complete=True dirty fix with Git outage in _matching_fix_receipt ->
        # wraps as ValueError, records environment_unavailable stage-blocker, AND locks the completed candidate!
        with patch.object(d, '_matching_fix_receipt', side_effect=subprocess.CalledProcessError(128, ['git', 'diff'])):
            with self.assertRaisesRegex(ValueError, 'cannot validate fix receipt'):
                d.check_fix(h0, good_fix)
        blk1 = d.load('stage-blocker')
        self.assertEqual(blk1['category'], 'environment_unavailable')
        self.assertTrue(blk1.get('evidence_only_recovery'))
        self.assertTrue(bool((blk1.get('fix_capture') or {}).get('non_test_snapshot'))
                        or bool((blk1.get('fix_capture') or {}).get('capture_digest')))

        # V2R17-4 (L1064): Prior unlocked blocker + complete=True dirty fix with outage -> locks completed candidate!
        d.file_for('stage-blocker').unlink()
        unlocked_fr = {k: v for k, v in d.load('fix-receipt').items() if k not in ('non_test_snapshot', 'capture_digest')}
        d.store('fix-receipt', unlocked_fr)
        sb.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='unknown_state',
            reason='prior incomplete attempt', base=ctx['base'], head=h0,
        )
        with patch.object(d, '_matching_fix_receipt', side_effect=subprocess.CalledProcessError(128, ['git', 'diff'])):
            with self.assertRaisesRegex(ValueError, 'cannot validate fix receipt'):
                d.check_fix(h0, good_fix)
        blk2 = d.load('stage-blocker')
        self.assertEqual(blk2['category'], 'environment_unavailable')
        self.assertTrue(blk2.get('evidence_only_recovery'))
        self.assertTrue(bool((blk2.get('fix_capture') or {}).get('non_test_snapshot')))
        # Protected path MUST be rejected BEFORE _matching_fix_receipt runs!
        orig_plan = self.plan.read_text(encoding='utf-8')
        self.plan.write_text(orig_plan + '\n# bad\n', encoding='utf-8')
        with patch.object(d, '_matching_fix_receipt', side_effect=subprocess.CalledProcessError(128, ['git', 'diff'])):
            with self.assertRaisesRegex(ValueError, 'protected paths'):
                d.check_fix(h0, good_fix)
        self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')
        self.plan.write_text(orig_plan, encoding='utf-8')

        # V2R17-4 (L1192): Locked fix + complete=False + verification_failed + verification_evidence outage -> wrapped!
        d.file_for('stage-blocker').unlink()
        saved_fr = d.load('fix-receipt')
        d.store('fix-receipt', {**saved_fr, 'non_test_snapshot': blk2['fix_capture']['non_test_snapshot']})
        fail_fix_rcpt = {
            'complete': False, 'behavior_change': False, 'evidence': 'tests failed',
            'verification_evidence': [make_entry('U1', commands=(('python3 test_u1.py', 'fail'),))],
            'blocker': {'category': 'verification_failed', 'reason': 'tests failed', 'questions': [], 'retryable': False},
        }
        with patch.object(d, '_matching_fix_receipt', side_effect=subprocess.CalledProcessError(128, ['git', 'diff'])):
            with self.assertRaisesRegex(ValueError, 'cannot validate fix receipt'):
                d.check_fix(h0, fail_fix_rcpt)
        self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
        Path('u1.py').write_text('x = 1\n')
        d.file_for('stage-blocker').unlink()
        d.file_for('fix-receipt').unlink()

        # V2R17-12: Verify real seeder artifact write ordering (completed/skipped/modules-state BEFORE partition,
        # and partition IMMEDIATELY BEFORE jump / continuation / switch)!
        orig_store = d.store
        def rec_store(order):
            def _wrapped(key, val):
                order.append(key)
                return orig_store(key, val)
            return _wrapped

        parent_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_review', error='OpenAI quota exhausted',
        )
        runs = {ROOT_RUN: parent_run}
        # (a) seed_switch write order
        sw_ctx, _ = pi.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon(runs), adapter_inspector=_agy_ready_adapter,
        )
        sw_args = ps.arguments('switch-provider', [
            '--run', ROOT_RUN, '--context', sw_ctx['token'], '--reason', 'switch test',
        ])
        sw_child_art = self.archon_root / 'artifacts' / 'runs' / SWITCH_CHILD_RUN
        sw_child_art.mkdir(parents=True, exist_ok=True)
        sw_res = ps.execute_switch(
            d, sw_args, archon_fn=self._fake_archon(runs),
            run_fn=self._make_fake_dispatch(
                runs, SWITCH_CHILD_RUN, sw_child_art, provider='agy', model='gemini-4-neon-high', effort='high',
            ),
            adapter_inspector=_agy_ready_adapter,
            logs_fn=self._ok_logs(provider='agy', model='gemini-4-neon-high', effort='high'),
        )
        sw_rt = self.gitdir / ps.SWITCH_DIR_NAME / sw_res['switch_id'] / 'runtime'
        sw_order = []
        with patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(sw_child_art), 'ARCHON_RUN_ID': SWITCH_CHILD_RUN,
            'INPUTS_HOME': str(sw_rt), 'INPUTS_SWITCH': sw_res['switch_id'],
        }), patch.object(d, 'HOME', sw_rt), patch.object(d, 'store', side_effect=rec_store(sw_order)):
            ps.seed_switch(d, self.plan, self.approved_rev, sw_res['switch_id'])
        self.assertIn('completed', sw_order)
        self.assertLess(sw_order.index('completed'), sw_order.index('partition'))
        self.assertEqual(sw_order.index('partition') + 1, sw_order.index('switch'))

        # (b) seed_continuation write order (commit 1 real fix round so code-commit.json exists)
        rep_fix = self._report(findings=['fix u1'])
        self.assertEqual(d.review_action(h0, rep_fix), 'fix')
        Path('u1.py').write_text('x = 2\n')
        Path('test_u1.py').write_text('import u1\nassert u1.x == 2\n')
        d.check_fix(h0, make_fix_receipt(
            behavior_change=True,
            verification_evidence=[make_entry('U1', added=['test_u1.py'], commands=(('python3 test_u1.py', 'ok'),))],
        ))
        self.assertEqual(d.finish('code', h0, rep_fix, 'fixed u1'), 'again')
        import test_review_continuation as cont_fixtures
        c_helpers = cont_fixtures.ReviewContinuationTest
        cont_parent = '55555555-5555-4555-8555-555555555555'
        cont_child = '66666666-6666-4666-8666-666666666666'
        cont_art = self.archon_root / 'artifacts' / 'runs' / cont_parent
        cont_art.mkdir(parents=True, exist_ok=True)
        for f in self.parent_artifacts.iterdir():
            if f.is_file():
                (cont_art / f.name).write_bytes(f.read_bytes())
        base_run_id_doc = json.loads((self.parent_artifacts / 'execute-plan-run.json').read_text(encoding='utf-8'))
        (cont_art / 'execute-plan-run.json').write_text(json.dumps({
            **base_run_id_doc, 'run_id': cont_parent, 'artifacts_dir': str(cont_art),
        }), encoding='utf-8')
        cont_run = c_helpers._archon_run(
            self, cont_parent, first_node='modules.review_code',
            prior_limit=20, artifacts=cont_art, home=self.parent_home,
        )
        c_runs = {cont_parent: cont_run}
        c_child_art = self.archon_root / 'artifacts' / 'runs' / cont_child
        c_child_art.mkdir(parents=True, exist_ok=True)
        with patch.object(rc_cont, 'archon', self._fake_archon(c_runs)), \
                patch.object(subprocess, 'run', c_helpers._ok_subprocess(self)):
            c_ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', cont_parent, '--add-rounds', '2')
            rc_cont.dispatch(d, 'continue-review', '--run', cont_parent, '--add-rounds', '2',
                             '--context', c_ctx['token'], '--reason', 'more rounds')
        c_id = c_helpers._claimed_cont_id(self, cont_parent)
        c_rt = self.gitdir / rc_cont.CONT_DIR_NAME / c_id / 'runtime'
        c_order = []
        with patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(c_child_art), 'ARCHON_RUN_ID': cont_child,
            'INPUTS_HOME': str(c_rt), 'INPUTS_CONTINUATION': c_id,
        }), patch.object(d, 'HOME', c_rt), patch.object(d, 'store', side_effect=rec_store(c_order)):
            rc_cont.seed_continuation(d, self.plan, self.approved_rev, c_id)
        self.assertLess(c_order.index('completed'), c_order.index('partition'))
        self.assertLess(c_order.index('verified'), c_order.index('partition'))
        self.assertEqual(c_order.index('partition') + 1, c_order.index('continuation'))

        # (c) seed_jump write order (on a fresh un-claimed run ID jumping to final-plan:review)
        jump_parent = '77777777-7777-4777-8777-777777777777'
        jump_child = '88888888-8888-4888-8888-888888888888'
        jump_art = self.archon_root / 'artifacts' / 'runs' / jump_parent
        jump_art.mkdir(parents=True, exist_ok=True)
        for f in self.parent_artifacts.iterdir():
            if f.is_file():
                (jump_art / f.name).write_bytes(f.read_bytes())
        (jump_art / 'execute-plan-run.json').write_text(json.dumps({
            **base_run_id_doc, 'run_id': jump_parent, 'artifacts_dir': str(jump_art),
        }), encoding='utf-8')
        jump_run = self._archon_run(
            jump_parent, status='failed', artifacts=jump_art, home=self.parent_home,
            first_node='modules.review_code.code_review', error='paused for jump',
        )
        j_runs = {jump_parent: jump_run}
        j_child_art = self.archon_root / 'artifacts' / 'runs' / jump_child
        j_child_art.mkdir(parents=True, exist_ok=True)
        with patch.object(sj, 'archon', self._fake_archon(j_runs)), \
                patch.object(subprocess, 'run', c_helpers._ok_subprocess(self)):
            j_ctx = sj.dispatch(d, 'jump-context', '--run', jump_parent, '--to', 'final-plan:review')
            sj.dispatch(d, 'jump', '--run', jump_parent, '--to', 'final-plan:review',
                        '--context', j_ctx['token'], '--reason', 'skip to final')
        j_claim = json.loads((self.gitdir / sj.JUMP_DIR_NAME / 'by-parent' / f'{jump_parent}.json').read_text(encoding='utf-8'))
        j_id = j_claim['jump_id']
        j_rt = self.gitdir / sj.JUMP_DIR_NAME / j_id / 'runtime'
        j_order = []
        with patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(j_child_art), 'ARCHON_RUN_ID': jump_child,
            'INPUTS_HOME': str(j_rt), 'INPUTS_JUMP': j_id,
        }), patch.object(d, 'HOME', j_rt), patch.object(d, 'store', side_effect=rec_store(j_order)):
            sj.seed_jump(d, self.plan, self.approved_rev, j_id)
        self.assertLess(j_order.index('completed'), j_order.index('partition'))
        self.assertLess(j_order.index('skipped'), j_order.index('partition'))
        self.assertEqual(j_order.index('partition') + 1, j_order.index('jump'))

    def test_v2r24_final_plan_and_continued_review_unverified_head_and_sizing_base(self):
        """V2R24-1 & V2R24-2: sizing_base canonical normalization and unverified-HEAD fail-closed in final-plan & simplify-less module review."""
        import stage_state as st_state

        self.enterContext(patch.dict(os.environ, self._init_parent_module()))
        for name in ('partition', 'partition-commit', 'completed', 'skipped', 'scope', 'verified', 'implemented',
                     'verification', 'modules-state', 'stage-blocker', 'stage-resume',
                     'recovery', 'replacement', 'fix-receipt', 'fix-evidence',
                     'plan-commit', 'acceptance-commit', 'acceptance', 'code-commit', 'clean'):
            d.file_for(name).unlink(missing_ok=True)
        d.git('reset', '--hard', '-q', self.approved_rev)
        sha0 = self.approved_rev
        clean_plan_rep = self._report()
        d.begin('plan')
        d.review_receipt('plan', sha0, clean_plan_rep)
        # V2R27-3: Mid-prepare plan-commit drift validation in pending_pre_partition_publication()!
        import review_commits as rc
        orig_store_v27 = d.store
        def _stop_on_prepare(target_key):
            def _wrapped(key, value):
                orig_store_v27(key, value)
                if key == target_key and isinstance(value, dict) and 'prepare' in value:
                    raise OSError(f'interrupted {target_key} prepare')
            return _wrapped
        with patch.object(d, 'store', side_effect=_stop_on_prepare('plan-commit')):
            with self.assertRaisesRegex(ValueError, 'interrupted plan-commit prepare'):
                d.finish('plan', sha0, clean_plan_rep)
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_commit')
        plan_rev_j = self.plan.with_name(self.plan.stem + '-review.md')
        plan_rev_j.write_text('drifted plan journal\n', encoding='utf-8')
        res_plan_drift = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_plan_drift[0], 'unknown_state')
        self.assertIn('Restore the matching prepared plan artifacts', res_plan_drift[1])
        # V2R27-1: plan_route() wraps drifted resume_plan_prepare failure with git_failure marker!
        with self.assertRaisesRegex(ValueError, 'inspect git status before continuing:'):
            d.plan_route()
        plan_rev_j.unlink(missing_ok=True)
        self.assertEqual(d.plan_route(), 'clean')

        # --- V2R24-2: record-stage-failure sizing_base normalizes to stage='partition', module='partition' ---
        rev_sz = d.head()
        blk_sb = sd.record_stage_failure_cli(
            d, ['sizing_base', '--exit-code', '1', '--category', 'human_decision_required', '--question', 'Confirm split?'],
        )
        self.assertEqual(blk_sb['stage'], 'partition')
        self.assertEqual(blk_sb['module'], 'partition')
        with self.assertRaisesRegex(ValueError, 'resume blocked pending human decision'):
            d.sizing_base()
        with self.assertRaisesRegex(ValueError, 'resume blocked pending human decision'):
            d.workflow_stage('size_modules')
        sb_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='sizing_base',
            error=f"sizing_base failed; diagnostics={self.parent_artifacts / 'execute-plan-stage-blocker.json'}",
        )
        out_sb = rw.inspect_run(ROOT_RUN, archon_fn=self._fake_archon({ROOT_RUN: sb_run}))
        self.assertEqual(out_sb['notification_kind'], 'human_decision_required')
        self.assertEqual(out_sb['decisions'], ['Confirm split?'])
        self.assertEqual(out_sb['technical_details']['stage_blocker']['stage'], 'partition')
        d.file_for('stage-blocker').unlink()

        # --- Prepare 2-module plan and advance through U1 & U5,U2 into final_scope() ---
        part_prop = {'modules': [
            {'refs': ['U1'], 'reason': 'first', 'acceptance': 'U1 done'},
            {'refs': ['U5', 'U2'], 'reason': 'second', 'acceptance': 'U5/U2 done'},
        ]}
        # V2R27-3: Mid-prepare partition-commit drift validation in pending_pre_partition_publication()!
        with patch.object(d, 'store', side_effect=_stop_on_prepare('partition-commit')):
            with self.assertRaisesRegex(OSError, 'interrupted partition-commit prepare'):
                d.prepare(part_prop, rev_sz)
        self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'size_modules')
        mj_part = d.modules_journal()
        mj_part.write_text('drifted modules file\n', encoding='utf-8')
        res_part_drift = rc.pending_pre_partition_publication(d, sb.observe_git_state(d))
        self.assertEqual(res_part_drift[0], 'unknown_state')
        self.assertIn('Restore the matching prepared partition artifacts', res_part_drift[1])
        mj_part.unlink(missing_ok=True)
        d.prepare(part_prop, rev_sz)

        # V2R28-6 (T-3) & V2R28-3 (M-2 case 2): Post-partition mid-prepare jump-commit with modules_state populated
        # exercises git_scene jump-modules exemption, check_modules_replace, modules_mode, and partial-stage index drift!
        import git_scene as gs
        import journal_commit as jc
        import linked_run as lr
        import plan_modules as pm_mod
        jump_head = d.head()
        cj_j = d.code_journal()
        mj_j = d.modules_journal()
        saved_mj_bytes = mj_j.read_bytes()
        saved_mj_mode = mj_j.stat().st_mode
        m_state = d.load('modules-state')
        j_entry = '\n## jump audit post-partition\n'
        m_next_bytes, m_next_state = pm_mod.prepare_skip_update(
            mj_j, m_state, jump_head, ['U1'], {
                'head': jump_head, 'target': 'U5,U2:implement', 'authorized_by': 'Human',
                'executed_by': 'Agent', 'execution': 'jump', 'reason': 'skip U1',
                'jump_id': 'a' * 24, 'parent_run_id': ROOT_RUN,
                'recorded_at': '2026-12-26T00:00:00Z', 'log_heading': 'jump audit',
            },
        )
        self.assertNotEqual(m_next_bytes, saved_mj_bytes)
        prep_jm = jc.build_append_prep(
            d, cj_j, None, j_entry,
            extra=jc.build_replace_prep(d, mj_j, m_next_bytes, prefix='modules_'),
        )
        cj_j_tmp = cj_j.with_name('.execute-plan-jump-' + prep_jm['journal_id'] + '.tmp')
        mj_j_tmp = mj_j.with_name('.execute-plan-modules-' + prep_jm['modules_id'] + '.tmp')
        cj_j_tmp.write_text(j_entry[:5], encoding='utf-8')
        mj_j_tmp.write_bytes(m_next_bytes[:10])
        d.store('jump-commit', {
            'parent': jump_head, 'subject': 'execute-plan: jump',
            'modules_state': m_next_state, 'prepare': prep_jm,
        })
        try:
            obs_jm = gs.observe_git_state(d)
            self.assertEqual(obs_jm['protected_paths'], [])
            self.assertEqual(rc.pending_pre_partition_publication(d, obs_jm)[0], 'intake')
            # Negative 1: corrupted modules temp file
            mj_j_tmp.write_bytes(b'CORRUPT')
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            mj_j_tmp.write_bytes(m_next_bytes[:10])
            # Negative 2: corrupted modules journal content
            mj_j.write_bytes(saved_mj_bytes + b'\ntampered\n')
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            mj_j.write_bytes(saved_mj_bytes)
            # Negative 3: changed modules journal file mode
            mj_j.chmod(0o755)
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'unknown_state')
            mj_j.chmod(saved_mj_mode)
            # Negative 4 (V2R28-3 case 2): staging only cj_j without mj_j (partial staged set) -> unknown_state!
            cj_j_tmp.unlink()
            mj_j_tmp.unlink()
            cj_j.write_text(j_entry, encoding='utf-8')
            mj_j.write_bytes(m_next_bytes)
            d.git('add', '--', str(cj_j))
            res_part_stage = rc.pending_pre_partition_publication(d, gs.observe_git_state(d))
            self.assertEqual(res_part_stage[0], 'unknown_state')
            self.assertIn('index changed since preparation', res_part_stage[1])
            d.git('add', '--', str(mj_j))
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'intake')
            # Negative 5 (V2R29-2, exp_blob is None): stage wrong bytes for mj_j then restore m_next_bytes on disk -> staged content mismatch!
            mj_j.write_bytes(m_next_bytes + b'\nstale staged content\n')
            d.git('add', '--', str(mj_j))
            mj_j.write_bytes(m_next_bytes)
            res_part_content = rc.pending_pre_partition_publication(d, gs.observe_git_state(d))
            self.assertEqual(res_part_content[0], 'unknown_state')
            self.assertIn('staged content changed since preparation', res_part_content[1])
            d.git('add', '--', str(mj_j))
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'intake')
            # Negative 6 (V2R29-2): staged mode mismatch (100755 vs expected 100644) -> staged mode mismatch!
            d.git('update-index', '--chmod=+x', '--', str(cj_j))
            res_part_mode = rc.pending_pre_partition_publication(d, gs.observe_git_state(d))
            self.assertEqual(res_part_mode[0], 'unknown_state')
            self.assertIn('staged mode changed since preparation', res_part_mode[1])
            d.git('update-index', '--chmod=-x', '--', str(cj_j))
            self.assertEqual(rc.pending_pre_partition_publication(d, gs.observe_git_state(d))[0], 'intake')
        finally:
            d.git('reset', '-q', 'HEAD', '--', str(cj_j), str(mj_j))
            for f in (cj_j, cj_j_tmp, mj_j_tmp):
                f.unlink(missing_ok=True)
            mj_j.write_bytes(saved_mj_bytes)
            mj_j.chmod(saved_mj_mode)
            d.file_for('jump-commit').unlink(missing_ok=True)

        # V2R28-8 (T-5): git_failure() fallback when git branch / git status fail!
        for exc_type in (OSError('no git'), subprocess.CalledProcessError(128, ['git'])):
            with patch.object(d, 'git', side_effect=exc_type):
                gf = d.git_failure(ValueError('boom'))
            self.assertIn('boom', str(gf))
            self.assertIn('on unknown', str(gf))
            self.assertIn(lr.GIT_FAILURE_MARKER, str(gf))
            self.assertIn('(git status unavailable)', str(gf))

        # V2R28-1 (ADV-1): simplify_screen aligns _NON_CODE_NAMES with verification_evidence AND run_simplify_verified
        # fails closed if an untrusted simplifier introduces production code on a non-code implementation!
        import simplify_screen as ss
        for doc_name in ('README', 'LICENSE', 'CHANGELOG', 'docs/README'):
            self.assertFalse(ss._is_code_path_name(doc_name), doc_name)
        self.assertTrue(ss._is_code_path_name('src/app.py'))
        ctx1_adv = d.select()
        orig_cfg_adv = d.config()
        adv_cfg = {**orig_cfg_adv, 'simplify': {'enabled': True, 'risk_paths': ['docs/*']}}
        try:
            with patch.object(d, 'config', return_value=adv_cfg), \
                    patch.object(d, 'committed_config', return_value=adv_cfg):
                Path('docs/api.md').parent.mkdir(parents=True, exist_ok=True)
                Path('docs/api.md').write_text('api doc v1\n', encoding='utf-8')
                d.git('add', 'docs/api.md')
                d.git('commit', '-qm', 'non-code doc change')
                doc_rev = d.head()
                # impl_verified accepts non-code implementation with behavior_change=False, verification_evidence=[]
                self.assertEqual(
                    d.impl_verified(dict(
                        status='complete', not_published=True, behavior_change=False,
                        verification='doc updated', verification_evidence=[], skills=['ce-work'],
                        blocker=None, handoff=dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[]),
                    )),
                    'impl-verified',
                )
                saved_doc_verif = d.load('verification')
                self.assertEqual(d.simplify_route(), 'run')
                # Positive control: simplifying only docs/api.md passes!
                Path('docs/api.md').write_text('api doc v2\n', encoding='utf-8')
                d.git('add', 'docs/api.md')
                d.git('commit', '-qm', 'simplify doc only')
                self.assertEqual(
                    d.simplified(dict(
                        status='complete', not_published=True, changed=True, mode_used='single-pass',
                        summary='cleaned doc', skills=['ce-simplify-code 2.0'], blocker=None,
                    )),
                    'verified',
                )
                # Negative control (ADV-1): untrusted simplifier injects src/app.py on non-code impl -> MUST fail closed!
                d.git('reset', '--hard', '-q', doc_rev)
                for nm in ('verified', 'simplify', 'simplify-screen', 'stage-blocker'):
                    d.file_for(nm).unlink(missing_ok=True)
                d.store('verification', saved_doc_verif)
                self.assertEqual(d.simplify_route(), 'run')
                Path('src').mkdir(exist_ok=True)
                Path('src/app.py').write_text('def sneaky(): return 1\n', encoding='utf-8')
                d.git('add', 'src/app.py')
                d.git('commit', '-qm', 'sneaky simplify code injection')
                with self.assertRaisesRegex(ValueError, 'simplify cannot introduce code changes on a non-code implementation'):
                    d.simplified(dict(
                        status='complete', not_published=True, changed=True, mode_used='single-pass',
                        summary='refactored', skills=['ce-simplify-code 2.0'], blocker=None,
                    ))
                blk_adv = d.load('stage-blocker')
                self.assertEqual(blk_adv['category'], 'verification_failed')
                # V2R29-1 & V2R34-1: blocker reason must not prescribe illegal --from implement,
                # deterministic diff_has_code rejection MUST omit --from modules.simplify_verified,
                # and legal --from simplify recovery succeeds!
                self.assertEqual(blk_adv['resume_from'], 'modules.simplify')
                self.assertNotIn('--from implement', blk_adv['reason'])
                self.assertIn('resume-stage --from simplify', blk_adv['reason'])
                self.assertNotIn('--from modules.simplify_verified', blk_adv['unblock_condition'])
                with self.assertRaisesRegex(ValueError, 'resume from simplify'):
                    sd.prepare_stage_resume(d, resume_from='implement')
                res_adv = sd.prepare_stage_resume(d, resume_from='simplify')
                self.assertEqual(res_adv['resume_from'], 'modules.simplify')
                self.assertEqual(d.simplify_route(), 'run')
                Path('src/app.py').unlink()
                d.git('add', '-A', 'src/app.py')
                d.git('commit', '-qm', 'revert injected code')
                self.assertEqual(
                    d.simplified(dict(
                        status='complete', not_published=True, changed=True, mode_used='single-pass',
                        summary='reverted code edits', skills=['ce-simplify-code 2.0'], blocker=None,
                    )),
                    'verified',
                )
        finally:
            d.git('reset', '--hard', '-q', ctx1_adv['base'])
            for nm in ('impl-handoff', 'impl-verified', 'impl-reconcile', 'simplify', 'simplify-screen',
                       'verified', 'implemented', 'verification', 'stage-blocker', 'scope'):
                d.file_for(nm).unlink(missing_ok=True)

        # U1 implement + clean code review (simplify-less)
        ctx1 = d.select()
        Path('u1.py').write_text('x = 1\n')
        d.git('add', 'u1.py')
        d.git('commit', '-qm', 'impl U1')
        h1 = d.head()
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        self.assertEqual(d.load('verified'), ['U1', ctx1['base'], h1])

        # --- V2R24-1 (sub-case 1d): Simplify-less continued/switched module review fails closed on rogue fixer commit ---
        d.store('continuation', {'target_kind': 'module', 'scope': 'U1', 'head': h1, 'has_verification': False})
        try:
            self.assertEqual(d.begin('code'), h1)
            self.assertEqual(d.review_action(h1, self._report(findings=['fix u1'])), 'fix')
            # Untrusted fixer commits directly without check-fix!
            Path('u1.py').write_text('x = 999\n')
            d.git('add', 'u1.py')
            d.git('commit', '-qm', 'rogue fixer commit U1')
            with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
                d.begin('code')
            self.assertTrue(d.file_for('fix-receipt').exists())
            # Also missing verified.json on continued module review MUST fail closed even at h1!
            d.git('reset', '--hard', h1)
            d.file_for('fix-receipt').unlink(missing_ok=True)
            d.file_for('verified').unlink()
            with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
                d.begin('code')
            d.store('verified', ['U1', ctx1['base'], h1])
        finally:
            d.file_for('continuation').unlink(missing_ok=True)
            d.file_for('fix-receipt').unlink(missing_ok=True)

        # V2R25-7 (T-2): Simplify-less switch_module_review also fails closed on unverified HEAD (no fix-receipt) or missing verified.json!
        d.store('switch', {'resume_mode': 'switch_module_review', 'active_scope': 'U1', 'head': h1, 'has_verification': False})
        try:
            self.assertEqual(d.begin('code'), h1)
            Path('u1.py').write_text('x = 777\n')
            d.git('add', 'u1.py')
            d.git('commit', '-qm', 'rogue review commit U1 switch')
            with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
                d.begin('code')
            d.git('reset', '--hard', h1)
            d.file_for('verified').unlink()
            with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
                d.begin('code')
            d.store('verified', ['U1', ctx1['base'], h1])
        finally:
            d.file_for('switch').unlink(missing_ok=True)

        # V2R26-5 (T-2) & V2R27-2: Standard module (no continuation/switch/fix-receipt) prepare_stage_resume(--from review)
        # enforces require_module_verified=(target == 'modules.review_code'), AND determine_resume_from routes drifted
        # or base-mismatched verified modules without fix-receipt to 'unknown_state' (and WITH fix-receipt to 'modules.fix_code')!
        res_u1_ok = sd.prepare_stage_resume(d, resume_from='review')
        self.assertEqual(res_u1_ok['resume_from'], 'modules.review_code')
        self.assertEqual(sb.determine_resume_from(d, 'modules.review_code.code_review', sb.observe_git_state(d, base=ctx1['base'])), 'modules.review_code')
        self.assertEqual(sb.determine_resume_from(d, 'modules.fix_code', sb.observe_git_state(d, base=ctx1['base'])), 'modules.fix_code')
        Path('u1.py').write_text('x = 888\n')
        d.git('add', 'u1.py')
        d.git('commit', '-qm', 'rogue std module commit')
        self.assertEqual(sb.determine_resume_from(d, 'modules.review_code.code_review', sb.observe_git_state(d, base=ctx1['base'])), 'unknown_state')
        with self.assertRaisesRegex(ValueError, 'unknown_state: restore the implementation checkpoint'):
            sd.prepare_stage_resume(d, resume_from='review')
        # Paired positive control: WITH matching fix-receipt, drifted HEAD routes to modules.fix_code and
        # prepare_stage_resume(--from review) reaches _finish_review_resume's require_module_verified guard!
        d.store('fix-receipt', {'scope': 'U1', 'base': ctx1['base'], 'sha': h1, 'report': self._report(findings=['fix'])})
        self.assertEqual(sb.determine_resume_from(d, 'modules.review_code.code_review', sb.observe_git_state(d, base=ctx1['base'])), 'modules.fix_code')
        with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
            sd.prepare_stage_resume(d, resume_from='review')
        d.file_for('fix-receipt').unlink()
        d.git('reset', '--hard', ctx1['base'])
        self.assertEqual(sb.determine_resume_from(d, 'modules.review_code.code_review', sb.observe_git_state(d, base=ctx1['base'])), 'unknown_state')
        d.git('reset', '--hard', h1)
        d.store('verified', ['U1', '0' * 40, h1])
        self.assertEqual(sb.determine_resume_from(d, 'modules.review_code.code_review', sb.observe_git_state(d, base=ctx1['base'])), 'unknown_state')
        d.file_for('verified').unlink()
        with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
            sd.prepare_stage_resume(d, resume_from='review')
        d.store('verified', ['U1', ctx1['base'], h1])

        # V2R26-2: Simplify-less verified module reset back to base_sha MUST be rejected by provider switch preflight!
        mod_quota_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='modules.review_code.code_review', error='OpenAI quota exhausted',
        )
        d.git('reset', '--hard', ctx1['base'])
        try:
            with self.assertRaisesRegex(ValueError, 'verified module base or HEAD changed'):
                pi.inspect_switch(
                    d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                    archon_fn=self._fake_archon({ROOT_RUN: mod_quota_run}),
                    adapter_inspector=_agy_ready_adapter,
                )
        finally:
            d.git('reset', '--hard', h1)

        # Finish U1 clean -> also verify legitimate post-advance transition (scope=U1, verified=['U1',...], head=U1_clean)
        # clears verified=None and remains switchable into U5,U2 implement!
        self.assertEqual(d.begin('code'), h1)
        self.assertEqual(d.review_action(h1, self._report()), 'clean')
        self.assertEqual(d.committed_code_result(), 'clean')
        d.advance('U1')
        sw_next_mod, sw_next_state = pi.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon({ROOT_RUN: mod_quota_run}),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(sw_next_mod['eligible'])
        self.assertEqual(sw_next_mod['resume_plan']['resume_mode'], 'switch_module_implement')
        self.assertEqual(sw_next_mod['resume_plan']['active_scope'], 'U5,U2')
        self.assertIsNone(sw_next_state['verified'])
        ctx2 = d.select()
        Path('u2.py').write_text('y = 1\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'impl U2')
        h2 = d.head()
        d.implemented(dict(status='complete', not_published=True, verification='ok', skills=['ce-work']))
        self.assertEqual(d.load('verified'), ['U5,U2', ctx2['base'], h2])
        self.assertEqual(d.begin('code'), h2)
        self.assertEqual(d.review_action(h2, self._report()), 'clean')
        self.assertEqual(d.committed_code_result(), 'clean')
        d.advance('U5,U2')
        self.assertEqual(d.final_scope(), 'required')
        fctx = d.load('scope')
        self.assertEqual(fctx['scope'], 'final-plan')
        f0 = d.head()

        # Positive control: Round 1 final-plan HEAD == last_boundary is authorized!
        self.assertTrue(st_state.final_plan_head_authorized(d, fctx['base'], f0))
        self.assertEqual(sb.determine_resume_from(d, 'final_review.code_review', sb.observe_git_state(d, base=fctx['base'])), 'final_review.code_review')
        self.assertEqual(d.begin('code'), f0)

        # --- V2R24-1 (sub-case 1c): Read-only final_review.code_review commits rogue f_bad (no fix-receipt) ---
        Path('u2.py').write_text('y = 2\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'rogue review commit')
        f_bad_rev = d.head()
        self.assertFalse(st_state.final_plan_head_authorized(d, fctx['base'], f_bad_rev))
        obs_bad_rev = sb.observe_git_state(d, base=fctx['base'])
        self.assertEqual(sb.determine_resume_from(d, 'final_review.code_review', obs_bad_rev), 'unknown_state')
        sb.record_stage_blocker(
            d, stage='final_review.code_review', module='final-plan', category='unknown_state',
            reason='stale review', base=fctx['base'], head=f_bad_rev,
        )
        with self.assertRaisesRegex(ValueError, 'unknown_state|not verified for final-plan'):
            sd.prepare_stage_resume(d)
        with self.assertRaisesRegex(ValueError, 'not verified for final-plan'):
            d.begin('code')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.git('reset', '--hard', f0)

        # --- V2R24-1 (sub-cases 1a & 1b): final-plan fixer commits rogue f_bad after fix-receipt at f0 ---
        self.assertEqual(d.review_action(f0, self._report(findings=['fix final bug'])), 'fix')
        Path('u2.py').write_text('y = 3\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'rogue fixer commit final')
        f_bad_fix = d.head()
        obs_bad_fix = sb.observe_git_state(d, base=fctx['base'])
        self.assertEqual(sb.determine_resume_from(d, 'final_review.code_review', obs_bad_fix), 'final_review.fix_code')
        sb.record_stage_blocker(
            d, stage='final_review.fix_code', module='final-plan', category='unknown_state',
            reason='unverified commit', base=fctx['base'], head=f_bad_fix,
        )
        with self.assertRaisesRegex(ValueError, 'not verified for final-plan'):
            sd.prepare_stage_resume(d, resume_from='review')
        self.assertTrue(d.file_for('fix-receipt').exists())
        self.assertTrue(d.file_for('stage-blocker').exists())
        with self.assertRaisesRegex(ValueError, 'not verified for final-plan'):
            d.begin('code')
        self.assertTrue(d.file_for('fix-receipt').exists())

        # Negative control on unconsumed fix-receipt with sha != HEAD even when HEAD is otherwise authorized:
        d.git('reset', '--hard', f0)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        d.store('fix-receipt', {'scope': 'final-plan', 'base': fctx['base'], 'sha': '0' * 40, 'report': self._report(findings=['x'])})
        with self.assertRaisesRegex(ValueError, 'pending fix receipt does not match HEAD'):
            sd.prepare_stage_resume(d, resume_from='review')
        with self.assertRaisesRegex(ValueError, 'pending fix receipt does not match HEAD'):
            d.begin('code')
        d.file_for('fix-receipt').unlink(missing_ok=True)

        # V2R25-6 (T-1): Landed final-plan code-commit (crash before committed_code_result writes verified.json)
        # authorizes exact f1, while rejecting rogue f_bad on top of f1 and drifted mid-prepare intents!
        Path('u2.py').write_text('y = 4\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'code review (final-plan): fix')
        f1 = d.head()
        f1_meta = d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', f1).splitlines()
        d.file_for('verified').unlink(missing_ok=True)
        d.store('code-commit', {
            'scope': 'final-plan', 'base': fctx['base'], 'result': 'again',
            'parent': f1_meta[0], 'tree': f1_meta[1], 'subject': f1_meta[2],
        })
        self.assertTrue(st_state.final_plan_head_authorized(d, fctx['base'], f1))
        # Rogue commit f_bad on top of f1 MUST NOT match final-plan code-commit (mismatched head_meta)!
        Path('u2.py').write_text('y = 5\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'rogue commit over f1')
        f_bad_r2 = d.head()
        self.assertFalse(st_state.final_plan_head_authorized(d, fctx['base'], f_bad_r2))
        d.git('reset', '--hard', f1)
        # Drifted mid-prepare code-commit ('prepare' present, parent=f0 != f1) MUST return False!
        d.store('code-commit', {
            'scope': 'final-plan', 'base': fctx['base'], 'result': 'again',
            'parent': f1_meta[0], 'tree': f1_meta[1], 'subject': f1_meta[2], 'prepare': {'journal': 'c'},
        })
        self.assertFalse(st_state.final_plan_head_authorized(d, fctx['base'], f1))
        d.file_for('code-commit').unlink(missing_ok=True)

        # V2R25-1 & V2R26-1: Once verified=['final-plan', base, f1] exists, f1 is authorized, reverting to f0 is REJECTED
        # across final_plan_head_authorized, determine_resume_from, begin('code'), provider_inspect, AND final_scope()!
        final_quota_run = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            first_node='final_review.code_review', error='OpenAI quota exhausted',
        )
        # Positive control before any final-plan verified.json: f0 == last_boundary IS switchable!
        d.git('reset', '--hard', f0)
        sw_f0_ok, sw_f0_state = pi.inspect_switch(
            d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
            archon_fn=self._fake_archon({ROOT_RUN: final_quota_run}),
            adapter_inspector=_agy_ready_adapter,
        )
        self.assertTrue(sw_f0_ok['eligible'])
        self.assertEqual(sw_f0_ok['resume_plan']['resume_mode'], 'switch_final')
        d.git('reset', '--hard', f1)

        d.store('verified', ['final-plan', fctx['base'], f1])
        self.assertTrue(st_state.final_plan_head_authorized(d, fctx['base'], f1))
        self.assertEqual(d.begin('code'), f1)
        d.git('reset', '--hard', f0)
        self.assertFalse(st_state.final_plan_head_authorized(d, fctx['base'], f0))
        self.assertEqual(sb.determine_resume_from(d, 'final_review.code_review', sb.observe_git_state(d, base=fctx['base'])), 'unknown_state')
        with self.assertRaisesRegex(ValueError, 'HEAD is not verified for final-plan review'):
            d.begin('code')
        with self.assertRaisesRegex(ValueError, 'unverified commits beyond last completed module'):
            pi.inspect_switch(
                d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                archon_fn=self._fake_archon({ROOT_RUN: final_quota_run}),
                adapter_inspector=_agy_ready_adapter,
            )
        d.store('switch', {'resume_mode': 'switch_final', 'head': f0})
        try:
            with self.assertRaisesRegex(ValueError, 'final switch checkout does not match verified HEAD'):
                d.final_scope()
        finally:
            d.file_for('switch').unlink(missing_ok=True)
        d.git('reset', '--hard', f1)

        # V2R26-4 (T-1): Mutation-sensitive test for `parent == verified_head` guard — amending f1 preserves exact
        # (%P, %T, %s) == f1_meta while producing f1_amended != f1; stale Round 1 code-commit (parent=f0 != f1) MUST fail!
        with patch.dict(os.environ, {'GIT_COMMITTER_DATE': '2026-12-26T22:00:00+00:00'}):
            d.git('commit', '--amend', '--no-edit', '-q')
        f1_amended = d.head()
        self.assertNotEqual(f1_amended, f1)
        self.assertEqual(d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', f1_amended).splitlines(), f1_meta)
        d.store('code-commit', {
            'scope': 'final-plan', 'base': fctx['base'], 'result': 'again',
            'parent': f1_meta[0], 'tree': f1_meta[1], 'subject': f1_meta[2],
        })
        self.assertFalse(st_state.final_plan_head_authorized(d, fctx['base'], f1_amended))
        with self.assertRaisesRegex(ValueError, 'HEAD is not verified for final-plan review'):
            d.begin('code')
        d.file_for('code-commit').unlink(missing_ok=True)
        d.git('reset', '--hard', f1)

        # Positive control: Round 2 landed code-commit f2 (parent == verified_head f1) IS authorized!
        Path('u2.py').write_text('y = 6\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'code review (final-plan): fix round 2')
        f2 = d.head()
        f2_meta = d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', f2).splitlines()
        d.store('code-commit', {
            'scope': 'final-plan', 'base': fctx['base'], 'result': 'again',
            'parent': f2_meta[0], 'tree': f2_meta[1], 'subject': f2_meta[2],
        })
        self.assertTrue(st_state.final_plan_head_authorized(d, fctx['base'], f2))
        d.file_for('code-commit').unlink(missing_ok=True)
        d.git('reset', '--hard', f1)

        # V2R30-2 (AN-1) & V2R31-7 (T-2): default_unblock_condition on verification_failed during read-only
        # review/action/sizing/plan_review stages MUST forbid ad-hoc commits, keep branch separation distinct,
        # and satisfy one-sided OR disjuncts independently!
        clean_obs = {'dirty': False, 'protected_paths': [], 'commits_ahead': 1}
        for ro_stage, ro_rf in (
            ('final_review.code_action', 'final_review.code_review'),
            ('modules.review_code.code_action', 'modules.review_code'),
            ('final_review.code_review', 'final_review.code_review'),
            ('modules.review_code.code_review', 'modules.review_code'),
            ('modules.review_code', 'modules.review_code'),  # only resume_from matches
            ('final_review.code_action', 'modules.implement'),  # only stage matches
        ):
            cond = sb.default_unblock_condition('verification_failed', clean_obs, stage=ro_stage, resume_from=ro_rf)
            self.assertIn('do not make ad-hoc commits', cond)
            self.assertIn('resume-stage --from review', cond)
            self.assertNotIn('ensure checks pass on a clean commit', cond)
        for ro_other_stage, ro_other_rf in (
            ('size_modules', 'size_modules'),
            ('partition', 'size_modules'),
            ('review_plan.plan_review', 'review_plan.plan_review'),
            ('', 'size_modules'),  # only resume_from == 'size_modules' matches
            ('partition', 'modules.select'),  # only is_readonly_stage(stage) matches
            ('', 'review_plan.plan_review'),  # only resume_from.startswith('review_plan.') matches
            ('review_plan.plan_review', 'modules.select'),  # only stage.startswith('review_plan.') matches
        ):
            cond = sb.default_unblock_condition('verification_failed', clean_obs, stage=ro_other_stage, resume_from=ro_other_rf)
            self.assertIn('do not make ad-hoc commits', cond)
            self.assertNotIn('--from review', cond)
            self.assertIn(f'continue from {ro_other_rf}', cond)
            self.assertNotIn('ensure checks pass on a clean commit', cond)
        # Positive control: mutable implement stage retains clean-commit guidance.
        self.assertIn(
            'ensure checks pass on a clean commit',
            sb.default_unblock_condition('verification_failed', clean_obs, stage='modules.implement', resume_from='modules.implement'),
        )
        # Live integration test: failing [[verify]] in final_review.code_action emits read-only unblock_condition;
        # following `resume-stage --from review --note ...` succeeds, whereas an ad-hoc commit wedges into unknown_state!
        d.file_for('verification').unlink(missing_ok=True)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        failing_cfg = {**d.config(), 'verify': [{'paths': ['*.py'], 'run': ['false']}]}
        with patch.object(d, 'config', return_value=failing_cfg), \
                patch.object(d, 'committed_config', return_value=failing_cfg):
            self.assertEqual(d.begin('code'), f1)
            with self.assertRaises(subprocess.CalledProcessError):
                d.review_action(f1, self._report())
        blk_ro = d.load('stage-blocker')
        self.assertEqual(blk_ro['category'], 'verification_failed')
        self.assertEqual(blk_ro['stage'], 'final_review.code_action')
        self.assertEqual(blk_ro['resume_from'], 'final_review.code_review')
        self.assertIn('do not make ad-hoc commits', blk_ro['unblock_condition'])
        self.assertIn('resume-stage --from review --note', blk_ro['unblock_condition'])
        self.assertNotIn('ensure checks pass on a clean commit', blk_ro['unblock_condition'])
        # Negative control: making an ad-hoc commit during read-only review wedges into unknown_state.
        Path('u2.py').write_text('y = 7\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'ad-hoc commit during final review')
        self.assertEqual(
            sb.determine_resume_from(d, 'final_review.code_action', sb.observe_git_state(d, base=fctx['base'])),
            'unknown_state',
        )
        d.git('reset', '--hard', f1)
        # Legal path: keep HEAD unchanged and run prepare_stage_resume(--from review --note ...) -> succeeds!
        res_ro = sd.prepare_stage_resume(d, resume_from='review', note='verify command failed on u2.py')
        self.assertEqual(res_ro['resume_from'], 'final_review.code_review')
        d.file_for('stage-resume').unlink(missing_ok=True)

        # V2R31-2 (AN-V2R31-1): when a clean supplied replacement review fails [[verify]] in code_action,
        # unblock_condition MUST NOT tell the agent to pass --note over the clean replacement (dead end),
        # and prepare_stage_resume(--from review --note ...) MUST fail closed until a findings replacement is supplied!
        with self.assertRaises(ValueError):
            d.review_receipt('code', f1, 'not json')
        rc_tok = d.recovery_context()
        d.supply_review(rc_tok, self._report())
        repl_clean = d.recovered_report()
        d.review_receipt('code', f1, repl_clean)
        with patch.object(d, 'config', return_value=failing_cfg), \
                patch.object(d, 'committed_config', return_value=failing_cfg):
            with self.assertRaises(subprocess.CalledProcessError):
                d.review_action(f1, repl_clean)
        blk_ca_repl = d.load('stage-blocker')
        self.assertEqual(blk_ca_repl['category'], 'verification_failed')
        self.assertEqual(blk_ca_repl['stage'], 'final_review.code_action')
        self.assertIn('supply-review', blk_ca_repl['unblock_condition'])
        self.assertNotIn('--from review --note', blk_ca_repl['unblock_condition'])
        with self.assertRaisesRegex(ValueError, 'cannot apply --note over a pending clean replacement review'):
            sd.prepare_stage_resume(d, resume_from='review', note='verify failed')
        # V2R32-6 (T-V2R32-1) positive control 1: no-note transient retry on clean replacement after verification_failed succeeds!
        self.assertEqual(sd.prepare_stage_resume(d, resume_from='review')['resume_from'], 'final_review.code_review')
        d.file_for('stage-resume').unlink(missing_ok=True)
        # V2R32-6 positive control 2: non-verification_failed non-decision blocker with clean replacement still accepts --note!
        d.store('stage-blocker', {**blk_ca_repl, 'category': 'environment_unavailable'})
        self.assertEqual(
            sd.prepare_stage_resume(d, resume_from='review', note='transient env retry note')['resume_from'],
            'final_review.code_review',
        )
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.store('stage-blocker', blk_ca_repl)
        # V2R32-6 positive control 3: after supplying a findings replacement, --note succeeds on resume-stage --from review!
        rc_tok2 = d.recovery_context()
        d.supply_review(rc_tok2, self._report(findings=['fix failing verify']))
        self.assertEqual(
            sd.prepare_stage_resume(d, resume_from='review', note='re-check after verify failure')['resume_from'],
            'final_review.code_review',
        )
        for nm in ('recovery', 'replacement', 'stage-blocker', 'stage-resume'):
            d.file_for(nm).unlink(missing_ok=True)

        # V2R31-5 & V2R32-2: run_check_fix stale-HEAD blocker MUST instruct `git reset --mixed <reviewed>`
        # (preserving edits unstaged so subsequent fixer edits do not trip check_split_index) before `resume-stage --from fix`!
        self.assertEqual(d.review_action(f1, self._report(findings=['fix final'])), 'fix')
        Path('u2.py').write_text('y = 8\n')
        d.git('add', 'u2.py')
        d.git('commit', '-qm', 'unauthorized fixer commit during final fix')
        with self.assertRaisesRegex(ValueError, 'stale fix receipt'):
            d.check_fix(f1, dict(
                status='complete', not_published=True, behavior_change=False,
                verification='ok', verification_evidence=[], skills=['fix 1.0'], blocker=None,
            ))
        blk_stale_fix = d.load('stage-blocker')
        self.assertEqual(blk_stale_fix['stage'], 'final_review.fix_code')
        self.assertEqual(blk_stale_fix['category'], 'unknown_state')
        self.assertIn(f1, blk_stale_fix['unblock_condition'])
        self.assertIn('git reset --mixed', blk_stale_fix['unblock_condition'])
        self.assertNotIn('git reset --soft', blk_stale_fix['unblock_condition'])
        # V2R34-2 (M-V2R34-1): stale fixer commit modifying a protected path MUST preserve protected-path revert prefix
        # via centralized default_unblock_condition even when raw_fix has blocker=None!
        saved_plan_v34 = self.plan.read_bytes()
        self.plan.write_bytes(saved_plan_v34 + b'\n# unauthorized plan edit in fixer commit\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'unauthorized fixer commit touching plan')
        with self.assertRaisesRegex(ValueError, 'stale fix receipt'):
            d.check_fix(f1, dict(
                status='complete', not_published=True, behavior_change=False,
                verification='ok', verification_evidence=[], skills=['fix 1.0'], blocker=None,
            ))
        blk_stale_prot = d.load('stage-blocker')
        self.assertIn('Revert unauthorized changes to protected path(s)', blk_stale_prot['unblock_condition'])
        self.assertIn(f'git reset --mixed {f1}', blk_stale_prot['unblock_condition'])
        d.git('reset', '--hard', '-q', 'HEAD^')
        # V2R34-3 (API-V2R34-2): when a legitimate fix commit has already landed (resume_from='final_review.code_review'),
        # record_stage_blocker MUST NOT emit `git reset --mixed <f1>` telling the operator to revert the landed fix!
        saved_unauth_head = d.head()
        d.git('commit', '--amend', '-qm', 'code review (final-plan): apply findings')
        landed_f_head = d.head()
        landed_f_meta = d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', landed_f_head).splitlines()
        d.store('code-commit', {
            'scope': 'final-plan', 'base': fctx['base'], 'result': 'again',
            'parent': landed_f_meta[0], 'tree': landed_f_meta[1], 'subject': landed_f_meta[2],
        })
        d.file_for('stage-blocker').unlink(missing_ok=True)
        sb.record_stage_blocker(
            d, stage='final_review.fix_code', module='final-plan', category='environment_unavailable',
            reason='post-commit blip', base=fctx['base'],
        )
        blk_landed_fix = d.load('stage-blocker')
        self.assertEqual(blk_landed_fix['resume_from'], 'final_review.code_review')
        self.assertNotIn('git reset --mixed', blk_landed_fix['unblock_condition'])
        d.file_for('code-commit').unlink(missing_ok=True)
        d.git('reset', '--hard', '-q', saved_unauth_head)
        # V2R33-4 (AN-V2R33-1): record-stage-failure / record_stage_blocker on stale fix HEAD (bypassing run_check_fix)
        # MUST emit `git reset --mixed <reviewed>` AND override untrusted worker blocker.unblock_condition!
        d.file_for('stage-blocker').unlink(missing_ok=True)
        sd.record_stage_failure_cli(
            d, ['final_review.fix_code', '--module', 'final-plan', '--category', 'verification_failed', '--reason', 'tests failed'],
        )
        blk_cli_stale = d.load('stage-blocker')
        self.assertIn(f1, blk_cli_stale['unblock_condition'])
        self.assertIn('git reset --mixed', blk_cli_stale['unblock_condition'])
        d.file_for('stage-blocker').unlink(missing_ok=True)
        sb.record_stage_blocker(
            d, stage='final_review.fix_code', module='final-plan', category='human_decision_required',
            reason='need decision', base=fctx['base'],
            raw_receipt={'blocker': {'unblock_condition': 'just run resume-stage --from fix'}},
            unblock_condition='just run resume-stage --from fix',
            questions=['Choose A or B?'],
        )
        blk_wk_stale = d.load('stage-blocker')
        self.assertNotIn('just run resume-stage', blk_wk_stale['unblock_condition'])
        self.assertIn(f1, blk_wk_stale['unblock_condition'])
        self.assertIn('git reset --mixed', blk_wk_stale['unblock_condition'])
        self.assertIn('--note "<decision>"', blk_wk_stale['unblock_condition'])
        cond_prot_stale = sb.default_unblock_condition(
            'unknown_state', {'dirty': False, 'protected_paths': ['docs/plans/p.md'], 'commits_ahead': 1},
            stage='modules.fix_code', resume_from='modules.fix_code', fix_reviewed_head=f1,
        )
        self.assertIn('Revert unauthorized changes to protected path(s) (docs/plans/p.md)', cond_prot_stale)
        self.assertIn(f'git reset --mixed {f1}', cond_prot_stale)
        d.store('stage-blocker', blk_stale_fix)
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='fix')
        # Following the unblock_condition (`git reset --mixed f1`, then `resume-stage --from fix`) leaves u2.py
        # unstaged so a subsequent fixer edit and `d.check_fix` succeed without check_split_index failure!
        d.git('reset', '--mixed', f1)
        self.assertEqual(sd.prepare_stage_resume(d, resume_from='fix')['resume_from'], 'final_review.fix_code')
        Path('u2.py').write_text('y = 9\n')
        Path('test_u2.py').write_text('import u2\nassert u2.y == 9\n')
        self.assertEqual(
            d.check_fix(f1, make_fix_receipt(
                verification_evidence=[make_entry('final-plan', added=['test_u2.py'], commands=(('python3 test_u2.py', 'ok'),))],
            )),
            'fixed regression',
        )
        d.git('reset', '--hard', f1)
        Path('test_u2.py').unlink(missing_ok=True)
        for nm in ('fix-receipt', 'fix-evidence', 'stage-blocker', 'stage-resume'):
            d.file_for(nm).unlink(missing_ok=True)
