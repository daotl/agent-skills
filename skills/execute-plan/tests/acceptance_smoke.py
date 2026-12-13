"""Real-Archon human acceptance scenario; invoked by smoke.xsh in its disposable repo."""
from functools import partial
import json
from pathlib import Path
import subprocess
import sys


def command(*args, env, cwd=None, ok=True, stdin=None):
    p = subprocess.run(args, cwd=cwd, env=env, text=True, input=stdin, capture_output=True, timeout=180)
    assert (p.returncode == 0) == ok, (args, p.returncode, p.stdout[-3000:], p.stderr[-3000:])
    return p.stdout.strip() if ok else (p.stdout + p.stderr).strip()


def run_accepted(home, plan, env, case, plan_limit=10):
    call = partial(command, env=env)
    replacement = 'replacement' in case
    uncommitted = replacement or case in ('lost receipt', 'before commit')
    penultimate = 'interrupt ninth' in case
    interrupt_final = 'interrupt tenth' in case
    plan.write_text(f'### U1. Small standalone change ({case})\n')
    call('git', 'add', str(plan))
    call('git', 'commit', '-qm', case)
    base = call('git', 'rev-parse', 'HEAD')
    stop = call(sys.executable, home / 'scripts/execute_plan.py', 'approve', str(plan), base, ok=False)
    checkpoint = 'plan-start' if uncommitted else 'plan-commit'
    files = list(Path(env['ARCHON_HOME']).rglob(f'execute-plan-{checkpoint}.json'))
    assert len(files) == 1, stop[-3000:]
    artifacts = files[0].parent
    run_id = artifacts.name
    workspace, = call('git', 'for-each-ref', '--contains', base, '--format=%(worktreepath)',
                      'refs/heads/execute-plan/*').splitlines()
    def git(*args):
        return call('git', *args, cwd=workspace)
    def status():
        return json.loads(call('archon', 'workflow', 'get', run_id, '--verbose', '--json', cwd=workspace))
    expected = 0 if uncommitted else plan_limit - 1 if penultimate else plan_limit
    assert int(git('rev-list', '--count', f'{base}..HEAD')) == expected
    stopped_head = git('rev-parse', 'HEAD')
    draft = git('hash-object', str(plan))
    driver = Path(git('rev-parse', '--absolute-git-dir')) / 'execute-plan-runtime/scripts/execute_plan.py'
    if not replacement and (uncommitted or penultimate or interrupt_final):
        node = 'plan_review' if case == 'lost receipt' else 'plan_commit'
        assert status()['terminal_record']['first_failed_node'] == 'review_plan.' + node
        call('archon', 'workflow', 'resume', run_id, cwd=workspace, ok=False)
        if penultimate:
            assert git('rev-parse', 'HEAD^') == stopped_head
            stopped_head = git('rev-parse', 'HEAD')
            draft = git('hash-object', str(plan))
            assert git('show', f'HEAD:{plan}').splitlines().count('incremental clarification') == plan_limit
        else:
            assert git('rev-parse', 'HEAD') == stopped_head and git('hash-object', str(plan)) == draft
    run = status()
    failed = [node for node in run['terminal_record']['nodes'] if node['state'] == 'failed']
    gate = 'plan_receipt' if replacement else 'plan_sha' if uncommitted else 'plan_result'
    assert {n['node_id'] for n in failed} == {'review_plan', 'review_plan.' + gate}, failed
    if uncommitted:
        receipt = json.loads((artifacts / 'execute-plan-recovery.json').read_text())['report']
        if not replacement:
            assert (Path(workspace) / plan).read_text().endswith('clarified\n')
        if case == 'lost receipt':
            assert receipt is None
            reason = 'I inspected the interrupted draft and accept it without a review receipt.'
        elif case == 'before commit':
            assert receipt == json.loads(files[0].read_text())['report'] and receipt['findings'] == ['ambiguous']
            reason = 'I inspected the clarification and accept the draft interrupted before commit.'
        else:
            # A supplied clean plan review must never satisfy the subsequent code review.
            recover = partial(command, sys.executable, driver, cwd=workspace,
                              env=dict(env, ARTIFACTS_DIR=str(artifacts), INPUTS_REV=base))
            clean = dict(receipt, coverage_complete=True, findings=[], blockers=[], missing_tasks=[],
                         summary='fixture re-reviewed clarification')
            recover('supply-review', recover('recovery-context'), stdin=json.dumps(clean))
            reason = 'I accept the clarified default after inspecting the replacement review.'
    else:
        assert draft == git('rev-parse', f'{stopped_head}:{plan}')
        assert any(f'plan review exhausted: {plan_limit} committed findings rounds' in n.get('error', '') for n in failed), failed
        if interrupt_final:
            assert any(n['node_id'] == 'review_plan.plan_route' and n.get('output') == 'exhausted'
                       for r in run['loop_rounds'] for n in r['nodes'])
        reason = 'I accept the final corrected draft without a clean review.'
    try:
        ctx = json.loads(call(sys.executable, driver, 'acceptance-context', '--run', run_id, cwd=workspace))
    except AssertionError as exc:
        raise AssertionError((exc, failed, run['terminal_record']['artifacts']['root'])) from exc
    if uncommitted:
        assert ctx['review']['report'] == receipt
        if case == 'lost receipt':
            assert 'no review receipt' in ctx['review']['origin']
    call(sys.executable, driver, 'accept-plan', '--run', run_id, '--context', ctx['token'], '--reason', reason, cwd=workspace)
    call('archon', 'workflow', 'resume', run_id, cwd=workspace)
    partition = json.loads((artifacts / 'execute-plan-partition.json').read_text())
    accepted = partition['reviewed_sha']
    assert git('rev-parse', accepted + '^') == stopped_head
    assert git('rev-parse', f'{accepted}:{plan}') == draft
    log = git('show', f'{accepted}:{plan.with_name(plan.stem + "-review.md")}')
    assert sum(line.startswith('## ') for line in log.splitlines()) == (1 if uncommitted else plan_limit + 1)
    record = json.loads(log.splitlines()[-1])
    assert record['reason'] == reason and record['context'] == ctx
    assert record['authorized_by'] == record['executed_by'] == record['execution'] == 'direct-human'
    if replacement:
        assert json.loads((artifacts / 'execute-plan-replacement.json').read_text())['report'] == clean
    assert git('show', 'HEAD:U1.md') == 'fixed'
    code_log = git('show', f'HEAD:{plan.with_name("example-code-review.md")}').splitlines()
    assert sum(line.startswith('## U1 @ ') for line in code_log) == 2, code_log
    assert code_log.count('- needs fix') == code_log.count('No findings.') == 1, code_log
    print(f'PASS: {run_id}: {case} resumed with acceptance {accepted[:12]}, U1 fixed and reviewed twice')


