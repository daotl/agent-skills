"""Read-only source import tests with real Git and a fake Archon observation."""
import hashlib
import json
import os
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
        for version in ['0.6.0', '0.7.0', '0.8.0', '0.9.0', '0.10.0', '0.11.0', '0.11.1', '0.11.2', '0.11.3', '0.11.4']:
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
        blocker_reason = (
            (raw_receipt.get('blocker') or {}).get('reason')
            if isinstance(raw_receipt, dict) else None
        ) or ('Need product choice' if category == 'human_decision_required' else f'{category} failure')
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
            'reason': blocker_reason,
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
            'reason': blocker_reason,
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
             'error': f'implementation blocked [{category}]: {blocker_reason}'},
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

        # 2) Evidence scope mismatch
        self.put('stage-blocker', blocker)
        archived, resume = self._archive_with_resume(base, head, blocker)
        orig_ev = ev_path.read_text()
        bad_ev = json.loads(orig_ev)
        bad_ev['module'] = 'U2'
        ev_path.write_text(json.dumps(bad_ev))
        with self.assertRaisesRegex(ValueError, 'evidence scope mismatch'):
            self.load()
        ev_path.write_text(orig_ev)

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

        # Cross-target missing artifact: target='impl_reconcile' only retires impl-handoff, not impl-reconcile or simplify.
        self.put('stage-blocker', blocker)
        self._archive_with_resume(
            base, head, blocker, target='impl_reconcile',
            resume_from='modules.impl_reconcile', resolution='resumed_impl_reconcile',
        )
        with self.assertRaisesRegex(ValueError, r'missing source artifact.*execute-plan-impl-reconcile\.json'):
            self.load()
        self.record['artifacts']['files'] = [
            f for f in self.record['artifacts']['files'] if f['path'] != 'execute-plan-impl-reconcile.json'
        ] + [{'path': 'execute-plan-simplify.json'}]
        with self.assertRaisesRegex(ValueError, r'missing source artifact.*execute-plan-simplify\.json'):
            self.load()
        self.record['artifacts']['files'] = [
            f for f in self.record['artifacts']['files'] if f['path'] != 'execute-plan-simplify.json'
        ] + [{'path': 'execute-plan-impl-reconcile.json'}]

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
        hard_resume['module'] = 'U2'
        self.put('stage-resume', hard_resume)
        with self.assertRaisesRegex(ValueError, 'module does not match'):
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

            # Pre-resume seed exercises real _revalidate_sources on the still-blocked human_decision_required source.
            pre_wt = self.cwd.parent / 'dest-preresume'
            self.git(self.repo, 'worktree', 'add', '-q', '-b', 'dest-preresume', str(pre_wt), dest_rev)
            pre_artifacts = self.cwd.parent / 'dest-preresume-artifacts'
            pre_artifacts.mkdir()
            pre_adoption_id = '1234567890abcdef12345678'
            pre_run_id = '88888888-8888-4888-8888-888888888888'
            os.chdir(pre_wt)
            d.git('switch', '-qc', d.branch(Path(PLAN), dest_rev) + '-' + pre_adoption_id)
            pre_record = dict(id=pre_adoption_id, context=preview_auth, authorization=auth)
            with patch.dict(os.environ, {
                'ARTIFACTS_DIR': str(pre_artifacts), 'INPUTS_REV': dest_rev, 'INPUTS_PLAN': PLAN,
                'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': pre_adoption_id, 'WORKFLOW_RUN_ID': pre_run_id,
            }), patch('adoption_launch.read_record', return_value=pre_record), patch('adoption_launch.claim_intake'):
                self.assertEqual(ar.seed(d, Path(PLAN), dest_rev, pre_adoption_id), PLAN)
                self.assertEqual(d.load('scope')['base'], base)
                self.assertEqual(d.load('scope')['reviewed_sha'], dest_rev)
                # Negative: _revalidate_sources rejects the still-blocked source if destination plan matches source.
                with self.assertRaisesRegex(ValueError, 'changed before adoption intake'):
                    ar._revalidate_sources(d, {**preview_auth, 'rev': head, 'destination': None}, Path(PLAN))
            os.chdir(dest_wt)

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
        resume_note = loaded['partial_implementation']['receipt']['resume_note']
        self.assertIn('Use SQLite', resume_note)
        self.assertIn('Also index primary key', resume_note)
        import implement_context as ic
        prompt_note = ic.format_adopted_partial_implement_note({
            'scope': 'U1', 'base': base, 'head': head, 'commits': [],
            'prior_receipt': loaded['partial_implementation']['receipt'],
        }, audit_head=head, reviewed_sha=dest_rev, plan_path=PLAN)
        self.assertIn('Use SQLite', prompt_note)
        self.assertIn('Also index primary key', prompt_note)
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

    def test_inherited_switch_stage_resume_without_local_history(self):
        base, head, blocker, _ = self._setup_blocked_u1('human_decision_required')
        self.path('stage-blocker').unlink()
        self.record['artifacts']['files'] = []
        resume = {
            'schema_version': 1, 'target': 'implement', 'resume_from': 'modules.implement',
            'module': 'U1', 'base': base, 'head': head, 'worktree_digest': '0' * 64,
            'dirty': False, 'commits_ahead': 2, 'changed_paths': ['part1.py', 'part2.py'],
            'prior_blocker': {
                'category': 'environment_unavailable', 'reason': 'quota hit',
                'attempt': 1, 'decision_questions': [], 'evidence_only_recovery': False,
            },
            'note': 'Retry on new provider',
        }
        self.put('stage-resume', resume)
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'modules.implement', 'state': 'failed', 'error': 'quota exhausted'},
        ]
        self.events = []

        # Positive: inherited switch stage-resume without local history loads cleanly.
        with patch('linked_run.resolve_parent_runtime', return_value=(self.home, 'switch', 'sw-1')), \
             patch('linked_run.validate_parent_chain', return_value=(None, None, {'parent_run_id': 'p1'})):
            data = self.load()
            self.assertIsNone(data['blocked'])
            self.assertIsNone(data['resumed_blocker'])

            # Unanswered human_decision_required prior_blocker stays blocked on non-decision node error.
            hd_prior = {
                'category': 'human_decision_required', 'reason': 'Choose backend',
                'attempt': 1, 'decision_questions': ['Use Redis?'], 'evidence_only_recovery': False,
            }
            self.put('stage-resume', {**resume, 'prior_blocker': hd_prior, 'answers_decision': False, 'note': ''})
            unanswered = self.load()
            self.assertEqual(unanswered['blocked'], 'human_decision_required')
            self.assertEqual(unanswered['human_decision_blocker']['questions'], ['Use Redis?'])

            # Negative: answering the human_decision_required prior_blocker unblocks adoption.
            self.put('stage-resume', {
                **resume, 'prior_blocker': hd_prior, 'answers_decision': True,
                'note': 'Use Redis', 'decision_questions': ['Use Redis?'],
            })
            self.assertIsNone(self.load()['blocked'])

            # Negative 1: inherited switch stage-resume with hard prior_blocker stays refused.
            hard_resume = {**resume, 'prior_blocker': {**resume['prior_blocker'], 'category': 'verification_failed'}}
            self.put('stage-resume', hard_resume)
            self.assertEqual(self.load()['blocked'], 'verification_failed')

            # Negative 2: switch run missing a terminal-record stage-blocker still fails closed.
            self.put('stage-resume', resume)
            self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}]
            with self.assertRaisesRegex(ValueError, 'missing source artifact.*stage-blocker'):
                self.load()

        # Negative 3: non-switch run with prior_blocker and no local history still fails closed.
        self.record['artifacts']['files'] = []
        with self.assertRaisesRegex(ValueError, 'missing source artifact.*stage-blocker'):
            self.load()

    def test_chained_partial_adoption_uses_audit_commit_and_rejects_post_audit_protected_edits(self):
        self.version('0.11.3')
        historical = self.record_partition()
        hist_base = historical['partition_sha']
        (self.cwd / 'part1.py').write_text('a = 1\n')
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 1 before revision')

        # Revise the plan before adoption audit.
        (self.cwd / PLAN).write_text((self.cwd / PLAN).read_text() + '\nDecision: revise U1.\n')
        self.git(self.cwd, 'add', PLAN)
        self.git(self.cwd, 'commit', '-qm', 'revise plan')
        approved = self.git(self.cwd, 'rev-parse', 'HEAD')

        aid = 'abcdef123456abcdef123456'
        code, journal = wc.plan_journal_paths(PLAN)
        entry = f'\n## Adopt prior run progress {aid}\n\n- adopted partial U1\n'
        prefix = (self.cwd / journal).read_bytes() + entry.encode()
        state = pm.initial_state(PLAN, RUN, approved, approved, code.name, historical['modules'], prefix)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(state).encode())
        (self.cwd / code).write_text(entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')

        # New partial commit after audit.
        (self.cwd / 'part2.py').write_text('b = 2\n')
        self.git(self.cwd, 'add', 'part2.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 2 after audit')
        head = self.git(self.cwd, 'rev-parse', 'HEAD')

        self.rev = approved
        self.run['metadata']['inputs'].update(rev=approved, adoption=aid)
        marker = json.loads(self.path('run').read_text())
        self.put('run', {**marker, 'rev': approved})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': {'scope': 'U1', 'base': hist_base},
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': approved, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': historical['modules']})
        self.put('modules-state', state)
        scope = self.module_scope(hist_base, reviewed_sha=approved)
        self.put('scope', scope)
        self._write_blocker_state(hist_base, head, scope, 'human_decision_required', questions=['Keep v2 API?'])
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=approved, context={
            'partition': historical, 'completed': {}, 'skipped': {},
            'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
            'active': {'scope': 'U1', 'base': hist_base}, 'require_independent_peer': False,
        })

        with patch('adoption_launch.inspect_record', return_value=record), \
             patch('adoption_launch._proofs', return_value=RUN):
            # Positive: audit journal commits do NOT trigger protected_path; partial work is preserved.
            loaded = self.load()
            self.assertEqual(loaded['blocked'], 'human_decision_required')
            self.assertIsNotNone(loaded['partial_implementation'])
            self.assertEqual(loaded['partial_implementation']['base'], hist_base)
            self.assertEqual(loaded['partial_implementation']['head'], head)

            # Negative: post-audit edit to a protected journal file is refused as protected_path.
            (self.cwd / code).write_text((self.cwd / code).read_text() + '\n# untrusted edit\n')
            self.git(self.cwd, 'add', str(code))
            self.git(self.cwd, 'commit', '-qm', 'untrusted journal edit')
            bad_head = self.git(self.cwd, 'rev-parse', 'HEAD')
            self._write_blocker_state(hist_base, bad_head, scope, 'human_decision_required', questions=['Keep v2 API?'])
            self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
            rejected = self.load()
            self.assertEqual(rejected['blocked'], 'protected_path')
            self.assertIsNone(rejected['partial_implementation'])

            # Negative 2: pre-audit non-excluded protected path (has_protected) also returns protected_path.
            (self.cwd / 'docs/unrelated-protected.md').write_text('should not be modified\n')
            self.git(self.cwd, 'add', 'docs/unrelated-protected.md')
            self.git(self.cwd, 'commit', '-qm', 'unrelated protected edit before audit')
            pre_rev = self.git(self.cwd, 'rev-parse', 'HEAD')
            # Move audit forward on top of pre_rev so git.paths(audit, head) is clean while base..head has unrelated protected edit.
            (self.cwd / code).write_text((self.cwd / code).read_text() + '\n')
            self.git(self.cwd, 'add', str(code))
            self.git(self.cwd, 'commit', '-qm', 'bump audit')
            fake_audit = self.git(self.cwd, 'rev-parse', 'HEAD')
            from adoption_sources import _Git, _partial_implementation
            part_val, part_err = _partial_implementation(
                _Git(self.cwd), Path(PLAN), fake_audit, scope, None, None,
                {'adoption': {'audit': fake_audit}}, {**record, 'rev': pre_rev}, None,
                partition={'historical_base': hist_base, 'partition_sha': fake_audit},
            )
            self.assertIsNone(part_val)
            self.assertEqual(part_err, 'protected_path')

    def test_pre_partition_resumed_blockers_handle_recorded_and_null_base(self):
        import os
        import execute_plan as d
        import stage_blockers as sb

        self.version('0.11.3')
        # Positive 1: record_stage_blocker records non-null base for review_plan and size_modules.
        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.cwd)
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(self.artifacts), 'INPUTS_REV': self.rev}), \
             patch.object(d, 'plan_dir', return_value=Path('docs')):
            rec_plan = sb.record_stage_blocker(
                d, stage='review_plan.plan_review', category='human_decision_required',
                reason='Clarify scope', questions=['Keep feature X?'],
            )
            self.assertEqual(rec_plan['observed_git']['base'], self.rev)
            rec_size = sb.record_stage_blocker(
                d, stage='size_modules', category='human_decision_required',
                reason='Split U1?', questions=['Split U1?'],
            )
            self.assertEqual(rec_size['observed_git']['base'], self.rev)

        # Positive 2: historical archived review_plan.* and size_modules blockers with observed_git.base=None load cleanly.
        for stage_name, mod_name, target_name, res_from, res_label in (
            ('review_plan.plan_review', 'plan', 'plan_review', 'review_plan.plan_review', 'resumed_plan_review'),
            ('size_modules', 'partition', 'size_modules', 'size_modules', 'resumed_size_modules'),
        ):
            with self.subTest(stage=stage_name):
                ev_name = sb.evidence_filename(stage_name, mod_name, 1)
                ev_path = self.artifacts / ev_name
                obs = {'head': self.rev, 'base': None, 'dirty': False, 'commits_ahead': None,
                       'changed_paths': [], 'protected_paths': []}
                ev_path.write_text(json.dumps({
                    'schema_version': 1, 'stage': stage_name, 'module': mod_name, 'attempt': 1,
                    'category': 'human_decision_required', 'reason': 'Clarify?', 'observed_git': obs,
                }))
                archived = {
                    'schema_version': 1, 'status': 'blocked', 'category': 'human_decision_required',
                    'stage': stage_name, 'module': mod_name, 'attempt': 1, 'reason': 'Clarify?',
                    'decision_questions': ['Clarify?'], 'resolution': res_label,
                    'observed_git': obs, 'evidence_file': str(ev_path),
                }
                resume = {
                    'schema_version': 1, 'target': target_name, 'resume_from': res_from,
                    'module': mod_name, 'base': self.rev, 'head': self.rev,
                    'worktree_digest': '0' * 64, 'dirty': False, 'commits_ahead': 0, 'changed_paths': [],
                    'prior_blocker': {'category': 'human_decision_required', 'reason': 'Clarify?',
                                      'attempt': 1, 'decision_questions': ['Clarify?']},
                    'note': 'Proceed as planned', 'answers_decision': True, 'decision_questions': ['Clarify?'],
                }
                self.path('stage-blocker').unlink(missing_ok=True)
                self.put('stage-blocker-history', [archived])
                self.put('stage-resume', resume)
                self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}, {'path': ev_name}]
                self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
                loaded = self.load()
                self.assertIsNone(loaded['blocked'])
                self.assertEqual(loaded['resumed_blocker']['evidence_file'], ev_name)

                # Negative: mismatched resume base is rejected.
                bad_resume = {**resume, 'base': '0' * 40}
                self.put('stage-resume', bad_resume)
                with self.assertRaises(ValueError):
                    self.load()

        # Negative: module-stage archived blocker with null observed_git.base still fails closed.
        base, head, blocker, _ = self._setup_blocked_u1('human_decision_required')
        blocker['observed_git']['base'] = None
        self._archive_with_resume(base, head, blocker)
        with self.assertRaisesRegex(ValueError, 'base mismatch'):
            self.load()

    def test_chained_plan_revision_changed_synthesizes_plan_result(self):
        import adoption_ledger as ledger
        import execute_plan as d

        self.version('0.11.3')
        historical = self.record_partition()
        approved = historical['partition_sha']
        aid = 'abcdef123456abcdef123456'
        code, journal = wc.plan_journal_paths(PLAN)
        entry = f'\n## Adopt prior run progress {aid}\n\n- adopted revised plan\n'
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
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': approved, 'partition_sha': audit, 'historical_base': approved,
                               'modules': historical['modules']})
        self.put('modules-state', state)
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Approved revised plan', 'execution': 'on-behalf'}
        record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=approved, authorization=auth, context={
            'partition': historical, 'completed': {}, 'skipped': {},
            'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
            'active': None, 'require_independent_peer': False,
            'authorization_reasons': ['plan_revision_changed'],
        })

        with patch('adoption_launch.inspect_record', return_value=record), \
             patch('adoption_launch._proofs', return_value=RUN):
            # Positive: synthesizes accepted_by_human plan_result and select_prefix accepts it.
            loaded = self.load()
            self.assertEqual(loaded['plan_result'], {
                'outcome': 'accepted_by_human', 'head': approved, 'attribution': auth,
            })
            orig_cwd = Path.cwd()
            self.addCleanup(os.chdir, orig_cwd)
            os.chdir(self.cwd)
            with patch.object(d, 'plan_dir', return_value=Path('docs')):
                selected = ledger.select_prefix(d, Path(PLAN), audit, [loaded], 'plan:accepted')
            self.assertEqual(selected['plan_result']['boundary'], 'plan:accepted')

            # Negative: without plan_revision_changed in authorization_reasons, plan_result stays None.
            record['context']['authorization_reasons'] = []
            self.assertIsNone(self.load()['plan_result'])

    def test_post_resume_commits_before_gate_are_loadable_without_dropping_hard_blockers(self):
        base, h1, blocker, _ = self._setup_blocked_u1('human_decision_required', questions=['Use SQLite?'])
        self._archive_with_resume(base, h1, blocker, note='Use SQLite', answers_decision=True)
        # New clean commit H2 made by resumed implementer before impl_verified ran.
        (self.cwd / 'part3.py').write_text('c = 3\n')
        self.git(self.cwd, 'add', 'part3.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 3 after resume')
        h2 = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.record['artifacts']['files'] = []
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'modules.implement', 'state': 'cancelled', 'error': 'cancelled'},
        ]

        # Positive: consumed stage-resume at strict ancestor H1 does not crash load_source.
        loaded = self.load()
        self.assertIsNone(loaded['blocked'])
        self.assertEqual(loaded['partial_implementation']['head'], h2)

        # Negative 1: hard prior_blocker never cleared by gate still blocks adoption.
        resume = json.loads(self.path('stage-resume').read_text())
        self.put('stage-resume', {**resume, 'prior_blocker': {**resume['prior_blocker'], 'category': 'verification_failed'}})
        self.assertEqual(self.load()['blocked'], 'verification_failed')

        # Negative 2: unrelated commit (not an ancestor of H2) fails closed.
        self.put('stage-resume', {**resume, 'head': '0' * 40})
        with self.assertRaisesRegex(ValueError, 'HEAD'):
            self.load()

        # Negative 3: missing terminal-record artifact still fails closed even when H1 < H2.
        self.put('stage-resume', resume)
        self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}]
        with self.assertRaisesRegex(ValueError, 'HEAD'):
            self.load()

    def test_prepare_stage_resume_does_not_carry_prior_blocker_across_scene_change(self):
        import execute_plan as d
        import stage_diagnostics as sd

        expected_branch = d.branch(Path(PLAN), self.rev)
        self.git(self.cwd, 'branch', '-m', self.branch, expected_branch)
        self.branch = expected_branch
        marker = json.loads(self.path('run').read_text())
        self.put('run', {**marker, 'branch': self.branch})

        base, h1, _, _ = self._setup_blocked_u1('human_decision_required', questions=['Use SQLite?'])
        self.put('completed', {})
        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.cwd)
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(self.artifacts), 'INPUTS_REV': self.rev}), \
             patch.object(d, 'plan_dir', return_value=Path('docs')):
            sd.prepare_stage_resume(d, resume_from='implement', note='Use SQLite')
            first = json.loads(self.path('stage-resume').read_text())
            self.assertIsInstance(first.get('prior_blocker'), dict)

            # Advance HEAD so (target, module, base, head) no longer matches raw_prev_resume.
            (self.cwd / 'part3.py').write_text('c = 3\n')
            self.git(self.cwd, 'add', 'part3.py')
            self.git(self.cwd, 'commit', '-qm', 'new commit changes scene HEAD')
            sd.prepare_stage_resume(d, resume_from='implement', note='Continue on new HEAD')
            second = json.loads(self.path('stage-resume').read_text())
            self.assertIsNone(second.get('prior_blocker'))

    def test_escalated_hard_blockers_stay_refused_after_post_resume_commit_and_switch(self):
        import execute_plan as d
        import stage_diagnostics as sd

        expected_branch = d.branch(Path(PLAN), self.rev)
        self.git(self.cwd, 'branch', '-m', self.branch, expected_branch)
        self.branch = expected_branch
        marker = json.loads(self.path('run').read_text())
        self.put('run', {**marker, 'branch': self.branch})

        base, h1, blocker, ev_path = self._setup_blocked_u1(
            'human_decision_required', questions=['Keep legacy format?'],
        )
        self.put('completed', {})
        ev = json.loads(ev_path.read_text())
        ev['category'] = 'unknown_state'
        ev['reason'] = 'receipt schema failed'
        ev_path.write_text(json.dumps(ev))
        blocker['reason'] = 'unknown_state: receipt schema failed'
        self.put('stage-blocker', blocker)

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.cwd)
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(self.artifacts), 'INPUTS_REV': self.rev}), \
             patch.object(d, 'plan_dir', return_value=Path('docs')):
            sd.prepare_stage_resume(d, resume_from='implement', note='Keep legacy format')

        resume = json.loads(self.path('stage-resume').read_text())
        self.assertEqual(resume['prior_blocker']['category'], 'human_decision_required')
        self.assertEqual(resume['prior_blocker']['evidence_category'], 'unknown_state')

        # 1) Switched child without local history still refuses via prior_blocker.evidence_category.
        saved_history = self.path('stage-blocker-history').read_text()
        self.path('stage-blocker-history').unlink()
        self.record['artifacts']['files'] = []
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'modules.implement', 'state': 'failed', 'error': 'quota exhausted'},
        ]
        self.events = []
        with patch('linked_run.resolve_parent_runtime', return_value=(self.home, 'switch', 'sw-esc')), \
             patch('linked_run.validate_parent_chain', return_value=(None, None, {'parent_run_id': 'p1'})):
            self.assertEqual(self.load()['blocked'], 'unknown_state')

        # 2) Post-resume commit H2 before gate stays refused (with and without prior_blocker.evidence_category).
        self.path('stage-blocker-history').write_text(saved_history)
        (self.cwd / 'part3.py').write_text('c = 3\n')
        self.git(self.cwd, 'add', 'part3.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 3 after escalated resume')
        self.assertEqual(self.load()['blocked'], 'unknown_state')

        # Legacy runtime without evidence_category on prior_blocker still refuses via history[-1].
        legacy_resume = {**resume, 'prior_blocker': {k: v for k, v in resume['prior_blocker'].items() if k != 'evidence_category'}}
        self.put('stage-resume', legacy_resume)
        self.assertEqual(self.load()['blocked'], 'unknown_state')

    def test_impl_reconcile_to_implement_fallback_preserves_prior_blocker_and_resolution(self):
        import execute_plan as d
        import stage_blockers as sb
        import stage_diagnostics as sd

        expected_branch = d.branch(Path(PLAN), self.rev)
        self.git(self.cwd, 'branch', '-m', self.branch, expected_branch)
        self.branch = expected_branch
        marker = json.loads(self.path('run').read_text())
        self.put('run', {**marker, 'branch': self.branch})

        base, head, blocker, ev_path = self._setup_blocked_u1(
            'human_decision_required', questions=['Use JSON?'],
        )
        self.put('completed', {})
        rec_ev_name = sb.evidence_filename('modules.impl_reconcile', 'U1', 1)
        rec_ev = json.loads(ev_path.read_text())
        rec_ev['stage'] = 'modules.impl_reconcile'
        (self.artifacts / rec_ev_name).write_text(json.dumps(rec_ev))
        blocker['stage'] = 'modules.impl_reconcile'
        blocker['resume_from'] = 'modules.impl_reconcile'
        blocker['evidence_file'] = str(self.artifacts / rec_ev_name)
        self.put('stage-blocker', blocker)
        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.cwd)
        import simplify_gates as simp_g
        prior_handoff = simp_g.resolve_coverage({
            'scope': 'U1', 'base': base, 'impl_head': head,
            'proof_tests': [], 'settled_decision_conflicts': [], 'simplified_through': None,
        })
        self.put('impl-reconcile', {
            'scope': 'U1', 'base': base, 'prior_head': head, 'prior_skills': [],
            'prior_handoff': prior_handoff,
            'prior_receipt': {'status': 'complete', 'not_published': True, 'blocker': None, 'verification': 'ok'},
        })
        self.record['artifacts']['files'] = [
            {'path': 'execute-plan-stage-blocker.json'},
            {'path': rec_ev_name},
            {'path': 'execute-plan-impl-reconcile.json'},
        ]

        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(self.artifacts), 'INPUTS_REV': self.rev}), \
             patch.object(d, 'plan_dir', return_value=Path('docs')):
            sd.prepare_stage_resume(d, resume_from='impl_reconcile', note='Use JSON')
            sd.prepare_stage_resume(d, resume_from='implement', note='Fallback to full implement')

        resume = json.loads(self.path('stage-resume').read_text())
        self.assertEqual(resume['target'], 'implement')
        self.assertIsInstance(resume.get('prior_blocker'), dict)
        self.assertEqual(resume['prior_blocker']['category'], 'human_decision_required')

        # Positive: legitimate human_decision_required fallback loads cleanly.
        loaded = self.load()
        self.assertIsNone(loaded['blocked'])
        self.assertEqual(loaded['resumed_blocker']['archived']['resolution'], 'resumed_impl_reconcile')
        self.assertIsNone(loaded['implementation'])
        self.assertIsNotNone(loaded['partial_implementation'])

        # Negative 1: hard blocker on impl_reconcile -> implement fallback stays refused (even without missing terminal files).
        self.record['artifacts']['files'] = []
        rec_ev['category'] = 'verification_failed'
        (self.artifacts / rec_ev_name).write_text(json.dumps(rec_ev))
        self.assertEqual(self.load()['blocked'], 'verification_failed')

        # Negative 2: mismatched target (simplify with resumed_impl_reconcile) still fails closed.
        rec_ev['category'] = 'human_decision_required'
        (self.artifacts / rec_ev_name).write_text(json.dumps(rec_ev))
        self.put('stage-resume', {**resume, 'target': 'simplify', 'resume_from': 'modules.simplify'})
        with self.assertRaisesRegex(ValueError, 'stage does not match|resolution'):
            self.load()

    def test_second_resume_stage_after_new_commit_cannot_launder_hard_blocker(self):
        import execute_plan as d
        import stage_diagnostics as sd

        expected_branch = d.branch(Path(PLAN), self.rev)
        self.git(self.cwd, 'branch', '-m', self.branch, expected_branch)
        self.branch = expected_branch
        marker = json.loads(self.path('run').read_text())
        self.put('run', {**marker, 'branch': self.branch})

        complete_receipt = {
            'status': 'complete', 'not_published': True, 'blocker': None,
            'verification': 'local check passed', 'skills': [],
        }
        base, h1, blocker, _ = self._setup_blocked_u1('verification_failed', receipt=complete_receipt)
        self.put('completed', {})
        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        os.chdir(self.cwd)
        with patch.dict(os.environ, {'ARTIFACTS_DIR': str(self.artifacts), 'INPUTS_REV': self.rev}), \
             patch.object(d, 'plan_dir', return_value=Path('docs')):
            sd.prepare_stage_resume(d, resume_from='implement', note='Fix failing test')
            (self.cwd / 'part3.py').write_text('c = 3\n')
            self.git(self.cwd, 'add', 'part3.py')
            self.git(self.cwd, 'commit', '-qm', 'U1 part 3 before gate')
            h2 = self.git(self.cwd, 'rev-parse', 'HEAD')
            # Second resume-stage at H2 clears prior_blocker to None.
            sd.prepare_stage_resume(d, resume_from='implement', note='Retry at H2')

        self.assertIsNone(json.loads(self.path('stage-resume').read_text()).get('prior_blocker'))
        self.record['artifacts']['files'] = []
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'modules.implement', 'state': 'cancelled', 'error': 'cancelled'},
        ]
        # Positive: unsuperseded verification_failed in stage-blocker-history[-1] is STILL refused.
        self.assertEqual(self.load()['blocked'], 'verification_failed')

        # Negative (legitimate superseding): once impl-verified passes at H2, prior verification_failed is superseded.
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.put('impl-verified', ['U1', base, h2])
        self.put('verification', {'scope': 'U1', 'base': base, 'sha': h2, 'driver': ['git diff --check']})
        self.run['loop_rounds'][0]['nodes'].append({'node_id': 'modules.impl_verified', 'state': 'completed', 'output': 'impl-verified'})
        self.events.append({
            'event_type': 'node_completed', 'step_name': 'modules.impl_verified', 'id': 'ev-verified',
            'workflow_run_id': RUN, 'event_order': 2,
            'data': {'node_output': 'impl-verified', 'invocation': {'loopPath': loop},
                     'attempt': {'id': 'att2', 'checkoutStart': {
                         'kind': 'git', 'commit': h2,
                         'tree': self.git(self.cwd, 'rev-parse', f'{h2}^{{tree}}'),
                         'worktree': {'status': 'clean'},
                     }}},
        })
        self.assertIsNone(self.load()['blocked'])

    def test_settled_decision_conflicts_blocker_path_in_implementation_delivery(self):
        conflict_receipt = {
            'status': 'complete', 'not_published': True, 'blocker': None,
            'verification': 'implemented with conflict', 'skills': [],
            'handoff': {
                'settled_decision_conflicts': [
                    {'decision': 'Use SQLite', 'evidence': 'Schema needs JSONB', 'routing': 'blocker'},
                ],
            },
        }
        base, head, blocker, _ = self._setup_blocked_u1(
            'human_decision_required', questions=['Use SQLite: Schema needs JSONB'], receipt=conflict_receipt,
        )
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.events.append({
            'event_type': 'node_failed', 'step_name': 'modules.impl_verified', 'id': 'ev2',
            'workflow_run_id': RUN, 'event_order': 2,
            'data': {'node_output': None, 'invocation': {'loopPath': loop},
                     'attempt': {'id': 'att2', 'checkoutStart': {
                         'kind': 'git', 'commit': head,
                         'tree': self.git(self.cwd, 'rev-parse', f'{head}^{{tree}}'),
                         'worktree': {'status': 'clean'},
                     }}},
        })
        # Clear stage-blocker so _implementation_delivery's own conflict check is exercised directly.
        self.path('stage-blocker').unlink()
        self.record['artifacts']['files'] = []
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
        ]
        # Before resume-stage: blocked with human_decision_required and conflict question exposed.
        before = self.load()
        self.assertIsNone(before['implementation'])
        self.assertEqual(before['blocked'], 'human_decision_required')
        self.assertEqual(before['human_decision_blocker']['questions'], ['Use SQLite: Schema needs JSONB'])

        # After resume-stage answering the conflict question: unblocked.
        self.put('stage-blocker', blocker)
        self._archive_with_resume(base, head, blocker, note='Switch to Postgres', answers_decision=True)
        after = self.load()
        self.assertIsNone(after['blocked'])
        self.assertIsNone(after['implementation'])

        # Negative: proceeded-and-flagged (non-blocker) conflict does NOT trigger human_decision_required.
        flagged_receipt = {
            **conflict_receipt,
            'handoff': {'settled_decision_conflicts': [
                {'decision': 'Use SQLite', 'evidence': 'Minor note', 'routing': 'proceeded-and-flagged'},
            ]},
        }
        self.path('stage-blocker-history').unlink()
        self.path('stage-resume').unlink()
        self.events[0]['data']['node_output'] = json.dumps(flagged_receipt)
        flagged = self.load()
        self.assertIsNone(flagged['blocked'])
        self.assertEqual(flagged['implementation']['head'], head)

    def test_answered_human_decision_note_survives_post_resume_commit_switch_and_second_question(self):
        base, h1, blocker, _ = self._setup_blocked_u1('human_decision_required', questions=['Use SQLite?'])
        self._archive_with_resume(base, h1, blocker, note='Use SQLite', answers_decision=True)

        # 1) Post-resume commit H2 (strict-ancestor stage-resume): resume_note still reaches partial_implementation.
        (self.cwd / 'part3.py').write_text('c = 3\n')
        self.git(self.cwd, 'add', 'part3.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 3 after resume')
        h2 = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.record['artifacts']['files'] = []
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'modules.implement', 'state': 'cancelled', 'error': 'cancelled'},
        ]
        post_commit = self.load()
        self.assertIsNone(post_commit['blocked'])
        self.assertEqual(post_commit['partial_implementation']['receipt']['resume_note'], 'Use SQLite')

        # 2) Switched child without local history: resume_note still reaches partial_implementation.
        self.path('stage-blocker-history').unlink()
        with patch('linked_run.resolve_parent_runtime', return_value=(self.home, 'switch', 'sw-note')), \
             patch('linked_run.validate_parent_chain', return_value=(None, None, {'parent_run_id': 'p1'})):
            switched = self.load()
            self.assertIsNone(switched['blocked'])
            self.assertEqual(switched['partial_implementation']['receipt']['resume_note'], 'Use SQLite')

        # 3) Second human_decision_required stop (Q1 answer moved into active_blocker['instructions']):
        #    Q1 answer is preserved in resume_note alongside Q2 in decision_questions.
        blocker2, _ = self._write_blocker_state(
            base, h2, self.module_scope(base), 'human_decision_required', questions=['Enable WAL mode?'],
        )
        blocker2['instructions'] = {
            'target': 'implement', 'module': 'U1', 'base': base, 'head': h1,
            'note': 'Use SQLite', 'answers_decision': True, 'decision_questions': ['Use SQLite?'],
        }
        self.put('stage-blocker', blocker2)
        second_stop = self.load()
        self.assertEqual(second_stop['blocked'], 'human_decision_required')
        self.assertEqual(second_stop['partial_implementation']['receipt']['resume_note'], 'Use SQLite')
        self.assertIn('Enable WAL mode?', second_stop['partial_implementation']['receipt']['decision_questions'])

        # Negative: instructions for a different module or non-ancestor head do NOT leak into resume_note.
        blocker2['instructions'] = {**blocker2['instructions'], 'head': '0' * 40}
        self.put('stage-blocker', blocker2)
        self.assertIsNone(self.load()['partial_implementation']['receipt']['resume_note'])

    def test_post_verify_and_reconcile_stops_still_expose_partial_implementation(self):
        complete_receipt = {
            'status': 'complete', 'not_published': True, 'blocker': None,
            'verification': 'implemented U1', 'done': ['Wrote part1 and part2'], 'todo': [], 'skills': [],
        }
        base, head, blocker, _ = self._setup_blocked_u1(
            'human_decision_required', questions=['Keep v1 behavior?'], receipt=complete_receipt,
        )
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.events.append({
            'event_type': 'node_completed', 'step_name': 'modules.impl_verified', 'id': 'ev-iv',
            'workflow_run_id': RUN, 'event_order': 2,
            'data': {'node_output': 'reconcile', 'invocation': {'loopPath': loop},
                     'attempt': {'id': 'att2', 'checkoutStart': {
                         'kind': 'git', 'commit': head,
                         'tree': self.git(self.cwd, 'rev-parse', f'{head}^{{tree}}'),
                         'worktree': {'status': 'clean'},
                     }}},
        })
        self.run['loop_rounds'][0]['nodes'].append({'node_id': 'modules.impl_verified', 'state': 'completed', 'output': 'reconcile'})

        # 1) Active impl_reconcile state suppresses implementation delivery and exposes partial_implementation.
        self.put('impl-reconcile', {'scope': 'U1', 'base': base, 'prior_head': head})
        rec_data = self.load()
        self.assertIsNone(rec_data['implementation'])
        self.assertIsNotNone(rec_data['partial_implementation'])
        self.assertEqual(rec_data['partial_implementation']['base'], base)
        self.assertEqual(rec_data['partial_implementation']['head'], head)
        self.path('impl-reconcile').unlink()

        # Negative: completed impl_verified with output='impl-verified' but missing artifact still fails closed.
        self.events[-1]['data']['node_output'] = 'impl-verified'
        self.run['loop_rounds'][0]['nodes'][-1]['output'] = 'impl-verified'
        with self.assertRaisesRegex(ValueError, 'missing source impl-verified gate artifact'):
            self.load()

        # 2) Post-verify stop during modules.simplify still exposes partial_implementation with latest implement done/todo.
        self.put('impl-verified', ['U1', base, head])
        self.put('verification', {'scope': 'U1', 'base': base, 'sha': head, 'driver': ['git diff --check']})
        blocker['stage'] = 'modules.simplify'
        blocker['raw_receipt'] = {'status': 'blocked', 'blocker': {'category': 'human_decision_required', 'reason': 'Clarify refactor'}}
        self.put('stage-blocker', blocker)
        simp_data = self.load()
        self.assertEqual(simp_data['blocked'], 'human_decision_required')
        self.assertIsNotNone(simp_data['partial_implementation'])
        self.assertEqual(simp_data['partial_implementation']['receipt']['done'], ['Wrote part1 and part2'])
        self.assertIn('Keep v1 behavior?', simp_data['partial_implementation']['receipt']['decision_questions'])

    def test_unsuperseded_resumed_hard_blocker_stage_families_and_review_ancestry(self):
        from adoption_sources import _Git, _unsuperseded_resumed_hard_blocker

        git = _Git(self.cwd)
        partition = self.record_partition()
        base = partition['partition_sha']
        (self.cwd / 'u1.py').write_text('x = 1\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 impl')
        h1 = self.git(self.cwd, 'rev-parse', 'HEAD')
        (self.cwd / 'u1.py').write_text('x = 2\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 round 1 fix')
        h2 = self.git(self.cwd, 'rev-parse', 'HEAD')
        (self.cwd / 'u1.py').write_text('x = 3\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 round 2 stop')
        h3 = self.git(self.cwd, 'rev-parse', 'HEAD')
        (self.cwd / 'u1.py').write_text('x = 4\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 round 3 fix')
        h4 = self.git(self.cwd, 'rev-parse', 'HEAD')
        scope = self.module_scope(base)

        def history_art(stage, mod, obs_base, obs_head, *, resolution='resumed_implement', category='verification_failed'):
            return {
                'stage-blocker-history': [{
                    'status': 'blocked', 'category': category, 'stage': stage, 'module': mod,
                    'resolution': resolution, 'observed_git': {'base': obs_base, 'head': obs_head},
                }],
            }

        # 1) review_plan.*
        rp = history_art('review_plan.plan_review', 'plan', None, self.rev, resolution='resumed_plan_review')
        self.assertEqual(_unsuperseded_resumed_hard_blocker(rp, git=git), 'verification_failed')
        self.assertIsNone(_unsuperseded_resumed_hard_blocker(rp, plan_result={'outcome': 'clean'}, git=git))

        # 2) size_modules / partition
        sm = history_art('size_modules', 'partition', None, self.rev, resolution='resumed_size_modules')
        self.assertEqual(_unsuperseded_resumed_hard_blocker(sm, git=git), 'verification_failed')
        self.assertIsNone(_unsuperseded_resumed_hard_blocker(sm, partition=partition, git=git))

        # 3) modules.simplify* / modules.verified
        for stage in ('modules.simplify', 'modules.simplify_verified', 'modules.verified'):
            art = history_art(stage, 'U1', base, h1, resolution='resumed_simplify')
            self.assertEqual(_unsuperseded_resumed_hard_blocker(art, scope=scope, git=git), 'verification_failed')
            self.assertIsNone(_unsuperseded_resumed_hard_blocker(
                {**art, 'verified': ['U1', base, h1]}, scope=scope, git=git,
            ))

        # 4) .code_review / .fix_code: earlier fixed round commit H2 must NOT supersede later hard blocker at H3.
        cr = history_art('modules.review_code.fix_code', 'U1', base, h3, resolution='resumed_fix_code')
        earlier_review = [{'scope': 'U1', 'base': base, 'outcome': 'fixed', 'commit': h2}]
        self.assertEqual(
            _unsuperseded_resumed_hard_blocker(cr, scope=scope, reviews=earlier_review, git=git),
            'verification_failed',
        )
        # Missing git fails closed even when a strict descendant review exists.
        later_review = [{'scope': 'U1', 'base': base, 'outcome': 'fixed', 'commit': h4}]
        self.assertEqual(
            _unsuperseded_resumed_hard_blocker(cr, scope=scope, reviews=later_review, git=None),
            'verification_failed',
        )
        # Strict descendant clean/fixed review commit H4 DOES supersede hard blocker at H3.
        self.assertIsNone(
            _unsuperseded_resumed_hard_blocker(cr, scope=scope, reviews=later_review, git=git),
        )

        # 4b) code_review unknown_state at H3 IS superseded by corroborated findings + matching fix-receipt at H3,
        #     while fix_code hard blocker at H3 is NOT superseded by fix-receipt alone.
        findings_report = {'findings': ['fix edge case'], 'coverage_complete': True}
        findings_review = [{'scope': 'U1', 'base': base, 'reviewed': h3, 'outcome': 'findings',
                            'commit': None, 'report': findings_report}]
        fix_receipt = {'scope': 'U1', 'base': base, 'sha': h3, 'report': findings_report}
        cr_rev = history_art('modules.review_code.code_receipt', 'U1', base, h3,
                             resolution='resumed_review', category='unknown_state')
        self.assertIsNone(
            _unsuperseded_resumed_hard_blocker({**cr_rev, 'fix-receipt': fix_receipt},
                                               scope=scope, reviews=findings_review, git=git),
        )
        # Negative: missing or mismatched fix-receipt leaves code_review unknown_state blocked.
        self.assertEqual(
            _unsuperseded_resumed_hard_blocker(cr_rev, scope=scope, reviews=findings_review, git=git),
            'unknown_state',
        )
        self.assertEqual(
            _unsuperseded_resumed_hard_blocker(
                {**cr_rev, 'fix-receipt': {**fix_receipt, 'report': {'findings': ['other']}}},
                scope=scope, reviews=findings_review, git=git,
            ),
            'unknown_state',
        )
        # Negative: fix_code hard blocker is NOT superseded by findings + fix-receipt at H3.
        self.assertEqual(
            _unsuperseded_resumed_hard_blocker({**cr, 'fix-receipt': fix_receipt},
                                               scope=scope, reviews=findings_review, git=git),
            'verification_failed',
        )

        # 5) scope=None fallback (matches stage-resume module + head; clears when mismatched).
        no_scope = {
            **history_art('modules.implement', 'U1', base, h1),
            'stage-resume': {'module': 'U1', 'head': h1},
        }
        self.assertEqual(_unsuperseded_resumed_hard_blocker(no_scope, scope=None, git=git), 'verification_failed')
        no_scope['stage-resume'] = {'module': 'U1', 'head': h2}
        self.assertIsNone(_unsuperseded_resumed_hard_blocker(no_scope, scope=None, git=git))

    def test_partial_implementation_allows_inherited_and_landed_review_commits_only(self):
        self.version('0.11.3')
        partition = self.record_partition()
        base = partition['partition_sha']
        scope = self.module_scope(base)
        (self.cwd / 'part1.py').write_text('a = 1\n')
        self.git(self.cwd, 'add', 'part1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 impl')
        impl_head = self.git(self.cwd, 'rev-parse', 'HEAD')
        code, _ = wc.plan_journal_paths(PLAN)
        (self.cwd / 'part1.py').write_text('a = 2\n')
        (self.cwd / code).write_text(f'\n## U1 @ {impl_head}\n\n- fixed finding\n')
        self.git(self.cwd, 'add', 'part1.py', str(code))
        self.git(self.cwd, 'commit', '-qm', 'code review (U1): apply findings')
        fix_commit = self.git(self.cwd, 'rev-parse', 'HEAD')
        fix_tree = self.git(self.cwd, 'rev-parse', f'{fix_commit}^{{tree}}')

        # Case A: Continuation child inheriting verified=[U1, base, fix_commit] from its parent run.
        parent_run = '11111111-1111-4111-8111-111111111111'
        self.put('scope', scope)
        self.put('verified', ['U1', base, fix_commit])
        self.put('verification', {'scope': 'U1', 'base': base, 'sha': fix_commit, 'driver': ['git diff --check']})
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'continued_module_review.code_review', 'state': 'failed', 'error': 'quota exhausted'},
        ]
        self.events = []
        lineage = {'parent_run_id': parent_run, 'verified': ['U1', base, fix_commit]}
        parent_proof = {
            'id': parent_run, 'blocked': None, 'binding': {'head': fix_commit},
            'artifacts': {'verified': ['U1', base, fix_commit]},
        }
        import adoption_sources as src_mod
        real_load = src_mod._load_source
        def load_with_parent(rid, plan, common, call, ancestors=()):
            if rid == parent_run:
                return parent_proof
            return real_load(rid, plan, common, call, ancestors)
        with patch('linked_run.resolve_parent_runtime', return_value=(self.home, 'continuation', 'cont-1')), \
             patch('linked_run.validate_parent_chain', return_value=(parent_run, None, lineage)), \
             patch.object(src_mod, '_load_source', side_effect=load_with_parent):
            loaded = self.load()
            self.assertIsNone(loaded['blocked'])
            self.assertEqual(loaded['partial_implementation']['head'], fix_commit)

            # Negative: rogue worker journal edit on top of inherited fix_commit is still refused.
            (self.cwd / code).write_text((self.cwd / code).read_text() + '\nrogue worker edit\n')
            self.git(self.cwd, 'add', str(code))
            self.git(self.cwd, 'commit', '-qm', 'rogue worker edit')
            self.assertEqual(self.load()['blocked'], 'protected_path')

        # Reset HEAD back to fix_commit for Case B.
        self.git(self.cwd, 'reset', '--hard', fix_commit)

        # Case B: Single run interrupted after driver-staged code-commit lands, before Archon records code_commit/code_result.
        self.put('verified', ['U1', base, impl_head])
        self.put('verification', {'scope': 'U1', 'base': base, 'sha': impl_head, 'driver': ['git diff --check']})
        self.put('code-commit', {
            'scope': 'U1', 'base': base, 'parent': impl_head, 'result': 'again',
            'subject': 'code review (U1): apply findings', 'tree': fix_tree,
        })
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.run['loop_rounds'] = [{
            'loop_group_path': loop,
            'nodes': [
                {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(scope)},
                {'node_id': 'modules.simplify_skipped', 'state': 'completed', 'output': 'verified'},
            ],
        }]
        self.events = [{
            'event_type': 'node_completed', 'step_name': 'modules.simplify_skipped', 'id': 'ev-v',
            'workflow_run_id': RUN, 'event_order': 1,
            'data': {'node_output': 'verified', 'invocation': {'loopPath': loop},
                     'attempt': {'id': 'att1', 'checkoutStart': {
                         'kind': 'git', 'commit': impl_head,
                         'tree': self.git(self.cwd, 'rev-parse', f'{impl_head}^{{tree}}'),
                         'worktree': {'status': 'clean'},
                     }}},
        }]
        interrupted = self.load()
        self.assertIsNone(interrupted['blocked'])
        self.assertEqual(interrupted['partial_implementation']['head'], fix_commit)

        # Negative: removing code-commit (simulating an unverified worker journal commit) is refused as protected_path.
        self.path('code-commit').unlink()
        self.assertEqual(self.load()['blocked'], 'protected_path')

        # Case C: Completed 'fixed' review round in reviews (without code-commit artifact on disk) advances
        # protected_start past fix_commit, while a rogue protected edit AFTER fix_commit is still refused.
        findings_report = {'coverage_complete': True, 'findings': ['fixed item']}
        self.run['loop_rounds'].append({
            'loop_group_path': [*loop, {'groupId': 'review_code', 'iteration': 1}],
            'nodes': [
                {'node_id': 'modules.review_code.code_sha', 'state': 'completed', 'output': impl_head},
                {'node_id': 'modules.review_code.code_receipt', 'state': 'completed',
                 'output': json.dumps(findings_report)},
                {'node_id': 'modules.review_code.fix_verified', 'state': 'completed', 'output': 'verified'},
                {'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'again'},
            ],
        })
        (self.cwd / 'part2.py').write_text('b = 2\n')
        self.git(self.cwd, 'add', 'part2.py')
        self.git(self.cwd, 'commit', '-qm', 'post-fix partial work')
        post_fix = self.git(self.cwd, 'rev-parse', 'HEAD')
        fixed_round = self.load()
        self.assertIsNone(fixed_round['blocked'])
        self.assertEqual(fixed_round['partial_implementation']['head'], post_fix)

        (self.cwd / code).write_text((self.cwd / code).read_text() + '\nrogue post-fix journal edit\n')
        self.git(self.cwd, 'add', str(code))
        self.git(self.cwd, 'commit', '-qm', 'rogue post-fix journal edit')
        self.assertEqual(self.load()['blocked'], 'protected_path')

    def test_partial_implementation_preserves_continued_module_review_blocker_and_resume_context(self):
        base, head, blocker, ev_path = self._setup_blocked_u1(
            'human_decision_required', questions=['Keep backward-compatible response?'],
        )
        blocker['stage'] = 'continued_module_review.fix_code'
        blocker['reason'] = 'Clarify fix trade-off'
        blocker['unblock_condition'] = 'Confirm compatibility requirement'
        self.put('stage-blocker', blocker)
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'partition', 'state': 'completed'},
            {'node_id': 'continued_module_review.fix_code', 'state': 'failed',
             'error': 'human_decision_required: Clarify fix trade-off'},
        ]
        # 1) Active continued_module_review.* blocker preserves stop context in partial_implementation.
        active = self.load()
        receipt = active['partial_implementation']['receipt']
        self.assertEqual(receipt['blocker_category'], 'human_decision_required')
        self.assertEqual(receipt['blocker_reason'], 'Clarify fix trade-off')
        self.assertIn('Keep backward-compatible response?', receipt['decision_questions'])
        self.assertEqual(receipt['unblock_condition'], 'Confirm compatibility requirement')

        # 2) Resumed continued_module_review.* blocker preserves stop context and resume_note.
        import stage_blockers as sb
        cmr_ev_name = sb.evidence_filename('continued_module_review.fix_code', 'U1', 1)
        ev = json.loads(ev_path.read_text())
        ev['stage'] = 'continued_module_review.fix_code'
        (self.artifacts / cmr_ev_name).write_text(json.dumps(ev))
        blocker['evidence_file'] = str(self.artifacts / cmr_ev_name)
        blocker['resolution'] = 'resumed_fix_code'
        self.path('stage-blocker').unlink()
        self.put('stage-blocker-history', [blocker])
        self.put('stage-resume', {
            'schema_version': 1, 'target': 'fix_code', 'resume_from': 'modules.fix_code',
            'module': 'U1', 'base': base, 'head': head, 'worktree_digest': '0' * 64,
            'dirty': False, 'commits_ahead': 0, 'changed_paths': [],
            'prior_blocker': {'category': 'human_decision_required', 'reason': 'Clarify fix trade-off',
                              'attempt': 1, 'decision_questions': ['Keep backward-compatible response?']},
            'note': 'Keep backward compatibility', 'answers_decision': True,
            'decision_questions': ['Keep backward-compatible response?'],
        })
        self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}, {'path': cmr_ev_name}]
        resumed = self.load()
        self.assertIsNone(resumed['blocked'])
        resumed_receipt = resumed['partial_implementation']['receipt']
        self.assertEqual(resumed_receipt['blocker_reason'], 'Clarify fix trade-off')
        self.assertEqual(resumed_receipt['resume_note'], 'Keep backward compatibility')

        # Negative: unrelated stage prefix (final_review.*) does not populate module partial receipt context.
        self.path('stage-blocker-history').unlink()
        self.path('stage-resume').unlink()
        self.record['artifacts']['files'] = []
        self.events = []
        self.put('stage-blocker', {**blocker, 'stage': 'final_review.fix_code', 'reason': 'Final review note'})
        unrelated = self.load()
        self.assertIsNone(unrelated['partial_implementation']['receipt']['blocker_reason'])

    def test_linked_child_resolves_root_plan_result_for_revised_plan_adoption(self):
        import adoption_ledger as ledger
        import execute_plan as d

        self.version('0.11.3')
        root_run_id = '22222222-2222-4222-8222-222222222222'
        root_artifacts = self.root / 'artifacts/runs' / root_run_id
        root_artifacts.mkdir(parents=True)
        root_marker = {
            'run_id': root_run_id, 'workspace': str(self.cwd), 'git_dir': str(self.gitdir),
            'artifacts_dir': str(root_artifacts), 'branch': self.branch, 'rev': self.rev, 'plan': PLAN,
        }
        (root_artifacts / 'execute-plan-run.json').write_text(json.dumps(root_marker))
        (root_artifacts / 'execute-plan-plan.json').write_text(json.dumps(PLAN))
        plan_ctx = {
            **root_marker, 'head': self.rev, 'artifacts': {'run': root_marker, 'plan': PLAN},
            'artifact_sha256': {
                k: hashlib.sha256((root_artifacts / f'execute-plan-{k}.json').read_bytes()).hexdigest()
                for k in ('run', 'plan')
            },
            'git_mode': '100644', 'blob': self.git(self.cwd, 'rev-parse', f'{self.rev}:{PLAN}'),
            'raw_sha256': hashlib.sha256((self.cwd / PLAN).read_bytes()).hexdigest(),
        }
        decision = {'context': plan_ctx, 'reason': 'Approved root plan', 'authorized_by': 'A',
                    'executed_by': 'B', 'execution': 'on-behalf'}
        entry = f'\n## plan @ {self.rev} — accepted_by_human\n\n    {json.dumps(decision, sort_keys=True)}\n'
        (self.cwd / 'docs/example-plan-review.md').write_text(entry)
        self.git(self.cwd, 'add', '.')
        subject = 'plan review (plan): accepted_by_human'
        self.git(self.cwd, 'commit', '-qm', subject)
        accepted = self.git(self.cwd, 'rev-parse', 'HEAD')
        (root_artifacts / 'execute-plan-acceptance.json').write_text(json.dumps(decision))
        (root_artifacts / 'execute-plan-acceptance-commit.json').write_text(json.dumps({
            'decision': decision, 'result': 'accepted_by_human', 'parent': self.rev,
            'subject': subject, 'tree': self.git(self.cwd, 'rev-parse', 'HEAD^{tree}'),
        }))
        root_run = {
            'id': root_run_id, 'workflow_name': 'execute-plan', 'working_path': str(self.cwd),
            'status': 'failed', 'completed_at': '2026-12-21T19:00:00Z', 'codebase_id': 'repo-id',
            'output_root': str(self.root),
            'terminal_record': {'run_id': root_run_id, 'status': 'failed',
                                'artifacts': {'root': str(root_artifacts)},
                                'nodes': [{'node_id': 'intake', 'state': 'completed'},
                                          {'node_id': 'partition', 'state': 'completed'}]},
            'loop_rounds': [{'loop_group_path': [{'groupId': 'review_plan', 'iteration': 1}], 'nodes': [
                {'node_id': 'review_plan.plan_result', 'state': 'completed', 'output': 'accepted_by_human'},
            ]}],
            'metadata': {'inputs': {'home': str(self.home), 'plan': PLAN, 'rev': self.rev},
                         'workflow_source': {'origin': str(self.home / 'assets')}},
        }

        groups = [{'refs': ['U1'], 'reason': 'one unit', 'acceptance': 'test it'}]
        state = pm.initial_state(PLAN, root_run_id, self.rev, accepted, 'example-code-review.md', groups, b'')
        (self.cwd / 'docs/example-plan-modules.md').write_text(pm.render_run(state))
        self.git(self.cwd, 'add', '.')
        self.git(self.cwd, 'commit', '-qm', pm.PARTITION_SUBJECT)
        part_sha = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.put('partition', {'reviewed_sha': accepted, 'partition_sha': part_sha, 'modules': groups})
        self.put('modules-state', state)
        scope = self.module_scope(part_sha, reviewed_sha=accepted)
        self.put('scope', scope)
        (self.cwd / 'part1.py').write_text('x = 1\n')
        self.git(self.cwd, 'add', 'part1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 partial')
        child_head = self.git(self.cwd, 'rev-parse', 'HEAD')
        self._write_blocker_state(part_sha, child_head, scope, 'human_decision_required', questions=['Use A or B?'])
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]

        # Destination worktree with a revised plan commit on top of child_head.
        dest_wt = self.cwd.parent / 'dest-linked-revised'
        self.git(self.repo, 'worktree', 'add', '-q', '-b', 'dest-linked-revised', str(dest_wt), child_head)
        (dest_wt / PLAN).write_text((dest_wt / PLAN).read_text() + '\nDecision: use A.\n')
        self.git(dest_wt, 'add', PLAN)
        self.git(dest_wt, 'commit', '-qm', 'revise plan for linked child')
        dest_rev = self.git(dest_wt, 'rev-parse', 'HEAD')

        def archon_with_root(*args):
            if args == ('workflow', 'get', root_run_id, '--verbose'):
                return root_run
            return self.archon(*args)

        orig_cwd = Path.cwd()
        self.addCleanup(os.chdir, orig_cwd)
        lineage = {'root_run_id': root_run_id, 'parent_run_id': root_run_id}
        for kind in ('switch', 'continuation', 'jump'):
            with self.subTest(kind=kind):
                with patch('linked_run.resolve_parent_runtime', return_value=(self.home, kind, 'child-1')), \
                     patch('linked_run.validate_parent_chain', return_value=(root_run_id, None, lineage)):
                    loaded = load_source(None, RUN, Path(PLAN), self.common, archon_fn=archon_with_root)
                self.assertEqual(loaded['plan_result']['outcome'], 'accepted_by_human')
                self.assertEqual(loaded['plan_result']['head'], accepted)
                self.assertIn('inherited_plan_source', loaded['binding']['artifacts'])
                os.chdir(dest_wt)
                with patch.object(d, 'plan_dir', return_value=Path('docs')):
                    sel = ledger.select_prefix(d, Path(PLAN), dest_rev, [loaded], 'U1:implement')
                self.assertTrue(sel['available'])
                self.assertIn('plan_revision_changed', sel['authorization_reasons'])
                os.chdir(orig_cwd)

        # Negative: if root run has no plan acceptance/clean commit, plan_result stays None and revised adoption fails.
        (root_artifacts / 'execute-plan-acceptance-commit.json').unlink()
        root_run['loop_rounds'] = []
        with patch('linked_run.resolve_parent_runtime', return_value=(self.home, 'switch', 'child-1')), \
             patch('linked_run.validate_parent_chain', return_value=(root_run_id, None, lineage)):
            loaded_no_plan = load_source(None, RUN, Path(PLAN), self.common, archon_fn=archon_with_root)
        self.assertIsNone(loaded_no_plan['plan_result'])
        os.chdir(dest_wt)
        with patch.object(d, 'plan_dir', return_value=Path('docs')):
            sel_fail = ledger.select_prefix(d, Path(PLAN), dest_rev, [loaded_no_plan], 'U1:implement')
        self.assertFalse(sel_fail['available'])

    def test_code_review_recovery_decisions_before_and_after_resume_stage(self):
        import stage_blockers as sb

        base, head, blocker, ev_path = self._setup_blocked_u1(
            'human_decision_required', questions=['Q1: Keep legacy endpoint?', 'Q2: Emit warning header?'],
        )
        scope = self.module_scope(base)
        loop = [{'groupId': 'modules', 'iteration': 1}]
        self.run['loop_rounds'].append({
            'loop_group_path': [*loop, {'groupId': 'review_code', 'iteration': 1}],
            'nodes': [
                {'node_id': 'modules.review_code.code_sha', 'state': 'completed', 'output': head},
                {'node_id': 'modules.review_code.code_receipt', 'state': 'failed'},
            ],
        })
        recovery = {
            'kind': 'code', 'sha': head, 'scope': scope,
            'report': {'decisions': ['Q1: Keep legacy endpoint?', 'Q2: Emit warning header?'], 'findings': []},
        }
        self.put('recovery', recovery)
        cr_ev_name = sb.evidence_filename('modules.review_code.code_receipt', 'U1', 1)
        cr_ev = json.loads(ev_path.read_text())
        cr_ev['stage'] = 'modules.review_code.code_receipt'
        (self.artifacts / cr_ev_name).write_text(json.dumps(cr_ev))
        blocker['stage'] = 'modules.review_code.code_receipt'
        blocker['evidence_file'] = str(self.artifacts / cr_ev_name)
        self.put('stage-blocker', blocker)
        self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}, {'path': cr_ev_name}]

        # 1) Before resume-stage (with and without active stage-blocker): blocked as human_decision_required with questions.
        before = self.load()
        self.assertEqual(before['blocked'], 'human_decision_required')
        self.assertEqual(before['human_decision_blocker']['questions'],
                         ['Q1: Keep legacy endpoint?', 'Q2: Emit warning header?'])

        self.path('stage-blocker').unlink()
        self.record['artifacts']['files'] = []
        without_blocker = self.load()
        self.assertEqual(without_blocker['blocked'], 'human_decision_required')
        self.assertEqual(without_blocker['human_decision_blocker']['questions'],
                         ['Q1: Keep legacy endpoint?', 'Q2: Emit warning header?'])

        # 2) After resume-stage answering all recovery decisions for matching code_review scope/base/HEAD: unblocked.
        self.put('stage-blocker', blocker)
        self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}, {'path': cr_ev_name}]
        self._archive_with_resume(
            base, head, blocker, target='code_review', resume_from='modules.review_code',
            resolution='resumed_review', note='Keep endpoint and emit header', answers_decision=True,
        )
        answered = self.load()
        self.assertIsNone(answered['blocked'])

        # 3) Negative: resume that omits one of recovery.report.decisions stays blocked as human_decision_required.
        partial_blocker = {**blocker, 'decision_questions': ['Q1: Keep legacy endpoint?']}
        self.put('stage-blocker', partial_blocker)
        self._archive_with_resume(
            base, head, partial_blocker, target='code_review', resume_from='modules.review_code',
            resolution='resumed_review', note='Only answered Q1', answers_decision=True,
        )
        omitted = self.load()
        self.assertEqual(omitted['blocked'], 'human_decision_required')
        self.assertEqual(omitted['human_decision_blocker']['questions'],
                         ['Q1: Keep legacy endpoint?', 'Q2: Emit warning header?'])

    def test_chained_adoption_accepts_fresh_module_at_audit_base(self):
        self.version('0.11.3')
        (self.cwd / PLAN).write_text('## U1. First\n## U2. Second\n')
        self.git(self.cwd, 'add', PLAN)
        self.git(self.cwd, 'commit', '-qm', 'two-unit plan')
        self.rev = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.run['metadata']['inputs']['rev'] = self.rev
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': self.rev})
        groups = [
            {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'test U1'},
            {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'test U2'},
        ]
        historical = self.record_partition(groups)
        hist_base = historical['partition_sha']
        code, journal = wc.plan_journal_paths(PLAN)
        (self.cwd / 'u1.py').write_text('u1 = 1\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'implement U1')
        u1_reviewed = self.git(self.cwd, 'rev-parse', 'HEAD')
        u1_ver = {'driver': ['git diff --check'], 'reported': 'ok'}
        u1_state = pm.record_completion(json.loads(self.path('modules-state').read_text()), 'U1', u1_reviewed, u1_ver)
        (self.cwd / journal).write_text(pm.render_run(u1_state))
        (self.cwd / code).write_text(f'\n## U1 @ {u1_reviewed}\n\nNo findings.\n')
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'code review (U1): no findings')
        u1_clean = self.git(self.cwd, 'rev-parse', 'HEAD')

        aid = 'abcdef123456abcdef123456'
        entry = f'\n## Adopt prior run progress {aid}\n\n- adopted U1 complete, next U2:implement\n'
        prefix = (self.cwd / journal).read_bytes() + entry.encode()
        adopted_state = pm.initial_state(PLAN, RUN, u1_clean, u1_clean, code.name, groups, prefix)
        adopted_state = pm.record_completion(adopted_state, 'U1', u1_reviewed, u1_ver)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(adopted_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')

        (self.cwd / 'u2.py').write_text('u2 = 2\n')
        self.git(self.cwd, 'add', 'u2.py')
        self.git(self.cwd, 'commit', '-qm', 'U2 partial commit after audit')
        head = self.git(self.cwd, 'rev-parse', 'HEAD')

        self.rev = u1_clean
        self.run['metadata']['inputs'].update(rev=u1_clean, adoption=aid)
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': u1_clean})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': u1_clean, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': groups})
        self.put('modules-state', adopted_state)
        self.put('completed', {'U1': u1_clean})
        u2_scope = dict(
            scope='U2', base=audit, plan=PLAN, review_plan=None, reason='second unit', acceptance='test U2',
            approved_sha=u1_clean, reviewed_sha=u1_clean, refs=['U2'], module_index=2, module_count=2,
            is_whole_plan=False,
            other_modules=[{'module_index': 1, 'scope': 'U1', **groups[0], 'status': 'completed'}],
            allowed_scope={
                'editable': 'Repository files needed to implement and test only the active module, excluding protected paths.',
                'protected_paths': wc.protected_path_specs('docs'), 'excluded_modules': ['U1'],
                'must_commit_cleanly': True, 'no_publish': True,
            },
        )
        self.put('scope', u2_scope)
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=u1_clean, context={
            'partition': historical, 'completed': {'U1': u1_clean}, 'skipped': {},
            'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
            'active': None, 'next_stage': 'U2:implement', 'require_independent_peer': False,
        })

        with patch('adoption_launch.inspect_record', return_value=record), \
             patch('adoption_launch._proofs', return_value=RUN):
            # Positive: U2 started fresh at adoption['audit'] loads cleanly.
            loaded = self.load()
            self.assertIsNone(loaded['blocked'])
            self.assertEqual(loaded['scope']['base'], audit)
            self.assertEqual(loaded['partial_implementation']['base'], audit)
            self.assertEqual(loaded['partial_implementation']['head'], head)

            # Negative: an unrelated base (hist_base instead of audit) is rejected.
            self.put('scope', {**u2_scope, 'base': hist_base})
            with self.assertRaisesRegex(ValueError, r'scope\.base'):
                self.load()

    def test_inherited_clean_plan_result_binds_origin_runtime_and_switch_policy(self):
        import adoption_ledger as ledger
        import adoption_run as adoption
        import execute_plan as d

        self.version('0.11.3')
        wf_rel = Path('assets') / wc.WORKFLOW_SUBPATH
        (self.home / wf_rel).parent.mkdir(parents=True, exist_ok=True)
        wf_text = (d.HOME / wf_rel).read_text(encoding='utf-8')
        (self.home / wf_rel).write_text(wf_text, encoding='utf-8')

        # Build a clean plan commit produced by an ancestor run.
        root_run_id = '33333333-3333-4333-8333-333333333333'
        root_artifacts = self.root / 'artifacts/runs' / root_run_id
        root_artifacts.mkdir(parents=True)
        clean_report = {'coverage_complete': True, 'findings': [], 'blockers': [],
                        'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': 'clean'}
        (self.cwd / 'docs/example-plan-review.md').write_text(f'\n## plan @ {self.rev}\n\nNo findings.\n')
        self.git(self.cwd, 'add', '.')
        subject = 'plan review (plan): no findings'
        self.git(self.cwd, 'commit', '-qm', subject)
        clean_commit = self.git(self.cwd, 'rev-parse', 'HEAD')
        (root_artifacts / 'execute-plan-plan-commit.json').write_text(json.dumps({
            'result': 'clean', 'parent': self.rev, 'subject': subject,
            'tree': self.git(self.cwd, 'rev-parse', 'HEAD^{tree}'),
        }))

        # Create a separate child continuation runtime (matching destination workflow rules).
        cont_id = 'a' * 16
        child_home = self.gitdir / 'execute-plan-continuations' / cont_id / 'runtime'
        (child_home / 'scripts').mkdir(parents=True)
        (child_home / 'scripts/execute_plan.py').write_text('# child driver\n')
        (child_home / wf_rel).parent.mkdir(parents=True, exist_ok=True)
        (child_home / wf_rel).write_text(wf_text, encoding='utf-8')
        (child_home / 'SKILL.md').write_text((self.home / 'SKILL.md').read_text())

        root_run = {
            'id': root_run_id, 'workflow_name': 'execute-plan', 'working_path': str(self.cwd),
            'status': 'failed', 'completed_at': '2026-12-21T19:00:00Z', 'codebase_id': 'repo-id',
            'output_root': str(self.root),
            'terminal_record': {'run_id': root_run_id, 'status': 'failed',
                                'artifacts': {'root': str(root_artifacts)},
                                'nodes': [{'node_id': 'intake', 'state': 'completed'}]},
            'loop_rounds': [{'loop_group_path': [{'groupId': 'review_plan', 'iteration': 1}], 'nodes': [
                {'node_id': 'review_plan.plan_sha', 'state': 'completed', 'output': self.rev},
                {'node_id': 'review_plan.plan_receipt', 'state': 'completed', 'output': json.dumps(clean_report)},
                {'node_id': 'review_plan.plan_result', 'state': 'completed', 'output': 'clean'},
            ]}],
            'metadata': {'inputs': {'home': str(self.home), 'plan': PLAN, 'rev': self.rev},
                         'workflow_source': {'origin': str(self.home / 'assets')}},
        }
        self.run['metadata']['inputs'].update(home=str(child_home), continuation=cont_id)
        self.run['metadata']['workflow_source']['origin'] = str(child_home / 'assets')
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        lineage = {'root_run_id': root_run_id, 'parent_run_id': root_run_id}

        def archon_with_root(*args):
            if args == ('workflow', 'get', root_run_id, '--verbose'):
                return root_run
            return self.archon(*args)

        def load_child():
            with patch('linked_run.validate_parent_chain', return_value=(root_run_id, None, lineage)):
                return load_source(None, RUN, Path(PLAN), self.common, archon_fn=archon_with_root)

        def eval_policy(loaded):
            orig_cwd = Path.cwd()
            try:
                os.chdir(self.cwd)
                dest_policy = adoption.pinned_policy(d, d.HOME, clean_commit)
                loaded['review_policy'] = adoption.pinned_policy(d, loaded['runtime'], loaded['rev'], source=loaded)
                pr = loaded['plan_result']
                pr['review_policy'] = (
                    None if pr.get('origin_switched') or not pr.get('origin_runtime')
                    else adoption.pinned_policy(d, pr['origin_runtime'], loaded['rev'])
                )
                with patch.object(d, 'plan_dir', return_value=Path('docs')):
                    return ledger.select_prefix(d, Path(PLAN), clean_commit, [loaded], 'plan:clean', policy=dest_policy)
            finally:
                os.chdir(orig_cwd)

        # Positive: unswitched ancestor with matching pinned runtime allows plan:clean adoption.
        ok = load_child()
        self.assertEqual(ok['plan_result']['origin_runtime'], str(self.home))
        self.assertFalse(ok['plan_result']['origin_switched'])
        self.assertTrue(eval_policy(ok)['available'])

        # Negative 1: ancestor with older/divergent workflow review rules is rejected despite child matching destination.
        (self.home / wf_rel).write_text(wf_text + '\n# Rules of this step: Review a code change (older rule)\n',
                                        encoding='utf-8')
        older = load_child()
        self.assertEqual(older['plan_result']['origin_runtime'], str(self.home))
        self.assertFalse(eval_policy(older)['available'])
        (self.home / wf_rel).write_text(wf_text, encoding='utf-8')

        # Negative 2: ancestor with switch artifact (resolved_route) sets origin_switched=True and is rejected.
        (root_artifacts / 'execute-plan-switch.json').write_text(json.dumps({
            'resolved_route': {'provider': 'codex', 'model': 'o3', 'effort': 'high'},
        }))
        switched = load_child()
        self.assertTrue(switched['plan_result']['origin_switched'])
        self.assertFalse(eval_policy(switched)['available'])
        (root_artifacts / 'execute-plan-switch.json').unlink()

        # Negative 3: unresolvable ancestor runtime sets origin_runtime=None and fails closed.
        root_run['metadata']['inputs']['home'] = '/nonexistent/missing-runtime'
        missing_rt = load_child()
        self.assertIsNone(missing_rt['plan_result']['origin_runtime'])
        self.assertFalse(eval_policy(missing_rt)['available'])

    def test_chained_adoption_retains_completed_partial_module_reviews(self):
        import adoption_ledger as ledger
        import execute_plan as d

        self.version('0.11.3')
        (self.cwd / PLAN).write_text('## U1. First\n## U2. Second\n')
        self.git(self.cwd, 'add', PLAN)
        self.git(self.cwd, 'commit', '-qm', 'two-unit plan')
        self.rev = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.run['metadata']['inputs']['rev'] = self.rev
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': self.rev})
        groups = [
            {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'test U1'},
            {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'test U2'},
        ]
        historical = self.record_partition(groups)
        hist_base = historical['partition_sha']
        code, journal = wc.plan_journal_paths(PLAN)

        # Source run A made a partial U1 commit above hist_base, then Run B adopted partial U1
        # (active={'scope': 'U1', 'base': hist_base, 'first_stage': 'implement'}, next_stage='U1:implement').
        (self.cwd / 'u1_part1.py').write_text('a = 1\n')
        self.git(self.cwd, 'add', 'u1_part1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 1')
        rev_b = self.git(self.cwd, 'rev-parse', 'HEAD')

        aid = 'fedcba654321fedcba654321'
        entry = f'\n## Adopt prior run progress {aid}\n\n- adopted partial U1, next U1:implement\n'
        prefix = (self.cwd / journal).read_bytes() + entry.encode()
        adopted_state = pm.initial_state(PLAN, RUN, rev_b, rev_b, code.name, groups, prefix)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(adopted_state).encode())
        (self.cwd / code).write_text(entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')

        # Run B completes U1 inside the normal modules loop (old_scope['base'] == hist_base) and reviews it cleanly.
        (self.cwd / 'u1_part2.py').write_text('b = 2\n')
        self.git(self.cwd, 'add', 'u1_part2.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 part 2')
        u1_reviewed = self.git(self.cwd, 'rev-parse', 'HEAD')
        u1_ver = {'driver': ['git diff --check'], 'reported': 'ok'}
        u1_report = {'coverage_complete': True, 'findings': [], 'blockers': [],
                     'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': 'clean'}
        u1_state = pm.record_completion(adopted_state, 'U1', u1_reviewed, u1_ver)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(u1_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + f'\n## U1 @ {u1_reviewed}\n\nNo findings.\n')
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'code review (U1): no findings')
        u1_clean = self.git(self.cwd, 'rev-parse', 'HEAD')

        # Run B advances to U2 and makes a partial commit before stopping.
        (self.cwd / 'u2.py').write_text('u2 = 1\n')
        self.git(self.cwd, 'add', 'u2.py')
        self.git(self.cwd, 'commit', '-qm', 'U2 partial')
        head = self.git(self.cwd, 'rev-parse', 'HEAD')

        u1_scope = dict(scope='U1', base=hist_base, plan=PLAN, review_plan=None,
                        reason='first unit', acceptance='test U1')
        u2_scope = dict(
            scope='U2', base=u1_clean, plan=PLAN, review_plan=None, reason='second unit', acceptance='test U2',
            approved_sha=rev_b, reviewed_sha=rev_b, refs=['U2'], module_index=2, module_count=2,
            is_whole_plan=False,
            other_modules=[{'module_index': 1, 'scope': 'U1', **groups[0], 'status': 'completed'}],
            allowed_scope={
                'editable': 'Repository files needed to implement and test only the active module, excluding protected paths.',
                'protected_paths': wc.protected_path_specs('docs'), 'excluded_modules': ['U1'],
                'must_commit_cleanly': True, 'no_publish': True,
            },
        )
        self.rev = rev_b
        self.run['metadata']['inputs'].update(rev=rev_b, adoption=aid)
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': rev_b})
        self.put('adoption', {'id': aid, 'audit': audit,
                              'active': {'scope': 'U1', 'base': hist_base, 'first_stage': 'implement'},
                              'next_stage': 'U1:implement', 'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': rev_b, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': groups})
        self.put('modules-state', u1_state)
        self.put('completed', {'U1': u1_clean})
        self.put('scope', u2_scope)
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        self.run['loop_rounds'] = [
            {'loop_group_path': [{'groupId': 'modules', 'iteration': 1}], 'nodes': [
                {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(u1_scope)},
            ]},
            {'loop_group_path': [{'groupId': 'modules', 'iteration': 1}, {'groupId': 'review_code', 'iteration': 1}],
             'nodes': [
                 {'node_id': 'modules.review_code.code_sha', 'state': 'completed', 'output': u1_reviewed},
                 {'node_id': 'modules.review_code.code_receipt', 'state': 'completed', 'output': json.dumps(u1_report)},
                 {'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'clean'},
             ]},
        ]
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Adopt U1 partial', 'execution': 'on-behalf'}
        record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=rev_b, authorization=auth, context={
            'partition': historical, 'completed': {}, 'skipped': {},
            'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
            'active': {'scope': 'U1', 'base': hist_base, 'first_stage': 'implement'},
            'next_stage': 'U1:implement', 'require_independent_peer': False,
            'authorization_reasons': ['plan_revision_changed'],
        })

        with patch('adoption_launch.inspect_record', return_value=record), \
             patch('adoption_launch._proofs', return_value=RUN):
            # Positive: completed partial U1 retains its clean review history and chains cleanly in select_prefix.
            loaded = self.load()
            u1_reviews = [r for r in loaded['reviews'] if r['scope'] == 'U1']
            self.assertEqual(len(u1_reviews), 1)
            self.assertEqual(u1_reviews[0]['outcome'], 'clean')
            self.assertEqual(u1_reviews[0]['base'], hist_base)
            self.assertEqual(u1_reviews[0]['commit'], u1_clean)

            loaded['review_policy'] = {}
            orig_cwd = Path.cwd()
            try:
                os.chdir(self.cwd)
                with patch.object(d, 'plan_dir', return_value=Path('docs')):
                    sel = ledger.select_prefix(d, Path(PLAN), head, [loaded], 'U2:implement', policy={})
            finally:
                os.chdir(orig_cwd)
            self.assertTrue(sel['available'])
            self.assertEqual(sel['completed'], {'U1': u1_clean})
            self.assertEqual(sel['next_stage'], 'U2:implement')

            # Negative: an unrelated historical scope base (audit instead of hist_base) is ignored.
            self.run['loop_rounds'][0]['nodes'][0]['output'] = json.dumps({**u1_scope, 'base': audit})
            bad = self.load()
            self.assertEqual([r for r in bad['reviews'] if r['scope'] == 'U1'], [])

    def test_load_source_stamps_carried_completed_reviews_policy(self):
        import adoption_ledger as ledger
        import execute_plan as d

        self.version('0.11.3')
        (self.cwd / PLAN).write_text('## U1. First\n## U2. Second\n')
        self.git(self.cwd, 'add', PLAN)
        self.git(self.cwd, 'commit', '-qm', 'two-unit plan')
        self.rev = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.run['metadata']['inputs']['rev'] = self.rev
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': self.rev})
        groups = [
            {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'test U1'},
            {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'test U2'},
        ]
        historical = self.record_partition(groups)
        hist_base = historical['partition_sha']
        code, journal = wc.plan_journal_paths(PLAN)

        # U1 completed cleanly in Run A before Run B adopted it.
        (self.cwd / 'u1.py').write_text('u1 = 1\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'implement U1')
        u1_reviewed = self.git(self.cwd, 'rev-parse', 'HEAD')
        u1_ver = {'driver': ['git diff --check'], 'reported': 'ok'}
        u1_report = {'coverage_complete': True, 'findings': [], 'blockers': [],
                     'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': 'clean'}
        u1_state = pm.record_completion(
            pm.initial_state(PLAN, RUN, self.rev, self.rev, code.name, groups, b''),
            'U1', u1_reviewed, u1_ver,
        )
        (self.cwd / journal).write_text(pm.render_run(u1_state))
        (self.cwd / code).write_text(f'\n## U1 @ {u1_reviewed}\n\nNo findings.\n')
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'code review (U1): no findings')
        u1_clean = self.git(self.cwd, 'rev-parse', 'HEAD')

        orig_cwd = Path.cwd()
        try:
            os.chdir(self.cwd)
            u1_patch_sha = ledger.patch_summary(d, hist_base, u1_reviewed, ledger.journal_paths(Path(PLAN)))['sha256']
        finally:
            os.chdir(orig_cwd)

        # Run B adopts U1 as completed (carrying U1 in adopted_context['completed_reviews']).
        aid = 'abcdef112233abcdef112233'
        entry = f'\n## Adopt prior run progress {aid}\n\n- carried clean U1, next U2:implement\n'
        prefix = (self.cwd / journal).read_bytes() + entry.encode()
        adopted_state = pm.record_completion(
            pm.initial_state(PLAN, RUN, u1_clean, u1_clean, code.name, groups, prefix),
            'U1', u1_reviewed, u1_ver,
        )
        (self.cwd / journal).write_bytes(prefix + pm.render_run(adopted_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')

        self.rev = u1_clean
        self.run['metadata']['inputs'].update(rev=u1_clean, adoption=aid)
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': u1_clean})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': u1_clean, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': groups})
        self.put('modules-state', adopted_state)
        self.put('completed', {'U1': u1_clean})
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        self.run['loop_rounds'] = []

        route_r1 = {'provider': 'claude', 'model': 'claude-opus-5-5', 'effort': 'high'}
        route_r2 = {'provider': 'pi', 'model': 'yandata-claude/claude-opus-5-6', 'effort': 'medium'}
        policy_r1 = {'route': route_r1}
        policy_r2 = {'route': route_r2}
        base_proof = {
            'scope': 'U1', 'outcome': 'clean', 'round': 1, 'base': hist_base, 'reviewed': u1_reviewed,
            'commit': u1_clean, 'patch_sha256': u1_patch_sha, 'verification': u1_ver, 'report': u1_report,
        }
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Carry U1', 'execution': 'on-behalf'}

        def load_and_select(proof_entry, ctx_policy_present, ctx_policy, dest_policy, *, source_policy=policy_r2):
            ctx = {
                'partition': historical, 'completed': {'U1': u1_clean}, 'skipped': {},
                'completed_reviews': {'U1': proof_entry},
                'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
                'active': None, 'next_stage': 'U2:implement', 'require_independent_peer': False,
                'authorization_reasons': [],
            }
            if ctx_policy_present:
                ctx['policy'] = ctx_policy
            record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=u1_clean,
                          authorization=auth, context=ctx)
            with patch('adoption_launch.inspect_record', return_value=record), \
                 patch('adoption_launch._proofs', return_value=RUN):
                loaded = self.load()
            loaded['plan_result'] = {'head': u1_clean, 'outcome': 'accepted_by_human'}
            loaded['review_policy'] = source_policy
            orig = Path.cwd()
            try:
                os.chdir(self.cwd)
                with patch.object(d, 'plan_dir', return_value=Path('docs')):
                    sel = ledger.select_prefix(d, Path(PLAN), audit, [loaded], 'U2:implement', policy=dest_policy)
            finally:
                os.chdir(orig)
            return loaded, sel

        # 1) First-hop fallback: proof lacks 'review_policy' -> load_source stamps adopted_context['policy'].
        loaded_ok, sel_ok = load_and_select(dict(base_proof), True, policy_r1, policy_r1)
        self.assertEqual(loaded_ok['reviews'][0]['review_policy'], policy_r1)
        self.assertTrue(sel_ok['available'])
        self.assertEqual(sel_ok['completed'], {'U1': u1_clean})

        # Negative: even if Run B was later switched to route_r2 (source_policy=policy_r2), U1 stays bound to policy_r1.
        _, sel_wrong_route = load_and_select(dict(base_proof), True, policy_r1, policy_r2, source_policy=policy_r2)
        self.assertFalse(sel_wrong_route['available'])
        self.assertEqual(sel_wrong_route['completed'], {})

        # 2) Negative: missing adopted_context['policy'] stamps review_policy=None and fails closed.
        loaded_missing, sel_missing = load_and_select(dict(base_proof), False, None, policy_r2, source_policy=policy_r2)
        self.assertIsNone(loaded_missing['reviews'][0]['review_policy'])
        self.assertFalse(sel_missing['available'])
        self.assertEqual(sel_missing['completed'], {})

        # 3) Multi-hop preservation: proof already carries 'review_policy' -> preserved instead of overwritten.
        carried_r1 = {**base_proof, 'review_policy': policy_r1}
        loaded_multi, sel_multi_ok = load_and_select(carried_r1, True, policy_r2, policy_r1, source_policy=policy_r2)
        self.assertEqual(loaded_multi['reviews'][0]['review_policy'], policy_r1)
        self.assertTrue(sel_multi_ok['available'])
        self.assertEqual(sel_multi_ok['completed'], {'U1': u1_clean})

        _, sel_multi_bad = load_and_select(carried_r1, True, policy_r2, policy_r2, source_policy=policy_r2)
        self.assertFalse(sel_multi_bad['available'])
        self.assertEqual(sel_multi_bad['completed'], {})

    def test_plan_review_recovery_decisions_before_and_after_resume_stage(self):
        import stage_blockers as sb

        self.version('0.11.3')
        questions = ['Q1: Split U1 into two units?', 'Q2: Keep legacy API v1?']
        recovery = {
            'kind': 'plan', 'sha': self.rev,
            'report': {'decisions': questions, 'findings': []},
        }
        self.put('recovery', recovery)
        ev_name = sb.evidence_filename('review_plan.plan_receipt', 'plan', 1)
        ev_path = self.artifacts / ev_name
        ev_path.write_text(json.dumps({
            'stage': 'review_plan.plan_receipt', 'module': 'plan', 'category': 'human_decision_required',
        }))
        blocker = {
            'schema_version': 1, 'status': 'blocked', 'stage': 'review_plan.plan_receipt', 'module': 'plan',
            'category': 'human_decision_required', 'reason': 'Plan review raised open decisions',
            'decision_questions': questions, 'unblock_condition': 'Answer plan decisions', 'attempt': 1,
            'observed_git': {'head': self.rev, 'base': self.rev, 'dirty': False},
            'evidence_file': str(ev_path),
        }
        self.put('stage-blocker', blocker)
        self.record['nodes'] = [
            {'node_id': 'intake', 'state': 'completed'},
            {'node_id': 'review_plan.plan_receipt', 'state': 'failed', 'error': 'human_decision_required'},
        ]
        self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}, {'path': ev_name}]

        # 1) Before resume-stage (with and without active stage-blocker): blocked with stage='plan_receipt'.
        before = self.load()
        self.assertEqual(before['blocked'], 'human_decision_required')
        self.assertEqual(before['human_decision_blocker']['questions'], questions)

        self.path('stage-blocker').unlink()
        self.record['artifacts']['files'] = []
        without_blocker = self.load()
        self.assertEqual(without_blocker['blocked'], 'human_decision_required')
        self.assertEqual(without_blocker['human_decision_blocker']['stage'], 'plan_receipt')
        self.assertEqual(without_blocker['human_decision_blocker']['questions'], questions)

        # 2) Positive: after resume-stage --from plan_review answering all recovery.report.decisions: unblocked.
        self.put('stage-blocker-history', [{**blocker, 'resolution': 'resumed_plan_review'}])
        resume = {
            'schema_version': 1, 'target': 'plan_review', 'resume_from': 'review_plan.plan_review',
            'module': 'plan', 'base': self.rev, 'head': self.rev, 'worktree_digest': '0' * 64,
            'dirty': False, 'commits_ahead': 0, 'changed_paths': [],
            'prior_blocker': {'category': 'human_decision_required', 'reason': blocker['reason'],
                              'attempt': 1, 'decision_questions': questions},
            'note': 'Keep single U1 and retain v1', 'answers_decision': True,
            'decision_questions': questions,
        }
        self.put('stage-resume', resume)
        self.record['artifacts']['files'] = [{'path': 'execute-plan-stage-blocker.json'}, {'path': ev_name}]
        answered = self.load()
        self.assertIsNone(answered['blocked'])

        # 3) Negative: omitted decision in stage-resume stays blocked as human_decision_required.
        self.put('stage-blocker-history', [{**blocker, 'decision_questions': [questions[0]],
                                            'resolution': 'resumed_plan_review'}])
        self.put('stage-resume', {**resume, 'decision_questions': [questions[0]]})
        omitted = self.load()
        self.assertEqual(omitted['blocked'], 'human_decision_required')
        self.assertEqual(omitted['human_decision_blocker']['questions'], questions)

        # 4) Negative: mismatched target, module, or head in stage-resume stays blocked as human_decision_required.
        self.path('stage-blocker-history').unlink()
        self.record['artifacts']['files'] = []
        for bad_patch in (
            {'target': 'code_review'},
            {'module': 'U1'},
            {'head': '0' * 40},
        ):
            self.put('stage-resume', {**resume, 'prior_blocker': None, **bad_patch})
            mismatched = self.load()
            self.assertEqual(mismatched['blocked'], 'human_decision_required', bad_patch)
            self.assertEqual(mismatched['human_decision_blocker']['stage'], 'plan_receipt', bad_patch)

    def test_adopted_partial_implementation_delivery_allows_audit_and_rejects_post_audit_protected(self):
        import adoption_sources as src_mod
        import workflow_config as wc

        self.version('0.11.3')
        hist_base = self.rev
        # Pre-adoption partial U1 commit + adoption audit journal commit.
        (self.cwd / 'u1_part1.py').write_text('p1 = 1\n')
        self.git(self.cwd, 'add', 'u1_part1.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 pre-adoption partial')
        code_log, mod_log = wc.plan_journal_paths(Path(PLAN))
        (self.cwd / code_log).write_text('adoption audit code journal\n')
        (self.cwd / mod_log).write_text('adoption audit module journal\n')
        self.git(self.cwd, 'add', str(code_log), str(mod_log))
        self.git(self.cwd, 'commit', '-qm', 'adoption audit commit')
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')

        # Clean post-audit U1 completion commit.
        (self.cwd / 'u1_part2.py').write_text('p2 = 2\n')
        self.git(self.cwd, 'add', 'u1_part2.py')
        self.git(self.cwd, 'commit', '-qm', 'U1 post-audit completion')
        checked = self.git(self.cwd, 'rev-parse', 'HEAD')
        checked_tree = self.git(self.cwd, 'rev-parse', f'{checked}^{{tree}}')

        scope = self.module_scope(hist_base)
        partition = {
            'reviewed_sha': audit, 'partition_sha': audit, 'historical_base': hist_base,
            'modules': [{'refs': ['U1'], 'reason': 'first', 'acceptance': 'ok'}],
        }
        adopted = {'rev': hist_base, 'context': {'active': {'scope': 'U1', 'base': hist_base, 'first_stage': 'implement'},
                                                 'next_stage': 'U1:implement'}}
        artifacts = {'adoption': {'audit': audit}}
        receipt = {'status': 'complete', 'not_published': True, 'verification': 'pytest ok'}
        mpath = (('modules', 1),)
        nodes = src_mod._Nodes({'loop_rounds': []}, {'nodes': []})
        nodes.archived = [
            (mpath, {'node_id': 'modules.implement', 'state': 'completed', 'order': 1, 'attempt': 1,
                     'output': json.dumps(receipt)}),
            (mpath, {'node_id': 'modules.impl_verified', 'state': 'failed', 'order': 2, 'attempt': 1,
                     'checkout': {'kind': 'git', 'commit': checked, 'tree': checked_tree,
                                  'worktree': {'status': 'clean'}}}),
        ]
        git = src_mod._Git(self.cwd)

        # Positive: pre-adoption audit journal commit does not falsely trigger protected-path block.
        impl, blocked = src_mod._implementation_delivery(
            git, Path(PLAN), checked, scope, mpath, nodes, artifacts,
            adopted=adopted, partition=partition,
        )
        self.assertIsNone(blocked)
        self.assertEqual(impl, {'scope': 'U1', 'base': hist_base, 'head': checked, 'attempt': 1})

        # Negative: unauthorized post-audit edit to workflow journal is still rejected.
        (self.cwd / code_log).write_text('forged post-audit journal edit\n')
        self.git(self.cwd, 'add', str(code_log))
        self.git(self.cwd, 'commit', '-qm', 'forged journal edit')
        bad_head = self.git(self.cwd, 'rev-parse', 'HEAD')
        bad_tree = self.git(self.cwd, 'rev-parse', f'{bad_head}^{{tree}}')
        bad_nodes = src_mod._Nodes({'loop_rounds': []}, {'nodes': []})
        bad_nodes.archived = [
            (mpath, {'node_id': 'modules.implement', 'state': 'completed', 'order': 1, 'attempt': 1,
                     'output': json.dumps(receipt)}),
            (mpath, {'node_id': 'modules.impl_verified', 'state': 'failed', 'order': 2, 'attempt': 1,
                     'checkout': {'kind': 'git', 'commit': bad_head, 'tree': bad_tree,
                                  'worktree': {'status': 'clean'}}}),
        ]
        bad_impl, bad_blocked = src_mod._implementation_delivery(
            git, Path(PLAN), bad_head, scope, mpath, bad_nodes, artifacts,
            adopted=adopted, partition=partition,
        )
        self.assertIsNone(bad_impl)
        self.assertEqual(bad_blocked, 'source implementation delivery changed a protected path')

    def test_chained_adoption_carried_clean_review_acceptance_key_order_and_verification_binding(self):
        self.version('0.11.4')
        (self.cwd / PLAN).write_text('## U1. First\n## U2. Second\n')
        self.git(self.cwd, 'add', PLAN)
        self.git(self.cwd, 'commit', '-qm', 'two-unit plan')
        self.rev = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.run['metadata']['inputs']['rev'] = self.rev
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': self.rev})
        orig_groups = [
            {'refs': ['U1'], 'reason': 'first unit', 'acceptance': 'original detailed U1 acceptance criteria'},
            {'refs': ['U2'], 'reason': 'second unit', 'acceptance': 'original detailed U2 acceptance criteria'},
        ]
        historical = self.record_partition(orig_groups)
        hist_base = historical['partition_sha']
        code, journal = wc.plan_journal_paths(PLAN)

        (self.cwd / 'u1.py').write_text('u1 = 1\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'implement U1')
        u1_reviewed = self.git(self.cwd, 'rev-parse', 'HEAD')

        # Insertion-order superseded evidence entry (with >240-char commands_run to exercise sup_cmds truncation too).
        superseded_entry_insertion = {
            'target': 'U1',
            'behavior_changed': True,
            'commands_run': [
                {'command': 'pytest -q tests/test_superseded_very_long_suite_one.py -k test_case_one',
                 'status': 'passed',
                 'outcome': '1 passed with detailed boundary assertions verified cleanly'},
                {'command': 'pytest -q tests/test_superseded_very_long_suite_two.py -k test_case_two',
                 'status': 'passed',
                 'outcome': '8 passed in 0.9s'},
            ],
            'tests_added_or_changed': ['tests/test_u1.py'],
        }
        u1_ver_insertion = {
            'driver': ['git diff --check'],
            'reported': 'u1 checks passed',
            'evidence': {
                'behavior_change': True,
                'has_code_diff': True,
                'entries': [{
                    'target': 'U1',
                    'behavior_changed': True,
                    'existing_tests_inspected': [],
                    'tests_added_or_changed': ['tests/test_u1.py'],
                    'tests_reused_unchanged': [],
                    'red_or_characterization': None,
                    'commands_run': [{'command': 'pytest -q', 'outcome': '1 passed', 'status': 'passed'}],
                    'exception_reason': None,
                }],
                'superseded': [{'sha': u1_reviewed, 'entry': superseded_entry_insertion}],
                'observation_history': [
                    [{
                        'target': 'U1',
                        'commands_run': [{'command': 'pytest -q', 'status': 'failed', 'outcome': '1 failed'}],
                        'failure': 'first run failed',
                    }],
                    [{
                        'target': 'U1',
                        'commands_run': [
                            {'command': 'pytest -q tests/test_very_long_module_name_one.py -k test_case_alpha',
                             'status': 'failed',
                             'outcome': '1 failed, assertion mismatch on detailed boundary payload check'},
                            {'command': 'pytest -q tests/test_very_long_module_name_two.py -k test_case_beta',
                             'status': 'passed',
                             'outcome': '12 passed in 1.2s'},
                        ],
                    }],
                ],
            },
        }
        u1_report = {'coverage_complete': True, 'findings': [], 'blockers': [],
                     'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': 'clean'}

        def commit_clean_u1(ver_for_journal):
            u1_state = pm.record_completion(
                pm.initial_state(PLAN, RUN, self.rev, self.rev, code.name, orig_groups, b''),
                'U1', u1_reviewed, ver_for_journal,
            )
            (self.cwd / journal).write_text(pm.render_run(u1_state))
            (self.cwd / code).write_text(f'\n## U1 @ {u1_reviewed}\n\nNo findings.\n')
            self.git(self.cwd, 'add', str(code), str(journal))
            self.git(self.cwd, 'commit', '-qm', 'code review (U1): no findings')
            return self.git(self.cwd, 'rev-parse', 'HEAD')

        u1_clean = commit_clean_u1(u1_ver_insertion)

        # First adoption (Run B) replaced Acceptance text, sorted evidence keys (sort_keys=True),
        # and persisted scope/base/sha inside completed_reviews['U1']['verification'].
        u1_ver_sorted = json.loads(json.dumps(u1_ver_insertion, sort_keys=True))
        adopted_groups = [
            {'refs': ['U1'], 'reason': 'first unit',
             'acceptance': 'Use the acceptance criteria in the currently approved unit text and shared plan requirements.'},
            {'refs': ['U2'], 'reason': 'second unit',
             'acceptance': 'Use the acceptance criteria in the currently approved unit text and shared plan requirements.'},
        ]
        aid = 'abcdef445566abcdef445566'
        entry = f'\n## Adopt prior run progress {aid}\n\n- carried clean U1\n'
        prefix = (self.cwd / journal).read_bytes() + entry.encode()
        adopted_state = pm.record_completion(
            pm.initial_state(PLAN, RUN, u1_clean, u1_clean, code.name, adopted_groups, prefix),
            'U1', u1_reviewed, u1_ver_sorted,
        )
        (self.cwd / journal).write_bytes(prefix + pm.render_run(adopted_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        audit = self.git(self.cwd, 'rev-parse', 'HEAD')

        self.rev = u1_clean
        self.run['metadata']['inputs'].update(rev=u1_clean, adoption=aid)
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': u1_clean})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': u1_clean, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': adopted_groups})
        self.put('modules-state', adopted_state)
        self.put('completed', {'U1': u1_clean})
        self.record['nodes'] = [{'node_id': 'intake', 'state': 'completed'}]
        self.run['loop_rounds'] = []

        enriched_ver = {**u1_ver_sorted, 'scope': 'U1', 'base': hist_base, 'sha': u1_reviewed}
        base_proof = {
            'scope': 'U1', 'outcome': 'clean', 'round': 1, 'base': hist_base, 'reviewed': u1_reviewed,
            'commit': u1_clean, 'patch_sha256': '0' * 64, 'verification': enriched_ver, 'report': u1_report,
        }
        auth = {'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'Carry U1', 'execution': 'on-behalf'}

        def load_with_proof(proof_entry):
            record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=u1_clean,
                          authorization=auth, context={
                              'partition': {'reviewed_sha': hist_base, 'partition_sha': hist_base, 'modules': adopted_groups},
                              'completed': {'U1': u1_clean}, 'skipped': {},
                              'completed_reviews': {'U1': proof_entry},
                              'policy': {'route': {'provider': 'codex'}},
                              'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
                              'active': None, 'next_stage': 'U2:implement', 'require_independent_peer': False,
                              'authorization_reasons': [],
                          })
            with patch('adoption_launch.inspect_record', return_value=record), \
                 patch('adoption_launch._proofs', return_value=RUN):
                return self.load()

        # Positive: chained adoption accepts different Acceptance text, key-order difference in - Verification:,
        # and already-enriched scope/base/sha on review['verification'].
        loaded = load_with_proof(dict(base_proof))
        self.assertEqual(len(loaded['reviews']), 1)
        self.assertEqual(loaded['reviews'][0]['verification'], enriched_ver)

        # Negative 1: disagreement in driver, reported, or evidence is still refused.
        for bad_ver in (
            {**enriched_ver, 'driver': ['git diff --check', 'pytest']},
            {**enriched_ver, 'reported': 'tampered'},
            {**enriched_ver, 'evidence': {**u1_ver_sorted['evidence'], 'behavior_change': False}},
        ):
            with self.assertRaisesRegex(ValueError, 'review verification disagrees with module journal'):
                load_with_proof({**base_proof, 'verification': bad_ver})

        # Negative 2: disagreement in scope, base, or sha (or partial binding) on review['verification'] is still refused.
        for bad_binding in (
            {'scope': 'U2'},
            {'base': '1' * 40},
            {'sha': '2' * 40},
        ):
            with self.assertRaisesRegex(ValueError, 'review verification disagrees with module journal'):
                load_with_proof({**base_proof, 'verification': {**enriched_ver, **bad_binding}})
        partial_binding = {k: v for k, v in enriched_ver.items() if k != 'sha'}
        with self.assertRaisesRegex(ValueError, 'review verification disagrees with module journal'):
            load_with_proof({**base_proof, 'verification': partial_binding})

        # Negative 2b: tampered superseded evidence value, tampered truncated observation commands_run,
        # OR truncated clean-commit commands_run vs untruncated 238-240 char audit commands_run is refused.
        for mutate in (
            lambda v: v['evidence']['superseded'][0]['entry']['commands_run'][0].__setitem__('outcome', '999 passed'),
            lambda v: v['evidence']['observation_history'][1][0]['commands_run'][0].__setitem__('status', 'passed'),
        ):
            self.git(self.cwd, 'checkout', '-q', '-B', 'tampered-clean-ver', u1_reviewed)
            tampered_u1_ver = json.loads(json.dumps(u1_ver_insertion))
            mutate(tampered_u1_ver)
            tampered_clean = commit_clean_u1(tampered_u1_ver)
            tampered_prefix = (self.cwd / journal).read_bytes() + entry.encode()
            tampered_adopted_state = pm.record_completion(
                pm.initial_state(PLAN, RUN, tampered_clean, tampered_clean, code.name, adopted_groups, tampered_prefix),
                'U1', u1_reviewed, u1_ver_sorted,
            )
            (self.cwd / journal).write_bytes(tampered_prefix + pm.render_run(tampered_adopted_state).encode())
            (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
            self.git(self.cwd, 'add', str(code), str(journal))
            self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
            tampered_audit = self.git(self.cwd, 'rev-parse', 'HEAD')
            self.run['metadata']['inputs'].update(rev=tampered_clean, adoption=aid)
            self.put('run', {**json.loads(self.path('run').read_text()), 'rev': tampered_clean, 'branch': 'tampered-clean-ver'})
            self.put('adoption', {'id': aid, 'audit': tampered_audit, 'active': None, 'next_stage': 'U2:implement',
                                  'require_independent_peer': False})
            self.put('partition', {'reviewed_sha': tampered_clean, 'partition_sha': tampered_audit, 'historical_base': hist_base,
                                   'modules': adopted_groups})
            self.put('modules-state', tampered_adopted_state)
            self.put('completed', {'U1': tampered_clean})
            tampered_record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=tampered_clean,
                                   authorization=auth, context={
                                       'partition': {'reviewed_sha': hist_base, 'partition_sha': hist_base, 'modules': adopted_groups},
                                       'completed': {'U1': tampered_clean}, 'skipped': {},
                                       'completed_reviews': {'U1': {**base_proof, 'commit': tampered_clean}},
                                       'policy': {'route': {'provider': 'codex'}},
                                       'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
                                       'active': None, 'next_stage': 'U2:implement', 'require_independent_peer': False,
                                       'authorization_reasons': [],
                                   })
            with patch('adoption_launch.inspect_record', return_value=tampered_record), \
                 patch('adoption_launch._proofs', return_value=RUN):
                with self.assertRaisesRegex(ValueError, 'verification journal section was not recorded in the clean review commit'):
                    self.load()
        self.git(self.cwd, 'checkout', '-q', self.branch)
        self.run['metadata']['inputs'].update(rev=u1_clean, adoption=aid)
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': u1_clean, 'branch': self.branch})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': u1_clean, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': adopted_groups})
        self.put('modules-state', adopted_state)
        self.put('completed', {'U1': u1_clean})

        # Negative 2b-boundary: untruncated 239-char expected_cmds must NOT match a truncated 240-char commands_run sharing its first 237 chars.
        import journal_canonicalize as jcanon
        import verification_evidence as ve
        base_cmd = {'command': 'pytest -q tests/test_boundary.py', 'outcome': 'x' * 150, 'status': 'passed'}
        while len(ve._visible_text([base_cmd])) < 239:
            base_cmd['outcome'] += 'x'
        self.assertEqual(len(ve._visible_text([base_cmd])), 239)
        longer_cmds = [base_cmd, {'command': 'pytest -q extra', 'outcome': 'failed', 'status': 'failed'}]
        truncated_line = f"- Verification: Driver checks passed (`git diff --check`); evidence: Prior untrusted observation (not current proof): commands_run={ve.quote_untrusted(longer_cmds)}"
        expected_line = f"- Verification: Driver checks passed (`git diff --check`); evidence: Prior untrusted observation (not current proof): commands_run={ve.quote_untrusted([base_cmd])}"
        ev_239 = {'observation_history': [[{'commands_run': [base_cmd]}]]}
        self.assertNotEqual(
            jcanon.canonicalize_summary_line(truncated_line, evidence=ev_239),
            jcanon.canonicalize_summary_line(expected_line, evidence=ev_239),
        )

        # Negative 2c: missing verification section in adoption audit commit is still refused.
        self.git(self.cwd, 'checkout', '-q', '-b', 'missing-audit-ver', u1_clean)
        empty_audit_state = pm.initial_state(PLAN, RUN, u1_clean, u1_clean, code.name, adopted_groups, prefix)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(empty_audit_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        bad_audit_only = self.git(self.cwd, 'rev-parse', 'HEAD')
        # Later commit restores adopted_state at HEAD so _partition succeeds while audit commit lacked U1 verification.
        (self.cwd / journal).write_bytes(prefix + pm.render_run(adopted_state).encode())
        self.git(self.cwd, 'add', str(journal))
        self.git(self.cwd, 'commit', '-qm', 'late journal edit')
        self.put('run', {**json.loads(self.path('run').read_text()), 'branch': 'missing-audit-ver'})
        self.put('adoption', {'id': aid, 'audit': bad_audit_only, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': u1_clean, 'partition_sha': bad_audit_only, 'historical_base': hist_base,
                               'modules': adopted_groups})
        with self.assertRaisesRegex(ValueError, 'verification journal section was not recorded in the adoption audit commit'):
            load_with_proof(dict(base_proof))
        self.git(self.cwd, 'checkout', '-q', self.branch)
        self.put('run', {**json.loads(self.path('run').read_text()), 'branch': self.branch})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': u1_clean, 'partition_sha': audit, 'historical_base': hist_base,
                               'modules': adopted_groups})

        # Negative 3: original clean review commit missing its verification entry is still refused.
        self.git(self.cwd, 'checkout', '-q', '-b', 'missing-ver-branch', u1_reviewed)
        pending_state = pm.initial_state(PLAN, RUN, self.rev, self.rev, code.name, orig_groups, b'')
        (self.cwd / journal).write_text(pm.render_run(pending_state))
        (self.cwd / code).write_text(f'\n## U1 @ {u1_reviewed}\n\nNo findings.\n')
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'code review (U1): no findings')
        bad_clean = self.git(self.cwd, 'rev-parse', 'HEAD')
        bad_prefix = (self.cwd / journal).read_bytes() + entry.encode()
        bad_adopted_state = pm.record_completion(
            pm.initial_state(PLAN, RUN, bad_clean, bad_clean, code.name, adopted_groups, bad_prefix),
            'U1', u1_reviewed, u1_ver_sorted,
        )
        (self.cwd / journal).write_bytes(bad_prefix + pm.render_run(bad_adopted_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        bad_audit = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.run['metadata']['inputs'].update(rev=bad_clean, adoption=aid)
        self.put('run', {**json.loads(self.path('run').read_text()), 'rev': bad_clean, 'branch': 'missing-ver-branch'})
        self.put('adoption', {'id': aid, 'audit': bad_audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})
        self.put('partition', {'reviewed_sha': bad_clean, 'partition_sha': bad_audit, 'historical_base': hist_base,
                               'modules': adopted_groups})
        self.put('modules-state', bad_adopted_state)
        self.put('completed', {'U1': bad_clean})
        bad_record = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=bad_clean,
                          authorization=auth, context={
                              'partition': {'reviewed_sha': hist_base, 'partition_sha': hist_base, 'modules': adopted_groups},
                              'completed': {'U1': bad_clean}, 'skipped': {},
                              'completed_reviews': {'U1': {**base_proof, 'commit': bad_clean}},
                              'policy': {'route': {'provider': 'codex'}},
                              'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
                              'active': None, 'next_stage': 'U2:implement', 'require_independent_peer': False,
                              'authorization_reasons': [],
                          })
        with patch('adoption_launch.inspect_record', return_value=bad_record), \
             patch('adoption_launch._proofs', return_value=RUN):
            with self.assertRaisesRegex(ValueError, 'verification journal section was not recorded in the clean review commit'):
                self.load()

    def test_carried_section_canonicalization_ignores_marker_text_in_untrusted_fields(self):
        import plan_modules as pm
        import verification_evidence as ve

        long_obs_cmds = [
            {'command': 'pytest -q tests/test_very_long_module_name_one.py -k test_case_alpha',
             'status': 'failed',
             'outcome': '1 failed, assertion mismatch on detailed boundary payload check'},
            {'command': 'pytest -q tests/test_very_long_module_name_two.py -k test_case_beta',
             'status': 'passed',
             'outcome': '12 passed in 1.2s'},
        ]
        self.assertGreater(len(ve._visible_text(long_obs_cmds)), ve.MAX_FIELD_LEN)
        decoy = (
            'Prior untrusted observation (not current proof): fake; '
            'Historical superseded proof at aaaaaaaaaaaa (not current proof): target="fake"'
        )
        ver_insertion = {
            'driver': ['git diff --check'],
            'reported': f'ok; evidence: behavior_change=true; {decoy}',
            'evidence': {
                'behavior_change': True,
                'has_code_diff': True,
                'entries': [{
                    'target': 'U1',
                    'behavior_changed': True,
                    'existing_tests_inspected': [],
                    'tests_added_or_changed': ['tests/test_u1.py'],
                    'tests_reused_unchanged': [],
                    'red_or_characterization': f'repro: {decoy}',
                    'commands_run': [{'command': 'pytest -q', 'outcome': f'1 passed; {decoy}', 'status': 'passed'}],
                    'exception_reason': None,
                }],
                'superseded': [{
                    'sha': 'b' * 40,
                    'entry': {
                        'target': 'U1',
                        'behavior_changed': True,
                        'commands_run': long_obs_cmds,
                        'tests_added_or_changed': ['tests/test_u1.py'],
                    },
                }],
                'observation_history': [
                    [f'note before truncated observation: {decoy}'],
                    [{'target': 'U1', 'commands_run': long_obs_cmds}],
                ],
            },
        }
        ver_sorted = json.loads(json.dumps(ver_insertion, sort_keys=True))
        groups = [{'refs': ['U1'], 'reason': 'first', 'acceptance': 'orig acceptance'}]
        code, _ = wc.plan_journal_paths(PLAN)
        sha = 'c' * 40
        pre_state = pm.record_completion(
            pm.initial_state(PLAN, RUN, sha, sha, code.name, groups, b''), 'U1', sha, ver_insertion,
        )
        adopted_groups = [{'refs': ['U1'], 'reason': 'first', 'acceptance': 'adopted acceptance'}]
        adopted_state = pm.record_completion(
            pm.initial_state(PLAN, RUN, sha, sha, code.name, adopted_groups, b''), 'U1', sha, ver_sorted,
        )
        pre_journal = pm.render_run(pre_state)
        title = f"1. {adopted_state['modules'][0]['scope']}"
        heading = f'\n### {title}\n'
        rendered_adopted = pm.render_run(adopted_state)
        expected_section = heading + rendered_adopted.split(heading, 1)[1].split('\n### ', 1)[0].rstrip() + '\n'

        # Positive: decoy markers in reported, entries, and non-dict observation strings do NOT shift
        # sup_idx/obs_idx before >240-char truncated commands_run entries.
        self.assertTrue(pm.carried_section_recorded(pre_journal, title, expected_section, verification=ver_sorted))

        # Negative 1: mutating the truncated observation commands_run is still rejected.
        tampered = json.loads(json.dumps(ver_insertion))
        tampered['evidence']['observation_history'][1][0]['commands_run'][0]['status'] = 'passed'
        tampered_journal = pm.render_run(pm.record_completion(
            pm.initial_state(PLAN, RUN, sha, sha, code.name, groups, b''), 'U1', sha, tampered,
        ))
        self.assertFalse(pm.carried_section_recorded(tampered_journal, title, expected_section, verification=ver_sorted))

        # Negative 2: mutating reported text is still rejected.
        tampered_reported = json.loads(json.dumps(ver_insertion))
        tampered_reported['reported'] = 'different reported text'
        tampered_reported_journal = pm.render_run(pm.record_completion(
            pm.initial_state(PLAN, RUN, sha, sha, code.name, groups, b''), 'U1', sha, tampered_reported,
        ))
        self.assertFalse(pm.carried_section_recorded(
            tampered_reported_journal, title, expected_section, verification=ver_sorted,
        ))

        # Negative 3: missing - Acceptance: or altered metadata lines (- Status:, - Reason:, - Reviewed commit:) are rejected.
        no_acceptance = '\n'.join(ln for ln in pre_journal.splitlines() if not ln.startswith('- Acceptance: ')) + '\n'
        self.assertFalse(pm.carried_section_recorded(no_acceptance, title, expected_section, verification=ver_sorted))
        for old_line, new_line in (
            ('- Status: Completed', '- Status: Pending'),
            ('- Reason: first', '- Reason: altered'),
            (f'- Reviewed commit: `{sha}`', f'- Reviewed commit: `{"d" * 40}`'),
        ):
            self.assertIn(old_line, pre_journal)
            altered = pre_journal.replace(old_line, new_line, 1)
            self.assertFalse(pm.carried_section_recorded(altered, title, expected_section, verification=ver_sorted))
