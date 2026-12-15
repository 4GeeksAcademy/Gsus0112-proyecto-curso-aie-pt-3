-- ============================================================================
-- TrackFlow — Migración Ticket #DEV-55: Dead Letter Queue (`dead_letter_tasks`)
-- Registra tareas Celery que agotaron todos sus reintentos (`max_retries = 3`).
-- ============================================================================

CREATE EXTENSION IF NOT EXISTS pgcrypto;

CREATE TABLE IF NOT EXISTS public.dead_letter_tasks (
    id             UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    task_id        TEXT        NOT NULL UNIQUE,
    task_name      TEXT        NOT NULL,
    attempt_number INTEGER     NOT NULL CHECK (attempt_number >= 1),
    error_message  TEXT        NOT NULL,
    payload        TEXT        NULL,
    failed_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_dead_letter_tasks_task_id
    ON public.dead_letter_tasks (task_id);

CREATE INDEX IF NOT EXISTS idx_dead_letter_tasks_failed_at
    ON public.dead_letter_tasks (failed_at DESC);
