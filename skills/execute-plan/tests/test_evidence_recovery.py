"""Regression coverage for evidence-only boundaries and per-round claims."""
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

from verification_fixture import (
    VerificationEvidenceBase, d, make_entry, make_fix_receipt, make_impl_receipt, sd, ve,
)


class EvidenceRecoveryTest(VerificationEvidenceBase):
    def commit(self, name):
        Path(name).write_text('x = 1\n')
        d.git('add', name)
        d.git('commit', '-qm', name)

    def test_manifests_are_not_proof_or_reconciliation_tests(self):
        name = 'requirements-test.txt'
        base = d.head()
        self.commit(name)
        self.assertTrue(ve.diff_has_code([name]))
        for entry, changes in [(make_entry(added=[name]), [name]), (make_entry(reused=[name]), [])]:
            with self.subTest(changes=changes), self.assertRaises(ve.EvidenceValidationError):
                ve.validate_complete(make_impl_receipt(evidence=[entry]), changes)
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), [name])
        self.assertFalse(ve.is_reconciliation_test('tests/CMakeLists.txt'))
        base = d.head()
        Path('tests').mkdir()
        self.commit('tests/Parser.Tests.csproj')
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), ['tests/Parser.Tests.csproj'])

    def test_inspection_is_grounded_but_not_proof(self):
        self.commit('parser.py')
        self.commit('test_old.py')
        inspected = make_entry(inspected=['test_old.py'])
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'requires surviving tests_added_or_changed'):
            ve.validate_complete(make_impl_receipt(evidence=[inspected]), ['parser.py'])
        inspected['tests_reused_unchanged'] = ['test_old.py']
        accepted = ve.validate_complete(make_impl_receipt(evidence=[inspected]), ['parser.py'])
        self.assertEqual(accepted['proof_tests'], ['test_old.py'])
        base = d.head()
        d.git('rm', 'test_old.py')
        d.git('commit', '-qm', 'retire test')
        Path('.gitignore').write_text('test_local.py\n')
        Path('test_local.py').write_text('pass\n')

        def inspect(name):
            entry = make_entry(inspected=[name], exception='manual verification')
            return ve.validate_complete(make_impl_receipt(evidence=[entry]), ['test_old.py'],
                                        base=base, head=d.head())

        self.assertEqual(inspect('test_old.py')['proof_tests'], [])
        for name in ('parser.py', 'test_local.py'):
            with self.subTest(name=name), self.assertRaises(ve.EvidenceValidationError):
                inspect(name)

    def test_schema_valid_whitespace_never_counts_as_evidence(self):
        for entry in (make_entry('  '), make_entry(commands=[(' ', 'ok')]), make_entry(added=[' '])):
            entry['exception_reason'] = 'manual'
            receipt = make_impl_receipt(evidence=[entry])
            with self.subTest(entry=entry):
                ve.validate_shape(receipt)
                with self.assertRaises(ve.EvidenceValidationError):
                    ve.validate_complete(receipt, ['parser.py'])

    def test_blank_outcome_reconciles_then_blocks(self):
        self._start_module()
        self.commit('parser.py')
        weak = make_impl_receipt(evidence=[make_entry(exception='manual', commands=[('pytest', ' ')])])
        self.assertEqual(d.impl_verified(weak), 'reconcile')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(weak, reconcile=True)
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(d.implementation_route(), 'reconcile')

    def test_divergent_index_blocks_capture_but_staged_fix_is_valid(self):
        reviewed, _ = self._start_fix()
        d.git('add', 'parser.py')
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'reconcile staged'):
            d.check_fix(reviewed, make_fix_receipt())
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        self.assertEqual(d.git('show', ':parser.py').strip(), 'x = 2')
        self.assertEqual(Path('parser.py').read_text(), 'x = 3\n')
        Path('parser.py').write_text('x = 2\n')
        d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(exception='manual')]))

    def test_module_decisions_and_proof_across_publication(self):
        self.check_fix_publication(False)

    def test_final_decisions_and_proof_across_publication(self):
        self.check_fix_publication(True)

    def check_fix_publication(self, final):
        reviewed, report = self._start_fix(final)
        sd.prepare_stage_resume(d, resume_from='fix', note='keep API')
        fail = make_fix_receipt(complete=False, verification_evidence=[make_entry(red='first failure')],
                                blocker=dict(category='human_decision_required', reason='which API?'))
        with patch('stage_blockers._write_evidence_file', side_effect=OSError('offline')), self.assertRaises(OSError):
            d.check_fix(reviewed, fail)
        self.assertFalse(d.file_for('stage-resume').exists())
        import provider_inspect as provider
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            provider._preserve_fix_stage_state(d, sd.observe_git_state(d), d.load('stage-blocker'), None, d.load('scope'))
        with self.assertRaisesRegex(ValueError, 'note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        sd.prepare_stage_resume(d, resume_from='fix', note='choose v1')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('test_parser.py').write_text('assert True\n')
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('choose v1', d.workflow_stage('fix'))
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py'])])
        for failure in (False, True):
            d.check_fix(reviewed, receipt)
            if failure:
                with patch.object(d.stg, 'fix_candidate', side_effect=OSError('index')), self.assertRaises(ValueError):
                    d.finish('code', reviewed, report, receipt['evidence'])
            sd.prepare_stage_resume(d, resume_from='fix')
            self.assertIn('keep API', d.workflow_stage('fix'))
            self.assertNotIn('rework_by', d.load('stage-resume'))
        text = d.check_fix(reviewed, receipt)
        self.assertEqual(d.finish('code', reviewed, report, text), 'again')
        self.assertIn('first failure', ve.format_summary(d.load('verification')['evidence']))
        for mutate in ('remove', 'alter'):
            d.code_route()
            saved = d.load('verification')
            if mutate == 'remove':
                saved['evidence']['entries'].pop()
            else:
                saved['evidence']['entries'][-1]['commands_run'][0]['outcome'] = 'new outcome'
            d.store('verification', saved)
            with self.assertRaisesRegex(ValueError, 'verification'):
                d.begin('code')
        d.code_route()
        head = d.begin('code')
        d.review_action(head, report)
        Path('test_parser.py').unlink()
        exempt = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        self.assertEqual(d.finish('code', head, report, d.check_fix(head, exempt)), 'again')
        proof = d.load('verification')['evidence']
        self.assertNotIn('test_parser.py', proof['proof_tests'])
        for render in (ve.format_summary, ve.format_code_review_context):
            self.assertIn('superseded', render(proof))
            self.assertIn('test_parser.py', render(proof))

    def test_unmatched_candidate_does_not_supply_instructions(self):
        reviewed, _, receipt, _ = self._backfill()
        sd.prepare_stage_resume(d, resume_from='fix', note='retain API')
        d.check_fix(reviewed, receipt)
        original = d.load('fix-evidence')
        for field in ('scope', 'base', 'sha'):
            d.store('fix-evidence', {**original, field: 'unrelated'})
            sd.prepare_stage_resume(d, resume_from='fix')
            self.assertNotIn('retain API', d.workflow_stage('fix'))
            d.file_for('stage-resume').unlink()
        # Same (scope, base, sha) with a changed worktree_digest preserves the human fix decision (C3).
        d.store('fix-evidence', {**original, 'worktree_digest': 'unrelated'})
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('retain API', d.workflow_stage('fix'))
        d.file_for('stage-resume').unlink()

    def test_checked_fix_survives_interruption(self):
        reviewed, report, receipt, _ = self._backfill()
        sd.prepare_stage_resume(d, resume_from='fix', note='retain API')
        text = d.check_fix(reviewed, receipt)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('retain API', d.workflow_stage('fix'))
        self.assertEqual(d.finish('code', reviewed, report, text), 'again')

    def test_contradiction_preserves_question_and_implementation_decision(self):
        self._start_module()
        sd.prepare_stage_resume(d, resume_from='implement', note='retain API')
        self.commit('parser.py')
        d.impl_verified(make_impl_receipt())
        receipt = make_impl_receipt(blocker=dict(category='human_decision_required', reason='choose API?',
                                                 questions=[], retryable=False, unblock_condition=None))
        with self.assertRaisesRegex(ValueError, 'contradictory'):
            d.impl_verified(receipt, reconcile=True)
        self.assertIn('choose API?', d.load('stage-blocker')['decision_questions'])
        self.assertEqual(d.load('impl-reconcile')['attempt_blocker']['category'], 'human_decision_required')
        with self.assertRaisesRegex(ValueError, 'note'):
            sd.prepare_stage_resume(d, resume_from='implement')
        sd.prepare_stage_resume(d, resume_from='implement', note='use v1')
        self.assertIn('retain API', d.workflow_stage('implement'))

    def test_empty_working_test_is_not_fix_proof(self):
        reviewed, _ = self._start_fix()
        path = Path('test_parser.py')
        path.touch()
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=[str(path)])])
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, receipt)

    def start_fix(self, config_text=None):
        self._start_module(config_text=config_text)
        self.commit('parser.py')
        d.implemented(dict(status='complete', not_published=True, verification='checked'))
        reviewed = d.begin('code')
        report = self.report(findings=['fix dependencies'])
        d.review_action(reviewed, report)
        return reviewed, report

    def test_route_mdx_is_behavioral_but_docs_are_not(self):
        path = 'src/app/page.mdx'
        Path(path).parent.mkdir(parents=True)
        base = d.head()
        Path(path).write_text('<Widget enabled />\n')
        receipt = make_impl_receipt(behavior_change=False)
        with self.assertRaises(ve.EvidenceValidationError):
            ve.validate_complete(receipt, [path])
        d.git('add', path)
        d.git('commit', '-qm', 'widget')
        with self.assertRaises(ve.EvidenceValidationError):
            ve.validate_complete(receipt, [path], base=base, head=d.head())
        self.assertFalse(ve.diff_has_code(['docs/guide.mdx']))

    def test_dirty_recovery_test_runs_configured_check(self):
        reviewed, report = self.start_fix('[[verify]]\npaths = ["test_parser.py"]\nrun = ["python3", "-B", "test_parser.py"]\n')
        Path('parser.py').write_text('x = 2\n')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        test = Path('test_parser.py')
        test.write_text('from parser import x\nassert x == 3\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=[str(test)])])
        import git_scene as gs
        old_index = gs.index_entries_digest()
        with self.assertRaises(subprocess.CalledProcessError) as failed:
            d.finish('code', reviewed, report, d.check_fix(reviewed, receipt))
        self.assertEqual(list(failed.exception.cmd), ['python3', '-B', str(test)])
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(gs.index_entries_digest(), old_index)
        self.assertTrue(sd.stage_status(d)['fix_recovery']['rework_eligible'])
        sd.prepare_stage_resume(d, resume_from='fix')
        test.write_text('from parser import x\nassert x == 2\n')
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, receipt)), 'again')

    def test_empty_fix_is_not_an_evidence_only_candidate(self):
        self.check_empty_fix(False)

    def test_empty_final_fix_retries_the_same_findings(self):
        self.check_empty_fix(True)

    def check_empty_fix(self, final):
        reviewed, report = self._start_fix(final)
        d.git('restore', 'parser.py')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        saved = d.load('fix-receipt')
        self.assertNotIn('non_test_snapshot', saved)
        sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaisesRegex(ValueError, 'unknown_state'):
            d.check_fix(reviewed, {'complete': False, 'blocker': None})
        self.assertIn('resume-stage --from fix', d.load('stage-blocker')['unblock_condition'])
        sd.prepare_stage_resume(d, resume_from='fix')
        target = 'final_review.fix_code' if final else 'modules.fix_code'
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], target)
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], target)
        self.assertEqual(d.load('fix-receipt'), saved)
        self.assertEqual(d.code_route(), 'fix')
        self.assertNotIn('Evidence-only recovery', d.workflow_stage('fix'))
        Path('parser.py').write_text('x = 2\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, receipt)), 'again')

    def test_fix_worker_guidance_only_applies_before_freeze(self):
        reviewed, _ = self._start_fix()
        hint = 'Change parser.py before retrying.'
        receipt = make_fix_receipt(complete=False, blocker=dict(
            category='verification_failed', reason='regression', unblock_condition=hint))
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.load('stage-blocker')['unblock_condition'], hint)
        sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaisesRegex(ValueError, 'verification_failed') as failed:
            d.check_fix(reviewed, receipt)
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['raw_receipt'], receipt)
        self.assertEqual(sd.stage_status(d)['fix_recovery'], {'evidence_only': True, 'rework_eligible': False})
        self.assertNotIn(hint, str(failed.exception))
        self.assertIn('rework_eligible', blocker['unblock_condition'])
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))

    def test_cli_frozen_fix_uses_driver_decision_guidance(self):
        self._backfill(final=True)
        receipt = make_fix_receipt(complete=False, blocker=dict(
            category='human_decision_required', reason='Keep v1?', unblock_condition='Rewrite parser.py.'))
        blocker = self.record_fix_failure(receipt, final=True)
        self.assertEqual(blocker['raw_receipt'], receipt)
        self.assertIn('--note', blocker['unblock_condition'])
        self.assertNotIn('Rewrite parser.py', blocker['unblock_condition'])

    def test_reported_failure_cannot_unlock_module(self):
        self.check_reported_failure(False)

    def test_reported_failure_cannot_unlock_final(self):
        self.check_reported_failure(True)

    def check_reported_failure(self, final):
        self._backfill(final)
        keys = ('fix-receipt', 'fix-evidence')
        original = [d.load(key) for key in keys]
        digest = sd.worktree_digest(d)
        stage = 'final_review.fix_code' if final else 'modules.fix_code'
        blocker = sd.record_stage_failure_cli(d, [stage, '--category', 'verification_failed'])
        self.assertNotIn('--rework-fix', blocker['unblock_condition'])
        self.assertEqual(sd.stage_status(d)['fix_recovery'], {'evidence_only': True, 'rework_eligible': False})
        with self.assertRaisesRegex(ValueError, 'failed driver verification'):
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='retry')
        self.assertEqual([d.load(key) for key in keys], original)
        self.assertEqual(sd.worktree_digest(d), digest)

    def test_interrupted_unlock_module(self):
        self.check_interrupted_unlock(False)

    def test_interrupted_unlock_final(self):
        self.check_interrupted_unlock(True)

    def check_interrupted_unlock(self, final):
        reviewed, report, _, evidence = self._backfill(final, broken=True)
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        original = d.store
        digest = sd.worktree_digest(d)
        saved = d.load('fix-evidence')
        archive = f"fix-rework-{reviewed}-{d.load('stage-blocker')['attempt']}"

        def interrupt(key, value):
            if key == 'fix-receipt':
                raise OSError('interrupted')
            original(key, value)

        def authorize():
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='correct whitespace')

        with patch.object(d, 'store', interrupt), self.assertRaises(OSError):
            authorize()
        self.assertTrue(sd.stage_status(d)['fix_recovery']['rework_eligible'])
        authorize()
        self.assertEqual(d.load(archive)['evidence'], saved)
        self.assertEqual(d.load(archive)['authorized_by'], 'operator')
        with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(reviewed, make_fix_receipt(complete=False, behavior_change=False, blocker={
                'category': 'environment_unavailable', 'reason': 'offline',
            }))
        sd.prepare_stage_resume(d, resume_from='fix', note='online again')
        checkpoint = d.load('stage-resume')
        self.assertEqual(checkpoint['rework_by'], 'operator')
        self.assertEqual(checkpoint['note'], 'correct whitespace')
        self.assertEqual(checkpoint['supplemental_note'], 'online again')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertNotIn('rework_by', d.load('stage-resume'))
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))
        self.assertIn('correct whitespace', d.workflow_stage('fix'))
        self.assertIn('online again', d.workflow_stage('fix'))
        self.assertEqual(sd.worktree_digest(d), digest)
        self.assertFalse(d.file_for('fix-evidence').exists())

    def test_resumed_reconciliation_binds_input_before_publication(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        original = d.store

        def interrupt(key, value):
            if key == 'implemented':
                raise OSError('interrupted')
            original(key, value)

        with patch.object(d, 'store', interrupt), self.assertRaises(OSError):
            d.impl_verified(receipt, reconcile=True)
        with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'pending impl-reconcile gate'):
            d.workflow_stage('impl_reconcile')
        with self.assertRaisesRegex(ValueError, 'pending receipt does not match'):
            d.impl_verified({**receipt, 'verification': 'different'}, reconcile=True)
        self.assertEqual(d.load('impl-reconcile')['pending_receipt'], receipt)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile_verified')
        self.assertTrue(d.file_for('impl-verified').exists())

    def test_malformed_top_level_freezes_dirty_fix(self):
        self.check_malformed_lock({'complete': True, 'evidence': 'done', 'blocker': None})

    def test_malformed_blocker_freezes_dirty_fix(self):
        self.check_malformed_lock(make_fix_receipt(blocker={}))

    def test_malformed_nested_entry_freezes_dirty_fix(self):
        self.check_malformed_lock(make_fix_receipt(verification_evidence=[{'target': 'malformed'}]))

    def check_malformed_lock(self, receipt):
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'unknown_state'):
            d.check_fix(reviewed, receipt)
        self.assertEqual(sd.stage_status(d)['fix_recovery'], {'evidence_only': True, 'rework_eligible': False})
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'changed non-test files'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_interrupted_handoff_replays_bound_reconciliation(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        original = d.store

        def interrupt(key, value):
            if key == 'impl-handoff':
                raise OSError('interrupted')
            original(key, value)

        with patch.object(d, 'store', interrupt), self.assertRaises(OSError):
            d.impl_verified(receipt, reconcile=True)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile_verified')
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_reverted_production_edit_is_not_test_only_history(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        prior = d.head()
        self.commit('other.py')
        d.git('revert', '--no-edit', 'HEAD')
        self.commit('test_parser.py')
        self.assertEqual(sorted(ve.recovery_rejections(prior, d.head())), ['other.py'])
        with self.assertRaisesRegex(ValueError, 'other.py.*unrecognized test'):
            d.impl_verified(make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])]), reconcile=True)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')

    def test_production_spec_is_not_a_test(self):
        name = 'src/service/src/main/java/example/PodSpec.java'
        test = name.replace('src/main', 'src/test')
        self.assertTrue(ve.is_reconciliation_test(test))
        reviewed, _ = self.start_fix()
        Path(name).parent.mkdir(parents=True)
        Path(name).write_text('class PodSpec {}\n')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(added=[name])]))
        self.assertIn(name, d.load('fix-receipt')['non_test_snapshot']['files'])
        self.assertFalse(ve.is_reconciliation_test(name))

    def test_named_paths_are_case_sensitive_and_units_are_not(self):
        opts = dict(refs=['GET /users', 'GET /Users', 'U1'], require_unit_coverage=True)
        for name in opts['refs'][:2]:
            receipt = make_impl_receipt(evidence=[make_entry(name + ', u1', exception='manual')])
            with self.subTest(name=name), self.assertRaisesRegex(ve.EvidenceValidationError, 'missing active'):
                ve.validate_complete(receipt, ['api.py'], **opts)
        receipt = make_impl_receipt(evidence=[make_entry('GET /users, GET /Users, u1', exception='manual')])
        ve.validate_complete(receipt, ['api.py'], **opts)

    def test_historical_lookups_are_batched(self):
        paths = ['test_a.py', 'test_b.py']
        for path in paths:
            self.commit(path)
        base = d.head()
        d.git('rm', *paths)
        d.git('commit', '-qm', 'remove tests')
        entry = make_entry(added=paths, inspected=paths, exception='manual')
        with patch.object(ve, '_git_entry', wraps=ve._git_entry) as inspect:
            result = ve.validate_complete(make_impl_receipt(evidence=[entry, entry]), paths, base=base, head=d.head())
        self.assertEqual(result['proof_tests'], [])
        self.assertEqual(inspect.call_count, 2)

    def test_document_classification_batches_head_blobs(self):
        paths = ['one.md', 'two.md', 'empty.md', 'large.md']
        for name, text in zip(paths, ('abc', 'abc', '', 'x' * 150000)):
            Path(name).write_text(text)
        d.git('add', *paths)
        d.git('commit', '-qm', 'documents')
        with patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as popen:
            self.assertFalse(ve.diff_has_code(paths))
        self.assertEqual(popen.call_count, 2)
        base = d.head()
        for path in paths:
            Path(path).write_text('changed\n')
        d.git('commit', '-qam', 'update documents')
        head = d.head()
        with patch.object(subprocess, 'Popen', wraps=subprocess.Popen) as popen:
            self.assertFalse(ve.diff_has_code(paths, base=base, head=head))
        self.assertEqual(popen.call_count, 2)

    def test_deleted_script_requires_successful_git_inspection(self):
        path = Path('script.txt')
        path.write_text('#!/bin/sh\n')
        d.git('add', str(path))
        d.git('commit', '-qm', 'script')
        base = d.head()
        path.unlink()
        receipt = make_impl_receipt(behavior_change=False)
        for failure in (OSError('unavailable'), subprocess.CompletedProcess([], 1, stdout=b'')):
            with patch.object(ve.subprocess, 'run', side_effect=[failure]), self.assertRaises(ve.EvidenceInspectionError):
                ve.validate_complete(receipt, [str(path)])
        d.git('commit', '-qam', 'remove script')
        with patch.object(ve.ss, 'iter_changes', side_effect=ValueError('failed')), self.assertRaises(ve.EvidenceInspectionError):
            ve.validate_complete(receipt, [str(path)], base=base, head=d.head())

    def test_recovery_lists_new_untracked_test_as_added(self):
        reviewed, _ = self._start_fix()
        path = 'test_parser.py'
        Path(path).write_text('from parser import x\nassert x == 2\n')
        entry = make_entry(inspected=[path], added=[path])
        with self.assertRaisesRegex(ValueError, 'tests_added_or_changed only'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[entry]))
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('tests_added_or_changed only', d.workflow_stage('fix'))
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=[path])])
        self.assertEqual(d.check_fix(reviewed, receipt), receipt['evidence'])

    def test_oversized_path_locks_original_fix(self):
        self.check_failed_path('test_' + 'x' * 300 + '.py', 'missing_input')

    def test_inspection_error_locks_original_fix(self):
        original = Path.lstat

        def fail_one(path):
            if str(path) == 'test_unreadable.py':
                raise PermissionError('unreadable')
            return original(path)

        with patch.object(Path, 'lstat', fail_one):
            self.check_failed_path('test_unreadable.py', 'environment_unavailable')

    def check_failed_path(self, name, category):
        reviewed, _ = self._start_fix()
        receipt = make_fix_receipt(verification_evidence=[make_entry(reused=[name])])
        with self.assertRaisesRegex(ValueError, category):
            d.check_fix(reviewed, receipt)
        self.assertEqual(sd.stage_status(d)['active_blocker']['category'], category)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))

    def test_config_regression_names_remain_valid(self):
        paths = ['tests/vite.config.test.ts', 'tests/test_config.js', 'src/routes/payment.spec.ts',
                 'packages/app/src/__tests__/checkout.tsx']
        base = d.head()
        for name in paths:
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text('assert(true)\n')
        d.git('add', *paths)
        d.git('commit', '-qm', 'config tests')
        # Declared proof can be valid without granting permission to edit a routable source.
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), ['src/routes/payment.spec.ts'])
        ev = ve.validate_complete(make_impl_receipt(evidence=[make_entry(added=paths)]), paths)
        self.assertEqual(ev['proof_tests'], paths)

    def test_staged_only_edit_is_not_frozen(self):
        reviewed, _ = self._start_fix()
        d.git('add', 'parser.py')
        Path('parser.py').write_text('x = 1\n')
        with self.assertRaisesRegex(ValueError, 'staged paths'):
            d.check_fix(reviewed, make_fix_receipt())
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        d.git('restore', '--staged', 'parser.py')
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertNotIn('Evidence-only recovery', d.workflow_stage('fix'))

    def test_diagnostic_git_path_round_trip(self):
        import json
        import os
        import stage_blockers as sb
        name = os.fsdecode(b'fix-\xff.txt')
        reviewed, report, _, evidence = self._backfill(broken=True)
        observe = sb.observe_git_state

        def observed(*args, **kwargs):
            scene = observe(*args, **kwargs)
            scene['changed_paths'].append(name)
            return scene

        with patch.object(sb, 'observe_git_state', observed), self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        status = sd.stage_status(d)
        payload = json.loads(Path(status['active_blocker']['evidence_file']).read_text())
        self.assertIn(name, payload['observed_git']['changed_paths'])
        self.assertTrue(status['fix_recovery']['rework_eligible'])

    def test_diagnostic_boundary_keeps_original_candidate(self):
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        snapshot = d.load('fix-receipt')['non_test_snapshot']
        sd.prepare_stage_resume(d, resume_from='fix')
        path = Path('parser.test.ts')
        path.write_text('test()\n')
        d.git('update-index', '--chmod=+x', '--', 'parser.py')
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=[str(path)])])
        with self.assertRaisesRegex(ValueError, 'index.*diagnostics='):
            d.check_fix(reviewed, receipt)
        self.assertIn('stage', d.load('stage-blocker')['unblock_condition'])
        d.git('restore', '--staged', '--', 'parser.py')
        sd.prepare_stage_resume(d, resume_from='fix')
        route = Path('src/pages/payment.test.ts')
        route.parent.mkdir(parents=True)
        route.write_text('test()\n')
        with self.assertRaisesRegex(ValueError, 'payment.test.ts.*ambiguous.*diagnostics='):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.load('fix-receipt')['non_test_snapshot'], snapshot)

    def test_production_ancestry_cannot_be_erased_by_nested_roots(self):
        paths = ['src/main/java/org/example/src/test/PodSpec.java', 'public/checkout.test.js',
                 'server/api/payment.test.ts', 'packages/web/public/checkout.test.js',
                 'main/tests/PodSpec.java', 'service/test_payment.py', 'packages/web/service/test_payment.py']
        self.assertTrue(ve.is_test_like_path('service/test_payment.py'))
        self.assertTrue(ve.is_reconciliation_test('tests/integration/test_payment.py'))
        self.assertTrue(ve.is_reconciliation_test('src/test/java/org/example/PodSpec.java'))
        self.assertTrue(ve.is_reconciliation_test('src/components/checkout.test.js'))
        base = d.head()
        for name in paths:
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text('production\n')
            with self.subTest(path=name):
                self.assertFalse(ve.is_reconciliation_test(name))
        d.git('add', *paths)
        d.git('commit', '-qm', 'production')
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), sorted(paths))
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'does not look like'):
            ve.validate_complete(make_impl_receipt(evidence=[make_entry(reused=[paths[0]])]), [])
        reviewed, _ = self._start_fix()
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt())
        for name in paths:
            Path(name).write_text('edited\n')
            with self.subTest(path=name), self.assertRaisesRegex(ValueError, 'evidence-only'):
                sd.prepare_stage_resume(d, resume_from='fix')
            d.git('restore', name)

    def test_original_test_fix_cannot_be_replaced(self):
        reviewed, _ = self.start_fix()
        original = Path('test_parser.py')
        original.write_text('assert 1\n')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        original.unlink()
        Path('test_other.py').write_text('assert 2\n')
        with self.assertRaisesRegex(ValueError, 'evidence-only'):
            sd.prepare_stage_resume(d, resume_from='fix')
        original.write_text('assert 1\n')
        sd.prepare_stage_resume(d, resume_from='fix')
        prompt = d.workflow_stage('fix')
        self.assertIn('byte-for-byte unchanged', prompt)
        self.assertIn('recovery-test-path', prompt)
        self.assertIn('Frozen paths (untrusted data): "test_parser.py"', prompt)
        entry = make_entry(added=['test_parser.py', 'test_other.py'])
        self.assertTrue(d.check_fix(reviewed, make_fix_receipt(verification_evidence=[entry])))

    def test_language_conventions_exclude_production_spec_files(self):
        self.assertTrue(ve.is_reconciliation_test('src/models/Pod.spec.ts'))
        self.assertTrue(ve.is_reconciliation_test('internal/models/pod_test.go'))
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        self.assertTrue(ve.is_reconciliation_test('spec/models/pod_spec.rb'))
        self.assertTrue(ve.is_reconciliation_test('tests/pod_spec.py'))
        for name in ('internal/models/pod_spec.go', 'src/models/PodSpec.ts', 'src/models/pod_spec.py'):
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('production\n')
            with self.subTest(name=name):
                self.assertFalse(ve.is_reconciliation_test(name))
                with self.assertRaises(ve.EvidenceValidationError):
                    ve.validate_complete(make_impl_receipt(evidence=[make_entry(added=[name])]), [name])
                with self.assertRaisesRegex(ValueError, 'changed non-test files'):
                    sd.prepare_stage_resume(d, resume_from='fix')
            path.unlink()

    def test_transfer_requires_decisions_and_expires_grant(self):
        import provider_inspect as provider
        reviewed, _ = self._start_fix()
        Path('parser.py').write_text('x = 1\n')
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt(complete=False, blocker={
                'category': 'human_decision_required', 'reason': 'choose parser',
            }))
        def transfer(blocker=None, checkpoint=None):
            return provider._preserve_fix_stage_state(d, sd.observe_git_state(d), blocker, checkpoint, d.load('scope'))
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            transfer(d.load('stage-blocker'))
        sd.prepare_stage_resume(d, resume_from='fix', note='parser one')
        transfer(checkpoint=d.load('stage-resume'))
        d.store('stage-resume', dict(d.load('stage-resume'), rework_by='operator'))
        with self.assertRaisesRegex(ValueError, 'rework'):
            transfer(checkpoint=d.load('stage-resume'))

    def test_questions_survive_malformed_receipt_and_later_failure(self):
        reviewed, _ = self._start_fix()
        for complete, question, answer in [(False, 'Parser?', 'use parser one'), (True, 'API?', 'retain API')]:
            receipt = make_fix_receipt(complete=complete, blocker={
                'category': 'human_decision_required', 'reason': question,
            })
            del receipt['verification_evidence']
            with self.assertRaises(ValueError):
                d.check_fix(reviewed, receipt)
            self.assertIn(question, d.load('stage-blocker')['decision_questions'])
            sd.record_stage_blocker(d, stage='modules.fix_code', category='unknown_state', reason='exit 2')
            with self.assertRaisesRegex(ValueError, 'note'):
                sd.prepare_stage_resume(d, resume_from='fix')
            sd.prepare_stage_resume(d, resume_from='fix', note=answer)
        for answer in ('use parser one', 'retain API'):
            self.assertIn(answer, d.workflow_stage('fix'))

    def test_infrastructure_failure_keeps_fix_decision(self):
        reviewed, report, receipt, _ = self._backfill()
        sd.prepare_stage_resume(d, resume_from='fix', note='retain API')
        evidence = d.check_fix(reviewed, receipt)
        with patch.object(d, 'verify', side_effect=OSError('offline')), self.assertRaises(OSError):
            d.finish('code', reviewed, report, evidence)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('retain API', d.workflow_stage('fix'))
        self.assertNotIn('rework_by', d.load('stage-resume'))

    def test_reconcile_inherits_decision_and_writer(self):
        self._start_module()
        sd.prepare_stage_resume(d, resume_from='implement', note='retain API')
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        self.assertIn('retain API', d.workflow_stage('impl_reconcile'))
        self.commit('test_parser.py')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(make_impl_receipt(skills=['author 1.0'], evidence=[make_entry(exception='manual')]), reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertIn('retain API', d.workflow_stage('impl_reconcile'))
        receipt = make_impl_receipt(skills=['reader 1.0', 'worker 1.0'], evidence=[make_entry(added=['test_parser.py'])],
                                    handoff=dict(proof_tests=['parser.py'], simplified_through=None, settled_decision_conflicts=[]))
        self.assertEqual(d.impl_verified(receipt, reconcile=True), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['proof_tests'], ['test_parser.py'])
        self.assertIn('author 1.0', d.load('implemented')[1])
        d.simplify_route()
        d.simplify_skip()
        self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')
        journal = d.code_journal().read_text()
        for skill in ('author 1.0', 'worker 1.0', 'reader 1.0'):
            self.assertEqual(journal.count(skill), 1)

    def test_protected_fix_preserves_question(self):
        reviewed, _ = self.start_fix()
        plan = d.load('plan')
        Path(plan).write_text('changed')
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.check_fix(reviewed, make_fix_receipt(complete=False, behavior_change=False, blocker={
                'category': 'human_decision_required', 'questions': ['Which parser?'], 'reason': 'choose',
            }))
        self.assertEqual(d.load('stage-blocker')['decision_questions'], ['Which parser?'])
        d.git('restore', plan)
        with self.assertRaisesRegex(ValueError, 'note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='first parser')

    def test_protected_implementation_may_be_corrected(self):
        self._start_module()
        plan = d.load('plan')
        Path(plan).write_text('modified plan')
        Path('parser.py').write_text('x = 1\n')
        d.git('add', plan, 'parser.py')
        d.git('commit', '-qm', 'mixed')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        receipt['handoff'] = dict(simplified_through=None, proof_tests=['test_missing.py'], settled_decision_conflicts=[])
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.impl_verified(receipt)
        self.assertEqual(d.load('stage-blocker')['raw_receipt'], receipt)
        d.git('restore', '--source=HEAD^', '--staged', '--worktree', plan)
        d.git('commit', '-qm', 'restore plan')
        sd.prepare_stage_resume(d, resume_from='implement')
        receipt['handoff'] = None
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')

    def test_empty_documentation_evidence_survives_review(self):
        self._start_module()
        self.commit('notes.md')
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=False)), 'impl-verified')
        d.simplify_route()
        d.simplify_skip()
        self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')

    def test_missing_structured_verification_stops_review(self):
        self._start_module()
        self.commit('parser.py')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        self.assertEqual(d.impl_verified(receipt), 'impl-verified')
        d.simplify_route()
        d.simplify_skip()
        reviewed = d.begin('code')
        saved = d.load('verification')
        d.file_for('verification').unlink()
        for action in (lambda: d.begin('code'), lambda: d.workflow_stage('code_review'),
                       lambda: d.finish('code', reviewed, self.report(), None)):
            with self.assertRaisesRegex(ValueError, 'restore.*verification'):
                action()
        for altered in ({'entries': []}, {'behavior_change': None}):
            d.store('verification', dict(saved, evidence={**saved['evidence'], **altered}))
            with self.assertRaisesRegex(ValueError, 'restore.*verification'):
                d.finish('code', reviewed, self.report(), None)
        d.store('verification', saved)
        self.assertIn('manual', d.workflow_stage('code_review'))

    def test_post_check_inspection_retries_gate(self):
        self.check_post_check_inspection('implement')

    def test_post_check_inspection_retries_reconciliation(self):
        self.check_post_check_inspection('reconcile')

    def test_post_check_inspection_retries_simplification(self):
        self.check_post_check_inspection('simplify')

    def check_post_check_inspection(self, stage):
        self._start_module(config_text='template = "compound-engineering"\n' if stage == 'simplify' else None)
        Path('parser.py').write_text('x = 1\n' * 30)
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')], handoff=dict(
            simplified_through=None, proof_tests=[], settled_decision_conflicts=[]))
        if stage == 'reconcile':
            self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        if stage == 'simplify':
            self.assertEqual(d.impl_verified(receipt), 'impl-verified')
            self.assertEqual(d.simplify_route(), 'run')
            self.commit('parser.py')
        rev = d.head()
        canonical_plan = d.require_canonical_plan

        def inspect(commit):
            if commit == rev:
                raise subprocess.CalledProcessError(128, 'git cat-file')
            return canonical_plan(commit)

        with patch.object(d, 'require_canonical_plan', inspect), self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            if stage == 'simplify':
                d.simplified(dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                                  summary='simplify', skills=['compound-engineering 1 (ce-simplify-code)'], blocker=None))
            else:
                d.impl_verified(receipt, reconcile=stage == 'reconcile')
        expected = 'simplify_verified' if stage == 'simplify' else 'impl_verified'
        self.assertEqual(sd.prepare_stage_resume(d)['status'], expected)

    def test_missing_checks_reruns_verification(self):
        self.check_reuse(None)

    def test_partial_checks_reruns_verification(self):
        self.check_reuse(['git diff --check'])

    def test_substituted_checks_reruns_verification(self):
        self.check_reuse(['substituted'])

    def check_reuse(self, replacement):
        self._start_module(config_text='[[verify]]\npaths = ["parser.py"]\nrun = ["python3", "-V"]\n')
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        rec = d.load('impl-reconcile')
        if replacement is None:
            rec.pop('ran')
        else:
            rec['ran'] = replacement
        d.store('impl-reconcile', rec)
        with patch.object(d, 'verify', wraps=d.verify) as verify:
            d.impl_verified(make_impl_receipt(evidence=[make_entry(exception='manual')]), reconcile=True)
        verify.assert_called_once()

    def test_build_files_never_qualify_as_regression_tests(self):
        Path('tests').mkdir()
        base = d.head()
        paths = ['tests/Dockerfile.ci', 'tests/linux.Dockerfile', 'tests/BUILD', 'tests/BUILD.bazel',
                 'tests/settings.gradle.kts', 'tests/quality.gradle.kts', 'tests/meson.build', 'requirements-test.in',
                 'test-requirements.txt', 'test-requirements.in', 'ci_constraints.txt',
                 'src/app/api/test/route.ts', 'src/pages/test/index.tsx', 'tests/vite.config.ts',
                 'tests/webpack.config.js', 'tests/jest.config.js', 'src/pages/test-drive.tsx',
                 'src/routes/test-payment.ts', 'src/app/smoke.ts', 'src/app/test/page.module.css',
                 'src/app/test/page.scss', 'src/pages/test-drive.astro']
        for name in paths:
            self.assertTrue(ve.diff_has_code([name]), name)
        for path in paths:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text('build\n')
        d.git('add', *paths)
        d.git('commit', '-qm', 'build')
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), sorted(paths))
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        for path in paths:
            with self.subTest(path=path), self.assertRaises(ve.EvidenceValidationError):
                ve.validate_complete(make_impl_receipt(evidence=[make_entry(reused=[path])]), [])
        Path(paths[-1]).write_text('different\n')
        with self.assertRaisesRegex(ValueError, 'changed non-test files'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_explicit_non_jvm_tests_under_main(self):
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        paths = ['src/main/parser_test.go', 'src/main/__tests__/ipc.test.ts']
        for path in paths:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text('test\n')
            self.assertTrue(ve.is_reconciliation_test(path))
        self.assertTrue(d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(added=paths)])))

    def test_git_inspection_failure_retries_gate_not_worker(self):
        self._start_module()
        self.commit('parser.py')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        with patch.object(ve.ss, 'iter_changes', side_effect=ValueError('failed')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(receipt)
        self.assertFalse(d.file_for('impl-reconcile').exists())
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_verified')
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')

    def test_proof_inspection_retries_implementation_gate(self):
        self.check_proof_inspection(False)

    def test_proof_inspection_retries_reconciliation_gate(self):
        self.check_proof_inspection(True)

    def check_proof_inspection(self, reconcile):
        self._start_module()
        self.commit('test_parser.py')
        if reconcile:
            self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        receipt = make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])])
        with patch.object(ve, 'regular_tree_paths', side_effect=[{'test_parser.py'}, ve.EvidenceInspectionError('ls-tree')]):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(receipt, reconcile=reconcile)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_pending_coverage_recovery(self):
        self.check_pending_inspection(False, 'cat-file')

    def test_pending_reconcile_coverage_recovery(self):
        self.check_pending_inspection(True, 'cat-file')

    def test_pending_module_ancestry_recovery(self):
        self.check_pending_inspection(True, 'merge-base')

    def check_pending_inspection(self, reconcile, command):
        self._start_module()
        self.commit('test_parser.py')
        handoff = dict(simplified_through=d.head() if command == 'cat-file' else None,
                       proof_tests=[], settled_decision_conflicts=[])
        if reconcile:
            self.assertEqual(d.impl_verified(make_impl_receipt(handoff=handoff)), 'reconcile')
        receipt = make_impl_receipt(handoff=handoff, evidence=[make_entry(added=['test_parser.py'])])
        run = subprocess.run

        def fail_inspection(args, **kwargs):
            if (command == 'cat-file' and '--batch-check=%(objecttype)' in args or
                    command == 'merge-base' and args[:2] == ['git', 'merge-base']):
                return subprocess.CompletedProcess(args, 128, stderr=b'unavailable')
            return run(args, **kwargs)

        with patch.object(subprocess, 'run', fail_inspection), self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.impl_verified(receipt, reconcile=reconcile)
        gate = 'modules.impl_reconcile_verified' if reconcile else 'modules.impl_verified'
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], gate)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_transient_ancestry_failure_keeps_input(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        self.commit('test_parser.py')
        receipt = make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])])
        run = subprocess.run

        def fail_ancestry(args, **kwargs):
            if 'merge-base' in args and '--no-optional-locks' in args:
                return subprocess.CompletedProcess(args, 128)
            return run(args, **kwargs)

        with patch.object(subprocess, 'run', fail_ancestry), self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.impl_verified(receipt, reconcile=True)
        self.assertEqual(d.load('impl-reconcile')['pending_receipt'], receipt)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')

    def test_history_inspection_retries_reconciliation_gate(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        self.commit('test_parser.py')
        receipt = make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])])
        with patch.object(ve.ss, 'iter_changes', side_effect=ValueError('log failed')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(receipt, reconcile=True)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_rejected_fix_follows_archived_acceptance(self):
        self.check_fix_retry_history([make_entry(red='C', added=['missing.py'])])

    def test_empty_retry_retains_archived_acceptance(self):
        self.check_fix_retry_history([])

    def test_interrupted_rejected_fix_keeps_newest_observation(self):
        self.check_fix_retry_history([make_entry(red='C', added=['missing.py'])], interrupt=True)

    def check_fix_retry_history(self, rejected, interrupt=False):
        reviewed, report = self._start_fix()
        first = [make_entry(red='A', added=['missing.py'])]
        accepted = [make_entry(red='B', exception='manual')]
        for attempt, success in ((first, accepted), (rejected, [make_entry(red='D', exception='manual')])):
            receipt = make_fix_receipt(verification_evidence=attempt)
            if interrupt and attempt == rejected:
                with patch('stage_blockers._write_evidence_file', side_effect=OSError('cut')), self.assertRaises(OSError):
                    d.check_fix(reviewed, receipt)
            else:
                with self.assertRaisesRegex(ValueError, 'missing_input'):
                    d.check_fix(reviewed, receipt)
            sd.prepare_stage_resume(d, resume_from='fix')
            evidence = d.check_fix(reviewed, make_fix_receipt(verification_evidence=success))
        d.finish('code', reviewed, report, evidence)
        self.assertEqual(d.load('verification')['evidence']['observation_history'], [first, rejected or accepted])

    def test_fix_blocker_replays_interrupted_transfer(self):
        self.check_blocked_fix_history(True)

    def test_fix_blocker_replay_is_idempotent(self):
        self.check_blocked_fix_history(False)

    def test_interrupted_fix_blocker_after_acceptance(self):
        self.check_blocked_fix_history(True, accepted=True)

    def check_blocked_fix_history(self, interrupt, accepted=False):
        reviewed, report = self._start_fix()
        prior = [make_entry(red='prior acceptance', exception='manual')]
        if accepted:
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=prior))
        red = [make_entry(red='stopped attempt')]
        blocked = make_fix_receipt(complete=False, verification_evidence=red, blocker=dict(
            category='environment_unavailable', reason='offline'))
        if interrupt:
            with patch('stage_blockers.save_fix_observations', side_effect=OSError('cut')), \
                    self.assertRaisesRegex(OSError, 'cut.*diagnostics='):
                d.check_fix(reviewed, blocked)
        else:
            with self.assertRaisesRegex(ValueError, 'offline'):
                d.check_fix(reviewed, blocked)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('prior_verification_evidence', d.workflow_stage('fix'))
        evidence = d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(exception='manual')]))
        d.finish('code', reviewed, report, evidence)
        self.assertEqual(d.load('verification')['evidence']['observation_history'], [prior, red] if accepted else [red])

    def test_changed_fix_head_retains_new_question_without_accepting_receipt(self):
        reviewed, _ = self._start_fix()
        d.git('commit', '-qam', 'accidental fix commit')
        receipt = make_fix_receipt(complete=False, blocker=dict(
            category='human_decision_required', reason='Choose version', questions=['Keep v1?']))
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            d.check_fix(reviewed, json.dumps(receipt), process={'exit_code': 1})
        blocked = d.load('stage-blocker')
        self.assertEqual(blocked['raw_receipt'], receipt)
        self.assertEqual(blocked['process']['exit_code'], 1)
        self.assertEqual(blocked['decision_questions'], ['Keep v1?'])
        self.assertFalse(d.file_for('fix-evidence').exists())
        d.git('reset', '--mixed', reviewed)
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='Keep it')
        self.assertIn('Keep v1?', d.workflow_stage('fix'))

    def record_fix_failure(self, receipt, *, final=False, stage=None):
        stage = stage or ('final_review.fix_code' if final else 'modules.fix_code')
        with patch('sys.stdin.read', return_value=json.dumps(receipt)):
            return sd.record_stage_failure_cli(d, [stage, '--exit-code', '1', '--stdin-receipt'])

    def test_cli_failed_fix_locks_writes_and_keeps_red_observation(self):
        self.check_cli_failed_fix('modules.fix_code')

    def test_cli_nested_fix_locks_writes(self):
        self.check_cli_failed_fix('modules.review_code.fix_code')

    def test_cli_continued_fix_locks_writes(self):
        self.check_cli_failed_fix('continued_module_review.fix_code')

    def check_cli_failed_fix(self, stage):
        reviewed, report = self._start_fix()
        red = [make_entry(commands=[('pytest', 'failed', 'failed')], red='prior red')]
        blocked = self.record_fix_failure(make_fix_receipt(verification_evidence=red), stage=stage)
        self.assertTrue(blocked.get('evidence_only_recovery'))
        self.assertEqual(blocked['stage'], 'modules.fix_code')
        self.assertEqual(blocked['process']['exit_code'], 1)
        self.assertFalse(d.file_for('fix-evidence').exists())
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('parser.py').write_text('x = 3\n')
        good = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        with self.assertRaisesRegex(ValueError, 'restore frozen paths'):
            d.check_fix(reviewed, good)
        Path('parser.py').write_text('x = 2\n')
        sd.prepare_stage_resume(d, resume_from='fix')
        d.finish('code', reviewed, report, d.check_fix(reviewed, good))
        self.assertEqual(d.load('verification')['evidence']['observation_history'], [red])

    def test_cli_retry_archives_acceptance_before_blocked_observation(self):
        reviewed, report = self._start_fix()
        prior = [make_entry(red='A', exception='manual')]
        red = [make_entry(red='B')]
        d.check_fix(reviewed, make_fix_receipt(verification_evidence=prior))
        self.record_fix_failure(make_fix_receipt(complete=False, verification_evidence=red))
        sd.prepare_stage_resume(d, resume_from='fix')
        evidence = d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(exception='manual')]))
        d.finish('code', reviewed, report, evidence)
        self.assertEqual(d.load('verification')['evidence']['observation_history'], [prior, red])

    def test_cli_decision_blocks_stale_publication(self):
        self.check_decision_publication(cli=True)

    def test_interrupted_decision_blocks_stale_publication(self):
        self.check_decision_publication(cli=False)

    def check_decision_publication(self, cli):
        reviewed, report = self._start_fix(final=not cli)
        good = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        evidence = d.check_fix(reviewed, good)
        stopped = make_fix_receipt(complete=False, blocker=dict(
            category='human_decision_required', reason='Keep API?'))
        if cli:
            self.record_fix_failure(stopped)
        else:
            store = d.store

            def cut(key, data):
                store(key, data)
                if key == 'stage-blocker':
                    raise KeyboardInterrupt

            with patch.object(d, 'store', cut), self.assertRaises(KeyboardInterrupt):
                d.check_fix(reviewed, stopped)
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.finish('code', reviewed, report, evidence)
        self.assertEqual(d.head(), reviewed)
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='yes')
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertIn('Keep API?', d.workflow_stage('fix'))
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, good)), 'again')

    def test_cli_captured_fix_retains_explicit_question(self):
        self.check_capture_decision(cli=True)

    def test_captured_fix_retains_worker_question(self):
        self.check_capture_decision(cli=False)

    def test_blocker_first_cut_retains_lock_and_question(self):
        self.check_capture_decision(cli=True, cut_at='stage-blocker')

    def check_capture_decision(self, cli, cut_at='fix-receipt'):
        reviewed, report = self._start_fix()
        good = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        store = d.store

        def cut(key, data):
            store(key, data)
            if key == cut_at:
                raise KeyboardInterrupt

        with patch.object(d, 'store', cut), self.assertRaises(KeyboardInterrupt):
            if cli:
                with patch('sys.stdin.read', return_value=json.dumps(good)):
                    sd.record_stage_failure_cli(d, ['modules.fix_code', '--stdin-receipt',
                                                    '--category', 'human_decision_required', '--question', 'Keep API?'])
            else:
                d.check_fix(reviewed, dict(good, blocker=dict(category='human_decision_required', reason='Keep API?')))
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.check_fix(reviewed, good)
        sd.prepare_stage_resume(d, resume_from='fix', note='yes')
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))
        self.assertIn('Keep API?', d.workflow_stage('fix'))
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, good)), 'again')

    def test_dirty_fallback_cut_keeps_fix_question_and_digest(self):
        reviewed, _ = self._start_fix()
        receipt = make_fix_receipt(blocker=dict(category='human_decision_required', reason='Keep API?'))
        store = d.store

        def cut(key, data):
            store(key, data)
            if key == 'fix-receipt':
                raise KeyboardInterrupt

        with patch.object(d, 'dirty', side_effect=OSError('offline')), patch.object(d, 'store', cut), \
                self.assertRaises(KeyboardInterrupt):
            d.check_fix(reviewed, receipt)
        self.assertIn('capture_digest', d.load('fix-receipt'))
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'unchanged original fix'):
            sd.prepare_stage_resume(d, resume_from='fix', note='yes')
        Path('parser.py').write_text('x = 2\n')
        sd.prepare_stage_resume(d, resume_from='fix', note='yes')
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))
        self.assertIn('Keep API?', d.workflow_stage('fix'))

    def test_cli_complete_final_fix_never_publishes_proof_even_if_valid(self):
        reviewed, _ = self._start_fix(final=True)
        sd.prepare_stage_resume(d, resume_from='fix', note='keep v1')
        good = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        d.check_fix(reviewed, good)
        blocked = self.record_fix_failure(good, final=True)
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertTrue(blocked.get('evidence_only_recovery'))
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('keep v1', d.workflow_stage('fix'))

    def test_cli_empty_fix_locks_only_completed_edits(self):
        self._start_fix()
        for receipt in ('interrupted', make_fix_receipt(complete=False)):
            self.assertFalse(self.record_fix_failure(receipt).get('evidence_only_recovery'))
            sd.prepare_stage_resume(d, resume_from='fix')
        self.assertTrue(self.record_fix_failure(make_fix_receipt()).get('evidence_only_recovery'))
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))

    def test_cli_snapshot_outage_preserves_diagnostics_and_requires_original_edits(self):
        self._start_fix()
        receipt = make_fix_receipt(blocker=dict(category='human_decision_required', reason='Keep v1?'))
        with patch.object(d.stg, '_fix_snapshot', side_effect=OSError('offline')):
            blocked = self.record_fix_failure(receipt)
        self.assertEqual(blocked['decision_questions'], ['Keep v1?'])
        self.assertEqual(blocked['process']['exit_code'], 1)
        self.assertIn('offline', blocked['reason'])
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'unchanged original fix'):
            sd.prepare_stage_resume(d, resume_from='fix', note='yes')
        Path('parser.py').write_text('x = 2\n')
        sd.prepare_stage_resume(d, resume_from='fix', note='yes')
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))

    def test_cli_wrong_head_is_diagnostic_only(self):
        reviewed, _ = self._start_fix()
        d.git('commit', '-qam', 'accidental fix commit')
        with patch('sys.stdin.read', return_value=json.dumps(make_fix_receipt())):
            blocked = sd.record_stage_failure_cli(d, [
                'modules.fix_code', '--stdin-receipt', '--category', 'human_decision_required', '--question', 'Keep API?'])
        self.assertEqual(blocked['decision_questions'], ['Keep API?'])
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        d.git('reset', '--mixed', reviewed)
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_cli_capture_failure_cannot_drop_explicit_decision(self):
        self._start_fix()
        self.check_cli_failure_diagnostics('_fix_snapshot')

    def test_cli_candidate_failure_cannot_drop_explicit_decision(self):
        self._start_fix()
        self.check_cli_failure_diagnostics('fix_candidate')

    def check_cli_failure_diagnostics(self, operation):
        with patch('sys.stdin.read', return_value=json.dumps(make_fix_receipt())), \
                patch.object(d.stg, operation, side_effect=OSError('offline')):
            try:
                sd.record_stage_failure_cli(d, [
                    'modules.fix_code', '--stdin-receipt', '--category', 'human_decision_required',
                    '--question', 'Keep API?', '--reason', 'compatibility', '--exit-code', '1'])
            except ValueError as exc:
                self.assertIn('offline', str(exc))
        blocked = d.load('stage-blocker')
        self.assertEqual(blocked['process']['exit_code'], 1)
        self.assertIn('offline', blocked['reason'])
        self.assertIn('compatibility', blocked['reason'])
        self.assertEqual(blocked['decision_questions'], ['Keep API?'])
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_accidental_commit_preserves_fix_decision_only_for_reviewed_head(self):
        reviewed, _ = self._start_fix()
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt(complete=False, blocker=dict(
                category='human_decision_required', reason='Choose version')))
        sd.prepare_stage_resume(d, resume_from='fix', note='KEEP_V1')
        d.git('commit', '-qam', 'accidental fix commit')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            d.check_fix(reviewed, make_fix_receipt())
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='fix')
        d.git('reset', '--mixed', reviewed)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('KEEP_V1', d.workflow_stage('fix'))

    def test_original_and_latest_fix_evidence_survive_resume(self):
        self.check_fix_history(False)

    def test_final_fix_observations_survive_resume(self):
        self.check_fix_history(True)

    def check_fix_history(self, final):
        reviewed, report = self._start_fix(final)
        first = make_entry(red='initial failure', added=['missing.py'])
        latest = make_entry(red='second failure', added=['other.py'])
        for observation in (first, latest):
            with self.assertRaisesRegex(ValueError, 'missing_input'):
                d.check_fix(reviewed, make_fix_receipt(verification_evidence=[observation]))
            sd.prepare_stage_resume(d, resume_from='fix')
        saved = d.load('fix-receipt')
        self.assertEqual(saved['prior_verification_evidence'], [first])
        self.assertEqual(saved['latest_verification_evidence'], [latest])
        prompt = d.workflow_stage('fix')
        self.assertIn('prior_verification_evidence', prompt)
        self.assertIn('latest_verification_evidence', prompt)
        current = make_entry(exception='manual')
        evidence = d.check_fix(reviewed, make_fix_receipt(verification_evidence=[current]))
        self.assertEqual(d.finish('code', reviewed, report, evidence), 'again')
        published = d.load('verification')['evidence']
        self.assertEqual(published['entries'], [current])
        self.assertEqual(published['observation_history'], [[first], [latest]])
        d.begin('code')
        review = d.workflow_stage('code_review')
        self.assertIn('Prior untrusted observations (not current proof)', review)
        for claim in ('initial failure', 'second failure'):
            self.assertIn(claim, review)
            self.assertIn(claim, ve.format_summary(published))
        self.assertEqual(d.review_action(d.head(), self.report()), 'clean')
        for rendered in (d.code_journal().read_text(), d.modules_journal().read_text()):
            for claim in ('initial failure', 'second failure', 'manual', '1 passed', 'not current proof'):
                self.assertIn(claim, rendered)

    def test_like_package_names_do_not_identify_test_sources(self):
        src = 'packages/playwright/src/index.ts'
        test = 'packages/playwright/src/__tests__/index.ts'
        for name in (src, test):
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            self.commit(name)
        self.assertFalse(ve.is_reconciliation_test(src))
        self.assertTrue(ve.is_reconciliation_test(test))
        with self.assertRaises(ve.EvidenceValidationError):
            ve.validate_complete(make_impl_receipt(evidence=[make_entry(reused=[src])]), [])
        result = ve.validate_complete(make_impl_receipt(evidence=[make_entry(reused=[test])]), [])
        self.assertEqual(result['proof_tests'], [test])

    def test_empty_reconciliation_retains_flagged_conflicts(self):
        self._start_module(config_text='template = "compound-engineering"\n')
        self.commit('parser.py')
        self.commit('test_parser.py')
        empty = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[])
        self.assertEqual(d.impl_verified(make_impl_receipt(handoff=empty)), 'reconcile')
        flag = dict(decision='parser', evidence='changed', routing='proceeded-and-flagged')
        handoff = dict(empty, settled_decision_conflicts=[flag])
        for attempt in (handoff, handoff, empty):
            with self.assertRaisesRegex(ValueError, 'missing_input'):
                d.impl_verified(make_impl_receipt(handoff=attempt), reconcile=True)
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        success = make_impl_receipt(handoff=empty, evidence=[make_entry(added=['test_parser.py'])])
        self.assertEqual(d.impl_verified(success, reconcile=True), 'impl-verified')
        self.assertEqual(d.load('impl-handoff')['settled_decision_conflicts'], [flag])
        self.assertEqual(d.simplify_route(), 'run')
        self.assertEqual(d.load('simplify-screen')['reason'], 'flagged_conflict')
        d.simplified(dict(status='complete', not_published=True, changed=False, mode_used='single-pass',
                          summary='clean', skills=['compound-engineering 1 (ce-simplify-code)'], blocker=None))
        journal = d._simplify_journal('U1')
        self.assertEqual(journal.count('Settled conflict: proceeded-and-flagged | parser | changed'), 1)

    def test_latest_attempt_survives_manual_reconciliation(self):
        self._start_module(partition=('U1,U3', 'U2'))
        self.commit('parser.py')
        original = make_impl_receipt()
        self.assertEqual(d.impl_verified(original), 'reconcile')
        prior = d.head()
        attempt = make_impl_receipt(evidence=[make_entry('U1', red='missing parser', exception='manual')])
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(attempt, reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        record = d.load('impl-reconcile')
        self.assertEqual(record['prior_head'], prior)
        self.assertEqual(record['prior_receipt'], original)
        self.assertEqual(record['latest_attempt'], attempt)
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(original, reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(d.load('impl-reconcile')['latest_attempt'], attempt)
        self.assertIn('latest_attempt.verification_evidence', d.workflow_stage('impl_reconcile'))

    def test_recovery_path_preflight_uses_driver_classifier(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        self.assertIn('recovery-test-path', d.workflow_stage('impl_reconcile'))
        for path in ('src/parser/tests.rs', 'tests/parser.rs', 'tests/BUILD.bazel'):
            result = subprocess.check_output(['python3', '-B', str(d.HOME / 'scripts/execute_plan.py'),
                                              'recovery-test-path', path], text=True)
            self.assertEqual(result.strip(), 'true' if ve.is_reconciliation_test(path) else 'false')

    def test_early_module_path_collection_retries_gate(self):
        self.check_module_path_collection(1)

    def test_late_module_path_collection_retries_gate(self):
        self.check_module_path_collection(2)

    def check_module_path_collection(self, call):
        self._start_module()
        self.commit('parser.py')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        failure = subprocess.CalledProcessError(128, ['git', 'diff'], output=b'')
        effects = [d.cumulative()] * (call - 1) + [failure]
        with patch.object(d, 'cumulative', side_effect=effects), self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.impl_verified(receipt)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_verified')
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')

    def test_git_inspection_failure_in_dirty_fix_keeps_lock(self):
        self.commit('test_old.py')
        reviewed, _ = self._start_fix()
        receipt = make_fix_receipt(verification_evidence=[make_entry(reused=['test_old.py'])])
        real_run = subprocess.run

        def fail_ls(args, **kwargs):
            if ('ls-tree' in args or 'ls-files' in args) and '--literal-pathspecs' in args and 'test_old.py' in args:
                return subprocess.CompletedProcess(args, 128, stdout=b'')
            return real_run(args, **kwargs)

        with patch.object(subprocess, 'run', fail_ls), self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(reviewed, receipt)
        self.assertTrue(sd.stage_status(d)['fix_recovery']['evidence_only'])

    def test_summary_samples_distinct_claims(self):
        entries = [make_entry(f'U{i}', exception='manual') for i in range(50)]
        record = dict(behavior_change=True, entries=entries + entries)
        summary = ve.format_summary(record)
        self.assertEqual(summary.count('... (50 total)'), 2)
        self.assertNotIn('U49', summary)
        self.assertIn('U49', ve.format_code_review_context(record))

    def test_non_behavioral_claim_needs_both_command_and_rationale(self):
        for mixed in (False, True):
            for missing in (dict(exception=None), dict(commands=[])):
                fields = {'behavior_changed': False, 'exception': 'comment only', **missing}
                entries = [make_entry(**fields)]
                if mixed:
                    entries.append(make_entry(exception='manual'))
                with self.subTest(mixed=mixed, missing=missing), self.assertRaises(ve.EvidenceValidationError):
                    ve.validate_complete(make_impl_receipt(behavior_change=mixed, evidence=entries), ['parser.py'])

    def test_protected_edit_cannot_freeze_recovery(self):
        reviewed, _ = self.start_fix()
        Path('parser.py').write_text('x = 2\n')
        plan = Path(d.load('plan'))
        original = plan.read_bytes()
        plan.write_text('invalid edit')
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.check_fix(reviewed, make_fix_receipt())
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        plan.write_bytes(original)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(Path('parser.py').read_text(), 'x = 2\n')

    def test_nested_manifests_stay_locked(self):
        reviewed, _ = self.start_fix()
        Path('tests').mkdir()
        self.assertTrue(ve.is_reconciliation_test('parser.test.ts'))
        for path in ('tests/package.json', 'tests/pyproject.toml', 'tests/Cargo.toml', 'tests/go.mod',
                     'tests/.gitignore', 'tsconfig.test.json', 'docker-compose.test.yml',
                     'tests/Parser.Tests.csproj', 'tests/Parser.fsproj', 'tests/Parser.vbproj',
                     'tests/Directory.Build.props', 'tests/Directory.Build.targets'):
            Path(path).write_text('original')
            with self.subTest(path=path):
                self.assertFalse(ve.is_reconciliation_test(path))
                with self.assertRaises(ve.EvidenceValidationError):
                    ve.validate_complete(make_impl_receipt(evidence=[make_entry(added=[path])]), [path])
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        Path('tests/Parser.Tests.csproj').write_text('changed')
        with self.assertRaisesRegex(ValueError, 'changed non-test files'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_summary_counts_before_truncation(self):
        paths = ['tests/' * 45 + f'test_{n}.py' for n in range(2)]
        record = dict(behavior_change=True, entries=[make_entry(added=paths, reused=paths)])
        summary = ve.format_summary(record)
        self.assertIn('tests_changed=2', summary)
        self.assertIn('tests_reused=2', summary)

    def test_git_paths_failure_never_authorizes_rework(self):
        reviewed, report, _, evidence = self._backfill()
        failure = subprocess.CalledProcessError(128, ['git', 'diff'], output=b'')
        with patch.object(d, 'cumulative', side_effect=failure), patch.object(d, 'verify') as verify:
            with self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', reviewed, report, evidence)
        verify.assert_not_called()
        status = sd.stage_status(d)
        self.assertEqual(status['active_blocker']['category'], 'environment_unavailable')
        self.assertNotIn('failed_fix_digest', status['active_blocker'])
        self.assertFalse(status['fix_recovery']['rework_eligible'])
        with self.assertRaisesRegex(ValueError, 'failed driver verification'):
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='retry')

    def test_staged_deletion_restored_identically_is_not_a_fix(self):
        reviewed, report = self._start_fix()
        d.git('rm', '-f', 'parser.py')
        Path('parser.py').write_text('x = 1\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        with self.assertRaisesRegex(ValueError, 'candidate diff'):
            d.check_fix(reviewed, receipt)
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('parser.py').write_text('x = 2\n')
        # A restored, edited file still conflicts with the staged deletion until reconciled.
        with self.assertRaisesRegex(ValueError, 'reconcile staged'):
            d.check_fix(reviewed, receipt)
        d.git('restore', '--staged', 'parser.py')
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, receipt)), 'again')

    def test_module_fix_driver_preserves_constraints(self):
        self.check_driver_constraints(False)

    def test_final_fix_driver_preserves_constraints(self):
        self.check_driver_constraints(True)

    def check_driver_constraints(self, final):
        reviewed, report, receipt, evidence = self._backfill(final, broken=True)
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='only adjust parser')
        sd.prepare_stage_resume(d, resume_from='fix', note='leave imports alone')
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, d.check_fix(reviewed, receipt))
        sd.prepare_stage_resume(d, resume_from='fix')
        prompt = d.workflow_stage('fix')
        self.assertIn('only adjust parser', prompt)
        self.assertIn('leave imports alone', prompt)
        self.assertNotIn('rework_by', d.load('stage-resume'))
        self.assertNotIn('authorized corrections', prompt)
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, d.check_fix(reviewed, receipt))
        sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='correct whitespace now')
        self.assertEqual(d.load('stage-resume')['note'], 'correct whitespace now')
        self.assertIn('only adjust parser', d.workflow_stage('fix'))

    def test_ordinary_failure_is_not_locked(self):
        reviewed, report = self.start_fix()
        Path('parser.py').write_text('x = 2  \n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, d.check_fix(reviewed, receipt))
        self.assertEqual(sd.stage_status(d)['fix_recovery'], {'evidence_only': False, 'rework_eligible': False})
        self.assertIn('fix_recovery.evidence_only=false', d.load('stage-blocker')['unblock_condition'])

    def test_blank_fix_outcome_locks_manifest(self):
        reviewed, _ = self.start_fix()
        manifest = Path('requirements-test.txt')
        manifest.write_text('pytest\n')
        entry = make_entry(exception='manual', commands=[('pytest', ' ')])
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[entry]))
        manifest.write_text('pytest>=8\n')
        with self.assertRaisesRegex(ValueError, 'changed non-test files'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_interrupted_decision_blocker_requires_explicit_note(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        receipt = make_impl_receipt(status='blocked', behavior_change=False, blocker={
            'category': 'human_decision_required', 'questions': ['Which parser?'], 'reason': 'need choice',
            'unblock_condition': 'choose', 'retryable': False,
        })
        original = d.store

        def interrupt(key, data):
            if key == 'stage-blocker':
                raise OSError('interrupted')
            original(key, data)

        with patch.object(d, 'store', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
            d.impl_verified(receipt, reconcile=True)
        with self.assertRaises(ValueError):
            d.implementation_route()
        with self.assertRaises(ValueError):
            d.workflow_stage('impl_reconcile')
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            d.impl_verified(make_impl_receipt(), reconcile=True)
        with self.assertRaisesRegex(ValueError, 'decision'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        def fail_resume(key, data):
            if key == 'stage-resume':
                raise OSError('resume interrupted')
            original(key, data)

        with patch.object(d, 'store', fail_resume), self.assertRaisesRegex(OSError, 'resume interrupted'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='use first parser')
        with self.assertRaisesRegex(ValueError, 'decision'):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='use first parser')
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(d.implementation_route(), 'reconcile')
        self.assertIn('use first parser', d.workflow_stage('impl_reconcile'))
        receipt['blocker'].update(category='environment_unavailable', reason='offline', questions=[])
        with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.impl_verified(receipt, reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertIn('use first parser', d.workflow_stage('impl_reconcile'))

        self.commit('test_parser.py')
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, ['check'])):
            with self.assertRaisesRegex(ValueError, 'verification_failed'):
                d.impl_verified(make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])]), reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        prompt = d.workflow_stage('impl_reconcile')
        self.assertIn('use first parser', prompt)
        self.assertIn('Evidence-only recovery', prompt)
        unrelated = d.git('commit-tree', 'HEAD^{tree}', '-m', 'unrelated decision')
        d.store('stage-resume', dict(d.load('stage-resume'), head=unrelated))
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertNotIn('use first parser', d.workflow_stage('impl_reconcile'))

    def test_protected_history_is_not_recoverable_as_test_only(self):
        self._start_module()
        self.commit('parser.py')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        path = Path(d.load('plan')).parent / 'tests/test_parser.py'
        path.parent.mkdir(parents=True)
        self.commit(str(path))
        d.git('revert', '--no-edit', 'HEAD')
        self.commit('test_parser.py')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
        for action in (d.implementation_route, lambda: sd.prepare_stage_resume(d, resume_from='impl_reconcile')):
            with self.assertRaisesRegex(ValueError, 'tests/test_parser.py') as failure:
                action()
            self.assertNotIn('reset', str(failure.exception))
            self.assertIn('resume-stage --from implement', str(failure.exception))
        with self.assertRaisesRegex(ValueError, 'tests/test_parser.py.*protected path'):
            d.impl_verified(make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])]), reconcile=True)

    def test_corrected_evidence_retained_after_driver_failure(self):
        reviewed, report, receipt, evidence = self._backfill(broken=True)
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))
        self.assertEqual(d.load('fix-receipt')['prior_verification_evidence'], receipt['verification_evidence'])
        self.assertIn('prior_verification_evidence', d.workflow_stage('fix'))

    def test_interrupted_blocker_does_not_redispatch(self):
        self._start_module()
        self.commit('parser.py')
        weak = make_impl_receipt()
        self.assertEqual(d.impl_verified(weak), 'reconcile')
        original = d.store

        def interrupt(key, data):
            if key == 'stage-blocker':
                raise OSError('interrupted')
            original(key, data)

        with patch.object(d, 'store', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
            d.impl_verified(weak, reconcile=True)
        with self.assertRaises(ValueError):
            d.implementation_route()
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(d.implementation_route(), 'reconcile')

    def test_mixed_audit_uses_originating_diff(self):
        def claim(name):
            entry = make_entry(name, behavior_changed=False, exception='comments only')
            return ve.validate_complete(make_impl_receipt(behavior_change=False, evidence=[entry]), [name])

        merged = ve.merge_evidence(claim('parser.py'), claim('README.md'))
        lines = ve.format_code_review_context(merged).splitlines()
        self.assertIn('AUDIT_NON_BEHAVIORAL_ENTRY', next(line for line in lines if 'parser.py' in line))
        self.assertNotIn('AUDIT_NON_BEHAVIORAL_ENTRY', next(line for line in lines if 'README.md' in line))

    def test_pending_fix_publication_recognizes_first_journal_temp_and_hardlink(self):
        import os
        reviewed, report, receipt, evidence = self._backfill()
        journal = d.code_journal()
        self.assertFalse(journal.exists())
        # Positive 1: real first-journal interruption right before os.link leaves .execute-plan-code-<id>.tmp.
        with patch('journal_commit.os.link', side_effect=OSError('crash before link')), \
             self.assertRaisesRegex(ValueError, 'crash before link'):
            d.finish('code', reviewed, report, evidence)
        prep = d.load('code-commit')['prepare']
        pending = journal.with_name('.execute-plan-code-' + prep['journal_id'] + '.tmp')
        self.assertTrue(pending.exists() and not journal.exists())
        status = sd.stage_status(d)
        self.assertTrue(status['fix_recovery']['pending_commit_replay'])
        self.assertEqual(status['first_unverified_step'], 'modules.review_code.code_commit')
        # Positive 2: hardlink created before pending.unlink() (st_nlink == 2).
        os.link(pending, journal)
        self.assertEqual(journal.stat().st_nlink, 2)
        status = sd.stage_status(d)
        self.assertTrue(status['fix_recovery']['pending_commit_replay'])
        self.assertEqual(status['first_unverified_step'], 'modules.review_code.code_commit')
        # Negative 1: unrelated extra temp file is rejected.
        stray = journal.with_name('.execute-plan-code-' + ('0' * 32) + '.tmp')
        stray.write_text('stray')
        bad_status = sd.stage_status(d)
        self.assertEqual(bad_status['first_unverified_step'], 'unknown_state')
        self.assertFalse(bad_status['fix_recovery']['pending_commit_replay'])
        stray.unlink()
        # Negative 2: corrupted temp file content (not linked to journal) is rejected.
        journal.unlink()
        saved_entry = pending.read_bytes()
        pending.write_text('WRONG CONTENT')
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        # Restore valid temp file and verify replay commits cleanly and advances to next review round.
        pending.write_bytes(saved_entry)
        self.assertEqual(d.code_route(), 'review')
        self.assertTrue(journal.exists() and not pending.exists())

    def test_replayed_check_fix_preserves_decisions_and_current_proof(self):
        reviewed, report, receipt, _ = self._backfill()
        sd.prepare_stage_resume(d, resume_from='fix', note='keep parser API')
        ev1 = d.check_fix(reviewed, receipt)
        ev2 = d.check_fix(reviewed, receipt)
        self.assertEqual(ev1, ev2)
        fe = d.load('fix-evidence')
        self.assertEqual(fe['instructions'].get('note'), 'keep parser API')
        self.assertEqual(fe['observation_history'], [])
        # Negative: replaying check_fix with invalid receipt preserves decision in blocker and unlinks stale fix-evidence.
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, 'not json')
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertEqual(d.load('stage-blocker')['instructions'].get('note'), 'keep parser API')

    def test_record_stage_blocker_handles_git_outage_across_stages(self):
        self._start_module()
        sd.prepare_stage_resume(d, resume_from='implement', note='keep v1')
        self.assertTrue(d.file_for('stage-resume').exists())
        with patch('stage_blockers.observe_git_state', side_effect=OSError('git offline')):
            rec = sd.record_stage_blocker(d, stage='modules.implement', category='environment_unavailable',
                                          reason='git offline')
        self.assertEqual(rec['category'], 'environment_unavailable')
        self.assertIn('git offline', rec['observed_git']['inspection_error'])
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertTrue(d.file_for('stage-blocker').exists())
        with self.assertRaisesRegex(ValueError, 'invalid blocker category'):
            sd.record_stage_blocker(d, stage='modules.implement', category='bogus', reason='x')

    def test_check_fix_snapshot_io_and_inspection_errors_record_environment_unavailable(self):
        reviewed, _, receipt, _ = self._backfill()
        for exc in (ve.EvidenceInspectionError('cat-file failed'), OSError('disk offline')):
            with self.subTest(exc=type(exc).__name__):
                with patch('stage_gates.check_fix_snapshot', side_effect=exc), self.assertRaises(ValueError):
                    d.check_fix(reviewed, receipt)
                self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
                self.assertFalse(d.file_for('fix-evidence').exists())
        # Negative: genuine snapshot mismatch ValueError remains unknown_state.
        with patch('stage_gates.check_fix_snapshot', side_effect=ValueError('snapshot mismatch')), \
             self.assertRaises(ValueError):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.load('stage-blocker')['category'], 'unknown_state')

    def test_child_run_without_code_commit_accepts_retired_impl_proof(self):
        # End-to-end continue-review / switch-provider child run: impl-handoff + verification without code-commit.
        self._start_module()
        self.commit('parser.py')
        self.commit('test_parser.py')
        orig_receipt = make_impl_receipt(behavior_change=True, evidence=[make_entry('U1', added=['test_parser.py'])])
        self.assertEqual(d.impl_verified(orig_receipt), 'impl-verified')
        self.assertEqual(d.simplify_route(), 'skip')
        self.assertEqual(d.simplify_skip(), 'verified')
        reviewed = d.begin('code')
        report = self.report(findings=['update test'])
        self.assertEqual(d.review_action(reviewed, report), 'fix')
        Path('test_parser.py').write_text('assert 1 == 1\n')
        fix_receipt = make_fix_receipt(behavior_change=False, verification_evidence=[make_entry(
            'U1', behavior_changed=False, exception='test cleanup only', commands=[('pytest -q', 'ok')],
        )])
        ev = d.check_fix(reviewed, fix_receipt)
        self.assertEqual(d.finish('code', reviewed, report, ev), 'again')
        # Simulate linked child run seeded by continue-review / switch-provider (no code-commit file).
        d.file_for('code-commit').unlink()
        self.assertEqual(d.begin('code'), d.head())

    def test_capture_digest_fix_lock_state_and_recapture(self):
        reviewed, _ = self._start_fix()
        with patch.object(d.stg, '_fix_snapshot', side_effect=OSError('offline')), \
             self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(reviewed, make_fix_receipt())
        self.assertIn('capture_digest', d.load('fix-receipt'))
        self.assertNotIn('non_test_snapshot', d.load('fix-receipt'))
        rec = sd.stage_status(d)['fix_recovery']
        self.assertTrue(rec['evidence_only'])
        self.assertTrue(rec.get('capture_pending'))
        self.assertFalse(rec.get('missing_snapshot', False))
        # Removing stage-blocker must NOT allow clear_fix_state to drop a capture_digest lock.
        d.file_for('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'pending evidence-only recovery'):
            d.clear_fix_state()
        # Diverged HEAD without landed fix commit reports evidence_only=True, rework_eligible=False.
        Path('extra.txt').write_text('x\n')
        d.git('add', 'extra.txt')
        d.git('commit', '-qm', 'diverge')
        div_rec = sd.stage_status(d)['fix_recovery']
        self.assertTrue(div_rec['evidence_only'])
        self.assertFalse(div_rec['rework_eligible'])
        self.assertFalse(div_rec.get('pending_commit_replay', False))
        d.git('reset', '--hard', reviewed)
        Path('parser.py').write_text('x = 2\n')
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))
        self.assertNotIn('capture_digest', d.load('fix-receipt'))

    def test_rework_fix_accepts_canonical_targets_and_rejects_cross_scope(self):
        for final, canonical, wrong in (
            (False, 'modules.fix_code', 'final_review.fix_code'),
            (True, 'final_review.fix_code', 'modules.fix_code'),
        ):
            with self.subTest(final=final, canonical=canonical):
                self.setUp()
                reviewed, report, _, evidence = self._backfill(final)
                failing = [dict(paths=['*.py'], run=['false'])]
                import subprocess
                with patch.object(d, 'checks', return_value=failing), self.assertRaises(subprocess.CalledProcessError):
                    d.finish('code', reviewed, report, evidence)
                # Wrong-scope canonical target rejected.
                with self.assertRaises(ValueError):
                    sd.prepare_stage_resume(d, resume_from=wrong, rework_by='alice', note='fix bug')
                # Non-fix target rejected.
                with self.assertRaisesRegex(ValueError, '--rework-fix requires'):
                    sd.prepare_stage_resume(d, resume_from='implement', rework_by='alice', note='fix bug')
                # Canonical target for active scope succeeds!
                res = sd.prepare_stage_resume(d, resume_from=canonical, rework_by='alice', note='fix real regression')
                self.assertEqual(res['resume_from'], canonical)
                self.assertEqual(d.load('stage-resume')['rework_by'], 'alice')
                self.tearDown()
        # CLI invalid flag combinations fail closed.
        self.setUp()
        for argv in (
            ['--rework-fix', '--skip-simplify', '--from', 'fix', '--authorized-by', 'alice', '--note', 'n'],
            ['--authorized-by', 'alice', '--from', 'fix', '--note', 'n'],
        ):
            with self.subTest(argv=argv), self.assertRaises(ValueError):
                sd.resume_stage_cli(d, argv)
        # Unknown flag to impl-verified CLI fails closed.
        import subprocess as _sp
        res = _sp.run([d.sys.executable, d.__file__, 'impl-verified', '--unknown'],
                      capture_output=True, text=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertIn('usage: impl-verified', res.stderr)

    def test_transient_implement_blocker_with_note_blocks_retry_and_merge_base_error(self):
        import subprocess
        ctx = self._start_module()
        # 1 (#1): Resumed implement with human --note hitting a transient error on clean base
        # MUST NOT be marked safe_to_retry and MUST block automatic retry until resume-stage.
        sd.prepare_stage_resume(d, resume_from='implement', note='keep public v1 signature')
        rec = sd.record_stage_blocker(
            d, stage='modules.implement', module=ctx['scope'], base=ctx['base'],
            category='environment_unavailable', reason='rate limit 429', retryable=True,
        )
        self.assertEqual(rec['instructions']['note'], 'keep public v1 signature')
        self.assertFalse(rec['retry_policy']['safe_to_retry'])
        with self.assertRaisesRegex(ValueError, 'resume blocked'):
            sd.check_blocking_before_stage(d, ctx)
        with self.assertRaisesRegex(ValueError, 'resume blocked'):
            d.implementation_route()
        # Even if retry_policy were manually flipped to safe_to_retry=True, instructions still block blind retry.
        d.store('stage-blocker', {**rec, 'retry_policy': {**rec['retry_policy'], 'safe_to_retry': True}})
        with self.assertRaisesRegex(ValueError, 'resume blocked'):
            sd.check_blocking_before_stage(d, ctx)
        # Positive: after resume-stage --from implement, the preserved decision reaches workflow_stage.
        sd.prepare_stage_resume(d, resume_from='implement')
        self.assertIn('keep public v1 signature', d.workflow_stage('implement'))

        # 2 (#4): Non-0/1 git merge-base error in scoped_instructions raises EvidenceInspectionError
        # instead of silently returning {} and dropping the human decision.
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'impl U1')
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.store('stage-blocker', rec)
        orig_run = subprocess.run
        seen = [0]
        def fail_merge_base(cmd, *args, **kwargs):
            if isinstance(cmd, (list, tuple)) and 'merge-base' in cmd:
                seen[0] += 1
                if seen[0] > 1:
                    return subprocess.CompletedProcess(cmd, 128, b'', b'fatal: bad object')
            return orig_run(cmd, *args, **kwargs)
        with patch('stage_blockers.subprocess.run', side_effect=fail_merge_base), \
             self.assertRaises(ve.EvidenceInspectionError):
            sd.prepare_stage_resume(d, resume_from='implement')
        # Blocker and its recorded human decision survive intact!
        self.assertEqual(d.load('stage-blocker')['instructions']['note'], 'keep public v1 signature')
        self.assertFalse(d.file_for('stage-resume').exists())

    def test_capture_and_run_check_fix_io_errors_record_blocker_and_clean_fix_evidence(self):
        import subprocess
        # 1 (#2): EvidenceInspectionError inside _capture_completed_fix records environment_unavailable
        # and unlinks stale fix-evidence while preserving scoped instructions on stage-blocker.
        reviewed, _ = self._start_fix()
        sd.prepare_stage_resume(d, resume_from='fix', note='keep parser API')
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('from parser import x\nassert x == 2\n')
        good = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py'])])
        d.check_fix(reviewed, good)
        self.assertTrue(d.file_for('fix-evidence').exists())
        bad = make_fix_receipt(verification_evidence=[])
        with patch.object(d.stg, '_fix_snapshot', side_effect=ve.EvidenceInspectionError('stat timeout')), \
             self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(reviewed, bad)
        self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
        self.assertEqual(d.load('stage-blocker')['instructions']['note'], 'keep parser API')
        self.assertFalse(d.file_for('fix-evidence').exists())

        # 2 (#11): worktree_digest OSError after validate_complete freezes completed fix, records blocker,
        # and unlinks stale fix-evidence.
        self.tearDown()
        self.setUp()
        reviewed, _ = self._start_fix()
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('from parser import x\nassert x == 2\n')
        good = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py'])])
        d.check_fix(reviewed, good)
        self.assertTrue(d.file_for('fix-evidence').exists())
        with patch('stage_gates.sb.worktree_digest', side_effect=OSError('disk busy')), \
             self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(reviewed, good)
        self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))
        self.assertFalse(d.file_for('fix-evidence').exists())

        # 3 (#11 + bonus): Locked verification_failed probe handles worktree_digest OSError,
        # prepare_fix_candidate error (unlinking stale fix-evidence), and verify_candidate OSError/signal.
        self.tearDown()
        self.setUp()
        reviewed, _, _, _ = self._backfill()
        probe_receipt = make_fix_receipt(complete=False, behavior_change=False, blocker=dict(
            category='verification_failed', reason='exposed bug', questions=[], retryable=False, unblock_condition=None))
        with patch('stage_gates.sb.worktree_digest', side_effect=OSError('git busy')), \
             self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(reviewed, probe_receipt)
        self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
        self.assertFalse(d.file_for('fix-evidence').exists())
        sd.prepare_stage_resume(d, resume_from='fix')
        d.store('fix-evidence', {'scope': 'U1', 'base': d.load('scope')['base'], 'sha': reviewed,
                                 'worktree_digest': sd.worktree_digest(d), 'evidence_only_recovery': True})
        with patch.object(d.stg, 'prepare_fix_candidate', side_effect=ValueError('candidate failed')), \
             self.assertRaisesRegex(ValueError, 'candidate failed'):
            d.check_fix(reviewed, probe_receipt)
        self.assertFalse(d.file_for('fix-evidence').exists())
        for err in (OSError('runner missing'), subprocess.CalledProcessError(-9, ['pytest'])):
            with self.subTest(err=type(err).__name__):
                sd.prepare_stage_resume(d, resume_from='fix')
                with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=['true'])]), \
                     patch.object(d, 'verify', side_effect=err), \
                     self.assertRaisesRegex(ValueError, 'fix blocked'):
                    d.check_fix(reviewed, probe_receipt)
                self.assertFalse(sd.stage_status(d)['fix_recovery']['rework_eligible'])
                self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')

    def test_locked_fix_prompt_guidance_and_fail_closed_dispatch_guards(self):
        reviewed, _ = self._start_fix()
        Path('parser.py').write_text('x = 2\n')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        # Negative (#7): locked dirty fix with active human_decision_required blocker preserves diagnostics= and questions=.
        import run_watch as rw
        sd.record_stage_blocker(
            d, stage='modules.review_code.fix_code', module='U1', base=d.load('scope')['base'],
            category='human_decision_required', reason='clarify edge case',
            questions=['Keep legacy fallback?'], evidence_only_recovery=True,
        )
        with self.assertRaises(ValueError) as wf_ctx:
            d.workflow_stage('fix')
        self.assertIn('diagnostics=', str(wf_ctx.exception))
        self.assertIn('questions=', str(wf_ctx.exception))
        self.assertTrue(rw.stage_blocker_applies(
            'modules.fix_method', str(wf_ctx.exception), d.load('stage-blocker'), current_scope='U1',
        ))
        with self.assertRaises(ValueError) as cf_ctx:
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(
                'U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')],
            )]))
        self.assertIn('diagnostics=', str(cf_ctx.exception))
        self.assertIn('questions=', str(cf_ctx.exception))
        self.assertTrue(rw.stage_blocker_applies(
            'modules.fix_verified', str(cf_ctx.exception), d.load('stage-blocker'), current_scope='U1',
        ))
        # Negative (#7 fallback): locked dirty fix without any active stage-blocker or stage-resume still fails closed.
        d.file_for('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'pending evidence-only recovery'):
            d.workflow_stage('fix')
        # Positive (#3, #7): valid locked fix prompt omits impl_reconcile commit/delete guidance,
        # resolves driver/artifact paths without literal $INPUTS_HOME/$ARTIFACTS_DIR, and executes with INPUTS_HOME unset.
        sd.prepare_stage_resume(d, resume_from='fix')
        prompt = d.workflow_stage('fix')
        self.assertNotIn('Every appended commit', prompt)
        self.assertNotIn('pair it with a replacement test', prompt)
        self.assertNotIn('$INPUTS_HOME', prompt)
        self.assertNotIn('$ARTIFACTS_DIR', prompt)
        self.assertIn(str((d.HOME / 'scripts' / 'execute_plan.py').resolve()), prompt)
        self.assertIn('recovery-test-path', prompt)
        self.assertIn('verification_failed', prompt)
        self.assertIn('complete=false', prompt.lower())

    def test_ordinary_resume_during_interrupted_rework_reports_rework_retry(self):
        import subprocess
        reviewed, report, _, evidence = self._backfill()
        with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=['false'])]), \
             self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        original = d.store
        def interrupt(key, data):
            original(key, data)
            if key == 'fix-receipt':
                raise OSError('interrupted after unlock')
        with patch.object(d, 'store', side_effect=interrupt), self.assertRaises(OSError):
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='alice', note='fix bug')
        self.assertTrue(sd.stage_status(d)['fix_recovery'].get('interrupted_rework'))
        # Negative (#5): ordinary resume-stage --from fix reports interrupted rework retry guidance, NOT missing snapshot.
        with self.assertRaisesRegex(ValueError, 'interrupted.*--rework-fix'):
            sd.prepare_stage_resume(d, resume_from='fix')
        # Positive: retrying --rework-fix with original authorization and note succeeds.
        sd.prepare_stage_resume(d, resume_from='fix', rework_by='alice', note='fix bug')
        self.assertEqual(d.load('stage-resume')['rework_by'], 'alice')

    def test_fix_evidence_decision_survives_outages_and_dirty_check_fallback(self):
        import subprocess
        reviewed, _ = self._start_fix()
        # 1 (#2): Decision living solely in fix-evidence survives:
        # (a) worktree_digest OSError inside fix_instructions/record_stage_blocker,
        # (b) observe_git_state OSError during rejected check_fix, and
        # (c) worktree edit before a rejected check_fix.
        sd.prepare_stage_resume(d, resume_from='fix', note='keep public v1 contract')
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 2\n')
        good_receipt = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')],
        )])
        d.check_fix(reviewed, good_receipt)
        self.assertFalse(d.file_for('stage-resume').exists())
        saved_fe = d.load('fix-evidence')
        self.assertEqual(saved_fe['instructions'], {'note': 'keep public v1 contract'})

        # (a) worktree_digest OSError must not crash record_stage_blocker and must preserve decision.
        with patch('stage_blockers.worktree_digest', side_effect=OSError('disk full')):
            rec_a = sd.record_stage_blocker(
                d, stage='modules.review_code.fix_code', module='U1', base=d.load('scope')['base'],
                category='environment_unavailable', reason='transient outage', retryable=True,
            )
        self.assertEqual(rec_a['instructions']['note'], 'keep public v1 contract')
        self.assertFalse(rec_a['retry_policy']['safe_to_retry'])
        d.file_for('stage-blocker').unlink()

        # (b) observe_git_state OSError during rejected check_fix must preserve decision in stage-blocker before unlinking fix-evidence.
        d.store('fix-evidence', saved_fe)
        with patch('stage_blockers.observe_git_state', side_effect=OSError('git lock')):
            with self.assertRaisesRegex(ValueError, 'fix blocked'):
                d.check_fix(reviewed, 'not json')
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertEqual(d.load('stage-blocker')['instructions']['note'], 'keep public v1 contract')
        d.file_for('stage-blocker').unlink()

        # (c) worktree edit before rejected check_fix must still preserve decision in stage-blocker.
        d.store('fix-evidence', saved_fe)
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'fix blocked'):
            d.check_fix(reviewed, 'not json')
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertEqual(d.load('stage-blocker')['instructions']['note'], 'keep public v1 contract')
        d.file_for('stage-blocker').unlink()

        # 2 (#10): Repeated d.dirty() failure on an unlocked complete=True fix uses --no-optional-locks fallback:
        # (a) dirty non-protected tree persists capture_digest so resume-stage --from fix works once Git recovers;
        err = subprocess.CalledProcessError(128, ['git', 'diff'])
        with patch.object(d, 'dirty', side_effect=err), self.assertRaisesRegex(ValueError, 'cannot inspect fix paths'):
            d.check_fix(reviewed, good_receipt)
        lock = sd.fix_lock_state(d, d.load('fix-receipt'))
        self.assertTrue(lock['capture_pending'])
        self.assertFalse(lock['missing_snapshot'])
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('non_test_snapshot', d.load('fix-receipt'))

        # (b) clean unlocked tree on repeated d.dirty() failure does NOT lock fix-receipt;
        d.git('checkout', '--', 'parser.py')
        Path('test_parser.py').unlink()
        d.file_for('stage-resume').unlink(missing_ok=True)
        d.file_for('stage-blocker').unlink(missing_ok=True)
        fr = d.load('fix-receipt')
        fr.pop('non_test_snapshot', None)
        fr.pop('capture_digest', None)
        d.store('fix-receipt', fr)
        with patch.object(d, 'dirty', side_effect=err), self.assertRaisesRegex(ValueError, 'cannot inspect fix paths'):
            d.check_fix(reviewed, good_receipt)
        self.assertFalse(d.load('stage-blocker').get('evidence_only_recovery'))
        self.assertFalse(sd.fix_lock_state(d, d.load('fix-receipt'))['locked'])

        # (c) dirty protected path on repeated d.dirty() failure rejects as verification_failed without locking.
        d.file_for('stage-blocker').unlink(missing_ok=True)
        plan_path = Path(d.load('plan'))
        orig_plan = plan_path.read_text()
        try:
            plan_path.write_text(orig_plan + '\n<!-- tampered -->\n')
            with patch.object(d, 'dirty', side_effect=err), \
                 self.assertRaisesRegex(ValueError, 'restore protected paths'):
                d.check_fix(reviewed, good_receipt)
            self.assertEqual(d.load('stage-blocker')['category'], 'verification_failed')
            self.assertFalse(d.load('stage-blocker').get('evidence_only_recovery'))
        finally:
            plan_path.write_text(orig_plan)

    def test_r57_fix_decision_journal_fallback_prepare_receipt_and_status_branches(self):
        import subprocess
        # 1 (#3): On round 2 of modules.fix_code (committed driver journal in base..HEAD),
        # repeated d.dirty() failure MUST NOT misclassify committed journal as protected violation
        # and MUST persist capture_digest + evidence_only_recovery=True.
        reviewed, report = self._start_fix()
        Path('parser.py').write_text('x = 2\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 2\n')
        r1 = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')],
        )])
        ev1 = d.check_fix(reviewed, r1)
        d.finish('code', reviewed, report, ev1)
        # Enter round 2 with committed code-review journal in base..HEAD!
        reviewed2 = d.begin('code')
        report2 = self.report(findings=['fix round 2'])
        d.review_action(reviewed2, report2)
        Path('parser.py').write_text('x = 3\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 3\n')
        r2 = make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')],
        )])
        err = subprocess.CalledProcessError(128, ['git', 'diff'])
        with patch.object(d, 'dirty', side_effect=err), self.assertRaisesRegex(ValueError, 'cannot inspect fix paths'):
            d.check_fix(reviewed2, r2)
        self.assertEqual(d.load('stage-blocker')['category'], 'environment_unavailable')
        self.assertTrue(d.load('stage-blocker').get('evidence_only_recovery'))
        self.assertTrue(sd.fix_lock_state(d, d.load('fix-receipt'))['capture_pending'])

        # 2 (#4): Locked fix with decision solely in fix-evidence returning complete=False + verification_failed
        # preserves human decision on BOTH failing verify_candidate (with edited worktree) AND passing verify_candidate!
        sd.prepare_stage_resume(d, resume_from='fix', note='keep round2 API')
        d.check_fix(reviewed2, r2)
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertEqual(d.load('fix-evidence')['instructions'], {'note': 'keep round2 API'})
        # Add a new recovery test that changes worktree_digest and fails driver verify -> preserves decision!
        Path('test_probe_fail.py').write_text('assert False\n')
        probe_fail = make_fix_receipt(
            complete=False, behavior_change=False, evidence='', verification_evidence=[],
            blocker=dict(category='verification_failed', reason='probe failed', questions=[],
                         retryable=False, unblock_condition=None),
        )
        with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=[d.sys.executable, 'test_probe_fail.py'])]), \
             self.assertRaisesRegex(ValueError, 'fix blocked'):
            d.check_fix(reviewed2, probe_fail)
        self.assertEqual(d.load('fix-evidence')['instructions'], {'note': 'keep round2 API'})
        self.assertEqual(d.load('stage-blocker')['instructions']['note'], 'keep round2 API')
        # Now with passing verify_candidate -> stage-blocker STILL preserves decision before fix-evidence unlinks!
        Path('test_probe_fail.py').unlink()
        d.file_for('stage-blocker').unlink()
        with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=['true'])]), \
             self.assertRaisesRegex(ValueError, 'fix blocked'):
            d.check_fix(reviewed2, probe_fail)
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertEqual(d.load('stage-blocker')['instructions']['note'], 'keep round2 API')
        d.file_for('stage-blocker').unlink()

        # 3 (#6): prepare_fix_candidate changes != actual preserves raw_receipt (and promotes receipt questions).
        d.git('checkout', '--', 'parser.py', 'test_parser.py')
        fr = d.load('fix-receipt')
        fr.pop('non_test_snapshot', None)
        d.store('fix-receipt', fr)
        Path('parser.py').write_text('x = 4\n')
        q_receipt = make_fix_receipt(
            complete=True, evidence='done',
            verification_evidence=[make_entry('U1', added=['test_parser.py'], commands=[('true', 'ok')])],
        )
        orig_gp = d.git_paths
        with patch.object(d, 'git_paths', side_effect=lambda *a: set() if len(a) >= 2 and a[-2] == 'HEAD' else orig_gp(*a)), \
             self.assertRaisesRegex(ValueError, 'candidate diff'):
            d.check_fix(reviewed2, q_receipt)
        self.assertEqual(d.load('stage-blocker')['raw_receipt'], q_receipt)

        # 4 (#9): stage_status fix_recovery for diverged HEAD (pending_commit_replay=False) and unlinked fix-receipt (missing_snapshot=True).
        d.file_for('stage-blocker').unlink()
        with self.assertRaises(ValueError):
            d.check_fix(reviewed2, make_fix_receipt())  # locks non_test_snapshot
        Path('other.py').write_text('z = 1\n')
        d.git('add', 'other.py')
        d.git('commit', '-qm', 'diverge head')
        st_div = sd.stage_status(d)['fix_recovery']
        self.assertTrue(st_div['evidence_only'])
        self.assertFalse(st_div['pending_commit_replay'])
        # Unexpected missing fix-receipt fails closed on resume-stage --from fix (unknown_state when HEAD also diverged,
        # and missing fix-receipt error when HEAD matches verified reviewed2).
        d.file_for('fix-receipt').unlink()
        with self.assertRaisesRegex(ValueError, 'unknown_state'):
            sd.prepare_stage_resume(d, resume_from='fix')
        d.git('reset', '--hard', '-q', reviewed2)
        with self.assertRaisesRegex(ValueError, 'fix'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_reconcile_abandon_inherits_no_note_and_supplemental_note(self):
        # (#9): no-note decision inheritance and supplemental_note propagation across reconcile abandon.
        self._start_module()
        sd.prepare_stage_resume(d, resume_from='implement', note='keep base contract')
        self.commit('parser.py')
        sd.prepare_stage_resume(d, resume_from='implement', note='keep secondary constraint')
        self.assertEqual(d.impl_verified(make_impl_receipt(behavior_change=True, evidence=[])), 'reconcile')
        self.assertIn('keep base contract', d.load('impl-reconcile')['instructions'])
        self.assertIn('keep secondary constraint', d.load('impl-reconcile')['instructions'])
        sd.prepare_stage_resume(d, resume_from='implement')
        res = d.load('stage-resume')
        self.assertIn('keep base contract', res['note'])
        self.assertIn('keep secondary constraint', res['note'])
