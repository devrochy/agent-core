"""Foto de producto: una `image_key` con `..` no llega a archivos de otro negocio (API real).

Auditoría multi-tenant 2026-10-25: el prefijo `<slug>/productos/` bastaba para colar
`<slug>/productos/../../<otro>/…`, firmar su URL y, al reemplazar la foto, borrarlo.
"""

from __future__ import annotations

import io
import os
import uuid
from pathlib import Path

import pytest
from _api_helpers import api_headers, uniq
from PIL import Image

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]



def _png() -> bytes:
    salida = io.BytesIO()
    Image.new("RGB", (1200, 900), "teal").save(salida, "PNG")
    return salida.getvalue()


PNG = _png()
BASE = "/api/v1/pack/commerce"


@pytest.fixture
def raiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    from core.config import get_settings

    monkeypatch.setenv("TENANTS_ROOT", str(tmp_path))
    get_settings.cache_clear()
    yield tmp_path
    get_settings.cache_clear()


async def _negocio() -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    slug = uniq("foto")
    tid, _ = await onboard_tenant(
        name=f"Foto {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"],
        sembrar_ejemplos=False,
    )
    return tid, slug


async def _subir(app_client, headers: dict[str, str]) -> str:
    r = await app_client.post(f"{BASE}/products/image", headers=headers, files={"archivo": ("a.png", PNG, "image/png")})
    assert r.status_code == 201, r.text
    return r.json()["image_key"]


