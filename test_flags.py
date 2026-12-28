import os, subprocess, sys, tempfile, unittest

import diff_decoder as dd

# One line of this file per line of the sample, so the numbers below can be checked by eye.
DB = '\n'.join([
    'fn run_all<\'a>(id: &\'a str) {',                                    # 1
    '    let quote = \'"\';',                                             # 2
    '    run("DELETE FROM x");',                                          # 3  no-where
    '    run("DELETE FROM x',                                             # 4
    '         WHERE id = ?1");',                                          # 5
    '    run(r#"',                                                        # 6
    '        UPDATE t SET a = 1',                                         # 7  no-where
    '    "#);',                                                           # 8
    '    run("INSERT INTO t VALUES (1) ON CONFLICT(id) DO UPDATE SET a = 2");',
    '    let q = format!(',                                               # 10 sql-format
    '        "SELECT * FROM t WHERE id = {id}"',
    '    );',
    '    let hello = format!("hello {id}");',
    '    let v = maybe().unwrap();',                                      # 14 panic
    '    let w = maybe().unwrap_or(0);',
    '    // never panic!("x") or DELETE FROM x here',
    '    let s = "call unwrap() later";',
    '    unsafe { poke() }',                                              # 18 unsafe
    '    println!("{v}");',                                               # 19 custom
    '}',
    '#[cfg(test)]',
    'mod tests {',
    '    #[test]',
    '    fn t() { maybe().expect("fine in a test"); }',
    '    #[test]',
    '    #[ignore]',                                                      # 26 test-ignored
    '    fn slow() {}',
    '}',
    'fn after_the_tests() { maybe().expect("not fine"); }',               # 29 panic
]) + '\n'

BEFORE = {
    'src/keep.rs': 'fn clear() {\n    run("DELETE FROM y\n         WHERE old");\n}\n',
    'tests/t.rs': '#[test]\nfn stays() {}\n\n#[tokio::test]\nasync fn goes() {}\n',
    'migrations/001.sql': 'CREATE TABLE a (x);\n',
    'Cargo.toml': '[package]\nname = "p"\n\n[dependencies]\nserde = "1"\n',
}
AFTER = {
    'src/db.rs': DB,
    'src/keep.rs': 'fn clear() {\n    run("DELETE FROM y");\n}\n',
    'tests/t.rs': '#[test]\nfn stays() { maybe().unwrap(); }\n',
    'migrations/001.sql': 'CREATE TABLE a (x, y);\n',
    'migrations/002.sql': '-- DELETE FROM a\nDELETE FROM a;\nUPDATE b\nSET c = 1\nWHERE d;\n',
    'Cargo.toml': '[package]\nname = "p"\n\n[dependencies]\nserde = "1.1"\nfresh = "2"\n\n[dev-dependencies]\nother = "1"\n',
}
NOTES = {'flags': [{'pattern': r'println!', 'text': 'In ra màn hình', 'path': 'src/*'}],
         'rules': [{'path': 'src/*', 'level': 3}]}


class Flags(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()

        def git(*args):
            subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'core.autocrlf=false',
                            '-c', 'commit.gpgsign=false', *args], cwd=cls.dir.name, check=True, capture_output=True)

        def commit(files):
            for path, text in files.items():
                path = os.path.join(cls.dir.name, path)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, 'w', encoding='utf-8', newline='\n') as f:
                    f.write(text)
            git('add', '-A')
            git('commit', '-q', '-m', 'x')

        git('init', '-q', '-b', 'main')
        commit(BEFORE)
        git('checkout', '-q', '-b', 'work')
        commit(AFTER)
        cls.found = dd.pieces(cls.dir.name, 'main', 'work', NOTES)

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def flags(self, path):
        return sorted(((f.no, f.kind) for p in self.found if p.path == path for f in p.flags), key=str)

    def check(self, path, *expected):
        self.assertEqual(self.flags(path), sorted(expected, key=str))

    def test_rust_code(self):
        self.check('src/db.rs', (3, 'no-where'), (7, 'no-where'), (10, 'sql-format'), (14, 'panic'),
                   (18, 'unsafe'), (19, 'custom'), (26, 'test-ignored'), (29, 'panic'))

    def test_a_removed_where_is_flagged(self):
        self.check('src/keep.rs', (2, 'no-where'))

    def test_a_removed_test_is_flagged_and_test_code_may_unwrap(self):
        self.check('tests/t.rs', (None, 'test-removed'))

    def test_only_an_old_migration_is_flagged_as_changed(self):
        self.check('migrations/001.sql', (None, 'migration'))
        self.check('migrations/002.sql', (2, 'no-where'))

    def test_only_new_dependencies_are_flagged(self):
        self.check('Cargo.toml', (6, 'dependency'), (9, 'dependency'))

    def test_a_flag_is_on_the_page_and_is_not_folded_away(self):
        piece = next(p for p in self.found if p.path == 'src/db.rs' and p.name == 'run_all')
        shown = dd.show(piece)
        self.assertNotIn('<details', shown)
        self.assertIn('Cờ đỏ', shown)
        self.assertIn('In ra màn hình', shown)
        self.assertNotIn('Mở ', dd.page([piece], NOTES, 'work'))

    def test_the_command_counts_the_flags(self):
        out = os.path.join(self.dir.name, '.git', 'page.html')
        run = subprocess.run([sys.executable, '-B', dd.__file__, self.dir.name, '--head', 'work', '--out', out],
                             capture_output=True, encoding='utf-8', check=True, timeout=60)
        self.assertRegex(run.stdout, r'Cờ đỏ: \d+')


