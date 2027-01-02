"""HU-TDA-05 · ADR-0235 (adenda del asistente) · el chat web dentro de la tienda, contra la BD real."""

from __future__ import annotations

import os
import uuid

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

ADMIN = "/api/v1/pack/commerce/tienda"
URL = "/api/pack/pack_commerce/tienda"
CHAT = "/api/v1/public/web-chat"
LANDING = "https://landing.example"


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


@pytest.fixture(autouse=True)
def _entorno(monkeypatch) -> None:
    from pack_commerce.tienda import publica

    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_enabled", True)
    monkeypatch.setattr(get_settings(), "landing_base_url", LANDING + "/")
    ip = f"ip-{uuid.uuid4().hex}"
    monkeypatch.setattr(publica, "client_ip", lambda _r: ip)


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("tda5")
    tid, _ = await onboard_tenant(
        name=f"T {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium"
    )
    return tid


async def _widget(tid: uuid.UUID, origenes: list[str], **extra) -> str:
    """Guarda el chat web como lo hace Configuración. Devuelve su clave pública."""
    from core.db.session import get_session
    from core.gateway import chat_web_conexion
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        config, _, _ = await chat_web_conexion.guardar_widget(
            s, tid, **{"enabled": True, "allowed_origins": origenes, **extra}
        )
    return config["key"]


