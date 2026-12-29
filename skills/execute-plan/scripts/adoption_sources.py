"""Validate and normalize archived execute-plan evidence without loading its driver.

A checkout can have advanced since a source stopped (including through a linked
child). Its current HEAD is an ancestry bound, not the receipt's reviewed tree.
"""
import ast
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from uuid import UUID

from acceptance_cli import GIT_OVERRIDES, REV_RE, archon, git_path, require
from journal_commit import require_safe_file
import linked_run as lr
import plan_modules as pm
from plan_markdown import extract_unit_ids
import stage_blockers as sb
import stage_state as st_state
import workflow_config as wc


# Only these layouts have been inspected. In particular the 0.6–0.8 gate
# cannot supply a split implementation/simplification checkpoint.
VERIFY_NODES = {
    '0.6.0': ('verified', 'reuse_verified'),
    '0.7.0': ('verified', 'reuse_verified'),
    '0.8.0': ('verified', 'reuse_verified'),
    '0.9.0': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
    '0.10.0': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
    '0.11.0': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
    '0.11.1': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
    '0.11.2': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
    '0.11.3': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
    '0.11.4': ('simplify_verified', 'simplify_skipped', 'reuse_verified'),
}
STOPPED = ('failed', 'paused', 'cancelled', 'completed')


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def _json_digest(value):
    return _digest(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode())


def _absolute(value):
    path = Path(value)
    require(path.is_absolute() and path == path.resolve(), 'invalid or symlinked source path')
    return path


def _read(path):
    require_safe_file(path, f'missing, symlinked, or unsafe source evidence: {path.name}', required=True)
    return path.read_bytes()


def _object(value, label):
    require(isinstance(value, dict), f'invalid {label} object')
    return value


def _sha(value):
    require(isinstance(value, str) and REV_RE.fullmatch(value), 'invalid source Git object ID')
    return value


def _uuid(value):
    try:
        return isinstance(value, str) and str(UUID(value)) == value
    except ValueError:
        return False


def _evidence_runs(call, run_id):
    if not _uuid(run_id):
        require(isinstance(run_id, str) and re.fullmatch(r'[a-f0-9]{8,32}', run_id),
                'source requires a full Archon run UUID or an unambiguous hexadecimal prefix')
        listing = call('workflow', 'runs', '--all', '--limit', '100')
        candidates = {r['id'] for r in listing['runs'] if _uuid(r.get('id')) and r['id'].startswith(run_id)}
        # A truncated listing cannot establish uniqueness. It can only suggest a full ID.
        require(len(candidates) == 1 and type(listing.get('total')) is int
                and len(listing['runs']) >= listing['total'],
                'source run prefix cannot be proven unique; specify the full Archon run UUID')
        run_id = candidates.pop()
    run = call('workflow', 'get', run_id, '--verbose')
    require(run.get('id') == run_id and run.get('workflow_name') == 'execute-plan',
            'not the exact execute-plan source run')
    return run_id, run


class _Git:
    def __init__(self, cwd):
        self.cwd = cwd

    def raw(self, *args, optional=False):
        p = subprocess.run(['git', '--no-replace-objects', '-c', 'core.fsmonitor=false', '-C', str(self.cwd), *args],
                           capture_output=True, env={**os.environ, 'GIT_OPTIONAL_LOCKS': '0'}, timeout=30)
        if optional and p.returncode != 0:
            return None
        require(p.returncode == 0, f'source Git {args[0]} failed: {p.stderr.decode(errors="replace").strip()}')
        return p.stdout

    def git(self, *args):
        return self.raw(*args).decode().strip()

    def ancestor(self, base, head):
        self.git('merge-base', '--is-ancestor', _sha(base), _sha(head))

    def is_ancestor(self, base, head):
        if not (isinstance(base, str) and REV_RE.fullmatch(base)
                and isinstance(head, str) and REV_RE.fullmatch(head)):
            return False
        return self.raw('merge-base', '--is-ancestor', base, head, optional=True) is not None

    def partition_base(self, partition):
        return partition.get('partition_sha', partition['reviewed_sha'])

    def blob(self, commit, path, *, optional=False):
        _sha(commit)
        line = self.git('--literal-pathspecs', 'ls-tree', commit, '--', str(path))
        if not line and optional:
            return None
        require(line.startswith(('100644 blob ', '100755 blob ')), f'missing or unsafe committed source file: {path}')
        return self.raw('cat-file', 'blob', f'{commit}:{path}')

    def paths(self, base, head):
        out = self.raw('diff', '--no-ext-diff', '--no-renames', '--name-only', '-z', base, head)
        return {os.fsdecode(value) for value in out.split(b'\0') if value}


def _runtime(home):
    raw = _read(home / 'SKILL.md')
    header = raw.decode().split('---', 2)
    lines = re.findall(r'^  version:\s*["\']?([0-9.]+)["\']?\s*$', header[1] if len(header) == 3 else '', re.M)
    version = lines[0] if len(lines) == 1 else '(missing or ambiguous)'
    require(version in VERIFY_NODES, f'unsupported execute-plan source runtime {version}')
    inventory = {}
    for root, dirs, files in os.walk(home, followlinks=False):
        for name in dirs + files:
            require(not (Path(root) / name).is_symlink(), f'symlinked pinned runtime entry: {name}')
        for name in files:
            path = Path(root) / name
            # Bytecode is not source evidence and can be written by normal driver processes.
            if '__pycache__' not in path.relative_to(home).parts:
                inventory[str(path.relative_to(home))] = _digest(_read(path))
    return version, _json_digest(inventory)


class _Nodes:
    """Keep exact node paths and loop iterations. Last-status summaries can hide passed gates."""
    def __init__(self, run, record):
        self.rows = []
        self.archived = []
        for one in run.get('loop_rounds', []):
            path = self.path(one['loop_group_path'])
            self.rows.extend((path, node) for node in one['nodes'])
        self.rows.extend(((), n) for n in (record or {}).get('nodes', []))
        for path, node in self.rows:
            require(isinstance(node.get('node_id'), str) and node.get('state') in
                    ('completed', 'failed', 'skipped', 'running', 'pending', 'cancelled', 'paused', 'interrupted'),
                    'unsupported Archon source node shape')

    @staticmethod
    def path(raw):
        path = tuple((p['groupId'], p['iteration']) for p in raw)
        require(all(isinstance(name, str) and type(i) is int and i > 0 for name, i in path),
                'invalid Archon source loop path')
        return path

    def add_archived(self, run_id, run, call):
        details = call('workflow', 'get', run_id, '--events', '--verbose')
        require(details.get('id') == run_id and details.get('status') == run.get('status')
                and details.get('completed_at') == run.get('completed_at'), 'source changed while reading Archon attempts')
        for event in details['events']:
            event_type = event['event_type']
            if event_type not in ('node_completed', 'node_failed'):
                continue
            require(event['workflow_run_id'] == run_id, 'Archon attempt belongs to another run')
            data = event['data']
            path = self.path(data['invocation']['loopPath'])
            attempt = data['attempt']
            self.archived.append((path, {'node_id': event['step_name'],
                                         'state': 'completed' if event_type == 'node_completed' else 'failed',
                                         'output': data.get('node_output'), 'event': event['id'],
                                         'order': event.get('event_order'), 'attempt': attempt['id'],
                                         'checkout': attempt.get('checkoutStart')}))

    def checked_tree(self, git, names, path, commit):
        tree = git.git('rev-parse', f'{commit}^{{tree}}')
        return any(p == path and n['node_id'] in names and n['state'] == 'completed' and isinstance(n['checkout'], dict)
                   and (n['checkout'].get('kind'), n['checkout'].get('commit'), n['checkout'].get('tree'))
                   == ('git', commit, tree) and n['checkout'].get('worktree', {}).get('status') == 'clean'
                   for p, n in self.archived)

    def done(self, *names, path=None, output=None):
        return any(n['node_id'] in names and n['state'] == 'completed'
                   and (path is None or p == path) and (output is None or n.get('output') == output)
                   for p, n in self.rows + self.archived)

    def output(self, path, name):
        found = [n.get('output') for p, n in self.rows
                 if p == path and n['node_id'] == name and n['state'] == 'completed']
        require(len(found) <= 1, f'ambiguous Archon node output: {name}')
        return found[0] if found else None


