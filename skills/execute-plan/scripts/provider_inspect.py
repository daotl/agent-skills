"""Read-only stopped-run inspection, stage resolution, and binding-token generation for provider switching."""
import base64
import hashlib
import json
import os
import re
import subprocess

from acceptance_cli import REV_RE, archon, require, resolve_run
import implement_context as ic
import linked_run as lr
from plan_acceptance import validate_git
from provider_checkpoint import (
    module_checkpoint_fields,
    read_reconcile_evidence,
    read_simplify_evidence,
    resolve_final_findings_verification,
)
from provider_preflight import diagnose_stop, preflight_route
from provider_route import (
    assess_peer_eligibility,
    evaluate_review_evidence,
    extract_old_route,
)
import recovery_policy as rp
import stage_diagnostics as sd
import stage_state as st_state
import workflow_config as wc


VALID_SCOPES = ('remaining',)
TOKEN_PREFIX = 'sw1.'


def _b64url_encode(raw_bytes):
    return base64.urlsafe_b64encode(raw_bytes).decode('ascii').rstrip('=')


def _b64url_decode(encoded):
    pad = '=' * (-len(encoded) % 4)
    return base64.urlsafe_b64decode((encoded + pad).encode('ascii'))


def encode_token(route_payload, binding_digest):
    """Build a self-describing, integrity-bound token without writing preview state to disk."""
    compact = json.dumps(route_payload, sort_keys=True, separators=(',', ':')).encode('utf-8')
    return f'{TOKEN_PREFIX}{_b64url_encode(compact)}.{binding_digest}'


def decode_token(token):
    """Decode and validate the structural integrity of a switch-context token."""
    require(isinstance(token, str) and token.startswith(TOKEN_PREFIX),
            'invalid switch context token; run switch-context first')
    rest = token[len(TOKEN_PREFIX):]
    encoded, sep, digest = rest.rpartition('.')
    require(sep == '.' and bool(encoded) and bool(re.fullmatch(r'[0-9a-f]{64}', digest)),
            'malformed switch context token; run switch-context again')
    try:
        payload = json.loads(_b64url_decode(encoded).decode('utf-8'))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f'malformed switch context token: {exc}') from exc
    require(isinstance(payload, dict) and set(payload) == {'provider', 'model', 'effort', 'scope'},
            'malformed switch context token payload')
    require(isinstance(payload['provider'], str) and bool(payload['provider'].strip())
            and isinstance(payload['model'], str) and bool(payload['model'].strip())
            and (payload['effort'] is None or (isinstance(payload['effort'], str) and bool(payload['effort'].strip())))
            and isinstance(payload['scope'], str) and payload['scope'] in VALID_SCOPES,
            'malformed route in switch context token')
    require(wc.yaml_safe_scalar(payload['provider'], 'provider') == payload['provider'],
            'malformed provider in switch context token')
    require(wc.yaml_safe_scalar(payload['model'], 'model') == payload['model'],
            'malformed model in switch context token')
    if payload['effort'] is not None:
        require(wc.yaml_safe_scalar(payload['effort'], 'effort') == payload['effort'],
                'malformed effort in switch context token')
    return payload, digest


def compute_authoritative_patch_digest(d, base, head):
    """Compute the SHA-256 hex digest of the authoritative journal-free binary diff for base..head."""
    d.git('merge-base', '--is-ancestor', base, head)
    raw = subprocess.check_output(
        ['git', '--no-optional-locks', *d.REVIEW_DIFF, base, head, *d.review_pathspec()]
    )
    return hashlib.sha256(raw).hexdigest()


def _count_committed_code_findings_rounds(d, scope_name, base_sha, head_sha):
    """Count completed findings rounds committed for scope_name in base_sha..head_sha (never counting interrupted attempts)."""
    expected_subject = f'code review ({scope_name}): apply findings'
    raw = d.git('rev-list', '--format=%s', f'{base_sha}..{head_sha}')
    return sum(1 for line in raw.splitlines() if line == expected_subject)


def _count_committed_plan_rounds(d, rev, head_sha):
    """Count completed plan findings rounds committed in rev..head_sha."""
    expected_subject = 'plan review (plan): apply findings'
    raw = d.git('rev-list', '--format=%s', f'{rev}..{head_sha}')
    return sum(1 for line in raw.splitlines() if line == expected_subject)


def _validate_switchable_blocker(d, blocker, *, expected_stage, scope_ctx, error_msg, reject_dirty=False):
    require(blocker is None or isinstance(blocker, dict), 'invalid stage blocker')
    if blocker is None or blocker.get('module') not in (None, scope_ctx['scope']):
        return None
    require(
        rp.non_review_blocker_allows_direct_switch(
            blocker, expected_stage=expected_stage, dirty=reject_dirty,
        ),
        error_msg,
    )
    sd.check_blocking_before_stage(d, scope_ctx, stage_prefix=expected_stage)
    return blocker


def _preserve_fix_stage_state(
    d, observed_git, stage_blocker_art, stage_resume_art, scope_ctx,
    *, review_route=None, review_peer_eligibility=None, review_was_switched=False,
):
    """Validate parent fix-receipt (stripping stale _recovery_token) and record historical review route provenance."""
    fix_stage = 'final_review.fix_code' if scope_ctx['scope'] == 'final-plan' else 'modules.fix_code'
    _validate_switchable_blocker(
        d, stage_blocker_art, expected_stage=fix_stage, scope_ctx=scope_ctx,
        reject_dirty=observed_git['dirty'],
        error_msg=('dirty ' if observed_git['dirty'] else '') + 'fix stage has an active blocker; '
                  'inspect with stage-status and run resume-stage before switching provider',
    )
    preserved_stage_resume = (sd.matching_stage_resume(d, scope_ctx, 'fix_code')
                              if stage_resume_art is not None else None)
    require(not (preserved_stage_resume or {}).get('rework_by'),
            'active rework authorization cannot transfer to another run; finish the fix in this run')
    validated_fix = d._matching_fix_receipt()
    lock = sd.fix_lock_state(d, validated_fix)
    if lock['has_snapshot']:
        require(preserved_stage_resume is not None,
                'evidence-only fix requires resume-stage --from fix before switching provider')
    ev_notes = sd.fix_instructions(d, scope_ctx['scope'], scope_ctx['base'], observed_git)
    if ev_notes:
        needed = {line for k in ('note', 'supplemental_note') for line in str(ev_notes.get(k) or '').splitlines() if line.strip()}
        carried = {line for k in ('note', 'supplemental_note')
                   for line in str((preserved_stage_resume or {}).get(k) or '').splitlines() if line.strip()}
        require(preserved_stage_resume is not None and needed.issubset(carried),
                'recorded fix decision in fix-evidence requires resume-stage --from fix '
                '(pass --note "<decision>" if the worktree changed) before switching provider')
    require('_fix_authorization' not in validated_fix['report'], 'fix-only authorization cannot cross provider switches')
    if validated_fix.get('pre_switch_review') is True:
        prior_route = validated_fix.get('review_route')
    elif isinstance(review_route, dict) and (review_route.get('provider') or review_route.get('model')):
        prior_route = {
            'provider': review_route.get('provider'),
            'model': review_route.get('model'),
            'effort': review_route.get('effort'),
        }
    else:
        prior_route = None
    prior_peer_elig = (
        validated_fix.get('review_peer_eligibility')
        if validated_fix.get('pre_switch_review') is True and isinstance(validated_fix.get('review_peer_eligibility'), dict)
        else (review_peer_eligibility if isinstance(review_peer_eligibility, dict) else {})
    )
    prior_was_switched = (
        bool(validated_fix.get('review_was_switched'))
        if validated_fix.get('pre_switch_review') is True
        else bool(review_was_switched)
    )
    archived_fix = sd.archive_fix_evidence_dict(validated_fix, sd.optional_artifact(d, 'fix-evidence'))
    preserved_fix_receipt = {
        **archived_fix,
        'report': d.canonical_report(validated_fix['report']),
        'pre_switch_review': True,
        'review_route': prior_route,
        'review_peer_eligibility': prior_peer_elig,
        'review_was_switched': prior_was_switched,
    }
    return preserved_fix_receipt, preserved_stage_resume


