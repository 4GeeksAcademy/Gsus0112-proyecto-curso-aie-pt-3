"""Suite de pruebas para Fase 4: Pipeline de Análisis con Pandas y `GET /telemetry/report`.

Verifica:
1. `services/telemetry/analysis.py` contiene las 4 funciones operacionales independientes,
   convierte `timestamp` con `pd.to_datetime(..., utc=True)` antes de agrupar y NO emplea
   bucles de Python (`for`, `while`, comprehensions) para calcular métricas.
2. Filtrado exacto `[start_date, end_date)` en SQL (inicio inclusivo, fin exclusivo, UTC) e
   idempotencia libre de efectos secundarios.
3. Exactitud matemática de `events_per_day`, `error_rate_by_type`, `api_latency_by_day` y
   `auth_failure_rate`.
4. `GET /telemetry/report`: ventana por defecto de 7 días, estructura `{ "period": { "from", "to" }, "metrics": {...} }`,
   validación `400` ante fechas inválidas, y caché en memoria con TTL de 60 segundos (`MISS` -> `HIT` -> expiración).
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
import uuid

import anyio.to_thread
import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import SQLModel, Session, create_engine
import starlette.concurrency

import services.api.cache as cache_module
import services.api.routers.telemetry as telemetry_router_module
from services.api.cache import TTLCache
from services.api.database import get_telemetry_db
from services.api.main import app
from services.telemetry.analysis import (
    get_api_latency_by_day,
    get_auth_failure_rate,
    get_cache_efficiency_by_route,
    get_error_rate_by_type,
    get_events_per_day,
)
from tests.conftest import run_async

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def report_test_engine(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Motor SQLite en memoria compartido entre `POST /telemetry/events` y `GET /telemetry/report`."""

    async def _sync_inline(func: Any, *args: Any, **_kwargs: Any) -> Any:
        return func(*args)

    async def _starlette_inline(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", _sync_inline)
    monkeypatch.setattr(starlette.concurrency, "run_in_threadpool", _starlette_inline)

    cache_module.app_cache.clear_all()

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)

    def _override_telemetry_db() -> Any:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_telemetry_db] = _override_telemetry_db
    try:
        yield engine
    finally:
        app.dependency_overrides.pop(get_telemetry_db, None)
        cache_module.app_cache.clear_all()


def _asgi_call(
    method: str,
    url: str,
    *,
    json_body: Any = None,
) -> tuple[int, Any, dict[str, str]]:
    parsed = urlsplit(url)
    body_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
    if json_body is not None:
        headers.append((b"content-type", b"application/json"))
    headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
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
    res_headers: dict[str, str] = {}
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
            for k, v in message.get("headers", []):
                res_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    run_async(app(scope, receive, send))
    raw = b"".join(chunks)
    return status_code, (json.loads(raw.decode("utf-8")) if raw else None), res_headers


def _make_event(
    event_type: str,
    timestamp_iso: str,
    properties: dict[str, Any],
    *,
    user_id: str | None = "usr_tech_01",
) -> dict[str, Any]:
    return {
        "eventId": str(uuid.uuid4()),
        "timestamp": timestamp_iso,
        "sessionId": "sess-report-test",
        "userId": user_id,
        "event_type": event_type,
        "schemaVersion": "1.0.0",
        "requestId": str(uuid.uuid4()),
        "properties": properties,
    }


