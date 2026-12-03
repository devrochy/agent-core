"""Panel: préstamos, pagos, abonos, cuotas, gastos y notas contra la caja (HU-COB-06).

Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid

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


async def _saldo_caja(app_client, esc, h) -> float:
    r = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/cash", headers=h)
    assert r.status_code == 200, r.text
    return r.json()["saldo_actual"]


async def _nuevo(app_client, slug: str):
    esc = await _escenario(app_client, slug)
    await _fijar_permisos(esc, set(TODOS))
    return esc, await _owner(app_client, esc)


async def test_prestamo_pago_y_abono_mueven_la_caja_y_el_saldo(app_client) -> None:
    esc, h = await _nuevo(app_client, "adm-prest")
    base = await _saldo_caja(app_client, esc, h)

    r = await app_client.post(
        f"{ADMIN}/clients/{esc.cliente_id}/loans",
        json={"valor": 100000, "num_cuotas": 4, "tipo_interes": 20, "dias_entre_cuotas": 1},
        headers=h,
    )
    assert r.status_code == 201, r.text
    prestamo = r.json()
    assert prestamo["saldo"] == 120000 and len(prestamo["cuotas"]) == 4
    assert {c["valor"] for c in prestamo["cuotas"]} == {30000}
    assert await _saldo_caja(app_client, esc, h) == base - 100000  # el desembolso sale de la caja

    cuota = prestamo["cuotas"][0]["id"]
    pago = await app_client.post(
        f"{ADMIN}/loans/{prestamo['id']}/payments", json={"valor": 30000, "cuota_id": cuota}, headers=h
    )
    assert pago.status_code == 204, pago.text
    abono = await app_client.post(f"{ADMIN}/loans/{prestamo['id']}/credits", json={"valor": 10000}, headers=h)
    assert abono.status_code == 204, abono.text
    assert await _saldo_caja(app_client, esc, h) == base - 100000 + 40000

    ficha = await app_client.get(f"{ADMIN}/clients/{esc.cliente_id}", headers=h)
    assert ficha.status_code == 200, ficha.text
    vigente = next(p for p in ficha.json()["prestamos"] if p["id"] == prestamo["id"])
    assert vigente["saldo"] == 80000
    assert next(c for c in vigente["cuotas"] if c["id"] == cuota)["estatus"] == "pagada"


@pytest.mark.parametrize(
    "cuerpo",
    [{"valor": 0}, {"valor": -1}, {"valor": 1000, "num_cuotas": 0}, {"valor": 1000, "tipo_interes": -1}, {"valor": 1000, "dias_entre_cuotas": 0}],
)
async def test_prestamo_invalido_se_rechaza_sin_tocar_la_caja(app_client, cuerpo) -> None:
    esc, h = await _nuevo(app_client, "adm-prest-mal")
    base = await _saldo_caja(app_client, esc, h)
    r = await app_client.post(f"{ADMIN}/clients/{esc.cliente_id}/loans", json=cuerpo, headers=h)
    assert r.status_code in (400, 422), r.text
    assert await _saldo_caja(app_client, esc, h) == base


async def test_pago_y_abono_validan_valor_cuota_y_prestamo(app_client) -> None:
    esc, h = await _nuevo(app_client, "adm-pago-mal")
    base = await _saldo_caja(app_client, esc, h)
    loan = esc.prestamo_id
    for ruta in ("payments", "credits"):
        r = await app_client.post(f"{ADMIN}/loans/{loan}/{ruta}", json={"valor": 0}, headers=h)
        assert r.status_code == 400, r.text
        r = await app_client.post(f"{ADMIN}/loans/{uuid.uuid4()}/{ruta}", json={"valor": 10}, headers=h)
        assert r.status_code == 404, r.text
    ajena = await app_client.post(
        f"{ADMIN}/loans/{loan}/payments", json={"valor": 10, "cuota_id": str(uuid.uuid4())}, headers=h
    )
    assert ajena.status_code == 400, ajena.text
    assert await _saldo_caja(app_client, esc, h) == base


async def test_editar_y_eliminar_cuota_y_abono_dejan_traza(app_client) -> None:
    esc, h = await _nuevo(app_client, "adm-cuota")
    prestamo = (
        await app_client.post(f"{ADMIN}/clients/{esc.cliente_id}/loans", json={"valor": 60000, "num_cuotas": 2}, headers=h)
    ).json()
    c1, c2 = (c["id"] for c in prestamo["cuotas"])

    mal = await app_client.put(f"{ADMIN}/installments/{c1}", json={"valor": 0, "vence": "2030-01-01"}, headers=h)
    assert mal.status_code == 400, mal.text
    ok = await app_client.put(
        f"{ADMIN}/installments/{c1}", json={"valor": 35000, "vence": "2030-01-01", "estatus": "rarisimo"}, headers=h
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["valor"] == 35000 and ok.json()["estatus"] == "pendiente"  # estatus desconocido → pendiente

    assert (await app_client.delete(f"{ADMIN}/installments/{c2}", headers=h)).status_code == 204
    assert (await app_client.delete(f"{ADMIN}/installments/{c2}", headers=h)).status_code == 404

    await app_client.post(f"{ADMIN}/loans/{prestamo['id']}/credits", json={"valor": 5000}, headers=h)
    audit = await app_client.get(f"{ADMIN}/audit", headers=h)
    assert audit.status_code == 200, audit.text
    texto = audit.text
    assert "cuota" in texto and "abono" in texto


async def test_gasto_nace_sin_aprobar_y_aprobar_descuenta_una_sola_vez(app_client) -> None:
    esc, h = await _nuevo(app_client, "adm-gasto")
    base = await _saldo_caja(app_client, esc, h)

    for malo in ({"descripcion": "  ", "valor": 10}, {"descripcion": "gasolina", "valor": 0}):
        r = await app_client.post(f"{ADMIN}/expenses", json={"cartera_id": str(esc.cartera_id), **malo}, headers=h)
        assert r.status_code == 400, r.text
    r = await app_client.post(
        f"{ADMIN}/expenses", json={"cartera_id": str(uuid.uuid4()), "descripcion": "x", "valor": 10}, headers=h
    )
    assert r.status_code == 400, r.text

    r = await app_client.post(
        f"{ADMIN}/expenses", json={"cartera_id": str(esc.cartera_id), "descripcion": "gasolina", "valor": 8000}, headers=h
    )
    assert r.status_code == 201 and r.json()["aprobado"] is False, r.text
    gid = r.json()["id"]
    assert await _saldo_caja(app_client, esc, h) == base  # sin aprobar no toca la caja

    edit = await app_client.put(f"{ADMIN}/expenses/{gid}", json={"descripcion": "gasolina moto", "valor": 9000}, headers=h)
    assert edit.status_code == 200 and edit.json()["valor"] == 9000, edit.text

    assert (await app_client.post(f"{ADMIN}/expenses/{gid}/approve", headers=h)).status_code == 204
    assert (await app_client.post(f"{ADMIN}/expenses/{gid}/approve", headers=h)).status_code == 204  # idempotente
    assert await _saldo_caja(app_client, esc, h) == base - 9000

    bloqueado = await app_client.put(f"{ADMIN}/expenses/{gid}", json={"descripcion": "otra", "valor": 1}, headers=h)
    assert bloqueado.status_code == 400, bloqueado.text  # aprobado: no se edita
    assert (await app_client.post(f"{ADMIN}/expenses/{uuid.uuid4()}/approve", headers=h)).status_code == 404


async def test_notas_de_cartera(app_client) -> None:
    esc, h = await _nuevo(app_client, "adm-notas")
    url = f"{ADMIN}/portfolios/{esc.cartera_id}/notes"
    assert (await app_client.post(url, json={"nota": "   "}, headers=h)).status_code == 400
    creada = await app_client.post(url, json={"nota": " cobrar temprano "}, headers=h)
    assert creada.status_code == 201 and creada.json()["nota"] == "cobrar temprano", creada.text

    assert any(n["id"] == creada.json()["id"] for n in (await app_client.get(url, headers=h)).json())
    assert (await app_client.delete(f"{ADMIN}/notes/{creada.json()['id']}", headers=h)).status_code == 204
    assert all(n["id"] != creada.json()["id"] for n in (await app_client.get(url, headers=h)).json())
    assert (await app_client.delete(f"{ADMIN}/notes/{creada.json()['id']}", headers=h)).status_code == 404


async def test_lecturas_del_tablero_responden_con_datos(app_client) -> None:
    _esc, h = await _nuevo(app_client, "adm-tablero")
    for ruta in ("summary", "monitoring", "reports", "promises", "client-changes", "audit"):
        r = await app_client.get(f"{ADMIN}/{ruta}", headers=h)
        assert r.status_code == 200, f"{ruta}: {r.text}"
