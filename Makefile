# Nursing Documentation AI. Run `make help` for the targets.
# .env may hold secrets: it is only read for the values below, and only
# COMPOSE_PROJECT_NAME and the three ports are exported to child processes.
# Precedence: command line > environment > .env > default (the order pydantic-settings uses).
# A makefile assignment beats an environment variable, so keep the environment's
# value of these settings across the include and put it back afterwards.
ENV_SETTINGS := PORT_OFFSET AI_MODE AI_MONTHLY_CAP_USD ANTHROPIC_API_KEY EMBEDDING_CACHE_DIR
$(foreach v,$(ENV_SETTINGS),$(if $(filter environment,$(origin $v)),$(eval saved_$v := $($v))))
-include .env
$(foreach v,$(ENV_SETTINGS),$(if $(filter-out undefined,$(origin saved_$v)),$(eval $v := $(saved_$v))))

PORT_OFFSET ?= 0
ifneq ($(filter-out 0 1 2 3 4 5 6 7 8 9,$(PORT_OFFSET))$(words $(PORT_OFFSET)),1)
$(error PORT_OFFSET must be a whole number from 0 to 9)
endif

COMPOSE_PROJECT_NAME := nursing-ai-$(PORT_OFFSET)
WEB_PORT := $(shell echo $$((5173 + 10 * $(PORT_OFFSET))))
API_PORT := $(shell echo $$((8000 + 10 * $(PORT_OFFSET))))
DB_PORT := $(shell echo $$((55432 + 10 * $(PORT_OFFSET))))
export COMPOSE_PROJECT_NAME WEB_PORT API_PORT DB_PORT
export PATH := $(CURDIR)/.tools/bin:$(PATH)

# One shell word in single quotes, whatever it holds.
quote = '$(subst ','\'',$(1))'
# The environment of the commands that use the local database (Compose publishes it on DB_PORT).
# They get the URL and the AI settings, and never the API key, even from a shell that exports one.
# An empty cap stays unset: `.env.example` ships `AI_MONTHLY_CAP_USD=`, which the app refuses.
LOCAL_DB_URL = postgresql+asyncpg://app:$(or $(POSTGRES_PASSWORD),localdev)@127.0.0.1:$(DB_PORT)/app
LOCAL_DB_URL_VAR = DATABASE_URL=$(call quote,$(LOCAL_DB_URL))
LOCAL_DB_VARS = $(LOCAL_DB_URL_VAR) \
	AI_MODE=$(call quote,$(or $(AI_MODE),mock)) \
	$(if $(AI_MONTHLY_CAP_USD),AI_MONTHLY_CAP_USD=$(call quote,$(AI_MONTHLY_CAP_USD)))
LOCAL_DB_ENV = env -u ANTHROPIC_API_KEY $(if $(AI_MONTHLY_CAP_USD),,-u AI_MONTHLY_CAP_USD) $(LOCAL_DB_VARS)
# The commands that may use the key: evals-resume and the live step of record-replays, evals-live
# and handoffs-live.
# They get the key through their environment (the target-specific exports below), never on the
# command line, which `ps` and `make -n` show.
RECORD_ENV = env $(if $(AI_MONTHLY_CAP_USD),,-u AI_MONTHLY_CAP_USD) $(LOCAL_DB_VARS)
# The embedding model's folder: EMBEDDING_CACHE_DIR, else the one the fetch script fills.
EMBEDDING_CACHE = $(or $(EMBEDDING_CACHE_DIR),$(HOME)/.cache/nursing-ai-models/intfloat--multilingual-e5-small)
# The replay arm and the gate need neither a database nor the key.
EVAL_DEFAULT = --model claude-haiku-5-5 --prompt fdar-v1 --glossary none

.DEFAULT_GOAL := help
.PHONY: help ports up down dev e2e e2e-mock readme-media check-py check-web check actionlint infra-check gen-api openapi spend migrate seed verify-audit-chain mcp-grant mcp-grants mcp-revoke record-replays evals evals-gate evals-live handoffs-live evals-resume eval-sections eval-report eval-retrieval glossary-import private-words accept-binary tools public-check public-check-ci hooks setup deploy

