"""Pack inmobiliario, búsqueda con filtros y consultas geoespaciales (HU-INMO-14) contra el stack real (PostGIS + RLS).

Criterios de aceptación de la HU:
- Radio: «a menos de 1 km de la Calle 63» solo trae inmuebles a ≤ 1000 m, con la distancia calculada por el servidor.
- Rango: «entre 1 y 3 km» no trae ninguno a menos de 1 km.
- Combinación: precio, habitaciones, mascotas y cercanía a transporte se cumplen todos.
- Rendimiento: con 10⁴ inmuebles en el negocio, el p95 en base es < 300 ms (como `app_runtime`, bajo RLS).
Más: los cuatro ejemplos de design.md «Lenguaje natural → parámetros → SQL», aislamiento entre negocios, que el modelo no vea
coordenadas ni ids y que `busquedas` no guarde la coordenada cruda.
"""

from __future__ import annotations

import os
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LAT, LNG = 5.0689, -75.5174  # Manizales
M = 1 / 111_320  # un metro en grados de latitud


def _cuadro(lat: float, lng: float, medio: float = 0.01) -> str:
    return f"MULTIPOLYGON((({lng - medio} {lat - medio},{lng + medio} {lat - medio},{lng + medio} {lat + medio},{lng - medio} {lat + medio},{lng - medio} {lat - medio})))"


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"bus-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, *, norte_m: float = 0.0, este_m: float = 0.0, **kw: Any) -> uuid.UUID:
    """Un inmueble publicado a `norte_m` metros al norte y `este_m` al este del punto de referencia (LAT, LNG)."""
    from pack_inmobiliario.models import Inmueble

    campos: dict[str, Any] = {
        "codigo": f"T-{uuid.uuid4().hex[:8]}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": Decimal("1500000"),
        "estado_comercial": "publicado",
        "ciudad": "Manizales",
        "lat": LAT + norte_m * M,
        "lng": LNG + este_m * M,
        **kw,
    }
    async with _scope(tid) as s:
        i = Inmueble(**campos)
        s.add(i)
        await s.flush()
        return i.id


async def _codigos(tid: uuid.UUID, ids: list[uuid.UUID]) -> dict[uuid.UUID, str]:
    async with _scope(tid) as s:
        filas = (await s.execute(text("select id, codigo from pack_inmobiliario_inmuebles where id = any(:ids)"), {"ids": ids})).all()
    return {f.id: f.codigo for f in filas}


async def _buscar(tid: uuid.UUID, args: dict[str, Any], punto: Any = None) -> Any:
    from pack_inmobiliario import busqueda
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    config = InmobiliarioConfig()
    async with tenant_scope(tid):
        filtros = busqueda.filtros_desde_argumentos(args, config, punto)
        return await busqueda.buscar(filtros, punto, config)


def _punto(lat: float = LAT, lng: float = LNG, **kw: Any) -> Any:
    from pack_inmobiliario.busqueda import Punto

    return Punto(lat, lng, fuente=kw.pop("fuente", "geocodificador"), **kw)


async def _distancia_real(tid: uuid.UUID, inmueble_id: uuid.UUID, lat: float = LAT, lng: float = LNG) -> float:
    async with _scope(tid) as s:
        return float(
            (
                await s.execute(
                    text("select ST_Distance(geom, CAST(ST_SetSRID(ST_MakePoint(:lng, :lat), 4326) AS geography)) from pack_inmobiliario_inmuebles where id = :i"),
                    {"lat": lat, "lng": lng, "i": inmueble_id},
                )
            ).scalar_one()
        )


# ------------------------------------------------------------------------------------------------ radio y rango
async def test_a_menos_de_un_km_solo_aparecen_los_de_1000_m_o_menos_con_su_distancia() -> None:
    t = await _negocio()
    cerca = await _inmueble(t, norte_m=300)
    limite = await _inmueble(t, este_m=950)
    lejos = await _inmueble(t, norte_m=1200)
    muy_lejos = await _inmueble(t, norte_m=5000)

    r = await _buscar(t, {"operacion": "arriendo", "radio_m": 1000}, _punto())

    assert {i.id for i in r.inmuebles} == {cerca, limite}
    assert lejos not in {i.id for i in r.inmuebles} and muy_lejos not in {i.id for i in r.inmuebles}
    for i in r.inmuebles:
        assert i.distancia_m is not None and i.distancia_m <= 1000
        assert abs(i.distancia_m - await _distancia_real(t, i.id)) < 0.01  # la calcula el servidor (PostGIS)
    assert [i.id for i in r.inmuebles] == [cerca, limite]  # el más cercano primero


