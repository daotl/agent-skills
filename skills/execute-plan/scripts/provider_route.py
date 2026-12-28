"""Lightweight execution-route extraction, peer-independence checks, and provenance formatting."""
import os
from pathlib import Path
import re
import subprocess
import stat

import plan_modules as pm
import workflow_config as wc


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

_VENDOR_TOKEN_RE = re.compile(r'[-_./:\s]+')
_VENDOR_SUBSTRING_MAP = (
    ('antigravity', 'antigravity'),
    ('gemini', 'google'),
    ('google', 'google'),
    ('openai', 'openai'),
    ('codex', 'openai'),
    ('chatgpt', 'openai'),
    ('anthropic', 'anthropic'),
    ('claude', 'anthropic'),
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def extract_ai_configuration_route(run):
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

    provider, model, effort = extract_ai_configuration_route(run)
    if provider or model:
        return {
            'provider': provider,
            'model': model,
            'effort': effort,
            'source': 'archon_run_metadata',
        }
    return {'provider': None, 'model': None, 'effort': None, 'source': 'unknown'}


def _split_route_segments(value):
    if not isinstance(value, str) or not value.strip():
        return []
    return [seg.strip().lower() for seg in value.strip().split('/') if seg.strip() and any(ch.isalnum() for ch in seg)]


def _valid_route_id(value):
    return value if _split_route_segments(value) else None


def _normalize_model_id(model):
    segs = _split_route_segments(model)
    return segs[-1] if segs else None


def _infer_vendor(name):
    if not name:
        return None
    exact = _PROVIDER_FAMILY.get(name)
    if exact is not None:
        return exact
    for token in _VENDOR_TOKEN_RE.split(name):
        if token in _PROVIDER_FAMILY:
            return _PROVIDER_FAMILY[token]
    for needle, mapped in _VENDOR_SUBSTRING_MAP:
        if needle in name:
            return mapped
    return None


def _is_generic_router_name(name):
    if not isinstance(name, str) or not name.strip():
        return False
    clean = name.strip().lower()
    if clean in _GENERIC_ROUTERS:
        return True
    if _infer_vendor(clean) is not None:
        return False
    return any(tok in _GENERIC_ROUTERS for tok in _VENDOR_TOKEN_RE.split(clean) if tok)


def _model_vendor_and_family(provider, model):
    prov_segs = _split_route_segments(provider)
    model_segs = _split_route_segments(model)
    prov_lower = prov_segs[0] if prov_segs else ''
    bare_model = model_segs[-1] if model_segs else ''

    vendor = None
    for seg in prov_segs:
        vendor = _infer_vendor(seg)
        if vendor is not None:
            break
    if vendor is None:
        for seg in model_segs[:-1]:
            vendor = _infer_vendor(seg)
            if vendor is not None:
                break
    if vendor is None and bare_model:
        vendor = _infer_vendor(bare_model)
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
    """Collect (vendors, families, bare_models) across provider, model, and multi-segment route fields."""
    vendors, families, bare_models = set(), set(), set()
    prov = route_dict.get('provider')
    model = route_dict.get('model')
    route = route_dict.get('route')

    pairs = []
    if prov or model:
        pairs.append((prov, model))
    p_segs = _split_route_segments(prov)
    if len(p_segs) > 1:
        for seg in p_segs[:-1]:
            pairs.append((seg, p_segs[-1]))
    m_segs = _split_route_segments(model)
    if len(m_segs) > 1:
        for seg in m_segs[:-1]:
            pairs.append((seg, m_segs[-1]))
    r_segs = _split_route_segments(route)
    if len(r_segs) > 1:
        r_clean = route.strip()
        pairs.append((r_segs[0], r_clean))
        for seg in r_segs[:-1]:
            pairs.append((seg, r_segs[-1]))
        if prov:
            pairs.append((prov, r_clean))
    elif len(r_segs) == 1:
        r_clean = route.strip()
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


_GENERIC_ROUTERS = frozenset({'pi', 'custom'})


def is_underspecified_generic_router(route_dict):
    """Return True if a peer/route names only an opaque multi-model router (pi/custom) without vendor or model."""
    if not isinstance(route_dict, dict):
        return False
    vendors, families, bare = _route_fingerprints(route_dict)
    if not (vendors or families or bare):
        return False
    return (
        (bool(vendors) or bool(bare))
        and all(_is_generic_router_name(v) for v in vendors)
        and not families
        and (not bare or all(_is_generic_router_name(b) for b in bare))
    )


def routes_coincide(primary_route, peer_route):
    """Return True if primary execution route and independent review peer are not independent."""
    if not isinstance(primary_route, dict) or not isinstance(peer_route, dict):
        return False
    p_vendors, p_families, p_bare = _route_fingerprints(primary_route)
    q_vendors, q_families, q_bare = _route_fingerprints(peer_route)
    if not (p_vendors or p_families or p_bare) or not (q_vendors or q_families or q_bare):
        return False
    if is_underspecified_generic_router(peer_route):
        return True

    if p_bare & q_bare:
        return True
    non_generic_p = {v for v in p_vendors if not _is_generic_router_name(v)}
    non_generic_q = {v for v in q_vendors if not _is_generic_router_name(v)}
    if non_generic_p & non_generic_q:
        return True
    if p_families & q_families:
        return True
    return False


def _read_ce_peer_config(*, strict=False):
    """Inspect .compound-engineering/config.yaml (if present) for configured external review peer settings."""
    path = Path('.compound-engineering/config.yaml')
    try:
        _require(stat.S_ISDIR(path.parent.lstat().st_mode) and stat.S_ISREG(path.lstat().st_mode),
                 'unsafe peer policy path')
        text = path.read_text(encoding='utf-8-sig')
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        if strict:
            raise ValueError(f'cannot inspect peer policy: {exc}') from exc
        return None

    peer_provider = None
    peer_model = None
    require_independent = False
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        # Authorization supports simple block mappings only. Never ignore an
        # unparsed key (flow mappings, escapes, aliases or explicit YAML keys).
        if strict and line:
            _require(re.fullmatch(
                r'''(?:[\w.-]+|'[\w.-]+'|"[\w.-]+")\s*:(?:\s*(?:[^\s'"\{\}\[\]\\][^'"\{\}\[\]\\]*|'[^'\{\}\[\]\\]*'|"[^"\{\}\[\]\\]*"))?''',
                line), 'unsupported peer policy YAML; use simple block mappings')
        if not line or ':' not in line:
            continue
        key, val = (part.strip() for part in line.split(':', 1))
        if strict and val and not (val[0] in ("'", '"') and val[-1] == val[0]):
            _require(not re.search(r':(?:\s|$)', val),
                     'unsupported peer policy YAML; use simple block mappings')
        key = key.strip("'\"")
        val_clean = val.strip('\'"')
        if key in ('review_peer', 'peer_provider', 'external_review_provider', 'cross_model_peer', 'review_agent') and val_clean:
            peer_provider = val_clean
        elif key in ('peer_model', 'external_review_model') and val_clean:
            peer_model = val_clean
        elif key in ('require_independent_peer', 'strict_independent_peer', 'independent_peer_required'):
            require_independent = require_independent or val_clean.lower() not in ('false', 'no', '0', 'off')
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
        if isinstance(prior_peer, dict):
            p_prov = _valid_route_id(prior_peer.get('provider'))
            p_mod = _valid_route_id(prior_peer.get('model'))
            if p_prov or p_mod:
                peer_provider = p_prov
                peer_model = p_mod
                source = prior_peer.get('source') or 'inherited_peer_policy'

    configured = ce_peer if ce_peer is not None else _read_ce_peer_config()
    require_independent = prior_require
    if isinstance(configured, dict):
        if configured.get('require_independent_peer'):
            require_independent = True
        c_prov = _valid_route_id(configured.get('provider'))
        c_mod = _valid_route_id(configured.get('model'))
        if c_prov or c_mod:
            peer_provider = c_prov or peer_provider
            peer_model = c_mod or peer_model
            source = configured.get('source') or source

    # Lower-trust partial_review may only strengthen require_independent_peer and may not overwrite
    # a peer already established by protected .compound-engineering/config.yaml or prior_peer_eligibility.
    if isinstance(partial_review, dict):
        policy = partial_review.get('review_policy')
        if isinstance(policy, dict):
            if policy.get('require_independent_peer'):
                require_independent = True
            if not peer_provider and not peer_model:
                p_peer = policy.get('configured_peer')
                if isinstance(p_peer, dict):
                    p_prov = _valid_route_id(p_peer.get('provider'))
                    p_mod = _valid_route_id(p_peer.get('model'))
                    if p_prov or p_mod:
                        peer_provider = p_prov
                        peer_model = p_mod
                        source = source or 'partial_review_policy'

    if not peer_provider and not peer_model and isinstance(recovery, dict):
        ext = recovery.get('external_review')
        if not isinstance(ext, dict) and isinstance(recovery.get('report'), dict):
            ext = recovery['report'].get('external_review')
        if isinstance(ext, dict):
            ext_prov = _valid_route_id(ext.get('provider'))
            ext_route = _valid_route_id(ext.get('route'))
            if ext_prov or ext_route:
                peer_provider = ext_prov or ext_route
                peer_model = ext_route if ext_prov and ext_route and ext_route != ext_prov else None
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

    status, opaque_router, guidance = _coinciding_peer_guidance(require_independent, peer_desc)
    lead = (
        f"configured external review peer ({peer_provider or peer_model}) is an opaque generic router "
        '(pi/custom without underlying vendor/model)'
        if opaque_router
        else f"new primary route ({new_route.get('provider')}/{new_route.get('model')}) coincides with configured "
        f"independent review peer ({peer_provider or peer_model})"
    )
    reason = f'{lead}; {guidance}'
    return {
        'configured_peer': peer_desc,
        'require_independent_peer': require_independent,
        'independent': False,
        'coincides_with_primary': True,
        'status': status,
        'reason': reason,
        'alternatives_needed': True,
    }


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

    valid_code_patch = isinstance(expected_patch_sha256, str) and bool(expected_patch_sha256)
    top_matches = (
        partial.get('kind') in (None, expected_kind)
        and partial.get('scope') == expected_scope
        and partial.get('base') == expected_base
        and partial.get('head') == expected_head
        and (expected_kind != 'code' or (valid_code_patch and partial.get('patch_sha256') == expected_patch_sha256))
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

    target_route = {
        'provider': new_route.get('provider'),
        'model': new_route.get('model'),
        'effort': new_route.get('effort'),
    }
    reusable = []
    rerun = []
    for role_name in clean_roster:
        entry = by_role.get(role_name)
        if entry is None:
            rerun.append({'role': role_name, 'reason': 'not_started', 'target_route': dict(target_route)})
            continue

        status = entry.get('status')
        is_peer = entry.get('is_independent_peer') is True
        raw_route = entry.get('route')
        orig_route = raw_route if isinstance(raw_route, dict) else (None if is_peer else dict(old_route))
        binding = entry.get('input_binding') if isinstance(entry.get('input_binding'), dict) else {}
        role_matches = top_matches and (
            not binding
            or (
                binding.get('scope', expected_scope) == expected_scope
                and binding.get('base', expected_base) == expected_base
                and binding.get('head', expected_head) == expected_head
                and (
                    expected_kind != 'code'
                    or (valid_code_patch and binding.get('patch_sha256', expected_patch_sha256) == expected_patch_sha256)
                )
            )
        )

        if status != 'completed':
            rerun.append({
                'role': role_name,
                'reason': f'role_not_completed ({status or "missing"})',
                'prior_route': orig_route,
                'target_route': dict(target_route),
            })
            continue
        if not role_matches:
            rerun.append({
                'role': role_name,
                'reason': 'input_or_patch_mismatch',
                'prior_route': orig_route,
                'target_route': dict(target_route),
            })
            continue
        if not policy_allows_reuse or entry.get('route_locked') is True:
            rerun.append({
                'role': role_name,
                'reason': 'review_contract_disallows_cross_route_reuse',
                'prior_route': orig_route,
                'target_route': dict(target_route),
            })
            continue
        if is_peer:
            if (
                not isinstance(raw_route, dict)
                or not any(_route_fingerprints(raw_route))
                or is_underspecified_generic_router(raw_route)
            ):
                rerun.append({
                    'role': role_name,
                    'reason': 'peer_route_unverifiable',
                    'prior_route': orig_route,
                    'target_route': dict(target_route),
                })
                continue
            if routes_coincide(new_route, raw_route):
                rerun.append({
                    'role': role_name,
                    'reason': 'peer_coincides_with_new_primary_route',
                    'prior_route': orig_route,
                    'target_route': dict(target_route),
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


def validate_role_routes(role_routes):
    """Validate optional role_routes provenance list in a review receipt (rejecting CWE-93 control chars)."""
    if role_routes is None:
        return None
    _require(isinstance(role_routes, list), 'role_routes must be a list of role provenance objects')
    normalized = []
    for entry in role_routes:
        _require(isinstance(entry, dict), 'each role_routes entry must be a JSON object')
        extra = set(entry) - {'role', 'provider', 'model', 'effort', 'reused'}
        _require(not extra, f'unexpected role_routes fields: {", ".join(sorted(extra))}')
        role = entry.get('role')
        _require(isinstance(role, str) and bool(role.strip()), 'role_routes entry requires non-empty role')
        _require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in role),
                 'role_routes.role cannot contain control characters or newlines')
        for k in ('provider', 'model', 'effort'):
            val = entry.get(k)
            if val is not None:
                _require(isinstance(val, str) and bool(val.strip()), f'role_routes.{k} must be a non-empty string')
                _require(not any(ord(ch) < 32 or ord(ch) == 127 for ch in val),
                         f'role_routes.{k} cannot contain control characters or newlines')
        if 'reused' in entry and entry['reused'] is not None:
            _require(type(entry['reused']) is bool, 'role_routes.reused must be a boolean')
        normalized.append({
            'role': pm.collapse(role),
            'provider': pm.collapse(entry['provider']) if entry.get('provider') else None,
            'model': pm.collapse(entry['model']) if entry.get('model') else None,
            'effort': pm.collapse(entry['effort']) if entry.get('effort') else None,
            'reused': entry.get('reused'),
        })
    return normalized


def format_role_routes(report):
    """Render mixed-model role provenance for the review journal."""
    entries = report.get('role_routes') if isinstance(report, dict) else None
    if not isinstance(entries, list) or not entries:
        return None
    parts = []
    for e in entries:
        if not isinstance(e, dict) or not e.get('role'):
            continue
        prov = pm.collapse(e['provider']) if isinstance(e.get('provider'), str) and e['provider'].strip() else 'unknown'
        model = pm.collapse(e['model']) if isinstance(e.get('model'), str) and e['model'].strip() else 'unknown'
        route = f'{prov}/{model}'
        if isinstance(e.get('effort'), str) and e['effort'].strip():
            route += f"@{pm.collapse(e['effort'])}"
        if e.get('reused') is True:
            route += ' [reused]'
        parts.append(f"{pm.collapse(e['role'])}={route}")
    return f"Role routes: {'; '.join(parts)}" if parts else None


def _primary_execution_route(d):
    from acceptance_cli import archon
    route = wc.read_pinned_route(d.WORKFLOWS)
    if route.get('provider') and not is_underspecified_generic_router(route):
        return route
    if not (os.environ.get('ARTIFACTS_DIR') and d.file_for('run').exists()):
        return route
    identity = d.load('run')
    try:
        run = archon('workflow', 'get', identity['run_id'], '--verbose')
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f'cannot verify the review execution route: {exc}') from None
    _require(run.get('id') == identity['run_id'] and run.get('workflow_name') == 'execute-plan'
             and Path(run.get('working_path', '')).resolve() == Path(identity['workspace']),
             'cannot verify the review execution route')
    provider, model, effort = extract_ai_configuration_route(run)
    return {k: route.get(k) or value for k, value in (('provider', provider), ('model', model), ('effort', effort))}


_adopted_execution_route = _primary_execution_route


def active_route_context(d):
    """Return active switched/inherited (route, peer_eligibility, lineage) from run artifacts, or (None, {}, {})."""
    if not os.environ.get('ARTIFACTS_DIR'):
        return None, {}, {}
    if d.file_for('switch').exists():
        sw = d.load('switch')
        res = sw.get('resolved_route') if isinstance(sw.get('resolved_route'), dict) else None
        peer_elig = sw.get('peer_eligibility') if isinstance(sw.get('peer_eligibility'), dict) else {}
        lineage = {
            'switch_id': sw.get('switch_id'),
            'old_route': sw.get('old_route') if isinstance(sw.get('old_route'), dict) else {},
            'authorization': sw.get('authorization') if isinstance(sw.get('authorization'), dict) else {},
        }
        return res, peer_elig, lineage
    for key in ('adoption', 'adoption-baseline'):
        if d.file_for(key).exists() and (d.load(key).get('require_independent_peer') is True
                                      or (_read_ce_peer_config() or {}).get('require_independent_peer')):
            return _adopted_execution_route(d), {'require_independent_peer': True, 'adoption_bound': True}, {}
    for key in ('continuation', 'jump'):
        if d.file_for(key).exists():
            doc = d.load(key)
            inh = doc.get('inherited_route') if isinstance(doc, dict) and isinstance(doc.get('inherited_route'), dict) else None
            if inh is not None:
                peer_elig = doc.get('inherited_peer_eligibility') if isinstance(doc.get('inherited_peer_eligibility'), dict) else {}
                lineage = doc.get('inherited_route_lineage') if isinstance(doc.get('inherited_route_lineage'), dict) else {}
                return inh, peer_elig, lineage
    return None, {}, {}


def format_execution_route_line(d):
    """Format the Execution route journal header line when a switched or inherited route is active."""
    res, _, lineage = active_route_context(d)
    if not (isinstance(res, dict) and (res.get('provider') or res.get('model'))):
        return None
    old = lineage.get('old_route') if isinstance(lineage.get('old_route'), dict) else {}
    auth = lineage.get('authorization') if isinstance(lineage.get('authorization'), dict) else {}
    route_str = f"{res.get('provider') or 'unknown'}/{res.get('model') or 'unknown'}"
    details = []
    if res.get('effort'):
        details.append(f"effort={res['effort']}")
    if lineage.get('switch_id'):
        details.append(f"switch_id={lineage['switch_id']}")
    if auth.get('authorized_by'):
        details.append(f"authorized_by={pm.collapse(auth['authorized_by'])}")
    if old.get('provider') or old.get('model'):
        details.append(f"prior={old.get('provider') or 'unknown'}/{old.get('model') or 'unknown'}")
    suffix = f" ({'; '.join(details)})" if details else ''
    return f'Execution route: {route_str}{suffix}'


def preserved_pre_switch_fix_route_context(d, reviewed, report):
    """Return historical (route, peer_elig, require_peer_id) iff report is an exact preserved pre-switch fix-receipt."""
    if not (d.file_for('switch').exists() and d.file_for('fix-receipt').exists() and d.file_for('scope').exists()):
        return None
    sw = d.load('switch')
    ctx = d.load('scope')
    saved_fix = d.load('fix-receipt')
    if not (isinstance(sw, dict) and isinstance(ctx, dict) and isinstance(saved_fix, dict)):
        return None
    if not (
        sw.get('first_unfinished_stage', '').endswith('.fix_code')
        and sw.get('active_scope') == ctx.get('scope')
        and sw.get('head') == reviewed
        and saved_fix.get('pre_switch_review') is True
        and saved_fix.get('pre_switch_switch_id') == sw.get('switch_id')
        and saved_fix.get('scope') == ctx.get('scope')
        and saved_fix.get('base') == ctx.get('base')
        and saved_fix.get('sha') == reviewed
        and d.canonical_report(saved_fix.get('report')) == d.canonical_report(report)
    ):
        return None
    review_route = saved_fix.get('review_route') if isinstance(saved_fix.get('review_route'), dict) else None
    if review_route is not None and not (review_route.get('provider') or review_route.get('model')):
        review_route = None
    review_peer_elig = (
        saved_fix.get('review_peer_eligibility')
        if isinstance(saved_fix.get('review_peer_eligibility'), dict)
        else {}
    )
    require_peer_id = bool(saved_fix.get('review_was_switched'))
    return review_route, review_peer_elig, require_peer_id


SAME_FAMILY_PEER_NOTE = '外审与主审同家，不算独立外审'
PEER_POLICY_STRICT_REQUIRED = (
    'independent cross-model coverage is mandatory; external_review must complete with an independent peer '
    '(omitted, not_run, and local_fallback cannot satisfy strict peer policy)'
)
PEER_POLICY_MISSING_ID = (
    'completed external_review must identify peer provider or route to verify independence'
)
PEER_POLICY_GENERIC_ROUTER = (
    'completed external_review using generic router (pi/custom) must identify the underlying vendor '
    'or model in route to verify independence'
)
PEER_POLICY_PRIMARY_ROUTE = (
    'cannot prove peer independence without the primary execution route'
)
_LEGACY_PEER_POLICY_COINCIDES = (
    'external review cannot be marked completed when peer coincides with active execution route; '
    'use a genuinely independent peer or record local_fallback/failed'
)
PEER_POLICY_COINCIDES = (
    'external review cannot be marked completed when peer coincides with active execution route '
    'under strict peer policy; use a genuinely independent peer or stop/fail'
)
PEER_POLICY_REJECTION_REASONS = (
    PEER_POLICY_STRICT_REQUIRED,
    PEER_POLICY_MISSING_ID,
    PEER_POLICY_GENERIC_ROUTER,
    PEER_POLICY_PRIMARY_ROUTE,
    PEER_POLICY_COINCIDES,
    _LEGACY_PEER_POLICY_COINCIDES,
)


def _is_strict_peer_policy(peer_elig):
    configured = _read_ce_peer_config() or {}
    return bool(
        configured.get('require_independent_peer')
        or (isinstance(peer_elig, dict) and peer_elig.get('require_independent_peer'))
    )


def external_review_coincides(d, ext, *, route_context=None):
    """Return True when a completed external_review coincides with the review's primary execution route."""
    if not isinstance(ext, dict) or ext.get('status') != 'completed' or ext.get('usable_receipt') is not True:
        return False
    if route_context is None:
        active_route, _, _ = active_route_context(d)
        if active_route is None:
            try:
                pinned = wc.read_pinned_route(d.WORKFLOWS)
                if pinned.get('provider') or pinned.get('model'):
                    active_route = pinned
            except (ValueError, OSError):
                active_route = None
    else:
        active_route = route_context[0]
    if not isinstance(active_route, dict):
        return False
    peer_desc = {'provider': ext.get('provider'), 'route': ext.get('route')}
    if not any(_route_fingerprints(peer_desc)) or is_underspecified_generic_router(peer_desc):
        return False
    return routes_coincide(active_route, peer_desc)


def validate_switched_external_review(d, ext, *, route_context=None):
    """Enforce repository and inherited peer policy on original and replayed receipts."""
    if route_context is None:
        active_route, peer_elig, _ = active_route_context(d)
        require_peer_id = True
    else:
        active_route, peer_elig, require_peer_id = route_context
    # A checkout can require a peer before any switch, and can strengthen inherited policy.
    strict = _is_strict_peer_policy(peer_elig)
    if active_route is None and not strict:
        return
    if strict:
        _require(
            ext is not None and ext['status'] == 'completed',
            PEER_POLICY_STRICT_REQUIRED,
        )
    if ext is not None and ext['status'] == 'completed':
        has_peer_id = bool(_split_route_segments(ext.get('provider')) or _split_route_segments(ext.get('route')))
        if require_peer_id:
            _require(has_peer_id, PEER_POLICY_MISSING_ID)
        if has_peer_id:
            peer_desc = {'provider': ext.get('provider'), 'route': ext.get('route')}
            _require(not is_underspecified_generic_router(peer_desc), PEER_POLICY_GENERIC_ROUTER)
            if strict:
                if active_route is None and route_context is None:
                    active_route = _primary_execution_route(d)
                _require(
                    isinstance(active_route, dict) and _valid_route_id(active_route.get('provider'))
                    and not is_underspecified_generic_router(active_route),
                    PEER_POLICY_PRIMARY_ROUTE,
                )
                _require(not routes_coincide(active_route, peer_desc), PEER_POLICY_COINCIDES)


def _coinciding_peer_guidance(strict, peer_desc):
    """Classify a coinciding peer into (status, opaque_router, guidance_clause)."""
    if strict:
        return (
            'blocked_independent_required',
            False,
            'never count a same-family peer as independent cross-model coverage; '
            'independent cross-model coverage is mandatory, so select a genuinely independent '
            'alternative peer or stop/fail',
        )
    if is_underspecified_generic_router(peer_desc):
        return (
            'reassess_required',
            True,
            'opaque generic-router receipts remain rejected even when require_independent_peer is not set; '
            'identify the underlying vendor/model in external_review.route or select a non-generic peer '
            f'(identified same-family receipts will be recorded as non-independent: {SAME_FAMILY_PEER_NOTE})',
        )
    return (
        'reassess_required',
        False,
        'same-family external review is allowed when require_independent_peer is not set; '
        'select an independent alternative peer if desired, or proceed knowing same-family peer '
        f'receipts will be recorded as non-independent ({SAME_FAMILY_PEER_NOTE}) rather than '
        'independent cross-model coverage',
    )


def _peer_independence_alert(peer_elig):
    configured_peer = peer_elig.get('configured_peer') if isinstance(peer_elig, dict) else None
    _, opaque_router, guidance = _coinciding_peer_guidance(_is_strict_peer_policy(peer_elig), configured_peer)
    lead = (
        'the previously configured external review peer is an opaque generic router '
        '(pi/custom without underlying vendor/model)'
        if opaque_router
        else 'the new primary execution route coincides with the previously configured external review peer'
    )
    return f'Peer independence alert: {lead}. {guidance[0].upper()}{guidance[1:]}.'


def stage_switch_note(d, stage_name):
    """Build a concise, credential-safe prompt note for stages executing under a switched or inherited route."""
    if d.file_for('switch').exists():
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
                parts.append(_peer_independence_alert(peer))
        return ' '.join(parts)

    res, peer_elig, lineage = active_route_context(d)
    if not (isinstance(res, dict) and (res.get('provider') or res.get('model'))):
        return ''
    route_label = f"{res.get('provider')}/{res.get('model')}"
    if res.get('effort'):
        route_label += f" (effort={res['effort']})"
    switch_id = lineage.get('switch_id')
    id_part = f'switch_id={switch_id}, ' if switch_id else ''
    parts = [
        f'\nInherited provider switch route active ({id_part}route={route_label}). '
        'Do not silently switch models or change the stage method.'
    ]
    if stage_name in ('code_review', 'plan_review') and isinstance(peer_elig, dict) and peer_elig.get('coincides_with_primary'):
        parts.append(_peer_independence_alert(peer_elig))
    return ' '.join(parts)
