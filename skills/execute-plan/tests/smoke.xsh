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
                    skills=['fixture-reviewer 1.2.3'], missing_tasks=[], decisions=[], prerequisites=[])

    text = plan.read_text()
    replacement = Path($ARTIFACTS_DIR) / 'execute-plan-replacement.json'
    if node in ('plan_review', 'code_review') and replacement.exists():
        recovery = json.loads((replacement.parent / 'execute-plan-recovery.json').read_text())
        if node == recovery['kind'] + '_review':
            return json.loads(replacement.read_text())['report']
    if node == 'plan_review':
        if 'exhaustion fixture' in text:
            plan.write_text(text + 'incremental clarification\n')
            return report('incremental issue')
        if 'acceptance fixture' in text:
            with (Path($ARTIFACTS_DIR) / 'fixture-review-calls').open('a') as calls:
                print(node, file=calls)
            plan.write_text(text + 'clarified despite missing cross-review\n')
            result = report('ambiguous default')
            result.update(coverage_complete=False, blockers=['cross-review timed out'],
                          missing_tasks=['independent cross-review'])
            return result
        if 'clarified' in text:
            return report()
        plan.write_text(text + 'clarified\n')
        if 'lost receipt' in text:
            raise RuntimeError('fixture disconnect after edit')
        result = report('ambiguous')
        if 'recover fixture' in text:
            result.update(missing_tasks=['transport: full review'], decisions=['choose default'])
        return result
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
        calls = Path($ARTIFACTS_DIR) / 'fixture-implement-calls'
        with calls.open('a') as log:
            print(scope, file=log)
        target.write_text('first')
        git add -- @(target)
        git commit -qm implement
        return dict(status='complete', not_published=True, verification='fixture', skills=['fixture-worker 4.5.6'])
    needs_fix = not target.exists() or target.read_text() != expected
    if node == 'code_review':
        marker = Path($ARTIFACTS_DIR) / 'fixture-code-disconnected'
        if 'lost code receipt' in text and not marker.exists():
            marker.touch()
            raise RuntimeError('code reviewer disconnected before returning its receipt')
        whole = final or scope == 'U1'  # The single-module fixture covers the full numbered plan.
        assert ctx['review_plan'] == (str(plan) if whole else None), ctx
        result = report('missing integration' if final else 'needs fix') if needs_fix else report()
        if 'code outage' in text and needs_fix and scope == 'API and tests':
            result.update(prerequisites=['renew authentication'])
        return result
    assert node == 'fix_code', node
    assert needs_fix, 'clean review should never invoke the fixer'
    target.write_text(expected)
    return dict(complete=True, evidence='checked')


def fake_turns(nodes):
    for node in nodes:
        if 'prompt' in node:
            node.pop('prompt')
            node['bash'] = shlex.join([sys.executable, '-m', 'xonsh', '--no-rc', str(script), node['id']])
        elif node['id'] == 'plan_route':
            node['bash'] = ('if [ -e "$ARTIFACTS_DIR/fixture-interrupt-decision" ]; then '
                            'mv "$ARTIFACTS_DIR/fixture-interrupt-decision" "$ARTIFACTS_DIR/fixture-stopped-decision"; '
                            'exit 90; fi\n' + node['bash'])
        elif node['id'] == 'plan_commit':
            node['bash'] = ('if grep -q "before commit" "$INPUTS_PLAN" && '
                            '[ ! -e "$ARTIFACTS_DIR/fixture-stopped" ]; then '
                            'touch "$ARTIFACTS_DIR/fixture-stopped"; exit 1; fi\n' + node['bash'])
        elif node['id'] == 'plan_result':
            node['bash'] = ('if [ -e "$ARTIFACTS_DIR/fixture-interrupt-result" ] && '
                            '[ "$(python3 "$INPUTS_HOME/scripts/execute_plan.py" committed-plan-result)" = accepted_by_human ]; then '
                            'mv "$ARTIFACTS_DIR/fixture-interrupt-result" "$ARTIFACTS_DIR/fixture-stopped-result"; '
                            'exit 91; fi\n' + node['bash'])
            node['bash'] = ('if grep -q "after clean commit" "$INPUTS_PLAN" && '
                            '[ "$(python3 "$INPUTS_HOME/scripts/execute_plan.py" committed-plan-result)" = clean ] && '
                            '[ ! -e "$ARTIFACTS_DIR/fixture-result-lost" ]; then '
                            'touch "$ARTIFACTS_DIR/fixture-result-lost"; exit 1; fi\n' + node['bash'])
        elif 'loop_group' in node:
            fake_turns(node['loop_group']['nodes'])
        if node['id'] in ('plan_commit', 'code_commit', 'code_action'):
            node['bash'] = node['bash'].replace('scripts/execute_plan.py"', 'scripts/fixture-commit.py"')


