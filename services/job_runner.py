"""Módulo de control de estado e idempotencia para procesos nocturnos (`services/job_runner.py`).

Gestiona el ciclo de vida canónico de la tabla `public.job_runs`:
    pending -> processing -> completed
                          ↘ failed

Principios arquitectónicos:
- Completamente desacoplado de FastAPI (no importa `fastapi` ni `services.api.main`).
- El distributed lock es el propio estado `status = 'processing'` en `job_runs` (respaldado por el
  índice único parcial `uq_job_runs_processing_lock`), sin tablas ni flags adicionales.
- La idempotencia por día se apoya en `(job_name, target_date)` consultando ejecuciones `completed`.
- Coexiste con `reporting.pipeline_runs` sin duplicar responsabilidades.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import date, datetime, timezone
import os
from pathlib import Path
from typing import Any, Iterator
import uuid

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

_REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_REPO_ROOT / ".env", override=False)

VALID_JOB_STATUSES: frozenset[str] = frozenset(
    {"pending", "processing", "completed", "failed"}
)
MIGRATION_JOB_RUNS_SQL_PATH = (
    _REPO_ROOT / "services" / "migrations" / "003_create_job_runs.sql"
)

_DEFAULT_JOB_ENGINE: Engine | None = None
_JOB_ENGINE_OVERRIDE: Engine | None = None


class JobProcessingLockError(RuntimeError):
    """Se lanza cuando otra instancia ya mantiene `status='processing'` para el mismo `job_name`."""

    def __init__(self, job_name: str) -> None:
        super().__init__(
            f"El job '{job_name}' ya tiene una ejecución activa en estado 'processing'."
        )
        self.job_name = job_name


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


def get_job_engine(engine: Engine | None = None) -> Engine:
    """Devuelve el motor SQLAlchemy para `job_runs` y lectura de `telemetry_events`."""
    global _DEFAULT_JOB_ENGINE
    if engine is not None:
        return engine
    if _JOB_ENGINE_OVERRIDE is not None:
        return _JOB_ENGINE_OVERRIDE
    if _DEFAULT_JOB_ENGINE is not None:
        return _DEFAULT_JOB_ENGINE

    db_url = _normalize_pg_url(os.getenv("DATABASE_URL"))
    if db_url is not None:
        _DEFAULT_JOB_ENGINE = create_engine(db_url, pool_pre_ping=True)
        return _DEFAULT_JOB_ENGINE

    sqlite_path = os.getenv(
        "TELEMETRY_DB_PATH",
        str(_REPO_ROOT / "data" / "raw" / "telemetry_local.sqlite"),
    )
    Path(sqlite_path).parent.mkdir(parents=True, exist_ok=True)
    _DEFAULT_JOB_ENGINE = create_engine(
        f"sqlite:///{sqlite_path}",
        connect_args={"check_same_thread": False},
    )
    return _DEFAULT_JOB_ENGINE


@contextmanager
def use_job_engine(engine: Engine) -> Iterator[Engine]:
    """Context manager para aislar pruebas unitarias con un motor SQLite en memoria."""
    global _JOB_ENGINE_OVERRIDE
    previous = _JOB_ENGINE_OVERRIDE
    _JOB_ENGINE_OVERRIDE = engine
    try:
        ensure_job_runs_table(engine)
        yield engine
    finally:
        _JOB_ENGINE_OVERRIDE = previous


def ensure_job_runs_table(engine: Engine | None = None) -> None:
    """Crea de forma idempotente la tabla `job_runs` y sus índices en PostgreSQL o SQLite."""
    active_engine = get_job_engine(engine)
    if active_engine.dialect.name == "postgresql":
        ddl_sql = MIGRATION_JOB_RUNS_SQL_PATH.read_text(encoding="utf-8")
        with active_engine.begin() as conn:
            conn.execute(text(ddl_sql))
        return

    with active_engine.begin() as conn:
        conn.exec_driver_sql(
            """
            CREATE TABLE IF NOT EXISTS job_runs (
                id TEXT PRIMARY KEY,
                job_name TEXT NOT NULL,
                target_date TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
                started_at TEXT NULL,
                finished_at TEXT NULL,
                error_message TEXT NULL,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.exec_driver_sql(
            """
            CREATE INDEX IF NOT EXISTS idx_job_runs_job_name_target_date
                ON job_runs (job_name, target_date)
            """
        )
        conn.exec_driver_sql(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS uq_job_runs_processing_lock
                ON job_runs (job_name)
                WHERE status = 'processing'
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
    return raw or None


def _normalize_target_date(target_date: date | str) -> date:
    if isinstance(target_date, datetime):
        return target_date.astimezone(timezone.utc).date()
    if isinstance(target_date, date):
        return target_date
    return date.fromisoformat(str(target_date).strip()[:10])


def _map_job_run_row(row: Any) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "job_name": str(row["job_name"]),
        "target_date": str(row["target_date"])[:10],
        "status": str(row["status"]),
        "started_at": _to_iso_utc(row["started_at"]),
        "finished_at": _to_iso_utc(row["finished_at"]),
        "error_message": str(row["error_message"])
        if row["error_message"] is not None
        else None,
        "created_at": _to_iso_utc(row["created_at"]),
    }


def has_processing_lock(
    job_name: str,
    *,
    engine: Engine | None = None,
) -> bool:
    """Devuelve True si existe algún registro en `job_runs` con `status = 'processing'` para `job_name`."""
    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)
    with active_engine.connect() as conn:
        count = conn.execute(
            text(
                """
                SELECT COUNT(*)
                FROM job_runs
                WHERE job_name = :job_name
                  AND status = 'processing'
                """
            ),
            {"job_name": job_name},
        ).scalar()
    return bool(count and int(count) > 0)


