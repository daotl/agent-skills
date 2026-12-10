import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d  # noqa: E402


class ExecutePlanTest(unittest.TestCase):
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
        Path(d.CE_CONFIG).write_text('# CE artifact root\ndocs_root: docs/dev\n')
        self.plan.write_text('### U1. One\n### U2. Two\n')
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
        return dict({'coverage_complete': True, 'findings': [], 'blockers': [],
                     'summary': 'checked scope'}, **changes)

    def test_plan_directory_follows_docs_root(self):
        self.assertEqual(d.plan_dir(), Path('docs/dev/plans'))
        self.assertTrue(d.protected('docs/dev/plans/feature-plan.md'))
        Path(d.CE_CONFIG).write_text('docs_root: "notes"  # moved\n')
        self.assertEqual(d.plan_dir(), Path('notes/plans'))
        with self.assertRaisesRegex(ValueError, 'expected notes/plans/<name>-plan.md'):
            d.plan_path(str(self.plan))
        Path(d.CE_CONFIG).unlink()
        self.assertEqual(d.plan_dir(), Path('docs/plans'))
        for bad in ('.', '../outside', '/tmp/abs', '.git/plans'):
            Path(d.CE_CONFIG).write_text(f'docs_root: {bad}\n')
            with self.assertRaisesRegex(ValueError, 'invalid docs_root'):
                d.plan_dir()

    def test_stage_instructions_default_template_and_override(self):
        for name in d.STAGES:
            self.assertNotRegex(d.stage(name), r'ce-|Compound')
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('template = "compound-engineering"\n[stages]\nfix = """Use\nthe team fixer."""\n')
        self.assertIn('ce-doc-review', d.stage('plan_review'))
        self.assertIn('ce-work', d.stage('implement'))
        self.assertIn('ce-simplify-code', d.stage('implement'))
        self.assertIn('ce-code-review', d.stage('code_review'))
        self.assertEqual(d.stage('fix'), 'Use the team fixer.')
        self.assertTrue(d.protected(d.CONFIG))
        for bad in ('template = "missing"\n', '[stages]\nship = "x"\n', '[stages]\nfix = ""\n', 'not toml ['):
            Path(d.CONFIG).write_text(bad)
            with self.assertRaises(ValueError):
                d.stage('fix')

    def test_explicit_plan_dir_overrides_docs_root(self):
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('plan_dir = "specs"\n')
        self.assertEqual(d.plan_dir(), Path('specs'))
        Path(d.CONFIG).write_text('plan_dir = "../outside"\n')
        with self.assertRaisesRegex(ValueError, 'invalid plan_dir'):
            d.plan_dir()

    def test_review_log_records_versions(self):
        self.assertRegex(d.version(), r'^\d+\.\d+\.\d+$')
        d.finish('plan', d.begin('plan'), self.report(skills=['compound-engineering 3.40.0\n(ce-doc-review)']))
        log = Path(str(self.plan).replace('-plan.md', '-plan-review.md')).read_text()
        self.assertIn(f'Versions: execute-plan {d.version()}\n'
                      'Review skills: compound-engineering 3.40.0 (ce-doc-review)\n', log)
        self.assertNotIn('Implementation skills', log)
        with self.assertRaisesRegex(ValueError, 'skills'):
            d.finish('plan', d.begin('plan'), self.report(skills='ce'))

    def test_code_review_log_records_implementation_skills(self):
        path, reviewed = self.start_review()
        with patch.object(d, 'verify'):
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok',
                           'skills': ['compound-engineering 3.40.0 (ce-work)']})
            d.review_action(reviewed, self.report())
        log = d.code_journal().read_text()
        self.assertIn('Review skills: none reported\n'
                      'Implementation skills: compound-engineering 3.40.0 (ce-work)\n', log)

    def test_repository_can_protect_more_paths(self):
        self.assertTrue(d.protected('.githooks/pre-commit'))
        self.assertFalse(d.protected('.archon/workflows/x.yaml'))
        self.assertTrue(d.protected('AGENTS.md'))
        self.assertFalse(d.protected('CLAUDE.md') or d.protected('deploy/prod/values.yaml'))
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('protected = ["CLAUDE.md", "deploy/*"]\n')
        self.assertTrue(d.protected('CLAUDE.md') and d.protected('deploy/prod/values.yaml'))
        self.assertFalse(d.protected('src/CLAUDE.md'))
        Path(d.CONFIG).write_text('protected = "CLAUDE.md"\n')
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.protected('x')

    def test_plan_rounds_and_stale_replay(self):
        sha = d.begin('plan')
        self.plan.write_text(self.plan.read_text() + 'detail\n')
        self.assertEqual(d.finish('plan', sha, self.report(findings=['missing detail'])), 'again')
        files = d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()
        self.assertEqual(set(files), {str(self.plan), str(self.plan).replace('-plan.md', '-plan-review.md')})
        with self.assertRaises(ValueError):
            d.finish('plan', sha, self.report())
        self.assertEqual(d.finish('plan', d.begin('plan'), self.report()), 'clean')
        self.assertEqual(len(d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()), 1)

    def test_fail_closed(self):
        sha = d.begin('plan')
        for report in [self.report(coverage_complete=False), self.report(blockers=['decision']), {}]:
            with self.assertRaises(ValueError):
                d.finish('plan', sha, report)
        Path('unrelated').write_text('no')
        with self.assertRaises(ValueError):
            d.finish('plan', sha, self.report())
        self.assertEqual(d.git('rev-parse', 'HEAD'), sha)

    def test_approval_rejects_uncommitted_configuration_before_creating_worktree(self):
        d.git('switch', '-qc', 'author')
        d.git('branch', '-D', d.branch(self.plan, self.sha))
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('template = "compound-engineering"\n')
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'uncommitted .execute-plan'):
            d.approve(str(self.plan), self.sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

    def test_staged_rename_cannot_hide_a_protected_deletion(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        reviewed = d.begin('code')
        d.git('mv', str(self.plan), 'proposal.md')
        with self.assertRaisesRegex(ValueError, 'protected'):
            d.finish('code', reviewed, self.report(findings=['rename']))
        self.assertEqual(d.head(), reviewed)

    def test_verifier_cannot_change_file_with_same_name(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        reviewed = d.begin('code')
        target = Path('feature.txt')
        for change in ('contents', 'mode', 'symlink'):
            with self.subTest(change=change):
                target.unlink(missing_ok=True)
                target.write_text('candidate')
                def mutate(_, candidate):
                    if change == 'contents':
                        target.write_text('different')
                    elif change == 'mode':
                        target.chmod(0o755)
                    else:
                        target.unlink()
                        target.symlink_to('elsewhere')
                with patch.object(d, 'verify', side_effect=mutate), self.assertRaises(ValueError):
                    d.finish('code', reviewed, self.report(findings=['fix']))
                self.assertEqual(d.head(), reviewed)
                self.assertFalse(Path('docs/dev/plans/feature-code-review.md').exists())

    def test_wrong_branch_stops_implementation_review_and_fix(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        d.git('switch', '-qc', 'unrelated')
        Path('feature.txt').write_text('work')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'implementation')
        for operation in [lambda: d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok'}),
                          lambda: d.begin('code'), lambda: d.review_action(d.head(), self.report(findings=['fix']))]:
            with self.assertRaisesRegex(ValueError, 'branch'):
                operation()

    def test_fences_are_examples_not_plan_structure(self):
        for fence in ['````markdown', '  ~~~md']:
            with self.subTest(fence=fence):
                close = fence.strip().rstrip('abcdefghijklmnopqrstuvwxyz')
                self.plan.write_text(f'### U1. Real\n{fence}\n```\n### U1. Example\n<!-- plan-modules: U9 -->\n{close}\n### U2. Real\n<!-- plan-modules: U1,U2 -->\n')
                self.assertEqual(len(d.modules(self.plan, self.proposal('U1,U2'))), 1)
        self.plan.write_text('Context\n~~~\n### U1. Example\n~~~\nOutcome\n')
        self.assertEqual(len(d.modules(self.plan, self.proposal('Context', 'Outcome'))), 2)

    def test_review_portable_git_path_bytes(self):
        _, reviewed = self.start_review()
        names = ['line\rbreak.txt', 'trailing\n']
        if os.uname().sysname == 'Linux':  # macOS disallows non-UTF-8 names on disk
            names.append(os.fsdecode(b'fix-\xff.txt'))
        for name in names:
            Path(name).write_bytes(b'fixed\n')
        self.assertEqual(d.dirty(), set(names))
        self.assertEqual(d.finish('code', reviewed, self.report(findings=['add files'])), 'again')
        self.assertFalse(d.dirty())
        self.assertTrue(set(names).issubset(d.cumulative()))
        self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')

    def test_malformed_workflow_fails_before_branch(self):
        d.git('switch', '-qc', 'author')
        d.git('branch', '-D', d.branch(self.plan, self.sha))
        source = self.out / 'source'
        (source / '.archon' / 'workflows').mkdir(parents=True)
        (source / '.archon' / 'workflows' / 'execute-plan.yaml').write_text('fixture')
        before = d.git('worktree', 'list', '--porcelain')
        # Use the actual CLI to reject the malformed definition without running a model.
        with patch.object(d, 'WORKFLOWS', source), \
                patch.dict(os.environ, DATABASE_URL='', ARCHON_HOME=str(self.out / 'archon'), ARCHON_TELEMETRY_DISABLED='1'):
            with self.assertRaises(d.subprocess.CalledProcessError):
                d.approve(str(self.plan), self.sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

    def test_verification_commands_come_from_configuration(self):
        d.store('scope', {'base': self.sha})
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text(
            '[[verify]]\npaths = ["*.rs", "Cargo.toml"]\nexcept = ["fuzz/*"]\nrun = ["make", "test"]\n'
            '[[verify]]\npaths = ["api/*.go", "api/go.mod"]\nrun = ["go", "-C", "api", "test", "./..."]\n')

        def ran(paths):
            with patch.object(d.subprocess, 'run') as run:
                d.verify(paths)
            return [list(c.args[0]) for c in run.call_args_list][1:]

        self.assertEqual(ran({'crates/a/src/lib.rs', 'api/go.mod'}),
                         [['make', 'test'], ['go', '-C', 'api', 'test', './...']])
        self.assertEqual(ran({'fuzz/fuzz_targets/x.rs', 'README.md'}), [])
        Path(d.CONFIG).unlink()
        self.assertEqual(ran({'crates/a/src/lib.rs'}), [])
        Path(d.CONFIG).write_text('[[verify]]\npaths = ["*"]\nrun = "make test"\n')
        with self.assertRaisesRegex(ValueError, 'verify'):
            d.verify({'a'})

    def test_review_must_be_read_only_before_fixer(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        reviewed = d.begin('code')
        Path('unexpected.md').write_text('written during review')
        with self.assertRaisesRegex(ValueError, 'read-only'):
            d.review_action(reviewed, self.report(findings=['real finding']))
        Path('unexpected.md').unlink()
        with self.assertRaisesRegex(ValueError, 'blocked'):
            d.review_action(reviewed, self.report(blockers=['missing coverage']))
        self.assertEqual(d.review_action(reviewed, self.report(findings=['real finding'])), 'fix')
        self.assertEqual(d.head(), reviewed)

    def test_stale_approval(self):
        d.git('switch', '-qc', 'approval')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            d.approve(str(self.plan), '0' * 40)

    def test_false_clean_and_repeated_findings(self):
        sha = d.begin('plan')
        self.plan.write_text(self.plan.read_text() + 'first\n')
        with self.assertRaisesRegex(ValueError, 'disagree'):
            d.finish('plan', sha, self.report())
        d.finish('plan', sha, self.report(findings=['same']))
        sha = d.begin('plan')
        self.plan.write_text(self.plan.read_text() + 'second\n')
        self.assertEqual(d.finish('plan', sha, self.report(findings=['same'])), 'again')
        self.assertEqual(d.finish('plan', d.begin('plan'), self.report()), 'clean')

    def proposal(self, *groups):
        return {'modules': [{'refs': g.split(','), 'reason': 'One testable outcome',
                             'acceptance': 'Targeted behavior tests pass'} for g in groups]}

    def test_simple_numbered_plan_runs_as_one_module(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        self.assertEqual(d.select()['scope'], 'U1,U2')
        Path('feature.md').write_text('implementation\n')
        d.git('add', 'feature.md'); d.git('commit', '-qm', 'implement')
        with self.assertRaises(ValueError):
            d.advance('U1,U2')
        d.finish('code', d.begin('code'), self.report())
        self.assertEqual(d.advance('U1,U2'), 'done')
        self.assertEqual(len(d.load('partition')['modules']), 1)
        self.assertEqual(d.final_scope(), 'skip')

    def test_complex_groups_follow_dependency_not_heading_order(self):
        self.plan.write_text(self.plan.read_text() + '### U3. Tests for U1\n')
        for groups in [('U1,U3', 'U2'), ('U1,U2,U3',)]:
            self.assertEqual(len(d.modules(self.plan, self.proposal(*groups))), len(groups))
        for groups in [('U1,U3',), ('U1,U2', 'U2,U3'), ('U1,U2,U9',)]:
            with self.assertRaises(ValueError):
                d.modules(self.plan, self.proposal(*groups))
        self.plan.write_text('<!-- plan-modules: U1,U2 U3 -->\n' + self.plan.read_text())
        with self.assertRaises(ValueError):
            d.modules(self.plan, self.proposal('U1,U2,U3'))
        self.assertEqual(len(d.modules(self.plan, self.proposal('U1,U2', 'U3'))), 2)

    def test_simplified_unnumbered_modules_name_deliverables(self):
        self.plan.write_text('Background and shared constraints\nAPI and migration work\n')
        self.assertEqual(len(d.modules(self.plan, self.proposal('whole-plan'))), 1)
        self.assertEqual(len(d.modules(self.plan, self.proposal('API and its tests', 'Data migration'))), 2)
        for groups in [('API', 'API'), ('whole-plan', 'Data migration'), ('final-plan',)]:
            with self.assertRaises(ValueError):
                d.modules(self.plan, self.proposal(*groups))

    def test_stale_or_dirty_partition_does_not_enqueue(self):
        with self.assertRaises(ValueError):
            d.prepare(self.proposal('U1,U2'), 'old')
        self.plan.write_text('new plan')
        with self.assertRaises(ValueError):
            d.prepare(self.proposal('whole-plan'), self.sha)
        self.assertFalse(d.file_for('completed').exists())

    def test_clean_review_ignores_whitespace_in_own_journal_only(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        reviewed = d.begin('code')
        path = Path('feature.md')
        path.write_text('fix\n')
        self.assertEqual(d.finish('code', reviewed, self.report(findings=['fix'], summary='first  \nsecond')), 'again')
        path.write_text('remaining whitespace  \n')
        with self.assertRaises(d.subprocess.CalledProcessError):
            d.finish('code', d.head(), self.report(findings=['fix whitespace']))
        path.write_text('fix\n'); d.git('add', 'feature.md')
        self.assertEqual(d.review_action(d.begin('code'), self.report()), 'clean')

    def test_net_candidate_includes_deletion_and_mode_only_change(self):
        removed, executable = Path('obsolete.txt'), Path('check.sh')
        for path in (removed, executable):
            path.write_text('content\n')
        d.git('config', 'core.fileMode', 'true')
        d.git('add', '.'); d.git('commit', '-qm', 'fixture')
        removed.unlink()
        executable.chmod(0o755)
        self.assertEqual(d.working_changes(), {str(removed), str(executable)})
        self.assertEqual(d.git('diff', '--cached', '--name-only'), '')

    def test_reselect_after_implementation_preserves_patch(self):
        d.prepare(self.proposal('U1', 'U2'), self.sha)
        initial = d.select()
        Path('feature.md').write_text('implemented\n')
        d.git('add', 'feature.md'); d.git('commit', '-qm', 'implement')
        d.begin('code')
        patch = (self.out / 'execute-plan-review.diff').read_bytes()
        self.assertIn(b'feature.md', patch)
        self.assertEqual(d.select(), initial)
        d.begin('code')
        self.assertEqual((self.out / 'execute-plan-review.diff').read_bytes(), patch)
        d.store('scope', {**initial, 'scope': 'unexpected'})
        with self.assertRaises(ValueError):
            d.select()

    def test_untracked_whitespace_blocks_fix_before_commit(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        reviewed = d.begin('code')
        path = Path('new.md')
        path.write_bytes(b'bad  \n')
        with self.assertRaises(d.subprocess.CalledProcessError):
            d.finish('code', reviewed, self.report(findings=['missing file']))
        self.assertEqual(d.head(), reviewed)
        self.assertFalse(d.code_journal().exists())
        path.write_bytes(b'good\n')
        self.assertEqual(d.finish('code', reviewed, self.report(findings=['missing file'])), 'again')

    def test_new_approval_can_repeat_finding_from_inherited_log(self):
        path = Path('feature.md')
        for round_no in (1, 2):
            if round_no == 2:
                d.git('switch', '-qc', 'next-approval')
                self.plan.write_text(self.plan.read_text() + 'Revised requirements\n')
                d.git('add', str(self.plan)); d.git('commit', '-qm', 'revised plan')
                os.environ['INPUTS_REV'] = d.head()
                d.git('switch', '-qc', d.branch(self.plan, d.head()))
                (self.out / 'new-run').mkdir()
                os.environ['ARTIFACTS_DIR'] = str(self.out / 'new-run')
                d.init()
            d.prepare(self.proposal('U1,U2'), d.head())
            d.select()
            reviewed = d.begin('code')
            path.write_text(f'fix {round_no}\n')
            self.assertEqual(d.finish('code', reviewed, self.report(findings=['same issue'])), 'again')
            self.assertEqual(d.finish('code', d.begin('code'), self.report()), 'clean')
        self.assertEqual(d.code_journal().read_text().count('- same issue'), 2)

    def test_staged_only_change_is_not_a_fix(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        path = Path('feature.md')
        path.write_text('original\n')
        d.git('add', 'feature.md'); d.git('commit', '-qm', 'implement')
        reviewed = d.begin('code')
        path.write_text('index only\n'); d.git('add', 'feature.md')
        path.write_text('original\n')
        with self.assertRaisesRegex(ValueError, 'working.tree'):
            d.finish('code', reviewed, self.report(findings=['fix']))
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(d.git('show', ':feature.md'), 'index only')
        self.assertFalse(Path('docs/dev/plans/feature-code-review.md').exists())

    def start_review(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        path = Path('feature')
        path.write_text('implementation\n')
        d.git('add', 'feature'); d.git('commit', '-qm', 'implement')
        return path, d.begin('code')

    def test_empty_module_after_fix_cannot_pass(self):
        path, reviewed = self.start_review()
        path.unlink()
        d.finish('code', reviewed, self.report(findings=['remove feature']))
        fixed = d.begin('code')
        with self.assertRaisesRegex(ValueError, 'empty implementation'):
            d.review_action(fixed, self.report())
        self.assertEqual(d.head(), fixed)
        self.assertNotIn('No findings.', d.code_journal().read_text())
        with self.assertRaises(ValueError):
            d.advance('U1,U2')

    def test_revision_successful_hook_changes_reviewed_tree(self):
        path, reviewed = self.start_review()
        hooks = self.out / 'hooks'; hooks.mkdir(); d.git('config', 'core.hooksPath', str(hooks))
        hook = hooks / 'pre-commit'; hook.write_text('#!/bin/sh\necho formatted > feature\ngit add -- feature\n'); hook.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'review again'):
            d.review_action(reviewed, self.report())
        self.assertNotEqual(d.head(), reviewed)
        self.assertEqual(d.git('show', 'HEAD:feature'), 'formatted')
        with self.assertRaises(ValueError):
            d.advance('U1,U2')

    def test_simplified_clean_review_reuses_checks_but_final_scope_runs(self):
        path, reviewed = self.start_review()
        receipt = {'status': 'complete', 'not_published': True, 'verification': 'ok'}
        with patch.object(d, 'verify') as check:
            d.implemented(receipt)
            d.review_action(reviewed, self.report())
            self.assertEqual(check.call_count, 1)
            reviewed = d.begin('code'); path.write_text('fixed\n')
            d.finish('code', reviewed, self.report(findings=['change']))
            d.review_action(d.begin('code'), self.report())
            self.assertEqual(check.call_count, 2)
            d.store('scope', {'scope': 'final-plan', 'base': self.sha, 'plan': str(self.plan)})
            d.review_action(d.begin('code'), self.report())
            self.assertEqual(check.call_count, 3)

    def test_simplified_commit_failure_stops_and_keeps_work(self):
        path, reviewed = self.start_review()
        hooks = self.out / 'hooks'; hooks.mkdir(); d.git('config', 'core.hooksPath', str(hooks))
        hook = hooks / 'pre-commit'; hook.write_text('#!/bin/sh\nexit 1\n'); hook.chmod(0o755)
        path.write_text('working fix\n')
        with self.assertRaisesRegex(ValueError, 'git status'):
            d.finish('code', reviewed, self.report(findings=['fix']))
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(path.read_text(), 'working fix\n')
        with self.assertRaises(ValueError):
            d.advance('U1,U2')

    def test_file_directory_replacements_round_trip(self):
        path, reviewed = self.start_review()
        path.unlink(); path.mkdir(); child = path / 'part.txt'; child.write_text('part\n')
        self.assertEqual(d.finish('code', reviewed, self.report(findings=['split'])), 'again')
        self.assertEqual(d.git('show', 'HEAD:feature/part.txt'), 'part')
        reviewed = d.begin('code'); child.unlink(); path.rmdir(); path.write_text('combined\n')
        self.assertEqual(d.finish('code', reviewed, self.report(findings=['combine'])), 'again')
        self.assertEqual(d.git('show', 'HEAD:feature'), 'combined')
        self.assertFalse(d.dirty())

    def test_module_reviews_accumulated_diff(self):
        d.prepare(self.proposal('U1', 'U2'), self.sha)
        ctx = d.select()
        Path('feature.md').write_text('implemented')
        d.git('add', 'feature.md')
        d.git('commit', '-qm', 'implement')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'fixture'})
        first = d.begin('code')
        Path('feature.md').write_text('fixed')
        self.assertEqual(d.finish('code', first, self.report(findings=['fix'])), 'again')
        self.assertEqual(d.finish('code', d.begin('code'), self.report()), 'clean')
        self.assertEqual(ctx['base'], self.sha)
        self.assertEqual(d.advance('U1'), 'again')
        self.assertEqual(d.advance('U1'), 'again')
        with self.assertRaises(ValueError):
            d.advance('U2')
        with self.assertRaises(ValueError):
            d.final_scope()
        module_two_base = d.head()
        self.assertEqual(d.select()['base'], module_two_base)
        with self.assertRaises(ValueError):
            d.final_scope()
        Path('adapter.md').write_text('connected')
        d.git('add', 'adapter.md')
        d.git('commit', '-qm', 'second module')
        reviewed = d.begin('code')
        patch_path = self.out / 'execute-plan-review.diff'
        self.assertIn('adapter.md', patch_path.read_text())
        self.assertNotIn('feature.md', patch_path.read_text())
        d.finish('code', reviewed, self.report())
        self.assertEqual(d.advance('U2'), 'done')
        self.assertEqual(d.advance('U2'), 'done')
        self.assertEqual(d.advance('U1'), 'again')  # delayed replay after U2 finished
        self.assertEqual(d.final_scope(), 'required')
        self.assertEqual(d.load('scope')['base'], self.sha)
        reviewed = d.begin('code')
        self.assertIn('feature.md', patch_path.read_text())
        self.assertIn('adapter.md', patch_path.read_text())
        self.assertNotIn('code-review.md', patch_path.read_text())
        Path('adapter.md').write_text('works with feature')
        self.assertEqual(d.finish('code', reviewed, self.report(findings=['integration'])), 'again')
        self.assertEqual(d.finish('code', d.begin('code'), self.report()), 'clean')
        log = Path('docs/dev/plans/feature-code-review.md').read_text()
        self.assertEqual(log.count('## final-plan @'), 2)
