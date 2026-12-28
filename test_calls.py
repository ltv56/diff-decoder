import os, subprocess, tempfile, unittest

import diff_decoder as dd

# Unchanged: a second `twice`, so a call to the changed one cannot be certain.
OLD = 'fn twice() {\n}\n'
NEW = '''impl A {
    fn new() -> A {
        A
    }
    fn draw(&self) {
    }
}
impl B {
    fn new() -> B {
        B
    }
}
fn save() {
}
fn load() {
}
fn twice() {
}
fn on_submit(a: A, other: Store) {
    save();
    save();
    a.draw();
    Self::draw(&a);
    other.load();
    let v = Vec::new();
    twice();
    elsewhere();
    draw!();
    // load();
    log("load()");
}
'''


class Calls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()

        def git(*args):
            subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', '-c', 'core.autocrlf=false',
                            '-c', 'commit.gpgsign=false', *args], cwd=cls.dir.name, check=True, capture_output=True)

        def commit(files):
            for path, text in files.items():
                with open(os.path.join(cls.dir.name, path), 'w', encoding='utf-8', newline='\n') as f:
                    f.write(text)
            git('add', '-A')
            git('commit', '-q', '-m', 'x')

        git('init', '-q', '-b', 'main')
        commit({'old.rs': OLD})
        git('checkout', '-q', '-b', 'work')
        commit({'new.rs': NEW, 'notes.txt': 'save()\n'})
        cls.found = dd.pieces(cls.dir.name, 'main', 'work', {'rules': [{'path': '*', 'level': 3}]})

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def piece(self, name):
        return next(p for p in self.found if p.name == name)

    def links(self, links):
        return sorted((l.name, l.mark is not None, l.sure) for l in links)

    def test_a_function_lists_the_changed_functions_it_calls(self):
        self.assertEqual(self.links(self.piece('on_submit').calls), [
            ('draw', True, True),    # self.draw through Self:: and a.draw: one certain way is enough
            ('load', True, False),   # called on something else
            ('new', False, False),   # two changed functions have this name: no link to guess
            ('save', True, True),
            ('twice', True, False),  # an unchanged function has this name too
        ])

    def test_a_function_lists_who_calls_it(self):
        self.assertEqual([(l.name, l.mark, l.sure) for l in self.piece('save').called_by],
                         [('on_submit', self.piece('on_submit').mark, True)])
        self.assertEqual(self.links(self.piece('load').called_by), [('on_submit', True, False)])
        for piece in self.found:
            if piece.name == 'new':
                self.assertEqual(piece.called_by, [])

    def test_the_page_links_the_calls(self):
        out = dd.page(self.found, {}, 'work')
        self.assertIn('Gọi tới', out)
        self.assertIn('Được gọi từ', out)
        self.assertIn('không chắc', out)
        save = self.piece('save').mark
        self.assertIn(f'href="#fn-{save}"', out)
        self.assertIn(f'id="fn-{save}"', out)
        self.assertIn('hashchange', out)  # a jump into a folded section has to open it


if __name__ == '__main__':
    unittest.main()
