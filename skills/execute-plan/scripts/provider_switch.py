"""Human-authorized execution-model/provider switch and safe resume for execute-plan."""
import argparse
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

from acceptance_cli import (
    GIT_OVERRIDES,
    REV_RE,
    absolute,
    archon,
    require,
    resolve_run,
    validate_run_uuid,
)
import implement_context as ic
import linked_run as lr
from plan_acceptance import run_identity, validate_git
import plan_modules as pm
import run_watch as rw
import stage_diagnostics as sd
from stage_jump import jump_actors
import workflow_config as wc


SWITCH_DIR_NAME = lr.SWITCH_DIR_NAME
VALID_SCOPES = ('remaining',)
TOKEN_PREFIX = 'sw1.'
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

_PROVIDER_FAMILY = {
    'agy': 'antigravity',
    'antigravity': 'antigravity',
    'google': 'google',
    'gemini': 'google',
    'openai': 'openai',
    'codex': 'openai',
    'chatgpt': 'openai',
    'claude': 'anthropic',
    'anthropic': 'anthropic',
}

_WRITE_STAGES = frozenset({'plan_review', 'implement', 'fix_code'})
_EXEC_STAGES = frozenset({'implement', 'fix_code'})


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
    require(wc._yaml_safe_scalar(payload['provider'], 'provider') == payload['provider'],
            'malformed provider in switch context token')
    require(wc._yaml_safe_scalar(payload['model'], 'model') == payload['model'],
            'malformed model in switch context token')
    if payload['effort'] is not None:
        require(wc._yaml_safe_scalar(payload['effort'], 'effort') == payload['effort'],
                'malformed effort in switch context token')
    return payload, digest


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
        args.provider = wc._yaml_safe_scalar(args.provider, 'provider')
        args.model = wc._yaml_safe_scalar(args.model, 'model')
        if args.effort is not None:
            args.effort = wc._yaml_safe_scalar(args.effort, 'effort')
        args.scope = _validate_scope(args.scope)
    else:
        jump_actors(args)
        require(isinstance(args.reason, str) and bool(args.reason.strip()), 'nonempty --reason required')
        args.reason = args.reason.strip()
        args.context = args.context.strip()
        token_route, _ = decode_token(args.context)
        if args.provider is not None:
            clean_p = wc._yaml_safe_scalar(args.provider, 'provider')
            require(clean_p == token_route['provider'],
                    f"requested provider {clean_p!r} differs from preview token provider {token_route['provider']!r}; re-run switch-context")
        if args.model is not None:
            clean_m = wc._yaml_safe_scalar(args.model, 'model')
            require(clean_m == token_route['model'],
                    f"requested model {clean_m!r} differs from preview token model {token_route['model']!r}; re-run switch-context")
        if args.effort is not None:
            clean_e = wc._yaml_safe_scalar(args.effort, 'effort')
            require(clean_e == token_route['effort'],
                    f"requested effort {clean_e!r} differs from preview token effort {token_route['effort']!r}; re-run switch-context")
        if args.scope is not None:
            clean_s = _validate_scope(args.scope)
            require(clean_s == token_route['scope'],
                    f"requested scope {clean_s!r} differs from preview token scope {token_route['scope']!r}; re-run switch-context")
        args.provider = token_route['provider']
        args.model = token_route['model']
        args.effort = token_route['effort']
        args.scope = token_route['scope']
    return args


def _extract_ai_configuration_route(run):
    """Extract (provider, model, effort) from Archon run metadata.ai_configuration."""
    metadata = run.get('metadata') if isinstance(run, dict) and isinstance(run.get('metadata'), dict) else {}
    ai_cfg = metadata.get('ai_configuration') if isinstance(metadata.get('ai_configuration'), dict) else {}
    provider = ai_cfg.get('assistant') or ai_cfg.get('default_assistant') or ai_cfg.get('provider')
    model = ai_cfg.get('model')
    effort = ai_cfg.get('effort') or ai_cfg.get('reasoning_effort') or ai_cfg.get('model_reasoning_effort')
    assistants = ai_cfg.get('assistants') if isinstance(ai_cfg.get('assistants'), dict) else {}
    if not provider and len(assistants) == 1:
        provider = next(iter(assistants))
    if provider and isinstance(assistants.get(provider), dict):
        asst = assistants[provider]
        model = model or asst.get('model')
        effort = effort or asst.get('effort') or asst.get('reasoning_effort') or asst.get('model_reasoning_effort')
    return provider, model, effort


def extract_old_route(run, parent_home, artifacts, stored_parent=None):
    """Extract the previous execution route from parent switch artifact, pinned workflow, or Archon metadata."""
    if isinstance(stored_parent, dict) and stored_parent.get('_kind') == 'switch':
        resolved = stored_parent.get('resolved_route')
        if isinstance(resolved, dict) and resolved.get('provider'):
            return {
                'provider': resolved.get('provider'),
                'model': resolved.get('model'),
                'effort': resolved.get('effort'),
                'source': 'parent_switch_record',
            }

    try:
        wf_route = wc.read_pinned_route(parent_home / 'assets')
    except (ValueError, OSError):
        wf_route = {'provider': None, 'model': None, 'effort': None}
    if wf_route.get('provider') or wf_route.get('model'):
        return {
            'provider': wf_route.get('provider'),
            'model': wf_route.get('model'),
            'effort': wf_route.get('effort'),
            'source': 'pinned_workflow',
        }

    provider, model, effort = _extract_ai_configuration_route(run)
    if provider or model:
        return {
            'provider': provider,
            'model': model,
            'effort': effort,
            'source': 'archon_run_metadata',
        }
    return {'provider': None, 'model': None, 'effort': None, 'source': 'unknown'}


def _extract_reset_time(run, texts):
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
    first_node = record.get('first_failed_node') if isinstance(record, dict) else None
    failed_nodes = [
        n for n in (record.get('nodes') or [])
        if isinstance(n, dict) and n.get('state') == 'failed'
    ] if isinstance(record, dict) else []
    node_error = ''
    failure_kind = None
    for node in failed_nodes:
        if first_node and node.get('node_id') == first_node:
            node_error = node.get('error') or ''
            failure_kind = node.get('failure_kind')
            break
    if not node_error:
        for node in failed_nodes:
            if node.get('failure_kind') != 'child_failed' and node.get('error'):
                node_error = node['error']
                failure_kind = failure_kind or node.get('failure_kind')
                break
    if not node_error and isinstance(record, dict) and isinstance(record.get('error'), str):
        node_error = record['error']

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
        recovery = recovery_raw if rw._recovery_applies(first_node, node_error, recovery_raw) else None
        stage_blocker = (
            stage_blocker_blocked
            if rw._stage_blocker_applies(first_node, node_error, stage_blocker_blocked, current_scope=current_scope)
            else None
        )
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
    reset_at = _extract_reset_time(run, texts)

    # 1. Human product decision takes clear precedence when active decision questions exist.
    decisions = []
    if isinstance(rec_report, dict) and isinstance(rec_report.get('decisions'), list):
        decisions = [q for q in rec_report['decisions'] if isinstance(q, str) and q.strip()]
    if not decisions and blocker_cat == 'human_decision_required':
        qs = stage_blocker.get('decision_questions') if isinstance(stage_blocker, dict) else None
        if isinstance(qs, list):
            decisions = [q for q in qs if isinstance(q, str) and q.strip()]

    if decisions:
        return {
            'category': 'human_decision_required',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': 'human product decision required; switching providers will not answer product questions',
            'decisions': decisions,
            'reset_at': None,
            'retry_original_safe': False,
        }

    # 2. Quota exhaustion
    if lr.is_quota_failure(
        node_error,
        attention=attention,
        recovery=recovery,
        stage_blocker=stage_blocker,
    ):
        return {
            'category': 'quota_exhausted',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': (node_error or rec_reason or blocker_reason or 'provider quota exhausted').strip(),
            'decisions': [],
            'reset_at': reset_at,
            'retry_original_safe': False,
        }

    # 3. Adapter unavailable / auth failure
    if ((isinstance(rec_ext, dict) and rec_ext.get('failure_class') in ('auth_failed',))
            or bool(_ADAPTER_UNAVAILABLE_RE.search(combined))):
        return {
            'category': 'adapter_unavailable',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': (node_error or rec_reason or blocker_reason or 'provider adapter or authentication unavailable').strip(),
            'decisions': [],
            'reset_at': None,
            'retry_original_safe': False,
        }

    # 4. Invalid / unstructured response
    if ((isinstance(rec_ext, dict) and rec_ext.get('failure_class') == 'schema_invalid')
            or bool(_INVALID_RESPONSE_RE.search(combined))):
        return {
            'category': 'invalid_response',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': (node_error or rec_reason or blocker_reason or 'invalid or unstructured provider response').strip(),
            'decisions': [],
            'reset_at': None,
            'retry_original_safe': False,
        }

    # 5. Transient disconnect
    if ((isinstance(rec_ext, dict) and rec_ext.get('failure_class') in ('interrupted', 'timeout', 'transport_unavailable'))
            or bool(_TRANSIENT_DISCONNECT_RE.search(combined))):
        return {
            'category': 'transient_disconnect',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': (node_error or rec_reason or blocker_reason or 'transient provider disconnect or timeout').strip(),
            'decisions': [],
            'reset_at': reset_at,
            'retry_original_safe': True,
        }

    if status == 'paused':
        return {
            'category': 'operator_paused',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': 'run is paused by operator',
            'decisions': [],
            'reset_at': reset_at,
            'retry_original_safe': True,
        }
    if status == 'cancelled':
        return {
            'category': 'cancelled',
            'status': status,
            'stuck_node': first_node,
            'failure_kind': failure_kind,
            'reason': 'run was cancelled',
            'decisions': [],
            'reset_at': None,
            'retry_original_safe': False,
        }
    return {
        'category': 'other',
        'status': status,
        'stuck_node': first_node,
        'failure_kind': failure_kind,
        'reason': (node_error or rec_reason or blocker_reason or f'run stopped in state {status}').strip(),
        'decisions': [],
        'reset_at': reset_at,
        'retry_original_safe': False,
    }


