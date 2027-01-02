"""Borrar o editar pagos, abonos y cuotas deja saldo, caja y estatus cuadrados (HU-COB-09).

Requiere el stack local.
"""

from __future__ import annotations

import os

import pytest
from test_pack_cobranza_permisos_gestor import PW, TODOS, Escenario, _escenario, _fijar_permisos

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/cobranza"


async def _owner(app_client, esc: Escenario) -> dict[str, str]:
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}


async def _con_prestamo(app_client, slug: str, valor=100000, cuotas=4):
    esc = await _escenario(app_client, slug)
    await _fijar_permisos(esc, set(TODOS))
    h = await _owner(app_client, esc)
    r = await app_client.post(
        f"{ADMIN}/clients/{esc.cliente_id}/loans", json={"valor": valor, "num_cuotas": cuotas}, headers=h
    )
    assert r.status_code == 201, r.text
    return esc, h, r.json()


async def _saldo(app_client, esc, h, prestamo_id) -> tuple[float, str]:
    ficha = (await app_client.get(f"{ADMIN}/clients/{esc.cliente_id}", headers=h)).json()
    p = next(x for x in ficha["prestamos"] if x["id"] == prestamo_id)
    return p["saldo"], p["estatus"]


async def _caja(app_client, esc, h) -> float:
    return (await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/cash", headers=h)).json()["saldo_actual"]


async def _id_abono(esc, prestamo_id):
    from pack_cobranza.models import Abono
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            rows = (await session.execute(select(Abono).where(Abono.prestamo_id == prestamo_id, Abono.deleted_at.is_(None)))).scalars().all()
    return rows[0].id


async def test_borrar_un_abono_devuelve_saldo_y_caja(app_client) -> None:
    import uuid

    esc, h, prestamo = await _con_prestamo(app_client, "rev-abono")
    antes_saldo, _ = await _saldo(app_client, esc, h, prestamo["id"])
    antes_caja = await _caja(app_client, esc, h)

    await app_client.post(f"{ADMIN}/loans/{prestamo['id']}/credits", json={"valor": 15000}, headers=h)
    assert (await _saldo(app_client, esc, h, prestamo["id"]))[0] == antes_saldo - 15000
    assert await _caja(app_client, esc, h) == antes_caja + 15000

    abono = await _id_abono(esc, uuid.UUID(prestamo["id"]))
    r = await app_client.delete(f"{ADMIN}/credits/{abono}", headers=h)
    assert r.status_code == 204, r.text
    assert (await _saldo(app_client, esc, h, prestamo["id"]))[0] == antes_saldo
    assert await _caja(app_client, esc, h) == antes_caja


@pytest.mark.parametrize("quien", ["panel", "gestor"])
async def test_borrar_un_abono_que_solo_anuncio_el_cliente_no_mueve_saldo_ni_caja(app_client, quien) -> None:
    """El abono que anota el asistente nunca entró a la caja ni bajó la deuda: borrarlo no deshace nada."""
    import uuid

    from pack_cobranza.models import Abono
    from pack_cobranza.recaudo import REGISTRADO_POR_ASISTENTE

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h, prestamo = await _con_prestamo(app_client, f"rev-anuncio-{quien}")
    antes = (await _saldo(app_client, esc, h, prestamo["id"]), await _caja(app_client, esc, h))
    async with tenant_scope(esc.tid), get_session() as session:
        abono = Abono(
            tenant_id=esc.tid,
            prestamo_id=uuid.UUID(prestamo["id"]),
            cliente_id=esc.cliente_id,
            valor=7000,
            registrado_por=REGISTRADO_POR_ASISTENTE,
        )
        session.add(abono)
        await session.flush()
        abono_id = abono.id

    if quien == "panel":
        r = await app_client.delete(f"{ADMIN}/credits/{abono_id}", headers=h)
        assert r.status_code == 204, r.text
    else:
        r = await app_client.request(
            "DELETE", f"{esc.ruta}/abonos/{abono_id}", json={"password": PW, "motivo": "error"}, headers=esc.h()
        )
        assert r.status_code == 200, r.text

    async with tenant_scope(esc.tid), get_session() as session:
        assert (await session.get(Abono, abono_id)).deleted_at is not None
    assert (await _saldo(app_client, esc, h, prestamo["id"]), await _caja(app_client, esc, h)) == antes


async def test_cuota_pagada_vuelve_a_pendiente_al_borrar_el_pago_del_gestor(app_client) -> None:
    esc, h, prestamo = await _con_prestamo(app_client, "rev-pago")
    cuota = prestamo["cuotas"][0]
    antes_caja = await _caja(app_client, esc, h)
    v = await app_client.post(
        f"{ADMIN}/loans/{prestamo['id']}/payments", json={"valor": cuota["valor"], "cuota_id": cuota["id"]}, headers=h
    )
    assert v.status_code == 204, v.text
    assert await _caja(app_client, esc, h) == antes_caja + cuota["valor"]

    from pack_cobranza.models import Pago
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            pago = (await session.execute(select(Pago).where(Pago.cuota_id == cuota["id"]))).scalars().one()
    r = await app_client.request(
        "DELETE", f"{esc.ruta}/pagos/{pago.id}", json={"password": PW, "motivo": "error"}, headers=esc.h()
    )
    assert r.status_code == 200, r.text

    assert await _caja(app_client, esc, h) == antes_caja
    ficha = (await app_client.get(f"{ADMIN}/clients/{esc.cliente_id}", headers=h)).json()
    p = next(x for x in ficha["prestamos"] if x["id"] == prestamo["id"])
    assert p["saldo"] == prestamo["saldo"]
    assert next(c for c in p["cuotas"] if c["id"] == cuota["id"])["estatus"] == "pendiente"


async def test_la_cuota_mueve_el_saldo_al_editarse_y_al_borrarse(app_client) -> None:
    esc, h, prestamo = await _con_prestamo(app_client, "rev-cuota")
    c1, c2 = prestamo["cuotas"][0], prestamo["cuotas"][1]
    base, _ = await _saldo(app_client, esc, h, prestamo["id"])
    caja = await _caja(app_client, esc, h)

    r = await app_client.put(
        f"{ADMIN}/installments/{c1['id']}", json={"valor": c1["valor"] + 5000, "vence": c1["vence"]}, headers=h
    )
    assert r.status_code == 200, r.text
    assert (await _saldo(app_client, esc, h, prestamo["id"]))[0] == base + 5000

    assert (await app_client.delete(f"{ADMIN}/installments/{c2['id']}", headers=h)).status_code == 204
    assert (await _saldo(app_client, esc, h, prestamo["id"]))[0] == base + 5000 - c2["valor"]
    assert await _caja(app_client, esc, h) == caja  # editar o borrar una cuota no mueve dinero


async def test_pagar_una_cuota_ya_pagada_y_borrarla_no_toca_el_saldo(app_client) -> None:
    esc, h, prestamo = await _con_prestamo(app_client, "rev-cuota-pagada")
    c1 = prestamo["cuotas"][0]
    await app_client.post(
        f"{ADMIN}/loans/{prestamo['id']}/payments", json={"valor": c1["valor"], "cuota_id": c1["id"]}, headers=h
    )
    saldo, _ = await _saldo(app_client, esc, h, prestamo["id"])
    assert (await app_client.delete(f"{ADMIN}/installments/{c1['id']}", headers=h)).status_code == 204
    assert (await _saldo(app_client, esc, h, prestamo["id"]))[0] == saldo  # ya estaba descontada por el pago


async def test_no_se_cobra_mas_que_el_saldo_y_el_prestamo_se_liquida(app_client) -> None:
    esc, h, prestamo = await _con_prestamo(app_client, "rev-exceso", valor=40000, cuotas=2)
    caja = await _caja(app_client, esc, h)

    for ruta in ("payments", "credits"):
        r = await app_client.post(f"{ADMIN}/loans/{prestamo['id']}/{ruta}", json={"valor": 99999}, headers=h)
        assert r.status_code == 400, r.text
    assert await _caja(app_client, esc, h) == caja

    ok = await app_client.post(f"{ADMIN}/loans/{prestamo['id']}/credits", json={"valor": prestamo["saldo"]}, headers=h)
    assert ok.status_code == 204, ok.text
    assert await _saldo(app_client, esc, h, prestamo["id"]) == (0, "liquidado")

    # Al borrar ese abono el préstamo vuelve a estar vigente.
    import uuid

    abono = await _id_abono(esc, uuid.UUID(prestamo["id"]))
    assert (await app_client.delete(f"{ADMIN}/credits/{abono}", headers=h)).status_code == 204
    assert await _saldo(app_client, esc, h, prestamo["id"]) == (prestamo["saldo"], "vigente")


async def test_el_gestor_en_linea_no_cobra_mas_que_el_saldo(app_client) -> None:
    esc, h, prestamo = await _con_prestamo(app_client, "rev-exceso-gestor", valor=40000, cuotas=2)
    cuerpo = {
        "prestamoId": prestamo["id"], "clienteId": str(esc.cliente_id), "resultado": "pago",
        "valor": 500000, "metodoPago": "efectivo", "tipoPago": "abono",
    }
    r = await app_client.post(f"{esc.ruta}/visitas/pago", json=cuerpo, headers=esc.h())
    assert r.status_code == 400, r.text
    assert await _saldo(app_client, esc, h, prestamo["id"]) == (prestamo["saldo"], "vigente")