async def test_entre_1_y_3_km_con_pin_no_aparece_ninguno_a_menos_de_1_km() -> None:
    """Ejemplo 3 de design.md: `{usar_ubicacion_compartida, radio_min_m: 1000, radio_m: 3000}`."""
    t = await _negocio()
    dentro = [await _inmueble(t, norte_m=n) for n in (1100, 2000, 2900)]
    fuera = [await _inmueble(t, norte_m=n) for n in (200, 900, 3200)]

    r = await _buscar(t, {"operacion": "arriendo", "radio_min_m": 1000, "radio_m": 3000}, _punto(fuente="pin"))

    assert {i.id for i in r.inmuebles} == set(dentro)
    assert not {i.id for i in r.inmuebles} & set(fuera)
    assert all(1000 < i.distancia_m <= 3000 for i in r.inmuebles if i.distancia_m is not None)


async def test_cerca_sin_cifra_usa_el_radio_del_contexto_urbano_o_suburbano() -> None:
    t = await _negocio()
    a_700 = await _inmueble(t, norte_m=700)
    a_300 = await _inmueble(t, norte_m=300)

    urbano = await _buscar(t, {"operacion": "arriendo", "usar_ubicacion_confirmada": True}, _punto(contexto="urbano"))
    suburbano = await _buscar(t, {"operacion": "arriendo"}, _punto(contexto="suburbano"))

    assert {i.id for i in urbano.inmuebles} == {a_300}  # urbano: 500 m
    assert {i.id for i in suburbano.inmuebles} == {a_300, a_700}  # suburbano: 1000 m


async def test_el_radio_pedido_se_recorta_al_maximo_del_negocio() -> None:
    from pack_inmobiliario import busqueda
    from pack_inmobiliario.config import InmobiliarioConfig

    filtros = busqueda.filtros_desde_argumentos({"operacion": "arriendo", "radio_m": 900_000}, InmobiliarioConfig(), _punto())
    assert filtros.radio_m == InmobiliarioConfig().radio_max_m


async def test_casa_a_menos_de_2_km_de_un_colegio_ejemplo_2() -> None:
    t = await _negocio()
    casa = await _inmueble(t, tipo="casa", norte_m=1500, operacion="venta", precio_venta=Decimal("400000000"), canon_mensual=None)
    await _inmueble(t, tipo="apartamento", norte_m=500, operacion="venta", precio_venta=Decimal("300000000"), canon_mensual=None)
    await _inmueble(t, tipo="casa", norte_m=2500, operacion="venta", precio_venta=Decimal("350000000"), canon_mensual=None)

    r = await _buscar(t, {"operacion": "venta", "tipos": ["casa"], "radio_m": 2000}, _punto(fuente="poi"))

    assert [i.id for i in r.inmuebles] == [casa]
    assert r.inmuebles[0].precio == Decimal("400000000.00")  # venta: el precio sale de precio_venta


# ------------------------------------------------------------------------------------------------ combinación
async def test_precio_habitaciones_mascotas_y_transporte_se_cumplen_todos_ejemplo_4() -> None:
    from pack_inmobiliario import cercanias

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    ok = await _inmueble(t, canon_mensual=Decimal("2300000"), habitaciones=2, caracteristicas=["mascotas"], norte_m=0)
    sin_mascotas = await _inmueble(t, canon_mensual=Decimal("2300000"), habitaciones=2, caracteristicas=["balcon"], norte_m=10)
    caro = await _inmueble(t, canon_mensual=Decimal("2900000"), habitaciones=2, caracteristicas=["mascotas"], norte_m=20)
    pocas_hab = await _inmueble(t, canon_mensual=Decimal("2300000"), habitaciones=1, caracteristicas=["mascotas"], norte_m=30)
    lejos_del_transporte = await _inmueble(t, canon_mensual=Decimal("2300000"), habitaciones=2, caracteristicas=["mascotas"], norte_m=3000)
    async with tenant_scope(t):
        await cercanias.escribir_pois(
            [
                cercanias.PoiOsm("transporte_masivo", "Estación Centro", LAT + 200 * M, LNG, "node/1"),
                cercanias.PoiOsm("parque", "Parque Caldas", LAT - 150 * M, LNG, "node/2"),
            ],
            ciudad="Manizales",
        )
        await cercanias.recalcular_negocio(todos=True)

    r = await _buscar(
        t,
        {
            "operacion": "arriendo",
            "precio_max": 2500000,
            "habitaciones_min": 2,
            "caracteristicas": ["mascotas"],
            "cercanias": {"transporte_masivo": 500, "parque": 500},
        },
    )

    ids = {i.id for i in r.inmuebles}
    assert ids == {ok}, await _codigos(t, list(ids ^ {ok}))
    assert not ids & {sin_mascotas, caro, pocas_hab, lejos_del_transporte}
    assert r.inmuebles[0].habitaciones == 2 and "mascotas" in r.inmuebles[0].caracteristicas
    assert r.inmuebles[0].precio is not None and r.inmuebles[0].precio <= Decimal("2750000")


