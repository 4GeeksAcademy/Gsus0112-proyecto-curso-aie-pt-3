"""Suite de pruebas para Ticket #DEV-55: Cola de tareas asíncronas con Redis y Celery."""

from __future__ import annotations

import ast
import json
import logging
from pathlib import Path
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from celery.exceptions import Retry
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine

import services.celery_app as celery_module
from services.celery_app import (
    DEFAULT_MAX_RETRIES,
    celery_app,
    compute_retry_countdown,
    get_task_status_snapshot,
    map_celery_state,
    run_weekly_performance_pipeline_task,
)
from services.dlq import get_dead_letter_task, list_dead_letter_tasks, use_dlq_engine
from tests.conftest import run_async
from tests.test_serialization_audit import _asgi_json

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def isolated_dlq_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with use_dlq_engine(engine):
        yield engine
    engine.dispose()


def test_docker_compose_defines_redis_noeviction_worker_and_flower() -> None:
    """Verifica infraestructura Docker: Redis (6379, noeviction), worker Celery separado y Flower (5555)."""
    compose_text = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "redis:" in compose_text
    assert "redis:7-alpine" in compose_text
    assert "--maxmemory-policy" in compose_text and "noeviction" in compose_text
    assert "6379:6379" in compose_text
    assert "worker:" in compose_text
    assert "services.celery_app" in compose_text
    assert "flower:" in compose_text
    assert "5555:5555" in compose_text
    assert compose_text.count("REDIS_URL:") >= 3


def test_celery_worker_module_decoupled_from_fastapi() -> None:
    """El módulo Celery y el módulo DLQ no importan FastAPI ni el proceso web."""
    for rel_path in ("services/celery_app.py", "services/dlq.py"):
        tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        assert not any(
            mod.startswith("fastapi") or mod.startswith("services.api")
            for mod in imported
        ), f"{rel_path} acoplado indebidamente a FastAPI: {imported}"

    assert celery_app.conf.task_track_started is True
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.task_time_limit == 180
    assert celery_app.conf.task_soft_time_limit == 120


