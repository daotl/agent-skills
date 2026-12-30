"""End-to-end replay tests for chained adoption after verified overlapping module fixes."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import adoption_evidence as ae
import adoption_ledger as ledger
import adoption_run as adoption
import adoption_sources as src_mod
import execute_plan as d
import plan_modules as pm
import test_adoption_ledger as fixtures
from verification_fixture import make_entry, make_impl_receipt
import workflow_config as wc


class ChainedAdoptionReplayTest(unittest.TestCase):
    setUp = fixtures.AdoptionLedgerTest.setUp
    commit = fixtures.AdoptionLedgerTest.commit

    def test_chained_adoption_after_verified_overlapping_module_fix_verifies_and_enters_review(self):
        base_plan = '## Decisions\n\n- D1: initial\n\n' + self.plan.read_text()
        self.plan.write_text(base_plan)
        orig_rev = self.commit('approve initial plan')
        orig_groups = [
            dict(refs=['U1'], reason='first', acceptance='check U1'),
            dict(refs=['U5'], reason='fifth', acceptance='check U5'),
            dict(refs=['U2'], reason='second', acceptance='original detailed U2 acceptance criteria'),
            dict(refs=['U3'], reason='third', acceptance='check U3'),
        ]
        code_log, mod_log = wc.plan_journal_paths(self.plan)
        run_a_id = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
        run_b_id = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
        run_c_id = 'cccccccc-cccc-4ccc-8ccc-cccccccccccc'
        state_a = pm.initial_state(self.plan, run_a_id, orig_rev, orig_rev, code_log.name, orig_groups, b'')
        mod_log.write_text(pm.render_run(state_a))
        part_a_sha = self.commit(pm.PARTITION_SUBJECT)
        skip_auth = {'authorized_by': 'human', 'executed_by': 'human', 'execution': 'direct-human', 'reason': 'already done'}
        jump_id = '999999999999999999999999'
        recorded_at = '2026-12-28T10:00:00Z'
        jump_heading = f'jump to U2 @ {part_a_sha} — skipped_by_human'
        jump_payload = {
            'authorization': skip_auth, 'from_head': part_a_sha, 'target': 'U2',
            'jump_id': jump_id, 'parent_run_id': run_a_id, 'created_at': recorded_at,
            'skipped_modules': ['U1', 'U5'],
        }
        state_a = pm.record_skip(state_a, ['U1', 'U5'], dict(
            head=part_a_sha, target='U2', log_heading=jump_heading,
            authorized_by='human', executed_by='human', execution='direct-human', reason='already done',
            jump_id=jump_id, parent_run_id=run_a_id, recorded_at=recorded_at,
        ))
        mod_log.write_text(pm.render_run(state_a))
        code_log.write_text(f'\n## {jump_heading}\n\n    {json.dumps(jump_payload)}\n')
        skip_sha = self.commit('execute-plan: jump to U2 (skipped_by_human)')
        skip_map = {
            u: dict(status='skipped_by_human', jump_commit=skip_sha, from_head=part_a_sha, target='U2',
                    authorization=skip_auth, jump_id=jump_id, parent_run_id=run_a_id, recorded_at=recorded_at)
            for u in ('U1', 'U5')
        }

        # Run A: U2 implemented and reviewed cleanly with insertion-order superseded evidence.
        Path('shared.py').write_text('VALUE = 1\n')
        Path('test_u2.py').write_text('import shared\nassert shared.VALUE >= 1\n')
        u2_reviewed = self.commit('implement U2')
        u2_ver_insertion = {
            'driver': ['git diff --check'],
            'reported': 'u2 ok',
            'evidence': {
                'behavior_change': True,
                'has_code_diff': True,
                'entries': [make_entry('U2', added=['test_u2.py'], commands=[('python3 test_u2.py', 'passed')])],
                'superseded': [{
                    'sha': u2_reviewed,
                    'entry': {
                        'target': 'U2',
                        'behavior_changed': True,
                        'commands_run': [{'command': 'python3 test_u2.py', 'outcome': 'ok', 'status': 'passed'}],
                    },
                }],
            },
        }
        state_a = pm.record_completion(state_a, 'U2', u2_reviewed, u2_ver_insertion)
        mod_log.write_text(pm.render_run(state_a))
        code_log.write_text(code_log.read_text() + f'\n## U2 @ {u2_reviewed}\n\nNo findings.\n')
        u2_clean = self.commit('code review (U2): no findings')
        u2_patch_sha = ledger.patch_summary(d, skip_sha, u2_reviewed, ledger.journal_paths(self.plan))['sha256']

        # Shared plan revised before Run B adopts Run A.
        self.plan.write_text(base_plan.replace('- D1: initial', '- D1: initial\n- D2: bounds rule'))
        rev_b = self.commit('revise shared plan for Run B')
        aid_b = '1234abcd1234abcd1234abcd'
        adopted_groups = [
            *orig_groups[:2],
            dict(refs=['U2'], reason='second',
                 acceptance='Use the acceptance criteria in the currently approved unit text and shared plan requirements.'),
            dict(refs=['U3'], reason='third',
                 acceptance='Use the acceptance criteria in the currently approved unit text and shared plan requirements.'),
        ]
        u2_ver_sorted = json.loads(json.dumps(u2_ver_insertion, sort_keys=True))
        audit_entry_b = f'\n## Adopt prior run progress {aid_b}\n\n- carried U2 clean, next U3:implement\n'
        prefix_b = mod_log.read_bytes() + audit_entry_b.encode()
        state_b = pm.initial_state(self.plan, run_b_id, rev_b, rev_b, code_log.name, adopted_groups, prefix_b)
        for u in ('U1', 'U5'):
            state_b = pm.record_skip(state_b, [u], dict(
                head=part_a_sha, target='U2', log_heading=f'Adopt prior run progress {aid_b}',
                authorized_by='human', executed_by='human', execution='direct-human', reason='already done',
                jump_id=jump_id, parent_run_id=run_a_id, recorded_at=recorded_at,
            ))
        state_b = pm.record_completion(state_b, 'U2', u2_reviewed, u2_ver_sorted)
        mod_log.write_bytes(prefix_b + pm.render_run(state_b).encode())
        code_log.write_text(code_log.read_text() + audit_entry_b)
        audit_b = self.commit('execute-plan: adopt prior run progress ' + aid_b)

        # Run B: U3 finishes implementation, simplification, and 4 review/fix rounds touching shared.py.
        Path('shared.py').write_text('VALUE = 2\n')
        Path('u3.py').write_text('U3 = 1\n')
        u3_impl = self.commit('implement U3')
        Path('u3.py').write_text('U3 = 2\n')
        u3_simp = self.commit('simplify U3')
        cur_sha = u3_simp
        review_rounds = []
        for r in range(1, 5):
            Path('shared.py').write_text(f'VALUE = {2 + r}\n')
            code_log.write_text(code_log.read_text() + f'\n## U3 @ {cur_sha}\n\n- r{r} finding\n')
            next_sha = self.commit('code review (U3): apply findings')
            review_rounds.append((r, cur_sha, next_sha))
            cur_sha = next_sha
        u3_verified = cur_sha

        # Build Run B worktree/artifacts so load_source reads the real stopped source run.
        repo_root = Path.cwd().resolve()
        src_root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        src_wt = src_root / 'run-b-worktree'
        d.git('worktree', 'add', '-qb', 'execute-plan/run-b', str(src_wt), u3_verified)
        src_gitdir = Path(d.git('-C', str(src_wt), 'rev-parse', '--absolute-git-dir')).resolve()
        src_home = src_gitdir / 'execute-plan-runtime'
        (src_home / 'scripts').mkdir(parents=True)
        (src_home / 'scripts' / 'execute_plan.py').write_text('raise AssertionError("executed source driver")\n')
        (src_home / 'assets').mkdir()
        (src_home / 'SKILL.md').write_text('---\nname: execute-plan\nmetadata:\n  version: "0.11.4"\n---\n')
        src_arts = src_root / 'artifacts' / 'runs' / run_b_id
        src_arts.mkdir(parents=True, exist_ok=True)

        def put_src(key, val):
            (src_arts / f'execute-plan-{key}.json').write_text(json.dumps(val))

        put_src('run', {'run_id': run_b_id, 'workspace': str(src_wt), 'git_dir': str(src_gitdir),
                        'artifacts_dir': str(src_arts), 'branch': 'execute-plan/run-b', 'rev': rev_b,
                        'plan': str(self.plan)})
        put_src('plan', str(self.plan))
        put_src('adoption', {'id': aid_b, 'audit': audit_b, 'active': None, 'next_stage': 'U3:implement',
                             'require_independent_peer': False})
        put_src('partition', {'reviewed_sha': rev_b, 'partition_sha': audit_b, 'historical_base': part_a_sha,
                              'modules': adopted_groups})
        put_src('modules-state', state_b)
        put_src('completed', {'U2': u2_clean})
        put_src('skipped', skip_map)
        u3_base = audit_b
        other_modules = [
            {'module_index': j + 1, 'scope': ','.join(adopted_groups[j]['refs']), **adopted_groups[j],
             'status': 'skipped' if ','.join(adopted_groups[j]['refs']) in skip_map else 'completed'}
            for j in range(3)
        ]
        u3_scope = dict(
            scope='U3', base=u3_base, plan=str(self.plan), review_plan=None, reason='third',
            acceptance=adopted_groups[3]['acceptance'], approved_sha=rev_b, reviewed_sha=rev_b,
            refs=['U3'], module_index=4, module_count=4, is_whole_plan=False, other_modules=other_modules,
            allowed_scope={'editable': 'Repository files needed to implement and test only the active module, excluding protected paths.',
                           'protected_paths': wc.protected_path_specs('docs/plans'),
                           'excluded_modules': ['U1', 'U5', 'U2'], 'must_commit_cleanly': True, 'no_publish': True},
        )
        put_src('scope', u3_scope)
        put_src('impl-verified', ['U3', u3_base, u3_impl])
        put_src('impl-handoff', {'scope': 'U3', 'base': u3_base, 'impl_head': u3_impl})
        put_src('verified', ['U3', u3_base, u3_verified])
        put_src('verification', dict(scope='U3', base=u3_base, sha=u3_verified, driver=['git diff --check'],
                                     reported='u3 verified', evidence={'behavior_change': True, 'entries': []}))
        put_src('simplify', {'status': 'applied', 'head': u3_simp, 'scope': 'U3', 'base': u3_base, 'impl_head': u3_impl})

        policy = adoption.pinned_policy(d, d.HOME, rev_b)
        u2_report = {'coverage_complete': True, 'findings': [], 'blockers': [],
                     'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': 'clean'}
        u2_proof = {
            'scope': 'U2', 'outcome': 'clean', 'round': 1, 'base': skip_sha, 'reviewed': u2_reviewed,
            'commit': u2_clean, 'patch_sha256': u2_patch_sha,
            'verification': {**u2_ver_sorted, 'scope': 'U2', 'base': skip_sha, 'sha': u2_reviewed},
            'report': u2_report,
        }
        record_b = dict(
            id=aid_b, workspace=str(src_wt), digest='record-b-digest', rev=rev_b,
            authorization={'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'adopt Run A', 'execution': 'on-behalf'},
            context={
                'partition': {'reviewed_sha': orig_rev, 'partition_sha': part_a_sha, 'modules': adopted_groups},
                'completed': {'U2': u2_clean}, 'skipped': skip_map,
                'completed_reviews': {'U2': u2_proof},
                'policy': policy,
                'plan_result': None,
                'original_limits': {'plan_review': 3, 'code_review': 5, 'final_review': 3},
                'active': None, 'next_stage': 'U3:implement', 'require_independent_peer': False,
                'authorization_reasons': ['plan_revision_changed'],
            },
        )
        mod_path = [{'groupId': 'modules', 'iteration': 1}]
        loop_rounds = [
            {'loop_group_path': mod_path, 'nodes': [
                {'node_id': 'modules.module', 'state': 'completed', 'output': json.dumps(u3_scope)},
                {'node_id': 'modules.implement', 'state': 'completed',
                 'output': json.dumps({'status': 'complete', 'not_published': True, 'verification': 'ok'})},
                {'node_id': 'modules.impl_verified', 'state': 'completed', 'output': 'verified'},
                {'node_id': 'modules.simplify', 'state': 'completed', 'output': json.dumps({'status': 'applied'})},
                {'node_id': 'modules.verified', 'state': 'completed', 'output': 'verified'},
                {'node_id': 'modules.review_code', 'state': 'failed', 'error': 'quota exceeded'},
            ]},
            *[
                {'loop_group_path': [*mod_path, {'groupId': 'review_code', 'iteration': r}], 'nodes': [
                    {'node_id': 'modules.review_code.code_sha', 'state': 'completed', 'output': reviewed_sha},
                    {'node_id': 'modules.review_code.code_receipt', 'state': 'completed',
                     'output': json.dumps({'coverage_complete': True, 'blockers': [], 'findings': [f'r{r} finding'],
                                           'decisions': [], 'missing_tasks': [], 'prerequisites': [], 'summary': f'round {r}'})},
                    {'node_id': 'modules.review_code.fix_verified', 'state': 'completed', 'output': 'verified'},
                    {'node_id': 'modules.review_code.code_result', 'state': 'completed', 'output': 'again'},
                ]}
                for r, reviewed_sha, _ in review_rounds
            ],
        ]
        events = [
            {'id': 'ev-1', 'event_order': 1, 'event_type': 'node_completed', 'workflow_run_id': run_b_id,
             'step_name': 'modules.impl_verified',
             'data': {'invocation': {'loopPath': mod_path}, 'node_output': 'verified',
                      'attempt': {'id': 1, 'checkoutStart': {'kind': 'git', 'commit': u3_impl,
                                                             'tree': d.git('rev-parse', f'{u3_impl}^{{tree}}'),
                                                             'worktree': {'status': 'clean'}}}}},
            {'id': 'ev-2', 'event_order': 2, 'event_type': 'node_completed', 'workflow_run_id': run_b_id,
             'step_name': 'modules.verified',
             'data': {'invocation': {'loopPath': mod_path}, 'node_output': 'verified',
                      'attempt': {'id': 1, 'checkoutStart': {'kind': 'git', 'commit': u3_verified,
                                                             'tree': d.git('rev-parse', f'{u3_verified}^{{tree}}'),
                                                             'worktree': {'status': 'clean'}}}}},
        ]
        src_record = {'run_id': run_b_id, 'status': 'failed', 'artifacts': {'root': str(src_arts)},
                      'first_failed_node': 'modules.code_review', 'nodes': [{'node_id': 'intake', 'state': 'completed'}]}
        src_run = {'id': run_b_id, 'workflow_name': 'execute-plan', 'working_path': str(src_wt),
                   'status': 'failed', 'completed_at': '2026-12-29T10:00:00Z', 'codebase_id': 'repo-id',
                   'output_root': str(src_root), 'terminal_record': src_record, 'loop_rounds': loop_rounds,
                   'metadata': {'inputs': {'home': str(src_home), 'plan': str(self.plan), 'rev': rev_b, 'adoption': aid_b},
                                'workflow_source': {'origin': str(src_home / 'assets')}}}

        def fake_archon(*args):
            if args == ('workflow', 'get', run_b_id, '--verbose'):
                return src_run
            if args == ('project', 'list'):
                return {'projects': [{'id': 'repo-id', 'kind': 'repo', 'default_cwd': str(repo_root)}]}
            if args == ('workflow', 'get', run_b_id, '--events', '--verbose'):
                return {**src_run, 'events': events}
            raise AssertionError(args)

        # Destination adds one single-parent (U3)-attributed fix commit on top of u3_verified touching shared.py.
        Path('shared.py').write_text('VALUE = 4\n')
        Path('test_u3.py').write_text('import shared, u3\nassert shared.VALUE == 4 and u3.U3 == 2\n')
        u3_fix = self.commit('fix(bounds): tighten U3 check (U3)')

        with patch('adoption_launch.inspect_record', return_value=record_b), \
             patch('adoption_launch._proofs', return_value=run_b_id):
            loaded = src_mod.load_source(d, run_b_id, self.plan, repo_root / '.git', archon_fn=fake_archon)
        loaded['review_policy'] = policy

        dest_policy = adoption.pinned_policy(d, d.HOME, u3_fix)
        ctx = ledger.select_prefix(d, self.plan, u3_fix, [loaded], None, policy=dest_policy)
        self.assertTrue(ctx['available'])
        self.assertEqual(ctx['next_stage'], 'U3:verify')
        self.assertEqual(ctx['completed'], {'U2': u2_clean})
        self.assertEqual([r['scope'] for r in ctx['recheck']], ['U2'])
        self.assertEqual(ctx['active']['scope'], 'U3')
        self.assertEqual(ctx['active']['imports'], [u3_fix])
        self.assertEqual(ctx['active']['used_rounds'], 4)
        self.assertFalse(ctx['active']['needs_simplify'])
        self.assertIn('imported_commits', ctx['authorization_reasons'])

        # approve --adopt -> verification on destination HEAD -> enters U3:review without redoing implement or simplify.
        ctx.update(plan=str(self.plan), rev=u3_fix, source_runs=[], linked=None, policy=dest_policy,
                   original_limits={'plan_review': 3, 'code_review': 5, 'final_review': 3})
        adopt_c_id = '5678efab5678efab5678efab'
        gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
        artifacts_c = gitdir / run_c_id
        artifacts_c.mkdir(exist_ok=True)
        record_c = dict(id=adopt_c_id, context=ctx,
                        authorization={'authorized_by': 'human', 'executed_by': 'agent', 'reason': 'chained adopt', 'execution': 'on-behalf'})
        self.enterContext(patch.dict(os.environ, {
            'ARTIFACTS_DIR': str(artifacts_c), 'INPUTS_REV': u3_fix, 'INPUTS_PLAN': str(self.plan),
            'INPUTS_HOME': str(d.HOME), 'INPUTS_ADOPTION': adopt_c_id, 'WORKFLOW_RUN_ID': run_c_id,
        }))
        d.git('switch', '-qc', d.branch(self.plan, u3_fix) + '-' + adopt_c_id)
        self.enterContext(patch('adoption_launch.read_record', return_value=record_c))
        self.enterContext(patch('adoption_launch.claim_intake'))

        self.assertEqual(d.init(), str(self.plan))
        audit_c = d.head()
        self.assertEqual(d.run_mode(), 'adopt_module')
        self.assertEqual(ae.verification_route(d), 'evidence')
        d.subprocess.run([sys.executable, '-B', 'test_u3.py'], check=True)
        evidence = make_impl_receipt(evidence=[make_entry(
            'U3', added=['test_u3.py'], commands=[('python3 test_u3.py', 'passed')],
        )])
        self.assertEqual(ae.verify(d, json.dumps(evidence)), 'verified')
        self.assertEqual(d.load('verified'), ['U3', u3_base, audit_c])
        self.assertEqual(d.code_route(), 'review')
        self.assertEqual(d.begin('code'), audit_c)
        self.assertEqual(d.load('adoption')['active']['used_rounds'], 4)
        self.assertFalse(d.load('adoption')['active']['needs_simplify'])
