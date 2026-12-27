"""Local, read-only evidence and durable decision tests with disposable real Git state."""
from concurrent.futures import ThreadPoolExecutor
import tempfile
import hashlib
from threading import Event
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_execute_plan as fixture

d = fixture.d


class AcceptanceContextTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp

    def report(self, **changes):
        return dict(coverage_complete=True, summary='review', blockers=[], findings=[],
                    missing_tasks=[], decisions=[], prerequisites=[], skills=[]) | changes

    def decide(self, ctx, *names):
        return d.accept_plan(ctx['token'], 'I accept this risk', *(names or ('direct-human', 'direct-human')))

    def test_startup_accept_requires_explicit_intent(self):
        from acceptance_cli import approval
        self.assertIsNone(approval([]))
        for args in (['--accept-plan'], ['--reason', 'ok'], ['--accept-plan', '--reason', ' '],
                     ['--accept-plan', '--reason', 'yes', '--executed-by', 'agent']):
            with self.subTest(args=args), self.assertRaises(ValueError):
                approval(args)
        self.assertEqual(d.plan_route(), 'review')

    def test_startup_accept_bound_to_one_run_and_request(self):
        from acceptance_cli import approval
        request = approval(['--accept-plan', '--reason', 'Reviewed offline'])
        token = d.request_startup(self.plan, self.sha, request)
        with patch.dict(os.environ, INPUTS_STARTUP='wrong'):
            with self.assertRaisesRegex(ValueError, 'does not match'):
                d.init()
            self.assertFalse(d.has_acceptance())
        with patch.dict(os.environ, INPUTS_STARTUP=token), tempfile.TemporaryDirectory() as other:
            d.init()
            os.environ['ARTIFACTS_DIR'] = other
            with self.assertRaisesRegex(ValueError, 'different run'):
                d.init()
            self.assertFalse(d.has_acceptance())

    def test_startup_accept_zero_rounds(self):
        from acceptance_cli import approval
        with patch.dict(os.environ):
            request = approval(['--accept-plan', '--reason', 'Reviewed offline'])
            os.environ['INPUTS_STARTUP'] = d.request_startup(self.plan, self.sha, request)
            d.init()
            d.init()
            self.assertFalse(d.file_for('plan-round').exists())
            self.assertEqual(d.load('acceptance')['execution'], 'direct-human')
            # V2R31-1: read-only stage_status / pending_pre_partition_publication / acceptance_context MUST succeed
            # without INPUTS_STARTUP (operator shell contract), while wrong INPUTS_STARTUP or missing/mismatched
            # private git-dir startup records fail closed!
            import review_commits as rc
            import stage_blockers as sb
            import stage_diagnostics as sd
            saved_startup_env = os.environ.pop('INPUTS_STARTUP')
            try:
                self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_route')
                st_su = sd.stage_status(d)
                self.assertEqual(st_su['first_unverified_step'], 'review_plan.plan_route')
                self.assertTrue(st_su['fix_recovery']['pending_commit_replay'])
                # Wrong INPUTS_STARTUP env var -> fail closed!
                with patch.dict(os.environ, {'INPUTS_STARTUP': '0' * 64}):
                    self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
                # Missing/tampered private git-dir startup claim -> fail closed!
                gitdir = Path(d.git('rev-parse', '--absolute-git-dir'))
                claim = gitdir / 'execute-plan-startup-run.json'
                saved_claim = claim.read_bytes()
                claim.write_bytes(b'{"different":"run"}')
                try:
                    self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
                finally:
                    claim.write_bytes(saved_claim)
                sf = gitdir / 'execute-plan-startup.json'
                saved_sf = sf.read_bytes()
                # V2R32-8 (T-V2R32-3): _valid_startup_token digest, plan, and rev binding predicates when INPUTS_STARTUP unset!
                import plan_acceptance as pa
                self.assertTrue(pa._valid_startup_token(d, saved_startup_env, self.plan, self.sha))
                self.assertFalse(pa._valid_startup_token(d, '0' * 64, self.plan, self.sha))
                self.assertFalse(pa._valid_startup_token(d, saved_startup_env, Path('docs/plans/other.md'), self.sha))
                self.assertFalse(pa._valid_startup_token(d, saved_startup_env, self.plan, '0' * 40))
                sf.unlink()
                try:
                    self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'unknown_state')
                finally:
                    sf.write_bytes(saved_sf)
                self.assertEqual(rc.pending_pre_partition_publication(d, sb.observe_git_state(d))[0], 'review_plan.plan_route')
            finally:
                os.environ['INPUTS_STARTUP'] = saved_startup_env
            self.plan.write_text('changed after intake')
            with self.assertRaises(ValueError):
                d.plan_route()
            d.git('restore', str(self.plan))
            self.assertEqual(d.plan_route(), 'accepted_by_human')
            self.assertEqual(d.plan_loop_result(), 'accepted_by_human')
            journal = self.plan.with_name(self.plan.stem + '-review.md')
            self.assertIn('Review skills: none reported', journal.read_text().splitlines())
            self.assertEqual(d.sizing_base(), d.head())
            self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)

    def test_startup_accept_refuses_changed_plan(self):
        from acceptance_cli import approval
        with patch.dict(os.environ):
            request = approval(['--accept-plan', '--reason', 'Reviewed offline'])
            self.plan.write_text('different draft')
            with self.assertRaises(ValueError):
                d.request_startup(self.plan, self.sha, request)
            self.assertFalse(d.file_for('acceptance').exists())

    def test_unknown_coverage_exact_bytes_idempotence_and_staleness(self):
        d.begin('plan')
        self.plan.write_bytes(b'new draft\n')
        before = {p: p.read_bytes() for p in self.out.iterdir()}
        ctx = d.acceptance_context()
        self.assertEqual(json.loads(json.dumps(ctx)), ctx)
        self.assertEqual(ctx['raw_sha256'], hashlib.sha256(self.plan.read_bytes()).hexdigest())
        self.assertIsNone(ctx['review']['report'])
        self.assertIn('+new draft', ctx['diff'])
        self.assertEqual(before, {p: p.read_bytes() for p in self.out.iterdir()})
        self.plan.write_bytes(b'new draft')
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.decide(ctx)
        self.assertFalse(d.file_for('acceptance').exists())
        ctx = d.acceptance_context()
        record = self.decide(ctx, 'Human', 'Assistant')
        self.assertEqual(record, d.load('acceptance'))
        self.assertEqual(record['execution'], 'on-behalf')
        self.assertEqual(record['context'], ctx)
        self.assertEqual(record, self.decide(ctx, 'Human', 'Assistant'))
        with self.assertRaisesRegex(ValueError, 'different acceptance'):
            self.decide(ctx)

    def test_incomplete_snapshot_and_new_answers_not_incidental_edits(self):
        sha = d.begin('plan')
        report = self.report(coverage_complete=False, missing_tasks=['reviewer offline'], decisions=['Which color?'])
        self.plan.write_text('Draft\nDecision: Which color? => Blue\n')
        old = self.plan.read_bytes()
        with self.assertRaisesRegex(ValueError, 'recovery:'):
            d.review_receipt('plan', sha, report)
        self.plan.write_bytes(old + b'unrelated clarification\n')
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['snapshot']['raw_sha256'], hashlib.sha256(old).hexdigest())
        self.assertEqual(ctx['artifacts']['recovery']['report'], report)
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            self.decide(ctx)
        self.plan.write_bytes(b'Draft\n```\nDecision: Which color? => Red\n```\n')
        self.assertIsNone(d.acceptance_context()['decisions']['Which color?'])
        self.plan.write_bytes(b'Draft\nDecision: Which color? => Red\n')
        ctx = d.acceptance_context()
        self.assertEqual(ctx['decisions'], {'Which color?': 'Red'})
        self.assertEqual(self.decide(ctx)['execution'], 'direct-human')

    def test_staged_ambiguity_mode_and_hidden_paths(self):
        d.begin('plan')
        self.plan.write_text('stage one')
        ctx = d.acceptance_context()
        d.git('add', '--', str(self.plan))
        staged = d.acceptance_context()
        self.assertTrue(staged['staged'])
        self.assertNotEqual(ctx['token'], staged['token'])
        self.plan.write_text('stage two')
        with self.assertRaisesRegex(ValueError, 'staged plan differs'):
            d.acceptance_context()
        self.plan.write_text('stage one')
        d.git('config', 'core.filemode', 'false')
        self.plan.chmod(0o755)
        self.assertNotEqual(d.acceptance_context()['token'], staged['token'])
        d.git('update-index', '--assume-unchanged', d.CE_CONFIG)
        Path(d.CE_CONFIG).write_text('hidden unrelated change')
        with self.assertRaisesRegex(ValueError, 'hidden or conflicted'):
            d.acceptance_context()

    def test_acceptance_denies_changed_head_branch_or_index(self):
        sha = d.begin('plan')
        self.plan.write_text('new draft')
        ctx = d.acceptance_context()
        d.git('add', '--', str(self.plan))
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.decide(ctx)
        staged = d.acceptance_context()
        d.git('switch', '-qc', 'not-the-run')
        with self.assertRaises(ValueError):
            self.decide(staged)
        d.git('switch', '-q', d.branch(self.plan, sha))
        d.git('commit', '-qm', 'unexpected commit')
        with self.assertRaises(ValueError):
            self.decide(staged)
        self.assertFalse(d.file_for('acceptance').exists())

    def test_acceptance_denies_environment_failure(self):
        sha = d.begin('plan')
        report = self.report(coverage_complete=False, prerequisites=['restore authentication'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, report)
        ctx = d.acceptance_context()
        with self.assertRaisesRegex(ValueError, 'prerequisites'):
            self.decide(ctx)
        self.assertFalse(d.file_for('acceptance').exists())

    def test_eligibility_local_scope_and_pending_artifacts(self):
        with self.assertRaisesRegex(ValueError, 'no active'):
            d.acceptance_context()
        d.begin('plan')
        for k in ('code-commit', 'partition', 'acceptance-commit'):
            d.store(k, {})
            with self.assertRaisesRegex(ValueError, 'no longer active'):
                d.acceptance_context()
            d.file_for(k).unlink()
        d.store('plan-commit', {'result': 'again', 'parent': self.sha, 'prepare': {}})
        with self.assertRaisesRegex(ValueError, 'inspect commit outcome'):
            d.acceptance_context()
        d.file_for('plan-commit').unlink()
        Path('unrelated').touch()
        with self.assertRaisesRegex(ValueError, 'outside the plan'):
            d.acceptance_context()
        Path('unrelated').unlink()
        with patch.dict(os.environ, INPUTS_PLAN='wrong'):
            with self.assertRaisesRegex(ValueError, 'original new plan review'):
                d.acceptance_context()
        d.file_for('run').unlink()
        with self.assertRaisesRegex(ValueError, 'original new plan review'):
            d.acceptance_context()

    def test_bind_raw_checkpoint_bytes_and_check_clean_filters(self):
        d.begin('plan')
        ctx = d.acceptance_context()
        with d.file_for('plan-start').open('ab') as f:
            f.write(b'\n')
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.decide(ctx)
        self.assertNotEqual(ctx['artifact_sha256'], d.acceptance_context()['artifact_sha256'])
        self.plan.write_bytes(b'raw bytes\r\n')
        d.git('config', 'core.autocrlf', 'true')
        with self.assertRaisesRegex(ValueError, 'filters would change'):
            d.acceptance_context()

    def test_complete_findings_without_fixes_and_malformed_receipt(self):
        sha = d.begin('plan')
        report = self.report(findings=['Naming risk'])
        with self.assertRaisesRegex(ValueError, 'outstanding plan findings'):
            d.review_receipt('plan', sha, report)
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['report'], report)
        record = d.load('recovery')
        d.store('recovery', record | {'report': report | {'findings': 123}})
        with self.assertRaisesRegex(ValueError, 'malformed'):
            d.acceptance_context()
        d.store('recovery', record | {'reason': 'mismatched replacement'})
        with self.assertRaisesRegex(ValueError, 'not a semantic'):
            d.acceptance_context()

    def test_acceptance_regression_interrupted_draft(self):
        d.begin('plan')
        self.plan.write_text('draft left by disconnected reviewer')
        with self.assertRaisesRegex(ValueError, 'interrupted draft'):
            d.begin('plan')
        record = d.load('recovery')
        ctx = d.acceptance_context()
        self.assertIsNone(ctx['review']['report'])
        self.assertIn('unknown', ctx['review']['origin'])
        d.store('recovery', record | {'reason': 'unrelated error'})
        with self.assertRaises(ValueError):
            d.acceptance_context()
        d.store('recovery', record)
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_acceptance_regression_new_attempt(self):
        d.begin('plan')
        first = {'attempt': 'first', 'error': 'timeout'}
        second = first | {'attempt': 'retry'}
        ctx = d.acceptance_context(first)
        with self.assertRaisesRegex(ValueError, 'context changed'):
            d.accept_plan(ctx['token'], 'accept', 'owner', 'agent', failure=second)
        accepted = d.accept_plan(ctx['token'], 'accept', 'owner', 'agent', failure=first)
        self.assertEqual(accepted['context']['failure'], first)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_acceptance_regression_late_and_stale_replacements(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        token = d.recovery_context()
        d.supply_review(token, self.report())
        ctx = d.acceptance_context()
        original = self.plan.read_bytes()
        self.plan.write_text('different draft')
        with self.assertRaisesRegex(ValueError, 'repeat recovery review'):
            d.acceptance_context()
        self.plan.write_bytes(original)
        self.decide(ctx)
        with self.assertRaisesRegex(ValueError, 'already accepted'):
            d.supply_review(token, self.report(summary='late'))
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_round2_same_head_retry_invalidates_inflight_authorization(self):
        d.begin('plan')
        ctx = d.acceptance_context()
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.decide(ctx)
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['choose default']))
        self.assertEqual(d.load('recovery')['report']['decisions'], ['choose default'])
        self.assertFalse(d.file_for('acceptance').exists())

    def test_round2_concurrent_retry_and_supply_cannot_cross_decision(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        token = d.recovery_context()
        ctx = d.acceptance_context()
        entered, release = Event(), Event()

        def revalidate():
            entered.set()
            self.assertTrue(release.wait(10))

        with ThreadPoolExecutor(max_workers=3) as pool:
            decision = pool.submit(d.accept_plan, ctx['token'], 'accept', 'owner', 'agent', revalidate=revalidate)
            try:
                self.assertTrue(entered.wait(5))
                supply = pool.submit(d.supply_review, token, self.report())
                retry = pool.submit(d.begin, 'plan')
            finally:
                release.set()
            decision.result(timeout=10)
            for task in (retry, supply):
                with self.assertRaisesRegex(ValueError, 'already'):
                    task.result(timeout=10)
        self.assertFalse(d.file_for('replacement').exists())
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_round2_accepted_status_has_no_new_token(self):
        d.begin('plan')
        record = self.decide(d.acceptance_status(None))
        self.assertTrue(d.acceptance_status(None)['matches'])
        self.plan.write_text('later draft')
        status = d.acceptance_status(None)
        self.assertNotIn('token', status)
        self.assertEqual(status['decision'], record)
        self.assertFalse(status['matches'])
        self.assertIn('restore', status['next_step'])

    def test_round2_interrupted_complete_receipt(self):
        sha = d.begin('plan')
        report = self.report(findings=['corrected'])
        self.plan.write_text('reviewed draft')
        d.review_receipt('plan', sha, report)
        with self.assertRaisesRegex(ValueError, 'receipt already complete'):
            d.acceptance_context()
        with self.assertRaisesRegex(ValueError, 'interrupted draft'):
            d.begin('plan')
        recovery = d.load('recovery')
        d.store('recovery', recovery | {'blob': 'changed'})
        with self.assertRaises(ValueError):
            d.acceptance_context()
        d.store('recovery', recovery)
        self.plan.write_text('later edit')
        with self.assertRaises(ValueError):
            d.acceptance_context()
        self.plan.write_text('reviewed draft')
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['report'], report)
        self.assertTrue(ctx['review']['draft_matches_receipt'])
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_semantic_replay_binding(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        self.plan.write_text('draft A')
        report = self.report(findings=['A changed'])
        d.supply_review(d.recovery_context(), report)
        d.begin('plan')
        d.review_receipt('plan', sha, report)
        self.plan.write_text('draft B')
        with self.assertRaisesRegex(ValueError, 'repeat recovery review'):
            d.begin('plan')
        d.supply_review(d.recovery_context(), self.report())
        with self.assertRaisesRegex(ValueError, 'complete receipt'):
            d.acceptance_context({'node_id': 'review_plan.plan_sha'})

    def test_superseded_supply(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        self.plan.write_text('draft A')
        report = self.report(findings=['risk A'])
        d.supply_review(d.recovery_context(), report)
        self.plan.write_text('draft B')
        d.supply_review(d.recovery_context(), self.report())
        ctx = d.acceptance_context()
        prior, = ctx['artifacts']['replacement']['history']
        self.assertEqual(prior['report'], report)
        self.assertEqual(prior['snapshot']['text'], 'draft A')
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        journal = self.plan.with_name(self.plan.stem + '-review.md')
        self.assertEqual(json.loads(journal.read_text().splitlines()[-1])['context'], ctx)

    def test_stale_staged_replay_accepts_fresh_replacement(self):
        sha = d.begin('plan')
        self.plan.write_text('reviewed draft')
        with self.assertRaisesRegex(ValueError, 'interrupted draft'):
            d.begin('plan')
        report = self.report(findings=['clarified'])
        d.supply_review(d.recovery_context(), report)
        d.begin('plan')
        d.review_receipt('plan', sha, report)
        d.git('add', '--', str(self.plan))
        with self.assertRaisesRegex(ValueError, 'repeat recovery review'):
            d.begin('plan')
        failure = {'node_id': 'review_plan.plan_sha', 'reason': 'stale replacement review'}
        with self.assertRaises(ValueError):
            d.acceptance_context(failure)
        replacement = self.report(summary='independent recheck')
        d.supply_review(d.recovery_context(), replacement)
        ctx = d.acceptance_context(failure)
        self.assertEqual(ctx['artifacts']['replacement']['report'], replacement)
        self.assertEqual(ctx['review']['report'], report)
        d.accept_plan(ctx['token'], 'accept', 'owner', 'agent', failure=failure)
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertEqual(d.sizing_base(), d.head())

    def test_replay_disconnect_requires_fresh_replacement(self):
        sha = d.begin('plan')
        self.plan.write_text('reviewed edit')
        report = self.report(findings=['clarified'])
        d.review_receipt('plan', sha, report)
        with self.assertRaisesRegex(ValueError, 'interrupted draft'):
            d.begin('plan')
        failure = {'node_id': 'review_plan.plan_review'}
        with self.assertRaises(ValueError):
            d.acceptance_context(failure)
        d.supply_review(d.recovery_context(), report)
        d.begin('plan')
        ctx = d.acceptance_context(failure)
        d.git('add', '--', str(self.plan))
        with self.assertRaisesRegex(ValueError, 'repeat recovery review'):
            d.acceptance_context(failure)
        d.git('restore', '--staged', '--', str(self.plan))
        d.accept_plan(ctx['token'], 'accept', 'owner', 'agent', failure=failure)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_receipt_diff_preserves_reverted_edit(self):
        sha = d.begin('plan')
        before = self.plan.read_bytes()
        self.plan.write_bytes(b'reviewed clarification\r\n' + before)
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        self.plan.write_bytes(before)
        ctx = d.acceptance_context()
        self.assertEqual(ctx['diff'], '')
        self.assertIn('-reviewed clarification', ctx['review']['receipt_diff'])
        self.assertFalse(ctx['review']['draft_matches_receipt'])
        recovery = d.load('recovery')
        recovery['snapshot']['text'] = 'incorrect'
        d.store('recovery', recovery)
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            d.acceptance_context()

    def test_replay_blocker_supersedes_interrupted_complete_receipt(self):
        sha = d.begin('plan')
        self.plan.write_text('clarified draft')
        original = self.report(findings=['clarified'])
        d.review_receipt('plan', sha, original)
        with self.assertRaisesRegex(ValueError, 'interrupted draft'):
            d.begin('plan')
        d.supply_review(d.recovery_context(), original)
        failure = {'node_id': 'review_plan.plan_sha'}
        self.assertEqual(d.acceptance_context(failure)['artifacts']['replacement']['report'], original)
        d.begin('plan')
        blocked = self.report(coverage_complete=False, missing_tasks=['cross-review timed out'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, blocked)
        for node in ('review_plan.plan_receipt', 'review_plan.plan_sha'):
            failure = {'node_id': node}
            ctx = d.acceptance_context(failure)
            self.assertEqual(ctx['review']['report'], blocked)
            self.assertEqual(ctx['artifacts']['plan-start']['report'], original)
        d.accept_plan(ctx['token'], 'accept', 'owner', 'agent', failure=failure)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_round3_retry_replaces_clean_receipt_before_new_failure(self):
        sha = d.begin('plan')
        d.review_receipt('plan', sha, self.report())
        self.assertEqual(d.begin('plan'), sha)
        self.assertIsNone(d.acceptance_context()['review']['report'])
        latest = self.report(coverage_complete=False, missing_tasks=['cross-review'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, latest)
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['report'], latest)
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_round3_change_during_archon_lookup_does_not_publish(self):
        d.begin('plan')
        ctx = d.acceptance_context()
        with self.assertRaisesRegex(ValueError, 'context changed'):
            d.accept_plan(ctx['token'], 'accept', 'owner', 'agent',
                          revalidate=lambda: self.plan.write_text('new draft'))
        self.assertFalse(d.file_for('acceptance').exists())
        self.decide(d.acceptance_context())

    def test_round3_replacement_inspection_preserves_index(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        d.supply_review(d.recovery_context(), self.report())
        index = Path(d.git('rev-parse', '--git-path', 'index'))
        before = index.read_bytes()
        stamp = self.plan.stat().st_mtime - 120
        os.utime(self.plan, (stamp, stamp))
        d.acceptance_status(None)
        self.assertEqual(index.read_bytes(), before)

    def test_round3_mode_only_change_does_not_match_receipt(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False))
        self.assertTrue(d.acceptance_context()['review']['draft_matches_receipt'])
        self.plan.chmod(self.plan.stat().st_mode ^ 0o100)
        self.assertFalse(d.acceptance_context()['review']['draft_matches_receipt'])

    def test_historical_decision_remains_required(self):
        sha = d.begin('plan')
        original = self.plan.read_text()
        question = 'Which default?'
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=[question]))
        answered = original + '\nDecision: Which default? => Blue\n'
        self.plan.write_text(answered)
        d.supply_review(d.recovery_context(), self.report(findings=['clarified']))
        d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False, blockers=['timeout']))
        self.plan.write_text(original)
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            self.decide(d.acceptance_context())
        self.plan.write_text(answered)
        ctx = d.acceptance_context()
        self.assertEqual(ctx['decisions'], {question: 'Blue'})
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_replay_history_survives_acceptance(self):
        sha = d.begin('plan')
        initial = self.report(coverage_complete=False, findings=['initial issue'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, initial)
        self.plan.write_text('reviewed replacement draft')
        supplied = self.report(findings=['corrected issue'])
        d.supply_review(d.recovery_context(), supplied)
        d.begin('plan')
        latest = self.report(coverage_complete=False, blockers=['new stop'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, latest)
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['report'], latest)
        previous, = ctx['artifacts']['recovery']['history']
        self.assertEqual(previous['recovery']['report'], initial)
        self.assertEqual(previous['replacement']['report'], supplied)
        self.assertEqual(previous['replacement']['snapshot']['text'], self.plan.read_text())
        self.assertFalse(d.file_for('replacement').exists())
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        log = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        for evidence in ('initial issue', 'corrected issue', 'new stop'):
            self.assertIn(evidence, log)

    def test_replayed_receipt_interrupted_twice(self):
        sha = d.begin('plan')
        self.plan.write_text('retained draft')
        with self.assertRaisesRegex(ValueError, 'interrupted draft'):
            d.begin('plan')
        supplied = self.report(findings=['clarification'])
        d.supply_review(d.recovery_context(), supplied)
        d.begin('plan')
        d.review_receipt('plan', sha, supplied)
        d.begin('plan')
        failure = {'node_id': 'review_plan.plan_review'}
        ctx = d.acceptance_context(failure)
        self.assertEqual(ctx['review']['report'], supplied)
        self.assertIsNone(ctx['artifacts']['recovery']['report'])
        d.git('add', '--', str(self.plan))
        with self.assertRaisesRegex(ValueError, 'repeat recovery review'):
            d.acceptance_context(failure)

    def test_invalid_partition_never_locks_decision(self):
        d.begin('plan')
        for text in ('### U1. A\n### u1. B', '### U1. A\n<!-- plan-modules: U2 -->'):
            self.plan.write_text(text)
            ctx = d.acceptance_context()
            with self.assertRaises(ValueError):
                self.decide(ctx)
            self.assertFalse(d.file_for('acceptance').exists())
        self.plan.write_text('### U1. A\n```\n### U1. sample\n```')
        self.decide(d.acceptance_context())

    def test_old_indent_is_not_an_answer(self):
        sha = d.begin('plan')
        self.plan.write_text('  Decision: Which color? => Blue\n')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Which color?']))
        self.plan.write_text('Decision: Which color? => Blue\n')
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            self.decide(d.acceptance_context())
        self.plan.write_text('   Decision: Which color? => Red\n')
        self.decide(d.acceptance_context())

    def test_partial_append(self):
        for i in range(10):
            d.plan_route()
            sha = d.begin('plan')
            self.plan.write_text(f'draft {i}\n')
            report = self.report(findings=['edit'])
            d.finish('plan', sha, d.review_receipt('plan', sha, report))
        parent = d.head()
        self.decide(d.acceptance_context())
        with patch.object(d, 'resume_plan_prepare', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            d.plan_route()
        path = self.plan.with_name(self.plan.stem + '-review.md')
        before = path.read_bytes()
        entry = d.load('acceptance-commit')['prepare']['entry'].encode()
        path.write_bytes(before + entry[:40] + b'!')
        with self.assertRaisesRegex(ValueError, 'pending plan journal'):
            d.plan_route()
        path.write_bytes(before + entry[:40])
        for _ in range(2):
            self.assertEqual(d.plan_route(), 'accepted_by_human')
            self.assertEqual(d.git('rev-parse', 'HEAD^'), parent)
            self.assertEqual(path.read_bytes(), before + entry)

    def test_inline_plan_directive_and_literal_comment(self):
        for intro in ('# Delivery <!-- plan-modules: U1 U2 -->',
                      '> [!IMPORTANT]\n> Release owner: keep separate.\n> <!-- plan-modules: U1 U2 -->',
                      '> ~~~html\n> <!-- plan-modules: U1,U2 -->\n> ~~~\n> <!-- plan-modules: U1 U2 -->',
                      'Use <Code /> components.\n<!-- plan-modules: U1 U2 -->',
                      '[src]: <code>\n\n<!-- plan-modules: U1 U2 -->',
                      '[examples]: <code samples/README.md>\n\n<!-- plan-modules: U1 U2 -->',
                      '[code samples](<code>)\n\n<!-- plan-modules: U1 U2 -->',
                      '# Ship `API` <!-- plan-modules: U1 U2 -->\nUpdate `services/` first.',
                      'Reject `<section>\ntext <!-- pending` at EOF.\n<!-- plan-modules: U1 U2 -->',
                      '<code>API</code> must ship first. <!-- plan-modules: U1 U2 -->',
                      '<pre>\nExample\n</pre> <!-- plan-modules: U1 U2 -->',
                      '> ~~~html\n> <!-- unfinished\n> ~~~\n\n<!-- plan-modules: U1 U2 -->',
                      'Reject `<!-- pending\napproval`.\n\n<!-- plan-modules: U1 U2 -->',
                      'Recognize \\<!-- in text.\n<!-- plan-modules: U1 U2 -->',
                      'Recognize \\\\<!-- hidden -->\n<!-- plan-modules: U1 U2 -->',
                      '<!--\nplan-modules: U1 U2\n-->',
                      '<!-- plan-modules:\n U1\n U2 -->',
                      'Recognize `<!--` in text.\n<!-- plan-modules: U1 U2 -->',
                      'Example `` `<!-- plan-modules: U1,U2 -->` ``\n<!-- plan-modules: U1 U2 -->',
                      '<!-- example --> <!-- plan-modules: U1 U2 -->'):
            with self.subTest(intro=intro):
                text = f'### U1. Parse\n{intro}\n### U2. Render\n'
                group = lambda *refs: dict(refs=list(refs), reason='unit', acceptance='runs')
                d.modules(self.plan, {'modules': [group('U1'), group('U2')]}, text=text)
                for refs in [('U1',), ('U1', 'U2')]:
                    with self.assertRaises(ValueError):
                        d.modules(self.plan, {'modules': [group(*refs)]}, text=text)

    def test_nested_list_fences(self):
        from plan_acceptance import decision_lines
        for opening in ('  - ~~~sh', '  1. ~~~sh', '  - Example:\n    ~~~sh'):
            text = ('### U1. Install\n- Check:\n' + opening + '\n    tool --version\n' +
                    ('     ' if '1.' in opening else '    ') + '~~~\n\n### U2. Migrate\nDecision: Default? => Blue\n')
            self.assertEqual(decision_lines(d, text), ['Decision: Default? => Blue'])
            proposal = lambda refs: {'modules': [dict(refs=refs, reason='test', acceptance='check')]}
            d.modules(self.plan, proposal(['U1', 'U2']), text=text)
            with self.assertRaisesRegex(ValueError, 'cover every'):
                d.modules(self.plan, proposal(['U1']), text=text)

    def test_ambiguous_question_spacing(self):
        sha = d.begin('plan')
        space, tab = 'Accept delimiter ` `?', 'Accept delimiter `\t`?'
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=[space, tab]))
        self.plan.write_text(f'Decision: {space} => Yes\n')
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            self.decide(d.acceptance_context())
        self.plan.write_text(f'Decision: {space} => Yes\nDecision: {tab} => No\n')
        ctx = d.acceptance_context()
        self.assertEqual(ctx['decisions'], {space: 'Yes', tab: 'No'})
        self.decide(ctx)

    def test_unique_question_still_requires_exact_spacing(self):
        sha = d.begin('plan')
        question = 'Treat `  ` as a column break?'
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=[question]))
        for delimiter in (' ', '\t'):
            self.plan.write_text(f'Decision: Treat `{delimiter}` as a column break? => No\n')
            with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
                self.decide(d.acceptance_context())
        self.plan.write_text(f'Decision: {question} => Yes\n')
        self.decide(d.acceptance_context())
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_escaped_multiline_question_from_cli_json(self):
        sha = d.begin('plan')
        question = '默认颜色？\n蓝色还是红色？'
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=[question]))
        output = json.dumps(d.acceptance_context()['decisions'])
        label = output.removeprefix('{').removesuffix(': null}')
        self.plan.write_text(f'Decision: {label} => 蓝色\n')
        ctx = d.acceptance_context()
        self.assertEqual(ctx['decisions'], {question: '蓝色'})
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertEqual(d.sizing_base(), d.head())

    def test_multiline_question_does_not_alias_single_line(self):
        sha = d.begin('plan')
        one, two = 'Ship now?', 'Ship\nnow?'
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=[one, two]))
        self.plan.write_text(f'Decision: {one} => No\nDecision: {json.dumps(two)} => Yes\n')
        self.assertEqual(d.acceptance_context()['decisions'], {one: 'No', two: 'Yes'})

    def test_answer_spacing(self):
        sha = d.begin('plan')
        self.plan.write_text('Decision: Delimiter? => Use ` `.\n')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Delimiter?']))
        self.plan.write_text('Decision: Delimiter? => Use `  `.\n')
        ctx = d.acceptance_context()
        self.assertEqual(ctx['decisions'], {'Delimiter?': 'Use `  `.'})
        self.decide(ctx)

    def test_answer_markup(self):
        sha = d.begin('plan')
        self.plan.write_text('Decision: Retry? => Return <code>403</code>.\n')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Retry?']))
        for answer in ('Do <code>not</code> retry.', 'Return <code>404</code>.'):
            self.plan.write_text(f'Decision: Retry? => {answer}\n')
            ctx = d.acceptance_context()
            self.assertEqual(ctx['decisions']['Retry?'], answer)
        self.decide(ctx)
        d.plan_route()
        log = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        self.assertEqual(json.loads(log.splitlines()[-1])['context']['decisions'], {'Retry?': answer})

    def test_empty_list_marker_before_fence(self):
        from plan_acceptance import decision_lines
        for marker in ('1.', '-'):
            text = f'Examples:\n\n{marker}\n    ~~~md\n   Decision: Color? => Blue\n    ~~~\n\nDecision: Color? => Red\n'
            self.assertEqual(decision_lines(d, text), ['Decision: Color? => Red'])

    def test_standalone_placeholder_before_fenced_html(self):
        text = '### U1. API\nArgument:\n<code>\n\n<!-- plan-modules: U1 U2 -->\n### U2. CLI\n```html\n<code>1234</code>\n```\n'
        self.assertEqual(d.plan_units(text), (['U1', 'U2'], ['U1 U2']))

    def test_journal_review_skills(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False, skills=['custom-review 3.4']))
        self.decide(d.acceptance_context())
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        journal = self.plan.with_name(self.plan.stem + '-review.md')
        self.assertIn('Review skills: custom-review 3.4', journal.read_text().splitlines())

    def test_markup_in_example_is_not_a_decision(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Which color?']))
        self.assertEqual(d.plan_units('<code> is the placeholder\n\n### U1. API\n')[0], ['U1'])
        sample = '<pre class="sample">\n### Example\nDecision: Which color? => Blue\n</pre>\n'
        self.plan.write_text(sample)
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            self.decide(d.acceptance_context())
        self.plan.write_text(sample + 'Decision: Which color? => Red\n')
        self.assertEqual(d.acceptance_context()['decisions']['Which color?'], 'Red')

    def test_html_examples(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Which color?']))
        for tag in ('pre', 'PRE', 'code', 'textarea', 'script', 'style'):
            sample = f'Example output: <{tag} class="example">\nDecision: Which color? => Blue\n</{tag}>\n'
            self.plan.write_text(sample)
            self.assertIsNone(d.acceptance_context()['decisions']['Which color?'])
            self.plan.write_text(sample + 'Decision: Which color? => Red\n')
            self.assertEqual(d.acceptance_context()['decisions']['Which color?'], 'Red')

    def test_commented_answer(self):
        sha = d.begin('plan')
        sample = '<!-- Example only:\nDecision: Which color? => Blue\n-->\n'
        self.plan.write_text(sample)
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Which color?']))
        self.plan.write_text(sample.replace('Blue', 'Red'))
        with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
            self.decide(d.acceptance_context())
        self.plan.write_text('Decision: Which color? => Blue\n')
        self.decide(d.acceptance_context())

    def test_list_example_is_not_an_answer(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(decisions=['Which color?']))
        for marker in ('-', '1.', '+'):
            sample = f'{marker} ```md\n   Decision: Which color? => Blue\n   ```\n\n'
            self.plan.write_text(sample)
            with self.assertRaisesRegex(ValueError, 'unresolved decisions'):
                self.decide(d.acceptance_context())
            self.plan.write_text(sample + 'Decision: Which color? => Red\n')
            self.assertEqual(d.acceptance_context()['decisions'], {'Which color?': 'Red'})

    def test_diff_boundary(self):
        from plan_acceptance import draft_diff
        for old in ('A+B', 'A+B\n'):
            for new in ('C', 'C\n'):
                diff = draft_diff(old, new, 'old', 'new')
                self.assertIn('-A+B\n', diff)
                self.assertIn('+C\n', diff)
                self.assertEqual(diff.count('No newline at end of file'), 2 - (old + new).count('\n'))

    def test_mixed_journal(self):
        journal = self.plan.with_name(self.plan.stem + '-review.md')
        Path('.git/info/attributes').write_text(f'{journal} text eol=crlf\n')
        for i in range(2):
            d.plan_route()
            sha = d.begin('plan')
            self.plan.write_text(f'edit {i}\n')
            d.finish('plan', sha, d.review_receipt('plan', sha, self.report(findings=['edit'])))
            if not i:
                journal.write_bytes(journal.read_bytes().replace(b'\n', b'\r\n'))
        d.plan_route()
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, self.report(missing_tasks=['timeout']))
        self.decide(d.acceptance_context())
        for _ in range(2):
            self.assertEqual(d.plan_route(), 'accepted_by_human')
            self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)

    def test_unchanged_crlf_findings_can_be_accepted_after_normalization(self):
        Path('.git/info/attributes').write_text(f'{self.plan} text eol=crlf\n')
        original = self.plan.read_bytes()
        self.plan.write_bytes(original.replace(b'\n', b'\r\n'))
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'outstanding plan findings'):
            d.review_receipt('plan', sha, self.report(findings=['unresolved']))
        with self.assertRaisesRegex(ValueError, 'filters would change'):
            d.acceptance_context()
        self.plan.write_bytes(original)
        ctx = d.acceptance_context()
        self.assertFalse(ctx['review']['draft_matches_receipt'])
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_normalized_final_receipt(self):
        d.git('config', 'core.autocrlf', 'input')
        for i in range(10):
            d.plan_route()
            sha = d.begin('plan')
            self.plan.write_bytes(f'edit {i}\r\n'.encode())
            report = self.report(findings=['edit'])
            d.finish('plan', sha, d.review_receipt('plan', sha, report))
        self.plan.write_bytes(b'edit 9\n')
        ctx = d.acceptance_context()
        self.assertFalse(ctx['review']['draft_matches_receipt'])
        self.assertIn('-edit 9\r\n', ctx['review']['receipt_diff'])
        self.decide(ctx)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_exhausted_commit_has_journal_and_last_receipt(self):
        for i in range(10):
            self.assertEqual(d.plan_route(), 'review')
            sha = d.begin('plan')
            self.plan.write_text(f'reviewed edit {i}\n')
            report = self.report(findings=[f'finding {i}'])
            d.finish('plan', sha, d.review_receipt('plan', sha, report))
            if i < 9:
                with self.assertRaisesRegex(ValueError, 'not an exhausted'):
                    d.acceptance_context()
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['reviewed_sha'], sha)
        self.assertEqual(ctx['head'], d.head())
        self.assertIn('finding 9', ctx['review']['journal'])
        self.assertEqual(ctx['review']['report'], report)
        self.assertEqual(self.decide(ctx)['context'], ctx)
