"""External operator boundary. Metadata shapes are from real Archon 0.18 stopped runs."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from fixture_env import isolate_fixture_env
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import acceptance_cli as cli


RUN = 'db041082-c9e8-4891-ae19-1ab6a0cebf6f'


class ArchonTimeoutTest(unittest.TestCase):
    def test_round3_archon_lookup_is_bounded(self):
        with patch.object(subprocess, 'run', side_effect=subprocess.TimeoutExpired('archon', 30)) as run:
            with self.assertRaisesRegex(ValueError, 'timed out'):
                cli.archon('workflow', 'get', RUN)
        self.assertGreater(run.call_args.kwargs['timeout'], 0)


class AcceptanceCliTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        self.enterContext(patch.dict(os.environ, ARTIFACTS_DIR=str(self.root / 'wrong'), INPUTS_REV='bogus'))
        isolate_fixture_env(os.environ)
        self.repo = self.root / 'main'
        self.cwd = self.root / 'run'
        def git(*args):
            return subprocess.check_output(['git', *args], text=True).strip()
        git('init', '-q', str(self.repo))
        git('-C', str(self.repo), '-c', 'user.name=Fixture', '-c', 'user.email=t@t', 'commit', '-qm', 'fixture', '--allow-empty')
        git('-C', str(self.repo), 'worktree', 'add', '-qb', 'execute-plan/test', str(self.cwd))
        os.chdir(self.cwd)
        self.rev = git('rev-parse', 'HEAD')
        gitdir = Path(git('rev-parse', '--absolute-git-dir'))
        home = gitdir / 'execute-plan-runtime'
        scripts = home / 'scripts'
        scripts.mkdir(parents=True)
        self.workflow = home / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml'
        self.workflow.parent.mkdir(parents=True)
        self.workflow.write_text('name: execute-plan\nnodes:\n  - id: review_plan\n    loop_group:\n      max_iterations: 10\n')
        self.snapshot = scripts / 'snapshot.json'
        (scripts / 'acceptance_cli.py').write_text('''import json
from pathlib import Path
def resolve(run_id):
    expected, driver, artifacts, inputs, failure = json.loads(Path(__file__).with_name('snapshot.json').read_text())
    assert run_id == expected
    return Path(driver), Path(artifacts), inputs, failure
''')
        self.driver = scripts / 'execute_plan.py'
        self.driver.write_text('''import os
def acceptance_status(failure):
    return dict(artifacts=os.environ['ARTIFACTS_DIR'], rev=os.environ['INPUTS_REV'], cwd=os.getcwd(), failure=failure)
def accept_plan(*args, failure, revalidate):
    revalidate()
    return dict(args=args, failure=failure)
''')
        self.artifacts = self.root / 'output/artifacts/runs' / RUN
        self.artifacts.mkdir(parents=True)
        self.marker = self.artifacts / 'execute-plan-run.json'
        self.marker.write_text(json.dumps(dict(run_id=RUN, artifacts_dir=str(self.artifacts), workspace=str(self.cwd), git_dir=str(gitdir), plan='plan.md', rev=self.rev)))
        self.record = dict(run_id=RUN, status='failed', artifacts=dict(root=str(self.artifacts)), first_failed_node='review_plan.plan_review', nodes=[
            dict(state='failed', node_id='review_plan', failure_kind='child_failed'), dict(state='failed', node_id='review_plan.plan_review')])
        self.run = dict(id=RUN, completed_at='2026-06-01T01:02:03.000Z', codebase_id='p', working_path=str(self.cwd), workflow_name='execute-plan', status='failed', output_root=str(self.root / 'output'),
                        metadata=dict(inputs=dict(rev=self.rev, plan='plan.md', home=str(home)), workflow_source=dict(origin=str(home/'assets'))), terminal_record=self.record)
        self.project = dict(kind='repo', id='p', default_cwd=str(self.repo))
        def archon(*args):
            if args == ('project', 'list'):
                return {'projects': [self.project]}
            self.assertEqual(args, ('workflow', 'get', RUN, '--verbose'))
            return self.run
        self.enterContext(patch.object(cli, 'archon', archon))
        self.snapshot.write_text(json.dumps([RUN, *cli.resolve(RUN)], default=str))

    def test_pinned_010_preflight_conflict_has_recovery_instructions(self):
        node = 'review_plan.plan_receipt'
        self.record['first_failed_node'] = node
        recovery = self.artifacts / 'execute-plan-recovery.json'
        recovery.write_text('{"kind":"plan"}')
        reason = 'not_run external review cannot carry a failure_class'
        self.record['nodes'][1].update(node_id=node, error=f'{reason}; recovery: {recovery}; inspect the receipt')
        self.driver.write_text('''def version():
    return '0.10.0'
def acceptance_status(failure):
    raise ValueError('not_run external review cannot carry a failure_class')
def accept_plan(*args, **kwargs):
    raise AssertionError('never dispatch a decision to an unsupported runtime')
''')
        original = self.driver.read_bytes()
        for cmd, extra in [('acceptance-context', []), ('accept-plan', ['--context', 'stale', '--reason', 'accept'])]:
            with self.assertRaisesRegex(ValueError, r'unsupported.*0\.10\.0.*supply-review'):
                cli.dispatch(cmd, '--run', RUN, *extra)
        self.assertEqual(self.driver.read_bytes(), original)
        self.assertEqual(recovery.read_text(), '{"kind":"plan"}')
        node = 'review_plan.plan_sha'
        self.record['first_failed_node'] = node
        self.record['nodes'][1].update(node_id=node, error='blocked review: inspect recovery artifact and supply a fresh review')
        peer = dict(status='not_run', usable_receipt=False, failure_class='preflight_unavailable', failure_reason='offline')
        saved = json.dumps(dict(kind='plan', scope='plan', reason=reason, external_review=peer,
                                report=dict(coverage_complete=False, external_review=peer)))
        recovery.write_text(saved)
        for cmd, extra in [('acceptance-context', []), ('accept-plan', ['--context', 'stale', '--reason', 'accept'])]:
            with self.assertRaisesRegex(ValueError, r'unsupported.*0\.10\.0.*supply-review'):
                cli.dispatch(cmd, '--run', RUN, *extra)
        self.assertEqual(recovery.read_text(), saved)
        recovery.write_text(saved.replace(reason, 'other failure'))
        with self.assertRaisesRegex(ValueError, '^not_run external review'):
            cli.dispatch('acceptance-context', '--run', RUN)
        self.assertFalse((self.artifacts / 'execute-plan-acceptance.json').exists())

    def test_pinned_revalidation_rejects_changed_run_before_acceptance(self):
        original = json.loads(self.snapshot.read_text())
        for index, value in enumerate(['other.py', 'other-dir', dict(original[3], extra='new'),
                                       dict(original[4], completed_at='2026-06-01T01:03:03.000Z')], start=1):
            changed = original.copy()
            changed[index] = value
            self.snapshot.write_text(json.dumps(changed))
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, 'changed'):
                cli.dispatch('accept-plan', '--run', RUN, '--context', 'token', '--reason', 'approved')

    def test_pinned_driver_clean_import_path_and_actual_environment(self):
        (self.cwd / 'execute_plan.py').write_text('raise RuntimeError("wrong driver")')
        os.environ['PYTHONPATH'] = str(self.cwd)
        out = cli.dispatch('acceptance-context', '--run', RUN)
        failure = out.pop('failure')
        self.assertEqual(failure['node_id'], 'review_plan.plan_review')
        self.assertEqual(failure['completed_at'], self.run['completed_at'])
        self.assertEqual(out, dict(artifacts=str(self.artifacts), rev=self.rev, cwd=str(self.cwd)))
        args = ('--run', RUN, '--context', 'token', '--reason', 'human chose draft')
        decision = cli.dispatch('accept-plan', *args)
        self.assertEqual(decision['failure'], failure)
        self.assertEqual(decision['args'], ['token', 'human chose draft', 'direct-human', 'direct-human'])
        self.assertEqual(cli.dispatch('accept-plan', *args, '--authorized-by', 'Ada', '--executed-by', 'Agent')['args'][-2:], ['Ada', 'Agent'])
        for bad in [('--authorized-by', 'Ada'), ('--executed-by', 'Agent'), ('--authorized-by', 'X', '--executed-by', 'X')]:
            with self.assertRaisesRegex(ValueError, 'on-behalf'):
                cli.arguments('accept-plan', (*args, *bad))
        with self.assertRaisesRegex(ValueError, 'UUID'):
            cli.arguments('acceptance-context', ['--run', RUN[:8]])

    def test_refuses_live_downstream_wrong_run_project_worktree_and_old_runtime(self):
        for obj, key, value in [(self.run, 'status', 'running'), (self.run, 'status', 'paused'), (self.run, 'id', 'other'),
                                (self.run, 'workflow_name', 'other'), (self.project, 'default_cwd', str(self.root)),
                                (self.run, 'working_path', str(self.repo)), (self.run, 'codebase_id', 'other'),
                                (self.record['artifacts'], 'root', str(self.root)), (self.run['metadata']['inputs'], 'home', str(self.root))]:
            with self.subTest(key=key, value=value), patch.dict(obj, {key: value}), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                cli.resolve(RUN)
        for node in ['modules.code_review', 'review_plan.plan_commit', 'review_plan.plan_result', 'sizing_base', 'review_plan.plan_route']:
            with self.subTest(node=node), patch.dict(self.record, first_failed_node=node), self.assertRaises(ValueError):
                cli.resolve(RUN)
        self.marker.unlink()
        with self.assertRaisesRegex(ValueError, 'unsupported run'):
            cli.resolve(RUN)
        self.marker.write_text('{}')
        self.driver.unlink()
        with self.assertRaisesRegex(ValueError, 'old runs cannot be migrated'):
            cli.resolve(RUN)

    def test_semantic_receipt_not_git_failure_or_ambiguous_state(self):
        first = 'review_plan.plan_receipt'
        self.record['first_failed_node'] = first
        leaf = self.record['nodes'][1]
        leaf.update(node_id=first, error='index.lock prevented Git read')
        (self.artifacts / 'execute-plan-recovery.json').touch()
        with self.assertRaisesRegex(ValueError, 'not a semantic'):
            cli.resolve(RUN)
        leaf['error'] = f'review incomplete or blocked; recovery: {self.artifacts}/execute-plan-recovery.json; inspect the receipt'
        self.assertEqual(cli.resolve(RUN)[0], self.driver)
        self.record['nodes'].append(dict(node_id='review_plan.plan_commit', state='failed'))
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            cli.resolve(RUN)

    def test_failure_binds_error_and_attempt_without_disclosing_agent_output(self):
        leaf = self.record['nodes'][1]
        leaf['error'] = 'sensitive agent output'
        failure = cli.resolve(RUN)[3]
        self.assertNotIn(leaf['error'], json.dumps(failure))
        self.assertTrue(failure['reason'])
        with patch.dict(leaf, error='other failure'):
            self.assertNotEqual(cli.resolve(RUN)[3], failure)
        with patch.dict(self.run, completed_at='2026-06-01T01:03:03.000Z'):
            self.assertNotEqual(cli.resolve(RUN)[3], failure)
        for timestamp in (None, 'sensitive agent output'):
            with patch.dict(self.run, completed_at=timestamp), self.assertRaisesRegex(ValueError, 'timestamp'):
                cli.resolve(RUN)

    def test_plan_sha_requires_matching_interruption_or_missing_replacement(self):
        first = 'review_plan.plan_sha'
        self.record['first_failed_node'] = first
        leaf = self.record['nodes'][1]
        leaf.update(node_id=first)
        recovery = self.artifacts / 'execute-plan-recovery.json'
        prefix = "Bash node 'plan_sha' failed [exit 1]: "
        interrupted = prefix + f'inspect interrupted draft and re-review; recovery: {recovery}'
        missing = prefix + 'blocked review: inspect recovery artifact and supply a fresh review'
        leaf['error'] = interrupted
        with self.assertRaises(ValueError):
            cli.resolve(RUN)
        recovery.touch()
        alias = self.root / 'alias'
        alias.symlink_to(self.artifacts, target_is_directory=True)
        with patch.dict(self.record['artifacts'], root=str(alias)):
            leaf['error'] = interrupted.replace(str(self.artifacts), str(alias))
            self.assertEqual(cli.resolve(RUN)[3]['node_id'], first)
        for error in (interrupted, missing):
            leaf['error'] = error
            self.assertEqual(cli.resolve(RUN)[3]['node_id'], first)
        for error in ('Git failed', interrupted + '.old', 'unrelated: ' + missing, missing + ' extra'):
            with self.subTest(error=error), patch.dict(leaf, error=error), self.assertRaises(ValueError):
                cli.resolve(RUN)
        leaf['error'] = prefix + 'review inputs changed; repeat recovery review'
        with self.assertRaises(ValueError):
            cli.resolve(RUN)
        # The pinned driver checks the supplied receipt against the exact draft.
        (self.artifacts / 'execute-plan-replacement.json').write_text('{}')
        self.assertEqual(cli.resolve(RUN)[3]['node_id'], first)

    def test_only_confirmed_exhaustion(self):
        first = 'review_plan.plan_result'
        self.record.update(first_failed_node=first)
        leaf = self.record['nodes'][1]
        leaf.update(node_id=first, error='Bash node failed: plan review exhausted: 10 committed findings rounds')
        final = dict(loop_group_path=[dict(groupId='review_plan', iteration=10)], nodes=[dict(node_id='review_plan.plan_commit', state='completed', output='again')])
        self.run['loop_rounds'] = [final]
        self.assertEqual(cli.resolve(RUN)[1], self.artifacts)
        final['loop_group_path'][0]['iteration'] = 9
        self.assertEqual(cli.resolve(RUN)[3]['node_id'], first)
        later = dict(loop_group_path=[dict(groupId='review_plan', iteration=10)], nodes=[])
        for rounds in ([final, later], [later, final], []):
            with patch.dict(self.run, loop_rounds=rounds), self.assertRaisesRegex(ValueError, 'eligible'):
                cli.resolve(RUN)
        for target, key, value in [(final['nodes'][0], 'output', 'clean'), (final['loop_group_path'][0], 'iteration', 0),
                                   (final['loop_group_path'][0], 'iteration', 11),
                                   (leaf, 'error', 'Bash node failed: plan review exhausted: five committed findings rounds'),
                                   (leaf, 'error', 'Git failed'), (self.record, 'first_failed_node', 'review_plan')]:
            with patch.dict(target, {key: value}), self.assertRaisesRegex(ValueError, 'eligible'):
                cli.resolve(RUN)

        route = dict(node_id='review_plan.plan_route', state='completed', output='exhausted')
        final['nodes'] = [route]
        self.assertEqual(cli.resolve(RUN)[3]['node_id'], first)
        for target, key, value in [(route, 'output', 'review'), (route, 'state', 'failed'),
                                   (final['loop_group_path'][0], 'groupId', 'other')]:
            with patch.dict(target, {key: value}), self.assertRaisesRegex(ValueError, 'eligible'):
                cli.resolve(RUN)

    def test_exhaustion_respects_pinned_override_and_legacy_five_round_runs(self):
        first = 'review_plan.plan_result'
        self.record.update(first_failed_node=first)
        leaf = self.record['nodes'][1]
        final = dict(loop_group_path=[dict(groupId='review_plan', iteration=3)], nodes=[dict(node_id='review_plan.plan_commit', state='completed', output='again')])
        self.run['loop_rounds'] = [final]

        self.workflow.write_text('name: execute-plan\nnodes:\n  - id: review_plan\n    loop_group:\n      max_iterations: 3\n')
        leaf.update(node_id=first, error='Bash node failed: plan review exhausted: 3 committed findings rounds')
        self.assertEqual(cli.resolve(RUN)[3]['reason'], 'plan review exhausted: 3 committed findings rounds')
        with patch.dict(final['loop_group_path'][0], iteration=4), self.assertRaisesRegex(ValueError, 'eligible'):
            cli.resolve(RUN)

        self.workflow.write_text('name: execute-plan\nnodes:\n  - id: review_plan\n    loop_group:\n      max_iterations: 5\n')
        final['loop_group_path'][0]['iteration'] = 5
        for msg in ('plan review exhausted: 5 committed findings rounds',
                    'plan review exhausted: five committed findings rounds'):
            leaf['error'] = 'Bash node failed: ' + msg
            self.assertEqual(cli.resolve(RUN)[3]['reason'], msg)
        with patch.dict(final['loop_group_path'][0], iteration=6), self.assertRaisesRegex(ValueError, 'eligible'):
            cli.resolve(RUN)

        self.workflow.unlink()
        with self.assertRaisesRegex(ValueError, 'unsupported run'):
            cli.resolve(RUN)
        outside = self.root / 'outside.yaml'
        outside.write_text('name: execute-plan\nnodes:\n  - id: review_plan\n    loop_group:\n      max_iterations: 5\n')
        self.workflow.symlink_to(outside)
        with self.assertRaisesRegex(ValueError, 'unsupported run'):
            cli.resolve(RUN)

    def test_redirected_git_and_changed_intake_refused(self):
        with patch.dict(os.environ, GIT_INDEX_FILE=str(self.root/'alternate')), self.assertRaisesRegex(ValueError, 'overrides'):
            cli.resolve(RUN)
        identity = json.loads(self.marker.read_text())
        self.marker.write_text(json.dumps(dict(identity, plan='other.md')))
        with self.assertRaisesRegex(ValueError, 'intake binding'):
            cli.resolve(RUN)
