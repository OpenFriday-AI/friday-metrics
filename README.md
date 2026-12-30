# friday-metrics-server

OpenFriday telemetry and analytics server, combining:

1. **Phase 1 — Local Analytics Dashboard** (`app.py`, `pull_data.py`): Streamlit + DuckDB + Plotly dashboard over local `friday_harness` outputs (`metrics.json` and `trajectory.jsonl`) plus **Friday Mode & Schema v2** live telemetry panels.
2. **Phase 2 & 3 — Production Telemetry Ingestion API & Flywheel (`v0.3.0`, Schema v2)** (`server.py`, `export_for_training.py`): FastAPI + Pydantic v2 + SQLite (WAL mode) service for receiving strictly opt-in crash reports, anonymous usage metrics (v1 + Schema v2 Friday Mode & Knowledge-Delegation metrics), and sanitized conversation trajectories, with anonymized training export into `friday-loop-train`.

---

## Phase 2 & 3: Production Ingestion API (`server.py`, `v0.3.0` / Schema v2)

### Endpoints

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/health` | Public | Health check (`{"status": "ok", "version": "0.3.0", "schema_version": 2, "db": "ready"}`) |
| `POST` | `/v1/ingest/crash` | Rate-limited (optional `INGEST_API_KEY`) | Ingest opt-in crash report (server-side scrubs user paths, emails, and API keys/tokens) |
| `POST` | `/v1/ingest/usage` | Rate-limited (optional `INGEST_API_KEY`) | Ingest anonymous usage/run metrics (backward-compatible v0.2 + Schema v2 Friday Mode latency, runtime health, knowledge-delegation, GUI grounding, and recovery fields) |
| `POST` | `/v1/ingest/conversation` | Rate-limited (optional `INGEST_API_KEY`) | Ingest opt-in sanitized conversation/trajectory (scrubs secrets & oversized base64 blobs) |
| `GET` | `/v1/stats/summary` | `Authorization: Bearer <ADMIN_API_KEY>` | Summary counts, OS breakdown, top crash exception types, and usage pass rate |
| `GET` | `/v1/stats/percentiles` | `Authorization: Bearer <ADMIN_API_KEY>` | p50 / p95 / p99 latency, runtime health, and knowledge-delegation / GUI agency aggregates (`?mode=friday_mode&tool_profile=core`) |
| `GET` | `/v2/stats/friday-mode` | `Authorization: Bearer <ADMIN_API_KEY>` | Dedicated Schema v2 alias for Friday Mode & Knowledge-Delegation aggregates |
| `GET` | `/v1/export/{kind}` | `Authorization: Bearer <ADMIN_API_KEY>` | Stream NDJSON (`application/x-ndjson`) for `kind` in `crashes`, `usage`, `conversations` (`?limit=1000`) |

### Anonymized Training Export (`export_for_training.py`)

Export verified opt-in trajectories (stripping all residual identifiers and scrubbing PII/base64) into `friday-loop-train` JSONL / Parquet format ready for `rust_dataprep`:

```bash
.venv/bin/python export_for_training.py \
  --db data/telemetry.db \
  --out-jsonl ../friday-loop-train/data/raw/telemetry_verified.jsonl
```

### Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `TELEMETRY_DB_PATH` | `data/telemetry.db` | Path to SQLite database (WAL mode enabled automatically) |
| `ADMIN_API_KEY` | *(unset)* | Required for `/v1/stats/summary` and `/v1/export/{kind}` (returns `503` if unset) |
| `INGEST_API_KEY` | *(unset)* | Optional bearer / `X-API-Key` token for `/v1/ingest/*` (open rate-limited ingest when unset) |
| `RATE_LIMIT_PER_MIN` | `60` | In-memory per-IP token-bucket limit for ingest endpoints (client IPs are never persisted) |
| `MAX_BODY_BYTES` | `524288` | Maximum request payload size in bytes (512 KB; returns `413` if exceeded) |
| `PORT` | `8080` | Listening port used by the container entrypoint |

### Run Locally

```bash
cd friday-metrics-server
python3 -m venv .venv
.venv/bin/pip install -r requirements-server.txt
export ADMIN_API_KEY="change-me-to-a-strong-secret"
export TELEMETRY_DB_PATH="data/telemetry.db"
.venv/bin/uvicorn server:app --host 0.0.0.0 --port 8080
```

Run tests:

```bash
.venv/bin/pytest -q tests/test_metrics_server.py
```

### Deployment

#### Fly.io (`fly.toml`)

```bash
cd friday-metrics-server
fly launch --no-deploy --copy-config
fly volumes create friday_metrics_data --size 1 --region iad
fly secrets set ADMIN_API_KEY="$(openssl rand -hex 32)"
fly deploy
```

#### Render (`render.yaml`)

1. Connect the repository in Render as a **Blueprint** pointing to `friday-metrics-server/render.yaml` (or create a Docker Web Service with root directory `friday-metrics-server` and a persistent disk mounted at `/data`).
2. Set `ADMIN_API_KEY` (and optionally `INGEST_API_KEY`) in the Render dashboard environment variables.
3. Deploy; Render will verify `/health`.

#### Railway (`railway.json`)

1. Create a new Railway service pointing to the `friday-metrics-server` directory (uses `Dockerfile` and `/health` healthcheck from `railway.json`).
2. Attach a Railway Volume mounted at `/data`.
3. Set `TELEMETRY_DB_PATH=/data/telemetry.db` and `ADMIN_API_KEY` in service variables, then deploy.

---

## Phase 1: Local Analytics Dashboard (`app.py`)

One-command pull + launch (creates `.venv` if missing, syncs all `metrics.json` and `trajectory.jsonl` files into `data/`, and starts Streamlit):

```bash
./friday-metrics-server/run_dashboard.sh
```

Or run manually:

```bash
cd friday-metrics-server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python pull_data.py
.venv/bin/streamlit run app.py
```

By default, the dashboard scans:
- `OpenFriday/logs/daily_20_runs` (located via `OPENFRIDAY_DIR` in `.env` / environment, sibling `../OpenFriday`, or `~/OpenFriday`)
- `~/.friday/runs`

Copy `.env.example` to `.env` to override `OPENFRIDAY_DIR` or `FRIDAY_METRICS_DIRS`, or add/edit directories directly in the sidebar.

### Notes

* **Status (`v0.3.0`, 2026-12-29):** License updated to `MITNC-1.0`; `.venv/bin/pytest -q tests/` verified **`11 passed, 1 warning in 1.04s`**. Follow-up checks: live cloud deployment (`fly deploy` token) and verifying exported `telemetry_verified.jsonl` passes `friday-loop-train/scripts/data/build_stage3_shards.py` + `12-gram` / perceptual decontamination + PII scrubbing audit before entering Stage 3 SFT.
* **Reasoning tokens = 0:** `llama-server`'s `/completion` endpoint does not report `reasoning_tokens` separately, and the harness pre-closes `<think></think>` on fast tool-use prompts—so `Reasoning` will show `0` unless thinking mode is enabled and emitted in `<think>...</think>` blocks.
