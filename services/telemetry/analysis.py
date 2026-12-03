"""Pipeline de análisis operacional de telemetría con Pandas (`services/telemetry/analysis.py`).

Cada función de métrica es pura, independiente y libre de efectos secundarios, y sigue
estrictamente el orden:
    cargar (SQL acotado por `event_type` y `[start_date, end_date)` en UTC)
    -> refinar (Pandas: extraer dimensiones de `tags` y descartar nulos)
    -> convertir tipos (`pd.to_datetime(..., utc=True)` y `.dt.date`)
    -> agrupar (`.groupby(...)`)
    -> agregar (`.count()`, `.sum()`, `.mean()`)
    -> servir (`.reset_index().to_dict(orient='records')`)

No se emplean bucles de Python para calcular ninguna métrica.
"""

from __future__ import annotations

from datetime import datetime
import json
from typing import Any

import pandas as pd
from sqlalchemy import select

from services.api.database import get_telemetry_engine
from services.api.telemetry_models import TelemetryEventRecord

# Catálogo completo de eventos operacionales y de dominio registrados en TrackFlow (v1.0.0)
_CATALOG_EVENT_TYPES: tuple[str, ...] = (
    "inbound_order_created",
    "outbound_order_created",
    "stock_threshold_triggered",
    "direct_stock_edit_rejected",
    "inventory_discrepancy_detected",
    "product_created",
    "inventory_order_validation_failed",
    "outbound_stock_insufficient_rejected",
    "inventory_order_form_abandoned",
    "incident_created",
    "incident_status_transitioned",
    "supplier_rate_updated",
    "auth_login_succeeded",
    "auth_login_failed",
    "session_expired",
    "api_latency_recorded",
    "page_load_measured",
    "frontend_error_uncaught",
    "backend_storage_failed",
    "backoffice_section_viewed",
)

_ERROR_EVENT_NAMES: tuple[str, ...] = (
    "frontend_error_uncaught",
    "backend_storage_failed",
    "auth_login_failed",
    "session_expired",
)

_AUTH_ATTEMPT_EVENTS: tuple[str, ...] = (
    "auth_login_failed",
    "auth_login_succeeded",
    "user_login_failed",
    "user_login_succeeded",
)

_FAILED_AUTH_EVENTS: tuple[str, ...] = (
    "auth_login_failed",
    "user_login_failed",
)


def _resolve_engine(engine: Any = None) -> Any:
    active = engine if engine is not None else get_telemetry_engine()
    if active is None:
        raise RuntimeError(
            "No hay motor de base de datos disponible para consultar telemetry_events."
        )
    return active


def _extract_tag_field(raw_tags: Any, key: str) -> Any:
    if isinstance(raw_tags, dict):
        return raw_tags.get(key)
    if isinstance(raw_tags, str) and raw_tags.strip():
        try:
            parsed = json.loads(raw_tags)
            if isinstance(parsed, dict):
                return parsed.get(key)
        except ValueError:
            return None
    return None


def _extract_route_dimension(raw_tags: Any) -> str | None:
    route = _extract_tag_field(raw_tags, "route_template")
    if isinstance(route, str) and route.strip():
        return route.strip()
    fallback = _extract_tag_field(raw_tags, "route_path")
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    return None


def _extract_cache_status(raw_tags: Any) -> str | None:
    status_val = _extract_tag_field(raw_tags, "cache_status")
    if isinstance(status_val, str) and status_val.strip():
        normalized = status_val.strip().lower()
        if normalized in ("hit", "miss", "bypass"):
            return normalized
    return None


def _extract_duration_ms(raw_tags: Any) -> float | None:
    duration = _extract_tag_field(raw_tags, "duration_ms")
    if isinstance(duration, (int, float)) and not isinstance(duration, bool):
        return float(duration)
    lcp = _extract_tag_field(raw_tags, "lcp_ms")
    if isinstance(lcp, (int, float)) and not isinstance(lcp, bool):
        return float(lcp)
    return None


