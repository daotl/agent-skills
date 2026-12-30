"""Focused overlap and scope-attribution tests for adoption_ledger."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import adoption_ledger as ledger
import adoption_overlap as overlap
import execute_plan as driver
import test_adoption_ledger as fixtures


class AdoptionLedgerOverlapTest(unittest.TestCase):
    setUp = fixtures.AdoptionLedgerTest.setUp
    commit = fixtures.AdoptionLedgerTest.commit

    def _build_overlapping_u2_u3(self):
        base_plan = '## Decisions\n\n- D1: initial\n\n' + self.plan.read_text()
        self.plan.write_text(base_plan)
        base = self.commit('initial shared plan')
        Path('shared.py').write_text('val = 1\n')
        u2_ver_sha = self.commit('implement U2 on shared.py')
        log, mod_log = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('U2 clean review\n')
        u2_clean = self.commit('code review (U2): no findings')

        self.plan.write_text(base_plan.replace('- D1: initial', '- D1: initial\n- D2: bounds rule'))
        plan_rev = self.commit('revise shared plan before U3')
        log.write_text(log.read_text() + '\n## Adopt prior run progress a1b2c3d4e5f6a1b2c3d4e5f6\n')
        mod_log.write_text('adopted modules journal\n')
        audit = self.commit('execute-plan: adopt prior run progress a1b2c3d4e5f6a1b2c3d4e5f6')
        Path('shared.py').write_text('val = 2\n')
        Path('u3.py').write_text('u3 = 1\n')
        u3_impl = self.commit('implement U3 overlapping shared.py')
        Path('u3.py').write_text('u3 = 2\n')
        u3_simp = self.commit('simplify U3')
        Path('shared.py').write_text('val = 3\n')
        u3_verified = self.commit('fix U3 review round 4')

        part = dict(reviewed_sha=plan_rev, partition_sha=audit, historical_base=base, modules=self.groups)
        skip = {u: dict(status='skipped_by_human', jump_commit=base, from_head=base,
                        authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'})
                for u in ('U1', 'U5')}
        u2_ver = dict(scope='U2', base=base, sha=u2_ver_sha, driver=['git diff --check'])
        u2_patch = ledger.patch_summary(driver, base, u2_ver_sha, ledger.journal_paths(self.plan))['sha256']
        u3_ver = dict(scope='U3', base=u2_clean, sha=u3_verified, driver=['git diff --check'],
                      evidence={'behavior_change': True, 'entries': []})
        u3_patch = ledger.patch_summary(driver, u2_clean, u3_verified, ledger.review_exclusions(self.plan))['sha256']
        clean_u2 = dict(
            scope='U2', outcome='clean', round=1, base=base, reviewed=u2_ver_sha, commit=u2_clean,
            patch_sha256=u2_patch, verification=u2_ver,
            report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
        )
        u3_reviews = [
            dict(scope='U3', outcome='fixed', round=r, base=u2_clean, reviewed=u3_impl,
                 commit=u3_verified, patch_sha256=u3_patch,
                 report=dict(coverage_complete=True, blockers=[], findings=[f'finding {r}'], summary=f'r{r}'))
            for r in range(1, 5)
        ]
        src = dict(
            id='src-u3-verified', version='0.11.4', head=u3_verified, rev=plan_rev, review_policy={},
            plan_result=dict(head=plan_rev, outcome='accepted_by_human'), partition=part,
            completed={'U2': u2_clean}, skipped=skip, scope={'scope': 'U3', 'base': u2_clean},
            artifacts={
                'impl-verified': ['U3', u2_clean, u3_impl],
                'impl-handoff': {'impl_head': u3_impl},
                'verified': ['U3', u2_clean, u3_verified],
                'verification': u3_ver,
                'simplify': {'status': 'applied', 'head': u3_simp},
            },
            reviews=[clean_u2, *u3_reviews],
            partial_implementation=None,
        )
        return dict(
            base=base, log=log, mod_log=mod_log, u2_clean=u2_clean, plan_rev=plan_rev, audit=audit,
            u3_impl=u3_impl, u3_simp=u3_simp, u3_verified=u3_verified, skip=skip,
            clean_u2=clean_u2, u3_reviews=u3_reviews, u3_ver=u3_ver, u3_patch=u3_patch, src=src,
        )

    def test_verified_next_module_and_scoped_trailing_commits(self):
        fx = self._build_overlapping_u2_u3()
        src, u2_clean, u3_verified = fx['src'], fx['u2_clean'], fx['u3_verified']
        log, clean_u2, u3_reviews = fx['log'], fx['clean_u2'], fx['u3_reviews']

        # Positive 1: verified U3 + trailing (U3) fix commit preserves U2 in completed & recheck and enters U3:verify.
        Path('shared.py').write_text('val = 4\n')
        u3_fix = self.commit('fix(core): tighten bounds (U3)')
        ok = ledger.select_prefix(driver, self.plan, u3_fix, [src], None, policy={})
        self.assertTrue(ok['available'])
        self.assertEqual(ok['next_stage'], 'U3:verify')
        self.assertEqual(ok['completed'], {'U2': u2_clean})
        self.assertEqual([r['scope'] for r in ok['recheck']], ['U2'])
        self.assertEqual(ok['active']['scope'], 'U3')
        self.assertEqual(ok['active']['base'], u2_clean)
        self.assertEqual(ok['active']['imports'], [u3_fix])
        self.assertEqual(ok['active']['used_rounds'], 4)
        self.assertFalse(ok['active']['needs_simplify'])
        self.assertIn('imported_commits', ok['authorization_reasons'])
        self.assertIn('completed_plan_requirements_changed', ok['authorization_reasons'])

        # Positive 2: driver code review (U3) commit between proof['verified'] and source['head'] is also allowed.
        driver.git('checkout', '-q', '-b', 'u3-review-commit', u3_verified)
        log.write_text(log.read_text() + '\n## U3 review round 4\n')
        u3_review_commit = self.commit('code review (U3): findings recorded')
        Path('shared.py').write_text('val = 5\n')
        u3_fix_after_rev = self.commit('fix(core): apply review fix (U3)')
        src_with_rev = {
            **src,
            'head': u3_review_commit,
            'reviews': [
                clean_u2,
                *u3_reviews[:-1],
                {**u3_reviews[-1], 'commit': u3_review_commit, 'reviewed': u3_verified},
            ],
        }
        ok_rev = ledger.select_prefix(driver, self.plan, u3_fix_after_rev, [src_with_rev], None, policy={})
        self.assertTrue(ok_rev['available'])
        self.assertEqual(ok_rev['completed'], {'U2': u2_clean})
        self.assertEqual(ok_rev['active']['imports'], [u3_fix_after_rev])

        # Positive 3: implementation-delivery-only proof (no verified/impl-verified) with trailing (U3) fix commit.
        driver.git('checkout', '-q', '-b', 'impl-delivery-trailing', fx['u3_impl'])
        Path('shared.py').write_text('val = 55\n')
        impl_trail = self.commit('fix(core): follow-up after implementation delivery (U3)')
        impl_only_src = {
            **src,
            'head': fx['u3_impl'],
            'artifacts': {},
            'implementation': {'scope': 'U3', 'base': u2_clean, 'head': fx['u3_impl']},
            'reviews': [clean_u2],
        }
        ok_impl_del = ledger.select_prefix(driver, self.plan, impl_trail, [impl_only_src], None, policy={})
        self.assertTrue(ok_impl_del['available'])
        self.assertEqual(ok_impl_del['completed'], {'U2': u2_clean})
        self.assertEqual(ok_impl_del['active']['imports'], [impl_trail])

    def test_rejected_trailing_commits_and_unverified_post_verify_tails(self):
        fx = self._build_overlapping_u2_u3()
        src, u2_clean, u3_verified = fx['src'], fx['u2_clean'], fx['u3_verified']
        skip, clean_u2, u3_reviews = fx['skip'], fx['clean_u2'], fx['u3_reviews']

        # Negative 1: trailing commit on shared.py WITHOUT U3 attribution is refused.
        driver.git('checkout', '-q', '-b', 'unattributed-fix', u3_verified)
        Path('shared.py').write_text('val = 6\n')
        unattributed = self.commit('fix(core): tighten bounds without scope')
        bad_unattr = ledger.select_prefix(driver, self.plan, unattributed, [src], None, policy={})
        self.assertFalse(bad_unattr['available'])
        self.assertEqual(bad_unattr['completed'], {})

        # Negative 2: misleading substring (U30), multi-module labels, and other-module subjects are all refused.
        for bad_subject in (
            'fix(core): tighten bounds (U30)',
            'fix(core): tighten bounds (U2,U3)',
            'fix(core): tighten bounds (U2, U3)',
            'fix(core): tighten bounds (U2/U3)',
            'fix(core): tighten bounds (U2 + U3)',
            'fix(U2, U3): tighten U3 check',
            'fix(U2): align shared helper with U3',
            'fix(u2): align shared helper with U3',
            'fix(U2 - U3): sync shared',
        ):
            driver.git('checkout', '-q', '-B', 'bad-label', u3_verified)
            Path('shared.py').write_text('val = 7\n')
            bad_lbl = self.commit(bad_subject)
            res = ledger.select_prefix(driver, self.plan, bad_lbl, [src], None, policy={})
            self.assertFalse(res['available'], bad_subject)
            self.assertEqual(res['completed'], {}, bad_subject)

        # Negative 3: trailing (U3) commit touching a protected path or plan mixed with code is refused.
        driver.git('checkout', '-q', '-b', 'protected-fix', u3_verified)
        Path('shared.py').write_text('val = 8\n')
        Path('AGENTS.md').write_text('tampered instructions\n')
        prot_fix = self.commit('fix(core): touch AGENTS.md (U3)')
        bad_prot = ledger.select_prefix(driver, self.plan, prot_fix, [src], None, policy={})
        self.assertFalse(bad_prot['available'])
        self.assertEqual(bad_prot['completed'], {})

        driver.git('checkout', '-q', '-b', 'mixed-plan-code-fix', u3_verified)
        Path('shared.py').write_text('val = 88\n')
        self.plan.write_text(self.plan.read_text() + '\n# sneaky\n')
        mixed_fix = self.commit('fix(core): mix plan and code (U3)')
        bad_mixed = ledger.select_prefix(driver, self.plan, mixed_fix, [src], None, policy={})
        self.assertFalse(bad_mixed['available'])
        self.assertEqual(bad_mixed['completed'], {})

        # Negative 4: trailing 2-parent merge commit with (U3) is refused.
        driver.git('checkout', '-q', '-b', 'side-branch', u3_verified)
        Path('side.py').write_text('side = 1\n')
        side_sha = self.commit('side work (U3)')
        driver.git('checkout', '-q', '-b', 'merge-branch', u3_verified)
        Path('shared.py').write_text('val = 9\n')
        self.commit('mainline edit (U3)')
        driver.git('merge', '--no-ff', '-m', 'merge side into U3 (U3)', side_sha)
        merge_sha = driver.head()
        bad_merge = ledger.select_prefix(driver, self.plan, merge_sha, [src], None, policy={})
        self.assertFalse(bad_merge['available'])
        self.assertEqual(bad_merge['completed'], {})

        # Negative 5a & 5b: unverified commit OR 2-parent merge commit sitting between proof['verified']
        # and source['head'] fails closed EVEN WHEN partial_implementation is populated (real load_source shape).
        driver.git('checkout', '-q', '-b', 'unattr-in-source', u3_verified)
        Path('shared.py').write_text('val = 10\n')
        extra_src_head = self.commit('unverified edit in source')
        for partial_val in (
            None,
            dict(scope='U3', base=u2_clean, head=extra_src_head,
                 receipt={'status': 'blocked', 'done': ['fix'], 'todo': ['verify']}),
        ):
            bad_src_gap = ledger.select_prefix(
                driver, self.plan, extra_src_head,
                [{**src, 'head': extra_src_head, 'partial_implementation': partial_val}],
                None, policy={},
            )
            self.assertFalse(bad_src_gap['available'])
            self.assertEqual(bad_src_gap['completed'], {})

        merge_in_source = ledger.select_prefix(
            driver, self.plan, merge_sha,
            [{**src, 'head': merge_sha,
              'partial_implementation': dict(scope='U3', base=u2_clean, head=merge_sha,
                                             receipt={'status': 'blocked', 'done': ['merge'], 'todo': ['verify']})}],
            None, policy={},
        )
        self.assertFalse(merge_in_source['available'])
        self.assertEqual(merge_in_source['completed'], {})

        # Negative 8: _active_plan rejects supplemental new files with multi-scope or other-module labels.
        for multi_lbl in (
            'fix: helper (U2, U3)',
            'fix: helper (U2/U3)',
            'fix: helper (U2 & U3)',
            'fix(U2, U3): tighten U3 check',
            'fix(U2): align shared helper with U3',
            'fix(u2): align shared helper with U3',
            'fix(U2 - U3): sync shared',
        ):
            driver.git('checkout', '-q', '-B', 'active-multi-scope', u3_verified)
            Path('extra_u3.py').write_text('extra = 1\n')
            multi_sha = self.commit(multi_lbl)
            skip_u2 = {
                **skip,
                'U2': dict(status='skipped_by_human', jump_commit=u2_clean, from_head=fx['base'],
                           authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'}),
            }
            src_skip_u2 = {**src, 'completed': {}, 'skipped': skip_u2, 'reviews': u3_reviews}
            res_multi = ledger.select_prefix(driver, self.plan, multi_sha, [src_skip_u2], None, policy={})
            self.assertFalse(res_multi['available'], multi_lbl)
            self.assertTrue(any(
                e['boundary'] == 'U3:verify' and e['status'] == 'rejected' and e['reason_code'] == 'uncertain_module_scope'
                for e in res_multi['entries']
            ), multi_lbl)

        # Negative 10: unexcluded code commit between u2_clean and next_base is refused.
        driver.git('checkout', '-q', '-b', 'code-before-next-base', u2_clean)
        Path('sneaky_pre_base.py').write_text('s = 1\n')
        sneaky_base = self.commit('unexcluded commit before U3 base')
        Path('shared.py').write_text('val = 20\n')
        u3_after_sneaky = self.commit('implement U3 after sneaky base')
        bad_pre_base_src = {
            **src,
            'head': u3_after_sneaky,
            'scope': {'scope': 'U3', 'base': sneaky_base},
            'artifacts': {
                'verified': ['U3', sneaky_base, u3_after_sneaky],
                'verification': dict(scope='U3', base=sneaky_base, sha=u3_after_sneaky, driver=['git diff --check'],
                                     evidence={'behavior_change': True, 'entries': []}),
            },
            'reviews': [clean_u2],
        }
        bad_pre_base = ledger.select_prefix(driver, self.plan, u3_after_sneaky, [bad_pre_base_src], None, policy={})
        self.assertFalse(bad_pre_base['available'])
        self.assertEqual(bad_pre_base['completed'], {})

    def test_mid_simplify_partial_fallback_and_clean_next_module_boundaries(self):
        fx = self._build_overlapping_u2_u3()
        src, base, log, mod_log = fx['src'], fx['base'], fx['log'], fx['mod_log']
        u2_clean, audit, u3_impl, u3_simp, u3_verified = (
            fx['u2_clean'], fx['audit'], fx['u3_impl'], fx['u3_simp'], fx['u3_verified'],
        )
        clean_u2, u3_ver, u3_patch = fx['clean_u2'], fx['u3_ver'], fx['u3_patch']

        # Positive: mid-simplify stop (impl-verified only, no artifacts['verified'], partial_implementation covers simplify).
        driver.git('checkout', '-q', '-b', 'mid-simplify-stop', u3_simp)
        u3_impl_ver = dict(scope='U3', base=u2_clean, sha=u3_impl, driver=['git diff --check'],
                           evidence={'behavior_change': True, 'entries': []})
        mid_simp_src = {
            **src,
            'head': u3_simp,
            'artifacts': {
                'impl-verified': ['U3', u2_clean, u3_impl],
                'impl-handoff': {'impl_head': u3_impl},
                'verification': u3_impl_ver,
            },
            'reviews': [clean_u2],
            'partial_implementation': dict(scope='U3', base=u2_clean, head=u3_simp,
                                           receipt={'status': 'blocked', 'done': ['impl'], 'todo': ['verify']}),
        }
        ok_mid_simp = ledger.select_prefix(driver, self.plan, u3_simp, [mid_simp_src], None, policy={})
        self.assertTrue(ok_mid_simp['available'])
        self.assertEqual(ok_mid_simp['completed'], {'U2': u2_clean})

        # Negative: mid-simplify fallback refuses trailing (U3) commits above u3_simp.
        driver.git('checkout', '-q', '-b', 'mid-simp-trailing', u3_simp)
        Path('shared.py').write_text('val = 77\n')
        mid_simp_trail = self.commit('fix: trailing edit above mid-simplify (U3)')
        bad_mid_simp = ledger.select_prefix(driver, self.plan, mid_simp_trail, [mid_simp_src], None, policy={})
        self.assertFalse(bad_mid_simp['available'])
        self.assertEqual(bad_mid_simp['completed'], {})

        # Negative: mid-simplify fallback rejects a 2-parent merge commit or protected-path edit inside impl..source_head.
        driver.git('checkout', '-q', '-b', 'mid-simp-side', u3_impl)
        Path('side_simp.py').write_text('s = 1\n')
        side_simp = self.commit('side simplify commit')
        driver.git('checkout', '-q', '-b', 'mid-simp-merge', u3_simp)
        driver.git('merge', '--no-ff', '-m', 'merge into mid-simplify', side_simp)
        mid_simp_merge = driver.head()
        bad_simp_merge = ledger.select_prefix(
            driver, self.plan, mid_simp_merge,
            [{**mid_simp_src, 'head': mid_simp_merge,
              'partial_implementation': {**mid_simp_src['partial_implementation'], 'head': mid_simp_merge}}],
            None, policy={},
        )
        self.assertFalse(bad_simp_merge['available'])
        self.assertEqual(bad_simp_merge['completed'], {})

        driver.git('checkout', '-q', '-b', 'mid-simp-protected', u3_simp)
        Path('AGENTS.md').write_text('tampered during simplify\n')
        mid_simp_prot = self.commit('touch protected path during simplify')
        bad_simp_prot = ledger.select_prefix(
            driver, self.plan, mid_simp_prot,
            [{**mid_simp_src, 'head': mid_simp_prot,
              'partial_implementation': {**mid_simp_src['partial_implementation'], 'head': mid_simp_prot}}],
            None, policy={},
        )
        self.assertFalse(bad_simp_prot['available'])
        self.assertEqual(bad_simp_prot['completed'], {})

        # Negative: when next_scope is already clean (including post-advance unrotated scope), trailing (U3) commits are refused.
        driver.git('checkout', '-q', '-b', 'clean-next-trailing', audit)
        Path('u3_only.py').write_text('only = 1\n')
        u3_clean_rev = self.commit('implement U3 cleanly on disjoint file')
        log.write_text(log.read_text() + '\n## U3 clean\n')
        u3_clean = self.commit('code review (U3): no findings')
        Path('shared.py').write_text('val = 999\n')
        trailing_after_clean = self.commit('fix: tweak shared after both clean (U3)')
        u3_clean_patch = ledger.patch_summary(driver, audit, u3_clean_rev, ledger.review_exclusions(self.plan))['sha256']
        clean_u3 = dict(
            scope='U3', outcome='clean', round=1, base=audit, reviewed=u3_clean_rev, commit=u3_clean,
            patch_sha256=u3_clean_patch,
            verification=dict(scope='U3', base=audit, sha=u3_clean_rev, driver=['git diff --check']),
            report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
        )
        both_clean_src = {
            **src,
            'head': u3_clean,
            'completed': {'U2': u2_clean, 'U3': u3_clean},
            'scope': None,
            'artifacts': {},
            'reviews': [clean_u2, clean_u3],
            'partial_implementation': None,
        }
        bad_after_clean = ledger.select_prefix(driver, self.plan, trailing_after_clean, [both_clean_src], None, policy={})
        self.assertFalse(bad_after_clean['available'])
        self.assertEqual(bad_after_clean['completed'], {})

        both_clean_unrotated = {
            **both_clean_src,
            'scope': {'scope': 'U3', 'base': audit},
            'artifacts': {
                'verified': ['U3', audit, u3_clean_rev],
                'verification': dict(scope='U3', base=audit, sha=u3_clean_rev, driver=['git diff --check'],
                                     evidence={'behavior_change': True, 'entries': []}),
                'clean': ['U3', audit, u3_clean],
            },
        }
        bad_unrotated = ledger.select_prefix(driver, self.plan, trailing_after_clean, [both_clean_unrotated], None, policy={})
        self.assertFalse(bad_unrotated['available'])
        self.assertEqual(bad_unrotated['completed'], {})

        # Positive & Negative: plan-only + multi-hop journal-only adoption audit commits in proof_tip..source_head
        # are allowed; non-journal edit on audit commit is refused.
        driver.git('checkout', '-q', '-b', 'plan-and-audit-in-tail', u3_verified)
        log.write_text(log.read_text() + '\n## U3 overlapping clean\n')
        u3_clean_ov = self.commit('code review (U3): no findings')
        self.plan.write_text(self.plan.read_text().replace('- D2: bounds rule', '- D2: bounds rule\n- D3: audit note'))
        plan_tail = self.commit('revise shared plan before final adoption audit')
        log.write_text(log.read_text() + '\n## Adopt prior run progress f0e1d2c3b4a5f0e1d2c3b4a5\n')
        mod_log.write_text(mod_log.read_text() + '\n# audit 1\n')
        self.commit('execute-plan: adopt prior run progress f0e1d2c3b4a5f0e1d2c3b4a5')
        log.write_text(log.read_text() + '\n## Adopt prior run progress 0a1b2c3d4e5f0a1b2c3d4e5f\n')
        mod_log.write_text(mod_log.read_text() + '\n# audit 2\n')
        audit_tail = self.commit('execute-plan: adopt prior run progress 0a1b2c3d4e5f0a1b2c3d4e5f')
        clean_u3_ov = dict(
            scope='U3', outcome='clean', round=1, base=u2_clean, reviewed=u3_verified, commit=u3_clean_ov,
            patch_sha256=u3_patch, verification=u3_ver,
            report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
        )
        src_audit_tail = {
            **src,
            'head': audit_tail,
            'rev': plan_tail,
            'plan_result': dict(head=plan_tail, outcome='accepted_by_human'),
            'partition': dict(reviewed_sha=plan_tail, partition_sha=audit_tail, historical_base=base, modules=self.groups),
            'completed': {'U2': u2_clean, 'U3': u3_clean_ov},
            'scope': None,
            'artifacts': {},
            'reviews': [clean_u2, clean_u3_ov],
        }
        ok_audit_tail = ledger.select_prefix(driver, self.plan, audit_tail, [src_audit_tail], None, policy={})
        self.assertTrue(ok_audit_tail['available'])
        self.assertEqual(ok_audit_tail['completed'], {'U2': u2_clean, 'U3': u3_clean_ov})
        self.assertEqual(ok_audit_tail['next_stage'], 'final:review')

        driver.git('checkout', '-q', '-b', 'bad-audit-in-tail', plan_tail)
        log.write_text(log.read_text() + '\n## Adopt prior run progress f0e1d2c3b4a5f0e1d2c3b4a5\n')
        Path('sneaky.py').write_text('x = 1\n')
        bad_audit_tail = self.commit('execute-plan: adopt prior run progress f0e1d2c3b4a5f0e1d2c3b4a5')
        bad_audit_res = ledger.select_prefix(
            driver, self.plan, bad_audit_tail,
            [{**src_audit_tail, 'head': bad_audit_tail,
              'partition': dict(reviewed_sha=plan_tail, partition_sha=bad_audit_tail, historical_base=base, modules=self.groups)}],
            None, policy={},
        )
        self.assertFalse(bad_audit_res['available'])
        self.assertEqual(bad_audit_res['completed'], {})

    def test_skipped_modules_before_and_after_overlapping_next_module(self):
        log, mod_log = ledger.wc.plan_journal_paths(self.plan)
        five_plan = '## Decisions\n\n- D1: initial\n\n' + self.plan.read_text() + '### U4. Fourth\nFour.\n'
        self.plan.write_text(five_plan)
        base5 = self.commit('five-unit plan')

        # Part A: skipped U2 sitting between clean U1 and overlapping verified U3 (U1:clean -> U2:skip -> U3:overlapping).
        groups_a = [dict(refs=[u], reason='scope', acceptance=f'check {u}') for u in ('U1', 'U2', 'U3')]
        plan_a = '### U1. First\nOne.\n### U2. Second\nTwo.\n### U3. Third\nThree.\n'
        driver.git('checkout', '-q', '-b', 'skip-between-clean-and-next', base5)
        self.plan.write_text(plan_a)
        base_a = self.commit('three-unit plan')
        Path('shared.py').write_text('val = 1\n')
        u1_v = self.commit('implement U1')
        log.write_text('U1 clean\n')
        u1_c = self.commit('code review (U1): no findings')
        log.write_text(log.read_text() + '\n## jump U2\n')
        mod_log.write_text('u2 skipped\n')
        u2_jump = self.commit('execute-plan: jump to U3 (skipped_by_human)')
        Path('shared.py').write_text('val = 2\n')
        u3_v = self.commit('implement U3 overlapping U1')
        Path('shared.py').write_text('val = 3\n')
        u3_fix = self.commit('fix(core): tighten U3 check (U3)')
        u1_p = ledger.patch_summary(driver, base_a, u1_v, ledger.journal_paths(self.plan))['sha256']
        src_a = dict(
            id='src-skip-between', version='0.11.4', head=u3_v, rev=base_a, review_policy={},
            plan_result=dict(head=base_a, outcome='accepted_by_human'),
            partition=dict(reviewed_sha=base_a, partition_sha=base_a, modules=groups_a),
            completed={'U1': u1_c},
            skipped={'U2': dict(status='skipped_by_human', jump_commit=u2_jump, from_head=u1_c,
                                authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'skip U2'})},
            scope={'scope': 'U3', 'base': u2_jump},
            artifacts={
                'verified': ['U3', u2_jump, u3_v],
                'verification': dict(scope='U3', base=u2_jump, sha=u3_v, driver=['git diff --check'],
                                     evidence={'behavior_change': True, 'entries': []}),
            },
            reviews=[dict(
                scope='U1', outcome='clean', round=1, base=base_a, reviewed=u1_v, commit=u1_c,
                patch_sha256=u1_p,
                verification=dict(scope='U1', base=base_a, sha=u1_v, driver=['git diff --check']),
                report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
            )],
            partial_implementation=None,
        )
        ok_between = ledger.select_prefix(driver, self.plan, u3_fix, [src_a], None, policy={})
        self.assertTrue(ok_between['available'])
        self.assertEqual(ok_between['completed'], {'U1': u1_c})
        self.assertEqual(set(ok_between['skipped']), {'U2'})
        self.assertEqual([r['scope'] for r in ok_between['recheck']], ['U1'])
        self.assertEqual(ok_between['active']['scope'], 'U3')
        self.assertEqual(ok_between['active']['imports'], [u3_fix])

        # Part B: journal-only skipped jump_commit inside proof_tip..source_head is allowed,
        # while an unrecorded journal commit or a jump touching non-journal files drops U2.
        driver.git('checkout', '-q', '-b', 'skip-jump-in-tail', base5)
        Path('shared.py').write_text('val = 1\n')
        u2_v5 = self.commit('implement U2 on five-unit plan')
        log.write_text('U2 clean review\n')
        u2_c5 = self.commit('code review (U2): no findings')
        Path('shared.py').write_text('val = 2\n')
        u3_v5 = self.commit('implement U3 overlapping shared.py')
        log.write_text(log.read_text() + '\n## U3 clean\n')
        u3_c5 = self.commit('code review (U3): no findings')
        log.write_text(log.read_text() + '\n## jump U4\n')
        mod_log.write_text('u4 skipped\n')
        u4_skip_ok = self.commit('execute-plan: jump to final-plan:review (skipped_by_human)')
        groups5 = [*self.groups, dict(refs=['U4'], reason='scope', acceptance='check U4')]
        part5 = dict(reviewed_sha=base5, partition_sha=base5, modules=groups5)
        skip5 = {
            **{u: dict(status='skipped_by_human', jump_commit=base5, from_head=base5,
                       authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'})
               for u in ('U1', 'U5')},
            'U4': dict(status='skipped_by_human', jump_commit=u4_skip_ok, from_head=u3_c5,
                       authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'defer U4'}),
        }
        u2_p5 = ledger.patch_summary(driver, base5, u2_v5, ledger.journal_paths(self.plan))['sha256']
        u3_p5 = ledger.patch_summary(driver, u2_c5, u3_v5, ledger.journal_paths(self.plan))['sha256']
        src5 = dict(
            id='src-skip-tail', version='0.11.4', head=u4_skip_ok, rev=base5, review_policy={},
            plan_result=dict(head=base5, outcome='accepted_by_human'), partition=part5,
            completed={'U2': u2_c5, 'U3': u3_c5}, skipped=skip5, scope=None, artifacts={},
            reviews=[
                dict(scope='U2', outcome='clean', round=1, base=base5, reviewed=u2_v5, commit=u2_c5,
                     patch_sha256=u2_p5,
                     verification=dict(scope='U2', base=base5, sha=u2_v5, driver=['git diff --check']),
                     report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean')),
                dict(scope='U3', outcome='clean', round=1, base=u2_c5, reviewed=u3_v5, commit=u3_c5,
                     patch_sha256=u3_p5,
                     verification=dict(scope='U3', base=u2_c5, sha=u3_v5, driver=['git diff --check']),
                     report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean')),
            ],
            partial_implementation=None,
        )
        ok_skip_tail = ledger.select_prefix(driver, self.plan, u4_skip_ok, [src5], None, policy={})
        self.assertTrue(ok_skip_tail['available'])
        self.assertEqual(ok_skip_tail['completed'], {'U2': u2_c5, 'U3': u3_c5})
        self.assertEqual(set(ok_skip_tail['skipped']), {'U1', 'U5', 'U4'})

        unrecorded_skip_src = {**src5, 'skipped': {k: v for k, v in skip5.items() if k != 'U4'}}
        bad_unrec_skip = ledger.select_prefix(driver, self.plan, u4_skip_ok, [unrecorded_skip_src], None, policy={})
        self.assertEqual(bad_unrec_skip['completed'], {})
        self.assertNotEqual(bad_unrec_skip['next_stage'], 'final:review')

        driver.git('checkout', '-q', '-b', 'bad-skip-jump-in-tail', u3_c5)
        log.write_text(log.read_text() + '\n## jump U4\n')
        Path('sneaky_jump.py').write_text('x = 1\n')
        u4_skip_bad = self.commit('execute-plan: jump to final-plan:review (skipped_by_human)')
        bad_jump_src = {
            **src5, 'head': u4_skip_bad,
            'skipped': {**skip5, 'U4': {**skip5['U4'], 'jump_commit': u4_skip_bad}},
        }
        bad_jump_res = ledger.select_prefix(driver, self.plan, u4_skip_bad, [bad_jump_src], None, policy={})
        self.assertEqual(bad_jump_res['completed'], {})
        self.assertFalse(bad_jump_res['available'])

    def test_subject_attributes_scope_boundaries_and_grouped_scopes(self):
        # Hyphenated deliverable scope sharing another scope's prefix (auth / auth-middleware).
        self.assertTrue(overlap.subject_attributes_scope(
            'fix(auth-middleware): tighten check', 'auth-middleware', other_scopes=('auth',),
        ))
        self.assertFalse(overlap.subject_attributes_scope(
            'fix(auth): align with auth-middleware', 'auth-middleware', other_scopes=('auth',),
        ))
        self.assertFalse(overlap.subject_attributes_scope(
            'fix(auth-middleware): tighten check', 'auth', other_scopes=('auth-middleware',),
        ))

        # Delimiter guard rejects multi-label subjects joined with non-partition tokens.
        for bad_multi in (
            'fix(U3, U99): update',
            'fix(U3/other): update',
            'fix(U3 + other): update',
            'fix(U3-other): update',
            'fix(U3 - other): update',
            'fix(other - U3): update',
            'fix(U3 & other): update',
            'fix(U3; other): update',
            'fix(U3 | other): update',
        ):
            self.assertFalse(overlap.subject_attributes_scope(bad_multi, 'U3', other_scopes=('U2',)), bad_multi)

        # Grouped multi-unit scope (U2,U3) accepts single-scope attribution and rejects other units.
        grouped_part = {'modules': [{'refs': ['U1']}, {'refs': ['U2', 'U3']}, {'refs': ['U4']}]}
        grouped_others = overlap.other_scope_tokens(grouped_part, 'U2,U3')
        self.assertTrue(overlap.subject_attributes_scope(
            'fix(U2,U3): tighten shared helper', 'U2,U3', other_scopes=grouped_others,
        ))
        self.assertFalse(overlap.subject_attributes_scope(
            'fix(U1): align with U2,U3', 'U2,U3', other_scopes=grouped_others,
        ))

        # Lowercase conventional-commit header matching another capitalized or slash-bearing deliverable scope is rejected.
        for bad_hdr, sc, others in (
            ('fix(auth): align shared helper with Billing', 'Billing', ('Auth',)),
            ('fix(auth)!: breaking tweak for Billing', 'Billing', ('Auth',)),
            ('fix(auth and billing): align Billing', 'Billing', ('Auth',)),
            ('fix(auth billing): align Billing', 'Billing', ('Auth',)),
            ('fix(api/v2): align with Api/V1', 'Api/V1', ('Api/V2',)),
        ):
            self.assertFalse(overlap.subject_attributes_scope(bad_hdr, sc, other_scopes=others), bad_hdr)
        self.assertTrue(overlap.subject_attributes_scope(
            'fix(billing): tighten Billing check', 'Billing', other_scopes=('Auth',),
        ))

    def test_multi_module_chain_and_final_plan_review_after_overlapping_clean_modules(self):
        log, _ = ledger.wc.plan_journal_paths(self.plan)
        plan3 = '### U1. First\nOne.\n### U2. Second\nTwo.\n### U3. Third\nThree.\n'
        groups3 = [dict(refs=[u], reason='scope', acceptance=f'check {u}') for u in ('U1', 'U2', 'U3')]
        self.plan.write_text(plan3)
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}}\n'
        )
        base3 = self.commit('three-unit plan')
        Path('shared.py').write_text('val = 1\n')
        u1_v = self.commit('implement U1')
        log.write_text('U1 clean\n')
        u1_c = self.commit('code review (U1): no findings')
        Path('shared.py').write_text('val = 2\n')
        u2_v = self.commit('implement U2 overlapping U1')
        log.write_text(log.read_text() + '\n## U2 clean\n')
        u2_c = self.commit('code review (U2): no findings')
        Path('u3.py').write_text('u3 = 1\n')
        u3_v = self.commit('implement U3 after overlapping clean U1+U2')
        Path('u3.py').write_text('u3 = 2\n')
        u3_fix = self.commit('fix(core): tighten U3 check (U3)')

        u1_p = ledger.patch_summary(driver, base3, u1_v, ledger.journal_paths(self.plan))['sha256']
        u2_p = ledger.patch_summary(driver, u1_c, u2_v, ledger.journal_paths(self.plan))['sha256']
        clean_u1 = dict(scope='U1', outcome='clean', round=1, base=base3, reviewed=u1_v, commit=u1_c,
                        patch_sha256=u1_p,
                        verification=dict(scope='U1', base=base3, sha=u1_v, driver=['git diff --check']),
                        report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'))
        clean_u2 = dict(scope='U2', outcome='clean', round=1, base=u1_c, reviewed=u2_v, commit=u2_c,
                        patch_sha256=u2_p,
                        verification=dict(scope='U2', base=u1_c, sha=u2_v, driver=['git diff --check']),
                        report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'))
        part3 = dict(reviewed_sha=base3, partition_sha=base3, modules=groups3)

        # Positive 1: 3-module chain (U1 clean + U2 clean overlapping shared.py + U3 verified + trailing U3 fix).
        src_chain = dict(
            id='src-3mod', version='0.11.4', head=u3_v, rev=base3, review_policy={},
            plan_result=dict(head=base3, outcome='accepted_by_human'), partition=part3,
            completed={'U1': u1_c, 'U2': u2_c}, skipped={}, scope={'scope': 'U3', 'base': u2_c},
            artifacts={
                'verified': ['U3', u2_c, u3_v],
                'verification': dict(scope='U3', base=u2_c, sha=u3_v, driver=['git diff --check'],
                                     evidence={'behavior_change': True, 'entries': []}),
            },
            reviews=[clean_u1, clean_u2],
            partial_implementation=None,
        )
        ok_chain = ledger.select_prefix(driver, self.plan, u3_fix, [src_chain], None, policy={})
        self.assertTrue(ok_chain['available'])
        self.assertEqual(ok_chain['completed'], {'U1': u1_c, 'U2': u2_c})
        self.assertEqual(ok_chain['active']['scope'], 'U3')
        self.assertEqual(ok_chain['active']['imports'], [u3_fix])

        # Positive 2 & Negative: recorded final-plan review fix after overlapping clean U1+U2+U3 is allowed,
        # while an unrecorded code commit after the last clean module U3 is refused.
        driver.git('checkout', '-q', '-b', 'final-plan-after-overlap', u3_v)
        log.write_text(log.read_text() + '\n## U3 clean\n')
        u3_c = self.commit('code review (U3): no findings')
        u3_p = ledger.patch_summary(driver, u2_c, u3_v, ledger.journal_paths(self.plan))['sha256']
        clean_u3 = dict(scope='U3', outcome='clean', round=1, base=u2_c, reviewed=u3_v, commit=u3_c,
                        patch_sha256=u3_p,
                        verification=dict(scope='U3', base=u2_c, sha=u3_v, driver=['git diff --check']),
                        report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'))
        Path('shared.py').write_text('val = 99\n')
        Path('u3.py').write_text('u3 = 99\n')
        log.write_text(log.read_text() + '\n## final-plan fix\n')
        final_fix = self.commit('code review (final-plan): apply findings')
        final_rev = dict(scope='final-plan', outcome='fixed', round=1, base=base3, reviewed=u3_c, commit=final_fix,
                         report=dict(coverage_complete=True, blockers=[], findings=['final fix'], summary='fixed'))
        src_final = {
            **src_chain, 'head': final_fix, 'completed': {'U1': u1_c, 'U2': u2_c, 'U3': u3_c},
            'scope': None, 'artifacts': {}, 'reviews': [clean_u1, clean_u2, clean_u3, final_rev],
        }
        ok_final = ledger.select_prefix(driver, self.plan, final_fix, [src_final], None, policy={})
        self.assertTrue(ok_final['available'])
        self.assertEqual(ok_final['completed'], {'U1': u1_c, 'U2': u2_c, 'U3': u3_c})
        self.assertEqual(ok_final['next_stage'], 'final:review')

        # Negative: unrecorded overlapping edit touching ONLY U3's file (u3.py) directly exercises
        # the post-loop final-plan branch and drops U3 while keeping non-overlapping U1+U2 clean.
        driver.git('checkout', '-q', '-b', 'unrec-last-module-overlap', u3_c)
        Path('u3.py').write_text('u3 = 101\n')
        unrec_u3_edit = self.commit('unrecorded edit on last clean module U3')
        src_unrec_u3 = {
            **src_chain, 'head': unrec_u3_edit, 'completed': {'U1': u1_c, 'U2': u2_c, 'U3': u3_c},
            'scope': None, 'artifacts': {}, 'reviews': [clean_u1, clean_u2, clean_u3],
        }
        bad_unrec_u3 = ledger.select_prefix(driver, self.plan, unrec_u3_edit, [src_unrec_u3], None, policy={})
        self.assertNotIn('U3', bad_unrec_u3['completed'])
        self.assertFalse(overlap.commits_only_next_module_and_plan(
            driver, self.plan, src_unrec_u3, 'U3', u3_c, unrec_u3_edit,
        ))
        self.assertTrue(overlap.commits_only_next_module_and_plan(
            driver, self.plan, src_final, 'U3', u3_c, final_fix,
        ))

        # Negative: unrecorded overlapping edit on shared.py after last clean module U3 drops U1+U2+U3.
        src_unrec_final = {**src_final, 'reviews': [clean_u1, clean_u2, clean_u3]}
        bad_unrec_final = ledger.select_prefix(driver, self.plan, final_fix, [src_unrec_final], None, policy={})
        self.assertFalse(bad_unrec_final['available'])
        self.assertEqual(bad_unrec_final['completed'], {})

        # Positive 3 & Negative: plan-review (<plan>-review.md) commit after final-plan review is allowed,
        # and runtime-only skills-lock.json bump in source_head..head (alongside (U3) fix) is allowed while
        # tampered skills-lock.json fails closed.
        plan_rev_log = self.plan.with_name(self.plan.stem + '-review.md')
        driver.git('checkout', '-q', '-b', 'plan-review-and-pin-tail', final_fix)
        plan_rev_log.write_text('Plan review notes\n')
        after_plan_rev = self.commit('plan review: record notes')
        ok_plan_rev = ledger.select_prefix(driver, self.plan, after_plan_rev, [src_final], None, policy={})
        self.assertTrue(ok_plan_rev['available'])
        self.assertEqual(ok_plan_rev['completed'], {'U1': u1_c, 'U2': u2_c, 'U3': u3_c})

        driver.git('checkout', '-q', '-b', 'pin-bump-tail', u3_fix)
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}}}\n'
        )
        pin_bump = self.commit('chore: bump execute-plan runtime pin')
        ok_pin = ledger.select_prefix(driver, self.plan, pin_bump, [src_chain], None, policy={})
        self.assertTrue(ok_pin['available'])
        self.assertEqual(ok_pin['completed'], {'U1': u1_c, 'U2': u2_c})
        self.assertEqual(ok_pin['active']['imports'], [u3_fix, pin_bump])

        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"evil/repo","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"cccccccccccccccccccccccccccccccccccccccc"}}}\n'
        )
        bad_pin = self.commit('chore: tamper skills-lock source')
        bad_pin_res = ledger.select_prefix(driver, self.plan, bad_pin, [src_chain], None, policy={})
        self.assertFalse(bad_pin_res['available'])
        self.assertEqual(bad_pin_res['completed'], {})

        # Positive 4: runtime-only skills-lock.json pin bump inside proof_tip..source_head (before adoption audit &
        # final-plan review fix) survives chained adoption, while a pure partial_implementation rejects trailing pin bumps.
        driver.git('checkout', '-q', '-b', 'pin-inside-final-tail', u3_c)
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"dddddddddddddddddddddddddddddddddddddddd"}}}\n'
        )
        self.commit('chore: bump pin before final-plan adoption')
        log.write_text(log.read_text() + '\n## Adopt prior run progress d0e1f2a3b4c5d0e1f2a3b4c5\n')
        self.commit('execute-plan: adopt prior run progress d0e1f2a3b4c5d0e1f2a3b4c5')
        Path('shared.py').write_text('val = 100\n')
        log.write_text(log.read_text() + '\n## final-plan fix after pin\n')
        final_after_pin = self.commit('code review (final-plan): apply findings')
        final_pin_rev = dict(scope='final-plan', outcome='fixed', round=1, base=base3, reviewed=u3_c,
                             commit=final_after_pin,
                             report=dict(coverage_complete=True, blockers=[], findings=['final fix'], summary='fixed'))
        src_pin_in_tail = {
            **src_final, 'head': final_after_pin,
            'reviews': [clean_u1, clean_u2, clean_u3, final_pin_rev],
        }
        ok_pin_in_tail = ledger.select_prefix(driver, self.plan, final_after_pin, [src_pin_in_tail], None, policy={})
        self.assertTrue(ok_pin_in_tail['available'])
        self.assertEqual(ok_pin_in_tail['completed'], {'U1': u1_c, 'U2': u2_c, 'U3': u3_c})

        # Negative: pure partial_implementation (no proof) matches _partial_active_plan and rejects trailing pin bumps.
        driver.git('checkout', '-q', '-b', 'pure-partial-pin-bump', u2_c)
        Path('shared.py').write_text('val = 50\n')
        u3_partial_head = self.commit('wip partial U3')
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"}}}\n'
        )
        partial_pin = self.commit('chore: bump pin above pure partial')
        pure_partial_src = {
            **src_chain, 'head': u3_partial_head, 'artifacts': {}, 'scope': {'scope': 'U3', 'base': u2_c},
            'partial_implementation': dict(scope='U3', base=u2_c, head=u3_partial_head,
                                           receipt={'status': 'blocked', 'done': ['wip'], 'todo': ['finish']}),
        }
        self.assertFalse(overlap.commits_only_next_module_and_plan(
            driver, self.plan, pure_partial_src, 'U2', u2_c, partial_pin,
        ))

        # Positive 5: chained adoption at final:review carries prior final-plan fix review commits across hops
        # (Run A final_fix -> Run B adopts & stops at audit_b -> Run C adopts Run B without dropping U1/U2/U3).
        self.assertEqual(ok_final['active']['final_review_commits'], [final_fix])
        driver.git('checkout', '-q', '-b', 'chained-final-fix-hop', final_fix)
        log.write_text(log.read_text() + '\n## Adopt prior run progress e1f2a3b4c5d6e1f2a3b4c5d6\n')
        audit_after_final = self.commit('execute-plan: adopt prior run progress e1f2a3b4c5d6e1f2a3b4c5d6')
        src_run_b_final = {
            **src_final, 'head': audit_after_final,
            'reviews': [clean_u1, clean_u2, clean_u3],
            'carried_final_review_commits': ok_final['active']['final_review_commits'],
        }
        ok_chained_final = ledger.select_prefix(driver, self.plan, audit_after_final, [src_run_b_final], None, policy={})
        self.assertTrue(ok_chained_final['available'])
        self.assertEqual(ok_chained_final['completed'], {'U1': u1_c, 'U2': u2_c, 'U3': u3_c})
        self.assertEqual(ok_chained_final['active']['final_review_commits'], [final_fix])

        # Positive 6: recovery after a failed adoption audit commit on top of verified U3 followed by a (U3) fix commit.
        driver.git('checkout', '-q', '-b', 'failed-audit-recovery', u3_v)
        log.write_text(log.read_text() + '\n## Adopt prior run progress f1e2d3c4b5a6f1e2d3c4b5a6\n')
        self.commit('execute-plan: adopt prior run progress f1e2d3c4b5a6f1e2d3c4b5a6')
        Path('shared.py').write_text('val = 88\n')
        recovery_fix = self.commit('fix(core): recover failed adoption check (U3)')
        ok_recovery = ledger.select_prefix(driver, self.plan, recovery_fix, [src_chain], None, policy={})
        self.assertTrue(ok_recovery['available'])
        self.assertEqual(ok_recovery['completed'], {'U1': u1_c, 'U2': u2_c})
        self.assertEqual(ok_recovery['active']['imports'], [recovery_fix])

        # Positive 7 & Negative: runtime-only skills-lock.json pin bump above last clean module U3 before any
        # final-plan review commit is accepted; an unrecorded code commit alongside a valid final-plan review is refused.
        driver.git('checkout', '-q', '-b', 'pin-bump-after-last-clean', u3_c)
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"ffffffffffffffffffffffffffffffffffffffff"}}}\n'
        )
        pin_after_u3 = self.commit('chore: bump pin before final review')
        src_u3_only_clean = {
            **src_chain, 'head': u3_c, 'completed': {'U1': u1_c, 'U2': u2_c, 'U3': u3_c},
            'scope': None, 'artifacts': {}, 'reviews': [clean_u1, clean_u2, clean_u3],
        }
        self.assertTrue(overlap.commits_only_next_module_and_plan(
            driver, self.plan, src_u3_only_clean, 'U3', u3_c, pin_after_u3,
        ))
        driver.git('checkout', '-q', '-b', 'final-fix-plus-unrec', final_fix)
        Path('u3.py').write_text('u3 = 102\n')
        mixed_final_head = self.commit('sneaky edit after recorded final-plan fix')
        self.assertFalse(overlap.commits_only_next_module_and_plan(
            driver, self.plan, {**src_final, 'head': mixed_final_head}, 'U3', u3_c, mixed_final_head,
        ))

        # Positive 8 & Negative: runtime-only skills-lock.json pin bump between U1's clean commit and U2's base
        # preserves both U1 and U2 (and allows starting U2:implement), whereas a tampered skills-lock.json fails closed.
        driver.git('checkout', '-q', '-b', 'inter-module-pin-bump', u1_c)
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"1111111111111111111111111111111111111111"}}}\n'
        )
        u2_pin_base = self.commit('chore: bump pin between U1 and U2')
        src_before_u2 = {
            **src_chain, 'head': u1_c, 'completed': {'U1': u1_c}, 'scope': None, 'artifacts': {},
            'reviews': [clean_u1],
        }
        ok_before_u2 = ledger.select_prefix(driver, self.plan, u2_pin_base, [src_before_u2], None, policy={})
        self.assertTrue(ok_before_u2['available'])
        self.assertEqual(ok_before_u2['completed'], {'U1': u1_c})
        self.assertEqual(ok_before_u2['next_stage'], 'U2:implement')
        Path('shared.py').write_text('val = 21\n')
        Path('u2.py').write_text('u2 = 21\n')
        u2_after_pin = self.commit('feat(U2): overlap shared after pin bump')
        ver_u2_after_pin = dict(scope='U2', base=u2_pin_base, sha=u2_after_pin, driver=['git diff --check'],
                                reported=[], evidence={'behavior_change': False})
        src_u2_after_pin = {
            **src_before_u2, 'head': u2_after_pin,
            'scope': {'scope': 'U2', 'base': u2_pin_base},
            'artifacts': {'verified': ['U2', u2_pin_base, u2_after_pin], 'verification': ver_u2_after_pin},
        }
        ok_u2_after_pin = ledger.select_prefix(driver, self.plan, u2_after_pin, [src_u2_after_pin], None, policy={})
        self.assertTrue(ok_u2_after_pin['available'])
        self.assertEqual(ok_u2_after_pin['completed'], {'U1': u1_c})
        self.assertEqual(ok_u2_after_pin['active']['scope'], 'U2')
        driver.git('checkout', '-q', '-b', 'inter-module-bad-pin', u1_c)
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"evil/fork","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"2222222222222222222222222222222222222222"}}}\n'
        )
        u2_bad_pin_base = self.commit('chore: tamper pin between U1 and U2')
        bad_before_u2 = ledger.select_prefix(driver, self.plan, u2_bad_pin_base, [src_before_u2], None, policy={})
        self.assertFalse(bad_before_u2['available'])
        Path('shared.py').write_text('val = 22\n')
        u2_after_bad_pin = self.commit('feat(U2): overlap after tampered pin')
        ver_u2_bad = dict(scope='U2', base=u2_bad_pin_base, sha=u2_after_bad_pin, driver=['git diff --check'],
                          reported=[], evidence={'behavior_change': False})
        src_u2_bad = {
            **src_before_u2, 'head': u2_after_bad_pin,
            'scope': {'scope': 'U2', 'base': u2_bad_pin_base},
            'artifacts': {'verified': ['U2', u2_bad_pin_base, u2_after_bad_pin], 'verification': ver_u2_bad},
        }
        bad_u2_res = ledger.select_prefix(driver, self.plan, u2_after_bad_pin, [src_u2_bad], None, policy={})
        self.assertFalse(bad_u2_res['available'])
        self.assertEqual(bad_u2_res['completed'], {})

        # Positive 9: capped --to final:review#1 adoption on a multi-round final-plan run preserves all ancestor
        # final-plan review commits in active['final_review_commits'] while capping used_rounds, so a subsequent
        # chained adoption retains overlapping completed modules.
        driver.git('checkout', '-q', '-b', 'capped-final-review-chain', final_fix)
        Path('u3.py').write_text('u3 = 200\n')
        log.write_text(log.read_text() + '\n## final-plan fix round 2\n')
        final_fix_2 = self.commit('code review (final-plan): apply findings')
        final_rev_2 = dict(scope='final-plan', outcome='fixed', round=2, base=base3, reviewed=final_fix,
                           commit=final_fix_2,
                           report=dict(coverage_complete=True, blockers=[], findings=['final fix 2'], summary='fixed'))
        src_two_finals = {
            **src_final, 'head': final_fix_2,
            'reviews': [clean_u1, clean_u2, clean_u3, final_rev, final_rev_2],
        }
        capped_res = ledger.select_prefix(driver, self.plan, final_fix_2, [src_two_finals], 'final:review#1', policy={})
        self.assertTrue(capped_res['available'])
        self.assertEqual(capped_res['completed'], {'U1': u1_c, 'U2': u2_c, 'U3': u3_c})
        self.assertEqual(capped_res['active']['used_rounds'], 1)
        self.assertEqual(capped_res['active']['final_review_commits'], [final_fix, final_fix_2])
        log.write_text(log.read_text() + '\n## Adopt prior run progress 0123456789abcdef01234567\n')
        audit_capped = self.commit('execute-plan: adopt prior run progress 0123456789abcdef01234567')
        src_after_capped = {
            **src_two_finals, 'head': audit_capped,
            'reviews': [clean_u1, clean_u2, clean_u3],
            'carried_final_review_commits': capped_res['active']['final_review_commits'],
        }
        chained_after_capped = ledger.select_prefix(driver, self.plan, audit_capped, [src_after_capped], None, policy={})
        self.assertTrue(chained_after_capped['available'])
        self.assertEqual(chained_after_capped['completed'], {'U1': u1_c, 'U2': u2_c, 'U3': u3_c})
        self.assertEqual(chained_after_capped['active']['final_review_commits'], [final_fix, final_fix_2])

        # Positive 10 & Negative: a clean module whose own patch already included skills-lock.json survives an
        # inter-module runtime-only skills-lock.json pin bump before the next module starts, while a tampered
        # skills-lock.json or unattributed code commit in that window fails closed.
        driver.git('checkout', '-q', '-b', 'clean-mod-with-pin-in-patch', base3)
        Path('shared.py').write_text('val = 300\n')
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"3333333333333333333333333333333333333333"}}}\n'
        )
        u1_pin_rev = self.commit('feat(U1): include runtime pin in U1')
        log.write_text('# Review\n## U1 clean with pin\n')
        u1_pin_clean = self.commit('code review (U1): no findings')
        clean_u1_pin = dict(
            scope='U1', outcome='clean', round=1, base=base3, reviewed=u1_pin_rev, commit=u1_pin_clean,
            patch_sha256=ledger.patch_summary(driver, base3, u1_pin_rev, ledger.journal_paths(self.plan))['sha256'],
            verification={'driver': ['git diff --check'], 'reported': []},
            report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
        )
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"daotl/agent-skills","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"4444444444444444444444444444444444444444"}}}\n'
        )
        inter_pin_head = self.commit('chore: bump pin before U2 starts')
        src_u1_pin = {
            **src_before_u2, 'head': u1_pin_clean, 'completed': {'U1': u1_pin_clean}, 'reviews': [clean_u1_pin],
        }
        ok_u1_pin = ledger.select_prefix(driver, self.plan, inter_pin_head, [src_u1_pin], None, policy={})
        self.assertTrue(ok_u1_pin['available'])
        self.assertEqual(ok_u1_pin['completed'], {'U1': u1_pin_clean})
        self.assertEqual(ok_u1_pin['next_stage'], 'U2:implement')
        Path('skills-lock.json').write_text(
            '{"skills":{"execute-plan":{"source":"evil/fork","sourceType":"github",'
            '"skillPath":"skills/execute-plan/SKILL.md","commit":"5555555555555555555555555555555555555555"}}}\n'
        )
        tampered_inter_pin = self.commit('chore: tamper pin before U2 starts')
        self.assertFalse(overlap.commits_only_next_module_and_plan(
            driver, self.plan, src_u1_pin, 'U1', u1_pin_clean, tampered_inter_pin,
        ))
        bad_u1_pin = ledger.select_prefix(driver, self.plan, tampered_inter_pin, [src_u1_pin], None, policy={})
        self.assertEqual(bad_u1_pin['completed'], {})
        self.assertEqual(bad_u1_pin['next_stage'], 'U1:verify')
        Path('rogue.py').write_text('x = 1\n')
        rogue_after_u1_pin = self.commit('unattributed rogue file before U2 starts')
        bad_rogue = ledger.select_prefix(driver, self.plan, rogue_after_u1_pin, [src_u1_pin], None, policy={})
        self.assertFalse(bad_rogue['available'])
        self.assertEqual(bad_rogue['completed'], {})
