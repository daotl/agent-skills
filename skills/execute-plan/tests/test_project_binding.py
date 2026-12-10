"""Approval preflight against real Archon and Git; only the workflow intake node runs."""
from contextlib import redirect_stderr
import io
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d


class ArchonTestIsolationTest(unittest.TestCase):
    def test_git_fixture_does_not_write_callers_staged_index(self):
        from test_execute_plan import ExecutePlanTest
        with tempfile.TemporaryDirectory() as tmp:
            caller = Path(tmp).resolve()
            env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
            env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1')
            subprocess.run(['git', 'init', '-qb', 'caller', str(caller)], env=env, check=True)
            (caller / 'operator.txt').write_text('staged only\n')
            subprocess.run(['git', '-C', str(caller), 'add', 'operator.txt'], env=env, check=True)
            index = caller / '.git/index'
            saved = index.read_bytes()
            for case in (ProjectBindingTest, ExecutePlanTest):
                with self.subTest(case=case.__name__), patch.dict(os.environ, {**env, 'GIT_INDEX_FILE': str(index)}, clear=True):
                    fixture = case()
                    try:
                        fixture.setUp()
                        if case is ProjectBindingTest:
                            fixture.init()
                    finally:
                        fixture.doCleanups()
                        self.assertEqual(saved, index.read_bytes())

    def test_binding_fixture_overrides_inherited_database_url(self):
        # --version reports the real backend selection without opening the database.
        with patch.dict(os.environ, DATABASE_URL='postgresql://127.0.0.1:1/never-connect'):
            fixture = ProjectBindingTest()
            try:
                fixture.setUp()
                self.assertIn('Database: sqlite', subprocess.check_output(['archon', '--version'], text=True))
            finally:
                fixture.doCleanups()


