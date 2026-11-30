"""Check-in del gestor: zona de la visita y el pago, offline y avisos (HU-COB-03, SPEC-56).

Registrar siempre, marcar `fuera_de_zona`, no bloquear (D-84). Requiere el stack local.
"""

from __future__ import annotations

import os
from typing import Any

import pytest
from _api_helpers import uniq
from test_pack_cobranza_permisos_gestor import (
    BASE,
    PW,
    TODOS,
    Escenario,
    _escenario,
    _fijar_permisos,
    _no_pago,
    _pago,
    _saldo,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/cobranza"
CLIENTE = (4.7110, -74.0721)
CERCA = {"lat": 4.7111, "lng": -74.0721, "precisionM": 8, "capturadoEn": "2026-11-29T15:00:00Z"}
LEJOS = {"lat": 4.7210, "lng": -74.0721, "precisionM": 8, "capturadoEn": "2026-11-29T15:05:00Z"}


class _Avisos(list):
    """Solo los avisos de fuera de zona (el sync también manda el de actividad de campo)."""

    def append(self, spec: Any) -> None:
        if spec.event_key == "cobranza.visita_fuera_de_zona":
            super().append(spec)


@pytest.fixture
def avisos(monkeypatch) -> list[Any]:
    enviados = _Avisos()

    async def falso(tenant_id, spec, *a, **k):
        enviados.append(spec)

    monkeypatch.setattr("core.notifications.service.notify_standalone", falso)
    return enviados


async def _listo(app_client) -> Escenario:
    from pack_cobranza.models import Cliente

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "checkin")
    await _fijar_permisos(esc, set(TODOS))
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            c = await session.get(Cliente, esc.cliente_id)
            c.lat, c.lng = CLIENTE  # type: ignore[union-attr]
    return esc


async def _filas(esc: Escenario, modelo: Any) -> list[Any]:
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            return list((await session.execute(select(modelo).where(modelo.tenant_id == esc.tid).order_by(modelo.created_at))).scalars())


async def _radio(esc: Escenario, metros: int) -> None:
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
            cfg.radio_zona_m = metros


async def test_pago_en_zona_guarda_posicion_y_distancia(app_client, avisos) -> None:
    from pack_cobranza.models import Pago, Visita

    esc = await _listo(app_client)
    antes = len(await _filas(esc, Visita))
    r = await app_client.post(f"{esc.ruta}/visitas/pago", json=_pago(esc, ubicacion=CERCA, cuotaId=str(esc.cuota_ids[0])), headers=esc.h())
    assert r.status_code == 201, r.text
    assert r.json()["zonaEstado"] == "en_zona" and r.json()["distanciaM"] < 30
    v = (await _filas(esc, Visita))[antes]
    p = next(x for x in await _filas(esc, Pago) if x.cuota_id == esc.cuota_ids[0])
    assert (v.zona_estado, p.zona_estado) == ("en_zona", "en_zona")
    assert v.gestor_lat == CERCA["lat"] and v.precision_m == 8 and v.capturado_en is not None
    assert p.distancia_m == v.distancia_m
    assert avisos == []


async def test_pago_fuera_de_zona_se_registra_marca_y_avisa(app_client, avisos) -> None:
    from pack_cobranza.models import Pago, Visita

    esc = await _listo(app_client)
    saldo = await _saldo(esc)
    r = await app_client.post(
        f"{esc.ruta}/visitas/pago",
        json=_pago(esc, ubicacion=LEJOS, cuotaId=str(esc.cuota_ids[1]), zonaEstado="en_zona", distanciaM=1),
        headers=esc.h(),
    )
    assert r.status_code == 201, r.text
    assert r.json()["zonaEstado"] == "fuera_de_zona" and r.json()["distanciaM"] > 1000
    assert await _saldo(esc) == saldo - 10000  # el cobro no se bloquea
    assert [v.zona_estado for v in await _filas(esc, Visita)][-1] == "fuera_de_zona"
    assert [p.zona_estado for p in await _filas(esc, Pago) if p.cuota_id == esc.cuota_ids[1]] == ["fuera_de_zona"]
    assert len(avisos) == 1 and avisos[0].event_key == "cobranza.visita_fuera_de_zona" and avisos[0].severity == "warning"
    assert "gestor_lat" not in str(avisos[0].data) and "lat" not in avisos[0].data


async def test_sin_posicion_se_registra_sin_juzgar(app_client, avisos) -> None:
    esc = await _listo(app_client)
    r = await app_client.post(f"{esc.ruta}/visitas/no-pago", json=_no_pago(esc), headers=esc.h())
    assert r.status_code == 201, r.text
    assert r.json()["zonaEstado"] == "sin_posicion" and r.json()["distanciaM"] is None
    assert avisos == []


async def test_el_radio_de_la_cartera_decide(app_client, avisos) -> None:
    esc = await _listo(app_client)
    cerca_155 = {"lat": 4.7124, "lng": -74.0721}
    try:
        await _radio(esc, 150)
        r = await app_client.post(f"{esc.ruta}/visitas/no-pago", json=_no_pago(esc, ubicacion=cerca_155), headers=esc.h())
        assert r.json()["zonaEstado"] == "fuera_de_zona"
        await _radio(esc, 400)
        r = await app_client.post(f"{esc.ruta}/visitas/no-pago", json=_no_pago(esc, ubicacion=cerca_155), headers=esc.h())
        assert r.json()["zonaEstado"] == "en_zona"
    finally:
        await _radio(esc, 150)


async def test_evento_offline_calcula_la_zona_en_el_servidor(app_client, avisos) -> None:
    from pack_cobranza.models import Visita

    esc = await _listo(app_client)
    eid = uniq("ev-checkin")
    ev = {
        "eventoIdCliente": eid,
        "tipoEvento": "visita",
        "payload": {**_no_pago(esc), "carteraId": str(esc.cartera_id), "ubicacion": LEJOS, "zonaEstado": "en_zona"},
    }
    r = await app_client.post(f"{BASE}/sync-offline/eventos", json={"eventos": [ev]}, headers=esc.h())
    assert r.status_code == 200 and r.json()[0]["estado"] == "sincronizado", r.text
    v = (await _filas(esc, Visita))[-1]
    assert v.zona_estado == "fuera_de_zona" and v.capturado_en is not None and v.capturado_en.year == 2026
    assert len(avisos) == 1
    # Reintentar no duplica la visita ni el aviso.
    r = await app_client.post(f"{BASE}/sync-offline/eventos", json={"eventos": [ev]}, headers=esc.h())
    assert r.json()[0]["estado"] == "duplicado" and len(avisos) == 1


async def test_el_propietario_ve_las_visitas_fuera_de_zona(app_client, avisos) -> None:
    esc = await _listo(app_client)
    await app_client.post(f"{esc.ruta}/visitas/no-pago", json=_no_pago(esc, ubicacion=LEJOS), headers=esc.h())
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    h = {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}
    r = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/checkins?solo_fuera_de_zona=true", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["radio_m"] == 150 and body["fuera_de_zona"] >= 1
    assert body["items"] and all(i["zona_estado"] == "fuera_de_zona" for i in body["items"])
    assert "gestor_lat" not in body["items"][0]
    # El radio se guarda acotado desde la configuración.
    r = await app_client.put(f"{ADMIN}/portfolios/{esc.cartera_id}/config", headers=h, json={"values": {"radio_zona_m": 1}})
    assert r.status_code == 200 and r.json()["values"]["radio_zona_m"] == 20
    await app_client.put(f"{ADMIN}/portfolios/{esc.cartera_id}/config", headers=h, json={"values": {"radio_zona_m": 150}})
