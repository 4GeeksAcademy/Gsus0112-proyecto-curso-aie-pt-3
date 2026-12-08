# Diseño del Pipeline de Desempeño de Negocio — TrackFlow (`data/pipelines/PIPELINE_DESIGN.md`)

**Compañía:** TrackFlow (Almacenes y Logística B2B en Los Ángeles, EE. UU. y Zaragoza, España)  
**Entregable de Negocio:** Reporte Semanal de Desempeño por Almacén y Cliente (*Weekly Warehouse & Client Performance Report*)  
**Audiencia Objetivo:** Thomas (CEO) y Ana (Head of Warehouse Operations), con visibilidad preventiva de alertas para Miguel ( Comercial / Account Management)  
**Cadencia Operativa:** Semanal (ejecución automática cada lunes a las `06:00 UTC` sobre la semana ISO cerrada, más disparos manuales bajo demanda)  
**Orquestación:** Prefect (`data/pipelines/`) + transformaciones puras en Pandas (`data/process/`)  
**Almacenamiento de Destino:** Esquema dedicado `reporting` en Supabase PostgreSQL (`reporting.weekly_warehouse_client_performance` y `reporting.pipeline_runs`)  
**Exposición API:** Módulo dedicado `services/reporting/` (completamente separado de `services/telemetry/` y de `GET /telemetry/report`)

---

## 1. Fase 1 — Análisis del Estado Actual (`Current State`) y Brecha de Negocio

### 1.1. Estado Actual (`Current State`)

A lo largo de los hitos previos de telemetría, TrackFlow consolidó una arquitectura de captura, almacenamiento inmutable y observabilidad técnica compuesta por tres capas en producción:

1. **Captura en Cliente (`uis/backoffice/src/services/telemetry.ts`):**
   - El backoffice instrumenta **19 tipos de eventos** del catálogo aprobado en `docs/telemetry/telemetry-plan.md` y `docs/telemetry/event-schemas.json` a través de una única puerta pública `track(eventType, properties)`.
   - Incluye las **5 métricas obligatorias de dominio** de `trackflow-BRIEFING.md` (`inbound_order_created`, `outbound_order_created`, `stock_threshold_triggered`, `direct_stock_edit_rejected`, `inventory_discrepancy_detected`), además de eventos de negocio complementarios (`product_created`, `inventory_order_validation_failed`, `outbound_stock_insufficient_rejected`, `inventory_order_form_abandoned`, `incident_created`, `incident_status_transitioned`, `supplier_rate_updated`) y el piso técnico transversal (`frontend_error_uncaught`, `page_load_measured`, `api_latency_recorded`, `backoffice_section_viewed`, `auth_login_succeeded`, `auth_login_failed`, `session_expired`).
   - Los eventos se acumulan en memoria y se transmiten en lotes a `POST /telemetry/events` cada **10 segundos**, al alcanzar **20 eventos** o mediante `navigator.sendBeacon` en `visibilitychange` (`hidden`), con hasta **3 reintentos con espera exponencial** (`1s`, `2s`, `4s`).

2. **Almacenamiento Inmutable (`public.telemetry_events` en Supabase PostgreSQL):**
   - `POST /telemetry/events` (`services/api/routers/telemetry.py`) valida individualmente cada elemento del lote con `TelemetryEvent.model_validate(...)`, aplica los *allowlists* anti-PII y ejecuta un único *bulk insert* sobre `public.telemetry_events` (tabla *append-only* de **8 columnas**: `id`, `timestamp`, `service`, `event_type`, `level`, `value`, `message`, `tags`, respaldada por **3 índices**: B-Tree en `timestamp`, B-Tree en `event_type` e índice `GIN` sobre `tags` JSONB).
   - Dentro de `tags` (`jsonb`) ya se preservan normalizadas las dimensiones clave de TrackFlow: `warehouse` (`"los_angeles"` o `"zaragoza"`), `country` (`"US"` o `"ES"`), `client_id` (ej. `"boreal_athletics"`, `"kova_electronics"`, `"lumiere_beauty"`), `product_id` (código SKU), `product_category` (`"fashion"`, `"electronics"`, `"cosmetics"`), `quantity`, y los metadatos de correlación del sobre (`eventId`, `sessionId`, `userId` pseudonimizado, `schemaVersion` y `requestId`).

3. **Reporte Técnico Existente para Ingeniería (`services/telemetry/analysis.py` y `GET /telemetry/report`):**
   - El pipeline técnico actual responde exclusivamente preguntas de **salud operacional del software** para el equipo de ingeniería (con caché en memoria de 60 s de TTL y ventana móvil por defecto de 7 días):
     - `events_per_day`: caudal diario de telemetría por `event_type`.
     - `error_rate_by_type`: proporción de errores técnicos (`level='error'` y fallos de sesión/red) por tipo de evento.
     - `api_latency_by_day`: tiempos medios y máximos de respuesta HTTP (`avg_duration_ms`, `max_duration_ms`) por ruta.
     - `auth_failure_rate`: tasa diaria de intentos fallidos de login.
     - `cache_efficiency_by_route`: porcentaje diario de aciertos (`hit_rate`) de `TTLCache` por ruta.
   - **Restricción arquitectónica estricta:** `services/telemetry/analysis.py`, `GET /telemetry/report` y la tabla `public.telemetry_events` permanecen **intactos** y fuera de modificación; `public.telemetry_events` actúa únicamente como fuente en **modo solo lectura**.

### 1.2. Brecha de Negocio (`Business Gap`)

Aunque los eventos crudos de almacén ya viven en `public.telemetry_events`, **ni el CEO (Thomas) ni la Directora de Operaciones de Almacén (Ana) pueden responder hoy de forma automática cómo rinde cada almacén para cada marca cliente semana a semana**:

- `GET /telemetry/report` agrega eventos por `event_type` y por ruta HTTP diaria, pero **no cruza ni consolida el grano `warehouse × client_id × week_start` (semana ISO)**.
- Hoy los directores invierten horas cada domingo por la noche armando manualmente hojas de cálculo y PDFs para responder cuatro preguntas críticas de negocio que el reporte técnico no resuelve:
  1. **Capacidad de recepción por marca y sede:** ¿Cuántas unidades físicas de mercancía de cada cliente (`client_id`) entraron realmente en `los_angeles` frente a `zaragoza` durante la semana?
  2. **Throughput real de preparación y despacho:** ¿Cuántos pedidos de salida logró procesar y despachar cada almacén por cliente durante la semana?
  3. **Riesgo comercial de rotura de inventario:** ¿Cuántas veces en la semana los SKUs de un cliente cayeron por debajo del umbral mínimo configurado en un almacén (señal temprana para que Miguel gestione reposiciones antes de un quiebre total)?
  4. **Precisión física del inventario por cuenta:** ¿Qué proporción de los pedidos despachados en la semana estuvo acompañada de discrepancias físicas de conteo (`discrepancy_rate`), revelando qué binomios `warehouse + client_id` requieren auditoría inmediata de estantería?
- Además, un reporte ejecutivo semanal exige garantías que una consulta al vuelo con TTL de 60 s no ofrece: **persistencia histórica inmutable por semana ISO en tablas propias (`reporting.*`)**, **deduplicación estricta por `eventId`**, **recálculo determinista ante eventos tardíos** y **trazabilidad auditable de cada corrida (`reporting.pipeline_runs`)**.

---

## 2. Fase 2 — Diseño del Pipeline

### 2.1. Propósito del Pipeline (Definición en Una Sola Frase)

> Producir automáticamente cada lunes el consolidado que alimenta el **Reporte Semanal de Desempeño por Almacén y Cliente** para Thomas (CEO) y Ana (Head of Warehouse Operations), calculando por cada `warehouse` y `client_id` los cuatro KPIs oficiales del negocio — **Volumen de entrada** (`inbound_units_count`), **Throughput de salida** (`outbound_orders_count`), **Frecuencia de quiebre de stock** (`stockout_events_count`) y **Tasa de discrepancia** (`discrepancy_rate`) — a partir de las métricas obligatorias de telemetría `inbound_order_created`, `outbound_order_created`, `stock_threshold_triggered` e `inventory_discrepancy_detected`.

*(Nota sobre alcance del esquema de captura: dado que el entregable de TrackFlow mide volumen físico y precisión operativa sin dimensión monetaria ni de coste, las 4 métricas obligatorias ya contienen en `tags` todas las propiedades requeridas — `warehouse`, `client_id`, `product_id`, `quantity` y `eventId` — sin requerir campos aditivos nuevos en el esquema de captura para la v1).*

### 2.2. Formato y Fuentes de Extracción

El pipeline opera en **modo estrictamente solo lectura** sobre las tablas origen en Supabase PostgreSQL:

| Fuente | Rol en el Pipeline | Formato de los Datos Extraídos | Cadencia de Actualización en Origen | Filtro SQL de Extracción |
|---|---|---|---|---|
| `public.telemetry_events` *(Fuente primaria)* | Hechos inmutables de operaciones de almacén | Filas relacionales con `id` (`uuid`), `timestamp` (`timestamptz` UTC), `event_type` (`text`), `value` (`numeric`) y `tags` (`jsonb` con `warehouse`, `client_id`, `product_id`, `product_category`, `quantity`, `eventId`, `sessionId`, `requestId`) | Continua / cuasi-tiempo real (lotes del backoffice cada `10 s` o `20` eventos, más `sendBeacon` al cerrar pestaña) | `WHERE event_type IN ('inbound_order_created', 'outbound_order_created', 'stock_threshold_triggered', 'inventory_discrepancy_detected') AND timestamp >= :window_start_utc AND timestamp < :window_end_utc` |
| `public.sku` *(Fuente dimensional complementaria de catálogo, opcional para validación)* | Catálogo maestro de SKUs por marca cliente y almacén (`id`, `sku`, `client_name`, `category`, `warehouse`) | Tabla relacional SQLModel en Supabase | Bajo demanda al dar de alta nuevas referencias (`POST /inventory/products`) | `SELECT DISTINCT warehouse, client_name FROM public.sku` para normalización canónica y validación de clientes activos |

**Forma exacta del payload extraído desde `public.telemetry_events`:**
```json
{
  "id": "3691658b-a57d-4eb2-9583-daa3e757a102",
  "timestamp": "2026-11-30T23:15:00+00:00",
  "event_type": "inbound_order_created",
  "value": 80,
  "tags": {
    "warehouse": "zaragoza",
    "country": "ES",
    "client_id": "lumiere_beauty",
    "product_id": "TF-CSM-099",
    "product_category": "cosmetics",
    "quantity": 80,
    "order_id": "INB-102",
    "reference": "PO-2026-0419",
    "resulting_stock": 120,
    "eventId": "9b1deb4d-3b7d-4bad-9bdd-2b0d7b3dcb6d",
    "sessionId": "8f14e45f-ceea-467a-a8f7-123456789abc",
    "userId": "usr_coord_ana_01",
    "schemaVersion": "1.0.0",
    "requestId": "c30f92a1-61b2-44ef-90a2-001122334455"
  }
}
```

### 2.3. Diagrama de Flujo de Datos (Extracción → Transformación → Carga → Exposición)

```mermaid
flowchart TD
    subgraph Sources["1. Fuentes en Supabase (Solo Lectura)"]
        TE[("public.telemetry_events\n(inbound_order_created,\noutbound_order_created,\nstock_threshold_triggered,\ninventory_discrepancy_detected)")]
        SKU[("public.sku\n(Catálogo B2B de SKUs\ny marcas cliente)")]
    end

    subgraph Orchestration["2. Pipeline Prefect (data/pipelines/business_performance.py)"]
        LOCK["Task 1: acquire_run_lock_and_init_audit_task\nBloqueo por ventana + INSERT RUNNING en reporting.pipeline_runs"]
        EXT["Task 2: extract_mandatory_telemetry_events_task\nExtracción SQL acotada [week_start, week_end) UTC"]
        TRN["Task 3: transform_weekly_warehouse_client_kpis_task\n(data/process/warehouse_client_kpis.py)\n1. Deduplicar por tags->>'eventId'\n2. Validar warehouse (los_angeles/zaragoza) y client_id\n3. Truncar timestamp a lunes ISO (week_start UTC)\n4. Agregar los 4 KPIs por warehouse × client_id × week_start"]
        STG[("Artefacto intermedio determinista\ndata/process/staging/weekly_kpis_<week_start>.parquet")]
        LOAD["Task 4: upsert_weekly_performance_and_finalize_run_task\nBulk UPSERT ON CONFLICT (warehouse, client_id, week_start)\n+ Cierre COMPLETED/FAILED en reporting.pipeline_runs"]
    end

    subgraph ReportingSchema["3. Destino Analítico (Esquema reporting en Supabase)"]
        DEST[("reporting.weekly_warehouse_client_performance\nUNIQUE (warehouse, client_id, week_start)")]
        RUNS[("reporting.pipeline_runs\nLog de auditoría, checkpoints y watermarks")]
    end

    subgraph APILayer["4. Capa de Servicio HTTP (services/reporting/)"]
        EP_GET["GET /reporting/weekly-warehouse-client-performance"]
        EP_STATUS["GET /reporting/pipeline-runs/latest"]
        EP_POST["POST /reporting/pipeline-runs"]
    end

    LOCK --> RUNS
    LOCK --> EXT
    TE -->|"SELECT solo lectura"| EXT
    SKU -.->|"Validación dimensional opcional"| EXT
    EXT --> TRN
    TRN --> STG
    STG --> LOAD
    LOAD -->|"INSERT ... ON CONFLICT DO UPDATE"| DEST
    LOAD -->|"UPDATE estado final y métricas"| RUNS
    DEST --> EP_GET
    RUNS --> EP_STATUS
    EP_POST -->|"Dispara @flow asíncrono"| LOCK
```

