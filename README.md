# lca-calculator

An audit-grade calculation and disclosure engine for organisational and product
carbon accounting. FastAPI + SQLAlchemy, SQLite for dev and Postgres for
production, with a small React SPA over the top.

The design bias throughout is **defensibility over convenience**: every figure is
reproducible from an immutable run, every methodological choice is frozen onto
that run rather than read live, and a number that cannot be derived honestly is
refused with a reason instead of estimated.

## What is actually here

| | |
|---|---|
| Framework registry | 42 entries — 24 `built`, 16 `partial`, 2 `reference` |
| API | 189 endpoints over 56 ORM models |
| Engine | 55,000+ lines of Python across 140+ modules |
| Tests | 5,500+, including property-based (Hypothesis) and calculation oracles |

`GET /frameworks` is the authoritative inventory and each entry states its own
`platform_support` level. `partial` means partial — the guidance says what is not
produced.

### Calculation

- **Per-gas storage with GWP applied at calculation time.** Sources disagree on
  GWP vintage (DEFRA is AR5, USEEIO v1.4 is AR6); pre-aggregated CO₂e is never
  blended across them. Per-gas masses are stored and the GWP set applied at
  compute time, so AR5/AR6 is a switch rather than a re-import. This holds for
  factors from the published sources, not only hand-built rows: the DESNZ adapter
  ingests the per-gas lines DESNZ publishes, recovering each gas mass by dividing
  its published CO₂e line by the GWP DESNZ states it used, and refuses to store a
  breakdown unless recomposing it reproduces the published total to within the
  file's own precision. Where a source publishes **only** an aggregate, the
  vintage stays baked in and a run under a different set reports that line as
  excluded with a reason rather than dropping it.
- **All seven Kyoto gas families are representable** — CO₂, CH₄, N₂O, HFCs, PFCs,
  SF₆ and NF₃. CO₂/CH₄/N₂O have mass columns; every other gas is a row in
  `factor_gas_masses`, so adding a gas is data rather than a migration, and a gas
  that was never measured stays distinguishable from one measured as zero.
  Refrigerant **blends** (R-410A, R-404A, …) are stored by designation and their
  GWP composed from the component values at calculation time, so a fugitive
  refrigerant line moves between AR5 and AR6 like any other. GWP values are the
  GHG Protocol's *IPCC Global Warming Potential Values* v2.0 (Aug 2024) table.
- **Deterministic factor resolution** with immutable, versioned factors —
  published rows are never mutated; a correction is a new row with a
  `supersedes_id` link, so a historical run stays reproducible.
- **Unit normalisation** via Pint, with conversion failures surfaced per line.
- **Temporal proration** — a consumption window straddling a period boundary
  contributes only its overlapping share.
- **Organisational boundary** — equity share / financial control / operational
  control, with the entity population and every weight frozen onto the run
  (including entities weighted 0.0, which are the "excluded investees" list a
  disclosure asks for).
- **Dual Scope 2** — location and market basis on every run, with residual-mix
  pricing for uncovered load, plus **hourly temporal matching** as a parallel
  method (`GET /reports/hourly_scope2`) for the proposed GHG Protocol revision:
  granular certificates, a CFE score, and deliverability gating. Surplus in one
  hour never offsets a deficit in another, with one stated exception: a
  certificate whose production window spans several hours is spread over them at
  an even rate, and `certificates.apportioned` gives how much of the match rests
  on that, with the CFE score and total without it. Within an hour, certificates
  are spent highest intensity first, so registration order never moves a score or
  total; between certificates of equal intensity, which one a match is attributed
  to follows the lowest certificate id.
  A certificate retired where it counts in no period's report (a period it was
  not produced in, or one with no dates) is named with the reason and the
  remedy in `certificates.retired_for_no_period`.
  A missing hour is unknown consumption,
  not zero, and coverage is counted per meter: every meter with load in the
  period is expected in every hour of it, and the period's hourly emissions total
  is withheld until each has load data in every hour and every hour is priced.
  A meter that was off, or commissioned or decommissioned mid-period, is
  completed with explicit 0 kWh rows (a zero is a statement, a gap is unknown).
  The CFE score is labelled as covering only the load data that exists. A meter
  with no rows in the period is seen only through the meter register
  (`POST /hourly/meters`): every registered meter active in the period is
  expected too, and with no register every statement of completeness says
  `meter_set: "not_verified"`. A registration is corrected with
  `POST /hourly/meters/{id}/correct` (a mistyped point, the wrong entity, wrong
  active days; `active_to: null` un-retires) and one made in error is withdrawn
  with `POST /hourly/meters/{id}/withdraw` (in no period's register, its row
  kept, its point free to register again); both need a reason. Every change,
  registration and retirement included, is an append-only revision naming who
  made it and each field before and after (`GET /hourly/meters/{id}/history`;
  a meter registered before revisions were kept says its history is
  incomplete). The report reads the register as it stands now, so a correction
  changes past periods too, and `hour_coverage.meter_register` says when the
  register last changed. A report with no load to score still names every
  registered meter it expected; one in which no registered meter was active says
  `meter_set: "no_registered_meter_in_period"`, never verified over zero meters;
  a period with no hours (not found, no usable dates) says `meter_set: null`,
  which cannot be judged. A Green Button import
  reports where each metering point it stored stands in the register
  (registered, registered for other dates, or not registered; a withdrawn
  meter is not registered), names an unregistered one exactly as stored, and
  with `register_meters=true` (and `active_from`) registers it in the same
  transaction as the load, as a `registered` revision naming who imported it.
