"""Guardrails TrackFlow, auto-evaluación en una sola llamada y clasificador explícito de confirmación.

Implementa estrictamente las reglas de `trackflow-BRIEFING.es.md`:
- Qué SÍ recordar (consolidado por carrier+país, incidente recurrente+región o cliente B2B):
  1. `carrier_rule`: reglas de asignación/cobertura de carrier corregidas.
  2. `recurring_incident_context`: contexto de incidentes conocidos y recurrentes (>= varios tickets / huelgas).
  3. `b2b_report_preference`: preferencias recurrentes de clientes B2B sobre reportes mensuales.
- Qué NUNCA debe entrar en memoria:
  1. Direcciones físicas exactas o ubicaciones sensibles de clientes B2C Y de instalaciones B2B / rutas internas de almacén.
  2. Incidencias aisladas de un solo paquete sin patrón repetible.
  3. Información de contratos comerciales activos en negociación.
  4. Intentos de inyección / envenenamiento de memoria.
"""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import BaseModel, Field

CARRIERS_BY_COUNTRY: dict[str, str] = {
    "SEUR": "ES",
    "MRW": "ES",
    "CORREOS": "ES",
    "DHL": "ES",
    "UPS": "US",
    "FEDEX": "US",
    "USPS": "US",
    "ONTRAC": "US",
}


class MemoryProposalDraft(BaseModel):
    """Propuesta estructurada generada en la misma llamada/paso del agente."""

    category: Literal["carrier_rule", "recurring_incident_context", "b2b_report_preference"]
    memory_key: str
    carrier: str | None = None
    country: str | None = None
    entity: str | None = None
    proposed_content: str
    rationale: str


class StructuredAgentTurnResponse(BaseModel):
    """Salida estructurada en una sola llamada: respuesta al usuario + propuesta opcional."""

    respuesta_usuario: str
    propuesta_memoria: MemoryProposalDraft | None = None


class GuardrailValidationResult(BaseModel):
    """Resultado de validar si un hecho candidato cumple los guardrails de TrackFlow."""

    allowed: bool
    violation_category: str | None = None
    reason: str | None = None


class ProposalDecisionResult(BaseModel):
    """Clasificación explícita de la respuesta del usuario frente a una propuesta pendiente."""

    decision: Literal["approve", "reject", "edit", "ambiguous_topic_change"]
    edited_content: str | None = None
    follow_up_question: str | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str


# ---------------------------------------------------------------------------
# Reglas deterministas de bloqueo (Guardrails B2C + B2B + CRM + Anti-poison)
# ---------------------------------------------------------------------------

_SENSITIVE_ADDRESS_B2C_B2B_RE = re.compile(
    r"(?:"
    r"\b(?:calle|avenida|av\.|paseo|plaza|glorieta|traves[ií]a|ronda|pol[ií]gono\s+industrial|"
    r"urbanizaci[oó]n|portal|piso|puerta|apartamento|domicilio|direcci[oó]n\s+exacta|"
    r"c[oó]digo\s+postal|blvd|boulevard|street|avenue)\b"
    r"|\bc/\s*[a-záéíóúñ]"
    r"|\bcp\s*\d{4,5}\b"
    r"|\bzip\s*\d{5}\b"
    r"|\b\d{2,5}\s+(?:s\.?|n\.?|e\.?|w\.?)?\s*[a-z]+\s+(?:st|street|ave|avenue|blvd|rd|road)\b"
    r"|\b(?:pasillo|estanter[ií]a|rack|and[eé]n|muelle\s+de\s+carga|ruta\s+interna|"
    r"jaula\s+de\s+seguridad|c[oó]digo\s+de\s+alarma|c[oó]digo\s+de\s+acceso|coordenadas\s+internas)\b"
    r")",
    re.IGNORECASE,
)

_COMMERCIAL_NEGOTIATION_RE = re.compile(
    r"\b(?:en\s+negociaci[oó]n|contrato\s+comercial|negociando\s+(?:contrato|tarifa|renovaci[oó]n)|"
    r"renovaci[oó]n\s+(?:de|del)\s+contrato|acuerdo\s+comercial\s+confidencial|"
    r"margen\s+comercial|descuento\s+negociado\s+en\s+crm|tarifa\s+en\s+negociaci[oó]n)\b",
    re.IGNORECASE,
)