async def test_el_presupuesto_admite_la_tolerancia_del_negocio_y_no_mas() -> None:
    t = await _negocio()
    en_tope = await _inmueble(t, canon_mensual=Decimal("3300000"))  # 3 000 000 + 10 %
    pasado = await _inmueble(t, canon_mensual=Decimal("3300001"))
    r = await _buscar(t, {"operacion": "arriendo", "precio_max": 3000000})
    assert {i.id for i in r.inmuebles} == {en_tope}
    assert pasado not in {i.id for i in r.inmuebles}


async def test_ejemplo_1_apartamento_en_chapinero_con_sus_zonas_hijas() -> None:
    """«Apartamento en arriendo en Chapinero, máximo 3 millones, 2 habitaciones»: la zona incluye a sus hijas."""
    from pack_inmobiliario import zonas as z

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    async with tenant_scope(t):
        await z.escribir_zonas(
            [
                z.ZonaOsm("Chapinero", "localidad", _cuadro(LAT, LNG, 0.05), "relation/10"),
                z.ZonaOsm("Chapinero Alto", "barrio", _cuadro(LAT + 0.02, LNG, 0.01), "relation/11"),
                z.ZonaOsm("Chapinero Central", "barrio", _cuadro(LAT - 0.02, LNG, 0.01), "relation/12"),
            ],
            ciudad="Manizales",
        )
        await z.asignar_padres()
        chapinero = (await z.buscar_zonas("Chapinero", ciudad="Manizales", limite=10))
    padre = next(c for c in chapinero if c.nombre == "Chapinero")
    en_alto = await _inmueble(t, norte_m=2200, habitaciones=3, canon_mensual=Decimal("2800000"))
    en_central = await _inmueble(t, norte_m=-2200, habitaciones=2, canon_mensual=Decimal("3250000"))  # dentro de la tolerancia
    en_el_padre = await _inmueble(t, este_m=3000, habitaciones=2, canon_mensual=Decimal("2000000"))
    fuera_de_zona = await _inmueble(t, norte_m=9000, habitaciones=2, canon_mensual=Decimal("2000000"))
    muy_caro = await _inmueble(t, norte_m=2300, habitaciones=2, canon_mensual=Decimal("3400000"))
    una_hab = await _inmueble(t, norte_m=2400, habitaciones=1, canon_mensual=Decimal("2000000"))

    punto = _punto(padre.lat, padre.lng, zona_id=padre.id, zona_nombre="Chapinero", fuente="zona")
    r = await _buscar(
        t, {"operacion": "arriendo", "tipos": ["apartamento"], "precio_max": 3000000, "habitaciones_min": 2}, punto
    )

    assert {i.id for i in r.inmuebles} == {en_alto, en_central, en_el_padre}
    assert not {i.id for i in r.inmuebles} & {fuera_de_zona, muy_caro, una_hab}
    assert all(i.distancia_m is None for i in r.inmuebles)  # búsqueda por zona: no hay distancia que mostrar


