"""Tests for Task 1: passing authoritative patch_file/patch_sha256/reviewed_head/scope_token to ce-code-review."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / 'scripts'
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))
import execute_plan as d  # noqa: E402
import provider_inspect  # noqa: E402
import provider_switch as ps  # noqa: E402
from fixture_env import finish_code, isolate_fixture_env  # noqa: E402


def git(*args, cwd=None):
    return subprocess.check_output(['git', *args], cwd=cwd, text=True).strip()


class ReviewPatchContextTest(unittest.TestCase):
    def setUp(self):
        self.cwd = Path.cwd()
        self.enterContext(patch.dict(os.environ))
        isolate_fixture_env(os.environ)
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = self.tmp / 'repo'
        self.repo.mkdir()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, self.cwd)
        git('init', '-b', 'main')
        git('config', 'user.email', 'test@example.com')
        git('config', 'user.name', 'Test')
        self.plan = Path('docs/dev/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text('# Feature Plan\n\n## U1: Core\nImplement core.\n\n## U2: Extras\nImplement extras.\n')
        Path('.execute-plan').mkdir()
        Path('.execute-plan/config.toml').write_text(
            'plan_dir = "docs/dev/plans"\ntemplate = "compound-engineering"\n',
            encoding='utf-8',
        )
        git('add', '.')
        git('commit', '-m', 'init')
        self.rev = git('rev-parse', 'HEAD')
        git('checkout', '-b', d.branch(self.plan, self.rev))
        self.out = self.tmp / 'artifacts'
        self.out.mkdir()
        os.environ['ARTIFACTS_DIR'] = str(self.out)
        os.environ['INPUTS_PLAN'] = str(self.plan)
        os.environ['INPUTS_REV'] = self.rev
        os.environ['INPUTS_HOME'] = str(d.HOME)

    def _report(self, findings=None, summary='ok', blockers=None):
        return {
            'coverage_complete': not bool(blockers),
            'findings': list(findings or []),
            'blockers': list(blockers or []),
            'missing_tasks': [],
            'decisions': [],
            'prerequisites': [],
            'summary': summary,
            'skills': ['compound-engineering 3.40.0 (ce-code-review)'],
            'external_review': {
                'status': 'completed', 'usable_receipt': True,
                'provider': 'claude', 'route': 'claude',
                'failure_class': 'none', 'failure_reason': None,
                'acp_outcome': 'end_turn', 'acpx_exit': 0,
                'message_chunks': 1, 'permission_category': None,
                'coverage_note': None,
            },
            'role_routes': None,
        }

    def _prepare_module_and_commit(self, modules=None, filename='u1.txt', content='u1 impl\n'):
        d.init()
        plan_sha = d.begin('plan')
        plan_rep = d.review_receipt('plan', plan_sha, self._report(summary='plan clean'))
        d.finish('plan', plan_sha, plan_rep)
        sizing_sha = d.sizing_base()
        if modules is None:
            modules = [
                {'refs': ['U1'], 'reason': 'first', 'acceptance': 'u1 works'},
                {'refs': ['U2'], 'reason': 'second', 'acceptance': 'u2 works'},
            ]
        d.prepare({'modules': modules}, sizing_sha)
        ctx = d.select()
        Path(filename).write_text(content, encoding='utf-8')
        git('add', filename)
        git('commit', '-m', f'implement {filename}')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok',
                       'skills': [], 'blocker': None})
        return ctx

    def test_begin_code_and_workflow_stage_emit_bound_patch_arguments_multi_and_final(self):
        ctx = self._prepare_module_and_commit()
        reviewed = d.begin('code')

        patch_path = self.out / 'execute-plan-review.diff'
        meta_path = self.out / 'execute-plan-review-patch.json'
        self.assertTrue(patch_path.is_file())
        self.assertTrue(meta_path.is_file())
        meta = json.loads(meta_path.read_text(encoding='utf-8'))
        expected_sha = hashlib.sha256(patch_path.read_bytes()).hexdigest()
        self.assertEqual(meta['scope'], 'U1')
        self.assertEqual(meta['scope_token'], 'U1')
        self.assertEqual(meta['base'], ctx['base'])
        self.assertEqual(meta['reviewed_head'], reviewed)
        self.assertEqual(meta['patch_file'], str(patch_path.resolve()))
        self.assertEqual(meta['patch_sha256'], expected_sha)
        self.assertEqual(meta['patch_bytes'], patch_path.stat().st_size)
        self.assertIsNone(meta['review_plan'])

        stage_text = d.workflow_stage('code_review')
        self.assertIn('patch_file:<patch_file from execute-plan-review-patch.json>', stage_text)
        self.assertIn('patch_sha256:<patch_sha256 from execute-plan-review-patch.json>', stage_text)
        self.assertIn('scope:<scope_token from execute-plan-review-patch.json>', stage_text)
        self.assertIn(f'base:{ctx["base"]}', stage_text)
        self.assertIn(f'patch_file:{patch_path.resolve()}', stage_text)
        self.assertIn(f'patch_sha256:{expected_sha}', stage_text)
        self.assertIn(f'reviewed_head:{reviewed}', stage_text)
        self.assertIn('scope:U1', stage_text)
        self.assertIn('omit `plan:` because `review_plan` is null', stage_text)
        self.assertNotIn(f'plan:{self.plan}', stage_text)

        # Complete U1 and U2 -> enter final-plan review and verify scope:final-plan + plan:<path>
        u1_clean = d.review_receipt('code', reviewed, self._report(summary='u1 clean'))
        self.assertEqual(d.review_action(reviewed, u1_clean), 'clean')
        self.assertEqual(d.advance('U1'), 'again')
        d.select()
        Path('u2.txt').write_text('u2 impl\n', encoding='utf-8')
        git('add', 'u2.txt')
        git('commit', '-m', 'implement u2')
        d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok',
                       'skills': [], 'blocker': None})
        u2_sha = d.begin('code')
        u2_clean = d.review_receipt('code', u2_sha, self._report(summary='u2 clean'))
        self.assertEqual(d.review_action(u2_sha, u2_clean), 'clean')
        self.assertEqual(d.advance('U2'), 'done')
        self.assertEqual(d.final_scope(), 'required')
        final_sha = d.begin('code')
        final_stage = d.workflow_stage('code_review')
        self.assertIn('scope:final-plan', final_stage)
        self.assertIn(f'plan:{self.plan}', final_stage)
        self.assertIn(f'reviewed_head:{final_sha}', final_stage)

        # Workflow YAML and Archon schema validation
        wf_text = (d.WORKFLOWS / '.archon' / 'workflows' / 'execute-plan.yaml').read_text(encoding='utf-8')
        self.assertIn('execute-plan-review-patch.json', wf_text)
        self.assertIn('scope_token', wf_text)
        if shutil.which('archon'):
            archon_home = self.tmp / 'archon-home'
            archon_home.mkdir(exist_ok=True)
            val = subprocess.run(
                ['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(d.WORKFLOWS)],
                capture_output=True, text=True, check=False,
                env={**os.environ, 'DATABASE_URL': '', 'ARCHON_HOME': str(archon_home),
                     'ARCHON_TELEMETRY_DISABLED': '1'},
            )
            combined = val.stdout + '\n' + val.stderr
            if val.returncode != 0:
                errors = [line.strip() for line in combined.splitlines() if 'ERROR [' in line]
                self.assertTrue(errors and all(line.startswith('ERROR [provider]') for line in errors), combined)

    def test_review_patch_and_switch_digest_include_only_changed_gitlinks(self):
        d.init()
        git('config', '-f', '.gitmodules', 'submodule.vendor.path', 'vendor')
        git('config', 'submodule.vendor.ignore', 'all')
        git('add', '.gitmodules')
        git('update-index', '--add', '--cacheinfo', f'160000,{self.rev},vendor')
        git('commit', '-qm', 'initial vendor')
        base = d.head()
        for changed in (False, True):
            with self.subTest(changed=changed):
                Path('u1.txt').write_text(f'change {changed}\n')
                git('add', 'u1.txt')
                if changed:
                    git('update-index', '--cacheinfo', f'160000,{base},vendor')
                git('commit', '-qm', 'implementation')
                digest = d.review_patch(base, d.head(), write=True)
                patch_text = d.review_patch_path().read_text()
                self.assertEqual('diff --git a/vendor b/vendor' in patch_text, changed)
                self.assertEqual(digest, provider_inspect.compute_authoritative_patch_digest(d, base, d.head()))

    def test_single_module_includes_plan_token_and_clears_patch_meta_on_transitions(self):
        ctx = self._prepare_module_and_commit(
            modules=[{'refs': ['U1', 'U2'], 'reason': 'single pass', 'acceptance': 'all works'}],
        )
        reviewed = d.begin('code')
        meta = d.load('review-patch')
        self.assertEqual(meta['review_plan'], str(self.plan))
        stage_text = d.workflow_stage('code_review')
        self.assertIn(f'plan:{self.plan}', stage_text)
        self.assertIn('scope:U1,U2', stage_text)
        self.assertIn(f'base:{ctx["base"]}', stage_text)

        rep = d.review_receipt('code', reviewed, self._report(findings=['fix bug']))
        self.assertEqual(d.review_action(reviewed, rep), 'fix')
        # review-patch remains valid at the same reviewed HEAD during fix (needed for clean-tree resume/replay)
        self.assertTrue(d.file_for('review-patch').exists())

        Path('u1.txt').write_text('u1 fixed\n', encoding='utf-8')
        self.assertEqual(finish_code(d, reviewed, rep, 'fixed'), 'again')
        self.assertFalse(d.file_for('review-patch').exists())
        self.assertNotIn('Authoritative code-review patch', d.workflow_stage('code_review'))
        r2 = d.begin('code')
        self.assertNotEqual(r2, reviewed)
        self.assertEqual(d.load('review-patch')['reviewed_head'], r2)
        clean_rep = d.review_receipt('code', r2, self._report(summary='clean'))
        self.assertEqual(d.review_action(r2, clean_rep), 'clean')
        self.assertFalse(d.file_for('review-patch').exists())

    def test_recovered_fix_clean_tree_resume_and_resume_stage_from_review_preserve_review_patch(self):
        self._prepare_module_and_commit()
        reviewed = d.begin('code')
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', reviewed, self._report(blockers=['interrupted']))
        token = d.recovery_context()
        supplied = self._report(findings=['fix recovered bug'])
        d.supply_review(token, supplied)
        rec_rep = d.review_receipt('code', reviewed, supplied)
        self.assertEqual(d.review_action(reviewed, rec_rep), 'fix')
        self.assertTrue(d.file_for('review-patch').is_file())
        # Clean-tree crash before edits routes back to review via code_route() -> begin('code') -> workflow_stage()
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.begin('code'), reviewed)
        self.assertIn('Recovery replay', d.workflow_stage('code_review'))
        self.assertEqual(d.review_receipt('code', reviewed, supplied)['_recovery_token'], token)
        self.assertEqual(d.review_action(reviewed, rec_rep), 'fix')

        # Also verify explicit resume-stage --from review preserves review-patch and replays cleanly
        d.sd.record_stage_blocker(
            d, stage='modules.fix_code', module='U1', category='environment_unavailable',
            reason='transient fix stop', base=d.load('scope')['base'],
        )
        d.sd.resume_stage_cli(d, ['--from', 'review', '--note', 'retry review'])
        self.assertFalse(d.file_for('fix-receipt').exists())
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.begin('code'), reviewed)
        self.assertIn('Recovery replay', d.workflow_stage('code_review'))
        self.assertEqual(d.review_receipt('code', reviewed, supplied)['_recovery_token'], token)
        self.assertEqual(d.review_action(reviewed, rec_rep), 'fix')
        Path('u1.txt').write_text('u1 fixed after recovery\n', encoding='utf-8')
        self.assertEqual(finish_code(d, reviewed, rec_rep, 'fixed'), 'again')
        self.assertFalse(d.file_for('review-patch').exists())

    def test_tampering_symlinks_receipt_recovery_and_repair_patch_fail_closed(self):
        self._prepare_module_and_commit()
        reviewed = d.begin('code')
        patch_path = self.out / 'execute-plan-review.diff'
        meta_path = self.out / 'execute-plan-review-patch.json'
        orig_diff = patch_path.read_bytes()
        orig_meta = json.loads(meta_path.read_text(encoding='utf-8'))

        # 1. Tamper diff while metadata exists -> workflow_stage fails closed; then also delete metadata,
        #    verify review_receipt & recovery_context fail closed, and recovery-context repair-patch restores BOTH.
        patch_path.write_text('tampered diff\n', encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'missing or incorrect review patch'):
            d.workflow_stage('code_review')
        meta_path.unlink()
        with self.assertRaisesRegex(ValueError, 'recovery'):
            d.review_receipt('code', reviewed, self._report(blockers=['interrupted']))
        with self.assertRaisesRegex(ValueError, 'repair-patch'):
            d.recovery_context()
        self.assertIsNone(d.recovery_context('repair-patch'))
        self.assertEqual(patch_path.read_bytes(), orig_diff)
        self.assertEqual(json.loads(meta_path.read_text(encoding='utf-8')), orig_meta)
        d.file_for('recovery').unlink()
        restored_stage = d.workflow_stage('code_review')
        self.assertIn(f'patch_sha256:{orig_meta["patch_sha256"]}', restored_stage)

        # 2. Tampering each field hits its specific check (and review_receipt + recovery_context fail closed)
        tamper_cases = (
            ('patch_sha256', '0' * 64, 'digest mismatch'),
            ('patch_sha256', 'not-hex', 'invalid SHA or digest'),
            ('patch_file', '/tmp/other.diff', 'path mismatch'),
            ('scope', 'U2', 'stale or mismatched'),
            ('scope_token', 'U2', 'stale or mismatched'),
            ('reviewed_head', 'a' * 40, 'stale or mismatched'),
            ('patch_bytes', orig_meta['patch_bytes'] + 1, 'byte size mismatch'),
        )
        for field, bad_val, pattern in tamper_cases:
            with self.subTest(field=field, bad_val=bad_val):
                meta_path.write_text(json.dumps({**orig_meta, field: bad_val}), encoding='utf-8')
                with self.assertRaisesRegex(ValueError, pattern):
                    d.workflow_stage('code_review')
                with self.assertRaisesRegex(ValueError, 'repair-patch'):
                    d.review_receipt('code', reviewed, self._report())
                self.assertTrue(d.file_for('recovery').exists())
                with self.assertRaisesRegex(ValueError, 'repair-patch'):
                    d.recovery_context()
                d.file_for('recovery').unlink()
        meta_path.write_text(json.dumps(orig_meta), encoding='utf-8')

        # 3. Deleting execute-plan-review-patch.json causes review_receipt to fail closed into recovery
        meta_path.unlink()
        with self.assertRaisesRegex(ValueError, 'repair-patch'):
            d.review_receipt('code', reviewed, self._report())
        with self.assertRaisesRegex(ValueError, 'repair-patch'):
            d.recovery_context()
        d.file_for('recovery').unlink()

        # 4. Dangling AND live-target symlinks on review-patch, scope, and review.diff fail closed (O_NOFOLLOW)
        missing_target = self.tmp / 'nonexistent-target.json'
        live_meta_target = self.tmp / 'live-meta.json'
        live_meta_target.write_text(json.dumps(orig_meta), encoding='utf-8')
        for link_target in (missing_target, live_meta_target):
            meta_path.symlink_to(link_target)
            with self.assertRaisesRegex(ValueError, 'unsafe review-patch'):
                d.workflow_stage('code_review')
            with self.assertRaisesRegex(ValueError, 'repair-patch'):
                d.review_receipt('code', reviewed, self._report())
            # repair-patch must fail BEFORE mutating recovery or deleting replacement!
            rec_before = d.file_for('recovery').read_bytes()
            d.file_for('replacement').write_text('{"keep":true}', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'symlinked or unsafe review-patch'):
                d.recovery_context('repair-patch')
            self.assertEqual(d.file_for('recovery').read_bytes(), rec_before)
            self.assertTrue(d.file_for('replacement').exists())
            d.file_for('replacement').unlink()
            with self.assertRaisesRegex(ValueError, 'repair-patch'):
                d.recovery_context()
            d.file_for('recovery').unlink()
            # prepare_review_patch must fail BEFORE overwriting execute-plan-review.diff
            patch_path.write_bytes(b'keep-sentinel')
            with self.assertRaisesRegex(ValueError, 'symlinked or unsafe review-patch'):
                d.prepare_review_patch(d.load('scope'), reviewed)
            self.assertEqual(patch_path.read_bytes(), b'keep-sentinel')
            meta_path.unlink()

        # 5. Pre-existing .tmp symlink is NOT followed by prepare_review_patch
        victim = self.tmp / 'victim.txt'
        victim.write_text('untouched', encoding='utf-8')
        tmp_link = meta_path.with_suffix('.tmp')
        tmp_link.symlink_to(victim)
        d.prepare_review_patch(d.load('scope'), reviewed)
        self.assertEqual(victim.read_text(encoding='utf-8'), 'untouched')
        tmp_link.unlink()

        # 5b. Live symlink on execute-plan-review.diff fails closed (O_NOFOLLOW)
        live_diff_target = self.tmp / 'live-diff.patch'
        live_diff_target.write_bytes(orig_diff)
        patch_path.unlink()
        patch_path.symlink_to(live_diff_target)
        with self.assertRaisesRegex(ValueError, 'missing or incorrect review patch'):
            d.review_patch(d.load('scope')['base'], reviewed, write=False)
        with self.assertRaisesRegex(ValueError, 'missing or unsafe review patch'):
            d.workflow_stage('code_review')
        patch_path.unlink()
        patch_path.write_bytes(orig_diff)

        # 6. Dangling AND live symlinks on execute-plan-scope.json fail closed in workflow_stage & verified_review_patch_metadata
        scope_path = d.file_for('scope')
        saved_scope = scope_path.read_bytes()
        live_scope_target = self.tmp / 'live-scope.json'
        live_scope_target.write_bytes(saved_scope)
        for scope_target in (self.tmp / 'missing-scope.json', live_scope_target):
            scope_path.unlink()
            scope_path.symlink_to(scope_target)
            with self.assertRaisesRegex(ValueError, 'unsafe symlinked scope'):
                d.workflow_stage('code_review')
            with self.assertRaisesRegex(ValueError, 'missing or unsafe scope'):
                d.verified_review_patch_metadata()
        scope_path.unlink()
        scope_path.write_bytes(saved_scope)

        # 7. Advancing HEAD after begin('code') fails closed
        Path('extra.txt').write_text('extra\n', encoding='utf-8')
        git('add', 'extra.txt')
        git('commit', '-m', 'unexpected commit')
        with self.assertRaisesRegex(ValueError, 'stale or mismatched review-patch'):
            d.workflow_stage('code_review')

    def test_scope_sanitization_metacharacters_length_cap_and_spaced_artifacts_dir(self):
        # Direct unit checks on _sanitize_scope_token and _format_review_token
        long_scope = ','.join(f'U{i}' for i in range(1, 60))
        self.assertGreater(len(long_scope), 128)
        bounded = d._sanitize_scope_token(long_scope)
        self.assertLessEqual(len(bounded), 128)
        self.assertRegex(bounded, r'^[A-Za-z0-9._,/-]+$')

        evil = 'auth\t$(whoami)\r`id`$HOME\u2028"apply:local"'
        clean = d._sanitize_scope_token(evil)
        self.assertRegex(clean, r'^[A-Za-z0-9._,/-]+$')
        for bad in ('$', '`', '"', '\t', '\r', '\u2028', ':'):
            self.assertNotIn(bad, clean)
        self.assertIsNone(d._sanitize_scope_token('  $$$ ``` ""  '))

        for bad_val in ('ok\nnext', 'ok\rnext', 'ok\u2028next', 'ok`cmd`'):
            with self.assertRaisesRegex(ValueError, 'unsafe character'):
                d._format_review_token('patch_file', bad_val)

        # Non-U-heading plan with spaces + metacharacters in deliverable name and spaces in ARTIFACTS_DIR
        self.plan.write_text('# Feature Plan\n\nBuild auth service and billing worker.\n', encoding='utf-8')
        git('add', str(self.plan))
        git('commit', '-m', 'plain plan')
        self.rev = git('rev-parse', 'HEAD')
        git('checkout', '-b', d.branch(self.plan, self.rev))
        spaced_out = self.tmp / 'artifacts with spaces'
        spaced_out.mkdir()
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(spaced_out), 'INPUTS_REV': self.rev}):
            self._prepare_module_and_commit(
                modules=[
                    {'refs': ['auth\tservice $(x)'], 'reason': 'auth', 'acceptance': 'auth ok'},
                    {'refs': ['billing worker'], 'reason': 'billing', 'acceptance': 'billing ok'},
                ],
            )
            reviewed = d.begin('code')
            meta = d.load('review-patch')
            self.assertEqual(meta['scope_token'], 'auth-service-x')
            stage_text = d.workflow_stage('code_review')
            self.assertIn(f'patch_file:"{meta["patch_file"]}"', stage_text)
            self.assertIn('scope:auth-service-x', stage_text)
            self.assertNotIn('$(x)', stage_text)
            self.assertIn(f'reviewed_head:{reviewed}', stage_text)
            self.assertIn(f'patch_sha256:{meta["patch_sha256"]}', stage_text)

        # Non-ASCII deliverable producing scope_token=None omits scope: and passes workflow_stage + review_receipt
        null_out = self.tmp / 'artifacts-null-scope'
        null_out.mkdir()
        git('checkout', '-b', 'reset-for-null-scope', self.rev)
        git('branch', '-D', d.branch(self.plan, self.rev))
        git('checkout', '-b', d.branch(self.plan, self.rev))
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(null_out), 'INPUTS_REV': self.rev}):
            self._prepare_module_and_commit(
                modules=[
                    {'refs': ['认证模块'], 'reason': 'auth', 'acceptance': 'auth ok'},
                    {'refs': ['计费模块'], 'reason': 'billing', 'acceptance': 'billing ok'},
                ],
                filename='auth_cn.txt',
            )
            r_cn = d.begin('code')
            cn_meta = d.load('review-patch')
            self.assertIsNone(cn_meta['scope_token'])
            cn_stage = d.workflow_stage('code_review')
            self.assertIn('- scope_token: null', cn_stage)
            pass_line = [ln for ln in cn_stage.splitlines() if ln.startswith('Pass `')][0]
            self.assertNotIn('scope:', pass_line)
            self.assertIn(f'patch_sha256:{cn_meta["patch_sha256"]}', pass_line)
            rep_cn = d.review_receipt('code', r_cn, self._report(summary='cn clean'))
            self.assertEqual(d.review_action(r_cn, rep_cn), 'clean')

    def test_sha256_git_repo_64_hex_revisions_supported(self):
        sha256_repo = self.tmp / 'repo-sha256'
        sha256_repo.mkdir()
        init_res = subprocess.run(['git', 'init', '--object-format=sha256', '-b', 'main'],
                                  cwd=sha256_repo, capture_output=True, text=True)
        if init_res.returncode != 0:
            self.skipTest('git --object-format=sha256 unavailable')
        os.chdir(sha256_repo)
        git('config', 'user.email', 'test@example.com')
        git('config', 'user.name', 'Test')
        plan = Path('docs/dev/plans/feature-plan.md')
        plan.parent.mkdir(parents=True)
        plan.write_text('# Plan\n\n## U1: Core\nDo core.\n', encoding='utf-8')
        Path('.execute-plan').mkdir()
        Path('.execute-plan/config.toml').write_text('plan_dir = "docs/dev/plans"\ntemplate = "compound-engineering"\n')
        git('add', '.')
        git('commit', '-m', 'init sha256')
        rev = git('rev-parse', 'HEAD')
        self.assertEqual(len(rev), 64)
        git('checkout', '-b', d.branch(plan, rev))
        out256 = self.tmp / 'artifacts-sha256'
        out256.mkdir()
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(out256), 'INPUTS_PLAN': str(plan), 'INPUTS_REV': rev}):
            self._prepare_module_and_commit(
                modules=[{'refs': ['U1'], 'reason': 'single', 'acceptance': 'ok'}],
                filename='sha256.txt',
            )
            reviewed = d.begin('code')
            self.assertEqual(len(reviewed), 64)
            meta = d.verified_review_patch_metadata()
            self.assertEqual(meta['reviewed_head'], reviewed)
            self.assertIn(f'reviewed_head:{reviewed}', d.workflow_stage('code_review'))

    def test_seed_switch_writes_review_patch_metadata_and_handles_missing_scope_ctx(self):
        ctx = self._prepare_module_and_commit()
        reviewed = d.begin('code')
        expected_sha = d.load('review-patch')['patch_sha256']
        gitdir = Path(git('rev-parse', '--absolute-git-dir'))

        for has_scope_ctx, sw_id in ((True, 'a' * 24), (False, 'b' * 24)):
            with self.subTest(has_scope_ctx=has_scope_ctx):
                sw_dir = gitdir / 'execute-plan-switches' / sw_id
                sw_runtime = sw_dir / 'runtime'
                sw_runtime.mkdir(parents=True)
                record = {
                    'switch_id': sw_id,
                    'parent_run_id': '11111111-1111-4111-8111-111111111111',
                    'root_run_id': '11111111-1111-4111-8111-111111111111',
                    'created_at': '2026-12-16T00:00:00Z',
                    'plan': str(self.plan),
                    'rev': self.rev,
                    'branch': d.branch(self.plan, self.rev),
                    'head': reviewed,
                    'base': ctx['base'],
                    'patch_sha256': expected_sha,
                    'worktree_digest': d.sd.worktree_digest(d),
                    'partition': d.load('partition'),
                    'completed': {},
                    'skipped': {},
                    'modules_state': d.load('modules-state'),
                    'has_modules_state': True,
                    'scope_ctx': ctx if has_scope_ctx else None,
                    'verified': d.load('verified'),
                    'implemented': d.load('implemented'),
                    'verification': d.load('verification') if d.file_for('verification').exists() else None,
                    'fix_receipt': None,
                    'stage_resume': None,
                    'partial_review': None,
                    'evidence_reuse': {'has_partial_evidence': False, 'reusable_roles': [], 'rerun_roles': []},
                    'peer_eligibility': {'status': 'not_configured', 'require_independent_peer': False},
                    'authorization': {'authorized_by': 'Nex', 'executed_by': 'direct-human', 'reason': 'test'},
                    'scope': 'remaining',
                    'old_route': {'provider': 'pi', 'model': 'openai/gpt-6.3-astra', 'effort': 'medium'},
                    'requested_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'resolved_route': {'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                    'stop_diagnosis': {'category': 'quota_exhausted'},
                    'resume_mode': 'switch_module_review',
                    'first_unfinished_stage': 'modules.review_code.code_review',
                    'active_scope': 'U1',
                    'used_rounds': 0,
                    'current_budget': 20,
                    'remaining_rounds': 20,
                    'original_limits': {'plan_review': 10, 'code_review': 20},
                    'plan_accepted_by_human': False,
                    'reviewed_sha_for_sizing': None,
                    'prior_resolved_count': 0,
                }
                (sw_dir / 'record.json').write_text(json.dumps(record), encoding='utf-8')
                child_out = self.tmp / f'child-{sw_id}'
                child_out.mkdir()
                with patch.dict(os.environ, {'ARTIFACTS_DIR': str(child_out), 'INPUTS_SWITCH': sw_id,
                                             'INPUTS_HOME': str(sw_runtime)}), patch.object(d, 'HOME', sw_runtime):
                    ps.seed_switch(d, self.plan, self.rev, sw_id)
                    self.assertTrue((child_out / 'execute-plan-review.diff').is_file())
                    if has_scope_ctx:
                        meta = json.loads((child_out / 'execute-plan-review-patch.json').read_text(encoding='utf-8'))
                        self.assertEqual(meta['patch_sha256'], expected_sha)
                        self.assertEqual(meta['scope_token'], 'U1')
                        stage_text = d.workflow_stage('code_review')
                        self.assertIn(f'patch_sha256:{expected_sha}', stage_text)
                    else:
                        self.assertFalse((child_out / 'execute-plan-review-patch.json').exists())


if __name__ == '__main__':
    unittest.main()
