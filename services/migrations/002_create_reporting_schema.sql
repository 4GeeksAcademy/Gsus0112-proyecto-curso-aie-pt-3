-- ============================================================================
-- TrackFlow — Migración Reporte Ejecutivo de Negocio (Esquema `reporting`)
-- Fuente de verdad: trackflow-BRIEFING.md (Sección 5) y data/pipelines/PIPELINE_DESIGN.md
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE SCHEMA IF NOT EXISTS reporting;

-- Tabla oficial de destino para los 4 KPIs semanales por almacén y cliente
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

-- Tabla de control, auditoría de corridas y bloqueo de concurrencia por ventana semanal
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

CREATE UNIQUE INDEX IF NOT EXISTS uq_pipeline_runs_active_window
    ON reporting.pipeline_runs (pipeline_name, target_week_start)
    WHERE status = 'RUNNING';
