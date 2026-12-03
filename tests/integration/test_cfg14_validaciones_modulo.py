"""HU-CFG-14 (SPEC-37): `GET/PUT /api/v1/admin/settings/guardrails`.

Gherkin: apagar una validación de un módulo guarda solo esa, sin tocar las de otros módulos ni el resto de
la configuración; un módulo no activo o una validación ajena responden 422; los interruptores del verificador
no se pueden apagar; un colaborador de solo lectura ve pero no cambia; el guardado de identidad los limpia.
"""

from __future__ import annotations

import os

import pytest
from _api_helpers import api_headers, uniq

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,  # subconjunto de las PRs a develop (ADR-0120)
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/admin/settings/guardrails"
PASSWORD = "Colab-Validaciones-2026!"
COBRANZA = "cob_promesa_check"
AGENDA = "calendar_completion_check"


async def _negocio(*, packs: list[str]):
    from _habilidades import onboard_tenant

    slug = uniq("cfg14")
    tid, _ = await onboard_tenant(
        name=f"N {slug}", slug=slug, persona={"tone": "cercano"}, packs=packs, admin_email="admin@local"
    )
    return tid


async def _estado(app_client, headers) -> dict[str, bool]:
    r = await app_client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    return {g["name"]: g["disabled"] for g in r.json()["guardrails"]}


async def test_apagar_una_validacion_del_modulo_no_toca_las_de_otro(app_client) -> None:
    tid = await _negocio(packs=["pack_cobranza", "pack_calendar"])
    h = await api_headers(app_client, tid)
    assert not any((await _estado(app_client, h)).values())

    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": [COBRANZA]})
    assert r.status_code == 200, r.text
    estado = await _estado(app_client, h)
    assert estado[COBRANZA] is True
    assert estado[AGENDA] is False

    # Apagar la de Agenda conserva la de Cobranza.
    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_calendar", "disabled": [AGENDA]})
    assert r.status_code == 200, r.text
    estado = await _estado(app_client, h)
    assert estado[COBRANZA] is True and estado[AGENDA] is True

    # Encender las de Cobranza (lista vacía) no toca Agenda.
    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": []})
    assert r.status_code == 200, r.text
    estado = await _estado(app_client, h)
    assert estado[COBRANZA] is False and estado[AGENDA] is True


async def test_el_resto_de_la_configuracion_no_cambia(app_client) -> None:
    tid = await _negocio(packs=["pack_cobranza"])
    h = await api_headers(app_client, tid)
    antes = (await app_client.get("/api/v1/admin/settings", headers=h)).json()["identity"]
    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": [COBRANZA]})
    assert r.status_code == 200, r.text
    despues = (await app_client.get("/api/v1/admin/settings", headers=h)).json()["identity"]
    assert despues["disabled_guardrails"] == [COBRANZA]
    assert {k: v for k, v in despues.items() if k != "disabled_guardrails"} == {
        k: v for k, v in antes.items() if k != "disabled_guardrails"
    }


async def test_un_modulo_no_activo_o_una_validacion_ajena_responden_422(app_client) -> None:
    tid = await _negocio(packs=["pack_cobranza"])
    h = await api_headers(app_client, tid)
    sin_modulo = await app_client.put(URL, headers=h, json={"plugin_id": "pack_calendar", "disabled": [AGENDA]})
    assert sin_modulo.status_code == 422, sin_modulo.text
    ajena = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": [AGENDA]})
    assert ajena.status_code == 422, ajena.text
    assert (await _estado(app_client, h))[COBRANZA] is False


async def test_los_interruptores_del_verificador_no_se_pueden_apagar(app_client) -> None:
    tid = await _negocio(packs=["pack_cobranza"])
    h = await api_headers(app_client, tid)
    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": ["verificador_montos"]})
    assert r.status_code == 422, r.text
    assert "verificador_montos" not in await _estado(app_client, h)


