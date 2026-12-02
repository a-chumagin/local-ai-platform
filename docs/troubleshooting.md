# Troubleshooting

Symptom → cause → fix. Commands are run from the repository root. When
in doubt, `docker compose ps` shows which container is unhealthy and
`docker compose logs <service>` why.

## Starting the stand

**`make up` fails with `Bind for 127.0.0.1:4100 failed: port is already allocated`** (or 8100, 8180, 6006, 9100).
Cause: another program holds the host port.
Fix: set the port in `.env`, for example `LITELLM_PORT=4200`, and run
`make up` again. Scenarios, tests and the demo page read the same
variables from `.env`.

**`make test`, `make check`, `make scenario`, `make panel` stop with `The stand is down: the gateway does not answer at http://127.0.0.1:4100`.**
Cause: the stand is not running; integration and e2e never start it
(PL3).
Fix: `make up`.

**`The stand is down: the gateway at … rejects this stand's master key`.**
Cause: something else answers on the gateway port (another LiteLLM, an
old stand), or `.env` was regenerated after the gateway was created.
Fix: free the port or move `LITELLM_PORT`; if `.env` was regenerated,
see the next item.

**`.env` was deleted or recreated, the gateway fails or rejects every key.**
Cause: the salt key in `.env` encrypts gateway state in the `pgdata`
volume, and the master key and database password were set when the
volume was created.
Fix: `make clean && make up` (drops keys, spend and traces; the seed
recreates the demo state).

**`docker compose …` run by hand says `required variable … is missing a value: run make up to generate .env`.**
Cause: no `.env` yet.
Fix: `make up` creates it.

**`make up` ends with `container … is unhealthy` or waits until the 300 s timeout.**
Cause: usually not enough memory for Docker Desktop, or the first image
pull is still running without network.
Fix: give Docker about 8 GB; check `docker compose logs litellm` (the
gateway waits for PostgreSQL, Phoenix and the alert receiver to be
healthy first); on the first run make sure the network is on.

## Configuration

**An edit of `config/litellm.yaml` has no effect.**
Cause: a bind-mounted file alone does not make Compose recreate a
container.
Fix: run `make up`, not `docker compose up`: the Makefile passes the
file's hash as a label, so a changed file recreates the gateway.

**The budget reset interval (or another startup setting) did not change after a config edit.**
Cause: the gateway reads `proxy_budget_rescheduler_*` once at start
(V11).
Fix: `docker compose restart litellm`.

**A changed `config/ingress.conf` or port in `.env` is not applied.**
Fix: `make up` (the ingress proxy is recreated the same way as the
gateway).

## Scenarios and tests

**After D05 or a failed run, `support-smart` requests get 502 `upstream_error` with `upstream_type: all_deployments_in_cooldown`.**
Cause: three failing `support-smart` requests within 15 s put the primary
deployment into cooldown for 15 s (`allowed_fails: 2`,
`cooldown_time: 15`); the cooldown is in gateway memory and `make reset`
does not clear it.
Fix: wait 15 s after the last failure, or `make reset` and then wait.
`docker compose restart litellm` also clears it.

**The mock keeps failing or is slow after an interrupted scenario.**
Cause: a scenario set a failure mode on the mock and was stopped before
its own reset.
Fix: `make reset`, or `make scenario S=<ID> RESET=1` for that scenario's
reset only.

**D06 rpm act serves all 20 requests (no 429).**
Cause: without Redis, the gateway keeps rpm counters in an in-memory
cache capped at 200 items; when it is full the fresh rpm counter is
evicted (intent session3-ab-pairs). D06 restarts the gateway in its
setup for this reason.
Fix: run D06 again; if it persists, `make reset` and D06 again.

**Spend in the Admin UI or `/key/info` lags behind the request.**
Cause: the gateway writes spend in batches every 1 s plus a random 0–5 s
fixed at gateway start.
Fix: wait a few seconds and reload. `make reset` takes 9–10 s for the
same reason.

**`make test` or `make e2e` takes eight to eleven minutes.**
Cause: expected: timeouts of the reliability tests, cooldown waits, a
budget period, the demo-page act runs (baselines in `AGENTS.md`).
Fix: run one test with `uv run pytest -q <path>::<name>`.

