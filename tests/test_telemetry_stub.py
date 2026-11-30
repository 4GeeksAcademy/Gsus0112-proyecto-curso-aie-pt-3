"""Pruebas unitarias y de arquitectura para la captura de telemetría (Fase 2: Stub + Frontend)."""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import anyio.to_thread
import pytest
import starlette.concurrency

import services.api.routers.telemetry as telemetry_router_module
from services.api.main import app
from tests.conftest import run_async

REPO_ROOT = Path(__file__).resolve().parents[1]
BACKOFFICE_DIR = REPO_ROOT / "uis" / "backoffice"


@pytest.fixture(autouse=True)
def _inline_threadpool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ejecuta handlers síncronos en línea dentro del sandbox sin abrir socketpair."""

    async def _sync_inline(func: Any, *args: Any, **_kwargs: Any) -> Any:
        return func(*args)

    async def _starlette_inline(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", _sync_inline)
    monkeypatch.setattr(starlette.concurrency, "run_in_threadpool", _starlette_inline)


def _asgi_post_json(url: str, payload: Any) -> tuple[int, Any]:
    parsed = urlsplit(url)
    body_bytes = json.dumps(payload).encode("utf-8")
    headers = [
        (b"host", b"testserver"),
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body_bytes)).encode("ascii")),
    ]
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode("ascii"),
        "query_string": parsed.query.encode("ascii"),
        "headers": headers,
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }

    sent = False
    status_code = 500
    chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    run_async(app(scope, receive, send))
    raw = b"".join(chunks)
    return status_code, json.loads(raw.decode("utf-8")) if raw else None


def _sample_envelope(event_type: str, properties: dict[str, Any], user_id: str | None = "usr_42") -> dict[str, Any]:
    return {
        "eventId": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
        "timestamp": "2026-11-30T20:00:00.000Z",
        "sessionId": "8f14e45f-ceea-467a-a8f7-123456789abc",
        "userId": user_id,
        "event_type": event_type,
        "schemaVersion": "1.0.0",
        "requestId": "req-telemetry-batch-001",
        "properties": properties,
    }


def test_post_telemetry_events_accepts_batch_logs_types_and_returns_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """POST /telemetry/events valida el envelope, registra cada event_type y devuelve {"received": N}."""
    batch = {
        "events": [
            _sample_envelope(
                "inbound_order_created",
                {
                    "warehouse": "los_angeles",
                    "country": "US",
                    "client_id": "boreal_athletics",
                    "product_id": "TF-FSH-001",
                    "product_category": "fashion",
                    "quantity": 120,
                    "order_id": "INB-10",
                    "reference": "PO-2026-0412",
                    "resulting_stock": 285,
                },
            ),
            _sample_envelope(
                "stock_threshold_triggered",
                {
                    "warehouse": "zaragoza",
                    "country": "ES",
                    "client_id": "kova_electronics",
                    "product_id": "TF-ELC-002",
                    "product_category": "electronics",
                    "quantity": 8,
                    "previous_stock": 25,
                    "threshold_quantity": 50,
                    "severity": "critical",
                    "trigger_order_id": "OUT-44",
                },
            ),
            _sample_envelope(
                "auth_login_failed",
                {"failure_reason": "invalid_credentials"},
                user_id=None,
            ),
        ]
    }

    with caplog.at_level(logging.INFO, logger="api.telemetry"):
        status_code, body = _asgi_post_json("/telemetry/events", batch)

    assert status_code == 200
    assert body == {"received": 3}
    log_text = " ".join(record.getMessage() for record in caplog.records)
    assert "Received 3 telemetry event(s)" in log_text
    assert "inbound_order_created" in log_text
    assert "stock_threshold_triggered" in log_text
    assert "auth_login_failed" in log_text


def test_post_telemetry_events_handles_empty_batch() -> None:
    status_code, body = _asgi_post_json("/telemetry/events", {"events": []})
    assert status_code == 200
    assert body == {"received": 0}


def test_post_telemetry_events_rejects_malformed_envelope_or_extra_fields() -> None:
    # 1. Falta sessionId y requestId
    status_missing, _ = _asgi_post_json(
        "/telemetry/events",
        {
            "events": [
                {
                    "eventId": "f47ac10b-58cc-4372-a567-0e02b2c3d479",
                    "timestamp": "2026-11-30T20:00:00Z",
                    "event_type": "inbound_order_created",
                    "schemaVersion": "1.0.0",
                    "properties": {},
                }
            ]
        },
    )
    assert status_missing == 422

    # 2. event_type no respeta taxonomía entidad_acción
    bad_type = _sample_envelope("InvalidCamelCaseEvent", {})
    status_bad_type, _ = _asgi_post_json("/telemetry/events", {"events": [bad_type]})
    assert status_bad_type == 422

    # 3. Clave infiltrada fuera del Event Envelope (extra="forbid")
    extra_key_env = _sample_envelope("page_load_measured", {"route_path": "/"})
    extra_key_env["raw_password"] = "secret"
    status_extra, _ = _asgi_post_json("/telemetry/events", {"events": [extra_key_env]})
    assert status_extra == 422


def test_telemetry_endpoint_env_configuration_and_examples(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TELEMETRY_ENDPOINT", "https://telemetry.trackflow.internal/telemetry/events")
    reloaded = importlib.reload(telemetry_router_module)
    try:
        assert reloaded.TELEMETRY_ENDPOINT == "https://telemetry.trackflow.internal/telemetry/events"
    finally:
        monkeypatch.delenv("TELEMETRY_ENDPOINT", raising=False)
        importlib.reload(telemetry_router_module)

    root_env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
    fe_env_example = (BACKOFFICE_DIR / ".env.example").read_text(encoding="utf-8")
    assert "TELEMETRY_ENDPOINT=" in root_env_example
    assert "NEXT_PUBLIC_TELEMETRY_ENDPOINT=" in fe_env_example


def test_frontend_architecture_uses_sole_track_entrypoint_and_covers_mandatory_events() -> None:
    """Verifica que solo TelemetryService envía lotes HTTP y que todas las métricas obligatorias usan track()."""
    telemetry_service_file = BACKOFFICE_DIR / "src" / "services" / "telemetry.ts"
    assert telemetry_service_file.exists()

    source_files = [
        p
        for p in list((BACKOFFICE_DIR / "src").rglob("*.ts*"))
        + list((BACKOFFICE_DIR / "app").rglob("*.ts*"))
        if p.is_file()
    ]

    all_instrumented_text = ""
    for file_path in source_files:
        text = file_path.read_text(encoding="utf-8")
        if file_path.resolve() != telemetry_service_file.resolve():
            assert "NEXT_PUBLIC_TELEMETRY_ENDPOINT" not in text, (
                f"{file_path} lee NEXT_PUBLIC_TELEMETRY_ENDPOINT directamente fuera de TelemetryService"
            )
            assert "/telemetry/events" not in text, (
                f"{file_path} invoca /telemetry/events fuera de TelemetryService"
            )
            all_instrumented_text += "\n" + text

    mandatory_briefing_events = [
        "inbound_order_created",
        "outbound_order_created",
        "stock_threshold_triggered",
        "direct_stock_edit_rejected",
        "inventory_discrepancy_detected",
    ]
    for ev in mandatory_briefing_events:
        assert f"track('{ev}'" in all_instrumented_text, f"Métrica obligatoria no instrumentada: {ev}"

    transversal_technical_events = [
        "frontend_error_uncaught",
        "page_load_measured",
        "api_latency_recorded",
        "backoffice_section_viewed",
        "auth_login_failed",
        "auth_login_succeeded",
        "session_expired",
    ]
    for ev in transversal_technical_events:
        assert f"track('{ev}'" in all_instrumented_text, f"Evento técnico transversal ausente: {ev}"
