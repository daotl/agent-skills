"""Contradictory peer evidence is inspectable, not a valid review."""
import contextlib
import hashlib
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_execute_plan as fixture
import acceptance_cli as cli

d = fixture.d


class PreflightAcceptanceTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    proposal = fixture.ExecutePlanTest.proposal

    def stop(self, **fields):
        self.sha = d.begin('plan')
        self.peer = dict(status='not_run', usable_receipt=False, provider='antigravity',
                         failure_class='preflight_unavailable', failure_reason='No compatible observer',
                         acp_outcome=None, acpx_exit=None, message_chunks=None, permission_category=None)
        self.report = dict(coverage_complete=False, findings=['F1', 'F2', 'F3'], blockers=['external_peer'],
                           missing_tasks=['external_peer', 'local-review'], prerequisites=[], decisions=[],
                           summary='local only', skills=[], external_review=self.peer) | fields
        with self.assertRaisesRegex(ValueError, 'not_run external review cannot carry a failure_class') as exc:
            d.review_receipt('plan', self.sha, self.report)
        self.error = str(exc.exception)
        self.path = d.file_for('recovery')
        self.raw = self.path.read_bytes()
        self.failure = self.attempt(self.error)

    def attempt(self, error):
        node = 'review_plan.plan_receipt'
        record = dict(first_failed_node=node, nodes=[
            dict(node_id='review_plan', state='failed', failure_kind='child_failed'),
            dict(node_id=node, state='failed', error=f"Bash node 'plan_receipt' failed [exit 1]: {error}")])
        return cli.stopped(dict(completed_at='2026-12-10T15:58:00Z'), record, self.out)

    def accept(self, token, failure=None):
        return d.accept_plan(token, 'accept unverified coverage', 'owner', 'operator', failure=failure or self.failure)

    def test_explicit_acceptance_commits_only_bound_draft(self):
        self.stop()
        with self.assertRaises(ValueError):
            d.supply_review(d.recovery_context(), self.report)
        with self.assertRaisesRegex(ValueError, 'fresh review'):
            d.begin('plan')
        before = d.acceptance_context(self.failure)
        self.assertTrue(before['review']['draft_matches_receipt'])
        self.assertEqual(before['artifact_sha256']['recovery'], hashlib.sha256(self.raw).hexdigest())
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.plan.write_text(self.plan.read_text() + 'Addressed F1–F3\n')
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.accept(before['token'])
        ctx = d.acceptance_context(self.failure)
        review = ctx['review']
        self.assertFalse(review['draft_matches_receipt'])
        self.assertIn('+Addressed F1', review['receipt_diff'])
        self.assertIn('+Addressed F1', ctx['diff'])
        self.assertEqual(review['report'], self.report)
        diag = review['external_diagnostic']
        self.assertEqual(diag['field'], 'external_review.failure_class')
        self.assertEqual(diag['declared_status'], 'not_run')
        self.assertEqual(diag['status'], 'failed')
        self.assertEqual(diag['peer_coverage'], 'unverified')
        self.assertFalse(diag['independently_rechecked'])
        token = ctx['token']
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.accept(token, dict(self.failure, completed_at='2026-12-10T16:00:00Z'))
        self.path.write_bytes(self.raw + b'\n')
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.accept(token)
        self.path.write_bytes(self.raw)
        Path('unrelated').write_text('other')
        with self.assertRaisesRegex(ValueError, 'outside the plan'):
            self.accept(token)
        Path('unrelated').unlink()
        self.assertFalse(d.file_for('acceptance').exists())
        self.accept(token)
        real_git = d.git
        def interrupt(*args):
            result = real_git(*args)
            if args[0] == 'commit':
                raise KeyboardInterrupt
            return result
        with patch.object(d, 'git', interrupt), self.assertRaises(KeyboardInterrupt):
            d.plan_route()
        landed = d.head()
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertEqual(d.sizing_base(), landed)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(self.path.read_bytes(), self.raw)
        journal = self.plan.with_name('feature-plan-review.md').read_text()
        self.assertEqual(journal.count('## plan @'), 1)
        self.assertIn('peer coverage unverified', journal)
        self.assertNotIn('No findings.', journal)
        self.assertNotIn('External review: completed', journal)
        self.assertEqual(json.loads(next(s for s in journal.splitlines() if s.startswith('    ')))['context'], ctx)
        d.prepare(self.proposal('U1,U2'), landed)
        d.select()
        self.assertEqual(d.implementation_route(), 'implement')

    def test_missing_replacement_retry_requires_typed_stop_and_new_context(self):
        self.stop()
        old = d.acceptance_context(self.failure)['token']
        with self.assertRaisesRegex(ValueError, 'fresh review') as exc:
            d.begin('plan')
        node = 'review_plan.plan_sha'
        record = dict(first_failed_node=node, nodes=[
            dict(node_id='review_plan', state='failed', failure_kind='child_failed'),
            dict(node_id=node, state='failed', error=str(exc.exception))])
        retry = cli.stopped(dict(completed_at='2026-12-10T16:00:00Z'), record, self.out)
        with self.assertRaises(ValueError):
            d.acceptance_context(dict(retry, reason='interrupted plan draft'))
        with self.assertRaisesRegex(ValueError, 'context changed'):
            self.accept(old, retry)
        ctx = d.acceptance_context(retry)
        self.assertEqual(ctx['failure'], retry)
        self.assertEqual(self.path.read_bytes(), self.raw)
        self.accept(ctx['token'], retry)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_legacy_requires_matching_stop_not_a_prefix(self):
        self.stop()
        rec = d.load('recovery')
        self.assertEqual(rec.pop('failure_category'), 'external_preflight_conflict')
        d.store('recovery', rec)
        self.assertIn('token', d.acceptance_context(self.failure))
        wrong = self.attempt(self.error.replace(rec['reason'], 'unrelated failure'))
        with self.assertRaises(ValueError):
            d.acceptance_context(wrong)
        for change in (dict(reason=rec['reason'] + ' unrelated'), dict(external_review=None),
                       dict(snapshot=dict(rec['snapshot'], raw_sha256='0' * 64))):
            d.store('recovery', rec | change)
            with self.assertRaises(ValueError):
                d.acceptance_context(self.failure)

    def test_malformed_and_unverified_cases(self):
        self.stop()
        rec = d.load('recovery')
        for delta in (dict(usable_receipt=True), dict(message_chunks=1), dict(acp_outcome='end_turn'),
                      dict(failure_class='other'), dict(failure_class=None), dict(permission_category='refusal'),
                      dict(failure_reason=''), dict(more='invalid')):
            peer = self.peer | delta
            d.store('recovery', rec | dict(report=self.report | dict(external_review=peer), external_review=peer))
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                d.acceptance_context(self.failure)
        for delta in (dict(findings=[{}]), dict(coverage_complete=True), dict(artifact_failure={}),
                      dict(role_routes=[{}]), dict(status='failed'), dict(safety_refusal=True)):
            d.store('recovery', rec | dict(report=self.report | delta))
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                d.acceptance_context(self.failure)
        self.assertFalse(d.file_for('acceptance').exists())

    def test_nonwaivable_risks_disclosed_without_token(self):
        self.stop(prerequisites=['restore capture'], decisions=['Choose scope'], blockers=['safety_refusal'])
        with patch.object(d.pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}):
            ctx = d.acceptance_context(self.failure)
            self.assertNotIn('token', ctx)
            self.assertFalse(ctx['eligible'])
            reasons = ' '.join(ctx['ineligibility_reasons'])
            for detail in ('restore capture', 'Choose scope', 'safety_refusal', 'independent'):
                self.assertIn(detail, reasons)
            with self.assertRaises(ValueError):
                self.accept('bogus')
        self.assertEqual(d.head(), self.sha)
        self.assertFalse(d.file_for('acceptance').exists())

    def test_every_recorded_peer_policy_source_refuses_acceptance(self):
        self.stop()
        token = d.acceptance_context(self.failure)['token']
        rec = d.load('recovery')
        strict = dict(kind='plan', scope='plan', review_policy=dict(require_independent_peer=True))
        inherited = (None, dict(require_independent_peer=True), {})
        sources = {
            'inherited': lambda: patch.object(d.pr, 'active_route_context', return_value=inherited),
            'recovery': lambda: d.store('recovery', rec | dict(partial_review=strict)),
            'partial-review': lambda: d.store('partial-review', strict),
            'switch-evidence': lambda: d.store('switch-evidence', dict(partial_review=strict)),
        }
        for name, apply in sources.items():
            with self.subTest(source=name), patch.object(d.pr, '_read_ce_peer_config', return_value={}), \
                    contextlib.ExitStack() as stack:
                try:
                    patcher = apply()
                    if patcher is not None:
                        stack.enter_context(patcher)
                    ctx = d.acceptance_context(self.failure)
                    self.assertNotIn('token', ctx)
                    self.assertIn('independent', ' '.join(ctx['ineligibility_reasons']))
                    with self.assertRaises(ValueError):
                        self.accept(token)
                finally:
                    d.store('recovery', rec)
                    for key in ('partial-review', 'switch-evidence'):
                        d.file_for(key).unlink(missing_ok=True)
            self.assertFalse(d.file_for('acceptance').exists())
        # The plan gate deliberately ignores a code-review policy record.
        d.store('partial-review', strict | dict(kind='code'))
        with patch.object(d.pr, '_read_ce_peer_config', return_value={}):
            self.assertIn('token', d.acceptance_context(self.failure))

    def test_replacement_remains_strict_and_visible(self):
        self.stop()
        replacement = self.report | dict(coverage_complete=True, blockers=[], findings=[], missing_tasks=[],
                                         external_review=dict(status='completed', usable_receipt=True))
        with self.assertRaisesRegex(ValueError, 'not_run external review cannot carry a failure_class'):
            d.supply_review(d.recovery_context(), replacement | dict(external_review=self.peer))
        self.assertFalse(d.file_for('replacement').exists())
        d.supply_review(d.recovery_context(), replacement)
        ctx = d.acceptance_context(self.failure)
        self.assertEqual(ctx['artifacts']['replacement']['report'], replacement)
        self.assertEqual(ctx['review']['report'], self.report)
        self.assertEqual(self.path.read_bytes(), self.raw)
        d.store('replacement', d.load('replacement') | dict(report=self.report))
        with self.assertRaises(ValueError):
            d.acceptance_context(self.failure)

    def test_policy_inspection_failure_with_explicit_plan_directory(self):
        self.stop()
        token = d.acceptance_context(self.failure)['token']
        cfg = self.out / 'config.yaml'
        bad_quote = self.out / 'bad-quote.yaml'
        bad_quote.write_text('peer_model: "unfinished\n')
        cfg.write_text('{require_independent_peer: true}')
        link = self.out / 'link'
        link.symlink_to(cfg)
        with patch.object(d, 'config', return_value={'plan_dir': str(self.plan.parent)}):
            for path, error in ((cfg, None), (bad_quote, None), (link, None), (cfg, PermissionError())):
                with self.subTest(path=path, error=error), patch.object(d.pr, 'Path', return_value=path):
                    if error:
                        read = Path.read_text
                        def read_except_policy(path, *args, **kwargs):
                            if path == cfg:
                                raise PermissionError('unreadable policy')
                            return read(path, *args, **kwargs)
                        self.enterContext(patch.object(Path, 'read_text', read_except_policy))
                    ctx = d.acceptance_context(self.failure)
                    self.assertNotIn('token', ctx)
                    self.assertIn('policy', ' '.join(ctx['ineligibility_reasons']))
                    with self.assertRaisesRegex(ValueError, 'policy'):
                        self.accept(token)
        self.assertFalse(d.file_for('acceptance').exists())

    def test_plan_prompt_names_the_peer_blocker_ids_acceptance_waives(self):
        sha = d.begin('plan')
        prompt = d.workflow_stage('plan_review')
        note = prompt[prompt.index('failure_class=preflight_unavailable'):]
        note = note[:note.index('Return artifact_failure=null')]
        self.assertIn('blockers', note)
        self.assertIn('external_peer.preflight', note)
        peer = dict(status='failed', usable_receipt=False, failure_class='preflight_unavailable',
                    failure_reason='Codex peer unavailable at preflight', message_chunks=None)
        report = dict(coverage_complete=False, findings=['F1'], blockers=['external_peer.preflight'],
                      missing_tasks=['external_peer'], prerequisites=[], decisions=[],
                      summary='Codex peer unavailable at preflight; local review only', skills=[],
                      external_review=peer)
        with self.assertRaisesRegex(ValueError, 'external review failed'):
            d.review_receipt('plan', sha, report)
        self.assertIn('token', d.acceptance_context())
        rec = d.load('recovery')
        prose = report | dict(blockers=['Codex peer unavailable at preflight'])
        d.store('recovery', rec | dict(report=prose))
        ctx = d.acceptance_context()
        self.assertNotIn('token', ctx)
        self.assertIn('unclassified blockers', ' '.join(ctx['ineligibility_reasons']))

    def test_optional_not_run_and_failed_preflight_remain_distinct(self):
        sha = d.begin('plan')
        self.assertIn('preflight_unavailable', d.workflow_stage('plan_review'))
        report = dict(coverage_complete=False, findings=[], blockers=[], missing_tasks=[], prerequisites=[],
                      decisions=[], summary='required peer missing', skills=[], external_review=dict(
                          status='failed', usable_receipt=False, failure_class='preflight_unavailable',
                          failure_reason='unavailable', message_chunks=None))
        with self.assertRaisesRegex(ValueError, 'external review failed'):
            d.review_receipt('plan', sha, report)
        self.assertIn('token', d.acceptance_context())
        rec = d.load('recovery')
        for delta in (dict(permission_category='refusal'), dict(message_chunks=1),
                      dict(acpx_exit=0), dict(acp_outcome='end_turn')):
            peer = report['external_review'] | delta
            d.store('recovery', rec | dict(external_review=peer, report=report | dict(external_review=peer)))
            with self.subTest(delta=delta):
                self.assertNotIn('token', d.acceptance_context())
        d.store('recovery', rec)
        with patch.object(d.pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}):
            self.assertNotIn('token', d.acceptance_context())
        optional = report | dict(coverage_complete=True, external_review=dict(status='not_run', usable_receipt=False))
        d.supply_review(d.recovery_context(), optional)
        self.assertEqual(d.review_receipt('plan', sha, optional)['external_review'], optional['external_review'])

    def test_permission_denied_and_local_fallback_preflight_cannot_bypass_acceptance_gates(self):
        sha = d.begin('plan')
        denied = dict(coverage_complete=False, findings=['F1'], blockers=['external_peer'], missing_tasks=[],
                      prerequisites=[], decisions=[], summary='peer refused', skills=[],
                      external_review=dict(status='failed', usable_receipt=False, failure_class='permission_denied',
                                           failure_reason='refused', permission_category='refusal', acpx_exit=5))
        with self.assertRaisesRegex(ValueError, 'external review failed'):
            d.review_receipt('plan', sha, denied)
        ctx = d.acceptance_context()
        self.assertFalse(ctx['eligible'])
        self.assertNotIn('token', ctx)
        self.assertIn('permission or safety refusal', ' '.join(ctx['ineligibility_reasons']))

        rec = d.load('recovery')
        fallback = denied | dict(external_review=dict(
            status='local_fallback', usable_receipt=False, failure_class='preflight_unavailable',
            failure_reason='unavailable', coverage_note=d.LOCAL_FALLBACK_NOTE, message_chunks=None))
        d.store('recovery', rec | dict(external_review=fallback['external_review'], report=fallback))
        with patch.object(d.pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}):
            ctx = d.acceptance_context()
            self.assertFalse(ctx['eligible'])
            self.assertNotIn('token', ctx)
            self.assertIn('independent peer required', ' '.join(ctx['ineligibility_reasons']))

    def test_strict_peer_policy_rejects_inline_nested_mapping(self):
        Path(d.CE_CONFIG).write_text('review: require_independent_peer: true\n')
        with self.assertRaisesRegex(ValueError, 'unsupported peer policy YAML'):
            d.pr._read_ce_peer_config(strict=True)
        Path(d.CE_CONFIG).write_text('peer_model: openai:gpt-5\n')
        self.assertEqual(d.pr._read_ce_peer_config(strict=True)['model'], 'openai:gpt-5')
