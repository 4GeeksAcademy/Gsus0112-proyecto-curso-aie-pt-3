"""Esquemas Pydantic de entrada y salida para `POST /knowledge/query`."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class KnowledgeQueryRequest(BaseModel):
    """Petición de consulta en lenguaje natural para el asistente comercial TrackFlow."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(
        min_length=2,
        max_length=1500,
        description="Pregunta comercial o operativa sobre políticas, SLAs, tarifas o transportistas.",
    )


class KnowledgeQueryResponse(BaseModel):
    """Respuesta generada por el LLM a partir del contexto recuperado (sin chunks crudos)."""

    answer: str