async def test_texto_libre_sin_tildes_y_filtros_de_area_y_banos() -> None:
    t = await _negocio()
    vista = await _inmueble(t, titulo="Apartamento con vista a la montaña", area_construida_m2=Decimal("80"), banos=Decimal("2"))
    await _inmueble(t, titulo="Apartamento interior", area_construida_m2=Decimal("80"), banos=Decimal("2"))
    pequeno = await _inmueble(t, titulo="Estudio con vista a la montana", area_construida_m2=Decimal("30"), banos=Decimal("1"))

    solo_texto = await _buscar(t, {"operacion": "arriendo", "texto": "vista montana"})
    assert {i.id for i in solo_texto.inmuebles} == {vista, pequeno}
    con_area = await _buscar(t, {"operacion": "arriendo", "texto": "vista montaña", "area_min": 50, "banos_min": 2})
    assert {i.id for i in con_area.inmuebles} == {vista}
    con_tope = await _buscar(t, {"operacion": "arriendo", "area_max": 40})
    assert {i.id for i in con_tope.inmuebles} == {pequeno}


async def test_la_ciudad_escrita_como_texto_encuentra_los_inmuebles_de_esa_ciudad() -> None:
    # Visto en test (2026-12-23): «busco apartamento en Manizales» llegó como texto y no salió ninguno.
    t = await _negocio()
    manizales = await _inmueble(t, titulo="Apartamento con balcón", ciudad="Manizales")
    bogota = await _inmueble(t, titulo="Apartamento con balcón", ciudad="Bogotá")
    sin_ciudad = await _inmueble(t, titulo="Apartamento en Manizales", ciudad=None)

    async def ids(texto: str) -> set[uuid.UUID]:
        return {i.id for i in (await _buscar(t, {"operacion": "arriendo", "texto": texto})).inmuebles}

    assert await ids("Manizales") == {manizales, sin_ciudad}
    assert await ids("balcon bogota") == {bogota}
    assert await ids("Pereira") == set()


async def test_solo_publicados_vivos_y_de_la_operacion_pedida() -> None:
    t = await _negocio()
    publicado = await _inmueble(t)
    ambas = await _inmueble(t, operacion="venta_arriendo", precio_venta=Decimal("300000000"))
    await _inmueble(t, estado_comercial="borrador")
    await _inmueble(t, estado_comercial="reservado")
    await _inmueble(t, operacion="venta", precio_venta=Decimal("300000000"), canon_mensual=None)
    borrado = await _inmueble(t)
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_inmuebles set deleted_at = now() where id = :i"), {"i": borrado})

    arriendo = await _buscar(t, {"operacion": "arriendo"})
    venta = await _buscar(t, {"operacion": "venta"})

    assert {i.id for i in arriendo.inmuebles} == {publicado, ambas}
    assert ambas in {i.id for i in venta.inmuebles}
    venta_arriendo = next(i for i in venta.inmuebles if i.id == ambas)
    assert venta_arriendo.precio == Decimal("300000000.00")  # en venta, el precio es el de venta, no el canon


async def test_muestra_hasta_max_resultados_y_cuenta_el_total() -> None:
    t = await _negocio()
    for n in range(8):
        await _inmueble(t, norte_m=100 * n)
    r = await _buscar(t, {"operacion": "arriendo", "radio_m": 5000}, _punto())
    assert len(r.inmuebles) == 5 and r.total == 8
    assert [i.distancia_m for i in r.inmuebles] == sorted(i.distancia_m for i in r.inmuebles if i.distancia_m is not None)


# ------------------------------------------------------------------------------------------------ aislamiento
async def test_un_negocio_no_ve_los_inmuebles_zonas_ni_cercanias_de_otro() -> None:
    from pack_inmobiliario import cercanias
    from pack_inmobiliario import zonas as z

    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    de_a = await _inmueble(a, norte_m=100)
    de_b = await _inmueble(b, norte_m=100)
    async with tenant_scope(a):
        await z.escribir_zonas([z.ZonaOsm("Zona A", "barrio", _cuadro(LAT, LNG, 0.02), "relation/1")], ciudad="Manizales")
        zona_a = (await z.buscar_zonas("Zona A", ciudad="Manizales"))[0]
        await cercanias.escribir_pois([cercanias.PoiOsm("parque", "Parque A", LAT, LNG, "node/1")], ciudad="Manizales")
        await cercanias.recalcular_negocio(todos=True)

    en_b = await _buscar(b, {"operacion": "arriendo", "radio_m": 5000}, _punto())
    assert {i.id for i in en_b.inmuebles} == {de_b}
    por_zona_ajena = await _buscar(b, {"operacion": "arriendo"}, _punto(zona_id=zona_a.id, zona_nombre="Zona A", fuente="zona"))
    assert por_zona_ajena.inmuebles == []  # la zona de A no existe para B: ni sus hijas ni sus inmuebles
    con_parque = await _buscar(b, {"operacion": "arriendo", "cercanias": {"parque": 500}})
    assert con_parque.inmuebles == []  # el POI de A no cuenta para B
    en_a = await _buscar(a, {"operacion": "arriendo", "radio_m": 5000}, _punto())
    assert {i.id for i in en_a.inmuebles} == {de_a}


