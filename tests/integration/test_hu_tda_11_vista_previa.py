"""HU-TDA-11 · ADR-0235 (adenda 2026-12-30) · ver una versión de la tienda sin publicarla, contra la BD real."""

from __future__ import annotations

import io
import os
import time
import uuid
from decimal import Decimal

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
HOST = {"host": "vista-previa"}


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
    ip = f"ip-{uuid.uuid4().hex}"
    monkeypatch.setattr(publica, "client_ip", lambda _r: ip)


async def _negocio(plan: str = "premium") -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("tda11")
    tid, _ = await onboard_tenant(
        name=f"T {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"], sembrar_ejemplos=False, plan=plan
    )
    return tid


async def _guardar(app, h: dict, lock: int, marca: str, logo: str | None = None) -> dict:
    config = {
        "marca": {"nombre": marca, "logo": logo},
        "bloques": [{"tipo": "portada", "titulo": "Hola"}, {"tipo": "pie", "visible": False}],
        "asistente": {"activo": True},
    }
    r = await app.put(f"{ADMIN}/borrador", json={"config": config, "lock_version": lock}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def _token(app, h: dict, version_id: str) -> str:
    r = await app.post(f"{ADMIN}/versiones/{version_id}/vista-previa", headers=h)
    assert r.status_code == 201, r.text
    base, _, token = r.json()["url"].rpartition("/")
    assert base == "https://vista-previa.solvershub.site"
    return token


async def _ver(app, token: str, ruta: str = "resolver", **params):
    return await app.get(f"{URL}/{ruta}", params=params or HOST, headers={"X-Vista-Previa": token})


async def _sql(tid: uuid.UUID, sql: str, **params):
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        await session.execute(text(sql), {"t": tid, **params})


async def _producto(tid: uuid.UUID, nombre: str) -> str:
    from pack_commerce.models import Product, ProductVariant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        p = Product(tenant_id=tid, name=nombre)
        session.add(p)
        await session.flush()
        session.add(ProductVariant(tenant_id=tid, product_id=p.id, sku=uniq("s"), price=Decimal("21000")))
        return str(p.id)


async def test_un_borrador_nunca_publicado_se_ve_completo_y_sin_compra(app_client) -> None:
    tid = await _negocio(plan="free")
    h = await api_headers(app_client, tid)
    producto = await _producto(tid, "Café de altura")
    d = await _guardar(app_client, h, 0, "Borrador")
    token = await _token(app_client, h, d["draft"]["id"])

    r = await _ver(app_client, token)
    t = r.json()
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert t["config"]["marca"]["nombre"] == "Borrador" and t["version_id"] == d["draft"]["id"]
    assert [b["tipo"] for b in t["config"]["bloques"]] == ["portada"]  # lo oculto tampoco se ve aquí
    assert t["subdominio"] == "vista-previa" and t["redirige_a"] is None
    assert t["compra"] is None and t["asistente_url"] is None

    for ruta in ("vista-previa/catalogo", f"vista-previa/productos/{producto}"):
        r = await _ver(app_client, token, ruta, orden="nombre")
        assert r.status_code == 200 and r.headers["cache-control"] == "no-store", r.text
        assert "Café de altura" in r.text
    # Verla no la publica.
    ahora = (await app_client.get(ADMIN, headers=h)).json()
    assert ahora["status"] == "borrador" and ahora["lock_version"] == d["lock_version"]


async def test_muestra_la_version_del_enlace_y_no_la_publicada(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    nombre = f"t{uuid.uuid4().hex[:12]}"
    d = await _guardar(app_client, h, 0, "Primera")
    cuerpo = {"version_id": d["draft"]["id"], "lock_version": d["lock_version"], "subdominio": nombre}
    d = (await app_client.post(f"{ADMIN}/publicar", json=cuerpo, headers=h)).json()
    d = await _guardar(app_client, h, d["lock_version"], "Segunda")
    token = await _token(app_client, h, d["draft"]["id"])
    assert (await _ver(app_client, token)).json()["config"]["marca"]["nombre"] == "Segunda"
    # El token manda sobre la dirección; sin él, la dirección da lo publicado.
    assert (await _ver(app_client, token, host=nombre)).json()["config"]["marca"]["nombre"] == "Segunda"
    publica = await app_client.get(f"{URL}/resolver", params={"host": nombre})
    assert publica.json()["config"]["marca"]["nombre"] == "Primera"

    solo = (await app_client.get(f"{ADMIN}/versiones", params={"publicadas": True}, headers=h)).json()["items"]
    assert [v["number"] for v in solo] == [1]
    assert len((await app_client.get(f"{ADMIN}/versiones", headers=h)).json()["items"]) == 2


async def test_token_alterado_vencido_o_de_otro_proposito_da_el_404_unico(app_client, monkeypatch) -> None:
    from core.almacenamiento import firmas

    h = await api_headers(app_client, await _negocio())
    d = await _guardar(app_client, h, 0, "Mi tienda")
    token = await _token(app_client, h, d["draft"]["id"])
    clave, vence, firma = token.split(".")
    ids = firmas.verificar(token).split(":")[1:]
    otra = ":".join(["tienda.vista_previa", ids[0], ids[1], uuid.uuid4().hex])
    malos = {
        "alterado": f"{clave}.{int(vence) + 60}.{firma}",
        "vencido": firmas.firmar(firmas.verificar(token), -1),
        "de un archivo": firmas.firmar("marca/x/logo.png", 60),
        "ids que no son": firmas.firmar("tienda.vista_previa:a:b:c", 60),
        "otra versión": firmas.firmar(otra, 60),
        "basura": "x",
    }
    for caso, malo in malos.items():
        r = await _ver(app_client, malo)
        assert r.status_code == 404 and r.headers["cache-control"] == "no-store", caso
    # Y no abre archivos.
    assert (await app_client.get(f"/api/v1/files/{token}")).status_code == 404
    # Vence de verdad, no solo en el papel.
    ahora = time.time()
    monkeypatch.setattr(time, "time", lambda: ahora + 3601)
    assert (await _ver(app_client, token)).status_code == 404


async def test_probar_tokens_se_queda_sin_cupo(app_client) -> None:
    codigos = [(await _ver(app_client, f"x{i}")).status_code for i in range(32)]
    assert codigos[0] == 404 and codigos[-1] == 429


async def test_no_cruza_negocios(app_client) -> None:
    from core.almacenamiento import firmas

    uno, dos = await _negocio(), await _negocio()
    h1, h2 = await api_headers(app_client, uno), await api_headers(app_client, dos)
    ajeno = await _producto(dos, "De otro negocio")
    d1, d2 = await _guardar(app_client, h1, 0, "Uno"), await _guardar(app_client, h2, 0, "Dos")
    r = await app_client.post(f"{ADMIN}/versiones/{d2['draft']['id']}/vista-previa", headers=h1)
    assert r.status_code == 404
    token = await _token(app_client, h1, d1["draft"]["id"])
    assert "De otro negocio" not in (await _ver(app_client, token, "vista-previa/catalogo", orden="nombre")).text
    assert (await _ver(app_client, token, f"vista-previa/productos/{ajeno}")).status_code == 404
    # Ni con una firma buena se mezcla el negocio de uno con la versión de otro.
    p, negocio, tienda, _ = firmas.verificar(token).split(":")
    mezcla = firmas.firmar(":".join([p, negocio, tienda, uuid.UUID(d2["draft"]["id"]).hex]), 60)
    assert (await _ver(app_client, mezcla)).status_code == 404


@pytest.mark.parametrize("cierre", ["apagada", "suspendido", "sin_comercio"])
async def test_deja_de_abrir_si_el_negocio_ya_no_puede(app_client, monkeypatch, cierre: str) -> None:
    from core.agents import instalaciones_agente
    from core.config import get_settings

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    token = await _token(app_client, h, (await _guardar(app_client, h, 0, "Mi tienda"))["draft"]["id"])
    assert (await _ver(app_client, token)).status_code == 200
    if cierre == "apagada":
        monkeypatch.setattr(get_settings(), "tienda_enabled", False)
    elif cierre == "suspendido":
        await _sql(tid, "update tenants set status = 'suspended' where id = :t")
    else:

        async def _ninguno(_tid):
            return set()

        monkeypatch.setattr(instalaciones_agente, "packs_del_negocio", _ninguno)
    assert (await _ver(app_client, token)).status_code == 404


async def test_con_el_token_no_se_compra(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    token = await _token(app_client, h, (await _guardar(app_client, h, 0, "Mi tienda"))["draft"]["id"])
    cabeceras = {"X-Vista-Previa": token, "X-Pedido-Token": "x"}
    carrito = {"renglones": [{"variante_id": str(uuid.uuid4()), "cantidad": 1}]}
    r = await app_client.post(f"{URL}/vista-previa/cotizar", json=carrito, headers=cabeceras)
    assert r.status_code == 404, r.text
    assert (await app_client.get(f"{URL}/vista-previa/pedidos/estado", headers=cabeceras)).status_code == 404


async def test_el_logo_se_ve_en_el_panel_y_en_la_vista_previa(app_client) -> None:
    from PIL import Image

    h = await api_headers(app_client, await _negocio())
    imagen = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(imagen, "PNG")
    r = await app_client.post(f"{ADMIN}/logo", files={"archivo": ("l.png", imagen.getvalue(), "image/png")}, headers=h)
    assert r.status_code == 201, r.text
    d = await _guardar(app_client, h, 0, "Con logo", logo=r.json()["logo"])
    en_panel = "/api/v1/files/" + d["draft"]["logo_url"].rpartition("/")[2]
    assert (await app_client.get(en_panel)).headers["content-type"] == "image/png"
    token = await _token(app_client, h, d["draft"]["id"])
    logo = await _ver(app_client, token, "vista-previa/logo", v="1")
    assert logo.status_code == 200 and logo.headers["cache-control"] == "no-store"


async def test_nadie_toma_la_direccion_de_la_vista_previa(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    d = await _guardar(app_client, h, 0, "Vista previa")
    r = await app_client.post(
        f"{ADMIN}/publicar", json={"version_id": d["draft"]["id"], "lock_version": d["lock_version"]}, headers=h
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "subdominio_no_disponible"
