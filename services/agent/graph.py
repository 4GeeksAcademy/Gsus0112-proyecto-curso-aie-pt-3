"""Grafo LangGraph compilado, con enrutamiento autónomo, tools externas y tracing (`services/agent/graph.py`).

Flujo explícito de estados (Partes 1 y 2):
    START
      └─▶ receive_question  (valida pregunta + decide route_plan autónomo: rag / incident_tool / inventory_tool)
            ├─ (is_valid_question=False)       ─▶ invalid_question ─▶ END
            ├─ (route_plan comienza con ticket) ─▶ lookup_incident
            │     ├─ (falta inventory_tool)     ─▶ lookup_inventory
            │     ├─ (falta rag)                ─▶ retrieve_context
            │     ├─ (incident_result.found)    ─▶ generate_tool_answer ─▶ END
            │     └─ (fallo / timeout / 404)    ─▶ tool_fallback        ─▶ END
            ├─ (route_plan comienza con stock)  ─▶ lookup_inventory
            │     ├─ (falta rag)                ─▶ retrieve_context
            │     ├─ (inventory_result.found)   ─▶ generate_tool_answer ─▶ END
            │     └─ (fallo / timeout / 404)    ─▶ tool_fallback        ─▶ END
            └─ (route_plan == ["rag"])          ─▶ retrieve_context
                  ├─ (chunks o tool ok)         ─▶ generate_answer      ─▶ END
                  └─ (sin contexto ni tool ok)  ─▶ no_context_fallback  ─▶ END

Reglas clave cumplidas:
- El grafo se compila explícitamente en tiempo de construcción (`build_support_agent_graph()`) antes
  de cualquier ejecución.
- Cada tool tiene una única responsabilidad (`lookup_incident_tickets` vs `lookup_inventory_stock`),
  opera en modo solo lectura (`GET`) con timeout numérico explícito (`TOOL_TIMEOUT_SECONDS = 4.0`).
- Ningún nodo llama al `query()` monolítico: `retrieve_context` llama a `retrieve()` y
  `generate_answer` consume `generate_answer(question, context)`.
- Cada transición de estado se guarda mediante `MemorySaver` (checkpointing por `thread_id`).
"""

import logging
import re
import time
from typing import Any, Literal, Optional
import uuid

from langchain_core.runnables import RunnableConfig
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
from .tools import (
    TOOL_TIMEOUT_SECONDS,
    IncidentLookupInput,
    InventoryLookupInput,
    lookup_incident_tickets,
    lookup_inventory_stock,
)

logger = logging.getLogger("trackflow.agent")

INVALID_QUESTION_MESSAGE = (
    "La pregunta enviada está vacía o no es válida. Por favor formula una consulta "
    "específica sobre políticas, SLAs, transportistas, tarifas, tickets de incidencia o inventario de TrackFlow."
)