def has_completed_for_date(
    job_name: str,
    target_date: date | str,
    *,
    engine: Engine | None = None,
) -> bool:
    """Devuelve True si ya existe una ejecución `completed` para `(job_name, target_date)`."""
    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"
    normalized_date = _normalize_target_date(target_date)

    with active_engine.connect() as conn:
        count = conn.execute(
            text(
                """
                SELECT COUNT(*)
                FROM job_runs
                WHERE job_name = :job_name
                  AND target_date = :target_date
                  AND status = 'completed'
                """
            ),
            {
                "job_name": job_name,
                "target_date": normalized_date if is_pg else normalized_date.isoformat(),
            },
        ).scalar()
    return bool(count and int(count) > 0)


def create_job_run(
    job_name: str,
    target_date: date | str,
    *,
    status: str = "pending",
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Crea un registro inicial en `job_runs` (por defecto en estado `pending`)."""
    if status not in VALID_JOB_STATUSES:
        raise ValueError(f"Estado de job inválido: {status!r}")

    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"
    normalized_date = _normalize_target_date(target_date)
    now_utc = _utc_now()
    job_id = str(uuid.uuid4())

    with active_engine.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO job_runs (
                    id, job_name, target_date, status,
                    started_at, finished_at, error_message, created_at
                ) VALUES (
                    :id, :job_name, :target_date, :status,
                    :started_at, NULL, NULL, :created_at
                )
                """
            ),
            {
                "id": uuid.UUID(job_id) if is_pg else job_id,
                "job_name": job_name,
                "target_date": normalized_date if is_pg else normalized_date.isoformat(),
                "status": status,
                "started_at": (now_utc if is_pg else _to_iso_utc(now_utc))
                if status == "processing"
                else None,
                "created_at": now_utc if is_pg else _to_iso_utc(now_utc),
            },
        )

    created = get_job_run(job_id, engine=active_engine)
    assert created is not None
    return created


def delete_pending_job_run(
    job_id: str,
    *,
    engine: Engine | None = None,
) -> None:
    """Elimina un registro `pending` que no llegó a iniciar por colisión de lock `processing`."""
    active_engine = get_job_engine(engine)
    is_pg = active_engine.dialect.name == "postgresql"
    with active_engine.begin() as conn:
        conn.execute(
            text(
                "DELETE FROM job_runs WHERE id = :id AND status = 'pending'"
            ),
            {"id": uuid.UUID(job_id) if is_pg else job_id},
        )