async def test_guardar_la_identidad_limpia_los_interruptores_guardados_de_antes(app_client) -> None:
    from sqlalchemy import select

    from core.db.models import AppSettings
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio(packs=["pack_cobranza"])
    h = await api_headers(app_client, tid)
    # Fila antigua: el negocio los había apagado cuando todavía se podía.
    async with tenant_scope(tid):
        async with get_session() as session:
            fila = (await session.execute(select(AppSettings).where(AppSettings.tenant_id == tid))).scalar_one()
            fila.behavior_config = {**dict(fila.behavior_config or {}), "disabled_guardrails": ["verificador_links", COBRANZA]}

    identidad = (await app_client.get("/api/v1/admin/settings", headers=h)).json()["identity"]
    # La lectura ya no los muestra.
    assert identidad["disabled_guardrails"] == [COBRANZA]
    cuerpo = {**identidad, "disabled_guardrails": ["verificador_links", COBRANZA]}
    r = await app_client.put("/api/v1/admin/settings/identity", headers=h, json=cuerpo)
    assert r.status_code == 200, r.text
    assert r.json()["disabled_guardrails"] == [COBRANZA]
    async with tenant_scope(tid):
        async with get_session() as session:
            fila = (await session.execute(select(AppSettings).where(AppSettings.tenant_id == tid))).scalar_one()
            assert fila.behavior_config["disabled_guardrails"] == [COBRANZA]


async def test_un_colaborador_de_solo_lectura_ve_pero_no_cambia(app_client) -> None:
    from core.admin.auth import hash_password
    from core.db.models import Admin, AdminPermission, TenantUser
    from core.db.session import get_session

    tid = await _negocio(packs=["pack_cobranza"])
    email = f"{uniq('colab')}@example.test"
    async with get_session() as session:
        admin = Admin(email=email, password_hash=hash_password(PASSWORD), role="colaborador")
        session.add(admin)
        await session.flush()
        session.add(TenantUser(tenant_id=tid, admin_id=admin.id, role="colaborador"))
        session.add(AdminPermission(admin_id=admin.id, section="settings", access="read", tenant_id=tid))
    h = await api_headers(app_client, tid, email=email, password=PASSWORD)
    assert (await app_client.get(URL, headers=h)).status_code == 200
    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": [COBRANZA]})
    assert r.status_code == 403, r.text


async def test_un_negocio_no_ve_ni_cambia_las_validaciones_de_otro(app_client) -> None:
    a = await _negocio(packs=["pack_cobranza"])
    b = await _negocio(packs=["pack_cobranza"])
    ha, hb = await api_headers(app_client, a), await api_headers(app_client, b)
    r = await app_client.put(URL, headers=ha, json={"plugin_id": "pack_cobranza", "disabled": [COBRANZA]})
    assert r.status_code == 200, r.text
    # B sigue con todo encendido, y su PUT no cambia lo de A.
    assert (await _estado(app_client, hb))[COBRANZA] is False
    r = await app_client.put(URL, headers=hb, json={"plugin_id": "pack_cobranza", "disabled": []})
    assert r.status_code == 200, r.text
    assert (await _estado(app_client, ha))[COBRANZA] is True


async def test_guardar_la_identidad_sin_la_lista_no_pisa_las_validaciones_apagadas(app_client) -> None:
    tid = await _negocio(packs=["pack_cobranza"])
    h = await api_headers(app_client, tid)
    r = await app_client.put(URL, headers=h, json={"plugin_id": "pack_cobranza", "disabled": [COBRANZA]})
    assert r.status_code == 200, r.text

    identidad = (await app_client.get("/api/v1/admin/settings", headers=h)).json()["identity"]
    sin_lista = {k: v for k, v in identidad.items() if k != "disabled_guardrails"}
    r = await app_client.put("/api/v1/admin/settings/identity", headers=h, json={**sin_lista, "assistant_name": "Sofía"})
    assert r.status_code == 200, r.text
    assert r.json()["assistant_name"] == "Sofía"
    # Ausente = no cambiar: lo que se apagó desde el módulo sigue apagado.
    assert r.json()["disabled_guardrails"] == [COBRANZA]

    # Una lista explícita (aun vacía) sí las fija, como antes.
    r = await app_client.put("/api/v1/admin/settings/identity", headers=h, json={**identidad, "disabled_guardrails": []})
    assert r.status_code == 200, r.text
    assert r.json()["disabled_guardrails"] == []
