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

    def test_clean_reuse_across_shared_plan_change_and_overlapping_next_partial_guards(self):
        # Add a shared section ahead of units and make U2 touch shared.py.
        base_plan = '## Decisions\n\n- D1: initial\n\n' + self.plan.read_text()
        self.plan.write_text(base_plan)
        base = self.commit('add shared section')
        Path('shared.py').write_text('val = 1\n')
        u2_ver_sha = self.commit('implement U2 on shared.py')
        log, _ = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('U2 clean review\n')
        u2_clean = self.commit('code review (U2): no findings')
        Path('shared.py').write_text('val = 2\n')
        u3_c1 = self.commit('U3 partial overlapping shared.py')
        self.plan.write_text(
            base_plan.replace('- D1: initial', '- D1: initial\n- D24: new shared rule')
            .replace('Three.', 'Three updated.')
        )
        dest = self.commit('plan-only revision of shared section and U3')

        part = dict(reviewed_sha=base, partition_sha=base, modules=self.groups)
        skip = {u: dict(status='skipped_by_human', jump_commit=base, from_head=base,
                        authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'})
                for u in ('U1', 'U5')}
        u2_ver = dict(scope='U2', base=base, sha=u2_ver_sha, driver=['git diff --check'])
        patch_sha = ledger.patch_summary(driver, base, u2_ver_sha, ledger.journal_paths(self.plan))['sha256']
        clean_review = dict(
            scope='U2', outcome='clean', round=1, base=base, reviewed=u2_ver_sha, commit=u2_clean,
            patch_sha256=patch_sha, verification=u2_ver,
            report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
        )
        partial = dict(scope='U3', base=u2_clean, head=u3_c1, receipt={'status': 'blocked', 'done': ['c1'], 'todo': ['c2']})
        src = dict(
            id='src-main', version='0.11.3', head=u3_c1, rev=base, review_policy={},
            plan_result=dict(head=base, outcome='accepted_by_human'), partition=part,
            completed={'U2': u2_clean}, skipped=skip, scope={'scope': 'U3', 'base': u2_clean},
            artifacts={}, reviews=[clean_review], partial_implementation=partial,
        )

        # Positive: shared plan change + overlapping next partial from same source + plan-only commit.
        ok = ledger.select_prefix(driver, self.plan, dest, [src], 'U3:implement', policy={})
        self.assertTrue(ok['available'])
        self.assertEqual(ok['completed'], {'U2': u2_clean})
        self.assertEqual([r['scope'] for r in ok['recheck']], ['U2'])
        self.assertIn('completed_plan_requirements_changed', ok['authorization_reasons'])
        self.assertEqual(len(ok['shared_plan_diffs']), 1)
        diff_text = ok['shared_plan_diffs'][0]['diff']
        self.assertIn('+- D24: new shared rule\n', diff_text)
        self.assertNotIn('-- D1: initial', diff_text)

        # Negative 1: missing source policy (None) is never treated as a match.
        no_pol = ledger.select_prefix(driver, self.plan, dest, [{**src, 'review_policy': None}], 'U3:implement', policy={})
        self.assertFalse(no_pol['available'])

        # Negative 2: partial implementation on a different source run does not excuse overlap on src's U2 clean review.
        src_u2_only = {**src, 'id': 'src-u2', 'partial_implementation': None}
        src_u3_only = {**src, 'id': 'src-u3', 'reviews': [], 'completed': {}}
        split_res = ledger.select_prefix(driver, self.plan, dest, [src_u2_only, src_u3_only], 'U3:implement', policy={})
        self.assertFalse(split_res['available'])

        # Negative 3: partial implementation whose base != u2_clean or head != source['head'] is refused.
        bad_base = ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'partial_implementation': {**partial, 'base': base}}],
            'U3:implement', policy={},
        )
        self.assertFalse(bad_base['available'])
        bad_phead = ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'head': dest, 'partial_implementation': partial}],
            'U3:implement', policy={},
        )
        self.assertFalse(bad_phead['available'])

        # Negative 4: template artifact dict matches on code_review while ignoring plan_review, and fails when code_review differs.
        src_tpl_ok = {**src, 'review_policy': {'artifacts': {'templates/ce.toml': {'code_review': 'aaa', 'plan_review': 'old'}}}}
        dest_pol = {'artifacts': {'templates/ce.toml': {'code_review': 'aaa', 'plan_review': 'new'}}}
        self.assertTrue(ledger.select_prefix(driver, self.plan, dest, [src_tpl_ok], 'U3:implement', policy=dest_pol)['available'])
        src_tpl_bad = {**src, 'review_policy': {'artifacts': {'templates/ce.toml': {'code_review': 'bbb', 'plan_review': 'new'}}}}
        self.assertFalse(ledger.select_prefix(driver, self.plan, dest, [src_tpl_bad], 'U3:implement', policy=dest_pol)['available'])

        # Negative 5: plan:clean uses review_stage='plan_review' (code_review diff ok, plan_review diff refused).
        clean_plan_report = {'coverage_complete': True, 'blockers': [], 'findings': [], 'summary': 'clean'}
        plan_src_ok = {
            **src, 'head': base, 'plan_result': {'outcome': 'clean', 'head': base, 'report': clean_plan_report},
            'review_policy': {'artifacts': {'templates/ce.toml': {'code_review': 'old', 'plan_review': 'ppp'}}},
        }
        plan_dest_pol = {'artifacts': {'templates/ce.toml': {'code_review': 'new', 'plan_review': 'ppp'}}}
        self.assertTrue(ledger.select_prefix(driver, self.plan, base, [plan_src_ok], 'plan:clean', policy=plan_dest_pol)['available'])
        plan_src_bad = {
            **plan_src_ok,
            'review_policy': {'artifacts': {'templates/ce.toml': {'code_review': 'new', 'plan_review': 'qqq'}}},
        }
        self.assertFalse(ledger.select_prefix(driver, self.plan, base, [plan_src_bad], 'plan:clean', policy=plan_dest_pol)['available'])

        # Negative 6: strict peer independence on source_policy['peer'] rejects coinciding/missing external_review even when dest peer is {}.
        route_pi = {'provider': 'pi', 'model': 'yandata-claude/claude-opus-5-5', 'effort': 'medium'}
        strict_pol = {'route': route_pi, 'peer': {'require_independent_peer': True, 'adoption_bound': True}}
        dest_route_pol = {'route': route_pi, 'peer': {}}
        indep_ext = {'status': 'completed', 'provider': 'codex', 'route': 'codex', 'usable_receipt': True}
        same_ext = {'status': 'completed', 'provider': 'anthropic', 'route': 'claude', 'usable_receipt': True}
        ok_peer = ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'review_policy': strict_pol,
              'reviews': [{**clean_review, 'report': {**clean_review['report'], 'external_review': indep_ext}}]}],
            'U3:implement', policy=dest_route_pol,
        )
        self.assertTrue(ok_peer['available'])
        bad_peer_same = ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'review_policy': strict_pol,
              'reviews': [{**clean_review, 'report': {**clean_review['report'], 'external_review': same_ext}}]}],
            'U3:implement', policy=dest_route_pol,
        )
        self.assertFalse(bad_peer_same['available'])
        bad_peer_missing = ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'review_policy': strict_pol}],
            'U3:implement', policy=dest_route_pol,
        )
        self.assertFalse(bad_peer_missing['available'])

        # Negative 7: carried pre-switch review['review_policy'] from route R1 is rejected under destination route R2
        # (both in _clean_candidates and in _review_match for final-plan reviews).
        route_r1 = {'provider': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
        carried_r1 = {**clean_review, 'review_policy': {'route': route_r1}}
        carried_r2 = {**clean_review, 'review_policy': {'route': route_pi}}
        self.assertFalse(ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'review_policy': {'route': route_pi}, 'reviews': [carried_r1]}],
            'U3:implement', policy={'route': route_pi},
        )['available'])
        self.assertTrue(ledger.select_prefix(
            driver, self.plan, dest,
            [{**src, 'review_policy': {'route': route_pi}, 'reviews': [carried_r2]}],
            'U3:implement', policy={'route': route_pi},
        )['available'])
        final_ex = ledger.review_exclusions(self.plan)
        final_patch = ledger.patch_summary(driver, base, dest, final_ex)
        final_rev = dict(scope='final-plan', outcome='clean', round=1, base=base, reviewed=dest,
                         patch_sha256=final_patch['sha256'], verification=dict(driver=['git diff --check']),
                         report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'))
        self.assertFalse(ledger._review_match(
            driver, {**final_rev, 'review_policy': {'route': route_r1}}, final_patch,
            {**src, 'review_policy': {'route': route_pi}}, dest, {'route': route_pi}, final_ex,
        ))
        self.assertTrue(ledger._review_match(
            driver, {**final_rev, 'review_policy': {'route': route_pi}}, final_patch,
            {**src, 'review_policy': {'route': route_pi}}, dest, {'route': route_pi}, final_ex,
        ))

        # Negative 8: single-module plan with shared-section change must NOT mark final_clean / done.
        single_plan = Path('docs/plans/single-plan.md')
        single_plan.write_text('## Decisions\n\n- D1: initial\n\n### U1. Only\nOne.\n')
        s_base = self.commit('initial single-module plan')
        Path('single_mod.py').write_text('S = 1\n')
        s_ver = self.commit('implement single module')
        s_log, _ = ledger.wc.plan_journal_paths(single_plan)
        s_log.write_text('clean single review\n')
        s_clean = self.commit('code review (U1): no findings')
        single_plan.write_text('## Decisions\n\n- D1: initial\n- D24: new shared rule\n\n### U1. Only\nOne.\n')
        s_rev = self.commit('revise shared section of single-module plan')
        single_part = dict(reviewed_sha=s_base, partition_sha=s_base,
                           modules=[dict(refs=['U1'], reason='only', acceptance='ok')])
        single_src = dict(
            id='src-single', version='0.11.3', head=s_clean, rev=s_base, review_policy={},
            plan_result=dict(head=s_base, outcome='accepted_by_human'), partition=single_part,
            completed={'U1': s_clean}, skipped={}, scope=None, artifacts={},
            reviews=[dict(
                scope='U1', outcome='clean', round=1, base=s_base, reviewed=s_ver, commit=s_clean,
                patch_sha256=ledger.patch_summary(driver, s_base, s_ver, ledger.journal_paths(single_plan))['sha256'],
                verification=dict(scope='U1', base=s_base, sha=s_ver, driver=['git diff --check']),
                report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
            )],
        )
        single_res = ledger.select_prefix(driver, single_plan, s_rev, [single_src], None, policy={})
        self.assertFalse(single_res['final_clean'])
        self.assertEqual(single_res['completed'], {})

        # Negative 9: non-U-heading plan fails closed on any plan revision (unchanged still works).
        no_u_plan = Path('docs/plans/non-unit-plan.md')
        no_u_plan.write_text('# Whole Plan\n\nImplement feature A.\n')
        no_u_base = self.commit('initial non-unit plan')
        Path('feat_a.py').write_text('A = 1\n')
        no_u_ver = self.commit('implement feature A')
        no_u_log, _ = ledger.wc.plan_journal_paths(no_u_plan)
        no_u_log.write_text('clean non-unit review\n')
        no_u_clean = self.commit('code review (D1): no findings')
        no_u_part = dict(reviewed_sha=no_u_base, partition_sha=no_u_base, modules=[
            dict(refs=['D1'], reason='first', acceptance='ok'),
            dict(refs=['D2'], reason='second', acceptance='ok'),
        ])
        no_u_src = dict(
            id='src-non-u', version='0.11.3', head=no_u_clean, rev=no_u_base, review_policy={},
            plan_result=dict(head=no_u_base, outcome='accepted_by_human'), partition=no_u_part,
            completed={'D1': no_u_clean}, skipped={}, scope=None, artifacts={},
            reviews=[dict(
                scope='D1', outcome='clean', round=1, base=no_u_base, reviewed=no_u_ver, commit=no_u_clean,
                patch_sha256=ledger.patch_summary(driver, no_u_base, no_u_ver, ledger.journal_paths(no_u_plan))['sha256'],
                verification=dict(scope='D1', base=no_u_base, sha=no_u_ver, driver=['git diff --check']),
                report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
            )],
        )
        # Unchanged non-unit plan still reuses D1 clean review.
        self.assertEqual(
            ledger.select_prefix(driver, no_u_plan, no_u_clean, [no_u_src], 'D2:implement', policy={})['completed'],
            {'D1': no_u_clean},
        )
        # Revising non-unit plan body must NOT falsely reuse D1 clean review.
        no_u_plan.write_text('# Whole Plan\n\nImplement feature A differently.\n')
        no_u_rev = self.commit('revise non-unit plan')
        rev_non_u = ledger.select_prefix(driver, no_u_plan, no_u_rev, [no_u_src], 'D2:implement', policy={})
        self.assertEqual(rev_non_u['completed'], {})
        self.assertFalse(rev_non_u['available'])

    def test_clean_reuse_with_overlapping_verified_next_module_and_scope_attributed_commits(self):
        base_plan = '## Decisions\n\n- D1: initial\n\n' + self.plan.read_text()
        self.plan.write_text(base_plan)
        base = self.commit('initial shared plan')
        Path('shared.py').write_text('val = 1\n')
        u2_ver_sha = self.commit('implement U2 on shared.py')
        log, mod_log = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('U2 clean review\n')
        u2_clean = self.commit('code review (U2): no findings')

        # Shared plan revision + U3 full implementation, simplification, and 4 review/fix rounds touching shared.py.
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

        # Trailing single-parent (U3)-attributed fix commit on shared.py above source['head'].
        Path('shared.py').write_text('val = 4\n')
        u3_fix = self.commit('fix(core): tighten bounds (U3)')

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

        # Positive 1: verified U3 + trailing (U3) fix commit preserves U2 in completed & recheck and enters U3:verify.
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

        # Negative 1: trailing commit on shared.py WITHOUT U3 attribution is refused.
        driver.git('checkout', '-q', '-b', 'unattributed-fix', u3_verified)
        Path('shared.py').write_text('val = 6\n')
        unattributed = self.commit('fix(core): tighten bounds without scope')
        bad_unattr = ledger.select_prefix(driver, self.plan, unattributed, [src], None, policy={})
        self.assertFalse(bad_unattr['available'])
        self.assertEqual(bad_unattr['completed'], {})

        # Negative 2: misleading substring (U30), multi-module labels, repeated-scope multi-labels,
        # and other-module subjects are all refused.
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

        # Negative 3: trailing (U3) commit touching a protected path (.execute-plan/, AGENTS.md, or plan mixed with code) is refused.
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

        # Negative 5: unattributed commit sitting between proof['verified'] and source['head'] is refused.
        driver.git('checkout', '-q', '-b', 'unattr-in-source', u3_verified)
        Path('shared.py').write_text('val = 10\n')
        extra_src_head = self.commit('unverified edit in source')
        bad_src_gap = ledger.select_prefix(
            driver, self.plan, extra_src_head, [{**src, 'head': extra_src_head}], None, policy={},
        )
        self.assertFalse(bad_src_gap['available'])
        self.assertEqual(bad_src_gap['completed'], {})

        # Positive 3 (finding #2): mid-simplify stop (impl-verified only, no artifacts['verified'],
        # partial_implementation covers simplify commit) still preserves U2 clean.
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

        # Negative 6 (finding #1): when next_scope is already clean (committed-review-verification) on disjoint files,
        # a trailing commit editing the earlier module's file with (next_scope) must NOT bypass both module gates.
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

        # Negative 6b: post-advance unrotated scope + verified/verification artifacts on clean U3 must still refuse.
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

        # Positive 4 & Negative 7: plan-only revision + multi-hop journal-only adoption audit commits in proof_tip..source_head
        # are allowed (e.g. chained adoption of a stopped final-plan run with overlapping clean U2 & U3);
        # non-journal edit on audit_sha is refused.
        driver.git('checkout', '-q', '-b', 'plan-and-audit-in-tail', u3_verified)
        log.write_text(log.read_text() + '\n## U3 overlapping clean\n')
        u3_clean_ov = self.commit('code review (U3): no findings')
        self.plan.write_text(self.plan.read_text().replace('- D2: bounds rule', '- D2: bounds rule\n- D3: audit note'))
        plan_tail = self.commit('revise shared plan before final adoption audit')
        log.write_text(log.read_text() + '\n## Adopt prior run progress f0e1d2c3b4a5f0e1d2c3b4a5\n')
        mod_log.write_text(mod_log.read_text() + '\n# audit 1\n')
        audit_tail_1 = self.commit('execute-plan: adopt prior run progress f0e1d2c3b4a5f0e1d2c3b4a5')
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
                'U2': dict(status='skipped_by_human', jump_commit=u2_clean, from_head=base,
                           authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'}),
            }
            src_skip_u2 = {**src, 'completed': {}, 'skipped': skip_u2, 'reviews': u3_reviews}
            res_multi = ledger.select_prefix(driver, self.plan, multi_sha, [src_skip_u2], None, policy={})
            self.assertFalse(res_multi['available'], multi_lbl)
            self.assertTrue(any(
                e['boundary'] == 'U3:verify' and e['status'] == 'rejected' and e['reason_code'] == 'uncertain_module_scope'
                for e in res_multi['entries']
            ), multi_lbl)

        # Negative 9: mid-simplify fallback refuses trailing (U3) code commits above u3_simp.
        driver.git('checkout', '-q', '-b', 'mid-simp-trailing', u3_simp)
        Path('shared.py').write_text('val = 77\n')
        mid_simp_trail = self.commit('fix: trailing edit above mid-simplify (U3)')
        bad_mid_simp = ledger.select_prefix(driver, self.plan, mid_simp_trail, [mid_simp_src], None, policy={})
        self.assertFalse(bad_mid_simp['available'])
        self.assertEqual(bad_mid_simp['completed'], {})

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

        # Positive 5: post-verify partial stop (artifacts['verified'] already set, unverified in-source fix commit
        # covered by partial_implementation) preserves U2 clean while still refusing trailing (U3) commits.
        driver.git('checkout', '-q', '-b', 'post-verify-partial', u3_verified)
        Path('shared.py').write_text('val = 30\n')
        u3_unverified_fix = self.commit('wip fix during review round 5')
        post_ver_partial_src = {
            **src,
            'head': u3_unverified_fix,
            'partial_implementation': dict(scope='U3', base=u2_clean, head=u3_unverified_fix,
                                           receipt={'status': 'blocked', 'done': ['fix'], 'todo': ['verify']}),
        }
        ok_post_ver_partial = ledger.select_prefix(driver, self.plan, u3_unverified_fix, [post_ver_partial_src], None, policy={})
        self.assertTrue(ok_post_ver_partial['available'])
        self.assertEqual(ok_post_ver_partial['completed'], {'U2': u2_clean})
        Path('shared.py').write_text('val = 31\n')
        post_ver_trailing = self.commit('fix: trailing above post-verify partial (U3)')
        bad_post_ver_trailing = ledger.select_prefix(driver, self.plan, post_ver_trailing, [post_ver_partial_src], None, policy={})
        self.assertFalse(bad_post_ver_trailing['available'])
        self.assertEqual(bad_post_ver_trailing['completed'], {})

        # Positive 6 & Negative 11: journal-only skipped jump_commit inside proof_tip..source_head is allowed,
        # while a skipped jump_commit touching non-journal files or an unrecorded journal commit is refused.
        five_plan = self.plan.read_text() + '### U4. Fourth\nFour.\n'
        driver.git('checkout', '-q', '-b', 'skip-jump-in-tail', base)
        self.plan.write_text(five_plan)
        base5 = self.commit('five-unit plan')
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

        # Negative 11a: unrecorded journal commit in proof_tip..source_head drops U2 from completed (cannot reuse clean U2).
        unrecorded_skip_src = {**src5, 'skipped': {k: v for k, v in skip5.items() if k != 'U4'}}
        bad_unrec_skip = ledger.select_prefix(driver, self.plan, u4_skip_ok, [unrecorded_skip_src], None, policy={})
        self.assertEqual(bad_unrec_skip['completed'], {})
        self.assertNotEqual(bad_unrec_skip['next_stage'], 'final:review')

        # Negative 11b: skip jump_commit that also modifies a non-journal code file drops U2 from completed.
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

        # Positive 7 & Negative 12: hyphenated deliverable scope sharing another scope's prefix (auth / auth-middleware)
        # accepts 'fix(auth-middleware): ...' while still rejecting 'fix(auth): ... auth-middleware'.
        self.assertTrue(ledger._subject_attributes_scope(
            'fix(auth-middleware): tighten check', 'auth-middleware', other_scopes=('auth',),
        ))
        self.assertFalse(ledger._subject_attributes_scope(
            'fix(auth): align with auth-middleware', 'auth-middleware', other_scopes=('auth',),
        ))
        self.assertFalse(ledger._subject_attributes_scope(
            'fix(auth-middleware): tighten check', 'auth', other_scopes=('auth-middleware',),
        ))

        # Negative 13: delimiter guard rejects multi-label subjects joined with non-partition tokens
        # (not short-circuited by other_scopes).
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
            self.assertFalse(ledger._subject_attributes_scope(bad_multi, 'U3', other_scopes=('U2',)), bad_multi)

        # Positive 8 & Negative 14: grouped multi-unit scope (U2,U3) accepts single-scope attribution and rejects other units.
        grouped_part = {'modules': [{'refs': ['U1']}, {'refs': ['U2', 'U3']}, {'refs': ['U4']}]}
        grouped_others = ledger._other_scope_tokens(grouped_part, 'U2,U3')
        self.assertTrue(ledger._subject_attributes_scope('fix(U2,U3): tighten shared helper', 'U2,U3', other_scopes=grouped_others))
        self.assertFalse(ledger._subject_attributes_scope('fix(U1): align with U2,U3', 'U2,U3', other_scopes=grouped_others))
