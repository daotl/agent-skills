"""Tests for unified implementation module context and executor adapters (including ce-work)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

import test_execute_plan as fixture

d = fixture.d
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import implement_context as ic  # noqa: E402


MULTI_UNIT_PLAN = """\
---
title: Multi-module Feature
type: feat
origin: docs/dev/brainstorms/feature.md
---

# Multi-module Feature Plan

## Overview

Shared architecture and invariants for the whole plan.

## Deferred to Implementation

- Confirm retry jitter bounds in code.

## Implementation Units

### U1. Core parser
Goal: Implement parser core.
#### Parser edge cases
Must ignore fenced headings like:
```markdown
### U2. Fake heading inside code fence
```
Verification: `pytest tests/test_parser.py`

### U2. Storage adapter
Goal: Persist parsed records.
Files: `src/storage.py`, `tests/test_storage.py`
Verification: `pytest tests/test_storage.py`

### U3. CLI entrypoint
Goal: Wire parser to CLI.
Files: `src/cli.py`, `tests/test_cli.py`
Verification: `pytest tests/test_cli.py`

## System-Wide Checks

Run full lint and smoke checks after integration.
"""


class ImplementContextTest(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    finish_plan = fixture.ExecutePlanTest.finish_plan
    report = fixture.ExecutePlanTest.report
    proposal = fixture.ExecutePlanTest.proposal

    def _commit_plan_and_config(self, plan_text, config_text=None):
        self.plan.write_text(plan_text)
        cfg = Path(d.CONFIG)
        if config_text is not None:
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text(config_text)
        elif cfg.exists():
            cfg.unlink()
        d.git('add', '-A')
        d.git('commit', '-qm', 'update plan and config')
        rev = d.head()
        os.environ['INPUTS_REV'] = rev
        d.git('switch', '-qc', d.branch(self.plan, rev))
        d.init()
        return rev

    def _finish_module(self, filename, scope):
        Path(filename).write_text(f'{scope} implementation\n')
        d.git('add', filename)
        d.git('commit', '-qm', f'implement {scope}')
        d.implemented({
            'status': 'complete',
            'not_published': True,
            'verification': f'{scope} tests passed',
            'skills': ['compound-engineering 3.40.0 (ce-work)'],
            'blocker': None,
        })
        reviewed = d.begin('code')
        self.assertEqual(d.review_action(reviewed, self.report()), 'clean')
        return d.advance(scope)

    def test_unified_module_context_is_identical_across_stage_configs(self):
        rev = self._commit_plan_and_config(
            MULTI_UNIT_PLAN,
            'template = "compound-engineering"\nprotected = ["CLAUDE.md", "deploy/*"]\n',
        )
        # Simulate one plan-review revision so approved_sha != reviewed_sha.
        plan_sha = d.begin('plan')
        self.plan.write_text(MULTI_UNIT_PLAN + '\n## Extra Note\nClarified during plan review.\n')
        self.assertEqual(self.finish_plan(plan_sha, self.report(findings=['clarified'])), 'again')
        self.assertEqual(self.finish_plan(d.begin('plan'), self.report()), 'clean')
        reviewed_sha = d.sizing_base()
        self.assertNotEqual(rev, reviewed_sha)

        sizing = {
            'modules': [
                {'refs': ['U1'], 'reason': 'Core parser foundation', 'acceptance': 'Parser unit tests pass'},
                {'refs': ['U2', 'U3'], 'reason': 'Storage and CLI layer', 'acceptance': 'Storage and CLI tests pass'},
            ]
        }
        d.prepare(sizing, reviewed_sha)
        partition_sha = d.load('partition')['partition_sha']

        ctx_ce = d.select()
        self.assertEqual(ctx_ce['plan'], str(self.plan))
        self.assertEqual(ctx_ce['approved_sha'], rev)
        self.assertEqual(ctx_ce['reviewed_sha'], reviewed_sha)
        self.assertEqual(ctx_ce['scope'], 'U1')
        self.assertEqual(ctx_ce['refs'], ['U1'])
        self.assertEqual(ctx_ce['base'], partition_sha)
        self.assertEqual(ctx_ce['reason'], 'Core parser foundation')
        self.assertEqual(ctx_ce['acceptance'], 'Parser unit tests pass')
        self.assertEqual(ctx_ce['module_index'], 1)
        self.assertEqual(ctx_ce['module_count'], 2)
        self.assertFalse(ctx_ce['is_whole_plan'])
        self.assertIsNone(ctx_ce['review_plan'])
        self.assertEqual(ctx_ce['other_modules'], [{
            'module_index': 2,
            'scope': 'U2,U3',
            'refs': ['U2', 'U3'],
            'status': 'pending',
            'reason': 'Storage and CLI layer',
            'acceptance': 'Storage and CLI tests pass',
        }])
        self.assertEqual(ctx_ce['allowed_scope']['excluded_modules'], ['U2,U3'])
        self.assertTrue(ctx_ce['allowed_scope']['must_commit_cleanly'])
        self.assertTrue(ctx_ce['allowed_scope']['no_publish'])
        self.assertEqual(ctx_ce['allowed_scope']['protected_paths'], [
            'docs/dev/plans/',
            '.execute-plan/',
            '.githooks/',
            'AGENTS.md',
            '.compound-engineering/config.yaml',
            'CLAUDE.md',
            'deploy/*',
        ])
        self.assertEqual(d.module_context(), ctx_ce)

        # Switching to a non-ce-work stage config (generic or custom [stages].implement) receives the exact same
        # unified module context and does NOT activate the ce-work adapter or materialize a ce-work plan file.
        for cfg_text, expected_stage in (
            ('protected = ["CLAUDE.md", "deploy/*"]\n', d.STAGES['implement']),
            (
                'protected = ["CLAUDE.md", "deploy/*"]\n'
                '[stages]\nimplement = "Use custom-runner with execute-plan-scope.json."\n',
                'Use custom-runner with execute-plan-scope.json.',
            ),
            (
                'template = "compound-engineering"\n'
                'protected = ["CLAUDE.md", "deploy/*"]\n'
                '[stages]\nimplement = "Override template with custom implementer."\n',
                'Override template with custom implementer.',
            ),
        ):
            with self.subTest(expected_stage=expected_stage):
                Path(d.CONFIG).write_text(cfg_text)
                self.assertIsNone(d.stage_adapter('implement'))
                # Keep git tree clean before checking select() / workflow_stage().
                self.assertEqual(
                    ic.build_module_context(d, d.load('partition'), 0, partition_sha),
                    ctx_ce,
                )
                self.assertEqual(d.workflow_stage('implement'), expected_stage)
                self.assertFalse(ic.module_plan_path(d).exists())
                self.assertEqual(d.implement_input(), {'adapter': None, 'context': ctx_ce})

    def test_ce_work_adapter_materializes_scoped_plan_for_multi_module_numbered_plan(self):
        rev = self._commit_plan_and_config(
            MULTI_UNIT_PLAN,
            'template = "compound-engineering"\nprotected = ["CLAUDE.md"]\n',
        )
        sizing = {
            'modules': [
                {'refs': ['U1'], 'reason': 'Core parser foundation', 'acceptance': 'Parser unit tests pass'},
                {'refs': ['U2'], 'reason': 'Storage layer', 'acceptance': 'Storage tests pass'},
                {'refs': ['U3'], 'reason': 'CLI entrypoint', 'acceptance': 'CLI tests pass'},
            ]
        }
        d.prepare(sizing, rev)
        ctx_u1 = d.select()
        self.assertEqual(d.stage_adapter('implement'), 'ce-work')

        method = d.workflow_stage('implement')
        plan_file = ic.module_plan_path(d)
        self.assertTrue(plan_file.is_file())
        self.assertEqual(d.dirty(), set())  # Materialized in ARTIFACTS_DIR, never dirties Git worktree.
        self.assertIn(str(plan_file.resolve()), method)
        self.assertIn('mode:return-to-caller', method)
        self.assertIn('never invoke ce-work with a bare task description', method)
        self.assertIn('Do not ask ce-work to bypass or ignore its own checks', method)
        self.assertNotIn('pass the plan path as the execution argument only when scope is whole-plan', method)

        rendered = plan_file.read_text()
        # Preserves YAML frontmatter verbatim at line 0.
        self.assertTrue(rendered.startswith('---\ntitle: Multi-module Feature\n'))
        # Includes unified module context metadata and shared sections.
        self.assertIn(f'- **Approved plan**: `{self.plan}`', rendered)
        self.assertIn(f'- **Approved commit SHA**: `{rev}`', rendered)
        self.assertIn(f'- **Reviewed plan commit SHA**: `{rev}`', rendered)
        self.assertIn(f'- **Module base commit**: `{ctx_u1["base"]}`', rendered)
        self.assertIn('- **Active module**: `U1` (module 1 of 3)', rendered)
        self.assertIn('`CLAUDE.md`', rendered)
        self.assertIn('Shared architecture and invariants for the whole plan.', rendered)
        self.assertIn('## Deferred to Implementation', rendered)
        self.assertIn('## System-Wide Checks', rendered)
        # Active unit U1 (including its sub-heading and fenced code example) is preserved verbatim.
        self.assertIn('### U1. Core parser', rendered)
        self.assertIn('#### Parser edge cases', rendered)
        self.assertIn('### U2. Fake heading inside code fence', rendered)
        # Excluded units U2 and U3 do NOT appear as real unit headings outside fences!
        ids, _ = d.plan_units(rendered)
        self.assertEqual(ids, ['U1'])
        self.assertNotIn('Files: `src/storage.py`', rendered)
        self.assertNotIn('Files: `src/cli.py`', rendered)
        # Out-of-scope modules are explicitly listed in Scope Boundaries and inline boundary note.
        self.assertIn('Module 2 (`U2`, refs: U2) — pending in a later module', rendered)
        self.assertIn('Module 3 (`U3`, refs: U3) — pending in a later module', rendered)

        # Completing U1 cleans up U1's materialized module plan; selecting U2 regenerates for U2 with U1 marked completed.
        self.assertEqual(self._finish_module('parser.py', 'U1'), 'again')
        self.assertFalse(plan_file.exists())

        ctx_u2 = d.select()
        self.assertEqual(ctx_u2['scope'], 'U2')
        self.assertEqual(ctx_u2['other_modules'][0]['status'], 'completed')
        self.assertEqual(ctx_u2['other_modules'][1]['status'], 'pending')
        d.workflow_stage('implement')
        rendered_u2 = plan_file.read_text()
        ids_u2, _ = d.plan_units(rendered_u2)
        self.assertEqual(ids_u2, ['U2'])
        self.assertIn('### U2. Storage adapter', rendered_u2)
        self.assertNotIn('Goal: Implement parser core.', rendered_u2)
        self.assertNotIn('Goal: Wire parser to CLI.', rendered_u2)
        self.assertIn(f'Module 1 (`U1`, refs: U1) — already completed before base `{ctx_u2["base"]}`', rendered_u2)
        self.assertIn('Module 3 (`U3`, refs: U3) — pending in a later module', rendered_u2)

    def test_ce_work_adapter_handles_non_adjacent_units_and_knowledge_work_frontmatter(self):
        plan_text = (
            '---\n'
            'title: Knowledge Plan\n'
            'execution: knowledge-work\n'
            '---\n\n'
            '# Knowledge Plan\n\n'
            '### U1. First\nBody 1\n\n'
            '### U2. Middle\nBody 2\n\n'
            '### U3. Last\nBody 3\n'
        )
        rev = self._commit_plan_and_config(plan_text, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1,U3', 'U2'), rev)
        d.select()
        adapted = d.implement_input('ce-work')
        self.assertTrue(adapted['materialized'])
        rendered = Path(adapted['plan_input']).read_text()
        self.assertTrue(rendered.startswith('---\ntitle: Knowledge Plan\nexecution: knowledge-work\n---'))
        self.assertEqual(d.plan_units(rendered)[0], ['U1', 'U3'])
        self.assertIn('Body 1', rendered)
        self.assertNotIn('Body 2', rendered)
        self.assertIn('Body 3', rendered)

    def test_ce_work_adapter_handles_unnumbered_multi_module_plan_and_preserves_fences(self):
        unnumbered = (
            '# Service Migration\n\n'
            '## API and tests\n'
            'Build endpoint.\n'
            '```sh\n'
            '# shell comment must stay intact\n'
            'echo ok\n'
            '```\n\n'
            '## Data migration\n'
            'Backfill table rows.\n'
        )
        rev = self._commit_plan_and_config(unnumbered, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('API and tests', 'Data migration'), rev)
        d.select()
        adapted = d.implement_input()
        self.assertTrue(adapted['materialized'])
        rendered = Path(adapted['plan_input']).read_text()
        self.assertIn('### Active Module: API and tests', rendered)
        self.assertIn('Module 2 (`Data migration`, refs: Data migration) — pending in a later module', rendered)
        self.assertIn('## Approved Source Plan (Reference Context)', rendered)
        self.assertIn('#### API and tests', rendered)
        self.assertIn('#### Data migration', rendered)
        # Comment inside fenced shell block was NOT demoted.
        self.assertIn('\n# shell comment must stay intact\n', rendered)

    def test_ce_work_adapter_single_module_uses_canonical_plan_path_for_numbered_and_whole_plan(self):
        for plan_text, group in (
            ('### U1. One\nDetails 1\n### U2. Two\nDetails 2\n', 'U1,U2'),
            ('# Single Deliverable\nDo the work.\n', 'whole-plan'),
        ):
            with self.subTest(group=group):
                self.setUp()
                rev = self._commit_plan_and_config(plan_text, 'template = "compound-engineering"\n')
                d.prepare(self.proposal(group), rev)
                ctx = d.select()
                self.assertTrue(ctx['is_whole_plan'])
                adapted = d.implement_input()
                self.assertFalse(adapted['materialized'])
                self.assertEqual(adapted['plan_input'], str(self.plan))
                self.assertFalse(ic.module_plan_path(d).exists())
                method = d.workflow_stage('implement')
                self.assertIn(f'Resolved ce-work plan input: `{self.plan}`', method)

    def test_ce_work_adapter_fails_closed_if_working_plan_diverges_from_committed_blob(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        d.select()
        self.plan.write_text(MULTI_UNIT_PLAN + '\nTAMPERED\n')
        with self.assertRaisesRegex(ValueError, 'working plan text differs from reviewed Git blob'):
            d.workflow_stage('implement')
        self.assertFalse(ic.module_plan_path(d).exists())

    def test_ce_work_adapter_fails_closed_if_committed_plan_at_base_differs_from_reviewed_sha(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        ctx = d.select()

        # Commit an out-of-band plan edit on the run branch and point ctx['base'] at that commit while
        # reviewed_sha stays at the reviewed plan commit. Working tree matches ctx['base'] so
        # require_canonical_plan() passes and the base-vs-reviewed_sha equality guard must fail closed.
        self.plan.write_text(MULTI_UNIT_PLAN + '\n## Unreviewed Amendment\nShould never be materialized.\n')
        d.git('add', str(self.plan))
        d.git('commit', '-qm', 'unreviewed plan edit')
        tampered_base = d.head()
        self.assertNotEqual(tampered_base, ctx['reviewed_sha'])

        d.store('scope', {**ctx, 'base': tampered_base})
        for call in (d.implement_input, lambda: d.workflow_stage('implement')):
            with self.subTest(call=call):
                with self.assertRaisesRegex(
                    ValueError,
                    'committed plan blob at module base differs from reviewed plan commit',
                ):
                    call()
                self.assertFalse(ic.module_plan_path(d).exists())

    def test_missing_product_decision_blocker_still_records_concrete_questions(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        d.select()
        d.workflow_stage('implement')
        receipt = {
            'status': 'blocked',
            'not_published': True,
            'verification': 'Blocked on missing product decision for parser error handling.',
            'skills': ['compound-engineering 3.40.0 (ce-work)'],
            'blocker': {
                'category': 'human_decision_required',
                'reason': 'Plan does not specify whether invalid UTF-8 input should fail fast or substitute U+FFFD.',
                'questions': ['Should invalid UTF-8 input raise a parse error or replace invalid bytes with U+FFFD?'],
                'unblock_condition': 'Specify the desired invalid UTF-8 behavior and resume U1.',
                'retryable': False,
            },
        }
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            d.implemented(json.dumps(receipt))
        blocker = d.load('stage-blocker')
        self.assertEqual(blocker['category'], 'human_decision_required')
        self.assertEqual(blocker['module'], 'U1')
        self.assertEqual(
            blocker['decision_questions'],
            ['Should invalid UTF-8 input raise a parse error or replace invalid bytes with U+FFFD?'],
        )
        self.assertEqual(d.dirty(), set())

    def test_cli_module_context_and_implement_input(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        expected_ctx = d.select()
        driver = str(d.HOME / 'scripts' / 'execute_plan.py')

        out_ctx = subprocess.check_output([sys.executable, driver, 'module-context'], text=True)
        self.assertEqual(json.loads(out_ctx), expected_ctx)

        out_in = subprocess.check_output([sys.executable, driver, 'implement-input'], text=True)
        adapted = json.loads(out_in)
        self.assertEqual(adapted['adapter'], 'ce-work')
        self.assertTrue(adapted['materialized'])
        self.assertTrue(Path(adapted['plan_input']).is_file())

    def test_render_module_plan_uses_unified_context_validation_and_write_atomic_cleans_up(self):
        with self.assertRaisesRegex(ValueError, 'incomplete module context: missing'):
            ic.render_module_plan('### U1. One\n', {'scope': 'U1'})
        with self.assertRaisesRegex(ValueError, 'incomplete module context in scope artifact: missing'):
            ic.validate_active_module_context({'scope': 'U1'})

        # Unpaired surrogate triggers UnicodeEncodeError during tmp.write(); no temp file may leak.
        target = ic.module_plan_path(d)
        with self.assertRaises(UnicodeEncodeError):
            ic._write_atomic(target, 'bad surrogate: \ud800')
        leftovers = list(target.parent.glob('.execute-plan-module-plan-*'))
        self.assertEqual(leftovers, [])
        self.assertFalse(target.exists())

    def test_banner_sanitizes_html_comments_and_raw_tags_in_sizing_metadata(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        sizing = {
            'modules': [
                {
                    'refs': ['U1'],
                    'reason': 'Handle unclosed <!-- comment and <pre> block in parser',
                    'acceptance': 'Unit tests cover unclosed <!-- comment handling and `pytest tests/test_parser.py`',
                },
                {
                    'refs': ['U2', 'U3'],
                    'reason': 'Storage and CLI layer',
                    'acceptance': 'Verify <!-- plan-modules: U9 --> and <script> escaping pass',
                },
            ]
        }
        d.prepare(sizing, rev)
        d.select()
        rendered = Path(d.implement_input()['plan_input']).read_text()
        self.assertEqual(d.plan_units(rendered)[0], ['U1'])
        self.assertIn('&lt;!-- comment and &lt;pre> block', rendered)
        self.assertIn('&lt;!-- comment handling and `pytest tests/test_parser.py`', rendered)
        self.assertIn('&lt;!-- plan-modules: U9 --> and &lt;script> escaping pass', rendered)
        self.assertNotIn('<!--', rendered)
        self.assertIn('### U1. Core parser', rendered)

    def test_skipped_module_status_in_context_and_ce_work_plan(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1', 'U2', 'U3'), rev)
        partition = d.load('partition')
        partition_sha = partition['partition_sha']

        skipped_entry = {
            'status': 'skipped_by_human',
            'jump_commit': partition_sha,
            'from_head': partition_sha,
        }
        direct_ctx = ic.build_module_context(
            d,
            partition,
            1,
            partition_sha,
            completed={},
            skipped={'U1': skipped_entry},
        )
        self.assertEqual(direct_ctx['other_modules'][0]['scope'], 'U1')
        self.assertEqual(direct_ctx['other_modules'][0]['status'], 'skipped')
        self.assertEqual(direct_ctx['other_modules'][1]['scope'], 'U3')
        self.assertEqual(direct_ctx['other_modules'][1]['status'], 'pending')

        d.store('skipped', {'U1': skipped_entry})
        ctx = d.select()
        self.assertEqual(ctx, direct_ctx)
        rendered = Path(d.implement_input()['plan_input']).read_text()
        self.assertEqual(d.plan_units(rendered)[0], ['U2'])
        self.assertIn(
            'Module 1 (`U1`, refs: U1) — skipped by human decision (do not implement)',
            rendered,
        )
        self.assertIn(
            '> *Excluded from this module (do not implement here): '
            'U1. Core parser (module 1 `U1`: skipped by human decision (do not implement)).*',
            rendered,
        )
        self.assertIn('Goal: Persist parsed records.', rendered)
        self.assertNotIn('Goal: Implement parser core.', rendered)
        self.assertNotIn('Goal: Wire parser to CLI.', rendered)

    def test_ce_work_adapter_resumes_implement_with_partial_commit_and_skips_final_plan(self):
        rev = self._commit_plan_and_config(MULTI_UNIT_PLAN, 'template = "compound-engineering"\n')
        d.prepare(self.proposal('U1', 'U2,U3'), rev)
        ctx = d.select()
        driver = str(d.HOME / 'scripts' / 'execute_plan.py')

        initial_method = d.workflow_stage('implement')
        plan_file = ic.module_plan_path(d)
        self.assertTrue(plan_file.is_file())
        self.assertIn('Resolved ce-work module-scoped plan input:', initial_method)

        # Make a partial commit ahead of ctx['base'], then record a human-decision blocker on U1.
        Path('parser_wip.py').write_text('wip = True\n')
        d.git('add', 'parser_wip.py')
        d.git('commit', '-qm', 'partial U1 progress')
        self.assertNotEqual(d.head(), ctx['base'])

        receipt = {
            'status': 'blocked',
            'not_published': True,
            'verification': 'Paused pending UTF-8 error-handling decision.',
            'skills': ['compound-engineering 3.40.0 (ce-work)'],
            'blocker': {
                'category': 'human_decision_required',
                'reason': 'Need UTF-8 invalid-byte policy.',
                'questions': ['Fail fast or substitute U+FFFD?'],
                'unblock_condition': 'Answer the UTF-8 question and resume U1.',
                'retryable': False,
            },
        }
        with self.assertRaisesRegex(ValueError, 'human_decision_required'):
            d.implemented(json.dumps(receipt))

        # Remove the materialized plan to verify resume cleanly re-materializes it.
        plan_file.unlink()
        self.assertFalse(plan_file.exists())

        note = 'Fail fast on invalid UTF-8 bytes and finish U1.'
        subprocess.check_output(
            [sys.executable, driver, 'resume-stage', '--from', 'implement', '--note', note],
            text=True,
        )
        self.assertEqual(d.select(), ctx)

        resumed_method = d.workflow_stage('implement')
        self.assertTrue(plan_file.is_file())
        rendered = plan_file.read_text()
        self.assertEqual(d.plan_units(rendered)[0], ['U1'])
        self.assertNotIn('Files: `src/storage.py`', rendered)
        self.assertIn(str(plan_file.resolve()), resumed_method)
        self.assertIn(note, resumed_method)
        self.assertLess(
            resumed_method.index('Resolved ce-work module-scoped plan input:'),
            resumed_method.index(note),
        )

        # Finish all modules and enter final-plan scope; workflow_stage('implement') must skip adapter materialization.
        self.assertEqual(self._finish_module('parser.py', 'U1'), 'again')
        d.select()
        self.assertEqual(self._finish_module('storage.py', 'U2,U3'), 'done')
        self.assertEqual(d.final_scope(), 'required')
        self.assertFalse(plan_file.exists())

        final_method = d.workflow_stage('implement')
        self.assertEqual(final_method, d.stage('implement'))
        self.assertNotIn('Resolved ce-work', final_method)
        self.assertFalse(plan_file.exists())


if __name__ == '__main__':
    unittest.main()