async def _productos(app_client, headers: dict[str, str]) -> list[dict]:
    r = await app_client.get(f"{BASE}/products", headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


async def test_image_key_con_traversal_se_rechaza_y_no_toca_al_otro_negocio(app_client, raiz: Path) -> None:
    tid_a, slug_a = await _negocio()
    tid_b, _slug_b = await _negocio()
    ha = await api_headers(app_client, tid_a)
    hb = await api_headers(app_client, tid_b)
    key_b = await _subir(app_client, hb)
    archivo_b = raiz / key_b
    assert archivo_b.is_file()

    carpeta_b, nombre_b = key_b.rsplit("/", 1)
    ataque = f"{slug_a}/productos/../../{carpeta_b}/{nombre_b}"
    # Creación: se rechaza.
    r = await app_client.post(f"{BASE}/products", headers=ha, json={"name": "Robado", "price": 1000, "image_key": ataque})
    assert r.status_code == 400 and r.json()["error"]["code"] == "image_key_invalida", r.text
    assert await _productos(app_client, ha) == []

    # Edición: un producto con foto propia no puede cambiarla a la ajena, ni se borra la propia.
    propia = await _subir(app_client, ha)
    r = await app_client.post(f"{BASE}/products", headers=ha, json={"name": "Mio", "price": 1000, "image_key": propia})
    assert r.status_code == 204, r.text
    producto_id = (await _productos(app_client, ha))[0]["id"]
    r = await app_client.post(
        f"{BASE}/products", headers=ha, json={"product_id": producto_id, "name": "Mio", "price": 1000, "image_key": ataque}
    )
    assert r.status_code == 400 and r.json()["error"]["code"] == "image_key_invalida", r.text
    assert (raiz / propia).is_file()
    assert archivo_b.is_file()


async def test_image_key_hostil_ya_guardada_no_se_sirve_ni_se_borra(app_client, raiz: Path) -> None:
    from pack_commerce.models import Product
    from sqlalchemy import select

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid_a, slug_a = await _negocio()
    tid_b, _slug_b = await _negocio()
    ha = await api_headers(app_client, tid_a)
    hb = await api_headers(app_client, tid_b)
    key_b = await _subir(app_client, hb)
    carpeta_b, nombre_b = key_b.rsplit("/", 1)
    ataque = f"{slug_a}/productos/../../{carpeta_b}/{nombre_b}"

    r = await app_client.post(f"{BASE}/products", headers=ha, json={"name": "Viejo", "price": 1000})
    assert r.status_code == 204, r.text
    producto = (await _productos(app_client, ha))[0]
    async with tenant_scope(tid_a):
        async with get_session() as s:
            fila = (await s.execute(select(Product).where(Product.id == uuid.UUID(producto["id"])))).scalar_one()
            fila.image_key = ataque  # dato de antes del arreglo
    # No se firma una URL del archivo ajeno.
    listado = (await _productos(app_client, ha))[0]
    assert listado["image_url"] is None

    # Reemplazar la foto ya no borra el archivo de B.
    propia = await _subir(app_client, ha)
    r = await app_client.post(
        f"{BASE}/products", headers=ha, json={"product_id": producto["id"], "name": "Viejo", "price": 1000, "image_key": propia}
    )
    assert r.status_code == 204, r.text
    assert (raiz / key_b).is_file()
    assert (await _productos(app_client, ha))[0]["image_url"]


async def test_reemplazar_la_foto_propia_borra_la_anterior(app_client, raiz: Path) -> None:
    tid, _slug = await _negocio()
    h = await api_headers(app_client, tid)
    primera = await _subir(app_client, h)
    r = await app_client.post(f"{BASE}/products", headers=h, json={"name": "P", "price": 1000, "image_key": primera})
    assert r.status_code == 204, r.text
    producto_id = (await _productos(app_client, h))[0]["id"]
    segunda = await _subir(app_client, h)
    r = await app_client.post(
        f"{BASE}/products", headers=h, json={"product_id": producto_id, "name": "P", "price": 1000, "image_key": segunda}
    )
    assert r.status_code == 204, r.text
    # Con sus versiones livianas (HU-CRM-30).
    nombre = segunda.rsplit("/", 1)[1]
    assert {a.name for a in (raiz / segunda).parent.iterdir()} == {nombre, f"{nombre}.v320.webp", f"{nombre}.v1080.webp"}


async def _guardar(app_client, headers: dict[str, str], **datos: object) -> None:
    r = await app_client.post(f"{BASE}/products", headers=headers, json={"price": 1000, **datos})
    assert r.status_code == 204, r.text


async def test_una_foto_compartida_no_se_borra_mientras_otro_producto_la_use(app_client, raiz: Path) -> None:
    from pack_commerce.models import Product
    from sqlalchemy import func, update

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid, _slug = await _negocio()
    h = await api_headers(app_client, tid)
    foto = await _subir(app_client, h)
    for nombre in ("A", "B"):
        await _guardar(app_client, h, name=nombre, image_key=foto)
    a, b = await _productos(app_client, h)
    async with tenant_scope(tid), get_session() as s:  # también cuenta un producto archivado
        await s.execute(update(Product).where(Product.id == uuid.UUID(b["id"])).values(deleted_at=func.now()))

    await _guardar(app_client, h, product_id=a["id"], name="A", image_key="")
    assert (raiz / foto).is_file()

    async with tenant_scope(tid), get_session() as s:
        await s.execute(update(Product).where(Product.id == uuid.UUID(b["id"])).values(deleted_at=None))
    await _guardar(app_client, h, product_id=b["id"], name="B", image_key="")
    assert list((raiz / foto).parent.iterdir()) == []


async def test_la_api_entrega_las_versiones_y_solo_del_negocio(app_client, raiz: Path) -> None:
    from pack_commerce.models import Product
    from sqlalchemy import update

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid_a, _ = await _negocio()
    tid_b, _ = await _negocio()
    ha, hb = await api_headers(app_client, tid_a), await api_headers(app_client, tid_b)
    foto_b = await _subir(app_client, hb)
    await _guardar(app_client, ha, name="Con foto", image_key=await _subir(app_client, ha))
    p = (await _productos(app_client, ha))[0]
    assert len({p["image_url"], p["image_url_mini"], p["image_url_grande"]}) == 3
    r = await app_client.get(p["image_url_mini"][p["image_url_mini"].index("/api/v1/") :])
    assert r.status_code == 200 and r.headers["content-type"] == "image/webp"
    assert r.headers["cache-control"] == "private, max-age=86400"
    sync = (await app_client.get("/api/v1/sync/productos", headers=ha)).json()["items"]
    assert "/api/v1/files/" in sync[0]["imagenUrl"]

    # Una versión no puede ser la foto de un producto, ni se firma la foto bien formada de otro negocio.
    for sufijo in (".v320.webp", ".canal.jpg"):
        r = await app_client.post(
            f"{BASE}/products", headers=ha, json={"name": "X", "price": 1, "image_key": f"{p['image_key']}{sufijo}"}
        )
        assert r.status_code == 400 and r.json()["error"]["code"] == "image_key_invalida"
    async with tenant_scope(tid_a), get_session() as s:
        await s.execute(update(Product).where(Product.tenant_id == tid_a).values(image_key=foto_b))
    p = (await _productos(app_client, ha))[0]
    assert p["image_url"] is p["image_url_mini"] is p["image_url_grande"] is None
    sync = (await app_client.get("/api/v1/sync/productos", headers=ha)).json()["items"]
    assert sync[0]["imagenUrl"] is None


async def test_una_imagen_que_no_se_puede_leer_se_rechaza(app_client, raiz: Path) -> None:
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    falsa = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    r = await app_client.post(f"{BASE}/products/image", headers=h, files={"archivo": ("a.png", falsa, "image/png")})
    assert r.status_code == 400 and r.json()["error"]["code"] == "imagen_ilegible", r.text
    assert not (raiz / slug / "productos").exists()


async def test_un_producto_sin_el_archivo_de_su_foto_se_puede_editar(app_client, raiz: Path) -> None:
    tid, _slug = await _negocio()
    h = await api_headers(app_client, tid)
    foto = await _subir(app_client, h)
    await _guardar(app_client, h, name="P", image_key=foto)
    (raiz / foto).unlink()
    p = (await _productos(app_client, h))[0]
    assert p["image_url"] is None and p["image_key"] == foto
    await _guardar(app_client, h, product_id=p["id"], name="Otro nombre", image_key=foto)
    assert (await _productos(app_client, h))[0]["name"] == "Otro nombre"


async def test_el_agente_envia_la_copia_jpeg_de_una_foto_webp(
    app_client, raiz: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """El panel ve la original; `consultar_inventario` adjunta la copia para los canales (HU-CRM-30)."""
    from pack_commerce.skills import CatalogSkill

    from core.almacenamiento import firmas
    from core.config import get_settings
    from core.mcp.types import ToolContext
    from core.shared.tenant import tenant_scope

    # La foto solo se adjunta si su URL es https.
    monkeypatch.setattr(get_settings(), "public_base_url", "https://api.ejemplo.com")
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    salida = io.BytesIO()
    Image.new("RGB", (1200, 900), "teal").save(salida, "WEBP")
    r = await app_client.post(
        f"{BASE}/products/image", headers=h, files={"archivo": ("a.webp", salida.getvalue(), "image/webp")}
    )
    assert r.status_code == 201, r.text
    key = r.json()["image_key"]
    r = await app_client.post(
        f"{BASE}/products", headers=h, json={"name": "Taza", "price": 1000, "stock": 1, "sku": "TZ-1", "image_key": key}
    )
    assert r.status_code == 204, r.text

    ctx = ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key="t", channel="whatsapp")
    async with tenant_scope(tid):
        resultado = await CatalogSkill().consultar_inventario({"sku": "TZ-1"}, ctx)
    assert key.startswith(f"{slug}/productos/")
    assert firmas.verificar(resultado["_image_url"].rsplit("/", 1)[1]) == f"{key}.canal.jpg"
    (producto,) = await _productos(app_client, h)
    assert firmas.verificar(producto["image_url"].rsplit("/", 1)[1]) == key

    # Al quitar la foto se va también la copia.
    assert (raiz / f"{key}.canal.jpg").is_file()
    await _guardar(app_client, h, product_id=producto["id"], name="Taza", image_key="")
    assert list((raiz / key).parent.iterdir()) == []
