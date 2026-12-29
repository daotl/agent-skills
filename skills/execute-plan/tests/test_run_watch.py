"""Unit and real-Archon detached-run tests for run_watch (inspect-run / watch-run)."""
import json
import os
from pathlib import Path
import queue
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import execute_plan as d
import run_watch as rw
import stage_blockers as sb
from fixture_env import isolate_fixture_env

RUN_ID = '11111111-1111-4111-8111-111111111111'


def _make_run_record(root, *, status='failed', first_failed_node=None, node_error='',
                     failure_kind='bash_exit', working_path=None, workflow_name='execute-plan',
                     metadata=None, extra_nodes=None, completed_at='2026-12-14T13:00:00.000Z',
                     terminal_record='default'):
    artifacts = root / 'artifacts' / 'runs' / RUN_ID
    artifacts.mkdir(parents=True, exist_ok=True)
    worktree = Path(working_path) if working_path is not None else (root / 'worktree')
    if working_path is None:
        worktree.mkdir(parents=True, exist_ok=True)
    nodes = []
    if first_failed_node:
        if '.' in first_failed_node:
            parent = first_failed_node.split('.', 1)[0]
            nodes.append({'node_id': parent, 'state': 'failed', 'failure_kind': 'child_failed', 'error': 'child failed'})
        nodes.append({'node_id': first_failed_node, 'state': 'failed', 'failure_kind': failure_kind, 'error': node_error})
    if extra_nodes:
        nodes.extend(extra_nodes)
    if terminal_record == 'default':
        record = None
        if status in ('failed', 'completed', 'cancelled'):
            record = {
                'run_id': RUN_ID,
                'status': status,
                'first_failed_node': first_failed_node,
                'nodes': nodes,
                'artifacts': {'root': str(artifacts)},
            }
    else:
        record = terminal_record
    run = {
        'id': RUN_ID,
        'workflow_name': workflow_name,
        'status': status,
        'working_path': str(worktree) if working_path is None else working_path,
        'output_root': str(root),
        'completed_at': completed_at if status in ('failed', 'completed', 'cancelled') else None,
        'metadata': metadata if metadata is not None else {
            'inputs': {'plan': 'docs/plans/example-plan.md', 'rev': 'a' * 40},
        },
        'terminal_record': record,
    }
    return run, artifacts


def artifacts_path(root, name='execute-plan-recovery.json'):
    return root / 'artifacts' / 'runs' / RUN_ID / name


class RunWatchUnitTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, clear=False))
        isolate_fixture_env(os.environ)
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()

    def _inspect(self, run, *, wait_event=None):
        def fake_archon(*args):
            self.assertEqual(args, ('workflow', 'get', RUN_ID, '--verbose'))
            return run
        return rw.inspect_run(RUN_ID, wait_event=wait_event, archon_fn=fake_archon)

    def test_adoption_receipt_failure_guidance_uses_the_blocker_and_legacy_failure(self):
        error = "U2: existing_tests_inspected path 'test_module.py::test_case' does not exist"
        run, artifacts = _make_run_record(
            self.tmp, first_failed_node='adoption_verified', failure_kind='exec_failed', node_error=error,
            extra_nodes=[{'node_id': 'adoption_evidence', 'state': 'completed'}],
        )
        retry_command = f'resume-stage --from adoption_evidence --run {RUN_ID}'
        self.assertIn(retry_command, ' '.join(self._inspect(run)['recovery_options']))

        blocker_path = artifacts / 'execute-plan-stage-blocker.json'
        node = run['terminal_record']['nodes'][0]
        node['error'] = f'adoption evidence receipt rejected; stage=adoption_verified; module=U2; attempt=1; diagnostics={blocker_path}'
        for resume_from, advice in [('adoption_evidence', retry_command), ('unknown_state', 'retry is exhausted')]:
            with self.subTest(resume_from=resume_from):
                blocker_path.write_text(json.dumps({
                    'stage': 'adoption_verified', 'status': 'blocked', 'category': 'missing_input',
                    'resume_from': resume_from, 'module': 'U2', 'reason': error, 'attempt': 1,
                }))
                out = self._inspect(run)
                self.assertEqual(out['technical_details']['stage_blocker']['resume_from'], resume_from)
                self.assertIn(advice, ' '.join(out['recovery_options']))
        node['error'] = node['error'].replace('attempt=1;', 'attempt=2;')
        self.assertNotIn('stage_blocker', self._inspect(run)['technical_details'])

    def test_cancelled_adoption_switch_points_to_its_parent(self):
        run, artifacts = _make_run_record(self.tmp, status='cancelled')
        parent = '22222222-2222-4222-8222-222222222222'
        worktree = Path(run['working_path'])
        subprocess.run(['git', 'init', '-q', str(worktree)], check=True)
        gitdir = worktree / '.git'
        sid = 'c' * 24
        directory = gitdir / rw.lr.SWITCH_DIR_NAME / sid
        runtime = directory / 'runtime'
        runtime.mkdir(parents=True)
        inputs = run['metadata']['inputs']
        inputs.update(switch=sid, home=str(runtime))
        run['metadata']['workflow_source'] = {'origin': str(runtime / 'assets')}
        claim = rw.lr.parent_claim_path(gitdir, rw.lr.SWITCH_DIR_NAME, parent)
        claim.parent.mkdir()
        claim.write_text(json.dumps({'switch_id': sid, 'token': 'bound'}))
        (directory / 'record.json').write_text(json.dumps({
            'switch_id': sid, 'parent_run_id': parent, 'token': 'bound', 'plan': inputs['plan'],
            'rev': inputs['rev'], 'adoption_resume': {'receipt_retry': 'bad proof'},
        }))
        # No run switch artifact exists yet: intake never finished.
        self.assertFalse((artifacts / 'execute-plan-switch.json').exists())
        out = rw.inspect_run(RUN_ID, archon_fn=lambda *_: run, logs_fn=lambda _: '')
        self.assertEqual(out['notification_kind'], 'cancelled')
        self.assertIn(f'parent `{parent}`', out['recovery_options'][0])
        self.assertNotIn('starting a linked jump', out['recovery_options'][0])
        def assert_unverifiable():
            guidance = ' '.join(self._inspect(run)['recovery_options'])
            self.assertNotIn(parent, guidance)
            self.assertIn('do not resume this child', guidance)
        run['metadata']['workflow_source']['origin'] = str(runtime / 'unrelated')
        assert_unverifiable()
        run['metadata']['workflow_source']['origin'] = str(runtime / 'assets')
        record = directory / 'record.json'
        bound = json.loads(record.read_text())
        record.write_text(json.dumps({**bound, 'rev': 'f' * 40}))
        assert_unverifiable()
        record.write_text('{incomplete')
        assert_unverifiable()
        record.write_text(json.dumps(bound))
        with patch.object(rw.lr, 'read_json_file', side_effect=FileNotFoundError('retired during read')):
            assert_unverifiable()
        record.unlink()
        assert_unverifiable()
        # Ordinary switches still show parent recovery when a verified routing mismatch is reported.
        record.write_text(json.dumps({**bound, 'adoption_resume': None}))
        (artifacts / 'execute-plan-switch.json').write_text(json.dumps({
            'switch_id': sid, 'parent_run_id': parent, 'resolved_route': {'provider': 'pi', 'model': 'right'},
        }))
        wrong = json.dumps({'provider': 'pi', 'model': 'wrong', 'ok': True})
        def misrouted():
            return ' '.join(rw.inspect_run(RUN_ID, archon_fn=lambda *_: run, logs_fn=lambda _: wrong)['recovery_options'])
        self.assertIn(f'parent `{parent}`', misrouted())
        record.write_text(json.dumps({**bound, 'adoption_resume': None, 'parent_run_id': 12}))
        self.assertIn('Routing mismatch', misrouted())
        self.assertNotIn(f'parent `{parent}`', misrouted())
        record.write_text(json.dumps({**bound, 'adoption_resume': None}))
        read = rw.lr.read_json_file
        def retire_after_record_read(path, **kwargs):
            value = read(path, **kwargs)
            if path == record:
                (directory / 'rollback.json').write_bytes(claim.read_bytes())
                directory.rename(rw.lr.retired_switch_dir(gitdir, sid))
            return value
        with patch.object(rw.lr, 'read_json_file', side_effect=retire_after_record_read):
            self.assertNotIn(f'parent `{parent}`', misrouted())
        retired = rw.lr.retired_switch_dir(gitdir, sid)
        retired.rename(directory)
        def finish_retirement_after_claim_read(path, **kwargs):
            value = read(path, **kwargs)
            if path == claim:
                directory.rename(retired)
                claim.unlink()
                shutil.rmtree(retired)
            return value
        with patch.object(rw.lr, 'read_json_file', side_effect=finish_retirement_after_claim_read):
            self.assertNotIn(f'parent `{parent}`', misrouted())

    def test_watcher_reattaches_to_an_existing_adoption_retry(self):
        run, artifacts = _make_run_record(self.tmp, first_failed_node='adoption_evidence', node_error='quota exhausted')
        worktree = Path(run['working_path'])
        subprocess.run(['git', 'init', '-q', str(worktree)], check=True)
        gitdir = worktree / '.git'
        (artifacts / 'execute-plan-adoption.json').write_text('{"id":"fixture-adoption"}')
        (artifacts / 'execute-plan-run.json').write_text(json.dumps({
            'run_id': RUN_ID, 'workspace': str(worktree), 'git_dir': str(gitdir), 'artifacts_dir': str(artifacts),
        }))
        sid = 'c' * 24
        stored = gitdir / rw.lr.SWITCH_DIR_NAME / sid
        stored.mkdir(parents=True)
        claim = rw.lr.parent_claim_path(gitdir, rw.lr.SWITCH_DIR_NAME, RUN_ID)
        claim.parent.mkdir()
        claim.write_text(json.dumps({'switch_id': sid, 'token': 'fixture'}))
        (stored / 'record.json').write_text(json.dumps({'switch_id': sid, 'token': 'fixture', 'parent_run_id': RUN_ID,
            'adoption_resume': {'receipt_retry': 'bad proof'}}))
        self.assertIn('rerun the original parent command', self._inspect(run)['recovery_options'][0])
        child = '22222222-2222-4222-8222-222222222222'
        (stored / 'claimed-run.json').write_text(json.dumps({'run_id': child}))
        status = self._inspect(run)
        self.assertEqual(status['technical_details']['adoption_retry_dispatch']['child_run_id'], child)
        self.assertIn(f'watch child `{child}`', status['recovery_options'][0])

    def test_partial_fix_watch(self):
        run, artifacts = _make_run_record(self.tmp, status='failed', first_failed_node='modules.review_code.code_receipt',
                                          node_error='blocked review: inspect recovery artifact and supply a fresh review')
        recovery = dict(kind='code', generation='a' * 32, scope=dict(scope='U1'), report={})
        (artifacts / 'execute-plan-recovery.json').write_text(json.dumps(recovery))
        key = rw.rf.decision_key(recovery)
        decision = dict(context=dict(attempt=dict(run_id=RUN_ID)), **rw.rf.STATUS)
        (artifacts / f'execute-plan-{key}.json').write_text(json.dumps(decision))
        out = self._inspect(run)
        self.assertFalse(out['review_fixes']['advance_allowed'])
        self.assertEqual(out['review_fixes']['coverage'], 'incomplete')
        self.assertIn('workflow resume', out['recovery_options'][0])
        (artifacts / f'execute-plan-{key}-started.json').write_text(json.dumps(dict(token='started')))
        out = self._inspect(run)
        self.assertEqual(out['review_fixes']['phase'], 'started')
        self.assertIn('Do not dispatch', out['recovery_options'][0])
    def test_code_artifact_recovery_keeps_peer_outcome_separate(self):
        run, artifacts = _make_run_record(
            self.tmp, status='failed', first_failed_node='modules.review_code.code_receipt',
            node_error='blocked review: inspect recovery artifact and supply a fresh review',
        )
        (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'code', 'scope': {'scope': 'U1'}, 'ce_artifacts': {'scope_id': 'bound'},
            'report': {'artifact_failure': {'failure_class': 'artifact_incomplete'},
                       'external_review': {'status': 'completed', 'usable_receipt': True}},
        }), encoding='utf-8')
        out = self._inspect(run)
        details = out['technical_details']['recovery']
        self.assertEqual(details['artifact_failure_class'], 'artifact_incomplete')
        self.assertEqual(details['external_review']['status'], 'completed')
        self.assertIn('resume-review-artifacts', out['recovery_options'][0])

        replacement = {'token': 'supplied', 'report': {'coverage_complete': True, 'decisions': []}}
        (artifacts / 'execute-plan-replacement.json').write_text(json.dumps(replacement))
        advice = ' '.join(self._inspect(run)['recovery_options'])
        self.assertIn(f'archon workflow resume {RUN_ID}', advice)
        self.assertNotIn('review-artifacts', advice)
        self.assertNotIn('supply-review', advice)

    def test_nonselective_ce_guidance_distinguishes_new_and_active_runs(self):
        for change, command in [
            ({'report': {'artifact_failure': {'failure_class': 'artifact_write_denied'}}}, 'fresh-review-artifacts'),
            ({'patch_repair': 'new'}, 'fresh-review-artifacts'),
            ({'fresh_ce_run': {'scope_id': 'active'}}, 'record-review-failure'),
        ]:
            with self.subTest(change=change):
                options = rw._failure_recovery_options(
                    RUN_ID, 'modules.review_code.code_receipt', 'blocked review', None,
                    recovery_active={'kind': 'code', **change}, stage_blocker_active=None, has_decisions=False,
                )
                self.assertIn(command, options[0])
                self.assertIn('recovery-context', options[0])
                self.assertIn('supply-review', options[0])

    def test_stale_ce_replacement_guides_fresh_not_selective_review(self):
        options = rw._failure_recovery_options(
            RUN_ID, 'modules.review_code.code_receipt', 'review inputs changed; repeat recovery review', None,
            recovery_active={'kind': 'code', 'ce_artifacts': {'scope_id': 'prior'}}, replacement={'token': 'legacy'},
            stage_blocker_active=None, has_decisions=False,
        )
        self.assertIn('fresh-review-artifacts', options[0])
        self.assertNotIn('resume-review-artifacts', options[0])
        for extra in ({'has_decisions': True}, {'node_error': 'rate_limit quota exhausted'}):
            with self.subTest(**extra):
                opts = rw._failure_recovery_options(
                    RUN_ID, 'modules.review_code.code_receipt', extra.get('node_error', 'review failed'), None,
                    recovery_active={'kind': 'code'}, replacement={'token': 'tok', 'report': {'coverage_complete': True}},
                    stage_blocker_active=None, has_decisions=extra.get('has_decisions', False),
                )
                self.assertIn('Replay the supplied replacement', opts[0])

    def test_plan_receipt_with_decisions_triages_as_human_decision_required(self):
        questions = ['  Preserve legacy /v1\tflag? ', 'Use exponential backoff?']
        run, artifacts = _make_run_record(
            self.tmp,
            status='failed',
            first_failed_node='review_plan.plan_receipt',
            node_error=f"Bash node 'plan_receipt' failed [exit 1]: decisions needed; recovery: {artifacts_path(self.tmp)}; inspect the receipt",
        )
        (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'plan',
            'scope': 'plan',
            'reason': 'human decisions required',
            'report': {
                'coverage_complete': True,
                'findings': ['clarify retry'],
                'blockers': [],
                'missing_tasks': ['security'],
                'prerequisites': [],
                'decisions': questions,
                'summary': 'two product choices',
            },
        }), encoding='utf-8')
        out = self._inspect(run)
        self.assertEqual(out['notification_kind'], 'human_decision_required')
        self.assertEqual(out['decision_source'], 'recovery_report')
        self.assertEqual(out['decisions'], questions)
        self.assertEqual(out['stuck_node'], 'review_plan.plan_receipt')
        self.assertEqual(out['technical_details']['recovery']['missing_tasks'], ['security'])
        self.assertEqual(out['technical_details']['recovery']['findings'], ['clarify retry'])
        self.assertTrue(out['requires_reattach'])

    def test_resumed_blocked_receipt_and_method_nodes_preserve_pending_decisions(self):
        cases = [
            ('plan', 'review_plan.plan_receipt', "Bash node 'plan_receipt' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('plan', 'review_plan.plan_method', "Bash node 'plan_method' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'modules.review_code.code_receipt', "Bash node 'code_receipt' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'modules.implementation_route', "Bash node 'implementation_route' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'continued_module_review.code_sha', "Bash node 'code_sha' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'modules.review_code.resume_fix', "Bash node 'resume_fix' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'modules.review_code.start_fix', "Bash node 'start_fix' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'modules.review_code.fix_method', "Bash node 'fix_method' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
            ('code', 'final_scope', "Bash node 'final_scope' failed [exit 1]: blocked review: inspect recovery artifact and supply a fresh review"),
        ]
        for kind, node, err in cases:
            with self.subTest(kind=kind, node=node):
                sub = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                run, artifacts = _make_run_record(sub, status='failed', first_failed_node=node, node_error=err)
                (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
                    'kind': kind,
                    'scope': 'plan' if kind == 'plan' else 'U1',
                    'reason': 'decisions needed',
                    'report': {'decisions': ['Need human product call']},
                }), encoding='utf-8')
                out = self._inspect(run)
                self.assertEqual(out['notification_kind'], 'human_decision_required')
                self.assertEqual(out['decisions'], ['Need human product call'])

    def test_plan_receipt_pure_technical_failure_never_asks_human_decision(self):
        run, artifacts = _make_run_record(
            self.tmp,
            status='failed',
            first_failed_node='review_plan.plan_receipt',
            node_error=f"Bash node 'plan_receipt' failed [exit 1]: external review failed; recovery: {artifacts_path(self.tmp)}; inspect the receipt",
        )
        (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'plan',
            'scope': 'plan',
            'reason': 'external review failed (permission_denied)',
            'report': {
                'coverage_complete': False,
                'findings': [],
                'blockers': ['external reviewer denied permission'],
                'missing_tasks': ['cross-model review'],
                'prerequisites': ['grant workspace read permission'],
                'decisions': [],
                'external_review': {'status': 'failed', 'failure_class': 'permission_denied', 'usable_receipt': False},
                'summary': 'external review failed',
            },
        }), encoding='utf-8')
        out = self._inspect(run)
        self.assertEqual(out['notification_kind'], 'technical_failure')
        self.assertIsNone(out['decision_source'])
        self.assertEqual(out['decisions'], [])
        self.assertEqual(out['stuck_node'], 'review_plan.plan_receipt')
        self.assertEqual(out['technical_details']['recovery']['missing_tasks'], ['cross-model review'])
        self.assertEqual(out['technical_details']['recovery']['prerequisites'], ['grant workspace read permission'])
        self.assertEqual(out['technical_details']['recovery']['external_review']['failure_class'], 'permission_denied')
        self.assertTrue(out['recovery_options'])

    def test_unstructured_plan_receipt_is_technical_failure(self):
        run, artifacts = _make_run_record(
            self.tmp,
            status='failed',
            first_failed_node='review_plan.plan_receipt',
            node_error=f"Bash node 'plan_receipt' failed [exit 1]: unstructured plan review output (not JSON); recovery: {artifacts_path(self.tmp)}",
        )
        (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'plan',
            'scope': 'plan',
            'reason': 'unstructured plan review output: Expecting value',
            'report': None,
        }), encoding='utf-8')
        out = self._inspect(run)
        self.assertEqual(out['notification_kind'], 'technical_failure')
        self.assertEqual(out['decisions'], [])
        self.assertFalse(out['technical_details']['recovery']['has_report'])

    def test_stale_replacement_never_falls_back_to_superseded_recovery_decisions(self):
        for mode in ('clean_replacement', 'missing_replacement', 'corrupt_replacement', 'symlink_replacement'):
            with self.subTest(mode=mode):
                sub = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                run, artifacts = _make_run_record(
                    sub,
                    status='failed',
                    first_failed_node='review_plan.plan_sha',
                    node_error="Bash node 'plan_sha' failed [exit 1]: review inputs changed; repeat recovery review",
                )
                (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
                    'kind': 'plan',
                    'scope': 'plan',
                    'reason': 'decisions needed',
                    'report': {'decisions': ['old answered question']},
                }), encoding='utf-8')
                rep_path = artifacts / 'execute-plan-replacement.json'
                if mode == 'clean_replacement':
                    rep_path.write_text(json.dumps({'token': 'tok', 'report': {'decisions': []}}), encoding='utf-8')
                elif mode == 'corrupt_replacement':
                    rep_path.write_text('{bad json', encoding='utf-8')
                elif mode == 'symlink_replacement':
                    outside = sub / 'ext.json'
                    outside.write_text(json.dumps({'token': 'tok', 'report': {'decisions': ['injected']}}), encoding='utf-8')
                    rep_path.symlink_to(outside)
                out = self._inspect(run)
                self.assertEqual(out['notification_kind'], 'technical_failure', out)
                self.assertEqual(out['decisions'], [])

    def test_stale_recovery_artifact_ignored_on_later_stage_failure(self):
        run, artifacts = _make_run_record(
            self.tmp,
            status='failed',
            first_failed_node='modules.verified',
            node_error=f"Bash node 'verified' failed [exit 1]: verification command failed; diagnostics={artifacts_path(self.tmp, 'execute-plan-stage-blocker.json')}",
        )
        (artifacts / 'execute-plan-recovery.json').write_text(json.dumps({
            'kind': 'plan',
            'scope': 'plan',
            'reason': 'old decision',
            'report': {'decisions': ['stale question']},
        }), encoding='utf-8')
        (artifacts / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.verified',
            'module': 'U1',
            'attempt': 1,
            'category': 'verification_failed',
            'category_label': '验证失败',
            'reason': 'pytest failed with exit code 1',
            'decision_questions': [],
            'unblock_condition': 'fix failing test and run resume-stage',
            'resume_from': 'implement',
            'retry_policy': {'safe_to_retry': False},
        }), encoding='utf-8')
        out = self._inspect(run)
        self.assertEqual(out['notification_kind'], 'technical_failure')
        self.assertEqual(out['decisions'], [])
        self.assertEqual(out['technical_details']['stage_blocker']['category'], 'verification_failed')
        self.assertNotIn('recovery', out['technical_details'])

    def test_checkpoint_questions_require_current_unverified_reconciliation(self):
        run, artifacts = _make_run_record(self.tmp, first_failed_node='modules.impl_reconcile_verified',
                                          node_error='interrupted blocker publication')
        scope = dict(scope='U1', base='a' * 40)
        (artifacts / 'execute-plan-scope.json').write_text(json.dumps(scope))
        rec = {**scope, 'attempt_blocker': dict(category='human_decision_required', questions=['Which parser?'])}
        path = artifacts / 'execute-plan-impl-reconcile.json'
        for stale in ({'scope': 'U2'}, {'base': 'b' * 40}):
            path.write_text(json.dumps({**rec, **stale}))
            self.assertEqual(self._inspect(run)['decisions'], [])
        path.write_text(json.dumps(rec))
        self.assertEqual(self._inspect(run)['decisions'], ['Which parser?'])
        (artifacts / 'execute-plan-impl-verified.json').write_text(json.dumps(['U1', scope['base'], 'c' * 40]))
        self.assertEqual(self._inspect(run)['decisions'], [])

    def test_route_question_requires_specific_blocker_error(self):
        scope = dict(scope='U1', base='a' * 40)
        rec = {**scope, 'attempt_blocker': dict(category='human_decision_required', questions=['Which parser?'])}
        for error, decisions in [('unrelated Git failure', []),
                                 ('reconciliation blocked; run resume-stage --from impl_reconcile', ['Which parser?'])]:
            root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            run, artifacts = _make_run_record(root, first_failed_node='modules.implementation_route', node_error=error)
            (artifacts / 'execute-plan-scope.json').write_text(json.dumps(scope))
            (artifacts / 'execute-plan-impl-reconcile.json').write_text(json.dumps(rec))
            self.assertEqual(self._inspect(run)['decisions'], decisions)

    def test_decision_marker_only_after_blocker_publication(self):
        for node, stage in [('modules.impl_verified', 'modules.implement'),
                            ('modules.review_code.fix_verified', 'modules.fix_code')]:
            with self.subTest(node=node):
                run, artifacts = _make_run_record(self.tmp / stage, first_failed_node=node)
                os.environ['ARTIFACTS_DIR'] = str(artifacts)
                d.store('scope', {'scope': 'U1', 'base': 'a' * 40})
                scene = dict(head='a' * 40, base='a' * 40, dirty=False, commits_ahead=0,
                             base_is_ancestor=True, changed_paths=[], protected_paths=[])

                def stop(error):
                    with patch.object(sb, 'observe_git_state', return_value=scene), self.assertRaises(error) as exc:
                        sb.fail_stage(d, prefix='blocked', stage=stage, resume_from=stage,
                                      category='human_decision_required', reason='Keep v1?')
                    run['terminal_record']['nodes'][-1]['error'] = str(exc.exception)
                    return self._inspect(run)

                self.assertEqual(stop(ValueError)['decisions'], ['Keep v1?'])
                store = d.store

                def fail_primary(key, data):
                    if key == 'stage-blocker':
                        raise OSError('disk full')
                    store(key, data)

                with patch.object(d, 'store', fail_primary):
                    stale = stop(OSError)
                self.assertEqual(stale['notification_kind'], 'technical_failure')
                self.assertEqual(stale['decisions'], [])
                with patch.object(sb, '_write_evidence_file', side_effect=OSError('disk full')):
                    current = stop(OSError)
                self.assertIn('disk full', current['technical_details']['error'])
                self.assertEqual(current['notification_kind'], 'human_decision_required')
                self.assertEqual(current['decisions'], ['Keep v1?'])

    def test_stage_blocker_nodes_namespaces_and_pre_stage_gates(self):
        cases = [
            ('modules.verified', 'modules.implement', 'U2', 'human_decision_required', ['Should column X allow NULL?'], 'human_decision_required'),
            ('continued_module_review.fix_verified', 'modules.fix_code', 'U2', 'human_decision_required', ['Keep deprecated field?'], 'human_decision_required'),
            ('modules.implementation_route', 'modules.implement', 'U2', 'human_decision_required', ['Choose storage backend?'], 'human_decision_required'),
            ('modules.implementation_route', 'modules.fix_code', 'U2', 'human_decision_required', ['Keep legacy response?'], 'human_decision_required'),
            ('modules.reuse_verified', 'modules.review_code.code_action', 'U2', 'verification_failed', [], 'technical_failure'),
            ('modules.review_code.code_route', 'modules.fix_code', 'U2', 'human_decision_required', ['Allow breaking change?'], 'human_decision_required'),
            ('modules.review_code.fix_method', 'modules.review_code.code_receipt', 'U2', 'unknown_state', [], 'technical_failure'),
            ('final_scope', 'final_review.fix_code', 'final-plan', 'human_decision_required', ['Keep legacy hook?'], 'human_decision_required'),
            ('partition', 'size_modules', 'partition', 'human_decision_required', ['Split U3 separately?'], 'human_decision_required'),
            ('sizing_base', 'size_modules', 'partition', 'human_decision_required', ['Confirm grouping?'], 'human_decision_required'),
            ('sizing_context', 'size_modules', 'partition', 'human_decision_required', ['Confirm grouping?'], 'human_decision_required'),
            ('sizing.sizing_context', 'size_modules', 'partition', 'human_decision_required', ['Confirm grouping?'], 'human_decision_required'),
            ('sizing.sizing_route', 'partition', 'partition', 'human_decision_required', ['Confirm grouping?'], 'human_decision_required'),
            ('sizing.size_modules', 'size_modules', 'partition', 'human_decision_required', ['Confirm grouping?'], 'human_decision_required'),
            ('sizing.partition', 'size_modules', 'partition', 'human_decision_required', ['Confirm grouping?'], 'human_decision_required'),
            ('modules.verified', 'modules.implement', 'U2', 'environment_unavailable', [], 'technical_failure'),
            ('modules.impl_reconcile_verified', 'modules.impl_reconcile', 'U2', 'missing_input', [], 'technical_failure'),
            ('modules.impl_reconcile_verified', 'modules.impl_reconcile_verified', 'U2', 'environment_unavailable', [], 'technical_failure'),
            ('modules.impl_reconcile', 'modules.impl_reconcile', 'U2', 'missing_input', [], 'technical_failure'),
            ('modules.implementation_route', 'modules.impl_reconcile', 'U2', 'missing_input', [], 'technical_failure'),
        ]
        for stuck_node, blocker_stage, mod, cat, qs, expected_kind in cases:
            with self.subTest(stuck_node=stuck_node, blocker_stage=blocker_stage, cat=cat):
                sub = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                diag = artifacts_path(sub, 'execute-plan-stage-blocker.json')
                run, artifacts = _make_run_record(
                    sub,
                    status='failed',
                    first_failed_node=stuck_node,
                    node_error=f"Bash node failed [exit 1]: blocked [{cat}]; diagnostics={diag}",
                )
                if mod not in ('partition',):
                    (artifacts / 'execute-plan-scope.json').write_text(json.dumps({'scope': mod}), encoding='utf-8')
                (artifacts / 'execute-plan-stage-blocker.json').write_text(json.dumps({
                    'status': 'blocked',
                    'stage': blocker_stage,
                    'module': mod,
                    'attempt': 1,
                    'category': cat,
                    'category_label': 'label',
                    'reason': 'stage reason',
                    'decision_questions': qs,
                    'unblock_condition': 'unblock',
                    'resume_from': 'implement',
                    'retry_policy': {'safe_to_retry': False},
                }), encoding='utf-8')
                out = self._inspect(run)
                self.assertEqual(out['notification_kind'], expected_kind, out)
                self.assertEqual(out['decisions'], qs)
                self.assertIn('stage_blocker', out['technical_details'])

    def test_code_commit_verification_failure_attaches_stage_blocker_without_leaking_stale_decisions(self):
        # 1. Real verification failure inside finish() writes stage='modules.fix_code', category='verification_failed'.
        run1, artifacts1 = _make_run_record(
            self.tmp,
            status='failed',
            first_failed_node='continued_module_review.code_commit',
            node_error="Bash node 'code_commit' failed [exit 1]: Command '['pytest']' returned non-zero exit status 1.",
        )
        (artifacts1 / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U1'}), encoding='utf-8')
        (artifacts1 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.fix_code',
            'module': 'U1',
            'attempt': 1,
            'category': 'verification_failed',
            'reason': 'pytest failed',
            'decision_questions': [],
        }), encoding='utf-8')
        out1 = self._inspect(run1)
        self.assertEqual(out1['notification_kind'], 'technical_failure')
        self.assertEqual(out1['decisions'], [])
        self.assertEqual(out1['technical_details']['stage_blocker']['category'], 'verification_failed')

        # 2. Unrelated git hook error at code_commit must NOT resurface a stale human_decision_required blocker.
        sub2 = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        run2, artifacts2 = _make_run_record(
            sub2,
            status='failed',
            first_failed_node='modules.review_code.code_commit',
            node_error="Bash node 'code_commit' failed [exit 1]: pre-commit hook failed",
        )
        (artifacts2 / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U1'}), encoding='utf-8')
        (artifacts2 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.fix_code',
            'module': 'U1',
            'attempt': 1,
            'category': 'human_decision_required',
            'reason': 'stale',
            'decision_questions': ['stale question'],
        }), encoding='utf-8')
        out2 = self._inspect(run2)
        self.assertEqual(out2['notification_kind'], 'technical_failure')
        self.assertEqual(out2['decisions'], [])

        # 3. code_action verification failure attaches stage_blocker, while unrelated code_action/code_receipt/plan_receipt
        #    errors refuse stale human_decision_required blockers.
        sub3 = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        run3, artifacts3 = _make_run_record(
            sub3,
            status='failed',
            first_failed_node='modules.review_code.code_action',
            node_error="Bash node 'code_action' failed [exit 1]: Command '['pytest']' returned non-zero exit status 1.",
        )
        (artifacts3 / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U1'}), encoding='utf-8')
        (artifacts3 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.review_code.code_action',
            'module': 'U1',
            'attempt': True,  # Bool attempt must be normalized to None
            'category': 'verification_failed',
            'reason': 'pytest failed',
            'decision_questions': [],
        }), encoding='utf-8')
        out3 = self._inspect(run3)
        self.assertEqual(out3['notification_kind'], 'technical_failure')
        self.assertEqual(out3['technical_details']['stage_blocker']['category'], 'verification_failed')
        self.assertIsNone(out3['technical_details']['stage_blocker']['attempt'])

        for stale_node, stale_stage in (
            ('modules.review_code.code_action', 'modules.review_code.code_action'),
            ('modules.review_code.code_receipt', 'modules.review_code.code_receipt'),
            ('review_plan.plan_receipt', 'review_plan.plan_receipt'),
        ):
            sub_s = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            run_s, art_s = _make_run_record(
                sub_s,
                status='failed',
                first_failed_node=stale_node,
                node_error=f"Bash node failed [exit 1]: unrelated git hook failure at {stale_node}",
            )
            (art_s / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U1'}), encoding='utf-8')
            (art_s / 'execute-plan-stage-blocker.json').write_text(json.dumps({
                'status': 'blocked',
                'stage': stale_stage,
                'module': 'U1',
                'category': 'human_decision_required',
                'decision_questions': ['stale leaked decision'],
            }), encoding='utf-8')
            out_s = self._inspect(run_s)
            self.assertEqual(out_s['notification_kind'], 'technical_failure', (stale_node, out_s))
            self.assertEqual(out_s['decisions'], [])

        # 4. final_scope runs before execute-plan-scope.json updates from last module ('U2') to 'final-plan'.
        sub4 = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        diag4 = artifacts_path(sub4, 'execute-plan-stage-blocker.json')
        run4, art4 = _make_run_record(
            sub4,
            status='failed',
            first_failed_node='final_scope',
            node_error=f"Bash node 'final_scope' failed [exit 1]: blocked; diagnostics={diag4}",
        )
        (art4 / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U2'}), encoding='utf-8')
        (art4 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'final_review.fix_code',
            'module': 'final-plan',
            'category': 'human_decision_required',
            'decision_questions': ['Approve final integration fallback?'],
        }), encoding='utf-8')
        out4 = self._inspect(run4)
        self.assertEqual(out4['notification_kind'], 'human_decision_required', out4)
        self.assertEqual(out4['decisions'], ['Approve final integration fallback?'])

    def test_stale_stage_blocker_isolated_across_modules_missing_node_and_unrelated_errors(self):
        # 1. Cross-module isolation: U1 blocker present while U2 fails.
        sub1 = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        diag1 = artifacts_path(sub1, 'execute-plan-stage-blocker.json')
        run1, artifacts1 = _make_run_record(
            sub1,
            status='failed',
            first_failed_node='modules.verified',
            node_error=f"Bash node 'verified' failed [exit 1]: diagnostics={diag1}",
        )
        (artifacts1 / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'U2'}), encoding='utf-8')
        (artifacts1 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.implement',
            'module': 'U1',
            'category': 'human_decision_required',
            'decision_questions': ['U1 stale question'],
        }), encoding='utf-8')
        out1 = self._inspect(run1)
        self.assertEqual(out1['notification_kind'], 'technical_failure')
        self.assertEqual(out1['decisions'], [])

        # 2. Missing terminal_record (stuck_node is None) must fail closed, never leaking leftover blocker.
        sub2 = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        run2, artifacts2 = _make_run_record(sub2, status='failed', terminal_record=None)
        (artifacts2 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.implement',
            'module': 'U1',
            'category': 'human_decision_required',
            'decision_questions': ['leaked question'],
        }), encoding='utf-8')
        out2 = self._inspect(run2)
        self.assertEqual(out2['notification_kind'], 'technical_failure')
        self.assertEqual(out2['decisions'], [])

        # 3. Unrelated branch error at modules.verified (no diagnostics= marker) must NOT surface stale decision.
        sub3 = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        run3, artifacts3 = _make_run_record(
            sub3,
            status='failed',
            first_failed_node='modules.verified',
            node_error="Bash node 'verified' failed [exit 1]: left isolated implementation branch",
        )
        (artifacts3 / 'execute-plan-stage-blocker.json').write_text(json.dumps({
            'status': 'blocked',
            'stage': 'modules.implement',
            'module': 'U1',
            'category': 'human_decision_required',
            'decision_questions': ['stale decision'],
        }), encoding='utf-8')
        out3 = self._inspect(run3)
        self.assertEqual(out3['notification_kind'], 'technical_failure')
        self.assertEqual(out3['decisions'], [])

    def test_active_wait_events_owner_lost_aborted_attention_pending_and_max_iterations(self):
        # owner_lost while status stays running -> technical_failure (no spin-loop)
        running_run, _ = _make_run_record(self.tmp, status='running')
        out_lost = self._inspect(running_run, wait_event={'ok': True, 'runId': RUN_ID, 'result': 'owner_lost'})
        self.assertEqual(out_lost['notification_kind'], 'technical_failure')
        self.assertEqual(out_lost['technical_details']['wait_result'], 'owner_lost')
        self.assertEqual(out_lost['decisions'], [])

        # aborted while pending -> technical_failure
        pending_run, _ = _make_run_record(self.tmp, status='pending')
        out_abort = self._inspect(pending_run, wait_event={'ok': True, 'runId': RUN_ID, 'result': 'aborted'})
        self.assertEqual(out_abort['notification_kind'], 'technical_failure')
        self.assertEqual(out_abort['technical_details']['wait_result'], 'aborted')

        # plain pending -> running (not unexpected_status technical_failure)
        out_pending = self._inspect(pending_run)
        self.assertEqual(out_pending['notification_kind'], 'running')
        self.assertTrue(out_pending['requires_reattach'])

        # stalled_tool_calls attention while running -> attention (not blind running)
        out_attn = self._inspect(running_run, wait_event={
            'ok': True, 'runId': RUN_ID, 'result': 'attention',
            'attention': {'kind': 'stalled_tool_calls', 'runId': RUN_ID, 'detail': 'tool stalled'},
        })
        self.assertEqual(out_attn['notification_kind'], 'attention')
        self.assertEqual(out_attn['technical_details']['attention']['kind'], 'stalled_tool_calls')

        # max_iterations via failure_kind recommends continue-review, non-exhaustion does not
        exhaust_run, _ = _make_run_record(
            self.tmp, status='failed', first_failed_node='modules.review_code',
            failure_kind='max_iterations', node_error='Loop group exceeded max iterations (10)',
        )
        out_exhaust = self._inspect(exhaust_run)
        self.assertEqual(out_exhaust['notification_kind'], 'technical_failure')
        self.assertTrue(any('continue-review' in opt for opt in out_exhaust['recovery_options']))

        other_code_run, _ = _make_run_record(
            self.tmp, status='failed', first_failed_node='modules.review_code',
            failure_kind='provider_error', node_error='provider crashed',
        )
        out_other = self._inspect(other_code_run)
        self.assertFalse(any('continue-review' in opt for opt in out_other['recovery_options']))

    def test_completed_paused_cancelled_and_missing_worktree(self):
        completed_run, _ = _make_run_record(self.tmp, status='completed')
        out = self._inspect(completed_run)
        self.assertEqual(out['notification_kind'], 'completed')
        self.assertFalse(out['requires_reattach'])
        self.assertEqual(out['decisions'], [])

        paused_run, _ = _make_run_record(
            self.tmp, status='paused',
            metadata={'inputs': {'plan': 'p.md', 'rev': 'a' * 40}, 'operator_pause': {'requested': True}},
        )
        out = self._inspect(paused_run)
        self.assertEqual(out['notification_kind'], 'paused')
        self.assertTrue(out['requires_reattach'])

        # Paused with Archon attention wait gives attention-specific guidance (and usage_limit guidance)
        out_p_attn = self._inspect(paused_run, wait_event={
            'ok': True, 'runId': RUN_ID, 'result': 'attention',
            'attention': {'kind': 'usage_limit', 'resumeAt': '2026-12-14T14:00:00Z'},
        })
        self.assertEqual(out_p_attn['notification_kind'], 'attention')
        self.assertTrue(any('usage limit' in opt and 'resumeAt' in opt for opt in out_p_attn['recovery_options']))

        # Top-level terminal_record.error fallback when first_failed_node is None and nodes is empty
        top_err_run, _ = _make_run_record(self.tmp, status='failed', terminal_record={
            'run_id': RUN_ID, 'status': 'failed', 'first_failed_node': None, 'nodes': [],
            'error': 'engine crashed while dispatching workflow',
        })
        out_top = self._inspect(top_err_run)
        self.assertEqual(out_top['notification_kind'], 'technical_failure')
        self.assertIn('engine crashed', out_top['technical_details'].get('error', ''))

        cancelled_run, _ = _make_run_record(self.tmp, status='cancelled', working_path=None)
        cancelled_run['working_path'] = None
        out = self._inspect(cancelled_run)
        self.assertEqual(out['notification_kind'], 'cancelled')
        self.assertFalse(out['requires_reattach'])
        self.assertTrue(out['technical_details'].get('worktree_missing'))
        self.assertFalse(any('`None`' in opt for opt in out['recovery_options']))

        # Relative working_path must not query caller cwd's git repo
        rel_run, _ = _make_run_record(self.tmp, status='completed', working_path='relative/path')
        out_rel = self._inspect(rel_run)
        self.assertIsNone(out_rel['branch'])
        self.assertTrue(out_rel['technical_details'].get('worktree_missing'))

    def test_watch_run_deadline_race_stderr_banner_and_timeout_guards(self):
        running_run, _ = _make_run_record(self.tmp, status='running')
        completed_run, _ = _make_run_record(self.tmp, status='completed')

        def fake_wait_deadline(cmd, **kwargs):
            self.assertEqual(cmd, ['archon', 'workflow', 'wait', RUN_ID, '--json', '--timeout', '5'])
            self.assertEqual(kwargs.get('timeout'), 35)
            return subprocess.CompletedProcess(
                cmd, 3,
                stdout=json.dumps({'ok': True, 'action': 'wait', 'runId': RUN_ID, 'result': 'deadline', 'observedStatus': 'running'}),
                stderr=json.dumps({'ok': True, 'action': 'wait', 'runId': RUN_ID, 'result': 'waiting', 'observedStatus': 'running'}) + '\n',
            )

        res_timeout = rw.watch_run(RUN_ID, timeout=5, run_fn=fake_wait_deadline, archon_fn=lambda *a: running_run)
        self.assertEqual(res_timeout['notification_kind'], 'timeout')
        self.assertTrue(res_timeout['requires_reattach'])

        res_raced = rw.watch_run(RUN_ID, timeout=5, run_fn=fake_wait_deadline, archon_fn=lambda *a: completed_run)
        self.assertEqual(res_raced['notification_kind'], 'completed')
        self.assertFalse(res_raced['requires_reattach'])

        # stderr waiting banner must not shadow real stdout error JSON when wait fails non-zero
        def fake_wait_banner_then_fail(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 1,
                stdout=json.dumps({'ok': False, 'error': 'SQLITE_BUSY: database is locked'}),
                stderr=json.dumps({'ok': True, 'action': 'wait', 'runId': RUN_ID, 'result': 'waiting'}) + '\n',
            )

        with self.assertRaisesRegex(ValueError, 'SQLITE_BUSY'):
            rw.watch_run(RUN_ID, run_fn=fake_wait_banner_then_fail)

        # Exit-3 with mismatched runId must be rejected
        def fake_wait_bad_deadline_id(cmd, **kwargs):
            return subprocess.CompletedProcess(
                cmd, 3,
                stdout=json.dumps({'ok': True, 'action': 'wait', 'runId': '22222222-2222-4222-8222-222222222222', 'result': 'deadline'}),
                stderr='',
            )

        with self.assertRaises(ValueError):
            rw.watch_run(RUN_ID, timeout=5, run_fn=fake_wait_bad_deadline_id)

        # Subprocess hang converts TimeoutExpired into clean ValueError
        def fake_wait_hang(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout', 35))

        with self.assertRaisesRegex(ValueError, 'hung past deadline'):
            rw.watch_run(RUN_ID, timeout=5, run_fn=fake_wait_hang)

    def test_security_malformed_json_and_artifact_hardening(self):
        with self.assertRaisesRegex(ValueError, 'UUID'):
            rw.inspect_run('not-a-uuid', archon_fn=lambda *a: {})
        with self.assertRaisesRegex(ValueError, 'between 1'):
            rw.watch_run(RUN_ID, timeout=0)
        with self.assertRaisesRegex(ValueError, 'between 1'):
            rw.watch_run(RUN_ID, timeout=3_000_000)
        with patch.dict(os.environ, {'GIT_DIR': str(self.tmp)}):
            with self.assertRaisesRegex(ValueError, 'Git repository overrides'):
                rw.inspect_run(RUN_ID, archon_fn=lambda *a: {})

        wrong_wf, _ = _make_run_record(self.tmp, status='completed', workflow_name='other-workflow')
        with self.assertRaisesRegex(ValueError, 'execute-plan'):
            self._inspect(wrong_wf)

        # Mismatched terminal_record run_id must be refused
        bad_rec_run, _ = _make_run_record(self.tmp, status='failed')
        bad_rec_run['terminal_record']['run_id'] = '22222222-2222-4222-8222-222222222222'
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            self._inspect(bad_rec_run)

        # Malformed truthy non-dict metadata / nodes do not crash with AttributeError
        malformed_run, _ = _make_run_record(self.tmp, status='failed', metadata='not-a-dict')
        malformed_run['terminal_record']['nodes'] = 'not-a-list'
        out_mal = self._inspect(malformed_run)
        self.assertEqual(out_mal['notification_kind'], 'technical_failure')

        # Symlinked artifact, directory artifact, corrupt JSON, and oversized artifact are refused safely
        run, artifacts = _make_run_record(
            self.tmp,
            status='failed',
            first_failed_node='review_plan.plan_receipt',
            node_error=f"Bash node 'plan_receipt' failed [exit 1]: decisions needed; recovery: {artifacts_path(self.tmp)}",
        )
        outside = self.tmp / 'outside.json'
        outside.write_text(json.dumps({'kind': 'plan', 'report': {'decisions': ['injected']}}), encoding='utf-8')
        (artifacts / 'execute-plan-recovery.json').symlink_to(outside)
        (artifacts / 'execute-plan-stage-blocker.json').mkdir()
        (artifacts / 'execute-plan-replacement.json').write_text('{"x": "' + ('a' * (2 * 1024 * 1024 + 100)) + '"}', encoding='utf-8')
        # Non-object JSON array must be refused cleanly
        (artifacts / 'execute-plan-scope.json').write_text('[1, 2, 3]', encoding='utf-8')
        out = self._inspect(run)
        self.assertEqual(out['notification_kind'], 'technical_failure')
        self.assertEqual(out['decisions'], [])
        errs = out['technical_details'].get('artifact_errors', [])
        self.assertTrue(any('symlink' in e for e in errs), errs)
        self.assertTrue(any('non-regular' in e for e in errs), errs)
        self.assertTrue(any('byte limit' in e for e in errs), errs)
        self.assertTrue(any('execute-plan-scope.json: expected JSON object' in e for e in errs), errs)

        # RecursionError during json.loads (e.g. deeply nested JSON on Python <3.15) fails closed into artifact_errors
        rec_sub = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        rec_run, rec_art = _make_run_record(rec_sub, status='failed', first_failed_node='review_plan.plan_receipt')
        (rec_art / 'execute-plan-recovery.json').write_text('{}', encoding='utf-8')
        with patch('run_watch.json.loads', side_effect=RecursionError('maximum recursion depth exceeded')):
            out_rec = self._inspect(rec_run)
        self.assertEqual(out_rec['notification_kind'], 'technical_failure')
        self.assertTrue(any('unreadable JSON' in e for e in out_rec['technical_details'].get('artifact_errors', [])))

        # Oversized JSON integer (>4300 digits triggers ValueError via int_max_str_digits) fails closed into artifact_errors
        big_sub = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        big_run, big_art = _make_run_record(big_sub, status='failed', first_failed_node='review_plan.plan_receipt')
        (big_art / 'execute-plan-recovery.json').write_text('{"n": ' + ('9' * 5000) + '}', encoding='utf-8')
        out_big = self._inspect(big_run)
        self.assertEqual(out_big['notification_kind'], 'technical_failure')
        self.assertTrue(any('unreadable JSON' in e for e in out_big['technical_details'].get('artifact_errors', [])))

        # FIFO (named pipe) artifact must be refused immediately via O_NONBLOCK without hanging
        if hasattr(os, 'mkfifo'):
            fifo_sub = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
            fifo_run, fifo_art = _make_run_record(fifo_sub, status='failed', first_failed_node='review_plan.plan_receipt')
            os.mkfifo(fifo_art / 'execute-plan-recovery.json')
            out_fifo = self._inspect(fifo_run)
            self.assertEqual(out_fifo['notification_kind'], 'technical_failure')
            self.assertTrue(any('non-regular' in e for e in out_fifo['technical_details'].get('artifact_errors', [])))

        # Symlinked intermediate `artifacts` directory is refused
        sym_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        real_art = self.tmp / 'real_art'
        real_art.mkdir()
        (sym_root / 'artifacts').symlink_to(real_art)
        sym_run = {
            'id': RUN_ID, 'workflow_name': 'execute-plan', 'status': 'completed',
            'working_path': str(self.tmp), 'output_root': str(sym_root),
            'metadata': {}, 'terminal_record': None,
        }
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self._inspect(sym_run)

    def test_cli_dispatch_subprocess_errors_cleanly(self):
        driver = SKILL / 'scripts' / 'execute_plan.py'
        p1 = subprocess.run([sys.executable, str(driver), 'inspect-run', '--run', 'not-a-uuid'], capture_output=True, text=True)
        self.assertNotEqual(p1.returncode, 0)
        self.assertIn('UUID', p1.stderr)
        p2 = subprocess.run([sys.executable, str(driver), 'watch-run', '--run', RUN_ID, '--timeout', '0'], capture_output=True, text=True)
        self.assertNotEqual(p2.returncode, 0)
        self.assertIn('between 1', p2.stderr)

    def test_v2r24_pending_commit_intents_preserve_index_and_forbid_switch(self):
        """V2R24-3: inspect_run classifies prepared/hook/drifted/corrupt commit intents non-destructively and ignores landed intents."""
        repo = self.tmp / 'pending-commit-repo'
        repo.mkdir()
        subprocess.run(['git', 'init', '-q', '-b', 'main'], cwd=str(repo), check=True)
        subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=str(repo), check=True)
        subprocess.run(['git', 'config', 'user.name', 'Test'], cwd=str(repo), check=True)
        (repo / 'f.txt').write_text('v1\n', encoding='utf-8')
        subprocess.run(['git', 'add', 'f.txt'], cwd=str(repo), check=True)
        subprocess.run(['git', 'commit', '-qm', 'init'], cwd=str(repo), check=True)
        head1 = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=str(repo), text=True).strip()
        (repo / 'f.txt').write_text('v2\n', encoding='utf-8')
        subprocess.run(['git', 'add', 'f.txt'], cwd=str(repo), check=True)
        subprocess.run(['git', 'commit', '-qm', 'second'], cwd=str(repo), check=True)
        head2 = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=str(repo), text=True).strip()

        def _make_case(subname, node, err, blocker=None, intents=None):
            sub = self.tmp / subname
            sub.mkdir()
            blk_path = sub / 'artifacts' / 'runs' / RUN_ID / 'execute-plan-stage-blocker.json'
            full_err = f'{err}; diagnostics={blk_path}' if blocker is not None else err
            run, art = _make_run_record(sub, status='failed', first_failed_node=node, node_error=full_err, working_path=str(repo))
            if blocker is not None:
                blk_path.write_text(json.dumps(blocker), encoding='utf-8')
            for fname, content in (intents or {}).items():
                (art / fname).write_text(content if isinstance(content, str) else json.dumps(content), encoding='utf-8')
            return self._inspect(run)

        # 1. Mid-prepare partition-commit (dirty sizing.partition, non-quota & quota) -> prepared_replay, non-destructive, no switch
        part_blk = {
            'status': 'blocked', 'stage': 'partition', 'category': 'unknown_state',
            'reason': 'interrupted during partition commit', 'observed_git': {'dirty': True, 'head': head2},
            'retry_policy': {'safe_to_retry': False},
        }
        out_prep = _make_case(
            'prep-part', 'sizing.partition', 'interrupted',
            blocker=part_blk,
            intents={'execute-plan-partition-commit.json': {'parent': head2, 'prepare': {'journal': 'm'}}},
        )
        self.assertEqual(out_prep['technical_details'].get('pending_commit_state'), 'prepared_replay')
        self.assertIn('Preserve the index and journals', '\n'.join(out_prep['recovery_options']))
        self.assertNotIn('clean/restore unexpected edits', '\n'.join(out_prep['recovery_options']))
        self.assertIn(f'archon workflow resume {RUN_ID}', '\n'.join(out_prep['recovery_options']))

        out_prep_q = _make_case(
            'prep-part-q', 'sizing.partition', 'OpenAI quota exhausted',
            blocker={**part_blk, 'reason': 'OpenAI quota exhausted'},
            intents={'execute-plan-partition-commit.json': {'parent': head2, 'prepare': {'journal': 'm'}}},
        )
        self.assertEqual(out_prep_q['technical_details'].get('pending_commit_state'), 'prepared_replay')
        self.assertNotIn('switch-context', '\n'.join(out_prep_q['recovery_options']))
        self.assertNotIn('clean/restore unexpected edits', '\n'.join(out_prep_q['recovery_options']))
        self.assertIn('provider switching is forbidden', '\n'.join(out_prep_q['recovery_options']))

        # 2. Hook-pending clean code-commit (dirty code_action, non-quota & bare quota) -> hook_or_drift
        code_blk = {
            'status': 'blocked', 'stage': 'modules.review_code.code_action', 'category': 'unknown_state',
            'reason': 'hook failed', 'observed_git': {'dirty': True, 'head': head2},
            'retry_policy': {'safe_to_retry': False},
        }
        out_hook = _make_case(
            'hook-code', 'modules.review_code.code_action', 'hook failed',
            blocker=code_blk,
            intents={'execute-plan-code-commit.json': {'parent': head2, 'result': 'clean'}},
        )
        self.assertEqual(out_hook['technical_details'].get('pending_commit_state'), 'hook_or_drift')
        self.assertNotIn('clean/restore unexpected edits', '\n'.join(out_hook['recovery_options']))
        self.assertIn('stage-status', '\n'.join(out_hook['recovery_options']))

        out_bare_q = _make_case(
            'bare-quota-commit', 'modules.review_code.code_commit', 'OpenAI quota exhausted',
            blocker=None,
            intents={'execute-plan-code-commit.json': {'parent': head2, 'result': 'again'}},
        )
        self.assertEqual(out_bare_q['technical_details'].get('pending_commit_state'), 'hook_or_drift')
        self.assertNotIn('switch-context', '\n'.join(out_bare_q['recovery_options']))

        # 3. Drifted mid-prepare & corrupt commit-intent -> hook_or_drift
        out_drift = _make_case(
            'drift-part', 'sizing.partition', 'interrupted',
            blocker=part_blk,
            intents={'execute-plan-partition-commit.json': {'parent': head1, 'prepare': {'journal': 'm'}}},
        )
        self.assertEqual(out_drift['technical_details'].get('pending_commit_state'), 'hook_or_drift')
        out_corrupt = _make_case(
            'corrupt-cc', 'modules.review_code.code_commit', 'interrupted',
            blocker=None,
            intents={'execute-plan-code-commit.json': '{'},
        )
        self.assertEqual(out_corrupt['technical_details'].get('pending_commit_state'), 'hook_or_drift')

        # 4. Negative control: landed commit intents (no 'prepare', parent == head1 != live head2) MUST NOT trigger pending_commit_state!
        out_landed = _make_case(
            'landed-intents', 'sizing.partition', 'OpenAI quota exhausted',
            blocker={**part_blk, 'reason': 'OpenAI quota exhausted'},
            intents={
                'execute-plan-plan-commit.json': {'parent': head1, 'result': 'clean'},
                'execute-plan-code-commit.json': {'parent': head1, 'result': 'again'},
            },
        )
        self.assertNotIn('pending_commit_state', out_landed['technical_details'])
        self.assertIn('clean/restore unexpected edits', '\n'.join(out_landed['recovery_options']))

        # 5. V2R25-8 (T-3): human_decision_required blocker + pending commit intent preserves BOTH index and decision follow-up!
        dec_blk = {
            **part_blk, 'category': 'human_decision_required', 'decision_questions': ['Keep current split?'],
        }
        out_dec = _make_case(
            'dec-pending', 'sizing.partition', 'decision required',
            blocker=dec_blk,
            intents={'execute-plan-partition-commit.json': {'parent': head2, 'prepare': {'journal': 'm'}}},
        )
        self.assertEqual(out_dec['notification_kind'], 'human_decision_required')
        self.assertEqual(out_dec['decisions'], ['Keep current split?'])
        self.assertIn('Preserve the index and journals', '\n'.join(out_dec['recovery_options']))
        self.assertIn('After resolving the pending commit intent, ask the human', '\n'.join(out_dec['recovery_options']))

        # 6. V2R25-2: Same-HEAD prepared commit diagnosed as resume_from='unknown_state' by active blocker -> 'hook_or_drift'!
        out_unk_prep = _make_case(
            'unk-prep', 'sizing.partition', 'drifted prepared commit',
            blocker={**part_blk, 'resume_from': 'unknown_state'},
            intents={'execute-plan-partition-commit.json': {'parent': head2, 'prepare': {'journal': 'm'}}},
        )
        self.assertEqual(out_unk_prep['technical_details'].get('pending_commit_state'), 'hook_or_drift')
        self.assertNotIn('Replay the prepared commit directly', '\n'.join(out_unk_prep['recovery_options']))
        self.assertIn('stage-status', '\n'.join(out_unk_prep['recovery_options']))

        # 6b. V2R26-3 & V2R27-1: Same-HEAD prepared commit whose driver replay failed with a prepare-drift or git_failure
        # node_error (and NO active stage-blocker) MUST classify as 'hook_or_drift', while normal crash/quota stays 'prepared_replay'!
        for cname, node, err_msg, intent_file, intent_payload in (
            ('drift-err-code', 'modules.review_code.code_route',
             'pending code commit no longer matches; inspect the checkout',
             'execute-plan-code-commit.json', {'parent': head2, 'result': 'again', 'prepare': {'journal': 'c'}}),
            ('drift-err-part', 'sizing_base',
             'pending partition modules file no longer matches; inspect the checkout',
             'execute-plan-partition-commit.json', {'parent': head2, 'prepare': {'journal': 'm'}}),
            ('drift-err-journal', 'modules.review_code.code_commit',
             'staged review journal differs from expected evidence',
             'execute-plan-code-commit.json', {'parent': head2, 'result': 'clean', 'prepare': {'journal': 'c'}}),
            ('drift-err-git-failure-marker-only', 'modules.review_code.code_commit',
             "Command ['git', 'commit'] returned non-zero exit status 1; stopped in /tmp on main; inspect git status before continuing:\n M app.py",
             'execute-plan-code-commit.json', {'parent': head2, 'result': 'clean', 'prepare': {'journal': 'c'}}),
            ('drift-err-plan-missing', 'modules.review_code.code_commit',
             'plan missing or symlinked',
             'execute-plan-code-commit.json', {'parent': head2, 'result': 'clean', 'prepare': {'journal': 'c'}}),
            ('drift-err-jump-record-mismatch', 'intake',
             'jump record does not match the approved plan or branch',
             'execute-plan-jump-commit.json', {'parent': head2, 'prepare': {'journal': 'j'}}),
            ('drift-err-clean-disagree', 'modules.review_code.code_action',
             'pending clean code commit disagrees with current review findings',
             'execute-plan-code-commit.json', {'parent': head2, 'result': 'clean', 'prepare': {'journal': 'c'}}),
            ('drift-err-jump-cfg', 'intake',
             '.execute-plan/config.toml changed since approved revision abcdef123456; inspect the checkout',
             'execute-plan-jump-commit.json', {'parent': head2, 'prepare': {'journal': 'j'}}),
            ('drift-err-jump-plan', 'intake',
             'committed plan changed after review; jump refused',
             'execute-plan-jump-commit.json', {'parent': head2, 'prepare': {'journal': 'j'}}),
            ('drift-err-jump-prot', 'intake',
             'preserved commits modify protected workflow/plan artifacts: AGENTS.md',
             'execute-plan-jump-commit.json', {'parent': head2, 'prepare': {'journal': 'j'}}),
            ('drift-err-part-diff', 'sizing.partition',
             'partition differs from explicit plan-modules',
             'execute-plan-partition-commit.json', {'parent': head2, 'prepare': {'journal': 'm'}}),
        ):
            out_de = _make_case(cname, node, err_msg, blocker=None, intents={intent_file: intent_payload})
            self.assertEqual(out_de['technical_details'].get('pending_commit_state'), 'hook_or_drift', cname)
            self.assertNotIn('Replay the prepared commit directly', '\n'.join(out_de['recovery_options']), cname)
            self.assertIn('stage-status', '\n'.join(out_de['recovery_options']), cname)
        for cname, err_msg in (
            ('normal-crash-prep', 'process exited with signal 9'),
            ('normal-quota-prep', 'OpenAI quota exhausted'),
            ('normal-net-prep', 'connection reset by peer'),
        ):
            out_okp = _make_case(
                cname, 'modules.review_code.code_commit', err_msg, blocker=None,
                intents={'execute-plan-code-commit.json': {'parent': head2, 'result': 'again', 'prepare': {'journal': 'c'}}},
            )
            self.assertEqual(out_okp['technical_details'].get('pending_commit_state'), 'prepared_replay', cname)
            self.assertIn(f'archon workflow resume {RUN_ID}', '\n'.join(out_okp['recovery_options']), cname)

        # 7. V2R25-2 & V2R25-4 (T-4): Non-dict prepare and invalid/missing parent fail closed in BOTH inspect_run AND linked_run!
        import linked_run as lr
        for cname, bad_intent in (
            ('nondict-prep', {'parent': head2, 'prepare': None}),
            ('bad-parent', {'parent': 'not-a-sha', 'result': 'clean'}),
            ('empty-parent', {'result': 'clean'}),
        ):
            out_bad = _make_case(
                cname, 'modules.review_code.code_commit', 'interrupted',
                intents={'execute-plan-code-commit.json': bad_intent},
            )
            self.assertEqual(out_bad['technical_details'].get('pending_commit_state'), 'hook_or_drift', cname)
            bad_art = self.tmp / cname / 'artifacts' / 'runs' / RUN_ID
            with self.assertRaisesRegex(ValueError, 'pending uncommitted code-commit'):
                lr.check_no_pending_commit_intent(bad_art, head2)

        # 8. V2R25-9 (T-4): Missing worktree falls back to sb_head; live head_sha overrides stale sb_head; multi-intent precedence!
        missing_wt = str(self.tmp / 'does-not-exist-wt')
        for cname, intent_parent, expected_state in (
            ('miss-wt-hook', head2, 'hook_or_drift'),
            ('miss-wt-landed', head1, None),
        ):
            sub = self.tmp / cname
            sub.mkdir()
            blk_path = sub / 'artifacts' / 'runs' / RUN_ID / 'execute-plan-stage-blocker.json'
            run_m, art_m = _make_run_record(
                sub, status='failed', first_failed_node='modules.review_code.code_action',
                node_error=f'hook failed; diagnostics={blk_path}', working_path=missing_wt,
            )
            blk_path.write_text(json.dumps({**code_blk, 'observed_git': {'dirty': True, 'head': head2}}), encoding='utf-8')
            (art_m / 'execute-plan-code-commit.json').write_text(json.dumps({'parent': intent_parent, 'result': 'clean'}), encoding='utf-8')
            out_m = self._inspect(run_m)
            self.assertEqual(out_m['technical_details'].get('pending_commit_state'), expected_state, cname)

        # Live worktree head2 MUST override stale sb_head=head1 so landed parent=head1 is NOT flagged as hook_or_drift!
        out_stale_sb = _make_case(
            'stale-sb-head', 'sizing.partition', 'quota exhausted',
            blocker={**part_blk, 'observed_git': {'dirty': True, 'head': head1}},
            intents={'execute-plan-plan-commit.json': {'parent': head1, 'result': 'clean'}},
        )
        self.assertNotIn('pending_commit_state', out_stale_sb['technical_details'])

        # Coexisting prepared partition-commit + hook-pending code-commit -> 'hook_or_drift' wins over 'prepared_replay'!
        out_multi = _make_case(
            'multi-intent', 'sizing.partition', 'interrupted',
            blocker=part_blk,
            intents={
                'execute-plan-partition-commit.json': {'parent': head2, 'prepare': {'journal': 'm'}},
                'execute-plan-code-commit.json': {'parent': head2, 'result': 'again'},
            },
        )
        self.assertEqual(out_multi['technical_details'].get('pending_commit_state'), 'hook_or_drift')

        # Direct unit checks on lr.classify_pending_commit_intent when effective_head=None and worktree_missing=False!
        self.assertEqual(
            lr.classify_pending_commit_intent(
                {'partition-commit': (True, {'parent': head1, 'result': 'clean'})},
                None, worktree_missing=False, partition_exists=False,
            ),
            'hook_or_drift',
        )
        self.assertIsNone(
            lr.classify_pending_commit_intent(
                {'partition-commit': (True, {'parent': head1, 'result': 'clean'})},
                None, worktree_missing=False, partition_exists=True,
            ),
        )
        self.assertEqual(
            lr.classify_pending_commit_intent(
                {'jump-commit': (True, {'parent': head1, 'subject': 'jump'})},
                None, worktree_missing=False, jump_exists=False,
            ),
            'hook_or_drift',
        )
        self.assertIsNone(
            lr.classify_pending_commit_intent(
                {'jump-commit': (True, {'parent': head1, 'subject': 'jump'})},
                None, worktree_missing=False, jump_exists=True,
            ),
        )
        # V2R31-3: recorded uncommitted execute-plan-acceptance.json MUST suppress switch-context / supply-review /
        # resume-stage / duplicate accept-plan in run_watch.inspect_run and direct workflow resume (or hook_or_drift)!
        self.assertEqual(
            lr.classify_pending_commit_intent({}, head1, acceptance_pending=(True, {'context': {'head': head1}})),
            'prepared_replay',
        )
        self.assertEqual(
            lr.classify_pending_commit_intent({}, head2, acceptance_pending=(True, {'context': {'head': head1}})),
            'hook_or_drift',
        )
        self.assertEqual(
            lr.classify_pending_commit_intent({}, head1, acceptance_pending=(True, None)),
            'hook_or_drift',
        )
        self.assertIsNone(
            lr.classify_pending_commit_intent(
                {}, head1, partition_exists=True, acceptance_pending=(True, {'context': {'head': head1}}),
            ),
        )
        # V2R32-1: Landed acceptance-commit with permanently retained acceptance.json is concluded state (NOT pending)!
        self.assertIsNone(
            lr.classify_pending_commit_intent(
                {'acceptance-commit': (True, {'parent': head2, 'result': 'accepted_by_human'})},
                head1, acceptance_pending=(True, {'context': {'head': head2}}),
            ),
        )
        self.assertIsNone(
            lr.classify_pending_commit_intent(
                {'acceptance-commit': (True, {'parent': head2, 'result': 'accepted_by_human'})},
                head1, blocker_unknown_state=True, acceptance_pending=(True, {'context': {'head': head2}}),
            ),
        )
        self.assertEqual(
            lr.classify_pending_commit_intent(
                {}, head1, blocker_unknown_state=True, acceptance_pending=(True, {'context': {'head': head1}}),
            ),
            'hook_or_drift',
        )
        # V2R32-1 inspect_run parity: post-acceptance sizing failures (quota AND stage-blocker) MUST NOT set pending_commit_state!
        for sz_name, sz_node, sz_err, sz_blk in (
            ('sizing_quota', 'sizing.size_modules', 'OpenAI quota exhausted', None),
            (
                'sizing_blocker',
                'sizing.partition',
                'invalid sizing output',
                {
                    'status': 'blocked', 'stage': 'size_modules', 'module': 'partition',
                    'category': 'unknown_state', 'reason': 'invalid sizing output', 'resume_from': 'size_modules',
                },
            ),
        ):
            with self.subTest(case=sz_name):
                sub_sz = self.tmp / f'post-acc-{sz_name}'
                sub_sz.mkdir()
                blk_sz_path = sub_sz / 'artifacts' / 'runs' / RUN_ID / 'execute-plan-stage-blocker.json'
                sz_err_full = f'{sz_err}; diagnostics={blk_sz_path}' if sz_blk is not None else sz_err
                run_sz, art_sz = _make_run_record(
                    sub_sz, status='failed', first_failed_node=sz_node, node_error=sz_err_full, working_path=sub_sz,
                )
                (art_sz / 'execute-plan-acceptance.json').write_text(
                    json.dumps({'context': {'head': head1, 'plan': 'docs/plans/p.md'}}), encoding='utf-8',
                )
                (art_sz / 'execute-plan-acceptance-commit.json').write_text(
                    json.dumps({'parent': head1, 'result': 'accepted_by_human', 'subject': 'plan review (plan): accepted_by_human'}),
                    encoding='utf-8',
                )
                if sz_blk is not None:
                    (art_sz / 'execute-plan-stage-blocker.json').write_text(json.dumps(sz_blk), encoding='utf-8')
                with patch.object(rw, '_read_worktree_ref', return_value=('execute-plan/test', head2, False)):
                    info_sz = self._inspect(run_sz)
                self.assertNotIn('pending_commit_state', info_sz['technical_details'])
                joined_sz = '\n'.join(info_sz['recovery_options'])
                if sz_blk is None:
                    self.assertIn('switch-context', joined_sz)
                else:
                    self.assertIn('resume-stage', joined_sz)

        # V2R32-5 & V2R32-7: drift error regex covers plan_acceptance.context / _apply_plan_acceptance errors,
        # and inspect_run classifies both drift node_errors and corrupt execute-plan-acceptance.json as hook_or_drift!
        for drift_msg in (
            'workspace changed outside the plan',
            'startup acceptance requires the untouched approved checkout before review',
            'startup acceptance requires the exact committed plan bytes and mode',
            'working journal differs from prior evidence',
            'staged plan differs from the proposed draft',
            'interrupted draft differs from the complete receipt; re-review the current draft',
            'Git filters would change the accepted bytes',
            'unsafe review journal path',
            'review history does not start at the approved revision',
            'unexpected commit in plan review history',
            'review round does not match current HEAD',
        ):
            self.assertTrue(lr.is_prepared_commit_drift_error(drift_msg), drift_msg)
        self.assertFalse(lr.is_prepared_commit_drift_error('OpenAI quota exhausted'))
        for drift_case, drift_err, raw_acc in (
            ('ws_drift', 'workspace changed outside the plan', json.dumps({'context': {'head': head1, 'plan': 'docs/plans/p.md'}})),
            ('startup_drift', 'startup acceptance requires the untouched approved checkout before review', json.dumps({'context': {'head': head1, 'plan': 'docs/plans/p.md'}})),
            ('corrupt_acc', 'OpenAI quota exhausted', '{bad'),
        ):
            with self.subTest(case=drift_case):
                sub_d = self.tmp / f'acc-drift-{drift_case}'
                sub_d.mkdir()
                run_d, art_d = _make_run_record(
                    sub_d, status='failed', first_failed_node='review_plan.plan_route',
                    node_error=drift_err, working_path=sub_d,
                )
                (art_d / 'execute-plan-acceptance.json').write_text(raw_acc, encoding='utf-8')
                with patch.object(rw, '_read_worktree_ref', return_value=('execute-plan/test', head1, False)):
                    info_d = self._inspect(run_d)
                self.assertEqual(info_d['technical_details'].get('pending_commit_state'), 'hook_or_drift')
                joined_d = '\n'.join(info_d['recovery_options'])
                self.assertNotIn('Replay the prepared commit directly', joined_d)
                self.assertNotIn('switch-context', joined_d)
                if raw_acc == '{bad':
                    self.assertTrue(info_d['technical_details'].get('artifact_errors'))
        for case_name, node_id, node_err, extra_files in (
            (
                'quota_plan_receipt',
                'review_plan.plan_receipt',
                'OpenAI quota exhausted',
                {
                    'execute-plan-recovery.json': {'kind': 'plan', 'scope': 'plan', 'sha': head1, 'reason': 'quota exhausted'},
                    'execute-plan-stage-blocker.json': {
                        'status': 'blocked', 'stage': 'review_plan.plan_review', 'category': 'environment_unavailable',
                        'reason': 'quota exhausted', 'resume_from': 'review_plan.plan_review',
                    },
                },
            ),
            (
                'plan_exhausted',
                'review_plan.plan_result',
                'plan review exhausted: 10 rounds completed',
                {
                    'execute-plan-plan-commit.json': {'parent': head2, 'result': 'again', 'subject': 'plan review (plan): apply findings'},
                },
            ),
        ):
            with self.subTest(case=case_name):
                sub_acc = self.tmp / f'acc-{case_name}'
                sub_acc.mkdir()
                run_acc, art_acc = _make_run_record(
                    sub_acc, status='failed', first_failed_node=node_id, node_error=node_err, working_path=sub_acc,
                )
                for fname, payload in extra_files.items():
                    (art_acc / fname).write_text(json.dumps(payload), encoding='utf-8')
                (art_acc / 'execute-plan-acceptance.json').write_text(
                    json.dumps({'context': {'head': head1, 'plan': 'docs/plans/p.md'}}), encoding='utf-8',
                )
                with patch.object(rw, '_read_worktree_ref', return_value=('execute-plan/test', head1, False)):
                    info = self._inspect(run_acc)
                self.assertEqual(info['technical_details'].get('pending_commit_state'), 'prepared_replay')
                joined = '\n'.join(info['recovery_options'])
                self.assertIn(f'archon workflow resume {RUN_ID}', joined)
                self.assertNotIn('switch-context', joined)
                self.assertNotIn('supply-review', joined)
                self.assertNotIn('accept-plan', joined)
                self.assertNotIn('resume-stage --from plan_review', joined)
                # Negative control: drifted HEAD -> hook_or_drift!
                with patch.object(rw, '_read_worktree_ref', return_value=('execute-plan/test', head2, False)):
                    info_drift = self._inspect(run_acc)
                self.assertEqual(info_drift['technical_details'].get('pending_commit_state'), 'hook_or_drift')
                self.assertNotIn('switch-context', '\n'.join(info_drift['recovery_options']))

        # V2R31-2: code_action verification_failed with co-occurring recovery + valid replacement surfaces replacement guidance!
        import recovery_policy as rp
        sub_ca = self.tmp / 'ca-repl'
        sub_ca.mkdir()
        run_ca, art_ca = _make_run_record(
            sub_ca, status='failed', first_failed_node='final_review.code_action',
            node_error='verify failed', working_path=sub_ca,
        )
        blk_ca = {
            'status': 'blocked', 'stage': 'final_review.code_action', 'module': 'final-plan',
            'category': 'verification_failed', 'reason': 'verify failed', 'resume_from': 'final_review.code_review',
        }
        rec_ca = {'kind': 'code', 'scope': {'scope': 'final-plan'}, 'sha': head1, 'reason': 'blocked'}
        self.assertTrue(rp.cooccurring_recovery_applies('final_review.code_action', rec_ca, blk_ca, 'final-plan'))
        (art_ca / 'execute-plan-recovery.json').write_text(json.dumps(rec_ca), encoding='utf-8')
        (art_ca / 'execute-plan-replacement.json').write_text(json.dumps({'token': 't', 'report': {'findings': []}}), encoding='utf-8')
        (art_ca / 'execute-plan-stage-blocker.json').write_text(json.dumps(blk_ca), encoding='utf-8')
        (art_ca / 'execute-plan-scope.json').write_text(json.dumps({'scope': 'final-plan', 'base': head2}), encoding='utf-8')
        with patch.object(rw, '_read_worktree_ref', return_value=('execute-plan/test', head1, False)):
            info_ca = self._inspect(run_ca)
        joined_ca = '\n'.join(info_ca['recovery_options'])
        self.assertIn('supply-review', joined_ca)
        self.assertIn('resume-stage --from review', joined_ca)
        # Quota variant of code_action verification_failed with valid replacement also surfaces supply-review guidance!
        opts_ca_q = rw._failure_recovery_options(
            RUN_ID, 'final_review.code_action', 'quota exhausted', None,
            recovery_active=rec_ca, stage_blocker_active=blk_ca,
            has_decisions=False, has_replacement=True,
        )
        self.assertIn('supply-review', '\n'.join(opts_ca_q))
        # V2R32-3: blocker_has_instructions + has_valid_replacement + blocker_verification_failed surfaces supply-review,
        # while non-verification_failed blocker_has_instructions omits verification failed / supply-review!
        blk_ca_instr = {**blk_ca, 'instructions': {'target': 'code_review', 'note': 'keep X'}}
        opts_ca_instr = rw._failure_recovery_options(
            RUN_ID, 'final_review.code_action', 'verify failed', None,
            recovery_active=rec_ca, stage_blocker_active=blk_ca_instr,
            has_decisions=False, has_replacement=True,
        )
        joined_ca_instr = '\n'.join(opts_ca_instr)
        self.assertIn('verification failed', joined_ca_instr)
        self.assertIn('supply-review', joined_ca_instr)
        self.assertIn('carry forward the recorded decision', joined_ca_instr)
        blk_ca_instr_nonvf = {**blk_ca_instr, 'category': 'unknown_state'}
        opts_ca_instr_nonvf = rw._failure_recovery_options(
            RUN_ID, 'final_review.code_action', 'review stopped', None,
            recovery_active=rec_ca, stage_blocker_active=blk_ca_instr_nonvf,
            has_decisions=False, has_replacement=True,
        )
        joined_ca_instr_nonvf = '\n'.join(opts_ca_instr_nonvf)
        self.assertNotIn('verification failed', joined_ca_instr_nonvf)
        self.assertNotIn('supply-review', joined_ca_instr_nonvf)
        # V2R32-9 (T-V2R32-4): non-quota non_receipt_blocker_needs_resume with category != verification_failed omits verification failed / supply-review!
        blk_ca_nonvf = {**blk_ca, 'category': 'unknown_state'}
        opts_ca_nonvf = rw._failure_recovery_options(
            RUN_ID, 'final_review.code_action', 'review stopped', None,
            recovery_active=rec_ca, stage_blocker_active=blk_ca_nonvf,
            has_decisions=False, has_replacement=True,
        )
        joined_ca_nonvf = '\n'.join(opts_ca_nonvf)
        self.assertIn('A replacement review is already recorded; run `resume-stage --from review` to clear the pending stage blocker before resuming.', joined_ca_nonvf)
        self.assertNotIn('verification failed', joined_ca_nonvf)
        self.assertNotIn('supply-review', joined_ca_nonvf)
        # V2R34-4 (AN-V2R34-2): plan_recovery with has_decisions=True + has_valid_replacement=True + accept_plan_allowed=True
        # MUST instruct refreshing the replacement via recovery-context + supply-review before acceptance-context + accept-plan!
        plan_rec_dec = {'kind': 'plan', 'scope': 'plan', 'sha': head1, 'reason': 'blocked', 'report': {'findings': []}}
        plan_blk_dec = {
            'status': 'blocked', 'stage': 'review_plan.plan_review', 'category': 'human_decision_required',
            'reason': 'need answer', 'decision_questions': ['Use OAuth or SAML?'],
        }
        opts_dec_repl_blk = rw._failure_recovery_options(
            RUN_ID, 'review_plan.plan_method', 'blocked', None,
            recovery_active=plan_rec_dec, stage_blocker_active=plan_blk_dec,
            has_decisions=True, has_replacement=True,
        )
        accept_line_blk = [o for o in opts_dec_repl_blk if 'accept-plan' in o][0]
        self.assertIn('refresh the supplied replacement via recovery-context + supply-review', accept_line_blk)
        opts_dec_norepl_blk = rw._failure_recovery_options(
            RUN_ID, 'review_plan.plan_method', 'blocked', None,
            recovery_active=plan_rec_dec, stage_blocker_active=plan_blk_dec,
            has_decisions=True, has_replacement=False,
        )
        accept_line_norepl = [o for o in opts_dec_norepl_blk if 'accept-plan' in o][0]
        self.assertNotIn('refresh the supplied replacement', accept_line_norepl)
        opts_dec_repl_noblk = rw._failure_recovery_options(
            RUN_ID, 'review_plan.plan_receipt', 'blocked', None,
            recovery_active=plan_rec_dec, stage_blocker_active=None,
            has_decisions=True, has_replacement=True,
        )
        self.assertIn('after refreshing the supplied replacement', '\n'.join(opts_dec_repl_noblk))
        opts_dec_norepl_noblk = rw._failure_recovery_options(
            RUN_ID, 'review_plan.plan_receipt', 'blocked', None,
            recovery_active=plan_rec_dec, stage_blocker_active=None,
            has_decisions=True, has_replacement=False,
        )
        accept_line_norepl_noblk = [o for o in opts_dec_norepl_noblk if 'accept-plan' in o][0]
        self.assertNotIn('refreshing the supplied replacement', accept_line_norepl_noblk)

    def test_skill_doc_contains_version_and_background_notification_contract(self):
        text = (SKILL / 'SKILL.md').read_text(encoding='utf-8')
        self.assertRegex(d.version(), r'^\d+\.\d+\.\d+$')
        self.assertIn('### Waiting and background notifications', text)
        self.assertIn('archon workflow wait <run-id> --json', text)
        self.assertIn('does **not** count as notification', text)
        self.assertIn('re-attach', text)
        self.assertIn('never misreport a pure technical failure as requiring a human product decision', text)
        self.assertIn('owner_lost', text)

    def test_adopted_simplify_stages_match_stage_blockers(self):
        blocker_verified = {
            'stage': 'modules.simplify_verified', 'status': 'blocked', 'category': 'verification_failed',
            'resume_from': 'simplify', 'module': 'U2', 'reason': 'simplify verification failed',
        }
        blocker_agent = {
            'stage': 'modules.simplify', 'status': 'blocked', 'category': 'missing_input',
            'resume_from': 'simplify', 'module': 'U2', 'reason': 'need human clarification',
        }
        # Positive: all adopted_simplify* leaves match simplify-stage blockers for the active module.
        for leaf in ('adopted_simplify_route', 'adopted_simplify_method', 'adopted_simplify_skipped', 'adopted_simplify_verified'):
            self.assertTrue(rw.stage_blocker_applies(leaf, 'diagnostics=/tmp/b.json', blocker_verified, current_scope='U2'), leaf)
        self.assertTrue(rw.stage_blocker_applies('adopted_simplify', '', blocker_agent, current_scope='U2'))
        # Negative: driver-gated leaves require diagnostics= marker, matching scope, and compatible stage.
        self.assertFalse(rw.stage_blocker_applies('adopted_simplify_verified', 'plain failure without marker', blocker_verified, current_scope='U2'))
        self.assertFalse(rw.stage_blocker_applies('adopted_simplify_verified', 'diagnostics=/tmp/b.json', blocker_verified, current_scope='U3'))
        self.assertFalse(rw.stage_blocker_applies('adopted_simplify', '', blocker_agent, current_scope='U3'))
        wrong_stage = dict(blocker_verified, stage='modules.implement')
        self.assertFalse(rw.stage_blocker_applies('adopted_simplify_verified', 'diagnostics=/tmp/b.json', wrong_stage, current_scope='U2'))
        # Negative: even when current_scope is None, non-module blockers (plan/partition/final-plan) never match.
        for bad_mod in ('plan', 'partition', 'final-plan'):
            non_mod_blocker = dict(blocker_verified, module=bad_mod)
            self.assertFalse(rw.stage_blocker_applies('adopted_simplify_verified', 'diagnostics=/tmp/b.json', non_mod_blocker, current_scope=None), bad_mod)
            non_mod_agent = dict(blocker_agent, module=bad_mod)
            self.assertFalse(rw.stage_blocker_applies('adopted_simplify', '', non_mod_agent, current_scope=None), bad_mod)