help: ## List the targets
	@grep -E '^[a-z0-9-]+:.*## ' Makefile | awk -F ':.*## ' '{printf "%-18s %s\n", $$1, $$2}'

ports: ## Print the project name and ports for PORT_OFFSET
	@echo COMPOSE_PROJECT_NAME=$(COMPOSE_PROJECT_NAME)
	@echo WEB_PORT=$(WEB_PORT)
	@echo API_PORT=$(API_PORT)
	@echo DB_PORT=$(DB_PORT)

up: ## Start Postgres and the API in Docker Compose
	docker compose up -d --build --wait

down: ## Stop Postgres and the API (keeps the data volume)
	docker compose down

dev: up ## Start Postgres and the API, then the web app (Ctrl+C stops the web app)
	pnpm -C web dev

# The stack stays up afterwards: the caller runs `make down`. APP_ENV=test (also for its `up`)
# turns on the test-only sign-in route the journeys use for throwaway Google-kind users.
e2e: export APP_ENV := test
e2e: up ## Start the stack, run the Playwright tests, then check the audit log they wrote
	pnpm -C web e2e
	@$(LOCAL_DB_ENV) uv run python -m nursing_core.storage.audit verify

# The mock API runs in the browser, so no stack starts; Vite serves on WEB_PORT (from PORT_OFFSET).
e2e-mock: ## Run the Playwright journeys against the mock API (no stack needed)
	pnpm -C web e2e:mock

check-py: ## Python checks: ruff, pyright, pytest with coverage
	uv run ruff check
	uv run ruff format --check
	uv run pyright
	uv run pytest --cov --cov-report=term-missing
	@echo "safety code coverage (at least 90%):"
	uv run coverage report --include='*/nursing_core/domain/*,*/nursing_core/pipeline/*,*/nursing_core/storage/signing.py,*/nursing_core/storage/audit.py,*/nursing_core/agent/*,*/nursing_core/storage/grants.py' --fail-under=90

check-web: ## Web checks: eslint, tsc, vitest, build, prettier
	pnpm -C web lint
	pnpm -C web typecheck
	pnpm -C web test
	pnpm -C web build
	pnpm -C web format:check

check: check-py check-web actionlint ## Every check

gen-api: ## Rewrite web/src/api/schema.d.ts from api/openapi.json
	pnpm -C web gen:api

openapi: ## Rewrite api/openapi.json and the web app's demo mock data
	uv run python -m nursing_api.openapi_export
	uv run python -m nursing_api.demo_export

# A report, not a gate: when the database is down or unmigrated it says which command to run.
spend: ## Show the AI mode, the monthly cap and this month's AI spend
	@$(LOCAL_DB_ENV) uv run python -m nursing_api.spend

# `make up` already runs both in Compose; these run them again on the running database.
migrate: ## Bring the local database's tables up to date (needs `make up`)
	@$(LOCAL_DB_ENV) uv run python -m nursing_core.storage.migrate

seed: migrate ## Add the synthetic demo facilities, people and patients (never undoes an edit)
	@$(LOCAL_DB_ENV) uv run python -m nursing_core.storage.seed

# Exit 1 means "broken at row SEQ". EXPECT, a row noted outside the database, also catches rows cut
# from the end; it is handed over as one quoted word, and the command checks its form.
verify-audit-chain: ## Check the local audit log's chain (EXPECT=SEQ:HASH, a head noted earlier)
	@$(LOCAL_DB_ENV) uv run python -m nursing_core.storage.audit verify $(if $(EXPECT),--expect $(call quote,$(EXPECT)))

# AS is also make's own name for the assembler: that built-in value counts as not given.
GRANT_AS = $(if $(filter default,$(origin AS)),,$(AS))

# The token goes into a private file and is never printed (docs/mcp.md).
mcp-grant: ## Let one person read one patient's chart over MCP (AS=, PATIENT=, optional SHIFT= and HOURS=1-12)
	@test -n $(call quote,$(GRANT_AS)) && test -n $(call quote,$(PATIENT)) || { echo 'usage: make mcp-grant AS=<email or initials> PATIENT=<record number> [SHIFT=<code>] [HOURS=1-12] [PORT_OFFSET=n]' >&2; exit 2; }
	@$(LOCAL_DB_ENV) uv run --package nursing-mcp python -m nursing_mcp grant --as $(call quote,$(GRANT_AS)) --patient $(call quote,$(PATIENT)) $(if $(SHIFT),--shift $(call quote,$(SHIFT))) $(if $(HOURS),--hours $(call quote,$(HOURS)))