### 2.4. Reglas Exactas de Transformación y Cálculo de KPIs (`data/process/warehouse_client_kpis.py`)

Para cada fila válida extraída de `public.telemetry_events`:
1. **Deduplicación de eventos:** Se extrae `event_id = tags->>'eventId'` (con *fallback* a `id::text` solo en registros legados sin `eventId`) y se ejecuta `df.sort_values("timestamp").drop_duplicates(subset=["event_id"], keep="first")`.
2. **Normalización dimensional estricta:**
   - `warehouse`: extraído de `tags->>'warehouse'`, aceptando únicamente `"los_angeles"` o `"zaragoza"` (cualquier evento corrupto sin almacén válido se descarta y contabiliza en `records_rejected_quality`).
   - `client_id`: extraído de `tags->>'client_id'` en formato *slug* canónico no vacío; **jamás se agregan dos clientes distintos en la misma fila**.
   - `week_start`: lunes ISO en UTC calculado vectorialmente tras `pd.to_datetime(df["timestamp"], utc=True)` como `(ts.dt.floor("D") - pd.to_timedelta(ts.dt.weekday, unit="D")).dt.date`.
3. **Fórmulas vectorizadas por grano `(warehouse, client_id, week_start)`:**
   - `inbound_units_count` (**Volumen de entrada**): `SUM(quantity)` de los eventos `inbound_order_created` (entero `>= 0`, `0` si no hubo entradas).
   - `outbound_orders_count` (**Throughput de salida**): `COUNT(event_id)` de los eventos `outbound_order_created` (entero `>= 0`).
   - `stockout_events_count` (**Frecuencia de quiebre de stock**): `COUNT(event_id)` de los eventos `stock_threshold_triggered` (entero `>= 0`).
   - `discrepancy_events_count` (*Conteo de apoyo*): `COUNT(event_id)` de los eventos `inventory_discrepancy_detected` (entero `>= 0`).
   - `discrepancy_rate` (**Tasa de discrepancia**):
     $$\text{discrepancy\_rate} = \begin{cases} \text{round}\left(\dfrac{\text{discrepancy\_events\_count}}{\text{outbound\_orders\_count}}, 6\right) & \text{si } \text{outbound\_orders\_count} > 0 \\ 0 & \text{si } \text{outbound\_orders\_count} = 0 \end{cases}$$

### 2.5. Estrategia ante Fuentes que Actualizan Registros Existentes (Mutable Sources / CDC)

Aunque `public.telemetry_events` es estrictamente *append-only*, en TrackFlow conviven tablas operacionales mutables que actualizan filas in-situ (por ejemplo, `public.sku` si se corrige el `client_name` de un SKU, `incidents` cuando cambia `status` y `updated_at`, o `suppliers` al actualizar `rate_per_shipment` y `updated_at`). Si el pipeline incorpora o cruza dimensiones desde una fuente que **actualiza registros existentes en lugar de insertar siempre filas nuevas**, aplicamos un mecanismo concreto de **tres capas** para evitar duplicados y reflejar siempre la última verdad:

1. **Extracción incremental por marca de agua (`updated_at > last_watermark_utc`):**
   - La tabla de control `reporting.pipeline_runs` almacena `high_watermark_ts` (`TIMESTAMPTZ`). En lugar de asumir que solo existen `INSERT` nuevos por `created_at`, la consulta filtra `WHERE updated_at >= :last_successful_watermark_ts - INTERVAL '15 minutes'` (con solapamiento de seguridad de 15 minutos frente a *clock skew* transaccional).
2. **Compactación *Latest-State-Wins* en Pandas antes de cruzar:**
   - Si una misma entidad cambió varias veces dentro de la ventana extraída, la capa de transformación ordena por marca de modificación y retiene únicamente la versión más reciente por clave primaria natural:
     `dim_df = dim_df.sort_values("updated_at", ascending=True).drop_duplicates(subset=["sku"], keep="last")`.
3. **Carga idempotente por `UPSERT` sobre clave natural compuesta:**
   - En el destino `reporting.weekly_warehouse_client_performance`, si una corrección dimensional o recálculo de ventana modifica el resultado de un `(warehouse, client_id, week_start)` ya existente, `INSERT ... ON CONFLICT (warehouse, client_id, week_start) DO UPDATE SET ...` **sobrescribe los valores calculados completos** (nunca suma incrementalmente sobre el valor previo), evitando duplicar filas o inflar acumulados.

### 2.6. Esquema `reporting`, Tablas de Destino y Endpoints Separados

Todo resultado del pipeline reside bajo el esquema dedicado `reporting` en Supabase PostgreSQL (jamás en `public.telemetry_events`):

