"""Read-only evidence for a plan exception; only decide() writes a decision."""
import difflib
import tempfile
import hashlib
import json
import os
from pathlib import Path
import subprocess

import artifact_store as astore
from provider_route import PEER_POLICY_REJECTION_REASONS
import recovery_policy as rp


PENDING = ('run', 'plan', 'startup', 'plan-round', 'plan-attempt', 'plan-start', 'recovery', 'replacement', 'plan-commit')
DOWNSTREAM = ('partition-commit', 'partition', 'modules-state', 'scope', 'completed', 'skipped', 'jump', 'jump-commit', 'switch', 'impl-reconcile', 'impl-verified', 'impl-handoff', 'simplify-screen', 'simplify', 'implemented', 'verified', 'verification', 'fix-evidence', 'clean', 'code-commit')


def has_downstream_artifacts(d, *, include_acceptance_commit=False):
    """Return True if any post-plan-review artifact exists (allowing a normal plan-review provider switch)."""
    keys = (*DOWNSTREAM, 'acceptance-commit') if include_acceptance_commit else DOWNSTREAM
    for key in keys:
        p = d.file_for(key)
        if not (p.exists() or p.is_symlink()):
            continue
        if key == 'switch':
            if p.is_symlink() or not p.is_file():
                return True
            try:
                sw = json.loads(p.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                return True
            if isinstance(sw, dict) and sw.get('resume_mode') == 'normal':
                continue
        return True
    return False


def digest(data):
    return hashlib.sha256(data).hexdigest()


def run_identity(d):
    out = d.file_for('plan').parent.resolve()
    return dict(run_id=out.name, artifacts_dir=str(out), workspace=str(Path.cwd()),
                git_dir=d.git('rev-parse', '--absolute-git-dir'), branch=d.git('branch', '--show-current'),
                rev=os.environ['INPUTS_REV'], plan=d.load('plan'))


def decision_lines(d, text):
    return [line.lstrip(' ') for line in d.outside_fences(text)
            if not line.startswith(('    ', '\t')) and line.lstrip(' ').startswith('Decision: ')]


def decision_answers(lines, questions):
    """Match literal labels; spaces and tabs may themselves be the subject."""
    labels = {}
    for question in questions:
        forms = {question} if question.splitlines() == [question] else {
            json.dumps(question), json.dumps(question, ensure_ascii=False)}
        for label in forms:
            labels.setdefault('Decision: ' + label + ' => ', []).append(question)
    answers = {question: [] for question in questions}
    for line in lines:
        prefix = max((p for p in labels if line.startswith(p)), key=len, default=None)
        if prefix and len(labels[prefix]) == 1:
            answers[labels[prefix][0]].append(line[len(prefix):].strip())
    return answers


def receipt_snapshot(d):
    plan = d.plan_path(d.load('plan'))
    raw = plan.read_bytes()
    text = raw.decode()
    return dict(raw_sha256=digest(raw), mode=plan.stat().st_mode, text=text,
                decision_lines=decision_lines(d, text))


def completed_snapshot(d, plan, start):
    snapshot = receipt_snapshot(d)
    d.require(snapshot['raw_sha256'] == start.get('raw_sha256') and
              snapshot['mode'] == start.get('mode') and d.plan_git_mode(plan) == start.get('git_mode') and
              d.git('hash-object', '--', str(plan)) == start.get('blob'),
              'interrupted draft differs from the complete receipt; re-review the current draft')
    return snapshot


PREFLIGHT_CONFLICT = 'external_preflight_conflict'
NOT_RUN_CLASS_ERROR = 'not_run external review cannot carry a failure_class'


def preflight_conflict(report, reason):
    """Classify only the known no-execution contradiction. Never return a replacement receipt."""
    peer = report.get('external_review') if isinstance(report, dict) else None
    return (reason == NOT_RUN_CLASS_ERROR and isinstance(peer, dict)
            and report.get('coverage_complete') is False and peer.get('status') == 'not_run'
            and peer.get('usable_receipt') is False and peer.get('failure_class') == 'preflight_unavailable'
            and isinstance(peer.get('failure_reason'), str) and bool(peer['failure_reason'].strip())
            and all(peer.get(k) is None for k in ('acp_outcome', 'acpx_exit', 'message_chunks', 'permission_category')))


def plan_peer_policy(d, partial):
    if partial is None:
        return {}
    d.require(isinstance(partial, dict), 'invalid partial review evidence')
    if partial.get('kind') not in (None, 'plan'):
        return {}
    policy = partial.get('review_policy', {})
    d.require(isinstance(policy, dict), 'invalid plan review policy')
    return policy


def preflight_gaps(d, report, decisions, recovery):
    reasons = []
    _, inherited, _ = d.pr.active_route_context(d)
    peer = report['external_review']
    if (peer.get('permission_category') or peer.get('acp_outcome') or peer.get('acpx_exit') is not None
            or peer.get('message_chunks')):
        reasons.append('permission or execution evidence contradicts preflight unavailability')
    policies = [inherited, plan_peer_policy(d, (recovery or {}).get('partial_review'))]
    try:
        policies.append(d.pr._read_ce_peer_config(strict=True) or {})
    except ValueError as exc:
        reasons.append(str(exc))
    for key in ('partial-review', 'switch-evidence'):
        if d.file_for(key).exists():
            doc = d._load_json_nofollow(d.file_for(key), 'invalid peer policy evidence')
            d.require(isinstance(doc, dict), 'invalid peer policy evidence')
            policies.append(plan_peer_policy(d, doc.get('partial_review') if key == 'switch-evidence' else doc))
    if any(p.get('require_independent_peer') for p in policies):
        reasons.append('independent peer required by policy')
    if report['prerequisites']:
        reasons.append('resolve prerequisites: ' + '; '.join(report['prerequisites']))
    unresolved = [q for q, answer in decisions.items() if not answer]
    if unresolved:
        reasons.append('unresolved decisions: ' + '; '.join(unresolved))
    other = [b for b in report['blockers'] if b not in ('external_peer', 'external_peer.preflight', 'preflight_unavailable')]
    if other:
        reasons.append('non-waivable or unclassified blockers: ' + '; '.join(other))
    return reasons


def semantic_report(d, report, *, recovery=None, failure=None):
    arrays = ('findings', 'blockers', 'missing_tasks', 'prerequisites', 'decisions', 'skills')
    d.require(isinstance(report, dict) and type(report.get('coverage_complete')) is bool and
              isinstance(report.get('summary'), str) and report['summary'].strip() and
              all(isinstance(report.get(key), list) and all(isinstance(s, str) and s.strip()
                  for s in report[key]) for key in arrays), 'malformed plan review; inspect the stopped node')
    if 'external_review' not in report:
        return None
    try:
        d.validate_external_review_shape(report['external_review'])
    except ValueError as exc:
        if recovery is None or not preflight_conflict(report, str(exc)):
            raise
        peer = report['external_review']
        # The strict validator checked the envelope and field types before rejecting the contradiction.
        d.require(recovery.get('reason') == str(exc) and recovery.get('external_review') == peer
                  and recovery.get('failure_category', PREFLIGHT_CONFLICT) == PREFLIGHT_CONFLICT,
                  'preflight conflict does not match the stopped receipt')
        typed = recovery.get('failure_category') == PREFLIGHT_CONFLICT
        missing_retry = (typed and failure and failure.get('node_id') == 'review_plan.plan_sha'
                         and failure.get('reason') == 'missing replacement review')
        if not missing_retry and (failure is not None or not typed):
            d.require(failure and failure.get('node_id') == 'review_plan.plan_receipt'
                      and failure.get('failure_category') == PREFLIGHT_CONFLICT,
                      'missing matching Archon preflight receipt failure')
        fields = {*arrays, 'coverage_complete', 'summary', 'external_review', 'role_routes', 'artifact_failure'}
        d.require(report.keys() <= fields and report.get('artifact_failure') is None,
                  'unrelated failure or unknown fields in local plan review')
        snapshot = recovery.get('snapshot')
        d.require(isinstance(snapshot, dict) and isinstance(snapshot.get('text'), str)
                  and type(snapshot.get('mode')) is int and isinstance(snapshot.get('raw_sha256'), str)
                  and snapshot.get('decision_lines') == decision_lines(d, snapshot['text']),
                  'invalid preflight receipt snapshot')
        d.validate_role_routes(report.get('role_routes'))
        return dict(category=PREFLIGHT_CONFLICT, status='failed', field='external_review.failure_class',
                    declared_status='not_run',
                    error=str(exc), peer_coverage='unverified', independently_rechecked=False, usable_receipt=False)


def validate_git(d):
    for key in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
                'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE'):
        d.require(key not in os.environ, f'Git repository override: {key}')
    d.require(Path.cwd() == Path(d.git('rev-parse', '--show-toplevel')), 'not the run worktree root')
    root = Path(d.git('rev-parse', '--absolute-git-dir'))
    for name in ('MERGE_HEAD', 'CHERRY_PICK_HEAD', 'REVERT_HEAD', 'rebase-apply', 'rebase-merge', 'sequencer', 'index.lock'):
        d.require(not (root / name).exists(), 'Git operation in progress; inspect the checkout')
    # diff intentionally ignores assume-unchanged and skip-worktree entries. Fail closed.
    flags = subprocess.check_output(['git', 'ls-files', '-v', '-z']).split(b'\0')
    d.require(all(not row or row.startswith(b'H ') for row in flags), 'hidden or conflicted index entries')


