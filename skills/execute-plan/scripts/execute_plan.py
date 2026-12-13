"""Deterministic Git gates for the local execute-plan Archon workflow (Python 3.11+)."""
import hashlib
import json
import os
from contextlib import contextmanager
from fnmatch import fnmatchcase
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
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


def approve(name, approved_rev, *options):
    from acceptance_cli import approval
    request = approval(options)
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
    if request:
        check_startup_plan(plan, rev)
    # The run reads its configuration from the approved commit, so it must match what was just validated.
    require(not git('status', '--porcelain=v1', '--untracked-files=all', '--', '.execute-plan'),
            'uncommitted .execute-plan configuration; commit or set aside changes before approval')
    env = {**os.environ, 'ARCHON_TELEMETRY_DISABLED': '1'}
    # A named, single-use branch is also the atomic duplicate-dispatch guard.
    ref = branch(plan, rev)
    common = Path(git('rev-parse', '--path-format=absolute', '--git-common-dir')).resolve()
    primary = main_checkout(common)
    anchor = primary or common
    workspace = anchor.parent / (anchor.name + '-execute-plan-runs') / ref.split('/')[1]
    # Validate the same private snapshot that Archon and all resumed nodes will use.
    with tempfile.TemporaryDirectory(dir=common) as tmp:
        snapshot = Path(tmp) / 'runtime'
        snapshot.mkdir()
        shutil.copy2(HOME / 'SKILL.md', snapshot)
        for src, name in ((HOME / 'scripts', 'scripts'), (TEMPLATES, 'templates'), (WORKFLOWS, 'assets')):
            shutil.copytree(src, snapshot / name, ignore=shutil.ignore_patterns('__pycache__'))
        subprocess.run(['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(snapshot / 'assets')],
                       check=True, env=env)
        project, expected = archon_project(common, primary, workspace, rev, env)
        workspace.parent.mkdir(parents=True, exist_ok=True)
        git('worktree', 'add', '-b', ref, str(workspace), rev)
        runtime = Path(git('-C', str(workspace), 'rev-parse', '--absolute-git-dir')) / 'execute-plan-runtime'
        snapshot.rename(runtime)
    print(f'Isolated checkout: {workspace}\nBranch: {ref}\nPinned runtime: {runtime}', flush=True)
    require(git('-C', str(workspace), 'rev-parse', 'HEAD') == rev, 'worktree HEAD does not match the approved revision')
    require(project_identity({'executionCwd': str(workspace)}, env) == expected,
            'run worktree remote does not match the approved remote; workflow not started')
    extra = []
    if request:
        token = request_startup(plan, rev, request, runtime.parent)
        extra = ['--input', f'startup={token}']
    subprocess.run(['archon', 'workflow', 'run', 'execute-plan', '--project', project, '--cwd', str(workspace),
                    '--no-worktree', '--workflow-source', str(runtime / 'assets'),
                    '--input', f'plan={plan}', '--input', f'rev={rev}', '--input', f'home={runtime}', *extra],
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


def check_startup_plan(plan, rev):
    raw = subprocess.check_output(['git', 'cat-file', 'blob', f'{rev}:{plan}'])
    require(raw == plan.read_bytes() and git('ls-tree', rev, '--', str(plan)).startswith(plan_git_mode(plan) + ' '),
            'startup acceptance requires the exact committed plan bytes and mode')
    plan_units(raw.decode())


def request_startup(plan, rev, request, root=None):
    check_startup_plan(plan, rev)
    root = root or Path(git('rev-parse', '--absolute-git-dir'))
    data = json.dumps(dict(plan=str(plan), rev=rev, decision=request)).encode()
    with (root / 'execute-plan-startup.json').open('xb') as stream:
        stream.write(data)
    return hashlib.sha256(data).hexdigest()


def accept_startup(plan, rev, token):
    root = Path(git('rev-parse', '--absolute-git-dir'))
    data = (root / 'execute-plan-startup.json').read_bytes()
    request = json.loads(data)
    require(hashlib.sha256(data).hexdigest() == token and request['plan'] == str(plan) and request['rev'] == rev,
            'startup acceptance does not match the approved plan')
    # Only retries of this intake may consume the private authorization again.
    claim = root / 'execute-plan-startup-run.json'
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        pending = Path(tmp) / 'run.json'
        pending.write_bytes(file_for('run').read_bytes())
        try:
            os.link(pending, claim)
        except FileExistsError:
            require(claim.read_bytes() == pending.read_bytes(), 'startup acceptance belongs to a different run')
    store('startup', token)
    ctx = acceptance_context()
    accept_plan(ctx['token'], **request['decision'])


def init():
    plan, rev = plan_path(os.environ['INPUTS_PLAN']), os.environ['INPUTS_REV']
    require(head() == rev and git('branch', '--show-current') == branch(plan, rev), 'not the approved checkout')
    require(not dirty(), 'dirty start')
    store('plan', str(plan))
    from plan_acceptance import run_identity
    store('run', run_identity(sys.modules[__name__]))
    if os.environ.get('INPUTS_STARTUP'):
        accept_startup(plan, rev, os.environ['INPUTS_STARTUP'])
    return str(plan)


INLINE_TOKEN = re.compile(
    r'\\[\\<`]|`+|(?:\]\([ \t]*|^ {0,3}\[[^\]]+\]:[ \t]*)<[^<>\n]*>|<!--|'
    r'''<(pre|code|textarea|script|style)(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>''', re.I)


def code_span_end(lines, number, tick):
    """Match one whole backtick run, stopping at the next Markdown block."""
    closing = re.compile(r'(?<!`)' + tick[0] + r'(?!`)')
    for i in range(number, len(lines)):
        if i != number and (not lines[i].strip() or re.match(r'^ {0,3}(?:#{1,6} |```|~~~|>|<!--)', lines[i])):
            break
        end = closing.search(lines[i], tick.end() if i == number else 0)
        if end:
            return i, end.end()
    return number, tick.end()


def outside_fences(text, overrides=None):
    """Yield plan prose and collect explicit partition directives outside examples."""
    fence = raw_block = None
    list_indents = [0]
    comment = []
    lines = text.splitlines()
    inline_end = quote_end = -1
    for number, line in enumerate(lines):
        if number < inline_end or number < quote_end:
            continue
        offset = inline_offset if number == inline_end else 0
        if not (offset or raw_block or comment):
            expanded = line.expandtabs(4)
            indent = len(expanded) - len(expanded.lstrip(' '))
            if fence is not None:
                if not expanded.strip() or indent >= container:
                    if fence.fullmatch(expanded[container:]):
                        fence = None
                    continue
                fence = None  # Leaving a list also closes its fence.
            if not expanded.strip():
                continue
            while indent < list_indents[-1]:
                list_indents.pop()
            container = list_indents[-1]
            while marker := re.match(r' {0,3}(?:[-+*]|[0-9]{1,9}[.)]) {1,4}(?! )', expanded[container:]):
                container += marker.end()
                list_indents.append(container)
            content = expanded[container:]
            if empty := re.fullmatch(r' {0,3}(?:[-+*]|[0-9]{1,9}[.)]) *', content):
                list_indents.append(container + len(empty[0].rstrip()) + 1)
                continue
            if content.startswith('    '):
                continue
            if re.match(r'^ {0,3}>', content):
                # A callout can carry an explicit partition. Parse it separately
                # so quoted fences cannot consume later headings or decisions.
                if overrides is not None:
                    quoted = []
                    quote_end = number
                    while quote_end < len(lines):
                        part = re.match(r'^(?: {0,3}> ?)+(.*)$', lines[quote_end].expandtabs(4)[container:])
                        if not part:
                            break
                        quoted.append(part[1])
                        quote_end += 1
                    list(outside_fences('\n'.join(quoted), overrides))
                continue
            match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', content)
            if match and (match[1][0] != '`' or '`' not in match[2]):
                fence = re.compile(r' {0,3}' + match[1] + match[1][0] + r'* *')
                continue

        # Consume tokens left to right. A closer cannot open a second span, and
        # a comment or HTML tag inside an example never changes parser state.
        visible = [] if not offset and not raw_block and not comment else [' ' * 4]
        while offset < len(line):
            if raw_block:
                end = raw_block.search(line, offset)
                if not end:
                    break
                raw_block = None
                offset = end.end()
                continue
            if comment:
                body, end, _ = line[offset:].partition('-->')
                comment.append(body)
                if not end:
                    break
                directive = re.fullmatch(r'\s*plan-modules:\s*(.*?)\s*', '\n'.join(comment), re.S)
                if overrides is not None and directive:
                    overrides.append(directive[1])
                comment.clear()
                offset += len(body) + len(end)
                continue
            token = INLINE_TOKEN.search(line, offset)
            if not token:
                visible.append(line[offset:])
                break
            visible.append(line[offset:token.start()])
            offset = token.end()
            if token[0] == '<!--':
                comment.append('')
            elif token[1] and not token[0].endswith('/>'):
                close = re.compile(r'</' + token[1] + r'\s*>', re.I)
                end_tag = close.search(line, offset)
                if end_tag:
                    offset = end_tag.end()
                    visible.append(line[token.start():offset])
                else:
                    # Raw HTML blocks may contain Markdown. Inline <code> is also
                    # a CLI placeholder: never pair it with a later fenced sample.
                    block = not line[:token.start()].strip() and token[1].lower() != 'code'
                    for i in range(number + 1, len(lines)):
                        following = lines[i]
                        if not block and (not following.strip() or re.match(r'^\s*(?:#{1,6} |```|~~~|>|<!--)', following)):
                            break
                        if close.search(following):
                            raw_block = close
                            break
                    if raw_block is None:
                        visible.append(token[0])
            elif token[0].startswith('`'):
                inline_end, inline_offset = code_span_end(lines, number, token)
                if inline_end > number:
                    break
                offset = inline_offset
                visible.append(line[token.start():offset])
            else:
                visible.append(token[0])
        yield ''.join(visible)


def plan_units(text):
    overrides = []
    prose = '\n'.join(outside_fences(text, overrides))
    ids = re.findall(r'^#{2,6}\s+(?:\*\*)?(?:Unit\s+)?(U\d+)\b', prose, re.M | re.I)
    ids = [i.upper() for i in ids]
    require(len(ids) == len(set(ids)), 'duplicate unit heading')
    if overrides:
        declared = overrides[0].split()
        require(len(overrides) == 1 and 1 <= len(declared) <= 32, 'invalid explicit plan-modules')
        if ids:
            require(sorted(r for group in declared for r in group.split(',')) == sorted(ids),
                    'explicit plan-modules must cover every plan unit exactly once')
        else:
            require(len(set(declared)) == len(declared) and not {'plan', 'final-plan'} & set(declared) and
                    ('whole-plan' not in declared or declared == ['whole-plan']), 'invalid explicit plan-modules')
    return ids, overrides


def modules(plan, proposal, *, text=None):
    ids, overrides = plan_units(text if text is not None else plan.read_text())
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
    if overrides:
        require(len(overrides) == 1 and overrides[0].split() == [','.join(g['refs']) for g in groups], 'partition differs from explicit plan-modules')
    return groups


def require_canonical_plan(rev):
    plan = plan_path(load('plan'))
    blob = subprocess.check_output(['git', 'cat-file', 'blob', f'{rev}:{plan}'])
    draft = plan.read_bytes()
    require(draft == blob or (b'\r' not in blob and draft == blob.replace(b'\n', b'\r\n')),
            'working plan text differs from reviewed Git blob; inspect the checkout')
    return blob


def sizing_base():
    require(committed_plan_result() in ('clean', 'accepted_by_human'), 'plan review has not concluded')
    return head()


def prepare(proposal, rev):
    require_branch()
    require(rev == head() and not dirty(), 'reviewed checkout changed during sizing')
    if has_acceptance():
        require(committed_plan_result() == 'accepted_by_human', 'missing committed acceptance')
    blob = require_canonical_plan(rev)
    groups = modules(Path(load('plan')), proposal, text=blob.decode())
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
    if previous is not None:
        retire_module_commit()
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
    require(list(completed) == scopes and not dirty(), 'modules not complete at their clean review commits')
    ctx = {'scope': 'final-plan', 'base': partition['reviewed_sha'], 'plan': load('plan'), 'review_plan': load('plan')}
    if len(scopes) > 1 and load('scope') == ctx and file_for('code-commit').exists():
        committed_code_result()
        git('merge-base', '--is-ancestor', completed[scopes[-1]], 'HEAD')
        return 'required'
    require(head() == completed[scopes[-1]], 'modules not complete at their clean review commits')
    if len(partition['modules']) == 1:
        return 'skip'
    retire_module_commit()
    store('scope', ctx)
    return 'required'


def code_journal():
    return plan_dir() / (Path(load('plan')).name[:-len('-plan.md')] + '-code-review.md')


def review_pathspec():
    return ['--', '.', f':(exclude){code_journal()}']


def review_patch(base, reviewed, *, write=False):
    """Generate or verify the binary-safe patch shown to the code reviewer."""
    git('merge-base', '--is-ancestor', base, reviewed)
    path = file_for('scope').parent / 'execute-plan-review.diff'
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        expected = Path(tmp) / 'review.diff'
        with expected.open('w+b') as stream:
            subprocess.run(['git', 'diff', '--no-ext-diff', '--no-textconv', '--binary', base, reviewed,
                            *review_pathspec()], check=True, stdout=stream)
            stream.seek(0)
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if write:
            expected.replace(path)
        else:
            message = 'missing or incorrect review patch; run recovery-context repair-patch, then re-review'
            require(path.is_file() and not path.is_symlink(), message)
            with path.open('rb') as actual:
                require(hashlib.file_digest(actual, 'sha256').hexdigest() == digest, message)
        return digest


INTERRUPTED_PLAN = 'plan review interrupted before commit; re-review the current draft'


def begin(kind):
    if kind == 'plan' and file_for('run').exists():
        with review_writer():
            require(not has_acceptance(), 'decision already recorded; resume at plan-route')
            # A retry at the same HEAD must invalidate tokens before a reviewer can run.
            store('plan-attempt', os.urandom(16).hex())
            return _begin(kind)
    return _begin(kind)


def _begin(kind):
    require_branch()
    require(kind in ('plan', 'code'), 'invalid review kind')
    reviewed = head()
    if kind == 'code':
        require_canonical_plan(reviewed)
    if kind == 'plan' and file_for('plan-start').exists():
        start = load('plan-start')
        if isinstance(start, str):  # Runs started before the checkpoint included a receipt.
            start = {'sha': start, 'report': None}
        require(start['sha'] == reviewed, 'HEAD changed during unfinished plan review; inspect the checkout')
        if not pending_review(kind) and dirty() == {load('plan')}:
            store('recovery', {**start, 'kind': 'plan', 'scope': 'plan',
                               'reason': INTERRUPTED_PLAN})
            raise ValueError(f'inspect interrupted draft and re-review; recovery: {file_for("recovery")}')
    if pending_review(kind):
        recovered_report()  # A loop replay may start with the exact reviewed plan draft.
    else:
        require(not dirty(), 'invalid or dirty review start')
    if kind == 'plan':
        # Only a fresh review supersedes the old receipt. A replacement replay
        # still needs the original interrupted-draft checkpoint.
        if not pending_review(kind) or not file_for('plan-start').exists():
            store('plan-start', {'sha': reviewed, 'report': None})
        previous = load('plan-round') if file_for('plan-round').exists() else {'sha': None, 'number': 0}
        if previous['sha'] != reviewed:
            store('plan-round', {'sha': reviewed, 'number': previous['number'] + 1})
    elif not pending_review(kind):
        review_patch(load('scope')['base'], reviewed, write=True)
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
    if pending_review('code'):
        recovered_report()
    require(receipt.get('status') == 'complete' and receipt.get('not_published') is True and receipt.get('verification'), 'implementation blocked, published or missing verification')
    require(not dirty(), 'the implementer must commit its work and return a clean tree')
    git('merge-base', '--is-ancestor', load('scope')['base'], 'HEAD')
    paths = cumulative()
    require(paths and not any(map(protected, paths)), 'empty implementation or modified workflow/plan artifacts')
    verify(paths)
    require_branch()
    require(head() == rev and not dirty(), 'verification changed the implementation')
    require_canonical_plan(rev)
    store('implemented', [load('scope')['scope'], used(receipt)])
    store('verified', [load('scope')['scope'], load('scope')['base'], rev])
    return 'verified'


def committed_code_result():
    require_branch()
    ctx = load('scope')
    intent = load('code-commit')
    scope, base = ctx['scope'], ctx['base']
    result = intent.get('result')
    require((intent.get('scope'), intent.get('base')) == (scope, base) and result in ('again', 'clean'),
            'pending code review scope, base or result disagrees')
    subject = f'code review ({scope}): ' + ('apply findings' if result == 'again' else 'no findings')
    rev = head()
    require_canonical_plan(rev)
    require(not dirty() and intent.get('subject') == subject and
            git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', rev).splitlines() ==
            [intent.get('parent'), intent.get('tree'), subject],
            'HEAD does not match the pending code commit; inspect the checkout')
    git('merge-base', '--is-ancestor', base, intent['parent'])
    receipt = [scope, base, rev]
    store('verified', receipt)
    if result == 'clean':
        store('clean', receipt)
    # Only consume recovery for this commit, not a later blocked review of its child.
    if pending_review('code'):
        recovery = load('recovery')
        if recovery['scope'] == ctx and recovery['sha'] == intent['parent']:
            file_for('replacement').unlink(missing_ok=True)
            file_for('recovery').unlink()
    return result


def code_route():
    if file_for('code-commit').exists() and committed_code_result() == 'clean':
        return 'clean'
    return 'review'


def retire_module_commit():
    # Called at a completed module's exact HEAD, before changing the active scope.
    if file_for('code-commit').exists():
        require(committed_code_result() == 'clean', 'completed module lacks a clean code commit')
        file_for('code-commit').unlink()


def implementation_route():
    require_branch()
    require(not dirty(), 'dirty module checkout; inspect before continuing')
    require_canonical_plan(load('partition')['reviewed_sha'])
    if file_for('code-commit').exists():
        committed_code_result()  # Repair missing receipts before considering reimplementation.
    ctx = load('scope')
    if file_for('verified').exists():
        verified = load('verified')
        if verified[0] == ctx['scope']:
            require(verified == [ctx['scope'], ctx['base'], head()], 'verified module base or HEAD changed')
            if pending_review('code'):
                recovered_report()
            return 'review'
    require(not pending_review('code'), 'no matching verified module for blocked code review')
    require(head() == ctx['base'], 'unverified commits already present; inspect the module before continuing')
    return 'implement'


def pending_review(kind):
    if not file_for('recovery').exists():
        return False
    record = load('recovery')
    return record['kind'] == kind


def recovered_report(*, allow_code_fixes=False):
    require(file_for('replacement').exists(), 'blocked review: inspect recovery artifact and supply a fresh review')
    replacement = load('replacement')
    require(replacement['token'] == recovery_context(allow_code_fixes=allow_code_fixes), 'review inputs changed; repeat recovery review')
    validate_report(replacement['report'])
    return {**replacement['report'], '_recovery_token': replacement['token']}


def workflow_stage(name):
    if name in ('plan_review', 'code_review') and pending_review(name.split('_')[0]):
        recovered_report()
        return ('Recovery replay: a complete replacement review is already supplied. Do not edit, dispatch or '
                'redo reviews. Return the supplied report from execute-plan-replacement.json in ARTIFACTS_DIR; '
                'return its report field exactly. If a new blocker arises, report it instead; the gate will stop.')
    method = stage(name)
    if name not in ('plan_review', 'code_review'):
        return method
    return (method + '\nFor a transient transport failure or a missing agent response, retry only that task, '
            'at most twice (wait 2s then 4s). Keep completed task receipts only for identical content, scope '
            'and model configuration; if uncertain, review again. Do not switch models. Do not retry quota '
            'exhaustion, invalid authentication, unavailable extensions, workspace mismatch or product decisions. '
            'List unfinished reviewer/scope pairs with reasons in missing_tasks, human questions in decisions, '
            'and unmet environment conditions in prerequisites. Use empty arrays when none; report all '
            'simultaneous issues.')


def inspected_changes():
    # Even --no-optional-locks diff can refresh stat data on Apple Git. Porcelain
    # v1 with renames disabled emits exactly one XY-prefixed record per path.
    entries = git_paths('--no-optional-locks', 'status', '--porcelain=v1', '-z', '--no-renames', '-uall')
    return {entry[3:] for entry in entries}


def recovery_context(action=None, *, allow_code_fixes=False):
    """Bind a replacement to the stopped run and exact draft, not merely HEAD."""
    record = load('recovery')
    kind = record['kind']
    require_branch()
    require(head() == record['sha'], 'reviewed HEAD changed; inspect the checkout')
    plan = plan_path(load('plan'))
    changes = inspected_changes() if kind == 'plan' else dirty()
    if kind == 'code' and allow_code_fixes:
        require(not any(map(protected, changes)), 'unexpected change to protected files during code fix')
    else:
        require(changes <= ({str(plan)} if kind == 'plan' else set()),
                'workspace changed outside the plan draft; inspect the checkout')
    scope = load('scope') if kind == 'code' else 'plan'
    require(scope == record['scope'], 'review scope changed')
    context = [record, str(Path.cwd()), str(file_for('recovery').resolve()), stage(kind + '_review'),
               hashlib.sha256(plan.read_bytes()).hexdigest(), git('ls-files', '--stage', '--', str(plan)),
               os.stat(plan).st_mode]
    require(action is None or (action == 'repair-patch' and kind == 'code'), 'invalid recovery action')
    if kind == 'code':
        require_canonical_plan(record['sha'])
        if action == 'repair-patch':
            # Invalidate outstanding tokens before replacing the evidence. Repair is not a review.
            store('recovery', {**record, 'patch_repair': os.urandom(16).hex()})
            file_for('replacement').unlink(missing_ok=True)
            review_patch(scope['base'], record['sha'], write=True)
            return None
        context.append(review_patch(scope['base'], record['sha']))
    return hashlib.sha256(json.dumps(context, sort_keys=True).encode()).hexdigest()


@contextmanager
def review_writer():
    # Serialize plan retries, decisions, replay and supply-review across processes. Closing the
    # existing intake marker releases the lock even if the process is killed.
    with file_for('run').open('rb') as marker:
        if os.name == 'nt':
            import msvcrt
            marker.seek(0, os.SEEK_END)  # Lock beyond the bytes read by context().
            msvcrt.locking(marker.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(marker, fcntl.LOCK_EX)
        yield


def supply_review(token, report):
    if pending_review('plan') and file_for('run').exists():
        with review_writer():
            require(not has_acceptance(), 'plan already accepted; resume without supplying another review')
            return _supply_review(token, report)
    return _supply_review(token, report)


def _supply_review(token, report):
    if pending_review('plan') and file_for('plan-commit').exists():
        require(load('plan-commit')['parent'] != head(), 'plan commit already prepared; inspect its outcome before supplying a review')
    require(token == recovery_context(), 'review inputs changed; review the current draft again')
    require(isinstance(report, dict), 'replacement review must be a JSON object')
    fields = {'coverage_complete', 'findings', 'blockers', 'missing_tasks', 'decisions', 'prerequisites', 'summary', 'skills'}
    missing, extra = fields - report.keys(), report.keys() - fields
    require(not missing, f'missing replacement fields: {", ".join(sorted(missing))}')
    require(not extra, f'unexpected replacement fields: {", ".join(sorted(extra))}')
    require(all(report.get(key) == [] for key in ('missing_tasks', 'decisions', 'prerequisites')),
            'replacement must account for missing tasks, decisions and prerequisites')
    validate_report(report)
    used(report)
    replacement = {'token': token, 'report': report}
    if pending_review('plan') and file_for('run').exists():
        from plan_acceptance import receipt_snapshot
        replacement['snapshot'] = receipt_snapshot(sys.modules[__name__])
        require(token == recovery_context(), 'review inputs changed; review the current draft again')
        if file_for('replacement').exists():
            prior = load('replacement')
            history = prior.pop('history', [])
            if prior != replacement:
                history.append(prior)
            if history:
                replacement['history'] = history
    store('replacement', replacement)


def acceptance_context(failure=None):
    from plan_acceptance import context
    return context(sys.modules[__name__], failure)


def has_acceptance():
    # An orphan commit intent must fail closed, never fall back to ordinary review.
    return file_for('acceptance').exists() or file_for('acceptance-commit').exists()


def acceptance_status(failure):
    with review_writer():
        if not has_acceptance():
            return acceptance_context(failure)
        decision = load('acceptance')
        original = decision['context']
        try:
            matches = acceptance_context(original['failure']) == original
        except (ValueError, OSError, subprocess.SubprocessError):
            matches = False
        return dict(decision=decision, matches=matches,
                    next_step='resume the same run' if matches else
                    'preserve edits separately, inspect the decision and restore the exact accepted state before resuming')


def accept_plan(token, reason, authorized_by, executed_by, *, failure=None, revalidate=None):
    from plan_acceptance import decide
    with review_writer():
        return decide(sys.modules[__name__], token, reason, authorized_by, executed_by, failure, revalidate)


def plan_git_mode(plan):
    if git('config', '--type=bool', '--default=true', '--get', 'core.filemode') == 'false':
        return git('ls-files', '--stage', '--', str(plan)).split()[0]
    return '100755' if plan.stat().st_mode & 0o100 else '100644'


def review_receipt(kind, reviewed, report):
    require_branch()
    if kind == 'plan' and has_acceptance():
        # A failed receipt node may be Archon's entry point, with the old report on stdin.
        # Do not turn the decision into a review or overwrite the stopped evidence.
        apply_plan_acceptance(reviewed)
        return {'result': 'accepted_by_human'}
    require(kind in ('plan', 'code') and head() == reviewed, 'stale review')
    if kind == 'code':
        require_canonical_plan(reviewed)
    recovered = recovered_report() if pending_review(kind) else None
    unchanged = False
    if kind == 'plan' and file_for('run').exists() and report.get('findings') and not dirty():
        require_canonical_plan(reviewed)
        unchanged = True
    try:
        if kind == 'code' and recovered is None:
            review_patch(load('scope')['base'], reviewed)
        items, _ = validate_report(report)
        if recovered:
            require(report == {k: v for k, v in recovered.items() if k != '_recovery_token'},
                    'live review differs from supplied review; reconcile the receipts')
        require(not (items and unchanged), 'outstanding plan findings; no changes applied')
    except ValueError as exc:
        record = {'kind': kind, 'sha': reviewed, 'scope': load('scope') if kind == 'code' else 'plan',
                  'report': report, 'generation': os.urandom(16).hex()}
        if kind == 'plan':
            from plan_acceptance import receipt_snapshot
            record['snapshot'] = receipt_snapshot(sys.modules[__name__])
            record['reason'] = str(exc)
            if recovered:
                # The replay agent may report just the new blocker. Preserve both
                # earlier receipts without making either available for replay.
                previous = load('recovery')
                history = previous.pop('history', [])
                replacement = load('replacement')
                replacement.setdefault('snapshot', record['snapshot'])
                history.append({'recovery': previous, 'replacement': replacement})
                record['history'] = history
        store('recovery', record)
        file_for('replacement').unlink(missing_ok=True)
        raise ValueError(f'{exc}; recovery: {file_for("recovery")}; inspect the receipt, then use '
                         'recovery-context and supply-review in the stopped worktree') from exc
    if kind == 'plan':
        plan = plan_path(load('plan'))
        raw = plan.read_bytes()
        receipt = dict(sha=reviewed, report=report, blob=git('hash-object', '--', str(plan)),
                       text=raw.decode(), raw_sha256=hashlib.sha256(raw).hexdigest(),
                       mode=plan.stat().st_mode, git_mode=plan_git_mode(plan))
        if recovered and (generation := load('recovery').get('generation')):
            receipt['recovery_generation'] = generation
        store('plan-start', receipt)
    return recovered or report


def validate_report(report):
    require(not any(report.get(k) for k in ('missing_tasks', 'decisions', 'prerequisites')),
            'review incomplete or blocked')
    require(report.get('coverage_complete') is True and report.get('blockers') == [], 'review incomplete or blocked; inspect Archon output')
    items, summary = report.get('findings'), report.get('summary')
    require(isinstance(items, list) and all(isinstance(x, str) and x.strip() for x in items) and isinstance(summary, str) and summary.strip(), 'invalid review receipt')
    return items, summary


def check_code_replacement(report, *, allow_code_fixes=False):
    require_canonical_plan(head())
    if pending_review('code') or '_recovery_token' in report:
        require(pending_review('code') and report == recovered_report(allow_code_fixes=allow_code_fixes),
                'code receipt differs from current recovery review')


def review_action(reviewed, report):
    require_branch()
    require(head() == reviewed and not dirty(), 'code review must be read-only; inspect the checkout')
    check_code_replacement(report)
    findings, _ = validate_report(report)
    return 'fix' if findings else finish('code', reviewed, report)


def git_failure(exc):
    return ValueError(f'{exc}; stopped in {Path.cwd()} on {git("branch", "--show-current")}; '
                      f'inspect git status before continuing:\n{git("status", "--short")}')


def plan_route():
    require_branch()
    if has_acceptance():
        return apply_plan_acceptance()
    if not file_for('plan-commit').exists():
        return 'review'
    intent = load('plan-commit')
    if head() == intent['parent']:
        if not intent.get('prepare'):
            validate_plan_intent(intent)
            raise ValueError('plan commit may have invoked a hook; inspect git status and the hook outcome. '
                             f"Do not retry automatically. Expected staged tree: {intent['tree']}; "
                             f"commit subject: {intent['subject']!r}. Only complete that exact commit after inspection.")
        resume_plan_prepare(intent)
    result = committed_plan_result()
    for key in ('plan-start', 'recovery', 'replacement'):
        file_for(key).unlink(missing_ok=True)
    if exhausted_plan_round(result):
        return 'exhausted'  # Preserve the fifth committed receipt; never dispatch a sixth reviewer.
    if result == 'again':
        file_for('plan-commit').unlink()
        return 'review'  # Start the next findings round without committing the previous one twice.
    return 'clean'  # Idempotent if Archon loses the result again before completing the loop.


def exhausted_plan_round(result):
    return (result == 'again' and file_for('run').exists() and file_for('plan-round').exists() and
            load('plan-round') == {'sha': load('plan-commit')['parent'], 'number': 5})


def plan_loop_result():
    # An engine max-iteration failure cannot re-enter the loop. Stop inside its last
    # round, after Git has landed and checked the commit, so the same run can resume.
    if has_acceptance():
        return apply_plan_acceptance()
    result = committed_plan_result()
    require(not exhausted_plan_round(result), 'plan review exhausted: five committed findings rounds')
    return result


ACCEPTED = 'accepted_by_human'
ACCEPT_SUBJECT = 'plan review (plan): ' + ACCEPTED


def validate_accepted_intent(intent):
    decision = load('acceptance')
    ctx = decision['context']
    require(intent.get('result') == ACCEPTED and intent.get('subject') == ACCEPT_SUBJECT and
            intent.get('parent') == ctx['head'] and intent.get('decision') == decision,
            'accepted decision and pending commit disagree')
    from plan_acceptance import PENDING, run_identity, validate_git
    validate_git(sys.modules[__name__])
    identity = run_identity(sys.modules[__name__])
    require(all(ctx.get(k) == v for k, v in identity.items()) and ctx['artifacts']['run'] == identity,
            'accepted checkout changed')
    artifacts = ctx['artifacts']
    for key in PENDING:
        path = file_for(key)
        require(not path.is_symlink() and (key in artifacts) == path.exists() and
                (key not in artifacts or path.is_file() and
                 hashlib.sha256(path.read_bytes()).hexdigest() == ctx['artifact_sha256'][key]),
                'stopped review evidence changed: ' + key)
    return decision


def validate_accepted_tree(tree, ctx):
    plan = plan_path(ctx['plan'])
    raw = subprocess.check_output(['git', 'cat-file', 'blob', f'{tree}:{plan}'])
    require(hashlib.sha256(raw).hexdigest() == ctx['raw_sha256'] and raw == plan.read_bytes() and
            plan.stat().st_mode == ctx['mode'] and
            git('ls-tree', tree, '--', str(plan)).split('\t', 1)[0] == f"{ctx['git_mode']} blob {ctx['blob']}",
            'accepted bytes or mode do not match the Git tree and working plan')


def accepted_candidate(ctx, original):
    # Build the expected tree without touching the live index. Stage only the captured
    # plan entry; an unrelated index change during the real git add cannot enter it.
    plan = plan_path(ctx['plan'])
    data = plan.read_bytes()
    blob = subprocess.check_output(['git', 'hash-object', '-w', '--path', str(plan), '--stdin'], input=data).decode().strip()
    require(blob == ctx['blob'] and hashlib.sha256(data).hexdigest() == ctx['raw_sha256'] and
            subprocess.check_output(['git', 'cat-file', 'blob', blob]) == data,
            'Git filter or changed draft does not preserve the exact accepted bytes')
    with tempfile.TemporaryDirectory() as tmp:
        env = {**os.environ, 'GIT_INDEX_FILE': str(Path(tmp) / 'index')}
        subprocess.run(['git', 'read-tree', original], env=env, check=True)
        subprocess.run(['git', 'update-index', '--cacheinfo', ctx['git_mode'], blob, str(plan)], env=env, check=True)
        return subprocess.check_output(['git', 'write-tree'], env=env, text=True).strip()


def apply_plan_acceptance(reviewed=None):
    # All Archon re-entry points share the same serialized commit/replay gate.
    with review_writer():
        return _apply_plan_acceptance(reviewed)


def _apply_plan_acceptance(reviewed):
    require_branch()
    decision = load('acceptance')
    ctx = decision['context']
    require(reviewed is None or reviewed == ctx['head'], 'decision does not match reviewed HEAD')
    if file_for('acceptance-commit').exists():
        intent = load('acceptance-commit')
        validate_accepted_intent(intent)
        if head() == intent['parent']:
            require('prepare' in intent, 'acceptance commit may have invoked a hook; inspect git status and hook outcome. '
                    f"Do not retry automatically. Expected tree: {intent.get('tree')}; subject: {ACCEPT_SUBJECT!r}.")
            resume_plan_prepare(intent)
        return committed_plan_result()
    require(acceptance_context(ctx['failure']) == ctx, 'decision context changed before commit; preserve edits outside the checkout, inspect the recorded decision and restore the exact accepted state before resuming')
    plan = plan_path(ctx['plan'])
    path = plan.with_name(plan.stem + '-review.md')
    require(path.resolve() == path.absolute() and (not path.exists() or path.is_file() and path.stat().st_nlink == 1),
            'unsafe review journal path')
    if path.exists():
        prior = subprocess.check_output(['git', 'cat-file', 'blob', f"{ctx['head']}:{path}"])
        working = path.read_bytes()
        require(working == prior or working.replace(b'\r\n', b'\n') == prior,
                'working journal differs from prior evidence')
    entry = (f"\n## plan @ {ctx['head']} — {ACCEPTED}\n\n"
             f"{versions('plan', 'plan', ctx['review']['report'] or {})}"
             'This is an explicit risk acceptance, not a clean review. Decision and run evidence:\n\n'
             + '    ' + json.dumps(decision, sort_keys=True, ensure_ascii=False) + '\n')
    commit_review(path, entry.encode(), ACCEPT_SUBJECT, ctx['head'], ACCEPTED, accepted=decision)
    return committed_plan_result()


def validate_plan_intent(intent):
    subjects = {'again': 'plan review (plan): apply findings', 'clean': 'plan review (plan): no findings'}
    result = intent.get('result')
    require(isinstance(result, str) and result in subjects and intent.get('subject') == subjects[result],
            'pending plan result or subject disagrees; inspect the checkout')


def committed_plan_result():
    require_branch()
    if has_acceptance():
        intent = load('acceptance-commit')
        decision = validate_accepted_intent(intent)
        validate_accepted_tree(head(), decision['context'])
    else:
        intent = load('plan-commit')
        validate_plan_intent(intent)
    if intent['result'] == 'clean':
        require_canonical_plan(head())
    require('tree' in intent and not dirty() and git('show', '--no-show-signature', '-s', '--format=%P%n%T%n%s', 'HEAD').splitlines() ==
            [intent['parent'], intent['tree'], intent['subject']],
            'HEAD does not match the pending plan commit; inspect the checkout')
    return intent['result']


def matches_plan_stage(candidate, tree, path, prep):
    return (git_paths('diff', '--no-renames', '--name-only', '-z', candidate, tree) == {str(path)} and
            git('--literal-pathspecs', 'ls-tree', tree, '--', str(path)).split('\t', 1)[0] ==
            f"{prep['git_mode']} blob {prep['blob']}")


def resume_plan_prepare(intent):
    """Continue only our exact append and stage; never reset a user's index or draft."""
    plan = plan_path(load('plan'))
    path = plan.with_name(plan.stem + '-review.md')
    accepted = intent['result'] == ACCEPTED
    if accepted:
        ctx = validate_accepted_intent(intent)['context']
        from plan_acceptance import DOWNSTREAM
        require(not any(file_for(key).exists() for key in DOWNSTREAM),
                'cannot apply a plan decision after downstream work')
    else:
        validate_plan_intent(intent)
    if intent['result'] == 'clean':
        require_canonical_plan(intent['parent'])
    prep = intent['prepare']
    error = 'pending plan journal no longer matches; inspect the checkout'
    require_branch()
    if prep['before'] is None:
        # Keep the exclusive link on the journal volume, even with a separate Git dir.
        # The write-ahead nonce identifies our partial file after process death.
        require(path.resolve() == path.absolute() and re.fullmatch('[0-9a-f]{32}', prep['journal_id']), error)
        pending = path.with_name('.execute-plan-' + prep['journal_id'] + '.tmp')
        if pending.exists():
            require(not pending.is_symlink() and pending.is_file() and head() == intent['parent'], error)
            if path.exists():
                require(pending.samefile(path) and hashlib.sha256(pending.read_bytes()).hexdigest() == prep['after'], error)
            else:
                require(pending.stat().st_nlink == 1 and prep['entry'].encode().startswith(pending.read_bytes()), error)
            pending.unlink()
    require(head() == intent['parent'] and path.resolve() == path.absolute() and
            (not path.exists() or path.is_file() and path.stat().st_nlink == 1) and dirty() <= {str(plan), str(path)}, error)
    require([hashlib.sha256(plan.read_bytes()).hexdigest(), plan.stat().st_mode] == prep['draft'], error)
    data = path.read_bytes() if path.exists() else None
    digest = hashlib.sha256(data).hexdigest() if data is not None else None
    entry = prep['entry'].encode()
    written = 0
    if digest not in (prep['before'], prep['after']):
        # Resume only the exact prefix of our interrupted append, not arbitrary edits.
        size = prep['before_size']
        require(data is not None and hashlib.sha256(data[:size]).hexdigest() == prep['before'] and
                entry.startswith(data[size:]), error)
        written = len(data) - size
    if data is not None:
        require(path.stat().st_mode == prep['mode'] if prep['mode'] is not None else
                not path.stat().st_mode & 0o111, error)
    candidate = prep['candidate']
    staged = git('write-tree')
    if accepted:
        require(git_paths('diff', '--no-renames', '--name-only', '-z', intent['parent'], candidate) <= {str(plan)}, error)
        validate_accepted_tree(candidate, ctx)
    if accepted and staged == prep['original_index'] and staged != candidate:
        require(digest == prep['before'], error)
        git('--literal-pathspecs', 'add', '--', str(plan))
        staged = git('write-tree')
        require(staged == candidate, 'accepted plan staging changed unexpected index entries')
    if staged != candidate:
        require(digest == prep['after'] and matches_plan_stage(candidate, staged, path, prep), error)
    if digest != prep['after']:
        if data is None:
            with pending.open('xb') as tmp:
                tmp.write(entry)
            os.link(pending, path)  # Fail rather than overwrite a concurrent edit.
            pending.unlink()
        else:
            with path.open('ab') as f:
                f.write(entry[written:])
        require(hashlib.sha256(path.read_bytes()).hexdigest() == prep['after'], error)
    if staged == candidate:
        git('--literal-pathspecs', 'add', '--', str(path))
    expected = git('write-tree')
    require(matches_plan_stage(candidate, expected, path, prep), error)
    # The last atomic write is the point of no automatic retry: a lost process may
    # already have invoked a rejecting hook even if HEAD still names the parent.
    if accepted:
        validate_accepted_intent(intent)
        validate_accepted_tree(expected, ctx)
        require(head() == intent['parent'] and git('write-tree') == expected and
                dirty() <= {str(plan), str(path)} and hashlib.sha256(path.read_bytes()).hexdigest() == prep['after'], error)
    store('acceptance-commit' if accepted else 'plan-commit',
          {k: v for k, v in intent.items() if k != 'prepare'} | {'tree': expected})
    git('commit', '-q', '-s', '-m', intent['subject'])
    require(committed_plan_result() == intent['result'], 'commit hook changed reviewed contents; review again')


def commit_review(path, entry, message, reviewed, plan_result=None, *, code_scope=None, accepted=None):
    data = path.read_bytes() if path.exists() else None
    journal = (data or b'') + entry
    blob = subprocess.check_output(['git', 'hash-object', '-w', '--path', str(path), '--stdin'], input=journal).decode().strip()
    stored = subprocess.check_output(['git', 'cat-file', 'blob', blob])
    require(stored in (journal, journal.replace(b'\r\n', b'\n')), 'Git filter changes review journal evidence; inspect attributes')
    if plan_result:
        mode = path.stat().st_mode if data is not None else None
        receipt = accepted['context'] if accepted else load('plan-start')
        # Write ahead of *both* visible journal mutations, including first creation.
        prep = {'candidate': git('write-tree'), 'entry': entry.decode(), 'mode': mode,
                'git_mode': plan_git_mode(path) if mode is not None else '100644',
                'blob': blob,
                'before_size': len(data or b''),
                'before': hashlib.sha256(data).hexdigest() if data is not None else None,
                'after': hashlib.sha256((data or b'') + entry).hexdigest(),
                'draft': [receipt['raw_sha256'], receipt['mode']]}
        if data is None:
            prep['journal_id'] = os.urandom(16).hex()
        intent = {'parent': reviewed, 'subject': message, 'result': plan_result, 'prepare': prep, 'receipt': receipt}
        if accepted:
            prep['original_index'] = prep['candidate']
            prep['candidate'] = accepted_candidate(receipt, prep['original_index'])
            require(acceptance_context(receipt['failure']) == receipt and load('acceptance') == accepted, 'decision context changed before staging')
            intent.pop('receipt')
            intent['decision'] = accepted
        store('acceptance-commit' if accepted else 'plan-commit', intent)
        resume_plan_prepare(intent)
        return
    with path.open('ab') as f:
        f.write(entry)
    git('--literal-pathspecs', 'add', '--', str(path))
    expected = git('write-tree')
    require(git('rev-parse', f'{expected}:{path}') == blob, 'staged review journal differs from expected evidence')
    if code_scope is not None:
        scope, base, result = code_scope
        store('code-commit', {'parent': reviewed, 'tree': expected, 'subject': message,
                              'result': result, 'scope': scope, 'base': base})
    git('commit', '-q', '-s', '-m', message)
    require(git('rev-parse', 'HEAD^') == reviewed and git('rev-parse', 'HEAD^{tree}') == expected and not dirty(),
            'commit hook changed reviewed contents; review again')


def finish(kind, reviewed, report, evidence=None):
    require_branch()
    if kind == 'plan' and has_acceptance():
        return apply_plan_acceptance(reviewed)
    require(kind in ('plan', 'code') and reviewed == head(), 'stale review or unauthorized commit')
    if kind == 'plan' and (pending_review('plan') or '_recovery_token' in report):
        require(pending_review('plan') and report == recovered_report(),
                'plan receipt differs from current recovery review')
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
        saved = load('plan-start') if file_for('plan-start').exists() else None
        require(isinstance(saved, dict) and 'git_mode' in saved and 'raw_sha256' in saved,
                'missing compatible plan receipt; for a legacy workflow restore the original skill version at INPUTS_HOME before resuming')
        require(saved.get('sha') == reviewed and saved.get('report') ==
                {k: v for k, v in report.items() if k != '_recovery_token'}, 'missing matching plan receipt')
        require(saved['raw_sha256'] == hashlib.sha256(plan.read_bytes()).hexdigest() and
                saved.get('blob') == git('hash-object', '--', str(plan)) and saved.get('mode') == plan.stat().st_mode,
                'plan draft changed after review; re-review before committing')
        if not items:
            require_canonical_plan(reviewed)
    if kind == 'code':
        check_code_replacement(report, allow_code_fixes=bool(items))
    if items:
        require(working_changes() == changes, 'working-tree changes disagree with staged paths; no fix recorded')
    try:
        if items:
            git('--literal-pathspecs', 'add', '-A', '--', *sorted(changes))
        candidate = git('write-tree')
    except subprocess.CalledProcessError as exc:
        raise git_failure(exc) from exc
    if kind == 'plan':
        staged = git('ls-tree', candidate, '--', str(plan)).split('\t', 1)[0].split()
        require(staged == [saved['git_mode'], 'blob', saved['blob']], 'staged plan mode or content changed after review')
    if kind == 'code':
        if not items:
            require(git_paths('diff', '--name-only', '-z', load('scope')['base'], reviewed, *review_pathspec()),
                    'empty implementation: no net code changes remain; confirm the plan before completing')
        # Only a clean review of the exact verified commit in the same scope reuses checks.
        if items or not file_for('verified').exists() or load('verified') != [scope, load('scope')['base'], reviewed]:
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
        result = 'again' if items else 'clean'
        if kind == 'code':
            check_code_replacement(report, allow_code_fixes=bool(items))
            commit_review(path, entry.encode(), message, reviewed, code_scope=(scope, load('scope')['base'], result))
        else:
            commit_review(path, entry.encode(), message, reviewed, result)
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise git_failure(exc) from exc
    if kind == 'code':
        return committed_code_result()
    if kind == 'plan':
        file_for('plan-start').unlink(missing_ok=True)
    if '_recovery_token' in report:
        file_for('recovery').unlink()
        file_for('replacement').unlink()
    return 'again' if items else 'clean'


if __name__ == '__main__':
    from acceptance_cli import dispatch

    def input_report(kind):
        return None if kind == 'plan' and has_acceptance() else json.load(sys.stdin)

    commands = {'sizing-base': sizing_base, 'code-route': code_route, 'committed-code-result': committed_code_result,
                'committed-plan-result': committed_plan_result, 'plan-loop-result': plan_loop_result, 'plan-route': plan_route, 'implementation-route': implementation_route, 'recovery-context': recovery_context, 'supply-review': lambda token: supply_review(token, json.load(sys.stdin)),
                'review-receipt': lambda kind, sha: review_receipt(kind, sha, input_report(kind)), 'approve': approve, 'init': init, 'prepare': lambda rev: prepare(json.load(sys.stdin), rev), 'select': select,
                'advance': advance, 'final-scope': final_scope, 'begin': begin, 'stage': stage, 'workflow-stage': workflow_stage, 'templates': templates,
                'review-action': lambda sha: review_action(sha, json.load(sys.stdin)), 'implemented': lambda: implemented(json.load(sys.stdin)),
                'finish': lambda kind, sha, evidence=None: finish(kind, sha, input_report(kind), evidence)}
    try:
        command = sys.argv[1]
        value = dispatch(command, *sys.argv[2:]) if command in ('acceptance-context', 'accept-plan') else commands[command](*sys.argv[2:])
        if value is not None:
            print(value if isinstance(value, str) else json.dumps(value))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
