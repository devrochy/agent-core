"""Alertas de coincidencias y reenganche de leads (HU-INMO-22, ADR-0156, design.md «Crons»).

Los dos son avisos de **marketing** (HU-CHAN-03, ADR-0229): el core exige consentimiento `promociones` vigente (una sola fuente:
`customer_consents`; este pack NO guarda consentimiento propio), plan con campañas, plantilla `MARKETING` aprobada y el tope
semanal por cliente (`alertas_max_por_semana`, que comparten ambos avisos). El pack solo decide a quién y cuándo emitir, y
declara los avisos (`module.AVISOS`); el envío lo hace el handler genérico de avisos de pack.

- **Alertas** (`inmobiliario.alerta_coincidencia`). El cliente las activa con `inmo_activar_alertas` (perfil `alertas_activas`).
  El cron `alertas_coincidencias` cruza cada perfil con los inmuebles publicados DESPUÉS de su marca de agua
  (`alertas_revisadas_at`) con EXACTAMENTE los filtros duros de la búsqueda (`busqueda.construir_consulta`; lo deseable no filtra).
  Emite UNA alerta por perfil y corrida. Sin consentimiento no emite nada (ni gasta cupo); al tope semanal no avanza la marca, para
  mandar la mejor coincidencia cuando haya cupo. El aviso lleva solo título, barrio y precio: nunca la dirección exacta.
- **Reenganche** (`inmobiliario.reenganche_lead`). El cron `reenganche_leads` toma las oportunidades abiertas sin actividad hace
  `dias_reenganche` o más y les escribe UNA vez por enfriamiento (`reenganche_at` posterior a `ultima_actividad_at`; la clave de
  idempotencia lleva el ciclo). No molesta a quien escribió en ese lapso. La baja del cliente (`BAJA`) la respeta el core.
- **Horario.** Los dos solo EMITEN dentro de la ventana de contacto (`horario.en_horario`: lunes a viernes 7–19, sábado 8–15, sin
  domingos ni festivos de Colombia), en la zona horaria del negocio.

Todo lo que viene de fuera es dato (invariante 7): el negocio sale de `tenant_scope`, jamás del payload.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select, text

from core.db.models import AppSettings
from core.db.session import get_session
from core.mcp.types import ToolContext
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id, tenant_scope
from pack_inmobiliario import busqueda, horario, perfil, recomendacion
from pack_inmobiliario.config import InmobiliarioConfig, config_del_negocio
from pack_inmobiliario.models import ETAPAS_CERRADAS, Oportunidad

log = get_logger(__name__)

EVENTO_ALERTA = "inmobiliario.alerta_coincidencia"
EVENTO_REENGANCHE = "inmobiliario.reenganche_lead"
LOTE = 200
CANDIDATAS_POR_PERFIL = 5
# La marca de agua queda un poco atrás de «ahora»: una publicación confirmada justo después de empezar la corrida no se pierde.
# Lo que se cruza dos veces lo frena la clave de idempotencia del outbox.
MARGEN = timedelta(minutes=2)
_COLUMNAS = f"{perfil._COLUMNAS}, customer_id, alertas_revisadas_at"


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _ahora() -> datetime:
    return datetime.now(UTC)


async def _en_horario(ahora: datetime) -> bool:
    async with get_session() as session:
        nombre = (
            await session.execute(
                select(AppSettings.timezone).where(AppSettings.tenant_id == _tenant())
            )
        ).scalar_one_or_none()
    return horario.en_horario(ahora, horario.zona_valida(nombre))


async def _frenos(session: Any, customer_id: uuid.UUID, tope: int) -> str | None:
    """Lo que impide mandarle marketing HOY a este cliente (el core lo vuelve a exigir al enviar): `sin_consentimiento` o `tope`."""
    from core.marketing import plantillas_de_marketing_recibidas, tiene_consentimiento

    tenant_id = _tenant()
    if not await tiene_consentimiento(session, tenant_id, customer_id):
        return "sin_consentimiento"
    if await plantillas_de_marketing_recibidas(session, tenant_id, customer_id) >= tope:
        return "tope"
    return None


# ---------------------------------------------------------------------------------------------- activar (tool del cliente)
async def activar(
    context: ToolContext, config: InmobiliarioConfig, *, activar: bool
) -> dict[str, Any]:
    """Prende o apaga las alertas del perfil activo del cliente de la conversación. Nunca crea el perfil: lo escribe `inmo_buscar`."""
    from core.marketing import tiene_consentimiento

    tenant_id = _tenant()
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "UPDATE pack_inmobiliario_perfiles_busqueda SET alertas_activas = :activar, updated_at = now(), "
                    "alertas_revisadas_at = CASE WHEN NOT :activar THEN NULL WHEN alertas_activas THEN alertas_revisadas_at "
                    "ELSE now() END WHERE tenant_id = :tenant_id AND customer_id = :customer_id AND estado = 'activo' "
                    "AND deleted_at IS NULL"
                ),
                {"activar": activar, "tenant_id": tenant_id, "customer_id": context.customer_id},
            )
        ).rowcount
        autorizado = await tiene_consentimiento(session, tenant_id, context.customer_id)
    if not filas:
        return {
            "estado": "sin_perfil",
            "mensaje": "Este cliente aún no tiene una búsqueda guardada. Ayúdalo a buscar primero; después puedes activarle las alertas.",
        }
    if not activar:
        return {"estado": "desactivadas", "confirmacion": config.texto_alertas_desactivadas}
    return {
        "estado": "activadas" if autorizado else "activadas_sin_autorizacion",
        "autorizado": autorizado,
        "confirmacion": config.texto_alertas_activadas
        if autorizado
        else config.texto_alertas_sin_autorizacion,
        "mensaje": "Dile al cliente `confirmacion` tal cual. No prometas fechas ni cantidad de avisos.",
    }


# ---------------------------------------------------------------------------------------------- alertas de coincidencias
def _punto(p: perfil.Perfil) -> busqueda.Punto | None:
    lugar = perfil.candidato_de(p)
    if lugar is None:
        return None
    return busqueda.Punto(
        lugar.lat, lugar.lng, lugar.zona_id, lugar.zona_nombre, None, lugar.fuente, lugar.nombre
    )


def _titulo(i: busqueda.Inmueble) -> str:
    return (i.titulo or "").strip() or f"{i.tipo.capitalize()} {i.codigo}"


def _precio(i: busqueda.Inmueble) -> str:
    texto = recomendacion.moneda(i.precio)
    return f"{texto} al mes" if texto and i.operacion == "arriendo" else texto


async def _cerrar_perfiles_inactivos(meses: int) -> int:
    """Barrido de retención (ADR-0156 §HU-INMO-16): un perfil sin búsquedas en `perfil_inactivo_meses` se cierra y deja de alertar."""
    async with get_session() as session:
        return int(
            (
                await session.execute(
                    text(
                        "UPDATE pack_inmobiliario_perfiles_busqueda SET estado = 'cerrado', alertas_activas = false, "
                        "updated_at = now() WHERE tenant_id = :tenant_id AND estado = 'activo' AND deleted_at IS NULL "
                        "AND ultima_busqueda_at < now() - make_interval(months => :meses)"
                    ),
                    {"tenant_id": _tenant(), "meses": meses},
                )
            ).rowcount
        )


async def _avanzar_marca(perfil_id: uuid.UUID, hasta: datetime) -> None:
    async with get_session() as session:
        await session.execute(
            text(
                "UPDATE pack_inmobiliario_perfiles_busqueda SET alertas_revisadas_at = :hasta "
                "WHERE tenant_id = :tenant_id AND id = :id"
            ),
            {"hasta": hasta, "tenant_id": _tenant(), "id": perfil_id},
        )


async def _alertar_perfil(
    fila: Any, config: InmobiliarioConfig, hasta: datetime, ya_avisados: set[uuid.UUID]
) -> bool:
    """Cruza UN perfil con lo publicado desde su marca. `True` si emitió la alerta."""
    from core.events.outbox import emit_domain

    p = perfil._desde_fila(fila)
    customer_id: uuid.UUID = fila.customer_id
    marca: datetime | None = fila.alertas_revisadas_at
    if marca is None:  # activado antes de que existiera la marca: desde ahora
        await _avanzar_marca(p.id, hasta)
        return False
    if (
        customer_id in ya_avisados
    ):  # un cliente con dos perfiles (arriendo y venta) recibe una alerta por corrida
        return False
    try:
        punto = _punto(p)
        filtros = busqueda.filtros_desde_argumentos(perfil.a_argumentos(p), config, punto)
    except (
        busqueda.FiltroInvalido
    ):  # el negocio cambió su vocabulario: ese perfil ya no se puede cruzar
        log.warning("inmobiliario_alerta_perfil_invalido", perfil_id=str(p.id))
        await _avanzar_marca(p.id, hasta)
        return False
    async with get_session() as session:
        freno = await _frenos(session, customer_id, config.alertas_max_por_semana)
    if (
        freno == "sin_consentimiento"
    ):  # nada se envía y la marca avanza: la autorización no vale hacia atrás
        await _avanzar_marca(p.id, hasta)
        return False
    if (
        freno == "tope"
    ):  # la marca se queda: cuando haya cupo sale la mejor coincidencia desde entonces
        return False
    descartados = await recomendacion.descartados(customer_id)
    resultado = await busqueda.buscar(
        filtros,
        punto,
        config,
        limite=CANDIDATAS_POR_PERFIL,
        excluir=descartados,
        publicados_desde=marca - MARGEN,
    )
    for inmueble in resultado.inmuebles:
        async with get_session() as session:
            nueva = await emit_domain(
                session,
                tenant_id=_tenant(),
                topic=EVENTO_ALERTA,
                dedupe_key=f"{EVENTO_ALERTA}:{p.id}:{inmueble.id}",
                payload={
                    "customer_id": str(customer_id),
                    "perfil_id": str(p.id),
                    "inmueble_id": str(inmueble.id),
                    "inmueble": {
                        "titulo": _titulo(inmueble),
                        "barrio": inmueble.barrio or "una zona que te interesa",
                        "precio": _precio(inmueble),
                    },
                },
            )
        if nueva:
            await _avanzar_marca(p.id, hasta)
            ya_avisados.add(customer_id)
            return True
    await _avanzar_marca(p.id, hasta)
    return False


async def enviar_alertas(ahora: datetime | None = None) -> int:
    """Negocio actual: cruza los perfiles con alertas con lo publicado desde su marca. Devuelve cuántas alertas emitió.

    Fuera de la ventana de contacto no hace nada (ni cierra perfiles): la siguiente corrida dentro del horario retoma."""
    ahora = ahora or _ahora()
    if not await _en_horario(ahora):
        return 0
    config = await config_del_negocio()
    await _cerrar_perfiles_inactivos(config.perfil_inactivo_meses)
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    f"SELECT {_COLUMNAS} FROM pack_inmobiliario_perfiles_busqueda WHERE tenant_id = :tenant_id "
                    "AND alertas_activas AND estado = 'activo' AND deleted_at IS NULL AND customer_id IS NOT NULL "
                    "ORDER BY alertas_revisadas_at NULLS FIRST LIMIT :lote"
                ),
                {"tenant_id": _tenant(), "lote": LOTE},
            )
        ).all()
    emitidas = 0
    avisados: set[uuid.UUID] = set()
    for fila in filas:
        try:
            if await _alertar_perfil(fila, config, ahora - MARGEN, avisados):
                emitidas += 1
        except Exception as exc:  # un perfil que falla no corta a los demás
            log.error("inmobiliario_alerta_fallo", perfil_id=str(fila.id), error=type(exc).__name__)
    return emitidas


# ---------------------------------------------------------------------------------------------- reenganche de leads
async def _reenganchar(
    oportunidad_id: uuid.UUID, limite: datetime, config: InmobiliarioConfig, ahora: datetime
) -> bool:
    """Reengancha UNA oportunidad y la marca, en una transacción. `False` si ya no le toca (cambió, hay frenos o el cliente escribió)."""
    from core.db.models import Conversation, Message
    from core.events.outbox import emit_domain

    tenant_id = _tenant()
    async with get_session() as session:
        o = (
            await session.execute(
                select(Oportunidad)
                .where(
                    Oportunidad.tenant_id == tenant_id,
                    Oportunidad.id == oportunidad_id,
                    Oportunidad.cerrada_at.is_(None),
                    Oportunidad.deleted_at.is_(None),
                    Oportunidad.etapa.not_in(ETAPAS_CERRADAS),
                    Oportunidad.ultima_actividad_at <= limite,
                )
                .with_for_update()
            )
        ).scalar_one_or_none()
        if o is None or (o.reenganche_at is not None and o.reenganche_at >= o.ultima_actividad_at):
            return False
        if await _frenos(session, o.customer_id, config.alertas_max_por_semana):
            return False
        escribio = (
            await session.execute(
                select(Message.id)
                .join(Conversation, Conversation.id == Message.conversation_id)
                .where(
                    Message.tenant_id == tenant_id,
                    Conversation.tenant_id == tenant_id,
                    Conversation.customer_id == o.customer_id,
                    Message.direction == "inbound",
                    Message.created_at > limite,
                )
                .limit(1)
            )
        ).first()
        if escribio is not None:  # el cliente está hablando con el negocio: no es un lead frío
            return False
        ciclo = str(int(o.ultima_actividad_at.timestamp()))
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=EVENTO_REENGANCHE,
            dedupe_key=f"{EVENTO_REENGANCHE}:{o.id}:{ciclo}",
            payload={
                "customer_id": str(o.customer_id),
                "oportunidad_id": str(o.id),
                "ciclo": ciclo,
            },
        )
        o.reenganche_at = ahora
        return True


async def reenganchar_leads(ahora: datetime | None = None) -> int:
    """Negocio actual: reengancha las oportunidades abiertas sin actividad hace `dias_reenganche` o más. Devuelve cuántas."""
    ahora = ahora or _ahora()
    if not await _en_horario(ahora):
        return 0
    tenant_id = _tenant()
    config = await config_del_negocio()
    limite = ahora - timedelta(days=config.dias_reenganche)
    async with get_session() as session:
        ids = list(
            (
                await session.execute(
                    select(Oportunidad.id)
                    .where(
                        Oportunidad.tenant_id == tenant_id,
                        Oportunidad.cerrada_at.is_(None),
                        Oportunidad.deleted_at.is_(None),
                        Oportunidad.etapa.not_in(ETAPAS_CERRADAS),
                        Oportunidad.ultima_actividad_at <= limite,
                        (Oportunidad.reenganche_at.is_(None))
                        | (Oportunidad.reenganche_at < Oportunidad.ultima_actividad_at),
                    )
                    .order_by(Oportunidad.ultima_actividad_at)
                    .limit(LOTE)
                )
            ).scalars()
        )
    enviados = 0
    for oportunidad_id in ids:
        try:
            if await _reenganchar(oportunidad_id, limite, config, ahora):
                enviados += 1
        except Exception as exc:
            log.error(
                "inmobiliario_reenganche_fallo",
                oportunidad_id=str(oportunidad_id),
                error=type(exc).__name__,
            )
    return enviados


# ---------------------------------------------------------------------------------------------- crons
async def _por_negocio(trabajo: Any) -> int:
    """Corre `trabajo()` en cada negocio con el pack habilitado; uno que falla no corta a los demás."""
    from pack_inmobiliario.cercanias import _negocios_activos
    from pack_inmobiliario.relevo import _pack_habilitado

    total = 0
    for tenant_id in await _negocios_activos():
        try:
            async with tenant_scope(tenant_id):
                if not await _pack_habilitado(tenant_id):
                    continue
                total += await trabajo()
        except Exception as exc:
            log.error(
                "inmobiliario_alertas_negocio_fallo",
                tenant_id=str(tenant_id),
                error=type(exc).__name__,
            )
    return total


async def enviar_alertas_todos(ahora: datetime | None = None) -> int:
    return await _por_negocio(lambda: enviar_alertas(ahora))


async def reenganchar_todos(ahora: datetime | None = None) -> int:
    return await _por_negocio(lambda: reenganchar_leads(ahora))
