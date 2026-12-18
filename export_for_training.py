#!/usr/bin/env python3
"""
Anonymized Dataset Export Pipeline (`friday-metrics-server` -> `friday-loop-train`).

Exports verified, strictly opt-in conversation trajectories from:
  1. SQLite WAL telemetry database (`telemetry.db`, `conversations` table), and/or
  2. Local synced run directories (`data/**/trajectory.jsonl` + `metrics.json`)

Privacy & Hygiene guarantees:
  - Filters strictly to verified outcomes (`verified=True` or `rating >= min_rating`,
    or local `metrics.json` with `success=True` / `passed=True`).
  - Strips ALL residual identifiers (`install_id`, `session_id`, `id`, `received_at`,
    `os_version`, `app_version`, `feedback`, hostnames, user home paths).
  - Applies defense-in-depth `scrub_value(..., scrub_base64=True)` to every message.
  - Emits `friday-loop-train` / `rust_dataprep` compatible JSONL (and optional Parquet).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Iterator, Optional

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from server import scrub_value  # noqa: E402

_IDENTIFIER_KEYS = frozenset(
    {
        "install_id",
        "session_id",
        "user_id",
        "device_id",
        "machine_id",
        "hostname",
        "ip",
        "client_ip",
        "email",
        "received_at",
        "os_version",
        "feedback",
    }
)


def _strip_identifiers(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _strip_identifiers(v)
            for k, v in obj.items()
            if str(k).lower() not in _IDENTIFIER_KEYS
        }
    if isinstance(obj, list):
        return [_strip_identifiers(item) for item in obj]
    return obj


def _normalize_messages(raw_messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize and scrub messages to LFM3 / friday-loop-train chat schema."""
    out: list[dict[str, Any]] = []
    for msg in raw_messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        if role not in ("system", "user", "assistant", "tool"):
            continue
        content = msg.get("content")
        if content is None:
            content = ""
        cleaned_msg: dict[str, Any] = {
            "role": role,
            "content": scrub_value(content, scrub_base64=True),
        }
        if "tool_calls" in msg and isinstance(msg["tool_calls"], list):
            cleaned_msg["tool_calls"] = scrub_value(
                _strip_identifiers(msg["tool_calls"]), scrub_base64=True
            )
        if "name" in msg and role == "tool":
            cleaned_msg["name"] = str(msg["name"])
        out.append(cleaned_msg)
    return out


