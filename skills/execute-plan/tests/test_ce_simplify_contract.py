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
                'clean tree', 'base <= simplified_through <= HEAD', 'effective_base..HEAD',
                'already_simplified', 'non_code_diff', 'below_threshold', 'fewer than 10',
                'including tests', 'auth', 'migrations', 'concurrency', 'workflow',
                'mode:pipeline', 'size-cutoff:30', 'verification_evidence', 'proof-test:<path>',
                'session-settled:', 'allowed_scope.protected_paths', 'environment_unavailable',
                'Step 4', 'no extra tests or commit', 'separate commit', 'Simplify:',
                'Phase 2', 'even on an outer skip', 'plugin.json',
            ):
                self.assertIn(directive, text)
            self.assertLess(text.index('clean tree'), text.index('effective_base..HEAD'))

    def test_private_settlement_triage_at_every_depth(self):
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text(CE)
        for text in (d.stage('code_review'), d.workflow_stage('code_review')):
            for directive in (
                'patch_file:', 'patch_sha256:', 'reviewed_head:', 'scope:', 'external_review',
                'driver-validated scratch directory', 'otherwise omit plan:', 'session-settled:',
                'orchestrator only', 'reviewer prompts', 'lite', 'focused', 'settled_conflict',
                'discard preferences', 'findings', 'decisions', 'summary', '<name>-code-review.md',
                'final review', 'not authorization',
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

    def test_simplify_is_not_a_config_key_or_stage(self):
        Path(d.CONFIG).parent.mkdir()
        for invalid in ('[simplify]\nenabled = true', '[stages]\nsimplify = "Custom"'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                Path(d.CONFIG).write_text(CE + invalid)
                d.stage('implement')
