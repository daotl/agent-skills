"""Interrupt plan journaling at each durable boundary in a disposable real Git worktree."""
from pathlib import Path
import unittest
from unittest.mock import patch

import test_execute_plan as fixture

d = fixture.d


class PlanPrecommitTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    finish_plan = fixture.ExecutePlanTest.finish_plan
    report = fixture.ExecutePlanTest.report

    def interrupted(self, boundary, findings=False):
        sha = d.begin('plan')
        if findings:
            self.plan.write_text('reviewed draft\n')
        journal = self.plan.with_name(self.plan.stem + '-review.md')
        store, git = d.store, d.git

        def stop_store(key, value):
            if key == 'plan-commit' and boundary == 'before prepare':
                raise KeyboardInterrupt
            store(key, value)
            if key == 'plan-commit' and 'prepare' in value and boundary == 'after prepare':
                raise KeyboardInterrupt

        def stop_git(*args):
            stage = args == ('--literal-pathspecs', 'add', '--', str(journal))
            if stage and boundary == 'after append' or args[0] == 'commit' and boundary == 'before commit':
                raise KeyboardInterrupt
            value = git(*args)
            if stage and boundary == 'after stage' or args[0] == 'commit' and boundary == 'after commit':
                raise KeyboardInterrupt
            return value

        with patch.object(d, 'store', stop_store), patch.object(d, 'git', stop_git), self.assertRaises(KeyboardInterrupt):
            self.finish_plan(sha, self.report(findings=['draft finding'] if findings else []))
        return journal

    def test_before_prepare_has_no_journal_effects(self):
        journal = self.interrupted('before prepare')
        self.assertFalse(journal.exists())
        self.assertFalse(d.dirty())
        self.assertEqual(d.plan_route(), 'review')

    def clean_replay(self, boundary):
        journal = self.interrupted(boundary)
        self.assertEqual(d.plan_route(), 'clean')
        self.assertEqual(d.plan_route(), 'clean')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(journal.read_text().count('## plan @'), 1)

    proposal = fixture.ExecutePlanTest.proposal

    def test_bad_prepare_result_does_not_mutate_journal_or_index(self):
        journal = self.interrupted('after prepare')
        intent = d.load('plan-commit')
        tree = d.git('write-tree')
        for change in ({'result': 'again'}, {'result': 'unknown'}, {'subject': 'other'}):
            with self.subTest(change=change):
                d.store('plan-commit', intent | change)
                with self.assertRaisesRegex(ValueError, 'result or subject'):
                    d.plan_route()
                self.assertFalse(journal.exists())
                self.assertEqual(d.git('write-tree'), tree)
                self.assertEqual(d.head(), self.sha)

    def test_bad_landed_result_keeps_intent(self):
        self.interrupted('after commit', findings=True)
        intent = d.load('plan-commit')
        for result in ('clean', 'unknown'):
            d.store('plan-commit', intent | {'result': result})
            with self.assertRaisesRegex(ValueError, 'result or subject'):
                d.plan_route()
            self.assertEqual(d.load('plan-commit')['result'], result)

    def enable_clean_filter(self):
        Path('.git/info/attributes').write_text(f'{self.plan} filter=strip\n')
        d.git('config', 'filter.strip.clean', "sed '/^HIDDEN/d'")

    def test_filter_equivalent_edit_invalidates_review_receipt(self):
        self.enable_clean_filter()
        sha = d.begin('plan')
        self.plan.write_text('reviewed draft\n')
        report = d.review_receipt('plan', sha, self.report(findings=['edit']))
        self.plan.write_text('reviewed draft\nHIDDEN unreviewed instruction\n')
        self.assertEqual(d.load('plan-start')['blob'], d.git('hash-object', '--', str(self.plan)))
        with self.assertRaisesRegex(ValueError, 'draft changed'):
            d.finish('plan', sha, report)
        self.assertFalse(d.file_for('plan-commit').exists())

    def test_filter_hidden_text_blocks_clean_replay_sizing_and_implementation(self):
        self.enable_clean_filter()
        self.finish_plan(d.begin('plan'), self.report())
        base = d.sizing_base()
        proposal = self.proposal('U1,U2')
        original = self.plan.read_text()
        self.plan.write_text(original + 'HIDDEN extra instruction\n')
        self.assertFalse(d.dirty())
        for gate in (d.plan_route, d.sizing_base, lambda: d.prepare(proposal, base)):
            with self.subTest(gate=gate), self.assertRaisesRegex(ValueError, 'working plan text'):
                gate()
        self.assertEqual(d.head(), base)
        self.plan.write_text(original)
        d.prepare(proposal, base)
        partition_sha = d.head()
        d.select()
        self.plan.write_text(original + 'HIDDEN extra instruction\n')
        self.assertFalse(d.dirty())
        for gate in (lambda: d.prepare(proposal, base), d.implementation_route):
            with self.subTest(gate=gate), self.assertRaisesRegex(ValueError, 'working plan text'):
                gate()
        self.assertEqual(d.head(), partition_sha)

    def test_filtered_plan_during_code_review_is_not_accepted(self):
        self.enable_clean_filter()
        _, sha = fixture.ExecutePlanTest.start_review(self)
        self.plan.write_text(self.plan.read_text() + 'HIDDEN unreviewed instruction\n')
        self.assertFalse(d.dirty())
        for gate in (lambda: d.begin('code'), lambda: d.review_receipt('code', sha, self.report()),
                     lambda: d.finish('code', sha, self.report())):
            with self.subTest(gate=gate), self.assertRaisesRegex(ValueError, 'working plan text'):
                gate()
        self.assertEqual(d.head(), sha)

    def test_crlf_checkout_is_canonical(self):
        Path('.git/info/attributes').write_text(f'{self.plan} text eol=crlf\n')
        self.plan.write_bytes(self.plan.read_bytes().replace(b'\n', b'\r\n'))
        self.finish_plan(d.begin('plan'), self.report())
        self.assertEqual(d.plan_route(), 'clean')
        d.prepare(self.proposal('U1,U2'), d.sizing_base())
        d.select()
        self.assertEqual(d.implementation_route(), 'implement')

    @unittest.skipUnless(d.shutil.which('ssh-keygen'), 'requires ssh-keygen for Git SSH signing')
    def test_signature_display_does_not_pollute_commit_metadata(self):
        key = self.out / 'test-key'
        d.subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(key)], check=True)
        signers = self.out / 'allowed-signers'
        signers.write_text('tester ' + key.with_suffix('.pub').read_text())
        for setting, value in [('gpg.format', 'ssh'), ('user.signingkey', str(key)),
                               ('gpg.ssh.allowedSignersFile', str(signers)), ('commit.gpgsign', 'true'),
                               ('log.showSignature', 'true')]:
            d.git('config', setting, value)
        self.finish_plan(d.begin('plan'), self.report())
        self.assertEqual(d.plan_route(), 'clean')
        d.prepare(self.proposal('U1,U2'), d.sizing_base())
        d.select()
        Path('feature').write_text('implementation\n')
        d.git('add', 'feature')
        d.git('commit', '-qm', 'implement')
        with patch.object(d, 'verify'):
            self.assertEqual(d.finish('code', d.begin('code'), self.report()), 'clean')
        self.assertEqual(d.code_route(), 'clean')

    def test_after_prepare(self):
        self.clean_replay('after prepare')

    def test_after_append(self):
        self.clean_replay('after append')

    def test_after_staging(self):
        self.clean_replay('after stage')

    def test_ambiguous_attempt_requires_manual_exact_commit(self):
        journal = self.interrupted('before commit')
        with self.assertRaisesRegex(ValueError, 'inspect git status'):
            d.plan_route()
        self.assertEqual(d.head(), self.sha)
        intent = d.load('plan-commit')
        self.assertEqual(d.git('write-tree'), intent['tree'])
        d.git('commit', '-qs', '-m', intent['subject'])
        self.assertEqual(d.plan_route(), 'clean')
        self.assertEqual(journal.read_text().count('## plan @'), 1)

    def test_interrupted_landed_again_is_consumed_once(self):
        journal = self.interrupted('after commit', findings=True)
        landed = d.head()
        self.assertEqual(d.plan_route(), 'review')
        self.assertEqual(d.plan_route(), 'review')
        self.assertEqual(d.begin('plan'), landed)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(journal.read_text().count('## plan @'), 1)
        self.assertEqual(self.plan.read_text(), 'reviewed draft\n')

    def test_reject_drift_without_overwriting_it(self):
        journal = self.interrupted('after append', findings=True)
        good = journal.read_bytes()
        journal.write_text('manual work')
        with self.assertRaisesRegex(ValueError, 'no longer matches'):
            d.plan_route()
        self.assertEqual(journal.read_text(), 'manual work')
        d.git('add', '--', str(journal))
        journal.write_bytes(good)
        tree = d.git('write-tree')
        with self.assertRaisesRegex(ValueError, 'no longer matches'):
            d.plan_route()
        self.assertEqual(d.git('write-tree'), tree)
        self.assertEqual(journal.read_bytes(), good)
        self.assertEqual(d.head(), self.sha)

    def test_staged_unrelated_change_and_changed_draft_are_preserved(self):
        journal = self.interrupted('after stage', findings=True)
        staged = d.git('write-tree')
        self.plan.write_text('manual draft')
        with self.assertRaisesRegex(ValueError, 'no longer matches'):
            d.plan_route()
        self.assertEqual(self.plan.read_text(), 'manual draft')
        self.assertEqual(d.git('write-tree'), staged)
        self.plan.write_text('reviewed draft\n')
        Path('unrelated').write_text('manual file')
        d.git('add', 'unrelated')
        staged = d.git('write-tree')
        with self.assertRaisesRegex(ValueError, 'no longer matches'):
            d.plan_route()
        self.assertEqual(d.git('write-tree'), staged)
        self.assertEqual(d.git('show', ':unrelated'), 'manual file')
        self.assertEqual(journal.read_text().count('## plan @'), 1)
        self.assertEqual(d.head(), self.sha)

    def test_existing_journal_round_after_stage(self):
        self.interrupted('after commit', findings=True)
        self.assertEqual(d.plan_route(), 'review')
        journal = self.interrupted('after stage')
        expected = journal.read_bytes()
        self.assertEqual(d.plan_route(), 'clean')
        self.assertEqual(journal.read_bytes(), expected)
        self.assertEqual(journal.read_text().count('## plan @'), 2)

    def test_rejected_hook_not_retried(self):
        hooks = self.out / 'hooks'
        hooks.mkdir()
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\necho rejected >> "$0.count"\nexit 1\n')
        hook.chmod(0o755)
        d.git('config', 'core.hooksPath', str(hooks))
        with self.assertRaisesRegex(ValueError, 'git status'):
            self.finish_plan(d.begin('plan'), self.report())
        with self.assertRaisesRegex(ValueError, 'inspect git status'):
            d.plan_route()
        self.assertEqual(Path(str(hook) + '.count').read_text(), 'rejected\n')
        self.assertEqual(d.head(), self.sha)
