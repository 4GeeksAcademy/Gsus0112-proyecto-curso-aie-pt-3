"""Router FastAPI del agente LangGraph (`services/agent/router.py`).

Expone:
- `POST /agent/query`: invoca el grafo compilado sin duplicar lógica de negocio y oculta stack traces.
- `GET /agent/traces/{thread_id}`: consulta el trace persistido de cualquier ejecución previa.
"""

from __future__ import annotations

import logging

from typing import Any

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel

from .graph import run_support_agent
from .harness import get_guardrail_summary
from .memory_store import MemoryStore
from .schemas import (
    AgentQueryRequest,
    AgentQueryResponse,
    AgentTraceResponse,
    GuardrailSummaryResponse,
)
from .state import get_agent_trace

router = APIRouter(prefix="/agent", tags=["Agent"])
logger = logging.getLogger("trackflow.agent.api")


@router.post(
    "/query",
    response_model=AgentQueryResponse,
    status_code=status.HTTP_200_OK,
)
def query_support_agent(payload: AgentQueryRequest) -> AgentQueryResponse:
    """Ejecuta el grafo LangGraph compilado de TrackFlow y devuelve respuesta + trace."""
    try:
        outcome = run_support_agent(
            payload.question,
            thread_id=payload.thread_id,
            session_role=payload.session_role,
            authorized_order_ids=payload.authorized_order_ids,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Solicitud inválida para el agente: {exc}",
        ) from exc
    except RuntimeError as exc:
        logger.warning("Dependencia de agente no disponible: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="El servicio de conocimiento del agente no está disponible temporalmente.",
        ) from exc
    except Exception as exc:
        logger.exception("Fallo interno ejecutando grafo LangGraph: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Ocurrió un error procesando la consulta en el agente. Inténtalo nuevamente.",
        ) from exc

    return AgentQueryResponse(
        thread_id=outcome["thread_id"],
        answer=outcome["answer"],
        error=outcome.get("error"),
        sources_used=outcome.get("sources_used", []),
        triggered_guardrails=outcome.get("triggered_guardrails", []),
        pending_memory_proposal=outcome.get("pending_memory_proposal"),
        memory_resolution=outcome.get("memory_resolution"),
        checkpoints_count=outcome["checkpoints_count"],
        trace=outcome["trace"],
    )


@router.get(
    "/traces/{thread_id}",
    response_model=AgentTraceResponse,
    status_code=status.HTTP_200_OK,
)
def read_agent_trace(thread_id: str) -> AgentTraceResponse:
    """Recupera el trace consultable de una corrida previa identificada por `thread_id`."""
    record = get_agent_trace(thread_id)
    if record is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No se encontró un trace registrado para thread_id='{thread_id}'.",
        )
    return AgentTraceResponse(
        thread_id=record["thread_id"],
        question=record["question"],
        answer=record["answer"],
        error=record.get("error"),
        sources_used=record.get("sources_used", []),
        triggered_guardrails=record.get("triggered_guardrails", []),
        pending_memory_proposal=record.get("pending_memory_proposal"),
        memory_resolution=record.get("memory_resolution"),
        checkpoints_count=record["checkpoints_count"],
        trace=record["trace"],
    )


class MemoryListResponse(BaseModel):
    count: int
    memories: list[dict[str, Any]]


class MemoryAuditResponse(BaseModel):
    count: int
    events: list[dict[str, Any]]


class MemoryConsolidateResponse(BaseModel):
    expired_proposals_discarded: int
    expired_memories_removed: int
    evicted_for_capacity: int


@router.get("/memories", response_model=MemoryListResponse)
def list_consolidated_memories() -> MemoryListResponse:
    """Lista las memorias operativas consolidadas vigentes (interfaz explícita de lectura)."""
    rows = MemoryStore().list_memories()
    return MemoryListResponse(count=len(rows), memories=rows)


@router.get("/memory-audit", response_model=MemoryAuditResponse)
def list_memory_audit_events(
    thread_id: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> MemoryAuditResponse:
    """Lista el registro auditable de propuestas y decisiones (aprobadas, rechazadas o descartadas)."""
    events = MemoryStore().list_audit_events(thread_id=thread_id, limit=limit)
    return MemoryAuditResponse(count=len(events), events=events)


@router.post("/memory/consolidate", response_model=MemoryConsolidateResponse)
def trigger_memory_consolidation() -> MemoryConsolidateResponse:
    """Ejecuta limpieza TTL y consolidación acotada de la memoria operativa."""
    stats = MemoryStore().consolidate_and_cleanup()
    return MemoryConsolidateResponse(**stats)


@router.get("/guardrails/summary", response_model=GuardrailSummaryResponse)
def read_guardrails_summary() -> GuardrailSummaryResponse:
    """Devuelve resumen de activaciones de guardrails por tipo de fallo (`security|content|structural`)."""
    summary = get_guardrail_summary()
    return GuardrailSummaryResponse(**summary)
