"""Stage blocker diagnostics, classification, scene inspection, and safe resume for execute-plan."""
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import workflow_config as wc


SCHEMA_VERSION = 1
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


def _collapse(text):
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


def _git_readonly(d, *args):
    return subprocess.check_output(['git', '--no-optional-locks', *args], text=True).rstrip('\n')


def _git_paths_readonly(d, *args):
    raw = subprocess.check_output(['git', '--no-optional-locks', *args])
    return {os.fsdecode(name) for name in raw.split(b'\0') if name}


def _active_scope(d):
    if d.file_for('scope').exists():
        try:
            saved = d.load('scope')
            if isinstance(saved, dict):
                return saved
        except (OSError, ValueError):
            return None
    return None


def _trusted_plan_dir_prefix(d):
    """Resolve plan directory prefix from persisted run state without trusting tampered config."""
    if d.file_for('plan').exists():
        try:
            plan_str = d.load('plan')
            if isinstance(plan_str, str) and plan_str.strip():
                parent = str(Path(plan_str).parent)
                if parent and parent != '.':
                    return parent.rstrip('/') + '/'
        except (OSError, ValueError):
            pass
    try:
        return str(d.plan_dir()).rstrip('/') + '/'
    except (OSError, ValueError):
        return 'docs/plans/'


def _trusted_extra_protected(d):
    """Read extra protected globs from the immutable approved revision when available."""
    rev = os.environ.get('INPUTS_REV')
    if rev:
        try:
            return wc.protected_globs(d.committed_config(rev), d.CONFIG)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    try:
        return d.extra_protected()
    except (OSError, ValueError):
        return []


def _is_protected_path(d, path_str, plan_prefix, extra_globs):
    return wc.is_protected_path(path_str, plan_prefix, extra_globs, ce_config=d.CE_CONFIG)


def _driver_journals_for_committed(d, scope):
    """Return driver-owned journal paths already allowed in committed history for review/final scopes."""
    if not scope:
        return set()
    in_final = scope.get('scope') == 'final-plan'
    module_verified = False
    if not in_final and d.file_for('verified').exists():
        try:
            verified = d.load('verified')
            module_verified = isinstance(verified, list) and bool(verified) and verified[0] == scope.get('scope')
        except (OSError, ValueError):
            module_verified = False
    if not (in_final or module_verified):
        return set()
    try:
        code_j, mod_j = wc.plan_journal_paths(d.load('plan'))
        return {str(code_j), str(mod_j)}
    except (OSError, ValueError, KeyError):
        return set()


def observe_git_state(d, base=None):
    """Read-only snapshot of branch, HEAD, commits ahead of base, and worktree state."""
    scope = _active_scope(d)
    if base is None and scope:
        base = scope.get('base')
    branch = _git_readonly(d, 'branch', '--show-current')
    head_sha = _git_readonly(d, 'rev-parse', 'HEAD')
    staged = sorted(_git_paths_readonly(d, 'diff', '--cached', '--no-renames', '--name-only', '-z'))
    unstaged = sorted(_git_paths_readonly(d, 'diff', '--no-renames', '--name-only', '-z'))
    untracked = sorted(_git_paths_readonly(d, 'ls-files', '--others', '--exclude-standard', '-z'))
    base_is_ancestor = False
    commits_ahead = None
    committed = []
    if isinstance(base, str) and base.strip():
        anc = subprocess.run(['git', '--no-optional-locks', 'merge-base', '--is-ancestor', base, head_sha],
                             capture_output=True)
        if anc.returncode == 0:
            base_is_ancestor = True
            commits_ahead = int(_git_readonly(d, 'rev-list', '--count', f'{base}..{head_sha}'))
            committed = sorted(_git_paths_readonly(d, 'diff', '--no-renames', '--name-only', '-z', base, head_sha))
    changed = sorted(set(committed) | set(staged) | set(unstaged) | set(untracked))

    plan_prefix = _trusted_plan_dir_prefix(d)
    extra_globs = _trusted_extra_protected(d)
    driver_journals = _driver_journals_for_committed(d, scope)
    working_set = set(staged) | set(unstaged) | set(untracked)
    protected_candidates = working_set | (set(committed) - driver_journals)
    protected_paths = sorted(
        p for p in protected_candidates if _is_protected_path(d, p, plan_prefix, extra_globs)
    )
    return {
        'branch': branch,
        'head': head_sha,
        'base': base,
        'base_is_ancestor': base_is_ancestor,
        'commits_ahead': commits_ahead,
        'dirty': bool(staged or unstaged or untracked),
        'staged_paths': staged,
        'unstaged_paths': unstaged,
        'untracked_paths': untracked,
        'committed_paths': committed,
        'changed_paths': changed,
        'protected_paths': protected_paths,
    }


def _hash_path_entry(path):
    if path.is_symlink():
        return ['symlink', os.readlink(path)]
    if path.is_file():
        return ['file', path.stat().st_mode, hashlib.sha256(path.read_bytes()).hexdigest()]
    if path.is_dir():
        nested = {}
        for root, dirs, files in os.walk(path):
            dirs.sort()
            files.sort()
            root_path = Path(root)
            for name in files:
                child = root_path / name
                rel = str(child.relative_to(path))
                nested[rel] = _hash_path_entry(child)
            for name in list(dirs):
                child = root_path / name
                if child.is_symlink():
                    rel = str(child.relative_to(path))
                    nested[rel] = ['symlink', os.readlink(child)]
                    dirs.remove(name)
        return ['dir', nested]
    return ['missing']


