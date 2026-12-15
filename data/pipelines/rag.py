"""Pipeline de recuperación y generación RAG para TrackFlow (`data/pipelines/rag.py`).

Hito 7 — RAG y Base de Conocimiento:
- `retrieve(query, *, k=5, min_score=...)`: busca en Qdrant (`trackflow_knowledge`), filtra por
  umbral mínimo de similitud coseno y devuelve payloads limpios (sin objetos crudos del SDK).
- `generate_answer(question, context)`: paso independiente que construye el prompt de vendedor /
  account manager de TrackFlow y genera la respuesta con el LLM dedicado (`LLM_CHAT_MODEL`).
- `query(question)`: punto de entrada público que compone `retrieve()` + `generate_answer()`.
  Separar ambos pasos permite reutilizarlos luego en nodos de un agente LangGraph sin re-buscar.
"""

from __future__ import annotations

import os
from typing import Any

from qdrant_client import QdrantClient

from data.process.rag import (
    DEFAULT_COLLECTION_NAME,
    embed,
    get_chat_model_id,
    get_openai_compatible_client,
    get_qdrant_client,
)

DEFAULT_MIN_SCORE = float(os.getenv("RAG_MIN_SCORE", "0.35"))

NO_CONTEXT_ANSWER = (
    "No tengo información suficiente en la base de conocimiento oficial de TrackFlow para "
    "responder esa consulta con certeza. Por favor confirma directamente con Miguel Torres "
    "(Dirección Comercial) o el responsable operativo correspondiente antes de comprometer "
    "condiciones con el cliente."
)

SYSTEM_PROMPT_TEMPLATE = """Eres el asistente comercial de TrackFlow para account managers y equipo de desarrollo de negocio en llamadas con marcas cliente y prospectos.
Responde en español claro, profesional y directo, como lo haría un vendedor experto de TrackFlow, siguiendo estas reglas estrictas:

1. Usa ÚNICAMENTE la información contenida en los fragmentos de CONTEXTO RECUPERADO. Nunca inventes porcentajes, tarifas, plazos ni coberturas.
2. Conserva con exactitud los números, plazos y monedas del contexto (USD en Los Ángeles, EUR en Zaragoza).
3. RESTRICCIÓN DE ALTA DEMANDA: Nunca prometas cumplimiento de SLA en días de alta demanda declarados (Black Friday, Navidad, Rebajas de enero en España); advierte que los tiempos pueden extenderse hasta un 40% adicional y debe comunicarse con anticipación.
4. RESTRICCIÓN DE DEVOLUCIONES INTERNACIONALES: Nunca describas las devoluciones internacionales como automáticas; indica siempre que requieren gestión manual del equipo de Sofía Ramos.
5. RESTRICCIÓN DE DESCUENTOS DE ALMACENAMIENTO: Nunca ofrezcas ni apruebes un descuento de almacenamiento; aclara siempre que cualquier tarifa preferencial (para clientes > 50 m³/mes) requiere aprobación de Miguel Torres.
6. Si el contexto recuperado no alcanza para responder algún aspecto, dilo con honestidad sin improvisar datos.
7. Cita de forma natural el documento/sección fuente al final o dentro de la explicación para que el account manager tenga trazabilidad."""


def retrieve(
    query: str,
    *,
    k: int = 5,
    min_score: float = DEFAULT_MIN_SCORE,
    collection_name: str = DEFAULT_COLLECTION_NAME,
    qdrant_client: QdrantClient | None = None,
    embedding_client: Any | None = None,
) -> list[dict[str, Any]]:
    """Embeber consulta, buscar top-k en Qdrant y filtrar por umbral mínimo `min_score`."""
    cleaned_query = query.strip()
    if not cleaned_query:
        raise ValueError("La consulta no puede estar vacía.")

    query_vector = embed(cleaned_query, client=embedding_client)
    client = qdrant_client if qdrant_client is not None else get_qdrant_client()

    search_result = client.query_points(
        collection_name=collection_name,
        query=query_vector,
        limit=k,
        with_payload=True,
    )

    surviving_payloads: list[dict[str, Any]] = []
    for point in search_result.points:
        score = float(getattr(point, "score", 0.0) or 0.0)
        if score < min_score:
            continue
        payload = dict(getattr(point, "payload", None) or {})
        surviving_payloads.append(
            {
                "company": payload.get("company", "trackflow"),
                "source_document": payload.get("source_document", ""),
                "section": payload.get("section", ""),
                "language": payload.get("language", "es"),
                "chunk_index": int(payload.get("chunk_index", 0)),
                "text": str(payload.get("text", "")),
                "score": round(score, 4),
            }
        )

    return surviving_payloads


def _format_context_block(context: list[dict[str, Any]]) -> str:
    blocks: list[str] = []
    for idx, item in enumerate(context, start=1):
        source = item.get("source_document", "desconocido")
        section = item.get("section", "general")
        body = item.get("text", "")
        blocks.append(f"[Fragmento {idx} | fuente={source} | sección={section}]\n{body}")
    return "\n\n".join(blocks)


def generate_answer(
    question: str,
    context: list[dict[str, Any]],
    *,
    llm_client: Any | None = None,
    chat_model: str | None = None,
) -> str:
    """Genera respuesta final en voz de vendedor TrackFlow usando exclusivamente `context`."""
    if not context:
        return NO_CONTEXT_ANSWER

    model_id = (chat_model or get_chat_model_id()).strip()
    sdk_client = llm_client if llm_client is not None else get_openai_compatible_client()

    context_str = _format_context_block(context)
    user_prompt = (
        f"CONTEXTO RECUPERADO DE LA BASE DE CONOCIMIENTO DE TRACKFLOW:\n{context_str}\n\n"
        f"PREGUNTA DEL ACCOUNT MANAGER / CLIENTE:\n{question.strip()}\n\n"
        "Redacta una respuesta precisa, útil para la llamada comercial y 100% fiel al contexto:"
    )

    completion = sdk_client.chat.completions.create(
        model=model_id,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT_TEMPLATE},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.1,
    )
    content = completion.choices[0].message.content or ""
    return content.strip() or NO_CONTEXT_ANSWER


def query(
    question: str,
    *,
    k: int = 5,
    min_score: float = DEFAULT_MIN_SCORE,
    collection_name: str = DEFAULT_COLLECTION_NAME,
    qdrant_client: QdrantClient | None = None,
    embedding_client: Any | None = None,
    llm_client: Any | None = None,
    chat_model: str | None = None,
) -> str:
    """Punto de entrada público: ejecuta `retrieve()` seguido de `generate_answer()`."""
    context = retrieve(
        question,
        k=k,
        min_score=min_score,
        collection_name=collection_name,
        qdrant_client=qdrant_client,
        embedding_client=embedding_client,
    )
    return generate_answer(
        question,
        context,
        llm_client=llm_client,
        chat_model=chat_model,
    )
