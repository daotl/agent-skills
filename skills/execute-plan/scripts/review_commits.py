"""Write-ahead review and partition commit state machines."""
import hashlib
import os
from pathlib import Path
import subprocess

from journal_commit import (
    build_append_prep,
    build_replace_prep,
    check_append_state,
    check_git_blob,
    check_replace_state,
    finalize_staged_commit,
    finish_append_file,
    finish_replace_file,
    prepare_append_file,
    prepare_replace_file,
    raise_if_hook_pending,
    require_safe_file,
    stage_prepared_files,
    validate_append_prep,
    validate_replace_prep,
    verify_committed_intent,
)
import plan_modules as pm


def resume_partition_prepare(d, intent):
    """Continue only our exact partition snapshot write and stage; never reset user edits."""
    path = d.modules_journal()
    prep = intent.get('prepare')
    error = 'pending partition modules file no longer matches; inspect the checkout'
    validate_append_prep(d, prep, error)
    d.require(prep['entry'] == pm.render_run(intent['state']), error)
    d.require(prep['candidate'] == d.git('rev-parse', f"{intent['parent']}^{{tree}}"), error)
    pending = prepare_append_file(d, path, intent['parent'], prep, '.execute-plan-modules-', error)
    require_safe_file(path, error)
    d.require(d.head() == intent['parent'] and d.dirty() <= {str(path)}, error)
    data, digest, entry, written = check_append_state(d, path, prep, error)
    candidate = prep['candidate']
    stage_spec = {path: (prep['git_mode'], None)}

    def verify_tree(tree):
        content = path.read_bytes()
        d.require(hashlib.sha256(content).hexdigest() == prep['after'], error)
        return pm.verified_staged_modules(tree, path, content, intent['state'])

    expected, state = stage_prepared_files(
        d, candidate, stage_spec, digest == prep['after'],
        lambda: finish_append_file(d, path, pending, data, digest, entry, written, prep, error),
        error, verify_tree=verify_tree, after_digests=[(path, prep['after'])],
    )
    final_intent = {k: v for k, v in intent.items() if k != 'prepare'} | {
        'tree': expected,
        'state': state,
    }
    finalize_staged_commit(d, 'partition-commit', final_intent, intent['parent'], expected, pm.PARTITION_SUBJECT)
    return state


def commit_partition(d, rev, groups):
    """Prepare, resume, or verify the write-ahead partition commit for the reviewed plan."""
    state = None
    if d.file_for('partition-commit').exists():
        intent = d.load('partition-commit')
        d.require(intent.get('parent') == rev and intent.get('reviewed_sha') == rev
                  and intent.get('subject') == pm.PARTITION_SUBJECT and intent.get('modules') == groups
                  and isinstance(intent.get('state'), dict),
                  'pending partition commit disagrees with current sizing')
        if d.head() == intent['parent']:
            if 'prepare' not in intent:
                raise_if_hook_pending(d, intent, 'partition', pm.PARTITION_SUBJECT,
                                      'pending partition commit disagrees with current sizing')
        else:
            verify_committed_intent(d, intent, intent['subject'],
                                    'HEAD does not match the pending partition commit; inspect the checkout')
            state = intent['state']
    else:
        path = d.modules_journal()
        require_safe_file(path, 'unsafe modules path')
        if path.exists():
            prefix = subprocess.check_output(['git', 'cat-file', 'blob', f'{rev}:{path}'])
            working = path.read_bytes()
            d.require(working == prefix or working.replace(b'\r\n', b'\n') == prefix,
                      'working modules file differs from committed state')
        else:
            prefix = b''
            working = None
        plan = Path(d.load('plan'))
        run_id = d.load('run')['run_id'] if d.file_for('run').exists() else d.file_for('plan').parent.resolve().name
        initial = pm.initial_state(plan, run_id, os.environ['INPUTS_REV'], rev, d.code_journal().name, groups, prefix)
        rendered_text = pm.render_run(initial)
        content = (working or b'') + rendered_text.encode()
        check_git_blob(d, path, content, pm.MODULES_FILTER_ERROR)
        prep = build_append_prep(d, path, working, rendered_text)
        intent = {
            'parent': rev,
            'reviewed_sha': rev,
            'subject': pm.PARTITION_SUBJECT,
            'modules': groups,
            'state': initial,
            'prepare': prep,
        }
        d.store('partition-commit', intent)

    if state is None:
        try:
            state = resume_partition_prepare(d, intent)
        except (OSError, subprocess.CalledProcessError, ValueError) as exc:
            raise d.git_failure(exc) from exc
    return state, d.head()


