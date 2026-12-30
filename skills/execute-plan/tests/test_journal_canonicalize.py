"""Focused tests for carried clean-review journal verification and summary canonicalization."""
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import journal_canonicalize as jcanon
import plan_modules as pm
import test_adoption_sources as source_fixtures
import verification_evidence as ve
import workflow_config as wc


RUN = source_fixtures.RUN
PLAN = source_fixtures.PLAN


class JournalCanonicalizeTest(unittest.TestCase):
    git = source_fixtures.AdoptionSourceTest.git
    setUp = source_fixtures.AdoptionSourceTest.setUp
    version = source_fixtures.AdoptionSourceTest.version
    path = source_fixtures.AdoptionSourceTest.path
    put = source_fixtures.AdoptionSourceTest.put
    archon = source_fixtures.AdoptionSourceTest.archon
    load = source_fixtures.AdoptionSourceTest.load
    record_partition = source_fixtures.AdoptionSourceTest.record_partition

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

        # Positive: chained adoption accepts different Acceptance text, key-order drift, and enriched scope/base/sha.
        loaded = load_with_proof(dict(base_proof))
        self.assertEqual(len(loaded['reviews']), 1)
        self.assertEqual(loaded['reviews'][0]['verification'], enriched_ver)
        self.assertEqual(loaded['carried_final_review_commits'], [])

        # Positive 1b & Negative 1b: carried final_review_commits are reloaded when authentic and rejected on wrong subject.
        self.git(self.cwd, 'checkout', '-q', '-b', 'carried-final-commit', audit)
        (self.cwd / 'u1.py').write_text('u1 = 2\n')
        self.git(self.cwd, 'add', 'u1.py')
        self.git(self.cwd, 'commit', '-qm', 'code review (final-plan): apply findings')
        final_fix_sha = self.git(self.cwd, 'rev-parse', 'HEAD')
        self.put('run', {**json.loads(self.path('run').read_text()), 'branch': 'carried-final-commit'})
        final_active = {'scope': 'final-plan', 'base': hist_base, 'final_review_commits': [final_fix_sha]}
        self.put('adoption', {'id': aid, 'audit': audit, 'active': final_active, 'next_stage': 'final:review',
                              'require_independent_peer': False})
        record_final = dict(id=aid, workspace=str(self.cwd), digest='bound-record', rev=u1_clean,
                            authorization=auth, context={
                                'partition': {'reviewed_sha': hist_base, 'partition_sha': hist_base, 'modules': adopted_groups},
                                'completed': {'U1': u1_clean}, 'skipped': {},
                                'completed_reviews': {'U1': dict(base_proof)},
                                'policy': {'route': {'provider': 'codex'}},
                                'original_limits': {'plan_review': 3, 'code_review': 3, 'final_review': 3},
                                'active': final_active,
                                'next_stage': 'final:review', 'require_independent_peer': False,
                                'authorization_reasons': [],
                            })
        with patch('adoption_launch.inspect_record', return_value=record_final), \
             patch('adoption_launch._proofs', return_value=RUN):
            self.assertEqual(self.load()['carried_final_review_commits'], [final_fix_sha])
        bad_final_active = {'scope': 'final-plan', 'base': hist_base, 'final_review_commits': [u1_reviewed]}
        self.put('adoption', {'id': aid, 'audit': audit, 'active': bad_final_active, 'next_stage': 'final:review',
                              'require_independent_peer': False})
        bad_final_record = {
            **record_final,
            'context': {**record_final['context'], 'active': bad_final_active},
        }
        with patch('adoption_launch.inspect_record', return_value=bad_final_record), \
             patch('adoption_launch._proofs', return_value=RUN):
            with self.assertRaisesRegex(ValueError, 'carried final-plan review commit has unexpected subject'):
                self.load()
        self.git(self.cwd, 'checkout', '-q', self.branch)
        self.put('run', {**json.loads(self.path('run').read_text()), 'branch': self.branch})
        self.put('adoption', {'id': aid, 'audit': audit, 'active': None, 'next_stage': 'U2:implement',
                              'require_independent_peer': False})

        # Negative 1: disagreement in driver, reported, or evidence is still refused.
        for bad_ver in (
            {**enriched_ver, 'driver': ['git diff --check', 'pytest']},
            {**enriched_ver, 'reported': 'tampered'},
            {**enriched_ver, 'evidence': {**u1_ver_sorted['evidence'], 'behavior_change': False}},
        ):
            with self.assertRaisesRegex(ValueError, 'review verification disagrees with module journal'):
                load_with_proof({**base_proof, 'verification': bad_ver})

        # Negative 2: disagreement in scope, base, or sha (or partial binding) on review['verification'] is still refused.
        for bad_binding in ({'scope': 'U2'}, {'base': '1' * 40}, {'sha': '2' * 40}):
            with self.assertRaisesRegex(ValueError, 'review verification disagrees with module journal'):
                load_with_proof({**base_proof, 'verification': {**enriched_ver, **bad_binding}})
        partial_binding = {k: v for k, v in enriched_ver.items() if k != 'sha'}
        with self.assertRaisesRegex(ValueError, 'review verification disagrees with module journal'):
            load_with_proof({**base_proof, 'verification': partial_binding})

        # Negative 3: tampered superseded or truncated observation commands_run in the clean commit is refused.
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

        # Negative 4: missing verification section in adoption audit commit is refused.
        self.git(self.cwd, 'checkout', '-q', '-b', 'missing-audit-ver', u1_clean)
        empty_audit_state = pm.initial_state(PLAN, RUN, u1_clean, u1_clean, code.name, adopted_groups, prefix)
        (self.cwd / journal).write_bytes(prefix + pm.render_run(empty_audit_state).encode())
        (self.cwd / code).write_text((self.cwd / code).read_text() + entry)
        self.git(self.cwd, 'add', str(code), str(journal))
        self.git(self.cwd, 'commit', '-qm', 'execute-plan: adopt prior run progress ' + aid)
        bad_audit_only = self.git(self.cwd, 'rev-parse', 'HEAD')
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

        # Negative 5: original clean review commit missing its verification entry is refused.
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

    def test_truncated_commands_boundary_with_explicit_prefix(self):
        base_cmd = {'command': 'pytest -q tests/test_boundary.py', 'outcome': 'x' * 150, 'status': 'passed'}
        while len(ve.visible_text([base_cmd])) < 239:
            base_cmd['outcome'] += 'x'
        self.assertEqual(len(ve.visible_text([base_cmd])), 239)
        longer_cmds = [base_cmd, {'command': 'pytest -q extra', 'outcome': 'failed', 'status': 'failed'}]
        line_prefix = '- Verification: Driver checks passed (`git diff --check`); evidence: '
        truncated_line = f'{line_prefix}Prior untrusted observation (not current proof): commands_run={ve.quote_untrusted(longer_cmds)}'
        expected_line = f'{line_prefix}Prior untrusted observation (not current proof): commands_run={ve.quote_untrusted([base_cmd])}'
        ev_239 = {'observation_history': [[{'commands_run': [base_cmd]}]]}
        self.assertNotEqual(
            jcanon.canonicalize_summary_line(truncated_line, evidence=ev_239, prefix=line_prefix),
            jcanon.canonicalize_summary_line(expected_line, evidence=ev_239, prefix=line_prefix),
        )

    def test_carried_section_canonicalization_ignores_marker_text_and_rejects_metadata_edits(self):
        long_obs_cmds = [
            {'command': 'pytest -q tests/test_very_long_module_name_one.py -k test_case_alpha',
             'status': 'failed',
             'outcome': '1 failed, assertion mismatch on detailed boundary payload check'},
            {'command': 'pytest -q tests/test_very_long_module_name_two.py -k test_case_beta',
             'status': 'passed',
             'outcome': '12 passed in 1.2s'},
        ]
        self.assertGreater(len(ve.visible_text(long_obs_cmds)), ve.MAX_FIELD_LEN)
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

        # Positive: decoy markers in reported, entries, and non-dict observations do not shift indices.
        self.assertTrue(pm.carried_section_recorded(pre_journal, title, expected_section, verification=ver_sorted))

        # Negative 1: mutating the truncated observation commands_run is rejected.
        tampered = json.loads(json.dumps(ver_insertion))
        tampered['evidence']['observation_history'][1][0]['commands_run'][0]['status'] = 'passed'
        tampered_journal = pm.render_run(pm.record_completion(
            pm.initial_state(PLAN, RUN, sha, sha, code.name, groups, b''), 'U1', sha, tampered,
        ))
        self.assertFalse(pm.carried_section_recorded(tampered_journal, title, expected_section, verification=ver_sorted))

        # Negative 2: mutating reported text is rejected.
        tampered_reported = json.loads(json.dumps(ver_insertion))
        tampered_reported['reported'] = 'different reported text'
        tampered_reported_journal = pm.render_run(pm.record_completion(
            pm.initial_state(PLAN, RUN, sha, sha, code.name, groups, b''), 'U1', sha, tampered_reported,
        ))
        self.assertFalse(pm.carried_section_recorded(
            tampered_reported_journal, title, expected_section, verification=ver_sorted,
        ))

        # Negative 3: missing - Acceptance: or altered metadata lines are rejected.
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

        # Positive 2: free-form string fields containing unhashable/mixed-type dict literals do not raise TypeError.
        for tricky in ("{[1]: 2}", "{1: 'a', 'b': 2}"):
            tricky_ver = json.loads(json.dumps(ver_insertion))
            tricky_ver['evidence']['observation_history'].append([{'target': 'U1', 'failure': tricky}])
            tricky_sorted = json.loads(json.dumps(tricky_ver, sort_keys=True))
            tricky_pre = pm.render_run(pm.record_completion(
                pm.initial_state(PLAN, RUN, sha, sha, code.name, groups, b''), 'U1', sha, tricky_ver,
            ))
            tricky_ad = pm.render_run(pm.record_completion(
                pm.initial_state(PLAN, RUN, sha, sha, code.name, adopted_groups, b''), 'U1', sha, tricky_sorted,
            ))
            tricky_exp = heading + tricky_ad.split(heading, 1)[1].split('\n### ', 1)[0].rstrip() + '\n'
            self.assertTrue(pm.carried_section_recorded(tricky_pre, title, tricky_exp, verification=tricky_sorted))
