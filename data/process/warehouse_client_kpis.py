"""Transformación pura y vectorizada de KPIs semanales por almacén y cliente (`data/process/warehouse_client_kpis.py`).

Implementa exactamente la sección 2.4 de `data/pipelines/PIPELINE_DESIGN.md` y las secciones 2–4
de `trackflow-BRIEFING.md` con funciones puras e independientes (sin dependencias de BD ni red):
1. `deduplicate_and_normalize_warehouse_client_events`:
   - Deduplicación estricta por `eventId` (`tags->>'eventId'`, con fallback a `id` en registros legados).
   - Validación defensiva de `warehouse` (`los_angeles` | `zaragoza`), `client_id` (slug no vacío,
     nunca mezclando clientes en la misma fila), `timestamp` UTC y `week_start` (lunes ISO en UTC).
2. `compute_inbound_volume_and_outbound_throughput`:
   - **Volumen de entrada** (`inbound_units_count`): suma de `quantity` en `inbound_order_created`.
   - **Throughput de salida** (`outbound_orders_count`): conteo de `outbound_order_created`.
3. `compute_stockout_frequency_and_discrepancy_rate`:
   - **Frecuencia de quiebre de stock** (`stockout_events_count`): conteo de `stock_threshold_triggered`.
   - Conteo de apoyo (`discrepancy_events_count`): conteo de `inventory_discrepancy_detected`.
   - **Tasa de discrepancia** (`discrepancy_rate`): `round(discrepancy_events_count / outbound_orders_count, 6)`
     (`0.0` cuando `outbound_orders_count == 0`).
4. `consolidate_weekly_warehouse_client_kpis`:
   - Consolida los KPIs por grano `(warehouse, client_id, week_start)` en el esquema de destino.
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
    if fallback_id is not None and not isinstance(fallback_id, bool):
        cleaned = str(fallback_id).strip()
        if cleaned and cleaned.lower() != "none":
            return cleaned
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


def _coerce_numeric_series(values: pd.Series) -> pd.Series:
    """Convierte valores escalares a float rechazando booleanos e infinitos."""
    cleaned = values.map(lambda v: None if isinstance(v, bool) else v)
    numeric = pd.to_numeric(cleaned, errors="coerce")
    return numeric.where(numeric.isna() | (~numeric.isin([float("inf"), float("-inf")])))


def compute_iso_monday_utc(dt_value: date) -> date:
    """Devuelve el lunes ISO correspondiente a una fecha dada."""
    return date.fromordinal(dt_value.toordinal() - dt_value.weekday())


def deduplicate_and_normalize_warehouse_client_events(
    raw_events: list[dict[str, Any]],
    *,
    target_week_start: date | None = None,
) -> dict[str, Any]:
    """Valida, deduplica por `eventId` y normaliza dimensiones `(warehouse, client_id, week_start)`."""
    if not isinstance(raw_events, list):
        raise TypeError("raw_events debe ser una lista de diccionarios de telemetría.")

    records_input = len(raw_events)
    if records_input == 0:
        return {
            "normalized_events": [],
            "records_input": 0,
            "records_deduplicated": 0,
            "records_rejected_quality": 0,
            "records_valid": 0,
        }

    dict_events = [item for item in raw_events if isinstance(item, dict)]
    rejected_non_dict = records_input - len(dict_events)
    if not dict_events:
        return {
            "normalized_events": [],
            "records_input": records_input,
            "records_deduplicated": 0,
            "records_rejected_quality": rejected_non_dict,
            "records_valid": 0,
        }

    df = pd.DataFrame(dict_events)
    for required_col in ("id", "timestamp", "event_type", "value", "tags"):
        if required_col not in df.columns:
            df[required_col] = None

    df["parsed_ts"] = pd.to_datetime(df["timestamp"], utc=True, errors="coerce")
    df["event_type_clean"] = df["event_type"].map(
        lambda v: v.strip() if isinstance(v, str) else ""
    )
    df["tags_dict"] = df["tags"].map(_parse_tags_dict)
    df["event_id"] = df["tags_dict"].combine(df["id"], _extract_event_id)

    structural_mask = (
        df["parsed_ts"].notna()
        & df["event_id"].notna()
        & df["event_type_clean"].isin(MANDATORY_KPI_EVENT_TYPES)
    )
    rejected_structural = int((~structural_mask).sum()) + rejected_non_dict
    df = df.loc[structural_mask].copy()

    if df.empty:
        return {
            "normalized_events": [],
            "records_input": records_input,
            "records_deduplicated": 0,
            "records_rejected_quality": rejected_structural,
            "records_valid": 0,
        }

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

    tag_qty = _coerce_numeric_series(df["tags_dict"].map(_extract_quantity))
    col_val = _coerce_numeric_series(df["value"])
    resolved_qty = tag_qty.fillna(col_val)

    is_inbound_mask = df["event_type_clean"] == "inbound_order_created"
    valid_inbound_qty = (~is_inbound_mask) | (
        resolved_qty.notna() & (resolved_qty >= 0)
    )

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
        return {
            "normalized_events": [],
            "records_input": records_input,
            "records_deduplicated": records_deduplicated,
            "records_rejected_quality": records_rejected_quality,
            "records_valid": 0,
        }

    df["quantity"] = (
        resolved_qty.loc[df.index]
        .where(df["event_type_clean"] == "inbound_order_created", 0)
        .fillna(0)
        .round()
        .astype(int)
    )
    df["week_start"] = df["week_start_date"].map(lambda d: d.isoformat())
    df["event_type"] = df["event_type_clean"]

    normalized_df = df.loc[
        :,
        ["event_id", "event_type", "warehouse", "client_id", "week_start", "quantity"],
    ]
    return {
        "normalized_events": normalized_df.to_dict(orient="records"),
        "records_input": records_input,
        "records_deduplicated": records_deduplicated,
        "records_rejected_quality": records_rejected_quality,
        "records_valid": len(normalized_df),
    }


def _prepare_normalized_df(normalized_events: list[dict[str, Any]]) -> pd.DataFrame:
    """Valida defensivamente eventos normalizados antes de agregarlos por KPI."""
    if not isinstance(normalized_events, list):
        raise TypeError("normalized_events debe ser una lista de eventos normalizados.")
    valid_dicts = [item for item in normalized_events if isinstance(item, dict)]
    if not valid_dicts:
        return pd.DataFrame()

    df = pd.DataFrame(valid_dicts)
    for col in ("event_type", "warehouse", "client_id", "week_start", "quantity"):
        if col not in df.columns:
            df[col] = None

    df["warehouse"] = df["warehouse"].map(
        lambda v: v.strip().lower()
        if isinstance(v, str) and v.strip().lower() in VALID_WAREHOUSES
        else None
    )
    df["client_id"] = df["client_id"].map(
        lambda v: v.strip() if isinstance(v, str) and v.strip() else None
    )
    df["week_start"] = df["week_start"].map(
        lambda v: v.strip()[:10] if isinstance(v, str) and v.strip() else None
    )
    df["event_type"] = df["event_type"].map(
        lambda v: v.strip() if isinstance(v, str) and v.strip() else None
    )
    df["quantity_num"] = _coerce_numeric_series(df["quantity"])
    df = df.dropna(subset=["warehouse", "client_id", "week_start", "event_type"]).copy()
    return df


def compute_inbound_volume_and_outbound_throughput(
    normalized_events: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Calcula 'Volumen de entrada' (`inbound_units_count`) y 'Throughput de salida' (`outbound_orders_count`)."""
    df = _prepare_normalized_df(normalized_events)
    if df.empty:
        return []

    is_inbound = df["event_type"] == "inbound_order_created"
    inbound_qty = df["quantity_num"].where(is_inbound & (df["quantity_num"] >= 0), 0)
    df["inbound_qty"] = inbound_qty.fillna(0).round().astype(int)
    df["is_outbound"] = (df["event_type"] == "outbound_order_created").astype(int)

    grouped = (
        df.groupby(["warehouse", "client_id", "week_start"], as_index=False)
        .agg(
            inbound_units_count=("inbound_qty", "sum"),
            outbound_orders_count=("is_outbound", "sum"),
        )
        .sort_values(["week_start", "warehouse", "client_id"], ascending=[True, True, True])
    )
    return grouped.to_dict(orient="records")


