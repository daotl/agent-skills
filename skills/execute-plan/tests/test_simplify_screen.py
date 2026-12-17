"""Admission decisions against real, isolated Git histories."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import simplify_screen as ss  # noqa: E402


class SimplifyScreenTest(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        isolate_fixture_env(os.environ)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp.name)
        self.git('init', '-q')
        self.git('config', 'user.name', 'Fixture')
        self.git('config', 'user.email', 'test@example.com')
        self.git('config', 'core.filemode', 'true')
        self.base = self.commit()

    def git(self, *args):
        return subprocess.check_output(['git', *args], text=True).strip()

    def commit(self, **files):
        for name, data in files.items():
            path = Path(name)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data if isinstance(data, bytes) else data.encode())
        self.git('add', '-A')
        self.git('commit', '-qm', 'fixture', '--allow-empty')
        return self.git('rev-parse', 'HEAD')

    def screen(self, through=None, conflicts=(), **options):
        config = dict(enabled=True, min_lines=10, size_cutoff=30, risk_paths=[])
        return ss.screen(self.base, self.git('rev-parse', 'HEAD'), through, conflicts, config | options)

    def test_threshold_counts_only_nonblank_payloads_including_replacements(self):
        self.base = self.commit(**{'main.zig': 'old\n'})
        self.commit(**{'main.zig': '+++ value\n' + 'line\n \t\n' * 7})
        result = self.screen()
        self.assertEqual((result['action'], result['total_code_lines']), ('skip', 9))
        self.assertEqual(self.screen(min_lines=9)['action'], 'run')
        self.commit(**{'other.py': 'no newline'})
        self.assertEqual(self.screen()['total_code_lines'], 10)
        self.assertEqual(self.screen()['action'], 'run')

    def test_tests_count_toward_admission_not_depth(self):
        self.commit(**{'tests/test_widget.py': 'x\n' * 50})
        result = self.screen(size_cutoff=100)
        self.assertEqual((result['action'], result['total_code_lines'], result['size_cutoff']),
                         ('run', 50, 100))

    def test_non_code_and_binary_assets(self):
        self.commit(**{'notes.md': 'text\n' * 30, 'settings.toml': 'a = 1', 'package-lock.json': '{}',
                       'yarn.lock': 'data', 'art.png': b'\0\x80'})
        result = self.screen(min_lines=0)
        self.assertEqual(result['action'], 'skip')
        self.assertEqual(len(result['non_code_files']), 5)
        self.commit(**{'widget.py': 'x\n' * 3})
        self.assertEqual(self.screen()['action'], 'skip')
        self.commit(**{'weird.py': b'x\x00y'})
        self.assertEqual(self.screen()['action'], 'run')

    def test_risk_paths_and_gate_lines_including_removed_operations(self):
        self.base = self.commit(**{'common.py': 'check_blocking_before_stage()\n'})
        self.commit(**{'common.py': 'ok()\n', 'src/auth.py': 'x', 'custom/x.py': 'a',
                       '.github/workflows/build.yml': 'run: true', 'neutral.py': 'verify_module_commit()',
                       'other.py': 'require_canonical_plan()'})
        result = self.screen(risk_paths=['custom/*'])
        self.assertEqual(result['action'], 'run')
        self.assertEqual(result['risk_matches'], result['code_files'])
        self.assertEqual(len(result['risk_matches']), 6)

    def test_flagged_conflict_and_config_risk_disable_tiny_skip(self):
        self.commit(**{'src/widget.py': 'x\n' * 4})
        self.assertEqual(self.screen(conflicts=[{'routing': 'proceeded-and-flagged'}])['action'], 'run')
        self.assertEqual(self.screen(risk_paths=['src/*.py'])['action'], 'run')
        self.assertEqual(self.screen()['action'], 'skip')

    def test_modes_shebang_and_deleted_scripts_use_both_endpoints(self):
        self.base = self.commit(**{'run.txt': 'x', 'script.md': '#!/bin/sh\n', 'plain': 'x'})
        Path('run.txt').chmod(0o755)
        Path('script.md').unlink()
        self.commit(**{'extra.txt': '#!/usr/bin/env python3\n'})
        result = self.screen()
        self.assertEqual(result['action'], 'run')
        self.assertEqual(result['code_files'], ['extra.txt', 'run.txt', 'script.md'])
        self.assertEqual(result['total_code_lines'], 2)
        self.base = result['impl_head']
        Path('run.txt').unlink()
        self.commit()
        self.assertEqual(self.screen()['code_files'], ['run.txt'])

    def test_special_modes_never_opened_as_blobs(self):
        Path('link.md').symlink_to('../outside')
        self.git('add', 'link.md')
        self.git('update-index', '--add', '--cacheinfo', f'160000,{self.base},sub.txt')
        self.git('commit', '-qm', 'special modes')
        with patch.object(subprocess, 'run', wraps=subprocess.run) as run:
            result = self.screen()
        self.assertEqual(result['action'], 'run')
        self.assertEqual(result['risk_matches'], ['link.md', 'sub.txt'])
        self.assertFalse(any('cat-file' in call.args[0] for call in run.call_args_list))

    def test_rename_literal_pathspec_and_unusual_characters(self):
        old = 'auth\t[1].py'
        new = ':(glob)*\n".py'
        self.base = self.commit(**{old: 'x\n'})
        Path(old).rename(new)
        self.commit()
        result = self.screen()
        self.assertEqual(result['code_files'], sorted([old, new]))
        self.assertEqual(result['total_code_lines'], 2)
        self.assertEqual(result['action'], 'run')

    def test_configured_risks_and_public_contracts(self):
        self.commit(**{'policy/release.yml': 'approved: true', 'openapi.yaml': 'version: 2'})
        result = self.screen(risk_paths=['policy/*'])
        self.assertEqual(result['action'], 'run')
        self.assertEqual(result['risk_matches'], ['openapi.yaml', 'policy/release.yml'])

    def test_file_replaced_by_directory_counts_each_path_once(self):
        self.base = self.commit(**{'lib': 'a\n'})
        Path('lib').unlink()
        self.commit(**{'lib/sub.py': 'b\n'})
        self.assertEqual(self.screen()['total_code_lines'], 2)

    def test_coverage_limits_range_and_precedence(self):
        middle = self.commit(**{'auth.py': 'x\n' * 15})
        head = self.commit(**{'simple.py': 'x\n'})
        self.assertEqual(self.screen(middle)['total_code_lines'], 1)
        self.assertEqual(self.screen(middle)['effective_base'], middle)
        self.assertEqual(self.screen(head)['reason'], 'already_simplified')
        self.assertEqual(self.screen(head, enabled=False)['reason'], 'disabled')
        self.assertEqual(ss.coverage_base(self.base, head, self.base), (self.base, None))

    def test_invalid_coverage_falls_back_without_widening_range(self):
        prior = self.base
        self.base = self.commit(**{'prior.py': 'x\n' * 40})
        head = self.commit(**{'main.py': 'x\n'})
        sibling = self.git('commit-tree', 'HEAD^{tree}', '-p', self.base, '-m', 'other')
        for invalid in ('HEAD', '--help', head[:10], 'a' * 40, self.git('rev-parse', 'HEAD:main.py'),
                        sibling, prior):
            with self.subTest(invalid=invalid):
                result = self.screen(invalid)
                self.assertEqual(result['effective_base'], self.base)
                self.assertTrue(result['fallback_note'])
                self.assertEqual(result['total_code_lines'], 1)

    def test_unreadable_endpoint_blocks_instead_of_skipping(self):
        self.base = 'a' * 40
        with self.assertRaises(ValueError):
            self.screen()


if __name__ == '__main__':
    unittest.main()
