"""HU-INMO-41 · Mercado e inventario contra la BD real (RLS).

Gherkin de la HU:
- Precio por zona: por zona, operación y tipo, mediana de precio/m², número de inmuebles, días en el mercado y tendencia mensual.
- Estancados: publicado hace más de `dias_estancado` sin visitas, con su precio frente al rango del CMA si existe.
- Atípicos al importar: un precio/m² fuera de 1,5 × IQR (o |z| > 3) se marca como advertencia, sin bloquear la fila.
- Asesor: solo ve sus inmuebles.
Más: otro negocio no suma, `EXPLAIN` bajo RLS de las tres consultas y el API.
"""

from __future__ import annotations

import csv
import io
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from _api_helpers import api_headers, uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/pack/inmobiliario/mercado"
# El historial lo escribe el trigger con el reloj real: se consulta «dentro de 60 días» y se publica 120 antes de esa fecha.
REAL = datetime.now(UTC)
AHORA = REAL + timedelta(days=60)


@pytest.fixture(autouse=True)
def _pack_cargado() -> None:
    from core.plugin_manager import plugin_manager

    if "pack_inmobiliario" not in {m.id for m in plugin_manager.list_modules()}:
        plugin_manager.scan()


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("mkt")
    tid, _ = await onboard_tenant(
        name=f"Mercado {slug}",
        slug=slug,
        persona={"tone": "cercano"},
        admin_email="admin@local",
        packs=["pack_inmobiliario"],
        sembrar_ejemplos=False,
    )
    return tid


