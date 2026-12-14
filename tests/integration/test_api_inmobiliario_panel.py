"""API del panel del pack inmobiliario (HU-INMO-11) contra el stack real.

Criterios de la HU:
- Importación: un CSV de 300 inmuebles crea los válidos, informa fila por fila lo inválido y reimportar no duplica.
- Pin en el mapa: el inmueble queda con `ubicacion_fuente = 'panel'` y confirmado.
- Validar captación: aprobar crea el inmueble en `borrador` con sus fotos y emite `captacion_aprobada`.
Más: aislamiento entre negocios (lista, ficha, importación y captaciones) y permisos de la sección.
"""

from __future__ import annotations

import csv
import io
import os
import uuid

import pytest
from _api_helpers import ADMIN_EMAIL, api_headers, uniq

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

BASE = "/api/v1/pack/inmobiliario"
PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
    b"\x00\x00\x00\rIDATx\x9cc\xf8\xff\xff?\x00\x05\xfe\x02\xfe\xa7\x9a\xa0\xa0\x00\x00\x00\x00IEND\xaeB`\x82"
)


async def _negocio() -> tuple[uuid.UUID, str]:
    from _habilidades import onboard_tenant

    slug = uniq("inmo11")
    tid, _ = await onboard_tenant(
        name=f"Inmobiliaria {slug}",
        slug=slug,
        business_description="Test del panel inmobiliario.",
        persona={"tone": "cercano"},
        admin_email=ADMIN_EMAIL,
    )
    return tid, slug


def _csv(filas: list[dict[str, str]]) -> bytes:
    columnas = sorted({c for f in filas for c in f})
    salida = io.StringIO()
    escritor = csv.DictWriter(salida, fieldnames=columnas)
    escritor.writeheader()
    escritor.writerows(filas)
    return salida.getvalue().encode()


def _fila(n: int, **extra: str) -> dict[str, str]:
    return {
        "codigo": f"IMP-{n:04d}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": "1.800.000",
        "habitaciones": "3",
        "barrio": "Palogrande",
        **extra,
    }


async def _importar(app_client, h, filas, *, ruta="importacion"):
    return await app_client.post(
        f"{BASE}/{ruta}", headers=h, files={"file": ("inmuebles.csv", _csv(filas), "text/csv")}
    )


