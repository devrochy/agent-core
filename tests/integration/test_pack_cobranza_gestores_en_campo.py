"""Gestores en campo y recorrido de hoy (HU-COB-11): estado, cierre, día del negocio y aislamiento.

Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from test_pack_cobranza_permisos_gestor import PW, Escenario, _escenario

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


async def _posicion_en(esc: Escenario, cuando: datetime, lat: float, lng: float) -> None:
    """Una posición con hora fija (la API siempre pone «ahora»)."""
    from pack_cobranza.models import PosicionGestor

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add(PosicionGestor(tenant_id=esc.tid, gestor_id=esc.gestor_id, cartera_id=esc.cartera_id, lat=lat, lng=lng, registrada_en=cuando))


async def _limpiar(esc: Escenario) -> None:
    """Cada prueba arranca sin posiciones ni trayectorias del gestor (tabla sin `deleted_at`)."""
    from pack_cobranza.models import CarteraOptimizadaLog, PosicionGestor
    from sqlalchemy import delete

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            await session.execute(delete(PosicionGestor).where(PosicionGestor.tenant_id == esc.tid))
            await session.execute(
                delete(CarteraOptimizadaLog).where(CarteraOptimizadaLog.tenant_id == esc.tid, CarteraOptimizadaLog.tipo == "real")
            )


async def _fijar_mediodia(esc: Escenario, monkeypatch) -> datetime:
    """El panel lee «ahora» como el mediodía de hoy: con la hora real, «hace 9 minutos» es ayer justo tras la medianoche."""
    from pack_cobranza import admin_api

    from core.shared.tiempo_negocio import zona_del_negocio

    zona = await zona_del_negocio(esc.tid)
    ahora = datetime.now(zona).replace(hour=12, minute=0, second=0, microsecond=0)

    async def reloj(_tid):
        return ahora.astimezone(UTC), ahora.date(), zona

    monkeypatch.setattr(admin_api, "_reloj", reloj)
    return ahora.astimezone(UTC)


def _mio(cuerpo: list[dict], esc: Escenario) -> dict:
    return next(g for g in cuerpo if g["gestor_id"] == str(esc.gestor_id))


async def test_el_gestor_que_reporta_aparece_en_linea_y_con_recorrido(app_client) -> None:
    esc = await _escenario(app_client, "campo-a")
    await _limpiar(esc)
    h = await _owner(app_client, esc)

    for i in range(3):
        r = await app_client.post(f"{esc.ruta}/posicion", json={"latitud": 5.0675 + i * 0.001, "longitud": -75.4754}, headers=esc.h())
        assert r.status_code == 201, r.text

    live = await app_client.get(f"{ADMIN}/collectors/live", headers=h)
    assert live.status_code == 200, live.text
    g = _mio(live.json(), esc)
    assert g["estado"] == "en_linea"
    assert g["cartera_id"] == str(esc.cartera_id) and g["cartera_nombre"] == "Cartera P"
    assert g["lat"] == pytest.approx(5.0695) and g["reportado_en"] is not None

    ruta = await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/route", headers=h)
    assert ruta.status_code == 200, ruta.text
    body = ruta.json()
    assert body["gestor"]["gestor_id"] == str(esc.gestor_id) and body["gestor"]["estado"] == "en_linea"
    # Sin trayectoria enviada todavía, el recorrido sale de las posiciones de hoy.
    assert len(body["real"]["puntos"]) == 3 and 0.2 < body["real"]["km"] < 0.25


async def test_sin_reportar_mas_de_cinco_minutos_queda_sin_senal(app_client, monkeypatch) -> None:
    esc = await _escenario(app_client, "campo-a")
    await _limpiar(esc)
    h = await _owner(app_client, esc)
    ahora = await _fijar_mediodia(esc, monkeypatch)
    await _posicion_en(esc, ahora - timedelta(minutes=9), 5.06, -75.47)

    g = _mio((await app_client.get(f"{ADMIN}/collectors/live", headers=h)).json(), esc)
    assert g["estado"] == "sin_senal" and g["lat"] == pytest.approx(5.06)
    # Sigue en el mapa de la ruta: sin señal no es jornada cerrada.
    ruta = (await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/route", headers=h)).json()
    assert ruta["gestor"]["estado"] == "sin_senal"


async def test_cerrar_la_jornada_lo_saca_del_mapa_y_reabrir_lo_vuelve_a_mostrar(app_client) -> None:
    esc = await _escenario(app_client, "campo-a")
    await _limpiar(esc)
    h = await _owner(app_client, esc)
    await app_client.post(f"{esc.ruta}/posicion", json={"latitud": 5.06, "longitud": -75.47}, headers=esc.h())
    puntos = [{"latitud": 5.060 + i * 0.001, "longitud": -75.47} for i in range(11)]  # ≈ 1,1 km
    cierre = await app_client.post(f"{esc.ruta}/trayectoria-real", json={"puntos": puntos}, headers=esc.h())
    assert cierre.status_code == 201, cierre.text

    g = _mio((await app_client.get(f"{ADMIN}/collectors/live", headers=h)).json(), esc)
    assert g["estado"] == "sin_jornada"
    ruta = (await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/route", headers=h)).json()
    assert ruta["gestor"] is None
    assert len(ruta["real"]["puntos"]) == 11  # con la jornada cerrada manda la trayectoria enviada

    # Vuelve a salir por la tarde: la posición nueva es posterior al cierre.
    await app_client.post(f"{esc.ruta}/posicion", json={"latitud": 5.07, "longitud": -75.48}, headers=esc.h())
    await app_client.post(f"{esc.ruta}/posicion", json={"latitud": 5.071, "longitud": -75.48}, headers=esc.h())
    g = _mio((await app_client.get(f"{ADMIN}/collectors/live", headers=h)).json(), esc)
    assert g["estado"] == "en_linea"
    ruta = (await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/route", headers=h)).json()
    assert ruta["gestor"]["estado"] == "en_linea" and len(ruta["real"]["puntos"]) == 3


async def test_lo_de_ayer_en_la_zona_del_negocio_no_cuenta(app_client) -> None:
    from core.shared.tiempo_negocio import zona_del_negocio

    esc = await _escenario(app_client, "campo-a")
    await _limpiar(esc)
    h = await _owner(app_client, esc)
    zona = await zona_del_negocio(esc.tid)
    medianoche = datetime.now(UTC).astimezone(zona).replace(hour=0, minute=0, second=0, microsecond=0)
    await _posicion_en(esc, medianoche - timedelta(minutes=1), 5.0, -75.0)

    g = _mio((await app_client.get(f"{ADMIN}/collectors/live", headers=h)).json(), esc)
    assert g["estado"] == "sin_jornada" and g["lat"] is None and g["cartera_id"] is None
    ruta = (await app_client.get(f"{ADMIN}/portfolios/{esc.cartera_id}/route", headers=h)).json()
    assert ruta["gestor"] is None and ruta["real"] is None


async def test_otro_negocio_no_ve_a_mis_gestores(app_client) -> None:
    a = await _escenario(app_client, "campo-a")
    b = await _escenario(app_client, "campo-b")
    await _limpiar(a)
    await app_client.post(f"{a.ruta}/posicion", json={"latitud": 5.06, "longitud": -75.47}, headers=a.h())

    hb = await _owner(app_client, b)
    vistos = {g["gestor_id"] for g in (await app_client.get(f"{ADMIN}/collectors/live", headers=hb)).json()}
    assert str(a.gestor_id) not in vistos and str(b.gestor_id) in vistos

    # El dueño de B pidiendo con el tenant de A no entra.
    ajeno = await app_client.get(f"{ADMIN}/collectors/live", headers={**hb, "X-Tenant-Id": str(a.tid)})
    assert ajeno.status_code in (401, 403, 404), ajeno.text
    # Ni la ruta de una cartera de A (con su gestor y su recorrido) pidiéndola desde B.
    ruta = await app_client.get(f"{ADMIN}/portfolios/{a.cartera_id}/route", headers=hb)
    assert ruta.status_code == 404, ruta.text


async def test_el_token_del_gestor_no_abre_el_mapa_del_dueno(app_client) -> None:
    esc = await _escenario(app_client, "campo-a")
    r = await app_client.get(f"{ADMIN}/collectors/live", headers=esc.h())
    assert r.status_code in (401, 403), r.text


async def test_sin_permiso_de_carteras_no_ve_a_nadie(app_client) -> None:
    """Al colaborador al que el dueño le quita Carteras, el mapa le da 403."""
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client, "campo-a")
    correo = f"sinpermiso-{uuid.uuid4().hex[:8]}@test.local"
    async with get_session() as session:
        admin = Admin(email=correo, username=correo.split("@")[0], password_hash=hash_password(PW), role="colaborador")
        session.add(admin)
        await session.flush()
        admin_id = admin.id
    async with tenant_scope(esc.tid):
        async with get_session() as session:
            session.add(TenantUser(tenant_id=esc.tid, admin_id=admin_id, role="colaborador"))
    login = await app_client.post("/api/v1/auth/login", json={"identifier": correo, "password": PW})
    assert login.status_code == 200, login.text
    h = {"Authorization": f"Bearer {login.json()['token']}", "X-Tenant-Id": str(esc.tid)}
    assert (await app_client.get(f"{ADMIN}/collectors/live", headers=h)).status_code == 200  # lectura por defecto (ADR-0047)

    quitar = await app_client.post(
        f"/api/v1/admin/collaborators/{admin_id}/revoke", headers=await _owner(app_client, esc), json={"section": "pack_cobranza:carteras"}
    )
    assert quitar.status_code == 204, quitar.text
    r = await app_client.get(f"{ADMIN}/collectors/live", headers=h)
    assert r.status_code == 403, r.text


async def test_la_purga_borra_lo_de_mas_de_30_dias_y_solo_de_cada_negocio(app_client) -> None:
    """ADR-0232: las posiciones en vivo se borran a los 30 días; las recientes y las de otro negocio quedan."""
    from pack_cobranza.jobs import purgar_posiciones
    from pack_cobranza.models import PosicionGestor
    from sqlalchemy import func, select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    a = await _escenario(app_client, "campo-a")
    b = await _escenario(app_client, "campo-b")
    for esc in (a, b):
        await _limpiar(esc)
    ahora = datetime.now(UTC)
    await _posicion_en(a, ahora - timedelta(days=31), 5.0, -75.0)
    await _posicion_en(a, ahora - timedelta(days=29), 5.0, -75.0)
    await _posicion_en(a, ahora - timedelta(minutes=1), 5.0, -75.0)
    await _posicion_en(b, ahora - timedelta(days=29), 5.0, -75.0)

    await purgar_posiciones()

    async def cuantas(esc: Escenario) -> int:
        async with tenant_scope(esc.tid):
            async with get_session() as session:
                return int(
                    (await session.execute(select(func.count()).select_from(PosicionGestor).where(PosicionGestor.tenant_id == esc.tid))).scalar_one()
                )

    assert await cuantas(a) == 2  # se fue la de 31 días
    assert await cuantas(b) == 1
