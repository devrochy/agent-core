"""Pack inmobiliario, geocodificación con confirmación y zonas (HU-INMO-12) contra el stack real.

Criterios de aceptación de la HU:
- Nombre ambiguo: «Chapinero» con dos zonas posibles ofrece una lista y no elige solo.
- Pin: con la ubicación compartida se usa el pin sin geocodificar.
- Licencia: un proveedor que no permite guardar no deja nada en `geocache` y lo guardado vence según la licencia.
- Proveedor caído: un timeout pide el pin o el barrio y no inventa coordenadas.
Más: aislamiento entre negocios (zonas, geocache y huella), `zona_id` por trigger, importación de OSM con HTTP simulado,
y que el modelo no pueda elegir por el cliente.
"""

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

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LAT, LNG = 5.0689, -75.5174  # Manizales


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

    tid, slug = uuid.uuid4(), f"ubi-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _zonas(tid: uuid.UUID, *zonas: Any) -> None:
    from pack_inmobiliario import zonas as z

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        await z.escribir_zonas(list(zonas), ciudad="Manizales")
        await z.asignar_padres()


def _zona(nombre: str, tipo: str, lat: float, lng: float, n: int, medio: float = 0.01, **kw: Any) -> Any:
    from pack_inmobiliario.zonas import ZonaOsm

    return ZonaOsm(nombre, tipo, _cuadro(lat, lng, medio), f"relation/{n}", **kw)


async def _inmueble(tid: uuid.UUID, lat: float = LAT, lng: float = LNG, **kw: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    async with _scope(tid) as s:
        i = Inmueble(
            codigo=f"T-{uuid.uuid4().hex[:6]}", operacion="arriendo", tipo="apartamento",
            canon_mensual=Decimal("1500000"), estado_comercial="publicado", ciudad="Manizales", lat=lat, lng=lng, **kw,
        )
        s.add(i)
        await s.flush()
        return i.id


async def _zona_de(tid: uuid.UUID, inmueble: uuid.UUID) -> uuid.UUID | None:
    async with _scope(tid) as s:
        return (
            await s.execute(
                text("select zona_id from pack_inmobiliario_inmuebles where tenant_id = :t and id = :i"),
                {"t": tid, "i": inmueble},
            )
        ).scalar()


def _contexto() -> Any:
    from core.mcp.types import ToolContext

    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key=uuid.uuid4().hex, channel="test")


