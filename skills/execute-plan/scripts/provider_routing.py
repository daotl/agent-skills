"""Child run discovery, Archon JSONL provider-event parsing, and routing verification."""
import json
import os
from pathlib import Path
import re
import subprocess

from acceptance_cli import archon, require
from provider_route import extract_ai_configuration_route


UUID_RE = re.compile(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', re.I)
TRANSCRIPT_UUID_RE = re.compile(
    r'/logs/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.jsonl',
    re.I,
)
TERMINAL_RUN_STATUSES = frozenset({'completed', 'failed', 'cancelled'})
_NON_OK_LIFECYCLE_STATUSES = frozenset({
    'cancelled', 'abandoned', 'skipped', 'paused', 'waiting', 'pending', 'queued', 'timed_out',
})
_NON_OK_ROW_TYPES = frozenset({
    'node_cancelled', 'node_skipped', 'node_paused', 'workflow_start',
})
_OK_ROW_TYPES = frozenset({'node_complete', 'provider_call', 'provider_response'})


class RoutingMismatchError(ValueError):
    """Raised when verify_switch_routing proves a child routed to the wrong provider/model/effort."""

    def __init__(self, message, *, child_terminal=False):
        super().__init__(message)
        self.child_terminal = bool(child_terminal)


def parse_run_id_from_output(stdout_text='', stderr_text=''):
    """Extract a canonical Archon workflow run UUID from JSON, text runId lines, or transcript log paths."""
    if isinstance(stdout_text, str) and stdout_text.strip():
        try:
            parsed = json.loads(stdout_text)
        except ValueError:
            parsed = None
        if isinstance(parsed, dict):
            if parsed.get('ok') is False:
                return None
            cid = parsed.get('runId') or parsed.get('run_id') or parsed.get('id')
            if isinstance(cid, str) and UUID_RE.fullmatch(cid):
                return cid
        m = re.search(
            r'(?:run[_\s-]*id|runId)\s*[:=]\s*([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})',
            stdout_text,
            re.I,
        )
        if m:
            return m[1]
    for text in (stderr_text, stdout_text):
        if isinstance(text, str) and text:
            m_tr = TRANSCRIPT_UUID_RE.search(text)
            if m_tr:
                return m_tr[1]
    return None


def fetch_workflow_logs(run_id, *, run_fn=None, env=None, require_on_terminal=False, child_status=None):
    """Fetch JSONL workflow logs for run_id via `archon workflow logs --format jsonl`."""
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else env
    try:
        proc = call_run(
            ['archon', 'workflow', 'logs', run_id, '--format', 'jsonl'],
            capture_output=True, text=True, env=call_env, timeout=20,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        if require_on_terminal and child_status in TERMINAL_RUN_STATUSES:
            raise ValueError(
                f'unable to fetch logs for terminal child run {run_id}: {exc}'
            ) from exc
        return ''
    if proc.returncode != 0:
        if require_on_terminal and child_status in TERMINAL_RUN_STATUSES:
            detail = ((proc.stderr or '') or (proc.stdout or '')).strip() or f'exit {proc.returncode}'
            raise ValueError(
                f'unable to fetch logs for terminal child run {run_id}: {detail}'
            )
        return ''
    return proc.stdout if isinstance(proc.stdout, str) else ''


def stop_archon_run(run_id, *, status=None, run_fn=None, env=None):
    """Issue Archon abandon/cancel stop commands for run_id, stopping on the first zero exit code."""
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else env
    stop_cmds = (
        [['archon', 'workflow', 'abandon', run_id]]
        if status == 'paused'
        else [
            ['archon', 'workflow', 'cancel', run_id],
            ['archon', 'workflow', 'abandon', run_id],
        ]
    )
    for cmd in stop_cmds:
        try:
            proc = call_run(cmd, capture_output=True, text=True, env=call_env, timeout=15)
        except (OSError, subprocess.SubprocessError):
            continue
        if getattr(proc, 'returncode', 1) == 0:
            return True
    return False


def _run_matches_switch(run_doc, switch_id, *, parent_run_id=None):
    """Return True iff run_doc is a distinct child run whose metadata.inputs.switch equals switch_id."""
    if not isinstance(run_doc, dict):
        return False
    if parent_run_id is not None and run_doc.get('id') == parent_run_id:
        return False
    meta = run_doc.get('metadata') if isinstance(run_doc.get('metadata'), dict) else {}
    inps = meta.get('inputs') if isinstance(meta.get('inputs'), dict) else {}
    return inps.get('switch') == switch_id


def locate_child_run(switch_dir, switch_id, project_id, *, archon_fn=None, stdout_text='',
                     stderr_text='', runs_dir=None, before_runs=None,
                     parent_run_id=None, verify_parsed=False):
    """Locate the child Archon run ID for switch_id from local markers, stdout, artifacts, or Archon runs.

    Propagates Archon lookup errors (`ValueError`, `OSError`, `subprocess.SubprocessError`) rather than
    returning `None` so callers never launch a duplicate child or roll back a live claim on transient errors.
    """
    call_archon = archon if archon_fn is None else archon_fn
    for fname in ('claimed-run.json', 'launch.json'):
        p = switch_dir / fname
        if p.is_file() and not p.is_symlink():
            try:
                doc = json.loads(p.read_text(encoding='utf-8'))
                cid = doc.get('run_id') or doc.get('child_run_id')
                if isinstance(cid, str) and UUID_RE.fullmatch(cid) and cid != parent_run_id:
                    return cid
            except (OSError, ValueError):
                pass
    parsed_id = parse_run_id_from_output(stdout_text, stderr_text)
    if parsed_id is not None and parsed_id != parent_run_id:
        if not verify_parsed:
            return parsed_id
        try:
            cand_run = call_archon('workflow', 'get', parsed_id, '--verbose')
        except ValueError:
            cand_run = None
        if (
            isinstance(cand_run, dict)
            and cand_run.get('id') == parsed_id
            and _run_matches_switch(cand_run, switch_id, parent_run_id=parent_run_id)
        ):
            return parsed_id
    prior = set(before_runs or ())
    if runs_dir is not None and Path(runs_dir).is_dir():
        for entry in Path(runs_dir).iterdir():
            if entry.name in prior or not entry.is_dir() or not UUID_RE.fullmatch(entry.name):
                continue
            if entry.name == parent_run_id:
                continue
            sw_file = entry / 'execute-plan-switch.json'
            if sw_file.is_file() and not sw_file.is_symlink():
                try:
                    sw_doc = json.loads(sw_file.read_text(encoding='utf-8'))
                    if isinstance(sw_doc, dict) and sw_doc.get('switch_id') == switch_id:
                        return entry.name
                except (OSError, ValueError):
                    pass
    runs_doc = call_archon('workflow', 'runs', '--limit', '50')
    runs_list = runs_doc.get('runs') if isinstance(runs_doc, dict) else (runs_doc if isinstance(runs_doc, list) else [])
    for item in runs_list:
        if not isinstance(item, dict):
            continue
        if item.get('id') in prior:
            continue
        if project_id and item.get('codebase_id') not in (None, project_id):
            continue
        if _run_matches_switch(item, switch_id, parent_run_id=parent_run_id) and isinstance(item.get('id'), str):
            return item['id']
    return None


def _unwrap_model_field(raw):
    """Extract (effective_model, requested_model, resolved_model) from a string or Archon v0.19.0 binding.model dict."""
    if isinstance(raw, str):
        cleaned = raw.strip()
        return (cleaned or None), None, None
    if isinstance(raw, dict):
        req = raw.get('requested')
        req_val = req.strip() if isinstance(req, str) and req.strip() else None
        res = raw.get('resolved')
        res_val = None
        if isinstance(res, dict):
            if res.get('source') == 'provider':
                val = res.get('value')
                if isinstance(val, str) and val.strip():
                    res_val = val.strip()
        elif isinstance(res, str) and res.strip():
            res_val = res.strip()
        return (res_val or req_val), req_val, res_val
    return None, None, None


def extract_provider_events_from_logs(log_text):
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
        model = requested_model = resolved_model = None
        for raw_model in (row.get('model'), binding.get('model'), data.get('model')):
            eff_m, req_m, res_m = _unwrap_model_field(raw_model)
            if eff_m is not None:
                model, requested_model, resolved_model = eff_m, req_m, res_m
                break
        effort = (
            row.get('effort') or row.get('reasoning_effort') or row.get('model_reasoning_effort')
            or row.get('reasoningEffort') or row.get('modelReasoningEffort')
            or binding.get('effort') or binding.get('reasoning_effort') or binding.get('model_reasoning_effort')
            or binding.get('reasoningEffort') or binding.get('modelReasoningEffort')
            or data.get('effort') or data.get('reasoning_effort') or data.get('model_reasoning_effort')
            or data.get('reasoningEffort') or data.get('modelReasoningEffort')
        )
        node_id = (
            row.get('node_id') or row.get('nodeId')
            or exec_node.get('id') or row.get('step')
            or data.get('node_id') or data.get('nodeId')
        )
        if provider or model:
            lifecycle = execution.get('lifecycle')
            lifecycle_status = (
                lifecycle.get('status')
                if isinstance(lifecycle, dict)
                else (lifecycle if isinstance(lifecycle, str) else None)
            )
            lifecycle_error = lifecycle.get('error') if isinstance(lifecycle, dict) else None
            row_type = row.get('type') or row.get('event')
            failed = (
                row_type == 'node_error'
                or lifecycle_status == 'failed'
                or row.get('ok') is False
                or row.get('error') is not None
                or data.get('error') is not None
                or lifecycle_error is not None
            )
            started = (
                not failed
                and (row_type == 'node_start' or lifecycle_status == 'started')
            )
            non_ok = (
                lifecycle_status in _NON_OK_LIFECYCLE_STATUSES
                or row_type in _NON_OK_ROW_TYPES
            )
            ok_flag = (
                not failed
                and not started
                and not non_ok
                and (
                    lifecycle_status == 'completed'
                    or (
                        lifecycle_status is None
                        and (row.get('ok') is True or row_type in _OK_ROW_TYPES)
                    )
                )
            )
            event = {
                'node_id': node_id,
                'provider': provider,
                'model': model,
                'effort': effort,
                'type': row_type or lifecycle_status,
                'timestamp': row.get('timestamp') or row.get('at') or row.get('ts'),
                'ok': ok_flag,
                'started': started,
                'failed': failed,
            }
            if requested_model is not None:
                event['requested_model'] = requested_model
            if resolved_model is not None:
                event['resolved_model'] = resolved_model
            events.append(event)
    return events


def event_route_mismatches(event, expected_route):
    exp_p = expected_route.get('provider')
    exp_m = expected_route.get('model')
    exp_e = expected_route.get('effort')
    obs_p = event.get('provider')
    obs_m = event.get('model')
    obs_req_m = event.get('requested_model')
    obs_res_m = event.get('resolved_model')
    obs_e = event.get('effort')
    mismatches = []
    if obs_p and exp_p and obs_p != exp_p:
        mismatches.append(f'provider observed={obs_p!r} expected={exp_p!r}')
    if exp_m:
        if obs_m and obs_m != exp_m:
            mismatches.append(f'model observed={obs_m!r} expected={exp_m!r}')
        elif obs_res_m and obs_res_m != exp_m:
            mismatches.append(f'resolved model observed={obs_res_m!r} expected={exp_m!r}')
        if obs_req_m and obs_req_m != exp_m and obs_req_m != obs_m:
            mismatches.append(f'requested model observed={obs_req_m!r} expected={exp_m!r}')
    if obs_e and exp_e and obs_e != exp_e:
        mismatches.append(f'effort observed={obs_e!r} expected={exp_e!r}')
    return mismatches


def summarize_route_events(events, expected_route):
    """Evaluate all parsed provider events against expected_route in one canonical place."""
    exp_p = expected_route.get('provider')
    exp_m = expected_route.get('model')
    exp_e = expected_route.get('effort')
    for ev in events:
        mismatches = event_route_mismatches(ev, expected_route)
        if mismatches:
            return {
                'mismatch': (ev, mismatches),
                'verified': False,
                'status': 'routing_mismatch',
                'first_event': ev,
                'observed_route': {
                    'provider': ev.get('provider'),
                    'model': ev.get('model'),
                    'effort': ev.get('effort'),
                },
            }
    ok_events = [ev for ev in events if ev.get('ok') is True]
    failed_events = [ev for ev in events if ev.get('failed') is True]
    ok_route_events = [
        ev for ev in ok_events
        if ev.get('provider') == exp_p and ev.get('model') == exp_m
    ]
    has_ok_route = bool(ok_route_events)
    if exp_e is None:
        effort_verified = True
        first_event = ok_route_events[0] if ok_route_events else (ok_events[0] if ok_events else (events[0] if events else None))
    else:
        ok_effort_events = [ev for ev in ok_route_events if ev.get('effort') == exp_e]
        effort_verified = bool(ok_effort_events) or any(
            ev.get('ok') is True and ev.get('effort') == exp_e for ev in events
        )
        first_event = (
            ok_effort_events[0]
            if ok_effort_events
            else (ok_route_events[0] if ok_route_events else (ok_events[0] if ok_events else (events[0] if events else None)))
        )

    verified = has_ok_route and effort_verified
    if not events:
        status = 'unverified_no_provider_event'
    elif verified:
        status = 'verified'
    elif not ok_events:
        status = 'provider_event_failed' if failed_events else 'started_pending_provider_event'
    elif not has_ok_route:
        status = 'pending'
    else:
        status = 'effort_unverified'

    if first_event is None:
        obs_route = {'provider': None, 'model': None, 'effort': None}
    else:
        obs_p = first_event.get('provider')
        obs_m = first_event.get('model')
        obs_e = first_event.get('effort') if first_event.get('effort') is not None else (exp_e if effort_verified else None)
        obs_route = {'provider': obs_p, 'model': obs_m, 'effort': obs_e}
    return {
        'mismatch': None,
        'verified': verified,
        'status': status,
        'first_event': first_event,
        'observed_route': obs_route,
    }


def ensure_child_terminal(child_run_id, child_status, *, archon_fn, run_fn, env):
    """Confirm child_run_id is terminal, issuing abandon/cancel and re-querying Archon before returning True."""
    if child_status in TERMINAL_RUN_STATUSES:
        return True
    stop_archon_run(child_run_id, status=child_status, run_fn=run_fn, env=env)
    try:
        refreshed = archon_fn('workflow', 'get', child_run_id, '--verbose')
    except (ValueError, OSError, subprocess.SubprocessError):
        return False
    return (
        isinstance(refreshed, dict)
        and refreshed.get('id') == child_run_id
        and refreshed.get('status') in TERMINAL_RUN_STATUSES
    )


def evaluate_run_routing(run_doc, log_text, expected_route):
    """Evaluate JSONL provider events (with diagnostic-only static run metadata) against expected_route."""
    events = extract_provider_events_from_logs(log_text)
    if not events:
        # Archon v0.19.0 does not mirror workflow-YAML route overrides into metadata.ai_configuration;
        # treat static metadata as diagnostic only and wait for actual JSONL provider execution events.
        obs_provider, obs_model, obs_effort = extract_ai_configuration_route(run_doc)
        if obs_provider or obs_model:
            meta_route = {
                'provider': obs_provider,
                'model': obs_model,
                'effort': obs_effort,
            }
            meta_mismatches = event_route_mismatches(meta_route, expected_route)
            return {
                'mismatch': None,
                'verified': False,
                'status': 'metadata_only_pending_provider_event',
                'first_event': None,
                'metadata_route': meta_route,
                'metadata_differs_from_expected': bool(meta_mismatches),
                'observed_route': None,
                'events_checked': 0,
            }
        return {
            'mismatch': None,
            'verified': False,
            'status': 'unverified_no_provider_event',
            'first_event': None,
            'metadata_route': None,
            'metadata_differs_from_expected': False,
            'observed_route': None,
            'events_checked': 0,
        }

    # Check ALL provider events (including node_start and failed events) via canonical route-event summary.
    summary = summarize_route_events(events, expected_route)
    return {
        **summary,
        'metadata_route': None,
        'events_checked': len(events),
    }


def require_adoption_collector_route(run_id, expected_route):
    """Accept only successful execution on the bound route, never static route metadata."""
    logs = fetch_workflow_logs(run_id)
    events = [event for event in extract_provider_events_from_logs(logs)
              if event.get('node_id') == 'adoption_evidence']
    proof = summarize_route_events(events, expected_route)
    require(proof['verified'], 'adoption evidence retry collector route is not verified; inspect the stopped run and provider logs')


def verify_switch_routing(
    child_run_id,
    expected_route,
    old_route,
    *,
    archon_fn=None,
    logs_fn=None,
    run_fn=None,
    env=None,
    switch_id=None,
    parent_run_id=None,
):
    """Verify zero provider-route mismatches across all events and at least one successful target-route event."""
    call_archon = archon if archon_fn is None else archon_fn
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else env

    if parent_run_id is not None:
        require(
            child_run_id != parent_run_id,
            f'refusing to verify or cancel parent run {parent_run_id} as switched child',
        )
    child_run = call_archon('workflow', 'get', child_run_id, '--verbose')
    require(isinstance(child_run, dict) and child_run.get('id') == child_run_id,
            f'unable to verify switched child run {child_run_id}')
    if switch_id is not None:
        require(
            _run_matches_switch(child_run, switch_id, parent_run_id=parent_run_id),
            f'candidate child run {child_run_id} does not match switch {switch_id}; '
            'refusing to verify or cancel unrelated run',
        )
    child_status = child_run.get('status')

    if logs_fn is not None:
        log_text = logs_fn(child_run_id)
    else:
        log_text = fetch_workflow_logs(
            child_run_id,
            run_fn=call_run,
            env=call_env,
            require_on_terminal=True,
            child_status=child_status,
        )

    exp_p = expected_route.get('provider')
    exp_m = expected_route.get('model')
    exp_e = expected_route.get('effort')

    def _cancel_and_raise(obs_event, mismatches):
        terminal = ensure_child_terminal(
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
        raise RoutingMismatchError(
            f"routing error: child run {child_run_id}{node_note} routed to {obs_p}/{obs_m} (effort={obs_e}) "
            f"instead of requested {exp_p}/{exp_m} (effort={exp_e}) [{'; '.join(mismatches)}]; {stop_note}",
            child_terminal=terminal,
        )

    evaluation = evaluate_run_routing(child_run, log_text, expected_route)
    if evaluation['mismatch'] is not None:
        bad_ev, mismatches = evaluation['mismatch']
        _cancel_and_raise(bad_ev, mismatches)

    proof = {
        'verified': evaluation['verified'],
        'status': evaluation['status'],
        'child_run_id': child_run_id,
        'child_status': child_status,
        'first_provider_event': evaluation['first_event'],
        'observed_route': evaluation['observed_route'],
    }
    if evaluation['metadata_route'] is not None:
        proof['metadata_route'] = evaluation['metadata_route']
        if evaluation.get('metadata_differs_from_expected'):
            proof['metadata_differs_from_expected'] = True
    if evaluation['events_checked']:
        proof['events_checked'] = evaluation['events_checked']
    return proof
