"""CommonMark, GFM-table, Type-6 HTML-block, and YAML-frontmatter parsing for execute-plan documents."""
import re
from typing import NamedTuple


_ATX_HEADING_RE = re.compile(r'^ {0,3}(#{1,6})[^\S\r\n]+(.*?)(?:[^\S\r\n]+#+[^\S\r\n]*)?$')
_ATX_ANY_RE = re.compile(r'^ {0,3}#{1,6}(?:[^\S\r\n]|$)')
_SETEXT_UNDERLINE_RE = re.compile(r'^ {0,3}(=+|-+)[ \t]*$')
_THEMATIC_BREAK_RE = re.compile(r'^ {0,3}(?:(?:\*[ \t]*){3,}|(?:-[ \t]*){3,}|(?:_[ \t]*){3,})$')
_LIST_ITEM_RE = re.compile(r'^ {0,3}(?:[-+*]|\d{1,9}[.)])(?:[ \t]|$)')
_BLOCKQUOTE_RE = re.compile(r'^ {0,3}>')
_FENCE_RE = re.compile(r'^ {0,3}(?:`{3,}|~{3,})')
_LINK_REF_DEF_RE = re.compile(r'^ {0,3}\[[^\]]+\]:')
_HTML_TYPE6_START_RE = re.compile(
    r'^ {0,3}</?(?:'
    r'address|article|aside|base|basefont|blockquote|body|caption|center|col|colgroup|'
    r'dd|details|dialog|dir|div|dl|dt|fieldset|figcaption|figure|footer|form|frame|frameset|'
    r'h[1-6]|head|header|hr|html|iframe|legend|li|link|main|menu|menuitem|nav|noframes|'
    r'ol|optgroup|option|p|param|search|section|summary|table|tbody|td|tfoot|th|thead|'
    r'title|tr|track|ul'
    r')(?:[ \t]|/?>|$)',
    re.I,
)
_HTML_BLOCK_START_RE = re.compile(
    r'^ {0,3}(?:<!--|</?(?:pre|script|style|textarea)(?:[ \t]|/?>|$))',
    re.I,
)
_TABLE_DELIM_CELL_RE = re.compile(r'^[ \t]*:?-+:?[ \t]*$')
UNIT_HEADING_RE = re.compile(r'^#{2,6}[^\S\r\n]+(?:\*\*)?(?:Unit[^\S\r\n]+)?(U\d+)\b', re.M | re.I)
INLINE_TOKEN = re.compile(
    r'\\[\\<`]|`+|(?:\]\([ \t]*|^ {0,3}\[[^\]]+\]:[ \t]*)<[^<>\n]*>|<!--|'
    r'''<(pre|code|textarea|script|style)(?=[\s/>])(?:[^<>"']|"[^"]*"|'[^']*')*>''',
    re.I,
)
_YAML_KEY_RE = re.compile(r'^[A-Za-z0-9_.-]+\s*:(?:[ \t]|$)')
_YAML_BARE_KEY_RE = re.compile(r'^[A-Za-z0-9_.-]+\s*:[ \t]*(?:#.*)?$')
_YAML_SEQ_ITEM_RE = re.compile(r'^-(?:[ \t]|$)')
_MD_SUBHEADING_RE = re.compile(r'^#{2,6}\s+')


class Heading(NamedTuple):
    start_line: int
    end_line: int
    level: int
    unit_id: str | None
    title: str
    kind: str


def _collapse(text):
    return ' '.join(str(text).split())


def _is_frontmatter_delim(line, allowed):
    return line.rstrip('\r\n').rstrip(' \t') in allowed


def _is_valid_frontmatter(inner):
    saw_key = False
    allow_seq = False
    for raw in inner:
        line = raw.rstrip('\r\n')
        if not line.strip():
            continue
        if line[0] in (' ', '\t'):
            if not saw_key:
                return False
            continue
        if _MD_SUBHEADING_RE.match(line):
            return False
        if line.startswith('#'):
            if not saw_key:
                return False
            continue
        if _YAML_KEY_RE.match(line):
            saw_key = True
            allow_seq = bool(_YAML_BARE_KEY_RE.match(line))
            continue
        if allow_seq and _YAML_SEQ_ITEM_RE.match(line):
            continue
        return False
    return saw_key


def split_frontmatter(text):
    """Split optional leading YAML frontmatter verbatim from the markdown body."""
    lines = text.splitlines(keepends=True)
    if not lines or not _is_frontmatter_delim(lines[0], ('---',)):
        return '', text
    for idx in range(1, len(lines)):
        if _is_frontmatter_delim(lines[idx], ('---', '...')):
            inner = lines[1:idx]
            if _is_valid_frontmatter(inner):
                return ''.join(lines[:idx + 1]), ''.join(lines[idx + 1:])
            return '', text
    return '', text


