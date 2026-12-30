"""Read-only compatibility and boundary selection for execute-plan adoption."""
import difflib
import hashlib
import json
import re
import shlex
import subprocess

from acceptance_cli import REV_RE, require
import linked_run as lr
import plan_markdown as pmd
import workflow_config as wc


SEQUENCE = {'implement': 1, 'impl_verified': 2, 'simplify': 3, 'verify': 4,
            'review': 5, 'fix': 6, 'fix_verified': 7, 'clean': 8}
_UNITS = re.compile(r'^(?P<scope>[^:#\s]+):(?P<stage>[a-z_]+)(?:#(?P<round>[1-9][0-9]*))?$')


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=True).encode()).hexdigest()


def ancestor(a, b):
    if not isinstance(a, str) or not REV_RE.fullmatch(a):
        return False
    result = subprocess.run(['git', 'merge-base', '--is-ancestor', a, b], capture_output=True)
    require(result.returncode in (0, 1), 'cannot inspect evidence commit ancestry')
    return result.returncode == 0


def blob(d, rev, path):
    entry = d.git('--literal-pathspecs', 'ls-tree', rev, '--', str(path))
    if not entry:
        return None
    mode, kind, oid = entry.split('\t', 1)[0].split()
    require(kind == 'blob' and mode in ('100644', '100755'), f'invalid evidence path: {path}')
    return oid


def approved_text(d, rev, plan):
    oid = blob(d, rev, plan)
    require(oid is not None, f'plan does not exist at {rev}')
    return subprocess.check_output(['git', 'cat-file', 'blob', oid]).decode()


def plan_parts(d, text):
    ids, declarations = d.plan_units(text)
    front, body = pmd.split_frontmatter(text)
    lines = body.splitlines()
    headings_all = pmd.scan_headings(body)
    units = [h for h in headings_all if h.unit_id]
    headings = [(h.unit_id, h.level, h.title) for h in units]
    require(ids == [h[0] for h in headings], 'unsupported unit heading format for adoption')
    unit_text = {}
    shared = list(lines[:units[0].start_line]) if units else lines
    for h in units:
        end = next((n.start_line for n in headings_all if n.start_line > h.start_line and n.level <= h.level), len(lines))
        unit_text[h.unit_id] = '\n'.join(lines[h.start_line:end]).strip()
        next_unit = next((n.start_line for n in units if n.start_line > h.start_line), len(lines))
        shared.extend(lines[end:next_unit])
    return (headings, declarations), unit_text, (front, '\n'.join(shared).strip())


def partition_origin(d, partition):
    return partition.get('historical_base', d.partition_base(partition))


def names(partition):
    return [','.join(m['refs']) for m in partition['modules']]


def journal_paths(plan):
    return {str(p) for p in wc.plan_journal_paths(plan)}


def review_exclusions(plan):
    # These files are independently approved/audited; only adoption may compare across them.
    return journal_paths(plan) | {str(plan), str(plan.with_name(plan.stem + '-review.md'))}


def pathspec(exclusions):
    return ['--', '.', *(f':(exclude,literal){p}' for p in sorted(exclusions))]


def patch_bytes(base, head, exclusions):
    return subprocess.check_output(['git', 'diff', '--no-ext-diff', '--no-textconv', '--binary',
                                    base, head, *pathspec(exclusions)])


def patch_summary(d, base, head, exclusions):
    patch = patch_bytes(base, head, exclusions)
    paths = d.git_paths('diff', '--no-renames', '--name-only', '-z', base, head, *pathspec(exclusions))
    return dict(base=base, head=head, sha256=hashlib.sha256(patch).hexdigest(),
                paths=sorted(paths), excludes=sorted(exclusions))


def _only_runtime_pin_changed(d, base, head):
    path = 'skills-lock.json'
    def parts(rev):
        oid = blob(d, rev, path)
        if oid is None:
            return None
        data = json.loads(subprocess.check_output(['git', 'cat-file', 'blob', oid]))
        skill = data['skills']['execute-plan']
        if (skill.get('source') != 'daotl/agent-skills' or skill.get('sourceType') != 'github'
                or skill.get('skillPath') != 'skills/execute-plan/SKILL.md'):
            return None
        for key in ('commit', 'ref', 'computedHash'):
            skill.pop(key, None)
        return data
    try:
        prior = parts(base)
        return prior is not None and prior == parts(head)
    except (KeyError, TypeError, ValueError):
        return False


def equal_tree(d, a, b, excluded):
    return not d.git_paths('diff', '--no-renames', '--name-only', '-z', a, b, *pathspec(excluded))


def _entry(source, boundary, status, reason, **fields):
    return dict(boundary=boundary, source_run=source['id'], runtime_version=source['version'],
                status=status, reason_code=reason, **fields)


def _target(raw, scopes):
    if raw is None:
        return None
    if raw in ('plan', 'plan:accepted', 'plan:clean', 'partition', 'size_modules'):
        return raw, None, None
    match = _UNITS.fullmatch(raw)
    require(match is not None, f'invalid adoption boundary: {raw}')
    scope, stage, round_no = match['scope'], match['stage'], match['round']
    if scope == 'final-plan':
        scope = 'final'
    if stage == 'verified':
        stage = 'verify'
    require(stage in SEQUENCE and (round_no is None or stage in ('review', 'fix', 'fix_verified'))
            and (scope == 'final' or scope in scopes)
            and (scope != 'final' or stage in ('review', 'fix', 'fix_verified', 'clean')),
            f'unknown adoption boundary: {raw}')
    return scope, stage, int(round_no) if round_no else None