async def test_sin_negocio_en_el_scope_la_busqueda_falla_cerrada() -> None:
    from pack_inmobiliario import busqueda
    from pack_inmobiliario.config import InmobiliarioConfig

    config = InmobiliarioConfig()
    filtros = busqueda.Filtros(operacion="arriendo")
    with pytest.raises(RuntimeError, match="tenant_id requerido"):
        await busqueda.buscar(filtros, None, config)


async def test_la_consulta_corre_como_app_runtime_sin_evadir_la_rls() -> None:
    """Sin `tenant_id` fijado, ni siquiera un SELECT directo del rol de runtime ve filas (RLS forzada)."""
    from core.db.session import get_session

    t = await _negocio()
    await _inmueble(t)
    async with get_session() as s:
        assert (await s.execute(text("select current_user"))).scalar_one() == "app_runtime"
        assert (await s.execute(text("select count(*) from pack_inmobiliario_inmuebles"))).scalar_one() == 0


# ------------------------------------------------------------------------------------------------ la tool y su privacidad
def _contexto() -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="whatsapp")


def _otra_llamada(ctx: Any) -> Any:
    """Mismo cliente y conversación, nueva llamada a la tool (clave de idempotencia distinta)."""
    return type(ctx)(conversation_id=ctx.conversation_id, customer_id=ctx.customer_id, idempotency_key=uuid.uuid4().hex, channel=ctx.channel)


@pytest.fixture
def listas(monkeypatch: pytest.MonkeyPatch) -> list[list[dict[str, str]]]:
    """Intercepta el envío de la lista interactiva: guarda las filas que se habrían mandado al cliente."""
    from pack_inmobiliario import skills

    enviadas: list[list[dict[str, str]]] = []

    async def enviar(context: Any, filas: list[dict[str, str]], config: Any) -> bool:
        enviadas.append(filas)
        return True

    monkeypatch.setattr(skills, "_enviar_lista_inmuebles", enviar)
    return enviadas


async def _confirmar_lugar(context: Any, lat: float = LAT, lng: float = LNG, **kw: Any) -> None:
    from pack_inmobiliario import ubicacion

    await ubicacion.guardar_confirmada(
        context, ubicacion.Candidato(fuente=kw.pop("fuente", "geocodificador"), nombre="Calle 63", lat=lat, lng=lng, **kw)
    )


async def test_la_tool_no_entrega_coordenadas_ids_ni_distancias_exactas(listas: list[list[dict[str, str]]]) -> None:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    await _inmueble(t, norte_m=437, direccion="Calle 63 # 21-10", titulo="Apto 2H")
    await _inmueble(t, norte_m=812, direccion="Carrera 23 # 62-05")
    ctx = _contexto()
    async with tenant_scope(t):
        await _confirmar_lugar(ctx)
        salida = await skills.buscar_inmuebles({"operacion": "arriendo", "usar_ubicacion_confirmada": True, "radio_m": 1000}, ctx)

    assert salida["estado"] == "ok" and salida["cantidad_encontrados"] == 2
    distancias = [r["distancia_m"] for r in salida["mostrados"]]
    assert distancias == [400, 800]  # redondeadas a 100 m, nunca la exacta (437, 812)
    texto = repr(salida["mostrados"])  # el mensaje de guía habla de «direcciones»; los datos no deben llevarlas
    for prohibido in ("lat", "lng", "direccion", "Calle 63 #", "Carrera 23", "geom", "UUID(", "-75.5", "437", "812"):
        assert prohibido not in texto
    assert not [k for r in salida["mostrados"] for k in r if k in ("id", "inmueble_id", "codigo")]
    assert [f["id"] for f in listas[0]] == ["inm:1", "inm:2"]  # ids opacos
    assert listas[0][0]["title"].startswith("1. ")  # el número va en el título: el cliente responde con él
    assert "$1.500.000" in listas[0][0]["description"] and "~400 m" in listas[0][0]["description"]