def code_span_end(lines, number, tick):
    """Match one whole backtick run, stopping at the next Markdown block."""
    closing = re.compile(r'(?<!`)' + tick[0] + r'(?!`)')
    for i in range(number, len(lines)):
        if i != number and (not lines[i].strip() or re.match(r'^ {0,3}(?:#{1,6} |```|~~~|>|<!--)', lines[i])):
            break
        end = closing.search(lines[i], tick.end() if i == number else 0)
        if end:
            return i, end.end()
    return number, tick.end()


def _outside_fences_detailed(text, overrides=None):
    """Yield (line_number, visible_prose, container_indent) and collect explicit partition directives outside examples."""
    fence = raw_block = None
    list_indents = [0]
    container = 0
    comment = []
    lines = text.splitlines()
    inline_end = quote_end = -1
    for number, line in enumerate(lines):
        if number < inline_end or number < quote_end:
            continue
        offset = inline_offset if number == inline_end else 0
        if not (offset or raw_block or comment):
            expanded = line.expandtabs(4)
            indent = len(expanded) - len(expanded.lstrip(' '))
            if fence is not None:
                if not expanded.strip() or indent >= container:
                    if fence.fullmatch(expanded[container:]):
                        fence = None
                    continue
                fence = None  # Leaving a list also closes its fence.
            if not expanded.strip():
                continue
            while indent < list_indents[-1]:
                list_indents.pop()
            container = list_indents[-1]
            while marker := re.match(r' {0,3}(?:[-+*]|[0-9]{1,9}[.)]) {1,4}(?! )', expanded[container:]):
                container += marker.end()
                list_indents.append(container)
            content = expanded[container:]
            if empty := re.fullmatch(r' {0,3}(?:[-+*]|[0-9]{1,9}[.)]) *', content):
                list_indents.append(container + len(empty[0].rstrip()) + 1)
                continue
            if content.startswith('    '):
                continue
            if re.match(r'^ {0,3}>', content):
                # A callout can carry an explicit partition. Parse it separately
                # so quoted fences cannot consume later headings or decisions.
                if overrides is not None:
                    quoted = []
                    quote_end = number
                    while quote_end < len(lines):
                        part = re.match(r'^(?: {0,3}> ?)+(.*)$', lines[quote_end].expandtabs(4)[container:])
                        if not part:
                            break
                        quoted.append(part[1])
                        quote_end += 1
                    list(outside_fences('\n'.join(quoted), overrides))
                continue
            match = re.match(r'^ {0,3}(`{3,}|~{3,})(.*)$', content)
            if match and (match[1][0] != '`' or '`' not in match[2]):
                fence = re.compile(r' {0,3}' + match[1] + match[1][0] + r'* *')
                continue

        # Consume tokens left to right. A closer cannot open a second span, and
        # a comment or HTML tag inside an example never changes parser state.
        visible = [] if not offset and not raw_block and not comment else [' ' * 4]
        while offset < len(line):
            if raw_block:
                end = raw_block.search(line, offset)
                if not end:
                    break
                raw_block = None
                offset = end.end()
                continue
            if comment:
                body, end, _ = line[offset:].partition('-->')
                comment.append(body)
                if not end:
                    break
                directive = re.fullmatch(r'\s*plan-modules:\s*(.*?)\s*', '\n'.join(comment), re.S)
                if overrides is not None and directive:
                    overrides.append(directive[1])
                comment.clear()
                offset += len(body) + len(end)
                continue
            token = INLINE_TOKEN.search(line, offset)
            if not token:
                visible.append(line[offset:])
                break
            visible.append(line[offset:token.start()])
            offset = token.end()
            if token[0] == '<!--':
                comment.append('')
            elif token[1] and not token[0].endswith('/>'):
                close = re.compile(r'</' + token[1] + r'\s*>', re.I)
                end_tag = close.search(line, offset)
                if end_tag:
                    offset = end_tag.end()
                    visible.append(line[token.start():offset])
                else:
                    # Raw HTML blocks may contain Markdown. Inline <code> is also
                    # a CLI placeholder: never pair it with a later fenced sample.
                    block = not line[:token.start()].strip() and token[1].lower() != 'code'
                    for i in range(number + 1, len(lines)):
                        following = lines[i]
                        if not block and (not following.strip() or re.match(r'^\s*(?:#{1,6} |```|~~~|>|<!--)', following)):
                            break
                        if close.search(following):
                            raw_block = close
                            break
                    if raw_block is None:
                        visible.append(token[0])
            elif token[0].startswith('`'):
                inline_end, inline_offset = code_span_end(lines, number, token)
                if inline_end > number:
                    break
                offset = inline_offset
                visible.append(line[token.start():offset])
            else:
                visible.append(token[0])
        yield number, ''.join(visible), container