- **PACT Pathfinder v3, both sides** — import and validate a supplier's product
  carbon footprint and materialise it as a `supplier_specific` factor (which on
  a real portfolio moved the uncertainty band from ±195.6% to ±10.3%), and serve
  the network: `GET /3/footprints`, OAuth2 client credentials, CloudEvents.
- **SBTi Corporate Net-Zero Standard V2.0** — the ≥5% significance test on
  categories 1–14 with the WTW-uplift denominator, company categorisation,
  C14.2/3 exclusion validation and C12 Scope 2 conformance. With a `base_run_id`
  it reports the C8.3 recalculation triggers: a category crossing the 5% line, and
  a ≥5% change in any scope of a base year whose data was corrected, measured
  against a recomputation of the base period.
- **Versioned classification crosswalks** whose uncertainty is *measured* —
  σ = ln(GSD) of the candidate set's own factors, so a one-to-one hop is exactly
  zero. A direct UNSPSC→NAICS hop is flagged uncitable, because UNSPSC classifies
  the product and NAICS the establishment. A tenant maps its own chart of accounts
  to UNSPSC, CPC or NAICS (`POST /crosswalks/own`): the table answers that
  organisation's lookups only, and every frozen line names the table each hop used
  and, for the organisation's own table, who added each row that answered it, up to
  100 rows per hop: any beyond count as no actor recorded, and the line and the
  evidence pack say so. A version registered by mistake is retired
  (`POST /crosswalks/own/{id}/retire`, with a reason): unpinned hops take the
  newest live version, and no frozen run moves.
- **Spend-based** normalisation with inflation and price-basis adjustment.

### Data quality and uncertainty

- **ecoinvent pedigree matrix** — five representativeness indicators per line,
  mapped to a lognormal geometric standard deviation. Conservative by default:
  an indicator that cannot be scored takes the worst value, never a flattering
  middle one.
- **Monte Carlo propagation** to an inventory-level interval, with a
  variance-share ranking of what drives the width —
  `GET /runs/{run_id}/uncertainty`. Correlation is explicit: lines sharing an
  emission factor share its error, and the narrowest (`independent`) and widest
  (`perfect`) bounds are always reported alongside the `by_factor` default so
  the reader can see how much the answer rests on that assumption. That default
  is pedigree only: when a run's lines declare a classification chain with a
  quantified variance, the interval to disclose is
  `GET /runs/{run_id}/uncertainty?include_crosswalk=true`, which adds it.
- **Pre-calculation screening** as an assurance misstatement ledger, not an
  anomaly detector — `POST /activities/screen`. Each finding carries a stated
  expectation, the threshold in force, a quantified effect and an auditable
  disposition, and the accumulated *uncorrected* effect is tracked against
  materiality (ISAE 3410 ¶¶50–56, ISSA 5000 ¶¶153–161). Deterministic checks
  only: a z-score is provably blind at twelve monthly points.

### Reporting and assurance

