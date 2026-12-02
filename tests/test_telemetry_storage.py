"""Suite de pruebas para Fase 3: Almacenamiento Inmutable de Telemetría (`telemetry_events`).

Verifica:
1. Estructura exacta de 8 columnas, 3 índices (incluido GIN en `tags` sobre PostgreSQL) e
   inexistencia de operaciones UPDATE o DELETE sobre `telemetry_events`.
2. Reutilización intacta del modelo Pydantic `TelemetryEvent` sin modificaciones.
3. Validación parcial ítem por ítem (`TelemetryEvent.model_validate`) en lotes mixtos sin devolver 422.
4. Ejecución de un único INSERT por lote (bulk insert real, no un INSERT por evento).
5. Preservación de allowlists y dimensiones de `trackflow-BRIEFING.md` en `tags` filtrando PII/claves prohibidas.
"""

from __future__ import annotations

from decimal import Decimal
import json
from pathlib import Path
import re
from typing import Any
from urllib.parse import urlsplit
import uuid

import anyio.to_thread
import pytest
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.pool import StaticPool
from sqlalchemy.schema import CreateIndex, CreateTable
from sqlmodel import SQLModel, Session, create_engine
import starlette.concurrency

from services.api.database import get_db, get_telemetry_db
from services.api.main import app
from services.api.models import TelemetryEventRecord
from services.api.schemas import TelemetryEvent
from tests.conftest import run_async

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def telemetry_sqlite_engine(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Proporciona un motor SQLite en memoria conectado a `Depends(get_db)` sin hilos ni red."""

    async def _sync_inline(func: Any, *args: Any, **_kwargs: Any) -> Any:
        return func(*args)

    async def _starlette_inline(func: Any, *args: Any, **kwargs: Any) -> Any:
        return func(*args, **kwargs)

    monkeypatch.setattr(anyio.to_thread, "run_sync", _sync_inline)
    monkeypatch.setattr(starlette.concurrency, "run_in_threadpool", _starlette_inline)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(engine)

    def _override_get_db() -> Any:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    app.dependency_overrides[get_telemetry_db] = _override_get_db
    try:
        yield engine
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_telemetry_db, None)


def _post_telemetry_batch(payload: Any) -> tuple[int, Any]:
    parsed = urlsplit("/telemetry/events")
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
        "query_string": b"",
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


def _valid_event(
    event_type: str,
    properties: dict[str, Any],
    *,
    timestamp: str = "2026-11-30T20:30:00.000Z",
    user_id: str | None = "usr_ops_01",
) -> dict[str, Any]:
    return {
        "eventId": str(uuid.uuid4()),
        "timestamp": timestamp,
        "sessionId": "sess-9999-abcd",
        "userId": user_id,
        "event_type": event_type,
        "schemaVersion": "1.0.0",
        "requestId": str(uuid.uuid4()),
        "properties": properties,
    }


def test_telemetry_events_table_has_exact_8_columns_3_indexes_and_no_update_delete() -> None:
    """Verifica las 8 columnas, los 3 índices (con GIN en PostgreSQL) y ausencia de UPDATE/DELETE."""
    table = TelemetryEventRecord.__table__
    column_names = list(table.columns.keys())
    assert column_names == [
        "id",
        "timestamp",
        "service",
        "event_type",
        "level",
        "value",
        "message",
        "tags",
    ]
    assert len(column_names) == 8

    # Compila DDL para dialecto PostgreSQL y verifica TIMESTAMPTZ, JSONB y USING gin (tags)
    pg_dialect = postgresql.dialect()
    compiled_table_sql = str(CreateTable(table).compile(dialect=pg_dialect))
    assert "TIMESTAMP WITH TIME ZONE NOT NULL" in compiled_table_sql
    assert "JSONB" in compiled_table_sql

    index_map = {idx.name: str(CreateIndex(idx).compile(dialect=pg_dialect)) for idx in table.indexes}
    assert set(index_map.keys()) == {
        "idx_telemetry_events_timestamp",
        "idx_telemetry_events_event_type",
        "idx_telemetry_events_tags",
    }
    assert "using gin (tags)" in index_map["idx_telemetry_events_tags"].lower()

    # Verifica también la migración SQL explícita para Supabase
    sql_migration = (
        REPO_ROOT / "services" / "migrations" / "001_create_telemetry_events.sql"
    ).read_text(encoding="utf-8")
    assert "gen_random_uuid()" in sql_migration
    assert "USING GIN (tags)" in sql_migration

    # Invariante append-only: ningún archivo en services/ ejecuta UPDATE o DELETE sobre telemetry_events
    forbidden_mutation = re.compile(
        r"\b(UPDATE|DELETE\s+FROM)\s+(public\.)?telemetry_events\b",
        re.IGNORECASE,
    )
    for py_or_sql in (REPO_ROOT / "services").rglob("*"):
        if py_or_sql.is_file() and py_or_sql.suffix in {".py", ".sql"}:
            content = py_or_sql.read_text(encoding="utf-8")
            assert not forbidden_mutation.search(content), (
                f"Se detectó lógica prohibida UPDATE/DELETE sobre telemetry_events en {py_or_sql}"
            )


def test_telemetry_event_pydantic_contract_is_unchanged() -> None:
    """Confirma que TelemetryEvent conserva exactamente los 8 campos del Event Envelope y extra='forbid'."""
    assert list(TelemetryEvent.model_fields.keys()) == [
        "eventId",
        "timestamp",
        "sessionId",
        "userId",
        "event_type",
        "schemaVersion",
        "requestId",
        "properties",
    ]
    assert TelemetryEvent.model_config.get("extra") == "forbid"


def test_partial_validation_stores_valid_events_and_counts_rejected_without_422(
    telemetry_sqlite_engine: Any,
) -> None:
    """Un lote mixto devuelve 200 OK, persiste los eventos válidos y contabiliza cada inválido en rejected."""
    mixed_batch = {
        "events": [
            # Válido #1 (negocio)
            _valid_event(
                "inbound_order_created",
                {
                    "warehouse": "los_angeles",
                    "country": "US",
                    "client_id": "boreal_athletics",
                    "product_id": "TF-FSH-001",
                    "product_category": "fashion",
                    "quantity": 75,
                    "order_id": "INB-55",
                    "reference": "PO-55",
                    "resulting_stock": 240,
                },
            ),
            # Inválido #1: faltan campos obligatorios del envelope (sessionId, requestId)
            {
                "eventId": str(uuid.uuid4()),
                "timestamp": "2026-11-30T20:31:00Z",
                "event_type": "inbound_order_created",
                "schemaVersion": "1.0.0",
                "properties": {},
            },
            # Inválido #2: event_type no cumple patrón entidad_acción
            _valid_event("InvalidEventName", {"warehouse": "zaragoza"}),
            # Inválido #3: timestamp no es ISO 8601 válido
            _valid_event(
                "auth_login_failed",
                {"failure_reason": "invalid_credentials"},
                timestamp="not-an-iso-timestamp",
                user_id=None,
            ),
            # Inválido #4: elemento ni siquiera es un objeto JSON
            "corrupted_raw_string_item",
            # Válido #2 (técnico)
            _valid_event(
                "frontend_error_uncaught",
                {
                    "route_path": "/inventory/products",
                    "component_name": "window.onerror",
                    "error_name": "ReferenceError",
                    "sanitized_message": "Error en vista de maria@trackflow.com",
                    "is_network_failure": False,
                    "occurrences_suppressed": 2,
                },
            ),
        ]
    }

    status_code, body = _post_telemetry_batch(mixed_batch)
    assert status_code == 200
    assert body == {"received": 6, "stored": 2, "rejected": 4}

    with Session(telemetry_sqlite_engine) as session:
        rows = session.execute(
            select(TelemetryEventRecord).order_by(TelemetryEventRecord.timestamp)
        ).scalars().all()
        assert len(rows) == 2

        inbound_row = next(r for r in rows if r.event_type == "inbound_order_created")
        error_row = next(r for r in rows if r.event_type == "frontend_error_uncaught")

        assert inbound_row.service == "backoffice"
        assert inbound_row.level == "info"
        assert inbound_row.value == Decimal("75")
        assert inbound_row.tags["warehouse"] == "los_angeles"
        assert inbound_row.tags["client_id"] == "boreal_athletics"
        assert inbound_row.tags["product_id"] == "TF-FSH-001"

        assert error_row.level == "error"
        assert "[REDACTED_EMAIL]" in error_row.tags["sanitized_message"]
        assert "maria@trackflow.com" not in json.dumps(error_row.tags)


def test_bulk_insert_executes_single_sql_insert_statement_for_entire_batch(
    telemetry_sqlite_engine: Any,
) -> None:
    """Comprueba mediante hook de cursor SQLAlchemy que un lote de 12 eventos ejecuta exactamente 1 INSERT."""
    executed_inserts: list[str] = []

    def _capture_sql(
        _conn: Any,
        _cursor: Any,
        statement: str,
        _parameters: Any,
        _context: Any,
        _executemany: bool,
    ) -> None:
        if statement.lstrip().upper().startswith("INSERT INTO TELEMETRY_EVENTS"):
            executed_inserts.append(statement)

    event.listen(telemetry_sqlite_engine, "before_cursor_execute", _capture_sql)
    try:
        batch_events = [
            _valid_event(
                "outbound_order_created",
                {
                    "warehouse": "zaragoza" if i % 2 == 0 else "los_angeles",
                    "country": "ES" if i % 2 == 0 else "US",
                    "client_id": "lumiere_beauty",
                    "product_id": f"TF-CSM-{i:03d}",
                    "product_category": "cosmetics",
                    "quantity": i + 1,
                    "order_id": f"OUT-{100 + i}",
                    "exit_reason": "dispatch",
                    "resulting_stock": 50 - i,
                    # Intenta colar campos prohibidos fuera del allowlist
                    "tracking_number": "ESMRW999999",
                    "recipient_address": "Calle Falsa 123",
                },
            )
            for i in range(12)
        ]

        status_code, body = _post_telemetry_batch({"events": batch_events})
    finally:
        event.remove(telemetry_sqlite_engine, "before_cursor_execute", _capture_sql)

    assert status_code == 200
    assert body == {"received": 12, "stored": 12, "rejected": 0}
    assert len(executed_inserts) == 1, (
        f"Se esperaba exactamente 1 sentencia bulk INSERT, pero se ejecutaron {len(executed_inserts)}"
    )

    with Session(telemetry_sqlite_engine) as session:
        stored_rows = session.execute(select(TelemetryEventRecord)).scalars().all()
        assert len(stored_rows) == 12
        for row in stored_rows:
            assert "tracking_number" not in row.tags
            assert "recipient_address" not in row.tags
            assert "warehouse" in row.tags
            assert "product_id" in row.tags
