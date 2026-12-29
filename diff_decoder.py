"""Turns a branch's diff into one page to read, ordered by risk and cut by function.

python diff_decoder.py <repo> [--base main] [--head HEAD] [--notes notes.json] [--out page.html] [--hashes]

notes.json (all optional): title, flow [steps], rules [{path, level, unless}], functions [{path, fn, level, say [lines], note, hash}], flags [{pattern, text, path}], rules_checked [{text, test, broken_on}].
Levels: 1 read the code, 2 read the description, 3 try it in the app, 4 names only. 0 is "nobody sorted this yet".
"""
import argparse, ast, fnmatch, hashlib, html, io, json, os, re, stat, subprocess
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from itertools import groupby, islice, pairwise
from pathlib import Path
from urllib.parse import quote

from flags import BLOCK, Flag, RUST, delimiters, file_flags, rust_scan, tokens
from markdown import markdown

FN = re.compile(r'^\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+|const\s+|async\s+|unsafe\s+|extern\s+"[^"]*"\s+)*fn\s+((?:r#)?\w+)')
HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
DIFF_OPTIONS = ('--no-renames', '--no-color', '--no-ext-diff', '--no-textconv', '--no-relative')
FLAG_ORDER = {kind: rank for rank, kind in enumerate((
    'no-where', 'sql-format', 'migration', 'test-removed', 'test-ignored',
    'dependency', 'custom', 'panic', 'unsafe',
))}


@dataclass
class Line:
    no: int | None
    kind: str  # '+', '-' or ' '
    text: str
    old_no: int | None = None
    hunk: int | None = None


@dataclass
class FilePatch:
    path: bytes
    new_file: bool = False
    deleted: bool = False
    binary: bool = False
    lines: list[Line] = field(default_factory=list)
    additions: int = 0
    removals: int = 0


@dataclass(frozen=True)
class Call:
    name: str
    mark: str | None
    sure: bool


@dataclass
class Piece:
    """One function, or what changed in a file outside its functions (name '')."""
    path: str
    name: str
    new_file: bool
    lines: list = field(default_factory=list)
    level: int = 0
    say: list = field(default_factory=list)
    note: str = ''
    hash: str = ''
    stale: bool = False
    mark: str = ''
    flags: list[Flag] = field(default_factory=list)
    calls: list[Call] = field(default_factory=list)
    called_by: list[Call] = field(default_factory=list)
    editor_href: str | None = None
    disk_changed: bool = False
    preview: str | None = None
    binary: bool = False

    @property
    def added(self):
        return sum(l.kind == '+' for l in self.lines)

    @property
    def removed(self):
        return sum(l.kind == '-' for l in self.lines)


def git_bytes(repo, *args, data=None):
    out = subprocess.run(['git', '-c', 'core.quotepath=false', *args], cwd=repo, input=data, capture_output=True, timeout=60)
    if out.returncode:
        raise ValueError(out.stderr.decode('utf-8', 'replace').strip())
    return out.stdout


def git(repo, *args):
    return git_bytes(repo, *args).decode('utf-8', 'replace')


def lines_of(text):
    lines = [l.rstrip('\r') for l in text.split('\n')]
    return lines[:-1] if lines and lines[-1] == '' else lines


def disk_path(root: Path, path: str) -> Path | None:
    parts = path.split('/')
    if path.startswith('/') or '..' in parts or '\x00' in path:
        return None
    if os.name == 'nt':
        if '\\' in path or ':' in path:
            return None
        for part in parts:
            if part in ('', '.'):
                continue
            if hasattr(os.path, 'isreserved'):
                reserved = os.path.isreserved(part)
            else:
                reserved = part.endswith(('.', ' ')) or Path(part).is_reserved()
            if reserved:
                return None
    return root / path


def editor_file(root, path):
    target = disk_path(root, path)
    if target is None or target == root:
        return None
    # A checkout can contain symlinks or Windows junctions pointing outside it.
    current = root
    try:
        for part in target.relative_to(root).parts:
            current /= part
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                return None
        if stat.S_ISREG(info.st_mode):
            return quote(target.as_posix().lstrip('/'), safe='/:')
    except OSError:
        pass
    return None


def rust_sources(repo, head):
    blobs = {}
    for entry in git_bytes(repo, 'ls-tree', '-rz', head).decode('utf-8', 'surrogateescape').split('\0'):
        info, _, path = entry.partition('\t')
        if path.endswith('.rs') and info.startswith('100'):
            blobs[path] = info.split()[2]
    if not blobs:
        return {}
    data = ''.join(oid + '\n' for oid in blobs.values()).encode('ascii')
    batch = io.BytesIO(git_bytes(repo, 'cat-file', '--batch', data=data))
    sources = {}
    for path, oid in blobs.items():
        header = batch.readline().split()
        if len(header) != 3 or header[:2] != [oid.encode('ascii'), b'blob']:
            raise ValueError(f'Cannot read Rust source at {head}:{path}')
        sources[path] = batch.read(int(header[2])).decode('utf-8', 'replace')
        batch.read(1)  # newline after the blob
    return sources


