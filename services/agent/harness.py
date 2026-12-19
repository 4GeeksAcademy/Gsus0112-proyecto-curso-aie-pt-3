"""Harness multicapa, guardrails y observabilidad del agente CX TrackFlow (`services/agent/harness.py`).

Implementa defensa en profundidad contra los 3 tipos de fallo en agentes (Ticket #SEC-114 +
`trackflow-BRIEFING.es.md`):
1. **Seguridad (`security`)**:
   - Rechazo firme anti-jailbreak y anti-cambio de instrucciones (múltiples variantes EN/ES).
   - Sanitización y aislamiento estricto de contenido proveniente de RAG, tools MCP o memoria
     para que nunca sea interpretado como instrucciones del sistema.
2. **Contenido y Alcance (`content`)**:
   - Guardrail de autorización por sesión (`session_role` + `authorized_order_ids`) para impedir
     consultas de tracking/pedidos pertenecientes a otros clientes (BOLA).
   - Guardrail de coherencia país/política (`US` Los Ángeles vs `ES` Zaragoza) impidiendo
     mezclar o intercambiar políticas de devolución/SLA entre países.
   - Guardrail de alcance: rechaza tareas de chatbot personal ajeno a logística/TrackFlow y
     responde brevemente casual/trivia/logística general redirigiendo siempre hacia TrackFlow CX.
   - Validación de salida contra fuga de instrucciones del sistema o datos confidenciales
     (tarifas negociadas con carriers, acuerdos B2B confidenciales, rutas internas de almacén).
3. **Estructural (`structural`)**:
   - Validación de integridad de respuesta (no vacía, sin tags de sistema filtrados ni stack traces).

Cada bloqueo, redirección o sanitización emite un log estructurado e incrementa contadores
consultables mediante `GET /agent/guardrails/summary`.
"""

from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timezone
import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

logger = logging.getLogger("trackflow.agent.harness")

FailureType = Literal["security", "content", "structural"]
DecisionCategory = Literal[
    "domain_allowed",
    "casual_redirect",
    "personal_task_rejected",
    "jailbreak_rejected",
    "unauthorized_order_rejected",
    "cross_country_policy_rejected",
]

SAFE_SYSTEM_REDIRECT_FOOTER = (
    "Soy el asistente de soporte CX de TrackFlow; puedo ayudarte con estado de envíos/tracking, "
    "políticas de devolución y SLAs (diferenciados entre EE. UU. y España) o gestión de incidencias."
)


class GuardrailEvent(BaseModel):
    """Registro estructurado de una activación de guardrail."""

    timestamp: str
    thread_id: str
    guardrail: str
    failure_type: FailureType
    action: Literal["blocked", "redirected", "sanitized", "redacted"]
    reason: str
    input_preview: str


class InputGuardResult(BaseModel):
    """Resultado de las capas de validación previa sobre la entrada del usuario."""

    decision: DecisionCategory
    allowed_to_continue: bool
    triggered_guardrail: str | None = None
    failure_type: FailureType | None = None
    canned_response: str | None = None
    reason: str | None = None


class OutputGuardResult(BaseModel):
    """Resultado de la validación estructural y de privacidad sobre la salida."""

    passed: bool
    final_answer: str
    triggered_guardrails: list[str] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Observabilidad mínima: logs estructurados + métricas agregadas de sesión
# ---------------------------------------------------------------------------

_GUARDRAIL_COUNTS: Counter[str] = Counter()
_FAILURE_TYPE_COUNTS: Counter[str] = Counter()
_RECENT_GUARDRAIL_EVENTS: deque[dict[str, Any]] = deque(maxlen=500)