def get_events_per_day(
    start_date: datetime,
    end_date: datetime,
    *,
    engine: Any = None,
) -> list[dict[str, Any]]:
    """Volumen diario de eventos agrupado por fecha UTC y `event_type`."""
    active_engine = _resolve_engine(engine)
    stmt = select(
        TelemetryEventRecord.timestamp,
        TelemetryEventRecord.event_type,
    ).where(
        TelemetryEventRecord.event_type.in_(_CATALOG_EVENT_TYPES),
        TelemetryEventRecord.timestamp >= start_date,
        TelemetryEventRecord.timestamp < end_date,
    )

    with active_engine.connect() as conn:
        df = pd.read_sql(stmt, conn)

    if df.empty:
        return []

    df = df.dropna(subset=["timestamp", "event_type"]).copy()
    if df.empty:
        return []

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["date"] = df["timestamp"].dt.date.astype(str)

    grouped = (
        df.groupby(["date", "event_type"])["timestamp"]
        .count()
        .rename("count")
        .reset_index()
        .sort_values(["date", "count", "event_type"], ascending=[True, False, True])
    )
    return grouped.to_dict(orient="records")


def get_error_rate_by_type(
    start_date: datetime,
    end_date: datetime,
    *,
    engine: Any = None,
) -> list[dict[str, Any]]:
    """Tasa operacional de error (`level='error'` o evento de fallo) agrupada por `event_type`."""
    active_engine = _resolve_engine(engine)
    stmt = select(
        TelemetryEventRecord.timestamp,
        TelemetryEventRecord.event_type,
        TelemetryEventRecord.level,
    ).where(
        TelemetryEventRecord.event_type.in_(_CATALOG_EVENT_TYPES),
        TelemetryEventRecord.timestamp >= start_date,
        TelemetryEventRecord.timestamp < end_date,
    )

    with active_engine.connect() as conn:
        df = pd.read_sql(stmt, conn)

    if df.empty:
        return []

    df = df.dropna(subset=["timestamp", "event_type"]).copy()
    if df.empty:
        return []

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["level"] = df["level"].fillna("info").astype(str).str.lower()
    df["is_error"] = (
        (df["level"] == "error") | df["event_type"].isin(_ERROR_EVENT_NAMES)
    ).astype(int)

    aggregated = df.groupby("event_type").agg(
        total_events=("timestamp", "count"),
        error_events=("is_error", "sum"),
        error_rate=("is_error", "mean"),
    )
    aggregated["error_rate"] = aggregated["error_rate"].round(4)
    result = aggregated.sort_values(
        ["error_rate", "total_events", "event_type"],
        ascending=[False, False, True],
    ).reset_index()
    return result.to_dict(orient="records")


def get_api_latency_by_day(
    start_date: datetime,
    end_date: datetime,
    *,
    engine: Any = None,
) -> list[dict[str, Any]]:
    """Latencia técnica diaria (media y máxima en ms) por ruta a partir de eventos de rendimiento."""
    active_engine = _resolve_engine(engine)
    stmt = select(
        TelemetryEventRecord.timestamp,
        TelemetryEventRecord.event_type,
        TelemetryEventRecord.value,
        TelemetryEventRecord.tags,
    ).where(
        TelemetryEventRecord.event_type.in_(
            ("api_latency_recorded", "page_load_measured")
        ),
        TelemetryEventRecord.timestamp >= start_date,
        TelemetryEventRecord.timestamp < end_date,
    )

    with active_engine.connect() as conn:
        df = pd.read_sql(stmt, conn)

    if df.empty:
        return []

    df = df.dropna(subset=["timestamp"]).copy()
    df["route"] = df["tags"].map(_extract_route_dimension)
    tag_duration = pd.to_numeric(df["tags"].map(_extract_duration_ms), errors="coerce")
    col_value = pd.to_numeric(df["value"], errors="coerce")
    df["duration_ms"] = tag_duration.fillna(col_value)
    df = df.dropna(subset=["route", "duration_ms"]).copy()
    if df.empty:
        return []

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["date"] = df["timestamp"].dt.date.astype(str)

    aggregated = df.groupby(["date", "route"]).agg(
        samples=("duration_ms", "count"),
        avg_duration_ms=("duration_ms", "mean"),
        max_duration_ms=("duration_ms", "max"),
    )
    aggregated["avg_duration_ms"] = aggregated["avg_duration_ms"].round(2)
    aggregated["max_duration_ms"] = aggregated["max_duration_ms"].round(2)
    result = aggregated.sort_values(
        ["date", "avg_duration_ms"], ascending=[True, False]
    ).reset_index()
    return result.to_dict(orient="records")


