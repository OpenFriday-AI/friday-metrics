# AGENTS.md — friday-metrics-server

## Core Philosophy
- **Fix root causes, not symptoms.** Never bypass PII redaction or drop telemetry tables on schema upgrades.
- **Leave the garden cleaner.** Prefer typed Pydantic v2 models and deterministic checks over prose or inline comments.
- **Verification is 70% of the job.** Every change must pass `scripts/verify.py all` with proof attached to the PR.

## Repository Orientation
- **Feature Map:** [docs/FEATURE_MAP.md](docs/FEATURE_MAP.md)
- **Ecosystem Spec & Root Guide:** [../ARCHITECTURE.md](../ARCHITECTURE.md) · [../AGENTS.md](../AGENTS.md)
- **Verification CLI:** Run `.venv/bin/python scripts/verify.py --help`.

## Verification Requirements for PRs
1. Run `.venv/bin/python scripts/verify.py all` (static/doc/comment guardrails + `pytest -q tests/`).
2. Attach the `verify.py` JSON summary and any new guardrails/tests added to the PR description.

## Human Judgment & Privacy Taste
1. **Zero PII Retention:** Reject or scrub raw secrets, usernames, local paths, emails, and oversized base64 blobs before persistence or training export.
2. **Non-Destructive Migrations:** Preserve backward compatibility across SQLite WAL upgrades for older `OpenFriday` clients.
3. **Audit Before Training:** Exported `telemetry_verified.jsonl` must pass `friday-loop-train` decontamination and `verify.py dataset-audit --dataset-dir data/processed_v1` before entering `data/processed_v1/`.