Framework renderers under `app/reports/` — ESRS E1, ISSB S2, GRI, CDP, SECR,
California SB 253, SBTi, PCAF, SFDR PAI, EU Taxonomy, CBAM, EU/UK ETS, ESOS,
TCFD, EcoVadis, EPD, PEF, RICS whole-life carbon, ISO 14064-2, CSDDD, TNFD/SBTN.

Every renderer honours a **reproduction contract**: it reads only what the run
froze, never the live activity or factor tables. Re-rendering a filed run years
later returns the same statement even after activities are re-mapped or factors
corrected.

Assurance engagements are first-class (`ISAE 3410` / `ISO 14064-3` /
`ISSA 5000`) with findings, lineage and access grants — not a PDF export.
The external assuror's read-only token expires: 180 days after the grant by
default (`valid_days`, 1–365), and never later than 60 days after the
engagement is concluded, the period ISSA 5000 (A180) allows for assembling the
final engagement file. The engagement view shows the tenant when it stops.
The assuror reads who acted as a role (`tenant admin`, `tenant member`, a
token, the organisation key), never a person's email; the tenant's own
credentials read the recorded actor.

## Quickstart

```bash
python3 -m venv .venv && source .venv/bin/activate
```

```bash
pip install -r requirements.txt && python scripts/init_db.py
```

```bash
uvicorn app.main:app --reload
```

Interactive docs at `http://127.0.0.1:8000/docs`. Register an organisation via
`POST /organisations` — the API key is returned once and every other endpoint
requires it as `X-API-Key`.

A worked path: `POST /activities/upload_csv` with
`sample_data/sample_activities.csv`, review suggestions at `GET /mappings/review`,
then `POST /calculate/run`.

### Frontend

```bash
cd frontend && npm install && npm run dev
```

### Tests

```bash
pip install -r requirements-dev.txt && pytest -q
```

The property suite has a deeper profile for engine changes:

```bash
HYPOTHESIS_PROFILE=deep pytest tests/test_calculation_properties.py
```

### Production

`DATABASE_URL` switches SQLite for Postgres with no code change; Alembic reads
the same value. A `Dockerfile` and `railway.json` are included.

SQLite serialises writers, and a PACT read (`GET /3/footprints`, `GET
/3/footprints/{id}`) that hands a partner any footprint it does not already hold
must record that hand-over before it answers. While another write transaction is
open — an import, a calculation run, the delivery worker — such a read waits for
SQLite's busy timeout (about 5 s) and then fails closed with a PACT `InternalError`
500, serving nothing. Only a read of footprints the partner already holds, with no
update notice due to it, avoids the write. Run a PACT host that serves partners
alongside writes on Postgres.

## Data sources

`app/ef_catalog/registry.py` is the researched landscape of emission-factor
databases, and it encodes two rules the code enforces:

1. **Licence compliance gates what ships.** ecoinvent, Sphera and full Agribalyse
   LCI are not redistributable (results only); EXIOBASE's free tier is
   non-commercial. The `redistributable` flag decides what may live inside the
   product.
2. **Never blend pre-aggregated CO₂e across GWP vintages.** Re-derive from
   per-gas splits at a common GWP set.

The bundled DEFRA CSV is **demo data for structure**, not a licensed factor set.
Load real factors with `scripts/load_factors.py`.

The audit-grade free stack the registry recommends: DEFRA/DESNZ + US EPA GHG
Factors Hub for activity data, USEEIO + Open CEDA for spend, AIB Residual Mix +
eGRID for market-based Scope 2.

## Known gaps

Stated plainly because a reader deciding whether to use this deserves them:

- **Ingestion is CSV only.** No ERP, utility, expense or travel connectors.
- **No supplier portal**, and PACT conformance is untested. The API is served but
  has not been run against the official conformance tool, which needs a hosted
  endpoint and a registered test account. Outbound delivery covers the request
  flow and update notices: the answer to a RequestCreatedEvent is queued with the
  decision, and a partner that was handed a footprint (by list, by id or in an
  answer) that is superseded — or already was when handed over — has a PublishedEvent
  queued naming the chain's current footprint as it stands when queued: one notice per
  partner per footprint, and a later supersession queues a notice of its own rather
  than rewriting one already queued. A superseded footprint is served as `Deprecated`.
  Both are delivered, with retry and a dead-letter queue, by a cron worker
  (`scripts/deliver_pact_events.py`) to the endpoint a tenant admin configured for that
  partner; a partner with none configured is not sent anything — its notices are filed
  `undeliverable` in the outbox. A notice abandoned after its retries is revived the
  next time that partner is handed a footprint it concerns, an undeliverable one (no
  endpoint, rejected credentials, a token endpoint that refuses the token request or
  issues no usable bearer token, a redirect — never followed) only once that partner's
  endpoint has been re-saved since the attempt that failed, and one the partner's events
  endpoint refused (a 4xx) is
  never re-sent by a read: it waits in the dead-letter queue for an admin's requeue. A
  brand-new footprint is announced to no one; a
  chain that supersedes itself in a cycle has no current footprint, so its holders are
  told nothing (its footprints are served `Deprecated`); and footprints served before
  the hand-over record existed have no recorded holders.
