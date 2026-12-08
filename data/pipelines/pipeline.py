"""Pipeline resiliente de desempeño de negocio de TrackFlow (`data/pipelines/pipeline.py`).

Orquesta con Prefect 3 el flujo ETL semanal que lee en modo estrictamente solo lectura desde
`public.telemetry_events`, calcula los 4 KPIs oficiales de negocio definidos en `trackflow-BRIEFING.md`
y persiste de forma idempotente en `reporting.weekly_warehouse_client_performance` junto con la
trazabilidad auditable en `reporting.pipeline_runs` y logs estructurados en `data/eval/`.

Comandos de ejecución directa desde CLI (raíz del monorepo):
    python data/pipelines/pipeline.py
    python data/pipelines/pipeline.py --week-start 2026-11-30
    python data/pipelines/pipeline.py --backfill-start 2026-11-23 --backfill-end 2026-11-30

Frecuencia prevista en producción:
    Semanal — todos los lunes a las 06:00 UTC (`0 6 * * 1`) sobre la ventana de recálculo móvil
    de semanas ISO cerradas, además de disparos manuales bajo demanda vía `POST /reporting/pipeline-runs`.

Regla de frontera arquitectónica:
    Este módulo NO importa nada desde `services/`; `services/reporting/` importa flows y funciones
    de consulta desde aquí. `public.telemetry_events` y `services/telemetry/analysis.py` permanecen intactos.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
from typing import Any, Iterator
import uuid

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def _configure_prefect_local_environment() -> None:
    """Garantiza que el servidor efímero local de Prefect no pase por proxies HTTP externos."""
    for env_key in ("NO_PROXY", "no_proxy"):
        existing = os.environ.get(env_key, "")
        tokens = [item.strip() for item in existing.split(",") if item.strip()]
        for loopback in ("127.0.0.1", "localhost"):
            if loopback not in tokens:
                tokens.append(loopback)
        os.environ[env_key] = ",".join(tokens)

    os.environ.setdefault("PREFECT_SERVER_EPHEMERAL_STARTUP_TIMEOUT_SECONDS", "60")
    default_home = Path.home() / ".prefect"
    if "PREFECT_HOME" not in os.environ:
        try:
            default_home.mkdir(parents=True, exist_ok=True)
        except OSError:
            fallback_home = _REPO_ROOT / ".prefect"
            fallback_home.mkdir(parents=True, exist_ok=True)
            os.environ["PREFECT_HOME"] = str(fallback_home)


_configure_prefect_local_environment()

from dotenv import load_dotenv  # noqa: E402
from prefect import flow, get_run_logger, task  # noqa: E402
from prefect.blocks.system import Secret  # noqa: E402
from prefect.context import TaskRunContext  # noqa: E402
from sqlalchemy import create_engine, event, text  # noqa: E402
from sqlalchemy.engine import Engine  # noqa: E402

from data.process.warehouse_client_kpis import (  # noqa: E402
    MANDATORY_KPI_EVENT_TYPES,
    VALID_WAREHOUSES,
    compute_iso_monday_utc,
    transform_events_to_weekly_kpis,
)

load_dotenv(_REPO_ROOT / ".env", override=False)

PIPELINE_NAME = "weekly_warehouse_client_performance"
SCHEDULE_CRON_UTC = "0 6 * * 1"
STALE_LOCK_TIMEOUT_MINUTES = 30

RAW_DIR = _REPO_ROOT / "data" / "raw"
STAGING_DIR = _REPO_ROOT / "data" / "process" / "staging"
EVAL_DIR = _REPO_ROOT / "data" / "eval"
STRUCTURED_RUN_LOG_PATH = EVAL_DIR / "pipeline_runs_audit.jsonl"
MIGRATION_SQL_PATH = (
    _REPO_ROOT / "services" / "migrations" / "002_create_reporting_schema.sql"
)

logger = logging.getLogger("trackflow.pipeline.business_performance")

_DEFAULT_ENGINE: Engine | None = None
_ENGINE_OVERRIDE: Engine | None = None


class PipelineWindowLockedError(RuntimeError):
    """Indica que ya existe una corrida activa (`RUNNING`) para la misma ventana semanal."""

    def __init__(self, active_run_id: str, target_week_start: str) -> None:
        super().__init__(
            f"Ya existe una corrida en ejecución ({active_run_id}) para la semana {target_week_start}."
        )
        self.active_run_id = active_run_id
        self.target_week_start = target_week_start


def _normalize_pg_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if cleaned.startswith("postgres://"):
        return "postgresql+psycopg2://" + cleaned[len("postgres://") :]
    if cleaned.startswith("postgresql://"):
        return "postgresql+psycopg2://" + cleaned[len("postgresql://") :]
    return cleaned


def _resolve_configured_database_url() -> str | None:
    """Resuelve DATABASE_URL desde entorno o Prefect Secret Block `trackflow-supabase-database-url`."""
    explicit_reporting = _normalize_pg_url(os.getenv("REPORTING_DATABASE_URL"))
    if explicit_reporting:
        return explicit_reporting

    env_db_url = _normalize_pg_url(os.getenv("DATABASE_URL"))
    if env_db_url:
        return env_db_url

    try:
        secret_block = Secret.load("trackflow-supabase-database-url")
        secret_val = _normalize_pg_url(secret_block.get())
        if secret_val:
            return secret_val
    except Exception:
        pass

    return None


def _attach_sqlite_reporting_schema(sqlite_engine: Engine, reporting_db_target: str) -> None:
    """Adjunta el esquema `reporting` en motores SQLite locales o de test para mantener el mismo SQL calificado."""

    def _on_connect(dbapi_conn: Any, _conn_record: Any) -> None:
        cursor = dbapi_conn.cursor()
        try:
            existing = {row[1] for row in cursor.execute("PRAGMA database_list").fetchall()}
            if "reporting" not in existing:
                cursor.execute(f"ATTACH DATABASE '{reporting_db_target}' AS reporting")
        finally:
            cursor.close()

    event.listen(sqlite_engine, "connect", _on_connect)
    with sqlite_engine.connect() as conn:
        existing = {
            row[1] for row in conn.exec_driver_sql("PRAGMA database_list").fetchall()
        }
        if "reporting" not in existing:
            conn.exec_driver_sql(f"ATTACH DATABASE '{reporting_db_target}' AS reporting")


def get_reporting_engine(engine: Engine | None = None) -> Engine:
    """Devuelve el motor SQLAlchemy activo (override de test -> PostgreSQL Supabase -> fallback SQLite local)."""
    global _DEFAULT_ENGINE
    if engine is not None:
        return engine
    if _ENGINE_OVERRIDE is not None:
        return _ENGINE_OVERRIDE
    if _DEFAULT_ENGINE is not None:
        return _DEFAULT_ENGINE

    db_url = _resolve_configured_database_url()
    if db_url is not None:
        _DEFAULT_ENGINE = create_engine(db_url, pool_pre_ping=True)
        return _DEFAULT_ENGINE

    RAW_DIR.mkdir(parents=True, exist_ok=True)
    main_sqlite = os.getenv(
        "TELEMETRY_DB_PATH", str(RAW_DIR / "telemetry_local.sqlite")
    )
    reporting_sqlite = os.getenv(
        "REPORTING_SQLITE_PATH", str(RAW_DIR / "reporting_local.sqlite")
    )
    sqlite_engine = create_engine(
        f"sqlite:///{main_sqlite}",
        connect_args={"check_same_thread": False},
    )
    _attach_sqlite_reporting_schema(sqlite_engine, reporting_sqlite)
    _DEFAULT_ENGINE = sqlite_engine
    return _DEFAULT_ENGINE


@contextmanager
def use_reporting_engine(engine: Engine) -> Iterator[Engine]:
    """Context manager para inyectar un motor aislado (ej. SQLite en memoria) durante tests."""
    global _ENGINE_OVERRIDE
    previous = _ENGINE_OVERRIDE
    _ENGINE_OVERRIDE = engine
    try:
        ensure_reporting_schema(engine)
        yield engine
    finally:
        _ENGINE_OVERRIDE = previous


def ensure_reporting_schema(engine: Engine | None = None) -> None:
    """Asegura de forma idempotente el esquema `reporting` y sus tablas de KPIs y auditoría."""
    active_engine = get_reporting_engine(engine)
    if active_engine.dialect.name == "postgresql":
        ddl_sql = MIGRATION_SQL_PATH.read_text(encoding="utf-8")
        with active_engine.begin() as conn:
            conn.execute(text(ddl_sql))
        return

    # Soporte compatible con SQLite para pruebas locales aisladas sin acceso a red
    _attach_sqlite_reporting_schema(active_engine, ":memory:")
    with active_engine.begin() as conn:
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
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS reporting.weekly_warehouse_client_performance (
                id TEXT PRIMARY KEY,
                warehouse TEXT NOT NULL CHECK (warehouse IN ('los_angeles', 'zaragoza')),
                client_id TEXT NOT NULL,
                week_start TEXT NOT NULL,
                inbound_units_count INTEGER NOT NULL DEFAULT 0,
                outbound_orders_count INTEGER NOT NULL DEFAULT 0,
                stockout_events_count INTEGER NOT NULL DEFAULT 0,
                discrepancy_events_count INTEGER NOT NULL DEFAULT 0,
                discrepancy_rate NUMERIC NOT NULL DEFAULT 0,
                computed_at TEXT NOT NULL,
                UNIQUE (warehouse, client_id, week_start)
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS reporting.pipeline_runs (
                run_id TEXT PRIMARY KEY,
                pipeline_name TEXT NOT NULL DEFAULT 'weekly_warehouse_client_performance',
                target_week_start TEXT NOT NULL,
                window_start_utc TEXT NOT NULL,
                window_end_utc TEXT NOT NULL,
                started_at TEXT NOT NULL,
                finished_at TEXT NULL,
                status TEXT NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED', 'SKIPPED_LOCKED')),
                current_phase TEXT NOT NULL DEFAULT 'initializing',
                records_extracted INTEGER NOT NULL DEFAULT 0,
                records_deduplicated INTEGER NOT NULL DEFAULT 0,
                rows_upserted INTEGER NOT NULL DEFAULT 0,
                triggered_by TEXT NOT NULL DEFAULT 'scheduled_cron',
                error_detail TEXT NULL
            )
            """
        )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _to_iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, date):
        return value.isoformat()
    raw = str(value).strip()
    if not raw:
        return None
    try:
        cleaned = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        parsed = datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def _parse_week_start_input(week_start: date | str | None) -> date | None:
    if week_start is None:
        return None
    if isinstance(week_start, datetime):
        return compute_iso_monday_utc(week_start.astimezone(timezone.utc).date())
    if isinstance(week_start, date):
        return compute_iso_monday_utc(week_start)
    cleaned = week_start.strip()
    if not cleaned:
        return None
    parsed_date = date.fromisoformat(cleaned[:10])
    return compute_iso_monday_utc(parsed_date)