def run_plan(home, content, commits, modules, final_rounds):
    plan.write_text(content)
    git add .
    git commit -qm fixture
    sha = $(git rev-parse HEAD).strip()
    driver = str(home / 'scripts' / 'execute_plan.py')
    if 'after clean commit' in content:
        failed = subprocess.run([sys.executable, driver, 'approve', str(plan), sha], env=__xonsh__.env.detype())
        assert failed.returncode
        marker, = Path($ARCHON_HOME).rglob('fixture-result-lost')
        # Simulate an upgrade/removal of the original installation while the run is stopped.
        retired = home.with_name('retired skill')
        home.rename(retired)
        try:
            archon workflow resume @(marker.parent.name)
        finally:
            retired.rename(home)
    elif 'lost code receipt' in content:
        failed = subprocess.run([sys.executable, driver, 'approve', str(plan), sha], env=__xonsh__.env.detype())
        assert failed.returncode
        marker, = Path($ARCHON_HOME).rglob('fixture-code-disconnected')
        calls = marker.parent / 'fixture-implement-calls'
        assert calls.read_text().splitlines() == ['U1']
        archon workflow resume @(marker.parent.name)
        assert calls.read_text().splitlines() == ['U1'], 'resume ran the verified implementer again'
    elif not any(marker in content for marker in ('recover fixture', 'code outage', 'lost receipt', 'before commit')):
        python3 @(driver) approve @(plan) @(sha)
    else:
        env = __xonsh__.env.detype()
        failed = subprocess.run([sys.executable, driver, 'approve', str(plan), sha], env=env)
        assert failed.returncode
        if 'lost receipt' in content or 'before commit' in content:
            start, = Path($ARCHON_HOME).rglob('execute-plan-plan-start.json')
            resumed = subprocess.run(['archon', 'workflow', 'resume', start.parent.name], env=env)
            assert resumed.returncode, 'an interrupted draft must stop for human inspection'
        checkpoint, = Path($ARCHON_HOME).rglob('execute-plan-recovery.json')
        env.update(ARTIFACTS_DIR=str(checkpoint.parent), INPUTS_REV=sha)
        ref, = $(git for-each-ref --contains @(sha) '--format=%(refname)' 'refs/heads/execute-plan/*').splitlines()
        cwd = $(git for-each-ref '--format=%(worktreepath)' @(ref)).strip()
        assert (Path(cwd) / plan).read_text().endswith('clarified\n')
        gitdir = subprocess.check_output(['git', 'rev-parse', '--absolute-git-dir'], cwd=cwd, text=True).strip()
        driver = str(Path(gitdir) / 'execute-plan-runtime/scripts/execute_plan.py')
        token = subprocess.check_output([sys.executable, driver, 'recovery-context'], env=env, cwd=cwd, text=True).strip()
        receipt = json.loads(checkpoint.read_text())['report']
        if 'code outage' in content:
            refused = subprocess.run([sys.executable, driver, 'accept-plan', '--run', checkpoint.parent.name,
                                      '--context', token, '--reason', 'must never waive code review'],
                                     text=True, capture_output=True, env=env, cwd=cwd)
            assert refused.returncode and 'not stopped at an eligible plan-review' in refused.stderr, refused
            assert not (checkpoint.parent / 'execute-plan-acceptance.json').exists()
        if 'before commit' in content:
            assert receipt['findings'] == ['ambiguous'], 'the accepted receipt must survive until commit'
        if receipt is None:
            assert 'lost receipt' in content
            receipt = dict(coverage_complete=True, findings=['ambiguous'], blockers=[], skills=['fixture-reviewer 1.2.3'])
        receipt.update(missing_tasks=[], decisions=[], prerequisites=[], summary='fixture re-reviewed resolved decision')
        subprocess.run([sys.executable, driver, 'supply-review', token], input=json.dumps(receipt),
                       text=True, env=env, cwd=cwd, check=True)
        if 'lost bookkeeping' in content:
            for cut in ('plan-again', 'code-again', 'code-clean'):
                failed = subprocess.run(['archon', 'workflow', 'resume', checkpoint.parent.name], env=env)
                assert failed.returncode and (checkpoint.parent / ('fixture-interrupt-' + cut)).exists(), cut
        archon workflow resume @(checkpoint.parent.name)
        if 'lost bookkeeping' in content:
            assert (checkpoint.parent / 'fixture-implement-calls').read_text().splitlines() == ['U1']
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
    modules_doc = show(plan.with_name('example-plan-modules.md'))
    assert '- Order: ' + ' → '.join(modules) in modules_doc, modules_doc
    assert '- Whole-plan acceptance: Passed' in modules_doc, modules_doc
    assert modules_doc.count('- Status: Completed') == len(modules), modules_doc
    assert '### Whole-plan acceptance' in modules_doc and ('- Status: Passed\n' in modules_doc if final_rounds else '- Status: Passed (covered by single-module review)' in modules_doc), modules_doc
    workspace = Path($(git for-each-ref '--format=%(worktreepath)' @(f'refs/heads/{run}')).strip()).resolve()
    assert workspace.is_dir() and workspace != Path.cwd(), workspace
    print(f'PASS: {len(modules)} module(s), {final_rounds} final review rounds, {commits} commits')
    return workspace