async def _inmueble(tid: uuid.UUID, codigo: str, **kw: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    datos: dict[str, Any] = {
        "operacion": "venta", "tipo": "apartamento", "estado_comercial": "publicado", "barrio_texto": "Palogrande",
        "area_construida_m2": Decimal("100"), "publicado_at": AHORA - timedelta(days=30),
    }  # fmt: skip
    datos.update(kw)
    async with tenant_scope(tid):
        async with get_session() as s:
            i = Inmueble(tenant_id=tid, codigo=codigo, **datos)
            s.add(i)
            await s.flush()
            return i.id


async def _sembrar(tid: uuid.UUID, asesor: uuid.UUID | None = None) -> dict[str, uuid.UUID]:
    """Palogrande/apartamento/venta: m² de 4,0 · 4,2 · 4,4 millones (mediana 4,2) más un vendido a 3,8 m. Una casa y un arriendo aparte."""
    ids: dict[str, uuid.UUID] = {}
    for cod, precio, dias in (("V1", 400_000_000, 20), ("V2", 420_000_000, 40), ("V3", 440_000_000, 60)):
        ids[cod] = await _inmueble(tid, cod, precio_venta=Decimal(precio), publicado_at=AHORA - timedelta(days=dias), asesor_admin_id=asesor)
    ids["VEND"] = await _inmueble(
        tid, "VEND", estado_comercial="vendido", precio_venta=Decimal(410_000_000), precio_cierre=Decimal(380_000_000),
        publicado_at=AHORA - timedelta(days=100), cerrado_at=AHORA - timedelta(days=10), asesor_admin_id=asesor,
    )  # fmt: skip
    ids["CASA"] = await _inmueble(tid, "CASA", tipo="casa", precio_venta=Decimal(600_000_000), area_construida_m2=Decimal(200))
    ids["ARR"] = await _inmueble(tid, "ARR", operacion="arriendo", canon_mensual=Decimal(2_000_000), area_construida_m2=Decimal(50))
    ids["BORR"] = await _inmueble(tid, "BORR", estado_comercial="borrador", precio_venta=Decimal(1), publicado_at=None)  # no cuenta
    ids["AMBOS"] = await _inmueble(
        tid, "AMBOS", operacion="venta_arriendo", tipo="local", precio_venta=Decimal(500_000_000), canon_mensual=Decimal(5_000_000)
    )  # fmt: skip
    return ids


def _g(m: Any, zona: str, op: str, tipo: str) -> Any:
    return next((g for g in m.grupos if (g.zona, g.operacion, g.tipo) == (zona, op, tipo)), None)


@pytest.mark.asyncio(loop_scope="session")
async def test_precio_por_zona_operacion_y_tipo() -> None:
    from pack_inmobiliario import mercado

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _sembrar(tid)
    async with tenant_scope(tid):
        m = await mercado.mercado(ahora=AHORA)
    g = _g(m, "Palogrande", "venta", "apartamento")
    assert (g.n_inmuebles, g.mediana_m2) == (3, 4_200_000.0)
    assert g.dias_mercado_mediana == 40.0  # 20, 40 y 60 días
    assert (g.n_cierres, g.mediana_cierre_m2, g.dias_hasta_cierre_mediana) == (1, 3_800_000.0, 90.0)
    assert (_g(m, "Palogrande", "venta", "casa").mediana_m2, _g(m, "Palogrande", "arriendo", "apartamento").mediana_m2) == (3_000_000.0, 40_000.0)
    # «venta_arriendo» cuenta en las dos operaciones; el borrador no cuenta en ninguna.
    assert _g(m, "Palogrande", "venta", "local").n_inmuebles == 1 and _g(m, "Palogrande", "arriendo", "local").n_inmuebles == 1
    assert sum(g.n_inmuebles for g in m.grupos) == 3 + 1 + 1 + 2

    solo_venta = await _con(tid, mercado.mercado(ahora=AHORA, operacion="venta", tipo="casa"))
    assert [(g.operacion, g.tipo) for g in solo_venta.grupos] == [("venta", "casa")]


async def _con(tid: uuid.UUID, corrutina: Any) -> Any:
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await corrutina


@pytest.mark.asyncio(loop_scope="session")
async def test_la_tendencia_usa_el_historial_de_precio_y_los_cierres() -> None:
    from pack_inmobiliario import mercado
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ids = await _sembrar(tid)
    # V1 baja de 400 a 360 millones HOY (reloj real): el trigger deja la fila del historial.
    async with tenant_scope(tid):
        async with get_session() as s:
            (await s.get(Inmueble, (ids["V1"], tid))).precio_venta = Decimal(360_000_000)  # type: ignore[union-attr]
    m = await _con(tid, mercado.mercado(ahora=AHORA, meses=4, operacion="venta", tipo="apartamento"))
    g = _g(m, "Palogrande", "venta", "apartamento")
    assert len(g.tendencia) == 4 and [p.mes for p in g.tendencia] == m.meses
    # Al cierre del último mes están publicados V1, V2 y V3 (V1 ya a 3,6 millones por m²): mediana 4,2.
    assert (g.tendencia[-1].n_publicados, g.tendencia[-1].mediana_publicado_m2) == (3, 4_200_000.0)
    # Cierre del vendido: 10 días antes de AHORA → cae en el mes de AHORA o en el anterior, con 3,8 millones por m².
    cierres = [p for p in g.tendencia if p.n_cierres]
    assert len(cierres) == 1 and cierres[0].mediana_cierre_m2 == 3_800_000.0


@pytest.mark.asyncio(loop_scope="session")
async def test_la_serie_reconstruye_el_precio_vigente_de_cada_mes() -> None:
    """Un único inmueble: 400 millones al publicar, 300 después de HOY. Meses anteriores al cambio: 4,0; posteriores: 3,0."""
    from pack_inmobiliario import mercado
    from pack_inmobiliario.models import Inmueble

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    uno = await _inmueble(tid, "UNO", precio_venta=Decimal(400_000_000), publicado_at=REAL - timedelta(days=100))
    async with tenant_scope(tid):
        async with get_session() as s:
            (await s.get(Inmueble, (uno, tid))).precio_venta = Decimal(300_000_000)  # type: ignore[union-attr]
    ahora = REAL + timedelta(days=75)
    m = await _con(tid, mercado.mercado(ahora=ahora, meses=5))
    serie = {p.mes: p.mediana_publicado_m2 for p in _g(m, "Palogrande", "venta", "apartamento").tendencia}
    mes_cambio = REAL.astimezone(ZoneInfo("America/Bogota")).strftime("%Y-%m")  # el mes del negocio, no el de UTC
    for mes, valor in serie.items():
        if valor is None:
            continue
        assert valor == (3_000_000.0 if mes >= mes_cambio else 4_000_000.0), (mes, valor)
    assert 3_000_000.0 in serie.values() and 4_000_000.0 in serie.values()
    # Esta HU no debe cambiar el precio publicado más reciente: el resumen usa el precio actual.
    assert _g(m, "Palogrande", "venta", "apartamento").mediana_m2 == 3_000_000.0


@pytest.mark.asyncio(loop_scope="session")
async def test_estancados_con_su_precio_frente_al_cma() -> None:
    from pack_inmobiliario import mercado
    from pack_inmobiliario.models import CmaCalculo, Visita

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    viejo_sin_cma = await _inmueble(tid, "E-SIN", precio_venta=Decimal(400_000_000), publicado_at=AHORA - timedelta(days=90))
    caro = await _inmueble(tid, "E-CARO", precio_venta=Decimal(500_000_000), publicado_at=AHORA - timedelta(days=80))
    barato = await _inmueble(tid, "E-BARATO", precio_venta=Decimal(300_000_000), publicado_at=AHORA - timedelta(days=70))
    con_visita = await _inmueble(tid, "E-VISITA", precio_venta=Decimal(400_000_000), publicado_at=AHORA - timedelta(days=90))
    cancelada = await _inmueble(tid, "E-CANCELADA", precio_venta=Decimal(400_000_000), publicado_at=AHORA - timedelta(days=65))
    await _inmueble(tid, "E-NUEVO", precio_venta=Decimal(400_000_000), publicado_at=AHORA - timedelta(days=59))  # aún no
    await _inmueble(tid, "E-RESERVADO", estado_comercial="reservado", precio_venta=Decimal(400_000_000), publicado_at=AHORA - timedelta(days=90))
    async with tenant_scope(tid):
        async with get_session() as s:
            for inm, bajo, medio, alto in ((caro, 380, 400, 420), (barato, 380, 400, 420)):
                s.add(CmaCalculo(inmueble_id=inm, operacion="venta", rango_bajo=Decimal(bajo * 1_000_000), rango_medio=Decimal(medio * 1_000_000),
                                 rango_alto=Decimal(alto * 1_000_000), n_comparables=5))  # fmt: skip
            inicio = AHORA - timedelta(days=5)
            s.add(Visita(inmueble_id=con_visita, reserva_ref="r1", inicio=inicio, fin=inicio + timedelta(hours=1), estado="agendada"))
            s.add(Visita(inmueble_id=cancelada, reserva_ref="r2", inicio=inicio, fin=inicio + timedelta(hours=1), estado="cancelada"))
    lista = await _con(tid, mercado.estancados(dias=60, ahora=AHORA))
    por_codigo = {e.codigo: e for e in lista}
    # Con visita real fuera; la cancelada no cuenta como visita; reservado y recién publicado fuera.
    assert set(por_codigo) == {"E-SIN", "E-CARO", "E-BARATO", "E-CANCELADA"}
    assert [e.codigo for e in lista] == ["E-SIN", "E-CARO", "E-BARATO", "E-CANCELADA"]  # del más viejo al más nuevo
    assert por_codigo["E-SIN"].cma is None and por_codigo["E-SIN"].posicion_cma is None
    assert por_codigo["E-CARO"].posicion_cma == "por_encima" and por_codigo["E-BARATO"].posicion_cma == "por_debajo"
    assert por_codigo["E-CARO"].cma.medio == Decimal(400_000_000)  # type: ignore[union-attr]
    assert (por_codigo["E-SIN"].dias_publicado, por_codigo["E-SIN"].precio_m2) == (90, 4_000_000)
    assert viejo_sin_cma and cancelada
    # Con otro umbral cambia la lista.
    assert {e.codigo for e in await _con(tid, mercado.estancados(dias=85, ahora=AHORA))} == {"E-SIN"}
    assert {e.codigo for e in await _con(tid, mercado.estancados(dias=60, ahora=AHORA, operacion="arriendo"))} == set()


@pytest.mark.asyncio(loop_scope="session")
async def test_el_asesor_solo_ve_sus_inmuebles_y_otro_negocio_no_suma() -> None:
    from pack_inmobiliario import mercado
    from sqlalchemy import select

    from core.db.models import Admin
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    async with get_session() as s:
        admin_id = (await s.execute(select(Admin.id).where(Admin.email == "admin@local"))).scalar_one()
    await _sembrar(a, asesor=admin_id)
    await _inmueble(b, "B-1", precio_venta=Decimal(900_000_000), publicado_at=AHORA - timedelta(days=90))
    suyo = await _con(a, mercado.mercado(ahora=AHORA, asesor_admin_id=admin_id))
    ajeno = await _con(a, mercado.mercado(ahora=AHORA, asesor_admin_id=uuid.uuid4()))
    assert _g(suyo, "Palogrande", "venta", "apartamento").n_inmuebles == 3 and _g(suyo, "Palogrande", "venta", "casa") is None  # CASA no es suya
    assert ajeno.grupos == []
    assert await _con(a, mercado.estancados(dias=60, ahora=AHORA, asesor_admin_id=uuid.uuid4())) == []
    assert {e.codigo for e in await _con(a, mercado.estancados(dias=60, ahora=AHORA, asesor_admin_id=admin_id))} == {"V3"}
    # El negocio b solo ve lo suyo.
    solo_b = await _con(b, mercado.mercado(ahora=AHORA))
    assert [(g.n_inmuebles, g.mediana_m2) for g in solo_b.grupos] == [(1, 9_000_000.0)]
    assert [e.codigo for e in await _con(b, mercado.estancados(dias=60, ahora=AHORA))] == ["B-1"]
    assert tenant_scope


@pytest.mark.asyncio(loop_scope="session")
async def test_explain_bajo_rls_de_las_tres_consultas() -> None:
    from pack_inmobiliario import mercado

    tid = await _negocio()
    await _sembrar(tid)
    for nombre in ("resumen", "tendencia", "estancados"):
        plan = await _con(tid, mercado.plan_de_consulta(nombre, ahora=AHORA))
        texto = "\n".join(plan)
        assert "pack_inmobiliario_inmuebles" in texto, nombre
        # RLS: la política `tenant_isolation` filtra por `app.tenant_id`, y la consulta además filtra por `tenant_id`.
        assert "tenant_id" in texto, nombre
    # Con la RLS en vigor, un negocio sin sesión de scope no ve filas de otro (la tabla está forzada).
    async with __import__("core.db.session", fromlist=["get_session"]).get_session() as s:
        n = (await s.execute(text("select count(*) from pack_inmobiliario_inmuebles"))).scalar_one()
    assert n == 0


def _csv(filas: list[dict[str, str]]) -> bytes:
    salida = io.StringIO()
    w = csv.DictWriter(salida, fieldnames=sorted({c for f in filas for c in f}))
    w.writeheader()
    w.writerows(filas)
    return salida.getvalue().encode()


def _fila(n: int, m2: int, **extra: str) -> dict[str, str]:
    return {"codigo": f"IMP-{n:03d}", "operacion": "venta", "tipo": "apartamento", "precio_venta": str(m2 * 100), "area_construida": "100",
            "area_construida_m2": "100", "barrio": "Palogrande", "barrio_texto": "Palogrande", **extra}  # fmt: skip


@pytest.mark.asyncio(loop_scope="session")
async def test_la_importacion_marca_atipicos_como_advertencia_sin_bloquear() -> None:
    from pack_inmobiliario import importacion

    tid = await _negocio()
    normales = [4_000_000, 4_200_000, 4_100_000, 3_900_000, 4_300_000, 4_000_000, 4_150_000, 3_950_000]
    filas = [_fila(i, v) for i, v in enumerate(normales)]
    filas.append(_fila(50, 12_000_000))  # atípico por encima
    filas.append(_fila(51, 4_100_000, barrio="Chipre", barrio_texto="Chipre"))  # otra zona, sin muestra: no se juzga
    contenido = _csv(filas)
    previa = await _con(tid, importacion.previsualizar(contenido))
    assert previa.errores == [] and previa.nuevos == 10
    assert [(a.codigo, a.operacion) for a in previa.advertencias] == [("IMP-050", "venta")]
    a = previa.advertencias[0]
    assert a.precio_m2 == 12_000_000 and 4_000_000 <= a.mediana_m2 <= 4_200_000 and "por encima" in a.mensaje
    # No bloquea: al importar entran las 10 filas, atípico incluido, y el informe trae la misma advertencia.
    aplicado = await _con(tid, importacion.importar(contenido))
    assert aplicado.aplicado and aplicado.nuevos == 10 and [x.codigo for x in aplicado.advertencias] == ["IMP-050"]
    # El inventario que ya existe es muestra: una fila suelta de la misma zona se juzga contra él.
    suelta = await _con(tid, importacion.previsualizar(_csv([_fila(99, 900_000)])))
    assert [x.codigo for x in suelta.advertencias] == ["IMP-099"] and "por debajo" in suelta.advertencias[0].mensaje
    # Reimportar el mismo archivo no se juzga contra sus propias filas viejas: mismas advertencias, nada se duplica.
    otra = await _con(tid, importacion.previsualizar(contenido))
    assert otra.sin_cambios == 10 and [x.codigo for x in otra.advertencias] == ["IMP-050"]


@pytest.mark.asyncio(loop_scope="session")
async def test_api_mercado_estancados_y_permisos(app_client) -> None:
    tid = await _negocio()
    await _sembrar(tid)
    await _inmueble(tid, "API-VIEJO", precio_venta=Decimal(400_000_000), publicado_at=REAL - timedelta(days=100))
    h = await api_headers(app_client, tid)
    r = await app_client.get(URL, params={"meses": 3}, headers=h)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["definicion"] and cuerpo["solo_mis_inmuebles"] is False and len(cuerpo["meses"]) == 3
    g = next(x for x in cuerpo["grupos"] if (x["zona"], x["operacion"], x["tipo"]) == ("Palogrande", "venta", "apartamento"))
    assert g["n_inmuebles"] == 4 and len(g["tendencia"]) == 3
    assert (await app_client.get(URL, params={"operacion": "permuta"}, headers=h)).status_code == 422
    assert (await app_client.get(URL, params={"meses": 99}, headers=h)).status_code == 422
    e = await app_client.get(f"{URL}/estancados", params={"dias": 1}, headers=h)
    assert e.status_code == 200 and e.json()["dias_estancado"] == 1 and [i["codigo"] for i in e.json()["inmuebles"]] == ["API-VIEJO"]
    por_defecto = await app_client.get(f"{URL}/estancados", headers=h)
    assert por_defecto.json()["dias_estancado"] == 60 and por_defecto.json()["inmuebles"][0]["posicion_cma"] is None
    assert (await app_client.get(URL)).status_code in (401, 403)


def test_la_seccion_de_mercado_esta_en_el_menu_y_en_los_permisos() -> None:
    from pack_inmobiliario.module import InmobiliarioModule

    assert "pack_inmobiliario:mercado" in InmobiliarioModule.section_keys
    assert any(m["section_key"] == "pack_inmobiliario:mercado" and m["path"] == "/inmobiliario/mercado" for m in InmobiliarioModule.admin_menu)
