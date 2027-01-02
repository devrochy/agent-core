"""Panel: editar y eliminar carteras, gestores y clientes, listar, posición y alta de dispositivo (HU-COB-06).

Rutas que la matriz de auditoría (`auditoria.md` de SPEC-57) daba por cubiertas por otras HU, pero que la
corrida de la suite completa del 2026-12-19 no encontró en ninguna prueba. Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import uniq
from test_pack_cobranza_admin_prestamos_gastos import ADMIN, _nuevo
from test_pack_cobranza_permisos_gestor import PW

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


async def _fila(esc, modelo, fila_id):
    """La fila tal como quedó en la base, aunque esté eliminada (sin borrado físico)."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            return await session.get(modelo, fila_id)


async def _ids(app_client, ruta: str, h, **params) -> set[str]:
    r = await app_client.get(f"{ADMIN}/{ruta}", headers=h, params=params)
    assert r.status_code == 200, r.text
    return {fila["id"] for fila in r.json()}


async def test_cartera_se_edita_con_validacion_y_se_elimina_sin_borrado_fisico(app_client) -> None:
    from pack_cobranza.models import Cartera

    esc, h = await _nuevo(app_client, "adm-cartera")
    r = await app_client.post(f"{ADMIN}/portfolios", json={"nombre": "Ruta Norte"}, headers=h)
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert cid in await _ids(app_client, "portfolios", h)

    for malo in ({"nombre": "  "}, {"nombre": "X", "num_cuotas": 0}, {"nombre": "X", "tipo_interes": -1},
                 {"nombre": "X", "gestor_id": str(uuid.uuid4())}):  # fmt: skip
        mal = await app_client.put(f"{ADMIN}/portfolios/{cid}", json=malo, headers=h)
        assert mal.status_code == 400, (malo, mal.text)

    ok = await app_client.put(
        f"{ADMIN}/portfolios/{cid}",
        json={"nombre": " Ruta Norte 2 ", "gestor_id": str(esc.gestor_id), "tipo_interes": 20, "num_cuotas": 10},
        headers=h,
    )
    assert ok.status_code == 200, ok.text
    cartera = ok.json()
    assert cartera["nombre"] == "Ruta Norte 2" and cartera["gestor_id"] == str(esc.gestor_id)
    assert cartera["gestor"] == "Gestor Permisos" and cartera["tipo_interes"] == 20 and cartera["num_cuotas"] == 10

    assert (await app_client.delete(f"{ADMIN}/portfolios/{cid}", headers=h)).status_code == 204
    assert (await app_client.delete(f"{ADMIN}/portfolios/{cid}", headers=h)).status_code == 404
    assert (await app_client.put(f"{ADMIN}/portfolios/{cid}", json={"nombre": "Z"}, headers=h)).status_code == 404
    assert cid not in await _ids(app_client, "portfolios", h)
    fila = await _fila(esc, Cartera, uuid.UUID(cid))
    assert fila is not None and fila.deleted_at is not None


