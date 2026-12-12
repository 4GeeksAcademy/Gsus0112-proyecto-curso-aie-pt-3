"""Script nocturno independiente de exportación y ejecución del pipeline (`scripts/nightly_export.py`).

Ticket #DEV-53:
- Proceso CLI completamente independiente de FastAPI (sin APScheduler, sin lifespan hooks, sin hilos compartidos).
- Resuelve `target_date` desde la variable de entorno `TARGET_DATE=YYYY-MM-DD` o por defecto ayer en UTC.
- Implementa la máquina de estados canónica en `public.job_runs`:
      pending -> processing -> completed | failed
- Usa `status = 'processing'` como distributed lock (sin tabla ni columna de bloqueo aparte).
- Garantiza idempotencia por `(job_name='nightly_export', target_date)`.
- Exporta filas de `telemetry_events` a `data/raw/telemetry_YYYY-MM-DD.csv` solo como backup/auditoría
  (el pipeline del Hito 6 se lanza como subproceso leyendo desde BD, no desde el CSV).
- En caso de error o interrupción, un bloque `try/except/finally` garantiza transición a `failed`.

Uso:
    python scripts/nightly_export.py
    TARGET_DATE=2026-12-01 python scripts/nightly_export.py
"""

from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Callable

from sqlalchemy import text
from sqlalchemy.engine import Engine

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from services.job_runner import (  # noqa: E402
    JobProcessingLockError,
    create_job_run,
    delete_pending_job_run,
    ensure_job_runs_table,
    get_job_engine,
    get_job_run,
    has_completed_for_date,
    has_processing_lock,
    mark_job_completed,
    mark_job_failed,
    mark_job_processing,
)

JOB_NAME = "nightly_export"
RAW_DIR = _REPO_ROOT / "data" / "raw"
LOG_FILE_PATH = _REPO_ROOT / "data" / "eval" / "nightly_export.log"
PIPELINE_ENTRYPOINT = _REPO_ROOT / "data" / "pipelines" / "pipeline.py"

CSV_FIELDNAMES: tuple[str, ...] = (
    "id",
    "timestamp",
    "service",
    "event_type",
    "level",
    "value",
    "message",
    "tags",
)


