# ADR-0005: "Prerequisite met" means an enrolment in that course strictly earlier

- **Status:** Accepted
- **Date:** 2026-12-19
- **Deciders:** Siyin

## Context
`courses.prerequisites` is a JSON array of course ids that must be *completed* before
registering. The data has no completion or pass status and no registration timestamp,
only `enrollments.course_date`.

## Decision
For enrolment *E* (participant *p*, course *C*, date *d*), prerequisite *P* is met if and
only if there is an enrolment for the **same participant** in *P* with
`course_date < d` (**strictly earlier**). Same-day or later enrolments do not count.
*Decided by Siyin.*

Further scope choices:
- **Direct prerequisites only.** A transitive gap is reported where it first occurs. For
  example, Henry (P008) took CS200 without CS100/CS101, so that row is flagged, but his
  CS201 is not, because he did take CS200 first.
- **Quarantined rows are excluded.** Their dates are unknown, so they can neither satisfy
  nor violate a prerequisite. Notably, P005's CS300 enrolment (id 21, invalid date) would
  otherwise also be a violation. After the CET resubmits, re-running the report picks it up.
- **Grain:** one output row per offending enrolment, listing *all* missing prerequisites.

## Consequences
- ✅ Simple, explainable rule; implemented as a set-based anti-join (`NOT EXISTS`).
- ⚠️ `course_date` is used as a stand-in for both "completed" and "registered". If the
  source later supplies completion status or registration timestamps, the rule should
  use them.
- ⚠️ Prerequisites are evaluated against the *current* course definition. If
  prerequisites change over time, use an SCD2 course dimension (Section 2).
