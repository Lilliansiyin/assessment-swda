# Runbook

Day-to-day reference for the ingestion pipeline. For the overview, see the [README](../README.md).

## Make targets

Run `make` with no arguments to list every target.

| Target | What it does |
|---|---|
| `install` | `uv sync`: create `.venv` from `uv.lock` |
| `test` / `cov` | Tests / tests with coverage |
| `lint` / `format` | Check / auto-fix lint and formatting |
| `check` | `lint` + `test`. Run before every commit |
| `ci` | Exactly what CI runs |
| `rules` | Validate the contract and list its rules |
| `ingest` | Section 1: load `$(CSV)` into `$(DB)` using `$(CONTRACT)` (idempotent) |
| `report` / `report-full` | Section 3: compact view (missing prerequisites as course ids) / all columns, including names, unwrapped |
| `show-enrollments` / `show-rejected` / `show-warnings` / `show-logs` / `show-all` | Inspect tables |
| `reset-db` | Back to the as-delivered DB (courses kept; data, audit tables and run log cleared) |
| `demo` | `reset-db` → `ingest` → `report` |
| `clean` | Remove caches and build artefacts |

Variables can be overridden per call:

```bash
make ingest CSV=path/to/other.csv DB=/tmp/scratch.db CONTRACT=contracts/other.v1.yml
make ingest ARGS="--strict --param min_course_date=2010-01-01"
```

## CLI

```text
uv run cet-ingest --csv PATH --db PATH --contract PATH [--param NAME=VALUE ...] [--strict] [-v]
```

| Exit code | Meaning |
|---|---|
| 0 | Run completed (some rows may be quarantined) |
| 1 | `--strict` was given and rows were rejected (valid rows are still loaded) |
| 2 | File-level error (invalid contract or rule SQL, missing CSV/DB, non-SQLite or locked DB, header mismatch, missing table); nothing loaded, failed run logged when possible |

Pipeline logs are hidden by default; add `-v` to show them.

## Tables the pipeline writes

| Table | Written how | Content |
|---|---|---|
| `enrollments` | upsert on `enrollment_id` | Validated, typed rows |
| `rejected_enrollments` | replaced per source file | Rejected lines: raw record, all reasons, `run_id` |
| `ingestion_warnings` | replaced per source file | Warnings: contract warning rules on loaded rows, plus `previous_version_kept` when a rejected row's earlier version stays loaded; rule, message, `run_id` |
| `ingestion_logs` | **append-only** | Every run, success or failure: file SHA-256, contract@version, params, status, counts, timing, error |

```sql
-- Which run produced the current rejections for a file?
SELECT r.status, r.started_at, r.contract_version, x.source_line, x.reasons
FROM ingestion_logs r JOIN rejected_enrollments x USING (run_id)
WHERE r.source_file = 'enrolments.csv';
```

## Changing or adding a rule (YAML only)

Edit [`contracts/enrolments.v1.yml`](../contracts/enrolments.v1.yml) and bump its `version`:

- **Severity:** `severity: error | warning`.
- **Threshold:** edit `params`, or override it for one run with `--param`.
- **Row rule:** a SQL boolean over the row. The row violates the rule when the check is false.
  ```yaml
  - name: participant_id_format
    title: Bad id format
    type: row
    severity: error
    check: participant_id GLOB 'P[0-9][0-9][0-9]'
    message: "participant_id '{participant_id}' must look like P001"
  ```
- **Cross-row or lookup rule:** `type: batch` with a `query` over `staging` (it may join
  `courses`) that returns `_line` plus any columns the `message` uses.

Rule SQL can use typed columns, `<col>__raw` (the text as submitted), `_line` and
`:params`. Rules run read-only. Then run `make rules`, `make demo`, add a test in
`tests/test_rules.py`, and finish with `make check`.

## Viewing the DB in VS Code

- **Browse tables:** the **SQLite Viewer** extension (Florian Klampfer).
- **Run SQL:** the **SQLite** extension (alexcvzz): `Cmd+Shift+P` → *SQLite: Open
  Database*, then right-click a `.sql` file → *Run Query*.
- Close the database before `make ingest`, to avoid "database is locked" errors.
