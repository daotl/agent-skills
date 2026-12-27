"""Exhaustive matrix differential parity tests for recovery_policy, run_watch, artifact_store, and stage_state."""
import itertools
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import artifact_store as astore  # noqa: E402
import execute_plan as d  # noqa: E402
import linked_run as lr  # noqa: E402
import recovery_policy as rp  # noqa: E402
import run_watch as rw  # noqa: E402
import stage_blockers as sb  # noqa: E402
import stage_state as st_state  # noqa: E402


RUN_ID = '11111111-1111-4111-8111-111111111111'


def _make_blocker(stage, kind_tag):
    if kind_tag == 'none':
        return None
    base = {
        'stage': stage,
        'module': 'plan' if stage.startswith('review_plan.') else ('partition' if stage == 'size_modules' else 'U1'),
        'status': 'blocked',
        'observed_git': {'dirty': False, 'commits_ahead': 1},
        'retry_policy': {'safe_to_retry': False},
    }
    if kind_tag == 'clean_env_unavail':
        return {**base, 'category': 'environment_unavailable', 'reason': 'quota exhausted'}
    if kind_tag == 'dirty_env_unavail':
        return {
            **base,
            'category': 'environment_unavailable',
            'reason': 'quota exhausted',
            'observed_git': {'dirty': True, 'commits_ahead': 1},
        }
    if kind_tag == 'retryable_env_unavail':
        return {
            **base,
            'category': 'environment_unavailable',
            'reason': 'quota exhausted',
            'retry_policy': {'safe_to_retry': True},
        }
    if kind_tag == 'unknown_state':
        return {**base, 'category': 'unknown_state', 'reason': 'unstructured output'}
    if kind_tag == 'human_decision':
        return {**base, 'category': 'human_decision_required', 'reason': 'Clarify?', 'decision_questions': ['Clarify?']}
    if kind_tag == 'dirty_human_decision':
        return {
            **base,
            'category': 'human_decision_required',
            'reason': 'Clarify?',
            'decision_questions': ['Clarify?'],
            'observed_git': {'dirty': True, 'commits_ahead': 1},
        }
    if kind_tag == 'with_instructions':
        target = 'plan_review' if stage.startswith('review_plan.') else ('fix_code' if stage.endswith('.fix_code') else 'code_review')
        return {
            **base,
            'category': 'unknown_state',
            'reason': 'quota exhausted',
            'instructions': {'target': target, 'note': 'keep v1'},
        }
    if kind_tag == 'dirty_with_instructions':
        target = 'plan_review' if stage.startswith('review_plan.') else ('fix_code' if stage.endswith('.fix_code') else 'code_review')
        return {
            **base,
            'category': 'unknown_state',
            'reason': 'quota exhausted',
            'observed_git': {'dirty': True, 'commits_ahead': 1},
            'instructions': {'target': target, 'note': 'keep v1'},
        }
    if kind_tag == 'with_rework_by':
        return {
            **base,
            'stage': 'modules.fix_code',
            'category': 'environment_unavailable',
            'reason': 'quota exhausted',
            'instructions': {'target': 'fix_code', 'note': 'rework', 'rework_by': 'Alice'},
        }
    raise AssertionError(kind_tag)


def _make_recovery(kind, rec_tag, *, is_quota=False):
    if rec_tag == 'none':
        return None
    report = {
        'coverage_complete': False,
        'blockers': ['quota exhausted'] if is_quota else ['review incomplete'],
        'decisions': [],
        'prerequisites': [],
    }
    extra = {}
    if rec_tag == 'with_decisions':
        report['decisions'] = ['Choose approach A or B?']
    elif rec_tag == 'with_prerequisites':
        report['prerequisites'] = ['grant workspace read permission']
    elif rec_tag == 'ce_artifacts':
        extra['ce_artifacts'] = {'run_dir': '/tmp/ce', 'scope_id': 'U1'}
    return {'kind': kind, 'reason': 'blocked', 'report': report, **extra}


