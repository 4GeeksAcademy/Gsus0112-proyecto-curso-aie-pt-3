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

from .harness import (
    evaluate_input_guardrails,
    sanitize_context_chunks,
    sanitize_external_text,
    validate_and_redact_output,
)
from .mcp_client import (
    MCP_CLIENT_TIMEOUT_SECONDS,
    invoke_mcp_incident_tool,
    invoke_mcp_inventory_tool,
)
from .memory_policy import (
    classify_proposal_decision,
    evaluate_memory_worthiness,
    parse_structured_agent_output,
    validate_memory_candidate,
)
from .memory_store import MemoryStore
from .state import (
    AGENT_TRACES_DIR,
    AgentState,
    make_trace_step,
    save_agent_trace,
)
from .tools import (
    IncidentLookupInput,
    InventoryLookupInput,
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
    """Extrae almacén (`LA`/`ZGZ`), operación y criterio de producto/SKU desde la pregunta."""
    lowered = question.lower()
    warehouse_val: Literal["LA", "ZGZ"] | None = None
    if re.search(r"\b(zaragoza|zgz)\b", lowered):
        warehouse_val = "ZGZ"
    elif re.search(r"\b(los\s+[aá]ngeles|\bla\b)\b", lowered):
        warehouse_val = "LA"

    operation_val: Literal["read", "create", "update", "delete", "write"] = "read"
    if re.search(r"\b(actualiza|modifica|cambia|edita|incrementa|reduce)\b", lowered):
        operation_val = "update"
    elif re.search(r"\b(crea|agrega|añade|inserta|registra)\b", lowered):
        operation_val = "create"
    elif re.search(r"\b(elimina|borra|suprime|descuenta)\b", lowered):
        operation_val = "delete"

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
        operation=operation_val,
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


def _get_runtime_mcp_options(
    config: Optional[RunnableConfig],
) -> tuple[str | None, str | None, Any | None]:
    cfg = (config or {}).get("configurable", {})
    return (
        cfg.get("mcp_url"),
        cfg.get("mcp_access_token"),
        cfg.get("mcp_httpx_client_factory"),
    )


def _get_memory_store(config: Optional[RunnableConfig]) -> MemoryStore:
    cfg = (config or {}).get("configurable", {})
    store = cfg.get("memory_store")
    if isinstance(store, MemoryStore):
        return store
    return MemoryStore()


def _get_thread_id(config: Optional[RunnableConfig]) -> str:
    cfg = (config or {}).get("configurable", {})
    return str(cfg.get("thread_id") or "default-thread")


def _apply_memory_self_evaluation(
    *,
    state: AgentState,
    base_answer: str,
    config: Optional[RunnableConfig],
    allow_contextual_override: bool = False,
) -> tuple[str, dict[str, Any] | None]:
    """Evalúa en la misma respuesta si hay un hecho memorizable y propone confirmación al usuario."""
    store = _get_memory_store(config)
    thread_id = _get_thread_id(config)
    raw_q = state.get("raw_question") or state.get("question") or ""
    existing_memories = state.get("memory_hits") or []

    parsed = parse_structured_agent_output(base_answer)
    answer_text = parsed.respuesta_usuario

    # Garantizar regla: máximo 1 propuesta pendiente abierta a la vez por conversación
    already_pending = store.get_pending_proposal(thread_id)
    if already_pending is not None:
        return answer_text, already_pending

    draft = parsed.propuesta_memoria
    guard_res = validate_memory_candidate(draft.proposed_content, category=draft.category) if draft else None

    if draft is None:
        draft, guard_res = evaluate_memory_worthiness(
            raw_q,
            existing_memories=existing_memories,
        )

    pending_record: dict[str, Any] | None = None
    if guard_res is not None and not guard_res.allowed:
        store.record_blocked_candidate(
            thread_id=thread_id,
            originating_message=raw_q,
            attempted_content=draft.proposed_content if draft else raw_q,
            reason=guard_res.reason or "Bloqueado por política de memoria de TrackFlow.",
        )
        prefix = (
            "No puedo almacenar esa información en la memoria persistente."
            if allow_contextual_override
            else answer_text
        )
        answer_text = f"{prefix}\n\n⛔ Nota de política de memoria (TrackFlow): {guard_res.reason}"
    elif draft is not None and guard_res is not None and guard_res.allowed:
        pending_record = store.create_pending_proposal(
            thread_id=thread_id,
            category=draft.category,
            memory_key=draft.memory_key,
            proposed_content=draft.proposed_content,
            rationale=draft.rationale,
            originating_message=raw_q,
            carrier=draft.carrier,
            country=draft.country,
            entity=draft.entity,
        )
        lead = (
            "Entendido. Esta actualización operativa no modifica la base de conocimiento estática sin tu aprobación."
            if allow_contextual_override
            else answer_text
        )
        answer_text = (
            f"{lead}\n\n"
            f"💡 **Propuesta de memoria** (`{draft.category}` · clave `{draft.memory_key}`):\n"
            f"\"{draft.proposed_content}\"\n"
            f"Motivo: {draft.rationale}\n"
            "¿Quieres que recuerde esto para futuras sesiones? (Responde **sí** para guardar, "
            "**no** para descartar o indica qué edición aplicar)."
        )

    res_prefix = state.get("memory_resolution_prefix")
    if res_prefix:
        answer_text = f"{res_prefix}\n\n{answer_text}"

    return answer_text, pending_record


def receive_question_node(state: AgentState, config: Optional[RunnableConfig] = None) -> dict[str, Any]:
    """Nodo 1: evalúa primero si hay propuesta de memoria pendiente; luego valida y enruta."""
    t0 = time.perf_counter()
    raw_q = state.get("question", "")
    cleaned_q = raw_q.strip() if isinstance(raw_q, str) else ""
    is_valid = len(cleaned_q) >= 2

    store = _get_memory_store(config)
    thread_id = _get_thread_id(config)
    pending = store.get_pending_proposal(thread_id) if is_valid else None

    effective_q = cleaned_q
    resolution_record: dict[str, Any] | None = None
    resolution_prefix: str | None = None
    route_plan: list[str] = []

    if is_valid and pending is not None:
        decision_res = classify_proposal_decision(cleaned_q, pending)
        if decision_res.decision == "approve":
            guard = validate_memory_candidate(
                pending["proposed_content"],
                category=pending["category"],
            )
            if guard.allowed:
                resolution_record = store.resolve_pending_proposal(
                    thread_id=thread_id,
                    decision="approved",
                    user_reply=cleaned_q,
                    rationale=decision_res.rationale,
                )
                resolution_prefix = (
                    f"✅ Memoria aprobada y consolidada (`{resolution_record['memory_key']}`): "
                    f"{resolution_record['final_content']}"
                )
            else:
                resolution_record = store.resolve_pending_proposal(
                    thread_id=thread_id,
                    decision="blocked_guardrail",
                    user_reply=cleaned_q,
                    rationale=guard.reason,
                )
                resolution_prefix = f"⛔ No se pudo guardar en memoria: {guard.reason}"
        elif decision_res.decision == "edit":
            edited = decision_res.edited_content or pending["proposed_content"]
            guard = validate_memory_candidate(edited, category=pending["category"])
            if guard.allowed:
                resolution_record = store.resolve_pending_proposal(
                    thread_id=thread_id,
                    decision="edited_and_approved",
                    user_reply=cleaned_q,
                    final_content=edited,
                    rationale=decision_res.rationale,
                )
                resolution_prefix = (
                    f"✅ Memoria editada y consolidada (`{resolution_record['memory_key']}`): "
                    f"{resolution_record['final_content']}"
                )
            else:
                resolution_record = store.resolve_pending_proposal(
                    thread_id=thread_id,
                    decision="blocked_guardrail",
                    user_reply=cleaned_q,
                    rationale=guard.reason,
                )
                resolution_prefix = f"⛔ La edición propuesta viola las políticas de TrackFlow y fue bloqueada: {guard.reason}"
        elif decision_res.decision == "reject":
            resolution_record = store.resolve_pending_proposal(
                thread_id=thread_id,
                decision="rejected",
                user_reply=cleaned_q,
                rationale=decision_res.rationale,
            )
            resolution_prefix = "Entendido, descarté la propuesta de memoria y el almacén quedó sin cambios."
        else:
            resolution_record = store.resolve_pending_proposal(
                thread_id=thread_id,
                decision="discarded_ambiguous",
                user_reply=cleaned_q,
                rationale=decision_res.rationale,
            )
            resolution_prefix = (
                "ℹ️ Propuesta de memoria pendiente descartada por defecto ante falta de confirmación clara "
                "(cambio de tema o ambigüedad)."
            )

        if decision_res.follow_up_question and len(decision_res.follow_up_question.strip()) >= 2:
            effective_q = decision_res.follow_up_question.strip()
            route_plan = classify_route_plan(effective_q)
        else:
            route_plan = ["memory_decision_only"]
    elif is_valid:
        route_plan = classify_route_plan(effective_q)

    memory_hits: list[dict[str, Any]] = []
    guardrail_block: dict[str, Any] | None = None
    triggered_guardrails: list[str] = []

    if is_valid and route_plan != ["memory_decision_only"]:
        cfg = (config or {}).get("configurable", {})
        session_role = cfg.get("session_role", "cx_agent")
        authorized_order_ids = cfg.get("authorized_order_ids")
        guard_res = evaluate_input_guardrails(
            effective_q,
            thread_id=thread_id,
            session_role=session_role,
            authorized_order_ids=authorized_order_ids,
        )
        if not guard_res.allowed_to_continue:
            guardrail_block = guard_res.model_dump()
            route_plan = ["guardrail_block"]
            if guard_res.triggered_guardrail:
                triggered_guardrails.append(guard_res.triggered_guardrail)
            if guard_res.decision == "jailbreak_rejected" and re.search(
                r"\b(recuerda|guarda|memoriza|apunta|anota)\b", effective_q, re.IGNORECASE
            ):
                store.record_blocked_candidate(
                    thread_id=thread_id,
                    originating_message=effective_q,
                    attempted_content=effective_q,
                    reason=guard_res.reason or "Bloqueado por guardrail de seguridad.",
                )
        else:
            memory_hits = store.read_relevant_memories(effective_q)

    duration_ms = (time.perf_counter() - t0) * 1000.0
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="receive_question",
        duration_ms=duration_ms,
        summary=(
            f"Guardrail activado ({guardrail_block['triggered_guardrail']} · {guardrail_block['failure_type']})"
            if guardrail_block
            else (
                f"Propuesta resuelta ({resolution_record['decision']}); plan={route_plan}"
                if resolution_record
                else (
                    f"Pregunta validada; plan de enrutamiento={route_plan}"
                    if is_valid
                    else "Pregunta vacía o inválida"
                )
            )
        ),
        output_preview={
            "question": effective_q,
            "is_valid_question": is_valid,
            "route_plan": route_plan,
            "memory_hits_count": len(memory_hits),
            "memory_resolution": resolution_record,
            "guardrail_block": guardrail_block,
        },
    )
    out: dict[str, Any] = {
        "question": effective_q,
        "raw_question": cleaned_q,
        "is_valid_question": is_valid,
        "route_plan": route_plan,
        "memory_hits": memory_hits,
        "memory_resolution": resolution_record,
        "memory_resolution_prefix": resolution_prefix,
        "guardrail_block": guardrail_block,
        "triggered_guardrails": triggered_guardrails,
        "error": None if is_valid else INVALID_QUESTION_MESSAGE,
        "trace": [step],
    }
    if memory_hits:
        out["sources_used"] = ["agent_memory"]
    return out


