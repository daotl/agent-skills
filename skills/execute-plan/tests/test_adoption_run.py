"""Replay the driver gates from a synthetic adopted prefix without starting agents."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import test_adoption_ledger as fixtures
from fixture_env import finish_code
from verification_fixture import make_entry, make_impl_receipt
import adoption_ledger as ledger
import adoption_run as adoption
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
        self.assertEqual(adoption.verification_route(d), 'evidence')
        with self.assertRaisesRegex(ValueError, 'current evidence'):
            adoption.verify(d)
        d.subprocess.run([sys.executable, '-B', 'test_module.py'], check=True)
        evidence = make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                                                          commands=[('python3 test_module.py','passed')])])
        self.assertEqual(adoption.verify(d, json.dumps(evidence)), 'verified')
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
            'U2', behavior_changed=False, inspected=['test_module.py::test_module'])])
        with self.assertRaisesRegex(ValueError, 'existing_tests_inspected'):
            adoption.verify(d, json.dumps(receipt))
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['stage'], 'adoption_verified')
        self.assertEqual(blocker['resume_from'], 'adoption_evidence')
        self.assertEqual(blocker['raw_receipt'], receipt)
        self.assertIn('behavior_change=false', blocker['reason'])
        with self.assertRaisesRegex(ValueError, 'automatic retry not permitted'):
            adoption.verify(d, json.dumps(receipt))
        with self.assertRaisesRegex(ValueError, '--from adoption_evidence'):
            d.sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.load('stage-blocker'), blocker)
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertEqual(d.head(), audit)
        self.assertFalse(d.file_for('adoption-verified').exists())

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
        claim.touch()
        _retry_dispatch_intent(switch_dir).write_text(json.dumps({'switch_id': sid, 'parent_run_id': run['run_id']}))
        self.assertFalse(_rollback_switch_claim(d, gitdir, claim, switch_dir, allow_claimed_rollback=True))
        self.assertTrue(claim.exists())
        self.assertTrue(switch_dir.exists())
        # A launch that provably created no child must not leave the one retry wedged behind the intent.
        self.assertTrue(_rollback_switch_claim(d, gitdir, claim, switch_dir, allow_claimed_rollback=True,
                                               no_child_observed=True))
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
        switch_dir = gitdir / lr.SWITCH_DIR_NAME / sid
        claim = lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, run['run_id'])

        def stage():
            switch_dir.mkdir(parents=True, exist_ok=True)
            claim.parent.mkdir(parents=True, exist_ok=True)
            claim.write_text(json.dumps({'switch_id': sid}))
            (switch_dir / 'claimed-run.json').write_text(json.dumps({'run_id': '7' * 8 + '-7777-4777-8777-' + '7' * 12}))
            _retry_dispatch_intent(switch_dir).write_text(json.dumps({'switch_id': sid, 'parent_run_id': run['run_id']}))

        digest = d.sd.worktree_digest(d, d.sd.observe_git_state(d, base=self.base))
        state = dict(expected_head=d.head(), base_sha=self.base, artifacts_dir=run['artifacts_dir'],
                     plan_str=str(self.plan), rev=run['rev'])
        stage()
        # A changed checkout keeps the claim even for a discarded child: its edits need inspection.
        self.assertFalse(_rollback_switch_claim(d, gitdir, claim, switch_dir, expected_wt_digest='0' * 64,
                                                discard_child=True, **state))
        self.assertTrue(claim.exists() and _retry_dispatch_intent(switch_dir).exists())
        with self.assertRaisesRegex(ValueError, 'expected checkout state'):
            _rollback_switch_claim(d, gitdir, claim, switch_dir, discard_child=True)
        # Stopped on the wrong model with the checkout untouched: claim, runtime and intent are cleared
        # so the one retry can run again on the intended route without manual cleanup.
        self.assertTrue(_rollback_switch_claim(d, gitdir, claim, switch_dir, expected_wt_digest=digest,
                                               discard_child=True, **state))
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())
        self.assertFalse(d.file_for('adoption-evidence-retry').exists())

        # Finalization discards a stopped child that never reached a provider, but keeps one whose
        # model turn started: that child is the retry, and a quota stop continues via switch-context.
        import provider_switch as ps
        child = '7' * 8 + '-7777-4777-8777-' + '7' * 12
        common = dict(gitdir=gitdir, claim_path=claim, switch_dir=switch_dir, switch_id=sid,
                      parent_run_id=run['run_id'], child_run_id=child,
                      expected_route={'provider': 'pi', 'model': 'b'}, old_route={'provider': 'pi', 'model': 'a'},
                      expected_head=state['expected_head'], expected_wt_digest=digest, base_sha=self.base,
                      plan_str=state['plan_str'], rev=state['rev'], artifacts_dir=run['artifacts_dir'],
                      detached=True, archon_fn=lambda *_: {}, run_fn=lambda *a, **k: None)
        stage()
        with self.assertRaisesRegex(ValueError, 'quota') as kept:
            ps._finalize_child_verification(d, **common, stderr_text='quota', precomputed_proof={
                'verified': False, 'status': 'provider_event_failed', 'child_status': 'failed'})
        self.assertIn('claim and pinned runtime were preserved', str(kept.exception))
        self.assertTrue(claim.exists() and _retry_dispatch_intent(switch_dir).exists())
        with self.assertRaisesRegex(ValueError, 'rolled back automatically'):
            ps._finalize_child_verification(d, **common, precomputed_proof={
                'verified': False, 'status': 'unverified_no_provider_event', 'child_status': 'failed'})
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())
        stage()
        with self.assertRaisesRegex(ValueError, 'preserved'):
            ps._finalize_child_verification(d, **common, precomputed_proof={
                'verified': False, 'status': 'unverified_no_provider_event', 'child_status': 'completed'})
        self.assertTrue(claim.exists())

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
        self.assertEqual(adoption.receipt_rejection(root, node, error, {'nodes': [collector, failed]}),
                         {'reason': error, 'blocker': None})
        self.assertIsNone(adoption.receipt_rejection(root, node, error, {'nodes': [failed]}))
        self.assertIsNone(adoption.receipt_rejection(root, node, 'Git is unavailable', {'nodes': [collector, failed]}))

    def test_retry_collector_quota_switch_carries_the_retry_but_second_rejection_does_not(self):
        self._replay()
        d.init()
        record = {**self.record, 'digest': 'fixture-digest',
                  'context': {**self.record['context'], 'require_independent_peer': False}}
        self.enterContext(patch('adoption_launch.inspect_record', return_value=record))
        root = d.file_for('run').parent
        spent = adoption._retry_diagnostics({'receipt_retry': 'bad paths'})
        d.store('adoption-evidence-retry', spent)
        quota = {'category': 'quota_exhausted', 'stuck_node': 'adoption_evidence'}
        state = adoption.inspect_evidence_switch(d, root, quota)
        self.assertEqual(state['receipt_retry'], 'bad paths')
        with self.assertRaisesRegex(ValueError, 'retry already used'):
            adoption.inspect_evidence_switch(d, root, {'category': 'invalid_response', 'stuck_node': 'adoption_verified'})
        with self.assertRaisesRegex(ValueError, 'retry already used'):
            adoption.inspect_evidence_switch(d, root, quota, retry={'reason': 'again', 'blocker': None})
        with self.assertRaisesRegex(ValueError, 'needs inspection'):
            adoption.inspect_evidence_switch(d, root, {**quota, 'category': 'invalid_response'})
        d.store('adoption-evidence-retry', {'reason': 'bad `paths`'})
        with self.assertRaisesRegex(ValueError, 'cannot be carried'):
            adoption.inspect_evidence_switch(d, root, quota)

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
            adoption.inspect_evidence_switch(d, root, diagnosis, retry={'reason': 'bad', 'blocker': {**blocker, 'reason': 'other'}})
        for key, value in (('head', 'f' * 40), ('base', 'f' * 40), ('dirty', True)):
            stale = {**blocker, 'observed_git': {**blocker['observed_git'], key: value}}
            d.store('stage-blocker', stale)
            with self.assertRaisesRegex(ValueError, 'no longer matches the adoption'):
                adoption.inspect_evidence_switch(d, root, diagnosis, retry={'reason': 'bad', 'blocker': stale})
        stale = {**blocker, 'module': 'U9'}
        d.store('stage-blocker', stale)
        with self.assertRaisesRegex(ValueError, 'no longer matches the adoption'):
            adoption.inspect_evidence_switch(d, root, diagnosis, retry={'reason': 'bad', 'blocker': stale})
        d.store('stage-blocker', blocker)
        self.assertEqual(adoption.inspect_evidence_switch(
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
        failed_proc = subprocess.CompletedProcess(['archon'], 1, '', 'archon failed before creating run')
        with self.assertRaisesRegex(ValueError, 'failed to start or locate'):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=False, env={}, call_archon=lambda *_: [],
                call_run=lambda *a, **k: failed_proc, logs_fn=None,
            )
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())
        # Ambiguous launch (new run directory appeared) must retain the intent and block redispatch.
        (switch_dir / 'runtime' / 'assets').mkdir(parents=True)
        claim.write_text(json.dumps({'switch_id': sid}))
        def spawn_unknown(*a, **k):
            (runs_dir / '99999999-9999-4999-8999-999999999999').mkdir(exist_ok=True)
            return failed_proc
        with self.assertRaisesRegex(ValueError, 'failed to start or locate'):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=False, env={}, call_archon=lambda *_: [],
                call_run=spawn_unknown, logs_fn=None,
            )
        self.assertTrue(ps._retry_dispatch_intent(switch_dir).exists())
        # Rerun after the grace period: no child ever appeared, so the stale intent is retired
        # automatically and the same switch is relaunched without any manual cleanup.
        launches = []
        def relaunch(*a, **k):
            launches.append(a[0])
            return failed_proc
        with patch.object(ps, '_RETRY_DISPATCH_GRACE_SECONDS', 0), \
             self.assertRaisesRegex(ValueError, 'failed to start or locate'):
            ps._launch_and_verify_switch(
                d, gitdir, claim, switch_dir, sid, ctx, state, args,
                detached=True, recovering_pending=True, env={}, call_archon=lambda *_: [],
                call_run=relaunch, logs_fn=None,
            )
        self.assertEqual(len(launches), 1)
        self.assertIn(f'switch={sid}', launches[0])
        # The relaunch provably created no child, so it rolled back cleanly and the retry stays available.
        self.assertFalse(claim.exists())
        self.assertFalse(switch_dir.exists())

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
        # No child within the grace period: the wait covers the whole window, then the intent retires.
        clock[0] = 2000.0
        write_intent()
        slept = []
        def tick(seconds):
            slept.append(seconds)
            clock[0] += seconds
        self.assertIsNone(resolve(tick))
        self.assertEqual(sum(slept), 120)
        self.assertFalse(intent.exists())
        self.assertTrue((switch_dir / 'adoption-retry-dispatch.stale.json').exists())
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
        d.store('adoption-evidence-retry', adoption._retry_diagnostics({'receipt_retry': 'bad paths'}))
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
        d.store('adoption-evidence-retry', adoption._retry_diagnostics({'receipt_retry': 'bad paths'}))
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
        state = adoption.inspect_evidence_switch(d, d.file_for('run').parent, diagnosis)
        self.assertEqual(state['marker'], marker)
        self.assertEqual(state['intent'], d.load('adoption-commit'))
        self.assertEqual(d.head(), audit)
        self.assertEqual(d.git('rev-list', '--count', f'{dest}..HEAD'), '1')
        self.assertIsNone(adoption.inspect_evidence_switch(d, d.file_for('run').parent,
                                                            {**diagnosis, 'stuck_node': 'modules.implement'}))

    def test_switch_context_and_intake_resume_adoption_without_moving_git(self):
        self._switch_and_seed()

    def test_rejected_receipt_can_retry_same_route_or_switch_and_collect_once(self):
        self._switch_and_seed(rejected=True)

    def test_second_rejected_receipt_cannot_switch_again(self):
        self._switch_and_seed(rejected=True, reject_retry=True)

    def _switch_and_seed(self, *, rejected=False, reject_retry=False):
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
                'U2', behavior_changed=False, inspected=['test_module.py::test_module'])])
            with self.assertRaisesRegex(ValueError, 'existing_tests_inspected') as rejection:
                adoption.verify(d, json.dumps(bad_receipt))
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
        child = gitdir / 'child-artifacts'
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
        (switch_dir / 'record.json').write_text(json.dumps(stored, default=str))
        with patch.object(d, 'HOME', runtime), patch.dict(os.environ, {'ARTIFACTS_DIR': str(child), 'INPUTS_HOME': str(runtime),
                'INPUTS_ADOPTION': '', 'INPUTS_SWITCH': switch_id}):
            seed_switch(d, self.plan, dest, switch_id)
            self.assertEqual(d.run_mode(), 'adopt_module')
            self.assertEqual(adoption.verification_route(d), 'evidence')
            self.assertEqual(d.load('adoption'), marker)
            self.assertEqual(d.load('scope')['base'], self.base)
            self.assertEqual(d.head(), audit)
            self.assertEqual(journal_bytes, {path: Path(path).read_bytes() for path in journal_bytes})
            receipt = make_impl_receipt(evidence=[make_entry('U2', added=['test_module.py'],
                                                            commands=[('python3 test_module.py', 'passed')])])
            if rejected:
                self.assertIn('existing_tests_inspected', d.load('adoption-evidence-retry')['reason'])
                adoption.validate_resumed_evidence(d, marker)
                seeded_retry = d.load('adoption-evidence-retry')
                d.store('adoption-evidence-retry', {'reason': 'forged'})
                with self.assertRaisesRegex(ValueError, 'differs from authorization'):
                    adoption.validate_resumed_evidence(d, marker)
                d.store('adoption-evidence-retry', seeded_retry)
            if reject_retry:
                with self.assertRaisesRegex(ValueError, 'one evidence retry is exhausted'):
                    adoption.verify(d, json.dumps(bad_receipt))
                self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'unknown_state')
                with self.assertRaisesRegex(ValueError, 'retry already used'):
                    adoption.inspect_evidence_switch(d, child, dict(stuck_node='adoption_verified', category='invalid_response'))
            else:
                self.assertEqual(adoption.verify(d, json.dumps(receipt)), 'verified')
                self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.git('rev-list', '--count', f'{dest}..HEAD'), '1')
        if rejected:
            return

        # Use a real findings commit to make the original adopted branch eligible for continuation.
        self.assertEqual(adoption.verify(d, json.dumps(receipt)), 'verified')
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

    def test_second_switch_keeps_the_adopted_module_round_budget(self):
        stored = {'resume_mode': 'switch_adoption_evidence', 'active_scope': 'U2',
                  'current_budget': 10, 'used_rounds': 7}
        self.assertEqual(_active_module_budget(d.HOME, 'switch', stored, {}, 'module', 'U2'), (10, 7))

    def test_imported_fix_gets_one_iteration_even_with_no_fresh_rounds(self):
        active = dict(scope='U2', base=self.base, used_rounds=10, fix_report={'findings': ['pending fix']})
        stage = adoption.evidence_switch_stage({'marker': {'active': active}}, ['U2'], {}, 10)
        self.assertEqual(stage['remaining_rounds'], 1)
        switched = dict(_kind='switch', resume_mode=stage['resume_mode'], head=self.base,
                        active_scope='U2', used_rounds=10)
        marker = {'audit': self.base, 'active': active}
        self.assertEqual(_used_review_rounds(switched, marker, 'U2', 'continued_module_review', 1), 10)
        self.assertEqual(_used_review_rounds({**switched, 'head': d.head()}, marker, 'U2',
                                            'continued_module_review', 1), 11)
        with self.assertRaisesRegex(ValueError, 'budget is exhausted'):
            adoption.evidence_switch_stage({'marker': {'active': {**active, 'fix_report': None}}}, ['U2'], {}, 10)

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
