"""Shared Git fixtures and receipt builders for verification and recovery suites."""
from pathlib import Path
import unittest

import test_execute_plan as fixture
import test_implement_context as context
import test_stage_diagnostics as diag_fixture
import verification_evidence as ve

d = fixture.d
sd = diag_fixture.sd


def make_entry(
    target='U1',
    *,
    behavior_changed=True,
    inspected=(),
    added=(),
    reused=(),
    red=None,
    commands=(('pytest -q', '1 passed'),),
    exception=None,
):
    return {
        'target': target,
        'behavior_changed': behavior_changed,
        'existing_tests_inspected': list(inspected),
        'tests_added_or_changed': list(added),
        'tests_reused_unchanged': list(reused),
        'red_or_characterization': red,
        'commands_run': [
            {'command': item[0], 'outcome': item[1], 'status': item[2] if len(item) > 2 else 'passed'}
            for item in commands
        ],
        'exception_reason': exception,
    }


def make_impl_receipt(
    *,
    status='complete',
    not_published=True,
    behavior_change=True,
    verification='pytest -q passed',
    evidence=(),
    skills=('worker 1.0',),
    blocker=None,
    handoff=None,
):
    return {
        'status': status,
        'not_published': not_published,
        'behavior_change': behavior_change,
        'verification': verification,
        'verification_evidence': list(evidence),
        'skills': list(skills),
        'blocker': blocker,
        'handoff': handoff,
    }


def make_fix_receipt(
    *,
    complete=True,
    behavior_change=True,
    evidence='fixed regression',
    verification_evidence=(),
    blocker=None,
):
    return {
        'complete': complete,
        'behavior_change': behavior_change,
        'evidence': evidence,
        'verification_evidence': list(verification_evidence),
        'blocker': blocker,
    }



class VerificationEvidenceBase(unittest.TestCase):
    setUp = fixture.ExecutePlanTest.setUp
    proposal = fixture.ExecutePlanTest.proposal
    report = fixture.ExecutePlanTest.report
    _commit_plan_and_config = context.ImplementContextTest._commit_plan_and_config

    def _start_module(self, *, plan_text=context.MULTI_UNIT_PLAN, config_text=None, partition=('U1', 'U2,U3')):
        rev = self._commit_plan_and_config(plan_text, config_text)
        d.prepare(self.proposal(*partition), rev)
        return d.select()

    def _start_fix(self, final=False):
        self._start_module()
        for unit in ('U1', 'U2,U3'):
            path = 'parser.py' if unit == 'U1' else 'other.py'
            Path(path).write_text('x = 1\n')
            d.git('add', path)
            d.git('commit', '-qm', unit)
            d.implemented(dict(status='complete', not_published=True, verification='checked'))
            if not final:
                break
            d.review_action(d.begin('code'), self.report())
            if d.advance(unit) == 'again':
                d.select()
        if final:
            d.final_scope()
        reviewed = d.begin('code')
        report = self.report(findings=['fix parser'])
        d.review_action(reviewed, report)
        Path('parser.py').write_text('x = 2\n')
        return reviewed, report

    def _backfill(self, final=False, *, broken=False):
        reviewed, report = self._start_fix(final)
        if broken:
            Path('parser.py').write_text('x = 2  \n')
        with self.assertRaisesRegex(ValueError, 'missing_input'):
            d.check_fix(reviewed, make_fix_receipt())
        sd.prepare_stage_resume(d, resume_from='fix')
        Path('test_parser.py').write_text('from parser import x\nassert x == 2\n')
        receipt = make_fix_receipt(verification_evidence=[make_entry(added=['test_parser.py'])])
        return reviewed, report, receipt, d.check_fix(reviewed, receipt)
