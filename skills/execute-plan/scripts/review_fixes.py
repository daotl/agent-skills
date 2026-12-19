"""One stopped module review may supply edits, never a passing review."""
import argparse
import base64
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys

import acceptance_cli as cli
from acceptance_cli import require
import linked_run as lr
import workflow_config as wc

PEER_FAILURES = ('transport_unavailable', 'preflight_unavailable', 'quota_exhausted', 'timeout', 'auth_failed')
PEER_PREREQUISITES = ([], ['external_peer.preflight'], ['external_peer.availability'])
STATUS = dict(decision='authorized_for_fixes_only', coverage='incomplete', next='fix_code', advance_allowed=False)
UNSUPPORTED = 'unsupported runtime: review-fixes v1 requires a new pinned workflow; do not patch a live snapshot'


def resolve(run_id):
    run, record, _, gitdir, _, _, artifacts, inputs, runtime = cli.resolve_failed_run(
        run_id, failed_message='review-fixes requires a failed module review',
        missing_marker_message=UNSUPPORTED, check_runtime=lr.resolve_parent_runtime)
    home, kind, child = runtime
    require((home / 'scripts/review_fixes.py').is_file() and
            'authorized_for_fixes_only' in (home / 'assets' / wc.WORKFLOW_SUBPATH).read_text(), UNSUPPORTED)
    root, _, parent = lr.validate_parent_chain(gitdir, home, artifacts, kind, child, run_id)
    lr.require_unclaimed(gitdir, run_id)
    first = record['first_failed_node']
    require(first in ('modules.review_code.code_receipt', 'continued_module_review.code_receipt'),
            'expected a stopped module code_receipt, not a plan, verification or final gate')
    failed = [n for n in record['nodes'] if n['state'] == 'failed']
    nodes = {n['node_id']: n for n in failed}
    parents = first.split('.')[:-1]
    ancestors = {'.'.join(parents[:i+1]) for i in range(len(parents))}
    require(len(failed) == len(nodes) and set(nodes) == ancestors | {first}
            and all(nodes[k]['failure_kind'] == 'child_failed' for k in ancestors), 'ambiguous review failure')
    error = nodes[first]['error']
    require('; recovery: ' in error and 'execute-plan-recovery.json; inspect the receipt' in error,
            'expected a semantic receipt failure with saved recovery evidence')
    completed = run['completed_at']
    datetime.fromisoformat(completed)
    rounds = [tuple(p['iteration'] for p in entry['loop_group_path']) for entry in run['loop_rounds']
              if [p['groupId'] for p in entry['loop_group_path']] == parents]
    require(rounds and all(type(i) is int and i > 0 for r in rounds for i in r), 'missing module review iteration')
    current = max(rounds)
    limit = wc.read_pinned_limit(home / 'assets', parents[-1])
    require(current[-1] <= limit, 'review budget exhausted')
    attempt = dict(run_id=run_id, root_run_id=root, parent_sha256=fingerprint(parent), node=first,
                   completed_at=completed, terminal_sha256=fingerprint(record), round=current[-1], limit=limit)
    return home, artifacts, inputs, attempt


def read_receipt(d, path):
    message = 'expected a regular replacement receipt, not a symlink or directory'
    require(path.is_file() and not path.is_symlink(), message)
    stream, _ = d._open_regular_nofollow(path, message)
    with stream:
        return stream.read().decode()


def pinned(d, args):
    with d.review_writer():
        home, artifacts, inputs, attempt = resolve(args.run)
        require(home == d.HOME and artifacts == d.file_for('run').parent and inputs['rev'] == os.environ['INPUTS_REV'],
                'pinned run changed')
        if args.command == 'review-fix-context':
            path = Path(args.receipt).absolute()
            raw = read_receipt(d, path)
            ctx = context(d, attempt, raw)
            token = base64.urlsafe_b64encode(json.dumps([str(path), ctx['token']]).encode()).decode()
            return dict(ctx, token=token, risk='No independent coverage. Only one fix cycle; no advancement.')
        try:
            filename, token = json.loads(base64.urlsafe_b64decode(args.context))
            require(isinstance(filename, str) and Path(filename).is_absolute() and isinstance(token, str),
                    'invalid authorization context')
        except (ValueError, TypeError) as exc:
            raise ValueError('invalid authorization context') from exc
        raw = read_receipt(d, Path(filename))
        return authorize(d, attempt, raw, token, args.reason, args.authorized_by, args.executed_by)


