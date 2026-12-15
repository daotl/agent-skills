"""Child run discovery, Archon JSONL provider-event parsing, and routing verification."""
import json
import os
from pathlib import Path
import re
import subprocess

from acceptance_cli import archon, require
from provider_route import _extract_ai_configuration_route


_UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
_TRANSCRIPT_UUID_RE = re.compile(
    r'/logs/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl',
    re.I,
)
_TERMINAL_RUN_STATUSES = frozenset({'completed', 'failed', 'cancelled'})


class _RoutingMismatchError(ValueError):
    """Raised when verify_switch_routing proves a child routed to the wrong provider/model/effort."""

    def __init__(self, message, *, child_terminal=False):
        super().__init__(message)
        self.child_terminal = bool(child_terminal)


def _locate_child_run(switch_dir, switch_id, project_id, *, archon_fn=None, stdout_text='',
                      runs_dir=None, before_runs=None):
    """Locate the child Archon run ID for switch_id from local markers, stdout, artifacts, or Archon runs.

    Propagates Archon lookup errors (`ValueError`, `OSError`, `subprocess.SubprocessError`) rather than
    returning `None` so callers never launch a duplicate child or roll back a live claim on transient errors.
    """
    for fname in ('claimed-run.json', 'launch.json'):
        p = switch_dir / fname
        if p.is_file() and not p.is_symlink():
            try:
                doc = json.loads(p.read_text(encoding='utf-8'))
                cid = doc.get('run_id') or doc.get('child_run_id')
                if isinstance(cid, str) and _UUID_RE.fullmatch(cid):
                    return cid
            except (OSError, ValueError):
                pass
    if stdout_text:
        try:
            parsed = json.loads(stdout_text)
            if isinstance(parsed, dict):
                cid = parsed.get('runId') or parsed.get('run_id') or parsed.get('id')
                if isinstance(cid, str) and _UUID_RE.fullmatch(cid):
                    return cid
        except ValueError:
            pass
        m = re.search(r'(?:run[_\s-]*id|runId)\s*[:=]\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})',
                      stdout_text, re.I)
        if m:
            return m[1]
    if runs_dir is not None and Path(runs_dir).is_dir():
        prior = before_runs if before_runs is not None else set()
        for entry in Path(runs_dir).iterdir():
            if entry.name in prior or not entry.is_dir() or not _UUID_RE.fullmatch(entry.name):
                continue
            sw_file = entry / 'execute-plan-switch.json'
            if sw_file.is_file() and not sw_file.is_symlink():
                try:
                    sw_doc = json.loads(sw_file.read_text(encoding='utf-8'))
                    if isinstance(sw_doc, dict) and sw_doc.get('switch_id') == switch_id:
                        return entry.name
                except (OSError, ValueError):
                    pass
    call_archon = archon if archon_fn is None else archon_fn
    runs_doc = call_archon('workflow', 'runs', '--limit', '50')
    runs_list = runs_doc.get('runs') if isinstance(runs_doc, dict) else (runs_doc if isinstance(runs_doc, list) else [])
    for item in runs_list:
        if not isinstance(item, dict):
            continue
        if project_id and item.get('codebase_id') not in (None, project_id):
            continue
        meta = item.get('metadata') if isinstance(item.get('metadata'), dict) else {}
        inps = meta.get('inputs') if isinstance(meta.get('inputs'), dict) else {}
        if inps.get('switch') == switch_id and isinstance(item.get('id'), str):
            return item['id']
    return None


