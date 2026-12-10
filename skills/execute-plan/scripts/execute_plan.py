"""Deterministic Git gates for the local execute-plan Archon workflow (Python 3.11+)."""
import hashlib
import json
import os
from fnmatch import fnmatchcase
from pathlib import Path
import re
import subprocess
import sys
import tomllib


CONFIG = '.execute-plan/config.toml'
CE_CONFIG = '.compound-engineering/config.yaml'
HOME = Path(__file__).resolve().parents[1]  # the skill directory: scripts/, assets/, templates/
TEMPLATES = HOME / 'templates'
WORKFLOWS = HOME / 'assets'  # Archon reads <source>/.archon/workflows/
# Default stage instructions name no skill; a template or [stages] in CONFIG replaces them.
STAGES = {
    'plan_review': "Check the plan yourself for gaps, contradictions, steps that cannot be verified, missing tests or "
                   "acceptance checks, and conflicts with the repository's current code.",
    'implement': 'Implement the module yourself, following the conventions of the surrounding code.',
    'code_review': 'Review the patch yourself for bugs, regressions, missing or weak tests and deviations from the plan.',
    'fix': 'Fix the findings yourself.',
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def git(*args):
    return subprocess.check_output(['git', *args], text=True).rstrip('\n')


def head():
    return git('rev-parse', 'HEAD')


def git_paths(*args):
    # -z paths are raw filesystem bytes, not newline-normalized text.
    raw = subprocess.check_output(['git', *args])
    return {os.fsdecode(name) for name in raw.split(b'\0') if name}


def dirty():
    # Include both sides of renames across protected boundaries.
    return (git_paths('diff', '--no-renames', '--name-only', '-z') |
            git_paths('diff', '--cached', '--no-renames', '--name-only', '-z') |
            git_paths('ls-files', '--others', '--exclude-standard', '-z'))


def working_changes():
    return (git_paths('diff', '--no-renames', '--name-only', '-z', 'HEAD') |
            git_paths('ls-files', '--others', '--exclude-standard', '-z'))


def version():
    # The skill's own version, from metadata.version in its SKILL.md front matter.
    match = re.search(r'^\s+version:\s*["\']?([^"\'\s]+)', (HOME / 'SKILL.md').read_text(), re.M)
    return match[1] if match else 'unknown'


def used(receipt):
    # Self-reported by the assistant: the skills or plugins it loaded for a step, with their versions.
    names = receipt.get('skills', [])
    require(isinstance(names, list) and all(isinstance(x, str) for x in names), 'skills must be a list of strings')
    return [' '.join(x.split()) for x in names if x.strip()]


def versions(kind, scope, report):
    lines = [f'Versions: execute-plan {version()}', 'Review skills: ' + ('; '.join(used(report)) or 'none reported')]
    if kind == 'code' and file_for('implemented').exists() and load('implemented')[0] == scope:
        lines.append('Implementation skills: ' + ('; '.join(load('implemented')[1]) or 'none reported'))
    return '\n'.join(lines) + '\n\n'


def config():
    path = Path(CONFIG)
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text())
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f'invalid {CONFIG}: {exc}') from exc


def templates():
    return sorted(p.stem for p in TEMPLATES.glob('*.toml'))


def stage(name):
    # The workflow owns each step's rules; this text only says how the assistant should do the step.
    require(name in STAGES, f'unknown stage {name}')
    cfg = config()
    layers = []
    template = cfg.get('template')
    if template is not None:
        require(isinstance(template, str) and template in templates(), f'unknown template in {CONFIG}: {template}')
        layers.append(tomllib.loads((TEMPLATES / f'{template}.toml').read_text()).get('stages', {}))
    layers.append(cfg.get('stages', {}))
    texts = dict(STAGES)
    for layer in layers:
        require(isinstance(layer, dict) and all(k in STAGES and isinstance(v, str) and v.strip() for k, v in layer.items()),
                f'stages must map {", ".join(STAGES)} to non-empty text; check {CONFIG}')
        texts.update(layer)
    return ' '.join(texts[name].split())


