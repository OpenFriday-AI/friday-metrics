"""
OpenFriday v0.3 — Phase 3 Production Telemetry Ingestion API (Schema v2).

FastAPI + Pydantic v2 + SQLite (WAL mode) service for receiving strictly opt-in
crash reports, anonymous usage metrics (v1 + Schema v2 Friday Mode & Knowledge
Delegation metrics), and sanitized conversation trajectories.
Client IP addresses are used only for in-memory rate limiting and are never
persisted to disk.
"""

from __future__ import annotations

import hmac
import json
import math
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

APP_VERSION = "0.3.0"
SCHEMA_VERSION = 2
DEFAULT_DB_PATH = "data/telemetry.db"
DEFAULT_RATE_LIMIT_PER_MIN = 60
DEFAULT_MAX_BODY_BYTES = 512 * 1024  # 512 KB

USAGE_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
    ("capture_to_event_ms", "REAL"),
    ("event_to_inference_ms", "REAL"),
    ("prefill_ms", "REAL"),
    ("end_of_speech_to_first_audio_ms", "REAL"),
    ("action_to_verified_state_ms", "REAL"),
    ("barge_in_cancel_ms", "REAL"),
    ("queue_depth", "INTEGER"),
    ("dropped_frames", "INTEGER"),
    ("ram_mb", "REAL"),
    ("vram_mb", "REAL"),
    ("mode", "TEXT"),
    ("autonomy_mode", "TEXT"),
    ("loop_depth_used", "INTEGER"),
    ("knowledge_delegation_rate", "REAL"),
    ("abstention_count", "INTEGER"),
    ("gui_grounding_accuracy", "REAL"),
    ("recovery_success_rate", "REAL"),
    ("stale_frame_rejections", "INTEGER"),
    ("barge_in_count", "INTEGER"),
    ("tool_profile", "TEXT"),
)

CONVERSATION_V2_COLUMNS: tuple[tuple[str, str], ...] = (
    ("schema_version", "INTEGER NOT NULL DEFAULT 1"),
    ("verified", "INTEGER"),
    ("task_category", "TEXT NOT NULL DEFAULT ''"),
    ("tool_profile", "TEXT NOT NULL DEFAULT ''"),
    ("mode", "TEXT NOT NULL DEFAULT ''"),
)


def _compute_percentiles(values: list[float]) -> dict[str, Any]:
    """Compute count, mean, p50, p95, and p99 using linear interpolation."""
    clean = sorted(float(v) for v in values if v is not None and math.isfinite(float(v)))
    n = len(clean)
    if n == 0:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "p99": None}

    def _pct(p: float) -> float:
        if n == 1:
            return round(clean[0], 3)
        rank = (p / 100.0) * (n - 1)
        lo = int(math.floor(rank))
        hi = int(math.ceil(rank))
        if lo == hi:
            return round(clean[lo], 3)
        frac = rank - lo
        return round(clean[lo] + frac * (clean[hi] - clean[lo]), 3)

    return {
        "count": n,
        "mean": round(sum(clean) / n, 3),
        "p50": _pct(50.0),
        "p95": _pct(95.0),
        "p99": _pct(99.0),
    }

# ---------------------------------------------------------------------------
# Server-side scrubbing (defense-in-depth; client also scrubs before sending)
# ---------------------------------------------------------------------------