def mark_job_processing(
    job_id: str,
    *,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Transiciona un registro `pending` -> `processing`; lanza `JobProcessingLockError` si hay otro activo."""
    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"
    now_utc = _utc_now()

    current = get_job_run(job_id, engine=active_engine)
    if current is None:
        raise LookupError(f"No existe el registro job_runs con id={job_id}.")

    try:
        with active_engine.begin() as conn:
            result = conn.execute(
                text(
                    """
                    UPDATE job_runs
                    SET status = 'processing',
                        started_at = :started_at,
                        error_message = NULL
                    WHERE id = :id
                      AND status = 'pending'
                    """
                ),
                {
                    "id": uuid.UUID(job_id) if is_pg else job_id,
                    "started_at": now_utc if is_pg else _to_iso_utc(now_utc),
                },
            )
            if result.rowcount == 0:
                raise JobProcessingLockError(current["job_name"])
    except IntegrityError as exc:
        raise JobProcessingLockError(current["job_name"]) from exc

    updated = get_job_run(job_id, engine=active_engine)
    assert updated is not None
    return updated


def mark_job_completed(
    job_id: str,
    *,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Transiciona el registro a `completed` registrando `finished_at`."""
    active_engine = get_job_engine(engine)
    is_pg = active_engine.dialect.name == "postgresql"
    now_utc = _utc_now()

    with active_engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE job_runs
                SET status = 'completed',
                    finished_at = :finished_at,
                    error_message = NULL
                WHERE id = :id
                """
            ),
            {
                "id": uuid.UUID(job_id) if is_pg else job_id,
                "finished_at": now_utc if is_pg else _to_iso_utc(now_utc),
            },
        )

    updated = get_job_run(job_id, engine=active_engine)
    assert updated is not None
    return updated


def mark_job_failed(
    job_id: str,
    error_message: str,
    *,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Transiciona el registro a `failed` con `finished_at` y `error_message`, evitando estados zombi."""
    active_engine = get_job_engine(engine)
    is_pg = active_engine.dialect.name == "postgresql"
    now_utc = _utc_now()
    safe_error = (error_message or "Error desconocido").strip()[:4000]

    with active_engine.begin() as conn:
        conn.execute(
            text(
                """
                UPDATE job_runs
                SET status = 'failed',
                    finished_at = :finished_at,
                    error_message = :error_message
                WHERE id = :id
                """
            ),
            {
                "id": uuid.UUID(job_id) if is_pg else job_id,
                "finished_at": now_utc if is_pg else _to_iso_utc(now_utc),
                "error_message": safe_error,
            },
        )

    updated = get_job_run(job_id, engine=active_engine)
    assert updated is not None
    return updated


def get_job_run(
    job_id: str,
    *,
    engine: Engine | None = None,
) -> dict[str, Any] | None:
    """Consulta un registro individual de `job_runs` por `id`."""
    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"
    with active_engine.connect() as conn:
        row = (
            conn.execute(
                text(
                    """
                    SELECT id, job_name, target_date, status,
                           started_at, finished_at, error_message, created_at
                    FROM job_runs
                    WHERE id = :id
                    """
                ),
                {"id": uuid.UUID(job_id) if is_pg else job_id},
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return _map_job_run_row(row)


def list_job_runs(
    job_name: str | None = None,
    target_date: date | str | None = None,
    *,
    engine: Engine | None = None,
) -> list[dict[str, Any]]:
    """Lista registros de `job_runs` filtrando opcionalmente por `job_name` y `target_date`."""
    active_engine = get_job_engine(engine)
    ensure_job_runs_table(active_engine)
    is_pg = active_engine.dialect.name == "postgresql"

    conditions: list[str] = []
    params: dict[str, Any] = {}
    if job_name is not None:
        conditions.append("job_name = :job_name")
        params["job_name"] = job_name
    if target_date is not None:
        normalized = _normalize_target_date(target_date)
        conditions.append("target_date = :target_date")
        params["target_date"] = normalized if is_pg else normalized.isoformat()

    where_sql = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    with active_engine.connect() as conn:
        rows = (
            conn.execute(
                text(
                    f"""
                    SELECT id, job_name, target_date, status,
                           started_at, finished_at, error_message, created_at
                    FROM job_runs
                    {where_sql}
                    ORDER BY created_at DESC
                    """
                ),
                params,
            )
            .mappings()
            .all()
        )
    return [_map_job_run_row(r) for r in rows]
