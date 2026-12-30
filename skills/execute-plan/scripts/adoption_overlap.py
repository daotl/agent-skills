"""Scope attribution and overlapping-module history validation for execute-plan adoption."""
import re

import workflow_config as wc


_UNIT_REF_RE = re.compile(r'^U\d+$', re.I)
_CONV_HEADER_RE = re.compile(r'^[A-Za-z]+\(([^)]+)\)(?:!)?:')


def _module_names(partition):
    return [','.join(m['refs']) for m in partition['modules']]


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
        header_tokens = [t.strip().lower() for t in re.split(r'(?:\s+-\s+|[,/+&;|])+', header.group(1)) if t.strip()]
        if any(t in other_lower for t in header_tokens):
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


def _tail_commits_ok(d, plan, source, rev_range, allowed_scopes):
    journals = set(map(str, wc.plan_journal_paths(plan)))
    plan_str = str(plan)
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
        if touched == {plan_str}:
            continue
        if (touched and touched <= journals
                and (subject.startswith('execute-plan: adopt prior run progress ')
                     or sha in skipped_jumps)):
            continue
        return False
    return True


def _ex_only_range(d, rev_range, exclusions):
    for sha, parents, _ in _range_commits(d, rev_range):
        if len(parents) != 1:
            return False
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if not touched or not (touched <= exclusions):
            return False
    return True


def _next_module_window_ok(d, plan, source, next_scope, commit, head, *,
                           ancestor_fn, next_base, proof_tip, allow_scoped_trailing,
                           check_tail, unverified_tail_from=None, tail_scopes=None):
    source_head = source.get('head')
    if not (next_base and proof_tip
            and ancestor_fn(commit, next_base) and ancestor_fn(next_base, proof_tip)
            and ancestor_fn(proof_tip, source_head) and ancestor_fn(source_head, head)):
        return False
    plan_str = str(plan)
    ex = {plan_str, *map(str, wc.plan_journal_paths(plan))}
    if check_tail and proof_tip != source_head:
        if not _tail_commits_ok(d, plan, source, f'{proof_tip}..{source_head}', tail_scopes or {next_scope}):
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
    if not _ex_only_range(d, f'{commit}..{next_base}', ex):
        return False
    if not d.git('rev-list', '-n', '1', f'{next_base}..{proof_tip}'):
        return False
    other_scopes = other_scope_tokens(source['partition'], next_scope)
    for sha, parents, subject in _range_commits(d, f'{source_head}..{head}'):
        if len(parents) != 1:
            return False
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if not touched:
            return False
        if touched == {plan_str}:
            continue
        if allow_scoped_trailing and not any(p in ex or d.protected(p) for p in touched):
            if subject_attributes_scope(subject, next_scope, other_scopes=other_scopes):
                continue
        return False
    return True


def _module_is_clean(source, mod_scope, proof):
    return bool(proof) and (
        proof.get('kind') == 'committed-review-verification'
        or mod_scope in (source.get('completed') or {})
        or any(r.get('scope') == mod_scope and r.get('outcome') == 'clean'
               for r in (source.get('reviews') or ()))
    )


def commits_only_next_module_and_plan(d, plan, source, scope, commit, head, *,
                                      ancestor_fn, source_verification_fn):
    mod_names = _module_names(source['partition'])
    if scope not in mod_names:
        return False
    skipped = source.get('skipped') or {}
    source_head = source.get('head')
    partial = source.get('partial_implementation')
    remaining = [m for m in mod_names[mod_names.index(scope) + 1:] if m not in skipped]
    plan_str = str(plan)
    ex = {plan_str, *map(str, wc.plan_journal_paths(plan))}

    def _has_partial(mod_scope):
        return (isinstance(partial, dict) and partial.get('scope') == mod_scope
                and partial.get('head') == source_head and bool(partial.get('base')))

    cursor = commit
    for i, next_scope in enumerate(remaining):
        proof = source_verification_fn(d, source, next_scope)
        partial_ok = _has_partial(next_scope)
        if not proof and not partial_ok:
            if i > 0:
                break
            return False
        next_is_clean = _module_is_clean(source, next_scope, proof)
        later_started = any(
            source_verification_fn(d, source, m) or _has_partial(m) for m in remaining[i + 1:]
        )
        if next_is_clean and later_started:
            next_base = proof.get('base')
            proof_tip = proof.get('verified') or proof.get('implemented')
            clean_commit = (source.get('completed') or {}).get(next_scope) or next(
                (r.get('commit') for r in reversed(source.get('reviews') or ())
                 if r.get('scope') == next_scope and r.get('outcome') == 'clean' and r.get('commit')),
                proof_tip,
            )
            if not (next_base and proof_tip and clean_commit
                    and ancestor_fn(cursor, next_base) and ancestor_fn(next_base, proof_tip)
                    and ancestor_fn(proof_tip, clean_commit) and ancestor_fn(clean_commit, source_head)):
                return False
            if not _ex_only_range(d, f'{cursor}..{next_base}', ex):
                return False
            if not d.git('rev-list', '-n', '1', f'{next_base}..{proof_tip}'):
                return False
            if proof_tip != clean_commit and not _tail_commits_ok(d, plan, source, f'{proof_tip}..{clean_commit}', {next_scope}):
                return False
            cursor = clean_commit
            continue
        candidates = []
        if proof:
            next_base = proof.get('base')
            proof_tip = proof.get('verified') or proof.get('implemented')
            if not next_base or not proof_tip:
                return False
            tail_scopes = {next_scope, 'final-plan'} if next_is_clean else {next_scope}
            candidates.append((next_base, proof_tip, not next_is_clean, True, None, tail_scopes))
            final_ver = (source.get('artifacts') or {}).get('verified')
            has_final_verified = (
                isinstance(final_ver, list) and len(final_ver) == 3
                and final_ver[:2] == [next_scope, next_base]
            )
            if not next_is_clean and not has_final_verified and partial_ok:
                candidates.append((partial['base'], source_head, False, False, proof_tip, {next_scope}))
        elif partial_ok:
            candidates.append((partial['base'], source_head, False, False, None, {next_scope}))
        return any(
            _next_module_window_ok(
                d, plan, source, next_scope, cursor, head,
                ancestor_fn=ancestor_fn, next_base=nb, proof_tip=pt,
                allow_scoped_trailing=ast_ok, check_tail=ct,
                unverified_tail_from=utf, tail_scopes=ts,
            )
            for nb, pt, ast_ok, ct, utf, ts in candidates
        )

    # Last clean module followed only by recorded final-plan review commits (and optional plan-only tail).
    if not (source_head and ancestor_fn(cursor, source_head) and ancestor_fn(source_head, head)):
        return False
    final_commits = {
        r.get('commit') for r in (source.get('reviews') or ())
        if r.get('scope') == 'final-plan' and r.get('commit')
    }
    tail = _range_commits(d, f'{cursor}..{source_head}')
    if not any(sha in final_commits for sha, _, _ in tail):
        return False
    if not _tail_commits_ok(d, plan, source, f'{cursor}..{source_head}', {'final-plan'}):
        return False
    for sha, parents, _ in _range_commits(d, f'{source_head}..{head}'):
        if len(parents) != 1:
            return False
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if touched != {plan_str}:
            return False
    return True