mcp-grants: ## List every MCP grant and whether it is live
	@$(LOCAL_DB_ENV) uv run --package nursing-mcp python -m nursing_mcp grants

mcp-revoke: ## End one MCP grant (ID=)
	@test -n $(call quote,$(ID)) || { echo 'usage: make mcp-revoke ID=<grant id> [PORT_OFFSET=n]' >&2; exit 2; }
	@$(LOCAL_DB_ENV) uv run --package nursing-mcp python -m nursing_mcp revoke $(call quote,$(ID))

# The same guard as the live eval runs: AI_MODE=live, the estimate first (without the key), then
# APPROVE_USD and the target's name typed.
record-replays: ## Record the demo drafts (calls the live model and costs money; needs AI_MODE=live, APPROVE_USD=n)
	@test $(call quote,$(AI_MODE)) = live || { echo 'record-replays: needs AI_MODE=live; nothing was run' >&2; exit 1; }
	@$(LOCAL_DB_ENV) uv run python -m nursing_api.record_replays --dry-run || exit $$?
	@if test -z $(call quote,$(APPROVE_USD)); then \
		printf 'record-replays: nothing was sent. To send them: make record-replays APPROVE_USD=<the amount above> PORT_OFFSET=%s\n' $(call quote,$(PORT_OFFSET)); exit 0; \
	fi; \
	printf 'Type record-replays to send them; this costs money: ' >&2; \
	IFS= read -r name || { name=; echo >&2; }; \
	test "$$name" = record-replays || { echo 'record-replays: that is not record-replays; nothing was sent' >&2; exit 1; }; \
	$(RECORD_ENV) uv run python -m nursing_api.record_replays --approve-usd $(call quote,$(APPROVE_USD))

# $(EVAL) is the run's flags, left unquoted on purpose: they are words for the CLI.
evals: ## Replay one arm from the committed recordings, $0 (EVAL="--model M --prompt P --glossary G")
	@env -u ANTHROPIC_API_KEY uv run python -m nursing_evals run --provider replay $(or $(EVAL),$(EVAL_DEFAULT)) --out evals/replays

# No --allow-empty: the baseline has arms, so an empty one must fail (a test checks the two agree).
evals-gate: ## Replay the gate arms and compare with evals/baseline.json and evals/handoff-baseline.json, $0
	@env -u ANTHROPIC_API_KEY uv run python -m nursing_evals gate

# The typed run name, kept with a live run's results, unless EVAL already labels the run (the CLI
# also takes the flag shortened).
LABEL_FLAGS = --lab --lab=% --labe --labe=% --label --label=%
run_label = $(if $(filter $(LABEL_FLAGS),$(EVAL)),,--label=$(call quote,$(RUN)))

# One live eval run, the same steps for every kind: refuse unless AI_MODE=live, print the dry run
# (it needs no key, so it gets none), and send only with APPROVE_USD and the run's name typed.
# $(1) the target, $(2) the CLI command that makes it live, $(3) flags both steps end with.
define live_eval
	@test $(call quote,$(AI_MODE)) = live || { echo '$(1): needs AI_MODE=live; nothing was run' >&2; exit 1; }
	@test -n $(call quote,$(RUN)) && test -n $(call quote,$(EVAL)) || { echo 'usage: make $(1) RUN=<name> EVAL="<run flags>" [APPROVE_USD=<amount>] [PORT_OFFSET=n]' >&2; exit 2; }
	@$(LOCAL_DB_ENV) uv run python -m nursing_evals $(2) $(EVAL) --dry-run$(3) || exit $$?
	@if test -z $(call quote,$(APPROVE_USD)); then \
		printf '$(1): nothing was sent. To send it: make $(1) RUN=%s EVAL="%s" APPROVE_USD=<the amount above> PORT_OFFSET=%s\n' $(call quote,$(RUN)) $(call quote,$(EVAL)) $(call quote,$(PORT_OFFSET)); exit 0; \
	fi; \
	printf "Type the run's name (%s) to send it; this costs money: " $(call quote,$(RUN)) >&2; \
	IFS= read -r name || { name=; echo >&2; }; \
	test "$$name" = $(call quote,$(RUN)) || { echo "$(1): that is not the run's name; nothing was sent" >&2; exit 1; }; \
	$(RECORD_ENV) uv run python -m nursing_evals $(2) $(EVAL) $(run_label) --approve-usd $(call quote,$(APPROVE_USD))$(3)
