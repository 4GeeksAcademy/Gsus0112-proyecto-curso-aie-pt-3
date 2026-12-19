"""Esquemas Pydantic para el agente LangGraph en FastAPI (`services/agent/schemas.py`)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class AgentTraceStepSchema(BaseModel):
    """Paso individual dentro del trace de ejecución del grafo."""

    step: int = Field(ge=1)
    node: str
    timestamp: str
    duration_ms: float = Field(ge=0.0)
    summary: str
    output_preview: dict[str, Any]


class AgentQueryRequest(BaseModel):
    """Cuerpo de petición para `POST /agent/query`."""

    model_config = ConfigDict(extra="forbid")

    question: str = Field(
        max_length=1500,
        description="Pregunta comercial o de soporte para el grafo LangGraph.",
    )
    thread_id: str | None = Field(
        default=None,
        max_length=120,
        description="Identificador opcional para checkpointing y consulta posterior del trace.",
    )


class AgentQueryResponse(BaseModel):
    """Respuesta del agente con respuesta final, memoria propuesta/resuelta, fuentes y trace."""

    thread_id: str
    answer: str
    error: str | None = None
    sources_used: list[str] = Field(default_factory=list)
    pending_memory_proposal: dict[str, Any] | None = None
    memory_resolution: dict[str, Any] | None = None
    checkpoints_count: int = Field(ge=1)
    trace: list[AgentTraceStepSchema]


class AgentTraceResponse(BaseModel):
    """Vista consultable del trace guardado para un `thread_id`."""

    thread_id: str
    question: str
    answer: str
    error: str | None = None
    sources_used: list[str] = Field(default_factory=list)
    pending_memory_proposal: dict[str, Any] | None = None
    memory_resolution: dict[str, Any] | None = None
    checkpoints_count: int = Field(ge=1)
    trace: list[AgentTraceStepSchema]
