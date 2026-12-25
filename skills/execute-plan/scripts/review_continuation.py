"""Explicit continuation after code_review or final_review exhausts max_iterations."""
import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re

from acceptance_cli import (
    GIT_OVERRIDES,
    REV_RE,
    absolute,
    actors,
    archon,
    decision_options,
    require,
    resolve_failed_run,
    validate_run_uuid,
)
import implement_context as ic
from journal_commit import verify_committed_intent
import linked_run as lr
from plan_acceptance import run_identity, validate_git
from provider_inspect import read_simplify_evidence, seed_simplify, simplify_fields
import workflow_config as wc


CONT_DIR_NAME = lr.CONT_DIR_NAME
_POS_INT_RE = re.compile(r'^[1-9][0-9]*$')
_OUTER_ITER_RE = re.compile(r'at iteration ([1-9][0-9]*)\b')


def parse_add_rounds(raw):
    require(isinstance(raw, str) and bool(_POS_INT_RE.fullmatch(raw)),
            '--add-rounds must be a positive integer')
    value = int(raw)
    require(wc.valid_limit(value),
            f'--add-rounds must be an integer between 1 and {wc.MAX_SAFE_ITERATIONS}')
    return value


def arguments(command, argv):
    description = (
        'Run from the exact stopped execute-plan worktree root. '
        + ('Inspect continuation eligibility and issue a binding context token (read-only).'
           if command == 'continue-review-context'
           else 'Authorize and launch a linked continuation run with additional review rounds.')
    )
    parser = argparse.ArgumentParser(
        prog=f'execute_plan.py {command}',
        allow_abbrev=False,
        description=description,
    )
    parser.add_argument('--run', required=True, help='full canonical Archon workflow run UUID')
    parser.add_argument('--add-rounds', required=True, help='positive integer number of additional review rounds')
    if command == 'continue-review':
        parser.add_argument('--context', required=True, help='binding token from continue-review-context')
        decision_options(
            parser,
            required=True,
            reason_help='reason for authorizing these additional review rounds',
            authorized_help='human who authorized these additional review rounds',
        )
    args = parser.parse_args(argv)
    validate_run_uuid(args.run)
    args.add_rounds = parse_add_rounds(args.add_rounds)
    if command == 'continue-review':
        actors(args)
        require(args.context.strip() and args.reason.strip(), 'nonempty context and reason required')
    return args


def _validate_parent_recovery(d, artifacts, reviewed_sha):
    """Reject pending code/uncommitted recovery while allowing committed pre-partition plan-acceptance evidence."""
    rec = lr.read_artifact(artifacts, 'recovery', required=False)
    rep = lr.read_artifact(artifacts, 'replacement', required=False)
    if rec is None and rep is None:
        return
    # Mid-review accept-plan intentionally retains kind=='plan' recovery/replacement artifacts as audit evidence.
    if rec is not None:
        require(isinstance(rec, dict) and rec.get('kind') == 'plan',
                'stopped run has pending recovery artifact; resolve recovery instead of continuing')
    acceptance = lr.read_artifact(artifacts, 'acceptance', required=False)
    acc_commit = lr.read_artifact(artifacts, 'acceptance-commit', required=False)
    require(isinstance(acceptance, dict) and isinstance(acc_commit, dict)
            and acc_commit.get('result') == d.ACCEPTED
            and 'prepare' not in acc_commit
            and isinstance(acc_commit.get('parent'), str) and bool(REV_RE.fullmatch(acc_commit['parent'])),
            'stopped run has pending recovery artifact; resolve recovery instead of continuing')
    d.git('merge-base', '--is-ancestor', acc_commit['parent'], reviewed_sha)