def repo_dir(value, source):
    require(isinstance(value, str) and value.strip(), f'invalid {source}: {value!r}')
    path, here = Path(value), Path.cwd().resolve()
    real = (here / path).resolve()
    require(not path.is_absolute() and here in real.parents and real.relative_to(here).parts[0] != '.git',
            f'invalid {source}: {value}')
    return path


def plan_dir():
    # An explicit plan_dir wins. Otherwise follow Compound Engineering's docs_root when that config exists.
    value = config().get('plan_dir')
    if value is not None:
        return repo_dir(value, f'plan_dir in {CONFIG}')
    root = 'docs'
    ce = Path(CE_CONFIG)
    if ce.is_file():
        for line in ce.read_text().splitlines():
            match = re.fullmatch(r'docs_root:\s*(.*?)\s*(?:\s#.*)?', line)
            if match and match[1].strip('\'"'):
                root = match[1].strip('\'"')
    return repo_dir(root, f'docs_root in {CE_CONFIG}') / 'plans'


def plan_path(name):
    path = Path(name)
    plans = plan_dir()
    require(path.parent == plans and re.fullmatch(r'[A-Za-z0-9][\w.-]*-plan\.md', path.name), f'expected {plans}/<name>-plan.md')
    require(path.absolute() == path.resolve() and path.is_file(), 'plan missing or symlinked')
    return path


def branch(plan, rev):
    return 'execute-plan/' + hashlib.sha256(f'{rev}:{plan}'.encode()).hexdigest()[:16]


def require_branch():
    expected = branch(load('plan'), os.environ['INPUTS_REV'])
    require(git('branch', '--show-current') == expected, 'left isolated implementation branch')


def checks():
    rules = config().get('verify', [])
    strings = lambda v: isinstance(v, list) and all(isinstance(x, str) and x for x in v)
    require(isinstance(rules, list) and all(
        isinstance(r, dict) and set(r) <= {'paths', 'except', 'run'} and strings(r.get('paths')) and r['paths']
        and strings(r.get('run')) and r['run'] and strings(r.get('except', [])) for r in rules),
        f'each [[verify]] in {CONFIG} needs paths and run as non-empty lists of strings (except is optional)')
    return rules


def archon_json(env, *args):
    result = subprocess.run(['archon', 'project', *args, '--json'], capture_output=True, text=True, env=env)
    if result.returncode:
        try:
            error = json.loads(result.stdout).get('error')
        except json.JSONDecodeError:
            error = None
        raise ValueError(error or result.stderr.strip() or f'Archon project {args[0]} failed ({result.returncode})')
    return json.loads(result.stdout)


def git_path(cwd, flag):
    result = subprocess.run(['git', '-C', str(cwd), 'rev-parse', '--path-format=absolute', flag],
                            capture_output=True, text=True)
    if result.returncode == 0:
        return Path(result.stdout.rstrip('\n')).resolve()


def main_checkout(common):
    # The first worktree record may name a bare or separate metadata directory. Only a
    # working tree using the common directory as its *own* git dir can be the primary.
    listed = git('worktree', 'list', '--porcelain', '-z').split('\0', 1)[0].removeprefix('worktree ')
    for candidate in (Path.cwd(), listed):
        root = git_path(candidate, '--show-toplevel')
        if root and git_path(root, '--absolute-git-dir') == common:
            return root
    return None


def project_identity(args, env):
    try:
        result = subprocess.run(['bun', '--no-env-file', '--config=' + os.devnull, 'project_identity.mjs'],
                                cwd=HOME / 'scripts', env=env, input=json.dumps(args), capture_output=True, text=True)
    except FileNotFoundError as exc:
        raise ValueError('execute-plan approval needs Bun 1.3+ on PATH; run execute-plan-setup') from exc
    require(result.returncode == 0, result.stderr.strip() or 'cannot verify Archon remote ownership')
    if result.stderr:
        sys.stderr.write(result.stderr)
    return json.loads(result.stdout)


def shares_git_dir(project, common):
    cwd = Path(project['default_cwd'])
    return cwd.is_absolute() and cwd.is_dir() and git_path(cwd, '--git-common-dir') == common