def run_startup(home, plan, env):
    call = partial(command, env=env)
    plan.write_text('### U1. Small standalone change (startup acceptance fixture)\n')
    call('git', 'add', str(plan))
    call('git', 'commit', '-qm', 'Startup acceptance')
    base = call('git', 'rev-parse', 'HEAD')
    call(sys.executable, home / 'scripts/execute_plan.py', 'approve', str(plan), base,
         '--accept-plan', '--reason', '已审阅，无需自动计划审查', '--authorized-by', 'Owner', '--executed-by', 'Agent')
    decision, = Path(env['ARCHON_HOME']).rglob('execute-plan-acceptance.json')
    record = json.loads(decision.read_text())
    ctx = record['context']
    assert ctx['review_rounds'] == 0 and ctx['review']['report'] is None and ctx['review']['reviewed_sha'] is None
    assert record['execution'] == 'on-behalf' and record['authorized_by'] == 'Owner' and record['executed_by'] == 'Agent'
    assert not (decision.parent / 'fixture-review-calls').exists()
    assert not (decision.parent / 'execute-plan-plan-round.json').exists()
    def git(*args):
        return call('git', *args, cwd=ctx['workspace'])
    log = git('show', f'HEAD:{plan.with_name(plan.stem + "-review.md")}')
    assert json.loads(log.splitlines()[-1]) == record and 'accepted_by_human' in log
    assert git('diff', base, 'HEAD', '--', str(plan)) == '' and git('show', 'HEAD:U1.md') == 'fixed'
    assert git('show', f'HEAD:{plan.with_name("example-code-review.md")}').count('## U1 @ ') == 2
    print('PASS: startup acceptance with zero plan reviews, U1 fixed and reviewed twice')


