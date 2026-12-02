# Architecture

How the local stand is built, why, what was verified on it and what it
cannot do. The source of record is `spec.md` (S decisions, §13 V results
and limitations) and `intent.md` (D decisions); this document collects
them for a reader who wants the whole picture in one place. Facts are as
of 2026-11-14 (LiteLLM 1.108.5-lts, Phoenix 21.0.0, Docker Desktop 29.8.1
on Apple Silicon).

## 1. Components

Seven containers in one Compose project (`compose.yaml`, project name
`local-ai-platform`) and two processes on the host.

| Component | Image / code | Host port | Role |
| --- | --- | --- | --- |
| `app` | build `app/` | 8100 | Synthetic Support Assistant, FastAPI: `/health`, `/analyze`, `/analyze/workflow` |
| `litellm` | `ghcr.io/berriai/litellm:v1.108.5-lts` (pinned by digest) | 4100 | the gateway: virtual keys, model access, budgets, rate limits, routing, retries, fallback, cooldown, cost, alerts; Admin UI at `/ui` |
| `postgres` | `postgres:17.11-alpine` | — | gateway state: keys, teams, spend, spend logs, daily aggregates (volume `pgdata`) |
| `mock-provider` | build `mock-provider/` | 8180 | OpenAI-compatible mock LLM provider with deterministic answers and a control API (`/control`) |
| `phoenix` | `arizephoenix/phoenix:version-21.0.0` | 6006 | trace backend and UI, SQLite in volume `phoenix-data` |
| `alert-receiver` | build `monitoring/` | 9100 | local Slack-style webhook receiver: one JSON line per alert, last 100 behind `GET /alerts` |
| `ingress` | `nginx:1.30.5-alpine` | publishes all five ports above | plain TCP forwarder with a fixed table (`config/ingress.conf`) |
| scenario CLI | `scenarios/run.py` on the host | — | `make scenario S=Dnn`: one scenario, Russian output, verdict from the same `check` the tests use |
| demo page | `scenarios/panel.py` on the host | 8200 | `make panel`: the instructor's screen (section 6) |

Every image is pinned by tag and digest; Python dependencies are pinned in
`uv.lock` (S1, PL1). Host ports bind to `127.0.0.1` only and are
overridable in `.env` (`LITELLM_PORT`, `APP_PORT`, `MOCK_PORT`,
`PHOENIX_PORT`, `ALERTS_PORT`, `PANEL_PORT`).

### Networks

- `stand` is an internal Docker network with no route to the internet.
  Every service is on it and only on it.
- `edge` is an ordinary bridge. Only `ingress` is on it (and, in the real
  profile only, the gateway: section 5).
- Docker Desktop does not publish a host port for a container that is
  only on an internal network, so `ingress` is the one container with
  published ports. It forwards host port → service and nothing else; no
  caller can make it connect anywhere else.

Result (V10, 2026-11-13): from `litellm`, `app`, `mock-provider`,
`alert-receiver`, `phoenix` and `postgres` there is no outside DNS and no
connection to a public address, while all five host ports answer.

### Layer boundaries (spec.md §2)

- `app/` knows only the gateway base URL and its virtual keys (read per
  request from the mounted `.env.keys`). It does not know the mock, the
  provider key, prices, retries or fallbacks.
- `mock-provider/` knows nothing about the gateway or the app; its only
  setting is the provider key it expects (`MOCK_PROVIDER_KEY`).
- Routing, prices, retries, fallbacks and limits live only in
  `config/litellm.yaml` and in gateway state created through the admin
  API.