def worktree_digest(d, observed=None):
    """Strictly read-only cryptographic digest binding HEAD, index stages, and working-tree bytes."""
    obs = observed or observe_git_state(d)
    # ls-files --stage -z is read-only and survives unmerged conflict stages (unlike write-tree).
    index_raw = subprocess.check_output(['git', '--no-optional-locks', 'ls-files', '--stage', '-z'])
    index_digest = hashlib.sha256(index_raw).hexdigest()
    working_files = {}
    for rel in sorted(set(obs['unstaged_paths']) | set(obs['untracked_paths'])):
        working_files[rel] = _hash_path_entry(Path(rel))
    payload = {
        'branch': obs['branch'],
        'head': obs['head'],
        'base': obs['base'],
        'index_digest': index_digest,
        'staged_paths': obs['staged_paths'],
        'unstaged_paths': obs['unstaged_paths'],
        'untracked_paths': obs['untracked_paths'],
        'working_files': working_files,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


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
        unblock = _collapse(unblock)
    retryable = blocker.get('retryable')
    if retryable is not None:
        _require(type(retryable) is bool, 'blocker.retryable must be a boolean or null')
    return {
        'category': category,
        'reason': _collapse(reason),
        'questions': [_collapse(q) for q in questions],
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


def _plan_review_done(d):
    if d.file_for('partition').exists():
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


def _optional(d, key):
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
    if 'pending_receipt' not in saved and 'pending_head' not in saved:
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


def _resume_inputs(d, scope, observed):
    checkpoint = None
    if d.file_for('impl-verified').exists():
        try:
            checkpoint = d.require_impl_checkpoint()
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise ValueError(f'unknown_state: restore implementation checkpoint before resuming: {exc}') from exc
    else:
        _require(not d.file_for('simplify-screen').exists() and not d.file_for('simplify').exists(),
                 'unknown_state: missing implementation checkpoint')
    return checkpoint, _pending_receipt(d, scope, observed, checkpoint)


def _promotion_interrupted(d, checkpoint, pending, observed):
    # The refactor verification replaces the implementation evidence before verified is published.
    # Redispatching now would overwrite the only receipt binding it to the new HEAD.
    return (checkpoint and pending and pending.get('changed') is True
            and observed['head'] != checkpoint['impl_head']
            and d.pm.saved_verification(_optional(d, 'verification'), checkpoint['scope'],
                                        checkpoint['base'], observed['head']) is not None)


def determine_resume_from(d, stage, observed, *, category=None):
    """Determine the first unverified step to resume from based on persisted state and observed Git scene."""
    if stage.startswith('review_plan') or not _plan_review_done(d):
        if not d.file_for('partition').exists():
            if _plan_review_done(d):
                return 'size_modules'
            if d.file_for('plan-commit').exists():
                return 'review_plan.plan_commit'
            return 'review_plan.plan_review'
    if stage in ('size_modules', 'partition') or not d.file_for('partition').exists():
        return _next_after_module_resolution(d) if d.file_for('partition').exists() else 'size_modules'

    scope = _active_scope(d)
    if not scope:
        return _next_after_module_resolution(d)
    name = scope.get('scope')
    base = scope.get('base')
    head_sha = observed['head']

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
            if head_sha == verified[2] and not observed['dirty'] and not stage.endswith('fix_code'):
                return 'modules.review_code'
            return 'modules.fix_code'

    try:
        checkpoint, pending = _resume_inputs(d, scope, observed)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Diagnostics must remain readable even when the checkpoint itself is broken.
        return 'unknown_state'
    if checkpoint or pending:
        gate = 'modules.simplify_verified' if checkpoint else 'modules.impl_verified'
        if _promotion_interrupted(d, checkpoint, pending, observed):
            return gate
        if (pending and stage == gate and category == 'environment_unavailable'
                and not observed['dirty'] and not observed['protected_paths']):
            return gate
        return 'modules.simplify' if checkpoint else 'modules.implement'

    if observed['protected_paths']:
        return 'modules.implement'
    if observed['dirty']:
        if stage.endswith('fix_code'):
            return 'modules.fix_code'
        return 'modules.implement'
    if (observed['commits_ahead'] or 0) > 0:
        # Only default to modules.verified when verification itself failed due to environment unavailability
        # after a complete receipt in the legacy single-phase helper.
        if stage == 'modules.verified' and category == 'environment_unavailable':
            return 'modules.verified'
        return 'modules.implement'
    return 'modules.implement'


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
        return f'Fix the failing verification check or code defect (preserving valid work), ensure checks pass on a clean commit, then run resume-stage to continue from {resume_from}.'
    if observed['dirty']:
        return f'Inspect the saved raw evidence and uncommitted changes in the worktree (do not overwrite existing edits), finish or preserve work, then run resume-stage to continue from {resume_from}.'
    if resume_from.startswith('modules.simplify'):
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


def _write_evidence_file(d, stage, module, attempt, payload):
    artifacts = Path(os.environ['ARTIFACTS_DIR'])
    name = f'execute-plan-stage-evidence-{_safe_slug(stage)}-{_safe_slug(module)}-attempt-{attempt}.json'
    path = artifacts / name
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))
    tmp.replace(path)
    return str(path)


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
):
    """Persist full blocker diagnostics, raw evidence, observed Git state, and retry/resume guidance."""
    _require(category in BLOCKER_CATEGORIES, f'invalid blocker category: {category!r}')
    # Invalidate any previously consumed resume checkpoint FIRST so a crash mid-write never bypasses a new blocker.
    d.file_for('stage-resume').unlink(missing_ok=True)
    scope = _active_scope(d)
    if module is None:
        if stage.startswith('review_plan'):
            module = 'plan'
        elif stage in ('size_modules', 'partition'):
            module = 'partition'
        elif scope:
            module = scope.get('scope')
    observed = observe_git_state(d, base=base)
    attempt = _next_attempt(d, stage, module)
    clean_reason = _collapse(reason) if isinstance(reason, str) and reason.strip() else CATEGORY_LABELS[category]
    decision_questions = [_collapse(q) for q in (questions or []) if isinstance(q, str) and q.strip()]
    if category == 'human_decision_required' and not decision_questions:
        decision_questions = [clean_reason]

    resolved_resume = resume_from or determine_resume_from(d, stage, observed, category=category)
    resolved_unblock = (
        _collapse(unblock_condition)
        if isinstance(unblock_condition, str) and unblock_condition.strip()
        else default_unblock_condition(category, observed, stage=stage, resume_from=resolved_resume, questions=decision_questions)
    )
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
        'category': category,
        'reason': clean_reason,
        'raw_receipt': raw_receipt,
        'raw_output': raw_output,
        'process': process,
        'observed_git': observed,
    }
    evidence_file = _write_evidence_file(d, stage, module, attempt, evidence_payload)
    history = _archive_prior_blocker(d)
    if history:
        d.store('stage-blocker-history', history)

    record = {
        'schema_version': SCHEMA_VERSION,
        'status': 'blocked',
        'category': category,
        'category_label': CATEGORY_LABELS[category],
        'stage': stage,
        'module': module,
        'attempt': attempt,
        'reason': clean_reason,
        'decision_questions': decision_questions,
        'unblock_condition': resolved_unblock,
        'resume_from': resolved_resume,
        'retry_policy': retry_policy,
        'observed_git': observed,
        'raw_receipt': raw_receipt,
        'raw_output': _bound_text(raw_output),
        'process': bounded_process,
        'evidence_file': evidence_file,
        'history': history,
    }
    d.store('stage-blocker', record)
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
        f"dirty={'yes' if obs['dirty'] else 'no'}"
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


def _run_verify_with_diagnostics(d, paths, *, stage, module, base, raw_receipt=None, prefix='implementation blocked'):
    """Run d.verify(paths) and record structured diagnostics on OSError or CalledProcessError."""
    try:
        return d.verify(paths)
    except OSError as exc:
        code = 126 if isinstance(exc, PermissionError) else 127
        rec = record_stage_blocker(
            d,
            stage=stage,
            module=module,
            category='environment_unavailable',
            reason=f'verification command unavailable: {exc}',
            raw_receipt=raw_receipt,
            process={'exit_code': code, 'command': getattr(exc, 'filename', None), 'stdout': None, 'stderr': str(exc), 'log_path': None},
            base=base,
        )
        raise ValueError(format_blocker_error(rec, d.file_for('stage-blocker'), prefix=prefix)) from exc
    except subprocess.CalledProcessError as exc:
        cmd_str = shlex.join(exc.cmd) if isinstance(exc.cmd, (list, tuple)) else str(exc.cmd)
        rec = record_stage_blocker(
            d,
            stage=stage,
            module=module,
            category='verification_failed',
            reason=f'verification command failed (exit {exc.returncode}): {cmd_str}',
            raw_receipt=raw_receipt,
            process={'exit_code': exc.returncode, 'command': cmd_str, 'stdout': exc.stdout, 'stderr': exc.stderr, 'log_path': None},
            base=base,
        )
        raise ValueError(format_blocker_error(rec, d.file_for('stage-blocker'), prefix=prefix)) from exc


