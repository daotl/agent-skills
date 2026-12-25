"""Crash-replay, hook-rejection, temp-link, and tamper tests for <name>-plan-modules.md."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fixture_env import finish_code

import test_execute_plan as fixture

d = fixture.d


class PlanModulesRecoveryTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    report = fixture.ExecutePlanTest.report
    proposal = fixture.ExecutePlanTest.proposal

    @property
    def modules_file(self):
        return Path('docs/dev/plans/feature-plan-modules.md')

    def test_partition_prepare_replay_recovers_interrupted_write_and_stage(self):
        # 1. Crash after creating modules file on disk, before git add.
        real_git = d.git

        def stop_before_add(*args):
            if args[:2] == ('--literal-pathspecs', 'add'):
                raise KeyboardInterrupt
            return real_git(*args)

        with patch.object(d, 'git', side_effect=stop_before_add), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.head(), self.sha)
        self.assertTrue(self.modules_file.exists())
        self.assertIn('prepare', d.load('partition-commit'))
        self.assertEqual(d.dirty(), {str(self.modules_file)})

        # Replay finishes staging and commits cleanly.
        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertNotIn('prepare', d.load('partition-commit'))
        self.assertEqual(d.dirty(), set())

        # 2. Crash after git add (already staged), before storing final partition-commit.
        self.setUp()
        real_store = d.store

        def stop_before_final_intent(key, value):
            if key == 'partition-commit' and 'prepare' not in value:
                raise KeyboardInterrupt
            real_store(key, value)

        with patch.object(d, 'store', side_effect=stop_before_final_intent), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.head(), self.sha)
        self.assertIn('prepare', d.load('partition-commit'))
        self.assertEqual(d.git_paths('diff', '--cached', '--name-only', '-z'), {str(self.modules_file)})

        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertNotIn('prepare', d.load('partition-commit'))
        self.assertEqual(d.dirty(), set())

        # 3. Crash during partial append to an existing modules file, plus tamper check.
        self.setUp()
        prior = b'# feature-plan.md -- Modules\n\n## Run `prior`\n'
        self.modules_file.write_bytes(prior)
        d.git('add', str(self.modules_file))
        d.git('commit', '-qm', 'seed prior modules file')
        rev = d.head()
        os.environ['INPUTS_REV'] = rev
        d.git('switch', '-qc', d.branch(self.plan, rev))
        d.init()

        with patch.object(d, 'git', side_effect=stop_before_add), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), rev)
        full = self.modules_file.read_bytes()
        # Tampering with bytes fails closed.
        self.modules_file.write_bytes(full + b'tampered\n')
        with self.assertRaisesRegex(ValueError, 'pending partition modules file no longer matches'):
            d.prepare(self.proposal('U1,U2'), rev)
        self.assertEqual(d.head(), rev)
        # Truncating to a valid partial append prefix recovers cleanly.
        self.modules_file.write_bytes(full[:len(prior) + 12])
        d.prepare(self.proposal('U1,U2'), rev)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), rev)
        self.assertEqual(self.modules_file.read_bytes(), full)
        self.assertEqual(d.dirty(), set())

    def test_clean_code_prepare_recovers_across_boundaries_and_entry_points(self):
        for boundary, entry_point in (
            ('after prepare', 'code_route'),
            ('before replace', 'implementation_route'),
            ('before add', 'select'),
            ('after stage', 'review_action'),
        ):
            with self.subTest(boundary=boundary, entry_point=entry_point):
                self.setUp()
                d.prepare(self.proposal('U1,U2'), self.sha)
                d.select()
                Path('u1.txt').write_text('done\n')
                d.git('add', 'u1.txt')
                d.git('commit', '-qm', 'implement U1,U2')
                d.implemented(dict(status='complete', not_published=True, verification='u1 ok'))
                reviewed = d.begin('code')
                before_modules = self.modules_file.read_bytes()

                real_store = d.store
                real_git = d.git
                real_replace = os.replace

                def stop_store(key, value):
                    if key == 'code-commit' and 'prepare' not in value and boundary == 'after stage':
                        raise KeyboardInterrupt
                    real_store(key, value)
                    if key == 'code-commit' and 'prepare' in value and boundary == 'after prepare':
                        raise KeyboardInterrupt

                def stop_git(*args):
                    if (args[:2] == ('--literal-pathspecs', 'add')
                            and str(self.modules_file) in args
                            and boundary == 'before add'):
                        raise KeyboardInterrupt
                    return real_git(*args)

                def stop_replace(src, dst):
                    if boundary == 'before replace' and Path(dst) == self.modules_file:
                        raise KeyboardInterrupt
                    return real_replace(src, dst)

                with (patch.object(d, 'store', side_effect=stop_store),
                      patch.object(d, 'git', side_effect=stop_git),
                      patch.object(os, 'replace', side_effect=stop_replace),
                      self.assertRaises(KeyboardInterrupt)):
                    d.review_action(reviewed, self.report())

                self.assertEqual(d.head(), reviewed)
                self.assertIn('prepare', d.load('code-commit'))
                if boundary == 'after prepare':
                    self.assertFalse(d.code_journal().exists())
                    self.assertEqual(self.modules_file.read_bytes(), before_modules)
                    self.assertEqual(d.dirty(), set())
                elif boundary == 'before replace':
                    # Sibling temp file exists, while <name>-plan-modules.md is untouched (never truncated).
                    self.assertEqual(self.modules_file.read_bytes(), before_modules)
                    prep = d.load('code-commit')['prepare']
                    tmp = self.modules_file.with_name('.execute-plan-modules-' + prep['modules_id'] + '.tmp')
                    self.assertTrue(tmp.is_file())

                if entry_point == 'select':
                    d.select()
                    self.assertEqual(d.implementation_route(), 'review')
                elif entry_point == 'implementation_route':
                    self.assertEqual(d.implementation_route(), 'review')
                elif entry_point == 'review_action':
                    self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
                self.assertEqual(d.code_route(), 'clean')
                self.assertEqual(d.git('rev-parse', 'HEAD^'), reviewed)
                self.assertNotIn('prepare', d.load('code-commit'))
                self.assertEqual(d.dirty(), set())
                self.assertEqual(d.load('modules-state')['modules'][0]['status'], 'completed')
                self.assertEqual(d.code_journal().read_text().count('## U1,U2 @'), 1)
                self.assertEqual(d.advance('U1,U2'), 'done')

    def test_clean_code_prepare_handles_partial_append_and_rejects_tampering(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('u1.txt').write_text('v1\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'v1')
        d.implemented(dict(status='complete', not_published=True, verification='v1 ok'))
        first = d.begin('code')
        Path('u1.txt').write_text('v2\n')
        self.assertEqual(finish_code(d, first, self.report(findings=['polish']), 'v2 ok'), 'again')

        prior_journal = d.code_journal().read_bytes()
        reviewed = d.begin('code')
        real_git = d.git

        def fail_add(*args):
            if args[:2] == ('--literal-pathspecs', 'add') and str(self.modules_file) in args:
                raise d.subprocess.CalledProcessError(128, ['git', *args])
            return real_git(*args)

        with patch.object(d, 'git', side_effect=fail_add), self.assertRaisesRegex(ValueError, 'git status'):
            d.review_action(reviewed, self.report())

        full_journal = d.code_journal().read_bytes()
        full_modules = self.modules_file.read_bytes()
        self.assertEqual(d.head(), reviewed)
        self.assertIn('prepare', d.load('code-commit'))

        # Tampering with <name>-plan-modules.md fails closed without overwriting user edits.
        self.modules_file.write_bytes(full_modules + b'manual edit\n')
        with self.assertRaisesRegex(ValueError, 'pending code commit no longer matches'):
            d.code_route()
        self.assertEqual(self.modules_file.read_bytes(), full_modules + b'manual edit\n')
        self.modules_file.write_bytes(full_modules)

        # Truncating the code review journal to a valid partial append prefix recovers cleanly.
        d.code_journal().write_bytes(full_journal[:len(prior_journal) + 10])
        self.assertEqual(d.code_route(), 'clean')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), reviewed)
        self.assertEqual(d.code_journal().read_bytes(), full_journal)
        self.assertEqual(self.modules_file.read_bytes(), full_modules)
        self.assertEqual(d.dirty(), set())

    def test_clean_final_plan_prepare_recovers_via_final_scope(self):
        d.prepare(self.proposal('U1', 'U2'), self.sha)
        for unit in ('U1', 'U2'):
            d.select()
            target = Path(f'{unit.lower()}.txt')
            target.write_text(f'{unit}\n')
            d.git('add', str(target))
            d.git('commit', '-qm', f'implement {unit}')
            d.implemented(dict(status='complete', not_published=True, verification=f'{unit} ok'))
            self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')
            d.advance(unit)

        self.assertEqual(d.final_scope(), 'required')
        final_reviewed = d.begin('code')
        real_git = d.git

        def stop_before_add(*args):
            if args[:2] == ('--literal-pathspecs', 'add') and str(self.modules_file) in args:
                raise KeyboardInterrupt
            return real_git(*args)

        with patch.object(d, 'git', side_effect=stop_before_add), self.assertRaises(KeyboardInterrupt):
            d.review_action(final_reviewed, self.report())
        self.assertEqual(d.head(), final_reviewed)
        self.assertEqual(d.dirty(), {str(d.code_journal()), str(self.modules_file)})
        self.assertIn('prepare', d.load('code-commit'))

        # Resuming at final_scope finishes the interrupted final-plan closing commit.
        self.assertEqual(d.final_scope(), 'required')
        self.assertEqual(d.code_route(), 'clean')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), final_reviewed)
        self.assertEqual(d.dirty(), set())
        self.assertEqual(d.load('modules-state')['whole_plan']['status'], 'passed')
        self.assertIn('- Whole-plan acceptance: Passed', self.modules_file.read_text())

    def test_rejected_hook_on_clean_code_commit_is_not_retried(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('u1.txt').write_text('done\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'implement')
        d.implemented(dict(status='complete', not_published=True, verification='u1 ok'))
        reviewed = d.begin('code')

        hooks = self.out / 'hooks'
        hooks.mkdir()
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\necho rejected >> "$0.count"\nexit 1\n')
        hook.chmod(0o755)
        d.git('config', 'core.hooksPath', str(hooks))

        with self.assertRaisesRegex(ValueError, 'git status'):
            d.review_action(reviewed, self.report())
        self.assertEqual(d.head(), reviewed)
        intent = d.load('code-commit')
        self.assertNotIn('prepare', intent)
        self.assertIn('tree', intent)
        for gate in (
            d.code_route,
            d.implementation_route,
            d.select,
            lambda: d.review_action(reviewed, self.report()),
        ):
            with self.subTest(gate=gate), self.assertRaisesRegex(ValueError, 'Do not retry automatically'):
                gate()
        with self.assertRaisesRegex(ValueError, 'disagrees with current review findings'):
            d.review_action(reviewed, self.report(findings=['P1: regression']))
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(d.load('code-commit'), intent)
        self.assertEqual(Path(str(hook) + '.count').read_text(), 'rejected\n')

        # After inspection and manually completing the exact commit, resume recovers cleanly.
        d.git('config', '--unset', 'core.hooksPath')
        d.git('commit', '-qs', '-m', intent['subject'])
        self.assertEqual(d.code_route(), 'clean')
        self.assertEqual(d.load('modules-state')['modules'][0]['status'], 'completed')
        self.assertEqual(d.advance('U1,U2'), 'done')

    def test_new_file_temp_link_recovery_and_rejection(self):
        # 1. Interrupt os.link: sibling .tmp exists while target is missing.
        with patch.object(os, 'link', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), self.sha)
        prep = d.load('partition-commit')['prepare']
        pending = self.modules_file.with_name('.execute-plan-modules-' + prep['journal_id'] + '.tmp')
        self.assertEqual(d.head(), self.sha)
        self.assertFalse(self.modules_file.exists())
        self.assertTrue(pending.is_file())
        self.assertEqual(pending.stat().st_nlink, 1)

        # Tampered .tmp content fails closed without removing the file.
        pending.write_bytes(b'tampered-temp-bytes\n')
        with self.assertRaisesRegex(ValueError, 'pending partition modules file no longer matches'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(pending.read_bytes(), b'tampered-temp-bytes\n')

        # Dangling symlink at the .tmp path fails closed without unlinking it.
        pending.unlink()
        pending.symlink_to('missing-target')
        with self.assertRaisesRegex(ValueError, 'pending partition modules file no longer matches'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertTrue(pending.is_symlink())

        # Valid partial prefix .tmp is cleaned up and replay finishes creating and committing the file.
        pending.unlink()
        pending.write_bytes(prep['entry'].encode()[:20])
        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertFalse(pending.exists())
        self.assertTrue(self.modules_file.is_file())
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(d.dirty(), set())

        # 2. Interrupt Path.unlink after os.link: hardlinked .tmp and target both exist.
        self.setUp()
        real_unlink = Path.unlink

        def stop_tmp_unlink(path_self, *args, **kwargs):
            if path_self.name.startswith('.execute-plan-modules-') and path_self.name.endswith('.tmp'):
                raise KeyboardInterrupt
            return real_unlink(path_self, *args, **kwargs)

        with patch.object(Path, 'unlink', stop_tmp_unlink), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), self.sha)
        prep = d.load('partition-commit')['prepare']
        pending = self.modules_file.with_name('.execute-plan-modules-' + prep['journal_id'] + '.tmp')
        self.assertEqual(d.head(), self.sha)
        self.assertTrue(self.modules_file.is_file())
        self.assertTrue(pending.is_file())
        self.assertTrue(pending.samefile(self.modules_file))
        self.assertEqual(self.modules_file.stat().st_nlink, 2)

        # Unrelated .tmp copy (not samefile as target) fails closed without deleting it.
        expected_bytes = self.modules_file.read_bytes()
        real_unlink(pending)
        pending.write_bytes(expected_bytes)
        with self.assertRaisesRegex(ValueError, 'pending partition modules file no longer matches'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertTrue(pending.is_file())

        # Restore exact hardlink and verify replay unlinks .tmp and commits cleanly.
        real_unlink(pending)
        os.link(self.modules_file, pending)
        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertFalse(pending.exists())
        self.assertEqual(self.modules_file.stat().st_nlink, 1)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(d.dirty(), set())

    def test_prepared_clean_code_commit_blocks_recovery_replacement_and_cleans_up(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('u1.txt').write_text('done\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'implement U1,U2')
        d.implemented(dict(status='complete', not_published=True, verification='u1 ok'))
        reviewed = d.begin('code')

        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', reviewed, self.report(blockers=['interrupted']))
        token = d.recovery_context()
        clean = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(token, clean)
        effective = d.review_receipt('code', reviewed, clean)
        before_recovery = d.load('recovery')
        before_replacement = d.load('replacement')

        real_store = d.store

        def stop_after_prepare(key, value):
            real_store(key, value)
            if key == 'code-commit' and 'prepare' in value:
                raise KeyboardInterrupt

        with patch.object(d, 'store', side_effect=stop_after_prepare), self.assertRaises(KeyboardInterrupt):
            d.review_action(reviewed, effective)

        self.assertEqual(d.head(), reviewed)
        self.assertEqual(d.dirty(), set())
        self.assertIn('prepare', d.load('code-commit'))

        blocking = self.report(findings=['P0: critical defect'], missing_tasks=[], decisions=[], prerequisites=[])
        before_intent = d.load('code-commit')
        for gate in (
            d.recovery_context,
            lambda: d.recovery_context('repair-patch'),
            lambda: d.supply_review(token, blocking),
        ):
            with self.subTest(gate=gate), self.assertRaisesRegex(ValueError, 'code commit already prepared'):
                gate()
            self.assertEqual(d.load('recovery'), before_recovery)
            self.assertEqual(d.load('replacement'), before_replacement)
        with self.assertRaisesRegex(ValueError, 'disagrees with current review findings'):
            d.review_action(reviewed, blocking)
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(d.load('code-commit'), before_intent)
        self.assertEqual(d.load('recovery'), before_recovery)
        self.assertEqual(d.load('replacement'), before_replacement)

        self.assertEqual(d.code_route(), 'clean')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), reviewed)
        self.assertEqual(d.dirty(), set())
        self.assertFalse(d.file_for('recovery').exists())
        self.assertFalse(d.file_for('replacement').exists())
        self.assertEqual(d.load('modules-state')['modules'][0]['status'], 'completed')
        self.assertEqual(d.load('modules-state')['whole_plan']['status'], 'passed')
        self.assertEqual(d.advance('U1,U2'), 'done')

    def test_commit_msg_hook_rewriting_subject_fails_closed(self):
        hooks = self.out / 'hooks'
        hooks.mkdir()
        hook = hooks / 'commit-msg'
        hook.write_text('#!/bin/sh\necho "rewritten subject" > "$1"\n')
        hook.chmod(0o755)

        # 1. Partition commit fails immediately when commit-msg alters the subject.
        d.git('config', 'core.hooksPath', str(hooks))
        with self.assertRaisesRegex(ValueError, 'commit hook changed reviewed contents; review again'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertNotEqual(d.head(), self.sha)
        self.assertEqual(d.git('log', '-1', '--format=%s'), 'rewritten subject')
        self.assertFalse(d.file_for('partition').exists())
        with self.assertRaisesRegex(ValueError, 'HEAD does not match the pending partition commit'):
            d.prepare(self.proposal('U1,U2'), self.sha)

        # 2. Resumed clean code commit via select() also fails immediately when commit-msg alters the subject.
        self.setUp()
        hooks = self.out / 'hooks'
        hooks.mkdir()
        hook = hooks / 'commit-msg'
        hook.write_text('#!/bin/sh\necho "rewritten subject" > "$1"\n')
        hook.chmod(0o755)
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('u1.txt').write_text('done\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'implement U1,U2')
        d.implemented(dict(status='complete', not_published=True, verification='u1 ok'))
        reviewed = d.begin('code')

        real_store = d.store

        def stop_after_prepare(key, value):
            real_store(key, value)
            if key == 'code-commit' and 'prepare' in value:
                raise KeyboardInterrupt

        with patch.object(d, 'store', side_effect=stop_after_prepare), self.assertRaises(KeyboardInterrupt):
            d.review_action(reviewed, self.report())
        d.git('config', 'core.hooksPath', str(hooks))
        with self.assertRaisesRegex(ValueError, 'commit hook changed reviewed contents; review again'):
            d.select()
        self.assertNotEqual(d.head(), reviewed)
        self.assertEqual(d.git('log', '-1', '--format=%s'), 'rewritten subject')
        with self.assertRaisesRegex(ValueError, 'HEAD does not match the pending code commit'):
            d.implementation_route()

    def test_clean_code_modules_temp_file_recovery_and_rejection(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('u1.txt').write_text('done\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'implement U1,U2')
        d.implemented(dict(status='complete', not_published=True, verification='u1 ok'))
        reviewed = d.begin('code')
        before_modules = self.modules_file.read_bytes()

        real_replace = os.replace

        def stop_replace(src, dst):
            if Path(dst) == self.modules_file:
                raise KeyboardInterrupt
            return real_replace(src, dst)

        with patch.object(os, 'replace', side_effect=stop_replace), self.assertRaises(KeyboardInterrupt):
            d.review_action(reviewed, self.report())

        prep = d.load('code-commit')['prepare']
        tmp = self.modules_file.with_name('.execute-plan-modules-' + prep['modules_id'] + '.tmp')
        self.assertTrue(tmp.is_file())
        self.assertEqual(self.modules_file.read_bytes(), before_modules)
        expected_bytes = tmp.read_bytes()

        # 1. Tampered bytes fail closed without unlinking .tmp.
        tmp.write_bytes(b'tampered-modules-bytes\n')
        with self.assertRaisesRegex(ValueError, 'pending code commit no longer matches'):
            d.code_route()
        self.assertEqual(tmp.read_bytes(), b'tampered-modules-bytes\n')
        self.assertEqual(self.modules_file.read_bytes(), before_modules)
        self.assertEqual(d.head(), reviewed)

        # 2. Dangling symlink fails closed without unlinking .tmp.
        tmp.unlink()
        tmp.symlink_to('missing-target')
        with self.assertRaisesRegex(ValueError, 'pending code commit no longer matches'):
            d.code_route()
        self.assertTrue(tmp.is_symlink())
        self.assertEqual(self.modules_file.read_bytes(), before_modules)
        self.assertEqual(d.head(), reviewed)

        # 3. Extra hardlink fails closed without unlinking .tmp.
        tmp.unlink()
        tmp.write_bytes(expected_bytes)
        extra = self.out / 'extra-hardlink.tmp'
        os.link(tmp, extra)
        self.assertEqual(tmp.stat().st_nlink, 2)
        with self.assertRaisesRegex(ValueError, 'pending code commit no longer matches'):
            d.code_route()
        self.assertTrue(tmp.is_file())
        self.assertEqual(tmp.stat().st_nlink, 2)
        self.assertEqual(self.modules_file.read_bytes(), before_modules)
        self.assertEqual(d.head(), reviewed)
        extra.unlink()

        # 4. Truncated prefix is unlinked and replaced cleanly.
        tmp.write_bytes(expected_bytes[:20])
        self.assertEqual(d.code_route(), 'clean')
        self.assertFalse(tmp.exists())
        self.assertEqual(self.modules_file.read_bytes(), expected_bytes)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), reviewed)
        self.assertEqual(d.dirty(), set())
        self.assertEqual(d.load('modules-state')['modules'][0]['status'], 'completed')

    def test_partition_commit_mismatch_preserves_state(self):
        real_store = d.store

        def stop_after_partition_commit(key, value):
            real_store(key, value)
            if key == 'partition-commit':
                raise KeyboardInterrupt

        with patch.object(d, 'store', side_effect=stop_after_partition_commit), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), self.sha)

        intent = d.load('partition-commit')

        def assert_unchanged(expected_intent):
            self.assertEqual(d.head(), self.sha)
            self.assertEqual(d.dirty(), set())
            self.assertEqual(d.git_paths('diff', '--cached', '--name-only', '-z'), set())
            self.assertFalse(self.modules_file.exists())
            self.assertEqual(d.load('partition-commit'), expected_intent)
            self.assertFalse(d.file_for('partition').exists())
            self.assertFalse(d.file_for('modules-state').exists())

        with self.subTest(case='modules'):
            with self.assertRaisesRegex(ValueError, 'pending partition commit disagrees with current sizing'):
                d.prepare(self.proposal('U1', 'U2'), self.sha)
            assert_unchanged(intent)

        for key, wrong in (
            ('parent', '0' * 40),
            ('reviewed_sha', '0' * 40),
            ('subject', 'unrelated'),
            ('state', 'not-a-dict'),
        ):
            with self.subTest(case=key):
                mutated = {**intent, key: wrong}
                d.store('partition-commit', mutated)
                with self.assertRaisesRegex(ValueError, 'pending partition commit disagrees with current sizing'):
                    d.prepare(self.proposal('U1,U2'), self.sha)
                assert_unchanged(mutated)

        d.store('partition-commit', intent)
        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(d.dirty(), set())
        self.assertTrue(d.file_for('partition').exists())
        self.assertTrue(d.file_for('modules-state').exists())