class CfgTest(unittest.TestCase):
    def test_cfg_test_on_a_field_or_variant_covers_only_that_item(self):
        for item in ['struct S {\n    #[cfg(test)]\n    seen: u32,\n}', 'struct S {\n    #[cfg(test)]\n    seen: u32\n}',
                     'enum E {\n    #[cfg(test)]\n    Fake,\n    Real,\n}']:
            lines = (item + '\nfn real() {\n    maybe().unwrap();\n}').split('\n')
            found = dd.file_flags('src/s.rs', True, lines, set(range(1, len(lines) + 1)), {}, [])
            self.assertEqual([(f.no, f.kind) for f in found], [(len(lines) - 1, 'panic')], item)

    def test_cfg_test_still_covers_a_generic_item(self):
        lines = ['#[cfg(test)]', 'impl<A, B> Fake<A, B> {', '    fn go() -> Option<(A, B)> { maybe().unwrap() }', '}']
        self.assertEqual(list(dd.file_flags('src/s.rs', True, lines, {1, 2, 3, 4}, {}, [])), [])

    def test_a_commented_out_test_counts_as_removed(self):
        lines = ['/*', '#[test]', 'fn a() {}', '*/']
        found = dd.file_flags('src/s.rs', False, lines, {1, 4}, {}, [])
        self.assertEqual([(f.no, f.kind) for f in found], [(None, 'test-removed')])

class Noise(unittest.TestCase):
    def found(self, path, lines):
        return list(dd.file_flags(path, True, lines, set(range(1, len(lines) + 1)), {}, []))

    def test_test_code_raises_no_flag_for_sql_panics_or_unsafe(self):
        code = ['fn f() {', '    run("DELETE FROM x");', '    let q = format!("DELETE FROM x WHERE id = {id}");',
                '    unsafe { maybe().unwrap() }', '}']
        for path in ['tests/t.rs', 'src/tests.rs', 'src/a/restore_tests.rs', 'src/a_test.rs']:
            self.assertEqual(self.found(path, code), [], path)
        inside = ['#[cfg(test)]', 'mod tests {', *code, '}', 'fn real() {', '    run("DELETE FROM y");', '}']
        self.assertEqual([(f.no, f.kind) for f in self.found('src/a.rs', inside)], [(10, 'no-where')])

    def piece(self, name, *flags):
        lines = [dd.Line(no, '+', f'line {no}') for no in range(1, 6)]
        return dd.Piece('src/a.rs', name, True, lines, level=1, flags=[dd.Flag(*f) for f in flags])

    def test_one_row_for_each_kind_of_flag_in_a_piece(self):
        shown = dd.show(self.piece('f', (2, 'unsafe', 'uses unsafe'), (3, 'unsafe', 'uses unsafe'), (4, 'unsafe', 'uses unsafe')))
        self.assertEqual(shown.count('uses unsafe'), 1)
        self.assertIn('Dòng 2, 3, 4 · uses unsafe', shown)
        self.assertEqual(shown.count('class="add flagged"'), 3)

    def test_sql_flags_come_before_panics_and_unsafe(self):
        noisy = self.piece('noisy', (1, 'unsafe', 'U'), (2, 'panic', 'P'))
        sql = self.piece('sql', (3, 'unsafe', 'U'), (4, 'no-where', 'W'))
        shown = dd.show(sql)
        self.assertLess(shown.index('· W'), shown.index('· U'))
        page = dd.page([noisy, sql], {}, 'h')
        self.assertLess(page.index('<h3>sql</h3>'), page.index('<h3>noisy</h3>'))


if __name__ == '__main__':
    unittest.main()
