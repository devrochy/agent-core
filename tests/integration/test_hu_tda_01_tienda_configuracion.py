"""HU-TDA-01 · ADR-0235 · configuración versionada de la tienda, contra la BD real."""

from __future__ import annotations

import asyncio
import copy
import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/pack/commerce/tienda"


@pytest.fixture(scope="module", autouse=True)
async def _packs_registrados() -> None:
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()
    await plugin_manager.sync_registry()


@pytest.fixture(autouse=True)
def _encendida(monkeypatch) -> None:
    from pack_commerce.tienda import direccion

    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "tienda_enabled", True)
    # Aquí casi todas las marcas se llaman «Mi tienda»: cada publicación toma una dirección distinta (HU-TDA-04).
    monkeypatch.setattr(direccion, "normalizar", lambda _texto: f"t{uuid.uuid4().hex[:12]}")


async def _negocio(plan: str = "premium", packs: tuple[str, ...] = ("pack_commerce",)) -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("tda")
    tid, _ = await onboard_tenant(
        name=f"T {slug}", slug=slug, admin_email="admin@local", packs=list(packs), sembrar_ejemplos=False, plan=plan
    )
    return tid


def _config(nombre: str = "Mi tienda", **extra) -> dict:
    return {"marca": {"nombre": nombre}, "bloques": [{"tipo": "portada", "titulo": "Hola"}], **copy.deepcopy(extra)}


async def _guardar(app, h: dict, lock: int, nombre: str = "Mi tienda", **extra):
    return await app.put(f"{URL}/borrador", json={"config": _config(nombre, **extra), "lock_version": lock}, headers=h)


async def _publicada(app, h: dict, nombre: str = "Mi tienda") -> dict:
    d = (await _guardar(app, h, 0, nombre)).json()
    r = await app.post(
        f"{URL}/publicar", json={"version_id": d["draft"]["id"], "lock_version": d["lock_version"]}, headers=h
    )
    assert r.status_code == 200, r.text
    return r.json()


async def _sql(tid: uuid.UUID, sql: str, **params):
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as session:
        r = await session.execute(text(sql), {"t": tid, **params})
        return r.all() if r.returns_rows else r.rowcount


async def _suscripcion(tid: uuid.UUID, **campos) -> None:
    sets = ", ".join(f"{c} = :{c}" for c in campos)
    assert await _sql(tid, f"update tenant_subscriptions set {sets} where tenant_id = :t and deleted_at is null", **campos) == 1


async def _revisar(ahora: datetime) -> dict[str, int]:
    from pack_commerce.jobs import _revisar_tiendas

    return await _revisar_tiendas(ahora)


