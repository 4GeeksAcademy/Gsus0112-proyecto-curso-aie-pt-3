"""Alias de compatibilidad con `data/pipelines/PIPELINE_DESIGN.md` hacia el punto de entrada `data/pipelines/pipeline.py`."""

from __future__ import annotations

from data.pipelines.pipeline import (
    PIPELINE_NAME,
    SCHEDULE_CRON_UTC,
    STALE_LOCK_TIMEOUT_MINUTES,
    PipelineWindowLockedError,
    acquire_run_lock_and_init_audit_task,
    backfill_weekly_warehouse_performance_flow,
    ensure_reporting_schema,
    export_pipeline_eval_snapshot_task,
    extract_mandatory_telemetry_events_task,
    get_latest_pipeline_run,
    get_pipeline_run_by_id,
    get_reporting_engine,
    get_weekly_warehouse_client_performance,
    resolve_target_week_start,
    run_weekly_warehouse_client_performance_flow,
    transform_weekly_warehouse_client_kpis_task,
    upsert_weekly_performance_and_finalize_run_task,
    use_reporting_engine,
    weekly_transform_cache_key_fn,
)

__all__ = [
    "PIPELINE_NAME",
    "SCHEDULE_CRON_UTC",
    "STALE_LOCK_TIMEOUT_MINUTES",
    "PipelineWindowLockedError",
    "acquire_run_lock_and_init_audit_task",
    "backfill_weekly_warehouse_performance_flow",
    "ensure_reporting_schema",
    "export_pipeline_eval_snapshot_task",
    "extract_mandatory_telemetry_events_task",
    "get_latest_pipeline_run",
    "get_pipeline_run_by_id",
    "get_reporting_engine",
    "get_weekly_warehouse_client_performance",
    "resolve_target_week_start",
    "run_weekly_warehouse_client_performance_flow",
    "transform_weekly_warehouse_client_kpis_task",
    "upsert_weekly_performance_and_finalize_run_task",
    "use_reporting_engine",
    "weekly_transform_cache_key_fn",
]
