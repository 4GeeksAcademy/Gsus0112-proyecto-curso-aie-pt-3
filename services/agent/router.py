"""Router FastAPI del agente LangGraph (`services/agent/router.py`).

Expone:
- `POST /agent/query`: invoca el grafo compilado sin duplicar lógica de negocio y oculta stack traces.
- `GET /agent/traces/{thread_id}`: consulta el trace persistido de cualquier ejecución previa.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, status

from .graph import run_support_agent
from .schemas import AgentQueryRequest, AgentQueryResponse, AgentTraceResponse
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
        checkpoints_count=record["checkpoints_count"],
        trace=record["trace"],
    )
