"""Pack inmobiliario, fichas y verificación de hechos (HU-INMO-17) contra el stack real.

Criterios de aceptación de la HU:
- Ficha: de un inmueble elegido de la lista llegan la portada, el precio, el área y las cercanías.
- Precio inventado: una respuesta con un precio que ninguna acción del turno devolvió falla el verificador del core.
- Dirección reservada: con `revelar_direccion = tras_agendar` y sin visita de ese cliente, la acción no devuelve la dirección y las
  distancias van redondeadas a 100 m.
Más: solo inmuebles publicados del negocio, índices no mostrados y que la auditoría no guarde la dirección ni la portada.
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

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LAT, LNG = 5.0689, -75.5174  # Manizales
M = 1 / 110_574.0  # un metro, en grados de latitud
DIRECCION = "Carrera 23 # 45-67 apto 502"


@asynccontextmanager
async def _scope(tid: uuid.UUID) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"fic-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, *, estado: str = "publicado", con_foto: bool = True, **campos: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble, Medio

    from core.shared.tenant import tenant_slug

    datos: dict[str, Any] = {
        "codigo": f"F-{uuid.uuid4().hex[:6]}", "titulo": "Apartamento Palermo", "operacion": "arriendo", "tipo": "apartamento",
        "canon_mensual": Decimal("1850000"), "valor_administracion": Decimal("320000"), "habitaciones": 3, "banos": Decimal("2"),
        "area_privada_m2": Decimal("78.5"), "estrato": 4, "barrio_texto": "Palermo", "ciudad": "Manizales", "lat": LAT, "lng": LNG,
        "direccion": DIRECCION, "descripcion": f"Cómodo, queda en la {DIRECCION}", "estado_comercial": estado,
    }
    slug = await tenant_slug(tid)
    async with _scope(tid) as s:
        i = Inmueble(**{**datos, **campos})
        s.add(i)
        await s.flush()
        if con_foto:
            s.add(Medio(inmueble_id=i.id, tipo="foto", storage_key=f"{slug}/inmuebles/{i.id}/2.jpg", orden=2))
            s.add(Medio(inmueble_id=i.id, tipo="foto", storage_key=f"{slug}/inmuebles/{i.id}/portada.jpg", orden=1, es_portada=True))
        return i.id


async def _con_cercanias(tid: uuid.UUID) -> None:
    from pack_inmobiliario import cercanias
    from pack_inmobiliario.cercanias import PoiOsm

    from core.shared.tenant import tenant_scope

    pois = [PoiOsm("colegio", "Colegio Palermo", LAT + 320 * M, LNG, "node/1"), PoiOsm("parque", "Parque Sur", LAT - 740 * M, LNG, "node/2")]
    async with tenant_scope(tid):
        await cercanias.refrescar_negocio(pois, ciudad="Manizales")
        await cercanias.recalcular_negocio()


def _contexto() -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="test")


async def _mostrar(tid: uuid.UUID, context: Any, *ids: uuid.UUID) -> None:
    """Lo que escribe la búsqueda (HU-INMO-14): los ids mostrados, en el orden de la lista."""
    from pack_inmobiliario.suprimir import clave_redis

    from core.memory.working import get_redis

    await get_redis().set(clave_redis(tid, context.conversation_id, "inmuebles_mostrados"), json.dumps([str(i) for i in ids]), ex=600)


def _con_modo(monkeypatch: pytest.MonkeyPatch, modo: str) -> None:
    from pack_inmobiliario import cercanias
    from pack_inmobiliario.config import InmobiliarioConfig

    async def config(_: Any) -> Any:
        return InmobiliarioConfig(revelar_direccion=modo)  # type: ignore[arg-type]

    monkeypatch.setattr(cercanias, "cargar_config", config)


async def _ficha(tid: uuid.UUID, context: Any, indice: Any = 1) -> dict[str, Any]:
    from pack_inmobiliario import skills

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await skills.ver_ficha({"indice": indice}, context)


# ------------------------------------------------------------------------------------------------ ficha
async def test_la_ficha_trae_portada_precio_area_y_cercanias() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _con_cercanias(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _ficha(tid, ctx)
    assert r["estado"] == "ok" and r["bloque_enviado"] is True
    assert f"{inmueble}/portada.jpg" not in r["_image_url"]  # la URL va firmada, no con la ruta
    assert "/api/v1/files/" in r["_image_url"]
    bloque = r["_safe_append"]
    assert "Canon mensual: $1.850.000" in bloque and "Administración: $320.000" in bloque
    assert "78,5 m² · 3 hab · 2 baños · estrato 4" in bloque
    assert "Colegio: Colegio Palermo, a 300 m" in bloque and "Parque: Parque Sur, a 700 m" in bloque
    assert r["precios"] == {"arriendo_mensual": {"monto": 1850000}, "administracion": {"monto": 320000}}


async def test_en_web_no_se_adjunta_la_imagen_y_los_fallos_no_respaldan_el_cierre() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    ctx.channel = "web"
    await _mostrar(tid, ctx, inmueble)
    r = await _ficha(tid, ctx)
    assert r["estado"] == "ok" and "_image_url" not in r and "No hay foto" in r["mensaje"]
    for malo in (2, None):
        assert (await _ficha(tid, ctx, malo)).get("error") == "indice_no_mostrado"
    assert (await _ficha(tid, _contexto())).get("error") == "sin_inmuebles_mostrados"


async def test_sin_fotos_la_ficha_sale_sin_imagen() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid, con_foto=False)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _ficha(tid, ctx)
    assert r["estado"] == "ok" and "_image_url" not in r and r["con_portada"] is False


async def test_el_indice_es_el_numero_de_la_lista_que_ve_el_cliente() -> None:
    tid = await _negocio()
    a = await _inmueble(tid, titulo="Primero")
    b = await _inmueble(tid, titulo="Segundo", canon_mensual=Decimal("2400000"))
    ctx = _contexto()
    await _mostrar(tid, ctx, a, b)
    r = await _ficha(tid, ctx, 2)
    assert r["n"] == 2 and "*2. Segundo*" in r["_safe_append"] and r["precios"]["arriendo_mensual"] == {"monto": 2400000}


# ------------------------------------------------------------------------------------------------ dirección reservada
async def test_tras_agendar_sin_visita_no_entrega_la_direccion_y_las_distancias_van_a_100_m(monkeypatch: pytest.MonkeyPatch) -> None:
    _con_modo(monkeypatch, "tras_agendar")
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    await _con_cercanias(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _ficha(tid, ctx)
    visible = json.dumps(r, default=str)
    assert "direccion" not in r and r["direccion_revelada"] is False
    assert "Carrera 23" not in visible and "45-67" not in visible  # ni en el bloque ni en la descripción
    assert "Colegio Palermo, a 300 m" in r["_safe_append"] and "320 m" not in r["_safe_append"]
    assert "agendes la visita" in r["_safe_append"]


async def test_tras_agendar_con_visita_del_cliente_entrega_la_direccion(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import ficha

    _con_modo(monkeypatch, "tras_agendar")
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    consultas: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def visita_de_este_cliente(cliente: uuid.UUID, inm: uuid.UUID) -> bool:
        consultas.append((cliente, inm))
        return cliente == ctx.customer_id

    monkeypatch.setattr(ficha, "tiene_visita_confirmada", visita_de_este_cliente)
    r = await _ficha(tid, ctx)
    assert r["direccion"] == DIRECCION and f"Dirección: {DIRECCION}" in r["_safe_append"]
    assert consultas == [(ctx.customer_id, inmueble)]
    otro = _contexto()  # otro cliente del mismo negocio, sin visita
    await _mostrar(tid, otro, inmueble)
    assert "direccion" not in await _ficha(tid, otro)


@pytest.mark.parametrize(("modo", "sale"), [("siempre", True), ("nunca", False)])
async def test_siempre_y_nunca_ignoran_la_visita(monkeypatch: pytest.MonkeyPatch, modo: str, sale: bool) -> None:
    _con_modo(monkeypatch, modo)
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = await _ficha(tid, ctx)
    assert ("direccion" in r) is sale and (DIRECCION in r["_safe_append"]) is sale


# ------------------------------------------------------------------------------------------------ aislamiento y estado
async def test_un_inmueble_que_ya_no_esta_publicado_o_es_de_otro_negocio_no_da_ficha() -> None:
    tid, otro = await _negocio(), await _negocio()
    retirado = await _inmueble(tid, estado="retirado")
    arrendado = await _inmueble(tid, estado="arrendado")
    ajeno = await _inmueble(otro)
    borrado = await _inmueble(tid)
    async with _scope(tid) as s:
        await s.execute(text("update pack_inmobiliario_inmuebles set deleted_at = now() where id = :id"), {"id": borrado})
    for inm in (retirado, arrendado, ajeno, borrado):
        ctx = _contexto()
        await _mostrar(tid, ctx, inm)  # la lista de Redis lo trae, pero el negocio no lo puede mostrar
        r = await _ficha(tid, ctx)
        assert r["estado"] == "no_disponible" and "precios" not in r and "_safe_append" not in r


async def test_indices_no_mostrados_y_sin_lista() -> None:
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    assert (await _ficha(tid, ctx))["estado"] == "sin_inmuebles_mostrados"
    await _mostrar(tid, ctx, inmueble)
    for malo in (2, 0, -1, "x", None):
        assert (await _ficha(tid, ctx, malo))["estado"] == "indice_no_mostrado"


async def test_la_lista_de_otro_negocio_no_se_lee() -> None:
    """La clave de Redis lleva el negocio: la lista mostrada en otro negocio no sirve en este."""
    tid, otro = await _negocio(), await _negocio()
    ajeno = await _inmueble(otro)
    ctx = _contexto()
    await _mostrar(otro, ctx, ajeno)
    assert (await _ficha(tid, ctx))["estado"] == "sin_inmuebles_mostrados"


async def test_la_auditoria_no_guarda_el_bloque_ni_la_portada_ni_la_direccion(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import skills

    _con_modo(monkeypatch, "siempre")
    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    tool = next(t for t in skills.BusquedaSkill().get_tools() if t.name == skills.TOOL_VER_FICHA)
    resumen = tool.resumen_de_auditoria(await _ficha(tid, ctx))  # type: ignore[misc]
    assert "_safe_append" not in resumen and "_image_url" not in resumen and "direccion" not in resumen
    assert DIRECCION not in json.dumps(resumen, default=str)
    assert tool.solo_lectura and tool.side_effect == "read"


# ------------------------------------------------------------------------------------------------ verificador con el resultado real
async def test_un_precio_inventado_falla_y_el_de_la_ficha_pasa() -> None:
    from pack_inmobiliario.afirmaciones import afirmaciones

    from core.orchestrator.verificador import Evidencia, verificar

    tid = await _negocio()
    inmueble = await _inmueble(tid)
    ctx = _contexto()
    await _mostrar(tid, ctx, inmueble)
    r = {**await _ficha(tid, ctx), "_tool_name": "inmo_ver_ficha"}
    evidencia = Evidencia.desde([r])
    inventado = verificar("Está en $1.500.000 mensuales.", evidencia, await afirmaciones())
    assert inventado.passed is False and inventado.motivo == "monto_sin_evidencia"
    real = verificar("El canon es $1.850.000 y la administración $320.000.", evidencia, await afirmaciones())
    assert real.passed is True, real.motivo
