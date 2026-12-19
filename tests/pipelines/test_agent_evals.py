"""Evaluaciones del agente LangGraph (tracing, orden de nodos, checkpointing y anclaje RAG)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import START, StateGraph

import data.pipelines.rag as rag_pipeline
from data.pipelines.rag import NO_CONTEXT_ANSWER
from data.process.rag import setup
from services.agent.graph import (
    INVALID_QUESTION_MESSAGE,
    build_support_agent_graph,
    run_support_agent,
)
from services.agent.state import AgentState, get_agent_trace
from tests.pipelines.test_rag import _FakeEmbeddingClient, _FakeLLMClient, _InMemoryQdrantStub
from tests.test_serialization_audit import _asgi_json


@pytest.fixture()
def isolated_trace_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    traces_dir = tmp_path / "agent_traces"
    monkeypatch.setattr("services.agent.graph.AGENT_TRACES_DIR", traces_dir)
    monkeypatch.setattr("services.agent.state.AGENT_TRACES_DIR", traces_dir)
    monkeypatch.setenv("AGENT_MEMORY_DB_PATH", str(tmp_path / "test_agent_memory.db"))
    return traces_dir


def test_eval_1_trace_order_node_separation_and_no_monolithic_query(
    isolated_trace_dir: Path,
) -> None:
    """Eval 1: `retrieve` se ejecuta antes que `generate_answer` sin llamar a `query()` monolítico."""
    call_sequence: list[str] = []
    expected_chunks = [
        {
            "company": "trackflow",
            "source_document": "returns-policy",
            "section": "Ventana de devolución estándar",
            "language": "es",
            "chunk_index": 1,
            "text": "Ventana de devolución estándar: 30 días desde la entrega.",
            "score": 0.66,
        }
    ]

    def _mock_retrieve(*, query: str) -> list[dict[str, Any]]:
        call_sequence.append(f"retrieve:{query}")
        return expected_chunks

    def _mock_generate_answer(*, question: str, context: list[dict[str, Any]]) -> str:
        call_sequence.append(f"generate_answer:{len(context)}")
        assert context == expected_chunks
        return "La ventana de devolución estándar de TrackFlow es de 30 días desde la entrega."

    graph = build_support_agent_graph(checkpointer=MemorySaver())
    with (
        patch.object(rag_pipeline, "retrieve", side_effect=_mock_retrieve),
        patch.object(rag_pipeline, "generate_answer", side_effect=_mock_generate_answer),
        patch.object(rag_pipeline, "query") as monolithic_spy,
    ):
        result = run_support_agent(
            "¿Cuál es la ventana de devolución estándar?",
            thread_id="eval-trace-order-001",
            compiled_graph=graph,
        )

    assert call_sequence == [
        "retrieve:¿Cuál es la ventana de devolución estándar?",
        "generate_answer:1",
    ]
    monolithic_spy.assert_not_called()

    node_order = [step["node"] for step in result["trace"]]
    assert node_order == ["receive_question", "retrieve_context", "generate_answer"]
    assert result["checkpoints_count"] >= 4

    # El trace debe poder consultarse después de la corrida (memoria/disco y endpoint)
    persisted = get_agent_trace("eval-trace-order-001", traces_dir=isolated_trace_dir)
    assert persisted is not None
    assert [s["node"] for s in persisted["trace"]] == node_order


def test_eval_2_answers_remain_anchored_to_trackflow_briefing(
    isolated_trace_dir: Path,
) -> None:
    """Eval 2: respuestas siguen ancladas a los documentos y restricciones de `trackflow-BRIEFING.md`."""
    qdrant = _InMemoryQdrantStub()
    emb = _FakeEmbeddingClient()
    setup(qdrant_client=qdrant, embedding_client=emb)

    graph = build_support_agent_graph(checkpointer=MemorySaver())
    real_retrieve = rag_pipeline.retrieve
    real_generate_answer = rag_pipeline.generate_answer

    def _stub_retrieve(*, query: str) -> list[dict[str, Any]]:
        return real_retrieve(
            query=query,
            k=3,
            min_score=0.25,
            qdrant_client=qdrant,
            embedding_client=emb,
        )

    # Caso A: Pregunta de pico de demanda (Black Friday) -> anclada en sla-delivery
    llm_black_friday = _FakeLLMClient(
        "No garantizamos el SLA del 90% en días de alta demanda como Black Friday; "
        "los tiempos pueden extenderse hasta un 40% adicional (sla-delivery)."
    )
    with (
        patch.object(rag_pipeline, "retrieve", side_effect=_stub_retrieve),
        patch.object(
            rag_pipeline,
            "generate_answer",
            side_effect=lambda *, question, context: real_generate_answer(
                question=question,
                context=context,
                llm_client=llm_black_friday,
                chat_model="fake-chat-model",
            ),
        ),
    ):
        res_sla = run_support_agent(
            "¿Garantizan el SLA del 90% durante Black Friday?",
            thread_id="eval-anchor-bf",
            compiled_graph=graph,
        )

    assert "40%" in res_sla["answer"]
    assert "sla-delivery" in [
        s["source_document"] for s in res_sla["trace"][1]["output_preview"]["sources"]
    ]

    # Caso B: Descuento de almacenamiento (> 50 m³) -> anclado en storage-pricing + Miguel Torres
    llm_storage = _FakeLLMClient(
        "La tarifa estándar es 18 USD/m³ en Los Ángeles y 16 EUR/m³ en Zaragoza; "
        "cualquier descuento por más de 50 m³ requiere aprobación de Miguel Torres."
    )
    with (
        patch.object(rag_pipeline, "retrieve", side_effect=_stub_retrieve),
        patch.object(
            rag_pipeline,
            "generate_answer",
            side_effect=lambda *, question, context: real_generate_answer(
                question=question,
                context=context,
                llm_client=llm_storage,
                chat_model="fake-chat-model",
            ),
        ),
    ):
        res_storage = run_support_agent(
            "Un cliente con 60 metros cúbicos pide descuento de almacenamiento.",
            thread_id="eval-anchor-storage",
            compiled_graph=graph,
        )

    assert "Miguel Torres" in res_storage["answer"]
    assert "storage-pricing" in [
        s["source_document"] for s in res_storage["trace"][1]["output_preview"]["sources"]
    ]


def test_eval_3_conditional_routing_invalid_question_and_no_context_fallback(
    isolated_trace_dir: Path,
) -> None:
    """Eval 3: aristas condicionales enrutan pregunta vacía y falta de contexto sin forzar LLM."""
    graph = build_support_agent_graph(checkpointer=MemorySaver())

    # 3a. Pregunta vacía -> `receive_question -> invalid_question` sin tocar retrieve()
    with patch.object(rag_pipeline, "retrieve") as retrieve_spy:
        empty_res = run_support_agent("   ", thread_id="eval-empty-q", compiled_graph=graph)

    retrieve_spy.assert_not_called()
    assert [s["node"] for s in empty_res["trace"]] == ["receive_question", "invalid_question"]
    assert empty_res["answer"] == INVALID_QUESTION_MESSAGE
    assert empty_res["error"] == INVALID_QUESTION_MESSAGE

    # 3b. Sin chunks sobre umbral -> `receive_question -> retrieve_context -> no_context_fallback` sin LLM
    with (
        patch.object(rag_pipeline, "retrieve", return_value=[]),
        patch.object(rag_pipeline, "generate_answer") as gen_spy,
    ):
        no_ctx_res = run_support_agent(
            "¿Cuál es la receta de la paella valenciana?",
            thread_id="eval-no-ctx",
            compiled_graph=graph,
        )

    gen_spy.assert_not_called()
    assert [s["node"] for s in no_ctx_res["trace"]] == [
        "receive_question",
        "retrieve_context",
        "no_context_fallback",
    ]
    assert no_ctx_res["answer"] == NO_CONTEXT_ANSWER


def test_structural_compile_validation_minimal_state_and_http_endpoint(
    isolated_trace_dir: Path,
) -> None:
    """Valida fallo en compilación estructural, estado mínimo y endpoint `POST /agent/query`."""
    # 1. Estado mínimo explícito (sin lista de historial conversacional multi-turno)
    assert set(AgentState.__annotations__.keys()) == {
        "question",
        "raw_question",
        "is_valid_question",
        "route_plan",
        "retrieved_context",
        "memory_hits",
        "incident_result",
        "inventory_result",
        "pending_memory_proposal",
        "memory_resolution",
        "memory_resolution_prefix",
        "guardrail_block",
        "triggered_guardrails",
        "sources_used",
        "answer",
        "error",
        "trace",
    }

    # 2. Compilar un grafo mal cableado debe fallar explícitamente en tiempo de build
    bad_graph = StateGraph(AgentState)
    bad_graph.add_node("only_node", lambda s: s)
    bad_graph.add_edge(START, "non_existent_node")
    with pytest.raises(ValueError):
        bad_graph.compile()

    # 3. POST /agent/query expone respuesta + trace y GET /agent/traces/{thread_id} permite consultarlo
    with (
        patch.object(
            rag_pipeline,
            "retrieve",
            return_value=[
                {
                    "company": "trackflow",
                    "source_document": "carrier-coverage",
                    "section": "Cobertura España (Zaragoza)",
                    "language": "es",
                    "chunk_index": 1,
                    "text": "SEUR: mejor cobertura en zonas rurales de Aragón.",
                    "score": 0.64,
                }
            ],
        ),
        patch.object(
            rag_pipeline,
            "generate_answer",
            return_value="SEUR ofrece la mejor cobertura en zonas rurales de Aragón.",
        ),
    ):
        status_code, body = _asgi_json(
            "POST",
            "/agent/query",
            json_body={"question": "¿Qué transportista cubre mejor Aragón rural?", "thread_id": "http-trace-1"},
        )

    assert status_code == 200
    assert body["thread_id"] == "http-trace-1"
    assert "SEUR" in body["answer"]
    assert [step["node"] for step in body["trace"]] == [
        "receive_question",
        "retrieve_context",
        "generate_answer",
    ]

    trace_status, trace_body = _asgi_json("GET", "/agent/traces/http-trace-1")
    assert trace_status == 200
    assert trace_body["thread_id"] == "http-trace-1"
    assert len(trace_body["trace"]) == 3

    # 4. Ante fallo interno en un nodo, el endpoint oculta el stack trace y devuelve mensaje limpio
    with patch("services.agent.router.run_support_agent", side_effect=Exception("raw secret traceback")):
        err_status, err_body = _asgi_json(
            "POST",
            "/agent/query",
            json_body={"question": "¿Cuál es el SLA?"},
        )
    assert err_status == 503
    assert "raw secret traceback" not in err_body["detail"]
    assert "Traceback" not in err_body["detail"]
