"""Pack inmobiliario, precio sugerido por comparables (HU-INMO-33) contra el stack real (PostGIS + RLS).

Criterios de aceptación de la HU:
- Rango con comparables: un cálculo guarda su rango, cada comparable con puntaje y ajustes, la dispersión y la confianza.
- Datos insuficientes: con menos de `cma_min_comparables` no hay rango; se dice cuántos hay.
- Solo el negocio: dos negocios con inventario en la misma zona, el CMA de uno nunca usa inmuebles del otro (RLS, y la FK
  compuesta lo impide en el esquema).
- Al propietario, si el negocio quiere: solo rango, número de comparables y confianza con el aviso, nunca la lista.
El informe en PDF queda fuera de esta entrega (ver el PR)."""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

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

    tid, slug = uuid.uuid4(), f"cma-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _inmueble(tid: uuid.UUID, *, norte_m: float = 0.0, **kw: Any) -> uuid.UUID:
    """Un arriendo publicado de 60 m², estrato 4, a `norte_m` metros al norte del punto de referencia."""
    from pack_inmobiliario.models import Inmueble

    campos: dict[str, Any] = {
        "codigo": f"T-{uuid.uuid4().hex[:8]}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": Decimal("1800000"),
        "estado_comercial": "publicado",
        "publicado_at": datetime.now(UTC) - timedelta(days=10),
        "area_privada_m2": Decimal("60"),
        "habitaciones": 2,
        "banos": Decimal("2"),
        "estrato": 4,
        "antiguedad_anios": 10,
        "parqueaderos": 1,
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


def _sujeto(**kw: Any) -> Any:
    from pack_inmobiliario import cma

    datos = {"tipo": "apartamento", "area_privada_m2": 60, "habitaciones": 2, "banos": 2, "estrato": 4, "antiguedad_anios": 10, "parqueaderos": 1, "lat": LAT, "lng": LNG}
    return cma.sujeto_de_datos({**datos, **kw})


async def _calcular(tid: uuid.UUID, sujeto: Any, operacion: str = "arriendo", *, registrar: bool = False, config: Any = None, **kw: Any) -> Any:
    from pack_inmobiliario import cma
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await cma.calcular(sujeto, operacion, config or InmobiliarioConfig(), registrar=registrar, **kw)


async def _con_captacion(tid: uuid.UUID, datos: dict[str, Any] | None = None, **kw: Any) -> tuple[uuid.UUID, uuid.UUID]:
    """Un propietario (`Customer` del core) y su captación en `borrador`."""
    from pack_inmobiliario.models import Captacion

    from core.db.models import Customer

    async with _scope(tid) as s:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}")
        s.add(cliente)
        await s.flush()
        captacion = Captacion(
            propietario_customer_id=cliente.id,
            canal="whatsapp",
            estado="borrador",
            datos=datos if datos is not None else {"operacion": "arriendo", "tipo": "apartamento", "area_privada_m2": 60, "estrato": 4, "lat": LAT, "lng": LNG},
            **kw,
        )
        s.add(captacion)
        await s.flush()
        return cliente.id, captacion.id


async def _stock(tid: uuid.UUID, n: int = 5) -> list[uuid.UUID]:
    return [await _inmueble(tid, norte_m=50 * k, canon_mensual=Decimal(1_700_000 + 50_000 * k)) for k in range(n)]