def _active_module_budget(parent_home, parent_kind, stored_parent, original_limits, target_kind, active_scope):
    """Determine the active scope's total round budget and already-used rounds before this switch."""
    if target_kind == 'plan':
        if parent_kind == 'switch' and stored_parent.get('resume_mode') == 'normal':
            return stored_parent['current_budget'], stored_parent['used_rounds']
        return wc.read_pinned_limit(parent_home / 'assets', 'review_plan'), 0
    if target_kind == 'final':
        pinned_final = wc.read_pinned_limit(parent_home / 'assets', 'final_review')
        if parent_kind == 'continuation' and stored_parent.get('target_kind') == 'final':
            return stored_parent['new_total_budget'], stored_parent['used_rounds']
        if parent_kind == 'switch' and stored_parent.get('resume_mode') == 'switch_final':
            return stored_parent['current_budget'], stored_parent['used_rounds']
        return pinned_final, 0
    if parent_kind == 'continuation' and stored_parent.get('target_kind') == 'module' and stored_parent.get('scope') == active_scope:
        return stored_parent['new_total_budget'], stored_parent['used_rounds']
    if (parent_kind == 'switch'
            and lr.is_continued_module_switch_mode(stored_parent.get('resume_mode'))
            and stored_parent.get('active_scope') == active_scope):
        return stored_parent['current_budget'], stored_parent['used_rounds']
    return wc.read_pinned_limit(parent_home / 'assets', 'review_code'), 0


def _inspect_pre_partition_stage(d, pctx, *, plan_accepted_by_human):
    """Resolve stage details when no module partition exists yet (plan review or switch_sizing)."""
    plan, rev, head = pctx['plan'], pctx['rev'], pctx['head']
    observed_git = pctx['observed_git']
    parent_home, parent_kind, stored_parent = pctx['parent_home'], pctx['parent_kind'], pctx['stored_parent']
    original_limits = pctx['original_limits']
    arts = pctx['arts']
    acceptance_art = arts['acceptance']
    acceptance_commit_art = arts['acceptance-commit']
    plan_commit_art = arts['plan-commit']

    plan_done = False
    reviewed_sha_for_sizing = None
    plan_journal = str(plan.with_name(plan.stem + '-review.md'))
    allowed_plan_paths = {str(plan), plan_journal}
    if isinstance(acceptance_commit_art, dict) and acceptance_commit_art.get('result') == d.ACCEPTED and head != acceptance_commit_art.get('parent'):
        require(d.committed_plan_result() == d.ACCEPTED,
                'committed plan acceptance disagrees with HEAD; inspect checkout before switching provider')
        plan_done = True
        plan_accepted_by_human = True
        reviewed_sha_for_sizing = head
    elif isinstance(plan_commit_art, dict) and plan_commit_art.get('result') == 'clean' and head != plan_commit_art.get('parent'):
        require(d.committed_plan_result() == 'clean',
                'committed clean plan review disagrees with HEAD; inspect checkout before switching provider')
        plan_done = True
        reviewed_sha_for_sizing = head
    elif isinstance(stored_parent, dict) and stored_parent.get('resume_mode') == 'switch_sizing':
        plan_done = True
        reviewed_sha_for_sizing = stored_parent.get('reviewed_sha_for_sizing')
        require(
            isinstance(reviewed_sha_for_sizing, str)
            and bool(REV_RE.fullmatch(reviewed_sha_for_sizing))
            and reviewed_sha_for_sizing == head,
            'chained switch_sizing HEAD no longer matches stored reviewed_sha_for_sizing; inspect checkout',
        )

    committed_plan_paths = d.git_paths(*d.TREE_PATHS, rev, head)
    extra_committed = sorted(committed_plan_paths - allowed_plan_paths)
    require(not extra_committed,
            f'unexpected committed changes outside plan/journal before sizing: {", ".join(extra_committed)}')

    if plan_done:
        require(arts.get('stage-blocker') is None, 'resolve the sizing blocker with resume-stage before switching provider')
        require(not observed_git['dirty'],
                'working tree or index is dirty at sizing stage; clean or inspect before switching provider')
        lr.canonical_plan_matches(plan, reviewed_sha_for_sizing, head, action_label='provider switch')
        return {
            'resume_mode': 'switch_sizing',
            'stage_resume': sd.matching_stage_resume(d, {'scope': 'partition', 'base': head}, 'size_modules'),
            'first_unfinished_stage': 'size_modules',
            'active_scope': 'partition',
            'base_sha': reviewed_sha_for_sizing,
            'current_budget': original_limits['code_review'],
            'used_rounds': 0,
            'remaining_rounds': original_limits['code_review'],
            'required_stages': ['size_modules', 'implement', 'code_review', 'fix_code'],
            'reviewed_sha_for_sizing': reviewed_sha_for_sizing,
            'plan_accepted_by_human': plan_accepted_by_human,
        }

    require(
        acceptance_art is None,
        'parent run has a recorded uncommitted plan acceptance; '
        'resume the parent run once to commit accepted_by_human before switching provider',
    )
    plan_stage_resume = sd.matching_stage_resume(d, {'scope': 'plan', 'base': rev}, 'plan_review')
    raw_blocker = arts['stage-blocker']
    blocker = raw_blocker or {}
    if raw_blocker is not None and (blocker.get('module') in (None, 'plan')
                                    or str(blocker.get('stage') or '').startswith('review_plan.')):
        require(not sd.needs_decision(blocker),
                'resolve the pending plan review decision before switching provider')
        has_repl = d.file_for('replacement').exists()
        b_instr = blocker.get('instructions')
        if isinstance(b_instr, dict) and b_instr.get('target') == 'plan_review':
            answered = sd.scoped_instructions(d, b_instr, 'plan_review', 'plan', rev, head)
            # Live worktree dirtiness is enforced right below with the plan-draft-specific message.
            can_carry = (
                bool(answered)
                and rp.review_blocker_allows_direct_switch(
                    blocker, kind='plan', has_recovery=d.pending_review('plan'), has_replacement=has_repl, dirty=False,
                )
            )
            require(can_carry, 'resolve the pending plan review decision before switching provider')
            plan_obs = sd.observe_git_state(d, base=rev)
            plan_stage_resume = {
                'schema_version': sd.SCHEMA_VERSION,
                'target': 'plan_review',
                'resume_from': 'review_plan.plan_review',
                'module': 'plan',
                'base': rev,
                'head': head,
                'worktree_digest': sd.worktree_digest(d, plan_obs),
                'dirty': plan_obs['dirty'],
                'commits_ahead': plan_obs['commits_ahead'],
                'changed_paths': plan_obs['changed_paths'],
                'prior_blocker': None,
                **sd.project_instructions(answered),
            }
        else:
            require(not b_instr, 'resolve the pending plan review decision before switching provider')
            require(
                rp.review_blocker_allows_direct_switch(
                    blocker, kind='plan', has_recovery=d.pending_review('plan'), has_replacement=has_repl, dirty=False,
                ),
                'blocked plan review; inspect stage-status and run resume-stage --from plan_review before switching provider',
            )
    recovery = arts['recovery'] or {}
    plan_report = recovery.get('report') if isinstance(recovery, dict) and recovery.get('kind') == 'plan' else None
    if isinstance(plan_report, dict) and plan_report.get('decisions'):
        d.recovered_report()  # Only a valid replacement resolves the stopped plan receipt.
    uncommitted = set(
        observed_git['staged_paths'] + observed_git['unstaged_paths'] + observed_git['untracked_paths']
    )
    require(uncommitted <= {str(plan)},
            'unexpected uncommitted changes outside plan file during plan review; inspect checkout')
    require(not observed_git['dirty'],
            'uncommitted plan draft changes during plan review; inspect/reconcile the draft and run resume-stage --from plan_review (if required) before switching provider, or use acceptance-context + accept-plan and resume the parent run once to commit accepted_by_human before switching at sizing')
    current_budget, carried_used = _active_module_budget(
        parent_home, parent_kind, stored_parent, original_limits, 'plan', 'plan'
    )
    used_rounds = max(carried_used, _count_committed_plan_rounds(d, rev, head))
    remaining_rounds = current_budget - used_rounds
    require(remaining_rounds >= 1,
            'plan review round budget is exhausted; use acceptance-context / accept-plan instead of switching provider')
    return {
        'resume_mode': 'normal',
        'stage_resume': plan_stage_resume,
        'first_unfinished_stage': 'review_plan.plan_review',
        'active_scope': 'plan',
        'base_sha': rev,
        'current_budget': current_budget,
        'used_rounds': used_rounds,
        'remaining_rounds': remaining_rounds,
        'required_stages': ['plan_review', 'size_modules', 'implement', 'code_review', 'fix_code'],
        'reviewed_sha_for_sizing': None,
        'plan_accepted_by_human': plan_accepted_by_human,
    }


