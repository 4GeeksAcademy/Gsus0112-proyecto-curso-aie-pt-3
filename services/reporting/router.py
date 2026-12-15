"""Router HTTP de reportes ejecutivos y control del pipeline de negocio (`services/reporting/router.py`).

Expone los 3 endpoints diseñados en `data/pipelines/PIPELINE_DESIGN.md` (Sección 5) y exigidos en
`trackflow-BRIEFING.md` (Sección 6), importando directamente desde `data/pipelines/pipeline.py`
sin duplicar lógica ETL en `services/`:

1. `GET  /reporting/weekly-warehouse-client-performance` — Filas de KPIs semanales por almacén y cliente.
2. `GET  /reporting/pipeline-runs/latest`               — Estado y metadata de la última corrida.
3. `POST /reporting/pipeline-runs`                      — Disparo manual del `@flow` (rol `admin` / `manager`).
"""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from kombu.exceptions import OperationalError as KombuOperationalError
from redis.exceptions import RedisError

from data.pipelines.pipeline import (
    get_latest_pipeline_run,
    get_weekly_warehouse_client_performance,
)
from services.api.models import RoleEnum, UserDB
from services.api.security import get_current_user
from services.celery_app import run_weekly_performance_pipeline_task

from .schemas import (
    PipelineRunAcceptedResponse,
    PipelineRunMetadataResponse,
    PipelineRunTriggerRequest,
    WeeklyWarehouseClientPerformanceResponse,
)

router = APIRouter(prefix="/reporting", tags=["Reporting"])


def _resolve_actor_identifier(current_user: UserDB) -> str:
    if current_user.uuid and current_user.uuid.strip():
        return current_user.uuid.strip()
    return str(current_user.id)


@router.get(
    "/weekly-warehouse-client-performance",
    response_model=WeeklyWarehouseClientPerformanceResponse,
    status_code=status.HTTP_200_OK,
)
def read_weekly_warehouse_client_performance(
    week_start: date | None = Query(
        default=None,
        description="Lunes ISO UTC (YYYY-MM-DD). Si se omite, devuelve la semana calculada más reciente.",
    ),
    _current_user: UserDB = Depends(get_current_user),
) -> WeeklyWarehouseClientPerformanceResponse:
    """Devuelve las filas de KPIs semanales de `reporting.weekly_warehouse_client_performance`."""
    payload = get_weekly_warehouse_client_performance(week_start=week_start)
    return WeeklyWarehouseClientPerformanceResponse(**payload)


@router.get(
    "/pipeline-runs/latest",
    response_model=PipelineRunMetadataResponse,
    status_code=status.HTTP_200_OK,
)
def read_latest_pipeline_run(
    _current_user: UserDB = Depends(get_current_user),
) -> PipelineRunMetadataResponse:
    """Consulta el estado, marcas de tiempo, conteos procesados y errores de la última corrida."""
    latest = get_latest_pipeline_run()
    if latest is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Aún no se registran ejecuciones para el pipeline de desempeño semanal.",
        )
    return PipelineRunMetadataResponse(**latest)


@router.post(
    "/pipeline-runs",
    response_model=PipelineRunAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
def trigger_manual_pipeline_run(
    payload: PipelineRunTriggerRequest = Body(
        default_factory=PipelineRunTriggerRequest
    ),
    current_user: UserDB = Depends(get_current_user),
) -> PipelineRunAcceptedResponse:
    """Encola asíncronamente en Celery el cálculo semanal de KPIs (restringido a `admin` o `manager`)."""
    if current_user.role not in (RoleEnum.admin, RoleEnum.manager):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo usuarios con rol admin o manager pueden disparar corridas manuales del pipeline.",
        )

    triggered_by = f"manual_api:{_resolve_actor_identifier(current_user)}"
    week_iso = payload.week_start.isoformat() if payload.week_start else None
    try:
        async_result = run_weekly_performance_pipeline_task.delay(
            week_start_iso=week_iso,
            triggered_by=triggered_by,
        )
    except (KombuOperationalError, RedisError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No se pudo encolar la tarea en el broker Redis: {exc}",
        ) from exc

    return PipelineRunAcceptedResponse(
        task_id=str(async_result.id),
        status="pending",
        target_week_start=week_iso,
        triggered_by=triggered_by,
        message="Corrida del pipeline semanal encolada para procesamiento asíncrono.",
    )