def _extract_provider_events_from_logs(log_text):
    """Parse JSONL transcript rows from `archon workflow logs --format jsonl` for provider execution events."""
    events = []
    if not isinstance(log_text, str):
        return events
    for line in log_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(row, dict):
            continue
        execution = row.get('execution') if isinstance(row.get('execution'), dict) else {}
        binding = execution.get('binding') if isinstance(execution.get('binding'), dict) else {}
        exec_node = execution.get('node') if isinstance(execution.get('node'), dict) else {}
        data = row.get('data') if isinstance(row.get('data'), dict) else {}
        provider = (
            row.get('provider') or row.get('assistant')
            or binding.get('provider') or binding.get('assistant')
            or data.get('provider') or data.get('assistant')
        )
        model = row.get('model') or binding.get('model') or data.get('model')
        effort = (
            row.get('effort') or row.get('reasoning_effort') or row.get('model_reasoning_effort')
            or binding.get('effort') or binding.get('reasoning_effort') or binding.get('model_reasoning_effort')
            or data.get('effort') or data.get('reasoning_effort') or data.get('model_reasoning_effort')
        )
        node_id = (
            row.get('node_id') or row.get('nodeId')
            or exec_node.get('id') or row.get('step')
            or data.get('node_id') or data.get('nodeId')
        )
        if provider or model:
            lifecycle = execution.get('lifecycle')
            ok_flag = (
                row.get('ok', True) is not False
                and row.get('error') is None
                and data.get('error') is None
                and lifecycle != 'failed'
            )
            events.append({
                'node_id': node_id,
                'provider': provider,
                'model': model,
                'effort': effort,
                'type': row.get('type') or row.get('event') or lifecycle,
                'timestamp': row.get('timestamp') or row.get('at') or row.get('ts'),
                'ok': ok_flag,
            })
    return events


def _event_route_mismatches(event, expected_route):
    exp_p = expected_route.get('provider')
    exp_m = expected_route.get('model')
    exp_e = expected_route.get('effort')
    obs_p = event.get('provider')
    obs_m = event.get('model')
    obs_e = event.get('effort')
    mismatches = []
    if obs_p and exp_p and obs_p != exp_p:
        mismatches.append(f'provider observed={obs_p!r} expected={exp_p!r}')
    if obs_m and exp_m and obs_m != exp_m:
        mismatches.append(f'model observed={obs_m!r} expected={exp_m!r}')
    if obs_e and exp_e and obs_e != exp_e:
        mismatches.append(f'effort observed={obs_e!r} expected={exp_e!r}')
    return mismatches


