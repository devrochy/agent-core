"""Permisos de la app de campo que faltaban por cerrar (agent-core#705, D-95).

Enlace de pago, respuesta al editar un cliente, clientes eliminados, clientes que cambian de cartera e
interruptores «APK» de la cartera. Cada prueba crea su propio cliente: el del escenario lo comparten otros
archivos. Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from _api_helpers import uniq
from test_pack_cobranza_gestores_aislados import Otro, _otro
from test_pack_cobranza_permisos_gestor import (
    BASE,
    PW,
    TODOS,
    Escenario,
    _escenario,
    _fijar_permisos,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@dataclass
class Deudor:
    cliente_id: uuid.UUID
    prestamo_id: uuid.UUID
    cuota_id: uuid.UUID


async def _listos(app_client) -> tuple[Escenario, Otro]:
    esc = await _escenario(app_client, "restantes")
    o = await _otro(app_client, esc)
    await _fijar_permisos(esc, set(TODOS))
    return esc, o


async def _deudor(esc: Escenario) -> Deudor:
    from pack_cobranza.models import Cliente, Cuota, Prestamo

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    d = Deudor(uuid.uuid4(), uuid.uuid4(), uuid.uuid4())
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add(Cliente(id=d.cliente_id, tenant_id=esc.tid, cartera_id=esc.cartera_id, nombre=uniq("Deudor"), numero_documento="1234567"))
            await session.flush()
            session.add(Prestamo(
                id=d.prestamo_id, tenant_id=esc.tid, cliente_id=d.cliente_id, cartera_id=esc.cartera_id, valor=Decimal(50000),
                saldo=Decimal(50000), num_cuotas=1, dias_entre_cuotas=1, fecha_otorgado=date.today(),
            ))  # fmt: skip
            await session.flush()
            session.add(Cuota(id=d.cuota_id, tenant_id=esc.tid, prestamo_id=d.prestamo_id, numero_cuota=1, valor_esperado=Decimal(50000), fecha_vencimiento=date.today() + timedelta(days=1)))
    return d


async def _cambiar_cliente(esc: Escenario, d: Deudor, **campos: Any) -> None:
    from pack_cobranza.models import Cliente

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cliente = await session.get(Cliente, d.cliente_id)
            for campo, valor in campos.items():
                setattr(cliente, campo, valor)


def _visita(d: Deudor, **extra: Any) -> dict[str, Any]:
    return {
        "resultado": "pago", "tipoPago": "abono", "valor": 1000, "metodoPago": "efectivo",
        "prestamoId": str(d.prestamo_id), "clienteId": str(d.cliente_id), **extra,
    }  # fmt: skip


@pytest.fixture
def qr_activo(monkeypatch):
    """Cobro con QR encendido y un proveedor de pagos simulado."""
    from types import SimpleNamespace

    from pack_cobranza import pagos

    async def config() -> Any:
        return SimpleNamespace(pago_qr_activo=True)

    async def enlace(cuota: Any, _cfg: Any, **_kw: Any) -> dict[str, str]:
        return {"url": f"https://pago.test/{cuota.id}"}

    monkeypatch.setattr(pagos, "config_del_tenant", config)
    monkeypatch.setattr(pagos, "crear_link_para_cuota", enlace)


# ------------------------------------------------------------------ enlace de pago
async def test_el_enlace_de_pago_exige_registrar_pago(app_client, qr_activo) -> None:
    esc, _ = await _listos(app_client)
    d = await _deudor(esc)
    url = f"{esc.ruta}/cuotas/{d.cuota_id}/link-pago"

    await _fijar_permisos(esc, set(TODOS) - {"registrar_pago"})
    r = await app_client.post(url, headers=esc.h())
    assert r.status_code == 403 and r.json() == {"error": "sin permiso", "permiso": "registrar_pago"}, r.text
    r = await app_client.post(url, headers=esc.h(esc.token_owner))
    assert r.status_code == 201, r.text

    await _fijar_permisos(esc, {"registrar_pago"})
    r = await app_client.post(url, headers=esc.h())
    assert r.status_code == 201, r.text


# ------------------------------------------------------------------ editar un cliente
async def test_editar_cliente_sin_ver_cartera_devuelve_solo_lo_editado(app_client) -> None:
    esc, _ = await _listos(app_client)
    d = await _deudor(esc)
    url = f"{esc.ruta}/clientes/{d.cliente_id}"
    await _fijar_permisos(esc, {"actualizar_cliente"})
    identidad = {"id": str(d.cliente_id), "carteraId": str(esc.cartera_id)}

    r = await app_client.patch(url, json={}, headers=esc.h())
    assert r.status_code == 200 and r.json() == identidad, r.text
    r = await app_client.patch(url, json={"latitud": 5.07, "longitud": -75.51}, headers=esc.h())
    assert r.status_code == 200 and r.json() == {**identidad, "latitud": 5.07, "longitud": -75.51}, r.text

    await _fijar_permisos(esc, {"actualizar_cliente", "ver_cartera"})
    for token in (esc.token_gestor, esc.token_owner):
        r = await app_client.patch(url, json={}, headers=esc.h(token))
        assert r.status_code == 200 and r.json()["numeroDocumento"] == "1234567" and r.json()["numPrestamos"] == 1, r.text


# ------------------------------------------------------------------ cliente eliminado o de otra cartera
async def _en_linea(app_client, ruta: str, token: str, d: Deudor) -> dict[str, int]:
    h = {"Authorization": f"Bearer {token}"}
    prestamo = f"{ruta}/prestamos/{d.prestamo_id}"
    return {
        "estado_cuenta": (await app_client.get(f"{prestamo}/estado-cuenta", headers=h)).status_code,
        "detalle_cuota": (await app_client.get(f"{prestamo}/cuotas/{d.cuota_id}/detalle", headers=h)).status_code,
        "link": (await app_client.post(f"{ruta}/cuotas/{d.cuota_id}/link-pago", headers=h)).status_code,
        "editar_cuota": (await app_client.patch(f"{ruta}/cuotas/{d.cuota_id}", json={"password": PW}, headers=h)).status_code,
        "pago": (await app_client.post(f"{ruta}/visitas/pago", json=_visita(d), headers=h)).status_code,
        "no_pago": (await app_client.post(f"{ruta}/visitas/no-pago", json=_visita(d), headers=h)).status_code,
    }


async def _notificados(app_client, token: str) -> set[str]:
    r = await app_client.get(f"{BASE}/gestor/notificaciones", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    return {i["clienteId"] for i in r.json() if i["clienteId"]}


async def _registrar(app_client, esc: Escenario, d: Deudor) -> None:
    """Un pago de cuota (parcial) y un no pago, para que el cliente salga en las notificaciones."""
    pago = _visita(d, tipoPago="cuota", cuotaId=str(d.cuota_id))
    for ruta, cuerpo in (("pago", pago), ("no-pago", _visita(d))):
        r = await app_client.post(f"{esc.ruta}/visitas/{ruta}", json=cuerpo, headers=esc.h())
        assert r.status_code == 201, r.text
    assert str(d.cliente_id) in await _notificados(app_client, esc.token_gestor)


async def test_un_cliente_eliminado_no_se_consulta_ni_recibe_visitas_en_linea(app_client, qr_activo) -> None:
    esc, _ = await _listos(app_client)
    d = await _deudor(esc)
    await _registrar(app_client, esc, d)
    antes = await _en_linea(app_client, esc.ruta, esc.token_gestor, d)
    assert set(antes.values()) <= {200, 201}, antes

    await _cambiar_cliente(esc, d, deleted_at=datetime.now(UTC))
    for token in (esc.token_gestor, esc.token_owner):
        despues = await _en_linea(app_client, esc.ruta, token, d)
        assert set(despues.values()) == {404}, despues
        assert str(d.cliente_id) not in await _notificados(app_client, token)


async def test_un_cliente_eliminado_no_recibe_evidencia(app_client) -> None:
    esc, _ = await _listos(app_client)
    d = await _deudor(esc)
    await _cambiar_cliente(esc, d, deleted_at=datetime.now(UTC))
    r = await app_client.post(
        f"{BASE}/clientes/{d.cliente_id}/evidencia", data={"tipo": "foto_facial"},
        files={"archivo": ("f.jpg", b"\xff\xd8\xff\xe0", "image/jpeg")}, headers=esc.h(),
    )  # fmt: skip
    assert r.status_code == 404 and r.json()["error"] == "cliente no encontrado", r.text


async def test_el_cobro_sin_conexion_de_un_cliente_eliminado_sigue_igual(app_client) -> None:
    """Qué hacer con ese cobro lo decide el dueño: mientras tanto no se pierde."""
    esc, _ = await _listos(app_client)
    d = await _deudor(esc)
    await _cambiar_cliente(esc, d, deleted_at=datetime.now(UTC))
    evento = {"eventoIdCliente": uniq("ev"), "tipoEvento": "abono", "payload": _visita(d, carteraId=str(esc.cartera_id))}
    r = await app_client.post(f"{BASE}/sync-offline/eventos", json={"eventos": [evento]}, headers=esc.h())
    assert r.status_code == 200 and r.json()[0]["estado"] == "sincronizado", r.text


async def test_al_cambiar_de_cartera_manda_la_cartera_actual_del_cliente(app_client, qr_activo) -> None:
    esc, o = await _listos(app_client)
    d = await _deudor(esc)
    await _registrar(app_client, esc, d)
    await _cambiar_cliente(esc, d, cartera_id=o.cartera_id)

    anterior = await _en_linea(app_client, esc.ruta, esc.token_gestor, d)
    assert set(anterior.values()) == {404}, anterior
    assert str(d.cliente_id) not in await _notificados(app_client, esc.token_gestor)
    # El gestor nuevo ya ve al cliente y sus préstamos: también su estado de cuenta.
    nuevo = await _en_linea(app_client, o.ruta, o.token, d)
    assert nuevo["estado_cuenta"] == nuevo["detalle_cuota"] == 200, nuevo
    assert str(d.cliente_id) in await _notificados(app_client, o.token)


# ------------------------------------------------------------------ interruptores «APK» de la cartera
async def _interruptores(esc: Escenario, **valores: bool) -> None:
    from pack_cobranza.models import CarteraConfig
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            cfg = (await session.execute(select(CarteraConfig).where(CarteraConfig.tenant_id == esc.tid, CarteraConfig.cartera_id == esc.cartera_id))).scalar_one_or_none()
            if cfg is None:
                cfg = CarteraConfig(tenant_id=esc.tid, cartera_id=esc.cartera_id)
                session.add(cfg)
            for k, v in valores.items():
                setattr(cfg, k, v)


async def _movimiento(esc: Escenario, d: Deudor, tipo: str) -> uuid.UUID:
    from pack_cobranza.models import Abono, Pago

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    mid = uuid.uuid4()
    modelo = Pago if tipo == "pagos" else Abono
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add(modelo(id=mid, tenant_id=esc.tid, cliente_id=d.cliente_id, prestamo_id=d.prestamo_id, valor=Decimal(1000), metodo_pago="efectivo", registrado_por="gestor"))
    return mid


@pytest.mark.parametrize(("tipo", "interruptor"), [("pagos", "eliminar_pagos_apk"), ("abonos", "eliminar_abonos_apk")])
async def test_eliminar_un_movimiento_respeta_el_interruptor_de_la_cartera(app_client, tipo, interruptor) -> None:
    esc, _ = await _listos(app_client)
    d = await _deudor(esc)
    cuerpo = {"password": PW, "motivo": "error"}

    async def borrar(token: str) -> int:
        mid = await _movimiento(esc, d, tipo)
        return (await app_client.request("DELETE", f"{esc.ruta}/{tipo}/{mid}", json=cuerpo, headers=esc.h(token))).status_code

    await _interruptores(esc, **{interruptor: False})
    assert await borrar(esc.token_gestor) == 403
    assert await borrar(esc.token_owner) == 200  # el interruptor es para la app del gestor
    await _interruptores(esc, **{interruptor: True})
    assert await borrar(esc.token_gestor) == 200


@pytest.mark.parametrize("tipo", ["pagos", "abonos"])
async def test_un_movimiento_de_un_prestamo_de_otra_cartera_no_se_elimina(app_client, tipo) -> None:
    esc, o = await _listos(app_client)
    d = await _deudor(esc)
    mid = await _movimiento(esc, d, tipo)
    await _cambiar_cliente(esc, d, cartera_id=o.cartera_id)
    r = await app_client.request("DELETE", f"{o.ruta}/{tipo}/{mid}", json={"password": PW, "motivo": "error"}, headers=esc.h(esc.token_owner))
    assert r.status_code == 404, r.text


async def test_generar_la_liquidacion_respeta_el_interruptor_de_la_cartera(app_client) -> None:
    esc, _ = await _listos(app_client)
    url = f"{esc.ruta}/liquidaciones"
    await _interruptores(esc, generar_reportes_apk=False)
    r = await app_client.post(url, json={}, headers=esc.h())
    assert r.status_code == 403 and r.json() == {"error": "sin permiso", "permiso": "generar_reporte"}, r.text
    assert (await app_client.post(url, json={}, headers=esc.h(esc.token_owner))).status_code == 201
    await _interruptores(esc, generar_reportes_apk=True)
    assert (await app_client.post(url, json={}, headers=esc.h())).status_code == 201
