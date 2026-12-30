import os, re, time, unittest
from pathlib import Path

import diff_decoder as dd
import flags
import test_diff_decoder as base


class Hardening(unittest.TestCase):
    setUp, tearDown = base.Decoder.setUp, base.Decoder.tearDown
    git, write, commit, pieces, find = (base.Decoder.git, base.Decoder.write, base.Decoder.commit,
                                        base.Decoder.pieces, base.Decoder.find)

    def test_a_file_name_cannot_point_outside_the_repo(self):
        root = Path(self.dir.name)
        self.assertEqual(dd.disk_path(root, 'src/a.rs'), root / 'src/a.rs')
        bad = ['../x', 'a/../../x', '/etc/passwd']
        if os.name == 'nt':
            bad += ['\\\\host\\share\\x', 'C:\\Windows\\win.ini', 'C:/Windows/win.ini', '..\\x']
        for path in bad:
            self.assertIsNone(dd.disk_path(root, path), path)

    def test_a_submodule_change_is_never_hidden(self):
        first, second = '1' * 40, '2' * 40
        self.git('update-index', '--add', '--cacheinfo', f'160000,{first},sub')
        self.git('commit', '-q', '-m', 'add')
        added = [line for p in self.pieces() if p.path == 'sub' for line in p.lines]
        self.assertEqual([(l.kind, l.text) for l in added], [('+', f'Subproject commit {first}')])
        self.git('branch', '-f', 'main', 'work')
        self.git('update-index', '--cacheinfo', f'160000,{second},sub')
        self.git('commit', '-q', '-m', 'move')
        lines = [line for p in self.pieces() if p.path == 'sub' for line in p.lines]
        self.assertEqual([(l.kind, l.text) for l in lines],
                         [('-', f'Subproject commit {first}'), ('+', f'Subproject commit {second}')])

    def test_a_file_git_will_not_diff_says_so(self):
        self.write('.gitattributes', '*.dat -diff\n')
        self.write('x.dat', 'one\n')
        self.commit()
        self.assertIn('không hiện nội dung', dd.show(self.find('x.dat', '')))

    def test_an_unclosed_rust_string_is_read_in_linear_time(self):
        start = time.time()
        list(flags.tokens('"' + '\\"' * 20000, flags.RUST))
        self.assertLess(time.time() - start, 2)

    def test_a_code_span_at_the_start_of_a_line_is_not_a_fence(self):
        out = dd.markdown(['```npm install```', '', '# Next'], set())
        self.assertIn('<code>npm install</code>', out)
        self.assertIn('<h1>Next</h1>', out)

    def test_fenced_code_inside_a_list_stays_code(self):
        out = dd.markdown(['1. Run:', '', '   ```sh', '   # comment', '   - x', '   ```', '2. next'], set())
        self.assertIn('# comment\n- x', out)
        self.assertNotIn('<h1>', out)
        self.assertIn('<li>next</li>', out)

    def test_indented_code_is_not_a_heading(self):
        out = dd.markdown(['text', '', '    # indented'], set())
        self.assertNotIn('<h1>', out)
        self.assertIn('<pre><code># indented</code></pre>', out)

    def test_an_anchor_link_stays_text(self):
        out = dd.markdown(['[Usage](#usage)'], set())
        self.assertNotIn('<a ', out)
        self.assertIn('Usage', out)

    def test_the_editor_opens_at_the_first_change_even_when_it_is_a_removal(self):
        self.write('t.txt', ''.join(f'{n}\n' for n in range(1, 61)))
        self.commit()
        self.git('branch', '-f', 'main', 'work')
        self.write('t.txt', ''.join(f'{n}\n' for n in range(1, 61) if n != 3) + 'end\n')
        self.commit()
        self.assertTrue(self.find('t.txt', '').editor_href.endswith('/t.txt:3'))

    def test_a_very_long_file_uses_one_column(self):
        lines = [dd.Line(n, ' ', 'x', old_no=n) for n in range(1, 10001)]
        self.assertNotIn('sides', dd.code(dd.Piece('a.txt', '', False, lines=lines)))

    def test_a_box_ticked_in_another_tab_updates_this_one(self):
        self.assertIn("addEventListener('storage'", dd.page(self.pieces(), {}, 'work'))


if __name__ == '__main__':
    unittest.main()
