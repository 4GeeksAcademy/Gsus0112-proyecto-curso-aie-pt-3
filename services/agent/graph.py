"""Grafo LangGraph compilado, con checkpointing y tracing (`services/agent/graph.py`).

Flujo explícito de estados:
    START
      └─▶ receive_question
            ├─ (is_valid_question=False) ─▶ invalid_question ─▶ END
            └─ (is_valid_question=True)  ─▶ retrieve_context  [reutiliza data.pipelines.rag.retrieve]
                                              ├─ (context == []) ─▶ no_context_fallback ─▶ END
                                              └─ (context != []) ─▶ generate_answer     [reutiliza data.pipelines.rag.generate_answer] ─▶ END

Reglas clave cumplidas:
- El grafo se compila explícitamente en tiempo de construcción (`build_support_agent_graph()`) antes
  de cualquier ejecución, detectando errores estructurales de grafo/nodos/aristas de inmediato.
- Ningún nodo llama al `query()` monolítico: `retrieve_context` llama a `retrieve()` y
  `generate_answer` consume directamente ese contexto vía `generate_answer(question, context)`.
- Cada transición de estado se guarda mediante `MemorySaver` (checkpointing por `thread_id`).
"""

from __future__ import annotations

import logging
import time
from typing import Any, Literal
import uuid

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

import data.pipelines.rag as rag_pipeline
from data.pipelines.rag import NO_CONTEXT_ANSWER

from .state import (
    AGENT_TRACES_DIR,
    AgentState,
    make_trace_step,
    save_agent_trace,
)

logger = logging.getLogger("trackflow.agent")

INVALID_QUESTION_MESSAGE = (
    "La pregunta enviada está vacía o no es válida. Por favor formula una consulta "
    "específica sobre políticas, SLAs, transportistas o tarifas de almacenamiento de TrackFlow."
)


def receive_question_node(state: AgentState) -> dict[str, Any]:
    """Nodo 1: valida y normaliza la pregunta entrante antes de consultar Qdrant."""
    t0 = time.perf_counter()
    raw_q = state.get("question", "")
    cleaned_q = raw_q.strip() if isinstance(raw_q, str) else ""
    is_valid = len(cleaned_q) >= 2
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="receive_question",
        duration_ms=duration_ms,
        summary="Pregunta validada" if is_valid else "Pregunta vacía o inválida",
        output_preview={"question": cleaned_q, "is_valid_question": is_valid},
    )
    return {
        "question": cleaned_q,
        "is_valid_question": is_valid,
        "error": None if is_valid else INVALID_QUESTION_MESSAGE,
        "trace": [step],
    }


def retrieve_context_node(state: AgentState) -> dict[str, Any]:
    """Nodo 2: invoca `data.pipelines.rag.retrieve()` directamente sin duplicar lógica."""
    t0 = time.perf_counter()
    question = state["question"]
    chunks = rag_pipeline.retrieve(query=question)
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="retrieve_context",
        duration_ms=duration_ms,
        summary=f"Recuperados {len(chunks)} fragmentos sobre umbral mínimo",
        output_preview={
            "chunks_count": len(chunks),
            "sources": [
                {
                    "source_document": ch.get("source_document"),
                    "section": ch.get("section"),
                    "score": ch.get("score"),
                }
                for ch in chunks
            ],
        },
    )
    return {
        "retrieved_context": chunks,
        "trace": [step],
    }


def generate_answer_node(state: AgentState) -> dict[str, Any]:
    """Nodo 3: invoca `data.pipelines.rag.generate_answer(question, context)` con el contexto recuperado."""
    t0 = time.perf_counter()
    question = state["question"]
    context = state.get("retrieved_context", [])
    answer = rag_pipeline.generate_answer(question=question, context=context)
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="generate_answer",
        duration_ms=duration_ms,
        summary="Respuesta generada con LLM a partir del contexto recuperado",
        output_preview={
            "answer_length": len(answer),
            "answer_preview": answer[:160],
        },
    )
    return {
        "answer": answer,
        "error": None,
        "trace": [step],
    }


def no_context_fallback_node(state: AgentState) -> dict[str, Any]:
    """Nodo 4: responde con honestidad cuando ningún chunk supera el umbral de similitud."""
    t0 = time.perf_counter()
    duration_ms = (time.perf_counter() - t0) * 1000.0
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="no_context_fallback",
        duration_ms=duration_ms,
        summary="Sin contexto por encima de min_score; activada respuesta honesta sin LLM",
        output_preview={"answer_preview": NO_CONTEXT_ANSWER[:160]},
    )
    return {
        "answer": NO_CONTEXT_ANSWER,
        "error": None,
        "trace": [step],
    }


