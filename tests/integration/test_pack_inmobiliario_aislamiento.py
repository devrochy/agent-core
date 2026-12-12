"""Pack inmobiliario, inventario geoespacial (ADR-0156 §1, HU-INMO-10) contra el stack real.

Criterios de aceptación de la HU:
- Aislamiento: dos negocios con inmuebles, uno nunca ve los del otro (genérico sobre TODAS las `pack_inmobiliario_%`).
- Únicos por negocio: la misma persona es asesor en dos inmobiliarias; todo UNIQUE/PK empieza por `tenant_id`.
- Geometría: `geom` sale del trigger y entra al GIST `(tenant_id, geom)`.
- Coherencia: un inmueble en arriendo sin canon no se publica (CHECK).
Más: RLS forzada con policy y `nullif`, grants sin DELETE, FK compuesta, sin borrado físico, EXPLAIN como `app_runtime`.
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
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

pytestmark = [
    pytest.mark.aislamiento,  # subconjunto de las PRs a develop (ADR-0120)
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

PREFIJO = "pack_inmobiliario_"


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    """Sesión del runtime (`app_runtime`, RLS) dentro del negocio `tid` (o sin negocio)."""
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"inmo-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :name, :slug)"),
            {"id": tid, "name": f"Inmobiliaria {slug}", "slug": slug},
        )
        await session.commit()
    return tid


async def _administrador(*negocios: uuid.UUID) -> uuid.UUID:
    """Un administrador real asociado a cada negocio dado (`tenant_user` no lleva RLS)."""
    from core.db.session import get_session

    admin = uuid.uuid4()
    async with get_session() as session:
        await session.execute(
            text("insert into admins (id, email, password_hash) values (:id, :e, 'x')"),
            {"id": admin, "e": f"{admin}@inmo.test"},
        )
        for tid in negocios:
            await session.execute(
                text("insert into tenant_user (id, tenant_id, admin_id, role) values (:i, :t, :a, 'owner')"),
                {"i": uuid.uuid4(), "t": tid, "a": admin},
            )
        await session.commit()
    return admin


async def _inmueble(tid: uuid.UUID, **extra: Any) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    datos: dict[str, Any] = {
        "codigo": f"T-{uuid.uuid4().hex[:6]}",
        "operacion": "arriendo",
        "tipo": "apartamento",
        "canon_mensual": Decimal("1500000"),
        "lat": 5.0689,
        "lng": -75.5174,
    }
    datos.update(extra)
    async with _scope(tid) as s:
        inmueble = Inmueble(**datos)
        s.add(inmueble)
        await s.flush()
        return inmueble.id


async def _carpeta(tid: uuid.UUID, inmueble: uuid.UUID) -> str:
    async with _scope(tid) as s:
        slug = (await s.execute(text("select slug from tenants where id = :t"), {"t": tid})).scalar_one()
    return f"{slug}/inmuebles/{inmueble}/"


SOLO_LECTURA = {"pack_inmobiliario_precio_historial"}


async def _tablas() -> list[str]:
    async with _scope(None) as s:
        filas = await s.execute(
            text("select tablename from pg_tables where schemaname = 'public' and tablename like :p order by 1"),
            {"p": f"{PREFIJO}%"},
        )
        return [f[0] for f in filas]


async def test_el_pack_tiene_sus_tablas() -> None:
    """Las del inventario (HU-INMO-10) y las de puntos de interés (HU-INMO-13); cada HU nueva suma las suyas."""
    assert {
        "pack_inmobiliario_asesores",
        "pack_inmobiliario_captaciones",
        "pack_inmobiliario_inmuebles",
        "pack_inmobiliario_medios",
        "pack_inmobiliario_pois",
        "pack_inmobiliario_cercanias",
        "pack_inmobiliario_zonas",
        "pack_inmobiliario_geocache",
        "pack_inmobiliario_oportunidades",
        "pack_inmobiliario_oportunidad_eventos",
        "pack_inmobiliario_contratos",
        "pack_inmobiliario_contrato_cargos",
        "pack_inmobiliario_busquedas",
        "pack_inmobiliario_ajustes_canon",
        "pack_inmobiliario_cma_calculos",
        "pack_inmobiliario_cma_comparables",
        "pack_inmobiliario_recomendaciones",
        "pack_inmobiliario_perfiles_busqueda",
        "pack_inmobiliario_visitas",
        "pack_inmobiliario_precio_historial",
    } <= set(await _tablas())


async def test_rls_habilitada_forzada_y_con_policy_en_todas_las_tablas() -> None:
    tablas = await _tablas()
    async with _scope(None) as s:
        filas = (
            await s.execute(
                text(
                    "select c.relname, c.relrowsecurity, c.relforcerowsecurity, p.qual, p.with_check "
                    "from pg_class c left join pg_policies p "
                    "  on p.tablename = c.relname and p.policyname = 'tenant_isolation' "
                    "where c.relname = any(:t) and c.relkind = 'r'"
                ),
                {"t": tablas},
            )
        ).all()
    assert {f[0] for f in filas} == set(tablas)
    for nombre, habilitada, forzada, qual, with_check in filas:
        assert habilitada and forzada, nombre
        for expr in (qual, with_check):
            assert expr is not None, nombre
            plano = " ".join(expr.split())
            assert "tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid" in plano, (
                nombre,
                plano,
            )


async def test_app_runtime_sin_delete_ni_truncate() -> None:
    async with _scope(None) as s:
        for tabla in await _tablas():
            permisos = (
                await s.execute(
                    text(
                        "select has_table_privilege('app_runtime', :t, 'SELECT'), "
                        "has_table_privilege('app_runtime', :t, 'INSERT'), "
                        "has_table_privilege('app_runtime', :t, 'UPDATE'), "
                        "has_table_privilege('app_runtime', :t, 'DELETE'), "
                        "has_table_privilege('app_runtime', :t, 'TRUNCATE')"
                    ),
                    {"t": tabla},
                )
            ).one()
            # El historial de precio (HU-INMO-39) solo lo escribe su trigger SECURITY DEFINER: el runtime únicamente lee.
            esperado = (True, False, False, False, False) if tabla in SOLO_LECTURA else (True, True, True, False, False)
            assert tuple(permisos) == esperado, tabla


async def test_pk_unique_e_indices_empiezan_por_tenant_id() -> None:
    """Postgres evalúa UNIQUE/PK/EXCLUDE ignorando RLS: uno global revelaría datos de otro negocio."""
    async with _scope(None) as s:
        filas = (
            await s.execute(
                text(
                    "select t.relname, i.relname, am.amname, a.attname, x.indisprimary, x.indisunique "
                    "from pg_index x "
                    "join pg_class t on t.oid = x.indrelid "
                    "join pg_class i on i.oid = x.indexrelid "
                    "join pg_am am on am.oid = i.relam "
                    "join pg_attribute a on a.attrelid = t.oid and a.attnum = x.indkey[0] "
                    "where t.relname = any(:t)"
                ),
                {"t": await _tablas()},
            )
        ).all()
    assert filas
    for tabla, indice, _metodo, primera, _es_pk, es_unico in filas:
        assert primera == "tenant_id", (tabla, indice, es_unico)
    # Y los únicos de negocio son parciales: se pueden reutilizar tras el borrado lógico.
    async with _scope(None) as s:
        definiciones = (
            await s.execute(
                text("select indexname, indexdef from pg_indexes where tablename = any(:t) and indexdef like '%UNIQUE%'"),
                {"t": await _tablas()},
            )
        ).all()
    for nombre, definicion in definiciones:
        if nombre.startswith("uq_") and not definicion.endswith("(tenant_id, id)"):
            # `oportunidad_eventos` es append-only: sin `deleted_at`, su único es parcial por la clave de idempotencia.
            # `contrato_cargos` es un espejo sin borrado lógico: su único es por el id del cargo del proveedor (HU-INMO-23).
            # `recomendaciones` no se borra: su único es por (búsqueda, inmueble), una fila por inmueble mostrado (HU-INMO-15).
            assert (
                "deleted_at IS NULL" in definicion
                or "es_portada" in definicion
                or "dedupe_key IS NOT NULL" in definicion
                or nombre == "uq_pack_inmobiliario_contrato_cargos_cargo"
                # `ajustes_canon` no tiene borrado lógico: su único exime a los descartados (HU-INMO-24).
                or nombre == "uq_pack_inmobiliario_ajustes_canon_aniversario"
                or nombre == "uq_pack_inmobiliario_recomendaciones_busqueda_inmueble"
            ), nombre


async def test_aislamiento_dos_negocios_nunca_ven_lo_del_otro_en_ninguna_tabla() -> None:
    a, b = await _negocio(), await _negocio()
    from pack_inmobiliario import cercanias, zonas
    from pack_inmobiliario.models import (
        AjusteCanon,
        Asesor,
        Busqueda,
        Captacion,
        Cercania,
        CmaCalculo,
        CmaComparable,
        Contrato,
        ContratoCargo,
        Geocache,
        Inmueble,
        Medio,
        Oportunidad,
        OportunidadEvento,
        PerfilBusqueda,
        Recomendacion,
        Visita,
    )

    from core.db.models import Customer

    ids: dict[uuid.UUID, uuid.UUID] = {}
    for tid in (a, b):
        admin = await _administrador(tid)
        ids[tid] = await _inmueble(tid)
        # Un cambio de precio de un inmueble publicado: el trigger deja la fila del historial (HU-INMO-39).
        async with _scope(tid) as s:
            await s.execute(text("update pack_inmobiliario_inmuebles set estado_comercial = 'publicado' where id = :i"), {"i": ids[tid]})
            await s.execute(text("update pack_inmobiliario_inmuebles set canon_mensual = 1400000 where id = :i"), {"i": ids[tid]})
        async with _scope(tid) as s:
            s.add(Medio(inmueble_id=ids[tid], tipo="foto", storage_key="x/1.jpg", es_portada=True))
            s.add(Asesor(admin_id=admin))
            s.add(Captacion(datos={"tipo": "casa"}, estado="enviada"))
        # Un punto de interés y una cercanía por negocio (HU-INMO-13).
        async with _scope(tid):
            await cercanias.escribir_pois([cercanias.PoiOsm("colegio", "Colegio", 5.069, -75.517, "node/1")], ciudad=None)
        async with _scope(tid) as s:
            s.add(Cercania(inmueble_id=ids[tid], categoria="colegio"))
        # Una zona y una consulta de geocodificación por negocio (HU-INMO-12).
        async with _scope(tid):
            await zonas.escribir_zonas(
                [zonas.ZonaOsm("Centro", "barrio", "MULTIPOLYGON(((-75.52 5.06,-75.51 5.06,-75.51 5.07,-75.52 5.06)))", "relation/1")],
                ciudad=None,
            )
        async with _scope(tid) as s:
            s.add(Geocache(consulta_hmac="h" * 64, proveedor="locationiq", candidatos=[], expira_at=datetime.now(UTC) + timedelta(days=1)))
        # Una oportunidad y su historia por negocio (HU-INMO-20).
        async with _scope(tid) as s:
            cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}")
            s.add(cliente)
            await s.flush()
            oportunidad = Oportunidad(customer_id=cliente.id, tipo="compra")
            s.add(oportunidad)
            await s.flush()
            s.add(OportunidadEvento(oportunidad_id=oportunidad.id, tipo="creada", actor="sistema"))
            # Un contrato y un cargo espejo por negocio (HU-INMO-23).
            contrato = Contrato(
                inmueble_id=ids[tid],
                arrendatario_customer_id=cliente.id,
                canon=Decimal("1500000"),
                dia_pago=5,
                fecha_inicio=datetime.now(UTC).date(),
            )
            s.add(contrato)
            await s.flush()
            s.add(ContratoCargo(contrato_id=contrato.id, charge_id=uuid.uuid4(), periodo="2026-12", monto=Decimal("1500000")))
            # Un ajuste de canon por negocio (HU-INMO-24).
            s.add(
                AjusteCanon(
                    contrato_id=contrato.id,
                    canon_anterior=Decimal("1500000"),
                    canon_nuevo=Decimal("1578000"),
                    ipc_aplicado=Decimal("5.2"),
                    tope_calculado=Decimal("1578000"),
                    fecha_efectiva=datetime.now(UTC).date(),
                )
            )

        # Una búsqueda por negocio (HU-INMO-14).
        async with _scope(tid) as s:
            busqueda = Busqueda(parametros={"operacion": "arriendo"}, total_resultados=0, latencia_ms=3)
            s.add(busqueda)
            await s.flush()
            # Una recomendación por negocio (HU-INMO-15).
            s.add(Recomendacion(busqueda_id=busqueda.id, inmueble_id=ids[tid], posicion=1, score=Decimal("0.8")))
        # Un perfil de búsqueda por negocio (HU-INMO-16).
        async with _scope(tid) as s:
            s.add(PerfilBusqueda(customer_id=uuid.uuid4(), operacion="arriendo"))
        # Una visita por negocio (HU-INMO-19).
        async with _scope(tid) as s:
            ahora = datetime.now(UTC)
            s.add(
                Visita(
                    inmueble_id=ids[tid],
                    customer_id=uuid.uuid4(),
                    reserva_ref=uuid.uuid4().hex,
                    inicio=ahora,
                    fin=ahora + timedelta(minutes=45),
                )
            )
        # Un cálculo de precio sugerido con un comparable por negocio (HU-INMO-33).
        async with _scope(tid) as s:
            calculo = CmaCalculo(inmueble_id=ids[tid], operacion="arriendo", n_comparables=1)
            s.add(calculo)
            await s.flush()
            s.add(CmaComparable(cma_id=calculo.id, inmueble_id=ids[tid], puntaje=Decimal("80")))
    inmueble_a = ids[a]

    for tid, ajeno in ((a, b), (b, a)):
        async with _scope(tid) as s:
            for tabla in await _tablas():
                propias = (await s.execute(text(f"select count(*) from {tabla}"))).scalar_one()
                ajenas = (
                    await s.execute(text(f"select count(*) from {tabla} where tenant_id = :o"), {"o": ajeno})
                ).scalar_one()
                assert ajenas == 0, tabla
                assert propias == 1, tabla
    # La consulta del ORM tampoco cruza, ni por id conocido.
    async with _scope(b) as s:
        assert (await s.execute(select(Inmueble).where(Inmueble.id == inmueble_a))).first() is None
    # Sin negocio, falla cerrado: 0 filas.
    async with _scope(None) as s:
        for tabla in await _tablas():
            assert (await s.execute(text(f"select count(*) from {tabla}"))).scalar_one() == 0, tabla


async def test_sin_negocio_no_inserta_ni_inserta_en_otro() -> None:
    a, b = await _negocio(), await _negocio()
    async with _scope(None) as s:
        with pytest.raises(DBAPIError):
            await s.execute(
                text("insert into pack_inmobiliario_asesores (id, tenant_id, admin_id) values (:i, :t, :a)"),
                {"i": uuid.uuid4(), "t": a, "a": uuid.uuid4()},
            )
    # Con el scope de A no se puede escribir una fila de B (WITH CHECK).
    async with _scope(a) as s:
        with pytest.raises(DBAPIError):
            await s.execute(
                text("insert into pack_inmobiliario_asesores (id, tenant_id, admin_id) values (:i, :t, :a)"),
                {"i": uuid.uuid4(), "t": b, "a": uuid.uuid4()},
            )


async def test_la_misma_persona_es_asesor_en_dos_inmobiliarias() -> None:
    from pack_inmobiliario import inventario
    from pack_inmobiliario.models import Asesor

    a, b = await _negocio(), await _negocio()
    admin = await _administrador(a, b)
    async with _scope(a):
        id_a = await inventario.registrar_asesor(admin)
    async with _scope(b):
        id_b = await inventario.registrar_asesor(admin)
    assert id_a != id_b
    # Dentro del mismo negocio, registrarlo de nuevo es idempotente (no duplica).
    async with _scope(a):
        assert await inventario.registrar_asesor(admin, orden_rotacion=3) == id_a
        assert [x.id for x in await inventario.listar_asesores()] == [id_a]
    # El UNIQUE de BD (sin pasar por el servicio) también lo impide dentro del negocio y lo permite entre negocios.
    with pytest.raises(IntegrityError):
        async with _scope(a) as s:
            s.add(Asesor(admin_id=admin))
            await s.flush()


async def test_un_administrador_de_otro_negocio_no_puede_ser_asesor() -> None:
    from pack_inmobiliario import inventario

    a, b = await _negocio(), await _negocio()
    ajeno = await _administrador(b)
    async with _scope(a):
        with pytest.raises(inventario.InventarioError) as exc:
            await inventario.registrar_asesor(ajeno)
    assert exc.value.codigo == "administrador_ajeno"


async def test_geom_se_calcula_por_trigger_y_el_gist_empieza_por_tenant() -> None:
    a = await _negocio()
    con_pin = await _inmueble(a, lat=5.0689, lng=-75.5174)
    sin_pin = await _inmueble(a, lat=None, lng=None)
    async with _scope(a) as s:
        fila = (
            await s.execute(
                text("select ST_Y(geom::geometry), ST_X(geom::geometry) from pack_inmobiliario_inmuebles where id = :i"),
                {"i": con_pin},
            )
        ).one()
        assert (round(fila[0], 4), round(fila[1], 4)) == (5.0689, -75.5174)
        assert (
            await s.execute(text("select geom from pack_inmobiliario_inmuebles where id = :i"), {"i": sin_pin})
        ).scalar_one() is None
        # Al mover el pin, el trigger recalcula.
        await s.execute(
            text("update pack_inmobiliario_inmuebles set lat = 5.0, lng = -75.0 where id = :i"), {"i": con_pin}
        )
        movido = (
            await s.execute(
                text("select ST_Y(geom::geometry) from pack_inmobiliario_inmuebles where id = :i"), {"i": con_pin}
            )
        ).scalar_one()
        assert round(movido, 4) == 5.0
        definicion = (
            await s.execute(
                text("select indexdef from pg_indexes where indexname = 'ix_pack_inmobiliario_inmuebles_geom'")
            )
        ).scalar_one()
    assert "USING gist (tenant_id, geom)" in definicion


async def test_coherencia_arriendo_sin_canon_no_se_publica() -> None:
    from pack_inmobiliario import inventario

    a = await _negocio()
    async with _scope(a):
        sin_canon = await inventario.crear_inmueble(
            {"codigo": "X-1", "operacion": "arriendo", "tipo": "apartamento"},
            config=_config(),
        )
        with pytest.raises(inventario.InventarioError) as exc:
            await inventario.cambiar_estado(sin_canon, "publicado")
        assert exc.value.codigo == "precio_incoherente"
        # Con el canon, sí; y venta_arriendo exige los dos precios.
        await inventario.actualizar_inmueble(sin_canon, {"canon_mensual": Decimal("1200000")}, config=_config())
        await inventario.cambiar_estado(sin_canon, "publicado")
        ambos = await inventario.crear_inmueble(
            {"codigo": "X-2", "operacion": "venta_arriendo", "tipo": "casa", "canon_mensual": Decimal("2000000")},
            config=_config(),
        )
        with pytest.raises(inventario.InventarioError):
            await inventario.cambiar_estado(ambos, "publicado")


async def test_checks_de_datos_en_la_base() -> None:
    a = await _negocio()
    for malo in (
        {"operacion": "permuta"},
        {"canon_mensual": Decimal("-1")},
        {"area_construida_m2": Decimal("0")},
        {"estrato": 7},
        {"lat": 5.0, "lng": None},
        {"lat": 95.0, "lng": 10.0},
        {"estado_comercial": "inventado"},
    ):
        with pytest.raises(IntegrityError):
            await _inmueble(a, **malo)


async def test_codigo_unico_por_negocio_y_retirar_no_borra() -> None:
    from pack_inmobiliario import inventario

    a, b = await _negocio(), await _negocio()
    await _inmueble(a, codigo="MZL-1")
    await _inmueble(b, codigo="MZL-1")  # otro negocio: se acepta
    with pytest.raises(IntegrityError):
        await _inmueble(a, codigo="MZL-1")
    async with _scope(a):
        [existente] = await inventario.listar_inmuebles()
        await inventario.retirar_inmueble(existente.id)
        assert await inventario.listar_inmuebles() == []  # no sale en el listado por defecto
        [retirado] = await inventario.listar_inmuebles(estado="retirado")  # pero sigue ahí para el historial
        assert retirado.id == existente.id


async def test_asesor_propietario_y_video_ajenos_se_rechazan() -> None:
    from pack_inmobiliario import inventario

    a, b = await _negocio(), await _negocio()
    ajeno = await _administrador(b)
    cliente_b = uuid.uuid4()
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(b):
        async with get_session() as s:
            await s.execute(
                text("insert into customers (id, tenant_id, channel, external_id) values (:i, :t, 'whatsapp', :e)"),
                {"i": cliente_b, "t": b, "e": f"57{uuid.uuid4().int % 10**9}"},
            )
    base = {"codigo": "A-1", "operacion": "arriendo", "tipo": "apartamento"}
    async with _scope(a):
        with pytest.raises(inventario.InventarioError) as exc:
            await inventario.crear_inmueble({**base, "asesor_admin_id": ajeno}, config=_config())
        assert exc.value.codigo == "administrador_ajeno"
        with pytest.raises(inventario.InventarioError) as exc:
            await inventario.crear_inmueble({**base, "propietario_customer_id": cliente_b}, config=_config())
        assert exc.value.codigo == "cliente_inexistente"
        with pytest.raises(inventario.InventarioError) as exc:
            await inventario.crear_inmueble({**base, "captacion_id": uuid.uuid4()}, config=_config())
        assert exc.value.codigo == "campo_no_editable"
        propio = await inventario.crear_inmueble(base, config=_config())
        with pytest.raises(inventario.InventarioError) as exc:
            await inventario.agregar_medio(propio, tipo="video_url", storage_key="otro-negocio/inmuebles/x/a.jpg")
        assert exc.value.codigo == "video_invalido"
        await inventario.agregar_medio(propio, tipo="video_url", storage_key="https://youtu.be/abc")


async def test_fk_compuesta_rechaza_un_medio_de_un_inmueble_ajeno() -> None:
    from pack_inmobiliario.models import Medio

    a, b = await _negocio(), await _negocio()
    ajeno = await _inmueble(b)
    with pytest.raises(IntegrityError):
        async with _scope(a) as s:
            s.add(Medio(inmueble_id=ajeno, tipo="foto", storage_key="x.jpg"))
            await s.flush()


async def test_una_sola_portada_viva_por_inmueble() -> None:
    from pack_inmobiliario import inventario

    a = await _negocio()
    inmueble = await _inmueble(a)
    async with _scope(a):
        carpeta = await _carpeta(a, inmueble)
        await inventario.agregar_medio(inmueble, tipo="foto", storage_key=f"{carpeta}a.jpg", es_portada=True)
        await inventario.agregar_medio(inmueble, tipo="foto", storage_key=f"{carpeta}b.jpg")
        with pytest.raises(inventario.InventarioError):
            await inventario.agregar_medio(inmueble, tipo="foto", storage_key=f"{carpeta}c.jpg", es_portada=True)
        # Un archivo de otra carpeta (otro negocio, otro inmueble o con `..`) no se acepta.
        for ajena in ("otro-negocio/inmuebles/x/a.jpg", f"{carpeta}../../b/a.jpg", "/etc/passwd"):
            with pytest.raises(inventario.InventarioError) as exc:
                await inventario.agregar_medio(inmueble, tipo="foto", storage_key=ajena)
            assert exc.value.codigo == "archivo_ajeno"


async def test_el_seed_del_piloto_siembra_250_inmuebles_y_4_asesores_de_forma_idempotente() -> None:
    from pack_inmobiliario import inventario
    from pack_inmobiliario.seed import sembrar_piloto

    a, b = await _negocio(), await _negocio()
    admins = [await _administrador(a) for _ in range(4)]
    await sembrar_piloto(a, admins)
    await sembrar_piloto(a, admins)  # idempotente
    async with _scope(a):
        inmuebles = await inventario.listar_inmuebles(limite=200)
        total = len(inmuebles) + len(await inventario.listar_inmuebles(limite=200, desplazamiento=200))
        assert total == 250
        assert len(await inventario.listar_asesores()) == 4
        assert len(await inventario.listar_inmuebles(operacion="arriendo", limite=200)) == 180
        assert len(await inventario.listar_inmuebles(operacion="venta", limite=200)) == 70
    async with _scope(b):
        assert await inventario.listar_inmuebles() == []
    # Sin administradores no siembra nada.
    assert "sin administradores" in (await sembrar_piloto(b, []))[0]


async def test_explain_como_app_runtime_usa_el_indice_por_negocio() -> None:
    """EXPLAIN como `app_runtime` con `app.tenant_id` fijado (HU-INMO-10, DoD)."""
    a = await _negocio()
    admin = await _administrador(a)
    from pack_inmobiliario.seed import sembrar_piloto

    await sembrar_piloto(a, [admin])
    async with _scope(a) as s:
        await s.execute(text("analyze pack_inmobiliario_inmuebles"))
        plan = "\n".join(
            f[0]
            for f in await s.execute(
                text(
                    "explain select id from pack_inmobiliario_inmuebles "
                    "where tenant_id = :t and deleted_at is null "
                    "and ST_DWithin(geom, ST_SetSRID(ST_MakePoint(-75.51, 5.06), 4326)::geography, 1500)"
                ),
                {"t": a},
            )
        )
    # Medido: `ST_DWithin` no es LEAKPROOF, así que bajo RLS no entra como condición de índice (design.md «Rendimiento»).
    # El recorrido aceptado es por negocio (≤ 10⁴ inmuebles): el plan SIEMPRE parte de un índice cuya condición es
    # `tenant_id`, nunca de un recorrido de toda la tabla, y `ST_DWithin` queda como filtro.
    assert "Index Cond: (tenant_id = " in plan, plan
    assert "Seq Scan" not in plan, plan
    assert "st_dwithin" in plan.lower(), plan


def _config() -> Any:
    from pack_inmobiliario.config import InmobiliarioConfig

    return InmobiliarioConfig()
