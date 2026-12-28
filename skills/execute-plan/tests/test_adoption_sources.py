"""Read-only source import tests with real Git and a fake Archon observation."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / 'scripts'
sys.path.insert(0, str(SCRIPTS))
from adoption_sources import load_source
import plan_modules as pm
import workflow_config as wc


RUN = 'fa4a5305-9a71-4b47-9454-46bae4df4884'
PLAN = 'docs/example-plan.md'


class AdoptionSourceTest(unittest.TestCase):
    def git(self, cwd, *args):
        return subprocess.check_output(['git', '-C', str(cwd), *args], text=True).strip()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.git(self.repo, 'init', '-q')
        self.git(self.repo, 'config', 'user.name', 'Fixture')
        self.git(self.repo, 'config', 'user.email', 'fixture@example.test')
        (self.repo / PLAN).parent.mkdir()
        (self.repo / PLAN).write_text('## U1. First\n')
        self.git(self.repo, 'add', '.')
        self.git(self.repo, 'commit', '-qm', 'approve plan')
        self.rev = self.git(self.repo, 'rev-parse', 'HEAD')
        self.cwd = self.root / 'worktree'
        self.branch = 'execute-plan/source'
        self.git(self.repo, 'worktree', 'add', '-qb', self.branch, str(self.cwd))
        self.gitdir = Path(self.git(self.cwd, 'rev-parse', '--absolute-git-dir'))
        self.common = self.repo / '.git'
        self.home = self.gitdir / 'execute-plan-runtime'
        (self.home / 'scripts').mkdir(parents=True)
        # A source driver must never be imported or executed.
        (self.home / 'scripts/execute_plan.py').write_text('raise AssertionError("executed source driver")\n')
        (self.home / 'assets').mkdir()
        self.version('0.9.0')
        self.artifacts = self.root / 'artifacts/runs' / RUN
        self.artifacts.mkdir(parents=True)
        self.record = {'run_id': RUN, 'status': 'failed', 'artifacts': {'root': str(self.artifacts)},
                       'first_failed_node': 'size_modules', 'nodes': [{'node_id': 'intake', 'state': 'completed'},
                           {'node_id': 'size_modules', 'state': 'failed', 'error': 'quota exceeded'}]}
        self.run = {'id': RUN, 'workflow_name': 'execute-plan', 'working_path': str(self.cwd),
                    'status': 'failed', 'completed_at': '2026-12-21T19:30:10Z', 'codebase_id': 'repo-id',
                    'output_root': str(self.root), 'terminal_record': self.record, 'loop_rounds': [],
                    'metadata': {'inputs': {'home': str(self.home), 'plan': PLAN, 'rev': self.rev},
                                 'workflow_source': {'origin': str(self.home / 'assets')}}}
        self.put('run', {'run_id': RUN, 'workspace': str(self.cwd), 'git_dir': str(self.gitdir),
                         'artifacts_dir': str(self.artifacts), 'branch': self.branch, 'rev': self.rev, 'plan': PLAN})
        self.put('plan', PLAN)

    def version(self, version):
        (self.home / 'SKILL.md').write_text(f'---\nname: execute-plan\nmetadata:\n  version: "{version}"\n---\n')

    def path(self, key):
        return self.artifacts / f'execute-plan-{key}.json'

    def put(self, key, value):
        self.path(key).write_text(json.dumps(value))

    def archon(self, *args):
        if args == ('workflow', 'get', RUN, '--verbose'):
            return self.run
        if args == ('project', 'list'):
            return {'projects': [{'id': 'repo-id', 'kind': 'repo', 'default_cwd': str(self.repo)}]}
        if args == ('workflow', 'get', RUN, '--events', '--verbose'):
            return {**self.run, 'events': getattr(self, 'events', [])}
        raise AssertionError(args)

    def load(self, common=None):
        return load_source(None, RUN, Path(PLAN), common or self.common, archon_fn=self.archon)

    def record_partition(self, groups=None):
        groups = groups or [{'refs': ['U1'], 'reason': 'one unit', 'acceptance': 'test it'}]
        state = pm.initial_state(PLAN, RUN, self.rev, self.rev, 'example-code-review.md', groups, b'')
        path = self.cwd / 'docs/example-plan-modules.md'
        path.write_text(pm.render_run(state))
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', pm.PARTITION_SUBJECT)
        partition = {'reviewed_sha': self.rev, 'partition_sha': self.git(self.cwd, 'rev-parse', 'HEAD'),
                     'modules': groups}
        self.put('partition', partition)
        self.put('modules-state', state)
        self.record['nodes'].append({'node_id': 'partition', 'state': 'completed'})
        return partition

    def module_scope(self, base):
        return dict(scope='U1', base=base, plan=PLAN, review_plan=PLAN, reason='one unit', acceptance='test it',
                    approved_sha=self.rev, reviewed_sha=self.rev, refs=['U1'], module_index=1, module_count=1,
                    is_whole_plan=True, other_modules=[], allowed_scope={
                        'editable': 'Repository files needed to implement and test only the active module, excluding protected paths.',
                        'protected_paths': wc.protected_path_specs('docs'), 'excluded_modules': [],
                        'must_commit_cleanly': True, 'no_publish': True})

    def test_supported_versions_bind_evidence_without_writes(self):
        for version in ['0.6.0', '0.7.0', '0.8.0', '0.9.0', '0.10.0', '0.11.0', '0.11.1', '0.11.2', '0.11.3']:
            with self.subTest(version=version):
                self.version(version)
                before = {p: p.read_bytes() for root in [self.artifacts, self.home]
                          for p in root.rglob('*') if p.is_file()}
                original = self.load()
                self.assertEqual(version, original['version'])
                self.assertEqual(self.rev, original['head'])
                self.assertIsNone(original['blocked'])
                self.assertEqual(original['binding'], self.load()['binding'])
                self.assertEqual(before, {p: p.read_bytes() for root in [self.artifacts, self.home]
                                         for p in root.rglob('*') if p.is_file()})
                json.dumps(original)

    def test_unknown_version_refused(self):
        self.version('0.12.0')
        with self.assertRaisesRegex(ValueError, 'unsupported.*0.12.0'):
            self.load()

    def test_refuses_running_dirty_and_cross_repository_sources(self):
        self.run['status'] = 'running'
        with self.assertRaisesRegex(ValueError, 'running'):
            self.load()
        self.run['status'] = 'failed'
        with self.assertRaisesRegex(ValueError, 'repository'):
            self.load(self.root)
        (self.cwd / 'uncommitted').write_text('dirty')
        with self.assertRaisesRegex(ValueError, 'dirty'):
            self.load()

    def test_rejects_missing_expected_artifact_and_symlink(self):
        self.record['nodes'].append({'node_id': 'partition', 'state': 'completed'})
        with self.assertRaisesRegex(ValueError, 'missing.*partition'):
            self.load()
        self.path('partition').symlink_to(self.path('run'))
        with self.assertRaisesRegex(ValueError, 'symlink'):
            self.load()

    def test_named_deliverable_partition_does_not_require_unit_headings(self):
        (self.cwd / PLAN).write_text('# Plan\nDeliver backend and client separately.\n')
        self.git(self.cwd, 'add', PLAN)
        self.git(self.cwd, 'commit', '-qm', 'approve named deliverables')
        self.rev = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.run['metadata']['inputs']['rev'] = self.rev
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': self.rev})
        groups = [dict(refs=[scope], reason='distinct deliverable', acceptance='verify scope')
                  for scope in ('backend', 'client')]
        expected = self.record_partition(groups)
        self.assertEqual(self.load()['partition'], expected)

    def test_partition_matches_committed_module_journal(self):
        partition = self.record_partition()
        self.assertEqual(partition, self.load()['partition'])
        partition['modules'][0]['acceptance'] = 'forged'
        self.put('partition', partition)
        with self.assertRaisesRegex(ValueError, 'partition|journal'):
            self.load()

    def test_adopted_partition_is_proved_by_the_audit_not_a_partition_node(self):
        historical = self.record_partition()
        approved = historical['partition_sha']
        aid = 'abcdef123456abcdef123456'
        code, journal = wc.plan_journal_paths(PLAN)
        entry = f'\n## Adopt prior run progress {aid}\n\n- saved source partition\n'
        prefix = (self.cwd / journal).read_bytes() + entry.encode()
        state = pm.initial_state(PLAN, RUN, approved, approved, code.name, historical['modules'], prefix)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(state).encode())
        (self.cwd / code).write_text(entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        self.run['metadata']['inputs'].update(rev=approved, adoption=aid)
        marker = json.loads(self.path('run').read_text())
        self.put('run', {**marker, 'rev': approved})
        self.put('adoption', {'id': aid, 'active': None, 'require_independent_peer': False})
        self.put('partition', {'reviewed_sha':approved, 'partition_sha':audit, 'historical_base':approved,
                              'modules':historical['modules']})
        self.put('modules-state', state)
        record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=approved, context={
            'partition': historical, 'completed': {}, 'skipped': {},
            'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
            'active':None, 'require_independent_peer':False,
        })
        with patch('adoption_launch.inspect_record', return_value=record), \
             patch('adoption_launch._proofs', return_value=RUN):
            result = self.load()
            self.assertEqual(result['partition']['partition_sha'], audit)
            self.assertEqual(result['partition']['historical_base'], approved)

    def test_gate_requires_attempt_checkout_not_just_a_completed_node(self):
        self.version('0.8.0')
        partition = self.record_partition()
        base = partition['partition_sha']
        scope = self.module_scope(base)
        self.put('scope', scope)
        (self.cwd / 'code').write_text('what was verified\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'implement')
        checked = self.git(self.cwd, 'rev-parse', 'HEAD')
        checked_tree = self.git(self.cwd, 'rev-parse', 'HEAD^{tree}')
        (self.cwd / 'code').write_text('out of band\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'out of band')
        imported = self.git(self.cwd, 'rev-parse', 'HEAD')
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.run['loop_rounds'] = [{'loop_group_path': loop, 'nodes': [
            {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(scope)},
            {'node_id': 'modules.verified', 'state': 'completed', 'output': 'verified'},
        ]}]
        self.events = [{'event_type': 'node_completed', 'step_name': 'modules.verified', 'id': 'event',
                        'workflow_run_id': RUN, 'data': {'node_output': 'verified', 'invocation': {'loopPath': loop},
                         'attempt': {'id': 'checked-attempt', 'checkoutStart': {'kind': 'git', 'commit': checked,
                                      'tree': checked_tree, 'worktree': {'status': 'clean'}}}}}]
        for claimed in [checked, imported]:
            self.put('verified', ['U1', base, claimed])
            self.put('verification', {'scope': 'U1', 'base': base, 'sha': claimed, 'driver': ['git diff --check']})
            if claimed == checked:
                self.assertEqual(self.load()['artifacts']['verified'][2], checked)
            else:
                with self.assertRaisesRegex(ValueError, 'Archon gate|attempt checkout'):
                    self.load()

    def test_human_acceptance_binds_historical_commit_not_current_tree(self):
        self.version('0.10.0')
        marker = json.loads(self.path('run').read_text())
        context = {**marker, 'head': self.rev, 'artifacts': {'run': marker, 'plan': PLAN},
                   'artifact_sha256': {key: hashlib.sha256(self.path(key).read_bytes()).hexdigest()
                                       for key in ('run', 'plan')},
                   'git_mode': '100644', 'blob': self.git(self.cwd, 'rev-parse', f'{self.rev}:{PLAN}'),
                   'raw_sha256': hashlib.sha256((self.cwd / PLAN).read_bytes()).hexdigest()}
        decision = {'context': context, 'reason': 'Approved this blob', 'authorized_by': 'A',
                    'executed_by': 'B', 'execution': 'on-behalf'}
        entry = f'\n## plan @ {self.rev} — accepted_by_human\n\n    {json.dumps(decision, sort_keys=True)}\n'
        (self.cwd / 'docs/example-plan-review.md').write_text(entry)
        self.git(self.cwd, 'add', '.')
        subject = 'plan review (plan): accepted_by_human'
        self.git(self.cwd, 'commit', '-qm', subject)
        accepted = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.put('acceptance', decision)
        self.put('acceptance-commit', {'decision': decision, 'result': 'accepted_by_human', 'parent': self.rev,
                 'subject': subject, 'tree': self.git(self.cwd, 'rev-parse', 'HEAD^{tree}')})
        (self.cwd / PLAN).write_text('## U1. Edited after acceptance\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'later edit')
        self.run['loop_rounds'] = [{'loop_group_path': [{'groupId': 'review_plan', 'iteration': 1}], 'nodes': [
            {'node_id': 'review_plan.plan_result', 'state': 'completed', 'output': 'accepted_by_human'}]}]
        data = self.load()
        self.assertEqual(data['plan_result']['head'], accepted)
        self.assertNotEqual(data['head'], accepted)
        self.put('plan', 'invalid-plan.md')
        with self.assertRaisesRegex(ValueError, 'plan.*binding mismatch'):
            self.load()

    def test_retired_module_review_retains_committed_verification(self):
        partition = self.record_partition()
        base = partition['partition_sha']
        scope = self.module_scope(base)
        initial = json.loads(self.path('modules-state').read_text())
        (self.cwd / 'code').write_text('implemented\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'implement')
        reviewed = self.git(self.cwd, 'rev-parse', 'HEAD')
        verified = {'driver': ['git diff --check'], 'reported': 'checked'}
        state = pm.record_completion(initial, 'U1', reviewed, verified)
        (self.cwd / 'docs/example-plan-modules.md').write_text(pm.render_run(state))
        (self.cwd / 'docs/example-code-review.md').write_text(f'\n## U1 @ {reviewed}\n\nNo findings.\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'code review (U1): no findings')
        complete = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.put('modules-state', state)
        self.put('completed', {'U1': complete})
        loop = [{'groupId': 'modules', 'iteration': 1}]
        prefix = 'modules.review_code.'
        self.run['loop_rounds'] = [
            {'loop_group_path': loop, 'nodes': [
                {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(scope)},
                {'node_id': 'modules.next_module', 'state': 'completed', 'output': 'done'}]},
            {'loop_group_path': [*loop, {'groupId': 'review_code', 'iteration': 1}], 'nodes': [
                {'node_id': prefix + 'code_sha', 'state': 'completed', 'output': reviewed},
                {'node_id': prefix + 'code_receipt', 'state': 'completed',
                 'output': json.dumps({'coverage_complete': True, 'findings': []})},
                {'node_id': prefix + 'code_result', 'state': 'completed', 'output': 'clean'}]}]
        data = self.load()
        self.assertIsNone(data['scope'])
        review, = data['reviews']
        self.assertEqual((review['commit'], review['reviewed'], review['outcome']), (complete, reviewed, 'clean'))
        self.assertEqual(review['verification']['driver'], ['git diff --check'])
        state['modules'][0]['verification']['driver'].append('a check not in the original clean commit')
        self.put('modules-state', state)
        (self.cwd / 'docs/example-plan-modules.md').write_text(pm.render_run(state))
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'later change to verification journal')
        with self.assertRaisesRegex(ValueError, 'verification|journal'):
            self.load()

    def test_modern_scope_requires_protected_controls(self):
        partition = self.record_partition()
        scope = self.module_scope(partition['partition_sha'])
        del scope['allowed_scope']
        self.put('scope', scope)
        with self.assertRaisesRegex(ValueError, 'missing source scope controls'):
            self.load()

    def test_forged_patch_digest_does_not_become_history(self):
        partition = self.record_partition()
        base = partition['partition_sha']
        scope = self.module_scope(base)
        self.put('scope', scope)
        (self.cwd / 'code').write_text('implemented\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'implement')
        head = self.git(self.cwd, 'rev-parse', 'HEAD')
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.run['loop_rounds'] = [
            {'loop_group_path': loop, 'nodes': [
                {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(scope)}]},
            {'loop_group_path': [*loop, {'groupId': 'review_code', 'iteration': 1}], 'nodes': [
                {'node_id': 'modules.review_code.code_sha', 'state': 'completed', 'output': head},
                {'node_id': 'modules.review_code.code_receipt', 'state': 'failed'}]}]
        patch = self.artifacts / 'execute-plan-review.diff'
        body = subprocess.check_output(['git', '-C', str(self.cwd), 'diff', '--binary', base, head])
        meta = dict(scope='U1', base=base, review_plan=PLAN, scope_token='U1', reviewed_head=head,
                    patch_file=str(patch))
        for reported in (body, body + b'forged changes\n'):
            patch.write_bytes(reported)
            self.put('review-patch', {**meta, 'patch_sha256': hashlib.sha256(reported).hexdigest(),
                                      'patch_bytes': len(reported)})
            if reported == body:
                self.assertEqual(self.load()['reviews'][0]['outcome'], 'incomplete')
            else:
                with self.assertRaisesRegex(ValueError, 'patch digest|Git range'):
                    self.load()

    def test_implementation_delivery_is_not_driver_verification(self):
        partition = self.record_partition()
        base = partition['partition_sha']
        scope = self.module_scope(base)
        self.put('scope', scope)
        self.version('0.8.0')
        (self.cwd / 'code').write_text('implemented\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'implement')
        head = self.git(self.cwd, 'rev-parse', 'HEAD')
        loop = [{'groupId': 'modules', 'iteration': 1}]
        receipt = {'status': 'complete', 'not_published': True, 'blocker': None,
                   'verification': 'implemented and checked locally', 'skills': []}
        self.run['loop_rounds'] = [{'loop_group_path': loop, 'nodes': [
            {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(scope)},
            {'node_id': 'modules.implement', 'state': 'completed', 'output': json.dumps(receipt)},
            {'node_id': 'modules.verified', 'state': 'failed'}]}]
        self.events = [dict(event_type=event_type, step_name=step, id=str(i), workflow_run_id=RUN, event_order=i,
                            data=dict(node_output=output, invocation={'loopPath': loop},
                                      attempt={'id': str(i), 'checkoutStart': checkout}))
                       for i, (event_type, step, output, checkout) in enumerate([
                           ('node_completed', 'modules.implement', json.dumps(receipt), None),
                           ('node_failed', 'modules.verified', None, {'kind': 'git', 'commit': head,
                            'tree': self.git(self.cwd, 'rev-parse', 'HEAD^{tree}'), 'worktree': {'status': 'clean'}})])]
        data = self.load()
        self.assertEqual(data['implementation']['head'], head)
        self.assertNotIn('verified', data['artifacts'])
        self.events.pop()
        self.assertIsNone(self.load()['implementation'])

    def test_completion_flag_without_committed_review_fails_closed(self):
        partition = self.record_partition()
        self.put('completed', {'U1': partition['partition_sha']})
        with self.assertRaisesRegex(ValueError, 'complet|review'):
            self.load()