_UNSET = object()


def _policy_comparable(policy_doc, review_stage):
    out = {k: v for k, v in policy_doc.items() if k != 'peer'}
    if isinstance(out.get('artifacts'), dict):
        out['artifacts'] = {
            name: (val[review_stage] if isinstance(val, dict) and review_stage in val else val)
            for name, val in out['artifacts'].items()
        }
    return out


def _review_policy_ok(d, source, reviewed, head, policy, report, *, source_policy=_UNSET,
                      review_stage='code_review'):
    # Without comparable configuration/route and a current valid report, reuse is unsafe.
    if source_policy is _UNSET:
        source_policy = source.get('review_policy')
    if (source_policy is None or not isinstance(report, dict)
            or _policy_comparable(source_policy, review_stage) != _policy_comparable(policy, review_stage)):
        return False
    if d.committed_config(reviewed) != d.committed_config(head):
        return False
    dest_peer = policy.get('peer') if isinstance(policy.get('peer'), dict) else {}
    src_peer = source_policy.get('peer') if isinstance(source_policy.get('peer'), dict) else {}
    effective_peer = dict(dest_peer)
    if src_peer.get('require_independent_peer'):
        effective_peer['require_independent_peer'] = True
    try:
        d.validate_report(report, route_context=(policy.get('route'), effective_peer, True))
    except ValueError:
        return False
    return True


def _source_verification(d, source, scope):
    arts = source.get('artifacts') or {}
    current = source.get('scope') or {}
    if current.get('scope') == scope:
        base = current.get('base')
        verified = arts.get('verified') or arts.get('impl-verified')
        verified_at = verified[2] if isinstance(verified, list) and len(verified) == 3 and verified[:2] == [scope, base] else None
        record = arts.get('verification')
        impl = arts.get('impl-verified')
        hint = (arts.get('impl-handoff') or {}).get('impl_head')
        if hint and impl == [scope, base, hint]:
            implemented_at = hint
        else:
            implemented_at = verified_at
        if verified_at and d.pm.saved_verification(record, scope, base, verified_at):
            return dict(scope=scope, base=base, implemented=implemented_at, verified=verified_at, verification=record,
                        simplify=arts.get('simplify'), handoff=arts.get('impl-handoff'), kind='driver-verification')
        delivery = source.get('implementation') or {}
        if delivery.get('scope') == scope and delivery.get('base') == base:
            return dict(scope=scope, base=base, implemented=delivery['head'], verified=None,
                        verification=None, simplify=None, handoff=None, kind='implementation-delivery')
    # Completed modules rotate the live verification/scope files. Use the matching committed review intent.
    for review in reversed(source.get('reviews') or []):
        if review.get('scope') == scope and review.get('outcome') == 'clean' and review.get('verification'):
            return dict(scope=scope, base=review['base'], implemented=review['reviewed'], verified=review['reviewed'],
                        verification=review['verification'], simplify=review.get('simplify'), handoff=None,
                        kind='committed-review-verification')
    return None


def _own_unit_changed(current, old, scope):
    _, new_u, _ = current
    _, old_u, _ = old
    units = scope.split(',')
    if any(u not in new_u or u not in old_u for u in units):
        return _shared_plan_changed(current, old)
    return any(new_u[u] != old_u[u] for u in units)


def _shared_plan_changed(current, old):
    return current[2] != old[2]


def _changes_to_unit(current, old, scope):
    return _shared_plan_changed(current, old) or _own_unit_changed(current, old, scope)


def _shared_section_text(parts):
    front, shared = parts[2]
    return f'{front.rstrip()}\n\n{shared}'.strip() if front else shared


def _shared_plan_diff(old_parts, new_parts, *, plan, old_rev, new_rev):
    lines = list(difflib.unified_diff(
        _shared_section_text(old_parts).splitlines(),
        _shared_section_text(new_parts).splitlines(),
        fromfile=f'{old_rev[:12]}:{plan} (shared)',
        tofile=f'{new_rev[:12]}:{plan} (shared)',
        lineterm='',
    ))
    return '\n'.join(lines) + ('\n' if lines else '')


def _other_scope_tokens(partition, scope):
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


_UNIT_REF_RE = re.compile(r'^U\d+$', re.I)


def _subject_attributes_scope(subject, scope, *, other_scopes=()):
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


