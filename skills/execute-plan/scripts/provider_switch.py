"""Human-authorized execution-model/provider switch orchestration, seeding, and CLI dispatch."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from acceptance_cli import (
    GIT_OVERRIDES,
    absolute,
    archon,
    require,
    validate_run_uuid,
)
import linked_run as lr
from plan_acceptance import run_identity, validate_git
from provider_checkpoint import seed_module_checkpoints
from provider_inspect import (
    VALID_SCOPES,
    decode_token,
    inspect_switch,
    module_checkpoint_fields,
    token_for_binding,
)
from provider_preflight import evaluate_live_probe
from provider_routing import (
    RoutingMismatchError,
    ensure_child_terminal,
    locate_child_run,
    verify_switch_routing,
)
import stage_diagnostics as sd
import workflow_config as wc


SWITCH_DIR_NAME = lr.SWITCH_DIR_NAME
_ACTIVE_CHILD_STATUSES = frozenset({'running', 'pending', 'queued'})
_NON_TERMINAL_CHILD_STATUSES = frozenset({'running', 'pending', 'queued', 'paused'})
_PENDING_VERIFICATION_STATUSES = frozenset({
    'metadata_only_pending_provider_event',
    'unverified_no_provider_event',
    'started_pending_provider_event',
    'pending',
    'effort_unverified',
})
_DEFAULT_DETACHED_POLL_TIMEOUT_SECONDS = 5.0
_DEFAULT_POLL_INTERVAL_SECONDS = 0.25
_ARCHON_LAUNCH_TIMEOUT_SECONDS = 60
# A driver killed between writing the retry dispatch intent and Archon creating the child leaves an
# intent with no child. Before treating it as stale, wait twice the launch timeout for a delayed child.
_RETRY_DISPATCH_GRACE_SECONDS = 2 * _ARCHON_LAUNCH_TIMEOUT_SECONDS
_RETRY_DISPATCH_POLL_SECONDS = 5.0
_DEFAULT_FG_WAIT_STEP_SECONDS = 2


def _validate_scope(raw):
    require(isinstance(raw, str) and raw.strip(), '--scope must be nonempty')
    scope = raw.strip()
    if scope not in VALID_SCOPES:
        raise ValueError(
            f'unsupported --scope {scope!r}; currently only "remaining" is supported '
            '(narrower stage-only scopes may be added later)'
        )
    return scope


def arguments(command, argv):
    description = (
        'Run from the exact stopped/paused execute-plan worktree root. '
        + ('Preview an execution-model/provider switch, run preflight capability checks, and issue a single-use binding token (read-only).'
           if command == 'switch-context'
           else 'Authorize and execute a provider/model switch for remaining unfinished stages, preserving worktree, commits, budgets, and evidence.')
    )
    parser = argparse.ArgumentParser(
        prog=f'execute_plan.py {command}',
        allow_abbrev=False,
        description=description,
    )
    parser.add_argument('--run', required=True, help='full canonical Archon workflow run UUID')
    if command == 'switch-context':
        parser.add_argument('--provider', required=True, help='target Archon provider/adapter name (e.g. agy, claude, codex, pi)')
        parser.add_argument('--model', required=True, help='exact target model identifier (never silently substituted)')
        parser.add_argument('--effort', default=None, help='target reasoning effort (e.g. low, medium, high)')
        parser.add_argument('--scope', default='remaining', help='switch scope (remaining)')
        parser.add_argument('--probe', action='store_true',
                            help='explicitly authorize a minimal synthetic live probe request')
    else:
        parser.add_argument('--context', required=True, help='single-use binding token from switch-context')
        parser.add_argument('--provider', default=None, help='optional cross-check against token provider')
        parser.add_argument('--model', default=None, help='optional cross-check against token model')
        parser.add_argument('--effort', default=None, help='optional cross-check against token effort')
        parser.add_argument('--scope', default=None, help='optional cross-check against token scope')
        parser.add_argument('--reason', required=True, help='human reason for switching provider/model')
        parser.add_argument('--authorized-by', help='human who authorized this provider switch')
        parser.add_argument('--executed-by', help='agent executing on behalf of that human (omit for direct human)')
        parser.add_argument('--probe', action='store_true',
                            help='explicitly authorize a minimal synthetic live probe during preflight')
        parser.add_argument('--detach', action='store_true',
                            help='launch switched child run detached (re-attach watcher with watch-run)')

    args = parser.parse_args(argv)
    validate_run_uuid(args.run)

    if command == 'switch-context':
        args.provider = wc.yaml_safe_scalar(args.provider, 'provider')
        args.model = wc.yaml_safe_scalar(args.model, 'model')
        if args.effort is not None:
            args.effort = wc.yaml_safe_scalar(args.effort, 'effort')
        args.scope = _validate_scope(args.scope)
    else:
        lr.jump_actors(args)
        require(isinstance(args.reason, str) and bool(args.reason.strip()), 'nonempty --reason required')
        args.reason = args.reason.strip()
        args.context = args.context.strip()
        token_route, _ = decode_token(args.context)
        for field in ('provider', 'model', 'effort', 'scope'):
            val = getattr(args, field)
            if val is not None:
                cleaned = _validate_scope(val) if field == 'scope' else wc.yaml_safe_scalar(val, field)
                require(
                    cleaned == token_route[field],
                    f'requested {field} {cleaned!r} differs from preview token {field} {token_route[field]!r}; re-run switch-context',
                )
            setattr(args, field, token_route[field])
    return args


def _parent_launch_lock_path(gitdir, parent_run_id):
    """Store per-parent launch lock outside switch_dir so rollback can remove switch_dir cleanly on all platforms."""
    return lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / 'by-parent' / f'{parent_run_id}.launch.lock')


@contextmanager
def _try_launch_lock(d, lock_path):
    """Non-blocking exclusive flock guarding one in-flight switch launch across processes."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with d.exclusive_file_lock(lock_path, 'a+b', blocking=False):
            yield
    except BlockingIOError:
        raise BlockingIOError('switch launch already in progress') from None


def _switch_limits(ctx):
    resume = ctx['resume_plan']
    mode = resume['resume_mode']
    limits = dict(resume['original_limits'])
    extra = {'continued_module_review': limits['code_review']}
    if mode == 'normal':
        limits['plan_review'] = resume['remaining_rounds']
    elif mode in ('switch_module_review', 'switch_adoption_evidence'):
        extra = {'continued_module_review': resume['remaining_rounds']}
    elif mode == 'switch_final':
        limits['final_review'] = resume['remaining_rounds']
    return limits, extra


def _write_json_atomic(path, payload):
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False), encoding='utf-8')
    tmp.replace(path)


