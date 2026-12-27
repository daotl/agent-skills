"""Recovery invariants shared across implementation, fixing and re-entry."""
from pathlib import Path
from unittest.mock import patch

from verification_fixture import (
    VerificationEvidenceBase, d, make_entry, make_fix_receipt, make_impl_receipt, sd, ve,
)


class RecoveryContractTest(VerificationEvidenceBase):
    def test_ambiguous_paths_neither_prove_behavior_nor_authorize_writes(self):
        # An ancestor or a test-like token alone is not an executable test convention.
        paths = ('tests/helpers.py', 'tests/random.data', 'test_set.unknown', 'src/tests/catalog.ts',
                 'packages/tests/src/lib.py', 'lib/test_engine.ts', 'test/fixtures/input.bin',
                 '_parser_test.go', '_test.go', 'src/bin/tests/main.rs', 'packages/core/src/bin/tests/main.rs')
        for name in paths:
            with self.subTest(name=name):
                Path(name).parent.mkdir(parents=True, exist_ok=True)
                Path(name).write_text('ordinary product data\n')
                self.assertTrue(ve.diff_has_code([name]))
                self.assertFalse(ve.is_reconciliation_test(name))
                with self.assertRaises(ve.EvidenceValidationError):
                    ve.validate_complete(make_impl_receipt(evidence=[make_entry(added=[name])]), [name])

    def test_candidate_is_not_a_proof_or_permission(self):
        name = 'test_work.py'
        self.assertTrue(ve.is_test_like_path(name))
        Path(name).write_text('assert True\n')
        receipt = make_impl_receipt(evidence=[make_entry(reused=[name])])
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'Git-tracked'):
            ve.validate_complete(receipt, [])
        d.git('add', name)
        d.git('commit', '-qm', 'existing test')
        self.assertEqual(ve.validate_complete(receipt, [])['proof_tests'], [name])
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'protected'):
            ve.validate_complete(receipt, [], protected_fn=lambda p: p == name)

    def test_fix_addition_requires_a_matching_claim(self):
        reviewed, report = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('test_parser.py').write_text('assert True\n')
        exempt = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        with self.assertRaisesRegex(ValueError, 'tests_added_or_changed'):
            d.check_fix(reviewed, exempt)
        self.assertEqual(d.head(), reviewed)
        sd.prepare_stage_resume(d, resume_from='fix')
        complete = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py'])])
        result = d.check_fix(reviewed, complete)
        self.assertEqual(d.finish('code', reviewed, report, result), 'again')

    def test_appended_test_requires_a_matching_claim(self):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        prior = d.head()
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'test')
        with self.assertRaisesRegex(ValueError, 'tests_added_or_changed'):
            d.impl_verified(make_impl_receipt(evidence=[make_entry(exception='manual')]), reconcile=True)
        self.assertEqual(d.load('impl-reconcile')['prior_head'], prior)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        complete = make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])])
        self.assertEqual(d.impl_verified(complete, reconcile=True), 'impl-verified')

    def test_interrupted_implementation_replays_before_verification(self):
        self.check_interrupted_gate(False, 'verification')

    def test_interrupted_implementation_replays_after_verification(self):
        self.check_interrupted_gate(False, 'implemented')

    def test_interrupted_reconciliation_replays_before_verification(self):
        self.check_interrupted_gate(True, 'verification')

    def check_interrupted_gate(self, reconcile, cut):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        if reconcile:
            self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        store = d.store

        def interrupt(key, value):
            if key == cut:
                raise OSError('interrupted')
            store(key, value)

        with patch.object(d, 'store', interrupt), self.assertRaisesRegex(OSError, 'interrupted'):
            d.impl_verified(receipt, reconcile=reconcile)
        gate = 'modules.impl_reconcile_verified' if reconcile else 'modules.impl_verified'
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], gate)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_locked_fix_cannot_retype_an_existing_test(self):
        path = Path('test_parser.py')
        path.symlink_to('parser.py')
        d.git('add', str(path))
        d.git('commit', '-qm', 'symlink baseline')
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        path.unlink()
        path.write_text('assert True\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=[str(path)])])
        with self.assertRaisesRegex(ValueError, 'evidence-only recovery'):
            d.check_fix(reviewed, receipt)
        self.assertFalse(d.file_for('fix-evidence').exists())

    def test_restored_test_belongs_to_recovery_not_the_net_diff(self):
        self.check_restoration('assert True\n', passes=True)

    def test_restored_test_failure_blocks_publication(self):
        self.check_restoration('raise SystemExit(1)\n', passes=False)

    def check_restoration(self, contents, *, passes):
        path = 'test_parser.py'
        Path(path).write_text(contents)
        d.git('add', path)
        d.git('commit', '-qm', 'baseline test')
        # The configured runner succeeds on deletion and checks the test when it exists again.
        config = '''[[verify]]
paths = ["test_parser.py"]
run = ["python3", "-B", "-c", "from pathlib import Path; p=Path('test_parser.py'); p.exists() and exec(p.read_text())"]
'''
        ctx = self._start_module(config_text=config)
        d.git('rm', path)
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implementation')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        d.git('restore', '--source', ctx['base'], '--staged', '--worktree', '--', path)
        d.git('commit', '-qm', 'restore test')
        self.assertNotIn(path, d.cumulative())
        receipt = make_impl_receipt(evidence=[make_entry(added=[path])])
        if passes:
            self.assertEqual(d.impl_verified(receipt, reconcile=True), 'impl-verified')
            self.assertEqual(d.load('verification')['evidence']['proof_tests'], [path])
            self.assertIn('test_parser.py', ' '.join(d.load('verification')['driver']))
        else:
            with self.assertRaisesRegex(ValueError, 'verification_failed'):
                d.impl_verified(receipt, reconcile=True)
            self.assertFalse(d.file_for('impl-verified').exists())

    def test_pending_input_survives_explicit_resume_and_crash(self):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implementation')
        sd.prepare_stage_resume(d, resume_from='implement')
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        with patch.object(d, 'verify', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            d.impl_verified(receipt)
        with self.assertRaisesRegex(ValueError, 'pending'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, 'pending receipt'):
            d.impl_verified({**receipt, 'verification': 'replacement'})
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)
        self.assertEqual(sd.prepare_stage_resume(d, resume_from='impl_verified')['status'], 'impl_verified')

    def test_module_post_backfill_checkpoint_loss(self):
        self.check_post_backfill_loss(False)

    def test_final_post_backfill_checkpoint_loss(self):
        self.check_post_backfill_loss(True)

    def check_post_backfill_loss(self, final):
        reviewed, report, receipt, evidence = self._backfill(final)
        saved = d.load('fix-receipt')
        verified = d.load('fix-evidence')
        d.file_for('fix-receipt').unlink()
        with self.assertRaisesRegex(ValueError, 'fix.receipt'):
            d.finish('code', reviewed, report, evidence)
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'fix.receipt'):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.load('fix-evidence'), verified)
        d.store('fix-receipt', {k: v for k, v in saved.items() if k != 'non_test_snapshot'})
        with self.assertRaisesRegex(ValueError, 'snapshot'):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.head(), reviewed)

    def test_deletion_cannot_be_exempted(self):
        receipt = make_impl_receipt(evidence=[make_entry(exception='manual')])
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        Path('old_test.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'old_test.py')
        d.git('commit', '-qm', 'implement')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        d.git('rm', 'old_test.py')
        d.git('commit', '-qm', 'remove test')
        with self.assertRaisesRegex(ValueError, 'old_test.py'):
            d.impl_verified(receipt, reconcile=True)
        self.assertFalse(d.file_for('impl-verified').exists())

    def test_recovery_deletion_selects_checks_but_is_not_surviving_proof(self):
        self.check_replacement(failing=True)

    def test_inspection_history_uses_real_prior_tree(self):
        self.check_replacement(failing=False)

    def check_replacement(self, failing):
        config = '''[[verify]]
paths = ["old_test.py"]
run = ["python3", "-B", "old_test.py"]
'''
        self._start_module(config_text=config if failing else None)
        Path('parser.py').write_text('answer = 42\n')
        Path('old_test.py').write_text('assert True\n')
        d.git('add', 'parser.py', 'old_test.py')
        d.git('commit', '-qm', 'implementation')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        d.git('rm', 'old_test.py')
        Path('new_test.py').write_text('assert True\n')
        d.git('add', 'new_test.py')
        d.git('commit', '-qm', 'replace test')
        def receipt(inspected):
            return make_impl_receipt(evidence=[make_entry(added=['new_test.py', 'old_test.py'], inspected=[inspected])])

        if failing:
            with self.assertRaisesRegex(ValueError, 'verification_failed.*old_test.py'):
                d.impl_verified(receipt('old_test.py'), reconcile=True)
            self.assertFalse(d.file_for('impl-verified').exists())
            return
        deleted_only = make_impl_receipt(evidence=[make_entry(added=['old_test.py'])])
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'requires surviving'):
            ve.validate_complete(deleted_only, [], head=d.head(), recovery_deletions={'old_test.py'})
        with self.assertRaisesRegex(ValueError, 'invented_test.py.*does not exist'):
            d.impl_verified(receipt('invented_test.py'), reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        self.assertEqual(d.impl_verified(receipt('old_test.py'), reconcile=True), 'impl-verified')
        self.assertEqual(d.load('verification')['evidence']['proof_tests'], ['new_test.py'])

    def test_merge_resolution_cannot_introduce_production_edits(self):
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implementation')
        prior = d.head()
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        parents = []
        for test in ('test_a.py', 'test_b.py'):
            Path(test).write_text('assert True\n')
            d.git('add', test)
            parents.append(d.git('commit-tree', d.git('write-tree'), '-p', prior, '-m', test))
            d.git('restore', '--staged', test)
        Path('parser.py').write_text('x = 2\n')
        d.git('add', 'parser.py', 'test_a.py', 'test_b.py')
        merge = d.git('commit-tree', d.git('write-tree'), '-p', parents[0], '-p', parents[1], '-m', 'resolve')
        d.git('update-ref', 'HEAD', merge, prior)
        with self.assertRaisesRegex(ValueError, 'parser.py.*unrecognized test'):
            d.impl_verified(make_impl_receipt(), reconcile=True)
        self.assertEqual(d.load('impl-reconcile')['prior_head'], prior)
        self.assertFalse(d.file_for('impl-verified').exists())

    def test_signal_check_module(self):
        self.check_signal(False)

    def test_signal_check_final(self):
        self.check_signal(True)

    def check_signal(self, final):
        import subprocess
        reviewed, report, _, evidence = self._backfill(final)
        error = subprocess.CalledProcessError(-15, ['pytest'])
        with patch.object(d, 'verify', side_effect=error), self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        status = sd.stage_status(d)
        self.assertEqual(status['active_blocker']['category'], 'environment_unavailable')
        self.assertEqual(status['active_blocker']['process']['exit_code'], -15)
        self.assertNotIn('failed_fix_digest', status['active_blocker'])
        self.assertFalse(status['fix_recovery']['rework_eligible'])
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))

    def test_git_outage_preserves_dirty_base_audit(self):
        self.check_dirty_base_audit(reset=False)

    def test_git_outage_discards_clean_reset_audit(self):
        self.check_dirty_base_audit(reset=True)

    def check_dirty_base_audit(self, reset):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        flag = dict(decision='parser choice', evidence='changed', routing='proceeded-and-flagged')
        handoff = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[flag])
        blocked = make_impl_receipt(status='blocked', handoff=handoff, evidence=[make_entry(red='red parser')],
                                    blocker=dict(category='missing_input', reason='fixture', questions=[],
                                                 retryable=False, unblock_condition=None))
        with patch('stage_blockers.observe_git_state', side_effect=OSError('offline')), self.assertRaises(ValueError):
            d.impl_verified(blocked)
        if reset:
            Path('parser.py').unlink()
        sd.prepare_stage_resume(d, resume_from='implement')
        prompt = d.workflow_stage('implement')
        for fact in ('red parser', 'parser choice'):
            self.assertEqual(fact in prompt, not reset)

    def test_blocked_observations_are_history_not_replay(self):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        blocked = make_impl_receipt(status='blocked', evidence=[make_entry(red='missing API')], blocker=dict(
            category='missing_input', reason='need fixture', questions=[], retryable=False, unblock_condition=None))
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(blocked, reconcile=True)
        sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        rec = d.load('impl-reconcile')
        self.assertEqual(rec['latest_attempt'], blocked)
        self.assertNotIn('pending_receipt', rec)
        self.assertEqual(d.implementation_route(), 'reconcile')

    def test_lock_lifecycle_module(self):
        self.check_lock_lifecycle(False)

    def test_lock_lifecycle_final(self):
        self.check_lock_lifecycle(True)

    def check_lock_lifecycle(self, final):
        reviewed, _ = self._start_fix(final)
        for bad in ({'complete': True}, make_fix_receipt(evidence='  '), 'unstructured reply'):
            with self.assertRaises(ValueError):
                d.check_fix(reviewed, bad)
            self.assertTrue(d.load('stage-blocker').get('evidence_only_recovery'))
            with self.assertRaisesRegex(ValueError, 'working tree must be clean|evidence-only'):
                sd.prepare_stage_resume(d, resume_from='review')
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_lost_pending_bindings_do_not_report_ready(self):
        ctx = self._start_module()
        d.store('impl-handoff', dict(scope=ctx['scope'], base=ctx['base'], impl_head=d.head()))
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        with self.assertRaisesRegex(ValueError, r'unknown_state: restore the implementation checkpoint'):
            sd.prepare_stage_resume(d)
        self.assertFalse(d.file_for('stage-resume').exists())

    def test_configured_checks_do_not_export_git_index_file_or_mutate_live_index(self):
        import subprocess
        import sys
        import tempfile
        import git_scene as gs
        reviewed, report, _, evidence = self._backfill()
        index = gs.index_entries_digest()
        with tempfile.TemporaryDirectory() as other:
            subprocess.run(['git', 'init', '-q', other], check=True)
            commands = [
                [sys.executable, '-c',
                 'import hashlib, os, subprocess, sys; '
                 'assert "GIT_INDEX_FILE" not in os.environ; '
                 'live = hashlib.sha256(subprocess.check_output(["git", "--no-optional-locks", "ls-files", "--stage", "-z"])).hexdigest(); '
                 'assert live == sys.argv[2], f"live index mutated pre-verify: {live} != {sys.argv[2]}"; '
                 'subprocess.run(["git", "-C", sys.argv[1], "config", "user.name", "t"], check=True); '
                 'subprocess.run(["git", "-C", sys.argv[1], "config", "user.email", "t@e"], check=True); '
                 'open(os.path.join(sys.argv[1], "x.txt"), "w").write("1\\n"); '
                 'subprocess.run(["git", "-C", sys.argv[1], "add", "x.txt"], check=True); '
                 'subprocess.run(["git", "-C", sys.argv[1], "commit", "-qm", "ok"], check=True)',
                 other, index],
            ]
            rules = [dict(paths=['test_parser.py'], run=cmd) for cmd in commands]
            with patch.object(d, 'checks', return_value=rules):
                self.assertEqual(d.finish('code', reviewed, report, evidence), 'again')
            self.assertEqual((Path(other) / 'x.txt').read_text(), '1\n')
            self.assertEqual(
                subprocess.check_output(['git', '-C', other, 'rev-list', '--count', 'HEAD'], text=True).strip(),
                '1',
            )
            self.assertEqual(d.git('ls-files', 'test_parser.py'), 'test_parser.py')
            self.assertNotEqual(gs.index_entries_digest(), index)
            # Clean review with reused=False also verifies without leaking GIT_INDEX_FILE.
            clean_head = d.begin('code')
            d.file_for('verified').unlink(missing_ok=True)
            sentinel = Path(other) / 'clean_probe.txt'
            clean_probe = [
                sys.executable, '-c',
                'import os, sys; assert "GIT_INDEX_FILE" not in os.environ; open(sys.argv[1], "w").write("ran")',
                str(sentinel),
            ]
            with patch.object(d, 'checks', return_value=[dict(paths=['*.py'], run=clean_probe)]):
                self.assertEqual(d.finish('code', clean_head, self.report(), None), 'clean')
            self.assertEqual(sentinel.read_text(), 'ran')

    def test_first_candidate_failure_freezes_module(self):
        self.check_first_candidate_failure(False)

    def test_first_candidate_failure_freezes_final(self):
        self.check_first_candidate_failure(True)

    def test_inspection_retry_module(self):
        self.check_inspection_retry(False)

    def test_inspection_retry_final(self):
        self.check_inspection_retry(True)

    def check_inspection_retry(self, final):
        reviewed, _ = self._start_fix(final)
        d.git('restore', 'parser.py')
        plan = Path(d.load('plan'))
        original = plan.read_bytes()
        for case in ('empty', 'protected', 'valid'):
            if case == 'protected':
                plan.write_text('restore')
            if case == 'valid':
                Path('parser.py').write_text('x = 2\n')
            dirty = d.dirty
            failures = [OSError('temporary')]

            def inspect():
                if failures:
                    raise failures.pop()
                return dirty()

            with patch.object(d, 'dirty', inspect), self.assertRaises(ValueError):
                d.check_fix(reviewed, make_fix_receipt())
            self.assertEqual('non_test_snapshot' in d.load('fix-receipt'), case == 'valid')
            plan.write_bytes(original)
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_snapshot_read_failure_recovers_only_unchanged_candidate(self):
        reviewed, _ = self._start_fix()
        with patch.object(d.stg, '_fix_snapshot', side_effect=OSError('offline')), self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt())
        Path('parser.py').write_text('new work')
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='fix')
        Path('parser.py').write_text('x = 2\n')
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertIn('Evidence-only recovery', d.workflow_stage('fix'))

    def test_invalid_journal_does_not_stage_fix(self):
        import review_commits
        reviewed, report, _, evidence = self._backfill()
        before = sd.worktree_digest(d)
        with patch.object(review_commits, 'check_git_blob', side_effect=ValueError('invalid journal')), self.assertRaises(ValueError):
            d.finish('code', reviewed, report, evidence)
        self.assertEqual(sd.worktree_digest(d), before)
        self.assertEqual(d.finish('code', reviewed, report, evidence), 'again')

    def test_unavailable_fix_snapshot_cannot_resume_unrestricted(self):
        reviewed, _ = self._start_fix()
        import stage_blockers as sb
        with patch.object(d, 'dirty', side_effect=OSError('unavailable')), \
                patch.object(sb, 'observe_git_state', side_effect=OSError('unavailable')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.check_fix(reviewed, make_fix_receipt())
        self.assertTrue(sd.stage_status(d)['fix_recovery']['missing_snapshot'])
        with self.assertRaisesRegex(ValueError, 'missing fix-receipt snapshot'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_first_working_paths_failure_freezes_module(self):
        self.check_first_candidate_failure(False, 'working_changes')

    def test_first_working_paths_failure_freezes_final(self):
        self.check_first_candidate_failure(True, 'working_changes')

    def check_first_candidate_failure(self, final, operation='fix_candidate'):
        reviewed, _ = self._start_fix(final)
        entry = make_entry(added=['missing_test.py'])
        receipt = make_fix_receipt(verification_evidence=[entry])
        target = d.stg if operation == 'fix_candidate' else d
        with patch.object(target, operation, side_effect=OSError('inspection unavailable')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.check_fix(reviewed, receipt)
        self.assertEqual(d.load('fix-receipt')['prior_verification_evidence'], [entry])
        self.assertFalse(sd.stage_status(d)['fix_recovery']['rework_eligible'])
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('parser.py').write_text('x = 3\n')
        with self.assertRaisesRegex(ValueError, 'restore frozen paths'):
            d.check_fix(reviewed, receipt)
        Path('parser.py').write_text('x = 2\n')
        Path('missing_test.py').write_text('assert True\n')
        self.assertEqual(d.check_fix(reviewed, receipt), receipt['evidence'])

    def test_initial_index_failure_cannot_authorize_rework(self):
        import subprocess
        reviewed, report, _, evidence = self._backfill()
        blocked = make_fix_receipt(complete=False, behavior_change=False, blocker=dict(
            category='verification_failed', reason='regression', questions=[], retryable=False, unblock_condition=None))
        run = subprocess.run

        def fail_read(args, **kwargs):
            if list(args[:3]) == ['git', 'read-tree', 'HEAD']:
                raise subprocess.CalledProcessError(128, args)
            return run(args, **kwargs)

        for attempt in (lambda: d.finish('code', reviewed, report, evidence), lambda: d.check_fix(reviewed, blocked)):
            with patch.object(subprocess, 'run', fail_read), self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                attempt()
            status = sd.stage_status(d)
            self.assertFalse(status['fix_recovery']['rework_eligible'])
            self.assertNotIn('failed_fix_digest', status['active_blocker'])
            sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.head(), reviewed)

    def test_fatal_git_diff_cannot_authorize_rework(self):
        import subprocess
        reviewed, report, _, evidence = self._backfill()
        run = subprocess.run

        def fatal(args, **kwargs):
            if list(args[:3]) == ['git', 'diff', '--check']:
                raise subprocess.CalledProcessError(128, args, stderr='fatal: unable to read tree')
            return run(args, **kwargs)

        with patch.object(subprocess, 'run', fatal), self.assertRaises((OSError, subprocess.CalledProcessError)):
            d.finish('code', reviewed, report, evidence)
        status = sd.stage_status(d)
        self.assertEqual(status['active_blocker']['category'], 'environment_unavailable')
        self.assertNotIn('failed_fix_digest', status['active_blocker'])
        self.assertFalse(status['fix_recovery']['rework_eligible'])
        with self.assertRaisesRegex(ValueError, 'failed driver verification'):
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='retry')

    def test_interrupted_rework_after_unlock_module(self):
        self.check_unlock_retry(False)

    def test_interrupted_rework_after_unlock_final(self):
        self.check_unlock_retry(True)

    def test_publication_retry_module(self):
        self.check_unlock_retry(False, 'stage-resume')

    def test_publication_retry_final(self):
        self.check_unlock_retry(True, 'stage-resume')

    def test_authorization_cleanup_retry_module(self):
        self.check_unlock_retry(False, 'stage-blocker')

    def test_authorization_cleanup_retry_final(self):
        self.check_unlock_retry(True, 'stage-blocker')

    def check_unlock_retry(self, final, cut='fix-receipt'):
        import subprocess
        reviewed, report, _, evidence = self._backfill(final, broken=True)
        with self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', reviewed, report, evidence)
        store = d.store

        def interrupt(key, value):
            store(key, value)
            if key == cut:
                raise OSError('after publication')

        decision = 'replace "a  b" with "a b"'

        def authorize(person='operator', note=decision):
            sd.prepare_stage_resume(d, resume_from='fix', rework_by=person, note=note)

        fault = (patch.object(sd, 'clear_active_blocker', side_effect=OSError('cleanup'))
                 if cut == 'stage-blocker' else patch.object(d, 'store', interrupt))
        with fault, self.assertRaises(OSError):
            authorize()
        self.assertTrue(sd.stage_status(d)['fix_recovery']['interrupted_rework'])
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='fix')
        with self.assertRaises(ValueError):
            authorize('other')
        with self.assertRaisesRegex(ValueError, 'original authorization'):
            authorize(note='different scope')
        self.assertEqual(d.file_for('fix-evidence').exists(), cut != 'stage-blocker')
        authorize()
        self.assertFalse(d.file_for('fix-evidence').exists())
        self.assertIn(decision, d.workflow_stage('fix'))
        sd.prepare_stage_resume(d, resume_from='fix', note='also run checks')
        prompt = d.workflow_stage('fix')
        self.assertIn('operator', prompt)
        self.assertIn(decision, prompt)
        self.assertIn('also run checks', prompt)
        Path('parser.py').write_text('x = 2\n')
        sd.prepare_stage_resume(d, resume_from='fix', note='refreshed')
        prompt = d.workflow_stage('fix')
        self.assertIn(decision, prompt)
        self.assertIn('operator', prompt)
        self.assertIn('refreshed', prompt)
        self.assertNotIn('Evidence-only recovery', prompt)

    def test_cargo_sources_need_a_test_layout_not_a_script_prefix(self):
        for name in ('src/bin/test_server.rs', 'src/bin/smoke.rs', 'src/lib/test_api.rs'):
            with self.subTest(name=name):
                self.assertFalse(ve.is_reconciliation_test(name))
        self.assertTrue(ve.is_reconciliation_test('tests/parser.rs'))

    def test_missing_handoff_stops_reconciliation(self):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implementation')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        original = d.load('impl-reconcile')
        for missing in ('prior_receipt', 'prior_handoff', 'prior_skills'):
            d.store('impl-reconcile', {k: v for k, v in original.items() if k != missing})
            with self.subTest(key=missing), self.assertRaisesRegex(ValueError, 'checkpoint'):
                d.implementation_route()
        d.store('impl-reconcile', original)
        self.assertEqual(d.implementation_route(), 'reconcile')

    def test_proof_path_failure_retries_implementation(self):
        self.check_proof_path_failure(False)

    def test_proof_path_failure_retries_reconciliation(self):
        self.check_proof_path_failure(True)

    def check_proof_path_failure(self, reconcile):
        self._start_module()
        name = 'test_parser.py'
        Path(name).write_text('assert True\n')
        d.git('add', name)
        d.git('commit', '-qm', 'implementation')
        if reconcile:
            self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        receipt = make_impl_receipt(evidence=[make_entry(added=[name])], handoff={
            'proof_tests': [name], 'settled_decision_conflicts': [], 'simplified_through': None,
        })
        with patch.object(ve, 'is_existing_regular_file', side_effect=ve.EvidenceInspectionError('unavailable')):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(receipt, reconcile=reconcile)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')
        self.assertEqual(d.load('impl-handoff')['pending_receipt'], receipt)

    def test_abandon_before_publication_preserves_reconcile(self):
        self.check_abandon('stage-resume')

    def test_abandon_after_publication_retries_cleanup(self):
        self.check_abandon('impl-reconcile')

    def check_abandon(self, cut):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implementation')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(make_impl_receipt(), reconcile=True)
        store, unlink = d.store, Path.unlink

        def write(key, data):
            if key == cut:
                raise OSError('interrupted')
            store(key, data)

        def remove(path, *args, **kwargs):
            if path == d.file_for(cut) and cut == 'impl-reconcile':
                raise OSError('interrupted')
            return unlink(path, *args, **kwargs)

        with patch.object(d, 'store', write), patch.object(Path, 'unlink', remove), self.assertRaises(OSError):
            sd.prepare_stage_resume(d, resume_from='implement')
        self.assertTrue(d.file_for('impl-reconcile').exists())
        if cut == 'stage-resume':
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.impl_reconcile')
            sd.prepare_stage_resume(d, resume_from='implement')
        else:
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
            Path('parser.py').write_text('updated')
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.implement')
            with self.assertRaisesRegex(ValueError, 'inspected worktree changed'):
                d.implementation_route()
            self.assertTrue(d.file_for('impl-reconcile').exists())
            # Restoring the inspected worktree lets direct implementation_route() clean up leftover impl-reconcile (#9).
            Path('parser.py').write_text('value = 1\n')
            self.assertEqual(d.implementation_route(), 'implement')
            self.assertFalse(d.file_for('impl-reconcile').exists())
            return
        self.assertEqual(d.implementation_route(), 'implement')
        self.assertFalse(d.file_for('impl-reconcile').exists())

    def test_fix_prepare_before_append_module(self):
        self.check_fix_prepare(False, None)

    def test_fix_prepare_before_append_final(self):
        self.check_fix_prepare(True, None)

    def test_fix_prepare_after_append_module(self):
        self.check_fix_prepare(False, False)

    def test_fix_prepare_after_staging_module(self):
        self.check_fix_prepare(False, True)

    def test_fix_prepare_after_append_final(self):
        self.check_fix_prepare(True, False)

    def test_fix_prepare_after_staging_final(self):
        self.check_fix_prepare(True, True)

    def check_fix_prepare(self, final, staged):
        reviewed, report, _, evidence = self._backfill(final)
        store, append = d.store, d.rc.finish_append_file

        def interrupt_store(key, record):
            if staged and key == 'code-commit' and 'prepare' not in record:
                raise KeyboardInterrupt
            store(key, record)
            if staged is None and key == 'code-commit':
                raise KeyboardInterrupt

        def interrupt_append(*args):
            append(*args)
            if not staged:
                raise KeyboardInterrupt

        with patch.object(d, 'store', interrupt_store), patch.object(d.rc, 'finish_append_file', interrupt_append):
            with self.assertRaises(KeyboardInterrupt):
                d.finish('code', reviewed, report, evidence)
        self.assertIn('prepare', d.load('code-commit'))
        with patch.object(d, 'store', side_effect=AssertionError('read only')):
            status = sd.stage_status(d)
            self.assertTrue(status['fix_recovery']['pending_commit_replay'])
            self.assertTrue(status['first_unverified_step'].endswith('.code_commit'))
        for target in (None, 'fix'):
            with self.assertRaisesRegex(ValueError, 'prepared fix'):
                sd.prepare_stage_resume(d, resume_from=target)
        self.assertFalse(d.file_for('stage-resume').exists())
        Path('parser.py').write_text('x = 3\n')
        self.check_refused_publication()
        self.assertEqual(d.head(), reviewed)
        d.git('restore', 'parser.py')
        self.assertEqual(d.code_route(), 'review')
        fixed = d.head()
        self.assertEqual(d.git('rev-parse', 'HEAD^'), reviewed)
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.head(), fixed)
        self.assertEqual(d.code_journal().read_text().count(' @ ' + reviewed + '\n'), 1)

    def test_round_two_fix_prepare_with_existing_journal(self):
        # Round-1 fix lands and creates the code journal; round-2 fix has prep['before'] is not None (#7).
        reviewed1, report1, _, ev1 = self._backfill()
        self.assertEqual(d.finish('code', reviewed1, report1, ev1), 'again')
        reviewed2 = d.begin('code')
        report2 = self.report(findings=['second round fix'])
        self.assertEqual(d.review_action(reviewed2, report2), 'fix')
        Path('parser.py').write_text('x = 3\n')
        Path('test_parser.py').write_text('import parser\nassert parser.x == 3\n')
        ev2 = d.check_fix(reviewed2, make_fix_receipt(verification_evidence=[make_entry(
            'U1', added=['test_parser.py'], commands=[('python3 test_parser.py', 'exit 0')],
        )]))
        store = d.store

        def interrupt_after_staging(key, record):
            if key == 'code-commit' and 'prepare' not in record:
                raise KeyboardInterrupt
            store(key, record)

        with patch.object(d, 'store', interrupt_after_staging), self.assertRaises(KeyboardInterrupt):
            d.finish('code', reviewed2, report2, ev2)
        prep = d.load('code-commit')['prepare']
        self.assertIsNotNone(prep['before'])
        self.assertTrue(sd.stage_status(d)['fix_recovery']['pending_commit_replay'])
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.code_journal().read_text().count(' @ ' + reviewed2 + '\n'), 1)

    def check_refused_publication(self):
        before = d.head(), d.git('write-tree'), d.code_journal().read_bytes() if d.code_journal().exists() else None
        status = sd.stage_status(d)
        self.assertEqual(status['first_unverified_step'], 'unknown_state')
        self.assertFalse(status['fix_recovery']['pending_commit_replay'])
        self.assertFalse(status['fix_recovery']['rework_eligible'])
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d)
        with self.assertRaises(ValueError):
            d.code_route()
        self.assertEqual(before, (d.head(), d.git('write-tree'), d.code_journal().read_bytes() if d.code_journal().exists() else None))

    def test_hook_boundary_module(self):
        self.check_hook_boundary(False)

    def test_hook_boundary_final(self):
        self.check_hook_boundary(True)

    def check_hook_boundary(self, final):
        reviewed, report, _, evidence = self._backfill(final)
        store = d.store

        def stop(key, record):
            store(key, record)
            if key == 'code-commit' and 'prepare' not in record:
                raise KeyboardInterrupt

        with patch.object(d, 'store', stop), self.assertRaises(KeyboardInterrupt):
            d.finish('code', reviewed, report, evidence)
        self.check_refused_publication()
        self.assertIn('hook', sd.stage_status(d)['fix_recovery']['next_action'])
        self.assertEqual(d.head(), reviewed)

    def test_landed_rework_replays_module(self):
        self.check_before_cleanup(False, rework=True)

    def test_landed_rework_replays_final(self):
        self.check_before_cleanup(True, rework=True)

    def test_before_cleanup_module(self):
        self.check_before_cleanup(False)

    def test_before_cleanup_final(self):
        self.check_before_cleanup(True)

    def check_before_cleanup(self, final, rework=False):
        import subprocess
        reviewed, report, receipt, evidence = self._backfill(final, broken=rework)
        if rework:
            with self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', reviewed, report, evidence)
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='remove whitespace')
            Path('parser.py').write_text('x = 2\n')
            evidence = d.check_fix(reviewed, receipt)
        d.store('recovery', dict(kind='code', scope=d.load('scope'), sha=reviewed, report=report, reason='outage'))
        d.store('replacement', dict(token='bound-to-parent', report=report))
        self.enterContext(patch.object(d, 'check_code_replacement'))
        with patch.object(d, 'clear_fix_state', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            d.finish('code', reviewed, report, evidence)
        committed = d.head()
        with patch.object(d, 'store', side_effect=AssertionError('status must be read-only')):
            status = sd.stage_status(d)
            self.assertTrue(status['fix_recovery']['pending_commit_replay'])
            target = 'final_review.code_review' if final else 'modules.review_code'
            self.assertEqual(status['first_unverified_step'], target)
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], target)
        self.assertEqual(d.begin('code'), committed)
        self.assertFalse(d.file_for('fix-receipt').exists())

    def test_cleanup_after_unlocked_fix(self):
        self.check_unlocked_cleanup(False)

    def test_cleanup_after_authorized_rework(self):
        self.check_unlocked_cleanup(True)

    def check_unlocked_cleanup(self, rework):
        import subprocess
        if rework:
            reviewed, report, _, evidence = self._backfill(broken=True)
            with self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', reviewed, report, evidence)
            sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='remove whitespace')
            Path('parser.py').write_text('x = 2\n')
        else:
            reviewed, report = self._start_fix()
        receipt = make_fix_receipt(verification_evidence=[make_entry(exception='manual')])
        evidence = d.check_fix(reviewed, receipt)
        clear = d.clear_fix_state

        def interrupt():
            clear()
            raise KeyboardInterrupt

        with patch.object(d, 'clear_fix_state', interrupt), self.assertRaises(KeyboardInterrupt):
            d.finish('code', reviewed, report, evidence)
        committed = d.head()
        self.assertFalse(d.file_for('fix-receipt').exists())
        self.assertEqual(d.load('verified')[-1], committed)
        self.assertEqual(sd.prepare_stage_resume(d)['resume_from'], 'modules.review_code')
        self.assertEqual(d.head(), committed)

    def test_cleanup_after_module_commit_is_replayable(self):
        self.check_cleanup_after_commit(False)

    def test_cleanup_after_final_commit_is_replayable(self):
        self.check_cleanup_after_commit(True)

    def check_cleanup_after_commit(self, final):
        reviewed, report, _, evidence = self._backfill(final)
        files = {d.file_for(key) for key in ('fix-receipt', 'fix-evidence')}
        unlink = Path.unlink

        def interrupt(path, *args, **kwargs):
            unlink(path, *args, **kwargs)
            if path in files:
                raise OSError('after first removal')

        with patch.object(Path, 'unlink', interrupt), self.assertRaisesRegex(OSError, 'after first removal'):
            d.finish('code', reviewed, report, evidence)
        committed = d.head()
        self.assertNotEqual(committed, reviewed)
        self.assertEqual(d.begin('code'), committed)
        self.assertFalse(any(path.exists() for path in files))
        self.assertEqual(d.head(), committed)

    def test_split_manifest_paths_require_evidence(self):
        paths = ['requirements/base.txt', 'pkg/constraints/development.txt']
        receipt = make_impl_receipt(behavior_change=False)
        for path in paths:
            Path(path).parent.mkdir(parents=True)
            Path(path).write_text('package==1\n')
            with self.subTest(path=path), self.assertRaises(ve.EvidenceValidationError):
                ve.validate_complete(receipt, [path])
        base = d.head()
        d.git('add', *paths)
        d.git('commit', '-qm', 'dependencies')
        with self.assertRaises(ve.EvidenceValidationError):
            ve.validate_complete(receipt, paths, base=base, head=d.head())
        self.assertFalse(ve.diff_has_code(['docs/guide.txt']))
        self.assertTrue(ve.is_reconciliation_test('parser_test.go'))
        self.assertTrue(ve.is_reconciliation_test('packages/core/tests/parser.rs'))

    def test_matching_claims_survive_missing_driver_checks(self):
        reviewed, _ = self._start_fix()
        d.git('restore', 'parser.py')
        d.clear_fix_state()
        saved = d.load('verification')
        claims = ve.validate_complete(make_impl_receipt(evidence=[make_entry(exception='manual only')]), ['parser.py'])
        d.store('verification', {**saved, 'driver': [], 'evidence': claims})
        with patch.object(d, 'verify', wraps=d.verify) as verify:
            self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
            verify.assert_called_once()
        self.assertEqual(d.load('verification')['evidence'], claims)

    def test_evidence_identity_excludes_a_different_head(self):
        reviewed, report = self._start_fix()
        saved = d.load('verification')
        claims = ve.validate_complete(make_impl_receipt(evidence=[make_entry(exception='wrong revision')]), ['parser.py'])
        d.store('verification', {**saved, 'sha': saved['base'], 'evidence': claims})
        receipt = make_fix_receipt(verification_evidence=[make_entry(exception='current revision')])
        self.assertEqual(d.finish('code', reviewed, report, d.check_fix(reviewed, receipt)), 'again')
        summary = ve.format_summary(d.load('verification')['evidence'])
        self.assertIn('current revision', summary)
        self.assertNotIn('wrong revision', summary)
        journal = d.code_journal().read_text()
        self.assertIn('current revision', journal)
        self.assertNotIn('wrong revision', journal)

    def test_class_evidence_needs_test_context_in_source_tree(self):
        for name in ('src/Domain/Models/PodSpec.cs', 'src/PodSpec.cs', 'packages/core/src/PodSpec.cs'):
            self.assertFalse(ve.is_reconciliation_test(name))
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text('record PodSpec();\n')
            with self.assertRaisesRegex(ve.EvidenceValidationError, 'does not look like a test file'):
                ve.validate_complete(make_impl_receipt(evidence=[make_entry(added=[name])]), [name])
            Path(name).unlink()
        self.assertTrue(ve.is_reconciliation_test('src/Domain.Tests/PodSpec.cs'))
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        path = Path('src/Domain/Models/PodSpec.cs')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('record PodSpec();\n')
        with self.assertRaisesRegex(ValueError, 'evidence-only'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_locked_probe_module(self):
        self.check_locked_probe(False)

    def test_locked_probe_final(self):
        self.check_locked_probe(True)

    def check_locked_probe(self, final):
        import subprocess
        reviewed, report = self._start_fix(final)
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        path = Path('test_parser.py')
        blocked = make_fix_receipt(complete=False, behavior_change=False, blocker=dict(
            category='verification_failed', reason='regression', questions=[], retryable=False, unblock_condition=None))
        import git_scene as gs
        index = gs.index_entries_digest()
        # Discover tests from the working tree without mutating the live index or exporting GIT_INDEX_FILE.
        rule = dict(paths=[str(path)], run=['python3', '-B', '-c',
            "import os, runpy; assert 'GIT_INDEX_FILE' not in os.environ; runpy.run_path('test_parser.py')"])
        with patch.object(d, 'checks', return_value=[rule]):
            path.write_text('assert True\n')
            with self.assertRaises(ValueError):
                d.check_fix(reviewed, blocked)
            self.assertFalse(sd.stage_status(d)['fix_recovery']['rework_eligible'])
            sd.prepare_stage_resume(d, resume_from='fix')
            path.write_text('from parser import x\nassert x == 3\n')
            observation = make_entry(red='expected 3 but got 2', added=[str(path)])
            blocked['verification_evidence'] = [observation]
            with self.assertRaisesRegex(ValueError, 'verification_failed.*diagnostics=') as failed:
                d.check_fix(reviewed, blocked)
            import run_watch
            stage = 'final_review.fix_verified' if final else 'modules.review_code.fix_verified'
            blocker = d.load('stage-blocker')
            self.assertTrue(run_watch.stage_blocker_applies(stage, str(failed.exception), blocker,
                                                           current_scope=d.load('scope')['scope']))
            self.assertIn('rework_eligible', blocker['unblock_condition'])
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(gs.index_entries_digest(), index)
        self.assertTrue(sd.stage_status(d)['fix_recovery']['rework_eligible'])
        self.assertEqual(d.load('fix-receipt')['prior_verification_evidence'], [observation])
        with self.assertRaises(ValueError):
            d.finish('code', reviewed, report, 'incomplete')
        self.assertFalse(d.file_for('code-commit').exists())
        sd.prepare_stage_resume(d, resume_from='fix', rework_by='operator', note='repair exposed regression')
        prompt = d.workflow_stage('fix')
        self.assertNotIn('Evidence-only recovery', prompt)
        self.assertIn('authorized corrections', prompt)
        self.assertIn('operator', prompt)
        self.assertIn('fresh verification', prompt)

    def test_lost_reconciliation_with_blocker(self):
        self.check_lost_reconciliation(False)

    def test_lost_reconciliation_with_resume(self):
        self.check_lost_reconciliation(True)

    def check_lost_reconciliation(self, resumed):
        self._start_module()
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.impl_verified(make_impl_receipt(), reconcile=True)
        if resumed:
            sd.prepare_stage_resume(d, resume_from='impl_reconcile')
        marker = 'stage-resume' if resumed else 'stage-blocker'
        saved = d.load(marker)
        d.file_for('impl-reconcile').unlink()
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'unknown_state')
        with self.assertRaisesRegex(ValueError, r'unknown_state: restore the implementation checkpoint'):
            sd.prepare_stage_resume(d)
        with self.assertRaises(ValueError):
            d.implementation_route()
        self.assertEqual(d.load(marker), saved)

    def test_signal_gate_implementation(self):
        self.check_signal_gate(False)

    def test_signal_gate_reconciliation(self):
        self.check_signal_gate(True)

    def check_signal_gate(self, reconcile):
        import subprocess
        self._start_module()
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        if reconcile:
            self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        Path('test_parser.py').write_text('assert True\n')
        d.git('add', 'test_parser.py')
        d.git('commit', '-qm', 'add test')
        receipt = make_impl_receipt(evidence=[make_entry(added=['test_parser.py'])])
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(-15, ['pytest'])):
            with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
                d.impl_verified(receipt, reconcile=reconcile)
        self.assertEqual(sd.prepare_stage_resume(d)['status'], 'impl_verified')

    def test_inspected_only_does_not_satisfy_behavior(self):
        path = 'test_parser.py'
        Path(path).write_text('assert True\n')
        d.git('add', path)
        d.git('commit', '-qm', 'test')
        receipt = make_impl_receipt(evidence=[make_entry(inspected=[path])])
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'requires surviving'):
            ve.validate_complete(receipt, ['parser.py'])
        receipt['verification_evidence'][0]['tests_reused_unchanged'] = [path]
        self.assertEqual(ve.validate_complete(receipt, ['parser.py'])['proof_tests'], [path])

    def test_deleted_symlink_is_not_historical_test_evidence(self):
        Path('test_valid.py').write_text('assert True\n')
        Path('test_link.py').symlink_to('test_valid.py')
        d.git('add', 'test_valid.py', 'test_link.py')
        d.git('commit', '-qm', 'link')
        base = d.head()
        Path('test_link.py').unlink()
        receipt = make_impl_receipt(evidence=[make_entry(added=['test_link.py'], reused=['test_valid.py'])])
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'regular'):
            ve.validate_complete(receipt, ['test_link.py'])
        d.git('commit', '-qam', 'remove link')
        with self.assertRaisesRegex(ve.EvidenceValidationError, 'regular'):
            ve.validate_complete(receipt, ['test_link.py'], base=base, head=d.head())

    def test_handoff_filters_ineligible_proof_tokens(self):
        self.check_handoff_eligibility(exempt=False)

    def test_handoff_filters_ineligible_exact_proofs(self):
        self.check_handoff_eligibility(exempt=True)

    def check_handoff_eligibility(self, *, exempt):
        proofs = ['.githooks/test_deploy.py', 'test_private.py', '.husky/test_ci.py', 'test_public.py']
        for path in proofs:
            Path(path).parent.mkdir(exist_ok=True)
            Path(path).write_text('assert True\n')
        d.git('add', *proofs)
        d.git('commit', '-qm', 'existing tests and hooks')
        self._start_module(config_text='template = "compound-engineering"\nprotected = ["test_private.py"]\n')
        Path('parser.py').write_text('a = 1\n' * 15)
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        receipt = make_impl_receipt(
            behavior_change=exempt, evidence=[make_entry(behavior_changed=exempt, exception='manual')],
            handoff=dict(proof_tests=proofs, simplified_through=None, settled_decision_conflicts=[]))
        for _ in range(2):
            self.assertEqual(d.impl_verified(receipt), 'impl-verified')
            handoff = d.load('impl-handoff')
            self.assertEqual(handoff['exact_proof_tests' if exempt else 'proof_tests'], ['test_public.py'])
        self.assertEqual(d.simplify_route(), 'run')
        prompt = d.workflow_stage('simplify')
        self.assertNotIn('proof-test:.githooks/test_deploy.py', prompt)
        self.assertIn('No reliable proof paths' if exempt else 'proof-test:test_public.py', prompt)

    def test_mixed_proof_protects_all_tests_even_on_replay(self):
        self._start_module(partition=('U1,U3', 'U2'), config_text='template = "compound-engineering"\n')
        Path('test_parser.py').write_text('assert True\n')
        Path('parser.py').write_text('a = 1\n' * 15)
        d.git('add', 'test_parser.py', 'parser.py')
        d.git('commit', '-qm', 'implement')
        receipt = make_impl_receipt(evidence=[make_entry('U1', added=['test_parser.py']),
                                               make_entry('U3', exception='manual only')],
                                    handoff=dict(proof_tests=[], simplified_through=None, settled_decision_conflicts=[]))
        for _ in range(2):
            self.assertEqual(d.impl_verified(receipt), 'impl-verified')
            self.assertEqual(d.load('impl-handoff')['proof_tests'], [])
        self.assertEqual(d.simplify_route(), 'run')
        self.assertIn('No reliable proof paths', d.workflow_stage('simplify'))

    def test_repeated_locked_resume_keeps_operator_note(self):
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix', note='keep API behavior')
        sd.prepare_stage_resume(d, resume_from='fix')
        prompt = d.workflow_stage('fix')
        self.assertIn('keep API behavior', prompt)
        self.assertIn('Evidence-only recovery', prompt)
        sd.prepare_stage_resume(d, resume_from='fix', note='use the second fixture')
        self.assertNotIn('keep API behavior', d.workflow_stage('fix'))
        self.assertIn('use the second fixture', d.workflow_stage('fix'))

    def test_technical_cli_questions_block_retry_and_render_losslessly(self):
        import json
        self._start_module()
        questions = ['Choose "a\tb" or "a b"?', 'X' * 405 + ' or Y?']
        rec = sd.record_stage_failure_cli(d, [
            'modules.implement', '--category', 'environment_unavailable', '--reason', 'offline',
            '--question', questions[0], '--question', questions[1], '--retryable', 'true'])
        self.assertFalse(rec['retry_policy']['safe_to_retry'])
        with self.assertRaisesRegex(ValueError, 'human decision'):
            d.implementation_route()
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='implement')
        sd.prepare_stage_resume(d, resume_from='implement', note='second option')
        prompt = d.workflow_stage('implement')
        Path('parser.py').write_text('x = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'parser')
        self.assertEqual(d.impl_verified(make_impl_receipt()), 'reconcile')
        for text in (prompt, d.workflow_stage('impl_reconcile')):
            for question in questions:
                self.assertIn(json.dumps(question), text)

    def test_extra_conflict_field_is_diagnostic_not_accepted(self):
        self._start_module()
        conflict = dict(decision='keep v1', evidence='v2 required', routing='blocker', extra=True)
        handoff = dict(proof_tests=[], simplified_through=None, settled_decision_conflicts=[conflict])
        with self.assertRaises(ValueError):
            d.impl_verified(make_impl_receipt(handoff=handoff))
        self.assertEqual(d.load('stage-blocker')['decision_questions'], ['keep v1: v2 required'])
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='implement')
        sd.prepare_stage_resume(d, resume_from='implement', note='use v2')
        self.assertIn('keep v1: v2 required', d.workflow_stage('implement'))
        conflict['routing'] = 'proceeded-and-flagged'
        with self.assertRaisesRegex(ValueError, 'conflict'):
            d.impl_verified(make_impl_receipt(handoff=handoff))
        self.assertEqual(d.load('stage-blocker')['decision_questions'], [])

    def test_locked_verification_question_cannot_authorize_rework(self):
        reviewed, _, _, _ = self._backfill(broken=True)
        receipt = make_fix_receipt(complete=False, blocker=dict(
            category='verification_failed', reason='regression', questions=['Change API?']))
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, receipt)
        self.assertEqual(d.load('stage-blocker')['decision_questions'], ['Change API?'])
        self.assertFalse(sd.stage_status(d)['fix_recovery']['rework_eligible'])
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d, resume_from='fix')
        sd.prepare_stage_resume(d, resume_from='fix', note='no')
        self.assertIn('Change API?', d.workflow_stage('fix'))

    def test_probe_observation_retained_before_driver_failure(self):
        reviewed, _ = self._start_fix()
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        path = 'test_parser.py'
        Path(path).write_text('assert False\n')
        observation = make_entry(red='fails on frozen fix', added=[path])
        blocked = make_fix_receipt(complete=False, behavior_change=False, verification_evidence=[observation],
                                   blocker=dict(category='verification_failed', reason='regression', questions=[],
                                                retryable=False, unblock_condition=None))
        with patch.object(d, 'checks', return_value=[dict(paths=[path], run=['python3', '-B', path])]):
            with self.assertRaisesRegex(ValueError, 'verification_failed'):
                d.check_fix(reviewed, blocked)
        sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.load('fix-receipt')['prior_verification_evidence'], [observation])
        self.assertIn('prior_verification_evidence', d.workflow_stage('fix'))

    def test_excluded_deliverable_cannot_cover_a_shorter_active_name(self):
        self._start_module()
        ctx = d.load('scope')
        ctx.update(refs=['auth'], other_modules=[dict(refs=['auth-middleware'])])
        d.store('scope', ctx)
        Path('parser.py').write_text('value = 1\n')
        d.git('add', 'parser.py')
        d.git('commit', '-qm', 'implement')
        entry = make_entry('auth-middleware', exception='manual')
        self.assertEqual(d.impl_verified(make_impl_receipt(evidence=[entry])), 'reconcile')
        self.assertEqual(d.impl_verified(make_impl_receipt(evidence=[dict(entry, target='auth')]),
                                         reconcile=True), 'impl-verified')

    def test_routable_source_is_not_write_permission(self):
        path = 'src/pages/api/payment.test.ts'
        self.assertTrue(ve.is_test_like_path(path))
        self.assertTrue(ve.is_reconciliation_test('src/components/payment.test.ts'))
        base = d.head()
        Path(path).parent.mkdir(parents=True)
        Path(path).write_text('export default function payment() {}\n')
        d.git('add', path)
        d.git('commit', '-qm', 'route')
        self.assertIn('ambiguous', ve.recovery_rejections(base, d.head())[path])
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        Path(path).write_text('export default function changed() {}\n')
        with self.assertRaisesRegex(ValueError, 'evidence-only'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(added=[path])]))

    def test_blocked_observation_contract(self):
        workflow = (d.HOME / 'assets/.archon/workflows/execute-plan.yaml').read_text()
        for phrase in ('When complete is false', 'for blocked/failed status'):
            rule = next(line for line in workflow.splitlines() if phrase in line)
            self.assertIn('preserve observed verification_evidence', rule)
            self.assertIn('only when there are no observations', rule)

    def test_ambiguous_package_boundaries_never_authorize_recovery(self):
        paths = ['apps/site/pages/src/__tests__/payment.ts', 'crates/tests/build.rs',
                 'packages/tests/lib/test_engine.ts', 'packages/__tests__/index.ts']
        self.assertTrue(ve.is_reconciliation_test('packages/core/tests/test_engine.ts'))
        Path('crates/tests/src').mkdir(parents=True)
        Path('crates/tests/Cargo.toml').write_text('[package]\nname="tests"\nversion="1.0.0"\n')
        Path('crates/tests/src/lib.rs').touch()
        d.git('add', 'crates')
        d.git('commit', '-qm', 'crate layout')
        base = d.head()
        for path in paths:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text('production\n')
            with self.subTest(path=path):
                self.assertFalse(ve.is_reconciliation_test(path))
        d.git('add', *paths)
        d.git('commit', '-qm', 'production paths')
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), sorted(paths))
        for path in paths:
            with self.subTest(path=path), self.assertRaises(ve.EvidenceValidationError):
                ve.validate_complete(make_impl_receipt(evidence=[make_entry(reused=[path])]), [])
        reviewed, _ = self._start_fix()
        with self.assertRaises(ValueError):
            d.check_fix(reviewed, make_fix_receipt())
        for path in paths:
            Path(path).write_text('changed\n')
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'evidence-only'):
                sd.prepare_stage_resume(d, resume_from='fix')
            d.git('restore', path)

    def test_nested_source_does_not_remove_deployment_context(self):
        routes = ['src/pages/api/src/payment.test.ts', 'pages/api/src/pricing.test.ts',
                  'src/routes/src/payment.spec.ts']
        self.assertTrue(ve.is_reconciliation_test('packages/app/src/__tests__/checkout.tsx'))
        self.assertTrue(ve.diff_has_code(['src/pages/src/guide.mdx']))
        base = d.head()
        for name in routes:
            self.assertFalse(ve.is_reconciliation_test(name))
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text('export default function payment() {}\n')
        d.git('add', *routes)
        d.git('commit', '-qm', 'routes')
        self.assertEqual(sorted(ve.recovery_rejections(base, d.head())), sorted(routes))
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        Path(routes[0]).write_text('export default function edited() {}\n')
        with self.assertRaisesRegex(ValueError, 'evidence-only'):
            sd.prepare_stage_resume(d, resume_from='fix')

    def test_nonverification_observations_never_grant_rework(self):
        reviewed, _ = self._start_fix()
        first = make_entry(red='previous', added=['missing.py'])
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[first]))
        sd.prepare_stage_resume(d, resume_from='fix')
        for category in ('environment_unavailable', 'human_decision_required'):
            latest = make_entry(red=category, exception='observations only')
            blocked = make_fix_receipt(complete=False, behavior_change=False, verification_evidence=[latest],
                                       blocker=dict(category=category, reason='blocked', questions=['Which runtime?'],
                                                    retryable=False, unblock_condition=None))
            with patch.object(d, 'verify') as verify, self.assertRaisesRegex(ValueError, category):
                d.check_fix(reviewed, blocked)
            verify.assert_not_called()
            saved = d.load('fix-receipt')
            self.assertEqual(saved['prior_verification_evidence'], [first])
            self.assertEqual(saved['latest_verification_evidence'], [latest])
            self.assertFalse(sd.stage_status(d)['fix_recovery']['rework_eligible'])
            with self.assertRaisesRegex(ValueError, '--note'):
                sd.prepare_stage_resume(d, resume_from='fix')
            sd.prepare_stage_resume(d, resume_from='fix', note='use Python')
            self.assertIn('Which runtime?', d.workflow_stage('fix'))
        self.assertIn('latest_verification_evidence', d.workflow_stage('fix'))

    def test_lost_fix_checkpoint_does_not_grant_fresh_work(self):
        reviewed, _ = self._start_fix()
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        d.file_for('fix-receipt').unlink()
        with self.assertRaisesRegex(ValueError, 'fix.receipt'):
            d.workflow_stage('fix')
        with self.assertRaisesRegex(ValueError, 'fix.receipt'):
            d.check_fix(reviewed, make_fix_receipt(verification_evidence=[make_entry(exception='manual')]))