_INCIDENT_KEYWORDS_RE = re.compile(
    r"\b(ticket|tickets|incidencia|incidencias|incidente|incidentes|reclamo|reclamos)\b",
    re.IGNORECASE,
)
_HASH_TICKET_ID_RE = re.compile(r"#\s*(\d+)\b")
_EXPLICIT_TICKET_ID_RE = re.compile(
    r"(?:\b(?:ticket|incidencia|incidente|caso|id)\s*#?\s*|#\s*)(\d+)\b",
    re.IGNORECASE,
)
_INVENTORY_KEYWORDS_RE = re.compile(
    r"\b(stock|inventario|existencias|unidades|disponibilidad|sku|skus)\b"
    r"|\bproductos?\b.*\b(almac[eé]n|la|zaragoza|zgz|stock|disponibles)\b"
    r"|\b(hay|tenemos)\s+.*\b(cajas|palets|productos|unidades)\b",
    re.IGNORECASE,
)
_RAG_KEYWORDS_RE = re.compile(
    r"\b(pol[ií]tica|pol[ií]ticas|sla|slas|devoluci[oó]n|devoluciones|reembolso|garant[ií]a|"
    r"transportista|transportistas|cobertura|dhl|seur|fedex|ups|tarifa|tarifas|"
    r"almacenamiento|embalaje|preparaci[oó]n|procedimiento|procedimientos|protocolo|"
    r"norma|normativa|manual|regla|reglas|proceso|receta)\b",
    re.IGNORECASE,
)
_SKU_CODE_RE = re.compile(r"\b([A-Za-z]{2,}-[A-Za-z0-9]{1,}(?:-[A-Za-z0-9]+)*)\b")
_PRODUCT_PHRASE_RE = re.compile(
    r"(?:stock|inventario|unidades|disponibilidad|producto|sku)\s+"
    r"(?:de|del|para)?\s*[\"']?([a-zA-ZáéíóúñÁÉÍÓÚÑ0-9_-]+(?:\s+[a-zA-ZáéíóúñÁÉÍÓÚÑ0-9_-]+)?)",
    re.IGNORECASE,
)
_GENERIC_INVENTORY_WORDS = {
    "productos",
    "producto",
    "inventario",
    "stock",
    "almacen",
    "almacén",
    "unidades",
    "existencias",
    "todos",
    "todo",
    "en",
    "la",
    "zaragoza",
    "zgz",
    "los",
    "angeles",
    "ángeles",
}


def classify_route_plan(question: str) -> list[str]:
    """Decide automáticamente qué fuente(s) usar según el contenido de la pregunta."""
    needs_incident = bool(
        _INCIDENT_KEYWORDS_RE.search(question) or _HASH_TICKET_ID_RE.search(question)
    )
    needs_inventory = bool(_INVENTORY_KEYWORDS_RE.search(question))
    needs_rag = bool(_RAG_KEYWORDS_RE.search(question))

    plan: list[str] = []
    if needs_incident:
        plan.append("incident_tool")
    if needs_inventory:
        plan.append("inventory_tool")
    if needs_rag or not plan:
        plan.append("rag")
    return plan


def extract_incident_input(question: str) -> IncidentLookupInput:
    """Extrae `ticket_id` o filtros tipados desde la pregunta del usuario."""
    id_match = _EXPLICIT_TICKET_ID_RE.search(question)
    if id_match:
        return IncidentLookupInput(ticket_id=int(id_match.group(1)))

    lowered = question.lower()
    status_val: Literal["open", "in_progress", "resolved", "discarded"] | None = None
    if re.search(r"\b(abiert[oa]s?|open)\b", lowered):
        status_val = "open"
    elif re.search(r"\b(en\s+progreso|in_progress|progreso)\b", lowered):
        status_val = "in_progress"
    elif re.search(r"\b(cerrad[oa]s?|resuelt[oa]s?|resolved)\b", lowered):
        status_val = "resolved"
    elif re.search(r"\b(descartad[oa]s?|discarded)\b", lowered):
        status_val = "discarded"

    branch_val: (
        Literal[
            "central",
            "la_warehouse",
            "la_office",
            "zaragoza_warehouse",
            "zaragoza_office",
        ]
        | None
    ) = None
    if re.search(r"\b(zaragoza|zgz)\b", lowered):
        branch_val = "zaragoza_warehouse"
    elif re.search(r"\b(los\s+[aá]ngeles|la_warehouse|\bla\b)\b", lowered):
        branch_val = "la_warehouse"
    elif re.search(r"\bcentral\b", lowered):
        branch_val = "central"

    origin_val: Literal["customer", "branch", "internal"] | None = None
    if re.search(r"\b(sede|branch)\b", lowered):
        origin_val = "branch"
    elif re.search(r"\b(cliente|customer)\b", lowered):
        origin_val = "customer"
    elif re.search(r"\b(interno|internal)\b", lowered):
        origin_val = "internal"

    return IncidentLookupInput(
        status=status_val,
        branch=branch_val,
        origin=origin_val,
    )


