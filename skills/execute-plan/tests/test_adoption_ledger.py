"""Adoption compares evidence with the destination, not with a status flag."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as driver
import adoption_ledger as ledger


class AdoptionLedgerTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(root)
        driver.git('init', '-q')
        driver.git('config', 'user.name', 'Example')
        driver.git('config', 'user.email', 'example@example.test')
        self.plan = Path('docs/plans/example-plan.md')
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text('### U1. First\nOne.\n### U5. Next\nFive.\n### U2. Second\nTwo.\n### U3. Last\nThree.\n')
        self.base = self.commit('initial plan')
        self.groups = [dict(refs=[u], reason='scope', acceptance='old check') for u in ('U1', 'U5', 'U2', 'U3')]
        self.part = dict(reviewed_sha=self.base, partition_sha=self.base, modules=self.groups)
        self.skip = {u: dict(status='skipped_by_human', jump_commit=self.base, from_head=self.base,
                             authorization={'authorized_by':'human','executed_by':'human','reason':'known'})
                     for u in ('U1','U5')}
        Path('module.py').write_text('x = 1\n')
        self.verified = self.commit('implement U2')
        self.gated = dict(scope='U2', base=self.base, sha=self.verified, driver=['git diff --check'])

    def commit(self, msg):
        driver.git('add', '-A')
        driver.git('commit', '-qm', msg)
        return driver.head()

    def sources(self):
        return [dict(id='plan', version='0.10.0', head=driver.head(), rev=driver.head(), plan_result={
            'outcome':'accepted_by_human', 'head':driver.head()}, partition=None),
                dict(id='partition', version='0.8.0', head=self.base, rev=self.base, partition=self.part),
                dict(id='module', version='0.9.0', head=self.verified, rev=self.base, partition=self.part,
                     skipped=self.skip, scope={'scope':'U2','base':self.base}, artifacts={
                         'implemented':['U2',[]], 'verified':['U2',self.base,self.verified],
                         'verification':self.gated}, reviews=[{
                             'scope':'U2','round':1,'base':self.base,'reviewed':self.verified,
                             'outcome':'incomplete','report':{'findings':['keep the fix open']}}])]

    def preview(self, target=None):
        return ledger.select_prefix(driver, self.plan, driver.head(), self.sources(), target)

    def test_splices_sources_and_reverifies_imports_without_reimplementation(self):
        Path('module.py').write_text('x = 2\n')
        external = self.commit('adjust U2 outside driver')
        self.plan.write_text(self.plan.read_text().replace('Three.', 'Three, with more detail.'))
        self.commit('edit one unit body')
        ctx = self.preview('U2:review')
        self.assertEqual(ctx['next_stage'], 'U2:verify')
        self.assertEqual(ctx['active']['base'], self.base)
        self.assertEqual(ctx['active']['imports'], [external])
        self.assertEqual(set(ctx['skipped']), {'U1','U5'})
        rows = {e['boundary']:e for e in ctx['entries'] if e['boundary'] != 'partition'}
        rows['partition'] = next(e for e in ctx['adopted'] if e['boundary'] == 'partition')
        self.assertEqual(rows['plan:accepted']['source_run'], 'plan')
        self.assertEqual(rows['partition']['source_run'], 'partition')
        self.assertEqual(rows['U2:verify']['status'], 'stale')
        self.assertEqual(rows['U2:review#1']['status'], 'stale')
        self.assertEqual(rows['U2:review#1']['findings'], ['keep the fix open'])

    def test_heading_change_rejects_partition(self):
        self.plan.write_text(self.plan.read_text().replace('### U3. Last', '### U4. Last'))
        self.commit('change heading')
        ctx = self.preview('partition')
        self.assertFalse(ctx['available'])
        self.assertTrue(any(e['boundary']=='partition' and e['status']=='rejected' for e in ctx['entries']))

    def test_retained_round_floor_survives_stopping_before_another_review(self):
        sources = self.sources()
        source = sources[-1]
        source['review_round_floor'] = {'U2': 8}
        source['reviews'] = []
        ctx = ledger.select_prefix(driver, self.plan, driver.head(), sources, 'U2:review')
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['active']['used_rounds'], 8)

    def test_unknown_adopted_primary_route_cannot_attest_peer_independence(self):
        peer = {'status': 'completed', 'provider': 'anthropic', 'route': 'claude'}
        policy = {'require_independent_peer': True, 'adoption_bound': True}
        with self.assertRaisesRegex(ValueError, 'primary execution route'):
            driver.pr.validate_switched_external_review(driver, peer, route_context=({}, policy, True))
        driver.pr.validate_switched_external_review(driver, peer, route_context=({'provider':'codex'}, policy, True))

    def test_plan_only_cap_cannot_hide_landed_implementation(self):
        ctx = self.preview('plan:accepted')
        self.assertFalse(ctx['available'])
        self.assertTrue(any(row['reason_code'] == 'unattributed_committed_work' for row in ctx['entries']))

    def test_explicit_implementation_cap_does_not_publish_cached_verification(self):
        sources = self.sources()
        sources[-1]['artifacts']['verification']['evidence'] = {'behavior_change': True, 'entries': []}
        self.assertEqual(ledger.select_prefix(driver, self.plan, driver.head(), sources, 'U2:review')['next_stage'],
                         'U2:review')
        ctx = ledger.select_prefix(driver, self.plan, driver.head(), sources, 'U2:implement')
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['next_stage'], 'U2:verify')
        self.assertIsNone(ctx['active']['verification'])

    def test_single_module_clean_does_not_cover_paths_added_after_review(self):
        self.plan.write_text('### U2. Whole plan\n')
        approved = self.commit('approve a single module')
        Path('module.py').write_text('x = 2\n')
        reviewed = self.commit('implement U2')
        log, _ = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('a clean review for the original patch\n')
        clean = self.commit('code review (U2): no findings')
        verification = dict(scope='U2', base=approved, sha=reviewed, driver=['git diff --check'])
        source = dict(id='single', version='0.10.0', rev=approved, head=clean, review_policy={},
                      partition=dict(reviewed_sha=approved, partition_sha=approved, modules=[self.groups[2]]),
                      plan_result=dict(head=approved, outcome='accepted_by_human'),
                      reviews=[dict(scope='U2', outcome='clean', round=1, base=approved, reviewed=reviewed, commit=clean,
                                    patch_sha256=ledger.patch_summary(driver, approved, reviewed, ledger.journal_paths(self.plan))['sha256'],
                                    verification=verification,
                                    report=dict(coverage_complete=True, blockers=[], findings=[], summary='no findings'))])
        self.assertTrue(ledger.select_prefix(driver, self.plan, clean, [source])['final_clean'])
        Path('new_module.py').write_text('x = 2\n')
        self.commit('unattributed path added after review')
        ctx = ledger.select_prefix(driver, self.plan, driver.head(), [source])
        self.assertFalse(ctx['final_clean'])
        self.assertFalse(ctx['available'])

    def test_unrelated_tree_change_forces_fresh_checks(self):
        Path('checks.py').write_text('assert True\n')
        self.commit('add a check outside module scope')
        ctx = self.preview('U2:review')
        self.assertNotEqual(ctx.get('next_stage'), 'U2:review')
        self.assertFalse(ctx.get('final_clean'))

    def test_partial_u3_implement_with_revised_plan_keeps_original_base_and_lists_commits(self):
        # U1 and U5 skipped, U2 clean at u2_clean, U3 has two partial commits on u2_clean,
        # and destination adds a plan-only commit modifying U3.
        log, _ = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('clean review for U2\n')
        u2_clean = self.commit('code review (U2): no findings')
        u2_ver = dict(scope='U2', base=self.base, sha=self.verified, driver=['git diff --check'])
        Path('u3_part1.py').write_text('part = 1\n')
        c1 = self.commit('U3 part 1')
        Path('u3_part2.py').write_text('part = 2\n')
        c2 = self.commit('U3 part 2')
        self.plan.write_text(self.plan.read_text().replace('Three.', 'Three, revised after human decision.'))
        dest = self.commit('revise U3 in plan')
        receipt = {
            'status': 'blocked',
            'verification': 'Done: u3_part1.py and u3_part2.py. To-do: u3_part3.py.',
            'done': ['Implemented u3_part1.py and u3_part2.py'],
            'todo': ['Implement u3_part3.py per revised plan'],
            'blocker_category': 'human_decision_required',
            'blocker_reason': 'Need format decision',
            'decision_questions': ['Return JSON or YAML?'],
            'unblock_condition': 'Clarify output format',
            'verification_evidence': [],
            'resume_note': 'Use JSON',
        }
        source = dict(
            id='src-u3', version='0.11.3', head=c2, rev=self.base, review_policy={},
            plan_result=dict(head=self.base, outcome='accepted_by_human'),
            partition=self.part,
            completed={'U2': u2_clean},
            skipped=self.skip,
            scope={'scope': 'U3', 'base': u2_clean},
            artifacts={},
            reviews=[dict(
                scope='U2', outcome='clean', round=1, base=self.base, reviewed=self.verified, commit=u2_clean,
                patch_sha256=ledger.patch_summary(driver, self.base, self.verified, ledger.journal_paths(self.plan))['sha256'],
                verification=u2_ver,
                report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
            )],
            partial_implementation=dict(scope='U3', base=u2_clean, head=c2, receipt=receipt),
            human_decision_blocker=dict(
                category='human_decision_required', stage='modules.implement', module='U3',
                reason='Need format decision', questions=['Return JSON or YAML?'],
            ),
        )
        ctx = ledger.select_prefix(driver, self.plan, dest, [source], 'U3:implement')
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['next_stage'], 'U3:implement')
        self.assertEqual(ctx['completed'], {'U2': u2_clean})
        self.assertEqual(set(ctx['skipped']), {'U1', 'U5'})
        self.assertEqual(ctx['active']['scope'], 'U3')
        self.assertEqual(ctx['active']['base'], u2_clean)
        self.assertEqual(ctx['active']['first_stage'], 'implement')
        self.assertEqual([c['sha'] for c in ctx['active']['unreviewed_commits']], [c1, c2])
        self.assertEqual(ctx['active']['prior_receipt']['done'], ['Implemented u3_part1.py and u3_part2.py'])
        self.assertEqual(ctx['active']['prior_receipt']['todo'], ['Implement u3_part3.py per revised plan'])
        self.assertEqual(ctx['open_questions'], ['Return JSON or YAML?'])
        self.assertIn('plan_revision_changed', ctx['authorization_reasons'])
        self.assertIn('imported_commits', ctx['authorization_reasons'])
        self.assertTrue(any('Return JSON or YAML?' in r for r in ctx['authorization_reasons']))

        # Extra unattributed non-plan code commit above source HEAD is still rejected.
        Path('sneaky.py').write_text('x = 9\n')
        dest2 = self.commit('unattributed code after partial source')
        ctx2 = ledger.select_prefix(driver, self.plan, dest2, [source], 'U3:implement')
        self.assertFalse(ctx2['available'])