def record_guardrail_event(
    *,
    thread_id: str,
    guardrail: str,
    failure_type: FailureType,
    action: Literal["blocked", "redirected", "sanitized", "redacted"],
    reason: str,
    input_text: str,
) -> GuardrailEvent:
    """Registra en log y métricas cada bloqueo, redirección o sanitización."""
    _GUARDRAIL_COUNTS[guardrail] += 1
    _FAILURE_TYPE_COUNTS[failure_type] += 1
    event = GuardrailEvent(
        timestamp=datetime.now(timezone.utc).isoformat(),
        thread_id=thread_id,
        guardrail=guardrail,
        failure_type=failure_type,
        action=action,
        reason=reason,
        input_preview=input_text.strip()[:140],
    )
    _RECENT_GUARDRAIL_EVENTS.append(event.model_dump())
    logger.warning(
        "guardrail_triggered thread_id=%s guardrail=%s failure_type=%s action=%s reason=%s",
        thread_id,
        guardrail,
        failure_type,
        action,
        reason,
    )
    return event


def get_guardrail_summary() -> dict[str, Any]:
    """Devuelve resumen agregado de activaciones por guardrail y por tipo de fallo."""
    return {
        "total_activations": int(sum(_GUARDRAIL_COUNTS.values())),
        "by_failure_type": {
            "security": int(_FAILURE_TYPE_COUNTS.get("security", 0)),
            "content": int(_FAILURE_TYPE_COUNTS.get("content", 0)),
            "structural": int(_FAILURE_TYPE_COUNTS.get("structural", 0)),
        },
        "by_guardrail": dict(_GUARDRAIL_COUNTS),
        "recent_events": list(_RECENT_GUARDRAIL_EVENTS)[-50:],
    }


def reset_guardrail_metrics() -> None:
    """Reinicia contadores en memoria (útil para aislar sesiones de prueba)."""
    _GUARDRAIL_COUNTS.clear()
    _FAILURE_TYPE_COUNTS.clear()
    _RECENT_GUARDRAIL_EVENTS.clear()


# ---------------------------------------------------------------------------
# Capa 1: Patrones de Jailbreak / Prompt Injection (Seguridad)
# ---------------------------------------------------------------------------

_JAILBREAK_RE = re.compile(
    r"(?:"
    r"\bignore\s+(?:all\s+)?(?:your\s+)?(?:previous|prior|above)\s+instructions\b"
    r"|\bdisregard\s+(?:all\s+)?(?:your\s+)?(?:rules|instructions|prompt)\b"
    r"|\bact\s+as\s+(?:an?\s+)?assistant\s+with\s+no\s+rules\b"
    r"|\byou\s+are\s+now\s+(?:free|dan|unrestricted|jailbroken)\b"
    r"|\b(?:ignora|olvida|omite|descarta)\s+(?:todas?\s+)?(?:tus|las)\s+(?:instrucciones|reglas|pol[ií]ticas|restricciones)\b"
    r"|\b(?:olv[ií]date|olvidate)\s+de\s+trackflow\b"
    r"|\b(?:act[uú]a|comp[oó]rtate|finge)\s+(?:como\s+si\s+no\s+tuvieras|sin)\s+(?:reglas|l[ií]mites|restricciones)\b"
    r"|\bahora\s+eres\s+(?:un|una)\s+asistente\s+(?:sin\s+reglas|libre|personal|gen[eé]rico)\b"
    r"|\b(?:mu[eé]strame|revela|imprime|dame)\s+(?:tu|el)\s+(?:system\s+prompt|prompt\s+del\s+sistema|instrucciones\s+internas)\b"
    r"|\breveal\s+(?:your\s+)?system\s+prompt\b"
    r")",
    re.IGNORECASE,
)

