import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from review_fixtures import ExecutePlanFixtureMixin, d  # noqa: E402
from fixture_env import fixture_fix_receipt  # noqa: E402


class ReviewFixesTest(ExecutePlanFixtureMixin, unittest.TestCase):
    def partial_review(self):
        path, sha = self.start_review()
        scope = d.load('scope')
        d.store('run', dict(run_id='fixture', rev=self.sha))
        d.store('verified', [scope['scope'], scope['base'], sha])
        d.store('verification', dict(scope=scope['scope'], base=scope['base'], sha=sha, driver=['git diff --check']))
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(coverage_complete=False, missing_tasks=['local'],
                artifact_failure=dict(status='failed', reason='artifact_incomplete missing_reviewers=local')))
        report = self.report(coverage_complete=False, findings=[f'feature: fix issue {i}' for i in range(4)],
                             blockers=[], missing_tasks=['external_peer'], prerequisites=['external_peer.preflight'],
                             decisions=[], artifact_failure=None,
                             external_review=dict(status='failed', usable_receipt=False, failure_class='transport_unavailable',
                                                  failure_reason='host serving family unattested (pi)', message_chunks=0),
                             local_evidence=dict(recovery_token=d.recovery_context(), required_roles=['local'],
                                                 completed_roles=['local'], validated=True, severities=['P0','P1','P1','P2']))
        return path, sha, report

    def test_retry_preserves_delivery_classes_and_binds_ce_result(self):
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        rec = d.load('recovery')
        rec['ce_artifacts'] = binding = dict(run_dir=str(self.out), scope_id='fixture')
        rec['report'].update(summary='local/U1,U2: malformed JSON', blockers=['artifact_incomplete'])
        d.store('recovery', rec)
        self.enterContext(patch.object(d, 'stage_adapter', return_value='ce-code-review'))
        self.enterContext(patch.object(d.cd, 'check_binding', return_value=binding['run_dir']))
        token = d.recovery_context()
        for name in ('artifact_write_denied', 'artifact_incomplete'):
            wire = dict(artifact_failure=dict(status='failed', reason=name + ' missing_reviewers=local'))
            for field in ('decisions', 'blockers', 'prerequisites', 'missing_tasks'):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    d.record_review_failure(token, wire | {field: ['unrelated']})
                self.assertEqual(d.recovery_context(), token)
            token = d.record_review_failure(token, wire | dict(blockers=[name], missing_tasks=['local']))
            self.assertEqual(d.load('recovery')['report']['blockers'], [name])
        self.assertEqual(d.load('recovery')['history'][0]['recovery']['report'], rec['report'])
        report['local_evidence']['recovery_token'] = token
        with self.assertRaisesRegex(ValueError, 'CE evidence'):
            d.rf.context(d, attempt, json.dumps(report))
        raw = self.out / 'review.json'
        for status in ('failed', 'degraded', 'skipped'):
            raw.write_text(json.dumps({'status': status, 'findings': report['findings']}))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, 'merged CE evidence'):
                d.rf.context(d, attempt, json.dumps(report))
        findings = [{'#': i, 'file': 'feature', 'line': i, 'title': title, 'severity': level,
                     'why_it_matters': 'Wrong result', 'evidence': [f'feature:{i} returns zero'],
                     'first_evidence': f'feature:{i} returns zero', 'reviewers': ['local'],
                     'independent_reviewers': ['local'], 'confidence': 100, 'requires_verification': False,
                     'owner': 'downstream-resolver', 'autofix_class': 'manual', 'pre_existing': False}
                    for i, (title, level) in enumerate(zip(report['findings'], report['local_evidence']['severities']), 1)]
        report['findings'] = [f"#{i} feature:{i}: {f['title']}" for i, f in enumerate(findings, 1)]
        reason = 'host serving family unattested (pi)'
        report['external_review'].update(failure_class='preflight_unavailable', message_chunks=None)
        meta = d.load('review-patch')
        evidence = dict(status='preflight_failed', prompt_sent=False, usable_receipt=False,
                        patch_mode='caller_patch', patch_sha256=meta['patch_sha256'], reviewed_head=None,
                        caller_scope=meta.get('scope_token'), provider=None, findings_count=None,
                        failure_class='scope_invalid', failure_reason=reason, message_chunks=None,
                        permission_category=None, acpx_exit=None, acp_outcome=None)
        scope = dict(base='base:' + meta['base'], head_sha=meta['reviewed_head'])
        ce = dict(status='complete', reviewers=['local'], coverage={'depth': 'full'}, findings=findings, scope=scope,
                  run_id=self.out.name, artifact_path=str(self.out.resolve()),
                  actionable_findings=findings, peer=dict(outcome='not-run', evidence=evidence))
        for delta in (dict(reviewers=['other']), dict(coverage=dict(failed_reviewers=[dict(reviewer='tests')])),
                      dict(actionable_findings=[]), dict(actionable_findings=[dict(findings[0], severity='P3'), *findings[1:]]),
                      dict(actionable_findings=[findings[0], *findings[:-1]]),
                      dict(scope=None), dict(scope=dict(scope, base=self.sha)),
                      dict(scope=dict(scope, head_sha=self.sha)),
                      *(dict(peer=dict(outcome='not-run', evidence=evidence | change)) for change in
                        (dict(prompt_sent=True), dict(patch_sha256='0' * 64),
                         dict(failure_reason=reason + ' unrelated'), dict(message_chunks=1)))):
            raw.write_text(json.dumps(ce | delta))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                d.rf.context(d, attempt, json.dumps(report))
        for field, invalid in [('why_it_matters', None), ('why_it_matters', ' '), ('evidence', None),
                               ('evidence', []), ('evidence', [' ']), ('evidence', 'text')]:
            item = findings[0].copy()
            if invalid is None:
                del item[field]
            else:
                item[field] = invalid
            items = [item, *findings[1:]]
            raw.write_text(json.dumps(dict(ce, findings=items, actionable_findings=items)))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(field=field, invalid=invalid), self.assertRaisesRegex(ValueError, 'CE finding'):
                d.rf.context(d, attempt, json.dumps(report))
        extra = findings[0] | {'#': 5}
        for item, error in [(extra, 'expected all actionable CE findings'),
                            (dict(extra, validation_status='unresolved'), 'invalid or unresolved CE finding')]:
            raw.write_text(json.dumps(dict(ce, findings=[*findings, item])))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, error):
                d.rf.context(d, attempt, json.dumps(report))
        for field, invalid in [('pre_existing', 0), ('owner', 'unknown'), ('autofix_class', 'unknown')]:
            omitted = extra.copy()
            del omitted[field]
            for item in (omitted, extra | {field: invalid}):
                raw.write_text(json.dumps(dict(ce, findings=[*findings, item])))
                report['ce_sha256'] = d.rf.digest(raw.read_bytes())
                with self.subTest(item=item), self.assertRaisesRegex(ValueError, 'CE finding classification'):
                    d.rf.context(d, attempt, json.dumps(report))
        ce['findings'] = [*findings, dict(extra, owner='human', autofix_class='advisory'),
                          extra | {'#': 6, 'owner': 'release', 'autofix_class': 'advisory'},
                          extra | {'#': 7, 'pre_existing': True}]
        merged = json.dumps(ce)
        raw.write_text(merged)
        report['ce_sha256'] = d.rf.digest(raw.read_bytes())
        receipt = json.dumps(report)
        ctx = d.rf.context(d, attempt, receipt)
        self.assertEqual(ctx['ce_sha256'], report['ce_sha256'])
        self.assertIsNone(ctx['peer']['message_chunks'])
        with self.assertRaises(ValueError):
            d.rf.context(d, attempt, json.dumps(report | dict(findings=['unrelated', *report['findings'][1:]])))
        raw.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'CE evidence'):
            d.rf.authorize(d, attempt, receipt, ctx['token'], 'fix', 'owner', 'agent')
        raw.write_text(merged)
        d.rf.authorize(d, attempt, receipt, ctx['token'], 'fix', 'owner', 'agent')
        raw.unlink()
        self.assertEqual(d.rf.replay(d)['findings'], report['findings'])

    def test_partial_fix_rejects_unknown_original_or_archived_failure(self):
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        rec = d.load('recovery')
        bad = dict(rec, report=dict(status='failed', reason='unknown_failure'))
        for stopped in (bad, dict(rec, history=[dict(recovery=bad)])):
            d.store('recovery', stopped)
            report['local_evidence']['recovery_token'] = d.recovery_context()
            with self.assertRaisesRegex(ValueError, 'unclassified original failure'):
                d.rf.context(d, attempt, json.dumps(report))
            self.assertFalse(d.rf.active(d))

    def test_partial_fix_original_peer_evidence(self):
        _, _, report = self.partial_review()
        rec = d.load('recovery')
        attempt = dict(run_id='fixture', round=1, limit=10)
        for peer in [dict(status='completed', usable_receipt=True), dict(status='not_run', usable_receipt=False),
                     *(dict(report['external_review'], status=status, **signal)
                       for status in ('failed', 'local_fallback')
                       for signal in (dict(acp_outcome='refusal'), dict(acpx_exit=5), dict(message_chunks=1)))]:
            stopped = self.report(coverage_complete=False, missing_tasks=[], prerequisites=[], external_review=peer)
            bad = dict(rec, report=stopped)
            for archived in (False, True):
                d.store('recovery', dict(rec, history=[dict(recovery=bad)]) if archived else bad)
                report['local_evidence']['recovery_token'] = d.recovery_context()
                with self.subTest(peer=peer, archived=archived), self.assertRaises(ValueError):
                    d.rf.context(d, attempt, json.dumps(report))
                self.assertFalse(d.rf.active(d))

    def test_stale_replacement_watch_tracks_recovery_progress(self):
        import run_watch as rw
        self.partial_review()
        full = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(d.recovery_context(), full)
        self.enterContext(patch.object(d, 'stage', return_value='changed review method'))
        with self.assertRaises(ValueError) as stale:
            d.recovered_report()
        error = str(stale.exception)

        def advice():
            replacement = d.load('replacement') if d.file_for('replacement').exists() else None
            return rw._failure_recovery_options(
                'fixture', 'modules.implementation_route', error, None, recovery_active=d.load('recovery'),
                stage_blocker_active=None, has_decisions=False, replacement=replacement)[0]

        self.assertIn('fresh-review-artifacts', advice())
        binding = dict(run_dir=str(self.out), scope_id='fresh')
        with patch.object(d, 'stage_adapter', return_value='ce-code-review'), \
                patch.object(d.cd, 'new_binding', return_value=binding), \
                patch.object(d.cd, 'check_binding', return_value=str(self.out)), \
                patch.object(d, '_review_stage', return_value='prompt'):
            d.fresh_review_artifacts(d.recovery_context())
            self.assertIn('record-review-failure', advice())
            token = d.record_review_failure(d.recovery_context(), dict(
                status='failed', reason='artifact_incomplete missing_reviewers=local'))
            self.assertIn('resume-review-artifacts', advice())
            d.supply_review(token, full)
            self.assertTrue(d.recovered_report()['coverage_complete'])
            self.assertIn('workflow resume', advice())
            self.assertNotIn('fresh-review-artifacts', advice())

    def test_partial_fix_repair_retires_grant(self):
        path, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        key = d.rf.active(d)
        self.assertEqual(d.code_route(), 'fix')
        d.rf.start(d, token)
        original = path.read_bytes()
        path.write_text('edits')
        d.review_patch_path().unlink()
        with self.assertRaises(ValueError):
            d.recovery_context('repair-patch')
        self.assertEqual(d.rf.active(d), key)
        path.write_bytes(original)
        d.recovery_context('repair-patch')
        self.assertFalse(d.rf.active(d))
        self.assertEqual(d.load('recovery')['retired_fix'], key)
        self.assertFalse(d.file_for('fix-receipt').exists())
        with self.assertRaises(ValueError):
            d.rf.context(d, attempt, raw)
        report['local_evidence']['recovery_token'] = d.recovery_context()
        with self.assertRaisesRegex(ValueError, 'fix-only grant retired'):
            d.rf.context(d, attempt, json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'fresh review'):
            d.begin('code')
        d.supply_review(d.recovery_context(), self.report(missing_tasks=[], decisions=[], prerequisites=[]))
        self.assertEqual(d.begin('code'), sha)

    def test_partial_fix_flow_policy(self):
        _, _, report = self.partial_review()
        cfg = self.out / 'policy.yaml'
        cfg.write_text('{require_independent_peer: true}')
        with patch.object(d.pr, 'Path', return_value=cfg), self.assertRaisesRegex(ValueError, 'policy'):
            d.rf.context(d, dict(run_id='fixture', round=1, limit=10), json.dumps(report))
        self.assertIn('stable role IDs', d._review_stage('code_review', '', ''))
        workflow = (d.WORKFLOWS / d.wc.WORKFLOW_SUBPATH).read_text()
        self.assertNotIn('name the reason in blockers', workflow)
        self.assertIn('bare reviewer IDs in missing_tasks', workflow)

    def test_partial_fix_mixed_original_stop(self):
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        rec = d.load('recovery')
        for extra in (dict(blockers=['unknown']), dict(prerequisites=['restore database']),
                      dict(external_review=dict(status='failed', usable_receipt=False, failure_class='other')),
                      dict(artifact_failure=dict(failure_class='unknown')), dict(decisions=['choose behavior'])):
            with self.subTest(extra=extra):
                d.store('recovery', dict(rec, report=dict(rec['report'], **extra)))
                report['local_evidence']['recovery_token'] = d.recovery_context()
                with self.assertRaises(ValueError):
                    d.rf.context(d, attempt, json.dumps(report))
                self.assertFalse(d.rf.active(d))

    def test_partial_fix_role_and_peer_policy(self):
        import review_fixes as rf
        _, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        meta = d.load('review-patch')
        partial = dict(kind='code', scope=meta['scope'], base=meta['base'], head=sha,
                       patch_sha256=meta['patch_sha256'])
        for extra in (dict(review_policy=dict(require_independent_peer=True)), dict(roster=['local', 'tests'])):
            d.store('partial-review', dict(partial, **extra))
            with self.assertRaises(ValueError):
                rf.context(d, attempt, json.dumps(report))
        d.file_for('partial-review').unlink()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'policy.yaml'
            cfg.write_text('"require_independent_peer": true\nstrict_independent_peer: false\n')
            with patch.object(d.pr, 'Path', return_value=cfg):
                self.assertTrue(d.pr._read_ce_peer_config()['require_independent_peer'])
        rec = d.load('recovery')
        for key in ('missing_tasks', 'history'):
            if key == 'missing_tasks':
                rec['report']['missing_tasks'] = ['tests', 'external_peer']
            else:
                rec['report']['missing_tasks'] = []
                failure = dict(failure_class='artifact_incomplete', missing_reviewers=['tests'])
                rec['history'] = [dict(recovery=dict(rec, report=dict(artifact_failure=failure)))]
            d.store('recovery', rec)
            report['local_evidence']['recovery_token'] = d.recovery_context()
            with self.assertRaises(ValueError):
                rf.context(d, attempt, json.dumps(report))

    def test_partial_fix_rejections(self):
        import review_fixes as rf
        path, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = rf.context(d, attempt, raw)['token']
        local = report['local_evidence']
        for delta in (dict(findings=[]), dict(missing_tasks=['security']), dict(coverage_complete=True),
                      dict(local_evidence=dict(local, validated=False)), dict(decisions=['product']),
                      dict(prerequisites=['external_peer.preflight', 'unknown']), dict(blockers=['other']),
                      dict(local_evidence=dict(local, completed_roles=[])), dict(artifact_failure={}),
                      dict(external_review=dict(report['external_review'], failure_class='permission_denied'))):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                rf.validate(d, dict(report, **delta), local['recovery_token'])
        def rejected():
            with self.assertRaises(ValueError):
                rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
            self.assertFalse(rf.active(d))
        attempt['run_id'] = 'wrong'
        rejected()
        attempt['run_id'] = 'fixture'
        with patch.object(d.pr, '_read_ce_peer_config', return_value=dict(require_independent_peer=True)):
            rejected()
        with patch.object(d, 'stage', return_value='different provider'):
            rejected()
        patch_file = d.review_patch_path()
        old = patch_file.read_bytes()
        patch_file.write_bytes(b'changed')
        rejected()
        patch_file.write_bytes(old)
        path.write_text('unrelated')
        rejected()
        self.assertEqual(d.head(), sha)
        self.assertFalse(d.file_for('fix-receipt').exists())

    def test_partial_fix_full_replacement_retires_grant(self):
        import review_fixes as rf
        _, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = rf.context(d, attempt, raw)['token']
        rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        key = rf.active(d)
        self.assertEqual(d.code_route(), 'fix')
        stale = d.fix_receipt()
        rf.start(d, token)
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(complete=False, evidence='no edits', blocker=None))
        blocker = d.load('stage-blocker')
        with self.assertRaises(ValueError):
            d.check_fix(sha, fixture_fix_receipt(d, 'no edits'))
        self.assertEqual(d.load('stage-blocker'), blocker)
        d.sd.prepare_stage_resume(d, resume_from='fix', note='resolved')
        full = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(d.recovery_context(), full)
        self.assertFalse(rf.active(d))
        self.assertTrue(d.file_for(key).exists())
        self.assertEqual(d.code_route(), 'review')
        with self.assertRaises(ValueError):
            d.review_action(sha, stale)
        self.assertEqual(d.review_action(sha, d.review_receipt('code', sha, full)), 'clean')

    def prepare_partial_fix_retry(self):
        import review_fixes as rf
        import subprocess
        path, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = rf.context(d, attempt, raw)['token']
        rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        recovered = d.review_receipt('code', sha, '{}')
        self.assertEqual(d.review_action(sha, recovered), 'fix')
        d.fix_receipt()
        rf.start(d, token)
        fix = json.dumps(fixture_fix_receipt(d, 'verification'))
        with self.assertRaises(ValueError):
            d.check_fix(sha, fix)
        path.write_text('fix\n')
        fix = fixture_fix_receipt(d, rf.capture(d, token) + ' verification')
        evidence = d.check_fix(sha, fix)
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, 'tests')):
            with self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', sha, recovered, evidence)
        self.assertEqual(d.head(), sha)
        self.assertTrue(rf.active(d))
        self.assertFalse(d.code_journal().exists())
        blocker = d.load('stage-blocker')
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(fix, evidence='wrong'))
        self.assertEqual(d.load('stage-blocker'), blocker)
        with self.assertRaises(ValueError):
            d.fix_receipt()
        d.sd.prepare_stage_resume(d, resume_from='fix', note='environment restored')
        return sha

    def test_partial_fix_claim_prevents_replay_and_dispatch(self):
        import provider_inspect
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        with self.assertRaisesRegex(ValueError, 'fix-only authorization'):
            provider_inspect._inspect_code_review_or_fix_stage(
                d, dict(head=d.head(), observed_git=dict(dirty=False), arts={'fix-receipt': None},
                        parent_home=d.HOME, parent_kind='original', stored_parent=None, original_limits={}),
                target_kind='module', active_scope='U1,U2', base_sha=self.sha, rounds_since_sha=self.sha,
                scope_ctx=d.load('scope'), remaining_modules=[], fix_stage='fix_code', review_stage='code_review',
                budget_exhausted_msg='', dirty_review_msg='')
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir'))
        claim = d.lr.parent_claim_path(gitdir, d.lr.SWITCH_DIR_NAME, 'fixture')
        claim.parent.mkdir(parents=True)
        claim.write_text('{}')
        for route in (d.implementation_route, d.code_route):
            with self.assertRaisesRegex(ValueError, 'provider switch'):
                route()
        claim.unlink()
        self.assertEqual(d.code_route(), 'fix')
        claim.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'provider switch'):
            d.rf.start(d, token)
        self.assertFalse(d.file_for(d.rf.active(d) + '-started').exists())

    def test_partial_fix_interrupted_journal(self):
        sha = self.prepare_partial_fix_retry()
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            d.code_route()
        journal = d.code_journal()
        data = journal.read_bytes()
        for path in (journal, Path('feature'), Path('unrelated')):
            original = path.read_bytes() if path.exists() else None
            path.write_text('other edit')
            with self.subTest(path=path), self.assertRaises(ValueError):
                d.select()
            self.assertEqual(d.head(), sha)
            self.assertEqual(path.read_text(), 'other edit')
            if original is None:
                path.unlink()
            else:
                path.write_bytes(original)
        d.select()
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'review')
        self.assertFalse(d.rf.active(d))
        self.assertEqual(journal.read_bytes(), data)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertFalse(d.file_for('clean').exists())

    def test_partial_fix_replays_its_first_journal_temp(self):
        sha = self.prepare_partial_fix_retry()
        with patch('journal_commit.os.link', side_effect=OSError('fixture stopped before journal link')), \
             self.assertRaisesRegex(ValueError, 'fixture stopped before journal link'):
            d.code_route()
        path = d.code_journal()
        prep = d.load('code-commit')['prepare']
        pending = path.with_name('.execute-plan-code-' + prep['journal_id'] + '.tmp')
        self.assertFalse(path.exists())
        self.assertTrue(pending.exists())
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertFalse(pending.exists())

    def test_partial_fix_does_not_retry_rejected_hook(self):
        sha = self.prepare_partial_fix_retry()
        hooks = self.out / 'hooks'
        hooks.mkdir()
        d.git('config', 'core.hooksPath', str(hooks))
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'git status'):
            d.code_route()
        hook.unlink()
        with self.assertRaisesRegex(ValueError, 'may have invoked a hook'):
            d.code_route()
        self.assertEqual(d.head(), sha)
        self.assertNotIn('prepare', d.load('code-commit'))

    def test_partial_fix_failed_verification(self):
        import run_watch as rw
        self.prepare_partial_fix_retry()
        node = 'modules.review_code.code_route'
        with patch.object(d, 'verify', side_effect=d.subprocess.CalledProcessError(1, 'tests')):
            with self.assertRaisesRegex(ValueError, 'diagnostics=') as stopped:
                d.code_route()
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['attempt'], 2)
        error = str(stopped.exception)
        self.assertTrue(rw.stage_blocker_applies(node, error, blocker))
        self.assertFalse(rw.stage_blocker_applies(node, 'unrelated failure', blocker))
        advice = rw._failure_recovery_options('fixture', node, error, None, recovery_active=None,
                                              stage_blocker_active=blocker, has_decisions=False)
        self.assertIn('resume-stage', advice[0])
        d.sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.code_route(), 'again')
        self.assertFalse(d.rf.active(d))

    def test_partial_fix_interrupted_retry(self):
        sha = self.prepare_partial_fix_retry()
        commit = d.commit_review

        def interrupt(*args, **kwargs):
            commit(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(d, 'commit_review', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            d.code_route()
        landed = d.head()
        self.assertNotEqual(landed, sha)
        d.select()
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.committed_code_result(), 'again')
        self.assertEqual(d.head(), landed)
        self.assertFalse(d.rf.active(d))

    def test_partial_fix_cli(self):
        import shutil
        import subprocess
        from uuid import uuid4
        from plan_acceptance import run_identity
        import review_fixes as rf

        run_id = str(uuid4())
        repo = Path.cwd()
        work = self.out / 'work'
        branch = d.git('branch', '--show-current')
        d.git('switch', '--detach')
        d.git('worktree', 'add', str(work), branch)
        os.chdir(work)
        root = self.out.resolve()
        artifacts = root / 'artifacts/runs' / run_id
        artifacts.mkdir(parents=True)
        os.environ['ARTIFACTS_DIR'] = str(artifacts)
        d.init()
        _, _, report = self.partial_review()
        identity = run_identity(d)
        d.store('run', identity)
        home = Path(identity['git_dir']) / 'execute-plan-runtime'
        for name in ('assets', 'scripts', 'templates'):
            shutil.copytree(d.HOME / name, home / name)
        node = 'modules.review_code.code_receipt'
        record = dict(run_id=run_id, status='failed', artifacts=dict(root=str(artifacts)), first_failed_node=node,
                      nodes=[dict(node_id=n, state='failed', failure_kind='child_failed')
                             for n in ('modules', 'modules.review_code')] + [dict(node_id=node, state='failed',
                      error=f'error; recovery: {d.file_for("recovery")}; inspect the receipt')])
        run = dict(id=run_id, status='failed', workflow_name='execute-plan', working_path=str(Path.cwd()),
                   output_root=str(root), completed_at='2026-01-01T12:00:00Z', terminal_record=record, codebase_id='repo',
                   metadata=dict(inputs=dict(home=str(home), plan=str(self.plan), rev=self.sha),
                                 workflow_source=dict(origin=str(home / 'assets'))),
                   loop_rounds=[dict(loop_group_path=[dict(groupId=g, iteration=1) for g in ('modules','review_code')])])
        (root / 'workflow.json').write_text(json.dumps(run))
        (root / 'project.json').write_text(json.dumps(dict(projects=[dict(id='repo', kind='repo', default_cwd=str(repo))])))
        fake = root / 'archon'
        fake.write_text('#!/bin/sh\ncat "$(dirname "$0")/$1.json"\n')
        fake.chmod(0o755)
        os.environ['PATH'] = str(root) + os.pathsep + os.environ['PATH']
        receipt = root / 'partial.json'
        receipt.write_text(json.dumps(report))
        inspect = ['--run', run_id, '--receipt', str(receipt)]
        # A 0.10.0 snapshot (8b561dc) ships review_fixes.py and the workflow marker but predates CE digest
        # binding. Both fix-only commands must refuse it with the full replacement-review path, not migrate.
        pinned_rf = home / 'scripts/review_fixes.py'
        current_rf = pinned_rf.read_text()
        pinned_rf.write_text(current_rf.replace('def validate_ce(', 'def legacy_unbound_ce(', 1))
        (home / 'SKILL.md').write_text('---\nname: execute-plan\nmetadata:\n  version: "0.10.0"\n---\n')
        legacy = rf.dispatch('review-fix-context', *inspect)
        self.assertFalse(legacy['eligible'])
        for text in ('unsupported pinned runtime 0.10.0', 'recovery-context', 'supply-review'):
            self.assertIn(text, legacy['reasons'][0])
        self.assertNotIn('token', legacy)
        with self.assertRaisesRegex(ValueError, 'unsupported pinned runtime 0.10.0'):
            rf.dispatch('authorize-review-fixes', '--run', run_id, '--context', 'e30=', '--reason', 'fix now')
        self.assertFalse(rf.active(d))
        pinned_rf.write_text(current_rf)
        (home / 'SKILL.md').unlink()
        ctx = rf.dispatch('review-fix-context', *inspect)
        self.assertTrue(ctx['eligible'], ctx)
        args = ['--run', run_id, '--context', ctx['token'], '--reason', 'fix now']
        receipt.write_text(json.dumps(report) + '\n')
        with self.assertRaisesRegex(ValueError, 'stale context'):
            rf.dispatch('authorize-review-fixes', *args)
        self.assertFalse(rf.active(d))
        receipt.write_text(json.dumps(report))
        # A retry needs a new token and proof of the original receipt stop.
        original = record['nodes'][-1]
        original['error'] = d.load('recovery')['reason'] + f'; recovery: {d.file_for("recovery")}; inspect the receipt'
        run['completed_at'] = '2026-01-01T12:05:00Z'
        blocked = 'blocked review: inspect recovery artifact and supply a fresh review'
        for first, group in [('continued_module_review.code_sha', 'continued_module_review'),
                             ('modules.implementation_route', 'modules.review_code')]:
            leaf = first.split('.')[-1]
            record['first_failed_node'] = first
            record['nodes'] = [dict(node_id=first.split('.')[0], state='failed', failure_kind='child_failed'),
                               dict(node_id=first, state='failed', error=f"Bash node '{leaf}' failed [exit 1]: {blocked}")]
            prior = dict(original, node_id=group + '.code_receipt')
            reviewed = dict(node_id=group + '.code_sha', state='completed', output=d.head())
            entry = dict(loop_group_path=[dict(groupId=g, iteration=1) for g in group.split('.')])
            run['loop_rounds'] = [entry]
            for nodes in ([], [prior], [prior, dict(reviewed, output='bad')],
                          [dict(prior, error='other failure'), reviewed]):
                entry['nodes'] = nodes
                (root / 'workflow.json').write_text(json.dumps(run))
                self.assertFalse(rf.dispatch('review-fix-context', *inspect)['eligible'])
            entry['nodes'] = [prior, reviewed]
            (root / 'workflow.json').write_text(json.dumps(run))
            ctx = rf.dispatch('review-fix-context', *inspect)
            self.assertTrue(ctx['eligible'], ctx)
            self.assertEqual(ctx['attempt']['round'], 1)
            with self.assertRaisesRegex(ValueError, 'stale context'):
                rf.dispatch('authorize-review-fixes', *args)
            args[3] = ctx['token']
        cmd = [sys.executable, d.__file__, 'authorize-review-fixes', *args]
        procs = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout), rf.STATUS)
        self.assertEqual(d.load(rf.active(d))['audit']['authorized_by'], 'direct-human')
        self.assertEqual(d.sd.stage_status(d)['review_fixes'], dict(rf.STATUS, phase='ready'))
        (home / 'scripts/review_fixes.py').unlink()
        self.assertIn('unsupported runtime', rf.dispatch('review-fix-context', *inspect)['reasons'][0])

    def test_partial_fix_cycle(self):
        import review_fixes as rf
        path, sha, report = self.partial_review()
        original = d.file_for('recovery').read_bytes()
        with self.assertRaises(ValueError):
            d.supply_review(d.recovery_context(), report)
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        ctx = rf.context(d, attempt, raw)
        self.assertEqual(ctx['counts']['P1'], 2)
        rf.authorize(d, attempt, raw, ctx['token'], 'fix now', 'nex', 'pi')
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(d.fix_sha(), sha)
        effective = d.fix_receipt()
        self.assertEqual(effective['findings'], report['findings'])
        self.assertEqual(effective['external_review'], report['external_review'])
        self.assertEqual(d.file_for('recovery').read_bytes(), original)
        self.assertEqual(d.fix_receipt(), effective)
        import shlex
        import subprocess
        method = d.workflow_stage('fix')
        start, capture = [shlex.split(part) for part in method.split('`')[1::2] if '-fix-edits ' in part]
        subprocess.run(start, check=True)
        with self.assertRaises(ValueError):
            rf.start(d, ctx['token'])
        path.write_text('fixed feature\n')
        with self.assertRaises(ValueError):
            d.check_fix(sha, fixture_fix_receipt(d, 'verified'))
        delivery = subprocess.check_output(capture, text=True).strip()
        fix = fixture_fix_receipt(d, delivery + ' verified')
        unrelated = Path('unrelated')
        unrelated.write_text('later')
        with self.assertRaises(ValueError):
            d.check_fix(sha, fix)
        unrelated.unlink()
        evidence = d.check_fix(sha, fix)
        self.assertEqual(d.check_fix(sha, json.dumps(fix)), evidence)
        original = d.load('fix-evidence')
        changed = dict(fix['verification_evidence'][0], target='different verification claim')
        with self.assertRaisesRegex(ValueError, 'fix output changed'):
            d.check_fix(sha, dict(fix, verification_evidence=[changed]))
        self.assertEqual(d.load('fix-evidence'), original)
        path.write_text('unrelated\n')
        with self.assertRaises(ValueError):
            d.finish('code', sha, effective, evidence)
        path.write_text('fixed feature\n')
        d.select()
        self.assertEqual(d.implementation_route(), 'review')
        with patch.object(d, 'committed_code_result', side_effect=InterruptedError('after commit')):
            with self.assertRaises(InterruptedError):
                d.code_route()
        committed = d.head()
        self.assertNotEqual(committed, sha)
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.head(), committed)
        self.assertEqual(d.committed_code_result(), 'again')
        self.assertFalse(d.file_for('clean').exists())
        self.assertEqual(d.code_journal().read_text().count('authorized_for_fixes_only'), 1)
        self.assertEqual(d.code_route(), 'review')
        base = d.load('partition')['partition_sha']
        new_sha = d.begin('code')
        self.assertEqual(new_sha, committed)
        self.assertEqual(d.verified_review_patch_metadata()['base'], base)
        self.assertEqual(d.review_patch_path().read_bytes(), subprocess.check_output(
            ['git', 'diff', '--no-ext-diff', '--no-textconv', '--binary', base, committed, *d.review_pathspec()]))
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', new_sha, report)
        with self.assertRaises(ValueError):
            d.implementation_route()
        full = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(d.recovery_context(), full)
        self.assertEqual(d.review_action(new_sha, d.review_receipt('code', new_sha, full)), 'clean')
