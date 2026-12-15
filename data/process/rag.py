"""Preparación del corpus, chunking semántico, embeddings e indexación Qdrant (`data/process/rag.py`).

Hito 7 — RAG y Base de Conocimiento (TrackFlow):
- Corpus fuente: `docs/company-knowledge-base/*.es.md`
- Colección Qdrant exacta: `trackflow_knowledge`
- Estrategia de chunking semántico: preserva encabezados y fusiona párrafos introductorios
  terminados en `:` junto con su lista de reglas/condiciones contigua, evitando cortar políticas
  o tarifas por la mitad. Cada documento produce al menos 3 chunks autocontenidos.
- Idempotencia de `setup()`: usa UUIDv5 deterministas derivados de `(company, source_document, chunk_index)`
  de modo que re-ejecutar `setup()` hace upsert limpio sin duplicar puntos en Qdrant.
- Separación estricta de modelos: `embed()` utiliza un modelo dedicado (`EMBEDDING_MODEL`), nunca
  el modelo de generación (`LLM_CHAT_MODEL`).
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any
import uuid

from dotenv import load_dotenv
from openai import OpenAI
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams

REPO_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(REPO_ROOT / ".env", override=False)

KNOWLEDGE_BASE_DIR = REPO_ROOT / "docs" / "company-knowledge-base"
DEFAULT_COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "trackflow_knowledge").strip() or "trackflow_knowledge"
COMPANY_ID = "trackflow"
DEFAULT_LANGUAGE = "es"

DEFAULT_EMBEDDING_MODEL = "online/openrouter/perplexity/pplx-embed-v1-0.6b"
DEFAULT_LLM_CHAT_MODEL = "online/openrouter/openai/gpt-6-luna"
DEFAULT_LLM_BASE_URL = "https://llm.4geeks.ai/v1"

SOURCE_DOCUMENT_MAP: dict[str, str] = {
    "trackflow-sla-delivery.es.md": "sla-delivery",
    "trackflow-returns-policy.es.md": "returns-policy",
    "trackflow-carrier-coverage.es.md": "carrier-coverage",
    "trackflow-storage-pricing.es.md": "storage-pricing",
}


@dataclass(frozen=True)
class SemanticChunk:
    """Unidad semántica lista para embeber e indexar en Qdrant."""

    point_id: str
    company: str
    source_document: str
    section: str
    language: str
    chunk_index: int
    text: str

    def to_payload(self) -> dict[str, Any]:
        return {
            "company": self.company,
            "source_document": self.source_document,
            "section": self.section,
            "language": self.language,
            "chunk_index": self.chunk_index,
            "text": self.text,
        }


def get_embedding_model_id() -> str:
    return (os.getenv("EMBEDDING_MODEL") or DEFAULT_EMBEDDING_MODEL).strip()


def get_chat_model_id() -> str:
    return (os.getenv("LLM_CHAT_MODEL") or DEFAULT_LLM_CHAT_MODEL).strip()


def _resolve_llm_api_key() -> str:
    api_key = (
        os.getenv("GEEKS_LLM_API_KEY")
        or os.getenv("LLM_API_KEY")
        or os.getenv("OPENAI_API_KEY")
        or ""
    ).strip()
    if not api_key:
        raise RuntimeError(
            "Falta la credencial LLM de 4Geeks (GEEKS_LLM_API_KEY o LLM_API_KEY en .env)."
        )
    return api_key


def _resolve_llm_base_url() -> str:
    return (os.getenv("LLM_API_BASE_URL") or DEFAULT_LLM_BASE_URL).strip().rstrip("/")


def get_openai_compatible_client() -> OpenAI:
    """Crea cliente OpenAI-compatible apuntando al gateway de 4Geeks (`https://llm.4geeks.ai/v1`)."""
    return OpenAI(
        api_key=_resolve_llm_api_key(),
        base_url=_resolve_llm_base_url(),
    )


def get_qdrant_client() -> QdrantClient:
    """Construye cliente oficial de Qdrant desde `QDRANT_URL` (default `http://localhost:6333`)."""
    qdrant_url = os.getenv("QDRANT_URL", "http://localhost:6333").strip() or "http://localhost:6333"
    qdrant_api_key = (os.getenv("QDRANT_API_KEY") or "").strip() or None
    # Evitar que proxies corporativos/locales intercepten tráfico hacia Qdrant local o en Docker
    for env_key in ("NO_PROXY", "no_proxy"):
        existing = [h.strip() for h in os.getenv(env_key, "").split(",") if h.strip()]
        for host in ("localhost", "127.0.0.1", "qdrant"):
            if host not in existing:
                existing.append(host)
        os.environ[env_key] = ",".join(existing)
    return QdrantClient(url=qdrant_url, api_key=qdrant_api_key)


def normalize_text_for_embedding(text: str) -> str:
    """Normaliza espacios y saltos preservando signos, porcentajes, monedas y acentos."""
    collapsed = re.sub(r"[ \t]+", " ", text.strip())
    collapsed = re.sub(r"\n{3,}", "\n\n", collapsed)
    return collapsed


def _derive_section_title(doc_title: str, block_text: str, idx: int) -> str:
    """Extrae un título descriptivo de sección para trazabilidad en el payload de Qdrant."""
    first_line = block_text.splitlines()[0].strip()
    if first_line.startswith("##"):
        return first_line.lstrip("#").strip()

    lowered = block_text.lower()
    if "estados unidos (los ángeles)" in lowered:
        return "Cobertura Estados Unidos (Los Ángeles)"
    if "españa (zaragoza)" in lowered:
        return "Cobertura España (Zaragoza)"
    if "selección de transportista" in lowered:
        return "Regla de selección y excepciones (Carlos Vega)"
    if "alta demanda" in lowered or "black friday" in lowered:
        return "Días de alta demanda y exclusión de SLA"
    if "sla comprometido" in lowered or "compensación" in lowered:
        return "SLA contractual y compensación"
    if "envío estándar" in lowered or "tipos de servicio" in lowered:
        return "Tipos de servicio y plazos de entrega"
    if "proceso estándar de devoluciones" in lowered:
        return "Flujo estándar de devoluciones"
    if "ventana de devolución estándar" in lowered:
        return "Ventana de devolución estándar"
    if "costos de devolución" in lowered:
        return "Responsabilidad de costos de devolución"
    if "devoluciones internacionales" in lowered:
        return "Devoluciones internacionales y alcance operativo"
    if "tarifa estándar" in lowered:
        return "Tarifas estándar y recargo de larga duración"
    if "antigüedad de inventario" in lowered:
        return "Reporte de antigüedad de inventario"
    if "tarifa preferencial" in lowered or "miguel torres" in lowered:
        return "Descuentos por volumen (> 50 m³)"
    return f"{doc_title} — Sección {idx + 1}"


def _is_list_block(block: str) -> bool:
    first_line = block.lstrip().splitlines()[0].lstrip()
    return bool(re.match(r"^(?:[-*+]|\d+\.)\s+", first_line))


def parse_markdown_into_semantic_chunks(
    markdown_text: str,
    *,
    source_document: str,
    company: str = COMPANY_ID,
    language: str = DEFAULT_LANGUAGE,
) -> list[SemanticChunk]:
    """Divide un documento Markdown en unidades semánticas autocontenidas sin cortar reglas."""
    lines = [line.rstrip() for line in markdown_text.splitlines()]
    doc_title = source_document
    body_lines: list[str] = []

    for line in lines:
        if line.startswith("# ") and doc_title == source_document:
            doc_title = line[2:].strip()
            continue
        body_lines.append(line)

    raw_blocks = [b.strip() for b in "\n".join(body_lines).split("\n\n") if b.strip()]

    # Fusionar párrafos introductorios terminados en `:` con el bloque inmediatamente posterior
    merged_blocks: list[str] = []
    i = 0
    while i < len(raw_blocks):
        current = raw_blocks[i]
        if current.endswith(":") and i + 1 < len(raw_blocks):
            merged_blocks.append(f"{current}\n\n{raw_blocks[i + 1]}")
            i += 2
            continue
        merged_blocks.append(current)
        i += 1

    # Caso especial: si la última sección corta (ej. alcance final de returns-policy) es breve y
    # complementa el bloque anterior, mantenemos bloques >= 4 o los fusionamos solo si < 3 chunks
    chunks: list[SemanticChunk] = []
    for chunk_idx, block in enumerate(merged_blocks):
        section = _derive_section_title(doc_title, block, chunk_idx)
        contextual_text = normalize_text_for_embedding(f"{doc_title} — {section}\n\n{block}")
        point_uuid = str(
            uuid.uuid5(uuid.NAMESPACE_URL, f"{company}:{source_document}:{chunk_idx}")
        )
        chunks.append(
            SemanticChunk(
                point_id=point_uuid,
                company=company,
                source_document=source_document,
                section=section,
                language=language,
                chunk_index=chunk_idx,
                text=contextual_text,
            )
        )
    return chunks


def load_and_chunk_knowledge_base(
    kb_dir: Path | str = KNOWLEDGE_BASE_DIR,
) -> list[SemanticChunk]:
    """Lee y fragmenta semánticamente los 4 documentos fuente de TrackFlow."""
    base_path = Path(kb_dir)
    if not base_path.exists():
        raise FileNotFoundError(f"No existe la carpeta de base de conocimiento: {base_path}")

    all_chunks: list[SemanticChunk] = []
    for filename, source_doc in SOURCE_DOCUMENT_MAP.items():
        file_path = base_path / filename
        if not file_path.exists():
            raise FileNotFoundError(f"Falta el documento fuente obligatorio: {file_path}")
        raw_md = file_path.read_text(encoding="utf-8")
        doc_chunks = parse_markdown_into_semantic_chunks(
            raw_md,
            source_document=source_doc,
        )
        if len(doc_chunks) < 3:
            raise ValueError(
                f"El documento {filename} produjo {len(doc_chunks)} chunks; el BRIEFING exige >= 3."
            )
        all_chunks.extend(doc_chunks)

    return all_chunks


def embed(
    text: str,
    *,
    client: Any | None = None,
    model: str | None = None,
) -> list[float]:
    """Convierte `text` en un vector usando el modelo de embeddings dedicado de 4Geeks.

    Usa exactamente la misma normalización y modelo tanto al indexar en `setup()` como al
    consultar en `retrieve()`. Nunca reutiliza el modelo de generación (`LLM_CHAT_MODEL`).
    """
    cleaned = normalize_text_for_embedding(text)
    if not cleaned:
        raise ValueError("No se puede embeber un texto vacío.")

    embedding_model = (model or get_embedding_model_id()).strip()
    chat_model = get_chat_model_id()
    if embedding_model == chat_model:
        raise ValueError(
            f"El modelo de embeddings ({embedding_model}) no puede coincidir con el modelo de generación ({chat_model})."
        )

    sdk_client = client if client is not None else get_openai_compatible_client()
    response = sdk_client.embeddings.create(
        model=embedding_model,
        input=cleaned,
    )
    return [float(x) for x in response.data[0].embedding]


def setup(
    *,
    kb_dir: Path | str = KNOWLEDGE_BASE_DIR,
    collection_name: str = DEFAULT_COLLECTION_NAME,
    qdrant_client: QdrantClient | None = None,
    embedding_client: Any | None = None,
    recreate: bool = False,
) -> dict[str, Any]:
    """Indexa de forma idempotente el corpus de TrackFlow en Qdrant (`trackflow_knowledge`).

    Estrategia de idempotencia:
    1. Si la colección no existe (o `recreate=True`), la crea con `Distance.COSINE` y la dimensión
       exacta devuelta por `embed()`.
    2. Cada chunk posee un UUIDv5 determinista basado en `(company, source_document, chunk_index)`,
       por lo que ejecutar `setup()` repetidas veces actualiza puntos existentes sin duplicarlos.
    """
    chunks = load_and_chunk_knowledge_base(kb_dir=kb_dir)
    vectors = [embed(chunk.text, client=embedding_client) for chunk in chunks]
    vector_dim = len(vectors[0])

    client = qdrant_client if qdrant_client is not None else get_qdrant_client()
    existing_names = {col.name for col in client.get_collections().collections}

    if recreate and collection_name in existing_names:
        client.delete_collection(collection_name=collection_name)
        existing_names.discard(collection_name)

    if collection_name not in existing_names:
        client.create_collection(
            collection_name=collection_name,
            vectors_config=VectorParams(size=vector_dim, distance=Distance.COSINE),
        )

    points = [
        PointStruct(
            id=chunk.point_id,
            vector=vector,
            payload=chunk.to_payload(),
        )
        for chunk, vector in zip(chunks, vectors)
    ]
    client.upsert(collection_name=collection_name, points=points)

    per_doc: dict[str, int] = {}
    for ch in chunks:
        per_doc[ch.source_document] = per_doc.get(ch.source_document, 0) + 1

    return {
        "collection_name": collection_name,
        "vector_dimension": vector_dim,
        "chunks_indexed": len(points),
        "chunks_per_document": per_doc,
        "embedding_model": get_embedding_model_id(),
    }
