"""HU-INMO-09 · supresión de los datos del titular en la vertical (ADR-0164), contra el stack real.

- Supresión: la acción del core anonimiza lo del pack, borra la memoria de trabajo de Redis de cada conversación del
  titular y deja en `audit_log` quién y qué packs (conteos, nunca datos).
- Aislamiento: el titular homónimo de otro negocio y las claves de otro negocio o de otra persona no se tocan.
- Append-only: el trigger `pack_inmobiliario_solo_anonimizar` solo permite la anonimización y rechaza todo lo demás.
- Un pack que falla no deshace a los demás.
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


@pytest.fixture(autouse=True)
def _solo_el_pack(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sin `plugin_manager.scan()`: escanear en este proceso cambiaría el registro de los tests que vienen después."""
    from pack_inmobiliario.module import InmobiliarioModule

    from core.plugin_manager import plugin_manager

    monkeypatch.setattr(plugin_manager, "list_modules", lambda: [InmobiliarioModule()])


@asynccontextmanager
async def _scope(tid: uuid.UUID | None) -> AsyncIterator[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            yield session


async def _negocio() -> uuid.UUID:
    from core.db.session import get_session

    tid, slug = uuid.uuid4(), f"supr-{uuid.uuid4().hex[:8]}"
    async with get_session() as session:
        await session.execute(
            text("insert into tenants (id, name, slug) values (:id, :n, :s)"), {"id": tid, "n": slug, "s": slug}
        )
        await session.commit()
    return tid


async def _titular(tid: uuid.UUID, *, conversaciones: int = 2) -> tuple[uuid.UUID, list[uuid.UUID]]:
    from core.db.models import Conversation, Customer

    async with _scope(tid) as s:
        cliente = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uuid.uuid4().hex[:10]}")
        s.add(cliente)
        await s.flush()
        ids = []
        for _ in range(conversaciones):
            c = Conversation(tenant_id=tid, customer_id=cliente.id, channel="whatsapp")
            s.add(c)
            await s.flush()
            ids.append(c.id)
        return cliente.id, ids


async def _inmueble(tid: uuid.UUID, propietario: uuid.UUID) -> uuid.UUID:
    from pack_inmobiliario.models import Inmueble

    async with _scope(tid) as s:
        inmueble = Inmueble(
            codigo=f"S-{uuid.uuid4().hex[:6]}",
            operacion="arriendo",
            tipo="apartamento",
            canon_mensual=Decimal("1500000"),
            propietario_customer_id=propietario,
        )
        s.add(inmueble)
        await s.flush()
        return inmueble.id


async def _captacion(tid: uuid.UUID, propietario: uuid.UUID) -> uuid.UUID:
    from pack_inmobiliario.models import Captacion

    async with _scope(tid) as s:
        captacion = Captacion(propietario_customer_id=propietario, estado="enviada", datos={"tipo": "casa"})
        s.add(captacion)
        await s.flush()
        return captacion.id


async def _propietario_de_captacion(tid: uuid.UUID, captacion: uuid.UUID) -> uuid.UUID | None:
    async with _scope(tid) as s:
        return (
            await s.execute(
                text("select propietario_customer_id from pack_inmobiliario_captaciones where id = :i"),
                {"i": captacion},
            )
        ).scalar_one()


async def _propietario(tid: uuid.UUID, inmueble: uuid.UUID) -> uuid.UUID | None:
    async with _scope(tid) as s:
        return (
            await s.execute(
                text("select propietario_customer_id from pack_inmobiliario_inmuebles where id = :i"), {"i": inmueble}
            )
        ).scalar_one()