- `scenarios/` and `tests/` drive the stand only through public HTTP APIs
  (app, gateway, mock control, Phoenix, alert receiver) and SQL for two
  things: the reset statement and the seeded usage history. They never
  import service code (a service's own unit tests are the exception).
- `monitoring/` reads only what the gateway sends it.
- The demo page is a host process on the `scenarios/` side with the same
  rules.

## 2. Request path

```text
scenarios CLI / demo page ──► app ──► litellm ──► mock-provider /v1        (primary deployment)
        │                      │        │   └──► mock-provider /backup/v1  (backup deployment)
        │                      │        ├──► postgres        (keys, spend, spend logs)
        │                      │        ├──► phoenix         (OTLP/HTTP spans)
        │                      │        └──► alert-receiver  (Slack-style webhook)
        │                      └──► phoenix (OTLP/HTTP spans)
        └──► litellm admin API, mock control API, phoenix API, alert receiver (setup, reset, checks)
```

One `POST /analyze` (the workflow does the same per step):

1. The app takes or creates `X-Request-ID`, opens a root span (always a
   new trace) and picks the virtual key of the requested client
   (`alpha` or `beta`).
2. It calls the gateway with the `openai` client, `max_retries=0`, and
   injects the W3C `traceparent`.
3. The gateway checks the key: exists (401), model allowed (403
   `key_model_access_denied`), rpm (429 `throttling_error`), budget (429
   `budget_exceeded`).
4. The router calls the deployment with a 5 s timeout. A 429, timeout,
   500 or 503 is retried twice; for `support-smart` a failure after the
   retries falls back once to `support-smart-backup` (the same mock under
   `/backup/v1`, S4), which is retried twice and has no fallback. At most
   6 upstream calls per client request (invariant 5). A primary that
   failed for 3 client requests within 15 s is cooled down for 15 s.
5. The mock answers from its fixture table by `(model, task, ticket_id)`
   with synthetic `usage` (characters / 4).
6. The gateway computes the cost from `usage` and the test prices in
   `model_info`, returns it in `x-litellm-response-cost` with routing
   headers, writes spend in batches (every 1 s + a random 0–5 s fixed at
   gateway start), exports its spans into the app's trace and sends an
   alert if a rule fired.
7. The app returns category, priority, summary, model, usage, the
   gateway's cost and a `gateway` object with the routing headers; any
   gateway or provider failure becomes 502 `upstream_error` with the
   upstream status and type, never the gateway's message.

## 3. Decisions and their reasons

### Product decisions (intent.md) that shape the stand

| # | Decision | Reason |
| --- | --- | --- |
| D1 | The app reaches an LLM only through the gateway with a virtual key. | It is what the course teaches (invariant 1). |
| D2 | LiteLLM Proxy, open-source edition, with PostgreSQL. | A gateway actually used in production. |
| D3 | The provider is mocked by our own OpenAI-compatible service; the mock exists only at that boundary. | Determinism and zero cost without faking the behaviour under study (invariant 3). |
| D4 | Cost is computed by the gateway from the mock's usage and explicit test prices. | Real prices are not needed to teach cost control. |
| D5 | Tracing: OpenTelemetry from the app, Arize Phoenix as the backend. | One trace for the business operation and the gateway calls. |
| D6 | Alerts: the gateway's own first, a local monitor only if needed; a local Slack-like receiver. | Real alerts without an external service. |
| D7, D17 | Two profiles: offline (default) and real provider (opt-in). The real one reaches real models through the company's LLM gateway with a separate, cheap, expiring course key from an env file outside the repository; no agent, test or scenario starts it. | No test depends on a real provider; a key the gateway image sees must be cheap to lose. |
| D8 | A service is added only when an acceptance criterion needs it. | Keep the stand small (one reason the alert receiver and `ingress` exist and Redis does not). |
| D10, D11 | One `make` target per action; local only, no CI. | One command per scenario in class. |
| D14 | Run by the instructor on the owner's machine; other platforms best effort. | The sessions are given over Zoom. |
| D19 | The course program is canonical for the sessions. | The stand follows the program. |
| D20 | One demo page on the host for the instructor (`make panel`), not part of the app. | Students need visuals; the app stays an API. |

### Design decisions (spec.md §12)

| # | Decision | Reason |
| --- | --- | --- |
| S1 | Pinned versions: LiteLLM `v1.108.5-lts` (one release before the newest LTS, owner's choice), Phoenix 21.0.0, PostgreSQL 17.11-alpine, Python 3.12; every image by digest. No `azure/` or `azure_ai/` model in `config/` (a unit test), so GHSA-2rwg-2wh4-7c4f does not apply. | LiteLLM had two supply-chain compromises in 2026 through fresh releases; an aged release is the cheapest protection. |
| S2 | No Redis; one gateway instance, one worker; cache, rate limits and cooldown in memory. | Redis is needed only for several instances. |
| S3 | Phoenix with SQLite, auth off, agent assistant and its server-side bash off. | Fewer moving parts; local exporters send no credentials; an unauthenticated UI must not run shell commands. |
| S4 | The backup deployment is a second path prefix of the same mock. | Per-deployment failures without another container. |
| S5 | Non-streaming calls only. | Streaming adds nothing to the lessons. |
| S6 | Test prices in the gateway `model_info`; the app's cost is the gateway's `x-litellm-response-cost`. | The gateway is the system of record for cost. |
| S7 | Budgets on keys; scenarios and tests poll for spend instead of sleeping. | Per-model and tag budgets are enterprise; spend is written in batches. |
| S8 | The app's client never retries. | One place for the reliability policy, bounded total. |
| S9 | Cost optimization by cheaper models and trimmed context, accuracy measured on fixture labels; the response cache is an opt-in extra act. | Reproducible first, no quality claims without measurement. |
| S10 | Tests and scenarios use the real stand; the gateway is replaced only in unit tests of the app, at the HTTP transport. | No mocks of the system's own behaviour. |
| S11 | Phoenix is under Elastic License 2.0 (not OSI); stated in `docs/alternatives.md`. | Accuracy of the "open-source" claim. |
| S12 | The gateway image is treated as possibly hostile: no real secret in the offline profile, no outbound access for any container (V10), ports on loopback, the `litellm` package is not our dependency, the real profile uses a limited course key passed by environment and never stored in the database. | No version choice guarantees a clean gateway; a key that cannot leave the machine, or is worth a few dollars for an hour, does. |
| S13 | Periodic budgets shown live: the budget reset job runs every 5–10 s, ~~D08 uses `budget_duration: 1m`~~ the integration key `t5-period` uses `budget_duration: 1m`; in session 3 the period is told, not shown (intent session3-limits-one-scenario). | The default 10-minute lag is a background job default, not an edition limit. |

### Manager decisions during Build (accepted at the stage demos)

- `general_settings.enforce_fallback_model_access: false` (step 7). 1.108.5
  skips a router fallback to a group the key may not call, and the demo
  keys do not list `support-smart-backup`. The setting covers only the
  fallbacks of `config/litellm.yaml`; a fallback sent by a client is still
  checked, and a key still cannot call the backup group directly.
- Gateway spans without the raw provider payload (step 6, V7):
  `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT=false` on the
  gateway instead of a restart profile.
- `ingress` as the seventh container (step 11, V10).
- App client timeout 50 s (stage C review): the worst case with both
  `support-smart` deployments timing out is about 40.5 s.

## 4. Verified on the stand (spec.md §13)

| # | What | Result |
| --- | --- | --- |
| V1 | Spend from the mock's usage and `model_info` prices | Passed 2026-11-12: six calls over three models, spend equals the expected 0.008671 exactly; spend visible 1.7–2.1 s after the request. |
| V2 | Requests after a budget is crossed | Passed 2026-11-13: the crossing request is served, the next is refused 429 `budget_exceeded` (app: 502 `upstream_error`). |
| V3 | Retries under `retry_policy`, routing headers | Passed 2026-11-13: two 503s healed by retry (`x-litellm-attempted-retries: 2`); a fallback answer carries `attempted-fallbacks: 1`. Error responses carry no routing headers, so failure checks use the mock counters. |
| V4 | First gateway start with no network | Passed 2026-11-12: 189 migrations applied from clean volumes. |
| V5 | Gateway alerts to a local URL | Passed 2026-11-13 for budget, slow (`llm_too_slow`, over 3 s) and errors (`llm_exceptions`); no separate monitor needed. |
| V6 | Gateway spans join the app's trace | Passed 2026-11-12: `litellm_proxy_request` is a child of the app's `llm.chat`. |
| V7 | Per-request redaction header | Failed in part 2026-11-12: the header redacts the gateway's request spans, not `raw_gen_ai_request`; that span is turned off for every request (section 3). |
| V8 | Custom model prices in Phoenix | Passed 2026-11-12 via GraphQL; Phoenix reloads prices every 5 s. |
| V9 | Deterministic in-memory cache hit | Passed 2026-11-13 in opt-in mode: a hit costs 0 and does not reach the mock. |
| V10 | Containers without outbound access, host ports reachable | Passed 2026-11-13 with `ingress`. |
| V11 | `budget_duration: 1m` restored within about 70 s | Passed 2026-11-13: periods end on whole UTC minutes; refusal to restore 45–62 s observed, at most about 66 s. |

## 5. Profiles

- **Offline** (default, `make up`): every model is served by the mock,
  every key and secret is generated locally (`.env`, `.env.keys`) and is
  worthless outside the stand, no container has a route out. Every test
  and scenario runs here (invariant 4).
- **Real provider** (`make up PROFILE=real`, D7, D17): Compose adds
  `compose.real.yaml`. The gateway reads `config/litellm.real.yaml`, which
  includes `config/litellm.yaml` unchanged and adds one model,
  `support-real`, on an OpenAI-compatible upstream; its host, model name
  and key come from `REAL_LLM_API_BASE`, `REAL_LLM_MODEL`,
  `REAL_LLM_API_KEY` in an env file outside the repository, passed to the
  gateway container only, never stored in the gateway database
  (`STORE_MODEL_IN_DB` off). The gateway alone joins `edge` and gets a
  route out; every other container stays offline. The demo keys of
  `make seed` do not list `support-real`. Procedure: `docs/deployment.md`.

## 6. Demo page

`make panel` serves one page on `127.0.0.1:${PANEL_PORT:-8200}` (spec.md
§8.1, D20). It is a host process from the `scenarios/` side: it imports
no service code, talks to the stand only through the public APIs the
scenarios use, needs the stand up and loads nothing from the internet.

- A scenario bar grouped by session; picking a scenario runs its
  `setup()`, and each "Обработать обращение" runs one act of it.
- The app view shows what the support employee sees, from the app's real
  response (category, priority, summary, draft reply, technical details
  with the gateway's cost and routing headers, a link to the trace).
- The map of the stand shows step by step where each request went:
  employee → app → gateway → deployment and back, then spend, traces and
  alerts. Every badge and card is computed after the act from its real
  result (app response, gateway headers, mock counters, spend, Phoenix
  spans, alerts) by a pure `frames()` function; nothing is pre-drawn
  (invariant 3). A click on a node opens the real UI.
- The verdict is the same `check` as the CLI. Mock scenarios carry an
  "имитация" badge.
- On exit the page leaves the stand as the last act left it; `make reset`
  returns it to the seed state. It never changes the gateway config,
  never issues keys outside the scenarios' own setup and never starts the
  real profile.

## 7. Limitations

Documented, not imitated (invariant 3).

- **L1. Enterprise-only gateway features.** Per-model budgets per key,
  tag budgets, audit logs, SSO beyond 5 users, `/global/spend/report`,
  region outage alerts. Team spend is shown through `/spend/logs` and the
  Admin UI.
- **L3. `/key/info` shows another key.** In 1.108.5 `/key/info?key=…`
  called with any valid virtual key returns the spend, budget and models
  of another key if its token or token hash is known. Admin routes and
  the other team's `/team/info` are refused. A strict expected-failure
  test flags a gateway version that fixes it.
- **L4. Phoenix trace totals are 3×.** One model call is reported by
  three LLM-kind spans (the app's `llm.chat`, the gateway's
  `litellm_proxy_request` and `litellm_request`), so the token and cost
  totals Phoenix shows for a trace are three times the real figures; the
  cost on each single span is right. The source of truth for cost is the
  gateway. Shown to students as a pitfall of instrumenting both the app
  and the gateway.
- **Cache not cleared by reset.** `make reset` does not empty the
  gateway's in-memory response cache (1.108.5 flushes only Redis; a
  restart per reset would cost about 10 s each). D09 forces a miss with
  `no-cache` so its result does not depend on it; `docker compose restart
  litellm` empties it.
- **Cross-team cache reuse.** The cache key is model plus messages, not
  the virtual key: an answer cached by `alpha-app` is served to
  `beta-app`. The cache is opt-in (`mode: default_off`; the app never asks
  for it) and the reuse is shown in session 3 as a pitfall of shared
  caches.
- **Prompt text in slow alerts.** `llm_too_slow` alerts carry the first
  100 characters of the prompt regardless of `X-Trace-Content`; only the
  global `turn_off_message_logging` / `redact_messages_in_exceptions`
  hide it. `llm_exceptions` alerts carry the masked virtual key (last 4
  characters), never a full key.
- **Fallback access check off.** `enforce_fallback_model_access: false`
  (section 3): a key that may call `support-smart` gets the backup
  through the configured fallback although its model list does not name
  the backup group.
- **Redaction caveats (V7).** A caller's
  `litellm-disable-message-redaction` header turns the gateway's
  redaction off (the app forwards no caller headers), and failure-path
  calls are only partly redacted; D10 covers successful calls.
- **Spend is written in batches.** 1 s + a random 0–5 s fixed per
  gateway process; scenarios and tests poll for it. A request in flight
  during `make reset` can write spend after the wipe.
- **The budget-crossing request is served** (V2): the gateway refuses the
  next one, so spend can end above the budget by one request.
- **Phoenix prices** reload every 5 s; a span that arrives before the
  reload gets no cost.
- **Request IDs are caller-supplied** (`X-Request-ID`, bounded by a
  pattern) and not guaranteed unique.
- **Seeded usage history.** The Admin UI usage charts show 63 days of
  synthetic daily rows written by `make seed` only to the gateway's
  `LiteLLM_Daily*` tables (ids `seeded-history-…`), never to key or team
  spend or spend logs. That is why beta's history exceeds its 50.00 key
  budget.
- **Phoenix license.** Elastic License 2.0, not an OSI license (S11).
