"""A small Markdown renderer for offline review pages."""

import re
from html import escape


HEADING = re.compile(r'^(#{1,6})(?:[ \t]+|$)')
FENCE = re.compile(r'^`{3,}(?=[^`]*\Z)|^~{3,}')
ITEM = re.compile(r'^([ \t]*)([-+*]|[0-9]{1,9}[.)])(?:[ \t]+|$)')
CELL_RULE = re.compile(r':?-{3,}:?')
LINK = re.compile(r'(?ai:https?)://[^\s/\\?#][^\s\\]*')
TICKS = re.compile(r'`+')
SPECIAL = re.compile(r'`+|\*+|_+|!\[|\[|\\')


def _code_spans(text):
    # Index matching runs once so unclosed spans never rescan the line.
    spans = {}
    nearest = {}
    for run in reversed(list(TICKS.finditer(text))):
        length = run.end() - run.start()
        if length in nearest:
            spans[run.start()] = nearest[length]
        nearest[length] = run.start()
    return spans


def _pairs(text):
    ends = {}
    stacks = {'[': [], '(': []}
    for pos, char in enumerate(text):
        if char in stacks:
            stacks[char].append(pos)
        elif char in '])':
            stack = stacks['[' if char == ']' else '(']
            if stack:
                ends[stack.pop()] = pos
    return ends


def _emphasis(out, stack, mark, before, after):
    if mark[0] == '_' and before.isalnum() and after.isalnum():
        out.append(mark)
        return
    # Keep unmatched openers as text. Replace them in place when they close.
    left = len(mark)
    if before and not before.isspace():
        while stack and left:
            opener, index = stack[-1]
            if opener[0] != mark[0] or len(opener) > left:
                break
            stack.pop()
            tag = 'b' if len(opener) == 2 else 'em'
            out[index] = f'<{tag}>'
            out.append(f'</{tag}>')
            left -= len(opener)
    if after and not after.isspace():
        while left:
            length = 1 if left % 2 else 2
            opener = mark[0] * length
            stack.append((opener, len(out)))
            out.append(opener)
            left -= length
    elif left:
        out.append(mark[0] * left)


def _inline(text, links=True):
    spans = _code_spans(text)
    pairs = _pairs(text) if '](' in text else {}
    out = []
    emphasis = []
    pos = 0
    while match := SPECIAL.search(text, pos):
        start, end = match.span()
        out.append(escape(text[pos:start]))
        mark = match[0]
        pos = end
        if mark.startswith('`') and start in spans:
            close = spans[start]
            out.extend(('<code>', escape(text[end:close]), '</code>'))
            pos = close + len(mark)
            continue
        if mark == '![' or (links and mark == '['):
            close = pairs.get(end - 1)
            if close is not None and text.startswith('(', close + 1) and close + 1 in pairs:
                pos = pairs[close + 1] + 1
                label = text[end:close]
                target = text[close + 2:pos - 1]
                if mark == '![':
                    out.append(escape(label))
                elif LINK.fullmatch(target) and all(ord(ch) >= 32 and ord(ch) != 127 for ch in target):
                    out.extend((f'<a href="{escape(target)}" rel="noopener">',
                                _inline(label, links=False), '</a>'))
                else:
                    out.append(escape(text[start:pos]))
                continue
        if mark == '\\' and end < len(text) and text[end] in r'\`*_{}[]()#+-.!|>':
            out.append(escape(text[end]))
            pos += 1
            continue
        if mark[0] in '*_' and len(mark) <= 3:
            before = text[start - 1] if start else ''
            after = text[end:end + 1]
            _emphasis(out, emphasis, mark, before, after)
            continue
        out.append(escape(mark))
    out.append(escape(text[pos:]))
    return ''.join(out)


def _cells(line):
    """Split a table row, keeping escaped pipes and code spans together."""
    text = line.strip()
    spans = _code_spans(text)
    cells = []
    first = pos = 0
    while pos < len(text):
        if text[pos] == '\\':
            pos += 2
        elif text[pos] == '`':
            run = TICKS.match(text, pos)
            pos = spans.get(pos, pos) + run.end() - run.start()
        elif text[pos] == '|':
            if pos > 0:
                cells.append(text[first:pos].strip())
            first = pos = pos + 1
        else:
            pos += 1
    if first < len(text):
        cells.append(text[first:].strip())
    return cells


def _table_header(lines, i):
    if i + 1 >= len(lines) or '|' not in lines[i] or '|' not in lines[i + 1]:
        return None
    if _indent(lines[i + 1]) >= 4:
        return None
    rules = _cells(lines[i + 1])
    if rules and all(CELL_RULE.fullmatch(cell) for cell in rules):
        cells = _cells(lines[i])
        if len(cells) == len(rules):
            return cells
    return None


def _row(cells, tag):
    return '<tr>' + ''.join(f'<{tag}>{_inline(cell)}</{tag}>' for cell in cells) + '</tr>'


def _rule(text):
    if text[:1] not in ('-', '*', '_'):
        return False
    marks = ''.join(text.split())
    return len(marks) >= 3 and marks.count(marks[0]) == len(marks)