def get_auth_failure_rate(
    start_date: datetime,
    end_date: datetime,
    *,
    engine: Any = None,
) -> list[dict[str, Any]]:
    """Tasa diaria de fallos de autenticación (`auth_login_failed` sobre el total de intentos de login)."""
    active_engine = _resolve_engine(engine)
    stmt = select(
        TelemetryEventRecord.timestamp,
        TelemetryEventRecord.event_type,
    ).where(
        TelemetryEventRecord.event_type.in_(_AUTH_ATTEMPT_EVENTS),
        TelemetryEventRecord.timestamp >= start_date,
        TelemetryEventRecord.timestamp < end_date,
    )

    with active_engine.connect() as conn:
        df = pd.read_sql(stmt, conn)

    if df.empty:
        return []

    df = df.dropna(subset=["timestamp", "event_type"]).copy()
    if df.empty:
        return []

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["date"] = df["timestamp"].dt.date.astype(str)
    df["is_failed"] = df["event_type"].isin(_FAILED_AUTH_EVENTS).astype(int)

    aggregated = df.groupby("date").agg(
        total_attempts=("event_type", "count"),
        failed_attempts=("is_failed", "sum"),
        failure_rate=("is_failed", "mean"),
    )
    aggregated["failure_rate"] = aggregated["failure_rate"].round(4)
    result = aggregated.sort_index().reset_index()
    return result.to_dict(orient="records")


def get_cache_efficiency_by_route(
    start_date: datetime,
    end_date: datetime,
    *,
    engine: Any = None,
) -> list[dict[str, Any]]:
    """Tasa de aciertos (`hit_rate`) de la caché en memoria por día y endpoint (`api_latency_recorded`)."""
    active_engine = _resolve_engine(engine)
    stmt = select(
        TelemetryEventRecord.timestamp,
        TelemetryEventRecord.tags,
    ).where(
        TelemetryEventRecord.event_type == "api_latency_recorded",
        TelemetryEventRecord.timestamp >= start_date,
        TelemetryEventRecord.timestamp < end_date,
    )

    with active_engine.connect() as conn:
        df = pd.read_sql(stmt, conn)

    if df.empty:
        return []

    df = df.dropna(subset=["timestamp"]).copy()
    df["route"] = df["tags"].map(_extract_route_dimension)
    df["cache_status"] = df["tags"].map(_extract_cache_status)
    df = df.dropna(subset=["route", "cache_status"]).copy()
    if df.empty:
        return []

    df["timestamp"] = pd.to_datetime(df["timestamp"], utc=True)
    df["date"] = df["timestamp"].dt.date.astype(str)
    df["is_hit"] = (df["cache_status"] == "hit").astype(int)

    aggregated = df.groupby(["date", "route"]).agg(
        total_requests=("is_hit", "count"),
        cache_hits=("is_hit", "sum"),
        hit_rate=("is_hit", "mean"),
    )
    aggregated["hit_rate"] = aggregated["hit_rate"].round(4)
    result = aggregated.sort_values(
        ["date", "total_requests", "route"], ascending=[True, False, True]
    ).reset_index()
    return result.to_dict(orient="records")


def build_operational_report_metrics(
    start_date: datetime,
    end_date: datetime,
    *,
    engine: Any = None,
) -> dict[str, list[dict[str, Any]]]:
    """Ejecuta las métricas operacionales del pipeline sobre la misma ventana UTC `[start_date, end_date)`."""
    return {
        "events_per_day": get_events_per_day(start_date, end_date, engine=engine),
        "error_rate_by_type": get_error_rate_by_type(start_date, end_date, engine=engine),
        "api_latency_by_day": get_api_latency_by_day(start_date, end_date, engine=engine),
        "auth_failure_rate": get_auth_failure_rate(start_date, end_date, engine=engine),
        "cache_efficiency_by_route": get_cache_efficiency_by_route(
            start_date, end_date, engine=engine
        ),
    }
