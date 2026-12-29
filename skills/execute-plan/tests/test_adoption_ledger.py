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

    def test_revised_active_unit_invalidates_prior_proofs_and_routes_to_implement(self):
        # Source already passed verification for U2, then stopped (e.g. during simplify/code_review).
        # Revising U2's plan text must invalidate U2 proofs and route to U2:implement using partial_implementation.
        self.plan.write_text(self.plan.read_text().replace('Two.', 'Two, revised after human decision.'))
        dest = self.commit('revise U2 in plan')
        sources = self.sources()
        sources[0]['plan_result']['head'] = self.base
        sources[-1]['partial_implementation'] = dict(
            scope='U2', base=self.base, head=self.verified,
            receipt={'status': 'complete', 'done': ['Implemented original U2'], 'todo': []},
        )
        sources[-1]['human_decision_blocker'] = dict(
            category='human_decision_required', stage='modules.simplify', module='U2',
            reason='Plan needs update', questions=['Change U2 behavior?'],
        )
        ctx = ledger.select_prefix(driver, self.plan, dest, sources, 'U2:implement')
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['next_stage'], 'U2:implement')
        self.assertEqual(ctx['active']['scope'], 'U2')
        self.assertEqual(ctx['active']['base'], self.base)
        self.assertEqual(ctx['active']['first_stage'], 'implement')
        self.assertEqual(ctx['active']['prior_receipt']['done'], ['Implemented original U2'])
        self.assertIn('plan_revision_changed', ctx['authorization_reasons'])
        # Open review findings from prior non-clean rounds survive into partial active state, auth, and implementer prompt.
        self.assertEqual(ctx['active']['findings'], ['keep the fix open'])
        self.assertIn('incomplete_review', ctx['authorization_reasons'])
        import implement_context as ic
        note = ic.format_adopted_partial_implement_note(ctx['active'], audit_head=dest)
        self.assertIn('keep the fix open', note)

        # Negative: without prior non-clean review rounds, findings stay empty and incomplete_review is omitted.
        sources[-1]['reviews'] = []
        clean_ctx = ledger.select_prefix(driver, self.plan, dest, sources, 'U2:implement')
        self.assertTrue(clean_ctx['available'])
        self.assertEqual(clean_ctx['active']['findings'], [])
        self.assertNotIn('incomplete_review', clean_ctx['authorization_reasons'])
        clean_note = ic.format_adopted_partial_implement_note(clean_ctx['active'], audit_head=dest)
        self.assertNotIn('Prior open code-review findings', clean_note)

    def test_plan_revised_negative_guards(self):
        # 1) Unchanged plan whose clean plan_result fails review_policy must NOT bypass via plan_revised.
        sources = self.sources()
        sources[0]['plan_result'] = {'outcome': 'clean', 'head': self.verified}
        sources[0]['review_policy'] = {'route': 'codex', 'peer': False}
        ctx = ledger.select_prefix(driver, self.plan, self.verified, sources, 'U2:implement',
                                   policy={'route': 'claude', 'peer': True})
        self.assertFalse(ctx['available'])

        # 2) Revised plan with empty plan_rows and no partition['historical_base'] must NOT bypass.
        self.plan.write_text(self.plan.read_text().replace('Two.', 'Two, revised.'))
        dest = self.commit('revise U2 for negative guard')
        no_plan_sources = self.sources()
        for src in no_plan_sources:
            src['plan_result'] = None
        ctx2 = ledger.select_prefix(driver, self.plan, dest, no_plan_sources, 'U2:implement')
        self.assertFalse(ctx2['available'])

        # Positive: revised plan with empty plan_rows succeeds when partition carries historical_base.
        hist_sources = self.sources()
        for src in hist_sources:
            src['plan_result'] = None
            if src.get('partition'):
                src['partition'] = {**src['partition'], 'historical_base': self.base}
        hist_sources[-1]['partial_implementation'] = dict(
            scope='U2', base=self.base, head=self.verified,
            receipt={'status': 'complete', 'done': ['Implemented U2'], 'todo': []},
        )
        ctx_hist = ledger.select_prefix(driver, self.plan, dest, hist_sources, 'U2:implement')
        self.assertTrue(ctx_hist['available'])
        self.assertEqual(ctx_hist['next_stage'], 'U2:implement')
        self.assertIn('plan_revision_changed', ctx_hist['authorization_reasons'])

        # 3) Revised plan with plan:* or size_modules boundary caps must fail closed without None in adopted.
        revised_sources = self.sources()
        revised_sources[0]['plan_result']['head'] = self.base
        revised_sources.append(dict(
            id='sizing-child', version='0.11.3', head=dest, rev=dest, plan_result=None, partition=None,
            sizing={'base': dest, 'proposal': {'modules': self.groups}},
        ))
        for boundary in ('plan:accepted', 'plan:clean', 'size_modules'):
            ctx3 = ledger.select_prefix(driver, self.plan, dest, revised_sources, boundary)
            self.assertFalse(ctx3['available'], f'expected {boundary} to fail closed on revised plan')
            self.assertNotIn(None, ctx3['adopted'])

        # Positive: unchanged plan with valid_plan and matching sizing proposal still adopts --to size_modules.
        same_plan_sources = [
            dict(id='plan', version='0.11.3', head=self.base, rev=self.base,
                 plan_result={'outcome': 'accepted_by_human', 'head': self.base}, partition=None),
            dict(id='sizing', version='0.11.3', head=self.base, rev=self.base, plan_result=None, partition=None,
                 sizing={'base': self.base, 'proposal': {'modules': self.groups}}),
        ]
        ctx4 = ledger.select_prefix(driver, self.plan, self.base, same_plan_sources, 'size_modules')
        self.assertTrue(ctx4['available'])
        self.assertEqual(ctx4['next_stage'], 'partition')
        self.assertEqual(len(ctx4['adopted']), 2)
        self.assertNotIn(None, ctx4['adopted'])

    def test_inherited_clean_plan_result_enforces_origin_review_policy(self):
        policy = {'config': 'cfg', 'ce_config': None, 'route': {'provider': 'codex'}, 'peer': {},
                  'rules': 'new-rules', 'artifacts': {}}
        stale_policy = {**policy, 'rules': 'old-rules'}
        clean_report = {'coverage_complete': True, 'blockers': [], 'findings': [], 'summary': 'clean'}

        def make_source(plan_result, *, source_policy=policy, runtime='/rt/new'):
            return dict(
                id='child', version='0.11.3', head=self.base, rev=self.base,
                runtime=runtime, review_policy=source_policy,
                plan_result=plan_result, partition=self.part,
            )

        # Positive: inherited plan:clean with matching origin review_policy is adopted even when child was switched.
        ok = ledger.select_prefix(
            driver, self.plan, self.base,
            [make_source({'outcome': 'clean', 'head': self.base, 'report': clean_report,
                          'origin_runtime': '/rt/new', 'origin_switched': False,
                          'review_policy': policy}, source_policy=None)],
            'plan:clean', policy=policy,
        )
        self.assertTrue(ok['available'])
        self.assertEqual(ok['plan_result']['boundary'], 'plan:clean')

        # Negative: inherited plan:clean with mismatched origin review_policy is rejected despite matching child policy.
        bad_rules = ledger.select_prefix(
            driver, self.plan, self.base,
            [make_source({'outcome': 'clean', 'head': self.base, 'report': clean_report,
                          'origin_runtime': '/rt/old', 'origin_switched': False,
                          'review_policy': stale_policy}, source_policy=policy)],
            'plan:clean', policy=policy,
        )
        self.assertFalse(bad_rules['available'])

        # Negative: switched or unresolvable origin review_policy=None fails closed.
        switched = ledger.select_prefix(
            driver, self.plan, self.base,
            [make_source({'outcome': 'clean', 'head': self.base, 'report': clean_report,
                          'origin_runtime': '/rt/new', 'origin_switched': True,
                          'review_policy': None}, source_policy=policy)],
            'plan:clean', policy=policy,
        )
        self.assertFalse(switched['available'])

        # Negative: direct select_prefix without stamped plan_result['review_policy'] fails closed on switched/mismatched origin.
        for bad_origin in (
            {'origin_runtime': '/rt/new', 'origin_switched': True},
            {'origin_runtime': None, 'origin_switched': False},
            {'origin_runtime': '/rt/old', 'origin_switched': False},
        ):
            res = ledger.select_prefix(
                driver, self.plan, self.base,
                [make_source({'outcome': 'clean', 'head': self.base, 'report': clean_report, **bad_origin})],
                'plan:clean', policy=policy,
            )
            self.assertFalse(res['available'], bad_origin)

    def test_expected_module_base_precedence(self):
        import stage_state as st_state

        default = 'a' * 40
        active_base = 'b' * 40
        audit = 'c' * 40
        # Active scope takes precedence over next_stage audit base.
        adoption = {'audit': audit, 'active': {'scope': 'U1', 'base': active_base}, 'next_stage': 'U1:implement'}
        self.assertEqual(st_state.expected_module_base('U1', default, adoption), active_base)
        # Fresh post-adoption module uses audit base only when next_stage matches f'{scope}:implement'.
        fresh = {'audit': audit, 'active': None, 'next_stage': 'U2:implement'}
        self.assertEqual(st_state.expected_module_base('U2', default, fresh), audit)
        # Non-matching next_stage (later module or post-adoption partition) falls back to default_base.
        self.assertEqual(st_state.expected_module_base('U3', default, fresh), default)
        self.assertEqual(st_state.expected_module_base('U1', default, {'audit': audit, 'active': None, 'next_stage': 'partition'}), default)
        # Explicit audit_base override (e.g. partition_base) is honored for matching next_stage.
        override = 'd' * 40
        self.assertEqual(st_state.expected_module_base('U2', default, {'active': None, 'next_stage': 'U2:implement'}, audit_base=override), override)

    def test_review_continuation_exhausted_code_failure_for_adopted_partial_implement(self):
        from unittest.mock import patch
        import review_continuation as rc

        def make_run_and_record(outer_it):
            run = {
                'completed_at': '2026-12-28T00:00:00+00:00',
                'loop_rounds': [{
                    'loop_group_path': [
                        {'groupId': 'modules', 'iteration': outer_it},
                        {'groupId': 'review_code', 'iteration': 1},
                    ],
                    'nodes': [{'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'again'}],
                }],
            }
            record = {
                'first_failed_node': 'modules.review_code',
                'nodes': [
                    {'node_id': 'modules', 'state': 'failed', 'failure_kind': 'child_failed',
                     'error': f'Loop failed at iteration {outer_it}: Loop review_code exceeded max_iterations'},
                    {'node_id': 'modules.review_code', 'state': 'failed', 'failure_kind': 'max_iterations',
                     'error': 'Loop review_code exceeded max iterations (1)'},
                ],
            }
            return run, record

        # Producer-consumer check: linked_run.validate_parent_chain emits first_stage='implement' for partial adoptions.
        import json
        import linked_run as lr
        run_id = '44444444-4444-4444-8444-444444444444'
        adoption_id = '123456abcdef123456abcdef'
        art_dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        active_marker = {'scope': 'U3', 'base': self.base, 'first_stage': 'implement', 'used_rounds': 0}
        (art_dir / 'execute-plan-adoption.json').write_text(json.dumps({
            'id': adoption_id, 'active': active_marker, 'require_independent_peer': False,
        }))
        fake_record = {
            'id': adoption_id,
            'context': {
                'active': active_marker, 'require_independent_peer': False,
                'original_limits': {'plan_review': 5, 'code_review': 1, 'final_review': 1},
                'completed': {'U1': self.base, 'U2': self.verified}, 'skipped': {},
            },
        }
        with (patch('adoption_launch.inspect_record', return_value=fake_record),
              patch('adoption_launch._proofs', return_value=run_id)):
            _, _, partial_parent = lr.validate_parent_chain(
                Path('.git'), driver.HOME, art_dir, 'adoption', adoption_id, run_id,
            )
        self.assertEqual(partial_parent['first_stage'], 'implement')
        with patch.object(rc.wc, 'read_pinned_limit', return_value=1):
            # Positive 1: adopted partial U3 exhausts at outer iteration 1 (completed_count == 2).
            run1, rec1 = make_run_and_record(1)
            target, prior, _ = rc._exhausted_code_failure(run1, rec1, driver.HOME, 2, partial_parent)
            self.assertEqual((target, prior), ('module', 1))

            # Positive 2: following module U4 exhausts at outer iteration 2 (completed_count == 3).
            run2, rec2 = make_run_and_record(2)
            target2, prior2, _ = rc._exhausted_code_failure(run2, rec2, driver.HOME, 3, partial_parent)
            self.assertEqual((target2, prior2), ('module', 1))

            # Negative: adopted review-stage module (first_stage != 'implement') still subtracts 1 iteration.
            review_parent = {**partial_parent, 'first_stage': 'review'}
            with self.assertRaisesRegex(ValueError, 'not stopped at a code-review'):
                rc._exhausted_code_failure(run1, rec1, driver.HOME, 2, review_parent)
            with self.assertRaisesRegex(ValueError, 'not stopped at a code-review'):
                rc._exhausted_code_failure(run2, rec2, driver.HOME, 3, review_parent)
