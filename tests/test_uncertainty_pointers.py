"""Every static pointer to the uncertainty endpoint says when its default interval is wrong.

The endpoint's default interval is pedigree only: it leaves out the measured variance of
a declared classification chain (crosswalk), which `?include_crosswalk=true` adds. #130
made the summary and the framework reports say so and point there when a run's chains
are quantified. Reproduced on 25d9b73: the framework guidance registry, served at
/frameworks/{key} and attached inline to every report, still told an ISO 14064-1 and an
ESRS E1 reader that the interval was at /runs/{run_id}/uncertainty and named no
qualifier, in either entry (`"include_crosswalk" in key_point` was False for both).

THE GUARD reads source, not behaviour, because the pointers it polices are text: a
docstring, a registry string, a catalogue entry. It finds every pointer in app/ and
frontend/src (and the README), and requires `include_crosswalk` in what a reader sees
with it. "With it" is the string the pointer is in, extended through `+`; or the dict
literal it is a value of, when that dict carries the flag as a key (a reproduction
recipe) or a value from a RUNTIME QUALIFIER, a dq_crosswalk builder this file proves
emits the flag; or the object literal around a catalogue path. A route registration
defines the path and points nobody anywhere. It must find the known pointers, or a
wrong glob would pass it over nothing.
"""
import ast
import pathlib
import re

from app.reports import dq_crosswalk
from app.reports.framework_guidance import FRAMEWORKS

ROOT = pathlib.Path(__file__).resolve().parent.parent
POINTER = re.compile(r"/runs/\$?\{[^}]*\}/uncertainty|/reports/uncertainty")
QUALIFIER = "include_crosswalk"
ROUTE_METHODS = {"get", "post", "put", "patch", "delete", "api_route", "add_api_route"}


def _quantified(q=3):
    return {"status": "quantified", "chain_coverage": {"lines_with_quantified_chain": q}}


# A dq_crosswalk builder a pointer may lean on instead of spelling the flag out, with the
# proof that it does emit it. A name here that stopped emitting it fails the proof.
RUNTIME_QUALIFIERS = {
    "STATIC_INTERVAL_QUALIFIER": lambda: dq_crosswalk.STATIC_INTERVAL_QUALIFIER,
    "relationship_note": lambda: dq_crosswalk.relationship_note(_quantified(), 7),
}


# --- the guidance --------------------------------------------------------------------------

def _uncertainty_points(key):
    return [kp for kp in FRAMEWORKS[key]["key_points"] if "/uncertainty" in kp]


def test_the_guidance_names_both_intervals_and_when_the_wider_one_applies():
    for key in ("iso_14064_1", "esrs_e1"):
        (kp,) = _uncertainty_points(key)
        assert "/runs/{run_id}/uncertainty." in kp, kp                     # the default
        assert "/runs/{run_id}/uncertainty?include_crosswalk=true" in kp, kp  # the wider
        assert "pedigree only" in kp and "'quantified'" in kp, kp           # ...and when
        assert dq_crosswalk.STATIC_INTERVAL_QUALIFIER in kp, \
            f"{key} words the qualifier itself instead of reusing dq_crosswalk's"


def test_the_guidance_is_served_with_the_qualifier():
    """At /frameworks/{key}, and inline on the report it is attached to."""
    from fastapi.testclient import TestClient
    from app import main as main_mod
    c = TestClient(main_mod.app)
    for key in ("iso_14064_1", "esrs_e1"):
        body = c.get(f"/frameworks/{key}").json()
        (kp,) = [k for k in body["key_points"] if "/uncertainty" in k]
        assert "include_crosswalk=true" in kp, kp


def test_the_static_qualifier_reuses_the_run_level_wording():
    """One sentence, not a fork: the run-level note and the static one share it, and the
    run-level note is byte for byte what #130 published."""
    run_level = dq_crosswalk.relationship_note(_quantified(3), 7)
    shared = dq_crosswalk._disclose_instead
    assert run_level.endswith(shared(7))
    assert run_level == (
        "This band equals that endpoint's 'perfect' correlation bound drawn WITHOUT "
        "include_crosswalk. Neither it nor that endpoint's default 'by_factor' interval "
        "includes the quantified classification-chain variance 3 line(s) of this run "
        "carry. Disclose instead the 'by_factor' interval of "
        "GET /runs/7/uncertainty?include_crosswalk=true, which includes it.")
    assert shared("{run_id}") in dq_crosswalk.STATIC_INTERVAL_QUALIFIER


def test_every_runtime_qualifier_emits_the_flag():
    for name, emitted in RUNTIME_QUALIFIERS.items():
        assert f"{QUALIFIER}=true" in emitted(), name


# --- the guard -----------------------------------------------------------------------------

