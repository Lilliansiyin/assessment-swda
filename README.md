# CET Enrolment Ingestion: Senior Data Engineer Tech Challenge

## 1. Solution architecture

```mermaid
flowchart LR
  CSV[CET CSV<br/>submissions] --> BRZ

  subgraph S2["§2 Medallion design"]
    BRZ[(Bronze<br/>raw · append-only)] --> V
    V{{"§1 Data contract<br/>YAML · SQL rules"}} -->|valid · deduplicated| SLV[(Silver<br/>typed · conformed)]
    SLV --> GLD[(Gold<br/>star schema · marts)]
  end

  V -->|error| Q[(Quarantine<br/>→ CET feedback)]
  V -.->|every run| LOG[(Ingestion log)]
  GLD --> RPT[§3 Prerequisite<br/>violation report]
  CRS[(Courses<br/>200M)] --> ML[§4 Skills enrichment<br/>Batch Transform + endpoint] --> GLD
```

| Section | Status | In one line |
|---|---|---|
| §1 Ingestion | **Built** | A YAML data contract (schema + SQL rules, `error`/`warning`) drives validation; atomic, re-runnable loads into SQLite; quarantine and run log |
| §2 Database design | Design | Bronze → Silver (dedup, quarantine) → Gold star schema |
| §3 SQL report | **Built** | Participants who enrolled without an earlier completed prerequisite |
| §4 ML at scale | Design | Fix a serial, one-record client: reduce work, batch, parallelise, Batch Transform |

**Stack:** Python 3.12+ (3.13 pinned), `csv`/`sqlite3`, PyYAML, pydantic, uv, pytest (108 tests), ruff,
make, GitHub Actions. Why not PySpark yet: [ADR-0001](docs/adr/0001-ingestion-stack.md).

## 2. Quick start

Needs [uv](https://docs.astral.sh/uv/), `make` and `sqlite3` ≥ 3.44 (`make` and
`sqlite3` ship with macOS).

```bash
make install   # set up .venv
make test      # run the tests
make demo      # reset DB -> ingest (Section 1) -> report (Section 3)
```

Expected output (the run id changes on every run):

```text
==> Reset data/courses.db
enrollments emptied; audit tables and ingestion log dropped (courses kept).

==> Section 1: ingest data/enrolments.csv -> data/courses.db
Ingestion summary: enrolments.csv
=================================
  Run id     deda8f891f1246ba97936a8c021503ef   -> ingestion_logs
  Rows read     34
  Loaded        32   -> enrollments
  Rejected       2   -> rejected_enrollments
  Warnings       4   -> ingestion_warnings

Rejected rows (not loaded; CET should fix and resubmit)
  line 22   enrollment_id 21
      course_date: '2023-02-29' is not a valid calendar date
  line 27   enrollment_id 26
      course_date_plausible: course_date '1900-06-10' is before the plausibility floor 2000-01-01

Warnings (review recommended)
  Price outlier    line 13   enrollment_id 12
      course 1: amount 750.00 differs from usual 500.00
  Name drift       line 20   enrollment_id 19
      participant P006: name 'Fiona W' differs from usual name 'Fiona Wong'
  Price outlier    line 24   enrollment_id 23
      course 3: amount 900.00 differs from usual 750.00
  Name drift       line 35   enrollment_id 34
      participant P003: name 'Charles Ng' differs from usual name 'Charlie Ng'

==> Section 3: participants enrolled without meeting prerequisites
╭─────────────┬────────────┬────┬──────────────────┬────────────┬────────────────────╮
│ participant │    name    │ id │      course      │    date    │ missing course ids │
╞═════════════╪════════════╪════╪══════════════════╪════════════╪════════════════════╡
│ P002        │ Bob Lee    │ 10 │ CS200 Databases  │ 2024-03-05 │ 2                  │
│ P005        │ Edward Goh │ 11 │ CS201 Networking │ 2024-03-15 │ 3                  │
│ P008        │ Henry Teo  │ 13 │ CS200 Databases  │ 2024-03-25 │ 1, 2               │
│ P009        │ Irene Chua │ 28 │ CS300 Systems    │ 2024-06-20 │ 4                  │
╰─────────────┴────────────┴────┴──────────────────┴────────────┴────────────────────╯
```

More commands (`make rules`, `make show-logs`, CLI flags, how to add a rule):
**[docs/RUNBOOK.md](docs/RUNBOOK.md)**.

## 3. Solutions

### Section 1: Data ingestion pipeline
[`src/cet_ingest/`](src/cet_ingest) runs the rules in
[`contracts/enrolments.v1.yml`](contracts/enrolments.v1.yml). Changing a rule needs no
code change ([ADR-0003](docs/adr/0003-data-contract-and-severities.md)).

