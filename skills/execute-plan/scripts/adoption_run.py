"""Preview, validate and seed a current execute-plan run from audited earlier work."""
import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

from acceptance_cli import GIT_OVERRIDES, REV_RE, actors, archon, decision_options, require
import adoption_ledger as ledger
from git_scene import index_entries_digest
import linked_run as lr
import plan_modules as pm
import simplify_gates as sg
from journal_commit import (build_append_prep, check_append_state, check_git_blob,
                            finish_append_file, prepare_append_file,
                            require_safe_file, stage_prepared_files, verify_committed_intent)
from plan_acceptance import run_identity, validate_git
import stage_blockers as sb
import verification_evidence as ve
import workflow_config as wc


RECORD = 'execute-plan-adoption.json'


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
            records[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    workflow = lr.no_symlink_components(Path(home), Path('assets') / wc.WORKFLOW_SUBPATH)
    text = workflow.read_text(encoding='utf-8')
    rule_text = [line.strip() for line in text.splitlines() if 'Rules of this step: ' in line and
                 ('Review a code change' in line or 'scope file' in line or 'review could not be done' in line)]
    if source is not None and (source.get('artifacts') or {}).get('switch'):
        sw = source['artifacts']['switch']
        if sw.get('peer_eligibility') or sw.get('resolved_route'):
            return None  # A switched policy is not equivalent to an unswitched dispatch.
    return dict(config=ledger.digest(cfg), ce_config=ledger.blob(d, rev, d.CE_CONFIG),
                route=wc.read_pinned_route(Path(home) / 'assets'), peer={},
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
    for src in sources:
        require(not src.get('blocked'), f"source {src['id']} is blocked: {src.get('blocked')}")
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
    context = dict(**selected, plan=str(plan), rev=rev, common=str(common), destination=str(destination),
                   project_id=None if linked is None else linked['project_id'], linked=linked,
                   source_runs=srcs, requested_boundary=selector['to'], authorization=authorization,
                   worktree=dict(branch=d.git('branch','--show-current'), status=status,
                                 tree=d.git('rev-parse',f'{rev}^{{tree}}')),
                   plan_blob=ledger.blob(d, rev, plan), policy=policy, routing=routing,
                   require_independent_peer=peer_required,
                   worktree_digest=index_entries_digest(),
                   runtime_inputs=runtime_inputs(d.HOME),
                   remote_routes=hashlib.sha256(d.git('remote', '-v').encode()).hexdigest())
    active = selected['active']
    limits = d.review_limits()
    context['original_limits'] = limits
    if active and not selected['final_clean']:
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
    for old in ctx['source_runs']:
        src = load_source(d, old['id'], plan, common)
        require(not src.get('blocked') and all(src.get(k) == old[k] for k in ('head','version','binding')),
                f"source {old['id']} changed before adoption intake; inspect and authorize again")

def _verify_scope(d, marker, active):
    require(not d.dirty() and d.head() == marker['audit'], 'adoption verification checkout changed')
    scope = d.load('scope')
    require((scope['scope'],scope['base']) == (active['scope'],active['base']), 'adoption scope changed')
    d.require_canonical_plan(marker['approved'])
    patch = ledger.patch_summary(d, active['base'], d.head(), set(active['patch']['excludes']))
    require(patch['sha256'] == active['patch']['sha256'] and patch['paths'] == active['patch']['paths'],
            'adoption patch changed after preview')
    paths = set(patch['paths'])
    require(paths and not any(d.protected(p) for p in paths), 'empty adoption patch or protected-path changes')
    return scope, paths


def _recheck_completed(d, marker):
    if not marker.get('recheck') or d.file_for('adoption-recheck').exists():
        return
    require(d.head() == marker['audit'] and not d.dirty(), 'adoption recheck checkout changed')
    plan = Path(d.load('plan'))
    checked = {}
    for pending in marker['recheck']:
        paths = set(pending['paths'])
        require(paths and not any(d.protected(p) for p in paths), 'invalid adopted module verification scope')
        checked[pending['scope']] = d.verify(paths, base=pending['base'],
                                              pathspec=ledger.pathspec(ledger.review_exclusions(plan)))
        require(d.head() == marker['audit'] and not d.dirty(), 'adoption recheck modified the checkout')
    d.store('adoption-recheck', {'head': marker['audit'], 'checks': checked})

def _needs_evidence(selected):
    return selected['scope'] != 'final-plan' and (
        not (selected.get('verification') or {}).get('evidence') or selected.get('needs_simplify')
    )

def receipt_blocker_matches(blocker, error, artifacts):
    """Bind a modern evidence rejection to the failing gate's own diagnostic."""
    detail = f"; stage=adoption_verified; module={blocker.get('module')}; attempt={blocker.get('attempt')};"
    diagnostic = f"; diagnostics={artifacts / 'execute-plan-stage-blocker.json'}"
    return (blocker.get('status') == 'blocked' and blocker.get('category') == 'missing_input'
            and type(blocker.get('attempt')) is int and isinstance(error, str)
            and detail in error and diagnostic in error)


def receipt_rejection(artifacts, node, error, terminal):
    """Recognize a driver rejection, not an environment failure or an unanswered decision."""
    if node != 'adoption_verified':
        return None
    blocker = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    if blocker is not None:
        if (isinstance(blocker, dict) and blocker.get('stage') == 'adoption_verified'
                and blocker.get('resume_from') == 'adoption_evidence'
                and receipt_blocker_matches(blocker, error, artifacts)):
            return {'reason': blocker['reason'], 'blocker': blocker}
        return None
    if legacy_receipt_rejected(node, error, terminal):
        return {'reason': error, 'blocker': None}
    return None


def legacy_receipt_rejected(node, error, terminal):
    """Recognize the semantic errors from 0.11.1, which did not write a blocker."""
    if node != 'adoption_verified' or not isinstance(terminal, dict) or not isinstance(error, str):
        return False
    nodes = terminal.get('nodes')
    if not isinstance(nodes, list) or not all(isinstance(entry, dict) for entry in nodes):
        return False
    return (any(n.get('node_id') == 'adoption_evidence' and n.get('state') == 'completed' for n in nodes)
            and any(n.get('node_id') == node and n.get('state') == 'failed'
                    and n.get('failure_kind') == 'exec_failed' for n in nodes)
            and bool(re.search(r'(?:existing_tests_inspected|tests_reused_unchanged|tests_added_or_changed) path |'
                               r'code files changed while claiming behavior_change=false|behavior_change=true requires |'
                               r'verification_evidence (?:missing active plan unit|must be a list)', error)))


def inspect_evidence_switch(d, artifacts, diagnosis, *, retry=None):
    """Replay only the committed adoption, allowing one fresh receipt after rejection."""
    if diagnosis.get('stuck_node') not in ('adoption_evidence', 'adoption_verified'):
        return None
    spent = lr.read_artifact(artifacts, 'adoption-evidence-retry', required=False)
    carried = None
    if spent is not None:
        # A second rejection spends the retry. A retry collector that failed before producing a
        # receipt (quota, adapter, disconnect) may switch routes, carrying the same retry forward.
        require(diagnosis['stuck_node'] == 'adoption_evidence' and retry is None,
                'adoption evidence receipt retry already used; inspect the last blocker')
        carried = spent.get('reason') if isinstance(spent, dict) else None
        require(isinstance(carried, str) and ve.adoption_retry_diagnostics(carried) == spent,
                'adoption evidence retry record cannot be carried to another route')
    if diagnosis['stuck_node'] == 'adoption_verified' and retry is None:
        return None
    require(retry is not None or diagnosis.get('category') in ('quota_exhausted', 'adapter_unavailable', 'transient_disconnect'),
            'adoption evidence failure needs inspection before switching providers')
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    if carried is not None and (sw := lr.read_artifact(artifacts, 'switch', required=False)) is not None:
        received = _retry_receipt_file(gitdir, sw['switch_id'])
        require(not received.exists(), 'adoption evidence retry already delivered a receipt')
    marker = lr.read_artifact(artifacts, 'adoption')
    intent = lr.read_artifact(artifacts, 'adoption-commit')
    require(marker.get('active') and not marker['final_clean'] and _needs_evidence(marker['active'])
            and not any(lr.read_artifact(artifacts, key, required=False) is not None for key in (
                'adoption-verified', 'verified', 'impl-verified', 'recovery', 'stage-resume')),
            'adoption evidence switch requires an unfinished evidence checkpoint')
    blocker = lr.read_artifact(artifacts, 'stage-blocker', required=False)
    require((retry is not None and blocker == retry['blocker']) or blocker is None,
            'resolve the active stage blocker before switching adoption evidence')
    if blocker is not None:
        observed = blocker.get('observed_git', {})
        checked = blocker.get('checked_adoption')
        checkpoint = {'id': marker['id'], 'audit': marker['audit'], 'scope': marker['active']['scope'],
                      'base': marker['active']['base']}
        # A secondary Git observation can fail after the driver checked the exact audit and patch.
        # Revalidate that same checkpoint below; never substitute it for a known different/dirty checkout.
        observation_failed = (observed.get('head') == 'unknown' and observed.get('dirty') is None
                              and observed.get('inspection_error') and checked == checkpoint)
        require(blocker.get('module') == checkpoint['scope'] and observed.get('base') == checkpoint['base']
                and (observation_failed or (observed.get('head') == checkpoint['audit'] and observed.get('dirty') is False)),
                'evidence rejection no longer matches the adoption')
    from adoption_launch import inspect_record
    record = inspect_record(gitdir)
    require(record is not None and record['id'] == marker['id'], 'missing original adoption authorization')
    validate_seeded(d, marker, record=record, intent=intent)
    _verify_scope(d, marker, marker['active'])
    boundary = {k: lr.read_artifact(artifacts, k, required=(k != 'skipped'))
                for k in ('partition', 'completed', 'skipped', 'scope', 'modules-state')}
    ctx = record['context']
    require(boundary['completed'] == ctx['completed'] and (boundary['skipped'] or {}) == ctx['skipped']
            and boundary['partition']['modules'] == ctx['partition']['modules']
            and boundary['partition']['partition_sha'] == marker['audit'], 'adoption prefix changed before evidence recovery')
    receipt_retry = retry['reason'] if retry else carried
    return {'marker': marker, 'intent': intent, 'record_digest': record['digest'],
            'boundary': boundary, **({'receipt_retry': receipt_retry} if receipt_retry else {})}


def evidence_switch_stage(checkpoint, pending, scope, limit):
    active = checkpoint['marker']['active']
    require(pending and pending[0] == active['scope'], 'adoption evidence scope differs from the active module')
    remaining = pending[1:]
    required = ['adoption_evidence', 'code_review', 'fix_code', 'final_review']
    if active.get('needs_simplify'):
        required.append('simplify')
    if remaining:
        required.append('implement')
    used = active['used_rounds']
    iterations = limit - used + lr.has_seeded_fix(active)
    require(iterations >= 1, 'adopted review round budget is exhausted')
    return dict(resume_mode='switch_adoption_evidence', first_unfinished_stage='adoption_evidence',
                adoption_resume=checkpoint, active_scope=active['scope'], base_sha=active['base'],
                required_stages=required, remaining_modules=remaining, used_rounds=used,
                current_budget=limit, remaining_rounds=iterations, scope_ctx=scope)

def seed_evidence_switch(d, gitdir, checkpoint):
    from adoption_launch import inspect_record
    auth = inspect_record(gitdir)
    require(auth is not None and auth['digest'] == checkpoint['record_digest'], 'original adoption authorization changed')
    marker, intent = checkpoint['marker'], checkpoint['intent']
    validate_seeded(d, marker, record=auth, intent=intent)
    d.store('adoption-commit', intent)
    d.store('adoption', marker)
    if checkpoint.get('receipt_retry'):
        d.store('adoption-evidence-retry', ve.adoption_retry_diagnostics(checkpoint['receipt_retry']))


def validate_resumed_evidence(d, marker):
    from adoption_launch import inspect_record
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    sw = d.load('switch')
    path = lr.no_symlink_components(gitdir, Path(lr.SWITCH_DIR_NAME) / sw['switch_id'] / 'record.json')
    stored = lr.read_json_file(path)
    checkpoint = stored['adoption_resume']
    auth = inspect_record(gitdir)
    require(auth is not None and auth['digest'] == checkpoint['record_digest']
            and marker == checkpoint['marker'] and d.load('adoption-commit') == checkpoint['intent'],
            'switched adoption checkpoint changed')
    retry = sb.optional_artifact(d, 'adoption-evidence-retry')
    expected = ve.adoption_retry_diagnostics(checkpoint.get('receipt_retry'))
    require(retry == expected, 'switched adoption evidence retry differs from authorization')
    validate_seeded(d, marker, record=auth, intent=checkpoint['intent'])
    return stored if expected is not None else None


def _retry_receipt_file(gitdir, switch_id):
    require(isinstance(switch_id, str) and lr.CHILD_ID_RE.fullmatch(switch_id), 'invalid adoption retry switch')
    return lr.no_symlink_components(gitdir, Path(lr.SWITCH_DIR_NAME) / switch_id / 'retry-receipt.json')


def _check_retry_owner(d, marker, *, raw_receipt=None):
    """Use the linked-run claim as the handoff: only the leaf may deliver a receipt."""
    switch_input = os.environ.get('INPUTS_SWITCH')
    if not d.file_for('switch').exists():
        require(not switch_input and not d.file_for('adoption-evidence-retry').exists(),
                'missing adoption retry switch authorization')
        return None
    gitdir = Path(d.git('rev-parse', '--absolute-git-dir')).resolve()
    sw = d.load('switch')
    require(not switch_input or switch_input == sw['switch_id'], 'adoption retry differs from workflow switch input')
    run = run_identity(d)
    require(d.load('run') == run, 'adoption retry run marker does not match this artifact directory')
    run_id = run['run_id']
    with lr.child_run_lock(d, gitdir):
        stored = validate_resumed_evidence(d, marker)
        if stored is None:
            return
        received = _retry_receipt_file(gitdir, sw['switch_id'])
        parent_claim = lr.read_json_file(lr.parent_claim_path(gitdir, lr.SWITCH_DIR_NAME, stored['parent_run_id']),
                                         label='adoption retry parent claim')
        require(isinstance(parent_claim, dict) and parent_claim.get('switch_id') == sw['switch_id']
                and parent_claim.get('token') == stored['token'], 'adoption retry parent claim changed')
        incoming = lr.read_json_file(received.parent / 'claimed-run.json', label='adoption retry intake claim')
        require(incoming == run, 'adoption evidence retry intake belongs to a different run or artifact directory')
        lr.require_unclaimed(gitdir, run_id)
        if raw_receipt is not None:
            data = raw_receipt if isinstance(raw_receipt, str) else json.dumps(raw_receipt, sort_keys=True)
            receipt = {'run_id': run_id, 'digest': hashlib.sha256(data.encode()).hexdigest()}
            prior = lr.read_json_file(received, required=False, label='adoption retry receipt')
            if prior is None:
                from provider_routing import require_adoption_collector_route
                require_adoption_collector_route(run_id, stored['resolved_route'])
                lr.publish_claim(received, json.dumps(receipt).encode(),
                                 already_claimed_message='adoption evidence retry already delivered a receipt')
            else:
                require(prior == receipt, 'adoption evidence retry already delivered a different receipt')


def verification_route(d):
    d.require_branch()
    marker = d.load('adoption')
    selected = marker['active']
    if not selected or marker['final_clean']:
        return 'checks'
    _verify_scope(d, marker, selected)
    if _needs_evidence(selected):
        _check_retry_owner(d, marker)
        return 'evidence'
    return 'checks'

def verify(d, raw_receipt=None):
    """Run normal mandatory verification on imported code without asking an implementer to replay it."""
    d.require_branch()
    marker = d.load('adoption')
    active = marker['active']
    _recheck_completed(d, marker)
    if not active or marker['final_clean']:
        return 'skip'
    ctx, paths = _verify_scope(d, marker, active)
    scope, base, audit = ctx['scope'], ctx['base'], marker['audit']
    if d.file_for('adoption-verified').exists():
        require(d.load('adoption-verified') == [scope, base, audit], 'adoption verification changed')
        return 'verified'
    existing = active.get('verification')
    structured = skills = handoff = receipt = None
    expects_evidence = _needs_evidence(active)
    require(expects_evidence == (raw_receipt is not None), 'adoption needs a current evidence receipt before verification')
    if expects_evidence:
        sb.check_blocking_before_stage(d, ctx, stage_prefix='adoption_verified')
        _check_retry_owner(d, marker, raw_receipt=raw_receipt)

        def reject_content(reason, rejected):
            attempted = d.file_for('adoption-evidence-retry').exists()
            sb.fail_stage(d, prefix='adoption evidence receipt rejected', stage='adoption_verified',
                          module=scope, base=base, category='missing_input', reason=reason,
                          raw_receipt=rejected, retryable=False, optional_evidence_file=True,
                          checked_adoption={'id': marker['id'], 'audit': audit, 'scope': scope, 'base': base},
                          resume_from='unknown_state' if attempted else 'adoption_evidence',
                          unblock_condition=(
                              'The one evidence retry is exhausted; inspect the last receipt and audit.' if attempted else
                              'Collect fresh evidence once: resume-stage --from adoption_evidence --run RUN_ID '
                              'or use switch-context to choose a different model. Do not resume the rejected receipt.'))

        receipt, skills, handoff = d.stg._work_receipt(d, raw_receipt, scope, base, audit,
                                                       'modules.adoption_verified', None, reject_content=reject_content)
        try:
            structured = d.stg._validate_module_evidence(d, ctx, receipt, base, audit)
            if handoff:
                handoff = sg.handoff(d, receipt, scope, base, audit)
        except ve.EvidenceInspectionError:
            raise  # An unavailable Git inspection is not a rejected model receipt.
        except ValueError as exc:
            reject_content(str(exc), receipt)
    if not existing or expects_evidence:
        stage = 'final_review.adoption_verified' if scope == 'final-plan' else 'modules.adoption_verified'
        d.sd.check_blocking_before_stage(d, ctx, stage_prefix=stage)
        try:
            ran = d.verify(paths)
        except (OSError, subprocess.CalledProcessError) as exc:
            d.stg.record_verify_exception(d, exc, stage=stage, module=scope, base=base)
            raise
        _verify_scope(d, marker, active)
        reported = receipt['verification'] if receipt else 'Destination checks rerun; source receipts are historical.'
        existing = pm.verification_record(ran, reported, evidence=structured)
    d.store('verification', {**existing, 'scope':scope, 'base':base, 'sha':audit})
    if scope != 'final-plan':
        d.store('implemented', [scope, skills or active.get('skills', [])])
    if active.get('needs_simplify'):
        d.store('impl-handoff', {**handoff, 'pending_receipt': receipt, 'pending_head': audit})
        d.store('impl-verified', [scope, base, audit])
    else:
        d.store('verified', [scope, base, audit])
    if lr.has_seeded_fix(active):
        report = active['fix_report']
        d.validate_report(report)
        d.store('fix-receipt', dict(scope=scope, base=base, sha=audit, report=report))
    d.store('adoption-verified', [scope, base, audit])
    return 'verified'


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