```sql
CREATE SCHEMA IF NOT EXISTS reporting;

-- Tabla oficial de destino exigida en trackflow-pipeline-BRIEFING.md (Sección 5)
CREATE TABLE IF NOT EXISTS reporting.weekly_warehouse_client_performance (
    id                       UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    warehouse                TEXT        NOT NULL CHECK (warehouse IN ('los_angeles', 'zaragoza')),
    client_id                TEXT        NOT NULL,
    week_start               DATE        NOT NULL,
    inbound_units_count      INTEGER     NOT NULL DEFAULT 0,
    outbound_orders_count    INTEGER     NOT NULL DEFAULT 0,
    stockout_events_count    INTEGER     NOT NULL DEFAULT 0,
    discrepancy_events_count INTEGER     NOT NULL DEFAULT 0,
    discrepancy_rate         NUMERIC     NOT NULL DEFAULT 0,
    computed_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (warehouse, client_id, week_start)
);

CREATE INDEX IF NOT EXISTS idx_weekly_wh_client_perf_week
    ON reporting.weekly_warehouse_client_performance (week_start DESC, warehouse);
```

Los datos se exponen exclusivamente a través del nuevo módulo **`services/reporting/`** (`GET /reporting/weekly-warehouse-client-performance`, `GET /reporting/pipeline-runs/latest`, `POST /reporting/pipeline-runs`), completamente aislado de `services/telemetry/` y de `GET /telemetry/report`.

---

## 3. Fase 3 — Resiliencia, Idempotencia, Observabilidad y Recuperabilidad

### 3.1. Estrategia Explícita de Idempotencia (Qué Ocurre Exactamente en Reintentos y Fallos Parciales)

El pipeline garantiza idempotencia matemática $f(f(D)) = f(D)$ en tres niveles concretos:

#### Caso 1 — Duplicados en el origen (`eventId` como clave de deduplicación)
- **Escenario:** Un operario en Zaragoza pulsa dos veces "Confirmar Orden de Salida" en 300 ms o el navegador reintenta un lote tras un *timeout* de red, generando dos filas en `public.telemetry_events` con distinto `id` de fila pero el **mismo `tags->>'eventId'`**.
- **Resolución:** `eventId` (UUID v4 generado en el instante de captura en el Event Envelope) es la clave canónica de deduplicación. En la etapa de transformación (`data/process/warehouse_client_kpis.py`), antes de cualquier `.groupby()`, se extrae `event_id = tags->>'eventId'` y se ejecuta `drop_duplicates(subset=["event_id"], keep="first")`, registrando cuántos duplicados se descartaron en `reporting.pipeline_runs.records_deduplicated`. Adicionalmente, a nivel de base de datos se recomienda un índice parcial de expresión `(tags->>'eventId')` para acelerar auditorías de unicidad.

#### Caso 2 — Fallo a mitad de la fase de carga y comportamiento exacto en la segunda corrida
- **Escenario concreto:** La corrida programada de las `06:00 UTC` calcula 18 combinaciones `(warehouse, client_id, week_start)` para `week_start = '2026-11-30'`. Supongamos que el proceso inserta las primeras 10 filas (o falla por caída del *connection pooler* de Supabase en mitad de la escritura) y el proceso termina con `status = 'FAILED'`. A las `06:05 UTC` se lanza una segunda corrida sobre la misma semana `2026-11-30`.
- **Qué ocurre paso a paso en la segunda corrida:**
  1. **Atomicidad transaccional por lote:** En primer lugar, la tarea `upsert_weekly_performance_and_finalize_run_task` ejecuta el *bulk upsert* de toda la partición semanal dentro de un único bloque transaccional `with engine.begin() as conn:`. Si la conexión cae antes del `COMMIT`, PostgreSQL revierte automáticamente las 10 filas en vuelo, dejando la tabla intacta.
  2. **Sobrescritura determinista vía `ON CONFLICT DO UPDATE` (incluso si hubo commits previos por sub-lotes):** En la segunda corrida (`06:05 UTC`), el pipeline vuelve a extraer desde `public.telemetry_events` el conjunto completo de eventos de `[2026-11-30T00:00:00Z, 2026-12-07T00:00:00Z)`, recalcula desde cero los agregados completos en Pandas y ejecuta:
     ```sql
     INSERT INTO reporting.weekly_warehouse_client_performance (
         warehouse, client_id, week_start,
         inbound_units_count, outbound_orders_count,
         stockout_events_count, discrepancy_events_count,
         discrepancy_rate, computed_at
     )
     VALUES (:warehouse, :client_id, :week_start, :in_u, :out_o, :stk_e, :disc_e, :disc_r, now())
     ON CONFLICT (warehouse, client_id, week_start)
     DO UPDATE SET
         inbound_units_count      = EXCLUDED.inbound_units_count,
         outbound_orders_count    = EXCLUDED.outbound_orders_count,
         stockout_events_count    = EXCLUDED.stockout_events_count,
         discrepancy_events_count = EXCLUDED.discrepancy_events_count,
         discrepancy_rate         = EXCLUDED.discrepancy_rate,
         computed_at              = EXCLUDED.computed_at;
     ```
  3. **Resultado garantizado:** Las 10 combinaciones que pudieran existir previamente **no se duplican** (por la restricción `UNIQUE (warehouse, client_id, week_start)`) **ni se suman encima de sí mismas** (porque el `SET` reemplaza por `EXCLUDED.*`, jamás hace `inbound_units_count + EXCLUDED.inbound_units_count`), y las 8 combinaciones faltantes se insertan limpiamente. Además, cualquier tupla huérfana de esa `week_start` que ya no aparezca en el recálculo limpio se reconcilia dentro de la misma transacción, produciendo exactamente las mismas 18 filas y los mismos valores que una corrida limpia de primer intento.

#### Caso 3 — Eventos tardíos (*Late-Arriving Events*)
- **Escenario:** Un operario en el muelle de Los Ángeles pierde cobertura Wi-Fi el domingo a las `23:40 UTC` al registrar una `inventory_discrepancy_detected`; la pestaña reconecta y entrega el lote el lunes a las `06:20 UTC`, veinte minutos **después** de que el reporte semanal de las `06:00 UTC` ya se había publicado.
- **Resolución sin inflar números ni perder auditoría:**
  - Cada corrida programada aplica una **ventana móvil de recálculo (`lookback_weeks = 2`)**, reprocesando de forma completa tanto la semana recién cerrada (`W-1`) como la semana inmediatamente anterior (`W-2`).
  - Adicionalmente, si se dispara un recálculo puntual para una semana histórica `week_start`, el pipeline reconstruye la partición completa `[week_start, week_start + 7d)` desde la fuente inmutable `public.telemetry_events` y reemplaza las métricas mediante el mismo `ON CONFLICT (warehouse, client_id, week_start) DO UPDATE`, actualizando `computed_at` y dejando constancia en `reporting.pipeline_runs` (`recomputed_weeks` y `run_id`) de cuándo y por qué cambió el corte publicado.