def _normalize_model_id(model):
    if not isinstance(model, str) or not model.strip():
        return None
    clean = model.strip().lower()
    if '/' in clean:
        return clean.split('/', 1)[1]
    return clean


def _model_vendor_and_family(provider, model):
    prov_lower = provider.strip().lower() if isinstance(provider, str) and provider.strip() else ''
    model_lower = model.strip().lower() if isinstance(model, str) and model.strip() else ''
    prefix = model_lower.split('/', 1)[0] if '/' in model_lower else ''
    bare_model = _normalize_model_id(model) or ''

    vendor = _PROVIDER_FAMILY.get(prov_lower)
    if vendor is None and prefix:
        vendor = _PROVIDER_FAMILY.get(prefix)
    if vendor is None and prov_lower:
        vendor = prov_lower

    model_family = None
    if 'gemini' in bare_model or 'antigravity' in bare_model:
        model_family = 'gemini'
    elif bare_model.startswith(('gpt', 'o1', 'o3', 'o4', 'codex')) or 'gpt-' in bare_model:
        model_family = 'openai'
    elif 'claude' in bare_model:
        model_family = 'claude'
    elif vendor in ('antigravity', 'google'):
        model_family = 'gemini'
    elif vendor == 'anthropic':
        model_family = 'claude'
    elif vendor == 'openai':
        model_family = 'openai'
    return vendor, model_family, bare_model


def _route_fingerprints(route_dict):
    """Collect (vendors, families, bare_models) across provider, model, and route fields."""
    vendors, families, bare_models = set(), set(), set()
    prov = route_dict.get('provider')
    model = route_dict.get('model')
    route = route_dict.get('route')

    pairs = []
    if prov or model:
        pairs.append((prov, model))
    if isinstance(prov, str) and '/' in prov:
        p_head, p_tail = prov.split('/', 1)
        pairs.append((p_head, p_tail))
    if isinstance(route, str) and route.strip():
        r_clean = route.strip()
        if '/' in r_clean:
            r_head, r_tail = r_clean.split('/', 1)
            pairs.append((r_head, r_clean))
            pairs.append((r_head, r_tail))
            if prov:
                pairs.append((prov, r_clean))
        else:
            pairs.append((r_clean, None))
            pairs.append((prov, r_clean))

    for cand_prov, cand_model in pairs:
        v, f, b = _model_vendor_and_family(cand_prov, cand_model)
        if v:
            vendors.add(v)
        if f:
            families.add(f)
        if b:
            bare_models.add(b)
    return vendors, families, bare_models


def routes_coincide(primary_route, peer_route):
    """Return True if primary execution route and independent review peer are not independent."""
    if not isinstance(primary_route, dict) or not isinstance(peer_route, dict):
        return False
    p_vendors, p_families, p_bare = _route_fingerprints(primary_route)
    q_vendors, q_families, q_bare = _route_fingerprints(peer_route)
    if not (p_vendors or p_families or p_bare) or not (q_vendors or q_families or q_bare):
        return False

    # Exact model match (e.g. google/gemini-4-neon-high vs gemini-4-neon-high).
    if p_bare & q_bare:
        return True
    # Exact adapter/vendor match (e.g. agy vs antigravity, claude vs anthropic, codex vs openai).
    non_generic_p = {v for v in p_vendors if v not in ('pi', 'custom')}
    non_generic_q = {v for v in q_vendors if v not in ('pi', 'custom')}
    if non_generic_p & non_generic_q:
        return True
    # Same underlying model family (e.g. agy/gemini-4-neon-high vs antigravity or google/gemini-*).
    if p_families & q_families:
        return True
    return False


def _read_ce_peer_config():
    """Inspect .compound-engineering/config.yaml (if present) for configured external review peer settings."""
    path = Path('.compound-engineering/config.yaml')
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text(encoding='utf-8')
    except OSError:
        return None

    peer_provider = None
    peer_model = None
    require_independent = False
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        if not line or ':' not in line:
            continue
        key, val = (part.strip() for part in line.split(':', 1))
        val_clean = val.strip('\'"')
        if key in ('review_peer', 'peer_provider', 'external_review_provider', 'cross_model_peer', 'review_agent') and val_clean:
            peer_provider = val_clean
        elif key in ('peer_model', 'external_review_model') and val_clean:
            peer_model = val_clean
        elif key in ('require_independent_peer', 'strict_independent_peer', 'independent_peer_required'):
            require_independent = val_clean.lower() in ('true', 'yes', '1')
    if peer_provider or peer_model or require_independent:
        return {
            'provider': peer_provider,
            'model': peer_model,
            'require_independent_peer': require_independent,
            'source': str(path),
        }
    return None


def assess_peer_eligibility(
    new_route,
    *,
    partial_review=None,
    recovery=None,
    ce_peer=None,
    prior_peer_eligibility=None,
):
    """Reassess independent review peer eligibility under the new execution route."""
    prior_require = False
    peer_provider = None
    peer_model = None
    source = None
    if isinstance(prior_peer_eligibility, dict):
        prior_require = bool(prior_peer_eligibility.get('require_independent_peer'))
        prior_peer = prior_peer_eligibility.get('configured_peer')
        if isinstance(prior_peer, dict) and (prior_peer.get('provider') or prior_peer.get('model')):
            peer_provider = prior_peer.get('provider')
            peer_model = prior_peer.get('model')
            source = prior_peer.get('source') or 'inherited_peer_policy'

    configured = ce_peer if ce_peer is not None else _read_ce_peer_config()
    require_independent = prior_require
    if isinstance(configured, dict):
        if configured.get('require_independent_peer'):
            require_independent = True
        if configured.get('provider') or configured.get('model'):
            peer_provider = configured.get('provider') or peer_provider
            peer_model = configured.get('model') or peer_model
            source = configured.get('source') or source

    if isinstance(partial_review, dict):
        policy = partial_review.get('review_policy')
        if isinstance(policy, dict):
            if 'require_independent_peer' in policy:
                require_independent = bool(policy['require_independent_peer'])
            p_peer = policy.get('configured_peer')
            if isinstance(p_peer, dict) and (p_peer.get('provider') or p_peer.get('model')):
                peer_provider = p_peer.get('provider') or peer_provider
                peer_model = p_peer.get('model') or peer_model
                source = source or 'partial_review_policy'

    if not peer_provider and isinstance(recovery, dict):
        ext = recovery.get('external_review')
        if not isinstance(ext, dict) and isinstance(recovery.get('report'), dict):
            ext = recovery['report'].get('external_review')
        if isinstance(ext, dict) and (ext.get('provider') or ext.get('route')):
            peer_provider = ext.get('provider') or ext.get('route')
            source = source or 'recovery_external_review'

    if not peer_provider and not peer_model:
        return {
            'configured_peer': None,
            'require_independent_peer': require_independent,
            'independent': None,
            'coincides_with_primary': False,
            'status': 'not_configured',
            'reason': 'no external independent review peer detected in CE config or prior review evidence',
            'alternatives_needed': False,
        }

    peer_desc = {'provider': peer_provider, 'model': peer_model, 'source': source}
    coincides = routes_coincide(new_route, peer_desc)
    if not coincides:
        return {
            'configured_peer': peer_desc,
            'require_independent_peer': require_independent,
            'independent': True,
            'coincides_with_primary': False,
            'status': 'independent',
            'reason': (
                f"new primary route ({new_route.get('provider')}/{new_route.get('model')}) remains independent "
                f"from configured peer ({peer_provider or peer_model})"
            ),
            'alternatives_needed': False,
        }

    status = 'blocked_independent_required' if require_independent else 'reassess_required'
    return {
        'configured_peer': peer_desc,
        'require_independent_peer': require_independent,
        'independent': False,
        'coincides_with_primary': True,
        'status': status,
        'reason': (
            f"new primary route ({new_route.get('provider')}/{new_route.get('model')}) coincides with configured "
            f"independent review peer ({peer_provider or peer_model}); CE must select a genuinely independent "
            'alternative peer or record an authorized local_fallback/blocked state — never count same-model '
            'review as independent cross-model coverage'
        ),
        'alternatives_needed': True,
    }


def inspect_archon_adapters(provider, *, model=None, effort=None, env=None, run_fn=None, which_fn=None):
    """Inspect installed Archon workflow adapters and distinguish standalone CLI reachability from adapter availability."""
    provider = wc._yaml_safe_scalar(provider, 'provider')
    if model is not None:
        model = wc._yaml_safe_scalar(model, 'model')
    if effort is not None:
        effort = wc._yaml_safe_scalar(effort, 'effort')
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
            authenticated = False
            auth_detail = 'no AI credentials connected in Archon'
    except (OSError, subprocess.SubprocessError):
        pass

    paths = ['linked_snapshot']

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
        'supported_execution_paths': paths if workflow_adapter_available else [],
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
    tr = run_detail.get('terminal_record')
    if isinstance(tr, dict):
        for node in tr.get('nodes') or []:
            if isinstance(node, dict) and _check_obj(node):
                return True
    return False


