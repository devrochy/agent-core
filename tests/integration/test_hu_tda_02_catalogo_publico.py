"""HU-TDA-02 · ADR-0235 §3-4 · API pública de catálogo de la tienda, contra la BD real."""

from __future__ import annotations

import os
import uuid
import zlib
from datetime import UTC, datetime

import pytest
from _api_helpers import uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/pack/pack_commerce/tienda"


def _trozo(tipo: bytes, dato: bytes) -> bytes:
    return len(dato).to_bytes(4, "big") + tipo + dato + zlib.crc32(tipo + dato).to_bytes(4, "big")


FIRMA = b"\x89PNG\r\n\x1a\n"
CABECERA = _trozo(b"IHDR", b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00")
RESTO = _trozo(b"IDAT", zlib.compress(b"\x00\xff\x00\x00")) + _trozo(b"IEND", b"")
PNG = FIRMA + CABECERA + RESTO


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


@pytest.fixture(autouse=True)
def _entorno(monkeypatch, tmp_path) -> None:
    """Tienda encendida, archivos en una carpeta temporal y una IP por prueba (los cupos no se cruzan)."""
    from pack_commerce.tienda import publica

    from core import almacenamiento
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_enabled", True)
    monkeypatch.setattr(almacenamiento, "tenants_root", lambda: tmp_path)
    monkeypatch.setattr(almacenamiento, "carpeta_del_tenant", lambda slug: tmp_path / slug)
    ip = f"ip-{uuid.uuid4().hex}"
    monkeypatch.setattr(publica, "client_ip", lambda _r: ip)


async def _sql(tid: uuid.UUID, sql: str, **params):
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        r = await session.execute(text(sql), {"t": tid, **params})
        return r.all() if r.returns_rows else r.rowcount


async def _negocio(*, config: dict | None = None, publicar: bool = True) -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant
    from pack_commerce.tienda import servicio
    from pack_commerce.tienda.configuracion import ConfigTienda

    from core.shared.tenant import tenant_scope

    slug = uniq("tda2")
    tid, _ = await onboard_tenant(
        name=f"T {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"], sembrar_ejemplos=False, plan="premium"
    )
    datos = {"marca": {"nombre": slug}, "bloques": [{"tipo": "portada", "titulo": "Hola"}], **(config or {})}
    async with tenant_scope(tid):
        e = await servicio.guardar_borrador(tid, ConfigTienda.model_validate(datos), lock_version=0, autor=None)
        if publicar:
            assert e.tienda and e.borrador
            await servicio.publicar(tid, e.borrador.id, lock_version=e.tienda.lock_version, autor=None)
    return tid, slug


async def _producto(tid: uuid.UUID, nombre: str, variantes: list[dict], **campos) -> tuple[str, list[str]]:
    from pack_commerce.models import Inventory, Product, ProductVariant

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        p = Product(name=nombre, **campos)
        s.add(p)
        await s.flush()
        ids = []
        for v in variantes:
            fila = ProductVariant(
                product_id=p.id,
                sku=f"SKU-SECRETO-{uuid.uuid4().hex}",
                price=v.get("precio", 1000),
                attributes=v.get("atributos", {}),
                active=v.get("activa", True),
            )
            s.add(fila)
            await s.flush()
            if v.get("stock") is not None:
                s.add(Inventory(variant_id=fila.id, stock_quantity=v["stock"]))
            ids.append(str(fila.id))
        return str(p.id), ids


