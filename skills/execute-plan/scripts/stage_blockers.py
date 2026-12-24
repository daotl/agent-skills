"""Low-level Git scene observation, blocker diagnostics, receipt parsing, and reconcile validation."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

import simplify_gates as sg
import verification_evidence as ve
from git_scene import (
    active_scope, observe_git_state, protected_paths_for, worktree_digest,
)


SCHEMA_VERSION = 1
PENDING_INPUT = frozenset({'pending_head', 'pending_receipt'})
MAX_SAFE_RETRIES = 2
MAX_LOG_CHARS = 16384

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
        'questions': [collapse(q) for q in questions],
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
    if d.file_for('partition').exists() or d.file_for('adoption').exists():
        return True
    if d.file_for('switch').exists():
        try:
            sw = d.load('switch')
            if isinstance(sw, dict) and sw.get('resume_mode') == 'switch_sizing':
                return d.head() == sw.get('reviewed_sha_for_sizing')
        except (ValueError, OSError, subprocess.SubprocessError):
            return False
    try:
        return d.committed_plan_result() in ('clean', 'accepted_by_human')
    except (ValueError, OSError, subprocess.SubprocessError):
        return False


def _next_after_module_resolution(d, completed=None, skipped=None):
    partition = d.load('partition')
    if completed is None:
        completed = d.load('completed') if d.file_for('completed').exists() else {}
    if skipped is None:
        skipped = d.skipped_modules() if hasattr(d, 'skipped_modules') else {}
    if len(set(completed) | set(skipped)) < len(partition['modules']):
        return 'modules.select'
    return 'final_review.code_review' if len(partition['modules']) > 1 else 'done'


def optional_artifact(d, key):
    return d.load(key) if d.file_for(key).exists() else None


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
    rejected = {}
    for path in d.dirty():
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
    skills = sg.validate_receipt(d, receipt, simplify=False, blocker_fields=BLOCKER_FIELDS)
    handoff = sg.handoff(d, receipt, scope, base, prior_head, inspect_files=False, resolve=False)
    saved = rec.get('prior_handoff')
    _require(rec.get('prior_skills') == skills and isinstance(saved, dict)
             and {k: v for k, v in saved.items() if k not in ('effective_base', 'fallback_note')} == handoff,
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


def resume_inputs(d, scope, observed):
    checkpoint = None
    if d.file_for('impl-verified').exists():
        try:
            checkpoint = d.require_impl_checkpoint()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError(f'unknown_state: restore implementation checkpoint before resuming: {exc}') from exc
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
    return checkpoint, None, _pending_receipt(d, scope, observed, checkpoint)


def promotion_interrupted(d, checkpoint, pending, observed):
    # The refactor verification replaces the implementation evidence before verified is published.
    # Redispatching now would overwrite the only receipt binding it to the new HEAD.
    return (checkpoint and pending and pending.get('changed') is True
            and observed['head'] != checkpoint['impl_head']
            and d.pm.saved_verification(optional_artifact(d, 'verification'), checkpoint['scope'],
                                        checkpoint['base'], observed['head']) is not None)


def determine_resume_from(d, stage, observed, *, category=None):
    """Determine the first unverified step to resume from based on persisted state and observed Git scene."""
    if stage.startswith('review_plan') or not plan_review_done(d):
        if not d.file_for('partition').exists():
            if plan_review_done(d):
                return 'size_modules'
            if d.file_for('plan-commit').exists():
                return 'review_plan.plan_commit'
            return 'review_plan.plan_review'
    if stage in ('size_modules', 'partition') or not d.file_for('partition').exists():
        return _next_after_module_resolution(d) if d.file_for('partition').exists() else 'size_modules'

    scope = active_scope(d)
    if not scope:
        return _next_after_module_resolution(d)
    name = scope.get('scope')
    base = scope.get('base')
    head_sha = observed['head']
    fix = optional_artifact(d, 'fix-receipt') or {}
    if not observed['dirty'] and fix.get('sha') and fix['sha'] != head_sha and d.rc.landed_fix(d, scope, fix):
        return 'final_review.code_review' if name == 'final-plan' else 'modules.review_code'

    # Selecting the pending step is not dispatch authorization: a changed scene still
    # needs the fix gate's snapshot checks and must remain inspectable in stage-status.
    resume = optional_artifact(d, 'stage-resume') or {}
    if (not observed['dirty'] and (fix.get('scope'), fix.get('base'), fix.get('sha')) == (name, base, head_sha)
            and resume.get('target') == 'fix_code' and resume.get('module') == name
            and resume.get('base') == base and resume.get('head') == head_sha and not d._has_pending_code_commit()):
        return 'final_review.fix_code' if name == 'final-plan' else 'modules.fix_code'

    if name == 'final-plan':
        if d.file_for('clean').exists() and d.load('clean') == ['final-plan', base, head_sha] and not observed['dirty']:
            return 'done'
        if stage.endswith('fix_code') or observed['dirty']:
            return 'final_review.fix_code'
        return 'final_review.code_review'

    completed = d.load('completed') if d.file_for('completed').exists() else {}
    skipped = d.skipped_modules() if hasattr(d, 'skipped_modules') else {}
    if name in completed or name in skipped:
        return _next_after_module_resolution(d, completed, skipped)

    if d.file_for('clean').exists() and d.load('clean') == [name, base, head_sha] and not observed['dirty']:
        return 'modules.next_module'

    if d.file_for('verified').exists():
        verified = d.load('verified')
        if isinstance(verified, list) and len(verified) == 3 and verified[:2] == [name, base]:
            if head_sha == verified[2] and not observed['dirty']:
                if not stage.endswith('fix_code'):
                    return 'modules.review_code'
                if not d.file_for('fix-receipt').exists() and d.pending_review('code'):
                    replacement = optional_artifact(d, 'replacement')
                    if isinstance(replacement, dict) and (replacement.get('supersedes')
                                                          or d.load('recovery').get('retired_fix')):
                        return 'modules.review_code'
            return 'modules.fix_code'

    try:
        checkpoint, reconcile_rec, pending = resume_inputs(d, scope, observed)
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
        return gate if pending and retry and not observed['dirty'] and not observed['protected_paths'] else agent

    if not observed['protected_paths']:
        if observed['dirty'] and stage.endswith('fix_code'):
            return 'modules.fix_code'
        if (not observed['dirty'] and observed.get('commits_ahead') and stage == 'modules.verified'
                and category == 'environment_unavailable'):
            return 'modules.verified'
    return 'modules.implement'


def fix_lock_required(d):
    scope = (active_scope(d) or {}).get('scope')
    evidence = optional_artifact(d, 'fix-evidence') or {}
    blocker = optional_artifact(d, 'stage-blocker') or {}
    checkpoint = optional_artifact(d, 'stage-resume') or {}
    prior = checkpoint.get('prior_blocker') or {}
    return bool((evidence.get('scope') == scope and evidence.get('evidence_only_recovery'))
                or (checkpoint.get('module') == scope and checkpoint.get('target') == 'fix_code'
                    and (prior.get('evidence_only_recovery') or (checkpoint.get('rework_by') and blocker.get('failed_fix_digest'))))
                or (blocker.get('stage') in ('modules.fix_code', 'final_review.fix_code')
                    and blocker.get('module') == scope and blocker.get('evidence_only_recovery')))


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


def default_unblock_condition(category, observed, *, stage='', resume_from, questions=None):
    """Build a concrete, actionable unblock condition when the executor did not provide one."""
    if resume_from == 'unknown_state':
        return 'Restore the implementation checkpoint and its history or start a new approved run.'
    if stage.endswith(('plan_receipt', 'code_receipt')):
        return f'Inspect the saved raw review output and recovery artifact, then run recovery-context and supply-review before resuming from {resume_from}.'
    if observed['protected_paths']:
        paths = ', '.join(observed['protected_paths'])
        return f'Revert unauthorized changes to protected path(s) ({paths}), then inspect and resume from {resume_from}.'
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
            return (f'Preserve HEAD and inspect stage-status. Run resume-stage --from {worker} before editing or '
                    f'committing corrections. For an environment-only retry on unchanged HEAD, run resume-stage '
                    f'--from {stage}.')
        if stage.startswith('modules.impl_reconcile'):
            return ('Preserve prior_head. Correct the environment or append test-only fixes, then run '
                    'resume-stage --from impl_reconcile. For production changes, run resume-stage --from implement first.')
        if stage.endswith('.fix_code'):
            return ('Keep the reviewed HEAD and existing edits; do not stage or commit. Check stage-status: '
                    'if fix_recovery.evidence_only=false, run resume-stage --from fix and correct the failed fix. '
                    'If true, ordinary retry preserves the lock. Only fix_recovery.rework_eligible=true permits '
                    'explicitly human-authorized rework before retrying.')
        return f'Fix the failing verification check or code defect (preserving valid work), ensure checks pass on a clean commit, then run resume-stage to continue from {resume_from}.'
    if stage.endswith('.fix_code'):
        return 'Inspect the rejected fix receipt and preserve existing edits. Run resume-stage --from fix before retrying.'
    if observed['dirty']:
        return f'Inspect the saved raw evidence and uncommitted changes in the worktree (do not overwrite existing edits), finish or preserve work, then run resume-stage to continue from {resume_from}.'
    if resume_from.startswith(('modules.simplify', 'modules.impl_reconcile')):
        return f'Inspect the saved evidence and preserved edits, then run resume-stage --from {resume_from}.'
    if (observed['commits_ahead'] or 0) > 0:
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


def _evidence_path(stage, module, attempt):
    artifacts = Path(os.environ['ARTIFACTS_DIR'])
    name = f'execute-plan-stage-evidence-{_safe_slug(stage)}-{_safe_slug(module)}-attempt-{attempt}.json'
    return artifacts / name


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
                entry = {k: v for k, v in prior.items() if k != 'history'}
                history.append(entry)
        except (OSError, ValueError):
            pass
    return history


def needs_decision(blocker):
    return isinstance(blocker, dict) and blocker.get('category') == 'human_decision_required'


def save_fix_observations(d, saved, observations):
    if isinstance(observations, list) and observations:
        latest = saved.get('latest_verification_evidence', saved.get('prior_verification_evidence'))
        if latest != observations:
            if 'prior_verification_evidence' not in saved:
                saved['prior_verification_evidence'] = observations
            else:
                saved['latest_verification_evidence'] = observations
    d.store('fix-receipt', saved)


def receipt_questions(receipt):
    blocker = receipt.get('blocker') if isinstance(receipt, dict) else None
    if not needs_decision(blocker):
        return []
    questions = blocker.get('questions')
    valid = [collapse(q) for q in questions if isinstance(q, str) and q.strip()] if isinstance(questions, list) else []
    reason = blocker.get('reason')
    return valid or ([collapse(reason)] if isinstance(reason, str) and reason.strip() else [])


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
    if (target in ('implement', 'impl_reconcile', 'simplify') and d._REV_RE.fullmatch(prior or '')
            and subprocess.run(['git', 'merge-base', '--is-ancestor', prior, head], capture_output=True).returncode == 0):
        return previous
    return {}


def fix_instructions(d, scope, base, observed, digest=None):
    evidence = optional_artifact(d, 'fix-evidence') or {}
    if (evidence.get('instructions') and evidence.get('scope') == scope and evidence.get('base') == base
            and evidence.get('sha') == observed['head'] and 'inspection_error' not in observed
            and evidence.get('worktree_digest') == (digest or worktree_digest(d, observed))):
        notes = evidence['instructions']
        return dict(target='fix_code', module=scope, base=base, head=observed['head'],
                    note=notes.get('note'), supplemental_note=notes.get('supplemental_note'))
    return {}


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
    candidate_digest=None,
    failed_fix_digest=None,
    optional_evidence_file=False,
    checked_adoption=None,
):
    """Persist full blocker diagnostics, raw evidence, observed Git state, and retry/resume guidance."""
    _require(category in BLOCKER_CATEGORIES, f'invalid blocker category: {category!r}')
    # Transfer every surviving lock indication before consuming a resume marker.
    if stage.endswith('.fix_code'):
        fix = optional_artifact(d, 'fix-receipt') or {}
        evidence_only_recovery = evidence_only_recovery or fix_lock_state(d, fix)['locked']
    scope = active_scope(d)
    if module is None:
        if stage.startswith('review_plan'):
            module = 'plan'
        elif stage in ('size_modules', 'partition'):
            module = 'partition'
        elif scope:
            module = scope.get('scope')
    if base is None and scope and scope.get('scope') == module:
        base = scope.get('base')
    try:
        observed = observe_git_state(d, base=base)
    except (OSError, subprocess.SubprocessError) as exc:
        # Never crash blocker persistence on Git outages; keep lock/head diagnostics where known.
        known_head = fix.get('sha') if stage.endswith('.fix_code') else None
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
    decision_questions = [collapse(q) for q in (questions or []) if isinstance(q, str) and q.strip()]
    if category == 'human_decision_required' and not decision_questions:
        decision_questions = [clean_reason]

    # The per-attempt evidence records the latest failure. The active blocker still owns
    # unanswered human decisions, even if a later receipt is otherwise unusable.
    failure_category = category
    prior = optional_artifact(d, 'stage-blocker') or {}
    if extra := receipt_questions(raw_receipt):
        category = 'human_decision_required'
        decision_questions = list(dict.fromkeys(decision_questions + extra))
    if prior.get('module') == module and needs_decision(prior):
        outstanding = prior.get('decision_questions') or [prior['reason']]
        decision_questions = list(dict.fromkeys(outstanding + decision_questions))
        category = 'human_decision_required'
    if category != failure_category:
        unblock_condition = None

    resolved_resume = resume_from or determine_resume_from(d, stage, observed, category=category)
    resolved_unblock = (
        collapse(unblock_condition)
        if isinstance(unblock_condition, str) and unblock_condition.strip()
        else default_unblock_condition(category, observed, stage=stage, resume_from=resolved_resume, questions=decision_questions)
    )
    if 'inspection_error' in observed:
        retry_policy = dict(safe_to_retry=False, max_retries=0, retry_reason='Git inspection unavailable')
    else:
        retry_policy = compute_retry_policy(category, observed, attempt, retryable_hint=retryable, reason=clean_reason)

    bounded_process = None
    if isinstance(process, dict):
        bounded_process = {
            'exit_code': process.get('exit_code'),
            'command': process.get('command'),
            'stdout': _bound_text(process.get('stdout')),
            'stderr': _bound_text(process.get('stderr')),
            'log_path': process.get('log_path'),
        }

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
    # Preserve instructions, not the consumed checkpoint's retry or lock authority.
    previous = optional_artifact(d, 'stage-resume') or prior.get('instructions') or {}
    if stage.endswith('.fix_code'):
        previous = (scoped_instructions(d, previous, 'fix_code', module, base, observed['head'])
                    or fix_instructions(d, module, base, observed, candidate_digest))
    if previous.get('note') and previous.get('module') == module:
        record['instructions'] = {k: previous[k] for k in (
            'target', 'module', 'base', 'head', 'note', 'rework_by', 'supplemental_note',
        ) if k in previous}
    if checked_adoption is not None:
        record['checked_adoption'] = checked_adoption
    if failed_fix_digest:
        record['failed_fix_digest'] = failed_fix_digest
    if evidence_only_recovery:
        record['evidence_only_recovery'] = True
    d.store('stage-blocker', record)
    d.file_for('stage-resume').unlink(missing_ok=True)
    # A secondary publication failure must never leave an unanswered decision dispatchable.
    if (stage.endswith('.fix_code') and isinstance(raw_receipt, dict) and raw_receipt.get('complete') is False
            and raw_receipt.get('verification_evidence') and (fix.get('scope'), fix.get('base'), fix.get('sha'))
            == (module, base, observed['head'])):
        save_fix_observations(d, fix, raw_receipt['verification_evidence'])
    try:
        _write_evidence_file(Path(record['evidence_file']), evidence_payload)
    except OSError:
        if not optional_evidence_file:
            raise
        # Adoption retries retain the raw rejected receipt in the primary blocker.
    if history:
        d.store('stage-blocker-history', history)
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
    obs = record['observed_git']
    git_summary = (
        f"head={obs['head'][:12]}, commits_ahead={obs['commits_ahead']}, "
        f"dirty={'unknown' if obs['dirty'] is None else 'yes' if obs['dirty'] else 'no'}"
    )
    if obs['changed_paths']:
        shown = ', '.join(obs['changed_paths'][:5])
        if len(obs['changed_paths']) > 5:
            shown += f' (+{len(obs["changed_paths"]) - 5} more)'
        git_summary += f', changed=[{shown}]'
    if obs['protected_paths']:
        git_summary += f', protected=[{", ".join(obs["protected_paths"])}]'

    head_label = prefix or 'stage blocked'
    parts = [
        f"{head_label} [{record['category']} / {record['category_label']}]: {record['reason']}",
        f"stage={record['stage']}",
        f"module={record['module']}",
        f"attempt={record['attempt']}",
        f"git=({git_summary})",
        f"resume_from={record['resume_from']}",
        f"unblock={record['unblock_condition']}",
    ]
    if record['decision_questions']:
        parts.append('questions=' + '; '.join(record['decision_questions']))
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
    checkpoint = d.load('stage-resume')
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


def check_blocking_before_stage(d, ctx, *, stage_prefix='modules.implement'):
    """Enforce human-decision, unknown-state, and retry_policy.safe_to_retry gates before re-dispatch."""
    if not d.file_for('stage-blocker').exists():
        return
    blocker = d.load('stage-blocker')
    stage = blocker.get('stage') if isinstance(blocker, dict) else None
    if stage_prefix == 'size_modules':
        if stage not in ('size_modules', 'partition'):
            return
    elif blocker.get('module') not in (None, ctx['scope']):
        return
    # Allow supply-review recovery replay to reach review_receipt (which clears the code_receipt blocker).
    if (stage in ('modules.review_code.code_receipt', 'final_review.code_receipt')
            and d.pending_review('code') and d.file_for('replacement').exists()):
        d.recovered_report()
        return
    category = blocker.get('category')
    if needs_decision(blocker):
        raise ValueError(
            format_blocker_error(blocker, d.file_for('stage-blocker'), prefix='resume blocked pending human decision')
        )
    if category == 'unknown_state':
        raise ValueError(
            format_blocker_error(blocker, d.file_for('stage-blocker'), prefix='resume blocked pending scene inspection')
        )
    policy = blocker.get('retry_policy')
    if not (isinstance(policy, dict) and policy.get('safe_to_retry') is True):
        raise ValueError(
            format_blocker_error(blocker, d.file_for('stage-blocker'), prefix='resume blocked: automatic retry not permitted')
        )
