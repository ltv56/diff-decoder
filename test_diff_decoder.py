import html
import json, os, re, subprocess, sys, tempfile, unittest, urllib.parse
from pathlib import Path

import diff_decoder as dd

OLD = '''use a::b;

pub fn kept(x: u32) -> u32 {
    x + 1
}

pub fn gone() {
    old();
}
'''
NEW = '''use a::b;
use c::d;

pub fn kept(x: u32) -> u32 {
    x + 2
}

impl Thing {
    fn asks(&self) {
        self.call(|| {
            1
        });
    }

    fn draws(&self) -> &str { "}" }
}
'''


class Decoder(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.git('init', '-q', '-b', 'main')
        self.write('src/a.rs', OLD)
        self.write('tests/old.rs', 'fn t() {\n    ok();\n}\n')
        self.commit()
        self.git('checkout', '-q', '-b', 'work')
        self.write('src/a.rs', NEW)
        self.write('src/đặt lịch.sql', 'SELECT 1;\nSELECT 2;')
        self.write('tests/old.rs', 'fn t() {\n}\n')
        self.write('tests/new.rs', 'fn n() {\n    ok();\n}\n')
        self.commit()

    def tearDown(self):
        self.dir.cleanup()

    def git(self, *args):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'core.autocrlf=false', *args],
                       cwd=self.dir.name, check=True, capture_output=True)

    def write(self, path, text):
        path = os.path.join(self.dir.name, path)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(text)

    def commit(self):
        self.git('add', '-A')
        self.git('commit', '-q', '-m', 'x')

    def pieces(self, notes=None):
        return dd.pieces(self.dir.name, 'main', 'work', notes or {})

    def find(self, path, name, notes=None):
        return next(p for p in self.pieces(notes) if p.path == path and p.name == name)

    def test_every_changed_line_is_in_exactly_one_piece(self):
        out = subprocess.run(['git', 'diff', '--numstat', 'main...work'], cwd=self.dir.name, capture_output=True, text=True).stdout
        added = sum(int(l.split('\t')[0]) for l in out.splitlines())
        removed = sum(int(l.split('\t')[1]) for l in out.splitlines())
        found = self.pieces()
        self.assertEqual((sum(p.added for p in found), sum(p.removed for p in found)), (added, removed))
        shown = [l.kind for p in found for l in p.lines]
        self.assertEqual((shown.count('+'), shown.count('-')), (added, removed))

    def test_a_function_is_shown_whole_with_real_line_numbers(self):
        kept = self.find('src/a.rs', 'kept')
        self.assertEqual([(l.no, l.kind) for l in kept.lines], [(4, ' '), (None, '-'), (5, '+'), (6, ' ')])
        self.assertEqual(self.find('src/a.rs', 'asks').lines[-1].no, 13)

    def test_a_brace_in_a_string_does_not_end_the_function_early(self):
        self.assertEqual(len(self.find('src/a.rs', 'draws').lines), 1)

    def test_levels(self):
        notes = {'rules': [{'path': 'tests/*', 'level': 4}, {'path': 'src/a.rs', 'level': 3, 'unless': r'\.call\('}]}
        self.assertEqual(self.find('tests/new.rs', 'n', notes).level, 4)
        self.assertEqual(self.find('src/a.rs', 'draws', notes).level, 3)
        # asks the server and nobody described it
        self.assertEqual(self.find('src/a.rs', 'asks', notes).level, 0)
        self.assertEqual(self.find('src/đặt lịch.sql', '', notes).level, 0)
        # a file that was there before and no rule names; a test that was there before
        self.assertEqual(self.find('src/a.rs', 'kept').level, 1)
        self.assertEqual(self.find('tests/old.rs', 't', notes).level, 1)

    def test_a_described_function_takes_its_level_and_text(self):
        notes = {'rules': [{'path': 'src/a.rs', 'level': 3, 'unless': r'\.call\('}],
                 'functions': [{'path': 'src/a.rs', 'fn': 'asks', 'level': 2, 'say': ['a → b']}]}
        piece = self.find('src/a.rs', 'asks', notes)
        self.assertEqual((piece.level, piece.say), (2, ['a → b']))

    def test_a_description_of_nothing_is_an_error(self):
        with self.assertRaisesRegex(ValueError, 'missing_fn'):
            self.pieces({'functions': [{'path': 'src/a.rs', 'fn': 'missing_fn', 'level': 2, 'say': []}]})

    def hashes(self):
        return {(p.path, p.name): p.hash for p in self.pieces()}

    def test_a_hash_ignores_line_endings(self):
        before = self.hashes()
        self.write('src/a.rs', NEW.replace('\n', '\r\n'))
        self.commit()
        after = self.hashes()
        for key in [('src/a.rs', 'kept'), ('src/a.rs', '')]:
            self.assertEqual(after[key], before[key])

    def test_a_hash_changes_only_with_its_own_function(self):
        before = self.hashes()
        self.write('src/a.rs', NEW.replace('x + 2', 'x + 3'))
        self.commit()
        after = self.hashes()
        self.assertNotEqual(after['src/a.rs', 'kept'], before['src/a.rs', 'kept'])
        self.assertEqual(after['src/a.rs', 'asks'], before['src/a.rs', 'asks'])

    def test_functions_with_the_same_name_share_a_hash(self):
        two = 'impl A {\n    fn go() {\n        1;\n    }\n}\nimpl B {\n    fn go() {\n        2;\n    }\n}\n'
        self.write('src/two.rs', two)
        self.commit()
        self.assertEqual(len({p.hash for p in self.pieces() if p.name == 'go'}), 1)

    def described(self, level=2, **extra):
        notes = {'functions': [{'path': 'src/a.rs', 'fn': 'asks', 'level': level, 'say': ['a → b'], **extra}]}
        return self.pieces(notes)

    def test_a_description_of_changed_code_is_marked_old(self):
        now = self.hashes()['src/a.rs', 'asks']
        for extra, old in [({'hash': now}, False), ({'hash': '000000000000'}, True), ({}, False)]:
            found = self.described(**extra)
            piece = next(p for p in found if p.name == 'asks')
            self.assertEqual(piece.stale, old, extra)
            self.assertEqual('đã cũ' in dd.page(found, {}, 'work'), old, extra)

    def test_an_old_description_is_not_folded_away(self):
        found = self.described(level=3, hash='000000000000')
        self.assertNotIn('<details', dd.show(next(p for p in found if p.name == 'asks')))
        self.assertNotIn('Mở 1 mục', dd.page(found, {}, 'work'))

    def test_the_hashes_command_prints_them_and_writes_no_page(self):
        out = os.path.join(self.dir.name, 'page.html')
        run = subprocess.run([sys.executable, '-B', dd.__file__, self.dir.name, '--head', 'work', '--hashes', '--out', out],
                             capture_output=True, encoding='utf-8', check=True, timeout=60)
        self.assertIn(f'{self.hashes()["src/a.rs", "kept"]}\tsrc/a.rs\tkept', run.stdout.splitlines())
        self.assertFalse(os.path.exists(out))

    def marks(self):
        return {(p.path, p.name): p.mark for p in self.pieces()}

    def test_a_read_mark_changes_only_with_its_own_code(self):
        before = self.marks()
        self.write('src/a.rs', NEW.replace('x + 2', 'x + 3').replace('\n', '\r\n'))
        self.write('tests/new.rs', 'fn n() {\r\n    ok();\r\n}\r\n')
        self.commit()
        after = self.marks()
        self.assertNotEqual(after['src/a.rs', 'kept'], before['src/a.rs', 'kept'])
        self.assertEqual(after['src/a.rs', 'asks'], before['src/a.rs', 'asks'])
        self.assertEqual(after['tests/new.rs', 'n'], before['tests/new.rs', 'n'])

    def test_a_read_mark_covers_the_removed_lines(self):
        before_hash, before_mark = self.hashes()['src/a.rs', ''], self.marks()['src/a.rs', '']
        self.git('checkout', '-q', 'main')
        self.write('src/a.rs', OLD.replace('old();', 'older();'))
        self.commit()
        self.git('checkout', '-q', 'work')
        self.git('merge', '-q', '-s', 'ours', 'main')
        self.assertEqual(self.hashes()['src/a.rs', ''], before_hash)
        self.assertNotEqual(self.marks()['src/a.rs', ''], before_mark)

    def test_identical_functions_are_marked_separately(self):
        one = 'impl A {\n    fn go() {\n        1;\n    }\n}\n'
        self.write('src/two.rs', one + one.replace('impl A', 'impl B'))
        self.commit()
        self.assertEqual(len({p.mark for p in self.pieces() if p.name == 'go'}), 2)

    def test_the_page_has_a_read_box_for_every_piece(self):
        found = self.pieces()
        out = dd.page(found, {}, 'work')
        self.assertEqual(out.count('type="checkbox"'), len(found))
        for piece in found:
            self.assertIn(f'data-mark="{piece.mark}"', out)
        self.assertIn(f'đã đọc 0/{len(found)}', out)
        self.assertIn('localStorage', out)
        self.assertNotIn('http', out)

    def test_the_top_of_the_page_links_to_each_level_with_its_size(self):
        found = self.pieces()
        out = dd.page(found, {}, 'work')
        top = out[:out.index('<section')]
        links = re.findall(r'<a href="#(muc-\d)">(.*?)</a>', top)
        levels = sorted({p.level for p in found})
        self.assertEqual([anchor for anchor, _ in links], [f'muc-{level}' for level in levels])
        for (anchor, text), level in zip(links, levels):
            mine = [p for p in found if p.level == level]
            self.assertIn(f'{len(mine)} mục · {sum(p.added + p.removed for p in mine)} dòng', text)
            self.assertIn(f'<section id="{anchor}"', out)

    def rules(self):
        self.write('src/rules.rs', '// fn only_in_a_comment() {}\nfn not_a_test() {}\n#[cfg(test)]\nmod tests {\n'
                                   '    #[test]\n    fn owner_only() {}\n    #[tokio::test]\n    async fn saved_twice() {}\n}\n')
        self.commit()
        names = ['owner_only', 'tests::saved_twice', 'only_in_a_comment', 'not_a_test', 'other::owner_only']
        entries = [{'text': f'rule {n}', 'test': n, 'broken_on': '2026-01-02, dropped the <owner> check'} for n in names]
        entries.append({'text': 'never tried', 'test': 'owner_only', 'broken_on': None})
        return {'rules_checked': entries + [{'text': 'no test named'}]}

    def test_a_rule_needs_a_test_that_is_in_the_repository(self):
        notes = self.rules()
        checked = dd.check_rules(self.dir.name, 'work', notes)
        self.assertEqual([r['found'] for r in checked], [True, True, False, False, False, True, False])
        self.assertFalse(any(r['found'] for r in dd.check_rules(self.dir.name, 'main', notes)))

    def test_the_page_has_a_table_of_rules(self):
        checked = dd.check_rules(self.dir.name, 'work', self.rules())
        out = dd.page(self.pieces(), {}, 'work', checked)
        top = out[:out.index('<section')]
        self.assertIn('rule owner_only', top)
        self.assertIn('dropped the &lt;owner&gt; check', top)
        self.assertEqual(top.count('Test không có trong repo'), 4)
        self.assertEqual(top.count('class="missing"'), 4)  # an untried rule is a reminder, not an error
        self.assertEqual(top.count('chưa phá thử'), 2)
        self.assertNotIn('<table', dd.page([], {}, 'work'))

    def test_the_command_counts_the_rules_without_a_test(self):
        notes = os.path.join(self.dir.name, '.git', 'notes.json')
        with open(notes, 'w', encoding='utf-8') as f:
            json.dump(self.rules(), f)
        run = subprocess.run([sys.executable, '-B', dd.__file__, self.dir.name, '--head', 'work', '--notes', notes,
                              '--out', os.path.join(self.dir.name, '.git', 'page.html')],
                             capture_output=True, encoding='utf-8', check=True, timeout=60)
        self.assertIn('Quy tắc thiếu test: 4', run.stdout.splitlines())

    def test_the_readers_git_config_hides_no_line(self):
        before = [(p.path, p.added, p.removed) for p in self.pieces()]
        for key in ['diff.noprefix', 'diff.mnemonicPrefix']:
            self.git('config', key, 'true')
        self.assertEqual([(p.path, p.added, p.removed) for p in self.pieces()], before)

    def test_a_level_that_does_not_exist_is_an_error(self):
        for level in [5, '2']:
            notes = {'functions': [{'path': 'src/a.rs', 'fn': 'asks', 'level': level}]}
            with self.assertRaisesRegex(ValueError, 'level'):
                self.pieces(notes)
            with self.assertRaisesRegex(ValueError, 'level'):
                self.pieces({'rules': [{'path': '*', 'level': level}]})

    def test_a_comment_beside_a_brace_does_not_move_the_end_of_a_function(self):
        self.assertEqual(dd.functions(['fn f() { // like {x}', '    a();', '}']), [('f', 1, 3)])
        self.assertEqual(dd.functions(['fn f() {', '} // end', 'fn g() {', '}']), [('f', 1, 2), ('g', 3, 4)])
        self.assertEqual(dd.functions(['fn f() -> u8 { 1 } // one', 'fn g() {', '}']), [('f', 1, 1), ('g', 2, 3)])
        self.assertEqual(dd.functions(['fn f() { a("//") }', 'fn g() {', '}']), [('f', 1, 1), ('g', 2, 3)])

    def test_a_function_ends_where_its_own_body_or_signature_ends(self):
        for text, spans in [
            ('trait T {\n    fn a(\n        &self,\n        x: [u8; 4],\n    ) -> u8;\n\n    fn b(&self) {\n    }\n}', [('a', 2, 5), ('b', 7, 8)]),
            ('fn a()\nwhere\n    T: X,\n{\n    let s = "\n}\n";\n}\nfn b() {}', [('a', 1, 8), ('b', 9, 9)]),
            ('fn a() -> Buf<{ N }> {\n    x();\n}', [('a', 1, 3)]),
            ('/*\nfn old() {\n}\n*/\nfn a() {\n}', [('a', 5, 6)]),
            ('fn a() {\n    never closed', [('a', 1, 2)]),
        ]:
            self.assertEqual(dd.functions(text.split('\n')), spans, text)

    def test_added_lines_are_green_and_removed_lines_red_in_every_file(self):
        new = dd.show(self.find('tests/new.rs', 'n'))
        self.assertEqual(new.count('class="add"'), 3)
        kept = dd.show(self.find('src/a.rs', 'kept'))
        self.assertEqual((kept.count('class="add"'), kept.count('class="del"')), (1, 1))
        css = dd.page([], {}, 'h')
        self.assertIn('.add::before{content:"+"', css)
        self.assertIn('.del::before{content:"−"', css)

    def rows(self, piece):
        """(class, row in the two-column view, line number) for every code line on the page."""
        return re.findall(r'<span class="([^"]*)" style="--r:(\d+)"><i>(\d*)</i>', dd.show(piece))

    def test_the_old_and_new_line_sit_in_the_same_row(self):
        kept = self.find('src/a.rs', 'kept')
        self.assertEqual(self.rows(kept), [('', '1', '4'), ('twin', '1', '3'), ('del', '2', '4'), ('add', '2', '5'),
                                           ('', '3', '6'), ('twin', '3', '5')])
        self.assertIn('<pre class="code sides">', dd.show(kept))

    def test_lines_changed_far_apart_are_not_put_side_by_side(self):
        self.git('checkout', '-q', 'main')
        self.write('far.txt', 'a\nb\nc\nd\ne\n')
        self.commit()
        self.git('checkout', '-q', 'work')
        self.git('merge', '-q', '--no-edit', 'main')
        self.write('far.txt', 'b\nc\nd\ne\nf\n')
        self.commit()
        rows = self.rows(self.find('far.txt', ''))
        self.assertEqual([(kind, number) for kind, _, number in rows], [('del', '1'), ('add', '5')])
        self.assertNotEqual(rows[0][1], rows[1][1])

    def test_a_file_that_is_all_new_stays_in_one_column(self):
        shown = dd.show(self.find('tests/new.rs', 'n'))
        self.assertIn('<pre class="code">', shown)
        self.assertNotIn('twin', shown)

    def test_each_piece_is_a_card_and_the_columns_can_be_switched(self):
        out = dd.page(self.pieces(), {}, 'work')
        self.assertEqual(out.count('<div class="bar">'), len(self.pieces()))
        self.assertIn('data-cols="1"', out)
        self.assertIn('data-cols="2"', out)
        self.assertIn('dd:cols', out)
        self.assertNotIn('max-height', out)

    def test_rust_is_coloured_and_still_escaped(self):
        text = 'pub fn f<\'a>(x: &\'a str) -> Vec<u32> { g("<b> // no", \'"\') } // <done>'
        out = dd.colour([text])[0]
        self.assertIn('<b class="k">pub</b>', out)
        self.assertIn('<b class="f">f</b>', out)
        self.assertIn('<b class="t">Vec</b>', out)
        self.assertIn('<b class="s">&quot;&lt;b&gt; // no&quot;</b>', out)
        self.assertIn('<b class="c">// &lt;done&gt;</b>', out)
        self.assertNotIn('<done>', out)
        self.assertEqual(html.unescape(re.sub(r'<[^>]+>', '', out)), text)

    def test_colour_keeps_every_line_of_a_long_comment_or_string(self):
        lines = ['/* a /* nested */', 'still comment */ let x = r#"one', '', 'two"#;']
        out = dd.colour(lines)
        self.assertEqual([html.unescape(re.sub(r'<[^>]+>', '', line)) for line in out], lines)
        self.assertTrue(out[1].startswith('<b class="c">still comment */</b>'))
        self.assertIn('<b class="k">let</b>', out[1])
        self.assertEqual(out[3].split('</b>')[0], '<b class="s">two&quot;#')

    def test_only_rust_files_are_coloured(self):
        self.assertIn('<b class="k">fn</b>', dd.show(self.find('src/a.rs', 'kept')))
        self.assertNotIn('<b class=', dd.code(dd.Piece('notes.md', '', True, lines=[dd.Line(1, '+', 'fn main')])))

    def test_each_card_opens_its_whole_file_in_a_new_tab(self):
        out = dd.page(self.pieces(), {}, 'work')
        files = re.findall(r'<div class="fn" id="fn-[0-9a-f]+" data-file="([0-9a-f]+)">', out)
        links = re.findall(r'<a class="act" href="#file-([0-9a-f]+)" target="_blank"', out)
        self.assertEqual(len(files), len(self.pieces()))
        self.assertEqual(links, files)
        paths = [p.path for p in self.pieces()]
        self.assertEqual(len(set(files)), len(set(paths)))
        self.assertGreater(len(paths), len(set(paths)))
        self.assertIn("startsWith('#file-')", out)

    def editor_links(self):
        return {(p.path, p.name): re.findall(r'<a class="act" href="(vscode://file/[^"]+)"', dd.show(p)) for p in self.pieces()}

    def test_each_card_opens_the_editor_at_its_first_change(self):
        links = self.editor_links()
        root = urllib.parse.quote(Path(self.dir.name).resolve().as_posix().lstrip('/'), safe='/:')
        self.assertEqual(links['src/a.rs', 'kept'], [f'vscode://file/{root}/src/a.rs:5'])
        self.assertTrue(links['src/đặt lịch.sql', ''][0].endswith('/src/%C4%91%E1%BA%B7t%20l%E1%BB%8Bch.sql:1'))
        self.assertNotIn('Số dòng có thể lệch', dd.page(self.pieces(), {}, 'work'))

    def test_the_card_warns_when_the_file_on_disk_differs(self):
        self.write('src/a.rs', 'changed on disk\n')
        shown = {(p.path, p.name): dd.show(p) for p in self.pieces()}
        self.assertIn('Số dòng có thể lệch', shown['src/a.rs', 'kept'])
        self.assertNotIn('Số dòng có thể lệch', shown['tests/new.rs', 'n'])

    def test_a_file_missing_from_disk_has_no_editor_link(self):
        os.remove(os.path.join(self.dir.name, 'tests', 'new.rs'))
        piece = self.find('tests/new.rs', 'n')
        self.assertNotIn('vscode:', dd.show(piece))
        self.assertIn('không có trên đĩa', dd.show(piece))

    def test_markdown_renders_the_common_blocks(self):
        out = dd.markdown(['# Title', '', 'Some **bold**, *slanted* and `a<b` text', 'on two lines.', '',
                           '- one', '  - inner', '- two', '', '1. first', '', '> quoted', '', '---', '',
                           '| a | b |', '|---|---|', '| 1 | `x|y` |', '', '```sh', '# not a heading', '<x>', '```'], set())
        for part in ('<h1>Title</h1>', '<b>bold</b>', '<em>slanted</em>', '<code>a&lt;b</code>', '<ul>', '<ol>',
                     '<li>inner</li>', '<blockquote>', '<hr>', '<th>a</th>', '<td><code>x|y</code></td>',
                     '# not a heading', '&lt;x&gt;'):
            self.assertIn(part, out)
        self.assertEqual(out.count('<p>'), 2)  # the paragraph and the quote

    def test_markdown_never_runs_or_fetches_anything(self):
        out = dd.markdown(['<script>alert(1)</script>', '[bad](javascript:alert(1)) [ok](https://a.test/?q="x")',
                           '![pic](https://a.test/p.png)', '<img src=x onerror=1>'], set())
        self.assertNotIn('<script', out)
        self.assertNotIn('<img', out)
        self.assertNotIn('href="javascript', out)
        self.assertIn('<a href="https://a.test/?q=&quot;x&quot;"', out)

    def test_markdown_marks_the_blocks_that_changed(self):
        out = dd.markdown(['# Old', '', 'new words', '', 'old words'], {3})
        self.assertIn('<div class="new"><p>new words</p></div>', out)
        self.assertEqual(out.count('class="new"'), 1)

    def test_markdown_copes_with_broken_input(self):
        for lines in (['```'], ['|'], ['| a |', '|--'], ['- ' * 3000], ['> ' * 3000], ['**' * 3000], ['[' * 3000],
                      [' ' * n + '- x' for n in range(300)]):
            self.assertIsInstance(dd.markdown(lines, set()), str)

    def test_a_markdown_card_can_show_the_rendered_file(self):
        self.write('docs/how.md', '# How\n\nsteps\n')
        self.commit()
        shown = dd.show(self.find('docs/how.md', ''))
        self.assertIn('data-view="render"', shown)
        self.assertIn('<h1>How</h1>', shown)
        self.assertIn('<pre class="code', shown)
        self.assertNotIn('data-view="render"', dd.show(self.find('tests/new.rs', 'n')))

    def test_the_page_escapes_code(self):
        self.assertIn('-&gt; &amp;<b class="t">str</b>', dd.page(self.pieces(), {}, 'work'))


if __name__ == '__main__':
    unittest.main()