async def _origenes(tid: uuid.UUID) -> tuple[list[str], list[str]]:
    """Los sitios permitidos en las dos copias: la conexión y `app_settings`."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        c = await s.execute(text(
            "select settings->'allowed_origins' from channel_connections "
            "where tenant_id = :t and type_id = 'webchat' and deleted_at is null"), {"t": tid})
        a = await s.execute(text(
            "select web_chat_config->'allowed_origins' from app_settings where tenant_id = :t and deleted_at is null"),
            {"t": tid})
        return c.scalar_one(), a.scalar_one()


async def _publicar(app, h: dict, nombre: str, asistente: dict | None, lock: int = 0) -> dict:
    config = {"marca": {"nombre": nombre}, "bloques": [{"tipo": "portada", "titulo": "Hola"}]}
    if asistente is not None:
        config["asistente"] = asistente
    r = await app.put(f"{ADMIN}/borrador", json={"config": config, "lock_version": lock}, headers=h)
    assert r.status_code == 200, r.text
    d = r.json()
    r = await app.post(
        f"{ADMIN}/publicar", json={"version_id": d["draft"]["id"], "lock_version": d["lock_version"]}, headers=h
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _chat(app, nombre: str) -> str | None:
    r = await app.get(f"{URL}/resolver", params={"host": f"{nombre}.solvershub.site"})
    assert r.status_code == 200, r.text
    return r.json()["asistente_url"]


async def _sitios_auditados(tid: uuid.UUID) -> list[list[str]]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        r = await s.execute(text(
            "select input->'sitios_del_chat' from audit_log where tenant_id = :t and input ? 'sitios_del_chat' order by created_at"),
            {"t": tid})
        return list(r.scalars())


def _nombre() -> str:
    return f"t{uuid.uuid4().hex[:12]}"


async def test_publicar_encendido_abre_el_chat_sin_borrar_sitios(app_client) -> None:
    tid, n = await _negocio(), _nombre()
    clave = await _widget(tid, ["https://mi-web.example"])
    h = await api_headers(app_client, tid)
    d = await _publicar(app_client, h, n, {"activo": True, "etiqueta": "Pregúntanos"})
    esperados = ["https://mi-web.example", f"https://{n}.solvershub.site", LANDING]
    assert await _origenes(tid) == (esperados, esperados)
    assert d["asistente_visible"] is True
    assert await _chat(app_client, n) == f"{LANDING}/w/{clave}?embed=1&tienda={n}"
    assert await _sitios_auditados(tid) == [esperados[1:]]
    # La landing arma con esta lista quién puede incrustar la página.
    assert (await app_client.get(f"{CHAT}/{clave}/config")).json()["allowed_origins"] == esperados
    # Publicar otra vez no los repite.
    await _publicar(app_client, h, n, {"activo": True, "etiqueta": "Otro"}, lock=d["lock_version"])
    assert (await _origenes(tid))[0] == esperados


async def test_el_mensaje_enviado_desde_la_landing_se_acepta_y_desde_otro_sitio_no(app_client) -> None:
    tid, n = await _negocio(), _nombre()
    clave = await _widget(tid, [])
    cuerpo = {"visitor_id": f"v-{uuid.uuid4().hex}", "content": "hola"}

    async def enviar(origen: str) -> int:
        return (await app_client.post(f"{CHAT}/{clave}/messages", json=cuerpo, headers={"origin": origen})).status_code

    assert await enviar(LANDING) == 403  # un chat solo de pruebas
    await _publicar(app_client, await api_headers(app_client, tid), n, {"activo": True})
    assert await enviar(LANDING) in (200, 202)
    assert await enviar("https://otro.example") == 403


@pytest.mark.parametrize("asistente", [None, {"activo": False}])
async def test_apagado_no_abre_nada(app_client, asistente) -> None:
    tid, n = await _negocio(), _nombre()
    await _widget(tid, [])
    d = await _publicar(app_client, await api_headers(app_client, tid), n, asistente)
    assert d["asistente_visible"] is False
    assert await _chat(app_client, n) is None
    assert await _origenes(tid) == ([], [])


async def test_guardar_un_borrador_no_abre_el_chat(app_client) -> None:
    tid = await _negocio()
    await _widget(tid, [])
    config = {"marca": {"nombre": "X"}, "bloques": [{"tipo": "portada", "titulo": "Hola"}], "asistente": {"activo": True}}
    h = await api_headers(app_client, tid)
    assert (await app_client.put(f"{ADMIN}/borrador", json={"config": config, "lock_version": 0}, headers=h)).status_code == 200
    assert await _origenes(tid) == ([], [])


async def test_sin_chat_web_se_publica_igual_y_sin_boton(app_client) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, n = await _negocio(), _nombre()
    async with tenant_scope(tid), get_session() as s:
        hay = await s.execute(text("select count(*) from channel_connections where tenant_id = :t and type_id = 'webchat'"), {"t": tid})
        assert hay.scalar_one() == 0
    d = await _publicar(app_client, await api_headers(app_client, tid), n, {"activo": True})
    assert d["status"] == "publicada" and d["asistente_visible"] is False
    assert await _chat(app_client, n) is None


async def test_el_boton_se_va_cuando_el_chat_no_responderia(app_client) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, n = await _negocio(), _nombre()
    await _widget(tid, [])
    await _publicar(app_client, await api_headers(app_client, tid), n, {"activo": True})
    suyos = (await _origenes(tid))[0]
    assert await _chat(app_client, n)
    await _widget(tid, suyos, enabled=False)
    assert await _chat(app_client, n) is None
    for falta in (suyos[:1], suyos[1:]):  # el dueño quitó uno en Configuración
        await _widget(tid, falta)
        assert await _chat(app_client, n) is None
    await _widget(tid, suyos)
    assert await _chat(app_client, n)
    async with tenant_scope(tid), get_session() as s:
        await s.execute(text("update tenant_subscriptions set status = 'past_due' where tenant_id = :t and deleted_at is null"), {"t": tid})
    assert await _chat(app_client, n) is None  # la vitrina sigue abierta: `_chat` exige 200


async def test_turnstile_del_negocio_se_conserva(app_client) -> None:
    tid, n = await _negocio(), _nombre()
    clave = await _widget(tid, [], turnstile_site_key="0xSITIO", turnstile_secret="secreto-de-prueba")
    await _publicar(app_client, await api_headers(app_client, tid), n, {"activo": True})
    c = (await app_client.get(f"{CHAT}/{clave}/config")).json()
    assert c["turnstile"] is True and c["turnstile_site_key"] == "0xSITIO"
    assert await _chat(app_client, n)


async def test_cambiar_de_direccion_agrega_la_nueva(app_client) -> None:
    tid, n, otro = await _negocio(), _nombre(), _nombre()
    await _widget(tid, [])
    h = await api_headers(app_client, tid)
    d = await _publicar(app_client, h, n, {"activo": True})
    r = await app_client.put(f"{ADMIN}/subdominio", json={"subdominio": otro, "lock_version": d["lock_version"]}, headers=h)
    assert r.status_code == 200, r.text
    assert (await _origenes(tid))[0] == [f"https://{n}.solvershub.site", LANDING, f"https://{otro}.solvershub.site"]
    assert await _chat(app_client, otro)


async def test_publicar_una_tienda_no_toca_el_chat_de_otro_negocio(app_client) -> None:
    a, b, n = await _negocio(), await _negocio(), _nombre()
    clave_a = await _widget(a, [])
    clave_b = await _widget(b, ["https://b.example"])
    await _publicar(app_client, await api_headers(app_client, a), n, {"activo": True})
    assert (await _origenes(b)) == (["https://b.example"], ["https://b.example"])
    url = await _chat(app_client, n)
    assert url and clave_a in url and clave_b not in url


async def test_en_test_el_sitio_no_lleva_la_ruta(app_client, monkeypatch) -> None:
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_url", "https://tienda-test.solvershub.site/{subdominio}")
    tid, n = await _negocio(), _nombre()
    await _widget(tid, [])
    await _publicar(app_client, await api_headers(app_client, tid), n, {"activo": True})
    assert (await _origenes(tid))[0] == ["https://tienda-test.solvershub.site", LANDING]


async def test_publicar_sobre_una_pausada_no_abre_el_chat_hasta_reanudar(app_client) -> None:
    tid, n = await _negocio(), _nombre()
    await _widget(tid, [])
    h = await api_headers(app_client, tid)
    d = await _publicar(app_client, h, n, None)
    d = (await app_client.post(f"{ADMIN}/pausar", json={"lock_version": d["lock_version"]}, headers=h)).json()
    d = await _publicar(app_client, h, n, {"activo": True}, lock=d["lock_version"])
    assert d["status"] == "pausada" and await _origenes(tid) == ([], [])
    r = await app_client.post(f"{ADMIN}/reanudar", json={"lock_version": d["lock_version"]}, headers=h)
    assert r.status_code == 200 and r.json()["asistente_visible"] is True
    assert (await _origenes(tid))[0] == [f"https://{n}.solvershub.site", LANDING]


async def test_resolver_no_retiene_una_conexion_mientras_pide_otra(app_client, monkeypatch) -> None:
    """Es una ruta pública: con sesiones anidadas, unas pocas visitas a la vez dejarían sin conexiones a todos."""
    import contextlib

    from pack_commerce.tienda import servicio

    from core.billing import enforcement

    abiertas = 0
    real, operativo = servicio.get_session, enforcement.is_tenant_operational

    @contextlib.asynccontextmanager
    async def contada():
        nonlocal abiertas
        async with real() as s:
            abiertas += 1
            try:
                yield s
            finally:
                abiertas -= 1

    vistas: list[int] = []

    async def revisa(tid):
        vistas.append(abiertas)
        return await operativo(tid)

    tid, n = await _negocio(), _nombre()
    await _widget(tid, [])
    await _publicar(app_client, await api_headers(app_client, tid), n, {"activo": True})
    monkeypatch.setattr(servicio, "get_session", contada)
    monkeypatch.setattr(enforcement, "is_tenant_operational", revisa)
    assert await _chat(app_client, n)
    assert vistas == [0]
