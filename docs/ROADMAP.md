# Roadmap

This document is derived only from evidence already in the repository: git history, module
docstrings (which consistently cite the milestone that introduced them), [CLAUDE.md](../CLAUDE.md),
and [SPECIFICATION.md](../SPECIFICATION.md). It does not invent requirements, timelines, or
features beyond what these sources already state.

## Current state (Phases 0-3 merged, Phase 4 in progress)

The desktop-shell milestones listed below (`MainWindow`, `ChartView`, dialogs, the workbench,
`src/workers/`, accessibility enforcement in `src/ui/a11y/`, and so on) describe a PySide6 shell
that **was deleted in Phase 2.5** (the last commit that still contains it is `8d3ec4d`). Facts
worth keeping from the shell were mined into [`assets/ui-contract/`](../assets/ui-contract/). The
milestone entries below are kept as history and still name `src/...` paths for the code as it was
when each milestone landed; the Qt-free parts of those modules now live under `uadas_core/`.

What exists now: the Qt-free core (`uadas_core/`), the Django + Ninja backend (`apps/api/`, Phase 3,
merged) and the Vite + React web workbench (`apps/web/`, Phase 4, on the
`phase-4/instrument-design-system` branch, not yet merged), including automatic chart intelligence
(below). The remaining work is the rest of Phase 4, then Phases 5 and 6, per
[plans/web-transition-glass-box-studio.md](../plans/web-transition-glass-box-studio.md).

## Development model

The project is built **milestone by milestone**, not as a single pass. Each milestone is
expected to be complete and integrated with everything before it — not a stub — but later
milestones' functionality genuinely does not exist until reached. This is stated explicitly in
CLAUDE.md and confirmed throughout the code's own docstrings (`uadas_core/`, and formerly
`src/`), which cite the specific milestone that introduced or extended each module.

## Milestones completed, reconstructed from module docstrings

The following sequence is what the codebase's own docstrings document as already built. Not
every milestone is separately git-tagged; this is reconstructed from in-code citations
(`grep -rn "milestone" uadas_core/`; the shell-era citations are only in git history at and
before `8d3ec4d`), not from commit messages alone.

- **1a** — Core bootstrap: `AppConfig`, logging configuration, `Application`/`bootstrap()`
  skeleton (initially a placeholder `run()` body).
- **1b-i** — `SettingsService`, `ProjectService`, `WorkspaceService` (initial, minimal form)
  introduced and registered into the dependency container.
- **1b-ii** — `MainWindow` assembled from menu bar, toolbar, status bar, `DockManager`,
  `ThemeManager`, and `WelcomeWidget` as initial central content; `Application.run()` extended
  from its 1a placeholder to actually construct `QApplication` and enter the Qt event loop.
- **2a** — First three file readers: CSV/TSV, JSON, plain text. `Dataset` extended from a
  name/path placeholder to hold real loaded data. Type-inference ambiguous-column detection
  introduced (`uadas_core/readers/type_inference.py`), revised twice during this milestone per its own
  docstring.
- **2b** — Excel and SQLite readers — the first two formats with a genuine multi-table concept,
  which is why `BaseReader.list_tables()` and `read()`'s `table_name` parameter were added at
  this point rather than in 2a.
- **2c-i** — PDF and Word readers; `main_window.py`'s dataset file-open filter extended to
  include them.