def record_verify_exception(d, exc, *, stage, module, base):
    """Record stage blocker diagnostics for a failing verify() inside finish() before re-raising."""
    if isinstance(exc, OSError):
        code = 126 if isinstance(exc, PermissionError) else 127
        record_stage_blocker(
            d,
            stage=stage,
            module=module,
            category='environment_unavailable',
            reason=f'verification command unavailable: {exc}',
            process={'exit_code': code, 'command': getattr(exc, 'filename', None), 'stdout': None, 'stderr': str(exc), 'log_path': None},
            base=base,
        )
    elif isinstance(exc, subprocess.CalledProcessError):
        cmd_str = shlex.join(exc.cmd) if isinstance(exc.cmd, (list, tuple)) else str(exc.cmd)
        record_stage_blocker(
            d,
            stage=stage,
            module=module,
            category='verification_failed',
            reason=f'verification command failed (exit {exc.returncode}): {cmd_str}',
            process={'exit_code': exc.returncode, 'command': cmd_str, 'stdout': exc.stdout, 'stderr': exc.stderr, 'log_path': None},
            base=base,
        )


def _check_module_commit(d, scope, base, rev, *, stage, raw_receipt, process, run_checks=True):
    """Apply checkout guards even when reusing an unchanged commit's checks."""
    def stop(reason, category='unknown_state', prefix=None):
        fail_stage(d, prefix=prefix or reason, stage=stage, module=scope, category=category,
                   reason=reason, raw_receipt=raw_receipt, process=process, base=base)

    simplify = stage == 'modules.simplify_verified'
    if d.dirty():
        actor = 'simplifier' if simplify else 'implementer'
        stop(f'the {actor} must commit its work and return a clean tree')
    anc = subprocess.run(['git', 'merge-base', '--is-ancestor', base, 'HEAD'], capture_output=True)
    if anc.returncode != 0:
        stop('HEAD is not descended from module base; inspect commit history before continuing',
             prefix='implementation blocked')
    paths = d.cumulative()
    plan_prefix = _trusted_plan_dir_prefix(d)
    extra_globs = _trusted_extra_protected(d)
    protected_hits = sorted(p for p in paths if _is_protected_path(d, p, plan_prefix, extra_globs))
    if not paths or protected_hits:
        reason = ('empty implementation: no net changes committed beyond module base'
                  if not paths else f'modified protected workflow/plan artifacts: {", ".join(protected_hits)}')
        stop(reason, 'verification_failed', 'empty implementation or modified workflow/plan artifacts')
    ran = None
    if run_checks:
        ran = _run_verify_with_diagnostics(
            d, paths, stage=stage, module=scope, base=base, raw_receipt=raw_receipt,
            prefix='simplify blocked' if simplify else 'implementation blocked',
        )
    try:
        d.require_branch()
        if d.head() != rev or d.dirty():
            raise ValueError('verification changed the implementation')
        d.require_canonical_plan(rev)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        stop(str(exc), 'verification_failed')
    return ran


def verify_module_commit(
    d,
    scope,
    base,
    rev,
    *,
    skills,
    reported_verification,
    resolution,
    raw_receipt=None,
    process=None,
):
    """Publish a single-phase verification for legacy Python callers."""
    ran = _check_module_commit(d, scope, base, rev, stage='modules.verified',
                               raw_receipt=raw_receipt, process=process)
    d.store('implemented', [scope, skills])
    _write_verification(d, scope, base, rev, ran, reported_verification)
    d.store('verified', [scope, base, rev])
    d.file_for('stage-resume').unlink(missing_ok=True)
    clear_active_blocker(
        d,
        resolution=resolution,
        expected_stages=('modules.implement', 'modules.verified'),
    )
    return ran


def run_implemented(d, receipt, *, process=None):
    """Validate implementation receipt, persist blocker diagnostics on any stop, and verify commit."""
    d.require_branch()
    rev = d.head()
    if d.pending_review('code'):
        d.recovered_report()
    scope_ctx = d.load('scope')
    scope, base = scope_ctx['scope'], scope_ctx['base']

    parsed, skills, _ = _work_receipt(d, receipt, scope, base, rev, 'modules.verified', process)
    verification_text = parsed['verification']
    verify_module_commit(
        d,
        scope,
        base,
        rev,
        skills=skills,
        reported_verification=verification_text,
        resolution='verified',
        raw_receipt=parsed,
        process=process,
    )
    return 'verified'


def _work_receipt(d, receipt, scope, base, rev, gate, process):
    """Share executor failure reporting, without imposing new fields on legacy callers."""
    simplify = gate == 'modules.simplify_verified'
    agent = 'modules.simplify' if simplify else 'modules.implement'
    actor = 'simplifier' if simplify else 'implementer'
    label = 'simplify' if simplify else 'implementation'
    parsed, raw_text, parse_error = parse_raw_receipt(receipt)

    def stop(reason, category='unknown_state', stage=gate, **kwargs):
        fail_stage(d, prefix=f'{label} blocked', stage=stage, module=scope, category=category,
                   reason=reason, raw_receipt=parsed, process=process, base=base, **kwargs)

    if parse_error is not None:
        stop(f'{actor} returned no usable structured receipt: {parse_error}', stage=agent, raw_output=raw_text)
    try:
        blocker = validate_blocker_payload(parsed.get('blocker'))
    except ValueError as exc:
        stop(f'invalid blocker payload in {label} receipt: {exc}', stage=agent)

    handoff = None
    status = parsed.get('status')
    if gate != 'modules.verified':
        import simplify_gates as sg
        try:
            skills = sg.validate_receipt(d, parsed, simplify=simplify, blocker_fields=BLOCKER_FIELDS)
            if not simplify:
                handoff = sg.handoff(d, parsed, scope, base, rev)
        except (ValueError, OSError, subprocess.CalledProcessError) as exc:
            stop(str(exc))
        if handoff and status == 'complete':
            questions = [f"{c['decision']}: {c['evidence']}" for c in handoff['settled_decision_conflicts']
                         if c['routing'] == 'blocker']
            if questions:
                stop('blocking settled decision conflicts', 'human_decision_required', questions=questions)

    text = parsed.get('summary' if simplify else 'verification')
    text = text if isinstance(text, str) else ''
    if status == 'complete' and blocker is not None:
        stop(f'contradictory {label} receipt: status=complete with non-null blocker')
    if status != 'complete':
        if blocker is not None:
            stop(stage=agent, **blocker)
        reason = text.strip() or f'{actor} returned status={status!r} without details'
        stop(reason, classify_text_blocker(reason, default='unknown_state'), stage=agent)
    if parsed.get('not_published') is not True:
        stop(f'{actor} reported not_published=false (publication or push guard violated)', 'verification_failed')
    if not text.strip():
        stop(f'{actor} reported status=complete without verification evidence', 'missing_input')
    if gate == 'modules.verified':
        try:
            skills = d.used(parsed)
        except ValueError as exc:
            stop(str(exc), 'missing_input')
    return parsed, skills, handoff


