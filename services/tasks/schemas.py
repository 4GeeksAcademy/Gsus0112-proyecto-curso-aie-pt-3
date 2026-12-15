"""Esquemas Pydantic para consulta de tareas asíncronas en `GET /tasks/{task_id}`."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class TaskStatusResponse(BaseModel):
    """Estado de ejecución en Redis/Celery para una tarea encolada."""

    task_id: str
    status: Literal["pending", "started", "success", "failure"] = Field(
        description="Estado mapeado desde Celery/Redis: pending, started, success o failure."
    )
    result: Any = Field(
        default=None,
        description="Resultado JSON serializado de la tarea cuando status == 'success'.",
    )
    error: str | None = Field(
        default=None,
        description="Mensaje de error completo si status == 'failure'.",
    )