def outside_fences(text, overrides=None):
    """Yield plan prose and collect explicit partition directives outside examples."""
    for _, visible, _ in _outside_fences_detailed(text, overrides):
        yield visible


def _split_table_cells(line):
    s = line.strip(' \t')
    if not s:
        return []
    cells = []
    buf = []
    i = 0
    n = len(s)
    has_leading_pipe = s[0] == '|'
    has_trailing_pipe = False
    while i < n:
        ch = s[i]
        if ch == '\\' and i + 1 < n:
            buf.append(s[i:i + 2])
            i += 2
            continue
        if ch == '|':
            cells.append(''.join(buf))
            buf = []
            if i == n - 1:
                has_trailing_pipe = True
            i += 1
            continue
        buf.append(ch)
        i += 1
    cells.append(''.join(buf))
    if has_leading_pipe:
        cells = cells[1:]
    if has_trailing_pipe:
        cells = cells[:-1]
    return cells


def _table_delimiter_cells(line):
    if not line.strip() or line.expandtabs(4).startswith('    ') or '|' not in line:
        return 0
    cells = _split_table_cells(line)
    if not cells or not all(_TABLE_DELIM_CELL_RE.match(cell) for cell in cells):
        return 0
    return len(cells)


def _is_setext_paragraph_line(raw_line, visible, container_indent=0):
    if container_indent > 0 or not raw_line.strip() or not visible.strip():
        return False
    if raw_line.expandtabs(4).startswith('    ') or visible.expandtabs(4).startswith('    '):
        return False
    return not (
        _ATX_ANY_RE.match(raw_line)
        or _ATX_HEADING_RE.match(visible)
        or _SETEXT_UNDERLINE_RE.match(raw_line)
        or _THEMATIC_BREAK_RE.match(raw_line)
        or _LIST_ITEM_RE.match(raw_line)
        or _BLOCKQUOTE_RE.match(raw_line)
        or _FENCE_RE.match(raw_line)
        or _LINK_REF_DEF_RE.match(raw_line)
        or _HTML_BLOCK_START_RE.match(raw_line)
        or _HTML_TYPE6_START_RE.match(raw_line)
    )


def _html_block_lines(raw_lines, yielded_by_line, container_by_line):
    """Return line indices belonging to top-level CommonMark §4.6 type-6 HTML blocks."""
    in_html = set()
    line_no = 0
    total = len(raw_lines)
    while line_no < total:
        if (
            line_no in yielded_by_line
            and container_by_line.get(line_no, 0) == 0
            and _HTML_TYPE6_START_RE.match(raw_lines[line_no])
            and _HTML_TYPE6_START_RE.match(yielded_by_line[line_no])
        ):
            idx = line_no
            while idx < total and raw_lines[idx].strip():
                in_html.add(idx)
                idx += 1
            line_no = idx
            continue
        line_no += 1
    return in_html


def _table_lines(raw_lines, yielded_by_line, container_by_line, html_block_lines=()):
    """Return line indices belonging to top-level GFM pipe tables."""
    in_table = set()
    line_no = 0
    total = len(raw_lines)
    while line_no + 1 < total:
        if (
            line_no in yielded_by_line
            and (line_no + 1) in yielded_by_line
            and line_no not in html_block_lines
            and (line_no + 1) not in html_block_lines
            and container_by_line.get(line_no, 0) == 0
            and container_by_line.get(line_no + 1, 0) == 0
            and _is_setext_paragraph_line(raw_lines[line_no], yielded_by_line[line_no])
        ):
            delim_cols = _table_delimiter_cells(raw_lines[line_no + 1])
            if (
                delim_cols > 0
                and _table_delimiter_cells(yielded_by_line[line_no + 1]) == delim_cols
                and len(_split_table_cells(raw_lines[line_no])) == delim_cols
            ):
                in_table.add(line_no)
                in_table.add(line_no + 1)
                body_idx = line_no + 2
                while (
                    body_idx < total
                    and body_idx in yielded_by_line
                    and body_idx not in html_block_lines
                    and container_by_line.get(body_idx, 0) == 0
                    and _is_setext_paragraph_line(raw_lines[body_idx], yielded_by_line[body_idx])
                ):
                    in_table.add(body_idx)
                    body_idx += 1
                line_no = body_idx
                continue
        line_no += 1
    return in_table


