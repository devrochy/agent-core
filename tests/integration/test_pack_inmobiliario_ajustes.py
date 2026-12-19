"""HU-INMO-24 · mora e incremento anual del canon, contra la BD real.

Gherkin de la HU:
- Mora: un cargo vencido (`subscription.past_due`) deja el contrato en mora, avisa al asesor y, si está configurado, al propietario.
- Incremento de vivienda: con 12 meses al mismo canon y el IPC cargado se propone un canon ≤ tope y no se aplica sin aprobación
  ni aviso escrito.
- Comercial: se aplica su regla pactada sin el tope de vivienda.
Más: idempotencia, aislamiento entre negocios y el valor programado en la suscripción.
"""

from __future__ import annotations

import os
import uuid
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select, update
from test_pack_inmobiliario_contratos import (
    HOY,
    _borrador,
    _cargo,
    _cliente,
    _entregar,
    _inmueble,
    _negocio,
    _payload,
    _suscripcion,
    _vigente,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

HACE_UN_ANIO = (HOY - timedelta(days=370)).date()


async def _config(tid: uuid.UUID, **valores: Any) -> None:
    from core.plugin_manager import plugin_manager
    from core.shared.tenant import tenant_scope

    # La FK de plugin_configs pide la fila en `plugins`: no depender de que otro test la haya creado.
    await plugin_manager.sync_registry()
    async with tenant_scope(tid):
        await plugin_manager.save_config("pack_inmobiliario", valores)


def _ipc(pct: float, *, anios: int = 3) -> dict[str, float]:
    """El IPC de los últimos años: cualquiera que sea la fecha efectiva, el del año anterior está cargado."""
    return {str(HOY.year - i): pct for i in range(-1, anios)}


async def _vencido(tid: uuid.UUID, v: Any, cliente: uuid.UUID) -> tuple[uuid.UUID, dict[str, Any]]:
    cargo, periodo, monto = await _cargo(tid, v.suscripcion_id)
    return cargo, _payload(v.suscripcion_id, cliente, cargo, periodo, monto)


async def _admin_del_negocio(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            return (
                await s.execute(select(TenantUser.admin_id).where(TenantUser.tenant_id == tid).limit(1))
            ).scalar_one()


async def _eventos(tid: uuid.UUID, topic: str) -> list[dict[str, Any]]:
    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            filas = (
                await s.execute(select(DomainEvent).where(DomainEvent.tenant_id == tid, DomainEvent.topic == topic))
            ).scalars()
            return [{"dedupe_key": e.dedupe_key, "payload": e.payload} for e in filas]


@pytest.fixture
def pushes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    enviados: list[tuple[Any, ...]] = []
    from core.tasks import push_tasks

    monkeypatch.setattr(push_tasks.send_push_batch, "delay", lambda *a, **k: enviados.append(a))
    return enviados


# ------------------------------------------------------------------------------------------------ mora
async def test_un_cargo_vencido_deja_el_contrato_en_mora_y_avisa_al_asesor(pushes) -> None:
    from pack_inmobiliario import cobro, contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    admin = await _admin_del_negocio(tid)
    v, inmueble, cliente = await _vigente(tid)
    await _fijar_inmueble(tid, inmueble, asesor_admin_id=admin)
    _, payload = await _vencido(tid, v, cliente)
    await _entregar(tid, cobro.al_vencer_cargo, payload)
    async with tenant_scope(tid):
        c = await contratos.obtener(v.id)
    assert c.estado_cobro == "en_mora" and c.en_mora_desde is not None
    assert len(pushes) == 1 and pushes[0][1] == [str(admin)]
    assert "A-" in pushes[0][3]  # el código del inmueble, no la dirección


async def test_past_due_repetido_no_repite_el_aviso(pushes) -> None:
    from pack_inmobiliario import cobro

    tid = await _negocio()
    admin = await _admin_del_negocio(tid)
    propietario = await _cliente(tid)
    await _config(tid, notificar_propietario_mora=True)
    v, inmueble, cliente = await _vigente(tid)
    await _fijar_inmueble(tid, inmueble, asesor_admin_id=admin, propietario_customer_id=propietario)
    _, payload = await _vencido(tid, v, cliente)
    for _ in range(3):
        await _entregar(tid, cobro.al_vencer_cargo, payload)
    assert len(pushes) == 1
    eventos = await _eventos(tid, "inmobiliario.contrato_en_mora")
    assert len(eventos) == 1 and eventos[0]["payload"]["customer_id"] == str(propietario)
    assert str(cliente) not in str(eventos[0]["payload"])  # nada del arrendatario viaja al propietario


async def test_sin_configurar_el_propietario_no_recibe_aviso(pushes) -> None:
    from pack_inmobiliario import cobro

    tid = await _negocio()
    propietario = await _cliente(tid)
    v, inmueble, cliente = await _vigente(tid)
    await _fijar_inmueble(tid, inmueble, propietario_customer_id=propietario)
    _, payload = await _vencido(tid, v, cliente)
    await _entregar(tid, cobro.al_vencer_cargo, payload)
    assert await _eventos(tid, "inmobiliario.contrato_en_mora") == []


async def test_pagar_saca_al_contrato_de_la_mora(pushes) -> None:
    from pack_inmobiliario import cobro, contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    v, _, cliente = await _vigente(tid)
    _, payload = await _vencido(tid, v, cliente)
    await _entregar(tid, cobro.al_vencer_cargo, payload)
    await _entregar(tid, cobro.al_pagarse_cargo, payload)
    async with tenant_scope(tid):
        c = await contratos.obtener(v.id)
    assert c.estado_cobro == "al_dia" and c.en_mora_desde is None


async def test_la_mora_de_un_negocio_no_avisa_ni_toca_a_otro(pushes) -> None:
    from pack_inmobiliario import cobro, contratos

    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    va, _, ca = await _vigente(a)
    vb, _, _ = await _vigente(b)
    _, payload = await _vencido(a, va, ca)
    await _entregar(b, cobro.al_vencer_cargo, payload)  # el evento de A entregado bajo el negocio B: se ignora
    async with tenant_scope(b):
        assert (await contratos.obtener(vb.id)).estado_cobro == "al_dia"
    assert pushes == [] and await _eventos(b, "inmobiliario.contrato_en_mora") == []


async def _fijar_inmueble(tid: uuid.UUID, inmueble: uuid.UUID, **campos: Any) -> None:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            await s.execute(
                update(Inmueble).where(Inmueble.tenant_id == tid, Inmueble.id == inmueble).values(**campos)
            )


# ------------------------------------------------------------------------------------------------ incremento
async def _conversacion(tid: uuid.UUID, cliente: uuid.UUID) -> None:
    from core.db.models import Conversation
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as s:
            s.add(Conversation(tenant_id=tid, customer_id=cliente, channel="whatsapp"))


async def _vivienda(tid: uuid.UUID, *, con_canal: bool = True, **kw: Any):
    """Un contrato de vivienda de hace más de un año; el arrendatario tiene conversación de WhatsApp (canal del aviso)."""
    cliente = await _cliente(tid)
    if con_canal:
        await _conversacion(tid, cliente)
    return await _vigente(
        tid, cliente, fecha_inicio=HACE_UN_ANIO, fecha_fin=(HOY + timedelta(days=700)).date(), **kw
    )


async def _proponer(tid: uuid.UUID, hoy: date | None = None) -> int:
    from pack_inmobiliario import ajustes

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await ajustes.proponer(hoy)


async def _ajustes(tid: uuid.UUID, contrato: uuid.UUID | None = None):
    from pack_inmobiliario import ajustes

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return (await ajustes.listar(contrato_id=contrato))[0]


async def test_vivienda_propone_dentro_del_tope_y_no_aplica_sin_aprobacion() -> None:
    from pack_inmobiliario import ajustes, contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.2))
    v, _, _ = await _vivienda(tid)
    assert await _proponer(tid) == 1
    (a,) = await _ajustes(tid, v.id)
    assert a.estado == "propuesto" and a.canon_anterior == Decimal("1500000.00")
    assert a.canon_nuevo <= Decimal("1500000") * Decimal("1.052") and a.canon_nuevo == a.tope_calculado
    # El cron completo no avisa ni aplica lo que nadie aprobó.
    async with tenant_scope(tid):
        resumen = await ajustes.procesar()
        assert (resumen.notificados, resumen.aplicados) == (0, 0)
        assert (await contratos.obtener(v.id)).canon == Decimal("1500000.00")
    assert await _eventos(tid, "inmobiliario.canon_ajuste_notificado") == []


