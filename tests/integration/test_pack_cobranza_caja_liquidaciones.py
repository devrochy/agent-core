"""Caja, inyecciones, apertura/cierre y liquidaciones del panel (HU-COB-06).

Requiere el stack local.
"""

from __future__ import annotations

import os

import pytest
from test_pack_cobranza_permisos_gestor import (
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

ADMIN = "/api/v1/pack/cobranza"


async def _owner(app_client, esc: Escenario) -> dict[str, str]:
    login = await app_client.post("/api/v1/auth/login", json={"identifier": esc.owner_email, "password": PW})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}


async def _caja(app_client, esc: Escenario, h) -> dict:
    r = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/cash", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def test_la_inyeccion_suma_a_la_caja_y_valida_el_valor(app_client) -> None:
    esc = await _escenario(app_client, "caja-iny")
    await _fijar_permisos(esc, set(TODOS))
    h = await _owner(app_client, esc)
    base = (await _caja(app_client, esc, h))["saldo_actual"]

    r = await app_client.post(
        f"{ADMIN}/portfolios/{esc.cartera_id}/injections", json={"valor": 250000, "comentario": " capital "}, headers=h
    )
    assert r.status_code == 201, r.text
    assert r.json()["valor"] == 250000 and r.json()["comentario"] == "capital"
    assert (await _caja(app_client, esc, h))["saldo_actual"] == base + 250000

    for malo in (0, -5):
        r = await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/injections", json={"valor": malo}, headers=h)
        assert r.status_code == 400, r.text
    assert (await _caja(app_client, esc, h))["saldo_actual"] == base + 250000


async def test_el_ajuste_exige_motivo_y_deja_traza(app_client) -> None:
    from pack_cobranza.models import CajaAjuste
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "caja-aj")
    await _fijar_permisos(esc, set(TODOS))
    h = await _owner(app_client, esc)
    url = f"{ADMIN}/portfolios/{esc.cartera_id}/cash/adjustment"

    sin_motivo = await app_client.post(url, json={"valor_nuevo": 1000, "motivo": "   "}, headers=h)
    assert sin_motivo.status_code == 400, sin_motivo.text

    ok = await app_client.post(url, json={"valor_nuevo": 1000, "motivo": "conteo físico"}, headers=h)
    assert ok.status_code == 204, ok.text
    assert (await _caja(app_client, esc, h))["saldo_actual"] == 1000

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            ajustes = (await session.execute(select(CajaAjuste).where(CajaAjuste.tenant_id == esc.tid))).scalars().all()
    assert any(a.motivo == "conteo físico" and float(a.valor_nuevo) == 1000 for a in ajustes)


async def test_apertura_y_cierre_del_dia(app_client) -> None:
    from pack_cobranza.models import CarteraApertura, CarteraEstadisticasSnapshot
    from sqlalchemy import func, select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "caja-dia")
    await _fijar_permisos(esc, set(TODOS))
    h = await _owner(app_client, esc)

    assert (await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/cash/opening", headers=h)).status_code == 204
    assert (await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/cash/closing", headers=h)).status_code == 204
    # El cierre es idempotente por fecha: repetirlo no duplica el snapshot.
    assert (await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/cash/closing", headers=h)).status_code == 204

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            aperturas = (
                await session.execute(
                    select(func.count()).select_from(CarteraApertura).where(CarteraApertura.cartera_id == esc.cartera_id)
                )
            ).scalar_one()
            snaps = (
                await session.execute(
                    select(func.count())
                    .select_from(CarteraEstadisticasSnapshot)
                    .where(CarteraEstadisticasSnapshot.cartera_id == esc.cartera_id)
                )
            ).scalar_one()
    assert aperturas == 1 and snaps == 1


@pytest.mark.parametrize("ruta", ["cash", "cash/adjustment", "cash/closing", "cash/opening", "injections", "liquidations"])
async def test_cartera_ajena_o_inexistente_da_404(app_client, ruta: str) -> None:
    import uuid

    esc = await _escenario(app_client, "caja-404")
    await _fijar_permisos(esc, set(TODOS))
    h = await _owner(app_client, esc)
    url = f"{ADMIN}/portfolios/{uuid.uuid4()}/{ruta}"
    if ruta == "cash":
        r = await app_client.get(url, headers=h)
    else:
        cuerpo = {"cash/adjustment": {"valor_nuevo": 1, "motivo": "x"}, "injections": {"valor": 10}}.get(ruta, {})
        r = await app_client.post(url, json=cuerpo, headers=h)
    assert r.status_code == 404, r.text


async def test_liquidacion_por_periodo(app_client) -> None:
    esc = await _escenario(app_client, "caja-liq")
    await _fijar_permisos(esc, set(TODOS))
    h = await _owner(app_client, esc)
    for periodo in ("diario", "semanal", "quincenal", "mensual", "invalido"):
        r = await app_client.post(
            f"{ADMIN}/portfolios/{esc.cartera_id}/liquidations", json={"periodo": periodo}, headers=h
        )
        assert r.status_code == 201, r.text
        body = r.json()
        assert body["periodo"] == (periodo if periodo != "invalido" else "diario")
        assert body["cobrado"] >= 0 and body["gastos"] >= 0 and body["comision"] >= 0


async def test_la_liquidacion_del_panel_de_noche_cubre_el_dia_del_negocio(app_client, monkeypatch) -> None:
    """A las 9 p. m. en Colombia ya es mañana en UTC: cuenta lo cobrado esa tarde y no lo de la noche anterior."""
    from datetime import UTC, datetime, timedelta

    import pack_cobranza.admin_api as admin_api
    from pack_cobranza.models import Pago

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "caja-liq-noche")
    h = await _owner(app_client, esc)
    noche = datetime(2026, 3, 11, 2, 0, tzinfo=UTC)  # 10 de marzo, 9 p. m. en Bogotá

    class Reloj(datetime):
        @classmethod
        def now(cls, tz=None):
            return noche

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            comun = {"tenant_id": esc.tid, "cliente_id": esc.cliente_id, "prestamo_id": esc.prestamo_id}
            session.add(Pago(**comun, valor=3000, fecha_hora=noche - timedelta(hours=5)))  # 4 p. m. del 10
            session.add(Pago(**comun, valor=444, fecha_hora=noche - timedelta(hours=22)))  # 11 p. m. del 9
    monkeypatch.setattr(admin_api, "datetime", Reloj)
    r = await app_client.post(f"{ADMIN}/portfolios/{esc.cartera_id}/liquidations", json={"periodo": "diario"}, headers=h)
    assert r.status_code == 201, r.text
    assert r.json()["fecha"] == "2026-03-10" and r.json()["cobrado"] == 3000


async def test_el_token_del_gestor_no_opera_la_caja_del_panel(app_client) -> None:
    esc = await _escenario(app_client, "caja-perm")
    await _fijar_permisos(esc, set(TODOS))
    r = await app_client.post(
        f"{ADMIN}/portfolios/{esc.cartera_id}/injections", json={"valor": 10}, headers=esc.h()
    )
    assert r.status_code in (401, 403), r.text