async def test_gestor_se_lista_edita_y_elimina(app_client) -> None:
    from pack_cobranza.models import Gestor

    esc, h = await _nuevo(app_client, "adm-gestor")
    correo = f"{uniq('nuevo-gestor')}@test.local"
    r = await app_client.post(
        f"{ADMIN}/collectors", json={"nombre": "Ana", "apellido": "Ríos", "correo": correo, "password": PW}, headers=h
    )
    assert r.status_code == 201, r.text
    assert r.json()["resultado"] == "creado"
    gid = r.json()["collector"]["id"]

    lista = await app_client.get(f"{ADMIN}/collectors", headers=h)
    assert lista.status_code == 200, lista.text
    nombres = {g["id"]: g["nombre"] for g in lista.json()}
    assert nombres[gid] == "Ana Ríos" and nombres[str(esc.gestor_id)] == "Gestor Permisos"

    mal = await app_client.put(f"{ADMIN}/collectors/{gid}", json={"nombre": " "}, headers=h)
    assert mal.status_code == 400, mal.text
    ok = await app_client.put(
        f"{ADMIN}/collectors/{gid}", json={"nombre": "Ana María", "correo": " ANA.MARIA@Test.Local ", "codigo": "G-7"}, headers=h
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["nombre"] == "Ana María" and ok.json()["correo"] == "ana.maria@test.local"
    assert ok.json()["codigo"] == "G-7"

    assert (await app_client.delete(f"{ADMIN}/collectors/{gid}", headers=h)).status_code == 204
    assert (await app_client.delete(f"{ADMIN}/collectors/{gid}", headers=h)).status_code == 404
    assert (await app_client.put(f"{ADMIN}/collectors/{gid}", json={"nombre": "Z"}, headers=h)).status_code == 404
    assert gid not in await _ids(app_client, "collectors", h)
    fila = await _fila(esc, Gestor, uuid.UUID(gid))
    assert fila is not None and fila.deleted_at is not None


async def test_clientes_se_listan_por_cartera_y_busqueda_y_se_eliminan(app_client) -> None:
    from pack_cobranza.models import Cliente

    esc, h = await _nuevo(app_client, "adm-clientes")
    otra = (await app_client.post(f"{ADMIN}/portfolios", json={"nombre": "Ruta Sur"}, headers=h)).json()["id"]
    creados = {}
    for nombre, cartera, documento in (("Marta", esc.cartera_id, "CC-777"), ("Luis", esc.cartera_id, "CC-1"),
                                       ("Pedro", otra, "CC-2")):  # fmt: skip
        r = await app_client.post(
            f"{ADMIN}/clients", json={"nombre": nombre, "cartera_id": str(cartera), "numero_documento": documento}, headers=h
        )
        assert r.status_code == 201, r.text
        creados[nombre] = r.json()["id"]

    todos = await app_client.get(f"{ADMIN}/clients", headers=h)
    assert todos.status_code == 200, todos.text
    por_id = {c["id"]: c for c in todos.json()}
    assert set(creados.values()) <= set(por_id)
    assert por_id[creados["Pedro"]]["cartera"] == "Ruta Sur"
    assert await _ids(app_client, "clients", h, cartera_id=otra) == {creados["Pedro"]}
    assert await _ids(app_client, "clients", h, q="cc-777") == {creados["Marta"]}

    cid = creados["Luis"]
    assert (await app_client.delete(f"{ADMIN}/clients/{cid}", headers=h)).status_code == 204
    assert (await app_client.delete(f"{ADMIN}/clients/{cid}", headers=h)).status_code == 404
    assert cid not in await _ids(app_client, "clients", h)
    fila = await _fila(esc, Cliente, uuid.UUID(cid))
    assert fila is not None and fila.deleted_at is not None


async def test_no_se_elimina_un_cliente_ni_una_cartera_con_prestamos_sin_pagar(app_client) -> None:
    """A-01 del ciclo 2027-01-01: la deuda seguía sumando en los totales y ya no había ficha para cobrarla."""
    _, h = await _nuevo(app_client, "adm-deuda")
    cartera = (await app_client.post(f"{ADMIN}/portfolios", json={"nombre": "Ruta con deuda"}, headers=h)).json()["id"]
    alta = await app_client.post(f"{ADMIN}/clients", json={"nombre": "Deudora", "cartera_id": cartera}, headers=h)
    assert alta.status_code == 201, alta.text
    cid = alta.json()["id"]
    prestamos = []
    for _ in range(2):
        r = await app_client.post(
            f"{ADMIN}/clients/{cid}/loans",
            json={"valor": 1000, "num_cuotas": 2, "tipo_interes": 0, "dias_entre_cuotas": 1},
            headers=h,
        )
        assert r.status_code == 201, r.text
        prestamos.append(r.json())

    for ruta, codigo in ((f"clients/{cid}", "cliente_con_deuda"), (f"portfolios/{cartera}", "cartera_con_deuda")):
        no = await app_client.delete(f"{ADMIN}/{ruta}", headers=h)
        assert no.status_code == 409, no.text
        error = no.json()["error"]
        assert error["code"] == codigo and "2 préstamos sin pagar" in error["message"], error
    assert cid in await _ids(app_client, "clients", h) and cartera in await _ids(app_client, "portfolios", h)

    # Las dos salidas que da el mensaje: cobrar uno y quitar las cuotas pendientes del otro.
    for cuota in prestamos[0]["cuotas"]:
        pago = await app_client.post(
            f"{ADMIN}/loans/{prestamos[0]['id']}/payments", json={"valor": 500, "cuota_id": cuota["id"]}, headers=h
        )
        assert pago.status_code == 204, pago.text
    uno = await app_client.delete(f"{ADMIN}/clients/{cid}", headers=h)
    assert uno.status_code == 409 and "1 préstamo sin pagar" in uno.json()["error"]["message"], uno.text
    for cuota in prestamos[1]["cuotas"]:
        assert (await app_client.delete(f"{ADMIN}/installments/{cuota['id']}", headers=h)).status_code == 204

    assert (await app_client.delete(f"{ADMIN}/clients/{cid}", headers=h)).status_code == 204
    assert (await app_client.delete(f"{ADMIN}/portfolios/{cartera}", headers=h)).status_code == 204


async def test_un_prestamo_de_un_cliente_ya_eliminado_no_bloquea_la_cartera(app_client) -> None:
    """Los clientes que se eliminaron con deuda antes del arreglo no pueden dejar la cartera sin salida."""
    from datetime import UTC, datetime

    from pack_cobranza.models import Cliente

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h = await _nuevo(app_client, "adm-huerfano")
    cartera = (await app_client.post(f"{ADMIN}/portfolios", json={"nombre": "Ruta vieja"}, headers=h)).json()["id"]
    cid = (await app_client.post(f"{ADMIN}/clients", json={"nombre": "Ida", "cartera_id": cartera}, headers=h)).json()["id"]
    r = await app_client.post(f"{ADMIN}/clients/{cid}/loans", json={"valor": 1000, "num_cuotas": 1}, headers=h)
    assert r.status_code == 201, r.text
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            (await session.get(Cliente, uuid.UUID(cid))).deleted_at = datetime.now(UTC)

    assert (await app_client.delete(f"{ADMIN}/portfolios/{cartera}", headers=h)).status_code == 204


async def test_posicion_valida_coordenadas_y_cartera(app_client) -> None:
    from pack_cobranza.models import PosicionGestor
    from test_pack_cobranza_permisos_gestor import _contar

    esc, h = await _nuevo(app_client, "adm-posicion")
    ruta = f"{ADMIN}/portfolios/{esc.cartera_id}/position"
    antes = await _contar(esc, PosicionGestor, cartera_id=esc.cartera_id)
    for malo in ({"lat": 91, "lng": 0}, {"lat": 0, "lng": -181}):
        r = await app_client.post(ruta, json=malo, headers=h)
        assert r.status_code == 400, r.text
    r = await app_client.post(f"{ADMIN}/portfolios/{uuid.uuid4()}/position", json={"lat": 5.07, "lng": -75.5}, headers=h)
    assert r.status_code == 404, r.text
    assert await _contar(esc, PosicionGestor, cartera_id=esc.cartera_id) == antes

    r = await app_client.post(ruta, json={"lat": 5.07, "lng": -75.5}, headers=h)
    assert r.status_code == 204, r.text
    assert await _contar(esc, PosicionGestor, cartera_id=esc.cartera_id) == antes + 1


async def test_alta_de_dispositivo_entrega_la_clave_una_vez_y_guarda_solo_el_hash(app_client) -> None:
    from pack_cobranza.models import Device
    from sqlalchemy import select

    from core.admin.auth import verify_password
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc, h = await _nuevo(app_client, "adm-dispositivo")
    for malo in ({"gestor_id": str(uuid.uuid4())}, {"cartera_id": str(uuid.uuid4())}):
        r = await app_client.post(f"{ADMIN}/devices", json=malo, headers=h)
        assert r.status_code == 400, (malo, r.text)

    imei = uniq("IMEI")
    r = await app_client.post(
        f"{ADMIN}/devices",
        json={"gestor_id": str(esc.gestor_id), "cartera_id": str(esc.cartera_id), "imei": f" {imei} "},
        headers=h,
    )
    assert r.status_code == 201, r.text
    alta = r.json()
    assert alta["gestor"] == "Gestor Permisos" and alta["api_key"] and alta["codigo"]

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            fila = (
                await session.execute(select(Device).where(Device.tenant_id == esc.tid, Device.codigo == alta["codigo"]))
            ).scalar_one()
    assert fila.imei == imei and fila.gestor_id == esc.gestor_id and fila.cartera_id == esc.cartera_id
    assert fila.api_key_hash != alta["api_key"] and verify_password(alta["api_key"], fila.api_key_hash)


async def test_otro_negocio_no_edita_ni_elimina_carteras_gestores_ni_clientes(app_client) -> None:
    from pack_cobranza.models import Cartera, Cliente, Gestor

    a, _ = await _nuevo(app_client, "adm-aisl-a")
    _, hb = await _nuevo(app_client, "adm-aisl-b")
    intentos = [
        ("put", f"portfolios/{a.cartera_id}", {"nombre": "Robada"}),
        ("delete", f"portfolios/{a.cartera_id}", None),
        ("post", f"portfolios/{a.cartera_id}/position", {"lat": 5.0, "lng": -75.0}),
        ("put", f"collectors/{a.gestor_id}", {"nombre": "Robado"}),
        ("delete", f"collectors/{a.gestor_id}", None),
        ("delete", f"clients/{a.cliente_id}", None),
    ]
    for metodo, ruta, cuerpo in intentos:
        kw = {"json": cuerpo} if cuerpo is not None else {}
        r = await getattr(app_client, metodo)(f"{ADMIN}/{ruta}", headers=hb, **kw)
        assert r.status_code == 404, (metodo, ruta, r.text)

    assert str(a.cartera_id) not in await _ids(app_client, "portfolios", hb)
    assert str(a.gestor_id) not in await _ids(app_client, "collectors", hb)
    assert str(a.cliente_id) not in await _ids(app_client, "clients", hb)
    cartera = await _fila(a, Cartera, a.cartera_id)
    gestor = await _fila(a, Gestor, a.gestor_id)
    cliente = await _fila(a, Cliente, a.cliente_id)
    assert cartera.nombre == "Cartera P" and cartera.deleted_at is None
    assert gestor.nombre == "Gestor Permisos" and gestor.deleted_at is None
    assert cliente.deleted_at is None
