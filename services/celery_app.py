"""Configuración de Celery + Redis y tareas asíncronas de TrackFlow (`services/celery_app.py`).

Ticket #DEV-55:
- Broker y backend de resultados en Redis configurados vía `REDIS_URL`.
- Worker independiente de FastAPI (`celery -A services.celery_app worker --loglevel=info`).
- Reintentos automáticos (`max_retries=3`) con backoff exponencial creciente entre intentos.
- Dead Letter Queue persistente en `public.dead_letter_tasks` (`services/dlq.py`) tras agotar reintentos.
- Logs estructurados con `task_id`, `attempt`, `status`, `duration_ms` y `error_message` completo en fallos.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import time
from typing import Any

from celery import Celery
from celery.exceptions import Retry
from celery.result import AsyncResult
from dotenv import load_dotenv

from data.pipelines.pipeline import run_weekly_warehouse_client_performance_flow
from services.dlq import record_dead_letter_task

_REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_REPO_ROOT / ".env", override=False)

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0").strip() or "redis://localhost:6379/0"
RETRY_BASE_SECONDS = max(1, int(os.getenv("CELERY_RETRY_BASE_SECONDS", "3")))
DEFAULT_MAX_RETRIES = 3

logger = logging.getLogger("trackflow.celery")
if not logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(_handler)
logger.setLevel(logging.INFO)

CELERY_STATUS_MAP: dict[str, str] = {
    "PENDING": "pending",
    "RECEIVED": "pending",
    "STARTED": "started",
    "RETRY": "started",
    "SUCCESS": "success",
    "FAILURE": "failure",
    "REVOKED": "failure",
}

celery_app = Celery(
    "trackflow",
    broker=REDIS_URL,
    backend=REDIS_URL,
)

# Alias estándar para compatibilidad con `celery -A services.celery_app worker`
app = celery_app

celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    timezone="UTC",
    enable_utc=True,
    task_track_started=True,
    task_acks_late=True,
    task_reject_on_worker_lost=True,
    worker_prefetch_multiplier=1,
    task_soft_time_limit=120,
    task_time_limit=180,
    result_expires=86400,
    broker_connection_retry_on_startup=True,
)


def compute_retry_countdown(retry_index: int, base_seconds: int = RETRY_BASE_SECONDS) -> int:
    """Calcula backoff exponencial (ej. base=3 -> 3s, 6s, 12s) para nunca reintentar de inmediato."""
    return int(base_seconds * (2 ** max(0, retry_index)))


def map_celery_state(raw_state: str | None) -> str:
    """Traduce el estado interno de Celery al contrato público (`pending|started|success|failure`)."""
    normalized = (raw_state or "PENDING").upper()
    return CELERY_STATUS_MAP.get(normalized, "pending")


def _emit_task_log(
    *,
    level: int,
    task_id: str,
    task_name: str,
    attempt: int,
    max_retries: int,
    status: str,
    duration_ms: float,
    error_message: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "task_id": task_id,
        "task_name": task_name,
        "attempt": attempt,
        "max_retries": max_retries,
        "status": status,
        "duration_ms": round(duration_ms, 2),
    }
    if error_message is not None:
        record["error_message"] = error_message
    if extra:
        record.update(extra)
    logger.log(level, json.dumps(record, ensure_ascii=False, sort_keys=True))


@celery_app.task(
    bind=True,
    name="services.celery_app.run_weekly_performance_pipeline_task",
    max_retries=DEFAULT_MAX_RETRIES,
    acks_late=True,
)
def run_weekly_performance_pipeline_task(
    self: Any,
    week_start_iso: str | None = None,
    triggered_by: str = "manual_api",
    simulate_optional_eval_failure: bool = False,
) -> dict[str, Any]:
    """Ejecuta en segundo plano el pipeline semanal de KPIs de negocio (`Prefect`).

    Recibe únicamente identificadores ligeros (`week_start_iso`, `triggered_by`), nunca
    payloads voluminosos. Si falla, reintenta hasta `max_retries=3` con backoff
    exponencial; si agota los reintentos, registra el fallo en `dead_letter_tasks`.
    """
    started_monotonic = time.perf_counter()
    task_id = str(getattr(self.request, "id", None) or "unknown-task-id")
    retries_used = int(getattr(self.request, "retries", 0) or 0)
    max_retries = int(getattr(self, "max_retries", DEFAULT_MAX_RETRIES) or DEFAULT_MAX_RETRIES)
    attempt = retries_used + 1

    _emit_task_log(
        level=logging.INFO,
        task_id=task_id,
        task_name=self.name,
        attempt=attempt,
        max_retries=max_retries,
        status="started",
        duration_ms=0.0,
        extra={"week_start_iso": week_start_iso, "triggered_by": triggered_by},
    )

    try:
        summary = run_weekly_warehouse_client_performance_flow(
            week_start=week_start_iso,
            triggered_by=triggered_by,
            simulate_optional_eval_failure=simulate_optional_eval_failure,
            raise_on_locked=True,
        )
    except Retry:
        raise
    except Exception as exc:
        duration_ms = (time.perf_counter() - started_monotonic) * 1000.0
        error_msg = f"{type(exc).__name__}: {exc}"

        if retries_used < max_retries:
            countdown = compute_retry_countdown(retries_used)
            _emit_task_log(
                level=logging.ERROR,
                task_id=task_id,
                task_name=self.name,
                attempt=attempt,
                max_retries=max_retries,
                status="retry_scheduled",
                duration_ms=duration_ms,
                error_message=error_msg,
                extra={"countdown_seconds": countdown, "next_attempt": attempt + 1},
            )
            raise self.retry(exc=exc, countdown=countdown)

        record_dead_letter_task(
            task_id=task_id,
            task_name=self.name,
            attempt_number=attempt,
            error_message=error_msg,
            payload={
                "week_start_iso": week_start_iso,
                "triggered_by": triggered_by,
            },
        )
        _emit_task_log(
            level=logging.ERROR,
            task_id=task_id,
            task_name=self.name,
            attempt=attempt,
            max_retries=max_retries,
            status="dead_lettered",
            duration_ms=duration_ms,
            error_message=error_msg,
        )
        raise

    duration_ms = (time.perf_counter() - started_monotonic) * 1000.0
    _emit_task_log(
        level=logging.INFO,
        task_id=task_id,
        task_name=self.name,
        attempt=attempt,
        max_retries=max_retries,
        status="success",
        duration_ms=duration_ms,
        extra={
            "run_id": summary.get("run_id"),
            "target_week_start": summary.get("target_week_start"),
            "rows_upserted": summary.get("rows_upserted"),
        },
    )
    return summary


def get_task_status_snapshot(task_id: str) -> dict[str, Any]:
    """Consulta el estado real de `task_id` en el backend de resultados de Celery (Redis)."""
    async_result = AsyncResult(task_id, app=celery_app)
    raw_state = async_result.state
    mapped_status = map_celery_state(raw_state)

    result_payload: Any = None
    error_message: str | None = None
    if mapped_status == "success":
        result_payload = async_result.result
    elif mapped_status == "failure":
        err = async_result.result
        error_message = f"{type(err).__name__}: {err}" if isinstance(err, Exception) else (
            str(err) if err is not None else "Task failed"
        )

    return {
        "task_id": task_id,
        "status": mapped_status,
        "result": result_payload,
        "error": error_message,
    }