async def test_catalogo_solo_activos_y_exactamente_estos_campos(app_client) -> None:
    tid, slug = await _negocio()
    pid, (s, m, _inactiva) = await _producto(
        tid,
        "Camisa",
        [
            {"precio": 20000, "stock": 7731, "atributos": {"talla": "S"}},
            {"precio": 25000.5, "stock": 2, "atributos": {"talla": "M"}},
            {"precio": 1, "stock": 9, "activa": False},
        ],
        ally_id=uuid.uuid4(),
        description="De algodón",
    )
    await _producto(tid, "Sin variantes activas", [{"activa": False, "stock": 5}])
    await _producto(tid, "Borrado", [{"stock": 5}], deleted_at=datetime.now(UTC))
    r = await app_client.get(f"{URL}/{slug}/catalogo")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "public, max-age=60"
    camisa = {
        "id": pid,
        "nombre": "Camisa",
        "descripcion": "De algodón",
        "categoria_id": None,
        "foto_url": None,
        "precio_desde": "20000.00",
        "precio_hasta": "25000.50",
        "disponibilidad": "disponible",
        "variantes": [
            {"id": s, "atributos": {"talla": "S"}, "precio": "20000.00", "disponibilidad": "disponible"},
            {"id": m, "atributos": {"talla": "M"}, "precio": "25000.50", "disponibilidad": "pocas_unidades"},
        ],
    }
    assert r.json() == {"moneda": "COP", "categorias": [], "productos": [camisa], "siguiente": None}
    assert "SKU-SECRETO" not in r.text and "7731" not in r.text and "ally" not in r.text and str(tid) not in r.text
    uno = await app_client.get(f"{URL}/{slug}/productos/{pid}")
    assert uno.json() == {"moneda": "COP", "producto": camisa}


async def test_todo_lo_que_no_se_puede_mostrar_da_el_mismo_404(app_client, monkeypatch) -> None:
    from core.config import get_settings

    async def pedir(slug: str) -> tuple:
        salidas = set()
        for ruta in (
            f"{slug}/catalogo",
            f"resolver?host={slug}",
            f"{slug}/productos/{uuid.uuid4()}",
            f"{slug}/fotos/{uuid.uuid4()}",
        ):
            r = await app_client.get(f"{URL}/{ruta}")
            salidas.add((r.status_code, r.text, r.headers.get("cache-control"), tuple(sorted(r.headers))))
        assert len(salidas) == 1, (slug, salidas)
        return salidas.pop()

    from pack_commerce.tienda import publica

    monkeypatch.setattr(publica, "_FALLOS", 1000)
    esperado = await pedir("no-existe-ninguna")
    assert esperado[0] == 404 and esperado[2] == "no-store"
    _, borrador = await _negocio(publicar=False)
    assert await pedir(borrador) == esperado
    for estado, extra in (("pausada", ""), ("retirada", ", ineligible_since = now(), retired_from = 'publicada'")):
        tid, slug = await _negocio()
        await _sql(tid, f"update pack_commerce_storefronts set status = '{estado}'{extra} where tenant_id = :t")
        assert await pedir(slug) == esperado
    tid, slug = await _negocio()
    await _sql(tid, "update tenants set status = 'suspended' where id = :t")
    assert await pedir(slug) == esperado
    tid, slug = await _negocio()
    assert await _sql(tid, "update pack_installations set status = 'disabled' where tenant_id = :t and pack_id = 'pack_commerce'")
    assert await pedir(slug) == esperado
    for raro in ("app", "Ñandú", "a" * 64, "termina-"):
        assert await pedir(raro) == esperado
    _, slug = await _negocio()
    monkeypatch.setattr(get_settings(), "tienda_enabled", False)
    assert await pedir(slug) == esperado


async def test_en_mora_la_vitrina_sigue(app_client) -> None:
    tid, slug = await _negocio()
    assert await _sql(
        tid, "update tenant_subscriptions set status = 'past_due' where tenant_id = :t and deleted_at is null"
    )
    assert (await app_client.get(f"{URL}/{slug}/catalogo")).status_code == 200


async def test_un_negocio_no_ve_nada_del_otro(app_client, tmp_path) -> None:
    a, slug_a = await _negocio()
    b, slug_b = await _negocio()
    for slug in (slug_a, slug_b):
        (tmp_path / slug / "productos").mkdir(parents=True)
        (tmp_path / slug / "productos" / "x.png").write_bytes(PNG)
    de_b, _ = await _producto(b, "De B", [{"stock": 3}], image_key=f"{slug_b}/productos/x.png")
    for ruta in ("productos", "fotos"):
        assert (await app_client.get(f"{URL}/{slug_b}/{ruta}/{de_b}")).status_code == 200
        assert (await app_client.get(f"{URL}/{slug_a}/{ruta}/{de_b}")).status_code == 404
    assert (await app_client.get(f"{URL}/{slug_a}/catalogo?ids={de_b}")).json()["productos"] == []
    # Una clave de archivo que apunta a la carpeta de otro negocio no abre nada.
    intruso, _ = await _producto(a, "De A", [{"stock": 3}], image_key=f"{slug_b}/productos/x.png")
    assert (await app_client.get(f"{URL}/{slug_a}/fotos/{intruso}")).status_code == 404


