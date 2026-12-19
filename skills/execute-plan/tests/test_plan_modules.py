"""Tests for the Git-tracked <name>-plan-modules.md companion file."""
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fixture_env import finish_code

import test_execute_plan as fixture

d = fixture.d


class PlanModulesTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    finish_plan = fixture.ExecutePlanTest.finish_plan
    report = fixture.ExecutePlanTest.report
    proposal = fixture.ExecutePlanTest.proposal

    @property
    def modules_file(self):
        return Path('docs/dev/plans/feature-plan-modules.md')

    def test_multi_module_lifecycle_records_partition_completions_and_whole_plan_separately(self):
        self.plan.write_text(
            '### U1. Schema\n### U2. Service\n### U3. Handler\n### U4. Docs\n### U5. Repository\n'
        )
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'five-unit plan')
        rev = d.head()
        os.environ['INPUTS_REV'] = rev
        d.git('switch', '-qc', d.branch(self.plan, rev))
        d.init()
        self.finish_plan(d.begin('plan'), self.report())
        reviewed_plan_sha = d.sizing_base()

        sizing = {
            'modules': [
                {'refs': ['U1'], 'reason': 'Base schema primitives', 'acceptance': 'Schema tests pass'},
                {'refs': ['U5'], 'reason': 'Storage layer depends on U1', 'acceptance': 'Repo tests pass'},
                {'refs': ['U2'], 'reason': 'Service logic on U5', 'acceptance': 'Service tests pass'},
                {'refs': ['U3'], 'reason': 'HTTP layer on U2', 'acceptance': 'Handler tests pass'},
                {'refs': ['U4'], 'reason': 'User docs after API stabilizes', 'acceptance': 'Docs checks pass'},
            ]
        }
        d.prepare(sizing, reviewed_plan_sha)
        partition_sha = d.head()
        self.assertEqual(d.git('rev-parse', 'HEAD^'), reviewed_plan_sha)
        self.assertEqual(d.git('log', '-1', '--format=%s'), 'plan modules: record partition')
        self.assertEqual(d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines(), [str(self.modules_file)])
        self.assertEqual(d.git('diff', reviewed_plan_sha, partition_sha, '--', str(self.plan)), '')
        self.assertFalse(any(p.endswith('.json') for p in d.git('ls-files').splitlines()))

        doc = self.modules_file.read_text()
        self.assertIn(f'- Plan commit: `{reviewed_plan_sha}`', doc)
        self.assertIn(f'- Approved commit: `{rev}`', doc)
        self.assertIn(f'- Archon run: `{self.out.name}`', doc)
        self.assertIn('- Order: U1 → U5 → U2 → U3 → U4', doc)
        self.assertIn('- Whole-plan acceptance: Pending', doc)
        self.assertIn('- Reason: Base schema primitives', doc)
        self.assertIn('- Acceptance: Schema tests pass', doc)
        self.assertEqual(doc.count('- Status: Pending'), 6)  # 5 modules + whole-plan acceptance

        # Module U1: initial implementation does NOT mark U1 completed.
        d.select()
        Path('u1.txt').write_text('v1\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'implement U1')
        d.implemented(dict(status='complete', not_published=True, verification='pytest test_u1.py: 5 passed'))
        self.assertEqual(self.modules_file.read_text(), doc)

        # Findings round does NOT mark U1 completed either.
        first_sha = d.begin('code')
        Path('u1.txt').write_text('v2\n')
        self.assertEqual(
            finish_code(d, first_sha, self.report(findings=['fix edge case']), 'fixed edge case; pytest test_u1.py: 6 passed'),
            'again',
        )
        self.assertEqual(self.modules_file.read_text(), doc)
        self.assertEqual(
            d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines(),
            ['docs/dev/plans/feature-code-review.md', 'u1.txt'],
        )

        # Closing zero-finding review atomically updates code-review.md and plan-modules.md together.
        u1_reviewed = d.begin('code')
        self.assertEqual(d.review_action(u1_reviewed, self.report()), 'clean')
        self.assertEqual(
            set(d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()),
            {'docs/dev/plans/feature-code-review.md', str(self.modules_file)},
        )
        doc_after_u1 = self.modules_file.read_text()
        self.assertEqual(doc_after_u1.count('- Status: Completed'), 1)
        self.assertIn(f'- Reviewed commit: `{u1_reviewed}`', doc_after_u1)
        self.assertIn('reported: fixed edge case; pytest test_u1.py: 6 passed', doc_after_u1)
        self.assertIn(f'(./feature-code-review.md#u1--{u1_reviewed})', doc_after_u1)
        self.assertIn('- Whole-plan acceptance: Pending', doc_after_u1)
        self.assertEqual(d.advance('U1'), 'again')

        # Finish remaining 4 modules.
        for unit in ('U5', 'U2', 'U3', 'U4'):
            d.select()
            target = Path(f'{unit.lower()}.txt')
            target.write_text(f'{unit}\n')
            d.git('add', str(target))
            d.git('commit', '-qm', f'implement {unit}')
            d.implemented(dict(status='complete', not_published=True, verification=f'{unit} checks green'))
            reviewed = d.begin('code')
            self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
            expected_adv = 'done' if unit == 'U4' else 'again'
            self.assertEqual(d.advance(unit), expected_adv)

        # All 5 modules are completed, yet whole-plan acceptance MUST still be Pending!
        doc_before_final = self.modules_file.read_text()
        self.assertEqual(doc_before_final.count('- Status: Completed'), 5)
        self.assertIn('- Whole-plan acceptance: Pending', doc_before_final)
        self.assertIn('- Status: Pending (integration review required after all modules complete)', doc_before_final)

        # Whole-plan integration review: findings round keeps whole-plan acceptance Pending.
        self.assertEqual(d.final_scope(), 'required')
        final_first = d.begin('code')
        modules = d.load('modules-state')
        d.file_for('modules-state').unlink()
        with self.assertRaisesRegex(ValueError, 'restore.*modules-state'):
            d.workflow_stage('code_review')
        d.store('modules-state', modules)
        self.assertIn('synthetic Git fixture files', d.workflow_stage('code_review'))
        patch_text = (self.out / 'execute-plan-review.diff').read_text()
        self.assertNotIn('feature-code-review.md', patch_text)
        self.assertNotIn('feature-plan-modules.md', patch_text)
        Path('u4.txt').write_text('U4 integrated\n')
        self.assertEqual(
            finish_code(d, final_first, self.report(findings=['align U4']), 'aligned U4; full integration suite green'),
            'again',
        )
        self.assertIn('- Whole-plan acceptance: Pending', self.modules_file.read_text())

        # Whole-plan closing clean review records Passed with reviewed SHA, verification and log link.
        final_reviewed = d.begin('code')
        self.assertEqual(d.review_action(final_reviewed, self.report()), 'clean')
        self.assertEqual(
            set(d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()),
            {'docs/dev/plans/feature-code-review.md', str(self.modules_file)},
        )
        final_doc = self.modules_file.read_text()
        self.assertIn('- Whole-plan acceptance: Passed', final_doc)
        self.assertIn('### Whole-plan acceptance\n\n- Status: Passed\n', final_doc)
        self.assertIn(f'- Reviewed commit: `{final_reviewed}`', final_doc)
        self.assertIn('reported: aligned U4; full integration suite green', final_doc)
        self.assertIn(f'(./feature-code-review.md#final-plan--{final_reviewed})', final_doc)

    def test_single_module_closes_module_and_whole_plan_together(self):
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('[[verify]]\npaths = ["*.txt"]\nrun = ["git", "rev-parse", "--verify", "HEAD"]\n')
        d.git('add', d.CONFIG)
        d.git('commit', '-qm', 'add verify rule')
        rev = d.head()
        os.environ['INPUTS_REV'] = rev
        d.git('switch', '-qc', d.branch(self.plan, rev))
        d.init()

        d.prepare(self.proposal('U1,U2'), rev)
        doc = self.modules_file.read_text()
        self.assertIn('- Order: U1,U2', doc)
        self.assertIn('- Status: Pending (covered by single-module whole-plan review)', doc)

        d.select()
        Path('single.txt').write_text('ok\n')
        d.git('add', 'single.txt')
        d.git('commit', '-qm', 'implement')
        d.implemented(dict(status='complete', not_published=True, verification='unit tests passed'))
        reviewed = d.begin('code')
        self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
        self.assertEqual(d.advance('U1,U2'), 'done')
        self.assertEqual(d.final_scope(), 'skip')

        final_doc = self.modules_file.read_text()
        self.assertIn('- Whole-plan acceptance: Passed', final_doc)
        self.assertIn('- Status: Passed (covered by single-module review)', final_doc)
        self.assertIn('`git diff --check`, `git rev-parse --verify HEAD`', final_doc)
        self.assertIn('reported: unit tests passed', final_doc)
        self.assertEqual(final_doc.count(f'(./feature-code-review.md#u1u2--{reviewed})'), 3)  # table + module + whole-plan

    def test_partition_replay_after_landed_commit_and_rejected_hook(self):
        real_store = d.store

        def stop_after_commit(key, value):
            if key == 'partition':
                raise KeyboardInterrupt
            real_store(key, value)

        with patch.object(d, 'store', side_effect=stop_after_commit), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), self.sha)
        landed = d.head()
        self.assertNotEqual(landed, self.sha)
        self.assertFalse(d.file_for('partition').exists())
        # Replay recovers the landed partition commit without duplicating it.
        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.head(), landed)
        self.assertEqual(d.load('partition')['partition_sha'], landed)
        self.assertEqual(d.load('partition')['reviewed_sha'], self.sha)
        self.assertEqual(d.select()['base'], landed)

    def test_rejected_hook_on_partition_commit_is_not_retried(self):
        hooks = self.out / 'hooks'
        hooks.mkdir()
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\necho rejected >> "$0.count"\nexit 1\n')
        hook.chmod(0o755)
        d.git('config', 'core.hooksPath', str(hooks))
        with self.assertRaisesRegex(ValueError, 'git status'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.head(), self.sha)
        self.assertFalse(d.file_for('partition').exists())
        with self.assertRaisesRegex(ValueError, 'Do not retry automatically'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(Path(str(hook) + '.count').read_text(), 'rejected\n')

    def test_clean_commit_replay_restores_modules_state(self):
        d.prepare(self.proposal('U1', 'U2'), self.sha)
        d.select()
        Path('u1.txt').write_text('done\n')
        d.git('add', 'u1.txt')
        d.git('commit', '-qm', 'u1')
        d.implemented(dict(status='complete', not_published=True, verification='u1 ok'))
        reviewed = d.begin('code')

        real_commit = d.commit_review

        def interrupt(*args, **kwargs):
            real_commit(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(d, 'commit_review', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            d.finish('code', reviewed, self.report())
        # State artifact has not advanced yet, but HEAD already has the closing commit.
        self.assertEqual(d.load('modules-state')['modules'][0]['status'], 'pending')
        self.assertEqual(d.code_route(), 'clean')
        self.assertEqual(d.load('modules-state')['modules'][0]['status'], 'completed')
        self.assertEqual(d.advance('U1'), 'again')
        # Second module can now update the file cleanly using the restored modules-state.
        d.select()
        Path('u2.txt').write_text('done\n')
        d.git('add', 'u2.txt')
        d.git('commit', '-qm', 'u2')
        d.finish('code', d.begin('code'), self.report())
        self.assertEqual(d.load('modules-state')['modules'][1]['status'], 'completed')

    def test_tampered_or_filtered_modules_file_fails_closed(self):
        # Destructive clean filter on *-plan-modules.md blocks partition commit before writing.
        Path('.git/info/attributes').write_text('*-plan-modules.md filter=empty\n')
        d.git('config', 'filter.empty.clean', "sed -e 'd'")
        with self.assertRaisesRegex(ValueError, 'module status evidence'):
            d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.head(), self.sha)
        self.assertFalse(self.modules_file.exists())

        # Remove filter and commit partition normally; implementer cannot modify *-plan-modules.md.
        Path('.git/info/attributes').unlink()
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('work.txt').write_text('ok\n')
        d.git('add', 'work.txt')
        d.git('commit', '-qm', 'implement')
        clean_impl = d.head()
        d.implemented(dict(status='complete', not_published=True, verification='ok'))
        reviewed = d.begin('code')

        # Clean filter hiding a working-tree edit to *-plan-modules.md fails closed in prepare_update.
        original_modules = self.modules_file.read_text()
        Path('.git/info/attributes').write_text('*-plan-modules.md filter=hide\n')
        d.git('config', 'filter.hide.clean', "sed -e '/^HIDDEN$/d'")
        self.modules_file.write_text(original_modules + 'HIDDEN\n')
        self.assertEqual(d.dirty(), set())
        with self.assertRaisesRegex(ValueError, 'working modules file differs from committed state'):
            d.review_action(reviewed, self.report())
        self.assertEqual(d.head(), reviewed)
        Path('.git/info/attributes').unlink()
        self.modules_file.write_text(original_modules)

        # Out-of-band committed edit to *-plan-modules.md fails closed in both implemented() and prepare_update().
        self.modules_file.write_text(original_modules + 'manual edit\n')
        d.git('add', str(self.modules_file))
        d.git('commit', '-qm', 'illegal edit')
        tampered = d.head()
        self.assertNotEqual(tampered, clean_impl)
        with self.assertRaisesRegex(ValueError, 'protected|workflow/plan artifacts'):
            d.implemented(dict(status='complete', not_published=True, verification='ok'))
        self.assertEqual(d.begin('code'), tampered)
        with self.assertRaisesRegex(ValueError, 'committed modules file differs from recorded run state'):
            d.finish('code', tampered, self.report())
        self.assertEqual(d.head(), tampered)

    def test_verification_write_order_and_missing_metadata_reruns_checks(self):
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('[[verify]]\npaths = ["*.txt"]\nrun = ["git", "rev-parse", "--verify", "HEAD"]\n')
        d.git('add', d.CONFIG)
        d.git('commit', '-qm', 'add verify rule')
        rev = d.head()
        os.environ['INPUTS_REV'] = rev
        d.git('switch', '-qc', d.branch(self.plan, rev))
        d.init()

        d.prepare(self.proposal('U1,U2'), rev)
        d.select()
        Path('single.txt').write_text('ok\n')
        d.git('add', 'single.txt')
        d.git('commit', '-qm', 'implement')

        written = []
        real_store = d.store

        def record_store(key, value):
            written.append(key)
            real_store(key, value)

        with patch.object(d, 'store', side_effect=record_store):
            d.implemented(dict(status='complete', not_published=True, verification='unit tests passed'))
        self.assertLess(written.index('verification'), written.index('verified'))

        # Simulate a missing verification artifact while verified still points to HEAD:
        # finish() must re-run configured checks rather than recording only git diff --check.
        d.file_for('verification').unlink()
        reviewed = d.begin('code')
        written.clear()
        with patch.object(d, 'store', side_effect=record_store):
            self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
        self.assertLess(written.index('verification'), written.index('verified'))
        final_doc = self.modules_file.read_text()
        self.assertIn('`git diff --check`, `git rev-parse --verify HEAD`', final_doc)

    def test_second_run_on_revised_plan_preserves_previous_run_history(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        Path('a.txt').write_text('run1\n')
        d.git('add', 'a.txt')
        d.git('commit', '-qm', 'run1')
        d.implemented(dict(status='complete', not_published=True, verification='run1 ok'))
        run1_reviewed = d.begin('code')
        d.review_action(run1_reviewed, self.report())
        run1_doc = self.modules_file.read_text()

        # Approve a revised plan on top of Run 1's history.
        d.git('switch', '-qc', 'revised')
        self.plan.write_text('### U1. One\n### U2. Two\n### U3. Three\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'revise plan')
        rev2 = d.head()
        os.environ['INPUTS_REV'] = rev2
        d.git('switch', '-qc', d.branch(self.plan, rev2))
        run2_dir = self.out / 'run-two'
        run2_dir.mkdir()
        os.environ['ARTIFACTS_DIR'] = str(run2_dir)
        d.init()

        d.prepare(self.proposal('U1', 'U2,U3'), rev2)
        doc2 = self.modules_file.read_text()
        self.assertTrue(doc2.startswith(run1_doc))
        self.assertIn(f'## Run `{self.out.name}`', doc2)
        self.assertIn('## Run `run-two`', doc2)
        self.assertIn('- Order: U1 → U2,U3', doc2)

        # Completing a module in Run 2 updates only Run 2's section and leaves Run 1 untouched.
        d.select()
        Path('b.txt').write_text('run2\n')
        d.git('add', 'b.txt')
        d.git('commit', '-qm', 'run2 u1')
        d.finish('code', d.begin('code'), self.report())
        doc2_after = self.modules_file.read_text()
        self.assertTrue(doc2_after.startswith(run1_doc))
        self.assertEqual(doc2_after[len(run1_doc):].count('- Status: Completed'), 1)

    def test_partition_commit_closes_plan_acceptance(self):
        d.begin('plan')
        self.finish_plan(self.sha, self.report())
        base = d.sizing_base()

        real_store = d.store

        def stop_after_partition_commit(key, value):
            real_store(key, value)
            if key == 'partition-commit':
                raise KeyboardInterrupt

        with patch.object(d, 'store', side_effect=stop_after_partition_commit), self.assertRaises(KeyboardInterrupt):
            d.prepare(self.proposal('U1,U2'), base)
        self.assertTrue(d.file_for('partition-commit').exists())
        self.assertFalse(d.file_for('partition').exists())
        self.assertFalse(d.file_for('modules-state').exists())
        self.assertFalse(d.file_for('completed').exists())
        with self.assertRaisesRegex(ValueError, 'no longer active'):
            d.acceptance_context()

        # Completing the interrupted partition commit keeps plan acceptance closed.
        d.prepare(self.proposal('U1,U2'), base)
        self.assertTrue(d.file_for('partition').exists())
        self.assertTrue(d.file_for('modules-state').exists())
        with self.assertRaisesRegex(ValueError, 'no longer active'):
            d.acceptance_context()

    def test_markdown_escaping_and_clean_whitespace_for_special_deliverables(self):
        self.plan.write_text('Deliver API | `v2` and migration.\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'unnumbered')
        rev = d.head()
        os.environ['INPUTS_REV'] = rev
        d.git('switch', '-qc', d.branch(self.plan, rev))
        d.init()
        d.prepare({
            'modules': [
                {'refs': ['API | `v2`'], 'reason': 'Core  \nAPI  ', 'acceptance': 'Tests  \npass  '},
            ]
        }, rev)
        doc = self.modules_file.read_text()
        self.assertIn(r'`` API \| `v2` ``', doc)
        self.assertTrue(all(not line.endswith((' ', '\t')) for line in doc.splitlines()))

    def test_existing_crlf_modules_file_with_autocrlf_and_clean_filter(self):
        prior_crlf = b'# feature-plan.md -- Modules\r\n\r\n## Run `prior`\r\n\r\n- Status: Completed\r\n'
        prior_review_crlf = b'\r\n## prior @ 0000000\r\n\r\nPrior review.\r\n\r\nNo findings.\r\n'

        for mode in ('autocrlf-true', 'autocrlf-input', 'clean-filter'):
            with self.subTest(mode=mode):
                self.setUp()
                code_review = Path('docs/dev/plans/feature-code-review.md')
                self.modules_file.write_bytes(prior_crlf)
                code_review.write_bytes(prior_review_crlf)
                os.utime(self.modules_file, (1_700_000_000, 1_700_000_000))
                os.utime(code_review, (1_700_000_000, 1_700_000_000))
                d.git('add', str(self.modules_file), str(code_review))
                d.git('commit', '-qm', 'seed crlf modules and code review files')
                rev = d.head()
                os.environ['INPUTS_REV'] = rev
                d.git('switch', '-qc', d.branch(self.plan, rev))
                d.init()
                if mode == 'autocrlf-true':
                    d.git('config', 'core.autocrlf', 'true')
                elif mode == 'autocrlf-input':
                    d.git('config', 'core.autocrlf', 'input')
                else:
                    Path('.git/info/attributes').write_text(
                        '*-plan-modules.md filter=crlf2lf\n*-code-review.md filter=crlf2lf\n'
                    )
                    d.git('config', 'filter.crlf2lf.clean', "tr -d '\\r'")

                d.prepare(self.proposal('U1', 'U2'), rev)
                partition_sha = d.head()
                self.assertEqual(d.git('rev-parse', 'HEAD^'), rev)
                self.assertEqual(d.dirty(), set())

                expected_prefix = prior_crlf.replace(b'\r\n', b'\n') if mode == 'clean-filter' else prior_crlf
                expected_review_prefix = (
                    prior_review_crlf.replace(b'\r\n', b'\n') if mode == 'clean-filter' else prior_review_crlf
                )
                state = d.load('modules-state')
                self.assertEqual(state['prefix_len'], len(expected_prefix))

                for unit in ('U1', 'U2'):
                    d.select()
                    target = Path(f'{unit.lower()}.txt')
                    target.write_text(f'{unit}\n')
                    d.git('add', str(target))
                    d.git('commit', '-qm', f'implement {unit}')
                    d.implemented(dict(status='complete', not_published=True, verification=f'{unit} ok'))
                    reviewed = d.begin('code')
                    self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
                    self.assertEqual(d.advance(unit), 'done' if unit == 'U2' else 'again')

                self.assertEqual(d.final_scope(), 'required')
                final_reviewed = d.begin('code')
                self.assertEqual(d.review_action(final_reviewed, self.report()), 'clean')
                committed = d.subprocess.check_output(['git', 'cat-file', 'blob', f'HEAD:{self.modules_file}'])
                self.assertTrue(committed.startswith(expected_prefix))
                self.assertIn(b'- Whole-plan acceptance: Passed\n', committed)
                committed_review = d.subprocess.check_output(['git', 'cat-file', 'blob', f'HEAD:{code_review}'])
                self.assertTrue(committed_review.startswith(expected_review_prefix))
                self.assertIn(f'## final-plan @ {final_reviewed}\n'.encode(), committed_review)
                self.assertNotEqual(partition_sha, d.head())