def projects():
    return json.loads($(archon project list --json))['projects']


if len(sys.argv) > 1 and sys.argv[1] != '--acceptance-only':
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
        # Inject a process stop after the real Git commit, before finish saves replay metadata.
        (home / 'scripts/fixture-commit.py').write_text('''\
import json, os, sys
from pathlib import Path
import execute_plan as d
commit = d.commit_review
def stop_after_commit(*args, **kwargs):
    commit(*args, **kwargs)
    text = Path(d.load('plan')).read_text()
    if args[2] == 'plan review (plan): apply findings':
        number = d.load('plan-round')['number']
        if ('interrupt fourth' in text and number == 4) or ('interrupt fifth' in text and number == 5):
            sys.exit(92)
    if 'lost bookkeeping' not in text:
        return
    subject = d.git('log', '-1', '--format=%s')
    cut = subject.split()[0] + ('-again' if subject.endswith('apply findings') else '-clean')
    marker = Path(os.environ['ARTIFACTS_DIR']) / ('fixture-interrupt-' + cut)
    if cut in ('plan-again', 'code-again', 'code-clean') and not marker.exists():
        marker.touch()
        sys.exit(91)
d.commit_review = stop_after_commit
cmd, *args = sys.argv[1:]
report = json.load(sys.stdin)
print(d.finish(*args[:2], report, *args[2:]) if cmd == 'finish' else d.review_action(args[0], report))
''')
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
        from acceptance_smoke import run_acceptance, run_accepted, run_startup
        $ARCHON_HOME = str(Path(tmp) / 'startup-archon')
        run_startup(home, plan, __xonsh__.env.detype())
        accept_caller = Path(tmp) / 'acceptance-caller'
        git worktree add -qb acceptance-caller @(accept_caller)
        cd @(accept_caller)
        $ARCHON_HOME = str(Path(tmp) / 'acceptance-archon')
        run_acceptance(home, plan, config, __xonsh__.env.detype())
        git restore --source=main --staged --worktree -- @(config)
        for i, case in enumerate(('exhaustion fixture', 'lost receipt', 'exhaustion fixture; interrupt fifth',
                                  'exhaustion fixture; interrupt fourth', 'before commit', 'acceptance fixture; replacement')):
            $ARCHON_HOME = str(Path(tmp) / f'accepted-{i}-archon')
            run_accepted(home, plan, __xonsh__.env.detype(), case)
        if '--acceptance-only' in sys.argv:
            sys.exit(0)
        cd @(caller)
        $ARCHON_HOME = str(Path(tmp) / 'archon')
        first = run_plan(home, '### U1. API\n### U2. Migration\n### U3. API tests (lost receipt)\n', 11, ['U1,U3', 'U2'], 2)
        second = run_plan(home, '### U1. Small standalone change (recover fixture; lost bookkeeping)\n', 6, ['U1'], 0)
        third = run_plan(home, '### U1. Stop before commit\n', 6, ['U1'], 0)
        fourth = run_plan(home, '### U1. Recover lost code receipt\n', 6, ['U1'], 0)
        fifth = run_plan(home, '### U1. Interrupt after clean commit\n', 6, ['U1'], 0)
        assert len({first, second, third, fourth, fifth}) == 5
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
        run_plan(home, 'Deliver the API and migrate the data. (code outage)\n', 11, ['API and tests', 'Data migration'], 2)
        assert projects() == [legacy]
