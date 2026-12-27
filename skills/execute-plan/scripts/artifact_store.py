"""Central schema-validated root-type loader for execute-plan JSON artifacts."""
import json
from pathlib import Path


# Canonical root JSON type and fail-closed error label for every execute-plan-*.json artifact.
ARTIFACT_SCHEMAS = {
    'acceptance': (dict, 'invalid plan acceptance'),
    'acceptance-commit': (dict, 'invalid acceptance-commit intent'),
    'clean': (list, 'invalid clean marker'),
    'code-commit': (dict, 'invalid code-commit intent'),
    'completed': (dict, 'invalid parent completed map'),
    'continuation': (dict, 'invalid continuation record'),
    'fix-evidence': (dict, 'invalid fix evidence'),
    'fix-receipt': (dict, 'invalid fix receipt'),
    'impl-handoff': (dict, 'invalid impl handoff'),
    'impl-reconcile': (dict, 'invalid impl reconcile'),
    'impl-verified': (list, 'invalid impl verified marker'),
    'implemented': (list, 'invalid implemented marker'),
    'jump': (dict, 'invalid jump record'),
    'jump-commit': (dict, 'invalid jump-commit intent'),
    'modules-state': (dict, 'invalid modules state'),
    'partial-review': (dict, 'invalid partial review'),
    'partition': (dict, 'invalid partition'),
    'partition-commit': (dict, 'invalid partition-commit intent'),
    'plan': (str, 'invalid plan artifact'),
    'plan-attempt': (str, 'invalid plan attempt'),
    'plan-commit': (dict, 'invalid plan-commit intent'),
    'plan-round': (dict, 'invalid plan round'),
    'plan-start': ((dict, str), 'invalid plan start'),
    'recovery': (dict, 'invalid recovery artifact'),
    'replacement': (dict, 'invalid replacement artifact'),
    'review-patch': (dict, 'invalid review patch metadata'),
    'run': (dict, 'invalid run identity'),
    'scope': (dict, 'invalid scope'),
    'simplify': (dict, 'invalid simplify outcome'),
    'simplify-screen': (dict, 'invalid simplify screen'),
    'skipped': (dict, 'invalid parent skipped map'),
    'stage-attempts': (dict, 'invalid stage attempts'),
    'stage-blocker': (dict, 'invalid stage blocker'),
    'stage-blocker-history': (list, 'invalid stage blocker history'),
    'stage-resume': (dict, 'invalid stage resume'),
    'startup': (str, 'invalid startup token'),
    'switch': (dict, 'invalid switch record'),
    'switch-evidence': (dict, 'invalid switch evidence'),
    'verification': (dict, 'invalid verification record'),
    'verified': (list, 'invalid verified marker'),
}

_PREFIX_SCHEMAS = (
    ('fix-rework-', (dict, 'invalid fix rework archive')),
)


def schema_for(key):
    """Return (expected_type, error_label) for a known execute-plan artifact key, or None if unknown."""
    spec = ARTIFACT_SCHEMAS.get(key)
    if spec is not None:
        return spec
    if isinstance(key, str):
        for prefix, pspec in _PREFIX_SCHEMAS:
            if key.startswith(prefix):
                return pspec
    return None


def validate_artifact(key, value):
    """Validate that loaded JSON value matches the canonical root type for key; raise ValueError otherwise."""
    spec = schema_for(key)
    if spec is None:
        return value
    expected, label = spec
    if not isinstance(value, expected):
        exp_name = ' or '.join(t.__name__ for t in expected) if isinstance(expected, tuple) else expected.__name__
        raise ValueError(f'{label}: expected {exp_name}, got {type(value).__name__}')
    return value


def load_typed(source, key, *, required=False):
    """Load an execute-plan artifact from either driver module `d` or an artifacts Path and validate its root type."""
    if isinstance(source, (str, Path)):
        path = Path(source) / f'execute-plan-{key}.json'
        if path.is_symlink():
            raise ValueError(f'symlinked run artifact {key}: {path}')
        if not path.exists():
            if required:
                raise ValueError(f'missing run artifact {key}: {path.name}')
            return None
        if not path.is_file():
            raise ValueError(f'non-regular run artifact {key}: {path}')
        try:
            raw = json.loads(path.read_text(encoding='utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError(f'invalid run artifact {key} {path.name}: {exc}') from exc
        return validate_artifact(key, raw)

    path = source.file_for(key)
    if not path.exists():
        if required:
            raise ValueError(f'missing run artifact {key}: {path.name}')
        return None
    return validate_artifact(key, source.load(key))
