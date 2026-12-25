"""Cross-cutting linked-run tests: rollback, tamper rejection, shared locking, and skipped-entry checks."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import threading
import unittest
from unittest.mock import patch

from fixture_env import finish_code

import test_stage_jump as fixture
import linked_run as lr

d = fixture.d
rc_cont = fixture.rc_cont
sj = fixture.sj
ROOT_RUN = fixture.ROOT_RUN
CHILD_RUN = fixture.CHILD_RUN


class LinkedRunTest(fixture.StageJumpTestBase):
    def test_abandon_and_launch_failures_roll_back_and_cross_claim_rejected(self):
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        run_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')
        real_run = sj.subprocess.run

        abandon_timeouts = []

        def fail_abandon(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                abandon_timeouts.append(kwargs.get('timeout'))
                raise subprocess.TimeoutExpired(cmd, kwargs.get('timeout'))
            return real_run(cmd, **kwargs)

        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=fail_abandon):
            with self.assertRaises(subprocess.TimeoutExpired):
                sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                            '--authorized-by', 'Nex', '--reason', 'abandon times out')
        self.assertEqual(abandon_timeouts, [lr.ABANDON_TIMEOUT_SECONDS])
        self.assertFalse((self.gitdir / sj.JUMP_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

        def fail_after_start(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'abandon']:
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                (self.archon_root / 'artifacts' / 'runs' / CHILD_RUN).mkdir(parents=True)
                raise subprocess.CalledProcessError(1, cmd)
            return real_run(cmd, **kwargs)

        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=fail_after_start):
            with self.assertRaises(subprocess.CalledProcessError):
                sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                            '--authorized-by', 'Nex', '--reason', 'fails mid-run')
        self.assertTrue((self.gitdir / sj.JUMP_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

        # Duplicate jump and cross-claiming with continue-review are both rejected.
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})):
            with self.assertRaisesRegex(ValueError, 'already has a stage jump'):
                sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')
        failed_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='failed')
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: failed_doc})):
            with self.assertRaisesRegex(ValueError, 'already has a stage jump'):
                rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '5')

    def test_pre_launch_summary_and_abandon_hook_failure_roll_back_claim(self):
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        run_doc = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')
        jump_root = self.gitdir / sj.JUMP_DIR_NAME
        claim_path = jump_root / 'by-parent' / f'{ROOT_RUN}.json'

        # 1. If printing the summary raises (e.g. BrokenPipeError / UnicodeEncodeError), roll back claim & staged dir.
        recorded = {}
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess(recorded)), \
                patch('builtins.print', side_effect=BrokenPipeError('stdout closed')):
            with self.assertRaises(BrokenPipeError):
                sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                            '--authorized-by', 'Nex', '--reason', 'print fails before launch')
        self.assertFalse(claim_path.exists())
        self.assertEqual([p.name for p in jump_root.iterdir()], ['by-parent'])
        self.assertEqual(recorded, {})

        # 2. If abandon_run_id_fn raises before abandon/run, roll back claim & staged dir cleanly as well.
        def boom_abandon(_ctx):
            raise RuntimeError('abandon lookup failed')

        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess(recorded)), \
                patch('builtins.print'):
            with self.assertRaisesRegex(RuntimeError, 'abandon lookup failed'):
                lr.stage_and_dispatch_child_run(
                    d,
                    dir_name=sj.JUMP_DIR_NAME,
                    kind_label='stage jump',
                    input_key='jump',
                    inspect_fn=lambda: sj.inspect_jump(d, ROOT_RUN, 'U5:implement'),
                    expected_context=None,
                    context_mismatch_message='mismatch',
                    id_seed_fn=lambda ctx: f"{ctx['token']}:hook-fail",
                    limits_fn=lambda ctx: (ctx['original_limits'], None),
                    build_record_fn=lambda jid, ctx, _state, ts: {'jump_id': jid, 'created_at': ts},
                    build_claim_fn=lambda jid, ctx, ts: {'jump_id': jid, 'parent_run_id': ctx['run_id'], 'created_at': ts},
                    already_claimed_message='already claimed',
                    summary_fn=lambda jid, _ctx, _rt: f'Jump: {jid}',
                    abandon_run_id_fn=boom_abandon,
                )
        self.assertFalse(claim_path.exists())
        self.assertEqual([p.name for p in jump_root.iterdir()], ['by-parent'])
        self.assertEqual(recorded, {})

        # 3. After both pre-launch rollbacks, a retry succeeds normally.
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: run_doc})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess(recorded)):
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                        '--authorized-by', 'Nex', '--reason', 'retry after rollback')
        self.assertTrue(claim_path.exists())
        self.assertEqual(recorded['abandoned'], [ROOT_RUN])

    def test_preserved_commits_protected_path_and_config_integrity_rejected(self):
        cfg_path = Path('.execute-plan/config.toml')
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text(
            'protected = ["secrets/**"]\n\n'
            '[[verify]]\n'
            'paths = ["*.txt"]\n'
            'run = ["true"]\n',
            encoding='utf-8',
        )
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'add trusted execute-plan config')
        self.approved_rev = d.head()
        new_branch = d.branch(self.plan, self.approved_rev)
        d.git('branch', '-m', new_branch)
        self.branch = new_branch

        base_head = self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        paused = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')

        # 1. Tampering with .execute-plan/config.toml in a preserved commit is rejected.
        cfg_path.write_text('protected = []\n', encoding='utf-8')
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'tamper config')
        try:
            with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})):
                with self.assertRaisesRegex(ValueError, 'config\\.toml changed since approved revision'):
                    sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')
        finally:
            d.git('reset', '--hard', '-q', base_head)

        # 2. Protected paths (AGENTS.md, .githooks/, extra protected globs, sibling plan_dir files,
        # case variants, and unverified edits to <name>-code-review.md) are rejected.
        for rel_path, content in (
            ('AGENTS.md', 'hijack\n'),
            ('agents.md', 'case-variant hijack\n'),
            ('.githooks/pre-commit', '#!/bin/sh\nexit 0\n'),
            ('.GitHooks/pre-commit', '#!/bin/sh\nexit 0\n'),
            ('.Compound-Engineering/config.yaml', 'review_agent: hijacked\n'),
            ('secrets/token.txt', 'leaked\n'),
            ('Secrets/token.txt', 'case-variant leaked\n'),
            ('docs/plans/other-note.md', 'unreviewed\n'),
            ('docs/plans/feature-code-review.md', '# forged code review journal\n'),
        ):
            target = Path(rel_path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding='utf-8')
            d.git('add', rel_path)
            d.git('commit', '-qm', f'modify {rel_path}')
            try:
                with self.subTest(rel_path=rel_path), \
                        patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})):
                    self.assertIn(rel_path, d.git_paths('diff', '--no-renames', '--name-only', '-z', base_head, d.head()))
                    with self.assertRaisesRegex(ValueError, 'protected workflow/plan artifacts'):
                        sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')
            finally:
                d.git('reset', '--hard', '-q', base_head)

        # 2b. Directory symlinks shadowing protected directories or static glob roots are rejected.
        for link_name, backing_dir, payload_name in (
            ('.githooks', 'evil_hooks', 'pre-commit'),
            ('.compound-engineering', 'evil_ce', 'config.yaml'),
            ('secrets', 'evil_secrets', 'token.txt'),
        ):
            backing = Path(backing_dir)
            backing.mkdir(parents=True, exist_ok=True)
            (backing / payload_name).write_text('shadowed\n', encoding='utf-8')
            Path(link_name).symlink_to(backing_dir)
            d.git('add', link_name, str(backing / payload_name))
            d.git('commit', '-qm', f'symlink shadow {link_name}')
            try:
                with self.subTest(symlink_dir=link_name), \
                        patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})):
                    with self.assertRaisesRegex(ValueError, 'protected workflow/plan artifacts'):
                        sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')
            finally:
                d.git('reset', '--hard', '-q', base_head)

        # 3. seed_jump refuses both a late AGENTS.md commit and a late code-review journal tamper
        # even if record.json's from_head is updated to the tampered commit.
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})), \
                patch.object(sj.subprocess, 'run', side_effect=self._ok_subprocess()):
            sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                        '--authorized-by', 'Nex', '--reason', 'valid jump before tamper')
        jump_id = self._claimed_jump_id(ROOT_RUN)
        jump_dir = self.gitdir / sj.JUMP_DIR_NAME / jump_id
        rec_path = jump_dir / 'record.json'
        orig_rec = json.loads(rec_path.read_text(encoding='utf-8'))
        child_runtime = jump_dir / 'runtime'
        child_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        child_artifacts.mkdir(parents=True)
        child_env = dict(os.environ, ARTIFACTS_DIR=str(child_artifacts),
                         INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                         INPUTS_HOME=str(child_runtime), INPUTS_JUMP=jump_id)

        for rel_path, content in (
            ('AGENTS.md', 'late tamper\n'),
            ('docs/plans/feature-code-review.md', '## forged @ deadbeef\n'),
        ):
            target = Path(rel_path)
            target.write_text(content, encoding='utf-8')
            d.git('add', rel_path)
            d.git('commit', '-qm', f'late tamper {rel_path}')
            tampered_head = d.head()
            rec = dict(orig_rec, from_head=tampered_head)
            rec_path.write_text(json.dumps(rec, indent=2), encoding='utf-8')
            try:
                with self.subTest(seed_tamper=rel_path), \
                        patch.object(d, 'HOME', child_runtime), patch.dict(os.environ, child_env):
                    with self.assertRaisesRegex(ValueError, 'protected workflow/plan artifacts'):
                        d.init()
            finally:
                d.git('reset', '--hard', '-q', base_head)
                rec_path.write_text(json.dumps(orig_rec, indent=2), encoding='utf-8')

    def test_code_review_journal_tamper_after_findings_round_and_continuation_baseline(self):
        # Legitimate driver findings round on U1 writes docs/plans/feature-code-review.md and is accepted.
        findings_head = self._setup_partitioned_run(u1_commits=True, u1_review_round=True)
        paused = self._archon_run(ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home, status='paused')
        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})):
            ctx = sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')
        self.assertEqual(ctx['head'], findings_head)

        # An implementer commit tampering docs/plans/feature-code-review.md on top of the findings commit is rejected.
        code_log = Path('docs/plans/feature-code-review.md')
        code_log.write_text('# wiped journal\n', encoding='utf-8')
        d.git('add', str(code_log))
        d.git('commit', '-qm', 'tamper code review journal')
        try:
            with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: paused})):
                with self.assertRaisesRegex(ValueError, 'protected workflow/plan artifacts: docs/plans/feature-code-review\\.md'):
                    sj.dispatch(d, 'jump-context', '--run', ROOT_RUN, '--to', 'U5:implement')
        finally:
            d.git('reset', '--hard', '-q', findings_head)

        # Jumping from a continuation run (which does not carry parent code-commit) preserves the trusted
        # continuation head baseline while still rejecting a subsequent code-review journal tamper.
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            for i in range(2, 6):
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report(findings=[f'issue {i}']))
                self.assertEqual(d.review_action(c_sha, rep), 'fix')
                Path('u1.txt').write_text(f'v{i}\n')
                self.assertEqual(finish_code(d, c_sha, rep, f'fix {i}'), 'again')
        exhausted_head = d.head()
        failed_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.review_code', prior_limit=5, outer_iteration=1,
        )
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: failed_doc})), \
                patch.object(subprocess, 'run', side_effect=self._ok_subprocess()):
            cont_ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '3')
            rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '3',
                             '--context', cont_ctx['token'], '--reason', 'more U1 rounds')
        cont_claim = self.gitdir / rc_cont.CONT_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json'
        cont_id = json.loads(cont_claim.read_text(encoding='utf-8'))['continuation_id']
        cont_runtime = self.gitdir / rc_cont.CONT_DIR_NAME / cont_id / 'runtime'
        cont_artifacts = self.archon_root / 'artifacts' / 'runs' / CHILD_RUN
        cont_artifacts.mkdir(parents=True)
        cont_env = dict(os.environ, ARTIFACTS_DIR=str(cont_artifacts),
                        INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan),
                        INPUTS_HOME=str(cont_runtime), INPUTS_CONTINUATION=cont_id)
        with patch.object(d, 'HOME', cont_runtime), patch.dict(os.environ, cont_env):
            d.init()
            self.assertFalse(d.file_for('code-commit').exists())

        paused_cont = self._archon_run(CHILD_RUN, artifacts=cont_artifacts, home=cont_runtime,
                                       status='paused', continuation=cont_id)
        with patch.object(sj, 'archon', side_effect=self._fake_archon({CHILD_RUN: paused_cont})):
            cont_jump_ctx = sj.dispatch(d, 'jump-context', '--run', CHILD_RUN, '--to', 'U5:implement')
        self.assertEqual(cont_jump_ctx['head'], exhausted_head)

        code_log.write_text('# forged during continuation\n', encoding='utf-8')
        d.git('add', str(code_log))
        d.git('commit', '-qm', 'tamper journal in continuation')
        try:
            with patch.object(sj, 'archon', side_effect=self._fake_archon({CHILD_RUN: paused_cont})):
                with self.assertRaisesRegex(ValueError, 'protected workflow/plan artifacts: docs/plans/feature-code-review\\.md'):
                    sj.dispatch(d, 'jump-context', '--run', CHILD_RUN, '--to', 'U5:implement')
        finally:
            d.git('reset', '--hard', '-q', exhausted_head)

    def test_shared_lock_serializes_concurrent_jump_and_continue_review(self):
        # Drive U1 through 5 findings rounds so ROOT_RUN is eligible for BOTH continue-review and jump.
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            for i in range(1, 6):
                c_sha = d.begin('code')
                rep = d.review_receipt('code', c_sha, self._report(findings=[f'issue {i}']))
                self.assertEqual(d.review_action(c_sha, rep), 'fix')
                Path('u1.txt').write_text(f'v{i}\n')
                self.assertEqual(finish_code(d, c_sha, rep, f'fix {i}'), 'again')

        failed_doc = self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.review_code', prior_limit=5, outer_iteration=1,
        )
        with patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: failed_doc})):
            cont_ctx = rc_cont.dispatch(d, 'continue-review-context', '--run', ROOT_RUN, '--add-rounds', '3')

        in_jump_validate = threading.Event()
        release_jump = threading.Event()
        cont_at_lock = threading.Event()
        cont_acquired_while_jump_held = threading.Event()
        lock_state = {'calls': 0, 'jump_holding': False}
        lock_mu = threading.Lock()
        real_run = subprocess.run
        real_exclusive_file_lock = d.exclusive_file_lock

        @contextmanager
        def tracking_exclusive_file_lock(*args, **kwargs):
            with lock_mu:
                lock_state['calls'] += 1
                call_num = lock_state['calls']
            if call_num == 2:
                cont_at_lock.set()
            with real_exclusive_file_lock(*args, **kwargs):
                if call_num == 1:
                    with lock_mu:
                        lock_state['jump_holding'] = True
                    try:
                        yield
                    finally:
                        with lock_mu:
                            lock_state['jump_holding'] = False
                else:
                    with lock_mu:
                        if lock_state['jump_holding']:
                            cont_acquired_while_jump_held.set()
                    yield

        def coordinated_run(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                if not in_jump_validate.is_set():
                    in_jump_validate.set()
                    release_jump.wait(timeout=10)
                return subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                return subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, **kwargs)

        errors = {}

        def run_jump():
            try:
                sj.dispatch(d, 'jump', '--run', ROOT_RUN, '--to', 'U5:implement',
                            '--authorized-by', 'Nex', '--reason', 'concurrent jump')
            except BaseException as exc:
                errors['jump'] = exc

        def run_continue():
            try:
                rc_cont.dispatch(d, 'continue-review', '--run', ROOT_RUN, '--add-rounds', '3',
                                 '--context', cont_ctx['token'], '--reason', 'concurrent continue')
            except BaseException as exc:
                errors['continue'] = exc

        with patch.object(sj, 'archon', side_effect=self._fake_archon({ROOT_RUN: failed_doc})), \
                patch.object(rc_cont, 'archon', side_effect=self._fake_archon({ROOT_RUN: failed_doc})), \
                patch.object(d, 'exclusive_file_lock', side_effect=tracking_exclusive_file_lock), \
                patch.object(sj.subprocess, 'run', side_effect=coordinated_run):
            t_jump = threading.Thread(target=run_jump)
            t_cont = threading.Thread(target=run_continue)
            t_jump.start()
            try:
                self.assertTrue(in_jump_validate.wait(timeout=10))
                t_cont.start()
                # Deterministically wait until continue-review passes pre-check and enters the shared lock.
                self.assertTrue(cont_at_lock.wait(timeout=10))
                self.assertTrue(t_cont.is_alive())
                self.assertFalse(cont_acquired_while_jump_held.is_set())
            finally:
                release_jump.set()
                t_jump.join(timeout=10)
                if t_cont.ident is not None:
                    t_cont.join(timeout=10)

        self.assertFalse(cont_acquired_while_jump_held.is_set())
        self.assertEqual(lock_state['calls'], 2)
        self.assertNotIn('jump', errors)
        self.assertIn('continue', errors)
        self.assertRegex(str(errors['continue']), 'already has a stage jump')
        self.assertTrue((self.gitdir / lr.CHILD_RUN_LOCK_NAME).exists())
        self.assertTrue((self.gitdir / sj.JUMP_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())
        self.assertFalse((self.gitdir / rc_cont.CONT_DIR_NAME / 'by-parent' / f'{ROOT_RUN}.json').exists())

    def test_skipped_entry_validation_consistent_in_driver(self):
        self._setup_partitioned_run(u1_commits=True, u1_review_round=False)
        env = dict(os.environ, ARTIFACTS_DIR=str(self.parent_artifacts),
                   INPUTS_REV=self.approved_rev, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(self.parent_home))
        with patch.dict(os.environ, env):
            d.store('skipped', {'U1': {'status': sj.SKIPPED_STATUS, 'jump_commit': 'a' * 40}})
            with self.assertRaisesRegex(ValueError, 'invalid skipped_by_human entry'):
                d.resolved_modules()


if __name__ == '__main__':
    unittest.main()
