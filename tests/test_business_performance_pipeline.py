"""Suite de pruebas para el Hito Parte 2: Pipeline de Desempeño de Negocio Resiliente (`data/pipelines/pipeline.py` y `services/reporting/`)."""

from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch
from urllib.parse import urlsplit
import uuid

import anyio.to_thread
import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine
import starlette.concurrency

import data.pipelines.pipeline as pipeline_module
from data.pipelines.pipeline import (
    acquire_run_lock_and_init_audit_task,
    ensure_reporting_schema,
    export_pipeline_eval_snapshot_task,
    extract_mandatory_telemetry_events_task,
    get_latest_pipeline_run,
    get_weekly_warehouse_client_performance,
    run_weekly_warehouse_client_performance_flow,
    transform_weekly_warehouse_client_kpis_task,
    upsert_weekly_performance_and_finalize_run_task,
    use_reporting_engine,
    weekly_transform_cache_key_fn,
)
from data.process.warehouse_client_kpis import (
    deduplicate_and_normalize_warehouse_client_events,
    transform_events_to_weekly_kpis,
)
from services.api.main import app
from services.celery_app import run_weekly_performance_pipeline_task
from tests.conftest import run_async

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def isolated_reporting_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    """Aísla las tablas `telemetry_events`, `reporting.*` y carpetas de artefactos en directorios temporales."""

    async def _sync_inline(func: Any, *args: Any, **_kwargs: Any) -> Any:
        return func(*args)

    async def _starlette_inline(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", _sync_inline)
    monkeypatch.setattr(starlette.concurrency, "run_in_threadpool", _starlette_inline)

    raw_dir = tmp_path / "raw"
    staging_dir = tmp_path / "staging"
    eval_dir = tmp_path / "eval"
    audit_jsonl = eval_dir / "pipeline_runs_audit.jsonl"

    monkeypatch.setattr(pipeline_module, "RAW_DIR", raw_dir)
    monkeypatch.setattr(pipeline_module, "STAGING_DIR", staging_dir)
    monkeypatch.setattr(pipeline_module, "EVAL_DIR", eval_dir)
    monkeypatch.setattr(pipeline_module, "STRUCTURED_RUN_LOG_PATH", audit_jsonl)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with use_reporting_engine(engine):
        yield {
            "engine": engine,
            "raw_dir": raw_dir,
            "staging_dir": staging_dir,
            "eval_dir": eval_dir,
            "audit_jsonl": audit_jsonl,
        }


def _insert_telemetry_row(
    engine: Any,
    *,
    timestamp_iso: str,
    event_type: str,
    tags: dict[str, Any],
    value: float | None = None,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO telemetry_events (id, timestamp, service, event_type, level, value, message, tags)
                VALUES (:id, :timestamp, 'backoffice', :event_type, 'info', :value, :event_type, :tags)
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "timestamp": timestamp_iso,
                "event_type": event_type,
                "value": value,
                "tags": json.dumps(tags),
            },
        )


def _asgi_json(
    method: str,
    url: str,
    *,
    json_body: Any = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, Any]:
    parsed = urlsplit(url)
    body_bytes = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    req_headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
    if headers:
        for k, v in headers.items():
            req_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))
    if json_body is not None:
        req_headers.append((b"content-type", b"application/json"))
    req_headers.append((b"content-length", str(len(body_bytes)).encode("ascii")))

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode("ascii"),
        "query_string": parsed.query.encode("ascii"),
        "headers": req_headers,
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


def test_pipeline_structure_retries_cache_and_architectural_boundaries() -> None:
    """Verifica tasks, retries > 0, cache_key_fn + cache_expiration y cero imports de services/ en data/pipelines/."""
    assert acquire_run_lock_and_init_audit_task.retries == 2
    assert extract_mandatory_telemetry_events_task.retries == 3
    assert extract_mandatory_telemetry_events_task.retry_delay_seconds == [5, 15, 45]
    assert upsert_weekly_performance_and_finalize_run_task.retries == 2
    assert transform_weekly_warehouse_client_kpis_task.cache_expiration == timedelta(
        hours=1
    )
    assert callable(weekly_transform_cache_key_fn)
    assert export_pipeline_eval_snapshot_task.name == "export_pipeline_eval_snapshot_task"

    # Verificar por AST que data/pipelines/pipeline.py jamás importa desde services/
    pipeline_src = (REPO_ROOT / "data" / "pipelines" / "pipeline.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(pipeline_src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("services"), (
                    f"Import prohibido hacia services/ en data/pipelines/pipeline.py: {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("services"), (
                f"Import prohibido hacia services/ en data/pipelines/pipeline.py: {node.module}"
            )


