# Real Archon + Git in a disposable repository, with synthetic agents in place of the prompts.
# No model calls or credentials. Run: uvx --from xonsh --with pyyaml xonsh --no-rc tests/smoke.xsh
import json, shlex, shutil, subprocess, sys
from pathlib import Path
from tempfile import TemporaryDirectory
import yaml

$XONSH_SUBPROC_CMD_RAISE_ERROR = True
script = Path(__file__).resolve()
skill = script.parents[1]
plan = Path('docs/dev/plans/example-plan.md')
journal = 'docs/dev/plans/example-code-review.md'


def agent(node):
    def report(*findings):
        return dict(coverage_complete=True, findings=findings, blockers=[], summary='fixture review',
                    skills=['fixture-reviewer 1.2.3'])

    text = plan.read_text()
    if node == 'plan_review':
        if 'clarified' in text:
            return report()
        plan.write_text(text + 'clarified\n')
        return report('ambiguous')
    if node == 'size_modules':
        if '### U' not in text:
            groups = [['API and tests'], ['Data migration']]
        else:
            groups = [['U1', 'U3'], ['U2']] if '### U2' in text else [['U1']]
        return {'modules': [dict(refs=g, reason='testable change', acceptance='check behavior') for g in groups]}

    ctx = json.loads((Path($ARTIFACTS_DIR) / 'execute-plan-scope.json').read_text())
    scope = ctx['scope']
    final = scope == 'final-plan'
    target = Path('integrated.md' if final else scope + '.md')
    expected = 'joined' if final else 'fixed'
    if node == 'implement':
        target.write_text('first')
        git add -- @(target)
        git commit -qm implement
        return dict(status='complete', not_published=True, verification='fixture', skills=['fixture-worker 4.5.6'])
    needs_fix = not target.exists() or target.read_text() != expected
    if node == 'code_review':
        whole = final or scope == 'U1'  # The single-module fixture covers the full numbered plan.
        assert ctx['review_plan'] == (str(plan) if whole else None), ctx
        return report('missing integration' if final else 'needs fix') if needs_fix else report()
    assert node == 'fix_code', node
    assert needs_fix, 'clean review should never invoke the fixer'
    target.write_text(expected)
    return dict(complete=True, evidence='checked')


def fake_turns(nodes):
    for node in nodes:
        if 'prompt' in node:
            node.pop('prompt')
            node['bash'] = shlex.join([sys.executable, '-m', 'xonsh', '--no-rc', str(script), node['id']])
        elif 'loop_group' in node:
            fake_turns(node['loop_group']['nodes'])


def run_plan(home, content, commits, modules, final_rounds):
    plan.write_text(content)
    git add .
    git commit -qm fixture
    sha = $(git rev-parse HEAD).strip()
    python3 @(str(home / 'scripts' / 'execute_plan.py')) approve @(plan) @(sha)
    # Only the new run branch contains this fixture commit (not the earlier run).
    run, = $(git for-each-ref --contains @(sha) '--format=%(refname:short)' 'refs/heads/execute-plan/*').splitlines()
    def show(path):
        return $(git show @(f'{run}:{path}')).strip()
    assert int($(git rev-list --count @(f'{sha}..{run}'))) == commits
    for unit in modules:
        assert show(unit + '.md') == 'fixed'
    if final_rounds:
        assert show('integrated.md') == 'joined'
    log = show(journal).splitlines()
    assert log.count('No findings.') == len(modules) + bool(final_rounds)
    assert sum(line.startswith('## final-plan @') for line in log) == final_rounds
    entries = sum(line.startswith('## ') for line in log)
    assert sum(line.startswith('Versions: execute-plan ') and not line.endswith('unknown') for line in log) == entries
    assert log.count('Review skills: fixture-reviewer 1.2.3') == entries
    assert 'Implementation skills: fixture-worker 4.5.6' in log
    assert show(plan.with_name('example-plan-review.md')).splitlines().count('No findings.') == 1
    workspace = Path($(git for-each-ref '--format=%(worktreepath)' @(f'refs/heads/{run}')).strip()).resolve()
    assert workspace.is_dir() and workspace != Path.cwd(), workspace
    print(f'PASS: {len(modules)} module(s), {final_rounds} final review rounds, {commits} commits')
    return workspace


def projects():
    return json.loads($(archon project list --json))['projects']


if len(sys.argv) > 1:
    print(json.dumps(agent(sys.argv[1])))
else:
    sys.path.insert(0, str(script.parent))
    from fixture_env import isolate_fixture_env
    isolate_fixture_env(__xonsh__.env)
    with TemporaryDirectory() as tmp:
        $ARCHON_HOME = str(Path(tmp) / 'archon')
        # A copy of the skill outside the repository (with a space in its path) is the driver and
        # workflow source; the repository under test contains only a plan and its configuration.
        home = Path(tmp) / 'skill home'
        shutil.copytree(skill, home, ignore=shutil.ignore_patterns('__pycache__'))
        workflow = home / 'assets' / '.archon' / 'workflows' / 'execute-plan.yaml'
        graph = yaml.safe_load(workflow.read_text())
        assert 'provider' not in graph, 'workflow should inherit the configured Archon assistant'
        fake_turns(graph['nodes'])
        workflow.write_text(yaml.safe_dump(graph, sort_keys=False))
        repo = Path(tmp) / 'repo'
        repo.mkdir()
        cd @(repo)
        git init -q -b main
        git config user.email fixture@example.invalid
        git config user.name 'Plan fixture'
        config = Path('.execute-plan/config.toml')
        for path in (plan, config):
            path.parent.mkdir(parents=True, exist_ok=True)
        # An explicit plan directory, a built-in template and one verification rule.
        config.write_text('plan_dir = "docs/dev/plans"\ntemplate = "compound-engineering"\n'
                          '[[verify]]\npaths = ["*.md"]\nrun = ["git", "rev-parse", "--verify", "HEAD"]\n')
        assert not Path('tools').exists() and not Path('.archon').exists()
        git remote add origin git@github.com:fixture/execute-plan.git
        plan.touch()
        git add .
        git commit -qm 'Configure fixture'
        caller = Path(tmp) / 'plan-edits'
        git worktree add -qb plan-edits @(caller)
        cd @(caller)
        first = run_plan(home, '### U1. API\n### U2. Migration\n### U3. API tests\n', 10, ['U1,U3', 'U2'], 2)
        second = run_plan(home, '### U1. Small standalone change\n', 5, ['U1'], 0)
        assert first != second
        primary, = projects()
        assert Path(primary['default_cwd']).resolve() == repo.resolve(), primary

        # A true clone with the same remote must fail before Git creates a run branch/worktree.
        clone = Path(tmp) / 'clone'
        git clone -q -b plan-edits @(repo) @(clone)
        cd @(clone)
        git remote set-url origin https://github.com/fixture/execute-plan.git
        sha = $(git rev-parse HEAD).strip()
        result = subprocess.run([sys.executable, str(home / 'scripts' / 'execute_plan.py'),
                                 'approve', str(plan), sha], env=__xonsh__.env.detype(), capture_output=True, text=True)
        assert result.returncode and 'different clone' in result.stderr, result
        assert not $(git branch --list 'execute-plan/*').strip()
        assert projects() == [primary]

        # Older drivers could leave a linked run worktree as the registered checkout. Reuse its ID.
        cd @(caller)
        $ARCHON_HOME = str(Path(tmp) / 'legacy-archon')
        archon project add @(first) --json
        legacy, = projects()
        run_plan(home, 'Deliver the API and migrate the data.\n', 10, ['API and tests', 'Data migration'], 2)
        assert projects() == [legacy]