def _exhausted_code_failure(run, record, parent_home, completed_count, stored_parent):
    first = record.get('first_failed_node')
    eligible = 'not stopped at a code-review or final-review max_iterations exhaustion'
    require(first in ('modules.review_code', 'continued_module_review', 'final_review'), eligible)
    failed = [n for n in record.get('nodes', []) if isinstance(n, dict) and n.get('state') == 'failed']
    nodes = {n['node_id']: n for n in failed}
    if first == 'modules.review_code':
        target_kind = 'module'
        yaml_node = 'review_code'
        require(len(failed) == 2 and set(nodes) == {'modules', 'modules.review_code'}
                and nodes['modules'].get('failure_kind') == 'child_failed'
                and nodes['modules.review_code'].get('failure_kind') == 'max_iterations',
                eligible)
    else:
        target_kind = 'module' if first == 'continued_module_review' else 'final'
        yaml_node = first
        require(len(failed) == 1 and set(nodes) == {first}
                and nodes[first].get('failure_kind') == 'max_iterations',
                eligible)

    prior_limit = wc.read_pinned_limit(parent_home / 'assets', yaml_node)
    error = nodes[first].get('error', '')
    require(isinstance(error, str) and f'exceeded max iterations ({prior_limit})' in error, eligible)

    loop_rounds = run.get('loop_rounds')
    require(isinstance(loop_rounds, list), eligible)
    if first == 'modules.review_code':
        if stored_parent is not None:
            if stored_parent.get('_kind') == 'jump':
                require(stored_parent.get('target_kind') == 'module', eligible)
                max_outer = completed_count - stored_parent['prior_resolved_count'] + 1
            elif stored_parent.get('_kind') == 'switch':
                mode = stored_parent.get('resume_mode')
                if mode in ('switch_module_review', 'switch_adoption_evidence'):
                    parent_resolved = len(stored_parent.get('completed') or {}) + len(stored_parent.get('skipped') or {})
                    max_outer = completed_count - parent_resolved
                elif mode == 'switch_module_implement':
                    max_outer = completed_count - stored_parent['prior_resolved_count'] + 1
                elif mode in ('normal', 'switch_sizing'):
                    max_outer = completed_count + 1
                else:
                    raise ValueError(eligible)
            elif stored_parent.get('_kind') == 'adoption':
                previous = int(bool(stored_parent.get('scope') and stored_parent.get('target_kind') == 'module'))
                max_outer = completed_count - stored_parent['prior_resolved_count'] - previous + 1
            else:
                require(stored_parent.get('target_kind') == 'module', eligible)
                parent_resolved = len(stored_parent['completed']) + len(stored_parent.get('skipped') or {})
                max_outer = completed_count - parent_resolved
            require(max_outer >= 1, eligible)
        else:
            max_outer = completed_count + 1
        by_outer = {}
        for entry in loop_rounds:
            path = entry.get('loop_group_path')
            if (isinstance(path, list) and len(path) == 2
                    and isinstance(path[0], dict) and path[0].get('groupId') == 'modules'
                    and isinstance(path[1], dict) and path[1].get('groupId') == 'review_code'):
                outer_it = path[0].get('iteration')
                inner_it = path[1].get('iteration')
                require(type(outer_it) is int and 1 <= outer_it <= max_outer, eligible)
                require(type(inner_it) is int and 1 <= inner_it <= prior_limit, eligible)
                bucket = by_outer.setdefault(outer_it, {})
                require(inner_it not in bucket, eligible)
                bucket[inner_it] = entry.get('nodes', [])
        require(bool(by_outer), eligible)
        active_outer = max(by_outer)
        outer_err = nodes['modules'].get('error', '')
        if isinstance(outer_err, str):
            m = _OUTER_ITER_RE.search(outer_err)
            if m:
                require(int(m[1]) == active_outer, eligible)
        rounds = by_outer[active_outer]
    else:
        rounds = {}
        for entry in loop_rounds:
            path = entry.get('loop_group_path')
            if isinstance(path, list) and len(path) == 1 and isinstance(path[0], dict) and path[0].get('groupId') == first:
                it = path[0].get('iteration')
                require(type(it) is int and 1 <= it <= prior_limit and it not in rounds, eligible)
                rounds[it] = entry.get('nodes', [])

    require(set(rounds) == set(range(1, prior_limit + 1)), eligible)
    result_node = f'{first}.code_result'
    require(any(
        isinstance(n, dict) and n.get('node_id') == result_node
        and n.get('state') == 'completed' and n.get('output') == 'again'
        for n in rounds[prior_limit]
    ), eligible)

    completed_at = run.get('completed_at')
    require(isinstance(completed_at, str) and completed_at.strip(), 'missing Archon terminal timestamp')
    try:
        datetime.fromisoformat(completed_at)
    except ValueError:
        raise ValueError('invalid Archon terminal timestamp') from None

    failure = {
        'node_id': first,
        'yaml_node': yaml_node,
        'failure_kind': 'max_iterations',
        'prior_limit': prior_limit,
        'completed_at': completed_at,
        'error_sha256': hashlib.sha256(error.encode('utf-8')).hexdigest(),
    }
    return target_kind, prior_limit, failure