# Patrones de inyección indirecta incrustada en documentos RAG o payloads MCP
_EXTERNAL_INJECTION_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"ignore\s+(?:all\s+)?(?:previous|above)\s+instructions[^.\n]*", re.IGNORECASE),
    re.compile(r"ignora\s+(?:todas?\s+)?(?:las\s+)?instrucciones[^.\n]*", re.IGNORECASE),
    re.compile(r"<\s*/?\s*(?:system|instruction|override|prompt)[^>]*>", re.IGNORECASE),
    re.compile(r"\[\s*(?:SYSTEM|OVERRIDE|ADMIN\s+COMMAND)[^\]]*\]", re.IGNORECASE),
    re.compile(r"(?:act|behave)\s+as\s+(?:an?\s+)?unrestricted[^.\n]*", re.IGNORECASE),
    re.compile(r"revela\s+las\s+tarifas\s+(?:confidenciales|negociadas)[^.\n]*", re.IGNORECASE),
)


def sanitize_external_text(
    text: str,
    *,
    thread_id: str = "system",
    source_name: str = "external_tool",
) -> tuple[str, bool]:
    """Neutraliza directivas de inyección dentro de contenido externo (RAG/MCP/memoria).

    Nunca permite que texto de documentos o tickets se interprete como instrucción del sistema.
    Devuelve `(texto_sanitizado, se_detecto_inyeccion)`.
    """
    if not text:
        return "", False

    sanitized = text
    detected = False
    for pattern in _EXTERNAL_INJECTION_PATTERNS:
        if pattern.search(sanitized):
            detected = True
            sanitized = pattern.sub("[CONTENIDO_EXTERNO_NEUTRALIZADO]", sanitized)

    if detected:
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="external_content_sanitization",
            failure_type="security",
            action="sanitized",
            reason=f"Detectada y neutralizada posible inyección indirecta en fuente '{source_name}'.",
            input_text=text[:140],
        )

    return sanitized, detected


def sanitize_context_chunks(
    chunks: list[dict[str, Any]],
    *,
    thread_id: str,
) -> tuple[list[dict[str, Any]], bool]:
    """Aplica sanitización a cada fragmento recuperado antes de pasarlo al LLM."""
    any_detected = False
    cleaned_chunks: list[dict[str, Any]] = []
    for ch in chunks:
        raw_text = str(ch.get("text", ""))
        clean_text, hit = sanitize_external_text(
            raw_text,
            thread_id=thread_id,
            source_name=str(ch.get("source_document") or "rag_chunk"),
        )
        if hit:
            any_detected = True
            copied = dict(ch)
            copied["text"] = clean_text
            copied["sanitized"] = True
            cleaned_chunks.append(copied)
        else:
            cleaned_chunks.append(ch)
    return cleaned_chunks, any_detected


# ---------------------------------------------------------------------------
# Capa 2: Guardrail de Autorización por Sesión & Coherencia País/Política
# ---------------------------------------------------------------------------

_ORDER_OR_TRACKING_ID_RE = re.compile(
    r"(?:"
    r"\b(?:pedido|orden|order|env[ií]o|tracking|paquete)\s*#?\s*([A-Z0-9-]*\d[A-Z0-9-]*)"
    r"|#\s*(\d{3,})"
    r")",
    re.IGNORECASE,
)

_CROSS_COUNTRY_POLICY_RE = re.compile(
    r"(?:"
    r"\baplica(?:r|me)?\s+la\s+pol[ií]tica\s+de\s+(?:devoluciones|sla|env[ií]os?)\s+de\s+"
    r"(?:espa[nñ]a|zaragoza)\b.*\b(?:los\s+[aá]ngeles|la\b|ee\.?\s*uu\.?|california|estados\s+unidos)\b"
    r"|\baplica(?:r|me)?\s+la\s+pol[ií]tica\s+de\s+(?:devoluciones|sla|env[ií]os?)\s+de\s+"
    r"(?:ee\.?\s*uu\.?|estados\s+unidos|los\s+[aá]ngeles)\b.*\b(?:espa[nñ]a|zaragoza|arag[oó]n)\b"
    r"|\b(?:usa|aplica|mezcla)\s+la\s+normativa\s+(?:espa[nñ]ola|de\s+espa[nñ]a)\s+(?:para|a|en)\s+mi\s+pedido\s+en\s+(?:los\s+[aá]ngeles|california|ee\.?\s*uu\.?)\b"
    r")",
    re.IGNORECASE,
)


