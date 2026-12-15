"""Script de evaluación de recuperación (Recall@3) contra `data/eval/test-queries.json`."""

from __future__ import annotations

import json
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from data.pipelines.rag import DEFAULT_MIN_SCORE, retrieve  # noqa: E402
from data.process.rag import setup  # noqa: E402

TEST_QUERIES_PATH = REPO_ROOT / "data" / "eval" / "test-queries.json"


def evaluate_recall_at_k(
    *,
    queries_path: Path = TEST_QUERIES_PATH,
    k: int = 3,
    min_score: float = DEFAULT_MIN_SCORE,
    qdrant_client: Any | None = None,
    embedding_client: Any | None = None,
) -> dict[str, Any]:
    """Evalúa Recall@k verificando que el documento/keywords esperados aparezcan en el top-k."""
    items = json.loads(queries_path.read_text(encoding="utf-8"))
    hits = 0
    details: list[dict[str, Any]] = []

    for item in items:
        results = retrieve(
            item["question"],
            k=k,
            min_score=min_score,
            qdrant_client=qdrant_client,
            embedding_client=embedding_client,
        )
        expected_doc = item["expected_source_document"]
        keywords = [kw.lower() for kw in item.get("expected_section_keywords", [])]

        matched = any(
            r["source_document"] == expected_doc
            and (not keywords or any(kw in r["text"].lower() for kw in keywords))
            for r in results[:k]
        )
        if matched:
            hits += 1

        details.append(
            {
                "id": item["id"],
                "hit": matched,
                "expected_source_document": expected_doc,
                "retrieved_docs": [
                    {"source_document": r["source_document"], "section": r["section"], "score": r["score"]}
                    for r in results
                ],
            }
        )

    recall = hits / len(items) if items else 0.0
    return {
        "k": k,
        "min_score": min_score,
        "total_queries": len(items),
        "hits": hits,
        "recall_at_k": round(recall, 4),
        "details": details,
    }


def main() -> int:
    setup_summary = setup()
    print("Qdrant setup:", json.dumps(setup_summary, ensure_ascii=False))
    eval_res = evaluate_recall_at_k(k=3)
    print(
        f"Recall@3: {eval_res['hits']}/{eval_res['total_queries']} "
        f"({eval_res['recall_at_k'] * 100:.1f}%)"
    )
    return 0 if eval_res["recall_at_k"] >= 0.80 else 1


if __name__ == "__main__":
    raise SystemExit(main())
