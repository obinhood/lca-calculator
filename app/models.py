from typing import Optional

from sqlalchemy import Column, Integer, String, Float, Date, ForeignKey, Boolean, Text, UniqueConstraint, CheckConstraint, Index, or_, text
from sqlalchemy.orm import relationship, validates
from .database import Base

class Organisation(Base):
    __tablename__ = "organisations"
    id = Column(Integer, primary_key=True)
    name = Column(String, unique=True, nullable=False)
    sector = Column(String, nullable=True)
    # --- Entity profile: SIZE, FOOTPRINT-OF-OPERATIONS and LISTING STATUS ---------------
    # These decide which disclosure regimes COMPEL a filing (services/applicability.py).
    # They are deliberately NOT frozen onto calculation runs, unlike `sector`: "which
    # sector was my screening challenged against" is a property of a past run, whereas
    # "what must I file" is a live question about the entity as it is today. Freezing it
    # would answer last year's question with last year's headcount.
    employees = Column(Integer, nullable=True)             # average FTE over the year
    annual_turnover = Column(Float, nullable=True)         # NET turnover / revenue
    balance_sheet_total = Column(Float, nullable=True)     # gross assets
    financials_currency = Column(String, nullable=True)    # ISO 4217 for both figures above
    financials_as_of = Column(String, nullable=True)       # ISO date the figures describe
    # JSON list of jurisdiction codes where the entity operates, is established, or is
    # listed — a group can be in scope of several regimes at once, so this is not a
    # single "home country".
    jurisdictions = Column(Text, nullable=True)
    # Where the entity's securities trade, if anywhere: several regimes key off listing
    # rather than size. JSON list; empty/absent means unlisted.
    listed_markets = Column(Text, nullable=True)
    # SHA-256 hash of the org's API key (the plaintext key is returned exactly
    # once at registration and never stored). Supports rotation (new hash) and
    # revocation (revoked=True disables the key without deleting the org's data).
    api_key_hash = Column(String, unique=True, nullable=True, index=True)
    api_key_revoked = Column(Boolean, nullable=False, default=False)
    key_rotated_at = Column(String, nullable=True)
    # GHG Protocol Ch.3 consolidation approach: operational_control | financial_control |
    # equity_share. Now APPLIED by the calc engine (see services/boundary.py): it decides
    # what share of each ReportingEntity's emissions enters the inventory. Validated
    # against boundary.APPROACHES in code, not a DB CHECK (organisations is an FK target,
    # and the Corporate Standard is under revision with the approaches themselves in scope).
    consolidation_approach = Column(String, nullable=True, default="operational_control")
    # GHG Protocol Ch.3 asks a company to state AND justify its chosen approach. A reason
    # cannot be defaulted or back-filled — fabricating one is the very failure this fixes —
    # so it is NULL until a human writes it.
    consolidation_approach_reason = Column(Text, nullable=True)
    # WHO stated that reason, and when. `Principal.actor` of the request that set it —
    # see services/attribution.py for the vocabulary and why NULL is never back-filled.
    # Plain Integer, no ForeignKey: organisations is an FK target, so an FK here would
    # need a batch recreate of the tenant table itself; `actor` is the evidence and
    # survives the user row, the id is a reporting convenience.
    consolidation_approach_actor = Column(String, nullable=True)
    consolidation_approach_actor_user_id = Column(Integer, nullable=True)
    consolidation_approach_decided_at = Column(String, nullable=True)   # ISO-8601 UTC
    # --- Data lifecycle (GDPR Art. 5(1)(e) storage limitation) -------------------------
    # How many days of activity history this tenant wants kept. NULL is the ONLY default
    # and means "keep indefinitely" — NOT "keep zero". A processor must never invent a
    # retention period on the controller's behalf, and a defaulted number here would
    # start erasing a customer's inventory because nobody filled a form in.
    # Applied only when a caller explicitly runs POST /retention/apply; there is no
    # scheduler, so nothing is ever deleted by the mere passage of time.
    retention_days = Column(Integer, nullable=True)


def organisation_accepts_credentials(org: Optional[Organisation]) -> bool:
    """THE KILL SWITCH. One definition, read by every credential the tenant has issued.

    `POST /organisations/revoke_key` sets `api_key_revoked`, and every credential whose
    authority comes from this organisation must then stop working:

      * the organisation key and every scoped API token (`main._resolve_principal`);
      * the assuror's engagement token (`main._engagement_for_reader`);
      * PACT partner client credentials at `/auth/token` (`pact_host.issue_token`);
      * PACT bearer tokens on the `/3/...` routes (`pact_host.resolve_token`).

    One reader is not a credential the tenant issued: the outbound PACT worker
    (`pact_delivery.deliver_due`) authenticates with the PARTNER's credential, so it read
    no flag and kept sending a revoked tenant's footprints. It now HOLDS that tenant's
    queued events, unsent, until the flag is cleared or 72 hours pass.

    Before this was shared, only `_resolve_principal` read the flag. The assuror's token
    kept reading the engagement and its lineage, and PACT partners kept minting bearer
    tokens and reading every published footprint, after the tenant had pulled the
    switch.

    A SUSPENSION, NOT A DELETION. The flag is read when a credential is used, and nothing
    is deleted when it is set, so clearing it brings back every credential that is
    otherwise still valid (not revoked one by one, not expired, its user not suspended).
    That was already how `_resolve_principal` treated API tokens, and every other
    credential now matches it. The tenant cannot clear the flag itself: `rotate_key`
    needs a live admin credential, and none exists while the flag is set. Restoring a
    revoked organisation is an operator action.

    `None` (no such organisation) never accepts a credential.
    """
    return org is not None and not org.api_key_revoked