def _next_module_window_ok(d, plan, source, next_scope, commit, head, *,
                           next_base, proof_tip, allow_scoped_trailing, check_tail,
                           unverified_tail_from=None):
    source_head = source.get('head')
    if not (next_base and proof_tip
            and ancestor(commit, next_base) and ancestor(next_base, proof_tip)
            and ancestor(proof_tip, source_head) and ancestor(source_head, head)):
        return False
    ex = review_exclusions(plan)
    journals = journal_paths(plan)
    plan_str = str(plan)

    def _range_commits(rev_range):
        out = []
        for line in d.git('log', '--format=%H%x00%P%x00%s', rev_range).splitlines():
            sha, parents_str, subject = line.split('\x00', 2)
            out.append((sha, parents_str.split(), subject))
        return out

    def _touched(parent, sha):
        return d.git_paths('diff', '--no-renames', '--name-only', '-z', parent, sha)

    if check_tail and proof_tip != source_head:
        next_review_commits = {
            r.get('commit') for r in (source.get('reviews') or [])
            if r.get('scope') == next_scope and r.get('commit')
        }
        skipped_jumps = {
            e.get('jump_commit') for e in (source.get('skipped') or {}).values()
            if isinstance(e, dict) and e.get('jump_commit')
        }
        for sha, parents, subject in _range_commits(f'{proof_tip}..{source_head}'):
            if len(parents) != 1:
                return False
            if sha in next_review_commits and subject.startswith(f'code review ({next_scope}): '):
                continue
            touched = _touched(parents[0], sha)
            if touched == {plan_str}:
                continue
            if (touched and touched <= journals
                    and (subject.startswith('execute-plan: adopt prior run progress ')
                         or sha in skipped_jumps)):
                continue
            return False
    if unverified_tail_from and unverified_tail_from != source_head:
        if not ancestor(unverified_tail_from, source_head):
            return False
        for sha, parents, _ in _range_commits(f'{unverified_tail_from}..{source_head}'):
            if len(parents) != 1:
                return False
            touched = _touched(parents[0], sha)
            if not touched or any(p in ex or d.protected(p) for p in touched):
                return False
    for sha, parents, _ in _range_commits(f'{commit}..{next_base}'):
        if len(parents) != 1:
            return False
        touched = _touched(parents[0], sha)
        if not touched or not (touched <= ex):
            return False
    if not d.git('rev-list', '-n', '1', f'{next_base}..{proof_tip}'):
        return False
    other_scopes = _other_scope_tokens(source['partition'], next_scope)
    for sha, parents, subject in _range_commits(f'{source_head}..{head}'):
        if len(parents) != 1:
            return False
        touched = _touched(parents[0], sha)
        if not touched:
            return False
        if touched == {plan_str}:
            continue
        if allow_scoped_trailing and not any(p in ex or d.protected(p) for p in touched):
            if _subject_attributes_scope(subject, next_scope, other_scopes=other_scopes):
                continue
        return False
    return True


def _commits_only_next_module_and_plan(d, plan, source, scope, commit, head):
    mod_names = names(source['partition'])
    if scope not in mod_names:
        return False
    skipped = source.get('skipped') or {}
    next_idx = mod_names.index(scope) + 1
    while next_idx < len(mod_names) and mod_names[next_idx] in skipped:
        next_idx += 1
    if next_idx >= len(mod_names):
        return False
    next_scope = mod_names[next_idx]
    source_head = source.get('head')
    proof = _source_verification(d, source, next_scope)
    partial = source.get('partial_implementation')
    partial_ok = (isinstance(partial, dict) and partial.get('scope') == next_scope
                  and partial.get('head') == source_head and bool(partial.get('base')))
    candidates = []
    if proof:
        next_base = proof.get('base')
        proof_tip = proof.get('verified') or proof.get('implemented')
        if not next_base or not proof_tip:
            return False
        next_is_clean = (
            proof.get('kind') == 'committed-review-verification'
            or next_scope in (source.get('completed') or {})
            or any(r.get('scope') == next_scope and r.get('outcome') == 'clean'
                   for r in (source.get('reviews') or ()))
        )
        candidates.append((next_base, proof_tip, not next_is_clean, True, None))
        final_ver = (source.get('artifacts') or {}).get('verified')
        has_final_verified = (
            isinstance(final_ver, list) and len(final_ver) == 3
            and final_ver[:2] == [next_scope, next_base]
        )
        if not next_is_clean and not has_final_verified and partial_ok:
            candidates.append((partial['base'], source_head, False, False, proof_tip))
    elif partial_ok:
        candidates.append((partial['base'], source_head, False, False, None))
    return any(
        _next_module_window_ok(
            d, plan, source, next_scope, commit, head,
            next_base=nb, proof_tip=pt, allow_scoped_trailing=ast_ok,
            check_tail=ct, unverified_tail_from=utf,
        )
        for nb, pt, ast_ok, ct, utf in candidates
    )


def _matching_partition(d, plan, current, source):
    part = source.get('partition')
    if not part:
        return False
    historical = plan_parts(d, approved_text(d, part['reviewed_sha'], plan))
    return historical[0] == current[0]


def _review_match(d, candidate, current_patch, source, head, policy, exclusions):
    loc = candidate.get('reviewed')
    if (not loc or not ancestor(loc, head) or not candidate.get('patch_sha256')
            or any(blob(d, loc, p) != blob(d, head, p) for p in exclusions if p.endswith('-plan.md'))):
        return False
    if candidate.get('base') != current_patch['base']:
        return False
    review_policy = candidate['review_policy'] if 'review_policy' in candidate else _UNSET
    return (candidate['patch_sha256'] == current_patch['sha256']
            and not d.git_paths('diff', '--no-renames', '--name-only', '-z', loc, head, *pathspec(exclusions))
            and _review_policy_ok(d, source, loc, head, policy, candidate.get('report'),
                                  source_policy=review_policy))


def _stage_rank(boundary):
    stage, _, round_no = boundary.partition('#')
    if SEQUENCE[stage] >= SEQUENCE['review'] and stage != 'clean':
        return 10 + int(round_no or 10_000) * 3 + (SEQUENCE[stage] - SEQUENCE['review'])
    return 100_000 if stage == 'clean' else SEQUENCE[stage]


def _stage_allowed(stage, cap):
    if cap is None:
        return True
    boundary, number = cap
    if boundary == 'review' and number is None:
        return stage.split('#', 1)[0] not in ('fix', 'fix_verified', 'clean')
    return _stage_rank(stage) <= _stage_rank(boundary + (f'#{number}' if number else ''))