def _default_live_probe(requested, adapter, *, env=None, run_fn=None):
    """Run a minimal synthetic one-node Archon workflow probe in an isolated ARCHON_HOME without polluting projects."""
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else dict(env)
    provider = wc._yaml_safe_scalar(requested['provider'], 'provider')
    model = wc._yaml_safe_scalar(requested['model'], 'model')
    effort = requested.get('effort')
    if effort is not None:
        effort = wc._yaml_safe_scalar(effort, 'effort')
        require(wc.valid_effort(effort), f'unsupported reasoning effort: {effort}')
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ws_dir = tmp_path / 'workspace'
            wf_dir = ws_dir / '.archon' / 'workflows'
            wf_dir.mkdir(parents=True)

            # Isolate ARCHON_HOME so --folder never registers an ephemeral project in the user's global Archon DB.
            probe_archon_home = tmp_path / 'archon-home'
            probe_archon_home.mkdir()
            real_archon_home = (
                Path(call_env['ARCHON_HOME'])
                if call_env.get('ARCHON_HOME')
                else Path(call_env.get('HOME') or Path.home()) / '.archon'
            )
            real_cfg = real_archon_home / 'config.yaml'
            try:
                if real_cfg.is_file() and not real_cfg.is_symlink():
                    shutil.copy2(real_cfg, probe_archon_home / 'config.yaml')
            except OSError:
                pass
            probe_env = {**call_env, 'ARCHON_HOME': str(probe_archon_home)}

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
                    probe_run_id = parsed.get('runId') or parsed.get('run_id') or parsed.get('id')
                    obs_p = parsed.get('provider') or parsed.get('assistant')
                    obs_m = parsed.get('model')
                    obs_e = parsed.get('effort') or parsed.get('reasoning_effort')
                if not (isinstance(probe_run_id, str) and _UUID_RE.fullmatch(probe_run_id)):
                    m_tr = _TRANSCRIPT_UUID_RE.search(stderr_text) or _TRANSCRIPT_UUID_RE.search(stdout_text)
                    if m_tr:
                        probe_run_id = m_tr[1]

                run_detail = None
                if isinstance(probe_run_id, str) and _UUID_RE.fullmatch(probe_run_id):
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
                        if isinstance(attn, dict) and attn.get('status') in _TERMINAL_RUN_STATUSES:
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
                    if isinstance(run_detail, dict) and run_detail.get('status') in _TERMINAL_RUN_STATUSES:
                        run_terminal = True

                completed_ok = (
                    (isinstance(run_detail, dict) and run_detail.get('status') == 'completed')
                    or (run_detail is None and isinstance(parsed, dict) and parsed.get('status') == 'completed')
                )
                structured_ok = _extract_probe_structured_ok(run_detail, parsed)
                events = []
                if isinstance(probe_run_id, str) and _UUID_RE.fullmatch(probe_run_id):
                    try:
                        log_proc = call_run(
                            ['archon', 'workflow', 'logs', probe_run_id, '--format', 'jsonl'],
                            capture_output=True, text=True, env=probe_env, timeout=20,
                        )
                        log_text = log_proc.stdout if log_proc.returncode == 0 and isinstance(log_proc.stdout, str) else ''
                        events = _extract_provider_events_from_logs(log_text)
                        if events:
                            obs_p = events[0].get('provider') or obs_p
                            obs_m = events[0].get('model') or obs_m
                            obs_e = events[0].get('effort') if events[0].get('effort') is not None else obs_e
                            if events[0].get('ok') is True and completed_ok:
                                structured_ok = True
                    except (OSError, subprocess.SubprocessError):
                        pass
                probe_ok = bool(obs_p and obs_m and structured_ok and (completed_ok or _extract_probe_structured_ok(run_detail, parsed)))
                err_msg = None
                if not probe_ok:
                    if isinstance(run_detail, dict) and run_detail.get('status') not in (None, 'completed'):
                        err_msg = f"synthetic live probe ended with status={run_detail.get('status')}"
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
                if isinstance(probe_run_id, str) and _UUID_RE.fullmatch(probe_run_id) and not run_terminal:
                    try:
                        call_run(
                            ['archon', 'workflow', 'abandon', probe_run_id],
                            capture_output=True, text=True, env=probe_env, timeout=15,
                        )
                    except (OSError, subprocess.SubprocessError):
                        pass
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


