"""One stopped module review may supply edits, never a passing review."""
import argparse
import base64
from collections import Counter
from contextlib import nullcontext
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
import ce_delivery as cd
import linked_run as lr
import workflow_config as wc

PEER_FAILURES = ('transport_unavailable', 'preflight_unavailable', 'quota_exhausted', 'timeout', 'auth_failed')
PEER_PREREQUISITES = ([], ['external_peer.preflight'], ['external_peer.availability'])
STATUS = dict(decision='authorized_for_fixes_only', coverage='incomplete', next='fix_code', advance_allowed=False)
UNSUPPORTED = 'unsupported runtime: review-fixes v1 requires a new pinned workflow; do not patch a live snapshot'
# 0.10.0 (8b561dc) ships review_fixes.py and the workflow marker but predates CE review.json digest binding.
UNSUPPORTED_PINNED = ('unsupported pinned runtime {}: this snapshot predates CE-bound fix-only authorization '
                      'and cannot validate the current receipt. Keep the run stopped. Resolve prerequisites, '
                      'capture recovery-context with the pinned driver, obtain a complete replacement review '
                      'and submit it with supply-review, then resume the same run. '
                      'Do not edit the snapshot or recovery JSON.')


MISSING_REPLACEMENT = 'blocked review: inspect recovery artifact and supply a fresh review'
RETRY_GROUPS = {
    'modules.implementation_route': 'modules.review_code',
    'modules.review_code.code_sha': 'modules.review_code',
    'continued_module_review.code_sha': 'continued_module_review',
}


def original_stop(artifacts, group, entries):
    """A retry is not itself a review. Require the original failed receipt in this round."""
    require(len(entries) == 1, 'ambiguous original module review round')
    recovery = lr.read_artifact(artifacts, 'recovery')
    original = (recovery.get('history') or [{'recovery': recovery}])[0]['recovery']
    require(original.get('kind') == 'code' and original.get('sha') == recovery.get('sha')
            and original.get('scope') == recovery.get('scope') and decision_key(original),
            'missing original module review evidence')
    nodes = entries[0].get('nodes', [])
    receipts = [n for n in nodes if n['node_id'] == group + '.code_receipt']
    heads = [n['output'] for n in nodes if n['node_id'] == group + '.code_sha' and n['state'] == 'completed']
    require(len(receipts) == 1 and receipts[0]['state'] == 'failed' and heads == [original['sha']],
            'missing matching original module receipt stop and reviewed HEAD')
    message = receipts[0]['error'].removeprefix("Bash node 'code_receipt' failed [exit 1]: ")
    reason, _, tail = message.partition('; recovery: ')
    path, marker, _ = tail.partition('; inspect the receipt')
    require(marker and reason == original.get('reason') and cli.absolute(path) == artifacts / 'execute-plan-recovery.json',
            'original receipt error does not match the stopped review')
    return fingerprint(entries[0])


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
    retry_group = RETRY_GROUPS.get(first)
    require(retry_group or first in ('modules.review_code.code_receipt', 'continued_module_review.code_receipt'),
            'expected a stopped module code_receipt, not a plan, verification or final gate')
    failed = [n for n in record['nodes'] if n['state'] == 'failed']
    nodes = {n['node_id']: n for n in failed}
    parents = first.split('.')[:-1]
    ancestors = {'.'.join(parents[:i+1]) for i in range(len(parents))}
    require(len(failed) == len(nodes) and set(nodes) == ancestors | {first}
            and all(nodes[k]['failure_kind'] == 'child_failed' for k in ancestors), 'ambiguous review failure')
    error = nodes[first]['error']
    if retry_group:
        leaf = first.split('.')[-1]
        require(error.rstrip().removeprefix(f"Bash node '{leaf}' failed [exit 1]: ") == MISSING_REPLACEMENT,
                'not a missing replacement retry')
        parents = retry_group.split('.')
    else:
        require('; recovery: ' in error and 'execute-plan-recovery.json; inspect the receipt' in error,
                'expected a semantic receipt failure with saved recovery evidence')
    completed = run['completed_at']
    datetime.fromisoformat(completed)
    entries = [entry for entry in run['loop_rounds']
               if [p['groupId'] for p in entry['loop_group_path']] == parents]
    rounds = [tuple(p['iteration'] for p in entry['loop_group_path']) for entry in entries]
    require(rounds and all(type(i) is int and i > 0 for r in rounds for i in r), 'missing module review iteration')
    current = max(rounds)
    limit = wc.read_pinned_limit(home / 'assets', parents[-1])
    require(current[-1] <= limit, 'review budget exhausted')
    attempt = dict(run_id=run_id, root_run_id=root, parent_sha256=fingerprint(parent), node=first,
                   completed_at=completed, terminal_sha256=fingerprint(record), round=current[-1], limit=limit)
    if retry_group:
        current_entries = [e for e, path in zip(entries, rounds) if path == current]
        attempt['original_stop_sha256'] = original_stop(artifacts, retry_group, current_entries)
    return home, artifacts, inputs, attempt


