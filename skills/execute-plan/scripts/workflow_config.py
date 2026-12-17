"""Review loop iteration defaults, repository overrides, and workflow YAML helpers."""
from fnmatch import fnmatchcase
from pathlib import Path
import re
import shutil
import subprocess


DEFAULT_MAX_ITERATIONS = 10
MAX_SAFE_ITERATIONS = (1 << 53) - 1  # Preserve exact integer round-trip in JavaScript/Archon.
DEFAULT_CONFIG_PATH = '.execute-plan/config.toml'
DEFAULT_CE_CONFIG = '.compound-engineering/config.yaml'
LOOP_SECTIONS = ('plan_review', 'code_review', 'final_review')
ALLOWED_CONFIG_KEYS = frozenset({'plan_dir', 'template', 'protected', 'stages', 'verify', 'simplify', *LOOP_SECTIONS})
LOOP_NODES = {
    'plan_review': 'review_plan',
    'code_review': 'review_code',
    'final_review': 'final_review',
}
VALID_EFFORTS = ('minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra', 'persistent')
WORKFLOW_SUBPATH = Path('.archon') / 'workflows' / 'execute-plan.yaml'

_TOP_ROUTE_KEY_RE = re.compile(r'^(provider|model|effort):\s*(.*?)\s*$')
_SAFE_ROUTE_SCALAR_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:@/+-]{0,199}$')
_PROVIDER_WARNING_RE = re.compile(
    r'WARNING\s+\[provider\]|Unknown provider:|No providers installed|'
    r'Provider\s+[\'"]?[^\'"\s]+[\'"]?\s+is not installed|\bis not installed\b',
    re.I,
)

_NODE_ID_RE = re.compile(r'^(\s*)-\s+id:\s*[\'"]?([A-Za-z0-9_-]+)[\'"]?(?:\s+#.*)?\s*$')
_LOOP_GROUP_RE = re.compile(r'^(\s*)loop_group:(?:\s+&([^\s#]+))?(?:\s+#.*)?\s*$')
_LOOP_GROUP_ALIAS_RE = re.compile(r'^(\s*)loop_group:\s+\*([^\s#]+)(?:\s+#.*)?\s*$')
_MAX_ITER_RE = re.compile(r'^(\s*max_iterations:\s*)(\d+)((?:\s+#.*)?\s*)$')
_BLOCK_SCALAR_RE = re.compile(
    r'^(\s*)(?:-\s+|[^#\s][^:#]*:\s+)(?:&[^\s#]+\s+)?[|>](?:[+-][1-9]?|[1-9][+-]?)?(?:\s+#.*)?\s*$'
)


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_limit(value):
    return type(value) is int and 1 <= value <= MAX_SAFE_ITERATIONS


def valid_effort(value):
    return isinstance(value, str) and value in VALID_EFFORTS


def yaml_safe_scalar(value, label):
    _require(isinstance(value, str) and bool(value.strip()), f'invalid {label}: must be a non-empty string')
    clean = value.strip()
    _require(bool(_SAFE_ROUTE_SCALAR_RE.fullmatch(clean)),
             f'invalid {label} {value!r}: contains unsupported characters')
    return clean


def read_workflow_route(text):
    """Read top-level provider, model, and effort declarations from execute-plan.yaml (if any)."""
    route = {'provider': None, 'model': None, 'effort': None}
    for raw in text.splitlines():
        if raw.startswith(('inputs:', 'nodes:')):
            break
        m = _TOP_ROUTE_KEY_RE.match(raw)
        if m:
            val = m[2].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            route[m[1]] = val or None
    return route


def read_pinned_route(workflows_dir):
    root = Path(workflows_dir)
    workflow = root / WORKFLOW_SUBPATH
    cur = root
    for part in WORKFLOW_SUBPATH.parts:
        cur = cur / part
        _require(not cur.is_symlink(), f'missing pinned workflow {workflow}')
    _require(workflow.is_file(), f'missing pinned workflow {workflow}')
    return read_workflow_route(workflow.read_text(encoding='utf-8'))


def render_workflow_route(text, route):
    """Inject or replace top-level provider, model, and optional effort in a pinned workflow YAML snapshot."""
    _require(isinstance(route, dict), 'workflow route override must be a mapping')
    provider = yaml_safe_scalar(route.get('provider'), 'provider')
    model = yaml_safe_scalar(route.get('model'), 'model')
    effort = route.get('effort')
    if effort is not None:
        _require(valid_effort(effort),
                 f'unsupported effort {effort!r}; expected one of: {", ".join(VALID_EFFORTS)}')

    lines = text.splitlines(keepends=True)
    header_end = None
    out = []
    for idx, raw in enumerate(lines):
        if header_end is None and raw.startswith(('inputs:', 'nodes:')):
            header_end = len(out)
        if header_end is None and _TOP_ROUTE_KEY_RE.match(raw.rstrip('\r\n')):
            continue
        out.append(raw)
    _require(header_end is not None, 'execute-plan.yaml is missing top-level inputs/nodes section')

    route_lines = [f'provider: {provider}\n', f'model: {model}\n']
    if effort is not None:
        route_lines.append(f'effort: {effort}\n')
    out[header_end:header_end] = route_lines
    return ''.join(out)