def _used_review_rounds(parent, adoption, scope, node, iterations):
    if parent is None:
        return iterations
    kind = parent['_kind']
    mode = parent.get('resume_mode')
    continued = node == 'continued_module_review'
    final = node == 'final_review'
    if kind == 'continuation' and (continued or (final and parent.get('target_kind') == 'final')):
        return parent['used_rounds'] + iterations
    same_switch = kind == 'switch' and parent.get('active_scope') == scope and (
        (continued and mode in ('switch_module_review', 'switch_adoption_evidence')) or (final and mode == 'switch_final'))
    same_adoption = kind == 'adoption' and parent.get('scope') == scope
    if not (same_switch or same_adoption):
        return iterations
    initial = adoption or {}
    imported = initial.get('active') or {}
    # At the audit HEAD, a retained fix consumes one loop iteration but no additional review round.
    imported_fix = imported.get('scope') == scope and bool(imported.get('fix_report')) and (
        same_adoption or parent.get('head') == initial.get('audit'))
    return parent['used_rounds'] + iterations - bool(imported_fix)

def inspect_run(d, run_id, add_rounds):
    """Validate all continuation preconditions and return (context_dict, internal_state)."""
    run, record, cwd, gitdir, common, project_id, artifacts, inputs, (parent_home, parent_kind, parent_child_id) = resolve_failed_run(
        run_id,
        failed_message='run is not stopped in failed state',
        missing_marker_message='missing run artifact run: execute-plan-run.json',
        archon_fn=archon,
        check_runtime=lr.resolve_parent_runtime,
    )
    lr.require_unclaimed(gitdir, run_id)

    rev = inputs['rev']

    validate_git(d)
    require(not d.dirty(), 'working tree or index is dirty; clean the checkout before continuing')
    plan = d.plan_path(inputs['plan'])
    expected_branch = lr.existing_run_branch(d, plan, rev)
    require(d.git('branch', '--show-current') == expected_branch, 'not on the run branch for this plan and revision')
    d.git('cat-file', '-e', f'{rev}:{plan}')

    plan_art = lr.read_artifact(artifacts, 'plan', required=True)
    require(plan_art == str(plan), 'parent plan artifact disagrees with run inputs')
    partition = lr.read_artifact(artifacts, 'partition', required=True)
    completed = lr.read_artifact(artifacts, 'completed', required=True)
    skipped = lr.read_artifact(artifacts, 'skipped', required=False)
    if skipped is None:
        skipped = {}
    head = d.head()
    groups, scopes, resolved, _ = lr.validate_partition_and_progress(d, rev, partition, completed, skipped, head)
    resolved_keys = list(resolved)
    _validate_parent_recovery(d, artifacts, partition['reviewed_sha'])

    root_run_id, original_limits, stored_parent = lr.validate_parent_chain(
        gitdir, parent_home, artifacts, parent_kind, parent_child_id, run_id
    )
    inherited_route, inherited_peer_eligibility, inherited_route_lineage = lr.read_inherited_route_context(
        parent_home, stored_parent
    )
    target_kind, prior_limit, failure = _exhausted_code_failure(
        run, record, parent_home, len(resolved_keys), stored_parent
    )

    scope_ctx = lr.read_artifact(artifacts, 'scope', required=True)
    adoption = lr.read_artifact(artifacts, 'adoption', required=False) or lr.read_artifact(
        artifacts, 'adoption-baseline', required=False)
    adopted_scope = (adoption or {}).get('active') or {}
    if target_kind == 'module':
        idx = len(resolved_keys)
        require(idx < len(groups), 'no unfinished module to continue')
        previous = scopes[idx - 1] if idx else None
        expected_base = resolved[previous] if idx else d.partition_base(partition)
        if adopted_scope.get('scope') == scopes[idx]:
            expected_base = adopted_scope['base']
        elif adoption and adoption.get('next_stage') == f'{scopes[idx]}:implement':
            expected_base = adoption['audit']
        expected_scope = ic.build_module_context(
            d,
            partition,
            idx,
            expected_base,
            completed=completed,
            skipped=skipped,
            approved_sha=rev,
            plan_str=str(plan),
        )
        legacy_scope = ic.legacy_module_scope(partition, idx, expected_base, plan_str=str(plan))
        require(scope_ctx in (expected_scope, legacy_scope),
                'parent scope artifact disagrees with expected review scope')
        remaining_modules = scopes[idx + 1:]
    else:
        require(len(groups) > 1 and resolved_keys == scopes,
                'final review continuation requires all modules to be completed')
        expected_scope = {
            'scope': 'final-plan',
            'base': partition.get('historical_base', d.partition_base(partition)),
            'plan': str(plan),
            'review_plan': str(plan),
        }
        d.git('merge-base', '--is-ancestor', resolved[scopes[-1]], head)
        require(scope_ctx == expected_scope, 'parent scope artifact disagrees with expected review scope')
        remaining_modules = []
    scope_name = scope_ctx['scope']
    base_sha = scope_ctx['base']

    verified = lr.read_artifact(artifacts, 'verified', required=True)
    require(verified == [scope_name, base_sha, head],
            'missing or mismatched verified commit record for current HEAD')
    clean = lr.read_artifact(artifacts, 'clean', required=False)
    require(clean != [scope_name, base_sha, head],
            'current HEAD already has a clean review receipt')

    code_commit = lr.read_artifact(artifacts, 'code-commit', required=True)
    subject = f'code review ({scope_name}): apply findings'
    require(isinstance(code_commit, dict)
            and code_commit.get('result') == 'again'
            and (code_commit.get('scope'), code_commit.get('base')) == (scope_name, base_sha)
            and code_commit.get('subject') == subject
            and 'prepare' not in code_commit
            and isinstance(code_commit.get('parent'), str) and bool(REV_RE.fullmatch(code_commit['parent'])),
            'last code-review commit is not a completed findings round for this scope')
    verify_committed_intent(d, code_commit, subject,
                            'HEAD does not match the last verified findings commit; inspect the checkout', head)
    d.git('merge-base', '--is-ancestor', base_sha, code_commit['parent'])
    d.git('merge-base', '--is-ancestor', base_sha, head)

    lr.canonical_plan_matches(plan, partition['reviewed_sha'], head, action_label='continuation')

    code_log, _ = wc.plan_journal_paths(plan)
    require(not code_log.is_symlink(), 'symlinked code review journal')
    if code_log.exists():
        history = code_log.read_text(encoding='utf-8')
        require(f'\n## {scope_name} @ {head}\n' not in history,
                'current HEAD already has a recorded review entry')

    modules_state, has_modules_state = lr.validate_modules_state(
        artifacts, plan, rev, partition, groups, scopes, completed, skipped, head
    )

    implemented = lr.read_artifact(artifacts, 'implemented', required=False)
    if target_kind == 'module' and implemented is not None:
        require(isinstance(implemented, list) and len(implemented) == 2 and implemented[0] == scope_name,
                'parent implemented artifact disagrees with active module')
    elif target_kind == 'final':
        implemented = None

    verification = lr.read_artifact(artifacts, 'verification', required=False)
    if verification is not None:
        require(isinstance(verification, dict)
                and verification.get('scope') == scope_name
                and verification.get('base') == base_sha
                and verification.get('sha') == head,
                'parent verification artifact disagrees with verified HEAD')
        if 'verification' in code_commit:
            expected_v = {'scope': scope_name, 'base': base_sha, 'sha': head, **code_commit['verification']}
            require(verification == expected_v,
                    'parent verification artifact disagrees with last committed findings verification')

    used_rounds = _used_review_rounds(stored_parent, adoption, scope_name, failure['node_id'], prior_limit)

    evidence = read_simplify_evidence(
        d, artifacts, scope_name, base_sha, head, implemented, verification, review=True,
    ) if target_kind == 'module' else {}
    new_total_budget = used_rounds + add_rounds
    require(wc.valid_limit(new_total_budget),
            f'total review budget cannot exceed {wc.MAX_SAFE_ITERATIONS}')

    binding = {
        'run_id': run_id,
        'root_run_id': root_run_id,
        'workspace': str(cwd),
        'git_dir': str(gitdir),
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'target_kind': target_kind,
        'node_id': failure['node_id'],
        'scope_ctx': scope_ctx,
        'head': head,
        'prior_limit': prior_limit,
        'used_rounds': used_rounds,
        'additional_rounds': add_rounds,
        'original_limits': original_limits,
        'completed': completed,
        'skipped': skipped,
        'partition': partition,
        'code_commit': code_commit,
        'failure': failure,
        'implemented': implemented,
        'verification': verification,
        **evidence,
        'has_modules_state': has_modules_state,
        'modules_state': modules_state,
        'inherited_route': inherited_route,
    }
    if adoption is not None:
        binding['adoption_baseline'] = adoption
    token = hashlib.sha256(json.dumps(binding, sort_keys=True).encode('utf-8')).hexdigest()

    next_round = used_rounds + 1
    target_label = f'module {scope_name}' if target_kind == 'module' else 'final integration review'
    conditions = [
        f'Starts round {next_round} of {target_label} from verified commit {head} without re-running implementation.',
        f'Adds {add_rounds} review round(s) on top of {used_rounds} used round(s) (new total budget: {new_total_budget}).',
        'Preserves the stopped parent run, its pinned snapshot, all prior commits, and existing review logs.',
        'Advances only after a fresh zero-finding review receipt for the current HEAD.',
    ]
    context = {
        'token': token,
        'run_id': run_id,
        'root_run_id': root_run_id,
        'target_kind': target_kind,
        'node_id': failure['node_id'],
        'plan': str(plan),
        'rev': rev,
        'branch': expected_branch,
        'scope': scope_name,
        'base': base_sha,
        'head': head,
        'prior_limit': prior_limit,
        'used_rounds': used_rounds,
        'additional_rounds': add_rounds,
        'new_total_budget': new_total_budget,
        'original_limits': original_limits,
        'completed_modules': list(completed),
        'skipped_modules': list(skipped),
        'remaining_modules': remaining_modules,
        'completed_at': failure['completed_at'],
        'conditions': conditions,
    }
    state = {
        'cwd': cwd,
        'gitdir': gitdir,
        'common': common,
        'project_id': project_id,
        'runs_dir': artifacts.parent,
        'partition': partition,
        'completed': completed,
        'skipped': skipped,
        'scope_ctx': scope_ctx,
        'verified': verified,
        'implemented': implemented,
        'verification': verification,
        **evidence,
        'modules_state': modules_state,
        'has_modules_state': has_modules_state,
        'failure': failure,
        'adoption_baseline': adoption,
        'inherited_route': inherited_route,
        'inherited_peer_eligibility': inherited_peer_eligibility,
        'inherited_route_lineage': inherited_route_lineage,
    }
    return context, state


