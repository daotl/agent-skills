import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d  # noqa: E402


class ExternalReviewCoverageTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        isolate_fixture_env(os.environ)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = Path.cwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, old)
        d.git('init', '-qb', 'fixture')
        d.git('config', 'user.name', 'Test')
        d.git('config', 'user.email', 'test@example.invalid')
        self.plan = Path('docs/dev/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        Path(d.CE_CONFIG).parent.mkdir()
        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\n')
        self.plan.write_text('### U1. One\n')
        d.git('add', '.')
        d.git('commit', '-qm', 'plan')
        self.sha = d.git('rev-parse', 'HEAD')
        d.git('switch', '-qc', d.branch(self.plan, self.sha))
        out = tempfile.TemporaryDirectory(dir=Path(tmp.name).parent)
        self.addCleanup(out.cleanup)
        self.out = Path(out.name)
        mod = patch.dict(os.environ, INPUTS_PLAN=str(self.plan), INPUTS_REV=self.sha,
                         ARTIFACTS_DIR=str(self.out))
        mod.start()
        self.addCleanup(mod.stop)
        d.init()

    def report(self, **changes):
        return dict({
            'coverage_complete': True,
            'findings': [],
            'blockers': [],
            'missing_tasks': [],
            'decisions': [],
            'prerequisites': [],
            'summary': 'checked scope',
            'skills': ['compound-engineering 3.40.0 (ce-code-review)'],
        }, **changes)

    def start_code_review(self):
        d.prepare({'modules': [{'refs': ['U1'], 'reason': 'single unit', 'acceptance': 'tests pass'}]}, self.sha)
        d.select()
        path = Path('feature.txt')
        path.write_text('implemented\n')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'implement')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok',
                       'skills': ['compound-engineering 3.40.0 (ce-work)']})
        return path, d.begin('code')

    def test_artifact_failure_blocks_even_with_complete_independent_peer(self):
        peer = {'status': 'completed', 'usable_receipt': True}
        for failure in ('artifact_write_denied', 'artifact_incomplete'):
            with self.subTest(failure=failure), self.assertRaisesRegex(ValueError, failure):
                d.validate_report(self.report(external_review=peer, artifact_failure={'failure_class': failure}))
        with self.assertRaisesRegex(ValueError, 'invalid artifact_failure'):
            d.validate_report(self.report(artifact_failure={'failure_class': 'permission_denied'}))
        self.assertEqual(d.canonical_report(self.report(artifact_failure=None)), self.report())

    def test_end_turn_exit_5_zero_chunks_cannot_be_marked_completed(self):
        _, sha = self.start_code_review()
        for bad_ext, pattern in [
            (
                {
                    'status': 'completed',
                    'usable_receipt': False,
                    'provider': 'antigravity',
                    'acp_outcome': 'end_turn',
                    'acpx_exit': 5,
                    'message_chunks': 0,
                    'permission_category': 'unknown',
                },
                'without a usable receipt',
            ),
            (
                {
                    'status': 'completed',
                    'usable_receipt': True,
                    'provider': 'antigravity',
                    'acp_outcome': 'end_turn',
                    'acpx_exit': 5,
                    'message_chunks': 0,
                },
                'zero message chunks',
            ),
            (
                {
                    'status': 'completed',
                    'usable_receipt': True,
                    'provider': 'antigravity',
                    'acp_outcome': 'cancelled',
                    'acpx_exit': 5,
                    'message_chunks': 1,
                },
                'without ACP end_turn',
            ),
        ]:
            with self.subTest(bad_ext=bad_ext):
                with self.assertRaisesRegex(ValueError, pattern):
                    d.review_receipt('code', sha, self.report(external_review=bad_ext))
                rec = d.load('recovery')
                self.assertEqual(rec['external_review'], bad_ext)
                self.assertRegex(rec['reason'], pattern)
                self.assertEqual(d.head(), sha)
                self.assertFalse(d.code_journal().exists())
                d.file_for('recovery').unlink()

    def test_failed_external_review_stops_and_preserves_reason_and_coverage(self):
        _, sha = self.start_code_review()
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'provider': 'antigravity',
            'route': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        }
        # Even if the caller mistakenly sets coverage_complete=True, fail closed.
        with self.assertRaisesRegex(ValueError, 'external review failed without usable receipt'):
            d.review_receipt('code', sha, self.report(coverage_complete=True, external_review=failed_ext))
        rec = d.load('recovery')
        self.assertEqual(rec['external_review'], failed_ext)
        self.assertIn('permission denied without usable receipt', rec['reason'])
        self.assertEqual(rec['report']['external_review']['failure_class'], 'permission_denied')
        self.assertEqual(rec['report']['external_review']['acpx_exit'], 5)
        self.assertEqual(rec['report']['external_review']['message_chunks'], 0)
        self.assertFalse(rec['report']['external_review']['usable_receipt'])
        self.assertEqual(d.head(), sha)
        self.assertFalse(d.code_journal().exists())

    def test_plan_review_failed_external_review_is_preserved_in_acceptance_context(self):
        sha = d.begin('plan')
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        }
        with self.assertRaisesRegex(ValueError, 'external review failed without usable receipt'):
            d.review_receipt('plan', sha, self.report(external_review=failed_ext))
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['origin'], 'stopped plan review receipt')
        self.assertEqual(ctx['review']['report']['external_review'], failed_ext)
        self.assertEqual(ctx['artifacts']['recovery']['external_review'], failed_ext)

    def test_local_fallback_records_explicit_label_and_failure_reason_in_journal(self):
        _, sha = self.start_code_review()
        fallback_ext = {
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'route': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        }
        receipt = d.review_receipt('code', sha, self.report(external_review=fallback_ext))
        self.assertEqual(d.review_action(sha, receipt), 'clean')
        journal = d.code_journal().read_text()
        self.assertIn('External review: 本地替代，未获独立跨模型回执', journal)
        self.assertIn('status=local_fallback', journal)
        self.assertIn('provider=antigravity', journal)
        self.assertIn('usable_receipt=false', journal)
        self.assertIn('failure_class=permission_denied', journal)
        self.assertIn('acp_outcome=end_turn', journal)
        self.assertIn('acpx_exit=5', journal)
        self.assertIn('message_chunks=0', journal)
        self.assertIn('permission_category=unknown', journal)
        self.assertIn('reason=permission denied without usable receipt', journal)

    def test_local_fallback_rejects_missing_reason_or_usable_receipt_true(self):
        _, sha = self.start_code_review()
        with self.assertRaisesRegex(ValueError, 'cannot claim usable_receipt=true'):
            d.review_receipt('code', sha, self.report(external_review={
                'status': 'local_fallback',
                'usable_receipt': True,
                'failure_class': 'permission_denied',
                'failure_reason': 'denied',
            }))
        d.file_for('recovery').unlink()
        with self.assertRaisesRegex(ValueError, 'must record failure_reason or failure_class'):
            d.review_receipt('code', sha, self.report(external_review={
                'status': 'local_fallback',
                'usable_receipt': False,
            }))

    def test_valid_zero_finding_completed_external_review_is_accepted(self):
        _, sha = self.start_code_review()
        ok_ext = {
            'status': 'completed',
            'usable_receipt': True,
            'provider': 'antigravity',
            'route': 'antigravity',
            'acp_outcome': 'end_turn',
            'acpx_exit': 0,
            'message_chunks': 1,
        }
        receipt = d.review_receipt('code', sha, self.report(findings=[], external_review=ok_ext))
        self.assertEqual(d.review_action(sha, receipt), 'clean')
        journal = d.code_journal().read_text()
        self.assertIn(
            'External review: completed (provider=antigravity; route=antigravity; usable_receipt=true; '
            'acp_outcome=end_turn; acpx_exit=0; message_chunks=1)',
            journal,
        )
        self.assertIn('No findings.', journal)

    def test_strict_original_review_and_replacement_require_identified_peer(self):
        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\nrequire_independent_peer: true\n')
        d.git('commit', '-qam', 'require independent review')
        for peer in (None, dict(status='not_run', usable_receipt=False),
                     dict(status='local_fallback', usable_receipt=False, failure_reason='offline'),
                     dict(status='completed', usable_receipt=True)):
            with self.subTest(peer=peer), self.assertRaisesRegex(ValueError, 'mandatory|identify peer'):
                d.validate_report(self.report(external_review=peer))
        complete = self.report(external_review=dict(status='completed', usable_receipt=True, provider='claude'))
        # Negative: unknown/empty primary route under strict policy must fail closed (never skip coincidence check).
        d.file_for('run').unlink(missing_ok=True)
        with self.assertRaisesRegex(ValueError, 'primary execution route'):
            d.validate_report(complete)
        # Negative: same-family pinned primary route is rejected.
        with patch.object(d.pr.wc, 'read_pinned_route', return_value={'provider': 'anthropic'}):
            with self.assertRaisesRegex(ValueError, 'coincides'):
                d.validate_report(complete)
        # Positive: genuinely independent pinned primary route passes.
        with patch.object(d.pr.wc, 'read_pinned_route', return_value={'provider': 'codex', 'model': 'gpt-5'}):
            d.validate_report(complete)
        # Positive + negative: resolves actual primary route from Archon run metadata when workflow YAML omits it.
        run_id = '11111111-1111-4111-8111-111111111111'
        d.store('run', {'run_id': run_id, 'workspace': str(Path.cwd().resolve())})
        with patch('acceptance_cli.archon', return_value={
            'id': run_id, 'workflow_name': 'execute-plan', 'working_path': str(Path.cwd().resolve()),
            'metadata': {'ai_configuration': {'provider': 'anthropic', 'model': 'claude-opus-4-6'}},
        }):
            with self.assertRaisesRegex(ValueError, 'coincides'):
                d.validate_report(complete)
        with patch('acceptance_cli.archon', return_value={
            'id': run_id, 'workflow_name': 'execute-plan', 'working_path': str(Path.cwd().resolve()),
            'metadata': {'ai_configuration': {'provider': 'codex', 'model': 'gpt-5'}},
        }):
            d.validate_report(complete)

    def test_strict_policy_rechecked_on_supply_and_replay(self):
        _, sha = self.start_code_review()
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(coverage_complete=False))
        token = d.recovery_context()
        with patch.object(d.pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}):
            with self.assertRaisesRegex(ValueError, 'mandatory'):
                d.supply_review(token, self.report())
        d.supply_review(token, self.report())
        with patch.object(d.pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}):
            with self.assertRaisesRegex(ValueError, 'mandatory'):
                d.recovered_report()

    def test_supply_review_validates_optional_external_review(self):
        _, sha = self.start_code_review()
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        }
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(external_review=failed_ext))
        token = d.recovery_context()
        with self.assertRaisesRegex(ValueError, 'failed without usable receipt'):
            d.supply_review(token, self.report(external_review=failed_ext))
        with self.assertRaisesRegex(ValueError, 'without a usable receipt'):
            d.supply_review(token, self.report(external_review={
                'status': 'completed', 'usable_receipt': False, 'acp_outcome': 'end_turn', 'acpx_exit': 5, 'message_chunks': 0,
            }))
        recovered = self.report(external_review={
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        })
        d.supply_review(token, recovered)
        effective = d.review_receipt('code', sha, recovered)
        self.assertEqual(d.review_action(sha, effective), 'clean')
        self.assertIn('本地替代，未获独立跨模型回执', d.code_journal().read_text())

    def test_compound_engineering_template_and_workflow_stage_mention_external_review_policy(self):
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('template = "compound-engineering"\n')
        for name in ('plan_review', 'code_review'):
            template_text = d.stage(name)
            self.assertIn('external_review', template_text)
            self.assertIn('本地替代，未获独立跨模型回执', template_text)
            self.assertIn('permission denial', template_text)
            stage_text = d.workflow_stage(name)
            self.assertIn('external_review', stage_text)
            self.assertIn('本地替代，未获独立跨模型回执', stage_text)
            self.assertIn('permission denial', stage_text)
        self.assertIn('--approve-reads --non-interactive-permissions deny', d.stage('code_review'))
        wf_text = (d.WORKFLOWS / '.archon' / 'workflows' / 'execute-plan.yaml').read_text()
        self.assertIn('本地替代，未获独立跨模型回执', wf_text)

        # Structural alignment & OpenAI/Codex strict-mode check across every output_format object schema.
        lines = wf_text.splitlines()
        objects = []
        i = 0
        while i < len(lines):
            stripped = lines[i].lstrip()
            if stripped.startswith(('type: object', "type: [object, 'null']", 'type: [object, "null"]')):
                indent = len(lines[i]) - len(stripped)
                req = []
                props = {}
                additional_props = None
                j = i + 1
                in_props = False
                props_indent = None
                while j < len(lines):
                    cur = lines[j]
                    if not cur.strip() or cur.lstrip().startswith('#'):
                        j += 1
                        continue
                    cur_indent = len(cur) - len(cur.lstrip())
                    if cur_indent < indent:
                        break
                    cur_s = cur.lstrip()
                    if cur_indent == indent and cur_s.startswith('additionalProperties:'):
                        additional_props = cur_s.split(':', 1)[1].strip()
                    elif cur_indent == indent and cur_s.startswith('required:'):
                        inner = cur_s.split('[', 1)[1].rsplit(']', 1)[0]
                        req = [x.strip().strip("'\"") for x in inner.split(',') if x.strip()]
                        in_props = False
                    elif cur_indent == indent and cur_s == 'properties:':
                        in_props = True
                        props_indent = None
                    elif in_props:
                        if props_indent is None:
                            props_indent = cur_indent
                        if cur_indent == props_indent and ':' in cur_s:
                            key, val = cur_s.split(':', 1)
                            props[key.strip()] = val.strip()
                        elif cur_indent < props_indent:
                            in_props = False
                    j += 1
                objects.append((req, props, additional_props))
            i += 1
        self.assertGreaterEqual(len(objects), 2)
        for req, props, additional_props in objects:
            if 'external_review' in props or 'usable_receipt' in props:
                self.assertEqual(additional_props, 'false', f'missing additionalProperties: false on {list(props)}')
            self.assertEqual(set(req), set(props.keys()), f'strict-mode mismatch: required={req} properties={list(props)}')
        self.assertIn('required: [status, reason]', wf_text)
        ext_schemas = [(req, props) for req, props, _ in objects if 'usable_receipt' in props]
        self.assertEqual(len(ext_schemas), 1)
        ext_req, ext_props = ext_schemas[0]
        self.assertEqual(set(ext_props.keys()), d.EXTERNAL_REVIEW_FIELDS)
        self.assertEqual(set(ext_req), d.EXTERNAL_REVIEW_FIELDS)
        for nullable_key in d.EXTERNAL_REVIEW_FIELDS - {'status', 'usable_receipt'}:
            self.assertTrue(
                "'null'" in ext_props[nullable_key] or '"null"' in ext_props[nullable_key],
                f'nullable type for {nullable_key} must quote null as a string type name: {ext_props[nullable_key]}',
            )
        status_enum = [x.strip().strip("'\"") for x in ext_props['status'].split('enum: [', 1)[1].split(']', 1)[0].split(',')]
        self.assertEqual(status_enum, list(d.EXTERNAL_REVIEW_STATUSES))
        fc_enum_raw = [x.strip() for x in ext_props['failure_class'].split('enum: [', 1)[1].split(']', 1)[0].split(',')]
        self.assertEqual(fc_enum_raw, [*d.EXTERNAL_REVIEW_FAILURE_CLASSES, 'null'])

    def test_completed_rejects_failure_fields_and_invalid_acpx_exit_but_allows_exit_5_with_valid_receipt(self):
        _, sha = self.start_code_review()
        for bad_ext, pattern in [
            (
                {'status': 'completed', 'usable_receipt': True, 'failure_reason': 'denied'},
                'cannot carry a failure_reason',
            ),
            (
                {'status': 'completed', 'usable_receipt': True, 'failure_class': 'permission_denied'},
                'cannot carry a failure_class',
            ),
            (
                {'status': 'completed', 'usable_receipt': True, 'acpx_exit': 1},
                'cannot carry a non-zero acpx_exit',
            ),
            (
                {'status': 'completed', 'usable_receipt': True, 'acpx_exit': 5},
                'requires acp_outcome=end_turn and positive message_chunks',
            ),
            (
                {'status': 'completed', 'usable_receipt': True, 'acp_outcome': 'end_turn', 'acpx_exit': 5},
                'requires acp_outcome=end_turn and positive message_chunks',
            ),
            (
                {'status': 'completed', 'usable_receipt': True, 'acp_outcome': 'end_turn', 'message_chunks': None},
                'with ACP telemetry requires acp_outcome=end_turn and positive message_chunks',
            ),
            (
                {'status': 'completed', 'usable_receipt': True, 'acp_outcome': 'end_turn', 'acpx_exit': 0, 'message_chunks': 1, 'permission_category': 'execute'},
                'cannot carry permission_category without acpx_exit=5',
            ),
            (
                {'status': 'failed', 'usable_receipt': False, 'failure_class': 'none', 'failure_reason': 'some reason'},
                'cannot carry failure_class=none',
            ),
            (
                {'status': 'local_fallback', 'usable_receipt': False, 'failure_class': 'none', 'failure_reason': 'some reason'},
                'cannot carry failure_class=none',
            ),
        ]:
            with self.subTest(bad_ext=bad_ext):
                with self.assertRaisesRegex(ValueError, pattern):
                    d.review_receipt('code', sha, self.report(external_review=bad_ext))
                d.file_for('recovery').unlink()

        # Matching ce-code-review: end_turn + exit 5 + positive chunks + usable receipt is valid.
        valid_exit5 = {
            'status': 'completed',
            'usable_receipt': True,
            'provider': 'codex',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 1,
        }
        receipt = d.review_receipt('code', sha, self.report(external_review=valid_exit5))
        self.assertEqual(d.review_action(sha, receipt), 'clean')

    def test_not_run_rejects_failure_or_execution_telemetry_and_accepts_clean_not_run(self):
        _, sha = self.start_code_review()
        for bad_ext, pattern in [
            ({'status': 'not_run', 'usable_receipt': True}, 'cannot claim usable_receipt=true'),
            ({'status': 'not_run', 'usable_receipt': False, 'failure_class': 'permission_denied'}, 'cannot carry a failure_class'),
            ({'status': 'not_run', 'usable_receipt': False, 'failure_reason': 'denied'}, 'cannot carry a failure_reason'),
            ({'status': 'not_run', 'usable_receipt': False, 'acp_outcome': 'end_turn'}, 'cannot carry acp_outcome'),
            ({'status': 'not_run', 'usable_receipt': False, 'acpx_exit': 5}, 'cannot carry acpx_exit'),
            ({'status': 'not_run', 'usable_receipt': False, 'message_chunks': 0}, 'cannot carry message_chunks'),
            ({'status': 'not_run', 'usable_receipt': False, 'permission_category': 'unknown'}, 'cannot carry permission_category'),
        ]:
            with self.subTest(bad_ext=bad_ext):
                with self.assertRaisesRegex(ValueError, pattern):
                    d.review_receipt('code', sha, self.report(external_review=bad_ext))
                d.file_for('recovery').unlink()

        clean_not_run = {
            'status': 'not_run',
            'usable_receipt': False,
            'coverage_note': 'cross-model peer disabled by config',
        }
        receipt = d.review_receipt('code', sha, self.report(external_review=clean_not_run))
        self.assertEqual(d.review_action(sha, receipt), 'clean')
        journal = d.code_journal().read_text()
        self.assertIn('External review: not_run (usable_receipt=false; note=cross-model peer disabled by config)', journal)

    def test_strict_mode_null_optional_fields_accepted_while_required_nulls_and_bad_types_rejected(self):
        import plan_acceptance as pa

        _, sha = self.start_code_review()
        # Codex strict mode requires every property to be present, with null for omitted optional fields.
        null_optionals = {
            'provider': None,
            'route': None,
            'failure_class': None,
            'failure_reason': None,
            'acp_outcome': None,
            'acpx_exit': None,
            'message_chunks': None,
            'permission_category': None,
            'coverage_note': None,
        }
        # 1. external_review: null is treated as omitted.
        r_null = self.report(external_review=None)
        pa.semantic_report(d, r_null)
        self.assertEqual(d.review_receipt('code', sha, r_null), r_null)

        # 2. not_run with all 9 optional fields set to null is accepted cleanly.
        r_not_run = self.report(external_review={'status': 'not_run', 'usable_receipt': False, **null_optionals})
        pa.semantic_report(d, r_not_run)
        self.assertEqual(d.review_receipt('code', sha, r_not_run), r_not_run)

        # 3. Recovery replay treats omitted optional fields and strict-mode null optional fields as equal.
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
        }
        with self.assertRaisesRegex(ValueError, 'external review failed without usable receipt'):
            d.review_receipt('code', sha, self.report(coverage_complete=False, external_review=failed_ext))
        token = d.recovery_context()
        supplied = self.report(external_review={
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
        })
        d.supply_review(token, supplied)
        replayed_strict = self.report(external_review={
            **null_optionals,
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
        })
        effective = d.review_receipt('code', sha, replayed_strict)
        self.assertEqual(effective['_recovery_token'], token)
        self.assertEqual(d.review_action(sha, effective), 'clean')
        self.assertIn('External review: 本地替代，未获独立跨模型回执', d.code_journal().read_text())

        # 3b. Top-level external_review=None replay matches omitted external_review on plan finish.
        d.file_for('clean').unlink(missing_ok=True)
        d.file_for('code-commit').unlink(missing_ok=True)
        d.file_for('recovery').unlink(missing_ok=True)
        d.file_for('replacement').unlink(missing_ok=True)
        sha = d.begin('code')

        # 4. Null on required fields, unknown keys (even with null), or wrong non-null types are rejected.
        for bad_ext, pattern in [
            ('not-an-object', 'must be a JSON object'),
            ({'status': None, 'usable_receipt': False}, 'invalid external_review status'),
            ({'status': 'completed', 'usable_receipt': None}, 'usable_receipt must be a boolean'),
            ({'status': 'completed', 'usable_receipt': True, 'unexpected': None}, 'unexpected external_review fields'),
            ({'status': 'completed', 'usable_receipt': True, 'provider': 123}, 'external_review.provider must be a string'),
            ({'status': 'completed', 'usable_receipt': True, 'acpx_exit': True}, 'external_review.acpx_exit must be an integer'),
            ({'status': 'completed', 'usable_receipt': True, 'message_chunks': -1}, 'external_review.message_chunks must be a non-negative integer'),
            ({'status': 'completed', 'usable_receipt': True, 'failure_class': 'bogus'}, 'invalid external_review failure_class'),
        ]:
            with self.subTest(bad_ext=bad_ext):
                bad_report = self.report(external_review=bad_ext)
                with self.assertRaisesRegex(ValueError, pattern):
                    d.review_receipt('code', sha, bad_report)
                with self.assertRaisesRegex(ValueError, pattern):
                    pa.semantic_report(d, bad_report)
                tok = d.recovery_context()
                with self.assertRaisesRegex(ValueError, pattern):
                    d.supply_review(tok, bad_report)
                d.file_for('recovery').unlink()

    def test_failed_external_review_with_coverage_complete_false_preserves_classified_reason_on_plan(self):
        sha = d.begin('plan')
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        }
        with self.assertRaisesRegex(ValueError, 'external review failed without usable receipt: permission denied without usable receipt'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False, external_review=failed_ext))
        ctx = d.acceptance_context()
        self.assertEqual(ctx['review']['origin'], 'stopped plan review receipt')
        self.assertEqual(ctx['review']['report']['external_review'], failed_ext)
        self.assertNotIn('token', ctx)
        with self.assertRaisesRegex(ValueError, 'permission or safety refusal'):
            d.accept_plan('stale', 'attempted acceptance', 'maintainer', 'agent')
        self.assertFalse(d.file_for('acceptance').exists())

    def test_plan_review_local_fallback_records_external_review_in_journal(self):
        sha = d.begin('plan')
        fallback_ext = {
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': 'end_turn',
            'acpx_exit': 5,
            'message_chunks': 0,
            'permission_category': 'unknown',
        }
        report = self.report(external_review=fallback_ext)
        receipt = d.review_receipt('plan', sha, report)
        self.assertEqual(d.finish('plan', sha, receipt), 'clean')
        plan_journal = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        self.assertIn('External review: 本地替代，未获独立跨模型回执', plan_journal)
        self.assertIn('failure_class=permission_denied', plan_journal)

    def test_plan_review_failed_external_review_accepted_by_human_writes_failed_status_to_journal(self):
        sha = d.begin('plan')
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'preflight_unavailable',
            'failure_reason': 'no different-provider peer reachable',
            'message_chunks': None,
        }
        with self.assertRaisesRegex(ValueError, 'external review failed without usable receipt'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False, external_review=failed_ext))
        ctx = d.acceptance_context()
        d.accept_plan(ctx['token'], 'accepting risk despite failed external review', 'maintainer', 'agent')
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        plan_journal = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        self.assertIn('External review: failed (provider=antigravity; usable_receipt=false; failure_class=preflight_unavailable', plan_journal)
        self.assertIn('reason=no different-provider peer reachable', plan_journal)

    def test_plan_recovery_replay_with_strict_mode_nulls_commits_cleanly(self):
        sha = d.begin('plan')
        failed_ext = {
            'status': 'failed',
            'usable_receipt': False,
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
        }
        with self.assertRaisesRegex(ValueError, 'external review failed without usable receipt'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False, external_review=failed_ext))
        token = d.recovery_context()
        supplied = self.report(external_review={
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
        })
        d.supply_review(token, supplied)
        replayed_strict = self.report(external_review={
            'status': 'local_fallback',
            'usable_receipt': False,
            'provider': 'antigravity',
            'route': None,
            'failure_class': 'permission_denied',
            'failure_reason': 'permission denied without usable receipt',
            'acp_outcome': None,
            'acpx_exit': None,
            'message_chunks': None,
            'permission_category': None,
            'coverage_note': None,
        })
        effective = d.review_receipt('plan', sha, replayed_strict)
        self.assertEqual(d.finish('plan', sha, effective), 'clean')
        plan_journal = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        self.assertIn('External review: 本地替代，未获独立跨模型回执', plan_journal)
        self.assertIn('reason=permission denied without usable receipt', plan_journal)

    def test_plan_recovery_replay_normalizes_top_level_external_review_null_to_omitted(self):
        sha = d.begin('plan')
        with self.assertRaisesRegex(ValueError, 'review incomplete or blocked'):
            d.review_receipt('plan', sha, self.report(coverage_complete=False, external_review=None))
        token = d.recovery_context()
        d.supply_review(token, self.report())
        effective = d.review_receipt('plan', sha, self.report(external_review=None))
        self.assertEqual(d.finish('plan', sha, effective), 'clean')
        plan_journal = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        self.assertNotIn('External review:', plan_journal)

    def test_strict_peer_policy_missing_or_underspecified_primary_route_is_semantic_plan_review_stop(self):
        import provider_route as pr
        import workflow_config as wc

        self.assertIn(pr.PEER_POLICY_PRIMARY_ROUTE, pr.PEER_POLICY_REJECTION_REASONS)
        sha = d.begin('plan')
        peer_ok = {'status': 'completed', 'usable_receipt': True, 'provider': 'codex'}
        with patch.object(pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}):
            # Negative 1: unswitched strict run with no resolvable primary execution route fails closed
            # AND remains recognizable by acceptance_context() as a semantic review stop.
            with patch.object(pr, '_primary_execution_route', return_value=None), \
                 patch.object(wc, 'read_pinned_route', return_value={}):
                with self.assertRaisesRegex(ValueError, pr.PEER_POLICY_PRIMARY_ROUTE):
                    d.review_receipt('plan', sha, self.report(external_review=peer_ok))
            ctx = d.acceptance_context()
            self.assertEqual(ctx['review']['origin'], 'stopped plan review receipt')
            self.assertIn('token', ctx)

            # Negative 2: underspecified generic router as primary execution route is also rejected.
            d.file_for('recovery').unlink()
            with patch.object(pr, '_primary_execution_route', return_value={'provider': 'pi'}), \
                 patch.object(wc, 'read_pinned_route', return_value={}):
                with self.assertRaisesRegex(ValueError, pr.PEER_POLICY_PRIMARY_ROUTE):
                    d.review_receipt('plan', sha, self.report(external_review=peer_ok))

            # Positive: concrete independent primary route allows the completed peer receipt.
            d.file_for('recovery').unlink()
            with patch.object(pr, '_primary_execution_route', return_value={'provider': 'claude', 'model': 'claude-opus-4-6'}):
                receipt = d.review_receipt('plan', sha, self.report(external_review=peer_ok))
        self.assertEqual(d.finish('plan', sha, receipt), 'clean')

    def test_strict_peer_policy_archon_lookup_failure_preserves_cause_and_is_not_semantic_stop(self):
        import acceptance_cli as acli
        import provider_route as pr
        import workflow_config as wc

        sha = d.begin('plan')
        self.assertTrue(d.file_for('run').exists())
        peer_ok = {'status': 'completed', 'usable_receipt': True, 'provider': 'codex'}

        # Unswitched strict run: Archon ValueError (non-zero exit/timeout) and OSError fail closed
        # with the cause preserved, record recovery, and are NOT PEER_POLICY_PRIMARY_ROUTE semantic stops.
        for boom, cause_re in (
            (ValueError('Archon lookup timed out'), r'cannot verify the review execution route: Archon lookup timed out'),
            (OSError('archon binary unavailable'), r'cannot verify the review execution route: archon binary unavailable'),
        ):
            with self.subTest(boom=type(boom).__name__):
                d.file_for('recovery').unlink(missing_ok=True)
                with patch.object(pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}), \
                     patch.object(wc, 'read_pinned_route', return_value={}), \
                     patch.object(acli, 'archon', side_effect=boom):
                    with self.assertRaisesRegex(ValueError, cause_re):
                        d.review_receipt('plan', sha, self.report(external_review=peer_ok))
                    self.assertTrue(d.file_for('recovery').exists())
                    rec_reason = d.load('recovery')['reason']
                    self.assertRegex(rec_reason, cause_re)
                    self.assertNotIn(rec_reason, pr.PEER_POLICY_REJECTION_REASONS)
                    with self.assertRaisesRegex(ValueError, 'not a semantic review stop'):
                        d.acceptance_context()

        # Negative: run ID / workspace mismatch from Archon also fails closed as route verification error.
        d.file_for('recovery').unlink(missing_ok=True)
        with patch.object(pr, '_read_ce_peer_config', return_value={'require_independent_peer': True}), \
             patch.object(wc, 'read_pinned_route', return_value={}), \
             patch.object(acli, 'archon', return_value={'id': 'other', 'workflow_name': 'execute-plan', 'working_path': '/elsewhere'}):
            with self.assertRaisesRegex(ValueError, 'cannot verify the review execution route'):
                d.review_receipt('plan', sha, self.report(external_review=peer_ok))

        # Adopted strict run: active_route_context -> _adopted_execution_route also catches ValueError/OSError
        # cleanly as ValueError (recording recovery) instead of crashing unhandled.
        d.file_for('recovery').unlink(missing_ok=True)
        d.store('adoption', {'id': 'a' * 24, 'require_independent_peer': True, 'active': None})
        with patch.object(wc, 'read_pinned_route', return_value={}), \
             patch.object(acli, 'archon', side_effect=OSError('daemon down')):
            with self.assertRaisesRegex(ValueError, 'cannot verify the review execution route: daemon down'):
                d.review_receipt('plan', sha, self.report(external_review=peer_ok))
            self.assertTrue(d.file_for('recovery').exists())
            rec_reason = d.load('recovery')['reason']
            self.assertIn('cannot verify the review execution route: daemon down', rec_reason)
            self.assertNotIn(rec_reason, pr.PEER_POLICY_REJECTION_REASONS)

    def test_switched_same_family_peer_allowed_and_annotated_unless_strict(self):
        d.store('switch', {
            'switch_id': '1' * 24,
            'resolved_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            'peer_eligibility': {'require_independent_peer': False},
        })
        same_family = self.report(external_review={
            'status': 'completed',
            'usable_receipt': True,
            'provider': 'antigravity',
            'route': 'antigravity',
        })
        # Missing ID, generic router, failed, and unusable receipts remain rejected even without strict policy.
        for bad_ext, pattern in (
            ({'status': 'completed', 'usable_receipt': True}, 'must identify peer'),
            ({'status': 'completed', 'usable_receipt': True, 'provider': 'pi'}, 'generic router'),
            ({'status': 'completed', 'usable_receipt': True, 'provider': 'custom'}, 'generic router'),
            ({'status': 'completed', 'usable_receipt': False, 'provider': 'antigravity'}, 'without a usable receipt'),
            ({'status': 'failed', 'usable_receipt': False, 'provider': 'antigravity', 'failure_reason': 'down'}, 'external review failed'),
        ):
            with self.subTest(bad_ext=bad_ext), self.assertRaisesRegex(ValueError, pattern):
                d.validate_report(self.report(external_review=bad_ext))

        # Without require_independent_peer, same-family completed peer passes and records the non-independent note.
        sha = d.begin('plan')
        effective = d.review_receipt('plan', sha, same_family)
        self.assertEqual(d.finish('plan', sha, effective), 'clean')
        plan_journal = self.plan.with_name(self.plan.stem + '-review.md').read_text()
        self.assertIn(
            f'External review: {d.SAME_FAMILY_PEER_NOTE} (status=completed; provider=antigravity; route=antigravity; usable_receipt=true)',
            plan_journal,
        )

        # Enabling require_independent_peer in CE config rejects the same coinciding receipt
        # and does not advise local_fallback under strict policy.
        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\nrequire_independent_peer: true\n')
        with self.assertRaises(ValueError) as ctx:
            d.validate_report(same_family)
        self.assertIn('coincides with active execution route', str(ctx.exception))
        self.assertIn('genuinely independent peer or stop/fail', str(ctx.exception))
        self.assertNotIn('local_fallback', str(ctx.exception))

    def test_external_review_coincides_pinned_route_fallback_and_generic_router_guard(self):
        pinned = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}
        same_ext = {'status': 'completed', 'usable_receipt': True, 'provider': 'antigravity', 'route': 'antigravity'}
        indep_ext = {'status': 'completed', 'usable_receipt': True, 'provider': 'claude', 'route': 'claude/claude-opus-4'}

        with patch.object(d.pr.wc, 'read_pinned_route', return_value=pinned):
            # Positive: unswitched run with pinned workflow route flags same-family completed receipt.
            self.assertTrue(d.pr.external_review_coincides(d, same_ext))
            same_line = d.format_external_review(self.report(external_review=same_ext))
            self.assertIn(f'External review: {d.SAME_FAMILY_PEER_NOTE} (status=completed;', same_line)

            # Negative: independent peer, opaque generic routers, unidentified peer, and non-completed/unusable receipts do not trigger the same-family label.
            for ext in (
                indep_ext,
                {'status': 'completed', 'usable_receipt': True, 'provider': 'pi', 'route': None},
                {'status': 'completed', 'usable_receipt': True, 'provider': 'custom', 'route': None},
                {'status': 'completed', 'usable_receipt': True, 'provider': None, 'route': None},
                {'status': 'completed', 'usable_receipt': False, 'provider': 'antigravity', 'route': 'antigravity'},
                {'status': 'failed', 'usable_receipt': False, 'provider': 'antigravity', 'route': 'antigravity'},
            ):
                with self.subTest(ext=ext):
                    self.assertFalse(d.pr.external_review_coincides(d, ext))
                    line = d.format_external_review(self.report(external_review=ext))
                    self.assertNotIn(d.SAME_FAMILY_PEER_NOTE, line)

            # Negative: explicit unknown historical route_context does not fall back to read_pinned_route.
            self.assertFalse(d.pr.external_review_coincides(d, same_ext, route_context=(None, {}, False)))

        # Unreadable or empty pinned route falls back cleanly to False without raising.
        for side_effect in (({'provider': None, 'model': None},), (OSError('missing'),), (ValueError('bad yaml'),)):
            with self.subTest(side_effect=side_effect):
                if isinstance(side_effect[0], dict):
                    ctx_patch = patch.object(d.pr.wc, 'read_pinned_route', return_value=side_effect[0])
                else:
                    ctx_patch = patch.object(d.pr.wc, 'read_pinned_route', side_effect=side_effect[0])
                with ctx_patch:
                    self.assertFalse(d.pr.external_review_coincides(d, same_ext))
                    line = d.format_external_review(self.report(external_review=same_ext))
                    self.assertTrue(line.startswith('External review: completed ('))
                    self.assertNotIn(d.SAME_FAMILY_PEER_NOTE, line)

    def test_stage_switch_note_respects_strengthened_ce_peer_policy(self):
        # 1. Active switch artifact: non-strict initially, then strengthened via .compound-engineering/config.yaml.
        d.store('switch', {
            'switch_id': '1' * 24,
            'resolved_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra'},
            'peer_eligibility': {'coincides_with_primary': True, 'require_independent_peer': False},
        })
        permissive_note = d.pr.stage_switch_note(d, 'code_review')
        self.assertIn('Same-family external review is allowed', permissive_note)
        self.assertIn(d.SAME_FAMILY_PEER_NOTE, permissive_note)

        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\nrequire_independent_peer: true\n')
        strict_note = d.pr.stage_switch_note(d, 'code_review')
        self.assertIn('independent cross-model coverage is mandatory', strict_note)
        self.assertNotIn('Same-family external review is allowed', strict_note)

        # 2. Inherited continuation artifact (without switch artifact): also honors CE config strengthening.
        d.file_for('switch').unlink()
        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\n')
        d.store('continuation', {
            'inherited_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
            'inherited_peer_eligibility': {'coincides_with_primary': True, 'require_independent_peer': False},
            'inherited_route_lineage': {'switch_id': '2' * 24},
        })
        inh_permissive = d.pr.stage_switch_note(d, 'plan_review')
        self.assertIn('Same-family external review is allowed', inh_permissive)
        self.assertIn(d.SAME_FAMILY_PEER_NOTE, inh_permissive)

        Path(d.CE_CONFIG).write_text('docs_root: docs/dev\nrequire_independent_peer: true\n')
        inh_strict = d.pr.stage_switch_note(d, 'plan_review')
        self.assertIn('independent cross-model coverage is mandatory', inh_strict)
        self.assertNotIn('Same-family external review is allowed', inh_strict)

    def test_opaque_generic_router_guidance_aligns_with_validator_and_identifies_same_family_router(self):
        # Shared constant single source of truth across provider_route and execute_plan.
        self.assertIs(d.SAME_FAMILY_PEER_NOTE, d.pr.SAME_FAMILY_PEER_NOTE)

        new_route = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}

        # Positive: opaque generic routers (pi/custom without underlying vendor/model) must not be told to proceed
        # as allowed same-family receipts; guidance must align with validate_switched_external_review's rejection.
        for opaque_peer in (
            {'provider': 'pi', 'model': None},
            {'provider': None, 'model': 'custom'},
        ):
            with self.subTest(opaque_peer=opaque_peer):
                elig = d.pr.assess_peer_eligibility(
                    new_route, ce_peer={**opaque_peer, 'require_independent_peer': False},
                )
                self.assertEqual(elig['status'], 'reassess_required')
                self.assertTrue(elig['coincides_with_primary'])
                self.assertIn('opaque generic-router receipts remain rejected', elig['reason'])
                self.assertIn('external_review.route', elig['reason'])
                self.assertIn(d.SAME_FAMILY_PEER_NOTE, elig['reason'])
                self.assertNotIn('or proceed knowing', elig['reason'])

                # Active switch prompt note mirrors the opaque generic-router rejection guidance.
                d.store('switch', {
                    'switch_id': '3' * 24,
                    'resolved_route': new_route,
                    'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra'},
                    'peer_eligibility': elig,
                })
                sw_note = d.pr.stage_switch_note(d, 'code_review')
                self.assertIn('Opaque generic-router receipts remain rejected', sw_note)
                self.assertIn('external_review.route', sw_note)
                self.assertIn(d.SAME_FAMILY_PEER_NOTE, sw_note)
                self.assertNotIn('Same-family external review is allowed', sw_note)
                with self.assertRaisesRegex(ValueError, 'generic router'):
                    d.validate_report(self.report(external_review={
                        'status': 'completed',
                        'usable_receipt': True,
                        'provider': opaque_peer['provider'] or opaque_peer['model'],
                        'route': None,
                    }))

                # Inherited continuation prompt note also emits opaque generic-router guidance.
                d.file_for('switch').unlink()
                d.store('continuation', {
                    'inherited_route': new_route,
                    'inherited_peer_eligibility': elig,
                    'inherited_route_lineage': {'switch_id': '4' * 24},
                })
                cont_note = d.pr.stage_switch_note(d, 'plan_review')
                self.assertIn('Opaque generic-router receipts remain rejected', cont_note)
                self.assertIn('external_review.route', cont_note)
                self.assertNotIn('Same-family external review is allowed', cont_note)

                # Enabling strict policy upgrades the opaque generic-router alert to mandatory independence.
                Path(d.CE_CONFIG).write_text('docs_root: docs/dev\nrequire_independent_peer: true\n')
                strict_cont_note = d.pr.stage_switch_note(d, 'plan_review')
                self.assertIn('independent cross-model coverage is mandatory', strict_cont_note)
                self.assertNotIn('Opaque generic-router receipts remain rejected', strict_cont_note)
                Path(d.CE_CONFIG).write_text('docs_root: docs/dev\n')
                d.file_for('continuation').unlink()

        # Negative: identified same-family generic router (pi + google/gemini-2.5-pro) and non-generic same-family
        # peer keep the permissive same-family guidance and pass validation with the non-independent journal label.
        for identified_peer in (
            {'provider': 'pi', 'model': 'google/gemini-2.5-pro'},
            {'provider': 'antigravity', 'model': None},
        ):
            with self.subTest(identified_peer=identified_peer):
                elig = d.pr.assess_peer_eligibility(
                    new_route, ce_peer={**identified_peer, 'require_independent_peer': False},
                )
                self.assertEqual(elig['status'], 'reassess_required')
                self.assertIn('or proceed knowing same-family peer receipts will be recorded as non-independent', elig['reason'])
                self.assertNotIn('opaque generic-router receipts remain rejected', elig['reason'])
                d.store('switch', {
                    'switch_id': '5' * 24,
                    'resolved_route': new_route,
                    'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra'},
                    'peer_eligibility': elig,
                })
                note = d.pr.stage_switch_note(d, 'code_review')
                self.assertIn('Same-family external review is allowed', note)
                self.assertIn(d.SAME_FAMILY_PEER_NOTE, note)
                self.assertNotIn('Opaque generic-router receipts remain rejected', note)

        # End-to-end check: generic router disclosing a same-family underlying route is accepted and annotated.
        d.store('switch', {
            'switch_id': '6' * 24,
            'resolved_route': new_route,
            'peer_eligibility': {'require_independent_peer': False},
        })
        disclosed_same = self.report(external_review={
            'status': 'completed',
            'usable_receipt': True,
            'provider': 'pi',
            'route': 'google/gemini-2.5-pro',
        })
        d.validate_report(disclosed_same)
        line = d.format_external_review(disclosed_same)
        self.assertIn(f'External review: {d.SAME_FAMILY_PEER_NOTE} (status=completed; provider=pi; route=google/gemini-2.5-pro;', line)

    def test_recovery_external_review_preserves_generic_router_route_for_peer_eligibility(self):
        new_route = {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'}

        # 1. Identified same-family generic router in recovery -> coinciding non-opaque with permissive guidance.
        same_elig = d.pr.assess_peer_eligibility(
            new_route,
            ce_peer={},
            recovery={'external_review': {'provider': 'pi', 'route': 'google/gemini-2.5-pro'}},
        )
        self.assertEqual(same_elig['status'], 'reassess_required')
        self.assertTrue(same_elig['coincides_with_primary'])
        self.assertFalse(same_elig['independent'])
        self.assertEqual(
            same_elig['configured_peer'],
            {'provider': 'pi', 'model': 'google/gemini-2.5-pro', 'source': 'recovery_external_review'},
        )
        self.assertIn(d.SAME_FAMILY_PEER_NOTE, same_elig['reason'])
        self.assertNotIn('opaque generic-router receipts remain rejected', same_elig['reason'])
        d.store('switch', {
            'switch_id': '7' * 24,
            'resolved_route': new_route,
            'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra'},
            'peer_eligibility': same_elig,
        })
        same_note = d.pr.stage_switch_note(d, 'code_review')
        self.assertIn('Same-family external review is allowed', same_note)
        self.assertIn(d.SAME_FAMILY_PEER_NOTE, same_note)
        self.assertNotIn('Opaque generic-router receipts remain rejected', same_note)

        # 2. Identified independent generic router in recovery -> independent, not coinciding/opaque.
        indep_elig = d.pr.assess_peer_eligibility(
            new_route,
            ce_peer={},
            recovery={'external_review': {'provider': 'pi', 'route': 'anthropic/claude-opus-4'}},
        )
        self.assertEqual(indep_elig['status'], 'independent')
        self.assertFalse(indep_elig['coincides_with_primary'])
        self.assertTrue(indep_elig['independent'])
        self.assertFalse(indep_elig['alternatives_needed'])
        self.assertEqual(
            indep_elig['configured_peer'],
            {'provider': 'pi', 'model': 'anthropic/claude-opus-4', 'source': 'recovery_external_review'},
        )

        # 3. Opaque generic router in recovery (route=None) -> still coincides with opaque-router rejection guidance.
        opaque_elig = d.pr.assess_peer_eligibility(
            new_route,
            ce_peer={},
            recovery={'external_review': {'provider': 'pi', 'route': None}},
        )
        self.assertEqual(opaque_elig['status'], 'reassess_required')
        self.assertTrue(opaque_elig['coincides_with_primary'])
        self.assertFalse(opaque_elig['independent'])
        self.assertEqual(
            opaque_elig['configured_peer'],
            {'provider': 'pi', 'model': None, 'source': 'recovery_external_review'},
        )
        self.assertIn('opaque generic-router receipts remain rejected', opaque_elig['reason'])
        d.store('switch', {
            'switch_id': '8' * 24,
            'resolved_route': new_route,
            'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra'},
            'peer_eligibility': opaque_elig,
        })
        opaque_note = d.pr.stage_switch_note(d, 'code_review')
        self.assertIn('Opaque generic-router receipts remain rejected', opaque_note)
        self.assertNotIn('Same-family external review is allowed', opaque_note)

        # 4. Route-only recovery (provider=None) preserves existing route-only behavior.
        route_only_elig = d.pr.assess_peer_eligibility(
            new_route,
            ce_peer={},
            recovery={'external_review': {'provider': None, 'route': 'claude/claude-opus-4'}},
        )
        self.assertEqual(route_only_elig['status'], 'independent')
        self.assertFalse(route_only_elig['coincides_with_primary'])
        self.assertTrue(route_only_elig['independent'])
        self.assertEqual(
            route_only_elig['configured_peer'],
            {'provider': 'claude/claude-opus-4', 'model': None, 'source': 'recovery_external_review'},
        )


if __name__ == '__main__':
    unittest.main()