def validate_config_keys(cfg, config_path=DEFAULT_CONFIG_PATH):
    simplify_config(cfg, config_path)
    unknown = sorted(set(cfg) - ALLOWED_CONFIG_KEYS)
    _require(not unknown, f'unknown key(s) in {config_path}: {", ".join(unknown)}')


def simplify_config(cfg, config_path=DEFAULT_CONFIG_PATH):
    table = cfg.get('simplify', {})
    message = f'invalid [simplify] in {config_path}'
    _require(isinstance(table, dict), message)
    defaults = {'enabled': True, 'min_lines': 10, 'size_cutoff': 30, 'risk_paths': []}
    _require(not table.keys() - defaults.keys(), f'{message}: unknown key(s)')
    options = defaults | table
    _require(type(options['enabled']) is bool, f'{message}: enabled must be boolean')
    for name, minimum in (('min_lines', 0), ('size_cutoff', 1)):
        value = options[name]
        _require(type(value) is int and value >= minimum, f'{message}: {name} must be an integer >= {minimum}')
    paths = options['risk_paths']
    _require(isinstance(paths, list) and all(isinstance(p, str) and p.strip() for p in paths),
             f'{message}: risk_paths must be a list of nonempty globs')
    return options


def protected_globs(cfg, config_path=DEFAULT_CONFIG_PATH):
    """Validate and return configured extra protected path globs."""
    globs = cfg.get('protected', [])
    _require(isinstance(globs, list) and all(isinstance(g, str) and g for g in globs),
             f'protected in {config_path} must be a list of path patterns')
    return globs


def plan_prefix(plan):
    """Return the repository-relative directory prefix (with trailing slash) for a plan path."""
    parent = str(Path(plan).parent)
    return (parent.rstrip('/') + '/') if parent and parent != '.' else ''


def plan_journal_paths(plan):
    """Return (code_review_journal, modules_journal) Paths for a <dir>/<name>-plan.md path."""
    path = Path(plan)
    _require(path.name.endswith('-plan.md') and len(path.name) > len('-plan.md'),
             f'expected <name>-plan.md, got {path}')
    code_log = path.with_name(path.name[:-len('-plan.md')] + '-code-review.md')
    mod_log = path.with_name(path.stem + '-modules.md')
    return code_log, mod_log


def _static_ancestor_dirs(path_or_pattern):
    """Yield non-empty static ancestor directory paths before the final segment or first glob metacharacter."""
    cur = []
    for part in path_or_pattern.split('/')[:-1]:
        if not part or part in ('.', '..') or any(ch in part for ch in '*?['):
            break
        cur.append(part)
        yield '/'.join(cur)


def _base_protected_entries(plan_dir_prefix, ce_config=DEFAULT_CE_CONFIG):
    """Return canonical (prefixes, exact_files) for built-in protected workflow and plan paths."""
    prefixes = []
    if plan_dir_prefix:
        stripped_plan = plan_dir_prefix.strip().rstrip('/')
        if stripped_plan and stripped_plan != '.':
            prefixes.append(stripped_plan + '/')
    prefixes.extend(['.execute-plan/', '.githooks/'])
    exact_files = ['AGENTS.md']
    if ce_config:
        exact_files.append(ce_config)
    return prefixes, exact_files


def protected_path_specs(plan_dir_prefix, extra_globs=(), *, ce_config=DEFAULT_CE_CONFIG):
    """Return the deterministic list of protected path prefixes/patterns enforced for a run."""
    prefixes, exact_files = _base_protected_entries(plan_dir_prefix, ce_config)
    specs = [*prefixes, *exact_files]
    for glob in extra_globs:
        if glob not in specs:
            specs.append(glob)
    return specs