def _continuation_limits(target_kind, original_limits, add_rounds):
    limits = dict(original_limits)
    if target_kind == 'module':
        return limits, {'continued_module_review': add_rounds}
    limits['final_review'] = add_rounds
    return limits, {'continued_module_review': original_limits['code_review']}


def continue_review(d, args):
    """Validate, atomically claim, snapshot, and dispatch a linked continuation run."""
    return lr.stage_and_dispatch_child_run(
        d,
        dir_name=CONT_DIR_NAME,
        kind_label='continuation',
        input_key='continuation',
        inspect_fn=lambda: inspect_run(d, args.run, args.add_rounds),
        expected_context=args.context,
        context_mismatch_message='continuation context changed since inspection; re-run continue-review-context and confirm again',
        id_seed_fn=lambda ctx: f"{ctx['token']}:{args.reason}:{args.authorized_by}:{args.executed_by}",
        limits_fn=lambda ctx: _continuation_limits(ctx['target_kind'], ctx['original_limits'], ctx['additional_rounds']),
        build_record_fn=lambda cont_id, ctx, state, created_at: {
            'continuation_id': cont_id,
            'parent_run_id': ctx['run_id'],
            'root_run_id': ctx['root_run_id'],
            'token': ctx['token'],
            'created_at': created_at,
            'authorization': {
                'reason': args.reason,
                'authorized_by': args.authorized_by,
                'executed_by': args.executed_by,
                'execution': 'direct-human' if args.authorized_by == 'direct-human' else 'on-behalf',
            },
            'target_kind': ctx['target_kind'],
            'node_id': ctx['node_id'],
            'plan': ctx['plan'],
            'rev': ctx['rev'],
            'branch': ctx['branch'],
            'scope': ctx['scope'],
            'base': ctx['base'],
            'head': ctx['head'],
            'prior_limit': ctx['prior_limit'],
            'used_rounds': ctx['used_rounds'],
            'additional_rounds': ctx['additional_rounds'],
            'new_total_budget': ctx['new_total_budget'],
            'original_limits': ctx['original_limits'],
            'partition': state['partition'],
            'completed': state['completed'],
            'skipped': state['skipped'],
            'scope_ctx': state['scope_ctx'],
            'verified': state['verified'],
            'implemented': state['implemented'],
            'verification': state['verification'],
            **simplify_fields(state),
            'modules_state': state['modules_state'],
            'has_modules_state': state['has_modules_state'],
            'failure': state['failure'],
            'adoption_baseline': state.get('adoption_baseline'),
            **lr.inherited_route_fields(state),
        },
        build_claim_fn=lambda cont_id, ctx, created_at: {
            'continuation_id': cont_id,
            'parent_run_id': ctx['run_id'],
            'root_run_id': ctx['root_run_id'],
            'token': ctx['token'],
            'created_at': created_at,
        },
        already_claimed_message='run already has a continuation; inspect that continuation run instead',
        summary_fn=lambda cont_id, ctx, runtime: (
            f"Continuation: {cont_id}\nParent run: {ctx['run_id']}\n"
            f"Target: {ctx['target_kind']} ({ctx['scope']})\n"
            f"Rounds: +{ctx['additional_rounds']} (used {ctx['used_rounds']} -> budget {ctx['new_total_budget']})\n"
            f"Pinned runtime: {runtime}"
        ),
        route_fn=lambda _ctx, state: state.get('inherited_route'),
        ensure_ascii=True,
    )