async def test_proponer_dos_veces_no_duplica() -> None:
    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.2))
    v, _, _ = await _vivienda(tid)
    assert await _proponer(tid) == 1 and await _proponer(tid) == 0
    assert len(await _ajustes(tid, v.id)) == 1


async def test_sin_ipc_cargado_no_se_propone() -> None:
    tid = await _negocio()
    v, _, _ = await _vivienda(tid)
    assert await _proponer(tid) == 0 and await _ajustes(tid, v.id) == []


async def test_antes_del_aniversario_no_se_propone() -> None:
    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.2))
    v, _, _ = await _vigente(tid, fecha_inicio=HOY.date(), fecha_fin=(HOY + timedelta(days=700)).date())
    assert await _proponer(tid) == 0 and await _ajustes(tid, v.id) == []


async def test_flujo_completo_aprobar_notificar_y_aplicar() -> None:
    from pack_inmobiliario import ajustes, contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    admin = await _admin_del_negocio(tid)
    await _config(tid, ipc_por_anio=_ipc(5.0), aviso_incremento_dias=5)
    v, _, cliente = await _vivienda(tid)
    await _proponer(tid)
    (a,) = await _ajustes(tid, v.id)
    async with tenant_scope(tid):
        # Sin aprobar no se notifica.
        with pytest.raises(ajustes.AjusteError) as exc:
            await ajustes.notificar(a.id)
        assert exc.value.codigo == "ajuste_no_aprobado"
        aprobado = await ajustes.aprobar(a.id, aprobado_por=admin)
        assert aprobado.estado == "aprobado" and aprobado.aprobado_por == admin
        # Sin el aviso escrito tampoco se aplica, aunque ya haya llegado la fecha.
        with pytest.raises(ajustes.AjusteError) as exc:
            await ajustes.aplicar(a.id, a.fecha_efectiva)
        assert exc.value.codigo == "ajuste_no_notificado"
        notificado = await ajustes.notificar(a.id)
        assert notificado.estado == "notificado" and notificado.notificado_at is not None
        assert notificado.fecha_efectiva >= HOY.date() + timedelta(days=10)
        # El valor se programa al notificar (no al llegar la fecha): el cargo de esa fecha se genera días antes.
        await ajustes.programar_notificados()
        sub = await _suscripcion(tid, v.suscripcion_id)
        assert Decimal(sub.cambio_programado["valor_periodo"]) == notificado.canon_nuevo
        # Antes de la fecha efectiva no se aplica.
        with pytest.raises(ajustes.AjusteError) as exc:
            await ajustes.aplicar(a.id, notificado.fecha_efectiva - timedelta(days=1))
        assert exc.value.codigo == "ajuste_no_vence"
    (evento,) = await _eventos(tid, "inmobiliario.canon_ajuste_notificado")
    assert evento["payload"]["customer_id"] == str(cliente) and evento["dedupe_key"].endswith(str(a.id))
    async with tenant_scope(tid):
        aplicado = await ajustes.aplicar(a.id, notificado.fecha_efectiva)
        assert aplicado.estado == "aplicado"
        assert (await contratos.obtener(v.id)).canon == notificado.canon_nuevo
        # Aplicarlo otra vez no cambia nada y el ciclo siguiente no se propone hasta dentro de 12 meses.
        with pytest.raises(ajustes.AjusteError):
            await ajustes.aplicar(a.id, notificado.fecha_efectiva)
        assert await ajustes.proponer(notificado.fecha_efectiva) == 0
    sub = await _suscripcion(tid, v.suscripcion_id)
    assert Decimal(sub.cambio_programado["valor_periodo"]) == notificado.canon_nuevo
    assert sub.cambio_programado["desde"].startswith(notificado.fecha_efectiva.isoformat())