def _gate_context(d, resume):
    d.require_branch()
    ctx = d.load('scope')
    require_no_pending_waiver(d)
    if not resume:
        check_blocking_before_stage(d, ctx)
    _require(ctx['scope'] != 'final-plan', 'module verification requires an active module')
    _require(not d.pending_review('code'), 'cannot verify during a pending code review')
    return ctx['scope'], ctx['base'], d.head()


def _bind_gate_input(d, key, data, receipt, head, *, resume, replay):
    """Only explicit agent redispatch may replace an earlier attempt's saved input."""
    prior = d.load(key) if d.file_for(key).exists() else {}
    _require(isinstance(prior, dict), f'invalid {key} artifact')
    target = 'implement' if key == 'impl-handoff' else 'simplify'
    authorization = d.load('stage-resume') if d.file_for('stage-resume').exists() else {}
    redispatched = (isinstance(authorization, dict) and authorization.get('target') == target
                    and authorization.get('module') == data['scope'] and authorization.get('base') == data['base'])
    pending = ('pending_head' in prior or 'pending_receipt' in prior
               or (key == 'impl-handoff' and d.file_for(key).exists()))
    if resume or replay or (pending and not redispatched):
        _require(prior.get('pending_head') == head and prior.get('pending_receipt') == receipt
                 and all(k in prior and prior[k] == v for k, v in data.items()),
                 f'{key} pending receipt does not match the active scope, base, impl_head and HEAD')
    if not replay:
        d.store(key, {**data, 'pending_head': head, 'pending_receipt': receipt})


def _publish_gate(d, key, marker, stages):
    d.file_for('stage-resume').unlink(missing_ok=True)
    clear_active_blocker(d, resolution=key, expected_stages=stages)
    d.store(key, marker)


def _write_verification(d, scope, base, rev, ran, reported):
    d.store('verification', dict(scope=scope, base=base, sha=rev, **d.pm.verification_record(ran, reported)))


def run_impl_verified(d, receipt, *, process=None, resume=False):
    """Validate a strict implementation and publish only the implementation checkpoint."""
    scope, base, rev = _gate_context(d, resume)
    gate = 'modules.impl_verified'
    parsed, skills, handoff = _work_receipt(d, receipt, scope, base, rev, gate, process)
    replay = d.file_for('impl-verified').exists()
    try:
        if replay:
            _require(d.require_impl_checkpoint()['impl_head'] == rev, 'cannot replace a verified implementation')
        else:
            _require(not d.file_for('verified').exists(), 'cannot restart implementation after verification')
        _bind_gate_input(d, 'impl-handoff', handoff, parsed, rev, resume=resume, replay=replay)
    except (ValueError, OSError, KeyError) as exc:
        fail_stage(d, prefix='implementation blocked', stage=gate, module=scope, category='unknown_state',
                   reason=str(exc), raw_receipt=parsed, process=process, base=base)
    ran = _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed,
                               process=process, run_checks=not replay)
    if not replay:
        d.store('implemented', [scope, skills])
        _write_verification(d, scope, base, rev, ran, parsed['verification'])
        _publish_gate(d, 'impl-verified', [scope, base, rev], ('modules.implement', gate))
    return 'impl-verified'


def run_simplify_verified(d, receipt, *, process=None, resume=False):
    """Promote a matching no-op or a reverified descendant, never just a commit."""
    scope, base, rev = _gate_context(d, resume)
    gate = 'modules.simplify_verified'
    parsed, skills, _ = _work_receipt(d, receipt, scope, base, rev, gate, process)
    replay = d.file_for('verified').exists()
    try:
        impl_head = d.require_impl_checkpoint()['impl_head']
        binding = dict(scope=scope, base=base, impl_head=impl_head)
        screen = d.load('simplify-screen')
        _require(isinstance(screen, dict) and screen.get('action') == 'run'
                 and all(screen.get(k) == v for k, v in binding.items()),
                 'missing or stale simplify-screen run decision')
        changed = rev != impl_head
        _require(parsed['changed'] == changed, 'simplify changed must agree with HEAD != impl_head')
        outcome = dict(**binding, head=rev, status='applied' if changed else 'no_op',
                       reason=parsed['summary'], mode_used=parsed['mode_used'])
        if replay:
            _require(d.load('verified') == [scope, base, rev] and d.load('simplify') == outcome,
                     'cannot replace an existing verification or simplify outcome')
        if replay or not changed:
            _require(d.pm.saved_verification(d.load('verification'), scope, base, rev),
                     'missing matching verification evidence')
        _bind_gate_input(d, 'simplify-screen', screen, parsed, rev, resume=resume, replay=replay)
    except (ValueError, OSError, KeyError) as exc:
        fail_stage(d, prefix='simplify blocked', stage=gate, module=scope, category='unknown_state',
                   reason=str(exc), raw_receipt=parsed, process=process, base=base)
    ran = _check_module_commit(d, scope, base, rev, stage=gate, raw_receipt=parsed,
                               process=process, run_checks=changed and not replay)
    if not replay:
        if changed:
            _write_verification(d, scope, base, rev, ran, parsed['summary'])
        merged = list(dict.fromkeys(d.load('implemented')[1] + skills))
        d.store('implemented', [scope, merged])
        d.store('simplify', outcome)
        _publish_gate(d, 'verified', [scope, base, rev], ('modules.simplify', gate))
    return 'verified'


