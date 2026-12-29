"""Pure declarative recovery policy (single source of truth for run_watch and enforcers).

Zero filesystem, Git, or subprocess I/O: all inputs are normalized data structures,
so both enforcers (provider_inspect, provider_preflight, plan_acceptance) and
run_watch's renderer evaluate the exact same eligibility predicates.
"""
from dataclasses import dataclass


ACTIVE_STATUSES = frozenset({'running', 'pending', 'queued'})

PLAN_RECEIPT_STAGES = frozenset({'review_plan.plan_receipt'})
PLAN_REVIEW_STAGES = frozenset({'review_plan.plan_review'})
CODE_RECEIPT_STAGES = frozenset({
    'modules.review_code.code_receipt',
    'final_review.code_receipt',
    'continued_module_review.code_receipt',
})
CODE_REVIEW_STAGES = frozenset({
    'modules.review_code.code_review',
    'final_review.code_review',
    'continued_module_review.code_review',
})
FIX_REWORK_LEAVES = frozenset({
    'fix_code', 'fix_verified', 'fix_method', 'fix_sha', 'fix_context',
    'resume_fix', 'start_fix', 'code_route', 'final_scope',
})
SWITCHABLE_NON_REVIEW_STAGES = frozenset({
    'modules.implement', 'modules.impl_reconcile', 'modules.simplify',
    'modules.fix_code', 'final_review.fix_code',
})
ADOPTED_SIMPLIFY_NODES = frozenset({
    'adopted_simplify', 'adopted_simplify_verified', 'adopted_simplify_method',
    'adopted_simplify_route', 'adopted_simplify_skipped',
})
PLAN_RECOVERY_LEAVES = frozenset({'plan_route', 'plan_receipt', 'plan_sha', 'plan_method'})
CODE_RECOVERY_LEAVES = frozenset({
    'code_receipt', 'code_sha', 'review_method', 'module', 'implementation_route',
    'reuse_verified', 'verified', 'impl_verified', 'impl_reconcile_verified', 'code_action', 'code_commit', 'code_route',
    'fix_sha', 'fix_context', 'resume_fix', 'start_fix', 'fix_method', 'final_scope',
})


def leaf_node(node_id):
    if not isinstance(node_id, str) or not node_id.strip():
        return None
    return node_id.rsplit('.', 1)[-1]


def stage_namespace(node_id):
    if not isinstance(node_id, str) or not node_id.strip():
        return None
    if '.' not in node_id:
        if node_id == 'final_scope':
            return 'final_review'
        if node_id in ADOPTED_SIMPLIFY_NODES:
            return 'modules'
        return None
    ns = node_id.split('.', 1)[0]
    if ns == 'continued_module_review':
        return 'modules'
    return ns


def _has_nonempty_strings(items):
    return isinstance(items, list) and any(isinstance(x, str) and bool(x.strip()) for x in items)


def plan_accept_prerequisites_block(report):
    """Single source of truth for whether review prerequisites forbid accept-plan."""
    return isinstance(report, dict) and bool(report.get('prerequisites'))


def cooccurring_recovery_applies(stuck_node, recovery, active_blocker, current_scope):
    """Match an active recovery.json when a co-occurring review stage-blocker short-circuited a pre-stage gate."""
    if not (isinstance(recovery, dict) and isinstance(active_blocker, dict)):
        return False
    leaf = leaf_node(stuck_node)
    stuck_ns = stage_namespace(stuck_node)
    b_stage = str(active_blocker.get('stage') or '')
    b_leaf = leaf_node(b_stage)
    kind = recovery.get('kind')
    if kind == 'plan':
        if leaf not in PLAN_RECOVERY_LEAVES or stuck_ns not in (None, 'review_plan'):
            return False
        return b_stage.startswith('review_plan.') and b_leaf in ('plan_receipt', 'plan_review')
    if kind == 'code':
        if leaf not in CODE_RECOVERY_LEAVES or stuck_ns == 'review_plan':
            return False
        if b_leaf not in ('code_receipt', 'code_review', 'code_action'):
            return False
        rec_scope = recovery.get('scope')
        rec_name = rec_scope.get('scope') if isinstance(rec_scope, dict) else None
        b_mod = active_blocker.get('module')
        if rec_name and b_mod and rec_name != b_mod:
            return False
        if rec_name and current_scope and rec_name != current_scope:
            return False
        return True
    return False


