from pydantic import (
    BaseModel, ConfigDict, Field, SecretStr, StrictBool, StrictFloat, StrictInt,
)
from typing import Optional, List, Any, Union

class UploadResponse(BaseModel):
    records_ingested: int
    issues: List[str]

class SummaryRow(BaseModel):
    scope: str
    category: str
    co2e: float

class SummaryResponse(BaseModel):
    total_co2e: float
    by_scope: List[SummaryRow]
    by_category: List[SummaryRow]
    notes: Optional[str] = None


# --- Narrative request bodies ------------------------------------------------
#
# Narrative free text and person-identifying values travel in the request BODY, never in
# the query string.
#
# The shipped production command logs the full request line verbatim — including on
# requests that fail authorisation, and with no deletion path. So an assurance finding's
# description, an assuror's name, or the note explaining why a misstatement was accepted,
# sent as `?description=...`, came to rest in an access log that nobody can redact and
# that was never meant to hold it. A request body is not part of the request line.
#
# Every field defined below is either prose a person wrote or the name of a person or
# firm. Codes, enums, identifiers, dates, currencies and units stay in the query string:
# they are not narrative, and moving them would be churn without a reason.


class NarrativeBody(BaseModel):
    """Base for the bodies below: unknown keys are REFUSED, not ignored.

    A client that misspells `resolution_note` has to be told. Silently accepting the
    request and storing no note would be the same defect in a new place — a write that
    looks like it succeeded while the narrative it carried is gone.
    """
    model_config = ConfigDict(extra="forbid")


class UserBody(NarrativeBody):
    """A person's email and name — person-identifying by DESIGN, not incidentally.

    These are the two columns in the whole schema that identify an individual on
    purpose, so of everything covered by the rule above they are the clearest case:
    `POST /users?email=someone@firm.test` would come to rest verbatim in an access log
    with no deletion path, including on a request that failed authorisation.
    """
    email: str
    name: Optional[str] = None
    role: str = "member"


class TokenBody(NarrativeBody):
    """What a credential is for (`api_tokens.label`), which usually says whom it is for:
    a person, or the firm a user-less token is issued to (an assuror, a consultancy).
    That is a counterparty's name, the reason `partner_name` and `assuror_name` are in a
    body too. The token's scope, user and lifetime are codes and ids, and stay in the
    query string of POST /tokens."""
    label: str = Field(max_length=200)       # REQUIRED; names a person or firm


class MarketInstrumentBody(NarrativeBody):
    description: Optional[str] = None


class CbamGoodBody(NarrativeBody):
    description: Optional[str] = None
    installation: Optional[str] = None       # names an operator's facility


class LcaItemBody(NarrativeBody):
    description: Optional[str] = None


class NatureImpactBody(NarrativeBody):
    description: Optional[str] = None


class ConsolidationBody(NarrativeBody):
    reason: str                              # REQUIRED; checked for boilerplate


class EntityBody(NarrativeBody):
    equity_share_basis: Optional[str] = None
    control_rationale: Optional[str] = None


class EntityCorrectionBody(NarrativeBody):
    """A correction of one reporting entity (POST /entities/{id}/correct).

    Which keys are PRESENT is the request, as in HourlyMeterCorrectionBody: null clears a
    fact back to "not asserted", which a query string cannot say. The facts are strict: a
    JSON `true` is no percentage, and "no" is no judgement about control."""
    reason: Optional[str] = None             # why the entity was wrong; REQUIRED
    name: Optional[str] = None
    entity_ref: Optional[str] = None
    accounting_category: Optional[str] = None
    equity_share_pct: Optional[Union[StrictInt, StrictFloat]] = None
    equity_share_basis: Optional[str] = None
    financial_control: Optional[StrictBool] = None
    joint_financial_control: Optional[StrictBool] = None
    operational_control: Optional[StrictBool] = None
    control_rationale: Optional[str] = None
    in_consolidated_accounting_group: Optional[StrictBool] = None
    effective_from: Optional[str] = None
    effective_to: Optional[str] = None