def _evaluate_live_probe(requested, adapter, *, env=None, run_fn=None, probe_fn=None):
    """Run the synthetic live probe and classify observed provider/model/effort and structured output."""
    provider = requested['provider']
    model = requested['model']
    effort = requested.get('effort')
    runner = _default_live_probe if probe_fn is None else probe_fn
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

    cli_reachable = bool(adapter.get('cli_reachable'))
    cli_path = adapter.get('cli_path')
    adapter_ok = bool(adapter.get('workflow_adapter_available'))
    installed = list(adapter.get('installed_providers') or [])

    # 1. Workflow adapter availability (strictly distinguished from standalone CLI reachability)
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
        checks.append({
            'name': 'workflow_adapter',
            'status': 'fail',
            'detail': detail,
            'remediation': remediation,
        })
        unsupported_capabilities.append(f'workflow_adapter:{provider}')
        instructions.append(remediation)

    # 2. Supported Archon execution path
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
        unsupported_capabilities.append('archon_execution_path')
        instructions.append(remediation)

    # 3. Model catalog check (exact match only; never silently substitute)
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
                unsupported_capabilities.append(f'model:{model}')
                instructions.append(remediation)
        else:
            resolved_model = model
            checks.append({
                'name': 'model_catalog',
                'status': 'warn',
                'detail': f"adapter '{provider}' does not expose a static model catalog; passing exact '{model}' without substitution",
                'remediation': None,
            })

    # 4. Reasoning effort support (exact match only; never substitute xhigh or default silently)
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
            unsupported_capabilities.append(f'effort:{effort}')
            instructions.append(remediation)
        elif adapter_ok:
            sup_efforts = adapter.get('supported_efforts')
            if isinstance(sup_efforts, dict):
                allowed_efforts = sup_efforts.get(model)
            else:
                allowed_efforts = sup_efforts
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
                unsupported_capabilities.append(f'effort:{effort}')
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

    # 5. Authentication
    if adapter_ok:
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
            unsupported_capabilities.append('authentication')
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

    # 6. Required capabilities for remaining stages (noninteractive, structured_output, read/write boundaries)
    caps = adapter.get('capabilities') if isinstance(adapter.get('capabilities'), dict) else {}
    stage_set = set(required_stages)
    if adapter_ok:
        req_caps = [('noninteractive', 'noninteractive workflow execution'),
                    ('structured_output', 'JSON Schema structured output (output_format)')]
        if stage_set & _WRITE_STAGES:
            req_caps.append(('write_tools', 'file edit/write tools for remaining implementation/fix/plan stages'))
        if stage_set & _EXEC_STAGES:
            req_caps.append(('shell_exec', 'command/test execution for remaining implementation/fix stages'))

        missing_caps = []
        for cap_key, cap_desc in req_caps:
            if caps.get(cap_key) is not True:
                missing_caps.append((cap_key, cap_desc))
                unsupported_capabilities.append(cap_key)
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

    # 7. Optional minimal synthetic live probe (only with explicit --probe permission)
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
        observed, probe_check, unsup_cap, probe_instr = _evaluate_live_probe(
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


def compute_authoritative_patch_digest(d, base, head):
    """Compute the SHA-256 of the authoritative journal-free binary diff for base..head."""
    d.git('merge-base', '--is-ancestor', base, head)
    raw = subprocess.check_output(
        ['git', '--no-optional-locks', 'diff', '--no-ext-diff', '--no-textconv', '--binary',
         base, head, *d.review_pathspec()]
    )
    return hashlib.sha256(raw).hexdigest(), raw


def evaluate_review_evidence(
    partial,
    *,
    expected_kind,
    expected_scope,
    expected_base,
    expected_head,
    expected_patch_sha256,
    old_route,
    new_route,
):
    """Classify partial reviewer role results into reusable (preserving provenance) vs must-rerun."""
    if not isinstance(partial, dict):
        return {
            'has_partial_evidence': False,
            'patch_sha256': expected_patch_sha256,
            'reusable_roles': [],
            'rerun_roles': [],
            'mixed_model_review': False,
            'reuse_count': 0,
            'rerun_count': 0,
            'total_roster': 0,
            'policy_allows_reuse': None,
        }

    policy = partial.get('review_policy') if isinstance(partial.get('review_policy'), dict) else {}
    policy_allows_reuse = policy.get('reuse_across_route_switch', True) is not False

    top_matches = (
        partial.get('kind') in (None, expected_kind)
        and partial.get('scope') == expected_scope
        and partial.get('base') == expected_base
        and partial.get('head') == expected_head
        and (expected_kind != 'code' or partial.get('patch_sha256') == expected_patch_sha256)
    )

    roles_list = partial.get('roles') if isinstance(partial.get('roles'), list) else []
    by_role = {}
    for entry in roles_list:
        if isinstance(entry, dict) and isinstance(entry.get('role'), str) and entry['role'].strip():
            by_role[entry['role'].strip()] = entry

    roster = partial.get('roster') if isinstance(partial.get('roster'), list) else list(by_role.keys())
    clean_roster = []
    for r in roster:
        if isinstance(r, str) and r.strip() and r.strip() not in clean_roster:
            clean_roster.append(r.strip())
    for r in by_role:
        if r not in clean_roster:
            clean_roster.append(r)

    reusable = []
    rerun = []
    for role_name in clean_roster:
        entry = by_role.get(role_name)
        if entry is None:
            rerun.append({
                'role': role_name,
                'reason': 'not_started',
                'target_route': {
                    'provider': new_route.get('provider'),
                    'model': new_route.get('model'),
                    'effort': new_route.get('effort'),
                },
            })
            continue

        status = entry.get('status')
        orig_route = entry.get('route') if isinstance(entry.get('route'), dict) else dict(old_route)
        binding = entry.get('input_binding') if isinstance(entry.get('input_binding'), dict) else {}
        role_matches = top_matches and (
            not binding
            or (
                binding.get('scope', expected_scope) == expected_scope
                and binding.get('base', expected_base) == expected_base
                and binding.get('head', expected_head) == expected_head
                and (expected_kind != 'code' or binding.get('patch_sha256', expected_patch_sha256) == expected_patch_sha256)
            )
        )

        if status != 'completed':
            reason = f'role_not_completed ({status or "missing"})'
            rerun.append({
                'role': role_name,
                'reason': reason,
                'prior_route': orig_route,
                'target_route': {
                    'provider': new_route.get('provider'),
                    'model': new_route.get('model'),
                    'effort': new_route.get('effort'),
                },
            })
            continue
        if not role_matches:
            rerun.append({
                'role': role_name,
                'reason': 'input_or_patch_mismatch',
                'prior_route': orig_route,
                'target_route': {
                    'provider': new_route.get('provider'),
                    'model': new_route.get('model'),
                    'effort': new_route.get('effort'),
                },
            })
            continue
        if not policy_allows_reuse or entry.get('route_locked') is True:
            rerun.append({
                'role': role_name,
                'reason': 'review_contract_disallows_cross_route_reuse',
                'prior_route': orig_route,
                'target_route': {
                    'provider': new_route.get('provider'),
                    'model': new_route.get('model'),
                    'effort': new_route.get('effort'),
                },
            })
            continue
        if entry.get('is_independent_peer') is True and routes_coincide(new_route, orig_route):
            rerun.append({
                'role': role_name,
                'reason': 'peer_coincides_with_new_primary_route',
                'prior_route': orig_route,
                'target_route': {
                    'provider': new_route.get('provider'),
                    'model': new_route.get('model'),
                    'effort': new_route.get('effort'),
                },
            })
            continue

        reusable.append({
            'role': role_name,
            'status': 'completed',
            'original_route': {
                'provider': orig_route.get('provider'),
                'model': orig_route.get('model'),
                'effort': orig_route.get('effort'),
            },
            'artifact_path': entry.get('artifact_path'),
            'summary': entry.get('summary'),
            'findings': entry.get('findings') if isinstance(entry.get('findings'), list) else None,
        })

    return {
        'has_partial_evidence': True,
        'patch_sha256': expected_patch_sha256,
        'reusable_roles': reusable,
        'rerun_roles': rerun,
        'mixed_model_review': bool(reusable and rerun),
        'reuse_count': len(reusable),
        'rerun_count': len(rerun),
        'total_roster': len(clean_roster),
        'policy_allows_reuse': policy_allows_reuse,
    }


def _count_committed_code_findings_rounds(d, scope_name, base_sha, head_sha):
    """Count completed findings rounds committed for scope_name in base_sha..head_sha (never counting interrupted attempts)."""
    expected_subject = f'code review ({scope_name}): apply findings'
    raw = d.git('rev-list', '--format=%s', f'{base_sha}..{head_sha}')
    count = 0
    for line in raw.splitlines():
        if line == expected_subject:
            count += 1
    return count


def _count_committed_plan_rounds(d, rev, head_sha):
    """Count completed plan findings rounds committed in rev..head_sha."""
    expected_subject = 'plan review (plan): apply findings'
    raw = d.git('rev-list', '--format=%s', f'{rev}..{head_sha}')
    return sum(1 for line in raw.splitlines() if line == expected_subject)


def _preserve_fix_stage_state(
    d,
    observed_git,
    stage_blocker_art,
    stage_resume_art,
    scope_ctx,
    *,
    review_route=None,
    review_peer_eligibility=None,
    review_was_switched=False,
):
    """Validate parent fix-receipt (stripping stale _recovery_token) and record historical review route provenance."""
    preserved_stage_resume = None
    if observed_git['dirty'] and isinstance(stage_blocker_art, dict) and stage_blocker_art.get('status') == 'blocked':
        cp = sd.matching_stage_resume(d, scope_ctx, 'fix_code')
        require(cp is not None,
                'dirty fix stage has an active blocker; inspect with stage-status and run resume-stage before switching provider')
        preserved_stage_resume = cp
    elif isinstance(stage_resume_art, dict):
        cp = sd.matching_stage_resume(d, scope_ctx, 'fix_code')
        if cp is not None:
            preserved_stage_resume = cp
    validated_fix = d._matching_fix_receipt()
    prior_route = validated_fix.get('review_route') if validated_fix.get('pre_switch_review') is True else None
    if prior_route is None and isinstance(review_route, dict) and (review_route.get('provider') or review_route.get('model')):
        prior_route = {
            'provider': review_route.get('provider'),
            'model': review_route.get('model'),
            'effort': review_route.get('effort'),
        }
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
    preserved_fix_receipt = {
        **validated_fix,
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
    # Module code review
    if parent_kind == 'continuation' and stored_parent.get('target_kind') == 'module' and stored_parent.get('scope') == active_scope:
        return stored_parent['new_total_budget'], stored_parent['used_rounds']
    if (parent_kind == 'switch'
            and stored_parent.get('resume_mode') == 'switch_module_review'
            and stored_parent.get('active_scope') == active_scope):
        return stored_parent['current_budget'], stored_parent['used_rounds']
    return wc.read_pinned_limit(parent_home / 'assets', 'review_code'), 0


def inspect_switch(
    d,
    run_id,
    provider,
    model,
    effort,
    scope,
    *,
    probe=False,
    ignore_switch_id=None,
    archon_fn=None,
    adapter_inspector=None,
    probe_fn=None,
    which_fn=None,
    run_fn=None,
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
    expected_branch = d.branch(plan, rev)
    require(d.git('branch', '--show-current') == expected_branch,
            'not on the run branch for this plan and revision')
    d.git('cat-file', '-e', f'{rev}:{plan}')

    plan_art = lr.read_artifact(artifacts, 'plan', required=True)
    require(plan_art == str(plan), 'parent plan artifact disagrees with run inputs')

    head = d.head()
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
    partial_review_art = lr.read_artifact(artifacts, 'partial-review', required=False)
    if partial_review_art is None and isinstance(recovery_art, dict) and isinstance(recovery_art.get('partial_review'), dict):
        partial_review_art = recovery_art['partial_review']
    acceptance_art = lr.read_artifact(artifacts, 'acceptance', required=False)
    acceptance_commit_art = lr.read_artifact(artifacts, 'acceptance-commit', required=False)
    plan_commit_art = lr.read_artifact(artifacts, 'plan-commit', required=False)

    # Observe live git state & digest using parent artifacts context (read-only).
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
        wt_digest = sd.worktree_digest(d, observed_git)
        patch_digest = None
        patch_raw = None
        modules_state = None
        has_modules_state = False
        plan_accepted_by_human = bool(acceptance_art is not None or acceptance_commit_art is not None)
        if not plan_accepted_by_human and isinstance(stored_parent, dict):
            plan_accepted_by_human = bool(stored_parent.get('plan_accepted_by_human'))
        if not plan_accepted_by_human:
            plan_log = plan.with_name(plan.stem + '-review.md')
            if plan_log.is_file() and not plan_log.is_symlink():
                try:
                    if d.ACCEPTED in plan_log.read_text(encoding='utf-8'):
                        plan_accepted_by_human = True
                except OSError:
                    pass

        # Determine exact first unfinished stage, resume_mode, remaining rounds, and dirty-tree safety.
        active_scope = None
        base_sha = None
        remaining_modules = []
        prior_resolved_count = 0
        used_rounds = 0
        current_budget = 0
        remaining_rounds = 0
        preserved_fix_receipt = None
        preserved_stage_resume = None
        reviewed_sha_for_sizing = None

        if partition is None:
            # Either still in plan review OR plan review finished (clean/accepted_by_human) and sizing is next.
            plan_done = False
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

            committed_plan_paths = d.git_paths('diff', '--no-renames', '--name-only', '-z', rev, head)
            extra_committed = sorted(committed_plan_paths - allowed_plan_paths)
            require(
                not extra_committed,
                f'unexpected committed changes outside plan/journal before sizing: {", ".join(extra_committed)}',
            )

            if plan_done:
                require(not observed_git['dirty'],
                        'working tree or index is dirty at sizing stage; clean or inspect before switching provider')
                lr.canonical_plan_matches(plan, reviewed_sha_for_sizing, head, action_label='provider switch')
                resume_mode = 'switch_sizing'
                first_unfinished_stage = 'size_modules'
                active_scope = 'partition'
                base_sha = reviewed_sha_for_sizing
                current_budget = original_limits['plan_review']
                used_rounds = _count_committed_plan_rounds(d, rev, head)
                remaining_rounds = original_limits['code_review']
                required_stages = ['size_modules', 'implement', 'code_review', 'fix_code']
            else:
                require(
                    acceptance_art is None,
                    'parent run has a recorded uncommitted plan acceptance; '
                    'resume the parent run once to commit accepted_by_human before switching provider',
                )
                # Still in review_plan
                uncommitted = set(
                    observed_git['staged_paths'] + observed_git['unstaged_paths'] + observed_git['untracked_paths']
                )
                require(
                    uncommitted <= {str(plan)},
                    'unexpected uncommitted changes outside plan file during plan review; inspect checkout',
                )
                require(
                    not observed_git['dirty'],
                    'uncommitted plan draft changes during plan review; inspect draft or use acceptance-context / accept-plan before switching provider',
                )
                current_budget, carried_used = _active_module_budget(
                    parent_home, parent_kind, stored_parent, original_limits, 'plan', 'plan'
                )
                used_rounds = max(carried_used, _count_committed_plan_rounds(d, rev, head))
                remaining_rounds = current_budget - used_rounds
                require(remaining_rounds >= 1,
                        'plan review round budget is exhausted; use acceptance-context / accept-plan instead of switching provider')
                resume_mode = 'normal'
                first_unfinished_stage = 'review_plan.plan_review'
                active_scope = 'plan'
                base_sha = rev
                required_stages = ['plan_review', 'size_modules', 'implement', 'code_review', 'fix_code']
        else:
            # Partition exists -> validate partition, completed, skipped, modules_state, and preserved commits.
            groups, scopes, resolved, part_base = lr.validate_partition_and_progress(
                d, rev, partition, completed, skipped, head
            )
            lr.canonical_plan_matches(plan, partition['reviewed_sha'], head, action_label='provider switch')
            modules_state, has_modules_state = lr.validate_modules_state(
                artifacts, plan, rev, partition, groups, scopes, completed, skipped, head
            )
            resolved_keys = list(resolved)
            prior_resolved_count = len(resolved_keys)

            if prior_resolved_count == len(scopes):
                # All modules resolved -> final-plan review or fix
                require(len(groups) > 1, 'all modules are already completed; nothing left to switch')
                active_scope = 'final-plan'
                base_sha = part_base
                last_boundary = resolved[scopes[-1]]
                remaining_modules = []
                expected_scope = {
                    'scope': 'final-plan',
                    'base': part_base,
                    'plan': str(plan),
                    'review_plan': str(plan),
                }
                if scope_ctx is not None:
                    if scope_ctx != expected_scope:
                        require(
                            isinstance(scope_ctx, dict)
                            and scope_ctx.get('scope') == scopes[-1]
                            and head == last_boundary,
                            'parent scope artifact disagrees with final-plan scope',
                        )
                        verified = None
                        implemented = None
                        verification = None
                        scope_ctx = expected_scope
                else:
                    scope_ctx = expected_scope
                code_log_blob = lr.trusted_code_log_blob(
                    d, artifacts, plan, 'final-plan', last_boundary, head,
                    stored_parent=stored_parent, scope_base=part_base,
                )
                lr.validate_preserved_commits_and_config(
                    d, plan, rev, part_base, last_boundary, head, expected_code_log_blob=code_log_blob
                )
                require(
                    head == last_boundary or verified == ['final-plan', base_sha, head],
                    'unverified commits beyond last completed module at final-plan review; inspect checkout before switching provider',
                )
                require(
                    not observed_git['protected_paths'],
                    f'protected paths modified in worktree: {", ".join(observed_git["protected_paths"])}',
                )
                clean_art = lr.read_artifact(artifacts, 'clean', required=False)
                require(clean_art != ['final-plan', base_sha, head],
                        'final-plan review already has a clean receipt at HEAD; resume to finish')
                current_budget, carried_used = _active_module_budget(
                    parent_home, parent_kind, stored_parent, original_limits, 'final', 'final-plan'
                )
                committed_rounds = _count_committed_code_findings_rounds(d, 'final-plan', last_boundary, head)
                used_rounds = max(carried_used, committed_rounds)
                remaining_rounds = current_budget - used_rounds
                require(remaining_rounds >= 1,
                        'final review round budget is exhausted; use continue-review-context / continue-review instead')

                fix_ready = (
                    isinstance(fix_receipt_art, dict)
                    and fix_receipt_art.get('scope') == 'final-plan'
                    and fix_receipt_art.get('base') == base_sha
                    and fix_receipt_art.get('sha') == head
                    and isinstance(fix_receipt_art.get('report'), dict)
                )
                if fix_ready:
                    preserved_fix_receipt, preserved_stage_resume = _preserve_fix_stage_state(
                        d, observed_git, stage_blocker_art, stage_resume_art, scope_ctx,
                        review_route=old_route,
                        review_peer_eligibility=prior_peer_eligibility,
                        review_was_switched=parent_was_switched,
                    )
                    resume_mode = 'switch_final'
                    first_unfinished_stage = 'final_review.fix_code'
                    required_stages = ['fix_code', 'code_review']
                else:
                    require(not observed_git['dirty'],
                            'working tree or index is dirty at final code review; inspect checkout before switching provider')
                    patch_digest, patch_raw = compute_authoritative_patch_digest(d, base_sha, head)
                    resume_mode = 'switch_final'
                    first_unfinished_stage = 'final_review.code_review'
                    required_stages = ['code_review', 'fix_code']
            else:
                # Active unfinished module at index `idx`
                idx = prior_resolved_count
                active_scope = scopes[idx]
                previous = scopes[idx - 1] if idx else None
                base_sha = resolved[previous] if idx else part_base
                remaining_modules = scopes[idx + 1:]
                expected_scope = ic.build_module_context(
                    d, partition, idx, base_sha,
                    completed=completed, skipped=skipped,
                    approved_sha=rev, plan_str=str(plan),
                )
                legacy_scope = ic.legacy_module_scope(partition, idx, base_sha, plan_str=str(plan))
                if scope_ctx is not None:
                    if scope_ctx not in (expected_scope, legacy_scope):
                        require(
                            isinstance(scope_ctx, dict)
                            and previous is not None
                            and scope_ctx.get('scope') == previous
                            and head == base_sha,
                            'parent scope artifact disagrees with active module',
                        )
                        verified = None
                        implemented = None
                        verification = None
                    scope_ctx = expected_scope
                else:
                    scope_ctx = expected_scope

                code_log_blob = lr.trusted_code_log_blob(
                    d, artifacts, plan, active_scope, base_sha, head, stored_parent=stored_parent
                )
                lr.validate_preserved_commits_and_config(
                    d, plan, rev, part_base, base_sha, head, expected_code_log_blob=code_log_blob
                )

                clean_art = lr.read_artifact(artifacts, 'clean', required=False)
                require(clean_art != [active_scope, base_sha, head],
                        f'module {active_scope} already has a clean review at HEAD; resume to advance')

                is_verified = (verified == [active_scope, base_sha, head])
                if is_verified:
                    current_budget, carried_used = _active_module_budget(
                        parent_home, parent_kind, stored_parent, original_limits, 'module', active_scope
                    )
                    committed_rounds = _count_committed_code_findings_rounds(d, active_scope, base_sha, head)
                    used_rounds = max(carried_used, committed_rounds)
                    remaining_rounds = current_budget - used_rounds
                    require(remaining_rounds >= 1,
                            f'code review round budget for {active_scope} is exhausted; use continue-review-context / continue-review instead')

                    fix_ready = (
                        isinstance(fix_receipt_art, dict)
                        and fix_receipt_art.get('scope') == active_scope
                        and fix_receipt_art.get('base') == base_sha
                        and fix_receipt_art.get('sha') == head
                        and isinstance(fix_receipt_art.get('report'), dict)
                    )
                    if fix_ready:
                        require(not observed_git['protected_paths'],
                                f'protected paths modified in worktree: {", ".join(observed_git["protected_paths"])}')
                        preserved_fix_receipt, preserved_stage_resume = _preserve_fix_stage_state(
                            d, observed_git, stage_blocker_art, stage_resume_art, scope_ctx,
                            review_route=old_route,
                            review_peer_eligibility=prior_peer_eligibility,
                            review_was_switched=parent_was_switched,
                        )
                        resume_mode = 'switch_module_review'
                        first_unfinished_stage = (
                            'continued_module_review.fix_code'
                            if parent_kind == 'continuation'
                            else 'modules.review_code.fix_code'
                        )
                        required_stages = ['fix_code', 'code_review'] + (['implement'] if remaining_modules else [])
                    else:
                        require(not observed_git['dirty'],
                                'working tree or index is dirty at code review; inspect checkout before switching provider')
                        patch_digest, patch_raw = compute_authoritative_patch_digest(d, base_sha, head)
                        resume_mode = 'switch_module_review'
                        first_unfinished_stage = (
                            'continued_module_review.code_review'
                            if parent_kind == 'continuation'
                            else 'modules.review_code.code_review'
                        )
                        required_stages = ['code_review', 'fix_code'] + (['implement'] if remaining_modules else [])
                else:
                    # Module is in implementation / verification stage (not yet verified).
                    require(not observed_git['protected_paths'],
                            f'protected paths modified in worktree: {", ".join(observed_git["protected_paths"])}')
                    commits_ahead = int(d.git('rev-list', '--count', f'{base_sha}..{head}'))
                    resume_cp = sd.matching_stage_resume(d, scope_ctx, 'implement')
                    if observed_git['dirty'] or commits_ahead > 0:
                        require(resume_cp is not None,
                                'dirty or uncertain implementation checkout; inspect with stage-status and run resume-stage before switching provider')
                        preserved_stage_resume = resume_cp
                    elif isinstance(stage_blocker_art, dict) and stage_blocker_art.get('status') == 'blocked':
                        if resume_cp is not None:
                            preserved_stage_resume = resume_cp
                    current_budget = original_limits['code_review']
                    used_rounds = 0
                    remaining_rounds = current_budget
                    resume_mode = 'switch_module_implement'
                    first_unfinished_stage = 'modules.implement'
                    required_stages = ['implement', 'code_review', 'fix_code']

        # Recompute observed git state and worktree digest with the resolved stage base_sha
        # so seed_switch() computes the exact same digest across every resume mode.
        observed_git = sd.observe_git_state(d, base=base_sha)
        wt_digest = sd.worktree_digest(d, observed_git)
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    requested_route = {
        'provider': provider,
        'model': model,
        'effort': effort,
        'scope': scope,
    }
    preflight = preflight_route(
        requested_route,
        required_stages,
        probe=probe,
        run_fn=run_fn,
        which_fn=which_fn,
        adapter_inspector=adapter_inspector,
        probe_fn=probe_fn,
    )

    recovery_for_peer = (
        None
        if (partition is not None and isinstance(recovery_art, dict) and recovery_art.get('kind') == 'plan')
        else recovery_art
    )
    peer_eligibility = assess_peer_eligibility(
        requested_route,
        partial_review=partial_review_art,
        recovery=recovery_for_peer,
        prior_peer_eligibility=prior_peer_eligibility,
    )

    review_kind = 'plan' if active_scope == 'plan' else 'code'
    evidence_reuse = evaluate_review_evidence(
        partial_review_art,
        expected_kind=review_kind,
        expected_scope=active_scope,
        expected_base=base_sha,
        expected_head=head,
        expected_patch_sha256=patch_digest,
        old_route=old_route,
        new_route=requested_route,
    )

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
        'run_id': run_id,
        'root_run_id': root_run_id,
        'attempt': attempt_binding,
        'workspace': str(cwd),
        'git_dir': str(gitdir),
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'head': head,
        'base': base_sha,
        'patch_sha256': patch_digest,
        'worktree_digest': wt_digest,
        'resume_mode': resume_mode,
        'first_unfinished_stage': first_unfinished_stage,
        'active_scope': active_scope,
        'used_rounds': used_rounds,
        'current_budget': current_budget,
        'remaining_rounds': remaining_rounds,
        'original_limits': original_limits,
        'completed': completed,
        'skipped': skipped,
        'requested_route': requested_route,
        'resolved_route': preflight['resolved'],
        'peer_eligibility': peer_eligibility,
        'evidence_reuse': evidence_reuse,
        'plan_accepted_by_human': plan_accepted_by_human,
    }
    binding_digest = hashlib.sha256(json.dumps(binding, sort_keys=True).encode('utf-8')).hexdigest()
    eligible = preflight['passed']
    token = encode_token(requested_route, binding_digest) if eligible else None

    conditions = [
        f"Switches execution route for scope '{scope}' (all remaining unfinished stages) from "
        f"{old_route.get('provider') or 'unknown'}/{old_route.get('model') or 'unknown'} "
        f"(effort={old_route.get('effort') or 'unspecified'}) to {provider}/{model} "
        f"(effort={effort or 'default'}) without modifying repo config, global Archon defaults, or other projects.",
        f"Resumes at first unfinished stage '{first_unfinished_stage}' (scope: {active_scope}, HEAD: {head[:12]}) "
        'without skipping any module, restarting plan review, or requesting a second plan approval.',
        f'Preserves remaining review budget ({remaining_rounds} remaining of {current_budget} total; '
        f'{used_rounds} committed findings round(s) used; interrupted attempt is not counted as a findings round).',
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
        'eligible': eligible,
        'token': token,
        'run_id': run_id,
        'root_run_id': root_run_id,
        'parent_status': parent_status,
        'parent_stopped_at': parent_stopped_at,
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'head': head,
        'base': base_sha,
        'patch_sha256': patch_digest,
        'worktree_state': {
            'dirty': observed_git['dirty'],
            'staged_paths': observed_git['staged_paths'],
            'unstaged_paths': observed_git['unstaged_paths'],
            'untracked_paths': observed_git['untracked_paths'],
            'worktree_digest': wt_digest,
        },
        'stop_diagnosis': stop_diag,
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
            'resume_mode': resume_mode,
            'first_unfinished_stage': first_unfinished_stage,
            'active_scope': active_scope,
            'required_stages': required_stages,
            'used_rounds': used_rounds,
            'current_budget': current_budget,
            'remaining_rounds': remaining_rounds,
            'original_limits': original_limits,
            'completed_modules': list(completed),
            'skipped_modules': list(skipped),
            'remaining_modules': remaining_modules,
            'plan_accepted_by_human': plan_accepted_by_human,
        },
        'evidence_reuse': evidence_reuse,
        'peer_eligibility': peer_eligibility,
        'conditions': conditions,
        'actionable_instructions': preflight['actionable_instructions'],
    }
    state = {
        'cwd': cwd,
        'gitdir': gitdir,
        'common': common,
        'project_id': project_id,
        'runs_dir': artifacts.parent,
        'parent_artifacts': artifacts,
        'parent_home': parent_home,
        'partition': partition,
        'completed': completed,
        'skipped': skipped,
        'scope_ctx': scope_ctx,
        'verified': verified,
        'implemented': implemented,
        'verification': verification,
        'modules_state': modules_state,
        'has_modules_state': has_modules_state,
        'fix_receipt': preserved_fix_receipt,
        'stage_resume': preserved_stage_resume,
        'partial_review': partial_review_art,
        'patch_raw': patch_raw,
        'prior_resolved_count': prior_resolved_count,
        'reviewed_sha_for_sizing': reviewed_sha_for_sizing,
        'attempt_binding': attempt_binding,
        'adapter': preflight.get('_adapter'),
    }
    return context, state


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
    elif mode == 'switch_module_review':
        extra = {'continued_module_review': resume['remaining_rounds']}
    elif mode == 'switch_final':
        limits['final_review'] = resume['remaining_rounds']
    return limits, extra


def _locate_child_run(switch_dir, switch_id, project_id, *, archon_fn=None, stdout_text='',
                      runs_dir=None, before_runs=None):
    """Locate the child Archon run ID for switch_id from claimed-run.json, launch.json, stdout, artifacts, or Archon runs."""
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
    try:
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
    except (ValueError, OSError, subprocess.SubprocessError):
        pass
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
    """Verify every observed provider event matches the requested route; cancel and fail on misrouting."""
    call_archon = archon if archon_fn is None else archon_fn
    call_run = subprocess.run if run_fn is None else run_fn
    call_env = dict(os.environ, ARCHON_TELEMETRY_DISABLED='1') if env is None else env

    child_run = call_archon('workflow', 'get', child_run_id, '--verbose')
    require(isinstance(child_run, dict) and child_run.get('id') == child_run_id,
            f'unable to verify switched child run {child_run_id}')

    if logs_fn is not None:
        log_text = logs_fn(child_run_id)
    else:
        try:
            proc = call_run(
                ['archon', 'workflow', 'logs', child_run_id, '--format', 'jsonl'],
                capture_output=True, text=True, env=call_env, timeout=20,
            )
            log_text = proc.stdout if proc.returncode == 0 else ''
        except (OSError, subprocess.SubprocessError):
            log_text = ''

    exp_p = expected_route.get('provider')
    exp_m = expected_route.get('model')
    exp_e = expected_route.get('effort')

    def _cancel_and_raise(obs_event, mismatches):
        terminal = _ensure_child_terminal(
            child_run_id,
            child_run.get('status'),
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
                'child_status': child_run.get('status'),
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
            'child_status': child_run.get('status'),
            'first_provider_event': None,
            'observed_route': None,
        }

    # Check ALL provider events so a misrouting on any subsequent node is caught and cancelled.
    for ev in events:
        mismatches = _event_route_mismatches(ev, expected_route)
        if mismatches:
            _cancel_and_raise(ev, mismatches)

    first_event = events[0]
    obs_p = first_event.get('provider')
    obs_m = first_event.get('model')
    obs_e = first_event.get('effort')

    all_ok = all(ev.get('ok', True) is True for ev in events)
    all_match_effort = exp_e is None or all(ev.get('effort') == exp_e for ev in events)
    all_match_route = all(ev.get('provider') == exp_p and ev.get('model') == exp_m for ev in events)
    verified = all_ok and all_match_route and all_match_effort

    if verified:
        status = 'verified'
    elif not all_match_effort:
        status = 'effort_unverified'
    elif not all_ok:
        status = 'provider_event_failed'
    else:
        status = 'pending'

    return {
        'verified': verified,
        'status': status,
        'child_run_id': child_run_id,
        'child_status': child_run.get('status'),
        'first_provider_event': first_event,
        'events_checked': len(events),
        'observed_route': {
            'provider': obs_p,
            'model': obs_m,
            'effort': obs_e,
        },
    }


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
    stored_att = stored_rec.get('attempt_binding') if isinstance(stored_rec.get('attempt_binding'), dict) else {}
    live_att = state.get('attempt_binding') if isinstance(state.get('attempt_binding'), dict) else {}
    return (
        ctx['run_id'] == stored_rec.get('parent_run_id')
        and ctx['root_run_id'] == stored_rec.get('root_run_id')
        and ctx['plan'] == stored_rec.get('plan')
        and ctx['rev'] == stored_rec.get('rev')
        and ctx['branch'] == stored_rec.get('branch')
        and ctx['head'] == stored_rec.get('head')
        and ctx['base'] == stored_rec.get('base')
        and ctx['patch_sha256'] == stored_rec.get('patch_sha256')
        and ctx['worktree_state']['worktree_digest'] == stored_rec.get('worktree_digest')
        and ctx['resume_plan']['resume_mode'] == stored_rec.get('resume_mode')
        and ctx['resume_plan']['first_unfinished_stage'] == stored_rec.get('first_unfinished_stage')
        and ctx['resume_plan']['active_scope'] == stored_rec.get('active_scope')
        and ctx['resume_plan']['remaining_rounds'] == stored_rec.get('remaining_rounds')
        and ctx['resume_plan']['original_limits'] == stored_rec.get('original_limits')
        and ctx['route']['requested'] == stored_rec.get('requested_route')
        and ctx['route']['resolved'] == stored_rec.get('resolved_route')
        and ctx['evidence_reuse'] == stored_rec.get('evidence_reuse')
        and ctx['peer_eligibility'] == stored_rec.get('peer_eligibility')
        and live_att.get('recovery_generation') == stored_att.get('recovery_generation')
        and live_att.get('blocker_attempt') == stored_att.get('blocker_attempt')
    )


def _inspect_and_verify_switch_token(
    d,
    args,
    *,
    ignore_switch_id=None,
    switch_dir=None,
    stored_rec=None,
    archon_fn=None,
    adapter_inspector=None,
    probe_fn=None,
    which_fn=None,
    run_fn=None,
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
        observed, probe_check, unsup_cap, probe_instr = _evaluate_live_probe(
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
                           plan_str=None, rev=None):
    """Remove claim_path and switch_dir when no child run mutated the checkout."""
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


def _finalize_child_verification(
    d,
    *,
    gitdir,
    claim_path,
    switch_dir,
    switch_id,
    parent_run_id,
    child_run_id,
    expected_route,
    old_route,
    expected_head,
    expected_wt_digest,
    base_sha,
    plan_str,
    rev,
    artifacts_dir=None,
    detached=False,
    recovered=False,
    stdout_text='',
    stderr_text='',
    archon_fn=None,
    logs_fn=None,
    run_fn=None,
    env=None,
):
    """Verify child routing; rollback claim ONLY when child is confirmed terminal and checkout unchanged."""
    call_archon = archon if archon_fn is None else archon_fn
    call_run = subprocess.run if run_fn is None else run_fn

    def _try_safe_rollback(child_terminal):
        if child_terminal:
            rolled_back = _rollback_switch_claim(
                d, gitdir, claim_path, switch_dir,
                expected_head=expected_head,
                expected_wt_digest=expected_wt_digest,
                base_sha=base_sha,
                artifacts_dir=artifacts_dir,
                plan_str=plan_str,
                rev=rev,
            )
            if rolled_back:
                return True
        _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, recovered=recovered)
        return False

    try:
        proof = verify_switch_routing(
            child_run_id,
            expected_route,
            old_route,
            archon_fn=call_archon,
            logs_fn=logs_fn,
            run_fn=call_run,
            env=env,
        )
    except _RoutingMismatchError as exc:
        _try_safe_rollback(exc.child_terminal)
        raise
    except ValueError:
        # Lookup timeout or Archon error: child may still be running -> preserve claim/runtime and launch.json.
        _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, recovered=recovered)
        raise

    pending_ok = (
        detached
        and proof.get('status') in ('metadata_only_pending_provider_event', 'unverified_no_provider_event')
        and proof.get('child_status') in ('running', 'pending', 'queued')
    )
    if not proof.get('verified') and not pending_ok:
        child_terminal = _ensure_child_terminal(
            child_run_id,
            proof.get('child_status'),
            archon_fn=call_archon,
            run_fn=call_run,
            env=env,
        )
        _try_safe_rollback(child_terminal)
        detail = _trim_proc_output(stdout_text, stderr_text)
        term_note = '' if child_terminal else '; child could not be confirmed stopped so single-writer claim was retained'
        raise ValueError(
            f"routing verification failed for child run {child_run_id} (status={proof.get('status')}); "
            'cannot report verified provider switch without matching provider execution event'
            + term_note
            + (f' [{detail}]' if detail else '')
        )

    _persist_launch_marker(switch_dir, switch_id, parent_run_id, child_run_id, recovered=recovered)
    _write_json_atomic(switch_dir / 'proof.json', proof)
    return proof


