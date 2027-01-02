"""Quien tiene perfil de gestor no hereda la lectura de Cobranza en el panel (ADR-0240).

Trabaja desde la app, con sus carteras y su matriz de permisos. En el panel ve Cobranza solo si el dueño se la otorga.
Un colaborador de oficina no cambia. Requiere el stack local.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
from _api_helpers import api_headers, uniq
from test_pack_cobranza_permisos_gestor import PW, Escenario, _montar

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PACK = "/api/v1/pack/cobranza"
EQUIPO = "/api/v1/admin/collaborators"
_ESC: list[Escenario] = []


async def _escenario(app_client) -> Escenario:
    if not _ESC:
        _ESC.append(await _montar(app_client, "gestor-panel"))
    esc = _ESC[0]
    await _perfil(esc, estatus="activo", deleted_at=None)
    await _sin_filas(await _admin_id(esc.gestor_email))
    return esc


async def _perfil(esc: Escenario, **campos) -> None:
    from pack_cobranza.models import Gestor

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(esc.tid):
        async with get_session() as session:
            gestor = await session.get(Gestor, esc.gestor_id)
            for k, v in campos.items():
                setattr(gestor, k, v)


async def _admin_id(email: str) -> uuid.UUID:
    from sqlalchemy import select

    from core.db.models import Admin
    from core.db.session import get_session

    async with get_session() as session:
        return (await session.execute(select(Admin.id).where(Admin.email == email))).scalar_one()


async def _sin_filas(admin_id: uuid.UUID) -> None:
    from sqlalchemy import delete

    from core.db.models import AdminPermission
    from core.db.session import get_session

    async with get_session() as session:
        await session.execute(delete(AdminPermission).where(AdminPermission.admin_id == admin_id))


async def _filas(admin_id: uuid.UUID) -> dict[str, str]:
    from sqlalchemy import select

    from core.db.models import AdminPermission
    from core.db.session import get_session

    async with get_session() as session:
        filas = await session.execute(select(AdminPermission.section, AdminPermission.access).where(AdminPermission.admin_id == admin_id))
        return {s: a for s, a in filas.all()}


async def _oficina(tid: uuid.UUID) -> str:
    """Colaborador sin perfil de gestor."""
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    email = f"{uniq('oficina')}@test.local"
    async with get_session() as session:
        admin = Admin(email=email, username=email.split("@")[0], password_hash=hash_password(PW), role="colaborador")
        session.add(admin)
        await session.flush()
        admin_id = admin.id
    async with tenant_scope(tid):
        async with get_session() as session:
            session.add(TenantUser(tenant_id=tid, admin_id=admin_id, role="colaborador"))
    return email


async def _carteras(app_client, h: dict[str, str]) -> int:
    return (await app_client.get(f"{PACK}/portfolios", headers=h)).status_code


async def test_el_gestor_no_hereda_cobranza_y_la_oficina_si(app_client) -> None:
    esc = await _escenario(app_client)
    gestor = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    for ruta in ("portfolios", "clients"):
        assert (await app_client.get(f"{PACK}/{ruta}", headers=gestor)).status_code == 403
    oficina = await api_headers(app_client, esc.tid, email=await _oficina(esc.tid), password=PW)
    owner = await api_headers(app_client, esc.tid, email=esc.owner_email, password=PW)
    for h in (oficina, owner):
        for ruta in ("portfolios", "clients"):
            assert (await app_client.get(f"{PACK}/{ruta}", headers=h)).status_code == 200


@pytest.mark.parametrize(
    ("estatus", "borrado", "esperado"),
    [("activo", False, 403), ("inactivo", False, 403), ("activo", True, 403), ("baja", True, 200)],
)
async def test_la_herencia_depende_del_estado_del_perfil(app_client, estatus, borrado, esperado) -> None:
    esc = await _escenario(app_client)
    h = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    await _perfil(esc, estatus=estatus, deleted_at=datetime.now(UTC) if borrado else None)
    assert await _carteras(app_client, h) == esperado


async def test_el_permiso_explicito_manda_y_se_puede_guardar(app_client) -> None:
    esc = await _escenario(app_client)
    admin_id = await _admin_id(esc.gestor_email)
    gestor = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    owner = await api_headers(app_client, esc.tid, email=esc.owner_email, password=PW)

    async def guardar(permisos: dict[str, str]) -> None:
        r = await app_client.post(f"{EQUIPO}/{admin_id}/permissions", json={"permissions": permisos}, headers=owner)
        assert r.status_code == 204, r.text

    await guardar({"pack_cobranza": "read"})
    assert await _filas(admin_id) == {"pack_cobranza": "read"}
    assert await _carteras(app_client, gestor) == 200
    # Lo que ya no hereda no necesita una fila que lo tape.
    await guardar({"pack_cobranza": "none"})
    assert await _filas(admin_id) == {}
    assert await _carteras(app_client, gestor) == 403


async def test_revocar_tapa_un_permiso_de_todos_los_negocios(app_client) -> None:
    from core.db.models import AdminPermission
    from core.db.session import get_session

    esc = await _escenario(app_client)
    admin_id = await _admin_id(esc.gestor_email)
    async with get_session() as session:
        session.add(AdminPermission(admin_id=admin_id, section="pack_cobranza", access="read", tenant_id=None))
    gestor = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    master = await api_headers(app_client, esc.tid)
    assert await _carteras(app_client, gestor) == 200
    r = await app_client.post(f"{EQUIPO}/{admin_id}/revoke", json={"section": "pack_cobranza", "tenant": esc.slug}, headers=master)
    assert r.status_code == 204, r.text
    assert await _carteras(app_client, gestor) == 403


@pytest.mark.parametrize("en_todos", [False, True])
async def test_revocar_una_seccion_con_el_pack_otorgado(app_client, en_todos) -> None:
    from core.db.models import AdminPermission
    from core.db.session import get_session

    esc = await _escenario(app_client)
    admin_id = await _admin_id(esc.gestor_email)
    async with get_session() as session:
        session.add(AdminPermission(admin_id=admin_id, section="pack_cobranza", access="read", tenant_id=None if en_todos else esc.tid))
    gestor = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    master = await api_headers(app_client, esc.tid)
    assert await _carteras(app_client, gestor) == 200
    r = await app_client.post(f"{EQUIPO}/{admin_id}/revoke", json={"section": "pack_cobranza:carteras", "tenant": esc.slug}, headers=master)
    assert r.status_code == 204, r.text
    assert await _carteras(app_client, gestor) == 403


async def test_si_el_pack_no_responde_se_niega_al_leer_y_no_se_guarda(app_client, monkeypatch) -> None:
    from pack_cobranza.module import CobranzaModule

    from core.admin import collaborators_service as servicio
    from core.db.models import Admin
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client)
    email = await _oficina(esc.tid)
    admin_id = await _admin_id(email)
    h = await api_headers(app_client, esc.tid, email=email, password=PW)
    async with get_session() as session:
        owner = await session.get(Admin, await _admin_id(esc.owner_email))

    async def falla(*_a, **_k) -> bool:
        raise RuntimeError("sin respuesta")

    async with tenant_scope(esc.tid):
        assert await servicio.set_permissions(actor=owner, admin_id=admin_id, permissions={"pack_cobranza": "write"}) is None
        antes = await _filas(admin_id)
        monkeypatch.setattr(CobranzaModule, "hereda_lectura", falla)
        with pytest.raises(RuntimeError):
            await servicio.set_permissions(actor=owner, admin_id=admin_id, permissions={"pack_cobranza": "none"})
        with pytest.raises(RuntimeError):
            await servicio.revoke_permission(actor=owner, admin_id=admin_id, section="pack_cobranza")
    assert await _filas(admin_id) == antes == {"pack_cobranza": "write"}
    await _sin_filas(admin_id)
    assert await _carteras(app_client, h) == 403


async def test_el_perfil_de_un_negocio_no_cuenta_en_otro(app_client) -> None:
    """La misma cuenta es gestora en un negocio y de oficina en otro."""
    from core.db.models import TenantUser
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    esc = await _escenario(app_client)
    otro = await _montar(app_client, "gestor-panel-otro")
    admin_id = await _admin_id(esc.gestor_email)
    async with tenant_scope(otro.tid):
        async with get_session() as session:
            session.add(TenantUser(tenant_id=otro.tid, admin_id=admin_id, role="colaborador"))
    aqui = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    assert await _carteras(app_client, aqui) == 403
    assert await _carteras(app_client, {**aqui, "X-Tenant-Id": str(otro.tid)}) == 200


async def test_clientes_no_trae_los_datos_de_cobranza(app_client) -> None:
    esc = await _escenario(app_client)
    gestor = await api_headers(app_client, esc.tid, email=esc.gestor_email, password=PW)
    oficina = await api_headers(app_client, esc.tid, email=await _oficina(esc.tid), password=PW)

    async def columnas(h: dict[str, str]) -> set[str]:
        r = await app_client.get("/api/v1/admin/leads", headers=h)
        assert r.status_code == 200, r.text
        return {c["key"] for c in r.json()["columns"]}

    async def encabezado(h: dict[str, str]) -> str:
        r = await app_client.get("/api/v1/admin/leads/export.csv", headers=h)
        assert r.status_code == 200, r.text
        return r.text.splitlines()[0]

    assert "saldo" in await columnas(oficina) and "saldo" not in await columnas(gestor)
    assert "Saldo" in await encabezado(oficina) and "Saldo" not in await encabezado(gestor)