# ------------------------------------------------------------------------------------------------ selección
async def test_la_seleccion_filtra_por_operacion_tipo_area_radio_y_estado() -> None:
    t = await _negocio()
    buenos = [await _inmueble(t, norte_m=100), await _inmueble(t, norte_m=800)]
    # Cada uno de estos incumple UNA regla de la preselección.
    await _inmueble(t, norte_m=100, estado_comercial="borrador")  # no publicado
    await _inmueble(t, norte_m=100, estado_comercial="retirado")
    await _inmueble(t, norte_m=100, operacion="venta", precio_venta=Decimal("300000000"), canon_mensual=None)  # otra operación
    await _inmueble(t, norte_m=100, tipo="lote")  # tipo no compatible
    await _inmueble(t, norte_m=100, area_privada_m2=Decimal("95"))  # +58 % de área
    await _inmueble(t, norte_m=100, area_privada_m2=Decimal("25"))  # -58 %
    await _inmueble(t, norte_m=2500)  # fuera del radio de 2 km
    muerto = await _inmueble(t, norte_m=100)
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_inmuebles set deleted_at = now() where id = :i"), {"i": muerto})
    mixto = await _inmueble(t, norte_m=150, operacion="venta_arriendo", precio_venta=Decimal("300000000"))  # sirve a ambas
    alterno = await _inmueble(t, norte_m=200, tipo="casa")  # tipo alternativo

    from pack_inmobiliario import cma
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    async with tenant_scope(t):
        lista = await cma.candidatos(_sujeto(), "arriendo", InmobiliarioConfig())
    assert {c.id for c in lista} == {*buenos, mixto, alterno}
    assert all(c.distancia_m is not None and c.distancia_m <= 2000 for c in lista)


async def test_el_propio_inmueble_no_es_su_comparable() -> None:
    from pack_inmobiliario import cma
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    yo = await _inmueble(t)
    otro = await _inmueble(t, norte_m=100)
    sujeto = _sujeto(**{})
    sujeto = cma.Sujeto(**{**sujeto.__dict__, "inmueble_id": yo})
    async with tenant_scope(t):
        assert {c.id for c in await cma.candidatos(sujeto, "arriendo", InmobiliarioConfig())} == {otro}


async def test_un_cierre_cuenta_solo_dentro_de_la_ventana_y_con_su_precio_de_cierre() -> None:
    from pack_inmobiliario import cma
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    ahora = datetime.now(UTC)
    reciente = await _inmueble(t, estado_comercial="arrendado", precio_cierre=Decimal("1650000"), cerrado_at=ahora - timedelta(days=60))
    await _inmueble(t, estado_comercial="arrendado", precio_cierre=Decimal("1650000"), cerrado_at=ahora - timedelta(days=700))  # > 18 meses
    await _inmueble(t, estado_comercial="arrendado", precio_cierre=None, cerrado_at=ahora - timedelta(days=60))  # sin precio de cierre
    await _inmueble(t, estado_comercial="vendido", precio_venta=Decimal("300000000"), precio_cierre=Decimal("290000000"), cerrado_at=ahora - timedelta(days=60), operacion="venta", canon_mensual=None)  # cierre de OTRA operación
    async with tenant_scope(t):
        lista = await cma.candidatos(_sujeto(), "arriendo", InmobiliarioConfig())
    assert [c.id for c in lista] == [reciente]
    assert lista[0].es_cierre and lista[0].precio == Decimal("1650000.00")  # el precio de cierre, no el de lista


async def test_sin_coordenadas_se_usa_la_misma_zona() -> None:
    from pack_inmobiliario import cma, zonas
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.shared.tenant import tenant_scope

    t = await _negocio()
    async with tenant_scope(t):
        await zonas.escribir_zonas([zonas.ZonaOsm("Centro", "barrio", "MULTIPOLYGON(((-75.52 5.06,-75.51 5.06,-75.51 5.07,-75.52 5.06)))", "relation/1")], ciudad=None)
    async with _scope(t) as s:
        zona = (await s.execute(text("select id from pack_inmobiliario_zonas limit 1"))).scalar_one()
    misma = await _inmueble(t, zona_id=zona)
    await _inmueble(t)  # sin zona: no entra
    sujeto = cma.sujeto_de_datos({"tipo": "apartamento", "area_privada_m2": 60}, zona_id=zona)
    async with tenant_scope(t):
        lista = await cma.candidatos(sujeto, "arriendo", InmobiliarioConfig())
    assert [c.id for c in lista] == [misma]


