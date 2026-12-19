# ADR-0003: YAML data contract with SQL rules and error/warning severities

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** Siyin

## Context
One bad row should not block a CET's whole submission, but bad data must not reach
`enrollments`, because it drives learning-credit disbursement. Operators also need to
re-run safely after a crash or a corrected resubmission.

Rules change more often than code: a severity is disputed (is a fee mismatch an error
or a warning?), a threshold moves (the date floor), a CET needs a different date format,
or a new check is requested. If rules live in code, each change needs a developer and a
release. Data owners should be able to read and review the rules themselves.

## Options considered
| Option | Verdict |
|---|---|
| Rules hard-coded in Python | Rejected: every change needs a release, and data owners can't review rules |
| YAML lists rule *names*, Python implements them | Rejected: thresholds become config, but new kinds of rule still need code |
| **YAML holds all rule logic, written in SQL** | **Chosen** |
| YAML with a Python-like expression language | Rejected: a home-grown language to secure, document and maintain, with poor cross-row support |
| Full ODCS v3 / Soda / Great Expectations | Rejected for now: more ceremony, and they check data after load. Our format borrows ODCS names, so migrating later is easy |

## Decision

### Contract layout ([`contracts/enrolments.v1.yml`](../../contracts/enrolments.v1.yml))
| Section | Purpose |
|---|---|
| `id`, `version`, `info` | Identity and ownership; the version changes whenever the rules change |
| `source` | CSV encoding and header policy (`exact`) |
| `target` | Table and upsert `key` (we write to the **existing `enrollments`** table, not the README's `enrolments`; *decided by Siyin*) |
| `params` | Named thresholds used in SQL as `:name`, overridable per run with `--param` |
| `schema` | Shape: columns, `logicalType` (`string/integer/number/date`), `required`, date `formats` |
| `quality` | Every rule: `type: row` (SQL boolean `check`) or `type: batch` (SQL `query` returning `_line`), `severity`, `message` template, `title`, ODCS-style `dimension` |

### Evaluation
1. **Schema:** each raw value is parsed according to `schema`. Any parse failure rejects
   the row and lists every bad field.
2. **Staging:** parsed rows are loaded into `temp.staging` (typed columns, a
   `<field>__raw` twin holding the submitted text, and `_line` = CSV line).
3. **Quality:** every rule runs against `staging`; batch rules may also join reference
   tables such as `courses`. A row rule *passes* when its check is NULL (SQL CHECK
   semantics; `required` covers missing values).
4. **Severity:**
   - Any `error` violation sends the row to `rejected_enrollments`, with every reason
     formatted as `"<rule|field>: <message>"`.
   - A `warning` violation still loads the row and records the finding in
     `ingestion_warnings`. Contract warnings are not recorded for rejected rows.
   - **Last good version wins** (*decided by Siyin*): if a rejected row's key is already
     loaded from an earlier submission, that version is kept rather than deleted, and the
     engine adds a `previous_version_kept` warning so reviewers know the target is older
     than the file.
5. **File-level failures stop the run (exit code 2, nothing loaded; the failed run is
   still logged):** an invalid contract or broken rule SQL, a header without exactly the
   schema columns (any order), a missing CSV or DB file, a non-SQLite or locked DB, or
   a target table missing contract columns. A row with more fields than the header is
   rejected at parse time.

### Rules in the enrolment contract
| Rule | Type | Severity |
|---|---|---|
| `positive_ids`, `non_negative_money`, `course_date_plausible` | row | error |
| `fee_fully_accounted` (`subsidy + credits_used = amount` ± tolerance): credits are disbursed from this table, so an unbalanced fee is never loaded | row | error |
| `unique_enrollment_id` (first occurrence wins), `course_exists` | batch | error |
| `existing_identity_unchanged`: an id already loaded for a different participant or course can't be overwritten; corrections to fee, date or name still upsert (*decided by Siyin*) | batch | error |
| `participant_name_consistent` ([ADR-0004](0004-preserve-participant-names.md)), `course_amount_consistent` | batch | warning |

### Safety of authored SQL
Rule SQL is reviewed configuration, but it is still sandboxed:
- A **SQLite authoriser** allows only `SELECT`, reads, function calls and recursive CTEs while rules run.
  `DELETE`, `UPDATE … RETURNING`, DDL, `ATTACH` and `PRAGMA` are all denied.
- `sqlite3` refuses to run more than one statement per call, so a rule can't chain
  `; DROP TABLE …`.
- Table and column names that the engine interpolates into SQL must be plain
  identifiers; the contract loader enforces this.
- The contract file itself is strictly validated (unknown keys, bad severities and
  missing `check`/`query` all fail fast) before the database is touched.

### Idempotency and atomicity
- Each file is written in **one transaction** (all or nothing).
- Target: `INSERT … ON CONFLICT(<target.key>) DO UPDATE` (upsert).
- Audit tables: delete-then-insert per `source_file`, so a corrected resubmission under
  the same file name clears the earlier rejections. The pipeline owns these tables and
  recreates them if their column layout changes, since re-running the source files
  rebuilds their contents.

### Audit log (`ingestion_logs`)
- **Append-only**, one row per run: `run_id`, source file and its **SHA-256**, contract
  `id`@`version`, the effective `params`, `status` (`success` / `failed`), counts,
  start/finish timestamps and `error`. This answers *which file content, under which
  rules, produced the data we hold*.
- A **successful** run's row commits in the same transaction as its data. A **failed**
  run (invalid contract, header mismatch, broken rule SQL, …) is logged in a separate
  transaction after the rollback, and then the error is re-raised. Logging never masks
  the original error. Logging is best-effort: it can't happen when the DB is missing,
  unreadable or locked, or when the log table's layout is outdated.
- `rejected_enrollments` and `ingestion_warnings` carry the `run_id` that produced them.
- Unlike the per-file audit tables, the run log is **history**: if its layout is outdated
  the run fails with an explicit error instead of dropping it, so it can be migrated
  deliberately.

## Consequences
- ✅ Changing a severity, a threshold, a date format or a message, or adding a new
  check, is a YAML-only change. The tests cover both a severity downgrade and a new
  YAML-only rule. `make rules` lists the rules currently in force.
- ✅ The rules are readable by data owners, and SQL carries over to a lakehouse
  (DLT expectations, dbt tests).
- ⚠️ SQL rules need SQL skills to write and review, so contract changes should go
  through code review like code. A new **logical type** or **date directive** still
  needs a code change.
- ⚠️ `enrollment_id` is assumed globally unique. With many CETs the key should become
  `(cet_id, source_enrollment_id)` (see Section 2); in the contract that is a
  `target.key` change.
- ⚠️ `fee_fully_accounted` assumes no partial self-payment (no sample row violates it). If
  the business allows it, downgrade the rule to `warning`, a one-line contract change.
- ⚠️ The price-outlier rule only compares fees within one batch. A proper check would
  join a governed course price list, which is just another batch rule.
