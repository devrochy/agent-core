"""Pack inmobiliario, recomendaciones explicadas y relajación de filtros (HU-INMO-15) contra el stack real (PostGIS + RLS).

Criterios de aceptación de la HU:
- Explicación: con 5 resultados, cada uno trae 2 o 3 razones con valores del servidor.
- Relajación: con 0 resultados se ofrecen ajustes con conteos reales y nunca se relaja lo indispensable.
- Sin repetir: un inmueble marcado «no me interesa» no vuelve a aparecer en búsquedas posteriores del cliente.
Más: orden por puntaje, la escalera se detiene en el primer paso suficiente, el ajuste elegido se aplica y se avisa,
aislamiento entre negocios y entre clientes, guardas de la tabla (RLS, trigger) y supresión del `motivo`.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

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


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"rec-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, *, norte_m: float = 0.0, fotos: int = 0, **kw: Any) -> uuid.UUID:
    """Un inmueble publicado a `norte_m` metros al norte del punto de referencia (LAT, LNG)."""
    from pack_inmobiliario.models import Inmueble, Medio

    campos: dict[str, Any] = {
        "codigo": f"R-{uuid.uuid4().hex[:8]}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": Decimal("1500000"),
        "estado_comercial": "publicado",
        "ciudad": "Manizales",
        "lat": LAT + norte_m * M,
        "lng": LNG,
        **kw,
    }
    async with _scope(tid) as s:
        i = Inmueble(**campos)
        s.add(i)
        await s.flush()
        for n in range(fotos):
            s.add(Medio(inmueble_id=i.id, tipo="foto", storage_key=f"x/{i.id}/{n}.jpg", orden=n))
        return i.id


def _contexto() -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="whatsapp")


def _otra_llamada(ctx: Any) -> Any:
    return type(ctx)(conversation_id=ctx.conversation_id, customer_id=ctx.customer_id, idempotency_key=uuid.uuid4().hex, channel=ctx.channel)


@pytest.fixture
def listas(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[list[dict[str, str]]]]:
    """Intercepta las listas interactivas: guarda las filas que se habrían mandado (inmuebles y ajustes)."""
    from pack_inmobiliario import skills

    enviadas: dict[str, list[list[dict[str, str]]]] = {"inmuebles": [], "ajustes": []}

    async def inmuebles(context: Any, filas: list[dict[str, str]], config: Any) -> bool:
        enviadas["inmuebles"].append(filas)
        return True

    async def ajustes(context: Any, sugerencias: Any, config: Any) -> bool:
        enviadas["ajustes"].append([{"id": f"rel:{s.paso}", "title": s.rotulo, "conteo": str(s.conteo)} for s in sugerencias])
        return True

    monkeypatch.setattr(skills, "_enviar_lista_inmuebles", inmuebles)
    monkeypatch.setattr(skills, "_enviar_lista_relajaciones", ajustes)
    return enviadas


async def _confirmar_lugar(ctx: Any) -> None:
    from pack_inmobiliario import ubicacion

    await ubicacion.guardar_confirmada(
        ctx, ubicacion.Candidato(fuente="poi", nombre="Estación Calle 63", lat=LAT, lng=LNG, contexto="urbano")
    )


async def _buscar(t: uuid.UUID, ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        return await skills.buscar_inmuebles({"operacion": "arriendo", **args}, ctx)


# ------------------------------------------------------------------------------------------------ explicación
async def test_con_cinco_resultados_cada_uno_trae_2_o_3_razones_con_valores_del_servidor(listas: Any) -> None:
    t = await _negocio()
    for n, norte in enumerate((100, 250, 380, 440, 480)):
        await _inmueble(
            t,
            norte_m=norte,
            canon_mensual=Decimal(2_000_000 + n * 100_000),
            habitaciones=3,
            caracteristicas=["mascotas"],
            fotos=5,
            descripcion="Apartamento luminoso, cerca de todo, con buena vista y cocina integral. " * 2,
            publicado_at=None,
        )
    ctx = _contexto()
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        await _confirmar_lugar(ctx)
    salida = await _buscar(
        t, ctx, {"usar_ubicacion_confirmada": True, "radio_m": 500, "precio_max": 2_800_000, "habitaciones_min": 3, "caracteristicas_deseables": ["mascotas"]}
    )

    assert salida["estado"] == "ok" and len(salida["mostrados"]) == 5
    for inmueble in salida["mostrados"]:
        assert 2 <= len(inmueble["razones"]) <= 3
    primero = salida["mostrados"][0]["razones"]
    assert any("$2.000.000, dentro de tu presupuesto" == r for r in primero)  # el precio sale del servidor
    assert any(r.startswith("a unos ") and r.endswith(" m de Estación Calle 63") for r in primero)
    # La distancia exacta no sale: ni en el dato ni en las razones, todo a múltiplos de 100 m.
    assert all(i["distancia_m"] % 100 == 0 for i in salida["mostrados"])
    for inmueble in salida["mostrados"]:
        for razon in inmueble["razones"]:
            if razon.startswith("a unos "):
                assert int(razon.split()[2]) % 100 == 0


async def test_el_puntaje_ordena_y_se_guarda_con_sus_razones(listas: Any) -> None:
    t = await _negocio()
    barato = await _inmueble(t, norte_m=300, canon_mensual=Decimal("1200000"), habitaciones=3)
    sin_requisito = await _inmueble(t, norte_m=100, canon_mensual=Decimal("1200000"), habitaciones=2)
    caro = await _inmueble(t, norte_m=100, canon_mensual=Decimal("1300000"), habitaciones=3, caracteristicas=["mascotas"])
    ctx = _contexto()
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        await _confirmar_lugar(ctx)
    salida = await _buscar(
        t, ctx, {"usar_ubicacion_confirmada": True, "radio_m": 500, "precio_max": 1_250_000, "habitaciones_min": 2, "caracteristicas_deseables": ["mascotas"]}
    )
    assert salida["estado"] == "ok"
    async with _scope(t) as s:
        filas = (
            await s.execute(
                text("select inmueble_id, posicion, score, explicacion from pack_inmobiliario_recomendaciones order by posicion")
            )
        ).all()
    assert [f.posicion for f in filas] == [1, 2, 3]
    scores = [float(f.score) for f in filas]
    assert scores == sorted(scores, reverse=True) and all(0 <= x <= 1 for x in scores)
    assert {f.inmueble_id for f in filas} == {barato, sin_requisito, caro}
    assert all(2 <= len(f.explicacion) <= 3 and {"factor", "texto"} <= set(f.explicacion[0]) for f in filas)
    # El que supera el presupuesto pero cumple todo lo demás sale marcado y no es el primero por precio solo.
    sobre = next(i for i in salida["mostrados"] if i.get("sobre_presupuesto"))
    assert "un poco sobre tu presupuesto" in repr(sobre["razones"])


# ------------------------------------------------------------------------------------------------ relajación
async def test_sin_resultados_ofrece_ajustes_con_conteos_reales_y_se_detiene_en_el_primero_suficiente(listas: Any) -> None:
    t = await _negocio()
    for _ in range(4):
        await _inmueble(t, canon_mensual=Decimal("1200000"))  # tope con 10 %: 1,1 M → no entran; con +10 %: 1,21 M → sí
    ctx = _contexto()
    salida = await _buscar(t, ctx, {"precio_max": 1_000_000})

    assert salida["estado"] == "sin_resultados" and salida["cantidad_encontrados"] == 0
    assert salida["sugerencias"] == [{"paso": "presupuesto", "opcion": "Hasta $1.210.000", "opciones": 4}]
    assert listas["ajustes"] == [[{"id": "rel:presupuesto", "title": "Hasta $1.210.000", "conteo": "4"}]]
    async with _scope(t) as s:
        fila = (await s.execute(text("select total_resultados, relajaciones from pack_inmobiliario_busquedas"))).one()
    assert fila.total_resultados == 0 and fila.relajaciones == [{"paso": "presupuesto", "conteo": 4}]


async def test_la_escalera_sigue_si_un_paso_no_alcanza_el_minimo(listas: Any) -> None:
    t = await _negocio()
    await _inmueble(t, canon_mensual=Decimal("1050000"), habitaciones=3)  # presupuesto +10 % (tope 1,089 M): 1 resultado (< 3)
    for _ in range(3):
        await _inmueble(t, canon_mensual=Decimal("950000"), habitaciones=2)  # una habitación menos: 3 resultados
    for _ in range(2):
        await _inmueble(t, tipo="apartaestudio", canon_mensual=Decimal("950000"), habitaciones=3)  # el paso `tipo` ya no se mide
    ctx = _contexto()
    salida = await _buscar(t, ctx, {"tipos": ["apartamento"], "precio_max": 900_000, "habitaciones_min": 3})
    # Cada paso se mide aparte con su conteo real; el primero (1) no alcanza el mínimo (3) y la escalera sigue hasta el segundo.
    assert [(s["paso"], s["opciones"]) for s in salida["sugerencias"]] == [("presupuesto", 1), ("habitaciones", 3)]


async def test_nunca_se_relaja_lo_indispensable(listas: Any) -> None:
    t = await _negocio()
    for _ in range(4):
        await _inmueble(t, canon_mensual=Decimal("1200000"), habitaciones=2)
    ctx = _contexto()
    # El presupuesto es indispensable: no se ofrece subirlo ni queda rastro del paso.
    sin_presupuesto = await _buscar(t, ctx, {"precio_max": 1_000_000, "indispensables": ["presupuesto"]})
    assert sin_presupuesto["estado"] == "sin_resultados" and "sugerencias" not in sin_presupuesto
    # Pedirlo igual por `relajar` se rechaza.
    forzado = await _buscar(t, _otra_llamada(ctx), {"precio_max": 1_000_000, "indispensables": ["presupuesto"], "relajar": "presupuesto"})
    assert forzado["estado"] == "relajacion_invalida"
    # Una característica indispensable (no hay con mascotas) nunca se relaja, aunque haya otros pasos posibles.
    sin_mascotas = await _buscar(t, _otra_llamada(ctx), {"precio_max": 1_000_000, "caracteristicas": ["mascotas"]})
    assert sin_mascotas["estado"] == "sin_resultados" and "sugerencias" not in sin_mascotas
    assert listas["ajustes"] == []


async def test_el_ajuste_elegido_se_aplica_se_avisa_y_puntua_mas_bajo(listas: Any) -> None:
    t = await _negocio()
    await _inmueble(t, norte_m=600, canon_mensual=Decimal("1000000"))  # fuera del radio de 500 m, dentro de 750 m
    await _inmueble(t, norte_m=650, canon_mensual=Decimal("1000000"))
    await _inmueble(t, norte_m=700, canon_mensual=Decimal("1000000"))
    ctx = _contexto()
    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        await _confirmar_lugar(ctx)
    base = {"usar_ubicacion_confirmada": True, "radio_m": 500}
    vacio = await _buscar(t, ctx, base)
    assert vacio["sugerencias"] == [{"paso": "radio", "opcion": "Ampliar a 800 m", "opciones": 3}]

    elegido = await _buscar(t, _otra_llamada(ctx), {**base, "relajar": "radio"})
    assert elegido["estado"] == "ok" and len(elegido["mostrados"]) == 3
    assert elegido["ajuste_aplicado"]["paso"] == "radio"
    assert "ajuste" in elegido["mensaje"]
    async with _scope(t) as s:
        scores = [float(x) for x in (await s.execute(text("select score from pack_inmobiliario_recomendaciones"))).scalars()]
        marcadas = (await s.execute(text("select relajaciones from pack_inmobiliario_busquedas where total_resultados > 0"))).scalar_one()
    assert all(x < 1 for x in scores)  # lo que entra por relajar puntúa por debajo de lo que lo cumplía todo
    assert marcadas == [{"paso": "radio", "aplicada": True, "conteo": 3}]


async def test_tipo_alternativo_y_quitar_cercanias_como_pasos(listas: Any) -> None:
    t = await _negocio()
    for _ in range(3):
        await _inmueble(t, tipo="apartaestudio", canon_mensual=Decimal("1000000"))
    ctx = _contexto()
    salida = await _buscar(t, ctx, {"tipos": ["apartamento"]})
    assert [(s["paso"], s["opcion"], s["opciones"]) for s in salida["sugerencias"]] == [("tipo", "Incluir apartaestudio", 3)]

    # Ningún inmueble tiene un colegio a 300 m: quitar lo deseable (la cercanía) los trae; si es indispensable, no se ofrece.
    quitar = await _buscar(t, _otra_llamada(ctx), {"tipos": ["apartaestudio"], "cercanias": {"colegio": 300}})
    assert [(s["paso"], s["opcion"], s["opciones"]) for s in quitar["sugerencias"]] == [("cercanias", "Sin cercanías", 3)]
    firme = await _buscar(t, _otra_llamada(ctx), {"tipos": ["apartaestudio"], "cercanias": {"colegio": 300}, "indispensables": ["cercanias"]})
    assert "sugerencias" not in firme


# ------------------------------------------------------------------------------------------------ sin repetir
async def test_lo_marcado_no_me_interesa_no_vuelve_a_aparecer_solo_para_ese_cliente(listas: Any) -> None:
    from pack_inmobiliario import skills
    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis
    from core.shared.tenant import tenant_scope

    t = await _negocio()
    await _inmueble(t, norte_m=100)
    await _inmueble(t, norte_m=200)
    ctx = _contexto()
    primera = await _buscar(t, ctx, {})
    assert {i["n"] for i in primera["mostrados"]} == {1, 2}
    # Sin lugar de referencia el orden entre los dos no está fijado: el número 1 es el que el servidor guardó primero.
    descartado = uuid.UUID(json.loads(await get_redis().get(clave_redis(t, ctx.conversation_id, "inmuebles_mostrados")))[0])

    async with tenant_scope(t):
        marca = await skills.registrar_feedback({"indice": 1, "feedback": "no_me_interesa", "motivo": "sin parqueadero"}, ctx)
    assert marca["estado"] == "ok" and "no se lo volverás a mostrar" in marca["mensaje"]

    segunda = await _buscar(t, _otra_llamada(ctx), {})
    assert segunda["cantidad_encontrados"] == 1 and len(segunda["mostrados"]) == 1
    async with _scope(t) as s:
        guardadas = (await s.execute(text("select inmueble_id, feedback, motivo from pack_inmobiliario_recomendaciones where feedback is not null"))).all()
    assert [(f.inmueble_id, f.feedback, f.motivo) for f in guardadas] == [(descartado, "no_me_interesa", "sin parqueadero")]
    # Otro cliente del mismo negocio sí lo ve: el descarte es personal.
    ajeno = await _buscar(t, _contexto(), {})
    assert ajeno["cantidad_encontrados"] == 2


async def test_el_feedback_de_un_negocio_no_afecta_a_otro_y_exige_haberlo_mostrado(listas: Any) -> None:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    await _inmueble(a)
    await _inmueble(b)
    ctx = _contexto()  # mismo cliente id y conversación en los dos negocios
    await _buscar(a, ctx, {})
    async with tenant_scope(b):
        sin_mostrar = await skills.registrar_feedback({"indice": 1, "feedback": "no_me_interesa"}, ctx)
    assert sin_mostrar["estado"] == "no_mostrado"  # en `b` nunca se le mostró nada
    async with tenant_scope(a):
        assert (await skills.registrar_feedback({"indice": 9, "feedback": "me_interesa"}, ctx))["estado"] == "no_mostrado"
        assert (await skills.registrar_feedback({"indice": 1, "feedback": "quizas"}, ctx))["estado"] == "feedback_invalido"
        assert (await skills.registrar_feedback({"indice": 1, "feedback": "me_interesa"}, ctx))["estado"] == "ok"
    async with _scope(b) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_recomendaciones"))).scalar_one() == 0


async def test_la_simulacion_del_panel_no_registra_ni_manda_nada(listas: Any) -> None:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    await _inmueble(t)
    ctx = _contexto()
    async with tenant_scope(t):
        salida = await skills.simular_buscar({"operacion": "arriendo"}, ctx)
        marca = await skills.simular_feedback({"indice": 1, "feedback": "no_me_interesa"}, ctx)
    assert salida["estado"] == "ok" and marca["simulado"] is True
    assert listas == {"inmuebles": [], "ajustes": []}
    async with _scope(t) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_recomendaciones"))).scalar_one() == 0


# ------------------------------------------------------------------------------------------------ guardas de la tabla
async def test_recomendaciones_solo_admite_cambiar_la_reaccion_y_nunca_borrar() -> None:
    from pack_inmobiliario.models import Busqueda, Recomendacion

    t = await _negocio()
    inmueble = await _inmueble(t)
    async with _scope(t) as s:
        busqueda = Busqueda(parametros={}, total_resultados=1, latencia_ms=1)
        s.add(busqueda)
        await s.flush()
        s.add(Recomendacion(busqueda_id=busqueda.id, inmueble_id=inmueble, posicion=1, score=Decimal("0.5")))
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_recomendaciones set feedback = 'me_interesa', motivo = 'lindo', feedback_at = now()"))
    for sentencia in (
        "update pack_inmobiliario_recomendaciones set score = 1",
        "update pack_inmobiliario_recomendaciones set posicion = 2",
        "update pack_inmobiliario_recomendaciones set inmueble_id = gen_random_uuid()",
        "delete from pack_inmobiliario_recomendaciones",
    ):
        with pytest.raises(DBAPIError):
            async with _scope(t) as s:
                await s.execute(text(sentencia))
    with pytest.raises(DBAPIError):  # el feedback es de un catálogo cerrado
        async with _scope(t) as s:
            await s.execute(text("update pack_inmobiliario_recomendaciones set feedback = 'tal vez'"))
    async with _scope(t) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_recomendaciones"))).scalar_one() == 1


async def test_una_recomendacion_no_puede_apuntar_a_un_inmueble_de_otro_negocio() -> None:
    from pack_inmobiliario.models import Busqueda, Recomendacion

    a, b = await _negocio(), await _negocio()
    ajeno = await _inmueble(b)
    with pytest.raises(DBAPIError):  # FK compuesta (tenant_id, inmueble_id)
        async with _scope(a) as s:
            busqueda = Busqueda(parametros={}, total_resultados=1, latencia_ms=1)
            s.add(busqueda)
            await s.flush()
            s.add(Recomendacion(busqueda_id=busqueda.id, inmueble_id=ajeno, posicion=1, score=Decimal("0.5")))
            await s.flush()


async def test_la_supresion_anula_el_motivo_y_conserva_la_estadistica(listas: Any) -> None:
    from pack_inmobiliario import skills
    from pack_inmobiliario.suprimir import suprimir_titular

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    await _inmueble(t)
    ctx = _contexto()
    await _buscar(t, ctx, {})
    async with tenant_scope(t):
        await skills.registrar_feedback({"indice": 1, "feedback": "no_me_interesa", "motivo": "vivo cerca de la ex"}, ctx)
    resumen = await suprimir_titular(t, ctx.customer_id)
    assert resumen.tablas.get("pack_inmobiliario_recomendaciones") == 1
    async with _scope(t) as s:
        fila = (await s.execute(text("select feedback, motivo, score from pack_inmobiliario_recomendaciones"))).one()
    assert fila.motivo is None and fila.feedback == "no_me_interesa" and fila.score is not None