# ------------------------------------------------------------------------------------------------ cálculo y registro
async def test_un_calculo_deja_su_rango_sus_comparables_con_ajustes_y_la_foto_del_sujeto() -> None:
    t = await _negocio()
    ids = await _stock(t, 5)
    _, captacion = await _con_captacion(t)

    r = await _calcular(t, _sujeto(), registrar=True, captacion_id=captacion)

    assert r.suficiente and r.cma_id and r.rango and r.n_comparables == 5
    async with _scope(t) as s:
        fila = (await s.execute(text("select * from pack_inmobiliario_cma_calculos where id = :i"), {"i": r.cma_id})).mappings().one()
        comparables = (await s.execute(text("select inmueble_id, puntaje, ajustes from pack_inmobiliario_cma_comparables where cma_id = :i"), {"i": r.cma_id})).mappings().all()
    assert (fila["rango_bajo"], fila["rango_medio"], fila["rango_alto"]) == r.rango
    assert fila["rango_bajo"] <= fila["rango_medio"] <= fila["rango_alto"]
    assert fila["captacion_id"] == captacion and fila["inmueble_id"] is None and fila["operacion"] == "arriendo"
    assert fila["n_comparables"] == 5 and fila["dispersion"] is not None and fila["confianza"] in ("alta", "media", "baja")
    assert fila["informe_storage_key"] is None
    assert {c["inmueble_id"] for c in comparables} == set(ids)
    assert all("ajustes_pct" in c["ajustes"] and c["puntaje"] >= 50 for c in comparables)
    # La foto del sujeto no lleva coordenadas, dirección ni propietario.
    assert "lat" not in fila["atributos_usados"] and "direccion" not in fila["atributos_usados"]
    assert fila["atributos_usados"]["con_coordenadas"] is True
    assert fila["parametros"]["cma_min_comparables"] == 3


async def test_con_menos_de_tres_comparables_no_hay_rango() -> None:
    t = await _negocio()
    await _stock(t, 2)
    _, captacion = await _con_captacion(t)

    r = await _calcular(t, _sujeto(), registrar=True, captacion_id=captacion)

    assert not r.suficiente and r.rango is None and r.n_comparables == 2
    async with _scope(t) as s:
        fila = (await s.execute(text("select rango_bajo, rango_medio, rango_alto, n_comparables, confianza from pack_inmobiliario_cma_calculos where id = :i"), {"i": r.cma_id})).one()
        assert (await s.execute(text("select count(*) from pack_inmobiliario_cma_comparables where cma_id = :i"), {"i": r.cma_id})).scalar_one() == 0
    assert tuple(fila) == (None, None, None, 2, None)


async def test_un_calculo_es_de_una_captacion_o_de_un_inmueble_no_de_ambos_ni_de_ninguno() -> None:
    from pack_inmobiliario import cma

    t = await _negocio()
    yo = await _inmueble(t)
    _, captacion = await _con_captacion(t)
    for kw in ({}, {"captacion_id": captacion, "inmueble_id": yo}):
        with pytest.raises(cma.CmaError) as e:
            await _calcular(t, _sujeto(), **kw)
        assert e.value.codigo == "sujeto_invalido"
    async with _scope(t) as s:
        with pytest.raises(IntegrityError):  # y el esquema lo exige aunque el código falle
            await s.execute(
                text("insert into pack_inmobiliario_cma_calculos (id, tenant_id, operacion, n_comparables) values (:i, :t, 'venta', 0)"),
                {"i": uuid.uuid4(), "t": t},
            )


async def test_un_calculo_de_un_inmueble_se_registra_sobre_el_inmueble() -> None:
    t = await _negocio()
    await _stock(t, 4)
    yo = await _inmueble(t, norte_m=10)
    r = await _calcular(t, _sujeto(), registrar=True, inmueble_id=yo)
    assert r.suficiente and r.n_comparables == 4
    assert yo not in {e.candidato.id for e in r.comparables}  # el propio inmueble nunca es su comparable


# ------------------------------------------------------------------------------------------------ aislamiento
async def test_el_cma_de_un_negocio_nunca_usa_inmuebles_de_otro_en_la_misma_zona() -> None:
    a, b = await _negocio(), await _negocio()
    de_a = await _stock(a, 3)
    de_b = await _stock(b, 6)
    _, captacion = await _con_captacion(a)

    r = await _calcular(a, _sujeto(), registrar=True, captacion_id=captacion)

    assert r.suficiente and r.n_comparables == 3
    assert {e.candidato.id for e in r.comparables} == set(de_a)
    assert not {e.candidato.id for e in r.comparables} & set(de_b)
    async with _scope(b) as s:  # y el otro negocio ni ve el cálculo
        assert (await s.execute(text("select count(*) from pack_inmobiliario_cma_calculos"))).scalar_one() == 0


