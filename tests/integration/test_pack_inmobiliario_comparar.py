"""Pack inmobiliario, comparar inmuebles lado a lado (HU-INMO-36) contra el stack real.

Criterios de aceptación de la HU:
- Tabla del servidor: por inmueble precio, precio/m², administración, área, habitaciones, baños, parqueaderos, estrato,
  cercanías pedidas y, con destino confirmado, el tiempo.
- Diferencias: las resta el servidor y salen en el bloque; el modelo no ve ninguna cifra.
- Solo lo mostrado: un índice que no se mostró se rechaza con la pista de buscarlo primero.
Más: inmueble de otro negocio o ya no publicado, proveedor de rutas caído, dirección reservada y auditoría sin cifras.
"""

from __future__ import annotations

import json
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
M = 1 / 110_574.0


@asynccontextmanager
async def _scope(tid: uuid.UUID) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"cmp-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, titulo: str, precio: int, area: int, lat: float = LAT, estado: str = "publicado") -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    async with _scope(tid) as s:
        i = Inmueble(
            codigo=f"T-{uuid.uuid4().hex[:6]}", titulo=titulo, operacion="venta", tipo="apartamento",
            precio_venta=Decimal(precio), valor_administracion=Decimal(300_000), area_privada_m2=Decimal(area),
            habitaciones=3, banos=Decimal(2), parqueaderos=1, estrato=4, estado_comercial=estado, ciudad="Manizales",
            barrio_texto="Palermo", direccion="Calle 10 # 5-20", lat=lat, lng=LNG,
        )
        s.add(i)
        await s.flush()
        return i.id


def _contexto(canal: str = "test") -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel=canal)


async def _mostrar(tid: uuid.UUID, context: Any, *ids: uuid.UUID) -> None:
    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis

    await get_redis().set(clave_redis(tid, context.conversation_id, "inmuebles_mostrados"), json.dumps([str(i) for i in ids]), ex=600)


@pytest.fixture(autouse=True)
def _ruteo_fake(monkeypatch: pytest.MonkeyPatch):
    from core.routing.config import get_routing_settings

    monkeypatch.setenv("ROUTING_PROVIDER", "fake")
    get_routing_settings.cache_clear()
    yield
    get_routing_settings.cache_clear()


async def _comparar(tid: uuid.UUID, context: Any, **argumentos: Any) -> dict[str, Any]:
    from pack_inmobiliario import skills_analisis as sk

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await sk.comparar_inmuebles(argumentos, context)


async def _guardar_destino(tid: uuid.UUID, context: Any) -> None:
    from pack_inmobiliario import skills_analisis as sk
    from pack_inmobiliario import ubicacion

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await ubicacion.guardar_confirmada(context, ubicacion.Candidato("pin", "Calle 100 con 15", *DESTINO))
        assert (await sk.guardar_destino({}, context))["estado"] == "guardado"


def _cifras_en_lo_visible(resultado: dict[str, Any]) -> list[str]:
    visible = {k: v for k, v in resultado.items() if k != "_safe_append"}
    return re.findall(r"\$\s?\d|\d+\s*(?:m|km|min|m²)\b", str(visible))


async def _tres(tid: uuid.UUID) -> tuple[Any, list[uuid.UUID]]:
    ids = [
        await _inmueble(tid, "Apto A", 500_000_000, 70, LAT),
        await _inmueble(tid, "Apto B", 450_000_000, 90, LAT - 0.02),
        await _inmueble(tid, "Apto C", 470_000_000, 80, LAT + 0.01),
    ]
    ctx = _contexto()
    await _mostrar(tid, ctx, *ids)
    return ctx, ids


async def test_la_tabla_y_las_diferencias_las_arma_el_servidor_y_el_modelo_no_ve_cifras() -> None:
    tid = await _negocio()
    ctx, _ = await _tres(tid)
    r = await _comparar(tid, ctx, indices=[1, 3])
    bloque = r["_safe_append"]
    assert r["estado"] == "ok" and [i["n"] for i in r["inmuebles"]] == [1, 3]
    assert "*1. Apto A · Palermo*" in bloque and "*3. Apto C · Palermo*" in bloque and "Apto B" not in bloque
    assert "• Precio de venta: $500.000.000" in bloque and "• Por m²: $7.142.857" in bloque
    assert "• Administración: $300.000" in bloque and "• Área: 70 m²" in bloque and "• Estrato: 4" in bloque
    assert "La 3 cuesta $30.000.000 menos que la 1." in bloque
    assert "La 3 tiene 10 m² más de área que la 1." in bloque
    assert "Calle 10" not in bloque  # dirección reservada
    assert _cifras_en_lo_visible(r) == []


async def test_con_destino_confirmado_entra_el_tiempo_y_su_diferencia() -> None:
    tid = await _negocio()
    ctx, _ = await _tres(tid)
    await _guardar_destino(tid, ctx)
    r = await _comparar(tid, ctx, indices=[1, 2, 3])
    bloque = r["_safe_append"]
    minutos = [int(m) for m in re.findall(r"(\d+) min\b", bloque.split("Diferencias")[0])]
    assert len(minutos) == 3 and all(m % 5 == 0 for m in minutos)
    assert "hasta" not in bloque and "Tiempo en carro a Calle 100 con 15" in bloque
    assert "sin tráfico en tiempo real" in bloque
    assert "Calle 100" not in str({k: v for k, v in r.items() if k != "_safe_append"})
    assert _cifras_en_lo_visible(r) == []


