"""HU-TDA-03 · ADR-0235 (adenda del logo) · subir, publicar y servir el logo, y volver atrás."""

from __future__ import annotations

import base64
import os
import uuid

import pytest
from _api_helpers import api_headers
from test_hu_tda_01_tienda_configuracion import URL as ADMIN
from test_hu_tda_01_tienda_configuracion import _config, _negocio
from test_hu_tda_02_catalogo_publico import CABECERA, FIRMA, PNG, RESTO, URL, _trozo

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


@pytest.fixture(autouse=True)
def _entorno(monkeypatch, tmp_path) -> None:
    from pack_commerce.tienda import publica

    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_enabled", True)
    monkeypatch.setattr(get_settings(), "tenants_root", str(tmp_path))
    ip = f"203.0.113.{uuid.uuid4().int % 250}"
    monkeypatch.setattr(publica, "client_ip", lambda _r: ip)


async def _slug(tid: uuid.UUID) -> str:
    from core.shared.tenant import tenant_scope, tenant_slug

    async with tenant_scope(tid):
        return await tenant_slug(tid) or ""


async def _subir(app, h: dict, contenido: bytes, tipo: str = "image/png"):
    return await app.post(f"{ADMIN}/logo", files={"archivo": ("logo.png", contenido, tipo)}, headers=h)


async def _guardar(app, h: dict, lock: int, logo: str | None):
    marca = {"nombre": "Mi tienda", **({"logo": logo} if logo else {})}
    return await app.put(f"{ADMIN}/borrador", json={"config": _config(marca=marca), "lock_version": lock}, headers=h)


