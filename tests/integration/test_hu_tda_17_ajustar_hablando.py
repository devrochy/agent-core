"""HU-TDA-17 · ADR-0235 · ajustar la tienda hablando, contra la BD real y con la IA simulada."""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from _api_helpers import api_headers, uniq
from test_hu_tda_14_crear_con_ia import (  # noqa: F401 (fixtures y ayudantes de la historia anterior)
    BUENA,
    GEN,
    RESPUESTAS,
    TABLA,
    URL,
    _abrir,
    _codigo,
    _elegir,
    _generada,
    _guardar,
    _negocio,
    _packs_registrados,
    _pedir,
    _publicar,
    _sql,
    _trabajar,
    cola,
    ia,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

AJU = f"{URL}/ajustes"
TITULO = {"cambios": [{"hacer": "texto", "seccion": "s1", "campo": "titulo", "valor": "Café para todos"}]}
OCULTAR = {"cambios": [{"hacer": "ocultar", "seccion": "s2"}]}


async def _ajustar(app, h: dict, pedido: str = "otro título", **cambios):
    estimado = (await app.get(AJU, headers=h)).json()["estimado"]["creditos"]
    cuerpo = {"pedido": pedido, "clave": str(uuid.uuid4()), "confirmo_creditos": estimado, **cambios}
    return await app.post(AJU, json=cuerpo, headers=h)


async def _ajustado(app, h: dict, cola, ia, respuesta: dict, pedido: str = "otro título") -> dict:  # noqa: F811
    ia.respuesta = respuesta
    r = await _ajustar(app, h, pedido)
    assert r.status_code == 202 and r.json()["situacion"] == "en_marcha", r.text
    await _trabajar(cola)
    return (await app.get(f"{AJU}/{r.json()['id']}", headers=h)).json()


async def _aplicar(app, h: dict, a: dict, lock: int, **cambios):
    return await app.post(f"{AJU}/{a['id']}/aplicar", json={"huella": a["huella"], "lock_version": lock, **cambios}, headers=h)


async def _volver(app, h: dict, id_: str, lock: int):
    return await app.post(f"{GEN}/{id_}/volver", json={"lock_version": lock}, headers=h)


def _titulo(d: dict) -> str:
    return d["draft"]["config"]["bloques"][0]["titulo"]


# ------------------------------------------------------------------ el recorrido
async def test_pedir_ver_aplicar_y_deshacer(app_client, cola, ia) -> None:  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    antes = await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    assert a["situacion"] == "pendiente" and a["creditos"] > 0
    [d] = a["diferencia"]
    assert (d["campo"], d["seccion"]["tipo"], d["antes"], d["despues"]) == ("titulo", "portada", ["La mía"], ["Café para todos"])
    # Pedirlo no toca el borrador ni deja versiones.
    ahora = (await app_client.get(URL, headers=h)).json()
    assert (ahora["draft"], ahora["lock_version"]) == (antes["draft"], 1)
    assert (await _sql(tid, "select count(*) from pack_commerce_storefront_versions where tenant_id = :t"))[0][0] == 1

    puesta = (await _aplicar(app_client, h, a, 1)).json()
    assert _titulo(puesta) == "Café para todos" and puesta["draft"]["origin"] == "ia" and puesta["lock_version"] == 2
    assert puesta["draft"]["config"]["politicas"] == antes["draft"]["config"]["politicas"]
    visto = (await app_client.get(f"{AJU}/{a['id']}", headers=h)).json()
    assert visto["situacion"] == "aplicado" and visto["diferencia"] == a["diferencia"] and visto["huella"] is None
    r = (await app_client.get(GEN, headers=h)).json()
    assert r["deshacer"] == {"id": a["id"], "kind": "ajustar"} and r["textos"] == {"portada.titulo": "Café para todos"}
    assert r["ultima"] is None and r["en_uso"] is None

    vuelta = (await _volver(app_client, h, a["id"], 2)).json()
    assert vuelta["draft"]["id"] == antes["draft"]["id"]
    assert (await app_client.get(f"{AJU}/{a['id']}", headers=h)).json()["situacion"] == "deshecho"
    assert (await _aplicar(app_client, h, a, 3)).status_code == 409  # no vuelve a quedar pendiente
    # Se cobró una vez: ver, aplicar y deshacer no cuestan.
    [(kind, modo, resultado)] = await _sql(tid, "select kind, key_mode, result from usage_ledger where tenant_id = :t")
    assert (kind, modo, resultado) == ("generacion", "platform", {"proposito": "tienda_ajuste", "generation_id": a["id"]})


async def test_publicar_un_ajuste_exige_verlo_y_aceptarlo(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    d = (await _aplicar(app_client, h, a, 1)).json()
    direccion = uniq("tienda")
    assert _codigo(await _publicar(app_client, h, d, subdominio=direccion)) == "falta_vista_previa"
    await _abrir(app_client, h, d["draft"]["id"])
    assert _codigo(await _publicar(app_client, h, d, subdominio=direccion)) == "falta_confirmar"
    r = await _publicar(app_client, h, d, subdominio=direccion, confirmo_revision=True)
    assert r.status_code == 200, r.text
    assert (await app_client.get(GEN, headers=h)).json()["deshacer"] is None  # publicado ya no se deshace
    assert (await _volver(app_client, h, a["id"], r.json()["lock_version"])).status_code == 409


async def test_fuera_de_alcance_se_dice_se_cobra_y_no_altera(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, {"cambios": [], "no_se_puede": ["precios"]}, "baja los precios")
    assert a["situacion"] == "sin_cambios" and a["diferencia"] == [] and a["huella"] is None
    assert a["no_se_puede"] == [{"codigo": "precios", "mensaje": "Los precios se cambian en el catálogo."}]
    assert a["creditos"] > 0 and (await app_client.get(AJU, headers=h)).json()["estimado"]["restantes_hoy"] == 19
    r = await _aplicar(app_client, h, a, 1, huella="x")
    assert r.status_code == 409 and (await app_client.get(URL, headers=h)).json()["lock_version"] == 1


# ------------------------------------------------------------------ edición a la vez
async def test_si_el_borrador_cambia_se_aplica_sobre_el_de_ahora(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, OCULTAR)
    d = await _guardar(app_client, h, 1, politicas={"envios": "Otros envíos"})
    assert (await _aplicar(app_client, h, a, 1)).json()["error"]["code"] == "tienda_cambio"
    r = await _aplicar(app_client, h, a, d["lock_version"])
    assert r.status_code == 200, r.text
    config = r.json()["draft"]["config"]
    assert config["politicas"]["envios"] == "Otros envíos" and config["bloques"][1]["visible"] is False


async def test_si_la_diferencia_ya_no_es_la_que_vio_se_muestra_otra_vez(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, {"cambios": [{"hacer": "aspecto", "campo": "bordes", "valor": "rectos"}]})
    d = await _guardar(app_client, h, 1, tema={"bordes": "redondos"})
    r = await _aplicar(app_client, h, a, d["lock_version"])
    assert r.status_code == 409 and _codigo(r) == "ajuste_cambio"
    otra = (await app_client.get(f"{AJU}/{a['id']}", headers=h)).json()
    assert otra["diferencia"][0]["antes"] == ["redondos"]
    assert (await _aplicar(app_client, h, otra, d["lock_version"])).status_code == 200


async def test_si_la_seccion_ya_no_se_reconoce_no_se_aplica_nada(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    d = await _guardar(app_client, h, 1, {"tipo": "portada", "titulo": "Otra a mano"})
    assert (await app_client.get(f"{AJU}/{a['id']}", headers=h)).json()["situacion"] == "no_aplica"
    r = await _aplicar(app_client, h, a, d["lock_version"])
    assert r.status_code == 409 and _codigo(r) == "ajuste_no_aplica"
    assert (await app_client.get(URL, headers=h)).json()["lock_version"] == d["lock_version"]


async def test_dos_clics_en_aplicar_aplican_una_vez(app_client, cola, ia) -> None:  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    codigos = sorted(r.status_code for r in await asyncio.gather(*(_aplicar(app_client, h, a, 1) for _ in range(3))))
    assert codigos == [200, 409, 409]
    assert (await _sql(tid, "select count(*) from pack_commerce_storefront_versions where tenant_id = :t"))[0][0] == 2


async def test_solo_el_ultimo_y_descartar(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    uno = await _ajustado(app_client, h, cola, ia, TITULO)
    dos = await _ajustado(app_client, h, cola, ia, OCULTAR)
    assert (await app_client.get(f"{AJU}/{uno['id']}", headers=h)).json()["situacion"] == "reemplazado"
    assert _codigo(await _aplicar(app_client, h, uno, 1)) == "estado_invalido"
    for _ in range(2):
        r = await app_client.post(f"{AJU}/{dos['id']}/descartar", headers=h)
        assert r.status_code == 200 and r.json()["situacion"] == "descartado"
    assert _codigo(await _aplicar(app_client, h, dos, 1)) == "estado_invalido"
    assert (await app_client.get(URL, headers=h)).json()["lock_version"] == 1


# ------------------------------------------------------------------ propuestas y ajustes juntos
async def test_se_deshace_de_a_uno_propuesta_y_ajustes(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    inicial = await _guardar(app_client, h, 0)
    g = await _generada(app_client, h, cola)
    d = (await _elegir(app_client, h, g, 0, 1)).json()
    pasos = [(g["id"], inicial["draft"]["id"])]
    for respuesta in (TITULO, {"cambios": [{"hacer": "aspecto", "campo": "bordes", "valor": "rectos"}]}):
        a = await _ajustado(app_client, h, cola, ia, respuesta)
        pasos.append((a["id"], d["draft"]["id"]))
        d = (await _aplicar(app_client, h, a, d["lock_version"])).json()
    r = (await app_client.get(GEN, headers=h)).json()
    # La propuesta sigue en uso, pero lo único que se deshace es lo último.
    assert r["en_uso"]["id"] == g["id"] and r["deshacer"]["id"] == pasos[-1][0]
    assert r["textos"]["portada.titulo"] == "Café para todos" and r["textos"]["eslogan"] == "Café para madrugar"
    assert (await _volver(app_client, h, g["id"], d["lock_version"])).status_code == 409
    # Elegir la otra propuesta perdería el punto al que volver.
    otra = await _elegir(app_client, h, g, 1, d["lock_version"])
    assert otra.status_code == 409 and _codigo(otra) == "ajustes_encima"
    for id_, version in reversed(pasos):
        d = (await _volver(app_client, h, id_, d["lock_version"])).json()
        assert d["draft"]["id"] == version
    assert (await app_client.get(GEN, headers=h)).json()["deshacer"] is None


async def test_con_muchos_ajustes_encima_tampoco_se_cambia_de_propuesta(app_client, cola, ia) -> None:  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    await _guardar(app_client, h, 0)
    g = await _generada(app_client, h, cola)
    d = (await _elegir(app_client, h, g, 0, 1)).json()
    copiar = (
        f"insert into {TABLA} (id, tenant_id, storefront_id, kind, status, idempotency_key, input, result, base_version_id, "
        "estimated_credits, chosen_version_id, replaced_version_id, chosen_at) select gen_random_uuid(), tenant_id, storefront_id, "
        "'ajustar', 'lista', gen_random_uuid(), '{}', '{}', base_version_id, 1, chosen_version_id, chosen_version_id, "
        f"now() + n * interval '1 second' from {TABLA}, generate_series(1, 110) n where id = :id"
    )
    await _sql(tid, copiar, id=g["id"])
    assert (await app_client.get(GEN, headers=h)).json()["en_uso"]["id"] == g["id"]
    assert _codigo(await _elegir(app_client, h, g, 1, d["lock_version"])) == "ajustes_encima"


async def test_proponer_despues_de_ajustar_conserva_lo_del_dueno(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0, {"tipo": "anuncio", "texto": "Abrimos hoy"}, {"tipo": "portada", "titulo": "La mía"})
    g1 = await _generada(app_client, h, cola)
    d = (await _elegir(app_client, h, g1, 0, 1)).json()
    a = await _ajustado(app_client, h, cola, ia, {"cambios": [{"hacer": "texto", "seccion": "s1", "campo": "texto", "valor": "Abrimos el lunes"}]})
    ajustada = (await _aplicar(app_client, h, a, d["lock_version"])).json()
    ia.respuesta = BUENA
    g2 = await _generada(app_client, h, cola)
    d = (await _elegir(app_client, h, g2, 1, ajustada["lock_version"])).json()
    bloques = d["draft"]["config"]["bloques"]
    assert bloques[0]["texto"] == "Abrimos el lunes" and bloques[1]["titulo"] == "Café intenso"
    # El texto sobre el negocio de la primera propuesta no es del dueño: la segunda trae el suyo.
    assert [b["texto"] for b in bloques if b["tipo"] == "texto_imagen"] == ["Café de montaña."]
    d = (await _volver(app_client, h, g2["id"], d["lock_version"])).json()
    assert d["draft"]["id"] == ajustada["draft"]["id"]


async def test_cada_ruta_solo_ve_lo_suyo(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    g = await _generada(app_client, h, cola)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    assert (await app_client.get(f"{GEN}/{a['id']}", headers=h)).status_code == 404
    assert (await app_client.get(f"{AJU}/{g['id']}", headers=h)).status_code == 404
    assert (await _aplicar(app_client, h, {**a, "id": g["id"]}, 1)).status_code == 404
    r = await app_client.post(f"{GEN}/{a['id']}/elegir", json={"version_id": a["id"], "lock_version": 1}, headers=h)
    assert r.status_code == 404
    todo = (await app_client.get(GEN, headers=h)).json()
    assert todo["ultima"]["id"] == g["id"] and (await app_client.get(AJU, headers=h)).json()["ultimo"]["id"] == a["id"]


# ------------------------------------------------------------------ tope, costo y una a la vez
async def test_los_ajustes_tienen_su_propio_tope(app_client, cola, ia) -> None:  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    copiar = (
        f"insert into {TABLA} (id, tenant_id, storefront_id, kind, status, error_code, idempotency_key, input, base_version_id, "
        "estimated_credits, called_at) select gen_random_uuid(), tenant_id, storefront_id, 'ajustar', 'fallida', 'formato', "
        f"gen_random_uuid(), input, base_version_id, 1, now() from {TABLA}, generate_series(1, 18) where id = :id"
    )
    await _sql(tid, copiar, id=a["id"])
    assert (await app_client.get(AJU, headers=h)).json()["estimado"]["restantes_hoy"] == 1
    assert (await app_client.get(GEN, headers=h)).json()["estimado"]["restantes_hoy"] == 5
    await _ajustado(app_client, h, cola, ia, TITULO)
    r = await _ajustar(app_client, h)
    assert r.status_code == 429 and _codigo(r) == "generaciones_al_tope" and "ajustes" in r.json()["error"]["message"]
    ia.respuesta = BUENA
    assert (await _generada(app_client, h, cola))["status"] == "lista"


async def test_una_tarea_a_la_vez_y_se_dice(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    clave = str(uuid.uuid4())
    primero = await _ajustar(app_client, h, clave=clave)
    repetido = await _ajustar(app_client, h, clave=clave)
    assert (primero.status_code, repetido.status_code) == (202, 200) and primero.json()["id"] == repetido.json()["id"]
    # Otro pedido no se pierde en silencio, ni de ajuste ni de propuesta.
    for r in (await _ajustar(app_client, h, "otra cosa"), await _pedir(app_client, h)):
        assert r.status_code == 409 and _codigo(r) == "generacion_en_curso"
    assert len(cola) == 1


async def test_la_ia_no_respondio_o_respondio_mal(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, RuntimeError("caída"))
    assert (a["situacion"], a["error_code"], a["creditos"]) == ("fallido", "proveedor", None)
    a = await _ajustado(app_client, h, cola, ia, {"otra": "cosa"})
    assert (a["situacion"], a["error_code"]) == ("fallido", "formato") and a["creditos"] > 0
    assert (await app_client.get(AJU, headers=h)).json()["estimado"]["restantes_hoy"] == 19


async def test_el_pedido_debe_decir_algo_y_confirmar_el_costo(app_client, cola, ia) -> None:  # noqa: F811
    h = await api_headers(app_client, await _negocio())
    assert _codigo(await _ajustar(app_client, h)) == "sin_tienda"
    await _guardar(app_client, h, 0)
    for malo in ("   ", "x" * 501, "hola\u202eadios"):
        assert (await _ajustar(app_client, h, malo)).status_code == 422
    assert _codigo(await _ajustar(app_client, h, confirmo_creditos=99)) == "estimado_cambio"
    assert cola == [] and ia.llamadas == []


# ------------------------------------------------------------------ catálogo, permisos y negocios
async def _producto(app, tid: uuid.UUID, h: dict, nombre: str) -> str:
    r = await app.post(
        "/api/v1/pack/commerce/products", json={"name": nombre, "price": "1000", "stock": 3, "sku": uniq("sku")}, headers=h
    )
    assert r.status_code == 204, r.text
    [(id_,)] = await _sql(tid, "select id from pack_commerce_products where tenant_id = :t and name = :n", n=nombre)
    return str(id_)


async def test_los_productos_van_por_su_nombre(app_client, cola, ia) -> None:  # noqa: F811
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    pan, torta = [await _producto(app_client, tid, h, n) for n in ("Pan", "Torta")]
    await _guardar(app_client, h, 0, {"tipo": "destacados", "producto_ids": [pan]})
    a = await _ajustado(app_client, h, cola, ia, {"cambios": [{"hacer": "lista", "seccion": "s1", "poner": ["p1", "p2"], "primero": ["p2"]}]})
    [d] = a["diferencia"]
    assert d["antes"] == ["Pan"] and sorted(d["despues"]) == ["Pan", "Torta"]
    assert pan not in ia.llamadas[-1] and torta not in ia.llamadas[-1] and "1000" not in ia.llamadas[-1]


async def test_el_producto_que_se_nombra_llega_aunque_no_quepa(app_client, cola, ia, monkeypatch) -> None:  # noqa: F811
    from pack_commerce.tienda import composicion

    monkeypatch.setattr(composicion, "MAX_PRODUCTOS", 1)
    tid = await _negocio()
    h = await api_headers(app_client, tid)
    for nombre in ("Torta de Zapote", "100% cacao", "Pan"):
        await _producto(app_client, tid, h, nombre)
    await _guardar(app_client, h, 0)
    await _ajustado(app_client, h, cola, ia, OCULTAR, "destaca la torta de zapote")
    assert "Torta de Zapote" in ia.llamadas[-1] and "cacao" not in ia.llamadas[-1]


async def test_no_cruza_negocios(app_client, cola, ia) -> None:  # noqa: F811
    ha, hb = [await api_headers(app_client, await _negocio()) for _ in range(2)]
    for h in (ha, hb):
        await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, ha, cola, ia, TITULO)
    assert (await app_client.get(f"{AJU}/{a['id']}", headers=hb)).status_code == 404
    assert (await _aplicar(app_client, hb, a, 1)).status_code == 404
    assert (await app_client.post(f"{AJU}/{a['id']}/descartar", headers=hb)).status_code == 404
    assert (await _volver(app_client, hb, a["id"], 1)).status_code == 404
    assert (await app_client.get(AJU, headers=hb)).json()["ultimo"] is None


async def test_solo_quien_puede_escribir_lo_pide(app_client, cola, ia) -> None:  # noqa: F811
    from test_catalogo_tipos_api import _colaborador

    tid = await _negocio()
    h = await api_headers(app_client, tid)
    await _guardar(app_client, h, 0)
    a = await _ajustado(app_client, h, cola, ia, TITULO)
    lectura = await _colaborador(app_client, tid, {"pack_commerce": "read"}, rol="member")
    assert (await _ajustar(app_client, lectura)).status_code == 403
    assert (await _aplicar(app_client, lectura, a, 1)).status_code == 403
    assert (await app_client.post(f"{AJU}/{a['id']}/descartar", headers=lectura)).status_code == 403
    for ruta in (AJU, f"{AJU}/{a['id']}"):
        assert (await app_client.get(ruta, headers=lectura)).status_code == 200
        assert (await app_client.get(ruta)).status_code == 401
