"""Alta con un slug reservado por la plataforma: se rechaza antes de crear nada; uno que ya existe sigue."""

from __future__ import annotations

import os
import uuid
from types import SimpleNamespace
from urllib.parse import unquote

import pytest
from sqlalchemy import select

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@pytest.fixture
def slug(monkeypatch: pytest.MonkeyPatch) -> str:
    """Slug único reservado mientras dura la prueba (así no choca entre corridas)."""
    from core.almacenamiento.perfiles import PERFILES, Perfil

    valor = f"global-{uuid.uuid4().hex[:8]}"
    monkeypatch.setitem(PERFILES, "global_t", Perfil("global_t", valor, frozenset(), 1, tenant_scoped=False))
    return valor


async def _existe(slug: str, correo: str) -> tuple[bool, bool]:
    from core.db.models import Admin, Tenant
    from core.db.session import get_session

    async with get_session() as session:
        negocio = (await session.execute(select(Tenant.id).where(Tenant.slug == slug))).first()
        cuenta = (await session.execute(select(Admin.id).where(Admin.email == correo))).first()
    return negocio is not None, cuenta is not None


async def test_onboard_rechaza_el_reservado_sin_dejar_cuenta(slug: str) -> None:
    from core.alta_negocio import onboard_tenant

    correo = f"{slug}@demo.test"
    with pytest.raises(ValueError, match="reservado"):
        await onboard_tenant(name="X", slug=slug, admin_email=correo, admin_password=uuid.uuid4().hex)
    assert await _existe(slug, correo) == (False, False)


async def test_api_de_plataforma_rechaza_el_reservado_sin_dejar_cuenta(app_client, slug: str) -> None:
    from _api_helpers import api_headers

    from core.db.models import Tenant
    from core.db.session import get_session

    async with get_session() as session:
        activo = (await session.execute(select(Tenant.id).where(Tenant.slug == "tenant-1"))).scalar_one()
    correo = f"{slug}@example.com"
    r = await app_client.post(
        "/api/v1/admin/platform/tenants",
        headers=await api_headers(app_client, activo),
        json={"name": "X", "slug": slug, "admin_email": correo},
    )
    assert r.status_code == 400, r.text
    assert "invalid_tenant" in r.text and "reservado" in r.text
    assert await _existe(slug, correo) == (False, False)


async def test_panel_rechaza_el_reservado_con_mensaje(app_client, slug: str) -> None:
    from test_tenant_lifecycle import _login

    correo = f"{slug}@demo.test"
    r = await app_client.post(
        "/admin/tenants/nuevo",
        headers={"Cookie": await _login(app_client)},
        data={"name": "X", "slug": slug, "admin_email": correo, "admin_password": uuid.uuid4().hex},
    )
    assert r.status_code == 303 and "reservado" in unquote(r.headers["location"])
    assert await _existe(slug, correo) == (False, False)


async def test_datos_de_prueba_no_crean_un_negocio_reservado(slug: str) -> None:
    from core.qa.datos import QaError, _reservar_negocio

    with pytest.raises(QaError, match="reservado"):
        await _reservar_negocio(SimpleNamespace(slug=slug, tenant_id=uuid.uuid4()), "QA")  # type: ignore[arg-type]
    assert (await _existe(slug, ""))[0] is False


async def test_un_negocio_que_ya_existe_con_ese_slug_sigue(monkeypatch: pytest.MonkeyPatch) -> None:
    """Se creó antes de que el nombre fuera reservado: la segunda alta es idempotente y no falla."""
    from core import alta_negocio
    from core.almacenamiento.perfiles import PERFILES, Perfil
    from core.tenants import resolve_tenant_by_slug

    slug = f"previo-{uuid.uuid4().hex[:8]}"
    tid, _ = await alta_negocio.onboard_tenant(name="Previo", slug=slug)
    monkeypatch.setitem(PERFILES, "global_t", Perfil("global_t", slug, frozenset(), 1, tenant_scoped=False))
    avisos: list[str] = []
    monkeypatch.setattr(alta_negocio.log, "warning", lambda evento, **_kw: avisos.append(evento))

    otra, pasos = await alta_negocio.onboard_tenant(name="Previo", slug=slug)

    assert otra == tid and f"tenant ya existía ({slug})" in pasos
    assert "alta_slug_reservado_existente" in avisos
    assert await resolve_tenant_by_slug(slug) == tid