async def test_la_supresion_anonimiza_y_borra_redis_de_cada_conversacion() -> None:
    from core.memory.supresion import suprimir_titular_del_negocio
    from core.memory.working import get_redis

    tid, otro = await _negocio(), await _negocio()
    cliente, conversaciones = await _titular(tid)
    ajeno, conv_ajena = await _titular(tid, conversaciones=1)
    homonimo = await _inmueble(otro, cliente)  # mismo customer_id en OTRO negocio (no debería existir, pero RLS manda)
    suyo, de_otra_persona = await _inmueble(tid, cliente), await _inmueble(tid, ajeno)
    captacion, captacion_ajena = await _captacion(tid, cliente), await _captacion(tid, ajeno)

    redis = get_redis()
    from pack_inmobiliario.suprimir import clave_redis

    claves = [clave_redis(tid, c, sufijo) for c in conversaciones for sufijo in ("destinos", "consulta_embedding", "ubicacion_candidatos", "ubicacion_confirmada", "geocodificaciones")]
    intactas = [f"inmo:{tid}:{conv_ajena[0]}:destinos", f"inmo:{otro}:{conversaciones[0]}:destinos"]
    for clave in claves + intactas:
        await redis.set(clave, "x")

    informe = await suprimir_titular_del_negocio(tid, cliente, actor="admin:prueba")

    assert informe["packs"]["pack_inmobiliario"] == {
        "tablas": {"pack_inmobiliario_inmuebles": 1, "pack_inmobiliario_captaciones": 1},
        "claves_redis": 10,
        "conservado": {},
    }
    assert informe["fallidos"] == {}
    assert await _propietario(tid, suyo) is None
    assert await _propietario(tid, de_otra_persona) == ajeno
    assert await _propietario(otro, homonimo) == cliente
    assert await _propietario_de_captacion(tid, captacion) is None  # se conserva la captación, sin el vínculo
    assert await _propietario_de_captacion(tid, captacion_ajena) == ajeno
    assert [await redis.exists(c) for c in claves] == [0] * 10
    assert [await redis.exists(c) for c in intactas] == [1, 1]
    await redis.delete(*intactas)

    # Idempotente: una segunda corrida no encuentra nada y no falla.
    again = await suprimir_titular_del_negocio(tid, cliente, actor="admin:prueba")
    assert again["packs"]["pack_inmobiliario"]["tablas"] == {
        "pack_inmobiliario_inmuebles": 0,
        "pack_inmobiliario_captaciones": 0,
    }

    async with _scope(tid) as s:
        auditoria = (
            await s.execute(text("select actor, input, output from audit_log where action = 'suprimir_titular'"))
        ).all()
    assert len(auditoria) == 2
    assert auditoria[0][0] == "admin:prueba"
    assert auditoria[0][1] == {"customer_id": str(cliente)}
    assert "pack_inmobiliario" in auditoria[0][2]["packs"]