async def test_la_foto_no_vence_y_sale_sin_metadatos(app_client, tmp_path) -> None:
    tid, slug = await _negocio()
    carpeta = tmp_path / slug / "productos"
    carpeta.mkdir(parents=True)
    (carpeta / "x.png").write_bytes(FIRMA + CABECERA + _trozo(b"tEXt", b"GPS 5.07,-75.5") + RESTO)
    pid, _ = await _producto(tid, "Con foto", [{"stock": 3}], image_key=f"{slug}/productos/x.png")
    url = (await app_client.get(f"{URL}/{slug}/productos/{pid}")).json()["producto"]["foto_url"]
    assert url.startswith(f"{URL}/{slug}/fotos/{pid}?v=")
    r = await app_client.get(url)
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff" and "immutable" not in r.headers["cache-control"]
    igual = await app_client.get(url, headers={"If-None-Match": r.headers["etag"]})
    assert igual.status_code == 304 and igual.content == b""
    # Una página vieja, con la versión anterior en la dirección, muestra la foto nueva y no un hueco.
    (carpeta / "y.png").write_bytes(PNG)
    (carpeta / "x.png").unlink()
    await _sql(tid, "update pack_commerce_products set image_key = :k where tenant_id = :t", k=f"{slug}/productos/y.png")
    assert (await app_client.get(url)).status_code == 200


async def test_paginas_orden_categorias_destacados_y_agotados(app_client) -> None:
    from pack_commerce.models import Category

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, slug = await _negocio(config={"catalogo": {"mostrar_agotados": False, "orden": "precio_asc"}})
    async with tenant_scope(tid), get_session() as s:
        ropa = Category(name="Ropa")
        oculta = Category(name="Oculta", active=False)
        s.add_all([ropa, oculta])
        await s.flush()
        gorras = Category(name="Gorras", parent_id=ropa.id)
        s.add(gorras)
        await s.flush()
        ropa_id, gorras_id, oculta_id = ropa.id, gorras.id, oculta.id
    ids = {}
    for i, (nombre, cat) in enumerate([("e", ropa_id), ("d", gorras_id), ("c", oculta_id), ("b", None), ("a", None)]):
        ids[nombre], _ = await _producto(tid, nombre, [{"precio": 1000, "stock": i + 1}], category_id=cat)
    agotado, _ = await _producto(tid, "agotado", [{"precio": 1, "stock": 0}, {"precio": 1}])

    async def nombres(consulta: str = "") -> list[str]:
        r = await app_client.get(f"{URL}/{slug}/catalogo?{consulta}")
        assert r.status_code == 200, r.text
        return [p["nombre"] for p in r.json()["productos"]]

    # Todos al mismo precio: el desempate no repite ni salta ninguno entre páginas.
    vistos: list[str] = []
    cursor = ""
    while True:
        d = (await app_client.get(f"{URL}/{slug}/catalogo?limit=2{cursor}")).json()
        vistos += [p["nombre"] for p in d["productos"]]
        if d["siguiente"] is None:
            break
        cursor = f"&cursor={d['siguiente']}"
    assert sorted(vistos) == ["a", "b", "c", "d", "e"]
    assert await nombres("orden=nombre") == ["a", "b", "c", "d", "e"]
    assert await nombres("orden=recientes") == ["a", "b", "c", "d", "e"]
    assert sorted(await nombres(f"categoria={ropa_id}")) == ["d", "e"]
    assert await nombres(f"categoria={gorras_id}") == ["d"]
    assert await nombres(f"categoria={oculta_id}") == []
    assert await nombres(f"ids={ids['c']}&ids={uuid.uuid4()}&ids={ids['a']}") == ["c", "a"]
    d = (await app_client.get(f"{URL}/{slug}/catalogo")).json()
    assert {c["nombre"]: c["padre_id"] for c in d["categorias"]} == {"Ropa": None, "Gorras": str(ropa_id)}
    assert next(p for p in d["productos"] if p["nombre"] == "c")["categoria_id"] is None
    # El enlace de un producto agotado sigue abriendo.
    r = await app_client.get(f"{URL}/{slug}/productos/{agotado}")
    assert r.json()["producto"]["disponibilidad"] == "agotado"
    assert (await app_client.get(f"{URL}/{slug}/catalogo?cursor=roto")).status_code == 400