---

### 3.2. Diseño del Log de Ejecución (`reporting.pipeline_runs`)

Cada ejecución (programada o manual) persiste un registro auditable en `reporting.pipeline_runs`:

```sql
CREATE TABLE IF NOT EXISTS reporting.pipeline_runs (
    run_id                   UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    pipeline_name            TEXT        NOT NULL DEFAULT 'weekly_warehouse_client_performance',
    target_week_start        DATE        NOT NULL,
    window_start_utc         TIMESTAMPTZ NOT NULL,
    window_end_utc           TIMESTAMPTZ NOT NULL,
    started_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at              TIMESTAMPTZ NULL,
    status                   TEXT        NOT NULL CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED', 'SKIPPED_LOCKED')),
    current_phase            TEXT        NOT NULL DEFAULT 'initializing',
    records_extracted        INTEGER     NOT NULL DEFAULT 0,
    records_deduplicated     INTEGER     NOT NULL DEFAULT 0,
    rows_upserted            INTEGER     NOT NULL DEFAULT 0,
    triggered_by             TEXT        NOT NULL DEFAULT 'scheduled_cron',
    error_detail             JSONB       NULL
);

-- Impide dos corridas simultáneas sobre la misma ventana semanal
CREATE UNIQUE INDEX IF NOT EXISTS uq_pipeline_runs_active_window
    ON reporting.pipeline_runs (pipeline_name, target_week_start)
    WHERE status = 'RUNNING';
```

| Campo | Tipo de Dato | Por qué es indispensable para auditar el pipeline en producción |
|---|---|---|
| `run_id` | `UUID` | Identificador único global de la corrida; permite correlacionar logs de Prefect, trazas de error, disparos manuales en la API y la versión exacta de los KPIs escritos en `reporting.weekly_warehouse_client_performance`. |
| `target_week_start` | `DATE` | Identifica qué lunes ISO de negocio se procesó; es clave para detectar semanas faltantes (huecos de ejecución) y coordinar el *lock* de concurrencia por partición semanal. |
| `window_start_utc` / `window_end_utc` | `TIMESTAMPTZ` | Documenta los límites exactos `[inicio, fin)` aplicados en SQL, evitando ambigüedades de zona horaria entre Los Ángeles (`UTC-8`) y Zaragoza (`UTC+1`). |
| `started_at` | `TIMESTAMPTZ` | Registra el instante exacto de arranque; combinado con `finished_at` permite medir la duración del ETL, detectar degradación de rendimiento y expirar *locks* huérfanos (*stale runs*). |
| `finished_at` | `TIMESTAMPTZ` | Confirma el instante de cierre efectivo (o permanece `NULL` si el proceso murió abruptamente por *OOM* / caída de contenedor), sirviendo además a Ana y Thomas como indicador de frescura en `GET /reporting/pipeline-runs/latest`. |
| `status` | `TEXT` | Estado canónico (`RUNNING`, `COMPLETED`, `FAILED`, `SKIPPED_LOCKED`); permite a alertas de monitoreo y al backoffice distinguir de inmediato una corrida exitosa de un fallo o colisión concurrente. |
| `current_phase` | `TEXT` | Checkpoint granular de etapa (`extracting` → `transforming` → `staged` → `loading` → `completed`); ante una caída, indica en qué fase exacta se interrumpió el flujo para retomar sin repetir trabajo innecesario. |
| `records_extracted` | `INTEGER` | Volumen crudo leído desde `public.telemetry_events`; permite distinguir una semana sin actividad real (`0` eventos extraídos con corrida `COMPLETED`) de un fallo de extracción o pérdida súbita de tráfico. |
| `records_deduplicated` | `INTEGER` | Cantidad de eventos duplicados eliminados por `eventId`; un pico inusual alerta a ingeniería sobre bucles de reintento o problemas de red en las tablets de almacén. |
| `rows_upserted` | `INTEGER` | Total de filas `(warehouse, client_id, week_start)` escritas en `reporting.weekly_warehouse_client_performance`; valida que todas las cuentas activas hayan quedado representadas en el corte semanal. |
| `triggered_by` | `TEXT` | Origen de la ejecución (`scheduled_cron`, `manual_api:<user_uuid>`, `backfill_cli`); esencial para gobernanza y auditoría operativa cuando alguien fuerza un recálculo manual desde el backoffice. |
| `error_detail` | `JSONB` | Objeto estructurado (`{"phase": "...", "exception_type": "...", "message": "...", "retry_count": N}`) sanitizado sin credenciales; permite diagnosticar la causa raíz de fallos nocturnos sin depender de logs efímeros de consola. |

---

### 3.3. Respuestas de Arquitectura: Observabilidad, Recuperabilidad y Concurrencia

#### A. Observabilidad
1. **Silencio vs. ausencia real de actividad:**
   - Un conteo `0` en `reporting.weekly_warehouse_client_performance` es ambiguo por sí solo. Lo desambiguamos combinando **tres señales mínimas**:
     1. El registro obligatorio de `reporting.pipeline_runs` (`status = 'COMPLETED'` demuestra que el cron sí corrió en la ventana esperada; la ausencia de fila para el lunes dispara alerta de *pipeline muerto*).
     2. Cruce con señales de vida en `public.telemetry_events` (`auth_login_succeeded` y `backoffice_section_viewed` por sede): si hubo operadores autenticados navegando en `/inventory/*` pero `records_extracted == 0` para eventos de órdenes, se alerta por **fallo de instrumentación**.
     3. Verificación cruzada de reconciliación ligera contra las tablas transaccionales `public.stockentry` y `public.stockexit`: si existen órdenes transaccionales creadas en esa semana pero `0` eventos en `telemetry_events`, se detecta de inmediato una caída silenciosa de captura.