def _inherited_findings(sources, scope, base):
    carried = []
    for src in sources:
        entry = (src.get('inherited_findings') or {}).get(scope)
        if isinstance(entry, dict) and entry.get('base') in (None, base):
            carried.extend(entry.get('findings') or ())
    return list(dict.fromkeys(carried))


def _scope_review_rounds(selected, scope, base):
    rounds = {}
    for src in selected or ():
        for r in src.get('reviews') or []:
            if r.get('scope') == scope and r.get('base') == base:
                number = r.get('logical_round', r['round'])
                if number not in rounds or (not rounds[number][1].get('commit') and r.get('commit')):
                    rounds[number] = (src, r)
    return sorted(rounds.items())


def _active_plan(d, plan, head, scope, proof, selected, policy, cap, entries):
    source, evidence = proof
    base = evidence['base']
    ex = review_exclusions(plan)
    require(ancestor(evidence['implemented'], head) and ancestor(base, evidence['implemented']),
            f'{scope}: implementation commits are absent from the destination')
    patch = patch_summary(d, base, head, ex)
    original_patch = patch_summary(d, base, evidence['implemented'], ex)
    verify_at = evidence['verified']
    if verify_at:
        require(ancestor(verify_at, head) and ancestor(evidence['implemented'], verify_at),
                f'{scope}: verification commit is absent from the destination')
        original_patch = patch_summary(d, base, verify_at, ex)
    new_paths = set(patch['paths']) - set(original_patch['paths'])
    imported_since = verify_at or evidence['implemented']
    imported = []
    for line in d.git('log', '--reverse', '--format=%H%x09%s', f'{imported_since}..{head}', *pathspec(ex)).splitlines():
        commit, _, subject = line.partition('\t')
        if subject.startswith(f'code review ({scope}): ') and any(
            r.get('commit') == commit for s in selected for r in (s.get('reviews') or [])
        ):
            continue
        imported.append(commit)
    if new_paths:
        # Keep a runtime-only pin change in the patch and checks, but not as ambiguous module work.
        allowed = {'skills-lock.json'} if _only_runtime_pin_changed(d, imported_since, head) else set()
        # Supplemental paths need a scope-labelled commit and fresh human authorization.
        other_scopes = _other_scope_tokens(source.get('partition'), scope)
        for commit in imported:
            subject = d.git('show', '-s', '--format=%s', commit)
            if _subject_attributes_scope(subject, scope, other_scopes=other_scopes):
                allowed |= d.git_paths('diff', '--no-renames', '--name-only', '-z', f'{commit}^', commit)
        require(new_paths <= allowed, f'{scope}: changes outside the retained module need explicit scope attribution: ' + ', '.join(sorted(new_paths - allowed)))
    require(patch['paths'] and not any(d.protected(p) for p in patch['paths']),
            f'{scope}: retained module has an empty patch or changes protected paths')
    entries.append(_entry(source, f'{scope}:implement', 'adoptable', 'committed_implementation',
                          head=evidence['implemented'], base=base, evidence=evidence['kind']))
    simplify = evidence['simplify']
    if simplify:
        entries.append(_entry(source, f'{scope}:simplify', 'adoptable', 'committed_simplification',
                              outcome=simplify.get('status'), head=simplify.get('head')))
    same_tree = verify_at is not None and equal_tree(d, verify_at, head, journal_paths(plan)) and not imported
    expected_checks = ['git diff --check', *map(shlex.join, d.selected_checks(set(patch['paths'])))]
    record = evidence['verification'] or {}
    same_checks = record.get('driver') == expected_checks
    structured = isinstance(record.get('evidence'), dict) and type(record['evidence'].get('behavior_change')) is bool
    verify_ok = same_tree and same_checks and structured and _stage_allowed('verify', cap)
    verify_status = 'adoptable' if verify_ok else 'stale'
    reason = ('matching_driver_checks' if verify_ok else 'verification_missing' if not verify_at else
              'verification_input_changed' if not (same_tree and same_checks) else
              'current_structured_evidence_required' if not structured else 'beyond_selected_boundary')
    # Split runtimes may have a verification checkpoint before and after simplify.
    entries.extend(_entry(source, f'{scope}:{stage}', verify_status, reason, head=verify_at,
                          reearn=None if verify_ok else f'{scope}:verify')
                   for stage in ('impl_verified', 'verify'))
    needs_simplify = bool(d.stage('simplify')) and (not simplify or not _stage_allowed('simplify', cap))
    active = dict(scope=scope, base=base, patch=patch, imports=imported, needs_simplify=needs_simplify,
                  verification=record if verify_ok else None, skills=[], source_run=source['id'],
                  verification_source=record or None, simplify=simplify,
                  first_stage=('simplify' if needs_simplify else 'review')
                  if verify_ok and _stage_allowed('verify', cap) else 'verify',
                  findings=_inherited_findings(selected, scope, base), used_rounds=0, fix_report=None)
    if not simplify and source['version'] not in {'0.6.0', '0.7.0', '0.8.0'} and not verify_at:
        active['first_stage'] = 'verify'
    active['used_rounds'] = max((src.get('review_round_floor', {}).get(scope, 0) for src in selected), default=0)
    for number, (src, review) in _scope_review_rounds(selected, scope, base):
        stage = f'review#{number}'
        if not _stage_allowed(stage, cap):
            continue
        outcome = review['outcome']
        report = review.get('report') or {}
        findings = report.get('findings') or []
        exact = outcome != 'incomplete' and _review_match(d, review, patch, src, head, policy, ex)
        entries.append(_entry(src, f'{scope}:{stage}', 'adoptable' if exact else 'stale',
                              'matching_review' if exact else 'incomplete_review' if outcome == 'incomplete' else 'review_input_changed',
                              head=review.get('reviewed'), findings=findings,
                              outcome=outcome, reearn=None if exact else f'{scope}:review'))
        if outcome != 'incomplete':
            active['used_rounds'] = max(active['used_rounds'], number)
        elif imported and findings:
            # An authorized imported fix is not a fresh review, but it uses a round.
            active['used_rounds'] = max(active['used_rounds'], number)
        elif findings or outcome == 'incomplete':
            active['incomplete_review'] = True
        if findings and outcome != 'clean':
            active['findings'] = list(dict.fromkeys([*active['findings'], *findings]))
        if outcome == 'fixed':
            for fixed in ('fix','fix_verified'):
                if _stage_allowed(f'{fixed}#{number}', cap):
                    entries.append(_entry(src, f'{scope}:{fixed}#{number}', verify_status, reason,
                                          head=review.get('commit'), reearn=None if verify_ok else f'{scope}:verify'))
        if exact and outcome == 'findings' and findings:
            active['fix_report'] = report
            if verify_ok and not needs_simplify:
                active['first_stage'] = 'fix'
    return active