def _code_round_usage(d, pctx, scope, fallback_base, carried):
    head = pctx['head']
    adoption = pctx.get('adoption') or {}
    imported = adoption.get('active') or {}
    if imported.get('scope') != scope:
        return max(carried, _count_committed_code_findings_rounds(d, scope, fallback_base, head)), False
    parent = pctx.get('stored_parent') or {}
    matching_child = ((parent.get('_kind') == 'switch' and parent.get('active_scope') == scope)
                      or (parent.get('_kind') == 'continuation' and parent.get('scope') == scope))
    checkpoint = parent['head'] if matching_child else adoption['audit']
    spent = _count_committed_code_findings_rounds(d, scope, checkpoint, head)
    # The receipt's round is counted before its fix is committed. Its fix needs one workflow iteration, not a new round.
    imported_fix = lr.has_seeded_fix(imported)
    spent -= bool(checkpoint == adoption['audit'] and imported_fix and spent)
    return max(carried, imported['used_rounds']) + spent, imported_fix and head == adoption['audit']

def _inspect_code_review_or_fix_stage(
    d, pctx, *, target_kind, active_scope, base_sha, rounds_since_sha, scope_ctx,
    remaining_modules, fix_stage, review_stage, budget_exhausted_msg, dirty_review_msg,
):
    """Shared budget, fix-receipt preservation, and patch-digest inspection for module and final review/fix stages."""
    head = pctx['head']
    observed_git = pctx['observed_git']
    arts = pctx['arts']
    current_budget, carried_used = _active_module_budget(
        pctx['parent_home'], pctx['parent_kind'], pctx['stored_parent'],
        pctx['original_limits'], target_kind, active_scope,
    )
    used_rounds, imported_fix_pending = _code_round_usage(d, pctx, active_scope, rounds_since_sha, carried_used)

    require(not d.rf.active(d), 'fix-only authorization cannot cross provider switches')
    fix_receipt_art = arts['fix-receipt']
    fix_ready = (
        isinstance(fix_receipt_art, dict)
        and fix_receipt_art.get('scope') == active_scope
        and fix_receipt_art.get('base') == base_sha
        and fix_receipt_art.get('sha') == head
        and isinstance(fix_receipt_art.get('report'), dict)
    )
    remaining_rounds = current_budget - used_rounds + bool(fix_ready and imported_fix_pending)
    require(remaining_rounds >= 1, budget_exhausted_msg)
    patch_digest = preserved_fix_receipt = preserved_stage_resume = None
    extra_impl = ['implement'] if remaining_modules else []
    if fix_ready:
        require(not observed_git['protected_paths'],
                f'protected paths modified in worktree: {", ".join(observed_git["protected_paths"])}')
        preserved_fix_receipt, preserved_stage_resume = _preserve_fix_stage_state(
            d, observed_git, arts['stage-blocker'], arts['stage-resume'], scope_ctx,
            review_route=pctx['old_route'],
            review_peer_eligibility=pctx['prior_peer_eligibility'],
            review_was_switched=pctx['parent_was_switched'],
        )
        first_stage = fix_stage
        req_stages = ['fix_code', 'code_review'] + extra_impl
    else:
        raw_blocker = arts['stage-blocker']
        raw_resume = arts['stage-resume']
        blocker = raw_blocker or {}
        resume = raw_resume or {}
        blocked_fix = blocker.get('module') in (None, active_scope) and str(blocker.get('stage')).endswith('.fix_code')
        resumed_fix = resume.get('module') == active_scope and resume.get('target') == 'fix_code'
        require(not (blocked_fix or resumed_fix),
                'restore the matching fix-receipt before switching provider for a pending fix')
        require(not observed_git['dirty'], dirty_review_msg)
        # Stop diagnosis may describe a quota failure even when the review still needs a decision.
        decision = sd.review_decision_state(
            d, scope_ctx, head,
            blocker=raw_blocker, resume=raw_resume, recovery=arts['recovery'],
        )
        require(not decision['blocker_decision_pending'],
                'run resume-stage before switching review provider; use --note for unanswered decisions')
        require(not decision['stale_review_instructions'],
                'restore the original review scope and HEAD before switching review provider')
        if decision['recovery_decision_pending']:
            d.recovered_report()  # Only a valid replacement resolves the stopped receipt.
        has_repl = d.file_for('replacement').exists()
        if decision['blocker_has_review_instructions']:
            can_carry = (
                bool(decision['answered_review_instructions'])
                and rp.review_blocker_allows_direct_switch(
                    blocker, kind='code', has_recovery=d.pending_review('code'), has_replacement=has_repl,
                    dirty=observed_git['dirty'],
                )
            )
            require(can_carry,
                    'run resume-stage before switching review provider; use --note for unanswered decisions')
            rev_obs = sd.observe_git_state(d, base=base_sha)
            preserved_stage_resume = {
                'schema_version': sd.SCHEMA_VERSION,
                'target': 'code_review',
                'resume_from': review_stage,
                'module': active_scope,
                'base': base_sha,
                'head': head,
                'worktree_digest': sd.worktree_digest(d, rev_obs),
                'dirty': rev_obs['dirty'],
                'commits_ahead': rev_obs['commits_ahead'],
                'changed_paths': rev_obs['changed_paths'],
                'prior_blocker': None,
                **sd.project_instructions(decision['answered_review_instructions']),
            }
        else:
            if raw_blocker is not None and decision['blocker_relevant']:
                require(
                    rp.review_blocker_allows_direct_switch(
                        blocker, kind='code', has_recovery=d.pending_review('code'), has_replacement=has_repl,
                        dirty=observed_git['dirty'],
                    ),
                    'blocked code review; inspect stage-status and run resume-stage --from review before switching provider',
                )
            preserved_stage_resume = sd.matching_stage_resume(d, scope_ctx, 'code_review')
        patch_digest = compute_authoritative_patch_digest(d, base_sha, head)
        first_stage = review_stage
        req_stages = ['code_review', 'fix_code'] + extra_impl

    return {
        'first_unfinished_stage': first_stage,
        'current_budget': current_budget,
        'used_rounds': used_rounds,
        'remaining_rounds': remaining_rounds,
        'required_stages': req_stages,
        'patch_digest': patch_digest,
        'fix_receipt': preserved_fix_receipt,
        'stage_resume': preserved_stage_resume,
    }