def _verify_abandoned_pause_recovery(switch_dir, stored_rec, ctx, state):
    """Allow pending-claim recovery across our own paused->cancelled abandon when all live bindings still match."""
    marker = lr.read_json_file(switch_dir / 'abandoned-parent.json', required=False, label='abandoned parent marker')
    if not isinstance(marker, dict) or marker.get('parent_run_id') != ctx['run_id']:
        return False
    if stored_rec.get('parent_status') != 'paused' or ctx.get('parent_status') != 'cancelled':
        return False
    stored_token = stored_rec.get('token')
    stored_att = stored_rec.get('attempt_binding')
    live_binding = state.get('binding')
    if (
        not isinstance(stored_token, str) or not stored_token
        or not isinstance(stored_att, dict)
        or stored_att.get('parent_status') != 'paused'
        or not isinstance(live_binding, dict)
        or not isinstance(live_binding.get('attempt'), dict)
    ):
        return False
    adjusted = dict(live_binding)
    adjusted['attempt'] = {
        **live_binding['attempt'],
        'parent_status': stored_att['parent_status'],
        'parent_stopped_at': stored_att.get('parent_stopped_at'),
    }
    return token_for_binding(ctx['route']['requested'], adjusted) == stored_token


def _inspect_and_verify_switch_token(
    d, args, *, ignore_switch_id=None, switch_dir=None, stored_rec=None,
    archon_fn=None, adapter_inspector=None, probe_fn=None, which_fn=None, run_fn=None,
):
    # Always inspect with probe=False first so a forged/stale --context token can never trigger a billable live probe.
    ctx, state = inspect_switch(
        d, args.run, args.provider, args.model, args.effort, args.scope,
        probe=False,
        ignore_switch_id=ignore_switch_id,
        archon_fn=archon_fn,
        adapter_inspector=adapter_inspector,
        probe_fn=probe_fn,
        which_fn=which_fn,
        run_fn=run_fn,
    )
    if not ctx['eligible']:
        reasons = '; '.join(ctx['actionable_instructions']) or 'preflight failed'
        raise ValueError(f'provider switch preflight failed: {reasons}')
    if ctx['token'] != args.context:
        if not (
            switch_dir is not None
            and isinstance(stored_rec, dict)
            and _verify_abandoned_pause_recovery(switch_dir, stored_rec, ctx, state)
        ):
            raise ValueError('switch context changed since inspection; re-run switch-context and confirm again')
    if args.probe:
        observed, probe_check, unsup_cap, probe_instr = evaluate_live_probe(
            ctx['route']['requested'],
            state.get('adapter') or {},
            run_fn=run_fn,
            probe_fn=probe_fn,
        )
        ctx['route']['observed'] = observed
        checks = [c for c in ctx['preflight']['checks'] if c.get('name') != 'live_probe']
        checks.append(probe_check)
        ctx['preflight']['checks'] = checks
        if unsup_cap:
            ctx['preflight']['unsupported_capabilities'].append(unsup_cap)
        if probe_instr:
            ctx['preflight']['actionable_instructions'].append(probe_instr)
            ctx['actionable_instructions'] = list(ctx['preflight']['actionable_instructions'])
        ctx['preflight']['passed'] = all(c['status'] != 'fail' for c in checks)
        ctx['eligible'] = ctx['preflight']['passed']
        if not ctx['eligible']:
            reasons = '; '.join(ctx['actionable_instructions']) or 'live probe failed'
            raise ValueError(f'provider switch preflight failed: {reasons}')
    return ctx, state


def _rollback_switch_claim(d, gitdir, claim_path, switch_dir, *, expected_head=None,
                           expected_wt_digest=None, base_sha=None, artifacts_dir=None,
                           plan_str=None, rev=None, allow_claimed_rollback=False,
                           no_child_observed=False, discard_child=False):
    """Remove claim_path and switch_dir when no child run mutated the checkout.

    no_child_observed means the launch path proved that no child run exists, so the retry
    dispatch intent has not protected any collected evidence and must not wedge the one retry.
    discard_child means the child is stopped and its work does not count: it routed to the wrong
    model or never reached a provider. The checkout must still be unchanged, so it is rechecked here.
    """
    if discard_child:
        require(expected_head is not None and expected_wt_digest is not None,
                'discarding a switched child requires the expected checkout state')
        allow_claimed_rollback = True
    if expected_head is not None and expected_wt_digest is not None:
        env_keys = ('ARTIFACTS_DIR', 'INPUTS_PLAN', 'INPUTS_REV')
        saved = {k: os.environ.get(k) for k in env_keys}
        temp_art = None
        try:
            if artifacts_dir is not None:
                os.environ['ARTIFACTS_DIR'] = str(artifacts_dir)
            elif 'ARTIFACTS_DIR' not in os.environ:
                temp_art = tempfile.TemporaryDirectory()
                os.environ['ARTIFACTS_DIR'] = temp_art.name
            if plan_str is not None:
                os.environ['INPUTS_PLAN'] = str(plan_str)
            if rev is not None:
                os.environ['INPUTS_REV'] = str(rev)
            if d.head() != expected_head:
                return False
            obs = sd.observe_git_state(d, base=base_sha)
            if sd.worktree_digest(d, obs) != expected_wt_digest:
                return False
        except (KeyError, ValueError, OSError, subprocess.SubprocessError):
            return False
        finally:
            if temp_art is not None:
                temp_art.cleanup()
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    with lr.child_run_lock(d, gitdir):
        if not (no_child_observed or discard_child) and _retry_dispatch_intent(switch_dir).exists():
            return False  # A rejected-receipt retry may already have collected evidence.
        if not allow_claimed_rollback and (switch_dir / 'claimed-run.json').exists():
            return False
        claim_path.unlink(missing_ok=True)
        shutil.rmtree(switch_dir, ignore_errors=True)
    return True


def _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, *, recovered=False):
    _write_json_atomic(switch_dir / 'launch.json', {
        'switch_id': switch_id,
        'parent_run_id': parent_run_id,
        'child_run_id': child_run_id,
        'recovered': recovered,
        'launched_at': datetime.now(timezone.utc).isoformat(),
    })


def _trim_proc_output(stdout_text, stderr_text, limit=800):
    parts = []
    if stderr_text and stderr_text.strip():
        parts.append('stderr: ' + stderr_text.strip())
    if stdout_text and stdout_text.strip():
        parts.append('stdout: ' + stdout_text.strip())
    joined = ' | '.join(parts)
    return (joined[:limit - 3] + '...') if len(joined) > limit else joined


def _rollback_or_mark_launch(
    d, *, gitdir, claim_path, switch_dir, switch_id, parent_run_id, child_run_id,
    child_terminal, allow_claimed_rollback, expected_head, expected_wt_digest,
    base_sha, plan_str, rev, artifacts_dir=None, recovered=False, discard_child=False,
):
    """Roll back switch claim when safe; otherwise persist launch.json so retry locates the same child."""
    child_claimed = (switch_dir / 'claimed-run.json').exists()
    if child_terminal and (allow_claimed_rollback or discard_child or not child_claimed):
        rolled_back = _rollback_switch_claim(
            d, gitdir, claim_path, switch_dir,
            expected_head=expected_head,
            expected_wt_digest=expected_wt_digest,
            base_sha=base_sha,
            artifacts_dir=artifacts_dir,
            plan_str=plan_str, rev=rev, allow_claimed_rollback=allow_claimed_rollback,
            discard_child=discard_child,
        )
        if rolled_back:
            return True
    _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, recovered=recovered)
    return False


