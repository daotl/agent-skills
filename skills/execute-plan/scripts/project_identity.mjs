// Read-only approval preflight. Match Archon v0.18's registrationRemotes and remoteIdentity
// using the same YAML and WHATWG URL parsers, without contacting a remote or modifying a registry.
import { spawnSync } from 'node:child_process';
import { readFileSync, realpathSync, statSync } from 'node:fs';
import { isAbsolute, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

function git(cwd, args, optional = false) {
  const result = spawnSync('git', ['-C', cwd, ...args], { encoding: 'utf8' });
  if (result.error) throw result.error;
  if (result.status === 0) return result.stdout.trimEnd();
  if (optional) return null;
  throw new Error(`cannot resolve Git ${args[0]} in ${cwd}`);
}

export function remoteIdentity(url, cwd) {
  if (url === null) return null;
  url = url.trim();
  if (url.startsWith('file:')) url = fileURLToPath(url);
  if (isAbsolute(url) || (!/^[a-z][a-z\d+.-]*:\/\//i.test(url) && !/^[^/]+:/.test(url))) {
    const path = resolve(cwd, url);
    const stat = statSync(path, { throwIfNoEntry: false });
    if (!stat) return `file:${path}`;
    const common = stat.isDirectory() && git(path, ['rev-parse', '--path-format=absolute', '--git-common-dir'], true);
    return `file:${realpathSync(common || path)}`;
  }
  const cleaned = url.replace(/\/+$/, '').replace(/\.git$/, '');
  const scp = !cleaned.includes('://') && /^(?:[^@/:]+@)?([^:/]+):(.+)$/.exec(cleaned);
  const parsed = scp ? null : URL.parse(cleaned);
  if (!scp && !parsed) throw new Error(`cannot verify the remote URL in ${cwd}`);
  const host = (scp ? scp[1] : parsed.host).toLowerCase();
  const path = scp ? scp[2] : parsed.pathname.replace(/^\//, '');
  return `${host}/${host === 'github.com' ? path.toLowerCase() : path}`;
}

function approvedConfig(cwd, rev) {
  // Never follow a symlink into an unapproved file. A missing entry means Archon's default.
  for (const [path, mode] of [['.archon', /^040000 tree /], ['.archon/config.yaml', /^100(?:644|755) blob /]]) {
    const entry = git(cwd, ['ls-tree', rev, '--', path]);
    if (!entry) return null;
    if (!mode.test(entry)) throw new Error(`cannot verify ${path} at the approved revision`);
  }
  return git(cwd, ['show', `${rev}:.archon/config.yaml`]);
}

function configuredRemote(cwd, rev) {
  const file = join(cwd, '.archon', 'config.yaml');
  let text;
  if (rev) text = approvedConfig(cwd, rev);
  else {
    try { text = readFileSync(file, 'utf8'); }
    catch (err) { if (err.code === 'ENOENT') return null; throw err; }
  }
  if (text === null) return null;
  try {
    const config = Bun.YAML.parse(text) ?? {};
    const mapping = value => value !== null && typeof value === 'object' && !Array.isArray(value);
    if (!mapping(config) || (config.worktree !== undefined && !mapping(config.worktree))) throw new Error();
    return config.worktree?.remote?.trim() || null;
  } catch { throw new Error(`cannot read worktree.remote in ${file}`); }
}

function selectedUrl(cwd, { legacy = false, rev } = {}) {
  const names = git(cwd, ['remote']).split(/\r?\n/).filter(Boolean);
  const name = configuredRemote(cwd, rev) ?? (names.includes('origin') ? 'origin' : names.length === 1 ? names[0] : null);
  if (!name && names.length && !legacy) throw new Error(`set worktree.remote in ${cwd}/.archon/config.yaml`);
  if (!name) return null; // A legacy row with no selected remote owns no URL.
  if (!names.includes(name)) throw new Error(`configured worktree.remote is not a Git remote in ${cwd}`);
  return git(cwd, ['remote', 'get-url', '--', name]);
}

function registeredIdentity(repo) {
  const path = repo.default_cwd;
  if (repo.repository_url) return remoteIdentity(repo.repository_url, path);
  const root = isAbsolute(path) && git(path, ['rev-parse', '--show-toplevel'], true);
  if (!root || realpathSync(root) !== realpathSync(path)) throw new Error(`cannot verify checkout root at ${path}`);
  return remoteIdentity(selectedUrl(path, { legacy: true }), path);
}

function verify({ cwd, primary, workspace, rev, matchId, repos }) {
  const approvedUrl = selectedUrl(cwd, { rev });
  const selected = remoteIdentity(approvedUrl, cwd);
  if (remoteIdentity(selectedUrl(cwd), cwd) !== selected)
    throw new Error('working checkout and approved revision select different remotes');
  if (remoteIdentity(approvedUrl, workspace) !== selected)
    throw new Error('remote resolves differently in the run worktree; use an absolute path or file: URL');
  if (!matchId && cwd !== primary && remoteIdentity(selectedUrl(primary), primary) !== selected)
    throw new Error('approval checkout and main checkout disagree on the registration remote');
  const match = repos.find(repo => repo.id === matchId);
  for (const repo of repos) {
    if (repo === match || selected === null) continue;
    let owner;
    try { owner = registeredIdentity(repo); }
    catch (err) {
      if (repo.repository_url) throw err;
      console.warn(`warning: cannot resolve unrelated legacy Archon registration at ${repo.default_cwd}; skipping it`);
      continue;
    }
    if (owner === selected) throw new Error(`Archon has registered this remote to a different clone: ${repo.default_cwd}`);
  }
  if (match && registeredIdentity(match) !== selected)
    throw new Error('selected remote does not match the registered Archon project');
  return selected;
}

if (import.meta.main) {
  try {
    const input = await Bun.stdin.json();
    const identity = input.executionCwd ? remoteIdentity(selectedUrl(input.executionCwd), input.executionCwd) : verify(input);
    console.log(JSON.stringify(identity));
  }
  catch (err) { console.error(err.message); process.exitCode = 1; }
}