class _UtcIsoFormatter(logging.Formatter):
    """Formateador con timestamp ISO 8601 en UTC para logs estructurados."""

    converter = time.gmtime  # type: ignore[assignment]

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def configure_nightly_logger(log_path: Path | None = None) -> logging.Logger:
    """Configura el logger con timestamp UTC, nivel INFO/ERROR y salida a consola + archivo."""
    logger = logging.getLogger("trackflow.scripts.nightly_export")
    logger.setLevel(logging.INFO)
    logger.propagate = False

    if logger.handlers:
        return logger

    formatter = _UtcIsoFormatter("%(asctime)s | %(levelname)s | %(message)s")

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    target_log_path = log_path or LOG_FILE_PATH
    target_log_path.parent.mkdir(parents=True, exist_ok=True)
    file_handler = logging.FileHandler(target_log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    return logger


def resolve_target_date(
    cli_date: str | None = None,
    *,
    env: dict[str, str] | os._Environ[str] = os.environ,
) -> date:
    """Resuelve `target_date` desde argumento CLI, env `TARGET_DATE` o ayer en UTC."""
    raw_override = cli_date if cli_date is not None else env.get("TARGET_DATE")
    if raw_override is not None and raw_override.strip():
        cleaned = raw_override.strip()
        try:
            return date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError(
                f"TARGET_DATE inválido ({cleaned!r}). Debe tener formato YYYY-MM-DD."
            ) from exc
    return datetime.now(timezone.utc).date() - timedelta(days=1)


def _format_csv_timestamp(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return str(value)


def _format_csv_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        return str(float(value) if value % 1 != 0 else int(value))
    return str(value)


def _format_csv_tags(value: Any) -> str:
    if value is None:
        return "{}"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    return str(value)


def export_telemetry_events_to_csv(
    target_date: date,
    *,
    raw_dir: Path | None = None,
    engine: Engine | None = None,
    logger: logging.Logger | None = None,
) -> tuple[Path, int, bool]:
    """Exporta `telemetry_events` del día `target_date` (UTC) a `data/raw/telemetry_YYYY-MM-DD.csv`.

    Solo escribe el archivo si aún no existe para preservar idempotencia.
    Retorna `(csv_path, row_count, was_exported)`.
    """
    active_logger = logger or configure_nightly_logger()
    output_dir = raw_dir or RAW_DIR
    output_dir.mkdir(parents=True, exist_ok=True)
    csv_path = output_dir / f"telemetry_{target_date.isoformat()}.csv"

    if csv_path.exists():
        active_logger.info(
            "job=%s target_date=%s status=processing action=csv_export_skipped reason=file_already_exists path=%s",
            JOB_NAME,
            target_date.isoformat(),
            csv_path,
        )
        return csv_path, 0, False

    active_engine = get_job_engine(engine)
    is_pg = active_engine.dialect.name == "postgresql"

    window_start = datetime.combine(
        target_date, datetime.min.time(), tzinfo=timezone.utc
    )
    window_end = window_start + timedelta(days=1)

    with active_engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    """
                    SELECT id, timestamp, service, event_type, level, value, message, tags
                    FROM telemetry_events
                    WHERE timestamp >= :window_start
                      AND timestamp < :window_end
                    ORDER BY timestamp ASC, id ASC
                    """
                ),
                {
                    "window_start": window_start
                    if is_pg
                    else window_start.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "window_end": window_end
                    if is_pg
                    else window_end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
            )
            .mappings()
            .all()
        )

    tmp_path = output_dir / f".telemetry_{target_date.isoformat()}.csv.tmp"
    with tmp_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(CSV_FIELDNAMES))
        writer.writeheader()
        for row in rows:
            writer.writerow(
                {
                    "id": str(row["id"]),
                    "timestamp": _format_csv_timestamp(row["timestamp"]),
                    "service": str(row["service"]),
                    "event_type": str(row["event_type"]),
                    "level": "" if row["level"] is None else str(row["level"]),
                    "value": _format_csv_value(row["value"]),
                    "message": "" if row["message"] is None else str(row["message"]),
                    "tags": _format_csv_tags(row["tags"]),
                }
            )
    tmp_path.replace(csv_path)

    active_logger.info(
        "job=%s target_date=%s status=processing action=csv_exported rows=%d path=%s",
        JOB_NAME,
        target_date.isoformat(),
        len(rows),
        csv_path,
    )
    return csv_path, len(rows), True