def read_receipt(d, path):
    message = 'expected a regular replacement receipt, not a symlink or directory'
    require(path.is_file() and not path.is_symlink(), message)
    stream, _ = d._open_regular_nofollow(path, message)
    with stream:
        return stream.read().decode()


def git_dir(d):
    return Path(d.git('rev-parse', '--absolute-git-dir')).resolve()


def pinned(d, args):
    inspect = args.command == 'review-fix-context'
    with d.review_writer(), (nullcontext() if inspect else lr.child_run_lock(d, git_dir(d))):
        resolved = resolve(args.run)
        home, artifacts, inputs, attempt = resolved
        require(home == d.HOME and artifacts == d.file_for('run').parent and inputs['rev'] == os.environ['INPUTS_REV'],
                'pinned run changed')
        if inspect:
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

        def revalidate():
            require(resolve(args.run) == resolved, 'stale attempt; inspect review-fix-context again')
            return read_receipt(d, Path(filename))

        return authorize(d, attempt, raw, token, args.reason, args.authorized_by, args.executed_by,
                         revalidate=revalidate)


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
if not hasattr(getattr(d, 'rf', None), 'validate_ce'):
    try:
        version = d.version()
    except (AttributeError, OSError):
        version = 'unknown'
    sys.exit(sys.argv[2].format(version))
try:
    print(json.dumps(d.rf.pinned(d, argparse.Namespace(**json.load(sys.stdin)))))
except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
    sys.exit(str(exc))