def extract_inventory_input(question: str) -> InventoryLookupInput:
    """Extrae almacén (`LA`/`ZGZ`) y criterio de producto/SKU desde la pregunta."""
    lowered = question.lower()
    warehouse_val: Literal["LA", "ZGZ"] | None = None
    if re.search(r"\b(zaragoza|zgz)\b", lowered):
        warehouse_val = "ZGZ"
    elif re.search(r"\b(los\s+[aá]ngeles|\bla\b)\b", lowered):
        warehouse_val = "LA"

    product_query: str | None = None
    sku_match = _SKU_CODE_RE.search(question)
    if sku_match:
        product_query = sku_match.group(1)
    else:
        phrase_match = _PRODUCT_PHRASE_RE.search(question)
        if phrase_match:
            candidate_tokens = [
                tok
                for tok in phrase_match.group(1).strip().split()
                if tok.lower() not in _GENERIC_INVENTORY_WORDS
            ]
            if candidate_tokens:
                product_query = " ".join(candidate_tokens)

    return InventoryLookupInput(
        product_query=product_query,
        warehouse=warehouse_val,
    )


def _format_ticket_line(ticket: dict[str, Any]) -> str:
    updated = ticket.get("updated_at") or "N/A"
    return (
        f"- Ticket #{ticket['id']} | Estado: {ticket['status']} | Título: {ticket['title']} | "
        f"Categoría: {ticket['category']} | Origen: {ticket['origin']} | "
        f"Almacén: {ticket['branch']} | Creado: {ticket['created_at']} | Actualizado: {updated}"
    )


def _format_inventory_line(product: dict[str, Any]) -> str:
    return (
        f"- {product['name']} (SKU: {product['sku']}) | Almacén: {product['warehouse']} | "
        f"Stock actual: {product['current_stock']} unidades | Cliente: {product['client_name']} | "
        f"Categoría: {product['category']}"
    )


def _format_tool_answer(state: AgentState) -> str:
    sections: list[str] = []
    inc = state.get("incident_result") or {}
    if inc:
        if inc.get("found") and inc.get("tickets"):
            tickets = inc["tickets"]
            lines = [_format_ticket_line(t) for t in tickets[:10]]
            header = (
                f"Estado actualizado del gestor de incidencias ({len(tickets)} registro(s)):"
            )
            sections.append(header + "\n" + "\n".join(lines))
        elif inc.get("error"):
            sections.append(f"Incidencias: {inc['error']}")

    inv = state.get("inventory_result") or {}
    if inv:
        if inv.get("found") and inv.get("products"):
            products = inv["products"]
            lines = [_format_inventory_line(p) for p in products[:10]]
            header = (
                f"Disponibilidad actualizada del gestor de inventario ({len(products)} producto(s)):"
            )
            sections.append(header + "\n" + "\n".join(lines))
        elif inv.get("error"):
            sections.append(f"Inventario: {inv['error']}")

    return "\n\n".join(sections)


def _get_runtime_http_options(config: RunnableConfig | None) -> tuple[Any | None, str | None]:
    cfg = (config or {}).get("configurable", {})
    return cfg.get("http_client"), cfg.get("api_base_url")


def receive_question_node(state: AgentState) -> dict[str, Any]:
    """Nodo 1: valida la pregunta y decide autónomamente qué fuentes consultar."""
    t0 = time.perf_counter()
    raw_q = state.get("question", "")
    cleaned_q = raw_q.strip() if isinstance(raw_q, str) else ""
    is_valid = len(cleaned_q) >= 2
    route_plan = classify_route_plan(cleaned_q) if is_valid else []
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="receive_question",
        duration_ms=duration_ms,
        summary=(
            f"Pregunta validada; plan de enrutamiento={route_plan}"
            if is_valid
            else "Pregunta vacía o inválida"
        ),
        output_preview={
            "question": cleaned_q,
            "is_valid_question": is_valid,
            "route_plan": route_plan,
        },
    )
    return {
        "question": cleaned_q,
        "is_valid_question": is_valid,
        "route_plan": route_plan,
        "error": None if is_valid else INVALID_QUESTION_MESSAGE,
        "trace": [step],
    }