async def test_los_ids_reales_quedan_en_redis_en_el_orden_de_la_lista(listas: list[list[dict[str, str]]]) -> None:
    import json

    from pack_inmobiliario import skills
    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis
    from core.shared.tenant import tenant_scope

    t = await _negocio()
    primero = await _inmueble(t, norte_m=100)
    segundo = await _inmueble(t, norte_m=700)
    ctx = _contexto()
    async with tenant_scope(t):
        await _confirmar_lugar(ctx)
        await skills.buscar_inmuebles({"operacion": "arriendo", "usar_ubicacion_confirmada": True, "radio_m": 1000}, ctx)
    guardado = json.loads(await get_redis().get(clave_redis(t, ctx.conversation_id, "inmuebles_mostrados")))
    assert guardado == [str(primero), str(segundo)]


async def test_la_busqueda_queda_registrada_sin_coordenada_cruda_ni_texto_y_la_supresion_la_anonimiza(
    listas: list[list[dict[str, str]]],
) -> None:
    from pack_inmobiliario import skills
    from pack_inmobiliario.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    await _inmueble(t, norte_m=300, titulo="Con vista a la montaña")
    ctx = _contexto()
    async with tenant_scope(t):
        await _confirmar_lugar(ctx, lat=5.068912345, lng=-75.517412345)
        await skills.buscar_inmuebles(
            {"operacion": "arriendo", "usar_ubicacion_confirmada": True, "radio_m": 1000, "texto": "vista montaña"}, ctx
        )
        await skills.buscar_inmuebles({"operacion": "arriendo", "precio_max": 100}, _otra_llamada(ctx))  # 0 resultados
    async with _scope(t) as s:
        filas = (await s.execute(text("select parametros, total_resultados, latencia_ms, customer_id from pack_inmobiliario_busquedas order by total_resultados desc"))).all()
    assert [f.total_resultados for f in filas] == [1, 0]
    crudo = repr(filas[0].parametros)
    assert "5.0689" not in crudo.replace("5.07", "") and "75.5174" not in crudo
    assert filas[0].parametros["ubicacion"]["celda"] == [5.07, -75.52]
    assert "montaña" not in crudo and "vista" not in crudo and filas[0].parametros["texto"]["presente"] is True
    assert all(f.customer_id == ctx.customer_id for f in filas)

    resumen = await suprimir_titular(t, ctx.customer_id)
    assert resumen.tablas.get("pack_inmobiliario_busquedas") == 2
    async with _scope(t) as s:
        despues = (await s.execute(text("select parametros, customer_id, conversation_id, total_resultados from pack_inmobiliario_busquedas"))).all()
    assert len(despues) == 2  # la estadística se conserva
    assert all(f.customer_id is None and f.conversation_id is None and f.parametros == {} for f in despues)


async def test_busquedas_es_append_only() -> None:
    from pack_inmobiliario import skills
    from sqlalchemy.exc import DBAPIError

    t = await _negocio()
    await _inmueble(t)
    ctx = _contexto()
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        await skills.simular_buscar({"operacion": "arriendo"}, ctx)  # la prueba del panel no registra
        await skills.buscar_inmuebles({"operacion": "arriendo"}, ctx)
    async with _scope(t) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_busquedas"))).scalar_one() == 1
    for sentencia in (
        "delete from pack_inmobiliario_busquedas",
        "update pack_inmobiliario_busquedas set total_resultados = 99",
        "truncate pack_inmobiliario_busquedas",
    ):
        with pytest.raises(DBAPIError):
            async with _scope(t) as s:
                await s.execute(text(sentencia))


async def test_estados_de_la_tool_ubicacion_pendiente_filtro_invalido_y_sin_resultados(
    listas: list[list[dict[str, str]]],
) -> None:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    ctx = _contexto()
    async with tenant_scope(t):
        pendiente = await skills.buscar_inmuebles({"operacion": "arriendo", "usar_ubicacion_confirmada": True}, ctx)
        sin_operacion = await skills.buscar_inmuebles({"precio_max": 1000000}, ctx)
        tipo_raro = await skills.buscar_inmuebles({"operacion": "arriendo", "tipos": ["castillo"]}, ctx)
        radio_sin_lugar = await skills.buscar_inmuebles({"operacion": "arriendo", "radio_m": 1000}, ctx)
        vacio = await skills.buscar_inmuebles({"operacion": "arriendo"}, ctx)
    assert pendiente["estado"] == "ubicacion_pendiente" and "inmo_resolver_ubicacion" in pendiente["mensaje"]
    assert sin_operacion["estado"] == "filtro_invalido"
    assert tipo_raro["estado"] == "filtro_invalido" and "apartamento" in tipo_raro["mensaje"]
    assert radio_sin_lugar["estado"] == "filtro_invalido"
    assert vacio["estado"] == "sin_resultados" and vacio["cantidad_encontrados"] == 0 and not listas


