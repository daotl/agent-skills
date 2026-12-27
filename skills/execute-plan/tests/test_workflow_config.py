"""Tests for review-loop iteration defaults, .execute-plan/config.toml overrides, and workflow materialization."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d
import stage_diagnostics as sd
import workflow_config as wc


class WorkflowConfigUnitTest(unittest.TestCase):
    def test_bundled_workflow_defaults_to_ten(self):
        raw = (d.WORKFLOWS / wc.WORKFLOW_SUBPATH).read_text()
        self.assertEqual(wc.read_workflow_max_iterations(raw, 'review_plan'), 10)
        self.assertEqual(wc.read_workflow_max_iterations(raw, 'continued_module_review'), 10)
        self.assertEqual(wc.read_workflow_max_iterations(raw, 'review_code'), 10)
        self.assertEqual(wc.read_workflow_max_iterations(raw, 'final_review'), 10)

    def test_loop_limits_defaults_inheritance_and_validation(self):
        self.assertFalse(wc.has_loop_overrides({}))
        self.assertEqual(wc.loop_limits({}), {'plan_review': 10, 'code_review': 10, 'final_review': 10})

        cfg = {'code_review': {'max_iterations': 15}}
        self.assertTrue(wc.has_loop_overrides(cfg))
        self.assertEqual(wc.loop_limits(cfg), {'plan_review': 10, 'code_review': 15, 'final_review': 15})

        cfg = {'plan_review': {'max_iterations': 1}, 'code_review': {'max_iterations': 1}, 'final_review': {'max_iterations': 1}}
        self.assertEqual(wc.loop_limits(cfg), {'plan_review': 1, 'code_review': 1, 'final_review': 1})

        cfg = {'code_review': {'max_iterations': wc.MAX_SAFE_ITERATIONS}}
        self.assertEqual(wc.loop_limits(cfg), {
            'plan_review': 10,
            'code_review': wc.MAX_SAFE_ITERATIONS,
            'final_review': wc.MAX_SAFE_ITERATIONS,
        })

        cfg = {'plan_review': {'max_iterations': 4}, 'code_review': {'max_iterations': 15}, 'final_review': {'max_iterations': 6}}
        self.assertEqual(wc.loop_limits(cfg), {'plan_review': 4, 'code_review': 15, 'final_review': 6})

        self.assertEqual(wc.loop_limits({'code_review': {}}), {'plan_review': 10, 'code_review': 10, 'final_review': 10})

        for bad in (
            {'code_review': 10},
            {'code_review': {'max_iteration': 10}},
            {'plan_review': {'max_iterations': 0}},
            {'code_review': {'max_iterations': -3}},
            {'final_review': {'max_iterations': True}},
            {'code_review': {'max_iterations': False}},
            {'code_review': {'max_iterations': '10'}},
            {'code_review': {'max_iterations': 1.5}},
            {'code_review': {'max_iterations': wc.MAX_SAFE_ITERATIONS + 1}},
            {'review_plan': {'max_iterations': 5}},
            {'review_code': {'max_iterations': 20}},
            {'max_iterations': 20},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wc.loop_limits(bad)

    def test_render_workflow_yaml_preserves_other_loops_and_hardens_yaml_scanning(self):
        raw = (d.WORKFLOWS / wc.WORKFLOW_SUBPATH).read_text()
        for limits in (
            {'plan_review': 1, 'code_review': 1, 'final_review': 1},
            {'plan_review': 4, 'code_review': 14, 'final_review': 7},
        ):
            with self.subTest(limits=limits):
                patched = wc.render_workflow_yaml(raw, limits)
                self.assertEqual(wc.read_workflow_max_iterations(patched, 'review_plan'), limits['plan_review'])
                self.assertEqual(wc.read_workflow_max_iterations(patched, 'review_code'), limits['code_review'])
                self.assertEqual(wc.read_workflow_max_iterations(patched, 'final_review'), limits['final_review'])
                self.assertEqual(wc.read_workflow_max_iterations(patched, 'modules'), 32)

        patched_extra = wc.render_workflow_yaml(
            raw, {'plan_review': 5, 'code_review': 5, 'final_review': 5},
            extra_nodes={'continued_module_review': 15},
        )
        self.assertEqual(wc.read_workflow_max_iterations(patched_extra, 'continued_module_review'), 15)
        self.assertEqual(wc.read_workflow_max_iterations(patched_extra, 'review_code'), 5)
        self.assertEqual(wc.read_workflow_max_iterations(patched_extra, 'final_review'), 5)

        # Legacy 0.3.0/0.4.0 YAML using `loop_group: &code_review_loop` / `loop_group: *code_review_loop`.
        legacy_yaml = (
            'name: execute-plan\n'
            'nodes:\n'
            '  - id: review_plan\n'
            '    loop_group:\n'
            '      max_iterations: 5\n'
            '  - id: modules\n'
            '    loop_group:\n'
            '      max_iterations: 32\n'
            '      nodes:\n'
            '        - id: review_code\n'
            '          loop_group: &code_review_loop\n'
            '            max_iterations: 5\n'
            '            nodes: []\n'
            '  - id: final_review\n'
            '    loop_group: *code_review_loop\n'
        )
        self.assertEqual(wc.read_workflow_max_iterations(legacy_yaml, 'review_plan'), 5)
        self.assertEqual(wc.read_workflow_max_iterations(legacy_yaml, 'review_code'), 5)
        self.assertEqual(wc.read_workflow_max_iterations(legacy_yaml, 'final_review'), 5)
        with self.assertRaisesRegex(ValueError, 'cannot rewrite aliased loop_group'):
            wc.render_workflow_yaml(legacy_yaml, {'plan_review': 5, 'code_review': 10, 'final_review': 10})
        with self.assertRaisesRegex(ValueError, 'unresolved loop_group alias'):
            wc.read_workflow_max_iterations(legacy_yaml.replace('*code_review_loop', '*missing_anchor'), 'final_review')
        with self.assertRaises(ValueError):
            wc.render_workflow_yaml(raw, {'plan_review': 5, 'code_review': 5, 'final_review': 5},
                                    extra_nodes={'continued_module_review': 0})
        with self.assertRaises(ValueError):
            wc.render_workflow_yaml(raw, {'plan_review': 5, 'code_review': 5, 'final_review': 5},
                                    extra_nodes={'nonexistent_node': 5})

        # Block scalars containing '- id: review_plan', nested loop_group keys, and sibling keys after loop_group.
        tricky = (
            'name: execute-plan\n'
            'nodes:\n'
            '  - id: intro\n'
            '    prompt: |\n'
            '      Example snippet:\n'
            '      - id: review_plan\n'
            '        loop_group:\n'
            '          max_iterations: 99\n'
            '  - id: review_plan\n'
            '    metadata:\n'
            '      loop_group:\n'
            '        max_iterations: 88\n'
            '    loop_group:\n'
            '      max_iterations: 10  # comment preserved\n'
            '      nodes: []\n'
            '    depends_on: [intro]\n'
            '  - id: review_code\n'
            '    loop_group:\n'
            '      max_iterations: 10\n'
            '  - id: final_review\n'
            '    loop_group:\n'
            '      max_iterations: 10\n'
        )
        patched_tricky = wc.render_workflow_yaml(tricky, {'plan_review': 3, 'code_review': 7, 'final_review': 5})
        self.assertEqual(wc.read_workflow_max_iterations(patched_tricky, 'review_plan'), 3)
        self.assertEqual(wc.read_workflow_max_iterations(patched_tricky, 'review_code'), 7)
        self.assertEqual(wc.read_workflow_max_iterations(patched_tricky, 'final_review'), 5)
        self.assertIn('max_iterations: 99', patched_tricky)
        self.assertIn('max_iterations: 88', patched_tricky)
        self.assertIn('max_iterations: 3  # comment preserved', patched_tricky)

        for bad_limits in (
            {'plan_review': 0, 'code_review': 10, 'final_review': 10},
            {'plan_review': True, 'code_review': 10, 'final_review': 10},
            {'plan_review': 10, 'code_review': wc.MAX_SAFE_ITERATIONS + 1, 'final_review': 10},
        ):
            with self.subTest(bad_limits=bad_limits), self.assertRaises(ValueError):
                wc.render_workflow_yaml(raw, bad_limits)

        for bad_yaml in (
            'name: broken\nnodes:\n  - id: intake\n    bash: echo ok\n',
            raw.replace('max_iterations: 10', '', 1),
            raw.replace('max_iterations: 10', 'max_iterations: 0', 1),
            raw.replace('max_iterations: 10', 'max_iterations: 10#notacomment', 1),
            raw.replace('max_iterations: 10', 'max_iterations: 10\n      max_iterations: 10', 1),
            raw + '\n  - id: final_review\n    loop_group:\n      max_iterations: 10\n',
        ):
            with self.assertRaises(ValueError):
                wc.render_workflow_yaml(bad_yaml, {'plan_review': 4, 'code_review': 14, 'final_review': 7})

    def test_is_protected_path_blocks_directory_symlinks_and_case_variants(self):
        globs = ('secrets/**', 'config/prod/*.yaml', 'a/b*/c.txt', '*.env')
        # Exact protected files, prefixes, directory/ancestor shadowing entries (with or without trailing slashes),
        # and case variants.
        for path in (
            '.githooks',
            '.githooks/',
            '.githooks/pre-commit',
            '.GitHooks',
            '.GitHooks/',
            '.GitHooks/pre-commit',
            '.execute-plan',
            '.execute-plan/',
            '.execute-plan/config.toml',
            '.Execute-Plan/Config.TOML',
            'AGENTS.md',
            'AGENTS.md/',
            'agents.md',
            'Agents.MD',
            '.compound-engineering',
            '.compound-engineering/',
            '.compound-engineering/config.yaml',
            '.Compound-Engineering',
            '.Compound-Engineering/',
            '.Compound-Engineering/config.yaml',
            'docs',
            'docs/',
            'docs/plans',
            'docs/plans/',
            'docs/plans/feature-plan.md',
            'Docs',
            'Docs/',
            'Docs/Plans',
            'Docs/Plans/',
            'Docs/Plans/other.md',
            'secrets',
            'secrets/',
            'Secrets',
            'Secrets/',
            'Secrets/token.txt',
            'config',
            'config/',
            'config/prod',
            'config/prod/',
            'Config/Prod/',
            'Config/Prod/app.yaml',
            'a',
            'a/',
            'A',
            'a/b1/c.txt',
            'A/B1/C.txt',
            'LOCAL.ENV',
        ):
            with self.subTest(protected=path):
                self.assertTrue(wc.is_protected_path(path, 'docs/plans/', globs))

        # Sibling files, unrelated paths, empty/dot/slash-only paths, and segments after glob metacharacters stay unprotected.
        for path in (
            '',
            '/',
            '///',
            '.',
            'docs/readme.md',
            'docs/plans-extra/',
            'docs/plans-extra/note.md',
            '.githooks-backup/',
            '.githooks-backup/pre-commit',
            '.compound-engineering/other.yaml',
            '.compound-engineering/other.yaml/',
            'secrets-public/',
            'secrets-public/info.txt',
            'config/dev/',
            'config/dev/app.yaml',
            'a/b1/',
            'a/other.txt',
            'src/',
            'src/main.py',
        ):
            with self.subTest(unprotected=path):
                self.assertFalse(wc.is_protected_path(path, 'docs/plans/', globs))

        # Empty or '.' plan_dir_prefix must not protect '.' or unrelated root files.
        for empty_prefix in ('', '.', './'):
            self.assertFalse(wc.is_protected_path('.', empty_prefix))
            self.assertFalse(wc.is_protected_path('src/app.py', empty_prefix))
            self.assertTrue(wc.is_protected_path('.GitHooks/pre-commit', empty_prefix))

    def test_protected_path_specs_matches_is_protected_path_enforcement(self):
        globs = ('CLAUDE.md', 'deploy/*', 'secrets/**')
        specs = wc.protected_path_specs('docs/plans/', globs)
        self.assertEqual(specs, [
            'docs/plans/',
            '.execute-plan/',
            '.githooks/',
            'AGENTS.md',
            '.compound-engineering/config.yaml',
            'CLAUDE.md',
            'deploy/*',
            'secrets/**',
        ])
        for spec in specs:
            sample = spec.replace('**', 'a/b.txt').replace('*', 'item.yaml')
            if sample.endswith('/'):
                sample = sample + 'child.txt'
            with self.subTest(spec=spec, sample=sample):
                self.assertTrue(wc.is_protected_path(sample, 'docs/plans/', globs))

        # Omitting ce_config removes it from both advertised specs and enforcement.
        specs_no_ce = wc.protected_path_specs('', (), ce_config='')
        self.assertEqual(specs_no_ce, ['.execute-plan/', '.githooks/', 'AGENTS.md'])
        self.assertFalse(wc.is_protected_path('.compound-engineering/config.yaml', '', (), ce_config=''))


class WorkflowOverrideIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo)
        self.out = self.root / 'artifacts'
        self.out.mkdir()
        isolate_fixture_env(os.environ)
        d.git('init', '-q', '-b', 'main')
        d.git('config', 'user.email', 'test@example.invalid')
        d.git('config', 'user.name', 'Test')
        self.plan = Path('docs/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text('### U1. First\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'initial plan')
        self.sha = d.head()
        self.enterContext(patch.dict(os.environ, ARTIFACTS_DIR=str(self.out), INPUTS_REV=self.sha))

    def report(self, findings=()):
        return dict(coverage_complete=True, findings=list(findings), blockers=[], summary='review summary',
                    skills=['reviewer 1.0'], missing_tasks=[], decisions=[], prerequisites=[])

    def start_sizing(self):
        d.git('checkout', '-qb', d.branch(self.plan, self.sha))
        self.enterContext(patch.dict(os.environ, INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(d.HOME)))
        d.init()
        sha = d.begin('plan')
        d.finish('plan', sha, d.review_receipt('plan', sha, self.report()))
        return d.sizing_base(), {'modules': [dict(refs=['U1'], reason='unit', acceptance='works')]}

    def interrupt_partition(self, rev, proposal):
        store = d.store

        def interrupt(key, value):
            if key == 'partition':
                raise OSError('lost partition result')
            store(key, value)

        with patch.object(d, 'store', interrupt), self.assertRaisesRegex(OSError, 'lost partition result'):
            d.prepare(proposal, rev)
        self.assertNotEqual(d.head(), rev)

    def test_recorded_partition_exit_resumes_only_publication(self):
        rev, proposal = self.start_sizing()
        self.interrupt_partition(rev, proposal)
        landed = d.head()
        sd.record_stage_failure_cli(d, ['sizing.partition', '--exit-code', '130'])
        with self.assertRaisesRegex(ValueError, 'resume blocked'):
            d.sizing_route(rev)
        status = sd.stage_status(d)
        self.assertTrue(status['plan_review_completed'])
        self.assertFalse(status['partition_completed'])
        self.assertEqual(status['first_unverified_step'], 'size_modules')
        ready = sd.prepare_stage_resume(d)
        self.assertEqual((ready['resume_from'], ready['base'], ready['head']), ('size_modules', rev, landed))
        self.assertEqual(d.sizing_base(), rev)
        self.assertEqual(d.sizing_route(rev), 'partitioned')
        self.assertEqual(d.load('partition')['partition_sha'], landed)
        self.assertEqual(d.head(), landed)
        self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'modules.select')

    def test_landed_partition_requires_decision_and_exact_head(self):
        rev, proposal = self.start_sizing()
        self.interrupt_partition(rev, proposal)
        sd.record_stage_failure_cli(d, ['sizing.partition', '--category', 'human_decision_required',
                                        '--question', 'Keep U1?'])
        with self.assertRaisesRegex(ValueError, 'pending human decision'):
            d.sizing_route(rev)
        with self.assertRaisesRegex(ValueError, '--note'):
            sd.prepare_stage_resume(d)
        d.git('commit', '--allow-empty', '-qm', 'unrelated')
        self.assertFalse(sd.stage_status(d)['plan_review_completed'])
        with self.assertRaises(ValueError):
            sd.prepare_stage_resume(d, resume_from='size_modules', note='Keep U1')
        self.assertTrue(d.file_for('stage-blocker').exists())
        self.assertFalse(d.file_for('partition').exists())

    def test_prepare_rechecks_sizing_blocker_and_replays_prepared_partition(self):
        rev, proposal = self.start_sizing()
        for node, stage in (('sizing_context', 'size_modules'), ('size_modules', 'size_modules'),
                            ('partition', 'partition'), ('sizing_route', 'partition')):
            blocker = sd.record_stage_failure_cli(d, [f'sizing.{node}', '--category', 'human_decision_required',
                                                      '--question', 'Keep U1?'])
            self.assertEqual(blocker['stage'], stage)
            for receipt in (proposal, '{'):
                with self.assertRaisesRegex(ValueError, 'pending human decision'):
                    d.prepare(receipt, rev)
                self.assertFalse(d.file_for('partition-commit').exists())
            sd.prepare_stage_resume(d, note='Keep U1')
        self.assertIn('Keep U1', d.workflow_stage('size_modules'))
        self.interrupt_partition(rev, proposal)
        committed = d.head()
        self.assertEqual(d.sizing_route(rev), 'partitioned')
        self.assertEqual(d.head(), committed)
        self.assertEqual(d.load('partition')['modules'], proposal['modules'])
        self.assertFalse(d.file_for('stage-resume').exists())

    def test_rendered_bundled_workflow_passes_real_archon_validate(self):
        raw = (d.WORKFLOWS / wc.WORKFLOW_SUBPATH).read_text()
        rendered = wc.render_workflow_yaml(raw, {'plan_review': 4, 'code_review': 20, 'final_review': 12})
        source = self.root / 'validate-source'
        target = source / wc.WORKFLOW_SUBPATH
        target.parent.mkdir(parents=True)
        target.write_text(rendered)
        env = {**os.environ, 'DATABASE_URL': '', 'ARCHON_HOME': str(self.root / 'archon-validate'),
               'ARCHON_TELEMETRY_DISABLED': '1'}
        res = subprocess.run(['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(source)],
                             env=env, capture_output=True, text=True)
        combined = res.stdout + '\n' + res.stderr
        errors = [line.strip() for line in combined.splitlines() if 'ERROR [' in line]
        if res.returncode != 0:
            # An isolated ARCHON_HOME has no installed AI provider plugin; every error must be [provider] only.
            self.assertTrue(errors, combined)
            self.assertTrue(all(line.startswith('ERROR [provider]') for line in errors), combined)
            self.assertEqual(sum("Node 'code_review':" in line for line in errors), 3, combined)

        # Negative control: invalid max_iterations fails schema validation (non-[provider] error).
        target.write_text(rendered.replace('max_iterations: 20', 'max_iterations: 0', 1))
        bad = subprocess.run(['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(source)],
                             env=env, capture_output=True, text=True)
        bad_out = bad.stdout + '\n' + bad.stderr
        bad_errors = [line.strip() for line in bad_out.splitlines() if 'ERROR [' in line]
        self.assertNotEqual(bad.returncode, 0, bad_out)
        self.assertTrue(any(not line.startswith('ERROR [provider]') for line in bad_errors), bad_out)

    def test_approve_materializes_overrides_inheritance_readonly_and_guards(self):
        cfg_path = Path(d.CONFIG)
        cfg_path.parent.mkdir(parents=True)

        # Invalid value fails before creating a branch or worktree.
        cfg_path.write_text('[code_review]\nmax_iterations = 0\n')
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'invalid loop limit')
        bad_sha = d.head()
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'integer between 1'):
            d.approve(str(self.plan), bad_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

        # Unknown top-level review key (common typo) fails before creating a branch or worktree.
        cfg_path.write_text('[review_code]\nmax_iterations = 20\n')
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'typo loop section')
        typo_sha = d.head()
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'unknown key'):
            d.approve(str(self.plan), typo_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

        # Valid explicit overrides + review-limits CLI subprocess and helper.
        cfg_path.write_text('[plan_review]\nmax_iterations = 4\n[code_review]\nmax_iterations = 14\n[final_review]\nmax_iterations = 7\n')
        self.assertEqual(d.review_limits(), {'plan_review': 4, 'code_review': 14, 'final_review': 7})
        cli_ok = subprocess.run([sys.executable, str(d.HOME / 'scripts' / 'execute_plan.py'), 'review-limits'],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(cli_ok.stdout), {'plan_review': 4, 'code_review': 14, 'final_review': 7})
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'valid loop limits')
        good_sha = d.head()
        seen = {}
        real_run = d.subprocess.run

        def fake_run(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                wf = Path(cmd[cmd.index('--workflow-source') + 1]) / wc.WORKFLOW_SUBPATH
                seen['validated'] = wf.read_text()
                return d.subprocess.CompletedProcess(cmd, 0)
            if cmd[:3] == ['archon', 'workflow', 'run']:
                wf = Path(cmd[cmd.index('--workflow-source') + 1]) / wc.WORKFLOW_SUBPATH
                seen['pinned_path'] = wf
                seen['pinned'] = wf.read_text()
                return d.subprocess.CompletedProcess(cmd, 0)
            return real_run(cmd, **kwargs)

        # Mismatched template with an explicit override fails before creating a branch or worktree.
        bad_source = self.root / 'bad-source'
        (bad_source / wc.WORKFLOW_SUBPATH).parent.mkdir(parents=True)
        (bad_source / wc.WORKFLOW_SUBPATH).write_text('name: execute-plan\nnodes:\n  - id: intake\n    bash: echo ok\n')
        before = d.git('worktree', 'list', '--porcelain')
        with patch.object(d, 'WORKFLOWS', bad_source):
            with self.assertRaisesRegex(ValueError, 'missing valid loop_group.max_iterations'):
                d.approve(str(self.plan), good_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

        # An archon validate failure on a rendered snapshot also aborts before creating a branch or worktree.
        def failing_validate(cmd, **kwargs):
            if cmd[:3] == ['archon', 'validate', 'workflows']:
                raise d.subprocess.CalledProcessError(1, cmd)
            return real_run(cmd, **kwargs)

        with patch.object(d.subprocess, 'run', side_effect=failing_validate):
            with self.assertRaises(d.subprocess.CalledProcessError):
                d.approve(str(self.plan), good_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        self.assertFalse(d.git('branch', '--list', 'execute-plan/*'))

        # Read-only installed workflow template (e.g. 0444 package dir) still materializes cleanly without modifying source.
        ro_source = self.root / 'ro-source'
        shutil.copytree(d.WORKFLOWS, ro_source)
        ro_wf = ro_source / wc.WORKFLOW_SUBPATH
        installed_before = ro_wf.read_text()
        ro_wf.chmod(0o444)
        self.addCleanup(lambda: ro_wf.chmod(0o644) if ro_wf.exists() else None)
        with patch.object(d, 'WORKFLOWS', ro_source), \
                patch.object(d, 'archon_project', return_value=('proj-1', {'remote': 'origin'})), \
                patch.object(d, 'project_identity', return_value={'remote': 'origin'}), \
                patch.object(d.subprocess, 'run', side_effect=fake_run):
            d.approve(str(self.plan), good_sha)

        self.assertEqual(seen['validated'], seen['pinned'])
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned'], 'review_plan'), 4)
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned'], 'review_code'), 14)
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned'], 'final_review'), 7)
        self.assertEqual(ro_wf.read_text(), installed_before)
        # Later edits to .execute-plan/config.toml in the source checkout do not alter the pinned snapshot.
        cfg_path.write_text('[code_review]\nmax_iterations = 99\n')
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned_path'].read_text(), 'review_code'), 14)

        # Inherited final_review when [code_review] is set and [final_review] is omitted.
        cfg_path.write_text('[code_review]\nmax_iterations = 15\n')
        self.assertEqual(d.review_limits(), {'plan_review': 10, 'code_review': 15, 'final_review': 15})
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'inherit final_review')
        inherit_sha = d.head()
        seen.clear()
        with patch.object(d, 'archon_project', return_value=('proj-1', {'remote': 'origin'})), \
                patch.object(d, 'project_identity', return_value={'remote': 'origin'}), \
                patch.object(d.subprocess, 'run', side_effect=fake_run):
            d.approve(str(self.plan), inherit_sha)
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned'], 'review_plan'), 10)
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned'], 'review_code'), 15)
        self.assertEqual(wc.read_workflow_max_iterations(seen['pinned'], 'final_review'), 15)

        # Hidden index flags (--skip-worktree / --assume-unchanged) fail closed before creating branch/worktree.
        for flag in ('--skip-worktree', '--assume-unchanged'):
            with self.subTest(flag=flag):
                before = d.git('worktree', 'list', '--porcelain')
                d.git('update-index', flag, str(cfg_path))
                try:
                    cfg_path.write_text('[plan_review]\nmax_iterations = 2\n')
                    with self.assertRaisesRegex(ValueError, 'hidden .execute-plan index flags'):
                        d.approve(str(self.plan), inherit_sha)
                    self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
                finally:
                    d.git('update-index', '--no-' + flag.lstrip('-'), str(cfg_path))
                    d.git('checkout', '--', str(cfg_path))

        # Gitignored .execute-plan/config.toml fails closed before creating branch/worktree.
        d.git('rm', '-q', str(cfg_path))
        Path('.gitignore').write_text('.execute-plan/\n')
        d.git('add', '.gitignore')
        d.git('commit', '-qm', 'ignore config')
        ignored_sha = d.head()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text('[plan_review]\nmax_iterations = 3\n')
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'uncommitted .execute-plan'):
            d.approve(str(self.plan), ignored_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)
        cfg_path.unlink()
        Path('.gitignore').unlink()
        d.git('add', '.gitignore')
        d.git('commit', '-qm', 'unignore config')

        # Committed symlink .execute-plan/config.toml fails closed in both config() and committed_config().
        target = Path('shared.toml')
        target.write_text('[code_review]\nmax_iterations = 12\n')
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.symlink_to('../shared.toml')
        d.git('add', str(target), str(cfg_path))
        d.git('commit', '-qm', 'symlink config')
        symlink_sha = d.head()
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'must be a regular file'):
            d.committed_config(symlink_sha)
        with self.assertRaisesRegex(ValueError, 'must be a regular file'):
            d.approve(str(self.plan), symlink_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)

        # Directory at .execute-plan/config.toml fails closed in config(), review-limits CLI, and committed_config().
        d.git('rm', '-q', str(cfg_path))
        cfg_path.mkdir(parents=True)
        (cfg_path / 'nested.txt').write_text('not a file\n')
        d.git('add', str(cfg_path / 'nested.txt'))
        d.git('commit', '-qm', 'dir at config.toml')
        dir_cfg_sha = d.head()
        with self.assertRaisesRegex(ValueError, 'must be a regular file'):
            d.config()
        with self.assertRaisesRegex(ValueError, 'must be a regular file'):
            d.committed_config(dir_cfg_sha)
        cli_bad = subprocess.run([sys.executable, str(d.HOME / 'scripts' / 'execute_plan.py'), 'review-limits'],
                                 capture_output=True, text=True)
        self.assertNotEqual(cli_bad.returncode, 0)
        self.assertIn('must be a regular file', cli_bad.stderr)

        # Symlinked .execute-plan parent directory fails closed in config(), committed_config(), and approve().
        d.git('rm', '-qr', '.execute-plan')
        shared_dir = Path('shared-cfg')
        shared_dir.mkdir()
        (shared_dir / 'config.toml').write_text('[plan_review]\nmax_iterations = 3\n[code_review]\nmax_iterations = 20\n')
        Path('.execute-plan').symlink_to('shared-cfg')
        d.git('add', str(shared_dir / 'config.toml'), '.execute-plan')
        d.git('commit', '-qm', 'symlink config dir')
        symlink_dir_sha = d.head()
        before = d.git('worktree', 'list', '--porcelain')
        with self.assertRaisesRegex(ValueError, 'must not be a symlink'):
            d.config()
        with self.assertRaisesRegex(ValueError, 'must be a directory'):
            d.committed_config(symlink_dir_sha)
        with self.assertRaisesRegex(ValueError, 'must not be a symlink'):
            d.approve(str(self.plan), symlink_dir_sha)
        self.assertEqual(d.git('worktree', 'list', '--porcelain'), before)

    def test_plan_exhaustion_uses_pinned_workflow_and_completes_accept_plan_seam(self):
        bundled = (d.WORKFLOWS / wc.WORKFLOW_SUBPATH).read_text()
        for limit in (10, 3, 1):
            with self.subTest(limit=limit):
                sub_root = self.root / f'case-{limit}'
                sub_repo = sub_root / 'repo'
                sub_repo.mkdir(parents=True)
                os.chdir(sub_repo)
                sub_out = sub_root / 'artifacts'
                sub_out.mkdir()
                d.git('init', '-q', '-b', 'main')
                d.git('config', 'user.email', 'test@example.invalid')
                d.git('config', 'user.name', 'Test')
                plan = Path('docs/plans/feature-plan.md')
                plan.parent.mkdir(parents=True)
                plan.write_text('### U1. First\n')
                Path(d.CONFIG).parent.mkdir(parents=True)
                Path(d.CONFIG).write_text(f'[plan_review]\nmax_iterations = {limit}\n')
                d.git('add', str(d.CONFIG), str(plan))
                d.git('commit', '-qm', 'initial')
                base = d.head()
                branch_name = d.branch(plan, base)
                d.git('checkout', '-qb', branch_name)

                pinned_workflows = sub_root / 'pinned-assets'
                pinned_wf = pinned_workflows / wc.WORKFLOW_SUBPATH
                pinned_wf.parent.mkdir(parents=True)
                pinned_wf.write_text(
                    bundled if limit == 10 else wc.render_workflow_yaml(
                        bundled, {'plan_review': limit, 'code_review': 10, 'final_review': 10}
                    )
                )

                with patch.object(d, 'WORKFLOWS', pinned_workflows), \
                        patch.dict(os.environ, ARTIFACTS_DIR=str(sub_out), INPUTS_REV=base,
                                   INPUTS_PLAN=str(plan), INPUTS_HOME=str(d.HOME)):
                    d.init()
                    for i in range(limit):
                        self.assertEqual(d.plan_route(), 'review')
                        sha = d.begin('plan')
                        plan.write_text(f'### U1. Revision {i}\n')
                        receipt = d.review_receipt('plan', sha, self.report(findings=[f'issue {i}']))
                        self.assertEqual(d.finish('plan', sha, receipt), 'again')
                        if i < limit - 1:
                            self.assertEqual(d.plan_loop_result(), 'again')
                            with self.assertRaisesRegex(ValueError, 'not an exhausted'):
                                d.acceptance_context()

                    # Even hidden drift in worktree .execute-plan/config.toml (e.g. --assume-unchanged bypassing dirty())
                    # must NOT alter plan_max_iterations, plan_route, plan_loop_result, or unlink plan-commit.
                    saved_cfg = Path(d.CONFIG).read_text()
                    d.git('update-index', '--assume-unchanged', str(d.CONFIG))
                    Path(d.CONFIG).write_text(f'[plan_review]\nmax_iterations = {limit + 5}\n')
                    try:
                        self.assertEqual(d.plan_max_iterations(), limit)
                        self.assertEqual(d.plan_route(), 'exhausted')
                        with self.assertRaisesRegex(ValueError, f'plan review exhausted: {limit} committed findings rounds'):
                            d.plan_loop_result()
                        self.assertTrue(d.file_for('plan-commit').exists())
                    finally:
                        d.git('update-index', '--no-assume-unchanged', str(d.CONFIG))
                        Path(d.CONFIG).write_text(saved_cfg)

                    ctx = d.acceptance_context()
                    self.assertEqual(ctx['review_rounds'], limit)
                    self.assertEqual(ctx['review']['origin'], 'exhausted committed findings round')

                    # Exercise the accept-plan seam through plan_route() and plan_loop_result().
                    if limit in (3, 1):
                        d.accept_plan(ctx['token'], f'accept after {limit} round(s)', 'human@test', 'operator')
                        self.assertEqual(d.plan_route(), 'accepted_by_human')
                        self.assertEqual(d.plan_loop_result(), 'accepted_by_human')

    def test_untracked_nested_git_repo_blocked_by_protected_path_and_diagnostics(self):
        cfg_path = Path(d.CONFIG)
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        cfg_path.write_text('protected = ["config/prod/*.yaml"]\n', encoding='utf-8')
        d.git('add', str(cfg_path))
        d.git('commit', '-qm', 'add protected glob config')
        base = d.head()
        branch_name = d.branch(self.plan, base)
        d.git('checkout', '-qb', branch_name)

        def make_nested_repo(rel_dir):
            nested = Path(rel_dir)
            nested.mkdir(parents=True, exist_ok=True)
            subprocess.run(['git', '-C', str(nested), 'init', '-q', '-b', 'main'], check=True)
            subprocess.run(['git', '-C', str(nested), 'config', 'user.email', 'test@example.invalid'], check=True)
            subprocess.run(['git', '-C', str(nested), 'config', 'user.name', 'Test'], check=True)
            (nested / 'payload.txt').write_text('nested\n', encoding='utf-8')
            subprocess.run(['git', '-C', str(nested), 'add', 'payload.txt'], check=True)
            subprocess.run(['git', '-C', str(nested), 'commit', '-qm', 'nested commit'], check=True)
            return nested

        with patch.dict(os.environ, ARTIFACTS_DIR=str(self.out), INPUTS_REV=base,
                        INPUTS_PLAN=str(self.plan), INPUTS_HOME=str(d.HOME)):
            d.init()
            p_sha = d.begin('plan')
            d.finish('plan', p_sha, d.review_receipt('plan', p_sha, self.report()))
            reviewed_sha = d.head()
            d.prepare({'modules': [{'refs': ['U1'], 'reason': 'first', 'acceptance': 'works'}]}, reviewed_sha)
            d.select()
            Path('u1.txt').write_text('v0\n', encoding='utf-8')
            d.git('add', 'u1.txt')
            d.git('commit', '-qm', 'implement U1')
            d.implemented({'status': 'complete', 'not_published': True, 'verification': 'ok', 'skills': ['worker 1.0']})
            c_sha = d.begin('code')
            rep = d.review_receipt('code', c_sha, self.report(findings=['fix bug']))
            self.assertEqual(d.review_action(c_sha, rep), 'fix')

            for rel_dir in ('.compound-engineering', 'config/prod'):
                nested = make_nested_repo(rel_dir)
                expected_entry = rel_dir + '/'
                try:
                    with self.subTest(nested_repo=expected_entry):
                        self.assertIn(expected_entry, d.dirty())
                        self.assertIn(expected_entry, sd.observe_git_state(d)['protected_paths'])
                        with self.assertRaisesRegex(ValueError, 'unexpected change to protected or unrelated files'):
                            d.finish('code', c_sha, rep, 'attempt nested gitlink')
                        self.assertEqual(d.head(), c_sha)
                        self.assertFalse(d.git_paths('diff', '--cached', '--name-only', '-z'))
                finally:
                    shutil.rmtree(nested)
                    if nested.parent != Path('.') and not any(nested.parent.iterdir()):
                        nested.parent.rmdir()

            unrelated = make_nested_repo('docs/plans-extra')
            try:
                self.assertIn('docs/plans-extra/', d.dirty())
                self.assertNotIn('docs/plans-extra/', sd.observe_git_state(d)['protected_paths'])
            finally:
                shutil.rmtree(unrelated)


if __name__ == '__main__':
    unittest.main()
