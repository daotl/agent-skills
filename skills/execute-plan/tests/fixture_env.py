"""Disposable Git/Archon settings shared by the unittest and xonsh fixtures."""
import os


def isolate_fixture_env(env):
    # A hook may export an absolute index, git dir, config or object store. Never use
    # the caller's Git state, even for the first git init in an otherwise empty cwd.
    for key in list(env):
        if key.startswith('GIT_'):
            del env[key]
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='file',
               DATABASE_URL='', ARCHON_TELEMETRY_DISABLED='1')


def check_fixture_fix(d, reviewed, report, evidence='fixture edit checked'):
    """Validate synthetic fixture edits with the real check-fix gate."""
    if not d.file_for('fix-receipt').exists():
        # Legacy fixtures enter after review_action with edits already present.
        ctx = d.load('scope')
        d.store('fix-receipt', dict(scope=ctx['scope'], base=ctx['base'], sha=reviewed, report=report))
    return d.check_fix(reviewed, fixture_fix_receipt(d, evidence))


def fixture_fix_receipt(d, evidence):
    paths = sorted(d.dirty())
    entry = dict(target='fixture edits', behavior_changed=False, existing_tests_inspected=[],
                 tests_added_or_changed=[], tests_reused_unchanged=[], red_or_characterization=None,
                 commands_run=[dict(command='git diff --name-only and git ls-files', outcome=f'{len(paths)} paths', status='passed')],
                 exception_reason='synthetic Git fixture files without application behavior')
    return dict(complete=True, evidence=evidence, behavior_change=False, verification_evidence=[entry], blocker=None)


def finish_code(d, reviewed, report, evidence='fixture edit checked'):
    checked = check_fixture_fix(d, reviewed, report, evidence) if report['findings'] else None
    return d.finish('code', reviewed, report, checked)