def _parse_wait_event(wait_stdout):
    if not isinstance(wait_stdout, str) or not wait_stdout.strip():
        return None
    try:
        parsed = json.loads(wait_stdout)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _non_terminal_wait_state(wait_event, child_status):
    """Classify a zero-exit foreground wait/poll on a healthy non-terminal child (matching run_watch)."""
    if child_status not in _NON_TERMINAL_CHILD_STATUSES:
        return None, None
    wait_res = wait_event.get('result') if isinstance(wait_event, dict) else None
    if wait_res in ('owner_lost', 'aborted'):
        return None, None
    attention = wait_event.get('attention') if isinstance(wait_event, dict) else None
    has_non_terminal_attention = (
        isinstance(attention, dict) and attention.get('kind') not in (None, 'terminal')
    )
    if wait_res == 'attention' and has_non_terminal_attention:
        return 'attention', attention
    if child_status == 'paused':
        return ('attention', attention) if has_non_terminal_attention else ('paused', None)
    return None, None


def _verify_routing_or_rollback(
    d, *, gitdir, claim_path, switch_dir, switch_id, parent_run_id, child_run_id,
    expected_route, old_route, expected_head, expected_wt_digest, base_sha, plan_str, rev,
    artifacts_dir=None, recovered=False, archon_fn=None, logs_fn=None, run_fn=None, env=None,
):
    """Run verify_switch_routing, rolling back safe claims on RoutingMismatchError and marking launch on ValueError."""
    try:
        return verify_switch_routing(
            child_run_id, expected_route, old_route,
            archon_fn=archon_fn, logs_fn=logs_fn, run_fn=run_fn, env=env,
            switch_id=switch_id, parent_run_id=parent_run_id,
        )
    except RoutingMismatchError as exc:
        # A stopped child on the wrong model is discarded even after it claimed the switch or a
        # rejected-receipt retry: its output never counts, and the parent stays free to switch again.
        rolled_back = _rollback_or_mark_launch(
            d, gitdir=gitdir, claim_path=claim_path, switch_dir=switch_dir,
            switch_id=switch_id, parent_run_id=parent_run_id, child_run_id=child_run_id,
            child_terminal=exc.child_terminal, allow_claimed_rollback=True,
            expected_head=expected_head, expected_wt_digest=expected_wt_digest,
            base_sha=base_sha, plan_str=plan_str, rev=rev,
            artifacts_dir=artifacts_dir, recovered=recovered, discard_child=True,
        )
        if rolled_back:
            raise RoutingMismatchError(
                f'{exc}; the switch was rolled back automatically, so the parent run can be switched '
                'again (fix the provider route or choose another model)',
                child_terminal=exc.child_terminal,
            ) from exc
        raise
    except ValueError:
        _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, recovered=recovered)
        raise


def _finalize_child_verification(
    d, *, gitdir, claim_path, switch_dir, switch_id, parent_run_id, child_run_id,
    expected_route, old_route, expected_head, expected_wt_digest, base_sha, plan_str, rev,
    artifacts_dir=None, detached=False, recovered=False, launch_ok=True, stdout_text='', stderr_text='',
    archon_fn=None, logs_fn=None, run_fn=None, env=None, precomputed_proof=None,
):
    """Verify child routing; preserve healthy non-terminal children and claimed runtimes on non-mismatch waits."""
    call_archon = archon if archon_fn is None else archon_fn
    call_run = subprocess.run if run_fn is None else run_fn

    if precomputed_proof is not None:
        proof = precomputed_proof
    else:
        proof = _verify_routing_or_rollback(
            d, gitdir=gitdir, claim_path=claim_path, switch_dir=switch_dir,
            switch_id=switch_id, parent_run_id=parent_run_id, child_run_id=child_run_id,
            expected_route=expected_route, old_route=old_route,
            expected_head=expected_head, expected_wt_digest=expected_wt_digest,
            base_sha=base_sha, plan_str=plan_str, rev=rev,
            artifacts_dir=artifacts_dir, recovered=recovered,
            archon_fn=call_archon, logs_fn=logs_fn, run_fn=call_run, env=env,
        )

    child_status = proof.get('child_status')
    pending_ok = (
        proof.get('status') in _PENDING_VERIFICATION_STATUSES
        and child_status in _NON_TERMINAL_CHILD_STATUSES
        and (detached or launch_ok)
    )
    if not proof.get('verified') and not pending_ok:
        child_terminal = ensure_child_terminal(
            child_run_id,
            child_status,
            archon_fn=call_archon,
            run_fn=call_run,
            env=env,
        )
        # Terminal logs are mandatory, so no provider event means no model turn ever ran here.
        never_reached_provider = (
            child_terminal and proof.get('status') == 'unverified_no_provider_event'
            and child_status != 'completed'
        )
        rolled_back = _rollback_or_mark_launch(
            d, gitdir=gitdir, claim_path=claim_path, switch_dir=switch_dir,
            switch_id=switch_id, parent_run_id=parent_run_id, child_run_id=child_run_id,
            child_terminal=child_terminal, allow_claimed_rollback=False,
            expected_head=expected_head, expected_wt_digest=expected_wt_digest,
            base_sha=base_sha, plan_str=plan_str, rev=rev,
            artifacts_dir=artifacts_dir, recovered=recovered, discard_child=never_reached_provider,
        )
        detail = _trim_proc_output(stdout_text, stderr_text)
        if not child_terminal:
            term_note = '; child could not be confirmed stopped so single-writer claim was retained'
        elif not rolled_back and (switch_dir / 'claimed-run.json').exists():
            term_note = '; child already claimed switch runtime so claim and pinned runtime were preserved'
        elif rolled_back:
            term_note = '; the switch was rolled back automatically, so the parent run can be switched again'
        else:
            term_note = ''
        raise ValueError(
            f"routing verification failed for child run {child_run_id} (status={proof.get('status')}); "
            'cannot report verified provider switch without matching provider execution event'
            + term_note
            + (f' [{detail}]' if detail else '')
        )

    _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, recovered=recovered)
    _write_json_atomic(switch_dir / 'proof.json', proof)
    return proof