endef

# The retrieved arm imports this checkout's seed into the local database's glossary table (the
# CLI never falls back to DATABASE_URL for it), so EVAL_GLOSSARY_DATABASE_URL is always the Compose
# database; the other arms ignore it. The ledger's DATABASE_URL is exported too, so neither URL is
# written into the live targets' recipes.
record-replays evals-live handoffs-live: export ANTHROPIC_API_KEY := $(ANTHROPIC_API_KEY)
evals-live: override export EVAL_GLOSSARY_DATABASE_URL = $(LOCAL_DB_URL)
record-replays evals-live handoffs-live evals-resume: LOCAL_DB_URL_VAR =
record-replays evals-live handoffs-live evals-resume: override export DATABASE_URL = $(LOCAL_DB_URL)
evals-live: ## Live eval run, costs money, needs AI_MODE=live (RUN=name EVAL="flags" [APPROVE_USD=n]); a dry run first
	$(call live_eval,$@,run --provider anthropic, --embedding-cache-dir $(call quote,$(EMBEDDING_CACHE)))

handoffs-live: ## Live handoff run, costs money, needs AI_MODE=live (RUN=name EVAL="--arm A ..." [APPROVE_USD=n]); a dry run first
	$(call live_eval,$@,handoffs --live)

evals-resume: export ANTHROPIC_API_KEY := $(ANTHROPIC_API_KEY)
evals-resume: override export EVAL_GLOSSARY_DATABASE_URL = $(LOCAL_DB_URL)
evals-resume: ## Finish a saved batched run: it never sends a batch (a run whose drafts finish here gets no judge) and records the cost of batches already sent, needs AI_MODE=live (RUN_ID=id)
	@test $(call quote,$(AI_MODE)) = live || { echo 'evals-resume: needs AI_MODE=live; nothing was run' >&2; exit 1; }
	@test -n $(call quote,$(RUN_ID)) || { echo 'usage: make evals-resume RUN_ID=<id> [PORT_OFFSET=n]' >&2; exit 2; }
	@$(RECORD_ENV) uv run python -m nursing_evals resume $(call quote,$(RUN_ID)) --embedding-cache-dir $(call quote,$(EMBEDDING_CACHE))

# With no RESULTS, the runs are the ones the published page names on its "Generated by" line, so
# WRITE=1 never drops the page's Claude rows. RESULTS=one-file overrides that list.
eval-sections: ## Score the section labels, $0 (WRITE=1 rewrites docs/evals/sections.md from the runs it names; RESULTS=file overrides)
	@if [ -n $(call quote,$(RESULTS)) ]; then \
		env -u ANTHROPIC_API_KEY uv run python -m nursing_evals.sections --results $(call quote,$(RESULTS)) $(if $(WRITE),--write docs/evals/sections.md); \
	else \
		env -u ANTHROPIC_API_KEY uv run python -m nursing_evals.sections $$(grep '^Generated by' docs/evals/sections.md 2>/dev/null | grep -o -- '--results [^ `]*') $(if $(WRITE),--write docs/evals/sections.md); \
	fi

# The runs are the ones docs/evals/results.json lists, in its order: a test fails when the
# committed report and results.json differ from what this makes.
eval-report: ## Rebuild docs/evals/report.md and results.json from the runs results.json lists, $0
	@ids=$$(grep -o '"run_id": "[^"]*"' docs/evals/results.json 2>/dev/null | cut -d'"' -f4); \
	test -n "$$ids" || { echo 'eval-report: docs/evals/results.json lists no run' >&2; exit 1; }; \
	files=; for id in $$ids; do files="$$files evals/results/$$id.json"; done; \
	env -u ANTHROPIC_API_KEY uv run python -m nursing_evals report $$files --out docs/evals/report.md --json docs/evals/results.json