def _inspect_final_stage(d, pctx, *, groups, scopes, resolved, part_base):
    """Resolve stage details when all modules are resolved and final-plan review/fix is active."""
    require(len(groups) > 1, 'all modules are already completed; nothing left to switch')
    plan, rev, head = pctx['plan'], pctx['rev'], pctx['head']
    observed_git, artifacts, stored_parent = pctx['observed_git'], pctx['artifacts'], pctx['stored_parent']
    arts = pctx['arts']
    scope_ctx, verified, implemented, verification = (
        arts['scope'], arts['verified'], arts['implemented'], arts['verification']
    )

    base_sha = part_base
    last_boundary = resolved[scopes[-1]]
    expected_scope = {'scope': 'final-plan', 'base': part_base, 'plan': str(plan), 'review_plan': str(plan)}
    if scope_ctx is not None:
        if scope_ctx != expected_scope:
            require(
                isinstance(scope_ctx, dict)
                and scope_ctx.get('scope') == scopes[-1]
                and head == last_boundary,
                'parent scope artifact disagrees with final-plan scope',
            )
            verified = implemented = verification = None
            scope_ctx = expected_scope
    else:
        scope_ctx = expected_scope

    journal_base = lr.adoption_journal_base(d, pctx['partition'], last_boundary, head)
    code_log_blob = lr.trusted_code_log_blob(
        d, artifacts, plan, 'final-plan', last_boundary, head,
        stored_parent=stored_parent, scope_base=part_base, journal_base=journal_base,
    )
    lr.validate_preserved_commits_and_config(
        d, plan, rev, part_base, last_boundary, head, expected_code_log_blob=code_log_blob,
        journal_base=journal_base, adoption='historical_base' in pctx['partition']
    )
    require(
        st_state.final_plan_verified_or_boundary(base_sha, head, verified, last_boundary),
        'unverified commits beyond last completed module at final-plan review; inspect checkout before switching provider',
    )
    require(
        not observed_git['protected_paths'],
        f'protected paths modified in worktree: {", ".join(observed_git["protected_paths"])}',
    )
    d._require_inherited_verification(scope_ctx, head, verification)
    if head != last_boundary:
        verification = resolve_final_findings_verification(
            artifacts, 'final-plan', base_sha, head, verification,
        )
    clean_art = lr.read_artifact(artifacts, 'clean', required=False)
    require(clean_art != ['final-plan', base_sha, head],
            'final-plan review already has a clean receipt at HEAD; resume to finish')

    review_state = _inspect_code_review_or_fix_stage(
        d, pctx,
        target_kind='final',
        active_scope='final-plan',
        base_sha=base_sha,
        rounds_since_sha=last_boundary,
        scope_ctx=scope_ctx,
        remaining_modules=[],
        fix_stage='final_review.fix_code',
        review_stage='final_review.code_review',
        budget_exhausted_msg='final review round budget is exhausted; use continue-review-context / continue-review instead',
        dirty_review_msg='working tree or index is dirty at final code review; inspect checkout before switching provider',
    )
    return {
        'resume_mode': 'switch_final',
        'active_scope': 'final-plan',
        'base_sha': base_sha,
        'remaining_modules': [],
        'scope_ctx': scope_ctx,
        'verified': verified,
        'implemented': implemented,
        'verification': verification,
        **review_state,
    }


