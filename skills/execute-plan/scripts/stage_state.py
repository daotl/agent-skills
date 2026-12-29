"""Canonical pre-partition stage and publication state classifier (single source of truth)."""
from dataclasses import dataclass
import os
import re
import subprocess

import linked_run as lr


_REV_RE = re.compile(r'^(?:[0-9a-f]{40}|[0-9a-f]{64})$')
PRE_PARTITION_DRIFT_REASON = (
    'Plan review has already concluded, but HEAD no longer matches the concluded plan/sizing commit; '
    'restore the reviewed checkout before resuming size_modules.'
)


def _valid_sha(d, val):
    rev_re = getattr(d, '_REV_RE', _REV_RE)
    return isinstance(val, str) and bool(rev_re.fullmatch(val))


@dataclass(frozen=True)
class RunPhaseState:
    """Read-only classification of pre-partition vs post-partition run state."""
    phase: str  # 'intake' | 'plan_review' | 'size_modules' | 'post_partition' | 'unknown_state'
    partition_exists: bool
    pending_pre_partition: tuple | None
    plan_review_concluded: bool
    resume_from: str | None
    pre_partition_drifted: bool = False


def has_partition(d):
    """Single canonical check for whether partition.json has been published."""
    return d.file_for('partition').exists()


def expected_module_base(scope, default_base, adoption=None, *, audit_base=None):
    """Canonical expected base SHA for a module scope, honoring adopted active or fresh-start bases."""
    if not isinstance(adoption, dict):
        return default_base
    active = adoption.get('active') or {}
    if active.get('scope') == scope:
        return active['base']
    if adoption.get('next_stage') == f'{scope}:implement':
        audit = audit_base if audit_base is not None else adoption.get('audit')
        if audit is not None:
            return audit
    return default_base


def final_plan_verified_or_boundary(base, head_sha, verified, last_boundary):
    """Pure predicate: once final-plan verified.json exists, head_sha must match it; otherwise head_sha must match last_boundary."""
    if isinstance(verified, list) and len(verified) == 3 and verified[0] == 'final-plan':
        return verified == ['final-plan', base, head_sha]
    return head_sha == last_boundary


