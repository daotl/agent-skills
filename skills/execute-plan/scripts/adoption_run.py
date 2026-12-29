"""Preview, validate and seed a current execute-plan run from audited earlier work."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tomllib

from acceptance_cli import (GIT_OVERRIDES, REV_RE, actors, archon, decision_options, require,
                            resolve_run, validate_run_uuid)
import adoption_ledger as ledger
from git_scene import index_entries_digest
import linked_run as lr
import plan_modules as pm
from journal_commit import (build_append_prep, check_append_state, check_git_blob,
                            finish_append_file, prepare_append_file,
                            require_safe_file, stage_prepared_files, verify_committed_intent)
from plan_acceptance import run_identity, validate_git
import workflow_config as wc


RECORD = 'execute-plan-adoption.json'


def _template_review_policy(path):
    """Hash only template parts that affect review stages (adapters and stage instructions)."""
    raw = path.read_bytes()
    try:
        data = tomllib.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return hashlib.sha256(raw).hexdigest()
    if not isinstance(data, dict):
        return hashlib.sha256(raw).hexdigest()
    adapters = data.get('adapters') if isinstance(data.get('adapters'), dict) else {}
    stages = data.get('stages') if isinstance(data.get('stages'), dict) else {}
    extra = {k: v for k, v in data.items() if k not in ('adapters', 'stages')}
    out = {}
    for stage in ('plan_review', 'code_review'):
        slice_doc = {
            'adapter': adapters.get(stage),
            'stage': stages.get(stage),
        }
        if extra:
            slice_doc['extra'] = extra
        out[stage] = ledger.digest(slice_doc)
    return out


def _normalize_legacy_policy(policy_doc, homes):
    """Upgrade pre-split raw template SHA-256 hashes only when an available runtime has the exact bytes."""
    if not isinstance(policy_doc, dict) or not isinstance(policy_doc.get('artifacts'), dict):
        return policy_doc
    artifacts = policy_doc['artifacts']
    if not any(isinstance(val, str) and re.fullmatch(r'templates/[a-zA-Z0-9_-]+\.toml', name)
               for name, val in artifacts.items()):
        return policy_doc
    updated = dict(artifacts)
    changed = False
    for name, val in artifacts.items():
        if not (isinstance(val, str) and re.fullmatch(r'templates/[a-zA-Z0-9_-]+\.toml', name)):
            continue
        for home in homes:
            if not home:
                continue
            try:
                path = lr.no_symlink_components(Path(home), Path(name))
            except ValueError:
                continue
            if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == val:
                updated[name] = _template_review_policy(path)
                changed = True
                break
    return {**policy_doc, 'artifacts': updated} if changed else policy_doc


def _switched_source_route_and_peer(home, source):
    """Resolve and verify route + peer policy for a switched (or switch-inheriting) source, or return None."""
    artifacts = source.get('artifacts') or {}
    sw = artifacts.get('switch')
    lineage = source.get('lineage') if isinstance(source.get('lineage'), dict) else None
    has_switch = (
        sw is not None
        or (lineage is not None and (
            lineage.get('_kind') == 'switch'
            or bool((lineage.get('inherited_route_lineage') or {}).get('switch_id'))
        ))
    )
    if not has_switch:
        return wc.read_pinned_route(Path(home) / 'assets'), {}
    if sw is not None and not isinstance(sw, dict):
        return None
    gitdir = source.get('gitdir')
    if not gitdir or lineage is None:
        return None
    try:
        proven_route, _ = lr.verified_adoption_route(Path(gitdir), Path(home), lineage)
        _, inherited_peer, _ = lr.read_inherited_route_context(Path(home), lineage)
    except (ValueError, KeyError, TypeError, OSError):
        return None
    if not (isinstance(proven_route, dict) and proven_route.get('provider') and proven_route.get('model')):
        return None
    if isinstance(sw, dict) and isinstance(sw.get('resolved_route'), dict):
        sw_route = {k: sw['resolved_route'].get(k) for k in _ROUTE_FIELDS}
        if {k: proven_route.get(k) for k in _ROUTE_FIELDS} != sw_route:
            return None
    if isinstance(sw, dict) and sw.get('peer_eligibility') is not None and not isinstance(sw.get('peer_eligibility'), dict):
        return None
    peer_elig = (
        sw.get('peer_eligibility') if isinstance(sw, dict) and isinstance(sw.get('peer_eligibility'), dict)
        else inherited_peer if isinstance(inherited_peer, dict)
        else None
    )
    route = {k: proven_route.get(k) for k in _ROUTE_FIELDS}
    peer = {
        'require_independent_peer': bool((peer_elig or {}).get('require_independent_peer')),
        'adoption_bound': True,
    }
    return route, peer


def pinned_policy(d, home, rev, *, source=None):
    """Bind the effective template, review instructions and peer route; the current validator rechecks receipts."""
    cfg = d.committed_config(rev)
    template = cfg.get('template')
    files = []
    if template:
        require(re.fullmatch(r'[a-zA-Z0-9_-]+', template), 'invalid adoption template name')
        files.append(f'templates/{template}.toml')
    records = {}
    for name in files:
        path = lr.no_symlink_components(Path(home), Path(name))
        if path.is_file():
            records[name] = _template_review_policy(path)
    workflow = lr.no_symlink_components(Path(home), Path('assets') / wc.WORKFLOW_SUBPATH)
    text = workflow.read_text(encoding='utf-8')
    rule_text = [line.strip() for line in text.splitlines() if 'Rules of this step: ' in line and
                 ('Review a code change' in line or 'scope file' in line or 'review could not be done' in line)]
    if source is not None:
        resolved = _switched_source_route_and_peer(home, source)
        if resolved is None:
            return None
        route, peer = resolved
    else:
        route, peer = wc.read_pinned_route(Path(home) / 'assets'), {}
    return dict(config=ledger.digest(cfg), ce_config=ledger.blob(d, rev, d.CE_CONFIG),
                route=route, peer=peer,
                rules=ledger.digest(rule_text), artifacts=records)


def parse_auth(args):
    if all(getattr(args, k, None) is None for k in ('authorized_by','executed_by','reason')):
        return {}
    actors(args)
    require(args.reason and args.reason.strip(), 'explicit adoption authorization needs --reason')
    values = {k: getattr(args, k).strip() for k in ('authorized_by', 'executed_by', 'reason')}
    require(all(len(s) <= 1000 and s.isprintable() for s in values.values()), 'invalid adoption actor or reason')
    values['execution'] = 'direct-human' if values['authorized_by'] == 'direct-human' else 'on-behalf'
    return values


def _encode(context, selector):
    from adoption_launch import context_token
    binding = context_token(context)
    data = json.dumps({'selector': selector, 'binding': binding}, sort_keys=True, separators=(',', ':')).encode()
    token = 'adopt1.' + base64.urlsafe_b64encode(data).rstrip(b'=').decode()
    return token


def _decode(token):
    require(isinstance(token, str) and len(token) <= 16384 and token.startswith('adopt1.'), 'invalid adoption token')
    raw = token.split('.', 1)[1]
    try:
        data = json.loads(base64.b64decode(raw + '=' * (-len(raw) % 4), altchars=b'-_', validate=True))
    except ValueError as exc:
        raise ValueError('invalid adoption token') from exc
    require(isinstance(data, dict) and set(data) == {'selector', 'binding'} and
            isinstance(data['selector'], dict)
            and set(data['selector']) - {'route'} == {'sources','plan','rev','to','run'} and
            isinstance(data['binding'], str) and re.fullmatch(r'[a-f0-9]{64}', data['binding']),
            'invalid adoption token fields')
    return data['selector'], data['binding']


def runtime_inputs(home):
    home = Path(home)
    files = [home / 'SKILL.md']
    for name in ('scripts', 'templates', 'assets'):
        files.extend(path for path in (home / name).rglob('*') if path.is_file()
                     and '__pycache__' not in path.parts)
    for path in files:
        require_safe_file(path, f'unsafe destination runtime input: {path}', required=True)
    return ledger.digest({str(path.relative_to(home)): hashlib.sha256(path.read_bytes()).hexdigest()
                          for path in sorted(files)})

def _linked_destination(d, run, common, destination):
    from acceptance_cli import resolve_run, validate_run_uuid
    from adoption_sources import _blocked
    validate_run_uuid(run)
    meta, terminal, cwd, gitdir, run_common, project, root, inputs, runtime = resolve_run(
        run, allowed_statuses=('failed', 'cancelled', 'paused', 'completed'),
        check_runtime=lr.resolve_parent_runtime)
    require(cwd == destination and run_common == common, 'linked destination repository changed')
    _, _, lineage = lr.validate_parent_chain(gitdir, runtime[0], root, runtime[1], runtime[2], run)
    documents = {}
    for key in ('stage-blocker', 'recovery', 'switch', 'continuation', 'jump', 'adoption', 'adoption-baseline'):
        documents[key] = lr.read_artifact(root, key, required=False)
    require(not _blocked(terminal, documents), 'destination is not eligible to adopt; resolve its active blocker first')
    lr.check_no_pending_commit_intent(root, d.head(), action_label='adopting')
    return dict(run_id=run, gitdir=str(gitdir), artifacts=str(root), project_id=project,
                evidence=ledger.digest([meta, documents, lineage]), runtime=str(runtime[0]), lineage=lineage,
                require_independent_peer=_requires_peer({'artifacts': documents})), inputs['plan']


def _source_plan_changed(d, src, plan, dest_rev, *, dest_blob=None):
    if dest_blob is None:
        dest_blob = ledger.blob(d, dest_rev, plan)
    source_revs = [src['rev']]
    if (src.get('partition') or {}).get('reviewed_sha'):
        source_revs.append(src['partition']['reviewed_sha'])
    if (src.get('plan_result') or {}).get('head'):
        source_revs.append(src['plan_result']['head'])
    return all(ledger.blob(d, srev, plan) != dest_blob for srev in dict.fromkeys(source_revs))


def _source_block_error(d, src, plan, dest_rev, *, dest_blob=None):
    blocked = src.get('blocked')
    if not blocked:
        return None
    if (blocked == 'human_decision_required' and src.get('human_decision_blocker')
            and _source_plan_changed(d, src, plan, dest_rev, dest_blob=dest_blob)):
        return None
    return blocked


def _requires_peer(source):
    artifacts = source.get('artifacts') or {}
    return (any((artifacts.get(key) or {}).get('require_independent_peer') is True
                for key in ('adoption', 'adoption-baseline'))
            or any(((artifacts.get(key) or {}).get(field) or {}).get('require_independent_peer') is True
               for key, field in (('switch', 'peer_eligibility'),
                                  ('continuation', 'inherited_peer_eligibility'),
                                  ('jump', 'inherited_peer_eligibility'))))


_ROUTE_FIELDS = ('provider', 'model', 'effort')


def _explicit_route(provider, model, effort):
    if provider is model is effort is None:
        return None
    require(provider is not None and model is not None, 'adoption route requires both --provider and --model')
    return {k: wc.yaml_safe_scalar(v, k) if v is not None else None
            for k, v in zip(_ROUTE_FIELDS, (provider, model, effort))}


def _select_route(requested, linked, sources):
    if requested is not None:
        require(isinstance(requested, dict) and set(requested) == set(_ROUTE_FIELDS), 'invalid adoption route')
        return _explicit_route(*(requested[k] for k in _ROUTE_FIELDS)), {'source': 'explicit'}

    def bound_route(item):
        if not item or not item.get('runtime'):
            return None, None
        return lr.verified_adoption_route(Path(item['gitdir']), Path(item['runtime']), item.get('lineage'))

    route, proof = bound_route(linked)
    if route is not None:
        return route, {'destination': linked['run_id'], 'proof': proof}
    candidates = [(source['id'], *bound_route(source)) for source in sources]
    routes = [route for _, route, _ in candidates if route is not None]
    require(not routes or all(route == routes[0] for route in routes),
            'adoption sources disagree on execution route; pass an explicit --provider and --model')
    if routes:
        return routes[0], {'sources': {rid: proof for rid, route, proof in candidates if route is not None}}
    return None, None

def inspect(d, selector, authorization):
    from adoption_sources import load_source
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    destination = Path.cwd().resolve()
    require(d.git_path(destination, '--show-toplevel') == destination, 'run adoption from the destination checkout root')
    status = d.git('--no-optional-locks', 'status', '--porcelain=v1', '--untracked-files=all')
    flags = subprocess.check_output(['git', 'ls-files', '-v', '-z']).split(b'\0')
    require(not status and all(not row or row.startswith(b'H ') for row in flags),
            'dirty adoption destination or hidden Git index flags')
    require(not d.git('--no-optional-locks', 'status', '--porcelain=v1', '--untracked-files=all',
                      '--ignored=matching', '--', '.execute-plan', '.compound-engineering'),
            'uncommitted or ignored workflow/review configuration')
    rev = d.head()
    require(selector['rev'] in (None, rev), 'destination HEAD changed since adoption approval')
    common = Path(d.git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    linked, plan_arg = None, selector['plan']
    if selector['run'] is not None:
        linked, parent_plan = _linked_destination(d, selector['run'], common, destination)
        require(plan_arg in (None, parent_plan), 'adoption plan does not match stopped destination')
        plan_arg = parent_plan
    raw_sources = selector['sources']
    require(isinstance(raw_sources, list) and 1 <= len(raw_sources) <= 32
            and all(isinstance(s, str) and re.fullmatch(r'[a-f0-9-]{8,36}', s) for s in raw_sources),
            'adoption requires one or more valid source run IDs')
    if plan_arg is None:
        from adoption_sources import _evidence_runs
        _, first = _evidence_runs(archon, raw_sources[0])
        plan_arg = ((first.get('metadata') or {}).get('inputs') or {}).get('plan')
        require(plan_arg, 'cannot infer the source plan; pass --plan and use full run UUIDs')
    plan = d.plan_path(plan_arg)
    d.check_startup_plan(plan, rev)
    d.checks()
    d.extra_protected()
    for stage in (*d.STAGES, *d.OPTIONAL_STAGES):
        d.stage(stage)
        d.stage_adapter(stage)
    policy = pinned_policy(d, d.HOME, rev)
    sources = [load_source(d, rid, plan, common) for rid in raw_sources]
    require(len({s['id'] for s in sources}) == len(sources), 'duplicate adoption source run')
    dest_blob = ledger.blob(d, rev, plan)
    for src in sources:
        block_err = _source_block_error(d, src, plan, rev, dest_blob=dest_blob)
        require(not block_err, f"source {src['id']} is blocked: {block_err}")
        artifacts = src.get('artifacts') or {}
        linked_review = artifacts.get('switch') or artifacts.get('continuation') or {}
        inherited = ((artifacts.get('adoption') or artifacts.get('adoption-baseline') or {}).get('active') or {})
        used = linked_review.get('used_rounds', inherited.get('used_rounds'))
        carried_scope = linked_review.get('active_scope') or linked_review.get('scope') or inherited.get('scope')
        if type(used) is int and used > 0 and carried_scope:
            src['review_round_floor'] = {carried_scope: used}
            offset = used - int(lr.has_seeded_fix(inherited) and not linked_review)
            for review in src.get('reviews') or []:
                if review['scope'] == carried_scope:
                    review['logical_round'] = offset + review['round']
        inherited_scope = inherited.get('scope')
        raw_findings = inherited.get('findings')
        fix_report = inherited.get('fix_report')
        fix_findings = fix_report.get('findings') if isinstance(fix_report, dict) else None
        inherited_findings = [
            *(raw_findings if isinstance(raw_findings, list) else ()),
            *(fix_findings if isinstance(fix_findings, list) else ()),
        ]
        if (isinstance(inherited_scope, str) and inherited_scope
                and inherited_findings
                and all(isinstance(f, str) and f.strip() for f in inherited_findings)):
            src['inherited_findings'] = {
                inherited_scope: {
                    'base': inherited.get('base'),
                    'findings': list(dict.fromkeys(inherited_findings)),
                }
            }
        if src.get('runtime'):
            src['review_policy'] = pinned_policy(d, src['runtime'], src['rev'], source=src)
        homes = (src.get('runtime'), d.HOME)
        if src.get('reviews'):
            src['reviews'] = [
                ({**review, 'review_policy': _normalize_legacy_policy(review['review_policy'], homes)}
                 if isinstance(review.get('review_policy'), dict) else review)
                for review in src['reviews']
            ]
        pr = src.get('plan_result')
        if isinstance(pr, dict) and 'origin_runtime' in pr:
            pr['review_policy'] = (
                None if pr.get('origin_switched') or not pr.get('origin_runtime')
                else pinned_policy(d, pr['origin_runtime'], src['rev'])
            )
    peer_required = (linked or {}).get('require_independent_peer', False) or any(map(_requires_peer, sources))
    policy['peer'] = {'require_independent_peer': peer_required, 'adoption_bound': True}
    route, proof = _select_route(selector.get('route'), linked, sources)
    if route is not None:
        from provider_preflight import preflight_route
        preflight = preflight_route(route, ('adoption_evidence', 'implement', 'simplify', 'fix_code'))
        policy['route'] = {k: preflight['resolved'][k] for k in route}
        routing = dict(override=policy['route'], provenance=proof,
                       preflight={k: v for k, v in preflight.items() if not k.startswith('_')})
    else:
        preflight, routing = None, None
    selected = ledger.select_prefix(d, plan, rev, sources, selector['to'], policy=policy)
    srcs = [{k:s[k] for k in ('id', 'version', 'head', 'binding')} for s in sources]
    resumed_blockers = [
        dict(source_run=s['id'], stage=rb['archived']['stage'], module=rb['archived']['module'],
             head=rb['resume']['head'], evidence_file=rb['evidence_file'],
             resolution=rb['archived']['resolution'], target=rb['resume']['target'])
        for s in sources if (rb := s.get('resumed_blocker'))
    ]
    context = dict(**selected, plan=str(plan), rev=rev, common=str(common), destination=str(destination),
                   project_id=None if linked is None else linked['project_id'], linked=linked,
                   source_runs=srcs, requested_boundary=selector['to'], authorization=authorization,
                   worktree=dict(branch=d.git('branch','--show-current'), status=status,
                                 tree=d.git('rev-parse',f'{rev}^{{tree}}')),
                   plan_blob=dest_blob, policy=policy, routing=routing,
                   require_independent_peer=peer_required,
                   worktree_digest=index_entries_digest(),
                   runtime_inputs=runtime_inputs(d.HOME),
                   remote_routes=hashlib.sha256(d.git('remote', '-v').encode()).hexdigest(),
                   **({'resumed_blockers': resumed_blockers} if resumed_blockers else {}))
    active = selected['active']
    limits = d.review_limits()
    context['original_limits'] = limits
    if active and not selected['final_clean'] and active.get('first_stage') != 'implement':
        key = 'final_review' if active['scope'] == 'final-plan' else 'code_review'
        context['round_budget'] = dict(used=active['used_rounds'], limit=limits[key])
        remaining = max(1, limits[key] - active['used_rounds'] + lr.has_seeded_fix(active))
        if key == 'final_review':
            context['render_limits'] = {**limits, key: remaining}
        else:
            context['extra_nodes'] = {'continued_module_review': remaining}
    # Canonicalize aliases and implicit inputs so apply is bound to the exact resolved objects.
    exact = {**selector, 'sources': [s['id'] for s in sources], 'plan': str(plan), 'rev': rev,
             'route': selector.get('route')}
    if preflight is not None and not preflight['passed']:
        context['available'] = False
        context['route_blockers'] = preflight['actionable_instructions']
    if context['available'] and not (selected['authorization_reasons'] and not authorization):
        context['token'] = _encode(context, exact)
    else:
        context['token'] = None
    return context


def dispatch(d, command, *argv):
    parser = argparse.ArgumentParser(prog=f'execute_plan.py {command}', allow_abbrev=False)
    if command == 'adopt-context':
        parser.add_argument('--from-run', action='append', required=True)
        parser.add_argument('--plan')
        parser.add_argument('--rev')
        parser.add_argument('--to')
        parser.add_argument('--run')
        parser.add_argument('--show-patch', action='store_true')
    elif command == 'approve':
        parser.add_argument('plan')
        parser.add_argument('rev')
        parser.add_argument('--adopt', required=True)
    else:
        parser.add_argument('--run', required=True)
        parser.add_argument('--context', required=True)
    if command in ('adopt-context', 'approve'):
        for field in _ROUTE_FIELDS:
            parser.add_argument(f'--{field}')
    decision_options(parser, reason_help='explicit authorization of the inspected adoption')
    args = parser.parse_args(argv)
    authorization = parse_auth(args)
    if command == 'adopt-context':
        route = _explicit_route(*(getattr(args, field) for field in _ROUTE_FIELDS))
        ctx = inspect(d, dict(sources=args.from_run, plan=args.plan, rev=args.rev, to=args.to, run=args.run,
                              route=route), authorization)
        if args.show_patch and ctx.get('active'):
            info = ctx['active']['patch']
            patch = ledger.patch_bytes(info['base'], info['head'], info['excludes'])
            require(hashlib.sha256(patch).hexdigest() == info['sha256'], 'review patch changed during preview')
            ctx['review_diff'] = patch.decode('utf-8', errors='replace')
        return ctx
    from adoption_launch import launch
    token = args.adopt if command == 'approve' else args.context
    selector, binding = _decode(token)
    if command == 'approve':
        explicit = _explicit_route(*(getattr(args, field) for field in _ROUTE_FIELDS))
        require(explicit is None or explicit == selector.get('route'),
                'adoption route differs from the preview token; run adopt-context again')
        require(selector['run'] is None and str(d.plan_path(args.plan)) == selector['plan'] and args.rev == selector['rev'],
                'adoption token does not match the approved plan and revision')
    else:
        require(selector['run'] == args.run, 'adoption token does not match the stopped destination')
    def recompute():
        ctx = inspect(d, selector, authorization)
        require(ctx['token'] == token, 'adoption context changed or lacks authorization; inspect again')
        return {**ctx, 'token': binding}
    linked = None
    if selector['run'] is not None:
        from acceptance_cli import git_path
        linked = dict(run_id=selector['run'], gitdir=str(git_path(Path.cwd(), '--absolute-git-dir')))
    return launch(d, recompute, binding, authorization, linked=linked)


def _records_for_audit(ctx):
    selected = {(r['boundary'], r['source_run']) for r in ctx['adopted']}
    active_scope = (ctx.get('active') or {}).get('scope', '')
    rechecks = {f"{item['scope']}:verify" for item in ctx.get('recheck', [])}
    history = [r for r in ctx['entries'] if r['status'] == 'stale'
               and (r['boundary'].startswith(active_scope + ':') or r['boundary'].startswith('final:')
                    or r['boundary'] in rechecks)]
    return ctx['adopted'] + [r for r in history if (r['boundary'], r['source_run']) not in selected]


def _audit_lines(record):
    ctx = record['context']
    auth = record['authorization']
    lines = [f"- Resume: {pm.inline_code(ctx['next_stage'])}; destination: {pm.inline_code(ctx['rev'])}"]
    if auth:
        lines.append(f"- Authorized by {pm.inline_code(auth['authorized_by'])}; executed by "
                     f"{pm.inline_code(auth['executed_by'])}; reason: {pm.inline_code(auth['reason'])}")
    for row in _records_for_audit(ctx):
        description = f"{row['boundary']}: {row['status']} ({row['reason_code']})"
        source = f"{row['source_run']} (execute-plan {row['runtime_version']})"
        context = f"; evidence {pm.inline_code(str(row['head']))}" if row.get('head') else ''
        original = row.get('attribution') or {}
        if original.get('authorized_by'):
            context += f"; original authorization: {pm.inline_code(pm.collapse(original['authorized_by']))}"
        if original.get('reason'):
            context += f" ({pm.inline_code(pm.collapse(original['reason']))})"
        lines.append(f'- {pm.inline_code(description)} — source {pm.inline_code(source)}' + context)
    if ctx['active']:
        active = ctx['active']
        lines.append(f"- Review base: {pm.inline_code(active['base'])}; patch: {pm.inline_code(active['patch']['sha256'])}")
        if active['imports']:
            lines.append('- Imported commits, not driver-verified: ' + ', '.join(map(pm.inline_code, active['imports'])))
        for finding in active['findings']:
            lines.append(f'- Historical finding (not a pass): {pm.inline_code(pm.collapse(finding))}')
    return lines


def _read_preimage(d, rev, path):
    oid = ledger.blob(d, rev, path)
    if oid is None:
        return None
    return subprocess.check_output(['git', 'cat-file', 'blob', oid])


def _audit_entries(d, record):
    ctx = record['context']
    paths = [d.code_journal(), d.modules_journal()]
    title = '## Adopt prior run progress ' + record['id']
    receipt = ('\n' + title + '\n\n' + '\n'.join(_audit_lines(record)) + '\n').encode()
    modules_state, status_doc = None, receipt
    if ctx['partition']:
        old = _read_preimage(d, ctx['rev'], paths[1]) or b''
        prefix = old + receipt
        mods = ctx['partition']['modules']
        modules_state = pm.initial_state(ctx['plan'], d.load('run')['run_id'], ctx['rev'], ctx['rev'],
                                         paths[0].name, mods, prefix)
        for scope, skipped in ctx['skipped'].items():
            source_auth = skipped['authorization']
            modules_state = pm.record_skip(modules_state, [scope], dict(
                head=skipped['from_head'], target=skipped.get('target', 'adopt'), log_heading=title[3:],
                authorized_by=source_auth['authorized_by'], executed_by=source_auth['executed_by'],
                execution=source_auth.get('execution', 'on-behalf'), reason=source_auth['reason'],
                jump_id=skipped.get('jump_id'), parent_run_id=skipped.get('parent_run_id'),
                recorded_at=skipped.get('recorded_at')))
        for scope, review in ctx.get('completed_reviews', {}).items():
            modules_state = pm.record_completion(modules_state, scope, review['reviewed'], review['verification'])
        final = (ctx.get('active') or {}).get('final_review')
        if final and ctx['final_clean']:
            modules_state = pm.record_completion(modules_state, 'final-plan', final['reviewed'], final['verification'])
        status_doc = receipt + pm.render_run(modules_state).encode()
    return dict(zip(paths, (receipt, status_doc), strict=True)), modules_state


def _commit_audit(d, record):
    parent = record['context']['rev']
    subject = 'execute-plan: adopt prior run progress ' + record['id']
    message = 'adoption audit changed; inspect the exact staged tree and hook outcome'
    key = 'adoption-commit'
    entries, modules_state = _audit_entries(d, record)
    if d.file_for(key).exists():
        intent = d.load(key)
        require(intent.get('parent') == parent and intent.get('subject') == subject, message)
        if d.head() != parent:
            verify_committed_intent(d, intent, subject, message)
            return d.head(), intent['modules_state']
        require(not intent.get('hook_failed'), 'adoption audit commit previously failed; inspect Git hooks before retrying')
        if 'prepare' not in intent:
            require(d.git('write-tree') == intent.get('tree')
                    and not d.git_paths('diff', '--name-only', '-z')
                    and not d.git_paths('ls-files', '--others', '--exclude-standard', '-z'), message)
            return _land_audit(d, key, intent, subject, message)
    else:
        require(d.head() == parent and not d.dirty(), 'adoption destination changed before audit')
        preps = {}
        for path, entry in entries.items():
            require_safe_file(path, message)
            data = path.read_bytes() if path.exists() else None
            committed = _read_preimage(d, parent, path)
            require(data == committed, message)
            if modules_state is not None and path == d.modules_journal():
                require(pm.render_with_prior(modules_state, (data or b'') + entry, message) == (data or b'') + entry,
                        message)
            oid = check_git_blob(d, path, (data or b'') + entry, message)
            preps[str(path)] = build_append_prep(d, path, data, entry, blob=oid)
        intent = dict(parent=parent, subject=subject, prepare=preps, modules_state=modules_state)
        d.store(key, intent)
    preps = intent['prepare']
    require(set(preps) == {str(p) for p in entries} and d.dirty() <= set(preps), message)
    candidate = d.git('rev-parse', f'{parent}^{{tree}}')
    writes, spec, digests = [], {}, []
    for path, entry in entries.items():
        prep = preps[str(path)]
        require(prep['candidate'] == candidate and prep['entry'].encode() == entry, message)
        pending = prepare_append_file(d, path, parent, prep, '.execute-plan-adoption-', message)
        data, observed, raw, written = check_append_state(d, path, prep, message)
        writes.append((path, pending, data, observed, raw, written, prep, message))
        spec[path] = prep['git_mode'], prep['blob']
        digests.append((path, prep['after']))
    def write_files():
        for args in writes:
            finish_append_file(d, *args)
    tree, _ = stage_prepared_files(d, candidate, spec, all(w[3] == w[6]['after'] for w in writes),
                                   write_files, message, after_digests=digests)
    staged = {k:v for k,v in intent.items() if k != 'prepare'} | {'tree': tree}
    d.store(key, staged)
    return _land_audit(d, key, staged, subject, message)


def _land_audit(d, key, staged, subject, message):
    try:
        d.git('commit', '-q', '-s', '-m', subject)
    except subprocess.CalledProcessError:
        d.store(key, {**staged, 'hook_failed': True})
        raise
    verify_committed_intent(d, staged, subject, message)
    return d.head(), staged['modules_state']


def seed(d, plan, rev, adoption_id):
    from adoption_launch import claim_intake, read_record
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    record = read_record(d, adoption_id)
    ctx = record['context']
    require(ctx['plan'] == str(plan) and ctx['rev'] == rev and ctx['available'], 'adoption does not match intake')
    with lr.child_run_lock(d, Path(d.git('rev-parse','--absolute-git-dir')).resolve()):
        d.store('plan', str(plan))
        identity = run_identity(d)
        claim_intake(d, record, identity)
        if d.file_for('adoption').exists():
            require(d.load('adoption')['id'] == adoption_id, 'different adoption already seeded')
            return str(plan)
        d.store('run', identity)
        if d.head() == rev:
            _revalidate_sources(d, ctx, plan)
        audit, state = _commit_audit(d, record)
        selected, active = ctx['partition'], ctx['active']
        part = None
        if selected:
            part = dict(reviewed_sha=rev, partition_sha=audit, modules=selected['modules'],
                        historical_base=ledger.partition_origin(d, selected))
            d.store('partition', part)
            d.store('modules-state', state)
            d.store('completed', ctx['completed'])
            d.store('skipped', ctx['skipped'])
            scopes = [','.join(group['refs']) for group in part['modules']]
            if active:
                if active['scope'] == 'final-plan':
                    scope = dict(scope='final-plan', base=active['base'], plan=str(plan), review_plan=str(plan))
                else:
                    scope = d.ic.build_module_context(d, part, scopes.index(active['scope']), active['base'],
                                                      completed=ctx['completed'], skipped=ctx['skipped'])
                d.store('scope', scope)
        marker = dict(id=adoption_id, audit=audit, approved=rev, active=active, final_clean=ctx['final_clean'],
                      source_runs=ctx['source_runs'], next_stage=ctx['next_stage'],
                      require_independent_peer=ctx.get('require_independent_peer', False),
                      sizing=ctx.get('sizing'),
                      recheck=ctx.get('recheck') or [],
                      adopted=ctx['adopted'], history=_records_for_audit(ctx),
                      parent_run_id=(ctx.get('linked') or {}).get('run_id'), authorization=record['authorization'])
        d.store('adoption', marker)
    return str(plan)


def validate_seeded(d, marker, *, record=None, intent=None):
    if record is None:
        from adoption_launch import read_record
        record = read_record(d, marker['id'])
    ctx = record['context']
    fields = ('active', 'final_clean', 'next_stage', 'sizing')
    require(all(marker.get(key) == ctx.get(key) for key in fields) and marker['approved'] == ctx['rev']
            and marker['require_independent_peer'] == ctx.get('require_independent_peer', False),
            'adoption stage marker disagrees with the authorized context')
    if intent is None:
        intent = d.load('adoption-commit')
    audit = marker['audit']
    require(isinstance(audit, str) and REV_RE.fullmatch(audit) and intent['parent'] == ctx['rev'],
            'invalid adoption audit anchor')
    require(d.git('show', '-s', '--format=%P%n%T%n%s', audit).splitlines()
            == [intent['parent'], intent['tree'], 'execute-plan: adopt prior run progress ' + record['id']]
            and ledger.ancestor(audit, d.head()), 'adoption audit does not match the authorized Git history')

def _revalidate_sources(d, ctx, plan):
    from adoption_sources import load_source
    common = Path(ctx['common']) if ctx['source_runs'] else None
    if ctx.get('destination'):
        cwd = ctx['destination']
        git = ['git', '--no-optional-locks', '-C', cwd]
        current = subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True).strip()
        status = subprocess.check_output([*git, 'status', '--porcelain=v1', '--untracked-files=all'])
        index = subprocess.check_output([*git, 'ls-files', '--stage', '-z'])
        require(current == ctx['rev'] and not status
                and hashlib.sha256(index).hexdigest() == ctx['worktree_digest'],
                'adoption destination changed before intake; inspect and authorize again')
    dest_blob = ledger.blob(d, ctx['rev'], plan)
    for old in ctx['source_runs']:
        src = load_source(d, old['id'], plan, common)
        require(not _source_block_error(d, src, plan, ctx['rev'], dest_blob=dest_blob)
                and all(src.get(k) == old[k] for k in ('head','version','binding')),
                f"source {old['id']} changed before adoption intake; inspect and authorize again")


def findings_ids(candidate):
    return {ledger.digest(text)[:16]: text for text in (candidate or {}).get('findings', [])}


def require_resolved_findings(d, report):
    pending = findings_ids(active(d))
    if pending:
        summary = report.get('summary', '')
        resolved = set(re.findall(r'(?mi)^adopted finding ([0-9a-f]{16}): resolved\b', summary))
        require(pending.keys() <= resolved, 'fresh clean review omitted a disposition for an adopted finding')


def active(d):
    marker = d.adoption_state()
    if not marker or not d.file_for('scope').exists():
        return None
    candidate = marker.get('active')
    scope = d.load('scope')
    return candidate if candidate and (candidate['scope'], candidate['base']) == (scope['scope'],scope['base']) else None


def review_exclusions(d):
    candidate = active(d)
    return candidate['patch']['excludes'] if candidate else ()
