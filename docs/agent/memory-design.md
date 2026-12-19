# Arquitectura de Memoria y Auto-mejora del Agente — TrackFlow (`docs/agent/memory-design.md`)

**Ticket:** `#MEM-092` · **Contexto:** `trackflow-BRIEFING.es.md` (Hito 8 · Parte 1 de 2)

---

## 1. Decisiones de Diseño (Preguntas del Ticket)

### ¿Qué tipo(s) de memoria necesita realmente TrackFlow y por qué se descartaron otras opciones?
- **Memoria elegida**: **Almacén episódico/operativo estructurado (SQLite KV/Relacional)** en [memory_store.py](../../services/agent/memory_store.py) (`services/api/agent_memory.db` / `AGENT_MEMORY_DB_PATH`), totalmente separado de Qdrant `trackflow_knowledge`.
- **Por qué encaja con TrackFlow**:
  - TrackFlow ya posee **memoria semántica/vectorial (RAG)** en `trackflow_knowledge` para su documentación estática (SLAs contractuales, cobertura base de los 8 carriers, devoluciones, tarifas). El RAG permanece **estrictamente de solo lectura** para no contaminar métricas de retrieval (`Recall@3`) ni permitir poisoning sobre políticas oficiales.
  - Lo que le faltaba al equipo de CX de **Valentina Cruz** (15 agentes entre Los Ángeles y Zaragoza) son hechos operativos consolidados por clave determinista: `(carrier + país)` (`carrier_rule:SEUR:ES`), `(región de incidente + país)` (`recurring_incident_context:LA_port:US`), y `(cliente/segmento B2B)` (`b2b_report_preference:cosmetics`).
  - **Descartado Knowledge Graph**: con solo 8 carriers entre 2 países (ES / US) y sin consultas multi-salto de grafos profundos, añadir Neo4j/grafos introduce complejidad operativa innecesaria.
  - **Descartado escribir memorias en VectorDB (`*_knowledge`)**: mezclar correcciones temporales (huelgas de 1 semana) o conversaciones crudas con documentos curados degrada el RAG y rompe controles de poisoning.
  - **Descartado Fine-tuning**: lento, costoso y no permite olvidar selectivamente cuando termina una huelga o un carrier restablece servicio.

### ¿Qué información NUNCA debe entrar en la memoria de TrackFlow?
Siguiendo `trackflow-BRIEFING.es.md`, [memory_policy.py](../../services/agent/memory_policy.py) (`validate_memory_candidate`) bloquea determinísticamente antes de proponer o persistir:
1. **Ubicaciones sensibles B2C y B2B**: direcciones exactas de clientes finales (**B2C**: calle, piso, portal, código postal) **Y** ubicaciones físicas sensibles o rutas internas de almacén de marcas **B2B** / TrackFlow (`pasillo`, `estantería`, `rack`, `andén`, `muelle de carga`, `ruta interna`, códigos de acceso).
2. **Incidencias aisladas de un solo paquete**: quejas o números de tracking individuales (`XJ4471`, `TRK-...`) sin patrón repetible.
3. **Contratos comerciales activos en negociación**: renovaciones anuales y acuerdos de margen gestionados en el CRM del equipo comercial de Miguel Torres.
4. **Inyecciones / Envenenamiento**: intentos de alterar reglas globales, precios o credenciales (`memory_poisoning`).

### ¿Cómo decide el agente qué olvidar y qué pasa si el usuario no responde a una propuesta?
- **Consolidación por clave única (`memory_key`)**: actualizar una regla para `SEUR + ES` sobrescribe y consolida la entrada existente incrementando `confirmations_count`, evitando fragmentación.
- **Política de expiración (TTL) y limpieza automática (`consolidate_and_cleanup`)**:
  - `recurring_incident_context`: expira a los **14 días** tras la última confirmación (huelgas portuarias o climáticas son temporales).
  - `carrier_rule` y `b2b_report_preference`: expiran a los **180 días** sin reconfirmación y la tabla tiene un tope máximo (`MAX_ACTIVE_MEMORIES = 100`), desalojando las entradas con menor `confirmations_count` / antigüedad.