def test_pure_kpi_transformation_deduplication_and_zero_outbound_division() -> None:
    """Verifica las fórmulas exactas de los 4 KPIs de trackflow-BRIEFING.md, deduplicación por eventId y división segura."""
    dup_event_id = str(uuid.uuid4())
    raw_events = [
        # Duplicado de inbound_order_created (mismo eventId) -> debe sumarse una sola vez (120, no 240)
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-11-30T10:00:00Z",
            "event_type": "inbound_order_created",
            "value": 120,
            "tags": {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "quantity": 120,
                "eventId": dup_event_id,
            },
        },
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-11-30T10:00:02Z",
            "event_type": "inbound_order_created",
            "value": 120,
            "tags": {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "quantity": 120,
                "eventId": dup_event_id,
            },
        },
        # 2 outbound + 1 discrepancy + 1 stockout para boreal_athletics en los_angeles -> rate = 0.5
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-01T12:00:00Z",
            "event_type": "outbound_order_created",
            "value": 30,
            "tags": {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "eventId": str(uuid.uuid4()),
            },
        },
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-01T14:00:00Z",
            "event_type": "outbound_order_created",
            "value": 15,
            "tags": {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "eventId": str(uuid.uuid4()),
            },
        },
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-02T09:00:00Z",
            "event_type": "stock_threshold_triggered",
            "value": None,
            "tags": {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "eventId": str(uuid.uuid4()),
            },
        },
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-02T11:00:00Z",
            "event_type": "inventory_discrepancy_detected",
            "value": None,
            "tags": {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "eventId": str(uuid.uuid4()),
            },
        },
        # Cliente distinto en zaragoza sin pedidos outbound -> discrepancy_rate debe ser 0.0
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-03T08:00:00Z",
            "event_type": "inbound_order_created",
            "value": 80,
            "tags": {
                "warehouse": "zaragoza",
                "client_id": "lumiere_beauty",
                "quantity": 80,
                "eventId": str(uuid.uuid4()),
            },
        },
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-03T09:00:00Z",
            "event_type": "inventory_discrepancy_detected",
            "value": None,
            "tags": {
                "warehouse": "zaragoza",
                "client_id": "lumiere_beauty",
                "eventId": str(uuid.uuid4()),
            },
        },
        # Evento corrupto (warehouse inválido) -> descartado en records_rejected_quality
        {
            "id": str(uuid.uuid4()),
            "timestamp": "2026-12-03T10:00:00Z",
            "event_type": "outbound_order_created",
            "value": 10,
            "tags": {
                "warehouse": "madrid_invalido",
                "client_id": "kova_electronics",
                "eventId": str(uuid.uuid4()),
            },
        },
    ]

    result = transform_events_to_weekly_kpis(
        raw_events, target_week_start=date(2026, 11, 30)
    )
    assert result.records_input == 9
    assert result.records_deduplicated == 1
    assert result.records_rejected_quality == 1
    assert len(result.kpi_rows) == 2

    la_row = next(r for r in result.kpi_rows if r["warehouse"] == "los_angeles")
    assert la_row == {
        "warehouse": "los_angeles",
        "client_id": "boreal_athletics",
        "week_start": "2026-11-30",
        "inbound_units_count": 120,
        "outbound_orders_count": 2,
        "stockout_events_count": 1,
        "discrepancy_events_count": 1,
        "discrepancy_rate": 0.5,
    }

    zgz_row = next(r for r in result.kpi_rows if r["warehouse"] == "zaragoza")
    assert zgz_row == {
        "warehouse": "zaragoza",
        "client_id": "lumiere_beauty",
        "week_start": "2026-11-30",
        "inbound_units_count": 80,
        "outbound_orders_count": 0,
        "stockout_events_count": 0,
        "discrepancy_events_count": 1,
        "discrepancy_rate": 0.0,
    }


