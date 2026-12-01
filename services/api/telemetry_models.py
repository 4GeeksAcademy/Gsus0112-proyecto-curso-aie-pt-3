"""Modelo ORM SQLModel para la tabla inmutable `telemetry_events` en Supabase PostgreSQL."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
import uuid

from sqlalchemy import Column, DateTime, Index, JSON, Numeric, Text, Uuid
from sqlalchemy.dialects.postgresql import JSONB
from sqlmodel import Field, SQLModel


class TelemetryEventRecord(SQLModel, table=True):
    """Tabla append-only `telemetry_events` (8 columnas + 3 índices; sin UPDATE ni DELETE)."""

    __tablename__ = "telemetry_events"
    __table_args__ = (
        Index("idx_telemetry_events_timestamp", "timestamp"),
        Index("idx_telemetry_events_event_type", "event_type"),
        Index(
            "idx_telemetry_events_tags",
            "tags",
            postgresql_using="gin",
        ),
    )

    id: uuid.UUID = Field(
        default_factory=uuid.uuid4,
        sa_column=Column(Uuid(as_uuid=True), primary_key=True, nullable=False),
    )
    timestamp: datetime = Field(
        sa_column=Column(DateTime(timezone=True), nullable=False)
    )
    service: str = Field(sa_column=Column(Text(), nullable=False))
    event_type: str = Field(sa_column=Column(Text(), nullable=False))
    level: str | None = Field(
        default="info",
        sa_column=Column(Text(), nullable=True),
    )
    value: Decimal | None = Field(
        default=None,
        sa_column=Column(Numeric(), nullable=True),
    )
    message: str | None = Field(
        default=None,
        sa_column=Column(Text(), nullable=True),
    )
    tags: dict[str, Any] = Field(
        default_factory=dict,
        sa_column=Column(
            JSON().with_variant(JSONB(astext_type=Text()), "postgresql"),
            nullable=True,
        ),
    )