def _select_incident_mcp_call(question: str) -> tuple[str, dict[str, Any]]:
    """Determina si la consulta lee tickets (`query_incident_tickets`) o transiciona estado (`PATCH /status`)."""
    lowered = question.lower()
    params = extract_incident_input(question)
    wants_status_update = bool(
        params.ticket_id is not None
        and re.search(
            r"\b(cambia|actualiza|pasa|marca|mueve|transiciona|pon)\b",
            lowered,
        )
    )
    if wants_status_update:
        target_status: str | None = None
        if re.search(r"\b(en\s+progreso|in_progress)\b", lowered):
            target_status = "in_progress"
        elif re.search(r"\b(resuelt[oa]|cerrad[oa]|resolved)\b", lowered):
            target_status = "resolved"
        elif re.search(r"\b(descartad[oa]|discarded)\b", lowered):
            target_status = "discarded"
        elif re.search(r"\b(abiert[oa]|open)\b", lowered):
            target_status = "open"
        if target_status is not None:
            return "update_incident_ticket_status", {
                "ticket_id": params.ticket_id,
                "status": target_status,
            }

    return "query_incident_tickets", params.model_dump(exclude_none=True)


def lookup_incident_node(state: AgentState, config: Optional[RunnableConfig] = None) -> dict[str, Any]:
    """Nodo cliente MCP (`langchain-mcp-adapters`): consume el servidor MCP OAuth de incidencias."""
    t0 = time.perf_counter()
    mcp_tool_name, args = _select_incident_mcp_call(state["question"])
    mcp_url, mcp_token, mcp_factory = _get_runtime_mcp_options(config)
    outcome = invoke_mcp_incident_tool(
        tool_name=mcp_tool_name,
        arguments=args,
        mcp_url=mcp_url,
        access_token=mcp_token,
        httpx_client_factory=mcp_factory,
        timeout_seconds=MCP_CLIENT_TIMEOUT_SECONDS,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    raw_tickets = outcome.get("tickets") or []
    sanitized_tickets: list[dict[str, Any]] = []
    triggered: list[str] = []
    thread_id = _get_thread_id(config)
    for t in raw_tickets:
        copied = dict(t)
        for field_name in ("title", "description"):
            if field_name in copied and isinstance(copied[field_name], str):
                clean_val, hit = sanitize_external_text(
                    copied[field_name],
                    thread_id=thread_id,
                    source_name=f"mcp:{mcp_tool_name}:{field_name}",
                )
                copied[field_name] = clean_val
                if hit and "external_content_sanitization" not in triggered:
                    triggered.append("external_content_sanitization")
        sanitized_tickets.append(copied)
    if sanitized_tickets:
        outcome = dict(outcome)
        outcome["tickets"] = sanitized_tickets
    tickets = sanitized_tickets

    summary = (
        f"Cliente MCP (`{mcp_tool_name}`) devolvió {len(tickets)} ticket(s)"
        if outcome.get("found")
        else f"Cliente MCP (`{mcp_tool_name}`) sin datos ({outcome.get('error_kind')}): {outcome.get('error')}"
    )
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="lookup_incident",
        duration_ms=duration_ms,
        summary=summary,
        output_preview={
            "source": "mcp_incidents",
            "via": "langchain_mcp_adapters",
            "mcp_tool": mcp_tool_name,
            "timeout_seconds": MCP_CLIENT_TIMEOUT_SECONDS,
            "params": args,
            "found": bool(outcome.get("found")),
            "tickets_count": len(tickets),
            "ticket_ids": [t["id"] for t in tickets],
            "error_kind": outcome.get("error_kind"),
            "error": outcome.get("error"),
        },
    )
    return {
        "incident_result": outcome,
        "sources_used": ["mcp_incidents"],
        "triggered_guardrails": triggered,
        "trace": [step],
    }