- **Nothing on the reduction side** — no abatement levers, no MACC, no scenario
  modelling.
- **No AI-assisted mapping.** The resolver is rule-based plus fuzzy matching.
- **Period-over-period screening covers declared series only.** `series_key` is
  preparer-supplied and never written by the engine; a row without one is not
  screened for year-on-year change, and the unenrolled share is reported by name.
- **Reviewer identity is recorded going forward, not for history.** Mapping
  approvals and overrides, misstatement dispositions, Scope 3 screens, the
  consolidation approach, entity control assertions, assurance findings, their
  resolutions and the opinion, an activity's declared scope, GHGP category,
  entity, consumption window, classification chain and screening series
  (including a window carried in an uploaded CSV), and each row of an
  organisation's own chart-of-accounts crosswalk record the authenticated
  principal that made them. Each run freezes who made the judgements it rests
  on — an activity's declarations onto its own lines, and who added each
  crosswalk row a line's hop resolved through onto that hop, up to 100 rows per
  hop (any beyond count as no actor recorded, and the line and the pack say so) —
  and its evidence pack reports that, not today's records; a screening series is
  no part of a run, so it is reported only as the records stand now. Platform concordance
  tables are reference data, not a tenant's judgement, and are never counted.
  Records made before this, including bindings approved before the journal
  existed and every activity declaration made before this change, carry no
  actor and are not back-filled: a run resting on one keeps the gap open and
  names the declaration, until it is re-declared and the run recomputed. A run
  computed before crosswalk rows were counted cannot say who added the rows
  its lines rested on: its pack reports them not measured for that run, never
  as a person's, until it is recomputed. The shared organisation key, tokens
  issued to no individual and the engine are recorded but never counted as a
  person, and a person's judgement is disclosed when the shared key minted
  their token.
- **Hourly Scope 2 has no automatic data feed.** Interval load can be uploaded
  as CSV or as a utility's Green Button "Download My Data" file
  (`POST /hourly/loads/green_button`, NAESB ESPI XML), but nothing fetches it:
  Green Button "Connect My Data" needs an OAuth registration with each utility.
  The import can register the metering points it stores (`register_meters=true`),
  but only those: a meter that sent no file is registered with
  `POST /hourly/meters`, and with no `active_from` a registered meter is expected
  in every earlier period too.
- **Bill extraction has no OCR.** The validation layer — triage, arithmetic
  reconciliation, MPAN check, read quality, supersession — is built; character
  recognition sits behind a pluggable protocol and the library is the operator's
  choice (pdfplumber is MIT; PyMuPDF is AGPL; OCRmyPDF needs AGPL Ghostscript).
- **Crosswalk variance is opt-in.** Versioned tables, a tenant's own
  chart-of-accounts table, a declared chain per activity frozen onto each line, and
  its measured variance in the Monte Carlo band are built — but the variance enters
  the uncertainty endpoint's band only when `include_crosswalk=true` is requested
  (the evidence pack gives both bands and says which includes it), and the
  summary's closed-form `approx_ci95` band never includes it. A tenant registers
  tables FROM its chart of accounts only; every other concordance is platform-admin
  reference data. Each row of a tenant's own table is counted among the judgements
  the evidence pack attributes; a platform table's rows are not.

## Conventions

- Never mutate a published emission factor; supersede it.
- A missing input yields `cannot_determine`, never a silent zero — and `NULL`
  must stay distinguishable from `[]`.
- Anything shown as a derivation must reproduce the figure it explains, or the
  working is refused rather than shown.
- Mark partial coverage `partial`, and say what is not covered.
