"""Scope attribution and overlapping-module history validation for execute-plan adoption."""
import re

from adoption_common import (
    ancestor,
    journal_paths,
    names,
    only_runtime_pin_changed,
    plan_files,
    review_exclusions,
    source_verification,
)


_UNIT_REF_RE = re.compile(r'^U\d+$', re.I)
_CONV_HEADER_RE = re.compile(r'^[A-Za-z]+\(([^)]+)\)(?:!)?:')


def other_scope_tokens(partition, scope):
    if not isinstance(partition, dict):
        return ()
    own = {scope, *scope.split(',')}
    tokens = []
    for name in names(partition):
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


def _all_commits_ok(d, rev_range, predicate, *, allow_runtime_pin=False):
    for sha, parents, subject in _range_commits(d, rev_range):
        if len(parents) != 1:
            return False
        touched = d.git_paths('diff', '--no-renames', '--name-only', '-z', parents[0], sha)
        if not touched:
            return False
        if allow_runtime_pin and touched == {'skills-lock.json'} and only_runtime_pin_changed(d, parents[0], sha):
            continue
        if not predicate(sha, subject, touched):
            return False
    return True


def _ex_only_range(d, rev_range, allowed, *, allow_runtime_pin=False):
    return _all_commits_ok(d, rev_range, lambda _sha, _subj, touched: touched <= allowed,
                           allow_runtime_pin=allow_runtime_pin)


def _final_review_commits(source):
    return {
        *(r.get('commit') for r in (source.get('reviews') or ())
          if r.get('scope') == 'final-plan' and r.get('commit')),
        *(fc for fc in (source.get('carried_final_review_commits') or ()) if isinstance(fc, str)),
    }


def _tail_commits_ok(d, plan, source, rev_range, allowed_scopes):
    journals = journal_paths(plan)
    plan_only = plan_files(plan)
    review_commits = {
        r.get('commit'): r.get('scope') for r in (source.get('reviews') or [])
        if r.get('scope') in allowed_scopes and r.get('commit')
    }
    if 'final-plan' in allowed_scopes:
        for fc in _final_review_commits(source):
            review_commits.setdefault(fc, 'final-plan')
    skipped_jumps = {
        e.get('jump_commit') for e in (source.get('skipped') or {}).values()
        if isinstance(e, dict) and e.get('jump_commit')
    }

    def _ok(sha, subject, touched):
        r_scope = review_commits.get(sha)
        if r_scope and subject.startswith(f'code review ({r_scope}): '):
            return True
        if touched <= plan_only:
            return True
        return (touched <= journals
                and (subject.startswith('execute-plan: adopt prior run progress ')
                     or sha in skipped_jumps))

    return _all_commits_ok(d, rev_range, _ok, allow_runtime_pin=True)


def _trailing_head_ok(d, plan, source_head, head, *, next_scope=None, other_scopes=(),
                      allow_runtime_pin=True):
    journals = journal_paths(plan)
    plan_only = plan_files(plan)
    ex = review_exclusions(plan)

    def _ok(_sha, subject, touched):
        if touched <= plan_only:
            return True
        if touched <= journals and subject.startswith('execute-plan: adopt prior run progress '):
            return True
        if next_scope:
            return (not any(p in ex or d.protected(p) for p in touched)
                    and subject_attributes_scope(subject, next_scope, other_scopes=other_scopes))
        return False

    return _all_commits_ok(d, f'{source_head}..{head}', _ok, allow_runtime_pin=allow_runtime_pin)


def _proof_hop_ok(d, plan, source, cursor, proof, end_commit, tail_scopes):
    next_base = proof.get('base')
    proof_tip = proof.get('verified') or proof.get('implemented')
    if not (next_base and proof_tip and end_commit
            and ancestor(cursor, next_base) and ancestor(next_base, proof_tip)
            and ancestor(proof_tip, end_commit)):
        return False
    if not _ex_only_range(d, f'{cursor}..{next_base}', review_exclusions(plan), allow_runtime_pin=True):
        return False
    if not d.git('rev-list', '-n', '1', f'{next_base}..{proof_tip}'):
        return False
    return proof_tip == end_commit or _tail_commits_ok(d, plan, source, f'{proof_tip}..{end_commit}', tail_scopes)