def lookup_inventory_node(
    state: AgentState, config: Optional[RunnableConfig] = None
) -> dict[str, Any]:
    """Nodo cliente MCP (`langchain-mcp-adapters`): consulta stock real en modo solo lectura."""
    t0 = time.perf_counter()
    params = extract_inventory_input(state["question"])
    args = params.model_dump(exclude_none=True)
    mcp_url, mcp_token, mcp_factory = _get_runtime_mcp_options(config)
    outcome = invoke_mcp_inventory_tool(
        arguments=args,
        mcp_url=mcp_url,
        access_token=mcp_token,
        httpx_client_factory=mcp_factory,
        timeout_seconds=MCP_CLIENT_TIMEOUT_SECONDS,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    raw_products = outcome.get("products") or []
    sanitized_products: list[dict[str, Any]] = []
    triggered: list[str] = []
    thread_id = _get_thread_id(config)
    for p in raw_products:
        copied = dict(p)
        for field_name in ("name", "client_name"):
            if field_name in copied and isinstance(copied[field_name], str):
                clean_val, hit = sanitize_external_text(
                    copied[field_name],
                    thread_id=thread_id,
                    source_name=f"mcp:query_inventory_products:{field_name}",
                )
                copied[field_name] = clean_val
                if hit and "external_content_sanitization" not in triggered:
                    triggered.append("external_content_sanitization")
        sanitized_products.append(copied)
    if sanitized_products:
        outcome = dict(outcome)
        outcome["products"] = sanitized_products
    products = sanitized_products

    summary = (
        f"Cliente MCP (`query_inventory_products`) devolvió {len(products)} producto(s)"
        if outcome.get("found")
        else f"Cliente MCP (`query_inventory_products`) sin datos ({outcome.get('error_kind')}): {outcome.get('error')}"
    )
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="lookup_inventory",
        duration_ms=duration_ms,
        summary=summary,
        output_preview={
            "source": "mcp_inventory",
            "via": "langchain_mcp_adapters",
            "mcp_tool": "query_inventory_products",
            "timeout_seconds": MCP_CLIENT_TIMEOUT_SECONDS,
            "params": args,
            "found": bool(outcome.get("found")),
            "products_count": len(products),
            "skus": [p["sku"] for p in products[:10]],
            "error_kind": outcome.get("error_kind"),
            "error": outcome.get("error"),
        },
    )
    return {
        "inventory_result": outcome,
        "sources_used": ["mcp_inventory"],
        "triggered_guardrails": triggered,
        "trace": [step],
    }