async def test_resolver_da_lo_publicado_sin_secciones_ocultas(app_client) -> None:
    from pack_commerce.tienda import servicio
    from pack_commerce.tienda.configuracion import ConfigTienda

    from core.shared.tenant import tenant_scope

    bloques = [{"tipo": "portada", "titulo": "Hola"}, {"tipo": "anuncio", "texto": "Texto que oculté", "visible": False}]
    tid, slug = await _negocio(config={"bloques": bloques})
    async with tenant_scope(tid):
        nueva = ConfigTienda.model_validate({"marca": {"nombre": "Borrador nuevo"}, "bloques": bloques})
        await servicio.guardar_borrador(tid, nueva, lock_version=2, autor=None)
    for host in (slug, f"{slug}.solvershub.site", f"{slug.upper()}.SolversHub.site.:443"):
        r = await app_client.get(f"{URL}/resolver", params={"host": host})
        assert r.status_code == 200, (host, r.text)
        d = r.json()
        assert set(d) == {"subdominio", "tienda_id", "version_id", "logo_url", "redirige_a", "asistente_url", "marca_propia", "compra", "config"} and d["subdominio"] == slug
        assert d["compra"] is None and d["config"]["marca"]["nombre"] == slug
        assert [b["tipo"] for b in d["config"]["bloques"]] == ["portada"]
        assert "oculté" not in r.text and str(tid) not in r.text
    assert (await app_client.get(f"{URL}/resolver", params={"host": f"{slug}.otro.site"})).status_code == 404


async def test_cupos_por_tienda_e_ip_y_por_fallos(app_client, monkeypatch) -> None:
    from pack_commerce.tienda import publica

    _, a = await _negocio()
    tid_b, b = await _negocio()
    monkeypatch.setattr(publica, "_LECTURAS", 3)
    codigos = [(await app_client.get(f"{URL}/{a}/catalogo")).status_code for _ in range(4)]
    assert codigos == [200, 200, 200, 429]
    # El cupo de A no toca el de B, ni el de las fotos de A.
    assert (await app_client.get(f"{URL}/{b}/catalogo")).status_code == 200
    assert (await app_client.get(f"{URL}/{a}/fotos/{uuid.uuid4()}")).status_code == 404
    monkeypatch.setattr(publica, "_LECTURAS", 100)
    monkeypatch.setattr(publica, "_FALLOS", 2)
    codigos = [(await app_client.get(f"{URL}/nada-{i}/catalogo")).status_code for i in range(3)]
    assert codigos == [404, 404, 429]
    # Quien probó direcciones al azar no pierde una tienda que sí existe.
    assert (await app_client.get(f"{URL}/{b}/catalogo")).status_code == 200
    # Y si esa tienda se cierra, responde igual que una dirección inexistente.
    await _sql(tid_b, "update pack_commerce_storefronts set status = 'pausada' where tenant_id = :t")
    assert (await app_client.get(f"{URL}/{b}/catalogo")).status_code == 429


async def test_no_se_puede_escribir(app_client) -> None:
    _, slug = await _negocio()
    for metodo in ("post", "put", "patch", "delete"):
        assert (await getattr(app_client, metodo)(f"{URL}/{slug}/catalogo")).status_code == 405