def _body_line_state(body_text, overrides=None):
    """Compute line-level visibility, container indent, and type-6 HTML block membership."""
    raw_lines = body_text.splitlines()
    yielded = list(_outside_fences_detailed(body_text, overrides))
    yielded_by_line = {line_no: visible for line_no, visible, _ in yielded}
    container_by_line = {line_no: container for line_no, _, container in yielded}
    html_block_lines = _html_block_lines(raw_lines, yielded_by_line, container_by_line)
    return raw_lines, yielded, yielded_by_line, container_by_line, html_block_lines


def extract_unit_ids(text, overrides=None):
    """Extract uppercase unit IDs outside fences, comments, HTML blocks, and frontmatter."""
    _, body = split_frontmatter(text)
    _, yielded, _, _, html_block_lines = _body_line_state(body, overrides)
    unit_ids = []
    for line_no, visible, container in yielded:
        if container > 0 or line_no in html_block_lines:
            continue
        match = UNIT_HEADING_RE.match(visible)
        if match:
            unit_ids.append(match.group(1).upper())
    return unit_ids


def scan_headings(body_text):
    """Locate real ATX and Setext headings (plus numbered U-unit headings) outside fences/comments/raw blocks."""
    raw_lines, yielded, yielded_by_line, container_by_line, html_block_lines = _body_line_state(body_text)
    table_lines = _table_lines(raw_lines, yielded_by_line, container_by_line, html_block_lines)
    used_lines = set()
    headings = []
    for line_no, visible, container in yielded:
        if container > 0 or line_no in html_block_lines:
            continue
        match = _ATX_HEADING_RE.match(visible)
        if match and match.group(2).strip():
            level = len(match.group(1))
            title = _collapse(match.group(2))
            unit_match = UNIT_HEADING_RE.match(visible)
            unit_id = unit_match.group(1).upper() if unit_match else None
            headings.append(Heading(line_no, line_no + 1, level, unit_id, title, 'atx'))
            used_lines.add(line_no)
            continue

        raw = raw_lines[line_no] if line_no < len(raw_lines) else ''
        setext = _SETEXT_UNDERLINE_RE.match(raw)
        if not setext or not _SETEXT_UNDERLINE_RE.match(visible):
            continue
        prev = line_no - 1
        if (
            prev < 0
            or prev in used_lines
            or prev in html_block_lines
            or prev in table_lines
            or prev not in yielded_by_line
            or not _is_setext_paragraph_line(raw_lines[prev], yielded_by_line[prev], container_by_line[prev])
        ):
            continue
        start = prev
        while (
            start > 0
            and (start - 1) not in used_lines
            and (start - 1) not in html_block_lines
            and (start - 1) not in table_lines
            and (start - 1) in yielded_by_line
            and _is_setext_paragraph_line(
                raw_lines[start - 1],
                yielded_by_line[start - 1],
                container_by_line[start - 1],
            )
        ):
            start -= 1
        if start > 0 and (
            container_by_line.get(start - 1, 0) > 0
            or (start - 1) in html_block_lines
            or (start - 1) in table_lines
            or _LIST_ITEM_RE.match(raw_lines[start - 1])
            or _BLOCKQUOTE_RE.match(raw_lines[start - 1])
        ):
            continue
        title = _collapse(' '.join(yielded_by_line[i] for i in range(start, line_no)))
        if not title:
            continue
        level = 1 if setext.group(1).startswith('=') else 2
        headings.append(Heading(start, line_no + 1, level, None, title, 'setext'))
        used_lines.update(range(start, line_no + 1))
    return headings


def demote_headings(body_text):
    """Demote real ATX and Setext headings outside fences/comments so reference context does not collide with top-level sections."""
    headings_by_start = {h.start_line: h for h in scan_headings(body_text)}
    lines = body_text.splitlines()
    out = []
    idx = 0
    while idx < len(lines):
        heading = headings_by_start.get(idx)
        if heading is not None:
            new_level = min(6, heading.level + 2)
            if heading.kind == 'atx':
                m = re.match(r'^( {0,3})(#{1,6})([^\S\r\n]+.*)$', lines[idx])
                if m:
                    out.append(f'{m.group(1)}{"#" * new_level}{m.group(3)}')
                    idx += 1
                    continue
            elif heading.kind == 'setext':
                raw_title = ' '.join(part.strip() for part in lines[heading.start_line:heading.end_line - 1] if part.strip())
                out.append(f'{"#" * new_level} {raw_title or heading.title}')
                idx = heading.end_line
                continue
        out.append(lines[idx])
        idx += 1
    return '\n'.join(out)