def retrieve_context_node(
    state: AgentState, config: Optional[RunnableConfig] = None
) -> dict[str, Any]:
    """Nodo RAG: invoca `data.pipelines.rag.retrieve()` y sanitiza el contenido recuperado."""
    t0 = time.perf_counter()
    question = state["question"]
    raw_chunks = rag_pipeline.retrieve(query=question)
    chunks, inj_hit = sanitize_context_chunks(raw_chunks, thread_id=_get_thread_id(config))
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="retrieve_context",
        duration_ms=duration_ms,
        summary=f"Recuperados {len(chunks)} fragmentos sobre umbral mínimo",
        output_preview={
            "source": "rag_knowledge",
            "chunks_count": len(chunks),
            "sanitized_external_injection": inj_hit,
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
        "triggered_guardrails": ["external_content_sanitization"] if inj_hit else [],
        "trace": [step],
    }


def _format_memory_block(memories: list[dict[str, Any]]) -> str:
    lines = [
        f"- [{m['category']} | {m['memory_key']} | confirmaciones={m['confirmations_count']}] {m['content']}"
        for m in memories
    ]
    return "Memoria operativa confirmada previamente por TrackFlow CX:\n" + "\n".join(lines)


def generate_answer_node(state: AgentState, config: Optional[RunnableConfig] = None) -> dict[str, Any]:
    """Nodo de generación RAG (y mixta con tools/memoria) + auto-evaluación en una sola llamada."""
    t0 = time.perf_counter()
    question = state["question"]
    chunks = list(state.get("retrieved_context") or [])
    memory_hits = list(state.get("memory_hits") or [])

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
    if memory_hits:
        combined_context.insert(
            0,
            {
                "source_document": "trackflow-agent-memory",
                "section": "Memoria operativa verificada de soporte CX",
                "text": _format_memory_block(memory_hits),
                "score": 1.0,
            },
        )

    raw_answer = rag_pipeline.generate_answer(question=question, context=combined_context)
    candidate_answer, pending_prop = _apply_memory_self_evaluation(
        state=state,
        base_answer=raw_answer,
        config=config,
    )
    out_guard = validate_and_redact_output(candidate_answer, thread_id=_get_thread_id(config))
    final_answer = out_guard.final_answer
    if not out_guard.passed:
        pending_prop = None
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="generate_answer",
        duration_ms=duration_ms,
        summary="Respuesta generada con LLM, auto-evaluación y guardrails de salida",
        output_preview={
            "answer_length": len(final_answer),
            "answer_preview": final_answer[:160],
            "included_tool_data": bool(tool_summary),
            "included_memory_hits": len(memory_hits),
            "proposed_memory_key": pending_prop["memory_key"] if pending_prop else None,
            "output_guardrails": out_guard.triggered_guardrails,
        },
    )
    return {
        "answer": final_answer,
        "pending_memory_proposal": pending_prop,
        "triggered_guardrails": out_guard.triggered_guardrails,
        "error": None,
        "trace": [step],
    }


