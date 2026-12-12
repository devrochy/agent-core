"""Pack inmobiliario, entorno del barrio y tiempo de desplazamiento (HU-INMO-35) contra el stack real.

Criterios de aceptación de la HU:
- Entorno: lo más cercano de cada categoría con su distancia a 100 m y el conteo en el radio; el texto solo cita eso.
- Desplazamiento: tiempo a 5 min desde cada inmueble mostrado al destino confirmado, con el aviso de «sin tráfico».
- Transporte público: la estación de transporte masivo más cercana, sin tiempo en bus.
- Privacidad del destino: solo en Redis (celda gruesa, con TTL); lo borra la supresión del titular.
- Sin triangular: el origen es el centro de la celda del inmueble (nunca su punto) y hay un tope de destinos.
- Sin rasgos sensibles: «¿es seguro el barrio?» no da puntaje ni juicio.
Más: caché por negocio, proveedor caído, índices no mostrados e inmuebles de otro negocio.
"""

from __future__ import annotations

import os
import re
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
DESTINO = (5.0950, -75.4800)
M = 1 / 110_574.0  # un metro, en grados de latitud


@asynccontextmanager
async def _scope(tid: uuid.UUID) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"ent-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, titulo: str = "Apartamento Palermo", lat: float = LAT, lng: float = LNG) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    async with _scope(tid) as s:
        i = Inmueble(
            codigo=f"T-{uuid.uuid4().hex[:6]}", titulo=titulo, operacion="arriendo", tipo="apartamento",
            canon_mensual=Decimal("1500000"), estado_comercial="publicado", ciudad="Manizales", lat=lat, lng=lng,
        )
        s.add(i)
        await s.flush()
        return i.id


async def _con_cercanias(tid: uuid.UUID) -> None:
    """Un colegio a ~320 m (más otro a ~420 m) y una estación a ~1,6 km, calculados por el cron real."""
    from pack_inmobiliario import cercanias
    from pack_inmobiliario.cercanias import PoiOsm

    from core.shared.tenant import tenant_scope

    pois = [
        PoiOsm("colegio", "Colegio Palermo", LAT + 320 * M, LNG, "node/1"),
        PoiOsm("colegio", "Colegio Sur", LAT - 420 * M, LNG, "node/2"),
        PoiOsm("transporte_masivo", "Estación Fundadores", LAT + 1640 * M, LNG, "node/3"),
    ]
    async with tenant_scope(tid):
        await cercanias.refrescar_negocio(pois, ciudad="Manizales")
        await cercanias.recalcular_negocio()


def _contexto() -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="test")


async def _mostrar(tid: uuid.UUID, context: Any, *ids: uuid.UUID) -> None:
    """Lo que escribe la búsqueda (HU-INMO-14): los ids mostrados, en el orden de la lista."""
    import json

    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis

    await get_redis().set(clave_redis(tid, context.conversation_id, "inmuebles_mostrados"), json.dumps([str(i) for i in ids]), ex=600)


async def _confirmar_lugar(tid: uuid.UUID, context: Any, nombre: str, lat: float, lng: float) -> None:
    from pack_inmobiliario import ubicacion

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await ubicacion.guardar_confirmada(context, ubicacion.Candidato("pin", nombre, lat, lng))


@pytest.fixture(autouse=True)
def _ruteo_fake(monkeypatch: pytest.MonkeyPatch):
    from core.routing.config import get_routing_settings

    monkeypatch.setenv("ROUTING_PROVIDER", "fake")
    get_routing_settings.cache_clear()
    yield
    get_routing_settings.cache_clear()


async def _llamar(tid: uuid.UUID, tool: str, context: Any, **argumentos: Any) -> dict[str, Any]:
    from pack_inmobiliario import skills_analisis as sk

    from core.shared.tenant import tenant_scope

    handler = {sk.TOOL_ENTORNO: sk.entorno_del_barrio, sk.TOOL_DESPLAZAMIENTO: sk.desplazamiento_a_destino, sk.TOOL_GUARDAR_DESTINO: sk.guardar_destino}[tool]
    async with tenant_scope(tid):
        return await handler(argumentos, context)


