"""Evals y pruebas de integración reales para Parte 2 — Herramientas fuera del RAG (`tests/pipelines/test_agent_tools.py`).

Cubre los criterios de evaluación contra los servicios reales de TrackFlow (`/api/incidents` y
`/inventory/products` montados vía ASGI sobre bases SQLite aisladas en `tmp_path`, sin datos
simulados paralelos):
1. Enrutamiento autónomo hacia `lookup_incident` (sin ejecutar RAG) para consulta de ticket real.
2. Enrutamiento autónomo hacia `retrieve_context` RAG (sin ejecutar tools) para consulta de política.
3. Ruta explícita `tool_fallback` ante timeout, HTTP 500 o ticket inexistente (404), sin inventar estado.
4. Tool extra separada `lookup_inventory` (`GET /inventory/products`), flujo híbrido Tool + RAG,
   verificación de timeout numérico explícito y contrato de solo lectura (`GET`).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Iterator
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine

import data.pipelines.rag as rag_pipeline
from services.agent.graph import build_support_agent_graph, run_support_agent
import services.agent.state as agent_state
from services.agent.tools import (
    TOOL_TIMEOUT_SECONDS,
    IncidentLookupInput,
    InventoryLookupInput,
    lookup_incident_tickets,
    lookup_inventory_stock,
)
from services.api.database import create_incident, get_db, init_db, update_incident_status
from services.api.main import app
from services.api.models import SKU, StockEntry, StockExit


@pytest.fixture()
def isolated_trackflow_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, object]]:
    """Crea backend real de incidencias + inventario sobre SQLite temporal y cliente ASGI."""
    traces_dir = tmp_path / "agent_traces"
    monkeypatch.setattr(agent_state, "AGENT_TRACES_DIR", traces_dir)
    monkeypatch.setitem(os.environ, "INCIDENTS_DB_PATH", str(tmp_path / "incidents.db"))

    # 1. Inicializar SQLite real de incidencias y crear ticket real #1 (y #482 vía tabla real)
    init_db()
    t1 = create_incident(
        {
            "title": "Retraso en aduana para envío urgente #1",
            "description": "Envío bloqueado temporalmente en despacho de Zaragoza.",
            "category": "carrier_issue",
            "origin": "branch",
            "branch": "zaragoza_warehouse",
        }
    )
    t1 = update_incident_status(t1.id, "in_progress")

    # Insertar también ticket 482 en la misma tabla real de SQLite para pruebas con ID específico
    import sqlite3

    with sqlite3.connect(str(tmp_path / "incidents.db")) as conn:
        conn.execute(
            """
            INSERT INTO incidents (id, title, description, category, status, origin, branch, created_at, updated_at)
            VALUES (482, 'Etiqueta dañada en palet B4', 'Requiere reimpresión inmediata en Zaragoza', 'delivery_failure', 'open', 'internal', 'zaragoza_warehouse', '2026-12-16T08:00:00Z', '2026-12-16T08:15:00Z')
            """
        )
        conn.commit()

    # 2. Inicializar SQLModel SQLite real para inventario y sobreescribir `get_db` solo en la app
    inv_engine = create_engine(
        f"sqlite:///{tmp_path / 'inventory.db'}",
        connect_args={"check_same_thread": False},
    )
    SQLModel.metadata.create_all(inv_engine)
    with Session(inv_engine) as session:
        sku_box = SKU(
            name="Caja Reforzada 60x40",
            sku="TF-BOX-01",
            client_name="Acme Iberia",
            category="cosmetics",
            warehouse="ZGZ",
        )
        sku_tape = SKU(
            name="Cinta Embalaje Industrial",
            sku="TF-TAPE-02",
            client_name="WestCoast Retail",
            category="electronics",
            warehouse="LA",
        )
        session.add(sku_box)
        session.add(sku_tape)
        session.commit()
        session.refresh(sku_box)
        session.refresh(sku_tape)

        session.add(
            StockEntry(
                sku_id=sku_box.id,
                quantity=120,
                reference="REC-ZGZ-100",
                warehouse="ZGZ",
                user_uuid="op-zgz-1",
            )
        )
        session.add(
            StockExit(
                sku_id=sku_box.id,
                quantity=35,
                exit_type="dispatch",
                tracking_number="TRK-9901",
                warehouse="ZGZ",
                user_uuid="op-zgz-1",
            )
        )
        session.add(
            StockEntry(
                sku_id=sku_tape.id,
                quantity=50,
                reference="REC-LA-200",
                warehouse="LA",
                user_uuid="op-la-1",
            )
        )
        session.commit()

    def _override_get_db():
        with Session(inv_engine) as session:
            yield session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        try:
            yield {"client": client, "traces_dir": traces_dir, "ticket_1_id": t1.id}
        finally:
            app.dependency_overrides.pop(get_db, None)


def test_eval_1_routes_ticket_question_to_real_incident_tool_without_rag(
    isolated_trackflow_backend: dict[str, object],
) -> None:
    """Eval 1 (Part 2): pregunta sobre ticket enruta a `lookup_incident` real y NO llama al RAG."""
    api_client = isolated_trackflow_backend["client"]
    graph = build_support_agent_graph()

    with patch.object(rag_pipeline, "retrieve") as retrieve_spy:
        res = run_support_agent(
            "¿En qué estado está el ticket 482?",
            thread_id="eval-p2-ticket-482",
            compiled_graph=graph,
            http_client=api_client,
        )

    retrieve_spy.assert_not_called()
    assert [step["node"] for step in res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "generate_tool_answer",
    ]
    assert res["sources_used"] == ["incident_api"]
    assert "482" in res["answer"]
    assert "open" in res["answer"]
    assert "zaragoza_warehouse" in res["answer"]
    assert "Etiqueta dañada en palet B4" in res["answer"]


def test_eval_2_routes_policy_question_exclusively_to_rag_without_tools(
    isolated_trackflow_backend: dict[str, object],
) -> None:
    """Eval 2 (Part 2): pregunta sobre políticas/SLA enruta solo al RAG y NO llama a ninguna tool."""
    api_client = isolated_trackflow_backend["client"]
    graph = build_support_agent_graph()

    mock_chunks = [
        {
            "company": "trackflow",
            "source_document": "returns-policy",
            "section": "Ventana de devolución",
            "language": "es",
            "chunk_index": 0,
            "text": "La ventana estándar de devolución en TrackFlow es de 30 días desde la entrega.",
            "score": 0.72,
        }
    ]
    with (
        patch.object(rag_pipeline, "retrieve", return_value=mock_chunks) as retrieve_spy,
        patch.object(
            rag_pipeline,
            "generate_answer",
            return_value="La ventana estándar de devolución es de 30 días desde la entrega según `returns-policy`.",
        ),
        patch("services.agent.graph.lookup_incident_tickets") as inc_spy,
        patch("services.agent.graph.lookup_inventory_stock") as inv_spy,
    ):
        res = run_support_agent(
            "¿Cuál es la ventana de devolución estándar en TrackFlow?",
            thread_id="eval-p2-rag-only",
            compiled_graph=graph,
            http_client=api_client,
        )

    retrieve_spy.assert_called_once()
    inc_spy.assert_not_called()
    inv_spy.assert_not_called()
    assert [step["node"] for step in res["trace"]] == [
        "receive_question",
        "retrieve_context",
        "generate_answer",
    ]
    assert res["sources_used"] == ["rag_knowledge"]
    assert "30 días desde la entrega" in res["answer"]


def test_eval_3_tool_fallback_on_timeout_500_and_404_never_invents_state(
    isolated_trackflow_backend: dict[str, object],
) -> None:
    """Eval 3 (Part 2): timeout, error HTTP 500 o ticket 404 activan `tool_fallback` honesto."""
    api_client = isolated_trackflow_backend["client"]
    graph = build_support_agent_graph()

    # Caso A: 404 real sobre el gestor de incidencias
    not_found_res = run_support_agent(
        "¿En qué estado está el ticket 99999?",
        thread_id="eval-p2-404",
        compiled_graph=graph,
        http_client=api_client,
    )
    assert [step["node"] for step in not_found_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "tool_fallback",
    ]
    assert "No pude confirmar" in not_found_res["answer"]
    assert "99999" in not_found_res["answer"]
    assert not_found_res["trace"][1]["output_preview"]["error_kind"] == "not_found"

    # Caso B: Timeout explícito simulado en transporte HTTP
    def _timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Simulated read timeout")

    timeout_client = httpx.Client(
        transport=httpx.MockTransport(_timeout_handler),
        base_url="http://testserver",
    )
    try:
        timeout_res = run_support_agent(
            "¿Cuál es el estado del ticket #482?",
            thread_id="eval-p2-timeout",
            compiled_graph=graph,
            http_client=timeout_client,
        )
    finally:
        timeout_client.close()

    assert [step["node"] for step in timeout_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "tool_fallback",
    ]
    assert timeout_res["trace"][1]["output_preview"]["error_kind"] == "timeout"
    assert "No pude confirmar" in timeout_res["answer"]
    assert "Estado: open" not in timeout_res["answer"]

    # Caso C: Error 500 del servidor de incidencias
    error_500_client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(500, json={"detail": "DB unavailable"})
        ),
        base_url="http://testserver",
    )
    try:
        err_res = run_support_agent(
            "¿Estado del ticket #1?",
            thread_id="eval-p2-500",
            compiled_graph=graph,
            http_client=error_500_client,
        )
    finally:
        error_500_client.close()

    assert [step["node"] for step in err_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "tool_fallback",
    ]
    assert err_res["trace"][1]["output_preview"]["error_kind"] == "service_unavailable"
    assert "No pude confirmar" in err_res["answer"]


def test_eval_4_extra_inventory_tool_hybrid_route_readonly_and_timeout_contract(
    isolated_trackflow_backend: dict[str, object],
) -> None:
    """Verifica tool separada de inventario (`GET /inventory/products`), flujo híbrido y contrato."""
    api_client = isolated_trackflow_backend["client"]
    graph = build_support_agent_graph()

    # 1. Timeout numérico explícito y separación de responsabilidades
    assert isinstance(TOOL_TIMEOUT_SECONDS, (int, float))
    assert 3.0 <= TOOL_TIMEOUT_SECONDS <= 5.0
    assert lookup_incident_tickets is not lookup_inventory_stock

    # 2. Enrutamiento solo a inventario real (120 - 35 = 85 unidades en ZGZ)
    inv_res = run_support_agent(
        "¿Tenemos stock del SKU TF-BOX-01 en Zaragoza?",
        thread_id="eval-p2-inventory-zgz",
        compiled_graph=graph,
        http_client=api_client,
    )
    assert [step["node"] for step in inv_res["trace"]] == [
        "receive_question",
        "lookup_inventory",
        "generate_tool_answer",
    ]
    assert inv_res["sources_used"] == ["inventory_api"]
    assert "TF-BOX-01" in inv_res["answer"]
    assert "85 unidades" in inv_res["answer"]

    # 3. Flujo híbrido autónomo: ticket + política RAG en la misma consulta
    with (
        patch.object(
            rag_pipeline,
            "retrieve",
            return_value=[
                {
                    "company": "trackflow",
                    "source_document": "sla-delivery",
                    "section": "Incidencias por daño",
                    "language": "es",
                    "chunk_index": 0,
                    "text": "Las incidencias por daño de palet tienen SLA de inspección en 24h.",
                    "score": 0.69,
                }
            ],
        ),
        patch.object(
            rag_pipeline,
            "generate_answer",
            return_value=(
                "El ticket #482 está OPEN en zaragoza_warehouse y el SLA de inspección por daño es de 24h."
            ),
        ),
    ):
        hybrid_res = run_support_agent(
            "¿En qué estado está el ticket 482 y cuál es el SLA aplicable a daños?",
            thread_id="eval-p2-hybrid",
            compiled_graph=graph,
            http_client=api_client,
        )

    assert [step["node"] for step in hybrid_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "retrieve_context",
        "generate_answer",
    ]
    assert hybrid_res["sources_used"] == ["incident_api", "rag_knowledge"]
    assert "482" in hybrid_res["answer"]
    assert "24h" in hybrid_res["answer"]

    # 4. Auditoría de solo lectura (ninguna tool emite POST/PUT/PATCH/DELETE)
    seen_methods: list[str] = []

    def _method_recorder(request: httpx.Request) -> httpx.Response:
        seen_methods.append(request.method)
        if request.url.path.startswith("/api/incidents/"):
            return httpx.Response(
                200,
                json={
                    "id": 1,
                    "title": "Test",
                    "description": "Test",
                    "category": "carrier_issue",
                    "status": "open",
                    "origin": "customer",
                    "branch": "la_warehouse",
                    "created_at": "2026-12-16T00:00:00Z",
                    "updated_at": "2026-12-16T00:00:00Z",
                },
            )
        return httpx.Response(200, json=[])

    spy_client = httpx.Client(
        transport=httpx.MockTransport(_method_recorder),
        base_url="http://testserver",
    )
    try:
        lookup_incident_tickets(IncidentLookupInput(ticket_id=1), http_client=spy_client)
        lookup_inventory_stock(InventoryLookupInput(warehouse="LA"), http_client=spy_client)
    finally:
        spy_client.close()

    assert seen_methods == ["GET", "GET"]
