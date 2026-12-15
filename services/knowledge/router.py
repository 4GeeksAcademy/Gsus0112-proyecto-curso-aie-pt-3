"""Router HTTP de consulta RAG (`services/knowledge/router.py`).

Expone `POST /knowledge/query` delegando toda la lógica de recuperación y generación a
`data/pipelines/rag.py` (`query()`) sin duplicar lógica en FastAPI ni exponer chunks crudos.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, status

from data.pipelines.rag import query as run_rag_query

from .schemas import KnowledgeQueryRequest, KnowledgeQueryResponse

router = APIRouter(prefix="/knowledge", tags=["Knowledge"])
logger = logging.getLogger("trackflow.knowledge")


@router.post(
    "/query",
    response_model=KnowledgeQueryResponse,
    status_code=status.HTTP_200_OK,
)
def query_knowledge_base(payload: KnowledgeQueryRequest) -> KnowledgeQueryResponse:
    """Responde una pregunta comercial usando el pipeline RAG sobre `trackflow_knowledge`."""
    question_clean = payload.question.strip()
    if not question_clean:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="La pregunta no puede estar vacía.",
        )

    try:
        generated_answer = run_rag_query(question_clean)
    except RuntimeError as exc:
        logger.warning("Configuración RAG incompleta: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc
    except Exception as exc:
        logger.error("Error consultando base de conocimiento RAG: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="No se pudo consultar la base de conocimiento en este momento.",
        ) from exc

    return KnowledgeQueryResponse(answer=generated_answer)
