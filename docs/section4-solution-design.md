# Section 4: Scaling ML inference over 200M course descriptions

## 1. Diagnosis

### 1.1 Starting point: arithmetic, then a hypothesis

```
200M records / (60 days × 86,400 s) ≈ 38.6 records/s ≈ 26 ms per record
```

26 ms per record matches **one network round trip plus a small forward pass**, which
suggests a serial client that sends one record per call:

```python
for row in db.execute("SELECT course_id, description FROM courses"):  # 1 row at a time
    client = boto3.client("sagemaker-runtime")                          # new client per call?
    resp = client.invoke_endpoint(EndpointName=EP, Body=json.dumps(row.description))
    db.execute("UPDATE courses SET skills=? WHERE course_id=?", ...)    # 1 commit per row
```

But an average of 26 ms fits **other causes too**, and they need different fixes. Treat
it as a hypothesis until the evidence below confirms it.

### 1.2 Candidate causes

| # | Aspect | Hypothesis | Evidence that confirms it | Fix direction |
|---|---|---|---|---|
| 1 | **Client** | Serial, one record per call, waiting on each response | Client latency ≫ `ModelLatency`; endpoint CPU/GPU mostly idle | Batch + concurrency (§4) |
| 2 | **Client** | Per-call overhead: new client/TLS each call, per-row commit, slow client-side preprocessing, synchronous logging | Profiler shows time outside `invoke_endpoint`; client CPU at 100% on one core | Reuse connections, bulk I/O, multiprocessing |
| 3 | **Source data** | Reads slow down as the job progresses: `OFFSET` paging, OLTP contention, large text columns | Rate **falls over time**; DB fetch time grows | Snapshot export; keyset pagination |
| 4 | **Sink** | Writes are slow: per-row `UPDATE`, index/trigger maintenance, lock waits | Write time ≈ inference time; DB waits | Bulk `MERGE` / staging table |
| 5 | **Network** | Cross-region or on-prem caller; NAT/proxy hops; no keep-alive | Client time − (`ModelLatency` + `OverheadLatency`) is large | Same region, PrivateLink, keep-alive |
| 6 | **Endpoint capacity** | One small instance, one worker, `min = max = 1`, shared with live traffic | Throttling errors; `InvocationsPerInstance` flat at the limit | Scale out; dedicated endpoint; quotas |
| 7 | **Model / container** | Compute-bound: large model on CPU, model or tokenizer reloaded per request, no batch support, padding to max length | `ModelLatency` ≈ client latency; utilisation high | Faster hardware (GPU/Inferentia), compile/quantise, batch-enabled handler |
| 8 | **Data shape** | A long tail of very long descriptions dominates the cost (attention cost grows quadratically with length) | Latency correlates with description length | Truncate to max tokens; length bucketing |
| 9 | **Failures** | Timeouts, throttles and retries inflate the average; poison records hit the 60 s timeout | Retry and error counts; latency histogram has a fat tail | Backoff with jitter, dead-letter queue, per-request timeout |
| 10 | **Orchestration** | The "script" is a framework with no real parallelism: a Lambda per record, an Airflow task per row, or a Spark job with one partition or `collect()` on the driver | One active executor or worker; per-task startup overhead | Proper partitioning; Batch Transform |
| 11 | **Estimate itself** | The 2-month figure was extrapolated from a short or unrepresentative sample (warm-up, cache effects, early rows shorter) | Rate measured over time and across the table differs from the estimate | Re-estimate from a representative 1% canary |

### 1.3 First measurements decide the path

```mermaid
flowchart TD
  A[Measure per call:<br/>client time vs ModelLatency<br/>+ endpoint utilisation] --> B{ModelLatency ≈<br/>client time?}
  B -->|No: time is outside the model| C{Rate falling<br/>over time?}
  C -->|Yes| C1[Source read: #3<br/>snapshot, keyset paging]
  C -->|No| C2[Client / network / sink: #1 #2 #4 #5<br/>batch, parallelise, bulk I/O]
  B -->|Yes: model dominates| D{Utilisation high?}
  D -->|Yes| D1[Compute-bound: #7 #8<br/>bigger or better hardware, optimise model]
  D -->|No| D2[Container inefficiency: #7<br/>load model once, batch handler, more workers]
  A --> E{Throttles or retries?}
  E -->|Yes| E1[Capacity / failures: #6 #9<br/>scale out, quotas, backoff]
```

`records/s = instances × concurrency × records per request ÷ latency`. Causes #1 and #2
keep the numerator at 1; #3–#9 inflate the latency; #10 caps concurrency; #11 means the
target itself is unknown. The **most likely** combination is #1 + #2 with #6: a
script-style client in front of an endpoint sized for interactive use. §2 onwards assumes
that, and the levers in §3 and §4 also cover the other causes.

## 2. Recommended architecture

