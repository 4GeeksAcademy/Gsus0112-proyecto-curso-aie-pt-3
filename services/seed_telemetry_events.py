"""Script de verificación end-to-end para Fase 3 (Almacenamiento de Telemetría en Supabase).

Uso una vez activo el proyecto en Supabase (`DATABASE_URL` en `.env`):
    python services/seed_telemetry_events.py

Acciones:
1. Asegura la creación idempotente de `public.telemetry_events` (8 columnas + 3 índices con GIN en `tags`).
2. Envía un lote mixto (8 eventos válidos de negocio y técnicos + 2 inválidos) al endpoint real
   `POST /telemetry/events` para verificar aceptación parcial y bulk insert en una sola operación.
3. Consulta directamente `public.telemetry_events` e imprime el JSON de respuesta del lote mixto
   y un resumen de las filas almacenadas.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import text  # noqa: E402
from sqlmodel import Session  # noqa: E402

from services.api.database import create_telemetry_tables, get_engine  # noqa: E402
from services.api.routers.telemetry import (  # noqa: E402
    TelemetryBatchRequest,
    ingest_telemetry_events,
)


def _envelope(
    event_type: str,
    timestamp: str,
    properties: dict[str, Any],
    *,
    session_id: str,
    user_id: str | None = "usr_coord_ana_01",
) -> dict[str, Any]:
    return {
        "eventId": str(uuid.uuid4()),
        "timestamp": timestamp,
        "sessionId": session_id,
        "userId": user_id,
        "event_type": event_type,
        "schemaVersion": "1.0.0",
        "requestId": str(uuid.uuid4()),
        "properties": properties,
    }


def main() -> None:
    engine = get_engine()
    if engine is None:
        raise RuntimeError(
            "DATABASE_URL no está configurada en .env. Configúrala antes de ejecutar este script."
        )

    create_telemetry_tables(engine)
    sess_id = str(uuid.uuid4())

    mixed_events: list[Any] = [
        # 1. Negocio obligatorio #1: inbound_order_created
        _envelope(
            "inbound_order_created",
            "2026-11-30T20:10:00.000Z",
            {
                "warehouse": "los_angeles",
                "country": "US",
                "client_id": "boreal_athletics",
                "product_id": "TF-FSH-001",
                "product_category": "fashion",
                "quantity": 120,
                "order_id": "INB-101",
                "reference": "PO-2026-0412",
                "resulting_stock": 285,
            },
            session_id=sess_id,
        ),
        # 2. Negocio obligatorio #2: outbound_order_created
        _envelope(
            "outbound_order_created",
            "2026-11-30T20:12:15.000Z",
            {
                "warehouse": "zaragoza",
                "country": "ES",
                "client_id": "kova_electronics",
                "product_id": "TF-ELC-002",
                "product_category": "electronics",
                "quantity": 45,
                "order_id": "OUT-204",
                "exit_reason": "dispatch",
                "resulting_stock": 8,
            },
            session_id=sess_id,
        ),
        # 3. Negocio obligatorio #3: stock_threshold_triggered
        _envelope(
            "stock_threshold_triggered",
            "2026-11-30T20:12:16.000Z",
            {
                "warehouse": "zaragoza",
                "country": "ES",
                "client_id": "kova_electronics",
                "product_id": "TF-ELC-002",
                "product_category": "electronics",
                "quantity": 8,
                "previous_stock": 53,
                "threshold_quantity": 50,
                "severity": "critical",
                "trigger_order_id": "OUT-204",
            },
            session_id=sess_id,
        ),
        # 4. Negocio obligatorio #4: direct_stock_edit_rejected
        _envelope(
            "direct_stock_edit_rejected",
            "2026-11-30T20:14:00.000Z",
            {
                "warehouse": "los_angeles",
                "country": "US",
                "client_id": "boreal_athletics",
                "product_id": "TF-FSH-001",
                "product_category": "fashion",
                "quantity": 500,
                "attempted_endpoint": "/inventory/products/1",
                "http_method": "PATCH",
                "rejected_field": "current_stock",
                "actor_role": "manager",
            },
            session_id=sess_id,
        ),
        # 5. Negocio obligatorio #5: inventory_discrepancy_detected
        _envelope(
            "inventory_discrepancy_detected",
            "2026-11-30T20:16:30.000Z",
            {
                "warehouse": "zaragoza",
                "country": "ES",
                "client_id": "lumiere_beauty",
                "product_id": "TF-CSM-099",
                "product_category": "cosmetics",
                "quantity": 4,
                "system_stock": 40,
                "actual_stock": 36,
                "discrepancy_direction": "shortage",
                "detection_source": "cycle_count",
                "incident_id": None,
            },
            session_id=sess_id,
        ),
        # 6. Técnico (Autenticación): auth_login_failed
        _envelope(
            "auth_login_failed",
            "2026-11-30T20:18:00.000Z",
            {"failure_reason": "invalid_credentials"},
            session_id=str(uuid.uuid4()),
            user_id=None,
        ),
        # 7. Técnico (Errores Frontend): frontend_error_uncaught
        _envelope(
            "frontend_error_uncaught",
            "2026-11-30T20:19:10.000Z",
            {
                "route_path": "/inventory/orders/outbound",
                "component_name": "window.unhandledrejection",
                "error_name": "TypeError",
                "sanitized_message": "Failed to fetch stock snapshot during Wi-Fi handoff",
                "is_network_failure": True,
                "occurrences_suppressed": 0,
            },
            session_id=sess_id,
        ),
        # 8. Técnico (Rendimiento Web Vitals): page_load_measured
        _envelope(
            "page_load_measured",
            "2026-11-30T20:20:00.000Z",
            {
                "route_path": "/inventory/products",
                "lcp_ms": 612.4,
                "ttfb_ms": 48,
                "hydration_ms": 310,
                "viewport_category": "desktop",
                "connection_effective_type": "4g",
            },
            session_id=sess_id,
        ),
        # 9. INVÁLIDO #1: falta sessionId y requestId
        {
            "eventId": str(uuid.uuid4()),
            "timestamp": "2026-11-30T20:21:00.000Z",
            "event_type": "inbound_order_created",
            "schemaVersion": "1.0.0",
            "properties": {"warehouse": "los_angeles"},
        },
        # 10. INVÁLIDO #2: event_type viola formato entidad_acción
        {
            "eventId": str(uuid.uuid4()),
            "timestamp": "2026-11-30T20:21:05.000Z",
            "sessionId": sess_id,
            "userId": "usr_coord_ana_01",
            "event_type": "BadCamelCaseEvent",
            "schemaVersion": "1.0.0",
            "requestId": str(uuid.uuid4()),
            "properties": {},
        },
    ]

    with Session(engine) as session:
        result = ingest_telemetry_events(
            TelemetryBatchRequest(events=mixed_events),
            session=session,
        )
        print("=== Respuesta JSON del lote mixto (POST /telemetry/events) ===")
        print(json.dumps(result.model_dump(), indent=2))

        rows = session.connection().execute(
            text(
                "SELECT id, timestamp, service, event_type, level, value, message, tags "
                "FROM public.telemetry_events ORDER BY timestamp DESC LIMIT 10"
            )
        ).mappings().all()

        print(f"\n=== Filas verificadas en public.telemetry_events ({len(rows)} recientes) ===")
        for r in rows:
            print(
                f"- {r['timestamp']} | {r['service']} | {r['event_type']} "
                f"| level={r['level']} | value={r['value']} | tags_keys={sorted(list((r['tags'] or {}).keys()))}"
            )


if __name__ == "__main__":
    main()