def review_blocker_allows_direct_switch(
    blocker, *, kind, has_recovery, has_replacement, has_decisions=False, dirty=None,
):
    """Single source of truth for whether a review-stage blocker allows direct switch-context without resume-stage."""
    if has_decisions:
        return False
    if dirty is None and isinstance(blocker, dict):
        obs = blocker.get('observed_git')
        if isinstance(obs, dict) and isinstance(obs.get('dirty'), bool):
            dirty = obs['dirty']
    if dirty is True:
        return False
    if blocker is None:
        return True
    if not isinstance(blocker, dict):
        return False
    stage = str(blocker.get('stage') or '')
    receipt_stages = PLAN_RECEIPT_STAGES if kind == 'plan' else CODE_RECEIPT_STAGES
    review_stages = PLAN_REVIEW_STAGES if kind == 'plan' else CODE_REVIEW_STAGES
    category = blocker.get('category')
    if category == 'human_decision_required':
        return False
    instr = blocker.get('instructions')
    has_instr = isinstance(instr, dict) and bool(instr.get('note'))
    if stage in receipt_stages:
        if not has_recovery:
            return False
        if has_instr:
            return not has_replacement
        return not instr
    if blocker.get('status') != 'blocked':
        return False
    if has_instr or instr:
        return False
    if category == 'environment_unavailable':
        return stage in review_stages
    if category in ('verification_failed', 'human_decision_required', 'unknown_state', 'missing_input'):
        return False
    policy = blocker.get('retry_policy')
    return isinstance(policy, dict) and policy.get('safe_to_retry') is True


def active_rework_fix_applies(stuck_node, stage_blocker_active, stage_resume_doc=None, current_scope=None):
    """Return True iff an active human-authorized --rework-fix (`rework_by`) prevents provider switch."""
    if isinstance(stage_blocker_active, dict) and leaf_node(stage_blocker_active.get('stage')) == 'fix_code':
        instr = stage_blocker_active.get('instructions')
        if isinstance(instr, dict) and bool(str(instr.get('rework_by') or '').strip()):
            return True
    if not isinstance(stage_resume_doc, dict) or stage_resume_doc.get('target') != 'fix_code':
        return False
    if not str(stage_resume_doc.get('rework_by') or '').strip():
        return False
    leaf = leaf_node(stuck_node)
    if leaf not in FIX_REWORK_LEAVES:
        return False
    sr_mod = stage_resume_doc.get('module')
    stuck_ns = stage_namespace(stuck_node)
    if stuck_ns == 'final_review':
        return sr_mod == 'final-plan'
    if stuck_ns == 'modules':
        if sr_mod in ('partition', 'plan', 'final-plan'):
            return False
        if isinstance(current_scope, str) and current_scope.strip():
            return sr_mod == current_scope
        return True
    if stuck_ns == 'review_plan':
        return False
    return True


def non_review_blocker_allows_direct_switch(blocker, *, expected_stage=None, dirty=None):
    """Single source of truth for whether a non-review stage blocker allows direct provider switch."""
    if blocker is None:
        return True
    if not isinstance(blocker, dict):
        return False
    if dirty is None:
        obs = blocker.get('observed_git')
        if isinstance(obs, dict) and isinstance(obs.get('dirty'), bool):
            dirty = obs['dirty']
    if dirty is True:
        return False
    stage = str(blocker.get('stage') or '')
    if expected_stage is not None:
        if stage != expected_stage:
            return False
    elif stage not in SWITCHABLE_NON_REVIEW_STAGES:
        return False
    if blocker.get('status') != 'blocked':
        return False
    if blocker.get('instructions'):
        return False
    if blocker.get('category') in ('verification_failed', 'human_decision_required', 'unknown_state', 'missing_input'):
        return False
    policy = blocker.get('retry_policy')
    return isinstance(policy, dict) and policy.get('safe_to_retry') is True


