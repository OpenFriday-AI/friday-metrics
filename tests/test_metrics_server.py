"""Tests for the OpenFriday v0.2 Phase 2 telemetry ingestion server."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parents[1]
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from server import create_app  # noqa: E402


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "telemetry.db"


@pytest.fixture()
def client(db_path: Path) -> TestClient:
    app = create_app(
        db_path=db_path,
        admin_api_key="super-secret-admin",
        ingest_api_key="",
        rate_limit_per_min=100,
    )
    return TestClient(app)


def test_health_and_wal_mode(client: TestClient, db_path: Path) -> None:
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "version": "0.2.0", "db": "ready"}

    conn = sqlite3.connect(str(db_path))
    try:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    finally:
        conn.close()
    assert str(mode).lower() == "wal"


def test_ingest_crash_and_server_side_scrubbing(client: TestClient) -> None:
    payload = {
        "install_id": "inst-001",
        "app_version": "0.2.0",
        "os_name": "Linux",
        "os_version": "6.8",
        "python_version": "3.12.3",
        "exception_type": "RuntimeError",
        "exception_message": (
            "Failed reading /home/alice/secrets.txt and /Users/bob/key.pem "
            "and C:\\Users\\charlie\\token.json with Bearer eyJhbGciOiJIUzI1NiJ9.abc "
            "and sk-proj-1234567890abcdef1234567890"
        ),
        "traceback": (
            'File "/home/alice/Friday/agent.py", line 42\n'
            "RuntimeError: api_key=my_super_secret_token_99999"
        ),
        "context": {
            "user_path": "/home/alice/Desktop/notes.txt",
            "email": "alice@example.com",
        },
    }
    resp = client.post("/v1/ingest/crash", json=payload)
    assert resp.status_code == 201
    body = resp.json()
    assert body["status"] == "accepted"
    assert isinstance(body["id"], int)

    export = client.get(
        "/v1/export/crashes",
        headers={"Authorization": "Bearer super-secret-admin"},
    )
    assert export.status_code == 200
    assert "application/x-ndjson" in export.headers["content-type"]
    lines = [json.loads(line) for line in export.text.strip().splitlines()]
    assert len(lines) == 1
    row = lines[0]
    serialized = json.dumps(row)
    assert "alice" not in serialized
    assert "bob" not in serialized
    assert "charlie" not in serialized
    assert "eyJhbGciOiJIUzI1NiJ9" not in serialized
    assert "sk-proj-1234567890abcdef1234567890" not in serialized
    assert "my_super_secret_token_99999" not in serialized
    assert "alice@example.com" not in serialized
    assert "/home/<REDACTED>" in row["exception_message"]
    assert "/Users/<REDACTED>" in row["exception_message"]
    assert "C:\\Users\\<REDACTED>" in row["exception_message"]


def test_ingest_usage_and_summary(client: TestClient) -> None:
    events = [
        {
            "install_id": "inst-1",
            "app_version": "0.2.0",
            "os_name": "Linux",
            "task_category": "coding",
            "success": True,
            "duration_ms": 1250.5,
            "total_tokens": 800,
            "decode_tps": 42.3,
            "model_name": "qwen3-8b",
            "metadata": {"steps": 3},
        },
        {
            "install_id": "inst-2",
            "app_version": "0.2.0",
            "os_name": "Darwin",
            "task_category": "browser",
            "success": False,
            "duration_ms": 5000.0,
            "failure_reason": "timeout",
            "total_tokens": 1200,
            "decode_tps": 35.1,
            "model_name": "qwen3-8b",
            "metadata": {"steps": 10},
        },
    ]
    for ev in events:
        r = client.post("/v1/ingest/usage", json=ev)
        assert r.status_code == 201

    # Add two crashes of different types
    for exc_type in ("ValueError", "ValueError", "KeyError"):
        r = client.post(
            "/v1/ingest/crash",
            json={
                "install_id": "inst-1",
                "os_name": "Linux",
                "exception_type": exc_type,
                "exception_message": "boom",
            },
        )
        assert r.status_code == 201

    summary_resp = client.get(
        "/v1/stats/summary",
        headers={"Authorization": "Bearer super-secret-admin"},
    )
    assert summary_resp.status_code == 200
    data = summary_resp.json()
    assert data["counts"] == {"crashes": 3, "usage_events": 2, "conversations": 0}
    assert data["os_breakdown"]["Linux"] == 4
    assert data["os_breakdown"]["Darwin"] == 1
    assert data["top_crash_types"][0] == {"exception_type": "ValueError", "count": 2}
    assert data["top_crash_types"][1] == {"exception_type": "KeyError", "count": 1}
    assert data["pass_rate"] == pytest.approx(0.5)


def test_ingest_conversation_scrubs_base64_and_secrets(client: TestClient) -> None:
    big_b64 = "A" * 400
    data_uri = f"data:image/png;base64,{big_b64}"
    payload = {
        "install_id": "inst-conv-1",
        "app_version": "0.2.0",
        "os_name": "Windows",
        "session_id": "sess-123",
        "messages": [
            {"role": "user", "content": f"Check screenshot {data_uri}"},
            {"role": "assistant", "content": f"Raw blob {big_b64} and token ghp_1234567890abcdefghij123456"},
        ],
        "trajectory": [{"step": 1, "tool": "screenshot", "img": data_uri}],
        "rating": 5,
        "feedback": "Great job on /Users/neithan/project!",
    }
    resp = client.post("/v1/ingest/conversation", json=payload)
    assert resp.status_code == 201

    export = client.get(
        "/v1/export/conversations?limit=10",
        headers={"Authorization": "Bearer super-secret-admin"},
    )
    assert export.status_code == 200
    rows = [json.loads(line) for line in export.text.strip().splitlines()]
    assert len(rows) == 1
    raw = json.dumps(rows[0])
    assert big_b64 not in raw
    assert "ghp_1234567890abcdefghij123456" not in raw
    assert "neithan" not in raw
    assert "<REDACTED_BASE64_BLOB>" in raw


def test_admin_auth_enforcement(db_path: Path) -> None:
    # Unconfigured ADMIN_API_KEY -> 503
    app_no_key = create_app(db_path=db_path, admin_api_key="")
    c_no_key = TestClient(app_no_key)
    assert c_no_key.get("/v1/stats/summary").status_code == 503
    assert c_no_key.get("/v1/export/crashes").status_code == 503

    # Configured ADMIN_API_KEY -> 401 missing, 403 wrong, 200 right
    app_key = create_app(db_path=db_path, admin_api_key="top-secret")
    c_key = TestClient(app_key)
    assert c_key.get("/v1/stats/summary").status_code == 401
    assert (
        c_key.get("/v1/stats/summary", headers={"Authorization": "Bearer wrong"}).status_code
        == 403
    )
    assert (
        c_key.get("/v1/stats/summary", headers={"Authorization": "Bearer top-secret"}).status_code
        == 200
    )
    assert (
        c_key.get("/v1/export/unknown", headers={"Authorization": "Bearer top-secret"}).status_code
        == 404
    )


def test_optional_ingest_api_key(db_path: Path) -> None:
    app = create_app(db_path=db_path, ingest_api_key="ingest-secret")
    c = TestClient(app)
    payload = {"install_id": "i1", "exception_type": "Err"}

    assert c.post("/v1/ingest/crash", json=payload).status_code == 401
    assert (
        c.post(
            "/v1/ingest/crash",
            json=payload,
            headers={"Authorization": "Bearer wrong"},
        ).status_code
        == 403
    )
    assert (
        c.post(
            "/v1/ingest/crash",
            json=payload,
            headers={"Authorization": "Bearer ingest-secret"},
        ).status_code
        == 201
    )


def test_rate_limiting(db_path: Path) -> None:
    app = create_app(db_path=db_path, rate_limit_per_min=2)
    c = TestClient(app)
    payload = {"install_id": "i1", "exception_type": "Err"}

    assert c.post("/v1/ingest/crash", json=payload).status_code == 201
    assert c.post("/v1/ingest/crash", json=payload).status_code == 201
    r3 = c.post("/v1/ingest/crash", json=payload)
    assert r3.status_code == 429
    assert "retry-after" in {k.lower() for k in r3.headers}


def test_max_body_size_middleware(db_path: Path) -> None:
    app = create_app(db_path=db_path, max_body_bytes=1024)
    c = TestClient(app)
    oversized = {
        "install_id": "i1",
        "exception_type": "Err",
        "traceback": "x" * 2048,
    }
    resp = c.post("/v1/ingest/crash", json=oversized)
    assert resp.status_code == 413
