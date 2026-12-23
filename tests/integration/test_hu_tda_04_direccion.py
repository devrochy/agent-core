"""HU-TDA-04 · ADR-0235 (adenda 2026-12-23) · la dirección de la tienda, contra la BD real."""

from __future__ import annotations

import asyncio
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


def _nombre() -> str:
    return f"t{uuid.uuid4().hex[:12]}"


async def _negocio(slug: str | None = None, plan: str = "premium") -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    slug = slug or uniq("tda4")
    tid, _ = await onboard_tenant(
        name=f"T {slug}", slug=slug, admin_email="admin@local", packs=["pack_commerce"], sembrar_ejemplos=False, plan=plan
    )
    return tid, slug


async def _borrador(app, h: dict, marca: str, lock: int = 0) -> dict:
    config = {"marca": {"nombre": marca}, "bloques": [{"tipo": "portada", "titulo": "Hola"}]}
    r = await app.put(f"{ADMIN}/borrador", json={"config": config, "lock_version": lock}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def _publicar(app, h: dict, d: dict, **extra):
    cuerpo = {"version_id": (d["draft"] or d["published"])["id"], "lock_version": d["lock_version"], **extra}
    return await app.post(f"{ADMIN}/publicar", json=cuerpo, headers=h)


async def _abierta(app, marca: str) -> tuple[uuid.UUID, dict, dict]:
    tid, _ = await _negocio()
    h = await api_headers(app, tid)
    r = await _publicar(app, h, await _borrador(app, h, marca))
    assert r.status_code == 200, r.text
    return tid, h, r.json()


async def _cambiar(app, h: dict, nombre: str, lock: int):
    return await app.put(f"{ADMIN}/subdominio", json={"subdominio": nombre, "lock_version": lock}, headers=h)


async def _resolver(app, nombre: str):
    return await app.get(f"{URL}/resolver", params={"host": f"{nombre}.solvershub.site"})


async def _sql(tid: uuid.UUID, sql: str, **params):
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        r = await session.execute(text(sql), {"t": tid, **params})
        return r.all() if r.returns_rows else r.rowcount


async def test_al_publicar_toma_la_direccion_de_su_marca(app_client) -> None:
    n = _nombre()
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    d = await _borrador(app_client, h, f"Panadería {n}")
    assert d["subdominio"] is None and d["url"] is None
    assert (await _resolver(app_client, f"panaderia-{n}")).status_code == 404
    d = (await _publicar(app_client, h, d)).json()
    assert d["subdominio"] == f"panaderia-{n}" and d["url"] == f"https://panaderia-{n}.solvershub.site"
    r = await _resolver(app_client, f"panaderia-{n}")
    assert r.status_code == 200 and r.json()["redirige_a"] is None
    assert r.headers["cache-control"] == "public, max-age=60"
    # El slug ya no es una dirección.
    assert (await _resolver(app_client, slug)).status_code == 404
    # Publicar otra vez, aunque cambie la marca, no la mueve.
    d = (await _publicar(app_client, h, await _borrador(app_client, h, "Otra marca", d["lock_version"]))).json()
    assert d["subdominio"] == f"panaderia-{n}"
    r = await _publicar(app_client, h, d, subdominio=_nombre())
    assert r.status_code == 409 and r.json()["error"]["code"] == "ya_tiene_direccion"


@pytest.mark.parametrize("nombre", ["app", "www", "api", "pagos", "kibana", "mi-solvershub", "solvers-hub", "caja-test"])
async def test_nombre_reservado_se_rechaza_con_alternativas(app_client, nombre: str) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    d = await _borrador(app_client, h, "Mi tienda")
    r = await _publicar(app_client, h, d, subdominio=nombre)
    e = r.json()["error"]
    assert r.status_code == 409 and e["code"] == "subdominio_no_disponible"
    assert nombre not in e["details"]["alternativas"]
    if "solver" not in nombre:
        assert len(e["details"]["alternativas"]) == 3
    # No se publicó nada ni se movió el candado.
    ahora = (await app_client.get(ADMIN, headers=h)).json()
    assert ahora["status"] == "borrador" and ahora["lock_version"] == d["lock_version"]


@pytest.mark.parametrize("nombre", ["-cafe", "cafe-", "ca fe", "café", "a.b", "xn--caf-dma", "a" * 64, "../x"])
async def test_nombre_que_no_sirve_como_direccion(app_client, nombre: str) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    r = await _publicar(app_client, h, await _borrador(app_client, h, "Mi tienda"), subdominio=nombre)
    assert r.status_code == 422 and r.json()["error"]["code"] == "subdominio_invalido", r.text


async def test_nombre_de_otra_tienda_o_slug_de_otro_negocio(app_client) -> None:
    n = _nombre()
    await _abierta(app_client, n)
    otro, slug_otro = await _negocio()
    await _sql(otro, "update tenants set status = 'suspended' where id = :t")
    _, h, d = await _abierta(app_client, _nombre())
    for tomado in (n, slug_otro):  # también el de un negocio suspendido
        r = await _cambiar(app_client, h, tomado, d["lock_version"])
        e = r.json()["error"]
        assert r.status_code == 409 and e["code"] == "subdominio_no_disponible"
        assert e["details"]["alternativas"][0] == f"{tomado}-tienda"
    libre = (await app_client.get(f"{ADMIN}/subdominio/disponible", params={"nombre": n}, headers=h)).json()
    assert libre["disponible"] is False and f"{n}-tienda" in libre["alternativas"]


async def test_dos_negocios_piden_el_mismo_nombre_a_la_vez(app_client) -> None:
    n = _nombre()
    pares = []
    for _ in range(4):
        tid, _s = await _negocio()
        h = await api_headers(app_client, tid)
        pares.append((h, await _borrador(app_client, h, "Mi tienda")))
    rs = await asyncio.gather(*(_publicar(app_client, h, d, subdominio=n) for h, d in pares))
    assert sorted(r.status_code for r in rs) == [200, 409, 409, 409]
    ganadora = next(r.json() for r in rs if r.status_code == 200)
    assert (await _resolver(app_client, n)).json()["version_id"] == ganadora["published"]["id"]


async def test_cambiar_de_nombre_redirige_y_nadie_mas_lo_toma(app_client) -> None:
    viejo, nuevo = _nombre(), _nombre()
    _, h, d = await _abierta(app_client, viejo)
    r = await _cambiar(app_client, h, nuevo, d["lock_version"])
    assert r.status_code == 200 and r.json()["subdominio"] == nuevo
    assert (await _cambiar(app_client, h, _nombre(), d["lock_version"])).json()["error"]["code"] == "tienda_cambio"
    d = r.json()
    r = await _resolver(app_client, viejo)
    assert r.json()["redirige_a"] == f"https://{nuevo}.solvershub.site" and r.json()["subdominio"] == nuevo
    assert r.headers["cache-control"] == "no-store"
    assert (await _resolver(app_client, nuevo)).json()["redirige_a"] is None
    assert (await app_client.get(f"{URL}/{viejo}/catalogo")).status_code == 200
    _, h2, d2 = await _abierta(app_client, _nombre())
    assert (await _cambiar(app_client, h2, viejo, d2["lock_version"])).status_code == 409
    # Volver a la anterior: la redirección se invierte, sin ciclo.
    d = (await _cambiar(app_client, h, viejo, d["lock_version"])).json()
    assert (await _resolver(app_client, viejo)).json()["redirige_a"] is None
    assert (await _resolver(app_client, nuevo)).json()["redirige_a"] == f"https://{viejo}.solvershub.site"
    # Pausada, ninguna de las dos delata que existe.
    await app_client.post(f"{ADMIN}/pausar", json={"lock_version": d["lock_version"]}, headers=h)
    cuerpos = {(await _resolver(app_client, x)).text for x in (viejo, nuevo, _nombre())}
    assert len(cuerpos) == 1


async def test_tope_de_direcciones_y_volver_no_gasta(app_client) -> None:
    primero, ajeno = _nombre(), _nombre()
    await _abierta(app_client, ajeno)
    _, h, d = await _abierta(app_client, primero)
    for _ in range(4):
        d = (await _cambiar(app_client, h, _nombre(), d["lock_version"])).json()
    for nombre in (_nombre(), ajeno):  # sin cupo, la respuesta no dice cuál está libre
        r = await _cambiar(app_client, h, nombre, d["lock_version"])
        assert r.status_code == 409 and r.json()["error"]["code"] == "direcciones_al_tope"
    assert (await _cambiar(app_client, h, primero, d["lock_version"])).json()["subdominio"] == primero


async def test_el_slug_de_otro_negocio_no_cruza_archivos_ni_catalogo(app_client, monkeypatch) -> None:
    """B nace con un slug igual a la dirección de A: el catálogo y las carpetas siguen siendo de A."""
    from pack_commerce.tienda import publica

    n = _nombre()
    tid_a, _, _ = await _abierta(app_client, n)
    tid_b, _ = await _negocio(slug=n)
    t = await publica.resolver_tienda(n)
    assert t is not None and t.tenant_id == tid_a != tid_b
    clave = "x/productos/a.png"
    vistos: list[str] = []

    async def _clave(tenant_id, _p):
        assert tenant_id == tid_a
        return clave

    monkeypatch.setattr(publica.catalogo, "clave_de_foto", _clave)
    monkeypatch.setattr(publica, "_leer_foto", lambda _k, slug: vistos.append(slug))
    await app_client.get(f"{URL}/{n}/fotos/{uuid.uuid4()}")
    [(slug_a,)] = await _sql(tid_a, "select slug from tenants where id = :t")
    assert vistos == [slug_a] and slug_a != n


async def test_un_negocio_no_ve_ni_cambia_direcciones_de_otro(app_client) -> None:
    from sqlalchemy.exc import DBAPIError

    n = _nombre()
    tid_a, _, _ = await _abierta(app_client, n)
    tid_b, _ = await _negocio()
    tabla = "pack_commerce_storefront_subdomains"
    assert await _sql(tid_b, f"select 1 from {tabla} where name = :n", n=n) == []
    assert await _sql(tid_b, f"update {tabla} set is_current = false where name = :n", n=n) == 0
    for sql in (
        f"delete from {tabla} where name = :n",
        f"update {tabla} set name = 'otro' where name = :n",
        "delete from storefront_reserved_names where name = :n",
        "update storefront_reserved_names set name = 'otro' where name = :n",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            await _sql(tid_a, sql, n=n)


async def test_purgar_el_negocio_no_libera_su_nombre(app_client) -> None:
    from core.tenants import deactivate_tenant, purge_tenant

    n = _nombre()
    tid, slug = await _negocio()
    h = await api_headers(app_client, tid)
    assert (await _publicar(app_client, h, await _borrador(app_client, h, n))).status_code == 200
    await deactivate_tenant(slug)
    assert (await _resolver(app_client, n)).status_code == 404
    await purge_tenant(slug, f"ELIMINAR {slug}")
    _, h2, d2 = await _abierta(app_client, _nombre())
    assert (await _cambiar(app_client, h2, n, d2["lock_version"])).status_code == 409


async def test_disponible_exige_editar_y_solo_consulta(app_client) -> None:
    n = _nombre()
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.get(f"{ADMIN}/subdominio/disponible", params={"nombre": f"Café {n}!"}, headers=h)
    assert r.json() == {
        "subdominio": f"cafe-{n}", "url": f"https://cafe-{n}.solvershub.site", "disponible": True, "alternativas": []
    }
    assert await _sql(tid, "select 1 from storefront_reserved_names where name = :n", n=f"cafe-{n}") == []
    vacio = (await app_client.get(f"{ADMIN}/subdominio/disponible", params={"nombre": "¡!"}, headers=h)).json()
    assert vacio["disponible"] is False and vacio["url"] is None and vacio["alternativas"]
    assert (await app_client.get(f"{ADMIN}/subdominio/disponible", params={"nombre": n})).status_code == 401


async def test_probar_nombres_tiene_un_solo_cupo(app_client) -> None:
    _, h, d = await _abierta(app_client, _nombre())
    tid, _ = await _negocio()
    h2 = await api_headers(app_client, tid)
    d2 = await _borrador(app_client, h2, "Mi tienda")
    for cab in (h, h2):
        for _ in range(60):
            await app_client.get(f"{ADMIN}/subdominio/disponible", params={"nombre": "x"}, headers=cab)
    assert (await _cambiar(app_client, h, _nombre(), d["lock_version"])).status_code == 429
    assert (await _publicar(app_client, h2, d2, subdominio=_nombre())).status_code == 429


async def test_en_test_la_direccion_va_en_la_ruta(app_client, monkeypatch) -> None:
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_url", "https://tienda-test.solvershub.site/{subdominio}")
    n = _nombre()
    _, _, d = await _abierta(app_client, n)
    assert d["url"] == f"https://tienda-test.solvershub.site/{n}"
    assert (await app_client.get(f"{URL}/resolver", params={"host": n})).status_code == 200