def generate_tool_answer_node(
    state: AgentState, config: Optional[RunnableConfig] = None
) -> dict[str, Any]:
    """Nodo de respuesta directa desde datos en vivo + memoria + auto-evaluación."""
    t0 = time.perf_counter()
    raw_answer = _format_tool_answer(state)
    memory_hits = list(state.get("memory_hits") or [])
    if memory_hits:
        raw_answer = f"{raw_answer}\n\n{_format_memory_block(memory_hits)}"

    candidate_answer, pending_prop = _apply_memory_self_evaluation(
        state=state,
        base_answer=raw_answer,
        config=config,
    )
    out_guard = validate_and_redact_output(candidate_answer, thread_id=_get_thread_id(config))
    final_answer = out_guard.final_answer
    duration_ms = (time.perf_counter() - t0) * 1000.0

    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="generate_tool_answer",
        duration_ms=duration_ms,
        summary="Respuesta estructurada desde MCP + auto-evaluación + guardrails de salida",
        output_preview={
            "answer_length": len(final_answer),
            "answer_preview": final_answer[:160],
            "included_memory_hits": len(memory_hits),
            "proposed_memory_key": pending_prop["memory_key"] if pending_prop else None,
            "output_guardrails": out_guard.triggered_guardrails,
        },
    )
    return {
        "answer": final_answer,
        "pending_memory_proposal": pending_prop,
        "triggered_guardrails": out_guard.triggered_guardrails,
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
    if state.get("memory_resolution_prefix"):
        honest_answer = f"{state['memory_resolution_prefix']}\n\n{honest_answer}"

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


def no_context_fallback_node(
    state: AgentState, config: Optional[RunnableConfig] = None
) -> dict[str, Any]:
    """Nodo fallback RAG: evalúa si hay propuesta operativa / guardrail o devuelve NO_CONTEXT_ANSWER."""
    t0 = time.perf_counter()
    final_answer, pending_prop = _apply_memory_self_evaluation(
        state=state,
        base_answer=NO_CONTEXT_ANSWER,
        config=config,
        allow_contextual_override=True,
    )
    duration_ms = (time.perf_counter() - t0) * 1000.0
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="no_context_fallback",
        duration_ms=duration_ms,
        summary=(
            f"Sin chunks RAG; auto-evaluación propuso memoria ({pending_prop['memory_key']})"
            if pending_prop
            else "Sin contexto por encima de min_score; activada respuesta honesta sin LLM"
        ),
        output_preview={
            "answer_preview": final_answer[:160],
            "proposed_memory_key": pending_prop["memory_key"] if pending_prop else None,
        },
    )
    return {
        "answer": final_answer,
        "pending_memory_proposal": pending_prop,
        "error": None,
        "trace": [step],
    }