def run_check_fix(d, reviewed, raw_fix, *, process=None):
    """Validate fix_code output, recording rich blocker diagnostics on failure or unstructured output."""
    d.require_branch()
    scope_ctx = d.load('scope')
    scope, base = scope_ctx['scope'], scope_ctx['base']
    stage_name = 'final_review.fix_code' if scope == 'final-plan' else 'modules.fix_code'

    if d.head() != reviewed:
        fail_stage(
            d,
            prefix='stale fix receipt; HEAD changed during fix',
            stage=stage_name,
            module=scope,
            category='unknown_state',
            reason=f'stale fix receipt: expected HEAD {reviewed}, observed {d.head()}',
            process=process,
            base=base,
        )

    parsed, raw_text, parse_error = parse_raw_receipt(raw_fix)
    if parse_error is not None:
        fail_stage(
            d,
            prefix='fix blocked',
            stage=stage_name,
            module=scope,
            category='unknown_state',
            reason=f'fixer returned no usable structured receipt: {parse_error}',
            raw_output=raw_text,
            process=process,
            base=base,
        )

    try:
        blocker_info = validate_blocker_payload(parsed.get('blocker')) if 'blocker' in parsed else None
    except ValueError as exc:
        rec = record_stage_blocker(
            d,
            stage=stage_name,
            module=scope,
            category='unknown_state',
            reason=f'invalid blocker payload in fix receipt: {exc}',
            raw_receipt=parsed,
            process=process,
            base=base,
        )
        raise ValueError(format_blocker_error(rec, d.file_for('stage-blocker'), prefix='fix blocked')) from exc

    evidence = parsed.get('evidence') if isinstance(parsed.get('evidence'), str) else ''
    if parsed.get('complete') is True and blocker_info is None and evidence.strip():
        d.file_for('stage-resume').unlink(missing_ok=True)
        clear_active_blocker(d, resolution='fix_verified')
        return evidence

    if parsed.get('complete') is True and blocker_info is not None:
        category = 'unknown_state'
        reason = 'contradictory fix receipt: complete=true with non-null blocker'
        questions, unblock, retryable = [], None, None
    elif parsed.get('complete') is True and not evidence.strip():
        category = 'missing_input'
        reason = 'fixer reported complete=true without fix/verification evidence'
        questions, unblock, retryable = [], None, None
    elif blocker_info is not None:
        category = blocker_info['category']
        reason = blocker_info['reason']
        questions = blocker_info['questions']
        unblock = blocker_info['unblock_condition']
        retryable = blocker_info['retryable']
    else:
        reason = evidence.strip() or f'fixer returned complete={parsed.get("complete")!r} without details'
        category = classify_text_blocker(reason, default='unknown_state')
        questions = [reason] if category == 'human_decision_required' else []
        unblock, retryable = None, None

    fail_stage(
        d,
        prefix='fix blocked',
        stage=stage_name,
        module=scope,
        category=category,
        reason=reason,
        questions=questions,
        unblock_condition=unblock,
        retryable=retryable,
        raw_receipt=parsed,
        process=process,
        base=base,
    )


def _read_optional_file(path_str):
    if not path_str:
        return None
    path = Path(path_str)
    _require(path.is_file(), f'diagnostic file does not exist: {path_str}')
    return path.read_text(encoding='utf-8', errors='replace')


def record_stage_failure_cli(d, argv):
    """CLI handler: record-stage-failure <stage> [--exit-code N] [--stdout-file P] [--stderr-file P] [--log-file P] [--reason T] [--category C]."""
    import argparse

    d.require_branch()
    parser = argparse.ArgumentParser(prog='execute_plan.py record-stage-failure', allow_abbrev=False)
    parser.add_argument('stage', help='workflow stage name, e.g. modules.implement')
    parser.add_argument('--module', help='module scope (defaults to active scope)')
    parser.add_argument('--exit-code', type=int, default=None, help='process exit code')
    parser.add_argument('--stdout-file', help='path to captured stdout log')
    parser.add_argument('--stderr-file', help='path to captured stderr log')
    parser.add_argument('--log-file', help='path to combined executor log')
    parser.add_argument('--reason', help='explicit failure summary')
    parser.add_argument('--category', choices=BLOCKER_CATEGORIES, help='explicit blocker category (defaults to unknown_state without structured receipt)')
    parser.add_argument('--question', action='append', default=[], help='concrete human decision question (repeatable)')
    parser.add_argument('--unblock-condition', help='explicit condition to unblock')
    parser.add_argument('--retryable', choices=('true', 'false'), default=None)
    parser.add_argument('--stdin-receipt', action='store_true', help='read raw receipt/output from stdin')
    args = parser.parse_args(argv)

    stdout_text = _read_optional_file(args.stdout_file)
    stderr_text = _read_optional_file(args.stderr_file)
    log_text = _read_optional_file(args.log_file)
    stdin_text = sys.stdin.read() if args.stdin_receipt else None

    raw_output = stdin_text if stdin_text is not None else (log_text or stdout_text)
    raw_receipt = None
    parse_error = None
    if stdin_text is not None:
        raw_receipt, raw_output, parse_error = parse_raw_receipt(stdin_text)

    process = {
        'exit_code': args.exit_code,
        'command': None,
        'stdout': stdout_text if stdout_text is not None else log_text,
        'stderr': stderr_text,
        'log_path': str(Path(args.log_file).resolve()) if args.log_file else None,
    }

    if args.category:
        category = args.category
    elif raw_receipt and isinstance(raw_receipt.get('blocker'), dict):
        try:
            parsed_blocker = validate_blocker_payload(raw_receipt['blocker'])
        except ValueError as exc:
            category = 'unknown_state'
            parse_error = f'invalid blocker payload: {exc}'
        else:
            category = parsed_blocker['category']
            if not args.reason:
                args.reason = parsed_blocker['reason']
            if not args.question:
                args.question = parsed_blocker['questions']
            if not args.unblock_condition:
                args.unblock_condition = parsed_blocker['unblock_condition']
            if args.retryable is None and parsed_blocker['retryable'] is not None:
                args.retryable = 'true' if parsed_blocker['retryable'] else 'false'
    else:
        # Unstructured executor (only exit code and logs, or unparseable output) MUST fall into unknown_state.
        category = 'unknown_state'

    reason = args.reason
    if not reason:
        parts = []
        if args.exit_code is not None:
            parts.append(f'executor exited with code {args.exit_code}')
        if parse_error:
            parts.append(parse_error)
        if not parts:
            parts.append('executor stopped without a structured receipt')
        excerpt_src = (stderr_text or log_text or stdout_text or '').strip()
        if excerpt_src:
            first_line = _collapse(excerpt_src.splitlines()[-1])[:200]
            parts.append(f'log: {first_line}')
        reason = '; '.join(parts)

    retryable_hint = None if args.retryable is None else (args.retryable == 'true')
    return record_stage_blocker(
        d,
        stage=args.stage,
        module=args.module,
        category=category,
        reason=reason,
        questions=args.question,
        unblock_condition=args.unblock_condition,
        retryable=retryable_hint,
        raw_receipt=raw_receipt,
        raw_output=raw_output,
        process=process,
    )


