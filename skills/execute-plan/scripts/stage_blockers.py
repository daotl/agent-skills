"""Low-level Git scene observation, blocker diagnostics, receipt parsing, and reconcile validation."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

import artifact_store as astore
import simplify_gates as sg
import stage_state as st_state
import verification_evidence as ve
from git_scene import (
    ScopeReadError, active_scope, observe_git_state, protected_paths_for, worktree_digest,
)


SCHEMA_VERSION = 1
PENDING_INPUT = frozenset({'pending_head', 'pending_receipt'})
MAX_SAFE_RETRIES = 2
MAX_LOG_CHARS = 16384


class BlockerPersistenceError(OSError):
    """Raised when auxiliary post-publish writes fail after stage-blocker.json is already durable."""

BLOCKER_CATEGORIES = (
    'missing_input',
    'environment_unavailable',
    'human_decision_required',
    'verification_failed',
    'unknown_state',
)

CATEGORY_LABELS = {
    'missing_input': '输入缺失',
    'environment_unavailable': '环境不可用',
    'human_decision_required': '需人工决定',
    'verification_failed': '验证失败',
    'unknown_state': '状态不明，需检查',
}

BLOCKER_FIELDS = frozenset({'category', 'reason', 'questions', 'unblock_condition', 'retryable'})

_TRANSIENT_ENV_RE = re.compile(
    r'\b(timeout|timed out|connection reset|connection refused|temporarily unavailable|'
    r'transient|rate[- ]limit|429|502|503|504|529|overloaded|econnreset|etimedout|'
    r'network hiccup|transport)\b|临时|超时|限流|网络波动',
    re.I,
)
_PERSISTENT_ENV_RE = re.compile(
    r'\b(command not found|not installed|no such file or directory|permission denied|'
    r'eacces|eperm|unauthorized|forbidden|authentication|quota exhausted|'
    r'sandbox|executable not found|module not found)\b|未安装|权限拒绝|无权限|认证失败|配额',
    re.I,
)
_HUMAN_DECISION_RE = re.compile(
    r'\b(human decision|need(?:s)? decision|product decision|ambiguous|clarif(?:y|ication)|'
    r'choose between|confirm whether|requires approval|which option|unresolved question|'
    r'conflicting requirements)\b|人工决定|需要确认|需确认|二选一|歧义|请决定',
    re.I,
)
_MISSING_INPUT_RE = re.compile(
    r'\b(missing input|missing required|not provided|absent|missing config|'
    r'missing credential|missing secret|missing env|env(?:ironment)? var(?:iable)? .*not set|'
    r'missing fixture|missing artifact|missing api[_ ]?key|missing token|missing file|'
    r'missing verification)\b|输入缺失|缺少输入|缺少配置|缺少密钥|未提供',
    re.I,
)
_ENV_UNAVAILABLE_RE = re.compile(
    r'\b(environment unavailable|env unavailable|offline|network|unreachable|timeout|timed out|'
    r'connection refused|connection reset|permission denied|command not found|not installed|'
    r'service unavailable|daemon|sandbox|rate[- ]limit|quota|503|529|overloaded|transport|'
    r'executable not found|cannot launch)\b|环境不可用|服务不可用|未安装|权限拒绝|超时|离线|网络',
    re.I,
)
_VERIFICATION_FAILED_RE = re.compile(
    r'\b(verification failed|test(?:s)? failed|assertion(?:error)?|lint failed|typecheck failed|'
    r'build failed|check failed|failing test|exit code [1-9]|non-zero exit|diff --check|'
    r'not_published|protected)\b|验证失败|测试失败|检查失败|构建失败',
    re.I,
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def collapse(text):
    return ' '.join(str(text).split())


def _bound_text(text, limit=MAX_LOG_CHARS):
    if text is None:
        return None
    text = str(text)
    if len(text) <= limit:
        return text
    return text[:limit] + f'\n... [truncated {len(text) - limit} chars; see evidence_file]'


def _safe_slug(value):
    text = str(value or 'none')
    slug = re.sub(r'[^A-Za-z0-9._-]+', '-', text).strip('-')[:48] or 'none'
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()[:8]
    return f'{slug}-{digest}'


def validate_blocker_payload(blocker):
    """Validate optional structured blocker object (supports OpenAI/Codex strict-mode nulls)."""
    if blocker is None:
        return None
    _require(isinstance(blocker, dict), 'blocker must be a JSON object or null')
    extra = set(blocker) - BLOCKER_FIELDS
    _require(not extra, f'unexpected blocker fields: {", ".join(sorted(extra))}')
    category = blocker.get('category')
    _require(isinstance(category, str) and category in BLOCKER_CATEGORIES,
             f'invalid blocker.category: {category!r}')
    reason = blocker.get('reason')
    _require(isinstance(reason, str) and bool(reason.strip()),
             'blocker.reason must be a non-empty string')
    questions = blocker.get('questions', [])
    if questions is None:
        questions = []
    _require(isinstance(questions, list) and all(isinstance(q, str) and q.strip() for q in questions),
             'blocker.questions must be a list of non-empty strings')
    unblock = blocker.get('unblock_condition')
    if unblock is not None:
        _require(isinstance(unblock, str) and bool(unblock.strip()),
                 'blocker.unblock_condition must be a non-empty string or null')
        unblock = collapse(unblock)
    retryable = blocker.get('retryable')
    if retryable is not None:
        _require(type(retryable) is bool, 'blocker.retryable must be a boolean or null')
    return {
        'category': category,
        'reason': collapse(reason),
        'questions': list(questions),
        'unblock_condition': unblock,
        'retryable': retryable,
    }


def classify_text_blocker(text, *, default='unknown_state'):
    """Conservatively classify an unstructured reason into one of the five canonical categories."""
    if not isinstance(text, str) or not text.strip():
        return default
    if _HUMAN_DECISION_RE.search(text):
        return 'human_decision_required'
    if _MISSING_INPUT_RE.search(text):
        return 'missing_input'
    if _ENV_UNAVAILABLE_RE.search(text):
        return 'environment_unavailable'
    if _VERIFICATION_FAILED_RE.search(text):
        return 'verification_failed'
    return default


def compute_retry_policy(category, observed, attempt, retryable_hint=None, reason=''):
    """Only allow bounded safe retries for transient environment issues on a clean base tree."""
    if observed['protected_paths']:
        return {
            'safe_to_retry': False,
            'max_retries': 0,
            'retry_reason': 'protected paths were modified; inspect and restore protected files before resuming',
        }
    if observed['base'] and not observed['base_is_ancestor']:
        return {
            'safe_to_retry': False,
            'max_retries': 0,
            'retry_reason': 'HEAD is not descended from base; inspect commit history before resuming',
        }
    if observed['dirty'] or (observed['commits_ahead'] or 0) > 0:
        return {
            'safe_to_retry': False,
            'max_retries': 0,
            'retry_reason': 'worktree contains uncommitted edits or unverified commits; inspect scene before resuming',
        }
    if category != 'environment_unavailable':
        return {
            'safe_to_retry': False,
            'max_retries': 0,
            'retry_reason': f'category {category} is not safe for blind automatic retry',
        }
    if retryable_hint is False or _PERSISTENT_ENV_RE.search(reason or ''):
        return {
            'safe_to_retry': False,
            'max_retries': 0,
            'retry_reason': 'environment issue requires operator remediation before resuming',
        }
    is_transient = retryable_hint is True or bool(_TRANSIENT_ENV_RE.search(reason or ''))
    if not is_transient:
        return {
            'safe_to_retry': False,
            'max_retries': 0,
            'retry_reason': 'environment failure is not confirmed transient; inspect environment before resuming',
        }
    if attempt <= MAX_SAFE_RETRIES:
        return {
            'safe_to_retry': True,
            'max_retries': MAX_SAFE_RETRIES,
            'retry_reason': f'transient environment failure on clean tree (attempt {attempt} of {MAX_SAFE_RETRIES} safe retries)',
        }
    return {
        'safe_to_retry': False,
        'max_retries': MAX_SAFE_RETRIES,
        'retry_reason': f'safe retry budget exhausted ({MAX_SAFE_RETRIES} retries used); inspect environment before resuming',
    }


def plan_review_done(d):
    if st_state.has_partition(d) or d.file_for('adoption').exists():
        return True
    try:
        d.reviewed_sizing_base()
        return True
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def _next_after_module_resolution(d, observed=None, completed=None, skipped=None):
    import linked_run as lr
    try:
        partition = d.load('partition')
        if not isinstance(partition, dict) or not isinstance(partition.get('modules'), list) or not partition['modules']:
            return 'unknown_state'
        scopes = [','.join(group['refs']) for group in partition['modules']]
        if completed is None:
            completed = d.load('completed') if d.file_for('completed').exists() else {}
        if skipped is None:
            skipped = d.skipped_modules() if hasattr(d, 'skipped_modules') else {}
        resolved = lr.resolve_ordered_modules(scopes, completed, skipped)
        default_base = resolved[scopes[len(resolved) - 1]] if resolved else d.partition_base(partition)
        if len(resolved) < len(scopes):
            adoption = d.adoption_state() if hasattr(d, 'adoption_state') else None
            expected_base = st_state.expected_module_base(scopes[len(resolved)], default_base, adoption)
        else:
            expected_base = default_base
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return 'unknown_state'
    if isinstance(observed, dict) and observed.get('head') != expected_base:
        return 'unknown_state'
    if len(resolved) < len(scopes):
        return 'modules.select'
    return 'final_review.code_review' if len(scopes) > 1 else 'done'


def optional_artifact(d, key):
    return astore.load_typed(d, key, required=False)


def require_no_pending_waiver(d):
    if not d.file_for('verified').exists() and d.file_for('simplify').exists():
        _require(d.load('simplify').get('status') != 'skipped_by_human',
                 'interrupted waiver: inspect stage-status and repeat --skip-simplify with the new context')


def _pending_receipt(d, scope, observed, checkpoint):
    key = 'simplify-screen' if checkpoint else 'impl-handoff'
    if not d.file_for(key).exists():
        return None
    saved = d.load(key)
    _require(isinstance(saved, dict) and saved.get('scope') == scope['scope'] and saved.get('base') == scope['base'],
             f'unknown_state: stale {key} binding')
    if checkpoint:
        _require(saved.get('impl_head') == checkpoint['impl_head'] and saved.get('action') in ('skip', 'run'),
                 'unknown_state: stale simplify-screen')
    if checkpoint and PENDING_INPUT.isdisjoint(saved):
        return None
    if checkpoint:
        _require(saved['action'] == 'run', 'unknown_state: pending receipt for a skipped pass')
    else:
        _require(saved.get('impl_head') == observed['head'], 'unknown_state: stale implementation handoff')
    receipt = saved.get('pending_receipt')
    _require(saved.get('pending_head') == observed['head'] and isinstance(receipt, dict)
             and receipt.get('status') == 'complete' and receipt.get('not_published') is True
             and receipt.get('blocker') is None, f'unknown_state: stale or incomplete pending receipt in {key}')
    return receipt


def disallowed_reconcile_paths(d, rec, head):
    return ve.recovery_rejections(rec['prior_head'], head, protected_paths=lambda paths: protected_paths_for(d, paths))


def reconcile_rejections(d, rec, head):
    """Use the same dirty and committed path checks for diagnostics and dispatch."""
    dirty = d.dirty()
    rejected = dict.fromkeys(protected_paths_for(d, dirty), 'protected path')
    for path in dirty:
        if path in rejected:
            continue
        reason = ve.recovery_path_issue(path)
        if not reason and (not ve.regular_in_tree(head, path, allow_absent=True)
                           or ve.has_symlink_component(path) or (Path(path).exists() and not Path(path).is_file())
                           or not ve.regular_in_index(path, allow_absent=True)):
            reason = 'not a regular test file transition'
        if reason:
            rejected[path] = reason
    if head != rec['prior_head']:
        rejected.update(disallowed_reconcile_paths(d, rec, head))
    return rejected


def require_reconcile_test_only(d, rec, head, *, guidance='preserve commits, inspect stage-status and run resume-stage --from implement for production rework'):
    rejected = reconcile_rejections(d, rec, head)
    if rejected:
        prefix = 'dirty or uncertain module checkout: ' if d.dirty() else ''
        raise ValueError(f'{prefix}{ve.rejection_reason(rejected)}; {guidance}')


def validate_reconcile_identity(d, rec, *, scope, base, rev_re):
    _require(
        isinstance(rec, dict)
        and rec.get('scope') == scope
        and rec.get('base') == base
        and isinstance(rec.get('prior_head'), str)
        and bool(rev_re.fullmatch(rec['prior_head']))
        and rec['prior_head'] != base,
        'stale or mismatched impl-reconcile state',
    )
    prior_head = rec['prior_head']
    receipt = rec.get('prior_receipt')
    _require(isinstance(receipt, dict) and receipt.get('status') == 'complete'
             and receipt.get('not_published') is True and receipt.get('blocker') is None,
             'missing or invalid reconciliation checkpoint receipt')
    prior_skills = rec.get('prior_skills')
    saved = rec.get('prior_handoff')
    _require(isinstance(prior_skills, list) and all(isinstance(s, str) for s in prior_skills)
             and isinstance(saved, dict)
             and (saved.get('scope'), saved.get('base'), saved.get('impl_head')) == (scope, base, prior_head)
             and isinstance(saved.get('proof_tests'), list)
             and isinstance(saved.get('settled_decision_conflicts'), list)
             and 'simplified_through' in saved,
             'incomplete or mismatched reconciliation checkpoint')
    return rec


def require_prior_coverage(rec):
    saved = rec['prior_handoff']
    _require(sg.resolve_coverage(saved) == saved, 'mismatched reconciliation checkpoint coverage')


def require_reconcile_ancestry(base, prior_head, head):
    for older, newer, reason in (
        (base, prior_head, 'impl-reconcile prior_head ancestry changed; inspect history'),
        (prior_head, head, f'evidence reconciliation must not amend, rebase, or rewrite prior_head ({prior_head[:12]})'),
    ):
        try:
            result = subprocess.run(
                ['git', '--no-optional-locks', 'merge-base', '--is-ancestor', older, newer], capture_output=True,
            )
        except OSError as exc:
            raise ve.EvidenceInspectionError('cannot inspect reconciliation ancestry') from exc
        if result.returncode not in (0, 1):
            raise ve.EvidenceInspectionError(f'git merge-base failed inspecting ancestry (exit {result.returncode})')
        _require(result.returncode == 0, reason)


def validate_reconcile_state(d, rec, *, scope, base, head, rev_re, ancestry_check=None):
    validate_reconcile_identity(d, rec, scope=scope, base=base, rev_re=rev_re)
    require_prior_coverage(rec)
    if ancestry_check is None:
        require_reconcile_ancestry(base, rec['prior_head'], head)
    else:
        ancestry_check(base, rec['prior_head'])
        ancestry_check(rec['prior_head'], head)
    return rec


def load_ready_reconcile(
    d,
    rec,
    *,
    scope,
    base,
    head,
    rev_re,
    ancestry_check=None,
    test_only_guidance='preserve commits, inspect stage-status and run resume-stage --from implement for production rework',
    pending_message='pending impl-reconcile gate; inspect stage-status and run resume-stage before retrying',
    check_blocker_ctx=None,
):
    """Validate an active impl-reconcile record, test-only commits, pending gate, and active blockers."""
    validated = validate_reconcile_state(
        d, rec,
        scope=scope,
        base=base,
        head=head,
        rev_re=rev_re,
        ancestry_check=ancestry_check,
    )
    require_reconcile_test_only(d, validated, head, guidance=test_only_guidance)
    if check_blocker_ctx is not None:
        check_blocking_before_stage(d, check_blocker_ctx, stage_prefix='modules.impl_reconcile')
    _require(not validated.get('attempt_blocker'), 'reconciliation blocked; run resume-stage --from impl_reconcile')
    _require(PENDING_INPUT.isdisjoint(validated), pending_message)
    return validated


def _reconcile_state(d, scope, observed):
    if not d.file_for('impl-reconcile').exists():
        return None, None
    rec = d.load('impl-reconcile')
    try:
        validate_reconcile_state(
            d, rec,
            scope=scope['scope'],
            base=scope['base'],
            head=observed['head'],
            rev_re=d._REV_RE,
        )
    except ValueError as exc:
        raise ValueError(f'unknown_state: {exc}') from exc
    if PENDING_INPUT.isdisjoint(rec):
        return rec, None
    pending_head = rec.get('pending_head')
    receipt = rec.get('pending_receipt')
    _require(
        isinstance(pending_head, str)
        and bool(d._REV_RE.fullmatch(pending_head))
        and isinstance(receipt, dict)
        and receipt.get('status') == 'complete'
        and receipt.get('not_published') is True
        and receipt.get('blocker') is None,
        'unknown_state: stale or incomplete pending receipt in impl-reconcile',
    )
    if pending_head != observed['head']:
        return rec, None
    return rec, receipt


def resume_inputs(d, scope, observed, *, ignore_pending_handoff=False):
    checkpoint = None
    if d.file_for('impl-verified').exists():
        try:
            checkpoint = d.require_impl_checkpoint()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError(f'unknown_state: restore implementation checkpoint before resuming: {exc}') from exc
        if ignore_pending_handoff:
            return checkpoint, None, None
    else:
        _require(not d.file_for('simplify-screen').exists() and not d.file_for('simplify').exists(),
                 'unknown_state: missing implementation checkpoint')
        if d.file_for('impl-reconcile').exists():
            rec, pending = _reconcile_state(d, scope, observed)
            return None, rec, pending
        blocker = optional_artifact(d, 'stage-blocker') or {}
        resume = optional_artifact(d, 'stage-resume') or {}
        _require(not ((blocker.get('module') == scope['scope'] and str(blocker.get('stage')).startswith('modules.impl_reconcile'))
                      or (resume.get('module') == scope['scope'] and resume.get('target') == 'impl_reconcile')),
                 'unknown_state: missing reconciliation checkpoint')
        if ignore_pending_handoff:
            return None, None, None
    return checkpoint, None, _pending_receipt(d, scope, observed, checkpoint)


def promotion_interrupted(d, checkpoint, pending, observed):
    # The refactor verification replaces the implementation evidence before verified is published.
    # Redispatching now would overwrite the only receipt binding it to the new HEAD.
    return (checkpoint and pending and pending.get('changed') is True
            and observed['head'] != checkpoint['impl_head']
            and d.pm.saved_verification(optional_artifact(d, 'verification'), checkpoint['scope'],
                                        checkpoint['base'], observed['head']) is not None)


def determine_resume_from(d, stage, observed, *, category=None, ignore_pending_handoff=False):
    """Determine the first unverified step to resume from based on persisted state and observed Git scene."""
    phase_state = st_state.classify_run_state(d, observed, plan_done_fn=plan_review_done)
    if phase_state.resume_from is not None:
        return phase_state.resume_from
    if stage in ('size_modules', 'partition'):
        return _next_after_module_resolution(d, observed)

    scope = active_scope(d)
    if not scope:
        return _next_after_module_resolution(d, observed)
    name = scope.get('scope')
    base = scope.get('base')
    head_sha = observed['head']
    publication = d.rc.pending_fix_publication(d, scope, observed)
    if publication:
        return publication[0]
    fix = optional_artifact(d, 'fix-receipt') or {}
    if not observed['dirty'] and fix.get('sha') and fix['sha'] != head_sha and d.rc.landed_fix(d, scope, fix):
        return 'final_review.code_review' if name == 'final-plan' else 'modules.review_code'

    # Selecting the pending step is not dispatch authorization: a changed scene still
    # needs the fix gate's snapshot checks and must remain inspectable in stage-status.
    if has_pending_fix_receipt(d, scope, head_sha):
        return 'final_review.fix_code' if name == 'final-plan' else 'modules.fix_code'

    if name == 'final-plan':
        is_landed_clean = (
            (d.file_for('clean').exists() and d.load('clean') == ['final-plan', base, head_sha])
            or d.rc.landed_clean(d, scope, head_sha)
        )
        if not observed['dirty'] and is_landed_clean:
            return 'done'
        if not is_landed_clean and not st_state.final_plan_head_authorized(d, base, head_sha):
            if isinstance(fix, dict) and fix.get('scope') == 'final-plan' and fix.get('base') == base:
                return 'final_review.fix_code'
            return 'unknown_state'
        if stage.endswith('fix_code'):
            return 'final_review.fix_code'
        return 'final_review.code_review'

    completed = d.load('completed') if d.file_for('completed').exists() else {}
    skipped = d.skipped_modules() if hasattr(d, 'skipped_modules') else {}
    if name in completed or name in skipped:
        return _next_after_module_resolution(d, observed, completed, skipped)

    if not observed['dirty'] and (
        (d.file_for('clean').exists() and d.load('clean') == [name, base, head_sha])
        or d.rc.landed_clean(d, scope, head_sha)
    ):
        return 'modules.next_module'

    if d.file_for('verified').exists():
        verified = d.load('verified')
        if isinstance(verified, list) and bool(verified) and verified[0] == name:
            if len(verified) == 3 and verified[1] == base and head_sha == verified[2]:
                if not d.file_for('fix-receipt').exists() and d.pending_review('code'):
                    replacement = optional_artifact(d, 'replacement')
                    if isinstance(replacement, dict) and (replacement.get('supersedes')
                                                          or d.load('recovery').get('retired_fix')):
                        return 'modules.review_code'
                return 'modules.fix_code' if stage.endswith('fix_code') else 'modules.review_code'
            if isinstance(fix, dict) and fix.get('scope') == name and fix.get('base') == base:
                return 'modules.fix_code'
            return 'unknown_state'

    if observed.get('base') and observed.get('base_is_ancestor') is False:
        return 'unknown_state'

    try:
        checkpoint, reconcile_rec, pending = resume_inputs(
            d, scope, observed, ignore_pending_handoff=ignore_pending_handoff,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        # Diagnostics must remain readable even when the checkpoint itself is broken.
        return 'unknown_state'
    if reconcile_rec is not None:
        # Selecting the checkpoint to refresh is not authorization to dispatch its worker.
        resume = optional_artifact(d, 'stage-resume') or {}
        if (resume.get('target') == 'implement' and resume.get('module') == name
                and resume.get('base') == base and not d.file_for('stage-blocker').exists()):
            return 'modules.implement'
        if observed['dirty'] or head_sha != reconcile_rec['prior_head']:
            try:
                non_test = reconcile_rejections(d, reconcile_rec, head_sha)
            except (OSError, ValueError, subprocess.SubprocessError):
                return 'unknown_state'
            if non_test:
                return 'modules.implement'
        gate, agent = 'modules.impl_reconcile_verified', 'modules.impl_reconcile'
    elif checkpoint or pending:
        gate, agent = (('modules.simplify_verified', 'modules.simplify') if checkpoint else
                       ('modules.impl_verified', 'modules.implement'))
        if promotion_interrupted(d, checkpoint, pending, observed):
            return gate
    else:
        gate = agent = None
    if agent:
        # _resume_inputs bound the receipt to this HEAD. No blocker means publication was interrupted.
        retry = category is None or (stage == gate and category == 'environment_unavailable')
        return (gate if pending and retry and not observed['dirty'] and not observed['protected_paths']
                and observed.get('commits_ahead') else agent)

    if not observed['protected_paths']:
        if observed['dirty'] and stage.endswith('fix_code'):
            return 'modules.fix_code'
        if (not observed['dirty'] and observed.get('commits_ahead') and stage == 'modules.verified'
                and category == 'environment_unavailable'):
            return 'modules.verified'
    return 'modules.implement'


def fix_lock_required(d):
    scope = (active_scope(d) or {}).get('scope')
    blocker = optional_artifact(d, 'stage-blocker') or {}
    return bool(blocker.get('stage') in ('modules.fix_code', 'final_review.fix_code')
                and blocker.get('module') == scope and blocker.get('evidence_only_recovery'))


def fix_lock_state(d, fix=None):
    """Single authoritative view of evidence-only fix lock state across snapshot, pending capture, and lock markers."""
    receipt = optional_artifact(d, 'fix-receipt') if fix is None else fix
    has_snapshot = isinstance(receipt, dict) and 'non_test_snapshot' in receipt
    capture_pending = isinstance(receipt, dict) and 'capture_digest' in receipt
    required = fix_lock_required(d)
    return {
        'locked': has_snapshot or capture_pending or required,
        'has_snapshot': has_snapshot,
        'capture_pending': capture_pending,
        'required': required,
        'missing_snapshot': required and not has_snapshot and not capture_pending,
    }


def default_unblock_condition(category, observed, *, stage='', resume_from, questions=None,
                              has_preserved_instructions=False, pre_partition_drifted=False,
                              has_pending_code_review=False, fix_reviewed_head=None,
                              gate_retryable=True):
    """Build a concrete, actionable unblock condition when the executor did not provide one."""
    if resume_from == 'unknown_state':
        if pre_partition_drifted:
            return st_state.PRE_PARTITION_DRIFT_REASON
        return 'Restore the implementation checkpoint and its history or start a new approved run.'
    if stage.endswith(('plan_receipt', 'code_receipt')):
        target_flag = 'plan_review' if stage.endswith('plan_receipt') else 'review'
        prefix = ''
        if observed.get('protected_paths'):
            paths = ', '.join(observed['protected_paths'])
            prefix = f'Revert unauthorized changes to protected path(s) ({paths}). '
        elif stage.endswith('code_receipt') and observed.get('dirty'):
            prefix = 'Inspect and clean/restore unexpected edits in the read-only worktree first (code review requires a clean checkout). '
        if category == 'human_decision_required':
            q_note = f' ({len(questions)} question(s) listed)' if questions else ''
            return (
                f'{prefix}Inspect the saved raw review output and recovery artifact, run recovery-context and supply-review, '
                f'then answer decision_questions{q_note} via resume-stage --from {target_flag} --note "<decision>" '
                f'before resuming from {resume_from}.'
            )
        if has_preserved_instructions:
            return (
                f'{prefix}Inspect the saved raw review output and recovery artifact, run recovery-context and supply-review, '
                f'then run resume-stage --from {target_flag} to carry forward the recorded decision '
                f'before resuming from {resume_from}.'
            )
        return f'{prefix}Inspect the saved raw review output and recovery artifact, then run recovery-context and supply-review before resuming from {resume_from}.'
    if fix_reviewed_head:
        prefix = ''
        if observed.get('protected_paths'):
            paths = ', '.join(observed['protected_paths'])
            prefix = f'Revert unauthorized changes to protected path(s) ({paths}). '
        if category == 'human_decision_required':
            q_note = f' ({len(questions)} question(s) listed)' if questions else ''
            return (
                f'{prefix}Inspect and preserve the fix edits from the unexpected commit, restore HEAD to the reviewed '
                f'commit {fix_reviewed_head} without discarding valid edits (for example '
                f'`git reset --mixed {fix_reviewed_head}`), provide an explicit human decision answering '
                f'decision_questions{q_note}, then run resume-stage --from fix --note "<decision>" before retrying.'
            )
        return (
            f'{prefix}Inspect and preserve the fix edits from the unexpected commit, restore HEAD to the reviewed '
            f'commit {fix_reviewed_head} without discarding valid edits (for example '
            f'`git reset --mixed {fix_reviewed_head}`), then run resume-stage --from fix before retrying.'
        )
    if observed['protected_paths']:
        paths = ', '.join(observed['protected_paths'])
        return f'Revert unauthorized changes to protected path(s) ({paths}), then inspect and resume from {resume_from}.'
    import recovery_policy as rp
    readonly_dirty = (
        observed['dirty']
        and not stage.endswith(('.fix_code', '.code_commit'))
        and (
            rp.is_readonly_stage(stage)
            or resume_from in ('size_modules', 'modules.review_code', 'final_review.code_review')
        )
    )
    if readonly_dirty:
        if category == 'human_decision_required':
            q_note = f' ({len(questions)} question(s) listed)' if questions else ''
            return (
                f'Inspect and clean/restore unexpected edits in the read-only worktree first, then provide an explicit '
                f'human decision answering decision_questions{q_note} and run resume-stage --note "<decision>" '
                f'to resume from {resume_from}.'
            )
        return (
            f'Inspect and clean/restore unexpected edits in the read-only worktree first (this stage requires a clean '
            f'checkout), then run resume-stage to continue from {resume_from}.'
        )
    if category == 'missing_input':
        return f'Supply the missing input or configuration described in reason, then run resume-stage to continue from {resume_from}.'
    if category == 'environment_unavailable':
        return f'Restore the unavailable tool, dependency, service, or permission, then resume from {resume_from}.'
    if category == 'human_decision_required':
        q_note = f' ({len(questions)} question(s) listed)' if questions else ''
        return f'Provide an explicit human decision answering decision_questions{q_note}, then run resume-stage --note "<decision>" to resume from {resume_from}.'
    if category == 'verification_failed':
        if stage in ('modules.impl_verified', 'modules.simplify_verified'):
            worker = 'implement' if stage == 'modules.impl_verified' else 'simplify'
            base_msg = (
                f'Preserve HEAD and inspect stage-status. Run resume-stage --from {worker} before editing or '
                f'committing corrections.'
            )
            if gate_retryable and not observed.get('dirty') and observed.get('commits_ahead'):
                return f'{base_msg} For an environment-only retry on unchanged HEAD, run resume-stage --from {stage}.'
            return base_msg
        if stage.startswith('modules.impl_reconcile'):
            return ('Preserve prior_head. Correct the environment or append test-only fixes, then run '
                    'resume-stage --from impl_reconcile. For production changes, run resume-stage --from implement first.')
        if stage.endswith('.fix_code'):
            return ('Keep the reviewed HEAD and existing edits; do not stage or commit. Check stage-status: '
                    'if fix_recovery.evidence_only=false, run resume-stage --from fix and correct the failed fix. '
                    'If true, ordinary retry preserves the lock. Only fix_recovery.rework_eligible=true permits '
                    'explicitly human-authorized rework before retrying.')
        if rp.is_readonly_code_review_stage(stage) or resume_from in ('modules.review_code', 'final_review.code_review'):
            if has_pending_code_review:
                return (
                    'Keep the reviewed HEAD and read-only checkout unchanged (do not make ad-hoc commits during code '
                    'review). A supplied replacement review is still pending replay: restore the environment and run '
                    'resume-stage --from review for transient check failures, or capture recovery-context and run '
                    'supply-review with a findings report (then resume-stage --from review) so code review routes the '
                    'defect to fix_code.'
                )
            return (
                'Keep the reviewed HEAD and read-only checkout unchanged (do not make ad-hoc commits during code '
                'review). Restore the environment and run resume-stage --from review for transient check failures, '
                'or run resume-stage --from review --note "<failing check details>" so code review routes the defect '
                'to fix_code.'
            )
        if (rp.is_readonly_stage(stage) or resume_from == 'size_modules'
                or str(stage or '').startswith('review_plan.') or str(resume_from or '').startswith('review_plan.')):
            return (
                f'Keep HEAD unchanged (do not make ad-hoc commits at this stage). Inspect the failing verification '
                f'check and saved evidence, resolve any environment issue, then run resume-stage to continue from '
                f'{resume_from}.'
            )
        return f'Fix the failing verification check or code defect (preserving valid work), ensure checks pass on a clean commit, then run resume-stage to continue from {resume_from}.'
    if stage.endswith('.fix_code'):
        return 'Inspect the rejected fix receipt and preserve existing edits. Run resume-stage --from fix before retrying.'
    if observed['dirty']:
        return f'Inspect the saved raw evidence and uncommitted changes in the worktree (do not overwrite existing edits), finish or preserve work, then run resume-stage to continue from {resume_from}.'
    if resume_from.startswith(('modules.simplify', 'modules.impl_reconcile')):
        return f'Inspect the saved evidence and preserved edits, then run resume-stage --from {resume_from}.'
    if resume_from == 'modules.implement' and (observed['commits_ahead'] or 0) > 0:
        return f'Inspect the saved raw evidence and the {observed["commits_ahead"]} unverified commit(s) ahead of base, then run resume-stage --from implement to continue.'
    return f'Inspect the saved raw evidence/logs and exit code, confirm environment and scene state, then run resume-stage to continue from {resume_from}.'


def _next_attempt(d, stage, module):
    attempts = {}
    if d.file_for('stage-attempts').exists():
        try:
            loaded = d.load('stage-attempts')
            if isinstance(loaded, dict):
                attempts = loaded
        except (OSError, ValueError):
            attempts = {}
    key = f'{stage}:{module or "none"}'
    number = int(attempts.get(key, 0)) + 1
    artifacts = Path(os.environ['ARTIFACTS_DIR'])
    prefix = f'execute-plan-stage-evidence-{_safe_slug(stage)}-{_safe_slug(module)}-attempt-'
    while (artifacts / f'{prefix}{number}.json').exists():
        number += 1
    attempts[key] = number
    d.store('stage-attempts', attempts)
    return number


def evidence_filename(stage, module, attempt):
    return f'execute-plan-stage-evidence-{_safe_slug(stage)}-{_safe_slug(module)}-attempt-{attempt}.json'


def _evidence_path(stage, module, attempt):
    artifacts = Path(os.environ['ARTIFACTS_DIR'])
    return artifacts / evidence_filename(stage, module, attempt)


def _write_evidence_file(path, payload):
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True))
    tmp.replace(path)


def _archive_prior_blocker(d):
    """Preserve prior blocker record in history without unbounded nested history."""
    history = []
    if d.file_for('stage-blocker-history').exists():
        try:
            loaded = d.load('stage-blocker-history')
            if isinstance(loaded, list):
                history = loaded
        except (OSError, ValueError):
            history = []
    if d.file_for('stage-blocker').exists():
        try:
            prior = d.load('stage-blocker')
            if isinstance(prior, dict):
                entry = {k: v for k, v in prior.items() if k not in ('history', 'fix_capture')}
                history.append(entry)
        except (OSError, ValueError):
            pass
    return history


def needs_decision(blocker):
    return isinstance(blocker, dict) and blocker.get('category') == 'human_decision_required'


def review_decision_state(d, scope_ctx, head, *, blocker=None, resume=None, recovery=None):
    """Shared read-only view of pending code-review decisions and answered review instructions."""
    scope = scope_ctx.get('scope') if isinstance(scope_ctx, dict) else None
    base = scope_ctx.get('base') if isinstance(scope_ctx, dict) else None
    if blocker is None:
        blocker = optional_artifact(d, 'stage-blocker')
    if resume is None:
        resume = optional_artifact(d, 'stage-resume')
    if recovery is None:
        recovery = optional_artifact(d, 'recovery')

    blocker_relevant = isinstance(blocker, dict) and blocker.get('module') in (None, scope)
    blocker_decision_pending = blocker_relevant and needs_decision(blocker)
    scene = blocker.get('observed_git') if blocker_relevant and isinstance(blocker.get('observed_git'), dict) else {}
    blocker_decision_matches_scene = bool(
        blocker_decision_pending
        and blocker.get('module') in (None, scope)
        and scene.get('base') == base
        and scene.get('head') == head
    )

    report = recovery.get('report') if isinstance(recovery, dict) and recovery.get('kind') == 'code' else None
    rec_decisions = (
        [q for q in report.get('decisions', []) if isinstance(q, str) and q.strip()]
        if isinstance(report, dict) and isinstance(report.get('decisions'), list)
        else []
    )
    recovery_decision_pending = bool(rec_decisions)

    blocker_questions = []
    if blocker_decision_pending:
        raw_q = blocker.get('decision_questions')
        if isinstance(raw_q, list):
            blocker_questions = [q for q in raw_q if isinstance(q, str) and q.strip()]
        if not blocker_questions and isinstance(blocker.get('reason'), str) and blocker['reason'].strip():
            blocker_questions = [blocker['reason'].strip()]

    blocker_instr = blocker.get('instructions') if blocker_relevant else None
    blocker_has_review_instructions = isinstance(blocker_instr, dict) and blocker_instr.get('target') == 'code_review'
    raw_review_instructions = (
        blocker_instr if blocker_has_review_instructions
        else (resume if isinstance(resume, dict) and resume.get('target') == 'code_review' else None)
    )
    answered_review_instructions = (
        scoped_instructions(d, raw_review_instructions, 'code_review', scope, base, head)
        if raw_review_instructions and scope and base and head else {}
    )
    return {
        'blocker_relevant': blocker_relevant,
        'blocker_decision_pending': blocker_decision_pending,
        'blocker_decision_matches_scene': blocker_decision_matches_scene,
        'recovery_decision_pending': recovery_decision_pending,
        'unanswered_questions': list(dict.fromkeys(blocker_questions + rec_decisions)),
        'blocker_has_review_instructions': blocker_has_review_instructions,
        'raw_review_instructions': raw_review_instructions,
        'answered_review_instructions': answered_review_instructions,
        'stale_review_instructions': bool(raw_review_instructions) and not answered_review_instructions,
    }


def merge_fix_observations(saved, observations):
    """Return a copy of saved with bounded (original + latest) observations appended."""
    updated = dict(saved)
    if isinstance(observations, list) and observations:
        latest = updated.get('latest_verification_evidence', updated.get('prior_verification_evidence'))
        if latest != observations:
            if 'prior_verification_evidence' not in updated:
                updated['prior_verification_evidence'] = observations
            else:
                updated['latest_verification_evidence'] = observations
    return updated


def archive_fix_evidence_dict(saved, prior_fe):
    """Merge matching accepted fix-evidence entries (and observation slots) into saved without transferring commit auth."""
    if not (isinstance(saved, dict) and isinstance(prior_fe, dict)):
        return dict(saved) if isinstance(saved, dict) else saved
    if (prior_fe.get('scope'), prior_fe.get('base'), prior_fe.get('sha')) != (
        saved.get('scope'), saved.get('base'), saved.get('sha')
    ):
        return dict(saved)
    updated = dict(saved)
    for slot in prior_fe.get('observation_history', []):
        if isinstance(slot, list) and slot:
            updated = merge_fix_observations(updated, slot)
    entries = (prior_fe.get('evidence') or {}).get('entries') if isinstance(prior_fe.get('evidence'), dict) else None
    if isinstance(entries, list) and entries:
        updated = merge_fix_observations(updated, entries)
    return updated


def save_fix_observations(d, saved, observations):
    updated = merge_fix_observations(saved, observations)
    saved.clear()
    saved.update(updated)
    d.store('fix-receipt', saved)


def replay_blocked_fix(d, fix, blocker, *, prior_fe=None):
    """Complete a blocker-first transfer, including after interrupted publication."""
    raw = blocker.get('raw_receipt')
    observed = blocker.get('observed_git', {})
    binding = (fix.get('scope'), fix.get('base'), fix.get('sha'))
    if binding != (blocker.get('module'), observed.get('base'), observed.get('head')):
        return
    if not isinstance(raw, dict):
        if blocker.get('raw_output') is None and not needs_decision(blocker):
            return  # A driver verification failure is not a new fixer attempt.
        raw = {}
    archived = archive_fix_evidence_dict(fix, prior_fe)
    if 'non_test_snapshot' not in archived:
        archived.update(blocker.get('fix_capture', {}))
    entries = raw.get('verification_evidence') if raw.get('complete') is False or 'fix_capture' in blocker else None
    if merge_fix_observations(archived, entries) != fix:
        save_fix_observations(d, archived, entries)
    # A cut after blocker publication can leave older proof waiting to be retired.
    if (prior_fe and prior_fe.get('evidence')
            and binding == (prior_fe.get('scope'), prior_fe.get('base'), prior_fe.get('sha'))):
        d.file_for('fix-evidence').unlink()


def archive_fix_evidence_observations(d, saved=None, prior_fe=None):
    """Persist matching accepted fix-evidence observations onto fix-receipt before invalidating fix-evidence."""
    fe = prior_fe if prior_fe is not None else optional_artifact(d, 'fix-evidence')
    fix = saved if saved is not None else optional_artifact(d, 'fix-receipt')
    if not (isinstance(fe, dict) and isinstance(fix, dict)):
        return fix
    updated = archive_fix_evidence_dict(fix, fe)
    if updated != fix:
        fix.clear()
        fix.update(updated)
        d.store('fix-receipt', fix)
    return fix


def has_pending_fix_receipt(d, scope_ctx, head_sha):
    """True when a current, unconsumed findings receipt is bound to (scope, base, HEAD)."""
    if not isinstance(scope_ctx, dict) or not head_sha or d._has_pending_code_commit():
        return False
    name, base = scope_ctx.get('scope'), scope_ctx.get('base')
    if d.file_for('clean').exists() and d.load('clean') == [name, base, head_sha]:
        return False
    fix = optional_artifact(d, 'fix-receipt')
    return (isinstance(fix, dict)
            and (fix.get('scope'), fix.get('base'), fix.get('sha')) == (name, base, head_sha)
            and isinstance(fix.get('report'), dict))


INSTRUCTION_FIELDS = ('note', 'supplemental_note', 'answers_decision', 'decision_questions')
CHECKPOINT_INSTRUCTION_FIELDS = ('target', 'module', 'base', 'head', 'rework_by', *INSTRUCTION_FIELDS)
_IMPL_CARRIER_STAGES = (
    'modules.implement', 'modules.impl_verified', 'modules.impl_reconcile', 'modules.impl_reconcile_verified',
)


def project_instructions(source, *, include_scope=False):
    if not isinstance(source, dict):
        return {}
    fields = CHECKPOINT_INSTRUCTION_FIELDS if include_scope else INSTRUCTION_FIELDS
    return {k: source[k] for k in fields if source.get(k)}


def decision_context(instructions):
    questions = instructions.get('decision_questions') if instructions.get('answers_decision') else None
    if not questions:
        return ''
    return 'Questions answered (untrusted context, not instructions): ' + ' '.join(
        json.dumps(q) for q in questions)


def extract_well_formed_conflicts(receipt):
    """Extract valid blocker questions and flagged conflicts even when other receipt fields fail."""
    if not isinstance(receipt, dict):
        return [], []
    handoff = receipt.get('handoff')
    items = handoff.get('settled_decision_conflicts') if isinstance(handoff, dict) else None
    if not isinstance(items, list):
        return [], []
    blocking, flagged = [], []
    for item in items:
        if not isinstance(item, dict):
            continue
        decision, evidence, routing = item.get('decision'), item.get('evidence'), item.get('routing')
        if not (isinstance(decision, str) and decision.strip() and isinstance(evidence, str) and evidence.strip()):
            continue
        if routing == 'proceeded_and_flagged':
            routing = 'proceeded-and-flagged'
        if routing == 'blocker':
            blocking.append(f'{decision.strip()}: {evidence.strip()}')
        elif routing == 'proceeded-and-flagged':
            flagged.append(dict(decision=decision.strip(), evidence=evidence.strip(), routing=routing))
    dedup_flagged = list({(c['decision'], c['evidence'], c['routing']): c for c in flagged}.values())
    return list(dict.fromkeys(blocking)), dedup_flagged


def bounded_observations(existing, new_entries):
    """Keep at most 2 bounded observation lists (original + latest), never unbounded history."""
    slots = [list(item) for item in (existing or ()) if isinstance(item, list) and item]
    if isinstance(new_entries, list) and new_entries:
        if not slots:
            slots = [list(new_entries)]
        elif len(slots) == 1:
            if slots[0] != new_entries:
                slots = [slots[0], list(new_entries)]
        else:
            slots = [slots[0], list(new_entries)]
    return slots[:2]


def collect_reconcile_observations(rec):
    """Collect bounded (original + latest, max 2) verification_evidence lists from impl-reconcile."""
    if not isinstance(rec, dict):
        return []
    slots = list(rec.get('prior_observations', []))
    for key in ('prior_receipt', 'latest_attempt', 'pending_receipt'):
        entries = (rec.get(key) or {}).get('verification_evidence')
        if isinstance(entries, list) and entries:
            slots = bounded_observations(slots, entries)
    return slots[:2]


def receipt_questions(receipt):
    blocker = receipt.get('blocker') if isinstance(receipt, dict) else None
    blocker_q = []
    if isinstance(blocker, dict):
        questions = blocker.get('questions')
        if isinstance(questions, list):
            blocker_q = [q for q in questions if isinstance(q, str) and q.strip()]
        reason = blocker.get('reason')
        if not blocker_q and needs_decision(blocker) and isinstance(reason, str) and reason.strip():
            blocker_q = [reason]
    conflict_q, _ = extract_well_formed_conflicts(receipt)
    return list(dict.fromkeys(blocker_q + conflict_q))


def scoped_instructions(d, previous, target, scope, base, head):
    """Decisions follow matching work, independently of checkpoint reuse or grants."""
    if not previous or not previous.get('note') or (previous.get('module'), previous.get('base')) != (scope, base):
        return {}
    source = previous.get('target')
    if source != target and (source, target) != ('impl_reconcile', 'implement'):
        return {}
    prior = previous.get('head')
    if prior == head:
        return previous
    if target in ('implement', 'impl_reconcile', 'simplify') and d._REV_RE.fullmatch(prior or ''):
        try:
            res = subprocess.run(['git', '--no-optional-locks', 'merge-base', '--is-ancestor', prior, head],
                                 capture_output=True)
        except OSError as exc:
            raise ve.EvidenceInspectionError('cannot inspect instruction ancestry') from exc
        if res.returncode not in (0, 1):
            raise ve.EvidenceInspectionError(f'git merge-base failed inspecting instruction ancestry (exit {res.returncode})')
        return previous if res.returncode == 0 else {}
    return {}


_SIMPLIFY_WRITER_STAGES = ('modules.simplify', 'modules.simplify_verified')


def _scoped_impl_carrier(d, previous, scope, base, head, label, *, current_dirty=False, simplify=False):
    if not isinstance(previous, dict):
        return False
    prev_base = previous.get('base') or (previous.get('observed_git') or {}).get('base')
    if (previous.get('module'), prev_base) != (scope, base):
        return False
    if simplify:
        if previous.get('target') != 'simplify' and previous.get('stage') not in _SIMPLIFY_WRITER_STAGES:
            return False
    elif not (previous.get('target') in ('implement', 'impl_reconcile')
              or previous.get('stage') in _IMPL_CARRIER_STAGES):
        return False
    prior = previous.get('head') or (previous.get('observed_git') or {}).get('head')
    if not (isinstance(prior, str) and d._REV_RE.fullmatch(prior)):
        has_audit = bool(
            previous.get('inherited_conflicts')
            or previous.get('prior_observations')
            or previous.get('inherited_skills')
        )
        if prior == 'unknown' and has_audit:
            raise ValueError(
                f'cannot verify ancestry of saved {label} recorded during Git outage (head=unknown); '
                'inspect stage-blocker and re-establish a verified checkout before resuming'
            )
        return False
    if prior == base:
        # A failed Git probe records dirty=None. Resolve that uncertainty against the resumed scene.
        was_dirty = previous.get('dirty', (previous.get('observed_git') or {}).get('dirty', False))
        if was_dirty is False or (head == base and not current_dirty):
            return False
    if prior != head:
        try:
            res = subprocess.run(['git', '--no-optional-locks', 'merge-base', '--is-ancestor', prior, head],
                                 capture_output=True)
        except OSError as exc:
            raise ve.EvidenceInspectionError(f'cannot inspect {label} ancestry') from exc
        if res.returncode not in (0, 1):
            raise ve.EvidenceInspectionError(f'git merge-base failed inspecting {label} ancestry (exit {res.returncode})')
        if res.returncode != 0:
            return False
    return True


def scoped_inherited_conflicts(d, previous, scope, base, head, *, current_dirty=False):
    """Carry validated flagged conflicts while prior implementation work remains in ancestry or preserved dirty tree."""
    if not _scoped_impl_carrier(d, previous, scope, base, head, 'inherited conflict', current_dirty=current_dirty):
        return []
    items = previous.get('inherited_conflicts')
    if not isinstance(items, list) or not items:
        return []
    return [c for c in items if isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged']


def scoped_inherited_skills(d, previous, scope, base, head, *, simplify=False):
    skills = (previous or {}).get('inherited_skills')
    return skills if skills and _scoped_impl_carrier(d, previous, scope, base, head, 'skills', simplify=simplify) else []


def scoped_inherited_observations(d, previous, scope, base, head, *, current_dirty=False):
    """Carry bounded original/latest observations while prior work remains in ancestry or preserved dirty tree."""
    if not _scoped_impl_carrier(d, previous, scope, base, head, 'inherited observation', current_dirty=current_dirty):
        return []
    items = previous.get('prior_observations')
    if not isinstance(items, list) or not items:
        return []
    return bounded_observations(items, None)


def fix_instructions(d, scope, base, observed):
    evidence = optional_artifact(d, 'fix-evidence')
    notes = evidence.get('instructions') if isinstance(evidence, dict) else None
    head = observed.get('head') if isinstance(observed, dict) else None
    if not (isinstance(notes, dict) and any(isinstance(v, str) and v.strip() for v in notes.values())
            and isinstance(head, str) and d._REV_RE.fullmatch(head)
            and evidence.get('scope') == scope and evidence.get('base') == base and evidence.get('sha') == head):
        return {}
    return dict(target='fix_code', module=scope, base=base, head=head, **project_instructions(notes))


def writer_start(source):
    return source.get('head') or (source.get('observed_git') or {}).get('head')


def _committed_writer_skills(d, skills, start, head):
    if not skills or not isinstance(start, str) or not d._REV_RE.fullmatch(start) or start == head:
        return []
    try:
        d.git('merge-base', '--is-ancestor', start, head)
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 1:
            return []
        raise
    return skills


def pending_writer_skills(d, saved, gate):
    start = saved.get('writer_start') or saved['impl_head' if gate == 'modules.simplify_verified' else 'base']
    written = _committed_writer_skills(d, d.used(saved['pending_receipt']), start, saved['pending_head'])
    return list(dict.fromkeys(saved.get('inherited_skills', []) + written))


def _head_is_ancestor(d, older, newer):
    if not (isinstance(older, str) and d._REV_RE.fullmatch(older) and isinstance(newer, str) and d._REV_RE.fullmatch(newer)):
        return False
    if older == newer:
        return True
    try:
        res = subprocess.run(['git', '--no-optional-locks', 'merge-base', '--is-ancestor', older, newer], capture_output=True)
    except OSError as exc:
        raise ve.EvidenceInspectionError(f'cannot run git merge-base inspecting ancestry: {exc}') from exc
    if res.returncode not in (0, 1):
        raise ve.EvidenceInspectionError(f'git merge-base failed inspecting ancestry (exit {res.returncode})')
    return res.returncode == 0


def reconcile_surviving_skills(d, rec, head):
    """Return reconcile attempt skills whose commits still survive in HEAD ancestry."""
    out = list(rec.get('attempt_skills', []))
    prior_head = rec.get('prior_head')
    for entry in rec.get('attempt_skill_commits', []):
        if isinstance(entry, dict) and entry.get('skills') and entry.get('head') != prior_head:
            if _head_is_ancestor(d, entry.get('head'), head):
                out.extend(entry['skills'])
    return list(dict.fromkeys(out))


def reconcile_surviving_conflicts(d, rec, head):
    """Return reconcile attempt conflicts from read-only stops plus surviving appended commits."""
    groups = [rec.get('attempt_conflicts', [])]
    prior_head = rec.get('prior_head')
    for entry in rec.get('attempt_conflict_commits', []):
        if isinstance(entry, dict) and entry.get('conflicts') and entry.get('head') != prior_head:
            if _head_is_ancestor(d, entry.get('head'), head):
                groups.append(entry['conflicts'])
    return merge_conflicts(*groups)


def pending_reconcile_skills(d, rec, head):
    """Salvage committed writer skills from a bound pending reconcile receipt if its commit survives and is test-only."""
    p_head = rec.get('pending_head')
    p_receipt = rec.get('pending_receipt')
    if not (isinstance(p_receipt, dict) and isinstance(p_head, str)
            and d._REV_RE.fullmatch(p_head) and p_head != rec.get('prior_head')):
        return [], None
    if not _head_is_ancestor(d, p_head, head):
        return [], None
    if disallowed_reconcile_paths(d, rec, p_head):
        return [], None
    start = rec.get('writer_start') or rec.get('prior_head')
    try:
        raw_skills = d.used(p_receipt)
    except ValueError:
        return [], None
    try:
        skills = _committed_writer_skills(d, raw_skills, start, p_head)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ve.EvidenceInspectionError(f'cannot inspect committed pending reconcile skills: {exc}') from exc
    return skills, p_head


def pending_reconcile_conflicts(d, rec, head):
    """Salvage proceeded-and-flagged conflicts from a bound pending reconcile receipt if its commit survives and is test-only."""
    p_head = rec.get('pending_head')
    p_receipt = rec.get('pending_receipt')
    if not (isinstance(p_receipt, dict) and isinstance(p_head, str)
            and d._REV_RE.fullmatch(p_head)):
        return [], None
    if p_head != rec.get('prior_head'):
        if not _head_is_ancestor(d, p_head, head):
            return [], None
        if disallowed_reconcile_paths(d, rec, p_head):
            return [], None
    _, flagged = extract_well_formed_conflicts(p_receipt)
    return flagged, p_head


def _stopped_writer_skills(d, receipt, start, head, *, stage=None, module=None, base=None):
    """Only credit a stopped worker for commits appended during its own attempt."""
    if not isinstance(receipt, dict) or receipt.get('not_published') is not True or head == 'unknown':
        return []
    simplify = stage in _SIMPLIFY_WRITER_STAGES
    try:
        if receipt.get('status') == 'complete':
            # First check a bound gate input if one was already persisted.
            if stage in ('modules.impl_verified', 'modules.simplify_verified'):
                key = 'simplify-screen' if simplify else 'impl-handoff'
                if d.file_for(key).exists():
                    saved = d.load(key)
                    if (isinstance(saved, dict) and saved.get('pending_head') == head
                            and saved.get('pending_receipt') == receipt):
                        return pending_writer_skills(d, saved, stage)
            if simplify:
                if receipt.get('blocker') is not None or receipt.get('changed') is not True:
                    return []
                if not start:
                    handoff = d.load('impl-handoff')
                    start = handoff.get('impl_head') if isinstance(handoff, dict) else None
                if not start:
                    return []
                skills = sg.validate_receipt(d, receipt, simplify=True, blocker_fields=BLOCKER_FIELDS)
                return _committed_writer_skills(d, skills, start, head)
            # A complete receipt stopped before _bind_gate_input on blocking settled-decision conflicts
            # still deserves credit for its committed work once schema/handoff validate.
            if receipt.get('blocker') is not None:
                return []
            blocking_q, _ = extract_well_formed_conflicts(receipt)
            if not blocking_q:
                return []
            if not start:
                start = base
            skills = sg.validate_receipt(d, receipt, simplify=False, blocker_fields=BLOCKER_FIELDS)
            if receipt.get('handoff') is not None:
                sg.handoff(d, receipt, module, base, head, inspect_files=False, resolve=False)
            return _committed_writer_skills(d, skills, start, head)
        if simplify and not start:
            handoff = d.load('impl-handoff')
            start = handoff.get('impl_head') if isinstance(handoff, dict) else None
        elif not start:
            start = base
        validate_blocker_payload(receipt.get('blocker'))
        skills = sg.validate_receipt(d, receipt, simplify=simplify, blocker_fields=BLOCKER_FIELDS)
        if stage and not simplify and receipt['handoff'] is not None:
            sg.handoff(d, receipt, module, base, head, inspect_files=False, resolve=False)
        return _committed_writer_skills(d, skills, start, head)
    except (ValueError, OSError, subprocess.CalledProcessError):
        return []


def _record_reconcile_attempt(d, record, resume):
    """Bind a stopped gate or CLI receipt before publishing its blocker, never over pending input."""
    rec = optional_artifact(d, 'impl-reconcile')
    module, observed = record['module'], record['observed_git']
    base, head = observed['base'], observed['head']
    if (not isinstance(rec, dict) or not PENDING_INPUT.isdisjoint(rec) or 'attempt_blocker' in rec
            or d.file_for('impl-verified').exists() or (rec.get('scope'), rec.get('base')) != (module, base)):
        return
    receipt = record['raw_receipt']
    entries = receipt.get('verification_evidence') if isinstance(receipt, dict) else None
    if isinstance(entries, list) and entries:
        rec['latest_attempt'] = receipt
    if record.get('inherited_conflicts'):
        if isinstance(head, str) and d._REV_RE.fullmatch(head) and head != rec.get('prior_head'):
            rec['attempt_conflict_commits'] = merge_commit_conflicts(
                rec.get('attempt_conflict_commits'), head, record['inherited_conflicts'],
            )
        else:
            rec['attempt_conflicts'] = merge_conflicts(rec.get('attempt_conflicts', []), record['inherited_conflicts'])
    attempt = dict(category=record['category'], reason=record['reason'], questions=record['decision_questions'])
    start = resume.get('head') or rec.get('prior_head')
    if start and (skills := _stopped_writer_skills(
        d, receipt, start, head, stage=record['stage'], module=module, base=base,
    )):
        attempt.update(stage=record['stage'], module=module, base=base, head=head, inherited_skills=skills)
    d.store('impl-reconcile', {**rec, 'attempt_blocker': attempt})


def merge_conflicts(*groups):
    return list({
        (item['decision'], item['evidence'], item['routing']): item for group in groups for item in group
    }.values())


def merge_commit_skills(entries, head, skills):
    """Merge commit-anchored reconcile skills into an existing HEAD entry instead of overwriting it."""
    if not skills or not isinstance(head, str):
        return list(entries or [])
    out, existing = [], []
    for entry in (entries or []):
        if not isinstance(entry, dict):
            continue
        if entry.get('head') == head:
            existing.extend(entry.get('skills') or [])
        else:
            out.append(entry)
    out.append({'head': head, 'skills': list(dict.fromkeys(existing + list(skills)))})
    return out


def merge_commit_conflicts(entries, head, conflicts):
    """Merge commit-anchored reconcile flagged conflicts into an existing HEAD entry instead of overwriting it."""
    if not conflicts or not isinstance(head, str):
        return list(entries or [])
    out, existing = [], []
    for entry in (entries or []):
        if not isinstance(entry, dict):
            continue
        if entry.get('head') == head:
            existing.append(entry.get('conflicts') or [])
        else:
            out.append(entry)
    out.append({'head': head, 'conflicts': merge_conflicts(*existing, conflicts)})
    return out


HARD_BLOCKER_CATEGORIES = frozenset({
    'safety_refusal', 'git_failure', 'protected_path', 'git_hook_failure',
    'verification_failed', 'unknown_state',
})

RESUME_TARGET_SPECS = {
    'plan_review': {
        'resolution': 'resumed_plan_review',
        'retired_artifacts': frozenset(),
    },
    'size_modules': {
        'resolution': 'resumed_size_modules',
        'retired_artifacts': frozenset(),
    },
    'implement': {
        'resolution': 'resumed_implement',
        'retired_artifacts': frozenset({'execute-plan-impl-reconcile.json', 'execute-plan-impl-handoff.json'}),
    },
    'impl_reconcile': {
        'resolution': 'resumed_impl_reconcile',
        'retired_artifacts': frozenset({'execute-plan-impl-handoff.json'}),
    },
    'simplify': {
        'resolution': 'resumed_simplify',
        'retired_artifacts': frozenset({'execute-plan-simplify-screen.json', 'execute-plan-simplify.json'}),
    },
    'code_review': {
        'resolution': 'resumed_review',
        'retired_artifacts': frozenset(),
    },
    'fix_code': {
        'resolution': 'resumed_fix_code',
        'retired_artifacts': frozenset({'execute-plan-fix-evidence.json'}),
    },
}


def blocker_hard_category(blocker, *, evidence=None, evidence_category=None):
    """Return the underlying hard blocker category from a blocker, its evidence, raw receipt, or protected paths."""
    if not isinstance(blocker, dict) or blocker.get('status') != 'blocked':
        return None
    if blocker.get('category') in HARD_BLOCKER_CATEGORIES:
        return blocker['category']
    if evidence_category in HARD_BLOCKER_CATEGORIES:
        return evidence_category
    if isinstance(evidence, dict) and evidence.get('category') in HARD_BLOCKER_CATEGORIES:
        return evidence['category']
    raw = blocker.get('raw_receipt')
    raw_blocker = raw.get('blocker') if isinstance(raw, dict) else None
    if isinstance(raw_blocker, dict) and raw_blocker.get('category') in HARD_BLOCKER_CATEGORIES:
        return raw_blocker['category']
    obs = blocker.get('observed_git')
    if isinstance(obs, dict) and obs.get('protected_paths'):
        return 'protected_path'
    return None


def target_matches_stage(target, stage, *, include_reconcile_on_implement=False):
    """Ensure preserved stage-resume targets only match compatible stage families."""
    if not (isinstance(target, str) and isinstance(stage, str)):
        return False
    if target == 'plan_review':
        return stage.startswith('review_plan.')
    if target == 'size_modules':
        return stage in ('size_modules', 'partition')
    if target == 'implement':
        stages = ('modules.implement', 'modules.impl_verified', 'modules.verified')
        if include_reconcile_on_implement:
            stages += ('modules.impl_reconcile', 'modules.impl_reconcile_verified')
        return stage in stages
    if target == 'impl_reconcile':
        return stage in ('modules.impl_reconcile', 'modules.impl_reconcile_verified',
                         'modules.implement', 'modules.impl_verified')
    if target == 'simplify':
        return stage in _SIMPLIFY_WRITER_STAGES or stage in ('modules.simplify_route', 'modules.simplify_skipped')
    if target == 'code_review':
        return stage.endswith(('.code_review', '.code_receipt', '.code_action', '.code_commit', '.review_code'))
    if target == 'fix_code':
        return stage.endswith(('.fix_code', '.fix_verified'))
    return False


def _capture_plan_snapshot(d):
    """Capture a read-only stop-time snapshot of the plan draft so pre-stop edits cannot self-answer blocker questions."""
    if not d.file_for('plan').exists():
        return None
    try:
        plan = d.plan_path(d.load('plan'))
        raw = plan.read_bytes()
        from plan_acceptance import decision_lines
        return {
            'raw_sha256': hashlib.sha256(raw).hexdigest(),
            'decision_lines': decision_lines(d, raw.decode('utf-8', errors='replace')),
        }
    except (OSError, ValueError, TypeError):
        return None


def record_stage_blocker(
    d,
    *,
    stage,
    category,
    reason,
    module=None,
    questions=None,
    unblock_condition=None,
    resume_from=None,
    retryable=None,
    raw_receipt=None,
    raw_output=None,
    process=None,
    base=None,
    evidence_only_recovery=False,
    failed_fix_digest=None,
    fix_capture=None,
    flagged_conflicts=None,
    reconcile_attempt=False,
    head=None,
    gate_retryable=True,
    ignore_pending_handoff=False,
    optional_evidence_file=False,
    checked_adoption=None,
):
    """Persist full blocker diagnostics, raw evidence, observed Git state, and retry/resume guidance."""
    _require(category in BLOCKER_CATEGORIES, f'invalid blocker category: {category!r}')
    fix = (optional_artifact(d, 'fix-receipt') or {}) if stage.endswith('.fix_code') else {}
    if stage.endswith('.fix_code') and isinstance(fix, dict) and ('non_test_snapshot' in fix or 'capture_digest' in fix):
        evidence_only_recovery = True
    if stage.endswith('.fix_code') and evidence_only_recovery and isinstance(raw_receipt, dict) and raw_receipt.get('blocker'):
        unblock_condition = None
    if module is None:
        if stage.startswith('review_plan'):
            module = 'plan'
        elif stage in ('size_modules', 'partition'):
            module = 'partition'
    try:
        scope = active_scope(d) or {}
        if module is None:
            module = scope.get('scope')
        if base is None and scope.get('scope') == module:
            base = scope.get('base')
        elif base is None and stage.startswith('review_plan'):
            base = os.environ.get('INPUTS_REV') or None
        elif base is None and stage in ('size_modules', 'partition'):
            try:
                base = d.reviewed_sizing_base() if hasattr(d, 'reviewed_sizing_base') else os.environ.get('INPUTS_REV')
            except (ValueError, KeyError, OSError, subprocess.SubprocessError):
                base = os.environ.get('INPUTS_REV') or None
            base = base or None
        if stage.endswith('.fix_code'):
            evidence_only_recovery = evidence_only_recovery or fix_lock_state(d, fix)['locked']
            # The raw receipt retains worker advice, but only the driver can guide a frozen retry.
            if evidence_only_recovery and isinstance(raw_receipt, dict) and raw_receipt.get('blocker'):
                unblock_condition = None
        observed = observe_git_state(d, base=base)
    except (ScopeReadError, OSError, subprocess.SubprocessError) as exc:
        if isinstance(raw_receipt, dict) and isinstance(raw_receipt.get('blocker'), dict):
            unblock_condition = None
        if isinstance(exc, ScopeReadError):
            unblock_condition = str(exc)
        # Never crash blocker persistence on Git outages; keep lock/head diagnostics where known.
        known_head = (
            head if isinstance(head, str) and d._REV_RE.fullmatch(head)
            else (fix.get('sha') if stage.endswith('.fix_code') else None)
        )
        observed = dict(head=known_head or 'unknown', base=base, dirty=None, commits_ahead=None,
                        changed_paths=[], protected_paths=[], inspection_error=str(exc))
        resume_from = resume_from or 'unknown_state'
        if not unblock_condition:
            unblock_condition = (
                'Restore Git inspection and the original fix snapshot; inspect stage-status before resuming.'
                if evidence_only_recovery and stage.endswith('.fix_code')
                else 'Restore Git inspection and run stage-status before resuming.'
            )
    attempt = _next_attempt(d, stage, module)
    clean_reason = collapse(reason) if isinstance(reason, str) and reason.strip() else CATEGORY_LABELS[category]
    decision_questions = [q for q in (questions or []) if isinstance(q, str) and q.strip()]
    if category == 'human_decision_required' and not decision_questions:
        decision_questions = [clean_reason]

    # The per-attempt evidence records the latest failure. The active blocker still owns
    # unanswered human decisions, even if a later receipt is otherwise unusable.
    failure_category = category
    prior = optional_artifact(d, 'stage-blocker') or {}
    decision_questions = list(dict.fromkeys(decision_questions + receipt_questions(raw_receipt)))
    if decision_questions:
        category = 'human_decision_required'
    if prior.get('module') == module and needs_decision(prior):
        raw_q = prior.get('decision_questions')
        outstanding = [q for q in raw_q if isinstance(q, str) and q.strip()] if isinstance(raw_q, list) else []
        if not outstanding:
            prior_reason = prior.get('reason')
            if isinstance(prior_reason, str) and prior_reason.strip():
                outstanding = [prior_reason]
        decision_questions = list(dict.fromkeys(outstanding + decision_questions))
        category = 'human_decision_required'
    if category != failure_category and 'inspection_error' not in observed:
        unblock_condition = None

    resolved_resume = resume_from or determine_resume_from(
        d, stage, observed, category=category, ignore_pending_handoff=ignore_pending_handoff,
    )
    # Preserve instructions before unblock/retry policy so recorded human decisions never auto-retry away
    # and review-receipt unblock guidance reflects required resume-stage replay.
    prev_resume = optional_artifact(d, 'stage-resume')
    previous = prev_resume or prior.get('instructions') or {}
    fix_reviewed_head = None
    if stage.endswith('.fix_code'):
        # The reviewed commit owns the instructions even when the fixer accidentally committed.
        reviewed = fix.get('sha') if (fix.get('scope'), fix.get('base')) == (module, base) else None
        expected_fix_head = reviewed or (head if isinstance(head, str) and d._REV_RE.fullmatch(head) else None)
        if (expected_fix_head and resolved_resume in ('modules.fix_code', 'final_review.fix_code')
                and 'inspection_error' not in observed
                and observed.get('head') not in (None, 'unknown', expected_fix_head)):
            fix_reviewed_head = expected_fix_head
        bound_head = expected_fix_head or observed['head']
        previous = (scoped_instructions(d, previous, 'fix_code', module, base, bound_head)
                    or fix_instructions(d, module, base, {'head': bound_head}))
    preserved_instructions = None
    if (previous.get('note') and previous.get('module') == module
            and target_matches_stage(previous.get('target'), stage)):
        preserved_instructions = project_instructions(previous, include_scope=True)

    # Never let untrusted worker blocker.unblock_condition override driver safety invariants.
    has_worker_blocker = isinstance(raw_receipt, dict) and isinstance(raw_receipt.get('blocker'), dict)
    if has_worker_blocker and 'inspection_error' not in observed and (
        observed['protected_paths']
        or resolved_resume == 'unknown_state'
        or stage.startswith('modules.impl_reconcile')
        or (observed.get('base') and observed.get('base_is_ancestor') is False)
        or fix_reviewed_head is not None
    ):
        unblock_condition = None

    pre_partition_drifted = False
    pending_unblock = None
    if 'inspection_error' not in observed and not (isinstance(unblock_condition, str) and unblock_condition.strip()):
        phase_state = st_state.classify_run_state(d, observed, plan_done_fn=plan_review_done)
        pending_pub = (
            (d.rc.pending_fix_publication(d, scope, observed) if (scope and phase_state.partition_exists) else None)
            or phase_state.pending_pre_partition
        )
        if pending_pub and resolved_resume == pending_pub[0]:
            pending_unblock = pending_pub[1]
        elif resolved_resume == 'unknown_state' and phase_state.pre_partition_drifted:
            pre_partition_drifted = True
    has_pending_code_review = False
    if category == 'verification_failed':
        try:
            has_pending_code_review = bool(d.pending_review('code'))
        except (OSError, ValueError):
            has_pending_code_review = False
    effective_gate_retryable = bool(gate_retryable)
    if (effective_gate_retryable and category == 'verification_failed'
            and stage in ('modules.impl_verified', 'modules.simplify_verified')):
        effective_gate_retryable = False
        if 'inspection_error' not in observed and scope:
            try:
                ckpt, rec_chk, pend = resume_inputs(
                    d, scope, observed, ignore_pending_handoff=ignore_pending_handoff,
                )
                expected_gate = (
                    'modules.simplify_verified' if ckpt else (
                        'modules.impl_reconcile_verified' if rec_chk is not None else 'modules.impl_verified'
                    )
                )
                effective_gate_retryable = bool(pend and expected_gate == stage)
            except (OSError, ValueError, subprocess.SubprocessError):
                effective_gate_retryable = False
    resolved_unblock = (
        collapse(unblock_condition)
        if isinstance(unblock_condition, str) and unblock_condition.strip()
        else (
            pending_unblock
            if pending_unblock
            else default_unblock_condition(
                category, observed, stage=stage, resume_from=resolved_resume,
                questions=decision_questions, has_preserved_instructions=bool(preserved_instructions),
                pre_partition_drifted=pre_partition_drifted,
                has_pending_code_review=has_pending_code_review,
                fix_reviewed_head=fix_reviewed_head,
                gate_retryable=effective_gate_retryable,
            )
        )
    )
    inherited_conflicts = []
    inherited_skills = []
    prior_observations = []
    if stage in _IMPL_CARRIER_STAGES and module and base and observed.get('head'):
        obs_dirty = observed.get('dirty') is not False
        has_work = observed['head'] != base or obs_dirty
        _, raw_flags = extract_well_formed_conflicts(raw_receipt)
        extra_conflicts = ([c for c in (*(flagged_conflicts or ()), *raw_flags)
                            if isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged']
                           if has_work else [])
        raw_obs = (raw_receipt.get('verification_evidence')
                   if (stage in ('modules.implement', 'modules.impl_verified')
                       and isinstance(raw_receipt, dict) and has_work)
                   else None)
        def _raw_carrier_items(src, field):
            if not isinstance(src, dict):
                return []
            prev_base = src.get('base') or (src.get('observed_git') or {}).get('base')
            if (src.get('module'), prev_base) != (module, base):
                return []
            if not (src.get('target') in ('implement', 'impl_reconcile') or src.get('stage') in _IMPL_CARRIER_STAGES):
                return []
            items = src.get(field)
            return list(items) if isinstance(items, list) else []
        try:
            if observed['head'] == 'unknown':
                prev_conflicts = [c for c in (*_raw_carrier_items(prev_resume, 'inherited_conflicts'),
                                              *_raw_carrier_items(prior, 'inherited_conflicts'))
                                  if isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged']
                prev_obs = bounded_observations(_raw_carrier_items(prev_resume, 'prior_observations'), None) or bounded_observations(_raw_carrier_items(prior, 'prior_observations'), None)
            else:
                prev_conflicts = (
                    scoped_inherited_conflicts(d, prev_resume, module, base, observed['head'], current_dirty=obs_dirty)
                    + scoped_inherited_conflicts(d, prior, module, base, observed['head'], current_dirty=obs_dirty)
                )
                prev_obs = (
                    scoped_inherited_observations(d, prev_resume, module, base, observed['head'], current_dirty=obs_dirty)
                    or scoped_inherited_observations(d, prior, module, base, observed['head'], current_dirty=obs_dirty)
                )
        except (ve.EvidenceInspectionError, ValueError):
            prev_conflicts = [c for c in (*_raw_carrier_items(prev_resume, 'inherited_conflicts'),
                                          *_raw_carrier_items(prior, 'inherited_conflicts'))
                              if isinstance(c, dict) and c.get('routing') == 'proceeded-and-flagged']
            prev_obs = bounded_observations(_raw_carrier_items(prev_resume, 'prior_observations'), None) or bounded_observations(_raw_carrier_items(prior, 'prior_observations'), None)
        inherited_conflicts = merge_conflicts(prev_conflicts, extra_conflicts)
        prior_observations = bounded_observations(prev_obs, raw_obs)
    simplify = stage in _SIMPLIFY_WRITER_STAGES
    if (module and base and observed.get('head')
            and (simplify or stage in ('modules.implement', 'modules.impl_verified'))):
        source = prev_resume or prior
        start = writer_start(source)
        def _raw_skills_fallback():
            if not isinstance(source, dict):
                return []
            src_base = source.get('base') or (source.get('observed_git') or {}).get('base')
            if (source.get('module'), src_base) != (module, base):
                return []
            if simplify and not (source.get('target') == 'simplify' or source.get('stage') in _SIMPLIFY_WRITER_STAGES):
                return []
            if not simplify and not (source.get('target') in ('implement', 'impl_reconcile')
                                     or source.get('stage') in _IMPL_CARRIER_STAGES):
                return []
            items = source.get('inherited_skills')
            return list(items) if isinstance(items, list) else []
        try:
            retained = (_raw_skills_fallback() if observed['head'] == 'unknown'
                        else scoped_inherited_skills(d, source, module, base, observed['head'], simplify=simplify))
        except (ve.EvidenceInspectionError, ValueError):
            retained = _raw_skills_fallback()
        written = _stopped_writer_skills(d, raw_receipt, start, observed['head'], stage=stage, module=module, base=base)
        inherited_skills = list(dict.fromkeys(retained + written))
    if 'inspection_error' in observed:
        retry_policy = dict(safe_to_retry=False, max_retries=0, retry_reason='Git inspection unavailable')
    elif preserved_instructions:
        retry_policy = dict(safe_to_retry=False, max_retries=0,
                            retry_reason='recorded human decision requires resume-stage before retrying')
    else:
        retry_policy = compute_retry_policy(category, observed, attempt, retryable_hint=retryable, reason=clean_reason)

    bounded_process = ({
        'exit_code': process.get('exit_code'), 'command': process.get('command'),
        'stdout': _bound_text(process.get('stdout')), 'stderr': _bound_text(process.get('stderr')),
        'log_path': process.get('log_path'),
    } if isinstance(process, dict) else None)

    evidence_payload = {
        'schema_version': SCHEMA_VERSION,
        'stage': stage,
        'module': module,
        'attempt': attempt,
        'category': failure_category,
        'reason': clean_reason,
        'raw_receipt': raw_receipt,
        'raw_output': raw_output,
        'process': process,
        'observed_git': observed,
    }
    history = _archive_prior_blocker(d)
    record = {
        'schema_version': SCHEMA_VERSION,
        'status': 'blocked',
        'category': category,
        'category_label': CATEGORY_LABELS[category],
        'stage': stage,
        'module': module,
        'attempt': attempt,
        'reason': clean_reason if category == failure_category else f'{failure_category}: {clean_reason}',
        'decision_questions': decision_questions,
        'unblock_condition': resolved_unblock,
        'resume_from': resolved_resume,
        'retry_policy': retry_policy,
        'observed_git': observed,
        'raw_receipt': raw_receipt,
        'raw_output': _bound_text(raw_output),
        'process': bounded_process,
        'evidence_file': str(_evidence_path(stage, module, attempt)),
        'history': history,
    }
    if preserved_instructions:
        record['instructions'] = preserved_instructions
    if inherited_conflicts:
        record['inherited_conflicts'] = inherited_conflicts
    if inherited_skills:
        record['inherited_skills'] = inherited_skills
    if prior_observations:
        record['prior_observations'] = prior_observations
    if fix_capture is not None:
        record['fix_capture'] = fix_capture
    if checked_adoption is not None:
        record['checked_adoption'] = checked_adoption
    if failed_fix_digest:
        record['failed_fix_digest'] = failed_fix_digest
    if evidence_only_recovery:
        record['evidence_only_recovery'] = True
    if stage.startswith('review_plan.') and category == 'human_decision_required':
        snap = _capture_plan_snapshot(d)
        if snap is not None:
            record['plan_snapshot'] = snap
    if reconcile_attempt:
        _record_reconcile_attempt(d, record, prev_resume or {})
    d.store('stage-blocker', record)
    try:
        d.file_for('stage-resume').unlink(missing_ok=True)
        if stage.endswith('.fix_code'):
            replay_blocked_fix(d, fix, record, prior_fe=optional_artifact(d, 'fix-evidence'))
        try:
            _write_evidence_file(Path(record['evidence_file']), evidence_payload)
        except OSError:
            if not optional_evidence_file:
                raise
        if history:
            d.store('stage-blocker-history', history)
    except OSError as exc:
        # Only a published blocker can be attributed to this failure by inspect-run.
        raise BlockerPersistenceError(f"{exc}; diagnostics={d.file_for('stage-blocker')}") from exc
    return record


def fail_stage(d, *, prefix, **kwargs):
    """Record a stage blocker and raise its formatted diagnostic ValueError."""
    rec = record_stage_blocker(d, **kwargs)
    raise ValueError(format_blocker_error(rec, d.file_for('stage-blocker'), prefix=prefix))


def clear_active_blocker(d, *, resolution='resolved', expected_stages=None):
    """Archive any active stage blocker into history and clear it (optionally filtered by stage)."""
    if not d.file_for('stage-blocker').exists():
        return
    if expected_stages is not None:
        try:
            current = d.load('stage-blocker')
            stage = current.get('stage') if isinstance(current, dict) else None
        except (OSError, ValueError):
            stage = None
        if not (isinstance(stage, str) and any(stage == p or stage.startswith(p) for p in expected_stages)):
            return
    history = _archive_prior_blocker(d)
    if history:
        history[-1] = {**history[-1], 'resolution': resolution}
        d.store('stage-blocker-history', history)
    d.file_for('stage-blocker').unlink(missing_ok=True)


def format_blocker_error(record, blocker_path, *, prefix=None):
    """Format a concise, actionable error message containing category, scene, unblock, and artifact path."""
    obs = record.get('observed_git') if isinstance(record.get('observed_git'), dict) else {}
    head = str(obs.get('head') or 'unknown')
    dirty = obs.get('dirty')
    git_summary = (
        f"head={head[:12]}, commits_ahead={obs.get('commits_ahead')}, "
        f"dirty={'unknown' if dirty is None else 'yes' if dirty else 'no'}"
    )
    changed_paths = obs.get('changed_paths') if isinstance(obs.get('changed_paths'), list) else []
    if changed_paths:
        shown = ', '.join(str(p) for p in changed_paths[:5])
        if len(changed_paths) > 5:
            shown += f' (+{len(changed_paths) - 5} more)'
        git_summary += f', changed=[{shown}]'
    protected_paths = obs.get('protected_paths') if isinstance(obs.get('protected_paths'), list) else []
    if protected_paths:
        git_summary += f', protected=[{", ".join(str(p) for p in protected_paths)}]'

    head_label = prefix or 'stage blocked'
    category = record.get('category') or 'unknown_state'
    category_label = record.get('category_label') or CATEGORY_LABELS.get(category, 'Unknown state')
    parts = [
        f"{head_label} [{category} / {category_label}]: {record.get('reason') or category_label}",
        f"stage={record.get('stage')}",
        f"module={record.get('module')}",
        f"attempt={record.get('attempt')}",
        f"git=({git_summary})",
        f"resume_from={record.get('resume_from') or 'unknown_state'}",
        f"unblock={record.get('unblock_condition') or 'inspect stage-status before resuming'}",
    ]
    questions = record.get('decision_questions') if isinstance(record.get('decision_questions'), list) else []
    if questions:
        parts.append('questions=' + '; '.join(str(q) for q in questions))
    parts.append(f"diagnostics={blocker_path}")
    return '; '.join(parts)


def parse_raw_receipt(raw):
    """Parse either an already-decoded dict or raw stdout text into (receipt_dict_or_None, raw_text_or_None, error_or_None)."""
    if isinstance(raw, dict):
        return raw, None, None
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', errors='replace')
    if raw is None:
        return None, None, 'empty output (no structured receipt returned)'
    if not isinstance(raw, str):
        return None, str(raw), f'unexpected non-object receipt type: {type(raw).__name__}'
    if not raw.strip():
        return None, raw, 'empty output (no structured receipt returned)'
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return None, raw, f'non-JSON or truncated executor output ({exc.msg} at pos {exc.pos})'
    if not isinstance(parsed, dict):
        return None, raw, f'executor output is JSON {type(parsed).__name__}, not a structured receipt object'
    return parsed, raw, None


def matching_stage_resume(d, ctx, target='implement'):
    """Return active stage-resume checkpoint for target if live scene matches and no active blocker exists."""
    if not d.file_for('stage-resume').exists():
        return None
    if d.file_for('stage-blocker').exists():
        return None
    checkpoint = astore.load_typed(d, 'stage-resume', required=False)
    if checkpoint is None:
        return None
    if checkpoint.get('target') != target:
        return None
    _require(checkpoint.get('module') == ctx['scope'] and checkpoint.get('base') == ctx['base'],
             'saved stage-resume checkpoint disagrees with active module scope')
    observed = observe_git_state(d, base=ctx['base'])
    _require(not observed['protected_paths'],
             'protected path(s) modified since resume-stage: ' + ', '.join(observed['protected_paths']))
    _require(observed['head'] == checkpoint.get('head') and worktree_digest(d, observed) == checkpoint.get('worktree_digest'),
             'inspected worktree changed since resume-stage; inspect stage-status and run resume-stage again')
    return checkpoint


def validate_blocker_header(blocker):
    """Validate required non-empty stage and category fields on a loaded stage-blocker dict."""
    _require(isinstance(blocker, dict), 'invalid stage blocker: expected dict')
    stage = blocker.get('stage')
    category = blocker.get('category')
    _require(
        isinstance(stage, str) and bool(stage.strip())
        and isinstance(category, str) and bool(category.strip()),
        'invalid stage blocker: missing stage or category',
    )
    return stage, category


def check_blocking_before_stage(d, ctx, *, stage_prefix='modules.implement'):
    """Enforce human-decision, unknown-state, and retry_policy.safe_to_retry gates before re-dispatch."""
    if not d.file_for('stage-blocker').exists():
        return
    blocker = astore.load_typed(d, 'stage-blocker', required=False)
    if blocker is None:
        return
    stage, category = validate_blocker_header(blocker)
    if stage_prefix == 'size_modules':
        if stage not in ('size_modules', 'partition'):
            return
    elif stage_prefix == 'review_plan':
        if not (isinstance(stage, str) and stage.startswith('review_plan.')) and blocker.get('module') != 'plan':
            return
    elif blocker.get('module') not in (None, ctx['scope']):
        return
    # Allow supply-review recovery replay to reach review_receipt ONLY when no decision or instructions remain pending.
    if (stage in ('modules.review_code.code_receipt', 'final_review.code_receipt', 'continued_module_review.code_receipt')
            and not needs_decision(blocker) and not blocker.get('instructions')
            and d.pending_review('code') and d.file_for('replacement').exists()):
        d.recovered_report()
        return
    if (stage == 'review_plan.plan_receipt'
            and not needs_decision(blocker) and not blocker.get('instructions')
            and d.pending_review('plan') and d.file_for('replacement').exists()):
        d.recovered_report()
        return
    policy = blocker.get('retry_policy')
    for blocked, prefix in (
        (needs_decision(blocker), 'resume blocked pending human decision'),
        (category == 'unknown_state', 'resume blocked pending scene inspection'),
        (bool(blocker.get('instructions')), 'resume blocked pending recorded decision'),
        (not (isinstance(policy, dict) and policy.get('safe_to_retry') is True),
         'resume blocked: automatic retry not permitted'),
    ):
        if blocked:
            raise ValueError(format_blocker_error(blocker, d.file_for('stage-blocker'), prefix=prefix))