def _string_text(node):
    """The text of a str literal or f-string, a placeholder kept as `{expr}`."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value if isinstance(v, ast.Constant)
                       else "{" + ast.unparse(v.value) + "}" for v in node.values)
    return None


def _names(node):
    out = set()
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            out.add(n.id)
        elif isinstance(n, ast.Attribute):
            out.add(n.attr)
    return out


def _is_route(unit, parent):
    return (isinstance(parent, ast.Call) and parent.args and parent.args[0] is unit
            and isinstance(parent.func, ast.Attribute)
            and parent.func.attr in ROUTE_METHODS)


def _python_pointers(path, src):
    tree = ast.parse(src)
    parent = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    for node in ast.walk(tree):
        if isinstance(parent.get(node), (ast.JoinedStr, ast.FormattedValue)):
            continue                                    # a piece of an f-string
        text = _string_text(node)
        if text is None or not POINTER.search(text):
            continue
        unit = node
        while isinstance(parent.get(unit), ast.BinOp) and \
                isinstance(parent[unit].op, ast.Add):
            unit = parent[unit]
        where = f"{path.relative_to(ROOT)}:{node.lineno}"
        if _is_route(unit, parent.get(unit)):
            yield where, text, "route definition"
            continue
        if QUALIFIER in ast.get_source_segment(src, unit):
            yield where, text, "spelled out"
            continue
        if _names(unit) & RUNTIME_QUALIFIERS.keys():
            yield where, text, "runtime qualifier"
            continue
        d = parent.get(unit)
        if isinstance(d, ast.Dict) and unit in d.values:
            keys = {k.value for k in d.keys if isinstance(k, ast.Constant)}
            if QUALIFIER in keys:
                yield where, text, "flag beside it"
                continue
            if any(_names(v) & RUNTIME_QUALIFIERS.keys() for v in d.values):
                yield where, text, "runtime qualifier beside it"
                continue
        yield where, text, None


def _brace_pairs(src):
    """(open, close) of every brace pair outside strings and comments."""
    pairs, stack, i, n = [], [], 0, len(src)
    while i < n:
        ch = src[i]
        if src.startswith("//", i):
            i = src.find("\n", i)
            i = n if i < 0 else i
            continue
        if src.startswith("/*", i):
            i = src.find("*/", i + 2)
            i = n if i < 0 else i + 2
            continue
        if ch in "'\"`":
            # A quote or apostrophe string ends at its line: a stray apostrophe in JSX
            # text then costs one line of pairing, not the rest of the file.
            j = i + 1
            while j < n and src[j] != ch and (ch == "`" or src[j] != "\n"):
                j += 2 if src[j] == "\\" else 1
            i = j + 1
            continue
        if ch == "{":
            stack.append(i)
        elif ch == "}" and stack:
            pairs.append((stack.pop(), i))
        i += 1
    return pairs


def _ts_pointers(path, src):
    pairs = _brace_pairs(src)
    for m in POINTER.finditer(src):
        around = [(o, c) for o, c in pairs if o < m.start() and m.end() <= c]
        if around:
            o, c = max(around)                          # the innermost object literal
            unit = src[o:c + 1]
        else:
            unit = src[src.rfind("\n", 0, m.start()) + 1:src.find("\n", m.end())]
        line = src.count("\n", 0, m.start()) + 1
        yield (f"{path.relative_to(ROOT)}:{line}", m.group(0),
               "beside it" if QUALIFIER in unit else None)


def _markdown_pointers(path, src):
    lines = src.splitlines()

    def item_start(k):
        return k == 0 or not lines[k].strip() or lines[k].lstrip().startswith(("- ", "#"))

    for k, ln in enumerate(lines):
        for m in POINTER.finditer(ln):
            a = k
            while not item_start(a):
                a -= 1
            b = k + 1
            while b < len(lines) and not item_start(b):
                b += 1
            unit = "\n".join(lines[a:b])
            yield (f"{path.relative_to(ROOT)}:{k + 1}", m.group(0),
                   "in the item" if QUALIFIER in unit else None)


def _all_pointers():
    found = []
    for path in sorted((ROOT / "app").rglob("*.py")):
        found += _python_pointers(path, path.read_text())
    for pattern in ("*.ts", "*.tsx"):
        for path in sorted((ROOT / "frontend" / "src").rglob(pattern)):
            found += _ts_pointers(path, path.read_text())
    found += _markdown_pointers(ROOT / "README.md", (ROOT / "README.md").read_text())
    return found


def test_the_guard_finds_the_pointers_it_is_meant_to_police():
    """A scanner that walked no file, or matched nothing, would pass every pointer."""
    where = {w.rsplit(":", 1)[0] for w, _t, _how in _all_pointers()}
    for expected in ("app/reports/framework_guidance.py", "app/reports/summary.py",
                     "app/services/evidence_pack.py", "app/main.py",
                     "frontend/src/frameworks.ts", "README.md"):
        assert expected in where, f"the guard found no pointer in {expected}"
    hows = {how for _w, _t, how in _all_pointers()}
    assert {"route definition", "runtime qualifier", "flag beside it",
            "runtime qualifier beside it", "beside it", "in the item"} <= hows, hows


def test_every_static_pointer_to_the_uncertainty_endpoint_names_include_crosswalk():
    bare = [f"{where}: {text!r}" for where, text, how in _all_pointers() if how is None]
    assert not bare, ("pointer(s) to the uncertainty endpoint with no include_crosswalk "
                      "qualifier:\n  " + "\n  ".join(bare))