# ------------------------------------------------------------------------------------------------ rendimiento
async def _sembrar(negocio: uuid.UUID, cuantos: int) -> None:
    async with _scope(negocio) as s:
        await s.execute(
            text(
                """
                INSERT INTO pack_inmobiliario_inmuebles
                    (id, tenant_id, codigo, operacion, tipo, estado_comercial, canon_mensual, habitaciones, banos,
                     area_construida_m2, caracteristicas, titulo, ciudad, lat, lng)
                SELECT gen_random_uuid(), :t, 'P-' || n, 'arriendo', (ARRAY['apartamento','casa','local'])[1 + n % 3],
                       'publicado', 800000 + (n % 40) * 100000, 1 + n % 5, 1 + n % 3, 30 + n % 120,
                       CASE WHEN n % 4 = 0 THEN ARRAY['mascotas'] ELSE ARRAY['balcon'] END,
                       'Inmueble ' || n || CASE WHEN n % 7 = 0 THEN ' con vista a la montaña' ELSE '' END, 'Manizales',
                       :lat + ((n * 7919) % 20000 - 10000) / 100000.0, :lng + ((n * 104729) % 20000 - 10000) / 100000.0
                  FROM generate_series(1, :cuantos) n
                """
            ),
            {"t": negocio, "lat": LAT, "lng": LNG, "cuantos": cuantos},
        )
        await s.execute(text("ANALYZE pack_inmobiliario_inmuebles"))


async def test_con_diez_mil_inmuebles_el_p95_es_menor_a_300_ms_bajo_rls() -> None:
    from pack_inmobiliario import busqueda
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    t, otro = await _negocio(), await _negocio()
    await _sembrar(otro, 5000)  # otro negocio con volumen parecido: la policy debe filtrar de verdad
    await _sembrar(t, 10000)
    config = InmobiliarioConfig()
    consultas = [
        ({"operacion": "arriendo", "radio_m": 1000}, _punto()),
        ({"operacion": "arriendo", "radio_min_m": 1000, "radio_m": 3000}, _punto()),
        ({"operacion": "arriendo", "precio_max": 2000000, "habitaciones_min": 2, "caracteristicas": ["mascotas"]}, None),
        ({"operacion": "arriendo", "precio_max": 2500000, "habitaciones_min": 2, "radio_m": 2000, "tipos": ["apartamento"]}, _punto()),
        ({"operacion": "arriendo", "texto": "vista montaña"}, None),
        ({"operacion": "arriendo", "cercanias": {"parque": 500}}, None),
    ]
    tiempos: list[float] = []
    async with tenant_scope(t):
        for _ in range(8):
            for args, punto in consultas:
                filtros = busqueda.filtros_desde_argumentos(args, config, punto)
                inicio = time.perf_counter()
                await busqueda.buscar(filtros, punto, config)
                tiempos.append((time.perf_counter() - inicio) * 1000)
    tiempos.sort()
    p95 = tiempos[int(len(tiempos) * 0.95) - 1]
    print(f"p95={p95:.1f} ms mediana={statistics.median(tiempos):.1f} ms peor={tiempos[-1]:.1f} ms")
    assert p95 < 300, f"p95 {p95:.0f} ms; mediana {statistics.median(tiempos):.0f} ms; peor {tiempos[-1]:.0f} ms"
    # EXPLAIN como `app_runtime` con `app.tenant_id` fijado (get_session): la consulta de radio no evade la RLS y su
    # tiempo de ejecución en el servidor también queda por debajo del tope.
    filtros = busqueda.filtros_desde_argumentos({"operacion": "arriendo", "radio_m": 1000, "precio_max": 2500000}, config, _punto())
    async with tenant_scope(t):
        sql, parametros = busqueda.construir_consulta(filtros, config, _punto())
        from core.db.session import get_session

        async with get_session() as s:
            assert (await s.execute(text("select current_user"))).scalar_one() == "app_runtime"
            # La mejor de tres: una sola muestra con el host cargado llegó a 466 ms con el p95 de arriba en 75 ms
            # (2026-12-12). La latencia ya la mide el p95; aquí importa que el plan con RLS no sea lento de por sí.
            planes = [
                (await s.execute(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql), parametros)).scalar_one()[0]
                for _ in range(3)
            ]
    mejor = min(planes, key=lambda p: p["Execution Time"])
    assert mejor["Execution Time"] < 300, {k: mejor.get(k) for k in ("Execution Time", "Planning Time", "JIT", "Plan")}


