# Diseño del Sistema RAG y Base de Conocimiento — TrackFlow (`docs/rag/rag-design.md`)

**Audiencia y tono objetivo:** Account Managers y equipo de Desarrollo de Negocio liderado por Miguel Torres, en llamadas con marcas cliente y prospectos. El asistente responde como un vendedor experto de TrackFlow, fundamentado exclusivamente en las políticas vigentes y sin prometer condiciones fuera de contrato.

---

## 1. Proceso RAG de extremo a extremo

El sistema está desacoplado en cuatro funciones puras y una capa de servicio HTTP, **sin frameworks de orquestación**:

```mermaid
flowchart LR
    Docs["docs/company-knowledge-base/*.es.md"] --> Setup["setup() — data/process/rag.py"]
    Setup --> EmbedIndex["embed() — Modelo dedicado de embeddings"]
    EmbedIndex --> Qdrant[("Qdrant: trackflow_knowledge (COSINE)")]

    User["UI / Account Manager"] --> Api["POST /knowledge/query (services/knowledge/router.py)"]
    Api --> Query["query() — data/pipelines/rag.py"]
    Query --> Retrieve["retrieve(query, k=5, min_score=0.35)"]
    Retrieve --> EmbedQuery["embed(query)"]
    EmbedQuery --> Qdrant
    Qdrant --> Filter{"score >= min_score?"}
    Filter -- "Sí (1..k payloads)" --> Gen["generate_answer(question, context) — LLM Chat"]
    Filter -- "No (0 chunks)" --> Honest["Respuesta honesta sin inventar datos"]
    Gen --> Final["{'answer': '...'}"]
    Honest --> Final
```

1. **Preparación e indexación (`setup()`, [`data/process/rag.py`](../../data/process/rag.py)):** Lee los cuatro documentos fuente en `docs/company-knowledge-base/`, los divide en chunks semánticos autocontenidos, genera los vectores con `embed()` y hace `upsert` idempotente en la colección `trackflow_knowledge` de Qdrant mediante UUIDv5 deterministas (`uuid5(NAMESPACE_URL, f"trackflow:{source_document}:{chunk_index}")`).
2. **Recuperación (`retrieve()`, [`data/pipelines/rag.py`](../../data/pipelines/rag.py)):** Embebe la consulta usando exactamente la misma función `embed()`, solicita los `k=5` vecinos más cercanos en Qdrant (`query_points`) y filtra todo punto con similitud coseno `< min_score` (`0.35`). Devuelve diccionarios planos con metadatos (`company`, `source_document`, `section`, `language`, `chunk_index`, `text`, `score`), nunca objetos crudos del SDK.
3. **Generación separada (`generate_answer()`, [`data/pipelines/rag.py`](../../data/pipelines/rag.py)):** Recibe `(question, context)` como paso independiente para poder reutilizarse en nodos posteriores de un agente LangGraph sin re-ejecutar Qdrant. Si `context` está vacío, responde con honestidad que no hay información suficiente; en caso contrario arma el prompt comercial de TrackFlow aplicando las restricciones de negocio y llama al LLM de generación.
4. **Orquestación (`query()`), API (`POST /knowledge/query`) y UI ([`/knowledge`](../../uis/backoffice/app/knowledge/page.tsx)):** `query()` compone `retrieve() + generate_answer()`; el endpoint FastAPI solo delega a `query()` y devuelve `{"answer": "..."}` sin exponer chunks crudos ni scores al cliente.

---

## 2. Estrategia de Chunking Semántico

Los documentos oficiales de TrackFlow contienen reglas contractuales con condiciones ligadas entre párrafos y listas (ej. excepciones aduaneras, recargos de día 181, advertencia de Black Friday). Cortar por un número fijo de caracteres partiría condiciones por la mitad y induciría alucinaciones.

