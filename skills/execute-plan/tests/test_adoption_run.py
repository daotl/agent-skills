"""Replay the driver gates from a synthetic adopted prefix without starting agents."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import test_adoption_ledger as fixtures
from fixture_env import finish_code
from verification_fixture import make_entry, make_impl_receipt
import adoption_ledger as ledger
import adoption_evidence as ae
import adoption_run as adoption
import verification_evidence as ve
from provider_inspect import _active_module_budget, _code_round_usage, inspect_switch
from provider_switch import seed_switch
from stage_jump import inspect_jump
from review_continuation import _used_review_rounds, inspect_run
import execute_plan as d


class AdoptionReplayTest(unittest.TestCase):
    setUp = fixtures.AdoptionLedgerTest.setUp
    commit = fixtures.AdoptionLedgerTest.commit
    sources = fixtures.AdoptionLedgerTest.sources

    def _replay(self):
        Path('module.py').write_text('x = 2\n')
        Path('test_module.py').write_text('from module import x\nassert x == 2\n')
        self.commit('outside fix to U2')
        self.plan.write_text(self.plan.read_text().replace('Three.', 'Three, amended.'))
        self.commit('accepted updated plan')
        dest = d.head()
        ctx = ledger.select_prefix(d, self.plan, dest, self.sources(), 'U2:review')
        self.assertTrue(ctx['available'])
        ctx.update(plan=str(self.plan), rev=dest, source_runs=[], linked=None)
        run_id = '11111111-1111-4111-8111-111111111111'
        adoption_id = '1234567890abcdef12345678'
        gitdir = Path(d.git('rev-parse','--absolute-git-dir')).resolve()
        artifacts = gitdir / run_id
        artifacts.mkdir()
        runtime = d.HOME
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': dest, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(runtime), 'INPUTS_ADOPTION': adoption_id, 'WORKFLOW_RUN_ID': run_id,
        }))
        d.git('switch','-qc',d.branch(self.plan,dest)+'-'+adoption_id)
        auth = {'authorized_by':'human','executed_by':'agent','reason':'fixed', 'execution':'on-behalf'}
        self.record = dict(id=adoption_id, context=ctx, authorization=auth)
        self.enterContext(patch('adoption_launch.read_record',return_value=self.record))
        self.enterContext(patch('adoption_launch.claim_intake'))
        return dest

    def test_adopted_module_verifies_then_gets_a_fresh_review_and_advances(self):
        dest = self._replay()
        self.assertEqual(d.init(), str(self.plan))
        audit = d.head()
        self.assertNotEqual(audit, dest)
        self.assertEqual(d.run_mode(), 'adopt_module')
        self.assertFalse(d.file_for('verified').exists())
        self.assertEqual(d.load('scope')['base'], self.base)
        self.assertEqual(d.load('partition')['reviewed_sha'], dest)
        self.assertEqual(set(d.skipped_modules()), {'U1','U5'})
        for path in ledger.journal_paths(self.plan):
            self.assertIn('Adopt prior run progress', Path(path).read_text())
        self.assertEqual(ae.verification_route(d), 'evidence')
        with self.assertRaisesRegex(ValueError, 'current evidence'):
            ae.verify(d)
        d.subprocess.run([sys.executable, '-B', 'test_module.py'], check=True)
        evidence = make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                                                          commands=[('python3 test_module.py','passed')])])
        self.assertEqual(ae.verify(d, json.dumps(evidence)), 'verified')
        self.assertEqual(d.load('verified'), ['U2', self.base, audit])
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.begin('code'), audit)
        diff = d.review_patch_path().read_text()
        self.assertIn('x = 2', diff)
        self.assertNotIn('Three, amended.', diff)
        clean = dict(coverage_complete=True, blockers=[], findings=[], summary='Current tree clean')
        with self.assertRaisesRegex(ValueError, 'omitted a disposition'):
            d.review_action(audit, clean)
        fid, = adoption.findings_ids(adoption.active(d))
        clean['summary'] += f'\nAdopted finding {fid}: resolved by the imported change and fresh verification.'
        self.assertEqual(d.review_action(audit, clean), 'clean')
        self.assertEqual(d.advance_continued(), 'again')
        self.assertEqual(d.select()['scope'], 'U3')
        self.assertEqual(d.implementation_route(), 'implement')

    def test_rejected_adoption_receipt_is_reported_as_a_blocker(self):
        self._replay()
        d.init()
        audit = d.head()
        receipt = make_impl_receipt(behavior_change=False, evidence=[make_entry(
            'U2', behavior_changed=False, inspected=['missing_test.py::test_module'])])
        receipt['handoff'] = dict(simplified_through=None, settled_decision_conflicts=[],
                                  proof_tests=['missing_a.py::test_a', 'missing_b.py::test_b'])
        with self.assertRaisesRegex(ValueError, 'existing_tests_inspected'):
            ae.verify(d, json.dumps(receipt))
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['stage'], 'adoption_verified')
        self.assertEqual(blocker['resume_from'], 'adoption_evidence')
        self.assertEqual(blocker['raw_receipt'], receipt)
        for issue in ('behavior_change=false', 'existing_tests_inspected', 'missing_a.py', 'missing_b.py'):
            self.assertIn(issue, blocker['reason'])
        with self.assertRaisesRegex(ValueError, 'automatic retry not permitted'):
            ae.verify(d, json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, '--from adoption_evidence'):
            d.sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.load('stage-blocker'), blocker)
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertEqual(d.head(), audit)
        self.assertFalse(d.file_for('adoption-verified').exists())

    def test_collects_shape_and_grounding_issues_in_the_same_rejection(self):
        self._replay()
        d.init()
        bad = make_entry('U2', inspected=['missing_test.py'], added=['test_module.py'])
        bad['commands_run'] = [dict(command='', status='invalid', outcome='')]
        bad['red_or_characterization'] = 42
        receipt = make_impl_receipt(evidence=[bad])
        receipt['verification'] = ''
        receipt['handoff'] = dict(simplified_through=None, settled_decision_conflicts=[],
                                  proof_tests=['src/lib.rs::tests::unit'])
        with self.assertRaisesRegex(ValueError, 'adoption evidence receipt rejected'):
            ae.verify(d, json.dumps(receipt))
        reason = d.load('stage-blocker')['reason']
        for issue in ('verification must', '.commands_run[0].command', '.commands_run[0].status',
                      '.commands_run[0].outcome', 'red_or_characterization', 'missing_test.py', 'src/lib.rs'):
            self.assertIn(issue, reason)

    def test_adoption_evidence_inspection_failure_does_not_spend_a_retry(self):
        self._replay()
        d.init()
        receipt = make_impl_receipt(evidence=[make_entry('U2')])
        with patch.object(d.stg, '_validate_module_evidence', side_effect=ve.EvidenceInspectionError('git unavailable')):
            with self.assertRaisesRegex(ve.EvidenceInspectionError, 'git unavailable'):
                ae.verify(d, json.dumps(receipt))
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertFalse(d.file_for('adoption-evidence-retry').exists())

    def test_dispatched_retry_claim_survives_terminal_routing_rollback(self):
        self._replay()
        d.init()
        from provider_switch import _retry_dispatch_intent, _rollback_switch_claim
        import linked_run as lr
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'a' * 24
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        switch_dir.mkdir(parents=True)
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])
        claim.parent.mkdir()
        claim.write_text(json.dumps({'switch_id': sid, 'token': 'fixture'}))
        _retry_dispatch_intent(switch_dir).write_text(json.dumps({'switch_id': sid, 'parent_run_id': run['run_id']}))
        self.assertFalse(_rollback_switch_claim(d, gitdir, claim, switch_dir))
        self.assertTrue(claim.exists())
        self.assertTrue(switch_dir.exists())
        # A prior driver may have been interrupted after moving the intent to the archive.
        _retry_dispatch_intent(switch_dir).replace(switch_dir / 'adoption-retry-dispatch.stale.json')
        self.assertFalse(_rollback_switch_claim(d, gitdir, claim, switch_dir))
        # A launch that provably created no child must not leave the one retry wedged behind the intent.
        self.assertTrue(_rollback_switch_claim(d, gitdir, claim, switch_dir, release_retry=True))
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())

    def test_misrouted_retry_child_is_discarded_only_when_the_checkout_is_unchanged(self):
        self._replay()
        d.init()
        from provider_switch import _retry_dispatch_intent, _rollback_switch_claim
        import linked_run as lr
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'd' * 24
        child = '77777777-7777-4777-8777-777777777777'
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])

        def stage():
            switch_dir.mkdir(parents=True, exist_ok=True)
            claim.parent.mkdir(parents=True, exist_ok=True)
            claim.write_text(json.dumps({'switch_id': sid}))
            (switch_dir / 'claimed-run.json').write_text(json.dumps({'run_id': child}))
            _retry_dispatch_intent(switch_dir).write_text(json.dumps({'switch_id': sid, 'parent_run_id': run['run_id']}))

        digest = d.sd.worktree_digest(d, d.sd.observe_git_state(d, base=self.base))
        state = dict(expected_head=d.head(), base_sha=self.base, artifacts_dir=run['artifacts_dir'],
                     plan_str=str(self.plan), rev=run['rev'])
        stage()
        # A changed checkout keeps the claim even for a discarded child: its edits need inspection.
        self.assertFalse(_rollback_switch_claim(d, gitdir, claim, switch_dir, expected_wt_digest='0' * 64,
                                                stopped_child_id=child, release_retry=True, **state))
        self.assertTrue(claim.exists() and _retry_dispatch_intent(switch_dir).exists())
        with self.assertRaisesRegex(ValueError, 'expected checkout state'):
            _rollback_switch_claim(d, gitdir, claim, switch_dir, stopped_child_id=child)
        # A confirmed unused retry on an unchanged checkout is eligible for automatic cleanup.
        self.assertTrue(_rollback_switch_claim(d, gitdir, claim, switch_dir, expected_wt_digest=digest,
                                               stopped_child_id=child, release_retry=True, **state))
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())
        self.assertFalse(d.file_for('adoption-evidence-retry').exists())

        # Finalization discards a stopped child that never reached a provider, but keeps one whose
        # model turn started: that child is the retry, and a quota stop continues via switch-context.
        import provider_switch as ps
        terminal = {'id': child, 'status': 'failed', 'terminal_record': {
            'run_id': child, 'status': 'failed', 'first_failed_node': 'intake',
            'nodes': [{'node_id': 'intake', 'state': 'failed'}],
        }}
        common = dict(gitdir=gitdir, claim_path=claim, switch_dir=switch_dir, switch_id=sid,
                      parent_run_id=run['run_id'], child_run_id=child,
                      expected_route={'provider': 'pi', 'model': 'b'}, old_route={'provider': 'pi', 'model': 'a'},
                      expected_head=state['expected_head'], expected_wt_digest=digest, base_sha=self.base,
                      plan_str=state['plan_str'], rev=state['rev'], artifacts_dir=run['artifacts_dir'],
                      detached=True, archon_fn=lambda *_: terminal,
                      run_fn=lambda *a, **k: type('Proc', (), {'returncode': 0})())
        stage()
        with self.assertRaisesRegex(ValueError, 'quota') as kept:
            ps._finalize_child_verification(d, **common, stderr_text='quota', precomputed_proof={
                'verified': False, 'status': 'provider_event_failed', 'child_status': 'failed'})
        self.assertIn('claim and pinned runtime were preserved', str(kept.exception))
        self.assertTrue(claim.exists() and _retry_dispatch_intent(switch_dir).exists())
        with self.assertRaisesRegex(ValueError, 'preserved'):
            ps._finalize_child_verification(d, **{**common, 'detached': False}, launch_ok=False, precomputed_proof={
                'verified': False, 'status': 'unverified_no_provider_event', 'child_status': 'running'})
        self.assertTrue(claim.exists())
        no_event = {'verified': False, 'status': 'unverified_no_provider_event', 'child_status': 'failed'}
        # A missing log with a failed collector is ambiguous; a failed Archon lookup is too.
        for ambiguous in (
            {**terminal, 'terminal_record': {**terminal['terminal_record'], 'first_failed_node': 'adoption_evidence',
                'nodes': [{'node_id': 'adoption_evidence', 'state': 'failed'}]}},
            {**terminal, 'terminal_record': None},
        ):
            with self.assertRaisesRegex(ValueError, 'preserved'):
                ps._finalize_child_verification(d, **{**common, 'archon_fn': lambda *_: ambiguous},
                                                precomputed_proof=no_event)
            self.assertTrue(claim.exists() and _retry_dispatch_intent(switch_dir).exists())
        with self.assertRaisesRegex(ValueError, 'rolled back automatically'):
            ps._finalize_child_verification(d, **common, precomputed_proof={
                **no_event, 'status': 'metadata_only_pending_provider_event',
            })
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())
        stage()
        cancelled = {**terminal, 'status': 'cancelled', 'terminal_record': {
            'run_id': child, 'status': 'cancelled', 'nodes': [
                {'node_id': 'adoption_evidence', 'state': 'skipped'}, {'node_id': 'adoption_verified', 'state': 'skipped'}],
        }}
        with self.assertRaisesRegex(ValueError, 'rolled back automatically'):
            ps._finalize_child_verification(d, **{**common, 'archon_fn': lambda *_: cancelled},
                                            precomputed_proof={**no_event, 'child_status': 'cancelled'})
        self.assertFalse(claim.exists())
        stage()
        with self.assertRaisesRegex(ValueError, 'preserved'):
            ps._finalize_child_verification(d, **common, precomputed_proof={
                'verified': False, 'status': 'unverified_no_provider_event', 'child_status': 'completed'})
        self.assertTrue(claim.exists())

    def test_misrouted_collector_cannot_reopen_a_spent_retry(self):
        import provider_switch as ps
        import linked_run as lr

        self._replay()
        d.init()
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'a' * 24
        child_id = '77777777-7777-4777-8777-777777777777'
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        switch_dir.mkdir(parents=True)
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])
        claim.parent.mkdir()
        claim.write_text(json.dumps({'switch_id': sid}))
        (switch_dir / 'claimed-run.json').write_text(json.dumps({'run_id': child_id}))
        ps._retry_dispatch_intent(switch_dir).write_text(json.dumps({'switch_id': sid, 'parent_run_id': run['run_id']}))
        document = {
            'id': child_id, 'status': 'failed', 'metadata': {'inputs': {'switch': sid}},
            'terminal_record': {'run_id': child_id, 'status': 'failed', 'first_failed_node': 'adoption_verified',
                                'nodes': [{'node_id': 'adoption_evidence', 'state': 'completed'},
                                          {'node_id': 'adoption_verified', 'state': 'failed'}]},
        }
        bad_route = json.dumps({'node_id': 'adoption_evidence', 'provider': 'pi', 'model': 'wrong',
                                'type': 'node_start'})
        observed = d.sd.observe_git_state(d, base=self.base)
        def verify():
            return ps._verify_routing_or_rollback(
                d, gitdir=gitdir, claim_path=claim, switch_dir=switch_dir, switch_id=sid,
                parent_run_id=run['run_id'], child_run_id=child_id,
                expected_route={'provider': 'pi', 'model': 'right'}, old_route={'provider': 'pi', 'model': 'wrong'},
                expected_head=d.head(), expected_wt_digest=d.sd.worktree_digest(d, observed), base_sha=self.base,
                plan_str=str(self.plan), rev=run['rev'], artifacts_dir=run['artifacts_dir'],
                archon_fn=lambda *_: document, logs_fn=lambda _: bad_route,
            )
        with self.assertRaisesRegex(ValueError, 'routing error'):
            verify()
        self.assertTrue(claim.exists())
        self.assertTrue(ps._retry_dispatch_intent(switch_dir).exists())

        # Evidence about a losing sibling cannot release the actual intake winner's authorization.
        document['terminal_record'].update(first_failed_node='adoption_evidence',
                                          nodes=[{'node_id': 'adoption_evidence', 'state': 'failed'}])
        winner = switch_dir / 'claimed-run.json'
        winner.write_text(json.dumps({'run_id': '88888888-8888-4888-8888-888888888888'}))
        with self.assertRaisesRegex(ValueError, 'routing error'):
            verify()
        self.assertTrue(claim.exists())
        winner.write_text(json.dumps({'run_id': child_id}))
        successor = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, child_id)
        successor.write_text(json.dumps({'switch_id': 'd' * 24}))
        with self.assertRaisesRegex(ValueError, 'kept the switch claim'):
            verify()
        self.assertTrue(claim.exists())
        successor.unlink()
        receipt_marker = switch_dir / 'retry-receipt.json'
        receipt_marker.write_text(json.dumps({'run_id': child_id, 'digest': 'f' * 64}))
        with self.assertRaisesRegex(ValueError, 'kept the switch claim'):
            verify()
        self.assertTrue(receipt_marker.exists())
        receipt_marker.unlink()
        # A stopped collector that never delivered a receipt can still roll back automatically.
        with self.assertRaisesRegex(ValueError, 'rolled back automatically'):
            verify()
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())

    def test_switch_retirement_reconciles_after_interruption(self):
        import linked_run as lr
        import provider_switch as ps

        self._replay()
        d.init()
        run_id = d.load('run')['run_id']
        gitdir = Path(d.load('run')['git_dir'])
        sid = 'b' * 24
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        switch_dir.mkdir(parents=True)
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run_id)
        claim.parent.mkdir()
        claim.write_text(json.dumps({'switch_id': sid, 'token': 'original'}))
        (switch_dir / 'record.json').write_text('{}')
        with patch.object(ps, '_finish_switch_retirement', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ps._rollback_switch_claim(d, gitdir, claim, switch_dir)
        self.assertTrue(claim.exists())
        self.assertFalse(switch_dir.exists())
        lr.require_unclaimed(gitdir, run_id)  # Preview is read-only and can see past a retired claim.
        self.assertTrue(claim.exists())
        self.assertIsNone(ps._existing_same_route_retry(d, run_id))
        self.assertFalse(claim.exists())
        self.assertFalse(lr.retired_switch_dir(gitdir, sid).exists())
        # A missing runtime without the matching retirement record is not authorization to clean up.
        claim.write_text(json.dumps({'switch_id': sid, 'token': 'unrelated'}))
        with self.assertRaisesRegex(ValueError, 'missing provider switch record'):
            ps._existing_same_route_retry(d, run_id)
        self.assertTrue(claim.exists())

    def test_invalid_proof_or_summary_is_a_receipt_rejection_not_implementation(self):
        for invalid in ('proof', 'summary', 'sidecar', 'decision'):
            with self.subTest(invalid=invalid):
                if invalid == 'proof':
                    self._replay()
                    d.init()
                receipt = make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                    commands=[('python3 test_module.py', 'passed')])])
                if invalid == 'proof':
                    receipt['handoff'] = dict(simplified_through=None, proof_tests=['absent_test.py'], settled_decision_conflicts=[])
                    error = 'proof_tests must name existing'
                else:
                    receipt['verification'] = ' '
                    error = 'verification must be a nonempty string'
                if invalid == 'decision':
                    receipt['handoff'] = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[
                        dict(decision='Which policy applies?', evidence='Requirements disagree.', routing='blocker')])
                    with self.assertRaisesRegex(ValueError, 'blocking settled decision conflicts'):
                        ae.verify(d, json.dumps(receipt))
                    self.assertEqual(d.load('stage-blocker')['category'], 'human_decision_required')
                    continue
                if invalid == 'sidecar':
                    sidecar = patch.object(ae.sb, '_write_evidence_file', side_effect=OSError('unavailable'))
                else:
                    from contextlib import nullcontext
                    sidecar = nullcontext()
                with sidecar, self.assertRaisesRegex(ValueError, error) as failure:
                    ae.verify(d, json.dumps(receipt))
                blocker = d.load('stage-blocker')
                self.assertEqual(blocker['resume_from'], 'adoption_evidence')
                artifacts = d.file_for('stage-blocker').parent
                self.assertIsNotNone(ae.receipt_rejection(artifacts, 'adoption_verified', str(failure.exception), None))
                self.assertIsNone(ae.receipt_rejection(artifacts, 'adoption_verified', 'Git is unavailable', None))
                self.assertIsNone(ae.receipt_rejection(artifacts, 'adoption_verified',
                    str(failure.exception).replace(f"attempt={blocker['attempt']};", 'attempt=0;'), None))
                d.file_for('stage-blocker').unlink()

    def test_same_route_retry_reuses_pending_claim_token(self):
        self._replay()
        d.init()
        import linked_run as lr
        from provider_inspect import encode_token
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'a' * 24
        route = dict(provider='pi', model='fixture/route-a', effort='medium', scope='remaining')
        token = encode_token(route, 'c' * 64)
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        switch_dir.mkdir(parents=True)
        rec = dict(switch_id=sid, parent_run_id=run['run_id'], branch=run['branch'], token=token,
                   old_route=route, requested_route=route, adoption_resume={'receipt_retry': 'bad paths'})
        (switch_dir / 'record.json').write_text(json.dumps(rec))
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])
        claim.parent.mkdir()
        claim.write_text(json.dumps(dict(switch_id=sid, token=token)))
        with patch('provider_switch.inspect_switch', side_effect=AssertionError('already claimed')), \
             patch('provider_switch.execute_switch') as launch:
            d.sd.resume_stage_cli(d, ['--from', 'adoption_evidence', '--run', run['run_id']])
        self.assertEqual(launch.call_args.args[1].context, token)
        (switch_dir / 'record.json').write_text(json.dumps({**rec, 'requested_route': {**route, 'model': 'route-b'}}))
        with self.assertRaisesRegex(ValueError, 'different provider switch'):
            d.sd.resume_stage_cli(d, ['--from', 'adoption_evidence', '--run', run['run_id']])

    def test_legacy_rejection_requires_the_exact_gate_shape(self):
        self._replay()
        d.init()
        root = d.file_for('run').parent
        node = 'adoption_verified'
        failed = dict(node_id=node, state='failed', failure_kind='exec_failed')
        collector = dict(node_id='adoption_evidence', state='completed')
        error = "U2: existing_tests_inspected path 'test_module.py::test_case' does not exist"
        self.assertEqual(ae.receipt_rejection(root, node, error, {'nodes': [collector, failed]}),
                         {'reason': error, 'blocker': None})
        self.assertIsNone(ae.receipt_rejection(root, node, error, {'nodes': [failed]}))
        self.assertIsNone(ae.receipt_rejection(root, node, 'Git is unavailable', {'nodes': [collector, failed]}))

    def test_retry_collector_quota_switch_carries_the_retry_but_second_rejection_does_not(self):
        self._replay()
        d.init()
        record = {**self.record, 'digest': 'fixture-digest',
                  'context': {**self.record['context'], 'require_independent_peer': False}}
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        root = d.file_for('run').parent
        spent = ve.adoption_retry_diagnostics('bad paths')
        d.store('adoption-evidence-retry', spent)
        quota = {'category': 'quota_exhausted', 'stuck_node': 'adoption_evidence'}
        state = ae.inspect_evidence_switch(d, root, quota)
        self.assertEqual(state['receipt_retry'], 'bad paths')
        with self.assertRaisesRegex(ValueError, 'retry already used'):
            ae.inspect_evidence_switch(d, root, {'category': 'invalid_response', 'stuck_node': 'adoption_verified'})
        with self.assertRaisesRegex(ValueError, 'retry already used'):
            ae.inspect_evidence_switch(d, root, quota, retry={'reason': 'again', 'blocker': None})
        with self.assertRaisesRegex(ValueError, 'needs inspection'):
            ae.inspect_evidence_switch(d, root, {**quota, 'category': 'invalid_response'})
        d.store('adoption-evidence-retry', {'reason': 'bad `paths`'})
        with self.assertRaisesRegex(ValueError, 'cannot be carried'):
            ae.inspect_evidence_switch(d, root, quota)

    def test_evidence_rejection_must_match_the_stored_blocker_and_adoption(self):
        self._replay()
        d.init()
        record = {**self.record, 'digest': 'fixture-digest',
                  'context': {**self.record['context'], 'require_independent_peer': False}}
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        root = d.file_for('run').parent
        marker = d.load('adoption')
        diagnosis = {'category': 'invalid_response', 'stuck_node': 'adoption_verified'}
        blocker = {'module': marker['active']['scope'], 'reason': 'bad',
                   'observed_git': {'head': marker['audit'], 'base': marker['active']['base'], 'dirty': False}}
        d.store('stage-blocker', blocker)
        with self.assertRaisesRegex(ValueError, 'resolve the active stage blocker'):
            ae.inspect_evidence_switch(d, root, diagnosis, retry={'reason': 'bad', 'blocker': {**blocker, 'reason': 'other'}})
        for key, value in (('head', 'f' * 40), ('base', 'f' * 40), ('dirty', True)):
            stale = {**blocker, 'observed_git': {**blocker['observed_git'], key: value}}
            d.store('stage-blocker', stale)
            with self.assertRaisesRegex(ValueError, 'no longer matches the adoption'):
                ae.inspect_evidence_switch(d, root, diagnosis, retry={'reason': 'bad', 'blocker': stale})
        observation_lost = {**blocker, 'observed_git': {'head': 'unknown', 'base': marker['active']['base'],
            'dirty': None, 'inspection_error': 'Git unavailable'}, 'checked_adoption': {
            'id': marker['id'], 'audit': marker['audit'], 'scope': marker['active']['scope'], 'base': marker['active']['base']}}
        d.store('stage-blocker', observation_lost)
        self.assertEqual(ae.inspect_evidence_switch(d, root, diagnosis,
            retry={'reason': 'bad', 'blocker': observation_lost})['receipt_retry'], 'bad')
        stale = {**blocker, 'module': 'U9'}
        d.store('stage-blocker', stale)
        with self.assertRaisesRegex(ValueError, 'no longer matches the adoption'):
            ae.inspect_evidence_switch(d, root, diagnosis, retry={'reason': 'bad', 'blocker': stale})
        d.store('stage-blocker', blocker)
        self.assertEqual(ae.inspect_evidence_switch(
            d, root, diagnosis, retry={'reason': 'bad', 'blocker': blocker})['receipt_retry'], 'bad')

    def test_clean_retry_launch_failure_rolls_back_intent_and_allows_retry(self):
        self._replay()
        d.init()
        import subprocess
        import provider_switch as ps
        import linked_run as lr
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'b' * 24
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        (switch_dir / 'runtime' / 'assets').mkdir(parents=True)
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])
        claim.parent.mkdir(parents=True, exist_ok=True)
        claim.write_text(json.dumps({'switch_id': sid}))
        runs_dir = Path(run['artifacts_dir']).parent
        ctx = {
            'run_id': run['run_id'], 'parent_status': 'failed', 'plan': str(self.plan), 'rev': run['rev'],
            'head': d.head(), 'base': self.base, 'adoption_evidence_retry': 'bad paths',
            'worktree_state': {'worktree_digest': '0' * 64},
            'route': {'old': {'provider': 'pi', 'model': 'a'}, 'resolved': {'provider': 'pi', 'model': 'a', 'effort': None}},
            'resume_plan': {'first_unfinished_stage': 'adoption_evidence', 'active_scope': 'U2', 'remaining_rounds': 1},
        }
        state = {'project_id': 'p1', 'cwd': Path.cwd(), 'runs_dir': runs_dir, 'parent_artifacts': run['artifacts_dir']}
        args = type('A', (), {'authorized_by': 'human', 'execution': 'direct-human'})()
        failed_proc = subprocess.CompletedProcess(['archon'], 1, '', 'archon lost the launch acknowledgement')
        def unavailable(*a, **k):
            raise FileNotFoundError('archon executable not found')
        with self.assertRaises(FileNotFoundError):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=False, env={}, call_archon=lambda *_: [],
                call_run=unavailable, logs_fn=None,
            )
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())
        # A timed-out Archon command may still register a child after lookup returns no match.
        (switch_dir / 'runtime' / 'assets').mkdir(parents=True)
        claim.write_text(json.dumps({'switch_id': sid}))
        def timeout(*a, **k):
            raise subprocess.TimeoutExpired(a[0], k['timeout'])
        with self.assertRaises(subprocess.TimeoutExpired):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=False, env={}, call_archon=lambda *_: [],
                call_run=timeout, logs_fn=None,
            )
        self.assertTrue(claim.exists())
        self.assertTrue(ps._retry_dispatch_intent(switch_dir).exists())
        ps._retry_dispatch_intent(switch_dir).unlink()
        # A nonzero exit without a visible child is still ambiguous for a detached launch.
        with self.assertRaisesRegex(ValueError, 'failed to start or locate'):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=False, env={}, call_archon=lambda *_: [],
                call_run=lambda *a, **k: failed_proc, logs_fn=None,
            )
        self.assertTrue(ps._retry_dispatch_intent(switch_dir).exists())
        # Rerun after the grace period: bounded lookup finding no child remains ambiguous and must NOT redispatch.
        launches = []
        def relaunch(*a, **k):
            launches.append(a[0])
            return failed_proc
        with patch.object(ps, '_RETRY_DISPATCH_GRACE_SECONDS', 0), \
             self.assertRaisesRegex(ValueError, 'no visible child run after bounded lookup.*no redispatch'):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=True, env={}, call_archon=lambda *_: [],
                call_run=relaunch, logs_fn=None,
            )
        self.assertEqual(launches, [])
        self.assertTrue(claim.exists())
        self.assertTrue(ps._retry_dispatch_intent(switch_dir).exists())
        self.assertFalse((switch_dir / 'adoption-retry-dispatch.stale.json').exists())

        # Positive: provably pre-launch failure (FileNotFoundError) rolls back the switch claim cleanly so a retry can launch.
        ps._retry_dispatch_intent(switch_dir).unlink()
        with self.assertRaises(FileNotFoundError):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=False, env={}, call_archon=lambda *_: [],
                call_run=lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError('archon missing')), logs_fn=None,
            )
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())

    def test_late_intake_winner_replaces_the_provisional_launch_id(self):
        import provider_switch as ps
        self._replay()
        d.init()
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'e' * 24
        directory = gitdir / 'execute-plan-switches' / sid
        directory.mkdir(parents=True)
        winner = '33333333-3333-4333-8333-333333333333'
        provisional = '44444444-4444-4444-8444-444444444444'
        chosen = []
        def verify(d, **kw):
            chosen.append(kw['child_run_id'])
            (directory / 'claimed-run.json').write_text(json.dumps({'run_id': winner}))
            return {'verified': True, 'status': 'verified', 'child_status': 'running'}
        ctx = {'run_id': run['run_id'], 'head': d.head(), 'base': self.base, 'plan': str(self.plan), 'rev': run['rev'],
               'worktree_state': {'worktree_digest': 'fixture'}, 'adoption_evidence_retry': 'rejected',
               'route': {'old': {}, 'requested': {}, 'resolved': {}}, 'resume_plan': {},
               'evidence_reuse': {}, 'peer_eligibility': {}}
        with patch.object(ps, '_verify_routing_or_rollback', side_effect=verify):
            result = ps._verify_and_wait_switch(
                d, gitdir, directory / 'unused-parent-claim', directory, sid, ctx,
                {'parent_artifacts': run['artifacts_dir']}, (provisional, 0, '', ''), detached=True,
                recovering_pending=True, env={}, call_archon=None, call_run=None, logs_fn=None,
                poll_timeout=0, poll_interval=0, fg_wait_step=1,
            )
        self.assertEqual(chosen, [provisional, winner])
        self.assertEqual(result['watcher_reattach'], f'watch-run --run {winner}')
        chosen.clear()
        with patch.object(ps, '_verify_routing_or_rollback', side_effect=verify):
            result = ps._verify_and_wait_switch(
                d, gitdir, directory / 'unused-parent-claim', directory, sid, ctx,
                {'parent_artifacts': run['artifacts_dir']}, (winner, 1, '', 'acknowledgement lost'), detached=True,
                recovering_pending=True, env={}, call_archon=None, call_run=None, logs_fn=None,
                poll_timeout=0, poll_interval=0, fg_wait_step=1,
            )
        self.assertEqual(chosen, [winner])
        self.assertEqual(result['child_run_id'], winner)
        (directory / 'claimed-run.json').unlink()
        queued_proof = {'verified': False, 'status': 'unverified_no_provider_event', 'child_status': 'queued'}
        with patch.object(ps, '_verify_routing_or_rollback', return_value=queued_proof):
            result = ps._verify_and_wait_switch(
                d, gitdir, directory / 'unused-parent-claim', directory, sid, ctx,
                {'parent_artifacts': run['artifacts_dir']}, (provisional, 1, '', 'acknowledgement lost'), detached=True,
                recovering_pending=True, env={}, call_archon=None, call_run=None, logs_fn=None,
                poll_timeout=0, poll_interval=0, fg_wait_step=1,
            )
        self.assertEqual(result['status'], 'pending_routing_verification')
        self.assertEqual(result['child_run_id'], provisional)
        with patch.object(ps, '_verify_routing_or_rollback', return_value=queued_proof), \
             patch.object(ps, '_finalize_child_verification', side_effect=verify):
            result = ps._verify_and_wait_switch(
                d, gitdir, directory / 'unused-parent-claim', directory, sid, ctx,
                {'parent_artifacts': run['artifacts_dir']}, (provisional, 1, '', 'acknowledgement lost'), detached=True,
                recovering_pending=True, env={}, call_archon=None, call_run=None, logs_fn=None,
                poll_timeout=0, poll_interval=0, fg_wait_step=1,
            )
        self.assertEqual(result['child_run_id'], winner)
        # The public reattach command must follow the same intake claim if it appears during verification.
        import linked_run as lr
        from types import SimpleNamespace
        (directory / 'claimed-run.json').unlink()
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])
        claim.parent.mkdir()
        claim.write_text(json.dumps({'switch_id': sid, 'token': 'fixture'}))
        (directory / 'record.json').write_text(json.dumps({
            'parent_artifacts': run['artifacts_dir'], 'project_id': 'fixture', 'resolved_route': {},
            'requested_route': {}, 'old_route': {}, 'head': d.head(), 'worktree_digest': 'fixture',
            'base': self.base, 'plan': str(self.plan), 'rev': run['rev'],
            'resume_mode': 'switch_adoption_evidence', 'first_unfinished_stage': 'adoption_evidence',
            'active_scope': 'U2', 'remaining_rounds': 1, 'evidence_reuse': {}, 'peer_eligibility': {},
            'adoption_resume': {'receipt_retry': 'rejected'},
        }))
        chosen.clear()
        with patch.object(ps, 'locate_child_run', return_value=provisional), \
             patch.object(ps, '_verify_routing_or_rollback', return_value=queued_proof), \
             patch.object(ps, '_finalize_child_verification', side_effect=verify):
            recovered = ps.execute_switch(d, SimpleNamespace(run=run['run_id'], context='fixture', detach=True))
        self.assertEqual(chosen, [provisional, winner])
        self.assertEqual(recovered['watcher_reattach'], f'watch-run --run {winner}')
        # If the winner appears as the provisional child is finalized in foreground mode, wait on it.
        (directory / 'claimed-run.json').unlink()
        def early(d, **kw):
            child = kw['child_run_id']
            return {'verified': True, 'status': 'verified', 'child_status': 'running' if child == winner else 'failed'}
        def final(d, **kw):
            (directory / 'claimed-run.json').write_text(json.dumps({'run_id': winner}))
            return {'verified': True, 'status': 'verified',
                    'child_status': 'completed' if kw['child_run_id'] == winner else 'failed'}
        waits = []
        def wait(cmd, **kwargs):
            waits.append(cmd)
            return SimpleNamespace(returncode=0, stdout='', stderr='')
        with patch.object(ps, '_verify_routing_or_rollback', side_effect=early), \
             patch.object(ps, '_finalize_child_verification', side_effect=final):
            result = ps._verify_and_wait_switch(
                d, gitdir, claim, directory, sid, ctx, {'parent_artifacts': run['artifacts_dir']},
                (provisional, 0, '', ''), detached=False, recovering_pending=True, env={},
                call_archon=None, call_run=wait, logs_fn=None, poll_timeout=0, poll_interval=0, fg_wait_step=1,
            )
        self.assertEqual(waits, [['archon', 'workflow', 'wait', winner, '--json']])
        self.assertEqual(result['child_run_id'], winner)
        waits.clear()
        (directory / 'claimed-run.json').unlink()
        with patch.object(ps, 'locate_child_run', return_value=provisional), \
             patch.object(ps, '_verify_routing_or_rollback', side_effect=early), \
             patch.object(ps, '_finalize_child_verification', side_effect=final):
            recovered = ps.execute_switch(d, SimpleNamespace(run=run['run_id'], context='fixture', detach=False), run_fn=wait)
        self.assertEqual(waits, [['archon', 'workflow', 'wait', winner, '--json']])
        self.assertTrue(recovered['recovered_existing_child'])
        self.assertEqual(recovered['child_run_id'], winner)

    def test_retry_dispatch_intent_waits_for_a_delayed_child_before_relaunching(self):
        self._replay()
        d.init()
        import provider_switch as ps
        import linked_run as lr
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        sid = 'e' * 24
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        switch_dir.mkdir(parents=True)
        runs_dir = Path(run['artifacts_dir']).parent
        intent = ps._retry_dispatch_intent(switch_dir)
        clock = [1000.0]
        def write_intent(**extra):
            intent.write_text(json.dumps({'switch_id': sid, 'parent_run_id': run['run_id'],
                                          'dispatched_at': datetime.fromtimestamp(clock[0], timezone.utc).isoformat(),
                                          **extra}))
        def resolve(sleep_fn, archon=lambda *_: []):
            return ps._resolve_retry_dispatch_intent(
                intent, switch_dir, sid, run['run_id'], 'p1', runs_dir, archon,
                grace=120, poll=5, sleep_fn=sleep_fn, now_fn=lambda: clock[0])
        child = '88888888-8888-4888-8888-888888888888'
        def delayed_child(seconds):
            clock[0] += seconds
            if clock[0] >= 1030:
                (runs_dir / child).mkdir(exist_ok=True)
                (runs_dir / child / 'execute-plan-switch.json').write_text(json.dumps({'switch_id': sid}))
        write_intent()
        self.assertEqual(resolve(delayed_child), child)
        self.assertTrue(intent.exists())
        shutil.rmtree(runs_dir / child)
        # After the grace period, an empty bounded lookup remains ambiguous: keep intent and block rather than relaunch.
        clock[0] = 2000.0
        write_intent()
        slept = []
        def tick(seconds):
            slept.append(seconds)
            clock[0] += seconds
        with self.assertRaisesRegex(ValueError, 'no visible child run after bounded lookup.*no redispatch') as exc_ctx:
            resolve(tick)
        self.assertIn(str(switch_dir), str(exc_ctx.exception))
        self.assertNotIn('before clearing', str(exc_ctx.exception))
        self.assertEqual(sum(slept), 120)
        self.assertTrue(intent.exists())
        self.assertFalse((switch_dir / 'adoption-retry-dispatch.stale.json').exists())
        # Legacy .stale.json from an older driver still fences redispatch in _launch_and_verify_switch.
        from types import SimpleNamespace
        stale = ps._stale_retry_dispatch(switch_dir)
        intent.replace(stale)
        self.assertFalse(intent.exists())
        called_run = []
        launch_ctx = {
            'run_id': run['run_id'], 'parent_status': 'failed', 'plan': str(self.plan), 'rev': self.base,
            'adoption_evidence_retry': True,
            'route': {'old': {'provider': 'claude', 'model': 'claude-opus-4-6'},
                      'resolved': {'provider': 'claude', 'model': 'claude-opus-4-6'}},
            'resume_plan': {'first_unfinished_stage': 'adoption_evidence', 'active_scope': 'U2', 'remaining_rounds': 10},
        }
        launch_state = {'project_id': 'p1', 'cwd': Path.cwd(), 'runs_dir': runs_dir}
        launch_args = SimpleNamespace(authorized_by='human', execution='agent')
        with patch.object(ps, '_RETRY_DISPATCH_GRACE_SECONDS', 0):
            with self.assertRaisesRegex(ValueError, 'no visible child run after bounded lookup.*no redispatch'):
                ps._launch_and_verify_switch(
                    d, gitdir, switch_dir / 'claim.json', switch_dir, sid,
                    launch_ctx, launch_state, launch_args, detached=True, recovering_pending=True,
                    env=os.environ, call_archon=lambda *_: [], call_run=lambda *a, **kw: called_run.append(a),
                    logs_fn=lambda *_: [], poll_timeout=1, poll_interval=1, fg_wait_step=1,
                )
        self.assertEqual(called_run, [])
        self.assertTrue(stale.exists())
        stale.unlink()
        # An Archon lookup failure never retires the intent.
        write_intent()
        def broken(*_):
            raise ValueError('archon unavailable')
        with self.assertRaisesRegex(ValueError, 'archon unavailable'):
            resolve(tick, archon=broken)
        self.assertTrue(intent.exists())
        # An intent for another switch or parent is refused rather than retired.
        intent.write_text(json.dumps({'switch_id': 'f' * 24, 'parent_run_id': run['run_id']}))
        with self.assertRaisesRegex(ValueError, 'does not belong to this switch'):
            resolve(tick)
        self.assertTrue(intent.exists())
        # A late child from the retired dispatch cannot collect a second receipt: the switch
        # authorization is single-use and bound to whichever child run claims it first.
        claimed = switch_dir / 'claimed-run.json'
        claimed.write_text(json.dumps({'run_id': child}))
        with self.assertRaisesRegex(ValueError, 'different run'):
            d.claim_run_authorization(claimed, 'provider switch authorization belongs to a different run')

    def test_validate_parent_chain_rejects_forged_retry_lineage(self):
        self._replay()
        d.init()
        import linked_run as lr
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        artifacts = Path(run['artifacts_dir'])
        sid = 'c' * 24
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        switch_dir.mkdir(parents=True)
        limits = d.review_limits()
        sw_art = {k: 'v' for k in lr.IMMUTABLE_SWITCH_KEYS}
        sw_art.update(switch_id=sid, root_run_id=run['run_id'], parent_run_id=run['run_id'], plan=str(self.plan), rev=run['rev'], original_limits=limits)
        d.store('switch', sw_art)
        d.store('adoption-evidence-retry', ve.adoption_retry_diagnostics('bad paths'))
        rec = {
            **sw_art, 'original_limits': limits,
            'adoption_resume': {
                'marker': d.load('adoption'), 'intent': d.load('adoption-commit'), 'receipt_retry': 'bad paths',
            },
        }
        (switch_dir / 'record.json').write_text(json.dumps(rec))
        root_id, _, _ = lr.validate_parent_chain(gitdir, d.HOME, artifacts, 'switch', sid, run['run_id'])
        self.assertEqual(root_id, run['run_id'])
        d.store('adoption-evidence-retry', {'reason': 'tampered'})
        with self.assertRaisesRegex(ValueError, 'differs from lineage'):
            lr.validate_parent_chain(gitdir, d.HOME, artifacts, 'switch', sid, run['run_id'])

    def test_same_route_retry_refuses_quota_failed_retry_child_and_run_watch_guidance(self):
        import run_watch as rw
        first_opts = rw._failure_recovery_options(
            '11111111-1111-4111-8111-111111111111', 'adoption_verified', 'bad path', 'exec_failed',
            recovery_active=None, has_decisions=False,
            stage_blocker_active={'stage': 'adoption_verified', 'resume_from': 'adoption_evidence'},
        )
        self.assertTrue(any('resume-stage --from adoption_evidence --run' in o for o in first_opts))
        exhausted_opts = rw._failure_recovery_options(
            '11111111-1111-4111-8111-111111111111', 'adoption_verified', 'reworded message', 'exec_failed',
            recovery_active=None, has_decisions=False,
            stage_blocker_active={'stage': 'adoption_verified', 'resume_from': 'unknown_state'},
        )
        self.assertTrue(any('exhausted' in o for o in exhausted_opts))
        dest = self._replay()
        d.init()
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        parent = Path(run['artifacts_dir'])
        branch = d.git('branch', '--show-current')
        d.store('adoption-evidence-retry', ve.adoption_retry_diagnostics('bad paths'))
        record = {**self.record, 'context': {**self.record['context'], 'require_independent_peer': False,
                  'original_limits': d.review_limits()}, 'digest': 'fixture-digest', 'branch': branch,
                  'plan': str(self.plan), 'rev': dest, 'gitdir': str(gitdir)}
        (gitdir / 'execute-plan-adoption.json').touch()
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        self.enterContext(patch('adoption_launch._proofs', return_value=run['run_id']))
        failure = dict(first_failed_node='adoption_evidence', nodes=[dict(
            node_id='adoption_evidence', state='failed', error='usage limit reached')])
        run_doc = dict(status='failed', metadata={'ai_configuration': {'provider': 'pi', 'model': 'fixture/route-a', 'effort': 'medium'}})
        run_info = (run_doc, failure, Path.cwd(), gitdir, gitdir, 'fixture-project', parent,
                    {'rev': dest, 'plan': str(self.plan)}, (d.HOME, 'adoption', record['id']))
        self.enterContext(patch('provider_inspect.resolve_run', return_value=run_info))
        with self.assertRaisesRegex(ValueError, 'rejected evidence receipt'):
            inspect_switch(d, run['run_id'], None, None, None, 'remaining', same_route_retry=True, archon_fn=lambda *_: None)
        route = dict(provider='pi', model='fixture/route-b', effort='medium', scope='remaining')
        preflight = dict(passed=True, requested=route, resolved={k: v for k, v in route.items() if k != 'scope'},
                         observed={}, cli_reachable=True, cli_path='/fixture', workflow_adapter_available=True,
                         installed_providers=['pi'], execution_path='fixture', unsupported_capabilities=[],
                         actionable_instructions=[], checks=[])
        with patch('provider_inspect.preflight_route', return_value=preflight):
            preview, _ = inspect_switch(d, run['run_id'], 'pi', 'fixture/route-b', 'medium', 'remaining', archon_fn=lambda *_: None)
        self.assertEqual(preview['stop_diagnosis']['category'], 'quota_exhausted')
        self.assertEqual(preview['adoption_evidence_retry'], 'bad paths')

    def test_adoption_stage_status_only_needs_artifacts_dir(self):
        dest = self._replay()
        d.init()
        gitdir = Path(d.load('run')['git_dir'])
        (gitdir / 'execute-plan-adoption.json').touch()
        record = {**self.record, 'branch': d.git('branch', '--show-current'),
                  'plan': str(self.plan), 'rev': dest, 'gitdir': str(gitdir)}
        with patch('adoption_launch.inspect_record', return_value=record), patch.dict(os.environ):
            for key in ('INPUTS_REV', 'INPUTS_PLAN', 'INPUTS_ADOPTION', 'INPUTS_HOME'):
                os.environ.pop(key, None)
            self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'U2:verify')
            self.assertNotIn('INPUTS_REV', os.environ)

    def test_failed_adoption_model_node_is_a_resumable_checkpoint(self):
        dest = self._replay()
        d.init()
        audit = d.head()
        marker = d.load('adoption')
        diagnosis = {'category': 'quota_exhausted', 'stuck_node': 'adoption_evidence'}
        record = {**self.record, 'digest': 'fixture-digest',
                  'context': {**self.record['context'], 'require_independent_peer': False}}
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        state = ae.inspect_evidence_switch(d, d.file_for('run').parent, diagnosis)
        self.assertEqual(state['marker'], marker)
        self.assertEqual(state['intent'], d.load('adoption-commit'))
        self.assertEqual(d.head(), audit)
        self.assertEqual(d.git('rev-list', '--count', f'{dest}..HEAD'), '1')
        self.assertIsNone(ae.inspect_evidence_switch(d, d.file_for('run').parent,
                                                            {**diagnosis, 'stuck_node': 'modules.implement'}))

    def test_switch_context_and_intake_resume_adoption_without_moving_git(self):
        self._switch_and_seed()

    def test_rejected_receipt_can_retry_same_route_or_switch_and_collect_once(self):
        self._switch_and_seed(rejected=True)

    def test_second_rejected_receipt_cannot_switch_again(self):
        self._switch_and_seed(rejected=True, reject_retry=True)

    def test_quota_stopped_linked_child_transfers_the_retry_to_a_second_switch(self):
        self._switch_and_seed(rejected=True, transfer_retry=True)

    def test_recheck_preserves_an_exhausted_switch_receipt_and_resumes_its_owner(self):
        self._switch_and_seed(rejected=True, recheck_retry=True)

    def _switch_and_seed(self, *, rejected=False, reject_retry=False, transfer_retry=False, recheck_retry=False):
        dest = self._replay()
        d.init()
        audit = d.head()
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        parent = Path(run['artifacts_dir'])
        marker = d.load('adoption')
        branch = d.git('branch', '--show-current')
        journal_bytes = {path: Path(path).read_bytes() for path in ledger.journal_paths(self.plan)}
        limits = d.review_limits()
        ctx = {**self.record['context'], 'require_independent_peer': False, 'original_limits': limits}
        record = {**self.record, 'context': ctx, 'digest': 'fixture-digest', 'branch': branch,
                  'plan': str(self.plan), 'rev': dest, 'gitdir': str(gitdir)}
        (gitdir / 'execute-plan-adoption.json').touch()
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        self.enterContext(patch('adoption_launch._proofs', return_value=run['run_id']))
        if rejected:
            bad_receipt = make_impl_receipt(behavior_change=False, evidence=[make_entry(
                'U2', behavior_changed=False, inspected=['missing_test.py::test_module'])])
            with self.assertRaisesRegex(ValueError, 'existing_tests_inspected') as rejection:
                ae.verify(d, json.dumps(bad_receipt))
            self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'adoption_evidence')
            failure = dict(first_failed_node='adoption_verified', nodes=[
                dict(node_id='adoption_evidence', state='completed'),
                dict(node_id='adoption_verified', state='failed', failure_kind='exec_failed', error=str(rejection.exception))])
        else:
            failure = dict(first_failed_node='adoption_evidence', nodes=[dict(node_id='adoption_evidence',
                state='failed', error='The ChatGPT user has reached their Subscription Sharing usage limit')])
        run_doc = dict(status='failed', metadata={'ai_configuration':
                       {'provider':'pi', 'model':'fixture/route-a', 'effort':'medium'}})
        run_info = (run_doc, failure, Path.cwd(), gitdir, gitdir, 'fixture-project', parent,
                    {'rev': dest, 'plan': str(self.plan)}, (d.HOME, 'adoption', record['id']))
        self.enterContext(patch('provider_inspect.resolve_run', return_value=run_info))
        self.enterContext(patch('stage_jump.resolve_run', return_value=run_info))
        self.enterContext(patch('review_continuation.resolve_failed_run', return_value=run_info))
        route = dict(provider='pi', model='fixture/route-b', effort='medium', scope='remaining')
        preflight = dict(passed=True, requested=route, resolved={k:v for k,v in route.items() if k != 'scope'},
                         observed={}, cli_reachable=True, cli_path='/fixture', workflow_adapter_available=True,
                         installed_providers=['pi'], execution_path='fixture', unsupported_capabilities=[],
                         actionable_instructions=[], checks=[])
        kwargs = dict(archon_fn=lambda *_: None)
        with patch('provider_inspect.preflight_route', return_value=preflight):
            preview, state = inspect_switch(d, run['run_id'], 'pi', 'fixture/route-b', 'medium', 'remaining', **kwargs)
        self.assertEqual(preview['resume_plan']['first_unfinished_stage'], 'adoption_evidence')
        self.assertEqual(preview['stop_diagnosis']['category'], 'invalid_response' if rejected else 'quota_exhausted')
        if rejected:
            self.assertIn('existing_tests_inspected', preview['adoption_evidence_retry'])
            same_route = {**route, 'model': 'fixture/route-a'}
            same_preflight = {**preflight, 'requested': same_route,
                              'resolved': {k:v for k,v in same_route.items() if k != 'scope'}}
            with patch('provider_inspect.preflight_route', return_value=same_preflight), \
                 patch('provider_switch.execute_switch') as launch:
                d.sd.resume_stage_cli(d, ['--from', 'adoption_evidence', '--run', run['run_id']])
            args = launch.call_args.args[1]
            self.assertEqual((args.provider, args.model, args.effort), ('pi', 'fixture/route-a', 'medium'))
            self.assertTrue(args.detach)
        else:
            jumped, _ = inspect_jump(d, run['run_id'], 'U3:implement')
            self.assertEqual(jumped['branch'], branch)
        with self.assertRaisesRegex(ValueError, 'not.*exhaust|round budget'):
            inspect_run(d, run['run_id'], 2)
        d.git('switch', '-qc', 'different-branch')
        for action in (lambda: inspect_switch(d, run['run_id'], 'pi', 'fixture/route-b', 'medium', 'remaining'),
                       lambda: inspect_jump(d, run['run_id'], 'U3:implement'), lambda: inspect_run(d, run['run_id'], 2)):
            with self.assertRaisesRegex(ValueError, 'not on the run branch'):
                action()
        d.git('switch', '-q', branch)
        switch_id = 'a' * 24
        switch_dir = gitdir / 'execute-plan-switches' / switch_id
        runtime = switch_dir / 'runtime'
        runtime.mkdir(parents=True)
        child_id = '22222222-2222-4222-8222-222222222222'
        child = gitdir / child_id
        child.mkdir()
        resume = preview['resume_plan']
        keys = ('resume_mode', 'first_unfinished_stage', 'active_scope', 'used_rounds', 'current_budget',
                'remaining_rounds', 'original_limits', 'plan_accepted_by_human')
        stored = {**state, **{k: resume[k] for k in keys}, 'switch_id': switch_id, 'parent_run_id': run['run_id'],
                  'plan': str(self.plan), 'rev': dest, 'head': audit, 'branch': branch, 'base': self.base,
                  'root_run_id': preview['root_run_id'],
                  'created_at': 'fixture', 'authorization': {}, 'scope': 'remaining', 'old_route': {},
                  'requested_route': route, 'resolved_route': preflight['resolved'], 'peer_eligibility': {},
                  'stop_diagnosis': preview['stop_diagnosis'], 'patch_sha256': None,
                  'worktree_digest': preview['worktree_state']['worktree_digest'], 'evidence_reuse': preview['evidence_reuse']}
        if rejected:
            import linked_run as lr
            stored['token'] = preview['token']
            parent_claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])
            parent_claim.parent.mkdir(exist_ok=True)
            parent_claim.write_text(json.dumps({'switch_id': switch_id, 'token': preview['token']}))
        (switch_dir / 'record.json').write_text(json.dumps(stored, default=str))
        if rejected:
            status = d.sd.stage_status(d)
            self.assertEqual(status['adoption_retry_dispatch'], {'switch_id': switch_id, 'child_run_id': None})
            self.assertEqual(status['first_unverified_step'], 'unknown_state')
        with patch.object(d, 'HOME', runtime), patch.dict(os.environ, {'ARTIFACTS_DIR': str(child), 'INPUTS_HOME': str(runtime),
                'INPUTS_ADOPTION': '', 'INPUTS_SWITCH': switch_id}):
            seed_switch(d, self.plan, dest, switch_id)
            self.assertEqual(d.run_mode(), 'adopt_module')
            self.assertEqual(ae.verification_route(d), 'evidence')
            self.assertEqual(d.load('adoption'), marker)
            self.assertEqual(d.load('scope')['base'], self.base)
            self.assertEqual(d.head(), audit)
            self.assertEqual(journal_bytes, {path: Path(path).read_bytes() for path in journal_bytes})
            receipt = make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                                                            commands=[('python3 test_module.py', 'passed')])])
            if rejected:
                self.assertIn('existing_tests_inspected', d.load('adoption-evidence-retry')['reason'])
                ae.validate_resumed_evidence(d, marker)
                seeded_retry = d.load('adoption-evidence-retry')
                d.store('adoption-evidence-retry', {'reason': 'forged'})
                with self.assertRaisesRegex(ValueError, 'differs from authorization'):
                    ae.validate_resumed_evidence(d, marker)
                d.store('adoption-evidence-retry', seeded_retry)
                import linked_run as lr
                successor = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, child_id)
                successor.parent.mkdir(exist_ok=True)
                successor.write_text(json.dumps({'switch_id': 'b' * 24}))
                with self.assertRaisesRegex(ValueError, 'already has a provider switch'):
                    ae.verification_route(d)
                with self.assertRaisesRegex(ValueError, 'already has a provider switch'):
                    ae.verify(d, json.dumps(receipt))
                self.assertFalse((switch_dir / 'retry-receipt.json').exists())
                successor.unlink()
                self.assertEqual(ae.verification_route(d), 'evidence')
                with patch.dict(os.environ, {'INPUTS_SWITCH': switch_id}):
                    d.file_for('switch').unlink()
                    d.file_for('adoption-evidence-retry').unlink()
                    with self.assertRaisesRegex(ValueError, 'missing adoption retry switch authorization'):
                        ae.verify(d, json.dumps(receipt))
                    seed_switch(d, self.plan, dest, switch_id)
                identity = d.load('run')
                d.store('run', {**identity, 'artifacts_dir': str(parent)})
                with self.assertRaisesRegex(ValueError, 'run marker does not match this artifact directory'):
                    ae.verify(d, json.dumps(receipt))
                d.store('run', identity)
                intake_record = switch_dir / 'claimed-run.json'
                intake_record.write_text(json.dumps({**identity, 'artifacts_dir': str(parent)}))
                with self.assertRaisesRegex(ValueError, 'intake belongs to a different run or artifact directory'):
                    ae.verify(d, json.dumps(receipt))
                intake_record.write_text(json.dumps(identity))
                correct_event = dict(node_id='adoption_evidence', **preflight['resolved'], ok=True)
                for logs in ('', json.dumps({**correct_event, 'model': 'fixture/wrong-route'}),
                             json.dumps({**correct_event, 'node_id': 'continued_module_review.code_review'})):
                    with patch('provider_routing.fetch_workflow_logs', return_value=logs):
                        with self.assertRaisesRegex(ValueError, 'collector route is not verified'):
                            ae.verify(d, json.dumps(receipt))
                    self.assertFalse(d.file_for('adoption-verified').exists())
                    self.assertFalse((switch_dir / 'retry-receipt.json').exists())
                self.enterContext(patch('provider_routing.fetch_workflow_logs', return_value=json.dumps(correct_event)))
            if transfer_retry:
                self._transfer_linked_retry(run_info, child_id, child, runtime, switch_id, preflight, receipt, marker)
            elif recheck_retry:
                self._recheck_linked_retry(run_info, child_id, child, runtime, switch_id, receipt, marker)
            elif reject_retry:
                with self.assertRaisesRegex(ValueError, 'one evidence retry is exhausted'):
                    ae.verify(d, json.dumps(bad_receipt))
                self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'unknown_state')
                with self.assertRaisesRegex(ValueError, 'retry already used'):
                    ae.inspect_evidence_switch(d, child, dict(stuck_node='adoption_verified', category='invalid_response'))
            else:
                self.assertEqual(ae.verify(d, json.dumps(receipt)), 'verified')
                self.assertEqual(d.code_route(), 'review')
            if rejected and not transfer_retry:
                self.assertEqual(json.loads((switch_dir / 'retry-receipt.json').read_text())['run_id'], child_id)
                with self.assertRaisesRegex(ValueError, 'already delivered a receipt'):
                    ae.inspect_evidence_switch(d, child, dict(stuck_node='adoption_evidence', category='quota_exhausted'))
        self.assertEqual(d.git('rev-list', '--count', f'{dest}..HEAD'), '1')
        if rejected:
            return

        # Use a real findings commit to make the original adopted branch eligible for continuation.
        self.assertEqual(ae.verify(d, json.dumps(receipt)), 'verified')
        reviewed = d.begin('code')
        finding, = adoption.findings_ids(marker['active'])
        report = d.review_receipt('code', reviewed, dict(coverage_complete=True, blockers=[],
            findings=['One remaining fixture change'], summary=f'Adopted finding {finding}: resolved.'))
        self.assertEqual(d.review_action(reviewed, report), 'fix')
        Path('module.py').write_text('x = 2  # retained behavior\n')
        self.assertEqual(finish_code(d, reviewed, report), 'again')
        node = 'continued_module_review'
        exhausted = dict(first_failed_node=node, nodes=[dict(node_id=node, state='failed',
                          failure_kind='max_iterations', error='exceeded max iterations (1)')])
        run_doc.update(completed_at='2026-12-23T10:00:00Z', loop_rounds=[{
            'loop_group_path': [{'groupId': node, 'iteration': 1}],
            'nodes': [{'node_id': node + '.code_result', 'state': 'completed', 'output': 'again'}],
        }])
        exhausted_info = (run_doc, exhausted, *run_info[2:])
        with patch('review_continuation.resolve_failed_run', return_value=exhausted_info), \
             patch.object(d.wc, 'read_pinned_limit', return_value=1):
            ctx, _ = inspect_run(d, run['run_id'], 2)
        self.assertEqual((ctx['branch'], ctx['scope'], ctx['base']), (branch, 'U2', self.base))
        self.assertTrue(ctx['token'])

    def _recheck_linked_retry(self, run_info, child_id, artifacts, runtime, switch_id, receipt, marker):
        raw = json.dumps(receipt, separators=(',', ':'))
        old_error = ve.EvidenceValidationError(['old driver rejected the handoff path'])
        with patch.object(ae, '_validate_evidence_receipt', side_effect=old_error):
            with self.assertRaisesRegex(ValueError, 'one evidence retry is exhausted') as rejection:
                ae.verify(d, raw)
        stop = dict(first_failed_node='adoption_verified', nodes=[
            dict(node_id='adoption_evidence', state='completed'),
            dict(node_id='adoption_verified', state='failed', failure_kind='exec_failed', error=str(rejection.exception)),
        ])
        event = dict(step_name='adoption_evidence', event_type='node_completed', workflow_run_id=child_id,
                     data=dict(node_output=raw))
        run = {**run_info[0], 'events': [event]}
        linked = (run, stop, *run_info[2:6], artifacts, run_info[7], (runtime, 'switch', switch_id))
        original_blocker = d.file_for('stage-blocker').read_bytes()
        retry = d.file_for('adoption-evidence-retry').read_bytes()
        dispatches = []
        subprocess_run = d.subprocess.run

        def resume_only(args, *argv, **kwargs):
            if args[0] == 'archon':
                self.assertEqual(args, ['archon', 'workflow', 'resume', child_id, '--detach'])
                dispatches.append(args)
                return d.subprocess.CompletedProcess(args, 0, '', '')
            return subprocess_run(args, *argv, **kwargs)

        with patch.object(ae, 'resolve_run', return_value=linked), patch.object(d.subprocess, 'run', resume_only):
            args = ['--from', 'adoption_verified', '--run', child_id]
            scope = d.load('scope')
            d.store('scope', {**scope, 'refs': ['U3']})
            with self.assertRaisesRegex(ValueError, 'module context changed'):
                d.sd.resume_stage_cli(d, args)
            d.store('scope', scope)
            # Same JSON, different raw collector output: the retry's bound digest must still match.
            event['data']['node_output'] = json.dumps(receipt, indent=2)
            with self.assertRaisesRegex(ValueError, 'different receipt'):
                d.sd.resume_stage_cli(d, args)
            event['data']['node_output'] = raw
            self.assertEqual(d.file_for('stage-blocker').read_bytes(), original_blocker)
            self.assertEqual(dispatches, [])
            self.assertFalse(d.file_for('adoption-verified').exists())
            self.assertEqual(d.sd.resume_stage_cli(d, args),
                             dict(status='resumed', run_id=child_id, scope='U2', audit=marker['audit']))
        self.assertEqual(len(dispatches), 1)
        self.assertEqual(d.file_for('adoption-evidence-retry').read_bytes(), retry)
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.load('stage-blocker-history')[-1]['resolution'], 'saved_receipt_rechecked')
        self.assertEqual(d.load('adoption-verified'), ['U2', self.base, marker['audit']])
        self.assertEqual(d.code_route(), 'review')

    def test_explicit_adoption_route_keeps_equivalent_clean_plan_policy(self):
        runtime = d.HOME
        rev = d.head()
        route = {'provider': 'pi', 'model': 'test/route-b', 'effort': 'medium'}
        source = dict(id='a' * 36, rev=rev, head=rev, runtime=str(runtime), version='0.11.0', binding={},
                      plan_result=dict(outcome='clean', head=rev, report=dict(
                          coverage_complete=True, findings=[], blockers=[], summary='clean')))
        selector = dict(sources=[source['id']], plan=str(self.plan), rev=rev, to='plan:clean', run=None, route=route)
        preflight = {'passed': True, 'resolved': route, 'actionable_instructions': []}
        with patch('adoption_sources.load_source', return_value=source), \
             patch.object(d.wc, 'read_pinned_route', return_value=route), \
             patch('provider_preflight.preflight_route', return_value=preflight) as check:
            ctx = adoption.inspect(d, selector, {})
        self.assertTrue(ctx['available'], ctx)
        self.assertEqual(ctx['policy']['route'], route)
        self.assertEqual(ctx['routing']['preflight'], preflight)
        self.assertEqual(adoption._decode(ctx['token'])[0]['route'], route)
        self.assertIn('adoption_evidence', check.call_args.args[1])

    def _transfer_linked_retry(self, run_info, child_id, artifacts, runtime, first_switch, preflight, receipt, marker):
        from types import SimpleNamespace
        import linked_run as lr
        import provider_switch as ps

        gitdir = run_info[3]
        route = {'provider': 'pi', 'model': 'fixture/route-c', 'effort': 'medium'}
        next_preflight = {**preflight, 'requested': {**route, 'scope': 'remaining'}, 'resolved': route}
        stop = dict(first_failed_node='adoption_evidence', nodes=[dict(node_id='adoption_evidence', state='failed',
                                                                      error='usage limit reached')])
        linked = ({**run_info[0], 'status': 'failed'}, stop, *run_info[2:6], artifacts, run_info[7],
                  (runtime, 'switch', first_switch))
        with patch('provider_inspect.resolve_run', return_value=linked), \
             patch('workflow_config.read_pinned_route', return_value=preflight['resolved']), \
             patch('provider_inspect.preflight_route', return_value=next_preflight):
            preview, state = inspect_switch(d, child_id, **route, scope='remaining', archon_fn=lambda *_: None)
        self.assertEqual(preview['stop_diagnosis']['category'], 'quota_exhausted')
        self.assertIn('existing_tests_inspected', preview['adoption_evidence_retry'])

        def fake_pin(home, templates, workflows, target, *args, **kwargs):
            target.mkdir()
        transition = SimpleNamespace(scope='remaining', authorized_by='human', executed_by='agent',
                                     reason='fixture quota stop', execution='on-behalf')
        with lr.child_run_lock(d, gitdir, lr.SWITCH_DIR_NAME) as root, \
             patch('workflow_config.build_pinned_runtime', side_effect=fake_pin):
            sid, directory, _ = ps._stage_and_claim_switch(d, root, gitdir, preview, state, transition, {}, None)
        with self.assertRaisesRegex(ValueError, 'already has a provider switch'):
            ae.verify(d, json.dumps(receipt))
        grandchild = gitdir / '33333333-3333-4333-8333-333333333333'
        grandchild.mkdir()
        next_runtime = directory / 'runtime'
        with patch.object(d, 'HOME', next_runtime), patch.dict(os.environ, ARTIFACTS_DIR=str(grandchild),
                INPUTS_HOME=str(next_runtime), INPUTS_SWITCH=sid), patch('provider_routing.fetch_workflow_logs',
                return_value=json.dumps(dict(node_id='adoption_evidence', **route, ok=True))):
            seed_switch(d, self.plan, marker['approved'], sid)
            self.assertEqual(d.load('adoption'), marker)
            self.assertEqual(d.load('scope')['base'], self.base)
            self.assertEqual(ae.verify(d, json.dumps(receipt)), 'verified')
            self.assertEqual(d.code_route(), 'review')

    def test_second_switch_keeps_the_adopted_module_round_budget(self):
        stored = {'resume_mode': 'switch_adoption_evidence', 'active_scope': 'U2',
                  'current_budget': 10, 'used_rounds': 7}
        self.assertEqual(_active_module_budget(d.HOME, 'switch', stored, {}, 'module', 'U2'), (10, 7))

    def test_imported_fix_gets_one_iteration_even_with_no_fresh_rounds(self):
        active = dict(scope='U2', base=self.base, used_rounds=10, fix_report={'findings': ['pending fix']})
        stage = ae.evidence_switch_stage({'marker': {'active': active}}, ['U2'], {}, 10)
        self.assertEqual(stage['remaining_rounds'], 1)
        switched = dict(_kind='switch', resume_mode=stage['resume_mode'], head=self.base,
                        active_scope='U2', used_rounds=10)
        marker = {'audit': self.base, 'active': active}
        self.assertEqual(_used_review_rounds(switched, marker, 'U2', 'continued_module_review', 1), 10)
        self.assertEqual(_used_review_rounds({**switched, 'head': d.head()}, marker, 'U2',
                                            'continued_module_review', 1), 11)
        with self.assertRaisesRegex(ValueError, 'budget is exhausted'):
            ae.evidence_switch_stage({'marker': {'active': {**active, 'fix_report': None}}}, ['U2'], {}, 10)

    def test_switch_after_adopted_continuation_counts_only_new_findings_commits(self):
        audit = d.head()
        Path('module.py').write_text('prior fix\n')
        self.commit('code review (U2): apply findings')
        checkpoint = d.head()
        context = dict(head=checkpoint, adoption={'audit': audit, 'active': {'scope': 'U2', 'used_rounds': 1}},
                       stored_parent={'_kind': 'continuation', 'scope': 'U2', 'head': checkpoint})
        self.assertEqual(_code_round_usage(d, context, 'U2', self.base, 2), (2, False))
        Path('module.py').write_text('new fix\n')
        self.commit('code review (U2): apply findings')
        self.assertEqual(_code_round_usage(d, {**context, 'head': d.head()}, 'U2', self.base, 2), (3, False))

    def test_intake_retries_after_audit_without_a_second_commit(self):
        dest = self._replay()
        with patch.object(d, 'store', wraps=d.store) as store:
            def crash(key, value):
                if key == 'adoption':
                    raise OSError('fixture lost intake after commit')
                d_store(key, value)
            d_store = store._mock_wraps
            store.side_effect = crash
            with self.assertRaisesRegex(OSError, 'lost intake'):
                d.init()
        audit = d.head()
        self.assertNotEqual(audit, dest)
        d.init()
        self.assertEqual(d.head(), audit)
        self.assertEqual(d.git('rev-list','--count',f'{dest}..HEAD'), '1')

    def test_intake_retries_after_staging_the_exact_audit(self):
        dest = self._replay()
        with patch('adoption_run._land_audit', side_effect=OSError('fixture stopped before commit')):
            with self.assertRaisesRegex(OSError, 'before commit'):
                d.init()
        self.assertEqual(d.head(), dest)
        d.init()
        self.assertEqual(d.git('rev-list', '--count', f'{dest}..HEAD'), '1')

    def test_audit_hook_failure_does_not_publish_any_checkpoint(self):
        dest = self._replay()
        hook = Path(d.git('rev-parse','--git-path','hooks/pre-commit'))
        hook.parent.mkdir(exist_ok=True)
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaises(d.subprocess.CalledProcessError):
            d.init()
        self.assertEqual(d.head(), dest)
        self.assertFalse(d.file_for('adoption').exists())
        with self.assertRaisesRegex(ValueError, 'previously failed'):
            d.init()

    def test_token_parsing_is_strict(self):
        with self.assertRaisesRegex(ValueError, 'invalid adoption token'):
            adoption._decode('adopt1.!')

    def test_re_adoption_carries_inherited_finding_obligations_across_unreviewed_child(self):
        # Two-generation regression: Gen 2 adopted U2 with an unresolved finding, completed verification,
        # and stopped before publishing a review. Gen 3 must preserve the finding obligation and enforce dispositions.
        Path('u2.py').write_text('u2 = 1\n')
        ver_sha = self.commit('implement U2')
        ver = dict(scope='U2', base=self.base, sha=ver_sha, driver=['git diff --check'],
                   reported='ok', evidence={'behavior_change': False})
        finding = 'Fix critical auth bypass in u2.py'
        finding_id = next(iter(adoption.findings_ids({'findings': [finding]})))
        src_run = '11111111-1111-4111-8111-111111111111'
        part = dict(reviewed_sha=self.base, partition_sha=self.base, modules=self.groups)
        gitdir = str(Path(d.git('rev-parse', '--absolute-git-dir')).resolve())
        artifacts = Path(gitdir) / 'gen3-artifacts'
        artifacts.mkdir(exist_ok=True)
        self.enterContext(patch.dict(os.environ, {'ARTIFACTS_DIR': str(artifacts)}))
        gen2 = dict(
            id=src_run, version='0.11.1', head=ver_sha, rev=self.base,
            binding={'head': ver_sha, 'artifacts': {'execute-plan-run.json': 'aa'}},
            gitdir=gitdir, runtime=str(d.HOME),
            plan_result=dict(head=self.base, outcome='accepted_by_human'),
            partition=part, completed={}, skipped=self.skip,
            scope={'scope': 'U2', 'base': self.base},
            artifacts={
                'verified': ['U2', self.base, ver_sha],
                'verification': ver,
                'adoption': {
                    'id': 'a' * 24, 'audit': ver_sha,
                    'active': {'scope': 'U2', 'base': self.base, 'used_rounds': 2, 'findings': [finding]},
                },
            },
            reviews=[], blocked=None,
        )
        sel = dict(sources=[src_run], plan=str(self.plan), rev=None, to='U2:review', run=None, route=None)
        with patch('adoption_sources.load_source', return_value=gen2):
            preview = adoption.inspect(d, sel, {})
        self.assertTrue(preview['available'])
        self.assertEqual(preview['active']['scope'], 'U2')
        self.assertEqual(preview['active']['findings'], [finding])
        self.assertIn('incomplete_review', preview['authorization_reasons'])
        # Require explicit finding disposition in fresh clean review summary.
        d.store('adoption', {'id': 'b' * 24, 'active': preview['active']})
        d.store('scope', {'scope': 'U2', 'base': self.base})
        with self.assertRaisesRegex(ValueError, 'omitted a disposition for an adopted finding'):
            adoption.require_resolved_findings(d, {'summary': 'Looks clean.'})
        adoption.require_resolved_findings(d, {'summary': f'adopted finding {finding_id}: resolved'})

        # Positive for final-plan scope too: inherited final-plan finding carries when Gen 2 has no final review.
        gen2_final = dict(
            gen2,
            completed={'U2': ver_sha},
            skipped={**self.skip, 'U3': dict(status='skipped_by_human', jump_commit=ver_sha, from_head=ver_sha,
                                             authorization={'authorized_by': 'h', 'executed_by': 'h', 'reason': 'r'})},
            scope={'scope': 'final-plan', 'base': self.base},
            artifacts={
                'adoption': {
                    'id': 'a' * 24, 'audit': ver_sha,
                    'active': {'scope': 'final-plan', 'base': self.base, 'used_rounds': 1, 'findings': [finding]},
                },
            },
            reviews=[dict(
                scope='U2', outcome='clean', round=1, base=self.base, reviewed=ver_sha, commit=ver_sha,
                patch_sha256=ledger.patch_summary(d, self.base, ver_sha, ledger.journal_paths(self.plan))['sha256'],
                verification=ver, report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
            )],
        )
        sel_final = dict(sources=[src_run], plan=str(self.plan), rev=None, to='final:review', run=None, route=None)
        with patch('adoption_sources.load_source', return_value=gen2_final):
            final_preview = adoption.inspect(d, sel_final, {})
        self.assertTrue(final_preview['available'])
        self.assertEqual(final_preview['active']['scope'], 'final-plan')
        self.assertEqual(final_preview['active']['findings'], [finding])
        self.assertIn('incomplete_review', final_preview['authorization_reasons'])

        # Positive: final-plan findings held only in active.fix_report (with active.findings=[]) also carry over.
        gen2_final_fix_only = {**gen2_final, 'artifacts': {
            'adoption': {
                'id': 'a' * 24, 'audit': ver_sha,
                'active': {'scope': 'final-plan', 'base': self.base, 'used_rounds': 1,
                           'findings': [], 'fix_report': {'findings': [finding]}},
            },
        }}
        with patch('adoption_sources.load_source', return_value=gen2_final_fix_only):
            fix_only_preview = adoption.inspect(d, sel_final, {})
        self.assertTrue(fix_only_preview['available'])
        self.assertEqual(fix_only_preview['active']['findings'], [finding])
        self.assertIn('incomplete_review', fix_only_preview['authorization_reasons'])
        # Negative: fix_report findings with mismatched base do not leak into final-plan.
        gen2_final_wrong_base = {**gen2_final, 'artifacts': {
            'adoption': {
                'id': 'a' * 24, 'audit': ver_sha,
                'active': {'scope': 'final-plan', 'base': '0' * 40, 'used_rounds': 1,
                           'findings': [], 'fix_report': {'findings': ['Stale final finding']}},
            },
        }}
        with patch('adoption_sources.load_source', return_value=gen2_final_wrong_base):
            wrong_final_preview = adoption.inspect(d, sel_final, {})
        self.assertEqual(wrong_final_preview['active']['findings'], [])

        # Positive: adoption-baseline carry-over also preserves inherited findings when adoption artifact is absent.
        baseline_gen2 = {**gen2, 'artifacts': {
            'verified': gen2['artifacts']['verified'],
            'verification': gen2['artifacts']['verification'],
            'adoption-baseline': gen2['artifacts']['adoption'],
        }}
        with patch('adoption_sources.load_source', return_value=baseline_gen2):
            baseline_preview = adoption.inspect(d, sel, {})
        self.assertEqual(baseline_preview['active']['findings'], [finding])
        self.assertIn('incomplete_review', baseline_preview['authorization_reasons'])

        # Negative: inherited findings from a different scope or mismatched base must not leak into U2.
        wrong_scope = {**gen2, 'artifacts': {**gen2['artifacts'], 'adoption': {
            'id': 'a' * 24, 'audit': ver_sha,
            'active': {'scope': 'U3', 'base': self.base, 'used_rounds': 1, 'findings': ['Unrelated U3 finding']},
        }}}
        with patch('adoption_sources.load_source', return_value=wrong_scope):
            clean_preview = adoption.inspect(d, sel, {})
        self.assertEqual(clean_preview['active']['findings'], [])
        wrong_base = {**gen2, 'artifacts': {**gen2['artifacts'], 'adoption': {
            'id': 'a' * 24, 'audit': ver_sha,
            'active': {'scope': 'U2', 'base': '0' * 40, 'used_rounds': 1, 'findings': ['Stale base finding']},
        }}}
        with patch('adoption_sources.load_source', return_value=wrong_base):
            wrong_base_preview = adoption.inspect(d, sel, {})
        self.assertEqual(wrong_base_preview['active']['findings'], [])

    def test_simplify_switch_preserves_adopted_review_budget_without_shrinking_later_modules(self):
        import provider_inspect as pi
        import provider_switch as ps
        from review_continuation import _used_review_rounds

        Path('u2.py').write_text('u2 = 1\n')
        impl_head = self.commit('implement U2')
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts = gitdir / 'simplify-switch-artifacts'
        artifacts.mkdir(exist_ok=True)
        self.enterContext(patch.dict(os.environ, {'ARTIFACTS_DIR': str(artifacts), 'INPUTS_PLAN': str(self.plan),
                                                   'INPUTS_REV': self.base, 'INPUTS_HOME': str(d.HOME)}))
        part = dict(reviewed_sha=self.base, partition_sha=self.base, historical_base=self.base, modules=self.groups)
        scope_ctx = d.ic.build_module_context(d, part, 2, self.base, completed={}, skipped=self.skip,
                                              approved_sha=self.base, plan_str=str(self.plan))
        ver = dict(scope='U2', base=self.base, sha=impl_head, driver=['git diff --check'],
                   reported='ok', evidence={'behavior_change': False})
        d.git('switch', '-qc', d.branch(self.plan, self.base))
        d.store('plan', str(self.plan))
        d.store('partition', part)
        d.store('completed', {})
        d.store('skipped', self.skip)
        d.store('scope', scope_ctx)
        d.store('implemented', ['U2', []])
        d.store('verification', ver)
        d.store('impl-verified', ['U2', self.base, impl_head])
        d.store('impl-handoff', {'scope': 'U2', 'base': self.base, 'effective_base': self.base,
                                 'impl_head': impl_head, 'proof_tests': [], 'settled_decision_conflicts': []})
        arts = {k: d.load(k) if d.file_for(k).exists() else None
                for k in ('scope', 'verified', 'implemented', 'verification', 'stage-blocker')}
        obs = {'dirty': False, 'protected_paths': []}

        def inspect_stage(used_rounds, *, parent_kind='adoption', stored_parent=None):
            adoption_doc = {'id': 'a' * 24, 'audit': impl_head,
                            'active': {'scope': 'U2', 'base': self.base, 'used_rounds': used_rounds, 'needs_simplify': True}}
            pctx = {
                'plan': self.plan, 'rev': self.base, 'head': impl_head,
                'observed_git': obs, 'artifacts': Path(os.environ['ARTIFACTS_DIR']),
                'stored_parent': stored_parent, 'parent_kind': parent_kind, 'parent_home': d.HOME,
                'original_limits': {'plan_review': 10, 'code_review': 10, 'final_review': 10},
                'arts': arts, 'adoption': adoption_doc if used_rounds is not None else None,
            }
            with patch('linked_run.validate_preserved_commits_and_config'), \
                 patch('linked_run.trusted_code_log_blob', return_value='blob'):
                return pi._inspect_module_stage(
                    d, pctx, partition=part, scopes=['U1', 'U5', 'U2', 'U3'],
                    completed={}, skipped=self.skip, resolved={'U1': self.base, 'U5': self.base},
                    part_base=self.base, idx=2,
                )

        # Positive: adopted U2 with used_rounds=7 keeps remaining_rounds=3 in continued_module_review,
        # while later modules retain the full code_review limit of 10.
        stage = inspect_stage(7)
        self.assertEqual(stage['resume_mode'], 'switch_module_simplify')
        self.assertEqual(stage['used_rounds'], 7)
        self.assertEqual(stage['remaining_rounds'], 3)
        limits, extra = ps._switch_limits({'resume_plan': {**stage, 'original_limits': {'plan_review': 10, 'code_review': 10, 'final_review': 10}}})
        self.assertEqual(extra['continued_module_review'], 3)
        self.assertEqual(limits['code_review'], 10)

        # run_mode, advance_continued, modules_route, stage_state, chained switches, and continuation accounting
        # accept switch_module_simplify.
        import re
        import review_continuation as rc_mod
        import stage_state as st_state

        d.store('switch', {'resume_mode': 'switch_module_simplify', 'active_scope': 'U2',
                           'current_budget': 10, 'used_rounds': 7, 'remaining_rounds': 3})
        self.assertEqual(d.run_mode(), 'switch_module_simplify')
        # stage_state requires verified HEAD for switch_module_simplify before code review.
        with self.assertRaisesRegex(ValueError, 'module commit is not verified at HEAD'):
            st_state.require_code_review_head_authorized(d, 'U2', self.base, impl_head)
        d.store('verified', ['U2', self.base, impl_head])
        st_state.require_code_review_head_authorized(d, 'U2', self.base, impl_head)
        d.file_for('verified').unlink()

        sw_parent = {'_kind': 'switch', 'resume_mode': 'switch_module_simplify', 'active_scope': 'U2',
                     'used_rounds': 7, 'current_budget': 10, 'head': impl_head,
                     'completed': {}, 'skipped': self.skip}
        # Chained switch from a switch_module_simplify parent preserves budget and used_rounds.
        self.assertEqual(pi._active_module_budget(d.HOME, 'switch', sw_parent, {'code_review': 10}, 'module', 'U2'), (10, 7))
        chained = inspect_stage(7, parent_kind='switch', stored_parent=sw_parent)
        self.assertEqual(chained['resume_mode'], 'switch_module_simplify')
        self.assertEqual(chained['used_rounds'], 7)
        self.assertEqual(chained['remaining_rounds'], 3)

        # Negative: exhausted adopted budget (used_rounds == 10) is refused.
        with self.assertRaisesRegex(ValueError, 'budget for U2 is exhausted'):
            inspect_stage(10)

        # Paired control: non-adopted simplify (used_rounds == 0) stays on switch_module_implement.
        ordinary = inspect_stage(None)
        self.assertEqual(ordinary['resume_mode'], 'switch_module_implement')
        self.assertEqual(ordinary['used_rounds'], 0)
        self.assertEqual(ordinary['remaining_rounds'], 10)

        # advance_continued refuses without a clean marker and advances completed['U2'] once clean.
        with self.assertRaisesRegex(ValueError, 'missing zero-finding review receipt'):
            d.advance_continued()
        with self.assertRaisesRegex(ValueError, 'has not completed'):
            d.modules_route()
        d.store('clean', ['U2', self.base, impl_head])
        d.advance_continued()
        self.assertEqual(d.load('completed').get('U2'), impl_head)
        self.assertEqual(d.modules_route(), 'run')
        d.file_for('clean').unlink()
        d.store('completed', {})

        # imported_fix guard: when needs_simplify=True, no fix-receipt is seeded so neither _used_review_rounds
        # nor _code_round_usage subtracts 1 even if fix_report is present (paired control: needs_simplify=False).
        adoption_needs_simplify = {'audit': impl_head, 'active': {
            'scope': 'U2', 'used_rounds': 7, 'needs_simplify': True, 'fix_report': {'findings': ['x']},
        }}
        adoption_ready_fix = {'audit': impl_head, 'active': {
            'scope': 'U2', 'used_rounds': 7, 'needs_simplify': False, 'fix_report': {'findings': ['x']},
        }}
        self.assertEqual(_used_review_rounds(sw_parent, adoption_needs_simplify, 'U2', 'continued_module_review', 2), 9)
        self.assertEqual(_used_review_rounds(sw_parent, adoption_ready_fix, 'U2', 'continued_module_review', 2), 8)
        self.assertEqual(
            pi._code_round_usage(d, {'head': impl_head, 'stored_parent': sw_parent, 'adoption': adoption_needs_simplify},
                                 'U2', self.base, 7),
            (7, False),
        )
        self.assertEqual(
            pi._code_round_usage(d, {'head': impl_head, 'stored_parent': sw_parent, 'adoption': adoption_ready_fix},
                                 'U2', self.base, 7),
            (7, True),
        )

        # review_continuation._exhausted_code_failure handles a switch_module_simplify parent on a later module.
        prior_limit = 10
        later_run = {
            'completed_at': '2026-12-29T00:00:00+00:00',
            'loop_rounds': [
                {'loop_group_path': [{'groupId': 'modules', 'iteration': 1}, {'groupId': 'review_code', 'iteration': i}],
                 'nodes': [{'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'again'}]}
                for i in range(1, prior_limit + 1)
            ],
        }
        later_record = {
            'first_failed_node': 'modules.review_code',
            'nodes': [
                {'node_id': 'modules', 'state': 'failed', 'failure_kind': 'child_failed', 'error': 'iteration 1 failed'},
                {'node_id': 'modules.review_code', 'state': 'failed', 'failure_kind': 'max_iterations',
                 'error': f'exceeded max iterations ({prior_limit})'},
            ],
        }
        kind, lim, _ = rc_mod._exhausted_code_failure(later_run, later_record, d.HOME, 3, sw_parent)
        self.assertEqual((kind, lim), ('module', prior_limit))
        with self.assertRaisesRegex(ValueError, 'not stopped at a code-review or final-review max_iterations exhaustion'):
            rc_mod._exhausted_code_failure(later_run, later_record, d.HOME, 2, sw_parent)

        # Workflow YAML routes switch_module_simplify through adopted_simplify_route into continued_module_review.
        wf_text = (d.WORKFLOWS / '.archon' / 'workflows' / 'execute-plan.yaml').read_text(encoding='utf-8')
        asr_match = re.search(r'(?ms)^  - id: adopted_simplify_route\n.*?(?=^  - id: |\Z)', wf_text)
        self.assertIsNotNone(asr_match)
        self.assertIn('trigger_rule: none_failed_min_one_success', asr_match.group(0))
        self.assertIn("switch_module_simplify", asr_match.group(0))
        cmr_match = re.search(r'(?ms)^  - id: continued_module_review\n.*?(?=^  - id: |\Z)', wf_text)
        self.assertIsNotNone(cmr_match)
        self.assertIn('adopted_simplify_verified', cmr_match.group(0))
        self.assertIn('adopted_simplify_skipped', cmr_match.group(0))

        d.file_for('switch').unlink()
        d.store('completed', {})

    def test_has_seeded_fix_consistent_across_adoption_preview_and_evidence_switch(self):
        # Verify needs_simplify=True with fix_report never grants an extra review round across
        # adoption_ledger.select_prefix, adoption_run.inspect, and adoption_run.evidence_switch_stage.
        Path('u2.py').write_text('u2 = 1\n')
        ver_sha = self.commit('implement U2')
        ver = dict(scope='U2', base=self.base, sha=ver_sha, driver=['git diff --check'],
                   reported='ok', evidence={'behavior_change': False})
        patch_hash = ledger.patch_summary(d, self.base, ver_sha, ledger.journal_paths(self.plan))['sha256']
        src_run = '11111111-1111-4111-8111-111111111111'
        part = dict(reviewed_sha=self.base, partition_sha=self.base, modules=self.groups)
        gitdir = str(Path(d.git('rev-parse', '--absolute-git-dir')).resolve())
        sel = dict(sources=[src_run], plan=str(self.plan), rev=None, to='U2:review', run=None, route=None)
        fix_report = dict(coverage_complete=True, blockers=[], missing_tasks=[], decisions=[],
                          prerequisites=[], findings=['Fix bug in u2.py'], summary='found issue',
                          skills=['compound-engineering 3.40.0 (ce-code-review)'])

        def preview_with(used_rounds, *, simplify_done):
            arts = {'verified': ['U2', self.base, ver_sha], 'verification': ver}
            if simplify_done:
                arts['simplify'] = {'scope': 'U2', 'base': self.base, 'head': ver_sha, 'status': 'no_op'}
            src = dict(
                id=src_run, version='0.11.1', head=ver_sha, rev=self.base,
                binding={'head': ver_sha, 'artifacts': {'execute-plan-run.json': 'aa'}},
                gitdir=gitdir, runtime=str(d.HOME),
                plan_result=dict(head=self.base, outcome='accepted_by_human'),
                partition=part, completed={}, skipped=self.skip,
                scope={'scope': 'U2', 'base': self.base}, artifacts=arts,
                reviews=[dict(scope='U2', outcome='findings', round=used_rounds, base=self.base,
                              reviewed=ver_sha, commit=ver_sha, patch_sha256=patch_hash,
                              verification=ver, report=fix_report)],
                blocked=None,
            )
            with patch('adoption_sources.load_source', return_value=src), \
                 patch.object(d, 'stage', side_effect=lambda name: 'simplify' if name == 'simplify' else ''):
                return adoption.inspect(d, sel, {})

        # needs_simplify=True: no fix-receipt is seeded, so used_rounds==10 is exhausted and used_rounds==7 gets 3.
        p_exhausted = preview_with(10, simplify_done=False)
        self.assertFalse(p_exhausted['available'])
        p_under = preview_with(7, simplify_done=False)
        self.assertTrue(p_under['available'])
        self.assertEqual(p_under['extra_nodes']['continued_module_review'], 3)

        # Paired control needs_simplify=False: fix-receipt IS seeded, so used_rounds==10 gets 1 and used_rounds==7 gets 4.
        p_fix_at_limit = preview_with(10, simplify_done=True)
        self.assertTrue(p_fix_at_limit['available'])
        self.assertEqual(p_fix_at_limit['extra_nodes']['continued_module_review'], 1)
        p_fix_under = preview_with(7, simplify_done=True)
        self.assertTrue(p_fix_under['available'])
        self.assertEqual(p_fix_under['extra_nodes']['continued_module_review'], 4)

        # evidence_switch_stage enforces the exact same rule via lr.has_seeded_fix.
        def ev_stage(used, needs_simplify):
            ckpt = {'marker': {'active': {'scope': 'U2', 'base': self.base, 'used_rounds': used,
                                          'needs_simplify': needs_simplify, 'fix_report': fix_report}}}
            return ae.evidence_switch_stage(ckpt, ['U2', 'U3'], {'scope': 'U2'}, 10)

        with self.assertRaisesRegex(ValueError, 'adopted review round budget is exhausted'):
            ev_stage(10, True)
        self.assertEqual(ev_stage(7, True)['remaining_rounds'], 3)
        self.assertEqual(ev_stage(10, False)['remaining_rounds'], 1)
        self.assertEqual(ev_stage(7, False)['remaining_rounds'], 4)

        # Re-adoption logical_round offset (adoption_run.py:210): unlinked prior adoption carrying
        # used_rounds=5 + fix_report + child review round=1 yields used_rounds=6 when needs_simplify=True
        # (no seeded fix) vs used_rounds=5 when needs_simplify=False (seeded fix reused iteration 1).
        for simplify_done, expected_used in ((False, 6), (True, 5)):
            with self.subTest(re_adopt_simplify_done=simplify_done):
                arts = {
                    'verified': ['U2', self.base, ver_sha], 'verification': ver,
                    'adoption': {'id': 'a' * 24, 'audit': ver_sha, 'active': {
                        'scope': 'U2', 'base': self.base, 'used_rounds': 5,
                        'needs_simplify': not simplify_done, 'fix_report': fix_report,
                    }},
                }
                if simplify_done:
                    arts['simplify'] = {'scope': 'U2', 'base': self.base, 'head': ver_sha, 'status': 'no_op'}
                src = dict(
                    id=src_run, version='0.11.1', head=ver_sha, rev=self.base,
                    binding={'head': ver_sha, 'artifacts': {'execute-plan-run.json': 'aa'}},
                    gitdir=gitdir, runtime=str(d.HOME),
                    plan_result=dict(head=self.base, outcome='accepted_by_human'),
                    partition=part, completed={}, skipped=self.skip,
                    scope={'scope': 'U2', 'base': self.base}, artifacts=arts,
                    reviews=[dict(scope='U2', outcome='findings', round=1, base=self.base,
                                  reviewed=ver_sha, commit=ver_sha, patch_sha256=patch_hash,
                                  verification=ver, report=fix_report)],
                    blocked=None,
                )
                with patch('adoption_sources.load_source', return_value=src), \
                     patch.object(d, 'stage', side_effect=lambda name: 'simplify' if name == 'simplify' else ''):
                    re_preview = adoption.inspect(d, sel, {})
                self.assertEqual(re_preview['active']['used_rounds'], expected_used)

    def test_blocked_receipt_with_decision_conflicts_preserves_blocker_details(self):
        self._replay()
        d.init()
        conflict = {'decision': 'API shape', 'evidence': 'contradicts spec', 'routing': 'blocker'}
        flagged = {'decision': 'Retry delay', 'evidence': 'used default', 'routing': 'proceeded-and-flagged'}
        blocked_receipt = {
            **make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                                                     commands=[('python3 test_module.py', 'passed')])]),
            'status': 'blocked',
            'blocker': {'category': 'human_decision_required', 'reason': 'need API schema confirmation',
                        'questions': ['Which schema version?'], 'retryable': False,
                        'unblock_condition': 'Answer the schema question.'},
            'handoff': {'simplified_through': None, 'proof_tests': ['test_module.py'],
                        'settled_decision_conflicts': [conflict, flagged]},
        }
        with self.assertRaisesRegex(ValueError, 'need API schema confirmation'):
            ae.verify(d, json.dumps(blocked_receipt))
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['category'], 'human_decision_required')
        self.assertIn('need API schema confirmation', blocker['reason'])
        self.assertEqual(blocker['decision_questions'], ['Which schema version?', 'API shape: contradicts spec'])

        # A complete, unpublished receipt without a blocker still reports blocking conflicts as human_decision_required.
        d.file_for('stage-blocker').unlink()
        conflict_only = {**blocked_receipt, 'status': 'complete', 'blocker': None}
        with self.assertRaisesRegex(ValueError, 'blocking settled decision conflicts'):
            ae.verify(d, json.dumps(conflict_only))
        blocker2 = d.load('stage-blocker')
        self.assertEqual(blocker2['category'], 'human_decision_required')
        self.assertEqual(blocker2['decision_questions'], ['API shape: contradicts spec'])

    def test_recheck_enforces_pinned_runtime_selector_support_and_resume_recovery(self):
        dest = self._replay()
        d.init()
        audit = d.head()
        run = d.load('run')
        gitdir = Path(run['git_dir'])
        artifacts = Path(run['artifacts_dir'])
        marker = d.load('adoption')
        branch = d.git('branch', '--show-current')
        limits = d.review_limits()
        ctx = {**self.record['context'], 'require_independent_peer': False, 'original_limits': limits}
        record = {**self.record, 'context': ctx, 'digest': 'fixture-digest', 'branch': branch,
                  'plan': str(self.plan), 'rev': dest, 'gitdir': str(gitdir)}
        (gitdir / 'execute-plan-adoption.json').touch()
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        self.enterContext(patch('adoption_launch._proofs', return_value=run['run_id']))
        self.enterContext(patch('linked_run.validate_parent_chain', return_value={}))

        # Create a pinned runtime tree outside the worktree whose verification_evidence.py we can vary across versions.
        pinned = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'pinned-runtime'
        pinned_ve = pinned / 'scripts' / 'verification_evidence.py'
        pinned_ve.parent.mkdir(parents=True)
        run_id = run['run_id']
        inputs = {'plan': str(self.plan), 'rev': dest}

        def setup_failed_receipt(receipt):
            for key in ('stage-blocker', 'adoption-verified', 'verified', 'verification', 'implemented'):
                f = d.file_for(key)
                if f.exists():
                    f.unlink()
            raw = json.dumps(receipt, separators=(',', ':'))
            old_error = ve.EvidenceValidationError(['old driver rejected selector'])
            with patch.object(ae, '_validate_evidence_receipt', side_effect=old_error):
                with self.assertRaisesRegex(ValueError, 'adoption evidence receipt rejected') as rej:
                    ae.verify(d, raw)
            stop = dict(first_failed_node='adoption_verified', nodes=[
                dict(node_id='adoption_evidence', state='completed'),
                dict(node_id='adoption_verified', state='failed', failure_kind='exec_failed', error=str(rej.exception)),
            ])
            event = dict(step_name='adoption_evidence', event_type='node_completed', workflow_run_id=run_id,
                         data=dict(node_output=raw))
            run_doc = {'status': 'failed', 'events': [event]}
            return (run_doc, stop, Path.cwd(), gitdir, gitdir, 'fixture-project', artifacts, inputs,
                    (pinned, 'adoption', marker['id']))

        args = ['--from', 'adoption_verified', '--run', run_id]
        py_selector_receipt = make_impl_receipt(evidence=[make_entry(
            'U2', added=['test_module.py::test_behavior'], commands=[('python3 test_module.py', 'passed')])])
        linked = setup_failed_receipt(py_selector_receipt)
        original_blocker = d.file_for('stage-blocker').read_bytes()
        dispatches = []
        subprocess_run = d.subprocess.run

        def make_runner(rc=0, stderr=''):
            def _run(cmd, *argv, **kwargs):
                if cmd[0] == 'archon':
                    dispatches.append(cmd)
                    return d.subprocess.CompletedProcess(cmd, rc, '', stderr)
                return subprocess_run(cmd, *argv, **kwargs)
            return _run

        # 0. CLI guard rejects --from adoption_verified without --run or with extra options.
        for bad_cli in (['--from', 'adoption_verified'],
                        ['--from', 'adoption_verified', '--run', run_id, '--note', 'extra'],
                        ['--from', 'adoption_verified', '--run', run_id, '--rework-fix']):
            with self.assertRaisesRegex(ValueError, 'requires --run and no other options'):
                d.sd.resume_stage_cli(d, bad_cli)

        # 0b. Still-invalid saved receipt fails with EvidenceValidationError without touching blocker or invoking Archon.
        bad_receipt = make_impl_receipt(evidence=[make_entry(
            'U2', added=['missing_file.py::test_x'], commands=[('python3 -m pytest', 'passed')])])
        bad_linked = setup_failed_receipt(bad_receipt)
        bad_blocker = d.file_for('stage-blocker').read_bytes()
        with patch.object(ae, 'resolve_run', return_value=bad_linked), patch.object(d.subprocess, 'run', make_runner()):
            with self.assertRaisesRegex(ve.EvidenceValidationError, 'missing_file.py'):
                d.sd.resume_stage_cli(d, args)
        self.assertEqual(d.file_for('stage-blocker').read_bytes(), bad_blocker)
        self.assertFalse(d.file_for('adoption-verified').exists())
        self.assertEqual(dispatches, [])

        # 1. Pre-0.11.2 pinned runtime (no split_*_test_ref) must refuse any :: selector.
        linked = setup_failed_receipt(py_selector_receipt)
        original_blocker = d.file_for('stage-blocker').read_bytes()
        pinned_ve.write_text('# legacy pre-0.11.2 runtime\n')
        with patch.object(ae, 'resolve_run', return_value=linked), patch.object(d.subprocess, 'run', make_runner()):
            with self.assertRaisesRegex(ValueError, 'does not support :: test selectors'):
                d.sd.resume_stage_cli(d, args)
        self.assertEqual(d.file_for('stage-blocker').read_bytes(), original_blocker)
        self.assertEqual(dispatches, [])

        # 2. 0.11.2 pinned runtime (split_rust_test_ref only) must refuse non-Rust .py::test selectors.
        pinned_ve.write_text('def split_rust_test_ref(v): return v, None\n')
        with patch.object(ae, 'resolve_run', return_value=linked), patch.object(d.subprocess, 'run', make_runner()):
            with self.assertRaisesRegex(ValueError, 'only supports Rust .rs::ident selectors'):
                d.sd.resume_stage_cli(d, args)
        self.assertEqual(d.file_for('stage-blocker').read_bytes(), original_blocker)
        self.assertEqual(dispatches, [])

        # 3. Stale/mismatched checked_adoption in blocker must be refused.
        pinned_ve.write_text('def split_test_ref(v): return v, None\n')
        bad_blocker = d.load('stage-blocker')
        d.store('stage-blocker', {**bad_blocker, 'checked_adoption': {**bad_blocker['checked_adoption'], 'scope': 'U1'}})
        with patch.object(ae, 'resolve_run', return_value=linked), patch.object(d.subprocess, 'run', make_runner()):
            with self.assertRaisesRegex(ValueError, 'does not bind this receipt'):
                d.sd.resume_stage_cli(d, args)
        d.store('stage-blocker', bad_blocker)
        self.assertEqual(dispatches, [])

        # 4. Archon resume failure after verification raises actionable recovery message; retrying succeeds idempotently.
        with patch.object(ae, 'resolve_run', return_value=linked), \
             patch.object(d.subprocess, 'run', make_runner(rc=1, stderr='daemon busy')):
            with self.assertRaisesRegex(ValueError, f'archon workflow resume {run_id}'):
                d.sd.resume_stage_cli(d, args)
        self.assertTrue(d.file_for('adoption-verified').exists())
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(len(dispatches), 1)
        with patch.object(ae, 'resolve_run', return_value=linked), patch.object(d.subprocess, 'run', make_runner(rc=0)), \
             patch.object(d, 'verify', side_effect=AssertionError('must not rerun checks on idempotent retry')):
            res = d.sd.resume_stage_cli(d, args)
        self.assertEqual(res, dict(status='resumed', run_id=run_id, scope='U2', audit=audit))
        self.assertEqual(len(dispatches), 2)

        # 5. Direct check of _require_runtime_selector_support for 0.11.2 Rust ident vs non-ident selectors.
        pinned_ve.write_text('def split_rust_test_ref(v): return v, None\n')
        ae._require_runtime_selector_support(pinned, {'entries': [
            {'existing_tests_inspected': [], 'tests_added_or_changed': ['crates/a/src/lib.rs::tests::unit'],
             'tests_reused_unchanged': []},
        ]})
        with self.assertRaisesRegex(ValueError, 'only supports Rust .rs::ident selectors'):
            ae._require_runtime_selector_support(pinned, {'entries': [
                {'existing_tests_inspected': [], 'tests_added_or_changed': ['crates/a/src/lib.rs::tests::bad-name'],
                 'tests_reused_unchanged': []},
            ]})

    def _setup_partial_u3_history(self, *, revise_plan=True):
        log, _ = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('clean review for U2\n')
        u2_clean = self.commit('code review (U2): no findings')
        u2_ver = dict(scope='U2', base=self.base, sha=self.verified, driver=['git diff --check'])
        Path('u3_part1.py').write_text('part = 1\n')
        c1 = self.commit('U3 part 1')
        Path('u3_part2.py').write_text('part = 2\n')
        c2 = self.commit('U3 part 2')
        if revise_plan:
            self.plan.write_text(self.plan.read_text().replace('Three.', 'Three, revised after human decision.'))
            dest = self.commit('revise U3 in plan')
        else:
            dest = c2
        receipt = {
            'status': 'blocked',
            'verification': 'Done: u3_part1.py and u3_part2.py committed. To-do: add u3_part3.py and tests.',
            'done': ['Committed u3_part1.py and u3_part2.py'],
            'todo': ['Implement u3_part3.py for revised U3 requirement'],
            'blocker_category': 'human_decision_required',
            'blocker_reason': 'Need format decision',
            'decision_questions': ['Return JSON or YAML?'],
            'unblock_condition': 'Answer format choice',
            'verification_evidence': [],
            'resume_note': None,
        }
        source = dict(
            id='11111111-1111-4111-8111-111111111111', version='0.11.3', head=c2, rev=self.base,
            binding={'head': c2, 'artifacts': {'execute-plan-run.json': 'aa'}},
            gitdir=d.git('rev-parse', '--absolute-git-dir'),
            runtime=str(d.HOME),
            review_policy=adoption.pinned_policy(d, d.HOME, self.base),
            plan_result=dict(head=self.base, outcome='accepted_by_human'),
            partition=self.part,
            completed={'U2': u2_clean},
            skipped=self.skip,
            scope={'scope': 'U3', 'base': u2_clean},
            artifacts={},
            reviews=[dict(
                scope='U2', outcome='clean', round=1, base=self.base, reviewed=self.verified, commit=u2_clean,
                patch_sha256=ledger.patch_summary(d, self.base, self.verified, ledger.journal_paths(self.plan))['sha256'],
                verification=u2_ver,
                report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
            )],
            partial_implementation=dict(scope='U3', base=u2_clean, head=c2, receipt=receipt),
            human_decision_blocker=dict(
                category='human_decision_required', stage='modules.implement', module='U3',
                reason='Need format decision', questions=['Return JSON or YAML?'],
            ),
            resumed_blocker=None,
            blocked='human_decision_required',
        )
        return u2_clean, c1, c2, dest, source

    def test_inspect_human_decision_stop_requires_plan_change_and_explicit_auth(self):
        # 1. Unchanged plan: unanswered human_decision_required is refused.
        _, _, _, _, unchanged_src = self._setup_partial_u3_history(revise_plan=False)
        sel = dict(sources=[unchanged_src['id']], plan=str(self.plan), rev=None, to='U3:implement', run=None, route=None)
        with patch('adoption_sources.load_source', return_value=unchanged_src):
            with self.assertRaisesRegex(ValueError, 'blocked: human_decision_required'):
                adoption.inspect(d, sel, {})

        # 2. Changed plan: preview succeeds, lists open questions, and requires explicit authorization.
        self.plan.write_text(self.plan.read_text().replace('Three.', 'Three, revised after human decision.'))
        self.commit('revise U3 in plan')
        with patch('adoption_sources.load_source', return_value=unchanged_src):
            no_auth = adoption.inspect(d, sel, {})
            self.assertTrue(no_auth['available'])
            self.assertIsNone(no_auth['token'])
            self.assertEqual(no_auth['open_questions'], ['Return JSON or YAML?'])
            self.assertTrue(any('Return JSON or YAML?' in r for r in no_auth['authorization_reasons']))
            auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Revised plan answers question', 'execution': 'on-behalf'}
            with_auth = adoption.inspect(d, sel, auth)
            self.assertTrue(with_auth['available'])
            self.assertIsNotNone(with_auth['token'])
            self.assertNotIn('round_budget', with_auth)
            self.assertNotIn('extra_nodes', with_auth)

        # 3. After valid resume-stage: preview succeeds and token binds archived blocker and resume record.
        resumed_src = {
            **unchanged_src,
            'blocked': None,
            'human_decision_blocker': None,
            'resumed_blocker': {
                'archived': {'stage': 'modules.implement', 'module': 'U3', 'resolution': 'resumed_implement'},
                'evidence_file': 'execute-plan-stage-evidence-modules.implement-U3-attempt-1.json',
                'resume': {'target': 'implement', 'head': unchanged_src['head']},
            },
            'binding': {
                'head': unchanged_src['head'],
                'artifacts': {
                    'execute-plan-stage-blocker-history.json': '11' * 32,
                    'execute-plan-stage-resume.json': '22' * 32,
                    'execute-plan-stage-evidence-modules.implement-U3-attempt-1.json': '33' * 32,
                    'archived_stage_blocker': '44' * 32,
                },
            },
        }
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Resume after decision', 'execution': 'on-behalf'}
        with patch('adoption_sources.load_source', return_value=resumed_src):
            r1 = adoption.inspect(d, sel, auth)
            self.assertTrue(r1['available'])
            self.assertIsNotNone(r1['token'])
            self.assertEqual(r1['resumed_blockers'][0]['evidence_file'],
                             'execute-plan-stage-evidence-modules.implement-U3-attempt-1.json')
        altered_resumed = {
            **resumed_src,
            'binding': {
                **resumed_src['binding'],
                'artifacts': {**resumed_src['binding']['artifacts'], 'execute-plan-stage-resume.json': 'ff' * 32},
            },
        }
        with patch('adoption_sources.load_source', return_value=altered_resumed):
            r2 = adoption.inspect(d, sel, auth)
            self.assertNotEqual(r1['token'], r2['token'])

        # 4. Hard blockers stay refused even with a changed plan.
        for hard in ('verification_failed', 'unknown_state', 'safety_refusal'):
            with self.subTest(hard=hard):
                bad_src = {**unchanged_src, 'blocked': hard, 'human_decision_blocker': None}
                with patch('adoption_sources.load_source', return_value=bad_src):
                    with self.assertRaisesRegex(ValueError, f'blocked: {hard}'):
                        adoption.inspect(d, sel, auth)

    def test_partial_u3_implement_adoption_preserves_review_base_and_instructs_implementer(self):
        u2_clean, c1, c2, dest, source = self._setup_partial_u3_history(revise_plan=True)
        source['partial_implementation']['receipt']['resume_note'] = 'Return JSON'
        ctx = ledger.select_prefix(d, self.plan, dest, [source], 'U3:implement',
                                   policy=adoption.pinned_policy(d, d.HOME, dest))
        self.assertTrue(ctx['available'])
        ctx.update(plan=str(self.plan), rev=dest, source_runs=[], linked=None)
        run_id = '22222222-2222-4222-8222-222222222222'
        adoption_id = 'abcdef123456abcdef123456'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts = gitdir / run_id
        artifacts.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': dest, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adoption_id, 'WORKFLOW_RUN_ID': run_id,
        }))
        d.git('switch', '-qc', d.branch(self.plan, dest) + '-' + adoption_id)
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Adopt U3 partial', 'execution': 'on-behalf'}
        record = dict(id=adoption_id, context=ctx, authorization=auth)
        self.enterContext(patch('adoption_launch.read_record', return_value=record))
        self.enterContext(patch('adoption_launch.claim_intake'))

        self.assertEqual(d.init(), str(self.plan))
        audit = d.head()
        self.assertEqual(d.run_mode(), 'adopt_partition')
        self.assertEqual(ae.verification_route(d), 'checks')
        self.assertEqual(ae.verify(d), 'skip')
        self.assertEqual(ctx['recheck'][0].get('deferred_for'), 'U3')
        self.assertFalse(d.file_for('adoption-recheck').exists())
        self.assertFalse(d.file_for('verified').exists())
        self.assertFalse(d.file_for('impl-verified').exists())
        self.assertEqual(d.modules_route(), 'run')

        selected_scope = d.select()
        self.assertEqual(selected_scope['scope'], 'U3')
        self.assertEqual(selected_scope['base'], u2_clean)
        self.assertEqual(selected_scope['reviewed_sha'], dest)
        self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        self.assertEqual(d.implementation_route(), 'implement')

        # prepare_stage_resume accepts the adopted partial module's original base u2_clean.
        resumed = d.sd.prepare_stage_resume(d, resume_from='implement', note='Continue U3 after pause')
        self.assertEqual(resumed['status'], 'ready')
        self.assertEqual(resumed['base'], u2_clean)
        d.file_for('stage-resume').unlink()

        # Implement step receives previous receipt's done/to-do, is told not to redo committed parts,
        # and is explicitly told to read the revised plan from reviewed_sha rather than historical base.
        method = d.workflow_stage('implement')
        self.assertIn('Committed u3_part1.py and u3_part2.py', method)
        self.assertIn('Implement u3_part3.py for revised U3 requirement', method)
        self.assertIn('Return JSON', method)
        self.assertIn(u2_clean, method)
        self.assertIn(f'git cat-file blob "{dest}:{self.plan}"', method)
        self.assertIn(c1[:12], method)
        self.assertIn(c2[:12], method)
        self.assertIn('do not redo', method.lower())

        # ce-work adapter also works on revised plan when base != reviewed_sha.
        with patch.object(d, 'stage_adapter', return_value='ce-work'):
            adapted = d.workflow_stage('implement')
            self.assertIn('Three, revised after human decision.', d.ic.module_plan_path(d).read_text())
            self.assertIn('Committed u3_part1.py and u3_part2.py', adapted)

        # Implementer commits only the remaining work on top of audit.
        Path('u3_part3.py').write_text('part = 3\n')
        Path('test_u3.py').write_text('import u3_part1, u3_part2, u3_part3\nassert u3_part1.part + u3_part2.part + u3_part3.part == 6\n')
        c3 = self.commit('U3 part 3 and tests')
        # Guard: implementation_route rejects an unverified commit above adoption['audit'] without stage-resume.
        with self.assertRaisesRegex(ValueError, 'unverified commits already present'):
            d.implementation_route()
        d.subprocess.run([sys.executable, '-B', 'test_u3.py'], check=True)
        receipt = make_impl_receipt(evidence=[make_entry(
            'U3', added=['test_u3.py'], commands=[('python3 test_u3.py', 'passed')],
        )])
        self.assertEqual(d.impl_verified(json.dumps(receipt)), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        self.assertEqual(d.simplify_skip(), 'verified')
        self.assertEqual(d.begin('code'), c3)

        # First U3 review patch starts at original module base u2_clean and includes c1, c2, and c3,
        # while excluding the plan revision and adoption journal commits.
        meta = d.load('review-patch')
        self.assertEqual(meta['base'], u2_clean)
        diff = d.review_patch_path().read_text()
        self.assertIn('u3_part1.py', diff)
        self.assertIn('u3_part2.py', diff)
        self.assertIn('u3_part3.py', diff)
        self.assertNotIn('Three, revised after human decision.', diff)
        self.assertNotIn('Adopt prior run progress', diff)

        # Guard: both check-receipt and impl_verified reject post-audit edits to protected plan/journal artifacts.
        self.plan.write_text(self.plan.read_text() + '\nUnauthorized plan edit.\n')
        self.commit('unauthorized plan edit after adoption')
        for key in ('verified', 'impl-verified', 'impl-handoff', 'simplify', 'simplify-screen', 'verification', 'implemented'):
            d.file_for(key).unlink(missing_ok=True)
        check = d.stg.check_receipt_readonly(d, 'implement', receipt_text=json.dumps(receipt))
        self.assertFalse(check['ok'])
        self.assertTrue(any('protected' in issue for issue in check['issues']))
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.impl_verified(json.dumps(receipt))

    def test_validate_module_scene_accepts_adoption_audit_base_on_fresh_module(self):
        # Seed completed U2 with active=None so U3 starts fresh at adoption['audit'].
        log, _ = ledger.wc.plan_journal_paths(self.plan)
        log.write_text('clean review for U2\n')
        u2_clean = self.commit('code review (U2): no findings')
        u2_ver = dict(scope='U2', base=self.base, sha=self.verified, driver=['git diff --check'])
        ctx = dict(
            available=True, next_stage='U3:implement', plan_result=None,
            partition={**self.part, 'source_run': 'src'},
            entries=[], adopted=[], completed={'U2': u2_clean},
            completed_reviews={'U2': dict(scope='U2', outcome='clean', round=1, base=self.base,
                                          reviewed=self.verified, commit=u2_clean, verification=u2_ver)},
            recheck=[], skipped=self.skip, active=None, final_clean=False,
            authorization_reasons=['skipped_module'],
            plan=str(self.plan), rev=u2_clean, source_runs=[], linked=None,
            original_limits=d.review_limits(), require_independent_peer=False,
        )
        run_id = '33333333-3333-4333-8333-333333333333'
        adoption_id = 'fedcba123456fedcba123456'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts = gitdir / run_id
        artifacts.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': u2_clean, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adoption_id, 'WORKFLOW_RUN_ID': run_id,
        }))
        d.git('switch', '-qc', d.branch(self.plan, u2_clean) + '-' + adoption_id)
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Adopt completed U2', 'execution': 'on-behalf'}
        record = dict(id=adoption_id, context=ctx, authorization=auth)
        self.enterContext(patch('adoption_launch.read_record', return_value=record))
        self.enterContext(patch('adoption_launch.claim_intake'))

        self.assertEqual(d.init(), str(self.plan))
        audit = d.head()
        # Before modules.select writes scope.json, HEAD == adoption['audit'] is valid for modules.select.
        self.assertEqual(d.sb._next_after_module_resolution(d, {'head': audit}), 'modules.select')
        self.assertEqual(d.sb._next_after_module_resolution(d, {'head': u2_clean}), 'unknown_state')
        self.assertEqual(d.sd.prepare_stage_resume(d, resume_from='modules.select', note='retry select')['status'], 'ready')
        selected_scope = d.select()
        self.assertEqual(selected_scope['scope'], 'U3')
        self.assertEqual(selected_scope['base'], audit)

        # Advance HEAD above audit so observed['head'] != adoption['audit'] while base == adoption['audit'].
        Path('u3_fresh.py').write_text('x = 1\n')
        self.commit('U3 fresh commit above audit')
        d.sd.record_stage_blocker(
            d, stage='modules.implement', category='human_decision_required',
            reason='Clarify U3', questions=['Use mode A?'],
        )
        resumed = d.sd.prepare_stage_resume(d, resume_from='implement', note='Use mode A')
        self.assertEqual(resumed['status'], 'ready')
        self.assertEqual(resumed['base'], audit)

        # Negative: stale module base (neither resolved predecessor nor adoption audit) is rejected.
        d.store('scope', {**selected_scope, 'base': d.head()})
        with self.assertRaisesRegex(ValueError, 'stale module base'):
            d.sd.prepare_stage_resume(d, resume_from='implement', note='Should fail')
        d.store('scope', selected_scope)

        # Negative: base == adoption['audit'] is rejected once adoption['next_stage'] is not f'{scope}:implement'
        # (e.g. post-adoption partitioning or a later module after predecessor completion) or when active matches scope.
        saved_adoption = d.load('adoption')
        for bad_adoption in (
            {**saved_adoption, 'next_stage': 'partition'},
            {**saved_adoption, 'next_stage': 'U2:implement'},
            {**saved_adoption, 'active': {'scope': 'U3', 'base': u2_clean}},
        ):
            d.store('adoption', bad_adoption)
            with self.assertRaisesRegex(ValueError, 'stale module base'):
                d.sd.prepare_stage_resume(d, resume_from='implement', note='Stale audit base')
        d.store('adoption', saved_adoption)

        # Positive: clean fresh module U3 commit passes check-receipt and impl_verified.
        Path('test_u3_fresh.py').write_text('import u3_fresh\nassert u3_fresh.x == 1\n')
        self.commit('U3 fresh test')
        d.subprocess.run([sys.executable, '-B', 'test_u3_fresh.py'], check=True)
        receipt = make_impl_receipt(evidence=[make_entry(
            'U3', added=['test_u3_fresh.py'], commands=[('python3 test_u3_fresh.py', 'passed')],
        )])
        ok_check = d.stg.check_receipt_readonly(d, 'implement', receipt_text=json.dumps(receipt))
        self.assertTrue(ok_check['ok'], ok_check['issues'])

        # Negative: modifying workflow journals on a non-active module in an adopted run is rejected by both gates.
        log.write_text(log.read_text() + '\nforged journal edit on fresh module\n')
        self.commit('forged journal edit on U3')
        bad_check = d.stg.check_receipt_readonly(d, 'implement', receipt_text=json.dumps(receipt))
        self.assertFalse(bad_check['ok'])
        self.assertTrue(any('protected' in issue for issue in bad_check['issues']))
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.impl_verified(json.dumps(receipt))

    def test_switch_context_accepts_clean_adopted_partial_implement_at_audit(self):
        u2_clean, _, _, dest, source = self._setup_partial_u3_history(revise_plan=True)
        ctx = ledger.select_prefix(d, self.plan, dest, [source], 'U3:implement',
                                   policy=adoption.pinned_policy(d, d.HOME, dest))
        self.assertTrue(ctx['available'])
        ctx.update(plan=str(self.plan), rev=dest, source_runs=[], linked=None,
                   original_limits=d.review_limits(), require_independent_peer=False)
        run_id = '44444444-4444-4444-8444-444444444444'
        adoption_id = '123456abcdef123456abcdef'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts = gitdir / run_id
        artifacts.mkdir()
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': dest, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adoption_id, 'WORKFLOW_RUN_ID': run_id,
        }))
        branch = d.branch(self.plan, dest) + '-' + adoption_id
        d.git('switch', '-qc', branch)
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Adopt U3 partial', 'execution': 'on-behalf'}
        record = dict(id=adoption_id, context=ctx, authorization=auth, digest='fixture-digest',
                      branch=branch, plan=str(self.plan), rev=dest, gitdir=str(gitdir))
        (gitdir / 'execute-plan-adoption.json').touch()
        self.enterContext(patch('adoption_launch.read_record', return_value=record))
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        self.enterContext(patch('adoption_launch.claim_intake'))
        self.enterContext(patch('adoption_launch._proofs', return_value=run_id))

        self.assertEqual(d.init(), str(self.plan))
        audit = d.head()
        d.select()
        self.assertEqual(d.load('scope')['base'], u2_clean)
        self.assertNotEqual(audit, u2_clean)

        failure = dict(first_failed_node='modules.implement', nodes=[dict(
            node_id='modules.implement', state='failed', error='usage limit reached',
        )])
        run_doc = dict(status='failed', metadata={'ai_configuration': {
            'provider': 'pi', 'model': 'fixture/route-a', 'effort': 'medium',
        }})
        run_info = (run_doc, failure, Path.cwd(), gitdir, gitdir, 'fixture-project', artifacts,
                    {'rev': dest, 'plan': str(self.plan)}, (d.HOME, 'adoption', adoption_id))
        route = dict(provider='pi', model='fixture/route-b', effort='medium', scope='remaining')
        preflight = dict(passed=True, requested=route, resolved={k: v for k, v in route.items() if k != 'scope'},
                         observed={}, cli_reachable=True, cli_path='/fixture', workflow_adapter_available=True,
                         installed_providers=['pi'], execution_path='fixture', unsupported_capabilities=[],
                         actionable_instructions=[], checks=[])
        self.enterContext(patch('provider_inspect.resolve_run', return_value=run_info))
        self.enterContext(patch('provider_inspect.preflight_route', return_value=preflight))

        # Positive: clean adopted partial implement checkout at HEAD == adoption['audit'] is switchable.
        preview, _ = inspect_switch(d, run_id, 'pi', 'fixture/route-b', 'medium', 'remaining', archon_fn=lambda *_: None)
        self.assertEqual(preview['resume_plan']['resume_mode'], 'switch_module_implement')
        self.assertEqual(preview['resume_plan']['first_unfinished_stage'], 'modules.implement')
        self.assertEqual(preview['resume_plan']['active_scope'], 'U3')

        # Negative: unverified commit above adoption['audit'] without stage-resume is still rejected.
        Path('u3_extra.py').write_text('extra = 1\n')
        self.commit('U3 unverified commit above audit')
        with self.assertRaisesRegex(ValueError, 'dirty or uncertain module checkout'):
            inspect_switch(d, run_id, 'pi', 'fixture/route-b', 'medium', 'remaining', archon_fn=lambda *_: None)

    def test_inspect_stamps_inherited_clean_plan_review_policy(self):
        rev = self.base
        d.git('reset', '--hard', '-q', rev)
        clean_report = {'coverage_complete': True, 'blockers': [], 'findings': [], 'summary': 'clean'}
        selector = dict(sources=['11111111-1111-4111-8111-111111111111'], plan=str(self.plan), rev=rev,
                        to='plan:clean', run=None, route=None)

        gitdir = str(Path(d.git('rev-parse', '--absolute-git-dir')).resolve())

        def run_inspect(plan_result):
            src = dict(
                id='11111111-1111-4111-8111-111111111111', version='0.11.3', head=rev, rev=rev,
                gitdir=gitdir, binding={'head': rev}, runtime=str(d.HOME), artifacts={},
                plan_result=dict(plan_result), partition=None,
            )
            with patch('adoption_sources.load_source', return_value=src):
                return adoption.inspect(d, selector, {})

        # Positive: unswitched origin_runtime matching destination adopts plan:clean.
        ok = run_inspect({'outcome': 'clean', 'head': rev, 'report': clean_report,
                          'origin_runtime': str(d.HOME), 'origin_switched': False})
        self.assertTrue(ok['available'])
        self.assertEqual(ok['plan_result']['boundary'], 'plan:clean')

        # Negative 1: switched origin forces plan_result['review_policy'] = None and rejects plan:clean.
        switched = run_inspect({'outcome': 'clean', 'head': rev, 'report': clean_report,
                                'origin_runtime': str(d.HOME), 'origin_switched': True})
        self.assertFalse(switched['available'])

        # Negative 2: unresolvable origin_runtime=None fails closed.
        missing = run_inspect({'outcome': 'clean', 'head': rev, 'report': clean_report,
                               'origin_runtime': None, 'origin_switched': False})
        self.assertFalse(missing['available'])

        # Negative 3: divergent origin_runtime workflow policy is rejected even though child runtime matches d.HOME.
        alt_home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        wf_rel = Path('assets') / ledger.wc.WORKFLOW_SUBPATH
        (alt_home / wf_rel).parent.mkdir(parents=True, exist_ok=True)
        (alt_home / wf_rel).write_text(
            (d.HOME / wf_rel).read_text(encoding='utf-8')
            + '\n# Rules of this step: Review a code change (older origin)\n',
            encoding='utf-8',
        )
        stale = run_inspect({'outcome': 'clean', 'head': rev, 'report': clean_report,
                             'origin_runtime': str(alt_home), 'origin_switched': False})
        self.assertFalse(stale['available'])

    def test_adopt_reviewed_module_after_plan_change_combined_and_negative_cases(self):
        """Combined acceptance test exercising all 4 plan-change adoption fixes together plus negative cases."""
        import shutil
        import workflow_config as wc

        # Configure repo to use compound-engineering template so template comparison is exercised.
        cfg_path = Path('.execute-plan/config.toml')
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text('template = "compound-engineering"\n', encoding='utf-8')
        # Give the plan an explicit shared decisions section ahead of unit headings.
        base_plan_text = (
            '## Decisions\n\n- **D1. Shared baseline.** Keep defaults.\n\n'
            + self.plan.read_text(encoding='utf-8')
        )
        self.plan.write_text(base_plan_text, encoding='utf-8')
        # Re-anchor self.base and U2 clean review on top of template config + shared section.
        u2_base = self.commit('configure template and shared plan section')
        Path('shared_core.py').write_text('CORE = 1\n')
        Path('u2_only.py').write_text('U2 = 1\n')
        u2_verified = self.commit('implement U2 touching shared_core.py')
        log, _ = wc.plan_journal_paths(self.plan)
        log.write_text('clean review for U2\n')
        u2_clean = self.commit('code review (U2): no findings')

        # U3 partial commits overlap U2's file shared_core.py.
        Path('shared_core.py').write_text('CORE = 2\n')
        Path('u3_part1.py').write_text('PART = 1\n')
        u3_c1 = self.commit('U3 part 1 overlapping shared_core.py')
        Path('shared_core.py').write_text('CORE = 3\n')
        Path('u3_part2.py').write_text('PART = 2\n')
        u3_c2 = self.commit('U3 part 2 overlapping shared_core.py')

        # Revised destination plan edits BOTH shared section (D24/D25) AND U3, leaving U2 untouched.
        revised_plan = (
            base_plan_text
            .replace(
                '- **D1. Shared baseline.** Keep defaults.',
                '- **D1. Shared baseline.** Keep defaults.\n'
                '- **D24. Activate new installations only (U3).** Defer existing cutover.\n'
                '- **D25. U3 operating defaults.** Compare generations every 10s.',
            )
            .replace('Three.', 'Three, revised for D24/D25.')
        )
        self.plan.write_text(revised_plan, encoding='utf-8')
        dest = self.commit('revise shared decisions (D24/D25) and U3')

        # Build a pinned source runtime whose templates/compound-engineering.toml differs ONLY in [stages].implement.
        src_runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(d.HOME / 'assets', src_runtime / 'assets')
        shutil.copytree(d.HOME / 'templates', src_runtime / 'templates')
        src_tpl = src_runtime / 'templates' / 'compound-engineering.toml'
        orig_tpl_text = src_tpl.read_text(encoding='utf-8')
        impl_needle = ' (for Rust inline #[cfg(test)]/#[test] in non-test-named source files, cite <path.rs>::<test_symbol>)'
        self.assertIn(impl_needle, orig_tpl_text)
        src_tpl.write_text(orig_tpl_text.replace(impl_needle, ''), encoding='utf-8')

        # Pin switched route into source runtime workflow YAML and write valid switch record/claim/proof under gitdir.
        route_spec = {'provider': 'pi', 'model': 'yandata-claude/claude-opus-5-5', 'effort': 'medium'}
        src_wf = src_runtime / 'assets' / wc.WORKFLOW_SUBPATH
        src_wf.write_text(wc.render_workflow_route(src_wf.read_text(encoding='utf-8'), route_spec), encoding='utf-8')

        switch_id = 'a1b2c3d4e5f6a1b2c3d4e5f6'
        src_run_id = '11111111-1111-4111-8111-111111111111'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        sw_dir = gitdir / 'execute-plan-switches' / switch_id
        sw_dir.mkdir(parents=True, exist_ok=True)
        peer_elig = {'require_independent_peer': False, 'independent': True, 'coincides_with_primary': False}
        (sw_dir / 'record.json').write_text(json.dumps({
            'switch_id': switch_id, 'resolved_route': {**route_spec, 'adapter_source': 'archon-provider:pi'},
            'peer_eligibility': peer_elig,
        }))
        (sw_dir / 'claimed-run.json').write_text(json.dumps({
            'run_id': src_run_id, 'workspace': str(Path.cwd().resolve()),
        }))
        proof_path = sw_dir / 'proof.json'
        valid_proof = {'child_run_id': src_run_id, 'verified': True, 'observed_route': dict(route_spec)}
        proof_path.write_text(json.dumps(valid_proof))

        part = dict(reviewed_sha=u2_base, partition_sha=u2_base, modules=self.groups)
        skip = {u: dict(status='skipped_by_human', jump_commit=u2_base, from_head=u2_base,
                        authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'})
                for u in ('U1', 'U5')}
        u2_ver = dict(scope='U2', base=u2_base, sha=u2_verified, driver=['git diff --check'])
        u2_patch_sha = ledger.patch_summary(d, u2_base, u2_verified, ledger.journal_paths(self.plan))['sha256']
        receipt = {
            'status': 'blocked',
            'verification': 'Done: u3_part1.py and u3_part2.py. To-do: u3_part3.py.',
            'done': ['Implemented u3_part1.py and u3_part2.py'],
            'todo': ['Finish U3 per D24/D25'],
            'blocker_category': 'human_decision_required',
            'blocker_reason': 'Need cutover decision',
            'decision_questions': ['Activate new installations only?'],
            'unblock_condition': 'Answer D24',
            'verification_evidence': [],
            'resume_note': 'Activate new installations only',
        }
        sw_artifact = {
            'switch_id': switch_id,
            'resolved_route': {**route_spec, 'adapter_source': 'archon-provider:pi'},
            'peer_eligibility': peer_elig,
        }

        def make_source(*, runtime_path=src_runtime, with_switch=True, blocked='human_decision_required'):
            return dict(
                id=src_run_id, version='0.11.2', head=u3_c2, rev=u2_base,
                binding={'head': u3_c2, 'artifacts': {'execute-plan-run.json': 'aa'}},
                gitdir=str(gitdir), runtime=str(runtime_path),
                plan_result=dict(head=u2_base, outcome='accepted_by_human'),
                partition=part,
                completed={'U2': u2_clean},
                skipped=skip,
                scope={'scope': 'U3', 'base': u2_clean},
                artifacts={'switch': sw_artifact} if with_switch else {},
                lineage={
                    '_kind': 'switch', 'switch_id': switch_id,
                    'resolved_route': sw_artifact['resolved_route'],
                    'peer_eligibility': peer_elig,
                } if with_switch else None,
                reviews=[dict(
                    scope='U2', outcome='clean', round=1, base=u2_base, reviewed=u2_verified, commit=u2_clean,
                    patch_sha256=u2_patch_sha, verification=u2_ver,
                    report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
                )],
                partial_implementation=dict(scope='U3', base=u2_clean, head=u3_c2, receipt=receipt),
                human_decision_blocker=dict(
                    category='human_decision_required', stage='modules.implement', module='U3',
                    reason='Need cutover decision', questions=['Activate new installations only?'],
                ),
                resumed_blocker=None,
                blocked=blocked,
            )

        def fake_preflight(route, stages):
            return {
                'passed': True,
                'resolved': {**route, 'adapter_source': f"archon-provider:{route['provider']}"},
                'actionable_instructions': [],
            }

        auth = {'authorized_by': 'human', 'executed_by': 'agent',
                'reason': 'Keep clean U2 across D24/D25 and resume U3', 'execution': 'on-behalf'}
        sel = dict(sources=[src_run_id], plan=str(self.plan), rev=None, to='U3:implement', run=None, route=None)

        # 1) Combined positive preview: all 4 conditions simultaneously.
        with (patch('adoption_sources.load_source', return_value=make_source()),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            preview = adoption.inspect(d, sel, {})
            self.assertTrue(preview['available'])
            self.assertIsNone(preview['token'])
            self.assertEqual(preview['next_stage'], 'U3:implement')
            self.assertEqual(preview['completed'], {'U2': u2_clean})
            self.assertEqual([r['scope'] for r in preview['recheck']], ['U2'])
            self.assertEqual(preview['recheck'][0].get('deferred_for'), 'U3')
            self.assertEqual(preview['active']['scope'], 'U3')
            self.assertEqual(preview['active']['base'], u2_clean)
            self.assertEqual(preview['active']['first_stage'], 'implement')
            self.assertEqual([c['sha'] for c in preview['active']['unreviewed_commits']], [u3_c1, u3_c2])
            self.assertIn('completed_plan_requirements_changed', preview['authorization_reasons'])
            self.assertEqual(len(preview['shared_plan_diffs']), 1)
            self.assertEqual(preview['shared_plan_diffs'][0]['scope'], 'U2')
            self.assertIn('+- **D24. Activate new installations only',
                          preview['shared_plan_diffs'][0]['diff'])

            authed = adoption.inspect(d, sel, auth)
            self.assertTrue(authed['available'])
            self.assertIsNotNone(authed['token'])

        # 2) approve --adopt on that token starts at U3:implement, and first review patch includes partial commits.
        adopt_id = 'fedcba987654fedcba987654'
        run_id = '55555555-5555-4555-8555-555555555555'
        artifacts = gitdir / run_id
        artifacts.mkdir(exist_ok=True)
        saved_branch = d.git('branch', '--show-current')
        adopt_branch = d.branch(self.plan, dest) + '-' + adopt_id
        d.git('switch', '-qc', adopt_branch)
        try:
            record = dict(id=adopt_id, context={**authed, 'source_runs': []}, authorization=auth,
                          digest='fixture-digest', branch=adopt_branch, plan=str(self.plan),
                          rev=dest, gitdir=str(gitdir))
            with (patch.dict(os.environ, {
                    'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': dest, 'INPUTS_PLAN': str(self.plan),
                    'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adopt_id, 'WORKFLOW_RUN_ID': run_id,
                  }),
                  patch('adoption_launch.read_record', return_value=record),
                  patch('adoption_launch.claim_intake')):
                self.assertEqual(d.init(), str(self.plan))
                self.assertEqual(d.run_mode(), 'adopt_partition')
                self.assertEqual(ae.verify(d), 'skip')
                self.assertFalse(d.file_for('adoption-recheck').exists())
                selected_scope = d.select()
                self.assertEqual(selected_scope['scope'], 'U3')
                self.assertEqual(selected_scope['base'], u2_clean)
                # Land remaining U3 commit and verify first review patch covers u3_c1, u3_c2, and u3_c3.
                Path('u3_part3.py').write_text('PART = 3\n')
                u3_c3 = self.commit('U3 part 3 after adopt')
                patch_info = ledger.patch_summary(d, selected_scope['base'], u3_c3, adoption.review_exclusions(d))
                self.assertIn('shared_core.py', patch_info['paths'])
                self.assertIn('u3_part1.py', patch_info['paths'])
                self.assertIn('u3_part2.py', patch_info['paths'])
                self.assertIn('u3_part3.py', patch_info['paths'])
                raw_diff = ledger.patch_bytes(selected_scope['base'], u3_c3, adoption.review_exclusions(d)).decode()
                self.assertIn('+CORE = 3', raw_diff)
                self.assertIn('+PART = 1', raw_diff)
                self.assertIn('+PART = 2', raw_diff)
                self.assertIn('+PART = 3', raw_diff)
        finally:
            d.git('switch', '-q', saved_branch)
            d.git('branch', '-qD', adopt_branch)

        # 3) Negative: template differing in [stages].code_review text is refused.
        bad_tpl_runtime = Path(self.enterContext(tempfile.TemporaryDirectory()))
        shutil.copytree(src_runtime / 'assets', bad_tpl_runtime / 'assets')
        shutil.copytree(src_runtime / 'templates', bad_tpl_runtime / 'templates')
        bad_tpl = bad_tpl_runtime / 'templates' / 'compound-engineering.toml'
        bad_tpl.write_text(
            bad_tpl.read_text(encoding='utf-8').replace(
                'Load the actual ce-code-review SKILL.md',
                'Load a modified ce-code-review SKILL.md',
            ),
            encoding='utf-8',
        )
        with (patch('adoption_sources.load_source', return_value=make_source(runtime_path=bad_tpl_runtime)),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            bad_tpl_preview = adoption.inspect(d, sel, auth)
            self.assertFalse(bad_tpl_preview['available'])
            self.assertEqual(bad_tpl_preview['completed'], {})

        # 4) Negative: different switched route is refused.
        diff_route_sel = {**sel, 'route': {'provider': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'}}
        with (patch('adoption_sources.load_source', return_value=make_source()),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            diff_route_preview = adoption.inspect(d, diff_route_sel, auth)
            self.assertFalse(diff_route_preview['available'])
            self.assertEqual(diff_route_preview['completed'], {})

        # 5) Negative: unproven switched route (proof verified=False and refresh fails) is refused even with explicit route.
        proof_path.write_text(json.dumps({'child_run_id': src_run_id, 'verified': False, 'observed_route': {}}))
        explicit_same_sel = {**sel, 'route': dict(route_spec)}
        with (patch('adoption_sources.load_source', return_value=make_source()),
              patch('linked_run._refresh_route_proof', side_effect=ValueError('unproven route')),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            unproven_preview = adoption.inspect(d, explicit_same_sel, auth)
            self.assertFalse(unproven_preview['available'])
            self.assertEqual(unproven_preview['completed'], {})
        proof_path.write_text(json.dumps(valid_proof))

        # 6) Negative: earlier module's own unit text changed -> refused.
        self.plan.write_text(revised_plan.replace('Two.', 'Two, own unit text changed.'), encoding='utf-8')
        own_changed = self.commit('edit U2 own unit text')
        with (patch('adoption_sources.load_source', return_value=make_source()),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            own_preview = adoption.inspect(d, sel, auth)
            self.assertFalse(own_preview['available'])
            self.assertEqual(own_preview['completed'], {})
        d.git('reset', '--hard', '-q', dest)

        # 7) Negative: extra unattributed commit on a shared file -> refused.
        Path('shared_core.py').write_text('CORE = 99\n')
        self.commit('extra unattributed commit on shared_core.py')
        with (patch('adoption_sources.load_source', return_value=make_source()),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            extra_preview = adoption.inspect(d, sel, auth)
            self.assertFalse(extra_preview['available'])
            self.assertEqual(extra_preview['completed'], {})
        d.git('reset', '--hard', '-q', dest)

        # 8) Negative: safety blocker on source stays refused even with revised plan.
        with (patch('adoption_sources.load_source', return_value=make_source(blocked='safety_refusal')),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            with self.assertRaisesRegex(ValueError, 'blocked: safety_refusal'):
                adoption.inspect(d, sel, auth)

        # 9) Positive + negative: strict require_independent_peer=True on switched source enforces external_review independence.
        strict_peer = {**peer_elig, 'require_independent_peer': True}
        indep_ext = {'status': 'completed', 'provider': 'codex', 'route': 'codex', 'usable_receipt': True}
        same_ext = {'status': 'completed', 'provider': 'anthropic', 'route': 'claude', 'usable_receipt': True}
        for ext, expected_ok in ((indep_ext, True), (same_ext, False), (None, False)):
            strict_src = make_source()
            strict_src['artifacts']['switch'] = {**sw_artifact, 'peer_eligibility': strict_peer}
            strict_src['lineage'] = {**strict_src['lineage'], 'peer_eligibility': strict_peer}
            if ext is not None:
                strict_src['reviews'][0]['report'] = {**strict_src['reviews'][0]['report'], 'external_review': ext}
            with (patch('adoption_sources.load_source', return_value=strict_src),
                  patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
                res = adoption.inspect(d, sel, auth)
                self.assertEqual(res['available'], expected_ok, f'ext={ext}')
                if expected_ok:
                    self.assertEqual(res['completed'], {'U2': u2_clean})
                else:
                    self.assertEqual(res['completed'], {})

        # 10) Positive + negative: inherited-switch continuation source (no artifacts['switch']) proves/refuses route & peer.
        def make_cont_src(*, peer_cfg=peer_elig, ext=None):
            cs = make_source(with_switch=False)
            cs['lineage'] = {
                '_kind': 'continuation',
                'inherited_route_lineage': {'switch_id': switch_id},
                'inherited_peer_eligibility': peer_cfg,
            }
            if ext is not None:
                cs['reviews'][0]['report'] = {**cs['reviews'][0]['report'], 'external_review': ext}
            return cs

        with (patch('adoption_sources.load_source', return_value=make_cont_src()),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            cont_ok = adoption.inspect(d, sel, auth)
            self.assertTrue(cont_ok['available'])
            self.assertEqual(cont_ok['completed'], {'U2': u2_clean})

        # 10a) Negative: unproven inherited-switch route fails closed even under explicit_same_sel.
        proof_path.write_text(json.dumps({'child_run_id': src_run_id, 'verified': False, 'observed_route': {}}))
        with (patch('adoption_sources.load_source', return_value=make_cont_src()),
              patch('linked_run._refresh_route_proof', side_effect=ValueError('unproven inherited switch')),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            cont_unproven = adoption.inspect(d, explicit_same_sel, auth)
            self.assertFalse(cont_unproven['available'])
            self.assertEqual(cont_unproven['completed'], {})
        proof_path.write_text(json.dumps(valid_proof))

        # 10b) Negative + positive: strict inherited_peer_eligibility refuses missing/same-family ext and accepts indep_ext.
        for ext, expected_ok in ((None, False), (same_ext, False), (indep_ext, True)):
            with (patch('adoption_sources.load_source', return_value=make_cont_src(peer_cfg=strict_peer, ext=ext)),
                  patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
                cont_peer = adoption.inspect(d, sel, auth)
                self.assertEqual(cont_peer['available'], expected_ok, f'cont ext={ext}')
                self.assertEqual(cont_peer['completed'], {'U2': u2_clean} if expected_ok else {})

        # 11) Negative: switch artifact resolved_route disagreeing with proven route fails closed.
        mismatch_src = make_source()
        mismatch_src['artifacts']['switch'] = {
            **sw_artifact,
            'resolved_route': {'provider': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'},
        }
        with (patch('adoption_sources.load_source', return_value=mismatch_src),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            mismatch_res = adoption.inspect(d, sel, auth)
            self.assertFalse(mismatch_res['available'])
            self.assertEqual(mismatch_res['completed'], {})

        # 12) Positive + negative: pre-upgrade carried review_policy with legacy raw SHA-256 template hash.
        import hashlib
        base_dest_policy = adoption.pinned_policy(d, d.HOME, dest)
        legacy_base = {
            **base_dest_policy,
            'route': dict(route_spec),
            'peer': {'require_independent_peer': False, 'adoption_bound': True},
        }
        src_tpl_raw_sha = hashlib.sha256(src_tpl.read_bytes()).hexdigest()
        dest_tpl_raw_sha = hashlib.sha256((d.HOME / 'templates' / 'compound-engineering.toml').read_bytes()).hexdigest()
        bad_tpl_raw_sha = hashlib.sha256(bad_tpl.read_bytes()).hexdigest()

        # 12a) Positive: legacy hash matches src_runtime (differs only in implement text) -> normalized and accepted.
        leg_src_ok = make_source()
        leg_src_ok['reviews'][0]['review_policy'] = {
            **legacy_base, 'artifacts': {'templates/compound-engineering.toml': src_tpl_raw_sha},
        }
        with (patch('adoption_sources.load_source', return_value=leg_src_ok),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            leg_res = adoption.inspect(d, sel, auth)
            self.assertTrue(leg_res['available'])
            self.assertEqual(leg_res['completed'], {'U2': u2_clean})

        # 12b) Positive: legacy hash matches destination runtime bytes (byte-identical template) -> normalized and accepted.
        leg_dest_ok = make_source(runtime_path=bad_tpl_runtime)
        leg_dest_ok['reviews'][0]['review_policy'] = {
            **legacy_base, 'artifacts': {'templates/compound-engineering.toml': dest_tpl_raw_sha},
        }
        with (patch('adoption_sources.load_source', return_value=leg_dest_ok),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            leg_dest_res = adoption.inspect(d, sel, auth)
            self.assertTrue(leg_dest_res['available'])
            self.assertEqual(leg_dest_res['completed'], {'U2': u2_clean})

        # 12c) Negative: legacy hash matches template with changed code_review text -> refused after normalization.
        leg_bad_review = make_source(runtime_path=bad_tpl_runtime)
        leg_bad_review['reviews'][0]['review_policy'] = {
            **legacy_base, 'artifacts': {'templates/compound-engineering.toml': bad_tpl_raw_sha},
        }
        with (patch('adoption_sources.load_source', return_value=leg_bad_review),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            leg_bad_res = adoption.inspect(d, sel, auth)
            self.assertFalse(leg_bad_res['available'])
            self.assertEqual(leg_bad_res['completed'], {})

        # 12d) Negative: legacy hash matches neither source nor destination runtime -> fails closed.
        leg_unknown = make_source()
        leg_unknown['reviews'][0]['review_policy'] = {
            **legacy_base, 'artifacts': {'templates/compound-engineering.toml': '0' * 64},
        }
        with (patch('adoption_sources.load_source', return_value=leg_unknown),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            leg_unk_res = adoption.inspect(d, sel, auth)
            self.assertFalse(leg_unk_res['available'])
            self.assertEqual(leg_unk_res['completed'], {})

        # 12e) Negative: legacy hash matches template but route differs -> still refused.
        leg_diff_route = make_source()
        leg_diff_route['reviews'][0]['review_policy'] = {
            **legacy_base,
            'route': {'provider': 'claude', 'model': 'claude-opus-5-6', 'effort': 'high'},
            'artifacts': {'templates/compound-engineering.toml': src_tpl_raw_sha},
        }
        with (patch('adoption_sources.load_source', return_value=leg_diff_route),
              patch('provider_preflight.preflight_route', side_effect=fake_preflight)):
            leg_route_res = adoption.inspect(d, sel, auth)
            self.assertFalse(leg_route_res['available'])
            self.assertEqual(leg_route_res['completed'], {})

    def test_overlapping_partial_work_defers_recheck_to_next_module_verification(self):
        import subprocess
        import stage_gates as stg
        import workflow_config as wc

        Path('.execute-plan').mkdir(exist_ok=True)
        Path('.execute-plan/config.toml').write_text(
            '[[verify]]\n'
            'paths = ["u1_only.py"]\n'
            'run = ["python3", "-B", "-c", "import shared_core; assert shared_core.CORE == 4, \'u1-check\'"]\n'
            '[[verify]]\n'
            'paths = ["u2_only.py"]\n'
            'run = ["python3", "-B", "-c", "import shared_core; assert shared_core.CORE == 4, \'u2-check\'"]\n',
            encoding='utf-8',
        )
        self.plan.write_text(
            '## Decisions\n\n- D1: initial\n\n### U1. First\nOne.\n### U2. Second\nTwo.\n### U3. Third\nThree.\n### U5. Fifth\nFive.\n',
            encoding='utf-8',
        )
        u1_base = self.commit('initial plan and U1/U2 check rules')

        # U1 (non-overlapping with U2/U3) creates only u1_only.py and gets a clean review.
        Path('u1_only.py').write_text('U1 = 1\n')
        u1_verified = self.commit('implement U1')
        code_log, _ = wc.plan_journal_paths(self.plan)
        code_log.write_text('clean U1 review\n')
        u1_clean = self.commit('code review (U1): no findings')

        # U2 (overlapping with U3) creates u2_only.py and shared_core.py (CORE == 4 passes).
        Path('u2_only.py').write_text('U2 = 1\n')
        Path('shared_core.py').write_text('CORE = 4\n')
        u2_verified = self.commit('implement U2')
        code_log.write_text(code_log.read_text() + 'clean U2 review\n')
        u2_clean = self.commit('code review (U2): no findings')

        # U3 partial commit temporarily breaks shared_core.CORE (3 != 4) without touching u1_only.py or u2_only.py.
        Path('shared_core.py').write_text('CORE = 3\n')
        Path('u3_part1.py').write_text('PART = 1\n')
        u3_c1 = self.commit('U3 partial overlapping edit breaking U1/U2 checks temporarily')

        # Plan revised in shared section + U3.
        self.plan.write_text(
            '## Decisions\n\n- D1: initial\n- D24: new shared rule\n\n### U1. First\nOne.\n### U2. Second\nTwo.\n### U3. Third\nThree revised.\n### U5. Fifth\nFive.\n',
            encoding='utf-8',
        )
        dest = self.commit('revise shared section and U3')

        part = dict(reviewed_sha=u1_base, partition_sha=u1_base, modules=self.groups)
        skip = {'U5': dict(status='skipped_by_human', jump_commit=u1_clean, from_head=u1_clean,
                           authorization={'authorized_by': 'human', 'executed_by': 'human', 'reason': 'known'})}
        u1_ver = dict(scope='U1', base=u1_base, sha=u1_verified, driver=['git diff --check'])
        u2_ver = dict(scope='U2', base=u1_clean, sha=u2_verified, driver=['git diff --check'])
        u1_patch_sha = ledger.patch_summary(d, u1_base, u1_verified, ledger.journal_paths(self.plan))['sha256']
        u2_patch_sha = ledger.patch_summary(d, u1_clean, u2_verified, ledger.journal_paths(self.plan))['sha256']
        src_run_id = '33333333-3333-4333-8333-333333333333'
        source = dict(
            id=src_run_id, version='0.11.3', head=u3_c1, rev=u1_base,
            review_policy=adoption.pinned_policy(d, d.HOME, u1_base),
            plan_result=dict(head=u1_base, outcome='accepted_by_human'),
            partition=part, completed={'U1': u1_clean, 'U2': u2_clean}, skipped=skip,
            scope={'scope': 'U3', 'base': u2_clean}, artifacts={},
            reviews=[
                dict(
                    scope='U1', outcome='clean', round=1, base=u1_base, reviewed=u1_verified, commit=u1_clean,
                    patch_sha256=u1_patch_sha, verification=u1_ver,
                    report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
                ),
                dict(
                    scope='U2', outcome='clean', round=1, base=u1_clean, reviewed=u2_verified, commit=u2_clean,
                    patch_sha256=u2_patch_sha, verification=u2_ver,
                    report=dict(coverage_complete=True, blockers=[], findings=[], summary='clean'),
                ),
            ],
            partial_implementation=dict(scope='U3', base=u2_clean, head=u3_c1, receipt={
                'status': 'blocked', 'verification': 'Partial U3', 'done': ['part1'], 'todo': ['restore CORE=4'],
                'blocker_category': 'human_decision_required', 'blocker_reason': 'Need D24',
                'decision_questions': ['Q?'], 'unblock_condition': 'Answer', 'verification_evidence': [],
            }),
            blocked='human_decision_required',
        )
        # Positive: BOTH non-overlapping U1 and overlapping U2 are deferred for U3 when active resumes at implement.
        ctx = ledger.select_prefix(d, self.plan, dest, [source], 'U3:implement',
                                   policy=adoption.pinned_policy(d, d.HOME, dest))
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['recheck'], [
            {'scope': 'U1', 'base': u1_base, 'paths': ['u1_only.py'], 'deferred_for': 'U3'},
            {'scope': 'U2', 'base': u1_clean, 'paths': ['shared_core.py', 'u2_only.py'], 'deferred_for': 'U3'},
        ])
        ctx.update(plan=str(self.plan), rev=dest, source_runs=[], linked=None)

        run_id = '44444444-4444-4444-8444-444444444444'
        adopt_id = '112233445566112233445566'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts = gitdir / run_id
        artifacts.mkdir(exist_ok=True)
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Adopt overlapping U3', 'execution': 'on-behalf'}
        record = dict(id=adopt_id, context=ctx, authorization=auth)
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': dest, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adopt_id, 'WORKFLOW_RUN_ID': run_id,
        }))
        d.git('switch', '-qc', d.branch(self.plan, dest) + '-' + adopt_id)
        self.enterContext(patch('adoption_launch.read_record', return_value=record))
        self.enterContext(patch('adoption_launch.claim_intake'))

        # Startup does NOT fail on the half-finished partial tree (CORE == 3) for either U1 or U2,
        # and writes no stale adoption-recheck.
        self.assertEqual(d.init(), str(self.plan))
        self.assertEqual(ae.verify(d), 'skip')
        self.assertFalse(d.file_for('adoption-recheck').exists())
        selected_scope = d.select()
        self.assertEqual((selected_scope['scope'], selected_scope['base']), ('U3', u2_clean))

        # Negative: U3 commits u3_part2.py while shared_core.CORE is still 3 -> deferred U1/U2 checks fail verification
        # even though U3 never touched u1_only.py or u2_only.py!
        Path('u3_part2.py').write_text('PART = 2\n')
        broken_head = self.commit('U3 commit still leaving CORE broken')
        with self.assertRaisesRegex(ValueError, 'verification command failed'):
            stg.verify_module_commit(
                d, 'U3', u2_clean, broken_head, skills=[], reported_verification='broken', resolution='verified',
                raw_receipt={'status': 'complete', 'verification': 'broken'},
            )
        # Negative: stale saved_checks omitting deferred checks cannot bypass rerunning d.verify.
        with self.assertRaisesRegex(ValueError, 'verification command failed'):
            stg._check_module_commit(
                d, 'U3', u2_clean, broken_head, stage='modules.verified',
                raw_receipt={'status': 'complete', 'verification': 'broken'},
                process=None, saved_checks=['git diff --check'],
            )

        # Positive: U3 finishes and restores shared_core.CORE = 4 -> verification passes and runs BOTH U1 & U2 checks.
        Path('shared_core.py').write_text('CORE = 4\n')
        fixed_head = self.commit('U3 finishes and restores CORE == 4')
        ran = stg.verify_module_commit(
            d, 'U3', u2_clean, fixed_head, skills=[], reported_verification='ok', resolution='verified',
            raw_receipt={'status': 'complete', 'verification': 'ok'},
        )
        self.assertTrue(any('u1-check' in cmd for cmd in ran), ran)
        self.assertTrue(any('u2-check' in cmd for cmd in ran), ran)

        # Positive + negative: fix_code verify_candidate also enforces deferred checks on U3 fix candidates
        # (including when read from adoption-baseline after a provider switch).
        adoption_doc = d.load('adoption')
        d.file_for('adoption').unlink()
        d.store('adoption-baseline', adoption_doc)
        Path('u3_part2.py').write_text('PART = 22\n')
        ok_cand = stg.fix_candidate({'u3_part2.py'})
        cand_ran = stg.verify_candidate(d, {'u3_part2.py'}, ok_cand, 'modules.fix_code', 'U3', u2_clean, None)
        self.assertTrue(any('u1-check' in cmd for cmd in cand_ran), cand_ran)
        self.assertTrue(any('u2-check' in cmd for cmd in cand_ran), cand_ran)
        Path('shared_core.py').write_text('CORE = 9\n')
        bad_cand = stg.fix_candidate({'shared_core.py'})
        with self.assertRaises(subprocess.CalledProcessError):
            stg.verify_candidate(d, {'shared_core.py'}, bad_cand, 'modules.fix_code', 'U3', u2_clean, None)
        d.git('checkout', '--', 'u3_part2.py', 'shared_core.py')

        # Paired control: immediate (non-deferred) recheck entry still runs at startup and writes adoption-recheck.
        immediate_marker = {
            **adoption_doc,
            'audit': fixed_head,
            'recheck': [{'scope': 'U1', 'base': u1_base, 'paths': ['u1_only.py']}],
        }
        ae._recheck_completed(d, immediate_marker)
        self.assertTrue(d.file_for('adoption-recheck').exists())
        self.assertIn('U1', d.load('adoption-recheck')['checks'])

    def test_chained_adoption_after_verified_overlapping_module_fix_verifies_and_enters_review(self):
        import adoption_sources as src_mod
        import plan_modules as pm
        import workflow_config as wc

        base_plan = '## Decisions\n\n- D1: initial\n\n' + self.plan.read_text()
        self.plan.write_text(base_plan)
        orig_rev = self.commit('approve initial plan')
        orig_groups = [
            dict(refs=['U1'], reason='first', acceptance='check U1'),
            dict(refs=['U5'], reason='fifth', acceptance='check U5'),
            dict(refs=['U2'], reason='second', acceptance='original detailed U2 acceptance criteria'),
            dict(refs=['U3'], reason='third', acceptance='check U3'),
        ]
        code_log, mod_log = wc.plan_journal_paths(self.plan)
        run_a_id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        run_b_id = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        run_c_id = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        state_a = pm.initial_state(self.plan, run_a_id, orig_rev, orig_rev, code_log.name, orig_groups, b'')
        mod_log.write_text(pm.render_run(state_a))
        part_a_sha = self.commit(pm.PARTITION_SUBJECT)
        skip_auth = {'authorized_by': 'human', 'executed_by': 'human', 'execution': 'direct-human', 'reason': 'already done'}
        jump_id = '999999999999999999999999'
        recorded_at = '2026-12-28T10:00:00Z'
        jump_heading = f'jump to U2 @ {part_a_sha} — skipped_by_human'
        jump_payload = {
            'authorization': skip_auth, 'from_head': part_a_sha, 'target': 'U2',
            'jump_id': jump_id, 'parent_run_id': run_a_id, 'created_at': recorded_at,
            'skipped_modules': ['U1', 'U5'],
        }
        state_a = pm.record_skip(state_a, ['U1', 'U5'], dict(
            head=part_a_sha, target='U2', log_heading=jump_heading,
            authorized_by='human', executed_by='human', execution='direct-human', reason='already done',
            jump_id=jump_id, parent_run_id=run_a_id, recorded_at=recorded_at,
        ))
        mod_log.write_text(pm.render_run(state_a))
        code_log.write_text(f'\n## {jump_heading}\n\n    {json.dumps(jump_payload)}\n')
        skip_sha = self.commit('execute-plan: jump to U2 (skipped_by_human)')
        skip_map = {
            u: dict(status='skipped_by_human', jump_commit=skip_sha, from_head=part_a_sha, target='U2',
                    authorization=skip_auth, jump_id=jump_id, parent_run_id=run_a_id, recorded_at=recorded_at)
            for u in ('U1', 'U5')
        }

        # Run A: U2 implemented and reviewed cleanly with insertion-order superseded evidence.
        Path('shared.py').write_text('VALUE = 1\n')
        Path('test_u2.py').write_text('import shared\nassert shared.VALUE >= 1\n')
        u2_reviewed = self.commit('implement U2')
        u2_ver_insertion = {
            'driver': ['git diff --check'],
            'reported': 'u2 ok',
            'evidence': {
                'behavior_change': True,
                'has_code_diff': True,
                'entries': [make_entry('U2', added=['test_u2.py'], commands=[('python3 test_u2.py', 'passed')])],
                'superseded': [{
                    'sha': u2_reviewed,
                    'entry': {
                        'target': 'U2',
                        'behavior_changed': True,
                        'commands_run': [{'command': 'python3 test_u2.py', 'outcome': 'ok', 'status': 'passed'}],
                    },
                }],
            },
        }
        state_a = pm.record_completion(state_a, 'U2', u2_reviewed, u2_ver_insertion)
        mod_log.write_text(pm.render_run(state_a))
        code_log.write_text(code_log.read_text() + f'\n## U2 @ {u2_reviewed}\n\nNo findings.\n')
        u2_clean = self.commit('code review (U2): no findings')
        u2_patch_sha = ledger.patch_summary(d, skip_sha, u2_reviewed, ledger.journal_paths(self.plan))['sha256']

        # Shared plan revised before Run B adopts Run A.
        self.plan.write_text(base_plan.replace('- D1: initial', '- D1: initial\n- D2: bounds rule'))
        rev_b = self.commit('revise shared plan for Run B')
        aid_b = '1234abcd1234abcd1234abcd'
        adopted_groups = [
            *orig_groups[:2],
            dict(refs=['U2'], reason='second',
                 acceptance='Use the acceptance criteria in the currently approved unit text and shared plan requirements.'),
            dict(refs=['U3'], reason='third',
                 acceptance='Use the acceptance criteria in the currently approved unit text and shared plan requirements.'),
        ]
        u2_ver_sorted = json.loads(json.dumps(u2_ver_insertion, sort_keys=True))
        audit_entry_b = f'\n## Adopt prior run progress {aid_b}\n\n- carried U2 clean, next U3:implement\n'
        prefix_b = mod_log.read_bytes() + audit_entry_b.encode()
        state_b = pm.initial_state(self.plan, run_b_id, rev_b, rev_b, code_log.name, adopted_groups, prefix_b)
        for u in ('U1', 'U5'):
            state_b = pm.record_skip(state_b, [u], dict(
                head=part_a_sha, target='U2', log_heading=f'Adopt prior run progress {aid_b}',
                authorized_by='human', executed_by='human', execution='direct-human', reason='already done',
                jump_id=jump_id, parent_run_id=run_a_id, recorded_at=recorded_at,
            ))
        state_b = pm.record_completion(state_b, 'U2', u2_reviewed, u2_ver_sorted)
        mod_log.write_bytes(prefix_b + pm.render_run(state_b).encode())
        code_log.write_text(code_log.read_text() + audit_entry_b)
        audit_b = self.commit('execute-plan: adopt prior run progress ' + aid_b)

        # Run B: U3 finishes implementation, simplification, and 4 review/fix rounds touching shared.py.
        Path('shared.py').write_text('VALUE = 2\n')
        Path('u3.py').write_text('U3 = 1\n')
        u3_impl = self.commit('implement U3')
        Path('u3.py').write_text('U3 = 2\n')
        u3_simp = self.commit('simplify U3')
        cur_sha = u3_simp
        review_rounds = []
        for r in range(1, 5):
            Path('shared.py').write_text(f'VALUE = {2 + r}\n')
            code_log.write_text(code_log.read_text() + f'\n## U3 @ {cur_sha}\n\n- r{r} finding\n')
            next_sha = self.commit('code review (U3): apply findings')
            review_rounds.append((r, cur_sha, next_sha))
            cur_sha = next_sha
        u3_verified = cur_sha

        # Build Run B worktree/artifacts so load_source reads the real stopped source run.
        repo_root = Path.cwd().resolve()
        src_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        src_wt = src_root / 'run-b-worktree'
        d.git('worktree', 'add', '-qb', 'execute-plan/run-b', str(src_wt), u3_verified)
        src_gitdir = Path(d.git('-C', str(src_wt), 'rev-parse', '--absolute-git-dir')).resolve()
        src_home = src_gitdir / 'execute-plan-runtime'
        (src_home / 'scripts').mkdir(parents=True)
        (src_home / 'scripts' / 'execute_plan.py').write_text('raise AssertionError("executed source driver")\n')
        (src_home / 'assets').mkdir()
        (src_home / 'SKILL.md').write_text('---\nname: execute-plan\nmetadata:\n  version: "0.11.4"\n---\n')
        src_arts = src_root / 'artifacts' / 'runs' / run_b_id
        src_arts.mkdir(parents=True, exist_ok=True)

        def put_src(key, val):
            (src_arts / f'execute-plan-{key}.json').write_text(json.dumps(val))

        put_src('run', {'run_id': run_b_id, 'workspace': str(src_wt), 'git_dir': str(src_gitdir),
                        'artifacts_dir': str(src_arts), 'branch': 'execute-plan/run-b', 'rev': rev_b,
                        'plan': str(self.plan)})
        put_src('plan', str(self.plan))
        put_src('adoption', {'id': aid_b, 'audit': audit_b, 'active': None, 'next_stage': 'U3:implement',
                             'require_independent_peer': False})
        put_src('partition', {'reviewed_sha': rev_b, 'partition_sha': audit_b, 'historical_base': part_a_sha,
                              'modules': adopted_groups})
        put_src('modules-state', state_b)
        put_src('completed', {'U2': u2_clean})
        put_src('skipped', skip_map)
        u3_base = audit_b
        other_modules = [
            {'module_index': j + 1, 'scope': ','.join(adopted_groups[j]['refs']), **adopted_groups[j],
             'status': 'skipped' if ','.join(adopted_groups[j]['refs']) in skip_map else 'completed'}
            for j in range(3)
        ]
        u3_scope = dict(
            scope='U3', base=u3_base, plan=str(self.plan), review_plan=None, reason='third',
            acceptance=adopted_groups[3]['acceptance'], approved_sha=rev_b, reviewed_sha=rev_b,
            refs=['U3'], module_index=4, module_count=4, is_whole_plan=False, other_modules=other_modules,
            allowed_scope={'editable': 'Repository files needed to implement and test only the active module, excluding protected paths.',
                           'protected_paths': wc.protected_path_specs('docs/plans'),
                           'excluded_modules': ['U1', 'U5', 'U2'], 'must_commit_cleanly': True, 'no_publish': True},
        )
        put_src('scope', u3_scope)
        put_src('impl-verified', ['U3', u3_base, u3_impl])
        put_src('impl-handoff', {'scope': 'U3', 'base': u3_base, 'impl_head': u3_impl})
        put_src('verified', ['U3', u3_base, u3_verified])
        put_src('verification', dict(scope='U3', base=u3_base, sha=u3_verified, driver=['git diff --check'],
                                     reported='u3 verified', evidence={'behavior_change': True, 'entries': []}))
        put_src('simplify', {'status': 'applied', 'head': u3_simp, 'scope': 'U3', 'base': u3_base, 'impl_head': u3_impl})

        policy = adoption.pinned_policy(d, d.HOME, rev_b)
        u2_report = {'coverage_complete': True, 'findings': [], 'blockers': [],
                     'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': 'clean'}
        u2_proof = {
            'scope': 'U2', 'outcome': 'clean', 'round': 1, 'base': skip_sha, 'reviewed': u2_reviewed,
            'commit': u2_clean, 'patch_sha256': u2_patch_sha,
            'verification': {**u2_ver_sorted, 'scope': 'U2', 'base': skip_sha, 'sha': u2_reviewed},
            'report': u2_report,
        }
        record_b = dict(
            id=aid_b, workspace=str(src_wt), digest='record-b-digest', rev=rev_b,
            authorization={'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'adopt Run A', 'execution': 'on-behalf'},
            context={
                'partition': {'reviewed_sha': orig_rev, 'partition_sha': part_a_sha, 'modules': adopted_groups},
                'completed': {'U2': u2_clean}, 'skipped': skip_map,
                'completed_reviews': {'U2': u2_proof},
                'policy': policy,
                'plan_result': None,
                'original_limits': {'plan_review': 3, 'code_review': 5, 'final_review': 3},
                'active': None, 'next_stage': 'U3:implement', 'require_independent_peer': False,
                'authorization_reasons': ['plan_revision_changed'],
            },
        )
        mod_path = [{'groupId': 'modules', 'iteration': 1}]
        loop_rounds = [
            {'loop_group_path': mod_path, 'nodes': [
                {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(u3_scope)},
                {'node_id': 'modules.implement', 'state': 'completed',
                 'output': json.dumps({'status': 'complete', 'not_published': True, 'verification': 'ok'})},
                {'node_id': 'modules.impl_verified', 'state': 'completed', 'output': 'verified'},
                {'node_id': 'modules.simplify', 'state': 'completed', 'output': json.dumps({'status': 'applied'})},
                {'node_id': 'modules.verified', 'state': 'completed', 'output': 'verified'},
                {'node_id': 'modules.review_code', 'state': 'failed', 'error': 'quota exceeded'},
            ]},
            *[
                {'loop_group_path': [*mod_path, {'groupId': 'review_code', 'iteration': r}], 'nodes': [
                    {'node_id': 'modules.review_code.code_sha', 'state': 'completed', 'output': reviewed_sha},
                    {'node_id': 'modules.review_code.code_receipt', 'state': 'completed',
                     'output': json.dumps({'coverage_complete': True, 'blockers': [], 'findings': [f'r{r} finding'],
                                           'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': f'round {r}'})},
                    {'node_id': 'modules.review_code.fix_verified', 'state': 'completed', 'output': 'verified'},
                    {'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'again'},
                ]}
                for r, reviewed_sha, _ in review_rounds
            ],
        ]
        events = [
            {'id': 'ev-1', 'event_order': 1, 'event_type': 'node_completed', 'workflow_run_id': run_b_id,
             'step_name': 'modules.impl_verified',
             'data': {'invocation': {'loopPath': mod_path}, 'node_output': 'verified',
                      'attempt': {'id': 1, 'checkoutStart': {'kind': 'git', 'commit': u3_impl,
                                                             'tree': d.git('rev-parse', f'{u3_impl}^{{tree}}'),
                                                             'worktree': {'status': 'clean'}}}}},
            {'id': 'ev-2', 'event_order': 2, 'event_type': 'node_completed', 'workflow_run_id': run_b_id,
             'step_name': 'modules.verified',
             'data': {'invocation': {'loopPath': mod_path}, 'node_output': 'verified',
                      'attempt': {'id': 1, 'checkoutStart': {'kind': 'git', 'commit': u3_verified,
                                                             'tree': d.git('rev-parse', f'{u3_verified}^{{tree}}'),
                                                             'worktree': {'status': 'clean'}}}}},
        ]
        src_record = {'run_id': run_b_id, 'status': 'failed', 'artifacts': {'root': str(src_arts)},
                      'first_failed_node': 'modules.code_review', 'nodes': [{'node_id': 'intake', 'state': 'completed'}]}
        src_run = {'id': run_b_id, 'workflow_name': 'execute-plan', 'working_path': str(src_wt),
                   'status': 'failed', 'completed_at': '2026-12-29T10:00:00Z', 'codebase_id': 'repo-id',
                   'output_root': str(src_root), 'terminal_record': src_record, 'loop_rounds': loop_rounds,
                   'metadata': {'inputs': {'home': str(src_home), 'plan': str(self.plan), 'rev': rev_b, 'adoption': aid_b},
                                'workflow_source': {'origin': str(src_home / 'assets')}}}

        def fake_archon(*args):
            if args == ('workflow', 'get', run_b_id, '--verbose'):
                return src_run
            if args == ('project', 'list'):
                return {'projects': [{'id': 'repo-id', 'kind': 'repo', 'default_cwd': str(repo_root)}]}
            if args == ('workflow', 'get', run_b_id, '--events', '--verbose'):
                return {**src_run, 'events': events}
            raise AssertionError(args)

        # Destination adds one single-parent (U3)-attributed fix commit on top of u3_verified touching shared.py.
        Path('shared.py').write_text('VALUE = 4\n')
        Path('test_u3.py').write_text('import shared, u3\nassert shared.VALUE == 4 and u3.U3 == 2\n')
        u3_fix = self.commit('fix(bounds): tighten U3 check (U3)')

        with patch('adoption_launch.inspect_record', return_value=record_b), \
             patch('adoption_launch._proofs', return_value=run_b_id):
            loaded = src_mod.load_source(d, run_b_id, self.plan, repo_root / '.git', archon_fn=fake_archon)
        loaded['review_policy'] = policy

        dest_policy = adoption.pinned_policy(d, d.HOME, u3_fix)
        ctx = ledger.select_prefix(d, self.plan, u3_fix, [loaded], None, policy=dest_policy)
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['next_stage'], 'U3:verify')
        self.assertEqual(ctx['completed'], {'U2': u2_clean})
        self.assertEqual([r['scope'] for r in ctx['recheck']], ['U2'])
        self.assertEqual(ctx['active']['scope'], 'U3')
        self.assertEqual(ctx['active']['imports'], [u3_fix])
        self.assertEqual(ctx['active']['used_rounds'], 4)
        self.assertFalse(ctx['active']['needs_simplify'])
        self.assertIn('imported_commits', ctx['authorization_reasons'])

        # approve --adopt -> verification on destination HEAD -> enters U3:review without redoing implement or simplify.
        ctx.update(plan=str(self.plan), rev=u3_fix, source_runs=[], linked=None, policy=dest_policy,
                   original_limits={'plan_review': 3, 'code_review': 5, 'final_review': 3})
        adopt_c_id = '5678efab5678efab5678efab'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts_c = gitdir / run_c_id
        artifacts_c.mkdir(exist_ok=True)
        record_c = dict(id=adopt_c_id, context=ctx,
                        authorization={'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'chained adopt', 'execution': 'on-behalf'})
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts_c), 'INPUTS_REV': u3_fix, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adopt_c_id, 'WORKFLOW_RUN_ID': run_c_id,
        }))
        d.git('switch', '-qc', d.branch(self.plan, u3_fix) + '-' + adopt_c_id)
        self.enterContext(patch('adoption_launch.read_record', return_value=record_c))
        self.enterContext(patch('adoption_launch.claim_intake'))

        self.assertEqual(d.init(), str(self.plan))
        audit_c = d.head()
        self.assertEqual(d.run_mode(), 'adopt_module')
        self.assertEqual(ae.verification_route(d), 'evidence')
        d.subprocess.run([sys.executable, '-B', 'test_u3.py'], check=True)
        evidence = make_impl_receipt(evidence=[make_entry(
            'U3', added=['test_u3.py'], commands=[('python3 test_u3.py', 'passed')],
        )])
        self.assertEqual(ae.verify(d, json.dumps(evidence)), 'verified')
        self.assertEqual(d.load('verified'), ['U3', u3_base, audit_c])
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.begin('code'), audit_c)
        self.assertEqual(d.load('adoption')['active']['used_rounds'], 4)
        self.assertFalse(d.load('adoption')['active']['needs_simplify'])