async def test_sin_aprobacion_obligatoria_el_cron_aprueba_y_notifica() -> None:
    from pack_inmobiliario import ajustes

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0), incremento_requiere_aprobacion=False)
    v, _, _ = await _vivienda(tid)
    async with tenant_scope(tid):
        resumen = await ajustes.procesar()
    assert (resumen.propuestos, resumen.aprobados, resumen.notificados) == (1, 1, 1)
    (a,) = await _ajustes(tid, v.id)
    assert a.estado == "notificado" and a.aprobado_por is None
    assert len(await _eventos(tid, "inmobiliario.canon_ajuste_notificado")) == 1


async def test_comercial_aplica_su_regla_sin_el_tope_de_vivienda() -> None:
    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    v, _, _ = await _vivienda(tid, uso="comercial", regla_incremento="fijo_pct", puntos_adicionales=Decimal("10"))
    await _proponer(tid)
    (a,) = await _ajustes(tid, v.id)
    assert a.canon_nuevo == Decimal("1650000.00") and a.tope_calculado is None


async def test_descartar_cierra_el_ciclo() -> None:
    from pack_inmobiliario import ajustes

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    v, _, _ = await _vivienda(tid)
    await _proponer(tid)
    (a,) = await _ajustes(tid, v.id)
    async with tenant_scope(tid):
        assert (await ajustes.descartar(a.id)).estado == "descartado"
        with pytest.raises(ajustes.AjusteError):
            await ajustes.aprobar(a.id, aprobado_por=None)  # solo se aprueba un propuesto
    assert await _proponer(tid) == 0  # el descarte no se vuelve a proponer cada día