class DetachedArchonAcceptanceTests(unittest.TestCase):
    """Real Archon `--detach` + `workflow wait --json` + `resume --detach` end-to-end acceptance tests."""

    def setUp(self):
        if shutil.which('archon') is None:
            self.skipTest('archon CLI not on PATH')
        self.enterContext(patch.dict(os.environ, clear=False))
        isolate_fixture_env(os.environ)
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.archon_home = self.root / 'archon'
        self.env = {
            **os.environ,
            'ARCHON_HOME': str(self.archon_home),
            'ARCHON_TELEMETRY_DISABLED': '1',
            'DATABASE_URL': '',
            'PYTHONDONTWRITEBYTECODE': '1',
        }
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self._run(['git', 'init', '-q', '-b', 'main'], cwd=self.repo)
        self._run(['git', 'config', 'user.name', 'Fixture User'], cwd=self.repo)
        self._run(['git', 'config', 'user.email', 'fixture@example.com'], cwd=self.repo)
        self.plan = Path('docs/plans/example-plan.md')
        (self.repo / self.plan.parent).mkdir(parents=True, exist_ok=True)
        (self.repo / self.plan).write_text('### U1. Detached notification acceptance test\n', encoding='utf-8')
        self._run(['git', 'add', str(self.plan)], cwd=self.repo)
        self._run(['git', 'commit', '-qm', 'initial plan'], cwd=self.repo)
        self.base_rev = self._run(['git', 'rev-parse', 'HEAD'], cwd=self.repo)
        self.project = json.loads(self._run(['archon', 'project', 'add', str(self.repo), '--json']))

    def _run(self, cmd, *, cwd=None, input_text=None, ok=True):
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else str(self.repo),
            env=self.env,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if ok and proc.returncode != 0:
            raise AssertionError(f'command failed ({proc.returncode}): {cmd}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}')
        return proc.stdout.strip() if ok else proc

    def _prepare_worktree_and_runtime(self, branch_suffix, agent_script_body):
        worktree = self.root / f'wt-{branch_suffix}'
        branch = d.branch(str(self.plan), self.base_rev)
        self._run(['git', 'worktree', 'add', '-q', '-b', branch, str(worktree), self.base_rev], cwd=self.repo)
        gitdir = Path(self._run(['git', '-C', str(worktree), 'rev-parse', '--path-format=absolute', '--absolute-git-dir']))
        runtime = gitdir / 'execute-plan-runtime'
        shutil.copytree(SKILL / 'scripts', runtime / 'scripts')
        shutil.copytree(SKILL / 'assets', runtime / 'assets')
        shutil.copytree(SKILL / 'templates', runtime / 'templates')
        shutil.copy2(SKILL / 'SKILL.md', runtime / 'SKILL.md')

        agent_path = self.root / f'fake_agent_{branch_suffix}.py'
        agent_path.write_text(agent_script_body, encoding='utf-8')

        wf_path = runtime / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml'
        raw = wf_path.read_text(encoding='utf-8')
        rewritten = self._replace_prompts_with_fake_agent(raw, agent_path)
        # Structural sanity checks: no live prompt/output_format blocks left, and real Archon validates it cleanly.
        self.assertIsNone(re.search(r'^\s*prompt:', rewritten, re.M))
        self.assertIsNone(re.search(r'^\s*output_format:', rewritten, re.M))
        wf_path.write_text(rewritten, encoding='utf-8')
        self._run(['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(runtime / 'assets')], cwd=worktree)
        return worktree, runtime

    @staticmethod
    def _replace_prompts_with_fake_agent(yaml_text, agent_path):
        """Replace agent `prompt:` nodes with deterministic bash nodes calling `agent_path` (no model calls)."""
        lines = yaml_text.splitlines(keepends=True)
        out = []
        i = 0
        current_id = None
        while i < len(lines):
            line = lines[i]
            m_id = re.match(r'^(\s*)-\s+id:\s*([A-Za-z0-9_-]+)\s*$', line)
            if m_id:
                current_id = m_id.group(2)
                out.append(line)
                i += 1
                continue
            m_prompt = re.match(r'^(\s*)prompt:\s*.*$', line)
            if m_prompt and current_id is not None:
                indent = m_prompt.group(1)
                cmd = f'{shlex.quote(sys.executable)} {shlex.quote(str(agent_path))} {shlex.quote(current_id)}'
                if current_id == 'size_modules' and lines[i + 1].strip() == '$sizing_context.output':
                    cmd = f'context=$sizing_context.output\n{indent}  printf %s "$context" | {cmd}'
                out.append(f'{indent}bash: |\n{indent}  {cmd}\n')
                i += 1
                while i < len(lines):
                    nxt = lines[i]
                    if nxt.strip() == '' or (len(nxt) - len(nxt.lstrip(' '))) > len(indent):
                        i += 1
                    else:
                        break
                continue
            m_drop = re.match(r'^(\s*)(output_format|model|provider):\s*.*$', line)
            if m_drop and current_id is not None:
                indent = m_drop.group(1)
                i += 1
                while i < len(lines):
                    nxt = lines[i]
                    if nxt.strip() == '' or (len(nxt) - len(nxt.lstrip(' '))) > len(indent):
                        i += 1
                    else:
                        break
                continue
            out.append(line)
            i += 1
        return ''.join(out)

    def _register_host_watcher(self, driver, run_id, inbox, *, timeout=None, cwd=None):
        """Simulate a host completion listener that wakes the initiating session with zero user messages."""
        cmd = [sys.executable, str(driver), 'watch-run', '--run', run_id]
        if timeout is not None:
            cmd.extend(['--timeout', str(timeout)])
        watch_cwd = str(self.repo if cwd is None else cwd)

        def _worker():
            proc = subprocess.run(
                cmd,
                cwd=watch_cwd,  # Initiating session may run in main checkout or even outside any Git repo.
                env=self.env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            if proc.returncode != 0:
                inbox.put({'error': proc.stderr or proc.stdout, 'returncode': proc.returncode})
            else:
                inbox.put(json.loads(proc.stdout))

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return thread

    def _failed_sizing_run(self, mode):
        self.env['SIZING_FIXTURE'] = mode
        agent = r'''
import json, os, sys
from pathlib import Path
if sys.argv[1] == 'plan_review':
    print(json.dumps(dict(coverage_complete=True, findings=[], blockers=[], summary='clean',
                          skills=[], missing_tasks=[], decisions=[], prerequisites=[])))
elif sys.argv[1] == 'size_modules':
    calls = Path(os.environ['ARTIFACTS_DIR']) / 'sizing-calls'
    first = not calls.exists()
    with calls.open('a') as log:
        print(json.dumps(sys.stdin.read()), file=log)
    if first and os.environ['SIZING_FIXTURE'] == 'question':
        sys.exit('Keep U1?')
    print(json.dumps(dict(modules=[dict(refs=['U2' if first else 'U1'], reason='unit', acceptance='works')])))
else:
    sys.exit('fixture stops after partition')
'''
        worktree, runtime = self._prepare_worktree_and_runtime('sizing', agent)
        self._run(['archon', 'workflow', 'run', 'execute-plan', '--project', self.project['project']['id'],
                   '--cwd', str(worktree), '--no-worktree', '--workflow-source', str(runtime / 'assets'),
                   '--input', f'plan={self.plan}', '--input', f'rev={self.base_rev}', '--input', f'home={runtime}'], ok=False)
        calls, = self.archon_home.rglob('sizing-calls')
        self.assertEqual(len(calls.read_text().splitlines()), 1)
        self.env.update(ARTIFACTS_DIR=str(calls.parent), INPUTS_REV=self.base_rev)
        driver = [sys.executable, str(runtime / 'scripts' / 'execute_plan.py')]
        event = json.loads(self._run(driver + ['inspect-run', '--run', calls.parent.name], cwd=worktree))
        expected = 'sizing.size_modules' if mode == 'question' else 'sizing.partition'
        self.assertEqual(event['stuck_node'], expected, event)
        if mode == 'coverage':
            self.assertIn('cover every plan unit exactly once', event['technical_details']['error'])
        return worktree, driver, calls

    def test_sizing_resume_requires_and_forwards_decision(self):
        wt, driver, calls = self._failed_sizing_run('question')
        resume = ['archon', 'workflow', 'resume', calls.parent.name]
        self._run(driver + ['record-stage-failure', 'sizing.size_modules', '--category', 'human_decision_required',
                            '--question', 'Keep U1?'], cwd=wt)
        self._run(resume, cwd=wt, ok=False)
        self.assertEqual(len(calls.read_text().splitlines()), 1)
        self.assertFalse((calls.parent / 'execute-plan-partition.json').exists())
        event = json.loads(self._run(driver + ['inspect-run', '--run', calls.parent.name], cwd=wt))
        self.assertEqual(event['stuck_node'], 'sizing.sizing_context', event)
        self.assertEqual(event['decisions'], ['Keep U1?'], event)
        self._run(driver + ['resume-stage', '--from', 'size_modules', '--note', 'Keep U1 together'], cwd=wt)
        self._run(resume, cwd=wt, ok=False)
        first, second = calls.read_text().splitlines()
        self.assertNotIn('Keep U1 together', first)
        self.assertIn('Keep U1 together', second)
        self.assertTrue((calls.parent / 'execute-plan-partition.json').exists())

    def test_sizing_resume_replaces_rejected_coverage(self):
        wt, driver, calls = self._failed_sizing_run('coverage')
        partition = calls.parent / 'execute-plan-partition.json'
        self.assertFalse(partition.exists())
        self._run(driver + ['resume-stage', '--from', 'size_modules'], cwd=wt)
        self._run(['archon', 'workflow', 'resume', calls.parent.name], cwd=wt, ok=False)
        self.assertEqual(len(calls.read_text().splitlines()), 2)
        self.assertEqual(json.loads(partition.read_text())['modules'][0]['refs'], ['U1'])

    def test_sizing_resume_replays_partition_after_commit_before_node_completion(self):
        wt, driver, calls = self._failed_sizing_run('coverage')
        # Simulate the interrupted node having committed before Archon recorded its completion.
        rev = self._run(['git', 'rev-parse', 'HEAD'], cwd=wt)
        proposal = {'modules': [dict(refs=['U1'], reason='saved', acceptance='works')]}
        self._run(driver + ['prepare', rev], cwd=wt, input_text=json.dumps(proposal))
        committed = self._run(['git', 'rev-parse', 'HEAD'], cwd=wt)
        self.assertNotEqual(committed, rev)
        self._run(['archon', 'workflow', 'resume', calls.parent.name], cwd=wt, ok=False)
        self.assertEqual(len(calls.read_text().splitlines()), 1)
        self.assertEqual(self._run(['git', 'rev-parse', 'HEAD'], cwd=wt), committed)
        scope = json.loads((calls.parent / 'execute-plan-scope.json').read_text())
        self.assertEqual(scope['reason'], 'saved')

    def test_detached_decisions_resume_technical_failure_and_completion_notify_proactively(self):
        agent_code = r'''
import json, os, subprocess, sys
from pathlib import Path

node = sys.argv[1]
artifacts = Path(os.environ['ARTIFACTS_DIR'])
plan = Path('docs/plans/example-plan.md')

def report(*findings, decisions=(), missing_tasks=(), prerequisites=(), blockers=(), coverage_complete=True):
    return {
        'coverage_complete': coverage_complete,
        'findings': list(findings),
        'blockers': list(blockers),
        'summary': f'fixture {node}',
        'skills': ['fixture-reviewer 1.0.0'],
        'missing_tasks': list(missing_tasks),
        'decisions': list(decisions),
        'prerequisites': list(prerequisites),
        'external_review': None,
    }

replacement = artifacts / 'execute-plan-replacement.json'
if node in ('plan_review', 'code_review') and replacement.exists():
    rec = json.loads((artifacts / 'execute-plan-recovery.json').read_text(encoding='utf-8'))
    if node == rec['kind'] + '_review':
        print(json.dumps(json.loads(replacement.read_text(encoding='utf-8'))['report']))
        raise SystemExit(0)

if node == 'plan_review':
    text = plan.read_text(encoding='utf-8')
    if 'Decision:' in text:
        print(json.dumps(report()))
    else:
        plan.write_text(text + '\nDraft clarified pending two product choices.\n', encoding='utf-8')
        print(json.dumps(report(
            'needs two product choices',
            decisions=[
                'Should retries use exponential backoff?',
                'Preserve legacy /v1 header?',
            ],
        )))
elif node == 'size_modules':
    print(json.dumps({'modules': [{'refs': ['U1'], 'reason': 'single unit', 'acceptance': 'U1.txt exists'}]}))
elif node == 'implement':
    Path('U1.txt').write_text('implemented\n', encoding='utf-8')
    subprocess.run(['git', 'add', 'U1.txt'], check=True)
    subprocess.run(['git', 'commit', '-qm', 'implement U1'], check=True)
    print(json.dumps({'status': 'complete', 'not_published': True, 'behavior_change': False, 'verification': 'ok', 'verification_evidence': [], 'skills': ['fixture-worker 1.0'], 'blocker': None, 'handoff': None}))
elif node == 'code_review':
    print(json.dumps(report(
        'unable to complete security check',
        decisions=[],
        prerequisites=['renew CI token'],
        missing_tasks=['security review'],
        coverage_complete=False,
    )))
elif node == 'fix_code':
    print(json.dumps({'complete': True, 'behavior_change': False, 'evidence': 'fixed', 'verification_evidence': [], 'blocker': None}))
'''
        worktree, runtime = self._prepare_worktree_and_runtime('detached-lifecycle', agent_code)
        driver = SKILL / 'scripts' / 'execute_plan.py'
        pinned_driver = runtime / 'scripts' / 'execute_plan.py'
        inbox = queue.Queue()

        # 1. Detached start: initiating session records run_id and registers wakeup listener before ending turn.
        launched = json.loads(self._run([
            'archon', 'workflow', 'run', 'execute-plan',
            '--project', self.project['project']['id'],
            '--cwd', str(worktree),
            '--no-worktree',
            '--workflow-source', str(runtime / 'assets'),
            '--input', f'plan={self.plan}',
            '--input', f'rev={self.base_rev}',
            '--input', f'home={runtime}',
            '--detach', '--json',
        ]))
        self.assertTrue(launched['detached'])
        run_id = launched['runId']
        t1 = self._register_host_watcher(driver, run_id, inbox)

        # 2. Zero user messages: host completion event wakes initiating session with exact pending decisions.
        ev1 = inbox.get(timeout=90)
        t1.join(timeout=10)
        self.assertEqual(ev1['run_id'], run_id)
        self.assertEqual(ev1['notification_kind'], 'human_decision_required', ev1)
        self.assertEqual(ev1['decision_source'], 'recovery_report')
        self.assertEqual(ev1['stuck_node'], 'review_plan.plan_receipt')
        self.assertEqual(ev1['decisions'], [
            'Should retries use exponential backoff?',
            'Preserve legacy /v1 header?',
        ])
        self.assertTrue(ev1['requires_reattach'])

        # 3. User answers both decisions, supplies replacement review, resumes SAME run_id in background,
        #    and re-attaches wakeup listener.
        plan_file = worktree / self.plan
        plan_file.write_text(
            plan_file.read_text(encoding='utf-8')
            + '\nDecision: Should retries use exponential backoff? => Yes, capped at 30s.\n'
            + 'Decision: Preserve legacy /v1 header? => Yes, during v1 deprecation window.\n',
            encoding='utf-8',
        )
        artifacts = Path(ev1['artifacts_dir'])
        rec_env = {**self.env, 'ARTIFACTS_DIR': str(artifacts), 'INPUTS_REV': self.base_rev}
        tok1 = subprocess.check_output(
            [sys.executable, str(pinned_driver), 'recovery-context'],
            cwd=str(worktree), env=rec_env, text=True,
        ).strip()
        replacement_plan_review = {
            'coverage_complete': True,
            'findings': ['incorporated two human product decisions into plan draft'],
            'blockers': [],
            'summary': 'decisions incorporated into draft for commit before clean re-check',
            'skills': ['fixture-reviewer 1.0.0'],
            'missing_tasks': [],
            'decisions': [],
            'prerequisites': [],
            'external_review': None,
        }
        subprocess.run(
            [sys.executable, str(pinned_driver), 'supply-review', tok1],
            cwd=str(worktree), env=rec_env, input=json.dumps(replacement_plan_review), text=True, check=True,
        )

        resumed1 = json.loads(self._run([
            'archon', 'workflow', 'resume', run_id, '--detach', '--json',
        ], cwd=worktree))
        self.assertEqual(resumed1['runId'], run_id)
        t2 = self._register_host_watcher(driver, run_id, inbox)

        # 4. Next block is a pure technical failure (code_receipt missing_tasks + prerequisites, decisions=[]).
        #    Re-attached listener notifies initiating session and MUST NOT misreport as human_decision_required.
        ev2 = inbox.get(timeout=90)
        t2.join(timeout=10)
        self.assertEqual(ev2['run_id'], run_id)
        self.assertEqual(ev2['notification_kind'], 'technical_failure', ev2)
        self.assertEqual(ev2['decisions'], [])
        self.assertEqual(ev2['stuck_node'], 'modules.review_code.code_receipt')
        self.assertEqual(ev2['technical_details']['recovery']['prerequisites'], ['renew CI token'])
        self.assertEqual(ev2['technical_details']['recovery']['missing_tasks'], ['security review'])
        self.assertTrue(ev2['recovery_options'])
        self.assertTrue(ev2['requires_reattach'])

        # 5. Operator fixes technical failure, supplies clean code review, resumes SAME run_id in background,
        #    and re-attaches wakeup listener.
        tok2 = subprocess.check_output(
            [sys.executable, str(pinned_driver), 'recovery-context'],
            cwd=str(worktree), env=rec_env, text=True,
        ).strip()
        clean_code_review = {
            'coverage_complete': True,
            'findings': [],
            'blockers': [],
            'summary': 'security check completed clean',
            'skills': ['fixture-reviewer 1.0.0'],
            'missing_tasks': [],
            'decisions': [],
            'prerequisites': [],
            'external_review': None,
        }
        subprocess.run(
            [sys.executable, str(pinned_driver), 'supply-review', tok2],
            cwd=str(worktree), env=rec_env, input=json.dumps(clean_code_review), text=True, check=True,
        )

        resumed2 = json.loads(self._run([
            'archon', 'workflow', 'resume', run_id, '--detach', '--json',
        ], cwd=worktree))
        self.assertEqual(resumed2['runId'], run_id)
        t3 = self._register_host_watcher(driver, run_id, inbox)

        # 6. Run completes cleanly -> final proactive completion notification delivered.
        ev3 = inbox.get(timeout=90)
        t3.join(timeout=10)
        self.assertEqual(ev3['run_id'], run_id)
        self.assertEqual(ev3['notification_kind'], 'completed', ev3)
        self.assertEqual(ev3['decisions'], [])
        self.assertFalse(ev3['requires_reattach'])

    def test_detached_pure_technical_stage_failure_and_real_timeout_deadline(self):
        gate_dir = self.root / 'gate'
        gate_dir.mkdir()
        ready_file = gate_dir / 'plan_review_started'
        release_file = gate_dir / 'release_plan_review'
        agent_code = f'''
import json, sys, time
from pathlib import Path
node = sys.argv[1]
if node == 'plan_review':
    Path({str(ready_file)!r}).write_text('started', encoding='utf-8')
    deadline = time.monotonic() + 25.0
    while not Path({str(release_file)!r}).exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    print(json.dumps({{
        'coverage_complete': True,
        'findings': [],
        'blockers': [],
        'summary': 'clean',
        'skills': ['fixture-reviewer 1.0.0'],
        'missing_tasks': [],
        'decisions': [],
        'prerequisites': [],
        'external_review': None,
    }}))
elif node == 'size_modules':
    print(json.dumps({{'modules': [{{'refs': ['U1'], 'reason': 'single', 'acceptance': 'ok'}}]}}))
elif node == 'implement':
    print(json.dumps({{
        'status': 'blocked',
        'not_published': True,
        'behavior_change': False,
        'verification': 'blocked: dependency registry unreachable',
        'verification_evidence': [],
        'handoff': None,
        'skills': ['fixture-worker 1.0'],
        'blocker': {{
            'category': 'environment_unavailable',
            'reason': 'local package registry timed out (503)',
            'unblock_condition': 'restore registry connectivity and retry',
            'questions': [],
            'retryable': True,
        }},
    }}))
'''
        worktree, runtime = self._prepare_worktree_and_runtime('detached-tech-fail', agent_code)
        driver = SKILL / 'scripts' / 'execute_plan.py'
        inbox = queue.Queue()

        launched = json.loads(self._run([
            'archon', 'workflow', 'run', 'execute-plan',
            '--project', self.project['project']['id'],
            '--cwd', str(worktree),
            '--no-worktree',
            '--workflow-source', str(runtime / 'assets'),
            '--input', f'plan={self.plan}',
            '--input', f'rev={self.base_rev}',
            '--input', f'home={runtime}',
            '--detach', '--json',
        ]))
        run_id = launched['runId']

        # Wait deterministically until plan_review is paused on our release gate, then exercise real --timeout 1
        # from self.root (completely outside any Git repository) to verify SKILL.md's "callable from any directory".
        import time as _time
        t0 = _time.monotonic()
        while not ready_file.exists() and _time.monotonic() - t0 < 30.0:
            _time.sleep(0.05)
        self.assertTrue(ready_file.exists(), 'plan_review never reached release gate')

        t_to = self._register_host_watcher(driver, run_id, inbox, timeout=1, cwd=self.root)
        ev_to = inbox.get(timeout=30)
        t_to.join(timeout=10)
        self.assertEqual(ev_to['run_id'], run_id)
        self.assertEqual(ev_to['notification_kind'], 'timeout', ev_to)
        self.assertTrue(ev_to['requires_reattach'])

        # Release plan_review and re-attach watcher -> catches pure technical stage failure cleanly.
        release_file.write_text('go', encoding='utf-8')
        t_final = self._register_host_watcher(driver, run_id, inbox, cwd=self.root)
        ev = inbox.get(timeout=90)
        t_final.join(timeout=10)
        self.assertEqual(ev['run_id'], run_id)
        self.assertEqual(ev['notification_kind'], 'technical_failure', ev)
        self.assertEqual(ev['decisions'], [])
        self.assertEqual(ev['stuck_node'], 'modules.impl_verified')
        self.assertEqual(ev['technical_details']['stage_blocker']['category'], 'environment_unavailable')
        self.assertEqual(ev['branch'], d.branch(str(self.plan), self.base_rev))
        self.assertTrue(ev['recovery_options'])
        self.assertTrue(ev['requires_reattach'])


if __name__ == '__main__':
    unittest.main()