def dispatch(command, *argv):
    parser = argparse.ArgumentParser(prog=command, allow_abbrev=False)
    parser.add_argument('--run', required=True)
    inspect = command == 'review-fix-context'
    if inspect:
        parser.add_argument('--receipt', required=True)
    else:
        parser.add_argument('--context', required=True)
        cli.decision_options(parser, required=True, authorized_help='human authorizing this exact fix cycle')
    args = parser.parse_args(argv)
    args.command = command
    try:
        cli.validate_run_uuid(args.run)
        if not inspect:
            cli.actors(args)
        home, artifacts, inputs, _ = resolve(args.run)
        env = dict(os.environ, ARTIFACTS_DIR=str(artifacts), INPUTS_HOME=str(home), INPUTS_PLAN=inputs['plan'],
                   INPUTS_REV=inputs['rev'], GIT_OPTIONAL_LOCKS='0')
        invoke = '''import argparse, json, sys, subprocess
sys.path.insert(0, sys.argv[1])
import execute_plan as d
try:
    print(json.dumps(d.rf.pinned(d, argparse.Namespace(**json.load(sys.stdin)))))
except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
    sys.exit(str(exc))
'''
        proc = subprocess.run([sys.executable, '-IB', '-c', invoke, str(home / 'scripts')],
                              env=env, text=True, capture_output=True, input=json.dumps(vars(args)))
        require(proc.returncode == 0, proc.stderr.strip() or UNSUPPORTED)
        return json.loads(proc.stdout)
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        if inspect:
            return dict(eligible=False, reasons=[str(exc)])
        raise ValueError(str(exc)) from exc


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, allow_nan=False).encode())


def decision_key(record):
    generation = (record or {}).get('generation')
    if isinstance(generation, str) and re.fullmatch('[0-9a-f]{32}', generation):
        return 'review-fixes-' + generation


def active(d):
    if d.pending_review('code'):
        key = decision_key(d.load('recovery'))
        if key and d.file_for(key).exists():
            if d.file_for('replacement').exists() and d.load('replacement').get('supersedes') == key:
                return None
            return key


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), 'duplicate JSON field in replacement')
    return result


def validate(d, report, token):
    fields = {'summary', 'skills', 'findings', 'coverage_complete', 'blockers', 'decisions', 'missing_tasks',
              'prerequisites', 'artifact_failure', 'external_review', 'local_evidence'}
    require(isinstance(report, dict) and fields <= report.keys() <= fields | {'role_routes'},
            'expected normalized review-fixes v1 receipt with local_evidence, not a raw CE report')
    d.used(report)
    if 'role_routes' in report:
        d.validate_role_routes(report['role_routes'])
    ext = d.validate_external_review_shape(report['external_review'])
    require(ext and ext['status'] == 'failed' and ext.get('failure_reason', '').strip()
            and ext.get('failure_class') in PEER_FAILURES
            and ext.get('message_chunks') == 0 and not ext.get('permission_category')
            and not ext.get('acp_outcome') and ext.get('acpx_exit') is None,
            'only classified zero-content peer availability/preflight failures are eligible')
    d.pr.validate_switched_external_review(d, ext)
    require(report['coverage_complete'] is False and report['artifact_failure'] is None
            and report['decisions'] == [] and report['blockers'] in ([], ['external_peer'])
            and report['missing_tasks'] == ['external_peer']
            and report['prerequisites'] in PEER_PREREQUISITES,
            'resolve all non-peer gaps, decisions and artifact failures first')
    local = report['local_evidence']
    require(isinstance(local, dict) and set(local) == {'recovery_token', 'required_roles', 'completed_roles',
                                                       'validated', 'severities'} and local['recovery_token'] == token,
            'missing or stale local evidence; capture recovery-context before re-review')
    roles = local['required_roles']
    require(d._valid_missing_reviewers(roles) and 'external_peer' not in roles
            and roles == local['completed_roles'] and local['validated'] is True,
            'complete and validate every required local role first')
    items, levels = report['findings'], local['severities']
    require(isinstance(report['summary'], str) and report['summary'].strip() and isinstance(items, list) and items
            and all(isinstance(x, str) and x.strip() for x in items) and isinstance(levels, list)
            and len(levels) == len(items) and all(s in ('P0', 'P1', 'P2', 'P3') for s in levels),
            'need actionable validated findings with matching P0–P3 severities')
    return dict(counts=dict(Counter(levels)), titles=items, peer=ext, missing_tasks=report['missing_tasks'],
                prerequisites=report['prerequisites'], completed_roles=roles)