def _stage_and_claim_switch(d, root, gitdir, ctx, state, args, env, call_run):
    """Build pinned runtime snapshot, write record.json, and atomically publish the parent claim."""
    render_limits, extra_nodes = _switch_limits(ctx)
    resolved_route = ctx['route']['resolved']
    return lr.stage_and_claim_child_run(
        d,
        root=root,
        gitdir=gitdir,
        dir_name=SWITCH_DIR_NAME,
        kind_label='provider switch',
        id_seed=f"{ctx['token']}:{args.reason}:{args.authorized_by}:{args.executed_by}:{os.urandom(16).hex()}",
        render_limits=render_limits,
        extra_nodes=extra_nodes,
        route=resolved_route,
        parent_run_id=ctx['run_id'],
        build_record_fn=lambda switch_id, created_at: {
            'switch_id': switch_id, 'parent_run_id': ctx['run_id'], 'root_run_id': ctx['root_run_id'],
            'parent_status': ctx['parent_status'], 'parent_artifacts': str(state['parent_artifacts']),
            'attempt_binding': state['attempt_binding'], 'project_id': state['project_id'],
            'token': ctx['token'], 'created_at': created_at,
            'authorization': {
                'reason': args.reason, 'authorized_by': args.authorized_by,
                'executed_by': args.executed_by, 'execution': args.execution,
            },
            'scope': args.scope, 'old_route': ctx['route']['old'],
            'requested_route': ctx['route']['requested'], 'resolved_route': resolved_route,
            'observed_probe': ctx['route']['observed'], 'stop_diagnosis': ctx['stop_diagnosis'],
            'resume_mode': ctx['resume_plan']['resume_mode'],
            'first_unfinished_stage': ctx['resume_plan']['first_unfinished_stage'],
            'active_scope': ctx['resume_plan']['active_scope'],
            'plan': ctx['plan'], 'rev': ctx['rev'], 'branch': ctx['branch'],
            'head': ctx['head'], 'base': ctx['base'], 'patch_sha256': ctx['patch_sha256'],
            'worktree_digest': ctx['worktree_state']['worktree_digest'],
            'used_rounds': ctx['resume_plan']['used_rounds'],
            'current_budget': ctx['resume_plan']['current_budget'],
            'remaining_rounds': ctx['resume_plan']['remaining_rounds'],
            'original_limits': ctx['resume_plan']['original_limits'],
            'plan_accepted_by_human': ctx['resume_plan']['plan_accepted_by_human'],
            'reviewed_sha_for_sizing': state['reviewed_sha_for_sizing'],
            'prior_resolved_count': state['prior_resolved_count'],
            'partition': state['partition'], 'completed': state['completed'], 'skipped': state['skipped'],
            'scope_ctx': state['scope_ctx'], 'verified': state['verified'],
            'implemented': state['implemented'], 'verification': state['verification'],
            'stage_blocker': state['stage_blocker'], **module_checkpoint_fields(state),
            'adoption_resume': state.get('adoption_resume'),
            'adoption_baseline': state.get('adoption_baseline'),
            'modules_state': state['modules_state'], 'has_modules_state': state['has_modules_state'],
            'fix_receipt': state['fix_receipt'], 'stage_resume': state['stage_resume'],
            'partial_review': state['partial_review'], 'evidence_reuse': ctx['evidence_reuse'],
            'evidence_old_route': state.get('evidence_old_route'),
            'peer_eligibility': ctx['peer_eligibility'],
        },
        build_claim_fn=lambda switch_id, created_at: {
            'switch_id': switch_id, 'parent_run_id': ctx['run_id'], 'root_run_id': ctx['root_run_id'],
            'token': ctx['token'], 'requested_route': ctx['route']['requested'],
            'resolved_route': resolved_route, 'created_at': created_at,
        },
        already_claimed_message='run already has a provider switch; inspect that switched run instead',
        env=env,
        run_fn=call_run,
        ensure_ascii=False,
    )


def _launch_and_verify_switch(
    d, gitdir, claim_path, switch_dir, switch_id, ctx, state, args,
    *, detached, recovering_pending, env, call_archon, call_run, logs_fn,
    poll_timeout=None, poll_interval=_DEFAULT_POLL_INTERVAL_SECONDS,
    fg_wait_step=_DEFAULT_FG_WAIT_STEP_SECONDS,
):
    """Abandon paused parent if needed, launch detached child Archon run, poll early routing proof, and wait if foreground."""
    runtime = switch_dir / 'runtime'
    runs_dir = state['runs_dir']
    before_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
    summary = (
        f"Switch: {switch_id}\n"
        f"Parent run: {ctx['run_id']} ({ctx['parent_status']})\n"
        f"Route: {ctx['route']['old'].get('provider') or 'unknown'}/{ctx['route']['old'].get('model') or 'unknown'} "
        f"-> {ctx['route']['resolved']['provider']}/{ctx['route']['resolved']['model']}"
        + (f" (effort={ctx['route']['resolved']['effort']})" if ctx['route']['resolved'].get('effort') else '') + "\n"
        f"Stage: {ctx['resume_plan']['first_unfinished_stage']} (scope={ctx['resume_plan']['active_scope']}, "
        f"remaining_rounds={ctx['resume_plan']['remaining_rounds']})\n"
        f"Authorized by: {args.authorized_by} ({args.execution})\n"
        f"Pinned runtime: {runtime}"
        + ("\nRecovered pending claim: yes" if recovering_pending else "")
    )
    print(summary, flush=True)

    if ctx['parent_status'] == 'paused':
        _write_json_atomic(switch_dir / 'abandoned-parent.json', {
            'parent_run_id': ctx['run_id'],
            'prior_status': 'paused',
            'abandoned_at': datetime.now(timezone.utc).isoformat(),
        })
        try:
            call_run(
                ['archon', 'workflow', 'abandon', ctx['run_id']],
                check=True, env=env, timeout=lr.ABANDON_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.SubprocessError):
            _rollback_switch_claim(d, gitdir, claim_path, switch_dir)
            raise

    # Always dispatch detached so we obtain child_run_id immediately and can cancel early on any routing mismatch
    # before downstream nodes run; foreground callers then wait via `archon workflow wait`.
    run_cmd = [
        'archon', 'workflow', 'run', 'execute-plan',
        '--project', state['project_id'],
        '--cwd', str(state['cwd']),
        '--no-worktree',
        '--workflow-source', str(runtime / 'assets'),
        '--input', f"plan={ctx['plan']}",
        '--input', f"rev={ctx['rev']}",
        '--input', f'home={runtime}',
        '--input', f'switch={switch_id}',
        '--detach',
        '--json',
    ]
    child_run_id = None
    if ctx.get('adoption_evidence_retry'):
        intent = _retry_dispatch_intent(switch_dir)
        if intent.exists():
            child_run_id = _resolve_retry_dispatch_intent(
                intent, switch_dir, switch_id, ctx['run_id'], state['project_id'], runs_dir, call_archon,
            )
        if child_run_id is None:
            _write_json_atomic(intent, {
                'switch_id': switch_id, 'parent_run_id': ctx['run_id'],
                'dispatched_at': datetime.now(timezone.utc).isoformat(),
            })
    if child_run_id is not None:
        _persist_launch_marker(switch_dir, switch_id, ctx['run_id'], child_run_id, recovered=True)
        launch = (child_run_id, 0, '', '')
    else:
        launch = _dispatch_child(
            d, gitdir, claim_path, switch_dir, switch_id, ctx, state, run_cmd, before_runs,
            recovering_pending=recovering_pending, env=env, call_archon=call_archon, call_run=call_run,
        )
    return _verify_and_wait_switch(
        d, gitdir, claim_path, switch_dir, switch_id, ctx, state, launch,
        detached=detached, recovering_pending=recovering_pending, env=env,
        call_archon=call_archon, call_run=call_run, logs_fn=logs_fn,
        poll_timeout=poll_timeout, poll_interval=poll_interval, fg_wait_step=fg_wait_step,
    )


