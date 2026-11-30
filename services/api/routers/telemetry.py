"""Router receptor de eventos de telemetría (`/telemetry`) — Fase 2 (Endpoint Stub).

Valida el contrato del Event Envelope (`TelemetryEvent`), registra en log el volumen del lote y los
`event_type` recibidos, y responde `200 OK` con `{"received": N}` sin persistir aún en base de datos.
"""

from __future__ import annotations

import logging
import os

from fastapi import APIRouter, status

from ..schemas import TelemetryBatchRequest, TelemetryBatchResponse, TelemetryEvent

telemetry_logger = logging.getLogger("api.telemetry")

# URL de destino configurada por entorno para establecer el patrón desde el inicio hacia la Fase 3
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


@router.post(
    "/events",
    response_model=TelemetryBatchResponse,
    status_code=status.HTTP_200_OK,
)
def ingest_telemetry_events(payload: TelemetryBatchRequest) -> TelemetryBatchResponse:
    """Recibe un lote de eventos de telemetría, valida su sobre estándar y devuelve el conteo recibido."""
    count = len(payload.events)
    event_types = [event.event_type for event in payload.events]
    telemetry_logger.info(
        "Received %d telemetry event(s) [endpoint=%s]: %s",
        count,
        TELEMETRY_ENDPOINT,
        ", ".join(event_types) if event_types else "empty_batch",
    )
    return TelemetryBatchResponse(received=count)