2. **Trazabilidad extremo a extremo de la recolección (evento → reporte):**
   - El camino completo se reconstruye mediante cuatro eslabones inmutables: `eventId` (acción única en cliente) + `requestId` (lote HTTP recibido en `POST /telemetry/events`, guardado en `telemetry_events.tags`) → ventana `[window_start_utc, window_end_utc)` auditada en `reporting.pipeline_runs.run_id` → `computed_at` en `reporting.weekly_warehouse_client_performance`. Separar `event.timestamp` (cuándo ocurrió la operación física en muelle) de `computed_at` permite distinguir una ráfaga real a las 09:00 de un lote atrasado procesado a las 09:15.
3. **Crecimiento real del negocio vs. pérdida o duplicación de datos:**
   - Para distinguir estacionalidad legítima (ej. lunes con 12,000 eventos vs. domingo con 800) de pérdida intermitente en `POST /telemetry/events`, monitorizamos dos ratios invariantes en el log de corrida:
     - **Eventos por sesión activa** (`records_extracted / COUNT(DISTINCT tags->>'sessionId')`) y **almacenes reportando** (`los_angeles` y `zaragoza` presentes).
     - **Ratio de paridad transaccional** frente al conteo semanal en `public.stockentry` y `public.stockexit` (desviación `> 2 %` activa alerta de pérdida de paquetes de telemetría).

#### B. Recuperabilidad y Transmisión
1. **Caída de base de datos a mitad del pipeline (`Checkpointing`):**
   - Si Pandas ya completó la agregación semanal pero Supabase sufre un corte justo antes o durante el `INSERT` hacia `reporting.weekly_warehouse_client_performance`:
     - Antes de abrir la transacción de escritura en Supabase, `transform_weekly_warehouse_client_kpis_task` persiste el DataFrame validado como artefacto determinista en `data/process/staging/weekly_kpis_<week_start>.parquet` y actualiza `reporting.pipeline_runs.current_phase = 'staged'`.
     - La tarea de carga (`upsert_weekly_performance_and_finalize_run_task`) configura reintentos automáticos en Prefect (`retries=2, retry_delay_seconds=10`) leyendo directamente ese artefacto validado sin repetir la consulta pesada sobre `public.telemetry_events`. Si todos los reintentos agotan su presupuesto, el estado queda en `FAILED` (`current_phase = 'loading'`) y la siguiente corrida retoma de forma idempotente sobre `target_week_start`.
2. **Buffer offline en el frontend (navegador en naves con Wi-Fi inestable):**
   - **¿Tiene sentido?** Sí, con límites estrictos: en zonas muertas de almacén (estanterías metálicas al fondo de nave en LA o ZGZ), persistir temporalmente la cola pendiente en `localStorage`/`IndexedDB` evita perder eventos de auditoría (`inventory_discrepancy_detected`, `outbound_order_created`) durante microcortes de 15–20 minutos.
   - **Riesgos que introduce y reparto de responsabilidades:**
     - *Privacidad en terminales compartidos:* el cliente asume **cero PII en el buffer** (el allowlist y pseudonimización `usr_<sub>` ya corren antes de encolar) y un límite máximo de tamaño/edad (ej. máx. 200 eventos o TTL de 24 h para no llenar `localStorage`).
     - *Desorden temporal y duplicados por reconexión:* el **servidor y el pipeline asumen el 100 % de la deduplicación y ordenación** usando `timestamp` de captura (no de llegada) + deduplicación por `eventId` + ventana de *lookback* para eventos tardíos.
3. **Reintentos de transmisión sobre `POST /telemetry/events` sin romper idempotencia:**
   - Cada evento viaja con su `eventId` UUID inmutable generado al capturar (y el lote puede adjuntar cabecera `Idempotency-Key` de lote).
   - **Semántica de códigos HTTP:**
     - `200 OK` (incluso si parte o todo el lote ya existía previamente): significa **"confirmado / ya almacenado — descartar de la cola local y NO reintentar"**.
     - `400` / `422` (envelope exterior corrupto): fallo permanente de formato — **NO reintentar**.
     - `502` / `503` / `504` o *timeout* de red: fallo transitorio — el cliente aplica su *exponential backoff* (`1s, 2s, 4s`), sabiendo que si el primer request lento sí llegó a persistirse, la deduplicación por `eventId` en el pipeline evita cualquier doble conteo en los KPIs semanales.

#### C. Concurrencia Transversal (Cron Programado vs. Disparo Manual Solapado)
- **Escenario:** El flujo programado arranca el lunes a las `06:00 UTC` para `week_start = '2026-11-30'`, y a las `06:02 UTC` Ana pulsa "Ejecutar actualización ahora" (`POST /reporting/pipeline-runs`) en el backoffice para la misma semana.
- **Prevención y recuperación:**
  1. `acquire_run_lock_and_init_audit_task` solicita un *advisory lock* no bloqueante en PostgreSQL acotado a la ventana (`SELECT pg_try_advisory_lock(hashtext('weekly_perf:' || :week_start))`) respaldado por el índice único parcial `uq_pipeline_runs_active_window` (`WHERE status = 'RUNNING'`).
  2. Si ya existe una corrida activa (`RUNNING` con antigüedad `< 30 min`), la segunda invocación **no compite por escribir en `reporting.weekly_warehouse_client_performance`**: registra estado `SKIPPED_LOCKED` (o la API responde `409 Conflict` devolviendo el `run_id` actualmente en curso para que el cliente consulte su avance en `GET /reporting/pipeline-runs/latest`).
  3. Si una corrida previa quedó huérfana en `RUNNING` por más del umbral máximo (`stale_timeout = 30 min` por muerte abrupta del contenedor), la nueva corrida marca la anterior como `FAILED` (`error_detail = {"reason": "stale_run_timeout_recovered"}`) y adquiere el lock limpiamente.

---

## 4. Fase 4 — Mapeo a Prefect (Flows, Tasks, States y Blocks)

### 4.1. Arquitectura de Flows y Tasks (`data/pipelines/` y `data/process/`)

Siguiendo la convención del monorepo, las transformaciones puras en Pandas viven en `data/process/warehouse_client_kpis.py` y el punto de entrada ejecutable de orquestación Prefect vive en `data/pipelines/pipeline.py` (con `data/pipelines/business_performance.py` como alias de importación compatible):

