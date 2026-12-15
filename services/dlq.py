"""Persistencia de Dead Letter Queue (DLQ) para tareas Celery fallidas (`services/dlq.py`).

Cuando una tarea asíncrona supera `max_retries` (3 reintentos con backoff exponencial),
se registra en la tabla `dead_letter_tasks` con:
- `task_id`
- `task_name`
- `attempt_number`
- `error_message` (mensaje completo de la excepción)
- `payload` (identificadores ligeros serializados en JSON)
- `failed_at` / `created_at` (timestamps UTC)

Totalmente desacoplado de FastAPI para que el worker de Celery pueda importar y persistir
errores en su propio proceso. Compatible con PostgreSQL (Supabase) y SQLite (tests).
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from typing import Any, Iterator
import uuid

from dotenv import load_dotenv
from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

_REPO_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_REPO_ROOT / ".env", override=False)

MIGRATION_DLQ_SQL_PATH = (
    _REPO_ROOT / "services" / "migrations" / "004_create_dead_letter_tasks.sql"
)

_DEFAULT_DLQ_ENGINE: Engine | None = None
_DLQ_ENGINE_OVERRIDE: Engine | None = None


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


def get_dlq_engine(engine: Engine | None = None) -> Engine:
    """Devuelve el motor SQLAlchemy para `dead_letter_tasks` (PostgreSQL o SQLite fallback)."""
    global _DEFAULT_DLQ_ENGINE
    if engine is not None:
        return engine
    if _DLQ_ENGINE_OVERRIDE is not None:
        return _DLQ_ENGINE_OVERRIDE
    if _DEFAULT_DLQ_ENGINE is not None:
        return _DEFAULT_DLQ_ENGINE

    db_url = _normalize_pg_url(os.getenv("DATABASE_URL"))
    if db_url is not None:
        _DEFAULT_DLQ_ENGINE = create_engine(db_url, pool_pre_ping=True)
        return _DEFAULT_DLQ_ENGINE

    sqlite_path = os.getenv(
        "TELEMETRY_DB_PATH",
        str(_REPO_ROOT / "data" / "raw" / "telemetry_local.sqlite"),
    )
    Path(sqlite_path).parent.mkdir(parents=True, exist_ok=True)
    _DEFAULT_DLQ_ENGINE = create_engine(
        f"sqlite:///{sqlite_path}",
        connect_args={"check_same_thread": False},
    )
    return _DEFAULT_DLQ_ENGINE


@contextmanager
def use_dlq_engine(engine: Engine) -> Iterator[Engine]:
    """Context manager para aislar pruebas unitarias con SQLite en memoria."""
    global _DLQ_ENGINE_OVERRIDE
    previous = _DLQ_ENGINE_OVERRIDE
    _DLQ_ENGINE_OVERRIDE = engine
    try:
        ensure_dead_letter_tasks_table(engine)
        yield engine
    finally:
        _DLQ_ENGINE_OVERRIDE = previous


def _table_name(engine: Engine) -> str:
    return "dead_letter_tasks" if engine.dialect.name == "sqlite" else "public.dead_letter_tasks"


def ensure_dead_letter_tasks_table(engine: Engine | None = None) -> None:
    """Crea la tabla `dead_letter_tasks` y sus índices si aún no existen."""
    eng = get_dlq_engine(engine)
    if eng.dialect.name == "sqlite":
        ddl_statements = [
            """
            CREATE TABLE IF NOT EXISTS dead_letter_tasks (
                id             TEXT PRIMARY KEY,
                task_id        TEXT NOT NULL UNIQUE,
                task_name      TEXT NOT NULL,
                attempt_number INTEGER NOT NULL CHECK (attempt_number >= 1),
                error_message  TEXT NOT NULL,
                payload        TEXT NULL,
                failed_at      TEXT NOT NULL,
                created_at     TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_dead_letter_tasks_task_id
                ON dead_letter_tasks (task_id)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_dead_letter_tasks_failed_at
                ON dead_letter_tasks (failed_at)
            """,
        ]
        with eng.begin() as conn:
            for stmt in ddl_statements:
                conn.execute(text(stmt))
        return

    sql_text = MIGRATION_DLQ_SQL_PATH.read_text(encoding="utf-8")
    statements = [s.strip() for s in sql_text.split(";") if s.strip()]
    with eng.begin() as conn:
        for stmt in statements:
            conn.execute(text(stmt))


def _serialize_timestamp(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    return str(value)


def _row_to_dict(row: Any) -> dict[str, Any]:
    mapping = row._mapping
    raw_payload = mapping["payload"]
    parsed_payload: Any = raw_payload
    if isinstance(raw_payload, str):
        try:
            parsed_payload = json.loads(raw_payload)
        except json.JSONDecodeError:
            parsed_payload = raw_payload
    return {
        "id": str(mapping["id"]),
        "task_id": str(mapping["task_id"]),
        "task_name": str(mapping["task_name"]),
        "attempt_number": int(mapping["attempt_number"]),
        "error_message": str(mapping["error_message"]),
        "payload": parsed_payload,
        "failed_at": _serialize_timestamp(mapping["failed_at"]),
        "created_at": _serialize_timestamp(mapping["created_at"]),
    }


def record_dead_letter_task(
    *,
    task_id: str,
    task_name: str,
    attempt_number: int,
    error_message: str,
    payload: dict[str, Any] | None = None,
    failed_at: datetime | None = None,
    engine: Engine | None = None,
) -> dict[str, Any]:
    """Inserta (o actualiza por `task_id`) una tarea fallida en la Dead Letter Queue."""
    eng = get_dlq_engine(engine)
    ensure_dead_letter_tasks_table(eng)

    now_utc = datetime.now(timezone.utc)
    ts_failed = (failed_at or now_utc).astimezone(timezone.utc)
    row_id = str(uuid.uuid4())
    payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True) if payload else None
    table = _table_name(eng)

    params: dict[str, Any] = {
        "id": row_id,
        "task_id": task_id,
        "task_name": task_name,
        "attempt_number": int(attempt_number),
        "error_message": str(error_message),
        "payload": payload_json,
        "failed_at": ts_failed.isoformat() if eng.dialect.name == "sqlite" else ts_failed,
        "created_at": now_utc.isoformat() if eng.dialect.name == "sqlite" else now_utc,
    }

    with eng.begin() as conn:
        conn.execute(
            text(
                f"""
                INSERT INTO {table} (
                    id, task_id, task_name, attempt_number, error_message, payload, failed_at, created_at
                ) VALUES (
                    :id, :task_id, :task_name, :attempt_number, :error_message, :payload, :failed_at, :created_at
                )
                ON CONFLICT (task_id) DO UPDATE SET
                    task_name      = EXCLUDED.task_name,
                    attempt_number = EXCLUDED.attempt_number,
                    error_message  = EXCLUDED.error_message,
                    payload        = EXCLUDED.payload,
                    failed_at      = EXCLUDED.failed_at
                """
            ),
            params,
        )
        row = conn.execute(
            text(
                f"""
                SELECT id, task_id, task_name, attempt_number, error_message, payload, failed_at, created_at
                FROM {table}
                WHERE task_id = :task_id
                """
            ),
            {"task_id": task_id},
        ).fetchone()

    assert row is not None
    return _row_to_dict(row)


def get_dead_letter_task(
    task_id: str,
    engine: Engine | None = None,
) -> dict[str, Any] | None:
    """Recupera una entrada de la DLQ por su `task_id`, o `None` si no existe."""
    eng = get_dlq_engine(engine)
    ensure_dead_letter_tasks_table(eng)
    table = _table_name(eng)
    with eng.connect() as conn:
        row = conn.execute(
            text(
                f"""
                SELECT id, task_id, task_name, attempt_number, error_message, payload, failed_at, created_at
                FROM {table}
                WHERE task_id = :task_id
                """
            ),
            {"task_id": task_id},
        ).fetchone()
    return _row_to_dict(row) if row is not None else None


def list_dead_letter_tasks(
    limit: int = 50,
    engine: Engine | None = None,
) -> list[dict[str, Any]]:
    """Lista las últimas entradas de la Dead Letter Queue ordenadas de más reciente a más antigua."""
    eng = get_dlq_engine(engine)
    ensure_dead_letter_tasks_table(eng)
    table = _table_name(eng)
    with eng.connect() as conn:
        rows = conn.execute(
            text(
                f"""
                SELECT id, task_id, task_name, attempt_number, error_message, payload, failed_at, created_at
                FROM {table}
                ORDER BY failed_at DESC, created_at DESC
                LIMIT :limit
                """
            ),
            {"limit": limit},
        ).fetchall()
    return [_row_to_dict(row) for row in rows]