Por ello implementamos **chunking semántico por sección y bloque lógico**:
- Se preserva el título del documento (`# Título`) como contexto superior y se deriva un encabezado semántico `section`.
- Cualquier párrafo introductorio terminado en `:` se **fusiona obligatoriamente** con la lista (`- ` o `1. `) inmediatamente posterior, garantizando que nunca se separe una regla general de sus tarifas o excepciones.
- Todos los chunks conservan el esquema oficial del BRIEFING (`company`, `source_document`, `section`, `language`, `chunk_index`, `text`).

| Documento fuente (`docs/company-knowledge-base/`) | `source_document` | Chunks generados | Unidades semánticas preservadas |
|---|---|---:|---|
| `trackflow-sla-delivery.es.md` | `sla-delivery` | **3** | Plazos de servicio (estándar/express/internacional), SLA contractual (90% / 5%), exclusión en alta demanda (+40%) |
| `trackflow-returns-policy.es.md` | `returns-policy` | **5** | Flujo en 3 pasos, ventana de 30 días, costos cliente vs TrackFlow, devoluciones internacionales manuales (Sofía Ramos), alcance operativo |
| `trackflow-carrier-coverage.es.md` | `carrier-coverage` | **3** | Cobertura EE. UU./LA (UPS, FedEx, DHL), cobertura España/Zaragoza (SEUR, MRW, DHL, locales), regla de selección y excepción (Carlos Vega) |
| `trackflow-storage-pricing.es.md` | `storage-pricing` | **3** | Tarifas 18 USD / 16 EUR + gracia 30 días + 150% día 181, reporte de antigüedad, descuentos >50 m³ (Miguel Torres) |
| **Total** | — | **14** | ≥ 3 chunks por documento cumplidos (`100.0% Recall@3` en `data/eval/test-queries.json`) |

---

## 3. Prácticas de Embeddings, Umbral y Separación de Modelos

- **Separación estricta de modelos (gateway 4Geeks `https://llm.4geeks.ai/v1`):**
  - `embed()` usa exclusivamente el modelo dedicado de embeddings (`EMBEDDING_MODEL = "online/openrouter/perplexity/pplx-embed-v1-0.6b"`).
  - `generate_answer()` usa exclusivamente el modelo de chat (`LLM_CHAT_MODEL = "online/openrouter/openai/gpt-6-luna"`).
  - El código valida explícitamente que `EMBEDDING_MODEL != LLM_CHAT_MODEL` para impedir reutilizar el LLM de chat en embeddings.
- **Consistencia indexación vs consulta:** Tanto `setup()` (al indexar chunks) como `retrieve()` (al consultar) pasan por la misma función `embed()`, garantizando idéntica normalización y espacio vectorial.
- **Dimensión vectorial y métrica de distancia:** La colección `trackflow_knowledge` se crea detectando automáticamente la dimensión exacta devuelta por `embed()` (**`1024`** con `pplx-embed-v1-0.6b`) y usando **`Distance.COSINE`** en Qdrant (invariante a la magnitud de los vectores y óptima para texto multilingüe/español).
- **Normalización del texto antes de embeber:** `normalize_text_for_embedding()` colapsa espacios/tabulaciones redundantes y saltos múltiples manteniendo intactos acentos, signos de porcentaje (`90%`, `150%`, `40%`), cifras y monedas (`USD`, `EUR`), ya que los account managers consultan importes exactos.
- **Umbral de similitud (`min_score = 0.35`):** Calibrado empíricamente sobre `pplx-embed-v1-0.6b`: las consultas comerciales válidas obtienen similitud coseno **`0.60–0.67`** en el top-1, mientras que consultas fuera de dominio alcanzan **`0.135`** (`< 0.35`). Fijar `RAG_MIN_SCORE=0.35` permite devolver menos de `k=5` resultados cuando solo 1–2 chunks aplican y devolver `[]` cuando no existe contexto válido, activando la respuesta honesta sin inventar políticas.