def is_protected_path(path_str, plan_dir_prefix, extra_globs=(), *, ce_config=DEFAULT_CE_CONFIG):
    """Return True when a repository-relative path is a protected workflow, plan, or configured artifact.

    Matching is case-insensitive (preventing case-variant shadowing on macOS/Windows) and also matches
    protected directories and static ancestor directories verbatim (with or without trailing slashes,
    such as untracked nested repositories reported by `git ls-files --others`) so symlink/file/gitlink
    entries cannot shadow protected directories.
    """
    if not path_str:
        return False
    path_lower = path_str.lower()
    path_trimmed = path_lower.rstrip('/')
    if not path_trimmed:
        return False
    base_prefixes, base_exact = _base_protected_entries(plan_dir_prefix, ce_config)
    prefix_tuple = tuple(prefix.lower() for prefix in base_prefixes)

    exact = set()
    for prefix in prefix_tuple:
        exact.update(_static_ancestor_dirs(prefix))
    for entry in base_exact:
        entry_lower = entry.lower()
        exact.add(entry_lower)
        exact.update(_static_ancestor_dirs(entry_lower))
    lower_globs = []
    for glob in extra_globs:
        g_lower = glob.lower()
        lower_globs.append(g_lower)
        exact.update(_static_ancestor_dirs(g_lower))

    return (
        path_lower.startswith(prefix_tuple)
        or path_trimmed in exact
        or any(fnmatchcase(path_lower, g) or fnmatchcase(path_trimmed, g) for g in lower_globs)
    )


def has_loop_overrides(cfg):
    return any(section in cfg for section in LOOP_SECTIONS)


def loop_limits(cfg, config_path='.execute-plan/config.toml'):
    """Resolve and validate [plan_review], [code_review], and [final_review] max_iterations."""
    validate_config_keys(cfg, config_path)
    explicit = {}
    for name in LOOP_SECTIONS:
        if name not in cfg:
            continue
        section = cfg[name]
        _require(isinstance(section, dict) and set(section) <= {'max_iterations'},
                 f'[{name}] in {config_path} only accepts max_iterations')
        if 'max_iterations' in section:
            value = section['max_iterations']
            _require(valid_limit(value),
                     f'[{name}].max_iterations in {config_path} must be an integer between 1 and {MAX_SAFE_ITERATIONS}')
            explicit[name] = value
    code_limit = explicit.get('code_review', DEFAULT_MAX_ITERATIONS)
    return {
        'plan_review': explicit.get('plan_review', DEFAULT_MAX_ITERATIONS),
        'code_review': code_limit,
        'final_review': explicit.get('final_review', code_limit),
    }


def plan_exhaustion_error(limit):
    return f'plan review exhausted: {limit} committed findings rounds'


def plan_exhaustion_messages(limit):
    messages = (plan_exhaustion_error(limit),)
    if limit == 5:
        return messages + ('plan review exhausted: five committed findings rounds',)
    return messages


def _scan_loop_iterations(text, target_nodes, replacements=None):
    """Locate (and optionally replace) loop_group.max_iterations for each named workflow node."""
    lines = text.splitlines(keepends=True)
    found = {}
    seen_nodes = set()
    anchors = {}
    block_indent = None
    # anchor_state: (anchor_name, group_indent, field_indent) for legacy `loop_group: &name` / `*name` reads
    anchor_state = None
    # state: (node_id, item_indent, prop_indent, group_indent, field_indent)
    state = None

    for idx, raw in enumerate(lines):
        line = raw.rstrip('\r\n')
        stripped = line.lstrip(' ')
        if not stripped:
            continue
        indent = len(line) - len(stripped)

        if block_indent is not None:
            if indent > block_indent:
                continue
            block_indent = None

        if stripped.startswith('#'):
            continue

        starts_block = _BLOCK_SCALAR_RE.match(line) is not None

        # Track anchored loop_group blocks across the file so read-only lookups can resolve legacy `*anchor` aliases.
        if anchor_state is not None:
            a_name, a_group_indent, a_field_indent = anchor_state
            if indent <= a_group_indent:
                anchor_state = None
            else:
                if a_field_indent is None:
                    a_field_indent = indent
                    anchor_state = (a_name, a_group_indent, a_field_indent)
                if indent == a_field_indent:
                    am = _MAX_ITER_RE.match(line)
                    if am:
                        _require(a_name not in anchors, f'duplicate max_iterations in anchor &{a_name}')
                        anchors[a_name] = int(am[2])
        if anchor_state is None:
            gm = _LOOP_GROUP_RE.match(line)
            if gm and gm[2]:
                anchor_state = (gm[2], len(gm[1]), None)

        if state is not None:
            node_id, item_indent, prop_indent, group_indent, field_indent = state
            if indent <= item_indent:
                state = None
            elif group_indent is not None and indent <= group_indent:
                state = (node_id, item_indent, prop_indent, None, None)

        if state is None:
            match = _NODE_ID_RE.match(line)
            if match and match[2] in target_nodes:
                node_id = match[2]
                _require(node_id not in seen_nodes, f'duplicate workflow node {node_id} in execute-plan.yaml')
                seen_nodes.add(node_id)
                state = (node_id, len(match[1]), None, None, None)
            if starts_block:
                block_indent = indent
            continue

        node_id, item_indent, prop_indent, group_indent, field_indent = state
        if prop_indent is None:
            prop_indent = indent
            state = (node_id, item_indent, prop_indent, group_indent, field_indent)

        if group_indent is None:
            if indent == prop_indent:
                gmatch = _LOOP_GROUP_RE.match(line)
                if gmatch:
                    state = (node_id, item_indent, prop_indent, len(gmatch[1]), None)
                else:
                    alias_match = _LOOP_GROUP_ALIAS_RE.match(line)
                    if alias_match:
                        _require(replacements is None,
                                 f'cannot rewrite aliased loop_group for {node_id} in execute-plan.yaml')
                        alias_name = alias_match[2]
                        _require(alias_name in anchors,
                                 f'unresolved loop_group alias *{alias_name} for {node_id} in execute-plan.yaml')
                        _require(node_id not in found, f'duplicate max_iterations for {node_id} in execute-plan.yaml')
                        found[node_id] = anchors[alias_name]
            if starts_block:
                block_indent = indent
            continue

        if field_indent is None:
            field_indent = indent
            state = (node_id, item_indent, prop_indent, group_indent, field_indent)

        if indent == field_indent:
            imatch = _MAX_ITER_RE.match(line)
            if imatch:
                _require(node_id not in found, f'duplicate max_iterations for {node_id} in execute-plan.yaml')
                found[node_id] = int(imatch[2])
                if replacements is not None:
                    ending = raw[len(line):]
                    lines[idx] = f'{imatch[1]}{replacements[node_id]}{imatch[3]}{ending}'

        if starts_block:
            block_indent = indent

    for node_id in target_nodes:
        _require(node_id in found and valid_limit(found[node_id]),
                 f'missing valid loop_group.max_iterations for {node_id} in execute-plan.yaml')
    return found, ''.join(lines)


