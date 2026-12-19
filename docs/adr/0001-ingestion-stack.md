# ADR-0001: Ingestion stack — Python std-lib (`csv`, `sqlite3`) + YAML contract (PyYAML, pydantic), managed by uv

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** Siyin

## Context
A CET submits a small CSV (34 rows in the sample) that must land in an existing SQLite
database. The value of the pipeline lies in **validation and traceability**: every row
that is not loaded must say *why*, so the CET can fix and resubmit it. The rules
(severities, thresholds, accepted formats) must be **changeable without a code release**
(see [ADR-0003](0003-data-contract-and-severities.md)). Throughput is not a concern at
this scale.

## Options considered
| Option | Pros | Cons |
|---|---|---|
| **std-lib `csv` + `sqlite3`, rules in a YAML contract (PyYAML + pydantic)** | Few dependencies; rules are config; SQL rules run natively in SQLite; per-row reasons | A small rule engine to own and test |
| pandas | Familiar; `to_sql` | Vectorised casting hides *which* row failed and why; heavy; `to_sql` has no UPSERT |
| polars | Fast, strict types | Overkill for KB-sized files; needs an extra step to write to SQLite |
| PySpark | Scales out; the native lakehouse engine (Databricks/EMR/Glue); Spark SQL can run the same contract rules | Overkill for 34 rows. SQLite is reachable only via JDBC: no upsert, no single transaction across target + audit tables, and parallel writers hit SQLite's single-writer lock. Adds a JVM/Java to install and ~10 s session start-up to every test and CI run |
| Soda Core / Great Expectations / datacontract-cli | Off-the-shelf checks and reporting | Check data *after* load, so they don't fit reject-before-load quarantine; heavy dependencies |

## Decision
- **I/O:** the standard library (`csv`, `sqlite3`).
- **Rules:** a YAML data contract in `contracts/`, loaded with `yaml.safe_load`.
  **pydantic v2** validates the contract file itself; it is no longer used for data rows.
  SQLite evaluates the SQL rules directly over a temp staging table.
- **Tooling:**
  - **uv:** lockfile, reproducible environment, `uv run`.
  - **pytest:** TDD, 98% coverage.
  - **ruff:** lint and format.
  - **Makefile:** the single entry point for common commands (`make check`, `make ingest`,
    `make rules`, `make report`, …). GitHub Actions CI calls the same targets, so local
    runs and CI cannot drift apart.

## When to switch to PySpark
Switch once **volume outgrows one machine** (roughly tens of GB per batch) or the
**target becomes the lakehouse** (Delta/Iceberg Bronze → Silver, see Section 2). Only the
engine changes; the contract stays the same:

| Contract part | SQLite engine (today) | Spark engine |
|---|---|---|
| `schema` (types, date `formats`) | `coercion.py` | `try_cast` / `coalesce(try_to_date(col, fmt) …)` |
| `quality` row rules (`check`) | `WHERE NOT coalesce((check), 1)` on `temp.staging` (NULL passes) | `df.filter(~coalesce(expr(check), lit(True)))` |
| `quality` batch rules (`query`) | SQL on `temp.staging` | `spark.sql(query)` on temp view `staging` |
| Severities | rejected / warnings tables | quarantine and warning Delta tables, or DLT `expect_or_drop` / `expect` |
| Upsert + audit atomicity | one SQLite transaction | Delta `MERGE` + an append-only log table |

## Consequences
- ✅ Each rejection carries precise reasons, such as `course_date: '2023-02-29' is not a valid calendar date`.
- ✅ Two runtime dependencies (PyYAML, pydantic). Runs anywhere with Python 3.12+.
- ⚠️ For multi-GB files, move to a streaming/columnar engine. The same contract maps
  naturally onto Spark SQL or DLT expectations (see Section 2).
