# Real Archon + Git in a disposable repository, with synthetic agents in place of the prompts.
# No model calls or credentials. Run: uvx --from xonsh --with pyyaml xonsh --no-rc tests/smoke.xsh
import json, shlex, shutil, subprocess, sys, tomllib
from pathlib import Path
from tempfile import TemporaryDirectory
import yaml

$XONSH_SUBPROC_CMD_RAISE_ERROR = True
script = Path(__file__).resolve()
skill = script.parents[1]
plan = Path('docs/dev/plans/example-plan.md')
journal = 'docs/dev/plans/example-code-review.md'
config = Path('.execute-plan/config.toml')
# Same above-threshold diff for both methods: only the CE template should dispatch simplify.
source = Path('names.py')
original = '''def names(rows):
    result = []
    for row in rows:
        if not row['active']:
            continue
        name = row['name'].strip()
        if not name:
            continue
        result.append(name)
    result.sort()
    return result
'''
refactored = '''def names(rows):
    active = (row['name'].strip() for row in rows if row['active'])
    return sorted(name for name in active if name)
'''


fixed_order = original.replace('result.sort()', 'result.sort(reverse=True)')


def agent(node):
    def report(*findings):
        return dict(coverage_complete=True, findings=findings, blockers=[], summary='fixture review',
                    skills=['fixture-reviewer 1.2.3'], missing_tasks=[], decisions=[], prerequisites=[],
                    external_review=None, role_routes=None, artifact_failure=None)

    text = plan.read_text()
    method = sys.stdin.read() if node in ('code_review', 'fix_code', 'impl_reconcile') else ''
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
        for key in ('plan', 'approved_sha', 'reviewed_sha', 'scope', 'refs', 'base', 'reason', 'acceptance',
                    'module_index', 'module_count', 'is_whole_plan', 'other_modules', 'allowed_scope'):
            assert key in ctx, (key, ctx)
        assert ctx['allowed_scope']['protected_paths'], ctx
        module_plan = Path($ARTIFACTS_DIR) / 'execute-plan-module-plan.md'
        if ctx['is_whole_plan']:
            assert not module_plan.exists(), f'single-module plan should not materialize {module_plan}'
        else:
            assert module_plan.is_file(), f'missing materialized module plan {module_plan}'
            mp_text = module_plan.read_text()
            assert f'- **Active module**: `{scope}`' in mp_text, mp_text
            for other in ctx['other_modules']:
                assert f'`{other["scope"]}`' in mp_text, (other, mp_text)
        calls = Path($ARTIFACTS_DIR) / 'fixture-implement-calls'
        with calls.open('a') as log:
            print(scope, file=log)
        handoff = None
        if tomllib.loads(config.read_text()).get('template') == 'compound-engineering':
            handoff = dict(simplified_through=None, proof_tests=[], settled_decision_conflicts=[])
        if 'simplify fixture' in text:
            source.write_text(original)
            git add -- @(source)
        target.write_text('first')
        git add -- @(target)
        git commit -qm implement
        if 'reconcile fixture' in text:
            # First pass intentionally omits verification_evidence to exercise 1-shot impl_reconcile.
            return dict(status='complete', not_published=True, behavior_change=True,
                        verification='tests passed', verification_evidence=[],
                        skills=['fixture-worker 4.5.6'], handoff=handoff, blocker=None)
        if 'simplify fixture' in text:
            ev = [dict(
                target=scope,
                behavior_changed=True,
                existing_tests_inspected=[],
                tests_added_or_changed=[],
                tests_reused_unchanged=[],
                red_or_characterization=None,
                commands_run=[dict(command='python3 -m py_compile names.py', outcome='ok', status='passed')],
                exception_reason='fixture smoke module',
            )]
            return dict(status='complete', not_published=True, behavior_change=True,
                        verification='fixture', verification_evidence=ev,
                        skills=['fixture-worker 4.5.6'], handoff=handoff, blocker=None)
        return dict(status='complete', not_published=True, behavior_change=False,
                    verification='fixture', verification_evidence=[],
                    skills=['fixture-worker 4.5.6'], handoff=handoff, blocker=None)
    if node == 'impl_reconcile':
        assert 'reconcile fixture' in text, 'unexpected impl_reconcile dispatch'
        artifacts = Path($ARTIFACTS_DIR)
        prior = json.loads((artifacts / 'execute-plan-impl-reconcile.json').read_text())['prior_head']
        assert $(git rev-parse HEAD).strip() == prior
        assert 'Evidence-only reconciliation' in method and f'Keep prior_head ({prior})' in method, method
        if 'resume reconcile fixture' in text:
            with (artifacts / 'fixture-reconcile-calls').open('x') as calls:
                print(prior, file=calls)
        test_file = Path('test_names.py')
        test_file.write_text('from names import names\nassert names([{"active": True, "name": "a"}]) == ["a"]\n')
        git add -- @(test_file)
        git commit -qm 'add missing test in reconcile'
        assert !(python3 -B test_names.py).returncode == 0
        handoff = None
        if tomllib.loads(config.read_text()).get('template') == 'compound-engineering':
            handoff = dict(simplified_through=None, proof_tests=['test_names.py'], settled_decision_conflicts=[])
        ev = [dict(
            target=scope,
            behavior_changed=True,
            existing_tests_inspected=[],
            tests_added_or_changed=['test_names.py'],
            tests_reused_unchanged=[],
            red_or_characterization='added test_names.py against committed names.py',
            commands_run=[dict(command='python3 -B test_names.py', outcome='passed', status='passed')],
            exception_reason=None,
        )]
        return dict(status='complete', not_published=True, behavior_change=True,
                    verification='reconciled with test_names.py', verification_evidence=ev,
                    skills=['fixture-worker 4.5.6'], handoff=handoff, blocker=None)
    if node == 'simplify':
        assert 'CE simplify fixture' in text, 'unexpected simplify dispatch'
        assert source.read_text() == original
        source.write_text(refactored)
        git add -- @(source)
        git commit -qm simplify
        return dict(status='complete', not_published=True, changed=True, mode_used='single-pass',
                    summary='Simplified active name filtering', skills=['ce-simplify-code 1.2.3'], blocker=None)
    six_fixes = 'six fixes' in text and scope in ('U1', 'U1,U3')
    exhaust_final = 'exhaust final' in text and final
    final_three_fixes = 'final three fixes' in text and final
    done_target = target.exists() and target.read_text() == expected
    fix_count = 0 if (not (six_fixes or final_three_fixes) or not target.exists() or done_target) else len(target.read_text().splitlines()) - (1 if six_fixes else 0)
    needs_fix = not done_target
    if node == 'code_review':
        if 'resume reconcile fixture' in text:
            artifacts = Path($ARTIFACTS_DIR)
            assert (artifacts / 'fixture-implement-calls').read_text().splitlines() == ['U1']
            prior = (artifacts / 'fixture-reconcile-calls').read_text().strip()
            git merge-base --is-ancestor @(prior) HEAD
            assert 'test_names.py' in method and 'python3 -B test_names.py' in method, method
        if 'dirty fix fixture' in text and done_target:
            assert 'test_order.py' in method and 'fix ordering' in method, method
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
    if 'dirty fix fixture' in text:
        marker = Path($ARTIFACTS_DIR) / 'fixture-dirty-fix'
        if not marker.exists():
            assert needs_fix
            marker.write_text($(git rev-parse HEAD).strip())
            source.write_text(fixed_order)
            target.write_text(expected)
            return dict(complete=True, behavior_change=True, evidence='fix ordering', verification_evidence=[], blocker=None)
        assert $(git rev-parse HEAD).strip() == marker.read_text() and source.read_text() == fixed_order
        assert 'Evidence-only recovery mode' in method
        Path('test_order.py').write_text('from names import names\nassert names([dict(active=True, name=n) for n in "ab"]) == ["b", "a"]\n')
        python3 -B test_order.py
        entry = dict(target='fix ordering', behavior_changed=True, existing_tests_inspected=[],
                     tests_added_or_changed=['test_order.py'], tests_reused_unchanged=[], red_or_characterization=None,
                     commands_run=[dict(command='python3 -B test_order.py', outcome='passed', status='passed')], exception_reason=None)
        return dict(complete=True, behavior_change=True, evidence='fix ordering', verification_evidence=[entry], blocker=None)
    assert needs_fix, 'clean review should never invoke the fixer'
    if exhaust_final:
        previous = target.read_text() if target.exists() else ''
        target.write_text(previous + 'still missing integration\n')
    elif final_three_fixes and fix_count < 2:
        previous = target.read_text() if target.exists() else ''
        target.write_text(previous + f'integration fix {fix_count + 1}\n')
    elif six_fixes and fix_count < 5:
        target.write_text(target.read_text() + f'\nfix {fix_count + 1}')
    else:
        target.write_text(expected)
    return dict(complete=True, behavior_change=False, evidence='checked', verification_evidence=[], blocker=None)


