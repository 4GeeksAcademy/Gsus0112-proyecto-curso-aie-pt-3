"""Pruebas unitarias del sistema RAG y endpoint `/knowledge/query` (`tests/pipelines/test_rag.py`)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

import data.pipelines.rag as rag_pipeline
import data.process.rag as rag_process
from data.eval.evaluate_rag_retrieval import evaluate_recall_at_k
from data.pipelines.rag import NO_CONTEXT_ANSWER, generate_answer, query, retrieve
from data.process.rag import (
    DEFAULT_COLLECTION_NAME,
    KNOWLEDGE_BASE_DIR,
    embed,
    load_and_chunk_knowledge_base,
    setup,
)
from tests.test_serialization_audit import _asgi_json

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeEmbeddingClient:
    """Genera embeddings deterministas basados en palabras clave de dominio para pruebas offline."""

    KEYWORDS = [
        "sla",
        "entrega",
        "black friday",
        "rebajas",
        "alta demanda",
        "devolucion",
        "devoluciones",
        "internacionales",
        "sofia ramos",
        "aragon",
        "seur",
        "mrw",
        "ups",
        "fedex",
        "dhl",
        "carlos vega",
        "almacenamiento",
        "metro cubico",
        "miguel torres",
        "descuento",
        "compensacion",
        "ventana",
    ]

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.embeddings = SimpleNamespace(create=self._create)

    @staticmethod
    def _strip_accents(text: str) -> str:
        table = str.maketrans("áéíóúüñ", "aeiouun")
        return text.lower().translate(table)

    def _vectorize(self, text: str) -> list[float]:
        norm_text = self._strip_accents(text)
        domain_vec = [1.0 if kw in norm_text else 0.0 for kw in self.KEYWORDS]
        # Dimensión ortogonal para consultas fuera de dominio (coseno 0 frente al corpus)
        out_of_domain_dim = 1.0 if sum(domain_vec) == 0.0 else 0.0
        vec = domain_vec + [out_of_domain_dim]
        norm = math.sqrt(sum(v * v for v in vec))
        return [v / norm for v in vec]

    def _create(self, *, model: str, input: str) -> Any:
        self.calls.append({"model": model, "input": input})
        return SimpleNamespace(data=[SimpleNamespace(embedding=self._vectorize(input))])


class _InMemoryQdrantStub:
    """Stub en memoria del SDK oficial de Qdrant (soporta cosine similarity exacta sin servidor)."""

    def __init__(self) -> None:
        self.collections: dict[str, dict[str, Any]] = {}

    def get_collections(self) -> Any:
        return SimpleNamespace(
            collections=[SimpleNamespace(name=name) for name in self.collections]
        )

    def delete_collection(self, *, collection_name: str) -> None:
        self.collections.pop(collection_name, None)

    def create_collection(self, *, collection_name: str, vectors_config: Any) -> None:
        self.collections[collection_name] = {"vectors_config": vectors_config, "points": {}}

    def upsert(self, *, collection_name: str, points: list[Any]) -> None:
        store = self.collections[collection_name]["points"]
        for pt in points:
            store[pt.id] = pt

    @staticmethod
    def _cosine(a: list[float], b: list[float]) -> float:
        dot = sum(x * y for x, y in zip(a, b))
        na = math.sqrt(sum(x * x for x in a))
        nb = math.sqrt(sum(y * y for y in b))
        return dot / (na * nb) if na and nb else 0.0

    def query_points(
        self,
        *,
        collection_name: str,
        query: list[float],
        limit: int = 5,
        with_payload: bool = True,
    ) -> Any:
        store = self.collections[collection_name]["points"]
        scored = []
        for pt in store.values():
            score = self._cosine(query, pt.vector)
            scored.append(
                SimpleNamespace(
                    id=pt.id,
                    score=score,
                    payload=pt.payload if with_payload else None,
                )
            )
        scored.sort(key=lambda item: item.score, reverse=True)
        return SimpleNamespace(points=scored[:limit])


class _FakeLLMClient:
    """Stub de chat completions para verificar que `query()` siempre pasa por generación LLM."""

    def __init__(self, reply_text: str) -> None:
        self.reply_text = reply_text
        self.calls: list[dict[str, Any]] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, *, model: str, messages: list[dict[str, str]], temperature: float = 0.1) -> Any:
        self.calls.append({"model": model, "messages": messages, "temperature": temperature})
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=self.reply_text))]
        )


def test_semantic_chunking_covers_all_four_documents_with_required_metadata() -> None:
    """Verifica >=3 chunks por documento, metadatos del BRIEFING e idempotencia de `setup()`."""
    chunks = load_and_chunk_knowledge_base(KNOWLEDGE_BASE_DIR)
    by_doc: dict[str, int] = {}
    for ch in chunks:
        by_doc[ch.source_document] = by_doc.get(ch.source_document, 0) + 1
        payload = ch.to_payload()
        assert payload["company"] == "trackflow"
        assert payload["language"] == "es"
        assert payload["source_document"] in {
            "sla-delivery",
            "returns-policy",
            "carrier-coverage",
            "storage-pricing",
        }
        assert payload["section"]
        assert payload["text"]

    assert set(by_doc.keys()) == {
        "sla-delivery",
        "returns-policy",
        "carrier-coverage",
        "storage-pricing",
    }
    assert all(count >= 3 for count in by_doc.values())

    # setup() debe ser idempotente al ejecutarse dos veces
    qdrant = _InMemoryQdrantStub()
    emb = _FakeEmbeddingClient()
    summary_1 = setup(qdrant_client=qdrant, embedding_client=emb)
    summary_2 = setup(qdrant_client=qdrant, embedding_client=emb)

    assert summary_1["collection_name"] == DEFAULT_COLLECTION_NAME == "trackflow_knowledge"
    assert summary_1["chunks_indexed"] == len(chunks)
    assert len(qdrant.collections["trackflow_knowledge"]["points"]) == len(chunks)
    assert summary_2["chunks_indexed"] == len(chunks)


def test_embed_rejects_same_model_as_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    """El modelo de embeddings debe ser estrictamente distinto al modelo de generación."""
    monkeypatch.setenv("EMBEDDING_MODEL", "gpt-4o-mini")
    monkeypatch.setenv("LLM_CHAT_MODEL", "gpt-4o-mini")
    with pytest.raises(ValueError, match="no puede coincidir"):
        embed("consulta de prueba", client=_FakeEmbeddingClient())


def test_retrieve_filters_below_min_score_and_can_return_fewer_than_k() -> None:
    """`retrieve()` excluye resultados < min_score y devuelve diccionarios planos (no objetos SDK)."""
    qdrant = _InMemoryQdrantStub()
    emb = _FakeEmbeddingClient()
    setup(qdrant_client=qdrant, embedding_client=emb)

    # Umbral estricto excluye fragmentos débiles -> devuelve menos de k=5
    filtered = retrieve(
        "¿TrackFlow garantiza el SLA durante Black Friday o alta demanda?",
        k=5,
        min_score=0.55,
        qdrant_client=qdrant,
        embedding_client=emb,
    )
    assert 1 <= len(filtered) < 5
    assert all(isinstance(item, dict) for item in filtered)
    assert all(item["score"] >= 0.55 for item in filtered)
    assert any(item["source_document"] == "sla-delivery" for item in filtered)

    # Pregunta fuera de dominio no supera el umbral mínimo -> lista vacía
    empty = retrieve(
        "¿Cuál es la receta de la paella valenciana?",
        k=5,
        min_score=0.50,
        qdrant_client=qdrant,
        embedding_client=emb,
    )
    assert empty == []


def test_query_returns_generated_answer_not_raw_chunks_and_handles_no_context() -> None:
    """`query()` invoca `retrieve()` + `generate_answer()` y nunca devuelve chunks crudos."""
    fake_context = [
        {
            "company": "trackflow",
            "source_document": "returns-policy",
            "section": "Ventana de devolución estándar",
            "language": "es",
            "chunk_index": 1,
            "text": "Ventana de devolución estándar: 30 días desde la entrega.",
            "score": 0.89,
        }
    ]
    fake_llm = _FakeLLMClient(
        "La ventana estándar de devolución en TrackFlow es de 30 días desde la entrega (Política de Devoluciones)."
    )

    with patch.object(rag_pipeline, "retrieve", return_value=fake_context) as mock_retrieve:
        answer = query("¿Cuál es la ventana de devolución estándar?", llm_client=fake_llm)

    mock_retrieve.assert_called_once()
    assert len(fake_llm.calls) == 1
    assert answer == (
        "La ventana estándar de devolución en TrackFlow es de 30 días desde la entrega (Política de Devoluciones)."
    )
    assert answer != fake_context[0]["text"]

    # Verificar que el prompt del sistema incluye la voz comercial y las 3 restricciones del BRIEFING
    system_prompt = fake_llm.calls[0]["messages"][0]["content"]
    assert "Miguel Torres" in system_prompt
    assert "Sofía Ramos" in system_prompt
    assert "alta demanda" in system_prompt

    # Si retrieve() no devuelve nada por encima del umbral -> respuesta honesta sin llamar al LLM
    unused_llm = _FakeLLMClient("NO DEBERIA LLAMARSE")
    with patch.object(rag_pipeline, "retrieve", return_value=[]):
        empty_answer = query("Pregunta completamente ajena a logística", llm_client=unused_llm)

    assert len(unused_llm.calls) == 0
    assert empty_answer == NO_CONTEXT_ANSWER


def test_post_knowledge_query_endpoint_returns_only_generated_answer() -> None:
    """`POST /knowledge/query` acepta {question}, llama a query() y solo retorna {answer}."""
    with patch(
        "services.knowledge.router.run_rag_query",
        return_value="SEUR ofrece la mejor cobertura en zonas rurales de Aragón.",
    ) as query_spy:
        status_code, body = _asgi_json(
            "POST",
            "/knowledge/query",
            json_body={"question": "¿Qué transportista cubre mejor Aragón rural?"},
        )

    assert status_code == 200
    assert body == {"answer": "SEUR ofrece la mejor cobertura en zonas rurales de Aragón."}
    assert set(body.keys()) == {"answer"}
    query_spy.assert_called_once_with("¿Qué transportista cubre mejor Aragón rural?")


def test_eval_queries_cover_all_docs_and_pass_recall_at_3() -> None:
    """Valida que data/eval/test-queries.json tiene >=8 preguntas y alcanza Recall@3 >= 80%."""
    queries_path = REPO_ROOT / "data" / "eval" / "test-queries.json"
    items = json.loads(queries_path.read_text(encoding="utf-8"))
    assert len(items) >= 8
    covered_docs = {item["expected_source_document"] for item in items}
    assert covered_docs == {
        "sla-delivery",
        "returns-policy",
        "carrier-coverage",
        "storage-pricing",
    }
    assert any("black friday" in item["question"].lower() for item in items)

    qdrant = _InMemoryQdrantStub()
    emb = _FakeEmbeddingClient()
    setup(qdrant_client=qdrant, embedding_client=emb)
    eval_result = evaluate_recall_at_k(
        queries_path=queries_path,
        k=3,
        min_score=0.20,
        qdrant_client=qdrant,
        embedding_client=emb,
    )
    assert eval_result["recall_at_k"] >= 0.80, f"Recall@3 insuficiente: {eval_result}"
