"""Transformación pura y vectorizada de KPIs semanales por almacén y cliente (`data/process/warehouse_client_kpis.py`).

Implementa exactamente la sección 2.4 de `data/pipelines/PIPELINE_DESIGN.md` y las secciones 2–4
de `trackflow-BRIEFING.md`:
1. Deduplicación estricta por `eventId` (`tags->>'eventId'`, con fallback a `id` en registros legados).
2. Normalización dimensional de `warehouse` (`los_angeles` | `zaragoza`), `client_id` (slug no vacío,
   nunca mezclando clientes en la misma fila) y `week_start` (lunes ISO en UTC).
3. Agregación vectorizada en Pandas sin bucles Python para producir:
   - `inbound_units_count`      : suma de `quantity` en `inbound_order_created`
   - `outbound_orders_count`    : conteo de `outbound_order_created`
   - `stockout_events_count`    : conteo de `stock_threshold_triggered`
   - `discrepancy_events_count` : conteo de `inventory_discrepancy_detected`
   - `discrepancy_rate`         : `round(discrepancy_events_count / outbound_orders_count, 6)` (0 si `outbound_orders_count == 0`)
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import json
from typing import Any

import pandas as pd

MANDATORY_KPI_EVENT_TYPES: tuple[str, ...] = (
    "inbound_order_created",
    "outbound_order_created",
    "stock_threshold_triggered",
    "inventory_discrepancy_detected",
)

VALID_WAREHOUSES: frozenset[str] = frozenset({"los_angeles", "zaragoza"})

KPI_OUTPUT_COLUMNS: tuple[str, ...] = (
    "warehouse",
    "client_id",
    "week_start",
    "inbound_units_count",
    "outbound_orders_count",
    "stockout_events_count",
    "discrepancy_events_count",
    "discrepancy_rate",
)


@dataclass(frozen=True)
class WeeklyTransformationResult:
    """Resultado tipado e inmutable de la fase de transformación semanal."""

    kpi_rows: list[dict[str, Any]]
    records_input: int
    records_deduplicated: int
    records_rejected_quality: int
    records_valid: int


def _parse_tags_dict(raw_tags: Any) -> dict[str, Any]:
    if isinstance(raw_tags, dict):
        return raw_tags
    if isinstance(raw_tags, str) and raw_tags.strip():
        try:
            parsed = json.loads(raw_tags)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            return {}
    return {}


def _extract_event_id(row_tags: dict[str, Any], fallback_id: Any) -> str | None:
    raw_event_id = row_tags.get("eventId")
    if isinstance(raw_event_id, str) and raw_event_id.strip():
        return raw_event_id.strip()
    if fallback_id is not None and str(fallback_id).strip():
        return str(fallback_id).strip()
    return None


def _extract_warehouse(row_tags: dict[str, Any]) -> str | None:
    raw_wh = row_tags.get("warehouse")
    if isinstance(raw_wh, str):
        cleaned = raw_wh.strip().lower()
        if cleaned in VALID_WAREHOUSES:
            return cleaned
    return None


def _extract_client_id(row_tags: dict[str, Any]) -> str | None:
    raw_client = row_tags.get("client_id")
    if isinstance(raw_client, str) and raw_client.strip():
        return raw_client.strip()
    return None


def _extract_quantity(row_tags: dict[str, Any]) -> float | None:
    raw_qty = row_tags.get("quantity")
    if isinstance(raw_qty, (int, float)) and not isinstance(raw_qty, bool):
        return float(raw_qty)
    if isinstance(raw_qty, str) and raw_qty.strip():
        try:
            return float(raw_qty.strip())
        except ValueError:
            return None
    return None


def compute_iso_monday_utc(dt_value: date) -> date:
    """Devuelve el lunes ISO correspondiente a una fecha dada."""
    return date.fromordinal(dt_value.toordinal() - dt_value.weekday())


def transform_events_to_weekly_kpis(
    raw_events: list[dict[str, Any]],
    *,
    target_week_start: date | None = None,
) -> WeeklyTransformationResult:
    """Transforma eventos crudos de `telemetry_events` en filas agregadas `warehouse × client_id × week_start`."""
    records_input = len(raw_events)
    if records_input == 0:
        return WeeklyTransformationResult(
            kpi_rows=[],
            records_input=0,
            records_deduplicated=0,
            records_rejected_quality=0,
            records_valid=0,
        )

    df = pd.DataFrame(raw_events)
    for required_col in ("id", "timestamp", "event_type", "value", "tags"):
        if required_col not in df.columns:
            df[required_col] = None

    df["parsed_ts"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df["event_type_clean"] = df["event_type"].astype(str).str.strip()
    df["tags_dict"] = df["tags"].map(_parse_tags_dict)
    df["event_id"] = df["tags_dict"].combine(df["id"], _extract_event_id)

    # Descartar registros corruptos sin timestamp válido, sin event_id o fuera de los 4 eventos obligatorios
    structural_mask = (
        df["parsed_ts"].notna()
        & df["event_id"].notna()
        & df["event_type_clean"].isin(MANDATORY_KPI_EVENT_TYPES)
    )
    rejected_structural = int((~structural_mask).sum())
    df = df.loc[structural_mask].copy()

    if df.empty:
        return WeeklyTransformationResult(
            kpi_rows=[],
            records_input=records_input,
            records_deduplicated=0,
            records_rejected_quality=rejected_structural,
            records_valid=0,
        )

    # 1. Deduplicación determinista por eventId conservando la primera ocurrencia temporal
    before_dedup = len(df)
    df = (
        df.sort_values(["parsed_ts", "event_id"], ascending=[True, True])
        .drop_duplicates(subset=["event_id"], keep="first")
        .copy()
    )
    records_deduplicated = int(before_dedup - len(df))

    # 2. Normalización dimensional estricta (warehouse, client_id, week_start lunes ISO UTC)
    df["warehouse"] = df["tags_dict"].map(_extract_warehouse)
    df["client_id"] = df["tags_dict"].map(_extract_client_id)
    df["week_start_date"] = (
        df["parsed_ts"].dt.floor("D")
        - pd.to_timedelta(df["parsed_ts"].dt.day_of_week, unit="D")
    ).dt.date

    tag_qty = pd.to_numeric(df["tags_dict"].map(_extract_quantity), errors="coerce")
    col_val = pd.to_numeric(df["value"], errors="coerce")
    resolved_qty = tag_qty.fillna(col_val)

    is_inbound_mask = df["event_type_clean"] == "inbound_order_created"
    valid_inbound_qty = (~is_inbound_mask) | (resolved_qty.notna() & (resolved_qty >= 0))

    dimension_mask = (
        df["warehouse"].notna()
        & df["client_id"].notna()
        & valid_inbound_qty
    )
    if target_week_start is not None:
        normalized_target = compute_iso_monday_utc(target_week_start)
        dimension_mask = dimension_mask & (df["week_start_date"] == normalized_target)

    rejected_dimensional = int((~dimension_mask).sum())
    records_rejected_quality = rejected_structural + rejected_dimensional
    df = df.loc[dimension_mask].copy()

    if df.empty:
        return WeeklyTransformationResult(
            kpi_rows=[],
            records_input=records_input,
            records_deduplicated=records_deduplicated,
            records_rejected_quality=records_rejected_quality,
            records_valid=0,
        )

    records_valid = len(df)

    # 3. Fórmulas vectorizadas por grano (warehouse, client_id, week_start)
    clean_qty = resolved_qty.loc[df.index].fillna(0)
    df["inbound_qty"] = clean_qty.where(
        df["event_type_clean"] == "inbound_order_created", 0
    ).round().astype(int)
    df["is_outbound"] = (df["event_type_clean"] == "outbound_order_created").astype(int)
    df["is_stockout"] = (df["event_type_clean"] == "stock_threshold_triggered").astype(int)
    df["is_discrepancy"] = (
        df["event_type_clean"] == "inventory_discrepancy_detected"
    ).astype(int)
    df["week_start"] = df["week_start_date"].map(lambda d: d.isoformat())

    grouped = (
        df.groupby(["warehouse", "client_id", "week_start"], as_index=False)
        .agg(
            inbound_units_count=("inbound_qty", "sum"),
            outbound_orders_count=("is_outbound", "sum"),
            stockout_events_count=("is_stockout", "sum"),
            discrepancy_events_count=("is_discrepancy", "sum"),
        )
        .sort_values(["week_start", "warehouse", "client_id"], ascending=[True, True, True])
    )

    safe_denominator = grouped["outbound_orders_count"].where(
        grouped["outbound_orders_count"] > 0, other=pd.NA
    )
    grouped["discrepancy_rate"] = (
        pd.to_numeric(
            grouped["discrepancy_events_count"] / safe_denominator,
            errors="coerce",
        )
        .fillna(0.0)
        .round(6)
    )

    ordered = grouped.loc[:, list(KPI_OUTPUT_COLUMNS)]
    return WeeklyTransformationResult(
        kpi_rows=ordered.to_dict(orient="records"),
        records_input=records_input,
        records_deduplicated=records_deduplicated,
        records_rejected_quality=records_rejected_quality,
        records_valid=records_valid,
    )