async def _publicar(app, h: dict, slug: str, version: str, lock: int) -> dict:
    cuerpo = {"version_id": version, "lock_version": lock, "subdominio": slug}
    r = await app.post(f"{ADMIN}/publicar", json=cuerpo, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def test_subir_publicar_cambiar_y_volver_atras(app_client) -> None:
    tid = await _negocio()
    h, slug = await api_headers(app_client, tid), await _slug(tid)
    sucio = FIRMA + CABECERA + _trozo(b"tEXt", b"autor secreto") + RESTO
    r = await _subir(app_client, h, sucio)
    assert r.status_code == 201, r.text
    uno = r.json()["logo"]
    assert (await _subir(app_client, h, PNG)).json()["logo"] == uno  # el mismo, ya limpio
    otro = (await _subir(app_client, h, FIRMA + CABECERA + _trozo(b"pHYs", b"\0" * 9) + RESTO)).json()["logo"]
    assert otro != uno

    d = (await _guardar(app_client, h, 0, uno)).json()
    v1 = d["draft"]["id"]
    assert (await _guardar(app_client, h, d["lock_version"], uno)).json()["draft"]["id"] == v1  # igual: no crea versión
    d = await _publicar(app_client, h, slug, v1, d["lock_version"])
    publica = (await app_client.get(f"{URL}/resolver", params={"host": slug})).json()
    assert publica["logo_url"] == f"{URL}/{slug}/logo?v={uno[:12]}"
    r = await app_client.get(publica["logo_url"])
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    igual = await app_client.get(publica["logo_url"], headers={"If-None-Match": r.headers["etag"]})
    assert igual.status_code == 304 and igual.content == b""

    d = (await _guardar(app_client, h, d["lock_version"], otro)).json()
    assert (await app_client.get(f"{URL}/{slug}/logo")).content == PNG  # un borrador no se ve
    d = await _publicar(app_client, h, slug, d["draft"]["id"], d["lock_version"])
    assert (await app_client.get(f"{URL}/{slug}/logo")).content != PNG
    await _publicar(app_client, h, slug, v1, d["lock_version"])
    assert (await app_client.get(f"{URL}/{slug}/logo")).content == PNG


# Imágenes de 8×4 ya hechas: el CI no instala Pillow.
IMAGENES = {
    "image/jpeg": base64.b64decode(
        "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAFA3PEY8MlBGQUZaVVBfeMiCeG5uePWvuZHI////////////////////////////////"
        "////////////////////2wBDAVVaWnhpeOuCguv/////////////////////////////////////////////////////////////"
        "////////////wAARCAAEAAgDASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAAAAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUF"
        "BAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVW"
        "V1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi"
        "4+Tl5ufo6erx8vP09fb3+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAEC"
        "AxEEBSExBhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpjZGVm"
        "Z2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1dbX2Nna4uPk5ebn6Onq"
        "8vP09fb3+Pn6/9oADAMBAAIRAxEAPwCvRRRQSf/Z"
    ),
    "image/webp": base64.b64decode(
        "UklGRi4AAABXRUJQVlA4ICIAAABQAQCdASoIAAQAAUAmJYgABAAAAP74fIP/xv76vKopgAAA"
    ),
}


@pytest.mark.parametrize("tipo", IMAGENES)
async def test_jpeg_y_webp_se_suben_se_guardan_y_se_ven(app_client, tipo: str) -> None:
    imagen = IMAGENES[tipo]
    tid = await _negocio()
    h, slug = await api_headers(app_client, tid), await _slug(tid)
    r = await _subir(app_client, h, imagen, tipo)
    assert r.status_code == 201, r.text
    logo = r.json()["logo"]
    assert (await _subir(app_client, h, imagen, tipo)).json()["logo"] == logo
    r = await _guardar(app_client, h, 0, logo)
    assert r.status_code == 200, r.text
    await _publicar(app_client, h, slug, r.json()["draft"]["id"], r.json()["lock_version"])
    r = await app_client.get(f"{URL}/{slug}/logo")
    assert r.status_code == 200 and r.headers["content-type"] == tipo


async def test_sin_logo_o_sin_archivo_da_404_y_la_tienda_sigue(app_client, tmp_path) -> None:
    tid = await _negocio()
    h, slug = await api_headers(app_client, tid), await _slug(tid)
    d = (await _guardar(app_client, h, 0, None)).json()
    d = await _publicar(app_client, h, slug, d["draft"]["id"], d["lock_version"])
    assert (await app_client.get(f"{URL}/{slug}/logo")).status_code == 404
    assert (await app_client.get(f"{URL}/resolver", params={"host": slug})).json()["logo_url"] is None
    logo = (await _subir(app_client, h, PNG)).json()["logo"]
    d = (await _guardar(app_client, h, d["lock_version"], logo)).json()
    (tmp_path / slug / "marca" / f"{logo}.png").unlink()
    await _publicar(app_client, h, slug, d["draft"]["id"], d["lock_version"])
    assert (await app_client.get(f"{URL}/{slug}/logo")).status_code == 404
    assert (await app_client.get(f"{URL}/{slug}/catalogo")).status_code == 200


async def test_el_logo_de_otro_negocio_no_sirve(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    ha, hb = await api_headers(app_client, a), await api_headers(app_client, b)
    logo = (await _subir(app_client, ha, PNG)).json()["logo"]
    r = await _guardar(app_client, hb, 0, logo)
    assert r.status_code == 422 and r.json()["error"]["code"] == "logo_inexistente"


async def test_archivos_que_no_sirven_y_tope(app_client, monkeypatch) -> None:
    from pack_commerce.tienda import logo

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    svg = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"
    for contenido, tipo in ((svg, "image/svg+xml"), (svg, "image/png"), (b"GIF89a" + b"\0" * 20, "image/gif"),
                            (b"%PDF-1.7", "application/pdf"), (FIRMA + b"\0\0", "image/png"), (PNG + b"\0" * (2 << 20), "image/png")):
        assert (await _subir(app_client, h, contenido, tipo)).status_code == 400, tipo
    monkeypatch.setattr(logo, "MAX_LOGOS", 1)
    assert (await _subir(app_client, h, PNG)).status_code == 201
    assert (await _subir(app_client, h, PNG)).status_code == 201  # repetido: no ocupa otro lugar
    r = await _subir(app_client, h, FIRMA + CABECERA + _trozo(b"pHYs", b"\0" * 9) + RESTO)
    assert r.status_code == 409 and r.json()["error"]["code"] == "logos_al_tope"


async def test_una_configuracion_de_una_version_mas_nueva_se_sigue_viendo(app_client, monkeypatch) -> None:
    """Volver el backend atrás no puede tumbar las tiendas que ya guardaron un campo nuevo."""
    from pack_commerce.tienda import servicio

    original = servicio.para_guardar
    monkeypatch.setattr(servicio, "para_guardar", lambda c: {**original(c), "futuro": {"x": 1}})
    tid = await _negocio()
    h, slug = await api_headers(app_client, tid), await _slug(tid)
    d = (await _guardar(app_client, h, 0, None)).json()
    await _publicar(app_client, h, slug, d["draft"]["id"], d["lock_version"])
    assert (await app_client.get(f"{URL}/{slug}/catalogo")).status_code == 200
    assert (await app_client.get(ADMIN, headers=h)).status_code == 200
