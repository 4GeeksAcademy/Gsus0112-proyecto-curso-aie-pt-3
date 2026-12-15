"""Esquemas Pydantic de entrada y salida para el módulo `services/reporting/`.

Cumplen estrictamente el contrato de la Sección 6 de `trackflow-BRIEFING.md`, la Sección 5 de
`data/pipelines/PIPELINE_DESIGN.md` y las reglas de `docs/serialization-audit.md` (separación
entre esquemas de entrada y salida, `extra="forbid"` en inputs y omisión de claves internas de BD).
"""

from __future__ import annotations

from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class WeeklyWarehouseClientEntry(BaseModel):
    """Fila de KPIs semanales por almacén y cliente para el dashboard ejecutivo (Parte 3)."""

    warehouse: Literal["los_angeles", "zaragoza"]
    client_id: str
    inbound_units_count: int = Field(ge=0)
    outbound_orders_count: int = Field(ge=0)
    stockout_events_count: int = Field(ge=0)
    discrepancy_events_count: int = Field(ge=0)
    discrepancy_rate: float = Field(ge=0.0)


class WeeklyWarehouseClientPerformanceResponse(BaseModel):
    """Contrato oficial de `GET /reporting/weekly-warehouse-client-performance` (`trackflow-BRIEFING.md` §6)."""

    week_start: str
    entries: list[WeeklyWarehouseClientEntry]


class PipelineRunTriggerRequest(BaseModel):
    """Cuerpo opcional para disparar manualmente una corrida en `POST /reporting/pipeline-runs`."""

    model_config = ConfigDict(extra="forbid")

    week_start: date | None = Field(
        default=None,
        description="Fecha ISO YYYY-MM-DD (normalizada al lunes ISO UTC correspondiente). Si se omite, procesa la última semana disponible.",
    )


class PipelineRunMetadataResponse(BaseModel):
    """Estado auditable y metadatos de ejecución de una corrida en `reporting.pipeline_runs`."""

    run_id: str
    pipeline_name: str
    target_week_start: str
    window_start_utc: str | None = None
    window_end_utc: str | None = None
    started_at: str | None = None
    finished_at: str | None = None
    status: Literal["RUNNING", "COMPLETED", "FAILED", "SKIPPED_LOCKED"]
    current_phase: str
    records_extracted: int = Field(ge=0)
    records_deduplicated: int = Field(ge=0)
    rows_upserted: int = Field(ge=0)
    triggered_by: str
    error_detail: dict[str, Any] | None = None


class PipelineRunAcceptedResponse(BaseModel):
    """Respuesta inmediata `202 Accepted` al encolar una ejecución del pipeline vía Celery."""

    task_id: str
    status: Literal["pending"] = "pending"
    pipeline_name: str = "weekly_warehouse_client_performance"
    target_week_start: str | None = None
    triggered_by: str
    message: str
