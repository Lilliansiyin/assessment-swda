# How I used AI on this assignment

**Tool:** Claude Code (Claude Opus), working as a pair programmer in this repository.

**Summary:** I treated the AI like a capable junior engineer. It did the discovery,
drafting and test-first implementation. I set the engineering constraints, made every
design decision, challenged its output in review, and required evidence (tests and real
runs) before accepting anything. Every decision is traceable to an ADR with me as decider.

---

## 1. Operating model

| Principle | How I applied it |
|---|---|
| **Constrain before generating** | My opening brief fixed the standards up front: uv, TDD, ADRs and a README for other engineers, and *"if anything is unclear, ask me; do not assume"* |
| **Humans own decisions** | The AI had to surface ambiguities as explicit questions with options and trade-offs. I chose, and the choice was recorded in an ADR |
| **Review for judgement, not only correctness** | Most of my input was challenge: extensibility, scale, breadth of analysis, clarity for readers |
| **Trust evidence, not prose** | Tests before code, expected results derived by hand, every change run end-to-end on the real data |


## 2. Decisions: AI proposal vs my call

The AI found the data issues first (5 date layouts, an impossible and an implausible
date, name drift, fee outliers, and the `enrolments`/`enrollments` table mismatch), then
asked about each one.

| Question | AI recommendation | My decision | Record |
|---|---|---|---|
| Invalid / implausible dates | Quarantine | Accepted | ADR-0003 |
| Ambiguous `01-02-2024` | Day-first | Accepted | ADR-0002 |
| Participant name variants | Keep + flag, or canonicalise | Keep as submitted + flag | ADR-0004 |
| Target table name | Existing `enrollments` | Accepted | ADR-0003 |
| "Completed a prerequisite" with no completion data | Strictly earlier `course_date` | Accepted | ADR-0005 |
| Rule split once rules moved to YAML | Hybrid: YAML config + Python rule registry | **Overrode:** all rule logic in YAML, as SQL | ADR-0003 |
| Meaning of "audit log" | -- | Append-only to `ingestion_logs`, one row per run | ADR-0003 |
| Resubmitted row now invalid, older version loaded | Keep last good + warn | Accepted | ADR-0003 |
| Incoming id already loaded for another participant | Reject via a YAML rule | Accepted (`existing_identity_unchanged`) | ADR-0003 |

## 3. How the output was verified

- **Test-first throughout:** 108 tests at ~98% coverage, lint, and `make ci` matching CI.
- **Independent expectations:** the Section 3 result (enrolments 10, 11, 13, 28) was
  derived by hand from the CSV before the SQL was written; the test asserts that exact set.
- **Same results across refactors:** after the move to a YAML contract the sample still
  gives 32 loaded / 2 rejected / 4 warnings, and the report is unchanged.
- **Defects caught by this discipline:**
  - Two test-isolation bugs: fixtures inherited a previously loaded DB. Now fixed
    generically, so a future table can't leak into tests.
  - A raw traceback on a missing CSV.
  - A mistyped `--db` path silently creating an empty database.
  - The risk of executing rule text from YAML, mitigated with the read-only authoriser.
  - Expected output in the README that had been paraphrased, replaced with the verbatim output.
  - In a final full review (an independent agent cross-checked every doc claim against the
    code, and edge cases were probed on a scratch DB): ragged rows accepted silently, a
    resubmission leaving stale data unreported, an id overwrite across participants, a
    non-SQLite `--db` exiting 1 like `--strict`, and doc drift (SQLite minimum 3.44, not
    3.38; counts in ADR-0004; exit-code wording). All fixed with tests first.
- **What I didn't delegate:** design decisions, the scope and structure of each section,
  and sign-off. The AI drafted the wording; I reviewed and directed every revision.