_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/home/[^/\s\"'<>:,;)]+"), "/home/<REDACTED>"),
    (re.compile(r"/Users/[^/\s\"'<>:,;)]+"), "/Users/<REDACTED>"),
    (re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'<>:,;)]+"), r"C:\\Users\\<REDACTED>"),
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Bearer tokens
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"), "Bearer <REDACTED>"),
    # OpenAI / Anthropic / Stripe style sk- keys
    (re.compile(r"\bsk-(?:ant-|proj-|live-|test-)?[A-Za-z0-9_-]{16,}\b"), "<REDACTED_API_KEY>"),
    # GitHub tokens
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"), "<REDACTED_TOKEN>"),
    # Google API keys
    (re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b"), "<REDACTED_API_KEY>"),
    # AWS access keys
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "<REDACTED_AWS_KEY>"),
    # Slack tokens
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), "<REDACTED_TOKEN>"),
    # Generic key/token/secret/password assignments
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password)\s*([:=])\s*['\"]?([A-Za-z0-9._~+/=-]{12,})['\"]?"
        ),
        r"\1\2<REDACTED>",
    ),
    # Email addresses
    (
        re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        "<REDACTED_EMAIL>",
    ),
)

_DATA_URI_BASE64_RE = re.compile(
    r"data:[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+;base64,[A-Za-z0-9+/=\s]{128,}"
)
_RAW_BASE64_RE = re.compile(r"(?<![A-Za-z0-9+/])[A-Za-z0-9+/]{256,}={0,2}(?![A-Za-z0-9+/])")


def scrub_text(text: str, *, scrub_base64: bool = False) -> str:
    """Redact local user paths, credentials/tokens, emails, and optional base64 blobs."""
    if not text:
        return text
    cleaned = text
    for pattern, repl in _PATH_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    for pattern, repl in _SECRET_PATTERNS:
        cleaned = pattern.sub(repl, cleaned)
    if scrub_base64:
        cleaned = _DATA_URI_BASE64_RE.sub("<REDACTED_BASE64_BLOB>", cleaned)
        cleaned = _RAW_BASE64_RE.sub("<REDACTED_BASE64_BLOB>", cleaned)
    return cleaned


def scrub_value(value: Any, *, scrub_base64: bool = False) -> Any:
    """Recursively scrub strings inside dicts, lists, and tuples."""
    if isinstance(value, str):
        return scrub_text(value, scrub_base64=scrub_base64)
    if isinstance(value, dict):
        return {
            str(k): scrub_value(v, scrub_base64=scrub_base64)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_value(item, scrub_base64=scrub_base64) for item in value]
    if isinstance(value, tuple):
        return [scrub_value(item, scrub_base64=scrub_base64) for item in value]
    return value


# ---------------------------------------------------------------------------
# In-memory per-IP token-bucket rate limiter (never persisted to disk)
# ---------------------------------------------------------------------------


class TokenBucketRateLimiter:
    """Thread-safe in-memory per-IP token bucket rate limiter."""

    def __init__(self, rate_per_min: int = DEFAULT_RATE_LIMIT_PER_MIN) -> None:
        self._rate_per_min = max(1, int(rate_per_min))
        self._capacity = float(self._rate_per_min)
        self._refill_per_sec = self._capacity / 60.0
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()
        self._last_prune = time.monotonic()

    def allow(self, key: str) -> tuple[bool, float]:
        """Consume 1 token for `key`. Returns (allowed, retry_after_seconds)."""
        now = time.monotonic()
        with self._lock:
            # Periodically prune idle buckets to bound memory usage.
            if now - self._last_prune > 300.0:
                stale_before = now - 600.0
                self._buckets = {
                    k: v for k, v in self._buckets.items() if v[1] >= stale_before
                }
                self._last_prune = now

            tokens, last_ts = self._buckets.get(key, (self._capacity, now))
            elapsed = max(0.0, now - last_ts)
            tokens = min(self._capacity, tokens + elapsed * self._refill_per_sec)
            if tokens >= 1.0:
                self._buckets[key] = (tokens - 1.0, now)
                return True, 0.0

            self._buckets[key] = (tokens, now)
            needed = 1.0 - tokens
            retry_after = max(1.0, needed / self._refill_per_sec)
            return False, retry_after


# ---------------------------------------------------------------------------
# SQLite WAL storage layer
# ---------------------------------------------------------------------------


