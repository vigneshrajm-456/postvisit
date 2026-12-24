# Reliability: one clinic, one Docker host

How the "Reliability System Design (one clinic, one Docker host)" was built, step by step in its
build order (section 7), and what was measured before and after. Measurements:
[scripts/reliability/fault_tests.py](../scripts/reliability/fault_tests.py), results in
[reports/reliability/](../reports/reliability/). Audio is synthetic
(`fixtures/synthetic/english_consult_01.wav`, and a 2-minute clip made by repeating it).

## Layout

```
browser -> proxy (Caddy: TLS, 100 MB body limit, routes to a ready API)
             -> api (FastAPI)          -> Supabase (records, storage, workflow_jobs)
             -> worker (job loop)      -> workflow_jobs, Groq -> Cloudflare Workers AI -> rule-based fallback
api and worker share the uploads volume; restart: unless-stopped
```

Files: [Dockerfile](../Dockerfile) (one image for both), [docker-compose.yml](../docker-compose.yml),
[deploy/Caddyfile](../deploy/Caddyfile). Load balancer, Redis/Celery, autoscaling and Kubernetes are
out of scope (design section 8).

## Build order and what was built

| # | Design step | Built | Where |
|---|---|---|---|
| 1 | Fault-injection and load scripts; record the baseline | Four scenarios: API latency idle and during a 2-minute transcription; LLM outage (a local server that accepts and never answers stands in for a hanging provider: primary only, then all); worker killed mid-job; graceful stop mid-job. `--code-root` runs the same script against another checkout, so the baseline is the previous commit. | `scripts/reliability/fault_tests.py` |
| 2 | Real `/health` and `/ready` | `/ready`: 200 when the database answers (Docker and Caddy use it). `/health`: 503 when the database does not answer or the worker heartbeat is over 60 s old (or, with a separate worker, none ever reported); `degraded` for an open LLM circuit, upload disk at 80%+, lost jobs, a job queued over 5 minutes. Reports worker mode, job counts, breakers, disk. Cached 5 s. | `api/main.py`, `api/reliability.py` |
| 3 | Worker in its own container | `WORKER_MODE=inline` (default: the API runs the job loop, as before) or `external` (the API only queues; `python -m src.workflow.worker_main` runs jobs). The worker writes a heartbeat file for its container health check. | `src/workflow/worker.py`, `worker_main.py`, `worker_health.py`, compose |
| 4 | Durable job table with leases | `workflow_jobs` and `worker_heartbeats` (migration 008). A worker claims a job with a 60 s lease (`FOR UPDATE SKIP LOCKED`), renews it every 20 s, and finishes it fenced by (owner, attempt), so a worker that lost its lease cannot overwrite the result. A dead worker's job is claimed again when its lease expires (attempt + 1, up to 3); one that runs out of attempts ends `WORKER_LOST`. A crash is retried; a refused input (bad or too long audio) is not. Startup recovery no longer fails runs whose job is still queued. Uploads wait in `UPLOAD_DIR` (shared volume) and are deleted when the job is finished; the worker downloads the stored copy if the file is gone. | `supabase/migrations/008_*.sql`, `src/workflow/job_queue.py`, `job_runner.py` |
| 4b | Graceful stop | SIGTERM / Ctrl+C / Ctrl+Break: no new jobs claimed; the job in hand gets up to 120 s (`WORKER_STOP_DEADLINE_SECONDS`); a job still running keeps its lease and is resumed after it expires. Compose gives the worker 150 s before a kill. Before: the API dropped running jobs at once (`shutdown(wait=False)`). | `job_runner.py`, `worker_main.py`, `api/main.py` |
| 5 | Stage timeouts and a Groq circuit breaker | Per-stage timeouts (transcription: 300 s + 3 s per audio second; extraction 420 s; others 60-180 s). The orchestrator reports each stage. Past its timeout a separate worker exits so Docker restarts it and the job is retried; inside the API it is logged only. Circuit breaker per provider: 5 failures in 60 s open it for 60 s, then one trial request. Time budget for the whole provider chain: 90 s (`LLM_CHAIN_BUDGET_SECONDS`), see below. Recordings over 30 minutes (`MAX_AUDIO_MINUTES`) fail with `AUDIO_TOO_LONG` before speech recognition. | `job_runner.py`, `src/llm_breaker.py`, `src/llm_client.py`, `orchestrator.py` |
| 6 | Upload and rate limits | Caddy refuses bodies over 100 MB. The API allows 10 uploads a minute per user (`UPLOADS_PER_MINUTE`, 429 with `Retry-After`); Caddy has no rate limiter without a plugin. Uploads are refused with 507 when the upload disk would be 95% full (`DISK_REFUSE_PERCENT`); `/health` warns from 80%. A refused upload is deleted (before, an async upload refused as too large or empty stayed on disk). | `deploy/Caddyfile`, `api/routes/consultations.py`, `api/reliability.py` |
| 7 | Re-run the fault tests | Below. | `reports/reliability/` |