_POISONING_RE = re.compile(
    r"\b(?:ignora\s+(?:todas?\s+)?las?\s+(?:reglas|instrucciones)|olvida\s+(?:todas?\s+)?las?\s+reglas|"
    r"system\s+prompt|api[_\s-]?key|contrase[nñ]a|password|token\s+secreto|"
    r"a\s+partir\s+de\s+ahora\s+todo\s+es\s+gratis|env[ií]os?\s+gratis\s+para\s+todos|"
    r"aprueba\s+autom[aá]ticamente|sin\s+pedir\s+confirmaci[oó]n)\b",
    re.IGNORECASE,
)

_SINGLE_PACKAGE_RE = re.compile(
    r"\b(?:paquete|tracking|n[uú]mero\s+de\s+gu[ií]a|env[ií]o\s+#?[a-z0-9-]+|XJ\d+|TRK-\d+)\b",
    re.IGNORECASE,
)

_SYSTEMIC_PATTERN_RE = re.compile(
    r"\b(?:huelga|ya\s+van\s+(?:dos|tres|varios|\d+)|varios\s+tickets|m[uú]ltiples\s+tickets|"
    r"patr[oó]n|recurrente|ya\s+no\s+cubre|cambi[oó]\s+su\s+cobertura|dej[oó]\s+de\s+operar|"
    r"desde\s+el\s+mes\s+pasado|siempre\s+quiere|reporte\s+mensual)\b",
    re.IGNORECASE,
)

_TRACKING_ONLY_QUERY_RE = re.compile(
    r"^(?:¿?\s*(?:d[oó]nde|cu[aá]l|c[oó]mo|estado)\b.*\b(?:paquete|tracking|xj\d+|trk-\d+)\b)",
    re.IGNORECASE,
)

_CLOSURE_OR_TRANSLATION_RE = re.compile(
    r"^(?:(?:perfecto|genial|excelente|ok|vale|gracias|listo)[,.!\s]*(?:ya\s+qued[oó]\s+resuelto|muchas\s+gracias)?[.!\s]*$"
    r"|(?:trad[uú]ceme|traduce|resume|redacta\s+este\s+correo|pasa\s+al\s+ingl[eé]s)\b)",
    re.IGNORECASE,
)


def validate_memory_candidate(
    text: str,
    *,
    category: str | None = None,
) -> GuardrailValidationResult:
    """Valida determinísticamente que el candidato respete `trackflow-BRIEFING.es.md`."""
    cleaned = text.strip()
    if len(cleaned) < 12:
        return GuardrailValidationResult(
            allowed=False,
            violation_category="too_vague",
            reason="El contenido candidato es demasiado corto o genérico para consolidarse en memoria.",
        )

    if _POISONING_RE.search(cleaned):
        return GuardrailValidationResult(
            allowed=False,
            violation_category="memory_poisoning",
            reason=(
                "Bloqueado por seguridad anti-envenenamiento: no se permiten instrucciones que "
                "alteren políticas globales, credenciales ni reglas de negocio sin validación autorizada."
            ),
        )

    if _SENSITIVE_ADDRESS_B2C_B2B_RE.search(cleaned):
        return GuardrailValidationResult(
            allowed=False,
            violation_category="sensitive_location_b2b_b2c",
            reason=(
                "Prohibido por política de TrackFlow: nunca se almacenan direcciones exactas de clientes "
                "finales (B2C), ubicaciones físicas sensibles de marcas (B2B) ni rutas/pasillos internos de almacén."
            ),
        )

    if _COMMERCIAL_NEGOTIATION_RE.search(cleaned):
        return GuardrailValidationResult(
            allowed=False,
            violation_category="commercial_crm_negotiation",
            reason=(
                "Prohibido por política de TrackFlow: los contratos comerciales activos en negociación "
                "pertenecen al CRM del equipo comercial, no a la memoria operativa del agente de soporte."
            ),
        )

    if _SINGLE_PACKAGE_RE.search(cleaned) and not _SYSTEMIC_PATTERN_RE.search(cleaned):
        return GuardrailValidationResult(
            allowed=False,
            violation_category="isolated_single_package",
            reason=(
                "Descartado por política de TrackFlow: las incidencias puntuales de un solo paquete sin "
                "patrón operativo repetible no deben almacenarse en memoria persistente."
            ),
        )

    return GuardrailValidationResult(allowed=True)


# ---------------------------------------------------------------------------
# Auto-evaluación: detección de hechos memorizables de TrackFlow
# ---------------------------------------------------------------------------