def is_readonly_code_review_stage(stage):
    """Return True iff stage is a read-only code review stage (never code_commit or fix_code)."""
    s = str(stage or '')
    return s in CODE_REVIEW_STAGES or s in CODE_RECEIPT_STAGES or leaf_node(s) == 'code_action'


def is_readonly_stage(stage):
    """Single source of truth for stages requiring a clean, read-only checkout (never code_commit or fix_code)."""
    s = str(stage or '')
    return s in ('size_modules', 'partition') or is_readonly_code_review_stage(s)


def classify_non_recovery_blocker_switch(blocker, *, has_replacement=False, active_rework=False):
    """Classify provider-switch eligibility for a quota stop with stage-blocker.json and no recovery.json."""
    if active_rework:
        return 'forbidden_rework', None
    sb_stage = str(blocker.get('stage') or '')
    sb_obs = blocker.get('observed_git')
    sb_dirty = isinstance(sb_obs, dict) and sb_obs.get('dirty') is True
    is_plan_family = sb_stage.startswith('review_plan.')
    is_code_family = is_readonly_code_review_stage(sb_stage)
    if sb_dirty and is_plan_family:
        return 'forbidden_dirty_plan', 'plan_review'
    if sb_dirty and is_code_family:
        return 'after_clean_worktree', 'review'
    if sb_dirty and sb_stage in ('size_modules', 'partition'):
        return 'after_clean_worktree', 'size_modules'
    if is_plan_family or is_code_family:
        direct_ok = review_blocker_allows_direct_switch(
            blocker,
            kind='plan' if is_plan_family else 'code',
            has_recovery=False,
            has_replacement=bool(has_replacement),
            has_decisions=False,
            dirty=sb_dirty,
        )
        return ('direct' if direct_ok else 'after_resume_stage'), ('plan_review' if is_plan_family else 'review')
    direct_ok = non_review_blocker_allows_direct_switch(blocker, dirty=sb_dirty)
    return ('direct' if direct_ok else 'after_resume_stage'), 'generic'


@dataclass(frozen=True)
class AttentionPlan:
    kind: str
    status: str
    switch_eligibility: str  # 'after_pause' | 'direct' | 'not_applicable'


def evaluate_attention_plan(status, attention):
    kind = attention.get('kind') if isinstance(attention, dict) else None
    if kind == 'usage_limit':
        return AttentionPlan(
            kind='usage_limit',
            status=str(status or 'unknown'),
            switch_eligibility='after_pause' if status in ACTIVE_STATUSES else 'direct',
        )
    return AttentionPlan(
        kind=str(kind or 'unknown'),
        status=str(status or 'unknown'),
        switch_eligibility='not_applicable',
    )


@dataclass(frozen=True)
class RecoveryInputs:
    stuck_node: str | None
    node_error: str
    failure_kind: str | None
    is_quota: bool
    recovery_active: dict | None
    stage_blocker_active: dict | None
    has_decisions: bool
    decision_source: str | None = None
    has_replacement: bool = False
    active_rework_fix: bool = False
    pending_commit_state: str | None = None


@dataclass(frozen=True)
class RecoveryPlan:
    mode: str
    kind: str | None
    is_quota: bool
    stale_replacement: bool
    has_valid_replacement: bool
    has_decisions: bool
    stale_recovery_decisions: bool
    has_prerequisites: bool
    blocker_dirty: bool
    blocker_readonly_dirty: bool
    blocker_has_instructions: bool
    non_receipt_blocker_needs_resume: bool
    blocker_needs_resume: bool
    active_rework: bool
    accept_plan_allowed: bool
    resume_target: str | None
    switch_eligibility: str
    ce_artifact_action: str | None
    pending_commit_state: str | None = None
    blocker_verification_failed: bool = False


