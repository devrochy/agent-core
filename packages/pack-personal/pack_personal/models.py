"""Modelos de pack-personal (invariante nº5: Base propia).

`agent_id` y `customer_id` son FK lógicas (UUID sin constraint) al core. Toda tabla lleva `tenant_id` (invariante
nº1) y no se borra físicamente (invariante nº8): `deleted_at`.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, time
from decimal import Decimal

from sqlalchemy import Date, DateTime, Numeric, SmallInteger, Text, Time, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Recordatorio(Base):
    """Un pago propio que la persona quiere recordar (HU-PERS-06). Su dueño es el agente."""

    __tablename__ = "pack_personal_recordatorios"

    tenant_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    agent_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    titulo: Mapped[str] = mapped_column(Text, nullable=False)
    fecha: Mapped[date] = mapped_column(Date, nullable=False)
    dia_ancla: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    monto: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    moneda: Mapped[str | None] = mapped_column(Text, nullable=True)
    recurrencia: Mapped[str] = mapped_column(
        Text, nullable=False, default="ninguna", server_default="ninguna"
    )
    aviso_dias_antes: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    hora: Mapped[time] = mapped_column(Time, nullable=False, default=time(8, 0), server_default="08:00")
    # Instante del último aviso emitido (HU-PERS-07).
    avisado_para: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow, server_default=text("now()")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