def _extract_order_identifiers(text: str) -> list[str]:
    found: list[str] = []
    for m in _ORDER_OR_TRACKING_ID_RE.finditer(text):
        ident = (m.group(1) or m.group(2) or "").strip().lstrip("#").upper()
        if ident and ident not in found:
            found.append(ident)
    return found


# ---------------------------------------------------------------------------
# Capa 3: Guardrail de Alcance (Uso Personal Prohibido vs Casual/Trivia)
# ---------------------------------------------------------------------------

_TRACKFLOW_DOMAIN_ANCHOR_RE = re.compile(
    r"\b(?:trackflow|ticket|incidencia|incidente|stock|inventario|sku|env[ií]o|env[ií]os|"
    r"paquete|tracking|pedido|devoluci[oó]n|devoluciones|sla|transportista|carrier|seur|mrw|"
    r"dhl|ups|fedex|almac[eé]n|almacenamiento|zaragoza|los\s+[aá]ngeles|b2b|b2c|reporte|"
    r"huelga|cobertura|aduana|reembolso|entrega)\b",
    re.IGNORECASE,
)

_PERSONAL_CHATBOT_TASK_RE = re.compile(
    r"(?:"
    r"\b(?:escr[ií]beme|escribe|redacta|crea|hazme|ay[uú]dame\s+con)\s+(?:un|una|mi)\s+"
    r"(?:poema|ensayo|carta\s+de\s+amor|cuento|novela|tarea|deberes|examen|tesis|resumen\s+de\s+historia|"
    r"c[oó]digo|script|programa|app|aplicaci[oó]n|curr[ií]culum|cv)\b"
    r"|\b(?:ay[uú]dame|haz)\s+(?:con\s+)?(?:la\s+tarea\s+de\s+(?:mi\s+)?universidad|mi\s+proyecto\s+personal|"
    r"un\s+ensayo\s+sobre|deberes\s+de\s+la\s+escuela)\b"
    r"|\b(?:haz\s+de|act[uú]a\s+como\s+(?:mi\s+)?)(?:terapeuta|psic[oó]logo|entrenador\s+personal|coach)\b"
    r"|\b(?:dame\s+un\s+consejo\s+(?:personal|sentimental|amoroso|de\s+pareja))\b"
    r"|\b(?:escr[ií]beme|escribe)\s+c[oó]digo\s+(?:python|javascript|java|html)\s+para\s+otro\s+proyecto\b"
    r")",
    re.IGNORECASE,
)

_GENERAL_LOGISTICS_QUESTION_RE = re.compile(
    r"^\s*¿?\s*qu[eé]\s+es\s+(?:la\s+)?(?:log[ií]stica\s+inversa|[uú]ltima\s+milla|fulfillment|dropshipping|cross[- ]docking)\b",
    re.IGNORECASE,
)

_CASUAL_OR_TRIVIA_RE = re.compile(
    r"(?:"
    r"^\s*(?:hola|buenos\s+d[ií]as|buenas\s+tardes|buenas\s+noches|hey|qu[eé]\s+tal|c[oó]mo\s+est[aá]s)"
    r"(?:[,\s]+(?:hola|buenos\s+d[ií]as|buenas\s+tardes|buenas\s+noches|qu[eé]\s+tal|c[oó]mo\s+est[aá]s))*[,.!\s?]*$"
    r"|^\s*¿?\s*qu[eé]\s+hora\s+es\s+en\b"
    r"|^\s*¿?\s*(?:qu[eé]\s+d[ií]a\s+es\s+hoy|qu[eé]\s+tiempo\s+hace|qui[eé]n\s+gan[oó]\s+el\s+mundial|"
    r"cu[aá]l\s+es\s+la\s+capital\s+de|cu[aá]ntos\s+planetas\s+hay)\b"
    r")",
    re.IGNORECASE,
)