def _dispatch_child(d, gitdir, claim_path, switch_dir, switch_id, ctx, state, run_cmd, before_runs,
                    *, recovering_pending, env, call_archon, call_run):
    """Run the detached Archon launch and return (child, exit code, stdout, stderr), rolling back provably clean failures."""
    runs_dir = state['runs_dir']
    run_kwargs = {'check': False, 'env': env, 'capture_output': True, 'text': True, 'timeout': _ARCHON_LAUNCH_TIMEOUT_SECONDS}
    try:
        proc = call_run(run_cmd, **run_kwargs)
    except (OSError, subprocess.SubprocessError) as exc:
        located_id = None
        lookup_failed = False
        if isinstance(exc, subprocess.SubprocessError):
            try:
                located_id = locate_child_run(
                    switch_dir, switch_id, state['project_id'],
                    archon_fn=call_archon, runs_dir=runs_dir, before_runs=before_runs,
                    parent_run_id=ctx['run_id'],
                )
            except (ValueError, OSError, subprocess.SubprocessError):
                lookup_failed = True
        if located_id is not None:
            _persist_launch_marker(switch_dir, switch_id, ctx['run_id'], located_id, recovered=recovering_pending)
        elif not lookup_failed:
            claimed = (switch_dir / 'claimed-run.json').exists()
            after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
            if not claimed and after_runs <= before_runs:
                _rollback_switch_claim(d, gitdir, claim_path, switch_dir, no_child_observed=True)
        raise

    stdout_text = proc.stdout if isinstance(getattr(proc, 'stdout', None), str) else ''
    stderr_text = proc.stderr if isinstance(getattr(proc, 'stderr', None), str) else ''
    returncode = getattr(proc, 'returncode', 0)

    child_run_id = locate_child_run(
        switch_dir, switch_id, state['project_id'],
        archon_fn=call_archon, stdout_text=stdout_text, stderr_text=stderr_text,
        runs_dir=runs_dir, before_runs=before_runs,
        parent_run_id=ctx['run_id'], verify_parsed=True,
    )
    if child_run_id is None:
        claimed = (switch_dir / 'claimed-run.json').exists()
        after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
        if not claimed and after_runs <= before_runs:
            _rollback_switch_claim(d, gitdir, claim_path, switch_dir, no_child_observed=True)
        detail = _trim_proc_output(stdout_text, stderr_text)
        raise ValueError(
            f'provider switch launch failed to start or locate a child Archon run (exit {returncode})'
            + (f': {detail}' if detail else '')
        )
    return child_run_id, returncode, stdout_text, stderr_text


