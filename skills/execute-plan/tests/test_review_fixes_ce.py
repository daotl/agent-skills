import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from review_fixtures import CETempDirFixtureMixin, d, rtp  # noqa: E402
from fixture_env import fixture_fix_receipt  # noqa: E402


class ReviewFixesCETest(CETempDirFixtureMixin, unittest.TestCase):
    def _partial_ce_result(self, binding, *siblings, acpx_exit=1):
        import json
        recovery = d.recovery_context()
        roles = ['correctness', 'security', *siblings]
        report = self._report(coverage_complete=False, findings=['#1 feature.txt:5: incorrect result'],
                              missing_tasks=['external_peer'], artifact_failure=None,
                              external_review=dict(status='failed', usable_receipt=False, message_chunks=0,
                                                   failure_class='preflight_unavailable', acp_outcome='not-sent', acpx_exit=acpx_exit,
                                                   failure_reason='transport unavailable before egress'),
                              local_evidence=dict(recovery_token=recovery, required_roles=roles,
                                                  completed_roles=roles, validated=True, severities=['P1']))
        attempt = dict(run_id=d.load('run')['run_id'], round=1, limit=10)
        review = Path(binding['run_dir']) / 'review.json'
        finding = {'#': 1, 'title': 'incorrect result', 'file': 'feature.txt', 'line': 5, 'severity': 'P1',
                   'confidence': 75, 'requires_verification': True, 'reviewers': ['correctness', 'fast-pass'],
                   'independent_reviewers': ['correctness'], 'first_evidence': 'feature.txt:5 -- return 0',
                   'why_it_matters': 'Wrong result', 'evidence': ['feature.txt:5 -- return 0'],
                   'owner': 'downstream-resolver', 'autofix_class': 'manual', 'pre_existing': False}
        meta = d.load('review-patch')
        evidence = dict(report['external_review'], status='preflight_failed', prompt_sent=False,
                        failure_class='transport_preflight', reviewed_head=meta['reviewed_head'], findings_count=None,
                        patch_mode='caller_patch', patch_sha256=meta['patch_sha256'], caller_scope=meta.get('scope_token'))
        scope = dict(head_sha=meta['reviewed_head'], base=meta['base'])
        review.write_text(json.dumps(dict(status='complete', scope=scope, findings=[finding], reviewers=roles,
                                          run_id=review.parent.name, artifact_path=str(review.parent.resolve()),
                                          coverage={'depth': 'full'}, actionable_findings=[finding],
                                          peer=dict(outcome='failed', evidence=evidence))))
        report['ce_sha256'] = d.rf.digest(review.read_bytes())
        raw = json.dumps(report)
        return attempt, raw

    def test_partial_fix_fresh_ce_uses_new_binding_and_preserves_failed_stop(self):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        with self.assertRaisesRegex(ValueError, 'artifact_incomplete'):
            d.review_receipt('code', sha, dict(status='failed', reason='artifact_incomplete'))
        original = d.load('recovery')
        d.fresh_review_artifacts(d.recovery_context())
        rec = d.load('recovery')
        self.assertEqual(rec['history'][0]['recovery'], original)
        attempt, null_exit = self._partial_ce_result(rec['fresh_ce_run'], acpx_exit=None)
        self.assertIn('token', d.rf.context(d, attempt, null_exit))
        attempt, raw = self._partial_ce_result(rec['fresh_ce_run'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(d.rf.replay(d)['missing_tasks'], ['external_peer'])

    def test_partial_fix_requires_human_decisions_before_authorization(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        decision = merged['findings'][0] | {'#': 2, 'owner': 'human', 'title': 'Choose retention period'}
        for classification in ('manual', 'gated_auto'):
            decision['autofix_class'] = classification
            review.write_text(json.dumps(dict(merged, findings=[*merged['findings'], decision])))
            report = dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes()))
            with self.subTest(classification=classification), self.assertRaisesRegex(ValueError, 'human decision'):
                d.rf.context(d, attempt, json.dumps(report))

    def test_partial_fix_resumed_before_edits_finishes_once(self):
        sha, _ = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(sha, dict(complete=False, evidence='environment unavailable', behavior_change=False,
                                  verification_evidence=[], blocker=None))
        d.sd.prepare_stage_resume(d, resume_from='fix', note='restored')
        checkpoint = d.load('stage-resume')
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        d.rf.start(d, token)
        Path('feature.txt').write_text('fixed\n')
        fix = fixture_fix_receipt(d, d.rf.capture(d, token) + ' verification')
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(fix, evidence='wrong digest'))
        self.assertEqual(d.load('stage-resume'), checkpoint)
        d.store('stage-resume', dict(checkpoint, module='other'))
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            d.check_fix(sha, fix)
        self.assertEqual(d.load('stage-resume')['module'], 'other')
        d.store('stage-resume', checkpoint)
        evidence = d.check_fix(sha, fix)
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertEqual(d.finish('code', sha, receipt, evidence), 'again')
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertFalse(d.file_for('clean').exists())

    def test_sealed_ce_resumes_staged_rename_before_commit_intent(self):
        sha, _ = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        d.rf.start(d, token)
        Path('feature.txt').rename('renamed.txt')
        evidence = d.check_fix(sha, fixture_fix_receipt(d, d.rf.capture(d, token) + ' checked'))
        with patch.object(d.rc, 'build_append_prep', side_effect=InterruptedError('interrupted')):
            with self.assertRaisesRegex(ValueError, 'interrupted'):
                d.finish('code', sha, receipt, evidence)
        self.assertEqual(d.git('write-tree'), d.load(d.rf.active(d) + '-output')['tree'])
        self.assertEqual(d.code_route(), 'again')
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertEqual(d.git('show', 'HEAD:renamed.txt'), 'implemented')
        self.assertFalse(d.file_for('clean').exists())

    def test_sealed_ce_verification_failure_explains_unchanged_retry(self):
        sha, _ = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        d.rf.start(d, token)
        Path('feature.txt').write_text('fixed\n')
        evidence = d.check_fix(sha, fixture_fix_receipt(d, d.rf.capture(d, token) + ' checked'))
        failure = subprocess.CalledProcessError(1, ['check'])
        with patch.object(d, 'verify', side_effect=failure), self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', sha, receipt, evidence)
        guidance = d.sd.stage_status(d)['active_blocker']['unblock_condition']
        self.assertIn('HEAD and sealed edits unchanged', guidance)
        self.assertIn('resume-stage', guidance)
        self.assertIn('full replacement review', guidance)
        self.assertNotIn('clean commit', guidance)
        self.assertEqual(d.sd.prepare_stage_resume(d)['resume_from'], 'modules.fix_code')
        self.assertEqual(d.code_route(), 'again')

    def test_partial_fix_requires_bound_ce_identity(self):
        import json
        _, token = self._stopped_ce()
        old = Path(d.load('recovery')['ce_artifacts']['run_dir'])
        d.fresh_review_artifacts(token)
        binding = d.load('recovery')['fresh_ce_run']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        for field, stale in [('run_id', old.name), ('artifact_path', str(old.resolve()))]:
            for value in (None, stale):
                bad = merged.copy()
                if value is None:
                    del bad[field]
                else:
                    bad[field] = value
                review.write_text(json.dumps(bad))
                report = dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes()))
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'CE run'):
                    d.rf.context(d, attempt, json.dumps(report))
        action = merged['actionable_findings'][0]
        merged['findings'].extend([action | {'#': 2, 'owner': 'human', 'autofix_class': 'advisory'},
                                   action | {'#': 3, 'owner': 'human', 'pre_existing': True}])
        review.write_text(json.dumps(merged))
        raw = json.dumps(dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes())))
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        shutil.rmtree(review.parent)
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        self.assertEqual(receipt['_ce_actionable_findings'], merged['actionable_findings'])
        self.assertEqual(receipt['findings'], json.loads(raw)['findings'])

    def test_partial_fix_requires_valid_merged_finding_metadata(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        report = json.loads(raw)
        details = d.rf.validate(d, report, d.recovery_context())
        meta = d.load('review-patch')
        finding = merged['findings'][0]
        for field, values in [('confidence', [0, 25, 50, 80, 75.0]), ('requires_verification', [1, 'true']),
                              ('reviewers', [[], ['unknown'], [''], 'correctness']),
                              ('independent_reviewers', [['security'], 'correctness']), ('first_evidence', [''])]:
            for value in [None, *values]:
                bad = finding.copy()
                if value is None:
                    del bad[field]
                else:
                    bad[field] = value
                changed = dict(merged, findings=[bad], actionable_findings=[bad])
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    d.rf.validate_ce(changed, details, ['P1'], meta, binding)
        merged['actionable_findings'][0]['requires_verification'] = 1
        with self.assertRaises(ValueError):
            d.rf.validate_ce(merged, details, ['P1'], meta, binding)

    def test_partial_fix_accepts_only_confirmed_p0_at_confidence_50(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        report = json.loads(raw)
        details = d.rf.validate(d, report, d.recovery_context())
        meta = d.load('review-patch')
        finding = dict(merged['findings'][0], severity='P0', confidence=50)
        confirmed = dict(finding, validation_status='confirmed', validation_reason='Incidence not measured')
        # CE findings-mechanics retains sole fast-pass P0s without independent credit.
        fast = dict(confirmed, reviewers=['fast-pass'], independent_reviewers=[])
        roster = dict(confirmed, reviewers=['correctness'])
        del roster['first_evidence']
        for valid in (confirmed, fast, roster):
            with self.subTest(valid=valid):
                d.rf.validate_ce(dict(merged, findings=[valid], actionable_findings=[valid]), details, ['P0'], meta, binding)
        for bad in (finding, dict(finding, validation_status='unresolved'), dict(confirmed, severity='P1'),
                    dict(fast, confidence=75), dict(fast, first_evidence=''), dict(roster, confidence=75),
                    dict(roster, evidence=[]), dict(fast, independent_reviewers=['correctness']),
                    dict(confirmed, confidence=50.0), dict(confirmed, independent_reviewers=['fast-pass'])):
            changed = dict(merged, findings=[bad], actionable_findings=[bad])
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                d.rf.validate_ce(changed, details, [bad['severity']], meta, binding)
        del fast['first_evidence']
        review.write_text(json.dumps(dict(merged, findings=[fast], actionable_findings=[fast])))
        report['ce_sha256'] = d.rf.digest(review.read_bytes())
        report['local_evidence']['severities'] = ['P0']
        raw = json.dumps(report)
        ctx = d.rf.context(d, attempt, raw)
        self.assertEqual(ctx['counts'], {'P0': 1})
        d.rf.authorize(d, attempt, raw, ctx['token'], 'fix now', 'owner', 'agent')
        self.assertEqual(d.rf.replay(d)['_ce_actionable_findings'], [fast])

    def test_partial_fix_rechecks_live_files_after_terminal_lookup(self):
        import json
        from argparse import Namespace
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        review = Path(binding['run_dir']) / 'review.json'
        receipt = self.base / 'replacement.json'
        for change in ('replacement', 'review', 'both'):
            attempt, raw = self._partial_ce_result(binding)
            receipt.write_text(raw)
            args = Namespace(command='review-fix-context', run=attempt['run_id'], receipt=str(receipt),
                             reason='fix', authorized_by='human', executed_by='agent')
            run = (d.HOME, self.out, {'rev': self.sha}, attempt)
            with patch.object(d.rf, 'resolve', return_value=run):
                args.context = d.rf.pinned(d, args)['token']
            args.command = 'authorize-review-fixes'

            def resolve(_):
                yield run
                if change == 'replacement':
                    receipt.write_text(json.dumps(dict(json.loads(raw), decisions=['Confirm behavior'])))
                else:
                    merged = json.loads(review.read_text())
                    merged['coverage']['failed_reviewers'] = [{'reviewer': 'security', 'reason': 'timeout'}]
                    review.write_text(json.dumps(merged))
                    if change == 'both':
                        receipt.write_text(json.dumps(dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes()))))
                yield run

            with self.subTest(change=change), patch.object(d.rf, 'resolve', side_effect=resolve(args.run)):
                with self.assertRaises(ValueError):
                    d.rf.pinned(d, args)
                self.assertFalse(d.rf.active(d))

    def test_full_review_superseding_blocked_fixer_resumes_review(self):
        self._resume_blocked_fixer_with_review(fresh=False)

    def test_fresh_ce_superseding_blocked_fixer_resumes_review(self):
        self._resume_blocked_fixer_with_review(fresh=True)

    def _resume_blocked_fixer_with_review(self, *, fresh):
        sha, recovery = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        d.rf.start(d, token)
        with self.assertRaisesRegex(ValueError, 'unknown_state'):
            d.check_fix(sha, dict(complete=False, evidence='no edits', blocker=None))
        if fresh:
            d.fresh_review_artifacts(recovery)
            recovery = d.recovery_context()
            with self.assertRaisesRegex(ValueError, 'blocked review'):
                d.sd.prepare_stage_resume(d, resume_from='review')
            self.assertTrue(d.file_for('stage-blocker').exists())
        self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'modules.fix_code')
        d.supply_review(recovery, self._report())
        self.assertFalse(d.file_for('fix-receipt').exists())
        with self.assertRaisesRegex(ValueError, 'pending scene inspection'):
            d.implementation_route()
        self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'modules.review_code')
        self.assertEqual(d.sd.prepare_stage_resume(d)['resume_from'], 'modules.review_code')
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.code_route(), 'review')

    def test_partial_fix_rechecks_terminal_attempt_before_publication(self):
        from argparse import Namespace
        self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        attempt.update(node='modules.review_code.code_receipt', completed_at='2026-12-21T15:58:00Z')
        receipt = self.base / 'replacement.json'
        receipt.write_text(raw)
        args = Namespace(command='review-fix-context', run=attempt['run_id'], receipt=str(receipt),
                         reason='fix', authorized_by='human', executed_by='agent')
        run = (d.HOME, self.out, {'rev': self.sha})
        current = attempt
        with patch.object(d.rf, 'resolve', side_effect=lambda _: (*run, current)):
            args.context = d.rf.pinned(d, args)['token']
            args.command = 'authorize-review-fixes'
            original = d.rf.context

            def retried(*a, **kwargs):
                nonlocal current
                result = original(*a, **kwargs)
                current = dict(attempt, node='modules.implementation_route', completed_at='2026-12-21T15:59:00Z')
                return result

            with patch.object(d.rf, 'context', side_effect=retried), self.assertRaisesRegex(ValueError, 'stale'):
                d.rf.pinned(d, args)
            self.assertFalse(d.rf.active(d))
            args.command = 'review-fix-context'
            args.context = d.rf.pinned(d, args)['token']
            args.command = 'authorize-review-fixes'
            self.assertEqual(d.rf.pinned(d, args), d.rf.STATUS)

    def test_missing_replacement_retry_serializes_with_authorization(self):
        sha, _ = self._stopped_ce()
        original = d.recovered_report

        def check_locked(**kwargs):
            with self.assertRaises(BlockingIOError):
                with d.exclusive_file_lock(d.file_for('run'), lock_at_eof=True, blocking=False):
                    self.fail('retry did not hold the review writer lock')
            return original(**kwargs)

        with patch.object(d, 'recovered_report', side_effect=check_locked):
            for retry in (d.implementation_route, lambda: d.begin('code'), lambda: d.review_receipt('code', sha, {})):
                with self.subTest(retry=retry), self.assertRaisesRegex(ValueError, 'blocked review'):
                    retry()

    def test_partial_fix_retains_completed_sibling(self):
        import json
        original = dict(role='testing', provider='openai', model='gpt-5', effort='high')
        self._stopped_ce(role_routes=[original, dict(role='external_peer')])
        binding = d.load('recovery')['ce_artifacts']
        for fresh in (False, True):
            if fresh:
                d.fresh_review_artifacts(d.recovery_context())
                binding = d.load('recovery')['fresh_ce_run']
            attempt, raw = self._partial_ce_result(binding)
            with self.subTest(fresh=fresh), self.assertRaisesRegex(ValueError, 'recorded reviewers'):
                d.rf.context(d, attempt, raw)
            attempt, raw = self._partial_ce_result(binding, 'testing')
            self.assertTrue(d.rf.context(d, attempt, raw)['eligible'])
            for reused in ((False,) if fresh else (True, False, None)):
                route = dict(original, reused=reused)
                report = json.loads(raw) | {'role_routes': [route]}
                self.assertTrue(d.rf.context(d, attempt, json.dumps(report))['eligible'])
                for change in (dict(provider='anthropic'), dict(model='claude-opus-4'), dict(effort='low')):
                    changed = json.dumps(report | {'role_routes': [route | change]})
                    with self.subTest(fresh=fresh, reused=reused, change=change):
                        if fresh:
                            self.assertTrue(d.rf.context(d, attempt, changed)['eligible'])
                        else:
                            with self.assertRaisesRegex(ValueError, 'reused reviewer'):
                                d.rf.context(d, attempt, changed)

    def test_partial_fix_rejects_ambiguous_ce_transport(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        peer = merged['peer']
        for delta in (dict(failure_class='model_refused'), dict(failure_class='transport_error'),
                      dict(prompt_sent=True), dict(status='sent_no_usable_reply'), dict(reviewed_head=None),
                      dict(acpx_exit=5), dict(acp_outcome='refusal')):
            report = json.loads(raw)
            for field in ('acpx_exit', 'acp_outcome'):
                if field in delta:
                    report['external_review'][field] = delta[field]
            review.write_text(json.dumps(dict(merged, peer=dict(peer, evidence=peer['evidence'] | delta))))
            report['ce_sha256'] = d.rf.digest(review.read_bytes())
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                d.rf.context(d, attempt, json.dumps(report))

    def test_partial_fix_stalled_ce_can_request_full_review(self):
        sha, recovery = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        with self.assertRaises(ValueError):
            d.rf.context(d, attempt, raw + '\n')
        self.assertEqual(d.code_route(), 'fix')
        d.rf.start(d, token)
        self.assertIn('Fresh review', d.fresh_review_artifacts(recovery))
        self.assertFalse(d.rf.active(d))
        self.assertFalse(d.file_for('fix-receipt').exists())
        d.supply_review(d.recovery_context(), self._report())
        self.assertEqual(d.review_action(sha, d.review_receipt('code', sha, self._report())), 'clean')

    def test_partial_fix_accepts_prelaunch_ce_transport_preflight_with_null_chunks(self):
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding, acpx_exit=None)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        merged['peer']['evidence'].update(message_chunks=None, acp_outcome=None, acpx_exit=None,
                                          failure_reason='no different-provider peer reachable')
        review.write_text(json.dumps(merged))
        report = json.loads(raw)
        report['external_review'].update(message_chunks=None, acp_outcome=None, acpx_exit=None,
                                         failure_reason='no different-provider peer reachable')
        report['ce_sha256'] = d.rf.digest(review.read_bytes())
        ctx = d.rf.context(d, attempt, json.dumps(report))
        self.assertTrue(ctx['eligible'])
        self.assertIn('token', ctx)
        for reason in ('CROSS_MODEL_MAX_PEERS=0 disables cross-model pass',
                       'host-vetted review constraints missing', 'large diff requires a compact orchestrator review map'):
            merged['peer']['evidence']['failure_reason'] = reason
            report['external_review']['failure_reason'] = reason
            review.write_text(json.dumps(merged))
            report['ce_sha256'] = d.rf.digest(review.read_bytes())
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, 'unsupported CE preflight'):
                d.rf.context(d, attempt, json.dumps(report))