async def test_guardar_deja_borrador_y_lo_publicado_no_cambia(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    vacia = (await app_client.get(URL, headers=h)).json()
    assert vacia["status"] == "sin_crear" and vacia["lock_version"] == 0 and vacia["included_in_plan"] is True

    r = await _guardar(app_client, h, 0, "Primera")
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "borrador" and r.json()["published"] is None

    pub = await app_client.post(
        f"{URL}/publicar", json={"version_id": r.json()["draft"]["id"], "lock_version": 1}, headers=h
    )
    assert pub.json()["status"] == "publicada" and pub.json()["draft"] is None
    otra = (await _guardar(app_client, h, 2, "Segunda")).json()
    assert otra["published"]["config"]["marca"]["nombre"] == "Primera"
    assert otra["draft"]["config"]["marca"]["nombre"] == "Segunda"
    assert otra["draft"]["base_version_id"] == otra["published"]["id"]
    # Guardar lo mismo no crea otra versión.
    igual = (await _guardar(app_client, h, 3, "Segunda")).json()
    assert igual["draft"]["id"] == otra["draft"]["id"] and igual["lock_version"] == 3


async def test_publicar_la_4_y_volver_a_la_3_conserva_las_dos(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    lock, ids = 0, []
    for n in range(1, 5):
        d = (await _guardar(app_client, h, lock, f"v{n}")).json()
        ids.append(d["draft"]["id"])
        lock = d["lock_version"]
    for i in (2, 3, 2):
        r = await app_client.post(f"{URL}/publicar", json={"version_id": ids[i], "lock_version": lock}, headers=h)
        assert r.status_code == 200, r.text
        lock = r.json()["lock_version"]
    assert r.json()["published"]["number"] == 3 and r.json()["published"]["config"]["marca"]["nombre"] == "v3"
    lista = (await app_client.get(f"{URL}/versiones?limit=3", headers=h)).json()
    assert [v["number"] for v in lista["items"]] == [4, 3, 2] and lista["next_before"] == 2
    assert lista["items"][0]["first_published_at"] and lista["items"][1]["first_published_at"]
    resto = (await app_client.get(f"{URL}/versiones?limit=3&before=2", headers=h)).json()
    assert [v["number"] for v in resto["items"]] == [1] and resto["next_before"] is None
    v4 = await app_client.get(f"{URL}/versiones/{ids[3]}", headers=h)
    assert v4.json()["config"]["marca"]["nombre"] == "v4"


@pytest.mark.parametrize(
    ("extra", "campo"),
    [
        ({"marca": {"nombre": "<script>x</script>"}}, "config.marca.nombre"),
        ({"bloques": [{"tipo": "html"}]}, "config.bloques.0"),
        ({"precio": 10}, "config.precio"),
    ],
)
async def test_contenido_no_permitido_dice_que_campo_falla(app_client, extra: dict, campo: str) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.put(f"{URL}/borrador", json={"config": {**_config(), **extra}, "lock_version": 0}, headers=h)
    assert r.status_code == 422 and list(r.json()["error"]["fields"]) == [campo], r.text
    assert await _sql(tid, "select 1 from pack_commerce_storefronts where tenant_id = :t") == []


async def test_contraste_bajo_se_rechaza_y_propone_color(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    malo = _config(tema={"colores": {"texto": "#aaaaaa"}})
    for r in (
        await app_client.post(f"{URL}/validar", json={"config": malo}, headers=h),
        await app_client.put(f"{URL}/borrador", json={"config": malo, "lock_version": 0}, headers=h),
    ):
        assert r.status_code == 422 and r.json()["error"]["code"] == "contraste_insuficiente"
        [color] = r.json()["error"]["details"]["colores"]
        assert color["campo"] == "config.tema.colores.texto" and color["propuesto"] in r.json()["error"]["fields"][color["campo"]]
    bueno = _config(tema={"colores": {"texto": color["propuesto"]}})
    assert (await app_client.post(f"{URL}/validar", json={"config": bueno}, headers=h)).status_code == 204


async def test_free_guarda_pero_no_publica(app_client) -> None:
    h = await api_headers(app_client, await _negocio("free"))
    d = (await _guardar(app_client, h, 0)).json()
    assert d["included_in_plan"] is False
    r = await app_client.post(f"{URL}/publicar", json={"version_id": d["draft"]["id"], "lock_version": 1}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "plan_feature_not_included"
    assert "Basic" in r.json()["error"]["message"]
    assert (await app_client.get(URL, headers=h)).json()["status"] == "borrador"


async def test_en_mora_no_publica(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    d = (await _guardar(app_client, h, 0)).json()
    await _suscripcion(tid, status="past_due")
    r = await app_client.post(f"{URL}/publicar", json={"version_id": d["draft"]["id"], "lock_version": 1}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "suscripcion_no_vigente"


@pytest.mark.parametrize("pausada", [False, True])
async def test_retiro_a_los_30_dias_y_regreso_igual(app_client, pausada: bool) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    antes = await _publicada(app_client, h)
    if pausada:
        antes = (await app_client.post(f"{URL}/pausar", json={"lock_version": 2}, headers=h)).json()
        assert antes["status"] == "pausada"
    ahora = datetime.now(UTC)
    await _suscripcion(tid, status="past_due")
    await _revisar(ahora)
    await _revisar(ahora + timedelta(days=29, hours=23))
    t = (await app_client.get(URL, headers=h)).json()
    assert t["status"] == antes["status"] and t["ineligible_since"]
    await _revisar(ahora + timedelta(days=30))
    t = (await app_client.get(URL, headers=h)).json()
    assert t["status"] == "retirada" and t["published"] == antes["published"]
    await _suscripcion(tid, status="active")
    await _revisar(ahora + timedelta(days=31))
    t = (await app_client.get(URL, headers=h)).json()
    assert t["status"] == antes["status"] and t["ineligible_since"] is None and t["published"] == antes["published"]


async def test_bajar_a_free_tambien_cuenta_y_ponerse_al_dia_reinicia(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    await _publicada(app_client, h)
    ahora = datetime.now(UTC)
    await _suscripcion(tid, plan_id="free")
    await _revisar(ahora)
    await _suscripcion(tid, plan_id="basic")
    await _revisar(ahora + timedelta(days=20))
    await _suscripcion(tid, plan_id="free")
    await _revisar(ahora + timedelta(days=31))
    assert (await app_client.get(URL, headers=h)).json()["status"] == "publicada"
    await _revisar(ahora + timedelta(days=61))
    assert (await app_client.get(URL, headers=h)).json()["status"] == "retirada"


async def test_pausar_y_reanudar(app_client) -> None:
    h = await api_headers(app_client, await _negocio())
    await _publicada(app_client, h)
    p = await app_client.post(f"{URL}/pausar", json={"lock_version": 2}, headers=h)
    assert p.json()["status"] == "pausada"
    # Publicar otra versión no la abre.
    d = (await _guardar(app_client, h, 3, "Otra")).json()
    r = await app_client.post(f"{URL}/publicar", json={"version_id": d["draft"]["id"], "lock_version": 4}, headers=h)
    assert r.json()["status"] == "pausada" and r.json()["published"]["config"]["marca"]["nombre"] == "Otra"
    r = await app_client.post(f"{URL}/reanudar", json={"lock_version": 5}, headers=h)
    assert r.json()["status"] == "publicada"
    r = await app_client.post(f"{URL}/reanudar", json={"lock_version": 6}, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "estado_invalido"


async def test_dos_personas_a_la_vez_no_se_pisan(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    altas = await asyncio.gather(*(_guardar(app_client, h, 0, f"n{i}") for i in range(4)))
    assert sorted(r.status_code for r in altas) == [200, 409, 409, 409]
    cambios = await asyncio.gather(*(_guardar(app_client, h, 1, f"m{i}") for i in range(4)))
    assert sorted(r.status_code for r in cambios) == [200, 409, 409, 409]
    assert {r.json()["error"]["code"] for r in [*altas, *cambios] if r.status_code == 409} == {"tienda_cambio"}
    assert len(await _sql(tid, "select 1 from pack_commerce_storefront_versions where tenant_id = :t")) == 2


async def test_la_tienda_de_otro_negocio_no_se_ve_ni_se_publica(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    ha, hb = await api_headers(app_client, a), await api_headers(app_client, b)
    de_b = await _publicada(app_client, hb, "De B")
    await _guardar(app_client, ha, 0, "De A")
    version_b = de_b["published"]["id"]
    assert (await app_client.get(f"{URL}/versiones/{version_b}", headers=ha)).status_code == 404
    r = await app_client.post(f"{URL}/publicar", json={"version_id": version_b, "lock_version": 1}, headers=ha)
    assert r.status_code == 404
    assert (await app_client.get(URL, headers=ha)).json()["status"] == "borrador"
    assert (await app_client.get(URL, headers=hb)).json() == de_b
    # Ni con SQL dentro del negocio A: la RLS oculta las filas de B.
    for tabla in ("pack_commerce_storefronts", "pack_commerce_storefront_versions"):
        assert await _sql(a, f"select 1 from {tabla} where tenant_id = :b", b=b) == []


async def test_la_base_no_deja_editar_una_version_ni_cruzar_negocios(app_client) -> None:
    a, b = await _negocio(), await _negocio()
    version_a = (await _publicada(app_client, await api_headers(app_client, a)))["published"]["id"]
    await _publicada(app_client, await api_headers(app_client, b))
    for sql in (
        "update pack_commerce_storefront_versions set config = '{}'::jsonb where tenant_id = :t",
        "delete from pack_commerce_storefront_versions where tenant_id = :t",
        "delete from pack_commerce_storefronts where tenant_id = :t",
    ):
        with pytest.raises(DBAPIError, match="permission denied"):
            await _sql(a, sql)
    with pytest.raises(DBAPIError, match="fk_pack_commerce_storefronts_publicada"):
        await _sql(b, "update pack_commerce_storefronts set published_version_id = :v where tenant_id = :t", v=version_a)


async def test_no_se_inserta_una_tienda_a_nombre_de_otro() -> None:
    a, b = await _negocio(), await _negocio()
    with pytest.raises(DBAPIError, match="row-level security"):
        await _sql(a, "insert into pack_commerce_storefronts (id, tenant_id) values (gen_random_uuid(), :b)", b=b)


async def test_el_cron_revisa_con_el_agente_archivado_y_el_negocio_suspendido(app_client) -> None:
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    antes = await _publicada(app_client, h)
    await _sql(tid, "update agents set status = 'archived' where tenant_id = :t")
    await _sql(tid, "update tenants set status = 'suspended' where id = :t")
    ahora = datetime.now(UTC)
    await _revisar(ahora)
    await _revisar(ahora + timedelta(days=30))
    estado = "select status, published_version_id from pack_commerce_storefronts where tenant_id = :t"
    assert (await _sql(tid, estado))[0].status == "retirada"
    await _sql(tid, "update tenants set status = 'active' where id = :t")
    await _revisar(ahora + timedelta(days=31))
    [fila] = await _sql(tid, estado)
    assert fila.status == "publicada" and str(fila.published_version_id) == antes["published"]["id"]


async def test_apagada_en_la_plataforma_o_sin_comercio(app_client, monkeypatch) -> None:
    from core.config import get_settings

    sin = await api_headers(app_client, await _negocio(packs=()))
    r = await _guardar(app_client, sin, 0)
    assert r.status_code == 409 and r.json()["error"]["code"] == "comercio_inactivo"

    h = await api_headers(app_client, await _negocio())
    await _publicada(app_client, h)
    monkeypatch.setattr(get_settings(), "tienda_enabled", False)
    assert (await app_client.get(URL, headers=h)).json()["enabled"] is False
    assert (await _guardar(app_client, h, 2, "x")).status_code == 404
    assert (await app_client.post(f"{URL}/reanudar", json={"lock_version": 2}, headers=h)).status_code == 404
    # Cerrar siempre se puede.
    assert (await app_client.post(f"{URL}/pausar", json={"lock_version": 2}, headers=h)).status_code == 200


async def test_los_planes_no_anuncian_la_tienda_apagada(app_client, monkeypatch) -> None:
    from core.config import get_settings

    h = await api_headers(app_client, await _negocio())
    for encendida in (True, False):
        monkeypatch.setattr(get_settings(), "tienda_enabled", encendida)
        planes = (await app_client.get("/api/v1/admin/plan", headers=h)).json()["plans"]
        assert planes and all(("tienda" in p["features"]) is encendida for p in planes)


async def test_sin_sesion_no_hay_tienda(app_client) -> None:
    assert (await app_client.get(URL)).status_code == 401
