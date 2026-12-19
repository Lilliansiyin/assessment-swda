# Section 2: Database design (Medallion: Bronze → Silver → Gold)

## 0. Design drivers (from the sample data)

| Observation | Implication |
|---|---|
| 5 date layouts, an impossible date (`2023-02-29`) and an implausible one (`1900-06-10`) | Bronze keeps **raw strings**; parsing + quarantine happen in Silver |
| Same `participant_id`, different names (`Fiona W`, `Charles Ng`) | Names are attributes, not keys; master them in a participant dimension |
| Course 1 fee is 500, except one row at 750 | Fees need a governed reference, not trust in each submission |
| `prerequisites` stored as a JSON string | Fine for transport; normalise into a bridge table for querying |
| `enrollment_id` 1..34 from *one* CET | Ids are only unique per CET, so the natural key includes `cet_id` |
| CETs resubmit corrections; files can be uploaded twice | Silver needs explicit **deduplication** rules (§1.2) |

## 1. Layer model

```mermaid
flowchart LR
  subgraph Sources
    CSV[CET CSV submissions]
    CAT[Course catalogue]
  end
  subgraph Bronze["Bronze · raw, append-only"]
    B1[bronze_enrolment_submission]
    B2[bronze_course_snapshot]
  end
  subgraph Silver["Silver · typed, validated, deduplicated"]
    S1[silver_enrolment]
    Q[quarantine_enrolment]
    S2[silver_course SCD2]
    S3[silver_course_prerequisite]
    S4[silver_participant]
  end
  subgraph Gold["Gold · star schema + marts"]
    F[fact_enrolment]
    D[dim_participant / dim_course / dim_date / dim_cet]
    BR[bridge_course_prerequisite]
    M[marts]
  end
  CSV --> B1 --> S1
  B1 -.rejects.-> Q
  CAT --> B2 --> S2 --> S3
  S1 --> S4
  S1 --> F
  S2 --> D
  S4 --> D
  S3 --> BR
  F --> M
  BR --> M
```

### 1.1 Bronze: "what exactly did we receive?"
A lossless, replayable copy of every submission. If a Silver rule proves wrong, rebuild
Silver from Bronze; there's no need to ask CETs to resubmit.

| Column(s) | Type | Purpose |
|---|---|---|
| all source columns | STRING | As submitted, no casting (schema-on-read) |
| `_cet_id` | STRING | Submitting CET (from the upload channel, not the file body) |
| `_source_file`, `_source_line` | STRING, INT | Row-level lineage |
| `_file_sha256` | STRING | Detects re-uploaded files |
| `_batch_id`, `_ingested_at` | STRING, TIMESTAMP | Run lineage (Section 1: `ingestion_logs.run_id`) |

**Transform:** none, only metadata columns are added · **Write:** append-only, partitioned by ingest date ·
**Checks:** file-level only (a failed file goes to `landing/rejected/` and the CET is notified).

### 1.2 Silver: "what is true, cleanly typed?"
Typed, validated, **deduplicated** entities. The Section 1 data contract
([`contracts/enrolments.v1.yml`](../contracts/enrolments.v1.yml)) applies here.

| Table | Grain / key | Key transformations |
|---|---|---|
| `silver_enrolment` | one enrolment; natural key `(cet_id, source_enrollment_id)`, surrogate `enrolment_sk` | Cast types, dates → `DATE`, trim strings, money → `DECIMAL(12,2)`, dedupe (below) |
| `quarantine_enrolment` | one rejected Bronze row | Raw values + `reasons[]` + lineage; feeds the CET feedback loop |
| `silver_course` | one course *version* (SCD2) | Prerequisites and fees change; judge each enrolment by the rules *at registration time* |
| `silver_course_prerequisite` | `(course_id, prerequisite_course_id, valid_from)` | Explode the JSON array; no self-reference; **no cycles** (DAG) |
| `silver_participant` | `participant_id` | Canonical name (registry > latest > most frequent); keep `name_variants[]` (ADR-0004) |

#### Deduplication

| Level | Example | Detected by | Action |
|---|---|---|---|
| **File** | Same file uploaded twice | `_file_sha256` seen before | Skip (Bronze still records it) |
| **Exact row** | Identical row repeated | Hash of all business columns | Keep one |
| **Correction** | CET resubmits enrolment 12 with a fixed fee | Same `(cet_id, source_enrollment_id)` | **Latest wins**; keep superseded versions as history |
| **In-batch conflict** | Same id twice in one file | Same natural key in a batch | Reject later rows (§1 rule `unique_enrollment_id`) |
| **Business duplicate** | Same participant, course and date under different ids or CETs | `(participant_id, course_id, course_date)` | **Flag, don't drop:** a re-take is fine, a double credit claim is a finance risk |

```sql
-- Correction handling: keep the latest version per natural key, then upsert into Silver
MERGE INTO silver_enrolment t
USING (
  SELECT * FROM (
    SELECT *, ROW_NUMBER() OVER (
             PARTITION BY cet_id, source_enrollment_id
             ORDER BY _ingested_at DESC, _source_line DESC) AS rn
    FROM bronze_enrolment_validated            -- this batch, after contract checks
  ) WHERE rn = 1
) s
ON t.cet_id = s.cet_id AND t.source_enrollment_id = s.source_enrollment_id
WHEN MATCHED AND s._ingested_at > t._ingested_at THEN UPDATE SET *
WHEN NOT MATCHED THEN INSERT *;
```

