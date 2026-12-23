"""What a report answers when it cannot answer the question it was asked, on its route,
in its export and in its checklist.

`tests/test_exports_agree_with_reports.py` holds the three to one answer. This file
holds what that answer must be. Measured on the tree this was fixed on:

    location  /export/lca and /compliance/lca without an assessment answered 422 with
              the input located in the "path". Those URLs have no path slot for it: the
              remedy the refusal printed was one the URL could not take.
"""
from tests.test_exports_agree_with_reports import H, _declared, w  # noqa: F401
from app.reports.export import BUILDERS


def _fields(r):
    return [(f.get("location"), f.get("name"))
            for f in (r.json().get("error") or {}).get("fields") or []]


def test_a_missing_input_is_asked_for_where_the_url_takes_it(w):  # noqa: F811
    """Each input a report requires, left out of its export and its checklist in turn:
    the 422 names it where that URL takes it, and the request that does as it says is
    answered."""
    failures, asked = [], 0
    for key in sorted(BUILDERS):
        required = [n for n, req in _declared(key).items() if req]
        for name in required:
            others = {n: w.values[n] for n in required if n != name}
            for doc, extra in ((f"/export/{key}", {"format": "csv"}),
                               (f"/compliance/{key}", {})):
                asked += 1
                r = w.c.get(doc, params={**others, **extra}, headers=H)
                if r.status_code != 422 or _fields(r) != [("query", name)]:
                    failures.append(f"{doc} without {name}: {r.status_code} {r.text[:200]}")
                    continue
                remedied = w.c.get(doc, params={**others, **extra, name: w.values[name]},
                                   headers=H)
                if remedied.status_code != 200:
                    failures.append(f"{doc} with {name} where the 422 said: "
                                    f"{remedied.status_code} {remedied.text[:200]}")
    assert asked >= 14, asked          # the guard: years, a target and four assessments
    assert failures == [], "\n".join(failures)