def resolve_target_week_start(
    week_start: date | str | None = None,
    *,
    engine: Engine | None = None,
) -> date:
    """Resuelve el lunes ISO objetivo (por defecto la última semana cerrada con actividad o W-1 UTC)."""
    explicit = _parse_week_start_input(week_start)
    if explicit is not None:
        return explicit

    current_monday = compute_iso_monday_utc(_utc_now().date())
    last_closed_monday = current_monday - timedelta(days=7)

    active_engine = get_reporting_engine(engine)
    ensure_reporting_schema(active_engine)

    w_start = datetime.combine(last_closed_monday, datetime.min.time(), tzinfo=timezone.utc)
    w_end = w_start + timedelta(days=7)
    is_pg = active_engine.dialect.name == "postgresql"
    placeholders = ", ".join(f":ev_{idx}" for idx in range(len(MANDATORY_KPI_EVENT_TYPES)))
    ev_params = {f"ev_{idx}": ev for idx, ev in enumerate(MANDATORY_KPI_EVENT_TYPES)}

    with active_engine.connect() as conn:
        count_row = conn.execute(
            text(
                f"""
                SELECT COUNT(*) FROM telemetry_events
                WHERE event_type IN ({placeholders})
                  AND timestamp >= :w_start
                  AND timestamp < :w_end
                """
            ),
            {
                **ev_params,
                "w_start": w_start if is_pg else _to_iso_utc(w_start),
                "w_end": w_end if is_pg else _to_iso_utc(w_end),
            },
        ).scalar()

        if count_row and int(count_row) > 0:
            return last_closed_monday

        latest_ts = conn.execute(
            text(
                f"""
                SELECT MAX(timestamp) FROM telemetry_events
                WHERE event_type IN ({placeholders})
                """
            ),
            ev_params,
        ).scalar()

    if latest_ts is not None:
        iso_latest = _to_iso_utc(latest_ts)
        if iso_latest:
            latest_dt = datetime.fromisoformat(iso_latest.replace("Z", "+00:00"))
            return compute_iso_monday_utc(latest_dt.date())

    return last_closed_monday


