"""Read-only run watcher and stop-triage helper for detached execute-plan runs."""
import argparse
import errno
import json
import os
from pathlib import Path
import re
import stat
import subprocess

from acceptance_cli import GIT_OVERRIDES, REV_RE, absolute, git_path, require, validate_run_uuid
import linked_run as lr
import review_fixes as rf
import recovery_policy as rp


_RECONCILE_STAGES = frozenset({
    'start_reconcile', 'resume_reconcile', 'impl_reconcile_method',
    'impl_reconcile', 'impl_reconcile_verified', 'impl_done',
})
_SIMPLIFY_STAGES = frozenset({
    'simplify', 'simplify_verified', 'simplify_method', 'simplify_route', 'simplify_skipped',
    *rp.ADOPTED_SIMPLIFY_NODES, 'reuse_impl_verified',
})
_MODULE_RESUME_STAGES = frozenset({
    'impl_verified', *_RECONCILE_STAGES, *_SIMPLIFY_STAGES,
    'implement', 'verified', 'fix_code', 'fix_verified', 'code_review', 'code_commit', 'code_action', 'code_receipt',
})
_FIX_RESUME_STAGES = frozenset({
    'fix_code', 'fix_verified', 'code_review', 'code_commit', 'code_action', 'code_receipt',
})

_STAGE_COMPATIBILITY = {
    'implement': frozenset({'implement', 'verified', 'impl_verified'}),
    'impl_verified': frozenset({'implement', 'impl_verified'}),
    **{leaf: _RECONCILE_STAGES | frozenset({'implement', 'impl_verified'}) for leaf in _RECONCILE_STAGES},
    **{leaf: _SIMPLIFY_STAGES for leaf in _SIMPLIFY_STAGES},
    'verified': frozenset({'implement', 'verified'}),
    'module': _MODULE_RESUME_STAGES,
    'implementation_route': _MODULE_RESUME_STAGES,
    'reuse_verified': _MODULE_RESUME_STAGES,
    'fix_code': frozenset({'fix_code', 'fix_verified'}),
    'fix_verified': frozenset({'fix_code', 'fix_verified', 'code_review', 'code_receipt'}),
    'code_route': _FIX_RESUME_STAGES,
    'review_method': _FIX_RESUME_STAGES,
    'fix_method': _FIX_RESUME_STAGES,
    'code_receipt': frozenset({'code_review', 'code_receipt'}),
    'code_commit': frozenset({'code_commit', 'verified', 'fix_code', 'fix_verified', 'code_review', 'code_receipt'}),
    'code_action': frozenset({'code_action', 'code_commit', 'verified', 'fix_code', 'fix_verified', 'code_review', 'code_receipt'}),
    'final_scope': _FIX_RESUME_STAGES | frozenset({'final_review'}),
    'plan_route': frozenset({'plan_review', 'plan_receipt', 'plan_commit'}),
    'plan_method': frozenset({'plan_review', 'plan_receipt'}),
    'plan_receipt': frozenset({'plan_review', 'plan_receipt'}),
    **dict.fromkeys(('size_modules', 'partition', 'sizing_base', 'sizing_route', 'sizing_context'),
                    frozenset({'size_modules', 'partition'})),
}

_DRIVER_BLOCKER_GATED_LEAVES = frozenset({
    'impl_verified', 'start_reconcile', 'resume_reconcile', 'impl_reconcile_method', 'impl_reconcile_verified', 'impl_done',
    'reuse_impl_verified', 'simplify_route', 'simplify_method', 'simplify_skipped', 'simplify_verified',
    'adopted_simplify_route', 'adopted_simplify_method', 'adopted_simplify_skipped', 'adopted_simplify_verified',
    'verified', 'fix_verified', 'module', 'implementation_route', 'reuse_verified',
    'code_route', 'review_method', 'fix_method', 'final_scope', 'sizing_base', 'sizing_route', 'sizing_context', 'partition',
    'plan_route', 'plan_method', 'plan_receipt', 'code_receipt', 'adoption_verified',
})
_AGENT_BLOCKER_LEAVES = frozenset({
    'plan_review', 'simplify', 'adopted_simplify', 'implement', 'impl_reconcile', 'fix_code', 'code_review', 'size_modules',
})

_PLAN_RECOVERY_LEAVES = rp.PLAN_RECOVERY_LEAVES
_CODE_RECOVERY_LEAVES = rp.CODE_RECOVERY_LEAVES
_ACTIVE_STATUSES = rp.ACTIVE_STATUSES
_ERROR_MAX_CHARS = 1200
_SUMMARY_STR_MAX_CHARS = 600
_SUMMARY_LIST_MAX_ITEMS = 50
_DECISION_MAX_CHARS = 4000
_DECISION_MAX_ITEMS = 50
_MAX_ARTIFACT_BYTES = 2 * 1024 * 1024  # 2 MiB safety cap per artifact
_MAX_TIMEOUT_SECONDS = 2_000_000  # Avoid 32-bit JS timer overflow in Archon
_WAIT_GRACE_SECONDS = 30


def _archon_env():
    env = dict(os.environ)
    env.setdefault('ARCHON_TELEMETRY_DISABLED', '1')
    return env


def _archon_json(*args):
    try:
        proc = subprocess.run(
            ['archon', *args, '--json'],
            capture_output=True, text=True, timeout=30, env=_archon_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError('Archon lookup timed out; check the run status before retrying') from exc
    require(proc.returncode == 0, proc.stderr.strip() or proc.stdout.strip() or 'Archon lookup failed')
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f'Archon returned invalid JSON: {exc}') from exc
    require(isinstance(data, dict), 'Archon returned unexpected non-object JSON')
    return data


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _as_list(value):
    return value if isinstance(value, list) else []


_leaf_node = rp.leaf_node
_stage_namespace = rp.stage_namespace


def _nonempty_strings(items, *, max_items=None, max_chars=None):
    """Return exact strings from a list whose stripped text is non-empty.

    Preserves internal/surrounding whitespace verbatim so Decision lines can copy
    each reported question exactly.
    """
    if not isinstance(items, list):
        return []
    out = []
    for item in items:
        if isinstance(item, str) and item.strip():
            if max_chars is not None and len(item) > max_chars:
                out.append(item[:max_chars - 1] + '…')
            else:
                out.append(item)
            if max_items is not None and len(out) >= max_items:
                break
    return out


def _trim_text(text, limit=_ERROR_MAX_CHARS):
    if not isinstance(text, str):
        return ''
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit - 1] + '…'


def _bound_value(value, *, depth=0):
    if depth >= 4:
        return _trim_text(str(value), _SUMMARY_STR_MAX_CHARS)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _trim_text(value, _SUMMARY_STR_MAX_CHARS)
    if isinstance(value, list):
        return [_bound_value(v, depth=depth + 1) for v in value[:_SUMMARY_LIST_MAX_ITEMS]]
    if isinstance(value, dict):
        out = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _SUMMARY_LIST_MAX_ITEMS:
                break
            out[_trim_text(str(k), 120)] = _bound_value(v, depth=depth + 1)
        return out
    return _trim_text(str(value), _SUMMARY_STR_MAX_CHARS)


