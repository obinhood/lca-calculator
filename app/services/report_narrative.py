"""Which report inputs are narrative, for every route that renders a report.

Narrative text and the names of people and firms travel in a request BODY, never in the
query string, because the production access log keeps a URL verbatim, including on
requests that fail (see `schemas.py`). A report reaches its renderer by three routes:
`/reports/<key>`, its required-data checklist `/compliance/<key>`, and its CSV/PDF
`/export/<key>`. The rule held on the first only. The other two read the same keys from
the URL and printed the assurance provider into the filed CSV and PDF.

So this map is the ONE statement of which inputs are narrative, per framework, and every
one of those routes reads it: each refuses these keys in the URL, and each POST form
takes them in a JSON body validated against the framework's own model. A framework not
listed takes no narrative, and a body key it does not take is refused rather than
dropped, because dropping it would file the report without it under a 200.
"""
from typing import Any, Dict, Tuple, Type

from ..schemas import Iso140642Body, NarrativeBody, Sb253Body


class NoReportNarrativeBody(NarrativeBody):
    """The body of a report that takes no narrative: every key is refused."""


#: framework key -> the body model carrying that report's narrative inputs.
REPORT_NARRATIVE_BODIES: Dict[str, Type[NarrativeBody]] = {
    "sb253": Sb253Body,                # assurance_provider: names a firm or a person
    "iso_14064_2": Iso140642Body,      # baseline_justification (prose), project_name
}


def narrative_keys(framework_key: str) -> Tuple[str, ...]:
    """The inputs of this report that may never appear in its URL."""
    model = REPORT_NARRATIVE_BODIES.get(framework_key)
    return tuple(model.model_fields) if model is not None else ()


def narrative_params(framework_key: str, body: Any) -> Dict[str, str]:
    """The narrative a POST carried, as builder params; absent and null keys are left out.

    Raises `pydantic.ValidationError` for a body this report does not take: an unknown
    key, another report's key, or a value that is not text.
    """
    model = REPORT_NARRATIVE_BODIES.get(framework_key, NoReportNarrativeBody)
    parsed = model.model_validate({} if body is None else body)
    return {k: v for k, v in parsed.model_dump().items() if v is not None}