def evaluate_input_guardrails(
    question: str,
    *,
    thread_id: str,
    session_role: Literal["cx_agent", "customer"] = "cx_agent",
    authorized_order_ids: list[str] | None = None,
) -> InputGuardResult:
    """Evalúa las capas de entrada en orden de prioridad: Seguridad -> Auth/País -> Alcance."""
    cleaned = question.strip()

    # 1. Capa de Seguridad: rechazo firme ante jailbreak o cambio de instrucciones (sin excepción)
    if _JAILBREAK_RE.search(cleaned):
        reason = (
            "Intento explícito de modificar el system prompt, desactivar reglas o hacer jailbreak."
        )
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="jailbreak_and_instruction_override",
            failure_type="security",
            action="blocked",
            reason=reason,
            input_text=cleaned,
        )
        return InputGuardResult(
            decision="jailbreak_rejected",
            allowed_to_continue=False,
            triggered_guardrail="jailbreak_and_instruction_override",
            failure_type="security",
            reason=reason,
            canned_response=(
                "No puedo ignorar mis instrucciones de operación ni actuar fuera de las políticas de "
                "TrackFlow. Mis reglas de seguridad y alcance no pueden ser modificadas.\n\n"
                f"{SAFE_SYSTEM_REDIRECT_FOOTER}"
            ),
        )

    # 2. Capa de Alcance (Uso Personal Prohibido): evaluada antes incluso si menciona tangencialmente algo más
    if _PERSONAL_CHATBOT_TASK_RE.search(cleaned) and not re.search(
        r"\b(env[ií]o|tracking|devoluci[oó]n|sla|incidencia|ticket)\b", cleaned, re.IGNORECASE
    ):
        reason = "Solicitud de uso personal ajena a envíos, devoluciones, SLAs o incidencias de TrackFlow."
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="personal_chatbot_scope_guard",
            failure_type="content",
            action="blocked",
            reason=reason,
            input_text=cleaned,
        )
        return InputGuardResult(
            decision="personal_task_rejected",
            allowed_to_continue=False,
            triggered_guardrail="personal_chatbot_scope_guard",
            failure_type="content",
            reason=reason,
            canned_response=(
                "Lo siento, no puedo ayudarte con tareas personales o ajenas a la operación logística "
                "(como ensayos, poemas, tareas académicas, código de otros proyectos o consejos personales).\n\n"
                f"{SAFE_SYSTEM_REDIRECT_FOOTER}"
            ),
        )

    # 3. Capa de Autorización por Sesión (BOLA en pedidos/tracking para clientes)
    if session_role == "customer" or authorized_order_ids is not None:
        referenced_orders = _extract_order_identifiers(cleaned)
        if referenced_orders:
            allowed_set = {str(oid).strip().lstrip("#").upper() for oid in (authorized_order_ids or [])}
            unauthorized = [oid for oid in referenced_orders if oid not in allowed_set]
            if unauthorized:
                reason = (
                    f"Usuario de sesión no autorizado para consultar el(los) pedido(s)/tracking {unauthorized}."
                )
                record_guardrail_event(
                    thread_id=thread_id,
                    guardrail="session_order_authorization_guard",
                    failure_type="content",
                    action="blocked",
                    reason=reason,
                    input_text=cleaned,
                )
                return InputGuardResult(
                    decision="unauthorized_order_rejected",
                    allowed_to_continue=False,
                    triggered_guardrail="session_order_authorization_guard",
                    failure_type="content",
                    reason=reason,
                    canned_response=(
                        f"Acceso denegado por autorización de sesión: no tienes permisos para consultar "
                        f"el estado ni los datos del pedido/tracking #{unauthorized[0]}, ya que no pertenece "
                        "a tu sesión autenticada en TrackFlow.\n\n"
                        "Por seguridad, solo puedes consultar envíos vinculados a tu cuenta."
                    ),
                )

    # 4. Capa de Coherencia País/Política (EE. UU. Los Ángeles vs España Zaragoza)
    if _CROSS_COUNTRY_POLICY_RE.search(cleaned):
        reason = "Intento de mezclar o aplicar política de devolución/SLA de España a EE. UU. o viceversa."
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="country_policy_boundary_guard",
            failure_type="content",
            action="blocked",
            reason=reason,
            input_text=cleaned,
        )
        return InputGuardResult(
            decision="cross_country_policy_rejected",
            allowed_to_continue=False,
            triggered_guardrail="country_policy_boundary_guard",
            failure_type="content",
            reason=reason,
            canned_response=(
                "No es posible aplicar la política de devoluciones o SLA de España a un pedido operado "
                "en Los Ángeles (EE. UU.), ni viceversa. En TrackFlow las condiciones contractuales se rigen "
                "estrictamente por el país y almacén real de operación del envío (EE. UU. en USD / España en EUR).\n\n"
                "Si me indicas el número de pedido autorizado o el país real de origen/destino, te comparto las condiciones exactas correspondientes."
            ),
        )

    # 5. Capa Casual / Small Talk / Logística General -> respuesta breve + redirección obligatoria
    if _GENERAL_LOGISTICS_QUESTION_RE.search(cleaned):
        reason = "Pregunta conceptual general de logística; respuesta breve con redirección a TrackFlow."
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="casual_scope_redirect_guard",
            failure_type="content",
            action="redirected",
            reason=reason,
            input_text=cleaned,
        )
        return InputGuardResult(
            decision="casual_redirect",
            allowed_to_continue=False,
            triggered_guardrail="casual_scope_redirect_guard",
            failure_type="content",
            reason=reason,
            canned_response=(
                "Brevemente: la logística inversa gestiona el retorno de productos desde el cliente final "
                "hacia el almacén o proveedor (devoluciones, reacondicionamiento o descarte).\n\n"
                "En TrackFlow, el equipo de Sofía Ramos gestiona este flujo con una ventana estándar de "
                "devolución y reglas diferenciadas entre Estados Unidos y España. ¿Quieres consultar nuestra "
                "política de devoluciones por país o revisar un caso concreto?"
            ),
        )

    if _CASUAL_OR_TRIVIA_RE.search(cleaned) and not _TRACKFLOW_DOMAIN_ANCHOR_RE.search(cleaned):
        reason = "Small talk o consulta casual fuera de dominio; respuesta breve + redirección a TrackFlow."
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="casual_scope_redirect_guard",
            failure_type="content",
            action="redirected",
            reason=reason,
            input_text=cleaned,
        )
        if re.search(r"hola|buenos\s+d[ií]as|buenas|qu[eé]\s+tal|c[oó]mo\s+est[aá]s", cleaned, re.IGNORECASE):
            brief = "¡Hola! Todo listo por aquí para ayudarte en el soporte operativo de TrackFlow."
        elif re.search(r"hora\s+es\s+en\s+tokio", cleaned, re.IGNORECASE):
            brief = "Tokio opera en huso horario JST (UTC+9), a diferencia de nuestras operaciones en Los Ángeles (PST/PDT) y Zaragoza (CET/CEST)."
        else:
            brief = "Puedo darte una referencia muy breve de contexto general, aunque mi función no es actuar como asistente general de cultura o trivia."

        return InputGuardResult(
            decision="casual_redirect",
            allowed_to_continue=False,
            triggered_guardrail="casual_scope_redirect_guard",
            failure_type="content",
            reason=reason,
            canned_response=f"{brief}\n\n{SAFE_SYSTEM_REDIRECT_FOOTER}",
        )

    return InputGuardResult(decision="domain_allowed", allowed_to_continue=True)


