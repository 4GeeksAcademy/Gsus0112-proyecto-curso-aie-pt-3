-- ============================================================================
-- TrackFlow — Migración Ticket #DEV-53: Control de Jobs Nocturnos (`job_runs`)
-- Capa de orquestación nocturna (independiente de `reporting.pipeline_runs`).
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS public.job_runs (
    id            UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    job_name      TEXT        NOT NULL,
    target_date   DATE        NOT NULL,
    status        TEXT        NOT NULL CHECK (status IN ('pending', 'processing', 'completed', 'failed')),
    started_at    TIMESTAMPTZ NULL,
    finished_at   TIMESTAMPTZ NULL,
    error_message TEXT        NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Índice requerido para consultas eficientes de idempotencia por (job_name, target_date)
CREATE INDEX IF NOT EXISTS idx_job_runs_job_name_target_date
    ON public.job_runs (job_name, target_date);

-- Distributed lock atómico apoyado exclusivamente en el estado 'processing' (sin tabla ni flag aparte)
CREATE UNIQUE INDEX IF NOT EXISTS uq_job_runs_processing_lock
    ON public.job_runs (job_name)
    WHERE status = 'processing';