def _inspect_module_stage(d, pctx, *, partition, scopes, completed, skipped, resolved, part_base, idx):
    """Resolve stage details for an active unfinished module (implement, code_review, or fix_code)."""
    plan, rev, head = pctx['plan'], pctx['rev'], pctx['head']
    observed_git, artifacts, stored_parent = pctx['observed_git'], pctx['artifacts'], pctx['stored_parent']
    arts = pctx['arts']
    scope_ctx, verified, implemented, verification = (
        arts['scope'], arts['verified'], arts['implemented'], arts['verification']
    )

    active_scope = scopes[idx]
    previous = scopes[idx - 1] if idx else None
    default_base = resolved[previous] if idx else part_base
    base_sha = st_state.expected_module_base(active_scope, default_base, pctx.get('adoption'))
    remaining_modules = scopes[idx + 1:]
    expected_scope = ic.build_module_context(
        d, partition, idx, base_sha,
        completed=completed, skipped=skipped,
        approved_sha=rev, plan_str=str(plan),
    )
    legacy_scope = ic.legacy_module_scope(partition, idx, base_sha, plan_str=str(plan))
    transitioned = False
    if scope_ctx is not None:
        if scope_ctx not in (expected_scope, legacy_scope):
            require(
                isinstance(scope_ctx, dict)
                and previous is not None
                and scope_ctx.get('scope') == previous
                and head == base_sha,
                'parent scope artifact disagrees with active module',
            )
            verified = implemented = verification = None
            transitioned = True
        scope_ctx = expected_scope
    else:
        scope_ctx = expected_scope

    journal_base = lr.adoption_journal_base(d, partition, base_sha, head)
    code_log_blob = lr.trusted_code_log_blob(
        d, artifacts, plan, active_scope, base_sha, head, stored_parent=stored_parent, journal_base=journal_base
    )
    lr.validate_preserved_commits_and_config(
        d, plan, rev, part_base, base_sha, head, expected_code_log_blob=code_log_blob,
        journal_base=journal_base, adoption='historical_base' in partition
    )
    clean_art = lr.read_artifact(artifacts, 'clean', required=False)
    require(clean_art != [active_scope, base_sha, head],
            f'module {active_scope} already has a clean review at HEAD; resume to advance')

    review = verified == [active_scope, base_sha, head]
    if review:
        d._require_inherited_verification(scope_ctx, head, verification)
        code_commit = lr.read_artifact(artifacts, 'code-commit', required=False)
        if (isinstance(code_commit, dict) and code_commit.get('result') == 'again'
                and (code_commit.get('scope'), code_commit.get('base')) == (active_scope, base_sha)
                and 'prepare' not in code_commit and 'verification' in code_commit
                and code_commit.get('parent') != head
                and d.git('show', '--no-show-signature', '-s', '--format=%P%n%T', head).splitlines()
                == [code_commit.get('parent'), code_commit.get('tree')]):
            verification = resolve_final_findings_verification(
                artifacts, active_scope, base_sha, head, verification, code_commit=code_commit,
            )
    evidence = {} if transitioned else read_simplify_evidence(
        d, artifacts, active_scope, base_sha, head, implemented, verification, review=review,
    )
    if review:
        stage_prefix = 'continued_module_review' if pctx['parent_kind'] == 'continuation' else 'modules.review_code'
        review_state = _inspect_code_review_or_fix_stage(
            d, pctx,
            target_kind='module',
            active_scope=active_scope,
            base_sha=base_sha,
            rounds_since_sha=base_sha,
            scope_ctx=scope_ctx,
            remaining_modules=remaining_modules,
            fix_stage=f'{stage_prefix}.fix_code',
            review_stage=f'{stage_prefix}.code_review',
            budget_exhausted_msg=(
                f'code review round budget for {active_scope} is exhausted; '
                'use continue-review-context / continue-review instead'
            ),
            dirty_review_msg='working tree or index is dirty at code review; inspect checkout before switching provider',
        )
        return {
            'resume_mode': 'switch_module_review',
            'active_scope': active_scope,
            'base_sha': base_sha,
            'remaining_modules': remaining_modules,
            'scope_ctx': scope_ctx,
            'verified': verified,
            'implemented': implemented,
            'verification': verification,
            **evidence,
            **review_state,
        }

    require(not observed_git['protected_paths'],
            f'protected paths modified in worktree: {", ".join(observed_git["protected_paths"])}')
    require(not evidence or verified is None, 'stale verified marker disagrees with simplify checkpoint')
    require(
        not (isinstance(verified, list) and bool(verified) and verified[0] == active_scope),
        'verified module base or HEAD changed; inspect checkout before switching provider',
    )
    reconcile_evidence = {} if (transitioned or evidence) else read_reconcile_evidence(
        d, artifacts, active_scope, base_sha, head,
    )
    if evidence:
        target = 'simplify'
        required_head_stage = 'simplify'
    elif reconcile_evidence:
        require(sd.matching_stage_resume(d, scope_ctx, 'implement') is None,
                'interrupted reconciliation cleanup; run resume-stage --from implement before switching provider')
        target = 'impl_reconcile'
        required_head_stage = 'implement'
    else:
        target = 'implement'
        required_head_stage = 'implement'
    blocker = _validate_switchable_blocker(
        d, arts['stage-blocker'], expected_stage=f'modules.{target}', scope_ctx=scope_ctx,
        error_msg='blocked module; inspect stage-status and run resume-stage before switching provider',
    )
    preserved_stage_resume = None if transitioned else sd.matching_stage_resume(d, scope_ctx, target)
    adoption = pctx.get('adoption') or {}
    adopted_active = adoption.get('active') or {}
    adopted_partial_start = (
        adopted_active.get('scope') == active_scope
        and adopted_active.get('first_stage') == 'implement'
        and head == adoption.get('audit')
    )
    if observed_git['dirty'] or (not evidence and not reconcile_evidence and head != base_sha and not adopted_partial_start):
        require(preserved_stage_resume is not None,
                'dirty or uncertain module checkout; inspect with stage-status and run resume-stage before switching provider')
    current_budget = pctx['original_limits']['code_review']
    used_rounds = 0
    if target == 'simplify':
        adopted_active = (pctx.get('adoption') or {}).get('active') or {}
        if (adopted_active.get('scope') == active_scope and adopted_active.get('base') == base_sha
                and type(adopted_active.get('used_rounds')) is int and adopted_active['used_rounds'] > 0):
            used_rounds = adopted_active['used_rounds']
        if (pctx['parent_kind'] == 'switch' and isinstance(stored_parent, dict)
                and stored_parent.get('resume_mode') == 'switch_module_simplify'
                and stored_parent.get('active_scope') == active_scope
                and type(stored_parent.get('used_rounds')) is int):
            used_rounds = max(used_rounds, stored_parent['used_rounds'])
    remaining_rounds = current_budget - used_rounds
    resume_mode = 'switch_module_implement'
    if target == 'simplify' and used_rounds > 0:
        require(remaining_rounds > 0,
                f'code review round budget for {active_scope} is exhausted; '
                'use continue-review-context / continue-review instead')
        resume_mode = 'switch_module_simplify'
    return {
        'resume_mode': resume_mode,
        'first_unfinished_stage': f'modules.{target}',
        'active_scope': active_scope,
        'base_sha': base_sha,
        'remaining_modules': remaining_modules,
        'current_budget': current_budget,
        'used_rounds': used_rounds,
        'remaining_rounds': remaining_rounds,
        'required_stages': [required_head_stage, 'code_review', 'fix_code'],
        **evidence,
        **reconcile_evidence,
        'stage_blocker': blocker,
        'scope_ctx': scope_ctx,
        'verified': verified,
        'implemented': implemented,
        'verification': verification,
        'patch_digest': None,
        'fix_receipt': None,
        'stage_resume': preserved_stage_resume,
    }


def _partial_matches_stage_target(
    partial, expected_kind, expected_scope, expected_base, expected_head, expected_patch_sha256,
):
    """Return True iff partial-review metadata targets the active review stage, scope, base, and head without patch conflict."""
    if not isinstance(partial, dict) or partial.get('kind') not in (None, expected_kind):
        return False
    if (
        partial.get('scope') != expected_scope
        or partial.get('base') != expected_base
        or partial.get('head') != expected_head
    ):
        return False
    if expected_kind == 'code' and partial.get('patch_sha256') is not None:
        valid_code_patch = isinstance(expected_patch_sha256, str) and bool(expected_patch_sha256)
        return valid_code_patch and partial.get('patch_sha256') == expected_patch_sha256
    return True


def _partial_matches_binding(
    partial, expected_kind, expected_scope, expected_base, expected_head, expected_patch_sha256,
):
    """Return True iff partial-review metadata matches the full active review binding including code patch digest."""
    if not _partial_matches_stage_target(
        partial, expected_kind, expected_scope, expected_base, expected_head, expected_patch_sha256,
    ):
        return False
    if expected_kind == 'code':
        valid_code_patch = isinstance(expected_patch_sha256, str) and bool(expected_patch_sha256)
        return valid_code_patch and partial.get('patch_sha256') == expected_patch_sha256
    return True


