"""Reading the SPA's TypeScript sources from Python tests.

The backend CI job runs pytest without node_modules, so a pin on what the frontend does
has to read its source. These helpers keep such pins about STRUCTURE (which branch a
sentence sits in, what an answer callback checks before it sets state) rather than about
a byte-exact copy of the file. Comments are stripped first, so a comment that names a
guard can never stand in for the guard.

The bracket scanner understands string and template literals (with nested `${...}`), which
is enough for CODE. It is not used on JSX markup, whose text may hold a lone apostrophe.
"""
import pathlib
import re

SRC = pathlib.Path("frontend/src")


def strip_comments(text: str) -> str:
    text = re.sub(r"\{/\*.*?\*/\}", " ", text, flags=re.S)          # JSX comments
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)              # block comments
    # Line comments, whole or trailing; `://` (a URL) and `\/\/` (a regex) are not ones.
    return re.sub(r"(?<![:\\])//[^\n]*", " ", text)


def source(rel: str) -> str:
    """A frontend source file, comments stripped."""
    return strip_comments((SRC / rel).read_text())


def flat(text: str) -> str:
    """Whitespace collapsed, so a pin does not depend on where a line was wrapped."""
    return re.sub(r"\s+", " ", text)


def joined(text: str) -> str:
    """Flattened, with string concatenations ("a " + "b") joined back into one string."""
    return re.sub(r"\"\s*\+\s*\"", "", flat(text))


_OPEN, _CLOSE = "([{", ")]}"


def _skip_string(text: str, i: int) -> int:
    quote, i = text[i], i + 1
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text[i] == quote:
            return i + 1
        i += 1
    raise AssertionError("unterminated string literal")


def _skip_template(text: str, i: int) -> int:
    i += 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "`":
            return i + 1
        if c == "$" and text[i + 1:i + 2] == "{":
            i = _skip_brackets(text, i + 1)
            continue
        i += 1
    raise AssertionError("unterminated template literal")


def _skip_brackets(text: str, i: int) -> int:
    """`text[i]` opens a bracket; the index just past its match."""
    depth = 0
    while i < len(text):
        c = text[i]
        if c in "\"'":
            i = _skip_string(text, i)
            continue
        if c == "`":
            i = _skip_template(text, i)
            continue
        if c in _OPEN:
            depth += 1
        elif c in _CLOSE:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    raise AssertionError(f"unbalanced bracket from offset {i}")


def balanced(text: str, start: int) -> str:
    """From the bracket at `start` to its match, inclusive."""
    assert text[start] in _OPEN, text[start:start + 20]
    return text[start:_skip_brackets(text, start)]


def calls(text: str, callee: str) -> list[str]:
    """The argument list of every call to `callee` (".then", "useEffect", ...),
    parentheses included."""
    pat = re.compile(re.escape(callee) + r"\s*\(")
    return [balanced(text, m.end() - 1) for m in pat.finditer(text)]


def _statement_end(text: str, i: int) -> int:
    """The index of the `;` that ends the statement running from `i`."""
    while i < len(text):
        c = text[i]
        if c in "\"'":
            i = _skip_string(text, i)
            continue
        if c == "`":
            i = _skip_template(text, i)
            continue
        if c in _OPEN:
            i = _skip_brackets(text, i)
            continue
        if c == ";":
            return i
        i += 1
    raise AssertionError("no end of statement")


def definition(text: str, name: str) -> str:
    """The whole `const name = ...;` or `function name(...) {...}` definition."""
    m = re.search(r"(?:\bconst|\bfunction)\s+" + re.escape(name) + r"\b", text)
    assert m, f"no definition of {name}"
    if text[m.start():].startswith("function"):
        brace = text.index("{", _skip_brackets(text, text.index("(", m.end())))
        return text[m.start():_skip_brackets(text, brace)]
    return text[m.start():_statement_end(text, m.end()) + 1]