- **2c-ii** — XML and Image readers added, bringing the reader count to nine total (per
  `reader_registry.py`'s own comment: "across all nine readers as of milestone 2c-ii").
- **3a** — Cleaning operations introduced: `BaseOperation`, duplicate removal, missing-value
  handling, text normalization, type conversion. `Dataset` gained its lineage fields
  (`parent_dataset_id`, `derivation_description`) at this point specifically to support these
  operations' "never mutate in place" contract.
- **3b** — `ProjectService` extended to track which datasets are source-file-backed, per its own
  docstring ("as of milestone 3b — which source-file-backed" datasets a project references).
- **Analysis module** (`uadas_core/analysis/`) — column/dataset profiling, correlation, aggregation,
  crosstab. No explicit milestone number is cited in this package's own docstrings, but its
  module docstring states it depends on `core`, `services`, and `readers`, placing it after the
  reader milestones above.
- **Forecasting module** (`uadas_core/forecasting/`) — exponential smoothing and Prophet-based
  forecasting. Likewise undated in its own docstrings.
- **5a** — Chart-building backend: `BaseChart`, categorical (bar/pie), continuous, and
  distribution chart types, plus dashboard composition (`dashboard_renderer.py`) — backend only,
  no UI embedding yet at this point per `uadas_core/visualization/__init__.py`'s own docstring.
- **5b** — Chart UI embedding: `ChartView` (QWebEngineView-based rendering via temp-file HTML),
  the Chart dock in `DockManager`, and `CreateVisualizationDialog`. `Visualization`'s
  `chart_type`/`chart_parameters` fields are recorded at this point for a not-yet-built
  "rebuild against updated data" feature, per `workspace_service.py`'s own docstring.
- **AI assistant layer** (`uadas_core/ai/`) — `BaseLLMProvider` abstraction (Anthropic, Gemini, Groq
  providers), `tool_registry.py` (wraps existing cleaning/analysis/forecasting functions as
  LLM-callable tools, inventing no new capability), and `AssistantService` (the provider-neutral
  tool-dispatch loop). Per `tool_registry.py`'s own docstring, every tool it exposes "calls
  directly into a function already built and tested in an earlier milestone."
- **6** — Async foundation: `src/workers/base_worker.py` (`BaseWorker`/`WorkerSignals` over
  `QThreadPool`), used to move dataset reads, project reload, dashboard rendering, AI turns, and
  report generation off the UI thread.
- **7** — Provider-agnostic AI config: `ai.providers` profile list (replacing a single
  provider/api key pair), Groq multi-key rotation.
- **8** — Progressive Expertise: `uadas_core/core/expertise_level.py`'s `ExpertiseLevel` enum, and
  `uadas_core/analysis/explanation.py`'s `Explanation` shape the AI layer fills in about an
  already-computed result.
- **9** — Guided Universal Data Scientist pipeline: `AnalysisOrchestratorService`,
  `PipelineStage`, `AnalysisLog`/`AnalysisLogEntry` (the Reproducible Analysis record every later
  reporting feature replays).
- **10** — Foundational UI overhaul: AI chat panel, multi-chart tabs, tree-based Dataset Explorer,
  wired Console dock.
- **11** — Statistics & forecasting expansion: `uadas_core/analysis/` gained t-tests, ANOVA, chi-square,
  linear regression, normality checks, PCA, k-means; `uadas_core/forecasting/` gained linear-regression,
  ARIMA (`pmdarima`), and Random Forest forecasters plus `model_comparison.py`'s Automatic Model
  Competition across all five methods; `uadas_core/visualization/` gained Heatmap/Bubble/Treemap/Radar/
  Waterfall/Funnel charts and `chart_recommender.py`'s Smart Visualization Selection.
- **12** — Plugin system: `uadas_core/plugins/` (`PluginManifest`, `discover_plugins`, `PluginManager`),
  plus the shared `chart_registry.py`/`operation_registry.py`/extended `reader_registry.py` every
  plugin category registers into.
- **13** — Reporting: `uadas_core/reports/` (`BaseReportExporter` and PDF/HTML/Word/Excel exporters,
  each rendering a shared `ReportContent`), `uadas_core/services/report_service.py` (replays a dataset's
  `AnalysisLog` into a report — Reproducible Analysis and Reporting share the same underlying
  data), and the "Generate Report" wizard in the Analysis menu.
- **14** — Additional readers/database connectivity: seven more `uadas_core/readers/` formats (ODS,
  YAML, Parquet, Feather, PowerPoint, HTML tables, ZIP/GZIP), bringing the reader count to
  sixteen; `uadas_core/database/` (`BaseDatabaseConnection` — a second deliberate exception to the
  stateless `Base*` pattern alongside `BaseLLMProvider` — with PostgreSQL/MySQL/SQL Server/
  Oracle/DuckDB connectors, `ConnectionProfile` deliberately holding no password field, and
  `DatabaseReader`, which does not subclass `BaseReader` since a live connection has no path to
  dispatch on); the "Connect to Database" dialog.

## Roadmap status (updated 2026-09-06, Phase 0.2 of the web transition)

The milestone list above (1a–14) was the last state this document tracked. **Milestones 15–29
also completed** — the design-token/QSS system, `ChartView` hardening, `ActionRegistry`/command
palette, the dataframe viewer, `MainWindow` decomposition, the Workbench/StageRail shell, the AI
chat overhaul, the result-rendering framework, real undo/redo (`uadas_core/command_stack.py`,
milestone 23), the Visualize/Predict stages, `GuidanceService`, empty/error states + i18n,
accessibility enforcement (`src/ui/a11y/`), and the in-app manual / F1 help / onboarding pass.
Their plan is `plans/ui-overhaul-pioneering-adaptive-workbench.md`; their detail lives in git
history and module docstrings rather than being re-narrated here.

**The desktop roadmap is now closed, and the desktop shell itself is gone** (Phase 2.5). No
further desktop milestones are planned. Active direction is the desktop→web transition — see
[plans/web-transition-glass-box-studio.md](../plans/web-transition-glass-box-studio.md).

## What is explicitly not built yet

No `uadas_core/` subpackage is an empty placeholder: every one holds real code. The empty
scaffold packages `src/models/`, `src/resources/`, and `src/utils/` of the old tree were
**deleted** in Phase 0.4 of the web transition (no milestone ever named a purpose for them);
`uadas_core/models/` is a different, later package holding the extracted value types.

Still genuinely absent (carried into web-transition scope, not desktop):

- **The AI layer and the D3 renderer of chart intelligence.** The deterministic part is built
  (CI.0-CI.6, CI.8, CI.9): the fingerprint, each chart's `ChartFit`, the recommender, the render plan and
  exact reductions, the stored suggestion set and its automatic job, the API routes, the "Suggested"
  shelf ([manual](manual/visualize/auto-suggest.md)), ECharts as the core renderer of every chart with
  Plotly as the fallback, an on/off switch (`UADAS_CHART_SUGGESTIONS`) and a locust load test. Absent
  until after launch: the bounded LLM jobs (CI.7) and the D3 renderer slot (CI.10):
  [plans/phase-4-chart-intelligence.md](../plans/phase-4-chart-intelligence.md).
- **Association rules.** Explicitly deferred in milestone 11 (no `mlxtend` dependency).
- **Report-format plugin extensibility and a `forecast_models`/`ai_providers` plugin category.**
  Both deliberately excluded from milestone 12's plugin system — see
  `uadas_core/plugins/plugin_manifest.py`'s `SUPPORTED_CATEGORIES` and `uadas_core/services/report_service.py`'s
  own docstrings for why.
- **Orchestrator REPORT-stage UI.** `AnalysisOrchestratorService` is registered in the dependency
  container but was never resolved by any UI code before milestone 13 — "Generate Report" was
  reachable via the (now-deleted) desktop Analysis menu only, not a pipeline-stage checkpoint.
  Revisit when the Phase 4 web UI is designed.

`tests/` (empty at the point CLAUDE.md's own commands section was written) now has real
coverage — see git history for the milestone-by-milestone test additions.

## Broader intended scope (not committed, not yet started)

[SPECIFICATION.md](../SPECIFICATION.md) describes a larger eventual feature set beyond even
milestone 14 — additional file formats (SPSS, Stata, SAS, MATLAB, NetCDF, DICOM, CAD, HDF5 via a
third-party plugin), association-rule mining, and further chart types (sunburst, parallel
coordinates, geographic maps, 3D scatter/surface, animated charts) among them. This
is recorded here only as SPECIFICATION.md's own stated scope — it is explicitly a superset of
what exists in `uadas_core/` today (per CLAUDE.md's own
instruction not to assume something described there already exists), and nothing in this
document should be read as a committed timeline for building it.

## Visual verification

The Qt screenshot tooling (`scripts/screenshot_app_state.py`, and running the app via
`main.py`) was removed in Phase 2.5 along with the shell. The web workbench is verified visually by
Playwright golden screenshots and axe scans, run in a pinned container (`cd apps/web && pnpm
test:golden`), alongside the test suites, `lint-imports` and CI.