def _ensure_child_terminal(child_run_id, child_status, *, archon_fn, run_fn, env):
    """Confirm child_run_id is terminal, issuing abandon/cancel and re-querying Archon before returning True."""
    if child_status in _TERMINAL_RUN_STATUSES:
        return True
    stop_cmds = (
        [['archon', 'workflow', 'abandon', child_run_id]]
        if child_status == 'paused'
        else [
            ['archon', 'workflow', 'cancel', child_run_id],
            ['archon', 'workflow', 'abandon', child_run_id],
        ]
    )
    for cmd in stop_cmds:
        try:
            proc = run_fn(cmd, capture_output=True, text=True, env=env, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        if getattr(proc, 'returncode', 1) == 0:
            break
    try:
        refreshed = archon_fn('workflow', 'get', child_run_id, '--verbose')
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    return (
        isinstance(refreshed, dict)
        and refreshed.get('id') == child_run_id
        and refreshed.get('status') in _TERMINAL_RUN_STATUSES
    )


def verify_switch_routing(
    child_run_id,
    expected_route,
    old_route,
    *,
    archon_fn=None,
    logs_fn=None,
    run_fn=None,
    env=None,
):
    """Verify zero provider-route mismatches across all events and at least one successful target-route event."""
    call_archon = archon if archon_fn is None else archon_fn
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else env

    child_run = call_archon('workflow', 'get', child_run_id, '--verbose')
    require(isinstance(child_run, dict) and child_run.get('id') == child_run_id,
            f'unable to verify switched child run {child_run_id}')
    child_status = child_run.get('status')

    if logs_fn is not None:
        log_text = logs_fn(child_run_id)
    else:
        try:
            proc = call_run(
                ['archon', 'workflow', 'logs', child_run_id, '--format', 'jsonl'],
                capture_output=True, text=True, env=call_env, timeout=20,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            if child_status in _TERMINAL_RUN_STATUSES:
                raise ValueError(
                    f'unable to fetch logs for terminal child run {child_run_id}: {exc}'
                ) from exc
            log_text = ''
        else:
            if proc.returncode != 0:
                if child_status in _TERMINAL_RUN_STATUSES:
                    detail = ((proc.stderr or '') or (proc.stdout or '')).strip() or f'exit {proc.returncode}'
                    raise ValueError(
                        f'unable to fetch logs for terminal child run {child_run_id}: {detail}'
                    )
                log_text = ''
            else:
                log_text = proc.stdout if isinstance(proc.stdout, str) else ''

    exp_p = expected_route.get('provider')
    exp_m = expected_route.get('model')
    exp_e = expected_route.get('effort')

    def _cancel_and_raise(obs_event, mismatches):
        terminal = _ensure_child_terminal(
            child_run_id,
            child_status,
            archon_fn=call_archon,
            run_fn=call_run,
            env=call_env,
        )
        obs_p = obs_event.get('provider')
        obs_m = obs_event.get('model')
        obs_e = obs_event.get('effort')
        node_note = f" at node {obs_event['node_id']}" if obs_event.get('node_id') else ''
        old_desc = f"{old_route.get('provider')}/{old_route.get('model')}"
        stop_note = (
            f'stopped child run rather than consuming quota on {old_desc}'
            if terminal
            else f'unable to confirm child run stopped; kept single-writer claim to prevent concurrent runs on {old_desc}'
        )
        raise _RoutingMismatchError(
            f"routing error: child run {child_run_id}{node_note} routed to {obs_p}/{obs_m} (effort={obs_e}) "
            f"instead of requested {exp_p}/{exp_m} (effort={exp_e}) [{'; '.join(mismatches)}]; {stop_note}",
            child_terminal=terminal,
        )

    events = _extract_provider_events_from_logs(log_text)
    if not events:
        # Static metadata can prove immediate misrouting, never positive provider-event execution.
        obs_provider, obs_model, obs_effort = _extract_ai_configuration_route(child_run)
        if obs_provider or obs_model:
            meta_event = {
                'node_id': None,
                'provider': obs_provider,
                'model': obs_model,
                'effort': obs_effort,
                'type': 'run_metadata',
                'timestamp': child_run.get('started_at') or child_run.get('created_at'),
            }
            mismatches = _event_route_mismatches(meta_event, expected_route)
            if mismatches:
                _cancel_and_raise(meta_event, mismatches)
            return {
                'verified': False,
                'status': 'metadata_only_pending_provider_event',
                'child_run_id': child_run_id,
                'child_status': child_status,
                'first_provider_event': None,
                'metadata_route': {
                    'provider': obs_provider,
                    'model': obs_model,
                    'effort': obs_effort,
                },
                'observed_route': None,
            }
        return {
            'verified': False,
            'status': 'unverified_no_provider_event',
            'child_run_id': child_run_id,
            'child_status': child_status,
            'first_provider_event': None,
            'observed_route': None,
        }

    # Check ALL provider events so a misrouting on any subsequent node is caught and cancelled.
    for ev in events:
        mismatches = _event_route_mismatches(ev, expected_route)
        if mismatches:
            _cancel_and_raise(ev, mismatches)

    has_any_ok = any(ev.get('ok', True) is True for ev in events)
    ok_route_events = [
        ev for ev in events
        if ev.get('ok', True) is True
        and ev.get('provider') == exp_p
        and ev.get('model') == exp_m
    ]
    has_ok_route = bool(ok_route_events)
    if exp_e is None:
        effort_verified = True
        first_event = ok_route_events[0] if ok_route_events else events[0]
    else:
        ok_effort_events = [ev for ev in ok_route_events if ev.get('effort') == exp_e]
        effort_verified = bool(ok_effort_events) or any(ev.get('effort') == exp_e for ev in events)
        first_event = (
            ok_effort_events[0]
            if ok_effort_events
            else (ok_route_events[0] if ok_route_events else events[0])
        )

    verified = has_ok_route and effort_verified
    if verified:
        status = 'verified'
    elif not has_any_ok:
        status = 'provider_event_failed'
    elif not has_ok_route:
        status = 'pending'
    else:
        status = 'effort_unverified'

    obs_p = first_event.get('provider')
    obs_m = first_event.get('model')
    obs_e = first_event.get('effort') if first_event.get('effort') is not None else (exp_e if effort_verified else None)

    return {
        'verified': verified,
        'status': status,
        'child_run_id': child_run_id,
        'child_status': child_status,
        'first_provider_event': first_event,
        'events_checked': len(events),
        'observed_route': {
            'provider': obs_p,
            'model': obs_m,
            'effort': obs_e,
        },
    }