def validate_code_intent(d, intent, ctx):
    scope, base = ctx['scope'], ctx['base']
    result = intent.get('result')
    subject = f'code review ({scope}): ' + ('apply findings' if result == 'again' else 'no findings')
    d.require(isinstance(intent, dict)
              and (intent.get('scope'), intent.get('base')) == (scope, base)
              and result in ('again', 'clean')
              and intent.get('subject') == subject
              and isinstance(intent.get('parent'), str) and bool(intent['parent']),
              'pending code review scope, base or result disagrees')
    return scope, base, result, subject


def stage_journal_and_modules_commit(d, intent, *, intent_key, tmp_prefix, error, require_modules=False):
    """Resume or complete a write-ahead code-review journal (+ optional modules-file) commit."""
    path = d.code_journal()
    mpath = d.modules_journal()
    has_modules = intent.get('modules_state') is not None
    if require_modules:
        d.require(has_modules and isinstance(intent.get('modules_state'), dict), error)
    elif has_modules:
        d.require(isinstance(intent.get('modules_state'), dict), error)

    prep = intent.get('prepare')
    validate_append_prep(d, prep, error)
    if has_modules:
        validate_replace_prep(d, prep, error, prefix='modules_')
    d.require(d.head() == intent['parent']
              and prep['candidate'] == d.git('rev-parse', f"{intent['parent']}^{{tree}}"), error)

    pending = prepare_append_file(d, path, intent['parent'], prep, tmp_prefix, error)
    if has_modules:
        next_state = intent['modules_state']
        prior = subprocess.check_output(['git', 'cat-file', 'blob', f"{intent['parent']}:{mpath}"])
        mbytes = pm.render_with_prior(next_state, prior, error)
        m_pending = prepare_replace_file(d, mpath, intent['parent'], mbytes, prep,
                                         '.execute-plan-modules-', error, prefix='modules_')
    else:
        next_state = None
        mbytes = None
        m_pending = None

    require_safe_file(path, error)
    allowed_dirty = {str(path), str(mpath)} if has_modules else {str(path)}
    d.require(d.head() == intent['parent'] and d.dirty() <= allowed_dirty, error)
    data, digest, entry, written = check_append_state(d, path, prep, error)
    if has_modules:
        _, mdigest = check_replace_state(d, mpath, prep, error, prefix='modules_')
    else:
        mdigest = None

    candidate = prep['candidate']
    stage_spec = {path: (prep['git_mode'], None)}
    if has_modules:
        stage_spec[mpath] = (prep['modules_git_mode'], None)

    def write_files():
        finish_append_file(d, path, pending, data, digest, entry, written, prep, error)
        if has_modules:
            finish_replace_file(d, mpath, m_pending, mdigest, mbytes, prep, error, prefix='modules_')

    def verify_tree(tree):
        journal_bytes = path.read_bytes()
        d.require(hashlib.sha256(journal_bytes).hexdigest() == prep['after'], error)
        staged_journal = subprocess.check_output(['git', 'cat-file', 'blob', f'{tree}:{path}'])
        d.require(staged_journal in (journal_bytes, journal_bytes.replace(b'\r\n', b'\n')),
                  'staged review journal differs from expected evidence')
        if has_modules:
            content = mpath.read_bytes()
            d.require(hashlib.sha256(content).hexdigest() == prep['modules_after'], error)
            return pm.verified_staged_modules(tree, mpath, content, next_state)
        return None

    files_ready = (digest == prep['after']) and (not has_modules or mdigest == prep['modules_after'])
    after_digests = [(path, prep['after'])] + ([(mpath, prep['modules_after'])] if has_modules else [])
    expected, state = stage_prepared_files(
        d, candidate, stage_spec, files_ready, write_files, error,
        verify_tree=verify_tree, after_digests=after_digests,
    )
    final_intent = {k: v for k, v in intent.items() if k != 'prepare'} | {
        'tree': expected,
        'modules_state': state,
    }
    finalize_staged_commit(d, intent_key, final_intent, intent['parent'], expected, intent['subject'])
    return state