class ProjectBindingTest(unittest.TestCase):
    plan = 'docs/plans/test-plan.md'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        self.enterContext(patch.dict(os.environ, ARCHON_HOME=str(self.root / 'archon')))
        isolate_fixture_env(os.environ)
        source = self.root / 'source'
        workflow = source / '.archon/workflows/execute-plan.yaml'
        workflow.parent.mkdir(parents=True)
        workflow.write_text('name: execute-plan\ndescription: Validate the approved checkout\ninputs:\n'
                            '  plan: {required: true}\n  rev: {required: true}\n  home: {required: true}\n'
                            'nodes:\n  - id: intake\n    bash: python3 "$INPUTS_HOME/scripts/execute_plan.py" init\n')
        self.enterContext(patch.object(d, 'WORKFLOWS', source))
        self.repo = self.root / 'checkout'

    def init(self, *options):
        d.git('init', '-qb', 'main', *options, str(self.repo))
        os.chdir(self.repo)
        plan = Path(self.plan)
        plan.parent.mkdir(parents=True)
        plan.write_text('One change\n')
        d.git('add', self.plan)
        d.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'plan')

    def projects(self):
        return d.archon_json(os.environ, 'list')['projects']

    def test_changed_origin_cannot_bind_to_old_project(self):
        self.init()
        other = self.root / 'other'
        d.git('clone', '-q', str(self.repo), str(other))
        d.git('remote', 'add', 'origin', 'git@github.com:fixture/a.git')
        d.git('-C', str(other), 'remote', 'set-url', 'origin', 'git@github.com:fixture/b.git')
        for path in (self.repo, other):
            d.archon_json(os.environ, 'add', str(path))
        registered = self.projects()
        d.git('remote', 'set-url', 'origin', 'https://github.com/FIXTURE/B')
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'different clone'):
            d.approve(self.plan, d.head())
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))
        self.assertEqual(self.projects(), registered)

    def commit_remote_config(self, name):
        path = Path('.archon/config.yaml')
        path.parent.mkdir(exist_ok=True)
        path.write_text(f'worktree: {{remote: "{name}", baseBranch: main}}\n')
        d.git('add', str(path))
        d.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'select remote')

    def test_only_selected_remote_can_bind_on_first_use_and_reuse(self):
        self.init()
        other = self.root / 'other'
        d.git('clone', '-q', str(self.repo), str(other))
        d.git('-C', str(other), 'remote', 'set-url', 'origin', 'https://github.com/fixture/b.git')
        d.archon_json(os.environ, 'add', str(other))
        d.git('remote', 'add', 'origin', 'git@github.com:fixture/a.git')
        d.git('remote', 'add', 'upstream', 'git@github.com:fixture/b.git')
        self.commit_remote_config('origin')
        linked = self.root / 'linked'
        d.git('worktree', 'add', '-qb', 'linked', str(linked))
        os.chdir(linked)
        self.commit_remote_config('upstream')
        for attempt in ('first registration', 'reuse'):
            with self.subTest(attempt=attempt):
                before = self.projects()
                trees = d.git('worktree', 'list', '--porcelain')
                with self.assertRaisesRegex(ValueError, 'different clone|disagree'):
                    d.approve(self.plan, d.head())
                self.assertEqual(self.projects(), before)
                self.assertEqual(d.git('worktree', 'list', '--porcelain'), trees)
            os.chdir(self.repo)
            if attempt == 'reuse':
                d.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-qm', 'next approval')
            d.approve(self.plan, d.head())  # B is registered but unselected here.
            self.assertEqual(len(self.projects()), 2)
            os.chdir(linked)

    def assert_refused_before_allocation(self, reason):
        projects = self.projects()
        trees = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, reason):
            d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), projects)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), trees)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

    def retire_nested_checkout(self, outer, url=None):
        nested = outer / 'legacy'
        d.git('init', '-qb', 'main', str(nested))
        d.git('-C', str(nested), '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
              'commit', '--allow-empty', '-qm', 'legacy')
        if url:
            d.git('-C', str(nested), 'remote', 'add', 'origin', url)
        old = d.archon_json(os.environ, 'add', str(nested))['project']
        self.assertEqual(old['repository_url'], url)
        nested.rename(self.root / 'moved-checkout')
        nested.mkdir()
        self.assertEqual(d.git_path(nested, '--show-toplevel'), outer)
        return nested

    def test_hook_index_cannot_reach_approval_or_run_worktree(self):
        self.init()
        (self.repo / 'operator.txt').write_text('staged only\n')
        d.git('add', 'operator.txt')
        index = self.repo / '.git/index'
        saved = index.read_bytes()
        rev = d.head()
        with patch.dict(os.environ, GIT_INDEX_FILE=str(index)):
            with self.assertRaisesRegex(ValueError, 'GIT_INDEX_FILE'):
                d.approve(self.plan, rev)
        self.assertEqual(index.read_bytes(), saved)
        self.assertEqual(self.projects(), [])
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

    def test_former_nested_checkout_cannot_claim_the_approving_repo(self):
        self.init()
        d.git('remote', 'add', 'origin', 'https://github.com/fixture/current.git')
        self.retire_nested_checkout(self.repo)
        self.assert_refused_before_allocation('not a Git checkout root')

    def test_valid_parent_registration_survives_unrelated_retired_child(self):
        self.init()
        url = 'https://github.com/fixture/outer.git'
        d.git('remote', 'add', 'origin', url)
        parent = d.archon_json(os.environ, 'add', str(self.repo), '--base-branch', 'main')['project']
        self.retire_nested_checkout(self.repo, 'https://github.com/fixture/inner.git')
        before = self.projects()
        self.assertEqual(d.archon_json(os.environ, 'add', str(self.repo))['project']['id'], parent['id'])
        d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), before)
        d.git('remote', 'set-url', 'origin', 'https://github.com/fixture/inner.git')
        with self.assertRaisesRegex(ValueError, 'different clone'):
            d.approve(self.plan, d.head())

    def test_unrelated_legacy_directory_cannot_inherit_its_parents_remote(self):
        self.init()
        url = 'https://github.com/fixture/current.git'
        d.git('remote', 'add', 'origin', url)
        d.archon_json(os.environ, 'add', str(self.repo), '--base-branch', 'main')
        outer = self.root / 'unregistered-clone'
        d.git('clone', '-q', str(self.repo), str(outer))
        d.git('-C', str(outer), 'remote', 'set-url', 'origin', url)
        stale = self.retire_nested_checkout(outer)
        before = self.projects()
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            d.approve(self.plan, d.head())
        self.assertIn(str(stale), warnings.getvalue())
        self.assertEqual(self.projects(), before)

    def test_uncommitted_config_cannot_override_approved_remote(self):
        self.init()
        d.git('remote', 'add', 'origin', 'https://github.com/fixture/a.git')
        d.git('remote', 'add', 'upstream', 'https://github.com/fixture/b.git')
        self.commit_remote_config('upstream')
        Path('.archon/config.yaml').write_text('worktree: {remote: origin}\n')
        self.assert_refused_before_allocation('approved.*remote')
        # Non-routing edits are not a reason to block the approved checkout.
        Path('.archon/config.yaml').write_text('worktree: {remote: upstream, baseBranch: main}\n# local note\n')
        d.approve(self.plan, d.head())
        self.assertEqual(self.projects()[0]['repository_url'], 'https://github.com/fixture/b.git')

    def test_ignored_config_absent_from_approval_cannot_select_remote(self):
        self.init()
        d.git('remote', 'add', 'origin', 'https://github.com/fixture/a.git')
        d.git('remote', 'add', 'upstream', 'https://github.com/fixture/b.git')
        Path('.git/info/exclude').write_text('.archon/\n')
        Path('.archon').mkdir()
        Path('.archon/config.yaml').write_text('worktree: {remote: upstream}\n')
        self.assertFalse(d.git('status', '--porcelain'))
        self.assert_refused_before_allocation('approved.*remote')

    def test_relative_remote_must_keep_its_identity_in_run_directory(self):
        self.init()
        run_parent = self.root / 'checkout-execute-plan-runs'
        run_parent.mkdir()
        for base in (self.root, run_parent):
            d.git('clone', '-q', '--bare', str(self.repo), str(base / 'origin.git'))
        other = self.root / 'other'
        d.git('clone', '-q', str(run_parent / 'origin.git'), str(other))
        d.archon_json(os.environ, 'add', str(other))
        d.git('remote', 'add', 'origin', '../origin.git')
        self.assertFalse(d.git('status', '--porcelain'))
        self.assert_refused_before_allocation('run worktree.*absolute')
        d.git('remote', 'set-url', 'origin', str(self.root / 'origin.git'))
        d.approve(self.plan, d.head())  # The absolute spelling preserves the intended repository.
        self.assertEqual(len(self.projects()), 2)

    def test_conditional_git_config_cannot_reroute_the_materialized_worktree(self):
        self.init()
        origin = 'https://github.com/fixture/a.git'
        d.git('remote', 'add', 'origin', origin)
        override = self.root / 'run-only.gitconfig'
        d.git('config', '--file', str(override), 'url.https://github.com/fixture/b.git.insteadOf', origin)
        d.git('config', f'includeIf.gitdir:{self.repo}/.git/worktrees/.path', str(override))
        self.assertEqual(d.git('remote', 'get-url', 'origin'), origin)
        with self.assertRaisesRegex(ValueError, 'run worktree remote.*workflow not started'):
            d.approve(self.plan, d.head())
        self.assertTrue(d.git('branch', '--list', 'execute-plan/*'))  # Preserve the inspected checkout.

    def test_unrelated_unreadable_legacy_remote_warns_without_blocking(self):
        self.init()
        stale = self.root / 'stale'
        d.git('clone', '-q', str(self.repo), str(stale))
        d.git('-C', str(stale), 'remote', 'remove', 'origin')
        legacy = d.archon_json(os.environ, 'add', str(stale))['project']
        self.assertIsNone(legacy['repository_url'])
        (stale / '.archon').mkdir()
        (stale / '.archon/config.yaml').write_text('worktree: {remote: retired}\n')
        d.git('remote', 'add', 'origin', 'https://github.com/fixture/a.git')
        warnings = io.StringIO()
        with redirect_stderr(warnings):
            d.approve(self.plan, d.head())
        self.assertIn(str(stale), warnings.getvalue())
        self.assertIn('warning', warnings.getvalue().lower())
        native = d.archon_json(os.environ, 'add', str(self.repo))
        self.assertFalse(native['registered'])
        self.assertEqual(native['project']['repository_url'], 'https://github.com/fixture/a.git')
        self.assertIn(legacy, self.projects())

        other = self.root / 'other'
        d.git('clone', '-q', str(self.repo), str(other))
        d.git('-C', str(other), 'remote', 'set-url', 'origin', 'https://github.com/fixture/a.git')
        os.chdir(other)
        self.assert_refused_before_allocation('different clone')
        os.chdir(stale)
        self.assert_refused_before_allocation('not a Git remote')  # Not a warning when it is the caller.

    def test_ambiguous_remotes_stop_before_registration(self):
        self.init()
        for name in ('fork', 'upstream'):
            d.git('remote', 'add', name, f'git@github.com:fixture/{name}.git')
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, r'set worktree\.remote'):
            d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), [])
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

    def test_dot_segment_conflict_matches_archon_registration(self):
        self.init()
        d.archon_json(os.environ, 'add', str(self.repo))  # Existing project with no saved remote.
        for name, url in [('owner', 'https://github.com/fixture/b.git'), ('probe', 'https://github.com/fixture/./b.git')]:
            clone = self.root / name
            d.git('clone', '-q', str(self.repo), str(clone))
            d.git('-C', str(clone), 'remote', 'set-url', 'origin', url)
        d.archon_json(os.environ, 'add', str(self.root / 'owner'))
        with self.assertRaisesRegex(ValueError, 'different clone'):
            d.archon_json(os.environ, 'add', str(self.root / 'probe'))
        d.git('remote', 'add', 'origin', 'https://github.com/fixture/./b.git')
        before = self.projects()
        with self.assertRaisesRegex(ValueError, 'different clone'):
            d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

    def test_transport_spellings_preserve_repository_identity(self):
        def identity(url):
            return subprocess.check_output(['bun', '--no-env-file', '--config=' + os.devnull, '-e',
                                            'import {remoteIdentity} from "./project_identity.mjs"; '
                                            'console.log(remoteIdentity(...Bun.argv.slice(1)))', url, str(self.root)],
                                           cwd=d.HOME / 'scripts', text=True).strip()
        self.assertEqual(identity('git@github.com:Org/Repo.git'), identity('https://github.com/org/repo/'))
        self.assertEqual(identity('ssh://git@example.com:2222/Org/Repo.git'), identity('https://example.com:2222/Org/Repo'))
        self.assertNotEqual(identity('ssh://git@example.com:2222/Org/Repo'), identity('https://example.com/Org/Repo'))
        self.assertNotEqual(identity('git@example.com:Org/Repo'), identity('https://example.com/org/repo'))
        self.init()
        linked = self.root / 'linked remote'
        d.git('worktree', 'add', '-qb', 'linked', str(linked))
        self.assertEqual(identity(linked.as_uri()), identity('checkout'))

    def test_registered_worktree_of_bare_repository(self):
        self.init()
        bare = self.root / 'bare.git'
        d.git('clone', '-q', '--bare', str(self.repo), str(bare))
        linked = self.root / 'author'
        d.git('-C', str(bare), 'worktree', 'add', '-qb', 'author', str(linked))
        os.chdir(linked)
        with self.assertRaisesRegex(ValueError, 'main checkout'):
            d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), [])
        d.archon_json(os.environ, 'add', str(linked))
        registered = self.projects()
        d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), registered)
        self.assertEqual(d.git('show', '-s', '--format=%H', d.branch(self.plan, d.head())), d.head())

    def test_separate_git_dir_registers_checkout_not_metadata(self):
        self.init('--separate-git-dir', str(self.root / 'metadata'))
        linked = self.root / 'author'
        d.git('worktree', 'add', '-qb', 'author', str(linked))
        os.chdir(linked)
        with self.assertRaisesRegex(ValueError, 'main checkout'):
            d.approve(self.plan, d.head())
        self.assertEqual(self.projects(), [])
        os.chdir(self.repo)
        d.approve(self.plan, d.head())
        project, = self.projects()
        self.assertEqual(Path(project['default_cwd']).resolve(), self.repo)