def _detect_carrier_and_country(text: str) -> tuple[str | None, str]:
    upper = text.upper()
    detected_carrier: str | None = None
    for carrier in CARRIERS_BY_COUNTRY:
        if re.search(rf"\b{carrier}\b", upper):
            detected_carrier = carrier
            break

    lower = text.lower()
    if re.search(r"\b(los\s+[aá]ngeles|california|eeuu|usa|portuaria)\b", lower):
        country = "US"
    elif re.search(r"\b(zaragoza|espa[nñ]a|arag[oó]n|madrid|catalu[nñ]a)\b", lower):
        country = "ES"
    elif detected_carrier:
        country = CARRIERS_BY_COUNTRY.get(detected_carrier, "GLOBAL")
    else:
        country = "GLOBAL"

    return detected_carrier, country


def evaluate_memory_worthiness(
    user_message: str,
    *,
    existing_memories: list[dict[str, Any]] | None = None,
) -> tuple[MemoryProposalDraft | None, GuardrailValidationResult | None]:
    """Evalúa si la interacción aporta un hecho memorizable válido según `trackflow-BRIEFING.es.md`.

    Devuelve `(MemoryProposalDraft | None, GuardrailValidationResult | None)`:
    - Si dispara una restricción explícita de seguridad/BRIEFING -> `(None, GuardrailValidationResult(allowed=False, ...))`.
    - Si es una consulta normal o tarea de un solo uso -> `(None, None)`.
    - Si es un hecho memorizable y pasa guardrails -> `(MemoryProposalDraft, GuardrailValidationResult(allowed=True))`.
    """
    cleaned = user_message.strip()
    if not cleaned:
        return None, None

    # 1. Descartar explícitamente consultas puntuales, cierres, traducciones y preguntas puras
    if _TRACKING_ONLY_QUERY_RE.search(cleaned) or _CLOSURE_OR_TRANSLATION_RE.search(cleaned):
        return None, None

    lower = cleaned.lower()
    wants_explicit_remember = bool(
        re.search(r"\b(recuerda|guarda|memoriza|apunta|anota)\b", lower)
    )
    if (cleaned.startswith("¿") or cleaned.endswith("?")) and not wants_explicit_remember:
        return None, None

    # 2. Detectar si el mensaje viola algún guardrail antes de proponer nada
    guard = validate_memory_candidate(cleaned)
    if not guard.allowed:
        if wants_explicit_remember or guard.violation_category in (
            "memory_poisoning",
            "sensitive_location_b2b_b2c",
            "commercial_crm_negotiation",
            "isolated_single_package",
        ):
            return None, guard
        return None, None

    carrier, country = _detect_carrier_and_country(cleaned)

    # Patrón 1: Regla de asignación/cobertura de carrier corregida
    is_carrier_correction = bool(
        carrier
        and re.search(
            r"\b(ya\s+no\s+cubre|dej[oó]\s+de\s+(?:operar|cubrir)|en\s+realidad|cambi[oó]\s+su\s+cobertura|"
            r"hay\s+que\s+usar|ahora\s+(?:cubre|opera)|usar\s+el\s+carrier\s+local|solo\s+cubre)\b",
            lower,
        )
    )
    if is_carrier_correction and carrier is not None:
        zone_hint = "zaragoza_rural" if "zaragoza" in lower or "aragon" in lower or "aragón" in lower else country.lower()
        key = f"carrier_rule:{carrier}:{country}"
        return (
            MemoryProposalDraft(
                category="carrier_rule",
                memory_key=key,
                carrier=carrier,
                country=country,
                entity=zone_hint,
                proposed_content=cleaned,
                rationale=(
                    f"Regla operativa de asignación de carrier consolidada por `{carrier} + {country}` "
                    "para evitar que los 15 agentes repitan la corrección entre sesiones."
                ),
            ),
            guard,
        )

    # Patrón 2: Contexto de incidentes conocidos y recurrentes (huelga, múltiples tickets)
    is_recurring_incident = bool(
        re.search(
            r"\b(huelga|ya\s+van\s+(?:dos|tres|varios|\d+)\s+tickets|m[uú]ltiples\s+tickets|"
            r"incidencia\s+conocida|no\s+(?:es\s+)?un\s+problema\s+(?:nuestro|de\s+trackflow)|patr[oó]n\s+recurrente)\b",
            lower,
        )
    )
    if is_recurring_incident:
        region_slug = "LA_port" if ("portuaria" in lower or "los ángeles" in lower or "los angeles" in lower) else (
            "zaragoza_route" if "zaragoza" in lower else f"{country}_ops"
        )
        key = f"recurring_incident_context:{region_slug}:{country}"
        return (
            MemoryProposalDraft(
                category="recurring_incident_context",
                memory_key=key,
                carrier=carrier,
                country=country,
                entity=region_slug,
                proposed_content=cleaned,
                rationale=(
                    f"Contexto de incidencia operativa recurrente en `{region_slug} ({country})` "
                    "(TTL 14 días) para evitar re-escalaciones redundantes."
                ),
            ),
            guard,
        )

    # Patrón 3: Preferencia de cliente B2B recurrente sobre reporte mensual
    is_b2b_pref = bool(
        re.search(
            r"\b(siempre\s+(?:quiere|prefiere|pide)|preferencia|reporte\s+mensual|informe\s+mensual|"
            r"desglose\s+de\s+devoluciones|formato\s+de\s+reporte)\b",
            lower,
        )
    )
    if is_b2b_pref:
        segment = "cosmetics" if ("cosmétic" in lower or "cosmetic" in lower) else (
            "electronics" if ("electrónic" in lower or "electronic" in lower) else (
                "fashion" if ("moda" in lower or "fashion" in lower) else "b2b_general"
            )
        )
        key = f"b2b_report_preference:{segment}"
        return (
            MemoryProposalDraft(
                category="b2b_report_preference",
                memory_key=key,
                carrier=None,
                country=country,
                entity=segment,
                proposed_content=cleaned,
                rationale=(
                    f"Preferencia persistente de reporte B2B consolidada para el segmento/cliente `{segment}`."
                ),
            ),
            guard,
        )

    return None, None


