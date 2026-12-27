"""Exercise accepted plan journaling and replay against a real disposable Git index."""
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import test_execute_plan as fixture

d = fixture.d


class AcceptedJournalTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    report = fixture.ExecutePlanTest.report
    proposal = fixture.ExecutePlanTest.proposal

    def decide(self, *, edit=True):
        d.begin('plan')
        report = self.report(findings=['scope risk'], decisions=[], missing_tasks=[], prerequisites=[])
        if edit:
            self.plan.write_text(self.plan.read_text() + 'Current retained draft\n')
            report.update(coverage_complete=False, blockers=['reviewer unavailable'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', self.sha, report)
        self.recovery = d.load('recovery')
        ctx = d.acceptance_context()
        self.decision = d.accept_plan(ctx['token'], 'retain this risk', 'Plan owner', 'Assistant')

    @property
    def journal(self):
        return self.plan.with_name(self.plan.stem + '-review.md')

    def verify_landed(self):
        landed = d.head()
        self.assertNotEqual(landed, self.sha)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), self.sha)
        self.assertEqual(d.git('log', '-1', '--format=%s'), 'plan review (plan): accepted_by_human')
        entry = self.journal.read_text()
        self.assertNotIn('No findings.', entry)
        self.assertEqual(entry.count('## plan @'), 1)
        decision = json.loads(next(line for line in entry.splitlines() if line.startswith('    ')))
        self.assertEqual(decision, self.decision)
        self.assertEqual(decision['context']['artifacts']['recovery'], self.recovery)
        self.assertEqual(d.review_receipt('plan', self.sha, None), {'result': 'accepted_by_human'})
        self.assertEqual(d.finish('plan', self.sha, None), 'accepted_by_human')
        self.assertEqual(d.plan_route(), 'accepted_by_human')
        self.assertEqual(d.plan_loop_result(), 'accepted_by_human')
        self.assertEqual(d.sizing_base(), landed)
        self.assertEqual(d.load('recovery'), self.recovery)
        self.assertFalse(d.file_for('clean').exists())
        self.assertEqual(d.head(), landed)

    def test_reentry_from_old_receipt_and_prepare(self):
        self.decide()
        self.assertFalse(self.journal.exists())
        with self.assertRaisesRegex(ValueError, 'reviewed HEAD'):
            d.review_receipt('plan', 'wrong', None)
        d.review_receipt('plan', self.sha, None)
        self.verify_landed()
        d.prepare(self.proposal('U1,U2'), d.sizing_base())
        d.select()
        self.assertEqual(d.implementation_route(), 'implement')

    def test_multiline_partition_requires_integration_review(self):
        d.begin('plan')
        self.plan.write_text('The command format is redeem <code>.\n\n<!--\nplan-modules: U1 U2\n-->\n### U1. API\n[code samples](<code>)\n\n### U2. Migration\n~~~html\n<code>404</code>\n~~~\n')
        ctx = d.acceptance_context()
        d.accept_plan(ctx['token'], 'accept', 'owner', 'agent')
        d.plan_route()
        base = d.sizing_base()
        with self.assertRaisesRegex(ValueError, 'explicit plan-modules'):
            d.prepare(self.proposal('U1,U2'), base)
        d.prepare(self.proposal('U1', 'U2'), base)
        for unit in ('U1', 'U2'):
            self.assertEqual(d.select()['scope'], unit)
            Path(unit).write_text('implemented\n')
            d.git('add', unit)
            d.git('commit', '-qm', 'implement')
            d.implemented(dict(status='complete', not_published=True, verification='checked'))
            d.finish('code', d.begin('code'), self.report())
            d.advance(unit)
        self.assertEqual(d.final_scope(), 'required')

    def test_code_recovery_after_acceptance(self):
        self.decide()
        d.plan_route()
        d.prepare(self.proposal('U1,U2'), d.sizing_base())
        d.select()
        Path('feature').write_text('implementation\n')
        d.git('add', 'feature')
        d.git('commit', '-qm', 'implement')
        d.implemented(dict(status='complete', not_published=True, verification='checked'))
        sha = d.begin('code')
        fresh = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, fresh | {'missing_tasks': ['offline']})
        d.supply_review(d.recovery_context(), fresh)
        self.assertEqual(d.review_receipt('code', sha, fresh)['summary'], fresh['summary'])

    def test_changed_draft_after_acceptance(self):
        self.decide()
        draft = self.plan.read_bytes()
        self.plan.write_bytes(draft + b'not accepted\n')
        with self.assertRaisesRegex(ValueError, 'preserve.*restore'):
            d.plan_route()
        self.assertFalse(self.journal.exists())
        self.assertEqual(d.head(), self.sha)
        self.plan.write_bytes(draft)
        self.assertEqual(d.plan_route(), 'accepted_by_human')

    def test_reentry_from_finish_with_outstanding_unchanged_findings(self):
        self.decide(edit=False)
        self.assertIn('outstanding', self.recovery['reason'])
        d.finish('plan', self.sha, {})
        self.verify_landed()

    def interrupt(self, boundary):
        self.decide()
        real_store, real_git = d.store, d.git

        def store(key, value):
            if key == 'acceptance-commit' and boundary == 'before prepare':
                raise KeyboardInterrupt
            real_store(key, value)
            if key == 'acceptance-commit' and boundary == 'after prepare':
                raise KeyboardInterrupt

        def git(*args):
            value = real_git(*args)
            if (args == ('--literal-pathspecs', 'add', '--', str(self.plan)) and boundary == 'after plan stage' or
                    args[0] == 'commit' and boundary == 'landed'):
                raise KeyboardInterrupt
            return value

        with patch.object(d, 'store', store), patch.object(d, 'git', git), self.assertRaises(KeyboardInterrupt):
            d.plan_route()

    def check_replay(self, boundary):
        self.interrupt(boundary)
        d.plan_route()
        self.verify_landed()

    def test_interrupted_journal_publication(self):
        self.decide()
        link = d.os.link

        def interrupt(src, dst):
            self.assertEqual(Path(dst), self.journal)
            self.assertEqual(Path(src).parent, self.journal.parent)
            self.assertFalse(self.journal.exists())
            self.assertIn('accepted_by_human', Path(src).read_text())
            link(src, dst)
            raise KeyboardInterrupt

        with patch.object(d.os, 'link', interrupt), self.assertRaises(KeyboardInterrupt):
            d.plan_route()
        d.plan_route()
        self.verify_landed()

    def test_before_prepare(self):
        self.check_replay('before prepare')

    def test_after_prepare(self):
        self.check_replay('after prepare')

    def test_after_plan_stage(self):
        self.check_replay('after plan stage')

    def test_after_commit(self):
        self.check_replay('landed')

    def test_filter_drift_before_stage(self):
        self.interrupt('after prepare')
        Path('.git/info/attributes').write_text(f'{self.plan} filter=strip\n')
        d.git('config', 'filter.strip.clean', "sed '/^Current/d'")
        with self.assertRaisesRegex(ValueError, 'staging changed'):
            d.plan_route()
        self.assertEqual(d.head(), self.sha)
        self.assertFalse(self.journal.exists())

    def test_unrelated_stage_during_plan_add_not_captured(self):
        self.decide()
        real_git = d.git

        def stage_other(*args):
            if args == ('--literal-pathspecs', 'add', '--', str(self.plan)):
                Path('unrelated').write_text('not authorized')
                real_git('add', 'unrelated')
            return real_git(*args)

        with patch.object(d, 'git', stage_other), self.assertRaisesRegex(ValueError, 'unexpected index') as cm:
            d.plan_route()
        self.assertIn('inspect git status before continuing:', str(cm.exception))
        self.assertEqual(d.head(), self.sha)
        self.assertEqual(d.git('show', ':unrelated'), 'not authorized')
        self.assertFalse(self.journal.exists())

    def test_equivalent_json_rewrite_after_prepare_is_not_the_bound_evidence(self):
        self.interrupt('after prepare')
        with d.file_for('recovery').open('a') as f:
            f.write('\n')
        with self.assertRaisesRegex(ValueError, 'evidence changed: recovery'):
            d.plan_route()
        self.assertFalse(self.journal.exists())
        self.assertEqual(d.head(), self.sha)

    def test_rejected_hook_is_not_retried(self):
        self.decide()
        hooks = self.out / 'hooks'
        hooks.mkdir()
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\necho rejected >> "$0.count"\nexit 1\n')
        hook.chmod(0o755)
        d.git('config', 'core.hooksPath', str(hooks))
        with self.assertRaisesRegex(ValueError, 'inspect git status before continuing:') as cm:
            d.plan_route()
        self.assertIsInstance(cm.exception.__cause__, d.subprocess.CalledProcessError)
        with self.assertRaisesRegex(ValueError, 'Do not retry automatically'):
            d.plan_route()
        self.assertEqual(Path(str(hook) + '.count').read_text(), 'rejected\n')
        self.assertEqual(d.head(), self.sha)

    def test_stale_evidence_preserved_before_egress(self):
        self.decide()
        changed = self.recovery | {'generation': 'new evidence'}
        d.store('recovery', changed)
        self.assertEqual(d.acceptance_context()['artifacts']['recovery'], changed)
        tree = d.git('write-tree')
        with self.assertRaisesRegex(ValueError, 'preserve.*restore'):
            d.review_receipt('plan', self.sha, None)
        self.assertEqual(d.load('recovery'), changed)
        self.assertEqual(d.git('write-tree'), tree)
        self.assertFalse(self.journal.exists())