def _cifras_en_lo_visible(resultado: dict[str, Any]) -> list[str]:
    """Lo que ve el modelo (todo menos el bloque del servidor) no lleva distancias, conteos ni minutos."""
    visible = {k: v for k, v in resultado.items() if k != "_safe_append"}
    return re.findall(r"\d+\s*(?:m|km|min)\b", str(visible))


# ------------------------------------------------------------------------------------------------ entorno
async def test_el_entorno_da_lo_mas_cercano_redondeado_y_el_conteo() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _con_cercanias(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _llamar(tid, "inmo_entorno", ctx, indices=[1])
    bloque = r["_safe_append"]
    assert r["estado"] == "ok"
    assert "Colegio: Colegio Palermo, a 300 m (2 en 500 m)" in bloque  # 320 m → 300 m; ambos colegios a ≤ 500 m
    assert "Transporte masivo: Estación Fundadores, a 1,6 km" in bloque
    assert "OpenStreetMap" in bloque
    assert not re.search(r"\b320\b|\b1640\b", bloque)  # nunca la distancia exacta
    assert _cifras_en_lo_visible(r) == []


async def test_transporte_publico_da_la_estacion_y_no_inventa_un_tiempo_en_bus() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _con_cercanias(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _llamar(tid, "inmo_entorno", ctx, indices=[1], categoria="transporte_masivo")
    bloque = r["_safe_append"]
    assert "No calculo tiempos en transporte público" in bloque and "Estación Fundadores" in bloque
    assert "min" not in bloque and "Colegio" not in bloque


async def test_un_inmueble_sin_cercanias_calculadas_lo_dice() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _llamar(tid, "inmo_entorno", ctx)
    assert "Todavía no tengo información" in r["_safe_append"]


async def test_la_pregunta_de_seguridad_no_da_puntaje_ni_juicio() -> None:
    tid = await _negocio()
    r = await _llamar(tid, "inmo_entorno", _contexto(), tema="seguridad")
    assert r["estado"] == "sin_calificacion"
    assert "No puedo darte un puntaje" in r["_safe_append"] and "asesor" in r["_safe_append"]
    assert not re.search(r"\d", r["_safe_append"])


# ------------------------------------------------------------------------------------------------ índices
async def test_un_indice_que_no_se_mostro_se_rechaza_y_sin_lista_se_pide_buscar() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    sin_lista = await _llamar(tid, "inmo_entorno", ctx)
    assert sin_lista["estado"] == "sin_inmuebles_mostrados"
    await _mostrar(tid, ctx, inmueble)
    assert (await _llamar(tid, "inmo_entorno", ctx, indices=[2]))["estado"] == "indice_no_mostrado"
    assert (await _llamar(tid, "inmo_entorno", ctx, indices=[0]))["estado"] == "indice_no_mostrado"


async def test_un_inmueble_de_otro_negocio_en_la_lista_no_se_muestra() -> None:
    a, b = await _negocio(), await _negocio()
    ajeno = await _inmueble(b, titulo="Casa del otro negocio")
    ctx = _contexto()
    await _mostrar(a, ctx, ajeno)  # aunque la lista de Redis lo trajera, la base del negocio A no lo ve
    r = await _llamar(a, "inmo_entorno", ctx, indices=[1])
    assert r["estado"] == "indice_no_mostrado" and "Casa del otro negocio" not in str(r)


# ------------------------------------------------------------------------------------------------ desplazamiento
async def _con_destino(tid: uuid.UUID, ctx: Any, nombre: str = "Calle 100 con 15", punto: tuple[float, float] = DESTINO) -> dict[str, Any]:
    await _confirmar_lugar(tid, ctx, nombre, *punto)
    return await _llamar(tid, "inmo_guardar_destino", ctx)


async def test_el_tiempo_sale_a_5_min_con_el_aviso_y_sin_cifras_para_el_modelo() -> None:
    tid = await _negocio()
    a, b = await _inmueble(tid, "Apto Palermo"), await _inmueble(tid, "Casa Sur", LAT - 0.02, LNG)
    ctx = _contexto()
    await _mostrar(tid, ctx, a, b)
    assert (await _con_destino(tid, ctx))["estado"] == "guardado"
    r = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1, 2], modo="carro")
    bloque = r["_safe_append"]
    assert r["estado"] == "ok" and r["destino"] == "Calle 100 con 15"
    minutos = [int(m) for m in re.findall(r"(\d+) min", bloque)]
    assert len(minutos) == 2 and all(m % 5 == 0 and m >= 5 for m in minutos)
    assert "sin tráfico en tiempo real" in bloque
    assert _cifras_en_lo_visible(r) == []