def resume_code_prepare(d, intent):
    """Continue only our exact clean code-review journal and modules-file update; never reset user edits."""
    d.require_branch()
    ctx = d.load('scope')
    _, base, result, _ = validate_code_intent(d, intent, ctx)
    error = 'pending code commit no longer matches; inspect the checkout'
    d.require(result == 'clean' and isinstance(intent.get('modules_state'), dict), error)
    d.require_canonical_plan(intent['parent'])
    d.git('merge-base', '--is-ancestor', base, intent['parent'])
    stage_journal_and_modules_commit(
        d, intent, intent_key='code-commit', tmp_prefix='.execute-plan-code-',
        error=error, require_modules=True,
    )


def resume_code_commit(d):
    d.require_branch()
    ctx = d.load('scope')
    intent = d.load('code-commit')
    _, _, result, subject = validate_code_intent(d, intent, ctx)
    if d.head() != intent['parent']:
        return
    if 'prepare' not in intent:
        raise_if_hook_pending(d, intent, 'code', subject,
                              'pending code review scope, base or result disagrees')
    d.require(result == 'clean', 'pending code review scope, base or result disagrees')
    try:
        resume_code_prepare(d, intent)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise d.git_failure(exc) from exc


def committed_code_result(d):
    d.require_branch()
    ctx = d.load('scope')
    intent = d.load('code-commit')
    scope, base, result, subject = validate_code_intent(d, intent, ctx)
    rev = d.head()
    d.require_canonical_plan(rev)
    verify_committed_intent(d, intent, subject,
                            'HEAD does not match the pending code commit; inspect the checkout', rev)
    d.git('merge-base', '--is-ancestor', base, intent['parent'])
    receipt = [scope, base, rev]
    if 'verification' in intent:
        d.store('verification', {'scope': scope, 'base': base, 'sha': rev, **intent['verification']})
    if 'modules_state' in intent:
        d.store('modules-state', intent['modules_state'])
    d.store('verified', receipt)
    if result == 'clean':
        d.store('clean', receipt)
    # Only consume recovery for this commit, not a later blocked review of its child.
    if d.pending_review('code'):
        recovery = d.load('recovery')
        if recovery['scope'] == ctx and recovery['sha'] == intent['parent']:
            d.file_for('replacement').unlink(missing_ok=True)
            d.file_for('recovery').unlink()
    return result


def committed_plan_result(d):
    d.require_branch()
    if d.has_acceptance():
        intent = d.load('acceptance-commit')
        decision = d.validate_accepted_intent(intent)
        d.validate_accepted_tree(d.head(), decision['context'])
    else:
        intent = d.load('plan-commit')
        d.validate_plan_intent(intent)
    if intent['result'] == 'clean':
        d.require_canonical_plan(d.head())
    verify_committed_intent(d, intent, intent['subject'],
                            'HEAD does not match the pending plan commit; inspect the checkout')
    return intent['result']


def resume_plan_prepare(d, intent):
    """Continue only our exact append and stage; never reset a user's index or draft."""
    plan = d.plan_path(d.load('plan'))
    path = plan.with_name(plan.stem + '-review.md')
    accepted = intent['result'] == d.ACCEPTED
    if accepted:
        ctx = d.validate_accepted_intent(intent)['context']
        from plan_acceptance import DOWNSTREAM
        d.require(not any(d.file_for(key).exists() for key in DOWNSTREAM),
                  'cannot apply a plan decision after downstream work')
    else:
        d.validate_plan_intent(intent)
    if intent['result'] == 'clean':
        d.require_canonical_plan(intent['parent'])
    prep = intent.get('prepare')
    error = 'pending plan journal no longer matches; inspect the checkout'
    d.require_branch()
    validate_append_prep(d, prep, error, require_blob=True)
    pending = prepare_append_file(d, path, intent['parent'], prep, '.execute-plan-', error)
    require_safe_file(path, error)
    d.require(d.head() == intent['parent'] and d.dirty() <= {str(plan), str(path)}, error)
    d.require([hashlib.sha256(plan.read_bytes()).hexdigest(), plan.stat().st_mode] == prep.get('draft'), error)
    data, digest, entry, written = check_append_state(d, path, prep, error)
    candidate = prep['candidate']
    stage_spec = {path: (prep['git_mode'], prep['blob'])}
    staged = d.git('write-tree')
    if accepted:
        d.require(d.git_paths('diff', '--no-renames', '--name-only', '-z', intent['parent'], candidate) <= {str(plan)}, error)
        d.validate_accepted_tree(candidate, ctx)
    if accepted and staged == prep['original_index'] and staged != candidate:
        d.require(digest == prep['before'], error)
        d.git('--literal-pathspecs', 'add', '--', str(plan))
        staged = d.git('write-tree')
        d.require(staged == candidate, 'accepted plan staging changed unexpected index entries')
    expected, _ = stage_prepared_files(
        d, candidate, stage_spec, digest == prep['after'],
        lambda: finish_append_file(d, path, pending, data, digest, entry, written, prep, error),
        error, staged=staged,
    )
    # The last atomic write is the point of no automatic retry: a lost process may
    # already have invoked a rejecting hook even if HEAD still names the parent.
    if accepted:
        d.validate_accepted_intent(intent)
        d.validate_accepted_tree(expected, ctx)
        d.require(d.head() == intent['parent'] and d.git('write-tree') == expected and
                  d.dirty() <= {str(plan), str(path)} and hashlib.sha256(path.read_bytes()).hexdigest() == prep['after'], error)
    finalize_staged_commit(
        d, 'acceptance-commit' if accepted else 'plan-commit',
        {k: v for k, v in intent.items() if k != 'prepare'} | {'tree': expected},
        intent['parent'], expected, intent['subject'],
        verify=lambda: committed_plan_result(d) == intent['result'],
    )