def lookup_incident_node(state: AgentState, config: Optional[RunnableConfig] = None) -> dict[str, Any]:
    """Nodo tool (solo lectura): consulta en vivo `/api/incidents` o `/api/incidents/{id}`."""
    t0 = time.perf_counter()
    params = extract_incident_input(state["question"])
    http_client, api_base_url = _get_runtime_http_options(config)
    outcome = lookup_incident_tickets(
        params,
        timeout_seconds=TOOL_TIMEOUT_SECONDS,
        http_client=http_client,
        base_url=api_base_url,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0

    summary = (
        f"Tool incident_api devolvió {len(outcome.tickets)} ticket(s)"
        if outcome.found
        else f"Tool incident_api sin datos ({outcome.error_kind}): {outcome.error}"
    )
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="lookup_incident",
        duration_ms=duration_ms,
        summary=summary,
        output_preview={
            "source": "incident_api",
            "timeout_seconds": TOOL_TIMEOUT_SECONDS,
            "params": params.model_dump(exclude_none=True),
            "found": outcome.found,
            "tickets_count": len(outcome.tickets),
            "ticket_ids": [t.id for t in outcome.tickets],
            "error_kind": outcome.error_kind,
            "error": outcome.error,
        },
    )
    return {
        "incident_result": outcome.model_dump(),
        "sources_used": ["incident_api"],
        "trace": [step],
    }


def lookup_inventory_node(
    state: AgentState, config: Optional[RunnableConfig] = None
) -> dict[str, Any]:
    """Nodo tool (solo lectura): consulta en vivo `GET /inventory/products`."""
    t0 = time.perf_counter()
    params = extract_inventory_input(state["question"])
    http_client, api_base_url = _get_runtime_http_options(config)
    outcome = lookup_inventory_stock(
        params,
        timeout_seconds=TOOL_TIMEOUT_SECONDS,
        http_client=http_client,
        base_url=api_base_url,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0

    summary = (
        f"Tool inventory_api devolvió {len(outcome.products)} producto(s)"
        if outcome.found
        else f"Tool inventory_api sin datos ({outcome.error_kind}): {outcome.error}"
    )
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="lookup_inventory",
        duration_ms=duration_ms,
        summary=summary,
        output_preview={
            "source": "inventory_api",
            "timeout_seconds": TOOL_TIMEOUT_SECONDS,
            "params": params.model_dump(exclude_none=True),
            "found": outcome.found,
            "products_count": len(outcome.products),
            "skus": [p.sku for p in outcome.products[:10]],
            "error_kind": outcome.error_kind,
            "error": outcome.error,
        },
    )
    return {
        "inventory_result": outcome.model_dump(),
        "sources_used": ["inventory_api"],
        "trace": [step],
    }


def retrieve_context_node(state: AgentState) -> dict[str, Any]:
    """Nodo RAG: invoca `data.pipelines.rag.retrieve()` directamente sin duplicar lógica."""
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
            "source": "rag_knowledge",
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
        "sources_used": ["rag_knowledge"],
        "trace": [step],
    }