async def test_importar_300_informa_lo_invalido_y_no_duplica_al_reimportar(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    filas = [_fila(n) for n in range(1, 301)]
    filas[9]["operacion"] = "regalo"  # fila 11 del archivo
    filas[19]["canon_mensual"] = "mucho"  # fila 21
    filas[29]["codigo"] = filas[28]["codigo"]  # repetido dentro del archivo: fila 31
    filas[39]["tipo"] = "castillo"  # fila 41: fuera del vocabulario del negocio

    previa = await _importar(app_client, h, filas, ruta="importacion/vista-previa")
    assert previa.status_code == 200, previa.text
    assert previa.json()["aplicado"] is False
    assert previa.json()["nuevos"] == 296 and previa.json()["invalidas"] == 4
    vacio = await app_client.get(f"{BASE}/inmuebles", headers=h)
    assert vacio.json()["total"] == 0  # la vista previa no escribe

    r = await _importar(app_client, h, filas)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["aplicado"] is True and cuerpo["nuevos"] == 296 and cuerpo["sin_cambios"] == 0
    por_fila = {e["fila"]: e for e in cuerpo["errores"]}
    assert set(por_fila) == {11, 21, 31, 41}
    assert por_fila[11]["columna"] == "operacion" and por_fila[21]["columna"] == "canon_mensual"
    assert "fila 30" in por_fila[31]["mensaje"] and por_fila[41]["columna"] == "tipo"
    total = (await app_client.get(f"{BASE}/inmuebles", headers=h)).json()["total"]
    assert total == 296

    # Reimportar el mismo archivo: nada se duplica.
    otra = (await _importar(app_client, h, filas)).json()
    assert otra["nuevos"] == 0 and otra["actualizados"] == 0 and otra["sin_cambios"] == 296
    assert (await app_client.get(f"{BASE}/inmuebles", headers=h)).json()["total"] == 296

    # Un precio corregido en el archivo actualiza el inmueble, no crea otro.
    filas[0]["canon_mensual"] = "2.000.000"
    cambio = (await _importar(app_client, h, filas)).json()
    assert cambio["actualizados"] == 1 and cambio["nuevos"] == 0
    ficha = (await app_client.get(f"{BASE}/inmuebles", headers=h, params={"q": "IMP-0001"})).json()["items"][0]
    assert float(ficha["canon_mensual"]) == 2_000_000.0 and ficha["estado_comercial"] == "borrador"


async def test_importar_con_coordenadas_queda_sin_confirmar_y_el_pin_la_confirma(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    await _importar(app_client, h, [_fila(1, lat="5.0689", lng="-75.5174")])
    item = (await app_client.get(f"{BASE}/inmuebles", headers=h)).json()["items"][0]
    ficha = (await app_client.get(f"{BASE}/inmuebles/{item['id']}", headers=h)).json()
    assert ficha["ubicacion_fuente"] == "import" and ficha["ubicacion_confirmada_at"] is None

    r = await app_client.put(f"{BASE}/inmuebles/{item['id']}/ubicacion", headers=h, json={"lat": 5.07, "lng": -75.52})
    assert r.status_code == 200, r.text
    assert r.json()["ubicacion_fuente"] == "panel" and r.json()["ubicacion_confirmada"] is True

    # Reimportar con otras coordenadas no pisa el pin que el asesor confirmó.
    await _importar(app_client, h, [_fila(1, lat="5.5", lng="-75.0")])
    despues = (await app_client.get(f"{BASE}/inmuebles/{item['id']}", headers=h)).json()
    assert despues["lat"] == pytest.approx(5.07) and despues["ubicacion_fuente"] == "panel"


async def test_crear_publicar_y_fotos(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.post(
        f"{BASE}/inmuebles", headers=h, json={"codigo": "A-1", "operacion": "arriendo", "tipo": "casa", "habitaciones": 4}
    )
    assert r.status_code == 201, r.text
    iid = r.json()["id"]
    # Publicar sin el canon lo rechaza la regla de coherencia.
    sin_precio = await app_client.put(f"{BASE}/inmuebles/{iid}/estado", headers=h, json={"estado": "publicado"})
    assert sin_precio.status_code == 422 and sin_precio.json()["error"]["code"] == "precio_incoherente"
    await app_client.patch(f"{BASE}/inmuebles/{iid}", headers=h, json={"canon_mensual": "2500000"})
    ok = await app_client.put(f"{BASE}/inmuebles/{iid}/estado", headers=h, json={"estado": "publicado"})
    assert ok.status_code == 200 and ok.json()["publicado_at"] is not None

    dup = await app_client.post(
        f"{BASE}/inmuebles", headers=h, json={"codigo": "A-1", "operacion": "venta", "tipo": "casa"}
    )
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "codigo_duplicado"

    f1 = await app_client.post(f"{BASE}/inmuebles/{iid}/fotos", headers=h, files={"file": ("a.png", PNG, "image/png")})
    assert f1.status_code == 201, f1.text
    assert [f["es_portada"] for f in f1.json()["fotos"]] == [True]
    f2 = await app_client.post(f"{BASE}/inmuebles/{iid}/fotos", headers=h, files={"file": ("b.png", PNG, "image/png")})
    segunda = f2.json()["fotos"][1]["id"]
    nueva = await app_client.put(f"{BASE}/inmuebles/{iid}/fotos/{segunda}/portada", headers=h)
    assert [f["es_portada"] for f in nueva.json()["fotos"]] == [False, True]
    falsa = await app_client.post(
        f"{BASE}/inmuebles/{iid}/fotos", headers=h, files={"file": ("x.png", b"no soy una imagen", "image/png")}
    )
    assert falsa.status_code == 400


async def _eventos(tid: uuid.UUID, topic: str) -> list[dict]:
    from sqlalchemy import select

    from core.db.models import DomainEvent
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            filas = await session.execute(select(DomainEvent.payload).where(DomainEvent.topic == topic))
            return [f[0] for f in filas]


async def test_aprobar_captacion_crea_el_inmueble_en_borrador_con_sus_fotos(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    r = await app_client.post(
        f"{BASE}/captaciones",
        headers=h,
        json={"datos": {"operacion": "arriendo", "tipo": "apartamento", "canon_mensual": "1900000", "barrio_texto": "Cable"}, "lat": 5.05, "lng": -75.49},
    )
    assert r.status_code == 201, r.text
    cid = r.json()["id"]
    assert r.json()["estado"] == "enviada"
    await app_client.post(f"{BASE}/captaciones/{cid}/fotos", headers=h, files={"file": ("f.png", PNG, "image/png")})
    detalle = (await app_client.get(f"{BASE}/captaciones/{cid}", headers=h)).json()
    assert detalle["validaciones"]["fotos"] == 1 and detalle["validaciones"]["ubicacion"] is True

    ap = await app_client.post(f"{BASE}/captaciones/{cid}/aprobar", headers=h)
    assert ap.status_code == 200, ap.text
    inmueble = (await app_client.get(f"{BASE}/inmuebles/{ap.json()['inmueble_id']}", headers=h)).json()
    assert inmueble["estado_comercial"] == "borrador" and inmueble["captacion_id"] == cid
    assert len(inmueble["fotos"]) == 1 and inmueble["fotos"][0]["es_portada"] is True
    assert inmueble["codigo"].startswith("CAP-")
    emitidos = await _eventos(tid, "inmobiliario.captacion_aprobada")
    assert [e["inmueble_id"] for e in emitidos] == [inmueble["id"]] and emitidos[0]["tenant_id"] == str(tid)

    # Idempotente: aprobar otra vez devuelve el mismo inmueble y no crea otro ni vuelve a emitir.
    otra = await app_client.post(f"{BASE}/captaciones/{cid}/aprobar", headers=h)
    assert otra.json()["inmueble_id"] == ap.json()["inmueble_id"] and len(await _eventos(tid, "inmobiliario.captacion_aprobada")) == 1
    # Ya resuelta: no se rechaza.
    no = await app_client.post(f"{BASE}/captaciones/{cid}/rechazar", headers=h, json={"motivo": "x"})
    assert no.status_code == 409


async def test_rechazar_exige_motivo_y_avisa_el_duplicado_cercano(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    await _importar(app_client, h, [_fila(1, lat="5.0500", lng="-75.4900")])
    r = await app_client.post(
        f"{BASE}/captaciones",
        headers=h,
        json={"datos": {"operacion": "venta", "tipo": "apartamento", "precio_venta": "300000000"}, "lat": 5.05001, "lng": -75.49001},
    )
    cid = r.json()["id"]
    # Un inmueble de OTRO tipo en el mismo punto no es duplicado (HU-INMO-18: «del mismo tipo»).
    otro = await app_client.post(
        f"{BASE}/captaciones",
        headers=h,
        json={"datos": {"operacion": "venta", "tipo": "casa", "precio_venta": "300000000"}, "lat": 5.05001, "lng": -75.49001},
    )
    assert (await app_client.get(f"{BASE}/captaciones/{otro.json()['id']}", headers=h)).json()["validaciones"]["duplicados"] == []
    dup = (await app_client.get(f"{BASE}/captaciones/{cid}", headers=h)).json()["validaciones"]["duplicados"]
    assert [d["codigo"] for d in dup] == ["IMP-0001"] and dup[0]["metros"] <= 30
    assert (await app_client.post(f"{BASE}/captaciones/{cid}/rechazar", headers=h, json={"motivo": ""})).status_code == 422
    ok = await app_client.post(f"{BASE}/captaciones/{cid}/rechazar", headers=h, json={"motivo": "Ya lo tenemos"})
    assert ok.status_code == 200 and ok.json()["estado"] == "rechazada" and ok.json()["motivo_rechazo"] == "Ya lo tenemos"
    por_validar = (await app_client.get(f"{BASE}/captaciones", headers=h)).json()
    # La rechazada ya no está por validar; queda solo la de otro tipo.
    assert por_validar["total"] == 1 and [c["id"] for c in por_validar["items"]] == [otro.json()["id"]]


async def test_un_negocio_no_ve_ni_toca_lo_de_otro(app_client) -> None:
    ta, _ = await _negocio()
    tb, _ = await _negocio()
    ha, hb = await api_headers(app_client, ta), await api_headers(app_client, tb)
    await _importar(app_client, ha, [_fila(1), _fila(2)])
    ia = (await app_client.get(f"{BASE}/inmuebles", headers=ha)).json()["items"][0]["id"]
    cap = (
        await app_client.post(
            f"{BASE}/captaciones", headers=ha, json={"datos": {"operacion": "venta", "tipo": "casa", "precio_venta": "1000000"}}
        )
    ).json()["id"]

    assert (await app_client.get(f"{BASE}/inmuebles", headers=hb)).json()["total"] == 0
    assert (await app_client.get(f"{BASE}/inmuebles/{ia}", headers=hb)).status_code == 404
    assert (await app_client.patch(f"{BASE}/inmuebles/{ia}", headers=hb, json={"titulo": "x"})).status_code == 404
    assert (await app_client.put(f"{BASE}/inmuebles/{ia}/ubicacion", headers=hb, json={"lat": 1, "lng": 1})).status_code == 404
    assert (await app_client.get(f"{BASE}/captaciones/{cap}", headers=hb)).status_code == 404
    assert (await app_client.post(f"{BASE}/captaciones/{cap}/aprobar", headers=hb)).status_code == 404
    assert (await app_client.get(f"{BASE}/captaciones", headers=hb)).json()["total"] == 0

    # El mismo código en otro negocio es otro inmueble: importar en B no toca el de A.
    await _importar(app_client, hb, [_fila(1, canon_mensual="9.999.999")])
    de_a = (await app_client.get(f"{BASE}/inmuebles/{ia}", headers=ha)).json()
    assert float(de_a["canon_mensual"]) == 1_800_000.0


async def test_sin_sesion_no_hay_acceso(app_client) -> None:
    assert (await app_client.get(f"{BASE}/inmuebles")).status_code == 401


# ------------------------------------------------------------------------------------------------ precio sugerido (HU-INMO-33)
async def _arriendo_publicado(app_client, h, n: int, *, norte_m: float = 0.0) -> str:
    cuerpo = {
        "codigo": f"CMA-{n:03d}-{uuid.uuid4().hex[:4]}", "operacion": "arriendo", "tipo": "apartamento",
        "canon_mensual": 1_800_000 + 50_000 * n, "area_privada_m2": 60, "estrato": 4, "habitaciones": 2,
    }
    r = await app_client.post(f"{BASE}/inmuebles", headers=h, json=cuerpo)
    assert r.status_code == 201, r.text
    inmueble = r.json()["id"]
    pin = await app_client.put(f"{BASE}/inmuebles/{inmueble}/ubicacion", headers=h, json={"lat": 5.0689 + norte_m / 111_320, "lng": -75.5174})
    assert pin.status_code == 200, pin.text
    pub = await app_client.put(f"{BASE}/inmuebles/{inmueble}/estado", headers=h, json={"estado": "publicado"})
    assert pub.status_code == 200, pub.text
    return inmueble


async def _captacion_con_datos(tid, datos) -> str:
    from pack_inmobiliario import captaciones

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return str(await captaciones.crear_captacion(datos))


async def test_el_asesor_pide_el_precio_sugerido_de_una_captacion_y_de_un_inmueble(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    for n in range(5):
        await _arriendo_publicado(app_client, h, n, norte_m=50 * n)
    # La ubicación de una captación la trae el chat (HU-INMO-18) o el asesor; el cuerpo del panel no la acepta: se crea por el servicio.
    captacion_id = await _captacion_con_datos(tid, {"operacion": "arriendo", "tipo": "apartamento", "area_privada_m2": 60, "estrato": 4, "lat": 5.0689, "lng": -75.5174})

    r = await app_client.post(f"{BASE}/captaciones/{captacion_id}/cma", headers=h, json={"operacion": "arriendo"})

    assert r.status_code == 200, r.text
    c = r.json()
    assert c["suficiente"] is True and c["n_comparables"] == 5 and c["cma_id"]
    assert c["rango"]["bajo"] <= c["rango"]["medio"] <= c["rango"]["alto"]
    assert "no es un avalúo" in c["aviso"] and c["confianza"] in ("alta", "media", "baja") and c["dispersion"] is not None
    primero = c["comparables"][0]
    assert {"codigo", "puntaje", "ajustes_pct", "desglose", "precio_m2", "precio_m2_ajustado"} <= set(primero)
    # El detalle del comparable no filtra dirección, coordenadas ni propietario.
    assert not ({"direccion", "lat", "lng", "propietario_customer_id"} & set(primero))

    # Desde un inmueble: el propio inmueble no es su comparable.
    yo = await _arriendo_publicado(app_client, h, 9, norte_m=10)
    r = await app_client.post(f"{BASE}/inmuebles/{yo}/cma", headers=h, json={"operacion": "arriendo"})
    assert r.status_code == 200, r.text
    assert r.json()["n_comparables"] == 5


async def test_precio_sugerido_sin_datos_suficientes_lo_dice_y_sugiere_ampliar_el_radio(app_client) -> None:
    tid, _ = await _negocio()
    h = await api_headers(app_client, tid)
    await _arriendo_publicado(app_client, h, 0)
    await _arriendo_publicado(app_client, h, 1, norte_m=3000)  # fuera del radio de 2 km
    yo = await _arriendo_publicado(app_client, h, 2, norte_m=10)

    r = await app_client.post(f"{BASE}/inmuebles/{yo}/cma", headers=h, json={"operacion": "arriendo"})
    assert r.status_code == 200, r.text
    assert r.json()["suficiente"] is False and r.json()["rango"] is None and r.json()["n_comparables"] == 1
    assert "amplía el radio" in r.json()["mensaje"]

    ampliado = await app_client.post(f"{BASE}/inmuebles/{yo}/cma", headers=h, json={"operacion": "arriendo", "radio_m": 5000})
    assert ampliado.json()["n_comparables"] == 2  # sigue sin alcanzar el mínimo de 3
    assert (await app_client.post(f"{BASE}/inmuebles/{yo}/cma", headers=h, json={"operacion": "arriendo", "radio_m": 90_000})).status_code == 422


async def test_precio_sugerido_pide_los_datos_y_no_cruza_negocios(app_client) -> None:
    tid, _ = await _negocio()
    otro, _ = await _negocio()
    h, h_otro = await api_headers(app_client, tid), await api_headers(app_client, otro)
    sin_ubicacion = await app_client.post(f"{BASE}/captaciones", headers=h, json={"datos": {"operacion": "arriendo", "tipo": "apartamento", "area_privada_m2": 60}})
    r = await app_client.post(f"{BASE}/captaciones/{sin_ubicacion.json()['id']}/cma", headers=h, json={"operacion": "arriendo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "sujeto_sin_ubicacion"
    sin_area = await app_client.post(f"{BASE}/captaciones", headers=h, json={"datos": {"operacion": "arriendo", "tipo": "apartamento", "lat": 5.0, "lng": -75.5}})
    r = await app_client.post(f"{BASE}/captaciones/{sin_area.json()['id']}/cma", headers=h, json={"operacion": "arriendo"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "datos_incompletos"
    # El id de un negocio no se resuelve desde otro.
    assert (await app_client.post(f"{BASE}/captaciones/{sin_area.json()['id']}/cma", headers=h_otro, json={"operacion": "arriendo"})).status_code == 404
    yo = await _arriendo_publicado(app_client, h, 0)
    assert (await app_client.post(f"{BASE}/inmuebles/{yo}/cma", headers=h_otro, json={"operacion": "arriendo"})).status_code == 404
    assert (await app_client.post(f"{BASE}/inmuebles/{yo}/cma", headers=h, json={"operacion": "permuta"})).status_code == 422