async def test_un_contrato_terminado_o_borrador_no_se_ajusta() -> None:
    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    b = await _borrador(tid, await _inmueble(tid), await _cliente(tid), fecha_inicio=HACE_UN_ANIO)
    assert await _proponer(tid) == 0 and await _ajustes(tid, b.id) == []


async def test_los_ajustes_son_de_su_negocio() -> None:
    from pack_inmobiliario import ajustes

    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    await _config(a, ipc_por_anio=_ipc(5.0))
    va, _, _ = await _vivienda(a)
    await _proponer(a)
    (ajuste,) = await _ajustes(a, va.id)
    async with tenant_scope(b):
        assert (await ajustes.listar())[1] == 0
        for operacion in (ajustes.descartar(ajuste.id), ajustes.aprobar(ajuste.id, aprobado_por=None)):
            with pytest.raises(ajustes.AjusteError) as exc:
                await operacion
            assert exc.value.codigo == "ajuste_inexistente"
    assert (await _ajustes(a, va.id))[0].estado == "propuesto"


async def test_el_cron_recorre_solo_los_negocios_con_el_pack() -> None:
    from pack_inmobiliario import ajustes

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    v, _, _ = await _vivienda(tid)
    resumen = await ajustes.procesar_todos()
    assert resumen.propuestos >= 1
    assert [a.estado for a in await _ajustes(tid, v.id)] == ["propuesto"]