def _select_partial_review(
    artifacts, recovery_art, old_route, *,
    partition, expected_kind, expected_scope, expected_base, expected_head, expected_patch_sha256,
):
    """Select the best non-stale partial-review candidate without cross-stage leakage or shadowing."""
    candidates = []
    direct = lr.read_artifact(artifacts, 'partial-review', required=False)
    if isinstance(direct, dict):
        candidates.append((direct, old_route))
    if isinstance(recovery_art, dict) and isinstance(recovery_art.get('partial_review'), dict):
        rec_kind = recovery_art.get('kind')
        if not ((partition is not None and rec_kind == 'plan') or (partition is None and rec_kind == 'code')):
            candidates.append((recovery_art['partial_review'], old_route))
    switch_ev = lr.read_artifact(artifacts, 'switch-evidence', required=False)
    if isinstance(switch_ev, dict) and isinstance(switch_ev.get('partial_review'), dict):
        ev_old = switch_ev.get('evidence_old_route')
        if not isinstance(ev_old, dict):
            ev_old = switch_ev.get('old_route')
        candidates.append((switch_ev['partial_review'], ev_old if isinstance(ev_old, dict) else old_route))

    same_stage = []
    target_match = None
    for cand, cand_route in candidates:
        if cand.get('kind') not in (None, expected_kind):
            continue
        if partition is not None and cand.get('scope') == 'plan':
            continue
        if partition is None and cand.get('scope') not in (None, 'plan'):
            continue
        same_stage.append((cand, cand_route))
        if _partial_matches_binding(
            cand, expected_kind, expected_scope, expected_base, expected_head, expected_patch_sha256,
        ):
            return cand, cand, cand, cand_route
        if target_match is None and _partial_matches_stage_target(
            cand, expected_kind, expected_scope, expected_base, expected_head, expected_patch_sha256,
        ):
            target_match = (cand, cand_route)

    if target_match is not None:
        cand, cand_route = target_match
        return cand, cand, cand, cand_route
    if same_stage:
        cand, cand_route = same_stage[0]
        return cand, None, None, cand_route
    return None, None, None, old_route


def token_for_binding(requested_route, binding):
    """Encode the single-use switch binding token from a canonical binding dictionary."""
    binding_digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode('utf-8')).hexdigest()
    return encode_token(requested_route, binding_digest)


def _build_switch_preview(
    *, run, record, run_id, root_run_id, cwd, gitdir, plan, rev, expected_branch, head,
    stage_info, observed_git, wt_digest, patch_digest, original_limits, completed, skipped,
    plan_accepted_by_human, old_route, requested_route, preflight, peer_eligibility,
    evidence_reuse, stop_diag, recovery_art, stage_blocker_art,
):
    """Build the integrity-bound preview token, operator conditions, and context payload."""
    provider = requested_route['provider']
    model = requested_route['model']
    effort = requested_route['effort']
    scope = requested_route['scope']
    parent_status = run['status']
    pause_meta = run.get('metadata', {}).get('operator_pause')
    parent_stopped_at = (
        run.get('completed_at')
        or (pause_meta.get('pausedAt') if isinstance(pause_meta, dict) else None)
        or run.get('last_activity_at')
    )
    attempt_binding = {
        'parent_status': parent_status,
        'parent_stopped_at': parent_stopped_at,
        'first_failed_node': record.get('first_failed_node') if isinstance(record, dict) else None,
        'recovery_generation': recovery_art.get('generation') if isinstance(recovery_art, dict) else None,
        'blocker_attempt': stage_blocker_art.get('attempt') if isinstance(stage_blocker_art, dict) else None,
    }
    binding = {
        'run_id': run_id, 'root_run_id': root_run_id, 'attempt': attempt_binding,
        'workspace': str(cwd), 'git_dir': str(gitdir), 'plan': str(plan), 'rev': rev,
        'branch': expected_branch, 'head': head, 'base': stage_info['base_sha'],
        'patch_sha256': patch_digest, 'worktree_digest': wt_digest,
        'resume_mode': stage_info['resume_mode'],
        'first_unfinished_stage': stage_info['first_unfinished_stage'],
        'active_scope': stage_info['active_scope'],
        'used_rounds': stage_info['used_rounds'],
        'current_budget': stage_info['current_budget'],
        'remaining_rounds': stage_info['remaining_rounds'],
        'original_limits': original_limits, 'completed': completed, 'skipped': skipped,
        'module_evidence': {key: stage_info.get(key) for key in (
            'scope_ctx', 'implemented', 'verification', 'verified', 'stage_resume', 'stage_blocker', 'fix_receipt',
        )},
        **module_checkpoint_fields(stage_info),
        'adoption_resume': stage_info.get('adoption_resume'),
        'adoption_baseline': stage_info.get('adoption_baseline'),
        'requested_route': requested_route, 'resolved_route': preflight['resolved'],
        'peer_eligibility': peer_eligibility, 'evidence_reuse': evidence_reuse,
        'plan_accepted_by_human': plan_accepted_by_human,
    }
    eligible = preflight['passed']
    token = token_for_binding(requested_route, binding) if eligible else None

    conditions = [
        f"Switches execution route for scope '{scope}' (all remaining unfinished stages) from "
        f"{old_route.get('provider') or 'unknown'}/{old_route.get('model') or 'unknown'} "
        f"(effort={old_route.get('effort') or 'unspecified'}) to {provider}/{model} "
        f"(effort={effort or 'default'}) without modifying repo config, global Archon defaults, or other projects.",
        f"Resumes at first unfinished stage '{stage_info['first_unfinished_stage']}' "
        f"(scope: {stage_info['active_scope']}, HEAD: {head[:12]}) "
        'without skipping any module, restarting plan review, or requesting a second plan approval.',
        f"Preserves remaining review budget ({stage_info['remaining_rounds']} remaining of "
        f"{stage_info['current_budget']} total; {stage_info['used_rounds']} committed findings round(s) used; "
        'interrupted attempt is not counted as a findings round).',
    ]
    if evidence_reuse['has_partial_evidence']:
        conditions.append(
            f"Preserves {evidence_reuse['reuse_count']} completed role result(s) under their original model provenance "
            f"and schedules {evidence_reuse['rerun_count']} remaining/incompatible role(s) on {provider}/{model}."
        )
    if peer_eligibility['coincides_with_primary']:
        conditions.append(peer_eligibility['reason'])
    if stop_diag['category'] == 'human_decision_required':
        conditions.append(
            'WARNING: Parent stop includes pending human product decisions; switching providers will not answer them.'
        )

    context = {
        'eligible': eligible, 'token': token, 'run_id': run_id, 'root_run_id': root_run_id,
        'parent_status': parent_status, 'parent_stopped_at': parent_stopped_at,
        'plan': str(plan), 'rev': rev, 'branch': expected_branch, 'head': head,
        'base': stage_info['base_sha'], 'patch_sha256': patch_digest,
        'worktree_state': {
            'dirty': observed_git['dirty'],
            'staged_paths': observed_git['staged_paths'],
            'unstaged_paths': observed_git['unstaged_paths'],
            'untracked_paths': observed_git['untracked_paths'],
            'worktree_digest': wt_digest,
        },
        'stop_diagnosis': stop_diag,
        **({'adoption_evidence_retry': stage_info['adoption_resume']['receipt_retry']}
           if (stage_info.get('adoption_resume') or {}).get('receipt_retry') else {}),
        'route': {
            'old': old_route,
            'requested': preflight['requested'],
            'resolved': preflight['resolved'],
            'observed': preflight['observed'],
        },
        'preflight': {
            'passed': preflight['passed'],
            'cli_reachable': preflight['cli_reachable'],
            'cli_path': preflight['cli_path'],
            'workflow_adapter_available': preflight['workflow_adapter_available'],
            'installed_providers': preflight['installed_providers'],
            'execution_path': preflight['execution_path'],
            'unsupported_capabilities': preflight['unsupported_capabilities'],
            'checks': preflight['checks'],
            'actionable_instructions': preflight['actionable_instructions'],
        },
        'resume_plan': {
            'scope': scope,
            'resume_mode': stage_info['resume_mode'],
            'first_unfinished_stage': stage_info['first_unfinished_stage'],
            'active_scope': stage_info['active_scope'],
            'required_stages': stage_info['required_stages'],
            'used_rounds': stage_info['used_rounds'],
            'current_budget': stage_info['current_budget'],
            'remaining_rounds': stage_info['remaining_rounds'],
            'original_limits': original_limits,
            'completed_modules': list(completed),
            'skipped_modules': list(skipped),
            'remaining_modules': stage_info.get('remaining_modules', []),
            'plan_accepted_by_human': plan_accepted_by_human,
        },
        'evidence_reuse': evidence_reuse,
        'peer_eligibility': peer_eligibility,
        'conditions': conditions,
        'actionable_instructions': preflight['actionable_instructions'],
    }
    return context, attempt_binding, binding


