"""Relevo al asesor del caso (HU-INMO-07, SPEC-28).

Cuando el asistente escala, el core emite `escalation.triggered` (bus en proceso, ADR-0107 §1) y avisa al equipo con
acceso a Escalaciones. Este handler, suscrito por el pack, hace que el caso le llegue **a quien lo lleva**:

1. Busca el asesor de la persona de la conversación. Hoy sale del inmueble que la persona tiene a su nombre
   (`propietario_customer_id` → `asesor_admin_id`); la oportunidad abierta del cliente (HU-INMO-20) tiene prioridad.
2. Lo valida contra `tenant_user` del negocio: un `admin_id` de otro negocio o dado de baja se rechaza y el caso
   queda como hoy, para los dueños.
3. Llena `escalations.assigned_admin_id` (solo si nadie la tomó ya) y le manda un push con `send_push_batch`.

Sin asesor, o con uno inválido, no se hace nada: el aviso del core a los dueños sigue siendo la red de seguridad.
Nunca propaga un error: un fallo del relevo no puede deshacer la escalación.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select, update

from core.db.models import Admin, Conversation, Escalation, TenantUser
from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.models import Asesor, Inmueble

log = get_logger(__name__)

PLUGIN_ID = "pack_inmobiliario"

TITULO_RELEVO = "Un cliente tuyo pidió atención"
CUERPO_RELEVO = "El asistente te pasó una conversación de uno de tus clientes. Atiéndela desde Escalaciones."


async def asesor_del_cliente(session: Any, tenant_id: uuid.UUID, customer_id: uuid.UUID) -> uuid.UUID | None:
    """El asesor que lleva a la persona: el de su oportunidad abierta (HU-INMO-20) o, si no tiene, el del inmueble más
    reciente que tiene a su nombre (o None)."""
    from pack_inmobiliario.oportunidades import abierta_del_cliente

    oportunidad = await abierta_del_cliente(session, tenant_id, customer_id)
    if oportunidad is not None and oportunidad.asesor_admin_id is not None:
        return oportunidad.asesor_admin_id
    return (
        await session.execute(
            select(Inmueble.asesor_admin_id)
            .where(
                Inmueble.tenant_id == tenant_id,
                Inmueble.propietario_customer_id == customer_id,
                Inmueble.asesor_admin_id.is_not(None),
                Inmueble.deleted_at.is_(None),
            )
            .order_by(Inmueble.updated_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _pack_habilitado(tenant_id: uuid.UUID) -> bool:
    """El bus es del proceso: el handler corre para TODOS los negocios; solo actúa donde el pack está habilitado."""
    from core.agents.instalaciones_agente import packs_del_negocio
    from core.plugin_manager import plugin_manager

    habilitados = await packs_del_negocio(tenant_id, con_core=False)
    return PLUGIN_ID in habilitados - await plugin_manager.disabled_plugins_for_tenant(tenant_id)


async def _asesor_valido(session: Any, tenant_id: uuid.UUID, admin_id: uuid.UUID) -> bool:
    """Está en `tenant_user` de ESTE negocio, con la cuenta activa, y no se desactivó como asesor del pack."""
    miembro = (
        await session.execute(
            select(TenantUser.id)
            .join(Admin, Admin.id == TenantUser.admin_id)
            .where(
                TenantUser.tenant_id == tenant_id,
                TenantUser.admin_id == admin_id,
                Admin.active.is_(True),
                Admin.deleted_at.is_(None),
            )
        )
    ).first()
    if miembro is None:
        return False
    desactivado = (
        await session.execute(
            select(Asesor.id).where(
                Asesor.tenant_id == tenant_id,
                Asesor.admin_id == admin_id,
                Asesor.activo.is_(False),
                Asesor.deleted_at.is_(None),
            )
        )
    ).first()
    return desactivado is None


async def asignar_asesor(conversation_id: uuid.UUID) -> uuid.UUID | None:
    """Asigna la escalación abierta de la conversación a su asesor. Devuelve el asesor, o None si no se asignó."""
    tenant_id = get_current_tenant_id()
    if tenant_id is None or not await _pack_habilitado(tenant_id):
        return None
    async with get_session() as session:
        conversacion = await session.get(Conversation, conversation_id)
        if conversacion is None or conversacion.tenant_id != tenant_id or conversacion.customer_id is None:
            return None
        admin_id = await asesor_del_cliente(session, tenant_id, conversacion.customer_id)
        if admin_id is None:
            return None
        if not await _asesor_valido(session, tenant_id, admin_id):
            log.warning("relevo_asesor_invalido", conversation_id=str(conversation_id))
            return None
        abierta = (
            await session.execute(
                select(Escalation.id)
                .where(
                    Escalation.tenant_id == tenant_id,
                    Escalation.conversation_id == conversation_id,
                    Escalation.status != "resuelta",
                    Escalation.deleted_at.is_(None),
                )
                .order_by(Escalation.created_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if abierta is None:
            return None
        # Condicional: si un humano ya la tomó entre la escalación y este handler, no se le quita.
        tomada = await session.execute(
            update(Escalation)
            .where(Escalation.id == abierta, Escalation.tenant_id == tenant_id, Escalation.assigned_admin_id.is_(None))
            .values(assigned_admin_id=admin_id, status="asignada")
        )
        return admin_id if tomada.rowcount else None


async def al_escalar(conversation_id: uuid.UUID, reason: str = "", **_: Any) -> None:
    """Handler de `escalation.triggered`: relevo al asesor y push. No propaga errores."""
    try:
        admin_id = await asignar_asesor(conversation_id)
        if admin_id is None:
            return
        tenant_id = get_current_tenant_id()
        from core.tasks.push_tasks import send_push_batch

        send_push_batch.delay(
            str(tenant_id),
            [str(admin_id)],
            TITULO_RELEVO,
            CUERPO_RELEVO,
            {"type": "core.escalation", "conversationId": str(conversation_id), "reason": reason},
        )
    except Exception:
        log.warning("relevo_asesor_fallo", conversation_id=str(conversation_id), exc_info=True)
