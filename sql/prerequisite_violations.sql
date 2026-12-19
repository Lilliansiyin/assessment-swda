-- =====================================================================================
-- Section 3: Participants who registered for a course without meeting its prerequisites
-- =====================================================================================
-- Dialect : SQLite >= 3.44 (json_each, json_group_array, ORDER BY inside aggregates)
-- Grain   : one row per offending ENROLMENT (a participant can appear more than once)
--
-- Business rule (docs/adr/0005-prerequisite-completion-semantics.md):
--   A prerequisite P of course C is "met" for enrolment E only if the SAME participant
--   has an enrolment in P whose course_date is STRICTLY EARLIER than E.course_date.
--   Same-day or later enrolments in P do not count, and neither do other participants'.
--
-- Scope / caveats:
--   * Only DIRECT prerequisites are checked (C -> P). Transitive gaps surface on the
--     enrolment where the gap first occurs, e.g. a learner who skipped CS100 before CS200
--     is reported on CS200, not again on CS201/CS300.
--   * Rows quarantined by the ingestion pipeline (rejected_enrollments) are NOT evaluated,
--     because their course_date is unknown/untrusted.
--   * course_date is stored as ISO-8601 text by the pipeline, so '<' is chronological.
-- =====================================================================================

WITH required_prerequisites AS (
    -- Explode the JSON array: one row per (enrolment, required prerequisite course).
    -- Courses with NULL / '[]' prerequisites produce no rows and so can never violate.
    SELECT
        e.enrollment_id,
        e.participant_id,
        e.participant_name,
        e.course_id,
        e.course_date,
        CAST(p.value AS INTEGER) AS prerequisite_course_id
    FROM enrollments AS e
    JOIN courses     AS c ON c.course_id = e.course_id
    JOIN json_each(c.prerequisites) AS p           -- table-valued function (lateral)
    WHERE c.prerequisites IS NOT NULL
      AND json_valid(c.prerequisites)              -- guard against malformed reference data
),

unmet_prerequisites AS (
    -- Anti-join: keep a requirement only if no qualifying earlier completion exists.
    SELECT rp.*
    FROM required_prerequisites AS rp
    WHERE NOT EXISTS (
        SELECT 1
        FROM enrollments AS done
        WHERE done.participant_id = rp.participant_id
          AND done.course_id      = rp.prerequisite_course_id
          AND done.course_date    < rp.course_date
    )
)

SELECT
    u.participant_id,
    u.participant_name,
    u.enrollment_id,
    u.course_id,
    c.name                                                           AS course_name,
    u.course_date,
    json_group_array(u.prerequisite_course_id ORDER BY u.prerequisite_course_id)
                                                                     AS missing_prerequisite_ids,
    group_concat(pc.name, '; ' ORDER BY u.prerequisite_course_id)    AS missing_prerequisite_names
FROM unmet_prerequisites AS u
JOIN courses             AS c  ON c.course_id  = u.course_id
LEFT JOIN courses        AS pc ON pc.course_id = u.prerequisite_course_id  -- LEFT: tolerate dangling ids
GROUP BY
    u.participant_id, u.participant_name, u.enrollment_id, u.course_id, c.name, u.course_date
ORDER BY
    u.participant_id, u.course_date, u.enrollment_id;