def _decode(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _child_commit(git, head, parent, subject, *, tree=None):
    git.ancestor(parent, head)
    if tree is not None:
        _sha(tree)
    found = []
    for row in git.git('log', '--first-parent', '--format=%H%x00%P%x00%s%x00%T', f'{parent}..{head}').splitlines():
        sha, parents, title, actual_tree = row.split('\0')
        if parents == parent and title == subject and (tree is None or tree == actual_tree):
            found.append(sha)
    require(len(found) <= 1, 'ambiguous source journal commit')
    return found[0] if found else None


def _append(git, parent, commit, path):
    prior = git.blob(parent, path, optional=True) or b''
    after = git.blob(commit, path)
    require(after.startswith(prior) and len(after) > len(prior), 'source journal commit is not an append')
    return after[len(prior):].decode()


def _intent_tree(git, head, intent, parent, subject, path, *, allowed):
    require(intent.get('parent') == parent and intent.get('subject') == subject, 'source commit intent is mismatched')
    tree = intent.get('tree')
    require(tree is not None or 'prepare' in intent, 'unsupported source commit intent shape')
    commit = _child_commit(git, head, parent, subject, tree=tree)
    if commit is None:
        return None, None
    paths = git.paths(parent, commit)
    require(path in paths and paths <= allowed, 'source journal commit changed unexpected paths')
    entry = _append(git, parent, commit, path)
    if 'prepare' in intent:
        prep = _object(intent['prepare'], 'source journal prepare')
        require(prep.get('entry', '').replace('\r\n', '\n') == entry and
                _digest(git.blob(commit, path)) == prep.get('after'), 'source journal disagrees with write-ahead evidence')
    return commit, entry


def _actors(value):
    fields = ('authorized_by', 'executed_by', 'reason', 'execution')
    require(all(isinstance(value.get(k), str) and value[k].strip() for k in fields)
            and value['execution'] in ('direct-human', 'on-behalf'), 'invalid source human attribution')
    return {k: value[k] for k in fields}


def _plan_result(git, plan, head, nodes, artifacts, digests):
    key = next((k for k in ('acceptance-commit', 'plan-commit') if k in artifacts), None)
    outcomes = ('clean', 'accepted_by_human')
    reported = {n.get('output') for _, n in nodes.rows + nodes.archived
                if n['node_id'] == 'review_plan.plan_result' and n['state'] == 'completed'
                and isinstance(n.get('output'), str) and n['output'] in outcomes}
    if key is None:
        require(not reported, 'missing completed plan review journal artifact')
        return None, None
    intent = _object(artifacts[key], key)
    parent = _sha(intent['parent'])
    result = intent['result']
    expected = ('accepted_by_human',) if key == 'acceptance-commit' else ('clean', 'again')
    require(result in expected and (not reported or reported == {result}), 'unsupported or mismatched plan result')
    journal = plan.with_name(plan.name[:-len('-plan.md')] + '-plan-review.md')
    subject = 'plan review (plan): ' + {'accepted_by_human': 'accepted_by_human',
                                       'clean': 'no findings', 'again': 'apply findings'}[result]
    commit, entry = _intent_tree(git, head, intent, parent, subject, str(journal), allowed={str(plan), str(journal)})
    if commit is None:
        require(not reported, 'completed plan gate has no matching committed review journal')
        return None, 'unlanded source plan journal commit (Git publication blocker)'
    if result not in outcomes or not nodes.done('review_plan.plan_result', output=result):
        return None, None
    require(git.blob(commit, plan) is not None, 'missing accepted plan blob')
    attribution = None
    if result == 'accepted_by_human':
        decision = _object(artifacts.get('acceptance'), 'acceptance')
        require(decision == intent['decision'], 'plan acceptance decision disagrees with commit intent')
        attribution = _actors(decision)
        ctx = _object(decision['context'], 'acceptance context')
        marker = artifacts['run']
        require(all(ctx.get(k) == v for k, v in marker.items()) and ctx.get('head') == parent,
                'acceptance context belongs to another source')
        require(set(ctx['artifacts']) == set(ctx['artifact_sha256'])
                and all(digests.get(f'execute-plan-{k}.json') == v for k, v in ctx['artifact_sha256'].items())
                and ctx['artifacts']['run'] == marker and ctx['artifacts']['plan'] == str(plan),
                'acceptance artifact digest or identity mismatch')
        line = git.git('--literal-pathspecs', 'ls-tree', commit, '--', str(plan)).split('\t', 1)[0]
        require(line == f"{ctx['git_mode']} blob {_sha(ctx['blob'])}"
                and _digest(git.blob(commit, plan)) == ctx['raw_sha256'], 'accepted plan blob or digest mismatch')
        require(entry.startswith(f'\n## plan @ {parent} — accepted_by_human\n')
                and f'    {json.dumps(decision, sort_keys=True, ensure_ascii=False)}\n' in entry,
                'committed plan journal disagrees with human decision')
    value = {'outcome': result, 'head': commit, 'attribution': attribution}
    if result == 'clean':
        require(entry.startswith(f'\n## plan @ {parent}\n') and entry.endswith('\nNo findings.\n'),
                'committed plan journal does not record a clean review')
        round_paths = {p for p, n in nodes.rows if p and n['node_id'] == 'review_plan.plan_result'
                       and n['state'] == 'completed' and n.get('output') == 'clean'}
        for p in sorted(round_paths, reverse=True):
            if nodes.output(p, 'review_plan.plan_sha') == parent:
                report = _decode(nodes.output(p, 'review_plan.plan_receipt'))
                if isinstance(report, dict):
                    require(_clean_report(report), 'clean plan result disagrees with the Archon receipt')
                    value['report'] = report
                    break
    return value, None


def _check_skip(git, code, scope, entry, state, *, audit_heading=None):
    commit = lr.validate_skipped_entry(scope, entry)
    old = entry['from_head']
    target = entry['target']
    heading = f'jump to {target} @ {old} — skipped_by_human'
    auth = _object(entry['authorization'], 'skip authorization')
    actors = _actors(auth)
    require(git.git('show', '-s', '--format=%P%n%s', commit).splitlines() ==
            [old, f'execute-plan: jump to {target} (skipped_by_human)'], 'wrong committed skip parent or subject')
    body = _append(git, old, commit, code)
    objects = [_decode(line[4:]) for line in body.splitlines() if line.startswith('    {')]
    require(body.startswith(f'\n## {heading}\n') and any(isinstance(obj, dict)
            and all(obj.get(k) == entry.get(k) for k in ('authorization', 'from_head', 'target', 'jump_id', 'parent_run_id'))
            and obj.get('created_at') == entry.get('recorded_at')
            and isinstance(obj.get('skipped_modules'), list) and scope in obj['skipped_modules'] for obj in objects),
            'committed skip audit disagrees with skip attribution or scope')
    require(state.get('skip') == {**{k: pm.collapse(v) for k, v in actors.items()}, 'head': old,
            'status': 'skipped_by_human', 'target': target, 'log_heading': audit_heading or heading,
            **{k: entry[k] for k in ('jump_id', 'parent_run_id', 'recorded_at')}}, 'skip journal state disagrees with artifact')


def _partition(git, plan, rev, head, run_id, kind, nodes, artifacts, call, adopted=None):
    partition = artifacts.get('partition')
    completed = _object(artifacts.get('completed', {}), 'completed')
    skipped = _object(artifacts.get('skipped', {}), 'skipped')
    state = artifacts.get('modules-state')
    if partition is None:
        require(not nodes.done('partition', 'adoption_partition')
                and not nodes.done('sizing.partition', path=(('sizing', 1),))
                and not (state is not None or completed or skipped or 'scope' in artifacts),
                'missing source partition artifact for recorded partition progress')
        return None, completed, skipped, state, [], {}
    groups, scopes, resolved, base = lr.validate_partition_and_progress(git, rev, partition, completed, skipped, head)
    require('partition_sha' in partition, 'missing committed source partition audit')
    code, journal = wc.plan_journal_paths(plan)
    state = _object(state, 'modules-state (missing source journal artifact)')
    parent_run = state['run_id']
    require(_uuid(parent_run) and (kind != 'original' or parent_run == run_id), 'source partition identity mismatch')
    historical = 'historical_base' in partition
    if historical:
        require(adopted is not None and adopted['context'].get('partition') is not None,
                'adopted partition lacks its private authorization')
    elif parent_run == run_id:
        require(nodes.done('partition', 'adoption_partition') or nodes.done('sizing.partition', path=(('sizing', 1),)),
                'source partition has no completed Archon gate')
    else:
        _, origin = _evidence_runs(call, parent_run)
        require(origin.get('status') in STOPPED and _absolute(origin['working_path']) == git.cwd
                and origin['metadata']['inputs']['plan'] == str(plan)
                and origin['metadata']['inputs']['rev'] == rev
                and _Nodes(origin, origin.get('terminal_record')).done('partition'),
                'inherited partition has no completed Archon gate')
    reviewed = partition['reviewed_sha']
    prior = git.blob(reviewed, journal, optional=True) or b''
    audit_heading = None
    if historical:
        context = adopted['context']
        audit = partition['partition_sha']
        audit_heading = 'Adopt prior run progress ' + adopted['id']
        before = git.blob(reviewed, code, optional=True) or b''
        after = git.blob(audit, code)
        entry = after[len(before):]
        require(adopted['rev'] == reviewed == rev and context['partition']['modules'] == groups
                and context['partition'].get('historical_base', git.partition_base(context['partition'])) == base
                and git.paths(reviewed, audit) == {str(journal), str(code)}
                and after.startswith(before) and entry.startswith(('\n## ' + audit_heading + '\n').encode())
                and git.blob(audit, journal).startswith(prior + entry)
                and skipped == context['skipped'], 'adopted partition does not match its committed audit')
        prior += entry
    initial = pm.initial_state(plan, parent_run, rev, reviewed, code.name, groups, prior)
    if not historical:
        require(git.paths(reviewed, base) == {str(journal)}
                and git.blob(base, journal) == prior + pm.render_run(initial).encode(),
                'committed partition journal disagrees with source partition groups')
    declarations = []
    units = extract_unit_ids(git.blob(reviewed, plan).decode(), declarations)
    refs = [ref for group in groups for ref in group['refs']]
    if units:
        require(sorted(refs) == sorted(units) and len(set(units)) == len(units),
                'source partition does not cover reviewed plan units')
    else:
        require(all(scope.strip() and '\n' not in scope and scope not in ('plan', 'final-plan') for scope in scopes)
                and ('whole-plan' not in refs or refs == ['whole-plan']), 'invalid source deliverable scopes')
    require(not declarations or len(declarations) == 1 and declarations[0].split() == scopes,
            'source partition differs from the declared module order')
    require(all(state.get(k) == val for k, val in initial.items() if k not in ('modules', 'whole_plan')),
            'invalid source modules journal identity')
    require(isinstance(state['modules'], list) and len(state['modules']) == len(scopes), 'invalid modules journal state')
    for spec, saved in zip(initial['modules'], state['modules']):
        scope = spec['scope']
        require(all(saved.get(k) == spec[k] for k in ('scope', 'refs', 'reason', 'acceptance')),
                'module journal disagrees with committed partition')
        if scope in skipped:
            require(saved.get('status') == pm.SKIPPED_STATUS and saved.get('reviewed_sha') is None
                    and saved.get('verification') is None, 'skipped module journal state disagrees with skip artifact')
            _check_skip(git, code, scope, skipped[scope], saved, audit_heading=audit_heading)
        elif scope in completed or saved.get('status') == 'completed':
            clean = completed.get(scope, (artifacts.get('clean') or [None, None, None])[2])
            require(saved.get('status') == 'completed' and isinstance(saved.get('verification'), dict),
                    'module completion flag has no matching completed journal state')
            reviewed_sha = _sha(saved['reviewed_sha'])
            require(_child_commit(git, head, reviewed_sha, f'code review ({scope}): no findings') == clean and clean,
                    'module completion flag has no matching committed clean review')
            body = _append(git, reviewed_sha, clean, code)
            require(body.startswith(f'\n## {scope} @ {reviewed_sha}\n') and body.endswith('\nNo findings.\n'),
                    'module completion disagrees with committed review journal')
        else:
            require(saved == spec, 'invalid pending module state')
    committed = git.blob(head, journal)
    require(pm.render_with_prior(state, committed, 'modules-state prefix mismatch') == committed,
            'committed source module journal differs from recorded state')
    return partition, completed, skipped, state, scopes, resolved


def _scope(git, plan, rev, head, partition, scopes, resolved, artifacts, nodes, version, adopted=None):
    scope = artifacts.get('scope')
    if scope is None:
        require(not any(k in artifacts for k in ('verified', 'impl-verified', 'review-patch', 'code-commit')),
                'missing active source scope artifact')
        return None, None
    scope = _object(scope, 'source scope')
    name, base = scope['scope'], scope['base']
    require(partition and scope.get('plan') == str(plan), 'scope does not name the approved plan')
    module_path = None
    historical = partition.get('historical_base')
    if name == 'final-plan':
        require((len(scopes) > 1 or historical) and len(resolved) == len(scopes)
                and base == (historical or git.partition_base(partition))
                and scope.get('review_plan') == str(plan), 'invalid final review scope or base')
    else:
        require(name in scopes and scopes.index(name) in (len(resolved), len(resolved) - 1),
                'source scope does not match partition progress')
        i = scopes.index(name)
        group = partition['modules'][i]
        default_base = resolved[scopes[i - 1]] if i else git.partition_base(partition)
        expected_base = st_state.expected_module_base(
            name, default_base, (adopted or {}).get('context'), audit_base=git.partition_base(partition),
        )
        require(base == expected_base
                and scope.get('reason') == group['reason'] and scope.get('acceptance') == group['acceptance']
                and scope.get('review_plan') == (str(plan) if len(scopes) == 1 else None),
                'source scope.base or review controls disagree with committed partition')
        if 'allowed_scope' in scope:
            controls = _object(scope['allowed_scope'], 'allowed_scope')
            protected = controls.get('protected_paths')
            plan_dir = str(plan.parent)
            mandatory = set(wc.protected_path_specs(plan_dir))
            skipped = artifacts.get('skipped', {})
            others = [{'module_index': j + 1, 'scope': other_name, **partition['modules'][j],
                       'status': ('skipped' if other_name in skipped else 'completed') if j < i else 'pending'}
                      for j, other_name in enumerate(scopes) if j != i]
            require(scope.get('refs') == group['refs'] and scope.get('approved_sha') == rev
                    and scope.get('reviewed_sha') == partition['reviewed_sha']
                    and scope.get('module_index') == i + 1 and scope.get('module_count') == len(scopes)
                    and scope.get('is_whole_plan') is (len(scopes) == 1) and scope.get('other_modules') == others
                    and controls.get('editable') == 'Repository files needed to implement and test only the active module, excluding protected paths.'
                    and isinstance(protected, list) and all(isinstance(p, str) and p for p in protected)
                    and mandatory <= set(protected) and controls.get('must_commit_cleanly') is True
                    and controls.get('no_publish') is True
                    and controls.get('excluded_modules') == [s for s in scopes if s != name],
                    'invalid source scope controls')
        else:
            require(version == '0.6.0' and not any(k in scope for k in ('refs', 'approved_sha', 'module_index', 'module_count')),
                    'missing source scope controls')
        found = {p for p, node in nodes.rows + nodes.archived if p and node['node_id'] == 'modules.module'
                 and node['state'] == 'completed' and _decode(node.get('output')) == scope}
        require(len(found) <= 1, 'ambiguous source module loop scope')
        module_path = next(iter(found), None)
    git.ancestor(base, head)
    return scope, module_path


def _patch(git, plan, base, reviewed, *, adopted=False):
    git.ancestor(base, reviewed)
    code, modules = wc.plan_journal_paths(plan)
    if adopted:
        from adoption_ledger import pathspec, review_exclusions
        paths = pathspec(review_exclusions(plan))
    else:
        paths = ['--', '.', f':(exclude){code}', f':(exclude){modules}']
    return git.raw('diff', '--no-ext-diff', '--no-textconv', '--binary', base, reviewed, *paths)


def _patch_metadata(git, plan, head, scope, root, artifacts, digests, *, adopted=False):
    meta = artifacts.get('review-patch')
    if meta is None:
        return None
    meta = _object(meta, 'review patch')
    reviewed = _sha(meta['reviewed_head'])
    git.ancestor(reviewed, head)
    scope_token = re.sub(r'-{2,}', '-', re.sub(r'[^A-Za-z0-9._,/-]+', '-', scope['scope'].strip()).strip('-')) if scope else ''
    if len(scope_token) > 128:
        scope_token = scope_token[:115].rstrip('-') + '-' + _digest(scope_token.encode())[:12]
    require(scope is not None and all(meta.get(k) == scope.get(k) for k in ('scope', 'base', 'review_plan'))
            and meta.get('scope_token') == scope_token, 'review patch scope or base mismatch')
    file = root / 'execute-plan-review.diff'
    require(meta.get('patch_file') == str(file), 'source review patch path mismatch')
    raw = _read(file)
    require(type(meta.get('patch_bytes')) is int and meta['patch_bytes'] == len(raw)
            and meta.get('patch_sha256') == _digest(raw) and raw == _patch(git, plan, meta['base'], reviewed, adopted=adopted),
            'source review patch digest or reviewed Git range mismatch')
    digests[file.name] = _digest(raw)
    return meta


def _unexcluded_scope_changes(git, plan, scope, base, rev, adopted):
    code, journal = wc.plan_journal_paths(plan)
    controls = scope.get('allowed_scope') or {}
    specs = controls.get('protected_paths', [])
    exclusions = {str(code), str(journal)}
    adoption_active = ((adopted or {}).get('context') or {}).get('active') or {}
    if adopted and (adoption_active.get('scope') == scope['scope'] or scope['scope'] == 'final-plan'):
        allowed_metadata = {str(plan), str(plan.with_name(plan.stem + '-review.md'))}
        exclusions |= allowed_metadata - git.paths(adopted['rev'], rev)
    changes = git.paths(base, rev) - exclusions
    has_protected = any(wc.is_protected_path(pathname, str(plan.parent), specs) for pathname in changes)
    return changes, has_protected


def _gate_artifacts(git, head, plan, scope, path, nodes, version, artifacts, reviews, inherited=None, adopted=None):
    """Only expose implementation/fix artifacts when a deterministic gate corroborates them."""
    for key in ('verified', 'impl-verified'):
        receipt = artifacts.get(key)
        if receipt is None:
            if path is not None:
                if key == 'verified':
                    require(not nodes.done(*(f'modules.{n}' for n in VERIFY_NODES[version]), path=path),
                            f'missing source {key} gate artifact')
                else:
                    verified_done = (
                        nodes.done('modules.reuse_impl_verified', 'modules.impl_reconcile_verified', path=path)
                        or any(
                            p == path and n['node_id'] == 'modules.impl_verified' and n['state'] == 'completed'
                            and n.get('output') != 'reconcile'
                            for p, n in nodes.rows + nodes.archived
                        )
                    )
                    require(not verified_done, f'missing source {key} gate artifact')
            continue
        require(scope and isinstance(receipt, list) and len(receipt) == 3
                and receipt[:2] == [scope['scope'], scope['base']], f'invalid {key} scope/base')
        _, base, checked = receipt
        git.ancestor(base, checked)
        git.ancestor(checked, head)
        changes, has_protected = _unexcluded_scope_changes(git, plan, scope, base, checked, adopted)
        require(changes or scope['scope'] == 'final-plan', 'source verification records empty implementation')
        require(not has_protected, 'source verification changed a protected path')
        names = VERIFY_NODES[version] if key == 'verified' else ('impl_verified', 'reuse_impl_verified',
                                                                  'impl_reconcile_verified')
        allowed = path is not None and nodes.checked_tree(git, {f'modules.{n}' for n in names}, path, checked)
        if key == 'verified':
            allowed = allowed or any(r['commit'] == checked and r['outcome'] in ('clean', 'fixed') for r in reviews)
        if not allowed and adopted:
            allowed = nodes.checked_tree(git, {'adoption_verified', 'adopted_simplify_verified',
                                               'adopted_simplify_skipped'}, (), checked)
        if not allowed and inherited is not None:
            allowed = inherited(key, receipt)
        require(allowed, f'source {key} artifact has no matching completed Archon gate')
    verified = artifacts.get('verified')
    impl = artifacts.get('impl-verified')
    gate = verified or impl
    if gate:
        verification = _object(artifacts.get('verification'), 'verification (missing source gate evidence)')
        require([verification.get(k) for k in ('scope', 'base', 'sha')] == gate
                and isinstance(verification.get('driver'), list) and 'git diff --check' in verification['driver']
                and all(isinstance(check, str) and check.strip() for check in verification['driver']),
                'verification metadata disagrees with verified scope/base/commit or driver checks')
    else:
        artifacts.pop('verification', None)
    if 'simplify' in artifacts:
        simp = _object(artifacts['simplify'], 'simplify')
        if not verified:
            artifacts.pop('simplify')
        else:
            require(impl and [simp.get('scope'), simp.get('base'), simp.get('impl_head')] == impl
                    and simp.get('status') in ('applied', 'skipped', 'no_op')
                    and (simp.get('head') == verified[2] or any(r['commit'] == verified[2] for r in reviews)),
                    'simplification disagrees with verified implementation and commit')
    if 'impl-handoff' in artifacts:
        handoff = _object(artifacts['impl-handoff'], 'implementation handoff')
        if not impl:
            artifacts.pop('impl-handoff')
        else:
            require([handoff.get(k) for k in ('scope', 'base', 'impl_head')] == impl,
                    'implementation handoff disagrees with verification')
    if not (impl or verified):
        artifacts.pop('implemented', None)
    elif 'implemented' in artifacts:
        implemented = artifacts['implemented']
        require(isinstance(implemented, list) and len(implemented) == 2 and implemented[0] == scope['scope']
                and isinstance(implemented[1], list) and all(isinstance(v, str) for v in implemented[1]),
                'implemented artifact does not match verified scope')


def _clean_report(report):
    return (isinstance(report, dict) and report.get('coverage_complete') is True
            and report.get('findings') == []
            and all(not report.get(k) for k in ('blockers', 'decisions', 'missing_tasks', 'prerequisites')))


def _reviews(git, plan, head, scope, module_path, nodes, artifacts, meta, *, adopted=False):
    if scope is None:
        return [], None
    recovery = artifacts.get('recovery')
    recovery = _object(recovery, 'recovery') if recovery is not None else {}
    intent = artifacts.get('code-commit')
    intent_commit = None
    if intent is not None:
        intent = _object(intent, 'code-commit')
        require((intent.get('scope'), intent.get('base')) == (scope['scope'], scope['base'])
                and intent.get('result') in ('again', 'clean'), 'source code-commit scope or result mismatch')
        parent = _sha(intent['parent'])
        code, journal = wc.plan_journal_paths(plan)
        suffix = 'no findings' if intent['result'] == 'clean' else 'apply findings'
        subject = f'code review ({scope["scope"]}): {suffix}'
        if suffix == 'no findings':
            intent_commit, _ = _intent_tree(git, head, intent, parent, subject, str(code),
                                            allowed={str(code), str(journal)})
        else:
            require(intent.get('subject') == subject, 'source findings commit intent subject mismatch')
            intent_commit = _child_commit(git, head, parent, subject, tree=intent.get('tree'))
    reviews = []
    code, journal = wc.plan_journal_paths(plan)
    paths = sorted({p for p, _ in nodes.rows if p and (
        (module_path is not None and p[:-1] == module_path and p[-1][0] == 'review_code')
        or (scope['scope'] == 'final-plan' and len(p) == 1 and p[0][0] == 'final_review')
        or (module_path is None and scope['scope'] != 'final-plan' and len(p) == 1
            and p[0][0] == 'continued_module_review'))})
    for path in paths:
        prefix = '.'.join(name for name, _ in path) + '.'
        reviewed = nodes.output(path, prefix + 'code_sha')
        resumed_fix = reviewed is None and nodes.output(path, prefix + 'code_route') == 'fix'
        if resumed_fix:
            reviewed = nodes.output(path, prefix + 'fix_sha')
        if reviewed is None:
            continue
        reviewed = _sha(reviewed)
        git.ancestor(scope['base'], reviewed)
        git.ancestor(reviewed, head)
        receipt = _decode(nodes.output(path, prefix + 'code_receipt'))
        report = receipt if isinstance(receipt, dict) else _decode(nodes.output(
            path, prefix + ('fix_context' if resumed_fix else 'code_review')))
        if recovery.get('kind') == 'code' and recovery.get('sha') == reviewed and recovery.get('scope') == scope:
            report = recovery.get('report', report)
        result = nodes.output(path, prefix + 'code_result') or nodes.output(path, prefix + 'code_commit')
        action = nodes.output(path, prefix + 'code_action')
        patch_hash = meta['patch_sha256'] if meta is not None and meta['reviewed_head'] == reviewed else None
        outcome = 'incomplete'
        commit = verification = None
        if result in ('clean', 'again') or action == 'clean':
            clean = result == 'clean' or (action == 'clean' and result is None)
            subject = f'code review ({scope["scope"]}): ' + ('no findings' if clean else 'apply findings')
            commit = _child_commit(git, head, reviewed, subject)
            require(commit is not None, 'completed source code review has no matching Git commit')
            entry = _append(git, reviewed, commit, code)
            require(entry.startswith(f'\n## {scope["scope"]} @ {reviewed}\n'), 'code review journal scope/head mismatch')
            if clean:
                require(entry.endswith('\nNo findings.\n') and git.paths(reviewed, commit) <= {str(code), str(journal)}
                        and _clean_report(report),
                        'clean node is not corroborated by a clean report and committed journal')
            else:
                require(isinstance(report, dict) and report.get('findings')
                        and nodes.done(prefix + 'fix_verified', path=path), 'findings commit lacks a completed fix gate')
            outcome = 'clean' if clean else 'fixed'
            patch_hash = _digest(_patch(git, plan, scope['base'], reviewed, adopted=adopted))
            if intent_commit == commit:
                verification = intent.get('verification')
        elif action == 'fix' and nodes.done(prefix + 'code_receipt', path=path) and isinstance(report, dict):
            outcome = 'findings'
        if report is not None or patch_hash is not None or commit is not None:
            reviews.append(dict(scope=scope['scope'], round=path[-1][1], base=scope['base'], reviewed=reviewed,
                                report=report, outcome=outcome, commit=commit, patch_sha256=patch_hash,
                                verification=verification))
    if meta is not None:
        require(any(r['reviewed'] == meta['reviewed_head'] for r in reviews),
                'source review patch has no matching Archon review round')
    if recovery.get('kind') == 'code':
        require(recovery.get('scope') == scope and any(r['reviewed'] == recovery.get('sha') for r in reviews),
                'source recovery disagrees with active scope or Archon review round')
    fix = artifacts.get('fix-receipt')
    if fix is not None:
        fix = _object(fix, 'fix receipt')
        matching = [r for r in reviews if r['outcome'] == 'findings' and (r['scope'], r['base'], r['reviewed']) ==
                    (fix.get('scope'), fix.get('base'), fix.get('sha')) and r['report'] == fix.get('report')]
        require(matching, 'source fix receipt has no corroborated findings round')
    if intent is not None and intent_commit is None:
        return reviews, 'unlanded source code journal commit (Git publication blocker)'
    return reviews, None


def _resume_answers_decision(resume, required_questions=()):
    if not isinstance(resume, dict):
        return False
    resume_qs = resume.get('decision_questions') or []
    return (
        resume.get('answers_decision') is True
        and isinstance(resume.get('note'), str) and bool(resume['note'].strip())
        and isinstance(resume_qs, list)
        and set(required_questions) <= set(resume_qs)
    )


def _validate_archived_blocker(git, root, artifacts, digests, head, *, kind='original', required=False):
    if 'stage-blocker' in artifacts:
        return None
    history = artifacts.get('stage-blocker-history')
    resume = artifacts.get('stage-resume')
    if not required and isinstance(resume, dict):
        # provider_switch.seed_switch copies stage-resume into the child without local blocker history.
        if history is None and kind == 'switch':
            return None
        # Post-resume commits can advance HEAD before a gate retires stage-resume.
        resume_head = resume.get('head')
        if isinstance(resume_head, str) and resume_head != head and git.is_ancestor(resume_head, head):
            return None
    must_validate = required or (isinstance(resume, dict) and resume.get('prior_blocker') is not None)
    if not must_validate and (history is None or resume is None):
        return None
    try:
        return _check_archived_blocker(root, artifacts, digests, head, history, resume)
    except ValueError:
        if must_validate:
            raise
        return None


def _check_archived_blocker(root, artifacts, digests, head, history, resume):
    if not (isinstance(history, list) and history and isinstance(history[-1], dict) and isinstance(resume, dict)):
        raise ValueError('missing source artifact from Archon terminal record: execute-plan-stage-blocker.json')
    archived = history[-1]
    target = resume.get('target')
    spec = sb.RESUME_TARGET_SPECS.get(target) if isinstance(target, str) else None
    require(spec is not None, 'archived stage blocker has invalid stage-resume target')
    stage = archived.get('stage')
    module = archived.get('module')
    require(isinstance(stage, str) and bool(stage.strip())
            and sb.target_matches_stage(target, stage, include_reconcile_on_implement=True),
            'archived stage blocker stage does not match stage-resume target')
    expected_resolutions = {spec['resolution']}
    if target == 'implement' and sb.target_matches_stage('impl_reconcile', stage):
        expected_resolutions.add(sb.RESUME_TARGET_SPECS['impl_reconcile']['resolution'])
    require(archived.get('resolution') in expected_resolutions,
            'archived stage blocker resolution does not match stage-resume target')
    require(isinstance(module, str) and bool(module.strip()) and resume.get('module') == module,
            'archived stage blocker module does not match stage-resume')
    obs = _object(archived.get('observed_git'), 'archived stage blocker observed_git')
    require(obs.get('head') == head and resume.get('head') == head,
            'archived stage blocker or stage-resume HEAD does not match source HEAD')
    pre_partition = stage.startswith('review_plan.') or stage in ('size_modules', 'partition')
    obs_base = obs.get('base')
    resume_base = resume.get('base')
    base_matches = obs_base == resume_base or (
        pre_partition and obs_base is None and isinstance(resume_base, str) and bool(REV_RE.fullmatch(resume_base))
    )
    require(base_matches, 'archived stage blocker or stage-resume base mismatch')
    ev_raw = archived.get('evidence_file')
    require(isinstance(ev_raw, str) and bool(ev_raw.strip()),
            'archived stage blocker is missing evidence_file')
    ev_path = _absolute(ev_raw)
    require(ev_path.parent == root and ev_path.name.startswith('execute-plan-stage-evidence-')
            and ev_path.name in digests,
            'archived stage blocker evidence file is missing or belongs to another run/stage')
    evidence = _object(artifacts.get(ev_path.stem.removeprefix('execute-plan-')), 'archived stage evidence')
    require(evidence.get('stage') == stage and evidence.get('module') == module,
            'archived stage evidence scope mismatch')
    ev_cat = evidence.get('category')
    if archived.get('category') == 'human_decision_required':
        require(_resume_answers_decision(resume, _string_list(archived.get('decision_questions'))),
                'archived human_decision_required blocker lacks a valid recorded decision in stage-resume')
    return {'archived': archived, 'evidence_file': ev_path.name, 'evidence_category': ev_cat, 'resume': resume}


def _latest_implement_receipt(path, nodes):
    if path is None:
        return None, None
    agents = [n for p, n in nodes.archived if p == path and n['node_id'] == 'modules.implement'
              and n['state'] == 'completed' and type(n['order']) is int]
    if not agents:
        return None, None
    latest = max(agents, key=lambda n: n['order'])
    receipt = _decode(latest.get('output'))
    return (latest, receipt) if isinstance(receipt, dict) else (latest, None)


def _active_adopted_audit(adopted, partition, artifacts, scope_name):
    adopted_active = ((adopted or {}).get('context') or {}).get('active') or {}
    audit = (
        partition['partition_sha']
        if isinstance(partition, dict) and 'historical_base' in partition
        and isinstance(partition.get('partition_sha'), str)
        else (artifacts.get('adoption') or artifacts.get('adoption-baseline') or {}).get('audit')
    )
    return audit if (adopted and adopted_active.get('scope') == scope_name and audit) else None


def _implementation_delivery(git, plan, head, scope, path, nodes, artifacts, *,
                             adopted=None, partition=None, resumed_blocker=None, latest_impl=None):
    if path is None or 'verified' in artifacts or 'impl-verified' in artifacts:
        return None, None
    active_blocker = artifacts.get('stage-blocker')
    reconcile_stages = ('modules.impl_reconcile', 'modules.impl_reconcile_verified')
    if ('impl-reconcile' in artifacts
            or (isinstance(active_blocker, dict) and active_blocker.get('stage') in reconcile_stages)
            or (resumed_blocker and resumed_blocker['archived'].get('stage') in reconcile_stages)):
        return None, None
    latest, receipt = _latest_implement_receipt(path, nodes) if latest_impl is None else latest_impl
    if not isinstance(receipt, dict):
        return None, None
    resume = artifacts.get('stage-resume')
    resumed_hd = bool(
        resumed_blocker
        and resumed_blocker['archived'].get('category') == 'human_decision_required'
        and scope is not None and resumed_blocker['archived'].get('module') == scope['scope']
    ) or bool(
        'stage-blocker' not in artifacts and scope is not None
        and isinstance(resume, dict)
        and resume.get('module') == scope['scope'] and resume.get('base') == scope['base']
        and git.is_ancestor(resume.get('head'), head)
        and _resume_answers_decision(resume, sb.receipt_questions(receipt))
    )
    blocker = receipt.get('blocker')
    if isinstance(blocker, dict) and blocker.get('category') in sb.HARD_BLOCKER_CATEGORIES:
        return None, blocker['category']
    if isinstance(blocker, dict) and blocker.get('category') == 'human_decision_required':
        return None, None if resumed_hd else 'human_decision_required'
    if (receipt.get('status') != 'complete' or receipt.get('not_published') is not True or blocker is not None
            or not isinstance(receipt.get('verification'), str) or not receipt['verification'].strip()):
        return None, None
    handoff = receipt.get('handoff') or {}
    if isinstance(handoff, dict) and any(isinstance(c, dict) and c.get('routing') == 'blocker'
                                        for c in handoff.get('settled_decision_conflicts', [])):
        return None, None if resumed_hd else 'human_decision_required'
    gate = [n for p, n in nodes.archived if p == path and n['node_id'] in ('modules.verified', 'modules.impl_verified')
            and type(n['order']) is int and n['order'] > latest['order']]
    if not gate:
        return None, None  # No independent observation of the delivered checkout.
    checkout = min(gate, key=lambda n: n['order'])['checkout']
    if (not isinstance(checkout, dict) or checkout.get('kind') != 'git'
            or checkout.get('worktree', {}).get('status') != 'clean'):
        return None, None
    checked = _sha(checkout['commit'])
    base = scope['base']
    git.ancestor(base, checked)
    git.ancestor(checked, head)
    require(git.git('rev-parse', f'{checked}^{{tree}}') == checkout.get('tree'),
            'implementation delivery checkout tree disagrees with Git')
    specs = scope.get('allowed_scope', {}).get('protected_paths', [])
    audit = _active_adopted_audit(adopted, partition, artifacts, scope['scope'])
    protected_start = audit if audit else base
    if any(wc.is_protected_path(p, str(plan.parent), specs) for p in git.paths(protected_start, checked)):
        return None, 'source implementation delivery changed a protected path'
    changed, has_protected = _unexcluded_scope_changes(git, plan, scope, base, checked, adopted)
    if has_protected:
        return None, 'source implementation delivery changed a protected path'
    if not changed:
        return None, None
    pending = artifacts.get('impl-handoff')
    if pending is not None:
        pending = _object(pending, 'pending implementation handoff')
        require([pending.get(k) for k in ('scope', 'base', 'pending_head', 'pending_receipt')]
                == [scope['scope'], base, checked, receipt], 'pending implementation handoff disagrees with delivery')
    return {'scope': scope['scope'], 'base': base, 'head': checked, 'attempt': latest['attempt']}, None


def _string_list(value):
    if isinstance(value, str) and value.strip():
        return [value.strip()]
    if isinstance(value, list):
        return [item.strip() for item in value if isinstance(item, str) and item.strip()]
    return []


def _partial_receipt_summary(raw_receipt, source_blocker, stage_resume):
    receipt = raw_receipt if isinstance(raw_receipt, dict) else {}
    blocker = receipt.get('blocker') if isinstance(receipt.get('blocker'), dict) else {}
    sb_doc = source_blocker if isinstance(source_blocker, dict) else {}
    sr_doc = stage_resume if isinstance(stage_resume, dict) else {}
    verification = receipt.get('verification')
    if not (isinstance(verification, str) and verification.strip()):
        verification = None
    elif len(verification) > 4000:
        verification = verification[:4000] + '...'
    done = _string_list(receipt.get('done'))
    todo = _string_list(receipt.get('todo')) or _string_list(receipt.get('to_do')) or _string_list(receipt.get('remaining'))
    questions = list(dict.fromkeys([
        *_string_list(sb_doc.get('decision_questions')),
        *sb.receipt_questions(receipt),
    ]))
    ev = receipt.get('verification_evidence')
    verification_evidence = ev[:8] if isinstance(ev, list) and ev else []
    note_parts = [
        val.strip()
        for val in (sr_doc.get('note'), sr_doc.get('supplemental_note'))
        if isinstance(val, str) and val.strip()
    ]
    note = '\n'.join(dict.fromkeys(note_parts)) or None
    summary = {
        'status': receipt.get('status'),
        'verification': verification,
        'done': done,
        'todo': todo,
        'blocker_category': sb_doc.get('category') or blocker.get('category'),
        'blocker_reason': sb_doc.get('reason') or blocker.get('reason'),
        'decision_questions': questions,
        'unblock_condition': sb_doc.get('unblock_condition') or blocker.get('unblock_condition'),
        'verification_evidence': verification_evidence,
        'resume_note': note,
    }
    return summary


def _landed_code_commit(git, plan, head, scope, artifacts):
    intent = artifacts.get('code-commit')
    if not isinstance(intent, dict) or intent.get('tree') is None:
        return None
    if (intent.get('scope'), intent.get('base')) != (scope['scope'], scope['base']):
        return None
    result = intent.get('result')
    if result not in ('again', 'clean'):
        return None
    parent = intent.get('parent')
    if not (isinstance(parent, str) and REV_RE.fullmatch(parent) and git.is_ancestor(parent, head)):
        return None
    suffix = 'no findings' if result == 'clean' else 'apply findings'
    subject = f'code review ({scope["scope"]}): {suffix}'
    if intent.get('subject') != subject:
        return None
    commit = _child_commit(git, head, parent, subject, tree=intent.get('tree'))
    if commit is None:
        return None
    code, _ = wc.plan_journal_paths(plan)
    try:
        entry = _append(git, parent, commit, code)
    except ValueError:
        return None
    if not entry.startswith(f'\n## {scope["scope"]} @ {parent}\n'):
        return None
    return parent, commit


def _partial_implementation(git, plan, head, scope, path, nodes, artifacts, adopted, resumed_blocker,
                            *, partition=None, latest_impl=None, completed=None, reviews=(),
                            inherited_verified=None):
    if scope is None or scope.get('scope') == 'final-plan' or scope.get('scope') in (completed or ()):
        return None, None
    base = scope['base']
    if base == head:
        return None, None
    audit = _active_adopted_audit(adopted, partition, artifacts, scope['scope'])
    protected_start = audit if audit else base
    if isinstance(inherited_verified, str) and git.is_ancestor(protected_start, inherited_verified):
        protected_start = inherited_verified
    for review in reviews or ():
        commit = review.get('commit')
        if (review.get('scope') == scope['scope'] and review.get('base') == base
                and review.get('outcome') in ('clean', 'fixed') and isinstance(commit, str)
                and git.is_ancestor(protected_start, commit)):
            protected_start = commit
    specs = (scope.get('allowed_scope') or {}).get('protected_paths', [])
    landed = _landed_code_commit(git, plan, head, scope, artifacts)
    if landed is not None:
        cc_parent, cc_commit = landed
        if (git.is_ancestor(protected_start, cc_parent) and git.is_ancestor(cc_parent, cc_commit)
                and not any(wc.is_protected_path(p, str(plan.parent), specs)
                            for p in git.paths(protected_start, cc_parent))):
            protected_start = cc_commit
    if any(wc.is_protected_path(pathname, str(plan.parent), specs) for pathname in git.paths(protected_start, head)):
        return None, 'protected_path'
    changed, has_protected = _unexcluded_scope_changes(git, plan, scope, base, head, adopted)
    if has_protected:
        return None, 'protected_path'
    if not changed:
        return None, None
    source_blocker = None
    stage_resume = None
    active_blocker = artifacts.get('stage-blocker')
    if (isinstance(active_blocker, dict) and active_blocker.get('module') == scope['scope']
            and str(active_blocker.get('stage') or '').startswith(('modules.', 'continued_module_review.'))):
        source_blocker = active_blocker
    elif (resumed_blocker and resumed_blocker['archived'].get('module') == scope['scope']
          and str(resumed_blocker['archived'].get('stage') or '').startswith(('modules.', 'continued_module_review.'))):
        source_blocker = resumed_blocker['archived']
        stage_resume = resumed_blocker['resume']
    if stage_resume is None:
        for candidate in (
            artifacts.get('stage-resume'),
            active_blocker.get('instructions') if isinstance(active_blocker, dict) else None,
        ):
            if (isinstance(candidate, dict)
                    and candidate.get('target') in ('implement', 'impl_reconcile')
                    and candidate.get('module') == scope['scope']
                    and candidate.get('base') == base
                    and git.is_ancestor(candidate.get('head'), head)):
                stage_resume = candidate
                break
    blocker_stage = str(source_blocker.get('stage') or '') if isinstance(source_blocker, dict) else ''
    raw_receipt = (
        source_blocker.get('raw_receipt')
        if isinstance(source_blocker, dict) and blocker_stage.startswith(('modules.impl', 'modules.verified'))
        else None
    )
    if not isinstance(raw_receipt, dict):
        _, raw_receipt = _latest_implement_receipt(path, nodes) if latest_impl is None else latest_impl
    return {
        'scope': scope['scope'],
        'base': base,
        'head': head,
        'receipt': _partial_receipt_summary(raw_receipt, source_blocker, stage_resume),
    }, None


def _blocker_hard_category(blocker, artifacts, *, evidence_category=None):
    if not isinstance(blocker, dict) or blocker.get('status') != 'blocked':
        return None
    ev = None
    ev_raw = blocker.get('evidence_file')
    if isinstance(ev_raw, str) and ev_raw.strip():
        ev_key = Path(ev_raw).stem.removeprefix('execute-plan-')
        ev = artifacts.get(ev_key)
    return sb.blocker_hard_category(blocker, evidence=ev, evidence_category=evidence_category)


def _unsuperseded_resumed_hard_blocker(artifacts, *, scope=None, partition=None, plan_result=None,
                                       reviews=(), git=None):
    history = artifacts.get('stage-blocker-history')
    if not (isinstance(history, list) and history and isinstance(history[-1], dict)):
        return None
    last = history[-1]
    res = last.get('resolution')
    if not (isinstance(res, str) and res.startswith('resumed_')):
        return None
    hard = _blocker_hard_category(last, artifacts)
    if not hard:
        return None
    stage = str(last.get('stage') or '')
    mod = last.get('module')
    obs = last.get('observed_git') if isinstance(last.get('observed_git'), dict) else {}
    obs_base = obs.get('base')
    obs_head = obs.get('head')
    if sb.target_matches_stage('plan_review', stage):
        return hard if (plan_result is None and partition is None and scope is None) else None
    if sb.target_matches_stage('size_modules', stage):
        return hard if (partition is None and scope is None) else None
    if not (isinstance(scope, dict) and scope.get('scope') == mod and scope.get('base') == obs_base):
        resume = artifacts.get('stage-resume')
        if (scope is None and isinstance(resume, dict)
                and resume.get('module') == mod and obs_head == resume.get('head')):
            return hard
        return None
    if sb.target_matches_stage('impl_reconcile', stage):
        return hard if ('impl-verified' not in artifacts and 'verified' not in artifacts) else None
    if sb.target_matches_stage('simplify', stage) or stage == 'modules.verified':
        return hard if 'verified' not in artifacts else None
    if sb.target_matches_stage('code_review', stage) or sb.target_matches_stage('fix_code', stage):
        superseded = any(
            r.get('scope') == mod and r.get('base') == obs_base
            and r.get('outcome') in ('clean', 'fixed')
            and isinstance(r.get('commit'), str) and r['commit'] != obs_head
            and git is not None and git.is_ancestor(obs_head, r['commit'])
            for r in (reviews or ())
        )
        if not superseded and sb.target_matches_stage('code_review', stage):
            fix = artifacts.get('fix-receipt')
            if (isinstance(fix, dict)
                    and (fix.get('scope'), fix.get('base'), fix.get('sha')) == (mod, obs_base, obs_head)):
                superseded = any(
                    r.get('scope') == mod and r.get('base') == obs_base
                    and r.get('reviewed') == obs_head and r.get('outcome') == 'findings'
                    and r.get('report') == fix.get('report')
                    for r in (reviews or ())
                )
        return None if superseded else hard
    return hard


def _recovery_decisions_answered(recovery, decisions, resume, scope):
    if not (isinstance(recovery, dict) and isinstance(resume, dict) and isinstance(decisions, list) and decisions):
        return False
    questions = _string_list(decisions)
    if len(questions) != len(decisions) or not _resume_answers_decision(resume, questions):
        return False
    rec_sha = recovery.get('sha')
    if not (isinstance(rec_sha, str) and resume.get('head') == rec_sha):
        return False
    if recovery.get('kind') == 'code':
        return (
            resume.get('target') == 'code_review'
            and isinstance(scope, dict) and recovery.get('scope') == scope
            and resume.get('module') == scope.get('scope')
            and resume.get('base') == scope.get('base')
        )
    if recovery.get('kind') == 'plan':
        return resume.get('target') == 'plan_review' and resume.get('module') == 'plan'
    return False


def _blocked(record, artifacts, *, resumed_blocker=None, scope=None, partition=None, plan_result=None,
             reviews=(), git=None):
    blocker = artifacts.get('stage-blocker')
    hard = _blocker_hard_category(blocker, artifacts)
    if hard:
        return hard
    resume = artifacts.get('stage-resume')
    prior = resume.get('prior_blocker') if ('stage-blocker' not in artifacts and isinstance(resume, dict)) else None
    if resumed_blocker is not None:
        hard = _blocker_hard_category(
            resumed_blocker['archived'], artifacts,
            evidence_category=resumed_blocker.get('evidence_category'),
        )
        if hard:
            return hard
    else:
        if isinstance(prior, dict):
            for key in ('category', 'evidence_category'):
                if prior.get(key) in sb.HARD_BLOCKER_CATEGORIES:
                    return prior[key]
        if 'stage-blocker' not in artifacts:
            hard = _unsuperseded_resumed_hard_blocker(
                artifacts, scope=scope, partition=partition, plan_result=plan_result,
                reviews=reviews, git=git,
            )
            if hard:
                return hard
    failed_errors = [
        str(node.get('error') or '')
        for node in (record or {}).get('nodes', [])
        if node.get('state') == 'failed'
    ]
    for error in failed_errors:
        if re.search(r'git hook stopped|git hook failed|pre-commit hook failed|protected path\(s\) modified|modified protected workflow', error, re.I):
            return 'source Git hook or protected path blocker'
        if re.search(r'\bsafety[_ ]refusal\b', error, re.I):
            return 'safety_refusal'
    recovery = artifacts.get('recovery')
    report = recovery.get('report') if isinstance(recovery, dict) else None
    report = report if isinstance(report, dict) else None
    external = report.get('external_review') if report is not None else None
    if isinstance(external, dict) and external.get('failure_class') == 'safety_refusal':
        return 'source review recorded a safety refusal'
    if isinstance(blocker, dict) and blocker.get('status') == 'blocked' and blocker.get('category') == 'human_decision_required':
        return 'human_decision_required'
    prior_hd = isinstance(prior, dict) and prior.get('category') == 'human_decision_required'
    resumed_hd = bool(
        resumed_blocker and resumed_blocker['archived'].get('category') == 'human_decision_required'
    ) or (prior_hd and _resume_answers_decision(resume, prior.get('decision_questions') or ()))
    if report is not None and report.get('decisions'):
        if 'stage-blocker' in artifacts or not _recovery_decisions_answered(recovery, report['decisions'], resume, scope):
            return 'human_decision_required'
    if not resumed_hd and any(re.search(r'\bhuman_decision_required\b', err, re.I) for err in failed_errors):
        return 'human_decision_required'
    if resumed_blocker is None and prior_hd and not resumed_hd:
        return 'human_decision_required'
    return None


def _human_decision_blocker(record, artifacts, path, nodes, blocked, *, latest_impl=None):
    if blocked != 'human_decision_required':
        return None
    blocker = artifacts.get('stage-blocker')
    questions = []
    stage = module = reason = None
    if isinstance(blocker, dict) and blocker.get('status') == 'blocked' and blocker.get('category') == 'human_decision_required':
        stage = blocker.get('stage')
        module = blocker.get('module')
        reason = blocker.get('reason')
        questions.extend(_string_list(blocker.get('decision_questions')))
        questions.extend(sb.receipt_questions(blocker.get('raw_receipt')))
    recovery = artifacts.get('recovery')
    rec_report = recovery.get('report') if isinstance(recovery, dict) else None
    if isinstance(rec_report, dict) and rec_report.get('decisions'):
        questions.extend(_string_list(rec_report.get('decisions')))
        if module is None:
            rec_scope = recovery.get('scope')
            module = rec_scope.get('scope') if isinstance(rec_scope, dict) else (rec_scope if isinstance(rec_scope, str) else None)
        if stage is None and recovery.get('kind') in ('code', 'plan'):
            stage = 'code_receipt' if recovery['kind'] == 'code' else 'plan_receipt'
    resume = artifacts.get('stage-resume')
    prior = resume.get('prior_blocker') if ('stage-blocker' not in artifacts and isinstance(resume, dict)) else None
    if isinstance(prior, dict) and prior.get('category') == 'human_decision_required':
        questions.extend(_string_list(prior.get('decision_questions')))
        module = module or resume.get('module')
        stage = stage or resume.get('resume_from')
        reason = reason or prior.get('reason')
    _, receipt = _latest_implement_receipt(path, nodes) if latest_impl is None else latest_impl
    if isinstance(receipt, dict):
        questions.extend(sb.receipt_questions(receipt))
        if reason is None and isinstance(receipt.get('blocker'), dict):
            reason = receipt['blocker'].get('reason')
    if not questions and isinstance(reason, str) and reason.strip():
        questions.append(reason.strip())
    if not questions:
        for node in (record or {}).get('nodes', []):
            if node.get('state') == 'failed' and re.search(r'\bhuman_decision_required\b', str(node.get('error') or ''), re.I):
                questions.append(str(node['error']).strip())
                stage = stage or node.get('node_id')
                break
    return {
        'category': 'human_decision_required',
        'stage': stage,
        'module': module,
        'reason': reason,
        'questions': list(dict.fromkeys(questions)),
    }


def _inherited_plan_result(git, gitdir, plan, rev, head, run_id, state, lineage, call, ancestors):
    candidates = [state.get('run_id') if isinstance(state, dict) else None]
    root_id = lineage.get('root_run_id')
    if root_id is not None:
        candidates.extend((root_id, lineage.get('parent_run_id')))
    seen = set()
    for anc_id in candidates:
        if not (_uuid(anc_id) and anc_id != run_id and anc_id not in ancestors and anc_id not in seen):
            continue
        seen.add(anc_id)
        _, anc_run = _evidence_runs(call, anc_id)
        anc_meta = anc_run.get('metadata') or {}
        anc_inputs = anc_meta.get('inputs') or {}
        if not (anc_run.get('status') in STOPPED
                and _absolute(anc_run['working_path']) == git.cwd
                and anc_inputs.get('plan') == str(plan)
                and anc_inputs.get('rev') == rev):
            continue
        anc_root = _absolute(anc_run['output_root']) / 'artifacts' / 'runs' / anc_id
        if not (anc_root == anc_root.resolve() and anc_root.is_dir()):
            continue
        anc_artifacts, anc_digests = {}, {}
        for path in sorted(anc_root.glob('execute-plan-*')):
            data = _read(path)
            anc_digests[path.name] = _digest(data)
            if path.suffix == '.json':
                anc_artifacts[path.stem.removeprefix('execute-plan-')] = json.loads(data)
        anc_nodes = _Nodes(anc_run, anc_run.get('terminal_record'))
        result, _ = _plan_result(git, plan, head, anc_nodes, anc_artifacts, anc_digests)
        if result is not None:
            digest_payload = {'run_id': anc_id, 'artifacts': anc_digests}
            if result['outcome'] == 'clean':
                anc_sw = anc_artifacts.get('switch')
                origin_switched = isinstance(anc_sw, dict) and bool(
                    anc_sw.get('peer_eligibility') or anc_sw.get('resolved_route')
                )
                origin_runtime = None
                try:
                    anc_home, _, _ = lr.resolve_parent_runtime(
                        gitdir, anc_inputs, anc_meta.get('workflow_source') or {},
                    )
                    _, anc_rt_digest = _runtime(anc_home)
                    origin_runtime = str(anc_home)
                    digest_payload['runtime'] = anc_rt_digest
                except (KeyError, TypeError, ValueError, OSError):
                    origin_runtime = None
                result = {**result, 'origin_runtime': origin_runtime, 'origin_switched': origin_switched}
            return result, _json_digest(digest_payload)
    return None, None


_KV_SEGMENT_RE = re.compile(
    r'(?:Historical superseded proof at [0-9a-f]{12} \(not current proof\): '
    r'|Prior untrusted observation \(not current proof\): )'
)
_KV_KEY_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=')


def _sort_nested_dicts(obj):
    if isinstance(obj, dict):
        return {k: _sort_nested_dicts(obj[k]) for k in sorted(obj)}
    if isinstance(obj, list):
        return [_sort_nested_dicts(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_sort_nested_dicts(v) for v in obj)
    return obj


def _canonicalize_verification_line(line):
    decoder = json.JSONDecoder()
    out = []
    pos = 0
    for match in _KV_SEGMENT_RE.finditer(line):
        if match.start() < pos:
            continue
        out.append(line[pos:match.end()])
        cursor = match.end()
        pairs = []
        while cursor < len(line):
            key_match = _KV_KEY_RE.match(line, cursor)
            if not key_match:
                break
            val_start = key_match.end()
            if val_start >= len(line) or line[val_start] != '"':
                break
            try:
                val, val_end = decoder.raw_decode(line, val_start)
            except json.JSONDecodeError:
                break
            raw_val = line[val_start:val_end]
            if isinstance(val, str) and val[:1] in ('[', '{'):
                try:
                    parsed = ast.literal_eval(val)
                except (SyntaxError, ValueError):
                    pass
                else:
                    if isinstance(parsed, (list, dict)):
                        raw_val = json.dumps(str(_sort_nested_dicts(parsed)), ensure_ascii=False)
            pairs.append((key_match.group(1), raw_val))
            cursor = val_end
            if line.startswith(', ', cursor):
                next_key = _KV_KEY_RE.match(line, cursor + 2)
                if next_key and next_key.end() < len(line) and line[next_key.end()] == '"':
                    cursor += 2
                    continue
            break
        if pairs:
            out.append(', '.join(f'{k}={v}' for k, v in sorted(pairs)))
            pos = cursor
        else:
            pos = match.end()
    out.append(line[pos:])
    return ''.join(out)


def _carried_section_recorded(journal_text, title, expected_section):
    heading = f'\n### {title}\n'
    if heading not in expected_section:
        return False

    def _section_parts(raw_text):
        lines = [ln for ln in raw_text.splitlines() if ln.strip()]
        ver_lines = [ln for ln in lines if ln.startswith('- Verification: ')]
        if len(ver_lines) != 1:
            return None
        has_acceptance = any(ln.startswith('- Acceptance: ') for ln in lines)
        exact_lines = [ln for ln in lines if not ln.startswith(('- Acceptance: ', '- Verification: '))]
        return has_acceptance, _canonicalize_verification_line(ver_lines[0]), exact_lines

    expected = _section_parts(expected_section.split(heading, 1)[1])
    if expected is None:
        return False
    needs_acceptance, expected_ver, exact_lines = expected
    for part in journal_text.split(heading)[1:]:
        candidate = _section_parts(part.split('\n### ', 1)[0])
        if candidate is None:
            continue
        has_acceptance, cand_ver, cand_exact = candidate
        if (not needs_acceptance or has_acceptance) and cand_ver == expected_ver and cand_exact == exact_lines:
            return True
    return False


def _verification_matches_journal(recorded, verification, scope, base, reviewed):
    if not isinstance(recorded, dict):
        return False
    expected_binding = {'scope': scope, 'base': base, 'sha': reviewed}
    present_binding = set(recorded) & set(expected_binding)
    if present_binding not in (set(), set(expected_binding)):
        return False
    if any(recorded[k] != expected_binding[k] for k in present_binding):
        return False
    journal_fields = {k: v for k, v in recorded.items() if k not in expected_binding}
    return journal_fields == verification


def _load_source(run_id, plan, common, call, ancestors=()):
    require(not (GIT_OVERRIDES & os.environ.keys()), 'Git repository overrides are not allowed')
    plan = Path(plan)
    require(not plan.is_absolute() and '..' not in plan.parts and plan.name.endswith('-plan.md'), 'invalid source plan path')
    run_id, run = _evidence_runs(call, run_id)
    require(run_id not in ancestors and len(ancestors) < 32, 'cyclic or excessive source recovery chain')
    status = run.get('status')
    require(status in STOPPED, f'source run status {status!r} is not stopped')
    if status != 'paused':
        datetime.fromisoformat(run['completed_at'])
    cwd = _absolute(run['working_path'])
    require(cwd.is_dir() and git_path(cwd, '--show-toplevel') == cwd, 'source worktree is unavailable')
    gitdir = git_path(cwd, '--absolute-git-dir')
    common = Path(common).resolve()
    require(git_path(cwd, '--git-common-dir') == common and gitdir != common,
            'source worktree and destination repository differ or source is not isolated')
    projects = [p for p in call('project', 'list')['projects'] if p.get('id') == run['codebase_id'] and p.get('kind') == 'repo']
    require(len(projects) == 1, 'source run has no unique registered repository')
    project = _absolute(projects[0]['default_cwd'])
    require(git_path(project, '--show-toplevel') == project and git_path(project, '--git-common-dir') == common,
            'source project and destination repository differ')
    root = _absolute(run['output_root']) / 'artifacts' / 'runs' / run_id
    require(root == root.resolve() and root.is_dir(), 'missing or symlinked source artifact root')
    record = run.get('terminal_record')
    if record is not None:
        require(record.get('run_id') == run_id and record.get('status') == status
                and _absolute(record['artifacts']['root']) == root, 'source Archon terminal record mismatch')
    else:
        require(status == 'paused', 'missing source Archon terminal record')
    nodes = _Nodes(run, record)
    require(nodes.done('intake'), 'source run has no completed intake')
    git = _Git(cwd)
    require(not git.git('status', '--porcelain=v1', '--untracked-files=all', '--ignore-submodules=none'),
            'source worktree or index is dirty')
    head = _sha(git.git('rev-parse', '--verify', 'HEAD^{commit}'))
    branch = git.git('symbolic-ref', '--short', 'HEAD')
    metadata = run['metadata']
    inputs = metadata['inputs']
    rev = _sha(inputs['rev'])
    git.ancestor(rev, head)
    git.blob(rev, plan)
    require(inputs.get('plan') == str(plan), 'source run was approved for a different plan')
    home, kind, child_id = lr.resolve_parent_runtime(gitdir, inputs, metadata['workflow_source'])
    version, runtime_digest = _runtime(home)
    captured = metadata['workflow_source']
    if 'version' in captured:
        capture_root = Path(captured['root'])
        store_key = captured['store_key']
        capture = capture_root.resolve()
        require(captured['version'] == 1 and capture_root.is_absolute() and capture_root.name == run_id
                and re.fullmatch('[a-f0-9]{64}', store_key)
                and capture == capture_root.parent.parent / 'store' / store_key,
                'unsupported or mismatched Archon captured workflow identity')
        manifest = json.loads(_read(capture / 'manifest.json'))
        # The content-addressed store may reuse an identical snapshot captured at another origin.
        require(all(manifest[k] == captured[k] for k in ('version', 'digest', 'byte_count', 'file_count')),
                'Archon captured workflow manifest mismatch')
        rel = Path('.archon/workflows/execute-plan.yaml')
        require(_read(capture / 'project' / rel) == _read(home / 'assets' / rel),
                'pinned workflow differs from the Archon captured workflow')
    artifacts = {}
    digests = {}
    for path in sorted(root.glob('execute-plan-*')):
        data = _read(path)
        digests[path.name] = _digest(data)
        if path.suffix == '.json':
            artifacts[path.stem.removeprefix('execute-plan-')] = json.loads(data)
    all_retirable = {'execute-plan-stage-blocker.json'}.union(
        *(spec['retired_artifacts'] for spec in sb.RESUME_TARGET_SPECS.values())
    )
    missing_artifacts = set()
    for item in (record or {}).get('artifacts', {}).get('files', []):
        name = item['path']
        if name.startswith('execute-plan-') and '/' not in name and name not in digests:
            require(name in all_retirable, f'missing source artifact from Archon terminal record: {name}')
            missing_artifacts.add(name)
    resumed_blocker = _validate_archived_blocker(
        git, root, artifacts, digests, head, kind=kind, required=bool(missing_artifacts),
    )
    if missing_artifacts:
        require(resumed_blocker is not None,
                f'missing source artifact from Archon terminal record: {sorted(missing_artifacts)[0]}')
        allowed_missing = {'execute-plan-stage-blocker.json'} | sb.RESUME_TARGET_SPECS[
            resumed_blocker['resume']['target']
        ]['retired_artifacts']
        unexpected = sorted(missing_artifacts - allowed_missing)
        if unexpected:
            raise ValueError(f'missing source artifact from Archon terminal record: {unexpected[0]}')
    marker = _object(artifacts.get('run'), 'run (missing source intake artifact)')
    expected = dict(run_id=run_id, workspace=str(cwd), git_dir=str(gitdir), artifacts_dir=str(root),
                    branch=branch, rev=rev, plan=str(plan))
    require(all(marker.get(k) == v for k, v in expected.items()) and artifacts.get('plan') == str(plan),
            'source run intake, plan, or branch binding mismatch')
    lineage = None
    adopted = None
    if kind == 'adoption' or 'adoption-baseline' in artifacts or 'adoption' in artifacts:
        from adoption_launch import inspect_record
        adopted = inspect_record(gitdir)
        require(adopted and adopted['workspace'] == str(cwd), 'missing bound source adoption authorization')
        digests['adoption_record'] = adopted['digest']
    if kind != 'original':
        _, _, lineage = lr.validate_parent_chain(gitdir, home, root, kind, child_id, run_id)
    # A resumed run may have successful earlier deterministic gates even when the final
    # attempt skipped them. Bind those specific attempt receipts, not a raw agent result.
    if ('verified' in artifacts or 'impl-verified' in artifacts
            or nodes.done('modules.implement') and 'scope' in artifacts):
        nodes.add_archived(run_id, run, call)
    partition, completed, skipped, state, scopes, resolved = _partition(
        git, plan, rev, head, run_id, kind, nodes, artifacts, call, adopted)
    scope, module_path = _scope(git, plan, rev, head, partition, scopes, resolved, artifacts, nodes, version, adopted)
    if resumed_blocker is not None:
        archived = resumed_blocker['archived']
        obs_base = archived['observed_git'].get('base')
        resume_base = resumed_blocker['resume'].get('base')
        stage_name = archived['stage']
        if stage_name.startswith(('modules.', 'final_review.', 'continued_module_review.')):
            require(scope is not None and archived['module'] == scope['scope']
                    and obs_base == scope['base'],
                    'archived stage blocker does not match active source module or base')
        elif stage_name.startswith('review_plan.'):
            require(archived['module'] == 'plan' and resume_base == rev and obs_base in (None, rev),
                    'archived plan stage blocker does not match source plan revision')
        elif stage_name in ('size_modules', 'partition'):
            require(archived['module'] == 'partition' and obs_base in (None, resume_base),
                    'archived sizing stage blocker has unexpected module')
            git.ancestor(rev, resume_base)
            git.ancestor(resume_base, head)
    plan_result, plan_blocked = _plan_result(git, plan, head, nodes, artifacts, digests)
    sizing_base = nodes.output((), 'sizing_base')
    proposal = _decode(nodes.output((('sizing', 1),), 'sizing.size_modules') or nodes.output((), 'size_modules'))
    sizing = None
    if sizing_base and isinstance(proposal, dict) and isinstance(proposal.get('modules'), list):
        git.ancestor(sizing_base, head)
        git.blob(sizing_base, plan)
        sizing = {'base': sizing_base, 'proposal': proposal}
    adopted_context = (adopted or {}).get('context') or {}
    adopted_scope = adopted_context.get('active') or {}
    uses_retained_patch = bool(adopted and scope and (scope['scope'] == 'final-plan' or
                              (scope['scope'], scope['base']) == (adopted_scope.get('scope'), adopted_scope.get('base'))))
    patch = _patch_metadata(git, plan, head, scope, root, artifacts, digests, adopted=uses_retained_patch)
    reviews, code_blocked = _reviews(git, plan, head, scope, module_path, nodes, artifacts, patch,
                                     adopted=uses_retained_patch)
    historical = []
    carried_clean = set()
    for name, proof in (adopted_context.get('completed_reviews') or {}).items():
        git.ancestor(proof['commit'], head)
        require(completed.get(name) == proof['commit'] and _clean_report(proof.get('report')),
                'carried clean completion disagrees with the audited source')
        carried_policy = proof['review_policy'] if 'review_policy' in proof else adopted_context.get('policy')
        carried_clean.add((name, proof['commit']))
        historical.append({**proof, 'review_policy': carried_policy})
    source_base = partition.get('historical_base', git.partition_base(partition)) if partition else None
    contexts = [(p, _decode(n.get('output'))) for p, n in nodes.rows
                if p and n['node_id'] == 'modules.module' and n['state'] == 'completed']
    for name, commit in resolved.items():
        if name in completed and (scope is None or name != scope['scope']):
            if adopted_scope.get('scope') == name and (
                kind == 'adoption'
                or (isinstance(lineage, dict) and (lineage.get('scope') == name or lineage.get('active_scope') == name))
            ):
                prior = {'scope': name, 'base': adopted_scope['base'], 'plan': str(plan),
                         'review_plan': str(plan) if len(scopes) == 1 else None}
                rounds, _ = _reviews(git, plan, commit, prior, None, nodes, {}, None, adopted=True)
                historical.extend(rounds)
            expected_base = st_state.expected_module_base(
                name, source_base, adopted_context if adopted else None, audit_base=git.partition_base(partition),
            )
            for path, old_scope in contexts:
                if (isinstance(old_scope, dict) and old_scope.get('scope') == name
                        and old_scope.get('base') == expected_base and old_scope.get('plan') == str(plan)):
                    retained_patch = bool(adopted and old_scope['scope'] == adopted_scope.get('scope'))
                    rounds, _ = _reviews(git, plan, commit, old_scope, path, nodes, {}, None, adopted=retained_patch)
                    historical.extend(rounds)
        source_base = commit
    reviews = historical + reviews
    if state is not None:
        by_scope = {m['scope']: (m, f'{i}. {m["scope"]}') for i, m in enumerate(state['modules'], start=1)}
        by_scope['final-plan'] = (state['whole_plan'], 'Whole-plan acceptance')
        rendered_state = pm.render_run(state)
        _, module_journal = wc.plan_journal_paths(plan)
        audit_journal = None
        for review in reviews:
            mod, title = by_scope.get(review['scope'], ({}, None))
            if review['outcome'] != 'clean' or mod.get('reviewed_sha') != review['reviewed']:
                continue
            verification = mod.get('verification') or {}
            if 'git diff --check' not in verification.get('driver', []):
                continue
            # The tip may contain a later edit to the journal. Match the section
            # committed by this specific clean round, not just the rendered tip.
            heading = f'\n### {title}\n'
            section = heading + rendered_state.split(heading, 1)[1].split('\n### ', 1)[0].rstrip() + '\n'
            if (review['scope'], review['commit']) in carried_clean:
                if audit_journal is None:
                    audit_journal = git.blob(partition['partition_sha'], module_journal).decode()
                require(section in audit_journal,
                        'verification journal section was not recorded in the adoption audit commit')
                commit_journal = git.blob(review['commit'], module_journal).decode()
                require(_carried_section_recorded(commit_journal, title, section),
                        'verification journal section was not recorded in the clean review commit')
            else:
                commit_journal = git.blob(review['commit'], module_journal).decode()
                require(section in commit_journal,
                        'verification journal section was not recorded in the clean review commit')
            if review['verification'] is not None:
                require(_verification_matches_journal(
                    review['verification'], verification, review['scope'], review['base'], review['reviewed'],
                ), 'review verification disagrees with module journal')
            review['verification'] = {**verification, 'scope': review['scope'],
                                      'base': review['base'], 'sha': review['reviewed']}
    latest_impl = _latest_implement_receipt(module_path, nodes)
    implementation, delivery_blocked = _implementation_delivery(
        git, plan, head, scope, module_path, nodes, artifacts,
        adopted=adopted, partition=partition, resumed_blocker=resumed_blocker, latest_impl=latest_impl,
    )
    parent_proof = None
    inherited_verified = None
    def inherited(key, receipt):
        nonlocal parent_proof, inherited_verified
        if kind not in ('continuation', 'switch') or not lineage or lineage.get(key.replace('-', '_')) != receipt:
            return False
        if parent_proof is None:
            parent_proof = _load_source(lineage['parent_run_id'], plan, common, call, (*ancestors, run_id))
            digests['inherited_gate_source'] = _json_digest(parent_proof['binding'])
        ok = not parent_proof.get('blocked') and parent_proof['artifacts'].get(key) == receipt
        if ok and key == 'verified' and scope and receipt[:2] == [scope['scope'], scope['base']]:
            inherited_verified = receipt[2]
        return ok
    _gate_artifacts(git, head, plan, scope, module_path, nodes, version, artifacts, reviews, inherited, adopted)
    partial_implementation, partial_blocked = _partial_implementation(
        git, plan, head, scope, module_path, nodes, artifacts, adopted, resumed_blocker,
        partition=partition, latest_impl=latest_impl, completed=completed, reviews=reviews,
        inherited_verified=inherited_verified,
    )
    if plan_result is None and adopted:
        retained = adopted['context'].get('plan_result') or {}
        if retained.get('boundary') == 'plan:accepted':
            require(git.blob(retained['head'], plan) == git.blob(adopted['rev'], plan),
                    'adopted acceptance plan disagrees with its source')
            plan_result = {'outcome':'accepted_by_human', 'head':retained['head'],
                           'attribution':retained.get('attribution')}
        elif adopted.get('authorization') and 'plan_revision_changed' in (adopted['context'].get('authorization_reasons') or []):
            plan_result = {'outcome': 'accepted_by_human', 'head': adopted['rev'],
                           'attribution': adopted['authorization']}
    elif plan_result is None and kind in ('switch', 'continuation', 'jump') and lineage:
        plan_result, inherited_plan_digest = _inherited_plan_result(
            git, gitdir, plan, rev, head, run_id, state, lineage, call, ancestors,
        )
        if inherited_plan_digest is not None:
            digests['inherited_plan_source'] = inherited_plan_digest
    require(git.git('rev-parse', '--verify', 'HEAD^{commit}') == head
            and not git.git('status', '--porcelain=v1', '--untracked-files=all', '--ignore-submodules=none'),
            'source checkout changed while reading evidence')
    stage_blocked = _blocked(
        record, artifacts, resumed_blocker=resumed_blocker,
        scope=scope, partition=partition, plan_result=plan_result, reviews=reviews, git=git,
    )
    candidates = [b for b in (plan_blocked, code_blocked, delivery_blocked, partial_blocked, stage_blocked) if b]
    hard = next((b for b in candidates if b != 'human_decision_required'), None)
    blocked = hard or (candidates[0] if candidates else None)
    human_decision = _human_decision_blocker(
        record, artifacts, module_path, nodes, blocked, latest_impl=latest_impl,
    )
    return dict(id=run_id, version=version, head=head, rev=rev, project_id=run['codebase_id'],
                cwd=str(cwd), gitdir=str(gitdir), runtime=str(home), binding={
                    'runtime': runtime_digest, 'run': _json_digest(run), 'attempts': _json_digest(nodes.archived),
                    'artifacts': digests, 'lineage': _json_digest(lineage), 'branch': branch, 'head': head},
                partition=partition, modules_state=state, completed=completed, skipped=skipped, scope=scope,
                artifacts=artifacts, lineage=lineage, plan_result=plan_result, sizing=sizing, reviews=reviews,
                implementation=implementation, partial_implementation=partial_implementation,
                resumed_blocker=resumed_blocker, human_decision_blocker=human_decision, blocked=blocked)


def load_source(d, run_id, plan, common, *, archon_fn=None):
    """Import a stopped source. Invalid or missing evidence raises ValueError, with no writes."""
    # Do not reuse d.git: it executes in the destination checkout.
    try:
        return _load_source(run_id, plan, common, archon_fn or archon)
    except (KeyError, TypeError, OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise ValueError(f'invalid or missing source evidence for {run_id}: {exc}') from exc