| Componente Prefect | Nombre Concreto en Código | Etapa del Pipeline | Responsabilidad y Políticas de Ejecución |
|---|---|---|---|
| **`@flow` (Principal)** | `run_weekly_warehouse_client_performance_flow(week_start: date \| str \| None = None, triggered_by: str = "scheduled_cron")` | Orquestación extremo a extremo | Resuelve el lunes ISO objetivo (`week_start`, por defecto la última semana cerrada con datos en UTC), coordina secuencialmente los 4 subflows con inputs/outputs explícitos y devuelve el resumen tipado de `reporting.pipeline_runs`. |
| **`@flow` (Subflow 1 — Extracción)** | `extract_warehouse_client_telemetry_events_subflow(...)` | **Extracción (`Extract`)** + Heartbeat | Invoca `extract_mandatory_telemetry_events_task` (solo lectura sobre `public.telemetry_events`, `retries=3`) y `detect_telemetry_silence_anomaly_task` (`retries=2`) para distinguir ausencia real de actividad frente a caída silenciosa de captura. |
| **`@flow` (Subflow 2 — Transformación)** | `transform_weekly_warehouse_client_kpis_subflow(...)` | **Transformación (`Transform`)** | Orquesta 4 tasks independientes y cacheadas (`1 h` SHA-256): `deduplicate_and_normalize_warehouse_client_events_task`, `compute_inbound_volume_and_outbound_throughput_task`, `compute_stockout_frequency_and_discrepancy_rate_task` y `consolidate_and_stage_weekly_warehouse_client_kpis_task`. |
| **`@flow` (Subflow 3 — Carga)** | `load_weekly_warehouse_client_performance_subflow(...)` | **Carga (`Load`)** | Invoca `upsert_weekly_performance_and_finalize_run_task` (`retries=2, retry_delay_seconds=10`) para ejecutar el bulk `UPSERT` idempotente sobre `reporting.weekly_warehouse_client_performance`. |
| **`@flow` (Subflow 4 — Opcional)** | `publish_weekly_kpis_eval_snapshot_subflow(...)` | **Validación Secundaria (`Eval Snapshot`)** | Invocado con `return_state=True` desde el flow principal; ejecuta `export_pipeline_eval_snapshot_task` en `data/eval/` para que un fallo secundario se registre sin interrumpir el ETL principal. |
| **`@flow` (Secundario / Backfill)** | `backfill_weekly_warehouse_performance_flow(start_week: date \| str, end_week: date \| str)` | Reprocesamiento histórico multi-semana | Itera semanas ISO en orden cronológico invocando `run_weekly_warehouse_client_performance_flow`. |
| **`@task` Control** | `acquire_run_lock_and_init_audit_task` | Control de concurrencia y auditoría inicial | Verifica el lock por `(pipeline_name, target_week_start)`, recupera *runs* huérfanos `> 30 min` e inserta la fila inicial `status='RUNNING', current_phase='extracting'` en `reporting.pipeline_runs` (`retries=2, retry_delay_seconds=5`). |

### 4.2. Estados de Prefect (`States`) y Transiciones Relevantes

- **`Scheduled` / `Pending`:** Corrida semanal encolada para el lunes `06:00 UTC` o disparo manual aceptado antes de adquirir el lock de ventana.
- **`Running`:** Reflejado en tiempo real en `reporting.pipeline_runs.status = 'RUNNING'` junto con el avance de `current_phase` (`extracting` → `transforming` → `staged` → `loading`).
- **`Retrying`:** Estado gestionado por Prefect en `extract_mandatory_telemetry_events_task` y `upsert_weekly_performance_and_finalize_run_task` ante errores transitorios `OperationalError` de PostgreSQL antes de declarar fallo definitivo.
- **`Completed`:** Todas las filas `(warehouse, client_id, week_start)` quedaron persistidas vía `UPSERT` y `reporting.pipeline_runs` se cerró con `finished_at` y métricas de volumen.
- **`Failed`:** Un *hook* `on_failure` garantiza que incluso ante una excepción no recuperable se actualice `reporting.pipeline_runs` con `status = 'FAILED'`, `finished_at = now()` y `error_detail` estructurado, liberando el lock de la ventana para futuros reintentos.

### 4.3. Bloques de Configuración y Secretos (`Prefect Blocks`)

Ninguna credencial ni umbral operativo se codifica en duro dentro de los *flows*:

1. **`Secret` Block — `trackflow-supabase-database-url`:** Almacena cifrada la cadena de conexión `DATABASE_URL` del *Transaction Pooler* de Supabase PostgreSQL (con *fallback* controlado a `os.getenv("DATABASE_URL")` en desarrollo local y CI).
2. **`JSON` Variable / Block — `trackflow-weekly-performance-config`:** Centraliza parámetros ajustables sin redesplegar código:
   - `lookback_weeks`: `2` (ventana de recálculo automático para absorber eventos tardíos).
   - `stale_lock_timeout_minutes`: `30`.
   - `schedule_cron`: `"0 6 * * 1"` (todos los lunes a las `06:00 UTC`, es decir `07:00 CET` en Zaragoza y `22:00 PST` del domingo en Los Ángeles, garantizando datos frescos al abrir turno el lunes en ambas sedes).
   - `staging_dir`: `"data/process/staging"`.

---

## 5. Fase 5 — Integración con la Aplicación (`services/reporting/` — Solo Diseño)

La capa HTTP vivirá en el nuevo paquete **`services/reporting/`** (`services/reporting/router.py` y `services/reporting/schemas.py`), montado en `services/api/main.py` bajo el prefijo `/reporting`.

> **Regla estricta de frontera arquitectónica:** `services/reporting/` actúa únicamente como adaptador HTTP (validación de query/body, códigos de estado y serialización Pydantic) e **importa desde `data/pipelines/business_performance.py`**. Ninguna consulta de agregación, lógica de Pandas ni escritura directa sobre los KPIs pertenece a `services/`, y `data/pipelines/` jamás importa desde `services/`.

### Especificación de los 3 Endpoints Planeados en `services/reporting/`

