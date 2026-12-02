-- ============================================================================
-- TrackFlow — Migración Fase 3: Almacenamiento Inmutable de Telemetría
-- Tabla append-only (solo INSERT por lotes; sin operaciones UPDATE ni DELETE).
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS public.telemetry_events (
    id          UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    timestamp   TIMESTAMPTZ NOT NULL,
    service     TEXT        NOT NULL,
    event_type  TEXT        NOT NULL,
    level       TEXT        DEFAULT 'info',
    value       NUMERIC     NULL,
    message     TEXT        NULL,
    tags        JSONB       DEFAULT '{}'::jsonb
);

-- Índices analíticos requeridos para consultas por rango temporal, tipo de evento
-- y dimensiones de negocio en JSONB (warehouse, client_id, product_id, country).
CREATE INDEX IF NOT EXISTS idx_telemetry_events_timestamp
    ON public.telemetry_events (timestamp);

CREATE INDEX IF NOT EXISTS idx_telemetry_events_event_type
    ON public.telemetry_events (event_type);

CREATE INDEX IF NOT EXISTS idx_telemetry_events_tags
    ON public.telemetry_events USING GIN (tags);