def read_workflow_max_iterations(text, node_id):
    found, _ = _scan_loop_iterations(text, (node_id,))
    return found[node_id]


def read_pinned_limit(workflows_dir, node_id, missing_error=None):
    root = Path(workflows_dir)
    workflow = root / WORKFLOW_SUBPATH
    error = missing_error or f'missing pinned workflow {workflow}'
    cur = root
    for part in WORKFLOW_SUBPATH.parts:
        cur = cur / part
        _require(not cur.is_symlink(), error)
    _require(workflow.is_file(), error)
    return read_workflow_max_iterations(workflow.read_text(encoding='utf-8'), node_id)


def render_workflow_yaml(text, limits, *, extra_nodes=None, route=None):
    replacements = {LOOP_NODES[key]: limits[key] for key in LOOP_SECTIONS}
    if extra_nodes:
        replacements.update(extra_nodes)
    for value in replacements.values():
        _require(valid_limit(value),
                 f'max_iterations must be an integer between 1 and {MAX_SAFE_ITERATIONS}')
    _, updated = _scan_loop_iterations(text, tuple(replacements), replacements)
    if route is not None:
        updated = render_workflow_route(updated, route)
    return updated


def has_provider_validation_warning(output):
    """Return True when `archon validate workflows` output reports an unknown or uninstalled provider."""
    return isinstance(output, str) and bool(_PROVIDER_WARNING_RE.search(output))


def build_pinned_runtime(home, templates, workflows, snapshot, limits, *,
                         extra_nodes=None, route=None, rewrite=True, env=None, run_fn=subprocess.run):
    """Assemble a private runtime snapshot, optionally rewrite loop limits/route, and validate with Archon."""
    snapshot.mkdir()
    shutil.copy2(home / 'SKILL.md', snapshot)
    for src, name in ((home / 'scripts', 'scripts'), (templates, 'templates'), (workflows, 'assets')):
        shutil.copytree(src, snapshot / name, ignore=shutil.ignore_patterns('__pycache__'))
    if rewrite or route is not None:
        workflow_file = snapshot / 'assets' / WORKFLOW_SUBPATH
        workflow_file.chmod(workflow_file.stat().st_mode | 0o200)
        workflow_file.write_text(
            render_workflow_yaml(
                workflow_file.read_text(encoding='utf-8'),
                limits,
                extra_nodes=extra_nodes,
                route=route,
            ),
            encoding='utf-8',
        )
    cmd = ['archon', 'validate', 'workflows', 'execute-plan', '--workflow-source', str(snapshot / 'assets')]
    if route is not None:
        proc = run_fn(cmd, check=True, env=env, capture_output=True, text=True)
        combined = (getattr(proc, 'stdout', None) or '') + '\n' + (getattr(proc, 'stderr', None) or '')
        if has_provider_validation_warning(combined):
            raise ValueError(
                f"Archon workflow validation reported unavailable provider {route.get('provider')!r}: "
                f'{combined.strip()}'
            )
    else:
        run_fn(cmd, check=True, env=env)
    return snapshot