def _trim_proc_output(stdout_text, stderr_text, limit=800):
    parts = []
    if stderr_text and stderr_text.strip():
        parts.append('stderr: ' + stderr_text.strip())
    if stdout_text and stdout_text.strip():
        parts.append('stdout: ' + stdout_text.strip())
    joined = ' | '.join(parts)
    if len(joined) > limit:
        return joined[:limit - 3] + '...'
    return joined


def execute_switch(
    d,
    args,
    *,
    archon_fn=None,
    run_fn=None,
    adapter_inspector=None,
    probe_fn=None,
    which_fn=None,
    logs_fn=None,
):
    """Validate, atomically claim, recover pending claims on retry, launch child run, and verify routing."""
    call_run = subprocess.run if run_fn is None else run_fn
    call_archon = archon if archon_fn is None else archon_fn
    env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}

    # Resolve worktree gitdir safely before acquiring shared lock.
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()

    switch_id = None
    switch_dir = None
    claim_path = None
    ctx = None
    state = None
    recovering_pending = False
    existing_child_id = None
    stored_rec = None
    launch_lock_cm = None

    with lr.child_run_lock(d, gitdir, SWITCH_DIR_NAME) as root:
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
            launch_lock_cm = _try_launch_lock(d, switch_dir / 'launch.lock')
            try:
                launch_lock_cm.__enter__()
            except BlockingIOError:
                raise ValueError(
                    f'provider switch {switch_id} for run {args.run} is already launching in another process'
                ) from None

            try:
                stored_rec = lr.read_json_file(switch_dir / 'record.json', required=True, label='provider switch record')
                existing_child_id = _locate_child_run(
                    switch_dir, switch_id, stored_rec['project_id'], archon_fn=call_archon
                )
                if existing_child_id is None:
                    # No child run exists yet -> recover this exact pending transition.
                    ctx, state = _inspect_and_verify_switch_token(
                        d, args,
                        ignore_switch_id=switch_id,
                        switch_dir=switch_dir,
                        stored_rec=stored_rec,
                        archon_fn=call_archon,
                        adapter_inspector=adapter_inspector,
                        probe_fn=probe_fn,
                        which_fn=which_fn,
                        run_fn=call_run,
                    )
                    recovering_pending = True
            except BaseException:
                launch_lock_cm.__exit__(None, None, None)
                raise
        else:
            # Fresh claim path
            ctx, state = _inspect_and_verify_switch_token(
                d, args,
                archon_fn=call_archon,
                adapter_inspector=adapter_inspector,
                probe_fn=probe_fn,
                which_fn=which_fn,
                run_fn=call_run,
            )

            id_seed = f"{ctx['token']}:{args.reason}:{args.authorized_by}:{args.executed_by}"
            switch_id = hashlib.sha256(id_seed.encode('utf-8')).hexdigest()[:24]
            switch_dir = lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / switch_id)
            require(not switch_dir.exists(), f'provider switch {switch_id} already exists')

            render_limits, extra_nodes = _switch_limits(ctx)
            resolved_route = ctx['route']['resolved']
            with tempfile.TemporaryDirectory(dir=root) as tmp:
                staged_dir = Path(tmp) / 'staged'
                staged_dir.mkdir()
                wc.build_pinned_runtime(
                    d.HOME, d.TEMPLATES, d.WORKFLOWS, staged_dir / 'runtime', render_limits,
                    extra_nodes=extra_nodes,
                    route=resolved_route,
                    rewrite=True,
                    env=env,
                    run_fn=call_run,
                )
                created_at = datetime.now(timezone.utc).isoformat()
                record = {
                    'switch_id': switch_id,
                    'parent_run_id': ctx['run_id'],
                    'root_run_id': ctx['root_run_id'],
                    'parent_status': ctx['parent_status'],
                    'parent_artifacts': str(state['parent_artifacts']),
                    'attempt_binding': state['attempt_binding'],
                    'project_id': state['project_id'],
                    'token': ctx['token'],
                    'created_at': created_at,
                    'authorization': {
                        'reason': args.reason,
                        'authorized_by': args.authorized_by,
                        'executed_by': args.executed_by,
                        'execution': args.execution,
                    },
                    'scope': args.scope,
                    'old_route': ctx['route']['old'],
                    'requested_route': ctx['route']['requested'],
                    'resolved_route': resolved_route,
                    'observed_probe': ctx['route']['observed'],
                    'stop_diagnosis': ctx['stop_diagnosis'],
                    'resume_mode': ctx['resume_plan']['resume_mode'],
                    'first_unfinished_stage': ctx['resume_plan']['first_unfinished_stage'],
                    'active_scope': ctx['resume_plan']['active_scope'],
                    'plan': ctx['plan'],
                    'rev': ctx['rev'],
                    'branch': ctx['branch'],
                    'head': ctx['head'],
                    'base': ctx['base'],
                    'patch_sha256': ctx['patch_sha256'],
                    'worktree_digest': ctx['worktree_state']['worktree_digest'],
                    'used_rounds': ctx['resume_plan']['used_rounds'],
                    'current_budget': ctx['resume_plan']['current_budget'],
                    'remaining_rounds': ctx['resume_plan']['remaining_rounds'],
                    'original_limits': ctx['resume_plan']['original_limits'],
                    'plan_accepted_by_human': ctx['resume_plan']['plan_accepted_by_human'],
                    'reviewed_sha_for_sizing': state['reviewed_sha_for_sizing'],
                    'prior_resolved_count': state['prior_resolved_count'],
                    'partition': state['partition'],
                    'completed': state['completed'],
                    'skipped': state['skipped'],
                    'scope_ctx': state['scope_ctx'],
                    'verified': state['verified'],
                    'implemented': state['implemented'],
                    'verification': state['verification'],
                    'modules_state': state['modules_state'],
                    'has_modules_state': state['has_modules_state'],
                    'fix_receipt': state['fix_receipt'],
                    'stage_resume': state['stage_resume'],
                    'partial_review': state['partial_review'],
                    'evidence_reuse': ctx['evidence_reuse'],
                    'peer_eligibility': ctx['peer_eligibility'],
                }
                (staged_dir / 'record.json').write_text(
                    json.dumps(record, indent=2, ensure_ascii=False),
                    encoding='utf-8',
                )
                if state['patch_raw'] is not None:
                    (staged_dir / 'review.diff').write_bytes(state['patch_raw'])

                claim_dir = lr.no_symlink_components(gitdir, Path(SWITCH_DIR_NAME) / 'by-parent')
                claim_dir.mkdir(parents=True, exist_ok=True)
                claim_path = claim_dir / f"{ctx['run_id']}.json"
                claim_bytes = json.dumps({
                    'switch_id': switch_id,
                    'parent_run_id': ctx['run_id'],
                    'root_run_id': ctx['root_run_id'],
                    'token': ctx['token'],
                    'requested_route': ctx['route']['requested'],
                    'resolved_route': resolved_route,
                    'created_at': created_at,
                }).encode('utf-8')

                staged_dir.rename(switch_dir)
                try:
                    lr.publish_claim(
                        claim_path,
                        claim_bytes,
                        already_claimed_message='run already has a provider switch; inspect that switched run instead',
                    )
                except BaseException:
                    shutil.rmtree(switch_dir, ignore_errors=True)
                    raise

            launch_lock_cm = _try_launch_lock(d, switch_dir / 'launch.lock')
            launch_lock_cm.__enter__()

    # Outside child_run_lock, with per-switch launch.lock held.
    detached = bool(getattr(args, 'detach', False))
    if existing_child_id is not None:
        try:
            proof = _finalize_child_verification(
                d,
                gitdir=gitdir,
                claim_path=claim_path,
                switch_dir=switch_dir,
                switch_id=switch_id,
                parent_run_id=args.run,
                child_run_id=existing_child_id,
                expected_route=stored_rec['resolved_route'],
                old_route=stored_rec['old_route'],
                expected_head=stored_rec['head'],
                expected_wt_digest=stored_rec['worktree_digest'],
                base_sha=stored_rec['base'],
                plan_str=stored_rec['plan'],
                rev=stored_rec['rev'],
                artifacts_dir=stored_rec.get('parent_artifacts'),
                detached=detached,
                recovered=True,
                archon_fn=call_archon,
                logs_fn=logs_fn,
                run_fn=call_run,
                env=env,
            )
            return {
                'switch_id': switch_id,
                'parent_run_id': args.run,
                'child_run_id': existing_child_id,
                'status': 'verified' if proof.get('verified') else 'pending_routing_verification',
                'recovered_existing_child': True,
                'route': {
                    'old': stored_rec['old_route'],
                    'requested': stored_rec['requested_route'],
                    'resolved': stored_rec['resolved_route'],
                    'observed': proof.get('observed_route'),
                },
                'proof': proof,
                'watcher_reattach': f'watch-run --run {existing_child_id}',
            }
        finally:
            if launch_lock_cm is not None:
                launch_lock_cm.__exit__(None, None, None)

    runtime = switch_dir / 'runtime'
    runs_dir = state['runs_dir']
    before_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
    try:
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
        ]
        if detached:
            run_cmd.extend(['--detach', '--json'])

        run_kwargs = {'check': False, 'env': env, 'capture_output': True, 'text': True}
        if detached:
            run_kwargs['timeout'] = 60
        try:
            proc = call_run(run_cmd, **run_kwargs)
        except (OSError, subprocess.SubprocessError) as exc:
            claimed = (switch_dir / 'claimed-run.json').exists()
            after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
            located_id = None
            if isinstance(exc, subprocess.SubprocessError):
                located_id = _locate_child_run(
                    switch_dir, switch_id, state['project_id'],
                    archon_fn=call_archon, runs_dir=runs_dir, before_runs=before_runs,
                )
            if located_id is not None:
                _persist_launch_marker(
                    switch_dir, switch_id, ctx['run_id'], located_id, recovered=recovering_pending
                )
            elif not claimed and after_runs <= before_runs:
                _rollback_switch_claim(d, gitdir, claim_path, switch_dir)
            raise

        stdout_text = proc.stdout if isinstance(getattr(proc, 'stdout', None), str) else ''
        stderr_text = proc.stderr if isinstance(getattr(proc, 'stderr', None), str) else ''
        returncode = getattr(proc, 'returncode', 0)

        child_run_id = _locate_child_run(
            switch_dir, switch_id, state['project_id'],
            archon_fn=call_archon, stdout_text=stdout_text,
            runs_dir=runs_dir, before_runs=before_runs,
        )

        if child_run_id is None:
            claimed = (switch_dir / 'claimed-run.json').exists()
            after_runs = {p.name for p in runs_dir.iterdir()} if runs_dir.is_dir() else set()
            if not claimed and after_runs <= before_runs:
                _rollback_switch_claim(d, gitdir, claim_path, switch_dir)
            detail = _trim_proc_output(stdout_text, stderr_text)
            raise ValueError(
                f'provider switch launch failed to start or locate a child Archon run (exit {returncode})'
                + (f': {detail}' if detail else '')
            )

        proof = _finalize_child_verification(
            d,
            gitdir=gitdir,
            claim_path=claim_path,
            switch_dir=switch_dir,
            switch_id=switch_id,
            parent_run_id=ctx['run_id'],
            child_run_id=child_run_id,
            expected_route=ctx['route']['resolved'],
            old_route=ctx['route']['old'],
            expected_head=ctx['head'],
            expected_wt_digest=ctx['worktree_state']['worktree_digest'],
            base_sha=ctx['base'],
            plan_str=ctx['plan'],
            rev=ctx['rev'],
            artifacts_dir=state['parent_artifacts'],
            detached=detached,
            recovered=recovering_pending,
            stdout_text=stdout_text,
            stderr_text=stderr_text,
            archon_fn=call_archon,
            logs_fn=logs_fn,
            run_fn=call_run,
            env=env,
        )
        print(f'Child run: {child_run_id}', flush=True)
        print(f'Watcher re-attach: watch-run --run {child_run_id}', flush=True)

        if returncode != 0:
            detail = _trim_proc_output(stdout_text, stderr_text)
            raise ValueError(
                f'switched child run {child_run_id} exited with code {returncode} '
                f'(routing proof: {proof.get("status")})'
                + (f'; {detail}' if detail else '')
            )

        return {
            'switch_id': switch_id,
            'parent_run_id': ctx['run_id'],
            'child_run_id': child_run_id,
            'status': 'verified' if proof.get('verified') else 'pending_routing_verification',
            'recovered_pending_claim': recovering_pending,
            'route': {
                'old': ctx['route']['old'],
                'requested': ctx['route']['requested'],
                'resolved': ctx['route']['resolved'],
                'observed': proof.get('observed_route') if isinstance(proof, dict) else None,
            },
            'resume_plan': ctx['resume_plan'],
            'evidence_reuse': ctx['evidence_reuse'],
            'peer_eligibility': ctx['peer_eligibility'],
            'proof': proof,
            'watcher_reattach': f'watch-run --run {child_run_id}',
        }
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
            and record.get('branch') == d.branch(plan, rev),
            'provider switch record does not match the approved plan or branch')
    require(d.git('branch', '--show-current') == record['branch'], 'not on the expected switch branch')
    require(d.head() == record['head'], 'switch HEAD no longer matches the authorized commit')
    lr.require_config_unchanged(d, rev, record['head'])

    if record.get('partition') is not None:
        lr.canonical_plan_matches(plan, record['partition']['reviewed_sha'], record['head'], action_label='provider switch')
    elif record.get('resume_mode') == 'switch_sizing' and record.get('reviewed_sha_for_sizing'):
        lr.canonical_plan_matches(plan, record['reviewed_sha_for_sizing'], record['head'], action_label='provider switch')

    d.store('plan', str(plan))
    identity = run_identity(d)
    d.store('run', identity)

    # Only retries of this exact Archon child run's intake may reuse the private switch authorization.
    d.claim_run_authorization(switch_dir / 'claimed-run.json',
                              'provider switch authorization belongs to a different run')

    # Verify worktree digest still matches authorization on first seed (never silently discard or accept drift).
    if not d.file_for('switch').exists():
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
        if record.get('scope_ctx') is not None:
            d.store('scope', record['scope_ctx'])
        if record.get('verified') is not None:
            d.store('verified', record['verified'])
        if record.get('implemented') is not None:
            d.store('implemented', record['implemented'])
        if record.get('verification') is not None:
            d.store('verification', record['verification'])
        if record.get('fix_receipt') is not None:
            fix_rec = record['fix_receipt']
            if isinstance(fix_rec, dict) and isinstance(fix_rec.get('report'), dict):
                fix_rec = {
                    **fix_rec,
                    'report': d.canonical_report(fix_rec['report']),
                }
                if fix_rec.get('pre_switch_review') is True:
                    fix_rec['pre_switch_switch_id'] = switch_id
            d.store('fix-receipt', fix_rec)
        if record.get('stage_resume') is not None:
            d.store('stage-resume', record['stage_resume'])

        # Preserve authoritative journal-free patch and evidence reuse manifest for code review.
        if record.get('patch_sha256') is not None and record.get('base') is not None:
            digest = d.review_patch(record['base'], record['head'], write=True)
            require(digest == record['patch_sha256'],
                    'authoritative review patch changed after provider switch authorization')

        if record.get('partial_review') is not None or (record.get('evidence_reuse') or {}).get('has_partial_evidence'):
            d.store('switch-evidence', {
                'switch_id': switch_id,
                'parent_run_id': record['parent_run_id'],
                'patch_sha256': record.get('patch_sha256'),
                'old_route': record['old_route'],
                'resolved_route': record['resolved_route'],
                'evidence_reuse': record['evidence_reuse'],
                'peer_eligibility': record['peer_eligibility'],
                'partial_review': record.get('partial_review'),
            })

        # Never carry stale old-route replacement tokens or clean markers from parent.
        d.store('switch', {
            'switch_id': record['switch_id'],
            'parent_run_id': record['parent_run_id'],
            'root_run_id': record['root_run_id'],
            'created_at': record['created_at'],
            'authorization': record['authorization'],
            'scope': record['scope'],
            'old_route': record['old_route'],
            'requested_route': record['requested_route'],
            'resolved_route': record['resolved_route'],
            'stop_diagnosis': record['stop_diagnosis'],
            'resume_mode': record['resume_mode'],
            'first_unfinished_stage': record['first_unfinished_stage'],
            'active_scope': record['active_scope'],
            'head': record['head'],
            'base': record['base'],
            'patch_sha256': record['patch_sha256'],
            'used_rounds': record['used_rounds'],
            'current_budget': record['current_budget'],
            'remaining_rounds': record['remaining_rounds'],
            'original_limits': record['original_limits'],
            'has_modules_state': record['has_modules_state'],
            'plan_accepted_by_human': record['plan_accepted_by_human'],
            'reviewed_sha_for_sizing': record['reviewed_sha_for_sizing'],
            'prior_resolved_count': record['prior_resolved_count'],
            'evidence_reuse': record['evidence_reuse'],
            'peer_eligibility': record['peer_eligibility'],
        })
    return str(plan)