def test_analysis_module_has_zero_python_loops_and_uses_utc_datetime_conversion() -> None:
    """Inspección AST de services/telemetry/analysis.py: cero bucles Python y uso explícito de utc=True."""
    analysis_path = REPO_ROOT / "services" / "telemetry" / "analysis.py"
    source = analysis_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(analysis_path))

    loop_nodes = [
        node
        for node in ast.walk(tree)
        if isinstance(
            node,
            (ast.For, ast.AsyncFor, ast.While, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
        )
    ]
    assert loop_nodes == [], f"Se detectaron construcciones iterativas prohibidas en analysis.py: {loop_nodes}"
    assert "pd.to_datetime" in source
    assert "utc=True" in source
    assert ".groupby(" in source
    assert ".to_dict(orient=" in source


def test_pandas_metric_functions_enforce_sql_window_and_compute_exact_aggregations(
    report_test_engine: Any,
) -> None:
    """Verifica límites [start_date, end_date), idempotencia y exactitud de las 4 métricas en Pandas."""
    base_day_1 = datetime(2026, 11, 28, 10, 0, tzinfo=timezone.utc)
    base_day_2 = datetime(2026, 11, 29, 14, 0, tzinfo=timezone.utc)
    outside_before = datetime(2026, 11, 20, 23, 59, tzinfo=timezone.utc)
    exact_end_boundary = datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)

    events = [
        # Fuera de rango antes de start_date (debe excluirse en SQL)
        _make_event(
            "api_latency_recorded",
            outside_before.strftime("%Y-%m-%dT%H:%M:%SZ"),
            {
                "http_method": "GET",
                "route_template": "/inventory/products",
                "status_code": 200,
                "duration_ms": 999.0,
                "cache_status": "miss",
            },
        ),
        # Día 1: 2 llamadas API a /inventory/products (100ms y 300ms -> media 200ms, max 300ms)
        _make_event(
            "api_latency_recorded",
            base_day_1.strftime("%Y-%m-%dT%H:%M:%SZ"),
            {
                "http_method": "GET",
                "route_template": "/inventory/products",
                "status_code": 200,
                "duration_ms": 100.0,
                "cache_status": "hit",
            },
        ),
        _make_event(
            "api_latency_recorded",
            (base_day_1 + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            {
                "http_method": "GET",
                "route_template": "/inventory/products",
                "status_code": 200,
                "duration_ms": 300.0,
                "cache_status": "miss",
            },
        ),
        # Día 1: 1 fallo de login + 3 logins exitosos -> failure_rate = 1/4 = 0.25
        _make_event(
            "auth_login_failed",
            (base_day_1 + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            {"failure_reason": "invalid_credentials"},
            user_id=None,
        ),
        _make_event(
            "auth_login_succeeded",
            (base_day_1 + timedelta(minutes=11)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            {"actor_role": "admin", "auth_method": "password_form"},
        ),
        _make_event(
            "auth_login_succeeded",
            (base_day_1 + timedelta(minutes=12)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            {"actor_role": "manager", "auth_method": "password_form"},
        ),
        _make_event(
            "auth_login_succeeded",
            (base_day_1 + timedelta(minutes=13)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            {"actor_role": "user", "auth_method": "password_form"},
        ),
        # Día 2: 1 error no capturado en frontend
        _make_event(
            "frontend_error_uncaught",
            base_day_2.strftime("%Y-%m-%dT%H:%M:%SZ"),
            {
                "route_path": "/suppliers",
                "component_name": "window.onerror",
                "error_name": "TypeError",
                "sanitized_message": "Cannot read properties of null",
                "is_network_failure": False,
                "occurrences_suppressed": 0,
            },
        ),
        # Justo en end_date exclusivo (debe quedar fuera por timestamp < end_date)
        _make_event(
            "frontend_error_uncaught",
            exact_end_boundary.strftime("%Y-%m-%dT%H:%M:%SZ"),
            {
                "route_path": "/login",
                "component_name": "window.onerror",
                "error_name": "Error",
                "sanitized_message": "Boundary event",
                "is_network_failure": False,
                "occurrences_suppressed": 0,
            },
        ),
    ]

    ingest_status, ingest_body, _ = _asgi_call("POST", "/telemetry/events", json_body={"events": events})
    assert ingest_status == 200
    assert ingest_body == {"received": 9, "stored": 9, "rejected": 0}

    window_start = datetime(2026, 11, 28, 0, 0, tzinfo=timezone.utc)
    window_end = exact_end_boundary

    # 1. Idempotencia pura
    per_day_first = get_events_per_day(window_start, window_end, engine=report_test_engine)
    per_day_second = get_events_per_day(window_start, window_end, engine=report_test_engine)
    assert per_day_first == per_day_second
    assert sum(item["count"] for item in per_day_first) == 7

    # 2. Tasa de error por tipo
    err_rates = {
        row["event_type"]: row
        for row in get_error_rate_by_type(window_start, window_end, engine=report_test_engine)
    }
    assert err_rates["frontend_error_uncaught"]["error_rate"] == 1.0
    assert err_rates["frontend_error_uncaught"]["total_events"] == 1
    assert err_rates["api_latency_recorded"]["error_rate"] == 0.0

    # 3. Latencia media y máxima por día y ruta
    latency = get_api_latency_by_day(window_start, window_end, engine=report_test_engine)
    assert latency == [
        {
            "date": "2026-11-28",
            "route": "/inventory/products",
            "samples": 2,
            "avg_duration_ms": 200.0,
            "max_duration_ms": 300.0,
        }
    ]

    # 4. Tasa diaria de fallos de login
    auth_rates = get_auth_failure_rate(window_start, window_end, engine=report_test_engine)
    assert auth_rates == [
        {
            "date": "2026-11-28",
            "total_attempts": 4,
            "failed_attempts": 1,
            "failure_rate": 0.25,
        }
    ]

    # 5. Eficiencia de caché por ruta y día (1 hit y 1 miss -> hit_rate = 0.5)
    cache_eff = get_cache_efficiency_by_route(window_start, window_end, engine=report_test_engine)
    assert cache_eff == [
        {
            "date": "2026-11-28",
            "route": "/inventory/products",
            "total_requests": 2,
            "cache_hits": 1,
            "hit_rate": 0.5,
        }
    ]


def test_get_telemetry_report_endpoint_default_7d_and_60s_ttl_cache(
    report_test_engine: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Comprueba estructura JSON, ventana por defecto de 7 días y caché en memoria con TTL de 60s."""
    fake_clock_sec = [1000.0]
    controlled_cache = TTLCache(clock=lambda: fake_clock_sec[0])
    monkeypatch.setattr(telemetry_router_module, "app_cache", controlled_cache)

    now_iso = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")
    _asgi_call(
        "POST",
        "/telemetry/events",
        json_body={
            "events": [
                _make_event(
                    "api_latency_recorded",
                    now_iso,
                    {
                        "http_method": "GET",
                        "route_template": "/api/incidents/summary",
                        "status_code": 200,
                        "duration_ms": 42.5,
                        "cache_status": "hit",
                    },
                )
            ]
        },
    )

    pipeline_calls = [0]
    original_builder = telemetry_router_module.build_operational_report_metrics

    def _counted_builder(*args: Any, **kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        pipeline_calls[0] += 1
        return original_builder(*args, **kwargs)

    monkeypatch.setattr(telemetry_router_module, "build_operational_report_metrics", _counted_builder)

    # 1ª llamada (sin parámetros -> últimos 7 días): MISS y ejecuta el pipeline
    status_1, body_1, headers_1 = _asgi_call("GET", "/telemetry/report")
    assert status_1 == 200
    assert headers_1.get("x-cache") == "MISS"
    assert pipeline_calls[0] == 1
    assert set(body_1.keys()) == {"period", "metrics"}
    assert set(body_1["period"].keys()) == {"from", "to"}
    assert set(body_1["metrics"].keys()) == {
        "events_per_day",
        "error_rate_by_type",
        "api_latency_by_day",
        "auth_failure_rate",
        "cache_efficiency_by_route",
    }

    # 2ª llamada a los 30s (< 60s TTL): HIT en caché, NO recalcula el pipeline
    fake_clock_sec[0] += 30.0
    status_2, body_2, headers_2 = _asgi_call("GET", "/telemetry/report")
    assert status_2 == 200
    assert headers_2.get("x-cache") == "HIT"
    assert pipeline_calls[0] == 1
    assert body_2 == body_1

    # 3ª llamada tras superar los 60s de TTL (t = +61s): expira y recalcula (MISS)
    fake_clock_sec[0] += 31.0
    status_3, _, headers_3 = _asgi_call("GET", "/telemetry/report")
    assert status_3 == 200
    assert headers_3.get("x-cache") == "MISS"
    assert pipeline_calls[0] == 2

    # Validación de errores de parámetros de fecha
    bad_status, _, _ = _asgi_call(
        "GET",
        "/telemetry/report?start_date=2026-11-30T00:00:00Z&end_date=2026-11-25T00:00:00Z",
    )
    assert bad_status == 400
