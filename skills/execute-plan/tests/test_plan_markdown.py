"""Unit tests for plan_markdown parsing and render_module_plan Markdown slicing."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import execute_plan as d  # noqa: E402
import implement_context as ic  # noqa: E402
import plan_markdown as pm  # noqa: E402


def _make_ctx(groups, active_index=0, *, plan='docs/dev/plans/test-plan.md', completed=()):
    """Build a valid in-memory module context for direct render_module_plan tests."""
    completed_set = set(completed)
    active = groups[active_index]
    other_modules = []
    for idx, refs in enumerate(groups):
        if idx == active_index:
            continue
        scope = ','.join(refs)
        other_modules.append({
            'module_index': idx + 1,
            'scope': scope,
            'refs': list(refs),
            'status': 'completed' if scope in completed_set else 'pending',
            'reason': f'Module {idx + 1} rationale',
            'acceptance': f'Module {idx + 1} tests pass',
        })
    return {
        'plan': plan,
        'approved_sha': '1111111111111111111111111111111111111111',
        'reviewed_sha': '1111111111111111111111111111111111111111',
        'scope': ','.join(active),
        'refs': list(active),
        'base': '2222222222222222222222222222222222222222',
        'reason': f'Module {active_index + 1} rationale',
        'acceptance': f'Module {active_index + 1} tests pass',
        'module_index': active_index + 1,
        'module_count': len(groups),
        'is_whole_plan': len(groups) == 1,
        'other_modules': other_modules,
        'allowed_scope': {
            'editable': 'Repository files needed to implement and test only the active module, excluding protected paths.',
            'protected_paths': ['docs/dev/plans/', '.execute-plan/', '.githooks/', 'AGENTS.md'],
            'excluded_modules': [m['scope'] for m in other_modules],
            'must_commit_cleanly': True,
            'no_publish': True,
        },
    }


class PlanMarkdownTest(unittest.TestCase):
    def test_frontmatter_block_scalar_and_markdown_thematic_breaks_stay_isolated(self):
        # Scenario 1: Indented '---' and '...' inside a YAML block scalar must not split frontmatter prematurely.
        block_scalar_plan = (
            '---\n'
            'title: Block Scalar Plan\n'
            'notes: |\n'
            '  First paragraph\n'
            '  ---\n'
            '  ...\n'
            '  ### U2. Indented scalar example\n'
            'tags:\n'
            '- alpha\n'
            '- beta\n'
            'execution: knowledge-work\n'
            '---\n\n'
            '# Block Scalar Plan\n\n'
            '### U1. First\nGoal: First unit.\n\n'
            '### U2. Second\nGoal: Second unit.\n'
        )
        fm, body = pm.split_frontmatter(block_scalar_plan)
        self.assertIn('execution: knowledge-work\n---', fm)
        self.assertTrue(body.lstrip('\n').startswith('# Block Scalar Plan'))
        self.assertEqual(pm.extract_unit_ids(block_scalar_plan), ['U1', 'U2'])
        self.assertEqual(d.plan_units(block_scalar_plan)[0], ['U1', 'U2'])

        rendered = ic.render_module_plan(block_scalar_plan, _make_ctx([['U1'], ['U2']], 0))
        self.assertTrue(rendered.startswith(fm.rstrip('\n') + '\n\n# Block Scalar Plan'))
        self.assertEqual(d.plan_units(rendered)[0], ['U1'])
        self.assertNotIn('Goal: Second unit.', rendered)

        # Scenario 2: Plan starting with Markdown '---' thematic break + later '---' divider must not swallow units into frontmatter.
        for divider_plan in (
            (
                '---\n'
                '# Thematic Plan\n\n'
                '### U1. First\n'
                'Goal: Parser.\n\n'
                '---\n'
                '### U2. Second\n'
                'Goal: Storage.\n'
            ),
            (
                '---\n'
                '# Thematic Plan\n\n'
                '### U1. First\n'
                'Goal: Parser.\n\n'
                '### U2. Second\n'
                'Goal: Storage.\n\n'
                '---\n'
                '## System-Wide Checks\n'
                'Run smoke tests.\n'
            ),
        ):
            with self.subTest(divider_plan=divider_plan[:40]):
                self.assertEqual(pm.split_frontmatter(divider_plan), ('', divider_plan))
                self.assertEqual(pm.extract_unit_ids(divider_plan), ['U1', 'U2'])
                self.assertEqual(d.plan_units(divider_plan)[0], ['U1', 'U2'])

                rendered_u1 = ic.render_module_plan(divider_plan, _make_ctx([['U1'], ['U2']], 0))
                self.assertEqual(d.plan_units(rendered_u1)[0], ['U1'])
                self.assertIn('Goal: Parser.', rendered_u1)
                self.assertNotIn('Goal: Storage.', rendered_u1)

                rendered_u2 = ic.render_module_plan(divider_plan, _make_ctx([['U1'], ['U2']], 1, completed=('U1',)))
                self.assertEqual(d.plan_units(rendered_u2)[0], ['U2'])
                self.assertIn('Goal: Storage.', rendered_u2)
                self.assertNotIn('Goal: Parser.', rendered_u2)

    def test_unicode_whitespace_unit_headings_match_plan_units_and_fail_closed(self):
        plan_text = (
            '# Unicode Heading Plan\n\n'
            '### U1. First\n'
            'Goal: Parser.\n\n'
            '###\u00a0U2. Second\n'
            'Goal: Storage.\n'
        )
        self.assertEqual(pm.extract_unit_ids(plan_text), ['U1', 'U2'])
        self.assertEqual(d.plan_units(plan_text)[0], ['U1', 'U2'])

        rendered_u1 = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 0))
        self.assertEqual(d.plan_units(rendered_u1)[0], ['U1'])
        self.assertIn('Goal: Parser.', rendered_u1)
        self.assertNotIn('Goal: Storage.', rendered_u1)

        rendered_u2 = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 1, completed=('U1',)))
        self.assertEqual(d.plan_units(rendered_u2)[0], ['U2'])
        self.assertIn('Goal: Storage.', rendered_u2)
        self.assertNotIn('Goal: Parser.', rendered_u2)

    def test_trailing_setext_and_indented_sections_survive_excluded_unit_stripping(self):
        cases = (
            (
                'setext_h2_with_internal_thematic_break',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    'Goal: Storage.\n\n'
                    '---\n\n'
                    'Still inside U2 after a thematic break.\n\n'
                    'System-Wide Checks\n'
                    '------------------\n'
                    'Run full lint and smoke checks.\n'
                ),
                'System-Wide Checks\n------------------',
                'Still inside U2 after a thematic break.',
            ),
            (
                'setext_h1_after_list_without_false_match',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    '- Item 1\n'
                    '  continued line\n'
                    '---\n'
                    'Still inside U2 after list thematic break.\n\n'
                    'Final Verification\n'
                    '==================\n'
                    'Run end-to-end checks.\n'
                ),
                'Final Verification\n==================',
                'Still inside U2 after list thematic break.',
            ),
            (
                'indented_atx_h2',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    'Goal: Storage.\n'
                    '  #### U2 private detail\n'
                    'Private detail of U2.\n\n'
                    '  ## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                '  ## System-Wide Checks',
                'Private detail of U2.',
            ),
        )
        for name, plan_text, expected_trailing, excluded_body in cases:
            with self.subTest(case=name):
                rendered = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 0))
                self.assertEqual(d.plan_units(rendered)[0], ['U1'])
                self.assertIn('Goal: Parser.', rendered)
                self.assertNotIn('Goal: Storage.', rendered)
                self.assertNotIn(excluded_body, rendered)
                self.assertIn(expected_trailing, rendered)

    def test_unnumbered_plan_demotes_setext_and_indented_headings_without_touching_fences(self):
        unnumbered = (
            'Service Migration\n'
            '=================\n\n'
            '  ## API and tests\n'
            'Build endpoint.\n'
            '```sh\n'
            '# shell comment\n'
            'Fake Setext\n'
            '===========\n'
            '```\n\n'
            'Data migration\n'
            '--------------\n'
            'Backfill table rows.\n'
        )
        demoted = pm.demote_headings(unnumbered)
        self.assertIn('### Service Migration\n', demoted)
        self.assertIn('\n  #### API and tests\n', demoted)
        self.assertIn('\n#### Data migration\n', demoted)
        self.assertIn('\n# shell comment\nFake Setext\n===========\n', demoted)

        rendered = ic.render_module_plan(unnumbered, _make_ctx([['API and tests'], ['Data migration']], 0))
        self.assertIn('\n### Service Migration\n', rendered)
        self.assertIn('\n  #### API and tests\n', rendered)
        self.assertIn('\n#### Data migration\n', rendered)
        self.assertIn('\n# shell comment\nFake Setext\n===========\n', rendered)

    def test_frontmatter_with_html_comment_or_block_scalar_fence_does_not_desync_parsers(self):
        plans = (
            (
                'frontmatter_html_comment',
                (
                    '---\n'
                    'title: Comment in Frontmatter\n'
                    'description: Handle unclosed <!-- markers safely\n'
                    '---\n\n'
                    '# Comment Plan\n\n'
                    '### U1. First\n'
                    'Goal: First unit.\n\n'
                    '### U2. Second\n'
                    'Goal: Second unit.\n'
                ),
            ),
            (
                'frontmatter_indented_fence_in_block_scalar',
                (
                    '---\n'
                    'title: Fence in Frontmatter\n'
                    'notes: |\n'
                    '  ```markdown\n'
                    '  ### U2. Fake fenced unit inside YAML\n'
                    'execution: knowledge-work\n'
                    '---\n\n'
                    '# Fence Plan\n\n'
                    '### U1. First\n'
                    'Goal: First unit.\n\n'
                    '### U2. Second\n'
                    'Goal: Second unit.\n'
                ),
            ),
        )
        for name, plan_text in plans:
            with self.subTest(case=name):
                self.assertEqual(pm.extract_unit_ids(plan_text), ['U1', 'U2'])
                self.assertEqual(d.plan_units(plan_text)[0], ['U1', 'U2'])
                rendered = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 0))
                self.assertEqual(d.plan_units(rendered)[0], ['U1'])
                self.assertIn('Goal: First unit.', rendered)
                self.assertNotIn('Goal: Second unit.', rendered)

    def test_multi_paragraph_list_and_gfm_table_before_thematic_break_do_not_leak_excluded_unit(self):
        cases = (
            (
                'multi_paragraph_bullet_list',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    '- Goal: Storage.\n\n'
                    '  Keep schema backward compatible.\n'
                    '---\n'
                    '- Files: `src/storage.py`\n'
                    '- Verification: `pytest tests/test_storage.py`\n\n'
                    'System-Wide Checks\n'
                    '------------------\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['- Files: `src/storage.py`', 'pytest tests/test_storage.py', 'Keep schema backward compatible.'],
            ),
            (
                'multi_paragraph_list_with_lazy_continuation',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    '1. Goal: Storage.\n\n'
                    '   Keep schema backward compatible.\n'
                    'And preserve old fields.\n'
                    '---\n'
                    'Files: `src/storage.py`\n\n'
                    'System-Wide Checks\n'
                    '------------------\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Files: `src/storage.py`', 'And preserve old fields.'],
            ),
            (
                'gfm_pipe_table_with_outer_pipes',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    '| Field | Type |\n'
                    '| --- | --- |\n'
                    '| id | int |\n'
                    '---\n'
                    'Files: `src/storage.py`\n\n'
                    'System-Wide Checks\n'
                    '------------------\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Files: `src/storage.py`', '| id | int |'],
            ),
            (
                'gfm_pipe_table_header_only_and_no_outer_pipes',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Second\n'
                    'Field | Type\n'
                    '--- | ---\n'
                    '---\n'
                    'Files: `src/storage.py`\n\n'
                    'System-Wide Checks\n'
                    '------------------\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Files: `src/storage.py`', 'Field | Type'],
            ),
        )
        for name, plan_text, forbidden in cases:
            with self.subTest(case=name):
                rendered = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 0))
                self.assertEqual(d.plan_units(rendered)[0], ['U1'])
                self.assertIn('Goal: Parser.', rendered)
                for text in forbidden:
                    self.assertNotIn(text, rendered)
                self.assertIn('System-Wide Checks\n------------------', rendered)

        # Unnumbered plan demotion also preserves list continuations and GFM tables followed by '---'.
        unnumbered = (
            '# Service Plan\n\n'
            '## API\n'
            '- Primary requirement.\n\n'
            '  Continuation paragraph inside list.\n'
            '---\n\n'
            '| Field | Type |\n'
            '| --- | --- |\n'
            '| id | int |\n'
            '---\n\n'
            'Real Setext Section\n'
            '-------------------\n'
            'Details.\n'
        )
        rendered_unnumbered = ic.render_module_plan(unnumbered, _make_ctx([['API'], ['Storage']], 0))
        self.assertNotIn('#### Continuation paragraph inside list.', rendered_unnumbered)
        self.assertNotIn('#### | id | int |', rendered_unnumbered)
        self.assertIn('  Continuation paragraph inside list.\n---', rendered_unnumbered)
        self.assertIn('| id | int |\n---', rendered_unnumbered)
        self.assertIn('\n#### Real Setext Section\n', rendered_unnumbered)

    def test_bare_atx_heading_above_unit_token_does_not_match_across_newline(self):
        plan_text = (
            '# Split Line Heading Plan\n\n'
            '###\n'
            'U1 is mentioned in prose below an empty heading.\n\n'
            '### Unit\n'
            'U4 is also mentioned in prose below a Unit heading.\n\n'
            '### U2. Second\n'
            'Goal: Storage.\n\n'
            '### U3. Third\n'
            'Goal: CLI.\n'
        )
        self.assertEqual(pm.extract_unit_ids(plan_text), ['U2', 'U3'])
        self.assertEqual(d.plan_units(plan_text)[0], ['U2', 'U3'])

        rendered = ic.render_module_plan(plan_text, _make_ctx([['U2'], ['U3']], 0))
        self.assertEqual(d.plan_units(rendered)[0], ['U2'])
        self.assertIn('Goal: Storage.', rendered)
        self.assertNotIn('Goal: CLI.', rendered)

    def test_list_nested_atx_headings_do_not_leak_excluded_unit(self):
        cases = (
            (
                'bullet_list_item',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '- Update storage schema:\n\n'
                    '  ### Schema details\n'
                    '  Files: `src/storage.py`\n\n'
                    ' ## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Schema details', 'src/storage.py'],
                ' ## System-Wide Checks',
            ),
            (
                'ordered_list_item',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '1. Update storage schema:\n\n'
                    '   ### Schema details\n'
                    '   Files: `src/storage.py`\n\n'
                    '## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Schema details', 'src/storage.py'],
                '## System-Wide Checks',
            ),
            (
                'empty_marker_list_item',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '-\n'
                    '  ### Nested heading\n'
                    '  Files: `src/storage.py`\n\n'
                    '## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Nested heading', 'src/storage.py'],
                '## System-Wide Checks',
            ),
            (
                'nested_bullet_list',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '- Outer\n'
                    '  - Inner\n'
                    '  ### Nested heading\n'
                    '  Files: `src/storage.py`\n\n'
                    '## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Nested heading', 'src/storage.py'],
                '## System-Wide Checks',
            ),
        )
        for name, plan_text, forbidden, expected_trailing in cases:
            with self.subTest(case=name):
                rendered = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 0))
                self.assertEqual(d.plan_units(rendered)[0], ['U1'])
                self.assertIn('Goal: Parser.', rendered)
                for text in forbidden:
                    self.assertNotIn(text, rendered)
                self.assertIn(expected_trailing, rendered)

    def test_type6_html_blocks_do_not_leak_excluded_unit(self):
        cases = (
            (
                'details_with_setext_divider',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '<details>\n'
                    '<summary>Migration notes</summary>\n'
                    'Run backfill SQL\n'
                    '---\n'
                    '</details>\n'
                    'Files: `src/storage.py`\n\n'
                    '## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Migration notes', 'Run backfill SQL', 'src/storage.py'],
            ),
            (
                'details_with_atx_line',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '<details>\n'
                    '<summary>Notes</summary>\n'
                    '## Not a heading\n'
                    '</details>\n'
                    'Files: `src/storage.py`\n\n'
                    '## System-Wide Checks\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Not a heading', 'src/storage.py'],
            ),
            (
                'div_with_divider_and_atx_line',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n\n'
                    '### U2. Storage adapter\n'
                    '<div>\n'
                    'Row content\n'
                    '---\n'
                    '## Not a heading either\n'
                    '</div>\n'
                    'Files: `src/storage.py`\n\n'
                    'System-Wide Checks\n'
                    '------------------\n'
                    'Run full lint and smoke checks.\n'
                ),
                ['Row content', 'Not a heading either', 'src/storage.py'],
            ),
        )
        for name, plan_text, forbidden in cases:
            with self.subTest(case=name):
                rendered = ic.render_module_plan(plan_text, _make_ctx([['U1'], ['U2']], 0))
                self.assertEqual(d.plan_units(rendered)[0], ['U1'])
                self.assertIn('Goal: Parser.', rendered)
                for text in forbidden:
                    self.assertNotIn(text, rendered)
                self.assertIn('System-Wide Checks', rendered)

    def test_type6_html_block_wrapping_or_preceding_unit_heading_stays_synced(self):
        cases = (
            (
                'unit_inside_details_with_distinct_id',
                (
                    '# Plan\n\n'
                    '<!-- plan-modules: U1 U2 -->\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n'
                    '<details>\n'
                    '<summary>Example unit</summary>\n'
                    '### U9. Example inside details\n'
                    '</details>\n\n'
                    '### U2. Storage adapter\n'
                    'Goal: Storage.\n'
                ),
                ['U1', 'U2'],
                ['U1 U2'],
                'Goal: Parser.',
                'Goal: Storage.',
            ),
            (
                'unit_inside_details_with_reused_id',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n'
                    '<details>\n'
                    '<summary>Example unit</summary>\n'
                    '### U2. Fake example inside details\n'
                    '</details>\n\n'
                    '### U2. Storage adapter\n'
                    'Goal: Storage.\n'
                ),
                ['U1', 'U2'],
                [],
                'Goal: Parser.',
                'Goal: Storage.',
            ),
            (
                'unit_immediately_after_closing_details_without_blank_line',
                (
                    '# Plan\n\n'
                    '<!-- plan-modules: U1 U3 -->\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n'
                    '<details>\n'
                    '<summary>Notes</summary>\n\n'
                    'Expanded notes.\n\n'
                    '</details>\n'
                    '### U2. Absorbed into type-6 HTML block\n'
                    'Still part of U1 HTML block.\n\n'
                    '### U3. CLI entrypoint\n'
                    'Goal: CLI.\n'
                ),
                ['U1', 'U3'],
                ['U1 U3'],
                'Still part of U1 HTML block.',
                'Goal: CLI.',
            ),
            (
                'unit_immediately_after_hr_without_blank_line',
                (
                    '# Plan\n\n'
                    '### U1. First\n'
                    'Goal: Parser.\n'
                    '<hr>\n'
                    '### U2. Absorbed after hr\n'
                    'Still part of U1 after hr.\n\n'
                    '### U3. CLI entrypoint\n'
                    'Goal: CLI.\n'
                ),
                ['U1', 'U3'],
                [],
                'Still part of U1 after hr.',
                'Goal: CLI.',
            ),
        )
        for name, plan_text, expected_units, expected_overrides, active_marker, excluded_marker in cases:
            with self.subTest(case=name):
                _, body = pm.split_frontmatter(plan_text)
                scanned_units = [h.unit_id for h in pm.scan_headings(body) if h.unit_id is not None]
                self.assertEqual(pm.extract_unit_ids(plan_text), expected_units)
                self.assertEqual(scanned_units, expected_units)
                self.assertEqual(d.plan_units(plan_text), (expected_units, expected_overrides))

                groups = [[uid] for uid in expected_units]
                rendered_first = ic.render_module_plan(plan_text, _make_ctx(groups, 0))
                self.assertEqual(pm.extract_unit_ids(rendered_first), [expected_units[0]])
                if not expected_overrides:
                    self.assertEqual(d.plan_units(rendered_first)[0], [expected_units[0]])
                self.assertIn(active_marker, rendered_first)
                self.assertNotIn(excluded_marker, rendered_first)

                rendered_second = ic.render_module_plan(
                    plan_text,
                    _make_ctx(groups, 1, completed=(expected_units[0],)),
                )
                self.assertEqual(pm.extract_unit_ids(rendered_second), [expected_units[1]])
                if not expected_overrides:
                    self.assertEqual(d.plan_units(rendered_second)[0], [expected_units[1]])
                self.assertIn(excluded_marker, rendered_second)
                self.assertNotIn(active_marker, rendered_second)

    def test_banner_placement_uses_scan_headings_for_multiline_setext_and_comment_h1(self):
        multiline_h1_plan = (
            'Multi-line\n'
            'Feature Plan\n'
            '============\n\n'
            '### U1. First\n'
            'Goal: Parser.\n\n'
            '### U2. Second\n'
            'Goal: Storage.\n'
        )
        headings = pm.scan_headings(multiline_h1_plan)
        self.assertEqual((headings[0].start_line, headings[0].end_line, headings[0].level), (0, 3, 1))
        rendered = ic.render_module_plan(multiline_h1_plan, _make_ctx([['U1'], ['U2']], 0))
        self.assertTrue(
            rendered.startswith('Multi-line\nFeature Plan\n============\n\n## Execute-Plan Module Context\n')
        )
        self.assertEqual(d.plan_units(rendered)[0], ['U1'])
        self.assertNotIn('Goal: Storage.', rendered)

        comment_only_h1_plan = (
            '# <!-- comment -->\n\n'
            '### U1. First\n'
            'Goal: Parser.\n\n'
            '### U2. Second\n'
            'Goal: Storage.\n'
        )
        headings2 = pm.scan_headings(comment_only_h1_plan)
        self.assertEqual(headings2[0].unit_id, 'U1')
        rendered2 = ic.render_module_plan(comment_only_h1_plan, _make_ctx([['U1'], ['U2']], 0))
        self.assertTrue(rendered2.startswith('## Execute-Plan Module Context\n'))
        self.assertIn('# <!-- comment -->', rendered2)
        self.assertEqual(d.plan_units(rendered2)[0], ['U1'])
        self.assertNotIn('Goal: Storage.', rendered2)


if __name__ == '__main__':
    unittest.main()