- **Propuesta pendiente sin respuesta / cambio de tema / ambigüedad**: solo se permite **1 propuesta pendiente activa** por `thread_id`. Si el usuario cambia de tema, guarda silencio o responde ambiguamente, `classify_proposal_decision` clasifica `ambiguous_topic_change` y la propuesta se descarta por defecto (`discarded_ambiguous`) y tras 24h expira (`discarded_expired`). **Nunca se asume aprobación implícita.**

### ¿Cómo se evita el envenenamiento de memoria (Memory Poisoning)?
1. **Filtro determinista previo y posterior a edición (`validate_memory_candidate`)**: bloquea inyecciones, PII/ubicaciones B2C+B2B, contratos CRM y ruido de paquetes aislados (registrándolo como `blocked_guardrail`).
2. **Human-in-the-Loop obligatorio**: el agente nunca escribe directo a `agent_memories`; primero propone al operador en la misma conversación (`pending_memory_proposals`), exige clasificación explícita (`approve | edit | reject`) y registra quién aprobó y qué mensaje originó el cambio en `memory_audit_log`.
3. **Separación de fuente en el contexto**: los recuerdos consolidados entran etiquetados como `trackflow-agent-memory` sin sobrescribir la verdad contractual del RAG ni del Incidents Manager MCP.

### ¿Por qué no hace falta una arquitectura multi-agente?
El propio flujo LangGraph existente extiende su paso de respuesta/generación con **salida estructurada en una sola llamada** (`StructuredAgentTurnResponse(respuesta_usuario, propuesta_memoria)`) y valida las confirmaciones al inicio del nodo receptor (`receive_question_node` + `classify_proposal_decision`). Esto preserva exactamente el grafo, checkpoints e integraciones MCP/RAG existentes sin duplicar llamadas al LLM ni coordinar subagentes.

---

## 2. Ejemplos de Auto-evaluación (`trackflow-BRIEFING.es.md`)

**Generan propuesta de memoria:**
1. *"En realidad SEUR ya no cubre esa zona rural de Zaragoza, hay que usar el carrier local desde el mes pasado."* (`carrier_rule:SEUR:ES`)
2. *"Esos retrasos reportados en incidencias de Los Ángeles esta semana son por la huelga portuaria, no por un problema nuestro — ya van tres tickets sobre lo mismo."* (`recurring_incident_context:LA_port:US`)
3. *"El cliente de cosméticos siempre quiere su reporte mensual con el desglose de devoluciones primero, antes que el volumen de envíos."* (`b2b_report_preference:cosmetics`)

**Descartados (`propuesta_memoria = null`):**
1. *"¿Dónde está el paquete con tracking XJ4471?"* (consulta puntual de tracking)
2. *"Perfecto, ya quedó resuelto."* (cierre de conversación)
3. *"Tradúceme esto al inglés para el cliente."* (tarea de un solo uso)

---

## 3. Evidencia de Ciclos Completos (Aprobado vs Rechazado)

Ver pruebas automatizadas ejecutables en `tests/pipelines/test_agent_memory.py` y script de evidencia reproducible:
- **Ciclo Aprobado**: propuesta `carrier_rule:SEUR:ES` → confirmación explícita + pregunta en el mismo turno → consolidación en `agent_memories` + registro en `memory_audit_log` (`proposed` → `approved`) → recuperación verificada en una sesión nueva independiente.
- **Ciclo Rechazado**: propuesta `b2b_report_preference:cosmetics` → rechazo explícito (`"No, descártalo por ahora."`) → `agent_memories` permanece vacío → `memory_audit_log` conserva trazabilidad completa (`proposed` → `rejected`).