def commit_review(d, path, entry, message, reviewed, plan_result=None, *, code_scope=None, accepted=None,
                  verification=None):
    legacy_no_modules = (
        ((d.file_for('continuation').exists() and d.load('continuation').get('has_modules_state') is False)
         or (d.file_for('jump').exists() and d.load('jump').get('has_modules_state') is False)
         or (d.file_for('switch').exists() and d.load('switch').get('has_modules_state') is False))
        and not d.file_for('modules-state').exists()
        and not d.modules_journal().exists()
    )
    if code_scope is not None and code_scope[2] == 'clean' and not legacy_no_modules:
        scope, base, _ = code_scope
        require_safe_file(path, 'unsafe review journal path')
        d.require(d.file_for('modules-state').exists(), 'missing module status state')
        mpath = d.modules_journal()
        mbytes, next_state = pm.prepare_update(mpath, d.load('modules-state'), reviewed, scope, verification)
        check_git_blob(d, mpath, mbytes, pm.MODULES_FILTER_ERROR)
        data = path.read_bytes() if path.exists() else None
        check_git_blob(d, path, (data or b'') + entry,
                       'Git filter changes review journal evidence; inspect attributes')
        prep = build_append_prep(d, path, data, entry,
                                 extra=build_replace_prep(d, mpath, mbytes, prefix='modules_'))
        intent = {
            'parent': reviewed,
            'subject': message,
            'result': 'clean',
            'scope': scope,
            'base': base,
            'prepare': prep,
            'verification': verification,
            'modules_state': next_state,
        }
        d.store('code-commit', intent)
        resume_code_prepare(d, intent)
        return
    data = path.read_bytes() if path.exists() else None
    journal = (data or b'') + entry
    blob = check_git_blob(d, path, journal, 'Git filter changes review journal evidence; inspect attributes')
    if plan_result:
        receipt = accepted['context'] if accepted else d.load('plan-start')
        # Write ahead of *both* visible journal mutations, including first creation.
        prep = build_append_prep(d, path, data, entry, blob=blob,
                                 extra={'draft': [receipt['raw_sha256'], receipt['mode']]})
        intent = {'parent': reviewed, 'subject': message, 'result': plan_result, 'prepare': prep, 'receipt': receipt}
        if accepted:
            prep['original_index'] = prep['candidate']
            prep['candidate'] = d.accepted_candidate(receipt, prep['original_index'])
            d.require(d.acceptance_context(receipt['failure']) == receipt and d.load('acceptance') == accepted,
                      'decision context changed before staging')
            intent.pop('receipt')
            intent['decision'] = accepted
        d.store('acceptance-commit' if accepted else 'plan-commit', intent)
        d.resume_plan_prepare(intent)
        return
    with path.open('ab') as f:
        f.write(entry)
    d.git('--literal-pathspecs', 'add', '--', str(path))
    expected = d.git('write-tree')
    d.require(d.git('rev-parse', f'{expected}:{path}') == blob, 'staged review journal differs from expected evidence')
    intent = None
    if code_scope is not None:
        scope, base, result = code_scope
        intent = {'parent': reviewed, 'tree': expected, 'subject': message,
                  'result': result, 'scope': scope, 'base': base}
        if verification is not None:
            intent['verification'] = verification
    finalize_staged_commit(d, 'code-commit' if intent is not None else None,
                           intent, reviewed, expected, message)
