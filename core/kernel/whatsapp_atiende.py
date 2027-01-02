"""¿El WhatsApp del negocio contestaría ahora a un cliente nuevo? (ADR-0235, adenda 2026-12-29).

Lo pregunta quien manda a una persona a escribir por WhatsApp desde otra parte (la tienda), para no dejarla hablando sola.
Refleja, en frío y sin escribir nada, lo que frena un mensaje entrante: la suscripción, el interruptor global, la pausa del
negocio, el cupo de clientes y los créditos (`consumer`, `ingress.politicas_de_entrada` y `creditos.decidir_turno`); la
conexión activa, pública y conectada; y el agente por defecto de sus releases, con su pausa, su horario y su acción.
**Si cambia lo que frena un entrante, cambia aquí.**

No se puede prever lo que depende de la conversación: escalada, en pausa o con otro agente. Tampoco las palabras de
escalamiento, que dependen del mensaje: por eso se devuelven.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select, text

from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)


@dataclass(frozen=True)
class WhatsAppQueAtiende:
    connection_id: uuid.UUID
    numero: str  # con indicativo y solo dígitos, como lo pide wa.me
    agentes: tuple[uuid.UUID, ...]  # el de la release activa y, si es otro, el de la canary
    palabras: tuple[str, ...]  # las de escalamiento del negocio; vacío: rigen las de siempre

    def escala(self, mensaje: str) -> bool:
        """¿Ese mensaje pasaría directo a una persona, sin llegar al agente?"""
        from core.orchestrator.escalation import matches_escalation_keywords

        return matches_escalation_keywords(mensaje, list(self.palabras) or None)


# El número de cada proveedor y solo si está conectado. `degraded` no alcanza: ante la duda, no se ofrece. Una conexión
# manual de Meta no tiene número visible, y el sandbox de Twilio usa uno compartido: quedan fuera.
_CONEXIONES = text(
    """
    SELECT cc.id, cc.active_release_id, cc.canary_release_id,
           coalesce(CASE WHEN mc.status = 'connected' THEN pn.display_phone_number END,
                    CASE WHEN ws.status = 'connected' THEN ws.phone END,
                    CASE WHEN tw.status = 'connected' AND tw.modo = 'sender' THEN tw.sender_e164 END) AS numero
      FROM channel_connections cc
      LEFT JOIN meta_connections mc
             ON mc.tenant_id = cc.tenant_id AND mc.id = cc.meta_connection_id AND mc.deleted_at IS NULL
      LEFT JOIN phone_numbers pn
             ON pn.tenant_id = cc.tenant_id AND pn.connection_id = cc.meta_connection_id
            AND pn.phone_number_id = cc.external_id AND pn.deleted_at IS NULL
      LEFT JOIN waweb_sessions ws ON ws.tenant_id = cc.tenant_id AND ws.connection_id = cc.id AND ws.deleted_at IS NULL
      LEFT JOIN twilio_connections tw
             ON tw.tenant_id = cc.tenant_id AND tw.channel_connection_id = cc.id AND tw.deleted_at IS NULL
     WHERE cc.tenant_id = :t AND cc.channel = 'whatsapp' AND cc.active AND cc.deleted_at IS NULL
       AND cc.acceso = 'publico' AND cc.active_release_id IS NOT NULL
     ORDER BY cc.is_primary DESC, cc.created_at, cc.id
    """
)


async def whatsapp_que_atiende(
    tenant_id: uuid.UUID, *, accion: str, mensaje: str, ahora: datetime | None = None, estricto: bool = False
) -> list[WhatsAppQueAtiende]:
    """Las conexiones de WhatsApp cuyo agente contestaría `mensaje` ahora y puede usar `accion`; la principal primero. Dentro del
    `tenant_scope` del negocio. Un error al revisar una conexión la descarta; con `estricto` se propaga, para quien
    necesita distinguir «nadie atiende» de «no se pudo saber»."""
    if get_current_tenant_id() != tenant_id:
        raise PermissionError("whatsapp_que_atiende: fuera del tenant_scope del negocio")
    from core.db.models import AppSettings
    from core.db.session import get_session

    if not await _negocio_contesta(tenant_id):
        return []
    async with get_session() as session:
        ajustes = (
            await session.execute(
                select(AppSettings).where(AppSettings.tenant_id == tenant_id, AppSettings.deleted_at.is_(None))
            )
        ).scalar_one_or_none()
        if ajustes is not None and ajustes.bot_paused:
            return []
        conexiones = (await session.execute(_CONEXIONES, {"t": tenant_id})).all()
    escalation_cfg = dict(ajustes.escalation_config or {}) if ajustes else {}
    palabras = tuple(str(p) for p in escalation_cfg.get("keywords") or [])
    salida: list[WhatsAppQueAtiende] = []
    for conexion in conexiones:
        numero = re.sub(r"\D", "", conexion.numero or "")
        if not numero:
            continue
        try:
            agentes = await _agentes(tenant_id, conexion, accion, mensaje, escalation_cfg, ahora)
        except Exception as exc:
            if estricto:
                raise
            log.warning("whatsapp_atiende_fallo", connection_id=str(conexion.id), error=type(exc).__name__)
            continue
        if agentes:
            salida.append(WhatsAppQueAtiende(conexion.id, numero, agentes, palabras))
    return salida


async def _negocio_contesta(tenant_id: uuid.UUID) -> bool:
    from core.billing.creditos import alcanza_para_empezar
    from core.billing.enforcement import is_tenant_operational, quota_decision
    from core.db.session import get_session
    from core.shared import kill_switch

    if await kill_switch.global_activo() or not await is_tenant_operational(tenant_id):
        return False
    if not (await quota_decision(tenant_id, "clientes")).allowed:
        return False  # quien ya es cliente sí recibiría respuesta, pero no se sabe quién va a escribir
    async with get_session() as session:
        return await alcanza_para_empezar(session, tenant_id)


async def _agentes(
    tenant_id: uuid.UUID,
    conexion: Any,
    accion: str,
    mensaje: str,
    escalation_cfg: Mapping[str, Any],
    ahora: datetime | None,
) -> tuple[uuid.UUID, ...]:
    """El agente que recibiría a un cliente nuevo en cada release en uso. Vacío si alguna no podría atenderlo: no se sabe
    cuál de las dos le toca."""
    from core.db.session import get_session
    from core.kernel.release_del_turno import _agentes_pausados
    from core.releases.cargar import cargar_release

    agentes: list[uuid.UUID] = []
    async with get_session() as session:
        pausados = await _agentes_pausados(session, tenant_id)
        for release_id in dict.fromkeys((conexion.active_release_id, conexion.canary_release_id)):
            if release_id is None:
                continue
            release = await cargar_release(session, tenant_id, release_id)
            if release is None:
                return ()
            por_defecto = release.foco(None)
            agente = await _a_quien_le_toca(session, tenant_id, release, por_defecto, mensaje, ahora)
            if agente is None:
                return ()
            if agente.agent_id in pausados:
                agente = por_defecto  # como el turno: un especialista en pausa le deja el paso
            if (
                agente.agent_id is None
                or agente.agent_id in pausados
                or not _puede(release, agente, accion)
                or not _en_horario(escalation_cfg, por_defecto.schedule, ahora)  # se mira antes de elegir agente
            ):
                return ()
            agentes.append(agente.agent_id)
    return tuple(dict.fromkeys(agentes))


async def _a_quien_le_toca(
    session: Any, tenant_id: uuid.UUID, release: Any, por_defecto: Any, mensaje: str, ahora: datetime | None
) -> Any | None:
    """El agente al que el router le daría ese mensaje en una conversación nueva. `None` si el texto dispara varias
    intenciones y la pila de tareas podría dárselo a otro. Los datos del cliente, si una regla los usa, no se conocen aún."""
    from core.kernel import router

    routing = release.ruteo()
    if router.modo_efectivo(routing) != "active":
        return por_defecto
    hora = await router._hora_local(session, tenant_id, ahora) if router.necesita(routing)[1] else None
    entrada = router.Entrada(texto=mensaje, channel="whatsapp", hora_local=hora)
    agente = router.decidir(release, routing, entrada, por_defecto).agente
    intenciones = router.detectar_intenciones(release, routing, entrada)
    if len(intenciones) > 1 and release.procedimientos_kernel().maxStack > 1:
        primero = router.dueno_de(release, routing, intenciones[0], None)
        if primero is not None and primero.instance_id != agente.instance_id:
            return None
    return agente


def _puede(release: Any, agente: Any, accion: str) -> bool:
    """La versión congelada le concede la acción, con el criterio de `loop._concedida`: en sus tools o en uno de sus
    procedimientos, y sin apagarla."""
    from core.kernel.opciones.lint import acciones_de_procedimientos

    apagada = any(
        isinstance(t, Mapping) and t.get("tool") == accion and not t.get("enabled", True)
        for t in agente.content.get("tools") or []
    )
    propios = release.procedimientos_de(agente.instance_id).values()
    return not apagada and (accion in agente.tools or accion in acciones_de_procedimientos(propios))


def _en_horario(escalation_cfg: Mapping[str, Any], propio: Any, ahora: datetime | None) -> bool:
    from core.agents.horario_agente import con_horario_del_agente
    from core.kernel.horario_de_servicio import MODO_INFORMATIVO
    from core.orchestrator.escalation import within_business_hours

    if escalation_cfg.get("business_hours_mode") == MODO_INFORMATIVO:
        return True
    return within_business_hours(con_horario_del_agente(escalation_cfg, propio).get("business_hours"), ahora)


__all__ = ["WhatsAppQueAtiende", "whatsapp_que_atiende"]
