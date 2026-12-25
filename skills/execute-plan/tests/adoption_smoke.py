"""Real Archon and Git; replace all model nodes with local synthetic receipts."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import yaml

skill = Path(__file__).resolve().parents[1]

with tempfile.TemporaryDirectory(prefix='synthetic-execute-plan-adoption-') as tmp:
    top = Path(tmp).resolve()
    repo = top / 'repo'
    repo.mkdir()
    tool_home = top / 'current-driver'
    shutil.copytree(skill, tool_home, ignore=shutil.ignore_patterns('__pycache__'))
    archon = top / 'archon'
    archon.mkdir()
    (archon / 'config.yaml').write_text('defaultAssistant: opencode\n')
    env = dict(os.environ, ARCHON_HOME=str(archon), DATABASE_URL='', ARCHON_TELEMETRY_DISABLED='1')
    fixture = tool_home / 'scripts' / 'fake_adoption_turn.py'
    fixture.write_text('''import json, os, subprocess, sys
from pathlib import Path
stage = sys.argv[1]
art = Path(os.environ['ARTIFACTS_DIR'])
with (art / 'fixture-calls').open('a') as f:
    print(stage, file=f)

def report(clean):
    return dict(coverage_complete=clean, findings=[], blockers=[] if clean else ['incomplete fixture'],
                summary='fixture receipt', skills=[], missing_tasks=[], decisions=[], prerequisites=[],
                external_review=None, role_routes=None, artifact_failure=None)

if stage == 'size_modules':
    result = dict(modules=[dict(refs=['U1'], reason='single check', acceptance='inspect delivery')])
elif stage == 'implement':
    Path('delivery.md').write_text('delivered\\n')
    subprocess.run(['git', 'add', 'delivery.md'], check=True)
    subprocess.run(['git', 'commit', '-qm', 'deliver module'], check=True)
    result = dict(status='complete', not_published=True, behavior_change=False,
                  verification='non-code fixture', verification_evidence=[], skills=[], handoff=None, blocker=None)
elif stage == 'adoption_evidence':
    assert Path('delivery.md').read_text() == 'delivered elsewhere\\n'
    result = dict(status='complete', not_published=True, behavior_change=False,
                  verification='observed current delivery', verification_evidence=[], skills=[], blocker=None,
                  handoff=dict(simplified_through=None, settled_decision_conflicts=[],
                               proof_tests=['crates/fixture/src/lib.rs::tests::unit']))
elif stage == 'code_review':
    result = report(bool(os.getenv('INPUTS_ADOPTION')))
else:
    raise AssertionError(stage)
print(json.dumps(result))
''')
    legacy_home = top / 'legacy-driver'
    workflow = tool_home / 'assets/.archon/workflows/execute-plan.yaml'
    y = yaml.safe_load(workflow.read_text())
    def replace(nodes):
        for n in nodes:
            if 'loop_group' in n:
                replace(n['loop_group']['nodes'])
            if 'prompt' in n:
                del n['prompt']
                n.pop('output_format', None)
                n['bash'] = f'python3 "$INPUTS_HOME/scripts/fake_adoption_turn.py" {n["id"]}'
    replace(y['nodes'])
    workflow.write_text(yaml.safe_dump(y, sort_keys=False))
    # Fixture models the pinned 0.11.2 driver's handoff rejection. Only the installed
    # driver may be upgraded; the stopped run must resume using its untouched snapshot.
    shutil.copytree(tool_home, legacy_home)
    legacy_gate = legacy_home / 'scripts' / 'adoption_evidence.py'
    legacy_source = legacy_gate.read_text()
    gate_entry = 'def _validate_evidence_receipt(d, ctx, audit, raw_receipt):\n'
    assert legacy_source.count(gate_entry) == 1
    legacy_gate.write_text(legacy_source.replace(gate_entry, gate_entry +
        '    if "::tests::unit" in raw_receipt:\n'
        '        raise ve.EvidenceValidationError(["proof_tests must name existing non-symlink files"])\n'))
    def run(*args, cwd=repo, check=True):
        proc = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True, timeout=180)
        if check and proc.returncode:
            raise RuntimeError(f'{args}: {proc.returncode}\n{proc.stdout}\n{proc.stderr}')
        return proc
    def git(*args, cwd=repo):
        return run('git', *args, cwd=cwd).stdout.strip()
    driver = (sys.executable, str(tool_home / 'scripts/execute_plan.py'))
    legacy = (sys.executable, str(legacy_home / 'scripts/execute_plan.py'))
    git('init','-qb','main')
    git('config','user.name','Fixture')
    git('config','user.email','fixture@example.invalid')
    git('remote','add','origin','git@github.com:fixture/execute-plan-adoption-test.git')
    plan = 'docs/plans/synthetic-plan.md'
    (repo / plan).parent.mkdir(parents=True)
    (repo / plan).write_text('### U1. Delivered notes\n')
    unit_test = repo / 'crates/fixture/src/lib.rs'
    unit_test.parent.mkdir(parents=True)
    unit_test.write_text('#[cfg(test)]\nmod tests { #[test] fn unit() {} }\n')
    git('add',plan, str(unit_test.relative_to(repo)))
    git('commit','-qm','approve fixture')
    rev = git('rev-parse','HEAD')
    original = run(*driver, 'approve', plan, rev, '--accept-plan', '--reason', 'fixture startup acceptance', check=False)
    assert original.returncode, original.stdout
    marker, = archon.rglob('execute-plan-run.json')
    old = json.loads(marker.read_text())
    assert 'incomplete fixture' in (marker.parent / 'execute-plan-recovery.json').read_text()
    old_evidence = {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in marker.parent.glob('execute-plan-*') if p.is_file()}
    target = top / 'destination'
    old_head = git('rev-parse','HEAD', cwd=old['workspace'])
    git('worktree','add','-qb','destination',str(target),old_head)
    (target / 'delivery.md').write_text('delivered elsewhere\n')
    git('add','delivery.md',cwd=target)
    git('commit','-qm','external adjustment to U1',cwd=target)
    target_head = git('rev-parse','HEAD',cwd=target)
    ctx = json.loads(run(*legacy, 'adopt-context', '--from-run', old['run_id'], '--to','U1:review',
                         '--reason','synthetic adoption',cwd=target).stdout)
    assert ctx['available'] and ctx['token'] and ctx['next_stage'] == 'U1:verify', ctx
    assert ctx['active']['imports'] == [target_head], ctx
    adopted = json.loads(run(*legacy, 'approve', plan, target_head, '--adopt', ctx['token'],
                             '--reason','synthetic adoption',cwd=target).stdout)
    run_id, worktree = adopted['run_id'], adopted['workspace']
    run('archon','workflow','wait',run_id,'--json',cwd=worktree,check=False)
    stopped = json.loads(run('archon','workflow','get',run_id,'--json','--verbose',cwd=worktree).stdout)
    assert stopped['terminal_record']['first_failed_node'] == 'adoption_verified', stopped['terminal_record']
    new_marker, = [p for p in archon.rglob('execute-plan-run.json') if p.parent.name == run_id]
    audit = git('rev-parse', 'HEAD', cwd=worktree)
    assert git('rev-list', '--count', f'{target_head}..{audit}', cwd=worktree) == '1'
    assert (new_marker.parent / 'fixture-calls').read_text().splitlines() == ['adoption_evidence']
    pinned = Path(stopped['metadata']['inputs']['home']) / 'scripts/adoption_evidence.py'
    pinned_source = pinned.read_bytes()
    result = json.loads(run(*driver, 'resume-stage', '--from', 'adoption_verified', '--run', run_id, cwd=worktree).stdout)
    assert result['run_id'] == run_id and result['audit'] == audit, result
    wait = run('archon','workflow','wait',run_id,'--json',cwd=worktree)
    child = json.loads(run('archon','workflow','get',run_id,'--json','--verbose',cwd=worktree).stdout)
    assert child['status'] == 'completed', (child.get('terminal_record') or {}, wait.stdout)
    assert pinned.read_bytes() == pinned_source
    log = git('log', '--format=%s', f'{target_head}..HEAD', cwd=worktree).splitlines()
    assert sum(subject.startswith('execute-plan: adopt') for subject in log) == 1, log
    calls = (new_marker.parent / 'fixture-calls').read_text().splitlines()
    assert calls == ['adoption_evidence','code_review'], calls
    assert git('rev-parse','HEAD',cwd=old['workspace']) == old_head
    assert old_evidence == {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in marker.parent.glob('execute-plan-*') if p.is_file()}
    assert json.loads(run(*legacy, 'approve', plan, target_head, '--adopt', ctx['token'],
                          '--reason','synthetic adoption',cwd=target).stdout)['run_id'] == run_id
    print('PASS: real Archon and Git, synthetic agents; one child, evidence then fresh review, no sizing or implementation; old run unchanged')

    later = top / 'next-destination'
    child_head = git('rev-parse', 'HEAD', cwd=adopted['workspace'])
    git('worktree', 'add', '-qb', 'next-destination', str(later), child_head)
    preview = json.loads(run(*driver, 'adopt-context', '--from-run', adopted['run_id'],
                             '--to', 'U1:clean', cwd=later).stdout)
    assert preview['available'] and preview['final_clean'], preview
    print('PASS: subsequent read-only adoption accepts the newly audited source')