async def test_la_fk_compuesta_impide_un_comparable_de_otro_negocio() -> None:
    from pack_inmobiliario.models import CmaComparable

    a, b = await _negocio(), await _negocio()
    await _stock(a, 3)
    ajeno = await _inmueble(b)
    _, captacion = await _con_captacion(a)
    r = await _calcular(a, _sujeto(), registrar=True, captacion_id=captacion)
    with pytest.raises(IntegrityError):
        async with _scope(a) as s:
            s.add(CmaComparable(cma_id=r.cma_id, inmueble_id=ajeno, puntaje=Decimal("80")))
            await s.flush()


async def test_un_calculo_no_puede_colgar_de_la_captacion_de_otro_negocio() -> None:
    from pack_inmobiliario import cma

    a, b = await _negocio(), await _negocio()
    _, captacion_b = await _con_captacion(b)
    await _stock(a, 3)
    with pytest.raises(IntegrityError):
        await _calcular(a, _sujeto(), registrar=True, captacion_id=captacion_b)
    assert cma  # (el import documenta de qué módulo es el cálculo)


async def test_el_calculo_es_inmutable_salvo_el_informe_y_no_se_borra() -> None:
    t = await _negocio()
    await _stock(t, 3)
    _, captacion = await _con_captacion(t)
    r = await _calcular(t, _sujeto(), registrar=True, captacion_id=captacion)
    async with _scope(t) as s:
        await s.execute(text("update pack_inmobiliario_cma_calculos set informe_storage_key = 'x/informes/y.pdf' where id = :i"), {"i": r.cma_id})
    for sql in (
        "update pack_inmobiliario_cma_calculos set rango_medio = 1 where id = :i",
        "update pack_inmobiliario_cma_comparables set puntaje = 1 where cma_id = :i",
        "delete from pack_inmobiliario_cma_calculos where id = :i",
        "delete from pack_inmobiliario_cma_comparables where cma_id = :i",
    ):
        with pytest.raises(DBAPIError):
            async with _scope(t) as s:
                await s.execute(text(sql), {"i": r.cma_id})


async def test_no_se_graba_un_precio_de_cierre_negativo() -> None:
    t = await _negocio()
    with pytest.raises(IntegrityError):
        await _inmueble(t, estado_comercial="arrendado", precio_cierre=Decimal("-1"))


# ------------------------------------------------------------------------------------------------ la tool del propietario
def _contexto(cliente: uuid.UUID) -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=cliente, idempotency_key=uuid.uuid4().hex, channel="whatsapp")


@pytest.fixture
def con_config(monkeypatch: pytest.MonkeyPatch) -> Any:
    from pack_inmobiliario import cercanias
    from pack_inmobiliario.config import InmobiliarioConfig

    def fijar(**kw: Any) -> None:
        async def config(_: Any) -> Any:
            return InmobiliarioConfig(**kw)

        monkeypatch.setattr(cercanias, "cargar_config", config)

    return fijar


async def _llamar(tid: uuid.UUID, ctx: Any, *, simulado: bool = False) -> dict[str, Any]:
    from pack_inmobiliario import skills_analisis

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        f = skills_analisis.simular_precio_sugerido if simulado else skills_analisis.precio_sugerido
        return await f({}, ctx)


async def _n_calculos(tid: uuid.UUID) -> int:
    async with _scope(tid) as s:
        return int((await s.execute(text("select count(*) from pack_inmobiliario_cma_calculos"))).scalar_one())


async def test_si_el_negocio_no_lo_comparte_solo_lo_ve_el_asesor(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=False)
    t = await _negocio()
    await _stock(t, 5)
    cliente, _ = await _con_captacion(t)

    r = await _llamar(t, _contexto(cliente))

    assert r["estado"] == "solo_asesor" and "_safe_append" not in r
    assert await _n_calculos(t) == 0