def run_acceptance(home, plan, config, env):
    run = partial(command, env=env)

    # The configured check leaves its evidence outside Git, then deliberately fails.
    with config.open('a') as f:
        check = ['sh', '-c', 'touch "$ARTIFACTS_DIR/fixture-verification-failed"; exit 37']
        print('\n[[verify]]\npaths = ["U1.md"]\nrun = ' + json.dumps(check), file=f)
    plan.write_text('### U1. Small standalone change (acceptance fixture)\n')
    run('git', 'add', str(config), str(plan))
    run('git', 'commit', '-qm', 'Acceptance fixture')
    base = run('git', 'rev-parse', 'HEAD')
    entry = home / 'scripts/execute_plan.py'
    run(sys.executable, entry, 'approve', str(plan), base, ok=False)
    calls, = Path(env['ARCHON_HOME']).rglob('fixture-review-calls')
    artifacts, run_id = calls.parent, calls.parent.name
    branch, = run('git', 'for-each-ref', '--contains', base, '--format=%(refname:short)',
                  'refs/heads/execute-plan/*').splitlines()
    workspace = Path(run('git', 'for-each-ref', '--format=%(worktreepath)', f'refs/heads/{branch}')).resolve()
    assert workspace != Path.cwd().resolve()
    def git(*args):
        return run('git', *args, cwd=workspace)
    driver = Path(git('rev-parse', '--absolute-git-dir')) / 'execute-plan-runtime/scripts/execute_plan.py'
    def cli(command, *args, ok=True):
        return run(sys.executable, driver, command, '--run', run_id, *args, cwd=workspace, ok=ok)
    def resume():
        return run('archon', 'workflow', 'resume', run_id, cwd=workspace, ok=False)
    def artifact(name):
        return json.loads((artifacts / f'execute-plan-{name}.json').read_text())

    draft = (workspace / plan).read_bytes()
    assert draft.endswith(b'clarified despite missing cross-review\n') and git('rev-parse', 'HEAD') == base
    receipt = artifact('recovery')['report']
    assert receipt['coverage_complete'] is False and receipt['blockers'] == ['cross-review timed out']
    context = json.loads(cli('acceptance-context'))
    assert context['review']['report'] == receipt
    reason = 'Release owner reviewed the clarified default; independent review can wait.'
    actors = ['--authorized-by', 'Release owner', '--executed-by', 'Fixture agent']
    decision = ['--context', context['token'], '--reason', reason, *actors]
    cli('accept-plan', *decision)
    status = json.loads(cli('acceptance-context'))
    assert 'token' not in status and status['matches'] and status['decision']['context'] == context
    assert status['decision']['executed_by'] == 'Fixture agent'
    assert git('rev-parse', 'HEAD') == base and (workspace / plan).read_bytes() == draft
    (artifacts / 'fixture-interrupt-decision').touch()
    resume()
    assert (artifacts / 'fixture-stopped-decision').is_file() and git('rev-parse', 'HEAD') == base
    (artifacts / 'fixture-interrupt-result').touch()
    resume()
    assert (artifacts / 'fixture-stopped-result').is_file()
    accepted = git('rev-parse', 'HEAD')
    assert git('rev-parse', 'HEAD^') == base
    log = plan.with_name(plan.stem + '-review.md')
    audit = git('show', f'HEAD:{log}')
    assert git('log', '-1', '--format=%s') == 'plan review (plan): accepted_by_human'
    assert audit.splitlines().count(f'## plan @ {base} — accepted_by_human') == 1, audit
    assert sum(line.startswith('## ') for line in audit.splitlines()) == 1, audit
    record = json.loads(audit.splitlines()[-1])
    assert record['context'] == context and record['context']['review']['report'] == receipt
    assert (record['reason'], record['authorized_by'], record['executed_by'], record['execution']) == (
        reason, 'Release owner', 'Fixture agent', 'on-behalf')
    assert 'No findings.' not in audit
    assert subprocess.check_output(['git', 'cat-file', 'blob', f'HEAD:{plan}'], cwd=workspace, env=env) == draft
    resume()
    assert (artifacts / 'fixture-verification-failed').is_file()
    assert artifact('partition')['reviewed_sha'] == accepted
    partition_sha = artifact('partition')['partition_sha']
    assert artifact('scope')['base'] == partition_sha and git('rev-parse', partition_sha + '^') == accepted
    assert git('rev-parse', 'HEAD^') == partition_sha and git('show', f'HEAD:{log}') == audit
    modules_doc = git('show', f'HEAD:{plan.with_name(plan.stem + "-modules.md")}')
    assert f'- Plan commit: `{accepted}`' in modules_doc and f'- Archon run: `{run_id}`' in modules_doc and '- Status: Pending' in modules_doc
    assert git('branch', '--show-current') == branch and Path(git('rev-parse', '--show-toplevel')).resolve() == workspace
    assert calls.read_text().splitlines() == ['plan_review']
    assert not (artifacts / 'execute-plan-verified.json').exists()
    head = git('rev-parse', 'HEAD')
    for denial in [cli('acceptance-context', ok=False), cli('accept-plan', *decision, ok=False)]:
        assert 'not stopped at an eligible plan-review' in denial, denial
    assert git('rev-parse', 'HEAD') == head and not git('status', '--porcelain')
    print(f'PASS: {run_id}: one human acceptance commit {accepted[:12]}, two interruptions, '
          'no reviewer rerun, configured module check failed and acceptance was refused')
