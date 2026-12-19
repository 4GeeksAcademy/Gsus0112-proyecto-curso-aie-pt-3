"""Estado mínimo explícito y almacenamiento consultable de traces (`services/agent/state.py`).

Decisión arquitectónica (Hito 8 — Parte 1 de 2):
- El estado `AgentState` contiene únicamente lo mínimo indispensable para tomar decisiones de
  enrutamiento entre nodos y generar la respuesta fundamentada: `question`, `is_valid_question`,
  `retrieved_context`, `answer`, `error` y `trace`.
- No arrastra historial completo de conversación multi-turno: cada ejecución es una consulta
  puntual trazable de forma independiente (la Parte 2 añadirá nodos de herramientas sobre este
  mismo grafo sin reescribirlo).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import operator
from pathlib import Path
from typing import Annotated, Any, TypedDict

REPO_ROOT = Path(__file__).resolve().parents[2]
AGENT_TRACES_DIR = REPO_ROOT / "data" / "eval" / "agent_traces"

_TRACE_MEMORY_STORE: dict[str, dict[str, Any]] = {}


class AgentTraceStep(TypedDict):
    """Registro estructurado de ejecución por nodo para auditoría y evals."""

    step: int
    node: str
    timestamp: str
    duration_ms: float
    summary: str
    output_preview: dict[str, Any]


class AgentState(TypedDict, total=False):
    """Estado mínimo que viaja entre nodos del grafo de soporte TrackFlow."""

    question: str
    raw_question: str
    is_valid_question: bool
    route_plan: list[str]
    retrieved_context: list[dict[str, Any]]
    memory_hits: list[dict[str, Any]]
    incident_result: dict[str, Any] | None
    inventory_result: dict[str, Any] | None
    pending_memory_proposal: dict[str, Any] | None
    memory_resolution: dict[str, Any] | None
    memory_resolution_prefix: str | None
    guardrail_block: dict[str, Any] | None
    triggered_guardrails: Annotated[list[str], operator.add]
    sources_used: Annotated[list[str], operator.add]
    answer: str
    error: str | None
    trace: Annotated[list[AgentTraceStep], operator.add]


def make_trace_step(
    *,
    existing_trace: list[AgentTraceStep] | None,
    node: str,
    duration_ms: float,
    summary: str,
    output_preview: dict[str, Any],
) -> AgentTraceStep:
    """Construye un registro inmutable de trace ordenado secuencialmente."""
    step_num = len(existing_trace or []) + 1
    return AgentTraceStep(
        step=step_num,
        node=node,
        timestamp=datetime.now(timezone.utc).isoformat(),
        duration_ms=round(duration_ms, 2),
        summary=summary,
        output_preview=output_preview,
    )


def save_agent_trace(
    thread_id: str,
    trace_payload: dict[str, Any],
    *,
    traces_dir: Path = AGENT_TRACES_DIR,
) -> Path:
    """Persiste el trace en memoria y en JSON para inspección posterior."""
    _TRACE_MEMORY_STORE[thread_id] = trace_payload
    traces_dir.mkdir(parents=True, exist_ok=True)
    safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in thread_id)
    out_path = traces_dir / f"{safe_id}.json"
    out_path.write_text(
        json.dumps(trace_payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return out_path


def get_agent_trace(
    thread_id: str,
    *,
    traces_dir: Path = AGENT_TRACES_DIR,
) -> dict[str, Any] | None:
    """Recupera un trace previo por `thread_id` desde memoria o disco."""
    if thread_id in _TRACE_MEMORY_STORE:
        return _TRACE_MEMORY_STORE[thread_id]
    safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in thread_id)
    candidate = traces_dir / f"{safe_id}.json"
    if candidate.exists():
        loaded = json.loads(candidate.read_text(encoding="utf-8"))
        _TRACE_MEMORY_STORE[thread_id] = loaded
        return loaded
    return None
