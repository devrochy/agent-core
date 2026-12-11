"""HU-INMO-20 · oportunidades, asesores y leads, contra el stack real.

- Asignación: por zona, por rotación entre varios, saltando asesores dados de baja o desactivados; idempotente.
- Etapas: la visita confirmada mueve la oportunidad a «visita» y deja un evento; nunca retrocede; las cerradas son terminales.
- Historia append-only: el trigger rechaza UPDATE de cualquier columna que no sea `detalle`, DELETE y vaciado.
- Aislamiento: otro negocio no ve, no toca ni inserta oportunidades ajenas.
- Leads globales: el provider muestra la etapa y el asesor; el relevo (HU-INMO-07) prefiere al asesor de la oportunidad.
- Supresión: se vacía el detalle de la historia del titular.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]


@asynccontextmanager
async def _scope(tid: uuid.UUID) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"oport-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :n, :s)"), {"id": tid, "n": slug, "s": slug}
        )
        await session.commit()
    return tid


async def _administrador(*negocios: uuid.UUID, activo: bool = True) -> uuid.UUID:
    from core.db.session import get_session

    admin = uuid.uuid4()
    async with get_session() as session:
        await session.execute(
            text("insert into admins (id, email, password_hash, active) values (:id, :e, 'x', :a)"),
            {"id": admin, "e": f"{admin}@oport.test", "a": activo},
        )
        for tid in negocios:
            await session.execute(
                text("insert into tenant_user (id, tenant_id, admin_id, role) values (:i, :t, :a, 'colaborador')"),
                {"i": uuid.uuid4(), "t": tid, "a": admin},
            )
        await session.commit()
    return admin


async def _asesor(tid: uuid.UUID, *, zonas: tuple[uuid.UUID, ...] = (), orden: int = 0, activo: bool = True) -> uuid.UUID:
    from pack_inmobiliario import inventario

    admin = await _administrador(tid)
    async with _scope(tid) as s:
        await inventario.registrar_asesor(admin, zonas=zonas, operaciones=("venta", "arriendo"), orden_rotacion=orden)
        if not activo:
            await s.execute(text("update pack_inmobiliario_asesores set activo = false where admin_id = :a"), {"a": admin})
    return admin


async def _cliente(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer

    async with _scope(tid) as s:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}")
        s.add(cliente)
        await s.flush()
        return cliente.id


async def _crear(tid: uuid.UUID, cliente: uuid.UUID, tipo: str = "compra", **kw: Any) -> Any:
    from pack_inmobiliario import oportunidades

    async with _scope(tid):
        return await oportunidades.crear_oportunidad(cliente, tipo, **kw)


# ------------------------------------------------------------------------------------------------ asignación
async def test_asigna_al_asesor_de_la_zona() -> None:
    tid = await _negocio()
    chapinero, centro = uuid.uuid4(), uuid.uuid4()
    a_chapinero = await _asesor(tid, zonas=(chapinero,), orden=0)
    await _asesor(tid, zonas=(centro,), orden=1)
    op = await _crear(tid, await _cliente(tid), zona_id=chapinero)
    assert op.creada and op.etapa == "nuevo"
    assert op.asesor_admin_id == a_chapinero and op.motivo_asignacion == "zona"


async def test_rota_entre_varios_asesores_de_la_zona() -> None:
    tid = await _negocio()
    zona = uuid.uuid4()
    asesores = [await _asesor(tid, zonas=(zona,), orden=i) for i in range(3)]
    elegidos = [(await _crear(tid, await _cliente(tid), zona_id=zona)).asesor_admin_id for _ in range(6)]
    assert elegidos[:3] == asesores  # el que lleva más tiempo sin recibir va primero
    assert elegidos[3:] == asesores  # y la rotación da la vuelta en el mismo orden
    assert (await _crear(tid, await _cliente(tid), zona_id=zona)).motivo_asignacion == "rotacion"


async def test_zona_sin_asesor_cae_a_los_generalistas_y_luego_a_cualquiera() -> None:
    tid = await _negocio()
    generalista = await _asesor(tid, orden=0)
    otra = await _asesor(tid, zonas=(uuid.uuid4(),), orden=1)
    sin_zona = await _crear(tid, await _cliente(tid), zona_id=uuid.uuid4())
    assert sin_zona.asesor_admin_id == generalista
    # Sin generalistas, cualquiera que atienda la operación.
    tid2 = await _negocio()
    unico = await _asesor(tid2, zonas=(uuid.uuid4(),))
    assert (await _crear(tid2, await _cliente(tid2), zona_id=uuid.uuid4())).asesor_admin_id == unico
    assert otra != unico


async def test_salta_asesores_desactivados_o_de_baja_y_sin_asesor_queda_sin_asignar() -> None:
    tid = await _negocio()
    await _asesor(tid, activo=False)
    de_baja = await _administrador(tid, activo=False)
    from pack_inmobiliario import inventario

    async with _scope(tid):
        await inventario.registrar_asesor(de_baja)
    vigente = await _asesor(tid, orden=5)
    for _ in range(3):
        assert (await _crear(tid, await _cliente(tid))).asesor_admin_id == vigente
    tid2 = await _negocio()
    ninguno = await _crear(tid2, await _cliente(tid2))
    assert ninguno.asesor_admin_id is None and ninguno.motivo_asignacion == "sin_asesor"


async def test_alta_idempotente_por_cliente_y_tipo() -> None:
    tid = await _negocio()
    await _asesor(tid)
    cliente = await _cliente(tid)
    primera = await _crear(tid, cliente)
    segunda = await _crear(tid, cliente)
    assert primera.creada and not segunda.creada and primera.id == segunda.id
    otra = await _crear(tid, cliente, "arriendo")
    assert otra.id != primera.id


async def test_cliente_o_inmueble_ajeno_se_rechazan() -> None:
    from pack_inmobiliario.oportunidades import OportunidadError

    tid, otro = await _negocio(), await _negocio()
    ajeno = await _cliente(otro)
    with pytest.raises(OportunidadError) as exc:
        await _crear(tid, ajeno)
    assert exc.value.codigo == "cliente_inexistente"
    with pytest.raises(OportunidadError) as exc2:
        await _crear(tid, await _cliente(tid), inmueble_id=uuid.uuid4())
    assert exc2.value.codigo == "inmueble_inexistente"


# ------------------------------------------------------------------------------------------------ etapas
async def _eventos(tid: uuid.UUID, op_id: uuid.UUID) -> list[Any]:
    from pack_inmobiliario import oportunidades

    async with _scope(tid):
        return await oportunidades.eventos_de(op_id)


async def test_visita_confirmada_mueve_a_visita_y_deja_evento() -> None:
    from pack_inmobiliario import oportunidades

    tid = await _negocio()
    await _asesor(tid)
    cliente = await _cliente(tid)
    op = await _crear(tid, cliente)
    async with _scope(tid):
        v = await oportunidades.registrar_visita(cliente, dedupe_key="visita:abc")
        repetida = await oportunidades.registrar_visita(cliente, dedupe_key="visita:abc")
    assert v.id == op.id and v.etapa == "visita" and repetida.etapa == "visita"
    cambios = [e for e in await _eventos(tid, op.id) if e.tipo == "etapa"]
    assert len(cambios) == 1  # el reintento no duplica el evento
    assert (cambios[0].etapa_antes, cambios[0].etapa_despues) == ("nuevo", "visita")


async def test_visita_sin_oportunidad_la_crea_y_nunca_retrocede() -> None:
    from pack_inmobiliario import oportunidades

    tid = await _negocio()
    asesor = await _asesor(tid)
    cliente = await _cliente(tid)
    async with _scope(tid):
        v = await oportunidades.registrar_visita(cliente)
        assert v.etapa == "visita" and v.asesor_admin_id == asesor
        await oportunidades.mover_etapa(v.id, "oferta", actor="asistente")
        despues = await oportunidades.registrar_visita(cliente)
        # El asistente tampoco la devuelve; una persona sí.
        atras = await oportunidades.mover_etapa(v.id, "contactado", actor="asistente")
        persona = await oportunidades.mover_etapa(v.id, "contactado", actor=f"admin:{asesor}")
    assert despues.etapa == "oferta" and atras.etapa == "oferta" and persona.etapa == "contactado"


async def test_cerrada_es_terminal_y_el_motivo_es_del_catalogo() -> None:
    from pack_inmobiliario import oportunidades
    from pack_inmobiliario.oportunidades import OportunidadError

    tid = await _negocio()
    op = await _crear(tid, await _cliente(tid))
    async with _scope(tid):
        with pytest.raises(OportunidadError) as invalida:
            await oportunidades.mover_etapa(op.id, "inventada")
        assert invalida.value.codigo == "etapa_invalida"
        with pytest.raises(OportunidadError) as motivo:
            await oportunidades.mover_etapa(op.id, "cerrado_perdido", motivo_perdida="porque sí, llamar a 3001234567")
        assert motivo.value.codigo == "motivo_invalido"
        cerrada = await oportunidades.mover_etapa(op.id, "cerrado_perdido", motivo_perdida="precio")
        assert cerrada.cerrada_at is not None and cerrada.motivo_perdida == "precio"
        with pytest.raises(OportunidadError) as terminal:
            await oportunidades.mover_etapa(op.id, "nuevo", actor=f"admin:{uuid.uuid4()}")
        assert terminal.value.codigo == "oportunidad_cerrada"
        # Cerrada, el cliente puede abrir otra del mismo tipo.
    assert (await _crear(tid, op.customer_id)).id != op.id


async def test_reasignar_exige_un_asesor_activo_del_negocio() -> None:
    from pack_inmobiliario import oportunidades
    from pack_inmobiliario.oportunidades import OportunidadError

    tid, otro = await _negocio(), await _negocio()
    a = await _asesor(tid, orden=0)
    b = await _asesor(tid, orden=1)
    ajeno = await _asesor(otro)
    op = await _crear(tid, await _cliente(tid))
    assert op.asesor_admin_id == a
    async with _scope(tid):
        nueva = await oportunidades.reasignar(op.id, b, actor=f"admin:{a}")
        assert nueva.asesor_admin_id == b
        with pytest.raises(OportunidadError) as exc:
            await oportunidades.reasignar(op.id, ajeno, actor=f"admin:{a}")
        assert exc.value.codigo == "asesor_invalido"
    tipos = [e.tipo for e in await _eventos(tid, op.id)]
    assert tipos == ["creada", "asignacion"]


# ------------------------------------------------------------------------------------------------ append-only
async def test_la_historia_es_append_only() -> None:
    tid = await _negocio()
    op = await _crear(tid, await _cliente(tid))
    for sentencia in (
        "update pack_inmobiliario_oportunidad_eventos set actor = 'sistema2'",
        "update pack_inmobiliario_oportunidad_eventos set etapa_despues = 'oferta'",
        "delete from pack_inmobiliario_oportunidad_eventos",
        "truncate pack_inmobiliario_oportunidad_eventos",
    ):
        with pytest.raises((DBAPIError, ProgrammingError)):
            async with _scope(tid) as s:
                await s.execute(text(sentencia))
    # Lo único permitido: anonimizar `detalle`.
    async with _scope(tid) as s:
        await s.execute(
            text("update pack_inmobiliario_oportunidad_eventos set detalle = '{}'::jsonb where oportunidad_id = :o"),
            {"o": op.id},
        )


# ------------------------------------------------------------------------------------------------ aislamiento
async def test_otro_negocio_no_ve_ni_toca_las_oportunidades() -> None:
    from pack_inmobiliario import oportunidades
    from pack_inmobiliario.oportunidades import OportunidadError

    a, b = await _negocio(), await _negocio()
    await _asesor(a)
    op = await _crear(a, await _cliente(a))
    async with _scope(b):
        with pytest.raises(OportunidadError) as exc:
            await oportunidades.obtener(op.id)
        assert exc.value.codigo == "oportunidad_inexistente"
        with pytest.raises(OportunidadError):
            await oportunidades.mover_etapa(op.id, "contactado")
        filas, total = await oportunidades.listar()
        assert filas == [] and total == 0
    async with _scope(b) as s:
        assert (await s.execute(text("select count(*) from pack_inmobiliario_oportunidades"))).scalar_one() == 0
        assert (await s.execute(text("select count(*) from pack_inmobiliario_oportunidad_eventos"))).scalar_one() == 0
    # La RLS impide escribir con el `tenant_id` de otro negocio.
    with pytest.raises((DBAPIError, ProgrammingError)):
        async with _scope(b) as s:
            await s.execute(
                text(
                    "insert into pack_inmobiliario_oportunidades (id, tenant_id, customer_id, tipo) "
                    "values (:i, :t, :c, 'compra')"
                ),
                {"i": uuid.uuid4(), "t": a, "c": op.customer_id},
            )


async def test_el_join_a_tenant_user_excluye_asesores_sin_membresia_en_el_negocio() -> None:
    from pack_inmobiliario import oportunidades
    from pack_inmobiliario.oportunidades import OportunidadError

    a, b = await _negocio(), await _negocio()
    # (a) admin miembro de A y B, pero asesor solo en B: crear en A queda sin asesor.
    from pack_inmobiliario import inventario

    compartido = await _administrador(a, b)
    async with _scope(b):
        await inventario.registrar_asesor(compartido)
    assert (await _crear(a, await _cliente(a))).asesor_admin_id is None
    # (b) asesor en A cuya membresía en A se quitó: la rotación y `reasignar` lo saltan.
    baja = await _asesor(a, orden=0)
    vigente = await _asesor(a, orden=1)
    async with _scope(a) as s:
        await s.execute(text("delete from tenant_user where tenant_id = :t and admin_id = :a"), {"t": a, "a": baja})
    op = await _crear(a, await _cliente(a))
    assert op.asesor_admin_id == vigente
    async with _scope(a):
        with pytest.raises(OportunidadError) as exc:
            await oportunidades.reasignar(op.id, baja, actor=f"admin:{vigente}")
    assert exc.value.codigo == "asesor_invalido"


async def test_la_rotacion_no_usa_asesores_de_otro_negocio() -> None:
    a, b = await _negocio(), await _negocio()
    ajeno = await _asesor(b)
    sin = await _crear(a, await _cliente(a))
    assert sin.asesor_admin_id is None and ajeno != sin.asesor_admin_id


# ------------------------------------------------------------------------------------------------ leads, relevo, supresión
async def test_el_provider_de_leads_muestra_etapa_y_asesor() -> None:
    from pack_inmobiliario import providers

    tid = await _negocio()
    asesor = await _asesor(tid)
    cliente, sin_oportunidad = await _cliente(tid), await _cliente(tid)
    op = await _crear(tid, cliente, "arriendo")
    from pack_inmobiliario import oportunidades

    async with _scope(tid):
        await oportunidades.mover_etapa(op.id, "contactado")
        valores = await providers._resolver([cliente, sin_oportunidad])
        filtrados = await providers._filter_query("inmo_etapa", "contactado")
        assert filtrados is not None
        from core.db.session import get_session

        async with get_session() as s:
            ids = set((await s.execute(filtrados)).scalars())
    assert valores[cliente]["inmo_etapa"] == "Contactado"
    assert valores[cliente]["inmo_interes"] == "Arriendo"
    assert valores[cliente]["inmo_asesor"] == f"{asesor}@oport.test"
    assert sin_oportunidad not in valores and ids == {cliente}


async def test_el_relevo_prefiere_al_asesor_de_la_oportunidad() -> None:
    from pack_inmobiliario.models import Inmueble
    from pack_inmobiliario.relevo import asesor_del_cliente

    tid = await _negocio()
    del_inmueble = await _administrador(tid)
    del_pipeline = await _asesor(tid)
    cliente = await _cliente(tid)
    async with _scope(tid) as s:
        s.add(
            Inmueble(
                codigo=f"O-{uuid.uuid4().hex[:6]}",
                operacion="arriendo",
                tipo="apartamento",
                canon_mensual=1500000,
                propietario_customer_id=cliente,
                asesor_admin_id=del_inmueble,
            )
        )
    async with _scope(tid) as s:
        assert await asesor_del_cliente(s, tid, cliente) == del_inmueble
    await _crear(tid, cliente)
    async with _scope(tid) as s:
        assert await asesor_del_cliente(s, tid, cliente) == del_pipeline


async def test_la_supresion_vacia_el_detalle_de_la_historia() -> None:
    from pack_inmobiliario import oportunidades
    from pack_inmobiliario.suprimir import suprimir_titular

    tid = await _negocio()
    cliente = await _cliente(tid)
    op = await _crear(tid, cliente)
    async with _scope(tid):
        await oportunidades.mover_etapa(op.id, "contactado", nota="llamó al 3001234567")
    resumen = await suprimir_titular(tid, cliente)
    assert resumen.tablas["pack_inmobiliario_oportunidad_eventos"] == 2
    assert all(e.detalle == {} for e in await _eventos(tid, op.id))