def _indent(line):
    prefix = line[:len(line) - len(line.lstrip(' \t'))]
    return len(prefix.expandtabs(4))


def _dedent(line, width):
    pos = column = 0
    while column < width and pos < len(line) and line[pos] in ' \t':
        column += 4 - column % 4 if line[pos] == '\t' else 1
        pos += 1
    return ' ' * max(0, column - width) + line[pos:]


def _fenced(lines, i, marker, container, indent):
    body = []
    i += 1
    while i < len(lines):
        line = lines[i]
        spaces = _indent(line)
        if spaces < container and line.strip():
            break  # An unclosed fence ends with its list item.
        stripped = line.strip()
        if spaces <= container + 3 and stripped.startswith(marker) and not stripped.strip(marker[0]):
            i += 1
            break
        body.append(_dedent(line, indent))
        i += 1
    return '<pre><code>' + escape('\n'.join(body)) + '</code></pre>', i


def _list(lines, i):
    out = []
    stack = []
    end = i
    while i < len(lines):
        line = lines[i]
        if not line.strip():
            i += 1
            continue
        item = ITEM.match(line)
        if not item:
            indent = _indent(line)
            while stack and indent < stack[-1][2]:
                out.append(f'</li></{stack.pop()[1]}>')
            if not stack:
                break
            container = stack[-1][2]
            if indent <= container + 3 and (fence := FENCE.match(line.strip())):
                block, i = _fenced(lines, i, fence[0], container, indent)
                out.append(block)
            else:
                out.extend((' ', _inline(line.strip())))
                i += 1
            end = i
            continue
        if _rule(line.strip()):
            break
        indent = len(item[1].expandtabs(4))
        tag = 'ol' if item[2][0].isdigit() else 'ul'
        if stack and indent <= stack[0][0] and (indent, tag) != stack[0][:2]:
            break
        while stack and (indent < stack[-1][0] or
                         (indent == stack[-1][0] and tag != stack[-1][1])):
            out.append(f'</li></{stack.pop()[1]}>')
        if stack and indent == stack[-1][0]:
            out.append('</li>')
            stack.pop()
        else:
            out.append(f'<{tag}>')
        container = len(line[:item.end()].expandtabs(4))
        stack.append((indent, tag, container))
        content = line[item.end():]
        out.append('<li>')
        if fence := FENCE.match(content):
            block, i = _fenced(lines, i, fence[0], container, container)
            out.append(block)
        else:
            out.append(_inline(content))
            i += 1
        end = i
    while stack:
        out.append(f'</li></{stack.pop()[1]}>')
    return ''.join(out), end


def _blocks(lines, added, depth=0):
    blocks = []
    i = 0
    while i < len(lines):
        first = i
        text = lines[i].strip()
        if not text:
            i += 1
            continue
        indent = _indent(lines[i])
        if indent >= 4:
            i += 1
            end = i
            while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) >= 4):
                if lines[i].strip():
                    end = i + 1
                i += 1
            i = end
            body = '\n'.join(_dedent(line, 4) for line in lines[first:i])
            block = '<pre><code>' + escape(body) + '</code></pre>'
        elif fence := FENCE.match(text):
            block, i = _fenced(lines, i, fence[0], 0, indent)
        elif heading := HEADING.match(text):
            tag = 'h' + str(len(heading[1]))
            title = text[heading.end():]
            trimmed = title.rstrip('#')
            if not trimmed or trimmed[-1].isspace():
                title = trimmed.rstrip()
            block = f'<{tag}>{_inline(title)}</{tag}>'
            i += 1
        elif text.startswith('>') and depth < 16:
            # Bound container nesting; excess quote markers remain readable text.
            quoted = []
            while i < len(lines) and _indent(lines[i]) < 4 and (line := lines[i].lstrip()).startswith('>'):
                quoted.append(line[1:].removeprefix(' '))
                i += 1
            block = '<blockquote>' + _blocks(quoted, set(), depth + 1) + '</blockquote>'
        elif _rule(text):
            block = '<hr>'
            i += 1
        elif ITEM.match(lines[i]):
            block, i = _list(lines, i)
        elif header := _table_header(lines, i):
            rows = [_row(header, 'th')]
            i += 2
            while i < len(lines) and _indent(lines[i]) < 4 and '|' in lines[i]:
                rows.append(_row(_cells(lines[i]), 'td'))
                i += 1
            block = '<table>' + ''.join(rows) + '</table>'
        else:
            i += 1
            while i < len(lines):
                line = lines[i].strip()
                if (not line or _indent(lines[i]) >= 4 or line.startswith('>') or HEADING.match(line) or FENCE.match(line)
                        or _rule(line) or ITEM.match(lines[i]) or _table_header(lines, i)):
                    break
                i += 1
            block = '<p>' + _inline('\n'.join(lines[first:i])) + '</p>'
        if added and any(no in added for no in range(first + 1, i + 1)):
            block = f'<div class="new">{block}</div>'
        blocks.append(block)
    return '\n'.join(blocks)


def markdown(lines: list[str], added: set[int]) -> str:
    """Render head lines and mark top-level blocks containing a 1-based added line."""
    return _blocks(lines, added)