def inspect_switch(
    d, run_id, provider, model, effort, scope,
    *, probe=False, ignore_switch_id=None, archon_fn=None,
    adapter_inspector=None, probe_fn=None, which_fn=None, run_fn=None, same_route_retry=False,
):
    """Inspect a stopped execute-plan run, evaluate preflight/evidence/peer eligibility, and build a preview context."""
    call_archon = archon if archon_fn is None else archon_fn
    run, record, cwd, gitdir, common, project_id, artifacts, inputs, (parent_home, parent_kind, parent_child_id) = resolve_run(
        run_id,
        allowed_statuses=('failed', 'paused', 'cancelled'),
        status_message='run must be failed, paused, or cancelled before switching provider (stop or pause it first)',
        missing_marker_message='missing run artifact run: execute-plan-run.json',
        archon_fn=call_archon,
        check_runtime=lr.resolve_parent_runtime,
    )
    lr.require_unclaimed(gitdir, run_id, ignore_switch_id=ignore_switch_id)

    rev = inputs['rev']
    validate_git(d)
    plan = d.plan_path(inputs['plan'])
    expected_branch = lr.existing_run_branch(d, plan, rev)
    require(d.git('branch', '--show-current') == expected_branch,
            'not on the run branch for this plan and revision')
    d.git('cat-file', '-e', f'{rev}:{plan}')

    plan_art = lr.read_artifact(artifacts, 'plan', required=True)
    require(plan_art == str(plan), 'parent plan artifact disagrees with run inputs')

    head = d.head()
    lr.require_approved_ancestor(d, rev, head)
    lr.check_no_pending_commit_intent(artifacts, head, action_label='switching provider')

    root_run_id, original_limits, stored_parent = lr.validate_parent_chain(
        gitdir, parent_home, artifacts, parent_kind, parent_child_id, run_id
    )
    lr.require_config_unchanged(d, rev, head)

    old_route = extract_old_route(run, parent_home, artifacts, stored_parent=stored_parent)
    prior_route_ctx, prior_peer_eligibility, _ = lr.read_inherited_route_context(
        parent_home, stored_parent=stored_parent
    )
    parent_was_switched = bool(
        prior_route_ctx is not None
        or (isinstance(stored_parent, dict) and stored_parent.get('_kind') == 'switch')
    )
    stop_diag = diagnose_stop(run, record, artifacts)

    partition = lr.read_artifact(artifacts, 'partition', required=False)
    completed = lr.read_artifact(artifacts, 'completed', required=False) or {}
    skipped = lr.read_artifact(artifacts, 'skipped', required=False) or {}
    scope_ctx = lr.read_artifact(artifacts, 'scope', required=False)
    verified = lr.read_artifact(artifacts, 'verified', required=False)
    implemented = lr.read_artifact(artifacts, 'implemented', required=False)
    verification = lr.read_artifact(artifacts, 'verification', required=False)
    fix_receipt_art = lr.read_artifact(artifacts, 'fix-receipt', required=False)
    stage_resume_art = lr.read_artifact(artifacts, 'stage-resume', required=False)
    stage_blocker_art = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    recovery_art = lr.read_artifact(artifacts, 'recovery', required=False)
    acceptance_art = lr.read_artifact(artifacts, 'acceptance', required=False)
    acceptance_commit_art = lr.read_artifact(artifacts, 'acceptance-commit', required=False)
    plan_commit_art = lr.read_artifact(artifacts, 'plan-commit', required=False)

    env_view = {
        **os.environ,
        'ARTIFACTS_DIR': str(artifacts),
        'INPUTS_REV': rev,
        'INPUTS_PLAN': str(plan),
        'INPUTS_HOME': str(parent_home),
    }
    saved_env = {k: os.environ.get(k) for k in ('ARTIFACTS_DIR', 'INPUTS_REV', 'INPUTS_PLAN', 'INPUTS_HOME')}
    try:
        os.environ.update(env_view)
        observed_git = sd.observe_git_state(d)
        patch_digest = modules_state = preserved_fix_receipt = preserved_stage_resume = reviewed_sha_for_sizing = None
        has_modules_state = False
        prior_resolved_count = 0
        plan_accepted_by_human = bool(acceptance_art is not None or acceptance_commit_art is not None)
        if not plan_accepted_by_human and isinstance(stored_parent, dict):
            plan_accepted_by_human = bool(stored_parent.get('plan_accepted_by_human'))
        if not plan_accepted_by_human:
            plan_log = plan.with_name(plan.stem + '-review.md')
            if plan_log.is_file() and not plan_log.is_symlink():
                try:
                    if re.search(rf'^## plan @ [0-9a-f]+ — {re.escape(d.ACCEPTED)}$', plan_log.read_text(encoding='utf-8'), re.M):
                        plan_accepted_by_human = True
                except OSError:
                    pass

        pctx = {
            'plan': plan, 'rev': rev, 'head': head, 'observed_git': observed_git,
            'artifacts': artifacts, 'parent_home': parent_home, 'parent_kind': parent_kind, 'partition': partition,
            'stored_parent': stored_parent, 'original_limits': original_limits,
            'old_route': old_route, 'prior_peer_eligibility': prior_peer_eligibility,
            'parent_was_switched': parent_was_switched,
            'arts': {
                'scope': scope_ctx, 'verified': verified, 'implemented': implemented,
                'verification': verification, 'fix-receipt': fix_receipt_art,
                'stage-resume': stage_resume_art, 'stage-blocker': stage_blocker_art, 'recovery': recovery_art,
                'acceptance': acceptance_art, 'acceptance-commit': acceptance_commit_art,
                'plan-commit': plan_commit_art,
            },
        }
        from adoption_evidence import evidence_switch_stage, inspect_evidence_switch, receipt_rejection
        from run_watch import extract_failure
        _, node_error, _ = extract_failure(record)
        retry = (receipt_rejection(artifacts, stop_diag['stuck_node'], node_error, record)
                 if stop_diag['category'] == 'invalid_response' else None)
        adoption_resume = inspect_evidence_switch(d, artifacts, stop_diag, retry=retry)
        if same_route_retry:
            require(retry is not None and adoption_resume and adoption_resume.get('receipt_retry'),
                    'expected a stopped adoption with a rejected evidence receipt')
            require(old_route.get('provider') and old_route.get('model'),
                    'old provider route is not known; use switch-context with an explicit provider and model')
            provider, model, effort = (wc.yaml_safe_scalar(old_route[k], k) if old_route.get(k) else None
                                       for k in ('provider', 'model', 'effort'))
        adopted = lr.read_artifact(artifacts, 'adoption', required=False) or lr.read_artifact(
            artifacts, 'adoption-baseline', required=False)
        pctx['adoption'] = adopted
        if adoption_resume:
            require(partition is not None, 'invalid adoption evidence checkout')
            groups, scopes, resolved, _ = lr.validate_partition_and_progress(d, rev, partition, completed, skipped, head)
            modules_state, has_modules_state = lr.validate_modules_state(
                artifacts, plan, rev, partition, groups, scopes, completed, skipped, head)
            prior_resolved_count = len(resolved)
            stage_info = evidence_switch_stage(adoption_resume, scopes[prior_resolved_count:], scope_ctx,
                                               original_limits['code_review'])
        elif partition is None:
            stage_info = _inspect_pre_partition_stage(d, pctx, plan_accepted_by_human=plan_accepted_by_human)
            preserved_stage_resume = stage_info.get('stage_resume')
            reviewed_sha_for_sizing = stage_info['reviewed_sha_for_sizing']
            plan_accepted_by_human = stage_info['plan_accepted_by_human']
        else:
            groups, scopes, resolved, part_base = lr.validate_partition_and_progress(
                d, rev, partition, completed, skipped, head
            )
            lr.canonical_plan_matches(plan, partition['reviewed_sha'], head, action_label='provider switch')
            modules_state, has_modules_state = lr.validate_modules_state(
                artifacts, plan, rev, partition, groups, scopes, completed, skipped, head
            )
            prior_resolved_count = len(resolved)
            if prior_resolved_count == len(scopes):
                stage_info = _inspect_final_stage(
                    d, pctx, groups=groups, scopes=scopes, resolved=resolved, part_base=part_base,
                )
            else:
                stage_info = _inspect_module_stage(
                    d, pctx, partition=partition, scopes=scopes, completed=completed, skipped=skipped,
                    resolved=resolved, part_base=part_base, idx=prior_resolved_count,
                )
            scope_ctx = stage_info['scope_ctx']
            verified = stage_info['verified']
            implemented = stage_info['implemented']
            verification = stage_info['verification']
            patch_digest = stage_info['patch_digest']
            preserved_fix_receipt = stage_info['fix_receipt']
            preserved_stage_resume = stage_info['stage_resume']

        if adopted is not None and not adoption_resume:
            stage_info['adoption_baseline'] = adopted
        lock = sd.fix_lock_state(d, fix_receipt_art)
        if lock['locked']:
            require(not lock['capture_pending'] and not lock['missing_snapshot']
                    and preserved_fix_receipt is not None and 'non_test_snapshot' in preserved_fix_receipt,
                    'pending evidence-only recovery; restore the original fix receipt and resume before switching provider')
        required = stage_info['required_stages']
        if 'implement' in required and d.simplify_config()['enabled']:
            required.insert(required.index('implement') + 1, 'simplify')
        elif stage_info['first_unfinished_stage'] == 'modules.simplify' and stage_info['remaining_modules']:
            required.append('implement')
        observed_git = sd.observe_git_state(d, base=stage_info['base_sha'])
        wt_digest = sd.worktree_digest(d, observed_git)
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    expected_kind = 'plan' if stage_info['active_scope'] == 'plan' else 'code'
    is_review_stage = stage_info['first_unfinished_stage'].endswith(('.plan_review', '.code_review'))
    partial_for_evidence = partial_for_peer = partial_for_state = None
    evidence_old_route = old_route
    if is_review_stage:
        partial_for_evidence, partial_for_peer, partial_for_state, evidence_old_route = _select_partial_review(
            artifacts, recovery_art, old_route,
            partition=partition,
            expected_kind=expected_kind,
            expected_scope=stage_info['active_scope'],
            expected_base=stage_info['base_sha'],
            expected_head=head,
            expected_patch_sha256=patch_digest,
        )

    requested_route = {'provider': provider, 'model': model, 'effort': effort, 'scope': scope}
    preflight = preflight_route(
        requested_route, stage_info['required_stages'], probe=probe,
        run_fn=run_fn, which_fn=which_fn, adapter_inspector=adapter_inspector, probe_fn=probe_fn,
    )
    recovery_for_peer = (
        None
        if (
            isinstance(recovery_art, dict)
            and (
                (partition is not None and recovery_art.get('kind') == 'plan')
                or (partition is None and recovery_art.get('kind') == 'code')
            )
        )
        else recovery_art
    )
    peer_eligibility = assess_peer_eligibility(
        requested_route,
        partial_review=partial_for_peer,
        recovery=recovery_for_peer,
        prior_peer_eligibility=prior_peer_eligibility,
    )
    evidence_reuse = evaluate_review_evidence(
        partial_for_evidence,
        expected_kind=expected_kind,
        expected_scope=stage_info['active_scope'],
        expected_base=stage_info['base_sha'],
        expected_head=head,
        expected_patch_sha256=patch_digest,
        old_route=evidence_old_route,
        new_route=requested_route,
    )
    context, attempt_binding, binding = _build_switch_preview(
        run=run, record=record, run_id=run_id, root_run_id=root_run_id,
        cwd=cwd, gitdir=gitdir, plan=plan, rev=rev, expected_branch=expected_branch, head=head,
        stage_info=stage_info, observed_git=observed_git, wt_digest=wt_digest, patch_digest=patch_digest,
        original_limits=original_limits, completed=completed, skipped=skipped,
        plan_accepted_by_human=plan_accepted_by_human, old_route=old_route,
        requested_route=requested_route, preflight=preflight, peer_eligibility=peer_eligibility,
        evidence_reuse=evidence_reuse, stop_diag=stop_diag,
        recovery_art=recovery_art, stage_blocker_art=stage_blocker_art,
    )
    state = {
        'cwd': cwd, 'gitdir': gitdir, 'common': common, 'project_id': project_id,
        'runs_dir': artifacts.parent, 'parent_artifacts': artifacts, 'parent_home': parent_home,
        'partition': partition, 'completed': completed, 'skipped': skipped, 'scope_ctx': scope_ctx,
        'verified': verified, 'implemented': implemented, 'verification': verification,
        'modules_state': modules_state, 'has_modules_state': has_modules_state,
        'fix_receipt': preserved_fix_receipt, 'stage_resume': preserved_stage_resume,
        'stage_blocker': stage_info.get('stage_blocker'),
        **module_checkpoint_fields(stage_info),
        'partial_review': partial_for_state, 'evidence_old_route': evidence_old_route,
        'adoption_resume': stage_info.get('adoption_resume'), 'adoption_baseline': stage_info.get('adoption_baseline'),
        'prior_resolved_count': prior_resolved_count,
        'reviewed_sha_for_sizing': reviewed_sha_for_sizing, 'attempt_binding': attempt_binding,
        'binding': binding, 'adapter': preflight.get('_adapter'),
    }
    return context, state
