from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import adoption_launch as al
import execute_plan as driver


RUN = 'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
OTHER = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb'
PROJECT = 'fixture-project'
AUTH = {'authorized_by': 'Operator', 'executed_by': 'Agent', 'reason': 'Use the verified prefix'}


class AdoptionLaunchTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.repo)
        self.git('init', '-q')
        self.plan = 'docs/sample-plan.md'
        Path(self.plan).parent.mkdir()
        Path(self.plan).write_text('# Fixture plan\n', encoding='utf-8')
        self.git('add', self.plan)
        self.git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.test',
                 'commit', '-qm', 'Approve fixture')
        self.rev = self.git('rev-parse', 'HEAD')
        self.common = self.repo / '.git'
        self.source = self.root / 'old-run'
        self.git('worktree', 'add', '-qb', 'execute-plan/old', str(self.source), self.rev)
        self.source_gitdir = Path(self.git('-C', str(self.source), 'rev-parse', '--absolute-git-dir'))
        self.old_runtime = self.source_gitdir / 'execute-plan-runtime'
        self.old_runtime.mkdir()
        (self.old_runtime / 'SKILL.md').write_text('original snapshot', encoding='utf-8')
        self.source_artifact = self.root / 'old-run.json'
        self.source_artifact.write_text('original evidence', encoding='utf-8')
        self.real_dispatch = al._dispatch
        self.dispatch = self.enterContext(patch.object(al, '_dispatch', side_effect=AssertionError('unexpected Archon dispatch')))
        self.lookup = self.enterContext(patch.object(al, 'archon', return_value={'runs': []}))
        self.enterContext(patch.object(driver, 'archon_project', return_value=(PROJECT, 'origin')))
        self.enterContext(patch.object(driver, 'project_identity', return_value='origin'))
        self.real_build_runtime = al.wc.build_pinned_runtime
        self.build = self.enterContext(patch.object(al.wc, 'build_pinned_runtime', side_effect=self.build_runtime))

    @staticmethod
    def git(*args):
        return subprocess.check_output(['git', *args], text=True, stderr=subprocess.PIPE).rstrip('\n')

    @staticmethod
    def build_runtime(_home, _templates, _workflows, snapshot, _limits, **_kwargs):
        (snapshot / 'assets').mkdir(parents=True)
        (snapshot / 'scripts').mkdir()
        (snapshot / 'scripts' / 'execute_plan.py').write_text('# pinned fixture\n', encoding='utf-8')
        return snapshot

    def preview(self, boundary='U2:review'):
        ctx = dict(plan=self.plan, rev=self.rev, common=str(self.common), destination=str(self.repo),
                   boundary=boundary, authorization=AUTH, source_run=RUN)
        return dict(ctx, token=al.context_token(ctx))

    def launch(self, ctx=None, **kwargs):
        ctx = self.preview() if ctx is None else ctx
        return al.launch(driver, lambda: ctx, ctx['token'], AUTH, **kwargs)

    def test_launch_pins_effective_route(self):
        route = {'provider': 'pi', 'model': 'test/route-b', 'effort': 'medium'}
        ctx = {**self.preview(), 'policy': {'route': route}, 'routing': {'override': route}}
        ctx['token'] = al.context_token(ctx)
        executable = self.root / 'archon'
        executable.write_text('#!/bin/sh\ntest "${1:-}" = validate\n')
        executable.chmod(0o755)
        self.build.side_effect = self.real_build_runtime

        def dispatch(record, _env):
            self.assertEqual(al.wc.read_pinned_route(Path(record['runtime']) / 'assets'), route)
            return RUN

        self.dispatch.side_effect = dispatch
        with patch.dict(os.environ, {'PATH': f'{self.root}{os.pathsep}{os.environ["PATH"]}'}):
            self.launch(ctx)
        self.dispatch.assert_called_once()

    def test_inherited_route_requires_matching_switch_event_and_pins_the_destination(self):
        from adoption_run import _select_route
        from linked_run import SWITCH_DIR_NAME
        from workflow_config import WORKFLOW_SUBPATH
        target = {'provider': 'pi', 'model': 'test/route-b', 'effort': 'medium'}
        switch_id = 'ab' * 12
        runtime = self.source_gitdir / SWITCH_DIR_NAME / switch_id / 'runtime'
        workflow = runtime / 'assets' / WORKFLOW_SUBPATH
        workflow.parent.mkdir(parents=True)
        workflow.write_text('name: execute-plan\nprovider: pi\nmodel: test/route-b\neffort: medium\n')
        sd = runtime.parent
        lineage = {'_kind': 'switch', 'switch_id': switch_id, 'resolved_route': target}
        for name, value in {'record': lineage, 'claimed-run': {'run_id': RUN, 'workspace': str(self.source)}}.items():
            (sd / f'{name}.json').write_text(json.dumps(value))
        linked = dict(run_id=RUN, gitdir=str(self.source_gitdir), runtime=str(runtime), lineage=lineage)
        with self.assertRaisesRegex(ValueError, 'routing proof'):
            _select_route(None, linked, [])
        proof = sd / 'proof.json'
        proof.write_text(json.dumps(dict(verified=True, child_run_id=OTHER, observed_route=target)))
        with self.assertRaisesRegex(ValueError, 'matching routing proof'):
            _select_route(None, linked, [])
        proof.write_text(json.dumps(dict(verified=True, child_run_id=RUN, observed_route=target)))
        self.assertEqual(_select_route(None, linked, [])[0], target)
        self.assertEqual(_select_route(None, None, [{**linked, 'id': RUN}])[0], target)
        pending = json.dumps(dict(verified=False, child_run_id=RUN, observed_route={}))
        proof.write_text(pending)
        child = dict(id=RUN, workflow_name='execute-plan', working_path=str(self.source), metadata={
            'inputs': {'switch': switch_id, 'home': str(runtime)},
            'workflow_source': {'origin': str(runtime / 'assets')},
        })
        event = dict(type='node_complete', node_id='adoption_evidence', **target)
        with patch('linked_run.archon', return_value=child), \
             patch('provider_routing.fetch_workflow_logs', return_value=json.dumps(event)) as logs:
            self.assertEqual(_select_route(None, linked, [])[0], target)
            logs.assert_called_once_with(RUN)
            logs.return_value = json.dumps({**event, 'model': 'test/wrong-route'})
            with self.assertRaisesRegex(ValueError, 'matching routing proof'):
                _select_route(None, linked, [])
        child['metadata']['workflow_source']['origin'] = '/wrong/runtime'
        with patch('linked_run.archon', return_value=child), patch('provider_routing.fetch_workflow_logs') as logs:
            with self.assertRaisesRegex(ValueError, 'exact inherited switch child'):
                _select_route(None, linked, [])
            logs.assert_not_called()
        self.assertEqual(proof.read_text(), pending)
        override = {**target, 'model': 'test/route-c'}
        self.assertEqual(_select_route(override, linked, [])[0], override)

    def assert_source_unchanged(self):
        self.assertEqual(self.git('-C', str(self.source), 'rev-parse', 'HEAD'), self.rev)
        self.assertEqual(self.git('-C', str(self.source), 'status', '--porcelain'), '')
        self.assertEqual((self.old_runtime / 'SKILL.md').read_text(), 'original snapshot')
        self.assertEqual(self.source_artifact.read_text(), 'original evidence')
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.rev)
        self.assertEqual(self.git('status', '--porcelain'), '')

    def test_retry_reads_a_positive_launch_proof_without_recomputing_the_preview(self):
        context = self.preview()
        self.dispatch.side_effect = [RUN]
        first = self.launch(context)
        def source_changed():
            self.fail('a dispatched run does not need a second source preview')
        self.assertEqual(al.launch(driver, source_changed, context['token'], AUTH), first)
        self.assertEqual(self.dispatch.call_count, 1)

    def test_distinct_previews_launch_separate_worktrees_and_same_token_reuses_run(self):
        self.dispatch.side_effect = [RUN, OTHER]
        first = self.launch()
        self.assertEqual(self.launch(), first)
        ctx = dict(self.preview('U2:verify'), render_limits={'final_review': 3},
                   extra_nodes={'continued_module_review': 2})
        ctx['token'] = al.context_token(ctx)
        second = self.launch(ctx)
        self.assertEqual(self.build.call_args.args[4]['final_review'], 3)
        self.assertEqual(self.build.call_args.kwargs['extra_nodes'], {'continued_module_review': 2})
        self.assertTrue(self.build.call_args.kwargs['rewrite'])
        self.assertEqual((first['run_id'], second['run_id']), (RUN, OTHER))
        self.assertNotEqual(first['workspace'], second['workspace'])
        self.assertRegex(first['branch'], re.compile(r'^execute-plan/[0-9a-f]{16}-[0-9a-f]{24}$'))
        for record in (first, second):
            self.assertEqual(self.git('-C', record['workspace'], 'rev-parse', 'HEAD'), self.rev)
            self.assertTrue(Path(record['runtime']).is_dir())
        self.assertEqual(self.dispatch.call_count, 2)
        self.assert_source_unchanged()

    def test_ambiguous_dispatch_is_never_repeated_and_later_reconciles_exact_inputs(self):
        def interrupted(record, _env):
            self.assertTrue((Path(record['gitdir']) / al.INTENT).is_file())
            raise subprocess.TimeoutExpired('archon', 60)

        self.dispatch.side_effect = interrupted
        with self.assertRaisesRegex(ValueError, 'launch acceptance is uncertain'):
            self.launch()
        with self.assertRaisesRegex(ValueError, 'launch acceptance is uncertain'):
            self.launch()
        record = self.dispatch.call_args.args[0]
        inputs = dict(adoption=record['id'], plan=self.plan, rev=self.rev, home=record['runtime'])
        match = dict(id=RUN, workflow_name='execute-plan', codebase_id=PROJECT,
                     working_path=record['workspace'],
                     metadata=dict(inputs=inputs, workflow_source=dict(origin=str(Path(record['runtime']) / 'assets'))))
        wrong = dict(match, id=OTHER, working_path=str(self.source))
        self.lookup.return_value = {'runs': [wrong, match]}
        self.assertEqual(self.launch()['run_id'], RUN)
        self.lookup.return_value = {'runs': []}
        self.assertEqual(self.launch()['run_id'], RUN)
        self.assertEqual(self.dispatch.call_count, 1)
        self.assert_source_unchanged()

    def test_intake_marker_recovers_lost_dispatch_response_without_archon_lookup(self):
        def interrupted(record, _env):
            os.chdir(record['workspace'])
            try:
                with patch.object(driver, 'HOME', Path(record['runtime'])):
                    identity = dict(run_id=RUN, workspace=record['workspace'], git_dir=record['gitdir'],
                                    branch=record['branch'], plan=self.plan, rev=self.rev)
                    al.claim_intake(driver, record, identity)
            finally:
                os.chdir(self.repo)
            raise subprocess.TimeoutExpired('archon', 60)

        self.dispatch.side_effect = interrupted
        self.assertEqual(self.launch()['run_id'], RUN)
        self.assertEqual(self.launch()['run_id'], RUN)
        self.lookup.assert_not_called()
        self.assertEqual(self.dispatch.call_count, 1)
        self.assert_source_unchanged()

    def test_dispatch_targets_only_the_new_checkout_with_the_private_adoption_input(self):
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        record = self.launch()
        # Exercise the actual wrapper without starting Archon.
        with patch.object(al.subprocess, 'run', return_value=subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(dict(runId=RUN)), stderr='',
        )) as run:
            self.assertEqual(self.real_dispatch(record, {}), RUN)
        command = run.call_args.args[0]
        self.assertEqual(command[command.index('--cwd') + 1], record['workspace'])
        self.assertEqual(command[command.index('--workflow-source') + 1], str(Path(record['runtime']) / 'assets'))
        self.assertIn(f"adoption={record['id']}", command)
        self.assertIn('--no-worktree', command)
        self.assertIn('--detach', command)
        self.assertNotIn('--adopt', command)  # Archon's own adoption reuses old worktrees.

    def test_worktree_removal_does_not_make_a_dispatched_token_reusable(self):
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        record = self.launch()
        self.git('worktree', 'remove', record['workspace'])
        with self.assertRaisesRegex(ValueError, 'checkout is missing.*no redispatch'):
            self.launch()
        self.assertFalse(Path(record['workspace']).exists())
        self.assertEqual(self.dispatch.call_count, 1)
        self.assert_source_unchanged()

    def test_concurrent_identical_launches_have_one_run(self):
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = list(pool.map(lambda _: self.launch(), range(2)))
        self.assertEqual(a, b)
        self.assertEqual(a['run_id'], RUN)
        self.assertEqual(self.dispatch.call_count, 1)
        self.assert_source_unchanged()

    def test_interrupted_runtime_preflight_reuses_the_prepared_checkout(self):
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        with patch.object(al.wc, 'build_pinned_runtime', side_effect=OSError('staging interrupted')):
            with self.assertRaisesRegex(OSError, 'staging interrupted'):
                self.launch()
        self.dispatch.assert_not_called()
        before = self.git('worktree', 'list', '--porcelain')
        self.assertEqual(self.launch()['run_id'], RUN)
        self.assertEqual(self.git('worktree', 'list', '--porcelain'), before)
        self.assert_source_unchanged()

    def test_linked_reuses_its_claim_but_rejects_a_different_context(self):
        parent = self.root / 'stopped-destination'
        self.git('worktree', 'add', '-qb', 'execute-plan/stopped', str(parent), self.rev)
        gitdir = self.git('-C', str(parent), 'rev-parse', '--absolute-git-dir')
        output = self.root / 'archon-output'
        artifacts = output / 'artifacts' / 'runs' / OTHER
        artifacts.mkdir(parents=True)
        marker = artifacts / 'execute-plan-run.json'
        marker.write_text(json.dumps(dict(run_id=OTHER, workspace=str(parent), git_dir=gitdir,
                                          artifacts_dir=str(artifacts))), encoding='utf-8')
        original = marker.read_bytes()
        self.lookup.return_value = dict(id=OTHER, status='failed', workflow_name='execute-plan',
                                        working_path=str(parent), output_root=str(output), codebase_id=PROJECT)
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        bound = dict(run_id=OTHER, gitdir=gitdir, artifacts=str(artifacts), project_id=PROJECT)
        ctx = dict(self.preview(), destination=str(parent), linked=bound, project_id=PROJECT)
        ctx['token'] = al.context_token(ctx)
        os.chdir(parent)
        record = self.launch(ctx, linked=bound)
        self.assertEqual(self.launch(ctx, linked=bound), record)
        self.assertEqual(record['parent_run_id'], OTHER)
        self.assertNotEqual(record['workspace'], str(parent))
        another = dict(ctx, boundary='U3:implement')
        another['token'] = al.context_token(another)
        with self.assertRaisesRegex(ValueError, 'already has an adoption claim'):
            self.launch(another, linked=bound)
        self.assertEqual(self.dispatch.call_count, 1)
        self.assertEqual(marker.read_bytes(), original)
        self.assertEqual(self.git('rev-parse', 'HEAD'), self.rev)
        self.assertEqual(self.git('status', '--porcelain'), '')
        os.chdir(self.repo)
        self.assert_source_unchanged()

    def test_linked_checkout_hook_failure_releases_parent_claim_and_preserves_fence(self):
        import linked_run as lr
        import subprocess
        parent = self.root / 'stopped-destination-hook'
        self.git('worktree', 'add', '-qb', 'execute-plan/stopped-hook', str(parent), self.rev)
        gitdir = self.git('-C', str(parent), 'rev-parse', '--absolute-git-dir')
        output = self.root / 'archon-output-hook'
        artifacts = output / 'artifacts' / 'runs' / OTHER
        artifacts.mkdir(parents=True)
        marker = artifacts / 'execute-plan-run.json'
        marker.write_text(json.dumps(dict(run_id=OTHER, workspace=str(parent), git_dir=gitdir,
                                          artifacts_dir=str(artifacts))), encoding='utf-8')
        self.lookup.return_value = dict(id=OTHER, status='failed', workflow_name='execute-plan',
                                        working_path=str(parent), output_root=str(output), codebase_id=PROJECT)
        bound = dict(run_id=OTHER, gitdir=gitdir, artifacts=str(artifacts), project_id=PROJECT)
        ctx = dict(self.preview(), destination=str(parent), linked=bound, project_id=PROJECT)
        ctx['token'] = al.context_token(ctx)
        os.chdir(parent)
        orig_git = al._git
        def fail_worktree_add(cwd, *args):
            if args[:2] == ('worktree', 'add'):
                raise subprocess.CalledProcessError(1, ['git', *args], stderr='post-checkout hook failed')
            return orig_git(cwd, *args)
        with patch.object(al, '_git', side_effect=fail_worktree_add):
            with self.assertRaises(subprocess.CalledProcessError):
                self.launch(ctx, linked=bound)
        self.dispatch.assert_not_called()
        # Positive: pre-dispatch checkout failure released the parent claim so parent recovery is unblocked.
        lr.require_unclaimed(Path(gitdir), OTHER)
        # Negative: retrying the same failed adoption token stays blocked AND does not re-claim the parent.
        with self.assertRaisesRegex(ValueError, 'adoption worktree creation failed'):
            self.launch(ctx, linked=bound)
        lr.require_unclaimed(Path(gitdir), OTHER)
        # Crash recovery: if a prior attempt crashed between writing checkout-failed and releasing the parent claim,
        # retrying the failed token idempotently releases the matching parent claim before raising.
        failed_files = list((Path(ctx['common']) / al.CLAIMS).glob('*-checkout-failed.json'))
        self.assertEqual(len(failed_files), 1)
        slot_doc = json.loads(failed_files[0].read_text(encoding='utf-8'))
        al._reserve_parent(Path(gitdir), OTHER, slot_doc)
        with self.assertRaisesRegex(ValueError, 'adoption worktree creation failed'):
            self.launch(ctx, linked=bound)
        lr.require_unclaimed(Path(gitdir), OTHER)
        # Negative crash-recovery guard: a mismatched reservation claim is never released by a failed retry.
        other_claim = dict(slot_doc, adoption_id='9' * 24)
        al._reserve_parent(Path(gitdir), OTHER, other_claim)
        with self.assertRaisesRegex(ValueError, 'adoption worktree creation failed'):
            self.launch(ctx, linked=bound)
        with self.assertRaisesRegex(ValueError, 'already has a progress adoption'):
            lr.require_unclaimed(Path(gitdir), OTHER)
        al._release_parent(Path(gitdir), OTHER, other_claim)
        lr.require_unclaimed(Path(gitdir), OTHER)
        # Positive: a new adoption token (or other linked recovery) can now succeed on the unblocked parent.
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        fresh = dict(ctx, boundary='U3:implement')
        fresh['token'] = al.context_token(fresh)
        record = self.launch(fresh, linked=bound)
        self.assertEqual(record['run_id'], RUN)
        # Negative: once dispatched, parent remains claimed even if the worktree is removed.
        with self.assertRaisesRegex(ValueError, 'already has a progress adoption'):
            lr.require_unclaimed(Path(gitdir), OTHER)
        os.chdir(self.repo)
        self.assert_source_unchanged()

    def test_token_mismatch_cannot_create_worktree_or_launch(self):
        ctx = self.preview()
        with self.assertRaisesRegex(ValueError, 'adoption context changed'):
            al.launch(driver, lambda: self.preview('another boundary'), ctx['token'], AUTH)
        self.assertEqual(self.git('for-each-ref', '--format=%(refname:short)', 'refs/heads/execute-plan/'),
                         'execute-plan/old')
        self.dispatch.assert_not_called()
        self.assert_source_unchanged()

    def test_intake_checks_context_and_record_before_exclusive_private_claim(self):
        self.dispatch.side_effect = None
        self.dispatch.return_value = RUN
        record = self.launch()
        os.chdir(record['workspace'])
        self.enterContext(patch.object(driver, 'HOME', Path(record['runtime'])))
        original = al.read_record(driver, record['id'])
        self.assertEqual(original['context'], self.preview())
        identity = dict(run_id=RUN, workspace=record['workspace'], git_dir=record['gitdir'],
                        branch=record['branch'], plan=self.plan, rev=self.rev)
        al.claim_intake(driver, original, identity)
        al.claim_intake(driver, original, identity)
        with self.assertRaisesRegex(ValueError, 'different run'):
            al.claim_intake(driver, original, dict(identity, run_id=OTHER))
        path = Path(record['gitdir']) / 'execute-plan-adoption.json'
        damaged = json.loads(path.read_bytes())
        damaged['context']['boundary'] = 'U3:review'
        path.write_text(json.dumps(damaged), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'digest'):
            al.read_record(driver, record['id'])
        damaged.pop('digest')
        path.write_text(json.dumps(al._seal(damaged)), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'adoption context changed'):
            al.read_record(driver, record['id'])


if __name__ == '__main__':
    unittest.main()
