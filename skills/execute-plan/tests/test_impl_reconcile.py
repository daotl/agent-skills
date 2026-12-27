"""Lifecycle tests for 1-shot impl_reconcile, fix_code recovery, crash windows, and audit trails."""
import json
import os
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

import test_implement_context as context
from verification_fixture import (
    VerificationEvidenceBase,
    d,
    make_entry,
    make_fix_receipt,
    make_impl_receipt,
    sd,
    ve,
)


class ImplReconcileLifecycleTest(VerificationEvidenceBase):
    def test_reconcile_gate_keeps_stopped_writer_audit(self):
        self.check_stopped_writer(reconcile=True, cli=False)

    def test_reconcile_cli_keeps_stopped_writer_audit(self):
        self.check_stopped_writer(reconcile=True, cli=True)

    def test_implementation_keeps_stopped_writer_audit(self):
        self.check_stopped_writer(reconcile=False, cli=False)

    def check_stopped_writer(self, *, reconcile, cli):
        self._start_module()
        if reconcile:
            Path('parser.py').write_text('x = 1\n')
            d.git('add', 'parser.py')
            d.git('commit', '-qm', 'implement')
            self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        target = 'impl_reconcile' if reconcile else 'implement'
        flag = dict(decision='parser', evidence='changed', routing='proceeded-and-flagged')
        red = [make_entry(red='missing API')]
        handoff = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[flag])
        blocker = dict(category='missing_input', reason='fixture', questions=[], retryable=False, unblock_condition=None)
        for skills, path in ((['broken 1.0', None], 'test_other.py'), (['writer 1.0'], 'test_parser.py'),
                             (['idle 1.0'], None)):
            if path:
                Path(path).write_text('assert True\n')
                d.git('add', path)
                d.git('commit', '-qm', path)
            receipt = make_impl_receipt(status='blocked', skills=skills, blocker=blocker,
                                        handoff=handoff if path == 'test_parser.py' else None,
                                        evidence=red if path == 'test_parser.py' else [])
            if cli:
                with patch('sys.stdin.read', return_value=json.dumps(receipt)):
                    sd.record_stage_failure_cli(d, ['modules.' + target, '--stdin-receipt'])
            else:
                with self.assertRaises(ValueError):
                    d.impl_verified(receipt, reconcile=reconcile)
            sd.prepare_stage_resume(d, resume_from=target)
        success = make_impl_receipt(evidence=[make_entry(added=['test_parser.py', 'test_other.py'])])
        self.assertEqual(d.impl_verified(success, reconcile=reconcile), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['settled_decision_conflicts'], [flag])
        self.assertEqual(d.load('verification')['evidence']['observation_history'], [red])
        self.assertCountEqual(d.load('implemented')[1], ['worker 1.0', 'writer 1.0'])

    def test_driver_rejected_implementation_keeps_only_committing_writers(self):
        self._start_module()
        for value, status in enumerate(('complete', 'failed')):
            Path('parser.py').write_text(f'x = {value}\n')
            d.git('add', 'parser.py')
            d.git('commit', '-qm', status)
            malformed = make_impl_receipt(status=status, skills=['invalid 1.0'], handoff={'proof_tests': []})
            with self.assertRaisesRegex(ValueError, 'handoff'):
                d.impl_verified(malformed)
            sd.prepare_stage_resume(d, resume_from='implement')
        Path('parser.py').write_text('x = 2  \n')
        d.git('commit', '-qam', 'revise value')
        for skill in ('writer 1.0', 'idle 1.0'):
            receipt = make_impl_receipt(skills=[skill], evidence=[make_entry(exception='manual')])
            with self.assertRaisesRegex(ValueError, 'git diff --check'):
                d.impl_verified(receipt)
            sd.prepare_stage_resume(d, resume_from='implement')
        Path('parser.py').write_text('x = 2\n')
        d.git('commit', '-qam', 'remove trailing whitespace')
        success = make_impl_receipt(skills=['finisher 2.0'], evidence=[make_entry(exception='manual')])
        self.assertEqual(d.impl_verified(success), 'impl-verified')
        self.assertEqual(d.load('implemented')[1], ['writer 1.0', 'finisher 2.0'])

    def test_return_to_implement_keeps_only_committing_reconcilers(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        self.assertEqual(d.impl_verified(make_impl_receipt(skills=['writer 1.0'])), 'reconcile')
        for skill, path in (('tester 1.0', 'test_a.py'), ('idle 1.0', None), ('tester 2.0', 'test_b.py')):
            if path:
                Path(path).write_text('assert True\n')
                d.git('add', path)
                d.git('commit', '-qm', path)
            stopped = make_impl_receipt(status='blocked', skills=[skill], blocker=dict(
                category='missing_input', reason='fixture', questions=[], retryable=False, unblock_condition=None))
            with self.assertRaises(ValueError):
                d.impl_verified(stopped, reconcile=True)
            if path == 'test_b.py':
                rec = d.load('impl-reconcile')
                self.assertEqual(sd.reconcile_surviving_skills(d, rec, d.head()), ['tester 1.0'])
                self.assertEqual([e['skills'] for e in rec.get('attempt_skill_commits', [])], [['tester 1.0']])
                self.assertEqual(rec['attempt_blocker']['inherited_skills'], ['tester 2.0'])
            sd.prepare_stage_resume(d, resume_from='implement' if path == 'test_b.py' else 'impl_reconcile')
        success = make_impl_receipt(skills=['finisher 3.0'], evidence=[make_entry(added=['test_a.py', 'test_b.py'])])
        self.assertEqual(d.impl_verified(success), 'impl-verified')
        self.assertEqual(d.load('implemented')[1], ['writer 1.0', 'tester 1.0', 'tester 2.0', 'finisher 3.0'])

    def test_interrupted_impl_worker_resume_keeps_committing_writers_only(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        store = d.store

        def interrupt(key, value):
            if key == 'impl-verified':
                raise KeyboardInterrupt
            store(key, value)

        for skill in ('writer 1.0', 'idle 2.0'):
            receipt = make_impl_receipt(skills=[skill], evidence=[make_entry(exception='manual')])
            with patch.object(d, 'store', interrupt), self.assertRaises(KeyboardInterrupt):
                d.impl_verified(receipt)
            if skill == 'idle 2.0':
                with patch('sys.stdin.read', return_value=json.dumps(receipt)):
                    sd.record_stage_failure_cli(d, ['modules.impl_verified', '--stdin-receipt'])
            sd.prepare_stage_resume(d, resume_from='implement')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        d.impl_verified(make_impl_receipt(skills=['finisher 3.0'], evidence=[make_entry(added=['test_parser.py'])]))
        self.assertEqual(d.load('implemented')[1], ['writer 1.0', 'finisher 3.0'])

    def test_interrupted_impl_marker_replays_all_writers(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(status='blocked', skills=['writer 1.0'], blocker=dict(
                category='missing_input', reason='fixture', questions=[], retryable=False, unblock_condition=None)))
        sd.prepare_stage_resume(d, resume_from='implement')
        store = d.store

        def interrupt(key, value):
            if key == 'impl-verified':
                raise OSError('interrupted')
            store(key, value)

        success = make_impl_receipt(skills=['finisher 2.0'], evidence=[make_entry(exception='manual')])
        with patch.object(d, 'store', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
            d.impl_verified(success)
        expected = ['writer 1.0', 'finisher 2.0']
        self.assertEqual(d.load('implemented')[1], expected)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('implemented')[1], expected)

    def test_reconcile_answer_keeps_quoted_question_across_technical_reblock(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        for category, questions, note in (('human_decision_required', ['Keep API?'], 'Yes'),
                                          ('environment_unavailable', [], None),
                                          ('environment_unavailable', ['Which runtime?'], 'Python')):
            sd.record_stage_blocker(d, stage='modules.impl_reconcile', category=category,
                                    reason='stopped', questions=questions)
            if questions:
                with self.assertRaisesRegex(ValueError, '--note'):
                    sd.prepare_stage_resume(d, resume_from='impl_reconcile')
            sd.prepare_stage_resume(d, resume_from='impl_reconcile', note=note)
            prompt = d.workflow_stage('impl_reconcile')
            self.assertIn('Yes', prompt)
            self.assertIn('"Keep API?"', prompt)
            if note == 'Python':
                self.assertIn('Which runtime?', prompt)
                self.assertIn('Python', prompt)

    def test_multi_unit_missing_uid_coverage_triggers_reconcile(self):
        ctx = self._start_module(partition=('U1,U3', 'U2'))
        Path('api.py').write_text('VALUE = 1\n')
        Path('test_api.py').write_text('from api import VALUE\nassert VALUE == 1\n')
        d.git('add', 'api.py', 'test_api.py')
        d.git('commit', '-qm', 'implement U1 and U3')

        # Only U1 reported, U3 omitted -> routes to 1-shot reconcile naming missing U3!
        partial_ev = make_impl_receipt(evidence=[make_entry('U1', added=['test_api.py'], red='missing API')])
        self.assertEqual(d.impl_verified(partial_ev), 'reconcile')
        rec = d.load('impl-reconcile')
        self.assertTrue(any('U3' in issue for issue in rec['issues']), rec['issues'])
        self.assertEqual(d.implementation_route(), 'reconcile')
        prompt = d.workflow_stage('impl_reconcile')
        self.assertIn('Evidence-only reconciliation', prompt)
        self.assertIn('U3', prompt)
        self.assertIn(rec['prior_head'], prompt)
        self.assertIn('prior_receipt.verification_evidence', prompt)
        self.assertIn('execute-plan-impl-reconcile.json', prompt)
        receipt = make_impl_receipt(evidence=[make_entry(uid, added=['test_api.py']) for uid in ('U1', 'U3')])
        self.assertEqual(d.impl_verified(receipt, reconcile=True), 'impl-verified')
        evidence = d.load('verification')['evidence']
        self.assertNotIn('missing API', str(evidence['entries']))
        merged = ve.merge_evidence(evidence, dict(behavior_change=False, entries=[]))
        self.assertIn('missing API', ve.format_code_review_context(merged))

    def test_one_shot_reconcile_readonly_backfill_reuses_verify_and_merges_proof_tests(self):
        ctx = self._start_module(config_text='template = "compound-engineering"\n')
        Path('parser.py').write_text('def parse(x):\n    return int(x)\n')
        Path('test_parser.py').write_text('from parser import parse\nassert parse("1") == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'implement U1')
        prior_head = d.head()

        handoff = {'simplified_through': None, 'proof_tests': [], 'settled_decision_conflicts': []}
        weak = make_impl_receipt(
            behavior_change=True,
            verification='tests passed',
            evidence=[],
            skills=['compound-engineering 1.0 (ce-work)'],
            handoff=handoff,
        )
        with patch.object(d, 'verify', wraps=d.verify) as verify_mock:
            self.assertEqual(d.impl_verified(weak), 'reconcile')
            # Idempotent replay returns 'reconcile' without re-running verify.
            self.assertEqual(d.impl_verified(weak), 'reconcile')
            self.assertEqual(verify_mock.call_count, 1)
            self.assertFalse(d.file_for('impl-verified').exists())
            self.assertTrue(d.file_for('impl-reconcile').exists())
            self.assertEqual(d.implementation_route(), 'reconcile')

            # Reconcile returns grounded evidence at unchanged HEAD -> reuses verify, no extra verify call!
            reconciled = make_impl_receipt(
                behavior_change=True,
                verification='python3 test_parser.py passed',
                evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
                skills=['compound-engineering 1.0 (ce-work)'],
                handoff=handoff,
            )
            self.assertEqual(d.impl_verified(reconciled, reconcile=True), 'impl-verified')
            self.assertEqual(verify_mock.call_count, 1)

        self.assertFalse(d.file_for('impl-reconcile').exists())
        self.assertEqual(d.load('impl-verified'), [ctx['scope'], ctx['base'], prior_head])
        # Verified test path merged automatically into handoff.proof_tests for simplify protection!
        self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_parser.py'])
        self.assertEqual(d.implementation_route(), 'simplify')

    def test_one_shot_reconcile_allows_appended_test_commit_and_reruns_verify(self):
        ctx = self._start_module(config_text='[[verify]]\npaths = ["test_parser.py"]\nrun = ["python3", "-B", "test_parser.py"]\n')
        Path('parser.py').write_text('def parse(x):\n    return int(x)\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1 without tests')
        prior_head = d.head()

        weak = make_impl_receipt(behavior_change=True, verification='looks good', evidence=[])
        with patch.object(d, 'verify', wraps=d.verify) as verify_mock:
            self.assertEqual(d.impl_verified(weak), 'reconcile')
            self.assertEqual(verify_mock.call_count, 1)

            # Reconcile appends a separate test commit on top of prior_head (without rewriting parser.py).
            Path('test_parser.py').write_text('from parser import parse\nassert parse("42") == 42\n')
            d.git('add', 'test_parser.py')
            d.git('commit', '-qm', 'add missing test for U1')
            new_head = d.head()
            self.assertNotEqual(new_head, prior_head)

            reconciled = make_impl_receipt(
                behavior_change=True,
                verification='python3 test_parser.py passed',
                evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
            )
            self.assertEqual(d.impl_verified(reconciled, reconcile=True), 'impl-verified')
            self.assertEqual(verify_mock.call_count, 2)
            self.assertEqual(d.load('verification')['driver'].count('python3 -B test_parser.py'), 1)

        self.assertEqual(d.load('impl-verified'), [ctx['scope'], ctx['base'], new_head])
        self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_parser.py'])
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        # Code review prompt receives structured verification_evidence; journals record compact summary.
        sha = d.begin('code')
        review_prompt = d.workflow_stage('code_review')
        self.assertIn('Implementation verification_evidence', review_prompt)
        self.assertIn('test_parser.py', review_prompt)
        self.assertEqual(d.review_action(sha, self.report()), 'clean')
        self.assertIn('Verification evidence: behavior_change=true', d.code_journal().read_text())
        self.assertIn('; evidence: behavior_change=true', d.modules_journal().read_text())

    def test_reconcile_rejects_amended_prior_head_and_second_incomplete_evidence(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1')

        weak = make_impl_receipt(behavior_change=True, verification='ok', evidence=[])
        self.assertEqual(d.impl_verified(weak), 'reconcile')

        # Non-replay impl_verified call (without --reconcile) with a divergent receipt fails closed while impl-reconcile is active!
        with self.assertRaisesRegex(ValueError, r'unknown_state.*active impl-reconcile state'):
            d.impl_verified(make_impl_receipt(
                behavior_change=True,
                verification='bypass reconcile attempt',
                evidence=[make_entry('U1', exception='skip reconcile', commands=[('python3 -m py_compile parser.py', 'ok')])],
            ))
        d.file_for('stage-blocker').unlink(missing_ok=True)

        # Second incomplete return stops as missing_input blocker (no 3rd reconcile loop).
        with self.assertRaisesRegex(ValueError, r'missing_input'):
            d.impl_verified(weak, reconcile=True)
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['stage'], 'modules.impl_reconcile')
        self.assertEqual(blocker['category'], 'missing_input')
        self.assertTrue(blocker.get('evidence_only_recovery'))
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile')

        # Resume --from impl_reconcile injects evidence-only note without discarding impl-reconcile.
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='run unit test and report paths')
        self.assertEqual(d.implementation_route(), 'reconcile')
        self.assertIn('Evidence-only recovery mode', d.workflow_stage('impl_reconcile'))

        # Clean-tree unknown_state stop during impl_reconcile recommends --from modules.impl_reconcile (not --from implement).
        unblock = sd.default_unblock_condition(
            'unknown_state', {'dirty': False, 'commits_ahead': 1, 'protected_paths': [], 'base': None, 'base_is_ancestor': True},
            stage='modules.impl_reconcile', resume_from='modules.impl_reconcile',
        )
        self.assertIn('--from modules.impl_reconcile', unblock)

        # Appending a production-code rewrite on top of prior_head is rejected as verification_failed!
        Path('parser.py').write_text('x = 99\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'illegally rewrite production code during reconcile')
        with self.assertRaisesRegex(ValueError, r'verification_failed.*outside.*parser.py.*unrecognized test'):
            d.impl_verified(make_impl_receipt(
                behavior_change=True,
                evidence=[make_entry('U1', exception='rewrote', commands=[('python3 -m py_compile parser.py', 'ok')])],
            ), reconcile=True)
        self.assertFalse(d.file_for('impl-verified').exists())
        d.git('reset', '--hard', 'HEAD~1')
        d.file_for('stage-blocker').unlink(missing_ok=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='retry after resetting invalid prod commit')

        # Amending prior_head breaks ancestry and fails closed!
        Path('parser.py').write_text('x = 2\n')
        d.git('commit', '--amend', '-qam', 'rewrote prior_head')
        with self.assertRaisesRegex(ValueError, 'must not amend, rebase, or rewrite prior_head'):
            d.impl_verified(make_impl_receipt(
                behavior_change=True,
                evidence=[make_entry('U1', exception='rewrote', commands=[('python3 -m py_compile parser.py', 'ok')])],
            ), reconcile=True)
        self.assertFalse(d.file_for('impl-verified').exists())

    def test_verify_failure_never_triggers_reconcile(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1')

        weak = make_impl_receipt(behavior_change=True, verification='ok', evidence=[])
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])):
            with self.assertRaisesRegex(ValueError, r'verification_failed'):
                d.impl_verified(weak)
        self.assertFalse(d.file_for('impl-reconcile').exists())
        self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')

    def test_fix_code_evidence_only_recovery_preserves_dirty_edits_and_records_journal(self):
        self._start_module()
        Path('parser.py').write_text('def parse(x):\n    return int(x)\n')
        Path('test_parser.py').write_text('from parser import parse\nassert parse("1") == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'implement U1')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()

        reviewed = d.begin('code')
        findings = self.report(findings=['handle whitespace in parse()'])
        self.assertEqual(d.review_action(reviewed, findings), 'fix')
        Path('parser.py').write_text('def parse(x):\n    return int(x.strip())\n')

        # Incomplete verification_evidence on fix_code blocks with evidence_only_recovery, keeping dirty edit intact!
        with self.assertRaisesRegex(ValueError, r'fix verification_evidence incomplete'):
            d.check_fix(reviewed, make_fix_receipt(complete=True, behavior_change=True, verification_evidence=[]))
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['category'], 'missing_input')
        self.assertTrue(blocker.get('evidence_only_recovery'))
        self.assertEqual(Path('parser.py').read_text(), 'def parse(x):\n    return int(x.strip())\n')

        # Resume --from fix preserves dirty fix edits and injects evidence-only recovery prompt note!
        sd.prepare_stage_resume(d, resume_from='fix', note='add regression test and run it')
        self.assertEqual(d.code_route(), 'fix')
        fix_prompt = d.workflow_stage('fix')
        self.assertIn('Evidence-only recovery mode', fix_prompt)
        self.assertEqual(Path('parser.py').read_text(), 'def parse(x):\n    return int(x.strip())\n')

        # Add minimal regression test (dirty) and supply grounded verification_evidence.
        Path('test_parser.py').write_text('from parser import parse\nassert parse(" 1 ") == 1\n')
        ev_text = d.check_fix(reviewed, make_fix_receipt(
            complete=True,
            behavior_change=True,
            evidence='stripped input and added whitespace test',
            verification_evidence=[make_entry(
                'handle whitespace in parse()',
                inspected=['test_parser.py'],
                added=['test_parser.py'],
                red='ValueError on " 1 " before strip()',
                commands=[('python3 test_parser.py', 'exit 0')],
            )],
        ))
        self.assertEqual(ev_text, 'stripped input and added whitespace test')
        self.assertEqual(d.finish('code', reviewed, findings, ev_text), 'again')
        journal_text = d.code_journal().read_text()
        self.assertIn('Fix and verification: stripped input and added whitespace test', journal_text)
        self.assertIn('Fix verification evidence: behavior_change=true', journal_text)
        self.assertFalse(d.file_for('fix-evidence').exists())
        # Next code_review round receives the updated fix verification_evidence.
        d.begin('code')
        self.assertIn('handle whitespace in parse()', d.workflow_stage('code_review'))

    def test_correct_implementation_after_resuming_worker(self):
        self._start_module()
        path = Path('test_parser.py')
        path.write_text('assert True  \n')
        d.git('add', str(path))
        d.git('commit', '-qm', 'first attempt')
        receipt = make_impl_receipt(evidence=[make_entry(added=[str(path)])])
        with self.assertRaisesRegex(ValueError, 'verification_failed'):
            d.impl_verified(receipt)
        self.assertIn('resume-stage --from implement before', d.load('stage-blocker')['unblock_condition'])
        sd.prepare_stage_resume(d, resume_from='implement')
        path.write_text('assert True\n')
        d.git('commit', '-qam', 'correct whitespace')
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')

    def test_simplify_cannot_overwrite_proof(self):
        self.check_simplification(remove='overwrite')

    def test_simplify_cannot_remove_proof(self):
        self.check_simplification(remove=True)

    def test_simplify_applied_preserves_structured_verification_evidence(self):
        self.check_simplification(remove=False)

    def check_simplification(self, remove):
        ctx = self._start_module(config_text='template = "compound-engineering"\n')
        Path('parser.py').write_text('x = 1\n' * 12)
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'implement U1')
        handoff = {'simplified_through': None, 'proof_tests': ['test_parser.py'], 'settled_decision_conflicts': []}
        self.assertEqual(d.impl_verified(make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
            skills=['compound-engineering 1.0 (ce-work)'],
            handoff=handoff,
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'run')
        Path('parser.py').write_text('x = 1\n')
        if remove == 'overwrite':
            Path('test_parser.py').write_text('pass\n')
        elif remove:
            d.git('rm', 'test_parser.py')
        d.git('commit', '-qam', 'simplify parser')
        if remove:
            with self.assertRaisesRegex(ValueError, 'test_parser.py'):
                d.simplified(dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                                  summary='deduplicated', skills=['compound-engineering 1.0 (ce-simplify-code)'], blocker=None))
            self.assertFalse(d.file_for('verified').exists())
            self.assertIn('resume-stage --from simplify before', d.load('stage-blocker')['unblock_condition'])
            sd.prepare_stage_resume(d, resume_from='simplify')
            self.assertEqual(d.simplify_route(), 'run')
            d.git('restore', '--source=HEAD^', '--staged', '--worktree', 'test_parser.py')
            d.git('commit', '-qm', 'restore coverage')
        d.simplified({
            'status': 'complete', 'not_published': True, 'changed': True, 'mode_used': 'single-pass',
            'summary': 'deduplicated', 'skills': ['compound-engineering 1.0 (ce-simplify-code)'], 'blocker': None,
        })
        saved_v = d.load('verification')
        self.assertTrue(saved_v['evidence']['behavior_change'])
        self.assertEqual(saved_v['evidence']['proof_tests'], ['test_parser.py'])
        d.begin('code')
        self.assertIn('Implementation verification_evidence', d.workflow_stage('code_review'))

    def test_reconcile_preserves_settled_conflicts_simplified_through_and_handles_deleted_prior_proof(self):
        ctx = self._start_module(config_text='template = "compound-engineering"\n')
        Path('parser.py').write_text('x = 1\n')
        Path('old_test.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'old_test.py')
        d.git('commit', '-qm', 'implement U1 step 1')
        first_sha = d.head()
        Path('parser.py').write_text('x = 2\n')
        d.git('commit', '-qam', 'implement U1 step 2')

        conflict = {'decision': 'Keep API sync', 'evidence': 'caller requires sync', 'routing': 'proceeded-and-flagged'}
        handoff1 = {
            'simplified_through': first_sha,
            'proof_tests': ['old_test.py'],
            'settled_decision_conflicts': [conflict],
        }
        weak = make_impl_receipt(
            behavior_change=True,
            verification='tests passed',
            evidence=[],
            skills=['compound-engineering 1.0 (ce-work)', 'compound-engineering 1.0 (ce-simplify-code)'],
            handoff=handoff1,
        )
        self.assertEqual(d.impl_verified(weak), 'reconcile')

        # Reconcile appends a commit deleting old_test.py and adding new_test.py, with empty conflicts and null simplified_through.
        d.git('rm', '-q', 'old_test.py')
        Path('new_test.py').write_text('import parser\nassert parser.x == 2\n')
        d.git('add', 'new_test.py')
        d.git('commit', '-qm', 'replace old test with new test')

        reconciled = make_impl_receipt(
            behavior_change=True,
            verification='python3 new_test.py passed',
            evidence=[make_entry('U1', added=['new_test.py'], commands=[('python3 new_test.py', 'exit 0')])],
            skills=['compound-engineering 1.0 (ce-work)'],
            handoff={'simplified_through': None, 'proof_tests': [], 'settled_decision_conflicts': []},
        )
        self.assertEqual(d.impl_verified(reconciled, reconcile=True), 'impl-verified')
        saved_handoff = d.load('impl-handoff')
        self.assertEqual(saved_handoff['settled_decision_conflicts'], [conflict])
        self.assertEqual(saved_handoff['simplified_through'], first_sha)
        self.assertEqual(saved_handoff['proof_tests'], ['new_test.py'])
        # Flagged conflict forces simplify_route() == 'run' even below min_lines!
        self.assertEqual(d.simplify_route(), 'run')
        self.assertEqual(d.load('simplify-screen')['reason'], 'flagged_conflict')
        d.simplified({
            'status': 'complete', 'not_published': True, 'changed': False, 'mode_used': 'single-pass',
            'summary': 'no simplification needed', 'skills': ['compound-engineering 1.0 (ce-simplify-code)'], 'blocker': None,
        })
        sha = d.begin('code')
        self.assertIn('Keep API sync', d.workflow_stage('code_review'))
        self.assertEqual(d.review_action(sha, self.report()), 'clean')
        self.assertIn('Settled conflict: proceeded-and-flagged | Keep API sync | caller requires sync', d.code_journal().read_text())

    def test_failed_impl_reconcile_allows_appended_commit_and_env_retry(self):
        self._start_module()
        Path('parser.py').write_text('def parse(x):\n    return int(x)\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1')

        weak = make_impl_receipt(behavior_change=True, verification='ok', evidence=[])
        self.assertEqual(d.impl_verified(weak), 'reconcile')

        # 1. Second incomplete evidence fails missing_input AND clears pending_head/pending_receipt!
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(weak, reconcile=True)
        rec = d.load('impl-reconcile')
        self.assertNotIn('pending_head', rec)
        self.assertNotIn('pending_receipt', rec)
        # Active modules.impl_reconcile blocker prevents unresumed implementation_route/workflow_stage.
        with self.assertRaisesRegex(ValueError, 'resume blocked: automatic retry not permitted'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'resume blocked: automatic retry not permitted'):
            d.workflow_stage('impl_reconcile')

        # Operator follows unblock_condition and appends a test commit BEFORE resume-stage --from impl_reconcile (#3)!
        Path('test_parser.py').write_text('from parser import parse\nassert parse("7") == 7\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'operator added missing test')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='added test_parser.py')
        self.assertEqual(d.implementation_route(), 'reconcile')

        # 2. [[verify]] fails with verification_failed (CalledProcessError) on appended commit -> routes back to modules.impl_reconcile and default resume clears pending fields!
        reconciled = make_impl_receipt(
            behavior_change=True,
            verification='python3 test_parser.py passed',
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
        )
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['pytest'])):
            with self.assertRaisesRegex(ValueError, 'verification_failed'):
                d.impl_verified(reconciled, reconcile=True)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile')
        guidance = d.load('stage-blocker')['unblock_condition']
        self.assertIn('resume-stage --from implement', guidance)
        self.assertIn('prior_head', guidance)
        res_vf = sd.prepare_stage_resume(d, note='fix failing appended test')
        self.assertEqual(res_vf['resume_from'], 'modules.impl_reconcile')
        self.assertEqual(d.load('impl-reconcile')['latest_attempt'], reconciled)
        self.assertNotIn('pending_head', d.load('impl-reconcile'))
        self.assertNotIn('pending_receipt', d.load('impl-reconcile'))

        # 2a. [[verify]] fails with environment_unavailable -> pending receipt stays bound for --from impl_reconcile_verified!
        with patch.object(d, 'verify', side_effect=FileNotFoundError('pytest not found')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(reconciled, reconcile=True)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile_verified')

        # 2a. If operator appends another commit while pending_head was bound, stage_status stays recoverable via impl_reconcile (#3).
        Path('test_parser2.py').write_text('from parser import parse\nassert parse("8") == 8\n')
        d.git('add', 'test_parser2.py')
        d.git('commit', '-qm', 'extra test commit')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile')
        with self.assertRaisesRegex(ValueError, 'requires a saved complete receipt bound to clean HEAD'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='retry after extra commit')
        self.assertNotIn('pending_head', d.load('impl-reconcile'))

        # 2b. Fail verify with environment_unavailable at unchanged HEAD, then succeed via --from impl_reconcile_verified!
        reconciled2 = make_impl_receipt(
            behavior_change=True,
            verification='python3 test_parser2.py passed',
            evidence=[make_entry('U1', added=['test_parser.py', 'test_parser2.py'], commands=[('python3 test_parser2.py', 'exit 0')])],
        )
        with patch.object(d, 'verify', side_effect=FileNotFoundError('pytest not found')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(reconciled2, reconcile=True)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile_verified')
        res = sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        self.assertEqual(res['status'], 'impl_verified')
        self.assertEqual(res['next_step'], 'modules.simplify_route')
        self.assertTrue(d.file_for('impl-verified').exists())

    def test_impl_verified_replay_and_write_ahead_recovery_with_merged_proof_tests(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'parser.py', 'test_parser.py')
        d.git('commit', '-qm', 'implement U1')

        receipt = make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
        )
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')
        # Idempotent replay at already-verified commit with merged proof_tests succeeds (#4)!
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')

        # Mid-publish crash recovery (after verification + merged impl-handoff written, before impl-verified published) succeeds (#4 & #8)!
        import stage_gates as stg
        for missing in ('driver', 'verification'):
            d.file_for('impl-verified').unlink()
            if missing == 'driver':
                d.store('verification', {**d.load('verification'), 'driver': []})
            else:
                d.file_for('verification').unlink()
            with patch.object(d, 'verify', wraps=d.verify) as checks:
                self.assertEqual(stg.run_impl_verified(d, receipt, resume=True), 'impl-verified')
                checks.assert_called_once()
        self.assertTrue(d.file_for('impl-verified').exists())
        # Direct resume=False Archon retry after the same crash window also recovers cleanly (#8)!
        d.file_for('impl-verified').unlink()
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')
        self.assertTrue(d.file_for('impl-verified').exists())

        # Reconcile replay after impl-verified published verifies bound pending_receipt, cleans leftover impl-reconcile, and rejects divergent receipts or dirty tree!
        d.store('impl-reconcile', {'scope': d.load('scope')['scope'], 'base': d.load('scope')['base'], 'prior_head': d.head()})
        self.assertEqual(d.impl_verified(receipt, reconcile=True), 'impl-verified')
        self.assertFalse(d.file_for('impl-reconcile').exists())
        divergent = make_impl_receipt(
            verification='different verification text',
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
        )
        with self.assertRaisesRegex(ValueError, 'unknown_state.*impl-handoff pending receipt'):
            d.impl_verified(divergent, reconcile=True)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        Path('parser.py').write_text('x = 999\n')
        with self.assertRaisesRegex(ValueError, 'uncommitted changes'):
            d.impl_verified(receipt, reconcile=True)
        d.git('checkout', '--', 'parser.py')

    def test_check_fix_shape_guards_and_final_review_fix_journaling(self):
        rev = self._commit_plan_and_config(context.MULTI_UNIT_PLAN)
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        for idx, name in enumerate(('a.py', 'b.py'), start=1):
            ctx = d.select()
            tname = f'test_{name}'
            Path(name).write_text(f'V = {idx}\n')
            Path(tname).write_text(f'import {name[:-3]}\nassert {name[:-3]}.V == {idx}\n')
            d.git('add', name, tname)
            d.git('commit', '-qm', f'implement module {idx}')
            d.impl_verified(make_impl_receipt(evidence=[make_entry(
                'U1' if idx == 1 else 'U2, U3',
                added=[tname],
                exception='first module exemption' if idx == 1 else None,
                commands=[(f'python3 {tname}', 'exit 0')],
            )]))
            self.assertEqual(d.simplify_route(), 'skip')
            d.simplify_skip()
            sha = d.begin('code')
            self.assertEqual(d.review_action(sha, self.report()), 'clean')
            d.advance(ctx['scope'])

        # Enter final_review ('final-plan').
        d.final_scope()
        reviewed = d.begin('code')
        self.assertIn('first module exemption', d.workflow_stage('code_review'))
        findings = self.report(findings=['fix cross-module integration'])
        self.assertEqual(d.review_action(reviewed, findings), 'fix')
        Path('a.py').write_text('V = 10\n')

        # Shape guards on d.check_fix fail closed with unknown_state (#7).
        for bad in (
            {'complete': True, 'evidence': 'ok', 'blocker': None},
            {'complete': 'yes', 'behavior_change': True, 'evidence': 'ok', 'verification_evidence': [], 'blocker': None},
            make_fix_receipt(complete=True, behavior_change='yes', verification_evidence=[]),
            make_fix_receipt(complete=True, behavior_change=True, verification_evidence=[{'target': 'bad'}]),
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, 'unknown_state'):
                    d.check_fix(reviewed, bad)
                self.assertFalse(d.file_for('fix-evidence').exists())

        # Final-plan fix_code evidence-only recovery preserves dirty edits across prepare_stage_resume(--from fix),
        # commits 'again', and the subsequent clean final-plan review preserves saved_v['evidence'] on whole_plan!
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt(complete=True, behavior_change=True, verification_evidence=[]))
        self.assertTrue(d.load('stage-blocker')['evidence_only_recovery'])
        self.assertEqual(Path('a.py').read_text(), 'V = 10\n')
        res = sd.prepare_stage_resume(d, resume_from='fix', note='add final-plan test evidence')
        self.assertEqual(res['resume_from'], 'final_review.fix_code')
        self.assertIn('Evidence-only recovery mode', d.workflow_stage('fix'))

        Path('test_a.py').write_text('import a\nassert a.V == 10\n')
        ev_text = d.check_fix(reviewed, make_fix_receipt(
            complete=True,
            behavior_change=True,
            evidence='updated integration constant',
            verification_evidence=[make_entry(
                'fix cross-module integration',
                added=['test_a.py'],
                commands=[('python3 test_a.py', 'exit 0')],
            )],
        ))
        self.assertEqual(d.finish('code', reviewed, findings, ev_text), 'again')
        self.assertIn('Fix verification evidence: behavior_change=true', d.code_journal().read_text())

        # Clean final-plan review after fix_code (reused=False since final-plan has no execute-plan-verified.json) preserves evidence!
        reviewed2 = d.begin('code')
        prompt = d.workflow_stage('code_review')
        self.assertIn('first module exemption', prompt)
        self.assertIn('fix cross-module integration', prompt)
        self.assertEqual(d.review_action(reviewed2, self.report()), 'clean')
        saved_final_v = d.load('verification')
        self.assertIsNotNone(saved_final_v.get('evidence'))
        self.assertIn('; evidence: behavior_change=true; targets=fix cross-module integration', d.modules_journal().read_text())

    def test_plan_acceptance_detects_reconcile_and_fix_evidence_as_downstream(self):
        import plan_acceptance as pa

        self._start_module()
        # Clear other downstream files and test impl-reconcile and fix-evidence individually.
        artifacts = Path(os.environ['ARTIFACTS_DIR'])
        for path in list(artifacts.glob('execute-plan-*.json')):
            path.unlink()
        self.assertFalse(pa.has_downstream_artifacts(d))
        d.store('impl-reconcile', {'scope': 'U1'})
        self.assertTrue(pa.has_downstream_artifacts(d))
        d.file_for('impl-reconcile').unlink()
        self.assertFalse(pa.has_downstream_artifacts(d))
        d.store('fix-evidence', {'scope': 'U1'})
        self.assertTrue(pa.has_downstream_artifacts(d))

    def test_fix_evidence_worktree_digest_and_cumulative_audit_preservation(self):
        self._start_module()
        Path('auth.py').write_text('def check():\n    return True\n')
        Path('README.md').write_text('docs\n')
        d.git('add', 'auth.py', 'README.md')
        d.git('commit', '-qm', 'implement U1 with non-behavioral claim')

        # Implement claims behavior_change=False on code diff with exception_reason -> AUDIT FLAG!
        self.assertEqual(d.impl_verified(make_impl_receipt(
            behavior_change=False,
            evidence=[make_entry(
                'U1',
                behavior_changed=False,
                commands=[('python3 -m py_compile auth.py', 'ok')],
                exception='formatting only',
            )],
        )), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()

        reviewed = d.begin('code')
        findings = self.report(findings=['fix typo in README.md'])
        self.assertEqual(d.review_action(reviewed, findings), 'fix')
        Path('README.md').write_text('docs fixed\n')
        ev_text = d.check_fix(reviewed, make_fix_receipt(
            complete=True,
            behavior_change=False,
            evidence='fixed README typo',
            verification_evidence=[],
        ))

        # Mutating working tree after check-fix must be rejected by finish() (#1)!
        Path('auth.py').write_text('def check():\n    return False\n')
        with self.assertRaisesRegex(ValueError, 'working tree changed since check-fix'):
            d.finish('code', reviewed, findings, ev_text)
        # Stale or mismatched fix-evidence fails closed in finish() instead of being silently ignored!
        d.git('checkout', '--', 'auth.py')
        saved_fe = d.load('fix-evidence')
        d.store('fix-evidence', {**saved_fe, 'sha': '0' * 40})
        with self.assertRaisesRegex(ValueError, 'stale or mismatched fix-evidence'):
            d.finish('code', reviewed, findings, ev_text)
        self.assertEqual(d.head(), reviewed)
        self.assertFalse(d.file_for('code-commit').exists())
        d.store('fix-evidence', saved_fe)
        self.assertEqual(d.finish('code', reviewed, findings, ev_text), 'again')

        # Round 2 code_review still sees the implementation's AUDIT FLAG and AUDIT_EXCEPTION (#2)!
        sha2 = d.begin('code')
        review_prompt2 = d.workflow_stage('code_review')
        self.assertIn('AUDIT FLAG', review_prompt2)
        self.assertIn('AUDIT_EXCEPTION="formatting only"', review_prompt2)
        self.assertEqual(d.review_action(sha2, self.report()), 'clean')
        self.assertIn('non-behavioral claim on code diff', d.modules_journal().read_text())

        # Subsequent check_fix failure unlinks any earlier fix-evidence artifact, and reverse merge order
        # (behavior_change=True impl -> behavior_change=False code-diff fix) also raises cumulative AUDIT FLAG!
        self.setUp()
        self._start_module()
        Path('auth.py').write_text('def check():\n    return True\n')
        Path('test_auth.py').write_text('import auth\nassert auth.check() is True\n')
        d.git('add', 'auth.py', 'test_auth.py')
        d.git('commit', '-qm', 'implement U1 with tests')
        d.impl_verified(make_impl_receipt(
            behavior_change=True,
            evidence=[make_entry('U1', added=['test_auth.py'], commands=[('python3 test_auth.py', 'exit 0')])],
        ))
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        rev_sha = d.begin('code')
        fix_report = self.report(findings=['clean up formatting in auth.py'])
        self.assertEqual(d.review_action(rev_sha, fix_report), 'fix')
        Path('auth.py').write_text('def check():\n    return True  # clear\n')
        d.check_fix(rev_sha, make_fix_receipt(
            complete=True,
            behavior_change=False,
            evidence='comment-only edit',
            verification_evidence=[make_entry(
                'auth.py cleanup',
                behavior_changed=False,
                commands=[('python3 -m py_compile auth.py', 'ok')],
                exception='comment clarification only',
            )],
        ))
        self.assertTrue(d.file_for('fix-evidence').exists())
        # A subsequent failed check_fix unlinks the stale fix-evidence artifact immediately.
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(rev_sha, make_fix_receipt(complete=True, behavior_change=False, verification_evidence=[]))
        self.assertFalse(d.file_for('fix-evidence').exists())
        sd.prepare_stage_resume(d, resume_from='fix', note='supply rationale')
        fix_ev_text = d.check_fix(rev_sha, make_fix_receipt(
            complete=True,
            behavior_change=False,
            evidence='comment-only edit',
            verification_evidence=[make_entry(
                'auth.py cleanup',
                behavior_changed=False,
                commands=[('python3 -m py_compile auth.py', 'ok')],
                exception='comment clarification only',
            )],
        ))
        self.assertEqual(d.finish('code', rev_sha, fix_report, fix_ev_text), 'again')
        next_sha = d.begin('code')
        self.assertIn('AUDIT FLAG', d.workflow_stage('code_review'))
        self.assertEqual(d.review_action(next_sha, self.report()), 'clean')
        self.assertIn('non-behavioral claim on code diff', d.modules_journal().read_text())


    def test_empty_optional_strings_blocked_receipts_begin_guard_and_resume_status(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1')

        # Blocked implement receipt with human_decision_required and partial evidence preserves questions (#6)!
        blocked_impl = make_impl_receipt(
            status='blocked',
            behavior_change=False,
            verification='need decision',
            evidence=[{'target': ''}],
            blocker={
                'category': 'human_decision_required',
                'reason': 'Need API choice',
                'questions': ['Use v1 or v2?'],
                'unblock_condition': 'Answer choice',
                'retryable': False,
            },
        )
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            d.impl_verified(blocked_impl)
        self.assertEqual(d.load('stage-blocker')['decision_questions'], ['Use v1 or v2?'])
        self.assertEqual(d.load('stage-blocker')['raw_receipt'], blocked_impl)
        d.file_for('stage-blocker').unlink()

        # Schema-valid empty string exception_reason on complete receipt routes to impl_reconcile (not unknown_state, #6)!
        empty_exc_receipt = make_impl_receipt(
            behavior_change=True,
            evidence=[make_entry('U1', added=[], commands=[('python3 -m py_compile parser.py', 'ok')], exception='')],
        )
        # First fail [[verify]] with environment_unavailable, then resume --from impl_verified -> routes to impl_reconcile with status='impl_reconcile' (#13)!
        with patch.object(d, 'verify', side_effect=FileNotFoundError('pytest missing')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(empty_exc_receipt)
        res = sd.prepare_stage_resume(d, resume_from='impl_verified')
        self.assertEqual(res['status'], 'impl_reconcile')
        self.assertEqual(res['next_step'], 'modules.impl_reconcile')
        self.assertTrue(d.file_for('impl-reconcile').exists())

        # begin code while impl-reconcile is active must be rejected (#7)!
        with self.assertRaisesRegex(ValueError, 'module not verified after simplification'):
            d.begin('code')

        # Pending impl-reconcile receipt without stage-resume must fail closed before redispatch (R3 #1)!
        saved_rec = d.load('impl-reconcile')
        d.store('impl-reconcile', {
            **saved_rec,
            'pending_head': d.head(),
            'pending_receipt': make_impl_receipt(evidence=[make_entry('U1', exception='pending', commands=[('python3 -m py_compile parser.py', 'ok')])]),
        })
        with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
            d.workflow_stage('impl_reconcile')
        d.store('impl-reconcile', saved_rec)

        # Blocked receipt during impl_reconcile attributes blocker to modules.impl_reconcile.
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            d.impl_verified(blocked_impl, reconcile=True)
        self.assertEqual(d.load('stage-blocker')['stage'], 'modules.impl_reconcile')
        with self.assertRaises(ValueError) as stopped:
            d.implementation_route()
        self.assertIn('questions=Use v1 or v2?', str(stopped.exception))
        self.assertIn('diagnostics=', str(stopped.exception))
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='use v1')

        # Unsupported resume target while impl-reconcile is active fails closed, and resume --from implement unlinks impl-reconcile without leaking evidence-only mode (R3 #4 & #6)!
        with self.assertRaisesRegex(ValueError, 'cannot resume modules.simplify; resume from impl_reconcile or implement'):
            sd.prepare_stage_resume(d, resume_from='simplify')
        # First create an evidence_only_recovery blocker on impl_reconcile, then explicitly abandon via --from implement.
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[]), reconcile=True)
        sd.prepare_stage_resume(d, resume_from='implement', note='abandon reconcile and rework')
        self.assertFalse(d.file_for('impl-reconcile').exists())
        self.assertEqual(d.implementation_route(), 'implement')
        self.assertNotIn('Evidence-only recovery mode', d.workflow_stage('implement'))
        self.assertIn('use v1', d.workflow_stage('implement'))
        # Re-establish impl-reconcile to verify CLI --reconcile flag parsing end-to-end.
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.store('impl-reconcile', saved_rec)
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        cli_receipt = make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
        )
        proc = subprocess.run(
            ['python3', str(d.HOME / 'scripts' / 'execute_plan.py'), 'impl-verified', '--reconcile'],
            input=json.dumps(cli_receipt), text=True, capture_output=True, check=True,
        )
        self.assertEqual(proc.stdout.strip(), 'impl-verified')

        # Blocked fix_code receipt with human_decision_required and partial evidence preserves questions (#6)!
        self.assertEqual(d.simplify_route(), 'skip')
        d.simplify_skip()
        reviewed = d.begin('code')
        d.review_action(reviewed, self.report(findings=['fix edge case']))
        Path('parser.py').write_text('x = 2\n')
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            d.check_fix(reviewed, make_fix_receipt(
                complete=False,
                behavior_change=False,
                evidence='need product choice',
                verification_evidence=[{'target': ''}],
                blocker={
                    'category': 'human_decision_required',
                    'reason': 'Pick behavior',
                    'questions': ['Raise or return None?'],
                    'unblock_condition': 'Answer choice',
                    'retryable': False,
                },
            ))
        self.assertEqual(d.load('stage-blocker')['decision_questions'], ['Raise or return None?'])
        d.git('checkout', '--', 'parser.py')


    def test_dirty_impl_reconcile_resume_and_crash_window_recovery(self):
        ctx = self._start_module()
        Path('parser.py').write_text('def parse(x):\n    return int(x)\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1 without tests')

        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[])), 'reconcile')
        # Simulate failed reconcile leaving a dirty worktree (uncommitted test file) before resuming.
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[]), reconcile=True)
        Path('test_parser.py').write_text('from parser import parse\nassert parse("3") == 3\n')
        Path('parser.py').write_text('production\n')
        for staged in (False, True):
            if staged:
                d.git('add', 'parser.py')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
            with self.assertRaisesRegex(ValueError, 'parser.py'):
                sd.prepare_stage_resume(d, resume_from='impl_reconcile')
            self.assertFalse(d.file_for('stage-resume').exists())
        d.git('restore', '--staged', '--worktree', 'parser.py')
        res = sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='finish uncommitted test')
        self.assertEqual(res['resume_from'], 'modules.impl_reconcile')
        self.assertTrue(res['dirty'])
        # Archon re-entry through select() and implementation_route() must accept the dirty resumed checkout (#7).
        self.assertEqual(d.select()['scope'], ctx['scope'])
        self.assertEqual(d.implementation_route(), 'reconcile')

        # Commit the test and simulate a crash after writing impl-handoff during reconcile publication.
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'append regression test')
        reconcile_receipt = make_impl_receipt(
            evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
        )
        real_store = d.store

        def crash_on_publish(key, value):
            if key == 'impl-verified':
                raise OSError('interrupted before impl-verified')
            return real_store(key, value)

        with patch.object(d, 'store', side_effect=crash_on_publish), self.assertRaises(OSError):
            d.impl_verified(reconcile_receipt, reconcile=True)
        self.assertTrue(d.file_for('impl-handoff').exists())
        self.assertTrue(d.file_for('impl-reconcile').exists())
        self.assertFalse(d.file_for('impl-verified').exists())

        # Default stage_status detects the interrupted reconcile publish and points directly to modules.impl_reconcile_verified!
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile_verified')

        # Explicitly resuming --from impl_reconcile cleans the orphaned impl-handoff so provider_inspect does not wedge!
        saved_rec = d.load('impl-reconcile')
        saved_handoff = d.load('impl-handoff')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='re-run reconcile cleanly')
        self.assertFalse(d.file_for('impl-handoff').exists())
        self.assertTrue(d.file_for('impl-reconcile').exists())
        import provider_inspect as pi
        self.assertEqual(
            pi.read_simplify_evidence(
                d, Path(os.environ['ARTIFACTS_DIR']), ctx['scope'], ctx['base'], d.head(),
                d.load('implemented'), d.load('verification'), review=False,
            ),
            {},
        )

        # Operator abandoning reconcile via --from implement also cleans both impl-reconcile AND orphaned impl-handoff!
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.store('impl-reconcile', saved_rec)
        d.store('impl-handoff', saved_handoff)
        sd.prepare_stage_resume(d, resume_from='implement', note='abandon after crash')
        self.assertFalse(d.file_for('impl-reconcile').exists())
        self.assertFalse(d.file_for('impl-handoff').exists())

        # Restoring crashed state and running default prepare_stage_resume() finishes interrupted publication directly!
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.store('impl-reconcile', saved_rec)
        d.store('impl-handoff', saved_handoff)
        done = sd.prepare_stage_resume(d)
        self.assertEqual(done['status'], 'impl_verified')
        self.assertTrue(d.file_for('impl-verified').exists())
        self.assertFalse(d.file_for('impl-reconcile').exists())
        self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_parser.py'])

    def test_impl_verified_reconcile_crash_before_and_after_store_clears_stage_resume(self):
        ctx = self._start_module()
        # Start from a resumed implement attempt (stage-resume target='implement' at base).
        sd.record_stage_blocker(
            d,
            stage='modules.implement',
            module=ctx['scope'],
            category='environment_unavailable',
            reason='transient error',
            base=ctx['base'],
        )
        sd.prepare_stage_resume(d, resume_from='implement', note='retry implement')
        Path('parser.py').write_text('def parse(x):\n    return int(x)\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1 without tests')

        weak = make_impl_receipt(behavior_change=True, evidence=[])
        real_store = d.store

        # Crash window 1: interrupted right BEFORE writing impl-reconcile (after blocker clear and stage-resume unlink).
        def crash_before_reconcile(key, value):
            if key == 'impl-reconcile':
                raise OSError('interrupted before impl-reconcile')
            return real_store(key, value)

        with patch.object(d, 'store', side_effect=crash_before_reconcile), self.assertRaises(OSError):
            d.impl_verified(weak)
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertTrue(d.file_for('impl-handoff').exists())
        self.assertFalse(d.file_for('impl-reconcile').exists())
        # Replay recovers cleanly via the already-bound impl-handoff!
        self.assertEqual(d.impl_verified(weak), 'reconcile')
        self.assertTrue(d.file_for('impl-reconcile').exists())
        self.assertFalse(d.file_for('impl-handoff').exists())

        self.assertIn('retry implement', d.workflow_stage('impl_reconcile'))

        # Crash window 2: interrupted AFTER storing impl-reconcile and BEFORE unlinking impl-handoff
        # -> stage-resume is already gone so both impl_verified replay AND select()/implementation_route() succeed!
        d.store('impl-handoff', {**d.load('impl-reconcile')['prior_handoff'], 'pending_head': d.head(), 'pending_receipt': weak})
        self.assertEqual(d.select()['scope'], ctx['scope'])
        self.assertEqual(d.implementation_route(), 'reconcile')
        self.assertEqual(d.impl_verified(weak), 'reconcile')
        self.assertFalse(d.file_for('impl-handoff').exists())
        self.assertTrue(d.file_for('impl-reconcile').exists())

    def test_impl_reconcile_prompt_with_ce_work_adapter(self):
        self._start_module(config_text='template = "compound-engineering"\n')
        Path('parser.py').write_text('x = 1\n' * 12)
        Path('app/users/[id]').mkdir(parents=True, exist_ok=True)
        Path('app/users/[id]/page.test.tsx').write_text('export const ok = true;\n')
        d.git('add', 'parser.py', 'app/users/[id]/page.test.tsx')
        d.git('commit', '-qm', 'implement U1 without tests')
        self.assertEqual(
            d.impl_verified(make_impl_receipt(
                skills=('compound-engineering 1 (ce-work)',),
                evidence=[],
                handoff={'simplified_through': None, 'proof_tests': ['app/users/[id]/page.test.tsx'], 'settled_decision_conflicts': []},
            )),
            'reconcile',
        )
        prompt = d.workflow_stage('impl_reconcile')
        self.assertIn('Evidence-only reconciliation (do NOT reimplement)', prompt)
        self.assertIn('ce-work', prompt)
        self.assertIn('omitted non-behavioral units', prompt)
        self.assertIn('resume-stage --from impl_reconcile', prompt)
        self.assertNotIn('--from implement', prompt)

        # Prior handoff with non-token proof_tests stays fail-closed through impl_reconcile even if reconcile cites plain tests.
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add tests')
        rec = d.load('impl-reconcile')
        self.assertTrue(rec['prior_handoff']['has_unrepresentable_proof_tests'])
        self.assertEqual(
            d.impl_verified(make_impl_receipt(
                skills=('compound-engineering 1 (ce-work)',),
                evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
                handoff={'simplified_through': None, 'proof_tests': ['test_parser.py'], 'settled_decision_conflicts': []},
            ), reconcile=True),
            'impl-verified',
        )
        self.assertEqual(d.load('impl-handoff')['proof_tests'], [])
        self.assertTrue(d.load('impl-handoff')['has_unrepresentable_proof_tests'])
        self.assertIn('app/users/[id]/page.test.tsx', d.load('impl-handoff')['exact_proof_tests'])
        self.assertEqual(d.simplify_route(), 'run')
        d.git('--literal-pathspecs', 'rm', 'app/users/[id]/page.test.tsx')
        d.git('commit', '-qm', 'remove prior proof')
        with self.assertRaisesRegex(ValueError, 'page.test.tsx'):
            d.simplified(dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                              summary='simplify', skills=['compound-engineering 1.0 (ce-simplify-code)'], blocker=None))

    def test_reconcile_non_test_commit_routes_resume_and_status_to_implement(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1 without tests')
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[])), 'reconcile')

        # Simulate a rogue non-test production commit appended on top of prior_head during impl_reconcile.
        Path('parser.py').write_text('x = 2\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'rogue prod rewrite during reconcile')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        with self.assertRaisesRegex(ValueError, r'outside.*parser.py.*unrecognized test'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        with self.assertRaisesRegex(ValueError, r'outside.*parser.py.*unrecognized test'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, r'outside.*parser.py.*unrecognized test'):
            d.workflow_stage('impl_reconcile')
        # Default prepare_stage_resume routes cleanly to modules.implement and clears impl-reconcile.
        resumed = sd.prepare_stage_resume(d, note='re-implement cleanly')
        self.assertEqual(resumed['resume_from'], 'modules.implement')
        self.assertFalse(d.file_for('impl-reconcile').exists())

    def test_dirty_and_staged_symlink_test_paths_rejected(self):
        import os
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        os.symlink('parser.py', 'test_retyped.py')
        d.git('add', 'parser.py', 'test_retyped.py')
        d.git('commit', '-qm', 'implement U1 with committed symlink')
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[])), 'reconcile')

        # 1. Dirty untracked symlink test_link.py rejected.
        os.symlink('parser.py', 'test_link.py')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        with self.assertRaisesRegex(ValueError, 'not a regular test file transition'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        Path('test_link.py').unlink()

        # 2. Staged symlink test_staged.py rejected (exercises ve.regular_in_index returning False).
        os.symlink('parser.py', 'test_staged.py')
        d.git('add', 'test_staged.py')
        self.assertFalse(ve.regular_in_index('test_staged.py', allow_absent=True))
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        with self.assertRaisesRegex(ValueError, 'not a regular test file transition'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        d.git('rm', '-qf', 'test_staged.py')

        # 3. Committed symlink test_retyped.py replaced by regular file rejected.
        Path('test_retyped.py').unlink()
        Path('test_retyped.py').write_text('assert True\n')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        with self.assertRaisesRegex(ValueError, 'not a regular test file transition'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        d.git('checkout', '--', 'test_retyped.py')




    def test_dirty_protected_test_path_rejected_and_non_test_commit_precedes_proof_check(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1 without proof')
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[])), 'reconcile')

        # 1 (#8): Dirty test-named file matching configured protected glob is rejected symmetrically with committed path.
        Path('tests/protected').mkdir(parents=True, exist_ok=True)
        Path('tests/protected/test_golden.py').write_text('assert True\n')
        with patch('git_scene._trusted_extra_protected', return_value=['tests/protected/**']):
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
            with self.assertRaisesRegex(ValueError, 'protected path'):
                d.workflow_stage('impl_reconcile')
            with self.assertRaisesRegex(ValueError, 'protected path'):
                sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        Path('tests/protected/test_golden.py').unlink()

        # 2 (#9): Non-test commit with missing proof_tests in handoff fails as verification_failed
        # (and clears pending_head/pending_receipt) instead of misclassifying as unknown_state.
        Path('parser.py').write_text('x = 2\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'disallowed prod edit during reconcile')
        bad_handoff = dict(
            simplified_through=d.head(),
            proof_tests=['tests/missing_proof.py'],
            settled_decision_conflicts=[],
        )
        with self.assertRaisesRegex(ValueError, 'verification_failed'):
            d.impl_verified(make_impl_receipt(
                behavior_change=True, handoff=bad_handoff,
                evidence=[make_entry('U1', added=['tests/missing_proof.py'])],
            ), reconcile=True)
        self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')
        rec = d.load('impl-reconcile')
        self.assertNotIn('pending_head', rec)
        self.assertNotIn('pending_receipt', rec)
        # Positive counterpart (#9): test-only commit naming nonexistent proof_tests still stops as unknown_state.
        d.git('reset', '--hard', rec['prior_head'])
        d.file_for('stage-blocker').unlink()
        Path('test_parser.py').write_text('import parser\nassert parser.x == 1\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add recovery test')
        bad_handoff['simplified_through'] = d.head()
        with self.assertRaisesRegex(ValueError, 'proof_tests must name existing non-symlink files'):
            d.impl_verified(make_impl_receipt(
                behavior_change=True, handoff=bad_handoff,
                evidence=[make_entry('U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')])],
            ), reconcile=True)
        self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')

    def test_r57_impl_verified_dirty_or_non_ancestor_no_deadlock_and_exact_proof_handoff(self):
        # 1 (#2): impl_verified with committed protected path + dirty file drops just-bound impl-handoff
        # so operator can restore and resume without unknown_state deadlock.
        ctx = self._start_module()
        plan_path = Path(d.load('plan'))
        orig_plan = plan_path.read_text()
        Path('parser.py').write_text('x = 1\n')
        plan_path.write_text(orig_plan + '\n<!-- bad edit -->\n')
        d.git('add', 'parser.py', str(plan_path))
        d.git('commit', '-qm', 'impl touching plan')
        Path('scratch.txt').write_text('dirty\n')
        with self.assertRaisesRegex(ValueError, 'clean tree'):
            d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[]))
        self.assertFalse(d.file_for('impl-handoff').exists())
        Path('scratch.txt').unlink()
        d.git('reset', '--hard', ctx['base'])
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertEqual(d.implementation_route(), 'implement')

        # 2 (#2): impl_verified on non-ancestor HEAD also drops just-bound impl-handoff.
        base_parent = d.git('rev-parse', f"{ctx['base']}~1")
        d.git('reset', '--hard', base_parent)
        Path('alt.py').write_text('y = 1\n')
        d.git('add', 'alt.py')
        d.git('commit', '-qm', 'diverged head')
        with self.assertRaisesRegex(ValueError, 'not descended from module base'):
            d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[]))
        self.assertFalse(d.file_for('impl-handoff').exists())
        d.git('reset', '--hard', ctx['base'])
        sd.prepare_stage_resume(d, resume_from='implement')

        # 3 (#5, #7): Generic impl (handoff=None) -> impl_reconcile prompt resolves paths without $INPUTS_HOME/$ARTIFACTS_DIR,
        # and unrepresentable proof path in verification_evidence is preserved in impl-handoff exact_proof_tests!
        Path('parser.py').write_text('x = 2\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement U1 cleanly')
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[])), 'reconcile')
        prompt = d.workflow_stage('impl_reconcile')
        self.assertNotIn('$INPUTS_HOME', prompt)
        self.assertNotIn('$ARTIFACTS_DIR', prompt)
        self.assertIn(str((d.HOME / 'scripts' / 'execute_plan.py').resolve()), prompt)
        self.assertIn(str(d.file_for('impl-reconcile').resolve()), prompt)
        # Execute the exact recovery-test-path preflight command with INPUTS_HOME unset.
        import os as _os, subprocess as _sp
        clean_env = {k: v for k, v in _os.environ.items() if k != 'INPUTS_HOME'}
        probe = _sp.run(
            [d.sys.executable, str((d.HOME / 'scripts' / 'execute_plan.py').resolve()),
             'recovery-test-path', 'tests/users/[id]/page.test.tsx'],
            capture_output=True, text=True, env=clean_env,
        )
        self.assertEqual(probe.returncode, 0)
        self.assertEqual(probe.stdout.strip(), 'true')

        Path('tests/users/[id]').mkdir(parents=True, exist_ok=True)
        Path('tests/users/[id]/page.test.tsx').write_text('expect(2).toBe(2)\n')
        d.git('add', 'tests/users/[id]/page.test.tsx')
        d.git('commit', '-qm', 'add unrepresentable recovery test')
        self.assertEqual(d.impl_verified(make_impl_receipt(
            behavior_change=True,
            evidence=[make_entry('U1', added=['tests/users/[id]/page.test.tsx'],
                                 commands=[('npx vitest run', '1 passed')])],
        ), reconcile=True), 'impl-verified')
        handoff = d.load('impl-handoff')
        self.assertTrue(handoff['has_unrepresentable_proof_tests'])
        self.assertEqual(handoff['proof_tests'], [])
        self.assertEqual(handoff.get('exact_proof_tests'), ['tests/users/[id]/page.test.tsx'])

if __name__ == "__main__":
    unittest.main()