def run_pipeline_subprocess(
    target_date: date,
    *,
    logger: logging.Logger | None = None,
) -> subprocess.CompletedProcess[str]:
    """Lanza el pipeline del Hito 6 en un subproceso separado (lee desde BD, no desde CSV)."""
    active_logger = logger or configure_nightly_logger()
    cmd = [
        sys.executable,
        str(PIPELINE_ENTRYPOINT),
        "--week-start",
        target_date.isoformat(),
        "--triggered-by",
        JOB_NAME,
    ]
    active_logger.info(
        "job=%s target_date=%s status=processing action=pipeline_subprocess_start cmd=%s",
        JOB_NAME,
        target_date.isoformat(),
        " ".join(cmd),
    )
    try:
        completed = subprocess.run(
            cmd,
            cwd=str(_REPO_ROOT),
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError as exc:
        stderr_snippet = (exc.stderr or exc.stdout or "").strip()[-800:]
        raise RuntimeError(
            f"El subproceso del pipeline falló (exit={exc.returncode}): {stderr_snippet}"
        ) from exc

    active_logger.info(
        "job=%s target_date=%s status=processing action=pipeline_subprocess_finished exit_code=%d",
        JOB_NAME,
        target_date.isoformat(),
        completed.returncode,
    )
    return completed


def run_nightly_export(
    *,
    target_date: date | None = None,
    raw_dir: Path | None = None,
    engine: Engine | None = None,
    logger: logging.Logger | None = None,
    pipeline_runner: Callable[[date], Any] | None = None,
) -> dict[str, Any]:
    """Ejecuta el ciclo nocturno completo con máquina de estados, lock `processing` e idempotencia."""
    active_logger = logger or configure_nightly_logger()
    resolved_date = target_date if target_date is not None else resolve_target_date()
    date_iso = resolved_date.isoformat()

    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)

    # 1. Distributed lock vía estado `processing` en `job_runs` (sin tabla ni flag aparte)
    if has_processing_lock(JOB_NAME, engine=active_engine):
        active_logger.info(
            "job=%s target_date=%s status=aborted_locked reason=active_processing_instance_detected",
            JOB_NAME,
            date_iso,
        )
        return {
            "outcome": "aborted_locked",
            "job_name": JOB_NAME,
            "target_date": date_iso,
            "job_id": None,
        }

    # 2. Idempotencia por `(job_name, target_date)`
    if has_completed_for_date(JOB_NAME, resolved_date, engine=active_engine):
        active_logger.info(
            "job=%s target_date=%s status=skipped_duplicate reason=already_completed_for_date",
            JOB_NAME,
            date_iso,
        )
        return {
            "outcome": "skipped_duplicate",
            "job_name": JOB_NAME,
            "target_date": date_iso,
            "job_id": None,
        }

    # 3. Crear registro `pending` y tomar el lock atómico pasando a `processing`
    pending_row = create_job_run(
        JOB_NAME,
        resolved_date,
        status="pending",
        engine=active_engine,
    )
    job_id = str(pending_row["id"])
    active_logger.info(
        "job=%s job_id=%s target_date=%s status=pending action=job_created",
        JOB_NAME,
        job_id,
        date_iso,
    )

    try:
        mark_job_processing(job_id, engine=active_engine)
    except JobProcessingLockError:
        delete_pending_job_run(job_id, engine=active_engine)
        active_logger.info(
            "job=%s target_date=%s status=aborted_locked reason=concurrent_processing_race_lost",
            JOB_NAME,
            date_iso,
        )
        return {
            "outcome": "aborted_locked",
            "job_name": JOB_NAME,
            "target_date": date_iso,
            "job_id": None,
        }

    active_logger.info(
        "job=%s job_id=%s target_date=%s status=processing action=job_started",
        JOB_NAME,
        job_id,
        date_iso,
    )

    # 4. Ejecutar exportación CSV (backup) + subproceso del pipeline garantizando salida limpia
    try:
        csv_path, exported_rows, was_exported = export_telemetry_events_to_csv(
            resolved_date,
            raw_dir=raw_dir,
            engine=active_engine,
            logger=active_logger,
        )

        if pipeline_runner is not None:
            pipeline_runner(resolved_date)
        else:
            run_pipeline_subprocess(resolved_date, logger=active_logger)

        completed_row = mark_job_completed(job_id, engine=active_engine)
        active_logger.info(
            "job=%s job_id=%s target_date=%s status=completed csv_exported=%s rows_exported=%d csv_path=%s",
            JOB_NAME,
            job_id,
            date_iso,
            was_exported,
            exported_rows,
            csv_path,
        )
        return {
            "outcome": "completed",
            "job_name": JOB_NAME,
            "target_date": date_iso,
            "job_id": job_id,
            "csv_path": str(csv_path),
            "rows_exported": exported_rows,
            "was_exported": was_exported,
            "job_run": completed_row,
        }
    except Exception as exc:
        mark_job_failed(job_id, str(exc), engine=active_engine)
        active_logger.error(
            "job=%s job_id=%s target_date=%s status=failed error=%s",
            JOB_NAME,
            job_id,
            date_iso,
            str(exc),
        )
        raise
    finally:
        # Red de seguridad absoluta: ningún registro puede quedar zombi en `processing`
        latest_state = get_job_run(job_id, engine=active_engine)
        if latest_state is not None and latest_state["status"] == "processing":
            mark_job_failed(
                job_id,
                "Ejecución interrumpida abruptamente antes de completar.",
                engine=active_engine,
            )
            active_logger.error(
                "job=%s job_id=%s target_date=%s status=failed error=interrupted_while_processing",
                JOB_NAME,
                job_id,
                date_iso,
            )


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ejecuta el proceso nocturno de exportación de telemetría y disparo del pipeline."
    )
    parser.add_argument(
        "--target-date",
        type=str,
        default=None,
        help="Sobrescribe TARGET_DATE (YYYY-MM-DD). Por defecto usa env TARGET_DATE o ayer en UTC.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)
    logger = configure_nightly_logger()

    try:
        resolved_date = resolve_target_date(args.target_date)
    except ValueError as exc:
        logger.error(
            "job=%s target_date=%s status=failed error=%s",
            JOB_NAME,
            args.target_date or os.environ.get("TARGET_DATE", "invalid"),
            str(exc),
        )
        return 1

    try:
        result = run_nightly_export(target_date=resolved_date, logger=logger)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