| Método y Ruta | Propósito para Negocio / Backoffice | Función Importada desde `data/pipelines/` | Parámetros de Entrada y Respuesta Esperada |
|---|---|---|---|
| **`GET /reporting/weekly-warehouse-client-performance`** | Alimenta el **Reporte Semanal de Desempeño por Almacén y Cliente** para Thomas y Ana (y el dashboard ejecutivo de la Parte 3). | `get_weekly_warehouse_client_performance(week_start: date \| None = None)` desde `data.pipelines.business_performance` | Query param opcional `week_start` (`YYYY-MM-DD`, lunes ISO; si se omite, resuelve la `week_start` más reciente calculada en `reporting.weekly_warehouse_client_performance`). Devuelve `200 OK` con:<br>`{ "week_start": "2026-11-30", "entries": [{ "warehouse": "los_angeles", "client_id": "boreal_athletics", "inbound_units_count": 4200, "outbound_orders_count": 980, "stockout_events_count": 3, "discrepancy_events_count": 2, "discrepancy_rate": 0.002 }] }` |
| **`GET /reporting/pipeline-runs/latest`** | Consulta el estado operativo, frescura (`finished_at`), conteos auditados y posibles errores de la última corrida del pipeline. | `get_latest_pipeline_run(pipeline_name: str = "weekly_warehouse_client_performance")` desde `data.pipelines.business_performance` | Sin cuerpo; devuelve `200 OK` con los metadatos de la fila más reciente de `reporting.pipeline_runs` (`run_id`, `target_week_start`, `status`, `current_phase`, `started_at`, `finished_at`, `records_extracted`, `records_deduplicated`, `rows_upserted`, `triggered_by`, `error_detail`), o `404` si el pipeline aún no se ha ejecutado nunca. |
| **`POST /reporting/pipeline-runs`** | Permite a un operador autorizado o administrador disparar manualmente una corrida inmediata del pipeline (para la última semana cerrada o un `week_start` específico). | `run_weekly_warehouse_client_performance_flow(week_start=payload.week_start, triggered_by=f"manual_api:{user.uuid}")` desde `data.pipelines.pipeline` | Body opcional `{ "week_start": "2026-11-30" }` (protegido por rol `admin`/`manager`). Si no hay corrida activa para esa semana, ejecuta el `@flow` y devuelve `201 Created` con el `run_id` y resumen de `reporting.pipeline_runs`; si ya hay una corrida `RUNNING` para ese mismo `week_start`, devuelve `409 Conflict` indicando el `run_id` en curso. |

---

## 6. Frecuencia del Ciclo de Reporting y Ejecución Basada en Script (CLI)

### 6.1. Frecuencia Prevista del Ciclo de Reporting en TrackFlow
- **Cadencia oficial:** **Semanal (`0 6 * * 1` — todos los lunes a las `06:00 UTC`)**, alineada con el requerimiento ejecutivo de Thomas (CEO) y Ana (Head of Warehouse Operations) de disponer del **Reporte Semanal de Desempeño por Almacén y Cliente** fresco cada lunes al abrir turno tanto en **Zaragoza (`07:00 CET`)** como en **Los Ángeles (`22:00 PST` del domingo)**.
- **Recálculo y corridas bajo demanda:** Además del ciclo semanal programado (con ventana de *lookback* de 2 semanas para absorber eventos tardíos de tablets offline), el pipeline admite disparos manuales autenticados (`admin` / `manager`) vía `POST /reporting/pipeline-runs` y ejecuciones directas por línea de comandos, manteniendo resultados idénticos gracias a la caché de transformación de **1 hora** (`timedelta(hours=1)`) y al `UPSERT` idempotente sobre `UNIQUE (warehouse, client_id, week_start)`.

### 6.2. Comandos de Ejecución Directa desde CLI
Desde la raíz del monorepo (con `DATABASE_URL` configurado en `.env` o variables de entorno):

```bash
# Ejecución estándar de la última semana ISO disponible
python data/pipelines/pipeline.py

# Ejecución sobre una semana ISO específica (normalizada automáticamente al lunes UTC)
python data/pipelines/pipeline.py --week-start 2026-11-30

# Reprocesamiento histórico multi-semana (backfill cronológico)
python data/pipelines/pipeline.py --backfill-start 2026-11-23 --backfill-end 2026-11-30
```

---

## 7. Tests Unitarios, Dashboard Ejecutivo (`/reporting`) y Mejoras Adicionales (Parte 3)

### 7.1. Tests Unitarios Aislados (`tests/pipelines/test_pipeline.py`)
- Se verifican de forma aislada (en memoria, sin base de datos ni APIs externas) las tasks de transformación (`deduplicate_and_normalize_warehouse_client_events_task`, `compute_inbound_volume_and_outbound_throughput_task`, `compute_stockout_frequency_and_discrepancy_rate_task` y `consolidate_and_stage_weekly_warehouse_client_kpis_task`), validación defensiva ante nulos/malformados y coincidencia exacta con cálculos manuales del `trackflow-BRIEFING.md`.
- Ejecución: `python -m pytest tests/pipelines/test_pipeline.py`.

### 7.2. Dashboard de Negocio (`uis/backoffice/app/reporting/page.tsx`)
- Expuesto en `/reporting` (accesible desde el menú lateral como **Reporte de Negocio (KPIs)**), consumiendo `GET /reporting/weekly-warehouse-client-performance`, `GET /reporting/pipeline-runs/latest` y `POST /reporting/pipeline-runs` (para roles `admin` / `manager`).
- Presenta los 4 KPIs oficiales exactamente con sus nombres de negocio (**Volumen de entrada**, **Throughput de salida**, **Frecuencia de quiebre de stock** y **Tasa de discrepancia**), período semanal cubierto, comparativas visuales por sede/cliente y tabla ejecutiva sin tecnicismos para Thomas y Ana.

### 7.3. Mejora Adicional Implementada desde las Preguntas de Diseño
- **Pregunta respondida (Sección 3.3.A.1 — Observabilidad: *"¿Cómo distinguir silencio de telemetría frente a ausencia real de actividad?"*):**
  - Se implementó `detect_telemetry_silence_anomaly_task` dentro de `extract_warehouse_client_telemetry_events_subflow`. Cuando una semana cierra con `0` eventos obligatorios de almacén, la task consulta en modo solo lectura si existieron señales de vida de usuarios en el backoffice (`auth_login_succeeded`, `backoffice_section_viewed`) dentro de la misma ventana UTC; si hay actividad sin eventos de órdenes, registra `silent_capture_warning: true` en `reporting.pipeline_runs.error_detail` y en el snapshot `data/eval/weekly_kpis_eval_<week_start>.json`.
  - **Por qué se priorizó:** En producción, para Thomas y Ana un `0` semanal en el dashboard es indistinguible de una caída silenciosa del colector sin esta señal de cruce, evitando decisiones erróneas de capacidad o reposición.
