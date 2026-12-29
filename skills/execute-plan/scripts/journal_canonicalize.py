"""Canonicalization helpers for comparing pre-adoption verification journal summaries."""
import ast
import itertools
import json
import re

import verification_evidence as ve


_KV_SEGMENT_RE = re.compile(
    r'(?:Historical superseded proof at [0-9a-f]{12} \(not current proof\): '
    r'|Prior untrusted observation \(not current proof\): )'
)
_KV_KEY_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)=')


def _sort_nested_dicts(obj):
    if isinstance(obj, dict):
        return {k: _sort_nested_dicts(obj[k]) for k in sorted(obj)}
    if isinstance(obj, list):
        return [_sort_nested_dicts(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(_sort_nested_dicts(v) for v in obj)
    return obj


def _truncated_commands_match(val, expected_cmds):
    if not (isinstance(val, str) and len(val) == ve.MAX_FIELD_LEN and val.endswith('...')
            and isinstance(expected_cmds, list) and expected_cmds
            and len(ve._visible_text(expected_cmds)) > ve.MAX_FIELD_LEN):
        return False
    prefix = val[:-3]
    if not prefix.startswith('['):
        return False
    pos = 1
    for idx, item in enumerate(expected_cmds):
        if idx > 0:
            rem = prefix[pos:]
            if ', '.startswith(rem):
                return True
            if not prefix.startswith(', ', pos):
                return False
            pos += 2
        if isinstance(item, dict) and len(item) <= 4:
            keys = list(item.keys())
            candidates = [ve._visible_text({k: item[k] for k in perm}) for perm in itertools.permutations(keys)]
        else:
            candidates = [ve._visible_text(item)]
        matched = False
        for text in candidates:
            if pos + len(text) >= len(prefix):
                if text.startswith(prefix[pos:]):
                    return True
            elif prefix.startswith(text, pos):
                pos += len(text)
                matched = True
                break
        if not matched:
            return False
    return prefix[pos:] in ('', ']')


def canonicalize_summary_line(line, *, evidence=None, prefix=None):
    """Canonicalize dict-key ordering in historical/observation summary segments without relaxing values."""
    if prefix is not None:
        if not line.startswith(prefix):
            return line
        prefix_part, body = prefix, line[len(prefix):]
    else:
        base_summary = (
            ve.format_summary({**evidence, 'superseded': [], 'observation_history': []})
            if isinstance(evidence, dict) else None
        )
        anchor = None
        for candidate in (
            f'; evidence: {base_summary}; ' if base_summary else None,
            '; evidence: behavior_change=',
            '; evidence: ',
        ):
            if candidate and candidate in line:
                anchor = candidate
                break
        if anchor:
            prefix_part, body = line.split(anchor, 1)
            prefix_part += anchor
        else:
            prefix_part, body = '', line
    sup_cmds = []
    obs_cmds = []
    if isinstance(evidence, dict):
        for item in evidence.get('superseded') or ():
            entry = item.get('entry') if isinstance(item, dict) else None
            sup_cmds.append(entry.get('commands_run') if isinstance(entry, dict) else None)
        for observations in evidence.get('observation_history') or ():
            for obs in (observations if isinstance(observations, list) else [observations]):
                obs_cmds.append(obs.get('commands_run') if isinstance(obs, dict) else None)
    decoder = json.JSONDecoder()
    out = [prefix_part]
    pos = 0
    sup_idx = 0
    obs_idx = 0
    for match in _KV_SEGMENT_RE.finditer(body):
        if match.start() < pos:
            continue
        if match.start() > 0 and body[match.start() - 2:match.start()] != '; ':
            continue
        seg = match.group(0)
        if seg.startswith('Historical superseded proof '):
            expected_cmds = sup_cmds[sup_idx] if sup_idx < len(sup_cmds) else None
            sup_idx += 1
        else:
            expected_cmds = obs_cmds[obs_idx] if obs_idx < len(obs_cmds) else None
            obs_idx += 1
        out.append(body[pos:match.end()])
        cursor = match.end()
        pairs = []
        while cursor < len(body):
            key_match = _KV_KEY_RE.match(body, cursor)
            if not key_match:
                break
            val_start = key_match.end()
            if val_start >= len(body) or body[val_start] != '"':
                break
            try:
                val, val_end = decoder.raw_decode(body, val_start)
            except json.JSONDecodeError:
                break
            key = key_match.group(1)
            raw_val = body[val_start:val_end]
            if isinstance(val, str) and val[:1] in ('[', '{'):
                try:
                    parsed = ast.literal_eval(val)
                except (SyntaxError, ValueError):
                    if key == 'commands_run' and _truncated_commands_match(val, expected_cmds):
                        raw_val = ve.quote_untrusted(_sort_nested_dicts(expected_cmds))
                else:
                    if isinstance(parsed, (list, dict)):
                        raw_val = json.dumps(str(_sort_nested_dicts(parsed)), ensure_ascii=False)
            pairs.append((key, raw_val))
            cursor = val_end
            if body.startswith(', ', cursor):
                next_key = _KV_KEY_RE.match(body, cursor + 2)
                if next_key and next_key.end() < len(body) and body[next_key.end()] == '"':
                    cursor += 2
                    continue
            break
        if pairs:
            out.append(', '.join(f'{k}={v}' for k, v in sorted(pairs)))
            pos = cursor
        elif cursor < len(body) and body[cursor] == '"':
            try:
                _, val_end = decoder.raw_decode(body, cursor)
            except json.JSONDecodeError:
                pos = match.end()
            else:
                out.append(body[cursor:val_end])
                pos = val_end
        else:
            pos = match.end()
    out.append(body[pos:])
    return ''.join(out)