def _append_structured_run_log(record: dict[str, Any]) -> None:
    """Persiste una línea JSON estructurada con los metadatos de auditoría de la corrida en `data/eval/`."""
    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    log_entry = {
        "run_id": record.get("run_id"),
        "pipeline_name": record.get("pipeline_name", PIPELINE_NAME),
        "target_week_start": record.get("target_week_start"),
        "started_at": record.get("started_at"),
        "finished_at": record.get("finished_at"),
        "records_processed": record.get("records_extracted", 0),
        "records_extracted": record.get("records_extracted", 0),
        "records_deduplicated": record.get("records_deduplicated", 0),
        "rows_upserted": record.get("rows_upserted", 0),
        "status": record.get("status"),
        "current_phase": record.get("current_phase"),
        "triggered_by": record.get("triggered_by"),
        "errors": record.get("error_detail"),
    }
    with STRUCTURED_RUN_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(log_entry, ensure_ascii=False) + "\n")


def _serialize_error_detail(error_detail: dict[str, Any] | None) -> str | None:
    if error_detail is None:
        return None
    return json.dumps(error_detail, ensure_ascii=False)


def _deserialize_error_detail(raw_val: Any) -> dict[str, Any] | None:
    if raw_val is None:
        return None
    if isinstance(raw_val, dict):
        return raw_val
    if isinstance(raw_val, str) and raw_val.strip():
        try:
            parsed = json.loads(raw_val)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {"message": raw_val}
    return None


def _update_pipeline_run_audit(
    run_id: str,
    *,
    status: str | None = None,
    current_phase: str | None = None,
    finished_at: datetime | None = None,
    records_extracted: int | None = None,
    records_deduplicated: int | None = None,
    rows_upserted: int | None = None,
    error_detail: dict[str, Any] | None = None,
    engine: Engine | None = None,
) -> None:
    """Actualiza el checkpoint o estado final de una corrida en `reporting.pipeline_runs`."""
    active_engine = get_reporting_engine(engine)
    is_pg = active_engine.dialect.name == "postgresql"

    assignments: list[str] = []
    params: dict[str, Any] = {"run_id": run_id}

    if status is not None:
        assignments.append("status = :status")
        params["status"] = status
    if current_phase is not None:
        assignments.append("current_phase = :current_phase")
        params["current_phase"] = current_phase
    if finished_at is not None:
        assignments.append("finished_at = :finished_at")
        params["finished_at"] = finished_at if is_pg else _to_iso_utc(finished_at)
    if records_extracted is not None:
        assignments.append("records_extracted = :records_extracted")
        params["records_extracted"] = int(records_extracted)
    if records_deduplicated is not None:
        assignments.append("records_deduplicated = :records_deduplicated")
        params["records_deduplicated"] = int(records_deduplicated)
    if rows_upserted is not None:
        assignments.append("rows_upserted = :rows_upserted")
        params["rows_upserted"] = int(rows_upserted)
    if error_detail is not None:
        if is_pg:
            assignments.append("error_detail = CAST(:error_detail AS jsonb)")
        else:
            assignments.append("error_detail = :error_detail")
        params["error_detail"] = _serialize_error_detail(error_detail)

    if not assignments:
        return

    sql = f"UPDATE reporting.pipeline_runs SET {', '.join(assignments)} WHERE run_id = :run_id"
    with active_engine.begin() as conn:
        conn.execute(text(sql), params)


# ---------------------------------------------------------------------------
# Clave de caché determinista para la tarea de transformación costosa
# ---------------------------------------------------------------------------
# Explicación de la política de caché (`cache_key_fn` + `cache_expiration`):
# - Qué define la clave de caché: `weekly_transform_cache_key_fn` calcula un hash SHA-256
#   sobre el lunes ISO objetivo (`week_start_iso`) y la representación JSON canónica de la
#   lista de eventos extraídos (`raw_events` ordenados por `id` y `timestamp`). Si el conjunto
#   de eventos de esa semana no ha cambiado, la clave coincide exactamente; si ingresa un
#   evento tardío nuevo en `telemetry_events`, el hash cambia e invalida la caché de inmediato.
# - Cuánto tiempo es válida: `timedelta(hours=1)` (1 hora), cumpliendo el requisito operativo
#   de que si la task ya corrió exitosamente en la última hora sobre los mismos datos, Prefect
#   reutilice el resultado sin repetir la agregación en Pandas.
def weekly_transform_cache_key_fn(
    _context: TaskRunContext,
    parameters: dict[str, Any],
) -> str:
    """Construye la clave SHA-256 determinista para cachear la transformación semanal por 1 hora."""
    week_start_iso = str(parameters.get("week_start_iso", ""))
    raw_events = parameters.get("raw_events") or []
    canonical_payload = json.dumps(
        {
            "week_start_iso": week_start_iso,
            "raw_events": raw_events,
        },
        sort_keys=True,
        default=str,
    )
    digest = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()
    return f"weekly_kpis_transform_v1_{week_start_iso}_{digest}"


# ---------------------------------------------------------------------------
# Tasks de Prefect (Fases 1, 2 y 3)
# ---------------------------------------------------------------------------

