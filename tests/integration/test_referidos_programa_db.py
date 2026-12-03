"""Programa de referidos (HU-REF-04, ADR-0214 §7) contra Postgres real.

- Sin nada guardado el programa está apagado y con los valores de D-83; un GET no escribe.
- Un cambio sube `version`, queda en `audit_log` del vendedor, y escribe solo su clave de `settings`.
- El techo duro y las configuraciones inválidas no cambian nada (ni la versión).
- Encender lee `pg_get_constraintdef` de `ck_credit_grants_tipo`; sin `bonificacion` es 409.
- Un owner de un negocio (no master) recibe 403 en las cuatro rutas, con la sesión real.
"""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers
from sqlalchemy import select, text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BASE = "/api/v1/admin/platform/referidos/programa"
PW = "Pw-ref04-prueba-1"


@pytest.fixture
async def vendedor(monkeypatch: pytest.MonkeyPatch) -> uuid.UUID:
    from core.config import get_settings
    from core.db.models import Tenant
    from core.db.session import get_session

    vid = uuid.uuid4()
    async with get_session() as session:
        session.add(Tenant(id=vid, name="Vendedor Ref04", slug=f"ref04-{vid.hex[:8]}", status="active"))
    monkeypatch.setenv("PROVISIONING_SELLER_TENANTS", str(vid))
    get_settings.cache_clear()
    yield vid
    get_settings.cache_clear()


async def _settings(vid: uuid.UUID) -> dict:
    from core.db.models import Tenant
    from core.db.session import get_session

    async with get_session() as session:
        return dict((await session.get(Tenant, vid)).settings or {})


async def _auditoria(vid: uuid.UUID, accion: str) -> list:
    from core.db.models import AuditLog
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(vid):
        async with get_session() as session:
            return list(
                (await session.execute(select(AuditLog).where(AuditLog.action == accion).order_by(AuditLog.created_at)))
                .scalars()
                .all()
            )


async def test_apagado_por_defecto_y_el_get_no_escribe(app_client, tenant_setup, vendedor) -> None:
    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    r = await app_client.get(BASE, headers=h)
    assert r.status_code == 200, r.text
    c = r.json()
    assert (c["activo"], c["version"], c["espera_dias"]) == (False, 0, 15)
    assert c["recompensas"]["premium"] == {"referidor": 7_000, "referido": 3_000}
    assert "referidos" not in await _settings(vendedor)


async def test_cambiar_sube_version_audita_y_no_pisa_otras_claves(app_client, tenant_setup, vendedor) -> None:
    from core.db.session import get_session

    async with get_session() as session:
        await session.execute(
            text("update tenants set settings = settings || '{\"aprovisionamiento\": {\"pausado\": true}}'::jsonb where id = :i"),
            {"i": vendedor},
        )
    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    r1 = await app_client.put(BASE, json={"espera_dias": 20, "motivo": "ajuste de prueba"}, headers=h)
    assert r1.status_code == 200, r1.text
    assert (r1.json()["version"], r1.json()["espera_dias"]) == (1, 20)
    r2 = await app_client.put(BASE, json={"recompensas": {"basic": {"referido": 2_000}}}, headers=h)
    assert r2.status_code == 200, r2.text
    assert r2.json()["version"] == 2
    assert r2.json()["espera_dias"] == 20
    assert r2.json()["recompensas"]["basic"] == {"referidor": 3_000, "referido": 2_000}

    ajustes = await _settings(vendedor)
    assert ajustes["aprovisionamiento"] == {"pausado": True}
    assert ajustes["referidos"]["version"] == 2
    filas = await _auditoria(vendedor, "referidos_programa_actualizado")
    assert len(filas) == 2
    assert filas[0].input["cambios"] == {"espera_dias": 20}
    assert filas[0].input["motivo"] == "ajuste de prueba"
    assert filas[0].actor.startswith("admin:")


async def test_techo_duro_no_cambia_nada(app_client, tenant_setup, vendedor) -> None:
    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    ok = await app_client.put(BASE, json={"espera_dias": 20}, headers=h)
    assert ok.status_code == 200
    r = await app_client.put(BASE, json={"recompensas": {"empresarial": {"referidor": 60_000}}}, headers=h)
    assert r.status_code == 400, r.text
    assert r.json()["error"]["code"] == "recompensa_sobre_techo"
    assert (await _settings(vendedor))["referidos"]["version"] == 1
    assert (await app_client.get(BASE, headers=h)).json()["recompensas"]["empresarial"]["referidor"] == 18_000
    # Un tope mensual menor que un abono tampoco pasa, y tampoco cambia nada.
    r = await app_client.put(BASE, json={"tope_creditos_mes_referidor": 1_000}, headers=h)
    assert r.status_code == 400
    assert (await _settings(vendedor))["referidos"]["version"] == 1