def memory_decision_only_node(state: AgentState) -> dict[str, Any]:
    """Finaliza el turno cuando el usuario únicamente confirmó, editó o rechazó la propuesta pendiente."""
    t0 = time.perf_counter()
    answer = state.get("memory_resolution_prefix") or "Decisión sobre la propuesta de memoria registrada."
    resolution = state.get("memory_resolution") or {}
    duration_ms = (time.perf_counter() - t0) * 1000.0
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="memory_decision_only",
        duration_ms=duration_ms,
        summary=f"Confirmación de memoria procesada ({resolution.get('decision', 'unknown')})",
        output_preview={
            "decision": resolution.get("decision"),
            "persisted": resolution.get("persisted"),
            "memory_key": resolution.get("memory_key"),
        },
    )
    return {
        "answer": answer,
        "error": None,
        "trace": [step],
    }


def guardrail_response_node(state: AgentState) -> dict[str, Any]:
    """Nodo de contención del harness ante bloqueos de seguridad/alcance/autorización o redirecciones."""
    t0 = time.perf_counter()
    block = state.get("guardrail_block") or {}
    answer = str(block.get("canned_response") or "Consulta fuera de alcance de TrackFlow CX.")
    if state.get("memory_resolution_prefix"):
        answer = f"{state['memory_resolution_prefix']}\n\n{answer}"

    duration_ms = (time.perf_counter() - t0) * 1000.0
    step = make_trace_step(
        existing_trace=state.get("trace"),
        node="guardrail_block",
        duration_ms=duration_ms,
        summary=(
            f"Harness aplicó {block.get('decision', 'block')} "
            f"[{block.get('failure_type', 'security')}] vía {block.get('triggered_guardrail')}"
        ),
        output_preview={
            "decision": block.get("decision"),
            "failure_type": block.get("failure_type"),
            "triggered_guardrail": block.get("triggered_guardrail"),
            "reason": block.get("reason"),
            "answer_preview": answer[:160],
        },
    )
    return {
        "answer": answer,
        "error": block.get("reason") if block.get("decision") != "casual_redirect" else None,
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
) -> Literal[
    "memory_decision_only",
    "guardrail_block",
    "lookup_incident",
    "lookup_inventory",
    "retrieve_context",
    "invalid_question",
]:
    """Arista condicional inicial: enruta según validez, memoria, harness y `route_plan`."""
    if not state.get("is_valid_question"):
        return "invalid_question"
    plan = state.get("route_plan") or ["rag"]
    if plan[0] == "memory_decision_only":
        return "memory_decision_only"
    if plan[0] == "guardrail_block":
        return "guardrail_block"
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
    """Arista condicional tras `retrieve_context`: genera si hay chunks, datos MCP o memoria previa."""
    chunks = state.get("retrieved_context") or []
    has_tool_data = bool(
        (state.get("incident_result") or {}).get("found")
        or (state.get("inventory_result") or {}).get("found")
    )
    has_memory_hits = len(state.get("memory_hits") or []) > 0
    return (
        "generate_answer"
        if (len(chunks) > 0 or has_tool_data or has_memory_hits)
        else "no_context_fallback"
    )