def compute_stockout_frequency_and_discrepancy_rate(
    normalized_events: list[dict[str, Any]],
    inbound_outbound_rows: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Calcula 'Frecuencia de quiebre de stock' (`stockout_events_count`), `discrepancy_events_count` y 'Tasa de discrepancia' (`discrepancy_rate`)."""
    df = _prepare_normalized_df(normalized_events)
    if df.empty:
        return []

    df["is_stockout"] = (df["event_type"] == "stock_threshold_triggered").astype(int)
    df["is_discrepancy"] = (
        df["event_type"] == "inventory_discrepancy_detected"
    ).astype(int)
    df["is_outbound"] = (df["event_type"] == "outbound_order_created").astype(int)

    grouped = (
        df.groupby(["warehouse", "client_id", "week_start"], as_index=False)
        .agg(
            stockout_events_count=("is_stockout", "sum"),
            discrepancy_events_count=("is_discrepancy", "sum"),
            outbound_from_events=("is_outbound", "sum"),
        )
        .sort_values(["week_start", "warehouse", "client_id"], ascending=[True, True, True])
    )

    if inbound_outbound_rows:
        outbound_df = pd.DataFrame(inbound_outbound_rows)
        if not outbound_df.empty and {
            "warehouse",
            "client_id",
            "week_start",
            "outbound_orders_count",
        }.issubset(outbound_df.columns):
            grouped = grouped.merge(
                outbound_df.loc[
                    :, ["warehouse", "client_id", "week_start", "outbound_orders_count"]
                ],
                on=["warehouse", "client_id", "week_start"],
                how="left",
            )
            grouped["outbound_orders_count"] = (
                pd.to_numeric(grouped["outbound_orders_count"], errors="coerce")
                .fillna(grouped["outbound_from_events"])
                .astype(int)
            )
        else:
            grouped["outbound_orders_count"] = grouped["outbound_from_events"]
    else:
        grouped["outbound_orders_count"] = grouped["outbound_from_events"]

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

    result_df = grouped.loc[
        :,
        [
            "warehouse",
            "client_id",
            "week_start",
            "stockout_events_count",
            "discrepancy_events_count",
            "discrepancy_rate",
        ],
    ]
    return result_df.to_dict(orient="records")


def consolidate_weekly_warehouse_client_kpis(
    inbound_outbound_rows: list[dict[str, Any]],
    stockout_discrepancy_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Consolida los 4 KPIs de `trackflow-BRIEFING.md` por `(warehouse, client_id, week_start)`."""
    df_io = pd.DataFrame(inbound_outbound_rows)
    df_sd = pd.DataFrame(stockout_discrepancy_rows)

    if df_io.empty and df_sd.empty:
        return []

    key_cols = ["warehouse", "client_id", "week_start"]
    if df_io.empty:
        merged = df_sd.copy()
        merged["inbound_units_count"] = 0
        merged["outbound_orders_count"] = 0
    elif df_sd.empty:
        merged = df_io.copy()
        merged["stockout_events_count"] = 0
        merged["discrepancy_events_count"] = 0
        merged["discrepancy_rate"] = 0.0
    else:
        merged = df_io.merge(df_sd, on=key_cols, how="outer")

    for int_col in (
        "inbound_units_count",
        "outbound_orders_count",
        "stockout_events_count",
        "discrepancy_events_count",
    ):
        merged[int_col] = (
            pd.to_numeric(merged[int_col], errors="coerce").fillna(0).astype(int)
        )

    safe_denominator = merged["outbound_orders_count"].where(
        merged["outbound_orders_count"] > 0, other=pd.NA
    )
    merged["discrepancy_rate"] = (
        pd.to_numeric(
            merged["discrepancy_events_count"] / safe_denominator,
            errors="coerce",
        )
        .fillna(0.0)
        .round(6)
    )

    ordered = merged.sort_values(
        ["week_start", "warehouse", "client_id"], ascending=[True, True, True]
    ).loc[:, list(KPI_OUTPUT_COLUMNS)]
    return ordered.to_dict(orient="records")


def transform_events_to_weekly_kpis(
    raw_events: list[dict[str, Any]],
    *,
    target_week_start: date | None = None,
) -> WeeklyTransformationResult:
    """Transforma eventos crudos de `telemetry_events` en filas agregadas `warehouse × client_id × week_start`."""
    normalized_payload = deduplicate_and_normalize_warehouse_client_events(
        raw_events,
        target_week_start=target_week_start,
    )
    normalized_events = normalized_payload["normalized_events"]
    if not normalized_events:
        return WeeklyTransformationResult(
            kpi_rows=[],
            records_input=normalized_payload["records_input"],
            records_deduplicated=normalized_payload["records_deduplicated"],
            records_rejected_quality=normalized_payload["records_rejected_quality"],
            records_valid=0,
        )

    inbound_outbound = compute_inbound_volume_and_outbound_throughput(normalized_events)
    stockout_discrepancy = compute_stockout_frequency_and_discrepancy_rate(
        normalized_events,
        inbound_outbound_rows=inbound_outbound,
    )
    kpi_rows = consolidate_weekly_warehouse_client_kpis(
        inbound_outbound,
        stockout_discrepancy,
    )

    return WeeklyTransformationResult(
        kpi_rows=kpi_rows,
        records_input=normalized_payload["records_input"],
        records_deduplicated=normalized_payload["records_deduplicated"],
        records_rejected_quality=normalized_payload["records_rejected_quality"],
        records_valid=normalized_payload["records_valid"],
    )