def _select_active_candidate(candidates, build_fn, entries, adopted, reject_boundary, reject_reason):
    error = None
    for candidate in candidates:
        active_rows = []
        try:
            active = build_fn(candidate, active_rows)
        except ValueError as exc:
            error = str(exc)
            continue
        entries += active_rows
        adopted += [r for r in active_rows if r['status'] == 'adoptable']
        return active
    entries.append(_entry(candidates[0][0], reject_boundary, 'rejected', reject_reason, detail=error))
    return None


def _partial_active_plan(d, plan, head, scope, candidate, entries, *, selected=(), exclusions=None):
    source, partial = candidate
    base = partial['base']
    ex = exclusions if exclusions is not None else review_exclusions(plan)
    require(ancestor(base, partial['head']),
            f'{scope}: partial implementation commits are absent from the destination')
    require(equal_tree(d, partial['head'], head, ex),
            f'{scope}: unattributed changes landed after the partial source checkout')
    patch = patch_summary(d, base, head, ex)
    require(patch['paths'] and not any(d.protected(p) for p in patch['paths']),
            f'{scope}: partial module has an empty patch or changes protected paths')
    commits = [
        {'sha': sha, 'subject': subject}
        for line in d.git('log', '--reverse', '--format=%H%x09%s', f'{base}..{head}', *pathspec(ex)).splitlines()
        for sha, _, subject in [line.partition('\t')]
    ]
    require(commits, f'{scope}: partial module has no unreviewed commits above base')
    prior_findings = []
    incomplete_review = False
    for _, (_, review) in _scope_review_rounds(selected, scope, base):
        outcome = review.get('outcome')
        findings = (review.get('report') or {}).get('findings') or []
        if findings and outcome != 'clean':
            prior_findings = list(dict.fromkeys([*prior_findings, *findings]))
            incomplete_review = True
        elif outcome == 'incomplete':
            incomplete_review = True
    entries.append(_entry(source, f'{scope}:implement', 'adoptable', 'partial_implementation',
                          head=partial['head'], base=base, commits=[c['sha'] for c in commits]))
    result = dict(
        scope=scope, base=base, patch=patch, imports=[c['sha'] for c in commits],
        unreviewed_commits=commits, needs_simplify=False, verification=None, skills=[],
        source_run=source['id'], verification_source=None, simplify=None,
        first_stage='implement', findings=prior_findings, used_rounds=0, fix_report=None,
        prior_receipt=partial.get('receipt') or {},
    )
    if incomplete_review:
        result['incomplete_review'] = True
    return result


def _clean_candidates(d, plan, head, scope, resume_base, current, sources, policy, cap):
    for source in sources:
        for review in source.get('reviews') or []:
            if (review.get('scope') != scope or review.get('outcome') != 'clean'
                    or not review.get('commit') or not review.get('verification')):
                continue
            base, reviewed, commit = review['base'], review['reviewed'], review['commit']
            if (not ancestor(resume_base, base) or not ancestor(commit, head)
                    or not equal_tree(d, resume_base, base, review_exclusions(plan))):
                continue
            review_plan = plan_parts(d, approved_text(d, reviewed, plan))
            if _own_unit_changed(current, review_plan, scope):
                continue
            shared_changed = _shared_plan_changed(current, review_plan)
            paths = sorted(d.git_paths('diff', '--no-renames', '--name-only', '-z', base, reviewed,
                                       *pathspec(review_exclusions(plan))))
            if len(source['partition']['modules']) == 1 and (
                shared_changed or not equal_tree(d, reviewed, head, review_exclusions(plan))
            ):
                continue
            if not paths:
                continue
            overlapping = bool(d.git('--literal-pathspecs', 'log', '--format=%H', '--full-history',
                                     f'{commit}..{head}', '--', *paths))
            if overlapping and not _commits_only_next_module_and_plan(d, plan, source, scope, commit, head):
                continue
            historical_patch = patch_summary(d, base, reviewed, journal_paths(plan))['sha256']
            if (review.get('patch_sha256') != historical_patch
                    and review.get('patch_sha256') != patch_summary(d, base, reviewed, review_exclusions(plan))['sha256']):
                continue
            review_policy = review['review_policy'] if 'review_policy' in review else _UNSET
            if not _review_policy_ok(d, source, reviewed, head, policy, review.get('report'),
                                     source_policy=review_policy):
                continue
            if cap is None or _stage_allowed('clean', cap):
                yield source, review, shared_changed, review_plan, overlapping