### 1.3 Gold: "what does the business ask?"
Consumption-optimised models. Logic here is *derived*, never *corrective*.

**Star schema** (Kimball). The grain is **one enrolment event**.

```mermaid
erDiagram
  dim_participant ||--o{ fact_enrolment : "enrols"
  dim_course      ||--o{ fact_enrolment : "is taken in"
  dim_date        ||--o{ fact_enrolment : "on"
  dim_cet         ||--o{ fact_enrolment : "submitted by"
  dim_course      ||--o{ bridge_course_prerequisite : "requires"

  fact_enrolment {
    bigint  enrolment_sk PK
    bigint  participant_sk FK
    bigint  course_sk FK
    int     date_sk FK
    int     cet_sk FK
    decimal amount
    decimal subsidy
    decimal credits_used
    boolean prerequisites_met_flag
  }
  dim_participant {
    bigint participant_sk PK
    string participant_id
    string canonical_name
  }
  dim_course {
    bigint course_sk PK
    int    course_id
    string name
    date   valid_from
    date   valid_to
  }
  dim_date {
    int  date_sk PK
    date date
    int  month
    int  quarter
    int  fiscal_year
  }
  dim_cet {
    int    cet_sk PK
    string cet_id
    string cet_name
  }
  bridge_course_prerequisite {
    bigint course_sk FK
    int    prerequisite_course_id
  }
```

**Marts** for heavy recurring questions:
- `mart_credit_disbursement_monthly`: disbursements by CET, course and month.
- `mart_prerequisite_violation`: the Section 3 report, materialised once per load.

## 2. Many-to-many relationships

| Relationship | Resolved by | Notes |
|---|---|---|
| **Participant ↔ Course** | `fact_enrolment`, an associative entity with its own attributes (date, fee, subsidy, credits) | Grain = enrolment *event*, so re-takes are allowed (P006 takes course 2 twice); suspected duplicates are flagged (§1.2) |
| **Course ↔ Course** (prerequisites) | Bridge `course_prerequisite(course_id, prerequisite_course_id, valid_from, valid_to)` with FKs to `course` | The JSON string has no FKs (`[99]` passes), no index and no history. With the bridge, §3 becomes an indexed join (the submitted SQL uses `json_each` only because of the given schema) |

## 3. Data quality checks between layers

| Gate | Check | On failure | In Section 1 |
|---|---|---|---|
| Source → Bronze | File readable, header matches the contract, no ragged rows | Fail file / reject row | ✅ |
| | File has data rows | Alert | — (a header-only file loads 0 rows) |
| | Duplicate file (SHA-256 seen before) | Skip | Hash logged in `ingestion_logs` |
| Bronze → Silver | Types; ids > 0; money ≥ 0 | Reject row | ✅ |
| | Accepted date layout, real calendar date, ≥ floor (≤ today + N) | Reject row | ✅ (no upper bound) |
| | `subsidy + credits_used = amount` | Reject row | ✅ |
| | `course_id` exists | Reject row | ✅ |
| | Natural key unique in batch; latest wins across batches | Reject / dedupe | ✅ in-batch |
| | Existing id not repointed to another participant/course | Reject row | ✅ |
| | Name drift; fee vs schedule; subsidy cap; credit balance | Warn / reject (policy) | Name drift, modal fee |
| | Prerequisites: valid JSON, no self-reference, acyclic | Reject course version | — |
| Silver → Gold | Row reconciliation: Bronze = Silver + quarantine (per batch) | Fail load | — |
| | Financial reconciliation: Σ credits Gold = Silver | Fail load | — |
| | No orphan FKs (fall back to an "unknown" member); grain unique | Fail load | — |
| | Freshness / volume anomaly per CET | Alert | — |

In a lakehouse these become declarative expectations (DLT, dbt tests). The §1 contract
maps directly: `error` → `expect_or_drop` into quarantine, `warning` → `expect`.

## 4. Gold performance

| Technique | Why |
|---|---|
| Star schema, integer surrogate keys | Narrow, predictable joins that BI tools understand |
| Pre-computed `prerequisites_met_flag`, violation mart | The anti-join runs at load time, not on every query |
| Columnar storage (Delta/Parquet), partitioned by `course_date` month | Most questions are time-bounded; avoid over-partitioning (small files) |
| Clustering / Z-order on `participant_id`, `course_id`, `cet_id` | Data skipping on common filters and joins |
| Aggregates / materialised views, refreshed incrementally | Fast dashboard KPIs |
| Selective denormalisation (`course_name`, `cet_name` in marts) | Read far more often than written |
| `DATE` and `DECIMAL(12,2)` types | Floats accumulate rounding error in financial sums |
| SQLite scope: index `enrollments(participant_id, course_id, course_date)` | Covers the Section 3 anti-join |

## 5. Open questions for the business

- Is `course_date` the start, registration or completion date? (Affects ADR-0005.)
- Is there an authoritative participant registry (e.g. NRIC) to master names against?
- Is there a governed fee schedule per course and CET?
- Do corrections arrive as full-file resubmissions or deltas, and can a CET withdraw an
  enrolment (which needs a tombstone in Silver)?
