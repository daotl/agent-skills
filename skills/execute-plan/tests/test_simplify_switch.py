"""Linked-run coverage for the two-phase module checkpoint."""
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

from fixture_env import finish_code

from provider_switch_fixture import (
    ProviderSwitchTestBase, ROOT_RUN, SWITCH_CHILD_RUN, SECOND_CHILD_RUN, _agy_ready_adapter, d, ps,
)
import provider_preflight as pp
import review_continuation as rc
import stage_diagnostics as sd
import test_review_continuation as fixtures


class SimplifySwitchTests(ProviderSwitchTestBase):
    def setUp(self):
        super().setUp()
        self.env = self._init_parent_module()
        self.runs = {ROOT_RUN: self._archon_run(
            ROOT_RUN, artifacts=self.parent_artifacts, home=self.parent_home,
            status='failed', first_node='modules.simplify', error='insufficient_quota',
        )}
        with patch.dict(os.environ, self.env):
            d.select()
            self.base = d.head()
            Path('work.txt').write_text('original\n')
            d.git('add', 'work.txt')
            d.git('commit', '-qm', 'implement U1')
            self.impl = d.head()
            self.binding = {'scope': 'U1', 'base': self.base, 'impl_head': self.impl}
            d.store('implemented', ['U1', ['worker']])
            d.store('verification', {'scope': 'U1', 'base': self.base, 'sha': self.impl,
                                     **d.pm.verification_record(['true'])})
            d.store('impl-verified', ['U1', self.base, self.impl])
            d.store('impl-handoff', {**self.binding, 'effective_base': self.base,
                                     'simplified_through': None, 'fallback_note': None, 'proof_tests': [],
                                     'settled_decision_conflicts': []})
            d.store('simplify-screen', {**self.binding, 'action': 'run', 'reason': 'risk'})

    def inspect(self):
        return ps.inspect_switch(d, ROOT_RUN, 'agy', 'gemini-4-neon-high', 'high', 'remaining',
                                 archon_fn=self._fake_archon(self.runs), adapter_inspector=_agy_ready_adapter)[0]

    def switch(self, *keys):
        ctx, result, child, runtime = self._exec_and_seed_switch(
            self.runs, ROOT_RUN, SWITCH_CHILD_RUN, 'agy', 'gemini-4-neon-high', 'high',
        )
        for key in ('implemented', 'verification', 'impl-verified', 'impl-handoff', 'simplify-screen', *keys):
            name = f'execute-plan-{key}.json'
            self.assertEqual(json.loads((child / name).read_text()), json.loads((self.parent_artifacts / name).read_text()))
        self.switched = (result['switch_id'], child, runtime)
        return ctx['resume_plan']

    def test_clean_checkpoint_and_changed_screen(self):
        token = self.inspect()['token']
        with patch.dict(os.environ, self.env):
            d.store('simplify-screen', {**d.load('simplify-screen'), 'reason': 'new risk'})
        self.assertNotEqual(token, self.inspect()['token'])
        plan = self.switch()
        self.assertEqual(plan['first_unfinished_stage'], 'modules.simplify')
        self.assertEqual(plan['resume_mode'], 'switch_module_implement')
        self.assertIn('simplify', plan['required_stages'])
        switch_id, child, runtime = self.switched
        with patch.dict(os.environ, self.env, ARTIFACTS_DIR=str(child), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=switch_id), patch.object(d, 'HOME', runtime):
            self.assertEqual(d.implementation_route(), 'simplify')

    def test_partial_commits_and_dirty_recovery(self):
        Path('work.txt').write_text('partial\n')
        d.git('commit', '-qam', 'simplify part one')
        self.assertEqual(self.inspect()['resume_plan']['first_unfinished_stage'], 'modules.simplify')
        Path('work.txt').write_text('remaining edits\n')
        with self.assertRaisesRegex(ValueError, 'resume-stage'):
            self.inspect()
        with patch.dict(os.environ, self.env):
            sd._store_resume_checkpoint(d, 'simplify', 'simplify', 'U1', self.base,
                                        sd.observe_git_state(d), note='keep edits', resolution='inspected')
        self.switch('stage-resume')

    def test_partial_checkpoint_and_failed_gate_refused(self):
        with patch.dict(os.environ, self.env):
            d.store('stage-blocker', {'status': 'blocked', 'module': 'U1', 'stage': 'modules.simplify_verified',
                                      'category': 'environment_unavailable', 'retry_policy': {'safe_to_retry': True}})
            with self.assertRaisesRegex(ValueError, 'resume-stage'):
                self.inspect()
            d.file_for('stage-blocker').unlink()
            screen = d.load('simplify-screen')
            d.store('simplify-screen', {**screen, 'pending_head': self.impl, 'pending_receipt': {'status': 'complete'}})
            with self.assertRaisesRegex(ValueError, 'resume-stage'):
                self.inspect()
            d.store('simplify-screen', screen)
            d.file_for('impl-handoff').unlink()
            with self.assertRaisesRegex(ValueError, 'handoff|checkpoint'):
                self.inspect()

    def test_rewritten_implementation_cannot_switch(self):
        Path('work.txt').write_text('rewritten\n')
        d.git('commit', '--amend', '-qam', 'replace implementation')
        with self.assertRaisesRegex(ValueError, 'descendant'):
            self.inspect()

    def test_review_after_fix_preserves_outcome(self):
        with patch.dict(os.environ, self.env):
            conflict = {'routing': 'proceeded-and-flagged', 'decision': 'API', 'evidence': 'callers'}
            d.store('impl-handoff', {**d.load('impl-handoff'), 'settled_decision_conflicts': [conflict]})
            d.store('simplify', {**self.binding, 'status': 'no_op', 'head': self.impl,
                                 'mode_used': None, 'reason': 'clear'})
            d.store('verified', ['U1', self.base, self.impl])
            sha = d.begin('code')
            report = d.review_receipt('code', sha, self._report(findings=['issue']))
            d.review_action(sha, report)
            Path('work.txt').write_text('fixed\n')
            finish_code(d, sha, report, 'fixed')
        self.assertEqual(self.switch('simplify', 'verified')['resume_mode'], 'switch_module_review')

        switch_id, child, runtime = self.switched
        with patch.dict(os.environ, self.env, ARTIFACTS_DIR=str(child), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=switch_id), patch.object(d, 'HOME', runtime):
            sha = d.begin('code')
            report = d.review_receipt('code', sha, self._report(findings=['another issue']))
            d.review_action(sha, report)
            Path('work.txt').write_text('fixed again\n')
            finish_code(d, sha, report, 'fixed again')
        # Use the existing offline exhaustion and launch stubs for the switched child.
        helpers = fixtures.ReviewContinuationTest
        exhausted = helpers._archon_run(self, SWITCH_CHILD_RUN, first_node='continued_module_review',
                                       prior_limit=19, artifacts=child, home=runtime)
        exhausted['metadata']['inputs']['switch'] = switch_id
        args = ['--run', SWITCH_CHILD_RUN, '--add-rounds', '1']
        with patch.object(rc, 'archon', self._fake_archon({SWITCH_CHILD_RUN: exhausted})), \
                patch.object(subprocess, 'run', helpers._ok_subprocess(self)):
            ctx = rc.dispatch(d, 'continue-review-context', *args)
            rc.dispatch(d, 'continue-review', *args, '--context', ctx['token'], '--reason', 'continue')
        cont_id = helpers._claimed_cont_id(self, SWITCH_CHILD_RUN)
        home = self.gitdir / rc.CONT_DIR_NAME / cont_id / 'runtime'
        grandchild = child.parent / SECOND_CHILD_RUN
        grandchild.mkdir()
        with patch.dict(os.environ, self.env, ARTIFACTS_DIR=str(grandchild), INPUTS_HOME=str(home),
                        INPUTS_CONTINUATION=cont_id), patch.object(d, 'HOME', home):
            d.init()
            log = d.versions('code', 'U1', {})
            self.assertIn('Simplify: no_op', log)
            self.assertIn('Settled conflict: proceeded-and-flagged | API | callers', log)
            for key in ('impl-verified', 'impl-handoff', 'simplify-screen', 'simplify'):
                self.assertEqual(d.load(key), json.loads((child / f'execute-plan-{key}.json').read_text()))

    def test_adopted_simplify_switch_preserves_budget_and_continues(self):
        import workflow_config as wc

        with patch.dict(os.environ, self.env):
            d.store('adoption', {
                'id': 'a' * 24, 'approved': self.base, 'audit': self.impl, 'next_stage': 'U1:verify',
                'require_independent_peer': False,
                'active': {'scope': 'U1', 'base': self.base, 'used_rounds': 7, 'needs_simplify': True,
                           'patch': {'excludes': []}},
            })
            # Paired negative: before adoption-verified, stage_status reports historical adoption next_stage.
            self.assertEqual(sd.stage_status(d)['first_unverified_step'], 'U1:verify')
        plan = self.switch()
        self.assertEqual(plan['resume_mode'], 'switch_module_simplify')
        self.assertEqual(plan['current_budget'], 20)
        self.assertEqual(plan['used_rounds'], 7)
        self.assertEqual(plan['remaining_rounds'], 13)

        switch_id, child, runtime = self.switched
        # adoption-baseline transfers into the switched child, and pinned YAML rewrites only continued_module_review.
        self.assertTrue((child / 'execute-plan-adoption-baseline.json').exists())
        self.assertEqual(wc.read_pinned_limit(runtime / 'assets', 'continued_module_review'), 13)
        self.assertEqual(wc.read_pinned_limit(runtime / 'assets', 'review_code'), 20)

        with patch.dict(os.environ, self.env, ARTIFACTS_DIR=str(child), INPUTS_HOME=str(runtime),
                        INPUTS_SWITCH=switch_id), patch.object(d, 'HOME', runtime):
            self.assertEqual(d.run_mode(), 'switch_module_simplify')
            # Positive: with adoption-baseline (no active adoption.json), stage_status reports modules.simplify.
            child_status = sd.stage_status(d)
            self.assertEqual(child_status['first_unverified_step'], 'modules.simplify')
            self.assertIsNotNone(child_status['adoption'])
            self.assertEqual(d.simplify_route(), 'skip')
            d.simplify_skip()
            sha = d.begin('code')
            self.assertEqual(sha, self.impl)
            report = d.review_receipt('code', sha, self._report(findings=['issue']))
            d.review_action(sha, report)
            Path('work.txt').write_text('fixed\n')
            finish_code(d, sha, report, 'fixed')

        # Exhausting continued_module_review (13 iterations) continues with used_rounds=20 -> budget=22.
        helpers = fixtures.ReviewContinuationTest
        exhausted = helpers._archon_run(self, SWITCH_CHILD_RUN, first_node='continued_module_review',
                                       prior_limit=13, artifacts=child, home=runtime)
        exhausted['metadata']['inputs']['switch'] = switch_id
        with patch.object(rc, 'archon', self._fake_archon({SWITCH_CHILD_RUN: exhausted})):
            ctx, _ = rc.inspect_run(d, SWITCH_CHILD_RUN, 2)
        self.assertEqual(ctx['used_rounds'], 20)
        self.assertEqual(ctx['new_total_budget'], 22)

    def test_simplify_alone_needs_write_and_exec(self):
        adapter = _agy_ready_adapter('agy')
        adapter['capabilities'].update(write_tools=False, shell_exec=False)
        result = pp.preflight_route({'provider': 'agy', 'model': 'gemini-4-neon-high', 'effort': 'high'},
                                    ['simplify'], adapter_inspector=lambda *a, **kw: adapter)
        self.assertEqual(set(result['unsupported_capabilities']), {'write_tools', 'shell_exec'})