def _partial_window_ok(d, plan, source, cursor, head, *, next_base, unverified_tail_from=None):
    source_head = source.get('head')
    if not (next_base and source_head
            and ancestor(cursor, next_base) and ancestor(next_base, source_head)
            and ancestor(source_head, head)):
        return False
    ex = review_exclusions(plan)
    if unverified_tail_from and unverified_tail_from != source_head:
        if not (ancestor(unverified_tail_from, source_head)
                and _all_commits_ok(d, f'{unverified_tail_from}..{source_head}',
                                    lambda _sha, _subj, touched: not any(p in ex or d.protected(p) for p in touched))):
            return False
    if not _ex_only_range(d, f'{cursor}..{next_base}', ex, allow_runtime_pin=bool(unverified_tail_from)):
        return False
    if not d.git('rev-list', '-n', '1', f'{next_base}..{source_head}'):
        return False
    return _trailing_head_ok(d, plan, source_head, head, allow_runtime_pin=bool(unverified_tail_from))


def _module_is_clean(source, mod_scope, proof):
    return bool(proof) and (
        proof.get('kind') == 'committed-review-verification'
        or mod_scope in (source.get('completed') or {})
        or any(r.get('scope') == mod_scope and r.get('outcome') == 'clean'
               for r in (source.get('reviews') or ()))
    )


def commits_only_next_module_and_plan(d, plan, source, scope, commit, head):
    mod_names = names(source['partition'])
    if scope not in mod_names:
        return False
    source_head = source.get('head')
    if not (source_head and ancestor(commit, source_head) and ancestor(source_head, head)):
        return False
    skipped = source.get('skipped') or {}
    partial = source.get('partial_implementation')
    remaining = [m for m in mod_names[mod_names.index(scope) + 1:] if m not in skipped]

    def _has_partial(mod_scope):
        return (isinstance(partial, dict) and partial.get('scope') == mod_scope
                and partial.get('head') == source_head and bool(partial.get('base')))

    cursor = commit
    for i, next_scope in enumerate(remaining):
        proof = source_verification(d, source, next_scope)
        partial_ok = _has_partial(next_scope)
        if not proof and not partial_ok:
            return False
        if _module_is_clean(source, next_scope, proof):
            later_started = any(
                source_verification(d, source, m) or _has_partial(m) for m in remaining[i + 1:]
            )
            if later_started:
                clean_commit = (source.get('completed') or {}).get(next_scope) or next(
                    (r.get('commit') for r in reversed(source.get('reviews') or ())
                     if r.get('scope') == next_scope and r.get('outcome') == 'clean' and r.get('commit')),
                    proof.get('verified') or proof.get('implemented'),
                )
                if not (clean_commit and ancestor(clean_commit, source_head)
                        and _proof_hop_ok(d, plan, source, cursor, proof, clean_commit, {next_scope})):
                    return False
                cursor = clean_commit
                continue
            if not _proof_hop_ok(d, plan, source, cursor, proof, source_head, {next_scope, 'final-plan'}):
                return False
            return _trailing_head_ok(d, plan, source_head, head)

        other_scopes = other_scope_tokens(source['partition'], next_scope)
        if proof:
            if (_proof_hop_ok(d, plan, source, cursor, proof, source_head, {next_scope})
                    and _trailing_head_ok(d, plan, source_head, head,
                                          next_scope=next_scope, other_scopes=other_scopes)):
                return True
            if not proof.get('final_verified') and partial_ok:
                return _partial_window_ok(
                    d, plan, source, cursor, head,
                    next_base=partial['base'],
                    unverified_tail_from=proof.get('verified') or proof.get('implemented'),
                )
            return False
        return _partial_window_ok(d, plan, source, cursor, head, next_base=partial['base'])

    final_commits = _final_review_commits(source)
    if not any(sha in final_commits for sha, _, _ in _range_commits(d, f'{cursor}..{source_head}')):
        return False
    if not _tail_commits_ok(d, plan, source, f'{cursor}..{source_head}', {'final-plan'}):
        return False
    return _trailing_head_ok(d, plan, source_head, head)