def _waiver_context(d, status, scope):
    """Bind a human instruction to one inspected scene, including the actual screen decision."""
    from plan_acceptance import run_identity

    artifacts = {key: _optional(d, key) for key in ('run', 'partition', 'impl-handoff', 'implemented',
                                                    'verification', 'simplify-screen')}
    payload = dict(identity=run_identity(d), artifacts=artifacts, scope=scope, status=status,
                   plan_sha256=hashlib.sha256(Path(d.load('plan')).read_bytes()).hexdigest(),
                   config=d.config(), method=d.stage('simplify'), settings=d.simplify_config())
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def stage_status(d):
    """Read-only inspection of current workflow progress, observed Git state, and active blockers."""
    d.require_branch()
    observed = observe_git_state(d)
    digest = worktree_digest(d, observed)
    active_blocker = d.load('stage-blocker') if d.file_for('stage-blocker').exists() else None
    active_resume = d.load('stage-resume') if d.file_for('stage-resume').exists() else None
    pending_recovery = d.load('recovery') if d.file_for('recovery').exists() else None
    scope = _active_scope(d)
    completed = d.load('completed') if d.file_for('completed').exists() else {}
    skipped = d.skipped_modules() if hasattr(d, 'skipped_modules') else {}
    raw_verified = d.load('verified') if d.file_for('verified').exists() else None
    verified = (
        raw_verified
        if isinstance(raw_verified, list) and scope and raw_verified and raw_verified[0] == scope.get('scope')
        else None
    )
    stage_hint = active_blocker['stage'] if isinstance(active_blocker, dict) else 'modules.implement'
    category_hint = active_blocker['category'] if isinstance(active_blocker, dict) else None
    first_unverified = determine_resume_from(d, stage_hint, observed, category=category_hint)
    status = {
        'schema_version': SCHEMA_VERSION,
        'plan_review_completed': _plan_review_done(d),
        'partition_completed': d.file_for('partition').exists(),
        'completed_modules': list(completed.keys()),
        'skipped_modules': list(skipped.keys()),
        'active_module': scope.get('scope') if scope else None,
        'verified': verified,
        'observed_git': observed,
        'worktree_digest': digest,
        'first_unverified_step': first_unverified,
        'active_blocker': active_blocker,
        'active_resume': active_resume,
        'pending_recovery': pending_recovery,
        'impl_verified': _optional(d, 'impl-verified'),
        'simplify': _optional(d, 'simplify'),
        'simplify_screen': _optional(d, 'simplify-screen'),
        'context': None,
    }
    if (first_unverified == 'modules.simplify' and not observed['dirty'] and not observed['protected_paths']
            and (status['simplify'] or {}).get('status') in (None, 'skipped_by_human')
            and 'pending_receipt' not in (status['simplify_screen'] or {})
            and status['impl_verified'] == [scope['scope'], scope['base'], observed['head']]):
        status['simplify_screen'] = d.simplify_screen()
        status['context'] = _waiver_context(d, status, scope)
    return status


def _normalize_resume_target(target, *, is_final=False):
    mapping = {
        'size_modules': 'size_modules',
        'modules.select': 'modules.select',
        'modules.next_module': 'modules.next_module',
        'implement': 'modules.implement',
        'modules.implement': 'modules.implement',
        'impl_verified': 'modules.impl_verified',
        'modules.impl_verified': 'modules.impl_verified',
        'simplify': 'modules.simplify',
        'modules.simplify': 'modules.simplify',
        'simplify_verified': 'modules.simplify_verified',
        'modules.simplify_verified': 'modules.simplify_verified',
        'verified': 'modules.verified',
        'modules.verified': 'modules.verified',
        'review': 'final_review.code_review' if is_final else 'modules.review_code',
        'modules.review_code': 'modules.review_code',
        'final_review.code_review': 'final_review.code_review',
        'fix': 'final_review.fix_code' if is_final else 'modules.fix_code',
        'modules.fix_code': 'modules.fix_code',
        'final_review.fix_code': 'final_review.fix_code',
    }
    _require(
        target in mapping,
        f'unsupported resume target: {target!r} (expected size_modules, implement, impl_verified, simplify, simplify_verified, verified, review, or fix)',
    )
    return mapping[target]


def _store_resume_checkpoint(d, target_kind, resume_from, scope, base, observed, *, blocker=None, note=None, resolution):
    digest = worktree_digest(d, observed)
    prior_summary = None
    if isinstance(blocker, dict):
        prior_summary = {
            'category': blocker.get('category'),
            'reason': blocker.get('reason'),
            'attempt': blocker.get('attempt'),
            'decision_questions': blocker.get('decision_questions', []),
        }
    checkpoint = {
        'schema_version': SCHEMA_VERSION,
        'target': target_kind,
        'resume_from': resume_from,
        'module': scope,
        'base': base,
        'head': observed['head'],
        'worktree_digest': digest,
        'dirty': observed['dirty'],
        'commits_ahead': observed['commits_ahead'],
        'changed_paths': observed['changed_paths'],
        'prior_blocker': prior_summary,
        'note': _collapse(note) if isinstance(note, str) and note.strip() else None,
    }
    d.store('stage-resume', checkpoint)
    clear_active_blocker(d, resolution=resolution)
    return {
        'status': 'ready',
        'resume_from': resume_from,
        'module': scope,
        'head': observed['head'],
        'base': base,
        'dirty': observed['dirty'],
        'commits_ahead': observed['commits_ahead'],
        'worktree_digest': digest,
    }


def _resolved_partition_modules(d):
    if not d.file_for('partition').exists():
        return None, [], {}
    partition = d.load('partition')
    scopes = [','.join(g['refs']) for g in partition['modules']]
    resolved = d.resolved_modules(scopes) if hasattr(d, 'resolved_modules') else (
        d.load('completed') if d.file_for('completed').exists() else {}
    )
    return partition, scopes, resolved


def _finish_review_resume(d, target, scope, base, observed):
    _require(not observed['dirty'], 'working tree must be clean to resume code review')
    if d.pending_review('code'):
        # Fail closed toward recovery-context / supply-review if no valid replacement was supplied.
        d.recovered_report()
    if target == 'modules.review_code':
        _require(d.file_for('verified').exists() and d.load('verified') == [scope, base, observed['head']],
                 'module commit is not verified at HEAD; verify it first before code review')
    d.file_for('stage-resume').unlink(missing_ok=True)
    d.file_for('fix-receipt').unlink(missing_ok=True)
    clear_active_blocker(d, resolution='resumed_review')
    return {
        'status': 'ready',
        'resume_from': target,
        'module': scope,
        'head': observed['head'],
        'base': base,
    }


def _validate_module_scene(d, scope, base, observed):
    import linked_run as lr

    partition, scopes, resolved = _resolved_partition_modules(d)
    index = len(resolved)
    _require(index < len(scopes) and scope == scopes[index], 'unknown_state: not the active module')
    expected = resolved[scopes[index - 1]] if index else d.partition_base(partition)
    _require(base == expected and observed['base_is_ancestor'], 'unknown_state: stale module base')
    d.require_canonical_plan(partition['reviewed_sha'])
    lr.require_config_unchanged(d, os.environ['INPUTS_REV'], observed['head'])
    _require(not d.pending_review('code') and not d.file_for('fix-receipt').exists()
             and not d.file_for('code-commit').exists(), 'code review or fix already in progress')


