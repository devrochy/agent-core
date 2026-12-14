"""Espejo de los cargos del contrato, alimentado por los eventos de suscripciones (HU-INMO-23, ADR-0160).

`pack_subscriptions` cobra el canon y emite por el outbox `subscription.charge_created`, `subscription.charge_paid` y
`subscription.past_due`. Estos handlers, suscritos con `host.subscribe`, resuelven el contrato por `subscription_id` (UUID
lógico guardado al marcarlo vigente) y dejan el cargo en `pack_inmobiliario_contrato_cargos`. Nunca se leen tablas de
`pack_subscriptions`.

Reglas:
- El negocio sale de `get_current_tenant_id()` (el `tenant_scope` del despachador), jamás del payload. Un evento cuya
  suscripción no es de un contrato de este negocio se ignora: el bus es del proceso y el handler corre para todos los negocios.
- El payload es dato (invariante 7): ids y montos se validan y un payload malo se descarta sin propagar el error.
- Idempotente y a prueba de desorden: el cargo es único por `(tenant_id, charge_id)`; `pagado` nunca vuelve a `pendiente`
  ni a `vencido`, y un `charge_paid` que llega antes que el `charge_created` (este puede entregarse en horario legal) crea la fila.
- Mora (HU-INMO-24): al PASAR a `en_mora` (no en cada evento: `past_due` puede llegar repetido) el contrato guarda
  `en_mora_desde`, el asesor del inmueble recibe un push y, si el negocio lo configuró, el propietario recibe el aviso
  `inmobiliario.contrato_en_mora` por el outbox, en la misma transacción. Al salir de la mora se limpia `en_mora_desde`. El cobro
  al arrendatario (recordatorios, `past_due`, horario legal) sigue siendo de pack-subscriptions: este pack no le escribe.
- `estado_cobro` del contrato se recalcula desde sus cargos bajo `FOR UPDATE` del contrato, para que dos eventos
  simultáneos no se pisen: `en_mora` si hay un cargo vencido, `pendiente` si hay uno por pagar, `al_dia` si no.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.models import Contrato, ContratoCargo, Inmueble

log = get_logger(__name__)


def _uuid(valor: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(valor))
    except (ValueError, TypeError, AttributeError):
        return None


def _monto(valor: Any) -> Decimal | None:
    try:
        monto = Decimal(str(valor))
    except (InvalidOperation, ValueError):
        return None
    return monto if monto.is_finite() and monto >= 0 else None


def _fecha(valor: Any) -> date | None:
    try:
        return date.fromisoformat(str(valor)[:10]) if valor else None
    except ValueError:
        return None


EVENTO_MORA = "inmobiliario.contrato_en_mora"
TITULO_MORA = "Un canon entró en mora"
CUERPO_MORA = "El canon del inmueble {codigo} sigue sin pagarse. Revisa el contrato en el panel."


def estado_cobro_de(estados: list[str]) -> str:
    """El estado de cobro del contrato según el estado de sus cargos."""
    if "vencido" in estados:
        return "en_mora"
    if "pendiente" in estados:
        return "pendiente"
    return "al_dia"


async def _aplicar(evento: str, estado: str, payload: dict[str, Any]) -> None:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return
    suscripcion_id = _uuid(payload.get("subscription_id"))
    charge_id = _uuid(payload.get("charge_id"))
    monto = _monto(payload.get("monto"))
    periodo = str(payload.get("periodo") or "")[:40]
    cliente = _uuid(payload.get("customer_id"))
    if suscripcion_id is None or charge_id is None or monto is None or not periodo or cliente is None:
        log.warning("inmobiliario_cobro_payload_invalido", evento=evento)
        return
    moneda = str(payload.get("moneda") or "COP").strip().upper()[:3] or "COP"
    ahora = datetime.now(UTC)
    avisos_mora: tuple[uuid.UUID | None, str] | None = None
    async with get_session() as session:
        fila = (
            await session.execute(
                select(
                    Contrato.id,
                    Contrato.arrendatario_customer_id,
                    Contrato.estado_cobro,
                    Contrato.inmueble_id,
                    Contrato.moneda,
                )
                .where(
                    Contrato.tenant_id == tenant_id,
                    Contrato.suscripcion_id == suscripcion_id,
                    Contrato.deleted_at.is_(None),
                )
                .with_for_update()
            )
        ).first()
        if fila is None:
            return  # una suscripción que no es de un contrato de este negocio
        contrato_id, arrendatario, estado_antes, inmueble_id, moneda_contrato = fila
        # El cliente del evento es dato externo: si no es el arrendatario del contrato, no se actúa.
        if cliente != arrendatario:
            log.warning("inmobiliario_cobro_cliente_distinto", evento=evento)
            return
        from pack_inmobiliario.relevo import _pack_habilitado

        if not await _pack_habilitado(tenant_id):
            return
        valores = {
            "tenant_id": tenant_id,
            "contrato_id": contrato_id,
            "charge_id": charge_id,
            "periodo": periodo,
            "monto": monto,
            "moneda": moneda,
            "vencimiento": _fecha(payload.get("fecha_vencimiento")),
            "estado": estado,
            "pagado_at": ahora if estado == "pagado" else None,
        }
        nuevo = insert(ContratoCargo).values(**valores)
        actual = ContratoCargo.__table__.c
        if estado == "pagado":
            cambios: dict[str, Any] = {
                "estado": "pagado",
                "pagado_at": func.coalesce(actual.pagado_at, ahora),
                "monto": monto,
            }
        elif estado == "vencido":
            # Lo pagado no vuelve atrás.
            cambios = {"estado": case((actual.estado == "pagado", "pagado"), else_="vencido")}
        else:
            # `charge_created` repetido o tardío: solo completa lo que falte, nunca baja el estado.
            cambios = {"vencimiento": func.coalesce(actual.vencimiento, valores["vencimiento"])}
        await session.execute(
            nuevo.on_conflict_do_update(
                index_elements=["tenant_id", "charge_id"], set_={**cambios, "updated_at": ahora}
            )
        )
        cargos = (
            await session.execute(
                select(ContratoCargo.estado, ContratoCargo.vencimiento, ContratoCargo.monto).where(
                    ContratoCargo.tenant_id == tenant_id,
                    ContratoCargo.contrato_id == contrato_id,
                )
            )
        ).all()
        estado_nuevo = estado_cobro_de([c.estado for c in cargos])
        cambios_contrato: dict[str, Any] = {"estado_cobro": estado_nuevo, "updated_at": ahora}
        entra_en_mora = estado_nuevo == "en_mora" and estado_antes != "en_mora"
        if entra_en_mora:
            vencidos = [c for c in cargos if c.estado == "vencido"]
            fechas = [c.vencimiento for c in vencidos if c.vencimiento is not None]
            desde = datetime.combine(min(fechas), datetime.min.time(), UTC) if fechas else ahora
            cambios_contrato["en_mora_desde"] = desde
        elif estado_nuevo != "en_mora":
            cambios_contrato["en_mora_desde"] = None
        await session.execute(
            update(Contrato)
            .where(Contrato.tenant_id == tenant_id, Contrato.id == contrato_id)
            .values(**cambios_contrato)
        )
        if entra_en_mora:
            # En un savepoint: un fallo del aviso no puede deshacer el espejo del cargo que ya se calculó.
            try:
                async with session.begin_nested():
                    avisos_mora = await _avisos_de_mora(
                        session,
                        tenant_id=tenant_id,
                        contrato_id=contrato_id,
                        inmueble_id=inmueble_id,
                        charge_id=charge_id,
                        desde=cambios_contrato["en_mora_desde"],
                        moneda=moneda_contrato,
                    )
            except Exception as exc:
                log.error("inmobiliario_mora_aviso_fallo", error=type(exc).__name__)
    if avisos_mora is not None:
        _empujar_al_asesor(tenant_id, contrato_id, avisos_mora)


async def _avisos_de_mora(
    session: Any,
    *,
    tenant_id: uuid.UUID,
    contrato_id: uuid.UUID,
    inmueble_id: uuid.UUID,
    charge_id: uuid.UUID,
    desde: datetime,
    moneda: str,
) -> tuple[uuid.UUID | None, str] | None:
    """El contrato acaba de entrar en mora: encola el aviso al propietario (si el negocio lo pidió) y devuelve el asesor
    válido y el código del inmueble para el push, que sale DESPUÉS de confirmar la transacción."""
    from core.events.outbox import emit_domain
    from pack_inmobiliario.config import config_del_negocio
    from pack_inmobiliario.relevo import _asesor_valido

    inmueble = (
        await session.execute(
            select(Inmueble.codigo, Inmueble.asesor_admin_id, Inmueble.propietario_customer_id).where(
                Inmueble.tenant_id == tenant_id, Inmueble.id == inmueble_id
            )
        )
    ).first()
    if inmueble is None:
        return None
    codigo, asesor, propietario = inmueble
    if propietario is not None and (await config_del_negocio()).notificar_propietario_mora:
        # La clave por cargo vencido: el mismo `past_due` repetido no duplica el aviso. Ni el nombre ni los datos del
        # arrendatario viajan al propietario.
        await emit_domain(
            session,
            tenant_id=tenant_id,
            topic=EVENTO_MORA,
            dedupe_key=f"{EVENTO_MORA}:{contrato_id}:{charge_id}",
            payload={
                "customer_id": str(propietario),
                "contrato_id": str(contrato_id),
                "charge_id": str(charge_id),
                "inmueble": {"codigo": str(codigo or "")},
                "mora": {"desde": desde.date().isoformat(), "moneda": moneda},
            },
        )
    if asesor is not None and not await _asesor_valido(session, tenant_id, asesor):
        log.warning("inmobiliario_mora_asesor_invalido", contrato_id=str(contrato_id))
        asesor = None
    return asesor, str(codigo or "")


def _empujar_al_asesor(tenant_id: uuid.UUID, contrato_id: uuid.UUID, aviso: tuple[uuid.UUID | None, str]) -> None:
    """Push al asesor del inmueble. Un fallo del push no deshace el espejo (ya confirmado)."""
    asesor, codigo = aviso
    if asesor is None:
        return
    try:
        from core.tasks.push_tasks import send_push_batch

        send_push_batch.delay(
            str(tenant_id),
            [str(asesor)],
            TITULO_MORA,
            CUERPO_MORA.format(codigo=codigo),
            {"type": "pack_inmobiliario.contrato_en_mora", "contratoId": str(contrato_id)},
        )
    except Exception:
        log.warning("inmobiliario_mora_push_fallo", contrato_id=str(contrato_id), exc_info=True)


async def _seguro(evento: str, estado: str, payload: dict[str, Any]) -> None:
    """Un fallo del espejo no puede romper la entrega del evento al resto de los consumidores."""
    try:
        await _aplicar(evento, estado, payload)
    except Exception as exc:
        log.error("inmobiliario_cobro_fallo", evento=evento, error=type(exc).__name__)


async def al_crearse_cargo(**payload: Any) -> None:
    """`subscription.charge_created`: el cargo del período quedó pendiente."""
    await _seguro("subscription.charge_created", "pendiente", payload)


async def al_pagarse_cargo(**payload: Any) -> None:
    """`subscription.charge_paid`: el cargo quedó pagado y el contrato vuelve a estar al día."""
    await _seguro("subscription.charge_paid", "pagado", payload)


async def al_vencer_cargo(**payload: Any) -> None:
    """`subscription.past_due`: el cargo siguió impago pasados los días de gracia (HU-INMO-24: al entrar en mora avisa al asesor y, si se configuró, al propietario)."""
    await _seguro("subscription.past_due", "vencido", payload)