def _deterministic_sample_id(messages: list[dict[str, Any]], source: str) -> str:
    canonical = json.dumps({"source": source, "messages": messages}, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"telemetry_v2_{digest}"


def iter_verified_db_samples(
    db_path: Path,
    *,
    min_rating: int = 4,
    require_verified: bool = True,
    limit: int = 100_000,
) -> Iterator[dict[str, Any]]:
    """Yield anonymized, verified training samples from `telemetry.db`."""
    if not db_path.is_file():
        return
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        has_verified = "verified" in cols
        has_cat = "task_category" in cols
        has_profile = "tool_profile" in cols
        has_mode = "mode" in cols

        select_cols = ["rating", "payload_json"]
        if has_verified:
            select_cols.append("verified")
        if has_cat:
            select_cols.append("task_category")
        if has_profile:
            select_cols.append("tool_profile")
        if has_mode:
            select_cols.append("mode")

        cursor = conn.execute(
            f"SELECT {', '.join(select_cols)} FROM conversations ORDER BY id ASC LIMIT ?",
            (int(limit),),
        )
        for row in cursor:
            rating = row["rating"]
            verified_val = row["verified"] if has_verified else None
            is_verified = (verified_val == 1) or (
                verified_val is None and rating is not None and int(rating) >= min_rating
            )
            if require_verified and not is_verified:
                continue

            payload = json.loads(row["payload_json"])
            raw_messages = payload.get("messages") or []
            messages = _normalize_messages(raw_messages)
            # Need at least one user and one assistant turn
            roles = {m["role"] for m in messages}
            if "user" not in roles or "assistant" not in roles:
                continue

            category = (
                (row["task_category"] if has_cat else "")
                or str(payload.get("task_category") or "telemetry_verified")
            )
            tool_profile = (
                (row["tool_profile"] if has_profile else "")
                or str(payload.get("tool_profile") or "core")
            )
            mode = (row["mode"] if has_mode else "") or str(payload.get("mode") or "docked")

            yield {
                "id": _deterministic_sample_id(messages, "openfriday_telemetry"),
                "source": "openfriday_telemetry_v2",
                "category": category,
                "messages": messages,
                "metadata": {
                    "verified": True,
                    "tool_profile": tool_profile,
                    "mode": mode,
                    "message_count": len(messages),
                },
            }
    finally:
        conn.close()


def iter_verified_local_run_samples(data_dir: Path) -> Iterator[dict[str, Any]]:
    """Yield anonymized, verified training samples from local `metrics.json` + `trajectory.jsonl`."""
    if not data_dir.is_dir():
        return
    for metrics_path in sorted(data_dir.rglob("metrics.json")):
        traj_path = metrics_path.parent / "trajectory.jsonl"
        if not traj_path.is_file():
            continue
        try:
            metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        passed = bool(metrics.get("success") or metrics.get("passed"))
        if not passed:
            continue

        raw_messages: list[dict[str, Any]] = []
        try:
            for line in traj_path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                entry = json.loads(line)
                if isinstance(entry, dict) and "role" in entry:
                    raw_messages.append(entry)
                elif isinstance(entry, dict) and isinstance(entry.get("messages"), list):
                    raw_messages.extend(entry["messages"])
        except Exception:
            continue

        messages = _normalize_messages(raw_messages)
        roles = {m["role"] for m in messages}
        if "user" not in roles or "assistant" not in roles:
            continue

        yield {
            "id": _deterministic_sample_id(messages, "openfriday_local_run"),
            "source": "openfriday_local_verified",
            "category": str(metrics.get("category") or metrics.get("task_category") or "desktop"),
            "messages": messages,
            "metadata": {
                "verified": True,
                "tool_profile": str(metrics.get("tool_profile") or "core"),
                "mode": str(metrics.get("mode") or "docked"),
                "message_count": len(messages),
            },
        }


def export_for_training(
    *,
    db_path: Optional[Path] = None,
    data_dir: Optional[Path] = None,
    output_jsonl: Path,
    output_parquet: Optional[Path] = None,
    min_rating: int = 4,
    require_verified: bool = True,
) -> dict[str, Any]:
    """Run anonymized export and return summary stats."""
    seen_ids: set[str] = set()
    samples: list[dict[str, Any]] = []

    if db_path is not None and db_path.is_file():
        for rec in iter_verified_db_samples(
            db_path, min_rating=min_rating, require_verified=require_verified
        ):
            if rec["id"] not in seen_ids:
                seen_ids.add(rec["id"])
                samples.append(rec)

    if data_dir is not None and data_dir.is_dir():
        for rec in iter_verified_local_run_samples(data_dir):
            if rec["id"] not in seen_ids:
                seen_ids.add(rec["id"])
                samples.append(rec)

    output_jsonl.parent.mkdir(parents=True, exist_ok=True)
    with output_jsonl.open("w", encoding="utf-8") as fh:
        for rec in samples:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    parquet_written = False
    if output_parquet is not None:
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq

            output_parquet.parent.mkdir(parents=True, exist_ok=True)
            rows = [
                {
                    "id": s["id"],
                    "source": s["source"],
                    "category": s["category"],
                    "messages_json": json.dumps(s["messages"], ensure_ascii=False),
                    "metadata_json": json.dumps(s["metadata"], ensure_ascii=False),
                }
                for s in samples
            ]
            table = pa.Table.from_pylist(rows) if rows else pa.table(
                {"id": [], "source": [], "category": [], "messages_json": [], "metadata_json": []}
            )
            pq.write_table(table, str(output_parquet))
            parquet_written = True
        except ImportError:
            parquet_written = False

    return {
        "exported_count": len(samples),
        "output_jsonl": str(output_jsonl),
        "output_parquet": str(output_parquet) if parquet_written else None,
        "parquet_written": parquet_written,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export verified, anonymized OpenFriday trajectories for friday-loop-train"
    )
    parser.add_argument(
        "--db",
        default=str(HERE / "data" / "telemetry.db"),
        help="Path to SQLite WAL telemetry database",
    )
    parser.add_argument(
        "--data-dir",
        default=str(HERE / "data"),
        help="Optional local synced runs directory",
    )
    parser.add_argument(
        "--out-jsonl",
        required=True,
        help="Output JSONL path (e.g. ../friday-loop-train/data/raw/telemetry_verified.jsonl)",
    )
    parser.add_argument(
        "--out-parquet",
        default=None,
        help="Optional output Parquet path",
    )
    parser.add_argument(
        "--min-rating",
        type=int,
        default=4,
        help="Minimum user rating (1-5) when explicit verified flag is absent",
    )
    parser.add_argument(
        "--include-unverified",
        action="store_true",
        help="Include unverified conversations (default: verified only)",
    )
    args = parser.parse_args()

    stats = export_for_training(
        db_path=Path(args.db).expanduser().resolve() if args.db else None,
        data_dir=Path(args.data_dir).expanduser().resolve() if args.data_dir else None,
        output_jsonl=Path(args.out_jsonl).expanduser().resolve(),
        output_parquet=Path(args.out_parquet).expanduser().resolve() if args.out_parquet else None,
        min_rating=args.min_rating,
        require_verified=not args.include_unverified,
    )
    print(json.dumps(stats, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
