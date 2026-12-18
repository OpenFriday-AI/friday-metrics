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
    assert resp.json() == {"status": "ok", "version": "0.3.0", "schema_version": 2, "db": "ready"}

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
        "feedback": "Great job on /Users/alice/project!",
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
    assert "alice" not in raw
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


def test_v02_to_v03_non_destructive_sqlite_migration(tmp_path: Path) -> None:
    """Create a legacy v0.2 database and verify non-destructive migration to Schema v2."""
    legacy_db = tmp_path / "legacy_v02.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE crashes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL, install_id TEXT NOT NULL,
            app_version TEXT NOT NULL, os_name TEXT NOT NULL, os_version TEXT NOT NULL,
            python_version TEXT NOT NULL, exception_type TEXT NOT NULL,
            exception_message TEXT NOT NULL, traceback TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL, install_id TEXT NOT NULL,
            app_version TEXT NOT NULL, os_name TEXT NOT NULL, os_version TEXT NOT NULL,
            task_category TEXT NOT NULL, success INTEGER NOT NULL, duration_ms REAL,
            failure_reason TEXT NOT NULL, total_tokens INTEGER, decode_tps REAL,
            model_name TEXT NOT NULL, payload_json TEXT NOT NULL
        );
        CREATE TABLE conversations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            received_at TEXT NOT NULL, install_id TEXT NOT NULL,
            app_version TEXT NOT NULL, os_name TEXT NOT NULL, os_version TEXT NOT NULL,
            session_id TEXT NOT NULL, rating INTEGER, feedback TEXT NOT NULL,
            message_count INTEGER NOT NULL, payload_json TEXT NOT NULL
        );
        INSERT INTO usage_events (
            received_at, install_id, app_version, os_name, os_version,
            task_category, success, duration_ms, failure_reason,
            total_tokens, decode_tps, model_name, payload_json
        ) VALUES (
            '2026-12-01T00:00:00Z', 'legacy-1', '0.2.0', 'Linux', '6.8',
            'chat', 1, 500.0, '', 200, 40.0, 'lfm3', '{}'
        );
        """
    )
    conn.commit()
    conn.close()

    app = create_app(db_path=legacy_db, admin_api_key="adm")
    c = TestClient(app)
    # Existing v0.2 row is preserved and new v0.2 + v0.3 payloads both ingest cleanly
    r_v1 = c.post(
        "/v1/ingest/usage",
        json={"install_id": "v02-client", "app_version": "0.2.2", "os_name": "Linux", "success": True},
    )
    assert r_v1.status_code == 201
    r_v2 = c.post(
        "/v1/ingest/usage",
        json={
            "install_id": "v03-client",
            "app_version": "0.3.0",
            "os_name": "Linux",
            "schema_version": 2,
            "mode": "friday_mode",
            "barge_in_cancel_ms": 31.5,
            "knowledge_delegation_rate": 0.9,
            "tool_profile": "core",
        },
    )
    assert r_v2.status_code == 201

    summary = c.get("/v1/stats/summary", headers={"Authorization": "Bearer adm"}).json()
    assert summary["counts"]["usage_events"] == 3


def test_schema_v2_percentiles_and_friday_mode_endpoint(client: TestClient) -> None:
    v2_events = [
        {
            "install_id": "inst-a",
            "app_version": "0.3.0",
            "os_name": "Linux",
            "schema_version": 2,
            "mode": "friday_mode",
            "autonomy_mode": "interactive",
            "tool_profile": "core",
            "loop_depth_used": 1,
            "capture_to_event_ms": 3.0,
            "event_to_inference_ms": 10.0,
            "prefill_ms": 80.0,
            "end_of_speech_to_first_audio_ms": 350.0,
            "action_to_verified_state_ms": 120.0,
            "barge_in_cancel_ms": 25.0,
            "queue_depth": 1,
            "dropped_frames": 0,
            "ram_mb": 1400.0,
            "vram_mb": 1300.0,
            "knowledge_delegation_rate": 0.8,
            "abstention_count": 0,
            "gui_grounding_accuracy": 0.9,
            "recovery_success_rate": 1.0,
            "stale_frame_rejections": 0,
            "barge_in_count": 1,
        },
        {
            "install_id": "inst-b",
            "app_version": "0.3.0",
            "os_name": "Darwin",
            "schema_version": 2,
            "mode": "friday_mode",
            "autonomy_mode": "delegated",
            "tool_profile": "core",
            "loop_depth_used": 2,
            "capture_to_event_ms": 7.0,
            "event_to_inference_ms": 20.0,
            "prefill_ms": 140.0,
            "end_of_speech_to_first_audio_ms": 550.0,
            "action_to_verified_state_ms": 240.0,
            "barge_in_cancel_ms": 45.0,
            "queue_depth": 4,
            "dropped_frames": 2,
            "ram_mb": 1600.0,
            "vram_mb": 1350.0,
            "knowledge_delegation_rate": 1.0,
            "abstention_count": 2,
            "gui_grounding_accuracy": 0.7,
            "recovery_success_rate": 0.5,
            "stale_frame_rejections": 3,
            "barge_in_count": 2,
        },
    ]
    for ev in v2_events:
        assert client.post("/v1/ingest/usage", json=ev).status_code == 201

    resp = client.get(
        "/v2/stats/friday-mode?mode=friday_mode&tool_profile=core",
        headers={"Authorization": "Bearer super-secret-admin"},
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["sample_count"] == 2
    assert data["v2_sample_count"] == 2
    assert data["latency_ms"]["barge_in_cancel_ms"]["p50"] == pytest.approx(35.0)
    assert data["latency_ms"]["end_of_speech_to_first_audio_ms"]["p50"] == pytest.approx(450.0)
    assert data["latency_ms"]["action_to_verified_state_ms"]["p50"] == pytest.approx(180.0)
    assert data["quality_and_agency"]["knowledge_delegation_rate"]["mean"] == pytest.approx(0.9)
    assert data["quality_and_agency"]["abstention_count_total"] == 2
    assert data["quality_and_agency"]["offline_abstention_rate"] == pytest.approx(0.5)
    assert data["quality_and_agency"]["gui_grounding_accuracy"]["mean"] == pytest.approx(0.8)
    assert data["quality_and_agency"]["recovery_success_rate"]["mean"] == pytest.approx(0.75)
    assert data["quality_and_agency"]["stale_frame_rejections_total"] == 3
    assert data["quality_and_agency"]["barge_in_count_total"] == 3
    assert data["runtime_health"]["dropped_frames_total"] == 2
    assert data["runtime_health"]["loop_depth_breakdown"] == {"T=1": 1, "T=2": 1}

    # Alias /v1/stats/percentiles returns identical payload
    alias = client.get(
        "/v1/stats/percentiles?mode=friday_mode&tool_profile=core",
        headers={"Authorization": "Bearer super-secret-admin"},
    )
    assert alias.status_code == 200
    assert alias.json() == data


def test_anonymized_training_export_pipeline(client: TestClient, db_path: Path, tmp_path: Path) -> None:
    from export_for_training import export_for_training

    # 1. Verified opt-in conversation (should be exported & scrubbed)
    assert (
        client.post(
            "/v1/ingest/conversation",
            json={
                "install_id": "secret-install-id-999",
                "session_id": "secret-session-abc",
                "app_version": "0.3.0",
                "os_name": "Linux",
                "schema_version": 2,
                "verified": True,
                "task_category": "knowledge_delegation",
                "tool_profile": "core",
                "mode": "friday_mode",
                "messages": [
                    {"role": "user", "content": "Check /home/alice/notes.md for alice@example.com"},
                    {"role": "assistant", "content": "I searched local docs and found your note."},
                ],
                "rating": 5,
                "feedback": "Worked great for bob@corp.io",
            },
        ).status_code
        == 201
    )
    # 2. Unverified / low-rating conversation (must be filtered out)
    assert (
        client.post(
            "/v1/ingest/conversation",
            json={
                "install_id": "inst-unverified",
                "session_id": "sess-low",
                "verified": False,
                "rating": 2,
                "messages": [
                    {"role": "user", "content": "Bad run"},
                    {"role": "assistant", "content": "Oops"},
                ],
            },
        ).status_code
        == 201
    )

    out_jsonl = tmp_path / "exported_train.jsonl"
    stats = export_for_training(db_path=db_path, output_jsonl=out_jsonl)
    assert stats["exported_count"] == 1
    lines = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 1
    sample = lines[0]
    raw = json.dumps(sample)
    assert "secret-install-id-999" not in raw
    assert "secret-session-abc" not in raw
    assert "alice" not in raw
    assert "bob@corp.io" not in raw
    assert sample["source"] == "openfriday_telemetry_v2"
    assert sample["category"] == "knowledge_delegation"
    assert sample["metadata"]["verified"] is True
    assert sample["metadata"]["tool_profile"] == "core"
    assert len(sample["messages"]) == 2