async def test_la_api_lista_y_aprueba_solo_en_su_negocio(app_client) -> None:
    from _api_helpers import api_headers

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    v, _, _ = await _vivienda(tid)
    await _proponer(tid)
    headers = await api_headers(app_client, tid)
    url = "/api/v1/pack/inmobiliario/contratos/ajustes"
    lista = await app_client.get(url, headers=headers)
    assert lista.status_code == 200 and lista.json()["total"] == 1
    ajuste = lista.json()["items"][0]
    assert ajuste["estado"] == "propuesto" and ajuste["contrato_id"] == str(v.id)
    ok = await app_client.post(f"{url}/{ajuste['id']}/aprobar", headers=headers)
    assert ok.status_code == 200 and ok.json()["estado"] == "aprobado" and ok.json()["aprobado_por"]
    de_nuevo = await app_client.post(f"{url}/{ajuste['id']}/aprobar", headers=headers)
    assert de_nuevo.status_code == 409
    assert (await app_client.post(f"{url}/{uuid.uuid4()}/descartar", headers=headers)).status_code == 404
    # Otro negocio no ve ni aprueba el ajuste.
    otro = await _negocio()
    h_otro = await api_headers(app_client, otro)
    assert (await app_client.get(url, headers=h_otro)).json()["total"] == 0
    assert (await app_client.post(f"{url}/{ajuste['id']}/descartar", headers=h_otro)).status_code == 404


async def test_sin_conversacion_del_arrendatario_no_se_notifica_ni_se_aplica() -> None:
    """El aviso se descartaría sin conversación: el ajuste se queda aprobado y el canon no sube sin aviso escrito."""
    from pack_inmobiliario import ajustes, contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    v, _, _ = await _vivienda(tid, con_canal=False)
    await _proponer(tid)
    (a,) = await _ajustes(tid, v.id)
    async with tenant_scope(tid):
        await ajustes.aprobar(a.id, aprobado_por=None)
        with pytest.raises(ajustes.AjusteError) as exc:
            await ajustes.notificar(a.id)
        assert exc.value.codigo == "sin_canal_de_aviso"
        resumen = await ajustes.procesar()
        assert (resumen.notificados, resumen.aplicados) == (0, 0)
        assert (await contratos.obtener(v.id)).canon == Decimal("1500000.00")
    assert (await _ajustes(tid, v.id))[0].estado == "aprobado"
    assert await _eventos(tid, "inmobiliario.canon_ajuste_notificado") == []


async def test_el_cron_salta_el_negocio_que_deshabilito_el_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import ajustes, relevo

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0))
    v, _, _ = await _vivienda(tid)

    async def _deshabilitado(_: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(relevo, "_pack_habilitado", _deshabilitado)
    await ajustes.procesar_todos()
    assert await _ajustes(tid, v.id) == []


async def test_descartar_un_ajuste_notificado_reprograma_el_canon_anterior() -> None:
    from pack_inmobiliario import ajustes, contratos

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _config(tid, ipc_por_anio=_ipc(5.0), incremento_requiere_aprobacion=False)
    v, _, _ = await _vivienda(tid)
    async with tenant_scope(tid):
        await ajustes.procesar()
    (a,) = await _ajustes(tid, v.id)
    assert a.estado == "notificado"
    assert Decimal((await _suscripcion(tid, v.suscripcion_id)).cambio_programado["valor_periodo"]) == a.canon_nuevo
    async with tenant_scope(tid):
        assert (await ajustes.descartar(a.id)).estado == "descartado"
        assert (await contratos.obtener(v.id)).canon == Decimal("1500000.00")
    sub = await _suscripcion(tid, v.suscripcion_id)
    assert Decimal(sub.cambio_programado["valor_periodo"]) == Decimal("1500000.00")


def test_el_ipc_fuera_de_rango_se_rechaza() -> None:
    from pack_inmobiliario.config import InmobiliarioConfig
    from pydantic import ValidationError

    for malo in ({"2025": 52.0}, {"2025": -1.0}, {"abcd": 5.0}):
        with pytest.raises(ValidationError):
            InmobiliarioConfig(ipc_por_anio=malo)
