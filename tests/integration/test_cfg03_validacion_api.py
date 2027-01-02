"""HU-CFG-03 (SPEC-37): `PUT /identity` rechaza con 422 lo que el registro no acepta y no escribe nada."""

from __future__ import annotations

import os

import pytest
from _api_helpers import admin_password, api_headers, uniq

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/admin/settings"


async def _negocio():
    from _habilidades import onboard_tenant

    slug = uniq("cfg03")
    tid, _ = await onboard_tenant(name=f"N {slug}", slug=slug, persona={"tone": "cercano"}, admin_email="admin@local")
    return tid


async def _identidad(app_client, headers) -> dict:
    r = await app_client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["identity"]


FUERA_DE_RANGO = [
    ("guardrail_max_retries", 6),
    ("difficulty_long_message_threshold", 49),
    ("difficulty_turnos_sin_resolver_threshold", 21),
    ("difficulty_score_threshold", 11),
    ("auto_escalate_after_turns", 21),
    ("persona_warmth", 6),
    ("persona_max_length", 10001),
]


async def test_fuera_de_rango_responde_422_con_el_campo_y_no_escribe(app_client) -> None:
    headers = await api_headers(app_client, await _negocio())
    antes = await _identidad(app_client, headers)
    for campo, valor in FUERA_DE_RANGO:
        r = await app_client.put(f"{URL}/identity", headers=headers, json={**antes, campo: valor})
        assert r.status_code == 422, (campo, r.text)
        assert campo in r.json()["error"]["fields"], (campo, r.text)
    assert await _identidad(app_client, headers) == antes


async def test_valor_desconocido_responde_422_con_la_lista_valida(app_client) -> None:
    headers = await api_headers(app_client, await _negocio())
    antes = await _identidad(app_client, headers)
    r = await app_client.put(f"{URL}/identity", headers=headers, json={**antes, "debounce_mode": "xyz"})
    assert r.status_code == 422, r.text
    mensaje = r.json()["error"]["fields"]["debounce_mode"]
    assert "inmediato, corto, rapido, natural, pausado" in mensaje
    assert (await _identidad(app_client, headers))["debounce_mode"] == antes["debounce_mode"]


async def test_en_rango_y_valor_valido_guardan_y_son_por_negocio(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    ha, hb = await api_headers(app_client, a), await api_headers(app_client, b)
    antes_b = await _identidad(app_client, hb)
    ident_a = await _identidad(app_client, ha)
    r = await app_client.put(
        f"{URL}/identity",
        headers=ha,
        json={**ident_a, "debounce_mode": "corto", "difficulty_score_threshold": 10, "guardrail_max_retries": 5},
    )
    assert r.status_code == 200, r.text
    guardado = r.json()
    assert (guardado["debounce_mode"], guardado["difficulty_score_threshold"], guardado["guardrail_max_retries"]) == ("corto", 10, 5)
    assert await _identidad(app_client, hb) == antes_b


async def test_una_fila_vieja_fuera_de_rango_se_lee_normalizada_y_se_puede_guardar(app_client) -> None:
    """Un `behavior_config`/`escalation_config` escrito por un script con valores raros no deja al dueño sin
    poder guardar: la lectura devuelve lo que aplica el runtime y reenviarlo no da 422."""
    from sqlalchemy import select

    from core.db.models import AppSettings
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    async with tenant_scope(tid), get_session() as s:
        fila = (await s.execute(select(AppSettings).where(AppSettings.tenant_id == tid))).scalar_one()
        fila.behavior_config = {
            **dict(fila.behavior_config or {}),
            "difficulty_score_threshold": 999,
            "guardrail_max_retries": "abc",
            "debounce_mode": "xyz",
            "split_style": "zzz",
        }
        fila.escalation_config = {**dict(fila.escalation_config or {}), "auto_escalate_after_turns": 500}
    headers = await api_headers(app_client, tid)
    leida = await _identidad(app_client, headers)
    assert leida["difficulty_score_threshold"] == 10
    assert leida["guardrail_max_retries"] == 1
    assert leida["auto_escalate_after_turns"] == 20
    # El runtime trata lo desconocido como «sin espera» y 3 burbujas: eso es lo que se muestra.
    assert (leida["debounce_mode"], leida["split_style"]) == ("inmediato", "pocos_cortos")

    r = await app_client.put(f"{URL}/identity", headers=headers, json=leida)
    assert r.status_code == 200, r.text


async def test_lo_que_rechazan_los_valores_por_defecto_trae_el_campo_y_no_escribe(app_client) -> None:
    """Pasa el modelo del PUT pero no `DefaultsDelNegocio` (tope de frases prohibidas): 422 con la clave del formulario."""
    headers = await api_headers(app_client, await _negocio())
    antes = await _identidad(app_client, headers)
    r = await app_client.put(
        f"{URL}/identity",
        headers=headers,
        json={**antes, "assistant_name": "Otro nombre", "persona_forbidden": [f"frase {i}" for i in range(101)]},
    )
    assert r.status_code == 422, r.text
    assert r.json()["error"]["fields"] == {"persona_forbidden": "Máximo 100 elementos."}
    assert await _identidad(app_client, headers) == antes


async def _cookie_del_panel(app_client, tid) -> dict[str, str]:
    r = await app_client.post("/admin/login", data={"email": "admin@local", "password": admin_password()})
    assert r.status_code == 303, r.text
    sesion = r.headers["set-cookie"].split(";")[0]
    r = await app_client.post("/admin/switch-tenant", headers={"Cookie": sesion}, data={"tenant_id": str(tid)})
    negocio = next(c.split(";")[0] for c in r.headers.get_list("set-cookie") if "ac_tenant" in c)
    return {"Cookie": f"{sesion}; {negocio}"}


async def test_el_formulario_del_panel_con_persona_invalida_no_guarda_a_medias(app_client) -> None:
    """Antes avisaba «personalidad inválida» pero confirmaba el nombre y el resto de la configuración."""
    tid = await _negocio()
    headers, cookie = await api_headers(app_client, tid), await _cookie_del_panel(app_client, tid)
    url = "/admin/configuracion/asistente"
    r = await app_client.post(url, headers=cookie, data={"assistant_name": "Válido", "persona_tone": "formal"})
    antes = await _identidad(app_client, headers)
    assert (antes["assistant_name"], antes["persona_tone"]) == ("Válido", "formal"), r.headers["location"]

    r = await app_client.post(
        url, headers=cookie, data={"assistant_name": "Otro", "persona_tone": "gritón", "escalation_keywords": "gerente"}
    )
    assert r.status_code == 303 and "persona.tone" in r.headers["location"]
    assert await _identidad(app_client, headers) == antes
