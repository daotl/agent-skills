"""Cross-entrypoint differential invariants, fault-point handoffs, and golden compatibility fixtures."""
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

        # V2R12-3 & V2R12-5: uncommitted mid-prepare acceptance-commit.json (parent == HEAD) on dirty draft must NOT
        # flag plan in protected_paths, and hook-interrupted acceptance-commit must classify as unknown_state!
        with patch.object(d, 'resume_plan_prepare', side_effect=KeyboardInterrupt('crash mid-prepare')):
            with self.assertRaises(KeyboardInterrupt):
                d.plan_route()
        self.assertTrue(d.file_for('acceptance-commit').exists())
        self.assertEqual(sb.observe_git_state(d)['protected_paths'], [])
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'review_plan.plan_commit')
        with self.assertRaisesRegex(ValueError, 'replay the prepared plan acceptance commit'):
            sd.prepare_stage_resume(d)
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

        # V2R12-5 (partition-commit mid-prepare): dirty modules journal during mid-prepare partition-commit must NOT
        # be flagged as protected_paths, and prepare_stage_resume must instruct replaying the partition commit!
        groups = {'modules': [{'refs': ['U1', 'U5', 'U2'], 'reason': 'single', 'acceptance': 'all ok'}]}
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt('crash after write')):
            with self.assertRaises(KeyboardInterrupt):
                d.prepare(groups, s0)
        self.assertTrue(d.file_for('partition-commit').exists())
        self.assertEqual(sb.observe_git_state(d)['protected_paths'], [])
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'size_modules')
        with self.assertRaisesRegex(ValueError, 'replay the prepared partition commit'):
            sd.prepare_stage_resume(d)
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
        # Seed parent-bound stage-blocker and stage-resume to simulate interrupted post-commit cleanup too.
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
        # Replaying implementation_route() must retire all H0 artifacts and route cleanly to 'review'!
        self.assertEqual(d.implementation_route(), 'review')
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertFalse(d.file_for('fix-receipt').exists())
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertEqual(d.code_route(), 'review')

        # Negative V2R12-8: a NEW Round-2 fix at H1 must NOT have its H1 fix-receipt or stage-resume wiped
        # by the lingering Round-1 code-commit.json (parent=H0)!
        rep_fix2 = self._report(findings=['second tweak'])
        self.assertEqual(d.review_action(h1, rep_fix2), 'fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='round 2 note')
        self.assertEqual(d.code_route(), 'fix')
        self.assertTrue(d.file_for('fix-receipt').exists())
        self.assertEqual(d.load('stage-resume')['head'], h1)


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
        r1 = make_impl_receipt(
            skills=['rec-pre-outage 1.0'],
            evidence=[make_entry('U1', added=['test_parser.py'], commands=(('python3 test_parser.py', 'ok'),))],
            handoff=dict(simplified_through=None, proof_tests=['test_parser.py'], settled_decision_conflicts=[]),
        )
        with patch.object(sb, 'disallowed_reconcile_paths', side_effect=stg.ve.EvidenceInspectionError('git down')):
            with self.assertRaisesRegex(ValueError, 'git down'):
                d.impl_verified(r1, reconcile=True)
        # Salvage via --from impl_reconcile!
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(sb.reconcile_surviving_skills(d, d.load('impl-reconcile'), c1), ['rec-pre-outage 1.0'])
        # Catch CalledProcessError inside _committed_writer_skills cleanly via _inspection_blocked!
        with patch.object(sb, '_committed_writer_skills', side_effect=subprocess.CalledProcessError(128, ['git'])):
            with self.assertRaisesRegex(ValueError, 'Git|inspect|Command'):
                d.impl_verified(r1, reconcile=True)
        self.assertTrue(d.file_for('stage-blocker').exists())
        # Complete reconcile via --from impl_reconcile_verified retry.
        sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        self.assertIn('rec-pre-outage 1.0', d.load('implemented')[1])

        # V2R12-9: pre-bind CalledProcessError AND OSError in run_simplify_verified() must write stage-blocker.json
        # with head=rev AND preserve committed simplifier skills!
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
        self.assertIn('ce-simplify-code 2.0', b_cpe.get('inherited_skills', []))
        d.file_for('stage-blocker').unlink()
        with patch.object(d, 'require_impl_checkpoint', side_effect=OSError('fs hiccup')):
            with self.assertRaisesRegex(ValueError, 'fs hiccup'):
                d.simplified(simp_receipt)
        self.assertIn('ce-simplify-code 2.0', d.load('stage-blocker').get('inherited_skills', []))