def is_checkout_root(project):
    cwd = Path(project['default_cwd'])
    return git_path(cwd, '--show-toplevel') == cwd.resolve()


def archon_project(common, primary, workspace, rev, env):
    repos = [p for p in archon_json(env, 'list')['projects'] if p['kind'] == 'repo']
    matches, stale = [], []
    for repo in repos:
        if shares_git_dir(repo, common):
            (matches if is_checkout_root(repo) else stale).append(repo)
    require(len(matches) <= 1, f'multiple Archon projects reference the same Git repository: {common}')
    project = matches[0] if matches else None
    # Git can find our metadata from a retired nested checkout. Never reuse that row.
    # With a valid match, its saved URL can still prove or exclude a conflict below.
    for row in stale:
        require(project and row.get('repository_url'), f'registered path is not a Git checkout root: {row["default_cwd"]}')
    require(project or primary, 'cannot identify a main checkout for first registration; approve from the main checkout '
            'or explicitly register a stable checkout with archon project add')
    # Archon's config view omits worktree.remote. Resolve it before any project add or worktree add.
    expected = project_identity({'cwd': str(Path.cwd()), 'primary': str(primary) if primary else None,
                                 'workspace': str(workspace), 'rev': rev,
                                 'matchId': project['id'] if project else None, 'repos': repos}, env)
    if not project:
        project = archon_json(env, 'add', str(primary))['project']
        require(project['kind'] == 'repo' and shares_git_dir(project, common) and is_checkout_root(project),
                f'Archon project is not registered to this Git repository: {primary}')
    require(project.get('id'), 'Archon returned no project ID')
    return project['id'], expected


