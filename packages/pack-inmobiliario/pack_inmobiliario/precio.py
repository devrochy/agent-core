"""Historial de precio y aviso de baja de precio (HU-INMO-39, ADR-0156).

El historial lo escribe un trigger de la base (migración 0017): cada cambio de `precio_venta` o `canon_mensual` de un inmueble
PUBLICADO deja una fila en `pack_inmobiliario_precio_historial` (append-only; el runtime solo lee). El trigger no emite eventos: el
aviso lo decide este módulo, desde el cron `avisos_baja_precio`.

- **Baja neta.** Por inmueble y campo se compara el precio ANTES del primer cambio pendiente con el precio ACTUAL. Una subida, o
  un ajuste y su corrección, dan neto cero o positivo y no avisan; dos bajas seguidas se suman en un solo aviso.
- **Reposo.** Un cambio solo se evalúa cuando tiene `espera_baja_precio_min` (60) minutos: una corrección del mismo día dentro de ese
  lapso nunca llega a avisar (un evento del outbox no se puede retirar).
- **Una vez cada 24 h.** `precio_bajo_avisado_at` del inmueble: si el último aviso fue menos de 24 h antes de este cambio, no se
  avisa otra vez. `precio_bajo_revisado_at` es la marca de agua sobre el historial.
- **A quién.** Clientes con interés en ESE inmueble («me interesa» o «visita» en una recomendación, una visita no cancelada o una
  oportunidad abierta) que además tengan un perfil con alertas activas de la misma operación. El consentimiento y el tope semanal
  (`alertas_max_por_semana`) se miran aquí (para no emitir en vano) y el core los vuelve a exigir al enviar; quien está al tope no
  recibe nada (la baja no se arrastra: avisarla una semana después sería viejo). Un evento por cliente.
- **Qué lleva.** Título, barrio y los dos precios con formato; nunca la dirección exacta. Solo emite en horario legal de contacto (`core.horario_contacto`, HU-GTM-02).

Todo lo que viene de fuera es dato (invariante 7): el negocio sale de `tenant_scope`, jamás del payload.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import select, text

from core.db.models import AppSettings
from core.db.session import get_session
from core.horario_contacto import en_horario_de_contacto
from core.shared.logger import get_logger
from pack_inmobiliario import alertas, recomendacion
from pack_inmobiliario.config import InmobiliarioConfig, config_del_negocio
from pack_inmobiliario.models import ETAPAS_CERRADAS

log = get_logger(__name__)

EVENTO = "inmobiliario.precio_bajo"
PLANTILLA_META = "precio_bajo_para_ti"  # solo declarada: cada negocio la crea en Meta (categoría MARKETING) y la mapea
LOTE = 200
SIN_RUIDO = timedelta(hours=24)
OPERACION_DEL_CAMPO = {"precio_venta": "venta", "canon_mensual": "arriendo"}
TIPO_OPORTUNIDAD = {"precio_venta": "compra", "canon_mensual": "arriendo"}


@dataclass(frozen=True)
class Cambio:
    id: uuid.UUID
    campo: str
    anterior: Decimal | None
    nuevo: Decimal | None
    creado: datetime


def baja_neta_pct(anterior: Decimal | None, nuevo: Decimal | None) -> float:
    """Porcentaje de baja de `anterior` a `nuevo` (positivo = bajó). 0 si falta un valor o el anterior no es positivo."""
    if anterior is None or nuevo is None or anterior <= 0:
        return 0.0
    return float((anterior - nuevo) / anterior * 100)


def neto_por_campo(cambios: list[Cambio]) -> dict[str, tuple[Decimal | None, Decimal | None, Cambio]]:
    """Por campo: precio antes del primer cambio, precio actual y el último cambio. `cambios` en orden cronológico."""
    por_campo: dict[str, list[Cambio]] = defaultdict(list)
    for c in cambios:
        por_campo[c.campo].append(c)
    return {campo: (filas[0].anterior, filas[-1].nuevo, filas[-1]) for campo, filas in por_campo.items()}


def debe_avisar(anterior: Decimal | None, nuevo: Decimal | None, umbral_pct: float) -> bool:
    return baja_neta_pct(anterior, nuevo) >= umbral_pct


async def _en_horario(ahora: datetime) -> bool:
    """Horario legal de contacto del core (HU-GTM-02), en la zona del negocio. Es el único punto de horario de este módulo."""
    async with get_session() as session:
        zona = (await session.execute(select(AppSettings.timezone).where(AppSettings.tenant_id == alertas._tenant()))).scalar_one_or_none()
    return en_horario_de_contacto(ahora, zona)


async def _destinatarios(session: Any, inmueble_id: uuid.UUID, campo: str) -> list[uuid.UUID]:
    """Clientes con interés en el inmueble y alertas activas de la operación del campo que cambió."""
    tenant_id = alertas._tenant()
    filas = await session.execute(
        text(
            """
            WITH interesados AS (
                SELECT b.customer_id FROM pack_inmobiliario_recomendaciones r
                  JOIN pack_inmobiliario_busquedas b ON b.tenant_id = r.tenant_id AND b.id = r.busqueda_id
                 WHERE r.tenant_id = :tenant_id AND r.inmueble_id = :inmueble_id AND r.feedback IN ('me_interesa', 'visita')
                UNION
                SELECT v.customer_id FROM pack_inmobiliario_visitas v
                 WHERE v.tenant_id = :tenant_id AND v.inmueble_id = :inmueble_id AND v.deleted_at IS NULL
                   AND v.estado <> 'cancelada'
                UNION
                SELECT o.customer_id FROM pack_inmobiliario_oportunidades o
                 WHERE o.tenant_id = :tenant_id AND o.inmueble_id = :inmueble_id AND o.deleted_at IS NULL
                   AND o.cerrada_at IS NULL AND o.etapa <> ALL(:cerradas) AND o.tipo = :tipo
            )
            SELECT DISTINCT p.customer_id FROM pack_inmobiliario_perfiles_busqueda p
             WHERE p.tenant_id = :tenant_id AND p.alertas_activas AND p.estado = 'activo' AND p.deleted_at IS NULL
               AND p.operacion = :operacion AND p.customer_id IN (SELECT customer_id FROM interesados WHERE customer_id IS NOT NULL)
             ORDER BY 1
            """
        ),
        {
            "tenant_id": tenant_id,
            "inmueble_id": inmueble_id,
            "operacion": OPERACION_DEL_CAMPO[campo],
            "tipo": TIPO_OPORTUNIDAD[campo],
            "cerradas": list(ETAPAS_CERRADAS),
        },
    )
    return [f[0] for f in filas]


async def _avisar_inmueble(
    fila: Any, cambios: list[Cambio], config: InmobiliarioConfig, ahora: datetime
) -> int:
    """Evalúa los cambios pendientes de UN inmueble, avanza su marca y emite los avisos. Devuelve cuántos eventos emitió."""
    from core.events.outbox import emit_domain

    tenant_id = alertas._tenant()
    marca = max(c.creado for c in cambios)
    ultimo = cambios[-1]
    reciente = fila.precio_bajo_avisado_at is not None and fila.precio_bajo_avisado_at > ultimo.creado - SIN_RUIDO
    elegibles = (
        {}
        if fila.estado_comercial != "publicado" or fila.deleted_at is not None or reciente
        else {
            campo: neto
            for campo, neto in neto_por_campo(cambios).items()
            if debe_avisar(neto[0], neto[1], config.umbral_baja_precio_pct)
        }
    )
    emitidos = 0
    async with get_session() as session:
        for campo, (anterior, nuevo, cambio) in elegibles.items():
            for customer_id in await _destinatarios(session, fila.id, campo):
                if await alertas._frenos(session, customer_id, config.alertas_max_por_semana):
                    continue
                nueva = await emit_domain(
                    session,
                    tenant_id=tenant_id,
                    topic=EVENTO,
                    dedupe_key=f"{EVENTO}:{customer_id}:{cambio.id}",
                    payload={
                        "customer_id": str(customer_id),
                        "inmueble_id": str(fila.id),
                        "cambio_id": str(cambio.id),
                        "inmueble": {
                            "titulo": (fila.titulo or "").strip() or f"{fila.tipo.capitalize()} {fila.codigo}",
                            "barrio": fila.barrio or "una zona que te interesa",
                            "precio_anterior": recomendacion.moneda(anterior),
                            "precio": recomendacion.moneda(nuevo),
                        },
                    },
                )
                emitidos += int(nueva)
        await session.execute(
            text(
                "UPDATE pack_inmobiliario_inmuebles SET precio_bajo_revisado_at = :marca, "
                "precio_bajo_avisado_at = CASE WHEN :emitio THEN :ahora ELSE precio_bajo_avisado_at END "
                "WHERE tenant_id = :tenant_id AND id = :id"
            ),
            {"marca": marca, "emitio": emitidos > 0, "ahora": ahora, "tenant_id": tenant_id, "id": fila.id},
        )
    return emitidos


async def avisar_bajas(ahora: datetime | None = None) -> int:
    """Negocio actual: avisa las bajas netas de precio con reposo cumplido. Devuelve cuántos avisos emitió.

    Fuera de la ventana de contacto no hace nada: la siguiente corrida dentro del horario retoma (la marca no avanza)."""
    ahora = ahora or datetime.now(UTC)
    if not await _en_horario(ahora):
        return 0
    config = await config_del_negocio()
    corte = ahora - timedelta(minutes=config.espera_baja_precio_min)
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT h.id AS cambio_id, h.inmueble_id, h.campo, h.valor_anterior, h.valor_nuevo, h.created_at "
                    "FROM pack_inmobiliario_precio_historial h "
                    "JOIN pack_inmobiliario_inmuebles i ON i.tenant_id = h.tenant_id AND i.id = h.inmueble_id "
                    "WHERE h.tenant_id = :tenant_id AND h.created_at <= :corte "
                    "AND (i.precio_bajo_revisado_at IS NULL OR h.created_at > i.precio_bajo_revisado_at) "
                    "ORDER BY h.inmueble_id, h.created_at, h.id LIMIT :lote"
                ),
                {"tenant_id": alertas._tenant(), "corte": corte, "lote": LOTE},
            )
        ).all()
    por_inmueble: dict[uuid.UUID, list[Cambio]] = defaultdict(list)
    for f in filas:
        por_inmueble[f.inmueble_id].append(Cambio(f.cambio_id, f.campo, f.valor_anterior, f.valor_nuevo, f.created_at))
    emitidos = 0
    for inmueble_id, cambios in por_inmueble.items():
        try:
            async with get_session() as session:
                fila = (
                    await session.execute(
                        text(
                            "SELECT i.id, i.codigo, i.tipo, i.titulo, i.estado_comercial, i.deleted_at, "
                            "i.precio_bajo_avisado_at, coalesce(zb.nombre, i.barrio_texto) AS barrio "
                            "FROM pack_inmobiliario_inmuebles i "
                            "LEFT JOIN pack_inmobiliario_zonas zb ON zb.tenant_id = i.tenant_id AND zb.id = i.zona_id "
                            "WHERE i.tenant_id = :tenant_id AND i.id = :id"
                        ),
                        {"tenant_id": alertas._tenant(), "id": inmueble_id},
                    )
                ).one()
            emitidos += await _avisar_inmueble(fila, cambios, config, ahora)
        except Exception as exc:  # un inmueble que falla no corta a los demás
            log.error("inmobiliario_precio_bajo_fallo", inmueble_id=str(inmueble_id), error=type(exc).__name__)
    return emitidos


async def avisar_todos(ahora: datetime | None = None) -> int:
    return await alertas._por_negocio(lambda: avisar_bajas(ahora))


async def historial(inmueble_id: uuid.UUID, *, limite: int = 50) -> list[dict[str, Any]]:
    """La historia de precio de un inmueble, del cambio más reciente al más antiguo (para el asesor, el CMA y la vista de mercado)."""
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT id, campo, valor_anterior, valor_nuevo, cambiado_por, created_at "
                    "FROM pack_inmobiliario_precio_historial WHERE tenant_id = :tenant_id AND inmueble_id = :id "
                    "ORDER BY created_at DESC, id DESC LIMIT :limite"
                ),
                {"tenant_id": alertas._tenant(), "id": inmueble_id, "limite": limite},
            )
        ).mappings()
        return [dict(f) for f in filas]