def _valid_startup_token(d, token, plan, rev):
    """Validate a startup acceptance token against private git-dir records (and INPUTS_STARTUP when set)."""
    if not isinstance(token, str) or not token:
        return False
    if 'INPUTS_STARTUP' in os.environ and token != os.environ['INPUTS_STARTUP']:
        return False
    try:
        root = Path(d.git('--no-optional-locks', 'rev-parse', '--absolute-git-dir'))
        startup_file = root / 'execute-plan-startup.json'
        claim_file = root / 'execute-plan-startup-run.json'
        run_file = d.file_for('run')
        if (startup_file.is_symlink() or not startup_file.is_file()
                or claim_file.is_symlink() or not claim_file.is_file()
                or run_file.is_symlink() or not run_file.is_file()):
            return False
        data = startup_file.read_bytes()
        req = json.loads(data)
        return (
            hashlib.sha256(data).hexdigest() == token
            and isinstance(req, dict)
            and req.get('plan') == str(plan)
            and req.get('rev') == rev
            and claim_file.read_bytes() == run_file.read_bytes()
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def draft_diff(before, after, source, target):
    lines = difflib.unified_diff(before.splitlines(True), after.splitlines(True),
                                 fromfile=source, tofile=target)
    return ''.join(line if line.endswith('\n') else line + '\n\\ No newline at end of file\n'
                   for line in lines)


def context(d, failure=None):
    validate_git(d)
    d.require(not has_downstream_artifacts(d, include_acceptance_commit=True), 'plan review is no longer active')
    artifacts, hashes = {}, {}
    for key in (*PENDING, 'stage-blocker'):
        p = d.file_for(key)
        d.require(not p.is_symlink() and (not p.exists() or p.is_file()), 'unsafe review artifact: ' + key)
        if p.is_file():
            data = p.read_bytes()
            parsed = astore.validate_artifact(key, json.loads(data))
            if key == 'stage-blocker':
                if not (parsed.get('module') in (None, 'plan')
                        or str(parsed.get('stage') or '').startswith('review_plan.')):
                    continue
            artifacts[key], hashes[key] = parsed, digest(data)
    identity = run_identity(d)
    d.require(artifacts.get('run') == identity and artifacts['plan'] == os.environ.get('INPUTS_PLAN', artifacts['plan']),
              'not the original new plan review run/worktree')
    d.require_branch()
    head = d.head()
    d.git('merge-base', '--is-ancestor', identity['rev'], head)
    plan = d.plan_path(identity['plan'])
    path = str(plan)
    staged_paths = d.git_paths('--no-optional-locks', *d.STAGED_DIFF_PATHS)
    changes = staged_paths | d.inspected_changes()
    d.require(changes <= {path}, 'workspace changed outside the plan')
    round_ = artifacts.get('plan-round')
    startup = 'startup' in artifacts
    limit = None if startup else d.plan_max_iterations()
    if startup:
        d.require(set(artifacts) == {'run', 'plan', 'startup'} and not failure and not changes and
                  head == identity['rev'] and _valid_startup_token(d, artifacts['startup'], plan, head),
                  'startup acceptance requires the untouched approved checkout before review')
        d.check_startup_plan(plan, head)
    else:
        d.require(isinstance(round_, dict) and type(round_.get('number')) is int and 1 <= round_['number'] <= limit,
                  'no active plan review round')
    start, recovery, intent = (artifacts.get(k) for k in ('plan-start', 'recovery', 'plan-commit'))
    node = (failure or {}).get('node_id')
    if node == 'review_plan.plan_result':
        d.require(intent is not None, 'missing final plan commit')
    if node in ('review_plan.plan_sha', 'review_plan.plan_method', 'review_plan.plan_route') and (failure or {}).get('reason') in (
            'interrupted plan draft', 'stale replacement review', 'missing replacement review'):
        d.require(recovery is not None, 'missing interrupted review checkpoint')
        if failure.get('reason') == 'stale replacement review':
            d.require('replacement' in artifacts, 'supply a fresh replacement review')
    report = snapshot = journal = diagnostic = None
    origin = 'no review receipt (coverage and findings unknown)'
    if startup:
        origin = 'not performed (explicit human acceptance before plan review)'
    elif 'plan-commit' in artifacts:
        d.require(isinstance(intent, dict) and intent.get('result') == 'again' and head != intent.get('parent') and
                  not intent.get('prepare') and round_ == {'number': limit, 'sha': intent.get('parent')} and
                  not any(k in artifacts for k in ('plan-start', 'recovery', 'replacement')),
                  'not an exhausted committed findings round; inspect commit outcome')
        d.validate_plan_intent(intent)
        d.require(d.git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', head).splitlines() ==
                  [intent['parent'], intent.get('tree'), intent['subject']], 'plan commit evidence disagrees with HEAD')
        receipt = intent.get('receipt')
        d.require(isinstance(receipt, dict) and receipt.get('sha') == intent['parent'], 'missing final findings receipt')
        report = receipt['report']
        snapshot = {key: receipt.get(key) for key in ('raw_sha256', 'mode', 'text')}
        items, _ = d.validate_report(report)
        d.require(items, 'missing final findings')
        journal = d.git('cat-file', 'blob', f'{head}:{plan.with_name(plan.stem + "-review.md")}')
        d.require(f'\n## plan @ {intent["parent"]}\n' in journal, 'missing committed review journal entry')
        origin = 'exhausted committed findings round'
    else:
        d.require(round_.get('sha') == head and isinstance(start, dict) and start.get('sha') == head,
                  'review round does not match current HEAD')
        # A replay can leave the old complete receipt in plan-start. A newer
        # semantic stop owns the risk report; keep both in the audit evidence.
        interrupted = isinstance(recovery, dict) and recovery.get('reason') == d.INTERRUPTED_PLAN
        if start.get('report') is not None and (recovery is None or interrupted):
            replay = (node in ('review_plan.plan_review', 'review_plan.plan_sha',
                               'review_plan.plan_method', 'review_plan.plan_route')
                      and 'replacement' in artifacts)
            original = {**start, 'kind': 'plan', 'scope': 'plan', 'reason': d.INTERRUPTED_PLAN}
            # A fresh review may differ from the interrupted receipt. Its own
            # token is checked by recovered_report below; keep both reports.
            replayed = (replay and interrupted and recovery.get('sha') == head and
                        recovery.get('kind') == recovery.get('scope') == 'plan')
            d.require((node in (None, 'review_plan.plan_sha', 'review_plan.plan_route', 'review_plan.plan_method') or replay)
                      and (recovery == original or replayed),
                      'plan receipt already complete; inspect the pending commit')
            report = start['report']
            semantic_report(d, report)
            items, _ = d.validate_report(report)
            d.require(items, 'interrupted draft differs from the complete receipt; re-review the current draft')
            snapshot = completed_snapshot(d, plan, start)
            origin = 'interrupted before plan commit with complete receipt'
        elif 'recovery' in artifacts:
            # A completed replay binds its draft until a newer semantic stop
            # supersedes it. Supplying a replacement alone is not a new stop.
            d.require(isinstance(recovery, dict) and (recovery.get('kind'), recovery.get('scope'), recovery.get('sha')) ==
                      ('plan', 'plan', head), 'not the active plan receipt')
            if start.get('recovery_generation') and start['recovery_generation'] == recovery.get('generation'):
                completed_snapshot(d, plan, start)
            report, snapshot = recovery.get('report'), recovery.get('snapshot')
            if report is None:
                if (isinstance(recovery.get('reason'), str)
                        and recovery['reason'].startswith('unstructured plan review output:')
                        and isinstance(snapshot, dict) and 'decision_lines' in snapshot):
                    origin = 'no review receipt (unstructured plan review output)'
                else:
                    d.require(start == {'sha': head, 'report': None} and
                              recovery == {**start, 'kind': 'plan', 'scope': 'plan', 'reason': d.INTERRUPTED_PLAN},
                              'not an interrupted plan review checkpoint')
            else:
                diagnostic = semantic_report(d, report, recovery=recovery, failure=failure)
                reason = recovery.get('reason')
                d.require((diagnostic is not None or reason in ('review incomplete or blocked',
                          'review incomplete or blocked; inspect Archon output', 'outstanding plan findings; no changes applied',
                          *PEER_POLICY_REJECTION_REASONS)
                          or (isinstance(reason, str) and reason.startswith('external review failed without usable receipt:')))
                          and isinstance(snapshot, dict) and 'decision_lines' in snapshot, 'not a semantic review stop')
                origin = 'stopped plan review receipt'
        if 'replacement' in artifacts:
            d.require(recovery is not None, 'orphan replacement review')
            replacement = artifacts['replacement']
            d.require(isinstance(replacement, dict) and isinstance(replacement.get('report'), dict) and
                      isinstance(replacement.get('token'), str), 'malformed replacement review')
            d.recovered_report()  # A replacement reviewed a particular draft, not just HEAD.
    # No unrelated commit may slip in between intake/round selection and review start.
    prior_used_rounds = 0
    if not startup and d.file_for('switch').exists():
        sw_path = d.file_for('switch')
        d.require(not sw_path.is_symlink() and sw_path.is_file(), 'unsafe review artifact: switch')
        sw_doc = json.loads(sw_path.read_text(encoding='utf-8'))
        if isinstance(sw_doc, dict) and sw_doc.get('resume_mode') == 'normal':
            prior_used = sw_doc.get('used_rounds', 0)
            d.require(type(prior_used) is int and prior_used >= 0, 'invalid switched plan-review round count')
            prior_used_rounds = prior_used
    rev = head
    journal_path = str(plan.with_name(plan.stem + '-review.md'))
    committed_rounds = 0 if startup else prior_used_rounds + round_['number'] - int(intent is None)
    for _ in range(committed_rounds):
        parent, subject = d.git('show', '--no-show-signature', '-s', '--format=%P%n%s', rev).split('\n', 1)
        d.require(len(parent.split()) == 1 and subject == 'plan review (plan): apply findings' and
                  d.git_paths(*d.TREE_PATHS, parent, rev) == {path, journal_path},
                  'unexpected commit in plan review history')
        rev = parent
    d.require(rev == identity['rev'], 'review history does not start at the approved revision')
    raw = plan.read_bytes()
    text = raw.decode()
    old = subprocess.check_output(['git', 'cat-file', 'blob', f'{head}:{path}'])
    blob = subprocess.check_output(['git', 'hash-object', '--stdin'], input=raw).decode().strip()
    d.require(blob == d.git('hash-object', '--', path), 'Git filters would change the accepted bytes')
    git_mode = d.plan_git_mode(plan)
    index = d.git('--literal-pathspecs', 'ls-files', '--stage', '-z', '--', path).removesuffix('\0')
    staged = path in staged_paths
    d.require(index.endswith('\t' + path) and (not staged or index.split('\t')[0] == f'{git_mode} {blob} 0'),
              'staged plan differs from the proposed draft')
    decisions = {}
    # A replay reports new blockers only. Keep every earlier question tied to
    # the snapshot where it was last asked, not the later timeout snapshot.
    questions = {}
    for entry in (recovery or {}).get('history', []):
        earlier = entry['recovery']
        for question in (earlier.get('report') or {}).get('decisions', []):
            questions[question] = earlier['snapshot']
    questions.update(dict.fromkeys((report or {}).get('decisions', []), snapshot))
    plan_blocker = artifacts.get('stage-blocker')
    if isinstance(plan_blocker, dict) and plan_blocker.get('category') == 'human_decision_required':
        b_questions = [q for q in (plan_blocker.get('decision_questions') or []) if isinstance(q, str) and q.strip()]
        if not b_questions and isinstance(plan_blocker.get('reason'), str) and plan_blocker['reason'].strip():
            b_questions = [plan_blocker['reason'].strip()]
        head_baseline = dict(raw_sha256=digest(old), decision_lines=decision_lines(d, old.decode()))
        plan_snap = plan_blocker.get('plan_snapshot')
        has_plan_snap = isinstance(plan_snap, dict) and 'decision_lines' in plan_snap and 'raw_sha256' in plan_snap
        blocker_baseline = (
            plan_snap if has_plan_snap
            else (
                snapshot if isinstance(snapshot, dict) and 'decision_lines' in snapshot and 'raw_sha256' in snapshot
                else head_baseline
            )
        )
        for question in b_questions:
            if has_plan_snap:
                questions[question] = plan_snap
            else:
                questions.setdefault(question, blocker_baseline)
    current = decision_answers(decision_lines(d, text), questions)
    for question, baseline in questions.items():
        answers = current[question]
        prior = decision_answers(baseline['decision_lines'], questions)[question]
        decisions[question] = (answers[0] if len(answers) == 1 and answers[0] and
                               answers[0] not in prior and digest(raw) != baseline['raw_sha256'] else None)
    raw_sha256, mode = digest(raw), plan.stat().st_mode
    matches = receipt_diff = None
    if snapshot is not None:
        matches = (snapshot['raw_sha256'], snapshot['mode']) == (raw_sha256, mode)
        # The Git blob may have normalized the reviewed draft's line endings.
        reviewed_text = snapshot.get('text')
        d.require(isinstance(reviewed_text, str) and digest(reviewed_text.encode()) == snapshot['raw_sha256'],
                  'receipt snapshot does not match its recorded digest')
        receipt_diff = draft_diff(reviewed_text, text, f'receipt:{path}', path)
    evidence = dict(**identity, failure=failure, head=head, sha=head, raw_sha256=raw_sha256, mode=mode,
                    blob=blob, git_mode=git_mode, index=index, staged=staged, artifacts=artifacts, artifact_sha256=hashes,
                    review_rounds=0 if startup else prior_used_rounds + round_['number'],
                    review=dict(origin=origin, reviewed_sha=None if startup else round_['sha'], report=report, snapshot=snapshot,
                                draft_matches_receipt=matches, receipt_diff=receipt_diff, journal=journal), decisions=decisions,
                    diff=draft_diff(old.decode(), text, f'{head}:{path}', path),
                    git_diff=subprocess.check_output(['git', '--no-optional-locks', '--literal-pathspecs', '-c', 'diff.autoRefreshIndex=false',
                                                      'diff', '--no-ext-diff', '--no-textconv',
                                                      '--binary', '--no-color', 'HEAD', '--', path]).decode())
    if diagnostic:
        evidence['review']['external_diagnostic'] = diagnostic
        evidence['draft'] = text
    peer = (report or {}).get('external_review') or {}
    if peer and peer.get('status') != 'completed' and (
        peer.get('failure_class') == 'permission_denied'
        or peer.get('permission_category')
        or peer.get('acpx_exit') == 5
    ):
        return dict(evidence, eligible=False,
                    ineligibility_reasons=['permission or safety refusal cannot be accepted'])
    if diagnostic or peer.get('failure_class') == 'preflight_unavailable':
        gaps = preflight_gaps(d, report, decisions, recovery)
        if gaps:
            return dict(evidence, eligible=False, ineligibility_reasons=gaps)
        evidence['eligible'] = True
    return {**evidence, 'token': digest(json.dumps(evidence, sort_keys=True).encode())}


def decide(d, token, reason, authorized_by, executed_by, failure=None, revalidate=None):
    d.require(all(isinstance(s, str) and s.strip() for s in (reason, authorized_by, executed_by)),
              'reason and both execution identities are required')
    direct = authorized_by == executed_by == 'direct-human'
    d.require(direct or (authorized_by.strip() != executed_by.strip() and
              'direct-human' not in (authorized_by.strip(), executed_by.strip())), 'ambiguous execution identity')
    evidence = context(d, failure)
    d.require('token' in evidence, '; '.join(evidence.get('ineligibility_reasons', [])))
    d.require(token == evidence['token'], 'acceptance context changed; inspect the current draft')
    d.require(not rp.plan_accept_prerequisites_block(evidence['review']['report']),
              'resolve review prerequisites through normal recovery; execution faults cannot be accepted')
    d.require(all(evidence['decisions'].values()), 'unresolved decisions: add each explicit answer to the plan')
    d.plan_units(Path(evidence['plan']).read_text())
    record = dict(context=evidence, reason=reason, authorized_by=authorized_by, executed_by=executed_by,
                  execution='direct-human' if direct else 'on-behalf')
    # Publish a complete decision atomically, never overwriting another operator's decision.
    path = d.file_for('acceptance')
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        pending = Path(tmp) / 'decision.json'
        pending.write_text(json.dumps(record))
        if revalidate is not None:
            revalidate()  # Check Archon's terminal attempt while holding the retry lock.
            # Editors and Git do not take the workflow lock during the Archon lookup.
            d.require(context(d, failure) == evidence, 'acceptance context changed; inspect the current draft')
        try:
            os.link(pending, path)
        except FileExistsError:
            d.require(not path.is_symlink() and d.load('acceptance') == record,
                      'different acceptance already recorded; inspect the run')
    return record
