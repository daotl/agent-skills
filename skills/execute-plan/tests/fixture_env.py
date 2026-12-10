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