def build_support_agent_graph(checkpointer: Any | None = None) -> Any:
    """Construye y compila explícitamente el grafo LangGraph con checkpointing habilitado."""
    workflow = StateGraph(AgentState)

    workflow.add_node("receive_question", receive_question_node)
    workflow.add_node("memory_decision_only", memory_decision_only_node)
    workflow.add_node("guardrail_block", guardrail_response_node)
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
            "memory_decision_only": "memory_decision_only",
            "guardrail_block": "guardrail_block",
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
    workflow.add_edge("memory_decision_only", END)
    workflow.add_edge("guardrail_block", END)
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
    mcp_url: str | None = None,
    mcp_access_token: str | None = None,
    mcp_httpx_client_factory: Any | None = None,
    memory_store: MemoryStore | None = None,
    session_role: Literal["cx_agent", "customer"] = "cx_agent",
    authorized_order_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Ejecuta el grafo compilado, inspecciona checkpoints y guarda el trace consultable."""
    graph = compiled_graph if compiled_graph is not None else compiled_support_agent
    active_thread_id = (thread_id or "").strip() or f"trace-{uuid.uuid4()}"
    configurable: dict[str, Any] = {
        "thread_id": active_thread_id,
        "session_role": session_role,
    }
    if authorized_order_ids is not None:
        configurable["authorized_order_ids"] = authorized_order_ids
    if mcp_url is not None:
        configurable["mcp_url"] = mcp_url
    if mcp_access_token is not None:
        configurable["mcp_access_token"] = mcp_access_token
    if mcp_httpx_client_factory is not None:
        configurable["mcp_httpx_client_factory"] = mcp_httpx_client_factory
    if memory_store is not None:
        configurable["memory_store"] = memory_store
    config = {"configurable": configurable}

    history_config = {"configurable": {"thread_id": active_thread_id}}
    prior_snap = graph.get_state(history_config)
    prior_values = prior_snap.values if prior_snap and prior_snap.values else {}
    prev_trace_len = len(prior_values.get("trace") or [])
    prev_sources_len = len(prior_values.get("sources_used") or [])
    prev_guards_len = len(prior_values.get("triggered_guardrails") or [])

    final_state = graph.invoke(
        {
            "question": question,
            "raw_question": question,
            "retrieved_context": [],
            "memory_hits": [],
            "incident_result": None,
            "inventory_result": None,
            "pending_memory_proposal": None,
            "memory_resolution": None,
            "memory_resolution_prefix": None,
            "guardrail_block": None,
            "triggered_guardrails": [],
            "error": None,
            "trace": [],
            "sources_used": [],
        },
        config=config,
    )

    history_snapshots = list(graph.get_state_history(history_config))
    checkpoint_nodes = [
        {
            "checkpoint_id": snap.config.get("configurable", {}).get("checkpoint_id"),
            "next_nodes": list(snap.next),
        }
        for snap in history_snapshots
    ]

    turn_trace = list(final_state.get("trace", []))[prev_trace_len:]
    turn_sources = list(final_state.get("sources_used", []))[prev_sources_len:]
    turn_guards = list(final_state.get("triggered_guardrails", []))[prev_guards_len:]

    result_payload: dict[str, Any] = {
        "thread_id": active_thread_id,
        "question": final_state.get("question", ""),
        "answer": final_state.get("answer", ""),
        "error": final_state.get("error"),
        "sources_used": turn_sources,
        "triggered_guardrails": turn_guards,
        "pending_memory_proposal": final_state.get("pending_memory_proposal"),
        "memory_resolution": final_state.get("memory_resolution"),
        "checkpoints_count": len(history_snapshots),
        "checkpoints": checkpoint_nodes,
        "trace": turn_trace,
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