def evaluate_recovery_plan(inp: RecoveryInputs) -> RecoveryPlan:
    """Evaluate a pure, exhaustive RecoveryPlan shared across run_watch and enforcers."""
    leaf = leaf_node(inp.stuck_node)
    active_rework = bool(inp.active_rework_fix) or active_rework_fix_applies(
        inp.stuck_node, inp.stage_blocker_active,
    )
    pending_commit = inp.pending_commit_state if inp.pending_commit_state in ('prepared_replay', 'hook_or_drift') else None

    if inp.recovery_active is not None:
        kind = inp.recovery_active.get('kind')
        stale_replacement = 'review inputs changed; repeat recovery review' in inp.node_error
        has_valid_replacement = bool(inp.has_replacement) and not stale_replacement
        report = inp.recovery_active.get('report') if isinstance(inp.recovery_active.get('report'), dict) else None
        has_prerequisites = plan_accept_prerequisites_block(report)
        stale_recovery_decisions = stale_replacement and _has_nonempty_strings(
            report.get('decisions') if isinstance(report, dict) else None,
        )
        blk = inp.stage_blocker_active if isinstance(inp.stage_blocker_active, dict) else None
        blk_stage = blk.get('stage') if blk is not None else None
        blk_policy = blk.get('retry_policy') if blk is not None else None
        blk_obs = blk.get('observed_git') if blk is not None else None
        blocker_dirty = isinstance(blk_obs, dict) and blk_obs.get('dirty') is True
        blocker_has_instructions = (
            blk is not None
            and isinstance(blk.get('instructions'), dict)
            and bool(blk['instructions'].get('note'))
        )
        is_receipt_blocker = (
            blk_stage in PLAN_RECEIPT_STAGES if kind == 'plan' else blk_stage in CODE_RECEIPT_STAGES
        )
        non_receipt_blocker_needs_resume = (
            blk is not None
            and not is_receipt_blocker
            and (
                blk.get('category') == 'unknown_state'
                or not (isinstance(blk_policy, dict) and blk_policy.get('safe_to_retry') is True)
            )
        )
        blocker_needs_resume = (
            blk is not None
            and (
                blk.get('category') == 'human_decision_required'
                or inp.decision_source == 'stage_blocker'
                or blocker_has_instructions
                or non_receipt_blocker_needs_resume
            )
        )
        direct_switch_ok = review_blocker_allows_direct_switch(
            blk,
            kind=kind,
            has_recovery=True,
            has_replacement=bool(inp.has_replacement),
            has_decisions=bool(inp.has_decisions) or stale_recovery_decisions,
            dirty=blocker_dirty,
        )
        after_supply_switch_ok = review_blocker_allows_direct_switch(
            blk,
            kind=kind,
            has_recovery=True,
            has_replacement=True,
            has_decisions=False,
            dirty=False,
        )
        resume_target = 'plan_review' if kind == 'plan' else 'review'

        if not inp.is_quota:
            switch_elig = 'not_applicable'
        elif pending_commit is not None:
            switch_elig = 'forbidden_pending_commit'
        elif inp.has_decisions:
            switch_elig = 'forbidden_decisions'
        elif direct_switch_ok:
            switch_elig = 'direct'
        elif blocker_dirty:
            switch_elig = 'forbidden_dirty_plan' if kind == 'plan' else 'after_clean_worktree'
        elif has_valid_replacement:
            switch_elig = 'after_resume_stage'
        elif blocker_needs_resume or not after_supply_switch_ok:
            switch_elig = 'after_supply_and_resume'
        else:
            switch_elig = 'after_supply_review'

        accept_plan_allowed = (kind == 'plan') and not has_prerequisites and pending_commit is None
        ce_action = None
        if (pending_commit is None and kind == 'code' and not inp.is_quota and not inp.has_decisions
                and not blocker_has_instructions and not stale_replacement
                and not has_valid_replacement):
            if inp.recovery_active.get('ce_artifacts') and not inp.recovery_active.get('patch_repair'):
                ce_action = 'resume_artifacts'
            elif inp.recovery_active.get('fresh_ce_run'):
                ce_action = 'fresh_ce_run'
            elif inp.recovery_active.get('patch_repair') or (isinstance(report, dict) and report.get('artifact_failure')):
                ce_action = 'fresh_artifacts'

        return RecoveryPlan(
            mode='plan_recovery' if kind == 'plan' else 'code_recovery',
            kind=kind,
            is_quota=inp.is_quota,
            stale_replacement=stale_replacement,
            has_valid_replacement=has_valid_replacement,
            has_decisions=bool(inp.has_decisions),
            stale_recovery_decisions=stale_recovery_decisions,
            has_prerequisites=has_prerequisites,
            blocker_dirty=blocker_dirty,
            blocker_readonly_dirty=bool(blocker_dirty and kind == 'code' and pending_commit is None),
            blocker_has_instructions=blocker_has_instructions,
            non_receipt_blocker_needs_resume=non_receipt_blocker_needs_resume,
            blocker_needs_resume=False if pending_commit is not None else blocker_needs_resume,
            active_rework=active_rework,
            accept_plan_allowed=accept_plan_allowed,
            resume_target=resume_target if (blocker_needs_resume and pending_commit is None) else None,
            switch_eligibility=switch_elig,
            ce_artifact_action=ce_action,
            pending_commit_state=pending_commit,
            blocker_verification_failed=bool(
                isinstance(inp.stage_blocker_active, dict)
                and inp.stage_blocker_active.get('category') == 'verification_failed'
            ),
        )

    if inp.stage_blocker_active is not None:
        if pending_commit is not None:
            switch_elig = 'forbidden_pending_commit' if inp.is_quota else 'not_applicable'
            resume_target = None
        elif inp.has_decisions:
            switch_elig, resume_target = 'forbidden_decisions', 'generic'
        elif inp.is_quota:
            switch_elig, resume_target = classify_non_recovery_blocker_switch(
                inp.stage_blocker_active,
                has_replacement=inp.has_replacement,
                active_rework=active_rework,
            )
        else:
            switch_elig, resume_target = 'not_applicable', 'generic'
        blk_obs = inp.stage_blocker_active.get('observed_git')
        blocker_dirty = isinstance(blk_obs, dict) and blk_obs.get('dirty') is True
        sb_stage = str(inp.stage_blocker_active.get('stage') or '')
        blocker_readonly_dirty = bool(blocker_dirty and is_readonly_stage(sb_stage) and pending_commit is None)
        return RecoveryPlan(
            mode='stage_blocker',
            kind=None,
            is_quota=inp.is_quota,
            stale_replacement=False,
            has_valid_replacement=False,
            has_decisions=bool(inp.has_decisions),
            stale_recovery_decisions=False,
            has_prerequisites=False,
            blocker_dirty=blocker_dirty,
            blocker_readonly_dirty=blocker_readonly_dirty,
            blocker_has_instructions=bool(inp.stage_blocker_active.get('instructions')),
            non_receipt_blocker_needs_resume=False,
            blocker_needs_resume=(pending_commit is None),
            active_rework=active_rework,
            accept_plan_allowed=False,
            resume_target=resume_target,
            switch_eligibility=switch_elig,
            ce_artifact_action=None,
            pending_commit_state=pending_commit,
        )

    if inp.stuck_node == 'review_plan.plan_result' and 'plan review exhausted:' in inp.node_error:
        mode, switch_elig, accept_ok = 'plan_exhausted', 'not_applicable', (pending_commit is None)
    elif (leaf in ('review_code', 'final_review', 'continued_module_review')
          and (inp.failure_kind == 'max_iterations' or 'exceeded max iterations' in inp.node_error.lower())):
        mode, switch_elig, accept_ok = 'review_exhausted', 'not_applicable', False
    elif inp.is_quota:
        mode = 'bare_quota'
        if pending_commit is not None:
            switch_elig = 'forbidden_pending_commit'
        else:
            switch_elig = 'forbidden_rework' if active_rework else 'direct'
        accept_ok = False
    else:
        mode, switch_elig, accept_ok = 'generic_failure', 'not_applicable', False

    return RecoveryPlan(
        mode=mode,
        kind=None,
        is_quota=inp.is_quota,
        stale_replacement=False,
        has_valid_replacement=False,
        has_decisions=bool(inp.has_decisions),
        stale_recovery_decisions=False,
        has_prerequisites=False,
        blocker_dirty=False,
        blocker_readonly_dirty=False,
        blocker_has_instructions=False,
        non_receipt_blocker_needs_resume=False,
        blocker_needs_resume=False,
        active_rework=active_rework,
        accept_plan_allowed=accept_ok,
        resume_target=None,
        switch_eligibility=switch_elig,
        ce_artifact_action=None,
        pending_commit_state=pending_commit,
    )