def _verify_and_wait_switch(
    d, gitdir, claim_path, switch_dir, switch_id, ctx, state, launch,
    *, detached, recovering_pending, env, call_archon, call_run, logs_fn,
    poll_timeout, poll_interval, fg_wait_step,
):
    """Verify the child's early routing proof, then wait for it when running in the foreground."""
    child_run_id, returncode, stdout_text, stderr_text = launch
    expected_route = ctx['route']['resolved']
    old_route = ctx['route']['old']
    expected_head = ctx['head']
    expected_wt_digest = ctx['worktree_state']['worktree_digest']
    base_sha = ctx['base']
    plan_str = ctx['plan']
    rev = ctx['rev']
    artifacts_dir = state['parent_artifacts']

    def _check_early_proof():
        return _verify_routing_or_rollback(
            d, gitdir=gitdir, claim_path=claim_path, switch_dir=switch_dir,
            switch_id=switch_id, parent_run_id=ctx['run_id'], child_run_id=child_run_id,
            expected_route=expected_route, old_route=old_route,
            expected_head=expected_head, expected_wt_digest=expected_wt_digest,
            base_sha=base_sha, plan_str=plan_str, rev=rev,
            artifacts_dir=artifacts_dir, recovered=recovering_pending,
            archon_fn=call_archon, logs_fn=logs_fn, run_fn=call_run, env=env,
        )

    wait_returncode = None
    wait_stdout = ''
    wait_stderr = ''
    precomputed_proof = None

    if detached:
        eff_timeout = (
            float(poll_timeout)
            if poll_timeout is not None
            else (_DEFAULT_DETACHED_POLL_TIMEOUT_SECONDS if call_run is subprocess.run and logs_fn is None else 0.0)
        )
        deadline = time.monotonic() + max(0.0, eff_timeout)
        while True:
            precomputed_proof = _check_early_proof()
            if precomputed_proof.get('verified') or precomputed_proof.get('child_status') not in _ACTIVE_CHILD_STATUSES:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(max(0.0, float(poll_interval)), remaining))
    else:
        step_sec = max(1, int(fg_wait_step))
        while True:
            early_proof = _check_early_proof()
            if returncode != 0 or early_proof.get('child_status') not in _ACTIVE_CHILD_STATUSES:
                precomputed_proof = early_proof
                break
            _persist_launch_marker(switch_dir, switch_id, ctx['run_id'], child_run_id, recovered=recovering_pending)
            if early_proof.get('verified'):
                wait_cmd = ['archon', 'workflow', 'wait', child_run_id, '--json']
                wait_proc = call_run(wait_cmd, check=False, env=env, capture_output=True, text=True)
                wait_returncode = getattr(wait_proc, 'returncode', 0)
                wait_stdout = wait_proc.stdout if isinstance(getattr(wait_proc, 'stdout', None), str) else ''
                wait_stderr = wait_proc.stderr if isinstance(getattr(wait_proc, 'stderr', None), str) else ''
                precomputed_proof = None
                break
            wait_cmd = ['archon', 'workflow', 'wait', child_run_id, '--json', '--timeout', str(step_sec)]
            wait_proc = call_run(wait_cmd, check=False, env=env, capture_output=True, text=True, timeout=step_sec + 30)
            w_rc = getattr(wait_proc, 'returncode', 0)
            w_stdout = wait_proc.stdout if isinstance(getattr(wait_proc, 'stdout', None), str) else ''
            w_event = _parse_wait_event(w_stdout)
            if (
                w_rc == 3
                and isinstance(w_event, dict)
                and w_event.get('ok') is True
                and w_event.get('runId') == child_run_id
                and w_event.get('result') == 'deadline'
            ):
                continue
            wait_returncode = w_rc
            wait_stdout = w_stdout
            wait_stderr = wait_proc.stderr if isinstance(getattr(wait_proc, 'stderr', None), str) else ''
            precomputed_proof = None
            break

    comb_stdout = wait_stdout or stdout_text
    comb_stderr = wait_stderr or stderr_text
    wait_event = _parse_wait_event(wait_stdout)
    wait_ok = not detached and returncode == 0 and wait_returncode in (None, 0)
    proof = _finalize_child_verification(
        d, gitdir=gitdir, claim_path=claim_path, switch_dir=switch_dir, switch_id=switch_id,
        parent_run_id=ctx['run_id'], child_run_id=child_run_id,
        expected_route=expected_route, old_route=old_route,
        expected_head=expected_head, expected_wt_digest=expected_wt_digest,
        base_sha=base_sha, plan_str=plan_str, rev=rev,
        artifacts_dir=artifacts_dir, detached=detached, recovered=recovering_pending,
        launch_ok=(returncode == 0),
        stdout_text=comb_stdout, stderr_text=comb_stderr,
        archon_fn=call_archon, logs_fn=logs_fn, run_fn=call_run, env=env,
        precomputed_proof=precomputed_proof,
    )
    print(f'Child run: {child_run_id}', flush=True)
    print(f'Watcher re-attach: watch-run --run {child_run_id}', flush=True)

    if returncode != 0:
        detail = _trim_proc_output(comb_stdout, comb_stderr)
        raise ValueError(
            f'switched child run {child_run_id} exited with code {returncode} '
            f'(routing proof: {proof.get("status")})'
            + (f'; {detail}' if detail else '')
        )
    if wait_returncode not in (None, 0):
        detail = _trim_proc_output(wait_stdout, wait_stderr)
        raise ValueError(
            f'waiting for switched child run {child_run_id} failed with code {wait_returncode} '
            f'(routing proof: {proof.get("status")}); inspect with `inspect-run --run {child_run_id}` '
            f'or re-attach `watch-run --run {child_run_id}`, and if wedged use '
            f'`archon workflow abandon {child_run_id}` or `archon workflow resume {child_run_id}`'
            + (f' [{detail}]' if detail else '')
        )
    child_status = proof.get('child_status')
    if not detached and child_status in ('failed', 'cancelled'):
        detail = _trim_proc_output(comb_stdout, comb_stderr)
        raise ValueError(
            f'switched child run {child_run_id} ended with status={child_status} '
            f'(routing proof: {proof.get("status")})'
            + (f'; {detail}' if detail else '')
        )

    wait_state, wait_attention = (
        _non_terminal_wait_state(wait_event, child_status)
        if wait_ok
        else (None, None)
    )
    wait_res = wait_event.get('result') if isinstance(wait_event, dict) else None
    if not detached and child_status in _ACTIVE_CHILD_STATUSES:
        if wait_res in ('owner_lost', 'aborted'):
            raise ValueError(
                f"waiting for switched child run {child_run_id} ended with result={wait_res!r} "
                f"while child_status={child_status!r} (routing proof: {proof.get('status')}); "
                f"inspect with `inspect-run --run {child_run_id}` or `watch-run --run {child_run_id}`, "
                f"and if wedged use `archon workflow abandon {child_run_id}` or `archon workflow resume {child_run_id}`"
            )
        if wait_state is None:
            raise ValueError(
                f"foreground wait for switched child run {child_run_id} returned without terminal or "
                f"attention state while child_status={child_status!r} (wait_result={wait_res!r}, "
                f"routing proof: {proof.get('status')}); inspect with `inspect-run --run {child_run_id}` "
                f"or re-attach `watch-run --run {child_run_id}`"
            )
    if wait_state is not None:
        result_status = wait_state
    elif child_status == 'paused':
        result_status = 'paused'
    else:
        result_status = 'verified' if proof.get('verified') else 'pending_routing_verification'
    result = {
        'switch_id': switch_id, 'parent_run_id': ctx['run_id'], 'child_run_id': child_run_id,
        'status': result_status,
        'recovered_pending_claim': recovering_pending,
        'route': {
            'old': ctx['route']['old'], 'requested': ctx['route']['requested'],
            'resolved': ctx['route']['resolved'],
            'observed': proof.get('observed_route') if isinstance(proof, dict) else None,
        },
        'resume_plan': ctx['resume_plan'],
        'evidence_reuse': ctx['evidence_reuse'],
        'peer_eligibility': ctx['peer_eligibility'],
        'proof': proof,
        'watcher_reattach': f'watch-run --run {child_run_id}',
    }
    if wait_state is not None and wait_event is not None:
        result['wait'] = wait_event
    if wait_attention is not None:
        result['attention'] = wait_attention
    return result