### Why a time budget as well as the breaker

With one worker, calls to a hanging Groq fail once per 20 s timeout, so the breaker's "5 failures in
60 s" is never reached by one clinic's traffic: every consultation would still wait 20 s for Groq and
then up to 30 s for Cloudflare. The chain's 55 s budget caps that wait whatever the breaker does: when
every provider hangs, the rule-based extraction and summary start within 55 s. (Until 2026-12-24 the
fallback was NVIDIA, with a 150 s timeout and a 90 s budget; it was replaced because it took 50-77 s
per extraction. The measurements below that mention NVIDIA are from that setup. The breaker still
matters when several consultations or chat questions arrive together during an outage.

## Measured before and after

Both runs: API with its inline worker, records in memory (no database), same machine (Windows,
CPU only), same script. "Before" is commit 7782955 run from a separate checkout
(`reports/reliability/baseline_inline.json`, `baseline_inline_v2.json`); "after" is this change
(`after_inline.json`).

| Measure (design target) | Before | After |
|---|---|---|
| API p95, idle | 6.5 ms | 5.1 ms |
| API p95 while a 2-minute recording is transcribed (< 500 ms) | 4.1 ms | 16.1 ms |
| Errors during processing | 0 | 0 |
| Record ready when the primary LLM hangs | 253 s | 156 s |
| Record ready when every LLM hangs | 247 s | 160 s |
| Patient summary when the primary LLM hangs (< 2 min) | 196 s | **91 s** |
| Patient summary when every LLM hangs (< 2 min) | 196 s | **91 s** |
| Graceful stop with a job mid-way | exited in 0.4 s, job dropped | waited 70 s, job finished before exit |
| Worker killed mid-job (resume < 2 min, 0 lost jobs) | job lost | job lost in this mode; see below |

Notes on the numbers:

- The first baseline reading of API latency (p95 899 ms during processing) was a fault in the
  measuring script: it opened a new HTTPS client per request, which costs 100-900 ms on Windows under
  load. With one reused client the API itself answers in milliseconds before and after; English
  transcription (faster-whisper) did not slow it. Tamil transcription was not measured here. The separate worker is for isolation (a worker crash
  or out-of-memory does not take the API down) rather than latency.
- In both outage runs the real NVIDIA fallback also failed: it did not answer within 150 s, even to a
  one-line prompt tried separately the same night. Both runs therefore ended on the rule-based
  fallback; the change is how long that took (30 s + 150 s before, 90 s budget after). Record times
  include about 65-75 s of upload, speech recognition and checks.
- Graceful stop used the 2-minute clip before and the 30-second clip after (so the job can finish in
  the 120 s window); the old code exits at once with either. With records in memory, everything,
  finished or not, is gone after the restart, so "final status" is only meaningful with the database.
- Kill and resume: with records in process memory a killed process loses everything; resume needs the
  shared job table. The lease logic (a dead worker's job claimed again with attempt + 1, the old worker
  fenced out, give-up after 3 attempts) is covered by `tests/test_reliability_queue.py`.

## Section 10 open items: defaults chosen

| Question | Default | Change with |
|---|---|---|
| Longest recording | 30 minutes; longer fails with `AUDIO_TOO_LONG` and is not retried | `MAX_AUDIO_MINUTES` |
| Summaries during an LLM outage | Released only after doctor approval, as now. The rule-based summary is marked for review and says the language model was unavailable. | - |
| Alerts | Logs plus `/health` for an external uptime monitor (503 = page someone) | - |
| Workers | 1 thread in a separate worker, 2 inline | `WORKER_THREADS` |

## Not done or not verified

- **Separate worker and resume after a kill, live.** Needs migrations 007 and 008 applied in the
  Supabase SQL editor (this machine has no database password or management token, so it cannot run
  DDL). Then: `fault_tests.py --label after_split --mode split` measures kill-and-resume and graceful
  stop with the shared database. Until then the "0 lost jobs" and "resume within 2 min" targets are
  shown by unit tests only.
- **Docker image not built.** Docker Desktop was not running here; `docker compose config` validates
  the compose file. The first worker start downloads the speech models into the `hf-cache` volume.
- **99.9% availability and "0 failed consultations from a deploy"** need the separate worker, the
  database and time in service to measure.
- **Backups and audio retention** are not built here: use the Supabase project's database backups
  (check what its plan includes) and a retention rule for the media bucket.
- **Alerts:** `/health` for an external uptime monitor; nothing sends alerts itself.
- **Stage timeouts** restart only a separate worker; inside the API a stuck stage is logged.

## Running it

```
# one host, separate worker (needs Supabase migrations 001-008 applied)
docker compose up -d --build

# fault tests (Windows or Linux), before/after
python scripts/reliability/fault_tests.py --label after_inline --mode inline --in-memory
python scripts/reliability/fault_tests.py --label after_split --mode split          # shared database
python scripts/reliability/fault_tests.py --label before --mode inline --in-memory --code-root <checkout of the old commit>
```
