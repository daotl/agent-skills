"""Stop diagnosis, Archon adapter inspection, isolated live probing, and route preflight."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from acceptance_cli import require
import linked_run as lr
from provider_routing import (
    TERMINAL_RUN_STATUSES,
    UUID_RE,
    extract_provider_events_from_logs,
    fetch_workflow_logs,
    parse_run_id_from_output,
    stop_archon_run,
    summarize_route_events,
)
import recovery_policy as rp
import run_watch as rw
import workflow_config as wc


_ADAPTER_UNAVAILABLE_RE = re.compile(
    r'\b(provider .* is not installed|no providers installed|unknown provider|unsupported provider|'
    r'adapter unavailable|command not found|not installed|executable not found|'
    r'authentication failed|invalid api key|unauthorized|not logged in)\b|'
    r'未安装|适配器不可用|认证失败',
    re.I,
)
_INVALID_RESPONSE_RE = re.compile(
    r'\b(unstructured .* output|invalid review receipt|non-json|schema[_ ]invalid|'
    r'malformed|truncated executor output|expected json object)\b',
    re.I,
)
_TRANSIENT_DISCONNECT_RE = re.compile(
    r'\b(disconnect(?:ed)?|connection reset|econnreset|etimedout|timed out|timeout|'
    r'502|503|504|529|overloaded|temporarily unavailable|transport|network hiccup|interrupted)\b|'
    r'断开|超时|网络波动',
    re.I,
)
_RESET_ISO_RE = re.compile(
    r'(?:resets?\s+at|resumeAt|try\s+again\s+at|available\s+at)\s*[:=]?\s*'
    r'(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?)',
    re.I,
)

_PROVIDER_CLI_MAP = {
    'agy': 'agy',
    'antigravity': 'agy',
    'claude': 'claude',
    'codex': 'codex',
    'pi': 'pi',
    'gemini': 'gemini',
}

_WRITE_STAGES = frozenset({'plan_review', 'implement', 'simplify', 'fix_code'})
_EXEC_STAGES = frozenset({'implement', 'simplify', 'fix_code', 'adoption_evidence'})

_PROBE_SKIP_EXTENSIONS = frozenset({
    '.db', '.db-wal', '.db-shm', '.db-journal',
    '.sqlite', '.sqlite3', '.wal', '.shm', '.journal',
    '.lock', '.pid', '.log',
})
_MAX_PROBE_CONFIG_BYTES = 1024 * 1024


def extract_reset_time(run, texts):
    """Return provider-supplied reset time ONLY when explicitly present; never fabricate one."""
    metadata = run.get('metadata') if isinstance(run.get('metadata'), dict) else {}
    for container in (
        run.get('attention'),
        metadata.get('attention'),
        metadata.get('wait'),
        metadata.get('usage_limit'),
    ):
        if isinstance(container, dict):
            for key in ('resumeAt', 'resume_at', 'resetAt', 'reset_at', 'retry_after_at'):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    for text in texts:
        if not isinstance(text, str):
            continue
        m = _RESET_ISO_RE.search(text)
        if m:
            return m[1].strip()
    return None


def diagnose_stop(run, record, artifacts):
    """Distinguish quota exhaustion, transient disconnect, invalid response, unavailable adapter, and human decisions."""
    status = run.get('status')
    metadata = run.get('metadata') if isinstance(run.get('metadata'), dict) else {}
    first_node, node_error, failure_kind = rw.extract_failure(record)

    recovery_raw = lr.read_artifact(artifacts, 'recovery', required=False)
    stage_blocker_raw = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    scope_doc = lr.read_artifact(artifacts, 'scope', required=False)
    current_scope = scope_doc.get('scope') if isinstance(scope_doc, dict) and isinstance(scope_doc.get('scope'), str) else None
    stage_blocker_blocked = (
        stage_blocker_raw
        if isinstance(stage_blocker_raw, dict) and stage_blocker_raw.get('status') == 'blocked'
        else None
    )
    if status == 'failed':
        recovery = recovery_raw if rw.recovery_applies(first_node, node_error, recovery_raw) else None
        stage_blocker = (
            stage_blocker_blocked
            if rw.stage_blocker_applies(first_node, node_error, stage_blocker_blocked, current_scope=current_scope)
            else None
        )
        if recovery is None and rp.cooccurring_recovery_applies(first_node, recovery_raw, stage_blocker, current_scope):
            recovery = recovery_raw
    else:
        recovery = None
        stage_blocker = None

    attention = run.get('attention') if isinstance(run.get('attention'), dict) else metadata.get('attention')
    rec_report = recovery.get('report') if isinstance(recovery, dict) and isinstance(recovery.get('report'), dict) else None
    rec_ext = rec_report.get('external_review') if isinstance(rec_report, dict) and isinstance(rec_report.get('external_review'), dict) else None
    rec_reason = recovery.get('reason') if isinstance(recovery, dict) else ''
    blocker_reason = stage_blocker.get('reason') if isinstance(stage_blocker, dict) else ''
    blocker_cat = stage_blocker.get('category') if isinstance(stage_blocker, dict) else None

    texts = [node_error, rec_reason, blocker_reason]
    if isinstance(rec_ext, dict) and isinstance(rec_ext.get('failure_reason'), str):
        texts.append(rec_ext['failure_reason'])
    if isinstance(attention, dict) and isinstance(attention.get('message'), str):
        texts.append(attention['message'])
    combined = '\n'.join(t for t in texts if isinstance(t, str) and t.strip())
    reset_at = extract_reset_time(run, texts)

    def _result(category, reason, *, decisions=(), reset=None, retry_safe=False):
        return {
            'category': category,
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': reason,
            'decisions': list(decisions),
            'reset_at': reset,
            'retry_original_safe': retry_safe,
        }

    # 1. Human product decision takes clear precedence when active decision questions exist.
    decisions = []
    if isinstance(rec_report, dict) and isinstance(rec_report.get('decisions'), list):
        decisions = [q for q in rec_report['decisions'] if isinstance(q, str) and q.strip()]
    if not decisions and blocker_cat == 'human_decision_required':
        qs = stage_blocker.get('decision_questions') if isinstance(stage_blocker, dict) else None
        if isinstance(qs, list):
            decisions = [q for q in qs if isinstance(q, str) and q.strip()]
    if decisions:
        return _result(
            'human_decision_required',
            'human product decision required; switching providers will not answer product questions',
            decisions=decisions,
        )

    from adoption_evidence import receipt_rejection
    if status == 'failed' and receipt_rejection(artifacts, first_node, node_error, record):
        return _result('invalid_response', 'adoption evidence receipt rejected; collect a new receipt once')

    # 2. Quota exhaustion
    if lr.is_quota_failure(node_error, attention=attention, recovery=recovery, stage_blocker=stage_blocker):
        return _result(
            'quota_exhausted',
            (node_error or rec_reason or blocker_reason or 'provider quota exhausted').strip(),
            reset=reset_at,
        )

    # 3. Adapter unavailable / auth failure
    if ((isinstance(rec_ext, dict) and rec_ext.get('failure_class') in ('auth_failed',))
            or bool(_ADAPTER_UNAVAILABLE_RE.search(combined))):
        return _result(
            'adapter_unavailable',
            (node_error or rec_reason or blocker_reason or 'provider adapter or authentication unavailable').strip(),
        )

    # 4. Invalid / unstructured response
    if ((isinstance(rec_ext, dict) and rec_ext.get('failure_class') == 'schema_invalid')
            or bool(_INVALID_RESPONSE_RE.search(combined))):
        return _result(
            'invalid_response',
            (node_error or rec_reason or blocker_reason or 'invalid or unstructured provider response').strip(),
        )

    # 5. Transient disconnect
    if ((isinstance(rec_ext, dict) and rec_ext.get('failure_class') in ('interrupted', 'timeout', 'transport_unavailable'))
            or bool(_TRANSIENT_DISCONNECT_RE.search(combined))):
        return _result(
            'transient_disconnect',
            (node_error or rec_reason or blocker_reason or 'transient provider disconnect or timeout').strip(),
            reset=reset_at,
            retry_safe=True,
        )

    if status == 'paused':
        return _result('operator_paused', 'run is paused by operator', reset=reset_at, retry_safe=True)
    if status == 'cancelled':
        return _result('cancelled', 'run was cancelled')
    return _result(
        'other',
        (node_error or rec_reason or blocker_reason or f'run stopped in state {status}').strip(),
        reset=reset_at,
    )


def inspect_archon_adapters(provider, *, model=None, effort=None, env=None, run_fn=None, which_fn=None):
    """Inspect installed Archon workflow adapters and distinguish standalone CLI reachability from adapter availability."""
    provider = wc.yaml_safe_scalar(provider, 'provider')
    if model is not None:
        model = wc.yaml_safe_scalar(model, 'model')
    if effort is not None:
        effort = wc.yaml_safe_scalar(effort, 'effort')
    call_run = subprocess.run if run_fn is None else run_fn
    call_which = shutil.which if which_fn is None else which_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else env

    cli_name = _PROVIDER_CLI_MAP.get(provider, provider)
    cli_path = call_which(cli_name)
    cli_reachable = bool(cli_path)

    installed_providers = []
    providers_line_seen = False
    workflow_adapter_available = False
    authenticated = None
    auth_detail = None

    # 1. Check `archon validate workflows` with a tiny synthetic workflow naming this provider.
    try:
        with tempfile.TemporaryDirectory() as tmp:
            wf_dir = Path(tmp) / '.archon' / 'workflows'
            wf_dir.mkdir(parents=True)
            lines = ['name: preflight-probe', 'description: provider check', f'provider: {provider}']
            if model:
                lines.append(f'model: {model}')
            if effort and wc.valid_effort(effort):
                lines.append(f'effort: {effort}')
            lines.extend(['nodes:', '  - id: probe', '    prompt: ping'])
            (wf_dir / 'preflight-probe.yaml').write_text('\n'.join(lines) + '\n', encoding='utf-8')
            val = call_run(
                ['archon', 'validate', 'workflows', 'preflight-probe', '--workflow-source', tmp],
                capture_output=True, text=True, env=call_env, timeout=20,
            )
            combined = (val.stdout or '') + '\n' + (val.stderr or '')
            workflow_adapter_available = (val.returncode == 0) and not wc.has_provider_validation_warning(combined)
    except (OSError, subprocess.SubprocessError):
        workflow_adapter_available = False

    # 2. Best-effort discovery of installed providers and auth via `archon ai default` / `archon doctor`.
    try:
        default_proc = call_run(['archon', 'ai', 'default'], capture_output=True, text=True, env=call_env, timeout=15)
        default_out = (default_proc.stdout or '') + '\n' + (default_proc.stderr or '')
        m = re.search(r'Providers:[ \t]*(.*)', default_out)
        if m:
            providers_line_seen = True
            installed_providers = [
                p.strip() for p in re.split(r'[,\s]+', m[1].strip())
                if p.strip() and p.strip().lower() != 'none'
            ]
    except (OSError, subprocess.SubprocessError):
        pass

    if providers_line_seen:
        workflow_adapter_available = workflow_adapter_available and (provider in installed_providers)

    try:
        doc_proc = call_run(['archon', 'doctor'], capture_output=True, text=True, env=call_env, timeout=20)
        doc_out = (doc_proc.stdout or '') + '\n' + (doc_proc.stderr or '')
        if 'AI credentials: none connected' in doc_out:
            # Archon's doctor line checks only its optional SQLite vault; native CLI logins and env vars still work.
            auth_detail = (
                'no Archon vault AI credentials connected; native CLI logins or environment '
                'variables may still authenticate (verify with --probe)'
            )
    except (OSError, subprocess.SubprocessError):
        pass

    return {
        'provider': provider,
        'cli_reachable': cli_reachable,
        'cli_path': cli_path,
        'workflow_adapter_available': workflow_adapter_available,
        'installed_providers': installed_providers,
        'adapter_source': f'archon-provider:{provider}' if workflow_adapter_available else None,
        'authenticated': authenticated,
        'auth_detail': auth_detail,
        'models': None,
        'supported_efforts': list(wc.VALID_EFFORTS) if workflow_adapter_available else None,
        'capabilities': {
            'noninteractive': workflow_adapter_available,
            'structured_output': workflow_adapter_available,
            'read_only': workflow_adapter_available,
            'write_tools': workflow_adapter_available,
            'shell_exec': workflow_adapter_available,
        },
        'supported_execution_paths': ['linked_snapshot'] if workflow_adapter_available else [],
    }


def _extract_probe_structured_ok(run_detail, parsed_run=None):
    """Return True if a synthetic probe run produced valid structured output (`probe_ok: true`)."""
    def _check_obj(obj):
        if isinstance(obj, dict):
            if obj.get('probe_ok') is True:
                return True
            for key in ('output', 'result', 'structured_output'):
                if _check_obj(obj.get(key)):
                    return True
        elif isinstance(obj, str) and obj.strip().startswith('{'):
            try:
                inner = json.loads(obj)
            except ValueError:
                return False
            if isinstance(inner, dict) and inner.get('probe_ok') is True:
                return True
        return False

    if _check_obj(parsed_run):
        return True
    if not isinstance(run_detail, dict):
        return False
    if _check_obj(run_detail):
        return True
    for node in run_detail.get('nodes') or []:
        if isinstance(node, dict) and _check_obj(node):
            return True
    tr = run_detail.get('terminal_record')
    if isinstance(tr, dict):
        for node in tr.get('nodes') or []:
            if isinstance(node, dict) and _check_obj(node):
                return True
    return False


def _stage_probe_archon_home(real_archon_home, probe_archon_home):
    """Mirror installed plugins and non-DB config/auth files into an isolated ARCHON_HOME."""
    if not real_archon_home.is_dir():
        return
    plugins_src = real_archon_home / 'plugins'
    try:
        if plugins_src.is_dir():
            os.symlink(plugins_src.resolve(), probe_archon_home / 'plugins', target_is_directory=True)
    except OSError:
        pass
    try:
        for entry in real_archon_home.iterdir():
            if entry.is_symlink() or not entry.is_file():
                continue
            name_lower = entry.name.lower()
            if name_lower.startswith('archon.db'):
                continue
            if any(name_lower.endswith(ext) for ext in _PROBE_SKIP_EXTENSIONS):
                continue
            try:
                if entry.stat().st_size > _MAX_PROBE_CONFIG_BYTES:
                    continue
                shutil.copy2(entry, probe_archon_home / entry.name)
            except OSError:
                pass
    except OSError:
        pass


def default_live_probe(requested, adapter, *, env=None, run_fn=None):
    """Run a minimal synthetic one-node Archon workflow probe in an isolated ARCHON_HOME without polluting projects."""
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else dict(env)
    provider = wc.yaml_safe_scalar(requested['provider'], 'provider')
    model = wc.yaml_safe_scalar(requested['model'], 'model')
    effort = requested.get('effort')
    if effort is not None:
        effort = wc.yaml_safe_scalar(effort, 'effort')
        require(wc.valid_effort(effort), f'unsupported reasoning effort: {effort}')
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_dir = tmp_path / 'workspace'
            wf_dir = ws_dir / '.archon' / 'workflows'
            wf_dir.mkdir(parents=True)

            # Isolate ARCHON_HOME and DATABASE_URL so --folder never pollutes caller DB/state,
            # while mirroring installed plugins and non-DB config/auth files.
            probe_archon_home = tmp_path / 'archon-home'
            probe_archon_home.mkdir()
            real_archon_home = (
                Path(call_env['ARCHON_HOME'])
                if call_env.get('ARCHON_HOME')
                else Path(call_env.get('HOME') or Path.home()) / '.archon'
            )
            _stage_probe_archon_home(real_archon_home, probe_archon_home)
            probe_env = {**call_env, 'ARCHON_HOME': str(probe_archon_home), 'DATABASE_URL': ''}

            lines = [
                'name: preflight-live-probe',
                'description: minimal synthetic route probe',
                f'provider: {provider}',
                f'model: {model}',
            ]
            if effort is not None:
                lines.append(f'effort: {effort}')
            lines.extend([
                'nodes:',
                '  - id: probe',
                '    prompt: |',
                '      Minimal synthetic probe. Do not inspect files or run commands. Return {"probe_ok": true}.',
                '    output_format:',
                '      type: object',
                '      additionalProperties: false',
                '      required: [probe_ok]',
                '      properties:',
                '        probe_ok: {type: boolean}',
            ])
            (wf_dir / 'preflight-live-probe.yaml').write_text('\n'.join(lines) + '\n', encoding='utf-8')

            probe_run_id = None
            run_terminal = False
            try:
                proc = call_run(
                    [
                        'archon', 'workflow', 'run', 'preflight-live-probe',
                        '--workflow-source', str(ws_dir),
                        '--cwd', str(ws_dir),
                        '--folder',
                        '--no-worktree',
                        '--detach',
                        '--json',
                    ],
                    capture_output=True, text=True, env=probe_env, timeout=30,
                )
                stdout_text = proc.stdout if isinstance(getattr(proc, 'stdout', None), str) else ''
                stderr_text = proc.stderr if isinstance(getattr(proc, 'stderr', None), str) else ''
                if proc.returncode != 0:
                    detail = (stderr_text or stdout_text).strip() or f'exit {proc.returncode}'
                    return {
                        'probed': True,
                        'ok': False,
                        'provider': None,
                        'model': None,
                        'effort': None,
                        'structured_output': False,
                        'error': f'synthetic live probe failed ({detail})',
                    }
                parsed = None
                try:
                    parsed = json.loads(stdout_text) if stdout_text.strip() else None
                except ValueError:
                    parsed = None
                obs_p = obs_m = obs_e = None
                if isinstance(parsed, dict):
                    obs_p = parsed.get('provider') or parsed.get('assistant')
                    obs_m = parsed.get('model')
                    obs_e = parsed.get('effort') or parsed.get('reasoning_effort')
                probe_run_id = parse_run_id_from_output(stdout_text, stderr_text)

                run_detail = None
                if isinstance(probe_run_id, str) and UUID_RE.fullmatch(probe_run_id):
                    wait_proc = call_run(
                        ['archon', 'workflow', 'wait', probe_run_id, '--json', '--timeout', '60'],
                        capture_output=True, text=True, env=probe_env, timeout=65,
                    )
                    wait_out = wait_proc.stdout if isinstance(getattr(wait_proc, 'stdout', None), str) else ''
                    try:
                        wait_doc = json.loads(wait_out) if wait_out.strip() else None
                    except ValueError:
                        wait_doc = None
                    if isinstance(wait_doc, dict):
                        attn = wait_doc.get('attention')
                        if isinstance(attn, dict) and attn.get('status') in TERMINAL_RUN_STATUSES:
                            run_terminal = True

                    get_proc = call_run(
                        ['archon', 'workflow', 'get', probe_run_id, '--json', '--verbose'],
                        capture_output=True, text=True, env=probe_env, timeout=20,
                    )
                    get_out = get_proc.stdout if get_proc.returncode == 0 and isinstance(getattr(get_proc, 'stdout', None), str) else ''
                    try:
                        run_detail = json.loads(get_out) if get_out.strip() else None
                    except ValueError:
                        run_detail = None
                    if isinstance(run_detail, dict) and run_detail.get('status') in TERMINAL_RUN_STATUSES:
                        run_terminal = True

                completed_ok = (
                    (isinstance(run_detail, dict) and run_detail.get('status') == 'completed')
                    or (run_detail is None and isinstance(parsed, dict) and parsed.get('status') == 'completed')
                )
                structured_ok = _extract_probe_structured_ok(run_detail, parsed)
                expected_route = {'provider': provider, 'model': model, 'effort': effort}
                route_mismatch = None
                events_verified = None
                if isinstance(probe_run_id, str) and UUID_RE.fullmatch(probe_run_id):
                    log_text = fetch_workflow_logs(probe_run_id, run_fn=call_run, env=probe_env)
                    events = extract_provider_events_from_logs(log_text)
                    if events:
                        summary = summarize_route_events(events, expected_route)
                        route_mismatch = summary['mismatch']
                        events_verified = summary['verified']
                        obs_route = summary['observed_route']
                        if route_mismatch is not None or summary['verified']:
                            obs_p = obs_route.get('provider') or obs_p
                            obs_m = obs_route.get('model') or obs_m
                            obs_e = obs_route.get('effort') if obs_route.get('effort') is not None else obs_e
                        else:
                            ok_events = [ev for ev in events if ev.get('ok') is True]
                            if ok_events:
                                obs_p = next((ev.get('provider') for ev in ok_events if ev.get('provider')), obs_p)
                                obs_m = next((ev.get('model') for ev in ok_events if ev.get('model')), obs_m)
                                obs_e = next((ev.get('effort') for ev in ok_events if ev.get('effort') is not None), obs_e)
                run_failed = isinstance(run_detail, dict) and run_detail.get('status') not in (None, 'completed')
                effort_ok = effort is None or obs_e == effort
                probe_ok = bool(
                    route_mismatch is None
                    and (events_verified is not False)
                    and obs_p == provider
                    and obs_m == model
                    and effort_ok
                    and structured_ok
                    and completed_ok
                    and not run_failed
                )
                err_msg = None
                if not probe_ok:
                    if route_mismatch is not None:
                        err_msg = f"synthetic live probe route mismatch: {'; '.join(route_mismatch[1])}"
                    elif run_failed:
                        err_msg = f"synthetic live probe ended with status={run_detail.get('status')}"
                    elif not structured_ok:
                        err_msg = 'synthetic live probe did not produce valid structured output ({"probe_ok": true})'
                    else:
                        err_msg = 'synthetic live probe did not observe matching provider event and structured output'
                return {
                    'probed': True,
                    'ok': probe_ok,
                    'provider': obs_p,
                    'model': obs_m,
                    'effort': obs_e,
                    'structured_output': structured_ok,
                    'error': err_msg,
                }
            finally:
                if isinstance(probe_run_id, str) and UUID_RE.fullmatch(probe_run_id) and not run_terminal:
                    stop_archon_run(probe_run_id, run_fn=call_run, env=probe_env)
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            'probed': True,
            'ok': False,
            'provider': None,
            'model': None,
            'effort': None,
            'structured_output': False,
            'error': f'synthetic live probe error: {exc}',
        }


def evaluate_live_probe(requested, adapter, *, env=None, run_fn=None, probe_fn=None):
    """Run the synthetic live probe and classify observed provider/model/effort and structured output."""
    provider = requested['provider']
    model = requested['model']
    effort = requested.get('effort')
    runner = default_live_probe if probe_fn is None else probe_fn
    probe_res = runner(requested, adapter, env=env, run_fn=run_fn)
    observed = {
        'probed': bool(probe_res.get('probed')),
        'provider': probe_res.get('provider'),
        'model': probe_res.get('model'),
        'effort': probe_res.get('effort'),
        'structured_output': probe_res.get('structured_output'),
        'error': probe_res.get('error'),
        'note': 'synthetic minimal probe (no repository secrets, logs, or recovery tokens)',
    }
    probe_matches = (
        probe_res.get('ok') is True
        and probe_res.get('provider') == provider
        and probe_res.get('model') == model
        and (effort is None or probe_res.get('effort') == effort)
        and probe_res.get('structured_output') is True
    )
    if probe_matches:
        return observed, {
            'name': 'live_probe',
            'status': 'pass',
            'detail': f"synthetic probe verified {provider}/{model}" + (f' (effort={effort})' if effort else ''),
            'remediation': None,
        }, None, None
    err_detail = probe_res.get('error') or (
        f"observed route ({probe_res.get('provider')}/{probe_res.get('model')}/"
        f"effort={probe_res.get('effort')}, structured_output={probe_res.get('structured_output')}) "
        f"does not match requested ({provider}/{model}/effort={effort})"
    )
    remediation = (
        f'Live synthetic probe failed: {err_detail}. '
        'Fix the adapter/model configuration or choose another route; silent substitution is refused.'
    )
    return observed, {
        'name': 'live_probe',
        'status': 'fail',
        'detail': err_detail,
        'remediation': remediation,
    }, 'live_probe', remediation


def _check_adapter_and_path(provider, adapter, checks, unsupported, instructions):
    cli_reachable = bool(adapter.get('cli_reachable'))
    cli_path = adapter.get('cli_path')
    adapter_ok = bool(adapter.get('workflow_adapter_available'))
    installed = list(adapter.get('installed_providers') or [])

    if adapter_ok:
        checks.append({
            'name': 'workflow_adapter',
            'status': 'pass',
            'detail': f"Archon workflow adapter '{provider}' is installed ({adapter.get('adapter_source') or provider})",
            'remediation': None,
        })
    else:
        if cli_reachable:
            detail = (
                f"standalone CLI '{provider}' is reachable at {cli_path}, but no Archon workflow adapter "
                f"is available for '{provider}' (installed Archon providers: {', '.join(installed) or 'none'})"
            )
            remediation = (
                f"A working standalone '{provider}' CLI does not register an Archon workflow provider. "
                f"Install or implement an Archon-compatible '{provider}' adapter first, or select an installed "
                f"Archon provider ({', '.join(installed) or 'run archon provider add <provider>'})."
            )
        else:
            detail = (
                f"Archon workflow adapter '{provider}' is not available and standalone CLI was not found on PATH "
                f"(installed Archon providers: {', '.join(installed) or 'none'})"
            )
            remediation = (
                f"Install an Archon workflow provider adapter for '{provider}' (for example "
                f"`archon provider add {provider}` if maintained) or select an installed provider "
                f"({', '.join(installed) or 'none'})."
            )
        checks.append({'name': 'workflow_adapter', 'status': 'fail', 'detail': detail, 'remediation': remediation})
        unsupported.append(f'workflow_adapter:{provider}')
        instructions.append(remediation)

    exec_paths = list(adapter.get('supported_execution_paths') or [])
    chosen_path = 'linked_snapshot' if (adapter_ok and 'linked_snapshot' in exec_paths) else None
    if adapter_ok and chosen_path is not None:
        checks.append({
            'name': 'execution_path',
            'status': 'pass',
            'detail': f'Archon execution path available: {chosen_path}',
            'remediation': None,
        })
    elif adapter_ok:
        remediation = (
            'Installed Archon version supports neither run-scoped resume overrides nor linked-snapshot routing '
            f"for provider '{provider}'. Upgrade Archon or choose a supported route."
        )
        checks.append({
            'name': 'execution_path',
            'status': 'fail',
            'detail': 'no supported Archon execution path available for requested provider',
            'remediation': remediation,
        })
        unsupported.append('archon_execution_path')
        instructions.append(remediation)
    return cli_reachable, cli_path, adapter_ok, installed, chosen_path


def _check_model_and_effort(provider, model, effort, adapter, adapter_ok, checks, unsupported, instructions):
    catalog = adapter.get('models')
    resolved_model = None
    if adapter_ok:
        if catalog is not None:
            if model in catalog:
                resolved_model = model
                checks.append({
                    'name': 'model_catalog',
                    'status': 'pass',
                    'detail': f"exact model '{model}' found in '{provider}' catalog",
                    'remediation': None,
                })
            else:
                remediation = (
                    f"Model '{model}' is not available in provider '{provider}' catalog "
                    f"(available: {', '.join(catalog[:10]) or 'none'}). Select an exact supported model; "
                    'execute-plan will never silently substitute another model or provider.'
                )
                checks.append({
                    'name': 'model_catalog',
                    'status': 'fail',
                    'detail': f"model '{model}' not found in '{provider}' catalog",
                    'remediation': remediation,
                })
                unsupported.append(f'model:{model}')
                instructions.append(remediation)
        else:
            resolved_model = model
            checks.append({
                'name': 'model_catalog',
                'status': 'warn',
                'detail': f"adapter '{provider}' does not expose a static model catalog; passing exact '{model}' without substitution",
                'remediation': None,
            })

    resolved_effort = None
    if effort is not None:
        if not wc.valid_effort(effort):
            remediation = (
                f"Reasoning effort '{effort}' is not supported by Archon "
                f"(valid: {', '.join(wc.VALID_EFFORTS)}). Specify a supported effort."
            )
            checks.append({
                'name': 'effort_support',
                'status': 'fail',
                'detail': f"effort '{effort}' is not a valid Archon effort",
                'remediation': remediation,
            })
            unsupported.append(f'effort:{effort}')
            instructions.append(remediation)
        elif adapter_ok:
            sup_efforts = adapter.get('supported_efforts')
            allowed_efforts = sup_efforts.get(model) if isinstance(sup_efforts, dict) else sup_efforts
            if allowed_efforts is not None and effort not in allowed_efforts:
                remediation = (
                    f"Effort '{effort}' is not supported by '{provider}/{model}' "
                    f"(supported: {', '.join(allowed_efforts) or 'none'}). Never silently substitute another effort."
                )
                checks.append({
                    'name': 'effort_support',
                    'status': 'fail',
                    'detail': f"effort '{effort}' unsupported for '{provider}/{model}'",
                    'remediation': remediation,
                })
                unsupported.append(f'effort:{effort}')
                instructions.append(remediation)
            else:
                resolved_effort = effort
                checks.append({
                    'name': 'effort_support',
                    'status': 'pass',
                    'detail': f"effort '{effort}' supported for '{provider}/{model}'",
                    'remediation': None,
                })
    else:
        checks.append({
            'name': 'effort_support',
            'status': 'pass',
            'detail': 'no explicit effort override requested',
            'remediation': None,
        })
    return resolved_model, resolved_effort


def _check_auth_and_capabilities(provider, required_stages, adapter, adapter_ok, checks, unsupported, instructions):
    if not adapter_ok:
        return
    auth_ok = adapter.get('authenticated')
    if auth_ok is False:
        remediation = (
            f"Authenticate provider '{provider}' before switching "
            f"({adapter.get('auth_detail') or 'run archon ai login or archon ai key set'})."
        )
        checks.append({
            'name': 'authentication',
            'status': 'fail',
            'detail': adapter.get('auth_detail') or f"provider '{provider}' is not authenticated",
            'remediation': remediation,
        })
        unsupported.append('authentication')
        instructions.append(remediation)
    else:
        checks.append({
            'name': 'authentication',
            'status': 'pass' if auth_ok is True else 'warn',
            'detail': adapter.get('auth_detail') or (
                f"provider '{provider}' authenticated" if auth_ok is True
                else f"provider '{provider}' authentication not independently verified without --probe"
            ),
            'remediation': None,
        })

    caps = adapter.get('capabilities') if isinstance(adapter.get('capabilities'), dict) else {}
    stage_set = set(required_stages)
    req_caps = [
        ('noninteractive', 'noninteractive workflow execution'),
        ('structured_output', 'JSON Schema structured output (output_format)'),
    ]
    if stage_set & _WRITE_STAGES:
        req_caps.append(('write_tools', 'file edit/write tools for remaining implementation/simplify/fix/plan stages'))
    if stage_set & _EXEC_STAGES:
        req_caps.append(('shell_exec', 'command/test execution for remaining implementation/simplify/fix stages'))

    missing_caps = []
    for cap_key, cap_desc in req_caps:
        if caps.get(cap_key) is not True:
            missing_caps.append((cap_key, cap_desc))
            unsupported.append(cap_key)
    if missing_caps:
        desc = '; '.join(f'{k} ({d})' for k, d in missing_caps)
        remediation = (
            f"Adapter '{provider}' lacks required capabilities for remaining stages "
            f"({', '.join(sorted(stage_set))}): {desc}. Choose a capable adapter or install full support."
        )
        checks.append({
            'name': 'stage_capabilities',
            'status': 'fail',
            'detail': f'missing required capabilities: {desc}',
            'remediation': remediation,
        })
        instructions.append(remediation)
    else:
        checks.append({
            'name': 'stage_capabilities',
            'status': 'pass',
            'detail': f"adapter '{provider}' satisfies required capabilities for remaining stages ({', '.join(sorted(stage_set))})",
            'remediation': None,
        })


def preflight_route(
    requested,
    required_stages,
    *,
    probe=False,
    env=None,
    run_fn=None,
    which_fn=None,
    adapter_inspector=None,
    probe_fn=None,
):
    """Verify target workflow adapter, catalog, effort, auth, capabilities, and optional synthetic live probe.

    Reports requested, resolved, and observed route values separately and never silently substitutes
    another provider, model, or reasoning effort.
    """
    provider = requested['provider']
    model = requested['model']
    effort = requested.get('effort')
    scope = requested.get('scope', 'remaining')

    inspector = inspect_archon_adapters if adapter_inspector is None else adapter_inspector
    adapter = inspector(provider, model=model, effort=effort, env=env, run_fn=run_fn, which_fn=which_fn)

    checks = []
    unsupported_capabilities = []
    instructions = []

    cli_reachable, cli_path, adapter_ok, installed, chosen_path = _check_adapter_and_path(
        provider, adapter, checks, unsupported_capabilities, instructions
    )
    resolved_model, resolved_effort = _check_model_and_effort(
        provider, model, effort, adapter, adapter_ok, checks, unsupported_capabilities, instructions
    )
    _check_auth_and_capabilities(
        provider, required_stages, adapter, adapter_ok, checks, unsupported_capabilities, instructions
    )

    observed = {
        'probed': False,
        'provider': None,
        'model': None,
        'effort': None,
        'structured_output': None,
        'error': None,
        'note': 'live probe not executed (pass --probe to authorize a synthetic billable request)',
    }
    pre_probe_passed = all(c['status'] != 'fail' for c in checks)
    if probe and pre_probe_passed:
        observed, probe_check, unsup_cap, probe_instr = evaluate_live_probe(
            requested, adapter, env=env, run_fn=run_fn, probe_fn=probe_fn
        )
        checks.append(probe_check)
        if unsup_cap:
            unsupported_capabilities.append(unsup_cap)
        if probe_instr:
            instructions.append(probe_instr)
    else:
        checks.append({
            'name': 'live_probe',
            'status': 'skipped',
            'detail': 'live synthetic probe skipped (not authorized with --probe or earlier preflight checks failed)',
            'remediation': None,
        })

    passed = all(c['status'] != 'fail' for c in checks)
    resolved = {
        'provider': provider if adapter_ok else None,
        'model': resolved_model if adapter_ok else None,
        'effort': resolved_effort if adapter_ok else None,
        'adapter_source': adapter.get('adapter_source') if adapter_ok else None,
    }
    return {
        'passed': passed,
        'cli_reachable': cli_reachable,
        'cli_path': cli_path,
        'workflow_adapter_available': adapter_ok,
        'installed_providers': installed,
        'execution_path': chosen_path,
        'requested': {
            'provider': provider,
            'model': model,
            'effort': effort,
            'scope': scope,
        },
        'resolved': resolved,
        'observed': observed,
        'checks': checks,
        'unsupported_capabilities': unsupported_capabilities,
        'actionable_instructions': instructions,
        '_adapter': adapter,
    }