def execute_switch(
    d, args, *, archon_fn=None, run_fn=None, adapter_inspector=None,
    probe_fn=None, which_fn=None, logs_fn=None,
    poll_timeout=None, poll_interval=_DEFAULT_POLL_INTERVAL_SECONDS,
    fg_wait_step=_DEFAULT_FG_WAIT_STEP_SECONDS,
):
    """Validate, atomically claim, recover pending claims on retry, launch child run, and verify routing."""
    call_run = subprocess.run if run_fn is None else run_fn
    call_archon = archon if archon_fn is None else archon_fn
    env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}

    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()

    switch_id = switch_dir = claim_path = ctx = state = existing_child_id = stored_rec = launch_lock_cm = None
    recovering_pending = False

    with lr.child_run_lock(d, gitdir, SWITCH_DIR_NAME) as root:
        launch_lock_path = _parent_launch_lock_path(gitdir, args.run)
        existing_claim_path = lr.parent_claim_path(gitdir, SWITCH_DIR_NAME, args.run)
        if existing_claim_path.exists() or existing_claim_path.is_symlink():
            existing = lr.read_json_file(existing_claim_path, required=True, label='provider switch claim')
            existing_id = existing.get('switch_id') if isinstance(existing, dict) else None
            existing_token = existing.get('token') if isinstance(existing, dict) else None
            if existing_token != args.context or not isinstance(existing_id, str) or not lr.CHILD_ID_RE.fullmatch(existing_id):
                raise ValueError(
                    f'run {args.run} already has a provider switch ({existing_id or "unknown"}); '
                    'inspect that switched run instead'
                )
            switch_id = existing_id
            switch_dir = lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / switch_id)
            claim_path = existing_claim_path
            launch_lock_cm = _try_launch_lock(d, launch_lock_path)
            try:
                launch_lock_cm.__enter__()
            except BlockingIOError:
                raise ValueError(
                    f'provider switch {switch_id} for run {args.run} is already launching in another process'
                ) from None

            try:
                stored_rec = lr.read_json_file(switch_dir / 'record.json', required=True, label='provider switch record')
                rec_runs_dir = (
                    Path(stored_rec['parent_artifacts']).parent
                    if isinstance(stored_rec.get('parent_artifacts'), str) and stored_rec['parent_artifacts']
                    else None
                )
                existing_child_id = locate_child_run(
                    switch_dir, switch_id, stored_rec['project_id'],
                    archon_fn=call_archon, runs_dir=rec_runs_dir,
                    parent_run_id=args.run,
                )
                if existing_child_id is None:
                    ctx, state = _inspect_and_verify_switch_token(
                        d, args, ignore_switch_id=switch_id, switch_dir=switch_dir, stored_rec=stored_rec,
                        archon_fn=call_archon, adapter_inspector=adapter_inspector,
                        probe_fn=probe_fn, which_fn=which_fn, run_fn=call_run,
                    )
                    recovering_pending = True
            except BaseException:
                launch_lock_cm.__exit__(None, None, None)
                raise
        else:
            launch_lock_cm = _try_launch_lock(d, launch_lock_path)
            try:
                launch_lock_cm.__enter__()
            except BlockingIOError:
                raise ValueError(
                    f'provider switch for run {args.run} is already launching in another process'
                ) from None
            try:
                ctx, state = _inspect_and_verify_switch_token(
                    d, args, archon_fn=call_archon, adapter_inspector=adapter_inspector,
                    probe_fn=probe_fn, which_fn=which_fn, run_fn=call_run,
                )
                switch_id, switch_dir, claim_path = _stage_and_claim_switch(
                    d, root, gitdir, ctx, state, args, env, call_run
                )
            except BaseException:
                launch_lock_cm.__exit__(None, None, None)
                raise

    detached = bool(getattr(args, 'detach', False))
    try:
        if existing_child_id is not None:
            proof = _finalize_child_verification(
                d, gitdir=gitdir, claim_path=claim_path, switch_dir=switch_dir, switch_id=switch_id,
                parent_run_id=args.run, child_run_id=existing_child_id,
                expected_route=stored_rec['resolved_route'], old_route=stored_rec['old_route'],
                expected_head=stored_rec['head'], expected_wt_digest=stored_rec['worktree_digest'],
                base_sha=stored_rec['base'], plan_str=stored_rec['plan'], rev=stored_rec['rev'],
                artifacts_dir=stored_rec.get('parent_artifacts'), detached=detached, recovered=True,
                archon_fn=call_archon, logs_fn=logs_fn, run_fn=call_run, env=env,
            )
            rec_child_status = proof.get('child_status')
            if not detached and rec_child_status in ('failed', 'cancelled'):
                raise ValueError(
                    f'switched child run {existing_child_id} ended with status={rec_child_status} '
                    f'(routing proof: {proof.get("status")})'
                )
            rec_status = (
                'paused'
                if rec_child_status == 'paused'
                else ('verified' if proof.get('verified') else 'pending_routing_verification')
            )
            return {
                'switch_id': switch_id, 'parent_run_id': args.run, 'child_run_id': existing_child_id,
                'status': rec_status,
                'recovered_existing_child': True,
                'route': {
                    'old': stored_rec['old_route'], 'requested': stored_rec['requested_route'],
                    'resolved': stored_rec['resolved_route'], 'observed': proof.get('observed_route'),
                },
                'proof': proof,
                'watcher_reattach': f'watch-run --run {existing_child_id}',
            }
        return _launch_and_verify_switch(
            d, gitdir, claim_path, switch_dir, switch_id, ctx, state, args,
            detached=detached, recovering_pending=recovering_pending,
            env=env, call_archon=call_archon, call_run=call_run, logs_fn=logs_fn,
            poll_timeout=poll_timeout, poll_interval=poll_interval, fg_wait_step=fg_wait_step,
        )
    finally:
        if launch_lock_cm is not None:
            launch_lock_cm.__exit__(None, None, None)


def seed_switch(d, plan, rev, switch_id):
    """Consume a private provider-switch authorization inside child intake and seed preserved state."""
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    require(isinstance(switch_id, str) and bool(lr.CHILD_ID_RE.fullmatch(switch_id)), 'invalid switch identifier')
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
    switch_dir = lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / switch_id)
    expected_runtime = lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / switch_id / 'runtime').resolve()
    require(d.HOME.resolve() == expected_runtime
            and absolute(os.environ['INPUTS_HOME']) == expected_runtime,
            'provider switch must run from its private pinned runtime')

    record = lr.read_json_file(switch_dir / 'record.json', required=True, label='provider switch record')
    require(isinstance(record, dict)
            and record.get('switch_id') == switch_id
            and record.get('plan') == str(plan)
            and record.get('rev') == rev
            and record.get('branch') == lr.existing_run_branch(d, plan, rev),
            'provider switch record does not match the approved plan or branch')
    require(d.git('branch', '--show-current') == record['branch'], 'not on the expected switch branch')
    require(d.head() == record['head'], 'switch HEAD no longer matches the authorized commit')
    lr.require_approved_ancestor(d, rev, record['head'])
    lr.require_config_unchanged(d, rev, record['head'])

    if record.get('partition') is not None:
        lr.canonical_plan_matches(plan, record['partition']['reviewed_sha'], record['head'], action_label='provider switch')
    elif record.get('resume_mode') == 'switch_sizing' and record.get('reviewed_sha_for_sizing'):
        lr.canonical_plan_matches(plan, record['reviewed_sha_for_sizing'], record['head'], action_label='provider switch')

    d.store('plan', str(plan))
    identity = run_identity(d)
    d.store('run', identity)

    d.claim_run_authorization(switch_dir / 'claimed-run.json',
                              'provider switch authorization belongs to a different run')

    if not d.file_for('switch').exists():
        if checkpoint := record.get('adoption_resume'):
            from adoption_run import seed_evidence_switch
            seed_evidence_switch(d, gitdir, checkpoint)
        if baseline := record.get('adoption_baseline'):
            d.store('adoption-baseline', baseline)
        obs = sd.observe_git_state(d, base=record.get('base'))
        require(sd.worktree_digest(d, obs) == record['worktree_digest'],
                'worktree changed after provider switch authorization; inspect checkout')

        if record.get('partition') is not None:
            d.store('partition', record['partition'])
            d.store('completed', record.get('completed') or {})
            if record.get('skipped'):
                d.store('skipped', record['skipped'])
            if record.get('has_modules_state') and record.get('modules_state') is not None:
                d.store('modules-state', record['modules_state'])
        for rec_key, art_key in (
            ('scope_ctx', 'scope'), ('implemented', 'implemented'), ('stage_blocker', 'stage-blocker'),
            ('verification', 'verification'), ('stage_resume', 'stage-resume'),
        ):
            if record.get(rec_key) is not None:
                d.store(art_key, record[rec_key])
        seed_module_checkpoints(d, record)
        if record.get('verified') is not None:
            d.store('verified', record['verified'])
        if record.get('fix_receipt') is not None:
            fix_rec = record['fix_receipt']
            if isinstance(fix_rec, dict) and isinstance(fix_rec.get('report'), dict):
                fix_rec = {**fix_rec, 'report': d.canonical_report(fix_rec['report'])}
                if fix_rec.get('pre_switch_review') is True:
                    fix_rec['pre_switch_switch_id'] = switch_id
            d.store('fix-receipt', fix_rec)

        if record.get('patch_sha256') is not None and record.get('base') is not None:
            digest = (d.prepare_review_patch(record['scope_ctx'], record['head'])
                      if isinstance(record.get('scope_ctx'), dict)
                      else d.review_patch(record['base'], record['head'], write=True))
            require(digest == record['patch_sha256'],
                    'authoritative review patch changed after provider switch authorization')

        if record.get('partial_review') is not None or (record.get('evidence_reuse') or {}).get('has_partial_evidence'):
            d.store('switch-evidence', {
                'switch_id': switch_id, 'parent_run_id': record['parent_run_id'],
                'patch_sha256': record.get('patch_sha256'), 'old_route': record['old_route'],
                'evidence_old_route': record['evidence_old_route'] if isinstance(record.get('evidence_old_route'), dict) else record['old_route'],
                'resolved_route': record['resolved_route'], 'evidence_reuse': record['evidence_reuse'],
                'peer_eligibility': record['peer_eligibility'], 'partial_review': record.get('partial_review'),
            })

        d.store('switch', {
            k: record[k] for k in (
                'switch_id', 'parent_run_id', 'root_run_id', 'created_at', 'authorization', 'scope',
                'old_route', 'requested_route', 'resolved_route', 'stop_diagnosis', 'resume_mode',
                'first_unfinished_stage', 'active_scope', 'head', 'base', 'patch_sha256',
                'used_rounds', 'current_budget', 'remaining_rounds', 'original_limits',
                'has_modules_state', 'plan_accepted_by_human', 'reviewed_sha_for_sizing',
                'prior_resolved_count', 'evidence_reuse', 'peer_eligibility',
            )
        })
    return str(plan)