class EntityWithdrawalBody(NarrativeBody):
    reason: Optional[str] = None             # why it was declared by mistake; REQUIRED


class Scope3DeclarationBody(NarrativeBody):
    justification: Optional[str] = None
    method_description: Optional[str] = None
    declared_by: Optional[str] = None        # names a person


class EngagementBody(NarrativeBody):
    assuror_name: Optional[str] = None       # names a person or firm


class FindingBody(NarrativeBody):
    description: str                         # REQUIRED


class ResolveFindingBody(NarrativeBody):
    resolution_note: str                     # REQUIRED


class ConcludeBody(NarrativeBody):
    opinion_note: Optional[str] = None


class DisposeFindingBody(NarrativeBody):
    note: str                                # REQUIRED


class DeliverabilityLinkBody(NarrativeBody):
    rationale: Optional[str] = None


class HourlyMeterBody(NarrativeBody):
    label: Optional[str] = None              # a site's name; may name a household


class HourlyMeterCorrectionBody(NarrativeBody):
    """A correction of one meter registration (POST /hourly/meters/{id}/correct).

    Which keys are PRESENT is the request: a key present is set, present as null is
    cleared, absent is untouched (read from pydantic's `model_fields_set`). So the codes
    and dates travel here with the reason, unlike the registration's: a query string
    cannot say null. `reason` is checked by the service, so a missing, null and blank
    reason are one refusal."""
    reason: Optional[str] = None             # why the registration is wrong; REQUIRED
    metering_point: Optional[str] = None
    entity_id: Optional[StrictInt] = None
    label: Optional[str] = None
    active_from: Optional[str] = None        # YYYY-MM-DD, inclusive
    active_to: Optional[str] = None          # YYYY-MM-DD, inclusive; null un-retires


class HourlyMeterWithdrawalBody(NarrativeBody):
    reason: Optional[str] = None             # why it was never a meter; REQUIRED


class CertificateWithdrawalBody(NarrativeBody):
    reason: Optional[str] = None             # why it was registered in error; REQUIRED


class CrosswalkRetirementBody(NarrativeBody):
    reason: Optional[str] = None             # why the version was withdrawn; REQUIRED


class RegisterVoidBody(NarrativeBody):
    reason: Optional[str] = None             # why the record was a mistake; REQUIRED


class CrosswalkRegistrationBody(NarrativeBody):
    """The narrative of an own crosswalk version (POST /crosswalks/own). The schemes and
    the version stay in the query: they are codes. `source` is REQUIRED, and checked by
    the service, so a missing, null and blank source are one refusal."""
    source: Optional[str] = None             # who prepared the mapping; may name a person
    licence: Optional[str] = None
    url: Optional[str] = None                # where it is documented; may be a personal link


class PactClientBody(NarrativeBody):
    partner_name: Optional[str] = None       # names a counterparty


class PactRecipientBody(BaseModel):
    """Where, and with which partner-issued credentials, to deliver PACT events.

    Not narrative, but in the body for the stronger reason: `recipient_client_secret` is
    a credential, and a query string is logged verbatim. `SecretStr` keeps it out of any
    repr or validation message; unknown keys are refused, as for every body here.

    Named `recipient_*` because the path already carries a `client_id` — the one THIS
    tenant issued to the partner. These are the opposite pair: what the partner issued
    to us.
    """
    model_config = ConfigDict(extra="forbid")
    events_url: str = Field(min_length=1, max_length=2048)
    token_url: str = Field(min_length=1, max_length=2048)
    recipient_client_id: str = Field(min_length=1, max_length=512)
    recipient_client_secret: SecretStr = Field(min_length=1, max_length=4096)


class Iso140642Body(NarrativeBody):
    baseline_justification: Optional[str] = None
    project_name: Optional[str] = None


class Sb253Body(NarrativeBody):
    assurance_provider: Optional[str] = None  # names a firm