def test_enqueue_endpoint_returns_202_under_200ms_with_lightweight_args(
    seeded_admin: dict[str, Any],
) -> None:
    """POST /reporting/pipeline-runs encola identificadores ligeros y responde 202 en <200ms."""
    admin_headers = {"Authorization": f"Bearer {seeded_admin['token']}"}
    fake_async_result = MagicMock(id="task-fast-202")

    with patch.object(
        run_weekly_performance_pipeline_task,
        "delay",
        return_value=fake_async_result,
    ) as delay_mock:
        t0 = time.perf_counter()
        status_code, body = _asgi_json(
            "POST",
            "/reporting/pipeline-runs",
            json_body={"week_start": "2026-11-30"},
            headers=admin_headers,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert status_code == 202
    assert elapsed_ms < 200.0
    assert body["task_id"] == "task-fast-202"
    assert body["status"] == "pending"
    assert body["target_week_start"] == "2026-11-30"

    # El mensaje encolado contiene solo identificadores ligeros, nunca blobs
    _, call_kwargs = delay_mock.call_args
    assert set(call_kwargs.keys()) == {"week_start_iso", "triggered_by"}
    assert len(json.dumps(call_kwargs)) < 256


def test_get_task_status_maps_all_celery_lifecycle_states() -> None:
    """GET /tasks/{task_id} refleja pending, started, success y failure desde Celery/Redis."""
    assert map_celery_state("PENDING") == "pending"
    assert map_celery_state("RECEIVED") == "pending"
    assert map_celery_state("STARTED") == "started"
    assert map_celery_state("RETRY") == "started"
    assert map_celery_state("SUCCESS") == "success"
    assert map_celery_state("FAILURE") == "failure"

    scenarios = [
        ("PENDING", None, "pending", None, None),
        ("STARTED", None, "started", None, None),
        ("RETRY", None, "started", None, None),
        ("SUCCESS", {"run_id": "r-1", "rows_upserted": 4}, "success", {"run_id": "r-1", "rows_upserted": 4}, None),
        ("FAILURE", RuntimeError("DB timeout"), "failure", None, "RuntimeError: DB timeout"),
    ]
    for raw_state, raw_result, expected_status, expected_result, expected_error in scenarios:
        fake_res = MagicMock(state=raw_state, result=raw_result)
        with patch.object(celery_module, "AsyncResult", return_value=fake_res):
            status_code, body = _asgi_json("GET", "/tasks/demo-task-999")
        assert status_code == 200
        assert body == {
            "task_id": "demo-task-999",
            "status": expected_status,
            "result": expected_result,
            "error": expected_error,
        }


def test_retry_exponential_backoff_and_dead_letter_queue_persistence(
    isolated_dlq_db: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Reintenta con backoff exponencial creciente y persiste en DLQ tras agotar max_retries=3."""
    countdowns = [compute_retry_countdown(i, base_seconds=3) for i in range(DEFAULT_MAX_RETRIES)]
    assert countdowns == [3, 6, 12]
    assert all(c > 0 for c in countdowns)
    assert countdowns == sorted(countdowns) and len(set(countdowns)) == 3

    caplog.set_level(logging.INFO, logger="trackflow.celery")

    # 1. Primer intento fallido -> programa reintento con countdown > 0 y log estructurado
    with patch.object(
        celery_module,
        "run_weekly_warehouse_client_performance_flow",
        side_effect=RuntimeError("Transient DB pool timeout"),
    ):
        retry_countdowns: list[int] = []

        def _fake_retry(*, exc: Exception, countdown: int) -> None:
            retry_countdowns.append(countdown)
            raise Retry(exc=exc)

        with patch.object(run_weekly_performance_pipeline_task, "retry", side_effect=_fake_retry):
            with pytest.raises(Retry):
                run_weekly_performance_pipeline_task.apply(
                    kwargs={"week_start_iso": "2026-11-30", "triggered_by": "test_retry"},
                    task_id="task-retry-001",
                    throw=True,
                )

    assert retry_countdowns == [compute_retry_countdown(0)]
    assert get_dead_letter_task("task-retry-001", engine=isolated_dlq_db) is None

    # 2. Tras 3 reintentos agotados (retries == 3, attempt_number == 4) -> inserta en DLQ
    with patch.object(
        celery_module,
        "run_weekly_warehouse_client_performance_flow",
        side_effect=RuntimeError("Persistent warehouse connection failure"),
    ):
        with pytest.raises(RuntimeError, match="Persistent warehouse connection failure"):
            run_weekly_performance_pipeline_task.apply(
                kwargs={"week_start_iso": "INVALID", "triggered_by": "test_dlq"},
                task_id="task-dlq-003",
                retries=DEFAULT_MAX_RETRIES,
                throw=True,
            )

    dlq_row = get_dead_letter_task("task-dlq-003", engine=isolated_dlq_db)
    assert dlq_row is not None
    assert dlq_row["task_id"] == "task-dlq-003"
    assert dlq_row["task_name"] == "services.celery_app.run_weekly_performance_pipeline_task"
    assert dlq_row["attempt_number"] == 4
    assert "Persistent warehouse connection failure" in dlq_row["error_message"]
    assert dlq_row["payload"] == {"triggered_by": "test_dlq", "week_start_iso": "INVALID"}
    assert dlq_row["failed_at"] is not None

    all_dlq = list_dead_letter_tasks(engine=isolated_dlq_db)
    assert len(all_dlq) == 1

    # Verificar logs estructurados con task_id, attempt, status, duration_ms y error_message
    parsed_logs = [json.loads(rec.message) for rec in caplog.records if rec.name == "trackflow.celery"]
    dlq_logs = [entry for entry in parsed_logs if entry["task_id"] == "task-dlq-003" and entry["status"] == "dead_lettered"]
    assert len(dlq_logs) == 1
    assert dlq_logs[0]["attempt"] == 4
    assert "duration_ms" in dlq_logs[0]
    assert "Persistent warehouse connection failure" in dlq_logs[0]["error_message"]


def test_task_success_emits_structured_observability_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Una ejecución exitosa emite log estructurado con task_id, intento, status y duración."""
    caplog.set_level(logging.INFO, logger="trackflow.celery")
    expected_summary = {
        "run_id": "run-ok-1",
        "pipeline_name": "weekly_warehouse_client_performance",
        "target_week_start": "2026-11-30",
        "status": "COMPLETED",
        "rows_upserted": 2,
    }
    with patch.object(
        celery_module,
        "run_weekly_warehouse_client_performance_flow",
        return_value=expected_summary,
    ):
        result = run_weekly_performance_pipeline_task.apply(
            kwargs={"week_start_iso": "2026-11-30", "triggered_by": "test_ok"},
            task_id="task-ok-001",
            throw=True,
        ).get()

    assert result == expected_summary
    parsed_logs = [json.loads(rec.message) for rec in caplog.records if rec.name == "trackflow.celery"]
    success_logs = [entry for entry in parsed_logs if entry["task_id"] == "task-ok-001" and entry["status"] == "success"]
    assert len(success_logs) == 1
    assert success_logs[0]["attempt"] == 1
    assert success_logs[0]["duration_ms"] >= 0.0

    # Asegura también la estructura de get_task_status_snapshot en fallo genérico sin mensaje
    with patch.object(celery_module, "AsyncResult", return_value=MagicMock(state="FAILURE", result=None)):
        snap = get_task_status_snapshot("task-empty-err")
    assert snap == {
        "task_id": "task-empty-err",
        "status": "failure",
        "result": None,
        "error": "Task failed",
    }