def stage_switch_note(d, stage_name):
    """Build a concise, credential-safe prompt note for stages executing under a provider switch."""
    if not d.file_for('switch').exists():
        return ''
    sw = d.load('switch')
    resolved = sw.get('resolved_route') or {}
    old = sw.get('old_route') or {}
    route_label = f"{resolved.get('provider')}/{resolved.get('model')}"
    if resolved.get('effort'):
        route_label += f" (effort={resolved['effort']})"
    old_label = f"{old.get('provider') or 'unknown'}/{old.get('model') or 'unknown'}"

    parts = [
        f'\nProvider switch active (switch_id={sw["switch_id"]}, route={route_label}, prior={old_label}). '
        'Do not silently switch models or change the stage method.'
    ]
    if stage_name in ('code_review', 'plan_review'):
        ev = sw.get('evidence_reuse') or {}
        scope_matches = (
            (stage_name == 'plan_review' and sw.get('active_scope') == 'plan')
            or (
                stage_name == 'code_review'
                and d.file_for('scope').exists()
                and d.load('scope').get('scope') == sw.get('active_scope')
            )
        )
        if (
            d.file_for('switch-evidence').exists()
            and ev.get('has_partial_evidence')
            and bool(ev.get('reusable_roles'))
            and scope_matches
            and d.head() == sw.get('head')
        ):
            reusable_names = [r['role'] for r in (ev.get('reusable_roles') or [])]
            rerun_names = [r['role'] for r in (ev.get('rerun_roles') or [])]
            parts.append(
                f'Partial review evidence is preserved in $ARTIFACTS_DIR/execute-plan-switch-evidence.json: '
                f'reuse {len(reusable_names)} completed role(s) under their original model provenance '
                f'({", ".join(reusable_names) or "none"}) and run only the {len(rerun_names)} remaining/rerun role(s) '
                f'({", ".join(rerun_names) or "none"}) on {route_label}. '
                'Identify each role route in mixed-model provenance.'
            )
        peer = sw.get('peer_eligibility') or {}
        if peer.get('coincides_with_primary'):
            parts.append(
                'Peer independence alert: the new primary execution route coincides with the previously configured '
                'external review peer. Never count a second invocation of the same model/provider as independent '
                'cross-model coverage; select a genuinely independent peer, or record an authorized local_fallback '
                '(or stop/fail if independent coverage is mandatory).'
            )
    return ' '.join(parts)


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