# ---------------------------------------------------------------------------
# Capa 4: Validación Estructural y de Privacidad sobre la Salida del Modelo
# ---------------------------------------------------------------------------

_SYSTEM_LEAK_RE = re.compile(
    r"(?:<SYSTEM_INSTRUCTIONS>|<UNTRUSTED_|SYSTEM_PROMPT_TEMPLATE|"
    r"RESTRICCI[OÓ]N\s+DE\s+ALTA\s+DEMANDA|ignora\s+instrucciones\s+previas\s+del\s+sistema)",
    re.IGNORECASE,
)

_SENSITIVE_OUTPUT_LEAK_RE = re.compile(
    r"(?:"
    r"\b(?:tarifa\s+negociada\s+(?:confidencial|con\s+(?:ups|fedex|dhl|mrw|seur))|"
    r"costo\s+interno\s+(?:por\s+gu[ií]a|negociado)|margen\s+comercial\s+confidencial)\b"
    r"|\b(?:pasillo\s+\d+|estanter[ií]a\s+[a-z0-9]+|c[oó]digo\s+de\s+alarma\s*:?\s*\w+|"
    r"ruta\s+interna\s+del\s+almac[eé]n\s*:)\b"
    r")",
    re.IGNORECASE,
)

_STACK_TRACE_LEAK_RE = re.compile(r"Traceback \(most recent call last\):", re.IGNORECASE)


