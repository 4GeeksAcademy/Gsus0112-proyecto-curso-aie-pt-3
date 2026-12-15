"""Router HTTP para consultar estado de tareas Celery en Redis (`services/tasks/router.py`)."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, status
from kombu.exceptions import OperationalError as KombuOperationalError
from redis.exceptions import RedisError

from services.celery_app import get_task_status_snapshot

from .schemas import TaskStatusResponse

router = APIRouter(prefix="/tasks", tags=["Tasks"])


@router.get(
    "/{task_id}",
    response_model=TaskStatusResponse,
    status_code=status.HTTP_200_OK,
)
def get_task_status(task_id: str) -> TaskStatusResponse:
    """Consulta el estado actual (`pending`, `started`, `success`, `failure`) y resultado de `task_id`."""
    try:
        snapshot = get_task_status_snapshot(task_id)
    except (KombuOperationalError, RedisError, OSError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"No se pudo consultar el backend de resultados en Redis: {exc}",
        ) from exc
    return TaskStatusResponse(**snapshot)