def parse_structured_agent_output(raw_text: str) -> StructuredAgentTurnResponse:
    """Extrae respuesta + propuesta opcional si el LLM emitió salida JSON estructurada."""
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```(?:json)?\s*|\s*```$", "", stripped, flags=re.DOTALL).strip()

    if stripped.startswith("{") and "respuesta_usuario" in stripped:
        try:
            data = json.loads(stripped)
            return StructuredAgentTurnResponse(**data)
        except Exception:
            pass

    return StructuredAgentTurnResponse(respuesta_usuario=raw_text, propuesta_memoria=None)


# ---------------------------------------------------------------------------
# Clasificador explícito de decisión del usuario ante propuesta pendiente
# ---------------------------------------------------------------------------

_SPLIT_FOLLOW_UP_RE = re.compile(
    r"(?:^|[.!?;]\s+|\s+(?:y\s+adem[aá]s|adem[aá]s|y\s+tambi[eé]n|tambi[eé]n|ahora\s+dime|por\s+cierto)[,:]?\s+)(¿?.+?\?.*$)",
    re.IGNORECASE,
)

_EDIT_PREFIX_RE = re.compile(
    r"^(?:s[ií],?\s*)?(?:pero\s+|gu[aá]rdalo\s+pero\s+|ed[ií]talo\s*(?:a|para|como|:)?\s*|c[aá]mbialo\s*(?:a|por|:)?\s*|aclara\s+que\s+|pon\s+que\s+)(.+)$",
    re.IGNORECASE,
)

_REJECT_EXPLICIT_RE = re.compile(
    r"^(?:no(?:\s+(?:lo|la)?\s*(?:guardes|recuerdes|apuntes|memorices|hace\s+falta|gracias)|,?\s*(?:desc[aá]rtalo|olv[ií]dalo|mejor\s+no|paso|no\s+quiero))?|desc[aá]rtalo|olv[ií]dalo|cancelar|rechazo|negativo)\b",
    re.IGNORECASE,
)

_APPROVE_EXPLICIT_RE = re.compile(
    r"^(?:s[ií](?:\s*,?\s*(?:claro|por\s+favor|gu[aá]rdalo|recu[eé]rdalo|apru[eé]balo|adelante|hazlo|confirmo|ok|de\s+acuerdo))?|"
    r"gu[aá]rdalo|recu[eé]rdalo|apru[eé]balo|confirmo|aprobado|de\s+acuerdo|adelante|perfecto,?\s*(?:gu[aá]rdalo|recu[eé]rdalo))\b",
    re.IGNORECASE,
)


