"""Review flags for a single file in a git diff."""
from collections import defaultdict
from dataclasses import dataclass, replace
import fnmatch
import re
import tomllib


@dataclass(frozen=True)
class Flag:
    no: int | None
    kind: str
    text: str


@dataclass(frozen=True)
class Region:
    """Keep safe statements too: deleting their WHERE can make them unsafe."""
    first: int
    last: int
    kind: str
    warning: str = ''
    no: int | None = None


RUST = re.compile(
    r'\s+|//[^\n]*|/\*|(?:br|r)(?P<hash>\#*)"(?P<raw>(?s:.*?))(?:"(?P=hash)|\Z)|'
    r'"(?P<string>(?:\\(?:[\s\S]|\Z)|[^"\\])*)(?:"|\Z)|'
    r'\'(?:\\(?:u\{[\da-fA-F_]+\}|x[\da-fA-F]{2}|.)|[^\'\\\n])\'|r#\w+|\w+|.')
SQL = re.compile(
    r"""\s+|--[^\r\n]*|/\*|'(?:''|[^'])*'|"(?:""|[^"])*"|`[^`]*`|\[[^\]]*\]|\w+|.""")
BLOCK = re.compile(r'/\*|\*/')


def tokens(source, grammar, first=1):
    """Yield (spelling, line) with literals intact and comments skipped."""
    line_comment = '//' if grammar is RUST else '--'
    pos = 0
    while pos < len(source):
        match = grammar.match(source, pos)
        word = match[0]
        end = match.end()
        if word == '/*':
            depth = 1
            end = len(source)
            for mark in BLOCK.finditer(source, match.end()):
                depth += 1 if mark[0] == '/*' else -1
                if not depth:
                    end = mark.end()
                    break
        elif not word.isspace() and not word.startswith(line_comment):
            yield word, first
        first += source.count('\n', pos, end)
        pos = end


SQL_COMMANDS = {'select', 'insert', 'update', 'delete', 'with', 'alter', 'create', 'drop',
                'replace', 'merge', 'truncate', 'values'}


def sql_statements(source, first):
    """Read top-level words only, so a subquery's WHERE cannot guard its parent."""
    words = []
    depth = 0
    for word, no in tokens(source, SQL, first):
        if word == ';':
            if words:
                yield words, no
            words = []
            depth = 0
            continue
        if not depth:
            words.append((word.lower(), no))
        depth = max(0, depth + (word == '(') - (word == ')'))
        last = no + word.count('\n')
    if words:
        yield words, last


def scan_sql(source, first):
    regions = []
    is_sql = False
    for words, last in sql_statements(source, first):
        is_sql |= words[0][0] in SQL_COMMANDS
        command = 0
        if words[0][0] == 'with':
            command = next((i for i, (w, _) in enumerate(words[1:], 1)
                            if w in {'select', 'insert', 'update', 'delete', 'merge'}), 0)
        verb, no = words[command]
        tail = [w for w, _ in words[command + 1:]]
        if (verb == 'update' and 'set' in tail) or (verb == 'delete' and tail[:1] == ['from']):
            warning = '' if 'where' in tail else f'{verb.upper()} thiếu điều kiện WHERE.'
            regions.append(Region(words[0][1], last, 'no-where', warning, no))
    return is_sql, regions


def delimiters(words):
    closes = {'(': ')', '[': ']', '{': '}'}
    ends, stack = {}, []
    for i, word in enumerate(words):
        if word in closes:
            stack.append(i)
        elif stack and word == closes[words[stack[-1]]]:
            ends[stack.pop()] = i
    return ends


def literal_regions(word, no, macro):
    match = RUST.fullmatch(word)
    body = match['raw']
    if body is None:
        body = match['string']
        # CR ends a SQL line comment without advancing the Rust source line.
        escapes = {'n': '\r', 'r': '\r', 't': '\t', '"': '"', "'": "'", '\\': '\\'}
        body = re.sub(r"""\\([nrt"'\\])""", lambda m: escapes[m[1]], body)
        body = body.replace('\\\n', '\n')
    is_sql, regions = scan_sql(body, no)
    if macro:
        # Consume pairs of escaped braces before looking for a placeholder.
        placeholder = any(m[0] not in ('{{', '}}') for m in re.finditer(r'\{\{|\}\}|\{[^{}]*\}', body))
        warning = 'format! chèn giá trị vào câu SQL.' if is_sql and placeholder else ''
        regions.append(Region(*macro, 'sql-format', warning))
    return regions