def _resume_module_work(d, target, ctx, observed, blocker, note):
    scope, base = ctx['scope'], ctx['base']
    require_no_pending_waiver(d)
    _require(not d.file_for('verified').exists(), 'module commit is already verified; resume from review or fix instead')
    _validate_module_scene(d, scope, base, observed)
    _require(blocker is None or blocker.get('module') in (None, scope), 'unknown_state: stale module blocker')
    checkpoint, pending = _resume_inputs(d, ctx, observed)
    agent = 'simplify' if checkpoint else 'implement'
    gate = 'modules.simplify_verified' if checkpoint else 'modules.impl_verified'
    if target == 'modules.verified':
        if checkpoint:
            _require(not observed['dirty'] and observed['head'] == checkpoint['impl_head'] and not pending,
                     'resume from simplify or retry simplify_verified with a bound complete receipt')
            target = 'modules.simplify'
        else:
            target = gate
    if target == gate:
        _require(pending and not observed['dirty'] and observed['commits_ahead'],
                 f'{gate} requires a saved complete receipt bound to clean HEAD')
        _require(not blocker or blocker.get('stage') == gate, f'resolve the active agent blocker before {gate}')
        if checkpoint:
            run_simplify_verified(d, pending, resume=True)
            next_step = 'modules.review_code'
        else:
            run_impl_verified(d, pending, resume=True)
            next_step = 'modules.simplify_route'
        return dict(status=gate.split('.')[-1], module=scope, base=base, head=observed['head'], next_step=next_step)
    _require(not _promotion_interrupted(d, checkpoint, pending, observed),
             'finish interrupted promotion with --from simplify_verified')
    _require(target == f'modules.{agent}', f'cannot resume {target}; resume from {agent}')
    if pending:
        # Once the operator chooses fresh agent work, the old gate input must not bind its next commit.
        d.file_for('simplify-screen' if checkpoint else 'impl-handoff').unlink()
    return _store_resume_checkpoint(d, agent, target, scope, base, observed, blocker=blocker,
                                    note=note, resolution=f'resumed_{agent}')


def prepare_stage_resume(d, *, resume_from=None, note=None):
    """Inspect the live scene and prepare a safe, fail-closed resume from the first unverified step."""
    d.require_branch()
    scope_ctx = _active_scope(d)
    blocker = d.load('stage-blocker') if d.file_for('stage-blocker').exists() else None
    stage_hint = blocker['stage'] if isinstance(blocker, dict) else ('modules.implement' if scope_ctx else 'size_modules')
    cat_hint = blocker['category'] if isinstance(blocker, dict) else None

    base_for_obs = scope_ctx.get('base') if scope_ctx else None
    observed = observe_git_state(d, base=base_for_obs)
    _require(not observed['protected_paths'],
             'protected path(s) modified; restore them before resuming: ' + ', '.join(observed['protected_paths']))

    first_unverified = determine_resume_from(d, stage_hint, observed, category=cat_hint)
    is_final = bool(scope_ctx and scope_ctx.get('scope') == 'final-plan') or first_unverified == 'final_review.code_review'
    target = _normalize_resume_target(resume_from, is_final=is_final) if resume_from else first_unverified

    _require(first_unverified != 'unknown_state',
             'unknown_state: restore the implementation checkpoint and history before resuming')
    if isinstance(blocker, dict) and blocker.get('category') == 'human_decision_required':
        _require(isinstance(note, str) and bool(note.strip()),
                 'human_decision_required blocker needs --note "<recorded decision>" before resuming')

    # Pre-module or module-transition stages that do not require an active module scope.
    if target == 'size_modules':
        _require(_plan_review_done(d), 'plan review has not concluded; recover plan review first')
        _require(not d.file_for('partition').exists(), 'module partition already completed')
        _require(not observed['dirty'], 'working tree must be clean before resuming size_modules')
        d.file_for('stage-resume').unlink(missing_ok=True)
        clear_active_blocker(d, resolution='resumed_size_modules')
        return {'status': 'ready', 'resume_from': 'size_modules', 'head': observed['head']}

    partition, scopes, resolved = _resolved_partition_modules(d)

    if target in ('modules.select', 'modules.next_module'):
        _require(partition is not None, 'module partition has not completed')
        _require(not observed['dirty'], f'working tree must be clean before resuming {target}')
        if target == 'modules.select':
            _require(scope_ctx is None or scope_ctx.get('scope') in resolved,
                     'cannot resume modules.select while an unfinished module scope is active')
            _require(len(resolved) < len(partition['modules']), 'all modules are already completed')
        else:
            _require(scope_ctx is not None and scope_ctx.get('scope') != 'final-plan',
                     'modules.next_module requires an active module scope')
            name, base = scope_ctx['scope'], scope_ctx['base']
            _require(name not in resolved, f'module {name} is already completed or skipped')
            _require(d.file_for('clean').exists() and d.load('clean') == [name, base, observed['head']],
                     'missing clean review receipt at HEAD for modules.next_module')
        d.file_for('stage-resume').unlink(missing_ok=True)
        clear_active_blocker(d, resolution=f'resumed_{target.split(".")[-1]}')
        return {'status': 'ready', 'resume_from': target, 'head': observed['head']}

    if target == 'final_review.code_review' and (scope_ctx is None or scope_ctx.get('scope') in resolved):
        _require(partition is not None, 'module partition has not completed')
        _require(len(scopes) > 1 and list(resolved) == scopes,
                 'final_review resume requires active final-plan scope with all modules completed')
        _require(observed['head'] == resolved[scopes[-1]],
                 'modules not complete at their clean review commits')
        final_base = (
            d.partition_base(partition)
            if hasattr(d, 'partition_base')
            else partition.get('partition_sha', partition['reviewed_sha'])
        )
        return _finish_review_resume(d, 'final_review.code_review', 'final-plan', final_base, observed)

    _require(scope_ctx is not None, 'no active module scope; inspect stage-status before resuming')
    scope, base = scope_ctx['scope'], scope_ctx['base']
    _require(observed['base_is_ancestor'], 'HEAD is not descended from module base; inspect the checkout')

    if target.startswith('final_review.'):
        _require(scope == 'final-plan' and list(resolved) == scopes,
                 'final_review resume requires active final-plan scope with all modules completed')
    elif target.startswith('modules.'):
        _require(scope != 'final-plan', 'module resume target cannot be used during final-plan review')
        _require(scope not in resolved, f'module {scope} is already completed or skipped; cannot resume it')

    if target in ('modules.verified', 'modules.implement', 'modules.impl_verified',
                  'modules.simplify', 'modules.simplify_verified'):
        return _resume_module_work(d, target, scope_ctx, observed, blocker, note)

    if target in ('modules.review_code', 'final_review.code_review'):
        return _finish_review_resume(d, target, scope, base, observed)

    if target in ('modules.fix_code', 'final_review.fix_code'):
        if target == 'modules.fix_code':
            _require(d.file_for('verified').exists() and d.load('verified') == [scope, base, observed['head']],
                     'module commit is not verified at HEAD; cannot resume fix_code')
        _require(d.file_for('fix-receipt').exists(), 'no persisted code-review findings receipt for fix_code resume')
        saved_fix = d.load('fix-receipt')
        _require(isinstance(saved_fix, dict)
                 and saved_fix.get('scope') == scope
                 and saved_fix.get('base') == base
                 and saved_fix.get('sha') == observed['head']
                 and isinstance(saved_fix.get('report'), dict),
                 'persisted fix-receipt does not match active scope, base, and HEAD')
        d.check_code_replacement(saved_fix['report'], allow_code_fixes=True)
        return _store_resume_checkpoint(
            d, 'fix_code', target, scope, base, observed,
            blocker=blocker, note=note, resolution='resumed_fix_code',
        )

    raise ValueError(f'unsupported resume target: {target}')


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


