"""Script de verificación end-to-end para Almacenamiento y Reporte Técnico de Telemetría (Fases 3 y 4).

Uso una vez activo el proyecto en Supabase (`DATABASE_URL` en `.env`):
    python services/seed_telemetry_events.py

Acciones:
1. Asegura la creación idempotente de `public.telemetry_events` (8 columnas + 3 índices con GIN en `tags`).
2. Inserta en un único bulk insert 22 eventos reales multi-día (las 5 métricas obligatorias de negocio
   de `trackflow-BRIEFING.md` + eventos técnicos de latencia, Web Vitals, errores y autenticación) junto
   con 2 eventos inválidos para demostrar la validación parcial (`received: 24, stored: 22, rejected: 2`).
3. Ejecuta el pipeline Pandas (`GET /telemetry/report`) sobre los últimos 7 días e imprime una muestra
   completa del JSON operacional resultante.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sys
from pathlib import Path
from typing import Any
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fastapi import Response  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlmodel import Session  # noqa: E402

from services.api.database import create_telemetry_tables, get_telemetry_engine  # noqa: E402
from services.api.routers.telemetry import (  # noqa: E402
    TelemetryBatchRequest,
    get_telemetry_report,
    ingest_telemetry_events,
)


def _envelope(
    event_type: str,
    dt: datetime,
    properties: dict[str, Any],
    *,
    session_id: str,
    user_id: str | None = "usr_coord_ana_01",
) -> dict[str, Any]:
    return {
        "eventId": str(uuid.uuid4()),
        "timestamp": dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "sessionId": session_id,
        "userId": user_id,
        "event_type": event_type,
        "schemaVersion": "1.0.0",
        "requestId": str(uuid.uuid4()),
        "properties": properties,
    }


def main() -> None:
    engine = get_telemetry_engine()
    create_telemetry_tables(engine)

    now = datetime.now(timezone.utc).replace(minute=15, second=0, microsecond=0)
    d3 = now - timedelta(days=3)
    d2 = now - timedelta(days=2)
    d1 = now - timedelta(days=1)
    d0 = now - timedelta(hours=2)
    sess_la = str(uuid.uuid4())
    sess_zgz = str(uuid.uuid4())

    mixed_events: list[Any] = [
        # --- Negocio obligatorio (5 tipos de trackflow-BRIEFING.md) ---
        _envelope(
            "inbound_order_created",
            d3,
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
            session_id=sess_la,
        ),
        _envelope(
            "inbound_order_created",
            d2,
            {
                "warehouse": "zaragoza",
                "country": "ES",
                "client_id": "lumiere_beauty",
                "product_id": "TF-CSM-099",
                "product_category": "cosmetics",
                "quantity": 80,
                "order_id": "INB-102",
                "reference": "PO-2026-0419",
                "resulting_stock": 120,
            },
            session_id=sess_zgz,
        ),
        _envelope(
            "outbound_order_created",
            d2 + timedelta(minutes=20),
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
            session_id=sess_zgz,
        ),
        _envelope(
            "outbound_order_created",
            d1,
            {
                "warehouse": "los_angeles",
                "country": "US",
                "client_id": "boreal_athletics",
                "product_id": "TF-FSH-001",
                "product_category": "fashion",
                "quantity": 30,
                "order_id": "OUT-205",
                "exit_reason": "dispatch",
                "resulting_stock": 255,
            },
            session_id=sess_la,
        ),
        _envelope(
            "stock_threshold_triggered",
            d2 + timedelta(minutes=21),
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
            session_id=sess_zgz,
        ),
        _envelope(
            "direct_stock_edit_rejected",
            d1 + timedelta(minutes=12),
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
            session_id=sess_la,
        ),
        _envelope(
            "inventory_discrepancy_detected",
            d0,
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
            session_id=sess_zgz,
        ),
        # --- Piso técnico transversal: Latencia API, Web Vitals, Errores, Navegación y Auth ---
        _envelope(
            "api_latency_recorded",
            d3 + timedelta(minutes=5),
            {
                "http_method": "GET",
                "route_template": "/inventory/products",
                "status_code": 200,
                "duration_ms": 84.2,
                "cache_status": "miss",
                "warehouse_filter": "all",
            },
            session_id=sess_la,
        ),
        _envelope(
            "api_latency_recorded",
            d3 + timedelta(minutes=6),
            {
                "http_method": "GET",
                "route_template": "/inventory/products",
                "status_code": 200,
                "duration_ms": 11.4,
                "cache_status": "hit",
                "warehouse_filter": "all",
            },
            session_id=sess_la,
        ),
        _envelope(
            "api_latency_recorded",
            d2 + timedelta(minutes=10),
            {
                "http_method": "POST",
                "route_template": "/inventory/orders/outbound",
                "status_code": 201,
                "duration_ms": 218.6,
                "cache_status": "bypass",
                "warehouse_filter": None,
            },
            session_id=sess_zgz,
        ),
        _envelope(
            "api_latency_recorded",
            d1 + timedelta(minutes=15),
            {
                "http_method": "GET",
                "route_template": "/api/incidents/summary",
                "status_code": 200,
                "duration_ms": 19.8,
                "cache_status": "hit",
                "warehouse_filter": None,
            },
            session_id=sess_la,
        ),
        _envelope(
            "api_latency_recorded",
            d0 + timedelta(minutes=5),
            {
                "http_method": "GET",
                "route_template": "/inventory/orders",
                "status_code": 200,
                "duration_ms": 142.3,
                "cache_status": "miss",
                "warehouse_filter": "zaragoza",
            },
            session_id=sess_zgz,
        ),
        _envelope(
            "page_load_measured",
            d2 + timedelta(minutes=1),
            {
                "route_path": "/inventory/products",
                "lcp_ms": 580.5,
                "ttfb_ms": 44,
                "hydration_ms": 295,
                "viewport_category": "desktop",
                "connection_effective_type": "4g",
            },
            session_id=sess_zgz,
        ),
        _envelope(
            "page_load_measured",
            d0 + timedelta(minutes=2),
            {
                "route_path": "/inventory/orders/outbound",
                "lcp_ms": 710.2,
                "ttfb_ms": 58,
                "hydration_ms": 340,
                "viewport_category": "tablet",
                "connection_effective_type": "4g",
            },
            session_id=sess_zgz,
        ),
        _envelope(
            "auth_login_succeeded",
            d3 + timedelta(minutes=1),
            {"actor_role": "admin", "auth_method": "password_form"},
            session_id=sess_la,
        ),
        _envelope(
            "auth_login_succeeded",
            d2 + timedelta(minutes=2),
            {"actor_role": "manager", "auth_method": "password_form"},
            session_id=sess_zgz,
        ),
        _envelope(
            "auth_login_failed",
            d2 + timedelta(minutes=3),
            {"failure_reason": "invalid_credentials"},
            session_id=str(uuid.uuid4()),
            user_id=None,
        ),
        _envelope(
            "auth_login_succeeded",
            d0 + timedelta(minutes=1),
            {"actor_role": "manager", "auth_method": "password_form"},
            session_id=sess_zgz,
        ),
        _envelope(
            "auth_login_failed",
            d0 + timedelta(minutes=3),
            {"failure_reason": "network_error"},
            session_id=str(uuid.uuid4()),
            user_id=None,
        ),
        _envelope(
            "frontend_error_uncaught",
            d1 + timedelta(minutes=30),
            {
                "route_path": "/inventory/orders/outbound",
                "component_name": "window.unhandledrejection",
                "error_name": "TypeError",
                "sanitized_message": "Failed to fetch stock snapshot during Wi-Fi handoff",
                "is_network_failure": True,
                "occurrences_suppressed": 0,
            },
            session_id=sess_la,
        ),
        _envelope(
            "session_expired",
            d1 + timedelta(minutes=45),
            {
                "interrupted_route": "/suppliers",
                "failed_api_path": "/api/suppliers",
                "session_age_sec": 1805,
            },
            session_id=sess_la,
        ),
        _envelope(
            "backoffice_section_viewed",
            d0 + timedelta(minutes=4),
            {
                "section_id": "inventario_skus",
                "route_path": "/inventory/products",
                "previous_section_id": "resumen",
                "dwell_time_previous_ms": 8400,
                "actor_role": "manager",
            },
            session_id=sess_zgz,
        ),
        # --- 2 Eventos inválidos para demostrar rechazo parcial sin abortar el lote ---
        {
            "eventId": str(uuid.uuid4()),
            "timestamp": d0.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "event_type": "inbound_order_created",
            "schemaVersion": "1.0.0",
            "properties": {"warehouse": "los_angeles"},
        },
        {
            "eventId": str(uuid.uuid4()),
            "timestamp": d0.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "sessionId": sess_zgz,
            "userId": "usr_coord_ana_01",
            "event_type": "BadCamelCaseEvent",
            "schemaVersion": "1.0.0",
            "requestId": str(uuid.uuid4()),
            "properties": {},
        },
    ]

    with Session(engine) as session:
        ingest_res = ingest_telemetry_events(
            TelemetryBatchRequest(events=mixed_events),
            session=session,
        )
        print("=== 1. Respuesta JSON del lote mixto (POST /telemetry/events) ===")
        print(json.dumps(ingest_res.model_dump(), indent=2))

        report_res = get_telemetry_report(
            response=Response(),
            start_date=None,
            end_date=None,
            session=session,
        )
        print("\n=== 2. Reporte Técnico Operacional (GET /telemetry/report) ===")
        print(json.dumps(report_res.model_dump(by_alias=True), indent=2))

        total_rows = session.connection().execute(
            text("SELECT COUNT(*) FROM telemetry_events")
        ).scalar_one()
        print(f"\n=== 3. Total acumulado en telemetry_events: {total_rows} filas ===")


if __name__ == "__main__":
    main()