def test_end_to_end_prefect_flow_idempotency_cache_optional_failure_and_reporting_endpoints(
    isolated_reporting_env: dict[str, Any],
    seeded_user: dict[str, Any],
    seeded_admin: dict[str, Any],
) -> None:
    """Verifica ejecución Prefect end-to-end, idempotencia, caché 1h, return_state=True y los 3 endpoints /reporting."""
    engine = isolated_reporting_env["engine"]
    ensure_reporting_schema(engine)

    # Sembrar eventos de la semana ISO 2026-11-30
    _insert_telemetry_row(
        engine,
        timestamp_iso="2026-11-30T15:00:00Z",
        event_type="inbound_order_created",
        value=200,
        tags={
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "quantity": 200,
            "eventId": "ev-in-001",
        },
    )
    _insert_telemetry_row(
        engine,
        timestamp_iso="2026-12-01T16:00:00Z",
        event_type="outbound_order_created",
        value=50,
        tags={
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "quantity": 50,
            "eventId": "ev-out-001",
        },
    )
    _insert_telemetry_row(
        engine,
        timestamp_iso="2026-12-02T17:00:00Z",
        event_type="inventory_discrepancy_detected",
        value=None,
        tags={
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "eventId": "ev-disc-001",
        },
    )

    # 1. Antes de la primera corrida, GET /reporting/pipeline-runs/latest devuelve 404 (y 401 sin token)
    unauth_status, _ = _asgi_json("GET", "/reporting/pipeline-runs/latest")
    assert unauth_status == 401

    user_headers = {"Authorization": f"Bearer {seeded_user['token']}"}
    admin_headers = {"Authorization": f"Bearer {seeded_admin['token']}"}

    empty_latest_status, _ = _asgi_json(
        "GET", "/reporting/pipeline-runs/latest", headers=user_headers
    )
    assert empty_latest_status == 404

    # 2. Un usuario estándar (role='user') no puede disparar POST /reporting/pipeline-runs (403)
    forbidden_status, _ = _asgi_json(
        "POST",
        "/reporting/pipeline-runs",
        json_body={"week_start": "2026-11-30"},
        headers=user_headers,
    )
    assert forbidden_status == 403

    # 3. Admin dispara corrida manual vía POST /reporting/pipeline-runs -> 202 Accepted + task_id
    mock_delay_result = MagicMock(id="celery-task-run-1")
    with patch.object(
        run_weekly_performance_pipeline_task,
        "delay",
        return_value=mock_delay_result,
    ) as delay_spy:
        post_status, accepted_body = _asgi_json(
            "POST",
            "/reporting/pipeline-runs",
            json_body={"week_start": "2026-11-30"},
            headers=admin_headers,
        )
    assert post_status == 202
    assert accepted_body["task_id"] == "celery-task-run-1"
    assert accepted_body["status"] == "pending"
    delay_spy.assert_called_once_with(
        week_start_iso="2026-11-30",
        triggered_by=accepted_body["triggered_by"],
    )

    run_1 = run_weekly_performance_pipeline_task.apply(
        kwargs={
            "week_start_iso": "2026-11-30",
            "triggered_by": accepted_body["triggered_by"],
        },
        throw=True,
    ).get()
    assert run_1["status"] == "COMPLETED"
    assert run_1["records_extracted"] == 3
    assert run_1["rows_upserted"] == 1
    assert run_1["started_at"] is not None
    assert run_1["finished_at"] is not None

    snapshot_after_run_1 = get_weekly_warehouse_client_performance(
        week_start="2026-11-30", engine=engine
    )

    # 4. Segunda corrida sobre el MISMO rango de datos:
    #    - Debe reutilizar la caché de transformación (1 hora) sin invocar de nuevo deduplicate_and_normalize_warehouse_client_events
    #    - La carga UPSERT debe ser idempotente (misma tabla destino, cero duplicados)
    #    - Además simulamos fallo en el subflow opcional (return_state=True) para comprobar que el flow continúa
    with patch.object(
        pipeline_module,
        "deduplicate_and_normalize_warehouse_client_events",
        wraps=deduplicate_and_normalize_warehouse_client_events,
    ) as spy_transform:
        run_2 = run_weekly_warehouse_client_performance_flow(
            week_start="2026-11-30",
            triggered_by="resilience_test",
            simulate_optional_eval_failure=True,
        )
        assert spy_transform.call_count == 0, (
            "La task de transformación debía reutilizar el resultado en caché (< 1 hora)"
        )

    assert run_2["status"] == "COMPLETED"
    assert run_2["error_detail"] is not None
    assert run_2["error_detail"]["non_critical_warning"] is True
    assert (
        run_2["error_detail"]["optional_task"] == "export_pipeline_eval_snapshot_task"
    )

    snapshot_after_run_2 = get_weekly_warehouse_client_performance(
        week_start="2026-11-30", engine=engine
    )
    assert snapshot_after_run_2 == snapshot_after_run_1
    assert len(snapshot_after_run_2["entries"]) == 1

    # 5. Validar GET /reporting/weekly-warehouse-client-performance contra el contrato exacto del BRIEFING
    kpi_status, kpi_body = _asgi_json(
        "GET",
        "/reporting/weekly-warehouse-client-performance?week_start=2026-11-30",
        headers=user_headers,
    )
    assert kpi_status == 200
    assert kpi_body == {
        "week_start": "2026-11-30",
        "entries": [
            {
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "inbound_units_count": 200,
                "outbound_orders_count": 1,
                "stockout_events_count": 0,
                "discrepancy_events_count": 1,
                "discrepancy_rate": 1.0,
            }
        ],
    }

    # 6. Validar GET /reporting/pipeline-runs/latest y el archivo de log estructurado JSONL (>= 5 campos metadata)
    latest_status, latest_body = _asgi_json(
        "GET", "/reporting/pipeline-runs/latest", headers=user_headers
    )
    assert latest_status == 200
    assert latest_body["run_id"] == run_2["run_id"]
    assert latest_body["status"] == "COMPLETED"

    audit_lines = (
        isolated_reporting_env["audit_jsonl"]
        .read_text(encoding="utf-8")
        .strip()
        .splitlines()
    )
    assert len(audit_lines) == 2
    last_log = json.loads(audit_lines[-1])
    for required_meta in (
        "started_at",
        "finished_at",
        "records_processed",
        "status",
        "errors",
    ):
        assert required_meta in last_log