'''
        proc = subprocess.run([sys.executable, '-IB', '-c', invoke, str(home / 'scripts'), UNSUPPORTED_PINNED],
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


def peer_unavailable(peer):
    exit_code = peer.get('acpx_exit')
    return (peer.get('failure_class') in PEER_FAILURES and not peer.get('permission_category')
            and peer.get('message_chunks') in (None, 0)
            and (peer.get('acp_outcome') is None and exit_code is None
                 or peer.get('acp_outcome') == 'not-sent'
                 and (exit_code is None or type(exit_code) is int and exit_code in range(256) and exit_code != 5)))


def validate(d, report, token):
    fields = {'summary', 'skills', 'findings', 'coverage_complete', 'blockers', 'decisions', 'missing_tasks',
              'prerequisites', 'artifact_failure', 'external_review', 'local_evidence'}
    if d.stage_adapter('code_review') == 'ce-code-review':
        require(isinstance(report, dict) and isinstance(report.get('ce_sha256'), str)
                and re.fullmatch('[0-9a-f]{64}', report['ce_sha256']), 'missing raw CE evidence digest')
        fields.add('ce_sha256')
    require(isinstance(report, dict) and fields <= report.keys() <= fields | {'role_routes'},
            'expected normalized review-fixes v1 receipt with local_evidence, not a raw CE report')
    d.used(report)
    routes = d.validate_role_routes(report.get('role_routes')) or []
    ext = d.validate_external_review_shape(report['external_review'])
    require(ext and ext['status'] == 'failed' and ext.get('failure_reason', '').strip()
            and peer_unavailable(ext)
            and (ext.get('message_chunks') == 0 or ('ce_sha256' in report
                 and report['external_review'].get('message_chunks', -1) is None
                 and ext['failure_class'] == 'preflight_unavailable'))
            and (ext.get('acp_outcome') is None or ('ce_sha256' in report
                 and ext['failure_class'] == 'preflight_unavailable' and ext.get('message_chunks') == 0)),
            'only classified zero-content peer availability/preflight failures are eligible')
    if 'ce_sha256' in report:
        ext = dict(ext, message_chunks=report['external_review']['message_chunks'])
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
    require(cd.valid_missing_reviewers(roles) and 'external_peer' not in roles
            and roles == local['completed_roles'] and local['validated'] is True,
            'complete and validate every required local role first')
    require_routes(routes, roles)
    items, levels = report['findings'], local['severities']
    require(isinstance(report['summary'], str) and report['summary'].strip() and isinstance(items, list) and items
            and all(isinstance(x, str) and x.strip() for x in items) and isinstance(levels, list)
            and len(levels) == len(items) and all(s in ('P0', 'P1', 'P2', 'P3') for s in levels),
            'need actionable validated findings with matching P0–P3 severities')
    return dict(counts=dict(Counter(levels)), titles=items, peer=ext, missing_tasks=report['missing_tasks'],
                prerequisites=report['prerequisites'], completed_roles=roles)


def require_routes(routes, roles):
    require(all(route['role'] == 'external_peer' or route['role'] in roles for route in routes),
            'local evidence omits recorded reviewers')


def check_reuse(routes, role, prior, *, retained=False):
    for route in routes:
        if (retained or route['reused']) and route['role'] == role and role != 'external_peer':
            for field in ('provider', 'model', 'effort'):
                if prior.get(field) and route[field]:
                    require(route[field] == prior[field], f'reused reviewer {role} changed {field}')


def validate_coverage(d, rec, patch, completed, routes):
    """Selective retries narrow the missing list, not the required roster."""
    from provider_inspect import _partial_matches_stage_target
    roles = set(completed)
    partials = [d.load('partial-review')] if d.file_for('partial-review').exists() else []
    if d.file_for('switch-evidence').exists():
        partials.append(d.load('switch-evidence').get('partial_review'))
    stops = [entry['recovery'] for entry in rec.get('history', [])] + [rec]
    for index, prior in enumerate(stops):
        require(prior['scope'] == rec['scope'] and prior['sha'] == rec['sha'], 'inconsistent recovery history')
        partials.append(prior.get('partial_review'))
        report = prior.get('report')
        if report is None:
            require(index > 0 and isinstance(prior.get('fresh_ce_run'), dict)
                    and d.stage_adapter('code_review') == 'ce-code-review', 'missing original review evidence')
            continue
        require(isinstance(report, dict) and report.get('decisions', []) == []
                and report.get('prerequisites', []) in PEER_PREREQUISITES,
                'resolve original decisions and non-peer prerequisites first')
        failure = report.get('artifact_failure')
        if failure is None:
            failure = {}
        else:
            require(isinstance(failure, dict) and failure.get('failure_class') in
                    ('artifact_write_denied', 'artifact_incomplete'), 'invalid original artifact failure')
        if report.get('status') == 'failed':
            # Reclassify the original CE wire reason, not an unrelated nested failure.
            normalized, _ = cd.normalize_failure(dict(status='failed', reason=report.get('reason')), None)
            delivery = normalized.get('artifact_failure')
            require(delivery and delivery.items() <= failure.items(), 'unclassified original failure; obtain a complete review')
        peer = d.validate_external_review_shape(report.get('external_review'))
        failed_peer = peer and peer['status'] in ('failed', 'local_fallback')
        if failed_peer:
            require(peer_unavailable(peer), 'original peer failure is not a classified availability issue')
        require(report.get('status') in (None, 'failed') and (failure or failed_peer or report.get('missing_tasks')),
                'unclassified original failure; obtain a complete review')
        if failure:
            missing = failure.get('missing_reviewers')
            require(cd.valid_missing_reviewers(missing) or (missing == [] and any(
                later.get('fresh_ce_run') for later in stops[index + 1:])),
                'missing reviewer evidence; start a fresh CE review')
        blockers = report.get('blockers', [])
        allowed = {'external_peer'}
        if failure:
            allowed.add(failure['failure_class'])
        require(isinstance(blockers, list) and all(isinstance(b, str) and b in allowed for b in blockers),
                'unclassified original blocker; obtain a complete review')
        recorded = d.validate_role_routes(report.get('role_routes')) or []
        require_routes(recorded, roles)
        # Only compare retained siblings from this run, never an earlier fresh run.
        if rec.get('ce_artifacts') and prior.get('ce_artifacts') == rec['ce_artifacts']:
            for old in recorded:
                if old['role'] not in failure.get('missing_reviewers', []):
                    check_reuse(routes, old['role'], old, retained=True)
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
        for entry in entries:
            if entry.get('status') == 'completed' and isinstance(entry.get('route'), dict):
                check_reuse(routes, entry['role'], entry['route'])


def validate_ce_peer(peer, ext, patch):
    evidence = peer.get('evidence') if isinstance(peer, dict) else None
    require(isinstance(evidence, dict) and peer.get('outcome') in ('failed', 'not-run', 'no-usable-output')
            and evidence.get('usable_receipt') is False and 'message_chunks' in evidence
            and evidence.get('patch_mode') == 'caller_patch' and evidence.get('patch_sha256') == patch['patch_sha256']
            and evidence.get('caller_scope') == patch.get('scope_token')
            and evidence.get('reviewed_head') in (None, patch['reviewed_head'])
            and all(evidence.get(k) == ext.get(k) for k in ('failure_reason', 'message_chunks', 'permission_category',
                                                          'acp_outcome', 'acpx_exit', 'provider')),
            'CE peer failure evidence missing or inconsistent')
    code = evidence.get('failure_class')
    require(evidence.get('status') == 'preflight_failed' and evidence.get('prompt_sent') is False
            and evidence.get('findings_count') is None and ext['failure_class'] == 'preflight_unavailable',
            'unsupported CE peer failure class or status')
    if evidence['message_chunks'] is None:
        # CE uses scope_invalid for several distinct failures (only the Pi unattested event is eligible);
        # pre-launch transport_preflight skips (e.g. no reachable peer) also leave chunks/outcome/exit null.
        pi_unattested = code == 'scope_invalid' and evidence['failure_reason'] == 'host serving family unattested (pi)'
        pre_launch_transport = (code == 'transport_preflight'
                                and evidence['failure_reason'] == 'no different-provider peer reachable'
                                and evidence.get('reviewed_head') == patch['reviewed_head']
                                and evidence.get('acp_outcome') is None and evidence.get('acpx_exit') is None
                                and evidence.get('permission_category') is None)
        require(pi_unattested or pre_launch_transport, 'unsupported CE preflight failure')
    else:
        require(type(evidence['message_chunks']) is int and evidence['message_chunks'] == 0
                and code == 'transport_preflight' and evidence.get('reviewed_head') == patch['reviewed_head']
                and (evidence.get('acpx_exit') is None or type(evidence['acpx_exit']) is int),
                'unsupported CE transport preflight evidence')


def validate_ce(merged, details, levels, patch, binding):
    require(isinstance(merged, dict) and merged.get('status') == 'complete', 'expected complete merged CE evidence')
    # CE can canonicalize /tmp to /private/tmp. Never follow a replaced scratch leaf on replay.
    directory = Path(binding['run_dir'])
    require(merged.get('run_id') == directory.name and merged.get('artifact_path') in
            (str(directory), str(directory.parent.resolve() / directory.name)), 'missing or mismatched CE run identity')
    scope = merged.get('scope')
    require(isinstance(scope, dict) and scope.get('head_sha') == patch['reviewed_head']
            and scope.get('base') in (patch['base'], 'base:' + patch['base']), 'missing or mismatched CE scope')
    coverage, reviewers = merged.get('coverage'), merged.get('reviewers')
    require(isinstance(coverage, dict) and coverage.get('failed_reviewers', []) == []
            and isinstance(reviewers, list) and all(isinstance(r, str) for r in reviewers)
            and sorted(reviewers) == sorted(details['completed_roles']), 'incomplete or mismatched CE reviewers')
    validate_ce_peer(merged.get('peer'), details['peer'], patch)
    findings, actions = merged.get('findings'), merged.get('actionable_findings')
    require(isinstance(findings, list) and isinstance(actions, list) and len(actions) == len(levels),
            'expected all actionable CE findings')
    by_id = {}
    for item in findings:
        require(isinstance(item, dict) and type(item.get('#')) is int and item['#'] > 0 and item['#'] not in by_id
                and item.get('validation_status', 'confirmed') == 'confirmed', 'invalid or unresolved CE finding')
        authors, independent = item.get('reviewers'), item.get('independent_reviewers')
        # CE retains confirmed P0s at 50 without projecting first_evidence. A sole
        # fast-pass author is possible only here and never earns independent credit.
        confirmed_low_p0 = (item.get('severity') == 'P0' and item.get('validation_status') == 'confirmed'
                            and item.get('confidence') == 50)
        require(isinstance(authors, list)
                and (any(r != 'fast-pass' for r in authors) or (confirmed_low_p0 and authors == ['fast-pass']))
                and all(r in reviewers or r == 'fast-pass' for r in authors)
                and len(set(authors)) == len(authors) and isinstance(independent, list)
                and all(r in authors and r != 'fast-pass' for r in independent)
                and len(set(independent)) == len(independent), 'invalid CE finding reviewers')
        require(type(item.get('confidence')) is int
                and (item['confidence'] in (75, 100) or confirmed_low_p0)
                and type(item.get('requires_verification')) is bool
                and item.get('severity') in ('P0', 'P1', 'P2', 'P3')
                and all(isinstance(item.get(k), str) and item[k].strip() for k in ('file', 'title'))
                and ((confirmed_low_p0 and 'first_evidence' not in item)
                     or (isinstance(item.get('first_evidence'), str) and item['first_evidence'].strip()))
                and type(item.get('line')) is int and item['line'] > 0
                and (item.get('suggested_fix') is None or isinstance(item['suggested_fix'], str)),
                'invalid CE finding metadata')
        require(type(item.get('pre_existing')) is bool
                and item.get('owner') in ('downstream-resolver', 'human', 'release')
                and item.get('autofix_class') in ('manual', 'gated_auto', 'advisory'),
                'invalid CE finding classification')
        require(item['pre_existing'] or item['owner'] != 'human' or item['autofix_class'] == 'advisory',
                'resolve the CE human decision before authorizing fixes')
        evidence = item.get('evidence')
        require(isinstance(item.get('why_it_matters'), str) and item['why_it_matters'].strip()
                and isinstance(evidence, list) and evidence and all(isinstance(e, str) and e.strip() for e in evidence),
                'CE finding requires why_it_matters and supporting evidence')
        by_id[item['#']] = item
    expected = {number for number, item in by_id.items() if item['owner'] == 'downstream-resolver'
                and item['autofix_class'] in ('manual', 'gated_auto') and not item['pre_existing']}
    require(len(expected) == len(actions), 'expected all actionable CE findings')
    for item, title, level in zip(actions, details['titles'], levels):
        require(isinstance(item, dict) and type(item.get('#')) is int
                and fingerprint(by_id.pop(item['#'], None)) == fingerprint(item)
                and item['#'] in expected and item.get('pre_existing') is False and item.get('severity') == level
                and title == f"#{item['#']} {item['file']}:{item['line']}: {item['title']}",
                'normalized finding does not match actionable CE evidence')


def context(d, attempt, raw, *, replay=None, saved_decision=None, capture=None, prepared_fix=False):
    require(d.pending_review('code'), 'no stopped code review')
    rec, run = d.load('recovery'), d.load('run')
    scope, sha = rec['scope'], rec['sha']
    module, base = scope['scope'], scope['base']
    require(decision_key(rec) and module != 'final-plan' and run['run_id'] == attempt['run_id'],
            'not a matching stopped module review')
    lr.require_unclaimed(git_dir(d), run['run_id'])
    require(not d.file_for('replacement').exists(), 'a full replacement already exists')
    require(not rec.get('retired_fix'), 'fix-only grant retired; supply a complete review')
    if replay is None and (key := active(d)):
        saved = d.load(key)
        require(saved['raw'] == raw and saved['context']['attempt'] == attempt,
                'a different fix-only grant already exists for this review')
    if replay is None and not active(d):
        require(not any(d.file_for(k).exists() for k in ('stage-blocker', 'stage-resume', 'fix-receipt')),
                'resolve pending stage blockers or fix work first')
    require(d.load('verified') == [module, base, sha] and d.pm.saved_verification(d.load('verification'), module, base, sha),
            'missing current successful verification')
    token = d._recovery_context(None, replay is not None, prepared_fix=prepared_fix)
    patch = d.verified_review_patch_metadata()
    report = json.loads(raw, object_pairs_hook=unique_fields)
    details = validate(d, report, token)
    validate_coverage(d, rec, patch, details['completed_roles'], d.validate_role_routes(report.get('role_routes')) or [])
    if 'ce_sha256' in report:
        binding = rec.get('fresh_ce_run', rec.get('ce_artifacts', patch.get('ce_artifacts')))
        if saved_decision is None:
            run_dir = cd.check_binding(d, patch, binding)
            ce_raw = read_receipt(d, Path(run_dir) / 'review.json')
        else:
            ce_raw = saved_decision.get('ce_raw')
        require(isinstance(ce_raw, str) and digest(ce_raw.encode()) == report['ce_sha256'],
                'missing or changed raw CE evidence')
        merged = json.loads(ce_raw, object_pairs_hook=unique_fields)
        validate_ce(merged, details, report['local_evidence']['severities'], patch, binding)
        details['ce_sha256'] = report['ce_sha256']
        if capture is not None:
            capture['ce_raw'] = ce_raw
    policy = Path(d.CE_CONFIG)
    require(not policy.is_symlink() and not policy.parent.is_symlink(), 'unsafe peer policy path')
    require(not ((d.pr._read_ce_peer_config(strict=True) or {}).get('require_independent_peer')
                 or (d.adoption_state() or {}).get('require_independent_peer')), 'independent peer required by policy')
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


def authorize(d, attempt, raw, token, reason, human, agent, *, revalidate=None):
    # Caller holds the run writer lock through Archon revalidation and atomic publication.
    require(reason.strip(), 'nonempty reason required')
    require(not d.file_for('stage-blocker').exists() and not d.file_for('stage-resume').exists(),
            'resolve the current stage blocker first')
    evidence = {}
    ctx = context(d, attempt, raw, capture=evidence)
    require(ctx['token'] == token, 'stale context; inspect review-fix-context again')
    key = decision_key(d.load('recovery'))
    audit = dict(reason=reason, authorized_by=human, executed_by=agent)
    # Editors and Git do not take the workflow lock. Bind the publication to live
    # receipt and CE bytes after the last potentially slow Archon lookup.
    if revalidate is not None:
        raw = revalidate()
        evidence = {}
        require(context(d, attempt, raw, capture=evidence) == ctx, 'stale context; inspect review-fix-context again')
    if d.file_for(key).exists():
        prior = d.load(key)
        require(prior['context'] == ctx and prior['audit'] == audit and prior['raw'] == raw,
                'different authorization already recorded')
    else:
        d.store(key, dict(context=ctx, audit=audit, raw=raw, original=d.file_for('recovery').read_bytes().decode(),
                          timestamp=datetime.now(timezone.utc).isoformat(), **evidence, **STATUS))
    return STATUS


def replay(d, *, edits=False):
    key = active(d)
    decision = d.load(key)
    ctx, raw = decision['context'], decision['raw']
    require(all(decision.get(k) == v for k, v in STATUS.items())
            and digest(decision['original'].encode()) == ctx['artifacts']['recovery'], 'invalid fix-only decision')
    require(context(d, ctx['attempt'], raw, replay=ctx if edits else None, saved_decision=decision) == ctx,
            'review-fixes decision no longer matches stopped evidence')
    if d.dirty():
        require(edits and d.file_for(key + '-started').exists() and d.load(key + '-started') == {'token': ctx['token']},
                'unexpected edits before fix dispatch')
        if d.file_for(key + '-output').exists():
            output = d.load(key + '-output')
            require(output['digest'] == d.sd.worktree_digest(d) or (output.get('tree') == d.git('write-tree')
                    and not d.git('diff', '--name-only') and not d.git('ls-files', '--others', '--exclude-standard')),
                    'fix output changed')
    report = dict(json.loads(raw), _recovery_token=ctx['token'], _fix_authorization=STATUS.copy())
    if 'ce_sha256' in ctx:
        # Only pass the validated action queue, never unrelated findings or peer metadata.
        report['_ce_actionable_findings'] = json.loads(decision['ce_raw'])['actionable_findings']
    return report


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
    with d.review_writer(), lr.child_run_lock(d, git_dir(d)):
        report = ready(d)
        require(report['_recovery_token'] == token and not d.file_for('stage-blocker').exists(),
                'blocked or stale fix-only dispatch')
        if d.file_for('stage-resume').exists():
            require(d.sd.matching_stage_resume(d, d.load('scope'), 'fix_code'), 'expected matching fix resume checkpoint')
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


def check_delivery(d, evidence):
    key = active(d)
    saved = d._matching_fix_receipt()
    require(d.file_for(key + '-delivery').exists(), 'missing fixer delivery; inspect before resuming')
    delivery = d.load(key + '-delivery')['digest']
    require(delivery == d.sd.worktree_digest(d) and isinstance(evidence, str)
            and evidence.strip().startswith(delivery + ' '),
            'fix response or checkout differs from delivered edits')
    checkpoint = fix_checkpoint(d, saved)
    if checkpoint is not None:
        # The operator may have inspected either the clean checkout before start or the delivered edits.
        require(checkpoint.get('worktree_digest') in (d.load(key)['context']['worktree'], delivery),
                'fix resume checkpoint does not match authorized checkout or delivery')
    return key, delivery, checkpoint


def seal(d, evidence, receipt):
    key, delivery, checkpoint = check_delivery(d, evidence)
    result = dict(digest=delivery, evidence=evidence.strip(), receipt=fingerprint(receipt),
                  accepted_fix=d.load('fix-receipt')['accepted_fix'])
    if d.file_for(key + '-output').exists():
        require(result.items() <= d.load(key + '-output').items(), 'fix output changed')
    else:
        d.store(key + '-output', result)
    if checkpoint is not None:
        d.file_for('stage-resume').unlink()


def fix_checkpoint(d, saved):
    if not d.file_for('stage-resume').exists():
        return None
    cp = d.load('stage-resume')
    require(isinstance(cp, dict) and cp.get('target') == 'fix_code' and cp.get('module') == saved['scope']
            and cp.get('base') == saved['base'] and cp.get('head') == saved['sha'],
            'unrelated resume checkpoint; inspect stage-status')
    return cp


def retire_checkpoint(d, key):
    """Called only under the writer lock after strict clean-checkout validation."""
    if not d.file_for('fix-receipt').exists():
        return
    saved = d.load('fix-receipt')
    if saved.get('report', {}).get('_recovery_token') != d.load(key)['context']['token']:
        return
    if fix_checkpoint(d, saved) is not None:
        d.file_for('stage-resume').unlink()
    d.file_for('fix-evidence').unlink(missing_ok=True)
    d.file_for('fix-receipt').unlink()


def has_output(d):
    key = active(d)
    return (key and d.file_for(key + '-output').exists() and not d._has_pending_code_commit()
            and d.head() == d.load('recovery')['sha'])


def checked_output(d):
    require(d.dirty(), 'saved fixer edits missing; restore the exact checked output')
    if d.file_for('stage-resume').exists():
        require(d.sd.matching_stage_resume(d, d.load('scope'), 'fix_code'), 'expected matching fix resume checkpoint')
    else:
        d.sd.check_blocking_before_stage(d, d.load('scope'), stage_prefix='fix_code')
    return d._matching_fix_receipt()


def check_prepared_fix(d, key):
    decision = d.load(key)
    ctx = decision['context']
    require(not d.file_for('stage-blocker').exists() and not d.file_for('stage-resume').exists(),
            'unexpected blocker or resume checkpoint during fix commit')
    require(context(d, ctx['attempt'], decision['raw'], replay=ctx, saved_decision=decision, prepared_fix=True) == ctx,
            'pending fix no longer matches authorization')


def resume_output(d):
    # Never ask a second fixer to recreate work already delivered by check-fix.
    with d.review_writer():
        saved = checked_output(d)
        evidence = d.load(active(d) + '-output')['evidence']
        # Sealed output survives a retry, but this checkpoint cannot survive a change of HEAD.
        d.file_for('stage-resume').unlink(missing_ok=True)
        return d._finish('code', saved['sha'], saved['report'], evidence, sealed_retry=True)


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
                              ce_sha256=ctx.get('ce_sha256'), peer=ctx['peer']), ensure_ascii=False) + '\n\n')