async def test_la_numeracion_de_la_lista_es_acumulada_en_la_conversacion(listas: list[list[dict[str, str]]]) -> None:
    """`inm:3` de una lista vieja de WhatsApp debe seguir apuntando al mismo inmueble (contrato con HU-INMO-17)."""
    import json

    from pack_inmobiliario import skills
    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis
    from core.shared.tenant import tenant_scope

    t = await _negocio()
    ids = [await _inmueble(t, norte_m=100 * n, canon_mensual=Decimal(1_000_000 + 100_000 * n)) for n in range(1, 4)]
    ctx = _contexto()
    async with tenant_scope(t):
        primera = await skills.buscar_inmuebles({"operacion": "arriendo", "precio_max": 1_000_000}, ctx)  # solo ids[0] (tope 1,1 M)
        segunda = await skills.buscar_inmuebles({"operacion": "arriendo", "precio_max": 1_200_000}, _otra_llamada(ctx))  # los tres (tope 1,32 M)
    assert [r["n"] for r in primera["mostrados"]] == [1]
    numeros = {r["precio"]: r["n"] for r in segunda["mostrados"]}
    assert numeros[1_100_000] == 1  # el que ya se había mostrado conserva su número
    assert sorted(r["n"] for r in segunda["mostrados"]) == [1, 2, 3]  # el repetido conserva el 1
    guardado = json.loads(await get_redis().get(clave_redis(t, ctx.conversation_id, "inmuebles_mostrados")))
    assert guardado[0] == str(ids[0]) and set(guardado) <= {str(i) for i in ids} and len(guardado) == 3
    assert numeros and listas[1][0]["id"].startswith("inm:")


async def test_sobre_presupuesto_se_marca_y_va_despues_de_lo_que_cabe() -> None:
    t = await _negocio()
    cabe = await _inmueble(t, canon_mensual=Decimal("2900000"), norte_m=500)
    pasa = await _inmueble(t, canon_mensual=Decimal("3200000"), norte_m=10)  # más cerca, pero sobre el presupuesto
    r = await _buscar(t, {"operacion": "arriendo", "precio_max": 3000000, "radio_m": 1000}, _punto())
    assert [i.id for i in r.inmuebles] == [cabe, pasa]
    assert [i.sobre_presupuesto for i in r.inmuebles] == [False, True]


async def test_los_radios_se_ajustan_a_multiplos_de_100_m() -> None:
    from pack_inmobiliario import busqueda
    from pack_inmobiliario.config import InmobiliarioConfig

    f = busqueda.filtros_desde_argumentos(
        {"operacion": "arriendo", "radio_min_m": 1049, "radio_m": 2999, "cercanias": {"parque": 333}}, InmobiliarioConfig(), _punto()
    )
    assert (f.radio_min_m, f.radio_m, f.cercanias["parque"]) == (1000, 3000, 300)


async def test_tope_diario_de_busquedas_por_conversacion(listas: list[list[dict[str, str]]], monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import cercanias, skills
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    async def config(_: Any) -> Any:
        return InmobiliarioConfig(max_busquedas_por_conversacion_dia=2)

    monkeypatch.setattr(cercanias, "cargar_config", config)
    t = await _negocio()
    ctx = _contexto()
    async with tenant_scope(t):
        estados = []
        for _ in range(3):
            estados.append((await skills.buscar_inmuebles({"operacion": "arriendo"}, _otra_llamada(ctx)))["estado"])
    assert estados == ["sin_resultados", "sin_resultados", "tope_diario"]


async def test_un_reintento_con_la_misma_clave_no_registra_dos_veces(listas: list[list[dict[str, str]]]) -> None:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    ctx = _contexto()
    async with tenant_scope(t):
        await skills.buscar_inmuebles({"operacion": "arriendo"}, ctx)
        await skills.buscar_inmuebles({"operacion": "arriendo"}, ctx)
    async with _scope(t) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_busquedas"))).scalar_one() == 1
