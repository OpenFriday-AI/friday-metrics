"""
OpenFriday v0.2 — Phase 2 Production Telemetry Ingestion API.

FastAPI + Pydantic v2 + SQLite (WAL mode) service for receiving strictly opt-in
crash reports, anonymous usage metrics, and sanitized conversation trajectories.
Client IP addresses are used only for in-memory rate limiting and are never
persisted to disk.
"""

from __future__ import annotations

import hmac
import json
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

APP_VERSION = "0.2.0"
DEFAULT_DB_PATH = "data/telemetry.db"
DEFAULT_RATE_LIMIT_PER_MIN = 60
DEFAULT_MAX_BODY_BYTES = 512 * 1024  # 512 KB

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
                    total_tokens, decode_tps, model_name, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
                ),
            )
            return int(cur.lastrowid)

    def insert_conversation(self, record: dict[str, Any]) -> int:
        received_at = datetime.now(timezone.utc).isoformat()
        payload_json = json.dumps(record, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO conversations (
                    received_at, install_id, app_version, os_name, os_version,
                    session_id, rating, feedback, message_count, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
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
            "counts": {
                "crashes": int(crashes_count),
                "usage_events": int(usage_count),
                "conversations": int(conv_count),
            },
            "os_breakdown": os_breakdown,
            "top_crash_types": top_crash_types,
            "pass_rate": pass_rate,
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
    def health() -> dict[str, str]:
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
        return {"status": "ok", "version": APP_VERSION, "db": "ready"}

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