def validate_coverage(d, rec, patch, completed):
    """Selective retries narrow the missing list, not the required roster."""
    from provider_inspect import _partial_matches_stage_target
    roles = set(completed)
    partials = [d.load('partial-review')] if d.file_for('partial-review').exists() else []
    if d.file_for('switch-evidence').exists():
        partials.append(d.load('switch-evidence').get('partial_review'))
    for prior in [rec, *(entry['recovery'] for entry in rec.get('history', []))]:
        require(prior['scope'] == rec['scope'] and prior['sha'] == rec['sha'], 'inconsistent recovery history')
        partials.append(prior.get('partial_review'))
        report = prior.get('report') or {}
        require(isinstance(report, dict) and report.get('decisions', []) == []
                and report.get('prerequisites', []) in PEER_PREREQUISITES,
                'resolve original decisions and non-peer prerequisites first')
        failure = report.get('artifact_failure')
        if failure is None:
            failure = {}
        else:
            require(isinstance(failure, dict) and failure.get('failure_class') in
                    ('artifact_write_denied', 'artifact_incomplete'), 'invalid original artifact failure')
        blockers = report.get('blockers', [])
        allowed = {'external_peer'}
        if failure:
            allowed.add(failure['failure_class'])
        require(isinstance(blockers, list) and all(isinstance(b, str) and b in allowed for b in blockers),
                'unclassified original blocker; obtain a complete review')
        peer = d.validate_external_review_shape(report.get('external_review'))
        if peer and peer['status'] in ('failed', 'local_fallback'):
            require(peer.get('failure_class') in PEER_FAILURES and not peer.get('permission_category'),
                    'original peer failure is not a classified availability issue')
        for missing in (failure.get('missing_reviewers', []), report.get('missing_tasks', [])):
            require(isinstance(missing, list) and all(r == 'external_peer' or r in roles for r in missing),
                    'local evidence must cover previously missing reviewers and tasks')
    for partial in partials:
        if not _partial_matches_stage_target(partial, 'code', patch['scope'], patch['base'],
                                             rec['sha'], patch['patch_sha256']):
            continue
        policy = partial.get('review_policy') or {}
        require(isinstance(policy, dict) and not policy.get('require_independent_peer'),
                'independent peer required by recorded policy')
        roster = partial.get('roster', [])
        entries = partial.get('roles', [])
        require(isinstance(roster, list) and isinstance(entries, list)
                and all(isinstance(e, dict) for e in entries)
                and all(r == 'external_peer' or r in roles for r in [*roster, *(e.get('role') for e in entries)]),
                'local evidence omits recorded reviewers')


def context(d, attempt, raw, *, replay=None):
    require(d.pending_review('code'), 'no stopped code review')
    rec, run = d.load('recovery'), d.load('run')
    scope, sha = rec['scope'], rec['sha']
    module, base = scope['scope'], scope['base']
    require(decision_key(rec) and module != 'final-plan' and run['run_id'] == attempt['run_id'],
            'not a matching stopped module review')
    require(not d.file_for('replacement').exists(), 'a full replacement already exists')
    require(not rec.get('retired_fix'), 'fix-only grant retired; supply a complete review')
    if replay is None and (key := active(d)):
        saved = d.load(key)
        require(saved['raw'] == raw and saved['context']['attempt'] == attempt,
                'a different fix-only grant already exists for this review')
    prior = rec.get('report')
    require(isinstance(prior, dict) and not prior.get('decisions'), 'resolve original decisions or invalid evidence first')
    if replay is None and not active(d):
        require(not any(d.file_for(k).exists() for k in ('stage-blocker', 'stage-resume', 'fix-receipt')),
                'resolve pending stage blockers or fix work first')
    require(d.load('verified') == [module, base, sha] and d.pm.saved_verification(d.load('verification'), module, base, sha),
            'missing current successful verification')
    token = d.recovery_context(allow_code_fixes=replay is not None)
    patch = d.verified_review_patch_metadata()
    report = json.loads(raw, object_pairs_hook=unique_fields)
    details = validate(d, report, token)
    validate_coverage(d, rec, patch, details['completed_roles'])
    policy = Path(d.CE_CONFIG)
    require(not policy.is_symlink() and not policy.parent.is_symlink(), 'unsafe peer policy path')
    require(not (d.pr._read_ce_peer_config() or {}).get('require_independent_peer'), 'independent peer required by policy')
    keys = ('run', 'partition', 'scope', 'verification', 'verified', 'recovery', 'review-patch',
            'switch', 'jump', 'continuation', 'completed', 'skipped', 'simplify', 'impl-handoff',
            'partial-review', 'switch-evidence')
    artifacts = {k: digest(d.file_for(k).read_bytes()) for k in keys if d.file_for(k).exists()}
    policy_hash = fingerprint([d.config(), d.stage('fix'), d.stage('code_review'),
                               policy.read_text() if policy.exists() else None,
                               digest((d.WORKFLOWS / wc.WORKFLOW_SUBPATH).read_bytes())])
    clean = replay['worktree'] if replay is not None and d.dirty() else d.sd.worktree_digest(d)
    data = dict(eligible=True, proposed_decision=STATUS['decision'], coverage='incomplete', advance_allowed=False,
                next='fix_code', attempt=attempt, module=module, base=base, head=sha, plan_revision=run['rev'],
                worktree=clean, artifacts=artifacts, patch_sha256=patch['patch_sha256'],
                replacement_sha256=digest(raw.encode()), policy=policy_hash,
                remaining_rounds=attempt['limit'] - attempt['round'],
                next_review='full cumulative review of new HEAD; peer coverage remains outstanding', **details)
    return dict(data, token=fingerprint(data))