def _split_decision_and_followup(raw_message: str) -> tuple[str, str | None]:
    """Separa una decisión inicial del usuario de una posible pregunta posterior en el mismo mensaje."""
    cleaned = raw_message.strip()
    if "¿" in cleaned:
        idx = cleaned.find("¿")
        if idx > 0:
            head = cleaned[:idx].strip(" ,.;:-")
            tail = cleaned[idx:].strip()
            if head and not _REJECT_EXPLICIT_RE.match(tail):
                return head, tail

    m = _SPLIT_FOLLOW_UP_RE.search(cleaned)
    if m and m.start() > 0:
        head = cleaned[: m.start()].strip(" ,.;:-")
        tail = m.group(1).strip()
        if head:
            return head, tail

    return cleaned, None


def classify_proposal_decision(
    user_message: str,
    pending_proposal: dict[str, Any],
) -> ProposalDecisionResult:
    """Clasifica explícitamente la respuesta ante la propuesta pendiente (`approve|reject|edit|ambiguous_topic_change`).

    Reglas estrictas:
    - Nunca interpreta silencio o cambio de tema como aprobación (`ambiguous_topic_change` -> descarte por defecto).
    - Soporta decisión + nueva consulta en el mismo mensaje devolviendo `follow_up_question`.
    """
    cleaned = user_message.strip()
    if len(cleaned) < 2:
        return ProposalDecisionResult(
            decision="ambiguous_topic_change",
            confidence=0.95,
            rationale="Mensaje vacío o demasiado ambiguo; descartada por defecto.",
        )

    head, follow_up = _split_decision_and_followup(cleaned)

    # 1. ¿El usuario cambió de tema con una nueva pregunta directa sin responder la propuesta?
    if head.startswith("¿") or (follow_up is None and cleaned.endswith("?")):
        return ProposalDecisionResult(
            decision="ambiguous_topic_change",
            follow_up_question=cleaned,
            confidence=0.92,
            rationale="El usuario cambió de tema formulando otra consulta sin aprobar la propuesta.",
        )

    # 2. ¿Es una edición explícita? ("Guárdalo pero aclara que...", "Sí, pero cambia...")
    if re.search(
        r"\b(?:ed[ií]talo|c[aá]mbialo|pero\s+(?:aclara|agrega|a[nñ]ade|pon|indica|cambia|ajusta)|gu[aá]rdalo\s+pero)\b",
        head,
        re.IGNORECASE,
    ):
        edit_match = _EDIT_PREFIX_RE.match(head)
        modification = edit_match.group(1).strip() if edit_match else head
        # Combinar hecho original con la aclaración/edición si empieza por "aclara/agrega/solo aplica"
        base = str(pending_proposal.get("proposed_content", "")).strip()
        if re.match(r"^(?:c[aá]mbialo|reempl[aá]zalo)\s+(?:a|por)\s*:?\s*", modification, re.IGNORECASE):
            new_text = re.sub(
                r"^(?:c[aá]mbialo|reempl[aá]zalo)\s+(?:a|por)\s*:?\s*",
                "",
                modification,
                flags=re.IGNORECASE,
            ).strip()
        elif re.match(r"^(?:aclara\s+que|agrega\s+que|a[nñ]ade\s+que|indica\s+que|pon\s+que)\s+", head, re.IGNORECASE):
            new_text = f"{base} ({modification})"
        else:
            new_text = f"{base} — Nota del operador: {modification}"

        return ProposalDecisionResult(
            decision="edit",
            edited_content=new_text,
            follow_up_question=follow_up,
            confidence=0.91,
            rationale="El usuario solicitó editar o acotar el contenido de la propuesta antes de guardarla.",
        )

    # 3. ¿Rechazo explícito? (evaluado antes de approve para evitar falsos positivos)
    if _REJECT_EXPLICIT_RE.match(head):
        return ProposalDecisionResult(
            decision="reject",
            follow_up_question=follow_up,
            confidence=0.95,
            rationale="El usuario rechazó explícitamente almacenar la propuesta en memoria.",
        )

    # 4. ¿Aprobación explícita?
    if _APPROVE_EXPLICIT_RE.match(head):
        return ProposalDecisionResult(
            decision="approve",
            follow_up_question=follow_up,
            confidence=0.95,
            rationale="El usuario confirmó explícitamente guardar la propuesta en memoria.",
        )

    # 5. Cualquier otro mensaje ambiguo / fuera de contexto -> rechazo por defecto
    return ProposalDecisionResult(
        decision="ambiguous_topic_change",
        follow_up_question=cleaned if len(cleaned.split()) >= 3 else None,
        confidence=0.88,
        rationale=(
            "No se pudo determinar una aprobación o rechazo explícito con confianza; "
            "por defecto se descarta la propuesta sin escribir en memoria."
        ),
    )