async def test_sin_destino_no_hay_tiempo_y_las_cercanias_solo_si_se_piden() -> None:
    tid = await _negocio()
    ctx, _ = await _tres(tid)
    bloque = (await _comparar(tid, ctx, indices=[1, 2]))["_safe_append"]
    assert "Tiempo" not in bloque and "Colegio" not in bloque
    con = (await _comparar(tid, ctx, indices=[1, 2], categorias=["colegio"]))["_safe_append"]
    assert "Todavía no tengo información" in con  # sin cercanías calculadas no se dice «ninguno»


async def test_en_web_es_una_tabla() -> None:
    tid = await _negocio()
    ids = [await _inmueble(tid, "Apto A", 500_000_000, 70), await _inmueble(tid, "Apto B", 450_000_000, 90)]
    ctx = _contexto("web")
    await _mostrar(tid, ctx, *ids)
    bloque = (await _comparar(tid, ctx, indices=[1, 2]))["_safe_append"]
    assert bloque.startswith("|  | 1. Apto A · Palermo | 2. Apto B · Palermo |")


async def test_un_indice_no_mostrado_se_rechaza_y_sin_lista_se_pide_buscar() -> None:
    tid = await _negocio()
    ctx, _ = await _tres(tid)
    for malos in ([1, 4], [0, 2], [1, 1], [1, "x"]):
        r = await _comparar(tid, ctx, indices=malos)
        assert r["estado"] == "indice_no_mostrado" and "_safe_append" not in r and "Búscalo primero" in r["mensaje"]
    for malos in ([1], [1, 2, 3, 4], None):
        assert (await _comparar(tid, ctx, indices=malos))["estado"] == "indices_invalidos"
    assert (await _comparar(tid, _contexto(), indices=[1, 2]))["estado"] == "sin_inmuebles_mostrados"


async def test_un_inmueble_de_otro_negocio_o_ya_no_publicado_no_se_compara() -> None:
    a, b = await _negocio(), await _negocio()
    propio = await _inmueble(a, "Apto propio", 400_000_000, 60)
    ajeno = await _inmueble(b, "Casa del otro negocio", 300_000_000, 60)
    retirado = await _inmueble(a, "Apto retirado", 350_000_000, 60, estado="arrendado")
    ctx = _contexto()
    await _mostrar(a, ctx, propio, ajeno, retirado)
    for par in ([1, 2], [1, 3]):
        r = await _comparar(a, ctx, indices=par)
        assert r["estado"] == "no_disponible" and "otro negocio" not in str(r) and "_safe_append" not in r


async def test_si_el_proveedor_de_rutas_cae_se_dice_y_no_se_inventa_un_tiempo(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.routing import RoutingError

    tid = await _negocio()
    ctx, _ = await _tres(tid)
    await _guardar_destino(tid, ctx)

    async def cae(*_a: Any, **_k: Any) -> Any:
        raise RoutingError("proveedor_caido", "no responde")

    monkeypatch.setattr("pack_inmobiliario.desplazamiento.tiempo_de_viaje", cae)
    bloque = (await _comparar(tid, ctx, indices=[1, 2]))["_safe_append"]
    assert "Por ahora no puedo calcular tiempos" in bloque and "Tiempo en" not in bloque


async def test_la_auditoria_no_guarda_cifras_ni_el_destino() -> None:
    from pack_inmobiliario import skills_analisis as sk

    tid = await _negocio()
    ctx, _ = await _tres(tid)
    await _guardar_destino(tid, ctx)
    r = await _comparar(tid, ctx, indices=[1, 2])
    tool = next(t for t in sk.EntornoSkill().get_tools() if t.name == sk.TOOL_COMPARAR)
    assert tool.resumen_de_auditoria is not None
    guardado = tool.resumen_de_auditoria(r)
    assert "_safe_append" not in guardado and "$" not in str(guardado) and "Calle 100" not in str(guardado)


async def test_con_varios_destinos_sin_elegir_se_compara_sin_tiempos() -> None:
    from pack_inmobiliario import skills_analisis as sk
    from pack_inmobiliario import ubicacion

    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    ctx, _ = await _tres(tid)
    await _guardar_destino(tid, ctx)
    async with tenant_scope(tid):
        await ubicacion.guardar_confirmada(ctx, ubicacion.Candidato("pin", "Colegio Norte", LAT + 0.05, LNG))
        assert (await sk.guardar_destino({}, ctx))["estado"] == "guardado"
    r = await _comparar(tid, ctx, indices=[1, 2])
    assert r["estado"] == "ok" and len(r["destinos"]) == 2 and "Tiempo" not in r["_safe_append"]
    con = await _comparar(tid, ctx, indices=[1, 2], destino_indice=2)
    assert "Tiempo en carro a Colegio Norte" in con["_safe_append"]