def authorize(d, attempt, raw, token, reason, human, agent):
    # Caller holds the run writer lock through Archon revalidation and atomic publication.
    require(reason.strip(), 'nonempty reason required')
    require(not d.file_for('stage-blocker').exists() and not d.file_for('stage-resume').exists(),
            'resolve the current stage blocker first')
    ctx = context(d, attempt, raw)
    require(ctx['token'] == token, 'stale context; inspect review-fix-context again')
    key = decision_key(d.load('recovery'))
    audit = dict(reason=reason, authorized_by=human, executed_by=agent)
    if d.file_for(key).exists():
        prior = d.load(key)
        require(prior['context'] == ctx and prior['audit'] == audit and prior['raw'] == raw,
                'different authorization already recorded')
    else:
        d.store(key, dict(context=ctx, audit=audit, raw=raw, original=d.file_for('recovery').read_bytes().decode(),
                          timestamp=datetime.now(timezone.utc).isoformat(), **STATUS))
    return STATUS


def replay(d, *, edits=False):
    key = active(d)
    decision = d.load(key)
    ctx, raw = decision['context'], decision['raw']
    require(all(decision.get(k) == v for k, v in STATUS.items())
            and digest(decision['original'].encode()) == ctx['artifacts']['recovery'], 'invalid fix-only decision')
    require(context(d, ctx['attempt'], raw, replay=ctx if edits else None) == ctx,
            'review-fixes decision no longer matches stopped evidence')
    if d.dirty():
        require(edits and d.file_for(key + '-started').exists() and d.load(key + '-started') == {'token': ctx['token']},
                'unexpected edits before fix dispatch')
        if d.file_for(key + '-output').exists():
            output = d.load(key + '-output')
            require(output['digest'] == d.sd.worktree_digest(d) or (output.get('tree') == d.git('write-tree')
                    and not d.git('diff', '--name-only') and not d.git('ls-files', '--others', '--exclude-standard')),
                    'fix output changed')
    return dict(json.loads(raw), _recovery_token=ctx['token'], _fix_authorization=STATUS.copy())


def status(exists, key):
    if not key:
        return None
    if exists(key + '-output'):
        return dict(STATUS, phase='sealed', next='verify_and_commit')
    if exists(key + '-delivery'):
        return dict(STATUS, phase='delivered', next='check_fix')
    if exists(key + '-started'):
        return dict(STATUS, phase='started', next='inspect_fixer')
    return dict(STATUS, phase='ready')


def ready(d):
    """Reading the prompt does not consume a dispatch. Only the fixer can start edits."""
    key = active(d)
    require(key and not d.file_for(key + '-started').exists(),
            'fixer already started; reconcile its output or supply a fresh full review')
    require(not d.dirty(), 'checkout changed before fix dispatch')
    return d._matching_fix_receipt()['report']


