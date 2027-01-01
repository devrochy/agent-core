"""Renovación de los identificadores internos de los visitantes del chat web (operación puntual).

Cambia el `external_id` (`web:<id>`) de los clientes del chat web creados antes de una fecha por uno nuevo al azar. El
cliente, su ficha, sus conversaciones y sus mensajes no se tocan: solo cambia el identificador interno del canal. Quien
tenía ese chat abierto empieza uno nuevo la próxima vez que escribe, y entra como cliente nuevo: cuenta en la cuota del
plan y no hereda la pausa ni la escalación del chat anterior. Por eso el resultado dice cuántos atendía una persona.

Correrlo con poco tráfico y después de publicar la versión vigente de la página del chat.

Con `dry_run` solo cuenta. Repetirlo es seguro: vuelve a renovar los mismos clientes y nada más.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, literal, or_, select, update

from core.db.models import AuditLog, Conversation, Customer, Tenant
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)

ACCION = "chat_web.visitantes_renovados"


@dataclass(frozen=True)
class Renovados:
    clientes: int
    # De ellos, los que tenían el chat en pausa o escalado: los atendía una persona.
    con_persona: int


async def renovar_visitantes(
    *, antes_de: datetime, dry_run: bool, tenant_id: uuid.UUID | None = None
) -> dict[uuid.UUID, Renovados]:
    """Clientes renovados (o por renovar, con `dry_run`) en cada negocio que tenga alguno."""
    if antes_de.tzinfo is None:
        raise ValueError("La fecha debe llevar zona horaria.")
    if antes_de > datetime.now(UTC):
        raise ValueError("La fecha no puede estar en el futuro.")
    if tenant_id is not None:
        negocios = [tenant_id]
    else:
        async with get_session() as session:
            negocios = list(
                (await session.execute(select(Tenant.id).where(Tenant.deleted_at.is_(None)).order_by(Tenant.id)))
                .scalars()
                .all()
            )
    renovados: dict[uuid.UUID, Renovados] = {}
    for negocio in negocios:
        filtro = (
            Customer.tenant_id == negocio,
            Customer.channel == "web",
            # Con canal web también hay clientes de formularios: su identificador es un correo o un teléfono.
            Customer.external_id.startswith("web:"),
            ~Customer.external_id.startswith("web:qa-"),  # datos sembrados por el centro de pruebas
            Customer.created_at < antes_de,
        )
        con_persona = or_(
            Customer.bot_paused.is_(True),
            select(Conversation.id)
            .where(
                Conversation.tenant_id == negocio,
                Conversation.customer_id == Customer.id,
                Conversation.deleted_at.is_(None),
                or_(Conversation.bot_paused.is_(True), Conversation.status == "escalated"),
            )
            .exists(),
        )
        async with tenant_scope(negocio):
            async with get_session() as session:
                total, atendidos = (
                    await session.execute(select(func.count(), func.count().filter(con_persona)).select_from(Customer).where(*filtro))
                ).one()
                if total and not dry_run:
                    # El de una página propia (`web:<superficie>:<id>`) sigue siendo de ella.
                    nuevo = func.coalesce(
                        func.substring(Customer.external_id, "^web:[a-z]{2,20}:"), literal("web:")
                    ) + func.replace(func.gen_random_uuid().cast(Customer.external_id.type), "-", "")
                    resultado = await session.execute(
                        update(Customer)
                        .where(*filtro)
                        .values(external_id=nuevo)
                        .execution_options(synchronize_session=False)
                    )
                    total = int(getattr(resultado, "rowcount", 0) or 0)
                    # En la misma transacción: el cambio no tiene vuelta atrás y no puede quedar sin rastro.
                    session.add(
                        AuditLog(
                            tenant_id=negocio,
                            actor="cli",
                            action=ACCION,
                            input={"antes_de": antes_de.isoformat(), "clientes": total, "con_persona": atendidos},
                        )
                    )
        if total:
            renovados[negocio] = Renovados(clientes=total, con_persona=atendidos)
    log.info("chat_web_visitantes_renovados", dry_run=dry_run, negocios=len(renovados), clientes=sum(r.clientes for r in renovados.values()))
    return renovados