async def test_el_origen_es_el_centro_de_la_celda_y_nunca_el_punto_del_inmueble(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import desplazamiento

    vistos: list[tuple[tuple[float, float], list[tuple[float, float]]]] = []

    async def espia(origen: Any, destinos: Any, modo: str = "carro") -> list[int | None]:
        vistos.append((origen, list(destinos)))
        return [15] * len(destinos)

    monkeypatch.setattr(desplazamiento, "tiempo_de_viaje", espia)
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    await _con_destino(tid, ctx)
    await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1])
    (origen, (destino,)) = vistos[0]
    assert origen == desplazamiento.centro_de_celda(desplazamiento.celda_gruesa(LAT, LNG)) and origen != (LAT, LNG)
    assert destino == desplazamiento.centro_de_celda(desplazamiento.celda_gruesa(*DESTINO)) and destino != DESTINO


async def test_la_segunda_consulta_sale_de_la_cache_por_negocio_y_vence(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import desplazamiento

    from core.memory.working import get_redis

    llamadas: list[int] = []

    async def contador(origen: Any, destinos: Any, modo: str = "carro") -> list[int | None]:
        llamadas.append(1)
        return [20] * len(destinos)

    monkeypatch.setattr(desplazamiento, "tiempo_de_viaje", contador)
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    await _con_destino(tid, ctx)
    primera = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1])
    segunda = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1])
    assert len(llamadas) == 1 and primera["_safe_append"] == segunda["_safe_append"]
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        clave = desplazamiento.clave_ruta(inmueble, desplazamiento.celda_gruesa(*DESTINO), "carro")
    assert clave.startswith(f"inmo:{tid}:ruta:{inmueble}:")
    assert 0 < await get_redis().ttl(clave) <= desplazamiento.TTL_DESTINOS_S
    # Otro negocio: la misma celda e inmueble dan una clave con SU negocio y no encuentra lo guardado por el primero.
    otro = await _negocio()
    async with tenant_scope(otro):
        clave_otro = desplazamiento.clave_ruta(inmueble, desplazamiento.celda_gruesa(*DESTINO), "carro")
    assert clave_otro != clave and f"inmo:{otro}:ruta:" in clave_otro
    assert await get_redis().get(clave_otro) is None


async def test_si_el_proveedor_cae_se_dice_que_no_esta_disponible_y_no_se_cachea(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import desplazamiento

    from core.memory.working import get_redis
    from core.routing import RoutingError

    async def cae(origen: Any, destinos: Any, modo: str = "carro") -> list[int | None]:
        raise RoutingError("routing_no_disponible", "no responde")

    monkeypatch.setattr(desplazamiento, "tiempo_de_viaje", cae)
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    await _con_destino(tid, ctx)
    r = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1])
    assert r["estado"] == "no_disponible"
    assert "Por ahora no puedo calcular tiempos" in r["_safe_append"] and "min" not in r["_safe_append"]
    assert [k async for k in get_redis().scan_iter(match=f"inmo:{tid}:ruta:*")] == []


