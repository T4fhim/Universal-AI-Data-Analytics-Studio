# Phase 4 — Chart intelligence: automatic, per-dataset visualization selection

**Status: DRAFT, all four §6 decisions answered (2026-10-28); CI.0 done (`plans/phase-4-ci0-findings.md`, §6 has the measurements); CI.1 (fingerprint), CI.2 (`ChartFit`), CI.3 (recommender v2), CI.4a (the render plan and the reduction it may use), CI.4b (the pyarrow executor, the `reduce_chart` job and its cache), CI.4c (the render serves the plan and the reduction) CI.8a (the ECharts foundation), CI.8b (line, area, dual axis and candlestick on ECharts) and CI.5a (gate 3, the column selection, the stored fingerprint read back) CI.5b (the stored set, its job, the ingest and stage triggers) and CI.5c (the routes) and CI.6 (the Suggested shelf) and CI.8c (bar and pie on ECharts) and CI.8d (scatter, bubble, heatmap, histogram and box plot on ECharts) and CI.8e (treemap, radar, waterfall and funnel on ECharts; the KPI card on the `component` renderer) are built (§3.1, §3.3, §3.4, §3.6, §3.7, §3.8 and §5, "As built"); every registered chart now has a core renderer ahead of Plotly; CI.9 (the on/off switch, the locust load test, renderer fault injection, the manual page; §5 "As built (CI.9)") is built, which completes the launch scope; CI.7 (AI) and CI.10 (D3) follow launch. Revised the same day: renderer order is ECharts (core), Plotly (second),
D3 (third), as the user decided.** It extends Phase 4 step 7 (the Tier-1
chart catalogue, complete) and is referenced from `plans/web-transition-glass-box-studio.md` as Phase 4.9.
It is step 8 of `plans/phase-4-design-reference.md` §7; the design-language skill moved to step 9.
Branch of record: `phase-4/instrument-design-system`.

## 0. Intent, constraints, non-goals

**Intent.** When a dataset is ready, the system works out *by itself* what is in it, what questions it can answer,
which chart answers each question best, and *how to draw that chart for this much data*, then offers the result.
The decision is reasoned per dataset, repeatable, explainable, and never silently applied.

**Constraints (each one is already a rule in this repo; this plan must not weaken them):**

1. **The UI stays the same.** Instrument design system, C6 workbench, the 34 golden screenshots, which stay the parity oracle now that ECharts renders them. The only new surface
   is one "Suggested" shelf inside the existing Visualize area, built from existing components (§5, CI.6).
2. **Python owns the analysis.** The frontend and the LLM never compute a number a user will read. The core stays
   Qt-free and Django-free (`.importlinter`).
3. **AI proposes, never mutates** (Phase 5 F6; CLAUDE.md "Streaming"). A recommendation is a proposal; accepting it
   creates a `ChartSpec` through the normal validated path.
4. **Deterministic first.** The chart choice must work with no LLM, no network, and give the same answer twice.
5. **Tenant data never leaks to a log, a prompt, or another tenant.** Fingerprints hold aggregates and column names,
   not rows; the existing "never log `%r` of a dataset value" rule applies.
6. **One registry, no parallel hardcoded lists** (CLAUDE.md "multi-file touchpoints"): a chart's selection metadata
   lives *with* its registration, and a test fails when they disagree.

**Non-goals.** No new visual language. No chart-type rewrite. No second web framework or dataframe library. No
model training (the recommender is rules + scoring, as `chart_recommender.py` already argues, for the same
"Explain Everything" reason). No auto-creating charts the user did not accept.

## 1. Verdict on the externally proposed stack

| Proposed | Verdict | Reason |
|---|---|---|
| React + TypeScript | **Already done** | `apps/web`: React 19, Vite 8, TS 6, TanStack Query, generated OpenAPI client. |
| FastAPI | **No — keep Django 6 + Ninja** | Phase 3 is built and tested (auth, tenancy, jobs, storage, SSE, ~2,100 API tests). Ninja is already Pydantic + OpenAPI 3.1, FastAPI's actual benefit. The master plan's "Why Django, specifically" already rejected bare FastAPI. A swap is a rewrite for no new capability. |
| Pandas · NumPy · SciPy · scikit-learn | **Already installed** (+ statsmodels) | Used by `uadas_core/analysis/`. |
| Polars | **No (for now)** | `duckdb` and `pyarrow` are already dependencies and do the heavy reductions on Parquet; Polars would be a third DataFrame API. Revisit only if CI.0's profiling shows the pandas fingerprint missing its budget. |
| ECharts as the main renderer | **Yes — core renderer (your decision)** | ECharts 6 covers most of the catalogue natively and adds chord, beeswarm, scatter jitter, broken axis, violin/contour custom charts and large-data modes: the Tier-3 charts of design decision 6 and the large-n cases. The cost is real: the 14 registered types and their variants were built and golden-tested in Plotly (step 7), so each is ported to an ECharts option and held to its golden (§3.7, CI.8). |
| Plotly.js "when required" | **Second renderer** | Draws what ECharts cannot at golden parity (the CI.0 audit lists them), stays live for every chart not yet ported, and is the fallback when an ECharts render fails. |
| D3 | **Third renderer (your decision)** | Only for charts neither library draws (Tier 3: skew-T/hodograph, Hilbert map, pictograms); a slot in the renderer registry, built when the first such chart is scheduled (CI.10). ECharts 6's native chord chart takes that one off D3's list. |
| "Validated chart specifications" | **Adopt, extend** | `_check_spec` (`apps/api/uadas_api/web/charts.py:86`) validates field names and shapes only; §3.8 adds dataset-aware validation. |
| Adapter architecture | **Adopt** | A closed registry of renderers, chosen per chart by §3.6; never a free-form string from the client. |
| AI recommends from types, stats, goal | **Adopt, bounded** | A deterministic scorer decides; the LLM only parses a goal, re-ranks the scorer's own candidates, and words facts the scorer computed (§3.9). |

## 2. What the code actually has (verified this session)

