# ADR-0002: Parse `course_date` with contract-listed formats (day-first); plausibility as a rule

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** Siyin

## Context
The sample mixes five layouts in a single column:

| Layout | Example |
|---|---|
| `YYYY-MM-DD` | `2024-01-15` |
| `YYYY/MM/DD` | `2024/02/01` |
| `DD/MM/YYYY` | `15/01/2024` |
| `DD-MM-YYYY` | `01-02-2024` |
| `DD Mon YYYY` | `20 Jan 2024` |

Values such as `01-02-2024` or `01-04-2024` are **ambiguous** (1 Feb or 2 Jan?). There
are also values that are syntactically fine but wrong:
- `2023-02-29`: no such date (2023 is not a leap year).
- `1900-06-10`: a real date, but not a plausible course date.

## Decision
1. **The contract lists the accepted formats** (`schema[].formats` in
   `contracts/enrolments.v1.yml`). The parser (`dates.py`) compiles each strptime format
   into an anchored regex. That separates "known layout but impossible date" from
   "layout not accepted", and stops strptime from leniently accepting odd input.
   There is no fallback to a "guess the format" library.
2. **Ambiguous numeric dates are read day-first**, by listing only day-first numeric
   layouts. Evidence: the unambiguous rows in the same layouts are day-first
   (`20/02/2024`, `20-05-2024`, `25/05/2024`), and the data comes from a Singapore context
   (DD/MM/YYYY convention). *Decided by Siyin.*
3. **Plausibility is a business rule, not parsing.** It is the SQL rule
   `course_date_plausible` (`course_date >= :min_course_date`, default `2000-01-01`),
   adjustable with `--param min_course_date=…`.
4. Dates are stored as **ISO-8601 text** (`YYYY-MM-DD`), so string comparison in SQLite
   is chronological (the plausibility rule and Section 3 depend on this).

## Consequences
- ✅ A CET with a different convention needs only a different `formats` list in its
  contract, with no code change.
- ⚠️ If a CET genuinely submits month-first dates under this contract, they are silently
  misread whenever day <= 12. Mitigation: agree each CET's formats in its contract and,
  ideally, require ISO-8601 in the submission template.
- ⚠️ Supported strptime directives are deliberately limited (`%Y %m %d %b %B`); the
  contract loader rejects anything else.