async def test_el_propietario_recibe_solo_rango_n_confianza_y_aviso(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    t = await _negocio()
    ids = await _stock(t, 5)
    cliente, _ = await _con_captacion(t)

    r = await _llamar(t, _contexto(cliente))

    assert r["estado"] == "ok" and r["bloque_enviado"] is True
    bloque = r["_safe_append"]
    assert "Comparables: 5" in bloque and "Confianza:" in bloque and "no es un avalúo" in bloque
    assert "$" in bloque
    # Lo que ve el modelo no lleva cifras, ni comparables, ni códigos, ni ids.
    visible = {k: v for k, v in r.items() if k != "_safe_append"}
    assert not any(ch.isdigit() for ch in str(visible.get("mensaje", "")))
    assert "comparables" not in visible
    texto = str(r)
    assert not any(str(i) in texto for i in ids)
    assert await _n_calculos(t) == 1


async def test_la_tool_nunca_dice_valor_comercial(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    t = await _negocio()
    await _stock(t, 5)
    cliente, _ = await _con_captacion(t)
    r = await _llamar(t, _contexto(cliente))
    assert "valor comercial" not in r["_safe_append"].lower()
    assert "avalúo" in r["_safe_append"]  # solo para negarlo


async def test_sin_datos_suficientes_se_dice_sin_rango(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    t = await _negocio()
    await _stock(t, 2)
    cliente, _ = await _con_captacion(t)

    r = await _llamar(t, _contexto(cliente))

    assert r["estado"] == "sin_datos_suficientes"
    assert "$" not in r["_safe_append"]
    assert "no es un avalúo" in r["_safe_append"]


async def test_sin_captacion_o_con_datos_incompletos_no_se_inventa_un_precio(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    t = await _negocio()
    await _stock(t, 5)
    sin_captacion = await _llamar(t, _contexto(uuid.uuid4()))
    assert sin_captacion["estado"] == "sin_captacion"
    cliente, _ = await _con_captacion(t, {"operacion": "arriendo", "tipo": "apartamento", "lat": LAT, "lng": LNG})  # sin área
    incompleto = await _llamar(t, _contexto(cliente))
    assert incompleto["estado"] == "datos_incompletos" and "_safe_append" not in incompleto
    sin_ubicacion, _ = await _con_captacion(t, {"operacion": "arriendo", "tipo": "apartamento", "area_privada_m2": 60})
    assert (await _llamar(t, _contexto(sin_ubicacion)))["estado"] == "sujeto_sin_ubicacion"
    assert await _n_calculos(t) == 0


async def test_la_tool_usa_la_captacion_del_cliente_del_turno_y_no_la_de_otro(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    a, b = await _negocio(), await _negocio()
    await _stock(a, 5)
    cliente_a, _ = await _con_captacion(a)
    # El cliente de A no tiene captación en B: en B no se resuelve nada aunque el id exista en otro negocio.
    assert (await _llamar(b, _contexto(cliente_a)))["estado"] == "sin_captacion"


async def test_venta_arriendo_calcula_las_dos_operaciones(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    t = await _negocio()
    for k in range(4):
        await _inmueble(t, norte_m=50 * k, operacion="venta_arriendo", precio_venta=Decimal(300_000_000 + 5_000_000 * k), canon_mensual=Decimal(1_800_000 + 50_000 * k))
    cliente, _ = await _con_captacion(t, {"operacion": "venta_arriendo", "tipo": "apartamento", "area_privada_m2": 60, "lat": LAT, "lng": LNG})

    r = await _llamar(t, _contexto(cliente))

    assert r["estado"] == "ok"
    assert "arriendo" in r["_safe_append"] and "venta" in r["_safe_append"]
    assert await _n_calculos(t) == 2


async def test_un_reintento_con_la_misma_clave_no_registra_dos_veces_y_la_simulacion_no_registra(con_config: Any) -> None:
    con_config(mostrar_precio_sugerido_al_propietario=True)
    t = await _negocio()
    await _stock(t, 5)
    cliente, _ = await _con_captacion(t)
    ctx = _contexto(cliente)
    await _llamar(t, ctx)
    await _llamar(t, ctx)
    assert await _n_calculos(t) == 1
    await _llamar(t, _contexto(cliente), simulado=True)
    assert await _n_calculos(t) == 1
