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

    def record_partition(self, groups=None, reviewed_sha=None):
        groups = groups or [{'refs': ['U1'], 'reason': 'one unit', 'acceptance': 'test it'}]
        rev_sha = reviewed_sha or self.rev
        state = pm.initial_state(PLAN, RUN, self.rev, rev_sha, 'example-code-review.md', groups, b'')
        path = self.cwd / 'docs/example-plan-modules.md'
        path.write_text(pm.render_run(state))
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', pm.PARTITION_SUBJECT)
        partition = {'reviewed_sha': rev_sha, 'partition_sha': self.git(self.cwd, 'rev-parse', 'HEAD'),
                     'modules': groups}
        self.put('partition', partition)
        self.put('modules-state', state)
        self.record['nodes'].append({'node_id': 'partition', 'state': 'completed'})
        return partition

    def module_scope(self, base, reviewed_sha=None):
        return dict(scope='U1', base=base, plan=PLAN, review_plan=PLAN, reason='one unit', acceptance='test it',
                    approved_sha=self.rev, reviewed_sha=reviewed_sha or self.rev, refs=['U1'], module_index=1, module_count=1,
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

    def _write_blocker_state(self, base, head, scope, category='human_decision_required', *, questions=None, receipt=None):
        import stage_blockers as sb
        qs = list(questions) if questions is not None else (['Use option A or B?'] if category == 'human_decision_required' else [])
        raw_receipt = receipt if receipt is not None else {
            'status': 'blocked',
            'not_published': True,
            'behavior_change': False,
            'verification': 'Done: part1.py and part2.py committed. To-do: wire option A/B in part3.py.',
            'done': ['Committed part1.py and part2.py'],
            'todo': ['Wire chosen option in part3.py'],
            'verification_evidence': [],
            'skills': [],
            'blocker': {
                'category': category,
                'reason': 'Need product choice' if category == 'human_decision_required' else f'{category} failure',
                'questions': qs,
                'unblock_condition': 'Answer question',
                'retryable': False,
            },
            'handoff': None,
        }
        observed = {'head': head, 'base': base, 'dirty': False, 'commits_ahead': 2,
                    'changed_paths': ['part1.py', 'part2.py'], 'protected_paths': []}
        ev_name = f"execute-plan-stage-evidence-{sb._safe_slug('modules.implement')}-{sb._safe_slug('U1')}-attempt-1.json"
        ev_path = self.artifacts / ev_name
        evidence = {
            'schema_version': 1,
            'stage': 'modules.implement',
            'module': 'U1',
            'attempt': 1,
            'category': category,
            'reason': raw_receipt['blocker']['reason'],
            'raw_receipt': raw_receipt,
            'raw_output': None,
            'process': None,
            'observed_git': observed,
        }
        ev_path.write_text(json.dumps(evidence))
        blocker = {
            'schema_version': 1,
            'status': 'blocked',
            'category': category,
            'stage': 'modules.implement',
            'module': 'U1',
            'attempt': 1,
            'reason': raw_receipt['blocker']['reason'],
            'decision_questions': qs,
            'unblock_condition': 'Answer question',
            'resume_from': 'modules.implement',
            'retry_policy': {'safe_to_retry': False, 'max_retries': 0, 'retry_reason': 'blocked'},
            'observed_git': observed,
            'raw_receipt': raw_receipt,
            'raw_output': None,
            'process': None,
            'evidence_file': str(ev_path),
            'history': [],
        }
        self.path('stage-blocker-history').unlink(missing_ok=True)
        self.path('stage-resume').unlink(missing_ok=True)
        self.put('stage-blocker', blocker)
        self.record['artifacts']['files'] = [
            {'path': 'execute-plan-stage-blocker.json'},
            {'path': ev_name},
        ]
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'modules.impl_verified', 'state': 'failed',
             'error': f'implementation blocked [{category}]: {raw_receipt["blocker"]["reason"]}'},
        ]
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.run['loop_rounds'] = [
            r for r in self.run['loop_rounds'] if r.get('loop_group_path') != loop
        ] + [{'loop_group_path': loop, 'nodes': [
            {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(scope)},
            {'node_id': 'modules.implement', 'state': 'completed', 'output': json.dumps(raw_receipt)},
            {'node_id': 'modules.impl_verified', 'state': 'failed'},
        ]}]
        self.events = [{'event_type': 'node_completed', 'step_name': 'modules.implement', 'id': 'ev1',
                        'workflow_run_id': RUN, 'event_order': 1,
                        'data': {'node_output': json.dumps(raw_receipt), 'invocation': {'loopPath': loop},
                                 'attempt': {'id': 'att1', 'checkoutStart': None}}}]
        return blocker, ev_path

    def _setup_blocked_u1(self, category='human_decision_required', *, questions=None, receipt=None, reviewed_sha=None):
        self.version('0.11.3')
        partition = self.record_partition(reviewed_sha=reviewed_sha)
        base = partition['partition_sha']
        scope = self.module_scope(base, reviewed_sha=reviewed_sha)
        self.put('scope', scope)
        (self.cwd / 'part1.py').write_text('a = 1\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 1')
        (self.cwd / 'part2.py').write_text('b = 2\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 2')
        head = self.git(self.cwd, 'rev-parse', 'HEAD')
        blocker, ev_path = self._write_blocker_state(base, head, scope, category, questions=questions, receipt=receipt)
        return base, head, blocker, ev_path

    def _archive_with_resume(self, base, head, blocker, *, target='implement', resume_from='modules.implement',
                             module='U1', resume_head=None, resolution='resumed_implement',
                             note='Use option A', answers_decision=True):
        archived = {k: v for k, v in blocker.items() if k != 'history'}
        archived['resolution'] = resolution
        self.put('stage-blocker-history', [archived])
        self.path('stage-blocker').unlink()
        resume = {
            'schema_version': 1,
            'target': target,
            'resume_from': resume_from,
            'module': module,
            'base': base,
            'head': resume_head or head,
            'worktree_digest': '0' * 64,
            'dirty': False,
            'commits_ahead': 2,
            'changed_paths': ['part1.py', 'part2.py'],
            'prior_blocker': {
                'category': blocker['category'],
                'reason': blocker['reason'],
                'attempt': blocker['attempt'],
                'decision_questions': blocker['decision_questions'],
                'evidence_only_recovery': False,
            },
            'note': note,
        }
        if answers_decision:
            resume['answers_decision'] = True
            resume['decision_questions'] = list(blocker['decision_questions'])
        self.put('stage-resume', resume)
        return archived, resume

    def test_accepts_blocker_archived_by_legitimate_resume_stage_and_binds_evidence(self):
        base, head, blocker, ev_path = self._setup_blocked_u1('human_decision_required')
        self._archive_with_resume(base, head, blocker)
        data = self.load()
        self.assertIsNone(data['blocked'])
        self.assertIn('execute-plan-stage-blocker-history.json', data['binding']['artifacts'])
        self.assertIn('execute-plan-stage-resume.json', data['binding']['artifacts'])
        self.assertIn(ev_path.name, data['binding']['artifacts'])
        self.assertEqual(data['partial_implementation']['base'], base)
        self.assertEqual(data['partial_implementation']['head'], head)
        self.assertEqual(data['partial_implementation']['receipt']['done'], ['Committed part1.py and part2.py'])
        self.assertEqual(data['partial_implementation']['receipt']['todo'], ['Wire chosen option in part3.py'])
        self.assertEqual(data['partial_implementation']['receipt']['resume_note'], 'Use option A')

    def test_rejects_deleted_altered_or_mismatched_archived_blocker(self):
        # 1) Blocker deleted by hand (no history / no resume)
        base, head, blocker, ev_path = self._setup_blocked_u1('human_decision_required')
        self.path('stage-blocker').unlink()
        with self.assertRaisesRegex(ValueError, 'missing source artifact.*stage-blocker'):
            self.load()

        # 2) Archive altered: (a) disagrees with stage-resume prior_blocker, (b) disagrees with immutable evidence file
        self.put('stage-blocker', blocker)
        archived, resume = self._archive_with_resume(base, head, blocker)
        archived['reason'] = 'tampered reason'
        self.put('stage-blocker-history', [archived])
        with self.assertRaisesRegex(ValueError, 'prior_blocker'):
            self.load()
        resume['prior_blocker']['reason'] = 'tampered reason'
        self.put('stage-resume', resume)
        with self.assertRaisesRegex(ValueError, 'immutable stage evidence'):
            self.load()

        # 3) Resume record for another stage
        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker, target='simplify', resume_from='modules.simplify',
                                  resolution='resumed_simplify')
        with self.assertRaisesRegex(ValueError, 'archived|blocker|stage'):
            self.load()

        # 4) Resume record for another HEAD
        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker, resume_head=base)
        with self.assertRaisesRegex(ValueError, 'archived|blocker|HEAD'):
            self.load()

        # 5) Resume record for another module
        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker, module='U2')
        with self.assertRaisesRegex(ValueError, 'archived|blocker|module'):
            self.load()

        # 6) Negative decision-answer / evidence / base checks on archived human_decision_required
        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker, answers_decision=False)
        with self.assertRaisesRegex(ValueError, 'recorded decision'):
            self.load()

        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker, note='   ')
        with self.assertRaisesRegex(ValueError, 'recorded decision'):
            self.load()

        self.put('stage-blocker', blocker)
        _, bad_qs_resume = self._archive_with_resume(base, head, blocker)
        bad_qs_resume['decision_questions'] = []
        self.put('stage-resume', bad_qs_resume)
        with self.assertRaisesRegex(ValueError, 'recorded decision'):
            self.load()

        self.put('stage-blocker', blocker)
        bad_ev_archived, _ = self._archive_with_resume(base, head, blocker)
        bad_ev_archived['evidence_file'] = str(self.artifacts / 'execute-plan-stage-evidence-missing.json')
        self.put('stage-blocker-history', [bad_ev_archived])
        with self.assertRaisesRegex(ValueError, 'evidence file'):
            self.load()

        self.put('stage-blocker', blocker)
        bad_base_archived, bad_base_resume = self._archive_with_resume(base, head, blocker)
        bad_obs = {**bad_base_archived['observed_git'], 'base': head}
        bad_base_archived['observed_git'] = bad_obs
        bad_base_resume['base'] = head
        orig_ev_text = ev_path.read_text()
        ev_copy = json.loads(orig_ev_text)
        ev_copy['observed_git'] = bad_obs
        ev_path.write_text(json.dumps(ev_copy))
        self.put('stage-blocker-history', [bad_base_archived])
        self.put('stage-resume', bad_base_resume)
        with self.assertRaisesRegex(ValueError, 'active source module or base'):
            self.load()
        ev_path.write_text(orig_ev_text)

        # 7) Any other missing artifact from terminal record still fails
        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker)
        self.record['artifacts']['files'].append({'path': 'execute-plan-extra.json'})
        with self.assertRaisesRegex(ValueError, 'missing source artifact.*execute-plan-extra.json'):
            self.load()

    def test_retired_reconcile_artifacts_and_unarchived_prior_blocker_guards(self):
        import stage_blockers as sb
        # 1) Valid resume-stage --from implement from modules.impl_reconcile may retire impl-reconcile/impl-handoff
        base, head, blocker, ev_path = self._setup_blocked_u1('human_decision_required')
        blocker['stage'] = 'modules.impl_reconcile'
        rec_ev_name = sb.evidence_filename('modules.impl_reconcile', 'U1', 1)
        rec_ev = json.loads(ev_path.read_text())
        rec_ev['stage'] = 'modules.impl_reconcile'
        (self.artifacts / rec_ev_name).write_text(json.dumps(rec_ev))
        blocker['evidence_file'] = str(self.artifacts / rec_ev_name)
        self.put('stage-blocker', blocker)
        self.record['artifacts']['files'].extend([
            {'path': rec_ev_name},
            {'path': 'execute-plan-impl-reconcile.json'},
            {'path': 'execute-plan-impl-handoff.json'},
        ])
        self._archive_with_resume(base, head, blocker)
        loaded = self.load()
        self.assertIsNone(loaded['blocked'])
        self.assertEqual(loaded['resumed_blocker']['evidence_file'], rec_ev_name)

        # Without a valid resume-stage (active blocker still present), missing retired files still fail.
        self.put('stage-blocker', blocker)
        with self.assertRaisesRegex(ValueError, r'missing source artifact.*execute-plan-impl-(handoff|reconcile)\.json'):
            self.load()

        # 2) Non-terminal-record source with stage-resume.prior_blocker fails closed on mismatch
        #    (cannot swallow ValueError and drop a hard blocker).
        self.record['artifacts']['files'] = [
            f for f in self.record['artifacts']['files']
            if f['path'] not in ('execute-plan-stage-blocker.json', 'execute-plan-impl-reconcile.json',
                                 'execute-plan-impl-handoff.json')
        ]
        hard_blocker, _ = self._write_blocker_state(base, head, self.module_scope(base), 'verification_failed')
        self.record['artifacts']['files'] = [
            f for f in self.record['artifacts']['files'] if f['path'] != 'execute-plan-stage-blocker.json'
        ]
        _, hard_resume = self._archive_with_resume(
            base, head, hard_blocker, note='retry', answers_decision=False,
        )
        hard_resume['dirty'] = True
        self.put('stage-resume', hard_resume)
        with self.assertRaisesRegex(ValueError, 'base/worktree mismatch'):
            self.load()

    def test_escalated_hard_blockers_stay_refused(self):
        # Escalated verification_failed / unknown_state (top-level category='human_decision_required',
        # underlying evidence file holds hard category) stays hard-blocked before & after resume.
        base, head, _, _ = self._setup_blocked_u1('human_decision_required', questions=['Keep legacy format?'])
        scope = self.module_scope(base)
        for hard in ('verification_failed', 'unknown_state'):
            with self.subTest(escalated=hard):
                blocker, ev_path = self._write_blocker_state(
                    base, head, scope, 'human_decision_required', questions=['Keep legacy format?'],
                )
                ev = json.loads(ev_path.read_text())
                ev['category'] = hard
                ev['reason'] = 'unit tests failed'
                ev_path.write_text(json.dumps(ev))
                blocker['reason'] = f'{hard}: unit tests failed'
                self.put('stage-blocker', blocker)
                data = self.load()
                self.assertEqual(data['blocked'], hard)
                self.assertIsNone(data['human_decision_blocker'])
                self._archive_with_resume(base, head, blocker, note='Use legacy format', answers_decision=True)
                self.assertEqual(self.load()['blocked'], hard)

    def test_protected_journal_edit_in_partial_module_is_refused(self):
        # Untrusted implementer modifying <name>-code-review.md alongside partial code and stopping
        # with human_decision_required is refused as protected_path (never imported as partial work).
        base_p, _, _, _ = self._setup_blocked_u1('human_decision_required', questions=['Pick A or B?'])
        (self.cwd / 'docs' / 'demo-code-review.md').write_text('# Tampered review journal\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'tamper code review journal')
        head_p = self.git(self.cwd, 'rev-parse', 'HEAD')
        blocker_p, _ = self._write_blocker_state(
            base_p, head_p, self.module_scope(base_p), 'human_decision_required', questions=['Pick A or B?'],
        )
        blocker_p['observed_git']['protected_paths'] = ['docs/demo-code-review.md']
        self.put('stage-blocker', blocker_p)
        data_p = self.load()
        self.assertEqual(data_p['blocked'], 'protected_path')
        self.assertIsNone(data_p['partial_implementation'])

        # Even if observed_git.protected_paths were cleared, base..head protected scan still rejects it.
        blocker_p['observed_git']['protected_paths'] = []
        self.put('stage-blocker', blocker_p)
        data_p2 = self.load()
        self.assertEqual(data_p2['blocked'], 'protected_path')
        self.assertIsNone(data_p2['partial_implementation'])

    def test_unanswered_human_decision_exposes_questions_while_hard_blockers_stay_refused(self):
        base, head, _, _ = self._setup_blocked_u1('human_decision_required', questions=['Use SQLite or Postgres?'])
        scope = self.module_scope(base)
        data = self.load()
        self.assertEqual(data['blocked'], 'human_decision_required')
        self.assertEqual(data['human_decision_blocker']['questions'], ['Use SQLite or Postgres?'])

        for hard in ('verification_failed', 'unknown_state'):
            with self.subTest(hard=hard):
                blocker, _ = self._write_blocker_state(base, head, scope, hard)
                data = self.load()
                self.assertEqual(data['blocked'], hard)
                self.assertIsNone(data['human_decision_blocker'])
                # Even if archived via resume-stage, hard blockers remain blocked.
                self._archive_with_resume(base, head, blocker, note='tried to bypass', answers_decision=False)
                self.assertEqual(self.load()['blocked'], hard)

        # safety_refusal stays hard-blocked even if questions are present
        self._write_blocker_state(base, head, scope, 'human_decision_required', questions=['Pick A or B?'])
        self.record['nodes'][-1]['error'] = 'safety_refusal: refused unsafe action'
        data = self.load()
        self.assertIn('safety', data['blocked'])
        self.assertIsNone(data['human_decision_blocker'])

    def test_end_to_end_real_resume_stage_and_inspect_before_and_after_plan_change(self):
        import os
        import shutil
        import adoption_run as ar
        import execute_plan as d
        import stage_diagnostics as sd

        wf_dst = self.home / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml'
        wf_dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(d.HOME / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml', wf_dst)

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        expected_branch = d.branch(Path(PLAN), self.rev)
        self.git(self.cwd, 'branch', '-m', self.branch, expected_branch)
        self.branch = expected_branch
        marker = json.loads(self.path('run').read_text())
        marker = {**marker, 'branch': self.branch}
        self.put('run', marker)

        # Record a real plan acceptance before partition/implement so the source run has a real plan_result.
        plan_ctx = {
            **marker, 'head': self.rev, 'artifacts': {'run': marker, 'plan': PLAN},
            'artifact_sha256': {k: hashlib.sha256(self.path(k).read_bytes()).hexdigest() for k in ('run', 'plan')},
            'git_mode': '100644', 'blob': self.git(self.cwd, 'rev-parse', f'{self.rev}:{PLAN}'),
            'raw_sha256': hashlib.sha256((self.cwd / PLAN).read_bytes()).hexdigest(),
        }
        decision = {'context': plan_ctx, 'reason': 'Approved initial plan', 'authorized_by': 'A',
                    'executed_by': 'B', 'execution': 'on-behalf'}
        entry = f'\n## plan @ {self.rev} — accepted_by_human\n\n    {json.dumps(decision, sort_keys=True)}\n'
        (self.cwd / 'docs/example-plan-review.md').write_text(entry)
        self.git(self.cwd, 'add', '.')
        subject = 'plan review (plan): accepted_by_human'
        self.git(self.cwd, 'commit', '-qm', subject)
        accepted = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.put('acceptance', decision)
        self.put('acceptance-commit', {
            'decision': decision, 'result': 'accepted_by_human', 'parent': self.rev,
            'subject': subject, 'tree': self.git(self.cwd, 'rev-parse', 'HEAD^{tree}'),
        })
        self.run['loop_rounds'] = [{'loop_group_path': [{'groupId': 'review_plan', 'iteration': 1}], 'nodes': [
            {'node_id': 'review_plan.plan_result', 'state': 'completed', 'output': 'accepted_by_human'},
        ]}]

        base, head, blocker, ev_path = self._setup_blocked_u1(
            'human_decision_required', questions=['Use SQLite or Postgres?'], reviewed_sha=accepted,
        )
        self.put('completed', {})

        # Create a clean destination worktree at source HEAD (unchanged plan), then revise the plan on it.
        dest_wt = self.cwd.parent / 'dest-wt'
        self.git(self.repo, 'worktree', 'add', '-q', '-b', 'dest-adopt', str(dest_wt), head)
        os.chdir(dest_wt)
        sel = dict(sources=[RUN], plan=PLAN, rev=None, to='U1:implement', run=None, route=None)
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Adopt after decision', 'execution': 'on-behalf'}
        with (patch('adoption_sources.archon', side_effect=self.archon),
              patch('adoption_run.archon', side_effect=self.archon),
              patch.object(d, 'plan_dir', return_value=Path('docs'))):
            # 1) Before resume-stage, unchanged plan: refused.
            with self.assertRaisesRegex(ValueError, 'blocked: human_decision_required'):
                ar.inspect(d, sel, auth)

            # 2) Before resume-stage, revised plan: inspect succeeds with open_questions and requires explicit auth.
            (dest_wt / PLAN).write_text((dest_wt / PLAN).read_text() + '\nDecision: use SQLite.\n')
            self.git(dest_wt, 'add', PLAN)
            self.git(dest_wt, 'commit', '-qm', 'revise plan for SQLite decision')
            dest_rev = self.git(dest_wt, 'rev-parse', 'HEAD')
            preview_no_auth = ar.inspect(d, sel, {})
            self.assertTrue(preview_no_auth['available'])
            self.assertIsNone(preview_no_auth['token'])
            self.assertEqual(preview_no_auth['open_questions'], ['Use SQLite or Postgres?'])
            preview_auth = ar.inspect(d, sel, auth)
            self.assertTrue(preview_auth['available'])
            self.assertIsNotNone(preview_auth['token'])

        # 3) Run real prepare_stage_resume TWICE in the source worktree (tests Finding #12: preserving prior_blocker).
        os.chdir(self.cwd)
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(self.artifacts), 'INPUTS_REV': self.rev}):
            with patch.object(d, 'plan_dir', return_value=Path('docs')):
                ready1 = sd.prepare_stage_resume(d, resume_from='implement', note='Use SQLite')
                ready2 = sd.prepare_stage_resume(d, resume_from='implement', note='Also index primary key')
        self.assertEqual(ready1['status'], 'ready')
        self.assertEqual(ready2['status'], 'ready')
        self.assertFalse(self.path('stage-blocker').exists())
        self.assertTrue(self.path('stage-blocker-history').exists())
        self.assertTrue(self.path('stage-resume').exists())

        # Real load_source accepts the real prepare_stage_resume archive and binds the three real files.
        loaded = self.load()
        self.assertIsNone(loaded['blocked'])
        self.assertEqual(loaded['resumed_blocker']['evidence_file'], ev_path.name)
        self.assertIn('Use SQLite', loaded['partial_implementation']['receipt']['resume_note'])
        self.assertIn('execute-plan-stage-blocker-history.json', loaded['binding']['artifacts'])
        self.assertIn('execute-plan-stage-resume.json', loaded['binding']['artifacts'])
        self.assertIn(ev_path.name, loaded['binding']['artifacts'])

        # 4) After real resume-stage: real inspect works on unchanged plan AND revised plan, and real seed runs
        #    _revalidate_sources on the non-empty source_runs.
        dest_unchanged = self.cwd.parent / 'dest-unchanged'
        self.git(self.repo, 'worktree', 'add', '-q', '-b', 'dest-unchanged', str(dest_unchanged), head)
        os.chdir(dest_unchanged)
        with (patch('adoption_sources.archon', side_effect=self.archon),
              patch('adoption_run.archon', side_effect=self.archon),
              patch.object(d, 'plan_dir', return_value=Path('docs'))):
            unchanged_preview = ar.inspect(d, sel, auth)
            self.assertTrue(unchanged_preview['available'])
            self.assertIsNotNone(unchanged_preview['token'])

        os.chdir(dest_wt)
        with (patch('adoption_sources.archon', side_effect=self.archon),
              patch('adoption_run.archon', side_effect=self.archon),
              patch.object(d, 'plan_dir', return_value=Path('docs'))):
            resumed_preview = ar.inspect(d, sel, auth)
            self.assertTrue(resumed_preview['available'])
            self.assertIsNotNone(resumed_preview['token'])
            self.assertEqual(resumed_preview['resumed_blockers'][0]['evidence_file'], ev_path.name)

            # Seed with real _revalidate_sources executing on the non-empty source_runs!
            dest_run_id = '99999999-9999-4999-8999-999999999999'
            dest_artifacts = self.cwd.parent / 'dest-artifacts'
            dest_artifacts.mkdir()
            adoption_id = 'fedcba987654fedcba987654'
            d.git('switch', '-qc', d.branch(Path(PLAN), dest_rev) + '-' + adoption_id)
            record = dict(id=adoption_id, context=resumed_preview, authorization=auth)
            with patch.dict(os.environ, {
                'ARTIFACTS_DIR': str(dest_artifacts), 'INPUTS_REV': dest_rev, 'INPUTS_PLAN': PLAN,
                'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adoption_id, 'WORKFLOW_RUN_ID': dest_run_id,
            }), patch('adoption_launch.read_record', return_value=record), patch('adoption_launch.claim_intake'):
                self.assertEqual(ar.seed(d, Path(PLAN), dest_rev, adoption_id), PLAN)
                self.assertEqual(d.load('scope')['base'], base)
                self.assertEqual(d.load('scope')['reviewed_sha'], dest_rev)