def _retry_dispatch_intent(switch_dir):
    return lr.no_symlink_components(switch_dir, Path('adoption-retry-dispatch.json'))


def _resolve_retry_dispatch_intent(intent, switch_dir, switch_id, parent_run_id, project_id, runs_dir,
                                   call_archon, *, grace=None, poll=None, sleep_fn=time.sleep,
                                   now_fn=time.time):
    """Return the child an earlier retry dispatch created, or retire the intent once none can appear.

    The caller holds the switch launch lock, so no other driver is launching. A delayed child from the
    earlier dispatch gets the grace period to show up; after that the intent is retired and the same
    switch is relaunched. Even a child that appears later cannot collect a second receipt: every child
    of this switch must consume the single-use claimed-run.json authorization at intake.
    """
    grace = _RETRY_DISPATCH_GRACE_SECONDS if grace is None else grace
    poll = _RETRY_DISPATCH_POLL_SECONDS if poll is None else poll
    doc = lr.read_json_file(intent, required=True, label='adoption retry dispatch intent')
    require(isinstance(doc, dict) and doc.get('switch_id') == switch_id
            and doc.get('parent_run_id') == parent_run_id,
            'adoption retry dispatch intent does not belong to this switch; inspect the linked run')
    try:
        started = datetime.fromisoformat(doc['dispatched_at']).timestamp()
    except (KeyError, TypeError, ValueError):
        started = intent.stat().st_mtime  # Intents written before dispatched_at existed.
    deadline = min(started, now_fn()) + grace  # A future timestamp must not stretch the wait.
    announced = False
    while True:
        # Lookup errors propagate: an unanswerable check must never retire the intent.
        child = locate_child_run(switch_dir, switch_id, project_id, archon_fn=call_archon,
                                 runs_dir=runs_dir, parent_run_id=parent_run_id)
        if child is not None:
            print(f'Recovered adoption evidence retry child run: {child}', flush=True)
            return child
        remaining = deadline - now_fn()
        if remaining <= 0:
            break
        if not announced:
            print(f'Earlier adoption evidence retry dispatch has no child run yet; '
                  f'waiting up to {int(remaining + 0.999)}s before relaunching', flush=True)
            announced = True
        sleep_fn(min(poll, remaining))
    os.replace(intent, lr.no_symlink_components(switch_dir, Path('adoption-retry-dispatch.stale.json')))
    print('Earlier adoption evidence retry dispatch never started a child run; relaunching it', flush=True)
    return None


def _existing_same_route_retry(d, run_id):
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    claim = lr.read_json_file(lr.parent_claim_path(gitdir, SWITCH_DIR_NAME, run_id), required=False)
    if claim is None:
        return None
    sid = claim.get('switch_id', '')
    require(lr.CHILD_ID_RE.fullmatch(sid), 'invalid provider switch claim')
    switch_dir = lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / sid)
    rec = lr.read_json_file(switch_dir / 'record.json', label='provider switch record')
    require(rec.get('parent_run_id') == run_id and rec.get('switch_id') == sid
            and rec.get('branch') == d.git('branch', '--show-current')
            and rec.get('token') == claim.get('token')
            and (rec.get('adoption_resume') or {}).get('receipt_retry')
            and all(rec['old_route'].get(k) == rec['requested_route'].get(k)
                    for k in ('provider', 'model', 'effort')),
            'run already has a different provider switch; inspect that linked run instead')
    return rec['token']


def retry_adoption_evidence(d, args):
    """Use the linked-run claim instead of retrying Archon's cached model output."""
    run_id = validate_run_uuid(args.run)
    token = _existing_same_route_retry(d, run_id)
    if token is None:
        ctx, _ = inspect_switch(d, run_id, None, None, None, 'remaining', same_route_retry=True)
        require(ctx['eligible'], 'adoption evidence retry preflight failed: ' + '; '.join(ctx['actionable_instructions']))
        token = ctx['token']
    switches = ['--run', run_id, '--context', token, '--detach',
                '--reason', args.note or 'Collect one corrected adoption evidence receipt']
    for flag, value in (('--authorized-by', args.authorized_by), ('--executed-by', args.executed_by)):
        if value is not None:
            switches.extend([flag, value])
    return execute_switch(d, arguments('switch-provider', switches))


def dispatch(d, command, *argv):
    args = arguments(command, argv)
    try:
        if command == 'switch-context':
            ctx, _ = inspect_switch(
                d, args.run, args.provider, args.model, args.effort, args.scope, probe=args.probe
            )
            return ctx
        return execute_switch(d, args)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f'incomplete Archon run or switch metadata: {exc}') from exc
