"""Pack inmobiliario, perfil de búsqueda persistente y feedback (HU-INMO-16) contra el stack real (PostGIS + RLS).

Criterios de aceptación de la HU:
- Retomar: con un perfil de hace 10 días, «¿tienes algo nuevo?» lee el perfil, lo confirma en una línea y busca con él.
- Preferencias implícitas: varios «no me interesa» por falta de parqueadero suben el peso del parqueadero, dentro del tope.
- Sin pin crudo: lo que se registra del lugar es la zona o una celda gruesa, nunca la coordenada.
Más: un perfil activo por cliente y operación, aislamiento entre negocios y clientes, cierre por inactividad y supresión.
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

    tid, slug = uuid.uuid4(), f"per-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, *, norte_m: float = 0.0, **kw: Any) -> uuid.UUID:
    """Un inmueble publicado a `norte_m` metros al norte del punto de referencia (LAT, LNG)."""
    from pack_inmobiliario.models import Inmueble

    campos: dict[str, Any] = {
        "codigo": f"P-{uuid.uuid4().hex[:8]}",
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
        return i.id


def _contexto(customer_id: uuid.UUID | None = None) -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(
        conversation_id=uuid.uuid4(), customer_id=customer_id or uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="whatsapp"
    )


def _otra_llamada(ctx: Any) -> Any:
    return type(ctx)(conversation_id=ctx.conversation_id, customer_id=ctx.customer_id, idempotency_key=uuid.uuid4().hex, channel=ctx.channel)


@pytest.fixture(autouse=True)
def _sin_listas(monkeypatch: pytest.MonkeyPatch) -> None:
    """No se manda nada por el canal: lo que se prueba es el perfil, no la lista interactiva."""
    from pack_inmobiliario import skills

    async def siempre(*_: Any, **__: Any) -> bool:
        return True

    monkeypatch.setattr(skills, "_enviar_lista_inmuebles", siempre)
    monkeypatch.setattr(skills, "_enviar_lista_relajaciones", siempre)


async def _confirmar_lugar(t: uuid.UUID, ctx: Any, *, fuente: str = "poi", nombre: str = "Estación Calle 63") -> None:
    from pack_inmobiliario import ubicacion

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        await ubicacion.guardar_confirmada(
            ctx, ubicacion.Candidato(fuente=fuente, nombre=nombre, lat=LAT, lng=LNG, contexto="urbano")
        )


async def _buscar(t: uuid.UUID, ctx: Any, args: dict[str, Any]) -> dict[str, Any]:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        return await skills.buscar_inmuebles({"operacion": "arriendo", **args}, ctx)


async def _feedback(t: uuid.UUID, ctx: Any, indice: int, feedback: str, motivo: str | None = None) -> dict[str, Any]:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        return await skills.registrar_feedback({"indice": indice, "feedback": feedback, "motivo": motivo}, _otra_llamada(ctx))


async def _perfiles(t: uuid.UUID) -> list[Any]:
    async with _scope(t) as s:
        return list((await s.execute(text("select * from pack_inmobiliario_perfiles_busqueda order by created_at"))).mappings())


# ------------------------------------------------------------------------------------------------ retomar
async def test_retomar_lee_el_perfil_de_hace_10_dias_lo_confirma_en_una_linea_y_busca_con_el() -> None:
    t = await _negocio()
    for n in range(3):
        await _inmueble(t, norte_m=100 + n * 50, canon_mensual=Decimal("1800000"), habitaciones=3, caracteristicas=["mascotas"])
    cliente = uuid.uuid4()
    primera = _contexto(cliente)
    await _confirmar_lugar(t, primera)
    inicial = await _buscar(t, primera, {"usar_ubicacion_confirmada": True, "radio_m": 800, "precio_max": 2_000_000, "habitaciones_min": 3, "caracteristicas": ["mascotas"]})
    assert inicial["estado"] == "ok"
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_perfiles_busqueda set ultima_busqueda_at = now() - interval '10 days'"))

    # El cliente vuelve días después, en OTRA conversación, y el lugar confirmado de Redis ya no existe.
    nueva = _contexto(cliente)
    from pack_inmobiliario import skills, ubicacion

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        assert await ubicacion.ubicacion_confirmada(nueva) is None
        perfil = await skills.perfil_actual({}, nueva)
        lugar = await ubicacion.ubicacion_confirmada(nueva)
    assert perfil["estado"] == "ok" and perfil["dias_sin_buscar"] == 10
    assert perfil["confirmacion"] == (
        "Retomo tu búsqueda: inmueble en arriendo, hasta $2.000.000, 3 hab. o más, cerca de Estación Calle 63, con mascotas. ¿Busco con eso?"
    )
    # El lugar volvió del servidor como el centro de la celda gruesa, no como el punto exacto, y ninguna coordenada llega al modelo.
    assert lugar is not None and (lugar.lat, lugar.lng) == (5.07, -75.52) and lugar.fuente == "pin"
    assert "5.07" not in repr(perfil) and "-75.5" not in repr(perfil)

    args = perfil["argumentos_de_busqueda"]
    assert args["usar_ubicacion_confirmada"] is True and args["precio_max"] == 2_000_000 and args["caracteristicas"] == ["mascotas"]
    de_nuevo = await _buscar(t, nueva, args)
    assert de_nuevo["estado"] == "ok" and len(de_nuevo["mostrados"]) == 3


async def test_sin_perfil_no_inventa_nada_y_un_cliente_no_ve_el_de_otro() -> None:
    t = await _negocio()
    await _inmueble(t)
    ctx = _contexto()
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        assert (await skills.perfil_actual({}, ctx))["estado"] == "sin_perfil"
    await _buscar(t, ctx, {"precio_max": 2_000_000})
    async with tenant_scope(t):
        ajeno = await skills.perfil_actual({}, _contexto())  # otro cliente del mismo negocio
        propio = await skills.perfil_actual({}, _otra_llamada(ctx))
    assert ajeno["estado"] == "sin_perfil" and propio["estado"] == "ok"


async def test_un_perfil_sin_busquedas_en_12_meses_se_cierra_al_leerlo() -> None:
    t = await _negocio()
    await _inmueble(t)
    ctx = _contexto()
    await _buscar(t, ctx, {})
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_perfiles_busqueda set ultima_busqueda_at = now() - interval '13 months'"))
    from pack_inmobiliario import config, skills

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        assert (await skills.perfil_actual({}, ctx))["estado"] == "sin_perfil"
        assert config.InmobiliarioConfig().perfil_inactivo_meses == 12
    assert [p["estado"] for p in await _perfiles(t)] == ["cerrado"]
    await _buscar(t, _otra_llamada(ctx), {})  # al volver a buscar nace un perfil activo nuevo
    assert sorted(p["estado"] for p in await _perfiles(t)) == ["activo", "cerrado"]


# ------------------------------------------------------------------------------------------------ un perfil por cliente y operación
async def test_cada_busqueda_actualiza_el_mismo_perfil_y_hay_uno_por_operacion() -> None:
    t = await _negocio()
    await _inmueble(t)
    await _inmueble(t, operacion="venta", precio_venta=Decimal("300000000"), canon_mensual=None)
    cliente = uuid.uuid4()
    ctx = _contexto(cliente)
    await _buscar(t, ctx, {"precio_max": 2_000_000, "habitaciones_min": 2})
    await _buscar(t, _otra_llamada(ctx), {"precio_max": 1_800_000, "tipos": ["apartamento"]})
    arriendo = await _perfiles(t)
    assert len(arriendo) == 1 and arriendo[0]["precio_max"] == Decimal("1800000.00") and arriendo[0]["habitaciones_min"] is None
    assert arriendo[0]["tipos"] == ["apartamento"] and arriendo[0]["estado"] == "activo"

    await _buscar(t, _otra_llamada(ctx), {"operacion": "venta"})
    assert sorted(p["operacion"] for p in await _perfiles(t)) == ["arriendo", "venta"]
    # Reintentar la MISMA llamada (misma `idempotency_key`) no crea ni cambia nada.
    mismo = _otra_llamada(ctx)
    await _buscar(t, mismo, {"precio_max": 1_000_000})
    await _buscar(t, mismo, {"precio_max": 1_000_000})
    assert len(await _perfiles(t)) == 2


async def test_la_busqueda_guarda_lo_que_pidio_y_no_lo_relajado() -> None:
    t = await _negocio()
    for _ in range(3):
        await _inmueble(t, canon_mensual=Decimal("1200000"))
    ctx = _contexto()
    await _buscar(t, ctx, {"precio_max": 1_000_000})  # no hay: se ofrece subir el presupuesto
    await _buscar(t, _otra_llamada(ctx), {"precio_max": 1_000_000, "relajar": "presupuesto"})
    assert [p["precio_max"] for p in await _perfiles(t)] == [Decimal("1000000.00")]


# ------------------------------------------------------------------------------------------------ sin pin crudo
async def test_ni_busquedas_ni_el_perfil_guardan_la_coordenada_del_cliente() -> None:
    t = await _negocio()
    await _inmueble(t, norte_m=100)
    ctx = _contexto()
    await _confirmar_lugar(t, ctx, fuente="pin", nombre="Calle 63 # 21-40")
    await _buscar(t, ctx, {"usar_ubicacion_confirmada": True, "radio_m": 500})

    async with _scope(t) as s:
        parametros = (await s.execute(text("select parametros from pack_inmobiliario_busquedas"))).scalar_one()
    assert parametros["ubicacion"]["celda"] == [5.07, -75.52]
    (perfil,) = await _perfiles(t)
    assert (perfil["celda_lat"], perfil["celda_lng"]) == (Decimal("5.07"), Decimal("-75.52"))
    assert perfil["lugar_nombre"] is None and perfil["zonas"] == []  # la dirección escrita por el cliente no se guarda
    volcado = repr(dict(perfil)) + repr(parametros)
    assert "5.0689" not in volcado and "75.5174" not in volcado and "Calle 63" not in volcado


# ------------------------------------------------------------------------------------------------ preferencias implícitas
async def test_varios_no_me_interesa_por_falta_de_parqueadero_suben_su_peso_dentro_del_tope() -> None:
    t = await _negocio()
    sin = [await _inmueble(t, norte_m=100 + n, canon_mensual=Decimal("1500000"), codigo=f"S-{n}") for n in range(4)]
    # Igual de bueno en todo pero un poco más lejos, con parqueadero: sin la preferencia aprendida va detrás de los demás.
    con = await _inmueble(t, norte_m=300, canon_mensual=Decimal("1500000"), parqueaderos=1, codigo="C-1")
    cliente = uuid.uuid4()
    ctx = _contexto(cliente)
    await _confirmar_lugar(t, ctx)
    base = {"usar_ubicacion_confirmada": True, "radio_m": 500, "precio_max": 2_000_000}

    primera = await _buscar(t, ctx, base)
    assert primera["estado"] == "ok" and len(primera["mostrados"]) == 5
    puesto_antes = await _posicion_de(t, con)
    assert puesto_antes == 5  # sin lo aprendido, empata en todo y queda de último por estar más lejos

    # El cliente descarta dos por falta de parqueadero: ya es una preferencia (umbral 2) y pesa 0,4.
    descartados = [i for i in sin if await _posicion_de(t, i) <= 2]
    assert len(descartados) == 2
    for i in descartados:
        resultado = await _feedback(t, ctx, await _numero_mostrado(t, ctx, i), "no_me_interesa", "no tiene parqueadero")
        assert resultado["estado"] == "ok"
    assert (await _perfiles(t))[0]["implicitas"] == {"parqueadero": 0.4}

    segunda = await _buscar(t, _otra_llamada(ctx), base)
    assert segunda["estado"] == "ok" and len(segunda["mostrados"]) == 3  # lo descartado no vuelve
    assert await _posicion_de(t, con) == 1  # el que SÍ tiene parqueadero sube
    assert "tiene parqueadero" in await _razones_de(t, con)

    # Más rechazos pesan más, pero nunca pasan del tope (0,6).
    for i in [i for i in sin if i not in descartados]:
        await _feedback(t, ctx, await _numero_mostrado(t, ctx, i), "no_me_interesa", "sin parqueadero")
    assert (await _perfiles(t))[0]["implicitas"] == {"parqueadero": 0.6}
    # Un «me interesa» (o un motivo que no nombra un atributo) no cambia lo aprendido.
    await _feedback(t, ctx, await _numero_mostrado(t, ctx, con), "me_interesa", "me gusta el balcón")
    assert (await _perfiles(t))[0]["implicitas"] == {"parqueadero": 0.6}


async def _posicion_de(t: uuid.UUID, inmueble_id: uuid.UUID) -> int:
    """Posición del inmueble en su última recomendación."""
    async with _scope(t) as s:
        fila = (
            await s.execute(
                text("select posicion from pack_inmobiliario_recomendaciones where inmueble_id = :i order by created_at desc limit 1"),
                {"i": inmueble_id},
            )
        ).first()
    return int(fila.posicion) if fila else 99


async def _razones_de(t: uuid.UUID, inmueble_id: uuid.UUID) -> list[str]:
    async with _scope(t) as s:
        fila = (
            await s.execute(
                text("select explicacion from pack_inmobiliario_recomendaciones where inmueble_id = :i order by created_at desc limit 1"),
                {"i": inmueble_id},
            )
        ).one()
    return [x["texto"] for x in fila.explicacion]


async def _numero_mostrado(t: uuid.UUID, ctx: Any, inmueble_id: uuid.UUID) -> int:
    """El número `inm:N` que ve el cliente, de lo que el servidor le mostró en esa conversación."""
    import json

    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis

    crudo = await get_redis().get(clave_redis(t, ctx.conversation_id, "inmuebles_mostrados"))
    return json.loads(crudo).index(str(inmueble_id)) + 1


# ------------------------------------------------------------------------------------------------ aislamiento y supresión
async def test_el_perfil_de_un_negocio_no_se_ve_ni_se_escribe_desde_otro() -> None:
    a, b = await _negocio(), await _negocio()
    await _inmueble(a)
    await _buscar(a, _contexto(), {})
    assert len(await _perfiles(a)) == 1 and await _perfiles(b) == []
    async with _scope(b) as s:
        with pytest.raises(DBAPIError):  # la policy impide meter una fila del negocio A estando en B
            await s.execute(
                text(
                    "insert into pack_inmobiliario_perfiles_busqueda (id, tenant_id, customer_id, operacion) "
                    "values (gen_random_uuid(), :t, gen_random_uuid(), 'arriendo')"
                ),
                {"t": a},
            )


async def test_el_perfil_no_se_borra_fisicamente_ni_permite_un_segundo_activo() -> None:
    t = await _negocio()
    await _inmueble(t)
    ctx = _contexto()
    await _buscar(t, ctx, {})
    async with _scope(t) as s:
        with pytest.raises(DBAPIError):  # el runtime no tiene DELETE (invariante 8)
            await s.execute(text("delete from pack_inmobiliario_perfiles_busqueda"))
    async with _scope(t) as s:
        with pytest.raises(DBAPIError):  # un solo perfil activo por cliente y operación
            await s.execute(
                text(
                    "insert into pack_inmobiliario_perfiles_busqueda (id, tenant_id, customer_id, operacion) "
                    "select gen_random_uuid(), tenant_id, customer_id, operacion from pack_inmobiliario_perfiles_busqueda"
                )
            )


async def test_la_supresion_del_titular_retira_su_perfil_y_anula_lo_que_lo_describe() -> None:
    t = await _negocio()
    await _inmueble(t, norte_m=50)
    cliente, otro = uuid.uuid4(), uuid.uuid4()
    ctx = _contexto(cliente)
    await _confirmar_lugar(t, ctx)
    await _buscar(t, ctx, {"usar_ubicacion_confirmada": True, "radio_m": 500, "precio_max": 2_000_000, "caracteristicas_deseables": ["mascotas"]})
    await _buscar(t, _contexto(otro), {})
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_perfiles_busqueda set implicitas = '{\"parqueadero\": 0.4}' where customer_id = :c"), {"c": cliente})

    from pack_inmobiliario.suprimir import suprimir_titular

    resumen = await suprimir_titular(t, cliente)
    assert resumen.tablas["pack_inmobiliario_perfiles_busqueda"] == 1

    filas = {str(p["customer_id"]): p for p in await _perfiles(t)}
    assert str(otro) in filas and filas[str(otro)]["deleted_at"] is None  # el de otro cliente no se toca
    (anonimo,) = [p for p in filas.values() if p["customer_id"] is None]
    assert anonimo["deleted_at"] is not None and anonimo["estado"] == "cerrado"
    assert anonimo["precio_max"] is None and anonimo["tipos"] == [] and anonimo["caracteristicas_des"] == []
    assert anonimo["celda_lat"] is None and anonimo["lugar_nombre"] is None
    assert anonimo["implicitas"] == {} and anonimo["cercanias"] == {} and anonimo["alertas_activas"] is False


async def test_retomar_no_pisa_un_lugar_que_el_cliente_ya_confirmo_en_la_conversacion() -> None:
    t = await _negocio()
    await _inmueble(t)
    cliente = uuid.uuid4()
    await _confirmar_lugar(t, ctx0 := _contexto(cliente))
    await _buscar(t, ctx0, {"usar_ubicacion_confirmada": True, "radio_m": 500})
    nueva = _contexto(cliente)
    await _confirmar_lugar(t, nueva, fuente="poi", nombre="Mi nueva oficina")
    from pack_inmobiliario import skills, ubicacion

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        await skills.perfil_actual({}, nueva)
        lugar = await ubicacion.ubicacion_confirmada(nueva)
    assert lugar is not None and lugar.nombre == "Mi nueva oficina" and (lugar.lat, lugar.lng) == (LAT, LNG)
