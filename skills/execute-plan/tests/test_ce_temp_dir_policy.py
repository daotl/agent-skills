import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS_DIR = Path(__file__).resolve().parent
if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))
from fixture_env import isolate_fixture_env  # noqa: E402

SCRIPTS_DIR = TESTS_DIR.parent / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import execute_plan as d  # noqa: E402
import review_temp_policy as rtp  # noqa: E402


class CETempDirPolicyTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        isolate_fixture_env(os.environ)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / 'MyRepo'
        self.repo.mkdir()
        self.out = self.base / 'MyArtifacts'
        self.out.mkdir()
        self.fake_tmp = self.base / 'FakeTmp'
        self.fake_tmp.mkdir()
        self.alt_tmpdir = self.base / 'AltTmpDir'
        self.alt_tmpdir.mkdir()
        old = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)
        d.git('init', '-qb', 'main')
        d.git('config', 'user.name', 'Test')
        d.git('config', 'user.email', 'test@example.invalid')
        self.plan = Path('docs/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text('### U1. One\n', encoding='utf-8')
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('template = "compound-engineering"\n', encoding='utf-8')
        d.git('add', '.')
        d.git('commit', '-qm', 'init')
        self.sha = d.git('rev-parse', 'HEAD')
        d.git('switch', '-qc', d.branch(self.plan, self.sha))
        mod = patch.dict(
            os.environ,
            INPUTS_PLAN=str(self.plan),
            INPUTS_REV=self.sha,
            ARTIFACTS_DIR=str(self.out),
            TMPDIR=str(self.alt_tmpdir),
        )
        mod.start()
        self.addCleanup(mod.stop)
        d.init()

    def _report(self, **changes):
        return dict(
            {
                'coverage_complete': True,
                'findings': [],
                'blockers': [],
                'missing_tasks': [],
                'decisions': [],
                'prerequisites': [],
                'summary': 'checked scope',
                'skills': ['compound-engineering 3.40.0 (ce-code-review)'],
            },
            **changes,
        )

    def _start_code_review(self):
        d.prepare({'modules': [{'refs': ['U1'], 'reason': 'single unit', 'acceptance': 'tests pass'}]}, self.sha)
        d.select()
        feature = Path('feature.txt')
        feature.write_text('implemented\n', encoding='utf-8')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'implement')
        d.implemented(
            {
                'status': 'complete',
                'not_published': True,
                'verification': 'ok',
                'skills': ['compound-engineering 3.40.0 (ce-work)'],
            }
        )
        return d.begin('code')

    def test_workflow_template_docs_and_stages_allow_ce_temp_dir_while_keeping_worktree_readonly(self):
        wf_text = (d.WORKFLOWS / '.archon' / 'workflows' / 'execute-plan.yaml').read_text(encoding='utf-8')
        self.assertNotIn('Report only: no writes or commits.', wf_text)
        self.assertIn('Report only in the repository worktree: no repository writes, untracked files, or commits.', wf_text)
        self.assertIn('In the repository worktree, edit only the plan file;', wf_text)
        self.assertEqual(wf_text.count('/tmp/compound-engineering-$(id -u)/'), 2)
        self.assertEqual(wf_text.count('$TMPDIR/compound-engineering-$(id -u)/'), 2)
        self.assertEqual(wf_text.count('$plan_method.output'), 1)
        self.assertEqual(wf_text.count('$review_method.output'), 1)
        self.assertEqual(
            wf_text.count('driver-validated user-owned, non-symlink scratch directory named in the stage instructions above'),
            2,
        )
        self.assertEqual(wf_text.count('never use a root rejected there'), 2)

        for name in ('plan_review', 'code_review'):
            tpl = d.stage(name)
            self.assertIn('/tmp/compound-engineering-$(id -u)/', tpl)
            self.assertIn('$TMPDIR/compound-engineering-$(id -u)/', tpl)
            self.assertIn('strictly outside the repository worktree', tpl)
            self.assertIn('driver-validated scratch directory named in the stage instructions', tpl)
            self.assertIn('never use a root rejected there', tpl)
            self.assertIn('permission denial', tpl)
        self.assertIn('--approve-reads --non-interactive-permissions deny', d.stage('code_review'))

        cfg_doc = (d.HOME / 'references' / 'configuration.md').read_text(encoding='utf-8')
        self.assertIn('/tmp/compound-engineering-$(id -u)/', cfg_doc)
        self.assertIn('$TMPDIR/compound-engineering-$(id -u)/', cfg_doc)

        uid = os.getuid()
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
            plan_stage = d.workflow_stage('plan_review')
            code_stage = d.workflow_stage('code_review')
        for stage_text, expected_rule in (
            (plan_stage, 'repository worktree edits remain restricted to the plan file only'),
            (code_stage, 'the repository worktree remains strictly read-only'),
        ):
            self.assertIn(expected_rule, stage_text)
            self.assertIn('does not guarantee child reviewer write access', stage_text)
            self.assertIn(f'{self.fake_tmp}/compound-engineering-{uid}/', stage_text)
            self.assertIn(f'{self.alt_tmpdir}/compound-engineering-{uid}/', stage_text)
            self.assertIn('matching /tmp/compound-engineering-$(id -u)/ or $TMPDIR/compound-engineering-$(id -u)/', stage_text)
            self.assertIn('Never loosen repository worktree or external peer read-only permissions', stage_text)

        # When TMPDIR is unset, only /tmp is named (no misleading $TMPDIR fallback).
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)), patch.dict(os.environ, {'TMPDIR': ''}):
            stage_no_tmpdir = d.workflow_stage('code_review')
            self.assertIn('(matching /tmp/compound-engineering-$(id -u)/).', stage_no_tmpdir)
            self.assertNotIn('do NOT fall back to $TMPDIR', stage_no_tmpdir)

        # When TMPDIR is poisoned/rejected while /tmp is valid, prompt explicitly forbids $TMPDIR fallback.
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)), patch.dict(os.environ, {'TMPDIR': str(self.repo)}):
            stage_bad_tmpdir = d.workflow_stage('code_review')
            self.assertIn('do NOT fall back to $TMPDIR/compound-engineering-$(id -u)/', stage_bad_tmpdir)
            self.assertNotIn(str(self.repo), stage_bad_tmpdir)

        # When primary /tmp fails safety validation while TMPDIR is valid, prompt forbids /tmp and allows TMPDIR.
        bad_primary_leaf = self.fake_tmp / f'compound-engineering-{uid}'
        bad_primary_leaf.symlink_to(self.base / 'dangling-primary')
        try:
            with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
                stage_tmpdir_only = d.workflow_stage('code_review')
                self.assertIn(f'{self.alt_tmpdir}/compound-engineering-{uid}/', stage_tmpdir_only)
                self.assertIn('do NOT use /tmp/compound-engineering-$(id -u)/', stage_tmpdir_only)
        finally:
            bad_primary_leaf.unlink()

        # implement and fix stages must NOT receive the review temp-dir policy note.
        for non_review in ('implement', 'fix'):
            self.assertEqual(d.workflow_stage(non_review), d.stage(non_review))

    def test_allowed_review_temp_roots_deduplicates_normalizes_canonicalizes_and_quotes_spaces(self):
        uid = os.getuid()
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
            # 1. Distinct TMPDIR returns primary then TMPDIR.
            roots = d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)})
            self.assertEqual(
                roots,
                [f'{self.fake_tmp}/compound-engineering-{uid}/', f'{self.alt_tmpdir}/compound-engineering-{uid}/'],
            )
            # 2. TMPDIR equal to primary (with trailing slash or via symlink alias) deduplicates to one entry
            #    and is NOT marked tmpdir_rejected.
            alias = self.base / 'tmp-alias'
            alias.symlink_to(self.fake_tmp)
            for dup in (str(self.fake_tmp), f'{self.fake_tmp}/', str(alias)):
                info = rtp.inspect_review_temp_roots(d, {'TMPDIR': dup, 'ARTIFACTS_DIR': str(self.out)})
                self.assertEqual(info['roots'], [f'{self.fake_tmp}/compound-engineering-{uid}/'])
                self.assertTrue(info['tmpdir_allowed'])
                self.assertFalse(info['tmpdir_rejected'])
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': '', 'ARTIFACTS_DIR': str(self.out)}),
                [f'{self.fake_tmp}/compound-engineering-{uid}/'],
            )
            # 3. Symlinked primary base preserves its display path while deduplicating TMPDIR pointing to its target.
            primary_link = self.base / 'primary-link'
            primary_link.symlink_to(self.fake_tmp)
            with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(primary_link)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.fake_tmp.resolve()), 'ARTIFACTS_DIR': str(self.out)}),
                    [f'{primary_link}/compound-engineering-{uid}/'],
                )
            # 4. TMPDIR with '..' or a symlinked final/intermediate directory canonicalizes to base_resolved.
            nested = self.alt_tmpdir / 'sub'
            nested.mkdir()
            dotdot = str(nested / '..')
            roots = d.allowed_review_temp_roots({'TMPDIR': dotdot, 'ARTIFACTS_DIR': str(self.out)})
            self.assertEqual(
                roots,
                [
                    f'{self.fake_tmp}/compound-engineering-{uid}/',
                    f'{self.alt_tmpdir.resolve()}/compound-engineering-{uid}/',
                ],
            )
            self.assertFalse(any('..' in r for r in roots))

            alt_link = self.base / 'alt-link'
            alt_link.symlink_to(self.alt_tmpdir)
            roots_direct_link = d.allowed_review_temp_roots({'TMPDIR': str(alt_link), 'ARTIFACTS_DIR': str(self.out)})
            self.assertEqual(
                roots_direct_link,
                [
                    f'{self.fake_tmp}/compound-engineering-{uid}/',
                    f'{self.alt_tmpdir.resolve()}/compound-engineering-{uid}/',
                ],
            )
            roots_intermediate_link = d.allowed_review_temp_roots(
                {'TMPDIR': str(alt_link / 'sub'), 'ARTIFACTS_DIR': str(self.out)}
            )
            self.assertEqual(
                roots_intermediate_link,
                [
                    f'{self.fake_tmp}/compound-engineering-{uid}/',
                    f'{nested.resolve()}/compound-engineering-{uid}/',
                ],
            )
            # 5. TMPDIR with spaces is safely quoted in workflow_stage output.
            spaced = self.base / 'temp dir with spaces'
            spaced.mkdir()
            with patch.dict(os.environ, TMPDIR=str(spaced)):
                stage_text = d.workflow_stage('code_review')
                self.assertIn(f'"{spaced}/compound-engineering-{uid}/"', stage_text)

    def test_preexisting_valid_leaf_directories_are_accepted(self):
        uid = os.getuid()
        primary_leaf = self.fake_tmp / f'compound-engineering-{uid}'
        primary_leaf.mkdir(mode=0o700)
        alt_leaf = self.alt_tmpdir / f'compound-engineering-{uid}'
        alt_leaf.mkdir(mode=0o700)
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                [f'{self.fake_tmp}/compound-engineering-{uid}/', f'{self.alt_tmpdir}/compound-engineering-{uid}/'],
            )

    def test_rejects_boundaries_worktrees_bare_checkouts_case_variants_and_ancestor_containment(self):
        uid = os.getuid()
        in_repo_tmp = self.repo / 'tmp-inside-repo'
        in_repo_tmp.mkdir()
        symlink_to_repo = self.base / 'symlink-to-repo'
        symlink_to_repo.symlink_to(self.repo)
        in_git_tmp = self.repo / '.git' / 'tmp-inside-git'
        in_git_tmp.mkdir()
        in_artifacts_tmp = self.out / 'tmp-inside-artifacts'
        in_artifacts_tmp.mkdir()

        # Two linked worktrees (active + sibling) to verify both active and sibling worktree rejection.
        linked_wt1 = self.base / 'linked-wt1'
        linked_wt2 = self.base / 'linked-wt2'
        d.git('worktree', 'add', '-q', '-b', 'linked-branch-1', str(linked_wt1), self.sha)
        d.git('worktree', 'add', '-q', '-b', 'linked-branch-2', str(linked_wt2), self.sha)
        self.addCleanup(
            lambda: subprocess.run(['git', '-C', str(self.repo), 'worktree', 'remove', '--force', str(linked_wt1)], check=False)
        )
        self.addCleanup(
            lambda: subprocess.run(['git', '-C', str(self.repo), 'worktree', 'remove', '--force', str(linked_wt2)], check=False)
        )
        wt1_sub = linked_wt1 / 'sub'
        wt1_sub.mkdir()
        wt2_sub = linked_wt2 / 'sub'
        wt2_sub.mkdir()

        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
            primary_only = [f'{self.fake_tmp}/compound-engineering-{uid}/']
            for bad_tmpdir in (
                str(self.repo),
                str(in_repo_tmp),
                str(symlink_to_repo),
                str(self.repo / '.git'),
                str(in_git_tmp),
                str(self.out),
                str(in_artifacts_tmp),
                str(d.HOME),
                str(linked_wt1),
                str(wt2_sub),
                str(self.base / 'does-not-exist'),
            ):
                with self.subTest(bad_tmpdir=bad_tmpdir):
                    self.assertEqual(
                        d.allowed_review_temp_roots({'TMPDIR': bad_tmpdir, 'ARTIFACTS_DIR': str(self.out)}),
                        primary_only,
                    )

            # From inside linked_wt1: primary checkout, linked_wt1 itself, AND sibling linked_wt2 must ALL be rejected.
            os.chdir(linked_wt1)
            try:
                for bad_from_wt1 in (str(in_repo_tmp), str(linked_wt1), str(wt1_sub), str(linked_wt2), str(wt2_sub)):
                    with self.subTest(bad_from_wt1=bad_from_wt1):
                        self.assertEqual(
                            d.allowed_review_temp_roots({'TMPDIR': bad_from_wt1, 'ARTIFACTS_DIR': str(self.out)}),
                            primary_only,
                        )
            finally:
                os.chdir(self.repo)

            # Ancestor containment: ARTIFACTS_DIR placed beneath <alt_tmpdir>/compound-engineering-<uid>/
            # (both existing and non-existent) must reject alt_tmpdir.
            nested_artifacts_missing = self.alt_tmpdir / f'compound-engineering-{uid}' / 'artifacts'
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(nested_artifacts_missing)}),
                primary_only,
            )
            nested_artifacts_existing = self.alt_tmpdir / f'compound-engineering-{uid}' / 'existing' / 'artifacts'
            nested_artifacts_existing.parent.mkdir(parents=True, mode=0o700)
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(nested_artifacts_existing)}),
                primary_only,
            )
            nested_artifacts_existing.mkdir(mode=0o700)
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(nested_artifacts_existing)}),
                primary_only,
            )
            shutil.rmtree(self.alt_tmpdir / f'compound-engineering-{uid}')

            # Case-insensitive APFS boundary rejection & deduplication (runs on case-insensitive filesystems).
            lower_repo = self.base / 'myrepo'
            if lower_repo.exists() and os.path.samefile(lower_repo, self.repo):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(lower_repo / 'tmp-inside-repo'), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
                case_dup = rtp.inspect_review_temp_roots(d, {'TMPDIR': str(self.base / 'faketmp'), 'ARTIFACTS_DIR': str(self.out)})
                self.assertEqual(case_dup['roots'], primary_only)
                self.assertTrue(case_dup['tmpdir_allowed'])
                self.assertFalse(case_dup['tmpdir_rejected'])
                case_nested_artifacts = self.alt_tmpdir / f'COMPOUND-ENGINEERING-{uid}' / 'artifacts'
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(case_nested_artifacts)}),
                    primary_only,
                )

            # Bare repo with two linked working checkouts: from bare_run, bare_main must be rejected.
            bare_dir = self.base / 'bare.git'
            subprocess.run(['git', 'clone', '--quiet', '--bare', str(self.repo), str(bare_dir)], check=True)
            bare_main = self.base / 'bare-main'
            bare_run = self.base / 'bare-run'
            subprocess.run(['git', '-C', str(bare_dir), 'worktree', 'add', '-q', '-b', 'bm', str(bare_main), self.sha], check=True)
            subprocess.run(['git', '-C', str(bare_dir), 'worktree', 'add', '-q', '-b', 'br', str(bare_run), self.sha], check=True)
            os.chdir(bare_run)
            try:
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(bare_main), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            finally:
                os.chdir(self.repo)

    def test_rejects_real_unsafe_dirs_symlinked_unsafe_targets_and_ownership_or_mode_violations(self):
        uid = os.getuid()
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
            primary_only = [f'{self.fake_tmp}/compound-engineering-{uid}/']

            # Real relative directory (base_dir.is_dir() is True!) must still be rejected for non-absolute TMPDIR.
            rel_alt = os.path.relpath(self.alt_tmpdir, self.repo)
            self.assertTrue(Path(rel_alt).is_dir())
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': rel_alt, 'ARTIFACTS_DIR': str(self.out)}),
                primary_only,
            )

            # Real directories containing unsafe chars (\n, \u2028, BiDi, backticks, shell metacharacters)
            # must be rejected both directly AND when reached via a clean-named symlink or '..'.
            for idx, dirname in enumerate((
                'evil\nline2',
                'evil\u2028sep',
                'evil\u202ebidi',
                'evil`id`',
                'evil$(id)',
                'evil;semi',
                'evil[0]',
            )):
                bad_dir = self.base / dirname
                bad_dir.mkdir()
                self.assertTrue(bad_dir.is_dir())
                clean_link = self.base / f'clean-link-{idx}'
                clean_link.symlink_to(bad_dir)
                sub = bad_dir / 'child'
                sub.mkdir()
                for candidate in (str(bad_dir), str(clean_link), str(clean_link / 'child' / '..')):
                    with self.subTest(dirname=dirname, candidate=candidate):
                        self.assertEqual(
                            d.allowed_review_temp_roots({'TMPDIR': candidate, 'ARTIFACTS_DIR': str(self.out)}),
                            primary_only,
                        )

            # Shared _format_review_token also rejects C1, BiDi, and UTF-16 surrogate code points.
            for bad_tok in ('ok\u202ebidi', 'ok\x9bc1', 'ok\nline2', 'ok\udc80surrogate'):
                with self.assertRaisesRegex(ValueError, 'unsafe character'):
                    d._format_review_token('patch_file', bad_tok)
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': f'{self.alt_tmpdir}\udc80', 'ARTIFACTS_DIR': str(self.out)}),
                primary_only,
            )

            # Non-writable base_dir when leaf does not exist is rejected (patched os.access works even as root).
            real_access = os.access
            alt_resolved = self.alt_tmpdir.resolve()

            def deny_alt_base(path, mode, *args, **kwargs):
                if Path(path) == alt_resolved:
                    return False
                return real_access(path, mode, *args, **kwargs)

            with patch('os.access', side_effect=deny_alt_base):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )

            # Foreign-owned non-root base_dir, non-sticky world-writable base_dir, untrusted ancestor dir,
            # and foreign-owned direct/chained symlinks are rejected.
            real_lstat = os.lstat

            def fake_lstat_for(target_path, target_uid, target_mode):
                def _lstat(path, *args, **kwargs):
                    st = real_lstat(path, *args, **kwargs)
                    if Path(path) == target_path:
                        return os.stat_result(
                            (target_mode, st.st_ino, st.st_dev, st.st_nlink, target_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
                        )
                    return st
                return _lstat

            with patch('os.lstat', side_effect=fake_lstat_for(alt_resolved, uid + 1, stat.S_IFDIR | 0o755)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            with patch('os.lstat', side_effect=fake_lstat_for(alt_resolved, 0, stat.S_IFDIR | 0o777)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            # Root-owned non-sticky non-world-writable base directory (0775) is also rejected by _base_dir_safe_owner_and_mode.
            with patch('os.lstat', side_effect=fake_lstat_for(alt_resolved, 0, stat.S_IFDIR | 0o775)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            with patch('os.lstat', side_effect=fake_lstat_for(alt_resolved, uid, stat.S_IFDIR | 0o777)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            # Positive control: root-owned sticky 01777 (like /tmp) is accepted.
            with patch('os.lstat', side_effect=fake_lstat_for(alt_resolved, 0, stat.S_IFDIR | 0o1777)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    [f'{self.fake_tmp}/compound-engineering-{uid}/', f'{self.alt_tmpdir}/compound-engineering-{uid}/'],
                )

            # User-owned child under a foreign-owned or non-sticky 0777 ancestor directory is rejected.
            parent_dir = self.base / 'ancestor-parent'
            child_dir = parent_dir / 'user-child'
            child_dir.mkdir(parents=True, mode=0o700)
            parent_resolved = parent_dir.resolve()
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(child_dir), 'ARTIFACTS_DIR': str(self.out)}),
                [f'{self.fake_tmp}/compound-engineering-{uid}/', f'{child_dir}/compound-engineering-{uid}/'],
            )
            for bad_anc_uid, bad_anc_mode in ((uid + 1, stat.S_IFDIR | 0o755), (uid, stat.S_IFDIR | 0o777), (0, stat.S_IFDIR | 0o777)):
                with patch('os.lstat', side_effect=fake_lstat_for(parent_resolved, bad_anc_uid, bad_anc_mode)):
                    self.assertEqual(
                        d.allowed_review_temp_roots({'TMPDIR': str(child_dir), 'ARTIFACTS_DIR': str(self.out)}),
                        primary_only,
                    )

            # Foreign-owned symlink (both direct and second hop in a chain) pointing to a safe dir is rejected.
            hop2 = self.base / 'foreign-hop2'
            hop2.symlink_to(self.alt_tmpdir)
            hop1 = self.base / 'user-hop1'
            hop1.symlink_to(hop2)
            hop2_lstat_paths = {hop2, hop2.parent.resolve() / hop2.name}

            def fake_foreign_hop2(path, *args, **kwargs):
                st = real_lstat(path, *args, **kwargs)
                if Path(path) in hop2_lstat_paths:
                    return os.stat_result(
                        (st.st_mode, st.st_ino, st.st_dev, st.st_nlink, uid + 1, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
                    )
                return st

            with patch('os.lstat', side_effect=fake_foreign_hop2):
                for bad_link in (hop2, hop1):
                    self.assertEqual(
                        d.allowed_review_temp_roots({'TMPDIR': str(bad_link), 'ARTIFACTS_DIR': str(self.out)}),
                        primary_only,
                    )

            # Leaf symlink (live target + dangling), regular file, non-ENOENT lstat error, foreign owner,
            # world-writable leaf, and non-writable leaf are all rejected.
            leaf = self.alt_tmpdir / f'compound-engineering-{uid}'
            leaf_resolved = alt_resolved / f'compound-engineering-{uid}'
            symlink_target_dir = self.base / 'real-dir'
            symlink_target_dir.mkdir()
            leaf.symlink_to(symlink_target_dir)
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                primary_only,
            )
            leaf.unlink()
            leaf.symlink_to(self.base / 'dangling-target')
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                primary_only,
            )
            leaf.unlink()
            leaf.write_text('not a dir\n', encoding='utf-8')
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                primary_only,
            )
            leaf.unlink()

            # Non-ENOENT os.lstat error (e.g., PermissionError / EACCES) must fail closed (never fall through to base_dir).
            def fail_lstat_eacces(path, *args, **kwargs):
                if Path(path) == leaf_resolved:
                    raise PermissionError('lstat denied')
                return real_lstat(path, *args, **kwargs)

            with patch('os.lstat', side_effect=fail_lstat_eacces):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )

            # Positive control before & after fault injection on a real existing leaf directory.
            leaf.mkdir(mode=0o700)
            both = [f'{self.fake_tmp}/compound-engineering-{uid}/', f'{self.alt_tmpdir}/compound-engineering-{uid}/']
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                both,
            )

            def fake_leaf_lstat(target_uid, target_mode):
                def _lstat(path, *args, **kwargs):
                    st = real_lstat(path, *args, **kwargs)
                    if Path(path) == leaf_resolved:
                        return os.stat_result(
                            (target_mode, st.st_ino, st.st_dev, st.st_nlink, target_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime)
                        )
                    return st
                return _lstat

            with patch('os.lstat', side_effect=fake_leaf_lstat(uid + 1, stat.S_IFDIR | 0o700)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            with patch('os.lstat', side_effect=fake_leaf_lstat(uid, stat.S_IFDIR | 0o777)):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )

            def deny_leaf(path, mode, *args, **kwargs):
                if Path(path) == leaf_resolved:
                    return False
                return real_access(path, mode, *args, **kwargs)

            with patch('os.access', side_effect=deny_leaf):
                self.assertEqual(
                    d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                    primary_only,
                )
            self.assertEqual(
                d.allowed_review_temp_roots({'TMPDIR': str(self.alt_tmpdir), 'ARTIFACTS_DIR': str(self.out)}),
                both,
            )

    def test_fail_closed_when_both_primary_and_tmpdir_are_unsafe(self):
        uid = os.getuid()
        primary_leaf = self.fake_tmp / f'compound-engineering-{uid}'
        primary_leaf.symlink_to(self.base / 'dangling')
        alt_leaf = self.alt_tmpdir / f'compound-engineering-{uid}'
        alt_leaf.symlink_to(self.base / 'dangling-alt')

        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)):
            self.assertEqual(d.allowed_review_temp_roots(), [])
            for stage_name in ('plan_review', 'code_review'):
                stage_text = d.workflow_stage(stage_name)
                self.assertIn('No safe user-owned, non-symlink scratch directory', stage_text)
                self.assertIn('report a prerequisite blocker', stage_text)
                self.assertNotIn(str(self.fake_tmp), stage_text)
                self.assertNotIn(str(self.alt_tmpdir), stage_text)

    def test_ce_temp_artifacts_pass_code_review_gate_while_worktree_writes_still_fail_closed(self):
        uid = os.getuid()
        sha = self._start_code_review()
        ce_run_dir = self.alt_tmpdir / f'compound-engineering-{uid}' / 'ce-code-review' / '20261216-test'
        ce_run_dir.mkdir(parents=True, mode=0o700)
        (ce_run_dir / 'stages.jsonl').write_text('{"stage":"scope"}\n', encoding='utf-8')
        (ce_run_dir / 'review.json').write_text('{"status":"complete"}\n', encoding='utf-8')
        self.assertEqual(d.dirty(), set())

        stray = Path('stray-review-artifact.tmp')
        stray.write_text('should fail\n', encoding='utf-8')
        receipt_while_dirty = d.review_receipt('code', sha, self._report())
        with self.assertRaisesRegex(ValueError, 'code review must be read-only'):
            d.review_action(sha, receipt_while_dirty)
        stray.unlink()

        receipt = d.review_receipt('code', sha, self._report())
        self.assertEqual(d.review_action(sha, receipt), 'clean')

    def test_rerender_keeps_original_binding_and_never_restarts_populated_run(self):
        self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        initial = d.workflow_stage('code_review')
        binding = d.load('review-patch')['ce_artifacts']
        self.assertEqual(initial, d.workflow_stage('code_review'))
        retained = Path(binding['run_dir']) / 'reviewer.json'
        retained.write_text('evidence')
        with self.assertRaisesRegex(ValueError, 'not empty'):
            d.workflow_stage('code_review')
        self.assertEqual(d.load('review-patch')['ce_artifacts'], binding)
        self.assertEqual(retained.read_text(), 'evidence')

    def test_no_retry_binding_without_valid_ce_missing_list(self):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        with self.assertRaisesRegex(ValueError, 'artifact_write_denied'):
            d.review_receipt('code', sha, {'status': 'failed', 'reason': 'artifact_write_denied'})
        self.assertNotIn('ce_artifacts', d.load('recovery'))
        with self.assertRaisesRegex(ValueError, 'fresh review required'):
            d.resume_review_artifacts(d.recovery_context())

    def test_selective_ce_artifact_recovery_is_bound_to_original_review(self):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.repo)))
        self.enterContext(patch.dict(os.environ, TMPDIR=str(self.fake_tmp)))
        prompt = d.workflow_stage('code_review')
        binding = d.load('review-patch')['ce_artifacts']
        run = Path(binding['run_dir'])
        self.assertTrue(run.is_relative_to(self.fake_tmp / f'compound-engineering-{os.getuid()}'))
        self.assertEqual(stat.S_IMODE(run.stat().st_mode), 0o700)
        self.assertIn(f'run_dir:{run}', prompt)
        self.assertIn(f'CE_PEER_JOBS_ROOT={run.parent.parent}', prompt)
        self.assertIn('artifact_delivery:auto', prompt)
        self.assertIn(f"scope_id:{binding['scope_id']}", prompt)
        self.assertEqual(list(run.iterdir()), [])
        retained = run / 'performance.json'
        retained.write_text('retained')
        wire = {'status': 'failed', 'reason': 'artifact_incomplete missing_reviewers=correctness,security'}
        report = self._report(artifact_failure=wire, coverage_complete=False, missing_tasks=['correctness', 'security'],
                              external_review={'status': 'completed', 'usable_receipt': True})
        with self.assertRaisesRegex(ValueError, 'artifact_incomplete'):
            d.review_receipt('code', sha, report)
        saved = d.load('recovery')['report']
        self.assertEqual(saved['artifact_failure'], dict(binding, failure_class='artifact_incomplete',
                                                         missing_reviewers=['correctness', 'security']))
        self.assertEqual(saved['external_review'], report['external_review'])
        token = d.recovery_context()
        with self.assertRaisesRegex(ValueError, 'blocked review'):
            d.workflow_stage('code_review')
        resume = subprocess.check_output(
            [sys.executable, '-B', d.__file__, 'resume-review-artifacts', token], text=True,
        )
        self.assertIn('retry_reviewers:correctness,security', resume)
        self.assertNotIn('retry_reviewers:performance', resume)
        for key in ('base', 'patch_file', 'patch_sha256', 'reviewed_head'):
            self.assertIn(d._format_review_token(key, d.load('review-patch')[key]), resume)
        self.assertIn(f"scope_id:{binding['scope_id']}", resume)
        self.assertIn(f'run_dir:{run}', resume)
        self.assertEqual(retained.read_text(), 'retained')
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            d.resume_review_artifacts('stale')
        original = run.rename(run.with_name('original'))
        run.symlink_to(original)
        with self.assertRaisesRegex(ValueError, 'unsafe|changed'):
            d.resume_review_artifacts(token)
        run.unlink()
        original.rename(run)
        d.supply_review(token, self._report(artifact_failure=None))
        self.assertIn('Recovery replay', d.workflow_stage('code_review'))
        self.assertEqual(d.dirty(), set())

    def test_artifact_retry_rejects_wrong_identity_unsafe_ids_and_repaired_patch(self):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        binding = d.load('review-patch')['ce_artifacts']
        failure = dict(binding, failure_class='artifact_write_denied', missing_reviewers=['security'])
        with self.assertRaisesRegex(ValueError, 'artifact_write_denied'):
            d.review_receipt('code', sha, '{"status":"failed","reason":"artifact_write_denied missing_reviewers=security"}')
        record = d.load('recovery')
        self.assertEqual(record['report']['artifact_failure'], failure)
        for change in ({'run_dir': str(self.repo)}, {'scope_id': 'wrong'}, {'missing_reviewers': []},
                       {'missing_reviewers': ['security', 'security']}, {'missing_reviewers': ['a run_dir:/tmp']}):
            with self.subTest(change=change):
                d.store('recovery', dict(record, report=self._report(artifact_failure={**failure, **change})))
                with self.assertRaisesRegex(ValueError, 'fresh review required'):
                    d.resume_review_artifacts(d.recovery_context())
        d.store('recovery', record)
        d.recovery_context('repair-patch')
        with self.assertRaisesRegex(ValueError, 'fresh review required'):
            d.resume_review_artifacts(d.recovery_context())

    def test_no_safe_root_or_custom_method_never_dispatches_ce_run(self):
        self._start_code_review()
        with patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.repo)), patch.dict(os.environ, TMPDIR=str(self.repo)):
            prompt = d.workflow_stage('code_review')
            self.assertIn('No private CE run directory', prompt)
            self.assertNotIn('run_dir:', prompt)
        with patch.object(d, 'stage_adapter', return_value=None):
            self.assertNotIn('artifact_delivery:auto', d.workflow_stage('code_review'))
        self.assertNotIn('ce_artifacts', d.load('review-patch'))

    def test_peer_jobs_use_bound_run_for_retry_and_fresh(self):
        _, token = self._stopped_ce()
        for render, key in ((d.resume_review_artifacts, 'ce_artifacts'), (d.fresh_review_artifacts, 'fresh_ce_run')):
            prompt = render(token)
            run = Path(d.load('recovery')[key]['run_dir'])
            root = run.parent.parent
            self.assertIn(f'CE_PEER_JOBS_ROOT={root}', prompt)
            self.assertEqual(root / 'ce-code-review' / run.name / 'jobs', run / 'jobs')
            self.assertIn('--no-sweep', prompt)

    def test_rejects_replaced_skill_directory_even_if_run_survives(self):
        _, token = self._stopped_ce()
        run = Path(d.load('recovery')['ce_artifacts']['run_dir'])
        old = run.parent.rename(run.parent.with_name('old'))
        run.parent.mkdir(mode=0o700)
        (old / run.name).rename(run)
        with self.assertRaisesRegex(ValueError, 'unsafe or changed'):
            d.resume_review_artifacts(token)

    def test_setgid_root_keeps_private_mode_and_rejects_parent(self):
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        self.enterContext(patch.dict(os.environ, TMPDIR=''))
        root = self.fake_tmp / f'compound-engineering-{os.getuid()}'
        root.mkdir()
        root.chmod(0o2700)
        self.fake_tmp.chmod(0o700)
        self.assertIsNone(rtp.private_run_identity(d, str(root / '..')))
        run, _ = rtp.create_private_review_run(d)
        self.assertEqual(stat.S_IMODE(Path(run).stat().st_mode), 0o700)

    def _stopped_ce(self, missing='correctness,security', **extra):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        reason = 'artifact_incomplete' + (' missing_reviewers=' + missing if missing else '')
        with self.assertRaisesRegex(ValueError, 'artifact_incomplete'):
            d.review_receipt('code', sha, self._report(
                artifact_failure={'status': 'failed', 'reason': reason},
                external_review={'status': 'completed', 'usable_receipt': True}, **extra,
            ))
        return sha, d.recovery_context()

    def _partial_ce_result(self, binding, *siblings, acpx_exit=1):
        import json
        recovery = d.recovery_context()
        roles = ['correctness', 'security', *siblings]
        report = self._report(coverage_complete=False, findings=['#1 feature.txt:5: incorrect result'],
                              missing_tasks=['external_peer'], artifact_failure=None,
                              external_review=dict(status='failed', usable_receipt=False, message_chunks=0,
                                                   failure_class='preflight_unavailable', acp_outcome='not-sent', acpx_exit=acpx_exit,
                                                   failure_reason='transport unavailable before egress'),
                              local_evidence=dict(recovery_token=recovery, required_roles=roles,
                                                  completed_roles=roles, validated=True, severities=['P1']))
        attempt = dict(run_id=d.load('run')['run_id'], round=1, limit=10)
        review = Path(binding['run_dir']) / 'review.json'
        finding = {'#': 1, 'title': 'incorrect result', 'file': 'feature.txt', 'line': 5, 'severity': 'P1',
                   'confidence': 75, 'requires_verification': True, 'reviewers': ['correctness', 'fast-pass'],
                   'independent_reviewers': ['correctness'], 'first_evidence': 'feature.txt:5 -- return 0',
                   'why_it_matters': 'Wrong result', 'evidence': ['feature.txt:5 -- return 0'],
                   'owner': 'downstream-resolver', 'autofix_class': 'manual', 'pre_existing': False}
        meta = d.load('review-patch')
        evidence = dict(report['external_review'], status='preflight_failed', prompt_sent=False,
                        failure_class='transport_preflight', reviewed_head=meta['reviewed_head'], findings_count=None,
                        patch_mode='caller_patch', patch_sha256=meta['patch_sha256'], caller_scope=meta.get('scope_token'))
        scope = dict(head_sha=meta['reviewed_head'], base=meta['base'])
        review.write_text(json.dumps(dict(status='complete', scope=scope, findings=[finding], reviewers=roles,
                                          run_id=review.parent.name, artifact_path=str(review.parent.resolve()),
                                          coverage={'depth': 'full'}, actionable_findings=[finding],
                                          peer=dict(outcome='failed', evidence=evidence))))
        report['ce_sha256'] = d.rf.digest(review.read_bytes())
        raw = json.dumps(report)
        return attempt, raw

    def test_partial_fix_fresh_ce_uses_new_binding_and_preserves_failed_stop(self):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        with self.assertRaisesRegex(ValueError, 'artifact_incomplete'):
            d.review_receipt('code', sha, dict(status='failed', reason='artifact_incomplete'))
        original = d.load('recovery')
        d.fresh_review_artifacts(d.recovery_context())
        rec = d.load('recovery')
        self.assertEqual(rec['history'][0]['recovery'], original)
        attempt, null_exit = self._partial_ce_result(rec['fresh_ce_run'], acpx_exit=None)
        self.assertIn('token', d.rf.context(d, attempt, null_exit))
        attempt, raw = self._partial_ce_result(rec['fresh_ce_run'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        self.assertEqual(d.code_route(), 'fix')
        self.assertEqual(d.rf.replay(d)['missing_tasks'], ['external_peer'])

    def test_partial_fix_requires_human_decisions_before_authorization(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        decision = merged['findings'][0] | {'#': 2, 'owner': 'human', 'title': 'Choose retention period'}
        for classification in ('manual', 'gated_auto'):
            decision['autofix_class'] = classification
            review.write_text(json.dumps(dict(merged, findings=[*merged['findings'], decision])))
            report = dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes()))
            with self.subTest(classification=classification), self.assertRaisesRegex(ValueError, 'human decision'):
                d.rf.context(d, attempt, json.dumps(report))

    def test_partial_fix_resumed_before_edits_finishes_once(self):
        sha, _ = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        with self.assertRaisesRegex(ValueError, 'environment_unavailable'):
            d.check_fix(sha, dict(complete=False, evidence='environment unavailable'))
        d.sd.prepare_stage_resume(d, resume_from='fix', note='restored')
        checkpoint = d.load('stage-resume')
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        d.rf.start(d, token)
        Path('feature.txt').write_text('fixed\n')
        fix = dict(complete=True, evidence=d.rf.capture(d, token) + ' verification')
        with self.assertRaises(ValueError):
            d.check_fix(sha, dict(fix, evidence='wrong digest'))
        self.assertEqual(d.load('stage-resume'), checkpoint)
        d.store('stage-resume', dict(checkpoint, module='other'))
        with self.assertRaisesRegex(ValueError, 'checkpoint'):
            d.check_fix(sha, fix)
        self.assertEqual(d.load('stage-resume')['module'], 'other')
        d.store('stage-resume', checkpoint)
        evidence = d.check_fix(sha, fix)
        self.assertFalse(d.file_for('stage-resume').exists())
        self.assertEqual(d.finish('code', sha, receipt, evidence), 'again')
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertFalse(d.file_for('clean').exists())

    def test_sealed_ce_resumes_staged_rename_before_commit_intent(self):
        sha, _ = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        d.rf.start(d, token)
        Path('feature.txt').rename('renamed.txt')
        evidence = d.check_fix(sha, dict(complete=True, evidence=d.rf.capture(d, token) + ' checked'))
        with patch.object(d, 'commit_review', side_effect=InterruptedError('interrupted')):
            with self.assertRaisesRegex(ValueError, 'interrupted'):
                d.finish('code', sha, receipt, evidence)
        self.assertEqual(d.git('write-tree'), d.load(d.rf.active(d) + '-output')['tree'])
        self.assertEqual(d.code_route(), 'again')
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.git('rev-parse', 'HEAD^'), sha)
        self.assertEqual(d.git('show', 'HEAD:renamed.txt'), 'implemented')
        self.assertFalse(d.file_for('clean').exists())

    def test_sealed_ce_verification_failure_explains_unchanged_retry(self):
        sha, _ = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        d.rf.start(d, token)
        Path('feature.txt').write_text('fixed\n')
        evidence = d.check_fix(sha, dict(complete=True, evidence=d.rf.capture(d, token) + ' checked'))
        failure = subprocess.CalledProcessError(1, ['check'])
        with patch.object(d, 'verify', side_effect=failure), self.assertRaises(subprocess.CalledProcessError):
            d.finish('code', sha, receipt, evidence)
        guidance = d.sd.stage_status(d)['active_blocker']['unblock_condition']
        self.assertIn('HEAD and sealed edits unchanged', guidance)
        self.assertIn('resume-stage', guidance)
        self.assertIn('full replacement review', guidance)
        self.assertNotIn('clean commit', guidance)
        self.assertEqual(d.sd.prepare_stage_resume(d)['resume_from'], 'modules.fix_code')
        self.assertEqual(d.code_route(), 'again')

    def test_partial_fix_requires_bound_ce_identity(self):
        import json
        _, token = self._stopped_ce()
        old = Path(d.load('recovery')['ce_artifacts']['run_dir'])
        d.fresh_review_artifacts(token)
        binding = d.load('recovery')['fresh_ce_run']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        for field, stale in [('run_id', old.name), ('artifact_path', str(old.resolve()))]:
            for value in (None, stale):
                bad = merged.copy()
                if value is None:
                    del bad[field]
                else:
                    bad[field] = value
                review.write_text(json.dumps(bad))
                report = dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes()))
                with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, 'CE run'):
                    d.rf.context(d, attempt, json.dumps(report))
        action = merged['actionable_findings'][0]
        merged['findings'].extend([action | {'#': 2, 'owner': 'human', 'autofix_class': 'advisory'},
                                   action | {'#': 3, 'owner': 'human', 'pre_existing': True}])
        review.write_text(json.dumps(merged))
        raw = json.dumps(dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes())))
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        shutil.rmtree(review.parent)
        self.assertEqual(d.code_route(), 'fix')
        receipt = d.fix_receipt()
        self.assertEqual(receipt['_ce_actionable_findings'], merged['actionable_findings'])
        self.assertEqual(receipt['findings'], json.loads(raw)['findings'])

    def test_partial_fix_requires_valid_merged_finding_metadata(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        report = json.loads(raw)
        details = d.rf.validate(d, report, d.recovery_context())
        meta = d.load('review-patch')
        finding = merged['findings'][0]
        for field, values in [('confidence', [0, 25, 50, 80, 75.0]), ('requires_verification', [1, 'true']),
                              ('reviewers', [[], ['unknown'], [''], 'correctness']),
                              ('independent_reviewers', [['security'], 'correctness']), ('first_evidence', [''])]:
            for value in [None, *values]:
                bad = finding.copy()
                if value is None:
                    del bad[field]
                else:
                    bad[field] = value
                changed = dict(merged, findings=[bad], actionable_findings=[bad])
                with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                    d.rf.validate_ce(changed, details, ['P1'], meta, binding)
        merged['actionable_findings'][0]['requires_verification'] = 1
        with self.assertRaises(ValueError):
            d.rf.validate_ce(merged, details, ['P1'], meta, binding)

    def test_partial_fix_accepts_only_confirmed_p0_at_confidence_50(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        report = json.loads(raw)
        details = d.rf.validate(d, report, d.recovery_context())
        meta = d.load('review-patch')
        finding = dict(merged['findings'][0], severity='P0', confidence=50)
        confirmed = dict(finding, validation_status='confirmed', validation_reason='Incidence not measured')
        # CE findings-mechanics retains sole fast-pass P0s without independent credit.
        fast = dict(confirmed, reviewers=['fast-pass'], independent_reviewers=[])
        roster = dict(confirmed, reviewers=['correctness'])
        del roster['first_evidence']
        for valid in (confirmed, fast, roster):
            with self.subTest(valid=valid):
                d.rf.validate_ce(dict(merged, findings=[valid], actionable_findings=[valid]), details, ['P0'], meta, binding)
        for bad in (finding, dict(finding, validation_status='unresolved'), dict(confirmed, severity='P1'),
                    dict(fast, confidence=75), dict(fast, first_evidence=''), dict(roster, confidence=75),
                    dict(roster, evidence=[]), dict(fast, independent_reviewers=['correctness']),
                    dict(confirmed, confidence=50.0), dict(confirmed, independent_reviewers=['fast-pass'])):
            changed = dict(merged, findings=[bad], actionable_findings=[bad])
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                d.rf.validate_ce(changed, details, [bad['severity']], meta, binding)
        del fast['first_evidence']
        review.write_text(json.dumps(dict(merged, findings=[fast], actionable_findings=[fast])))
        report['ce_sha256'] = d.rf.digest(review.read_bytes())
        report['local_evidence']['severities'] = ['P0']
        raw = json.dumps(report)
        ctx = d.rf.context(d, attempt, raw)
        self.assertEqual(ctx['counts'], {'P0': 1})
        d.rf.authorize(d, attempt, raw, ctx['token'], 'fix now', 'owner', 'agent')
        self.assertEqual(d.rf.replay(d)['_ce_actionable_findings'], [fast])

    def test_partial_fix_rechecks_live_files_after_terminal_lookup(self):
        import json
        from argparse import Namespace
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        review = Path(binding['run_dir']) / 'review.json'
        receipt = self.base / 'replacement.json'
        for change in ('replacement', 'review', 'both'):
            attempt, raw = self._partial_ce_result(binding)
            receipt.write_text(raw)
            args = Namespace(command='review-fix-context', run=attempt['run_id'], receipt=str(receipt),
                             reason='fix', authorized_by='human', executed_by='agent')
            run = (d.HOME, self.out, {'rev': self.sha}, attempt)
            with patch.object(d.rf, 'resolve', return_value=run):
                args.context = d.rf.pinned(d, args)['token']
            args.command = 'authorize-review-fixes'

            def resolve(_):
                yield run
                if change == 'replacement':
                    receipt.write_text(json.dumps(dict(json.loads(raw), decisions=['Confirm behavior'])))
                else:
                    merged = json.loads(review.read_text())
                    merged['coverage']['failed_reviewers'] = [{'reviewer': 'security', 'reason': 'timeout'}]
                    review.write_text(json.dumps(merged))
                    if change == 'both':
                        receipt.write_text(json.dumps(dict(json.loads(raw), ce_sha256=d.rf.digest(review.read_bytes()))))
                yield run

            with self.subTest(change=change), patch.object(d.rf, 'resolve', side_effect=resolve(args.run)):
                with self.assertRaises(ValueError):
                    d.rf.pinned(d, args)
                self.assertFalse(d.rf.active(d))

    def test_full_review_superseding_blocked_fixer_resumes_review(self):
        self._resume_blocked_fixer_with_review(fresh=False)

    def test_fresh_ce_superseding_blocked_fixer_resumes_review(self):
        self._resume_blocked_fixer_with_review(fresh=True)

    def _resume_blocked_fixer_with_review(self, *, fresh):
        sha, recovery = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix', 'owner', 'agent')
        self.assertEqual(d.code_route(), 'fix')
        d.rf.start(d, token)
        with self.assertRaisesRegex(ValueError, 'unknown_state'):
            d.check_fix(sha, dict(complete=False, evidence='no edits', blocker=None))
        if fresh:
            d.fresh_review_artifacts(recovery)
            recovery = d.recovery_context()
            with self.assertRaisesRegex(ValueError, 'blocked review'):
                d.sd.prepare_stage_resume(d, resume_from='review')
            self.assertTrue(d.file_for('stage-blocker').exists())
        self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'modules.fix_code')
        d.supply_review(recovery, self._report())
        self.assertFalse(d.file_for('fix-receipt').exists())
        with self.assertRaisesRegex(ValueError, 'pending scene inspection'):
            d.implementation_route()
        self.assertEqual(d.sd.stage_status(d)['first_unverified_step'], 'modules.review_code')
        self.assertEqual(d.sd.prepare_stage_resume(d)['resume_from'], 'modules.review_code')
        self.assertFalse(d.file_for('stage-blocker').exists())
        self.assertEqual(d.code_route(), 'review')

    def test_partial_fix_rechecks_terminal_attempt_before_publication(self):
        from argparse import Namespace
        self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        attempt.update(node='modules.review_code.code_receipt', completed_at='2026-12-21T15:58:00Z')
        receipt = self.base / 'replacement.json'
        receipt.write_text(raw)
        args = Namespace(command='review-fix-context', run=attempt['run_id'], receipt=str(receipt),
                         reason='fix', authorized_by='human', executed_by='agent')
        run = (d.HOME, self.out, {'rev': self.sha})
        current = attempt
        with patch.object(d.rf, 'resolve', side_effect=lambda _: (*run, current)):
            args.context = d.rf.pinned(d, args)['token']
            args.command = 'authorize-review-fixes'
            original = d.rf.context

            def retried(*a, **kwargs):
                nonlocal current
                result = original(*a, **kwargs)
                current = dict(attempt, node='modules.implementation_route', completed_at='2026-12-21T15:59:00Z')
                return result

            with patch.object(d.rf, 'context', side_effect=retried), self.assertRaisesRegex(ValueError, 'stale'):
                d.rf.pinned(d, args)
            self.assertFalse(d.rf.active(d))
            args.command = 'review-fix-context'
            args.context = d.rf.pinned(d, args)['token']
            args.command = 'authorize-review-fixes'
            self.assertEqual(d.rf.pinned(d, args), d.rf.STATUS)

    def test_missing_replacement_retry_serializes_with_authorization(self):
        sha, _ = self._stopped_ce()
        original = d.recovered_report

        def check_locked(**kwargs):
            with self.assertRaises(BlockingIOError):
                with d.exclusive_file_lock(d.file_for('run'), lock_at_eof=True, blocking=False):
                    self.fail('retry did not hold the review writer lock')
            return original(**kwargs)

        with patch.object(d, 'recovered_report', side_effect=check_locked):
            for retry in (d.implementation_route, lambda: d.begin('code'), lambda: d.review_receipt('code', sha, {})):
                with self.subTest(retry=retry), self.assertRaisesRegex(ValueError, 'blocked review'):
                    retry()

    def test_partial_fix_retains_completed_sibling(self):
        import json
        original = dict(role='testing', provider='openai', model='gpt-5', effort='high')
        self._stopped_ce(role_routes=[original, dict(role='external_peer')])
        binding = d.load('recovery')['ce_artifacts']
        for fresh in (False, True):
            if fresh:
                d.fresh_review_artifacts(d.recovery_context())
                binding = d.load('recovery')['fresh_ce_run']
            attempt, raw = self._partial_ce_result(binding)
            with self.subTest(fresh=fresh), self.assertRaisesRegex(ValueError, 'recorded reviewers'):
                d.rf.context(d, attempt, raw)
            attempt, raw = self._partial_ce_result(binding, 'testing')
            self.assertTrue(d.rf.context(d, attempt, raw)['eligible'])
            for reused in ((False,) if fresh else (True, False, None)):
                route = dict(original, reused=reused)
                report = json.loads(raw) | {'role_routes': [route]}
                self.assertTrue(d.rf.context(d, attempt, json.dumps(report))['eligible'])
                for change in (dict(provider='anthropic'), dict(model='claude-opus-4'), dict(effort='low')):
                    changed = json.dumps(report | {'role_routes': [route | change]})
                    with self.subTest(fresh=fresh, reused=reused, change=change):
                        if fresh:
                            self.assertTrue(d.rf.context(d, attempt, changed)['eligible'])
                        else:
                            with self.assertRaisesRegex(ValueError, 'reused reviewer'):
                                d.rf.context(d, attempt, changed)

    def test_partial_fix_rejects_ambiguous_ce_transport(self):
        import json
        self._stopped_ce()
        binding = d.load('recovery')['ce_artifacts']
        attempt, raw = self._partial_ce_result(binding)
        review = Path(binding['run_dir']) / 'review.json'
        merged = json.loads(review.read_text())
        peer = merged['peer']
        for delta in (dict(failure_class='model_refused'), dict(failure_class='transport_error'),
                      dict(prompt_sent=True), dict(status='sent_no_usable_reply'), dict(reviewed_head=None),
                      dict(acpx_exit=5), dict(acp_outcome='refusal')):
            report = json.loads(raw)
            for field in ('acpx_exit', 'acp_outcome'):
                if field in delta:
                    report['external_review'][field] = delta[field]
            review.write_text(json.dumps(dict(merged, peer=dict(peer, evidence=peer['evidence'] | delta))))
            report['ce_sha256'] = d.rf.digest(review.read_bytes())
            with self.subTest(delta=delta), self.assertRaises(ValueError):
                d.rf.context(d, attempt, json.dumps(report))

    def test_partial_fix_stalled_ce_can_request_full_review(self):
        sha, recovery = self._stopped_ce()
        attempt, raw = self._partial_ce_result(d.load('recovery')['ce_artifacts'])
        token = d.rf.context(d, attempt, raw)['token']
        d.rf.authorize(d, attempt, raw, token, 'fix now', 'human', 'pi')
        with self.assertRaises(ValueError):
            d.rf.context(d, attempt, raw + '\n')
        self.assertEqual(d.code_route(), 'fix')
        d.rf.start(d, token)
        self.assertIn('Fresh review', d.fresh_review_artifacts(recovery))
        self.assertFalse(d.rf.active(d))
        self.assertFalse(d.file_for('fix-receipt').exists())
        d.supply_review(d.recovery_context(), self._report())
        self.assertEqual(d.review_action(sha, d.review_receipt('code', sha, self._report())), 'clean')
    def test_denied_root_fresh_review_tries_other_validated_root(self):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        first = Path(d.load('review-patch')['ce_artifacts']['run_dir'])
        self.assertTrue(first.is_relative_to(self.alt_tmpdir))
        with self.assertRaisesRegex(ValueError, 'artifact_write_denied'):
            d.review_receipt('code', sha, {'status': 'failed', 'reason': 'artifact_write_denied'})
        d.fresh_review_artifacts(d.recovery_context())
        second = Path(d.load('recovery')['fresh_ce_run']['run_dir'])
        self.assertTrue(second.is_relative_to(self.fake_tmp))
        self.assertTrue(first.is_dir())

    def test_recovery_round_aborted_fresh_keeps_original_binding(self):
        _, token = self._stopped_ce()
        meta = d.load('review-patch')
        with patch.object(d, '_review_stage', side_effect=ValueError('render failed')):
            with self.assertRaisesRegex(ValueError, 'render failed'):
                d.fresh_review_artifacts(token)
        self.assertEqual(meta, d.load('review-patch'))
        self.assertIn('retry_reviewers:correctness,security', d.resume_review_artifacts(token))

    def test_non_ce_artifact_failure_defaults_to_null(self):
        self.assertIn('artifact_failure=null', d.workflow_stage('plan_review'))
        with patch.object(d, 'stage', return_value='Custom review'), patch.object(d, 'stage_adapter', return_value=None):
            self.assertIn('artifact_failure=null', d.workflow_stage('code_review'))

    def test_recovery_round_fresh_after_repair_preserves_evidence(self):
        _, token = self._stopped_ce('')
        old = Path(d.load('review-patch')['ce_artifacts']['run_dir']) / 'saved'
        old.write_text('keep')
        d.recovery_context('repair-patch')
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            d.fresh_review_artifacts(token)
        before = d.recovery_context()
        prompt = d.fresh_review_artifacts(before)
        binding = d.load('recovery')['fresh_ce_run']
        self.assertIn('run_dir:' + binding['run_dir'], prompt)
        self.assertNotIn('retry_reviewers:', prompt)
        self.assertNotEqual(before, d.recovery_context())
        self.assertEqual(old.read_text(), 'keep')
        d.record_review_failure(d.recovery_context(), {'status': 'failed', 'reason': 'artifact_incomplete missing_reviewers=security'})
        self.assertIn('retry_reviewers:security', d.resume_review_artifacts(d.recovery_context()))

    def test_recovery_round_narrows_only_with_current_token(self):
        _, token = self._stopped_ce()
        self.assertIn('retry_reviewers:correctness,security', d.resume_review_artifacts(token))
        wire = {'status': 'failed', 'reason': 'artifact_incomplete missing_reviewers=security'}
        with self.assertRaises(ValueError):
            d.record_review_failure(token, self._report())
        d.record_review_failure(token, self._report(artifact_failure=wire, external_review=None))
        self.assertEqual(d.load('recovery')['report']['missing_tasks'], ['security'])
        self.assertEqual(d.load('recovery')['report']['external_review']['status'], 'completed')
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            d.record_review_failure(token, wire)
        new = d.recovery_context()
        self.assertIn('retry_reviewers:security', d.resume_review_artifacts(new))
        with self.assertRaises(ValueError):
            d.record_review_failure(new, dict(wire, reason='artifact_incomplete missing_reviewers=other'))
        self.assertFalse(d.file_for('replacement').exists())
        d.supply_review(new, self._report())
        with self.assertRaises(ValueError):
            d.fresh_review_artifacts(new)

    def test_recovery_round_replay_failure_preserves_history(self):
        sha, token = self._stopped_ce()
        d.supply_review(token, self._report())
        wire = {'status': 'failed', 'reason': 'artifact_write_denied missing_reviewers=security'}
        with self.assertRaisesRegex(ValueError, 'artifact_write_denied'):
            d.review_receipt('code', sha, self._report(artifact_failure=wire))
        record = d.load('recovery')
        self.assertEqual(record['history'][-1]['replacement']['token'], token)
        self.assertFalse(d.file_for('replacement').exists())
        self.assertIn('retry_reviewers:security', d.resume_review_artifacts(d.recovery_context()))

    def test_recovery_round_stale_replacement_can_start_fresh(self):
        _, token = self._stopped_ce()
        d.supply_review(token, self._report())
        self.plan.chmod(self.plan.stat().st_mode ^ 0o020)
        with self.assertRaisesRegex(ValueError, 'inputs changed'):
            d.recovered_report()
        with self.assertRaisesRegex(ValueError, 'replacement'):
            d.record_review_failure(d.recovery_context(), {'status': 'failed', 'reason': 'artifact_incomplete missing_reviewers=security'})
        self.assertTrue(d.file_for('replacement').exists())
        self.assertIn('run_dir:', d.fresh_review_artifacts(d.recovery_context()))
        self.assertEqual(d.load('recovery')['history'][-1]['replacement']['token'], token)
        self.assertFalse(d.file_for('replacement').exists())

    def test_recovery_replay_omits_temp_dir_policy_note(self):
        sha = self._start_code_review()
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', sha, self._report(coverage_complete=False, blockers=['interrupted']))
        token = d.recovery_context()
        d.supply_review(token, self._report())
        replay_text = d.workflow_stage('code_review')
        self.assertIn('Recovery replay:', replay_text)
        self.assertNotIn('Out-of-worktree CE temporary review directory policy', replay_text)

    def test_archon_validates_updated_execute_plan_workflow(self):
        if shutil.which('archon') is None:
            self.skipTest('archon binary not on PATH')
        archon_home = self.base / 'archon-home'
        archon_home.mkdir()
        proc = subprocess.run(
            ['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(d.WORKFLOWS)],
            capture_output=True,
            text=True,
            env={
                **os.environ,
                'DATABASE_URL': '',
                'ARCHON_HOME': str(archon_home),
                'ARCHON_TELEMETRY_DISABLED': '1',
            },
            check=False,
        )
        combined = proc.stdout + '\n' + proc.stderr
        errors = [line.strip() for line in combined.splitlines() if 'ERROR [' in line]
        if proc.returncode != 0:
            self.assertTrue(errors, combined)
            self.assertTrue(all(line.startswith('ERROR [provider]') for line in errors), combined)
            self.assertEqual(sum("Node 'code_review':" in line for line in errors), 3, combined)


if __name__ == '__main__':
    unittest.main()
