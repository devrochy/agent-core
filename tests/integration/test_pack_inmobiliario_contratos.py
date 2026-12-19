"""HU-INMO-23 · contrato de arriendo como registro y cobro del canon (ADR-0160), contra la BD real.

Gherkin de la HU:
- Registro: marcar vigente crea la suscripción de plazo fijo con `reference = contrato:<id>` y `autogestion=false`.
- Link solo para el arrendatario: `inmo_link_canon` solo considera los contratos de ESE cliente; monto y link salen del cargo.
- Un contrato vigente por inmueble.
- Pago: `subscription.charge_paid` deja el contrato al día y actualiza el espejo.
Más: aislamiento entre negocios, eventos repetidos o desordenados, sin proveedor de cobro, terminar y la supresión del titular.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import select

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

HOY = datetime.now(UTC)
URL = "/api/v1/pack/inmobiliario/contratos"


async def _negocio(*packs: str) -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("contr")
    tid, _ = await onboard_tenant(
        name=f"Contratos {slug}",
        slug=slug,
        persona={"tone": "cercano"},
        admin_email="admin@local",
        packs=list(packs or ("pack_inmobiliario", "pack_subscriptions")),
        sembrar_ejemplos=False,
    )
    return tid


async def _cliente(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            c = Customer(
                tenant_id=tid,
                channel="whatsapp",
                external_id=f"whatsapp:{uniq('n')}",
                name="Arrendatario",
                contact_phone=f"+57300{uuid.uuid4().int % 10_000_000:07d}",
            )
            session.add(c)
            await session.flush()
            return c.id


async def _inmueble(tid: uuid.UUID, operacion: str = "arriendo") -> uuid.UUID:
    from pack_inmobiliario import inventario

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await inventario.crear_inmueble(
            {
                "codigo": f"A-{uuid.uuid4().hex[:6]}",
                "operacion": operacion,
                "tipo": "apartamento",
                "canon_mensual": Decimal("1500000"),
                "precio_venta": Decimal("300000000") if operacion != "arriendo" else None,
            }
        )


async def _borrador(tid: uuid.UUID, inmueble: uuid.UUID, cliente: uuid.UUID, **kw: Any):
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    datos = {
        "inmueble_id": inmueble,
        "arrendatario_customer_id": cliente,
        "canon": Decimal("1500000"),
        "dia_pago": HOY.day,
        "fecha_inicio": HOY.date(),
        "fecha_fin": (HOY + timedelta(days=400)).date(),
        **kw,
    }
    async with tenant_scope(tid):
        return await contratos.crear_borrador(**datos)


async def _vigente(tid: uuid.UUID, cliente: uuid.UUID | None = None, **kw: Any):
    """Un contrato vigente con su cobro. Devuelve (contrato, inmueble, cliente)."""
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    cliente = cliente or await _cliente(tid)
    inmueble = await _inmueble(tid)
    b = await _borrador(tid, inmueble, cliente, **kw)
    async with tenant_scope(tid):
        v = await contratos.marcar_vigente(b.id)
    return v, inmueble, cliente


async def _suscripcion(tid: uuid.UUID, sub_id: uuid.UUID):
    from pack_subscriptions.models import Subscription

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return await s.get(Subscription, sub_id)


async def _cargo(tid: uuid.UUID, sub_id: uuid.UUID, *, con_link: bool = True):
    """Genera el cargo del período como el cron y, si se pide, le pone el link que daría la pasarela."""
    from pack_subscriptions.capability import _config
    from pack_subscriptions.jobs import generar_cargo_de

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            sub = await session.get(
                __import__("pack_subscriptions.models", fromlist=["Subscription"]).Subscription,
                sub_id,
            )
            cargo = await generar_cargo_de(
                session, tid, sub, HOY + timedelta(days=1), cap=None, config=await _config()
            )
            assert cargo is not None
            if con_link:
                cargo.referencia = f"sub-{cargo.id}"
                cargo.link_url = f"https://pagos.test/{cargo.id}"
            await session.flush()
            return cargo.id, cargo.periodo, cargo.monto


def _payload(
    sub_id: uuid.UUID,
    cliente: uuid.UUID,
    cargo: uuid.UUID,
    periodo: str,
    monto: Decimal,
    **extra: Any,
) -> dict[str, Any]:
    return {
        "charge_id": str(cargo),
        "subscription_id": str(sub_id),
        "customer_id": str(cliente),
        "periodo": periodo,
        "monto": str(monto),
        "moneda": "COP",
        "fecha_vencimiento": HOY.date().isoformat(),
        **extra,
    }


async def _entregar(tid: uuid.UUID, handler: Any, payload: dict[str, Any]) -> None:
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await handler(**payload)


async def _contrato(tid: uuid.UUID, contrato_id: uuid.UUID):
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await contratos.obtener(contrato_id), await contratos.cargos_de(contrato_id)


def _contexto(tid: uuid.UUID, cliente: uuid.UUID):
    from core.mcp.types import ToolContext

    return ToolContext(
        conversation_id=uuid.uuid4(),
        customer_id=cliente,
        idempotency_key=uniq("k"),
        channel="whatsapp",
    )


async def _link(tid: uuid.UUID, cliente: uuid.UUID, **argumentos: Any) -> dict[str, Any]:
    from pack_inmobiliario.skills import link_canon

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await link_canon(argumentos, _contexto(tid, cliente))


# ------------------------------------------------------------------------------------------------ registro
async def test_marcar_vigente_crea_la_suscripcion_de_plazo_fijo() -> None:
    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    assert (
        v.estado == "vigente"
        and v.suscripcion_id is not None
        and v.referencia == f"contrato:{v.id}"
    )
    sub = await _suscripcion(tid, v.suscripcion_id)
    assert sub.referencia_externa == f"contrato:{v.id}"
    assert (
        sub.autogestion is False
        and sub.plazo_fijo is True
        and sub.pack_duenio == "pack_inmobiliario"
    )
    assert sub.customer_id == cliente and sub.valor_periodo == Decimal("1500000.00")
    assert sub.concepto.startswith("Canon A-")


async def test_marcar_vigente_dos_veces_no_duplica_la_suscripcion() -> None:
    from pack_inmobiliario import contratos
    from pack_subscriptions.models import Subscription

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v, _, _ = await _vigente(tid)
    async with tenant_scope(tid):
        otra = await contratos.marcar_vigente(v.id)
        async with get_session() as s:
            total = len(
                (
                    await s.execute(
                        select(Subscription.id).where(
                            Subscription.referencia_externa == f"contrato:{v.id}"
                        )
                    )
                )
                .scalars()
                .all()
            )
    assert otra.suscripcion_id == v.suscripcion_id and total == 1


async def test_un_contrato_vigente_por_inmueble() -> None:
    from pack_inmobiliario import contratos
    from pack_subscriptions.models import Subscription

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    _, inmueble, _ = await _vigente(tid)
    segundo = await _borrador(tid, inmueble, await _cliente(tid))
    async with tenant_scope(tid):
        with pytest.raises(contratos.ContratoError) as exc:
            await contratos.marcar_vigente(segundo.id)
        assert exc.value.codigo == "inmueble_con_contrato_vigente"
        assert (await contratos.obtener(segundo.id)).estado == "borrador"
        async with get_session() as s:  # y no quedó una suscripción huérfana
            sub = (
                await s.execute(
                    select(Subscription.id).where(
                        Subscription.referencia_externa == f"contrato:{segundo.id}"
                    )
                )
            ).first()
    assert sub is None


async def test_un_inmueble_solo_en_venta_no_se_arrienda() -> None:
    from pack_inmobiliario import contratos

    tid = await _negocio()
    venta = await _inmueble(tid, "venta")
    with pytest.raises(contratos.ContratoError) as exc:
        await _borrador(tid, venta, await _cliente(tid))
    assert exc.value.codigo == "inmueble_no_arrendable"


async def test_sin_proveedor_de_cobro_el_contrato_sigue_en_borrador() -> None:
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio("pack_inmobiliario")
    b = await _borrador(tid, await _inmueble(tid), await _cliente(tid))
    async with tenant_scope(tid):
        with pytest.raises(contratos.ContratoError) as exc:
            await contratos.marcar_vigente(b.id)
        assert exc.value.codigo == "cobro_no_disponible"
        assert (await contratos.obtener(b.id)).estado == "borrador"


async def test_un_rechazo_determinista_del_cobro_devuelve_a_borrador() -> None:
    """Un fin anterior al primer cobro lo rechaza el proveedor: nada se creó y el contrato se puede corregir."""
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    dia = (HOY + timedelta(days=10)).day
    b = await _borrador(
        tid,
        await _inmueble(tid),
        await _cliente(tid),
        dia_pago=dia,
        fecha_inicio=HOY.date(),
        fecha_fin=HOY.date(),
    )
    async with tenant_scope(tid):
        if (
            dia == HOY.day
        ):  # el primer cobro cae el mismo día del fin: el caso no aplica este día del mes
            pytest.skip("día de pago igual al de hoy")
        with pytest.raises(contratos.ContratoError):
            await contratos.marcar_vigente(b.id)
        assert (await contratos.obtener(b.id)).estado == "borrador"


async def test_solo_el_borrador_se_edita_y_valida() -> None:
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    b = await _borrador(tid, await _inmueble(tid), await _cliente(tid))
    async with tenant_scope(tid):
        cambiado = await contratos.editar_borrador(b.id, {"canon": "1800000", "dia_pago": 10})
        assert cambiado.canon == Decimal("1800000.00") and cambiado.dia_pago == 10
        with pytest.raises(contratos.ContratoError) as malo:
            await contratos.editar_borrador(b.id, {"dia_pago": 40})
        assert malo.value.codigo == "dia_pago_invalido"
        with pytest.raises(contratos.ContratoError) as ajeno:
            await contratos.editar_borrador(b.id, {"arrendatario_customer_id": uuid.uuid4()})
        assert ajeno.value.codigo == "cliente_inexistente"
        await contratos.marcar_vigente(b.id)
        with pytest.raises(contratos.ContratoError) as vigente:
            await contratos.editar_borrador(b.id, {"canon": "1"})
        assert vigente.value.codigo == "contrato_no_editable"


# ------------------------------------------------------------------------------------------------ link del canon
async def test_el_link_del_canon_es_solo_del_arrendatario_y_sale_del_cargo() -> None:
    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    cargo, periodo, monto = await _cargo(tid, v.suscripcion_id)
    propio = await _link(tid, cliente)
    assert propio["estado"] == "link" and propio["url"] == f"https://pagos.test/{cargo}"
    assert (
        Decimal(str(propio["monto"])) == monto == Decimal("1500000.00")
        and propio["periodo"] == periodo
    )
    assert propio["url"] in propio["_safe_append"]
    # Otro cliente del MISMO negocio, incluso pidiendo el código del inmueble ajeno: nada.
    otro = await _cliente(tid)
    codigo = await _inmueble_codigo(tid, v.inmueble_id)
    ajeno = await _link(tid, otro, codigo_inmueble=codigo)
    assert ajeno["estado"] == "sin_contrato" and "url" not in ajeno


async def _inmueble_codigo(tid: uuid.UUID, inmueble: uuid.UUID) -> str:
    from pack_inmobiliario import inventario

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return (await inventario.obtener_inmueble(inmueble)).codigo


async def test_con_dos_contratos_pide_cual_y_no_elige_por_el_cliente() -> None:
    tid = await _negocio()
    cliente = await _cliente(tid)
    primero, _, _ = await _vigente(tid, cliente)
    segundo, _, _ = await _vigente(tid, cliente)
    await _cargo(tid, primero.suscripcion_id)
    await _cargo(tid, segundo.suscripcion_id)
    pregunta = await _link(tid, cliente)
    assert pregunta["estado"] == "elegir_contrato" and len(pregunta["opciones"]) == 2
    eleccion = await _link(
        tid, cliente, codigo_inmueble=await _inmueble_codigo(tid, segundo.inmueble_id)
    )
    assert eleccion["estado"] == "link" and eleccion["inmueble"] == await _inmueble_codigo(
        tid, segundo.inmueble_id
    )


async def test_sin_cargo_pendiente_o_ya_pagado_el_link_no_inventa_nada() -> None:
    from pack_inmobiliario import cobro

    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    cargo, periodo, monto = await _cargo(tid, v.suscripcion_id)
    # Pagado por el link: charge_link dice «ya pagado» y la tool responde que está al día.
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await SubscriptionCapabilityImpl().registrar_pago_externo(
            v.suscripcion_id,
            inicio=HOY,
            fin=HOY + timedelta(days=30),
            referencia=uniq("ext"),
            canal="transferencia",
            emitir_pago=True,
            # El cargo creado, no el período de `HOY`: `HOY` se calcula al importar y, si el run cruza la medianoche
            # UTC, el cargo ya es del mes siguiente y se pagaba otro período (falló así el 2026-12-18 a las 00:02 UTC).
            cargo_id=cargo,
        )
    await _entregar(
        tid, cobro.al_pagarse_cargo, _payload(v.suscripcion_id, cliente, cargo, periodo, monto)
    )
    resultado = await _link(tid, cliente)
    assert resultado["estado"] in ("al_dia", "sin_link") and "url" not in resultado


async def test_el_contrato_terminado_no_da_link() -> None:
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    async with tenant_scope(tid):
        await contratos.terminar(v.id, actor=f"admin:{uuid.uuid4()}")
    assert (await _link(tid, cliente))["estado"] == "sin_contrato"


# ------------------------------------------------------------------------------------------------ espejo de cargos
async def test_el_pago_deja_el_contrato_al_dia_y_actualiza_el_espejo() -> None:
    from pack_inmobiliario import cobro

    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    cargo, periodo, monto = await _cargo(tid, v.suscripcion_id)
    base = _payload(v.suscripcion_id, cliente, cargo, periodo, monto)

    await _entregar(tid, cobro.al_crearse_cargo, base)
    c, cargos = await _contrato(tid, v.id)
    assert c.estado_cobro == "pendiente" and [x.estado for x in cargos] == ["pendiente"]

    await _entregar(tid, cobro.al_vencer_cargo, base)
    c, cargos = await _contrato(tid, v.id)
    assert c.estado_cobro == "en_mora" and cargos[0].estado == "vencido"

    await _entregar(tid, cobro.al_pagarse_cargo, base)
    c, cargos = await _contrato(tid, v.id)
    assert (
        c.estado_cobro == "al_dia"
        and cargos[0].estado == "pagado"
        and cargos[0].pagado_at is not None
    )

    # Un evento tardío no retrocede lo pagado, y repetirlos no duplica filas.
    for handler in (cobro.al_vencer_cargo, cobro.al_crearse_cargo, cobro.al_pagarse_cargo):
        await _entregar(tid, handler, base)
    c, cargos = await _contrato(tid, v.id)
    assert c.estado_cobro == "al_dia" and len(cargos) == 1 and cargos[0].estado == "pagado"


async def test_el_pago_puede_llegar_antes_que_el_aviso_del_cargo() -> None:
    from pack_inmobiliario import cobro

    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    cargo, periodo, monto = await _cargo(tid, v.suscripcion_id)
    base = _payload(v.suscripcion_id, cliente, cargo, periodo, monto)
    await _entregar(tid, cobro.al_pagarse_cargo, base)
    await _entregar(
        tid, cobro.al_crearse_cargo, base
    )  # el aviso sale en horario legal: puede llegar después
    c, cargos = await _contrato(tid, v.id)
    assert c.estado_cobro == "al_dia" and [x.estado for x in cargos] == ["pagado"]


async def test_un_evento_de_otro_negocio_o_de_una_suscripcion_ajena_no_toca_nada() -> None:
    from pack_inmobiliario import cobro

    a, b = await _negocio(), await _negocio()
    v, _, cliente = await _vigente(a)
    cargo, periodo, monto = await _cargo(a, v.suscripcion_id)
    base = _payload(v.suscripcion_id, cliente, cargo, periodo, monto)
    # Bajo el negocio B, con la suscripción del contrato de A: ni una fila.
    await _entregar(b, cobro.al_pagarse_cargo, base)
    assert (await _contrato(a, v.id))[1] == []
    assert await _filas_de_cargos(b) == 0
    # Un cliente distinto al arrendatario (payload manipulado): se ignora.
    await _entregar(a, cobro.al_pagarse_cargo, {**base, "customer_id": str(uuid.uuid4())})
    assert (await _contrato(a, v.id))[1] == []
    # Una suscripción que no es de un contrato, o un payload roto: se ignoran sin error.
    await _entregar(a, cobro.al_pagarse_cargo, {**base, "subscription_id": str(uuid.uuid4())})
    await _entregar(a, cobro.al_pagarse_cargo, {"charge_id": "no-es-uuid"})
    assert await _filas_de_cargos(a) == 0


async def _filas_de_cargos(tid: uuid.UUID) -> int:
    from pack_inmobiliario.models import ContratoCargo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return len((await s.execute(select(ContratoCargo.id))).scalars().all())


# ------------------------------------------------------------------------------------------------ fin y supresión
async def test_terminar_cancela_el_cobro_y_el_cron_cierra_los_vencidos() -> None:
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v, _, _ = await _vigente(tid)
    async with tenant_scope(tid):
        t = await contratos.terminar(v.id, actor=f"admin:{uuid.uuid4()}")
        assert t.estado == "terminado" and t.terminado_at is not None
        with pytest.raises(contratos.ContratoError) as otra:
            await contratos.terminar(v.id, actor="admin:x")
        assert otra.value.codigo == "contrato_no_vigente"
    assert (await _suscripcion(tid, v.suscripcion_id)).estado == "cancelada"

    # Un contrato cuyo fin ya pasó y cuya suscripción terminó (fin de plazo) se cierra solo.
    w, _, _ = await _vigente(
        tid, fecha_inicio=HOY.date(), fecha_fin=HOY.date() + timedelta(days=40)
    )
    from pack_subscriptions.capability import SubscriptionCapabilityImpl

    async with tenant_scope(tid):
        await SubscriptionCapabilityImpl().cancel(
            w.suscripcion_id, reason="fin_de_plazo", actor="admin:test"
        )
        assert await contratos.cerrar_vencidos(HOY.date() + timedelta(days=60)) == 1
        assert (await contratos.obtener(w.id)).estado == "terminado"


async def test_la_supresion_conserva_los_contratos_y_retira_los_borradores() -> None:
    from pack_inmobiliario.suprimir import suprimir_titular

    tid = await _negocio()
    cliente = await _cliente(tid)
    vigente, _, _ = await _vigente(tid, cliente)
    borrador = await _borrador(tid, await _inmueble(tid), cliente)
    resumen = await suprimir_titular(tid, cliente)
    assert "pack_inmobiliario_contratos" in resumen.conservado
    assert resumen.tablas.get("pack_inmobiliario_contratos") == 1
    assert (await _contrato(tid, vigente.id))[0].estado == "vigente"
    from pack_inmobiliario import contratos

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        with pytest.raises(contratos.ContratoError):
            await contratos.obtener(borrador.id)


# ------------------------------------------------------------------------------------------------ API
async def test_api_alta_vigente_ficha_y_terminar(app_client) -> None:
    tid = await _negocio()
    cliente, inmueble = await _cliente(tid), await _inmueble(tid)
    h = await api_headers(app_client, tid)
    cuerpo = {
        "inmueble_id": str(inmueble),
        "arrendatario_customer_id": str(cliente),
        "canon": "1500000",
        "dia_pago": HOY.day,
        "fecha_inicio": HOY.date().isoformat(),
        "fecha_fin": (HOY + timedelta(days=400)).date().isoformat(),
    }
    r = await app_client.post(URL, json=cuerpo, headers=h)
    assert r.status_code == 201, r.text
    contrato = r.json()
    assert contrato["estado"] == "borrador" and contrato["estado_cobro"] == "sin_suscripcion"

    malo = await app_client.post(URL, json={**cuerpo, "dia_pago": 40}, headers=h)
    assert malo.status_code == 422

    v = await app_client.post(f"{URL}/{contrato['id']}/vigente", headers=h)
    assert v.status_code == 200, v.text
    assert (
        v.json()["estado"] == "vigente" and v.json()["referencia"] == f"contrato:{contrato['id']}"
    )

    # Otro contrato vigente sobre el mismo inmueble: 409.
    otro = (
        await app_client.post(
            URL, json={**cuerpo, "arrendatario_customer_id": str(await _cliente(tid))}, headers=h
        )
    ).json()
    choque = await app_client.post(f"{URL}/{otro['id']}/vigente", headers=h)
    assert choque.status_code == 409 and choque.json()["error"]["code"] == "inmueble_con_contrato_vigente"

    ficha = (await app_client.get(f"{URL}/{contrato['id']}", headers=h)).json()
    assert ficha["cargos"] == [] and ficha["suscripcion_id"] is not None
    lista = (await app_client.get(URL, params={"estado": "vigente"}, headers=h)).json()
    assert [i["id"] for i in lista["items"]] == [contrato["id"]]
    assert (await app_client.get(URL, params={"estado": "inventado"}, headers=h)).status_code == 422

    fin = await app_client.post(f"{URL}/{contrato['id']}/terminar", headers=h)
    assert fin.status_code == 200 and fin.json()["estado"] == "terminado"


async def test_api_otro_negocio_recibe_404(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    v, _, _ = await _vigente(a)
    h_a, h_b = await api_headers(app_client, a), await api_headers(app_client, b)
    assert (await app_client.get(f"{URL}/{v.id}", headers=h_b)).status_code == 404
    assert (await app_client.post(f"{URL}/{v.id}/terminar", headers=h_b)).status_code == 404
    assert (await app_client.get(URL, headers=h_b)).json()["total"] == 0
    # Un cliente o un inmueble de otro negocio no se pueden usar en un contrato.
    cuerpo = {
        "inmueble_id": str(await _inmueble(b)),
        "arrendatario_customer_id": str(await _cliente(a)),
        "canon": "1000000",
        "dia_pago": 5,
        "fecha_inicio": date.today().isoformat(),
    }
    assert (await app_client.post(URL, json=cuerpo, headers=h_b)).status_code == 404
    assert (await app_client.get(f"{URL}/{v.id}", headers=h_a)).status_code == 200