class User(Base):
    """A named person inside ONE organisation, so "who decided" can be recorded.

    Until now the only principal was `Organisation.api_key_hash` — one shared secret per
    tenant, with no owner, no role and no way to offboard a leaver without rotating the
    key for everybody. The mapping audit trail could record that a decision was made and
    not who made it.

    SCOPED TO ONE ORGANISATION ON PURPOSE, and this is the design decision worth
    defending. A person who works across three tenants gets three rows and three
    credentials, not one identity spanning them. The alternative — a global `users` table
    joined by a membership — is the better entity model in the abstract and the wrong one
    here: `services/lifecycle.py` classifies EVERY table as tenant-scoped or global
    reference, and a cross-tenant table would be a second unscoped tenant surface in a
    product whose last security finding was exactly that (`emission_factors`, readable
    without a credential). It would also make tenant deletion conditional on a user's
    other memberships, so "delete everything for this tenant" would stop being a
    statement about one organisation.

    Consultancies and assurors, who genuinely work across tenants, are served by
    `ApiToken` instead: a scoped, expiring, revocable credential issued BY the tenant,
    which is what an auditor should hold rather than a seat inside the client.
    """
    __tablename__ = "users"
    __table_args__ = (
        # Email identifies a person WITHIN a tenant. Not globally unique, because the
        # same person legitimately holds a separate account in each tenant they serve.
        UniqueConstraint("organisation_id", "email", name="uq_user_org_email"),
        CheckConstraint("role IN ('owner','admin','member','auditor')",
                        name="ck_user_role"),
        CheckConstraint("status IN ('active','suspended')", name="ck_user_status"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    email = Column(String, nullable=False)
    name = Column(String, nullable=True)
    # owner  — may manage users and tokens, delete the tenant, take or kill its key, and
    #          act on owners and their tokens (`main.Principal.may_act_as_owner`)
    # admin  — may manage users and tokens, other than owners and owners' tokens
    # member — may read and write inventory data
    # auditor— may READ only; never writes, whatever the token says
    role = Column(String, nullable=False, default="member")
    # Suspension is the joiner-mover-LEAVER path. It is deliberately not a delete: a
    # departed preparer's name must stay attached to the decisions they made, or the
    # audit trail this platform exists to produce loses its actor.
    status = Column(String, nullable=False, default="active")
    created_at = Column(String, nullable=True)
    suspended_at = Column(String, nullable=True)
    # WHO created this person's account — `Principal.actor` of the request. A named
    # person's judgement is only as good as the identity behind it, and the shared
    # organisation key can create a user in one call. NULL = created before this was
    # recorded; never back-filled. No ForeignKey (see services/attribution.py).
    created_by = Column(String, nullable=True)
    created_by_user_id = Column(Integer, nullable=True)


class ApiToken(Base):
    """A credential a request actually authenticates with: hashed, scoped, EXPIRING.

    Modelled on `PactToken`, which already got the two things that matter right — stored
    by hash, and `expires_at` NOT NULL so "a leaked token has a bounded life and
    revocation is a delete rather than a hope". The gap it leaves is scope, which is why
    this carries one.

    THIS IS ALSO THE FIX FOR ASSUROR ACCESS. `AssuranceEngagement.access_token_hash` is a
    bare hash column with no scope (and, until it gained `access_token_expires_at` and
    `access_revoked_at`, no expiry and no revocation either). In practice the only way
    to let an auditor read a filed run was to hand over the tenant's write key. A token
    here with `scopes='read'`, an expiry and `revoked_at` replaces that, and because the
    column is named `token_hash` it is already covered by
    `services/lifecycle.NEVER_SERIALISE`, so no read path can serialise it by forgetting.
    """
    __tablename__ = "api_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_api_token_hash"),
        # An unexpiring credential is the defect, so the column is NOT NULL and there is
        # no sentinel for "never".
        CheckConstraint("scopes IN ('read','write','admin')", name="ck_api_token_scopes"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    # NULL for a token issued to a party that is not a seat inside the tenant — an
    # assuror, a consultancy, a CI job. Those are exactly the cases that previously had
    # to borrow the tenant's own key.
    user_id = Column(Integer, ForeignKey("users.id"), nullable=True, index=True)
    label = Column(String, nullable=False)          # what this credential is for
    token_hash = Column(String, nullable=False, index=True)
    scopes = Column(String, nullable=False, default="read")
    expires_at = Column(String, nullable=False)     # ISO-8601 UTC, mandatory
    created_at = Column(String, nullable=True)
    last_used_at = Column(String, nullable=True)
    # Revocation is recorded rather than deleted so a filed audit trail can still say
    # which credential acted, after that credential stops working.
    revoked_at = Column(String, nullable=True)
    # WHO minted it. The shared organisation key can mint a token for ANY user, so
    # whoever holds that key can act as any named person — and a judgement recorded as
    # 'user:<email>' says nothing about that unless issuance is recorded. The evidence
    # pack discloses named-person judgements by holders of such tokens. NULL = issued
    # before this was recorded, which the pack reports as UNKNOWN, never as clean.
    issued_by = Column(String, nullable=True)
    issued_by_user_id = Column(Integer, nullable=True)


class ActivityRecord(Base):
    __tablename__ = "activities"
    # SQLite gives a new row the highest id plus one, so an upload after the highest was
    # erased took the id that findings and screening passes name. AUTOINCREMENT never gives
    # an id twice (migration f5c2e8a70b14); PostgreSQL's sequence never does.
    __table_args__ = {"sqlite_autoincrement": True}
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"))
    date = Column(String)  # ISO date — the single point the record is attributed by
    # The CONSUMPTION WINDOW this record covers, when it is a period rather than a point
    # (a supply invoice spanning a month, a meter read between two dates). Both NULL =
    # attribute wholly by `date`, exactly as before — so every pre-existing activity and
    # every filed run is unchanged. When declared and the window straddles a reporting
    # period boundary, the quantity is PRORATED by the overlap so the emissions land in
    # the year they occurred instead of wholly in whichever year `date` happens to fall.
    coverage_start = Column(String, nullable=True)   # ISO
    coverage_end = Column(String, nullable=True)     # ISO, inclusive
    category = Column(String)  # electricity, gas, diesel, flight, train, car, waste, spend
    subcategory = Column(String)  # economy/short-haul, etc.
    description = Column(Text)
    quantity = Column(Float)
    unit = Column(String)  # kWh, L, kg, tkm, pkm
    geo = Column(String)   # country/region code
    source_file = Column(String)
    # SHA-256 of the uploaded file content; used to reject accidental re-uploads
    # of the same file (double-counted emissions on a retry/double-click).
    upload_hash = Column(String, nullable=True, index=True)
    # GHG Protocol scope ("1"|"2"|"3"). EXPLICIT PREPARER DECLARATION ONLY — compute_co2e
    # must never write a derived scope back here (same doctrine as ghgp_category below).
    # A write-back was re-read as scope_source="explicit" on the next run, which made a
    # machine guess indistinguishable from a declaration, silently dropped the
    # assumed-scope caveat from a run whose data had not changed, and put the activity
    # permanently beyond the reach of a later SCOPE_RULES correction.
    # NULL (the normal case) = derive per run from the category; the derived value is
    # frozen on EmissionLineItem.scope with details["scope_source"] beside it.
    scope = Column(String)
    # PREPARER-DECLARED series identity for period-over-period screening. NULL is
    # the normal case and means "not enrolled" — it is NEVER written back by the
    # engine, for the same reason `scope` and `ghgp_category` are not: a derived
    # value written here would be indistinguishable from a declaration on the next
    # run, and would put the row beyond the reach of a later correction.
    #
    # Why declared and not inferred: nothing else on this row identifies a meter or
    # a site. The shipped demo separates HQ from workshop electricity by description
    # string alone, so a key inferred from category+subcategory+geo+entity would
    # merge two physical sites and report their sum as one trend — a real jump at
    # one site would vanish into a flat total, and a site opening would read as a
    # data error.
    series_key = Column(String, nullable=True, index=True)
    # The PREPARER-DECLARED classification chain this row's spend factor was
    # reached through, as a JSON array of hops. Never written by the engine, for
    # the same reason as `scope` and `series_key`: a chain the engine inferred
    # would be indistinguishable from one the preparer stood behind.
    #
    # NULL means no chain was declared, and the uncertainty propagation adds
    # nothing — which is honest, not clean: a spend line mapped through an
    # undeclared chain still carries that error, it simply is not quantified.
    crosswalk_chain = Column(Text, nullable=True)
    mapping_confidence = Column(Float)  # 0-1
    factor_id = Column(Integer, ForeignKey("emission_factors.id"), nullable=True)
    # Human-review gate (Gap 6): coarse resolver matches are SUGGESTED, not bound.
    # factor_id is only set by an exact match (auto) or a human decision.
    suggested_factor_id = Column(Integer, ForeignKey("emission_factors.id"), nullable=True)
    mapping_status = Column(String, default="unmapped")  # unmapped | auto | needs_review | approved | overridden
    mapping_basis = Column(String, nullable=True)  # exact | category_geo | category_only | fuzzy_subcategory
    provenance = Column(String)  # process/eeio/hybrid
    # GHG Protocol Scope 3 category (1-15). EXPLICIT USER INPUT ONLY — compute_co2e
    # must never write a derived value back here: that would destroy the
    # explicit-vs-derived distinction which is what makes a map-version change
    # detectable. Meaningful only when the line's frozen scope is "3".
    # Deliberately NO DB CheckConstraint: adding one to this FK-target table would
    # need batch_alter_table under PRAGMA foreign_keys=ON, and a constraint declared
    # on the model but not in the migration would exist in tests (create_all) and
    # NOT in production (alembic). The 1..15 range is enforced in code instead.
    ghgp_category = Column(Integer, nullable=True)
    # The operation this activity belongs to (GHGP Ch.3 organisational boundary).
    # NULL = the reporting organisation ITSELF, which owns and controls itself -> share
    # 1.0 under all three approaches. Every pre-existing row is NULL, so the boundary is
    # a no-op until entities exist — that is the whole backward-compatibility mechanism.
    # Deliberately a plain Integer with NO ForeignKey, same doctrine as ghgp_category
    # above: an FK on this FK-target table would need batch_alter_table, and an FK could
    # not enforce the TENANT match anyway — which is the check that actually matters.
    # Existence + org ownership are validated at the API boundary and re-checked by the gate.
    entity_id = Column(Integer, nullable=True, index=True)

    # --- WHO made each preparer declaration above (services/attribution.py) -----------
    # scope, ghgp_category, entity_id, the coverage window, series_key and crosswalk_chain
    # are each a preparer's JUDGEMENT. Each records the authenticated principal that last
    # wrote it, through the same `actor_fields` as every other judgement: `<decl>_actor`
    # is `Principal.actor` ('user:<email>', 'token:<id>', 'org_key', or 'engine' for the
    # demo seed), `<decl>_actor_user_id` is set only for a named user, and
    # `<decl>_declared_at` is when. NULL = declared before this was recorded, and NEVER
    # back-filled: a run counts it as "no actor recorded". A run freezes these onto its
    # own lines (EmissionLineItem.details["declared_by"]), so a later re-declaration
    # cannot rewrite who a filed run rested on. Not in activities_fingerprint: who
    # declared a value does not change the figure.
    scope_actor = Column(String, nullable=True)
    scope_actor_user_id = Column(Integer, nullable=True)
    scope_declared_at = Column(String, nullable=True)
    ghgp_category_actor = Column(String, nullable=True)
    ghgp_category_actor_user_id = Column(Integer, nullable=True)
    ghgp_category_declared_at = Column(String, nullable=True)
    entity_actor = Column(String, nullable=True)
    entity_actor_user_id = Column(Integer, nullable=True)
    entity_declared_at = Column(String, nullable=True)
    coverage_window_actor = Column(String, nullable=True)
    coverage_window_actor_user_id = Column(Integer, nullable=True)
    coverage_window_declared_at = Column(String, nullable=True)
    series_key_actor = Column(String, nullable=True)
    series_key_actor_user_id = Column(Integer, nullable=True)
    series_key_declared_at = Column(String, nullable=True)
    crosswalk_chain_actor = Column(String, nullable=True)
    crosswalk_chain_actor_user_id = Column(Integer, nullable=True)
    crosswalk_chain_declared_at = Column(String, nullable=True)

    # --- Erasure tombstone (GDPR Art. 17 / Art. 28(3)(g)) -----------------------------
    # Set when this row's FREE TEXT was erased but the row itself had to stay because a
    # filed calculation run froze it. NULL = never redacted. See services/lifecycle.py
    # for why redaction and not deletion, and why this cannot move a published figure:
    # activities_fingerprint() hashes id/factor/quantity/unit/date/category/... and
    # deliberately NOT description or source_file, so a redacted row leaves every
    # existing run's staleness signal bit-identical.
    #
    # These two columns are NOT in that fingerprint either, for the same reason.
    redacted_at = Column(String, nullable=True)        # ISO timestamp (UTC)
    redaction_reason = Column(String, nullable=True)   # erasure_request | retention | ...

    # A void (POST /activities/{id}/void): entered by mistake. The row stays, and no run
    # counts it from then on (services/activity_void.live). Not in the fingerprint either:
    # a voided row leaves the set the fingerprint is taken over, which is what makes a run
    # that froze it read as stale.
    voided_at = Column(String, nullable=True)
    void_reason = Column(Text, nullable=True)          # free text: a redaction clears it
    voided_actor = Column(String, nullable=True)
    voided_actor_user_id = Column(Integer, nullable=True)

    factor = relationship("EmissionFactor", back_populates="activities",
                          foreign_keys=[factor_id])
    suggested_factor = relationship("EmissionFactor", foreign_keys=[suggested_factor_id])

class EmissionFactor(Base):
    __tablename__ = "emission_factors"
    __table_args__ = (
        # A negative factor would turn a source into a sink and silently understate
        # the total. NULL is allowed: per-gas factors carry no aggregate `value`.
        CheckConstraint("value >= 0", name="ck_factor_value_nonneg"),
        # ONE factor per (organisation, received PACT footprint): `version` is the pf_id, in
        # any letter case. pact_factor.materialise looks for it before inserting, and this
        # refuses the second of two calls that both looked first, so a portfolio is never
        # split across two identical factors. Partial: other sources reuse a version by
        # design. NULL organisation_id rows are distinct, as in any unique index.
        Index("uq_factor_pact_footprint", "organisation_id", "source", text("lower(version)"),
              unique=True, sqlite_where=text("source = 'PACT'"),
              postgresql_where=text("source = 'PACT'")),
    )
    id = Column(Integer, primary_key=True)
    # Tenancy. NULL = platform reference data, readable by every tenant; set = this
    # tenant's own row (a PACT supplier footprint, a privately licensed set) and
    # readable only by them. Enforced through models.factor_visible_to(), never by
    # a predicate written out again at the call site.
    organisation_id = Column(Integer, ForeignKey("organisations.id"),
                             nullable=True, index=True)
    source = Column(String)  # DEFRA2024 (demo), etc.
    version = Column(String) # 2024.1
    geography = Column(String) # GB, EU, Global
    year = Column(Integer)
    category = Column(String) # electricity, diesel, flight, etc.
    subcategory = Column(String) # tech / route
    unit = Column(String) # per kWh, per L, per tkm, per pkm, per kg — or a currency code (GBP/EUR) for spend-based EEIO factors
    gwp_set = Column(String) # GWP vintage baked into `value` (aggregate factors only)
    value = Column(Float) # kgCO2e per unit
    # GHG Protocol Scope 3 calculation-method hierarchy (Technical Guidance):
    # supplier_specific > hybrid > average_data (activity-based) > spend_based (EEIO).
    # Drives resolver preference and the primary-data-share metric.
    method_type = Column(String, nullable=True, default="average_data")
    # LCA system boundary of the factor (cradle_to_gate | cradle_to_grave |
    # gate_to_gate | well_to_tank | combustion | generation | waste_treatment ...).
    # Boundary metadata MUST live on the factor: combining e.g. a cradle-to-gate
    # material factor with a separate use-phase factor without it double counts.
    lca_boundary = Column(String, nullable=True)
    # Per-gas decomposition: kg of ACTUAL GAS emitted per activity unit. When set,
    # the calc engine applies the requested GWP set at CALCULATION time
    # (co2e = kg_co2*1 + kg_ch4*GWP(CH4) + kg_n2o*GWP(N2O)) — this is what makes
    # the AR5/AR6 switch real. When NULL, `value` is used with a gwp_set check.
    #
    # These three columns hold ONLY CO2, CH4 and N2O. Every other gas — the HFCs,
    # PFCs, SF6 and NF3 that complete the Kyoto basket — lives in the
    # `factor_gas_masses` association table below, so that adding a gas is data
    # rather than a migration. gwp.gas_masses_for_factor() is the ONE reader that
    # unions the two stores; no other code path may read these columns to build a
    # CO2e figure, or the stores drift apart.
    kg_co2 = Column(Float, nullable=True)
    kg_ch4 = Column(Float, nullable=True)
    kg_n2o = Column(Float, nullable=True)
    # CH4 origin routes the GWP variant (services/gwp.gas_masses_for_factor). Per the
    # GHG Protocol's methane instruction: "fossil" ONLY for fossil fugitive sources and
    # industrial processes; "biogenic" selects the NON-FOSSIL value, which every other
    # source takes — combustion of fossil fuels included — as do landfill and organic
    # sources. NULL falls back to the platform-default bare CH4 key (not an IPCC value).
    ch4_origin = Column(String, nullable=True)
    # Biogenic CO2 (kg per unit) — ISO 14067: reported SEPARATELY, never netted
    # into the fossil total. Kept outside total_co2e and surfaced on its own.
    kg_co2_biogenic = Column(Float, nullable=True)
    # Spend-based (EEIO) economics. A spend factor is priced per currency-unit of a
    # SPECIFIC base year at a SPECIFIC price basis — spend must be inflation-adjusted
    # to base_year and FX-converted at the base-year rate before applying `value`.
    base_year = Column(Integer, nullable=True)             # e.g. 2019 for EXIOBASE
    price_basis = Column(String, nullable=True)            # basic | purchaser
    supersedes_id = Column(Integer, nullable=True)

    activities = relationship("ActivityRecord", back_populates="factor",
                              foreign_keys="ActivityRecord.factor_id")
    # Per-gas masses for every gas WITHOUT a dedicated column (HFCs, PFCs, SF6, NF3).
    # Eager-loaded: the calculation engine reads the gas map for every mapped activity,
    # so a lazy load here is an N+1 across the whole inventory.
    gas_masses = relationship("FactorGasMass", back_populates="factor",
                              cascade="all, delete-orphan", lazy="selectin")

    @property
    def has_gas_breakdown(self) -> bool:
        """True if this factor carries per-gas masses, so GWP applies at calc time.

        Must consider the association table as well as the three columns: an SF6 or
        refrigerant factor has NO column-backed mass at all, and reading only the
        columns would class it as aggregate-only and vintage-check a factor that is
        in fact vintage-free.
        """
        if any(v is not None for v in (self.kg_co2, self.kg_ch4, self.kg_n2o)):
            return True
        return bool(self.gas_masses)


class FactorGasMass(Base):
    """One gas's mass on one emission factor, for every gas without a column.

    This is what makes all seven Kyoto-basket gas families representable. Before it
    existed the schema had mass columns for CO2, CH4 and N2O only: SF6 and NF3 had
    GWP values no code path could reach, and HFCs and PFCs had neither a GWP nor a
    column — so a fugitive refrigerant leak could not be expressed at all, and any
    installation with an F-gas had its "annual emissions" figure wrong by
    construction.

    An ASSOCIATION TABLE rather than a column per species, because:

      * The AR6 halocarbon list runs to ~90 species and grows with every assessment
        cycle. A column per gas is a migration per cycle, and a schema that can only
        hold today's gases is wrong again at the next expansion.
      * A nullable column cannot distinguish "never measured" from "measured and
        zero". Here, NO ROW means the gas was not measured and a row of 0.0 means it
        was measured and is zero — the platform's NULL-vs-empty invariant.
      * It is queryable: "does this factor carry an F-gas?" is a predicate an ETS or
        F-gas completeness check can run in SQL, not a JSON scan.

    `gas` is the identity used by services/gwp.py — a pure species ("HFC-134a",
    "SF6") or a shipped refrigerant blend ("R-410A"), whose GWP is composed from its
    components at calculation time. It must NOT name a column-backed gas
    (CO2/CH4/N2O); gwp.gas_masses_for_factor() raises if it does, rather than
    double counting or dropping that gas.

    `kg_per_unit` is kg of ACTUAL GAS per activity unit — never a CO2e figure. The
    whole point is that the GWP set is applied at calculation time, so a stored CO2e
    would re-freeze a vintage into the factor and make the AR5/AR6 switch cosmetic
    again for exactly the gases where the two sets differ most.
    """
    __tablename__ = "factor_gas_masses"
    __table_args__ = (
        # One row per (factor, gas): a second row for the same gas would be summed or
        # silently shadowed depending on read order.
        UniqueConstraint("factor_id", "gas", name="uq_factor_gas"),
        # A negative mass would turn a source into a sink and net a removal into the
        # gross total — the same reasoning as ck_factor_value_nonneg on the aggregate
        # `value`, which the per-gas path would otherwise bypass.
        CheckConstraint("kg_per_unit >= 0", name="ck_factor_gas_mass_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    factor_id = Column(Integer, ForeignKey("emission_factors.id"), nullable=False,
                       index=True)
    gas = Column(String, nullable=False)
    kg_per_unit = Column(Float, nullable=False)

    factor = relationship("EmissionFactor", back_populates="gas_masses")


def factor_visible_to(organisation_id: Optional[int]):
    """THE visibility rule for emission factors. One definition, every read path.

    NULL `organisation_id` is platform reference data — DEFRA, USEEIO, whatever the
    operator loaded with scripts/load_factors.py — and every tenant may read it. A
    non-NULL one was contributed BY that tenant: a supplier footprint received over
    PACT, or a set they licensed themselves. Only they may read it.

    `organisation_id=None` means an unauthenticated or platform caller, and sees the
    global rows alone. That is deliberately the conservative default: a caller that
    cannot name a tenant must never be handed a tenant's row.

    Apply this at EVERY path that serves or resolves factors for a tenant. The
    callers are pinned by tests/test_factor_tenancy.py, so a new read path that
    forgets it fails the suite rather than leaking quietly.
    """
    if organisation_id is None:
        return EmissionFactor.organisation_id.is_(None)
    return or_(EmissionFactor.organisation_id.is_(None),
               EmissionFactor.organisation_id == organisation_id)


class FxRate(Base):
    """Reference FX rate: 1 base_currency = `rate` quote_currency in `year`.

    Spend-based EEIO conversion uses the rate of the FACTOR's base year, not the
    spot rate (GHG Protocol / EEIO practice). Global reference data, not per-org.
    """
    __tablename__ = "fx_rates"
    __table_args__ = (
        # Append-only: no unique constraint — corrections INSERT a new row and
        # lookups take the latest (highest id), so the value history an assurer
        # needs is never overwritten in place.
        CheckConstraint("rate > 0", name="ck_fx_rate_pos"),
    )
    id = Column(Integer, primary_key=True)
    base_currency = Column(String, nullable=False)   # e.g. GBP
    quote_currency = Column(String, nullable=False)  # e.g. EUR
    year = Column(Integer, nullable=False)
    rate = Column(Float, nullable=False)             # quote per 1 base
    recorded_at = Column(String, nullable=True)      # ISO timestamp of entry


class PriceIndex(Base):
    """CPI-style deflator to inflation-adjust spend to a factor's base year.

    index is relative to a fixed reference (ratio of two years' index deflates
    a spend amount between years). Keyed by currency/economy.
    """
    __tablename__ = "price_indices"
    __table_args__ = (
        # Append-only, same rationale as FxRate.
        CheckConstraint("index_value > 0", name="ck_price_index_pos"),
    )
    id = Column(Integer, primary_key=True)
    currency = Column(String, nullable=False)  # economy proxy, e.g. GBP
    year = Column(Integer, nullable=False)
    index_value = Column(Float, nullable=False)
    recorded_at = Column(String, nullable=True)  # ISO timestamp of entry


class ResidualMixRate(Base):
    """A PUBLISHED residual-mix rate for one market and year — global reference data.

    GHG Protocol Scope 2 Guidance: under the market-based method, consumption NOT covered
    by a contractual instrument must be priced at the RESIDUAL MIX — the grid average with
    the attributes other purchasers have already claimed removed. Residual mix is therefore
    always >= the grid average, so pricing uncovered load at the plain grid average double
    counts those attributes and UNDERSTATES the market-based figure.

    Published per market/year by AIB (Europe) and Green-e (US) — reference data of exactly
    the kind FxRate/PriceIndex already are: not per-org, admin-written, corrections
    INSERTed rather than edited. Deliberately NO organisation_id and NO unique constraint:
    the absent unique constraint IS the append-only mechanism (migration 083915258aeb
    dropped uq_fx/uq_price_index for this reason — do not reintroduce it here).

    `status='not_published'` is a first-class, ATTESTED absence: a market where no residual
    mix exists is a fact an assurer needs recorded, not an empty query result.
    """
    __tablename__ = "residual_mix_rates"
    __table_args__ = (
        CheckConstraint("status IN ('published','not_published')", name="ck_rmr_status"),
        # `status` is NOT NULL, so these comparisons are never NULL — no three-valued-logic
        # hole of the kind c8d2e4f6a1b3 had to fix.
        CheckConstraint(
            "(status = 'published' AND kg_co2e_per_kwh IS NOT NULL AND kg_co2e_per_kwh > 0) "
            "OR (status = 'not_published' AND kg_co2e_per_kwh IS NULL)",
            name="ck_rmr_rate_entailment"),
        CheckConstraint("gas_basis IN ('co2','co2e')", name="ck_rmr_gas_basis"),
        CheckConstraint("year >= 1990 AND year <= 2100", name="ck_rmr_year"),
        # An asserted absence must carry its attestation, mirroring the 20-char
        # non-boilerplate floor the Scope 3 screen already applies to exclusions.
        CheckConstraint(
            "status = 'published' OR (publication IS NOT NULL "
            "AND length(trim(publication)) >= 20)",
            name="ck_rmr_absence_attested"),
        Index("ix_residual_mix_market_year", "market", "year"),
    )
    id = Column(Integer, primary_key=True)
    # Normalised UPPER market key. NOT NULL on purpose: a market-less residual mix would be
    # a universal rate applied to every grid on earth. (MarketInstrument.market is nullable
    # because an org's own contract may genuinely omit it; published data may not.)
    market = Column(String, nullable=False)
    year = Column(Integer, nullable=False)          # the year the mix is published FOR
    gwp_set = Column(String, nullable=True)         # NULL = the source states none
    status = Column(String, nullable=False)         # published | not_published
    kg_co2e_per_kwh = Column(Float, nullable=True)  # NULL iff status='not_published'
    gas_basis = Column(String, nullable=False, default="co2e")   # co2 | co2e
    # NOT NULL: a rate without a named publisher is an assertion, not reference data —
    # that belongs in MarketInstrument, which already admits instrument_type='residual_mix'.
    publisher = Column(String, nullable=False)
    publication = Column(Text, nullable=True)       # for not_published this IS the attestation
    source_url = Column(Text, nullable=True)
    published_at = Column(String, nullable=True)    # ISO: when the SOURCE published
    recorded_at = Column(String, nullable=True)     # ISO: when WE entered it


class RunResidualMixStatement(Base):
    """The IMMUTABLE per-run Scope 2 residual-mix statement: one row per (market, year)
    the run's electricity touched.

    Complete by construction (the RunEntityBoundary / RunScope3Declaration doctrine):
    markets fully covered by contractual instruments get a row too (status
    'fully_contractual', zeros), so an assurer sees the whole market population rather
    than having to notice an absence.
    """
    __tablename__ = "run_residual_mix_statements"
    __table_args__ = (
        # SQLite treats NULLs as DISTINCT in a unique index, so market_key/year_key use
        # sentinels ('__unknown__' / 0) rather than NULL — a nullable pair would silently
        # admit duplicate statement rows for the same run.
        UniqueConstraint("run_id", "market_key", "year_key", name="uq_run_rm_statement"),
        CheckConstraint(
            "status IN ('fully_contractual','org_instrument','reference_rate',"
            "'not_published','unresolved_no_reference_data','market_unknown',"
            "'year_unknown','unpriceable')",
            name="ck_rms_status"),
        # NULL-SAFE two-branch form: a bare `status = 'x'` yields NULL when status is NULL
        # and SQLite PASSES a NULL CHECK (the c8d2e4f6a1b3 lesson). status is NOT NULL here,
        # and the form is written so it stays definite regardless.
        CheckConstraint(
            "(status IN ('org_instrument','reference_rate') "
            "AND rate_kg_co2e_per_kwh IS NOT NULL) "
            "OR (status NOT IN ('org_instrument','reference_rate') "
            "AND rate_kg_co2e_per_kwh IS NULL)",
            name="ck_rms_rate_entailment"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    market_key = Column(String, nullable=False)     # '__unknown__' when the geo is absent
    year_key = Column(Integer, nullable=False)      # 0 when the date is unparseable
    status = Column(String, nullable=False)
    rate_kg_co2e_per_kwh = Column(Float, nullable=True)     # the rate ACTUALLY applied
    # Provenance stamps: plain Integer, NO ForeignKey (the ActivityRecord.entity_id /
    # RunScope3Declaration.declaration_id precedent) — they must survive whatever later
    # happens to the source row, and are what RM-B5 re-checks against live data.
    reference_rate_id = Column(Integer, nullable=True)
    # Frozen EVEN WHEN NOT APPLIED, so an org rate that undercuts the published one is
    # detectable frozen-vs-frozen without a live read at render time.
    reference_rate_kg_co2e_per_kwh = Column(Float, nullable=True)
    instrument_id = Column(Integer, nullable=True)
    gwp_match = Column(String, nullable=True)       # matched | matched_gwp_unstated | unverified
    gas_basis = Column(String, nullable=True)
    publisher = Column(String, nullable=True)
    publication = Column(Text, nullable=True)
    kwh_contractual = Column(Float, nullable=False, default=0.0)
    kwh_priced_at_residual = Column(Float, nullable=False, default=0.0)
    kwh_priced_at_grid = Column(Float, nullable=False, default=0.0)
    grid_rate_avg_kg_per_kwh = Column(Float, nullable=True)
    # Spread of the location grid rates across this market's electricity. When an
    # instrument covers only part of the load and the rest falls back to each line's own
    # grid rate, WHICH line was covered changes the total; the spread bounds that swing.
    grid_rate_min_kg_per_kwh = Column(Float, nullable=True)
    grid_rate_max_kg_per_kwh = Column(Float, nullable=True)
    co2e_at_residual_kg = Column(Float, nullable=False, default=0.0)
    co2e_at_grid_kg = Column(Float, nullable=False, default=0.0)
    # The CONSOLIDATED (boundary-share-weighted) understatement this market still carries.
    # Weighted deliberately: every EmissionLineItem.co2e is share-weighted, so an unweighted
    # gap beside a weighted total is the like-for-like error that bit the Cat 11 check.
    gap_consolidated_co2e_kg = Column(Float, nullable=False, default=0.0)
    # The ORG's own residual rate, unblended. RM-B4 must judge what the org asserted,
    # not a bucket average diluted by reference-priced load sharing the same market.
    org_rate_kg_co2e_per_kwh = Column(Float, nullable=True)
    # A rate exists for this market/year but only under ANOTHER GWP vintage. Without this
    # the preparer is told "no residual mix is on file" and sent to load one that is.
    gwp_vintage_mismatch = Column(Boolean, nullable=False, default=False)
    # Electricity lines whose unit would not convert to kWh: they contribute no quantity,
    # so a zeroed bucket must not read as a clean 'fully_contractual' market.
    unpriceable_lines = Column(Integer, nullable=False, default=0)
    residual_mix_version = Column(String, nullable=False)
    frozen_at = Column(String, nullable=False)


class MarketInstrument(Base):
    """A contractual instrument for market-based Scope 2 (GHG Protocol Scope 2 Guidance).

    Hierarchy honoured by the calc engine: supplier_specific / ppa / rec first,
    then residual_mix, then grid-average fallback (= the location factor).
    ``kg_co2e_per_kwh`` is the contractual emission rate (0.0 for RECs/renewable PPAs).

    Volume matching (Scope 2 Guidance Ch. 4): ``coverage_kwh`` is the kWh the
    instrument actually covers; the calc engine allocates it cumulatively across
    the run's electricity consumption and the remainder falls through to the next
    instrument or the grid average. NULL = unbounded (only sensible for
    residual_mix). ``gwp_set`` is the vintage the contractual rate was computed
    with; an instrument is not applied to a run requesting a different set.
    """
    __tablename__ = "market_instruments"
    __table_args__ = (
        CheckConstraint("kg_co2e_per_kwh >= 0", name="ck_instrument_rate_nonneg"),
        # Idempotency, enforced in the DATABASE and not merely checked before the
        # insert: two identical submissions racing each other both read "no existing
        # row" and both write, which is the exact double-count this prevents. NULL is
        # distinct from NULL in both SQLite and Postgres, so instruments written before
        # this column existed never collide with each other.
        UniqueConstraint("organisation_id", "submission_hash",
                         name="uq_instrument_org_submission"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    instrument_type = Column(String, nullable=False)  # supplier_specific | ppa | rec | residual_mix
    kg_co2e_per_kwh = Column(Float, nullable=False)
    coverage_kwh = Column(Float, nullable=True)  # kWh covered; NULL = unbounded
    # The grid/market the instrument belongs to (e.g. "GB", "DE"), matched against
    # the consumption's geo (Scope 2 Guidance quality criteria). NULL = unspecified:
    # the instrument still applies but the allocation is flagged market_unverified.
    market = Column(String, nullable=True)
    # Where an org-supplied residual_mix rate came from (a supplier letter, a national
    # publication). Free text, no CHECK — its absence is a warning, never a blocker.
    rate_source = Column(String, nullable=True)
    gwp_set = Column(String, nullable=True, default="AR6")
    start_date = Column(String, nullable=True)  # ISO; window the instrument covers
    end_date = Column(String, nullable=True)
    description = Column(Text)
    # SHA-256 over the submitted instrument's own fields. A replayed POST produces the
    # same hash and is refused with 409 instead of adding a second identical certificate
    # — which would declare twice the coverage and drive market-based Scope 2 down.
    # NULL on rows written before the column existed.
    submission_hash = Column(String, nullable=True)


class EmissionsTarget(Base):
    """A science-based / net-zero emissions target anchored to an immutable base run.

    Trajectory is assessed against the base run's frozen total, so a target's
    baseline can never drift. ``target_reduction_pct`` is the TOTAL reduction by
    ``target_year`` vs the base year (0-1); the pathway is linear between them.
    """
    __tablename__ = "emissions_targets"
    __table_args__ = (
        CheckConstraint("target_reduction_pct >= 0 AND target_reduction_pct <= 1",
                        name="ck_target_reduction_frac"),
        CheckConstraint("target_year > base_year", name="ck_target_year_after_base"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    name = Column(String, nullable=False)
    target_type = Column(String, nullable=False)   # near_term | long_term | net_zero
    scope_coverage = Column(String, nullable=False, default="1+2")  # e.g. "1+2", "1+2+3"
    base_run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    base_year = Column(Integer, nullable=False)
    target_year = Column(Integer, nullable=False)
    target_reduction_pct = Column(Float, nullable=False)  # total reduction by target year
    ambition = Column(String, nullable=True)       # 1.5C | WB2C | custom
    sbti_validated = Column(Boolean, default=False)
    created_at = Column(String)


class CarbonCredit(Base):
    """A carbon credit holding for neutrality/offset accounting (ISO 14068).

    Only RETIRED credits applied to a specific run count toward a neutrality
    claim. Integrity metadata (ICVCM Core Carbon Principles approval, VCMI claim
    tier, removal vs avoidance) drives the claim-quality guardrails.
    """
    __tablename__ = "carbon_credits"
    __table_args__ = (
        CheckConstraint("quantity_tco2e > 0", name="ck_credit_qty_pos"),
        # A registry serial is globally unique — the standard defence against a credit
        # being double-held/double-retired — compared as IDENTITY (registry_key,
        # serial_key: services/credit_identity.py), so 'Puro' and 'puro ' are one
        # registry, and only over the entries not voided: a voided entry holds no serial,
        # so the credit's true holder can register it. NULL serials repeat freely here;
        # a credit with no serial is identified by its submission hash instead.
        Index("uq_credit_live_serial_key", "registry_key", "serial_key", unique=True,
              sqlite_where=text("voided_at IS NULL"),
              postgresql_where=text("voided_at IS NULL")),
        Index("uq_credit_live_submission", "organisation_id", "submission_hash",
              unique=True, sqlite_where=text("voided_at IS NULL"),
              postgresql_where=text("voided_at IS NULL")),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    registry = Column(String, nullable=False)      # verra | gold_standard | acr | car | puro
    project_id = Column(String, nullable=True)
    serial_number = Column(String, nullable=True)
    vintage_year = Column(Integer, nullable=True)
    quantity_tco2e = Column(Float, nullable=False)
    credit_type = Column(String, nullable=False)   # removal | reduction | avoidance
    ccp_approved = Column(Boolean, default=False)  # ICVCM Core Carbon Principles
    vcmi_claim = Column(String, nullable=True)     # none | silver | gold | platinum
    retired = Column(Boolean, default=False)
    retirement_date = Column(String, nullable=True)
    applied_to_run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=True)
    created_at = Column(String)
    # The registry and serial as identity compares them, kept by `_keep_identity`
    # whenever either is set, whatever writes the row.
    registry_key = Column(String, nullable=True)
    serial_key = Column(String, nullable=True)
    submission_hash = Column(String, nullable=True)   # a credit with no serial: its fields
    # A void (POST /credits/{id}/void): the entry was a mistake. It counts toward no claim
    # and holds no serial; a retirement stays recorded (`retired`), and the run it had
    # been applied to is kept here, off `applied_to_run_id`.
    voided_at = Column(String, nullable=True)
    void_reason = Column(Text, nullable=True)
    voided_actor = Column(String, nullable=True)
    voided_actor_user_id = Column(Integer, nullable=True)
    voided_applied_to_run_id = Column(Integer, nullable=True)

    @validates("registry", "serial_number")
    def _keep_identity(self, name, value):
        from .services.credit_identity import identity_key
        setattr(self, "registry_key" if name == "registry" else "serial_key",
                identity_key(value))
        return value


class TaxonomyActivity(Base):
    """An economic activity for EU Taxonomy alignment reporting.

    Alignment requires: eligible AND substantial-contribution AND DNSH (do no
    significant harm) AND minimum safeguards. Turnover/CapEx/OpEx are the three
    KPIs reported as % aligned.
    """
    __tablename__ = "taxonomy_activities"
    __table_args__ = (
        CheckConstraint("turnover >= 0 AND capex >= 0 AND opex >= 0",
                        name="ck_taxo_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    name = Column(String, nullable=False)
    reporting_year = Column(Integer, nullable=False)
    turnover = Column(Float, nullable=False, default=0.0)
    capex = Column(Float, nullable=False, default=0.0)
    opex = Column(Float, nullable=False, default=0.0)
    eligible = Column(Boolean, nullable=False, default=False)
    substantial_contribution = Column(Boolean, nullable=False, default=False)
    dnsh_pass = Column(Boolean, nullable=False, default=False)
    minimum_safeguards_pass = Column(Boolean, nullable=False, default=False)
    objective = Column(String, nullable=True)  # climate_mitigation | climate_adaptation | ...
    created_at = Column(String)


class LcaAssessment(Base):
    """A life-cycle / sector assessment computed from a bill of items against a
    functional unit (ISO 14067 product PCF, ISO 14083 transport chain, EN 15804
    /EN 15978 construction). Reuses the fail-closed calc engine per item and
    reports by stage/module, total, and per functional unit."""
    __tablename__ = "lca_assessments"
    __table_args__ = (
        CheckConstraint("functional_unit_quantity > 0", name="ck_lca_fu_pos"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    name = Column(String, nullable=False)
    standard = Column(String, nullable=False)   # iso_14067 | iso_14040_44 | iso_14083 | en_15804 | en_15978
    functional_unit = Column(String, nullable=False)   # e.g. "1 kg product", "1 t.km", "1 m2 GFA"
    functional_unit_quantity = Column(Float, nullable=False, default=1.0)
    gwp_set = Column(String, nullable=False, default="AR6")
    created_at = Column(String)


class LcaItem(Base):
    """One input/leg/lifecycle-module line of an assessment."""
    __tablename__ = "lca_items"
    __table_args__ = (
        CheckConstraint("allocation_factor >= 0 AND allocation_factor <= 1",
                        name="ck_lca_alloc"),
    )
    id = Column(Integer, primary_key=True)
    assessment_id = Column(Integer, ForeignKey("lca_assessments.id"), nullable=False)
    stage = Column(String, nullable=False)      # lifecycle stage / EN module (A1-A3, C3, ...) / transport leg
    description = Column(Text, nullable=True)
    quantity = Column(Float, nullable=True)
    unit = Column(String, nullable=True)
    factor_id = Column(Integer, ForeignKey("emission_factors.id"), nullable=True)
    allocation_factor = Column(Float, nullable=False, default=1.0)  # co-product allocation

    factor = relationship("EmissionFactor", foreign_keys=[factor_id])


class FinancedPosition(Base):
    """A financed position for PCAF financed-emissions accounting.

    Financed emissions = attribution factor x investee emissions, where the
    attribution factor = outstanding_amount / attribution_denominator (EVIC for
    listed equity/bonds; total equity+debt for loans; property value for real
    estate — both in the SAME currency, so the ratio is dimensionless).
    ``data_quality_score`` is the PCAF 1 (best/verified) .. 5 (proxy) score.
    """
    __tablename__ = "financed_positions"
    __table_args__ = (
        CheckConstraint("outstanding_amount >= 0", name="ck_fp_outstanding_nonneg"),
        CheckConstraint("attribution_denominator > 0", name="ck_fp_denom_pos"),
        CheckConstraint("data_quality_score >= 1 AND data_quality_score <= 5", name="ck_fp_dq"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    investee_name = Column(String, nullable=False)
    asset_class = Column(String, nullable=False)   # listed_equity | corporate_bonds | business_loans | project_finance | commercial_real_estate | mortgages | motor_vehicle_loans
    currency = Column(String, nullable=False)
    outstanding_amount = Column(Float, nullable=False)
    attribution_denominator = Column(Float, nullable=False)
    investee_scope1_tco2e = Column(Float, nullable=False, default=0.0)
    investee_scope2_tco2e = Column(Float, nullable=False, default=0.0)
    investee_scope3_tco2e = Column(Float, nullable=True)
    investee_revenue_millions = Column(Float, nullable=True)  # for SFDR PAI 3 intensity
    data_quality_score = Column(Integer, nullable=False, default=5)
    as_of_date = Column(String, nullable=True)
    created_at = Column(String)


class AssuranceEngagement(Base):
    """A third-party assurance engagement over one immutable calculation run
    (ISAE 3410 / ISO 14064-3 / ISSA 5000).

    The run's frozen lineage is the evidence base. An unqualified conclusion is
    gated on the readiness checklist passing and no open material findings — the
    conclusion cannot overstate the assurance obtained.
    """
    __tablename__ = "assurance_engagements"
    __table_args__ = (
        CheckConstraint("materiality_pct > 0 AND materiality_pct <= 100",
                        name="ck_assurance_materiality"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    standard = Column(String, nullable=False)   # ISAE_3410 | ISO_14064_3 | ISSA_5000
    level = Column(String, nullable=False)      # limited | reasonable
    assuror_name = Column(String, nullable=True)
    period_label = Column(String, nullable=True)
    materiality_pct = Column(Float, nullable=False, default=5.0)
    status = Column(String, nullable=False, default="planned")  # planned|in_progress|concluded
    opinion = Column(String, nullable=True)     # unqualified|qualified|adverse|disclaimer
    opinion_note = Column(Text, nullable=True)
    access_token_hash = Column(String, nullable=True)  # read-only assuror access
    # When the current assuror token was minted, and the ABSOLUTE instant it stops working
    # (ISO-8601 UTC), both written by grant_access. Once the engagement is concluded the
    # token's effective expiry is the earlier of this and concluded_at + 60 days
    # (`services.assurance.assuror_access`). NULL beside a hash is read as EXPIRED, never
    # as "no expiry"; the migration that added these bounded every token issued before.
    # `access_granted_at` is NULL for those: when they were minted was never recorded.
    access_granted_at = Column(String, nullable=True)
    access_token_expires_at = Column(String, nullable=True)
    # WHO granted the current token: the authenticated principal (`actor_fields`), written
    # by grant_access beside `access_granted_at`. Issuing a credential to an outside party
    # is the more consequential act, and only its revocation recorded a principal. A
    # re-grant replaces both, as it replaces the time; a revocation keeps them as the
    # record of the grant it ended. NULL beside a grant = granted before this was
    # recorded (834f66d3b500): unknown, never back-filled. No ForeignKey:
    # services/attribution.py.
    access_granted_actor = Column(String, nullable=True)
    access_granted_actor_user_id = Column(Integer, nullable=True)
    # The tenant ENDED the token (`revoke_access`): when, and the authenticated principal
    # that did it (`actor_fields`). Revoking also clears `access_token_hash`, so these are
    # what tell a revoked token from one never granted; `assuror_access` reads them first.
    # `access_granted_at` / `access_token_expires_at` / `access_granted_actor*` are kept as
    # the record of the grant that was revoked. A re-grant clears all three. No ForeignKey:
    # services/attribution.py.
    access_revoked_at = Column(String, nullable=True)
    access_revoked_actor = Column(String, nullable=True)
    access_revoked_actor_user_id = Column(Integer, nullable=True)
    # Readiness checklist frozen at conclusion time, so a concluded opinion is
    # judged against the run as it stood then — not a live-recomputed checklist.
    readiness_snapshot = Column(Text, nullable=True)
    created_at = Column(String)
    concluded_at = Column(String, nullable=True)
    # WHO entered the opinion. The assuror holds only a read-only engagement token, so
    # every opinion on this platform is entered by a TENANT credential — which is exactly
    # why the record must say whose. `assuror_name` is free text the caller types and
    # names nobody verifiably; this is the authenticated principal. NULL = concluded
    # before attribution existed. No ForeignKey: see services/attribution.py.
    concluded_actor = Column(String, nullable=True)
    concluded_actor_user_id = Column(Integer, nullable=True)


class AssuranceFinding(Base):
    """One assurance observation/finding against an engagement, optionally tied
    to a specific emission line item."""
    __tablename__ = "assurance_findings"
    id = Column(Integer, primary_key=True)
    engagement_id = Column(Integer, ForeignKey("assurance_engagements.id"), nullable=False)
    line_item_id = Column(Integer, ForeignKey("emission_line_items.id"), nullable=True)
    severity = Column(String, nullable=False)   # observation | minor | material
    description = Column(Text, nullable=False)
    status = Column(String, nullable=False, default="open")  # open | resolved
    resolution_note = Column(Text, nullable=True)
    created_at = Column(String)
    # WHO raised it. The assuror holds only a read-only token, so a finding — and its
    # SEVERITY, which gates an unqualified opinion — is entered by a TENANT credential.
    # NULL = raised before this was recorded. See services/attribution.py.
    raised_actor = Column(String, nullable=True)
    raised_actor_user_id = Column(Integer, nullable=True)
    # WHO resolved it, and WHEN — a resolution carried neither. The tenant answers the
    # assuror's finding, so this is a judgement the assuror relies on. NULL = resolved
    # before attribution existed (or not resolved). See services/attribution.py.
    resolved_actor = Column(String, nullable=True)
    resolved_actor_user_id = Column(Integer, nullable=True)
    resolved_at = Column(String, nullable=True)          # ISO-8601 UTC


class CbamDefaultValue(Base):
    """Default embedded-emissions values for CBAM goods (tCO2e per tonne).

    Stands in for the Commission-published default values; DEMO data until the
    official tables are loaded. Matched by longest CN-code prefix. Global
    reference data (admin-gated writes), append-only like FX/CPI.
    """
    __tablename__ = "cbam_default_values"
    __table_args__ = (
        CheckConstraint("direct_t_co2e_per_t >= 0", name="ck_cbam_direct_nonneg"),
        CheckConstraint("indirect_t_co2e_per_t >= 0", name="ck_cbam_indirect_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    cn_code_prefix = Column(String, nullable=False)   # e.g. "7208" (flat-rolled iron/steel)
    # The Commission's default tables are published per CN code AND country of origin — the
    # same good from two countries carries different defaults. NULL = a country-agnostic
    # fallback row, used only when no country-specific row matches (and flagged as such).
    origin_country = Column(String, nullable=True)
    good_category = Column(String, nullable=False)    # iron_steel | aluminium | cement | fertilisers | hydrogen | electricity
    direct_t_co2e_per_t = Column(Float, nullable=False)
    indirect_t_co2e_per_t = Column(Float, nullable=False)
    valid_year = Column(Integer, nullable=False)
    recorded_at = Column(String, nullable=True)


class CbamBenchmark(Base):
    """EU ETS production benchmark for a CBAM good (tCO2e per tonne of product).

    This is the basis of the FREE-ALLOCATION ADJUSTMENT: CBAM equalises an importer with an
    EU producer, who receives free allocation of benchmark x production. The certificate
    obligation is therefore embedded emissions MINUS that adjustment, not embedded emissions
    scaled by the CBAM factor — the two coincide only when embedded emissions happen to equal
    the benchmark exactly. Global reference data (admin-gated writes), append-only.
    """
    __tablename__ = "cbam_benchmarks"
    __table_args__ = (
        CheckConstraint("benchmark_t_co2e_per_t >= 0", name="ck_cbam_benchmark_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    cn_code_prefix = Column(String, nullable=False)
    good_category = Column(String, nullable=False)
    benchmark_t_co2e_per_t = Column(Float, nullable=False)
    # Column A (process-related) vs Column B (including precursors) in the Commission tables.
    basis = Column(String, nullable=True)
    valid_year = Column(Integer, nullable=False)
    recorded_at = Column(String, nullable=True)


class CbamGood(Base):
    """One imported goods line feeding a CBAM declaration.

    Embedded emissions use VERIFIED actual installation values when present;
    unverified actuals are never used (CBAM requires accredited verification)
    — the line falls back to default values with the substitution flagged.
    """
    __tablename__ = "cbam_goods"
    __table_args__ = (
        CheckConstraint("quantity_tonnes > 0", name="ck_cbam_qty_pos"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    cn_code = Column(String, nullable=False)
    description = Column(Text)
    quantity_tonnes = Column(Float, nullable=False)
    origin_country = Column(String, nullable=False)
    import_date = Column(String, nullable=False)      # ISO date
    installation = Column(Text, nullable=True)        # producing installation, if known
    actual_direct_t_per_t = Column(Float, nullable=True)
    actual_indirect_t_per_t = Column(Float, nullable=True)
    actual_verified = Column(Boolean, default=False)  # accredited verification done?
    carbon_price_paid_eur_per_t = Column(Float, nullable=True)  # price paid in origin country


class ReportingPeriod(Base):
    """A named reporting window for an organisation (e.g. FY2025).

    A period can be frozen once its inventory is finalised for disclosure; a
    frozen period should not accept new activities into its calculation runs.
    """
    __tablename__ = "reporting_periods"
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    label = Column(String, nullable=False)  # e.g. "FY2025"
    start_date = Column(String)  # ISO
    end_date = Column(String)    # ISO
    frozen = Column(Boolean, default=False)
    # When it was filed: written by the first freeze and by no later one. It says which of two
    # years over the same dates restates the other (services/restatement.py). NULL on a frozen
    # period says it was frozen before this was recorded.
    frozen_at = Column(String, nullable=True)

class CalculationRun(Base):
    """An immutable snapshot of one calculation for one organisation.

    Every /calculate/run creates a NEW run; prior runs are never mutated or
    deleted, so any historical number is reproducible (Gap 5). The coverage
    counters are frozen at compute time, so a run's reported completeness can
    never silently contradict later re-mapping.
    """
    __tablename__ = "calculation_runs"
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    reporting_period_id = Column(Integer, ForeignKey("reporting_periods.id"), nullable=True)
    created_at = Column(String)  # ISO timestamp (UTC)
    gwp_set = Column(String)     # AR5 / AR6 applied
    # Which pedigree compilation produced this run's uncertainty
    # (services/dq.py PEDIGREE_METHOD). NULL means the run predates the
    # correction of ecoinvent's SDg95 halving, so its intervals are twice as
    # wide in log space as the same data yields now — comparability
    # .pedigree_comparable() blocks subtracting across that change.
    pedigree_method = Column(String, nullable=True)
    # pending | complete | complete_with_exclusions. "complete" means EVERY activity
    # in scope was computed; "complete_with_exclusions" means the run succeeded but
    # some activities landed in an exclusion bucket (unmapped / unit_errors /
    # data_errors / gwp_mismatch), so total_co2e is a PARTIAL figure and the
    # coverage counters below say which lines are missing and why.
    status = Column(String)
    # frozen coverage snapshot
    total_activities = Column(Integer, default=0)
    mapped = Column(Integer, default=0)
    unmapped = Column(Integer, default=0)
    unit_errors = Column(Integer, default=0)
    data_errors = Column(Integer, default=0)
    gwp_mismatch = Column(Integer, default=0)
    total_co2e = Column(Float, default=0.0)          # location-based total (headline)
    # GHG Protocol dual reporting: same total with Scope 2 swapped to market-based.
    total_co2e_market = Column(Float, default=0.0)
    # ISO 14067: biogenic CO2 reported separately, never netted into the totals above.
    total_biogenic_co2e = Column(Float, default=0.0)
    # Emissions-weighted pedigree data-quality score (1 best .. 5 worst).
    data_quality_score = Column(Float, default=0.0)
    notes = Column(Text)  # JSON: per-activity exclusion reasons
    # JSON: declared contractual coverage vs the electricity load it was offered
    # against, frozen at run time by services.calc._InstrumentPool.coverage_statement().
    # Frozen, not re-derived: the instrument table is live and a filed run's verdict
    # must not change because a certificate was added or withdrawn afterwards.
    scope2_coverage_statement = Column(Text, nullable=True)
    # Fingerprint of the org's activity set at compute time (id/factor/quantity/unit).
    # Lets a reader detect that a run is stale even when the activity COUNT is unchanged
    # (e.g. an activity was re-mapped to a different factor).
    activities_fingerprint = Column(String)
    # --- GHGP Scope 3 15-category dimension (frozen onto the run) ---
    # NULL ghgp_standard_version is the LEGACY-RUN sentinel: such a run has no
    # completeness statement and must never be rendered as a clean 15x0.0 table.
    ghgp_standard_version = Column(String, nullable=True)
    # The reporting entity's sector AS AT this run, frozen like every other basis. The
    # sector routes the Scope 3 relevance challenge (services/sectors.py), so reading the
    # organisation's CURRENT sector would let a later profile edit silently change a
    # frozen run's completeness statement. NULL = no sector stated, or a run predating
    # the column; either way no sector challenge ran, and the payload says so.
    organisation_sector = Column(String, nullable=True)
    ghgp_map_version = Column(String, nullable=True)
    # Which factor-boundary ACCEPTANCE VOCABULARY (Table 5.4 token policy) produced this
    # run's per-line minimum-boundary verdicts. Versioned apart from the GHGP standard
    # because the token set is OUR interpretation, not Protocol content. NULL = computed
    # before the policy was versioned; boundary_policy_for_run() reports that as
    # "s3bnd-v1 (inferred)" at render time and never back-fills it into history.
    ghgp_boundary_policy_version = Column(String, nullable=True)
    # Which temporal-basis requirement this run was computed under. NULL = the run
    # PREDATES the requirement, and the gate then only warns (never blocks) — that NULL
    # is the entire anti-cliff mechanism, so it must NEVER be back-filled.
    scope3_temporal_basis_version = Column(String, nullable=True)
    # Which pre-calculation screening policy was in force. NULL = the run PREDATES
    # screening and is never retroactively blocked by it — the same anti-cliff
    # sentinel as the columns around it, and it must NEVER be back-filled.
    screening_version = Column(String, nullable=True)
    # Which Scope 2 residual-mix policy priced this run's uncovered market-based load.
    # NULL = the run PREDATES the requirement and the gate only warns — the anti-cliff
    # mechanism, so it must NEVER be back-filled.
    scope2_residual_mix_version = Column(String, nullable=True)
    # Hash of the declaration set frozen onto this run — detects an exclusion
    # statement being edited AFTER the run that filed it.
    scope3_declaration_fingerprint = Column(String, nullable=True)
    # WHO MADE EACH JUDGEMENT THIS RUN RESTS ON, frozen when it was computed (JSON; see
    # services/attribution.freeze_statement). Measured then and never again, so a
    # re-declaration, an `unset` or a judgement recorded later cannot rewrite what the
    # run's evidence pack says about it, and its content_hash cannot move. NULL = the run
    # predates the freeze; never back-filled — the pack reports it NOT MEASURED.
    attribution_statement = Column(Text, nullable=True)
    # --- Scope 3 Category 15 = PCAF financed emissions, frozen onto the run ---
    # KG. NULL = financed emissions were NOT evaluated for this run; 0.0 = evaluated
    # and genuinely zero. NEVER added to total_co2e (which is activity-derived and is
    # the invariant an assurer walks); the DISCLOSED total in the renderers adds it.
    financed_co2e = Column(Float, nullable=True)
    financed_as_of = Column(String, nullable=True)
    financed_include_scope3 = Column(Boolean, nullable=True)
    # Hash of the position set frozen onto this run — detects the live loan/investment
    # ledger being edited after the run that filed it.
    financed_fingerprint = Column(String, nullable=True)
    # --- Frozen GHG Protocol Ch.3 organisational boundary ---
    # NULL boundary_version is the LEGACY-RUN sentinel (mirrors ghgp_standard_version):
    # such a run has no boundary statement and must NEVER render as a clean
    # "operational_control, 100%" claim it never made.
    boundary_version = Column(String, nullable=True)
    consolidation_approach = Column(String, nullable=True)
    consolidation_reason = Column(Text, nullable=True)
    # activities_fingerprint hashes ACTIVITIES and is structurally blind to an
    # equity_share_pct 40->100 edit or an approach flip — either changes every number
    # while every run still reports FRESH. This closes that.
    consolidation_fingerprint = Column(String, nullable=True)
    # --- Inventory REMOVALS (GHG Protocol Land Sector & Removals) ---
    # KG of the org's OWN gross removals within its boundary (DAC, biochar,
    # afforestation, ...). Reported SEPARATELY — the fourth disjoint pool alongside
    # total_biogenic_co2e and financed_co2e. NEVER in total_co2e; "net" is derived at
    # render time (there is deliberately no net column, so netting is impossible).
    # NULL = not evaluated (legacy/false-zero); 0.0 = evaluated and genuinely zero.
    total_removals_co2e = Column(Float, nullable=True)
    removals_reversed_co2e = Column(Float, nullable=True)   # KG reversals booked this period
    removals_as_of = Column(String, nullable=True)
    removals_fingerprint = Column(String, nullable=True)    # detects the live ledger edited after filing
    removals_lsrg_version = Column(String, nullable=True)   # legacy sentinel (NULL = dimension not evaluated)
    # KG of GROSS emissions EXCLUDED by the boundary: sum of (1 - share) * gross.
    # NEVER in total_co2e (which stays exactly the sum of location line items — the
    # assurer's invariant), and never added to the disclosed total either: unlike
    # financed_co2e this is a DIFFERENT measure, not a missing addend (adding an
    # equity-excluded associate's gross back is the double count Cat 15 exists to
    # avoid). NULL = not evaluated (legacy); 0.0 = evaluated, nothing excluded.
    total_co2e_non_consolidated = Column(Float, nullable=True)


class RemovalRecord(Base):
    """A CO2 REMOVAL within the org's boundary (GHG Protocol Land Sector & Removals).

    The org's OWN sequestration — technological (DAC+storage, BECCS, enhanced
    weathering) or land-based (afforestation, soil carbon, biochar) — NOT a purchased
    offset credit (that is CarbonCredit, a market instrument) and NOT biogenic-CO2
    flux. Reported separately from gross emissions, never netted into total_co2e.

    A REVERSAL (a stored removal later re-emitted — a forest burns) is a first-class
    record: record_kind='reversal', positive quantity, reverses_record_id -> original.
    It reduces the CURRENT period's net removals; a prior filed run is never restated.
    """
    __tablename__ = "removal_records"
    __table_args__ = (
        CheckConstraint("quantity_tco2e > 0", name="ck_removal_qty_pos"),
        CheckConstraint("removal_category IN ('technological','land_based')",
                        name="ck_removal_category"),
        CheckConstraint("record_kind IN ('removal','reversal')", name="ck_removal_record_kind"),
        CheckConstraint("scope IN ('1','3')", name="ck_removal_scope"),
        # One submission is one record (services/credit_identity.py), over the records
        # not voided: a replayed POST is refused, and a voided record can be sent again.
        Index("uq_removal_live_submission", "organisation_id", "submission_hash",
              unique=True, sqlite_where=text("voided_at IS NULL"),
              postgresql_where=text("voided_at IS NULL")),
        # One live record of a period stands for a filed record, or the tonne counts twice.
        # One that names itself stands for none (below).
        Index("uq_removal_live_stands_for", "reporting_period_id", "stands_for_record_id",
              unique=True,
              sqlite_where=text("voided_at IS NULL AND stands_for_record_id <> id"),
              postgresql_where=text("voided_at IS NULL AND stands_for_record_id <> id")),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    # Bare Integer, NO FK (mirrors ActivityRecord.entity_id): a cross-tenant/dangling
    # id must resolve to fail-open at compute time, which an FK would forbid.
    entity_id = Column(Integer, nullable=True, index=True)
    reporting_period_id = Column(Integer, ForeignKey("reporting_periods.id"), nullable=True)
    record_kind = Column(String, nullable=False, default="removal")   # removal | reversal
    reverses_record_id = Column(Integer, ForeignKey("removal_records.id"), nullable=True)
    # The record of a filed year this one is in the year that restates it, as copied or put
    # right (services/removal_years.py). A record that names itself is a removal of its own,
    # though another year's states the same: the reader said so. No part of what the record
    # states: not of its submission identity, of a run's fingerprint or of a pack.
    stands_for_record_id = Column(Integer, ForeignKey("removal_records.id"), nullable=True)
    # True of the copy POST /removals/carry made of that record; NULL of one typed in, which may
    # be as large and another removal.
    carried = Column(Boolean, nullable=True)
    removal_category = Column(String, nullable=False)      # technological | land_based
    method = Column(String, nullable=False)                # dac | beccs | biochar | afforestation | ...
    scope = Column(String, nullable=False)                 # 1 (own ops) | 3 (value chain)
    quantity_tco2e = Column(Float, nullable=False)         # > 0 always; sign is carried by record_kind
    quantification_method = Column(String, nullable=False)  # stock_difference | gain_loss | metered
    storage_medium = Column(String, nullable=True)
    expected_durability_years = Column(Integer, nullable=True)
    monitoring_method = Column(Text, nullable=True)
    monitoring_period_years = Column(Integer, nullable=True)
    reversal_accounting = Column(Text, nullable=True)
    # Removed carbon must not ALSO be sold as a credit (that is a double claim).
    attribute_retained = Column(Boolean, nullable=False, default=True)
    credit_registry = Column(String, nullable=True)
    credit_serial_if_sold = Column(String, nullable=True)  # cross-check vs carbon_credits.serial_number
    uncertainty_pct = Column(Float, nullable=True)
    buffer_pct = Column(Float, nullable=True)
    vintage_year = Column(Integer, nullable=True)
    as_of_date = Column(String, nullable=True)
    created_at = Column(String, nullable=True)
    submission_hash = Column(String, nullable=True)
    # A void (POST /removals/{id}/void): entered by mistake. The row stays, and no run
    # counts it from then on; a run that froze it no longer matches the ledger (R5).
    voided_at = Column(String, nullable=True)
    void_reason = Column(Text, nullable=True)
    voided_actor = Column(String, nullable=True)
    voided_actor_user_id = Column(Integer, nullable=True)


class RunRemovalLine(Base):
    """A removal frozen against an immutable run (the RunFinancedLine analogue).

    NOT an EmissionLineItem: a removal is not an activity, and would pollute
    total_activities / mapped / coverage / fingerprint / DQ. co2e is stored POSITIVE
    (kg), and a CHECK forbids negatives — a removal can never be smuggled into a total
    as a negative reduction; it lives in its own positive-signed pool.
    """
    __tablename__ = "run_removal_lines"
    __table_args__ = (
        UniqueConstraint("run_id", "removal_record_id", name="uq_run_removal_line"),
        CheckConstraint("co2e >= 0", name="ck_rrl_co2e_nonneg"),
        CheckConstraint("record_kind IN ('removal','reversal')", name="ck_rrl_record_kind"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    removal_record_id = Column(Integer, ForeignKey("removal_records.id"), nullable=False)
    removal_category = Column(String, nullable=False)      # frozen copy (never joins the live table)
    scope = Column(String, nullable=False)
    record_kind = Column(String, nullable=False)
    co2e = Column(Float, nullable=False)                   # KG, positive (tCO2e x1000 x entity share)
    details = Column(Text, nullable=False)                 # frozen full lineage


class ReportingEntity(Base):
    """One operation/investee inside a tenant's organisational boundary (GHGP Ch.3).

    NOT a tenant: organisation_id remains the security boundary; an entity is a
    sub-dimension inside one org.

    FLAT by construction — deliberately NO parent_entity_id. Indirect chains (80% of a
    sub holding 50% of a JV) are NOT multiplied: the GHG Protocol specifies no
    multiplication rule, so computing one would be an uncitable platform policy that
    silently changes the number. The preparer asserts the EFFECTIVE economic interest
    and justifies it in equity_share_basis.

    The control facts are INDEPENDENT of accounting_category and of ownership %:
    operational control is an asserted judgement, not a function of equity (IFRS S2
    educational material Ex. 2A vs 2B — the same 20% associate, opposite outcomes).
    accounting_category drives DISCLOSURE only, never the weight.
    """
    __tablename__ = "reporting_entities"
    __table_args__ = (
        # Over the entities not withdrawn: a withdrawn one's name can be declared again.
        # `alembic check` does not compare the WHERE, so
        # tests/test_entity_withdrawal_migration.py does.
        Index("uq_entity_live_org_name", "organisation_id", "name", unique=True,
              sqlite_where=text("withdrawn_at IS NULL"),
              postgresql_where=text("withdrawn_at IS NULL")),
        CheckConstraint("equity_share_pct IS NULL OR "
                        "(equity_share_pct >= 0 AND equity_share_pct <= 100)",
                        name="ck_entity_equity_pct_range"),
        CheckConstraint("accounting_category IN ('subsidiary','joint_venture_incorporated',"
                        "'joint_operation','associate','fixed_asset_investment',"
                        "'franchise','lease_finance','lease_operating')",
                        name="ck_entity_acct_category"),
        # Joint financial control is the one place a control approach falls back to a
        # percentage; it is not compatible with sole financial control.
        # Written as a bare boolean conjunction, NOT `= 1`: SQLite stores BOOLEAN as
        # INTEGER so `boolean = 1` is legal there, but Postgres has no boolean=integer
        # operator and rejects the whole CREATE TABLE. Both engines agree on this form,
        # NULL included — an unasserted control stays unresolved rather than false.
        CheckConstraint("NOT (financial_control AND joint_financial_control)",
                        name="ck_entity_joint_vs_sole_fc"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    name = Column(String, nullable=False)
    entity_ref = Column(String, nullable=True)          # the client's own group/ERP code
    accounting_category = Column(String, nullable=False)
    # Economic interest — an ASSERTED, evidenced input, never read from a share
    # register ("economic substance overrides legal ownership"). NULL = not asserted.
    equity_share_pct = Column(Float, nullable=True)
    equity_share_basis = Column(Text, nullable=True)
    # Control judgements, each independent of ownership %. NULL = NOT ASSERTED.
    financial_control = Column(Boolean, nullable=True)
    joint_financial_control = Column(Boolean, nullable=True)
    operational_control = Column(Boolean, nullable=True)
    control_rationale = Column(Text, nullable=True)
    # Financial-statement group membership — INDEPENDENT of the GHGP approach and of
    # accounting_category. Without it the IFRS S2 29(a)(iv) disaggregation is not
    # derivable: that clause splits on the consolidated ACCOUNTING group.
    in_consolidated_accounting_group = Column(Boolean, nullable=True)
    effective_from = Column(String, nullable=True)      # ISO; NULL = unbounded
    effective_to = Column(String, nullable=True)
    created_at = Column(String, nullable=True)
    # WHO asserted the ownership and control facts above. NULL = declared before
    # attribution existed. See services/attribution.py.
    declared_actor = Column(String, nullable=True)
    declared_actor_user_id = Column(Integer, nullable=True)
    # When those facts were last corrected. NULL = never: they were asserted at created_at.
    declared_at = Column(String, nullable=True)
    # A withdrawal (POST /entities/{id}/withdraw): declared by mistake. The row stays, since
    # runs, corrections and history name it, and it is in no boundary from then on
    # (services/boundary.live_entities). NULL = in the boundary.
    withdrawn_at = Column(String, nullable=True)
    withdrawn_actor = Column(String, nullable=True)
    withdrawn_actor_user_id = Column(Integer, nullable=True)
    withdrawn_reason = Column(Text, nullable=True)


class ReportingEntityCorrection(Base):
    """One correction of one entity, append-only: who made it, when, why, and each changed
    column's value before and after (`changes`, JSON {column: {"before": v, "after": v}}).

    The entity's facts decide what share of its emissions a run counts, and the row holds
    only what it states now. See services/entity_corrections.py.
    """
    __tablename__ = "reporting_entity_corrections"
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    entity_id = Column(Integer, ForeignKey("reporting_entities.id"), nullable=False,
                       index=True)
    changes = Column(Text, nullable=False)
    reason = Column(Text, nullable=False)
    actor = Column(String, nullable=False)
    # No ForeignKey, as on every other `*_actor_user_id`: `actor` is the evidence.
    actor_user_id = Column(Integer, nullable=True)
    at = Column(String, nullable=False)                  # ISO-8601 UTC


class RunEntityBoundary(Base):
    """The IMMUTABLE per-run boundary — the gross -> share -> consolidated walk.

    Complete by construction (the RunScope3Declaration doctrine): one row per entity
    the org holds INCLUDING entities weighted 0.0 (those rows ARE the "other investees
    excluded" list the disclosure clauses ask for), plus always exactly one 'self' row.
    """
    __tablename__ = "run_entity_boundary"
    __table_args__ = (
        # entity_key, not entity_id: SQLite treats NULLs as DISTINCT in a unique index,
        # so a nullable entity_id could not stop two 'self' rows.
        UniqueConstraint("run_id", "entity_key", name="uq_run_entity_boundary"),
        CheckConstraint("share_factor >= 0 AND share_factor <= 1", name="ck_reb_share_range"),
        CheckConstraint("group_class IN ('consolidated_accounting_group','other_investee',"
                        "'unclassified')", name="ck_reb_group_class"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    entity_key = Column(String, nullable=False)        # 'self' | 'e:<id>'
    entity_id = Column(Integer, nullable=True)         # provenance only, never joined back
    entity_name = Column(String, nullable=False)
    entity_ref = Column(String, nullable=True)
    accounting_category = Column(String, nullable=False)   # 'reporting_org' for the self row
    # --- frozen INPUTS (the weight is re-derivable from the run alone) ---
    equity_share_pct = Column(Float, nullable=True)
    equity_share_basis = Column(Text, nullable=True)
    financial_control = Column(Boolean, nullable=True)
    joint_financial_control = Column(Boolean, nullable=True)
    operational_control = Column(Boolean, nullable=True)
    control_rationale = Column(Text, nullable=True)
    in_consolidated_accounting_group = Column(Boolean, nullable=True)
    effective_from = Column(String, nullable=True)
    effective_to = Column(String, nullable=True)
    # --- frozen VERDICT (freeze the verdict, not just the inputs — a later fix to the
    #     share function must be DETECTABLE, never retroactively applied to a filed run) ---
    approach = Column(String, nullable=False)
    share_factor = Column(Float, nullable=False)       # 0.0..1.0, UNROUNDED
    share_basis = Column(String, nullable=False)
    resolved = Column(Boolean, nullable=False)         # False => a disclosure blocker
    group_class = Column(String, nullable=False)
    gross_co2e = Column(Float, nullable=False)         # KG, before the share
    consolidated_co2e = Column(Float, nullable=False)  # KG, after the share
    # IFRS S2 ¶29(a)(iv): the Scope 1 / Scope 2 (location-based) split, per entity,
    # so the disaggregation between the consolidated group and other investees can be
    # reported PER SCOPE (the clause asks for Scope 1 and Scope 2, not all-scope).
    # NULL only on runs frozen before this dimension existed — the summary falls back
    # to the all-scope figure and flags the scope split unavailable (reproduction
    # contract: a legacy run renders exactly what it froze, never a back-filled claim).
    scope1_consolidated_co2e = Column(Float, nullable=True)   # KG, after the share
    scope2_consolidated_co2e = Column(Float, nullable=True)   # KG, after the share, location-based
    line_count = Column(Integer, nullable=False, default=0)
    # Activities and removals counted of it on days it was not inside (boundary_days.off_days),
    # for one inside for only part of the period. NULL for any other, and on a run frozen
    # before it was asked, which is never read as none.
    off_days_count = Column(Integer, nullable=True)
    boundary_version = Column(String, nullable=False)
    frozen_at = Column(String, nullable=False)
    # WHO asserted this entity's ownership and control facts, FROZEN with them — the
    # live entity row can be deleted or re-declared, and a filed boundary must still
    # say who stood behind it. NULL for 'self', for an unknown entity, and for a run
    # frozen before this was recorded.
    declared_actor = Column(String, nullable=True)
    declared_actor_user_id = Column(Integer, nullable=True)
    # When they were asserted. NULL also on a run frozen before entities could be
    # corrected: the entity's created_at is when, since nothing could have changed them.
    declared_at = Column(String, nullable=True)


class Scope3CategoryDeclaration(Base):
    """The LIVE, editable Scope 3 screen: one row per (org, period, category).

    This is the org's assertion about a category. It is copied verbatim onto every
    run (RunScope3Declaration) so a filed statement can never be edited after the
    fact. reporting_period_id is NOT NULL: a completeness assertion is inherently
    period-bound, so an org-wide run can never be disclosure_ready.
    """
    __tablename__ = "scope3_category_declarations"
    __table_args__ = (
        UniqueConstraint("organisation_id", "reporting_period_id", "category",
                         name="uq_s3decl_org_period_cat"),
        CheckConstraint("category >= 1 AND category <= 15", name="ck_s3decl_cat"),
        CheckConstraint(
            "status IN ('included','not_applicable','not_material','not_measured')",
            name="ck_s3decl_status"),
        CheckConstraint("screening_estimate_tco2e IS NULL OR screening_estimate_tco2e >= 0",
                        name="ck_s3decl_est_nonneg"),
        CheckConstraint("materiality_threshold_pct IS NULL OR "
                        "(materiality_threshold_pct >= 0 AND materiality_threshold_pct <= 100)",
                        name="ck_s3decl_thresh"),
        CheckConstraint(
            "(temporal_basis IS NOT NULL AND temporal_basis = 'sold_units_full_lifetime') "
            "OR (basis_units_sold IS NULL "
            "AND basis_lifetime_years IS NULL AND basis_per_unit_annual_co2e_kg IS NULL)",
            name="ck_s3decl_basis_entailment"),
        CheckConstraint(
            "(basis_units_sold IS NULL OR basis_units_sold > 0) AND "
            "(basis_lifetime_years IS NULL OR basis_lifetime_years > 0) AND "
            "(basis_per_unit_annual_co2e_kg IS NULL OR basis_per_unit_annual_co2e_kg > 0)",
            name="ck_s3decl_basis_positive"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    reporting_period_id = Column(Integer, ForeignKey("reporting_periods.id"), nullable=False)
    category = Column(Integer, nullable=False)          # 1..15
    status = Column(String, nullable=False)             # the 4 storable states
    justification = Column(Text, nullable=True)         # required to exclude
    # Required when status == not_material: the screened size of the category, in tCO2e.
    # Compared against materiality_threshold_pct of the TOTAL SCREENED INVENTORY (Scope 1
    # + Scope 2 measured, plus each category's computed figure when included / declared
    # estimate when not_material / 0.0 when not_applicable). See MATERIALITY_DENOMINATOR
    # in app/services/ghgp.py: the field shipped with NO defined denominator, so nothing
    # said whether 1.0 meant 1% of the total inventory, of Scope 3, or of Scope 1 + 2 —
    # and the gate never compared the two numbers at all.
    screening_estimate_tco2e = Column(Float, nullable=True)   # required: not_material
    screening_method = Column(Text, nullable=True)
    materiality_threshold_pct = Column(Float, nullable=True)  # required: not_material
    criteria = Column(Text, nullable=True)              # JSON: all seven relevance criteria
    minimum_boundary_met = Column(Boolean, nullable=True)     # org assertion; cross-checked
    method_description = Column(Text, nullable=True)    # required: included
    calculation_tools = Column(Text, nullable=True)
    primary_data_pct = Column(Float, nullable=True)
    # IFRS S2 ¶B58-B63 (Cat 15 only): the financial institution's gross exposure, so
    # the % of exposure covered by the reported financed emissions can be disclosed.
    gross_exposure_total = Column(Float, nullable=True)
    gross_exposure_currency = Column(String, nullable=True)
    # --- Temporal basis (GHGP Cats 2/11/12): what the reported figure DENOMINATES ---
    # NULL is the UNSTATED state — deliberately no 'not_stated' sentinel, which would make
    # an absence look like an answer. The three entailed numbers are demanded by exactly
    # one token (`sold_units_full_lifetime`), mirrored by ck_s3decl_basis_entailment.
    # basis_lifetime_years is stored, frozen, rendered and DIVIDED — never multiplied into
    # any emissions figure. No declaration field ever enters the inventory arithmetic.
    temporal_basis = Column(String, nullable=True)
    basis_units_sold = Column(Float, nullable=True)
    basis_lifetime_years = Column(Float, nullable=True)
    basis_per_unit_annual_co2e_kg = Column(Float, nullable=True)
    screened_at = Column(String, nullable=False)        # ISO date — drives the 3-year clock
    # SELF-ASSERTED, NOT ATTRIBUTION. Free text the caller types — any credential can
    # write any name here. Kept because it has a purpose a principal cannot serve: the
    # preparer naming the person ACCOUNTABLE for the screen, who need not be the one at
    # the keyboard. It is never counted as evidence of who decided.
    declared_by = Column(String, nullable=True)
    # WHO actually made the declaration: the authenticated principal of the request.
    # NULL = declared before attribution existed, never back-filled — and never filled
    # from `declared_by`, which would launder a typed name into an authenticated one.
    declared_actor = Column(String, nullable=True)
    declared_actor_user_id = Column(Integer, nullable=True)
    standard_version = Column(String, nullable=False, default="ghgp-scope3-2011")
    created_at = Column(String, nullable=True)
    updated_at = Column(String, nullable=True)


class RunScope3Declaration(Base):
    """The IMMUTABLE per-run copy of the Scope 3 screen — the completeness artifact.

    compute_co2e writes EXACTLY 15 rows on every run; a category the org never
    screened is frozen as status='undeclared'. The run's statement is therefore
    complete BY CONSTRUCTION: an assurer opening a run sees fifteen statements,
    not an absence they have to notice.
    """
    __tablename__ = "run_scope3_declarations"
    __table_args__ = (
        UniqueConstraint("run_id", "category", name="uq_run_s3decl"),
        CheckConstraint("category >= 1 AND category <= 15", name="ck_run_s3decl_cat"),
        CheckConstraint(
            "status IN ('included','not_applicable','not_material','not_measured','undeclared')",
            name="ck_run_s3decl_status"),
        CheckConstraint(
            "(temporal_basis IS NOT NULL AND temporal_basis = 'sold_units_full_lifetime') "
            "OR (basis_units_sold IS NULL "
            "AND basis_lifetime_years IS NULL AND basis_per_unit_annual_co2e_kg IS NULL)",
            name="ck_runs3decl_basis_entailment"),
        CheckConstraint(
            "(basis_units_sold IS NULL OR basis_units_sold > 0) AND "
            "(basis_lifetime_years IS NULL OR basis_lifetime_years > 0) AND "
            "(basis_per_unit_annual_co2e_kg IS NULL OR basis_per_unit_annual_co2e_kg > 0)",
            name="ck_runs3decl_basis_positive"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    category = Column(Integer, nullable=False)
    status = Column(String, nullable=False)            # + the 5th state: 'undeclared'
    declaration_id = Column(Integer, nullable=True)    # provenance only; never read back
    justification = Column(Text, nullable=True)
    screening_estimate_tco2e = Column(Float, nullable=True)
    screening_method = Column(Text, nullable=True)
    materiality_threshold_pct = Column(Float, nullable=True)
    criteria = Column(Text, nullable=True)
    minimum_boundary_met = Column(Boolean, nullable=True)
    method_description = Column(Text, nullable=True)
    calculation_tools = Column(Text, nullable=True)
    primary_data_pct = Column(Float, nullable=True)
    gross_exposure_total = Column(Float, nullable=True)
    gross_exposure_currency = Column(String, nullable=True)
    screened_at = Column(String, nullable=True)
    # --- Temporal basis, FROZEN copy (see Scope3CategoryDeclaration for the doctrine) ---
    temporal_basis = Column(String, nullable=True)
    basis_units_sold = Column(Float, nullable=True)
    basis_lifetime_years = Column(Float, nullable=True)
    basis_per_unit_annual_co2e_kg = Column(Float, nullable=True)
    ghgp_standard_version = Column(String, nullable=False)
    frozen_at = Column(String, nullable=False)
    # WHO made the screen, FROZEN with it. The live declaration is upserted in place, so
    # a re-declaration replaces its decider; without this a person re-saving an
    # org-key exclusion would rewrite who stood behind a filed run's statement.
    # `declared_by` (free text) is deliberately not frozen here: it was never
    # attribution. NULL for 'undeclared' and for runs frozen before this was recorded.
    declared_actor = Column(String, nullable=True)
    declared_actor_user_id = Column(Integer, nullable=True)


class RunFinancedLine(Base):
    """PCAF financed emissions frozen against an immutable run = GHGP Scope 3 Cat 15.

    NOT an EmissionLineItem: that table requires a non-null activity_id and is keyed
    (run_id, activity_id, method); financed positions are not activities, and
    synthesising one per position would pollute total_activities / mapped /
    coverage_pct / the fingerprint / the resolver / the pedigree DQ score. This is a
    parallel frozen line so a filed run reproduces its Cat 15 even after the live
    loan/investment ledger changes.
    """
    __tablename__ = "run_financed_lines"
    __table_args__ = (
        UniqueConstraint("run_id", "position_id", name="uq_run_financed_line"),
        CheckConstraint("ghgp_category = 15", name="ck_rfl_cat15"),
        CheckConstraint("co2e >= 0", name="ck_rfl_co2e_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    position_id = Column(Integer, ForeignKey("financed_positions.id"), nullable=False)
    ghgp_category = Column(Integer, nullable=False, default=15)
    co2e = Column(Float, nullable=False)      # KG (PCAF tCO2e x 1000)
    details = Column(Text, nullable=False)    # frozen position_financed() lineage


class EmissionLineItem(Base):
    """One computed emission line, tied to an immutable run (replaces Result).

    Carries the lineage an assurer needs: which run, which activity, scope,
    method (location vs market-based for Scope 2), and a JSON detail blob tracing
    factor id/version, unit conversion and quantity.
    """
    __tablename__ = "emission_line_items"
    __table_args__ = (
        # One line per (run, activity, method) — guards against accumulation and is
        # required once Scope 2 adds a second "market" method per activity (Phase 2c).
        UniqueConstraint("run_id", "activity_id", "method", name="uq_lineitem_run_activity_method"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    activity_id = Column(Integer, ForeignKey("activities.id"), nullable=False)
    scope = Column(String)
    method = Column(String, default="location")  # location | market (Scope 2 dual reporting)
    co2e = Column(Float)
    details = Column(Text)  # JSON string of calculation context


# --- Nature (TNFD / SBTN): a separate data model from carbon -----------------
# Nature disclosure is spatial and qualitative, not a single CO2e figure. Sites
# have a location and sensitivity flags (Locate); each carries impacts on and
# dependencies upon nature (Evaluate); the report screens priority interfaces
# (Assess) and reports TNFD core metrics (Prepare). SBTN targets are tracked by
# realm. Deliberately NOT folded into the carbon inventory or its runs.

class NatureSite(Base):
    """A physical location assessed for nature-related issues (TNFD 'Locate').

    Sensitivity is the union of three flags: inside a protected area, inside a
    Key Biodiversity Area (KBA), or in a water-stressed basin (high/extreme).
    """
    __tablename__ = "nature_sites"
    __table_args__ = (
        CheckConstraint("area_hectares >= 0", name="ck_nature_area_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    name = Column(String, nullable=False)
    country = Column(String, nullable=True)
    biome = Column(String, nullable=True)         # descriptive: tropical_forest, freshwater, marine, ...
    latitude = Column(Float, nullable=True)
    longitude = Column(Float, nullable=True)
    area_hectares = Column(Float, nullable=False, default=0.0)
    in_protected_area = Column(Boolean, nullable=False, default=False)
    in_kba = Column(Boolean, nullable=False, default=False)
    # unknown | none | low | medium | high | extreme (WRI Aqueduct-style bands)
    water_stress = Column(String, nullable=False, default="unknown")
    created_at = Column(String)


class NatureImpactDependency(Base):
    """One impact on, or dependency upon, nature at a site (TNFD 'Evaluate').

    kind='impact'    -> driver is an IPBES direct driver of nature change.
    kind='dependency'-> driver is an ecosystem service the site relies on.
    materiality is the qualitative screen; metric_value/unit are optional
    quantitative evidence (e.g. m3 of water withdrawn).
    """
    __tablename__ = "nature_impacts_dependencies"
    id = Column(Integer, primary_key=True)
    site_id = Column(Integer, ForeignKey("nature_sites.id"), nullable=False)
    kind = Column(String, nullable=False)          # impact | dependency
    driver = Column(String, nullable=False)        # driver (impact) or ecosystem service (dependency)
    description = Column(Text, nullable=True)
    materiality = Column(String, nullable=False, default="low")   # low | medium | high
    metric_value = Column(Float, nullable=True)
    metric_unit = Column(String, nullable=True)

    site = relationship("NatureSite")


class NatureTarget(Base):
    """A science-based target for nature (SBTN), tracked by realm.

    Direction is not assumed: a freshwater/land target is usually a reduction,
    a restoration target an increase, so the delta is reported signed.
    """
    __tablename__ = "nature_targets"
    __table_args__ = (
        CheckConstraint("target_year >= 2000 AND target_year <= 2100",
                        name="ck_nature_target_year"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    realm = Column(String, nullable=False)         # freshwater | land | ocean | biodiversity
    name = Column(String, nullable=False)
    baseline_value = Column(Float, nullable=False, default=0.0)
    baseline_unit = Column(String, nullable=False)
    baseline_year = Column(Integer, nullable=True)
    target_value = Column(Float, nullable=False, default=0.0)
    target_year = Column(Integer, nullable=False)
    validated = Column(Boolean, nullable=False, default=False)   # SBTN-validated target
    created_at = Column(String)


# --- Hourly Scope 2 (GHG Protocol Scope 2 revision: temporal matching) -------
# A PARALLEL method beside annual location- and market-based accounting, never a
# replacement: no existing figure moves. The revision under consultation would
# require energy attribute certificates to be matched to consumption HOURLY and
# within physically deliverable boundaries, so the three tables below carry the
# hour dimension the annual model has no place for.

class GranularCertificate(Base):
    """An hourly-timestamped energy attribute certificate (EnergyTag-shaped).

    Retirement is the anti-double-counting mechanism and it is structural, not a
    check: a certificate carries the ONE period it was retired against, and the
    matcher will not consider a certificate retired against a different period, but for a
    frozen one that the period asked for restates (services.restatement).
    (issuer, certificate_ref) is globally unique so the same certificate cannot be
    loaded twice under two ids and matched twice: stored stripped and composed (NFC), and
    the issuer compared without case (services.hourly_certificate_register).

    `kg_co2e_per_kwh` is usually 0 for renewables but is stored rather than
    assumed — a carbon-free-energy claim covering nuclear or biomass is not
    automatically zero-carbon, and hard-coding zero would quietly convert an
    attribute claim into an emissions claim.
    """
    __tablename__ = "granular_certificates"
    __table_args__ = (
        UniqueConstraint("issuer", "certificate_ref", name="uq_gc_issuer_ref"),
        # And with the issuer in any letter case: migration 9b3e5d7c1a2f.
        Index("uq_gc_issuer_lower_ref", text("lower(issuer)"), "certificate_ref",
              unique=True),
        CheckConstraint("kwh > 0", name="ck_gc_kwh_pos"),
        CheckConstraint("kg_co2e_per_kwh >= 0", name="ck_gc_intensity_nonneg"),
        CheckConstraint("production_end > production_start", name="ck_gc_window"),
        # SQLite gives a new row the highest id plus one, so a certificate registered after
        # the highest was withdrawn took the id its withdrawal record names. AUTOINCREMENT
        # never gives an id twice (migration e2b7c4a19f58); PostgreSQL's sequence never does.
        {"sqlite_autoincrement": True},
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    issuer = Column(String, nullable=False)
    certificate_ref = Column(String, nullable=False)
    # ISO-8601 UTC instants bounding the production window. End is EXCLUSIVE, so an
    # hourly certificate is [13:00, 14:00) and two consecutive hours cannot overlap.
    production_start = Column(String, nullable=False)
    production_end = Column(String, nullable=False)
    kwh = Column(Float, nullable=False)
    technology = Column(String, nullable=True)        # solar | wind | hydro | nuclear | ...
    grid_region = Column(String, nullable=False)      # bidding zone / market the device sits in
    production_device_id = Column(String, nullable=True)
    kg_co2e_per_kwh = Column(Float, nullable=False, default=0.0)
    retired_at = Column(String, nullable=True)
    retired_for_period_id = Column(Integer, ForeignKey("reporting_periods.id"), nullable=True)
    created_at = Column(String)


class GranularCertificateWithdrawal(Base):
    """A certificate withdrawn from the register: what it was, and who withdrew it, when
    and why (POST /hourly/certificates/{id}/withdraw).

    The certificate's row is deleted, so no report reads it and its identity is free for
    a correct registration; this record stays. `certificate_id` is the deleted row's id,
    with no ForeignKey for that reason. A route withdraws only a certificate unretired or
    retired for nothing (counting in no period). Migration 9b3e5d7c1a2f withdrew the
    later copies of certificates registered twice under two spellings, `actor` 'engine',
    a retired copy with its `retired_for_period_id` (no ForeignKey either: it is the
    record of a claim, read as it was).
    """
    __tablename__ = "granular_certificate_withdrawals"
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    certificate_id = Column(Integer, nullable=False)
    issuer = Column(String, nullable=False)
    certificate_ref = Column(String, nullable=False)
    production_start = Column(String, nullable=False)
    production_end = Column(String, nullable=False)
    kwh = Column(Float, nullable=False)
    technology = Column(String, nullable=True)
    grid_region = Column(String, nullable=False)
    production_device_id = Column(String, nullable=True)
    kg_co2e_per_kwh = Column(Float, nullable=True)
    registered_at = Column(String, nullable=True)        # the certificate's created_at
    retired_for_period_id = Column(Integer, nullable=True)
    retired_at = Column(String, nullable=True)
    reason = Column(Text, nullable=False)
    actor = Column(String, nullable=False)
    # No ForeignKey, as on every other `*_actor_user_id`: `actor` is the evidence.
    actor_user_id = Column(Integer, nullable=True)
    withdrawn_at = Column(String, nullable=False)        # ISO-8601 UTC


class HourlyLoad(Base):
    """Metered electricity consumption for one hour, one entity, one grid region.

    A MISSING hour is missing — never a zero. Coverage is per meter: every meter with a
    row in the period is expected in every hour of it. The matcher reports coverage per
    meter, labels a partial period's CFE score as covering only the load data that
    exists rather than presenting it as a whole-period figure, and withholds the
    period's emissions total, because an unmetered hour silently scored as fully
    matched (load 0, matched 0) would inflate every score toward 100%, and an unmetered
    hour's consumption is unknown, not zero. A meter that drew nothing in an hour is
    recorded with an explicit 0 kWh row: a zero is a statement, a missing row is not.
    """
    __tablename__ = "hourly_loads"
    __table_args__ = (
        UniqueConstraint("organisation_id", "entity_id", "metering_point", "hour_start",
                         name="uq_hourly_load_point_hour"),
        Index("uq_hourly_load_point_hour_no_entity", "organisation_id", "metering_point",
              "hour_start", unique=True, sqlite_where=text("entity_id IS NULL"),
              postgresql_where=text("entity_id IS NULL")),
        CheckConstraint("kwh >= 0", name="ck_hourly_load_nonneg"),
        # The hourly report names a row it withholds by id, to be deleted by it: on SQLite
        # that id is never given to another row (migration b6e9d4c1f728).
        {"sqlite_autoincrement": True},
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    entity_id = Column(Integer, ForeignKey("reporting_entities.id"), nullable=True)
    metering_point = Column(String, nullable=False, default="default")
    hour_start = Column(String, nullable=False)       # ISO-8601 UTC, start of the hour
    kwh = Column(Float, nullable=False)
    grid_region = Column(String, nullable=False)
    source_file = Column(String, nullable=True)
    # How the figure arrived: 'csv' | 'green_button_espi'. NULL = written before
    # provenance was recorded, which is a different answer from either.
    source_format = Column(String, nullable=True)
    # Which source supplied the figure: for Green Button, JSON [host, path, atom id] of
    # the UsagePoint, normalised (green_button.source_identity). The importer decides
    # per usage point whether it may replace what a metering point holds; NULL = the
    # source has no identity (CSV), which is never treated as the same source.
    source_ref = Column(String, nullable=True)
    # kWh of this hour the SOURCE flagged as estimated (Green Button ReadingQuality 8/9).
    # NULL = the source cannot flag estimation (CSV), so nothing is known either way;
    # 0.0 = the source could flag it and flagged none. Never read one as the other.
    estimated_kwh = Column(Float, nullable=True)
    created_at = Column(String)


class HourlyMeter(Base):
    """A metering point the organisation HAS, whether or not it sent load.

    Hourly coverage used to learn of a meter only from its load rows, so a meter with no
    row in a period was invisible and the period read complete without it. With any row
    here, every registered meter active during part of a period is expected in every hour
    of it (services/hourly_meter_register.py). Keyed as coverage counts meters: the
    metering point as stored on its load rows, and the entity.

    `active_from` / `active_to` are INCLUSIVE days (YYYY-MM-DD), like a reporting period's
    dates. NULL `active_from` = no start recorded: expected in every period up to
    `active_to`. Retiring sets `active_to`; a row is never deleted, because a past period
    is still judged against the meters it had.

    A registration can be corrected (its point, entity, label or days) and WITHDRAWN: a
    meter that was never the organisation's, or was registered in error. A withdrawn
    meter (`withdrawn_at` set) is in no period's register, and its row stays, with its
    history in `hourly_meter_revisions`. Withdrawal is terminal.

    One LIVE registration per (organisation, entity, metering point), refused by the
    database itself: both unique indexes cover only rows not withdrawn, so a point
    withdrawn in error can be registered again. A unique index sees two NULLs as
    distinct, so the first cannot refuse a second registration with NO entity; the
    second, on (organisation, metering point) where entity_id IS NULL, does. The
    service's check before a write only names the registration in its 409; two requests
    can both pass it, and every writer turns the database's refusal into an answer.
    """
    __tablename__ = "hourly_meters"
    __table_args__ = (
        Index("uq_hourly_meter_live_point", "organisation_id", "entity_id",
              "metering_point", unique=True,
              sqlite_where=text("withdrawn_at IS NULL"),
              postgresql_where=text("withdrawn_at IS NULL")),
        Index("uq_hourly_meter_live_point_no_entity", "organisation_id",
              "metering_point", unique=True,
              sqlite_where=text("entity_id IS NULL AND withdrawn_at IS NULL"),
              postgresql_where=text("entity_id IS NULL AND withdrawn_at IS NULL")),
        CheckConstraint("active_from IS NULL OR active_to IS NULL "
                        "OR active_to >= active_from", name="ck_hourly_meter_window"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    entity_id = Column(Integer, ForeignKey("reporting_entities.id"), nullable=True)
    metering_point = Column(String, nullable=False)
    label = Column(String, nullable=True)
    active_from = Column(String, nullable=True)
    active_to = Column(String, nullable=True)
    created_at = Column(String)
    retired_at = Column(String, nullable=True)
    # When, and why, the registration was withdrawn; NULL = in the register.
    withdrawn_at = Column(String, nullable=True)
    withdrawal_reason = Column(Text, nullable=True)


class HourlyMeterRevision(Base):
    """One change to one meter registration, append-only: who made it, when, why, and
    each changed field's value before and after.

    The register decides whether an hourly total is published, and the report is
    computed live, so a correction changes past periods' reports. Without this table
    only a registration's current state was kept: who registered a meter, and every
    earlier value of a corrected field, was lost.

    `action` is registered | retired | corrected | withdrawn. `changes` is JSON
    {field: {"before": v, "after": v}}. `actor` / `actor_user_id` come from
    `attribution.actor_fields`, as every attributed write's do. A meter registered
    before this table existed has no `registered` row: its history is incomplete, and
    GET /hourly/meters/{id}/history says so. Nothing is back-filled.
    """
    __tablename__ = "hourly_meter_revisions"
    __table_args__ = (
        CheckConstraint("action IN ('registered','retired','corrected','withdrawn')",
                        name="ck_hourly_meter_revision_action"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    hourly_meter_id = Column(Integer, ForeignKey("hourly_meters.id"), nullable=False,
                             index=True)
    action = Column(String, nullable=False)
    changes = Column(Text, nullable=False)
    reason = Column(Text, nullable=True)
    actor = Column(String, nullable=False)
    # No ForeignKey, as on every other `*_actor_user_id`: `actor` is the evidence and
    # stays readable after the user row is gone; the id is a reporting convenience.
    actor_user_id = Column(Integer, nullable=True)
    at = Column(String, nullable=False)                  # ISO-8601 UTC


class HourlyGridIntensity(Base):
    """Average and residual grid intensity for one region-hour.

    Both are stored because they answer different questions and must never be
    substituted for one another: the average prices a location-based hour, the
    RESIDUAL prices unmatched market-based load once other purchasers' attributes
    are stripped out. Residual is always >= average; the annual engine already
    encodes that rule and it holds hour by hour too.
    """
    __tablename__ = "hourly_grid_intensities"
    __table_args__ = (
        UniqueConstraint("grid_region", "hour_start", "source", "version",
                         name="uq_hourly_intensity_region_hour_source"),
        CheckConstraint("kg_co2e_per_kwh_average >= 0", name="ck_hgi_avg_nonneg"),
    )
    id = Column(Integer, primary_key=True)
    grid_region = Column(String, nullable=False)
    hour_start = Column(String, nullable=False)       # ISO-8601 UTC
    kg_co2e_per_kwh_average = Column(Float, nullable=False)
    kg_co2e_per_kwh_residual = Column(Float, nullable=True)
    source = Column(String, nullable=False)
    version = Column(String, nullable=False, default="1")
    created_at = Column(String)


class DeliverabilityLink(Base):
    """A declared physical-deliverability relationship between two grid regions.

    The proposed Scope 2 revision confines certificates to load they could actually
    reach. Same-region is always deliverable and needs no row; this table records
    the DECLARED exceptions (an interconnector, a combined bidding zone), so every
    cross-region match rests on a stated policy rather than on the matcher's
    goodwill. Direction matters: a link is from the certificate's region TO the
    load's region.
    """
    __tablename__ = "deliverability_links"
    __table_args__ = (
        UniqueConstraint("organisation_id", "from_region", "to_region",
                         name="uq_deliverability_pair"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    from_region = Column(String, nullable=False)      # where the certificate was produced
    to_region = Column(String, nullable=False)        # where the load sits
    basis = Column(String, nullable=False)            # interconnector | single_bidding_zone | ...
    rationale = Column(Text, nullable=True)
    created_at = Column(String)


# --- PACT Pathfinder (WBCSD) product carbon footprint exchange ---------------

class ProductFootprint(Base):
    """A PACT v3 ProductFootprint held by this organisation.

    `direction` separates the two roles a platform plays on the network:
    `received` is a supplier's PCF we consumed and may use as primary data;
    `published` is one of ours, offered to customers. They share a table because
    they share a schema and a lifecycle, and mixing them up is prevented by the
    column rather than by convention.

    `document` is the RECEIVED BYTES, stored verbatim. The denormalised columns
    beside it exist for querying and are derived from it — never the other way
    round. An assuror asking what the supplier actually sent gets the document,
    not our reconstruction of it, and a later spec revision cannot retroactively
    change what we were given.

    v3 versioning is IMMUTABLE: a corrected PCF arrives as a new `pf_id` listing
    the old one in `preceding_pf_ids`, and the old row is marked Deprecated. There
    is no in-place update and deliberately no `version` column — that was v2.
    """
    __tablename__ = "product_footprints"
    __table_args__ = (
        UniqueConstraint("organisation_id", "pf_id", name="uq_pf_org_pfid"),
        # And in any letter case (RFC 4122), as the import looks: migration 475c1d8c7c00.
        Index("uq_pf_org_lower_pfid", "organisation_id", text("lower(pf_id)"), unique=True),
        CheckConstraint("direction IN ('received','published')", name="ck_pf_direction"),
        CheckConstraint("status IN ('Active','Deprecated')", name="ck_pf_status"),
        CheckConstraint("declared_unit_amount > 0", name="ck_pf_declared_amount_pos"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    direction = Column(String, nullable=False)          # received | published
    pf_id = Column(String, nullable=False)              # the PACT UUID
    spec_version = Column(String, nullable=False)
    status = Column(String, nullable=False, default="Active")
    created = Column(String, nullable=True)             # the sender's timestamp
    preceding_pf_ids = Column(Text, nullable=True)      # JSON array of UUIDs

    company_name = Column(String, nullable=True)
    company_ids = Column(Text, nullable=True)           # JSON array of URNs
    product_name = Column(String, nullable=True)
    product_description = Column(Text, nullable=True)
    product_ids = Column(Text, nullable=True)           # JSON array of URNs

    declared_unit = Column(String, nullable=True)
    declared_unit_amount = Column(Float, nullable=True)
    # Emissions per ONE declared unit, pre-divided at import. The spec quotes the
    # footprint against declaredUnitAmount, not against one unit, and using the
    # undivided figure would overstate by that factor.
    kg_co2e_per_unit_excl_biogenic = Column(Float, nullable=True)
    kg_co2e_per_unit_incl_biogenic = Column(Float, nullable=True)

    reference_period_start = Column(String, nullable=True)
    reference_period_end = Column(String, nullable=True)
    validity_period_start = Column(String, nullable=True)
    validity_period_end = Column(String, nullable=True)
    primary_data_share = Column(Float, nullable=True)
    geography_level = Column(String, nullable=True)     # global | region | country | subdivision
    geography_value = Column(String, nullable=True)
    dqi_technological = Column(Float, nullable=True)
    dqi_geographical = Column(Float, nullable=True)
    dqi_temporal = Column(Float, nullable=True)

    document = Column(Text, nullable=False)             # verbatim, as received
    source_url = Column(String, nullable=True)
    validation_warnings = Column(Text, nullable=True)   # JSON array, frozen at import
    received_at = Column(String, nullable=True)
    created_at = Column(String)


# --- Pre-calculation screening: the assurance exception register -------------
# Built as the MISSTATEMENT LEDGER that ISAE 3410 (50-56) and ISSA 5000 (153-161)
# require a practitioner to assemble by hand, not as an "anomaly detector". Each
# finding carries a stated expectation, the threshold in force, the observation,
# a quantified effect, and an auditable disposition — because PCAOB SAPA 11 is
# explicit that a sign-off alone is not evidence of a control.

class ActivityFinding(Base):
    """One screening exception against an organisation's activity data.

    Identity is `finding_key` — a hash of the check and the activities it
    concerns, never of the detection time or a row id — so re-screening UPDATES a
    finding rather than duplicating it, and a disposition made last month still
    attaches to the same defect today.

    Findings are never deleted. A defect that disappears is marked `superseded`
    and retained: ISAE 3410 para 69 forbids discarding engagement documentation,
    and a register that silently drops cleared items cannot answer "what did you
    know on the day you signed".
    """
    __tablename__ = "activity_findings"
    __table_args__ = (
        UniqueConstraint("organisation_id", "finding_key", name="uq_finding_org_key"),
        CheckConstraint("severity IN ('blocking','high','medium','informational')",
                        name="ck_finding_severity"),
        CheckConstraint("status IN ('open','corrected','accepted','superseded')",
                        name="ck_finding_status"),
        # The vocabulary is closed at the DB, not only at the endpoint — the
        # evidence pack names "no constraints on the severity/status vocabularies"
        # as a gap in the older AssuranceFinding table, and this does not repeat it.
        CheckConstraint(
            "disposition_reason_code IS NULL OR disposition_reason_code IN ("
            "'genuine_operational_change','corrected_at_source','restated_prior_period',"
            "'unit_error_fixed','boundary_change','benchmark_not_applicable',"
            "'accepted_immaterial')",
            name="ck_finding_reason_code"),
        # A disposed finding must carry its reason and its note. A status change
        # with no recorded investigation is exactly the worthless sign-off.
        CheckConstraint(
            "status IN ('open','superseded') OR "
            "(disposition_reason_code IS NOT NULL AND disposition_note IS NOT NULL)",
            name="ck_finding_disposition_complete"),
        # A finding goes with its erased activity, and is accepted by id: on SQLite that id
        # is never given to another finding (migration b6e9d4c1f728).
        {"sqlite_autoincrement": True},
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    activity_id = Column(Integer, ForeignKey("activities.id"), nullable=True)
    related_activity_ids = Column(Text, nullable=True)   # JSON array — duplicates/pairs
    finding_key = Column(String, nullable=False)
    check_code = Column(String, nullable=False)
    severity = Column(String, nullable=False)
    status = Column(String, nullable=False, default="open")
    # The three attributes that make a finding audit evidence rather than a score.
    expectation = Column(Text, nullable=False)
    threshold = Column(Text, nullable=False)
    observed = Column(Text, nullable=False)
    # kgCO2e at risk. NULL is NOT zero: it means the effect could not be
    # determined, which is tracked separately and never folded into the total.
    estimated_effect_kg = Column(Float, nullable=True)
    effect_quantifiable = Column(Boolean, nullable=False, default=True)
    disposition_reason_code = Column(String, nullable=True)
    disposition_note = Column(Text, nullable=True)
    dispositioned_at = Column(String, nullable=True)
    # WHO made the disposition — accepting a misstatement uncorrected is the judgement
    # ISSA 5000 para 161 has the file record. Part of the disposition: cleared with it
    # when a superseded finding re-opens. NULL = disposed before attribution existed.
    # See services/attribution.py.
    disposition_actor = Column(String, nullable=True)
    disposition_actor_user_id = Column(Integer, nullable=True)
    # JSON list of the dispositions a re-opening cleared, oldest first, each with when and
    # why (services/screening_rules.reopen). "[]" on every finding created since scr-v2;
    # NULL on one created before, whose earlier clearings were discarded unrecorded.
    disposition_history = Column(Text, nullable=True)
    screening_version = Column(String, nullable=False)
    detected_at = Column(String, nullable=True)
    created_at = Column(String)


class ScreeningPass(Base):
    """One run of POST /activities/screen: when, at what materiality, over which data.

    The register used to remember only its findings, so a clean screen left no trace and
    "screened, clean" read the same as "never screened"; and the materiality the
    preparer screened at was used for that one response, then replaced by the default
    everywhere else. A pass records both. `activities_fingerprint` hashes, in id order,
    every activity column the screen reads (services/screening_pass.SCREENED_COLUMNS),
    so a run computed after any of them changed, or after a row was added or deleted,
    can say its data was not the data screened.
    """
    __tablename__ = "screening_passes"
    __table_args__ = (
        CheckConstraint("materiality_pct > 0 AND materiality_pct <= 100",
                        name="ck_screening_pass_materiality"),
        CheckConstraint("trivial_floor_pct >= 0", name="ck_screening_pass_trivial"),
        CheckConstraint("activities_screened >= 0", name="ck_screening_pass_count"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    screened_at = Column(String, nullable=False)
    screening_version = Column(String, nullable=False)
    materiality_pct = Column(Float, nullable=False)
    trivial_floor_pct = Column(Float, nullable=False)
    activities_screened = Column(Integer, nullable=False)
    max_activity_id = Column(Integer, nullable=True)     # NULL: no activities at all
    activities_fingerprint = Column(String, nullable=False)


class RunScreeningStatement(Base):
    """The screening state frozen onto one immutable run.

    Advisory by construction: the run is always produced. The engine's contract is
    that every activity lands in a visible bucket and nothing is silently dropped,
    so a gate that refused to produce a run would be the first mechanism here to
    leave NO evidence artifact at all. The blockers are reported at disclosure
    time instead, where a reader sees the figure and the reason to doubt it
    together.
    """
    __tablename__ = "run_screening_statements"
    __table_args__ = (
        UniqueConstraint("run_id", name="uq_run_screening_statement"),
        CheckConstraint("findings_total >= 0", name="ck_rss_total_nonneg"),
        CheckConstraint("materiality_pct > 0 AND materiality_pct <= 100",
                        name="ck_rss_materiality_pct"),
    )
    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("calculation_runs.id"), nullable=False)
    screening_version = Column(String, nullable=False)
    screened_at = Column(String, nullable=True)     # when the register was last run
    findings_total = Column(Integer, nullable=False, default=0)
    findings_open = Column(Integer, nullable=False, default=0)
    findings_corrected = Column(Integer, nullable=False, default=0)
    findings_accepted = Column(Integer, nullable=False, default=0)
    open_blocking = Column(Integer, nullable=False, default=0)
    accumulated_uncorrected_effect_kg = Column(Float, nullable=False, default=0.0)
    uncorrected_unquantifiable = Column(Integer, nullable=False, default=0)
    materiality_kg = Column(Float, nullable=False, default=0.0)
    materiality_pct = Column(Float, nullable=False, default=5.0)
    exceeds_materiality = Column(Boolean, nullable=False, default=False)
    frozen_at = Column(String, nullable=False)
    # Written from scr-v2 on, NULL on every statement frozen before. The pass the ledger
    # was judged against (a plain id: the statement copies what it needs from the pass
    # and never depends on the live row), its trivial floor, and the activity count and
    # fingerprint the pass screened beside those of the data when this run was computed.
    # screening_pass_id is NULL on a scr-v2 statement when no pass was recorded at all, and
    # the count and fingerprint at freeze when the data changed while the run was computed,
    # so which data it read cannot be told (services/screening_pass.run_data).
    screening_pass_id = Column(Integer, nullable=True)
    trivial_floor_pct = Column(Float, nullable=True)
    activities_screened = Column(Integer, nullable=True)
    screened_fingerprint = Column(String, nullable=True)
    activities_at_freeze = Column(Integer, nullable=True)
    fingerprint_at_freeze = Column(String, nullable=True)


# --- PACT host side: OAuth2 client credentials and issued tokens -------------

class PactClient(Base):
    """A partner permitted to read this organisation's published footprints.

    Separate from the X-API-Key tenant credential on purpose: the PACT network
    identifies a DATA RECIPIENT, and a partner must be able to be revoked without
    touching the owner's own access.
    """
    __tablename__ = "pact_clients"
    __table_args__ = (
        UniqueConstraint("client_id", name="uq_pact_client_id"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    client_id = Column(String, nullable=False)
    client_secret_hash = Column(String, nullable=False)
    partner_name = Column(String, nullable=True)
    revoked = Column(Boolean, nullable=False, default=False)
    created_at = Column(String)


class PactToken(Base):
    """A bearer token issued to a PACT client.

    Stored by hash and given an explicit expiry, so a leaked token has a bounded
    life and revocation is a delete rather than a hope.
    """
    __tablename__ = "pact_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_pact_token_hash"),
    )
    id = Column(Integer, primary_key=True)
    client_id = Column(String, nullable=False)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    token_hash = Column(String, nullable=False)
    expires_at = Column(String, nullable=False)     # ISO-8601 UTC
    created_at = Column(String)


# --- PACT outbound: where a partner receives events, and what was sent ------------

class PactRecipientEndpoint(Base):
    """Where, and as whom, this organisation delivers events TO one PACT partner.

    The mirror image of `PactClient`. There, the PARTNER authenticates to US with a secret
    we issued, so we keep only its hash. Here, WE authenticate to the partner's own host
    with a secret IT issued — and to present a secret you must be able to read it back, so
    a hash will not do. `client_secret_ciphertext` is encrypted under a key taken from the
    environment (`services/secret_box.py`), never from this database, and its column name
    is in `lifecycle.NEVER_SERIALISE` so no read path can serialise it by forgetting. The
    whole table is also excluded from the tenant export.

    Both URLs are CONFIGURED here by a tenant admin and never taken from an inbound event:
    the `source` of a RequestCreatedEvent names the requester, but an address typed by
    whoever holds a PACT token is an SSRF primitive, not a callback.
    """
    __tablename__ = "pact_recipient_endpoints"
    __table_args__ = (
        # One delivery address per partner credential: the callback for a request is
        # addressed to the client that made it, so there must be no choosing between two.
        UniqueConstraint("pact_client_id", name="uq_pact_recipient_client"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    pact_client_id = Column(Integer, ForeignKey("pact_clients.id"), nullable=False)
    events_url = Column(String, nullable=False)      # the partner's {base}/3/events
    token_url = Column(String, nullable=False)       # the partner's {auth-base}/auth/token
    recipient_client_id = Column(String, nullable=False)   # the id THEY issued to us
    client_secret_ciphertext = Column(Text, nullable=False)
    created_at = Column(String, nullable=True)
    updated_at = Column(String, nullable=True)
    # Which configuration this is: 1 when created, and bumped by every PUT in SQL
    # (config_version + 1), so two PUTs never share one, however close together. NOT
    # `updated_at`, which is whole seconds: the worker caches a token per configuration,
    # and revives an `undeliverable` row when the configuration its attempt used is no
    # longer the current one (`PactOutboundEvent.endpoint_version`).
    config_version = Column(Integer, nullable=False, default=1,
                            server_default=text("1"))


class PactOutboundEvent(Base):
    """The transactional OUTBOX: one row per event per recipient, written in the SAME
    transaction as the decision that causes it.

    That is the whole guarantee. A RequestCreatedEvent is answered 200 only once the row
    holding its callback has committed, so an accepted request cannot lose its answer to a
    crash between "decided" and "sent" — and nothing is ever sent from inside the request,
    so a slow or hostile partner cannot hold an API worker open.

    `payload` is the CloudEvent exactly as it will be POSTed, frozen at decision time, and
    `event_id` is its CloudEvents `id`. Every redelivery sends the same bytes with the same
    id, which is what lets the receiver discard a duplicate: delivery here is AT LEAST once
    (a worker that dies after sending but before recording sends again), and the stable id
    is what makes that safe.

    `status`: pending (due at `next_attempt_at`) | delivered | failed (the partner refused
    the event itself, or its credentials were revoked) | dead (retries exhausted, or
    abandoned 72 hours after acceptance) | undeliverable (blocked on configuration: no
    endpoint, no usable key, an undecryptable secret, a refused destination, credentials
    the recipient rejects, a token endpoint that refuses the token request, a redirect —
    never followed, a token endpoint that issues no usable bearer token). The last three
    are the dead-letter queue. None is ever deleted by the worker.
    """
    __tablename__ = "pact_outbound_events"
    __table_args__ = (
        UniqueConstraint("event_id", "pact_client_id",
                         name="uq_pact_outbound_event_recipient"),
        # EXACTLY ONE answer per request: a requester that resends the same
        # RequestCreatedEvent (same id) must not be answered twice. NULL for an event that
        # answers nothing, which a unique constraint does not compare.
        UniqueConstraint("pact_client_id", "request_event_id",
                         name="uq_pact_outbound_request_answer"),
        CheckConstraint(
            "status IN ('pending','delivered','failed','dead','undeliverable')",
            name="ck_pact_outbound_status"),
        CheckConstraint("attempt_count >= 0", name="ck_pact_outbound_attempts_nonneg"),
        Index("ix_pact_outbound_due", "status", "next_attempt_at"),
        # Each partner is told of each current footprint ONCE: the import and the read
        # each look again after their commits (services/pact_holdings.py), and both may
        # see the same notice due. NULL for a request's answer, which this does not compare.
        Index("uq_pact_outbound_published", "pact_client_id", "published_pf_id",
              unique=True),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False,
                             index=True)
    pact_client_id = Column(Integer, ForeignKey("pact_clients.id"), nullable=False)
    event_id = Column(String, nullable=False)          # CloudEvents `id`, stable
    event_type = Column(String, nullable=False)
    request_event_id = Column(String, nullable=True)   # echoed byte-for-byte
    # A PublishedEvent's one footprint (its data.pfIds); NULL for a request's answer.
    published_pf_id = Column(String, nullable=True)
    payload = Column(Text, nullable=False)             # the exact bytes POSTed
    status = Column(String, nullable=False, default="pending")
    # Attempts in the CURRENT retry cycle; a requeue resets it. The full history, across
    # requeues, is `pact_delivery_attempts`.
    attempt_count = Column(Integer, nullable=False, default=0)
    next_attempt_at = Column(String, nullable=True)    # fixed-width ISO-8601 UTC
    last_attempt_at = Column(String, nullable=True)
    last_status_code = Column(Integer, nullable=True)
    last_error_class = Column(String, nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(String, nullable=False)
    delivered_at = Column(String, nullable=True)
    closed_at = Column(String, nullable=True)          # when it entered a dead-letter state
    # PACT v3 section 5.8: a data owner SHOULD abandon an event 72 hours after it was
    # triggered. Acceptance + 72 h, re-armed to now + 72 h by a requeue or a resend. NULL
    # only on rows written before the column existed, for which the worker falls back to
    # created_at + 72 h — never to "no limit".
    abandon_after = Column(String, nullable=True)
    # The recipient endpoint's `config_version` that the last recorded attempt read, or 0
    # when it found none configured. An `undeliverable` row is revived only once the
    # endpoint's version differs (pact_holdings._queue). NULL until an attempt records
    # one, as on every row from before the column: those are judged by the endpoint's
    # `updated_at` against `closed_at`, as they always were.
    endpoint_version = Column(Integer, nullable=True)


class PactDeliveryAttempt(Base):
    """Every delivery attempt, append-only: when, how far it got, and how it ended.

    A dead letter that cannot say WHY it died is a dropped event with extra steps, so each
    attempt records the stage reached (preflight checks, the token request, the event
    POST), the HTTP status if there was one, and a one-word error class. `detail` is
    composed by this platform only: no response body from the partner, no header, and no
    credential is ever written here.
    """
    __tablename__ = "pact_delivery_attempts"
    __table_args__ = (
        CheckConstraint("stage IN ('preflight','token','event')",
                        name="ck_pact_attempt_stage"),
        CheckConstraint(
            "outcome IN ('delivered','retry','permanent','configuration')",
            name="ck_pact_attempt_outcome"),
    )
    id = Column(Integer, primary_key=True)
    outbound_event_id = Column(Integer, ForeignKey("pact_outbound_events.id"),
                               nullable=False, index=True)
    attempt_no = Column(Integer, nullable=False)       # 1-based, across requeues
    attempted_at = Column(String, nullable=False)
    stage = Column(String, nullable=False)
    outcome = Column(String, nullable=False)
    status_code = Column(Integer, nullable=True)
    error_class = Column(String, nullable=True)
    detail = Column(Text, nullable=True)


class PactFootprintHolding(Base):
    """Which PACT partner has been HANDED which of this tenant's published footprints.

    The record that PACT v3 section 5.8.4 presupposes: a PublishedEvent goes "to relevant
    data recipients", and section 6.2.2 sends one to a recipient "after a data owner has
    sent a PCF to" it. Before this, `GET /3/footprints` served every footprint to every
    client and logged nothing, so no one could say who had to be told when a footprint
    was superseded. One row per (partner credential, pfId), written on EVERY path that
    hands a footprint over — the list, the by-id read, and the RequestFulfilledEvent
    queued for an async request. A read of footprints already held writes nothing; the
    rest are inserted ignoring a conflict on the unique constraint, so a concurrent read
    can never make a second row. A read records and COMMITS before it is returned, then
    looks for supersession (services/pact_holdings.py).

    `first_served_via`: list | get | request. A `request` row is written when the answer
    is QUEUED, in the same transaction, not when it is delivered: a footprint superseded
    while its answer is still in the outbox must still be queued a PublishedEvent for
    that partner, and an extra notification is harmless where a missing one is not.

    Access-control state (who holds what), so it is in `lifecycle.ADMIN_ONLY_TABLES`.
    """
    __tablename__ = "pact_footprint_holdings"
    __table_args__ = (
        UniqueConstraint("pact_client_id", "pf_id", name="uq_pact_holding_client_pf"),
        CheckConstraint("first_served_via IN ('list','get','request')",
                        name="ck_pact_holding_via"),
        Index("ix_pact_holding_org_pf", "organisation_id", "pf_id"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    pact_client_id = Column(Integer, ForeignKey("pact_clients.id"), nullable=False)
    pf_id = Column(String, nullable=False)              # the PACT UUID served
    first_served_at = Column(String, nullable=False)    # fixed-width ISO-8601 UTC
    first_served_via = Column(String, nullable=False)


# --- Versioned classification crosswalks -------------------------------------

class Crosswalk(Base):
    """A versioned concordance table between two classification schemes.

    Version-pinned because a frozen report must freeze its crosswalks exactly as
    it freezes FX rates: NACE Rev.2.1 became mandatory for EU statistics in 2025,
    ISIC Rev.5 and CPC 3.0 exist with thin correspondence coverage, and UNSPSC
    governance moved from GS1 US to UNDP on 1 January 2025. A concordance revision
    would otherwise silently move a filed figure.

    `uncitable` marks a hop for which no authoritative table exists — a direct
    UNSPSC-to-industry mapping is the case: UNSPSC classifies the PRODUCT bought
    while NAICS/NACE/ISIC classify the ESTABLISHMENT that produced it, and every
    table on offer is commercial or machine-generated.

    MIXED TENANCY, like `emission_factors`. `organisation_id IS NULL` is a platform
    concordance (admin-registered reference data, shared). A non-NULL row is ONE
    tenant's own chart of accounts mapped to another scheme: a preparer judgement,
    visible to that organisation only, and only ever FROM CHART_OF_ACCOUNTS (the CHECK
    below). `actor`/`actor_user_id` name who registered a tenant table
    (`attribution.actor_fields`); a platform row carries NULL, as the platform
    operator's credential names no tenant principal.

    One version per (organisation, from, to), as two partial unique indexes: one
    constraint over a nullable `organisation_id` would let any number of platform rows
    share a version, because unique indexes treat NULLs as distinct on SQLite and
    PostgreSQL alike.
    """
    __tablename__ = "crosswalks"
    __table_args__ = (
        Index("uq_crosswalk_platform_version", "from_scheme", "to_scheme",
              "table_version", unique=True,
              sqlite_where=text("organisation_id IS NULL"),
              postgresql_where=text("organisation_id IS NULL")),
        Index("uq_crosswalk_org_version", "organisation_id", "from_scheme", "to_scheme",
              "table_version", unique=True,
              sqlite_where=text("organisation_id IS NOT NULL"),
              postgresql_where=text("organisation_id IS NOT NULL")),
        CheckConstraint("organisation_id IS NULL OR from_scheme = 'CHART_OF_ACCOUNTS'",
                        name="ck_crosswalk_tenant_from_coa"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=True)
    from_scheme = Column(String, nullable=False)
    to_scheme = Column(String, nullable=False)
    source = Column(String, nullable=False)          # publisher
    table_version = Column(String, nullable=False)
    licence = Column(String, nullable=True)
    url = Column(String, nullable=True)
    uncitable = Column(Boolean, nullable=False, default=False)
    created_at = Column(String)
    actor = Column(String, nullable=True)
    actor_user_id = Column(Integer, nullable=True)
    # A tenant table withdrawn from resolution (crosswalk_tenant.retire_own): when, by
    # whom and why. NULL = live. Retired, never deleted, because frozen lines name it.
    retired_at = Column(String, nullable=True)
    retired_actor = Column(String, nullable=True)
    retired_actor_user_id = Column(Integer, nullable=True)
    retirement_reason = Column(Text, nullable=True)


class CrosswalkMapping(Base):
    """One row of a concordance.

    `partial` records the asterisk or free-text qualifier the source table carried:
    93.7% of ISIC Rev.4 to NAICS 2017 rows are flagged partial and 56.3% carry a
    note. Such a row is NOT resolvable by lookup alone, and recording it as a clean
    correspondence is how crosswalk error becomes invisible.

    Add-only. A row of a tenant's own table records who added it and when (`actor`,
    `actor_user_id`, `created_at`); a mapping is changed by registering a new table
    version, never by editing a row a frozen run may rest on. NULL `actor` on a platform
    row: the operator's credential names no tenant principal. NULL `created_at`: added
    before this column existed, never back-filled.
    """
    __tablename__ = "crosswalk_mappings"
    __table_args__ = (
        UniqueConstraint("crosswalk_id", "from_code", "to_code",
                         name="uq_crosswalk_mapping"),
    )
    id = Column(Integer, primary_key=True)
    crosswalk_id = Column(Integer, ForeignKey("crosswalks.id"), nullable=False)
    from_code = Column(String, nullable=False, index=True)
    to_code = Column(String, nullable=False)
    partial = Column(Boolean, nullable=False, default=False)
    note = Column(Text, nullable=True)
    actor = Column(String, nullable=True)
    actor_user_id = Column(Integer, nullable=True)
    created_at = Column(String, nullable=True)


# --- Mapping audit trail -----------------------------------------------------

class MappingAuditEvent(Base):
    """An append-only record of every change to an activity's factor binding.

    Closes two of the six gaps the evidence pack has to declare — the override log
    with before/after values, and the decision timestamp — and, since `users` and
    `api_tokens` exist, carries reviewer identity for the BINDING decisions it records.
    The pack's reviewer-identity gap is wider than this table: it is measured across
    every judgement record the platform holds (services/attribution.py), of which a
    binding decision is one kind.

    REVIEWER IDENTITY IS CLOSED GOING FORWARD ONLY, and the distinction is the whole
    point of `actor` being nullable. This table predates authentication having any
    concept of a person: until then "there is no actor to record, and inventing one
    would be worse than the gap" (this docstring, previously). Rows written then carry
    `actor IS NULL`, and NULL means RECORDED BEFORE IDENTITY EXISTED. It is not the same
    as `'org_key'`, which means a credential belonging to the tenant itself rather than
    to a named person, and neither is the same as a named user. Back-filling any of them
    would be the misleading answer the gap was kept honest to avoid, so `summary()`
    reports attribution as a COUNT of events that carry an actor against those that do
    not, rather than flipping one flag for the whole journal.

    Append-only by construction: no update path exists and there is no status
    column to flip. Resolution in the older AssuranceFinding table is an in-place
    mutation with no journal, which cannot answer "what was the binding on the day
    the opinion was issued" — the question audit evidence exists to answer.
    """
    __tablename__ = "mapping_audit_events"
    __table_args__ = (
        CheckConstraint(
            "action IN ('auto_mapped','suggested','approved','overridden',"
            "'unmapped','pact_bound')",
            name="ck_mapping_audit_action"),
    )
    id = Column(Integer, primary_key=True)
    organisation_id = Column(Integer, ForeignKey("organisations.id"), nullable=False)
    activity_id = Column(Integer, ForeignKey("activities.id"), nullable=False,
                         index=True)
    action = Column(String, nullable=False)
    from_factor_id = Column(Integer, nullable=True)      # provenance only, never joined
    to_factor_id = Column(Integer, nullable=True)
    from_status = Column(String, nullable=True)
    to_status = Column(String, nullable=True)
    basis = Column(String, nullable=True)                # mapping_basis at the time
    confidence = Column(Float, nullable=True)
    note = Column(Text, nullable=True)
    at = Column(String, nullable=False)                  # ISO-8601 UTC
    # WHO decided. `Principal.actor` writes this: "user:<email>" for a named person,
    # "token:<id>" for a credential with no user behind it (an assuror, a CI job),
    # "org_key" for the tenant's own shared key, "engine" for a machine binding.
    # NULL is reserved for rows written before identity existed — see the class
    # docstring. A free-text column rather than an FK alone because the string must stay
    # readable after the user row is gone, which is the point of an append-only journal.
    actor = Column(String, nullable=True)
    # The joinable half, when the actor was a named user of this tenant. Nullable for
    # every other actor kind, and deliberately NOT enforced to agree with `actor`: the
    # string is the evidence and survives, the id is a convenience for reporting.
    actor_user_id = Column(Integer, ForeignKey("users.id"), nullable=True)
