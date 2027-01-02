"""Remate de servidor del ciclo 2027-01-01: autor en los pedidos, citas que chocan y perfil de pack que falla.

Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import event, select
from test_anomalias_agenda_ventas_ciclo import _agregar, _cita
from test_calendar_interno import _tenant_calendario
from test_hu_mos_03_cancelacion_y_devolucion import _cancelar, _devolver, _pagar, _venta
from test_pack_commerce_pedido_de_mostrador import URL, _negocio, _variante
from test_roles_de_pack_activos import GESTOR, _alta, _login
from test_roles_de_pack_activos import _negocio as _negocio_con_cobranza

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


async def _vendedora(tid: uuid.UUID, nombre: str | None) -> tuple[str, str]:
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    correo, clave = f"{uniq('vende')}@test.local", "clave-segura-1"
    async with tenant_scope(tid), get_session() as session:
        admin = Admin(email=correo, nombre=nombre, password_hash=hash_password(clave), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role="owner"))
    return correo, clave


# ------------------------------------------------------------------ HU-MOS-01/03
async def test_el_pedido_dice_el_nombre_de_quien_lo_creo_lo_cancelo_y_lo_devolvio(app_client) -> None:
    from core.db.session import get_engine

    tid = await _negocio()
    v = await _variante(tid, stock=50)
    soporte = await api_headers(app_client, tid)
    correo, clave = await _vendedora(tid, "Marta Ruiz")
    marta = await api_headers(app_client, tid, email=correo, password=clave)
    sin_nombre, clave2 = await _vendedora(tid, None)
    otra = await api_headers(app_client, tid, email=sin_nombre, password=clave2)

    p = await _venta(app_client, marta, (v, 2))
    assert (p["created_by_name"], p["cancelled_by_name"]) == ("Marta Ruiz", None)
    await _pagar(app_client, marta, p)
    d = (await _devolver(app_client, otra, p, (0, 1))).json()
    assert [r["created_by_name"] for r in d["returns"]] == [sin_nombre]

    q = await _venta(app_client, marta, (v, 1))
    c = await _cancelar(app_client, soporte, q["id"], motivo="cliente_desistio")
    assert c.status_code == 200, c.text
    assert (c.json()["created_by_name"], c.json()["cancelled_by_name"]) == ("Marta Ruiz", "Soporte de la plataforma")

    consultas: list[str] = []

    def anotar(_c, _cur, sql, *_a) -> None:
        if "FROM admins" in sql and "admins.nombre" in sql and " IN " in sql:
            consultas.append(sql)

    event.listen(get_engine().sync_engine, "before_cursor_execute", anotar)
    try:
        lista = (await app_client.get(URL, headers=marta)).json()
    finally:
        event.remove(get_engine().sync_engine, "before_cursor_execute", anotar)
    assert {(o["created_by_name"], o["cancelled_by_name"]) for o in lista} == {
        ("Marta Ruiz", None),
        ("Marta Ruiz", "Soporte de la plataforma"),
    }
    assert len(consultas) == 1


# ------------------------------------------------------------------ A-70
async def test_las_citas_que_chocan_salen_en_hora_local() -> None:
    from pack_calendar.admin_api import _citas_que_chocan
    from pack_calendar.models import Calendar

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _tenant_calendario()
    origen, destino = (Calendar(id=uuid.uuid4(), tenant_id=tid, name=uniq("agenda")) for _ in range(2))
    await _agregar(tid, origen, destino)
    inicio = datetime(2031, 3, 11, 1, tzinfo=UTC)  # 10 de marzo, 8 p. m. en Colombia
    await _agregar(tid, _cita(tid, inicio, calendar_id=origen.id), _cita(tid, inicio, calendar_id=destino.id))
    async with tenant_scope(tid), get_session() as session:
        assert await _citas_que_chocan(session, tid, origen.id, destino.id) == ["10/03 20:00"]


# ------------------------------------------------------------------ perfil de pack que no se crea
async def test_si_el_perfil_falla_el_alta_se_deshace(app_client, monkeypatch) -> None:
    from pack_cobranza.module import CobranzaModule

    from core.db.models import Admin
    from core.db.session import get_session

    tid, dueno = await _negocio_con_cobranza("remate-alta", con_agente_de_cobranza=True)
    token = await _login(app_client, dueno)
    correo = f"{uniq('sin-perfil')}@test.local"

    async def falla(*_a, **_k) -> None:
        raise RuntimeError("sin respuesta")

    with monkeypatch.context() as m:
        m.setattr(CobranzaModule, "on_collaborator_role", falla)
        r = await _alta(app_client, token, tid, correo, [GESTOR])
        assert r.status_code == 400 and "no se creó nada" in r.text, r.text
        async with get_session() as session:
            assert (await session.execute(select(Admin.id).where(Admin.email == correo))).first() is None
    r = await _alta(app_client, token, tid, correo, [GESTOR])  # el correo quedó libre
    assert r.status_code == 200 and r.json().get("estado", "creado") == "creado", r.text


async def test_si_el_perfil_falla_al_aceptar_una_invitacion_se_niega_el_pack(app_client, monkeypatch) -> None:
    from pack_cobranza.module import CobranzaModule

    from core.admin.auth import hash_password
    from core.admin.invitations_service import aceptar_invitacion, crear_invitacion
    from core.db.models import Admin, AdminPermission, AuditLog, TenantInvitation
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, dueno = await _negocio_con_cobranza("remate-inv", con_agente_de_cobranza=True)
    async with get_session() as session:
        cuenta = Admin(email=f"{uniq('invitada')}@test.local", password_hash=hash_password("clave-segura-1"), role="colaborador")
        session.add(cuenta)
        await session.flush()
        aid = cuenta.id
        jefe = (await session.execute(select(Admin.id).where(Admin.email == dueno))).scalar_one()

    async def falla(*_a, **_k) -> None:
        raise RuntimeError("sin respuesta")

    monkeypatch.setattr(CobranzaModule, "on_collaborator_role", falla)
    async with tenant_scope(tid):
        assert await crear_invitacion(tenant_id=tid, admin_id=aid, invited_by=jefe, role="colaborador", pack_roles=[GESTOR]) is None
    async with get_session() as session:
        inv = (await session.execute(select(TenantInvitation.id).where(TenantInvitation.admin_id == aid))).scalar_one()
    assert await aceptar_invitacion(invitation_id=inv, admin_id=aid) is None
    async with tenant_scope(tid), get_session() as session:
        filas = await session.execute(
            select(AdminPermission.section, AdminPermission.access).where(AdminPermission.admin_id == aid, AdminPermission.tenant_id == tid)
        )
        assert filas.tuples().all() == [("pack_cobranza", "none")]
        anotado = await session.execute(select(AuditLog.input).where(AuditLog.tenant_id == tid, AuditLog.action == "perfil_de_pack_fallido"))
        assert [i["roles"] for i in anotado.scalars()] == [[GESTOR]]