| Issue in the sample | Rows | Handling |
|---|---|---|
| 5 date layouts; ambiguous `01-02-2024` | many | Day-first → ISO ([ADR-0002](docs/adr/0002-date-parsing-day-first.md)) |
| Impossible `2023-02-29`, implausible `1900-06-10` | 21, 26 | Rejected |
| Name drift (`Fiona W`, `Charles Ng`) | 19, 34 | Loaded + warning ([ADR-0004](docs/adr/0004-preserve-participant-names.md)) |
| Fee differs from the course's usual fee | 12, 23 | Loaded + warning |
| README `enrolments` vs DB `enrollments` | — | Existing `enrollments` table |
| *Hardening:* rows with extra fields; an id reused for another participant; a resubmitted row now invalid | — | Rejected; rejected (`existing_identity_unchanged`); last good version kept + warning |

### Section 2: Database design
[`docs/section2-database-design.md`](docs/section2-database-design.md):
- **Layers and dedup:** Bronze → Silver (dedup by file, row, correction and business key) → Gold star schema.
- **Many-to-many:** enrolment fact (participant ↔ course); prerequisite bridge table (course ↔ course).
- **Checks and performance:** DQ checks at each layer boundary; partitioning, clustering, pre-computed flags.

### Section 3: SQL reporting
[`sql/prerequisite_violations.sql`](sql/prerequisite_violations.sql): `json_each` + `NOT EXISTS`.
A prerequisite counts as met only if the same participant took it **strictly earlier**
([ADR-0005](docs/adr/0005-prerequisite-completion-semantics.md)). Result: enrolments 10, 11, 13, 28.

### Section 4: Solution design
[`docs/section4-solution-design.md`](docs/section4-solution-design.md):
- **Diagnosis:** 26 ms per record most likely means a serial client in front of an under-sized endpoint. Ten other possible causes (source, sink, network, model, data shape, failures, orchestration, a flawed estimate) are listed with the evidence that tells them apart.
- **Serving side:** Batch Transform for the backfill; a dedicated, auto-scaled endpoint with dynamic batching for increments.
- **Script side:** dedupe, batched concurrent calls, snapshot reads, bulk writes, checkpoints.
- **Result:** ~60 days → hours.

### Process
[`docs/AI_USAGE.md`](docs/AI_USAGE.md) (how AI was used and curated) ·
[`COMMIT_PLAN.md`](COMMIT_PLAN.md) (commit sequence) · CI:
[`.github/workflows/ci.yml`](.github/workflows/ci.yml).

<details>
<summary><b>Original challenge brief</b></summary>

This test is split into 4 sections:
1. Data ingestion pipeline
2. Database design
3. SQL reporting
4. Solution design
---


## Submission Guidelines
Please create a Github repository containing your submission and send us an email containing a link to the repository. While we do not discourage the use of AI, we would appreciate if you submit your individual reasoning particularly for sections 2 and 4. If using AI, explain how you would prompt AI what was the response you got and how you would apply that to the problem statement on hand. 

Dos:
- Frequent commits
- Descriptive commit messages
- Clear documentation of your reasoning and intent
- Comments in your code

Donts:
- Only one commit containing all the files
- Submitting a zip file
- Sparse or absent documentation
- Code which is hard to read
- Direct output from AI models without curation

## Section 1: Data ingestion pipeline

We oversee the course registrations by continuous education and training (CET) centres and the disbursement of learning credits.

In the data folder, the sample CSV file for course enrollments by learners are submitted by one CET.

You are tasked to ingest this data into the sqlite database. The database has the following schema below.

    create table courses as (
        course_id int,
        name string,
        description string,
        prerequisites string -- JSON string representation of array<int> e.g., [1,2,3]
    );

    create table enrolments as (
        enrollment_id int,
        participant_id string,
        participant_name string,
        course_id int,
        course_date date,
        amount float,
        subsidy float,
        credits_used float
    );

## Section 2: Database design

Describe your considerations for designing the database schema. Your answer should address at minimum:
-	How you would model the data across the Bronze, Silver, and Gold layers, and what transformations occur at each layer
-	How you handle the many-to-many relationship between courses and enrolments
-	What data quality checks or transformations you would apply between layers
-	How you would design the Gold layer to support efficient analytical queries

## Section 3: SQL reporting

In the given schema, prerequisites represents an array of course ids that are required to be completed before registering for the given course id.
Following from the task in Section 1, generate a SQL statement to produce a report that identifies participants that have registered for courses without meeting the prerequisites.

## Section 4: Solution design

Assuming that you are working with a courses table that contains 200 million records. Each course has a description, and your Data Scientist has built a machine learning model that reads a course description that predicts the skillsets required for that course. This model has been deployed as an AWS SageMaker endpoint, meaning your pipeline calls the model via an API to get predictions.

After running the pipeline, you realise it will take 2 months to process all 200 million records — which is far too long. Your task is to identify the bottleneck and explain how you would optimise this pipeline. Consider both how the SageMaker endpoint is being served, and how the script calling the endpoint is written.

</details>