def check_rules(repo, head, notes, sources=None):
    rules = notes.get('rules_checked', [])
    names = set()
    if any(rule.get('test') for rule in rules):
        if sources is None:
            sources = rust_sources(repo, head)
        for source in sources.values():
            _, _, tests = rust_scan(source, set(), False)
            names.update(tests)
            names.update(name.rsplit('::', 1)[-1] for name in tests)
    return [dict(text=rule['text'], test=rule.get('test'), broken_on=rule.get('broken_on'),
                 found=rule.get('test') in names) for rule in rules]


def changes(repo, base, head):
    """Keep changed rows in patch order, including their old and new line numbers."""
    files, left, right = [], 0, 0
    patch = git_bytes(repo, 'diff', *DIFF_OPTIONS, '-U0', '--src-prefix=a/', '--dst-prefix=b/',
                      '--submodule=short', '--ignore-submodules=none', '--inter-hunk-context=0',
                      f'{base}...{head}', '--')
    for raw in patch.split(b'\n'):
        line = raw.decode('utf-8', 'replace')
        # Counted, because a removed SQL comment looks like a file header.
        if left and line.startswith('-'):
            left -= 1
            file.lines.append(Line(None, '-', line[1:].rstrip('\r'), old_no=old_no, hunk=at))
            old_no += 1
        elif right and line.startswith('+'):
            right -= 1
            file.lines.append(Line(no, '+', line[1:].rstrip('\r'), hunk=at))
            no += 1
        elif line.startswith('diff --git '):
            # With renames off, the two paths differ only in the a/ and b/ prefixes.
            header = raw.removeprefix(b'diff --git ')
            path = header[len(header) // 2 + 1:]
            if path.startswith(b'"'):
                path = ast.literal_eval(path.decode('latin1')).encode('latin1')
            file = FilePatch(path[2:])
            files.append(file)
        elif line.startswith('new file mode '):
            file.new_file = True
        elif line.startswith('deleted file mode '):
            file.deleted = True
        elif line.startswith('Binary files '):
            file.binary = True
        elif m := HUNK.match(line):
            left, right = (int(n) if n is not None else 1 for n in (m[2], m[4]))
            file.removals += left
            file.additions += right
            old_no = int(m[1])
            no = int(m[3])
            at = no if right else no + 1
    return files


def functions(lines):
    """Return 1-based function spans including the docs and attributes above."""
    items = list(tokens('\n'.join(lines), RUST))
    words = [word for word, _ in items]
    ends = delimiters(words)
    found, last = [], 0
    for i, (word, no) in enumerate(items):
        if no <= last or word != 'fn':
            continue
        match = FN.match(lines[no - 1])
        if not match or words[i + 1:i + 2] != [match[1]]:
            continue
        first = no
        while first > last + 1 and lines[first - 2].lstrip().startswith(('///', '#[')):
            first -= 1

        j, angles = i + 2, 0
        while j < len(words):
            token = words[j]
            if token == ';':
                break
            if token == '{' and not (angles and words[j - 1] in ('<', ',')):
                j = ends.get(j, len(words))
                break
            if token in ('(', '[', '{'):
                j = ends.get(j, len(words))
            elif token == '<':
                angles += 1
            elif token == '>' and angles and words[j - 1] != '-':
                angles -= 1
            j += 1
        last = items[j][1] if j < len(items) else len(lines)
        found.append((match[1], first, last))
    return found


def level_of(piece, rules):
    for rule in rules:
        if fnmatch.fnmatch(piece.path, rule['path']):
            if rule['level'] == 4 and not piece.new_file:
                return 1  # a test that was there before has changed
            if rule.get('unless') and re.search(rule['unless'], '\n'.join(l.text for l in piece.lines)):
                return 0
            return rule['level']
    return 0 if piece.new_file else 1


def link_calls(found, sources):
    by_name = defaultdict(list)
    for piece in found:
        if piece.name:
            by_name[piece.name].append(piece)
    if len(by_name) < 2:
        return

    definitions = Counter()
    for source in sources.values():
        previous = ''
        for word, _ in tokens(source, RUST):
            if previous == 'fn' and word in by_name:
                definitions[word] += 1
            previous = word

    for caller in found:
        if not caller.name:
            continue
        source = '\n'.join(line.text for line in caller.lines if line.kind != '-')
        words = [word for word, _ in tokens(source, RUST)]
        direct = {}
        for i, name in enumerate(words[:-1]):
            if name not in by_name or name == caller.name or words[i + 1] != '(' or words[i - 1] == 'fn':
                continue
            if words[i - 2:i] == [':', ':']:
                bare_or_self = words[i - 3] == 'Self'
            elif words[i - 1] == '.':
                bare_or_self = words[i - 2] in ('self', '.')
            else:
                bare_or_self = True
            direct[name] = direct.get(name, False) or bare_or_self
        for name, bare_or_self in direct.items():
            targets = by_name[name]
            if len(targets) != 1:
                caller.calls.append(Call(name, None, False))
                continue
            target = targets[0]
            sure = bare_or_self and definitions[name] == 1
            caller.calls.append(Call(name, target.mark, sure))
            target.called_by.append(Call(caller.name, caller.mark, sure))


def split_patch(patch, path, source, flag_rules):
    new_file = patch.new_file
    if source is None and not (patch.deleted or patch.binary):
        piece = Piece(path, '', new_file, lines=patch.lines)
        content = ''.join(line.text + '\n' for line in patch.lines if line.kind == '+')
        piece.hash = hashlib.sha256(content.encode('utf-8')).hexdigest()[:12]
        return [piece]

    text = lines_of(source) if source is not None else []
    added = {line.no: line.hunk for line in patch.lines if line.kind == '+'}
    removed = defaultdict(list)
    for line in patch.lines:
        if line.kind == '-':
            removed[line.hunk].append(line.text)
    spans = functions(text) if path.endswith('.rs') else []
    owner = {no: k for k, (_, first, last) in enumerate(spans) for no in range(first, last + 1)}
    # A note covers every function with the same name, even unchanged ones.
    hashes = defaultdict(hashlib.sha256)
    for no, line in enumerate(text, 1):
        name = spans[owner[no]][0] if no in owner else ''
        hashes[name].update((line + '\n').encode('utf-8'))
    flags = list(file_flags(path, new_file, text, added, removed, flag_rules))
    flagged = {f.no for f in flags if f.no is not None}
    touched = {owner[no] for no in added.keys() | removed.keys() | flagged if no in owner}
    rest = Piece(path, '', new_file, binary=patch.binary)
    if source is not None and path.lower().endswith('.md'):
        rest.preview = markdown(text, set(added))
    parts = {k: Piece(path, spans[k][0], new_file) for k in sorted(touched)}
    old_no = 1
    for no in range(1, len(text) + 2):
        piece = parts.get(owner.get(no), rest)
        for lost in removed.get(no, ()):
            piece.lines.append(Line(None, '-', lost, old_no=old_no, hunk=no))
            old_no += 1
        if no <= len(text):
            if no in added:
                piece.lines.append(Line(no, '+', text[no - 1], hunk=added[no]))
            else:
                if no in flagged or piece is not rest:
                    piece.lines.append(Line(no, ' ', text[no - 1], old_no=old_no))
                old_no += 1
    file_piece = rest if rest.lines or not parts else next(iter(parts.values()))
    for flag in flags:
        piece = parts.get(owner.get(flag.no), rest) if flag.no is not None else file_piece
        piece.flags.append(flag)
    result = []
    for piece in [rest, *parts.values()]:
        if piece.lines or not (added or removed):
            piece.hash = hashes[piece.name].hexdigest()[:12]
            result.append(piece)
    return result


def pieces(repo, base, head, notes, sources=None):
    rules, descriptions = notes.get('rules', []), notes.get('functions', [])
    for entry in [*rules, *descriptions]:
        level = entry.get('level')
        if type(level) is not int or not 0 <= level <= 4:
            raise ValueError(f'notes level must be an integer from 0 to 4, got {level!r}')
    inside, _, cdup = git(repo, 'rev-parse', '--is-inside-work-tree', '--show-cdup').partition('\n')
    root = Path(repo, cdup.rstrip('\n')).resolve() if inside == 'true' else None
    dirty = set()
    if root is not None:
        dirty = set(git(repo, 'diff', *DIFF_OPTIONS, '--name-only', '-z', head, '--').split('\0'))
    found = []
    for patch in changes(repo, base, head):
        path = patch.path.decode('utf-8', 'backslashreplace')
        readable_path = path.encode('utf-8') == patch.path
        source = None
        if not patch.deleted and not patch.binary and readable_path:
            if path.endswith('.rs') and sources is None:
                sources = rust_sources(repo, head)
            if sources and path in sources:
                source = sources[path]
            else:
                try:
                    source = git(repo, 'cat-file', 'blob', f'{head}:{path}')
                except (ValueError, OSError):
                    pass  # The patch still has both sides of every change.
        cards = split_patch(patch, path, source, notes.get('flags', []))
        counts = sum(card.added for card in cards), sum(card.removed for card in cards)
        if counts != (patch.additions, patch.removals):
            raise ValueError(f'{path}: cards show +{counts[0]} -{counts[1]}, '
                             f'patch has +{patch.additions} -{patch.removals}')
        editor_path = editor_file(root, path) if root is not None and readable_path else None
        for piece in cards:
            if editor_path is not None:
                line = next((row.no if row.kind == '+' else row.hunk
                             for row in piece.lines if row.kind != ' '), 1)
                piece.editor_href = f'vscode://file/{editor_path}:{line}'
                piece.disk_changed = path in dirty or patch.deleted or (source is None and not patch.binary)
        found.extend(cards)
    seen = defaultdict(int)
    for piece in found:
        shown = json.dumps([piece.path, piece.name, [(l.kind, l.text) for l in piece.lines]])
        seen[shown] += 1
        piece.mark = hashlib.sha256(f'{shown}\n{seen[shown]}'.encode('utf-8')).hexdigest()[:16]
        piece.level = level_of(piece, rules)
    for about in descriptions:
        hits = [p for p in found if (p.path, p.name) == (about['path'], about['fn'])]
        if not hits:
            raise ValueError(f'notes describe {about["path"]} · {about["fn"]}, which the diff does not touch')
        for piece in hits:
            piece.level, piece.say, piece.note = about['level'], about.get('say', []), about.get('note', '')
            piece.stale = 'hash' in about and about['hash'] != piece.hash
    link_calls(found, sources or {})
    return found


esc = html.escape
LEVELS = [
    (0, 'Chưa xếp loại', 'Tool không biết đây là gì. Xem qua, rồi khai báo trong file ghi chú.'),
    (1, 'Đọc code thật', 'Quyền, dữ liệu, và những dòng sửa vào file có từ trước.'),
    (2, 'Đọc mã giả', 'Tải, lưu, xoá trong giao diện. Chỗ nào lạ thì mở code.'),
    (3, 'Chạy thử', 'Vẽ giao diện và chữ. Xem trên app, không cần đọc code.'),
    (4, 'Đọc tên test', 'Test mới. Tên test nói app hứa điều gì.'),
]
CSS = '''
html{color-scheme:light}:root{--bg:#f6f6f7;--card:#fff;--fg:#1c1c1e;--dim:#6e6e73;--line:#e5e5e7;--soft:#f6f6f7;--add:#dff4e5;--del:#fce5e5;--mark:#b25000}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 "Segoe UI",system-ui,sans-serif}
main{max-width:1400px;margin:0 auto;padding:32px 24px 80px}h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:0}
.dim,.sum{color:var(--dim)}.flow{margin:20px 0 0}.flow b{font-weight:600}
.columns{display:none;gap:8px;margin-top:16px}.columns button,.views button{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:4px 10px;cursor:pointer}
.columns [aria-pressed="true"],.views [aria-pressed="true"]{border-color:var(--dim);font-weight:600}
.views{display:flex;gap:4px;font-size:13px}
.rules{margin-top:20px;text-align:left}.rules th,.rules td{padding:6px 12px 6px 0}.rules td{font-weight:normal}.missing{color:#a51e24}
.level-index{display:flex;flex-wrap:wrap;gap:8px 20px;margin-top:20px}.level-index a{color:inherit;text-underline-offset:3px}
section{margin-top:44px;border-top:1px solid var(--line);padding-top:18px}.head{display:flex;gap:12px;align-items:baseline}
.head .n{margin-left:auto;color:var(--dim);white-space:nowrap}
.warn h2{color:var(--mark)}.fn{margin-top:16px;background:var(--card);border:1px solid var(--line);border-radius:10px}
.bar{position:sticky;top:0;z-index:1;display:flex;align-items:baseline;gap:4px 16px;flex-wrap:wrap;padding:8px 16px;background:var(--card);border-bottom:1px solid var(--line);border-radius:10px 10px 0 0}
.bar strong{overflow-wrap:anywhere}.bar .size{color:var(--dim);white-space:nowrap;margin-right:auto}
.bar .act{color:inherit;font-size:13px;white-space:nowrap;text-underline-offset:2px}
.file-view main{max-width:none}
.file-view main>section{margin-top:0;border:0;padding:0}
.file-view main>section:not(:has(.fn:not([hidden]))),
.file-view main>section>:is(.head,.sum),.file-view main>section>details>summary,
.file-view main>:is(.flow,.level-index,.rules){display:none}
.fn-body{padding:12px 16px 16px}.fn h3{font-size:16px;margin:0;font-weight:600}.where{color:var(--dim);font-size:13px;overflow-wrap:anywhere}
.where a{color:inherit;text-underline-offset:2px}
.say{margin-top:8px;overflow-wrap:anywhere}table{border-collapse:collapse;width:100%}td{vertical-align:top;padding:6px 0;border-bottom:1px solid var(--line)}
td+td{padding-left:14px;font-weight:600}.note{margin:12px 0 0;color:var(--mark)}
.code{margin:8px 0 0;padding:8px 0;background:var(--soft);border-radius:8px;font:13.5px/1.6 Consolas,ui-monospace,monospace;white-space:pre-wrap;overflow-wrap:anywhere}
.code span{position:relative;display:block;min-width:0;padding:0 12px 0 60px}
.code i{position:absolute;left:0;width:60px;padding-right:20px;text-align:right;color:var(--dim);font-style:normal;user-select:none}
.code b{font-weight:normal}
.code .k{color:#68259a}.code .t{color:#005e63}.code .f{color:#17469d}.code .s{color:#8c3d13}.code .c{color:#4d5a50}
.code .twin{display:none}
@media(min-width:900px){
    .columns{display:flex}
    :root:not([data-cols="1"]) .sides{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));column-gap:1px;background:linear-gradient(var(--line),var(--line)) center/1px 100% no-repeat var(--soft)}
    :root:not([data-cols="1"]) .sides span{grid-row:var(--r);grid-column:2}
    :root:not([data-cols="1"]) .sides :is(.del,.twin){display:block;grid-column:1}
}
.add{background:var(--add)}.del{background:var(--del)}
.add::before{content:"+";color:#17632d}.del::before{content:"−";color:#a51e24}
.add::before,.del::before{position:absolute;top:0;left:45px;user-select:none}
summary{cursor:pointer;color:var(--dim)}.fn details{margin-top:6px}
.flags{color:#a51e24;margin:8px 0}.flags ul{margin:0;padding-left:22px}.flagged{box-shadow:inset 3px 0 #b4232b;background:#ffedbf}
.preview{margin-top:12px;max-width:100%;overflow-x:auto;overflow-wrap:anywhere;line-height:1.6}
.preview :is(h1,h2,h3,h4,h5,h6,p,ul,ol,blockquote,pre,table){margin:.65em 0}
.preview .new{border-left:3px solid #38965b;padding-left:12px}
.preview blockquote{border-left:3px solid var(--line);padding-left:12px;color:var(--dim)}
.preview pre,.preview code{background:var(--soft);border-radius:4px}
.preview pre{padding:10px;overflow-x:auto}.preview :is(th,td){border:1px solid var(--line);padding:4px 8px;text-align:left}
.preview td{font-weight:normal}.preview th{background:var(--soft)}
'''
SCRIPT = '''
const columnButtons = document.querySelectorAll('.columns button');
function setColumns(cols) {
    document.documentElement.dataset.cols = cols;
    for (const button of columnButtons) {
        button.setAttribute('aria-pressed', String(button.dataset.cols === cols));
    }
}
let cols = '2';
try {
    if (localStorage.getItem('dd:cols') === '1') cols = '1';
} catch {}
setColumns(cols);
for (const button of columnButtons) {
    button.addEventListener('click', () => {
        setColumns(button.dataset.cols);
        try {
            localStorage.setItem('dd:cols', button.dataset.cols);
        } catch {}
    });
}
const boxes = Array.from(document.querySelectorAll('input[data-mark]'));
const count = document.getElementById('read-count');
function updateReadCount() {
    count.textContent = `đã đọc ${boxes.filter(box => box.checked).length}/${boxes.length}`;
}
for (const box of boxes) {
    const key = 'dd:' + box.dataset.mark;
    try {
        box.checked = localStorage.getItem(key) === '1';
    } catch {}
    box.addEventListener('change', () => {
        try {
            if (box.checked) localStorage.setItem(key, '1');
            else localStorage.removeItem(key);
        } catch {}
        updateReadCount();
    });
}
updateReadCount();
window.addEventListener('storage', event => {
    try {
        if (event.storageArea !== localStorage) return;
        for (const box of boxes) {
            const key = 'dd:' + box.dataset.mark;
            if (event.key === null || event.key === key) {
                box.checked = localStorage.getItem(key) === '1';
            }
        }
        updateReadCount();
    } catch {}
});
const cards = Array.from(document.querySelectorAll('.fn[data-file]'));
for (const card of cards) {
    const buttons = card.querySelectorAll('.views button');
    for (const button of buttons) {
        button.addEventListener('click', () => {
            for (const other of buttons) other.setAttribute('aria-pressed', String(other === button));
            for (const panel of card.querySelectorAll('[data-panel]')) {
                panel.hidden = panel.dataset.panel !== button.dataset.view;
            }
        });
    }
}
const pageTitle = document.title;
const openedForFile = new Set();
function openForFile(details) {
    if (details.open) return;
    details.open = true;
    openedForFile.add(details);
}
function revealTarget() {
    const target = document.getElementById(location.hash.slice(1));
    if (!target) return;
    for (let parent = target.parentElement; parent; parent = parent.parentElement) {
        if (parent.tagName === 'DETAILS') parent.open = true;
    }
    target.scrollIntoView();
}
function showHash() {
    const file = location.hash.startsWith('#file-') ? location.hash.slice(6) : '';
    const selected = cards.find(card => card.dataset.file === file);
    document.documentElement.classList.toggle('file-view', Boolean(selected));
    document.title = selected ? selected.querySelector('.bar strong').textContent : pageTitle;
    for (const details of openedForFile) details.open = false;
    openedForFile.clear();
    for (const card of cards) {
        card.hidden = Boolean(selected) && card.dataset.file !== file;
        if (!selected || card.hidden) continue;
        const group = card.closest('details');
        if (group) openForFile(group);
        for (const details of card.querySelectorAll('details')) openForFile(details);
    }
    if (!selected) revealTarget();
}
window.addEventListener('hashchange', showHash);
showHash();
'''


RUST_KEYWORDS = frozenset('''
    Self abstract as async await become box break const continue crate do dyn else enum extern
    false final fn for gen if impl in let loop match mod move mut override priv pub ref return
    self static struct super trait true try type typeof union unsafe unsized use virtual where
    while yield
'''.split())
RUST_TYPES = frozenset('bool char f32 f64 i8 i16 i32 i64 i128 isize str u8 u16 u32 u64 u128 usize'.split())
RUST_COLOUR_STRING = re.compile(
    r'(?:b|c)?r(?P<hash>#*)".*?(?:"(?P=hash)|\Z)|'
    r'(?:b|c)?"(?:\\.|[^"\\])*(?:"|\\?\Z)', re.DOTALL)
RUST_LIFETIME = re.compile(r"'[^\W\d]\w*")


def _is_rust_type(name):
    return name in RUST_TYPES or (name != 'Self' and name.removeprefix('r#')[:1].isupper())


def _rust_colour_tokens(source):
    pos = 0
    while pos < len(source):
        if match := RUST_COLOUR_STRING.match(source, pos):
            end, kind = match.end(), 's'
        else:
            match = RUST.match(source, pos)
            word = match[0]
            end, kind = match.end(), ''
            if word == '/*':
                depth = 1
                end, kind = len(source), 'c'
                for mark in BLOCK.finditer(source, match.end()):
                    depth += 1 if mark[0] == '/*' else -1
                    if not depth:
                        end = mark.end()
                        break
            elif word.startswith('//'):
                kind = 'c'
            elif word.startswith("'") and word != "'":
                kind = 's'
            elif word == 'b' and source.startswith("'", end):
                char = RUST.match(source, end)
                if char[0] != "'":
                    end, kind = char.end(), 's'
            elif word == "'" and (lifetime := RUST_LIFETIME.match(source, pos)):
                end = lifetime.end()
            elif word == '!' and source.startswith('=', end):
                end += 1
        yield source[pos:end], kind
        pos = end


def colour(lines: list[str]) -> list[str]:
    """Escape Rust source and give each line its own syntax tags."""
    parts = list(_rust_colour_tokens('\n'.join(lines)))
    words = [i for i, (word, kind) in enumerate(parts) if kind != 'c' and not word.isspace()]
    words.append(len(parts))
    previous = ''
    for index, next_index in pairwise(words):
        word, kind = parts[index]
        if not kind and word.removeprefix('r#').isidentifier():
            following = parts[next_index][0] if next_index < len(parts) else ''
            if word in RUST_KEYWORDS:
                kind = 'k'
            elif previous == 'fn' or following in ('(', '!'):
                kind = 'f'
            elif _is_rust_type(word):
                kind = 't'
            parts[index] = word, kind
        previous = word

    rendered = []
    for word, kind in parts:
        escaped = esc(word)
        if kind:
            escaped = '\n'.join(f'<b class="{kind}">{part}</b>' if part else ''
                                for part in escaped.split('\n'))
        rendered.append(escaped)
    fragments = iter(''.join(rendered).split('\n'))
    return ['\n'.join(islice(fragments, line.count('\n') + 1)) for line in lines]


def _colour_piece(lines):
    rendered = [''] * len(lines)
    for removed in (False, True):
        side = [(index, line.old_no if removed else line.no, line.text)
                for index, line in enumerate(lines) if (line.kind == '-') == removed]
        first = 0
        while first < len(side):
            end = first + 1
            while end < len(side):
                previous = side[end - 1][1]
                if previous is None or side[end][1] != previous + 1:
                    break
                end += 1
            run = side[first:end]
            for (index, _, _), text in zip(run, colour([text for _, _, text in run])):
                rendered[index] = text
            first = end
    return rendered


def code(piece):
    kinds = {'+': 'add', '-': 'del', ' ': ''}
    flagged = {flag.no for flag in piece.flags if flag.no is not None}
    present = {line.kind for line in piece.lines}
    # Firefox clamps explicit grid row numbers on very long diffs.
    sides = len(piece.lines) <= 9999 and (len(present) > 1 or ' ' in present)
    texts = iter(_colour_piece(piece.lines) if piece.path.endswith('.rs')
                 else (esc(line.text) for line in piece.lines))
    rows = []
    row = 0
    for _, lines in groupby(piece.lines, key=lambda line: (line.hunk, line.kind == ' ')):
        offsets = {'+': 0, '-': 0}
        for line in lines:
            if line.kind == ' ':
                row += 1
                line_row = row
            else:
                offsets[line.kind] += 1
                line_row = row + offsets[line.kind]
            kind = kinds[line.kind]
            if line.no in flagged:
                kind = f'{kind} flagged'.strip()
            number = line.old_no if line.kind == '-' else line.no
            text = next(texts) or ' '
            rows.append(f'<span class="{kind}" style="--r:{line_row}"><i>{number or ""}</i>{text}</span>')
            if sides and line.kind == ' ':
                rows.append(f'<span class="twin" style="--r:{line_row}"><i>{line.old_no or ""}</i>{text}</span>')
        row += max(offsets.values())
    return f'<pre class="code{" sides" if sides else ""}">{"".join(rows)}</pre>'


def flag_rows(flags):
    groups = defaultdict(set)
    for flag in sorted(flags, key=lambda f: (FLAG_ORDER[f.kind], f.no or 0)):
        groups[flag.kind, flag.text].add(flag.no)
    rows = []
    for (_, message), numbers in groups.items():
        lines = ', '.join(str(no) for no in sorted(numbers - {None}))
        where = f'Dòng {lines}' if lines else 'Cả tệp'
        rows.append(f'<li>{where} · {esc(message)}</li>')
    return ''.join(rows)


def call_line(label, calls):
    if not calls:
        return ''
    names = []
    for call in calls:
        name = esc(call.name)
        if call.mark is not None:
            name = f'<a href="#fn-{esc(call.mark)}">{name}</a>'
        names.append(name if call.sure else name + ' (không chắc)')
    line = f'<div class="where">{label}: {", ".join(names[:8])}'
    if len(names) > 8:
        line += f'<details><summary>Xem thêm {len(names) - 8}</summary>{", ".join(names[8:])}</details>'
    return line + '</div>'


def show(piece):
    size = f'+{piece.added} dòng mới · −{piece.removed} dòng bỏ'
    file_id = hashlib.sha256(piece.path.encode('utf-8')).hexdigest()[:16]
    editor = (f'<a class="act" href="{esc(piece.editor_href)}">VS Code</a>' if piece.editor_href
              else '<span class="dim">file không có trên đĩa</span>')
    views = ('<div class="views" role="group" aria-label="Cách xem Markdown">'
             '<button type="button" data-view="diff" aria-pressed="true">Diff</button>'
             '<button type="button" data-view="render" aria-pressed="false">Xem bản render</button></div>'
             if piece.preview is not None else '')
    bar = (f'<div class="bar"><strong>{esc(piece.path)}</strong><span class="size">{size}</span>{views}'
           f'<a class="act" href="#file-{file_id}" target="_blank" rel="noopener">↗ Tab riêng</a>{editor}</div>')
    head = f'<h3>{esc(piece.name) or "Ngoài hàm"}</h3>'
    head += call_line('Gọi tới', piece.calls) + call_line('Được gọi từ', piece.called_by)
    head += f'<label class="dim"><input type="checkbox" data-mark="{esc(piece.mark)}" autocomplete="off"> Đã đọc</label>'
    if piece.disk_changed:
        head += '<p class="note">Số dòng có thể lệch vì file trên đĩa khác với phiên bản đang được xem.</p>'
    if piece.stale:
        head += '<p class="note"><b>Mô tả đã cũ.</b> Code đã thay đổi từ khi viết mô tả.</p>'
    body = '<p>Git coi đây là file nhị phân, không hiện nội dung.</p>' if piece.binary else code(piece)
    if piece.preview is not None:
        body = (f'<div data-panel="diff">{body}</div>'
                f'<div class="preview" data-panel="render" hidden>{piece.preview}</div>')
    if piece.flags:
        rows = flag_rows(piece.flags)
        body = f'<div><div class="flags"><b>Cờ đỏ</b><ul>{rows}</ul></div>{body}</div>'
    elif piece.preview is None and not piece.binary and piece.level != 1 and not piece.stale:
        body = f'<details><summary>Xem code</summary>{body}</details>'
    start = f'<div class="fn" id="fn-{esc(piece.mark)}" data-file="{file_id}">{bar}<div class="fn-body">{head}'
    rows = ''.join('<tr>' + ''.join(f'<td>{esc(part.strip())}</td>' for part in line.split('→', 1)) + '</tr>' for line in piece.say)
    table = f'<table>{rows}</table>' if rows else ''
    note = f'<p class="note"><b>Để ý:</b> {esc(piece.note)}</p>' if piece.note else ''
    say = f'<div class="say">{table}{note}</div>' if table or note else ''
    return f'{start}{say}{body}</div></div>'


def rules_table(rules):
    if not rules:
        return ''
    rows = []
    for rule in rules:
        test = esc(rule['test'] or '')
        if not rule['found']:
            test += '<div class="missing">Test không có trong repo</div>'
        tried = esc(rule['broken_on']) if rule['broken_on'] else '<span class="dim">chưa phá thử</span>'
        rows.append(f'<tr><td>{esc(rule["text"])}</td><td>{test}</td><td>{tried}</td></tr>')
    return ('<table class="rules"><thead><tr><th>Quy tắc</th><th>Test</th><th>Lần phá thử gần nhất</th></tr></thead>'
            f'<tbody>{"".join(rows)}</tbody></table>')


def page(found, notes, head, rules=()):
    out = []
    links = []
    for level, title, why in LEVELS:
        mine = sorted((p for p in found if p.level == level),
                      key=lambda p: (min((FLAG_ORDER[f.kind] for f in p.flags), default=len(FLAG_ORDER)), not p.say))
        if not mine:
            continue
        body = ''.join(map(show, mine))
        if level >= 3 and not any(p.stale or p.flags for p in mine):
            body = f'<details><summary>Mở {len(mine)} mục</summary>{body}</details>'
        count = sum(p.added + p.removed for p in mine)
        size = f'{len(mine)} mục · {count} dòng'
        anchor = f'muc-{level}'
        links.append(f'<a href="#{anchor}">{title} · {size}</a>')
        out.append(f'<section id="{anchor}"><div class="head{" warn" if level == 0 else ""}"><h2>{title}</h2><span class="n">{size}</span></div>'
                   f'<div class="sum">{why}</div>{body}</section>')
    title = esc(notes.get('title', 'Đọc diff'))
    flow = ' → '.join(f'<b>{esc(s)}</b>' for s in notes.get('flow', []))
    index = f'<nav class="level-index" aria-label="Chỉ mục">{"".join(links)}</nav>' if links else ''
    return (f'<!doctype html><html lang="vi"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{title}</title><style>{CSS}</style><main><h1>{title}</h1><div class="dim">Tính đến commit {esc(head)} · '
            f'{sum(p.added + p.removed for p in found)} dòng thay đổi · '
            f'<span id="read-count" aria-live="polite">đã đọc 0/{len(found)}</span></div>'
            '<div class="columns" role="group" aria-label="Bố cục diff">'
            '<button type="button" data-cols="1" aria-pressed="false">Một cột</button>'
            '<button type="button" data-cols="2" aria-pressed="true">Hai cột</button></div>'
            + (f'<p class="flow">{flow}</p>' if flow else '') + index + rules_table(rules) + ''.join(out)
            + f'</main><script>{SCRIPT}</script></html>')


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('repo')
    ap.add_argument('--base', default='main')
    ap.add_argument('--head', default='HEAD')
    ap.add_argument('--notes')
    ap.add_argument('--out', default='diff-decoder.html')
    ap.add_argument('--hashes', action='store_true', help='print hashes instead of writing a page')
    args = ap.parse_args()
    notes = {}
    if args.notes:
        with open(args.notes, encoding='utf-8') as f:
            notes = json.load(f)
    sources = rust_sources(args.repo, args.head)
    found = pieces(args.repo, args.base, args.head, notes, sources)
    if args.hashes:
        for piece in found:
            print(piece.hash, piece.path, piece.name, sep='\t')
        return
    rules = check_rules(args.repo, args.head, notes, sources)
    with open(args.out, 'w', encoding='utf-8', newline='\n') as f:
        f.write(page(found, notes, git(args.repo, 'rev-parse', '--short', args.head).strip(), rules))
    for level, title, _ in LEVELS:
        mine = [p for p in found if p.level == level]
        print(f'{title}: {len(mine)} pieces, {sum(p.added + p.removed for p in mine)} lines')
    print(f'Cờ đỏ: {sum(len(p.flags) for p in found)}')
    print(f'Quy tắc thiếu test: {sum(not rule["found"] for rule in rules)}')


if __name__ == '__main__':
    import sys
    sys.stdout.reconfigure(encoding='utf-8')
    main()