def matching_implement_resume(d, ctx):
    """Backwards-compatible alias for matching_stage_resume(..., target='implement')."""
    return matching_stage_resume(d, ctx, target='implement')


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
    if category == 'human_decision_required':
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


def check_blocking_before_implement(d, ctx):
    return check_blocking_before_stage(d, ctx, stage_prefix='modules.implement')


def _waive_simplify(d, args):
    import linked_run as lr
    from acceptance_cli import resolve_run
    from plan_acceptance import run_identity

    _require(args.resume_from in (None, 'simplify', 'modules.simplify'), '--skip-simplify conflicts with --from')
    _require(args.authorized_by is not None, '--skip-simplify requires explicit human instruction and --authorized-by')
    lr.jump_actors(args)
    _require(args.note and args.note.strip(), '--skip-simplify requires --note with the human reason')
    _require(args.context, '--skip-simplify requires --context from stage-status')
    d.require_branch()
    identity = run_identity(d)
    _require(_optional(d, 'run') == identity, 'unknown_state: run intake binding mismatch')
    gitdir, run_id = Path(identity['git_dir']), identity['run_id']
    with d.exclusive_file_lock(d.file_for('run'), lock_at_eof=True, blocking=False), lr.child_run_lock(d, gitdir):
        lr.require_unclaimed(gitdir, run_id)
        ctx = _active_scope(d)
        _require(ctx and d.file_for('impl-verified').exists(), 'waiver requires an implementation checkpoint')
        scope, base = ctx['scope'], ctx['base']
        observed = observe_git_state(d)
        _validate_module_scene(d, scope, base, observed)
        checkpoint, pending = _resume_inputs(d, ctx, observed)
        prior = _optional(d, 'simplify')
        _require(not pending and not d.file_for('verified').exists(),
                 'cannot waive a completed pass or pending verification')
        _require(not observed['dirty'] and not observed['protected_paths'] and observed['head'] == checkpoint['impl_head'],
                 'waiver requires clean unchanged implementation HEAD')
        _require(d.stage('simplify') and d.simplify_config()['enabled'], 'no enabled simplify method to waive')
        saved = _optional(d, 'simplify-screen')
        _require(saved is None or saved.get('action') == 'run', 'no required simplify pass to waive')
        # Archon-backed runs must be stopped. Standalone local artifact directories have no scheduler.
        if Path(identity['artifacts_dir']).parent.parts[-2:] == ('artifacts', 'runs'):
            resolve_run(run_id, allowed_statuses=('failed', 'paused', 'cancelled'))
        status = stage_status(d)
        blocker = status['active_blocker']
        _require(blocker is None or (blocker.get('module') == scope and blocker.get('stage') == 'modules.simplify'
                 and blocker.get('category') in ('environment_unavailable', 'missing_input')
                 and not blocker.get('decision_questions')), 'cannot waive an unresolved stage blocker')
        _require(status['context'] == args.context and status['simplify_screen']['action'] == 'run'
                 and status['observed_git'] == observed and status['active_module'] == scope,
                 'stale waiver context or no required pass; inspect stage-status')
        head = observed['head']
        _require(d.head() == head and not d.dirty() and _optional(d, 'stage-blocker') == blocker,
                 'scene changed while authorizing waiver')
        if saved is None:
            d.store('simplify-screen', status['simplify_screen'])
        waiver = dict(scope=scope, base=base, impl_head=head, head=head, status='skipped_by_human',
                      reason=_collapse(args.note), mode_used=None, authorized_by=args.authorized_by,
                      executed_by=args.executed_by, execution=args.execution)
        if prior is not None:
            _require(all(prior.get(k) == v for k, v in waiver.items()), 'cannot replace a prior simplify outcome')
        else:
            d.store('simplify', dict(waiver, context=args.context))
        d.file_for('stage-resume').unlink(missing_ok=True)
        clear_active_blocker(d, resolution='skipped_by_human', expected_stages=('modules.simplify',))
        d.store('verified', [scope, base, head])
        return dict(status='skipped_by_human', module=scope, head=head, base=base, next_step='modules.review_code')


def resume_stage_cli(d, argv):
    """Prepare an inspected resume or record an explicitly authorized waiver."""
    import argparse

    parser = argparse.ArgumentParser(prog='execute_plan.py resume-stage', allow_abbrev=False)
    parser.add_argument('--from', dest='resume_from', help='stage to resume from, e.g. impl_verified, simplify, simplify_verified')
    parser.add_argument('--note', help='operator note or recorded human decision')
    parser.add_argument('--skip-simplify', action='store_true', help='waive a required pass only on explicit human instruction')
    parser.add_argument('--context', help='current waiver digest from stage-status')
    parser.add_argument('--authorized-by', help='human who explicitly authorized the waiver')
    parser.add_argument('--executed-by', help='distinct agent executing on behalf of the named human')
    args = parser.parse_args(argv)
    if args.skip_simplify:
        return _waive_simplify(d, args)
    _require(args.context is None and args.authorized_by is None and args.executed_by is None,
             'waiver attribution and context require --skip-simplify')
    return prepare_stage_resume(d, resume_from=args.resume_from, note=args.note)


def resume_prompt_note(checkpoint):
    """Concise instruction for agents resuming from a preserved scene."""
    if not isinstance(checkpoint, dict):
        return ''
    parts = [
        'Resume context: an earlier attempt stopped and the operator inspected the scene.',
        f'Observed HEAD={checkpoint["head"][:12]} (commits_ahead={checkpoint["commits_ahead"]}, '
        f'dirty={"yes" if checkpoint["dirty"] else "no"}).',
        'Inspect existing commits and working-tree edits first; preserve valid prior work and continue from the first unverified step without overwriting or discarding existing changes.',
    ]
    if checkpoint.get('changed_paths'):
        parts.append('Preserved paths: ' + ', '.join(checkpoint['changed_paths']) + '.')
    prior = checkpoint.get('prior_blocker')
    if isinstance(prior, dict) and prior.get('reason'):
        parts.append(f'Prior blocker ({prior.get("category")}): {prior["reason"]}.')
    if checkpoint.get('note'):
        parts.append(f'Operator note / decision: {checkpoint["note"]}.')
    return '\n' + ' '.join(parts)