def invalid_question_node(state: AgentState) -> dict[str, Any]:
    """Nodo 5: finaliza cleanly si la pregunta está vacía sin consultar Qdrant ni LLM."""
    t0 = time.perf_counter()
    duration_ms = (time.perf_counter() - t0) * 1000.0
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="invalid_question",
        duration_ms=duration_ms,
        summary="Flujo detenido por pregunta vacía o inválida",
        output_preview={"error": INVALID_QUESTION_MESSAGE},
    )
    return {
        "answer": INVALID_QUESTION_MESSAGE,
        "error": INVALID_QUESTION_MESSAGE,
        "trace": [step],
    }


def route_after_receive(state: AgentState) -> Literal["retrieve_context", "invalid_question"]:
    """Arista condicional: solo busca en Qdrant si la pregunta es válida."""
    return "retrieve_context" if state.get("is_valid_question") else "invalid_question"


def route_after_retrieve(state: AgentState) -> Literal["generate_answer", "no_context_fallback"]:
    """Arista condicional: solo invoca LLM si hay contexto recuperado sobre el umbral."""
    chunks = state.get("retrieved_context") or []
    return "generate_answer" if len(chunks) > 0 else "no_context_fallback"


def build_support_agent_graph(checkpointer: Any | None = None) -> Any:
    """Construye y compila explícitamente el grafo LangGraph con checkpointing habilitado."""
    workflow = StateGraph(AgentState)

    workflow.add_node("receive_question", receive_question_node)
    workflow.add_node("retrieve_context", retrieve_context_node)
    workflow.add_node("generate_answer", generate_answer_node)
    workflow.add_node("no_context_fallback", no_context_fallback_node)
    workflow.add_node("invalid_question", invalid_question_node)

    workflow.add_edge(START, "receive_question")
    workflow.add_conditional_edges(
        "receive_question",
        route_after_receive,
        {
            "retrieve_context": "retrieve_context",
            "invalid_question": "invalid_question",
        },
    )
    workflow.add_conditional_edges(
        "retrieve_context",
        route_after_retrieve,
        {
            "generate_answer": "generate_answer",
            "no_context_fallback": "no_context_fallback",
        },
    )
    workflow.add_edge("generate_answer", END)
    workflow.add_edge("no_context_fallback", END)
    workflow.add_edge("invalid_question", END)

    active_checkpointer = checkpointer if checkpointer is not None else MemorySaver()
    return workflow.compile(checkpointer=active_checkpointer)


# Grafo compilado en tiempo de carga del módulo (falla temprano si hay error estructural)
default_checkpointer = MemorySaver()
compiled_support_agent = build_support_agent_graph(checkpointer=default_checkpointer)


def run_support_agent(
    question: str,
    *,
    thread_id: str | None = None,
    compiled_graph: Any | None = None,
    persist_trace: bool = True,
) -> dict[str, Any]:
    """Ejecuta el grafo compilado, inspecciona checkpoints y guarda el trace consultable."""
    graph = compiled_graph if compiled_graph is not None else compiled_support_agent
    active_thread_id = (thread_id or "").strip() or f"trace-{uuid.uuid4()}"
    config = {"configurable": {"thread_id": active_thread_id}}

    final_state = graph.invoke(
        {"question": question, "trace": []},
        config=config,
    )

    # Extraer conteo de checkpoints guardados por LangGraph en esta corrida
    history_snapshots = list(graph.get_state_history(config))
    checkpoint_nodes = [
        {
            "checkpoint_id": snap.config.get("configurable", {}).get("checkpoint_id"),
            "next_nodes": list(snap.next),
        }
        for snap in history_snapshots
    ]

    result_payload: dict[str, Any] = {
        "thread_id": active_thread_id,
        "question": final_state.get("question", ""),
        "answer": final_state.get("answer", ""),
        "error": final_state.get("error"),
        "checkpoints_count": len(history_snapshots),
        "checkpoints": checkpoint_nodes,
        "trace": final_state.get("trace", []),
    }

    if persist_trace:
        save_agent_trace(active_thread_id, result_payload, traces_dir=AGENT_TRACES_DIR)
        logger.info(
            "Agent run thread_id=%s nodes=%s checkpoints=%d",
            active_thread_id,
            [step["node"] for step in result_payload["trace"]],
            result_payload["checkpoints_count"],
        )

    return result_payload