1. **A recommender exists, and is thin.** `uadas_core/visualization/chart_recommender.py:76` `recommend_charts` is
   seven hardcoded rules over the *first* column of each type, a single cardinality cutoff (`:40`, 15), no statistics,
   no goal. Its only caller is `uadas_core/services/guidance_service.py:301`. **No API route exposes it and nothing
   runs it automatically.** Its tests (`tests/visualization/test_chart_recommender.py`, including "every
   recommendation resolves in the chart registry") must stay green.
2. **Nothing auto-profiles.** `profile_dataset` runs only when a user runs the UNDERSTAND stage
   (`apps/api/uadas_api/stages/execute.py:76`, `stages/catalog.py:48`).
3. **Interactive render shows only the head of a large file.** `charts_render` (`web/charts.py:262`) calls
   `frames.read_sample` (`stages/frames.py:131`), documented as "the *first* `max_rows` rows" (5,000 by default,
   `web/config.py:51`), then builds the unchanged chart class over them. A bar/pie/treemap/KPI **total** on a larger
   dataset is therefore a total of the first 5,000 rows, and a line shows only the earliest period. The response
   carries `sampled: true`, so it is disclosed, but the number is still wrong. This is the single most important
   correctness gap the plan fixes (§3.6 "reduce, do not sample").
4. **Registry holds field names only.** `ChartRegistration` (`chart_registry.py`) has `required_fields`,
   `optional_fields`, `literal_fields`, `list_fields`, no data-shape or use-case metadata, so the recommender
   hardcodes the chart list separately, the "registry plus a separately hardcoded consumer" gap CLAUDE.md warns about.
5. **Free ingredients exist.** `frames.column_summaries` (`frames.py:156`) returns per-column type, null count, min,
   max **from the Parquet footer with no data read**; `column_profile`, `dataset_profile`, `type_inference`,
   `analysis/{correlation,normality,…}`, `plotly_resampler` (`continuous_charts.py:34`, threshold 5,000),
   `ExpertiseLevel` + `GuidanceService`, the SSE job-event stream, the job fence, and `ChartSpec`
   (`workspaces/models.py:134`).

## 3. Design

```
upload ─▶ ingest (sandbox) ─▶ Parquet frame                                   (exists)
                                  │ on ingest-complete, automatic
                                  ▼
 [1 Fingerprint] ─▶ [2 Intent] ─▶ [3 Candidates] ─▶ [4 Score + diversify] ─▶ [5 RenderPlan]
   per column/pair   what can      registry × slot    named terms, MMR          renderer + data
   shape, time,      be asked      bindings, hard     reasons built from        strategy per chart
   roles, stats                    constraints        terms                     (thresholds in config)
                                  │
                                  ▼  cached RecommendationSet ─▶ SSE event ─▶ "Suggested" shelf
                                                                     │ user accepts
                                                                     ▼
                              validated ChartSpec ─▶ render (plan applied) ─▶ renderer adapter
 [6 AI layer — optional, bounded] goal text → intent · re-rank candidate ids · narrate computed facts
```

Stages 1–5 are pure functions of their input; the same fingerprint and goal always give the same set.

### 3.1 Fingerprint (`uadas_core/analysis/`)

A versioned, JSON-serialisable `DataFingerprint`, built once per dataset from Parquet footer stats plus one bounded,
**uniformly random** sample (never the head), approximate distinct counts via DuckDB. It holds, per column:

- **Semantic role:** `measure | dimension | time | identifier | binary | ordinal | text | geo`, with a confidence.
  Extends `type_inference`; an ambiguous column stays ambiguous and is never charted silently.
- **Cardinality class** (constant, low ≤ 15, medium ≤ 50, high, unique-key).
- **Distribution shape** for measures: skew, kurtosis, IQR-outlier share, zero/negative share, modality hint.
- **Time structure:** granularity, regularity, gaps, span, trend strength (Kendall τ), seasonality hint (ACF).
- **Missingness** and its pattern.

and per pair (bounded to the top-K most promising, never all N²): |Pearson|/|Spearman|, cardinality ratio
(functional dependency / hierarchy), key uniqueness. Dataset level: rows, columns, wide-vs-long, grain, duplicate share.
It records `sampled_rows` and a `confidence`, and degrades to "partial fingerprint, lower confidence" on timeout
rather than failing.

**As built (CI.1, 2026-11-01).** `uadas_core/analysis/fingerprint.py` (builder over a pandas frame, `build_fingerprint`) and
`apps/api/uadas_api/stages/fingerprint.py` (`fingerprint_frame`: one streamed pass over a Parquet object into a seeded uniform
100k sample plus whole-file null and approximate-distinct counts from a locked-down DuckDB, the only module allowed to import
it: `.importlinter` contract `duckdb-only-in-the-fingerprint-module`). Where it differs from the text above:

- Roles gained `unknown` (all-null, unsupported or not-analysed columns); a column also carries closed `issues`
  (`all_null | constant | ambiguous_type | unsupported_type | not_analysed | non_finite`) and two derived flags: `usable`
  (understood and sound) and `chartable` (usable and a role a chart can draw; an identifier is usable, not chartable).
- Time structure reports `granularity`, `regularity` and `coverage` (distinct values over a gap-free grid), not a count of
  gaps, because a count does not survive sampling. Seasonality is computed only for an unsampled, regular series with unique
  timestamps; trend (Kendall tau) uses up to 5,000 points. The "modality hint" is a histogram valley test: Sarle's
  coefficient was tried and rejected (it flags every skewed or uniform measure).
- Pairs are bounded: the top 20 |r| among at most 40 measures on 20k rows, and parent/child dimensions among at most 12.
  `grain` is a key column, else time (+ one dimension).
- "Never raises on data" is structural, not only tested: every stage runs under a guard that records `stage_failed:<name>`
  (and the exception class, never its text) and degrades; each defect the independent review found is also fixed at its
  source and has a regression test (a span of centuries overflowing int64 nanoseconds, opposite float extremes in the
  histogram, `numpy.str_` cells, pandas-3 surrogates). The column `dtype` is a closed vocabulary (`integer`, `float`, `text`,
  `datetime`, `categorical`, ...), because pandas' own name embeds a cell value for a Sparse column and changes between
  pandas versions, which would change the hash. A timezone-aware column is read as local wall-clock time (a daily series in
  New York stays daily across the 23-hour DST day); coded categoricals are dimensions; seasonality needs three cycles and an
  autocorrelation above 2/sqrt(n) (white noise of 24 points was called seasonal 21 % of the time, now 3 %). A date outside the
  nanosecond range (a year-9999 "no end date") is `unsupported_type` on pandas 2 and a real time column on pandas 3 (a known
  version difference). Pair key-uniqueness is `grain`, not a field of `DimensionPair`.
- **Not built (nothing consumes them yet):** a missingness *pattern* (only the share), `DataFingerprint.from_dict`, geo beyond
  a latitude/longitude pair detected by name and range, and a whole-number year column as a time axis (it is an ordinal or a
  measure). Add each with its first consumer.
- DuckDB parses no bytes (pyarrow still decodes the Parquet), so it is **not** in the sandbox-boundary probe (§9.2 asked for
  that on the premise that DuckDB would read files; the lockdown, with one refusal test per statement, is the control).
  The stream is bounded by `max_object_bytes` and the job's time limit, not by the fingerprint's `time_budget` (which cuts the
  CPU stages after it). A worker running it at 1M rows needs at least 1 GB.
- Measured (this machine, 1M rows x 20 columns, written the way ingest writes it): 1.3-1.9 s end to end over repeated
  runs (stream and DuckDB 0.4-0.6 s, to_pandas 0.06 s, the core builder 1.0-1.3 s), against the 2 s budget; the CI test
  allows 4 s. The core's time is per-column pandas work and the machine is noisy, so the budget has little slack: halving the
  sample saved only 0.2 s.
- Bounds in the API module (from the security review): at most 1,000 columns (`columns_truncated` note, only those decoded),
  the sample can never exceed `sample_rows` whatever the footer declares, no DuckDB spill, no `duckdb` pin (the per-statement
  refusal tests run on whatever version CI resolves). Left to the caller: the decoded size of a small file and the stream's
  duration (worker memory limit, job time limit), and never logging `str(exc)` of a pyarrow error.

### 3.2 Intent

A closed enum, `ChartIntent`: `TREND, COMPARISON, COMPOSITION, DISTRIBUTION, RELATIONSHIP, DEVIATION, FLOW, PROFILE,
SUMMARY, PATTERN` (`GEO`, `FORECAST` are reserved, not built). Not one label per dataset: stage 2 emits every intent the
fingerprint *supports*, each with a strength, so a dataset with a date, a category and two measures yields trend,
comparison, composition and relationship candidates ranked together. A user goal (typed, or "suggest for this column
selection") narrows or boosts them. Default is "auto".

### 3.3 Chart capability declarations (`ChartFit`, in the registry)

Each `ChartRegistration` gains a declarative `ChartFit` so adding a chart means adding its fit in the same place:

- `intents`: which questions it answers; `slots`: the role-typed columns it binds (e.g. bar: one `dimension`, one
  `measure`, optional second `dimension` for grouping); `cardinality` bounds per slot; `min_rows`/`max_rows`;
  `needs`: `non_negative`, `additive`, `ordered`, `signed`;
- `variants`: the existing literal/column options (`variant="stacked"|"grouped"|"paired"|"donut"`, `y2_column`,
  `series_column`, `panel_column`, `frontier`, …) each with its own trigger, so 7.2–7.12's variants are *recommendable*;
- `renderers`: an ordered preference list of the renderers that can draw it, e.g. `("echarts", "plotly")` (§3.7).

A test pins this in both directions (every registered chart has a `ChartFit`; every `ChartFit` names a registered
chart), the same pattern as `stages/catalog.py`'s `test_web_stages.py`. A plugin chart without a `ChartFit` is simply
never recommended (still manually buildable).

**As built (CI.2, 2026-11-01).** `uadas_core/visualization/chart_fit.py` (`ChartFit`, `Slot`, `Bounds`, `Variant`,
`ChartIntent`, `Renderer`, `Need`; validated at construction) and `ChartRegistration.fit`, with `fit_for(name)` and
`list_fits()` in the registry. All 14 built-ins declare one, **inline in their own `register_chart` call**; a chart with
`fit=None` (a plugin) is never recommended but stays buildable. Where it differs from the text above:

- `needs` is **per slot**, not per chart (a pie's value is non-negative and additive, its category is neither), and gained
  `non_increasing` for a funnel's measure so the scorer need not hardcode "funnel". Needs are **hard or soft**:
  `HARD_NEEDS` (`non_negative`, `non_increasing`) are decidable from a fingerprint (`negative_share`, and the new
  `ColumnFingerprint.row_order`, which is recorded only for an exact fingerprint because a sample has lost the order of
  the file) and make a candidate invalid; `SOFT_NEEDS` (`additive`, `ordered`, `signed`) are judgements no fingerprint can
  settle, so the scorer treats them as evidence. On a sampled fingerprint a negative row can be missed: the dataset gate at
  accept time is the backstop.
- A variant's slots are added to the chart's, or replace the one with the same field (`stacked` tightens `value_column`; a
  series bar lets its category be a time axis). `ChartFit.slots_for`, `intents_for` and `rows_for` are the one place that
  merge rule lives. A candidate is exactly one variant, and no column fills two slots of one candidate.
- A slot may carry `name_hints` (`hint_required` for a candlestick's open/high/low/close), matched as whole tokens of the
  column name (`name_tokens`, now public): four measures are not an OHLC series and a fingerprint cannot say which is which.
- `Slot.unique` (one distinct value per non-null row) is declared where a chart draws one mark per row with no aggregation:
  line x, radar entity, waterfall step, funnel stage, candlestick x. `Slot.nested` (each bound column determines the next)
  is a treemap's path, now exactly two nested levels with at most 200 leaves.
- **Declared stricter than the builder, deliberately:** a line needs an x axis (a line over the row index is not a trend), and
  the plain bar's category is not a time axis (it sorts by value and folds past 15; the series bars sort by label and may
  take one). Distinct counts follow the builder, which draws a `(missing)` bucket for nulls, so a consumer compares
  `distinct + 1` when `missing_share > 0`.
- **The correlation heatmap is not declared:** the builder correlates every numeric column (identifiers and ordinals
  included) and takes no column parameter, so a spec cannot bind or avoid a column and the API reads no columns for it. The
  heatmap fit is the pivot mode (`numbers` and `grid` are its variants). It becomes recommendable when `HeatmapChart.build`
  takes a `columns` list, a deliberate change to the AI tool schema.
- An independent architect review of this design found the gaps above; each is fixed or recorded as deliberate. The
  fingerprint version is 2 for `row_order`.
- `Variant.explicit` marks looks only offered on request (the four scatter frontier corners, three KPI looks): nothing in
  the data says which is "best". `bar(stacked)` is a variant with no literal (a series column makes it stacked); there is
  no 100 % stacked bar in the builder, so none is declared.
- **`renderers` is `(plotly,)` for all 14 today**, not `(echarts, plotly)`: declaring a renderer that cannot draw the chart
  yet would make the render plan pick one that does not exist. A CI.8 wave puts `echarts` first for its charts when their
  goldens pass.
- Every number (cardinality sweet spots, `min_rows`, `max_rows`) is a starting value for CI.3 to tune. Four are pinned to the
  builders' own constants by `tests/visualization/test_chart_fit.py` (a bar's fold limit, a pie's panel cap, a heatmap's
  matrix cap, a radar's 3 axes) and the allowed `variant` literals are checked both ways against the builders, so adding a
  variant to a builder fails the test until it is declared.
- `chart_fit.py` and `chart_registry.py` are in the CI mypy list (`.github/workflows/ci.yml`; clean over the whole list with
  the pinned mypy), with a matching note in `docs/MYPY_DEBT.md`. That edit landed one commit after CI.2 because the push
  token lacked the `workflow` scope until it was refreshed. The AI tool schema and the manual's chart counts are unchanged
  (no field was added or renamed).

### 3.4 Candidates and scoring

For each chart × variant, enumerate slot bindings from the fingerprint, drop any that break a **hard constraint**, then
score the rest. Hard constraints (score 0, never shown): a required role is missing; negative values for pie, donut,
treemap, funnel; pie/donut over more than 6 slices (offer bar instead); radar outside 3–8 axes; rows below `min_rows`;
an ambiguous-type column bound to a measure slot; a candidate whose `ChartFit.renderers` is empty under §3.6.

Score = Σ weight × term, every term in [0, 1], **returned with the suggestion** so the reason string is generated *from*
the terms, never written separately:

| Term | Meaning |
|---|---|
| `fit` | roles satisfied, cardinality inside the sweet spot (not just the bound) |
| `effectiveness` | perceptual rank of the encoding for these data types (position on a common scale > length > angle > area > hue), the Cleveland–McGill / Mackinlay ordering |
| `intent_match` | overlap of the chart's declared intents with stage 2's strengths |
| `signal` | how much there is to see: |r|, trend strength, outlier share, skew, seasonality, group separation |
| `readability` | penalties: overplotting, too many series/labels, tiny n, long labels |
| `diversity` | maximal-marginal-relevance against charts already chosen, so the top five are not five scatters |

Weights live in versioned config and are **tuned against the gold set (§4), not by feel**. `ChartSuggestion` keeps its
current shape (`chart_type`, `columns`, `reason`, `score`) and gains `params` (field → column: a bare `columns` list cannot name a builder parameter, CI.0 finding 1), `variant`, `terms`, `intent`, so `GuidanceService`
and its tests are untouched.

**As built (CI.3, 2026-11-30).** Stage 3 is `uadas_core/visualization/chart_candidates.py` (`generate_candidates`: every chart
x non-explicit variant x column binding that passes the hard constraints), stages 2 and 4 are `chart_recommender.py`
(`dataset_intents`, `recommend_from_fingerprint`, `RECOMMENDER_VERSION = 1`; `recommend_charts(dataframe, max_suggestions)` keeps
its signature and fingerprints the frame). `ChartSuggestion` keeps its four fields and gains `params`, `variant`, `intent`,
`terms`; `score` stays on GuidanceService's 0-10 scale (ten times the weighted terms after diversity). Where it differs from the
text above:

- A seventh term, **`coverage`** (the share of the dataset's chartable columns a chart shows): it is what lets a specialised
  chart beat a generic one (a candlestick of six OHLC columns over a line of two). `effectiveness` is a new declared field,
  `ChartFit.encoding` (`position > length > angle > area > hue`), not a table in the recommender. A slot matched by a required
  name hint scores full `signal` (the names say what the data is for; without it a bubble of prices outranked the candlestick).
- Candidates whose best intent the dataset does not support are dropped (a line with a measure as x and no time column).
- **On a sampled fingerprint a hard need is not offered** (CI.2 left it to the dataset gate): a sample can miss the one
  negative row a treemap's builder refuses, so above `SAMPLE_ROWS` no treemap, bubble, area line, funnel, valued pie or stacked
  value is suggested until a whole-file minimum reaches the fingerprint (the API's DuckDB pass can add one). A `unique` slot also
  refuses any null (every null of a label is the same `(missing)` level); a sampled axis is unique by the `unique_key` class,
  which tolerates 5 % repeats.
- Bounds: 8 columns per slot by salience (strongest correlation, then position), 64 bindings per chart variant ranked by the
  sum of per-slot ranks (not `itertools.product`'s order, which kept only the first slot's best column), hierarchies paired
  from the uncapped list. Measured: at most 109 ms from a cached fingerprint (the 200-column case; budget 200 ms, test 400 ms).
- **Gold set (all 29 cases):** top-3 hit 100 %, `preferred` (new field: candlestick, treemap, waterfall, funnel, bubble, KPI on
  the six specialist cases) 0 missed, unbuildable 0, forbidden 0, avoided columns 0, wrong empty 0; at least three distinct types
  in every top five where three exist. Baseline was 96.4 % with 4 forbidden, 3 avoided and 7 of 14 types reachable.
- Found and fixed on the way: the pie grid built a domain of `-5.6e-17` for 4 or 5 panels and Plotly refused it
  (`categorical_charts.py`, clamped); on an exact frame the fingerprint let an approximate HyperLogLog count raise an exact
  distinct count, which could fake a unique column (fixed, `FINGERPRINT_VERSION` 3). Both have regression tests.
- Not built: a goal or column selection narrowing the intents (CI.5), group separation as a comparison signal (no statistic in
  the fingerprint yet), the correlation heatmap (still undeclared, §3.3). `test_chart_recommender.py`'s coverage test changed
  from `==` the seven old types to `>=` them, on purpose (the seven-type ceiling was CI.0's finding 4).

### 3.5 Use-case map: what each chart is for, and what it needs

This is the "probe the charts" result: the data-shape trigger for every registered chart, the variants step 7 added,
and what is missing. Thresholds are starting values for CI.0 to tune, not facts.

| Intent / question | Trigger (fingerprint) | Registered today | Not registered (add only when a gold-set dataset needs it; `lean-build`) | Cautions that become constraints |
|---|---|---|---|---|
| **Trend** — how does it change over time? | `time` + ≥1 measure | `line`; `line(area)`; `line(y2)` dual axis; `candlestick` (open/high/low/close bound) | step line, calendar heatmap (T2), indicator panes (T2) | >5,000 points → reduce (§3.6); irregular gaps shown as gaps; exponential growth → suggest log axis |
| **Comparison / ranking** | 1 dimension (≤15 levels, else top-N + "Other") + measure | `bar`; `bar(grouped)`, `bar(paired)`, `RankedList` component | lollipop, dumbbell (T2) | bars start at zero; sorted by value; grouping dimension ≤5 levels |
| **Composition** — what share? | dimension + non-negative additive measure; time × dimension for evolution | `pie`; `pie(donut)`, `pie(panel_column)`; `bar(stacked)` incl. 100 %; `treemap` (≥2 nested dimensions) | marimekko (T2) | no pie for negatives or >6 slices |
| **Distribution** — shape, spread, outliers | 1 measure with n ≥ 30, optionally a group ≤12 | `histogram`; `box_plot` | violin, ECDF, QQ (the diagnostics Phase 5 F5 "Assumption Sentinel" wants; ECharts 6 ships violin) | bin width by Freedman–Diaconis; strong skew → suggest log |
| **Relationship** — do A and B move together? | 2 measures; 3rd as size, a dimension as colour | `scatter` (+ `frontier`, `label_column`); `bubble`; `heatmap` (correlation) | hexbin / 2-D density (>50k points), beeswarm/jitter (ECharts 6) | overplotting; a group-level reversal (Simpson) is flagged when colour changes the sign of r |
| **Deviation** — start → end, actual vs plan | ordered dimension + signed increments; or actual & baseline measures | `waterfall`; `bar(paired)`; `kpi` (delta) | — | `waterfall` only for additive, ordered steps |
| **Flow / conversion** | ordered stage dimension, monotone non-increasing measure | `funnel` | sankey (T3, ECharts-native) | order must be meaningful |
| **Profile** — many attributes of few entities | 3–8 comparable-scale measures, ≤5 entities | `radar` | parallel coordinates (high-dim) | comparable scales or normalise |
| **Summary** | any dataset, headline measures | `kpi` (mini bars/dashes/lollipop); `RankedList` | — | the default first card for any dataset |
| **Pattern** — a matrix of two dimensions | dimension × dimension × measure | `heatmap` (pivot, numbers when ≤12×12, grid) | calendar / contribution heatmap (T2), missingness matrix (T2) | cap cells (§3.6) |
| **Geo** (reserved) | a `geo` role detected | none | choropleth, scatter-geo (T3) | not built; the role is detected so the UI can say "map not available yet" |

Also missing and worth recording: small-multiples as a generic facet (only `pie` has `panel_column`), and a
`FORECAST` intent that should fire after the PREDICT stage (`forecast_charts.py` exists but is outside the
recommender).

### 3.6 RenderPlan: choosing the stack and the data strategy for *this* dataset

A pure function `render_plan(chart, spec, fingerprint, row_count, interactive) → RenderPlan{renderer, strategy,
reason}`, computed at render time (so it adapts when the data changes) and returned in the render response; never stored
on the chart. The rule that matters: **reduce, do not sample.** Aggregating charts get an exact reduction pushed down to
DuckDB over the Parquet frame; row-level charts get an honest uniform sample or a density reduction.

| Chart family | ≤ 5k rows | 5k – 200k | > 200k |
|---|---|---|---|
| `bar`, `pie`, `treemap`, `kpi`, `funnel`, `waterfall`, pivot `heatmap` | draw as is | **exact group-by in DuckDB** (rows → one per category; top-N + Other beyond 15; pivot cells capped) | same: the reduced frame is the same size at any n |
| `histogram`, `box_plot` | as is | **exact** binning / quantiles in DuckDB | same |
| `line`, `candlestick` | as is | server-side LTTB/M4 reduction to ≤5k points (extends today's `plotly_resampler`) | same |
| `scatter`, `bubble` | ECharts canvas | ECharts canvas, `large` mode | 2-D density bins + outlier points (CI.0 §6.1: ECharts needs `large: true` always; above 200k the payload, 39 MB at 1M, is the limit, not drawing) |

Mechanics (**rewritten by the review, §9.3; the sentences below describe the superseded Plotly-only version**): a per-chart **reducer** turns `(chart_type, spec, parquet)` into a smaller frame the *unchanged*
`BaseChart.build` turns into the same figure. This is checked by an **equivalence test**: for bar/pie/histogram/box/
treemap/heatmap, `build(full_frame)` and `build(reduce(full_frame))` give identical figure JSON on datasets up to 200k
rows. Non-decomposable aggregates (median, quantiles) use DuckDB's exact `median`/`quantile_cont`, not an average of
partial results. Where only a sample is possible (a scatter), the response says so (`sampled`, `rows_used`,
`rows_total` already exist) and the UI keeps showing it. `render_max_rows` (5,000) and `render_max_figure_bytes`
(2 MiB) stay as the outer bounds. The thresholds are config keys (the three-place rule in CLAUDE.md).

**As built (CI.4a, 2026-11-30).** `uadas_core/visualization/render_plan.py`: `render_plan(chart_type, fit, spec, row_count,
max_rows) -> RenderPlan{renderer, strategy, reason}` (strategies `as_is | reduce | sample`, reasons a closed enum:
`within_limit | exact_reduction | count_mode | row_level`), `reduction_for(chart_type, spec) -> GroupReduction | None`, and
`apply_reduction`, the pandas reference (group by the keys with `dropna=False, observed=True`, sum with `min_count=1`, categorical
dtypes kept; a treemap's negative refused first with the builder's own message; a frame the builder would refuse anyway, a missing
or non-numeric column, returned unchanged). `REDUCER_VERSION = 1`. Reduces exactly the sum modes of bar (plain, stacked, grouped,
paired), pie (plain, panels), treemap and pivot heatmap (decision 5). Proved by a Hypothesis equivalence test
(`tests/visualization/test_render_plan.py`, 150 examples over the 8 shapes: missing keys and values, negatives, 20 categories so
the top-14 + Other fold runs, date and categorical keys): the unchanged builder gives the identical figure, or the identical
refusal, from the reduced frame. Values are drawn as multiples of 1/4 so sums are exact; on arbitrary floats, pre-summing changes
the last bits and can swap two bars of equal height. Not built here: the executor, job and cache (4b), the API response (4c).
Pre-existing, not changed: the bar, pie and treemap builders group a categorical column with pandas' deprecated
`observed=False` default (unused levels appear as zero); the equivalence holds both before and after pandas 3 flips it, because
the reduced frame keeps the same dtype.

**As built (CI.4b, 2026-12-01).** `apps/api/uadas_api/stages/reduce.py`: `reduce_parquet` streams the stored frame in record
batches, renames the columns `c0..cN`, groups each batch with pyarrow (`sum`, `min_count=1`, NaN made null first because pandas
skips it), compacts the partials past 400k rows, and hands the small merged frame to the core's `apply_reduction`, so ordering
and dtypes match the reference by construction (the file's pandas metadata, cut to the kept columns and without its index,
restores nullable and string dtypes). Closed outcomes: `reduced`, `not_reducible` (missing or repeated column, a value that is
not an integer or a float, a nested or ungroupable key), `negative_values` (a treemap), `too_many_groups` (over 100,000). Job
kind `reduce_chart` (jobs migration `0004`, pinned; capability `read`, so a viewer starts it and the project's organization,
which owns the dataset, is billed): the object goes to `<org>/datasets/<id>/reductions/j<attempt>-<job>.parquet` (deleted with
the dataset; earlier attempts' keys retired; `on_abandon` queues every attempt's key) and the result holds ids, the key, its
SHA-256 and the row count only. The cache is the job row: `request_reduction` looks up `rd:<dataset hex>:<sha16 of keys, value,
non_negative>:v<REDUCER_VERSION>` (a bar and a pie over the same columns share it), retries a failed or cancelled job once as
`...:r1`, and answers `ready | pending | unavailable` with a closed reason (`over_quota`, `forbidden`, `failed`, or the outcome);
`load_reduced` reads the frame back with its SHA-256 verified. Storage reconciliation counts a succeeded reduction's key as
owned. Proved by `apps/api/tests/test_stages_reduce.py` (28 tests; a Hypothesis parity property over 5 chart shapes with random
row groups and batch sizes, exact against `apply_reduction` of the stored frame; end to end, the unchanged bar builder draws the
same figure from the stored reduction as from the whole stored frame). Not built here: the render serving it (4c).

**As built (CI.4c, 2026-12-02).** `apps/api/uadas_api/web/charts.py`: `charts_render` computes `render_plan` per call (never
stored) and returns it as `plan {renderer, strategy, reason}`. A `reduce` plan asks `request_reduction` (so a viewer's render
starts the job, billed to the dataset's organization); `ready` draws the stored frame with the unchanged builder (`rows_used ==
rows_total`, `sampled: false`), while `pending` and `unavailable` draw today's first-rows sample, labelled by `reduction` and the
closed `reduction_reason`, with `reduction_job_id` for the client to follow. A stored frame that cannot be read back answers
`unavailable`/`failed` and still draws the sample; the request itself never reads more than `render_max_rows` rows. One new
`ApiConfig` key, `reduce_max_groups` (100,000; `stages/reduce.MAX_GROUPS` is its default and the job reads the configured value).
`renderer` is the plan's preference; the payload stays the Plotly `figure` until CI.8 serves options. `openapi.json` and
`apps/web/src/api/schema.d.ts` regenerated (additive fields only). Proved by `apps/api/tests/test_web_resources.py`: pending, then
ready with the figure identical to the as-is render of the whole dataset, then the unreadable-object fallback, over quota, and a
row-level scatter that starts no job.

### 3.7 Renderers and adapters

A closed registry on the client, in preference order: `renderers = { echarts, plotly, d3, component }` (`component` = the HTML pieces such as
`RankedList`, KPI, log pane). A chart's `ChartFit.renderers` lists what can draw it; `render_plan` picks one; the
client follows the plan and **never** picks a renderer from user input.

- **ECharts is the core renderer**, the default for every chart it can draw at golden parity. It is ported chart by chart (CI.8 waves); until a chart's wave passes its golden, that chart keeps rendering in Plotly.
- **How ECharts gets its data:** a lazy-loaded chunk, so the initial bundle does not grow. Python keeps
  owning data shaping: every `BaseChart` subclass gains `build_option(df, **spec) -> dict` returning a plain
  ECharts option as JSON (`build` and its Plotly `Figure` stay as the second renderer's builder; both call one shared shaping step so they cannot disagree on a number; no new import enters
  the core). The ECharts theme is **generated from the same design tokens** (`scripts/build_design_tokens.py` already
  emits `plotly-template.json`) so a chart looks the same in either. The 34 goldens are the parity oracle. CLAUDE.md's `BaseChart` line ("charts return Plotly `Figure` objects directly") and the `add-extension` / `dataviz-development` skills change in the same step (CI.8a).
- **Plotly is the second renderer:** it draws what ECharts cannot at parity (the CI.0 audit lists them), stays live for every chart not yet ported, and is the failure ladder: an ECharts load or render error falls back to the Plotly rendering of the same reduced data.
- **D3 is the third:** only for charts neither library draws (Tier 3: skew-T/hodograph, Hilbert map, pictograms). Its slot in the registry is added when the first such chart is scheduled (CI.10); nothing is built for it before.

**As built (CI.8a, 2026-11-01).** The ECharts foundation, with **no chart ported yet** (the waves 8b-8e do that) and the API
untouched (CI.4 changes `ChartRenderOut`). Core: `visualization/base_option_builder.py` (`BaseOptionBuilder`, `validate_option`,
`fmt`, `FORMATTER_NAMES`), `ChartRegistration.option_builder` (on the registration, not on `ChartFit`: it is a builder class, and
`register_chart` refuses a fit listing `echarts` without one and the reverse), and `assets/design-tokens/echarts-theme.json`,
generated from the same tokens as the Plotly template (`build_design_tokens.py`, covered by `--check` and a parity test). Web
(`apps/web/src/charts/`): `echarts-bundle.ts` (the lazy chunk), `echarts.ts` (loader), `formatters.ts` (named formatters and
`reviveOption`), `EChartsChart.tsx`, `optionData.ts` (summary and data table from the option), `ChartView.tsx` (the closed renderer
union `echarts | plotly`, matched exhaustively, and the fallback ladder), and a dev fixture, `foundation.ts`, shown at
`/charts.html?only=foundation`. `component` and `d3` are not renderers yet: each joins with its first consumer (CI.8e, CI.10).

- **Budget (CI.8a gate), measured on a production build:** the ECharts chunk is **254 KB gzip** (budget 300; CI.0 estimated 295 for
  the same import set), it is in no page's static import closure, and the initial loads did not change (index 127 KB, gallery 82 KB).
  `pnpm check:bundle` (a CI `web` step) proves it from the Vite manifest **and** from the source maps of the initial chunks (a manifest
  check alone passes if some module imports `echarts` statically), and requires its detector to find ECharts in the lazy chunk.
- **The option is a trust boundary** (tenant data goes to the browser). `validate_option` allows plain JSON only, named `$fmt` formatters,
  bounded depth, nodes, strings and integers, and refuses the sinks an independent security review found in ECharts 6.1: a string `link`
  / `sublink` / `target` (`window.open` runs `javascript:`), `image` / `icon` / `src` / `url` / `extraCssText`, an `image://` symbol, and a
  `$fmt` as `tooltip.formatter` (its result is set as HTML; `valueFormatter` is encoded by ECharts and allowed). It is a **denylist of
  known sinks**, not an allowlist of ECharts' vocabulary; the client's `reviveOption` repeats the checks. Errors name a path and a type,
  never a value, and a path shows a key only when it is in a fixed vocabulary.
- **Fallback ladder:** ECharts failing to load or an option the reviver refuses falls back to the Plotly figure of the same data (if the
  payload carries one) or a plain message, and the data table stays available either way. A chunk that failed to load is *final for the
  page* (a browser remembers a failed module and rejects the next `import()` without a request, measured), so reload is the recovery.
  Failure is announced through one polite status region that is always mounted; nothing is `role="alert"`.
- **Text alternative:** the canvas host is `role="img"` named with the label and the summary; the values are a native `<details>` data
  table built from the option (first 100 rows, a missing value read as "missing", a number's float noise removed). Known gaps, the same
  as the Plotly chart's: the legend click and the hover tooltip have no keyboard equivalent, the table's scroll region is always a tab
  stop, and **axe has not run** (the CDN is blocked in this environment); CI.6 ran it (§5, "As built (CI.6)").
- **Verification:** 11 Playwright tests (a golden of the themed fixture; one canvas; no merge when a chart is re-drawn with fewer
  series; the lazy load; both halves of the fallback ladder; the formatters and the reviver, for the right reason; a 300,000-point table)
  in the pinned container, with the 34 existing goldens untouched. Python: 45 option-contract tests, the registry rule, the theme parity.

**As built (CI.8b part 1, 2026-12-14): the serving path and the plain line.** `charts_render` builds the option next to the
figure when the plan prefers ECharts (`_option` in `apps/api/uadas_api/web/charts.py`): `ChartRenderOut.option`, present exactly
when `plan.renderer` is `echarts`. `plan.renderer` is now the renderer the response is *for*: a builder that refuses the spec, an
option `validate_option` refuses, or one over `render_max_figure_bytes` is answered `plotly` with the figure (the class of the
failure is logged, never its message). The figure is always served, so the client's fallback ladder has it. Core: the line's
shaping step `_shape_line` (validation, x, titles) is shared by `LineChart.build` and the new `LineOptionBuilder`; `axis_values` /
`number_values` (`base_option_builder.py`) turn columns into plain JSON (a missing or non-finite number is `null`, a datetime ISO
text on a `time` axis). The line's fit is `(echarts, plotly)`; its `area` and dual-axis variants are refused by the builder and
so drawn by Plotly until their goldens pass. Siblings, not a `build_option` on every `BaseChart` (the bullet above predates
CI.8a's choice). Proved by `tests/visualization/test_line_option.py` (the option draws exactly the figure's points) and
`apps/api/tests/test_web_resources.py` (served; four faults fall back with nothing of the data in the log).

**As built (CI.8b part 2, 2026-12-15): area and dual-axis options.** `LineOptionBuilder` now draws all three looks of the line.
The area's end dot is a `symbolSize` on one data item (picked by the figure's own `_end_dot_sizes`), the series size 0, with
`showAllSymbol` and `clip: false`; the dual axis is a `yAxis` pair, the right one without a split line, named series and a
legend. Both proved point-for-point against the figure in `test_line_option.py`.

**As built (CI.8b part 3, 2026-12-15): the gallery emits options; the line's three ECharts goldens.** `build_chart_gallery.py`
writes `options` (every draw whose chart has a builder, checked by `validate_option`) beside `charts`; the gallery draws each in
its own `<name>, ECharts` box through `ChartView` with the figure as fallback, and `charts.golden.spec.ts` takes
`<name>.echarts.png` of it (line, line_area, line_dual_axis; the Plotly baselines are unchanged, 48/48 in the container).
Found by looking at them: the theme puts title and legend both top-left, so the dual axis puts its legend at `top: 28`; any
later titled chart with a legend needs the same (or a theme change).

**As built (CI.8b part 4, 2026-12-15): the candlestick; 8b complete.** `CandlestickOptionBuilder` (`advanced_charts.py`), sharing
`_check_candles` with the figure: points are `[x, open, close, low, high]` (ECharts' OCLH, not Plotly's OHLC) with an `encode`, a
`scale` price axis, and the volume as a second grid at a quarter of the height with the axis pointer linked. Proved candle by
candle against the figure's trace (`test_candlestick_option.py`); two goldens (`candlestick`, `candlestick_price_only`), 50/50
in the container. Wave 8b's charts (line in three looks, candlestick) are ECharts-first.

**As built (CI.8c, 2026-12-17): bar and pie on ECharts.** `BarOptionBuilder` and `PieOptionBuilder` (`categorical_charts.py`)
draw every look of both charts: plain, stacked, stacked with an incomplete bucket, grouped and paired bars; pie, donut and pie
grid. Each chart's Plotly figure and option come from one shaping step (`_shape_bar` / `_shape_pie`, frozen `_BarShape` /
`_PieShape`), and the gallery's Plotly figures came out byte-identical after the refactor. The grouped bars' fill patterns and
the incomplete bucket's hatch are ECharts decals, which draw only with `aria.decal.show`, so `validate_option` now allows that
flag when every series sets its own `itemStyle.decal` (a plain one sets `{"symbol": "none"}`: ECharts 6.1 crashes on the string `"none"`); the CI.0 trap (a default decal on a series
that set none) stays refused. The donut's total and the grid's panel labels are extra `title` entries, so `charts_render`
now puts a chart's own title in the first entry when `title` is a list. The incomplete hatch colour (`#707073`, the axis line
token, now `COLOR_AXIS`) and the decal ink are fixed in the core, not read from the theme. Known gap: the Absolute|Percentage and Linear|Log chips
are Plotly skin controls, so a stacked bar drawn by ECharts has none yet. Proved by `tests/visualization/test_bar_pie_option.py`
(every bar, slice and panel against the figure, the decal rule) and an API test of a titled donut.

**As built (CI.8d, 2026-12-17): scatter, bubble, heatmap, histogram and box plot on ECharts.** Each has a sibling builder
fed by the same shaping step as its figure (`_scatter_inputs`, `_shape_bubble`, `_shape_heatmap`, `_shape_histogram`,
`_shape_box`). The histogram and box plot are now computed in the core for both renderers (`np.histogram` with `"auto"` bins,
capped at 200, and an overflow-safe range; Tukey 1.5 x IQR whiskers), so their Plotly figures are a `go.Bar` and a precomputed
`go.Box` and their two Plotly goldens changed. Scatter and bubble series set `large: true`; a bubble's `symbolSize` is the
diameter Plotly's area `sizeref` gives. The correlation heatmap uses the diverging scale, a pivot heatmap the theme's
sequential one. Colours the options set themselves (`COLOR_TEXT`, `COLOR_SERIES`, `COLOR_AXIS`, `COLOR_BACKGROUND`,
`DIVERGING` in `base_option_builder.py`; not `TOKEN_*`, which bandit reads as passwords) are checked against both generated
themes by a test. The client data table unwraps `{value: [...]}` items (bubbles). The ECharts golden's one-instance check now
counts canvas containers, since a heatmap with a visual map draws three canvases in one instance. Known gap: a visual map
shows no min/max text yet. Proved by `tests/visualization/test_distribution_relationship_option.py`.

**As built (CI.8e part a, 2026-12-17): treemap, radar, waterfall and funnel on ECharts.** Their checks are shared with the
figures (`_shape_treemap`, `_check_radar`, `_check_funnel`). The treemap nests the figure's leaves with each parent the sum of
its children; the regions take the theme palette and their children inherit it (`levels[1].color = []`: without it ECharts
cycles the palette over the leaves). The radar gives every axis one shared min/max, as Plotly's single radial axis does. The
waterfall is the CI.0 recipe: a transparent base plus increase and decrease, each split into a positive and a negative piece so
a step crossing zero draws (`_waterfall_pieces`); the base is `silent` and the step table rides in a `dataset`
(`[step, change, running total]`) that the client data table now prefers, and a summary counts series by name, leaving silent
ones out. Increase/decrease colours are `COLOR_INCREASE`/`COLOR_DECREASE`, tested against the Plotly template. The funnel keeps
row order (`sort: "none"`) and labels each stage `"{b}  {c}"`. The client table also reads radar items and flattens treemap
paths. Known gaps: no waterfall connector lines; the funnel is ECharts' trapezoid, not Plotly's centred bars. A golden whose
change is under the 0.2 % pixel threshold is not rewritten by `--update-snapshots`: delete it first. KPI stays on Plotly until
part b. Proved by `tests/visualization/test_hierarchy_flow_option.py` and the `foundation.spec.ts` table shapes.

**As built (CI.8e part b, 2026-12-17): the KPI card on the `component` renderer.** `Renderer.COMPONENT` joins the closed set;
the KPI's fit is `(component, plotly)`. Its builder, `KpiCardBuilder`, fills the same `option_builder` slot and returns plain
props (`kind`, `title`, `label`, `period`, `value`, `previous`, `decimals`, `variant`, `points` as `[label, value|null]`)
from `_shape_kpi`, the shaping the figure also uses, and `charts_render` serves them in the same `option` field, checked by
the same `validate_option` and size bound: the API contract changed only by the new enum value. `register_chart` refuses a fit
listing both builder renderers. The client parses the props closed-world (`kpiProps.ts` `parseKpi`; anything else falls back
to the figure with the fixed note) and draws `KpiCard.tsx`: the number and its arrowed delta as text (direction spoken, not
colour alone), an SVG mini chart (line with an end dot, bars, a dash pattern, lollipop) labelled with its span, and the data
table. Proved by `tests/visualization/test_kpi_card.py`, an API render test, a refusal e2e and four `<name>.component.png`
goldens. CI.8 is complete.

### 3.8 The validated spec: three gates

1. **Schema** (Ninja/Pydantic): shape, enums, size caps. Exists.
2. **Registry** (`_check_spec`): chart type, allowed/required fields, list-vs-scalar shape. Exists.
3. **Dataset** (new): every referenced column exists in this dataset; its role is compatible with the slot; cardinality
   and `min_rows` hold; the `variant` literal is in the allowed set. Fails with a closed, specific code, not the
   generic "could not be built".

A `ChartSpec` accepted from a recommendation is created through the same three gates. The recommendation's provenance
(fingerprint hash, recommender version, terms) is stored on the recommendation set, not in `ChartSpec.spec`, which stays
exactly the builder's parameters (backward compatible; no change to the existing field-set check).

**As built (CI.5a, 2026-12-15): the core half of CI.5.** CI.5 is split like CI.4: **5a** core (this), **5b** the
`RecommendationSet` model, the `recommend_charts` job and the ingest/stage hooks, **5c** routes, SSE, accept, OpenAPI.
- Gate 3 is `check_spec_fit(chart, params, fingerprint) -> SpecIssue | None` (`chart_candidates.py`), a closed `SpecProblem`
  plus the builder parameter it concerns, never a value. It reads the variant from the spec (literals, or a slot only that
  variant has; of several, the one covering most parameters) and checks rows, presence, count, usability, role and levels per
  slot. It judges a *chosen* spec, so it refuses only what the fingerprint **proves** wrong: a sample holding a negative value
  breaks a non-negative need, a repeated value breaks a unique slot only on an exact fingerprint, and name hints are not rules.
  Invariant, tested over all 29 gold cases: every candidate the recommender can make passes it.
- The selection: `generate_candidates` / `recommend_from_fingerprint` take `focus` (column names). Only candidates that bind a
  selected column are kept, the selected columns go first in each slot so the per-slot cap cannot hide them, and the filter
  runs before the per-variant cap. Scoring is unchanged and `None` is byte-identical to before, so `RECOMMENDER_VERSION` stays 1.
  A goal (free text) is CI.7's; without the AI layer the selection is the narrowing.
- `DataFingerprint.from_dict` reads a stored fingerprint back (equal, same hash, same ranking), refusing another
  `FINGERPRINT_VERSION` and any missing, unknown or out-of-enum field with a `ValueError` that quotes nothing; the caller
  fingerprints again; it also checks every type and closed value (a stored row is data). One column in two slots is `repeated_column`, an empty value is an absent parameter, and a selected column also survives the cap of a hierarchy slot. Proved by `tests/visualization/test_spec_fit.py` (56).

**As built (CI.5b, 2026-12-15): the stored set and its job.** `RecommendationSet` (workspaces migration `0005`, pinned): one
row per dataset and `(fingerprint_version, recommender_version)`, holding the fingerprint (for CI.5c's synchronous re-rank of
a selection), the fingerprint hash, up to 12 suggestions as plain JSON and the job id; it **cascades** with its dataset (a
cache naming columns that no longer exist), unlike charts. Job kind `recommend_charts` (jobs migration `0005`, pinned;
capability `read`, billed to the organization like a reduction), handler `uadas_api/stages/recommend.py`: one streamed
fingerprint pass (30 s budget, partial rather than failed), the unchanged recommender, gate 3 as a backstop, and the row
written in the job's fenced commit (a superseded worker writes nothing). The trigger (§9.5): `request_recommendations` runs
inside ingest's commit and the cleaning stage's commit, in a savepoint, keyed `rc:<dataset>:f<v>:r<v>` (a version bump queues a
new job), one retry as `:x1`; quota, membership, a deleted user or a key clash queue nothing and never fail the dataset. The
follow-up job id is in the ingest and stage job results (`recommend_job_id`); the web routes expose it in 5c. No goal key:
the free-text goal is CI.7's. Proved by `apps/api/tests/test_stages_recommend.py` plus assertions in `test_ingest.py` and
`test_web_stages.py`; OpenAPI unchanged. Ingest imports the hook inside its commit, not at module load: the recommender reaches
`readers.type_inference` through the fingerprint, and `test_sandbox_boundary.py` holds the ingest module to loading no reader module.

**As built (CI.5c, 2026-12-15): the routes; CI.5 complete.** `apps/api/uadas_api/web/recommendations.py`, under
`.../datasets/{dataset_id}/recommendations`: `GET` (viewer) is read-only and answers `ready` (the stored suggestions),
`pending` (with `job_id`), `unavailable` (the job and its retry failed, or it could not be queued) or `missing` (a dataset from
before CI.5); a GET never starts work, so a cross-site link cannot spend job time. `POST` (viewer, capability `read`) starts the
job. `POST .../select` (viewer, `render` throttle) ranks the stored fingerprint again for 1-50 columns, synchronously, never
reading the data. `POST .../accept` (editor) runs gate 2 (`charts._check_spec`) and gate 3 against the stored fingerprint, a
`422` with one fixed sentence per `SpecProblem`, and saves the `ChartSpec` bound to the path's dataset with `spec` exactly the
builder's parameters. The "SSE event" is the existing job-event stream: the shelf follows `job_id` on `.../jobs/{id}/events`
(closed fields only); no new stream route. Gate 3 runs only on accept: `charts_create` of a hand-made spec is unchanged (a
dataset may have no stored fingerprint, and a stricter manual save would be a behaviour change of its own). `openapi.json` and
`apps/web/src/api/schema.d.ts` regenerated (four operations); the IDOR walk covers them (two body builders added). Proved by
`apps/api/tests/test_web_recommendations.py`, including a real-ASGI stream of the job to `succeeded`. Measured: a select over a fingerprint at the 1,000-column
ceiling (`stages/fingerprint.MAX_COLUMNS`) takes 0.44 s, over the 200 ms target (110 ms at 200 columns); it is bounded by that
ceiling and throttled, and is left for CI.9's load test rather than capped now. A start that loses a creation race answers with
the job that won it.

### 3.9 The AI layer (bounded, optional, off by default until it earns its place)

| Job | Input (never rows) | Output | Why it cannot hallucinate |
|---|---|---|---|
| Goal → intent | goal text; column names + roles + cardinality classes | `{intent, focus_columns[]}` | JSON against a closed schema; every column must exist in the fingerprint; invalid → ignored, deterministic path used |
| Re-rank | the top-8 candidates with their terms; the goal | an ordering of those candidate ids + one sentence each | any id outside the candidate set is discarded |
| Narrate | a list of computed facts `{id, value, template}` | prose that cites fact ids | every number must string-match its fact, else fall back to the template text |

Constraints: a provider call goes through `BaseLLMProvider` and the existing assistant plumbing; the assistant only
*proposes* (SSE, no `AssistantService` import in the route); an org-level switch disables it; column names are the only
tenant text sent and the redaction policy for them is a decision (§6). **It ships only if the gold-set evaluation shows
top-3 hit rate above the deterministic baseline with zero invalid suggestions**; otherwise it stays off.

### 3.10 Automatic trigger, caching, invalidation

- On ingest-complete the system enqueues one job through `jobs.queue.enqueue` (never Celery directly): fingerprint,
  then stages 2–5, result stored as a `RecommendationSet` keyed
  `(dataset_id, fingerprint_version, recommender_version, goal_key)`. Worker writes are fenced by attempt number
  (`services._running`), the task message carries only a job id, and the worker re-checks ownership (CLAUDE.md).
- Completion fires the existing SSE job-event stream; the shelf updates without polling. SSE frames use `web/sse.py`
  closed fields only.
- **Invalidation is free once a hook exists (§9.5: cleaning has none today):** datasets are immutable (the non-mutating `Dataset` rule), so a cleaning step yields a new
  dataset and a new fingerprint. A cached set goes stale only when `recommender_version` changes.
- A change of goal or column selection is a cheap synchronous call over the cached fingerprint (target ≤200 ms), not a
  new job.
- **Superseded by §9.5 (a dedicated job handler, not a core tool).** Original proposal: expose the recommender as a core tool in `uadas_core/ai/tool_registry.py` under the
  VISUALIZE stage and add its `stages/catalog.py` entry, so the job runner, the stage UI and the assistant all reach it
  by the one existing route. *To confirm with `architect` at CI.5.*

## 4. Ruggedness

**Gold set (built in CI.0, the thing everything is measured against).** ≥25 *synthetic, seeded, committed* datasets
(no third-party licensing, no tenant data) covering: regular and irregular time series, OHLC prices, seasonal sales
(date × region × product), survey Likert scales, high-cardinality IDs, wide numeric, hierarchical categories, signed
increments, funnel stages, a Simpson's-paradox pair, near-empty, one row, zero rows, 1M rows. Each carries an
*acceptable set* of charts (not a single answer) for the top-3, and a forbidden set.

| Failure | Behaviour | Proof |
|---|---|---|
| LLM down / slow / invalid output | deterministic result, flag `ai: unavailable` | provider-fault test |
| Fingerprint timeout / sample too small | partial fingerprint, lower confidence, fewer suggestions, never an error | fuzz + timeout test |
| Adversarial data: NaN, ±inf, all-null, mixed types, constant, 10k columns, absurd names | no crash, no invalid suggestion | Hypothesis property tests (add the dependency if absent) |
| A candidate that cannot be built | cannot appear: hard constraints + dataset gate | invariant: every suggestion passes gate 3 on its own dataset |
| Reducer disagrees with the full build | blocked in CI | equivalence test (§3.6) |
| Renderer fails in the browser | Plotly fallback on the same data | Playwright fault injection |
| Tenant data in a log, prompt, or another tenant's cache | impossible by construction | redaction test over logs and captured prompts; IDOR walk (`tests/test_web_idor.py`) covers the new routes |
| Non-determinism | none | same input twice → byte-identical set |

**Budgets, enforced in CI** (starting values for CI.0 to confirm): fingerprint ≤2 s for 1M rows (Parquet footer +
bounded sample); recommend from a cached fingerprint ≤200 ms; reduced render ≤1 s at 1M rows; initial JS bundle growth
0 KB (ECharts lazy).

**Quality bar.** Top-3 contains an acceptable chart on ≥90 % of gold-set datasets; **0** invalid suggestions; ≥3
distinct chart types in the top 5 whenever ≥3 valid exist.

## 5. Build sequence

Each step is one milestone: complete and integrated, with its own verification, not a stub. The per-commit gate
(`pytest` + `bandit`) and the single per-commit `code-reviewer` of RESOURCE_ORCHESTRATION §1.5 apply to every step.
**As built (CI.6, 2026-12-15): the Suggested shelf.** `apps/web/src/workbench/views/SuggestedView.tsx` fills the Chart tab of the
Visualize area (it was an empty hint), with hooks in `apps/web/src/api/queries.ts`. It reads the stored set (a `missing` set is
started by POST), and while it is `pending` follows the job's event stream (`useJobEnd`, `.../jobs/{id}/events`: only `status` is
read, the set is re-read once on the terminal event); a 10 s poll is only the fallback for a stream that cannot connect, and an
error stops it. A drawn chart whose reduction is pending follows `reduction_job_id` the same way (a 15 s fallback poll: renders share
the `render` budget with `/select`). Each card
is text, not a thumbnail: the chart and its columns (a heading), the recommender's reason, and the score with its terms in words
behind a closed `<details>` (the score is 0-10, each term 0-1; the web workbench has no expertise levels yet, so the disclosure is
closed for everyone, as the desktop shell kept "how it was calculated" closed for most levels). A viewer gets no "Add chart" (accept
needs the editor role), a refused accept is shown in the shelf, and the Add button is `aria-disabled` so focus stays on it. "Suggest for <column>" uses the selected column through `/select`;
"Add chart" sends the suggestion back unchanged (`spec` = its `params`, the server runs gates 2 and 3) and draws the saved chart
above the shelf through `ChartView`'s ladder (the render route's option, with its figure as the fallback). The column focus and
the drawn chart live in the query cache under the tenant's scope (`useShelf`), not in the view, which unmounts when its tab is hidden.
Two always-mounted polite status lines: where the shelf stands (derived) and the outcome of an action. Proved by `apps/web/e2e/suggested.spec.ts` in the pinned container
against a mocked API (the Vite server runs without Django; each route's server side has its own tests): upload → pending → the
stream ends → three cards → the terms disclosure → accept (the body asserted) → the ECharts canvas; the column focus and back; the
chart and focus surviving a tab round-trip; a refused accept shown with focus kept; a viewer; a golden of the shelf
(`suggested-shelf`); 57 Playwright tests in all, the 50 before untouched. Reviewed by react-reviewer, typescript-reviewer and
a11y-architect; their findings are fixed except that the chrome's 2.5.8 item stays open (below). **axe ran** (`@axe-core/playwright` 4.14.1, pinned): no violation in the pane with every
WCAG 2.0-2.2 A/AA rule, and none in the rest of the window except `target-size`, which flags the chrome's View trigger and Open
file button: both carry decision 8's invisible 24 px `::after` hit area, which axe does not measure; 2.5.8 for the chrome stays
the open item of `plans/phase-4-design-reference.md`. `pnpm check:bundle`: index.html now imports `ChartView`, ECharts stays
lazy (initial load 136 KB gzip, the ECharts chunk 254 KB of 300).

**As built (CI.9, 2026-12-18): hardening and docs.** *9a, the switch:* `UADAS_CHART_SUGGESTIONS` (default on) sets
`ApiConfig.chart_suggestions`; off, `request_recommendations` queues nothing (ingest and derived stages), a job queued before the
switch fails with `conflict` and writes no set, GET/POST answer `state: disabled`, `/select` and `/accept` answer 409, and the shelf
says "Chart suggestions are turned off."; saved charts still render. *9b, load:* `scripts/loadtest/locustfile.py` (locust 2.48.0,
pinned in its own requirements file, not in requirements-dev) against the compose stack with `docker-compose.loadtest.yml`
(`settings.loadtest`: dev with the `render`/`preview` throttles lifted, so one shared account is not rate-limited); setup uploads a
2k and a 1M-row CSV and waits for ingest, the set and the 1M bar's reduction; it fails on any failed request or a p95 over the §4
budgets (`/select` 200 ms, reduced 1M render 1 s). Measured on one 8-core laptop: the image's single gunicorn process (8 threads)
passes at 5 users (p95 86 / 180 ms) and queues at 20 (`/select` p95 430 ms); `GUNICORN_CMD_ARGS="--workers 4"` passes at 20 (65 /
130 ms, 0 failures in 3,287 requests); setup took 27 s to ingest 1M rows, 1.2 s for its set (the fingerprint within its 2 s
budget, job pickup included) and 0.9 s for its reduction. The first request per route on a fresh process takes about 2 s. Sizing
the production worker count is a deployment decision (Phase 6), not code. *9c, chaos:* two gallery fixture faults that pass the
client checks but make ECharts throw while drawing (`decal: "none"`; a `sankey` series the bundle does not register, which ECharts
only logs and then fails on with a `TypeError`), and the ECharts chunk aborted under the real workbench; each falls back to the
Plotly figure with the fallback note and no page error, the cause pinned by the renderer's warning. Server-side builder faults were
already covered (`test_web_resources.py`). **The LLM half of "chaos on LLM and renderer" and the §4 row "LLM down" wait for CI.7**:
nothing in the built path calls a model. *9d, docs:* `docs/manual/visualize/auto-suggest.md` (anchor `visualize/auto-suggest`, linked
from the index and Create a Chart), `docs/ROADMAP.md` and this plan. §4 rows: CI.9 proves the renderer row (9c) and the
request budgets (9b); the other rows were proved at their own steps (see their "As built" paragraphs) and were not re-audited here.

Ordering: CI.0 → (CI.1 ∥ CI.2 ∥ CI.8a) → (CI.3 ∥ CI.4) → CI.5 → CI.6; CI.8's port waves follow CI.8a and run alongside CI.3–CI.6, each gated by golden parity; CI.7 starts after CI.3; CI.9 last; CI.10 post-launch.

| Step | Output | Verification gate | Resources |
|---|---|---|---|
| **CI.0 Ground truth and spike** (throwaway, no product code) | gold set + expected charts; the current recommender scored on it (baseline); benchmark Plotly SVG / `scattergl` / ECharts large-mode at 10k, 100k, 1M points and a 50k-node treemap, plus DuckDB reduce vs pandas sample; fingerprint cost on 1M rows; `plans/phase-4-ci0-findings.md`. **Output of the audit: for each of the 14 types, their variants and the Tier-1 charts, whether ECharts draws it at golden parity (hatched bars, end-dot area, candlestick + volume, dual axis, waterfall, KPI minis, treemap, radar, funnel); what it cannot stays Plotly. Also decided here: the DuckDB security posture (§9.2). Polars stays out unless the pandas fingerprint misses budget.** | numbers in the findings doc, reproducible by one script | `superpowers:brainstorming` outcome, `performance-analyzer`, `ecc:architect` (opus, one pass), context7 for ECharts/DuckDB facts |
| **CI.1 Fingerprint** | `DataFingerprint` + builder in `uadas_core/analysis/`; DuckDB-backed footer/approx stats in the API layer; version field | property + fuzz tests; fingerprint within budget; `lint-imports` (check `.importlinter` layering before placing); add the package to the mypy list | `lean-build`, `ecc:python-reviewer`, `performance-analyzer` |
| **CI.2 `ChartFit` on the registry** | declarations for all 14 types and their variants; both-direction consistency test | the test; manual's chart counts and AI tool schema unchanged | `add-extension`, `project-architecture`, `architect` |
| **CI.3 Recommender v2** | candidates + hard constraints + scoring terms + diversity + reasons; `recommend_charts` keeps its signature; weights tuned on the gold set | gold-set quality bar (§4); determinism; `test_chart_recommender.py` and `GuidanceService` tests unchanged | `tdd-guide`, `python-reviewer` |
| **CI.4 RenderPlan and reducers** | `render_plan`, DuckDB reducers per chart family, LTTB/M4, config keys (3-place rule), `charts_render` applies the plan and returns it | **equivalence test**; budgets; existing 2,125 API tests stay green | `performance-analyzer`, `security-reviewer` (does DuckDB over our own Parquet cross the sandbox boundary? answer before coding) |
| **CI.5 API + automatic trigger** | `RecommendationSet` model + migration `0005` (add it to the pinned list in `apps/api/tests/test_migrations.py`); routes (`member()` first, `project_of`/`in_project`, `operation_id`, `responses`); ingest-complete enqueue; SSE event; gate 3; regenerate `openapi.json` | IDOR walk; OpenAPI drift check; fenced-write test; a real-ASGI streaming test (`test_web_streaming` style) | `contract-first`, `migration`, `django-reviewer`, `database-reviewer`, `security-reviewer` |
| **CI.6 "Suggested" shelf** (the only UI change) | shelf in the Visualize area from existing card/list components, reason + score terms behind the existing expertise-level disclosure, "suggest for this selection"; accept → `ChartSpec` | Playwright E2E: upload → suggestions appear → accept → chart renders; golden for the shelf; a11y checked (axe was **not** run for 7.10–7.14, so this step runs it or says it did not) | `react-reviewer`, `typescript-reviewer`, `a11y-architect`, `e2e-runner`, `impeccable` only as reviewer |
| **CI.7 AI layer** | the three bounded jobs of §3.9, org switch, provider-fault handling, eval harness | gold-set top-3 beats baseline with 0 invalid, else left off | `security-reviewer`, `mle-reviewer`, `mlflow:agent-evaluation` |
| **CI.8 ECharts core renderer** — 8a foundation, 8b–8e port waves | **8a:** renderer registry (`echarts`, `plotly`, `component`; `d3` reserved), lazy ECharts chunk, ECharts theme generated from the design tokens, the option-builder contract (§9.4), CLAUDE.md and skill updates, Plotly fallback ladder. **Waves:** 8b line/area/dual-axis/candlestick; 8c bar variants, pie/donut/pie grid; 8d scatter/bubble/heatmap/histogram/box; 8e treemap/radar/funnel/waterfall/KPI. A chart switches to ECharts only when its wave passes | each ported chart matches its golden (or a difference you signed off); bundle budget; fault-injection fallback; the 34 goldens stay green for charts still on Plotly | `typescript-reviewer`, `react-reviewer`, `e2e-runner`, `architect` (changes the `Base*` pattern), `a11y-architect` (canvas charts need text alternatives) |
| **CI.9 Hardening and docs** | load test on render/recommend, chaos on LLM and renderer, flag, manual page `docs/manual/visualize/auto-suggest.md` (anti-rot test applies), ROADMAP and this plan synced | all §4 rows green; `milestone-doc-sync` | `milestone-verification`, `milestone-doc-sync`, `doc-updater` |
| **CI.10 D3 renderer slot** (post-launch, only when a Tier-3 chart is scheduled) | `d3` entry in the registry, one custom chart (e.g. skew-T), its golden | a golden; D3 in its own lazy chunk | `typescript-reviewer`, `e2e-runner` |

**Fit with launch (agreed 2026-10-28).** ECharts is the core renderer, so CI.8's port waves are launch scope with CI.0–CI.6, the deterministic path that makes a coherent launch
feature; CI.7 (AI) and CI.10 (D3) come after. This reverses design decision 9 (Plotly template) and the ship plan's D9 ("Plotly-only path"), which I did not edit. I did not re-read
`plans/two-week-ship-plan.md` for this; check its D9 before committing.

## 6. Decisions (all four answered 2026-10-28)

1. **Port sign-off: answered.** ECharts is the core renderer. A ported chart's golden may differ only where you sign off that specific difference; until then it keeps rendering in Plotly.
2. **Scope for launch: answered.** CI.0–CI.6 plus the ECharts port waves (CI.8); the AI layer (CI.7) and D3 (CI.10) come after.
3. **AI and tenant text: answered.** Off by default per organisation; only column names are ever sent, never cell values.
4. **The shelf: answered.** One "Suggested" shelf inside Visualize, built from existing components.

No decision is pending; what remains open is listed in §8 and §9 and is settled by the step that depends on it.

**CI.4 decisions (answered 2026-11-30, after a read-only `security-reviewer` and `ecc:architect` pass):**

5. **Engine: pyarrow, not DuckDB.** CI.4 reduces only charts whose aggregate decomposes per batch (sum mode of bar, pie,
   treemap and the pivot heatmap), so a per-batch pyarrow `group_by` plus a merge is exact: no SQL is written, no tenant column
   name reaches a query, and the `duckdb-only-in-the-fingerprint-module` contract stays as it is. DuckDB returns with the first
   holistic aggregate (an exact median for a box plot, CI.8d), and then the security ruling applies: one shared locked-down
   engine module that the fingerprint and the reducers import, columns renamed `c0..cN` before registering, every spec number a
   bound parameter, about 1 GB memory, a watchdog calling `interrupt()`, capped group counts and label lengths, and `duckdb`
   added to the sandbox-boundary probe.
6. **Quota: the dataset owner's.** A reduce job counts against the dataset owner's job-seconds quota, so a viewer opening a
   shared chart is never charged; over quota, the chart renders as the labelled sample.
7. **A failed reduce job is retried once**, then the chart keeps the sample with a stated reason until the reducer version
   changes.
8. **While the job runs, the chart shows today's first-rows sample, labelled as partial,** and is replaced when the job ends.

Split (from the architect pass): **4a** core `render_plan.py` (`render_plan`, `reduction_for`, a pandas reference
`apply_reduction`) and an equivalence test (`build(full)` equals `build(apply_reduction(full))`); **4b** the API pyarrow
executor, a `REDUCE_CHART` job kind (jobs migration `0004`; CI.5's becomes `0005`), the job row as the cache index (idempotency
key `rd:<dataset>:<spec hash>:<reducer version>`), the reduced Parquet under a never-reused key, fenced writes; **4c**
`ChartRenderOut` gains the plan and the job id, `ApiConfig` keys, OpenAPI regenerated. Count modes, histogram, box, scatter,
line and the row-order charts stay sampled until their ECharts builders take reduced input (CI.8).

## 7. Risks

| Risk | Mitigation |
|---|---|
| Rules look smart but pick badly on real data | the gold set, a hard quality bar, weights tuned on data, reasons shown so a user can see why |
| Reducers drift from the chart classes | equivalence test in CI on every reducible chart |
| Porting 14 types and their variants to ECharts regresses a look or a feature | one wave at a time, golden parity per chart, Plotly stays live for any chart not yet ported, one shared Python shaping step under both builders |
| DuckDB inside the API crosses the sandbox rule | CI.4 asks `security-reviewer` first; frames are our own Parquet, not untrusted formats, but the rule is stated about parsers |
| Scope creep into new chart types | a chart is added only when a gold-set dataset needs it (`lean-build`) |

## 8. Not verified (assumptions to check at the step that depends on them)

- Where an ingest completes and where a profile result is persisted (I read the dispatch table in `stages/execute.py`,
  not the ingest path): CI.5.
- `.importlinter` layering: whether `analysis/` may import `visualization/` or the reverse: **answered in CI.1**: `visualization`
  sits above `analysis`, so `analysis` may not import it and `ChartFit` / `ChartIntent` live in `visualization/`; `analysis` may
  import `readers.type_inference` (the fingerprint did not need to).
- ECharts `large`/`sampling` and Plotly `scattergl` behaviour at 1M points: **measured in CI.0 §6.1.** The ECharts 6
  chord/beeswarm/jitter/broken-axis/violin/contour features and the `large` bar mode were confirmed from the
  ECharts handbook (context7), not run.
- Whether `hypothesis` is in `requirements-dev.txt`: it was not (only transitive via schemathesis); **added, pinned, in CI.1.**
- Whether ECharts reproduces hatched bars, the end-dot gradient area, candlestick + volume and waterfall at golden parity: the CI.0
  audit found no CANNOT; CI.0 §6.4 ran candlestick + volume, the waterfall (with a zero crossing), a log bar and decals; the end-dot
  area and golden-level pixel parity are still checked per wave in CI.8.
- Budgets are starting values; CI.0 §6 measured the fingerprint (1.5 s at 1M rows, streamed), the reductions (<0.1 s) and the
  ECharts chunk (295 KB gzip) on one machine, and nothing else here is built.

## 9. Architect review (2026-10-28): corrections that supersede earlier sections

One read-only `ecc:architect` pass. Each item is the reviewer's reading of the cited file (I have not re-read them);
the step that depends on it re-verifies before coding.

1. **Layering.** `.importlinter:79-80` puts `visualization` above `analysis`, so the fingerprint cannot import
   visualization: `ChartIntent` and stage 2 live in `visualization/`; the fingerprint stays intent-free. The fingerprint
   may import `readers.type_inference` (allowlisted, `test_sandbox_boundary.py:132`); API code may not
   (`.importlinter:144`), so the API calls the core builder and never `readers.*`.
2. **DuckDB is a second parser of untrusted bytes.** A compromised ingest child writes the Parquet
   (`ingest/service.py:265`, `stages/frames.py:46`); nothing under `apps/api` imports `duckdb` today, and
   `api-avoids-raw-sql-connectors` blocks reusing `DuckDbConnection`. Rules: raw `duckdb` behind one module with reviewer
   sign-off; query pyarrow tables, never file paths; external access and extension autoload off; quote every identifier
   (column names are tenant text and bandit skips B608); add `duckdb` to the sandbox-boundary probe. Decided in CI.0/CI.1,
   because the fingerprint already needs it.
3. **Reduction depends on the chart class (replaces §3.6's equivalence claim).** Histogram and box send raw rows to
   Plotly.js (`distribution_charts.py:44-48, 92-99`); count-mode bar/pie use `value_counts`
   (`categorical_charts.py:39, 348-349`); the top-14 + "Other" tie order is unstable (`:340, 113`,
   `advanced_charts.py:73`); NaN vs NULL labels, float sum order and BIGINT→HUGEINT differ; treemap's negative check
   (`advanced_charts.py:362`); correlation-mode heatmap is not group-by reducible (`:223`); KPI, funnel and waterfall
   depend on row order (`:472-476, 513-516, 675-681`). So: the new ECharts option builders take reduced input natively
   (pre-binned histogram, precomputed quartiles, fences and outliers, an ordered/tail strategy for KPI/funnel/waterfall);
   one deterministic tie-break (value desc, label asc) on both sides; nulls and dtypes normalised; the equivalence test
   compares with tolerance and is scoped to bar, pie, treemap and pivot-mode heatmap; correlation is computed in DuckDB or
   on a disclosed sample. Plotly's `build` keeps its current behaviour.
4. **Option-builder shape.** Two output contracts on `BaseChart` with no drift test, inherited by plugins
   (`base_chart.py:58-79`): use a sibling stateless `BaseOptionBuilder` keyed by chart name in `ChartFit`, with an
   equivalence test against `build`. `ChartRegistration.fit` is `ChartFit | None = None` (plugins register at runtime,
   `chart_registry.py:43-85, 102`); the both-ways test covers built-ins only. `RankedList` and the log pane are
   components, not registry charts: kept out of the recommender, or a separate closed set.
5. **Automatic trigger (replaces §3.10's registration path).** Hook `create_job(...)` inside ingest's `commit()`
   (`jobs/execution.py:164-177`, `ingest/service.py:280-314`) with idempotency key `recommend:<dataset_id>`; catch a
   capability or JOB_SECONDS-quota failure (`jobs/services.py:178, 192`) and skip rather than fail the ingest; decide
   whether the auto job bills the user; return the follow-up job id in the ingest result so the SSE client finds it. A new
   JobKind needs jobs migration `0004` and a registry parity entry (`jobs/choices.py:29`, `jobs/models.py:183`,
   `jobs/registry.py:102`) as well as workspaces `0005`, all in `test_migrations.py`. A VISUALIZE-stage tool is forced to
   `OperationKind.FIGURE` (`stages/catalog.py:68, 84`) and a tool handler loads a whole `Dataset` (`stages/run.py:230`,
   2M-row refusal `config.py:54`): so a **dedicated job handler, not a core tool**, and the "AI tool schema unchanged"
   gate in CI.2 is moot. Cleaning creates derived records with no hook (`stages/run.py:305`): hook the stage commit too.
6. **Render is a 5k synchronous call by design** (`web/charts.py:9-14`, `stages/frames.py:5-6`): each call spools the
   whole object, so an exact group-by at 1M rows in a request reverses that ruling and the ≤1 s budget includes a full
   download. The reduction runs in a job and its reduced frame is cached per (dataset, spec); the sync render serves the
   cache. Render thresholds are `ApiConfig` keys (`web/config.py:38`), not the core's three-place config rule. CI.4
   changes `ChartRenderOut` (`charts.py:79`), so the OpenAPI regeneration and drift gate belong in CI.4; the §3.4 "no
   renderer" constraint is stated statically per `ChartFit`, so CI.3 does not depend on CI.4.
7. **Determinism and fixtures.** The uniform sample takes a fixed seed (DuckDB `REPEATABLE` is repeatable only
   single-threaded). The gold set is seeded generators, not committed 1M-row files (large-file pre-commit check).
   `hypothesis` is only transitive via schemathesis (`apps/api/pyproject.toml`): add it to `requirements-dev.txt`.
