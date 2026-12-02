# Deployment

How to run the stand on the instructor's machine, check it, reset it and,
optionally, connect it to a real model. Architecture and limitations:
`docs/architecture.md`; symptoms and fixes: `docs/troubleshooting.md`.

## 1. Requirements

Tested on one platform (D14): a Mac with Apple Silicon. Other platforms
are best effort.

- Docker Desktop with Compose v2 (tested: Docker Engine 29.8.1, Compose
  5.5.1) and about 8 GB of memory given to Docker. The stand itself takes
  about 2–3 GB; Phoenix alone 0.5–0.7 GB.
- `uv` (tested: 0.13.5). It installs Python 3.12 and the pinned
  dependencies of the scenarios and tests (`uv.lock`) on first use.
- `make`, `openssl` (both ship with macOS).
- Free host ports on `127.0.0.1`: 4100 (gateway), 8100 (app), 8180 (mock
  provider), 6006 (Phoenix), 9100 (alert receiver), 8200 (demo page).
  Each can be moved in `.env` (`LITELLM_PORT`, `APP_PORT`, `MOCK_PORT`,
  `PHOENIX_PORT`, `ALERTS_PORT`, `PANEL_PORT`).
- Network only for the first `make up` (pulling the pinned images and
  building the three local images). After that the stand runs offline.

## 2. Commands

Run from the repository root.

| Command | What it does | Time |
| --- | --- | --- |
| `make up` | creates `.env` with locally generated secrets on first run (never overwrites it), creates `.env.keys`, builds and starts the seven containers, waits until all are healthy, seeds teams, keys, baseline traffic and the usage history if the gateway has no demo keys, prints the Admin UI address and login | 30–46 s; first run longer (image pull) |
| `make check` | health of every container and HTTP endpoint, one request app → gateway → mock and its trace in Phoenix; `ok` / `FAIL` per line | a few seconds |
| `make scenarios` | lists the scenarios | |
| `make scenario S=D05` | runs one scenario; `RESET=1` runs the scenario's own reset instead, `DEBUG=1` shows the traceback of an unexpected error | seconds to about a minute (D06 restarts the gateway, ~12 s, and its budget act waits for written spend) |
| `make panel` | the demo page at http://127.0.0.1:8200 (Ctrl+C stops it) | |
| `make reset` | back to the seed state without recreating containers: mock modes and counters, demo keys and teams, spend, spend logs and daily aggregates, Phoenix traces, alerts; then seed again | 9–10 s |
| `make seed` | teams and keys of the access model, written to `.env.keys` (mode 600); idempotent | |
| `make logs-app`, `make logs-alerts` | follow the app's JSON log, the alert receiver's one line per alert | |
| `make down` | stops the containers, keeps the volumes (keys, spend, traces) | |
| `make clean` | stops and removes the volumes: the next `make up` starts from an empty gateway and Phoenix | |

Test levels (the stand must be up for the last two; they never start it):

| Command | Level | Time |
| --- | --- | --- |
| `make lint` | ruff check and format check | under a second |
| `make test-unit` | unit, no Docker | about 4 s |
| `make test` | unit and integration against the running stand | 500–520 s |
| `make e2e` | every scenario twice from a reset stand, results compared | 510–670 s |

Web interfaces after `make up`:

- Gateway Admin UI: http://127.0.0.1:4100/ui. User `admin`, password
  `admin`: a fixed login of the teaching stand (`UI_USERNAME` /
  `UI_PASSWORD` in compose.yaml, override in `.env`), so nobody opens
  `.env` to log in. The port binds to 127.0.0.1 only.
- Phoenix: http://127.0.0.1:6006, project `support-assistant`.
- Alert receiver: http://127.0.0.1:9100/alerts.
- Mock provider control: http://127.0.0.1:8180/control.

## 3. Secrets

- `.env` holds the local master key, salt key, mock provider key and
  database password. `make up` generates them from `.env.example`; they
  are worthless outside this stand (S12 a). Never commit `.env`; it is
  git-ignored. Do not delete it while the `pgdata` volume exists: the salt
  key encrypts gateway state. To start over, run `make clean` first.
- `.env.keys` holds the three demo virtual keys written by `make seed`
  and `make reset` (mode 600, git-ignored). The app reads it per request
  through a read-only mount, so new keys need no restart.

## 4. Offline check

The default profile never needs the internet (invariant 4):

1. Once with network: `make up`, so the images are pulled and built.
2. Turn the network off (Wi-Fi off, cable out).
3. `make clean && make up` — the gateway starts from empty volumes and
   applies its migrations offline (V4).
4. `make check`, then `make e2e`: every scenario passes twice.

Inside the stand there is no route out even with the network on (V10).
To see it:

```sh
docker compose exec -T litellm python3 -c "import socket; socket.create_connection(('1.1.1.1', 443), 3)"
# OSError: [Errno 101] Network is unreachable
docker compose exec -T litellm python3 -c "import socket; socket.getaddrinfo('pypi.org', 443)"
# socket.gaierror: [Errno -3] Temporary failure in name resolution
```

The same holds for `app`, `mock-provider`, `alert-receiver`, `phoenix`
and `postgres`; only `ingress` is on the bridge with a route out, and it
only forwards the host ports.

## 5. Real-provider profile

Optional and opt-in (D7, D17). No test, scenario or agent starts it; the
instructor does, by hand. Everything in sections 2–4 works without it.

### 5.1 What it changes

`make up PROFILE=real`:

1. runs the guard `scripts/real_profile_guard.py` before any docker
   command; it refuses, with a Russian message naming the problem, if the
   env file is missing, lies inside the repository, is readable by anyone
   but its owner, or lacks one of the three variables;
