# Commands of the local stand (spec.md §10). Targets whose code belongs to
# later plan.md steps print what is missing and fail.

SHELL := /bin/sh
COMPOSE := docker compose
PYTEST := uv run pytest
STAND := uv run python -m scenarios.stand
SCENARIOS := uv run python -m scenarios.run

# Hashes of the bind-mounted configs, labels of their services in compose.yaml:
# `make up` recreates the gateway (or the ingress proxy) when its file changed,
# so an edited config/litellm.yaml takes effect without a manual restart.
# Changes to compose.yaml or .env are applied by Compose itself.
export LITELLM_CONFIG_SHA256 := $(shell openssl dgst -sha256 -r config/litellm.yaml | cut -d' ' -f1)
export INGRESS_CONFIG_SHA256 := $(shell openssl dgst -sha256 -r config/ingress.conf | cut -d' ' -f1)
export LITELLM_REAL_CONFIG_SHA256 := $(shell openssl dgst -sha256 -r config/litellm.real.yaml | cut -d' ' -f1)

# Profile of `make up` (spec.md §10, D7): `offline` (default, mock provider,
# no route out) or `real` (D17: adds config/litellm.real.yaml with the model
# support-real and gives the gateway alone a route out). The real profile reads
# REAL_LLM_API_BASE, REAL_LLM_API_KEY and REAL_LLM_MODEL only from an env file
# outside the repository and passes them only to the gateway (compose.real.yaml);
# the guard refuses before any docker command when the file or a variable is
# missing. No test or scenario starts it (invariant 4).
PROFILE ?= offline
REAL_ENV_FILE ?= $(HOME)/.config/local-ai-platform/real.env
ifeq ($(PROFILE),real)
UP_GUARD := real-env
UP_COMPOSE = $(COMPOSE) -f compose.yaml -f compose.real.yaml --env-file .env --env-file "$(REAL_ENV_FILE)"
else ifeq ($(PROFILE),offline)
UP_GUARD :=
UP_COMPOSE = $(COMPOSE)
else
UP_GUARD := profile-unknown
endif

.PHONY: lint test-unit test e2e up down clean check seed reset scenario scenarios \
	logs-app logs-alerts stand-required panel real-env profile-unknown release demo-outputs

lint:
	uv run ruff check .
	uv run ruff format --check .

test-unit:
	$(PYTEST) -m unit

test: stand-required
	$(PYTEST) -m "unit or integration"

# Every registered scenario twice from a reset stand (spec.md §11, invariant 4).
e2e: stand-required
	$(PYTEST) -m e2e

# PL3: integration and e2e do not start the stand; they stop early with a
# clear message when it is down.
stand-required:
	@uv run python tests/_stand.py

# .env is created once from .env.example with locally generated secrets
# (spec.md §10, S12 a). An existing .env is never overwritten: the salt key
# encrypts gateway state in the pgdata volume.
.env:
	@umask 077; tmp=.env.tmp.$$$$; \
	while IFS= read -r line || [ -n "$$line" ]; do \
		case "$$line" in \
			LITELLM_MASTER_KEY=) echo "LITELLM_MASTER_KEY=sk-$$(openssl rand -hex 24)" ;; \
			LITELLM_SALT_KEY=) echo "LITELLM_SALT_KEY=$$(openssl rand -hex 32)" ;; \
			MOCK_PROVIDER_KEY=) echo "MOCK_PROVIDER_KEY=mock-$$(openssl rand -hex 24)" ;; \
			POSTGRES_PASSWORD=) echo "POSTGRES_PASSWORD=$$(openssl rand -hex 24)" ;; \
			*) echo "$$line" ;; \
		esac; \
	done < .env.example > $$tmp && mv $$tmp .env; \
	echo "Created .env with locally generated secrets."

# The app bind-mounts .env.keys (compose.yaml), so the file must exist
# before the first start; it starts empty (mode 600) and ensure-seed fills
# it once the gateway is healthy. The app reads it per request, so it needs
# no restart when seed or reset writes new keys.
.env.keys:
	@umask 077; : > .env.keys

# The app bind-mounts .app-release, the active release of spec.md §7.3, so it
# must exist before the first start; it starts as baseline. Git-ignored.
.app-release:
	@echo baseline > .app-release

# The real-profile guard comes first, so a refusal happens before .env is
# created and before any docker command.
up: $(UP_GUARD) .env .env.keys .app-release
	$(UP_COMPOSE) up -d --build --wait --wait-timeout 300
	@$(STAND) ensure-seed
	@port=$${LITELLM_PORT:-$$(sed -n 's/^LITELLM_PORT=//p' .env | tail -n 1)}; \
	user=$${UI_USERNAME:-$$(sed -n 's/^UI_USERNAME=//p' .env | tail -n 1)}; \
	pass=$${UI_PASSWORD:-$$(sed -n 's/^UI_PASSWORD=//p' .env | tail -n 1)}; \
	echo "Admin UI: http://127.0.0.1:$${port:-4100}/ui (user: $${user:-admin}, password: $${pass:-admin})"

real-env:
	@uv run python scripts/real_profile_guard.py "$(REAL_ENV_FILE)"

profile-unknown:
	@echo "Неизвестный профиль PROFILE=$(PROFILE): допустимы offline (по умолчанию) и real." >&2
	@exit 1

down:
	$(COMPOSE) down

clean:
	$(COMPOSE) down --volumes

# Health of every service and one request app → gateway → mock (spec.md §10).
check: stand-required
	@$(STAND) check

# Teams and virtual keys of spec.md §5 through the admin API; keys go to the
# git-ignored .env.keys (mode 600). Idempotent.
seed: stand-required
	@$(STAND) seed

# Back to the seed state without recreating containers (spec.md §10).
# A gateway left stopped or paused by an interrupted D15 act 4 or D04 act 2 is
# started first (Sab-6), so the stand guard does not refuse a reset that can heal it.
reset:
	@$(STAND) heal-gateway
	@uv run python tests/_stand.py
	@$(STAND) reset

# Active release of the app (spec.md §7.3): `make release V=optimized` checks the
# name against config/app-workflows.yaml and rewrites .app-release in place; the app
# reads it per request, so no container is restarted. `make reset` writes baseline.
release:
	@$(STAND) release $(V)

# Saved outputs for a failed live demo (spec.md §8.2, program "Проверка перед
# репетицией"): every registered scenario from reset, its Russian output into
# docs/demo-output/<ID>.txt; ends with make reset.
demo-outputs: stand-required
	@uv run python -m scenarios.demo_outputs

# One scenario (spec.md §8): `make scenario S=D01`; `make scenarios` lists them.
# RESET=1 runs the scenario's own reset() instead (PRD §5); DEBUG=1 shows the
# traceback of an unexpected error.
scenario: stand-required
	@$(SCENARIOS) $(S) $(if $(filter-out 0,$(RESET)),--reset) $(if $(filter-out 0,$(DEBUG)),--debug)

scenarios:
	@$(SCENARIOS) --list

# The demo page of spec.md §8.1 on 127.0.0.1, port PANEL_PORT (default 8200).
panel: stand-required
	@uv run python -m scenarios.panel

logs-app:
	$(COMPOSE) logs -f app

# One JSON line per alert the gateway sent (spec.md §6.5).
logs-alerts:
	$(COMPOSE) logs -f alert-receiver