def final_plan_head_authorized(d, base, head_sha):
    """Return True iff head_sha is authorized for final-plan review (last module boundary or verified final-plan fix)."""
    if not _valid_sha(d, head_sha):
        return False
    final_verified_recorded = False
    verified_head = None
    verified = None
    if d.file_for('verified').exists():
        try:
            verified = d.load('verified')
        except (OSError, ValueError):
            return False
        if isinstance(verified, list) and len(verified) == 3 and verified[0] == 'final-plan':
            final_verified_recorded = True
            verified_head = verified[2]
            if final_plan_verified_or_boundary(base, head_sha, verified, None):
                return True
    if d.file_for('code-commit').exists():
        try:
            intent = d.load('code-commit')
            if (isinstance(intent, dict) and 'prepare' not in intent
                    and intent.get('scope') == 'final-plan' and intent.get('base') == base
                    and intent.get('result') in ('clean', 'again')
                    and _valid_sha(d, intent.get('parent')) and intent.get('parent') != head_sha
                    and (not final_verified_recorded or intent.get('parent') == verified_head)):
                head_meta = d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', head_sha).splitlines()
                if len(head_meta) == 3 and [intent.get('parent'), intent.get('tree'), intent.get('subject')] == head_meta:
                    return True
        except Exception:
            pass
    if final_verified_recorded:
        return False
    if not has_partition(d):
        return False
    try:
        partition = d.load('partition')
        if not isinstance(partition, dict) or not isinstance(partition.get('modules'), list):
            return False
        scopes = [','.join(g['refs']) for g in partition['modules']]
        if len(scopes) <= 1:
            return False
        resolved = d.resolved_modules(scopes) if hasattr(d, 'resolved_modules') else (
            d.load('completed') if d.file_for('completed').exists() else {}
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return isinstance(resolved, dict) and list(resolved) == scopes and final_plan_verified_or_boundary(
        base, head_sha, verified, resolved.get(scopes[-1]),
    )


def require_code_review_head_authorized(d, scope, base, head_sha, *,
                                        require_module_verified=False,
                                        check_simplify=False,
                                        check_fix_receipt=True,
                                        fix_receipt_error=None):
    """Single source of truth for code-review HEAD and unconsumed fix-receipt authorization."""
    already_verified = d.file_for('verified').exists() and d.load('verified') == [scope, base, head_sha]
    if scope == 'final-plan':
        if not final_plan_head_authorized(d, base, head_sha):
            raise ValueError('HEAD is not verified for final-plan review; inspect the checkout before resuming')
    elif check_simplify:
        if not (already_verified and d.file_for('simplify').exists()):
            raise ValueError('module not verified after simplification')
    else:
        need_verified = bool(require_module_verified)
        if not need_verified:
            seed_cont = d.sd.optional_artifact(d, 'continuation') or {}
            seed_sw = d.sd.optional_artifact(d, 'switch') or {}
            need_verified = (
                (seed_cont.get('target_kind') == 'module' and seed_cont.get('scope') == scope)
                or (lr.is_module_review_switch_mode(seed_sw.get('resume_mode'))
                    and seed_sw.get('active_scope') == scope)
            )
        if need_verified and not already_verified:
            raise ValueError('module commit is not verified at HEAD; verify it first before code review')
    if check_fix_receipt and not already_verified and d.file_for('fix-receipt').exists():
        saved_fix = d.load('fix-receipt')
        if not (isinstance(saved_fix, dict) and not (
            saved_fix.get('scope') == scope
            and saved_fix.get('base') == base
            and saved_fix.get('sha') != head_sha
        )):
            raise ValueError(
                fix_receipt_error
                or 'pending fix receipt does not match HEAD; verify or restore the checkout before code review'
            )


def plan_review_concluded(d, head_sha):
    """Detect whether plan review has already landed cleanly/accepted without depending on a clean working plan."""
    if has_partition(d):
        return True
    head_valid = _valid_sha(d, head_sha)
    if d.file_for('partition-commit').exists():
        try:
            intent = d.load('partition-commit')
            if (isinstance(intent, dict) and _valid_sha(d, intent.get('parent'))
                    and ('prepare' not in intent or (head_valid and intent.get('parent') != head_sha))):
                return True
        except (OSError, ValueError):
            pass
    if d.file_for('acceptance-commit').exists():
        try:
            intent = d.load('acceptance-commit')
            if (isinstance(intent, dict) and _valid_sha(d, intent.get('parent'))
                    and intent.get('result') == d.ACCEPTED
                    and 'prepare' not in intent and head_valid and intent.get('parent') != head_sha):
                return True
        except (OSError, ValueError):
            pass
    if d.file_for('plan-commit').exists():
        try:
            intent = d.load('plan-commit')
            if (isinstance(intent, dict) and _valid_sha(d, intent.get('parent'))
                    and intent.get('result') == 'clean'
                    and 'prepare' not in intent and head_valid and intent.get('parent') != head_sha):
                return True
        except (OSError, ValueError):
            pass
    if d.file_for('switch').exists():
        try:
            sw = d.load('switch')
            if isinstance(sw, dict) and sw.get('resume_mode') == 'switch_sizing':
                return True
        except (OSError, ValueError):
            pass
    return False


def plan_review_concluded_at_head(d, head_sha):
    """Return True iff HEAD itself is the exact concluded plan/acceptance/partition/sizing commit (ignoring dirty edits)."""
    if has_partition(d):
        return True
    if not _valid_sha(d, head_sha):
        return False
    try:
        head_meta = d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', head_sha).splitlines()
    except Exception:
        return False
    if len(head_meta) != 3:
        return False
    for key, req_result in (
        ('partition-commit', None),
        ('acceptance-commit', d.ACCEPTED),
        ('plan-commit', 'clean'),
    ):
        if d.file_for(key).exists():
            try:
                intent = d.load(key)
            except (OSError, ValueError):
                continue
            if (isinstance(intent, dict) and _valid_sha(d, intent.get('parent'))
                    and 'prepare' not in intent
                    and (req_result is None or intent.get('result') == req_result)
                    and [intent.get('parent'), intent.get('tree'), intent.get('subject')] == head_meta):
                return True
    if d.file_for('switch').exists():
        try:
            sw = d.load('switch')
            if (isinstance(sw, dict) and sw.get('resume_mode') == 'switch_sizing'
                    and sw.get('reviewed_sha_for_sizing') == head_sha):
                return True
        except (OSError, ValueError):
            pass
    return False


def classify_run_state(d, observed, *, plan_done_fn=None):
    """Classify pre-partition / pending-publication state once for stage_blockers, diagnostics, and git_scene."""
    pending = d.rc.pending_pre_partition_publication(d, observed)
    part_exists = has_partition(d)
    concluded = plan_review_concluded(d, observed['head'])
    if pending:
        target = pending[0]
        if target == 'intake':
            phase = 'intake'
        elif target == 'unknown_state':
            phase = 'unknown_state'
        elif target == 'size_modules':
            phase = 'size_modules'
        else:
            phase = 'plan_review'
        return RunPhaseState(
            phase=phase,
            partition_exists=part_exists,
            pending_pre_partition=pending,
            plan_review_concluded=concluded,
            resume_from=target,
        )
    if not part_exists:
        done_at_head = (
            (plan_done_fn(d) if plan_done_fn is not None else d.sd.plan_review_done(d))
            or plan_review_concluded_at_head(d, observed['head'])
        )
        if done_at_head:
            return RunPhaseState(
                phase='size_modules',
                partition_exists=False,
                pending_pre_partition=None,
                plan_review_concluded=True,
                resume_from='size_modules',
            )
        if concluded:
            return RunPhaseState(
                phase='unknown_state',
                partition_exists=False,
                pending_pre_partition=None,
                plan_review_concluded=True,
                resume_from='unknown_state',
                pre_partition_drifted=True,
            )
        head_sha = observed.get('head')
        if d.file_for('plan-start').exists():
            try:
                start = d.load('plan-start')
                start_sha = start if isinstance(start, str) else (start.get('sha') if isinstance(start, dict) else None)
            except (OSError, ValueError):
                start_sha = None
            if not isinstance(start_sha, str) or start_sha != head_sha:
                return RunPhaseState(
                    phase='unknown_state',
                    partition_exists=False,
                    pending_pre_partition=None,
                    plan_review_concluded=False,
                    resume_from='unknown_state',
                )
        inputs_rev = os.environ.get('INPUTS_REV')
        if _valid_sha(d, inputs_rev) and _valid_sha(d, head_sha):
            try:
                anc = subprocess.run(
                    ['git', '--no-optional-locks', 'merge-base', '--is-ancestor', inputs_rev, head_sha],
                    capture_output=True,
                )
            except OSError:
                anc = None
            if anc is None or anc.returncode != 0:
                return RunPhaseState(
                    phase='unknown_state',
                    partition_exists=False,
                    pending_pre_partition=None,
                    plan_review_concluded=False,
                    resume_from='unknown_state',
                )
        return RunPhaseState(
            phase='plan_review',
            partition_exists=False,
            pending_pre_partition=None,
            plan_review_concluded=False,
            resume_from='review_plan.plan_review',
        )
    return RunPhaseState(
        phase='post_partition',
        partition_exists=True,
        pending_pre_partition=None,
        plan_review_concluded=True,
        resume_from=None,
    )