def instructions(d):
    token = ready(d)['_recovery_token']
    # Agent shells need not inherit Archon's bash-node environment.
    command = shlex.join(['env', f'ARTIFACTS_DIR={d.file_for("run").parent.resolve()}',
                          f'INPUTS_REV={os.environ["INPUTS_REV"]}', 'python3', str(d.HOME / 'scripts/execute_plan.py')])
    return (f'\nFix-only authorization. Before editing run `{command} start-fix-edits {token}` exactly once. '
            f'After all edits and checks, run `{command} capture-fix-edits {token}` and start evidence with '
            'the returned digest followed by a space and your test evidence. Do not edit after capture. '
            'If either command fails, stop and report a blocker; do not proceed or claim completion.')


def start(d, token):
    with d.review_writer():
        report = ready(d)
        require(report['_recovery_token'] == token and not d.file_for('stage-blocker').exists(),
                'blocked or stale fix-only dispatch')
        d.store(active(d) + '-started', dict(token=token))


def capture(d, token):
    """Capture output in the fixer step, before Archon delivers or retries check-fix."""
    with d.review_writer():
        key = active(d)
        require(key and d.file_for(key + '-started').exists() and d.load(key + '-started') == {'token': token},
                'no matching fix-only dispatch')
        saved = d._matching_fix_receipt()
        require(saved['report']['_recovery_token'] == token and d.dirty() and not d.git('diff', '--cached', '--name-only'),
                'expected unstaged edits from this fixer')
        delivery = d.sd.worktree_digest(d)
        if d.file_for(key + '-delivery').exists():
            require(d.load(key + '-delivery') == {'digest': delivery}, 'delivered fix changed')
        else:
            d.store(key + '-delivery', dict(digest=delivery))
        return delivery


def seal(d, evidence):
    key = active(d)
    d._matching_fix_receipt()
    require(d.file_for(key + '-delivery').exists(), 'missing fixer delivery; inspect before resuming')
    delivery = d.load(key + '-delivery')['digest']
    require(delivery == d.sd.worktree_digest(d) and evidence.strip().startswith(delivery + ' '),
            'fix response or checkout differs from delivered edits')
    result = dict(digest=delivery, evidence=evidence.strip())
    if d.file_for(key + '-output').exists():
        require(result.items() <= d.load(key + '-output').items(), 'fix output changed')
    else:
        d.store(key + '-output', result)


def retire_checkpoint(d, key):
    """Called only under the writer lock after strict clean-checkout validation."""
    if not d.file_for('fix-receipt').exists():
        return
    saved = d.load('fix-receipt')
    if saved.get('report', {}).get('_recovery_token') != d.load(key)['context']['token']:
        return
    if d.file_for('stage-resume').exists():
        cp = d.load('stage-resume')
        require(cp.get('target') == 'fix_code' and cp.get('module') == saved['scope']
                and cp.get('base') == saved['base'] and cp.get('head') == saved['sha'],
                'unrelated resume checkpoint; inspect stage-status')
        d.file_for('stage-resume').unlink()
    d.file_for('fix-receipt').unlink()


def has_output(d):
    key = active(d)
    return (key and d.file_for(key + '-output').exists() and not d._has_pending_code_commit()
            and d.head() == d.load('recovery')['sha'])


def checked_output(d):
    require(d.dirty(), 'saved fixer edits missing; restore the exact checked output')
    if d.sd.matching_stage_resume(d, d.load('scope'), 'fix_code') is None:
        d.sd.check_blocking_before_stage(d, d.load('scope'), stage_prefix='fix_code')
    return d._matching_fix_receipt()


def resume_output(d):
    # Never ask a second fixer to recreate work already delivered by check-fix.
    with d.review_writer():
        saved = checked_output(d)
        evidence = d.load(active(d) + '-output')['evidence']
        return d.finish('code', saved['sha'], saved['report'], evidence)


def verified_tree(d, candidate):
    key = active(d) + '-output'
    output = d.load(key)
    require(output.get('tree', candidate) == candidate and (output.get('tree') == candidate
            or output['digest'] == d.sd.worktree_digest(d)), 'verified candidate changed')
    d.store(key, dict(output, tree=candidate))


def journal(d, evidence):
    key = active(d)
    decision = d.load(key)
    require(d.file_for(key + '-output').exists() and evidence and d.load(key + '-output')['evidence'] == evidence.strip(),
            'missing matching checked fixer output')
    ctx = decision['context']
    return ('authorized_for_fixes_only; coverage: incomplete; next: fix_code; advance_allowed: false\n\n'
            + json.dumps(dict(decision['audit'], attempt=ctx['attempt'], replacement=ctx['replacement_sha256'],
                              peer=ctx['peer']), ensure_ascii=False) + '\n\n')
