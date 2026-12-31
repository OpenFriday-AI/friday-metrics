# friday-metrics-server — Feature Map

> Living architectural index enforced by `scripts/verify.py`.

| Feature / Subsystem | Code Paths | Core State / Contracts | Verify Command |
| :--- | :--- | :--- | :--- |
| **FastAPI Ingestion & Stats API** | `server.py` | SQLite WAL telemetry store, Schema v2 migration, `/v1/stats/percentiles`, `/v2/stats/friday-mode` | `.venv/bin/python scripts/verify.py all` |
| **Analytics Dashboard** | `app.py`, `run_dashboard.sh` | Streamlit v1/v2 analytics views | `.venv/bin/python scripts/verify.py all` |
| **Training Export & Sync** | `export_for_training.py`, `pull_data.py` | Anonymized PII-redacted export for `friday-loop-train` | `.venv/bin/python scripts/verify.py all` |
| **Verification & Deployment** | `scripts/verify.py`, `Dockerfile`, `fly.toml`, `railway.json`, `render.yaml` | Doc-link, `FEATURE_MAP.md`, comment-ban & pytest verifier + deploy configs | `.venv/bin/python scripts/verify.py all` |