def generate_answer_node(state: AgentState) -> dict[str, Any]:
    """Nodo de generación RAG (y mixta con tools si aplica) usando `generate_answer`."""
    t0 = time.perf_counter()
    question = state["question"]
    chunks = list(state.get("retrieved_context") or [])

    # Si hubo ejecución híbrida con datos en vivo de tools, adjuntarlos como contexto explícito
    combined_context = list(chunks)
    tool_summary = _format_tool_answer(state)
    if tool_summary:
        combined_context.insert(
            0,
            {
                "source_document": "live-operational-apis",
                "section": "Datos operativos en tiempo real (TrackFlow API)",
                "text": tool_summary,
                "score": 1.0,
            },
        )

    answer = rag_pipeline.generate_answer(question=question, context=combined_context)
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="generate_answer",
        duration_ms=duration_ms,
        summary="Respuesta generada con LLM a partir del contexto recuperado",
        output_preview={
            "answer_length": len(answer),
            "answer_preview": answer[:160],
            "included_tool_data": bool(tool_summary),
        },
    )
    return {
        "answer": answer,
        "error": None,
        "trace": [step],
    }


def generate_tool_answer_node(state: AgentState) -> dict[str, Any]:
    """Nodo de respuesta directa desde datos en vivo verificados por las tools."""
    t0 = time.perf_counter()
    answer = _format_tool_answer(state)
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="generate_tool_answer",
        duration_ms=duration_ms,
        summary="Respuesta estructurada a partir de datos en vivo de API interna",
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


def tool_fallback_node(state: AgentState) -> dict[str, Any]:
    """Ruta explícita de fallback cuando la tool falla, agota timeout o el recurso no existe."""
    t0 = time.perf_counter()
    reasons: list[str] = []
    inc = state.get("incident_result") or {}
    inv = state.get("inventory_result") or {}

    if inc and not inc.get("found") and inc.get("error"):
        reasons.append(inc["error"])
    if inv and not inv.get("found") and inv.get("error"):
        reasons.append(inv["error"])

    detail = " ".join(reasons) if reasons else "El servicio operativo no devolvió información."
    honest_answer = (
        f"No pude confirmar esa información en el sistema en vivo en este momento: {detail} "
        "Por seguridad, no se inventa ningún estado de ticket ni nivel de stock sin confirmación real."
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="tool_fallback",
        duration_ms=duration_ms,
        summary="Activado fallback honesto por fallo, timeout o recurso inexistente en tool",
        output_preview={
            "answer_preview": honest_answer[:180],
            "reasons": reasons,
        },
    )
    return {
        "answer": honest_answer,
        "error": detail,
        "trace": [step],
    }


def no_context_fallback_node(state: AgentState) -> dict[str, Any]:
    """Nodo fallback RAG: responde con honestidad cuando ningún chunk supera `min_score`."""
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
    """Nodo de validación: detiene flujo si la pregunta está vacía."""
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


def route_after_receive(
    state: AgentState,
) -> Literal["lookup_incident", "lookup_inventory", "retrieve_context", "invalid_question"]:
    """Arista condicional inicial: enruta según validez y `route_plan` autónomo."""
    if not state.get("is_valid_question"):
        return "invalid_question"
    plan = state.get("route_plan") or ["rag"]
    if plan[0] == "incident_tool":
        return "lookup_incident"
    if plan[0] == "inventory_tool":
        return "lookup_inventory"
    return "retrieve_context"


def route_after_incident(
    state: AgentState,
) -> Literal["lookup_inventory", "retrieve_context", "generate_tool_answer", "tool_fallback"]:
    """Arista condicional tras `lookup_incident`."""
    plan = state.get("route_plan") or []
    if "inventory_tool" in plan and state.get("inventory_result") is None:
        return "lookup_inventory"
    if "rag" in plan:
        return "retrieve_context"
    inc = state.get("incident_result") or {}
    if inc.get("found"):
        return "generate_tool_answer"
    return "tool_fallback"


def route_after_inventory(
    state: AgentState,
) -> Literal["retrieve_context", "generate_tool_answer", "tool_fallback"]:
    """Arista condicional tras `lookup_inventory`."""
    plan = state.get("route_plan") or []
    if "rag" in plan:
        return "retrieve_context"
    inc_found = bool((state.get("incident_result") or {}).get("found"))
    inv_found = bool((state.get("inventory_result") or {}).get("found"))
    if inc_found or inv_found:
        return "generate_tool_answer"
    return "tool_fallback"


