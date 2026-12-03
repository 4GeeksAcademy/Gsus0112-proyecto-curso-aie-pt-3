"""Paquete de análisis operacional de telemetría de TrackFlow (`services.telemetry`)."""

from .analysis import (
    build_operational_report_metrics,
    get_api_latency_by_day,
    get_auth_failure_rate,
    get_cache_efficiency_by_route,
    get_error_rate_by_type,
    get_events_per_day,
)

__all__ = [
    "build_operational_report_metrics",
    "get_api_latency_by_day",
    "get_auth_failure_rate",
    "get_cache_efficiency_by_route",
    "get_error_rate_by_type",
    "get_events_per_day",
]