# Justificación de reintentos (`retries=2, retry_delay_seconds=5`):
# Toca la base de datos externa (Supabase PostgreSQL Transaction Pooler) para adquirir el lock
# de ventana e inicializar la auditoría. 2 reintentos con 5 s de espera absorben microcortes
# de conexión TLS o saturación momentánea del pooler sin bloquear disparos manuales más de 10 s.
@task(
    name="acquire_run_lock_and_init_audit_task",
    retries=2,
    retry_delay_seconds=5,
)
def acquire_run_lock_and_init_audit_task(
    week_start_iso: str,
    triggered_by: str,
) -> dict[str, Any]:
    """Verifica concurrencia por ventana semanal, recupera locks huérfanos >30m e inicia `reporting.pipeline_runs`."""
    active_engine = get_reporting_engine()
    ensure_reporting_schema(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"

    target_monday = date.fromisoformat(week_start_iso)
    window_start = datetime.combine(
        target_monday, datetime.min.time(), tzinfo=timezone.utc
    )
    window_end = window_start + timedelta(days=7)
    now_utc = _utc_now()
    stale_cutoff = now_utc - timedelta(minutes=STALE_LOCK_TIMEOUT_MINUTES)

    run_id = str(uuid.uuid4())

    with active_engine.begin() as conn:
        active_rows = conn.execute(
            text(
                """
                SELECT run_id, started_at
                FROM reporting.pipeline_runs
                WHERE pipeline_name = :pipeline_name
                  AND target_week_start = :target_week_start
                  AND status = 'RUNNING'
                ORDER BY started_at DESC
                """
            ),
            {
                "pipeline_name": PIPELINE_NAME,
                "target_week_start": target_monday if is_pg else week_start_iso,
            },
        ).fetchall()

        for existing_run_id, existing_started_at in active_rows:
            started_iso = _to_iso_utc(existing_started_at)
            started_dt = (
                datetime.fromisoformat(started_iso.replace("Z", "+00:00"))
                if started_iso
                else now_utc
            )
            if started_dt < stale_cutoff:
                stale_err = _serialize_error_detail(
                    {
                        "phase": "lock_recovery",
                        "reason": "stale_run_timeout_recovered",
                        "timeout_minutes": STALE_LOCK_TIMEOUT_MINUTES,
                    }
                )
                err_expr = (
                    "CAST(:err AS jsonb)" if is_pg else ":err"
                )
                conn.execute(
                    text(
                        f"""
                        UPDATE reporting.pipeline_runs
                        SET status = 'FAILED',
                            current_phase = 'stale_recovered',
                            finished_at = :finished_at,
                            error_detail = {err_expr}
                        WHERE run_id = :stale_id
                        """
                    ),
                    {
                        "finished_at": now_utc if is_pg else _to_iso_utc(now_utc),
                        "err": stale_err,
                        "stale_id": str(existing_run_id),
                    },
                )
            else:
                # Registrar intento omitido por lock activo sin competir por escribir en destino
                skipped_err = _serialize_error_detail(
                    {
                        "phase": "initializing",
                        "reason": "window_already_running",
                        "active_run_id": str(existing_run_id),
                    }
                )
                err_expr = "CAST(:error_detail AS jsonb)" if is_pg else ":error_detail"
                conn.execute(
                    text(
                        f"""
                        INSERT INTO reporting.pipeline_runs (
                            run_id, pipeline_name, target_week_start,
                            window_start_utc, window_end_utc, started_at, finished_at,
                            status, current_phase, records_extracted, records_deduplicated,
                            rows_upserted, triggered_by, error_detail
                        ) VALUES (
                            :run_id, :pipeline_name, :target_week_start,
                            :window_start_utc, :window_end_utc, :started_at, :finished_at,
                            'SKIPPED_LOCKED', 'locked', 0, 0, 0, :triggered_by, {err_expr}
                        )
                        """
                    ),
                    {
                        "run_id": run_id,
                        "pipeline_name": PIPELINE_NAME,
                        "target_week_start": target_monday if is_pg else week_start_iso,
                        "window_start_utc": window_start if is_pg else _to_iso_utc(window_start),
                        "window_end_utc": window_end if is_pg else _to_iso_utc(window_end),
                        "started_at": now_utc if is_pg else _to_iso_utc(now_utc),
                        "finished_at": now_utc if is_pg else _to_iso_utc(now_utc),
                        "triggered_by": triggered_by,
                        "error_detail": skipped_err,
                    },
                )
                return {
                    "locked": True,
                    "run_id": run_id,
                    "active_run_id": str(existing_run_id),
                    "target_week_start": week_start_iso,
                    "window_start_utc": _to_iso_utc(window_start),
                    "window_end_utc": _to_iso_utc(window_end),
                    "started_at": _to_iso_utc(now_utc),
                    "finished_at": _to_iso_utc(now_utc),
                    "status": "SKIPPED_LOCKED",
                    "triggered_by": triggered_by,
                }

        conn.execute(
            text(
                """
                INSERT INTO reporting.pipeline_runs (
                    run_id, pipeline_name, target_week_start,
                    window_start_utc, window_end_utc, started_at,
                    status, current_phase, records_extracted, records_deduplicated,
                    rows_upserted, triggered_by
                ) VALUES (
                    :run_id, :pipeline_name, :target_week_start,
                    :window_start_utc, :window_end_utc, :started_at,
                    'RUNNING', 'extracting', 0, 0, 0, :triggered_by
                )
                """
            ),
            {
                "run_id": run_id,
                "pipeline_name": PIPELINE_NAME,
                "target_week_start": target_monday if is_pg else week_start_iso,
                "window_start_utc": window_start if is_pg else _to_iso_utc(window_start),
                "window_end_utc": window_end if is_pg else _to_iso_utc(window_end),
                "started_at": now_utc if is_pg else _to_iso_utc(now_utc),
                "triggered_by": triggered_by,
            },
        )

    return {
        "locked": False,
        "run_id": run_id,
        "active_run_id": None,
        "target_week_start": week_start_iso,
        "window_start_utc": _to_iso_utc(window_start),
        "window_end_utc": _to_iso_utc(window_end),
        "started_at": _to_iso_utc(now_utc),
        "triggered_by": triggered_by,
    }


# Justificación de reintentos (`retries=3, retry_delay_seconds=[5, 15, 45]`):
# La extracción lee de `public.telemetry_events` en Supabase PostgreSQL a través de red.
# 3 reintentos con espera progresiva (5 s, 15 s y 45 s; presupuesto total de 65 s) absorben
# caídas transitorias de red, reconexiones del pooler o picos de lectura del lunes a las 06:00 UTC
# sin saturar la base de datos con reintentos inmediatos.
@task(
    name="extract_mandatory_telemetry_events_task",
    retries=3,
    retry_delay_seconds=[5, 15, 45],
)
def extract_mandatory_telemetry_events_task(
    run_id: str,
    week_start_iso: str,
    window_start_utc: str,
    window_end_utc: str,
) -> list[dict[str, Any]]:
    """Extrae en modo estrictamente solo lectura las 4 métricas obligatorias desde `telemetry_events`."""
    active_engine = get_reporting_engine()
    is_pg = active_engine.dialect.name == "postgresql"

    win_start_dt = datetime.fromisoformat(window_start_utc.replace("Z", "+00:00"))
    win_end_dt = datetime.fromisoformat(window_end_utc.replace("Z", "+00:00"))

    placeholders = ", ".join(f":ev_{idx}" for idx in range(len(MANDATORY_KPI_EVENT_TYPES)))
    params: dict[str, Any] = {
        f"ev_{idx}": ev for idx, ev in enumerate(MANDATORY_KPI_EVENT_TYPES)
    }
    params["window_start_utc"] = win_start_dt if is_pg else window_start_utc
    params["window_end_utc"] = win_end_dt if is_pg else window_end_utc

    query = text(
        f"""
        SELECT id, timestamp, event_type, value, tags
        FROM telemetry_events
        WHERE event_type IN ({placeholders})
          AND timestamp >= :window_start_utc
          AND timestamp < :window_end_utc
        ORDER BY timestamp ASC, id ASC
        """
    )

    with active_engine.connect() as conn:
        rows = conn.execute(query, params).mappings().all()

    extracted: list[dict[str, Any]] = []
    for row in rows:
        raw_val = row["value"]
        numeric_val: float | None
        if isinstance(raw_val, Decimal):
            numeric_val = float(raw_val)
        elif isinstance(raw_val, (int, float)) and not isinstance(raw_val, bool):
            numeric_val = float(raw_val)
        else:
            numeric_val = None

        raw_tags = row["tags"]
        if isinstance(raw_tags, str) and raw_tags.strip():
            try:
                tags_obj = json.loads(raw_tags)
            except ValueError:
                tags_obj = {}
        elif isinstance(raw_tags, dict):
            tags_obj = raw_tags
        else:
            tags_obj = {}

        extracted.append(
            {
                "id": str(row["id"]),
                "timestamp": _to_iso_utc(row["timestamp"]),
                "event_type": str(row["event_type"]),
                "value": numeric_val,
                "tags": tags_obj,
            }
        )

    # Persistir snapshot crudo intermedio en `data/raw/` para trazabilidad y depuración
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    raw_snapshot_path = RAW_DIR / f"telemetry_events_{week_start_iso}.json"
    raw_snapshot_path.write_text(
        json.dumps(extracted, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )

    _update_pipeline_run_audit(
        run_id,
        current_phase="transforming",
        records_extracted=len(extracted),
        engine=active_engine,
    )
    return extracted


# Explicación de caché en la transformación (`cache_key_fn` + `cache_expiration`):
# `weekly_transform_cache_key_fn` genera una firma SHA-256 determinista combinando `week_start_iso`
# y el contenido serializado de `raw_events`, con una expiración de 1 hora (`timedelta(hours=1)`).
# Así evitamos recalcular agregaciones en Pandas si el pipeline se re-ejecuta dentro de la misma hora
# sobre idénticos datos de entrada, pero recalculamos automáticamente si llegan nuevos eventos.
@task(
    name="transform_weekly_warehouse_client_kpis_task",
    cache_key_fn=weekly_transform_cache_key_fn,
    cache_expiration=timedelta(hours=1),
    persist_result=True,
    result_serializer="json",
)
def transform_weekly_warehouse_client_kpis_task(
    week_start_iso: str,
    raw_events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Ejecuta la transformación pura en Pandas y persiste el artefacto intermedio en `data/process/staging/`."""
    target_monday = date.fromisoformat(week_start_iso)
    result = transform_events_to_weekly_kpis(
        raw_events,
        target_week_start=target_monday,
    )

    STAGING_DIR.mkdir(parents=True, exist_ok=True)
    staging_path = STAGING_DIR / f"weekly_kpis_{week_start_iso}.json"
    staging_payload = {
        "week_start": week_start_iso,
        "records_input": result.records_input,
        "records_deduplicated": result.records_deduplicated,
        "records_rejected_quality": result.records_rejected_quality,
        "records_valid": result.records_valid,
        "kpi_rows": result.kpi_rows,
    }
    staging_path.write_text(
        json.dumps(staging_payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        **staging_payload,
        "staging_artifact_path": str(staging_path),
    }


# Justificación de reintentos (`retries=2, retry_delay_seconds=10`):
# La fase de carga abre una transacción de escritura sobre `reporting.weekly_warehouse_client_performance`.
# 2 reintentos espaciados 10 s recuperan desconexiones transitorias del pooler de PostgreSQL o locks
# breves de fila. Es completamente seguro reintentar porque el `UPSERT` apoyado en
# `UNIQUE (warehouse, client_id, week_start)` es 100 % idempotente y transaccional.
@task(
    name="upsert_weekly_performance_and_finalize_run_task",
    retries=2,
    retry_delay_seconds=10,
)
def upsert_weekly_performance_and_finalize_run_task(
    run_id: str,
    week_start_iso: str,
    transformation_payload: dict[str, Any],
) -> dict[str, Any]:
    """Ejecuta el bulk UPSERT idempotente en `reporting.weekly_warehouse_client_performance`."""
    active_engine = get_reporting_engine()
    is_pg = active_engine.dialect.name == "postgresql"
    target_monday = date.fromisoformat(week_start_iso)
    computed_now = _utc_now()

    kpi_rows: list[dict[str, Any]] = list(transformation_payload.get("kpi_rows") or [])
    records_extracted = int(transformation_payload.get("records_input", 0))
    records_deduplicated = int(transformation_payload.get("records_deduplicated", 0))

    _update_pipeline_run_audit(
        run_id,
        current_phase="loading",
        records_extracted=records_extracted,
        records_deduplicated=records_deduplicated,
        engine=active_engine,
    )

    upsert_sql = text(
        """
        INSERT INTO reporting.weekly_warehouse_client_performance (
            id, warehouse, client_id, week_start,
            inbound_units_count, outbound_orders_count,
            stockout_events_count, discrepancy_events_count,
            discrepancy_rate, computed_at
        ) VALUES (
            :id, :warehouse, :client_id, :week_start,
            :inbound_units_count, :outbound_orders_count,
            :stockout_events_count, :discrepancy_events_count,
            :discrepancy_rate, :computed_at
        )
        ON CONFLICT (warehouse, client_id, week_start)
        DO UPDATE SET
            inbound_units_count      = EXCLUDED.inbound_units_count,
            outbound_orders_count    = EXCLUDED.outbound_orders_count,
            stockout_events_count    = EXCLUDED.stockout_events_count,
            discrepancy_events_count = EXCLUDED.discrepancy_events_count,
            discrepancy_rate         = EXCLUDED.discrepancy_rate,
            computed_at              = EXCLUDED.computed_at
        """
    )

    with active_engine.begin() as conn:
        # Reconciliar posibles tuplas huérfanas de esa misma semana que ya no existan en el recálculo limpio
        if not kpi_rows:
            conn.execute(
                text(
                    "DELETE FROM reporting.weekly_warehouse_client_performance WHERE week_start = :week_start"
                ),
                {"week_start": target_monday if is_pg else week_start_iso},
            )
        else:
            existing_pairs = conn.execute(
                text(
                    """
                    SELECT warehouse, client_id
                    FROM reporting.weekly_warehouse_client_performance
                    WHERE week_start = :week_start
                    """
                ),
                {"week_start": target_monday if is_pg else week_start_iso},
            ).fetchall()
            valid_pairs = {(r["warehouse"], r["client_id"]) for r in kpi_rows}
            for ex_wh, ex_client in existing_pairs:
                if (str(ex_wh), str(ex_client)) not in valid_pairs:
                    conn.execute(
                        text(
                            """
                            DELETE FROM reporting.weekly_warehouse_client_performance
                            WHERE week_start = :week_start
                              AND warehouse = :warehouse
                              AND client_id = :client_id
                            """
                        ),
                        {
                            "week_start": target_monday if is_pg else week_start_iso,
                            "warehouse": str(ex_wh),
                            "client_id": str(ex_client),
                        },
                    )

            params_batch = [
                {
                    "id": uuid.uuid4() if is_pg else str(uuid.uuid4()),
                    "warehouse": str(row["warehouse"]),
                    "client_id": str(row["client_id"]),
                    "week_start": target_monday if is_pg else week_start_iso,
                    "inbound_units_count": int(row["inbound_units_count"]),
                    "outbound_orders_count": int(row["outbound_orders_count"]),
                    "stockout_events_count": int(row["stockout_events_count"]),
                    "discrepancy_events_count": int(row["discrepancy_events_count"]),
                    "discrepancy_rate": Decimal(str(row["discrepancy_rate"]))
                    if is_pg
                    else float(row["discrepancy_rate"]),
                    "computed_at": computed_now if is_pg else _to_iso_utc(computed_now),
                }
                for row in kpi_rows
            ]
            conn.execute(upsert_sql, params_batch)

    return {
        "rows_upserted": len(kpi_rows),
        "computed_at": _to_iso_utc(computed_now),
    }


@task(name="export_pipeline_eval_snapshot_task")
def export_pipeline_eval_snapshot_task(
    run_id: str,
    week_start_iso: str,
    transformation_payload: dict[str, Any],
    rows_upserted: int,
    simulate_failure: bool = False,
) -> dict[str, Any]:
    """Paso opcional / no crítico: genera un snapshot de validación de calidad de KPIs en `data/eval/`."""
    if simulate_failure:
        raise RuntimeError(
            "Fallo simulado en el snapshot opcional de evaluación (data/eval) para prueba de resiliencia."
        )

    kpi_rows: list[dict[str, Any]] = list(transformation_payload.get("kpi_rows") or [])
    seen_grains: set[tuple[str, str]] = set()
    invariant_Checks = {
        "valid_warehouses_only": True,
        "non_negative_counts_and_rates": True,
        "unique_warehouse_client_grain": True,
    }
    for row in kpi_rows:
        wh = str(row.get("warehouse", ""))
        cid = str(row.get("client_id", ""))
        if wh not in VALID_WAREHOUSES or not cid:
            invariant_Checks["valid_warehouses_only"] = False
        if (
            int(row.get("inbound_units_count", 0)) < 0
            or int(row.get("outbound_orders_count", 0)) < 0
            or int(row.get("stockout_events_count", 0)) < 0
            or float(row.get("discrepancy_rate", 0.0)) < 0.0
        ):
            invariant_Checks["non_negative_counts_and_rates"] = False
        grain = (wh, cid)
        if grain in seen_grains:
            invariant_Checks["unique_warehouse_client_grain"] = False
        seen_grains.add(grain)

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    eval_path = EVAL_DIR / f"weekly_kpis_eval_{week_start_iso}.json"
    eval_report = {
        "run_id": run_id,
        "week_start": week_start_iso,
        "evaluated_at": _to_iso_utc(_utc_now()),
        "rows_upserted": rows_upserted,
        "records_input": transformation_payload.get("records_input", 0),
        "records_deduplicated": transformation_payload.get("records_deduplicated", 0),
        "records_rejected_quality": transformation_payload.get(
            "records_rejected_quality", 0
        ),
        "invariants": invariant_Checks,
        "all_invariants_passed": all(invariant_Checks.values()),
    }
    eval_path.write_text(
        json.dumps(eval_report, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "eval_snapshot_path": str(eval_path),
        "all_invariants_passed": eval_report["all_invariants_passed"],
    }


# ---------------------------------------------------------------------------
# Flows de Prefect (Principal + Backfill Multi-Semana)
# ---------------------------------------------------------------------------


@flow(name="run_weekly_warehouse_client_performance_flow")
def run_weekly_warehouse_client_performance_flow(
    week_start: date | str | None = None,
    triggered_by: str = "scheduled_cron",
    simulate_optional_eval_failure: bool = False,
    raise_on_locked: bool = False,
) -> dict[str, Any]:
    """Orquesta extremo a extremo `Extract -> Transform -> Load` + snapshot opcional resiliente."""
    flow_logger = get_run_logger()
    active_engine = get_reporting_engine()
    target_monday = resolve_target_week_start(week_start, engine=active_engine)
    week_start_iso = target_monday.isoformat()

    lock_info = acquire_run_lock_and_init_audit_task(
        week_start_iso=week_start_iso,
        triggered_by=triggered_by,
    )
    run_id = str(lock_info["run_id"])

    if lock_info.get("locked"):
        active_run_id = str(lock_info.get("active_run_id") or "")
        flow_logger.warning(
            "Ventana %s ya tiene una corrida activa (%s); corrida %s marcada como SKIPPED_LOCKED.",
            week_start_iso,
            active_run_id,
            run_id,
        )
        skipped_summary = get_pipeline_run_by_id(run_id, engine=active_engine) or lock_info
        _append_structured_run_log(skipped_summary)
        if raise_on_locked:
            raise PipelineWindowLockedError(active_run_id, week_start_iso)
        return skipped_summary

    current_phase = "extracting"
    try:
        raw_events = extract_mandatory_telemetry_events_task(
            run_id=run_id,
            week_start_iso=week_start_iso,
            window_start_utc=str(lock_info["window_start_utc"]),
            window_end_utc=str(lock_info["window_end_utc"]),
        )

        current_phase = "transforming"
        transformed = transform_weekly_warehouse_client_kpis_task(
            week_start_iso=week_start_iso,
            raw_events=raw_events,
        )
        _update_pipeline_run_audit(
            run_id,
            current_phase="staged",
            records_extracted=int(transformed["records_input"]),
            records_deduplicated=int(transformed["records_deduplicated"]),
            engine=active_engine,
        )

        current_phase = "loading"
        load_result = upsert_weekly_performance_and_finalize_run_task(
            run_id=run_id,
            week_start_iso=week_start_iso,
            transformation_payload=transformed,
        )

        # Paso opcional / no crítico invocado con `return_state=True`:
        # Si la generación del snapshot secundario en `data/eval/` falla, capturamos el State
        # fallido explícitamente sin interrumpir ni revertir el ETL principal ya cargado en `reporting`.
        optional_warning: dict[str, Any] | None = None
        eval_state = export_pipeline_eval_snapshot_task(
            run_id=run_id,
            week_start_iso=week_start_iso,
            transformation_payload=transformed,
            rows_upserted=int(load_result["rows_upserted"]),
            simulate_failure=simulate_optional_eval_failure,
            return_state=True,
        )
        if eval_state.is_failed():
            opt_exc = eval_state.result(raise_on_failure=False)
            flow_logger.warning(
                "Task opcional export_pipeline_eval_snapshot_task falló pero el flow continúa: %s",
                opt_exc,
            )
            optional_warning = {
                "non_critical_warning": True,
                "optional_task": "export_pipeline_eval_snapshot_task",
                "exception_type": type(opt_exc).__name__ if opt_exc else "TaskFailed",
                "message": str(opt_exc),
            }

        finished_now = _utc_now()
        _update_pipeline_run_audit(
            run_id,
            status="COMPLETED",
            current_phase="completed",
            finished_at=finished_now,
            records_extracted=int(transformed["records_input"]),
            records_deduplicated=int(transformed["records_deduplicated"]),
            rows_upserted=int(load_result["rows_upserted"]),
            error_detail=optional_warning,
            engine=active_engine,
        )

        completed_summary = get_pipeline_run_by_id(run_id, engine=active_engine)
        assert completed_summary is not None
        _append_structured_run_log(completed_summary)
        flow_logger.info(
            "Pipeline COMPLETED para week_start=%s | extracted=%d | deduplicated=%d | upserted=%d",
            week_start_iso,
            completed_summary["records_extracted"],
            completed_summary["records_deduplicated"],
            completed_summary["rows_upserted"],
        )
        return completed_summary

    except Exception as exc:
        finished_now = _utc_now()
        err_payload = {
            "phase": current_phase,
            "exception_type": type(exc).__name__,
            "message": str(exc),
        }
        _update_pipeline_run_audit(
            run_id,
            status="FAILED",
            current_phase=current_phase,
            finished_at=finished_now,
            error_detail=err_payload,
            engine=active_engine,
        )
        failed_summary = get_pipeline_run_by_id(run_id, engine=active_engine) or {
            "run_id": run_id,
            "pipeline_name": PIPELINE_NAME,
            "target_week_start": week_start_iso,
            "started_at": lock_info.get("started_at"),
            "finished_at": _to_iso_utc(finished_now),
            "status": "FAILED",
            "current_phase": current_phase,
            "records_extracted": 0,
            "records_deduplicated": 0,
            "rows_upserted": 0,
            "triggered_by": triggered_by,
            "error_detail": err_payload,
        }
        _append_structured_run_log(failed_summary)
        raise


@flow(name="backfill_weekly_warehouse_performance_flow")
def backfill_weekly_warehouse_performance_flow(
    start_week: date | str,
    end_week: date | str,
    triggered_by: str = "backfill_cli",
) -> list[dict[str, Any]]:
    """Reprocesa cronológicamente un rango de semanas ISO invocando el flow semanal."""
    start_monday = _parse_week_start_input(start_week)
    end_monday = _parse_week_start_input(end_week)
    if start_monday is None or end_monday is None:
        raise ValueError("start_week y end_week deben ser fechas ISO válidas (YYYY-MM-DD).")
    if start_monday > end_monday:
        raise ValueError("start_week no puede ser posterior a end_week.")

    summaries: list[dict[str, Any]] = []
    cursor = start_monday
    while cursor <= end_monday:
        summary = run_weekly_warehouse_client_performance_flow(
            week_start=cursor.isoformat(),
            triggered_by=triggered_by,
        )
        summaries.append(summary)
        cursor += timedelta(days=7)
    return summaries


# ---------------------------------------------------------------------------
# Funciones de Lectura para `services/reporting/` (Sin duplicar lógica en services/)
# ---------------------------------------------------------------------------


def _map_pipeline_run_row(row: Any) -> dict[str, Any]:
    return {
        "run_id": str(row["run_id"]),
        "pipeline_name": str(row["pipeline_name"]),
        "target_week_start": str(row["target_week_start"])[:10],
        "window_start_utc": _to_iso_utc(row["window_start_utc"]),
        "window_end_utc": _to_iso_utc(row["window_end_utc"]),
        "started_at": _to_iso_utc(row["started_at"]),
        "finished_at": _to_iso_utc(row["finished_at"]),
        "status": str(row["status"]),
        "current_phase": str(row["current_phase"]),
        "records_extracted": int(row["records_extracted"]),
        "records_deduplicated": int(row["records_deduplicated"]),
        "rows_upserted": int(row["rows_upserted"]),
        "triggered_by": str(row["triggered_by"]),
        "error_detail": _deserialize_error_detail(row["error_detail"]),
    }


def get_pipeline_run_by_id(
    run_id: str,
    *,
    engine: Engine | None = None,
) -> dict[str, Any] | None:
    """Obtiene los metadatos completos de una corrida por `run_id` desde `reporting.pipeline_runs`."""
    active_engine = get_reporting_engine(engine)
    ensure_reporting_schema(active_engine)
    with active_engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                    SELECT run_id, pipeline_name, target_week_start,
                           window_start_utc, window_end_utc, started_at, finished_at,
                           status, current_phase, records_extracted, records_deduplicated,
                           rows_upserted, triggered_by, error_detail
                    FROM reporting.pipeline_runs
                    WHERE run_id = :run_id
                    """
                ),
                {"run_id": run_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return _map_pipeline_run_row(row)


def get_latest_pipeline_run(
    pipeline_name: str = PIPELINE_NAME,
    *,
    engine: Engine | None = None,
) -> dict[str, Any] | None:
    """Devuelve el estado y metadata de la corrida más reciente en `reporting.pipeline_runs`."""
    active_engine = get_reporting_engine(engine)
    ensure_reporting_schema(active_engine)
    with active_engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                    SELECT run_id, pipeline_name, target_week_start,
                           window_start_utc, window_end_utc, started_at, finished_at,
                           status, current_phase, records_extracted, records_deduplicated,
                           rows_upserted, triggered_by, error_detail
                    FROM reporting.pipeline_runs
                    WHERE pipeline_name = :pipeline_name
                    ORDER BY started_at DESC
                    LIMIT 1
                    """
                ),
                {"pipeline_name": pipeline_name},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return _map_pipeline_run_row(row)


def get_weekly_warehouse_client_performance(
    week_start: date | str | None = None,
    *,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Consulta `reporting.weekly_warehouse_client_performance` respetando el contrato de `trackflow-BRIEFING.md`."""
    active_engine = get_reporting_engine(engine)
    ensure_reporting_schema(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"

    normalized_week = _parse_week_start_input(week_start)

    with active_engine.connect() as conn:
        if normalized_week is None:
            latest_week_val = conn.execute(
                text(
                    "SELECT MAX(week_start) FROM reporting.weekly_warehouse_client_performance"
                )
            ).scalar()
            if latest_week_val is not None:
                normalized_week = date.fromisoformat(str(latest_week_val)[:10])
            else:
                default_monday = compute_iso_monday_utc(_utc_now().date()) - timedelta(
                    days=7
                )
                return {
                    "week_start": default_monday.isoformat(),
                    "entries": [],
                }

        week_param = normalized_week if is_pg else normalized_week.isoformat()
        rows = (
            conn.execute(
                text(
                    """
                    SELECT warehouse, client_id,
                           inbound_units_count, outbound_orders_count,
                           stockout_events_count, discrepancy_events_count,
                           discrepancy_rate
                    FROM reporting.weekly_warehouse_client_performance
                    WHERE week_start = :week_start
                    ORDER BY warehouse ASC, client_id ASC
                    """
                ),
                {"week_start": week_param},
            )
            .mappings()
            .all()
        )

    entries = [
        {
            "warehouse": str(row["warehouse"]),
            "client_id": str(row["client_id"]),
            "inbound_units_count": int(row["inbound_units_count"]),
            "outbound_orders_count": int(row["outbound_orders_count"]),
            "stockout_events_count": int(row["stockout_events_count"]),
            "discrepancy_events_count": int(row["discrepancy_events_count"]),
            "discrepancy_rate": round(float(row["discrepancy_rate"]), 6),
        }
        for row in rows
    ]

    return {
        "week_start": normalized_week.isoformat(),
        "entries": entries,
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Ejecuta el Pipeline Resiliente de Desempeño Semanal por Almacén y Cliente de TrackFlow."
        )
    )
    parser.add_argument(
        "--week-start",
        type=str,
        default=None,
        help="Fecha YYYY-MM-DD (se normaliza a su lunes ISO UTC). Por defecto procesa la última semana con datos o W-1.",
    )
    parser.add_argument(
        "--backfill-start",
        type=str,
        default=None,
        help="Inicio YYYY-MM-DD para reprocesamiento multi-semana (requiere --backfill-end).",
    )
    parser.add_argument(
        "--backfill-end",
        type=str,
        default=None,
        help="Fin YYYY-MM-DD para reprocesamiento multi-semana (requiere --backfill-start).",
    )
    parser.add_argument(
        "--triggered-by",
        type=str,
        default="cli_script",
        help="Identificador de auditoría para `reporting.pipeline_runs.triggered_by`.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_cli_parser()
    args = parser.parse_args(argv)

    if args.backfill_start or args.backfill_end:
        if not (args.backfill_start and args.backfill_end):
            parser.error("Debes proporcionar ambos --backfill-start y --backfill-end.")
        results = backfill_weekly_warehouse_performance_flow(
            start_week=args.backfill_start,
            end_week=args.backfill_end,
            triggered_by=args.triggered_by,
        )
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    summary = run_weekly_warehouse_client_performance_flow(
        week_start=args.week_start,
        triggered_by=args.triggered_by,
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
