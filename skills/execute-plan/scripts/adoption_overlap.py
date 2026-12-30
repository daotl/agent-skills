"""Scope attribution and overlapping-module history validation for execute-plan adoption."""
import re

import workflow_config as wc


_UNIT_REF_RE = re.compile(r'^U\d+$', re.I)
_CONV_HEADER_RE = re.compile(r'^[A-Za-z]+\(([^)]+)\)(?:!)?:')


def _module_names(partition):
    return [','.join(m['refs']) for m in partition['modules']]


def _plan_paths(plan):
    journals = set(map(str, wc.plan_journal_paths(plan)))
    plan_files = {str(plan), str(plan.with_name(plan.stem + '-review.md'))}
    return journals, plan_files, journals | plan_files


def other_scope_tokens(partition, scope):
    if not isinstance(partition, dict):
        return ()
    own = {scope, *scope.split(',')}
    tokens = []
    for name in _module_names(partition):
        if name == scope:
            continue
        for token in (name, *name.split(',')):
            if token and token not in own and token not in tokens:
                tokens.append(token)
    return tuple(tokens)


def subject_attributes_scope(subject, scope, *, other_scopes=()):
    header = _CONV_HEADER_RE.match(subject)
    if header:
        own_lower = {scope.lower(), *(p.lower() for p in scope.split(',') if p)}
        other_lower = {o.lower() for o in other_scopes if o} - own_lower
        if other_lower:
            hdr_tokens = sorted(own_lower | other_lower, key=len, reverse=True)
            hdr_alt = '|'.join(re.escape(tok) for tok in hdr_tokens)
            for match in re.finditer(rf'(?<!\w)(?:{hdr_alt})(?!\w)', header.group(1).lower()):
                if match.group(0) in other_lower:
                    return False
    all_tokens = sorted({scope, *(o for o in other_scopes if o)}, key=len, reverse=True)
    alternation = '|'.join(
        f'(?i:{re.escape(tok)})' if tok != scope and _UNIT_REF_RE.fullmatch(tok) else re.escape(tok)
        for tok in all_tokens
    )
    matched = False
    for match in re.finditer(rf'(?<!\w)(?:{alternation})(?!\w)', subject):
        if match.group(0) != scope:
            return False
        before = subject[:match.start()]
        after = subject[match.end():]
        if re.search(r'(?:[\w,/+&;|-]|[,/+&;|-]\s+)$', before) or re.match(r'^(?:[\w,/+&;|-]|\s+[,/+&;|-])', after):
            return False
        matched = True
    return matched


def _range_commits(d, rev_range):
    out = []
    for line in d.git('log', '--format=%H%x00%P%x00%s', rev_range).splitlines():
        sha, parents_str, subject = line.split('\x00', 2)
        out.append((sha, parents_str.split(), subject))
    return out


def _ex_only_range(d, rev_range, allowed):
    for sha, parents, _ in _range_commits(d, rev_range):
        if len(parents) != 1:
            return False
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if not touched or not (touched <= allowed):
            return False
    return True


def _tail_commits_ok(d, plan, source, rev_range, allowed_scopes):
    journals, plan_files, _ = _plan_paths(plan)
    review_commits = {
        r.get('commit'): r.get('scope') for r in (source.get('reviews') or [])
        if r.get('scope') in allowed_scopes and r.get('commit')
    }
    skipped_jumps = {
        e.get('jump_commit') for e in (source.get('skipped') or {}).values()
        if isinstance(e, dict) and e.get('jump_commit')
    }
    for sha, parents, subject in _range_commits(d, rev_range):
        if len(parents) != 1:
            return False
        r_scope = review_commits.get(sha)
        if r_scope and subject.startswith(f'code review ({r_scope}): '):
            continue
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if touched and touched <= plan_files:
            continue
        if (touched and touched <= journals
                and (subject.startswith('execute-plan: adopt prior run progress ')
                     or sha in skipped_jumps)):
            continue
        return False
    return True


def _trailing_head_ok(d, source_head, head, plan_files, ex, *,
                      next_scope=None, other_scopes=(), runtime_pin_only_fn=None):
    for sha, parents, subject in _range_commits(d, f'{source_head}..{head}'):
        if len(parents) != 1:
            return False
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if not touched:
            return False
        if touched <= plan_files:
            continue
        if touched == {'skills-lock.json'} and runtime_pin_only_fn and runtime_pin_only_fn(d, parents[0], sha):
            continue
        if next_scope and not any(p in ex or d.protected(p) for p in touched):
            if subject_attributes_scope(subject, next_scope, other_scopes=other_scopes):
                continue
        return False
    return True


def _proof_hop_ok(d, plan, source, cursor, proof, end_commit, tail_scopes, *, ancestor_fn):
    next_base = proof.get('base')
    proof_tip = proof.get('verified') or proof.get('implemented')
    if not (next_base and proof_tip and end_commit
            and ancestor_fn(cursor, next_base) and ancestor_fn(next_base, proof_tip)
            and ancestor_fn(proof_tip, end_commit)):
        return False
    _, _, ex = _plan_paths(plan)
    if not _ex_only_range(d, f'{cursor}..{next_base}', ex):
        return False
    if not d.git('rev-list', '-n', '1', f'{next_base}..{proof_tip}'):
        return False
    return proof_tip == end_commit or _tail_commits_ok(d, plan, source, f'{proof_tip}..{end_commit}', tail_scopes)