class TelemetryStore:
    """SQLite (WAL mode) persistence layer for Phase 2 telemetry."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS crashes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL,
                    install_id TEXT NOT NULL,
                    app_version TEXT NOT NULL,
                    os_name TEXT NOT NULL,
                    os_version TEXT NOT NULL,
                    python_version TEXT NOT NULL,
                    exception_type TEXT NOT NULL,
                    exception_message TEXT NOT NULL,
                    traceback TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_crashes_received_at ON crashes(received_at);
                CREATE INDEX IF NOT EXISTS idx_crashes_exception_type ON crashes(exception_type);

                CREATE TABLE IF NOT EXISTS usage_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL,
                    install_id TEXT NOT NULL,
                    app_version TEXT NOT NULL,
                    os_name TEXT NOT NULL,
                    os_version TEXT NOT NULL,
                    task_category TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    duration_ms REAL,
                    failure_reason TEXT NOT NULL,
                    total_tokens INTEGER,
                    decode_tps REAL,
                    model_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_usage_received_at ON usage_events(received_at);
                CREATE INDEX IF NOT EXISTS idx_usage_os_name ON usage_events(os_name);

                CREATE TABLE IF NOT EXISTS conversations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    received_at TEXT NOT NULL,
                    install_id TEXT NOT NULL,
                    app_version TEXT NOT NULL,
                    os_name TEXT NOT NULL,
                    os_version TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    rating INTEGER,
                    feedback TEXT NOT NULL,
                    message_count INTEGER NOT NULL,
                    payload_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_conversations_received_at ON conversations(received_at);
                """
            )
            self._migrate_v2_columns(conn)

    def _migrate_v2_columns(self, conn: sqlite3.Connection) -> None:
        """Non-destructive Schema v2 migration using ALTER TABLE ADD COLUMN."""
        usage_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(usage_events)").fetchall()
        }
        for col_name, col_def in USAGE_V2_COLUMNS:
            if col_name not in usage_cols:
                conn.execute(f"ALTER TABLE usage_events ADD COLUMN {col_name} {col_def}")

        conv_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()
        }
        for col_name, col_def in CONVERSATION_V2_COLUMNS:
            if col_name not in conv_cols:
                conn.execute(f"ALTER TABLE conversations ADD COLUMN {col_name} {col_def}")

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_usage_mode ON usage_events(mode);
            CREATE INDEX IF NOT EXISTS idx_usage_tool_profile ON usage_events(tool_profile);
            CREATE INDEX IF NOT EXISTS idx_usage_schema_version ON usage_events(schema_version);
            CREATE INDEX IF NOT EXISTS idx_conversations_verified ON conversations(verified);
            """
        )

    def health_check(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1)

    def insert_crash(self, record: dict[str, Any]) -> int:
        received_at = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(record, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO crashes (
                    received_at, install_id, app_version, os_name, os_version,
                    python_version, exception_type, exception_message, traceback,
                    payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    received_at,
                    record["install_id"],
                    record["app_version"],
                    record["os_name"],
                    record["os_version"],
                    record["python_version"],
                    record["exception_type"],
                    record["exception_message"],
                    record["traceback"],
                    payload_json,
                ),
            )
            return int(cur.lastrowid)

    def insert_usage(self, record: dict[str, Any]) -> int:
        received_at = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(record, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO usage_events (
                    received_at, install_id, app_version, os_name, os_version,
                    task_category, success, duration_ms, failure_reason,
                    total_tokens, decode_tps, model_name, payload_json,
                    schema_version, capture_to_event_ms, event_to_inference_ms,
                    prefill_ms, end_of_speech_to_first_audio_ms,
                    action_to_verified_state_ms, barge_in_cancel_ms,
                    queue_depth, dropped_frames, ram_mb, vram_mb,
                    mode, autonomy_mode, loop_depth_used,
                    knowledge_delegation_rate, abstention_count,
                    gui_grounding_accuracy, recovery_success_rate,
                    stale_frame_rejections, barge_in_count, tool_profile
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    received_at,
                    record["install_id"],
                    record["app_version"],
                    record["os_name"],
                    record["os_version"],
                    record["task_category"],
                    1 if record["success"] else 0,
                    record["duration_ms"],
                    record["failure_reason"],
                    record["total_tokens"],
                    record["decode_tps"],
                    record["model_name"],
                    payload_json,
                    int(record.get("schema_version") or 1),
                    record.get("capture_to_event_ms"),
                    record.get("event_to_inference_ms"),
                    record.get("prefill_ms"),
                    record.get("end_of_speech_to_first_audio_ms"),
                    record.get("action_to_verified_state_ms"),
                    record.get("barge_in_cancel_ms"),
                    record.get("queue_depth"),
                    record.get("dropped_frames"),
                    record.get("ram_mb"),
                    record.get("vram_mb"),
                    record.get("mode"),
                    record.get("autonomy_mode"),
                    record.get("loop_depth_used"),
                    record.get("knowledge_delegation_rate"),
                    record.get("abstention_count"),
                    record.get("gui_grounding_accuracy"),
                    record.get("recovery_success_rate"),
                    record.get("stale_frame_rejections"),
                    record.get("barge_in_count"),
                    record.get("tool_profile"),
                ),
            )
            return int(cur.lastrowid)

    def insert_conversation(self, record: dict[str, Any]) -> int:
        received_at = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(record, ensure_ascii=False)
        verified_raw = record.get("verified")
        verified_int = None if verified_raw is None else (1 if verified_raw else 0)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO conversations (
                    received_at, install_id, app_version, os_name, os_version,
                    session_id, rating, feedback, message_count, payload_json,
                    schema_version, verified, task_category, tool_profile, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    received_at,
                    record["install_id"],
                    record["app_version"],
                    record["os_name"],
                    record["os_version"],
                    record["session_id"],
                    record["rating"],
                    record["feedback"],
                    len(record.get("messages", [])),
                    payload_json,
                    int(record.get("schema_version") or 1),
                    verified_int,
                    str(record.get("task_category") or ""),
                    str(record.get("tool_profile") or ""),
                    str(record.get("mode") or ""),
                ),
            )
            return int(cur.lastrowid)

    def get_summary(self) -> dict[str, Any]:
        with self._connect() as conn:
            crashes_count = conn.execute("SELECT COUNT(*) FROM crashes").fetchone()[0]
            usage_count = conn.execute("SELECT COUNT(*) FROM usage_events").fetchone()[0]
            conv_count = conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]

            os_rows = conn.execute(
                """
                SELECT os_name, COUNT(*) AS cnt FROM (
                    SELECT os_name FROM crashes
                    UNION ALL
                    SELECT os_name FROM usage_events
                    UNION ALL
                    SELECT os_name FROM conversations
                )
                GROUP BY os_name
                ORDER BY cnt DESC
                """
            ).fetchall()
            os_breakdown = {row["os_name"]: int(row["cnt"]) for row in os_rows}

            top_crash_rows = conn.execute(
                """
                SELECT exception_type, COUNT(*) AS cnt
                FROM crashes
                GROUP BY exception_type
                ORDER BY cnt DESC
                LIMIT 10
                """
            ).fetchall()
            top_crash_types = [
                {"exception_type": row["exception_type"], "count": int(row["cnt"])}
                for row in top_crash_rows
            ]

            if usage_count > 0:
                passed_count = conn.execute(
                    "SELECT COUNT(*) FROM usage_events WHERE success = 1"
                ).fetchone()[0]
                pass_rate: Optional[float] = round(passed_count / usage_count, 4)
            else:
                pass_rate = None

        return {
            "schema_version": SCHEMA_VERSION,
            "counts": {
                "crashes": int(crashes_count),
                "usage_events": int(usage_count),
                "conversations": int(conv_count),
            },
            "os_breakdown": os_breakdown,
            "top_crash_types": top_crash_types,
            "pass_rate": pass_rate,
        }

    def get_v2_metrics(
        self,
        *,
        mode: Optional[str] = None,
        tool_profile: Optional[str] = None,
    ) -> dict[str, Any]:
        """Compute p50/p95/p99 latency, runtime health, and agency aggregates."""
        where_clauses: list[str] = []
        params: list[Any] = []
        if mode:
            where_clauses.append("mode = ?")
            params.append(mode)
        if tool_profile:
            where_clauses.append("tool_profile = ?")
            params.append(tool_profile)
        where_sql = f"WHERE {' AND '.join(where_clauses)}" if where_clauses else ""

        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT
                    schema_version, success, duration_ms,
                    capture_to_event_ms, event_to_inference_ms, prefill_ms,
                    end_of_speech_to_first_audio_ms, action_to_verified_state_ms,
                    barge_in_cancel_ms, queue_depth, dropped_frames, ram_mb, vram_mb,
                    mode, autonomy_mode, loop_depth_used,
                    knowledge_delegation_rate, abstention_count,
                    gui_grounding_accuracy, recovery_success_rate,
                    stale_frame_rejections, barge_in_count, tool_profile
                FROM usage_events
                {where_sql}
                """,
                params,
            ).fetchall()

        latency_fields = (
            "duration_ms",
            "capture_to_event_ms",
            "event_to_inference_ms",
            "prefill_ms",
            "end_of_speech_to_first_audio_ms",
            "action_to_verified_state_ms",
            "barge_in_cancel_ms",
        )
        latency: dict[str, Any] = {}
        for field_name in latency_fields:
            vals = [float(r[field_name]) for r in rows if r[field_name] is not None]
            latency[field_name] = _compute_percentiles(vals)

        queue_vals = [float(r["queue_depth"]) for r in rows if r["queue_depth"] is not None]
        ram_vals = [float(r["ram_mb"]) for r in rows if r["ram_mb"] is not None]
        vram_vals = [float(r["vram_mb"]) for r in rows if r["vram_mb"] is not None]
        dropped_total = sum(int(r["dropped_frames"]) for r in rows if r["dropped_frames"] is not None)

        mode_breakdown: dict[str, int] = {}
        autonomy_breakdown: dict[str, int] = {}
        loop_depth_breakdown: dict[str, int] = {}
        tool_profile_breakdown: dict[str, int] = {}

        for r in rows:
            if r["mode"]:
                mode_breakdown[r["mode"]] = mode_breakdown.get(r["mode"], 0) + 1
            if r["autonomy_mode"]:
                autonomy_breakdown[r["autonomy_mode"]] = (
                    autonomy_breakdown.get(r["autonomy_mode"], 0) + 1
                )
            if r["loop_depth_used"] is not None:
                k = f"T={int(r['loop_depth_used'])}"
                loop_depth_breakdown[k] = loop_depth_breakdown.get(k, 0) + 1
            if r["tool_profile"]:
                tool_profile_breakdown[r["tool_profile"]] = (
                    tool_profile_breakdown.get(r["tool_profile"], 0) + 1
                )

        kd_vals = [
            float(r["knowledge_delegation_rate"])
            for r in rows
            if r["knowledge_delegation_rate"] is not None
        ]
        gui_vals = [
            float(r["gui_grounding_accuracy"])
            for r in rows
            if r["gui_grounding_accuracy"] is not None
        ]
        rec_vals = [
            float(r["recovery_success_rate"])
            for r in rows
            if r["recovery_success_rate"] is not None
        ]
        abstention_total = sum(
            int(r["abstention_count"]) for r in rows if r["abstention_count"] is not None
        )
        abstention_events = sum(
            1 for r in rows if r["abstention_count"] is not None and int(r["abstention_count"]) > 0
        )
        kd_events = sum(
            1
            for r in rows
            if r["knowledge_delegation_rate"] is not None or r["abstention_count"] is not None
        )
        offline_abstention_rate = (
            round(abstention_events / kd_events, 4) if kd_events > 0 else None
        )
        stale_frame_total = sum(
            int(r["stale_frame_rejections"])
            for r in rows
            if r["stale_frame_rejections"] is not None
        )
        barge_in_total = sum(
            int(r["barge_in_count"]) for r in rows if r["barge_in_count"] is not None
        )
        v2_count = sum(1 for r in rows if int(r["schema_version"] or 1) >= 2)

        return {
            "schema_version": SCHEMA_VERSION,
            "filters": {"mode": mode, "tool_profile": tool_profile},
            "sample_count": len(rows),
            "v2_sample_count": v2_count,
            "latency_ms": latency,
            "runtime_health": {
                "queue_depth": _compute_percentiles(queue_vals),
                "dropped_frames_total": dropped_total,
                "ram_mb": _compute_percentiles(ram_vals),
                "vram_mb": _compute_percentiles(vram_vals),
                "mode_breakdown": mode_breakdown,
                "autonomy_mode_breakdown": autonomy_breakdown,
                "loop_depth_breakdown": loop_depth_breakdown,
                "tool_profile_breakdown": tool_profile_breakdown,
            },
            "quality_and_agency": {
                "knowledge_delegation_rate": _compute_percentiles(kd_vals),
                "abstention_count_total": abstention_total,
                "offline_abstention_rate": offline_abstention_rate,
                "gui_grounding_accuracy": _compute_percentiles(gui_vals),
                "recovery_success_rate": _compute_percentiles(rec_vals),
                "stale_frame_rejections_total": stale_frame_total,
                "barge_in_count_total": barge_in_total,
            },
        }

    def iter_export(self, kind: str, limit: int = 1000) -> Iterator[dict[str, Any]]:
        table_map = {
            "crashes": "crashes",
            "usage": "usage_events",
            "conversations": "conversations",
        }
        table = table_map[kind]
        with self._connect() as conn:
            cursor = conn.execute(
                f"SELECT id, received_at, payload_json FROM {table} ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            for row in cursor:
                payload = json.loads(row["payload_json"])
                yield {
                    "id": int(row["id"]),
                    "received_at": row["received_at"],
                    **payload,
                }


# ---------------------------------------------------------------------------
# Pydantic v2 request schemas
# ---------------------------------------------------------------------------


class CrashReport(BaseModel):
    install_id: str = Field(..., min_length=1, max_length=128)
    app_version: str = Field(default="unknown", max_length=64)
    os_name: str = Field(default="unknown", max_length=64)
    os_version: str = Field(default="", max_length=128)
    python_version: str = Field(default="", max_length=64)
    exception_type: str = Field(..., min_length=1, max_length=256)
    exception_message: str = Field(default="", max_length=8192)
    traceback: str = Field(default="", max_length=65536)
    context: dict[str, Any] = Field(default_factory=dict)


class UsageEvent(BaseModel):
    install_id: str = Field(..., min_length=1, max_length=128)
    app_version: str = Field(default="unknown", max_length=64)
    os_name: str = Field(default="unknown", max_length=64)
    os_version: str = Field(default="", max_length=128)
    task_category: str = Field(default="general", max_length=128)
    success: bool = True
    duration_ms: Optional[float] = Field(default=None, ge=0)
    failure_reason: str = Field(default="", max_length=512)
    total_tokens: Optional[int] = Field(default=None, ge=0)
    decode_tps: Optional[float] = Field(default=None, ge=0)
    model_name: str = Field(default="", max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)

    # Schema v2 (Friday Mode & Knowledge Delegation — optional for v0.2 compatibility)
    schema_version: int = Field(default=1, ge=1, le=10)
    capture_to_event_ms: Optional[float] = Field(default=None, ge=0)
    event_to_inference_ms: Optional[float] = Field(default=None, ge=0)
    prefill_ms: Optional[float] = Field(default=None, ge=0)
    end_of_speech_to_first_audio_ms: Optional[float] = Field(default=None, ge=0)
    action_to_verified_state_ms: Optional[float] = Field(default=None, ge=0)
    barge_in_cancel_ms: Optional[float] = Field(default=None, ge=0)
    queue_depth: Optional[int] = Field(default=None, ge=0)
    dropped_frames: Optional[int] = Field(default=None, ge=0)
    ram_mb: Optional[float] = Field(default=None, ge=0)
    vram_mb: Optional[float] = Field(default=None, ge=0)
    mode: Optional[str] = Field(default=None, max_length=32)
    autonomy_mode: Optional[str] = Field(default=None, max_length=32)
    loop_depth_used: Optional[int] = Field(default=None, ge=1, le=8)
    knowledge_delegation_rate: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    abstention_count: Optional[int] = Field(default=None, ge=0)
    gui_grounding_accuracy: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    recovery_success_rate: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    stale_frame_rejections: Optional[int] = Field(default=None, ge=0)
    barge_in_count: Optional[int] = Field(default=None, ge=0)
    tool_profile: Optional[str] = Field(default=None, max_length=32)


class ConversationReport(BaseModel):
    install_id: str = Field(..., min_length=1, max_length=128)
    app_version: str = Field(default="unknown", max_length=64)
    os_name: str = Field(default="unknown", max_length=64)
    os_version: str = Field(default="", max_length=128)
    session_id: str = Field(..., min_length=1, max_length=128)
    messages: list[dict[str, Any]] = Field(default_factory=list)
    trajectory: list[dict[str, Any]] = Field(default_factory=list)
    rating: Optional[int] = Field(default=None, ge=1, le=5)
    feedback: str = Field(default="", max_length=4096)
    schema_version: int = Field(default=1, ge=1, le=10)
    verified: Optional[bool] = None
    task_category: str = Field(default="", max_length=128)
    tool_profile: str = Field(default="", max_length=32)
    mode: str = Field(default="", max_length=32)


# ---------------------------------------------------------------------------
# FastAPI application factory
# ---------------------------------------------------------------------------


def _extract_bearer_token(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip()


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip() or "unknown"
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def create_app(
    *,
    db_path: Optional[str | Path] = None,
    admin_api_key: Optional[str] = None,
    ingest_api_key: Optional[str] = None,
    rate_limit_per_min: Optional[int] = None,
    max_body_bytes: Optional[int] = None,
) -> FastAPI:
    """Create and configure the OpenFriday Phase 2 telemetry FastAPI app."""
    resolved_db = Path(
        db_path if db_path is not None else os.environ.get("TELEMETRY_DB_PATH", DEFAULT_DB_PATH)
    )
    resolved_rate_limit = (
        int(rate_limit_per_min)
        if rate_limit_per_min is not None
        else int(os.environ.get("RATE_LIMIT_PER_MIN", str(DEFAULT_RATE_LIMIT_PER_MIN)))
    )
    resolved_max_body = (
        int(max_body_bytes)
        if max_body_bytes is not None
        else int(os.environ.get("MAX_BODY_BYTES", str(DEFAULT_MAX_BODY_BYTES)))
    )

    store = TelemetryStore(resolved_db)
    limiter = TokenBucketRateLimiter(rate_per_min=resolved_rate_limit)

    app = FastAPI(
        title="OpenFriday Telemetry Ingestion API",
        version=APP_VERSION,
        description="Privacy-first, opt-in telemetry ingestion service for OpenFriday.",
    )
    app.state.store = store
    app.state.limiter = limiter

    def _get_admin_key() -> str:
        if admin_api_key is not None:
            return admin_api_key
        return os.environ.get("ADMIN_API_KEY", "").strip()

    def _get_ingest_key() -> str:
        if ingest_api_key is not None:
            return ingest_api_key
        return os.environ.get("INGEST_API_KEY", "").strip()

    @app.middleware("http")
    async def limit_request_body_size(request: Request, call_next: Any) -> Any:
        content_length = request.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > resolved_max_body:
                    return JSONResponse(
                        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                        content={"detail": "Request body too large"},
                    )
            except ValueError:
                pass

        body = await request.body()
        if len(body) > resolved_max_body:
            return JSONResponse(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                content={"detail": "Request body too large"},
            )
        return await call_next(request)

    def require_admin(authorization: Optional[str] = Header(default=None)) -> None:
        expected = _get_admin_key()
        if not expected:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="ADMIN_API_KEY is not configured",
            )
        token = _extract_bearer_token(authorization)
        if not token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing Bearer token",
            )
        if not hmac.compare_digest(token, expected):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid admin token",
            )

    def check_ingest_access(
        request: Request,
        authorization: Optional[str] = Header(default=None),
        x_api_key: Optional[str] = Header(default=None),
    ) -> None:
        allowed, retry_after = limiter.allow(_client_ip(request))
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Rate limit exceeded",
                headers={"Retry-After": str(int(retry_after))},
            )
        expected = _get_ingest_key()
        if expected:
            token = _extract_bearer_token(authorization) or (x_api_key.strip() if x_api_key else None)
            if not token:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Missing ingest API key",
                )
            if not hmac.compare_digest(token, expected):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Invalid ingest API key",
                )

    @app.get("/health")
    def health() -> dict[str, Any]:
        try:
            ready = store.health_check()
        except sqlite3.Error as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Database unavailable: {exc}",
            ) from exc
        if not ready:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database not ready",
            )
        return {
            "status": "ok",
            "version": APP_VERSION,
            "schema_version": SCHEMA_VERSION,
            "db": "ready",
        }

    @app.post(
        "/v1/ingest/crash",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(check_ingest_access)],
    )
    def ingest_crash(report: CrashReport) -> dict[str, Any]:
        cleaned = scrub_value(report.model_dump(), scrub_base64=False)
        row_id = store.insert_crash(cleaned)
        return {"status": "accepted", "id": row_id}

    @app.post(
        "/v1/ingest/usage",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(check_ingest_access)],
    )
    def ingest_usage(event: UsageEvent) -> dict[str, Any]:
        cleaned = scrub_value(event.model_dump(), scrub_base64=False)
        row_id = store.insert_usage(cleaned)
        return {"status": "accepted", "id": row_id}

    @app.post(
        "/v1/ingest/conversation",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(check_ingest_access)],
    )
    def ingest_conversation(report: ConversationReport) -> dict[str, Any]:
        cleaned = scrub_value(report.model_dump(), scrub_base64=True)
        row_id = store.insert_conversation(cleaned)
        return {"status": "accepted", "id": row_id}

    @app.get("/v1/stats/summary", dependencies=[Depends(require_admin)])
    def stats_summary() -> dict[str, Any]:
        return store.get_summary()

    @app.get("/v1/stats/percentiles", dependencies=[Depends(require_admin)])
    @app.get("/v2/stats/friday-mode", dependencies=[Depends(require_admin)])
    def stats_percentiles(
        mode: Optional[str] = Query(default=None, max_length=32),
        tool_profile: Optional[str] = Query(default=None, max_length=32),
    ) -> dict[str, Any]:
        return store.get_v2_metrics(mode=mode, tool_profile=tool_profile)

    @app.get("/v1/export/{kind}", dependencies=[Depends(require_admin)])
    def export_ndjson(
        kind: str,
        limit: int = Query(default=1000, ge=1, le=100000),
    ) -> StreamingResponse:
        if kind not in ("crashes", "usage", "conversations"):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Unknown export kind; expected crashes, usage, or conversations",
            )

        def _stream() -> Iterator[bytes]:
            for item in store.iter_export(kind, limit=limit):
                yield (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")

        return StreamingResponse(_stream(), media_type="application/x-ndjson")

    return app


app = create_app()
