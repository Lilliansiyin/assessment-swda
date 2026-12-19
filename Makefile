# Developer shortcuts for the CET ingestion project.
# Run `make` or `make help` to list targets. Compatible with GNU Make 3.81 (macOS default).
#
# Override inputs on the command line, e.g.:
#   make ingest CSV=path/to/other.csv DB=/tmp/test.db
#   make ingest CONTRACT=contracts/other.v1.yml
#   make ingest ARGS="--strict --param min_course_date=2010-01-01"

CSV      ?= data/enrolments.csv
DB       ?= data/courses.db
CONTRACT ?= contracts/enrolments.v1.yml
ARGS     ?=

UV      := uv
REPORT  := sql/prerequisite_violations.sql

# sqlite3 output as box tables; long text wraps at word boundaries inside its cell
# instead of the terminal wrapping the whole row (needs sqlite3 >= 3.38).
SQLITE      := sqlite3 -cmd ".mode box --wrap 40 --wordwrap on"
SQLITE_WIDE := sqlite3 -cmd ".mode box --wrap 0"

# Stage banner, e.g. `$(call banner,Section 1: ingest)`. Coloured only on a terminal,
# so piping to a file or CI log stays free of escape codes.
banner = @if [ -t 1 ]; then printf '\n\033[1;36m==> %s\033[0m\n' "$(1)"; \
	else printf '\n==> %s\n' "$(1)"; fi

.DEFAULT_GOAL := help
.PHONY: help install lint format test cov check ci rules ingest report report-full \
        show-enrollments show-rejected show-warnings show-logs show-all reset-db demo clean

help: ## Show this help
	@echo "Usage: make <target> [CSV=...] [DB=...] [CONTRACT=...] [ARGS=...]"
	@echo ""
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | \
		awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-18s\033[0m %s\n", $$1, $$2}'

# ---- Setup ------------------------------------------------------------------------------

install: ## Create .venv from uv.lock (installs Python if needed)
	$(UV) sync

# ---- Quality ----------------------------------------------------------------------------

lint: ## Lint and check formatting (no changes made)
	$(UV) run ruff check .
	$(UV) run ruff format --check .

format: ## Auto-fix lint issues and format code
	$(UV) run ruff check --fix .
	$(UV) run ruff format .

test: ## Run the test suite
	$(UV) run pytest -q

cov: ## Run tests with a line-coverage report
	$(UV) run pytest --cov=cet_ingest --cov-report=term-missing

check: lint test ## Lint + test (run before every commit)

ci: ## What CI runs: locked install, lint, tests with coverage
	$(UV) sync --locked
	$(MAKE) lint
	$(MAKE) cov

# ---- Section 1: ingestion ---------------------------------------------------------------

rules: ## List the quality rules in $(CONTRACT) (validates the contract)
	$(call banner,Rules in $(CONTRACT))
	@$(UV) run --quiet python -m cet_ingest.contract $(CONTRACT)

ingest: ## Section 1: ingest $(CSV) into $(DB) using $(CONTRACT) (idempotent)
	$(call banner,Section 1: ingest $(CSV) -> $(DB))
	@$(UV) run --quiet cet-ingest --csv $(CSV) --db $(DB) --contract $(CONTRACT) $(ARGS)

reset-db: ## Reset $(DB) to as-delivered state (empty enrollments, no audit tables or ingestion log)
	$(call banner,Reset $(DB))
	@sqlite3 $(DB) "DELETE FROM enrollments; \
		DROP TABLE IF EXISTS rejected_enrollments; \
		DROP TABLE IF EXISTS ingestion_warnings; \
		DROP TABLE IF EXISTS ingestion_logs;"
	@echo "enrollments emptied; audit tables and ingestion log dropped (courses kept)."

# ---- Section 3: reporting ---------------------------------------------------------------

# The compact view wraps the unchanged report SQL in a temp view and keeps it short:
# missing prerequisites as course ids ("1, 2"), not names; report-full shows everything.
report: ## Section 3: prerequisite violations (compact, fits ~100 columns)
	$(call banner,Section 3: participants enrolled without meeting prerequisites)
	@{ echo "CREATE TEMP VIEW prerequisite_violations AS"; cat $(REPORT); \
	   echo "SELECT participant_id AS participant, participant_name AS name,"; \
	   echo "       enrollment_id AS id, course_name AS course, course_date AS date,"; \
	   echo "       replace(trim(missing_prerequisite_ids, '[]'), ',', ', ')"; \
	   echo "           AS \"missing course ids\""; \
	   echo "FROM prerequisite_violations;"; \
	 } | sqlite3 -cmd ".mode box --wrap 32 --wordwrap on" $(DB)

report-full: ## Section 3: all report columns, unwrapped (needs a wide terminal)
	$(call banner,Section 3: full report output)
	@$(SQLITE_WIDE) $(DB) < $(REPORT)

# ---- Inspect the database ---------------------------------------------------------------

show-enrollments: ## Show loaded enrollments
	$(call banner,enrollments)
	@$(SQLITE) $(DB) "SELECT enrollment_id AS id, participant_id AS participant, \
		participant_name AS name, course_id AS course, course_date AS date, \
		amount, subsidy, credits_used AS credits FROM enrollments ORDER BY enrollment_id;"

show-rejected: ## Show quarantined rows and reasons
	$(call banner,rejected_enrollments (not loaded))
	@$(SQLITE) $(DB) "SELECT source_line AS line, record_key AS id, \
		json_extract(raw_record, '$$.course_date') AS submitted_date, \
		(SELECT group_concat(value, char(10)) FROM json_each(reasons)) AS reasons \
		FROM rejected_enrollments ORDER BY source_line;"

show-warnings: ## Show data-quality warnings (rows loaded but flagged)
	$(call banner,ingestion_warnings (loaded, review recommended))
	@$(SQLITE) $(DB) "SELECT rule, source_line AS line, record_key AS id, message \
		FROM ingestion_warnings ORDER BY rule, source_line;"

# Two tables to fit ~100 columns: a run summary (counts = read/loaded/rejected/warnings),
# then the full error text of failed runs (prints nothing when there are none).
show-logs: ## Show the ingestion log, one row per run (newest first), and errors of failed runs
	$(call banner,ingestion_logs (audit log, newest first))
	@$(SQLITE) $(DB) "SELECT substr(run_id, 1, 8) AS run, source_file AS file, \
		contract_id || '@' || contract_version AS contract, status, \
		coalesce(rows_read || '/' || rows_loaded || '/' || rows_rejected || '/' || warnings, '-') \
			AS \"r/l/rj/w\", replace(substr(started_at, 1, 19), 'T', ' ') AS started_utc \
		FROM ingestion_logs ORDER BY started_at DESC;"
	@sqlite3 -cmd ".mode box --wrap 80 --wordwrap on" $(DB) "SELECT substr(run_id, 1, 8) AS run, \
		error AS \"failed run error\" FROM ingestion_logs WHERE status = 'failed' \
		ORDER BY started_at DESC;"

show-all: show-enrollments show-rejected show-warnings show-logs ## Show enrollments, rejections, warnings and ingestion log

# ---- End to end -------------------------------------------------------------------------

demo: reset-db ingest report ## Fresh end-to-end run: reset -> ingest -> report

clean: ## Remove caches and build artefacts (keeps .venv and data)
	rm -rf .pytest_cache .ruff_cache .coverage htmlcov dist build
	find . -type d -name __pycache__ -not -path './.venv/*' -exec rm -rf {} +
