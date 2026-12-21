import json
import os
import sys
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import check_fixture_fix, finish_code, isolate_fixture_env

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

    def finish_plan(self, sha, report):
        return d.finish('plan', sha, d.review_receipt('plan', sha, report))

    def report(self, **changes):
        return dict({'coverage_complete': True, 'findings': [], 'blockers': [],
                     'summary': 'checked scope', 'skills': []}, **changes)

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
        self.assertIn('ce-simplify-code', d.stage('simplify'))
        self.assertNotIn('mode:pipeline', d.stage('implement'))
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
        self.finish_plan(d.begin('plan'), self.report(skills=['compound-engineering 3.40.0\n(ce-doc-review)']))
        log = Path(str(self.plan).replace('-plan.md', '-plan-review.md')).read_text()
        self.assertIn(f'Versions: execute-plan {d.version()}\n'
                      'Review skills: compound-engineering 3.40.0 (ce-doc-review)\n', log)
        self.assertNotIn('Implementation skills', log)
        with self.assertRaisesRegex(ValueError, 'skills'):
            self.finish_plan(d.begin('plan'), self.report(skills='ce'))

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

    def test_plan_round_checkpoint_counts_distinct_reviewed_revisions(self):
        sha = d.begin('plan')
        self.assertEqual(d.begin('plan'), sha)
        self.assertEqual(d.load('plan-round'), {'sha': sha, 'number': 1})
        self.plan.write_text('clarified draft')
        self.finish_plan(sha, self.report(findings=['clarified']))
        self.assertEqual(d.plan_route(), 'review')
        self.assertEqual(d.begin('plan'), d.head())
        self.assertEqual(d.load('plan-round'), {'sha': d.head(), 'number': 2})

    def test_plan_rounds_and_stale_replay(self):
        sha = d.begin('plan')
        self.plan.write_text(self.plan.read_text() + 'detail\n')
        self.assertEqual(self.finish_plan(sha, self.report(findings=['missing detail'])), 'again')
        files = d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()
        self.assertEqual(set(files), {str(self.plan), str(self.plan).replace('-plan.md', '-plan-review.md')})
        with self.assertRaises(ValueError):
            d.finish('plan', sha, self.report())
        self.assertEqual(self.finish_plan(d.begin('plan'), self.report()), 'clean')
        self.assertEqual(len(d.git('show', '--pretty=', '--name-only', 'HEAD').splitlines()), 1)

    def test_mixed_recovery_preserves_draft_and_rejects_stale_replacement(self):
        sha = d.begin('plan')
        self.plan.write_text('corrected draft\n')
        mixed = self.report(missing_tasks=['whole-plan: transport'], decisions=['choose API'])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('plan', sha, mixed)
        record = d.load('recovery')
        self.assertEqual(record['report'], mixed)
        self.assertEqual(self.plan.read_text(), 'corrected draft\n')
        fresh = self.report(findings=['corrected ambiguity'], missing_tasks=[], decisions=[], prerequisites=[])
        with self.assertRaisesRegex(ValueError, 'blocked review'):
            d.begin('plan')
        token = d.recovery_context()
        with self.assertRaisesRegex(ValueError, 'prerequisites'):
            d.supply_review(token, {**fresh, 'prerequisites': ['restore authentication']})
        Path('unrelated').touch()
        with self.assertRaisesRegex(ValueError, 'outside'):
            d.supply_review(token, fresh)
        Path('unrelated').unlink()
        d.supply_review(token, fresh)
        self.assertEqual(d.begin('plan'), sha)
        self.assertIn('Do not edit', d.workflow_stage('plan_review'))
        effective = d.review_receipt('plan', sha, fresh)
        self.assertEqual(effective, {**fresh, '_recovery_token': token})
        self.plan.write_text('another draft\n')
        with self.assertRaisesRegex(ValueError, 'changed'):
            d.finish('plan', sha, effective)
        with self.assertRaisesRegex(ValueError, 'changed'):
            d.review_receipt('plan', sha, fresh)
        self.assertEqual(d.head(), sha)

    def test_recovery_does_not_override_live_receipts(self):
        _, sha = self.start_review()
        d.implemented(dict(status='complete', not_published=True, verification='checked'))
        fresh = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        with self.assertRaises(ValueError):
            d.review_receipt('code', sha, {**fresh, 'missing_tasks': ['offline']})
        d.supply_review(d.recovery_context(), fresh)
        for failed in (dict(status='blocked', not_published=True), dict(status='complete', not_published=False)):
            with self.assertRaisesRegex(ValueError, 'implementation blocked'):
                d.implemented({**failed, 'verification': 'new evidence'})
        blocked = {**fresh, 'decisions': ['new question']}
        with self.assertRaisesRegex(ValueError, 'blocked'):
            d.review_receipt('code', sha, blocked)
        self.assertEqual(d.load('recovery')['report'], blocked)
        self.assertFalse(d.file_for('replacement').exists())

    def test_recovery_after_draft_without_receipt(self):
        sha = d.begin('plan')
        self.plan.write_text('interrupted edit')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.begin('plan')
        self.assertEqual(d.load('recovery')['sha'], sha)
        self.assertEqual(self.plan.read_text(), 'interrupted edit')
        self.assertFalse(d.file_for('replacement').exists())

    def test_bound_plan_receipt_rejects_changed_draft(self):
        sha = d.begin('plan')
        self.plan.write_text('reviewed draft')
        report = d.review_receipt('plan', sha, self.report(findings=['correction']))
        self.plan.write_text('unreviewed draft')
        with self.assertRaisesRegex(ValueError, 'draft changed'):
            d.finish('plan', sha, report)
        self.assertEqual(d.head(), sha)
        self.assertEqual(self.plan.read_text(), 'unreviewed draft')

    def test_bound_implementation_replay_requires_scope_base_and_head(self):
        _, sha = self.start_review()
        d.implemented(dict(status='complete', not_published=True, verification='checks passed'))
        self.assertEqual(d.implementation_route(), 'review')
        ctx = d.load('scope')
        d.store('scope', {**ctx, 'base': sha})
        with self.assertRaises(ValueError):
            d.implementation_route()
        d.store('scope', ctx)
        d.git('commit', '--allow-empty', '-qm', 'changed HEAD')
        with self.assertRaises(ValueError):
            d.implementation_route()

    def test_plan_commit_rejects_superseded_receipts_before_staging(self):
        sha = d.begin('plan')
        self.plan.write_text('corrected draft')
        report = self.report(findings=['corrected'], decisions=[], missing_tasks=[], prerequisites=[])
        ordinary = d.review_receipt('plan', sha, report)
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.begin('plan')
        index = d.git('write-tree')
        with self.assertRaisesRegex(ValueError, 'review'):
            d.finish('plan', sha, ordinary)
        token = d.recovery_context()
        d.supply_review(token, report)
        replaced = d.review_receipt('plan', sha, report)
        d.supply_review(token, {**report, 'findings': ['different correction']})
        with self.assertRaisesRegex(ValueError, 'review'):
            d.finish('plan', sha, replaced)
        self.assertEqual((d.head(), d.git('write-tree')), (sha, index))
        self.assertFalse(d.file_for('plan-commit').exists())

    def test_journal_filter_that_erases_receipt_cannot_commit(self):
        Path('.git/info/attributes').write_text('*-review.md filter=empty\n')
        d.git('config', 'filter.empty.clean', "sed -e 'd'")
        with self.assertRaisesRegex(ValueError, 'journal'):
            self.finish_plan(d.begin('plan'), self.report())
        self.assertEqual(d.head(), self.sha)

    def test_finalize_rejects_unreviewed_index_mode(self):
        d.git('config', 'core.filemode', 'false')
        sha = d.begin('plan')
        self.plan.write_text('clarified')
        report = d.review_receipt('plan', sha, self.report(findings=['clarified']))
        d.git('update-index', '--chmod=+x', '--', str(self.plan))
        with self.assertRaisesRegex(ValueError, 'mode'):
            d.finish('plan', sha, report)
        self.assertEqual(d.head(), sha)

    def test_finalize_interrupted_clean_commit(self):
        sha = d.begin('plan')
        commit = d.commit_review
        def interrupt(*args, **kwargs):
            commit(*args, **kwargs)
            raise KeyboardInterrupt
        with patch.object(d, 'commit_review', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            self.finish_plan(sha, self.report())
        landed = d.head()
        self.assertNotEqual(landed, sha)
        Path('unrelated').touch()
        with self.assertRaisesRegex(ValueError, 'does not match'):
            d.plan_route()
        Path('unrelated').unlink()
        self.assertEqual(d.plan_route(), 'clean')
        self.assertEqual(d.plan_route(), 'clean')
        self.assertFalse(d.file_for('plan-start').exists())
        self.assertEqual(d.head(), landed)

    def test_finalize_rejects_different_commit_with_expected_parent_and_subject(self):
        sha = d.begin('plan')
        d.store('plan-commit', {'parent': sha, 'tree': d.git('rev-parse', 'HEAD^{tree}'),
                                'subject': 'plan review (plan): no findings', 'result': 'clean'})
        Path('unreviewed').touch()
        d.git('add', 'unreviewed')
        d.git('commit', '-qm', 'plan review (plan): no findings')
        with self.assertRaisesRegex(ValueError, 'does not match'):
            d.plan_route()
        self.assertTrue(d.file_for('plan-start').exists())

    def test_finalize_reports_legacy_workflow_mismatch(self):
        with self.assertRaisesRegex(ValueError, 'original skill version'):
            d.finish('plan', d.begin('plan'), self.report())

    def test_checkpoint_refuses_new_head_in_clean_tree(self):
        sha = d.begin('plan')
        original = d.load('plan-start')
        d.git('commit', '--allow-empty', '-qm', 'unexpected commit')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            d.begin('plan')
        self.assertNotEqual(d.head(), sha)
        self.assertEqual(d.load('plan-start'), original)

    def test_checkpoint_survives_between_receipt_and_commit(self):
        sha = d.begin('plan')
        self.plan.write_text('clarified draft')
        report = self.report(findings=['clarified'], missing_tasks=[], decisions=[], prerequisites=[])
        d.review_receipt('plan', sha, report)
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.begin('plan')
        self.assertEqual(d.load('recovery')['report'], report)
        d.supply_review(d.recovery_context(), report)
        reviewed = d.begin('plan')
        self.assertEqual(d.finish('plan', reviewed, d.review_receipt('plan', reviewed, report)), 'again')
        self.assertFalse(d.file_for('plan-start').exists())
        self.assertEqual(d.begin('plan'), d.head())

    def test_checkpoint_rejects_nonreplayable_replacement(self):
        sha = d.begin('plan')
        report = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        with self.assertRaises(ValueError):
            d.review_receipt('plan', sha, {**report, 'blockers': ['question']})
        token = d.recovery_context()
        for key in report:
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, key):
                d.supply_review(token, {k: v for k, v in report.items() if k != key})
        with self.assertRaisesRegex(ValueError, 'extra'):
            d.supply_review(token, {**report, 'extra': True})
        with self.assertRaisesRegex(ValueError, 'object'):
            d.supply_review(token, [])
        self.assertFalse(d.file_for('replacement').exists())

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
            finish_code(d, reviewed, self.report(findings=['rename']))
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
                    finish_code(d, reviewed, self.report(findings=['fix']))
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
        self.assertEqual(finish_code(d, reviewed, self.report(findings=['add files'])), 'again')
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
        self.finish_plan(sha, self.report(findings=['same']))
        sha = d.begin('plan')
        self.plan.write_text(self.plan.read_text() + 'second\n')
        self.assertEqual(self.finish_plan(sha, self.report(findings=['same'])), 'again')
        self.assertEqual(self.finish_plan(d.begin('plan'), self.report()), 'clean')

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
        self.assertEqual(finish_code(d, reviewed, self.report(findings=['fix'], summary='first  \nsecond')), 'again')
        path.write_text('remaining whitespace  \n')
        with self.assertRaises(d.subprocess.CalledProcessError):
            finish_code(d, d.head(), self.report(findings=['fix whitespace']))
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
            finish_code(d, reviewed, self.report(findings=['missing file']))
        self.assertEqual(d.head(), reviewed)
        self.assertFalse(d.code_journal().exists())
        path.write_bytes(b'good\n')
        self.assertEqual(finish_code(d, reviewed, self.report(findings=['missing file'])), 'again')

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
            self.assertEqual(finish_code(d, reviewed, self.report(findings=['same issue'])), 'again')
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
            finish_code(d, reviewed, self.report(findings=['fix']))
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(d.git('show', ':feature.md'), 'index only')
        self.assertFalse(Path('docs/dev/plans/feature-code-review.md').exists())

    def interrupt_code_commit(self, reviewed, report):
        commit = d.commit_review

        def interrupt(*args, **kwargs):
            commit(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(d, 'commit_review', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            finish_code(d, reviewed, report)
        return d.head()

    def test_replay_landed_code_fix_then_clean(self):
        path, reviewed = self.start_review()
        base = d.load('partition')['partition_sha']
        d.implemented(dict(status='complete', not_published=True, verification='ok'))
        path.write_text('fixed\n')
        fixed = self.interrupt_code_commit(reviewed, self.report(findings=['fix']))
        self.assertEqual(d.load('verified')[-1], reviewed)
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.load('verified'), ['U1,U2', base, fixed])
        self.assertFalse(d.file_for('clean').exists())
        clean = self.interrupt_code_commit(d.begin('code'), self.report())
        self.assertEqual(d.implementation_route(), 'review')  # bypass implementation, then bypass the reviewer
        for _ in range(2):  # clean node result may be lost again
            self.assertEqual(d.code_route(), 'clean')
            self.assertEqual(d.committed_code_result(), 'clean')
        self.assertEqual(d.head(), clean)
        self.assertEqual(d.load('clean'), ['U1,U2', base, clean])
        self.assertEqual(d.advance('U1,U2'), 'done')
        self.assertEqual(d.code_journal().read_text().count('\n## '), 2)

    def test_code_commit_mismatch_preserves_state(self):
        _, reviewed = self.start_review()
        d.implemented(dict(status='complete', not_published=True, verification='ok'))
        self.interrupt_code_commit(reviewed, self.report())
        intent = d.load('code-commit')
        for key, wrong in [('parent', self.sha), ('base', reviewed), ('scope', 'final-plan'),
                           ('subject', 'unrelated'), ('tree', reviewed), ('result', 'again')]:
            with self.subTest(key=key):
                d.store('code-commit', {**intent, key: wrong})
                with self.assertRaises(ValueError):
                    d.implementation_route()
                self.assertEqual(d.load('verified')[-1], reviewed)
                self.assertFalse(d.file_for('clean').exists())
        d.store('code-commit', intent)
        d.git('commit', '--allow-empty', '-qm', intent['subject'])
        with self.assertRaises(ValueError):
            d.code_route()

    def test_replay_final_code_review(self):
        d.prepare(self.proposal('U1', 'U2'), self.sha)
        base = d.load('partition')['partition_sha']
        for unit in ('U1', 'U2'):
            d.select()
            self.assertEqual(d.implementation_route(), 'implement')
            Path(unit).write_text('implemented\n')
            d.git('add', unit)
            d.git('commit', '-qm', 'implement')
            d.finish('code', d.begin('code'), self.report())
            d.advance(unit)
        self.assertEqual(d.final_scope(), 'required')
        reviewed = d.begin('code')
        Path('U2').write_text('integration fix\n')
        fixed = self.interrupt_code_commit(reviewed, self.report(findings=['integration']))
        self.assertEqual(d.final_scope(), 'required')
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.load('verified'), ['final-plan', base, fixed])
        clean = self.interrupt_code_commit(d.begin('code'), self.report())
        self.assertEqual(d.final_scope(), 'required')
        self.assertEqual(d.code_route(), 'clean')
        self.assertEqual(d.load('clean'), ['final-plan', base, clean])
        self.assertEqual(d.code_journal().read_text().count('\n## final-plan @'), 2)

    def start_review(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        path = Path('feature')
        path.write_text('implementation\n')
        d.git('add', 'feature'); d.git('commit', '-qm', 'implement')
        return path, d.begin('code')

    def test_code_recovery_verifies_patch_and_requires_fresh_evidence_after_repair(self):
        _, sha = self.start_review()
        patch_path = self.out / 'execute-plan-review.diff'
        expected = patch_path.read_bytes()
        fresh = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(blockers=['review interrupted']))
        token = d.recovery_context()
        d.supply_review(token, fresh)
        patch_path.write_bytes(b'wrong evidence\xff')
        for gate in (d.recovery_context, lambda: d.supply_review(token, fresh), lambda: d.begin('code')):
            with self.assertRaisesRegex(ValueError, 'repair-patch'):
                gate()
        self.assertEqual(patch_path.read_bytes(), b'wrong evidence\xff')
        patch_path.unlink()
        with self.assertRaisesRegex(ValueError, 'repair-patch'):
            d.recovery_context()
        self.assertIsNone(d.recovery_context('repair-patch'))
        self.assertEqual(patch_path.read_bytes(), expected)
        self.assertFalse(d.file_for('replacement').exists())
        with self.assertRaisesRegex(ValueError, 'changed'):
            d.supply_review(token, fresh)
        d.supply_review(d.recovery_context(), fresh)
        self.assertEqual(d.begin('code'), sha)
        self.assertNotIn('retry only that task', d.workflow_stage('code_review'))
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(blockers=['review interrupted']))
        with self.assertRaisesRegex(ValueError, 'changed'):
            d.supply_review(token, fresh)

    def test_ordinary_code_receipt_requires_authoritative_patch(self):
        _, sha = self.start_review()
        patch_path = self.out / 'execute-plan-review.diff'
        expected = patch_path.read_bytes()
        for bad in (None, b'wrong review patch'):
            with self.subTest(bad=bad):
                if bad is None:
                    patch_path.unlink()
                else:
                    patch_path.write_bytes(bad)
                with self.assertRaisesRegex(ValueError, 'repair-patch'):
                    d.review_receipt('code', sha, self.report())
                self.assertTrue(d.pending_review('code'))
                d.recovery_context('repair-patch')
                self.assertEqual(patch_path.read_bytes(), expected)
                with self.assertRaisesRegex(ValueError, 'fresh review'):
                    d.review_receipt('code', sha, self.report())
                fresh = self.report(summary='reviewed restored evidence', missing_tasks=[], decisions=[], prerequisites=[])
                d.supply_review(d.recovery_context(), fresh)
                self.assertIn('_recovery_token', d.review_receipt('code', sha, fresh))
                # Reset only scratch artifacts for the other ordinary-receipt case.
                d.file_for('replacement').unlink()
                d.file_for('recovery').unlink()

    def partial_review(self):
        path, sha = self.start_review()
        scope = d.load('scope')
        d.store('run', dict(run_id='fixture', rev=self.sha))
        d.store('verified', [scope['scope'], scope['base'], sha])
        d.store('verification', dict(scope=scope['scope'], base=scope['base'], sha=sha, driver=['git diff --check']))
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(coverage_complete=False, missing_tasks=['local'],
                artifact_failure=dict(status='failed', reason='artifact_incomplete missing_reviewers=local')))
        report = self.report(coverage_complete=False, findings=[f'feature: fix issue {i}' for i in range(4)],
                             blockers=[], missing_tasks=['external_peer'], prerequisites=['external_peer.preflight'],
                             decisions=[], artifact_failure=None,
                             external_review=dict(status='failed', usable_receipt=False, failure_class='transport_unavailable',
                                                  failure_reason='host serving family unattested (pi)', message_chunks=0),
                             local_evidence=dict(recovery_token=d.recovery_context(), required_roles=['local'],
                                                 completed_roles=['local'], validated=True, severities=['P0','P1','P1','P2']))
        return path, sha, report

    def test_retry_preserves_delivery_classes_and_binds_ce_result(self):
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        rec = d.load('recovery')
        rec['ce_artifacts'] = binding = dict(run_dir=str(self.out), scope_id='fixture')
        rec['report'].update(summary='local/U1,U2: malformed JSON', blockers=['artifact_incomplete'])
        d.store('recovery', rec)
        self.enterContext(patch.object(d, 'stage_adapter', return_value='ce-code-review'))
        self.enterContext(patch.object(d, '_check_ce_binding', return_value=binding['run_dir']))
        token = d.recovery_context()
        for name in ('artifact_write_denied', 'artifact_incomplete'):
            wire = dict(artifact_failure=dict(status='failed', reason=name + ' missing_reviewers=local'))
            for field in ('decisions', 'blockers', 'prerequisites', 'missing_tasks'):
                with self.subTest(field=field), self.assertRaises(ValueError):
                    d.record_review_failure(token, wire | {field: ['unrelated']})
                self.assertEqual(d.recovery_context(), token)
            token = d.record_review_failure(token, wire | dict(blockers=[name], missing_tasks=['local']))
            self.assertEqual(d.load('recovery')['report']['blockers'], [name])
        self.assertEqual(d.load('recovery')['history'][0]['recovery']['report'], rec['report'])
        report['local_evidence']['recovery_token'] = token
        with self.assertRaisesRegex(ValueError, 'CE evidence'):
            d.rf.context(d, attempt, json.dumps(report))
        raw = self.out / 'review.json'
        for status in ('failed', 'degraded', 'skipped'):
            raw.write_text(json.dumps({'status': status, 'findings': report['findings']}))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, 'merged CE evidence'):
                d.rf.context(d, attempt, json.dumps(report))
        findings = [{'#': i, 'file': 'feature', 'line': i, 'title': title, 'severity': level,
                     'why_it_matters': 'Wrong result', 'evidence': [f'feature:{i} returns zero'],
                     'first_evidence': f'feature:{i} returns zero', 'reviewers': ['local'],
                     'independent_reviewers': ['local'], 'confidence': 100, 'requires_verification': False,
                     'owner': 'downstream-resolver', 'autofix_class': 'manual', 'pre_existing': False}
                    for i, (title, level) in enumerate(zip(report['findings'], report['local_evidence']['severities']), 1)]
        report['findings'] = [f"#{i} feature:{i}: {f['title']}" for i, f in enumerate(findings, 1)]
        reason = 'host serving family unattested (pi)'
        report['external_review'].update(failure_class='preflight_unavailable', message_chunks=None)
        meta = d.load('review-patch')
        evidence = dict(status='preflight_failed', prompt_sent=False, usable_receipt=False,
                        patch_mode='caller_patch', patch_sha256=meta['patch_sha256'], reviewed_head=None,
                        caller_scope=meta.get('scope_token'), provider=None, findings_count=None,
                        failure_class='scope_invalid', failure_reason=reason, message_chunks=None,
                        permission_category=None, acpx_exit=None, acp_outcome=None)
        scope = dict(base='base:' + meta['base'], head_sha=meta['reviewed_head'])
        ce = dict(status='complete', reviewers=['local'], coverage={'depth': 'full'}, findings=findings, scope=scope,
                  run_id=self.out.name, artifact_path=str(self.out.resolve()),
                  actionable_findings=findings, peer=dict(outcome='not-run', evidence=evidence))
        for delta in (dict(reviewers=['other']), dict(coverage=dict(failed_reviewers=[dict(reviewer='tests')])),
                      dict(actionable_findings=[]), dict(actionable_findings=[dict(findings[0], severity='P3'), *findings[1:]]),
                      dict(actionable_findings=[findings[0], *findings[:-1]]),
                      dict(scope=None), dict(scope=dict(scope, base=self.sha)),
                      dict(scope=dict(scope, head_sha=self.sha)),
                      *(dict(peer=dict(outcome='not-run', evidence=evidence | change)) for change in
                        (dict(prompt_sent=True), dict(patch_sha256='0' * 64),
                         dict(failure_reason=reason + ' unrelated'), dict(message_chunks=1)))):
            raw.write_text(json.dumps(ce | delta))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                d.rf.context(d, attempt, json.dumps(report))
        for field, invalid in [('why_it_matters', None), ('why_it_matters', ' '), ('evidence', None),
                               ('evidence', []), ('evidence', [' ']), ('evidence', 'text')]:
            item = findings[0].copy()
            if invalid is None:
                del item[field]
            else:
                item[field] = invalid
            items = [item, *findings[1:]]
            raw.write_text(json.dumps(dict(ce, findings=items, actionable_findings=items)))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(field=field, invalid=invalid), self.assertRaisesRegex(ValueError, 'CE finding'):
                d.rf.context(d, attempt, json.dumps(report))
        extra = findings[0] | {'#': 5}
        for item, error in [(extra, 'expected all actionable CE findings'),
                            (dict(extra, validation_status='unresolved'), 'invalid or unresolved CE finding')]:
            raw.write_text(json.dumps(dict(ce, findings=[*findings, item])))
            report['ce_sha256'] = d.rf.digest(raw.read_bytes())
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, error):
                d.rf.context(d, attempt, json.dumps(report))
        for field, invalid in [('pre_existing', 0), ('owner', 'unknown'), ('autofix_class', 'unknown')]:
            omitted = extra.copy()
            del omitted[field]
            for item in (omitted, extra | {field: invalid}):
                raw.write_text(json.dumps(dict(ce, findings=[*findings, item])))
                report['ce_sha256'] = d.rf.digest(raw.read_bytes())
                with self.subTest(item=item), self.assertRaisesRegex(ValueError, 'CE finding classification'):
                    d.rf.context(d, attempt, json.dumps(report))
        ce['findings'] = [*findings, dict(extra, owner='human', autofix_class='advisory'),
                          extra | {'#': 6, 'owner': 'release', 'autofix_class': 'advisory'},
                          extra | {'#': 7, 'pre_existing': True}]
        merged = json.dumps(ce)
        raw.write_text(merged)
        report['ce_sha256'] = d.rf.digest(raw.read_bytes())
        receipt = json.dumps(report)
        ctx = d.rf.context(d, attempt, receipt)
        self.assertEqual(ctx['ce_sha256'], report['ce_sha256'])
        self.assertIsNone(ctx['peer']['message_chunks'])
        with self.assertRaises(ValueError):
            d.rf.context(d, attempt, json.dumps(report | dict(findings=['unrelated', *report['findings'][1:]])))
        raw.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'CE evidence'):
            d.rf.authorize(d, attempt, receipt, ctx['token'], 'fix', 'owner', 'agent')
        raw.write_text(merged)
        d.rf.authorize(d, attempt, receipt, ctx['token'], 'fix', 'owner', 'agent')
        raw.unlink()
        self.assertEqual(d.rf.replay(d)['findings'], report['findings'])

    def test_partial_fix_rejects_unknown_original_or_archived_failure(self):
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        rec = d.load('recovery')
        bad = dict(rec, report=dict(status='failed', reason='unknown_failure'))
        for stopped in (bad, dict(rec, history=[dict(recovery=bad)])):
            d.store('recovery', stopped)
            report['local_evidence']['recovery_token'] = d.recovery_context()
            with self.assertRaisesRegex(ValueError, 'unclassified original failure'):
                d.rf.context(d, attempt, json.dumps(report))
            self.assertFalse(d.rf.active(d))

    def test_partial_fix_original_peer_evidence(self):
        _, _, report = self.partial_review()
        rec = d.load('recovery')
        attempt = dict(run_id='fixture', round=1, limit=10)
        for peer in [dict(status='completed', usable_receipt=True), dict(status='not_run', usable_receipt=False),
                     *(dict(report['external_review'], status=status, **signal)
                       for status in ('failed', 'local_fallback')
                       for signal in (dict(acp_outcome='refusal'), dict(acpx_exit=5), dict(message_chunks=1)))]:
            stopped = self.report(coverage_complete=False, missing_tasks=[], prerequisites=[], external_review=peer)
            bad = dict(rec, report=stopped)
            for archived in (False, True):
                d.store('recovery', dict(rec, history=[dict(recovery=bad)]) if archived else bad)
                report['local_evidence']['recovery_token'] = d.recovery_context()
                with self.subTest(peer=peer, archived=archived), self.assertRaises(ValueError):
                    d.rf.context(d, attempt, json.dumps(report))
                self.assertFalse(d.rf.active(d))

    def test_stale_replacement_watch_tracks_recovery_progress(self):
        import run_watch as rw
        self.partial_review()
        full = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(d.recovery_context(), full)
        self.enterContext(patch.object(d, 'stage', return_value='changed review method'))
        with self.assertRaises(ValueError) as stale:
            d.recovered_report()
        error = str(stale.exception)

        def advice():
            replacement = d.load('replacement') if d.file_for('replacement').exists() else None
            return rw._failure_recovery_options(
                'fixture', 'modules.implementation_route', error, None, recovery_active=d.load('recovery'),
                stage_blocker_active=None, has_decisions=False, replacement=replacement)[0]

        self.assertIn('fresh-review-artifacts', advice())
        binding = dict(run_dir=str(self.out), scope_id='fresh')
        with patch.object(d, 'stage_adapter', return_value='ce-code-review'), \
                patch.object(d, '_new_ce_binding', return_value=binding), \
                patch.object(d, '_check_ce_binding', return_value=str(self.out)), \
                patch.object(d, '_review_stage', return_value='prompt'):
            d.fresh_review_artifacts(d.recovery_context())
            self.assertIn('record-review-failure', advice())
            token = d.record_review_failure(d.recovery_context(), dict(
                status='failed', reason='artifact_incomplete missing_reviewers=local'))
            self.assertIn('resume-review-artifacts', advice())
            d.supply_review(token, full)
            self.assertTrue(d.recovered_report()['coverage_complete'])
            self.assertIn('workflow resume', advice())
            self.assertNotIn('fresh-review-artifacts', advice())

    def test_partial_fix_repair_retires_grant(self):
        path, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        key = d.rf.active(d)
        self.assertEqual(d.code_route(), 'fix')
        d.rf.start(d, token)
        original = path.read_bytes()
        path.write_text('edits')
        d.review_patch_path().unlink()
        with self.assertRaises(ValueError):
            d.recovery_context('repair-patch')
        self.assertEqual(d.rf.active(d), key)
        path.write_bytes(original)
        d.recovery_context('repair-patch')
        self.assertFalse(d.rf.active(d))
        self.assertEqual(d.load('recovery')['retired_fix'], key)
        self.assertFalse(d.file_for('fix-receipt').exists())
        with self.assertRaises(ValueError):
            d.rf.context(d, attempt, raw)
        report['local_evidence']['recovery_token'] = d.recovery_context()
        with self.assertRaisesRegex(ValueError, 'fix-only grant retired'):
            d.rf.context(d, attempt, json.dumps(report))
        with self.assertRaisesRegex(ValueError, 'fresh review'):
            d.begin('code')
        d.supply_review(d.recovery_context(), self.report(missing_tasks=[], decisions=[], prerequisites=[]))
        self.assertEqual(d.begin('code'), sha)

    def test_partial_fix_flow_policy(self):
        _, _, report = self.partial_review()
        cfg = self.out / 'policy.yaml'
        cfg.write_text('{require_independent_peer: true}')
        with patch.object(d.pr, 'Path', return_value=cfg), self.assertRaisesRegex(ValueError, 'policy'):
            d.rf.context(d, dict(run_id='fixture', round=1, limit=10), json.dumps(report))
        self.assertIn('stable role IDs', d._review_stage('code_review', '', ''))
        workflow = (d.WORKFLOWS / d.wc.WORKFLOW_SUBPATH).read_text()
        self.assertNotIn('name the reason in blockers', workflow)
        self.assertIn('bare reviewer IDs in missing_tasks', workflow)

    def test_partial_fix_mixed_original_stop(self):
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        rec = d.load('recovery')
        for extra in (dict(blockers=['unknown']), dict(prerequisites=['restore database']),
                      dict(external_review=dict(status='failed', usable_receipt=False, failure_class='other')),
                      dict(artifact_failure=dict(failure_class='unknown')), dict(decisions=['choose behavior'])):
            with self.subTest(extra=extra):
                d.store('recovery', dict(rec, report=dict(rec['report'], **extra)))
                report['local_evidence']['recovery_token'] = d.recovery_context()
                with self.assertRaises(ValueError):
                    d.rf.context(d, attempt, json.dumps(report))
                self.assertFalse(d.rf.active(d))

    def test_partial_fix_role_and_peer_policy(self):
        import review_fixes as rf
        _, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        meta = d.load('review-patch')
        partial = dict(kind='code', scope=meta['scope'], base=meta['base'], head=sha,
                       patch_sha256=meta['patch_sha256'])
        for extra in (dict(review_policy=dict(require_independent_peer=True)), dict(roster=['local', 'tests'])):
            d.store('partial-review', dict(partial, **extra))
            with self.assertRaises(ValueError):
                rf.context(d, attempt, json.dumps(report))
        d.file_for('partial-review').unlink()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / 'policy.yaml'
            cfg.write_text('"require_independent_peer": true\nstrict_independent_peer: false\n')
            with patch.object(d.pr, 'Path', return_value=cfg):
                self.assertTrue(d.pr._read_ce_peer_config()['require_independent_peer'])
        rec = d.load('recovery')
        for key in ('missing_tasks', 'history'):
            if key == 'missing_tasks':
                rec['report']['missing_tasks'] = ['tests', 'external_peer']
            else:
                rec['report']['missing_tasks'] = []
                failure = dict(failure_class='artifact_incomplete', missing_reviewers=['tests'])
                rec['history'] = [dict(recovery=dict(rec, report=dict(artifact_failure=failure)))]
            d.store('recovery', rec)
            report['local_evidence']['recovery_token'] = d.recovery_context()
            with self.assertRaises(ValueError):
                rf.context(d, attempt, json.dumps(report))

    def test_partial_fix_rejections(self):
        import review_fixes as rf
        path, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = rf.context(d, attempt, raw)['token']
        local = report['local_evidence']
        for delta in (dict(findings=[]), dict(missing_tasks=['security']), dict(coverage_complete=True),
                      dict(local_evidence=dict(local, validated=False)), dict(decisions=['product']),
                      dict(prerequisites=['external_peer.preflight', 'unknown']), dict(blockers=['other']),
                      dict(local_evidence=dict(local, completed_roles=[])), dict(artifact_failure={}),
                      dict(external_review=dict(report['external_review'], failure_class='permission_denied'))):
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                rf.validate(d, dict(report, **delta), local['recovery_token'])
        def rejected():
            with self.assertRaises(ValueError):
                rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
            self.assertFalse(rf.active(d))
        attempt['run_id'] = 'wrong'
        rejected()
        attempt['run_id'] = 'fixture'
        with patch.object(d.pr, '_read_ce_peer_config', return_value=dict(require_independent_peer=True)):
            rejected()
        with patch.object(d, 'stage', return_value='different provider'):
            rejected()
        patch_file = d.review_patch_path()
        old = patch_file.read_bytes()
        patch_file.write_bytes(b'changed')
        rejected()
        patch_file.write_bytes(old)
        path.write_text('unrelated')
        rejected()
        self.assertEqual(d.head(), sha)
        self.assertFalse(d.file_for('fix-receipt').exists())

    def test_partial_fix_full_replacement_retires_grant(self):
        import review_fixes as rf
        _, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = rf.context(d, attempt, raw)['token']
        rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        key = rf.active(d)
        self.assertEqual(d.code_route(), 'fix')
        stale = d.fix_receipt()
        rf.start(d, token)
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(complete=False, evidence='no edits', blocker=None))
        blocker = d.load('stage-blocker')
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(complete=True, evidence='no edits', blocker=None))
        self.assertEqual(d.load('stage-blocker'), blocker)
        d.sd.prepare_stage_resume(d, resume_from='fix', note='resolved')
        full = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(d.recovery_context(), full)
        self.assertFalse(rf.active(d))
        self.assertTrue(d.file_for(key).exists())
        self.assertEqual(d.code_route(), 'review')
        with self.assertRaises(ValueError):
            d.review_action(sha, stale)
        self.assertEqual(d.review_action(sha, d.review_receipt('code', sha, full)), 'clean')

    def prepare_partial_fix_retry(self):
        import review_fixes as rf
        import subprocess
        path, sha, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = rf.context(d, attempt, raw)['token']
        rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        recovered = d.review_receipt('code', sha, '{}')
        self.assertEqual(d.review_action(sha, recovered), 'fix')
        d.fix_receipt()
        rf.start(d, token)
        fix = json.dumps(dict(complete=True, evidence='verification', blocker=None))
        with self.assertRaises(ValueError):
            d.check_fix(sha, fix)
        path.write_text('fix\n')
        fix = dict(complete=True, evidence=rf.capture(d, token) + ' verification', blocker=None)
        evidence = d.check_fix(sha, fix)
        with patch.object(d, 'verify', side_effect=subprocess.CalledProcessError(1, 'tests')):
            with self.assertRaises(subprocess.CalledProcessError):
                d.finish('code', sha, recovered, evidence)
        self.assertEqual(d.head(), sha)
        self.assertTrue(rf.active(d))
        self.assertFalse(d.code_journal().exists())
        blocker = d.load('stage-blocker')
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(fix, evidence='wrong'))
        self.assertEqual(d.load('stage-blocker'), blocker)
        with self.assertRaises(ValueError):
            d.fix_receipt()
        d.sd.prepare_stage_resume(d, resume_from='fix', note='environment restored')
        return sha

    def test_partial_fix_claim_prevents_replay_and_dispatch(self):
        import provider_inspect
        _, _, report = self.partial_review()
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        with self.assertRaisesRegex(ValueError, 'fix-only authorization'):
            provider_inspect._inspect_code_review_or_fix_stage(
                d, dict(head=d.head(), observed_git=dict(dirty=False), arts={'fix-receipt': None},
                        parent_home=d.HOME, parent_kind='original', stored_parent=None, original_limits={}),
                target_kind='module', active_scope='U1,U2', base_sha=self.sha, rounds_since_sha=self.sha,
                scope_ctx=d.load('scope'), remaining_modules=[], fix_stage='fix_code', review_stage='code_review',
                budget_exhausted_msg='', dirty_review_msg='')
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir'))
        claim = d.lr.parent_claim_path(gitdir, d.lr.SWITCH_DIR_NAME, 'fixture')
        claim.parent.mkdir(parents=True)
        claim.write_text('{}')
        for route in (d.implementation_route, d.code_route):
            with self.assertRaisesRegex(ValueError, 'provider switch'):
                route()
        claim.unlink()
        self.assertEqual(d.code_route(), 'fix')
        claim.write_text('{}')
        with self.assertRaisesRegex(ValueError, 'provider switch'):
            d.rf.start(d, token)
        self.assertFalse(d.file_for(d.rf.active(d) + '-started').exists())

    def test_partial_fix_interrupted_journal(self):
        sha = self.prepare_partial_fix_retry()
        with patch.object(d.rc, 'finalize_staged_commit', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            d.code_route()
        journal = d.code_journal()
        data = journal.read_bytes()
        for path in (journal, Path('feature'), Path('unrelated')):
            original = path.read_bytes() if path.exists() else None
            path.write_text('other edit')
            with self.subTest(path=path), self.assertRaises(ValueError):
                d.select()
            self.assertEqual(d.head(), sha)
            self.assertEqual(path.read_text(), 'other edit')
            if original is None:
                path.unlink()
            else:
                path.write_bytes(original)
        d.select()
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'review')
        self.assertFalse(d.rf.active(d))
        self.assertEqual(journal.read_bytes(), data)
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertFalse(d.file_for('clean').exists())

    def test_partial_fix_does_not_retry_rejected_hook(self):
        sha = self.prepare_partial_fix_retry()
        hooks = self.out / 'hooks'
        hooks.mkdir()
        d.git('config', 'core.hooksPath', str(hooks))
        hook = hooks / 'pre-commit'
        hook.write_text('#!/bin/sh\nexit 1\n')
        hook.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'git status'):
            d.code_route()
        hook.unlink()
        with self.assertRaisesRegex(ValueError, 'may have invoked a hook'):
            d.code_route()
        self.assertEqual(d.head(), sha)
        self.assertNotIn('prepare', d.load('code-commit'))

    def test_partial_fix_failed_verification(self):
        import run_watch as rw
        self.prepare_partial_fix_retry()
        node = 'modules.review_code.code_route'
        with patch.object(d, 'verify', side_effect=d.subprocess.CalledProcessError(1, 'tests')):
            with self.assertRaisesRegex(ValueError, 'diagnostics=') as stopped:
                d.code_route()
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['attempt'], 2)
        error = str(stopped.exception)
        self.assertTrue(rw.stage_blocker_applies(node, error, blocker))
        self.assertFalse(rw.stage_blocker_applies(node, 'unrelated failure', blocker))
        advice = rw._failure_recovery_options('fixture', node, error, None, recovery_active=None,
                                              stage_blocker_active=blocker, has_decisions=False)
        self.assertIn('resume-stage', advice[0])
        d.sd.prepare_stage_resume(d, resume_from='fix')
        self.assertEqual(d.code_route(), 'again')
        self.assertFalse(d.rf.active(d))

    def test_partial_fix_interrupted_retry(self):
        sha = self.prepare_partial_fix_retry()
        commit = d.commit_review

        def interrupt(*args, **kwargs):
            commit(*args, **kwargs)
            raise KeyboardInterrupt

        with patch.object(d, 'commit_review', side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            d.code_route()
        landed = d.head()
        self.assertNotEqual(landed, sha)
        d.select()
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.committed_code_result(), 'again')
        self.assertEqual(d.head(), landed)
        self.assertFalse(d.rf.active(d))

    def test_partial_fix_cli(self):
        import shutil
        import subprocess
        from uuid import uuid4
        from plan_acceptance import run_identity
        import review_fixes as rf

        run_id = str(uuid4())
        repo = Path.cwd()
        work = self.out / 'work'
        branch = d.git('branch', '--show-current')
        d.git('switch', '--detach')
        d.git('worktree', 'add', str(work), branch)
        os.chdir(work)
        root = self.out.resolve()
        artifacts = root / 'artifacts/runs' / run_id
        artifacts.mkdir(parents=True)
        os.environ['ARTIFACTS_DIR'] = str(artifacts)
        d.init()
        _, _, report = self.partial_review()
        identity = run_identity(d)
        d.store('run', identity)
        home = Path(identity['git_dir']) / 'execute-plan-runtime'
        for name in ('assets', 'scripts', 'templates'):
            shutil.copytree(d.HOME / name, home / name)
        node = 'modules.review_code.code_receipt'
        record = dict(run_id=run_id, status='failed', artifacts=dict(root=str(artifacts)), first_failed_node=node,
                      nodes=[dict(node_id=n, state='failed', failure_kind='child_failed')
                             for n in ('modules', 'modules.review_code')] + [dict(node_id=node, state='failed',
                      error=f'error; recovery: {d.file_for("recovery")}; inspect the receipt')])
        run = dict(id=run_id, status='failed', workflow_name='execute-plan', working_path=str(Path.cwd()),
                   output_root=str(root), completed_at='2026-01-01T12:00:00Z', terminal_record=record, codebase_id='repo',
                   metadata=dict(inputs=dict(home=str(home), plan=str(self.plan), rev=self.sha),
                                 workflow_source=dict(origin=str(home / 'assets'))),
                   loop_rounds=[dict(loop_group_path=[dict(groupId=g, iteration=1) for g in ('modules','review_code')])])
        (root / 'workflow.json').write_text(json.dumps(run))
        (root / 'project.json').write_text(json.dumps(dict(projects=[dict(id='repo', kind='repo', default_cwd=str(repo))])))
        fake = root / 'archon'
        fake.write_text('#!/bin/sh\ncat "$(dirname "$0")/$1.json"\n')
        fake.chmod(0o755)
        os.environ['PATH'] = str(root) + os.pathsep + os.environ['PATH']
        receipt = root / 'partial.json'
        receipt.write_text(json.dumps(report))
        inspect = ['--run', run_id, '--receipt', str(receipt)]
        # A 0.10.0 snapshot (8b561dc) ships review_fixes.py and the workflow marker but predates CE digest
        # binding. Both fix-only commands must refuse it with the full replacement-review path, not migrate.
        pinned_rf = home / 'scripts/review_fixes.py'
        current_rf = pinned_rf.read_text()
        pinned_rf.write_text(current_rf.replace('def validate_ce(', 'def legacy_unbound_ce(', 1))
        (home / 'SKILL.md').write_text('---\nname: execute-plan\nmetadata:\n  version: "0.10.0"\n---\n')
        legacy = rf.dispatch('review-fix-context', *inspect)
        self.assertFalse(legacy['eligible'])
        for text in ('unsupported pinned runtime 0.10.0', 'recovery-context', 'supply-review'):
            self.assertIn(text, legacy['reasons'][0])
        self.assertNotIn('token', legacy)
        with self.assertRaisesRegex(ValueError, 'unsupported pinned runtime 0.10.0'):
            rf.dispatch('authorize-review-fixes', '--run', run_id, '--context', 'e30=', '--reason', 'fix now')
        self.assertFalse(rf.active(d))
        pinned_rf.write_text(current_rf)
        (home / 'SKILL.md').unlink()
        ctx = rf.dispatch('review-fix-context', *inspect)
        self.assertTrue(ctx['eligible'], ctx)
        args = ['--run', run_id, '--context', ctx['token'], '--reason', 'fix now']
        receipt.write_text(json.dumps(report) + '\n')
        with self.assertRaisesRegex(ValueError, 'stale context'):
            rf.dispatch('authorize-review-fixes', *args)
        self.assertFalse(rf.active(d))
        receipt.write_text(json.dumps(report))
        # A retry needs a new token and proof of the original receipt stop.
        original = record['nodes'][-1]
        original['error'] = d.load('recovery')['reason'] + f'; recovery: {d.file_for("recovery")}; inspect the receipt'
        run['completed_at'] = '2026-01-01T12:05:00Z'
        blocked = 'blocked review: inspect recovery artifact and supply a fresh review'
        for first, group in [('continued_module_review.code_sha', 'continued_module_review'),
                             ('modules.implementation_route', 'modules.review_code')]:
            leaf = first.split('.')[-1]
            record['first_failed_node'] = first
            record['nodes'] = [dict(node_id=first.split('.')[0], state='failed', failure_kind='child_failed'),
                               dict(node_id=first, state='failed', error=f"Bash node '{leaf}' failed [exit 1]: {blocked}")]
            prior = dict(original, node_id=group + '.code_receipt')
            reviewed = dict(node_id=group + '.code_sha', state='completed', output=d.head())
            entry = dict(loop_group_path=[dict(groupId=g, iteration=1) for g in group.split('.')])
            run['loop_rounds'] = [entry]
            for nodes in ([], [prior], [prior, dict(reviewed, output='bad')],
                          [dict(prior, error='other failure'), reviewed]):
                entry['nodes'] = nodes
                (root / 'workflow.json').write_text(json.dumps(run))
                self.assertFalse(rf.dispatch('review-fix-context', *inspect)['eligible'])
            entry['nodes'] = [prior, reviewed]
            (root / 'workflow.json').write_text(json.dumps(run))
            ctx = rf.dispatch('review-fix-context', *inspect)
            self.assertTrue(ctx['eligible'], ctx)
            self.assertEqual(ctx['attempt']['round'], 1)
            with self.assertRaisesRegex(ValueError, 'stale context'):
                rf.dispatch('authorize-review-fixes', *args)
            args[3] = ctx['token']
        cmd = [sys.executable, d.__file__, 'authorize-review-fixes', *args]
        procs = [subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(2)]
        for proc in procs:
            stdout, stderr = proc.communicate(timeout=60)
            self.assertEqual(proc.returncode, 0, stderr)
            self.assertEqual(json.loads(stdout), rf.STATUS)
        self.assertEqual(d.load(rf.active(d))['audit']['authorized_by'], 'direct-human')
        self.assertEqual(d.sd.stage_status(d)['review_fixes'], dict(rf.STATUS, phase='ready'))
        (home / 'scripts/review_fixes.py').unlink()
        self.assertIn('unsupported runtime', rf.dispatch('review-fix-context', *inspect)['reasons'][0])

    def test_partial_fix_cycle(self):
        import review_fixes as rf
        path, sha, report = self.partial_review()
        original = d.file_for('recovery').read_bytes()
        with self.assertRaises(ValueError):
            d.supply_review(d.recovery_context(), report)
        attempt = dict(run_id='fixture', round=1, limit=10)
        raw = json.dumps(report)
        ctx = rf.context(d, attempt, raw)
        self.assertEqual(ctx['counts']['P1'], 2)
        rf.authorize(d, attempt, raw, ctx['token'], 'fix now', 'nex', 'pi')
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(d.fix_sha(), sha)
        effective = d.fix_receipt()
        self.assertEqual(effective['findings'], report['findings'])
        self.assertEqual(effective['external_review'], report['external_review'])
        self.assertEqual(d.file_for('recovery').read_bytes(), original)
        self.assertEqual(d.fix_receipt(), effective)
        import shlex
        import subprocess
        method = d.workflow_stage('fix')
        start, capture = [shlex.split(part) for part in method.split('`')[1::2] if '-fix-edits ' in part]
        subprocess.run(start, check=True)
        with self.assertRaises(ValueError):
            rf.start(d, ctx['token'])
        path.write_text('fixed feature\n')
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(complete=True, evidence='verified', blocker=None))
        delivery = subprocess.check_output(capture, text=True).strip()
        fix = dict(complete=True, evidence=delivery + ' verified', blocker=None)
        unrelated = Path('unrelated')
        unrelated.write_text('later')
        with self.assertRaises(ValueError):
            d.check_fix(sha, fix)
        unrelated.unlink()
        evidence = d.check_fix(sha, fix)
        path.write_text('unrelated\n')
        with self.assertRaises(ValueError):
            d.finish('code', sha, effective, evidence)
        path.write_text('fixed feature\n')
        d.select()
        self.assertEqual(d.implementation_route(), 'review')
        with patch.object(d, 'committed_code_result', side_effect=InterruptedError('after commit')):
            with self.assertRaises(InterruptedError):
                d.code_route()
        committed = d.head()
        self.assertNotEqual(committed, sha)
        self.assertEqual(d.implementation_route(), 'review')
        self.assertEqual(d.head(), committed)
        self.assertEqual(d.committed_code_result(), 'again')
        self.assertFalse(d.file_for('clean').exists())
        self.assertEqual(d.code_journal().read_text().count('authorized_for_fixes_only'), 1)
        self.assertEqual(d.code_route(), 'review')
        base = d.load('partition')['partition_sha']
        new_sha = d.begin('code')
        self.assertEqual(new_sha, committed)
        self.assertEqual(d.verified_review_patch_metadata()['base'], base)
        self.assertEqual(d.review_patch_path().read_bytes(), subprocess.check_output(
            ['git', 'diff', '--no-ext-diff', '--no-textconv', '--binary', base, committed, *d.review_pathspec()]))
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', new_sha, report)
        with self.assertRaises(ValueError):
            d.implementation_route()
        full = self.report(missing_tasks=[], decisions=[], prerequisites=[])
        d.supply_review(d.recovery_context(), full)
        self.assertEqual(d.review_action(new_sha, d.review_receipt('code', new_sha, full)), 'clean')

    def test_recovered_code_finish_rechecks_evidence_before_staging(self):
        path, sha = self.start_review()
        fresh = self.report(findings=['fix feature'], missing_tasks=[], decisions=[], prerequisites=[])
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(blockers=['interrupted']))
        d.supply_review(d.recovery_context(), fresh)
        effective = d.review_receipt('code', sha, fresh)
        self.assertEqual(d.review_action(sha, effective), 'fix')
        path.write_text('fixed feature\n')
        evidence = check_fixture_fix(d, sha, effective)
        before = d.git('write-tree')

        def rejected(report):
            with self.assertRaises(ValueError):
                d.finish('code', sha, report, evidence)
            self.assertEqual(d.head(), sha)
            self.assertEqual(d.git('write-tree'), before)
            self.assertFalse(d.code_journal().exists())

        rejected(fresh)  # stripped token
        rejected({**effective, 'summary': 'different report'})
        replacement = d.load('replacement')
        d.file_for('replacement').unlink()
        rejected(effective)
        d.store('replacement', {**replacement, 'token': 'obsolete'})
        rejected(effective)
        d.store('replacement', replacement)
        scope = d.load('scope')
        d.store('scope', {**scope, 'scope': 'another module'})
        rejected(effective)
        d.store('scope', scope)
        patch_path = self.out / 'execute-plan-review.diff'
        expected = patch_path.read_bytes()
        patch_path.unlink()
        rejected(effective)
        patch_path.write_bytes(expected)
        self.assertEqual(d.finish('code', sha, effective, evidence), 'again')
        self.assertFalse(d.pending_review('code'))

    def test_invalid_implementation_skills_cannot_mark_verified(self):
        self.start_review()
        with self.assertRaisesRegex(ValueError, 'skills'):
            d.implemented(dict(status='complete', not_published=True, verification='ok', skills='invalid'))
        self.assertFalse(d.file_for('verified').exists())
        with self.assertRaisesRegex(ValueError, 'unverified'):
            d.implementation_route()

    def test_code_recovery_token_binds_git_patch_bytes(self):
        _, sha = self.start_review()
        patch_path = self.out / 'execute-plan-review.diff'
        before = patch_path.read_bytes()
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self.report(blockers=['review interrupted']))
        token = d.recovery_context()
        # Change only Git's rendering and provide the matching new authoritative bytes + metadata.
        d.git('config', 'diff.noprefix', 'true')
        d.prepare_review_patch(d.load('scope'), sha)
        self.assertNotEqual(before, patch_path.read_bytes())
        self.assertNotEqual(token, d.recovery_context())

    def test_retry_policy_only_in_normal_review_methods(self):
        for method in ('plan_review', 'code_review'):
            self.assertEqual(d.workflow_stage(method).count('retry only that task'), 1)
        for method in ('implement', 'fix'):
            self.assertEqual(d.workflow_stage(method), d.stage(method))

    def test_empty_module_after_fix_cannot_pass(self):
        path, reviewed = self.start_review()
        path.unlink()
        finish_code(d, reviewed, self.report(findings=['remove feature']))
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
            finish_code(d, reviewed, self.report(findings=['change']))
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
            finish_code(d, reviewed, self.report(findings=['fix']))
        self.assertEqual(d.head(), reviewed)
        self.assertEqual(path.read_text(), 'working fix\n')
        with self.assertRaises(ValueError):
            d.advance('U1,U2')

    def test_file_directory_replacements_round_trip(self):
        path, reviewed = self.start_review()
        path.unlink(); path.mkdir(); child = path / 'part.txt'; child.write_text('part\n')
        self.assertEqual(finish_code(d, reviewed, self.report(findings=['split'])), 'again')
        self.assertEqual(d.git('show', 'HEAD:feature/part.txt'), 'part')
        reviewed = d.begin('code'); child.unlink(); path.rmdir(); path.write_text('combined\n')
        self.assertEqual(finish_code(d, reviewed, self.report(findings=['combine'])), 'again')
        self.assertEqual(d.git('show', 'HEAD:feature'), 'combined')
        self.assertFalse(d.dirty())

    def test_module_reviews_accumulated_diff(self):
        d.prepare(self.proposal('U1', 'U2'), self.sha)
        partition_sha = d.load('partition')['partition_sha']
        ctx = d.select()
        Path('feature.md').write_text('implemented')
        d.git('add', 'feature.md')
        d.git('commit', '-qm', 'implement')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'fixture'})
        first = d.begin('code')
        Path('feature.md').write_text('fixed')
        self.assertEqual(finish_code(d, first, self.report(findings=['fix'])), 'again')
        self.assertEqual(d.finish('code', d.begin('code'), self.report()), 'clean')
        self.assertEqual(ctx['base'], partition_sha)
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
        self.assertEqual(d.load('scope')['base'], partition_sha)
        reviewed = d.begin('code')
        self.assertIn('feature.md', patch_path.read_text())
        self.assertIn('adapter.md', patch_path.read_text())
        self.assertNotIn('code-review.md', patch_path.read_text())
        self.assertNotIn('plan-modules.md', patch_path.read_text())
        Path('adapter.md').write_text('works with feature')
        self.assertEqual(finish_code(d, reviewed, self.report(findings=['integration'])), 'again')
        self.assertEqual(d.finish('code', d.begin('code'), self.report()), 'clean')
        log = Path('docs/dev/plans/feature-code-review.md').read_text()
        self.assertEqual(log.count('## final-plan @'), 2)