2. starts Compose with `compose.yaml` plus `compose.real.yaml`, reading
   `.env` and the external env file for interpolation only;
3. the gateway reads `config/litellm.real.yaml`: the whole offline
   configuration plus the model `support-real`, routed to
   `REAL_LLM_API_BASE` as model `REAL_LLM_MODEL` with key
   `REAL_LLM_API_KEY` and explicit test prices;
4. the three variables are set in the gateway container only, never in
   another container, never in the gateway database
   (`STORE_MODEL_IN_DB` off), never in your shell profile;
5. the gateway alone joins the `edge` bridge and gets a route out; the
   other containers stay offline.

The mock models, keys, scenarios and the demo page keep working as in
the offline profile. The demo keys do not list `support-real`; the stand
issues one more key for it, `real-app` (5.4). The
gateway's reliability policy applies to `support-real` as well: a 5 s
timeout per call and up to 2 retries, so one request makes at most 3
upstream calls.

### 5.2 The course key (D17, S12 e)

The upstream is the company's LLM gateway, OpenAI-compatible. The stand
never uses the instructor's everyday key. Before a session, in the
upstream gateway's key management:

1. Issue a separate virtual key for the course: an alias that says so
   (for example `llm-ops-course-<date>`), a small budget (a few USD), an
   expiry at the end of the session day, and one or two models.
2. Write it to the env file (5.3). Nothing else stores it.
3. Send only the synthetic fixtures of the stand through it.

After the session, or at once if the key may have leaked (the gateway
image is treated as possibly hostile, S12):

1. Revoke the key in the upstream gateway (delete or block it); do not
   wait for the expiry.
2. Remove `REAL_LLM_API_KEY` from the env file or delete the file.
3. Run `make up` without `PROFILE` so the gateway container is recreated
   without the variables and without a route out.

A leaked course key is worth its remaining budget until its expiry; that
is the point of issuing it, and the procedure is session 3 material.

Rotation of the course key (a new key for the next session, or one that
replaces a revoked key): replace `REAL_LLM_API_KEY` in the env file
(5.3), then run `make up PROFILE=real`. Compose sees the changed
variable and recreates the gateway container with the new key; the
stand's own `real-app` key stays as it is.

### 5.3 The env file

Default path `~/.config/local-ai-platform/real.env`; another path with
`REAL_ENV_FILE=/path/to/file` on the make command line or in the
environment. The file must be outside the repository and mode 600, and
it holds only the three `REAL_LLM_*` variables below (comments and blank
lines are fine). Compose reads it after `.env`, so any other variable in
it, such as `POSTGRES_PASSWORD` or `LITELLM_MASTER_KEY`, would override
`.env`; the guard refuses such a file and names the extra variables.

```sh
mkdir -p ~/.config/local-ai-platform
umask 077
cat > ~/.config/local-ai-platform/real.env <<'EOF'
REAL_LLM_API_BASE=https://<upstream-gateway>/v1
REAL_LLM_API_KEY=<course key>
REAL_LLM_MODEL=<model name on the upstream>
EOF
chmod 600 ~/.config/local-ai-platform/real.env
```

`REAL_LLM_MODEL` is the model name as the upstream knows it, without a
provider prefix; the gateway calls it as an OpenAI-compatible model. Do
not export these variables in your shell profile: Compose prefers shell
variables over the file.

### 5.4 Start, use, stop

```sh
make up PROFILE=real                                  # guard, then the stand with support-real
make up PROFILE=real REAL_ENV_FILE=/path/to/real.env  # another file
make up                                               # back to the offline profile
```

The stand issues the local key for the real model itself: when the
gateway serves `support-real`, `make up PROFILE=real` (and `make seed`,
`make reset`) creates team `team-real` and the virtual key `real-app`
(model `support-real`, 1.00 test USD, 10 rpm, spec.md §5) and writes it
to `.env.keys` as `REAL_APP_KEY`. Seed sends no traffic through it. Its
test-USD budget limits only the stand's own accounting; the course key's
real budget is the one set in the upstream gateway (5.2). In the offline
profile there is no `team-real`, no `real-app` and no `REAL_APP_KEY`;
`make up` without `PROFILE` removes them if an earlier real run left
them. Then:

```sh
. ./.env.keys
curl -s http://127.0.0.1:4100/v1/chat/completions \
  -H "Authorization: Bearer $REAL_APP_KEY" \
  -H "Content-Type: application/json" \
  -d '{"model": "support-real", "messages": [{"role": "user", "content": "task: classify\nticket_id: T-01\n..."}]}'
```

Use the text of a fixture from `scenarios/fixtures/requests.json`, never
real customer data. Spend, traces and alerts of these calls appear in
the Admin UI, Phoenix and the alert receiver as for the mock models.
`make reset` deletes `real-app` with the other demo keys and, in the
real profile, issues it anew (a new value in `.env.keys`).

Through the app the real model is client `real` (spec.md §7.1, §8.3):
`/analyze` with `"client": "real", "model": "support-real"`, or the
workflow configuration `real` (both steps on `support-real`). In the
offline profile such a request gets 503 `real_profile_off`, never a
mock. The demo page shows the optional scenario R01 «Реальная модель»
in session 1 only while the gateway lists `support-real`; it is not in
the scenario registry, e2e or `make demo-outputs`, and its check is
structural (200, model group `support-real`, `real-app` spend grew, a
trace exists). What it shows: `docs/scenarios.md`, R01. Each run makes real
calls billed in the upstream gateway; the stand's cost figures are test
prices.