**A cached answer is free, or one team got an answer cached by another.**
Cause: D09's opt-in cache act; the gateway's cache key is model plus
messages, not the key, and `make reset` does not empty the in-memory
cache (`docs/architecture.md`, limitations).
Fix: `docker compose restart litellm` empties it.

## App and keys

**The app answers 500 `missing_virtual_key`.**
Cause: `.env.keys` is empty or lost (seed has not run, or the file was
deleted).
Fix: `make seed` (or `make up`, which seeds when keys are missing). The
app reads the file per request, no restart needed.

**On Linux: the app reads stale keys after `.env.keys` was deleted and recreated.**
Cause: a single-file bind mount keeps the old inode; seed rewrites the
file in place, but a deleted and recreated file is a new inode.
Fix: `docker compose up -d --force-recreate app`.

**On Linux: the app cannot read `.env.keys` at all.**
Cause: the file is mode 600 and owned by the host user; on Docker Engine
for Linux the app's non-root user cannot read it (Docker Desktop for Mac
maps the owner, so it works there). Linux is best effort (D14).
Fix: not provided by the stand; run on Docker Desktop.

**A scenario or script that holds old keys gets 401 `token_not_found_in_db`.**
Cause: `make reset` deletes the demo keys and issues new ones.
Fix: start the command again; it reads `.env.keys` at start.

**The app answers 502 `upstream_error`.**
Cause: the gateway refused (budget, rpm, model access) or the provider
failed after retries and fallback; `upstream_status` and `upstream_type`
in the body name which. Expected in the failure scenarios (D05, D06 act 3 and
others that inject failures or exhaust limits).
Fix: if unexpected, `make reset`.

## Traces and alerts

**A trace is missing or incomplete in Phoenix right after a request.**
Cause: spans are exported in batches (the gateway within 0.5 s, the app
shortly after the request).
Fix: wait a second or two and reload the project `support-assistant`.

**An LLM span shows no cost.**
Cause: Phoenix reloads model prices every 5 s; a span that arrived
before the reload has no cost (V8). `make up` and `make seed` load the
prices.
Fix: send the request again after a few seconds.

**Trace token and cost totals in Phoenix are three times the gateway's.**
Cause: limitation L4: one model call is reported by three LLM spans (app
and gateway).
Fix: none; read cost per span or from the gateway.

**No alert arrives in `make logs-alerts`.**
Cause: alerts are flushed every 1 s; "Budget Crossed" is sent when the
request after the crossing one is refused; a budget alert for the same
key is sent at most once per 60 s; `llm_too_slow` needs a request over
3 s.
Fix: wait a second, check `curl -s http://127.0.0.1:9100/alerts`, or
run D11.

## Demo page

**`make panel` fails with `address already in use`.**
Cause: another process (often a panel left running in another terminal)
holds port 8200.
Fix: stop it with Ctrl+C in that terminal, or set `PANEL_PORT` in `.env`.

**The page shows an error box instead of the map.**
Cause: the stand is down or was reset during an act.
Fix: `make check`, then pick the scenario again.

## Real-provider profile

`make up PROFILE=real` refuses before any docker command, with one of:

| Message | Fix |
| --- | --- |
| `нет файла … с переменными профиля real` | create the file (`docs/deployment.md`, 5.3) or pass `REAL_ENV_FILE=` |
| `файл … лежит внутри репозитория` | move it outside the repository |
| `файл … доступен не только владельцу` | `chmod 600 <file>` |
| `в файле … не задана переменная REAL_LLM_…` | add the variable with a non-empty value |
| `Неизвестный профиль PROFILE=…` | use `PROFILE=real` or no `PROFILE`; check that the shell does not export `PROFILE` |

**`support-real` requests fail with 401 from the upstream.**
Cause: the course key expired, ran out of budget or was revoked.
Fix: issue a new course key (`docs/deployment.md`, 5.2) and run
`make up PROFILE=real` again.

**`support-real` requests time out.**
Cause: the gateway's 5 s per-call timeout applies to the real model too.
Fix: use a faster model on the upstream; the timeout is part of the
lesson on reliability, not changed for this profile.
