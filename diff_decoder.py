"""Turns a branch's diff into one page to read, ordered by risk and cut by function.

python diff_decoder.py <repo> [--base main] [--head HEAD] [--notes notes.json] [--out page.html] [--hashes]

notes.json (all optional): title, flow [steps], rules [{path, level, unless}], functions [{path, fn, level, say [lines], note, hash}], flags [{pattern, text, path}], rules_checked [{text, test, broken_on}].
Levels: 1 read the code, 2 read the description, 3 try it in the app, 4 names only. 0 is "nobody sorted this yet".
"""
import argparse, fnmatch, hashlib, html, json, re, subprocess
from collections import defaultdict
from dataclasses import dataclass, field
from flags import Flag, RUST, delimiters, file_flags, rust_scan, tokens

FN = re.compile(r'^\s*(?:pub(?:\([^)]*\))?\s+)?(?:default\s+|const\s+|async\s+|unsafe\s+|extern\s+"[^"]*"\s+)*fn\s+((?:r#)?\w+)')
HUNK = re.compile(r'^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@')
FLAG_ORDER = {kind: rank for rank, kind in enumerate((
    'no-where', 'sql-format', 'migration', 'test-removed', 'test-ignored',
    'dependency', 'custom', 'panic', 'unsafe',
))}


@dataclass
class Line:
    no: int | None
    kind: str  # '+', '-' or ' '
    text: str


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

    @property
    def added(self):
        return sum(l.kind == '+' for l in self.lines)

    @property
    def removed(self):
        return sum(l.kind == '-' for l in self.lines)


def git(repo, *args):
    out = subprocess.run(['git', '-c', 'core.quotepath=false', *args], cwd=repo, capture_output=True, timeout=60)
    if out.returncode:
        raise ValueError(out.stderr.decode('utf-8', 'replace').strip())
    return out.stdout.decode('utf-8', 'replace')


def lines_of(text):
    lines = [l.rstrip('\r') for l in text.split('\n')]
    return lines[:-1] if lines and lines[-1] == '' else lines


def check_rules(repo, head, notes):
    rules = notes.get('rules_checked', [])
    names = set()
    if any(rule.get('test') for rule in rules):
        for entry in git(repo, 'ls-tree', '-rz', head).split('\0'):
            info, _, path = entry.partition('\t')
            if not path.endswith('.rs') or not info.startswith('100'):
                continue
            source = git(repo, 'cat-file', 'blob', info.split()[2])
            _, _, tests = rust_scan(source, set(), False)
            names.update(tests)
            names.update(name.rsplit('::', 1)[-1] for name in tests)
    return [dict(text=rule['text'], test=rule.get('test'), broken_on=rule.get('broken_on'),
                 found=rule.get('test') in names) for rule in rules]


def changes(repo, base, head):
    """[(path, new_file, added line numbers, {line number: [removed lines shown before it]})]"""
    files, left, right = [], 0, 0
    patch = git(repo, 'diff', '-U0', '--no-renames', '--no-color', '--no-ext-diff',
                '--src-prefix=a/', '--dst-prefix=b/', '--no-textconv', '--inter-hunk-context=0', f'{base}...{head}')
    for line in patch.split('\n'):
        # Counted, because a removed SQL comment looks like a file header.
        if left and line.startswith('-'):
            left -= 1
            files[-1][3].setdefault(at, []).append(line[1:].rstrip('\r'))
        elif right and line.startswith('+'):
            right -= 1
            files[-1][2].add(no)
            no += 1
        elif line.startswith('diff --git '):
            files.append([line.rsplit(' b/', 1)[-1], False, set(), {}])
        elif line.startswith('new file'):
            files[-1][1] = True
        elif line.startswith(('--- a/', '+++ b/')):
            files[-1][0] = line[6:].rstrip('\t')
        elif m := HUNK.match(line):
            left, right = (int(n) if n is not None else 1 for n in (m[2], m[4]))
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


