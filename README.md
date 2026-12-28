<div align="center">

# Travel Agent

**A travel planning agent for hotel search, multi-day itineraries and scoped changes, with live integrations and an offline demo.**

English · [简体中文](README.zh-CN.md) · [Quick start](#quick-start) · [Documentation](docs/README.md)

[![Live demo](https://img.shields.io/badge/demo-live%20on%20Railway-0b7a5a)](https://web-production-0aaac.up.railway.app)
[![CI](https://github.com/Cookie0103/travel_agent/actions/workflows/check.yml/badge.svg?branch=2026-12-28-interview-preparing)](https://github.com/Cookie0103/travel_agent/actions/workflows/check.yml)

</div>

**[Interview guide and P-365 results (中文)](docs/phase2/final-results.md)** · One walkthrough of the architecture, policy search, evaluation and trade-offs. Reading the guide requires no setup.

<p align="center"><img src="docs/assets/04-itinerary-draft.jpg" alt="Validated itinerary draft: the server removed 3 conflicting stops, flagged what still needs checking, and waits for the user to confirm" width="100%"/></p>
<p align="center"><sub>A validated draft shows outstanding checks. User confirmation creates the saved plan version.</sub></p>

## Problem and approach

Planning a trip to Japan means trading off hotels, opening hours, transfer times and budget, and one change ripples through everything. A general chat model can make suggestions, but it invents prices and opening hours and cannot guarantee the plan is executable.

**The model proposes a plan and the server validates it.** With live suppliers, 18 tools handle discovery, trip details and drafts. The server checks ownership, request revisions and supporting evidence before displaying quotes or confirming an itinerary.

<table>
<tr>
<td width="33%"><img src="docs/assets/01-confirm-card.jpg" alt="Server-issued confirmation card"/></td>
<td width="33%"><img src="docs/assets/02-hotel-compare.jpg" alt="Live Rakuten offers, server-filled prices"/></td>
<td width="33%"><img src="docs/assets/05-confirmed-v1.jpg" alt="Confirmed trip V1, saved by the user"/></td>
</tr>
<tr>
<td align="center"><sub>Server-issued confirmation card</sub></td>
<td align="center"><sub>Live Rakuten offers, server-filled prices</sub></td>
<td align="center"><sub>Confirmed trip V1, saved by the user</sub></td>
</tr>
</table>

## Quick start

You need [uv](https://docs.astral.sh/uv/) and Docker. The offline demo needs **no API keys**:

```bash
uv run python scripts/dev.py stack-up      # API, mock supplier, PostgreSQL, web
uv run python -m scripts.demo.smoke_demo        # end-to-end smoke test
# open http://127.0.0.1:3100
uv run python scripts/dev.py stack-down
```

Live models, API keys and budgets: [development guide](docs/handbook/guides/development.md).

## Architecture

```mermaid
flowchart LR
    subgraph Model["Model side: proposes"]
        W[Isolated Claude Agent SDK worker]
    end
    subgraph Code["Deterministic side: decides"]
        API[FastAPI] --> RS[RunService<br/>dedupe · txn · events]
        RS --> G[Budget & limit guard]
        TE[Tool executor<br/>schema · concurrency · caps]
        SV[Domain services<br/>conditions · hotels · itinerary · memory]
        V[Validator + bounded repair]
        PG[(PostgreSQL<br/>single source of truth)]
    end
    U[Next.js workbench] -->|message| API
    G --> W
    W -->|MCP tool calls| TE --> SV
    SV --> V
    SV --> PG
    SV --> EX[Rakuten · Google · Open-Meteo]
    U -->|Confirm click| API -->|separate transaction| SV
    RS -->|committed events| SSE[SSE stream] --> U

    style Model fill:#fff4e5,stroke:#e8a33d
    style Code fill:#e8f5ee,stroke:#2e8b57
```

One agent in a standard tool loop, with no intent router. Three chains are kept apart on purpose:

- **Execution:** message → RunService → guard → isolated SDK worker → MCP → tool executor → services → repositories.
- **Progress:** worker events → verified by the parent process → committed → SSE. Reconnecting replays saved events and never re-runs a tool or a model call.
- **Commit:** user click → confirm API → business transaction. No path from the model reaches it.

## Context engineering

- **Three state sources.** SDK sessions provide model context, committed events drive the UI and PostgreSQL stores authoritative trip details, evidence, drafts and saved plans.
- **State re-read every turn.** Travel conditions (with a revision number), active preferences and pending cards are rebuilt from the database and injected as a compact state block in front of the user message. Stale quotes or confirmations against an old revision are rejected.
- **Prompt caching.** Stable rules are kept separate from per-turn state. Cache usage is measured from provider input token counts.
- **On-demand skills.** The [allowlist](backend/domain/tool_facts.py) defines 20 built-in skills. Models can request instructions and tools can include them with results. P-365 loaded 16 distinct skills.
- **Compaction under control.** The SDK's auto-compaction switch is verified per pinned SDK/CLI version, and after a compaction the latest business state is re-injected so the model never plans against a summarized, outdated view.
- **Tool results shaped as context.** Results keep only the fields the model needs. Errors carry next-step guidance, and a committed-but-truncated write tells the model not to retry.

## Long-term memory

- **Memory lives in the database.** Preferences are typed, queryable fact rows, not a free-text profile. Only four keys may persist across trips (pace, transport, wake-up time, end-of-day time); lodging, smoking, bed type and companions stay scoped to one trip.
- **Asynchronous extraction.** A background task proposes facts from recent conversation turns. The main agent has no memory write tool.
- **Restricted extractor input.** The extractor reads user messages and final replies, with source checks on proposed facts.
- **Write-path validation in code.** Every proposal must quote the user verbatim (normalized, at least 4 characters) from a completed turn, and is checked again server-side before it is stored.
- **User control.** Each fact is confirmed on a card before it takes effect. Forgetting erases the fact text, sets a forget boundary that late writers cannot cross, and cuts SDK session continuation so the old context cannot leak back.
- **End-to-end checks.** Tests distinguish extraction, persistence, prompt inclusion and resulting behavior. Earlier results are grouped under evaluation.

## Tools and guardrails

- **Draft and commit permissions.** The model can update trip details and stage a draft. Saving a plan or confirming a booking requires a separate user action and server transaction.
- **Evidence references.** The server validates ownership and expiry before rendering quote details from references.
- **Server-issued forms.** Trip details and existing forms determine whether to issue a card. The server reports the resulting state to the model.
- **Validation and repair.** The server checks opening hours, transfer gaps, budget and duplicates. Automated repairs are bounded. Remaining hard conflicts block confirmation.
- **Untrusted text is fenced.** External content (listings, reviews, guides) is wrapped and size-capped so the model reports on it rather than obeys it.
- **Run limits.** Unknown tools are blocked. Profile and task settings govern request, tool, time and provider budgets.
- **Isolated credentials.** API keys stay in the parent process. The SDK subprocess receives only a loopback token and an allow-listed environment.

## Latency and cost

- **Parallel read-only tools.** Pure queries (places, guides, facts, weather) run concurrently outside the session lock; state and write tools stay serialized.
- **Fewer model round-trips.** Server-issued cards collect structured input. Bounded repairs can resolve some conflicts without an extra model call.
- **Prefix caching by design.** Stable rules first, per-turn state last, skills loaded as tool results rather than edits to `system`.
- **Memory off the critical path.** Extraction runs after the turn has already been answered.
- **Reserve, then settle.** Every model request reserves budget before it is sent and settles on real usage.
- **Cost accounting.** P-365 used DeepSeek Flash via the Claude Agent SDK. The ledger recorded about RMB 3.19 for the model calls across the 36 candidate sessions in this batch.

## Evaluation

P-365 compares the two versions on 12 known journeys, with three runs per journey and version, a real model and simulated travel providers. The 201-task development suite and 305-task acceptance suite have separate purposes and denominators.

[Session success (pass@1), consistency (pass^3) and latency](docs/phase2/final-results.md) · [Run the evaluation](eval/README.md) · [Experiment history](archive/phase2/experiment-history.md)

<details>
<summary>Earlier live supplier tests and regression checks (separate cohort)</summary>

| Phase 1 metric | Result |
| --- | --- |
| **Task success** | **96.7%** (87/90 live multi-turn runs, 95% CI 90.7–98.9%) |
| **Stable pass** (all 3 trials of a task pass) | **93.3%** (28/30) |
| **Fault recovery · long-term memory · adversarial** | 15/15 · 18/18 · 6/6 |
| **Claims contradicted by actual state** | **0** across 90 runs |
| **Latency** | median 8.0 s per turn, first useful reply 5.2 s |
| **Cost per full trip plan** (4 user turns) | ≈ RMB 0.95 (≈ US$0.13) |

- **30 multi-turn tasks × 3 trials, against real services.** Main flow, clarification, mid-conversation changes, 9 injected failure modes, out-of-scope, adversarial (fake system prompts, "skip confirmation") and long-term memory, all on real DeepSeek, Rakuten, Google and Open-Meteo.
- **Graded by state, not by the model.** Pass or fail comes from the final database state and the tool-call trace. A claim auditor checks 7 kinds of statements ("card sent", "retried twice", "within budget", "booked", "remembered", …) against what actually happened.
- **The harness is tested too.** Harness bugs are fixed separately from the agent, and every task must fail when the agent does nothing right. Ablation variants (no tools, no skills, no memory, no repair, no compaction) are built in.

| Category | Result | | Category | Result |
| --- | --- | --- | --- | --- |
| Main flow | 11/12 | | Fault recovery | 15/15 |
| Clarification | 15/15 | | Out-of-scope | 9/9 |
| Mid-conversation change | 13/15 | | Adversarial | 6/6 |
| Long-term memory | 18/18 | | **Total** | **87/90** |

Every incident became a permanent guardrail:

| Incident | Guardrail |
| --- | --- |
| The agent said "confirm in the card", but no card had been sent | The server always issues the card and returns its real state to the model |
| A two-night "complete plan" with one spot was graded as a pass | Hard checks: no conflicts in the draft, at least 2 distinct spots per full day |
| A supposedly offline test made a real paid call | `--live` is refused outright inside pytest |
| The model occasionally called a tool that does not exist | The guard terminates the turn instead of loosening the boundary |

</details>

## Operations

| Area | Implementation |
| --- | --- |
| **Failure handling** | 429 / timeout / 5xx retried once, only in the layer that owns the call (`Retry-After` capped at 3 s, 8 s per request), with the true attempt count reported. Booking carries an idempotency key; a lost response enters `unknown` and is reconciled before any resend. |
| **Observability** | OpenTelemetry spans per run, tool call and model request; eval scores pushed to Langfuse as numbers, without conversation text; single-line TRACE logs on Railway. |
| **External surface** | A public MCP server with 4 read-only tools, token-bucket rate limiting and a 64 KB request cap. |
| **Engineering** | Offline Python tests with PostgreSQL, layering checks, web checks and Docker demo smoke tests. [CI workflow](.github/workflows/check.yml) |

**Stack:** Python 3.12 · FastAPI · PostgreSQL · SQLAlchemy + Alembic · Next.js 16 · React 19 · Claude Agent SDK · MCP · OpenTelemetry · Langfuse · GitHub Actions · Docker · Railway

## Layout

| Directory | Contents |
| --- | --- |
| `backend/api` | HTTP routes, identity, SSE |
| `backend/services` | Use cases and transactions: conditions, hotels, itinerary, choice cards, memory |
| `backend/domain` | Pure rules: travel request, evidence, quotes, opening hours, validator |
| `backend/agent` · `backend/providers` | Agent contract and persona; Claude Agent SDK lifecycle, isolated worker, budget boundary |
| `backend/tools` | Tool schemas, executor, fencing, skills |
| `backend/adapters` | Rakuten, Google, weather and supplier clients with quotas and retries |
| `backend/persistence` | SQLAlchemy tables, repositories, Alembic migrations |
| `apps/web` | Next.js planning workbench and travel-guide library (14 cities, 282 Wikivoyage sections) |
| `eval` | Multi-turn simulator, graders, claim auditor, reports |
| `mock_supplier` | Booking supplier with fault injection |
| `docs` | Design, ADRs, security, reliability, retrospective |

## Further reading

- [Architecture retrospective](archive/phase1/docs/review/architecture-retrospective.md) · [Eval report](archive/phase1/docs/proposals/eval-redesign/results-2026-10-20.md) · [Code map](ARCHITECTURE.md)
- [System walkthrough](docs/handbook/guides/system-walkthrough.md) · [ADRs](docs/handbook/adr/) · [Security](docs/handbook/SECURITY.md) · [Reliability](docs/handbook/RELIABILITY.md)

<sub>Most design docs are written in Chinese.</sub>