async def test_encender_y_apagar_con_motivo_y_auditoria(app_client, tenant_setup, vendedor) -> None:
    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    sin_motivo = await app_client.post(BASE + "/encender", json={"motivo": " "}, headers=h)
    assert sin_motivo.status_code == 400
    on = await app_client.post(BASE + "/encender", json={"motivo": "prueba en test"}, headers=h)
    assert on.status_code == 200, on.text
    assert (on.json()["activo"], on.json()["version"], on.json()["motivo"]) == (True, 1, "prueba en test")
    off = await app_client.post(BASE + "/apagar", json={"motivo": "abuso"}, headers=h)
    assert (off.json()["activo"], off.json()["version"]) == (False, 2)
    assert len(await _auditoria(vendedor, "referidos_programa_encendido")) == 1
    assert len(await _auditoria(vendedor, "referidos_programa_apagado")) == 1
    from core.referrals import programa

    assert await programa.activo(vendedor) is False


async def test_el_constraint_real_admite_bonificacion() -> None:
    from core.referrals import programa

    assert await programa.admite_bonificacion() is True


async def test_sin_bonificacion_en_el_constraint_no_enciende(app_client, tenant_setup, vendedor, monkeypatch) -> None:
    from core.db.session import get_session

    async with get_session() as session:
        definicion = (
            await session.execute(
                text("select pg_get_constraintdef(oid) from pg_constraint where conname = 'ck_credit_grants_tipo'")
            )
        ).scalar_one()
    assert "'bonificacion'" in definicion  # la función lee exactamente esto

    async def sin(*_a):
        return False

    monkeypatch.setattr("core.referrals.programa.admite_bonificacion", sin)
    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    r = await app_client.post(BASE + "/encender", json={"motivo": "x"}, headers=h)
    assert r.status_code == 409
    assert "referidos" not in await _settings(vendedor)


async def test_un_owner_no_master_recibe_403_en_las_cuatro_rutas(app_client, tenant_setup, vendedor) -> None:
    from core.admin.auth import hash_password
    from core.db.models import Admin, TenantUser
    from core.db.session import get_session

    tid = tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0]
    email = f"owner-ref04-{uuid.uuid4().hex[:6]}@test.local"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(PW), role="owner")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role="owner"))
    h = await api_headers(app_client, tid, email=email, password=PW)
    assert (await app_client.get(BASE, headers=h)).status_code == 403
    assert (await app_client.put(BASE, json={"espera_dias": 20}, headers=h)).status_code == 403
    assert (await app_client.post(BASE + "/encender", json={"motivo": "x"}, headers=h)).status_code == 403
    assert (await app_client.post(BASE + "/apagar", json={"motivo": "x"}, headers=h)).status_code == 403
    assert "referidos" not in await _settings(vendedor)


async def test_un_cambio_sin_efecto_no_sube_la_version(app_client, tenant_setup, vendedor) -> None:
    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    assert (await app_client.put(BASE, json={"espera_dias": 20}, headers=h)).json()["version"] == 1
    assert (await app_client.put(BASE, json={"espera_dias": 20}, headers=h)).json()["version"] == 1
    assert (await app_client.post(BASE + "/apagar", json={"motivo": "ya estaba"}, headers=h)).json()["version"] == 1
    assert len(await _auditoria(vendedor, "referidos_programa_actualizado")) == 1


async def test_apagar_funciona_aunque_lo_guardado_ya_no_sea_valido(app_client, tenant_setup, vendedor, monkeypatch) -> None:
    from core.config import get_settings

    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    assert (await app_client.post(BASE + "/encender", json={"motivo": "on"}, headers=h)).status_code == 200
    # El master baja el techo del entorno por debajo de lo guardado (empresarial: 18.000).
    monkeypatch.setenv("REFERIDOS_MAX_RECOMPENSA", "5000")
    get_settings.cache_clear()
    off = await app_client.post(BASE + "/apagar", json={"motivo": "abuso"}, headers=h)
    assert off.status_code == 200, off.text
    assert off.json()["activo"] is False
    on = await app_client.post(BASE + "/encender", json={"motivo": "de nuevo"}, headers=h)
    assert on.status_code == 400
    assert on.json()["error"]["code"] == "recompensa_sobre_techo"


async def test_dos_cambios_simultaneos_no_se_pisan(app_client, tenant_setup, vendedor) -> None:
    import asyncio

    h = await api_headers(app_client, tenant_setup[0].id if hasattr(tenant_setup[0], "id") else tenant_setup[0])
    a, b = await asyncio.gather(
        app_client.put(BASE, json={"espera_dias": 21}, headers=h),
        app_client.put(BASE, json={"vigencia_pago_dias": 200}, headers=h),
    )
    assert a.status_code == b.status_code == 200
    assert sorted([a.json()["version"], b.json()["version"]]) == [1, 2]
    final = (await app_client.get(BASE, headers=h)).json()
    assert (final["version"], final["espera_dias"], final["vigencia_pago_dias"]) == (2, 21, 200)