```mermaid
flowchart LR
  DB[(courses<br/>200M rows)] -->|① snapshot export| S3[(S3 Parquet<br/>sharded)]
  S3 --> H[normalise +<br/>hash description]
  H --> C{hash in<br/>skills cache?}
  C -->|hit: reuse| OUT
  C -->|miss: unique texts| BT

  subgraph Backfill["② Backfill (one-off)"]
    BT[SageMaker Batch Transform<br/>N instances · mini-batches<br/>batch-enabled, compiled model]
  end
  BT --> P[(S3 predictions)] -->|bulk MERGE| OUT

  subgraph Incremental["③ Ongoing changes"]
    CDC[new / changed<br/>courses] --> CL[batched · concurrent ·<br/>checkpointed client]
    CL --> EP[dedicated auto-scaled endpoint<br/>dynamic batching]
  end
  EP --> OUT[(course_skills<br/>+ model_version · hash · run_id)]

  OUT -.-> OBS[④ Observe: throughput · p99 · throttles · cost · prediction DQ]
```

| | Today | Target |
|---|---|---|
| Calls | 200M, one record each, serial | Unique descriptions only; 64 per request × 32 concurrent requests across N instances |
| Serving | One real-time endpoint, shared with live traffic | Batch Transform for the backfill; a dedicated endpoint for increments |
| I/O | Row-by-row reads and commits | Snapshot read; bulk idempotent `MERGE` |
| Failure | Restart from zero | Checkpoint per shard; dead-letter table |
| Duration | ~60 days | Hours (§5) |

## 3. Serving side: how the model is served

**Inference mode**

| Mode | Use for |
|---|---|
| **Batch Transform** | ✅ The 200M backfill: same container, N instances, mini-batches, pay only while running |
| Async endpoint | Ongoing increments: queued, large payloads, scales to zero |
| Real-time endpoint | Online use only; for bulk work only when scaled out and **isolated** from live traffic |
| Serverless | ❌ Avoid: cold starts, concurrency caps |
| Model in a Spark pipeline (`pandas_udf` on GPU) | ✅ Alternative if the data is in a lakehouse: no network hop. Needs a pinned model artifact |

**Endpoint and model tuning**

| Lever | Do |
|---|---|
| Capacity | Scale out; auto-scale on `InvocationsPerInstance`; raise **service quotas** early |
| Isolation | Separate endpoint/variant for bulk work |
| Instance type | CPU vs GPU vs Inferentia, picked by **cost per million predictions** (Inference Recommender) |
| Model server | Load the model once; workers = cores; **dynamic batching** (TorchServe / DJL / Triton) |
| Model | Accept list input; ONNX/TensorRT/Neo compilation; FP16/INT8 quantisation; truncate to max tokens. Agree accuracy trade-offs with the DS team |
| Payload / network | Batch within 6 MB / 60 s (async: 1 GB / 1 h); same region; PrivateLink endpoint |

## 4. Client side: how the script is written

| Practice | Do |
|---|---|
| Batch | 32–128 descriptions per request |
| Parallelise | Bounded thread/async pool; scale out with Spark `mapPartitions`, Ray or Step Functions Distributed Map; **back off on throttling** |
| Reuse connections | One client per worker, pooled keep-alive, explicit timeouts |
| Read efficiently | Snapshot (Parquet on S3), not the OLTP table; else keyset pagination |
| Do less | Hash descriptions; infer each unique text once; cache results; afterwards only new or changed rows |
| Write in bulk | Batched upsert / `COPY` / `MERGE`, idempotent on `course_id` |
| Pipeline | Overlap read → infer → write with bounded queues |
| Be resilient | Retries with jitter; per-shard checkpoints; dead-letter table |
| Observe | Throughput, p50/p99, errors, throttles, ETA, alarms |

```python
runtime = boto3.client("sagemaker-runtime", config=Config(
    max_pool_connections=32, retries={"mode": "adaptive", "max_attempts": 8}))

def infer(batch):                         # 1 request = 64 (description_hash, text) pairs
    body = json.dumps({"inputs": [text for _, text in batch]})
    out = json.loads(runtime.invoke_endpoint(EndpointName=EP, Body=body,
                                             ContentType="application/json")["Body"].read())
    return list(zip([h for h, _ in batch], out["predictions"], strict=True))

with ThreadPoolExecutor(32) as pool:
    for chunk in read_unique_unprocessed(page_size=10_000):        # snapshot + dedupe + resume
        futures = [pool.submit(infer, chunk[i:i + 64]) for i in range(0, len(chunk), 64)]
        bulk_upsert([r for f in as_completed(futures) for r in f.result()])  # skills cache by hash
        checkpoint(chunk[-1][0])           # MERGE fans each hash out to its course_ids
```

## 5. Expected gain (illustrative; confirm with a load test)

| Step | Records/s | 200M takes |
|---|---|---|
| Today (serial, batch 1) | ~38 | **~60 days** |
| + 64 per request (~200 ms) | ~320 | ~7 days |
| + 8 concurrent per instance | ~2,560 | ~22 h |
| + 4 instances | ~10,000 | **~5.5 h** |
| + dedupe (assume 40% duplicates) | — | ~3.3 h |

## 6. Rollout

1. **Measure** each hop (§1).
2. **Reduce the work:** dedupe, and scope to active courses.
3. **Make the model batch-ready** with the DS team.
4. **Canary** on 1% (throughput, cost, prediction quality), then run the **Batch Transform** backfill.
5. **Switch to increments** on the dedicated endpoint. Record `model_version` and the hash on every prediction, watch cost, and scale down.
