# ADR-0004: Keep participant names as submitted; flag drift instead of rewriting

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** Siyin

## Context
The same `participant_id` appears with different names in one file:
- P006: `Fiona Wong` ×3, `Fiona W` ×1
- P003: `Charlie Ng` ×3, `Charles Ng` ×1

## Options
1. **Keep as submitted and flag** (chosen)
2. Canonicalise to the most frequent spelling before loading
3. Reject the deviating rows

## Decision
Option 1. `participant_id` is the business key, so the name is a descriptive attribute.
Rewriting it at ingestion would destroy the evidence of what the CET actually submitted,
and "most frequent" is a heuristic that can be wrong: `Charles` vs `Charlie` could be a
typo or a different legal name. Rejecting would block legitimate enrolments over a
cosmetic issue.

This is the contract rule `participant_name_consistent` (severity `warning`). Each
deviating row is recorded in `ingestion_warnings` with its line, key and the usual name.
If the business later wants these rows blocked, change the rule's `severity` to `error`.
*Decided by Siyin.*

## Consequences
- ✅ Raw fidelity is preserved, and the issue is visible and actionable.
- ⚠️ Reports grouped by name could split one person into two. Always group by
  `participant_id`. Name mastering (for example, against a national ID registry) belongs
  in a Silver/Gold `dim_participant` (Section 2).
