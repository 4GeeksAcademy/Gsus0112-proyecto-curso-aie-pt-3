"""Suite de pruebas para Ticket #DEV-53: Script nocturno (`scripts/nightly_export.py`) y `services/job_runner.py`."""

from __future__ import annotations

import ast
import concurrent.futures
import csv
from datetime import date, datetime, timedelta, timezone
import json
import logging
from pathlib import Path
import threading
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.pool import StaticPool
from sqlmodel import create_engine

import scripts.nightly_export as nightly_export
from services.job_runner import (
    create_job_run,
    ensure_job_runs_table,
    has_completed_for_date,
    has_processing_lock,
    list_job_runs,
    mark_job_completed,
    mark_job_failed,
    mark_job_processing,
    use_job_engine,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def isolated_job_env(tmp_path: Path):
    """Proporciona una base SQLite en memoria con `telemetry_events` y `job_runs`, más `data/raw` temporal."""
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    with engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS telemetry_events (
                id TEXT PRIMARY KEY,
                timestamp TEXT NOT NULL,
                service TEXT NOT NULL,
                event_type TEXT NOT NULL,
                level TEXT DEFAULT 'info',
                value NUMERIC NULL,
                message TEXT NULL,
                tags JSON NULL
            )
            """
        )

    raw_dir = tmp_path / "raw"
    log_path = tmp_path / "nightly_export.log"
    logger = logging.getLogger(f"test.nightly_export.{uuid.uuid4()}")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = nightly_export._UtcIsoFormatter("%(asctime)s | %(levelname)s | %(message)s")
    fh = logging.FileHandler(log_path, encoding="utf-8")
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    with use_job_engine(engine):
        ensure_job_runs_table(engine)
        yield {
            "engine": engine,
            "raw_dir": raw_dir,
            "log_path": log_path,
            "logger": logger,
        }

    for handler in list(logger.handlers):
        handler.close()
        logger.removeHandler(handler)


def _seed_telemetry_event(
    engine,
    *,
    timestamp_iso: str,
    event_type: str,
    tags: dict[str, object],
    value: float | None = None,
) -> None:
    with engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO telemetry_events (id, timestamp, service, event_type, level, value, message, tags)
                VALUES (:id, :timestamp, 'backoffice', :event_type, 'info', :value, :event_type, :tags)
                """
            ),
            {
                "id": str(uuid.uuid4()),
                "timestamp": timestamp_iso,
                "event_type": event_type,
                "value": value,
                "tags": json.dumps(tags),
            },
        )


def test_nightly_export_and_job_runner_are_decoupled_from_fastapi() -> None:
    """Verifica por AST que ni el script nocturno ni `job_runner` importan FastAPI o schedulers in-process."""
    for rel_path in ("scripts/nightly_export.py", "services/job_runner.py"):
        source = (REPO_ROOT / rel_path).read_text(encoding="utf-8")
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("fastapi", "apscheduler", "services.api"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("fastapi", "apscheduler", "services.api"))


def test_resolve_target_date_uses_env_override_or_utc_yesterday() -> None:
    """Valida TARGET_DATE=YYYY-MM-DD y el valor por defecto de ayer en UTC."""
    expected_yesterday = datetime.now(timezone.utc).date() - timedelta(days=1)
    assert nightly_export.resolve_target_date(env={}) == expected_yesterday
    assert nightly_export.resolve_target_date(env={"TARGET_DATE": "2025-01-15"}) == date(
        2025, 1, 15
    )

    with pytest.raises(ValueError):
        nightly_export.resolve_target_date(env={"TARGET_DATE": "15-01-2025"})


def test_job_runner_state_machine_and_locks(isolated_job_env) -> None:
    """Verifica transiciones pending -> processing -> completed | failed y consultas de lock/idempotencia."""
    engine = isolated_job_env["engine"]

    assert has_processing_lock("nightly_export", engine=engine) is False
    assert has_completed_for_date("nightly_export", "2026-12-01", engine=engine) is False

    row = create_job_run("nightly_export", "2026-12-01", engine=engine)
    assert row["status"] == "pending"
    assert row["target_date"] == "2026-12-01"

    proc_row = mark_job_processing(row["id"], engine=engine)
    assert proc_row["status"] == "processing"
    assert proc_row["started_at"] is not None
    assert has_processing_lock("nightly_export", engine=engine) is True

    done_row = mark_job_completed(row["id"], engine=engine)
    assert done_row["status"] == "completed"
    assert done_row["finished_at"] is not None
    assert has_processing_lock("nightly_export", engine=engine) is False
    assert has_completed_for_date("nightly_export", "2026-12-01", engine=engine) is True

    failed_seed = create_job_run("nightly_export", "2026-12-02", engine=engine)
    mark_job_processing(failed_seed["id"], engine=engine)
    failed_row = mark_job_failed(failed_seed["id"], "Timeout de subproceso", engine=engine)
    assert failed_row["status"] == "failed"
    assert failed_row["error_message"] == "Timeout de subproceso"
    assert has_processing_lock("nightly_export", engine=engine) is False