def fake_turns(nodes):
    for node in nodes:
        if 'prompt' in node:
            prompt = node.pop('prompt')
            command = shlex.join([sys.executable, '-m', 'xonsh', '--no-rc', str(script), node['id']])
            method = {'code_review': '$review_method.output', 'fix_code': '$fix_method.output',
                      'impl_reconcile': '$impl_reconcile_method.output'}.get(node['id'])
            if method:
                assert method in prompt, (node['id'], prompt)
                command = f'method={method}\nprintf \'%s\' "$method" | ' + command
            node['bash'] = command
        elif node['id'] == 'implementation_route':
            # Seed a real suspended gate before routing. Archon must skip implement and join via resume_reconcile.
            seed = shlex.join([sys.executable, '-m', 'xonsh', '--no-rc', str(script), 'implement'])
            node['bash'] = ('if grep -q "resume reconcile fixture" "$INPUTS_PLAN"; then\n'
                            f'  {seed} | python3 "$INPUTS_HOME/scripts/execute_plan.py" impl-verified | grep -qx reconcile || exit 1\n'
                            'fi\n' + node['bash'])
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
    if 'dirty fix fixture' in content:
        env = __xonsh__.env.detype()
        failed = subprocess.run([sys.executable, driver, 'approve', str(plan), sha], env=env)
        assert failed.returncode
        marker, = Path($ARCHON_HOME).rglob('fixture-dirty-fix')
        blocker = json.loads((marker.parent / 'execute-plan-stage-blocker.json').read_text())
        assert blocker['category'] == 'missing_input' and blocker['evidence_only_recovery'], blocker
        ref, = $(git for-each-ref --contains @(sha) '--format=%(refname)' 'refs/heads/execute-plan/*').splitlines()
        cwd = Path($(git for-each-ref '--format=%(worktreepath)' @(ref)).strip())
        assert $(git -C @(cwd) rev-parse HEAD).strip() == marker.read_text()
        frozen = (cwd / source).read_bytes()
        assert b'reverse=True' in frozen and not (cwd / 'test_order.py').exists()
        pinned = Path($(git -C @(cwd) rev-parse --absolute-git-dir).strip()) / 'execute-plan-runtime'
        env.update(ARTIFACTS_DIR=str(marker.parent), INPUTS_REV=sha, INPUTS_HOME=str(pinned), INPUTS_PLAN=str(plan))
        subprocess.run([sys.executable, str(pinned / 'scripts/execute_plan.py'), 'resume-stage', '--from', 'fix'],
                       cwd=cwd, env=env, check=True)
        archon workflow resume @(marker.parent.name)
        assert (cwd / source).read_bytes() == frozen
        assert (marker.parent / 'fixture-implement-calls').read_text().splitlines() == ['U1']
        assert 'test_order.py' in $(git -C @(cwd) show @(f'HEAD:{journal}'))
    elif 'after clean commit' in content:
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
        receipt.update(missing_tasks=[], decisions=[], prerequisites=[], summary='fixture re-reviewed resolved decision',
                       external_review=None, role_routes=None, artifact_failure=None)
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
    if 'CE simplify fixture' in content:
        assert show(source) == refactored.strip()
        assert any(line.startswith('Simplify:') and 'applied' in line for line in log), log
        assert any(line.startswith('Implementation skills:') and 'fixture-worker 4.5.6' in line
                   and 'ce-simplify-code 1.2.3' in line for line in log), log
    else:
        assert 'Implementation skills: fixture-worker 4.5.6' in log
        if 'generic simplify fixture' in content:
            expected_source = fixed_order if 'dirty fix fixture' in content else original
            assert show(source) == expected_source.strip()
            assert any(line.startswith('Simplify:') and 'skipped' in line for line in log), log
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
        if ('interrupt ninth' in text and number == 9) or ('interrupt tenth' in text and number == 10):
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
        for path in (plan, config):
            path.parent.mkdir(parents=True, exist_ok=True)
        # An explicit plan directory, a built-in template and one verification rule.
        generic_config = ('plan_dir = "docs/dev/plans"\n'
                          '[[verify]]\npaths = ["*.md"]\nrun = ["git", "rev-parse", "--verify", "HEAD"]\n')
        config.write_text('template = "compound-engineering"\n' + generic_config)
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
        for i, case in enumerate(('exhaustion fixture', 'lost receipt', 'exhaustion fixture; interrupt tenth',
                                  'exhaustion fixture; interrupt ninth', 'before commit', 'acceptance fixture; replacement')):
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
        with config.open('a') as f:
            f.write('\n[plan_review]\nmax_iterations = 3\n[code_review]\nmax_iterations = 7\n[final_review]\nmax_iterations = 6\n')
        sixth = run_plan(home, '### U1. Six code-review fixes (six fixes)\n', 11, ['U1'], 0)
        sys.path.insert(0, str(skill / 'scripts'))
        import workflow_config as wc
        pinned_wf = Path($(git -C @(sixth) rev-parse --absolute-git-dir).strip()) / 'execute-plan-runtime/assets/.archon/workflows/execute-plan.yaml'
        pinned_text = pinned_wf.read_text()
        assert wc.read_workflow_max_iterations(pinned_text, 'review_plan') == 3
        assert wc.read_workflow_max_iterations(pinned_text, 'review_code') == 7
        assert wc.read_workflow_max_iterations(pinned_text, 'final_review') == 6
        assert $(git -C @(sixth) show @(f'HEAD:{journal}')).count('- needs fix') == 6
        assert len({first, second, third, fourth, fifth, sixth}) == 6

        config.write_text(generic_config)
        run_plan(home, '### U1. Filter active names (generic simplify fixture)\n', 6, ['U1'], 0)
        run_plan(home, '### U1. Filter active names (generic simplify fixture; dirty fix fixture)\n', 6, ['U1'], 0)
        reconciled_ws = run_plan(home, '### U1. Filter active names (generic simplify fixture; reconcile fixture)\n', 7, ['U1'], 0)
        assert $(git -C @(reconciled_ws) ls-files --error-unmatch test_names.py).strip() == 'test_names.py'
        assert 'Verification evidence:' in $(git -C @(reconciled_ws) show @(f'HEAD:{journal}'))
        run_plan(home, '### U1. Filter active names (generic simplify fixture; resume reconcile fixture)\n', 7, ['U1'], 0)
        git restore --source=main --staged --worktree -- @(config)
        run_plan(home, '### U1. Filter active names (CE simplify fixture)\n', 7, ['U1'], 0)

        # Exhausting code_review.max_iterations must stop without creating a clean receipt or advancing the module.
        with config.open('a') as f:
            f.write('\n[code_review]\nmax_iterations = 2\n')
        plan.write_text('### U1. Exhaust code review (six fixes)\n')
        git add .
        git commit -qm 'exhaust code review fixture'
        exhaust_sha = $(git rev-parse HEAD).strip()
        exhausted_run = subprocess.run([sys.executable, str(home / 'scripts' / 'execute_plan.py'),
                                        'approve', str(plan), exhaust_sha], env=__xonsh__.env.detype(),
                                       capture_output=True, text=True)
        assert exhausted_run.returncode, exhausted_run
        exhaust_ref, = $(git for-each-ref --contains @(exhaust_sha) '--format=%(refname:short)' 'refs/heads/execute-plan/*').splitlines()
        exhaust_ws = Path($(git for-each-ref '--format=%(worktreepath)' @(f'refs/heads/{exhaust_ref}')).strip()).resolve()
        exhaust_log = $(git -C @(exhaust_ws) show @(f'HEAD:{journal}'))
        assert exhaust_log.count('- needs fix') == 2 and 'No findings.' not in exhaust_log, exhaust_log
        exhaust_modules = $(git -C @(exhaust_ws) show @(f'HEAD:{plan.with_name("example-plan-modules.md")}') )
        assert '- Status: Completed' not in exhaust_modules and '- Status: Pending' in exhaust_modules, exhaust_modules
        print('PASS: code_review exhaustion at max_iterations=2 stopped without clean receipt or module advance')

        # Omitting [final_review] inherits [code_review].max_iterations = 2 on multi-module plans and stops final_review on exhaustion.
        plan.write_text('### U1. API\n### U2. Migration\n### U3. Final exhaust (exhaust final)\n')
        git add .
        git commit -qm 'exhaust inherited final review fixture'
        final_exhaust_sha = $(git rev-parse HEAD).strip()
        final_exhaust_run = subprocess.run([sys.executable, str(home / 'scripts' / 'execute_plan.py'),
                                            'approve', str(plan), final_exhaust_sha], env=__xonsh__.env.detype(),
                                           capture_output=True, text=True)
        assert final_exhaust_run.returncode, final_exhaust_run
        final_ref, = $(git for-each-ref --contains @(final_exhaust_sha) '--format=%(refname:short)' 'refs/heads/execute-plan/*').splitlines()
        final_ws = Path($(git for-each-ref '--format=%(worktreepath)' @(f'refs/heads/{final_ref}')).strip()).resolve()
        final_pinned = (Path($(git -C @(final_ws) rev-parse --absolute-git-dir).strip()) / 'execute-plan-runtime/assets/.archon/workflows/execute-plan.yaml').read_text()
        assert wc.read_workflow_max_iterations(final_pinned, 'review_code') == 2
        assert wc.read_workflow_max_iterations(final_pinned, 'final_review') == 2
        final_log = $(git -C @(final_ws) show @(f'HEAD:{journal}'))
        assert sum(line.startswith('## final-plan @') for line in final_log.splitlines()) == 2, final_log
        assert final_log.count('- missing integration') == 2 and final_log.count('No findings.') == 2, final_log
        final_modules = $(git -C @(final_ws) show @(f'HEAD:{plan.with_name("example-plan-modules.md")}') )
        assert final_modules.count('- Status: Completed') == 2 and '- Status: Passed' not in final_modules, final_modules
        assert '- Whole-plan acceptance: Pending' in final_modules, final_modules
        print('PASS: final_review inherited max_iterations=2 and stopped without passing whole-plan acceptance')

        # Explicit continuation after code_review exhaustion:
        # 5-round U1 exhausts -> +1 round (re-exhausts at 6 without advancing, rejects duplicate) -> +14 rounds (round 7 clean -> closes U1 -> runs U2 -> final_review -> completes).
        git restore --source=main --staged --worktree -- @(config)
        with config.open('a') as f:
            f.write('\n[code_review]\nmax_iterations = 5\n[final_review]\nmax_iterations = 2\n')
        plan.write_text('### U1. Continue module (six fixes)\n### U2. Next module\n### U3. Final case (final three fixes)\n')
        git add .
        git commit -qm 'continuation multi-module fixture'
        cont_sha = $(git rev-parse HEAD).strip()
        cont_env = __xonsh__.env.detype()
        cont_env['ARCHON_HOME'] = str(Path(tmp) / 'continuation-archon')
        installed_driver = str(home / 'scripts' / 'execute_plan.py')
        cont_p1 = subprocess.run([sys.executable, installed_driver, 'approve', str(plan), cont_sha],
                                 env=cont_env, capture_output=True, text=True)
        assert cont_p1.returncode, cont_p1
        cont_ref, = $(git for-each-ref --contains @(cont_sha) '--format=%(refname:short)' 'refs/heads/execute-plan/*').splitlines()
        cont_ws = Path($(git for-each-ref '--format=%(worktreepath)' @(f'refs/heads/{cont_ref}')).strip()).resolve()
        parent_run_dir, = (Path(cont_env['ARCHON_HOME']).rglob('execute-plan-run.json'))
        parent_run_id = json.loads(parent_run_dir.read_text())['run_id']
        parent_gitdir = Path($(git -C @(cont_ws) rev-parse --absolute-git-dir).strip())
        parent_wf_before = (parent_gitdir / 'execute-plan-runtime/assets/.archon/workflows/execute-plan.yaml').read_text()
        parent_head = $(git -C @(cont_ws) rev-parse HEAD).strip()

        # Round 6 with +1 round still finds issue #6, commits fix #6, and re-exhausts without advancing U1.
        ctx1 = json.loads(subprocess.check_output(
            [sys.executable, installed_driver, 'continue-review-context', '--run', parent_run_id, '--add-rounds', '1'],
            cwd=str(cont_ws), env=cont_env, text=True))
        assert (ctx1['scope'], ctx1['used_rounds'], ctx1['additional_rounds'], ctx1['new_total_budget'], ctx1['head']) == ('U1,U3', 5, 1, 6, parent_head), ctx1
        cont_p2 = subprocess.run(
            [sys.executable, installed_driver, 'continue-review', '--run', parent_run_id, '--add-rounds', '1',
             '--context', ctx1['token'], '--reason', 'add 1 round to test re-exhaustion'],
            cwd=str(cont_ws), env=cont_env, capture_output=True, text=True)
        assert cont_p2.returncode, cont_p2
        assert (parent_gitdir / 'execute-plan-runtime/assets/.archon/workflows/execute-plan.yaml').read_text() == parent_wf_before
        dup_p = subprocess.run(
            [sys.executable, installed_driver, 'continue-review', '--run', parent_run_id, '--add-rounds', '1',
             '--context', ctx1['token'], '--reason', 'duplicate must fail'],
            cwd=str(cont_ws), env=cont_env, capture_output=True, text=True)
        assert dup_p.returncode and 'already has a continuation' in dup_p.stderr, dup_p
        assert '- Status: Completed' not in $(git -C @(cont_ws) show @(f'HEAD:{plan.with_name("example-plan-modules.md")}') )

        # Chain +14 rounds from child1 -> round 7 clean -> closes U1 -> implements & reviews U2 -> final_review exhausts at 2!
        child1_markers = [p for p in Path(cont_env['ARCHON_HOME']).rglob('execute-plan-run.json')
                          if json.loads(p.read_text())['run_id'] != parent_run_id]
        assert len(child1_markers) == 1, child1_markers
        child1_id = json.loads(child1_markers[0].read_text())['run_id']
        assert not (child1_markers[0].parent / 'fixture-implement-calls').exists(), 'continuation must not re-run implement'
        ctx2 = json.loads(subprocess.check_output(
            [sys.executable, installed_driver, 'continue-review-context', '--run', child1_id, '--add-rounds', '14'],
            cwd=str(cont_ws), env=cont_env, text=True))
        assert (ctx2['root_run_id'], ctx2['used_rounds'], ctx2['additional_rounds'], ctx2['new_total_budget']) == (parent_run_id, 6, 14, 20), ctx2
        cont_p3 = subprocess.run(
            [sys.executable, installed_driver, 'continue-review', '--run', child1_id, '--add-rounds', '14',
             '--context', ctx2['token'], '--reason', 'reach 20 total rounds for U1'],
            cwd=str(cont_ws), env=cont_env, capture_output=True, text=True)
        assert cont_p3.returncode, cont_p3  # Stops at final_review max_iterations=2 (final three fixes needs 3 fixes -> 4 rounds)
        child2_markers = [p for p in Path(cont_env['ARCHON_HOME']).rglob('execute-plan-run.json')
                          if json.loads(p.read_text())['run_id'] not in (parent_run_id, child1_id)]
        assert len(child2_markers) == 1, child2_markers
        child2_id = json.loads(child2_markers[0].read_text())['run_id']
        assert (child2_markers[0].parent / 'fixture-implement-calls').read_text().splitlines() == ['U2'], 'must implement only U2, never re-implement U1'

        # Continue exhausted final_review (+3 rounds) -> round 3 fixes to joined, round 4 clean -> completes!
        ctx3 = json.loads(subprocess.check_output(
            [sys.executable, installed_driver, 'continue-review-context', '--run', child2_id, '--add-rounds', '3'],
            cwd=str(cont_ws), env=cont_env, text=True))
        assert (ctx3['target_kind'], ctx3['scope'], ctx3['root_run_id'], ctx3['used_rounds'], ctx3['new_total_budget']) == ('final', 'final-plan', parent_run_id, 2, 5), ctx3
        subprocess.run(
            [sys.executable, installed_driver, 'continue-review', '--run', child2_id, '--add-rounds', '3',
             '--context', ctx3['token'], '--reason', 'continue final integration review'],
            cwd=str(cont_ws), env=cont_env, check=True)
        cont_log = $(git -C @(cont_ws) show @(f'HEAD:{journal}'))
        assert cont_log.count('- needs fix') == 7, cont_log  # 6 for U1 + 1 for U2
        assert cont_log.count('- missing integration') == 3, cont_log
        assert cont_log.count('No findings.') == 3, cont_log  # U1 + U2 + final-plan
        cont_modules = $(git -C @(cont_ws) show @(f'HEAD:{plan.with_name("example-plan-modules.md")}') )
        assert cont_modules.count('- Status: Completed') == 2 and '- Whole-plan acceptance: Passed' in cont_modules, cont_modules
        print('PASS: explicit continuation across module re-exhaustion, chained rounds, U2 advance, and final_review exhaustion')

        git restore --source=main --staged --worktree -- @(config)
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