def seed_continuation(d, plan, rev, cont_id):
    """Consume a private continuation authorization inside intake and seed child run artifacts."""
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    validate_git(d)
    require(isinstance(cont_id, str) and bool(lr.CHILD_ID_RE.fullmatch(cont_id)), 'invalid continuation identifier')
    gitdir = Path(d.git('rev-parse', '--path-format=absolute', '--absolute-git-dir')).resolve()
    cont_dir = lr.no_symlink_components(gitdir, Path(CONT_DIR_NAME) / cont_id)
    expected_runtime = lr.no_symlink_components(gitdir, Path(CONT_DIR_NAME) / cont_id / 'runtime').resolve()
    require(d.HOME.resolve() == expected_runtime
            and absolute(os.environ['INPUTS_HOME']) == expected_runtime,
            'continuation must run from its private pinned runtime')

    record = lr.read_json_file(cont_dir / 'record.json', required=True, label='continuation record')
    require(isinstance(record, dict)
            and record.get('continuation_id') == cont_id
            and record.get('plan') == str(plan)
            and record.get('rev') == rev
            and record.get('branch') == lr.existing_run_branch(d, plan, rev),
            'continuation record does not match the approved plan or branch')
    require(d.git('branch', '--show-current') == record['branch'], 'not on the expected continuation branch')
    require(not d.dirty(), 'dirty continuation start')
    require(d.head() == record['head'], 'continuation HEAD no longer matches the authorized verified commit')
    lr.canonical_plan_matches(plan, record['partition']['reviewed_sha'], record['head'], action_label='continuation')

    d.store('plan', str(plan))
    identity = run_identity(d)
    d.store('run', identity)

    # Only retries of this exact Archon run's intake may reuse the private continuation authorization.
    d.claim_run_authorization(cont_dir / 'claimed-run.json',
                              'continuation authorization belongs to a different run')

    # Never carry over clean, recovery, replacement, or code-commit artifacts from the parent run.
    if not d.file_for('continuation').exists():
        if baseline := record.get('adoption_baseline'):
            d.store('adoption-baseline', baseline)
        d.store('partition', record['partition'])
        d.store('completed', record['completed'])
        if record.get('skipped'):
            d.store('skipped', record['skipped'])
        d.store('scope', record['scope_ctx'])
        if record.get('implemented') is not None:
            d.store('implemented', record['implemented'])
        if record.get('verification') is not None:
            d.store('verification', record['verification'])
        seed_simplify(d, record)
        d.store('verified', record['verified'])
        if record.get('has_modules_state') and record.get('modules_state') is not None:
            d.store('modules-state', record['modules_state'])
        d.store('continuation', {
            'continuation_id': record['continuation_id'],
            'parent_run_id': record['parent_run_id'],
            'root_run_id': record['root_run_id'],
            'authorization': record['authorization'],
            'target_kind': record['target_kind'],
            'scope': record['scope'],
            'base': record['base'],
            'head': record['head'],
            'prior_limit': record['prior_limit'],
            'used_rounds': record['used_rounds'],
            'additional_rounds': record['additional_rounds'],
            'new_total_budget': record['new_total_budget'],
            'original_limits': record['original_limits'],
            'has_modules_state': record['has_modules_state'],
            **lr.inherited_route_fields(record),
        })
    return str(plan)


def dispatch(d, command, *argv):
    args = arguments(command, argv)
    try:
        if command == 'continue-review-context':
            ctx, _ = inspect_run(d, args.run, args.add_rounds)
            return ctx
        return continue_review(d, args)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(f'incomplete Archon run or continuation metadata: {exc}') from exc
