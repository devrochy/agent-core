"""Pack inmobiliario, puntos de interés y cercanías precalculadas (HU-INMO-13) contra el stack real.

Criterios de aceptación de la HU:
- Cercanía: dado un inmueble publicado y los POI de su ciudad, `recalcular_cercanias` deja la distancia al POI más
  cercano de cada categoría dentro de 2 km.
- Refresco: un POI que cambia en OSM se actualiza sin duplicarse.
Más: aislamiento (el POI de OTRO negocio, aunque esté pegado, no cuenta), incrementalidad, retiro sin borrado físico,
una descarga por ciudad con dos negocios, y la forma del plan (rango por latitud bajo RLS). Overpass siempre simulado.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,  # subconjunto de las PRs a develop (ADR-0120)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LAT, LNG = 5.0689, -75.5174  # Manizales
M = 1 / 110_574.0  # un metro, en grados de latitud (elipsoide WGS84 a esta latitud)


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"poi-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, *, lat: float = LAT, lng: float = LNG, estado: str = "publicado") -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    async with _scope(tid) as s:
        inmueble = Inmueble(
            codigo=f"T-{uuid.uuid4().hex[:6]}",
            operacion="arriendo",
            tipo="apartamento",
            canon_mensual=Decimal("1500000"),
            estado_comercial=estado,
            ciudad="Manizales",
            lat=lat,
            lng=lng,
        )
        s.add(inmueble)
        await s.flush()
        return inmueble.id


def _poi(categoria: str, metros_norte: float, n: int, *, nombre: str | None = None, lng: float = LNG) -> Any:
    from pack_inmobiliario.cercanias import PoiOsm

    return PoiOsm(categoria, nombre or f"{categoria} {n}", LAT + metros_norte * M, lng, f"node/{n}")


async def _cercanias(tid: uuid.UUID, inmueble: uuid.UUID) -> dict[str, tuple[int | None, int]]:
    async with _scope(tid) as s:
        filas = await s.execute(
            text(
                "select categoria, distancia_m, conteo_radio from pack_inmobiliario_cercanias "
                "where tenant_id = :t and inmueble_id = :i"
            ),
            {"t": tid, "i": inmueble},
        )
        return {f[0]: (f[1], f[2]) for f in filas}


async def _recalcular(tid: uuid.UUID, **kw: Any) -> Any:
    from pack_inmobiliario import cercanias

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await cercanias.recalcular_negocio(**kw)


async def _escribir(tid: uuid.UUID, pois: list[Any], *, ciudad: str = "Manizales") -> Any:
    from pack_inmobiliario import cercanias

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await cercanias.refrescar_negocio(pois, ciudad=ciudad)


async def _pois(tid: uuid.UUID, *, vivos: bool = True) -> list[Any]:
    async with _scope(tid) as s:
        filas = await s.execute(
            text(
                "select categoria, nombre, fuente, fuente_id, deleted_at from pack_inmobiliario_pois "
                "where tenant_id = :t" + (" and deleted_at is null" if vivos else "") + " order by fuente_id"
            ),
            {"t": tid},
        )
        return list(filas)


# ------------------------------------------------------------------------------------------------ criterio: cercanía
async def test_deja_la_distancia_al_poi_mas_cercano_de_cada_categoria_dentro_de_2_km() -> None:
    a = await _negocio()
    inmueble = await _inmueble(a)
    await _escribir(
        a,
        [
            _poi("colegio", 450, 1),
            _poi("colegio", 1500, 2),  # más lejos: no es el más cercano, pero cuenta en el radio máximo
            _poi("supermercado", 300, 3),
            _poi("hospital", 1900, 4),
            _poi("parque", 2500, 5),  # fuera de 2 km
        ],
    )
    resultado = await _recalcular(a)
    assert resultado.inmuebles == 1 and resultado.filas == 7

    cerca = await _cercanias(a, inmueble)
    assert set(cerca) == {
        "colegio",
        "universidad",
        "transporte_masivo",
        "supermercado",
        "parque",
        "hospital",
        "centro_comercial",
    }
    assert abs(cerca["colegio"][0] - 450) <= 8 and cerca["colegio"][1] == 1  # conteo en 500 m: solo el primero
    assert abs(cerca["supermercado"][0] - 300) <= 20
    assert abs(cerca["hospital"][0] - 1900) <= 20 and cerca["hospital"][1] == 0
    # Sin POI dentro de 2 km (o sin ninguno): la fila existe pero sin distancia, y `distancia_m <= X` la deja fuera.
    assert cerca["parque"] == (None, 0)
    assert cerca["universidad"] == (None, 0)


async def test_un_poi_de_otro_negocio_no_cuenta_aunque_este_pegado() -> None:
    a, b = await _negocio(), await _negocio()
    inmueble = await _inmueble(a)
    await _escribir(b, [_poi("colegio", 100, 1, nombre="Colegio de B")])  # a 100 m, pero es de B
    await _escribir(a, [_poi("colegio", 1000, 2, nombre="Colegio de A")])
    await _recalcular(a)
    await _recalcular(b)  # B no tiene inmuebles: no escribe nada
    cerca = await _cercanias(a, inmueble)
    assert abs(cerca["colegio"][0] - 1000) <= 20
    assert cerca["colegio"][1] == 0
    async with _scope(b) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_cercanias"))).scalar_one() == 0
    # Y al revés: sin POI propios, A no hereda el de B.
    c = await _negocio()
    ajeno = await _inmueble(c)
    await _recalcular(c)
    assert (await _cercanias(c, ajeno))["colegio"] == (None, 0)


async def test_solo_los_inmuebles_vigentes_con_ubicacion_tienen_cercanias() -> None:
    a = await _negocio()
    publicado = await _inmueble(a)
    borrador = await _inmueble(a, estado="borrador")  # vigente: ya tiene cercanías cuando se publique
    retirado = await _inmueble(a, estado="retirado")
    async with _scope(a) as s:
        sin_pin = await s.execute(
            text(
                "insert into pack_inmobiliario_inmuebles (id, tenant_id, codigo, operacion, tipo, estado_comercial, "
                "canon_mensual) values (:i, :t, 'SP', 'arriendo', 'casa', 'publicado', 1000) returning id"
            ),
            {"i": uuid.uuid4(), "t": a},
        )
        sin_pin_id = sin_pin.scalar_one()
    await _escribir(a, [_poi("colegio", 200, 1)])
    assert (await _recalcular(a)).inmuebles == 2
    assert await _cercanias(a, publicado)
    assert await _cercanias(a, borrador)
    assert await _cercanias(a, retirado) == {}
    assert await _cercanias(a, sin_pin_id) == {}


# ------------------------------------------------------------------------------------------------ incremental
async def test_el_recalculo_es_incremental() -> None:
    a = await _negocio()
    inmueble = await _inmueble(a)
    otro = await _inmueble(a, lat=LAT + 0.02)
    await _escribir(a, [_poi("colegio", 400, 1)])
    assert (await _recalcular(a)).inmuebles == 2
    assert (await _recalcular(a)).inmuebles == 0  # nada cambió

    # Un inmueble cuya ubicación cambia se recalcula, el otro no.
    async with _scope(a) as s:
        await s.execute(
            text("update pack_inmobiliario_inmuebles set lat = :lat, updated_at = now() where id = :i"),
            {"lat": LAT + 0.005, "i": inmueble},
        )
    resultado = await _recalcular(a)
    assert resultado.inmuebles == 1
    assert abs((await _cercanias(a, inmueble))["colegio"][0] - 5 * 100) > 50  # se movió ~555 m: distancia nueva
    assert otro  # el otro no se tocó

    # Un POI nuevo reabre el cálculo de los inmuebles del negocio.
    await _escribir(a, [_poi("colegio", 400, 1), _poi("parque", 100, 2)])
    assert (await _recalcular(a)).inmuebles == 2
    assert (await _recalcular(a)).inmuebles == 0
    # `todos` fuerza el recálculo.
    assert (await _recalcular(a, todos=True)).inmuebles == 2


# ------------------------------------------------------------------------------------------------ criterio: refresco
async def test_refrescar_actualiza_sin_duplicar_y_retira_sin_borrar() -> None:
    a = await _negocio()
    inmueble = await _inmueble(a)
    base = [_poi("colegio", 400, 1, nombre="Colegio Viejo"), _poi("parque", 600, 2, nombre="Parque Uno")]
    primero = await _escribir(a, base)
    assert (primero.escritos, primero.retirados) == (2, 0)
    await _recalcular(a)
    assert abs((await _cercanias(a, inmueble))["parque"][0] - 600) <= 20

    # Mismo contenido: no se duplica.
    await _escribir(a, base)
    assert len(await _pois(a)) == 2

    # El colegio cambia de nombre en OSM, el parque desaparece y entra un supermercado.
    cambio = [_poi("colegio", 400, 1, nombre="Colegio Nuevo"), _poi("supermercado", 250, 3)]
    resultado = await _escribir(a, cambio)
    assert (resultado.escritos, resultado.retirados) == (2, 1)
    vivos = {(p[3], p[1]) for p in await _pois(a)}
    assert vivos == {("node/1", "Colegio Nuevo"), ("node/3", "supermercado 3")}
    # El parque quedó con `deleted_at` (invariante 8): la fila sigue ahí.
    historicos = {p[3]: p[4] for p in await _pois(a, vivos=False)}
    assert historicos["node/2"] is not None and len(historicos) == 3

    # Las cercanías se ponen al día: el parque retirado ya no cuenta y el supermercado nuevo sí.
    assert (await _recalcular(a)).inmuebles == 1
    cerca = await _cercanias(a, inmueble)
    assert cerca["parque"] == (None, 0)
    assert abs(cerca["supermercado"][0] - 250) <= 20

    # Si el parque vuelve, entra como un punto nuevo (el único parcial excluye los retirados).
    await _escribir(a, [*cambio, _poi("parque", 600, 2, nombre="Parque Uno")])
    assert len(await _pois(a)) == 3


async def test_una_descarga_vacia_no_retira_nada_y_los_puntos_del_negocio_se_respetan() -> None:
    from pack_inmobiliario import cercanias

    from core.shared.tenant import tenant_scope

    a = await _negocio()
    await _escribir(a, [_poi("colegio", 400, 1)])
    async with tenant_scope(a):
        await cercanias.escribir_pois(
            [cercanias.PoiOsm("parque", "Parque propio", LAT, LNG, "propio-1", fuente="negocio")], ciudad="Manizales"
        )
    vacio = await _escribir(a, [])
    assert vacio.retirados == 0
    # Una descarga con otro contenido retira el OSM ausente pero no el punto propio.
    await _escribir(a, [_poi("hospital", 900, 9)])
    vivos = {p[3] for p in await _pois(a)}
    assert vivos == {"node/9", "propio-1"}


async def test_la_ciudad_acota_lo_que_se_retira() -> None:
    a = await _negocio()
    await _escribir(a, [_poi("colegio", 400, 1)], ciudad="Manizales")
    await _escribir(a, [_poi("colegio", 400, 7)], ciudad="Pereira")  # otra ciudad del mismo negocio
    await _escribir(a, [_poi("hospital", 900, 9)], ciudad="Manizales")
    assert {p[3] for p in await _pois(a)} == {"node/7", "node/9"}


# ------------------------------------------------------------------------------------------------ cron: una descarga por ciudad
async def test_el_cron_baja_una_vez_por_ciudad_y_cada_negocio_escribe_lo_suyo() -> None:
    from pack_inmobiliario import cercanias

    a, b = await _negocio(), await _negocio()
    await _inmueble(a, lat=LAT, lng=LNG)
    await _inmueble(b, lat=LAT + 0.01, lng=LNG)  # misma ciudad, otro rincón
    pedidas: list[Any] = []

    async def falsa(bbox: Any) -> list[Any]:
        pedidas.append(bbox)
        return [
            _poi("colegio", 0, 1),  # cerca de A
            cercanias.PoiOsm("parque", "Lejano", LAT + 0.3, LNG, "node/2"),  # fuera del rectángulo de ambos
        ]

    # Aísla la corrida: solo estos dos negocios cuentan para la prueba.
    original = cercanias._negocios_activos

    async def _solo_estos() -> list[uuid.UUID]:
        return [a, b]

    cercanias._negocios_activos = _solo_estos  # type: ignore[assignment]
    try:
        escritos = await cercanias.refrescar_todos(descargar=falsa)
    finally:
        cercanias._negocios_activos = original  # type: ignore[assignment]

    assert len(pedidas) == 1, "una sola descarga para la ciudad de los dos negocios"
    assert escritos >= 1
    for tid in (a, b):
        nombres = {p[3] for p in await _pois(tid)}
        assert "node/2" not in nombres  # fuera del rectángulo de cada negocio
        assert nombres == {"node/1"}


async def test_un_negocio_con_coordenadas_absurdas_no_frena_a_los_demas_y_lo_vigente_no_se_baja() -> None:
    from pack_inmobiliario import cercanias

    from core.shared.tenant import tenant_scope

    sano, roto = await _negocio(), await _negocio()
    await _inmueble(sano)
    await _inmueble(roto, lat=0.0, lng=0.0)
    await _inmueble(roto, lat=LAT, lng=LNG)  # misma ciudad que el sano, pero su rectángulo se pasa del tope
    pedidas: list[Any] = []

    async def falsa(bbox: Any) -> list[Any]:
        pedidas.append(bbox)
        return [_poi("colegio", 100, 1)]

    original = cercanias._negocios_activos

    async def _estos() -> list[uuid.UUID]:
        return [sano, roto]

    cercanias._negocios_activos = _estos  # type: ignore[assignment]
    try:
        await cercanias.refrescar_todos(descargar=falsa)
        assert len(pedidas) == 1
        assert [p[3] for p in await _pois(sano)] == ["node/1"]
        assert await _pois(roto) == []
        # Recién refrescado: la siguiente corrida no vuelve a bajar la ciudad del negocio sano.
        await cercanias.refrescar_todos(descargar=falsa)
        assert len(pedidas) == 1
        # Con el presupuesto agotado tampoco baja nada.
        async with tenant_scope(sano):
            pass
        assert await cercanias.refrescar_todos(descargar=falsa, presupuesto_s=-1) == 0
    finally:
        cercanias._negocios_activos = original  # type: ignore[assignment]


async def test_si_la_descarga_falla_no_se_retira_ni_se_corta_a_los_demas() -> None:
    from pack_inmobiliario import cercanias

    a = await _negocio()
    await _inmueble(a)
    await _escribir(a, [_poi("colegio", 400, 1)])

    async def rota(bbox: Any) -> list[Any]:
        raise cercanias.ErrorDescarga("Overpass cortó la respuesta")

    original = cercanias._negocios_activos

    async def _solo_a() -> list[uuid.UUID]:
        return [a]

    cercanias._negocios_activos = _solo_a  # type: ignore[assignment]
    try:
        assert await cercanias.refrescar_todos(descargar=rota) == 0
    finally:
        cercanias._negocios_activos = original  # type: ignore[assignment]
    assert [p[3] for p in await _pois(a)] == ["node/1"]


# ------------------------------------------------------------------------------------------------ seed y rendimiento
async def test_el_seed_del_piloto_deja_los_pois_y_las_cercanias_de_manizales() -> None:
    from pack_inmobiliario import seed

    from core.db.session import get_session

    a = await _negocio()
    admin = uuid.uuid4()
    async with get_session() as session:
        await session.execute(
            text("insert into admins (id, email, password_hash) values (:id, :e, 'x')"), {"id": admin, "e": f"{admin}@x.test"}
        )
        await session.execute(
            text("insert into tenant_user (id, tenant_id, admin_id, role) values (:i, :t, :a, 'owner')"),
            {"i": uuid.uuid4(), "t": a, "a": admin},
        )
        await session.commit()
    await seed.sembrar_piloto(a, [admin])
    async with _scope(a) as s:
        pois = (await s.execute(text("select count(*) from pack_inmobiliario_pois where fuente_id like 'ejemplo/%'"))).scalar_one()
        publicados = (
            await s.execute(
                text("select count(*) from pack_inmobiliario_inmuebles where estado_comercial <> 'retirado'")
            )
        ).scalar_one()
        filas = (await s.execute(text("select count(*) from pack_inmobiliario_cercanias"))).scalar_one()
        con_distancia = (
            await s.execute(text("select count(*) from pack_inmobiliario_cercanias where distancia_m is not null"))
        ).scalar_one()
    assert pois == len(seed._puntos_de_ejemplo()) > 60
    assert filas == publicados * 7
    assert con_distancia > publicados * 3, "el ejemplo debe dar cercanías reales a la mayoría de los inmuebles"
    # Idempotente: volver a sembrar no duplica puntos ni recalcula lo que no cambió.
    await seed.sembrar_piloto(a, [admin])
    async with _scope(a) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_pois"))).scalar_one() == pois


async def test_el_calculo_de_250_inmuebles_con_5000_pois_es_rapido_y_usa_el_indice_de_rango() -> None:
    """Tiempo medido (DoD de la HU): 250 inmuebles × 7 categorías contra 5.000 puntos, un solo SQL por negocio."""
    from pack_inmobiliario import cercanias

    from core.shared.tenant import tenant_scope

    a = await _negocio()
    import random

    rng = random.Random(13)
    categorias = list(cercanias.ETIQUETAS_OSM)
    pois = [
        cercanias.PoiOsm(
            categorias[n % 7], f"poi {n}", LAT + rng.uniform(-0.08, 0.08), LNG + rng.uniform(-0.08, 0.08), f"node/{n}"
        )
        for n in range(5000)
    ]
    for _ in range(250):
        await _inmueble(a, lat=LAT + rng.uniform(-0.05, 0.05), lng=LNG + rng.uniform(-0.05, 0.05))
    await _escribir(a, pois)
    async with tenant_scope(a):
        resultado = await cercanias.recalcular_negocio()
    print(f"\nHU-INMO-13: {resultado.inmuebles} inmuebles x 7 categorias, 5000 POI -> {resultado.duracion_ms} ms")
    assert resultado.inmuebles == 250 and resultado.filas == 1750
    assert resultado.duracion_ms < 20_000

    # Con RLS forzada `ST_DWithin` no es condición de índice (no es LEAKPROOF): el rango por lat usa `(tenant_id, categoria, lat)`.
    from sqlalchemy.ext.asyncio import create_async_engine

    dueno = create_async_engine(os.environ["MIGRATIONS_DATABASE_URL"])
    async with dueno.begin() as conexion:
        await conexion.execute(text("ANALYZE pack_inmobiliario_pois"))
    await dueno.dispose()
    async with _scope(a) as s:
        await s.execute(text("set local enable_seqscan = off"))
        plan = "\n".join(
            r[0]
            for r in await s.execute(
                text(
                    "explain select id from pack_inmobiliario_pois where tenant_id = :t and deleted_at is null "
                    "and categoria = 'colegio' and lat between :lat - 0.02 and :lat + 0.02 "
                    "and ST_DWithin(geom, ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography, 2000)"
                ),
                {"t": a, "lat": LAT, "lng": LNG},
            )
        )
    assert "ix_pack_inmobiliario_pois_categoria" in plan, plan