def route_after_retrieve(
    state: AgentState,
) -> Literal["generate_answer", "no_context_fallback"]:
    """Arista condicional tras `retrieve_context`: genera si hay chunks o datos de tool válidos."""
    chunks = state.get("retrieved_context") or []
    has_tool_data = bool(
        (state.get("incident_result") or {}).get("found")
        or (state.get("inventory_result") or {}).get("found")
    )
    return "generate_answer" if (len(chunks) > 0 or has_tool_data) else "no_context_fallback"


def build_support_agent_graph(checkpointer: Any | None = None) -> Any:
    """Construye y compila explícitamente el grafo LangGraph con checkpointing habilitado."""
    workflow = StateGraph(AgentState)

    workflow.add_node("receive_question", receive_question_node)
    workflow.add_node("lookup_incident", lookup_incident_node)
    workflow.add_node("lookup_inventory", lookup_inventory_node)
    workflow.add_node("retrieve_context", retrieve_context_node)
    workflow.add_node("generate_answer", generate_answer_node)
    workflow.add_node("generate_tool_answer", generate_tool_answer_node)
    workflow.add_node("tool_fallback", tool_fallback_node)
    workflow.add_node("no_context_fallback", no_context_fallback_node)
    workflow.add_node("invalid_question", invalid_question_node)

    workflow.add_edge(START, "receive_question")
    workflow.add_conditional_edges(
        "receive_question",
        route_after_receive,
        {
            "lookup_incident": "lookup_incident",
            "lookup_inventory": "lookup_inventory",
            "retrieve_context": "retrieve_context",
            "invalid_question": "invalid_question",
        },
    )
    workflow.add_conditional_edges(
        "lookup_incident",
        route_after_incident,
        {
            "lookup_inventory": "lookup_inventory",
            "retrieve_context": "retrieve_context",
            "generate_tool_answer": "generate_tool_answer",
            "tool_fallback": "tool_fallback",
        },
    )
    workflow.add_conditional_edges(
        "lookup_inventory",
        route_after_inventory,
        {
            "retrieve_context": "retrieve_context",
            "generate_tool_answer": "generate_tool_answer",
            "tool_fallback": "tool_fallback",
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
    workflow.add_edge("generate_tool_answer", END)
    workflow.add_edge("tool_fallback", END)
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
    http_client: Any | None = None,
    api_base_url: str | None = None,
) -> dict[str, Any]:
    """Ejecuta el grafo compilado, inspecciona checkpoints y guarda el trace consultable."""
    graph = compiled_graph if compiled_graph is not None else compiled_support_agent
    active_thread_id = (thread_id or "").strip() or f"trace-{uuid.uuid4()}"
    configurable: dict[str, Any] = {"thread_id": active_thread_id}
    if http_client is not None:
        configurable["http_client"] = http_client
    if api_base_url is not None:
        configurable["api_base_url"] = api_base_url
    config = {"configurable": configurable}

    final_state = graph.invoke(
        {"question": question, "trace": [], "sources_used": []},
        config=config,
    )

    # Extraer conteo de checkpoints guardados por LangGraph en esta corrida (sin objetos no serializables)
    history_config = {"configurable": {"thread_id": active_thread_id}}
    history_snapshots = list(graph.get_state_history(history_config))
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
        "sources_used": final_state.get("sources_used", []),
        "checkpoints_count": len(history_snapshots),
        "checkpoints": checkpoint_nodes,
        "trace": final_state.get("trace", []),
    }

    if persist_trace:
        save_agent_trace(active_thread_id, result_payload, traces_dir=AGENT_TRACES_DIR)
        logger.info(
            "Agent run thread_id=%s sources=%s nodes=%s checkpoints=%d",
            active_thread_id,
            result_payload["sources_used"],
            [step["node"] for step in result_payload["trace"]],
            result_payload["checkpoints_count"],
        )

    return result_payload
