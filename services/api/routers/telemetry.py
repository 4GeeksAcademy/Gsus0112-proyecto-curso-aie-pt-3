"""Router receptor de eventos y reporte técnico operacional (`/telemetry`) — Fases 3 y 4.

Responsabilidades:
1. `POST /telemetry/events`: validación parcial ítem por ítem mediante `TelemetryEvent.model_validate(...)`
   (sin modificar `TelemetryEvent`), aplicación de allowlists sobre `tags` (JSONB) e inserción masiva
   en una única operación de bulk insert en `telemetry_events` (append-only, sin UPDATE ni DELETE).
2. `GET /telemetry/report`: resolución única de ventana UTC `[start_date, end_date)` (por defecto últimos
   7 días), delegación al pipeline Pandas en `services/telemetry/analysis.py` y caché en memoria con
   TTL de 60 segundos para evitar recalcular en cada petición.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import ValidationError
from sqlalchemy import insert
from sqlmodel import Session

from services.telemetry.analysis import build_operational_report_metrics

from ..cache import TELEMETRY_REPORT_TTL_SECONDS, app_cache
from ..database import get_telemetry_db
from ..schemas import (
    TelemetryBatchRequest,
    TelemetryBatchResponse,
    TelemetryEvent,
    TelemetryReportMetrics,
    TelemetryReportPeriod,
    TelemetryReportResponse,
)
from ..telemetry_models import TelemetryEventRecord

telemetry_logger = logging.getLogger("api.telemetry")

TELEMETRY_ENDPOINT: str = os.getenv(
    "TELEMETRY_ENDPOINT", "http://localhost:8000/telemetry/events"
)

router = APIRouter(prefix="/telemetry", tags=["Telemetry"])

__all__ = [
    "TELEMETRY_ENDPOINT",
    "TelemetryBatchRequest",
    "TelemetryBatchResponse",
    "TelemetryEvent",
    "TelemetryReportResponse",
    "router",
]

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
_TOKEN_QUERY_RE = re.compile(r"([?&]token=)[^&\s]+", re.IGNORECASE)

_PRIMARY_VALUE_KEYS: tuple[str, ...] = (
    "quantity",
    "duration_ms",
    "lcp_ms",
    "time_in_previous_status_sec",
    "new_rate",
    "time_spent_ms",
)

_ERROR_EVENT_TYPES: frozenset[str] = frozenset(
    {"frontend_error_uncaught", "backend_storage_failed"}
)
_WARN_EVENT_TYPES: frozenset[str] = frozenset(
    {
        "auth_login_failed",
        "session_expired",
        "direct_stock_edit_rejected",
        "inventory_discrepancy_detected",
        "inventory_order_validation_failed",
        "outbound_stock_insufficient_rejected",
        "stock_threshold_triggered",
    }
)


def _load_schema_allowlists() -> dict[str, frozenset[str]]:
    """Carga los allowlists cerrados de `properties` definidos en `docs/telemetry/event-schemas.json`."""
    schema_path = (
        Path(__file__).resolve().parents[3]
        / "docs"
        / "telemetry"
        / "event-schemas.json"
    )
    if not schema_path.exists():
        return {}
    raw = json.loads(schema_path.read_text(encoding="utf-8"))
    definitions: dict[str, Any] = raw.get("definitions", {})
    allowlists: dict[str, frozenset[str]] = {}
    for name, definition in definitions.items():
        all_of = definition.get("allOf")
        if not isinstance(all_of, list) or len(all_of) < 2:
            continue
        props_schema = (
            all_of[1]
            .get("properties", {})
            .get("properties", {})
            .get("properties", {})
        )
        if isinstance(props_schema, dict):
            allowlists[name] = frozenset(props_schema.keys())
    return allowlists


EVENT_ALLOWLISTS: dict[str, frozenset[str]] = _load_schema_allowlists()


def _sanitize_value(value: Any) -> Any:
    if isinstance(value, str):
        cleaned = _EMAIL_RE.sub("[REDACTED_EMAIL]", value)
        cleaned = _JWT_RE.sub("[REDACTED_JWT]", cleaned)
        return _TOKEN_QUERY_RE.sub(r"\1[REDACTED_TOKEN]", cleaned)
    if isinstance(value, dict):
        return {str(k): _sanitize_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_value(item) for item in value]
    return value


def _parse_iso_timestamp(raw_ts: str) -> datetime:
    cleaned = raw_ts.strip()
    if not cleaned:
        raise ValueError("Empty timestamp")
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format_utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _derive_level(event_type: str, allowlisted_props: dict[str, Any]) -> str:
    if event_type in _ERROR_EVENT_TYPES:
        return "error"
    if event_type == "stock_threshold_triggered" and allowlisted_props.get(
        "severity"
    ) in {"critical", "stockout"}:
        return "error"
    if event_type in _WARN_EVENT_TYPES:
        return "warn"
    return "info"


def _extract_numeric_value(allowlisted_props: dict[str, Any]) -> Decimal | None:
    for key in _PRIMARY_VALUE_KEYS:
        candidate = allowlisted_props.get(key)
        if isinstance(candidate, (int, float)) and not isinstance(candidate, bool):
            return Decimal(str(candidate))
    return None


def _build_readable_message(
    event_type: str, allowlisted_props: dict[str, Any]
) -> str:
    highlights: list[str] = []
    for dim in (
        "warehouse",
        "product_id",
        "client_id",
        "order_id",
        "severity",
        "section_id",
        "route_template",
        "route_path",
        "failure_reason",
    ):
        val = allowlisted_props.get(dim)
        if val is not None and val != "":
            highlights.append(f"{dim}={val}")
    if highlights:
        return f"{event_type} ({', '.join(highlights[:4])})"
    return event_type


def _map_event_to_row(event: TelemetryEvent, parsed_ts: datetime) -> dict[str, Any]:
    """Transforma un `TelemetryEvent` validado en una fila lista para `telemetry_events`."""
    allowlist = EVENT_ALLOWLISTS.get(event.event_type)
    allowlisted_props: dict[str, Any] = {}
    for key, val in event.properties.items():
        if allowlist is not None and key not in allowlist:
            continue
        allowlisted_props[key] = _sanitize_value(val)

    tags: dict[str, Any] = {
        **allowlisted_props,
        "eventId": event.eventId,
        "sessionId": event.sessionId,
        "schemaVersion": event.schemaVersion,
        "requestId": event.requestId,
    }
    if event.userId is not None:
        tags["userId"] = _sanitize_value(event.userId)

    service_name = (
        "api" if event.event_type == "backend_storage_failed" else "backoffice"
    )

    return {
        "id": uuid.uuid4(),
        "timestamp": parsed_ts,
        "service": service_name,
        "event_type": event.event_type,
        "level": _derive_level(event.event_type, allowlisted_props),
        "value": _extract_numeric_value(allowlisted_props),
        "message": _build_readable_message(event.event_type, allowlisted_props),
        "tags": tags,
    }


@router.post(
    "/events",
    response_model=TelemetryBatchResponse,
    status_code=status.HTTP_200_OK,
)
def ingest_telemetry_events(
    payload: TelemetryBatchRequest,
    session: Session = Depends(get_telemetry_db),
) -> TelemetryBatchResponse:
    """Valida individualmente cada evento con `TelemetryEvent.model_validate` y persiste los válidos en un único bulk insert."""
    received_count = len(payload.events)
    rows_to_insert: list[dict[str, Any]] = []
    rejected_count = 0

    for raw_item in payload.events:
        if not isinstance(raw_item, dict):
            rejected_count += 1
            continue
        try:
            validated_event = TelemetryEvent.model_validate(raw_item)
            parsed_ts = _parse_iso_timestamp(validated_event.timestamp)
        except (ValidationError, ValueError, TypeError):
            rejected_count += 1
            continue

        rows_to_insert.append(_map_event_to_row(validated_event, parsed_ts))

    stored_count = len(rows_to_insert)
    if rows_to_insert:
        session.execute(insert(TelemetryEventRecord), rows_to_insert)
        session.commit()

    valid_types = [row["event_type"] for row in rows_to_insert]
    telemetry_logger.info(
        "Processed telemetry batch [endpoint=%s]: received=%d, stored=%d, rejected=%d | stored_types=%s",
        TELEMETRY_ENDPOINT,
        received_count,
        stored_count,
        rejected_count,
        ", ".join(valid_types) if valid_types else "none",
    )
    return TelemetryBatchResponse(
        received=received_count,
        stored=stored_count,
        rejected=rejected_count,
    )


@router.get(
    "/report",
    response_model=TelemetryReportResponse,
    response_model_by_alias=True,
    status_code=status.HTTP_200_OK,
)
def get_telemetry_report(
    response: Response,
    start_date: str | None = Query(
        default=None,
        description="Inicio inclusivo de la ventana temporal en formato ISO 8601 (UTC).",
    ),
    end_date: str | None = Query(
        default=None,
        description="Fin exclusivo de la ventana temporal en formato ISO 8601 (UTC).",
    ),
    session: Session = Depends(get_telemetry_db),
) -> TelemetryReportResponse:
    """Sirve el reporte técnico operacional desde `services/telemetry/analysis.py` con caché TTL de 60 s."""
    now_utc = datetime.now(timezone.utc)
    try:
        resolved_end = (
            _parse_iso_timestamp(end_date) if end_date is not None else now_utc
        )
        resolved_start = (
            _parse_iso_timestamp(start_date)
            if start_date is not None
            else (resolved_end - timedelta(days=7))
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Los parámetros start_date y end_date deben tener formato ISO 8601 válido.",
        ) from exc

    if resolved_start >= resolved_end:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="start_date debe ser estrictamente anterior a end_date.",
        )

    start_cache_token = (
        _format_utc_iso(resolved_start) if start_date is not None else "default_start_7d"
    )
    end_cache_token = (
        _format_utc_iso(resolved_end) if end_date is not None else "default_end_now"
    )
    cache_key = f"telemetry:report:{start_cache_token}:{end_cache_token}"

    hit, cached_report = app_cache.get(cache_key)
    if hit and isinstance(cached_report, TelemetryReportResponse):
        response.headers["X-Cache"] = "HIT"
        return cached_report

    raw_metrics = build_operational_report_metrics(
        resolved_start,
        resolved_end,
        engine=session.get_bind(),
    )
    report = TelemetryReportResponse(
        period=TelemetryReportPeriod(
            **{
                "from": _format_utc_iso(resolved_start),
                "to": _format_utc_iso(resolved_end),
            }
        ),
        metrics=TelemetryReportMetrics(**raw_metrics),
    )
    app_cache.set(cache_key, report, ttl_seconds=TELEMETRY_REPORT_TTL_SECONDS)
    response.headers["X-Cache"] = "MISS"
    return report