def _read_worktree_ref(working_path):
    """Return (branch_or_None, head_sha_or_None, worktree_missing_bool) without acquiring optional Git locks."""
    if not isinstance(working_path, str) or not working_path.strip():
        return None, None, True
    path = Path(working_path)
    if not path.is_absolute():
        return None, None, True
    try:
        if path.is_symlink() or not path.is_dir():
            return None, None, True
        resolved = path.resolve()
        top = subprocess.run(
            ['git', '--no-optional-locks', '-C', str(resolved), 'rev-parse', '--path-format=absolute', '--show-toplevel'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10,
        )
        if top.returncode != 0 or Path(top.stdout.rstrip('\n')).resolve() != resolved:
            return None, None, True
        res = subprocess.run(
            ['git', '--no-optional-locks', '-C', str(resolved), 'rev-parse', '--abbrev-ref', 'HEAD'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10,
        )
        head_res = subprocess.run(
            ['git', '--no-optional-locks', '-C', str(resolved), 'rev-parse', 'HEAD'],
            capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None, True
    if res.returncode != 0:
        return None, None, True
    branch = res.stdout.strip()
    head_raw = head_res.stdout.strip() if head_res.returncode == 0 else ''
    head_sha = head_raw if REV_RE.fullmatch(head_raw) else None
    return (branch or None), head_sha, False


def _read_branch(working_path):
    """Return (branch_or_None, worktree_missing_bool) without acquiring optional Git locks."""
    branch, _, missing = _read_worktree_ref(working_path)
    return branch, missing


def _artifact_exists(dir_fd, filename):
    if dir_fd is None:
        return False
    try:
        os.lstat(filename, dir_fd=dir_fd)
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return True


def _open_artifacts_dir_fd(run_id, run, record):
    """Resolve and pin `<output_root>/artifacts/runs/<run_id>` via step-by-step O_NOFOLLOW open.

    Returns (artifacts_dir_Path_or_None, dir_fd_or_None). Caller owns closing dir_fd.
    """
    output_root = run.get('output_root')
    if not isinstance(output_root, str) or not Path(output_root).is_absolute():
        return None, None
    root = absolute(output_root)
    expected = root / 'artifacts' / 'runs' / run_id
    if isinstance(record, dict):
        rec_artifacts = record.get('artifacts')
        if rec_artifacts is not None:
            require(isinstance(rec_artifacts, dict), 'invalid Archon terminal_record.artifacts')
            rec_root = rec_artifacts.get('root')
            if rec_root is not None:
                require(absolute(rec_root) == expected, 'run artifact root mismatch')

    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    cur_fd = None
    try:
        cur_fd = os.open(str(root), os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
        for part in ('artifacts', 'runs', run_id):
            try:
                nxt_fd = os.open(part, dir_flags, dir_fd=cur_fd)
            except FileNotFoundError:
                return None, None
            except OSError as exc:
                err_no = getattr(exc, 'errno', None)
                if err_no == errno.ELOOP:
                    raise ValueError('run artifact root must not traverse symlinks') from exc
                if err_no == errno.ENOTDIR:
                    try:
                        if stat.S_ISLNK(os.lstat(part, dir_fd=cur_fd).st_mode):
                            raise ValueError('run artifact root must not traverse symlinks') from exc
                    except OSError:
                        pass
                    raise ValueError('run artifact root component is not a directory') from exc
                raise ValueError(f'unable to open run artifact root: {exc}') from exc
            os.close(cur_fd)
            cur_fd = nxt_fd
        pinned_fd = cur_fd
        cur_fd = None
        return expected, pinned_fd
    except FileNotFoundError:
        return None, None
    finally:
        if cur_fd is not None:
            try:
                os.close(cur_fd)
            except OSError:
                pass


def _read_artifact_json(dir_fd, filename, errors):
    """Read a regular JSON object artifact safely from a pinned dir_fd using O_NOFOLLOW + O_NONBLOCK."""
    if dir_fd is None:
        return None
    file_flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = None
    try:
        try:
            fd = os.open(filename, file_flags, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            errors.append(f'{filename}: non-regular artifact refused')
            return None
        if st.st_size > _MAX_ARTIFACT_BYTES:
            errors.append(f'{filename}: artifact exceeds {_MAX_ARTIFACT_BYTES} byte limit')
            return None
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_ARTIFACT_BYTES:
                errors.append(f'{filename}: artifact exceeds {_MAX_ARTIFACT_BYTES} byte limit')
                return None
            chunks.append(chunk)
        raw = b''.join(chunks).decode('utf-8')
        data = json.loads(raw)
    except OSError as exc:
        if getattr(exc, 'errno', None) == errno.ELOOP:
            errors.append(f'{filename}: symlinked artifact refused')
        else:
            errors.append(f'{filename}: unreadable artifact ({exc})')
        return None
    except (ValueError, RecursionError) as exc:
        errors.append(f'{filename}: unreadable JSON ({exc})')
        return None
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    if not isinstance(data, dict):
        errors.append(f'{filename}: expected JSON object')
        return None
    return data


def extract_failure(record):
    if not isinstance(record, dict):
        return None, '', None
    nodes = [n for n in _as_list(record.get('nodes')) if isinstance(n, dict)]
    failed = [n for n in nodes if n.get('state') == 'failed']
    stuck_node = record.get('first_failed_node')
    if not isinstance(stuck_node, str) or not stuck_node.strip():
        leaf_failed = [n for n in failed if n.get('failure_kind') != 'child_failed']
        chosen = leaf_failed[0] if leaf_failed else (failed[0] if failed else None)
        stuck_node = chosen.get('node_id') if isinstance(chosen, dict) and isinstance(chosen.get('node_id'), str) else None
    node_error = ''
    failure_kind = None
    if stuck_node:
        for node in failed:
            if node.get('node_id') == stuck_node:
                if isinstance(node.get('error'), str):
                    node_error = node['error']
                if isinstance(node.get('failure_kind'), str):
                    failure_kind = node['failure_kind']
                break
    if not node_error and failed:
        for node in failed:
            if node.get('failure_kind') != 'child_failed' and isinstance(node.get('error'), str) and node['error'].strip():
                node_error = node['error']
                if failure_kind is None and isinstance(node.get('failure_kind'), str):
                    failure_kind = node['failure_kind']
                break
    if not node_error:
        top_err = record.get('error')
        if isinstance(top_err, str) and top_err.strip():
            node_error = top_err
    return stuck_node, node_error, failure_kind


def _has_recovery_error_marker(node_error):
    return (
        ('; recovery: ' in node_error and 'execute-plan-recovery.json' in node_error)
        or 'blocked review: inspect recovery artifact' in node_error
        or 'review inputs changed; repeat recovery review' in node_error
    )


def recovery_applies(stuck_node, node_error, recovery):
    if not isinstance(recovery, dict):
        return False
    kind = recovery.get('kind')
    leaf = _leaf_node(stuck_node)
    stuck_ns = _stage_namespace(stuck_node)
    if kind == 'plan':
        if leaf not in _PLAN_RECOVERY_LEAVES:
            return False
        if stuck_ns is not None and stuck_ns != 'review_plan':
            return False
    elif kind == 'code':
        if leaf not in _CODE_RECOVERY_LEAVES:
            return False
        if stuck_ns == 'review_plan':
            return False
    else:
        return False
    return _has_recovery_error_marker(node_error)


cooccurring_recovery_applies = rp.cooccurring_recovery_applies
_cooccurring_recovery_applies = rp.cooccurring_recovery_applies
review_blocker_allows_direct_switch = rp.review_blocker_allows_direct_switch
_active_rework_fix_applies = rp.active_rework_fix_applies
_PLAN_RECEIPT_STAGES = rp.PLAN_RECEIPT_STAGES
_PLAN_REVIEW_STAGES = rp.PLAN_REVIEW_STAGES
_CODE_RECEIPT_STAGES = rp.CODE_RECEIPT_STAGES
_CODE_REVIEW_STAGES = rp.CODE_REVIEW_STAGES


def stage_blocker_applies(stuck_node, node_error, active, current_scope=None, *, artifacts_dir=None):
    if not isinstance(active, dict):
        return False
    stage = active.get('stage')
    if not isinstance(stage, str) or not stage.strip():
        return False
    leaf = _leaf_node(stuck_node)
    if leaf is None:
        return False
    stage_ns = _stage_namespace(stage)
    stuck_ns = _stage_namespace(stuck_node)
    if stage_ns is not None and stuck_ns is not None and stage_ns != stuck_ns:
        return False
    stage_leaf = _leaf_node(stage)
    allowed = _STAGE_COMPATIBILITY.get(leaf)
    if allowed is not None:
        if stage_leaf not in allowed:
            return False
    elif stage_leaf != leaf:
        return False

    # Isolate module/final blockers across module boundaries so an older module's blocker
    # cannot leak into a later module's failure (and final_scope runs before scope.json updates).
    blocker_module = active.get('module')
    if isinstance(blocker_module, str) and blocker_module.strip():
        if stuck_ns == 'final_review':
            if blocker_module != 'final-plan':
                return False
        elif stuck_ns == 'modules':
            if blocker_module in ('partition', 'plan', 'final-plan'):
                return False
            if isinstance(current_scope, str) and current_scope.strip() and blocker_module != current_scope:
                return False
        elif stuck_ns == 'review_plan':
            if blocker_module != 'plan':
                return False

    # Driver-gated bash nodes always embed diagnostics=<path> or execute-plan-stage-blocker.json
    # when stopping due to a stage blocker; requiring that marker prevents an unrelated Git/branch
    # crash from resurfacing an older human_decision_required blocker.
    has_marker = 'execute-plan-stage-blocker.json' in node_error or 'diagnostics=' in node_error
    if leaf == stage == 'adoption_verified' and active.get('category') == 'missing_input':
        from adoption_evidence import receipt_blocker_matches
        return artifacts_dir is not None and receipt_blocker_matches(active, node_error, artifacts_dir)
    if leaf in _DRIVER_BLOCKER_GATED_LEAVES:
        return has_marker
    if leaf in ('code_commit', 'code_action'):
        # finish() records verification_failed / environment_unavailable without adding diagnostics=
        # to the re-raised CalledProcessError/OSError; never promote stale human_decision_required here.
        if has_marker:
            return True
        return active.get('category') in ('verification_failed', 'environment_unavailable')
    if leaf in _AGENT_BLOCKER_LEAVES:
        return True
    return False


def _recovery_summary(recovery):
    report = recovery.get('report')
    out = {
        'kind': _bound_value(recovery.get('kind')),
        'scope': _bound_value(recovery.get('scope')),
        'reason': _bound_value(recovery.get('reason')),
        'has_report': isinstance(report, dict),
        'missing_tasks': [],
        'prerequisites': [],
        'blockers': [],
        'findings': [],
        'findings_count': 0,
    }
    if isinstance(report, dict):
        out['missing_tasks'] = _nonempty_strings(report.get('missing_tasks'), max_items=_SUMMARY_LIST_MAX_ITEMS, max_chars=_SUMMARY_STR_MAX_CHARS)
        out['prerequisites'] = _nonempty_strings(report.get('prerequisites'), max_items=_SUMMARY_LIST_MAX_ITEMS, max_chars=_SUMMARY_STR_MAX_CHARS)
        out['blockers'] = _nonempty_strings(report.get('blockers'), max_items=_SUMMARY_LIST_MAX_ITEMS, max_chars=_SUMMARY_STR_MAX_CHARS)
        findings = _as_list(report.get('findings'))
        out['findings'] = _bound_value(findings)
        out['findings_count'] = len(findings)
        if 'coverage_complete' in report and isinstance(report.get('coverage_complete'), bool):
            out['coverage_complete'] = report['coverage_complete']
        if isinstance(report.get('external_review'), dict):
            out['external_review'] = _bound_value(report['external_review'])
        if isinstance(report.get('artifact_failure'), dict):
            out['artifact_failure_class'] = _bound_value(report['artifact_failure'].get('failure_class'))
    return out


def _stage_blocker_summary(active):
    return {
        'stage': _bound_value(active.get('stage')),
        'module': _bound_value(active.get('module')),
        'attempt': active.get('attempt') if type(active.get('attempt')) is int else None,
        'category': _bound_value(active.get('category')),
        'category_label': _bound_value(active.get('category_label')),
        'reason': _bound_value(active.get('reason')),
        'unblock_condition': _bound_value(active.get('unblock_condition')),
        'resume_from': _bound_value(active.get('resume_from')),
        'retry_policy': _bound_value(active.get('retry_policy')),
        'observed_git': _bound_value(active.get('observed_git')),
        'evidence_file': _bound_value(active.get('evidence_file')),
    }


def _attention_recovery_options(run_id, status, attention):
    plan = rp.evaluate_attention_plan(status, attention)
    if plan.kind == 'usage_limit':
        prefix = (
            f'first pause or stop the active run (e.g. `archon workflow pause {run_id}` or `archon workflow cancel {run_id}`), then '
            if plan.switch_eligibility == 'after_pause' else ''
        )
        return [
            f'Run `{run_id}` hit a provider usage limit while `{plan.status}`. Check `resumeAt` in `archon workflow attention {run_id}` and wait/resume once quota resets (re-attaching a listener if detached).',
            (
                f'Or, with explicit human authorization, {prefix}preview and execute a provider/model switch for remaining work using '
                f'`switch-context --run {run_id} --provider <provider> --model <model> --effort <effort> --scope remaining` '
                f'followed by `switch-provider --run {run_id} --context <token> ...` (then attach `watch-run` to the new child run-id).'
            ),
        ]
    return [
        f'Run `{run_id}` needs attention (`{plan.kind}`) while `{plan.status}`. Inspect `archon workflow attention {run_id}` / `archon workflow logs {run_id}` and resolve (for example `archon workflow answer {run_id}`, `archon workflow respond {run_id}`, or `archon workflow end-turn {run_id}`) before re-attaching a listener.',
    ]


def _is_quota_failure(node_error, *, recovery_active=None, stage_blocker_active=None):
    return lr.is_quota_failure(
        node_error,
        recovery=recovery_active,
        stage_blocker=stage_blocker_active,
    )


def _render_switch_followup(plan, switch_cmd, reason_phrase):
    target = 'plan_review' if plan.kind == 'plan' else 'review'
    tail = switch_cmd[0].lower() + switch_cmd[1:]
    if plan.switch_eligibility == 'after_resume_stage':
        return f'Or, after running `resume-stage --from {target}` to {reason_phrase}, {tail}'
    if plan.switch_eligibility == 'after_supply_review':
        return f'Or, after supplying a fresh complete report via `recovery-context` + `supply-review` to {reason_phrase}, {tail}'
    if plan.switch_eligibility == 'after_supply_and_resume':
        return (
            f'Or, after supplying a fresh complete report via `recovery-context` + `supply-review` and running '
            f'`resume-stage --from {target}` to {reason_phrase}, {tail}'
        )
    return None


def _render_plan_recovery(run_id, stuck_node, plan, switch_cmd, resume_opt):
    accept_opt = (
        'Or, with explicit human authorization to accept the draft and risks, run acceptance-context + accept-plan (do not run `resume-stage` after `accept-plan`).'
        if plan.accept_plan_allowed else None
    )
    accept_clause = ' (or acceptance-context + accept-plan with explicit human authorization)' if plan.accept_plan_allowed else ''
    if plan.stale_replacement:
        tail = ' or running acceptance-context' if plan.accept_plan_allowed else ''
        step = f'The replacement is stale. Capture a new recovery-context token and supply a fresh complete report via supply-review before resuming{tail}.'
        if plan.has_decisions:
            step += ' Ask the human the exact pending questions in decisions and record each answer in the plan draft as `Decision: <question> => <chosen behavior>` before repeating the review.'
        if plan.blocker_needs_resume:
            step += (
                ' Then run `resume-stage --from plan_review --note "<decision>"` to clear the pending stage blocker.'
                if plan.has_decisions else ' Then run `resume-stage --from plan_review` to clear the pending stage blocker.'
            )
        opts = [step, resume_opt]
        if plan.switch_eligibility == 'direct':
            opts.insert(0, switch_cmd)
        elif plan.switch_eligibility == 'forbidden_dirty_plan':
            opts.insert(0, 'The plan worktree has uncommitted plan draft changes; inspect/reconcile the draft before switching provider.')
        else:
            phrase = 'clear the pending stage blocker' if plan.blocker_needs_resume else 'resolve the stopped recovery review'
            followup = _render_switch_followup(plan, switch_cmd, phrase)
            if followup:
                opts.insert(-1, followup)
        return opts

    if plan.has_decisions:
        if plan.blocker_needs_resume:
            opts = ['Ask the human the exact pending questions in decisions, record each answer in the plan draft as `Decision: <question> => <chosen behavior>`, run recovery-context + supply-review, then run `resume-stage --from plan_review --note "<decision>"` to clear the pending stage blocker.']
            if plan.accept_plan_allowed:
                if plan.has_valid_replacement:
                    opts.append('Or, after recording each pending answer in the plan draft as `Decision: <question> => <chosen behavior>`, refresh the supplied replacement via recovery-context + supply-review, and with explicit human authorization to accept the draft and risks, run acceptance-context + accept-plan (do not run `resume-stage` after `accept-plan`; workflow resume clears the plan blocker and commits the acceptance).')
                else:
                    opts.append('Or, after recording each pending answer in the plan draft as `Decision: <question> => <chosen behavior>` and with explicit human authorization to accept the draft and risks, run acceptance-context + accept-plan (do not run `resume-stage` after `accept-plan`; workflow resume clears the plan blocker and commits the acceptance).')
            return [*opts, resume_opt]
        if plan.has_valid_replacement and plan.accept_plan_allowed:
            return [
                'Ask the human the exact pending questions in decisions, record each answer in the plan draft as `Decision: <question> => <chosen behavior>`, then run recovery-context + supply-review (and, if accepting the draft and risks with explicit human authorization instead of resuming review, run acceptance-context + accept-plan after refreshing the supplied replacement).',
                resume_opt,
            ]
        return [f'Ask the human the exact pending questions in decisions, record each answer in the plan draft as `Decision: <question> => <chosen behavior>`, then run recovery-context + supply-review{accept_clause}.', resume_opt]

    if plan.blocker_has_instructions or plan.non_receipt_blocker_needs_resume:
        phrase = 'carry forward the recorded decision and clear the stage blocker' if plan.blocker_has_instructions else 'clear the pending stage blocker'
        primary = (
            f'A replacement review is already recorded; run `resume-stage --from plan_review` to {phrase}.'
            if plan.has_valid_replacement else
            f'Inspect execute-plan-recovery.json, resolve prerequisites/missing review coverage, run recovery-context + supply-review, then run `resume-stage --from plan_review` to {phrase}.'
        )
        opts = [primary] + ([accept_opt] if accept_opt else []) + [resume_opt]
        if plan.switch_eligibility == 'direct':
            opts.insert(0, switch_cmd)
        elif plan.switch_eligibility == 'forbidden_dirty_plan':
            opts.insert(
                0,
                'Provider quota appears exhausted with uncommitted plan draft changes; inspect/reconcile the draft before switching provider (do not discard work or blindly retry the exhausted subscription).',
            )
        else:
            followup = _render_switch_followup(plan, switch_cmd, phrase)
            if followup:
                opts.insert(-1, followup)
        return opts

    if plan.is_quota:
        if plan.switch_eligibility == 'direct':
            return [
                f'Provider quota appears exhausted during blocked plan review at `{stuck_node or "unknown"}`. Do not blindly retry the exhausted subscription or switch models without authorization.',
                switch_cmd,
                f'Or once quota resets / alternative review evidence is gathered, inspect execute-plan-recovery.json and run recovery-context + supply-review{accept_clause}.',
            ]
        if plan.blocker_dirty:
            return [
                f'Provider quota appears exhausted during blocked plan review at `{stuck_node or "unknown"}` with uncommitted plan draft changes. Inspect/reconcile the draft before switching provider (do not discard work or blindly retry the exhausted subscription).',
                f'Once quota resets / alternative review evidence is gathered, inspect execute-plan-recovery.json and run recovery-context + supply-review{accept_clause}.',
            ]
        followup = _render_switch_followup(plan, switch_cmd, 'clear the pending stage blocker')
        return [
            f'Provider quota appears exhausted during blocked plan review at `{stuck_node or "unknown"}`. Do not blindly retry the exhausted subscription or switch models without authorization.',
            f'Once quota resets / alternative review evidence is gathered, inspect execute-plan-recovery.json and run recovery-context + supply-review{accept_clause}.',
            *([followup] if followup else []),
        ]

    return [
        f'Inspect execute-plan-recovery.json, resolve prerequisites/missing review coverage, run recovery-context + supply-review{accept_clause}.',
        resume_opt,
    ]


def _render_code_recovery(run_id, stuck_node, plan, switch_cmd, resume_opt):
    clean_prefix = (
        'The reviewed code worktree is dirty; inspect and clean unexpected edits first (code review must run on a clean checkout).'
        if plan.blocker_dirty else 'Keep the reviewed code worktree clean/read-only.'
    )
    stale_notice = (
        'The replacement is stale. Capture a new recovery-context token. For the CE adapter run '
        'fresh-review-artifacts <token>, then recapture the token before review. Otherwise repeat the '
        'configured review. Use supply-review with the new complete report.'
    )
    if plan.has_decisions:
        if plan.blocker_needs_resume:
            return [
                f'{clean_prefix} Ask the human the exact pending questions in decisions, run recovery-context + supply-review to resolve the blocked review receipt, AND run `resume-stage --from review --note "<decision>"` to record the decision and clear the stage blocker.',
                resume_opt,
            ]
        return [
            f'{clean_prefix} Ask the human the exact pending questions in decisions, record any required code changes as findings in a fresh complete recovery review (never editing code or the approved plan during code review), then run recovery-context + supply-review.',
            resume_opt,
        ]

    def _recorded_replacement_msg(phrase):
        if plan.blocker_verification_failed:
            return (
                f'A replacement review is already recorded, but verification failed: restore the environment and run '
                f'`resume-stage --from review` to {phrase} for transient check failures, or capture '
                f'`recovery-context` and run `supply-review` with a findings report (then `resume-stage --from review`) '
                f'so code review routes the defect to fix_code.'
            )
        return f'A replacement review is already recorded; run `resume-stage --from review` to {phrase}.'

    if plan.blocker_has_instructions:
        phrase = 'carry forward the recorded decision and clear the stage blocker'
        if plan.stale_replacement:
            primary = f'{clean_prefix} {stale_notice} Then run `resume-stage --from review` to {phrase}.'
        elif plan.has_valid_replacement:
            primary = f'{clean_prefix} {_recorded_replacement_msg(phrase)}'
        else:
            primary = f'{clean_prefix} Inspect execute-plan-recovery.json, run recovery-context + supply-review, then run `resume-stage --from review` to {phrase}.'
        if plan.switch_eligibility == 'after_clean_worktree':
            hdr = (
                f'Provider quota appears exhausted during blocked review at `{stuck_node or "unknown"}`. '
                'Do not blindly retry the exhausted subscription or switch models without authorization.'
            )
            return [
                hdr,
                primary,
                f'Once the worktree is clean and `resume-stage --from review` has cleared the stage blocker, either resume with `archon workflow resume {run_id}` once quota resets or, with explicit human authorization, switch provider via `switch-context` + `switch-provider`.',
            ]
        opts = [primary, resume_opt]
        if plan.switch_eligibility == 'direct':
            opts.insert(0, switch_cmd)
        else:
            followup = _render_switch_followup(plan, switch_cmd, phrase)
            if followup:
                opts.insert(-1, followup)
        return opts

    if plan.is_quota:
        hdr = (
            f'Provider quota appears exhausted during blocked review at `{stuck_node or "unknown"}`. '
            'Do not blindly retry the exhausted subscription or switch models without authorization.'
        )
        if plan.switch_eligibility == 'after_clean_worktree':
            if plan.stale_replacement:
                tail = ' Then, once clean, run `resume-stage --from review` to clear the pending stage blocker.' if plan.non_receipt_blocker_needs_resume else ''
                detail = f'{clean_prefix} {stale_notice}{tail}'
            else:
                detail = f'{clean_prefix} Once clean, run `resume-stage --from review` (after `recovery-context` + `supply-review` if no valid replacement exists) before resuming or switching provider.'
            return [hdr, detail]
        if plan.switch_eligibility == 'direct':
            if plan.stale_replacement:
                fb = f'Or once quota resets / alternative review evidence is gathered: {stale_notice}'
                if plan.non_receipt_blocker_needs_resume:
                    fb += ' Then run `resume-stage --from review` to clear the pending stage blocker.'
            elif plan.non_receipt_blocker_needs_resume:
                fb = (
                    f'Or once quota resets, a replacement review is already recorded; run `resume-stage --from review` to clear the pending stage blocker and resume with `archon workflow resume {run_id}`.'
                    if plan.has_valid_replacement else
                    'Or once quota resets / alternative review evidence is gathered, inspect execute-plan-recovery.json, run recovery-context + supply-review, then run `resume-stage --from review` to clear the pending stage blocker.'
                )
            else:
                fb = 'Or once quota resets / alternative review evidence is gathered, inspect execute-plan-recovery.json and run recovery-context + supply-review.'
            return [hdr, switch_cmd, fb]
        phrase = 'clear the pending stage blocker' if plan.blocker_needs_resume else 'resolve the stopped recovery review'
        if plan.stale_replacement:
            primary = f'{stale_notice} Then run `resume-stage --from review` to clear the pending stage blocker.' if plan.blocker_needs_resume else stale_notice
        elif plan.has_valid_replacement:
            primary = _recorded_replacement_msg('clear the pending stage blocker before resuming')
        else:
            primary = 'Once quota resets or alternative review evidence is gathered, inspect execute-plan-recovery.json, run recovery-context + supply-review, then run `resume-stage --from review` to clear the pending stage blocker.'
        followup = _render_switch_followup(plan, switch_cmd, phrase)
        return [hdr, primary, *([followup] if followup else [])]

    if plan.non_receipt_blocker_needs_resume and plan.has_valid_replacement:
        return [
            f'{clean_prefix} {_recorded_replacement_msg("clear the pending stage blocker before resuming")}',
            resume_opt,
        ]
    if plan.has_valid_replacement:
        return [
            f'{clean_prefix} A replacement review is already recorded; resume the run to apply it.',
            resume_opt,
        ]

    if plan.stale_replacement:
        opts = [stale_notice]
    elif plan.ce_artifact_action == 'resume_artifacts':
        opts = [
            'Resolve prerequisites, then use recovery-context and resume-review-artifacts <token> for CE to verify retained evidence and recover only missing reviewers. Use supply-review only with a complete report.',
            f'Resume the same run with `archon workflow resume {run_id}` after the replacement passes.',
        ]
    elif plan.ce_artifact_action == 'fresh_ce_run':
        opts = ['Capture the current recovery-context token. Finish the fresh CE review; use record-review-failure for another delivery failure or supply-review for a complete report.']
    elif plan.ce_artifact_action == 'fresh_artifacts':
        opts = ['Resolve prerequisites and capture a recovery-context token. For CE run fresh-review-artifacts <token>, then recapture the token before review. Otherwise repeat the configured review. Use supply-review only with a complete report.']
    else:
        opts = ['Inspect execute-plan-recovery.json, resolve prerequisites/missing review coverage, run recovery-context + supply-review.', resume_opt]

    if plan.blocker_dirty:
        opts[0] = f'{clean_prefix} {opts[0]}'

    if plan.non_receipt_blocker_needs_resume:
        note = 'After `supply-review`, also run `resume-stage --from review` to clear the pending stage blocker before resuming.'
        if opts[-1].startswith('Resume the same run with `archon workflow resume'):
            return [*opts[:-1], note, opts[-1]]
        return [*opts, note]
    return opts


def _render_recovery_plan(run_id, stuck_node, plan):
    switch_cmd = (
        f'With explicit human authorization, run `switch-context --run {run_id} '
        '--provider <provider> --model <model> --effort <effort> --scope remaining` and '
        f'`switch-provider --run {run_id} --context <token> ...` (then attach `watch-run` to the new child run-id).'
    )
    resume_opt = f'Resume the same run with `archon workflow resume {run_id}` and re-attach a completion listener if running in the background.'
    node = stuck_node or 'unknown'

    if plan.pending_commit_state in ('prepared_replay', 'hook_or_drift'):
        if plan.pending_commit_state == 'prepared_replay':
            if plan.is_quota:
                opts = [
                    f'Provider quota appears exhausted at `{node}` while a prepared commit intent is pending. Preserve the index and journals without cleaning/discarding edits or running `resume-stage` or switching provider (provider switching is forbidden while a commit intent is pending).',
                    f'Replay the prepared commit directly with `archon workflow resume {run_id}` (and inspect `stage-status` afterwards before considering any provider switch).',
                ]
            else:
                opts = [
                    f'A prepared commit intent is pending at `{node}`. Preserve the index and journals without cleaning/discarding edits or running `resume-stage`.',
                    f'Replay the prepared commit directly with `archon workflow resume {run_id}` and re-attach a completion listener if running in the background.',
                ]
        else:
            if plan.is_quota:
                opts = [
                    f'Provider quota appears exhausted at `{node}` while a pending/hook-uncertain or drifted commit intent is present. Preserve the index and journals without cleaning/discarding edits or running `resume-stage` or switching provider (provider switching is forbidden while a commit intent is pending).',
                    f'Inspect `git status` and `stage-status` and follow the recorded unblock_condition to resolve the pending commit outcome before resuming `{run_id}` or switching provider.',
                ]
            else:
                opts = [
                    f'A pending/hook-uncertain or drifted commit intent is present at `{node}`. Preserve the index and journals without cleaning/discarding edits or running `resume-stage`.',
                    f'Inspect `git status` and `stage-status` and follow the recorded unblock_condition before resuming `{run_id}` with `archon workflow resume {run_id}`.',
                ]
        if plan.has_decisions:
            opts.append('After resolving the pending commit intent, ask the human the exact pending questions in decisions.')
        return opts

    if plan.mode == 'plan_recovery':
        return _render_plan_recovery(run_id, stuck_node, plan, switch_cmd, resume_opt)
    if plan.mode == 'code_recovery':
        return _render_code_recovery(run_id, stuck_node, plan, switch_cmd, resume_opt)
    if plan.mode == 'stage_blocker':
        if plan.has_decisions:
            if plan.blocker_readonly_dirty:
                return ['Inspect and clean/restore unexpected edits in the read-only worktree first (via `stage-status`), ask the human the exact questions in decisions, then run `resume-stage --note "<decision>"`.', resume_opt]
            return ['Inspect the worktree with `stage-status`, ask the human the exact questions in decisions, then run `resume-stage --note "<decision>"`.', resume_opt]
        if plan.is_quota:
            if plan.switch_eligibility == 'forbidden_rework':
                return [
                    f'Provider quota appears exhausted during an active authorized rework fix at `{node}`. Active rework authorization (`rework_by`) cannot transfer to another run via `switch-context`; finish the fix in this run once quota resets.',
                    f'Inspect the stopped worktree with `stage-status`, run `resume-stage --from fix` if required, then resume `{run_id}` with `archon workflow resume {run_id}` (do not discard work or blindly retry while quota is exhausted).',
                ]
            if plan.switch_eligibility == 'forbidden_dirty_plan':
                return [
                    f'Provider quota appears exhausted at `{node}` with uncommitted plan draft changes. Inspect the draft with `stage-status` (do not discard work or blindly retry the exhausted subscription): either clean/reconcile the draft and run `resume-stage --from plan_review` (if required) before switching provider, or with explicit human authorization run `acceptance-context` + `accept-plan` and then resume the parent run once (`archon workflow resume {run_id}`) to commit `accepted_by_human` before switching provider at sizing.',
                    f'Or once quota resets, inspect with `stage-status`, run `resume-stage --from plan_review`, and resume with `archon workflow resume {run_id}`.',
                ]
            if plan.switch_eligibility == 'after_clean_worktree':
                if plan.resume_target == 'size_modules':
                    return [
                        f'Provider quota appears exhausted at `{node}` with a dirty sizing checkout. Inspect and clean/restore unexpected edits in the worktree first (sizing must run on a clean checkout).',
                        f'Once the worktree is clean, inspect with `stage-status` / run `resume-stage` and either resume with `archon workflow resume {run_id}` or, with explicit human authorization, switch provider via `switch-context` + `switch-provider`.',
                    ]
                return [
                    f'Provider quota appears exhausted at `{node}` with a dirty read-only review checkout. Inspect and clean/restore unexpected edits in the worktree first (code review must run on a clean checkout).',
                    f'Once the worktree is clean, inspect with `stage-status` / run `resume-stage --from review` (if required) and either resume with `archon workflow resume {run_id}` or, with explicit human authorization, switch provider via `switch-context` + `switch-provider`.',
                ]
            if plan.switch_eligibility == 'after_resume_stage':
                return [
                    f'Provider quota appears exhausted at `{node}`. Inspect the stopped worktree with `stage-status` and run `resume-stage` before switching provider (do not discard work or blindly retry the exhausted subscription).',
                    switch_cmd,
                ]
            return [
                f'Provider quota appears exhausted at `{node}`. Inspect the stopped worktree with `stage-status` (and `resume-stage` if dirty/unverified) without discarding work or blindly retrying the exhausted subscription.',
                switch_cmd,
            ]
        if plan.blocker_readonly_dirty:
            return ['Inspect and clean/restore unexpected edits in the read-only worktree first (this stage requires a clean checkout), satisfy the recorded unblock_condition, then run `resume-stage`.', resume_opt]
        return ['Inspect the stopped worktree with `stage-status`, satisfy the recorded unblock_condition without discarding work, then run `resume-stage`.', resume_opt]
    if plan.mode == 'plan_exhausted':
        return [f'Run `acceptance-context --run {run_id}` and show the draft/risks to the human; if explicitly authorized, run `accept-plan --run {run_id} --context <token> ...`.', resume_opt]
    if plan.mode == 'review_exhausted':
        return [
            f'Code/final review exhausted its round budget; run `continue-review-context --run {run_id} --add-rounds <N>` and, once explicitly authorized, `continue-review` (then attach a listener to the new child run-id).',
            'Or inspect `git status` and the review journal before deciding next steps.',
        ]
    if plan.mode == 'bare_quota':
        if plan.switch_eligibility == 'forbidden_rework':
            return [
                f'Provider quota appears exhausted during an active authorized rework fix at `{node}`. Active rework authorization (`rework_by`) cannot transfer to another run via `switch-context`; finish the fix in this run once quota resets.',
                f'Once quota resets, inspect `git status` and resume `{run_id}` with `archon workflow resume {run_id}` (do not discard work or blindly retry while quota is exhausted).',
            ]
        return [f'Provider quota appears exhausted at `{node}`. Do not blindly retry the exhausted subscription or switch models without authorization.', switch_cmd]
    return [f'Inspect `git status` and the failed node error at `{node}`; fix the technical/environment/hook issue without rolling back the draft.', resume_opt]


def _failure_recovery_options(run_id, stuck_node, node_error, failure_kind, *,
                              recovery_active, stage_blocker_active, has_decisions, decision_source=None,
                              has_replacement=False, active_rework_fix=False, pending_commit_state=None,
                              replacement=None, legacy_adoption_rejection=False):
    leaf = _leaf_node(stuck_node)
    if leaf == 'adoption_verified' and (legacy_adoption_rejection
            or (stage_blocker_active or {}).get('resume_from') == 'adoption_evidence'):
        return [
            f'Inspect the rejection with stage-status. Collect fresh evidence once with '
            f'`resume-stage --from adoption_evidence --run {run_id}` or use switch-context to change models. '
            'Do not replay the rejected receipt with archon workflow resume.',
            *([] if legacy_adoption_rejection else [
                f'After a driver upgrade, recheck the saved receipt with `resume-stage --from adoption_verified --run {run_id}`.']),
        ]
    if leaf == 'adoption_verified' and (
        ((stage_blocker_active or {}).get('stage') == 'adoption_verified'
         and (stage_blocker_active or {}).get('resume_from') == 'unknown_state')
        or 'one evidence retry is exhausted' in node_error
    ):
        return [f'The evidence retry is exhausted. After upgrading the driver, recheck the saved receipt with '
                f'`resume-stage --from adoption_verified --run {run_id}`. Do not rerun it directly with Archon.']
    kind = (recovery_active or {}).get('kind')
    if (kind == 'code' and replacement is None and not has_replacement
            and (recovery_active.get('fresh_ce_run') or recovery_active.get('ce_artifacts'))
            and '; stale_binding=' in node_error):
        # A fresh CE run retired the failed replacement. Archon's old error outlives it.
        node_error = node_error.replace('review inputs changed; repeat recovery review', '')
    if (not pending_commit_state and not stage_blocker_active
            and kind == 'code' and isinstance(replacement, dict)):
        # Archon's terminal error survives fresh-review-artifacts and supply-review.
        # Only restart for the failed binding, never for a later delivery.
        if 'review inputs changed; repeat recovery review' in node_error:
            failed = re.search(r'; stale_binding=([0-9a-f]{64})\b', node_error)
            token = replacement.get('token')
            if not failed or not isinstance(token, str) or failed[1] == rf.fingerprint(token):
                return [
                    'Compare recovery-context with the replacement token. If equal, replay with '
                    f'`archon workflow resume {run_id}`. If stale, run fresh-review-artifacts <token> for CE, '
                    'then recapture the token before review. Otherwise repeat the configured review. '
                    'Use supply-review with the new complete report.',
                ]
        return [f'Replay the supplied replacement with `archon workflow resume {run_id}` '
                'and re-attach a completion listener if running in the background.']
    plan = rp.evaluate_recovery_plan(rp.RecoveryInputs(
        stuck_node=stuck_node,
        node_error=node_error,
        failure_kind=failure_kind,
        is_quota=_is_quota_failure(
            node_error,
            recovery_active=recovery_active,
            stage_blocker_active=stage_blocker_active,
        ),
        recovery_active=recovery_active,
        stage_blocker_active=stage_blocker_active,
        has_decisions=bool(has_decisions),
        decision_source=decision_source,
        has_replacement=bool(has_replacement),
        active_rework_fix=bool(active_rework_fix),
        pending_commit_state=pending_commit_state,
    ))
    return _render_recovery_plan(run_id, stuck_node, plan)


def _check_switched_run_routing(run_id, run, switch_doc, *, logs_fn=None, logs_run_fn=None):
    """Read-only routing verification for switched child runs observed via inspect-run/watch-run."""
    expected = switch_doc.get('resolved_route')
    if not isinstance(expected, dict) or not (expected.get('provider') or expected.get('model')):
        return None, None
    from provider_routing import evaluate_run_routing, fetch_workflow_logs

    log_text = (
        logs_fn(run_id)
        if logs_fn is not None
        else fetch_workflow_logs(run_id, run_fn=logs_run_fn, env=_archon_env())
    )
    evaluation = evaluate_run_routing(run, log_text, expected)
    if evaluation['mismatch'] is not None:
        bad_ev, mismatches = evaluation['mismatch']
        return False, {
            'expected_route': expected,
            'observed_event': bad_ev,
            'mismatches': mismatches,
        }
    return evaluation['verified'], None


def _switch_parent_recovery(run_id, switch_doc):
    parent = switch_doc.get('parent_run_id') if isinstance(switch_doc, dict) else None
    try:
        validate_run_uuid(parent if isinstance(parent, str) else '')
    except ValueError:
        return None
    if parent == run_id:
        return None
    return (f'Once the child has stopped, rerun the original switch or evidence-retry command for parent `{parent}`. '
            'The driver releases the switch only if its authorization, checkout and receipt state permit it.')


def _cancelled_switch_binding(working_path, inputs, source, *, include_non_retry=False):
    """Return a bound retry record, None for ordinary cancellation, or {} for an unverifiable switch."""
    sid = inputs.get('switch')
    if not isinstance(sid, str) or not lr.CHILD_ID_RE.fullmatch(sid):
        return None
    if not working_path:
        return {}
    try:
        cwd = absolute(working_path)
        gitdir = git_path(cwd, '--absolute-git-dir')
        directory = lr.no_symlink_components(gitdir, Path(lr.SWITCH_DIR_NAME) / sid)
        runtime = directory / 'runtime'
        if absolute(inputs.get('home')) != runtime or absolute(_as_dict(source).get('origin')) != runtime / 'assets':
            return {}
        record = lr.read_json_file(directory / 'record.json', required=False, label='cancelled retry record')
        if record is None:
            # A retired switch no longer has a runtime to resume; don't infer its parent from an old run artifact.
            return {}
        if (not isinstance(record, dict) or record.get('switch_id') != sid
                or (record.get('plan'), record.get('rev')) != (inputs.get('plan'), inputs.get('rev'))):
            return {}
        adoption = record.get('adoption_resume')
        if adoption is not None and not isinstance(adoption, dict):
            return {}
        if not include_non_retry and not (adoption or {}).get('receipt_retry'):
            return None
        if not (record.get('plan') and REV_RE.fullmatch(record.get('rev') or '')):
            return {}
        if not isinstance(record.get('token'), str) or not record['token']:
            return {}
        parent = record.get('parent_run_id')
        if not isinstance(parent, str):
            return {}
        validate_run_uuid(parent)
        claim = lr.read_json_file(lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, parent), required=False)
        # A successful retirement removes its transient tombstone, but never recreates this runtime.
        if (isinstance(claim, dict) and claim.get('switch_id') == sid and claim.get('token') == record['token']
                and lr.retired_switch_claim(gitdir, claim) is None and (directory / 'record.json').is_file()):
            return record
        return {}
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return {}


def inspect_run(run_id, *, wait_event=None, archon_fn=None, logs_fn=None, logs_run_fn=None):
    """Inspect an execute-plan Archon run and triage it for initiating-session notification."""
    validate_run_uuid(run_id)
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    call_archon = _archon_json if archon_fn is None else archon_fn

    run = call_archon('workflow', 'get', run_id, '--verbose')
    require(isinstance(run, dict) and run.get('id') == run_id and run.get('workflow_name') == 'execute-plan',
            'not the exact execute-plan run')

    status = run.get('status')
    working_path = run.get('working_path') if isinstance(run.get('working_path'), str) else None
    record = run.get('terminal_record')
    if record is not None:
        require(isinstance(record, dict), 'invalid Archon terminal_record')
        require(record.get('run_id') == run_id and record.get('status') == status,
                'terminal record disagrees with run identity or status')
    metadata = _as_dict(run.get('metadata'))
    inputs = _as_dict(metadata.get('inputs'))
    artifacts_dir, dir_fd = _open_artifacts_dir_fd(run_id, run, record)
    artifact_errors = []
    try:
        recovery = _read_artifact_json(dir_fd, 'execute-plan-recovery.json', artifact_errors)
        replacement = _read_artifact_json(dir_fd, 'execute-plan-replacement.json', artifact_errors)
        replacement_exists = replacement is not None
        if not replacement_exists and dir_fd is not None:
            try:
                os.lstat('execute-plan-replacement.json', dir_fd=dir_fd)
                replacement_exists = True
            except FileNotFoundError:
                pass
            except OSError as exc:
                artifact_errors.append(str(exc))
        key = rf.decision_key(_as_dict(recovery))
        decision = _read_artifact_json(dir_fd, f'execute-plan-{key}.json', artifact_errors) if key else None
        fix_status = rf.status(lambda k: _read_artifact_json(
            dir_fd, f'execute-plan-{k}.json', artifact_errors) is not None, key) if decision else None
        stage_blocker_doc = _read_artifact_json(dir_fd, 'execute-plan-stage-blocker.json', artifact_errors)
        stage_resume_doc = _read_artifact_json(dir_fd, 'execute-plan-stage-resume.json', artifact_errors)
        scope_doc = _read_artifact_json(dir_fd, 'execute-plan-scope.json', artifact_errors)
        reconcile = {}
        commit_intents = {}
        partition_exists = False
        jump_exists = False
        acceptance_exists = False
        acceptance_doc = None
        if status == 'failed' and dir_fd is not None:
            partition_exists = _artifact_exists(dir_fd, 'execute-plan-partition.json')
            jump_exists = _artifact_exists(dir_fd, 'execute-plan-jump.json')
            for intent_key in lr.COMMIT_INTENT_KEYS:
                fname = f'execute-plan-{intent_key}.json'
                exists = _artifact_exists(dir_fd, fname)
                doc = _read_artifact_json(dir_fd, fname, artifact_errors) if exists else None
                commit_intents[intent_key] = (exists, doc)
            acceptance_exists = _artifact_exists(dir_fd, 'execute-plan-acceptance.json')
            if acceptance_exists:
                acceptance_doc = _read_artifact_json(dir_fd, 'execute-plan-acceptance.json', artifact_errors)
            try:
                os.lstat('execute-plan-impl-verified.json', dir_fd=dir_fd)
            except FileNotFoundError:
                reconcile = _as_dict(_read_artifact_json(dir_fd, 'execute-plan-impl-reconcile.json', artifact_errors))
            except OSError as exc:
                artifact_errors.append(str(exc))
        switch_doc = _read_artifact_json(dir_fd, 'execute-plan-switch.json', artifact_errors)
        adoption_doc = _read_artifact_json(dir_fd, 'execute-plan-adoption.json', artifact_errors)
        run_marker = (_read_artifact_json(dir_fd, 'execute-plan-run.json', artifact_errors)
                      if status == 'failed' and adoption_doc else None)
    finally:
        if dir_fd is not None:
            try:
                os.close(dir_fd)
            except OSError:
                pass

    current_scope = scope_doc.get('scope') if isinstance(scope_doc, dict) and isinstance(scope_doc.get('scope'), str) else None
    stage_blocker_active = (
        stage_blocker_doc
        if isinstance(stage_blocker_doc, dict) and stage_blocker_doc.get('status') == 'blocked'
        else None
    )

    branch, head_sha, worktree_missing = _read_worktree_ref(working_path)
    base_result = {
        'run_id': run_id,
        'workflow_name': run.get('workflow_name'),
        'status': status,
        'working_path': working_path,
        'branch': branch,
        'plan': inputs.get('plan') if isinstance(inputs.get('plan'), str) else None,
        'rev': inputs.get('rev') if isinstance(inputs.get('rev'), str) else None,
        'completed_at': run.get('completed_at') if isinstance(run.get('completed_at'), str) else None,
        'artifacts_dir': str(artifacts_dir) if artifacts_dir is not None else None,
        'stuck_node': None,
        'notification_kind': 'running',
        'decision_source': None,
        'decisions': [],
        'technical_details': {},
        'recovery_options': [],
        'requires_reattach': True,
    }
    decision_ctx = _as_dict(_as_dict(decision).get('context'))
    if (key and _as_dict(replacement).get('supersedes') != key
            and _as_dict(decision_ctx.get('attempt')).get('run_id') == run_id
            and all(decision.get(k) == v for k, v in rf.STATUS.items())):
        base_result['review_fixes'] = fix_status
    if wait_event is not None:
        base_result['wait'] = _bound_value(wait_event)
    if worktree_missing:
        base_result['technical_details']['worktree_missing'] = True
    if artifact_errors:
        base_result['technical_details']['artifact_errors'] = artifact_errors
    if isinstance(adoption_doc, dict) and adoption_doc.get('id') == inputs.get('adoption'):
        base_result['adoption'] = _bound_value({
            key: adoption_doc.get(key) for key in ('id', 'audit', 'next_stage', 'source_runs', 'parent_run_id')
        })
    routing_mismatch = None
    if isinstance(switch_doc, dict) and switch_doc.get('switch_id'):
        routing_verified, routing_mismatch = _check_switched_run_routing(
            run_id, run, switch_doc, logs_fn=logs_fn, logs_run_fn=logs_run_fn,
        )
        sw_details = {
            'switch_id': switch_doc.get('switch_id'),
            'parent_run_id': switch_doc.get('parent_run_id'),
            'old_route': switch_doc.get('old_route'),
            'resolved_route': switch_doc.get('resolved_route'),
            'resume_mode': switch_doc.get('resume_mode'),
            'first_unfinished_stage': switch_doc.get('first_unfinished_stage'),
        }
        if routing_verified is not None:
            sw_details['routing_verified'] = routing_verified
        if routing_mismatch is not None:
            sw_details['routing_mismatch'] = routing_mismatch
        base_result['technical_details']['provider_switch'] = _bound_value(sw_details)

    if routing_mismatch is not None:
        detail = '; '.join(routing_mismatch['mismatches'])
        base_result['notification_kind'] = 'technical_failure'
        base_result['requires_reattach'] = status in _ACTIVE_STATUSES
        if status in _ACTIVE_STATUSES:
            base_result['recovery_options'] = [
                f'Routing mismatch detected on active switched child run `{run_id}` ({detail}); '
                f'cancel it immediately with `archon workflow cancel {run_id}` (or `archon workflow abandon {run_id}`) '
                'rather than consuming quota on the unintended provider route.',
            ]
        else:
            base_result['recovery_options'] = [
                f'Routing mismatch detected on switched child run `{run_id}` ({detail}); '
                'inspect logs and do not trust results from the unintended provider route.',
            ]
        parent_switch = (_cancelled_switch_binding(working_path, inputs, metadata.get('workflow_source'),
                                                    include_non_retry=True)
                         if status == 'cancelled' else switch_doc)
        if status != 'completed' and (guidance := _switch_parent_recovery(run_id, parent_switch)):
            base_result['recovery_options'].append(guidance)
        return base_result

    if status == 'completed':
        base_result['notification_kind'] = 'completed'
        base_result['requires_reattach'] = False
        return base_result

    if status in _ACTIVE_STATUSES:
        wait_res = wait_event.get('result') if isinstance(wait_event, dict) else None
        attention = wait_event.get('attention') if isinstance(wait_event, dict) else None
        if wait_res == 'owner_lost':
            base_result['notification_kind'] = 'technical_failure'
            base_result['technical_details']['wait_result'] = 'owner_lost'
            base_result['recovery_options'] = [
                f'Worker process owning `{run_id}` disappeared while status remained `{status}`. Inspect the worktree and logs, then run `archon workflow abandon {run_id}` or `archon workflow resume {run_id}` (and re-attach a listener if detached).',
            ]
            return base_result
        if wait_res == 'aborted':
            base_result['notification_kind'] = 'technical_failure'
            base_result['technical_details']['wait_result'] = 'aborted'
            base_result['recovery_options'] = [
                f'Wait was aborted while `{run_id}` is `{status}`; inspect `archon workflow get {run_id} --verbose --json` and re-attach `watch-run --run {run_id}` if the run is still active.',
            ]
            return base_result
        if wait_res == 'attention' and isinstance(attention, dict) and attention.get('kind') not in (None, 'terminal'):
            base_result['notification_kind'] = 'attention'
            base_result['technical_details']['attention'] = _bound_value(attention)
            base_result['recovery_options'] = _attention_recovery_options(run_id, status, attention)
            return base_result
        if wait_res == 'deadline':
            base_result['notification_kind'] = 'timeout'
            base_result['recovery_options'] = [
                f'Wait timed out while the run is still `{status}`; re-attach `archon workflow wait {run_id} --json` (or `watch-run --run {run_id}`).',
            ]
            return base_result
        base_result['notification_kind'] = 'running'
        base_result['recovery_options'] = [
            f'Run is still `{status}`; wait with `archon workflow wait {run_id} --json` (or `watch-run --run {run_id}`).',
        ]
        return base_result

    if status == 'paused':
        attention = wait_event.get('attention') if isinstance(wait_event, dict) else None
        if isinstance(attention, dict) and attention.get('kind') not in (None, 'terminal'):
            base_result['notification_kind'] = 'attention'
            base_result['technical_details']['attention'] = _bound_value(attention)
            base_result['recovery_options'] = _attention_recovery_options(run_id, status, attention)
        else:
            base_result['notification_kind'] = 'paused'
            pause_meta = metadata.get('operator_pause')
            if isinstance(pause_meta, dict):
                base_result['technical_details']['operator_pause'] = _bound_value(pause_meta)
            base_result['recovery_options'] = [
                f'Resume the paused run with `archon workflow resume {run_id}` (and re-attach a completion listener if detached), or inspect `jump-context --run {run_id} --to <target>` if jumping stages with explicit human authorization.',
            ]
        return base_result

    if status == 'cancelled':
        base_result['notification_kind'] = 'cancelled'
        base_result['requires_reattach'] = False
        parent_switch = _cancelled_switch_binding(working_path, inputs, metadata.get('workflow_source'))
        if parent_switch is not None:
            guidance = _switch_parent_recovery(run_id, parent_switch)
            base_result['recovery_options'] = [guidance or (
                'The cancelled child has no verifiable live switch claim. Check the original parent run and switch output; '
                'do not resume this child or reuse its runtime.'
            )]
            return base_result
        location = f'`{working_path}`' if working_path else 'the isolated run checkout'
        base_result['recovery_options'] = [
            f'Run was cancelled; inspect `git status` in {location} before resuming `{run_id}` or starting a linked jump.',
        ]
        return base_result

    if status != 'failed':
        base_result['notification_kind'] = 'technical_failure'
        base_result['technical_details']['unexpected_status'] = _bound_value(status)
        base_result['recovery_options'] = [
            f'Inspect `archon workflow get {run_id} --verbose --json` before taking further action.',
        ]
        return base_result

    stuck_node, node_error, failure_kind = extract_failure(record)
    base_result['stuck_node'] = stuck_node
    if node_error:
        base_result['technical_details']['error'] = _trim_text(node_error)
    if failure_kind:
        base_result['technical_details']['failure_kind'] = _trim_text(failure_kind, 120)

    active_recovery = recovery if recovery_applies(stuck_node, node_error, recovery) else None
    active_blocker = stage_blocker_active if stage_blocker_applies(
        stuck_node, node_error, stage_blocker_active, current_scope=current_scope, artifacts_dir=artifacts_dir,
    ) else None
    if active_recovery is None and _cooccurring_recovery_applies(stuck_node, recovery, active_blocker, current_scope):
        active_recovery = recovery

    # An interrupted blocker write may leave the decision only in the active reconciliation checkpoint.
    attempt = _as_dict(reconcile.get('attempt_blocker'))
    route_blocked = (_leaf_node(stuck_node) == 'implementation_route'
                     and 'reconciliation blocked; run resume-stage --from impl_reconcile' in node_error)
    if (not active_blocker and (_leaf_node(stuck_node) in _RECONCILE_STAGES or route_blocked)
            and _stage_namespace(stuck_node) in (None, 'modules')
            and current_scope and reconcile.get('scope') == current_scope
            and scope_doc.get('base') and reconcile.get('base') == scope_doc['base']
            and attempt.get('category') == 'human_decision_required'):
        active_blocker = dict(attempt, stage='modules.impl_reconcile', module=current_scope,
                              decision_questions=attempt.get('questions'))

    decisions = []
    decision_source = None

    if active_recovery is not None:
        base_result['technical_details']['recovery'] = _recovery_summary(active_recovery)
        stale_replacement = 'review inputs changed; repeat recovery review' in node_error
        if stale_replacement:
            if isinstance(replacement, dict):
                rep_report = replacement.get('report')
                decisions = _nonempty_strings(
                    rep_report.get('decisions') if isinstance(rep_report, dict) else None,
                    max_items=_DECISION_MAX_ITEMS,
                    max_chars=_DECISION_MAX_CHARS,
                )
                if decisions:
                    decision_source = 'replacement_report'
        else:
            report = active_recovery.get('report')
            decisions = _nonempty_strings(
                report.get('decisions') if isinstance(report, dict) else None,
                max_items=_DECISION_MAX_ITEMS,
                max_chars=_DECISION_MAX_CHARS,
            )
            if decisions:
                decision_source = 'recovery_report'

    if active_blocker is not None:
        base_result['technical_details']['stage_blocker'] = _stage_blocker_summary(active_blocker)
        if active_blocker.get('category') == 'human_decision_required':
            blocker_questions = _nonempty_strings(
                active_blocker.get('decision_questions'),
                max_items=_DECISION_MAX_ITEMS,
                max_chars=_DECISION_MAX_CHARS,
            )
            if not blocker_questions:
                reason = active_blocker.get('reason')
                if isinstance(reason, str) and reason.strip():
                    blocker_questions = [_trim_text(reason, _DECISION_MAX_CHARS)]
            if blocker_questions:
                decisions = list(dict.fromkeys([*decisions, *blocker_questions]))[:_DECISION_MAX_ITEMS]
                if not decision_source:
                    decision_source = 'stage_blocker'

    if decisions:
        base_result['notification_kind'] = 'human_decision_required'
        base_result['decision_source'] = decision_source
        base_result['decisions'] = decisions
    else:
        base_result['notification_kind'] = 'technical_failure'
        base_result['decisions'] = []

    sb_obs = active_blocker.get('observed_git') if isinstance(active_blocker, dict) else (
        stage_blocker_active.get('observed_git') if isinstance(stage_blocker_active, dict) else None
    )
    sb_head = sb_obs.get('head') if isinstance(sb_obs, dict) and isinstance(sb_obs.get('head'), str) else None
    effective_head = head_sha if (isinstance(head_sha, str) and REV_RE.fullmatch(head_sha)) else (
        sb_head if (isinstance(sb_head, str) and REV_RE.fullmatch(sb_head)) else None
    )
    prepare_error_drifted = lr.is_prepared_commit_drift_error(node_error)
    blocker_unknown_state = (
        (isinstance(active_blocker, dict) and active_blocker.get('resume_from') == 'unknown_state')
        or prepare_error_drifted
    )
    pending_commit_state = lr.classify_pending_commit_intent(
        commit_intents, effective_head,
        worktree_missing=worktree_missing,
        partition_exists=partition_exists,
        jump_exists=jump_exists,
        blocker_unknown_state=blocker_unknown_state,
        acceptance_pending=(acceptance_exists, acceptance_doc) if acceptance_exists else None,
    )
    if pending_commit_state is not None:
        base_result['technical_details']['pending_commit_state'] = pending_commit_state
    legacy_adoption_rejection = False
    if stuck_node == 'adoption_verified' and stage_blocker_doc is None and artifacts_dir is not None and not any(
        error.startswith('execute-plan-stage-blocker.json:') for error in artifact_errors
    ):
        from adoption_evidence import legacy_receipt_rejected
        legacy_adoption_rejection = legacy_receipt_rejected(stuck_node, node_error, record)
    base_result['recovery_options'] = _failure_recovery_options(
        run_id,
        stuck_node,
        node_error,
        failure_kind,
        recovery_active=active_recovery,
        stage_blocker_active=active_blocker,
        has_decisions=bool(decisions),
        decision_source=decision_source,
        has_replacement=replacement_exists,
        active_rework_fix=_active_rework_fix_applies(
            stuck_node, active_blocker, stage_resume_doc=stage_resume_doc, current_scope=current_scope,
        ),
        pending_commit_state=pending_commit_state,
        replacement=replacement,
        legacy_adoption_rejection=legacy_adoption_rejection,
    )
    if isinstance(run_marker, dict) and working_path and artifacts_dir is not None and (
            run_marker.get('run_id') == run_id and run_marker.get('artifacts_dir') == str(artifacts_dir)
            and run_marker.get('workspace') == working_path and stuck_node in ('adoption_verified', 'adoption_evidence')):
        try:
            gitdir = git_path(Path(working_path), '--absolute-git-dir')
            pending_retry = (lr.pending_adoption_retry(gitdir, run_id)
                             if str(gitdir) == run_marker.get('git_dir') else None)
        except (OSError, ValueError, subprocess.SubprocessError):
            pending_retry = None
        if pending_retry is not None:
            base_result['technical_details']['adoption_retry_dispatch'] = pending_retry
            child_id = pending_retry['child_run_id']
            base_result['recovery_options'] = [
                (f'The evidence retry is already linked; inspect or watch child `{child_id}`. '
                 'If it stopped before collecting evidence, rerun the original parent command to check whether the claim can be released.') if child_id else
                'An evidence retry already has a pending switch claim; rerun the original parent command to attach to its child run if Archon created one.',
            ]
    if 'review_fixes' in base_result and fix_status['phase'] in ('started', 'delivered'):
        base_result['recovery_options'] = [
            'Do not dispatch another fixer. Inspect the original fixer output and preserve edits. '
            'Use check-fix only with its recorded delivery, or obtain a full review on the restored clean checkout.'
        ]
    elif (key and _as_dict(replacement).get('supersedes') == key and active_blocker
          and active_blocker.get('stage') == 'modules.fix_code'):
        base_result['recovery_options'] = [
            'The full review superseded the fix grant. Inspect `stage-status` and resolve the blocker. '
            'On the clean verified HEAD, run `resume-stage --from modules.review_code`'
            + (' with `--note "<decision>"` after asking the human the listed questions.' if decisions else '.'),
            f'Then resume with `archon workflow resume {run_id}`.',
        ]
    elif 'review_fixes' in base_result and active_recovery and not active_blocker:
        base_result['recovery_options'] = [f'Fix only; coverage incomplete. Resume with `archon workflow resume {run_id}`.']
    return base_result


def _extract_wait_error(proc, wait_payload, stdout):
    if isinstance(wait_payload, dict) and wait_payload.get('ok') is False:
        err = wait_payload.get('error')
        if isinstance(err, str) and err.strip():
            return err.strip()
    stderr_lines = []
    for line in (proc.stderr or '').splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict) and obj.get('action') == 'wait' and obj.get('result') == 'waiting':
                continue
        except json.JSONDecodeError:
            pass
        stderr_lines.append(stripped)
    if stderr_lines:
        return '\n'.join(stderr_lines)
    if stdout:
        return stdout
    return f'archon workflow wait failed (exit {proc.returncode})'


def watch_run(run_id, *, timeout=None, run_fn=None, archon_fn=None, logs_fn=None):
    """Block on `archon workflow wait <run-id> --json` and return a triaged notification payload."""
    validate_run_uuid(run_id)
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    if timeout is not None:
        require(type(timeout) is int and 1 <= timeout <= _MAX_TIMEOUT_SECONDS,
                f'--timeout must be an integer between 1 and {_MAX_TIMEOUT_SECONDS} (seconds)')

    cmd = ['archon', 'workflow', 'wait', run_id, '--json']
    if timeout is not None:
        cmd.extend(['--timeout', str(timeout)])
    caller = subprocess.run if run_fn is None else run_fn
    call_kwargs = {'capture_output': True, 'text': True}
    if run_fn is None:
        call_kwargs['env'] = _archon_env()
    if timeout is not None:
        call_kwargs['timeout'] = timeout + _WAIT_GRACE_SECONDS
    try:
        proc = caller(cmd, **call_kwargs)
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f'archon workflow wait hung past deadline ({timeout}s + {_WAIT_GRACE_SECONDS}s grace)') from exc

    wait_payload = None
    stdout = (proc.stdout or '').strip()
    if stdout:
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                wait_payload = parsed
        except json.JSONDecodeError:
            wait_payload = None

    if (
        proc.returncode == 3
        and isinstance(wait_payload, dict)
        and wait_payload.get('ok') is True
        and wait_payload.get('runId') == run_id
        and wait_payload.get('result') == 'deadline'
    ):
        return inspect_run(run_id, wait_event=wait_payload, archon_fn=archon_fn, logs_fn=logs_fn)

    require(proc.returncode == 0, _extract_wait_error(proc, wait_payload, stdout))
    require(isinstance(wait_payload, dict) and wait_payload.get('ok') is True and wait_payload.get('runId') == run_id,
            'archon workflow wait returned an invalid or mismatched JSON payload')
    return inspect_run(run_id, wait_event=wait_payload, archon_fn=archon_fn, logs_fn=logs_fn)


def dispatch(command, *argv):
    parser = argparse.ArgumentParser(prog=f'execute_plan.py {command}', allow_abbrev=False)
    parser.add_argument('--run', required=True, help='full Archon workflow run UUID')
    if command == 'watch-run':
        parser.add_argument('--timeout', type=int, default=None, help='optional wait deadline in seconds')
    args = parser.parse_args(list(argv))
    try:
        if command == 'inspect-run':
            return inspect_run(args.run)
        if command == 'watch-run':
            return watch_run(args.run, timeout=args.timeout)
        raise ValueError(f'unknown run watch command {command}')
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f'incomplete or malformed Archon run metadata: {exc}') from exc
