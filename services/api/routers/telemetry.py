"""Router receptor y almacenamiento real de eventos de telemetría (`/telemetry`) — Fase 3.

Implementa validación parcial ítem por ítem reutilizando `TelemetryEvent.model_validate(...)`
sin modificar el contrato de la Fase 2, aplica los allowlists de `docs/telemetry/event-schemas.json`
al construir `tags` (JSONB), e inserta todos los eventos válidos del lote en `telemetry_events`
mediante una única operación de bulk insert por petición (append-only, sin UPDATE ni DELETE).
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import re
from typing import Any
import uuid

from fastapi import APIRouter, Depends, status
from pydantic import ValidationError
from sqlalchemy import insert
from sqlmodel import Session

from ..database import get_db
from ..models import TelemetryEventRecord
from ..schemas import TelemetryBatchRequest, TelemetryBatchResponse, TelemetryEvent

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
        if val is None and allowlist is not None and key not in allowlist:
            continue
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

    service_name = "api" if event.event_type == "backend_storage_failed" else "backoffice"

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
    session: Session = Depends(get_db),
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
