"""Contracts visible to the agent after template resolution and workflow adaptation."""
from pathlib import Path
import unittest

import test_execute_plan as fixture
import test_implement_context as context

d = fixture.d
CE = 'template = "compound-engineering"\n'


class CESimplifyContractTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    proposal = fixture.ExecutePlanTest.proposal
    _commit_plan_and_config = context.ImplementContextTest._commit_plan_and_config

    def test_incremental_pass_in_scoped_module(self):
        rev = self._commit_plan_and_config(context.MULTI_UNIT_PLAN, CE)
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        d.select()
        method = d.workflow_stage('implement')
        self.assertIn(str(self.out / 'execute-plan-module-plan.md'), method)
        for text in (d.stage('implement'), method):
            for directive in (
                'mode:return-to-caller', 'fresh receipt', 'standalone_shipping_skipped',
                'settled_decision_conflicts', 'human_decision_required',
                'Settled conflict: proceeded-and-flagged | <decision> | <evidence>',
                'clean tree', 'full commit ID', '40 or 64 hex digits', 'reject symbolic refs',
                'base <= simplified_through <= receipt_head', 'handoff', 'proof_tests',
                'verification_evidence', 'Phase 2', 'plugin.json',
            ):
                self.assertIn(directive, text)
            before_work, invocation, after_work = text.partition('Invoke it with mode:return-to-caller')
            self.assertTrue(invocation)
            self.assertIn('Inspect staged, unstaged and untracked files', before_work)
            self.assertIn('return status blocked', before_work)
            self.assertIn('name the affected paths', before_work)
            self.assertIn('never commit, stash or discard', before_work)
            self.assertIn('resume-stage --from implement', before_work)
            self.assertLess(after_work.index('Record HEAD as receipt_head'),
                            after_work.index('commit only leftovers from this invocation'))
            self.assertNotIn('mode:pipeline', text)

        simplify = d.stage('simplify')
        for directive in ('ce-simplify-code', 'mode:pipeline', 'size-cutoff:', 'proof-test:<path>',
                          'session-settled:', 'allowed_scope.protected_paths', 'Step 4', 'separate commit'):
            self.assertIn(directive, simplify)
        self.assertRegex(simplify, r'failed checks.{0,70}status failed.{0,60}verification_failed')
        self.assertRegex(simplify, r'no-op.{0,90}unchanged HEAD.{0,50}clean tree')
        self.assertRegex(simplify, r'missing ce-simplify-code.{0,70}status blocked.{0,60}environment_unavailable')

    def test_private_settlement_triage_at_every_depth(self):
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text(CE)
        for text in (d.stage('code_review'), d.workflow_stage('code_review')):
            for directive in (
                'patch_file:', 'patch_sha256:', 'reviewed_head:', 'scope:', 'external_review',
                'driver-validated scratch directory', 'otherwise omit plan:', 'session-settled:',
                'orchestrator only', 'reviewer prompts', 'lite', 'focused', 'settled_conflict',
                'read session-settled: decisions from <reviewed_head>:<plan>',
                'never from approved_sha or the working tree',
                'discard preferences', 'keep bugs fixable within the decision in findings',
                'route defects requiring reversal to decisions', 'put advisory notes in summary',
                '<name>-code-review.md',
                'final review', 'not authorization',
                'absent journal means no prior exception', 'unreadable history',
            ):
                self.assertIn(directive, text)

    def test_generic_and_override_isolation(self):
        for stage in ('implement', 'code_review'):
            self.assertNotRegex(d.stage(stage), r'ce-simplify-code|size-cutoff|settled_conflict')
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text(CE + '[stages]\nimplement = "Local method"\n')
        self.assertEqual(d.workflow_stage('implement'), 'Local method')
        self.assertIsNone(d.stage_adapter('implement'))
        self.assertIn('settled_conflict', d.stage('code_review'))

    def test_optional_stage_resolution(self):
        path = Path(d.CONFIG)
        path.parent.mkdir()
        self.assertIsNone(d.stage('simplify'))
        override = CE + '[stages]\nimplement = "Local"\n'
        path.write_text(override)
        self.assertIsNone(d.stage('simplify'))
        path.write_text(override + '[simplify]\nenabled = true\n')
        self.assertIn('ce-simplify-code', d.stage('simplify'))
        path.write_text(override + 'simplify = "Custom"\n')
        self.assertEqual(d.stage('simplify'), 'Custom')
        path.write_text(CE + '[simplify]\nenabled = false\n')
        self.assertIsNone(d.stage('simplify'))

    def test_invalid_simplify_config(self):
        for bad in ('enabled = 1', 'min_lines = true', 'min_lines = -1', 'size_cutoff = 0',
                    'risk_paths = ["  "]', 'unknown = 1'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                d.parse_config(('[simplify]\n' + bad).encode())
