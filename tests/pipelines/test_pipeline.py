"""Tests unitarios aislados para las tasks de transformación y topología de subflows (`tests/pipelines/test_pipeline.py`).

Cumple estrictamente los requisitos de la Fase 2 (Parte 3):
- Prueba al menos tres tasks de transformación de KPIs definidas en `trackflow-BRIEFING.md`.
- Corre 100 % en aislamiento usando datos en memoria con la forma exacta de `telemetry_events`
  (sin base de datos en vivo ni APIs externas).
- Incluye validación defensiva ante inputs inválidos, nulos o malformados.
- Verifica valores de KPI calculados a mano contra las definiciones oficiales del BRIEFING.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any
import uuid

import pytest
from prefect import Flow

import data.pipelines.pipeline as pipeline_module
from data.pipelines.pipeline import (
    compute_inbound_volume_and_outbound_throughput_task,
    compute_stockout_frequency_and_discrepancy_rate_task,
    consolidate_and_stage_weekly_warehouse_client_kpis_task,
    deduplicate_and_normalize_warehouse_client_events_task,
    extract_warehouse_client_telemetry_events_subflow,
    load_weekly_warehouse_client_performance_subflow,
    publish_weekly_kpis_eval_snapshot_subflow,
    run_weekly_warehouse_client_performance_flow,
    transform_weekly_warehouse_client_kpis_subflow,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _telemetry_event(
    *,
    event_type: str,
    timestamp: str,
    warehouse: Any = "los_angeles",
    client_id: Any = "boreal_athletics",
    quantity: Any = None,
    value: Any = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    """Construye un evento en memoria con la forma exacta de `public.telemetry_events`."""
    tags: dict[str, Any] = {
        "warehouse": warehouse,
        "client_id": client_id,
        "eventId": event_id if event_id is not None else str(uuid.uuid4()),
    }
    if quantity is not None:
        tags["quantity"] = quantity

    return {
        "id": str(uuid.uuid4()),
        "timestamp": timestamp,
        "event_type": event_type,
        "value": value,
        "tags": tags,
    }


def test_subflow_topology_uses_domain_names_and_explicit_contracts() -> None:
    """Verifica que el flow principal coordina 4 subflows @flow con vocabulario de TrackFlow y return_state=True."""
    assert isinstance(run_weekly_warehouse_client_performance_flow, Flow)
    assert isinstance(extract_warehouse_client_telemetry_events_subflow, Flow)
    assert isinstance(transform_weekly_warehouse_client_kpis_subflow, Flow)
    assert isinstance(load_weekly_warehouse_client_performance_subflow, Flow)
    assert isinstance(publish_weekly_kpis_eval_snapshot_subflow, Flow)

    source = (REPO_ROOT / "data" / "pipelines" / "pipeline.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)

    main_flow_node = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef)
        and node.name == "run_weekly_warehouse_client_performance_flow"
    )
    called_names: list[str] = []
    optional_return_state_found = False

    for node in ast.walk(main_flow_node):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            called_names.append(node.func.id)
            if node.func.id == "publish_weekly_kpis_eval_snapshot_subflow":
                for kw in node.keywords:
                    if (
                        kw.arg == "return_state"
                        and isinstance(kw.value, ast.Constant)
                        and kw.value.value is True
                    ):
                        optional_return_state_found = True

    assert "extract_warehouse_client_telemetry_events_subflow" in called_names
    assert "transform_weekly_warehouse_client_kpis_subflow" in called_names
    assert "load_weekly_warehouse_client_performance_subflow" in called_names
    assert "publish_weekly_kpis_eval_snapshot_subflow" in called_names
    assert optional_return_state_found is True


def test_deduplicate_and_normalize_task_filters_duplicates_and_isolates_clients() -> None:
    """Task 1: deduplica por eventId y normaliza (warehouse, client_id, week_start) sin mezclar clientes."""
    shared_event_id = "evt-dup-inbound-001"
    raw_events = [
        _telemetry_event(
            event_type="inbound_order_created",
            timestamp="2026-11-30T08:00:00Z",
            warehouse="los_angeles",
            client_id="boreal_athletics",
            quantity=120,
            value=120,
            event_id=shared_event_id,
        ),
        # Mismo eventId (reintento duplicado) con timestamp posterior -> debe descartarse
        _telemetry_event(
            event_type="inbound_order_created",
            timestamp="2026-11-30T08:00:05Z",
            warehouse="los_angeles",
            client_id="boreal_athletics",
            quantity=120,
            value=120,
            event_id=shared_event_id,
        ),
        # Cliente distinto en Zaragoza dentro de la misma semana ISO (domingo 2026-12-06 -> lunes 2026-11-30)
        _telemetry_event(
            event_type="outbound_order_created",
            timestamp="2026-12-06T22:15:00Z",
            warehouse="zaragoza",
            client_id="lumiere_beauty",
            quantity=10,
            value=10,
        ),
        # Evento de otra semana -> debe quedar fuera de la ventana 2026-11-30
        _telemetry_event(
            event_type="outbound_order_created",
            timestamp="2026-11-29T23:59:59Z",
            warehouse="los_angeles",
            client_id="boreal_athletics",
            quantity=5,
            value=5,
        ),
    ]

    result = deduplicate_and_normalize_warehouse_client_events_task.fn(
        week_start_iso="2026-11-30",
        raw_events=raw_events,
    )

    assert result["records_input"] == 4
    assert result["records_deduplicated"] == 1
    assert result["records_rejected_quality"] == 1
    assert result["records_valid"] == 2
    assert len(result["normalized_events"]) == 2
    assert {ev["client_id"] for ev in result["normalized_events"]} == {
        "boreal_athletics",
        "lumiere_beauty",
    }
    assert all(ev["week_start"] == "2026-11-30" for ev in result["normalized_events"])


def test_deduplicate_and_normalize_task_defensive_against_malformed_and_null_inputs() -> None:
    """Comportamiento defensivo ante campos nulos, tipos incorrectos y almacenes inválidos."""
    malformed_events: list[Any] = [
        "no-es-un-diccionario",
        None,
        # timestamp nulo
        {
            "id": "e1",
            "timestamp": None,
            "event_type": "inbound_order_created",
            "value": 50,
            "tags": {"warehouse": "los_angeles", "client_id": "boreal_athletics", "quantity": 50},
        },
        # warehouse nulo
        _telemetry_event(
            event_type="inbound_order_created",
            timestamp="2026-12-01T10:00:00Z",
            warehouse=None,
            client_id="boreal_athletics",
            quantity=50,
        ),
        # client_id vacío
        _telemetry_event(
            event_type="outbound_order_created",
            timestamp="2026-12-01T11:00:00Z",
            warehouse="zaragoza",
            client_id="   ",
        ),
        # quantity booleano o negativo en inbound_order_created
        _telemetry_event(
            event_type="inbound_order_created",
            timestamp="2026-12-01T12:00:00Z",
            warehouse="los_angeles",
            client_id="boreal_athletics",
            quantity=True,
            value=True,
        ),
        _telemetry_event(
            event_type="inbound_order_created",
            timestamp="2026-12-01T12:30:00Z",
            warehouse="los_angeles",
            client_id="boreal_athletics",
            quantity=-15,
            value=-15,
        ),
        # Evento técnico fuera de las 4 métricas obligatorias
        _telemetry_event(
            event_type="auth_login_succeeded",
            timestamp="2026-12-01T13:00:00Z",
            warehouse="los_angeles",
            client_id="boreal_athletics",
        ),
        # Único evento válido
        _telemetry_event(
            event_type="inbound_order_created",
            timestamp="2026-12-01T14:00:00Z",
            warehouse="ZARAGOZA",
            client_id="kova_electronics",
            quantity="40",
        ),
    ]

    result = deduplicate_and_normalize_warehouse_client_events_task.fn(
        week_start_iso="2026-11-30",
        raw_events=malformed_events,
    )

    assert result["records_input"] == 9
    assert result["records_rejected_quality"] == 8
    assert result["records_valid"] == 1
    assert result["normalized_events"][0]["warehouse"] == "zaragoza"
    assert result["normalized_events"][0]["quantity"] == 40

    with pytest.raises(TypeError):
        deduplicate_and_normalize_warehouse_client_events_task.fn(
            week_start_iso="2026-11-30",
            raw_events="not-a-list",  # type: ignore[arg-type]
        )


def test_compute_inbound_volume_and_outbound_throughput_task_matches_hand_calculation() -> None:
    """Task 2: valida Volumen de entrada y Throughput de salida contra cálculo manual del BRIEFING."""
    normalized_events = [
        # Los Ángeles / boreal_athletics: 120 + 80 = 200 unidades entrada; 3 pedidos de salida
        {
            "event_id": "1",
            "event_type": "inbound_order_created",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 120,
        },
        {
            "event_id": "2",
            "event_type": "inbound_order_created",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 80,
        },
        {
            "event_id": "3",
            "event_type": "outbound_order_created",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
        {
            "event_id": "4",
            "event_type": "outbound_order_created",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
        {
            "event_id": "5",
            "event_type": "outbound_order_created",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
        # Zaragoza / kova_electronics: 55 unidades entrada; 0 pedidos de salida
        {
            "event_id": "6",
            "event_type": "inbound_order_created",
            "warehouse": "zaragoza",
            "client_id": "kova_electronics",
            "week_start": "2026-11-30",
            "quantity": 55,
        },
    ]

    rows = compute_inbound_volume_and_outbound_throughput_task.fn(
        normalized_events=normalized_events
    )

    assert rows == [
        {
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "inbound_units_count": 200,
            "outbound_orders_count": 3,
        },
        {
            "warehouse": "zaragoza",
            "client_id": "kova_electronics",
            "week_start": "2026-11-30",
            "inbound_units_count": 55,
            "outbound_orders_count": 0,
        },
    ]


def test_compute_stockout_frequency_and_discrepancy_rate_task_matches_briefing_definition() -> None:
    """Task 3: valida Frecuencia de quiebre de stock y Tasa de discrepancia (incluyendo 0 outbound)."""
    normalized_events = [
        # Los Ángeles / boreal_athletics: 4 outbound, 2 stockouts, 1 discrepancia -> rate = 1 / 4 = 0.25
        *[
            {
                "event_id": f"out-{i}",
                "event_type": "outbound_order_created",
                "warehouse": "los_angeles",
                "client_id": "boreal_athletics",
                "week_start": "2026-11-30",
                "quantity": 0,
            }
            for i in range(4)
        ],
        {
            "event_id": "stk-1",
            "event_type": "stock_threshold_triggered",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
        {
            "event_id": "stk-2",
            "event_type": "stock_threshold_triggered",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
        {
            "event_id": "disc-1",
            "event_type": "inventory_discrepancy_detected",
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
        # Zaragoza / lumiere_beauty: 0 outbound, 3 stockouts, 1 discrepancia -> rate debe ser 0.0
        *[
            {
                "event_id": f"z-stk-{i}",
                "event_type": "stock_threshold_triggered",
                "warehouse": "zaragoza",
                "client_id": "lumiere_beauty",
                "week_start": "2026-11-30",
                "quantity": 0,
            }
            for i in range(3)
        ],
        {
            "event_id": "z-disc-1",
            "event_type": "inventory_discrepancy_detected",
            "warehouse": "zaragoza",
            "client_id": "lumiere_beauty",
            "week_start": "2026-11-30",
            "quantity": 0,
        },
    ]
    inbound_outbound = compute_inbound_volume_and_outbound_throughput_task.fn(
        normalized_events=normalized_events
    )

    rows = compute_stockout_frequency_and_discrepancy_rate_task.fn(
        normalized_events=normalized_events,
        inbound_outbound_rows=inbound_outbound,
    )

    assert rows == [
        {
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "stockout_events_count": 2,
            "discrepancy_events_count": 1,
            "discrepancy_rate": 0.25,
        },
        {
            "warehouse": "zaragoza",
            "client_id": "lumiere_beauty",
            "week_start": "2026-11-30",
            "stockout_events_count": 3,
            "discrepancy_events_count": 1,
            "discrepancy_rate": 0.0,
        },
    ]


def test_consolidate_and_stage_weekly_kpis_task_produces_exact_destination_schema(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Task 4: consolida los 4 KPIs en memoria y escribe artefacto staging sin depender de BD."""
    monkeypatch.setattr(pipeline_module, "STAGING_DIR", tmp_path)

    norm_summary = {
        "records_input": 6,
        "records_deduplicated": 1,
        "records_rejected_quality": 0,
        "records_valid": 5,
    }
    inbound_outbound = [
        {
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "inbound_units_count": 300,
            "outbound_orders_count": 5,
        }
    ]
    stockout_discrepancy = [
        {
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "stockout_events_count": 1,
            "discrepancy_events_count": 2,
            "discrepancy_rate": 0.4,
        }
    ]

    staged = consolidate_and_stage_weekly_warehouse_client_kpis_task.fn(
        week_start_iso="2026-11-30",
        normalization_summary=norm_summary,
        inbound_outbound_rows=inbound_outbound,
        stockout_discrepancy_rows=stockout_discrepancy,
    )

    assert staged["week_start"] == "2026-11-30"
    assert staged["kpi_rows"] == [
        {
            "warehouse": "los_angeles",
            "client_id": "boreal_athletics",
            "week_start": "2026-11-30",
            "inbound_units_count": 300,
            "outbound_orders_count": 5,
            "stockout_events_count": 1,
            "discrepancy_events_count": 2,
            "discrepancy_rate": 0.4,
        }
    ]
    assert (tmp_path / "weekly_kpis_2026-11-30.json").exists()