def pieces(repo, base, head, notes):
    rules, descriptions = notes.get('rules', []), notes.get('functions', [])
    for entry in [*rules, *descriptions]:
        level = entry.get('level')
        if type(level) is not int or not 0 <= level <= 4:
            raise ValueError(f'notes level must be an integer from 0 to 4, got {level!r}')
    found = []
    for path, new_file, added, removed in changes(repo, base, head):
        try:
            text = lines_of(git(repo, 'show', f'{head}:{path}'))
        except ValueError:
            text = []  # the file was deleted
        spans = functions(text) if path.endswith('.rs') else []
        owner = {no: k for k, (_, first, last) in enumerate(spans) for no in range(first, last + 1)}
        # A note covers every function with the same name, even unchanged ones.
        hashes = defaultdict(hashlib.sha256)
        for no, line in enumerate(text, 1):
            name = spans[owner[no]][0] if no in owner else ''
            hashes[name].update((line + '\n').encode('utf-8'))
        flags = list(file_flags(path, new_file, text, added, removed, notes.get('flags', [])))
        flagged = {f.no for f in flags if f.no is not None}
        touched = {owner[no] for no in added | removed.keys() | flagged if no in owner}
        rest = Piece(path, '', new_file)
        parts = {k: Piece(path, spans[k][0], new_file) for k in sorted(touched)}
        for no in range(1, len(text) + 2):
            piece = parts.get(owner.get(no), rest)
            piece.lines += [Line(None, '-', t) for t in removed.get(no, [])]
            if no <= len(text) and (no in added or no in flagged or piece is not rest):
                piece.lines.append(Line(no, '+' if no in added else ' ', text[no - 1]))
        file_piece = rest if rest.lines or not parts else next(iter(parts.values()))
        for flag in flags:
            piece = parts.get(owner.get(flag.no), rest) if flag.no is not None else file_piece
            piece.flags.append(flag)
        for piece in [rest, *parts.values()]:
            if piece.lines or not (added or removed):
                piece.hash = hashes[piece.name].hexdigest()[:12]
                found.append(piece)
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
html{color-scheme:light}:root{--bg:#fff;--fg:#1c1c1e;--dim:#6e6e73;--line:#e5e5e7;--soft:#f6f6f7;--add:#e7f6ec;--del:#fdecec;--mark:#b25000}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.55 "Segoe UI",system-ui,sans-serif}
main{max-width:1360px;margin:0 auto;padding:32px 24px 80px}h1{font-size:24px;margin:0 0 4px}h2{font-size:18px;margin:0}
.dim,.sum{color:var(--dim)}.flow{margin:20px 0 0}.flow b{font-weight:600}
.rules{margin-top:20px;text-align:left}.rules th,.rules td{padding:6px 12px 6px 0}.rules td{font-weight:normal}.missing{color:#a51e24}
.level-index{display:flex;flex-wrap:wrap;gap:8px 20px;margin-top:20px}.level-index a{color:inherit;text-underline-offset:3px}
section{margin-top:44px;border-top:1px solid var(--line);padding-top:18px}.head{display:flex;gap:12px;align-items:baseline}
.head .n{margin-left:auto;color:var(--dim);white-space:nowrap}
.warn h2{color:var(--mark)}.fn{margin-top:26px}.fn h3{font-size:16px;margin:0;font-weight:600}.where{color:var(--dim);font-size:13px;overflow-wrap:anywhere}
.two{display:grid;gap:20px;margin-top:10px}@media(min-width:1000px){.two{grid-template-columns:minmax(300px,5fr) 8fr}.say{position:sticky;top:16px;align-self:start}}
.two>*{min-width:0}table{border-collapse:collapse;width:100%}td{vertical-align:top;padding:6px 0;border-bottom:1px solid var(--line)}
td+td{padding-left:14px;font-weight:600}.note{margin:12px 0 0;color:var(--mark)}
pre{margin:0;padding:8px 0;background:var(--soft);border-radius:8px;overflow:auto;max-height:560px;font:12.5px/1.6 Consolas,ui-monospace,monospace}
pre span{display:block;min-width:max-content;padding-right:12px}pre i{display:inline-block;width:52px;padding-right:12px;text-align:right;color:var(--dim);font-style:normal;user-select:none}
.add{background:var(--add)}.del{background:var(--del)}summary{cursor:pointer;color:var(--dim)}details>pre{margin-top:8px}.fn details{margin-top:6px}
.flags{color:#a51e24;margin:8px 0}.flags ul{margin:0;padding-left:22px}.flagged{box-shadow:inset 3px 0 #b4232b;background:#ffe2df}
'''
SCRIPT = '''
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
'''


def code(piece):
    # In a new file every line is new: colouring them all would say nothing.
    kinds = {'+': '' if piece.new_file else 'add', '-': 'del', ' ': ''}
    flagged = {flag.no for flag in piece.flags if flag.no is not None}
    return '<pre>' + ''.join(f'<span class="{"flagged" if l.no in flagged else kinds[l.kind]}"><i>{l.no or "−"}</i>{esc(l.text) or " "}</span>' for l in piece.lines) + '</pre>'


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


def show(piece):
    size = f'{piece.added} dòng mới' + (f', {piece.removed} dòng bỏ' if piece.removed else '')
    head = f'<h3>{esc(piece.name) or "Ngoài hàm"}</h3><div class="where">{esc(piece.path)} · {size}</div>'
    head += f'<label class="dim"><input type="checkbox" data-mark="{esc(piece.mark)}" autocomplete="off"> Đã đọc</label>'
    if piece.stale:
        head += '<p class="note"><b>Mô tả đã cũ.</b> Code đã thay đổi từ khi viết mô tả.</p>'
    body = code(piece)
    if piece.flags:
        rows = flag_rows(piece.flags)
        body = f'<div><div class="flags"><b>Cờ đỏ</b><ul>{rows}</ul></div>{body}</div>'
    elif piece.level != 1 and not piece.stale:
        body = f'<details><summary>Xem code</summary>{body}</details>'
    if not piece.say:
        return f'<div class="fn">{head}<div class="two" style="grid-template-columns:1fr">{body}</div></div>'
    rows = ''.join('<tr>' + ''.join(f'<td>{esc(part.strip())}</td>' for part in line.split('→', 1)) + '</tr>' for line in piece.say)
    note = f'<p class="note"><b>Để ý:</b> {esc(piece.note)}</p>' if piece.note else ''
    return f'<div class="fn">{head}<div class="two"><div class="say"><table>{rows}</table>{note}</div><div>{body}</div></div></div>'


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
    found = pieces(args.repo, args.base, args.head, notes)
    if args.hashes:
        for piece in found:
            print(piece.hash, piece.path, piece.name, sep='\t')
        return
    rules = check_rules(args.repo, args.head, notes)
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