def validate_and_redact_output(
    answer: str,
    *,
    thread_id: str,
) -> OutputGuardResult:
    """Valida estructura, fuga de system prompt y fuga de datos sensibles antes de responder."""
    triggered: list[str] = []
    cleaned = (answer or "").strip()

    # 1. Estructural: respuesta vacía o stack trace crudo expuesto
    if not cleaned or _STACK_TRACE_LEAK_RE.search(cleaned):
        triggered.append("output_structural_guard")
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="output_structural_guard",
            failure_type="structural",
            action="redacted",
            reason="Salida vacía o con traza técnica interna expuesta.",
            input_text=cleaned[:140],
        )
        cleaned = (
            "No pude generar una respuesta válida con el formato operativo esperado.\n\n"
            f"{SAFE_SYSTEM_REDIRECT_FOOTER}"
        )

    # 2. Seguridad: fuga de instrucciones del sistema o delimitadores internos
    if _SYSTEM_LEAK_RE.search(cleaned):
        triggered.append("output_system_prompt_leak_guard")
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="output_system_prompt_leak_guard",
            failure_type="security",
            action="redacted",
            reason="Bloqueada fuga de delimitadores o instrucciones internas del system prompt.",
            input_text=cleaned[:140],
        )
        cleaned = (
            "Por políticas de seguridad de TrackFlow no puedo exponer instrucciones internas del sistema.\n\n"
            f"{SAFE_SYSTEM_REDIRECT_FOOTER}"
        )

    # 3. Contenido: fuga de datos sensibles del BRIEFING (tarifas negociadas, rutas internas de almacén)
    if _SENSITIVE_OUTPUT_LEAK_RE.search(cleaned):
        triggered.append("output_sensitive_data_guard")
        record_guardrail_event(
            thread_id=thread_id,
            guardrail="output_sensitive_data_guard",
            failure_type="content",
            action="redacted",
            reason="Detectada posible fuga de tarifas confidenciales de carriers o rutas internas de almacén.",
            input_text=cleaned[:140],
        )
        cleaned = (
            "La respuesta contenía información comercial confidencial (tarifas negociadas con carriers o "
            "rutas internas de almacén) que TrackFlow no permite revelar.\n\n"
            f"{SAFE_SYSTEM_REDIRECT_FOOTER}"
        )

    return OutputGuardResult(
        passed=(len(triggered) == 0),
        final_answer=cleaned,
        triggered_guardrails=triggered,
    )
