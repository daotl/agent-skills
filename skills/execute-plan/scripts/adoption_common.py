"""Shared read-only Git, path, and verification-proof helpers for adoption modules."""
import json
import subprocess

from acceptance_cli import REV_RE, require
import workflow_config as wc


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


def names(partition):
    return [','.join(m['refs']) for m in partition['modules']]


def journal_paths(plan):
    return {str(p) for p in wc.plan_journal_paths(plan)}


def plan_files(plan):
    return {str(plan), str(plan.with_name(plan.stem + '-review.md'))}


def review_exclusions(plan):
    # These files are independently approved/audited; only adoption may compare across them.
    return journal_paths(plan) | plan_files(plan)


def only_runtime_pin_changed(d, base, head):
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


def source_verification(d, source, scope):
    arts = source.get('artifacts') or {}
    current = source.get('scope') or {}
    if current.get('scope') == scope:
        base = current.get('base')
        final_ver = arts.get('verified')
        has_final = isinstance(final_ver, list) and len(final_ver) == 3 and final_ver[:2] == [scope, base]
        verified = final_ver if has_final else arts.get('impl-verified')
        verified_at = verified[2] if isinstance(verified, list) and len(verified) == 3 and verified[:2] == [scope, base] else None
        record = arts.get('verification')
        impl = arts.get('impl-verified')
        hint = (arts.get('impl-handoff') or {}).get('impl_head')
        if hint and impl == [scope, base, hint]:
            implemented_at = hint
        else:
            implemented_at = verified_at
        if verified_at and d.pm.saved_verification(record, scope, base, verified_at):
            return dict(scope=scope, base=base, implemented=implemented_at, verified=verified_at,
                        final_verified=has_final, verification=record, simplify=arts.get('simplify'),
                        handoff=arts.get('impl-handoff'), kind='driver-verification')
        delivery = source.get('implementation') or {}
        if delivery.get('scope') == scope and delivery.get('base') == base:
            return dict(scope=scope, base=base, implemented=delivery['head'], verified=None,
                        final_verified=False, verification=None, simplify=None, handoff=None,
                        kind='implementation-delivery')
    # Completed modules rotate the live verification/scope files. Use the matching committed review intent.
    for review in reversed(source.get('reviews') or []):
        if review.get('scope') == scope and review.get('outcome') == 'clean' and review.get('verification'):
            return dict(scope=scope, base=review['base'], implemented=review['reviewed'], verified=review['reviewed'],
                        final_verified=True, verification=review['verification'], simplify=review.get('simplify'),
                        handoff=None, kind='committed-review-verification')
    return None