eval-retrieval: ## Measure glossary retrieval; needs `make up` and the cached model; rewrites docs/evals/retrieval.md
	@$(LOCAL_DB_ENV) uv run python -m nursing_core.glossary.evaluate --database-url $(call quote,$(LOCAL_DB_URL)) --cache-dir $(call quote,$(EMBEDDING_CACHE))

glossary-import: ## Import the glossary seed into the local database with the cached model (needs `make up`)
	@$(LOCAL_DB_ENV) EMBEDDING_CACHE_DIR=$(call quote,$(EMBEDDING_CACHE)) uv run python -m nursing_api.glossary_import

# Not part of `e2e` or `check`: it rewrites the pictures in docs/media. The stack stays up afterwards.
readme-media: ## Rewrite docs/media (needs the stack up in replay mode: make up AI_MODE=replay)
	pnpm -C web exec playwright test -c playwright.readme.config.ts

# Interactive: the words are typed at a hidden prompt, so don't pipe it.
private-words: ## Add private words to the hashed word list (hidden prompt)
	@uv run python scripts/privacy_words.py

# Look at the file first: an image must show synthetic data only, and a font must come from its
# published source. FILE is a path from the repo root.
accept-binary: ## Record a reviewed binary file by its git blob id (FILE=path)
	@test -n '$(subst ','\'',$(FILE))' || { echo 'usage: make accept-binary FILE=path/to/file'; exit 2; }
	@uv run python scripts/reviewed_binaries.py '$(subst ','\'',$(FILE))'

tools: ## Install the pinned gitleaks, tflint and trivy into .tools/bin
	@scripts/install-tools.sh

public-check: ## Scan the whole git history for secrets, stray paths and private words
	@uv run python scripts/public_check.py

# CI has no private word list, so it checks secrets and paths only. Never use it as the local gate.
public-check-ci: ## The CI part of public-check: secrets and paths only
	@uv run python scripts/public_check.py --ci

hooks: ## Install the git pre-commit and pre-push hooks
	@uv run pre-commit install

setup: ## Install everything, including the test browser (some PCs need their own pnpm store flag)
	uv sync --all-packages
	pnpm -C web install --frozen-lockfile
	pnpm -C web exec playwright install chromium
	$(MAKE) tools
	$(MAKE) hooks

actionlint: ## Lint the GitHub Actions workflows
	uv run actionlint

# From this PC with the `aws login` profile, until CD deploys (deploy.yml runs the same script).
# Only a clean tree on main (the image is tagged with the last commit), and only after the
# environment's name is typed at the prompt. STATE_BUCKET comes from the shell or .env; the
# Terraform variables from TF_VAR_* or the git-ignored infra/live/terraform.tfvars.
deploy: ## Deploy to AWS from this PC after you type the environment's name (applies infra/live; costs money)
	@test -z "$$(git status --porcelain)" || { echo 'deploy: commit your changes first (the image is tagged with the last commit); nothing was run' >&2; exit 1; }
	@test "$$(git rev-parse --abbrev-ref HEAD)" = main || { echo 'deploy: deploy from main only; nothing was run' >&2; exit 1; }
	@printf 'Type the name of the environment to deploy (demo or prod): ' >&2; \
	read -r name || { name=; echo >&2; }; \
	case "$$name" in demo|prod) ;; *) echo 'deploy: that is not demo or prod; nothing was run' >&2; exit 1 ;; esac; \
	env -u ANTHROPIC_API_KEY DEPLOY_APPROVED=yes AWS_PROFILE=$(call quote,$(or $(AWS_PROFILE),nursing-ai)) \
		AWS_REGION=ap-southeast-2 STATE_BUCKET=$(call quote,$(STATE_BUCKET)) scripts/deploy.sh "$$name"

# Not part of `check`: the first run downloads several hundred MB of Terraform providers. It needs
# terraform on PATH and `make tools` (tflint, trivy), and never talks to AWS: the tests mock it.
infra-check: ## Format, validate, test, lint and scan the Terraform
	infra/scripts/check.sh