def approve(name, approved_rev):
    # -C and --cwd do not override a caller-supplied index, worktree or object database.
    routing = {'GIT_DIR', 'GIT_COMMON_DIR', 'GIT_WORK_TREE', 'GIT_INDEX_FILE', 'GIT_OBJECT_DIRECTORY',
               'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE'} & os.environ.keys()
    require(not routing, 'approve from a normal checkout without Git repository overrides: ' + ', '.join(sorted(routing)))
    require(not git('branch', '--show-current').startswith('execute-plan/'), 'never re-dispatch an implementation checkout')
    plan = plan_path(name)
    for step in STAGES:
        stage(step)
    checks()
    extra_protected()
    require(not git('diff', 'HEAD', '--', str(plan)), 'commit the reviewed plan first')
    git('cat-file', '-e', f'HEAD:{plan}')
    rev = head()
    require(rev == approved_rev, 'HEAD changed since approval; review the current revision')
    # The run reads its configuration from the approved commit, so it must match what was just validated.
    require(not git('status', '--porcelain=v1', '--untracked-files=all', '--', '.execute-plan'),
            'uncommitted .execute-plan configuration; commit or set aside changes before approval')
    env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}
    subprocess.run(['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(WORKFLOWS)], check=True, env=env)
    # A named, single-use branch is also the atomic duplicate-dispatch guard.
    ref = branch(plan, rev)
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    primary = main_checkout(common)
    anchor = primary or common
    workspace = anchor.parent / (anchor.name + '-execute-plan-runs') / ref.split('/')[1]
    project, expected = archon_project(common, primary, workspace, rev, env)
    workspace.parent.mkdir(parents=True, exist_ok=True)
    git('worktree', 'add', '-b', ref, str(workspace), rev)
    print(f'Isolated checkout: {workspace}\nBranch: {ref}', flush=True)
    require(git('-C', str(workspace), 'rev-parse', 'HEAD') == rev, 'worktree HEAD does not match the approved revision')
    require(project_identity({'executionCwd': str(workspace)}, env) == expected,
            'run worktree remote does not match the approved remote; workflow not started')
    subprocess.run(['archon', 'workflow', 'run', 'execute-plan', '--project', project, '--cwd', str(workspace),
                    '--no-worktree', '--workflow-source', str(WORKFLOWS),
                    '--input', f'plan={plan}', '--input', f'rev={rev}', '--input', f'home={HOME}'],
                   check=True, env=env)


def file_for(key):
    return Path(os.environ['ARTIFACTS_DIR']) / ('execute-plan-' + key + '.json')


def store(key, value):
    path = file_for(key)
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(value))
    tmp.replace(path)


def load(key):
    return json.loads(file_for(key).read_text())


def init():
    plan, rev = plan_path(os.environ['INPUTS_PLAN']), os.environ['INPUTS_REV']
    require(head() == rev and git('branch', '--show-current') == branch(plan, rev), 'not the approved checkout')
    require(not dirty(), 'dirty start')
    store('plan', str(plan))
    return str(plan)


def outside_fences(text):
    fence = None
    for line in text.splitlines():
        match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', line)
        if fence is not None:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = None
        elif match and (match[1][0] != '`' or '`' not in match[2]):
            fence = match[1]
        else:
            yield line


def modules(plan, proposal):
    text = plan.read_text()
    prose = '\n'.join(outside_fences(text))
    ids = re.findall(r'^#{2,6}\s+(?:\*\*)?(?:Unit\s+)?(U\d+)\b', prose, re.M | re.I)
    ids = [i.upper() for i in ids]
    require(len(ids) == len(set(ids)), 'duplicate unit heading')
    groups = proposal.get('modules')
    require(isinstance(groups, list) and 1 <= len(groups) <= 32, 'expected 1–32 modules')
    for group in groups:
        require(isinstance(group, dict) and all(isinstance(group.get(k), str) and group[k].strip() for k in ('reason', 'acceptance')), 'each module needs a reason and acceptance check')
        refs = group.get('refs')
        require(isinstance(refs, list) and refs and all(isinstance(r, str) and r.strip() for r in refs), 'missing module references')
    refs = [r for group in groups for r in group['refs']]
    if ids:
        require(sorted(refs) == sorted(ids), 'cover every plan unit exactly once')
    else:
        names = [','.join(group['refs']) for group in groups]
        require(all(name.strip() and '\n' not in name and name not in ('plan', 'final-plan') for name in names)
                and len(set(names)) == len(names), 'each module needs a distinct deliverable')
        require('whole-plan' not in refs or refs == ['whole-plan'], 'whole-plan must run alone')
    overrides = re.findall(r'<!--\s*plan-modules:\s*(.*?)\s*-->', prose)
    if overrides:
        require(len(overrides) == 1 and overrides[0].split() == [','.join(g['refs']) for g in groups], 'partition differs from explicit plan-modules')
    return groups


def prepare(proposal, rev):
    require_branch()
    require(rev == head() and not dirty(), 'reviewed checkout changed during sizing')
    groups = modules(Path(load('plan')), proposal)
    store('partition', {'reviewed_sha': rev, 'modules': groups})
    store('completed', {})
    return groups


def select():
    require_branch()
    require(not dirty(), 'dirty module start')
    partition = load('partition')
    completed = load('completed')
    groups = partition['modules']
    i = len(completed)
    require(i < len(groups), 'no unfinished module')
    previous = ','.join(groups[i - 1]['refs']) if i else None
    base = completed[previous] if i else partition['reviewed_sha']
    group = groups[i]
    ctx = {'scope': ','.join(group['refs']), 'reason': group['reason'], 'acceptance': group['acceptance'],
           'base': base, 'plan': load('plan'), 'review_plan': load('plan') if len(groups) == 1 else None}
    if file_for('scope').exists():
        saved = load('scope')
        if saved == ctx:
            git('merge-base', '--is-ancestor', base, 'HEAD')
            return saved
        require(previous is not None and saved['scope'] == previous, 'saved scope disagrees with active module')
    require(head() == base, 'cannot initialize module beyond its reviewed base')
    store('scope', ctx)
    return ctx


def advance(scope):
    require_branch()
    modules = load('partition')['modules']
    completed = load('completed')
    if scope not in completed:
        index = len(completed)
        require(index < len(modules) and scope == ','.join(modules[index]['refs']), 'unexpected module')
        ctx = load('scope')
        require(ctx['scope'] == scope and not dirty(), 'not the active clean module')
        receipt = head()
        require(file_for('clean').exists() and load('clean') == [scope, ctx['base'], receipt],
                'missing zero-finding review receipt for this module and base')
        completed[scope] = receipt
        store('completed', completed)
    # A replay returns that module's original result even if later modules advanced.
    return 'done' if scope == ','.join(modules[-1]['refs']) else 'again'


def final_scope():
    require_branch()
    partition = load('partition')
    completed = load('completed')
    scopes = [','.join(group['refs']) for group in partition['modules']]
    require(list(completed) == scopes and head() == completed[scopes[-1]] and not dirty(),
            'modules not complete at their clean review commits')
    if len(partition['modules']) == 1:
        return 'skip'
    store('scope', {'scope': 'final-plan', 'base': partition['reviewed_sha'], 'plan': load('plan'), 'review_plan': load('plan')})
    return 'required'


def code_journal():
    return plan_dir() / (Path(load('plan')).name[:-len('-plan.md')] + '-code-review.md')


def review_pathspec():
    return ['--', '.', f':(exclude){code_journal()}']


def begin(kind):
    require_branch()
    require(kind in ('plan', 'code') and not dirty(), 'invalid or dirty review start')
    reviewed = head()
    if kind == 'code':
        base = load('scope')['base']
        git('merge-base', '--is-ancestor', base, reviewed)
        # Preserve binary/non-UTF8 diffs and exclude the workflow's own review journal.
        with (file_for('scope').parent / 'execute-plan-review.diff').open('wb') as patch:
            subprocess.run(['git', 'diff', '--no-ext-diff', '--no-textconv', '--binary', base, reviewed,
                            *review_pathspec()], check=True, stdout=patch)
    return reviewed


def extra_protected():
    globs = config().get('protected', [])
    require(isinstance(globs, list) and all(isinstance(g, str) and g for g in globs),
            f'protected in {CONFIG} must be a list of path patterns')
    return globs


def protected(p):
    # Paths a run may never change: its own plan, logs and settings, plus anything the repository adds.
    return (p.startswith((str(plan_dir()) + '/', '.githooks/', '.execute-plan/')) or p in ('AGENTS.md', CE_CONFIG)
            or any(fnmatchcase(p, g) for g in extra_protected()))


def verify(paths, candidate='HEAD'):
    # Fail a module if a real check fails. Commands come only from the committed configuration,
    # never from a review. Stdout is the Archon node result (clean/again); test chatter belongs on stderr.
    def check(*args):
        subprocess.run(args, check=True, stdout=sys.stderr)

    check('git', 'diff', '--check', load('scope')['base'], candidate, *review_pathspec())
    for rule in checks():
        # Shell-style patterns against the whole repository-relative path; * also crosses directories.
        if any(any(fnmatchcase(p, g) for g in rule['paths']) and not any(fnmatchcase(p, g) for g in rule.get('except', []))
               for p in paths):
            check(*rule['run'])


def cumulative():
    return git_paths('diff', '--no-renames', '--name-only', '-z', load('scope')['base'], 'HEAD')


def implemented(receipt):
    require_branch()
    rev = head()
    require(receipt.get('status') == 'complete' and receipt.get('not_published') is True and receipt.get('verification'), 'implementation blocked, published or missing verification')
    require(not dirty(), 'the implementer must commit its work and return a clean tree')
    git('merge-base', '--is-ancestor', load('scope')['base'], 'HEAD')
    paths = cumulative()
    require(paths and not any(map(protected, paths)), 'empty implementation or modified workflow/plan artifacts')
    verify(paths)
    require_branch()
    require(head() == rev and not dirty(), 'verification changed the implementation')
    store('verified', [load('scope')['scope'], rev])
    store('implemented', [load('scope')['scope'], used(receipt)])
    return 'verified'


def validate_report(report):
    require(report.get('coverage_complete') is True and report.get('blockers') == [], 'review incomplete or blocked; inspect Archon output')
    items, summary = report.get('findings'), report.get('summary')
    require(isinstance(items, list) and all(isinstance(x, str) and x.strip() for x in items) and isinstance(summary, str) and summary.strip(), 'invalid review receipt')
    return items, summary


def review_action(reviewed, report):
    require_branch()
    require(head() == reviewed and not dirty(), 'code review must be read-only; inspect the checkout')
    findings, _ = validate_report(report)
    return 'fix' if findings else finish('code', reviewed, report)


def git_failure(exc):
    return ValueError(f'{exc}; stopped in {Path.cwd()} on {git("branch", "--show-current")}; '
                      f'inspect git status before continuing:\n{git("status", "--short")}')


def commit_review(path, entry, message, reviewed):
    with path.open('ab') as f:
        f.write(entry)
    git('--literal-pathspecs', 'add', '--', str(path))
    expected = git('write-tree')
    git('commit', '-q', '-s', '-m', message)
    require(git('rev-parse', 'HEAD^') == reviewed and git('rev-parse', 'HEAD^{tree}') == expected and not dirty(),
            'commit hook changed reviewed contents; review again')


def finish(kind, reviewed, report, evidence=None):
    require_branch()
    require(kind in ('plan', 'code') and reviewed == head(), 'stale review or unauthorized commit')
    items, summary = validate_report(report)
    plan = Path(load('plan'))
    scope = 'plan' if kind == 'plan' else load('scope')['scope']
    path = plan.with_name(plan.stem + '-review.md') if kind == 'plan' else code_journal()
    require(path.resolve() == path.absolute(), 'symlinked review path')
    changes = dirty()
    require(changes <= {str(plan)} if kind == 'plan' else not any(map(protected, changes)), 'unexpected change to protected or unrelated files')
    require(bool(changes) == bool(items), 'findings and actual fixes disagree; stop for inspection')
    if kind == 'plan':
        plan_path(str(plan))
    if items:
        require(working_changes() == changes, 'working-tree changes disagree with staged paths; no fix recorded')
    try:
        if items:
            git('--literal-pathspecs', 'add', '-A', '--', *sorted(changes))
        candidate = git('write-tree')
    except subprocess.CalledProcessError as exc:
        raise git_failure(exc) from exc
    if kind == 'code':
        if not items:
            require(git_paths('diff', '--name-only', '-z', load('scope')['base'], reviewed, *review_pathspec()),
                    'empty implementation: no net code changes remain; confirm the plan before completing')
        # Only a clean review of the exact verified commit in the same scope reuses checks.
        if items or not file_for('verified').exists() or load('verified') != [scope, reviewed]:
            verify(cumulative() | changes, candidate)
        require_branch()
        require(head() == reviewed and git('write-tree') == candidate and not git_paths('diff', '--name-only', '-z')
                and not git_paths('ls-files', '--others', '--exclude-standard', '-z'),
                'verification changed the candidate; inspect the checkout before committing')
    token = f'{scope} @ {reviewed}'
    history = path.read_text() if path.exists() else ''
    require('\n## ' + token + '\n' not in history, 'already recorded this review')
    entry = f'\n## {token}\n\n{summary}\n\n' + versions(kind, scope, report)
    if evidence:
        entry += f'Fix and verification: {evidence}\n\n'
    entry += '\n'.join('- ' + x for x in items) + '\n' if items else 'No findings.\n'
    message = f'{kind} review ({scope}): ' + ('apply findings' if items else 'no findings')
    try:
        commit_review(path, entry.encode(), message, reviewed)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise git_failure(exc) from exc
    if kind == 'code':
        store('verified', [scope, head()])
        if not items:
            store('clean', [scope, load('scope')['base'], head()])
    return 'again' if items else 'clean'


if __name__ == '__main__':
    commands = {'approve': approve, 'init': init, 'prepare': lambda rev: prepare(json.load(sys.stdin), rev), 'select': select,
                'advance': advance, 'final-scope': final_scope, 'begin': begin, 'stage': stage, 'templates': templates,
                'review-action': lambda sha: review_action(sha, json.load(sys.stdin)), 'implemented': lambda: implemented(json.load(sys.stdin)),
                'finish': lambda kind, sha, evidence=None: finish(kind, sha, json.load(sys.stdin), evidence)}
    try:
        value = commands[sys.argv[1]](*sys.argv[2:])
        if value is not None:
            print(value if isinstance(value, str) else json.dumps(value))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
