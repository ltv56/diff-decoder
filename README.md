# diff-decoder

Turns a git diff into one page you can actually read: cut by function, sorted by risk, with plain-language notes beside the real code.

## Use

```
python diff_decoder.py <repo> --base main --notes notes.json --out page.html
```

`notes.json` is optional. It says which paths belong to which level and describes functions in plain language:

```json
{
  "rules": [{"path": "tests/*", "level": 4}, {"path": "src/ui/*", "level": 3, "unless": "fetch\\("}],
  "functions": [{"path": "src/api.rs", "fn": "update", "level": 1, "say": ["not signed in → refused"], "note": "The owner is checked in SQL."}]
}
```

Levels: 1 read the code, 2 read the description, 3 try it in the app, 4 test names only. What no rule covers is shown first.
Functions are recognised in Rust files; other files are shown as one piece.

Run `python diff_decoder.py <repo> --base main --hashes` to print the hash, path and function name for each piece, separated by tabs. This writes no page.
Copy the hash into the optional `hash` field of a `functions` entry. If the code changes, the page marks the description as old and shows the code.

Use the checkbox to mark a piece as read. Your browser remembers the check until the code shown in that piece changes.

Python 3.12, no packages. Tests: `python -B -m unittest`.
