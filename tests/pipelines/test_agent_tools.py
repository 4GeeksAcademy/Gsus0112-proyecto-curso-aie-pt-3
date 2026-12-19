"""Evals de integración del agente LangGraph conectado vía `langchain-mcp-adapters` al MCP OAuth.

Reemplaza las llamadas directas hacia `/api/incidents` e `/inventory/products` por el cliente MCP
(`services/agent/mcp_client.py` -> `MultiServerMCPClient`), verificando además:
1. Enrutamiento autónomo hacia `lookup_incident` vía MCP OAuth (sin RAG y sin camino directo).
2. Enrutamiento autónomo hacia `retrieve_context` RAG (sin ejecutar MCP tools).
3. Fallback controlado (`tool_fallback`) ante 404, timeout, fallo 500, falta de token OAuth (401)
   o rechazo de escritura en inventario (`READ_ONLY_POLICY_VIOLATION`), sin inventar datos.
4. Inventario solo lectura vía MCP (`query_inventory_products`), flujo híbrido MCP + RAG y
   deprecación explícita de las antiguas helpers directas en `services/agent/tools.py`.
"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator
from unittest.mock import patch

import httpx
import pytest
from sqlmodel import Session, SQLModel, create_engine

import data.pipelines.rag as rag_pipeline
from mcps.trackflow_mcp.auth import (
    ALL_SUPPORTED_SCOPES,
    build_oauth_context,
    issue_oauth_access_token,
)
from mcps.trackflow_mcp.backend_client import (
    reset_backend_client_factory,
    set_backend_client_factory,
)
from mcps.trackflow_mcp.server import create_mcp_asgi_app
from services.agent.graph import build_support_agent_graph, run_support_agent
import services.agent.state as agent_state
from services.agent.tools import (
    TOOL_TIMEOUT_SECONDS,
    lookup_incident_tickets,
    lookup_inventory_stock,
)
from services.api.database import create_incident, get_db, init_db, update_incident_status
from services.api.main import app as api_app
from services.api.models import SKU, StockEntry, StockExit


class _LifespanMCPAsyncClient(httpx.AsyncClient):
    """Cliente ASGI para conectar `MultiServerMCPClient` al servidor MCP OAuth en tests."""

    def __init__(self, asgi_app: Any, **kwargs: Any) -> None:
        super().__init__(transport=httpx.ASGITransport(app=asgi_app), **kwargs)
        self._asgi_app = asgi_app
        self._lifespan_cm: Any = None

    async def __aenter__(self) -> "_LifespanMCPAsyncClient":
        self._lifespan_cm = self._asgi_app.router.lifespan_context(self._asgi_app)
        await self._lifespan_cm.__aenter__()
        await super().__aenter__()
        return self

    async def __aexit__(self, *args: Any) -> None:
        try:
            await super().__aexit__(*args)
        finally:
            if self._lifespan_cm is not None:
                await self._lifespan_cm.__aexit__(*args)


@pytest.fixture()
def isolated_mcp_agent_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[dict[str, Any]]:
    """Monta backend real TrackFlow (SQLite/SQLModel) + servidor MCP OAuth real con `mcpauth`."""
    traces_dir = tmp_path / "agent_traces"
    monkeypatch.setattr(agent_state, "AGENT_TRACES_DIR", traces_dir)
    monkeypatch.setitem(os.environ, "INCIDENTS_DB_PATH", str(tmp_path / "incidents.db"))
    monkeypatch.setenv("AGENT_MEMORY_DB_PATH", str(tmp_path / "tools_agent_memory.db"))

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

    with sqlite3.connect(str(tmp_path / "incidents.db")) as conn:
        conn.execute(
            """
            INSERT INTO incidents (id, title, description, category, status, origin, branch, created_at, updated_at)
            VALUES (482, 'Etiqueta dañada en palet B4', 'Requiere reimpresión inmediata en Zaragoza', 'delivery_failure', 'open', 'internal', 'zaragoza_warehouse', '2026-12-16T08:00:00Z', '2026-12-16T08:15:00Z')
            """
        )
        conn.commit()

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
        session.add(sku_box)
        session.commit()
        session.refresh(sku_box)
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
        session.commit()

    def _override_get_db():
        with Session(inv_engine) as session:
            yield session

    api_app.dependency_overrides[get_db] = _override_get_db
    backend_token = set_backend_client_factory(
        lambda: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app),
            base_url="http://api.testserver",
        )
    )

    oauth_ctx = build_oauth_context(ephemeral_keys=True)
    agent_token = issue_oauth_access_token(
        oauth_ctx,
        subject="agent:trackflow-support",
        client_id="trackflow-langgraph-agent",
        scopes=list(ALL_SUPPORTED_SCOPES),
    )

    def _mcp_client_factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        mcp_app, _ = create_mcp_asgi_app(oauth_ctx=oauth_ctx)
        return _LifespanMCPAsyncClient(
            mcp_app,
            headers=headers,
            timeout=timeout or httpx.Timeout(10.0),
            auth=auth,
        )

    try:
        yield {
            "oauth_ctx": oauth_ctx,
            "agent_token": agent_token,
            "mcp_url": "http://mcp.testserver/mcp",
            "mcp_factory": _mcp_client_factory,
            "ticket_1_id": t1.id,
        }
    finally:
        reset_backend_client_factory(backend_token)
        api_app.dependency_overrides.pop(get_db, None)


def test_eval_1_routes_ticket_question_to_mcp_incident_server_without_rag(
    isolated_mcp_agent_backend: dict[str, Any],
) -> None:
    """Eval 1: pregunta sobre ticket pasa por MCP Server vía `langchain-mcp-adapters` (sin RAG)."""
    graph = build_support_agent_graph()

    with patch.object(rag_pipeline, "retrieve") as retrieve_spy:
        res = run_support_agent(
            "¿En qué estado está el ticket 482?",
            thread_id="eval-mcp-ticket-482",
            compiled_graph=graph,
            mcp_url=isolated_mcp_agent_backend["mcp_url"],
            mcp_access_token=isolated_mcp_agent_backend["agent_token"],
            mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
        )

    retrieve_spy.assert_not_called()
    assert [step["node"] for step in res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "generate_tool_answer",
    ]
    assert res["sources_used"] == ["mcp_incidents"]
    assert res["trace"][1]["output_preview"]["via"] == "langchain_mcp_adapters"
    assert res["trace"][1]["output_preview"]["mcp_tool"] == "query_incident_tickets"
    assert "482" in res["answer"]
    assert "open" in res["answer"]
    assert "zaragoza_warehouse" in res["answer"]
    assert "Etiqueta dañada en palet B4" in res["answer"]


def test_eval_2_routes_policy_question_exclusively_to_rag_without_mcp(
    isolated_mcp_agent_backend: dict[str, Any],
) -> None:
    """Eval 2: pregunta de políticas enruta solo al RAG sin invocar al servidor MCP."""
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
            return_value="La ventana estándar de devolución es de 30 días desde la entrega.",
        ),
        patch("services.agent.graph.invoke_mcp_incident_tool") as mcp_inc_spy,
        patch("services.agent.graph.invoke_mcp_inventory_tool") as mcp_inv_spy,
    ):
        res = run_support_agent(
            "¿Cuál es la ventana de devolución estándar en TrackFlow?",
            thread_id="eval-mcp-rag-only",
            compiled_graph=graph,
            mcp_url=isolated_mcp_agent_backend["mcp_url"],
            mcp_access_token=isolated_mcp_agent_backend["agent_token"],
            mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
        )

    retrieve_spy.assert_called_once()
    mcp_inc_spy.assert_not_called()
    mcp_inv_spy.assert_not_called()
    assert [step["node"] for step in res["trace"]] == [
        "receive_question",
        "retrieve_context",
        "generate_answer",
    ]
    assert res["sources_used"] == ["rag_knowledge"]
    assert "30 días desde la entrega" in res["answer"]


def test_eval_3_mcp_fallback_on_404_oauth_error_timeout_and_write_rejection(
    isolated_mcp_agent_backend: dict[str, Any],
) -> None:
    """Eval 3: 404 real, token inválido (401), timeout y escritura en inventario activan fallback honesto."""
    graph = build_support_agent_graph()

    # Caso A: 404 real a través del servidor MCP OAuth
    not_found_res = run_support_agent(
        "¿En qué estado está el ticket 99999?",
        thread_id="eval-mcp-404",
        compiled_graph=graph,
        mcp_url=isolated_mcp_agent_backend["mcp_url"],
        mcp_access_token=isolated_mcp_agent_backend["agent_token"],
        mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
    )
    assert [step["node"] for step in not_found_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "tool_fallback",
    ]
    assert not_found_res["trace"][1]["output_preview"]["error_kind"] == "not_found"
    assert "No pude confirmar" in not_found_res["answer"]

    # Caso B: Rechazo OAuth 401 cuando el cliente envía un token manipulado
    bad_auth_res = run_support_agent(
        "¿En qué estado está el ticket 482?",
        thread_id="eval-mcp-bad-auth",
        compiled_graph=graph,
        mcp_url=isolated_mcp_agent_backend["mcp_url"],
        mcp_access_token="invalid.jwt.token",
        mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
    )
    assert [step["node"] for step in bad_auth_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "tool_fallback",
    ]
    assert bad_auth_res["trace"][1]["output_preview"]["error_kind"] == "auth_required"
    assert "No pude confirmar" in bad_auth_res["answer"]

    # Caso C: Intento de modificar inventario rechazado explícitamente por política solo lectura
    write_inv_res = run_support_agent(
        "Actualiza el stock del SKU TF-BOX-01 en Zaragoza",
        thread_id="eval-mcp-inv-write-reject",
        compiled_graph=graph,
        mcp_url=isolated_mcp_agent_backend["mcp_url"],
        mcp_access_token=isolated_mcp_agent_backend["agent_token"],
        mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
    )
    assert [step["node"] for step in write_inv_res["trace"]] == [
        "receive_question",
        "lookup_inventory",
        "tool_fallback",
    ]
    assert write_inv_res["trace"][1]["output_preview"]["error_kind"] == "read_only_violation"
    assert "No pude confirmar" in write_inv_res["answer"]

    # Caso D: Timeout en transporte MCP
    def _timeout_factory(
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: httpx.Auth | None = None,
    ) -> httpx.AsyncClient:
        def _handler(_req: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("Simulated MCP timeout")

        return httpx.AsyncClient(
            transport=httpx.MockTransport(_handler),
            headers=headers,
            timeout=timeout,
            auth=auth,
        )

    timeout_res = run_support_agent(
        "¿Estado del ticket #482?",
        thread_id="eval-mcp-timeout",
        compiled_graph=graph,
        mcp_url=isolated_mcp_agent_backend["mcp_url"],
        mcp_access_token=isolated_mcp_agent_backend["agent_token"],
        mcp_httpx_client_factory=_timeout_factory,
    )
    assert [step["node"] for step in timeout_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "tool_fallback",
    ]
    assert timeout_res["trace"][1]["output_preview"]["error_kind"] == "timeout"
    assert "Estado: open" not in timeout_res["answer"]


def test_eval_4_mcp_inventory_hybrid_status_transition_and_direct_deprecation(
    isolated_mcp_agent_backend: dict[str, Any],
) -> None:
    """Verifica inventario solo lectura vía MCP, transición `PATCH /status`, híbrido MCP+RAG y deprecación directa."""
    graph = build_support_agent_graph()

    # 1. Las antiguas tools HTTP directas deben estar explícitamente deshabilitadas (no hay segundo camino)
    assert isinstance(TOOL_TIMEOUT_SECONDS, (int, float))
    with pytest.warns(DeprecationWarning), pytest.raises(RuntimeError, match="MCP"):
        lookup_incident_tickets()
    with pytest.warns(DeprecationWarning), pytest.raises(RuntimeError, match="MCP"):
        lookup_inventory_stock()

    # 2. Inventario solo lectura vía MCP (`120 - 35 = 85 unidades`)
    inv_res = run_support_agent(
        "¿Tenemos stock del SKU TF-BOX-01 en Zaragoza?",
        thread_id="eval-mcp-inventory-zgz",
        compiled_graph=graph,
        mcp_url=isolated_mcp_agent_backend["mcp_url"],
        mcp_access_token=isolated_mcp_agent_backend["agent_token"],
        mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
    )
    assert [step["node"] for step in inv_res["trace"]] == [
        "receive_question",
        "lookup_inventory",
        "generate_tool_answer",
    ]
    assert inv_res["sources_used"] == ["mcp_inventory"]
    assert "TF-BOX-01" in inv_res["answer"]
    assert "85 unidades" in inv_res["answer"]

    # 3. Actualización de estado vía MCP (`PATCH /api/incidents/{id}/status`)
    upd_res = run_support_agent(
        "Cambia el estado del ticket 482 a in_progress",
        thread_id="eval-mcp-update-status",
        compiled_graph=graph,
        mcp_url=isolated_mcp_agent_backend["mcp_url"],
        mcp_access_token=isolated_mcp_agent_backend["agent_token"],
        mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
    )
    assert [step["node"] for step in upd_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "generate_tool_answer",
    ]
    assert upd_res["trace"][1]["output_preview"]["mcp_tool"] == "update_incident_ticket_status"
    assert "in_progress" in upd_res["answer"]

    # 4. Flujo híbrido autónomo: MCP Tickets + RAG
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
                "El ticket #482 está in_progress en zaragoza_warehouse y el SLA de inspección por daño es de 24h."
            ),
        ),
    ):
        hybrid_res = run_support_agent(
            "¿En qué estado está el ticket 482 y cuál es el SLA aplicable a daños?",
            thread_id="eval-mcp-hybrid",
            compiled_graph=graph,
            mcp_url=isolated_mcp_agent_backend["mcp_url"],
            mcp_access_token=isolated_mcp_agent_backend["agent_token"],
            mcp_httpx_client_factory=isolated_mcp_agent_backend["mcp_factory"],
        )

    assert [step["node"] for step in hybrid_res["trace"]] == [
        "receive_question",
        "lookup_incident",
        "retrieve_context",
        "generate_answer",
    ]
    assert hybrid_res["sources_used"] == ["mcp_incidents", "rag_knowledge"]
    assert "482" in hybrid_res["answer"]
    assert "24h" in hybrid_res["answer"]
