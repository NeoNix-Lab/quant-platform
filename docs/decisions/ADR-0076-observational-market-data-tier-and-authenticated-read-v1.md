# ADR-0076 - Observational market-data tier and authenticated read v1

**Status:** ACCEPTED (design gate #543, PR #545 (moved from PR #544); accepted by the maintainer 2026-12-13, recorded in issue #543)
**Date:** 2026-12-13

Creates a new, explicitly non-canonical tier. It amends no accepted ADR. It leaves the frozen `trade-v1` record, the
ordering key, `TradeKeyV1`, every `BTCUSDT` dataset identity, the `l2-book-event-v1` contract (ADR-0070), the J02 v1
wire (ADR-0050, ADR-0066 section 1) and the ADR-0063 security shape as they are.

## Context

The maintainer trades with Quantower indicators that read public market data the platform does not acquire: BTC
realized volatility from 1-minute candles, perpetual open interest, a depth delta from passive order-book bands,
observed liquidations, and option-chain views (open interest by strike, mark IV, max pain, skew). The same families are
recorded by a research system on the maintainer's PC. Both collect only while the PC, and for the indicators
Quantower, is running. For most of these families **no public history exists afterwards**: an interval not observed is
lost. The maintainer wants the server to collect them continuously, the PC off, and Quantower to read the history and
its updates from the server.

### Facts (read-only, 2026-12-13)

F1. **No authority covers these families.** No accepted ADR, contract or capability row (`CAPABILITY_MAP.md`) defines
open interest, depth samples, liquidations or option chains. The active scope (DG-N, DG-O, DG-R) lists deployment to
the server as out of scope.

F2. **The server.** `homelab` runs `main` @ `691974b`, clean tree. `quant-platform-api.service` (J02 over WSS/mTLS,
ADR-0063, ADR-0072) and `quant-platform-live-ingest.service` are active. `/srv` has 88 GiB free of 408 GiB (50 GiB of
the used space is `/srv/marketdata/replaced/`); 15 GiB RAM, 4 cores, load near zero. **Four of the last five boots
ended without a clean shutdown** (`last -x reboot`: 2026-10-19, 2026-10-21, 2026-12-07, 2026-12-12 14:20). A
collector on this host is continuous only as long as the host is up: its interruptions must be recorded, not assumed
away.

F3. **Existing evidence (not adopted by this ADR, inputs to the atoms).**

| Family | PC research system (Python, since 2026-12-06/08) | Quantower prototypes (C#) |
|---|---|---|
| Liquidations | `ws_liquidations.py`: WebSocket `allLiquidation.BTCUSDT` / `.BTCUSD` (Bybit linear, inverse), `btcusdt@forceOrder` / `btcusd_perp@forceOrder` (Binance USD-M, COIN-M), OKX `liquidation-orders` SWAP filtered to `BTC-*`; raw message + local receive time per line, hourly files, one session record per connection | `QuantowerLiquidationsObserved` |
| Perpetual OI | `oi_history.py`: Bybit `/v5/market/open-interest` (5 min), Binance `/futures/data/openInterestHist` (5 min, last 30 days kept incrementally) | `QuantowerAggregatedOi`: Bybit + Binance 5 min, explicit gaps |
| Option chains | `record_chains.py`: every 5 min, bulk public endpoints of Deribit, Bybit, Binance, OKX, every response with URL, HTTP status, request and receive time; a failed venue is recorded and does not stop the others | `QuantowerOptionExpiries`, `QuantowerOptionsIv`: in memory, no persistence |
| Depth | none | `DepthCollector`, `QuantowerDepthDelta`: Bybit + Binance REST order book every 10 s, summarized to a +/-0.1% band |
| 1-minute candles | archive bars (from the Bybit trade archive, daily) | Quantower kline cache (Bybit REST, 1 min) |

Measured volume on the PC (gzip-compressed raw responses, 2026-12-12, one full day): option chains 128 MB/day (Binance
50, OKX 44, Bybit 20, Deribit 14), i.e. about **47 GB/year** at a 5-minute cadence; liquidations under 2 MB for six
days. Depth and candles were not measured.

F4. **What the security and transport ADRs already give.** Non-loopback access is WSS with TLS 1.3 mutual TLS; a
certificate fingerprint maps to a principal with an explicit, immutable scope set; authorization happens before any
decoder (ADR-0063). New message families are additive and negotiated by exact family/version; a finite large result
travels as `j14-framed-result-v1` (ADR-0066). Families and scopes are composed in `api_host_composition.py`
(`FAMILY_SCOPES`). No client opens canonical storage (ADR-0057, ADR-0064).

F5. **What these data are not.** REST depth samples are summaries at an instant; they are not `l2-book-event-v1`
events, attest no book continuity and cannot reconstruct an interval (ADR-0070). Binance `forceOrder` pushes at most
one liquidation per symbol per second: it is a sample, not a complete event stream. Perpetual OI, option OI, executed
delta and passive depth are different quantities. The handoff of 2026-12-13 reports that Deribit's public option OI
lags by about 8 hours; this ADR does not assert that figure, it requires the atom to measure it (section 5.4).

### Constraints that frame the answer

- The maintainer's choice (2026-12-13): **a separate, explicitly non-canonical observational tier first; canonical
  admission is a later gate.**
- `AGENTS.md`: no second canonical data plane; temporal availability, identity and provenance explicit; quantitative
  logic out of clients; no bulk data in Git; promotion to the server by Git, clean-tree guarded, fast-forward only.
- The running live trades ingest is not touched.

## Decision

### 1. The observational tier

An **observation** is what a collector received from a public venue endpoint at a known local instant, kept with
enough identity to tell where, when and how it was obtained. The **observational tier** is the set of observations and
their session, gap and manifest records, stored under `/srv/marketdata/observational/` on the server.

It is **not canonical** and is kept apart from the canonical data plane on every axis:

| Axis | Canonical data plane | Observational tier |
|---|---|---|
| Catalog | rows in the PostgreSQL catalog | **none**: no dataset, partition or quality row |
| Certification | S13/S14, quality lifecycle | none; integrity only (manifests, digests) |
| Read path | `DataGateway`, K12 admission | only the `obs-read-v1` family (section 6) and the offline tools of this ADR |
| Consumers | replay, features, learning, deck | **none of them**: no feature, replay, validation or admitted input may read an observation |
| Contract | frozen record schemas | versioned source profiles and decoders (section 3) |

Because no catalog row, certification, admission or canonical consumer exists for it, the tier does not compete with
the canonical plane: it cannot be mistaken for, or silently become, canonical data. Promoting any family to canonical
data needs its own design gate, which decides a record contract, a certification profile and what coverage it can
honestly claim. Nothing here pre-decides that.

### 2. Storage layout and durability

```text
/srv/marketdata/observational/
  <family>/<source>/
    raw/dt=<YYYY-MM-DD>/<HH>.jsonl[.gz]      # one line per received message or response
    raw/dt=<YYYY-MM-DD>/<HH>.manifest.json   # written when the hour is sealed
    sessions/dt=<YYYY-MM-DD>.jsonl           # one record per session start and end
    norm/<decoder_version>/dt=<YYYY-MM-DD>/<HH>.parquet
  _imports/<import_id>/...                   # section 7
```

- `<family>` is one of `liquidation`, `perp-oi`, `option-chain`, `depth-sample`, `kline-1m`. `<source>` names venue
  and market (`bybit-linear`, `bybit-inverse`, `binance-usdm`, `binance-coinm`, `okx-swap`, `deribit`, `bybit-option`,
  `binance-option`, `okx-option`).
- **Raw is the record of truth of the tier.** A raw line is `{"rx": <receive UTC ms>, "session": <session_id>, "seq":
  <per-session counter>, ...}` plus the message unchanged (streams) or the URL, HTTP status, request and receive
  instants and the body (polling). Raw lines are append-only and never rewritten.
- **Sealing.** When the UTC hour ends the collector closes the file, compresses it, then writes the manifest (SHA-256 of
  the sealed bytes, line count, first and last `rx`, sessions touched, collector code commit, source profile version).
  An hour is readable to clients only once sealed, except the open hour (section 6.3).
- **Restart recovery.** At start a collector finds any unsealed file of its own source, truncates it to its last
  complete line, seals it with `"sealed_by": "recovery"` and the number of bytes dropped, and records the previous
  session as ended `"reason": "unclean_stop"` at the last `rx` it holds. Nothing is invented for the time after it.
- **Normalized observations** are derived from sealed raw hours by a versioned decoder (section 3); they can always be
  rebuilt from raw. A new decoder version writes beside the old one.
- **Disk pressure** uses the ADR-0028 capacity observation of the storage root. At `critical` the collectors of the
  largest families (`option-chain`, `depth-sample`) stop acquiring and record a gap with `"reason": "pressure"`; at
  `exhausted` every collector stops. **Nothing is deleted to make room.** Retention is a maintainer decision (section
  9).

### 3. Source profiles, decoders and the three times

Each `<family>/<source>` has a versioned **source profile** (code, in `quant_platform.observations`) that names the
endpoint, the request, the cadence or subscription, the units, which fields carry a source timestamp, and the known
limits (sampling, delay, duplication). A **decoder** maps a raw line to zero or more normalized observations and is
deterministic for a given raw line and decoder version.

Every normalized observation carries:

- `source_ts`: the instant the venue states for the observed fact, in UTC; **null when the venue states none** (never
  filled from the receive time);
- `received_at`: the local UTC instant the bytes were received (`rx`);
- `available_at`: the instant the observation became readable to a client, i.e. the seal time of its hour, or the
  `rx` for the open-hour path (section 6.3);
- `session_id`, the raw file and line, `decoder_version`, the source profile version, and the venue's own identifiers
  where it gives them.

Units stay as the venue states them, with the unit named (`contracts`, `base`, `quote`). A conversion is a separate
field whose inputs are named; it never replaces the original value.

The server's clock is part of the evidence: each session record carries the host's clock synchronization state at
start (synchronized or not, and the reported offset when available).

### 4. Sessions, coverage and gaps

A **session** is one uninterrupted connection (streams) or one run of a polling loop. Its record has `session_id`,
start, end, `end_reason` (`clean_stop`, `disconnect`, `error`, `unclean_stop`, `pressure`, `source_refused`) and counts.

- **Stream families** (`liquidation`): the covered interval is the union of session intervals; **everything else is a
  gap**. Within a session, the absence of messages means "nothing was pushed", which for a sampled feed (Binance
  `forceOrder`) is still not "nothing happened".
- **Polling families** (`perp-oi`, `option-chain`, `depth-sample`, `kline-1m`): coverage is the set of sample instants
  with a successful response; a failed or refused request is recorded with its status, not skipped. A sample describes
  its instant, or the venue's bucket when the venue states one; **the interval between two samples is not observed**.
- A gap is never filled with zero, the previous value or an interpolation. Readers receive gaps explicitly (section 6).

### 5. Families v1

#### 5.1 `liquidation`

Sources: `bybit-linear` (`allLiquidation.BTCUSDT`), `bybit-inverse` (`allLiquidation.BTCUSD`), `binance-usdm`
(`btcusdt@forceOrder`), `binance-coinm` (`btcusd_perp@forceOrder`), `okx-swap` (`liquidation-orders`, kept only for
`BTC-*` instruments). The normalized observation is one liquidation as stated (side, price, size in the venue's unit,
the venue's event time as `source_ts`). The source profile marks Binance as `sampled_at_most_1_per_second`.
**No deduplication** unless the venue's payload carries an identifier whose uniqueness the atom proves; duplicates
across a reconnect are kept and flagged by the reader when it can recognize them. No completeness is claimed for any
source.

#### 5.2 `perp-oi`

Sources: `bybit-linear`, `binance-usdm` (BTCUSDT perpetual), live value every 60 s and the venue's 5-minute history.
The 5-minute history may be fetched for the past (`"acquisition": "backfill"`, `received_at` = fetch time,
`source_ts` = the venue's bucket), within the window the venue serves. Bybit and Binance OI are separate observations;
an **aggregate** is a derived view (section 6.2) computed only over samples of compatible unit and the same bucket, and
it carries which sources it includes.

#### 5.3 `depth-sample`

Sources: `bybit-linear`, `binance-usdm`. Every 10 s, the venue's REST order-book snapshot (depth as the source profile
states), with the venue's snapshot time when given. The raw snapshot is kept; band summaries (bid and ask quantity
within +/-x% of mid, x in the profile) are a derived view. A sample is **not** an `l2-book-event-v1` event, attests no
continuity, does not enter A14f and does not stand in for the Bybit depth-200 contract (ADR-0070). Pairing the two
venues requires both samples within a stated tolerance, else the pair is `partial`.

#### 5.4 `option-chain`

Sources: `deribit`, `bybit-option`, `binance-option`, `okx-option`; every 5 minutes, the venues' bulk public endpoints
(as in F3). A **snapshot** is all responses of one venue in one run; it is atomic (one session line set, one
`snapshot_id`) and its normalized form has one row per instrument (expiry, strike, call/put, OI with unit, mark IV,
mark price, underlying or forward when given). A venue that fails or answers incompletely is a recorded snapshot with
that status, not zeros. The atom measures, for each venue, whether OI is current or delayed (comparing the venue's own
timestamps with `received_at` over at least one day) and writes the result into the source profile; until then the OI
of every venue is served with `delay_status: "unmeasured"`. Max pain, skew and multi-venue sums are derived views
(section 6.2) that declare their venues, expiries and inputs; a sum with a missing venue is `partial`.

#### 5.5 `kline-1m`

Source: `bybit-linear` BTCUSDT, the venue's 1-minute kline REST endpoint, polled every minute for the last closed
candles and backfilled where the venue serves history. A REST kline is an **observation of the venue's candle**, not a
candle derived from canonical trades, and is labeled so; it never replaces or is merged with trade-derived bars. A
1-minute candle is never synthesized from coarser candles.

### 6. Authenticated read: the `obs-read-v1` family

#### 6.1 Transport and authority

A new message family `obs-read-v1` (ADR-0066 section 1) on the existing API listener, under the ADR-0063 security
shape unchanged: WSS, TLS 1.3, mutual TLS, exact-fingerprint principal. A new scope `j02.observations.read` is added to
`FAMILY_SCOPES` and grants **only** this family. The Quantower PC gets its own client certificate and a principal with
that single scope. The handler is an application service reading the observational tier through a read-only seam in
`quant_platform.observations`; it opens no catalog connection and returns no path.

#### 6.2 Operations

- `sources`: families, sources, profile and decoder versions, first and last observation, last session state.
- `query`: `family`, `sources`, a half-open window `[start, end)` on `source_ts` or `received_at` (the request names
  which), an `as_of` instant (default: now) that excludes anything with `available_at > as_of`, and a row limit. The
  response carries the observations, **the gaps and failed samples inside the window**, the sessions that cover it,
  and a `cursor`. Results larger than one message travel as `j14-framed-result-v1`.
- `follow`: from a `cursor`, the observations that became available after it, with the same gap reporting; used for
  incremental updates. A cursor is `(family, source, available_at, raw file, line)` and is stable across restarts.
- **Derived views** (`perp-oi-aggregate`, `depth-bands`, `option-max-pain`, `option-skew`, `realized-vol-1m`):
  versioned functions in `quant_platform.observations`, computed server-side over observations of one `as_of`, each
  result naming its inputs, its version and `complete`/`partial`. The client draws; it does not compute these
  quantities (AGENTS.md: quantitative logic out of clients).

#### 6.3 The open hour

Sealing makes observations of the current hour readable only after the hour ends. To keep an indicator current,
`follow` may also return lines of the open hour, labeled `"sealed": false`; they are the same lines that will be
sealed, so a client that reconnects with its cursor receives no duplicate.

#### 6.4 The client

The wire contract, its tests and a reference Python client live in this repository. The Quantower plugin (C#, outside
this repository, built against the Quantower SDK) consumes it with a .NET WebSocket client and a client certificate.
It may keep a local read-only cache keyed by cursor; data from that cache are shown as such, never summed with server
data. The client never reads files or databases of the server.

### 7. Import of existing desktop caches

An offline tool imports a **frozen copy** of a desktop cache (only closed files: sealed hours, compressed files, past
days) into `_imports/<import_id>/`, keeping the original bytes and their SHA-256, the host, the original path and the
tool commit. The import maps each file to a family and source profile only when its format is recognized, records
every refused file and why, and writes decoded observations with `"origin": "desktop-import"`. Imported observations
are **never merged into server sessions**: where both exist for the same interval, the reader prefers server
observations and reports the overlap. No missing event is reconstructed; Quantower caches of derived values (for
example aggregated OI) are imported as derived evidence, not as source observations.

### 8. Collectors and operation

- One process per family (`tools/observation_collector.py --family <f>`), all sources of that family in one asyncio
  process, each source an independent loop with backoff and its own sessions; a systemd template unit
  `quant-platform-obs@<family>.service`, `Restart=always`, a dedicated unprivileged service user whose only write access
  is `/srv/marketdata/observational/`.
- Health per source (last `rx`, session state, error counts, pressure state) is part of `sources` (section 6.2).
- The live trades ingest, its checkpoint, its units and its environment are not touched. Deployment is a manual
  operator step: Git promotion of a verified commit, clean tree, fast-forward only.

### 9. Not decided here (maintainer)

1. **Retention and the disk budget.** At F3's rate option chains alone need about 47 GB/year of raw responses against
   88 GiB free. Options: keep everything and add storage; keep raw for N days once the normalized hours are verified
   and keep the normalized form; lower the cadence. Until decided, nothing is deleted and the pressure stop of section 2
   protects the canonical data.
2. Instruments beyond BTC.
3. Any canonical admission of a family (its own design gate).

### 10. Atoms this ADR implies (to be authorized by a governance reconciliation after acceptance)

| Atom | Result | Requires |
|---|---|---|
| `Q01` | Observational store core: owner `observation` in the package boundaries, raw writer, hourly seal and manifest, sessions, restart recovery, pressure stop | ADR-0028 capacity |
| `Q02` | `liquidation` collector, profiles and decoder (5 sources) | `Q01` |
| `Q03` | `perp-oi` collector with backfill, profiles, decoder | `Q01` |
| `Q04` | `option-chain` collector, profiles, decoder, OI delay measurement | `Q01` |
| `Q05` | `depth-sample` collector, profiles, decoder | `Q01` |
| `Q06` | `kline-1m` collector with backfill, profile, decoder | `Q01` |
| `Q07` | `obs-read-v1` family: `sources`, `query`, `follow`, scope, J14 framing, reference client; tests over loopback mTLS | `Q01`, one of `Q02`-`Q06` |
| `Q08` | Derived views (section 6.2), versioned | `Q07` and the families they read |
| `Q09` | Desktop cache import tool | `Q01` and the decoders of the imported families |
| `Q10` | Units, environment examples, runbook; real-feed soak of at least 24 hours on the server measuring disk, CPU, memory, sessions and gaps, recorded as evidence | `Q02`-`Q07` that are deployed |

```text
Q01 ──> Q02 ─┐
   ├──> Q03 ─┤
   ├──> Q04 ─┼──> Q07 ──> Q08
   ├──> Q05 ─┤      └───> Q10
   └──> Q06 ─┘
Q01 + decoders ──> Q09
```

Suggested first slice: `Q01` + `Q02` (liquidations are the least recoverable family and the smallest), then `Q07` so
the end-to-end path (server collects with the PC off, Quantower reads after reopening) is proven on one family before
the others are added.

Acceptance for every atom: tests for schema, units, the three times, gaps and failed samples, sources missing,
idempotent sealing and recovery, restart, and no duplicate across a reconnect of `follow`; mutation checks; the
package-boundary test; no network call in tests (recorded payloads).

## Acceptance record

Accepted by the maintainer on 2026-12-13, as proposed, after choosing the non-canonical observational tier (option 1) the
same day:

1. Sections 1 to 8 and the atoms of section 10 stand as written, with the suggested first slice `Q01` + `Q02`, then `Q07`.
2. Section 9 stays open: retention and the disk budget, instruments beyond BTC and any canonical admission are not
   decided by this acceptance. Until retention is decided nothing in the tier is deleted and the pressure stop applies.

Implementation of the atoms is authorized by a governance reconciliation (a separate issue); no atom is implemented yet.

## Consequences

- The server can collect data the platform has no history of, while the PC is off, without touching canonical data or
  the live trades ingest.
- Quantower gets one authenticated, least-privilege channel; the security shape is the one already accepted.
- Every observation states where it came from, when it was received and when it became readable; gaps are explicit.
- A second storage area exists that is not managed by the catalog: its integrity rests on manifests and its lifetime on
  a retention decision still open.

## Not claimed

- Completeness of any family. Binance liquidations are a sample; depth samples are instants; option snapshots are
  5-minute instants.
- Continuity across host outages (F2): they are gaps.
- Any canonical status, certification or eligibility for replay, features or learning.
- The Deribit OI delay (to be measured, section 5.4), volumes of depth and candles, and any capacity figure beyond F3.
- That the C# prototypes or the PC scripts are correct: they are evidence for the atoms, to be compared with the source
  profiles, not adopted modules.

## Out of scope

- The trading journal (personal data, a separate project; its destination and access are decided separately).
- CVD: it comes from the Quantower provider's volume analysis; no multi-exchange tick history is implied.
- Changes to the running live trades ingest, including its code-ref label and its acquisition mode (separate operator
  issue).

## Amendment 1 - Retention: keep everything and add storage

**Status:** ACCEPTED (decided by the maintainer on 2026-12-14: "Aggiungo disco"; recorded by governance issue #568)
**Date:** 2026-12-15

Decides section 9 item 1 (retention and the disk budget) and nothing else. Sections 1 to 8 and 10, the acceptance record
and section 9 items 2 and 3 (instruments beyond BTC, canonical admission) are unchanged. It changes no contract, no
schema, no fixture and no code.

### A1.1 Decision

1. Of the three options of section 9 item 1, the maintainer chose **keep everything and add storage**. Nothing in the
   observational tier is deleted: not raw lines, not sealed hours, not manifests, not session records, not normalized
   data, not desktop imports.
2. The maintainer adds a dedicated disk to the server, mounted at `/srv/marketdata/observational`. The collectors' unit
   requires that mount (`RequiresMountsFor`), so the tier never writes to the canonical volume by accident
   (`docs/engineering/OBSERVATION_TIER_RUNBOOK.md`).
3. No retention, compaction or deletion tool is authorized for the tier. The pressure stop of section 2 (ADR-0028) stays
   the protection of canonical data and of the host.

### A1.2 Inputs at the decision

- Option chains: about 128 MB/day compressed on the maintainer's PC, about 47 GB/year (F3).
- Depth samples: about 130 MB/day for the two venues, raw plus normalized, from a 120 s smoke (`Q05`, PR #557).
- Free space on `/srv`: 88 GiB (2026-12-13).

These are short measurements, not a capacity claim.

### A1.3 Not claimed

- The disk is an operator action, not a platform guarantee; at this amendment it is not yet installed.
- No daily growth on the server is measured; that is the `Q10` soak.

### A1.4 Reopen trigger (not authorized here)

The `Q10` soak report (`observation-soak-evidence-v1`) gives `bytes_per_day` per family and `days_to_exhaust_free`.
When either crosses a threshold the maintainer sets, section 9 item 1 reopens with its other options (raw kept N days
once the normalized hours are verified, or a lower cadence), through a new amendment.

## Amendment 2 - The tier runs on the `/srv` volume, with earlier pressure stops

**Status:** ACCEPTED (decided by the maintainer on 2026-12-27; issue #572)
**Date:** 2026-12-27

Replaces item 2 of A1.1 (the dedicated disk) and nothing else. Items 1 and 3 of A1.1 stay: everything is kept, and no
retention, compaction or deletion tool is authorized. It changes no contract, no schema and no fixture.

### A2.1 Why

No dedicated disk is available. A1.1 item 2 also relied on `RequiresMountsFor` to keep the tier off the canonical volume.
That directive adds a dependency only on mounts that systemd knows: with no `fstab` entry for the root, the unit starts
and writes on the volume of `/srv`. It enforces a dedicated disk only once one is configured.

### A2.2 Decision

1. The observational root `/srv/marketdata/observational` may live on the volume of `/srv`, shared with canonical data.
2. The section 2 pressure stops of the tier come before those of the canonical ingest on that volume. At **40 GiB**
   available (`critical`) the large families (`option-chain`, `depth-sample`) stop acquiring; at **30 GiB**
   (`exhausted`) every observational collector stops. The live-ingest `critical` threshold is 20 GiB. If it is raised,
   these two are raised with it.
3. A dedicated disk stays possible later. The move is a manual operator step
   (`docs/engineering/OBSERVATION_TIER_RUNBOOK.md`).

### A2.3 Inputs at the decision

- Free space on `/srv`: about 92.6 GB (2026-12-27).
- Collectors: about 315 MB/day, nearly all option chains (about 180, PR #561) and depth samples (about 130, PR #557).
- Live-ingest: about 80 MB/day, from eight minutes of its capacity readings on 2026-12-27.
- At those rates 40 GiB is reached in about four months. This is an estimate from short measurements, not a capacity
  claim; the `Q10` soak measures the daily growth on the server.

### A2.4 Consequences

- The stops limit the tier, not other writers: canonical ingest, imports or rebuilds can fill the volume on their own.
- Once stopped, the tier resumes only when space is freed or a disk is added. Until then the interval is a gap, and
  liquidations are not recoverable from the venues.
- The reopen trigger of A1.4 is unchanged.
