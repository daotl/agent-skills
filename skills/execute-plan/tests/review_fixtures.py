"""Shared non-TestCase fixture mixins for execute-plan and CE review tests."""
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

from fixture_env import isolate_fixture_env

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / 'scripts'
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
import execute_plan as d  # noqa: E402
import review_temp_policy as rtp  # noqa: E402


class ExecutePlanFixtureMixin:
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        isolate_fixture_env(os.environ)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        old = Path.cwd()
        os.chdir(tmp.name)
        self.addCleanup(os.chdir, old)
        d.git('init', '-qb', 'fixture')
        d.git('config', 'user.name', 'Test')
        d.git('config', 'user.email', 'test@example.invalid')
        self.plan = Path('docs/dev/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        Path(d.CE_CONFIG).parent.mkdir()
        Path(d.CE_CONFIG).write_text('# CE artifact root\ndocs_root: docs/dev\n')
        self.plan.write_text('### U1. One\n### U2. Two\n')
        d.git('add', '.')
        d.git('commit', '-qm', 'plan')
        self.sha = d.git('rev-parse', 'HEAD')
        d.git('switch', '-qc', d.branch(self.plan, self.sha))
        out = tempfile.TemporaryDirectory(dir=Path(tmp.name).parent)
        self.addCleanup(out.cleanup)
        self.out = Path(out.name)
        mod = patch.dict(os.environ, INPUTS_PLAN=str(self.plan), INPUTS_REV=self.sha,
                         ARTIFACTS_DIR=str(self.out))
        mod.start()
        self.addCleanup(mod.stop)
        d.init()

    def finish_plan(self, sha, report):
        return d.finish('plan', sha, d.review_receipt('plan', sha, report))

    def report(self, **changes):
        return dict({'coverage_complete': True, 'findings': [], 'blockers': [],
                     'summary': 'checked scope', 'skills': []}, **changes)

    def proposal(self, *groups):
        return {'modules': [{'refs': g.split(','), 'reason': 'One testable outcome',
                             'acceptance': 'Targeted behavior tests pass'} for g in groups]}

    def start_review(self):
        d.prepare(self.proposal('U1,U2'), self.sha)
        d.select()
        path = Path('feature')
        path.write_text('implementation\n')
        d.git('add', 'feature')
        d.git('commit', '-qm', 'implement')
        return path, d.begin('code')


class CETempDirFixtureMixin:
    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        isolate_fixture_env(os.environ)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo = self.base / 'MyRepo'
        self.repo.mkdir()
        self.out = self.base / 'MyArtifacts'
        self.out.mkdir()
        self.fake_tmp = self.base / 'FakeTmp'
        self.fake_tmp.mkdir()
        self.alt_tmpdir = self.base / 'AltTmpDir'
        self.alt_tmpdir.mkdir()
        old = Path.cwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)
        d.git('init', '-qb', 'main')
        d.git('config', 'user.name', 'Test')
        d.git('config', 'user.email', 'test@example.invalid')
        self.plan = Path('docs/plans/feature-plan.md')
        self.plan.parent.mkdir(parents=True)
        self.plan.write_text('### U1. One\n', encoding='utf-8')
        Path(d.CONFIG).parent.mkdir()
        Path(d.CONFIG).write_text('template = "compound-engineering"\n', encoding='utf-8')
        d.git('add', '.')
        d.git('commit', '-qm', 'init')
        self.sha = d.git('rev-parse', 'HEAD')
        d.git('switch', '-qc', d.branch(self.plan, self.sha))
        mod = patch.dict(
            os.environ,
            INPUTS_PLAN=str(self.plan),
            INPUTS_REV=self.sha,
            ARTIFACTS_DIR=str(self.out),
            TMPDIR=str(self.alt_tmpdir),
        )
        mod.start()
        self.addCleanup(mod.stop)
        d.init()

    def _report(self, **changes):
        return dict(
            {
                'coverage_complete': True,
                'findings': [],
                'blockers': [],
                'missing_tasks': [],
                'decisions': [],
                'prerequisites': [],
                'summary': 'checked scope',
                'skills': ['compound-engineering 3.40.0 (ce-code-review)'],
            },
            **changes,
        )

    def _start_code_review(self):
        d.prepare({'modules': [{'refs': ['U1'], 'reason': 'single unit', 'acceptance': 'tests pass'}]}, self.sha)
        d.select()
        feature = Path('feature.txt')
        feature.write_text('implemented\n', encoding='utf-8')
        d.git('add', 'feature.txt')
        d.git('commit', '-qm', 'implement')
        d.implemented(
            {
                'status': 'complete',
                'not_published': True,
                'verification': 'ok',
                'skills': ['compound-engineering 3.40.0 (ce-work)'],
            }
        )
        return d.begin('code')

    def _stopped_ce(self, missing='correctness,security', **extra):
        sha = self._start_code_review()
        self.enterContext(patch.object(rtp, 'PRIMARY_TEMP_BASE', str(self.fake_tmp)))
        d.workflow_stage('code_review')
        reason = 'artifact_incomplete' + (' missing_reviewers=' + missing if missing else '')
        with self.assertRaisesRegex(ValueError, 'artifact_incomplete'):
            d.review_receipt('code', sha, self._report(
                artifact_failure={'status': 'failed', 'reason': reason},
                external_review={'status': 'completed', 'usable_receipt': True}, **extra,
            ))
        return sha, d.recovery_context()