async def test_sin_servicio_de_rutas_configurado_no_se_inventa_nada(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.routing.config import get_routing_settings

    monkeypatch.setenv("ROUTING_PROVIDER", "none")
    get_routing_settings.cache_clear()
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    await _con_destino(tid, ctx)
    r = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1])
    assert r["estado"] == "no_disponible" and "min" not in r["_safe_append"]
    # y un modo sin servidor propio no se deriva del carro
    monkeypatch.setenv("ROUTING_PROVIDER", "osrm")
    monkeypatch.setenv("ROUTING_BASE_URL", "http://osrm:5000")
    get_routing_settings.cache_clear()
    r2 = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1], modo="pie")
    assert r2["estado"] == "no_disponible"


# ------------------------------------------------------------------------------------------------ destinos
async def test_sin_destino_se_pide_confirmarlo_y_no_se_guarda_un_lugar_sin_confirmar() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    assert (await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1]))["estado"] == "destino_pendiente"
    assert (await _llamar(tid, "inmo_guardar_destino", ctx))["estado"] == "destino_pendiente"


async def test_el_tope_de_destinos_rechaza_el_cuarto_y_el_mismo_lugar_no_gasta_cupo() -> None:
    tid = await _negocio()
    ctx = _contexto()
    for n in range(3):
        r = await _con_destino(tid, ctx, f"Lugar {n}", (5.1025 + n * 0.05, -75.3975))
        assert r["destino_indice"] == n + 1
    repetido = await _con_destino(tid, ctx, "Lugar 1 otra vez", (5.1525 + 0.001, -75.3975 + 0.001))  # misma celda que «Lugar 1»
    assert repetido["estado"] == "guardado" and repetido["destino_indice"] == 2
    cuarto = await _con_destino(tid, ctx, "Lugar 4", (5.50, -75.00))
    assert cuarto["estado"] == "tope_destinos" and len(cuarto["destinos"]) == 3
    # con varios destinos hay que decir cuál
    inmueble = await _inmueble(tid)
    await _mostrar(tid, ctx, inmueble)
    assert (await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1]))["estado"] == "elegir_destino"
    assert (await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1], destino_indice=3))["estado"] == "ok"


async def test_el_destino_solo_vive_en_redis_como_celda_y_lo_borra_la_supresion() -> None:
    from pack_inmobiliario import suprimir

    from core.memory.working import get_redis

    tid = await _negocio()
    ctx = _contexto()
    await _con_destino(tid, ctx)
    clave = suprimir.clave_redis(tid, ctx.conversation_id, "destinos")
    guardado = await get_redis().get(clave)
    assert guardado and "Calle 100" in guardado and "5.095" not in guardado and "-75.48" not in guardado  # sin el punto exacto
    assert 0 < await get_redis().ttl(clave) <= 86_400
    assert await suprimir.borrar_claves_redis(tid, [ctx.conversation_id]) >= 1
    assert await get_redis().get(clave) is None
    async with _scope(tid) as s:  # y nunca en tablas del negocio
        tablas = (await s.execute(text("select count(*) from pack_inmobiliario_oportunidad_eventos where tenant_id = :t"), {"t": tid})).scalar()
    assert tablas == 0


async def test_la_auditoria_no_guarda_cifras_ni_el_nombre_del_destino() -> None:
    from pack_inmobiliario import skills_analisis as sk

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    await _con_destino(tid, ctx)
    r = await _llamar(tid, "inmo_desplazamiento", ctx, indices=[1])
    tools = {t.name: t for t in sk.EntornoSkill().get_tools()}
    assert all(t.resumen_de_auditoria is not None for t in tools.values())
    guardado = tools["inmo_desplazamiento"].resumen_de_auditoria(r)
    assert "Calle 100" not in str(guardado) and not re.search(r"\d+ min", str(guardado)) and "_safe_append" not in guardado