def test_nightly_export_exports_csv_triggers_pipeline_and_is_idempotent_by_target_date(
    isolated_job_env,
) -> None:
    """Ejecutar dos veces para el mismo día exporta 1 vez, corre 1 vez el pipeline y omite la 2da corrida."""
    engine = isolated_job_env["engine"]
    raw_dir = isolated_job_env["raw_dir"]
    log_path = isolated_job_env["log_path"]
    logger = isolated_job_env["logger"]

    _seed_telemetry_event(
        engine,
        timestamp_iso="2026-12-01T10:30:00Z",
        event_type="inbound_order_created",
        value=80,
        tags={"warehouse": "zaragoza", "client_id": "lumiere_beauty", "quantity": 80},
    )
    # Evento de otro día -> no debe entrar en telemetry_2026-12-01.csv
    _seed_telemetry_event(
        engine,
        timestamp_iso="2026-12-02T00:05:00Z",
        event_type="outbound_order_created",
        value=10,
        tags={"warehouse": "los_angeles", "client_id": "boreal_athletics"},
    )

    pipeline_calls: list[date] = []

    res_1 = nightly_export.run_nightly_export(
        target_date=date(2026, 12, 1),
        raw_dir=raw_dir,
        engine=engine,
        logger=logger,
        pipeline_runner=lambda d: pipeline_calls.append(d),
    )
    assert res_1["outcome"] == "completed"
    assert res_1["rows_exported"] == 1
    assert res_1["was_exported"] is True
    assert pipeline_calls == [date(2026, 12, 1)]

    csv_file = raw_dir / "telemetry_2026-12-01.csv"
    assert csv_file.exists()
    with csv_file.open("r", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == 1
    assert csv_rows[0]["event_type"] == "inbound_order_created"

    # Segunda ejecución sobre la misma fecha: idempotente, sin re-exportar ni relanzar pipeline
    res_2 = nightly_export.run_nightly_export(
        target_date=date(2026, 12, 1),
        raw_dir=raw_dir,
        engine=engine,
        logger=logger,
        pipeline_runner=lambda d: pipeline_calls.append(d),
    )
    assert res_2["outcome"] == "skipped_duplicate"
    assert pipeline_calls == [date(2026, 12, 1)]

    # Ejecución sobre otro día sí debe correr
    res_3 = nightly_export.run_nightly_export(
        target_date=date(2026, 12, 2),
        raw_dir=raw_dir,
        engine=engine,
        logger=logger,
        pipeline_runner=lambda d: pipeline_calls.append(d),
    )
    assert res_3["outcome"] == "completed"
    assert res_3["rows_exported"] == 1
    assert pipeline_calls == [date(2026, 12, 1), date(2026, 12, 2)]

    log_text = log_path.read_text(encoding="utf-8")
    assert "job=nightly_export" in log_text
    assert "status=completed" in log_text
    assert "status=skipped_duplicate" in log_text


def test_concurrent_execution_aborts_silently_via_processing_lock(isolated_job_env) -> None:
    """Demuestra que al lanzar dos instancias en paralelo, solo una corre y la segunda aborta."""
    engine = isolated_job_env["engine"]
    raw_dir = isolated_job_env["raw_dir"]
    logger = isolated_job_env["logger"]

    entered_pipeline = threading.Event()
    release_pipeline = threading.Event()
    pipeline_calls: list[date] = []

    def slow_pipeline(target: date) -> None:
        pipeline_calls.append(target)
        entered_pipeline.set()
        release_pipeline.wait(timeout=5)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        fut_1 = pool.submit(
            nightly_export.run_nightly_export,
            target_date=date(2026, 12, 1),
            raw_dir=raw_dir,
            engine=engine,
            logger=logger,
            pipeline_runner=slow_pipeline,
        )
        assert entered_pipeline.wait(timeout=5)
        assert has_processing_lock("nightly_export", engine=engine) is True

        # Segunda instancia disparada mientras la primera sigue en 'processing'
        res_2 = nightly_export.run_nightly_export(
            target_date=date(2026, 12, 1),
            raw_dir=raw_dir,
            engine=engine,
            logger=logger,
            pipeline_runner=lambda d: pipeline_calls.append(d),
        )
        assert res_2["outcome"] == "aborted_locked"

        release_pipeline.set()
        res_1 = fut_1.result(timeout=5)
        assert res_1["outcome"] == "completed"

    assert pipeline_calls == [date(2026, 12, 1)]
    assert has_processing_lock("nightly_export", engine=engine) is False


def test_failed_execution_transitions_to_failed_never_leaves_processing(isolated_job_env) -> None:
    """Si falla el pipeline, el estado pasa a `failed` con `error_message` y libera el lock."""
    engine = isolated_job_env["engine"]
    raw_dir = isolated_job_env["raw_dir"]
    log_path = isolated_job_env["log_path"]
    logger = isolated_job_env["logger"]

    def failing_pipeline(_target: date) -> None:
        raise RuntimeError("Fallo simulado de subproceso del pipeline")

    with pytest.raises(RuntimeError, match="Fallo simulado"):
        nightly_export.run_nightly_export(
            target_date=date(2026, 12, 3),
            raw_dir=raw_dir,
            engine=engine,
            logger=logger,
            pipeline_runner=failing_pipeline,
        )

    assert has_processing_lock("nightly_export", engine=engine) is False
    runs = list_job_runs(
        job_name="nightly_export", target_date="2026-12-03", engine=engine
    )
    assert len(runs) == 1
    assert runs[0]["status"] == "failed"
    assert runs[0]["finished_at"] is not None
    assert "Fallo simulado" in (runs[0]["error_message"] or "")

    log_text = log_path.read_text(encoding="utf-8")
    assert "| ERROR | job=nightly_export" in log_text
    assert "status=failed" in log_text