def _skip_candidates(d, plan, head, scope, resume_base, sources):
    for source in sources:
        skipped = source.get('skipped') or {}
        if scope not in skipped:
            continue
        entry = skipped[scope]
        jump = entry['jump_commit']
        if not (ancestor(resume_base, jump) and ancestor(jump, head)):
            continue
        part = source['partition']
        predecessor = partition_origin(d, part)
        for earlier in names(part):
            if earlier == scope:
                break
            predecessor = (source.get('completed') or {}).get(earlier) or skipped[earlier]['jump_commit']
        if ancestor(predecessor, jump) and equal_tree(d, resume_base, predecessor, review_exclusions(plan)):
            yield source, entry


def select_prefix(d, plan, head, sources, boundary=None, *, policy=None):
    """Reduce observed ledgers to one compatible prefix plus an explicit first action."""
    policy = policy or {}
    current = plan_parts(d, approved_text(d, head, plan))
    partition_sources = [s for s in sources if s.get('partition')]
    scopes = {scope for s in partition_sources for scope in names(s['partition'])}
    cap = _target(boundary, scopes)
    ex = review_exclusions(plan)
    plan_blobs = {head: blob(d, head, plan)}

    def plan_blob(rev):
        if rev not in plan_blobs:
            plan_blobs[rev] = blob(d, rev, plan)
        return plan_blobs[rev]

    head_plan_blob = plan_blobs[head]
    plan_rows, valid_plan = [], None
    for source in sources:
        result = source.get('plan_result')
        if result is None:
            continue
        approved = result['head']
        same = plan_blob(approved) == head_plan_blob
        if 'review_policy' in result:
            plan_policy = result['review_policy']
        elif 'origin_runtime' in result:
            plan_policy = (
                None
                if result.get('origin_switched') or not result.get('origin_runtime')
                or result['origin_runtime'] != source.get('runtime')
                else source.get('review_policy')
            )
        else:
            plan_policy = source.get('review_policy')
        status = same and (result['outcome'] == 'accepted_by_human' or _review_policy_ok(
            d, source, approved, head, policy, result.get('report'),
            source_policy=plan_policy, review_stage='plan_review'))
        label = 'plan:accepted' if result['outcome'] == 'accepted_by_human' else 'plan:clean'
        plan_rows.append(_entry(source, label, 'adoptable' if status else 'stale',
                                'same_plan' if status else 'plan_or_policy_changed', head=approved,
                                attribution=result.get('attribution'), reearn=None if status else 'plan:review'))
        if status and (valid_plan is None or (label == 'plan:clean' and valid_plan['boundary'] == 'plan:accepted')):
            if not cap or cap[0] not in ('plan:accepted','plan:clean') or cap[0] == label:
                valid_plan = plan_rows[-1]
    partition_rows, choices = [], []
    for source in partition_sources:
        part = source['partition']
        valid = (_matching_partition(d, plan, current, source)
                 and ancestor(partition_origin(d, part), head))
        if valid:
            d.modules(plan, part, text=approved_text(d, head, plan))
            choices.append(source)
        partition_rows.append(_entry(source, 'partition', 'adoptable' if valid else 'rejected',
                                     'matching_unit_headings_and_order' if valid else 'partition_inputs_changed',
                                     head=partition_origin(d, part), scopes=names(part)))
    open_questions = list(dict.fromkeys(
        q for src in sources
        for q in ((src.get('human_decision_blocker') or {}).get('questions') or [])
        if isinstance(q, str) and q.strip()
    ))
    hd_auth = (['human_decision_required', *(f'human_decision_required: {q}' for q in open_questions)]
               if open_questions else [])
    empty = dict(available=False, next_stage='plan:review', plan_result=valid_plan, partition=None,
                 entries=plan_rows + partition_rows, adopted=[], completed={}, skipped={}, active=None, final_clean=False,
                 open_questions=open_questions, authorization_reasons=[])
    plan_revised = (
        not valid_plan
        and not (cap and (cap[0].startswith('plan') or cap[0] == 'size_modules'))
        and bool(choices)
        and (bool(plan_rows) or any('historical_base' in s['partition'] for s in choices))
        and all(plan_blob(r['head']) != head_plan_blob for r in plan_rows)
        and all(plan_blob(s['partition']['reviewed_sha']) != head_plan_blob for s in choices)
    )
    if not valid_plan and not plan_revised:
        return empty
    sizing_available = bool(valid_plan) and not any(
        ancestor(partition_origin(d, s['partition']), head)
        and not equal_tree(d, partition_origin(d, s['partition']), head, review_exclusions(plan))
        for s in partition_sources
    )
    base_auth = (['human_plan_acceptance'] if valid_plan and valid_plan['boundary'] == 'plan:accepted'
                 else ['plan_revision_changed'] if plan_revised else []) + hd_auth
    empty.update(available=sizing_available, next_stage='partition', adopted=[valid_plan] if valid_plan else [],
                 authorization_reasons=sorted(set(base_auth)))
    if valid_plan and not sizing_available:
        empty['entries'] = [*empty['entries'], dict(boundary='size_modules', status='rejected',
                                                  reason_code='unattributed_committed_work',
                                                  source_run=valid_plan['source_run'],
                                                  runtime_version=valid_plan['runtime_version'])]
    if cap and cap[0].startswith('plan'):
        return empty
    if not choices or cap and cap[0] == 'size_modules':
        if valid_plan:
            for src in sources:
                sizing = src.get('sizing')
                if not sizing:
                    continue
                if (ancestor(sizing['base'], head)
                        and blob(d, sizing['base'], plan) == blob(d, head, plan)
                        and equal_tree(d, sizing['base'], head, review_exclusions(plan))):
                    d.modules(plan, sizing['proposal'], text=approved_text(d, head, plan))
                    row = _entry(src, 'size_modules', 'adoptable', 'validated_sizing_proposal', head=sizing['base'])
                    empty['entries'].append(row)
                    if not cap or cap[0] in ('size_modules','partition'):
                        return dict(empty, available=True, sizing=sizing, adopted=[valid_plan, row], next_stage='partition')
        return dict(empty, available=cap is None and sizing_available)
    results = []
    for choice in choices:
        part = choice['partition']
        if cap and cap[1] and cap[0] != 'final' and cap[0] not in names(part):
            continue
        peers = [s for s in choices if names(s['partition']) == names(part)]
        adopted = ([valid_plan] if valid_plan else []) + [
            next(r for r in partition_rows if r['source_run'] == choice['id'])
        ]
        entries = plan_rows + partition_rows
        auth = list(empty['authorization_reasons'])
        completed, skipped, verified_completed, recheck, shared_plan_diffs = {}, {}, {}, [], []
        groups = [dict(g) for g in part['modules']]
        part_input = plan_parts(d, approved_text(d, part['reviewed_sha'], plan))
        for scope, group in zip(names(part), groups, strict=True):
            if _changes_to_unit(current, part_input, scope):
                group['acceptance'] = 'Use the acceptance criteria in the currently approved unit text and shared plan requirements.'
        active, final_clean = None, False
        resume_base = partition_origin(d, part)
        next_stage = ''
        for scope in names(part):
            if cap and cap[0] == 'partition':
                next_stage = f'{scope}:implement'
                break
            scope_cap = cap[1:] if cap and cap[0] == scope else None
            eligible_clean = next(_clean_candidates(d, plan, head, scope, resume_base, current,
                                                    peers, policy, scope_cap), None)
            if eligible_clean:
                src, cr, shared_changed, review_plan, overlapping = eligible_clean
                completed[scope] = cr['commit']
                resume_base = cr['commit']
                verified_completed[scope] = cr
                if shared_changed:
                    auth.append('completed_plan_requirements_changed')
                    shared_plan_diffs.append({
                        'scope': scope,
                        'reviewed': cr['reviewed'],
                        'diff': _shared_plan_diff(review_plan, current, plan=plan,
                                                  old_rev=cr['reviewed'], new_rev=head),
                    })
                if overlapping or not equal_tree(d, cr['reviewed'], head, journal_paths(plan)):
                    patch = patch_summary(d, cr['base'], cr['reviewed'], review_exclusions(plan))
                    recheck.append({'scope': scope, 'base': cr['base'], 'paths': patch['paths']})
                    entries.append(_entry(src, f'{scope}:verify', 'stale', 'verification_input_changed',
                                          head=cr['reviewed'], reearn=f'{scope}:verify'))
                adopted.append(_entry(
                    src, f'{scope}:clean', 'adoptable',
                    'shared_plan_changed' if shared_changed else 'unchanged_reviewed_scope',
                    head=cr['reviewed'],
                ))
                if scope_cap:
                    entries.append(_entry(src, f"{scope}:review#{cr['round']}", 'adoptable',
                                          'matching_clean_review', head=cr['reviewed']))
                    break
                continue
            skip = next(_skip_candidates(d, plan, head, scope, resume_base, peers), None)
            if skip and not scope_cap:
                src, state = skip
                skip_plan = plan_parts(d, approved_text(d, state['from_head'], plan))
                if _changes_to_unit(current, skip_plan, scope):
                    auth.append('skip_plan_requirements_changed')
                skipped[scope] = state
                resume_base = state['jump_commit']
                auth.append('skipped_module')
                adopted.append(_entry(src, f'{scope}:skipped', 'adoptable', 'human_authorized_skip',
                                      attribution=state['authorization'], head=resume_base))
                continue
            unit_changed = _changes_to_unit(current, part_input, scope)
            proofs = [] if unit_changed else [
                (s, p) for s in peers if (p := _source_verification(d, s, scope))
                and not _changes_to_unit(current, plan_parts(d, approved_text(d, p['implemented'], plan)), scope)
                and ancestor(resume_base, p['base']) and ancestor(p['implemented'], head)
                and equal_tree(d, resume_base, p['base'], ex)
                and (not p['verified'] or ancestor(p['verified'], head))
            ]
            if proofs:
                proofs.sort(key=lambda item: bool(item[1]['verified']), reverse=True)
                active = _select_active_candidate(
                    proofs,
                    lambda cand, rows: _active_plan(d, plan, head, scope, cand, peers, policy, scope_cap, rows),
                    entries, adopted, f'{scope}:verify', 'uncertain_module_scope',
                )
                if active is None:
                    next_stage = f'{scope}:verify'
                    break
                if active['imports']:
                    auth.append('imported_commits')
                if (active.get('simplify') or {}).get('status') == 'skipped_by_human':
                    auth.append('human_simplify_waiver')
                if active.get('incomplete_review') or active['findings'] and active['first_stage'] != 'fix':
                    auth.append('incomplete_review')
                next_stage = f"{scope}:{active['first_stage']}"
            elif (partials := [(s, p) for s in peers if (p := s.get('partial_implementation'))
                               and p.get('scope') == scope
                               and ancestor(resume_base, p['base']) and ancestor(p['head'], head)
                               and equal_tree(d, resume_base, p['base'], ex)]):
                active = _select_active_candidate(
                    partials,
                    lambda cand, rows: _partial_active_plan(d, plan, head, scope, cand, rows,
                                                            selected=peers, exclusions=ex),
                    entries, adopted, f'{scope}:implement', 'unattributed_committed_work',
                )
                next_stage = f'{scope}:implement'
                if active is None:
                    break
                if active['imports']:
                    auth.append('imported_commits')
                if active.get('incomplete_review') or active['findings']:
                    auth.append('incomplete_review')
            else:
                next_stage = f'{scope}:implement'
            break
        resolved_count = len(completed) + len(skipped)
        if not next_stage:
            next_stage = f'{names(part)[resolved_count]}:implement' if resolved_count < len(groups) else 'final:review'
        if resolved_count == len(groups):
            if len(groups) == 1 and not skipped:
                final_clean = True
            else:
                reviews = [(s, r) for s in peers for r in (s.get('reviews') or []) if r.get('scope') == 'final-plan']
                ex = review_exclusions(plan)
                patch = patch_summary(d, partition_origin(d, part), head, ex)
                active = dict(scope='final-plan', base=patch['base'], patch=patch, imports=[],
                              findings=_inherited_findings(peers, 'final-plan', patch['base']),
                              used_rounds=max((s.get('review_round_floor', {}).get('final-plan', 0) for s in peers), default=0),
                              first_stage='review', fix_report=None, verification=None)
                imports = d.git('log', '--reverse', '--format=%H', f'{resume_base}..{head}', *pathspec(ex)).splitlines()
                active['imports'] = imports
                if imports:
                    auth.append('imported_commits')
                for src, r in reviews:
                    exact = _review_match(d, r, patch, src, head, policy, ex)
                    number = r.get('logical_round', r['round'])
                    if cap and cap[0] == 'final' and not _stage_allowed(f'review#{number}', cap[1:]):
                        continue
                    entries.append(_entry(src, f'final:review#{number}', 'adoptable' if exact else 'stale',
                                          'matching_review' if exact else 'review_input_changed',
                                          findings=(r.get('report') or {}).get('findings', []), head=r.get('reviewed')))
                    if r['outcome'] != 'incomplete':
                        active['used_rounds'] = max(active['used_rounds'], number)
                    if (exact and r['outcome'] == 'clean' and r.get('verification')
                            and (not cap or cap[0] != 'final' or _stage_allowed('clean', cap[1:]))):
                        final_clean = True
                        adopted.append(_entry(src, 'final:clean', 'adoptable', 'matching_review', head=r['reviewed']))
                        active['final_review'] = r
                    elif exact and r['outcome'] == 'findings':
                        active['fix_report'] = r['report']
                        next_stage = 'final:fix'
                    elif r['outcome'] in ('findings','incomplete'):
                        new_findings = (r.get('report') or {}).get('findings', [])
                        active['findings'] = list(dict.fromkeys([*active['findings'], *new_findings]))
                        auth.append('incomplete_review')
                if active['findings'] and not final_clean and active.get('fix_report') is None:
                    auth.append('incomplete_review')
            if final_clean:
                next_stage = 'done'
        # A normal implementation start must not hide code already landed above the intended boundary.
        unexpected = (active is None and next_stage.endswith(':implement') and not equal_tree(
            d, resume_base, head, review_exclusions(plan)))
        if unexpected:
            entries.append(_entry(choice, next_stage, 'rejected', 'unattributed_committed_work'))
        remaining = not active or final_clean or active['used_rounds'] < d.review_limits()[
            'final_review' if active['scope'] == 'final-plan' else 'code_review'] or lr.has_seeded_fix(active)
        if not remaining:
            entries.append(_entry(choice, next_stage, 'rejected', 'review_budget_exhausted'))
        available = not unexpected and remaining and not any(
            r['status'] == 'rejected' and r['boundary'] == next_stage for r in entries)
        if cap and cap[1] and cap[0] in names(part):
            target_idx = names(part).index(cap[0])
            available = bool(available and (target_idx < resolved_count or active and active['scope'] == cap[0]
                                            or cap[1]=='implement' and next_stage==f'{cap[0]}:implement'))
        if cap and cap[0] == 'final':
            available = bool(available and resolved_count == len(groups))
        if cap and cap[2] is not None:
            exact_name = f'{cap[0]}:{cap[1]}#{cap[2]}'
            available = bool(available and any(r['boundary'] == exact_name for r in entries))
        defer_scope = active['scope'] if isinstance(active, dict) and active.get('first_stage') == 'implement' else None
        resolved_recheck = [{**item, 'deferred_for': defer_scope} for item in recheck] if defer_scope else recheck
        results.append(dict(empty, available=bool(available), entries=entries, adopted=adopted,
                            partition={**part, 'modules': groups, 'source_run': choice['id']},
                            completed=completed, completed_reviews=verified_completed, recheck=resolved_recheck,
                            skipped=skipped, active=active,
                            next_stage=next_stage, final_clean=final_clean,
                            authorization_reasons=sorted(set(auth)),
                            **({'shared_plan_diffs': shared_plan_diffs} if shared_plan_diffs else {})))
    if not results:
        return dict(empty, available=False)
    return max(results, key=lambda r: (r['available'], len(r['completed'])+len(r['skipped']), bool(r['active']),
                                       bool(r['final_clean']), len(r['adopted'])))