@pytest.fixture
def geocodificador(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Un geocodificador simulado: cuenta llamadas y devuelve lo que el test le ponga."""
    from pack_inmobiliario import ubicacion

    from core.geocoding import GeocodingError  # noqa: F401
    from core.geocoding.service import CandidatoGeocodificacion

    estado: dict[str, Any] = {"llamadas": [], "proveedor": "locationiq", "falla": None, "cuotas": 0}

    async def candidatos(consulta: str, **kw: Any) -> list[Any]:
        estado["llamadas"].append(consulta)
        if estado["falla"] is not None:
            raise estado["falla"]
        return [CandidatoGeocodificacion(5.05, -75.49, "Unicentro, Manizales", estado.get("precision", "barrio"), "suburb", estado["proveedor"])]

    async def cuota(tenant_id: uuid.UUID) -> None:
        estado["cuotas"] += 1

    monkeypatch.setattr(ubicacion, "geocodificar_candidatos", candidatos)
    monkeypatch.setattr(ubicacion, "consumir_cuota", cuota)
    monkeypatch.setattr(ubicacion, "geocodificador_disponible", lambda: True)
    monkeypatch.setattr(ubicacion, "proveedor_vigente", lambda: estado["proveedor"])
    return estado


# ------------------------------------------------------------------------------------------------ nombre ambiguo
async def test_chapinero_con_dos_zonas_ofrece_una_lista_y_no_elige_solo(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()
    await _zonas(a, _zona("Chapinero Alto", "barrio", 5.10, -75.50, 1), _zona("Chapinero Central", "barrio", 5.03, -75.47, 2))
    async with _scope(a):
        r = await ubicacion.resolver_texto("Chapinero", ciudad="Manizales")
    assert r.estado == ubicacion.ESTADO_POR_CONFIRMAR
    assert sorted(c.nombre for c in r.candidatos) == ["Chapinero Alto", "Chapinero Central"]
    assert geocodificador["llamadas"] == []  # lo del negocio manda: no se gasta geocodificador


async def test_las_zonas_de_otro_negocio_no_se_ofrecen(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    a, b = await _negocio(), await _negocio()
    await _zonas(a, _zona("Chapinero Alto", "barrio", 5.10, -75.50, 1))
    async with _scope(b):
        r = await ubicacion.resolver_texto("Chapinero Alto", ciudad="Manizales", usar_geocodificador=False)
    assert r.estado == ubicacion.ESTADO_NO_ENCONTRADA and r.candidatos == []


# ------------------------------------------------------------------------------------------------ pin
async def test_el_pin_se_usa_sin_geocodificar(geocodificador: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import ubicacion

    from core.mcp.ubicacion import Ubicacion

    a = await _negocio()
    await _zonas(a, _zona("Palermo", "barrio", LAT, LNG, 1))

    async def pin(context: Any) -> Any:
        return Ubicacion(LAT, LNG, "", "", datetime.now(UTC))

    monkeypatch.setattr(ubicacion, "ultima_ubicacion", pin)
    async with _scope(a):
        r = await ubicacion.resolver_pin(_contexto())
    assert r.estado == ubicacion.ESTADO_CONFIRMADA and r.candidatos[0].fuente == "pin"
    assert r.candidatos[0].zona_nombre == "Palermo"
    assert geocodificador["llamadas"] == [] and geocodificador["cuotas"] == 0


# ------------------------------------------------------------------------------------------------ licencia y caché
async def _cache(tid: uuid.UUID) -> list[Any]:
    async with _scope(tid) as s:
        return list(
            await s.execute(
                text("select proveedor, consulta_hmac, candidatos, expira_at, deleted_at from pack_inmobiliario_geocache where tenant_id = :t"),
                {"t": tid},
            )
        )


async def test_un_proveedor_que_permite_guardar_deja_la_consulta_como_hmac_y_la_segunda_sale_de_la_cache(
    geocodificador: dict[str, Any],
) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()
    async with _scope(a):
        r1 = await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
        r2 = await ubicacion.resolver_texto("  UNICENTRO ", ciudad="Manizales")
    assert r1.estado == r2.estado == ubicacion.ESTADO_POR_CONFIRMAR
    assert len(geocodificador["llamadas"]) == 1 and geocodificador["cuotas"] == 1  # la cuota solo se gasta al ir al proveedor
    filas = await _cache(a)
    assert len(filas) == 1
    assert "unicentro" not in str(filas[0][1]).lower() and len(filas[0][1]) == 64
    assert filas[0][3] <= datetime.now(UTC) + timedelta(days=90)


async def test_un_proveedor_que_no_permite_guardar_no_deja_nada_en_geocache(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    geocodificador["proveedor"] = "mapbox_temporary"
    a = await _negocio()
    async with _scope(a):
        r = await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
    assert r.estado == ubicacion.ESTADO_POR_CONFIRMAR
    assert await _cache(a) == []


async def test_lo_vencido_no_se_sirve_y_el_cron_anula_las_coordenadas_sin_borrar(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()
    async with _scope(a):
        await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
    async with _scope(a) as s:
        await s.execute(text("update pack_inmobiliario_geocache set expira_at = now() - interval '1 minute' where tenant_id = :t"), {"t": a})
    async with _scope(a):
        await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")  # vencida: vuelve al proveedor (aunque el cron no haya corrido)
        assert len(geocodificador["llamadas"]) == 2
        anuladas = await ubicacion.expirar_geocache(datetime.now(UTC) + timedelta(days=200))
    assert anuladas >= 1
    filas = await _cache(a)
    assert filas and all(f[4] is not None and f[2] == [] for f in filas)  # se marcan y se vacían; ninguna se borra


async def test_la_cache_y_la_huella_son_de_cada_negocio(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    a, b = await _negocio(), await _negocio()
    async with _scope(a):
        await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
    async with _scope(b):
        await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
    assert len(geocodificador["llamadas"]) == 2  # lo de A no sirve a B
    ha, hb = (await _cache(a))[0][1], (await _cache(b))[0][1]
    assert ha != hb
    async with _scope(b) as s:  # B ni siquiera ve la fila de A
        assert (await s.execute(text("select count(*) from pack_inmobiliario_geocache where consulta_hmac = :h"), {"h": ha})).scalar() == 0


# ------------------------------------------------------------------------------------------------ proveedor caído
@pytest.mark.parametrize("status,codigo", [(504, "geocoding_timeout"), (429, "geocoding_cuota"), (503, "geocoding_no_configurado")])
async def test_si_el_geocodificador_falla_se_pide_el_pin_o_el_barrio_y_no_se_inventa(
    geocodificador: dict[str, Any], status: int, codigo: str
) -> None:
    from pack_inmobiliario import ubicacion

    from core.geocoding import GeocodingError

    geocodificador["falla"] = GeocodingError(status, codigo, "x")
    a = await _negocio()
    async with _scope(a):
        r = await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
    assert r.estado == ubicacion.ESTADO_NO_DISPONIBLE and r.candidatos == []
    assert "ubicación" in r.mensaje and "barrio" in r.mensaje
    assert await _cache(a) == []


async def test_al_proveedor_solo_va_el_lugar_sin_correos_ni_telefonos(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()
    async with _scope(a):
        await ubicacion.resolver_texto("Cl 72 # 10-34 mi correo es ana@x.co o llámame al 300 123 4567", ciudad="Manizales")
    enviado = geocodificador["llamadas"][0]
    assert "@" not in enviado and "4567" not in enviado and "# 10-34" in enviado


async def test_hay_un_tope_de_geocodificaciones_por_conversacion(geocodificador: dict[str, Any]) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()
    conversacion = uuid.uuid4()
    async with _scope(a):
        estados = [
            (await ubicacion.resolver_texto(f"Lugar {n}", ciudad="Manizales", conversacion=conversacion)).estado
            for n in range(ubicacion.MAX_GEOCODIFICACIONES_POR_CONVERSACION + 2)
        ]
    assert estados[-1] == ubicacion.ESTADO_NO_DISPONIBLE
    assert len(geocodificador["llamadas"]) == ubicacion.MAX_GEOCODIFICACIONES_POR_CONVERSACION


# ------------------------------------------------------------------------------------------------ confirmación
async def test_el_modelo_no_elige_por_el_cliente(geocodificador: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import skills, ubicacion

    a = await _negocio()
    await _zonas(a, _zona("Chapinero Alto", "barrio", 5.10, -75.50, 1), _zona("Chapinero Central", "barrio", 5.03, -75.47, 2))
    enviadas: list[dict[str, Any]] = []

    async def enviar(conversacion: Any, interactivo: dict[str, Any], **kw: Any) -> bool:
        enviadas.append(interactivo)
        return True

    monkeypatch.setattr("core.gateway.sender.send_interactive_to_conversation", enviar)
    contexto = _contexto()
    ultimo = {"texto": "hola"}

    async def texto_del_cliente(_c: Any) -> str:
        return ultimo["texto"]

    monkeypatch.setattr(ubicacion, "_ultimo_texto_del_cliente", texto_del_cliente)
    async with _scope(a):
        r = await skills.resolver_ubicacion({"texto": "Chapinero"}, contexto)
        assert r["estado"] == "por_confirmar" and r["lista_enviada"] is True
        # lo que ve el modelo: números y nombres, sin coordenadas
        assert "lat" not in str(r) and "lng" not in str(r) and "zona_id" not in str(r)
        assert [f["id"] for f in enviadas[0]["rows"]] == ["ubi:1", "ubi:2"]
        # el cliente aún no respondió (su último mensaje no es una elección): el modelo no puede confirmar
        sin = await skills.resolver_ubicacion({"registrar_eleccion": True, "eleccion": 1}, contexto)
        assert sin["estado"] == "sin_eleccion" and await ubicacion.ubicacion_confirmada(contexto) is None
        # el cliente toca la fila (WhatsApp devuelve el título como texto)
        ultimo["texto"] = "Chapinero Central"
        ok = await skills.resolver_ubicacion({"registrar_eleccion": True}, contexto)
        assert ok["estado"] == "confirmada" and ok["lugar"] == "Chapinero Central"
        assert (await ubicacion.ubicacion_confirmada(contexto)).nombre == "Chapinero Central"


async def test_una_eleccion_sin_candidatos_guardados_no_confirma(monkeypatch: pytest.MonkeyPatch) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()

    async def texto(_c: Any) -> str:
        return "1"

    monkeypatch.setattr(ubicacion, "_ultimo_texto_del_cliente", texto)
    async with _scope(a):
        assert await ubicacion.confirmar(_contexto()) is None


def test_la_eleccion_se_lee_del_texto_del_cliente() -> None:
    from pack_inmobiliario.ubicacion import Candidato, _eleccion_en_el_texto

    cs = [Candidato("zona", "Chapinero Alto", 1, 1), Candidato("zona", "Chapinero Central", 2, 2)]
    assert _eleccion_en_el_texto("2", cs, 24) == 2
    assert _eleccion_en_el_texto("Chapinero Alto", cs, 24) == 1
    assert _eleccion_en_el_texto("el de arriba", cs, 24) is None
    assert _eleccion_en_el_texto("3", cs, 24) is None


# ------------------------------------------------------------------------------------------------ zonas y trigger
async def test_el_inmueble_queda_en_la_zona_mas_especifica_y_no_pisa_la_corregida_a_mano() -> None:
    a, b = await _negocio(), await _negocio()
    await _zonas(
        a,
        _zona("Manizales", "municipio", LAT, LNG, 1, medio=0.1),
        _zona("Centro", "barrio", LAT, LNG, 2, medio=0.01),
    )
    await _zonas(b, _zona("Centro de B", "barrio", LAT, LNG, 2))
    dentro = await _inmueble(a)
    fuera = await _inmueble(a, lat=LAT + 0.05, lng=LNG)  # solo cae en el municipio
    lejos = await _inmueble(a, lat=LAT + 1, lng=LNG)
    async with _scope(a) as s:
        nombres = {
            f[0]: f[1]
            for f in await s.execute(text("select id, nombre from pack_inmobiliario_zonas where tenant_id = :t"), {"t": a})
        }
        padre = (await s.execute(text("select p.nombre from pack_inmobiliario_zonas z join pack_inmobiliario_zonas p on p.tenant_id = z.tenant_id and p.id = z.padre_id where z.tenant_id = :t and z.nombre = 'Centro'"), {"t": a})).scalar()
    assert nombres[await _zona_de(a, dentro)] == "Centro" and padre == "Manizales"
    assert nombres[await _zona_de(a, fuera)] == "Manizales"
    assert await _zona_de(a, lejos) is None
    # el negocio B no ve ni usa las zonas de A
    b_inm = await _inmueble(b)
    async with _scope(b) as s:
        assert (await s.execute(text("select nombre from pack_inmobiliario_zonas z where z.id = :z"), {"z": await _zona_de(b, b_inm)})).scalar() == "Centro de B"
    # mover el inmueble recalcula; fijar la zona a mano manda
    async with _scope(a) as s:
        await s.execute(text("update pack_inmobiliario_inmuebles set lat = :l where tenant_id = :t and id = :i"), {"l": LAT + 1, "t": a, "i": dentro})
    assert await _zona_de(a, dentro) is None


async def test_no_se_puede_apuntar_a_la_zona_de_otro_negocio() -> None:
    from sqlalchemy.exc import IntegrityError

    a, b = await _negocio(), await _negocio()
    await _zonas(b, _zona("Centro de B", "barrio", LAT, LNG, 1))
    async with _scope(b) as s:
        zona_b = (await s.execute(text("select id from pack_inmobiliario_zonas where tenant_id = :t"), {"t": b})).scalar()
    with pytest.raises(IntegrityError):
        await _inmueble(a, zona_id=zona_b, lat=LAT + 2)


async def test_las_tablas_tienen_rls_forzada() -> None:
    async with _scope(None) as s:
        filas = list(
            await s.execute(
                text("select relname, relrowsecurity, relforcerowsecurity from pg_class where relname in ('pack_inmobiliario_zonas', 'pack_inmobiliario_geocache')")
            )
        )
    assert len(filas) == 2 and all(f[1] and f[2] for f in filas)


# ------------------------------------------------------------------------------------------------ importación de OSM
def _overpass() -> dict[str, Any]:
    def tramo(*pts: tuple[float, float]) -> dict[str, Any]:
        return {"type": "way", "role": "outer", "geometry": [{"lat": la, "lon": lo} for la, lo in pts]}

    return {
        "elements": [
            {  # un barrio cuyo contorno viene en dos tramos que hay que unir
                "type": "relation", "id": 7, "tags": {"name": "Centro", "boundary": "administrative", "admin_level": "10", "alt_name": "El Centro"},
                "members": [
                    tramo((5.06, -75.52), (5.06, -75.51), (5.07, -75.51)),
                    {**tramo((5.07, -75.51), (5.07, -75.52), (5.06, -75.52)), "type": "way"},
                ],
            },
            {"type": "way", "id": 8, "tags": {"name": "Palermo", "place": "neighbourhood"},
             "geometry": [{"lat": 5.05, "lon": -75.50}, {"lat": 5.05, "lon": -75.49}, {"lat": 5.06, "lon": -75.49}, {"lat": 5.05, "lon": -75.50}]},
            {"type": "node", "id": 9, "lat": 5.0, "lon": -75.0, "tags": {"name": "Solo nodo", "place": "neighbourhood"}},
            {"type": "relation", "id": 10, "tags": {"name": "Abierta", "place": "suburb"}, "members": [tramo((5.0, -75.0), (5.1, -75.0))]},
        ]
    }


def test_el_parseo_une_tramos_y_descarta_lo_que_no_cierra() -> None:
    from pack_inmobiliario.zonas import parsear_overpass_zonas

    zonas = {z.nombre: z for z in parsear_overpass_zonas(_overpass())}
    assert set(zonas) == {"Centro", "Palermo"}
    assert zonas["Centro"].tipo == "barrio" and zonas["Centro"].alias == ("el centro",)
    assert zonas["Centro"].wkt.startswith("MULTIPOLYGON(((")


async def test_importar_zonas_escribe_sin_duplicar_asigna_zona_a_los_inmuebles_y_retira_sin_borrar() -> None:
    from pack_inmobiliario import zonas

    from core.shared.tenant import tenant_scope

    a = await _negocio()
    inmueble = await _inmueble(a, lat=5.065, lng=-75.515)
    llamadas: list[Any] = []

    async def descargar(bbox: Any) -> Any:
        llamadas.append(bbox)
        return zonas.parsear_overpass_zonas(_overpass())

    async with tenant_scope(a):
        r1 = await zonas.importar_zonas_negocio(descargar)
        r2 = await zonas.importar_zonas_negocio(descargar)
    assert r1.escritas == 2 and r2.escritas == 2 and len(llamadas) == 2
    async with _scope(a) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_zonas where tenant_id = :t and deleted_at is null"), {"t": a})).scalar() == 2
    assert await _zona_de(a, inmueble) is not None

    async def solo_palermo(bbox: Any) -> Any:
        return [z for z in zonas.parsear_overpass_zonas(_overpass()) if z.nombre == "Palermo"]

    async with tenant_scope(a):
        r3 = await zonas.importar_zonas_negocio(solo_palermo)
    assert r3.retiradas == 1
    async with _scope(a) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_zonas where tenant_id = :t"), {"t": a})).scalar() == 2  # una retirada, no borrada


async def test_si_overpass_falla_no_se_toca_nada() -> None:
    from pack_inmobiliario import zonas
    from pack_inmobiliario.cercanias import ErrorDescarga

    from core.shared.tenant import tenant_scope

    a = await _negocio()
    await _inmueble(a)

    async def cae(bbox: Any) -> Any:
        raise ErrorDescarga("Overpass respondió 429")

    async with tenant_scope(a):
        r = await zonas.importar_zonas_negocio(cae)
    assert r.escritas == 0 and r.omitidas == ["Manizales"]


# ------------------------------------------------------------------------------------------------ seed del piloto
async def test_el_seed_de_zonas_de_manizales_asigna_zona_y_ofrece_lista_donde_hay_ambiguedad(
    geocodificador: dict[str, Any],
) -> None:
    from pack_inmobiliario import seed, ubicacion

    from core.shared.tenant import tenant_scope

    a = await _negocio()
    inmueble = await _inmueble(a, lat=5.0617, lng=-75.5303)  # Chipre
    async with tenant_scope(a):
        assert await seed.sembrar_zonas_piloto() == await seed.sembrar_zonas_piloto()  # idempotente
        chipre = await ubicacion.resolver_texto("Chipre", ciudad="Manizales", usar_geocodificador=False)
        villamaria = await ubicacion.resolver_texto("Villamaria", ciudad="Manizales", usar_geocodificador=False)
        centro = await ubicacion.resolver_texto("el centro", ciudad="Manizales", usar_geocodificador=False)
    async with _scope(a) as s:
        nombre = (await s.execute(text("select nombre from pack_inmobiliario_zonas where id = :z"), {"z": await _zona_de(a, inmueble)})).scalar()
        total = (await s.execute(text("select count(*) from pack_inmobiliario_zonas where tenant_id = :t"), {"t": a})).scalar()
    assert nombre == "Chipre" and total == 12
    assert [c.nombre for c in chipre.candidatos] == ["Chipre"]
    assert sorted((c.nombre, c.tipo) for c in villamaria.candidatos) == [("Villamaría", "barrio"), ("Villamaría", "municipio")]
    assert [c.nombre for c in centro.candidatos][:1] == ["Centro"]


async def test_el_cron_anula_lo_vencido_de_todos_los_negocios_y_no_cachea_direcciones_exactas(
    geocodificador: dict[str, Any],
) -> None:
    from pack_inmobiliario import ubicacion

    a = await _negocio()
    async with _scope(a):
        await ubicacion.resolver_texto("Unicentro", ciudad="Manizales")
    async with _scope(a) as s:
        await s.execute(text("update pack_inmobiliario_geocache set expira_at = now() - interval '1 minute' where tenant_id = :t"), {"t": a})
    assert await ubicacion.expirar_geocache_todos() >= 1
    assert all(f[4] is not None for f in await _cache(a))
    # una dirección de casa (precisión exacta) no se retiene
    assert await _cache(await _negocio()) == []
    b = await _negocio()
    geocodificador["precision"] = "exacta"
    async with _scope(b):
        await ubicacion.resolver_texto("Cl 72 # 10-34", ciudad="Manizales")
    assert await _cache(b) == []