def rust_scan(source, added, test_file):
    items = list(tokens(source, RUST))
    words = [w for w, _ in items]
    ends = delimiters(words)
    flags, regions, tests = [], [], set()
    test_end = -1
    modules = []
    for i, (word, no) in enumerate(items):
        while modules and modules[-1][1] < i:
            modules.pop()
        if word == 'mod' and words[i + 2:i + 3] == ['{']:
            modules.append((words[i + 1], ends.get(i + 2, i)))
        if word == '#' and i + 1 in ends and words[i + 1] == '[':
            end = ends[i + 1]
            attr = words[i + 2:end]
            if attr[:1] == ['ignore'] and no in added:
                flags.append(Flag(no, 'test-ignored', 'Đã thêm thuộc tính bỏ qua kiểm thử.'))
            name = attr[:attr.index('(')] if '(' in attr else attr
            is_test = name == ['test'] or name[-3:] == [':', ':', 'test']
            if is_test or attr == ['cfg', '(', 'test', ')']:
                j = end + 1
                angles = 0
                while j < len(words):
                    token = words[j]
                    if token in (')', ']', '}', ';') or (token == ',' and not angles):
                        break
                    if token == '{' and not angles:
                        j = ends.get(j, j - 1) + 1
                        break
                    if token == '<':
                        if not angles:
                            angle_start = j
                        angles += 1
                    elif token == '>' and angles and words[j - 1] != '-':
                        angles -= 1
                    if is_test and token == 'fn' and j + 1 < len(words):
                        name = '::'.join([*(name for name, _ in modules), words[j + 1]])
                        tests.add(name)
                    j = ends.get(j, j) + 1
                # An unclosed '<' may be an operator in a discriminant.
                test_end = max(test_end, (angle_start if angles else j) - 1)
        in_test = test_file or i <= test_end
        if no in added and not in_test:
            if word == 'unsafe':
                flags.append(Flag(no, 'unsafe', 'Dòng mới dùng unsafe.'))
            elif ((word == 'unwrap' and words[i + 1:i + 3] == ['(', ')'])
                  or (word == 'expect' and words[i + 1:i + 2] == ['('])
                  or (word == 'panic' and words[i + 1:i + 2] == ['!'])):
                flags.append(Flag(no, 'panic', f'{word} có thể làm chương trình dừng.'))
        if test_file or '"' not in word or word.startswith("'"):
            continue
        macro = None
        if i >= 3 and words[i - 3:i - 1] == ['format', '!'] and i - 1 in ends:
            macro = items[i - 3][1], items[ends[i - 1]][1]
        for region in literal_regions(word, no, macro):
            # Keep the span for matching deletions if an item becomes production code.
            regions.append(replace(region, warning='') if in_test else region)
    return flags, regions, tests


def changed_regions(current, previous, added, old_to_new):
    # Match deletion-only edits through surviving lines of the original statement.
    affected = defaultdict(set)
    for region in previous:
        span = range(region.first, region.last + 1)
        if any(old_to_new[n] is None for n in span):
            affected[region.kind].update(old_to_new[n] for n in span if old_to_new[n] is not None)
    for region in current:
        if region.warning and any(n in added or n in affected[region.kind]
                                  for n in range(region.first, region.last + 1)):
            yield Flag(region.no or region.first, region.kind, region.warning)


DEP_TABLES = ('dependencies', 'dev-dependencies', 'build-dependencies')


def dependency_names(data):
    scopes = [data, data.get('workspace', {}), *data.get('target', {}).values()]
    return {name for scope in scopes for table in DEP_TABLES for name in scope.get(table, {})}


def dependency_flags(old, new):
    try:
        names = dependency_names(tomllib.loads('\n'.join(new))) - dependency_names(tomllib.loads('\n'.join(old)))
    except (tomllib.TOMLDecodeError, TypeError, AttributeError):
        return  # An unreadable manifest still belongs on the review page.
    header = ''
    lines = iter(enumerate(new, 1))
    for no, line in lines:
        if not names:
            break
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        if line.startswith('['):
            header = line
            fragment = header
        else:
            fragment = header + '\n' + line
        while True:
            try:
                here = dependency_names(tomllib.loads(fragment))
                break
            except tomllib.TOMLDecodeError:
                # The full file parsed above. Finish this multiline value.
                fragment += '\n' + next(lines)[1]
        for name in sorted(names & here):
            yield Flag(no, 'dependency', f'Thêm thư viện {name}.')
        names -= here
    for name in sorted(names):
        yield Flag(None, 'dependency', f'Thêm thư viện {name}.')


def file_flags(path, new_file, lines, added, removed, rules):
    for rule in rules:
        if fnmatch.fnmatchcase(path, rule.get('path', '*')):
            pattern = re.compile(rule['pattern'])
            for no in sorted(added):
                if pattern.search(lines[no - 1]):
                    yield Flag(no, 'custom', rule['text'])
    parts = path.split('/')
    if not new_file and 'migrations' in parts[:-1]:
        yield Flag(None, 'migration', 'Tệp migration có từ trước đã thay đổi.')
    test_file = 'tests' in parts[:-1] or parts[-1] == 'tests.rs' or path.endswith(('_tests.rs', '_test.rs'))
    rust = path.endswith('.rs')
    if not (rust or (path.endswith('.sql') and not test_file) or parts[-1] == 'Cargo.toml'):
        return
    old, old_to_new = [], [None]
    for no in range(1, len(lines) + 2):
        lost = removed.get(no, ())
        old.extend(lost)
        old_to_new.extend([None] * len(lost))
        if no <= len(lines) and no not in added:
            old.append(lines[no - 1])
            old_to_new.append(no)
    if parts[-1] == 'Cargo.toml':
        yield from dependency_flags(old, lines)
        return
    if rust:
        flags, current, tests = rust_scan('\n'.join(lines), added, test_file)
        yield from flags
        _, previous, old_tests = rust_scan('\n'.join(old), set(), test_file) if old else ([], [], set())
        for name in sorted(old_tests - tests):
            yield Flag(None, 'test-removed', f'Đã bỏ kiểm thử {name}.')
    else:
        _, current = scan_sql('\n'.join(lines), 1)
        _, previous = scan_sql('\n'.join(old), 1) if removed else (False, [])
    yield from changed_regions(current, previous, added, old_to_new)
