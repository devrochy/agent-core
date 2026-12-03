"""SPEC-48, HU-COM-21 · `GET/PUT /api/v1/pack/commerce/agents/{id}/payment-forms`, contra la BD real.

SHIM DEPRECADO (ADR-0220, HU-PAG-08): el GET se deriva de los tipos de pago del negocio y la selección del agente.
- Sin tipos configurados: contra entrega activa; transferencia y pago en línea apagadas.
- El PUT traduce SOLO los interruptores a la selección del agente; editar cuentas responde 409 `payment_accounts_moved`.
- No se puede apagar todo. Las formas son del agente: otro agente no cambia; otro negocio no ve el agente (404).
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

CUENTA = {"entity": "Bancolombia", "accountType": "Ahorros", "accountNumber": "123-456789-01", "holderName": "Tienda"}


def _ruta(aid: uuid.UUID) -> str:
    return f"/api/v1/pack/commerce/agents/{aid}/payment-forms"


async def _sql(tid: uuid.UUID, sql: str, **params: Any) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        await session.execute(text(sql), params)


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _negocio_con_dos_agentes() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    from _habilidades import onboard_tenant

    from core.agents.instalaciones_agente import instalar_en_agente
    from core.shared.tenant import tenant_scope

    slug = uniq("formas")
    tid, _ = await onboard_tenant(name=f"F {slug}", slug=slug, packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium")
    agentes = []
    for _ in range(2):
        aid = uuid.uuid4()
        await _sql(
            tid,
            "insert into agents (id, tenant_id, key, kind, name) values (:a, :t, :k, 'specialist', 'Ventas')",
            a=aid, t=tid, k=f"ventas_{uuid.uuid4().hex[:8]}",
        )
        async with tenant_scope(tid):
            await instalar_en_agente(tid, aid, "pack_commerce")
        agentes.append(aid)
    return tid, agentes[0], agentes[1]


def _estado(cuerpo: dict) -> dict[str, str]:
    return {f["method"]: f["estado"] for f in cuerpo["forms"]}


async def _banco(tid: uuid.UUID) -> uuid.UUID:
    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return (await tipos_servicio.crear("transferencia", "Bancolombia", CUENTA)).id


async def test_el_shim_se_deriva_de_los_tipos_y_el_put_traduce_los_interruptores(app_client) -> None:  # type: ignore[no-untyped-def]
    tid, aid, otro = await _negocio_con_dos_agentes()
    h = await api_headers(app_client, tid)

    r = await app_client.get(_ruta(aid), headers=h)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["configurada"] is False  # solo contra entrega: nada configurado
    assert _estado(cuerpo) == {"efectivo_contraentrega": "activa", "transferencia": "apagada", "pago_en_linea": "apagada"}
    assert next(f for f in cuerpo["forms"] if f["method"] == "efectivo_contraentrega")["superpoder"] is None

    banco = await _banco(tid)  # el dueño la registra en Configuración › Pagos
    r = await app_client.get(_ruta(aid), headers=h)
    assert _estado(r.json())["transferencia"] == "activa"
    assert r.json()["transfer_accounts"][0]["accountNumber"] == CUENTA["accountNumber"]

    # Apagar transferencia desde la app vieja = el agente elige solo contra entrega.
    r = await app_client.put(_ruta(aid), headers=h, json={"forms": [{"method": "efectivo_contraentrega", "enabled": True}], "transfer_accounts": [CUENTA]})
    assert r.status_code == 200, r.text
    assert _estado(r.json())["transferencia"] == "apagada"

    # El otro agente del mismo negocio no cambió.
    assert _estado((await app_client.get(_ruta(otro), headers=h)).json())["transferencia"] == "activa"

    from pack_commerce.formas_de_pago import metodos_del_agente

    from core.payments import tipos_servicio
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        assert await metodos_del_agente(aid) == ["efectivo_contraentrega"]
        assert await metodos_del_agente(otro) == ["efectivo_contraentrega", "transferencia"]
        assert await tipos_servicio.seleccion_de(aid) is not None and banco not in await tipos_servicio.seleccion_de(aid)


async def test_el_shim_rechaza_editar_cuentas_con_409(app_client) -> None:  # type: ignore[no-untyped-def]
    tid, aid, _ = await _negocio_con_dos_agentes()
    h = await api_headers(app_client, tid)
    formas = [{"method": "efectivo_contraentrega", "enabled": True}, {"method": "transferencia", "enabled": True}]
    # Agregar una cuenta (no hay ninguna registrada): ya no se hace aquí.
    r = await app_client.put(_ruta(aid), headers=h, json={"forms": formas, "transfer_accounts": [CUENTA]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "payment_accounts_moved"
    await _banco(tid)
    # Reenviar lo mismo que leyó una app vieja no cambia nada y pasa; una cuenta distinta, no.
    r = await app_client.put(_ruta(aid), headers=h, json={"forms": formas, "transfer_accounts": [CUENTA]})
    assert r.status_code == 200, r.text
    otra = {**CUENTA, "accountNumber": "999"}
    r = await app_client.put(_ruta(aid), headers=h, json={"forms": formas, "transfer_accounts": [otra]})
    assert r.status_code == 409


async def test_validaciones(app_client) -> None:  # type: ignore[no-untyped-def]
    tid, aid, _ = await _negocio_con_dos_agentes()
    h = await api_headers(app_client, tid)
    r = await app_client.put(_ruta(aid), headers=h, json={"forms": [{"method": "efectivo_contraentrega", "enabled": False}]})
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_payment_forms"
    r = await app_client.put(
        _ruta(aid), headers=h,
        json={"forms": [{"method": "transferencia", "enabled": True}], "transfer_accounts": [{"entity": "Nequi", "accountNumber": ""}]},
    )
    assert r.status_code == 400


async def test_otro_negocio_no_ve_ni_cambia_el_agente(app_client) -> None:  # type: ignore[no-untyped-def]
    _tid, aid, _ = await _negocio_con_dos_agentes()
    tid2, _, _ = await _negocio_con_dos_agentes()
    h2 = await api_headers(app_client, tid2)
    assert (await app_client.get(_ruta(aid), headers=h2)).status_code == 404
    r = await app_client.put(_ruta(aid), headers=h2, json={"forms": [{"method": "efectivo_contraentrega", "enabled": True}]})
    assert r.status_code == 404
    assert (await app_client.get(_ruta(uuid.uuid4()), headers=h2)).status_code == 404
