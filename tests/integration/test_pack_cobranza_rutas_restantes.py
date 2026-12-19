"""Las últimas rutas de cobranza sin prueba: pagos del panel, login del gestor con negocio, rechazar una
invitación, perfil, apertura, evidencias del cliente y trayecto offline (HU-COB-06).

La corrida de la suite completa del 2026-12-19 con registro de rutas las encontró sin ninguna prueba que las
tocara. Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import uniq
from test_pack_cobranza_admin_prestamos_gastos import _owner
from test_pack_cobranza_permisos_gestor import (
    PW,
    TODOS,
    _contar,
    _escenario,
    _fijar_permisos,
    _pago,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BASE = "/api/pack/pack_cobranza"
ADMIN = "/api/v1/pack/cobranza"
# PNG de 1×1: el contenido real no se valida, solo el tipo y que no esté vacío.
PNG = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082"
)


async def _gestor(app_client, clave: str):
    esc = await _escenario(app_client, clave)
    await _fijar_permisos(esc, set(TODOS))
    return esc


async def test_pagos_del_panel_listan_lo_cobrado_por_el_gestor(app_client) -> None:
    a = await _gestor(app_client, "rest-pagos-a")
    b = await _gestor(app_client, "rest-pagos-b")
    r = await app_client.post(f"{a.ruta}/visitas/pago", json=_pago(a), headers=a.h())
    assert r.status_code == 201, r.text

    r = await app_client.get(f"{ADMIN}/payments", headers=await _owner(app_client, a))
    assert r.status_code == 200, r.text
    pagos = [p for p in r.json() if p["cliente"] == "Cliente P" and p["valor"] == 10000]
    assert pagos and pagos[0]["registrado_por"] == "gestor" and pagos[0]["metodo_pago"] == "efectivo"

    r = await app_client.get(f"{ADMIN}/payments", headers=await _owner(app_client, b))
    assert r.status_code == 200, r.text
    assert r.json() == []  # el pago del negocio A no aparece en el panel de B


async def test_login_del_gestor_con_negocio_explicito(app_client) -> None:
    esc = await _gestor(app_client, "rest-login")
    url = f"{BASE}/auth/gestor/login"
    cuerpo = {"tenant": esc.slug, "usuario": esc.gestor_email, "password": PW, "imei": "IMEI-REST-LOGIN"}

    assert (await app_client.post(url, json={"usuario": esc.gestor_email, "password": PW})).status_code == 400
    r = await app_client.post(url, json={**cuerpo, "tenant": uniq("no-existe")})
    assert r.status_code == 401, r.text
    r = await app_client.post(url, json={**cuerpo, "password": "otra-clave-mala"})
    assert r.status_code == 401, r.text
    # El propietario no entra por el login del gestor.
    r = await app_client.post(url, json={**cuerpo, "usuario": esc.owner_email})
    assert r.status_code == 403, r.text

    r = await app_client.post(url, json=cuerpo)
    assert r.status_code == 200, r.text
    sesion = r.json()
    assert sesion["accessToken"] and sesion["rol"] == "gestor" and sesion["tenantSlug"] == esc.slug


async def test_rechazar_una_invitacion_la_saca_de_las_pendientes(app_client) -> None:
    from test_pack_cobranza_invitaciones import _admin_colaborador, _owner_headers, _tenant_cobranza

    slug = uniq("rest-inv")
    owner = f"{slug}@test.local"
    tid, _ = await _tenant_cobranza("Inv rechazo", slug, owner)
    invitado = f"inv-{slug}@test.local"
    await _admin_colaborador(invitado)
    r = await app_client.post(
        "/api/v1/admin/invitations",
        headers=await _owner_headers(app_client, owner, tid),
        json={"email": invitado, "role": "colaborador", "pack_roles": ["pack_cobranza:gestor"]},
    )
    assert r.status_code == 204, r.text

    login = await app_client.post(f"{BASE}/auth/login", json={"usuario": invitado, "password": PW})
    assert login.status_code == 200 and login.json().get("requiereMembresia") is True, login.text
    mtok = {"Authorization": f"Bearer {login.json()['membresiaToken']}"}
    invitacion = (await app_client.get(f"{BASE}/auth/invitaciones", headers=mtok)).json()[0]
    url = f"{BASE}/auth/invitaciones/{invitacion['id']}/rechazar"

    assert (await app_client.post(url)).status_code == 401
    r = await app_client.post(url, headers=mtok)
    assert r.status_code == 200 and r.json() == {"ok": True}, r.text
    assert (await app_client.get(f"{BASE}/auth/invitaciones", headers=mtok)).json() == []
    assert (await app_client.post(url, headers=mtok)).status_code == 400  # ya no está pendiente


async def test_perfil_del_gestor_cambia_su_nombre(app_client) -> None:
    from pack_cobranza.models import Gestor
    from test_pack_cobranza_admin_carteras_gestores_clientes import _fila

    esc = await _gestor(app_client, "rest-perfil")
    url = f"{BASE}/perfil"
    assert (await app_client.patch(url, json={"nombre": "Ana"})).status_code == 401
    r = await app_client.patch(url, json={"nombre": "  "}, headers=esc.h())
    assert r.status_code == 400, r.text

    r = await app_client.patch(url, json={"nombre": " Ana ", "apellido": "Ríos"}, headers=esc.h())
    assert r.status_code == 200, r.text
    assert r.json()["nombre"] == "Ana" and r.json()["apellido"] == "Ríos" and r.json()["id"] == str(esc.gestor_id)
    gestor = await _fila(esc, Gestor, esc.gestor_id)
    assert gestor.nombre == "Ana" and gestor.apellido == "Ríos"


async def test_apertura_de_la_jornada_queda_registrada_en_su_cartera(app_client) -> None:
    from pack_cobranza.models import CarteraApertura

    a = await _gestor(app_client, "rest-apert-a")
    b = await _gestor(app_client, "rest-apert-b")
    url = f"{a.ruta}/apertura"
    antes = await _contar(a, CarteraApertura, cartera_id=a.cartera_id)

    assert (await app_client.post(url, json={})).status_code == 401
    assert (await app_client.post(url, json={}, headers=b.h())).status_code == 404
    r = await app_client.post(f"{BASE}/gestor/carteras/no-es-uuid/apertura", json={}, headers=a.h())
    assert r.status_code == 400, r.text
    assert await _contar(a, CarteraApertura, cartera_id=a.cartera_id) == antes

    r = await app_client.post(url, json={"latitud": 5.07, "longitud": -75.5}, headers=a.h())
    assert r.status_code == 201, r.text
    assert r.json()["carteraId"] == str(a.cartera_id)
    assert await _contar(a, CarteraApertura, cartera_id=a.cartera_id) == antes + 1


async def test_evidencias_del_cliente_exigen_permiso_y_guardan_solo_archivos_admitidos(app_client) -> None:
    from pack_cobranza.models import ClienteEvidencia

    esc = await _gestor(app_client, "rest-evid")
    url = f"{esc.ruta}/clientes/{esc.cliente_id}/evidencias"
    foto = {"foto_facial": ("cara.png", PNG, "image/png")}
    antes = await _contar(esc, ClienteEvidencia, cliente_id=esc.cliente_id)

    await _fijar_permisos(esc, set(TODOS) - {"actualizar_cliente"})
    r = await app_client.post(url, files=foto, headers=esc.h())
    assert r.status_code == 403 and r.json()["permiso"] == "actualizar_cliente", r.text
    await _fijar_permisos(esc, set(TODOS))
    r = await app_client.post(f"{esc.ruta}/clientes/{uuid.uuid4()}/evidencias", files=foto, headers=esc.h())
    assert r.status_code == 404, r.text
    assert await _contar(esc, ClienteEvidencia, cliente_id=esc.cliente_id) == antes

    r = await app_client.post(url, files=foto, headers=esc.h())
    assert r.status_code == 201 and r.json()["clienteId"] == str(esc.cliente_id), r.text
    assert await _contar(esc, ClienteEvidencia, cliente_id=esc.cliente_id) == antes + 1
    # Un tipo no admitido se descarta sin error: la respuesta es 201 pero no queda fila.
    r = await app_client.post(url, files={"documento_frente": ("x.txt", b"hola", "text/plain")}, headers=esc.h())
    assert r.status_code == 201, r.text
    assert await _contar(esc, ClienteEvidencia, cliente_id=esc.cliente_id) == antes + 1


async def test_trayecto_offline_trae_los_clientes_de_la_cartera(app_client) -> None:
    a = await _gestor(app_client, "rest-tray-a")
    b = await _gestor(app_client, "rest-tray-b")
    url = f"{BASE}/sync-offline/trayecto-diario"

    for params in ({"carteraId": str(a.cartera_id)}, {}):  # sin cartera usa la primera visible
        r = await app_client.get(url, params=params, headers=a.h())
        assert r.status_code == 200, r.text
        clientes = r.json()["clientes"]
        assert [c["clienteId"] for c in clientes] == [str(a.cliente_id)]
        assert clientes[0]["enTrayecto"] is True and clientes[0]["diasMora"] == 0

    assert (await app_client.get(url)).status_code == 401
    assert (await app_client.get(url, params={"carteraId": str(a.cartera_id)}, headers=b.h())).status_code == 404
    assert (await app_client.get(url, params={"carteraId": "no-es-uuid"}, headers=a.h())).status_code == 400