async def test_un_pack_que_falla_no_deshace_a_los_demas(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.mcp.types import BaseModule
    from core.memory.supresion import suprimir_titular_del_negocio
    from core.plugin_manager import plugin_manager

    tid = await _negocio()
    cliente, _ = await _titular(tid)
    inmueble = await _inmueble(tid, cliente)

    class _Roto(BaseModule):
        id = "pack_roto_de_prueba"  # type: ignore[assignment]

        def on_activate(self, host: Any) -> None:
            return None

        async def suprimir_titular(self, tenant_id: Any, customer_id: Any) -> Any:
            raise RuntimeError("fallo del pack")

    roto = _Roto.__new__(_Roto)
    from pack_inmobiliario.module import InmobiliarioModule

    monkeypatch.setattr(plugin_manager, "list_modules", lambda: [roto, InmobiliarioModule()])

    informe = await suprimir_titular_del_negocio(tid, cliente, actor="admin:prueba")

    assert informe["fallidos"] == {"pack_roto_de_prueba": "RuntimeError"}
    assert "pack_inmobiliario" in informe["packs"]
    assert await _propietario(tid, inmueble) is None


# ------------------------------------------------------------------ trigger append-only
@asynccontextmanager
async def _tabla_append_only(*personales: str) -> AsyncIterator[Any]:
    """Tabla temporal con el trigger de la migración 0002 (las reales llegan con HU-INMO-18/20/33)."""
    args = ", ".join(f"'{c}'" for c in personales)
    async with _scope(None) as s:
        await s.execute(
            text("create temp table eventos_prueba (id int primary key, tipo text, monto numeric, banda jsonb, nota text) on commit drop")
        )
        await s.execute(
            text(
                "create trigger eventos_prueba_solo_anonimizar before update or delete on eventos_prueba "
                f"for each row execute function pack_inmobiliario_solo_anonimizar({args})"
            )
        )
        await s.execute(text("insert into eventos_prueba values (1, 'oferta', 500000, '{\"min\": 1}', 'hola')"))
        yield s


async def _rechaza(s: Any, sql: str) -> None:
    punto = await s.begin_nested()
    with pytest.raises(DBAPIError, match="append-only"):
        await s.execute(text(sql))
    await punto.rollback()


async def test_el_trigger_solo_permite_anonimizar_las_columnas_personales() -> None:
    async with _tabla_append_only("monto", "banda") as s:
        await s.execute(text("update eventos_prueba set monto = null where id = 1"))
        await s.execute(text("update eventos_prueba set banda = '{}'::jsonb where id = 1"))
        await s.execute(text("update eventos_prueba set monto = null, banda = null where id = 1"))  # idempotente
        fila = (await s.execute(text("select tipo, nota, monto, banda from eventos_prueba"))).one()
        assert tuple(fila) == ("oferta", "hola", None, None)


async def test_el_trigger_acepta_el_marcador_en_columnas_de_texto() -> None:
    async with _tabla_append_only("nota") as s:
        await s.execute(text("update eventos_prueba set nota = '[suprimido]' where id = 1"))
        assert (await s.execute(text("select nota from eventos_prueba"))).scalar_one() == "[suprimido]"


async def test_el_trigger_rechaza_todo_lo_demas() -> None:
    async with _tabla_append_only("monto") as s:
        await _rechaza(s, "update eventos_prueba set tipo = 'otra' where id = 1")  # columna no personal
        await _rechaza(s, "update eventos_prueba set monto = 999 where id = 1")  # personal, pero no es anonimizar
        await _rechaza(s, "update eventos_prueba set monto = null, nota = 'x' where id = 1")  # mezcla
        await _rechaza(s, "delete from eventos_prueba where id = 1")
        assert (await s.execute(text("select count(*) from eventos_prueba where monto = 500000"))).scalar_one() == 1


async def test_sin_columnas_personales_ningun_update_pasa() -> None:
    async with _tabla_append_only() as s:
        await _rechaza(s, "update eventos_prueba set monto = null where id = 1")


async def test_suprimir_un_cliente_de_otro_negocio_no_escribe_en_el_otro() -> None:
    from core.memory.supresion import suprimir_titular_del_negocio

    a, b = await _negocio(), await _negocio()
    cliente_b, _ = await _titular(b)
    inmueble_b = await _inmueble(b, cliente_b)

    informe = await suprimir_titular_del_negocio(a, cliente_b, actor="admin:prueba")

    assert informe["packs"]["pack_inmobiliario"]["tablas"] == {
        "pack_inmobiliario_inmuebles": 0,
        "pack_inmobiliario_captaciones": 0,
    }
    assert await _propietario(b, inmueble_b) == cliente_b


async def test_los_triggers_append_only_no_son_enable_always() -> None:
    """`purge_tenant` los apaga con `session_replication_role = replica`; un `ENABLE ALWAYS` lo bloquearía."""
    async with _tabla_append_only("monto") as s:
        estado = (
            await s.execute(text("select tgenabled from pg_trigger where tgname = 'eventos_prueba_solo_anonimizar'"))
        ).scalar_one()
        assert bytes(estado).decode() == "O" if not isinstance(estado, str) else estado == "O"