def _partial_window_ok(d, source, cursor, head, plan_files, ex, *,
                       ancestor_fn, next_base, unverified_tail_from=None, runtime_pin_only_fn=None):
    source_head = source.get('head')
    if not (next_base and source_head
            and ancestor_fn(cursor, next_base) and ancestor_fn(next_base, source_head)
            and ancestor_fn(source_head, head)):
        return False
    if unverified_tail_from and unverified_tail_from != source_head:
        if not ancestor_fn(unverified_tail_from, source_head):
            return False
        for sha, parents, _ in _range_commits(d, f'{unverified_tail_from}..{source_head}'):
            if len(parents) != 1:
                return False
            touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
            if not touched or any(p in ex or d.protected(p) for p in touched):
                return False
    if not _ex_only_range(d, f'{cursor}..{next_base}', ex):
        return False
    if not d.git('rev-list', '-n', '1', f'{next_base}..{source_head}'):
        return False
    return _trailing_head_ok(d, source_head, head, plan_files, ex, runtime_pin_only_fn=runtime_pin_only_fn)


def _module_is_clean(source, mod_scope, proof):
    return bool(proof) and (
        proof.get('kind') == 'committed-review-verification'
        or mod_scope in (source.get('completed') or {})
        or any(r.get('scope') == mod_scope and r.get('outcome') == 'clean'
               for r in (source.get('reviews') or ()))
    )


def commits_only_next_module_and_plan(d, plan, source, scope, commit, head, *,
                                      ancestor_fn, source_verification_fn, runtime_pin_only_fn=None):
    mod_names = _module_names(source['partition'])
    if scope not in mod_names:
        return False
    source_head = source.get('head')
    if not (source_head and ancestor_fn(commit, source_head) and ancestor_fn(source_head, head)):
        return False
    skipped = source.get('skipped') or {}
    partial = source.get('partial_implementation')
    remaining = [m for m in mod_names[mod_names.index(scope) + 1:] if m not in skipped]
    _, plan_files, ex = _plan_paths(plan)

    def _has_partial(mod_scope):
        return (isinstance(partial, dict) and partial.get('scope') == mod_scope
                and partial.get('head') == source_head and bool(partial.get('base')))

    cursor = commit
    for i, next_scope in enumerate(remaining):
        proof = source_verification_fn(d, source, next_scope)
        partial_ok = _has_partial(next_scope)
        if not proof and not partial_ok:
            return False
        if _module_is_clean(source, next_scope, proof):
            later_started = any(
                source_verification_fn(d, source, m) or _has_partial(m) for m in remaining[i + 1:]
            )
            if later_started:
                clean_commit = (source.get('completed') or {}).get(next_scope) or next(
                    (r.get('commit') for r in reversed(source.get('reviews') or ())
                     if r.get('scope') == next_scope and r.get('outcome') == 'clean' and r.get('commit')),
                    proof.get('verified') or proof.get('implemented'),
                )
                if not (clean_commit and ancestor_fn(clean_commit, source_head)
                        and _proof_hop_ok(d, plan, source, cursor, proof, clean_commit, {next_scope},
                                          ancestor_fn=ancestor_fn)):
                    return False
                cursor = clean_commit
                continue
            if not _proof_hop_ok(d, plan, source, cursor, proof, source_head, {next_scope, 'final-plan'},
                                 ancestor_fn=ancestor_fn):
                return False
            return _trailing_head_ok(d, source_head, head, plan_files, ex, runtime_pin_only_fn=runtime_pin_only_fn)

        other_scopes = other_scope_tokens(source['partition'], next_scope)
        if proof:
            if (_proof_hop_ok(d, plan, source, cursor, proof, source_head, {next_scope}, ancestor_fn=ancestor_fn)
                    and _trailing_head_ok(d, source_head, head, plan_files, ex,
                                          next_scope=next_scope, other_scopes=other_scopes,
                                          runtime_pin_only_fn=runtime_pin_only_fn)):
                return True
            final_ver = (source.get('artifacts') or {}).get('verified')
            has_final_verified = (
                isinstance(final_ver, list) and len(final_ver) == 3
                and final_ver[:2] == [next_scope, proof.get('base')]
            )
            if not has_final_verified and partial_ok:
                return _partial_window_ok(
                    d, source, cursor, head, plan_files, ex,
                    ancestor_fn=ancestor_fn, next_base=partial['base'],
                    unverified_tail_from=proof.get('verified') or proof.get('implemented'),
                    runtime_pin_only_fn=runtime_pin_only_fn,
                )
            return False
        return _partial_window_ok(
            d, source, cursor, head, plan_files, ex,
            ancestor_fn=ancestor_fn, next_base=partial['base'],
            runtime_pin_only_fn=runtime_pin_only_fn,
        )

    final_commits = {
        r.get('commit') for r in (source.get('reviews') or ())
        if r.get('scope') == 'final-plan' and r.get('commit')
    }
    if not any(sha in final_commits for sha, _, _ in _range_commits(d, f'{cursor}..{source_head}')):
        return False
    if not _tail_commits_ok(d, plan, source, f'{cursor}..{source_head}', {'final-plan'}):
        return False
    return _trailing_head_ok(d, source_head, head, plan_files, ex, runtime_pin_only_fn=runtime_pin_only_fn)