class RecoveryParityMatrixTests(unittest.TestCase):
    def test_exhaustive_recovery_policy_and_renderer_matrix(self):
        stages = (
            ('review_plan.plan_review', 'plan'),
            ('review_plan.plan_receipt', 'plan'),
            ('size_modules', None),
            ('modules.implement', None),
            ('modules.review_code.code_review', 'code'),
            ('modules.review_code.code_receipt', 'code'),
            ('modules.review_code.code_action', 'code'),
            ('modules.review_code.code_commit', None),
            ('modules.fix_code', None),
        )
        blocker_tags = (
            'none',
            'clean_env_unavail',
            'dirty_env_unavail',
            'retryable_env_unavail',
            'unknown_state',
            'human_decision',
            'dirty_human_decision',
            'with_instructions',
            'dirty_with_instructions',
            'with_rework_by',
        )
        recovery_tags = ('none', 'plain', 'with_decisions', 'with_prerequisites', 'ce_artifacts')
        replacement_tags = ('none', 'valid', 'stale')

        checked = 0
        elig_counts = {}
        for (stage, review_kind), b_tag, r_tag, rep_tag, is_quota in itertools.product(
            stages, blocker_tags, recovery_tags, replacement_tags, (False, True),
        ):
            if r_tag != 'none' and review_kind is None:
                continue
            if r_tag == 'ce_artifacts' and review_kind != 'code':
                continue
            if b_tag == 'with_rework_by' and stage != 'modules.fix_code':
                continue
            if rep_tag != 'none' and r_tag == 'none':
                continue

            blocker = _make_blocker(stage, b_tag)
            if blocker is not None and not is_quota and blocker.get('reason') == 'quota exhausted':
                blocker = {**blocker, 'reason': 'service unavailable'}
            recovery = _make_recovery(review_kind, r_tag, is_quota=is_quota) if review_kind else None
            has_repl = rep_tag != 'none'
            stale_repl = rep_tag == 'stale'
            node_error = ''
            if is_quota:
                node_error = 'OpenAI quota exhausted'
            if stale_repl:
                node_error = (node_error + '; ' if node_error else '') + 'review inputs changed; repeat recovery review'

            has_decisions = (
                (b_tag in ('human_decision', 'dirty_human_decision'))
                or (r_tag == 'with_decisions' and not stale_repl)
            )
            decision_source = (
                'stage_blocker' if b_tag in ('human_decision', 'dirty_human_decision')
                else ('recovery_report' if (r_tag == 'with_decisions' and not stale_repl) else None)
            )
            active_rework = b_tag == 'with_rework_by'
            is_dirty_blocker = b_tag in ('dirty_env_unavail', 'dirty_human_decision', 'dirty_with_instructions')

            inp = rp.RecoveryInputs(
                stuck_node=stage,
                node_error=node_error,
                failure_kind=None,
                is_quota=is_quota,
                recovery_active=recovery,
                stage_blocker_active=blocker,
                has_decisions=has_decisions,
                decision_source=decision_source,
                has_replacement=has_repl,
                active_rework_fix=active_rework,
            )
            plan = rp.evaluate_recovery_plan(inp)
            opts = rw._failure_recovery_options(
                RUN_ID,
                stage,
                node_error,
                None,
                recovery_active=recovery,
                stage_blocker_active=blocker,
                has_decisions=has_decisions,
                decision_source=decision_source,
                has_replacement=has_repl,
                active_rework_fix=active_rework,
            )
            self.assertTrue(opts, f'empty options for {(stage, b_tag, r_tag, rep_tag, is_quota)}')
            checked += 1
            elig_counts[plan.switch_eligibility] = elig_counts.get(plan.switch_eligibility, 0) + 1

            # Invariant 1: Direct switch command in options iff policy allows direct switch (or after_resume on non-recovery blocker).
            has_direct_switch_cmd = any(o.startswith('With explicit human authorization, run `switch-context') for o in opts)
            if plan.mode in ('plan_recovery', 'code_recovery'):
                self.assertEqual(
                    has_direct_switch_cmd,
                    plan.switch_eligibility == 'direct',
                    f'switch parity mismatch for {(stage, b_tag, r_tag, rep_tag, is_quota)}: plan={plan}, opts={opts}',
                )
                expected_direct = (
                    is_quota
                    and rp.review_blocker_allows_direct_switch(
                        blocker,
                        kind=review_kind,
                        has_recovery=True,
                        has_replacement=has_repl,
                        has_decisions=has_decisions or (stale_repl and r_tag == 'with_decisions'),
                        dirty=is_dirty_blocker,
                    )
                )
                self.assertEqual(
                    plan.switch_eligibility == 'direct',
                    expected_direct,
                    f'enforcer mismatch for {(stage, b_tag, r_tag, rep_tag, is_quota)}: plan={plan}',
                )
                # T-7: Explicit after_supply_review expectation when stale recovery decisions block without stage blocker.
                if is_quota and not has_decisions and blocker is None and stale_repl and r_tag == 'with_decisions':
                    self.assertEqual(plan.switch_eligibility, 'after_supply_review')
            elif plan.mode == 'stage_blocker' and is_quota:
                # V2R20-10 (T-1): Independent hardcoded stage sets (never call rp.is_readonly_* tautologically!).
                expected_readonly_code = {
                    'modules.review_code.code_review',
                    'modules.review_code.code_receipt',
                    'modules.review_code.code_action',
                }
                expected_readonly = expected_readonly_code | {'size_modules', 'partition'}
                clean_only_stage = stage.startswith('review_plan.') or stage in expected_readonly
                if b_tag in ('with_rework_by', 'human_decision', 'dirty_human_decision') or (is_dirty_blocker and clean_only_stage):
                    self.assertFalse(has_direct_switch_cmd, f'forbidden switch offered: {(stage, b_tag, opts)}')
                elif stage.startswith('review_plan.') or stage in expected_readonly_code:
                    enforcer_ok = rp.review_blocker_allows_direct_switch(
                        blocker,
                        kind='plan' if stage.startswith('review_plan.') else 'code',
                        has_recovery=False,
                        has_replacement=has_repl,
                        has_decisions=has_decisions,
                    )
                    if not enforcer_ok:
                        self.assertIn('run `resume-stage` before switching provider', opts[0])
                    else:
                        self.assertNotIn('run `resume-stage` before switching provider', opts[0])
                else:
                    # T-7: Non-review stage blocker parity (implement, fix_code, clean size_modules, code_commit).
                    enforcer_ok = rp.non_review_blocker_allows_direct_switch(blocker)
                    self.assertEqual(
                        enforcer_ok,
                        'run `resume-stage` before switching provider' not in opts[0],
                        f'non-review switch parity mismatch for {(stage, b_tag)}: {opts[0]}',
                    )

            # Invariant 2: Non-empty prerequisites ALWAYS suppress acceptance-context / accept-plan.
            if r_tag == 'with_prerequisites':
                self.assertFalse(plan.accept_plan_allowed)
                self.assertFalse(
                    any('acceptance-context' in o or 'accept-plan' in o for o in opts),
                    f'leaked accept-plan with prerequisites for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )

            # Invariant 3: Valid replacement NEVER emits dead-end CE artifact recovery commands.
            if rep_tag == 'valid':
                self.assertIsNone(plan.ce_artifact_action)
                self.assertFalse(
                    any(cmd in o for o in opts for cmd in ('resume-review-artifacts', 'fresh-review-artifacts', 'record-review-failure')),
                    f'leaked CE artifact cmd with valid replacement: {(stage, b_tag, r_tag, rep_tag, is_quota)} -> {opts}',
                )

            # Invariant 4: Non-receipt review blocker needing resume ALWAYS instructs resume-stage on the same-run path.
            if plan.mode in ('plan_recovery', 'code_recovery') and plan.non_receipt_blocker_needs_resume:
                target = 'plan_review' if review_kind == 'plan' else 'review'
                self.assertTrue(
                    any(f'resume-stage --from {target}' in o for o in opts),
                    f'missing resume-stage --from {target} for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )

            # Invariant 4b: Switch follow-up strings match switch_eligibility across after_resume_stage/after_supply_review/after_supply_and_resume.
            if plan.mode in ('plan_recovery', 'code_recovery') and plan.switch_eligibility == 'after_resume_stage':
                target = 'plan_review' if review_kind == 'plan' else 'review'
                self.assertTrue(
                    any(f'Or, after running `resume-stage --from {target}`' in o for o in opts),
                    f'missing after_resume_stage follow-up for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )
            if plan.mode in ('plan_recovery', 'code_recovery') and plan.switch_eligibility == 'after_supply_review':
                self.assertTrue(
                    any('Or, after supplying a fresh complete report' in o and 'resume-stage' not in o for o in opts),
                    f'missing after_supply_review follow-up for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )
                # Ensure supplying replacement genuinely allows switch!
                self.assertTrue(
                    rp.review_blocker_allows_direct_switch(
                        blocker, kind=review_kind, has_recovery=True, has_replacement=True,
                        has_decisions=False, dirty=False,
                    ),
                    f'after_supply_review emitted when switch would still fail: {(stage, b_tag, r_tag, rep_tag, is_quota)}',
                )
            if plan.mode in ('plan_recovery', 'code_recovery') and plan.switch_eligibility == 'after_supply_and_resume':
                target = 'plan_review' if review_kind == 'plan' else 'review'
                self.assertTrue(
                    any('supply-review' in o and f'resume-stage --from {target}' in o and 'switch-context' in o for o in opts),
                    f'missing after_supply_and_resume follow-up for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )

            # Invariant 4c: forbidden_dirty_plan ALWAYS surfaces dirty-draft guidance (and parent resume after accept-plan).
            if plan.switch_eligibility == 'forbidden_dirty_plan':
                self.assertTrue(
                    any('uncommitted plan draft changes' in o for o in opts),
                    f'missing dirty plan warning for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )
                if plan.mode == 'stage_blocker':
                    self.assertTrue(any('archon workflow resume' in o and 'accept-plan' in o for o in opts))
                    self.assertTrue(any('resume-stage --from plan_review' in o for o in opts))

            # Invariant 5: Active --rework-fix NEVER offers direct switch-context.
            if active_rework and is_quota:
                self.assertEqual(plan.switch_eligibility, 'forbidden_rework')
                self.assertFalse(has_direct_switch_cmd)
                self.assertTrue(any('rework_by' in o for o in opts))

            # Invariant 6 (V2R19-1, V2R19-5, T-6, V2R20-10): blocker_readonly_dirty parity against hardcoded stage sets,
            # dirty code_commit negative control, dirty code_recovery + blocker_has_instructions quota/stale rendering.
            hardcoded_readonly = {
                'size_modules', 'partition',
                'modules.review_code.code_review',
                'modules.review_code.code_receipt',
                'modules.review_code.code_action',
            }
            expected_readonly_dirty = bool(
                is_dirty_blocker
                and (
                    (plan.mode == 'code_recovery')
                    or (plan.mode == 'stage_blocker' and stage in hardcoded_readonly)
                )
            )
            self.assertEqual(
                plan.blocker_readonly_dirty,
                expected_readonly_dirty,
                f'blocker_readonly_dirty mismatch for {(stage, b_tag, r_tag, rep_tag, is_quota)}: {plan}',
            )
            joined_opts = ' '.join(opts)
            if stage in ('modules.implement', 'modules.fix_code', 'modules.review_code.code_commit'):
                self.assertFalse(plan.blocker_readonly_dirty, f'writable stage marked readonly dirty: {(stage, b_tag)}')
                self.assertNotIn('read-only worktree', joined_opts)
                self.assertNotIn('dirty read-only review checkout', joined_opts)
                if stage == 'modules.review_code.code_commit':
                    self.assertNotIn('--from review', joined_opts)
            if plan.blocker_readonly_dirty:
                self.assertTrue(
                    any('clean' in o.lower() for o in opts),
                    f'missing clean-first guidance for readonly dirty {(stage, b_tag, r_tag, rep_tag, is_quota)}: {opts}',
                )
            if plan.mode == 'code_recovery' and plan.blocker_has_instructions:
                if plan.stale_replacement:
                    self.assertIn('The replacement is stale', joined_opts)
                if plan.switch_eligibility == 'after_clean_worktree':
                    self.assertIn('Do not blindly retry', opts[0])
                    self.assertIn('switch-context', joined_opts)

        self.assertGreater(checked, 800)
        for required_elig in (
            'direct', 'after_resume_stage', 'after_supply_review',
            'after_supply_and_resume', 'after_clean_worktree',
            'forbidden_dirty_plan', 'forbidden_rework',
        ):
            self.assertGreater(elig_counts.get(required_elig, 0), 0, f'{required_elig} never hit in matrix')

        # V2R19-4 & T-6: default_unblock_condition direct checks for dirty/protected receipt & read-only vs code_commit.
        dirty_obs = {'dirty': True, 'protected_paths': []}
        prot_obs = {'dirty': True, 'protected_paths': ['docs/plan.md']}
        cr_dirty_msg = sb.default_unblock_condition(
            'environment_unavailable', dirty_obs, stage='modules.review_code.code_receipt', resume_from='modules.review_code',
        )
        self.assertIn('clean/restore unexpected edits', cr_dirty_msg)
        self.assertIn('recovery-context and supply-review', cr_dirty_msg)
        cr_prot_msg = sb.default_unblock_condition(
            'environment_unavailable', prot_obs, stage='modules.review_code.code_receipt', resume_from='modules.review_code',
        )
        self.assertIn('Revert unauthorized changes to protected path(s)', cr_prot_msg)
        self.assertIn('recovery-context and supply-review', cr_prot_msg)
        pr_prot_msg = sb.default_unblock_condition(
            'environment_unavailable', prot_obs, stage='review_plan.plan_receipt', resume_from='review_plan.plan_review',
        )
        self.assertIn('Revert unauthorized changes to protected path(s)', pr_prot_msg)
        # V2R20-11 (T-2): Negative control — dirty plan_receipt MUST NOT emit read-only code-review clean-first wording!
        pr_dirty_msg = sb.default_unblock_condition(
            'environment_unavailable', dirty_obs, stage='review_plan.plan_receipt', resume_from='review_plan.plan_review',
        )
        self.assertNotIn('read-only worktree', pr_dirty_msg)
        self.assertNotIn('clean/restore unexpected edits', pr_dirty_msg)
        # V2R20-10 (T-1): Direct positive/negative coverage of rp.is_readonly_stage and rp.is_readonly_code_review_stage.
        for s in (
            'modules.review_code.code_review', 'modules.review_code.code_receipt', 'modules.review_code.code_action',
            'final_review.code_review', 'final_review.code_receipt', 'final_review.code_action',
            'continued_module_review.code_review', 'continued_module_review.code_receipt', 'continued_module_review.code_action',
        ):
            self.assertTrue(rp.is_readonly_code_review_stage(s), s)
            self.assertTrue(rp.is_readonly_stage(s), s)
        for s in ('size_modules', 'partition'):
            self.assertFalse(rp.is_readonly_code_review_stage(s), s)
            self.assertTrue(rp.is_readonly_stage(s), s)
        for s in ('modules.review_code.code_commit', 'final_review.code_commit', 'modules.implement', 'modules.fix_code', 'final_review.fix_code'):
            self.assertFalse(rp.is_readonly_code_review_stage(s), s)
            self.assertFalse(rp.is_readonly_stage(s), s)
        hd_dirty_msg = sb.default_unblock_condition(
            'human_decision_required', dirty_obs, stage='modules.review_code.code_review',
            resume_from='modules.review_code', questions=['Q?'],
        )
        self.assertIn('clean/restore unexpected edits', hd_dirty_msg)
        cc_dirty_msg = sb.default_unblock_condition(
            'environment_unavailable', dirty_obs, stage='modules.review_code.code_commit', resume_from='modules.review_code',
        )
        self.assertNotIn('read-only worktree', cc_dirty_msg)

    def test_attention_policy_matrix(self):
        for status in ('running', 'pending', 'queued'):
            plan = rp.evaluate_attention_plan(status, {'kind': 'usage_limit'})
            self.assertEqual(plan.switch_eligibility, 'after_pause')
            opts = rw._attention_recovery_options(RUN_ID, status, {'kind': 'usage_limit'})
            self.assertTrue(any('pause' in o and 'switch-context' in o for o in opts))
        for status in ('paused', 'failed', 'cancelled'):
            plan = rp.evaluate_attention_plan(status, {'kind': 'usage_limit'})
            self.assertEqual(plan.switch_eligibility, 'direct')
            opts = rw._attention_recovery_options(RUN_ID, status, {'kind': 'usage_limit'})
            self.assertTrue(any('switch-context' in o and 'first pause or stop' not in o for o in opts))

    def test_artifact_store_validates_all_canonical_root_types(self):
        wrong_samples = {
            dict: ([], 'bad', 123, None, True),
            list: ({}, 'bad', 123, None, False),
            str: ({}, [], 123, None, True),
            (dict, str): ([], 123, None, True),
        }
        good_samples = {dict: ({'ok': True},), list: (['ok'],), str: ('ok',), (dict, str): ({'ok': True}, 'legacy-sha')}
        with tempfile.TemporaryDirectory() as tmp:
            art_dir = Path(tmp)
            for key, (expected_type, label) in astore.ARTIFACT_SCHEMAS.items():
                path = art_dir / f'execute-plan-{key}.json'
                for good in good_samples[expected_type]:
                    self.assertEqual(astore.validate_artifact(key, good), good)
                    path.write_text(json.dumps(good), encoding='utf-8')
                    self.assertEqual(astore.load_typed(art_dir, key, required=True), good)
                for bad in wrong_samples[expected_type]:
                    with self.assertRaisesRegex(ValueError, label):
                        astore.validate_artifact(key, bad)
                    path.write_text(json.dumps(bad), encoding='utf-8')
                    with self.assertRaisesRegex(ValueError, label):
                        astore.load_typed(art_dir, key, required=False)
                path.unlink()
                self.assertIsNone(astore.load_typed(art_dir, key, required=False))
                with self.assertRaisesRegex(ValueError, f'missing run artifact {key}'):
                    astore.load_typed(art_dir, key, required=True)
            # Dynamic prefix schema: fix-rework-*
            with self.assertRaisesRegex(ValueError, 'invalid fix rework archive'):
                astore.validate_artifact('fix-rework-abc-1', [])
            self.assertEqual(astore.validate_artifact('fix-rework-abc-1', {'k': 1}), {'k': 1})

            # V2R18-4 & V2R18-10: linked_run.read_artifact rejects JSON null (required=True and required=False),
            # AND execute_plan.load() + astore.load_typed(d, ...) validate root types directly!
            (art_dir / 'execute-plan-stage-blocker.json').write_text('null', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker'):
                lr.read_artifact(art_dir, 'stage-blocker', required=False)
            with self.assertRaisesRegex(ValueError, 'invalid stage blocker'):
                lr.read_artifact(art_dir, 'stage-blocker', required=True)
            import os
            from unittest.mock import patch
            with patch.dict(os.environ, {'ARTIFACTS_DIR': str(art_dir)}):
                (art_dir / 'execute-plan-partition.json').write_text('[]', encoding='utf-8')
                with self.assertRaisesRegex(ValueError, 'invalid partition'):
                    d.load('partition')
                with self.assertRaisesRegex(ValueError, 'invalid partition'):
                    astore.load_typed(d, 'partition', required=False)
                (art_dir / 'execute-plan-partition.json').unlink()
                self.assertIsNone(astore.load_typed(d, 'partition', required=False))
                with self.assertRaisesRegex(ValueError, 'missing run artifact partition'):
                    astore.load_typed(d, 'partition', required=True)

    def test_non_review_blocker_and_active_rework_policy_guards(self):
        # V2R18-6: Shared non_review_blocker_allows_direct_switch rejects gate stages, dirty, instructions, non-retryable.
        clean_impl = {
            'stage': 'modules.implement', 'status': 'blocked', 'category': 'environment_unavailable',
            'retry_policy': {'safe_to_retry': True}, 'observed_git': {'dirty': False},
        }
        self.assertTrue(rp.non_review_blocker_allows_direct_switch(clean_impl))
        self.assertTrue(rp.non_review_blocker_allows_direct_switch(clean_impl, expected_stage='modules.implement'))
        self.assertFalse(rp.non_review_blocker_allows_direct_switch(clean_impl, expected_stage='modules.fix_code'))
        self.assertFalse(rp.non_review_blocker_allows_direct_switch({**clean_impl, 'stage': 'modules.impl_verified'}))
        self.assertFalse(rp.non_review_blocker_allows_direct_switch({**clean_impl, 'observed_git': {'dirty': True}}))
        self.assertFalse(rp.non_review_blocker_allows_direct_switch({**clean_impl, 'category': 'verification_failed'}))
        self.assertFalse(rp.non_review_blocker_allows_direct_switch({**clean_impl, 'instructions': {'note': 'x'}}))
        self.assertEqual(
            rp.classify_non_recovery_blocker_switch({**clean_impl, 'stage': 'modules.impl_verified'}),
            ('after_resume_stage', 'generic'),
        )

        # V2R18-11: Direct positive/negative coverage of active_rework_fix_applies across namespaces/scopes/leaves!
        sr_u1 = {'target': 'fix_code', 'module': 'U1', 'rework_by': 'Alice'}
        sr_final = {'target': 'fix_code', 'module': 'final-plan', 'rework_by': 'Alice'}
        self.assertTrue(rp.active_rework_fix_applies('final_review.fix_code', None, stage_resume_doc=sr_final))
        self.assertFalse(rp.active_rework_fix_applies('final_review.fix_code', None, stage_resume_doc=sr_u1))
        self.assertTrue(rp.active_rework_fix_applies('modules.fix_code', None, stage_resume_doc=sr_u1, current_scope='U1'))
        self.assertFalse(rp.active_rework_fix_applies('modules.fix_code', None, stage_resume_doc=sr_u1, current_scope='U2'))
        self.assertFalse(rp.active_rework_fix_applies('modules.fix_code', None, stage_resume_doc=sr_final, current_scope='U1'))
        self.assertFalse(rp.active_rework_fix_applies('modules.review_code.code_review', None, stage_resume_doc=sr_u1, current_scope='U1'))
        self.assertFalse(rp.active_rework_fix_applies('review_plan.plan_review', None, stage_resume_doc=sr_u1))
        # Non-fix_code blocker with rework_by must NOT match; fix_code blocker MUST match even with active_rework_fix=False!
        blk_nonfix = {'stage': 'modules.implement', 'instructions': {'rework_by': 'Alice'}}
        blk_fix = {'stage': 'modules.fix_code', 'instructions': {'rework_by': 'Alice'}}
        self.assertFalse(rp.active_rework_fix_applies('modules.implement', blk_nonfix))
        self.assertTrue(rp.active_rework_fix_applies('modules.fix_code', blk_fix))
        plan_rw = rp.evaluate_recovery_plan(rp.RecoveryInputs(
            stuck_node='modules.fix_code', node_error='quota exhausted', failure_kind=None,
            is_quota=True, recovery_active=None, stage_blocker_active=blk_fix,
            has_decisions=False, active_rework_fix=False,
        ))
        self.assertTrue(plan_rw.active_rework)
        self.assertEqual(plan_rw.switch_eligibility, 'forbidden_rework')

    def test_stage_state_classify_run_state_all_phases(self):
        # V2R18-12: Direct tests for stage_state.classify_run_state including plan_done_fn=None fallback.
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as tmp:
            art = Path(tmp)
            obs = {'head': 'a' * 40, 'dirty': False}
            done_flag = {'v': False}

            def _make_driver(pending_val, *, head_meta=None):
                return SimpleNamespace(
                    ACCEPTED='accepted_by_human',
                    file_for=lambda key: art / f'execute-plan-{key}.json',
                    load=lambda key: json.loads((art / f'execute-plan-{key}.json').read_text(encoding='utf-8')),
                    git=lambda *args: '\n'.join(head_meta) if head_meta is not None else '',
                    rc=SimpleNamespace(pending_pre_partition_publication=lambda _d, _o: pending_val),
                    sd=SimpleNamespace(plan_review_done=lambda _d: done_flag['v']),
                )

            st_pr = st_state.classify_run_state(_make_driver(None), obs)
            self.assertEqual((st_pr.phase, st_pr.partition_exists, st_pr.resume_from), ('plan_review', False, 'review_plan.plan_review'))
            done_flag['v'] = True
            st_sz = st_state.classify_run_state(_make_driver(None), obs)
            self.assertEqual((st_sz.phase, st_sz.plan_review_concluded, st_sz.resume_from), ('size_modules', True, 'size_modules'))
            # V2R19-6 & V2R21-2: Concluded plan-commit at exact HEAD + dirty working plan classifies as size_modules,
            # while drifted HEAD (HEAD meta mismatch) classifies as unknown_state!
            done_flag['v'] = False
            meta_clean = ['b' * 40, 'c' * 40, 'plan review (plan): clean']
            (art / 'execute-plan-plan-commit.json').write_text(
                json.dumps({'result': 'clean', 'parent': meta_clean[0], 'tree': meta_clean[1], 'subject': meta_clean[2]}),
                encoding='utf-8',
            )
            st_sz_dirty = st_state.classify_run_state(_make_driver(None, head_meta=meta_clean), obs)
            self.assertEqual((st_sz_dirty.phase, st_sz_dirty.plan_review_concluded, st_sz_dirty.resume_from), ('size_modules', True, 'size_modules'))
            st_drifted = st_state.classify_run_state(_make_driver(None, head_meta=['d' * 40, 'e' * 40, 'unrelated']), obs)
            self.assertEqual((st_drifted.phase, st_drifted.plan_review_concluded, st_drifted.resume_from), ('unknown_state', True, 'unknown_state'))
            (art / 'execute-plan-plan-commit.json').unlink()
            # V2R21-1: 64-hex SHA-256 commit OIDs MUST be accepted by plan_review_concluded and plan_review_concluded_at_head!
            sha256_head = 'a' * 64
            sha256_meta = ['b' * 64, 'c' * 64, 'plan review (plan): clean']
            (art / 'execute-plan-plan-commit.json').write_text(
                json.dumps({'result': 'clean', 'parent': sha256_meta[0], 'tree': sha256_meta[1], 'subject': sha256_meta[2]}),
                encoding='utf-8',
            )
            drv256 = _make_driver(None, head_meta=sha256_meta)
            self.assertTrue(st_state.plan_review_concluded(drv256, sha256_head))
            self.assertTrue(st_state.plan_review_concluded_at_head(drv256, sha256_head))
            self.assertFalse(st_state.plan_review_concluded_at_head(drv256, 'not-a-sha'))
            (art / 'execute-plan-plan-commit.json').unlink()
            # V2R23-5 (T-3): Invalid/outage head_sha ('unknown') MUST NOT mark mid-prepare/hook-pending intents concluded!
            for fname, payload in (
                ('execute-plan-partition-commit.json', {'parent': 'b' * 40, 'prepare': {'journal': 'm'}}),
                ('execute-plan-acceptance-commit.json', {'parent': 'b' * 40, 'result': 'accepted_by_human'}),
                ('execute-plan-plan-commit.json', {'parent': 'b' * 40, 'result': 'clean'}),
            ):
                (art / fname).write_text(json.dumps(payload), encoding='utf-8')
                self.assertFalse(st_state.plan_review_concluded(_make_driver(None), 'unknown'), (fname, payload))
                (art / fname).unlink()
            # V2R20-6 & V2R21-4: Corrupt/incomplete/unparseable commit-intent artifacts MUST NOT mark plan_review_concluded=True!
            for fname, raw_text in (
                ('execute-plan-partition-commit.json', '{}'),
                ('execute-plan-partition-commit.json', '{'),
                ('execute-plan-acceptance-commit.json', '{}'),
                ('execute-plan-acceptance-commit.json', json.dumps({'result': 'accepted_by_human', 'parent': 'not-a-sha'})),
                ('execute-plan-plan-commit.json', '{}'),
                ('execute-plan-plan-commit.json', json.dumps({'result': 'clean'})),
                ('execute-plan-plan-commit.json', json.dumps({'result': 'clean', 'parent': 'not-a-sha'})),
            ):
                (art / fname).write_text(raw_text, encoding='utf-8')
                self.assertFalse(st_state.plan_review_concluded(_make_driver(None), obs['head']), (fname, raw_text))
                (art / fname).unlink()
            st_in = st_state.classify_run_state(_make_driver(('intake', 'finish jump')), obs)
            self.assertEqual((st_in.phase, st_in.resume_from), ('intake', 'intake'))
            st_unk = st_state.classify_run_state(_make_driver(('unknown_state', 'corrupt')), obs)
            self.assertEqual((st_unk.phase, st_unk.resume_from), ('unknown_state', 'unknown_state'))
            (art / 'execute-plan-partition.json').write_text('{"modules": []}', encoding='utf-8')
            st_post = st_state.classify_run_state(_make_driver(None), obs)
            self.assertEqual((st_post.phase, st_post.partition_exists, st_post.resume_from), ('post_partition', True, None))
            # Half-seeded jump: partition exists AND pending_pre_partition=('intake', ...) -> phase='intake'!
            st_half = st_state.classify_run_state(_make_driver(('intake', 'finish jump')), obs)
            self.assertEqual((st_half.phase, st_half.partition_exists, st_half.resume_from), ('intake', True, 'intake'))

    def test_v2r24_pending_commit_intent_parity_matrix(self):
        """V2R24-3 & V2R25-5/8: pending_commit_state masks dirty/resume/accept/ce/switch across all modes and decisions."""
        run_id = '11111111-1111-4111-8111-111111111111'
        dirty_part_blk = {
            'status': 'blocked', 'stage': 'partition', 'category': 'unknown_state',
            'reason': 'quota exhausted', 'observed_git': {'dirty': True, 'head': 'a' * 40},
            'retry_policy': {'safe_to_retry': False},
        }
        dirty_code_blk = {
            'status': 'blocked', 'stage': 'modules.review_code.code_action', 'category': 'unknown_state',
            'reason': 'hook failed', 'observed_git': {'dirty': True, 'head': 'a' * 40},
            'retry_policy': {'safe_to_retry': False},
        }
        code_rec = {'kind': 'code', 'sha': 'a' * 40, 'ce_artifacts': True, 'report': {'findings': [], 'blockers': ['quota']}}
        plan_rec = {'kind': 'plan', 'sha': 'a' * 40, 'report': {'findings': ['x'], 'prerequisites': []}}
        for pstate in ('prepared_replay', 'hook_or_drift'):
            for is_quota in (False, True):
                for has_decisions in (False, True):
                    for mode_name, kwargs in (
                        ('stage_blocker_part', dict(stuck_node='sizing.partition', node_error='OpenAI quota exhausted' if is_quota else 'commit interrupted', stage_blocker_active=dirty_part_blk, recovery_active=None)),
                        ('stage_blocker_code', dict(stuck_node='modules.review_code.code_action', node_error='OpenAI quota exhausted' if is_quota else 'commit interrupted', stage_blocker_active=dirty_code_blk, recovery_active=None)),
                        ('bare_quota', dict(stuck_node='modules.review_code.code_commit', node_error='OpenAI quota exhausted' if is_quota else 'commit interrupted', stage_blocker_active=None, recovery_active=None)),
                        ('code_recovery', dict(stuck_node='modules.review_code.code_action', node_error='OpenAI quota exhausted' if is_quota else 'commit interrupted', stage_blocker_active=dirty_code_blk, recovery_active=code_rec)),
                        ('plan_recovery', dict(stuck_node='review_plan.plan_receipt', node_error='OpenAI quota exhausted' if is_quota else 'commit interrupted', stage_blocker_active=None, recovery_active=plan_rec)),
                        ('plan_exhausted', dict(stuck_node='review_plan.plan_result', node_error='plan review exhausted: limit reached', stage_blocker_active=None, recovery_active=None)),
                    ):
                        plan = rp.evaluate_recovery_plan(rp.RecoveryInputs(
                            failure_kind='node_failed',
                            is_quota=is_quota,
                            has_decisions=has_decisions,
                            pending_commit_state=pstate,
                            **kwargs,
                        ))
                        tag = (pstate, is_quota, has_decisions, mode_name)
                        self.assertEqual(plan.pending_commit_state, pstate, tag)
                        self.assertFalse(plan.blocker_readonly_dirty, tag)
                        self.assertFalse(plan.blocker_needs_resume, tag)
                        self.assertIsNone(plan.resume_target, tag)
                        self.assertFalse(plan.accept_plan_allowed, tag)
                        self.assertIsNone(plan.ce_artifact_action, tag)
                        expected_sw = 'forbidden_pending_commit' if (is_quota and mode_name != 'plan_exhausted') else 'not_applicable'
                        self.assertEqual(plan.switch_eligibility, expected_sw, tag)
                        opts = rw._render_recovery_plan(run_id, kwargs['stuck_node'], plan)
                        joined = '\n'.join(opts)
                        self.assertIn('Preserve the index and journals', joined, tag)
                        self.assertNotIn('clean/restore unexpected edits', joined, tag)
                        self.assertNotIn('switch-context', joined, tag)
                        if pstate == 'prepared_replay':
                            self.assertIn(f'archon workflow resume {run_id}', joined, tag)
                        else:
                            self.assertIn('git status', joined, tag)
                            self.assertIn('stage-status', joined, tag)
                        if has_decisions:
                            self.assertIn('After resolving the pending commit intent, ask the human', joined, tag)
                        else:
                            self.assertNotIn('After resolving the pending commit intent, ask the human', joined, tag)


if __name__ == '__main__':
    unittest.main()
