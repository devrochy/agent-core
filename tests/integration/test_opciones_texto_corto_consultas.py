"""SPEC-40 · pista C2: el costo de un texto corto en un canal sin botones (seguimiento del arquitecto sobre #624).

Antes, todo texto corto de web/QR/Messenger/Instagram abría una sesión de BD y leía `tenants.settings` para ver la
bandera `opciones_directas.habilitada`, aunque el negocio nunca usara opciones. Ahora la bandera sale de la MISMA fila de
`tenants` que `handle_inbound` ya lee para el gate «negocio operativo» (sin caché: nada que invalidar ni que cruce
negocios), así que:

- bandera apagada → ni una consulta extra por mensaje;
- bandera encendida y el último saliente no es un menú → UNA consulta (el último saliente), sin `cargar_envio`;
- bandera encendida y menú vigente → dos (último saliente y envío).

Todo va por `handle_inbound` (la ruta real del consumer): las llamadas directas a `_handle_inbound_scoped` de los demás
tests no pasan por el gate y caen en la lectura de siempre. Requiere el stack local y `AGENT_CORE_INTEGRATION=1`.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from sqlalchemy import event
from test_opciones_envio import (  # noqa: F401  (fixtures y ayudas del envío)
    cola,
    negocios,
)
from test_opciones_menu_texto import (
    WEB,
    _abrir,
    _activaciones,
    _boton_de,
    _entrada,
    _menu_interactivo,
    crear_menu_de_texto,
)
from test_opciones_toque_entorno import (  # noqa: F401
    _bandera,
    _binding,
    _inmediato,
    herramienta,
)

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

LARGO = "x" * 140  # más largo que cualquier elección posible: ni se mira la bandera


# ---------------------------------------------------------------- ayudas
async def _por_el_gate(tid: uuid.UUID, cliente: str, contenido: str, **extra: Any) -> None:
    """Un mensaje (o un toque: `interactive_id`) por la ruta real del consumer (gate incluido)."""
    from core.orchestrator import consumer

    assert await consumer.handle_inbound(_entrada(tid, cliente, contenido, WEB, **extra)) == consumer.TURN_PROCESSED


@contextmanager
def _sentencias() -> Iterator[list[str]]:
    """Todas las sentencias SQL que ejecuta el proceso (el engine compartido), hasta salir.

    Cada medición arranca con la caché del interruptor global vacía (`kill_switch`, 5 s por
    proceso): si no, en un runner lento la caché vence entre una medición y otra y una de las dos
    lee `platform_kill_switch` y la otra no (flaky visto en agent-core#880, 2026-11-22)."""
    from core.db.session import get_engine
    from core.shared import kill_switch

    kill_switch.invalidar()
    vistas: list[str] = []

    def _anota(_conn: Any, _cursor: Any, statement: str, *_a: Any) -> None:
        vistas.append(statement)

    motor = get_engine().sync_engine
    event.listen(motor, "before_cursor_execute", _anota)
    try:
        yield vistas
    finally:
        event.remove(motor, "before_cursor_execute", _anota)


class _Espias:
    """Cuenta cuántas veces se consulta cada paso de la respuesta de texto y cuántas veces `_toque_de_opcion` lee la
    bandera de la base (`bandera_en_bd`). `bandera.habilitada` la llaman también otros caminos legítimos del turno
    (p. ej. `oferta_habilitada`, el predicado que decide si se ofrecen al agente las tools de opciones): esas no se
    cuentan, se anotan por nombre en `otros_llamadores`. Con `explotar=True`, la lectura desde `_toque_de_opcion` falla."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, explotar: bool = False) -> None:
        from core.kernel.opciones import activaciones, bandera

        self.ultimo_saliente = 0
        self.cargar_envio = 0
        self.bandera_en_bd = 0
        self.otros_llamadores: list[str] = []
        real_ultimo, real_cargar, real_bandera = activaciones.envio_del_ultimo_saliente, activaciones.cargar_envio, bandera.habilitada

        async def ultimo(*a: Any, **k: Any) -> Any:
            self.ultimo_saliente += 1
            return await real_ultimo(*a, **k)

        async def cargar(*a: Any, **k: Any) -> Any:
            self.cargar_envio += 1
            return await real_cargar(*a, **k)

        async def en_bd(*a: Any, **k: Any) -> Any:
            llamador = sys._getframe(1).f_code.co_name
            if llamador == "_toque_de_opcion":
                self.bandera_en_bd += 1
                if explotar:
                    raise AssertionError("el consumer no debe volver a leer la bandera de la base")
            else:
                self.otros_llamadores.append(llamador)
            return await real_bandera(*a, **k)

        monkeypatch.setattr(activaciones, "envio_del_ultimo_saliente", ultimo)
        monkeypatch.setattr(activaciones, "cargar_envio", cargar)
        monkeypatch.setattr(bandera, "habilitada", en_bd)


def _de_mas(medido: list[str], base: list[str]) -> list[str]:
    """Las sentencias que `medido` ejecutó y `base` no (por multiconjunto: el texto largo hace alguna escritura propia
    —el estado de la conversación—, así que comparar totales sería frágil; lo que importa es qué añade el texto corto)."""
    return list((Counter(medido) - Counter(base)).elements())


# ---------------------------------------------------------------- bandera apagada: cero consultas extra
async def test_con_la_bandera_apagada_un_texto_corto_no_cuesta_ni_una_consulta_extra(  # type: ignore[no-untyped-def]
    negocios, cola, recorded, monkeypatch  # noqa: F811
) -> None:
    _, _, apagado = negocios
    _inmediato(monkeypatch)
    espias = _Espias(monkeypatch)
    cliente = f"c-{uuid.uuid4().hex[:8]}"
    await _por_el_gate(apagado.tid, cliente, "hola")  # abre la conversación: lo que viene es solo el mensaje medido
    recorded.clear()

    with _sentencias() as corto:
        await _por_el_gate(apagado.tid, cliente, "ok")  # elegible como respuesta de menú (corto, sin adjunto)
    with _sentencias() as largo:
        await _por_el_gate(apagado.tid, cliente, LARGO)  # no elegible: NUNCA toca la bandera (la línea base)

    assert recorded == ["ok", LARGO], "con la bandera apagada el texto sigue al agente como siempre"
    assert _de_mas(corto, largo) == [], "el texto corto no ejecuta ni una sentencia más que el que no puede ser una elección"
    assert (espias.bandera_en_bd, espias.ultimo_saliente, espias.cargar_envio) == (0, 0, 0)


# ---------------------------------------------------------------- bandera encendida: ruta corta
async def test_web_con_la_bandera_encendida_no_busca_menu_y_el_texto_sigue_al_agente(  # type: ignore[no-untyped-def]
    negocios, cola, recorded, monkeypatch  # noqa: F811
) -> None:
    """C3: el chat web pinta botones, así que un texto corto no mira el último saliente ni la bandera: va al agente
    como cualquier otro texto y no añade consultas sobre el canal de texto anterior."""
    a, _, _ = negocios
    _inmediato(monkeypatch)
    espias = _Espias(monkeypatch)
    cliente = f"c-{uuid.uuid4().hex[:8]}"
    await _por_el_gate(a.tid, cliente, "hola")
    recorded.clear()

    with _sentencias() as corto:
        await _por_el_gate(a.tid, cliente, "ok")
    with _sentencias() as largo:
        await _por_el_gate(a.tid, cliente, LARGO)

    assert recorded == ["ok", LARGO]
    assert (espias.bandera_en_bd, espias.ultimo_saliente, espias.cargar_envio) == (0, 0, 0)
    assert _de_mas(corto, largo) == []


async def test_la_bandera_sale_de_la_fila_del_gate_no_de_otra_lectura(  # type: ignore[no-untyped-def]
    negocios, cola, recorded, herramienta, monkeypatch  # noqa: F811
) -> None:
    """Journey completo por `handle_inbound` con la lectura de la bandera en BD rota: si el toque se resuelve, la
    decisión salió de la fila que el gate ya había leído."""
    a, _, _ = negocios
    _inmediato(monkeypatch)
    await _binding(a.tid)
    conv, cliente = await _abrir(a.tid, WEB)
    r = await _menu_interactivo(a.tid, conv)
    boton = await _boton_de(a.tid, conv)

    espias = _Espias(monkeypatch, explotar=True)  # leer la bandera de la base desde el consumer explota
    recorded.clear()

    await _por_el_gate(a.tid, cliente, "Opción 1", interactive_id=boton)

    assert recorded == [] and [x for x, _ in herramienta.llamadas] == [{"pedido": "A-1"}]
    assert await _activaciones(a.tid, r.send_id) == [("o1", "done")]
    # El toque no busca el último saliente (el payload ya trae el `send_id`); el resolver vuelve a cargar el envío.
    assert espias.ultimo_saliente == 0 and espias.cargar_envio >= 1


# ---------------------------------------------------------------- aislamiento entre negocios
async def test_la_bandera_de_un_negocio_no_se_hereda_al_siguiente_mensaje_de_otro(  # type: ignore[no-untyped-def]
    negocios, cola, recorded, herramienta, monkeypatch  # noqa: F811
) -> None:
    """B (apagado, con un menú de texto como último saliente) primero, luego A (encendido), luego B otra vez, en el
    mismo proceso y la misma tarea: B nunca ejecuta ni consulta nada de opciones; A sí."""
    a, _, b = negocios
    _inmediato(monkeypatch)
    await _binding(a.tid)
    await _binding(b.tid)
    conv_a, cliente_a = await _abrir(a.tid, WEB)
    conv_b, cliente_b = await _abrir(b.tid, WEB)
    envio_a = await _menu_interactivo(a.tid, conv_a)
    boton_a = await _boton_de(a.tid, conv_a)
    envio_b = await crear_menu_de_texto(b.tid, conv_b)
    espias = _Espias(monkeypatch)
    recorded.clear()

    await _por_el_gate(b.tid, cliente_b, "1")
    assert (espias.bandera_en_bd, espias.ultimo_saliente, espias.cargar_envio) == (0, 0, 0)
    assert recorded == ["1"] and herramienta.llamadas == [], "B está apagado: el «1» llega al agente"

    await _por_el_gate(a.tid, cliente_a, "Opción 1", interactive_id=boton_a)
    assert [x for x, _ in herramienta.llamadas] == [{"pedido": "A-1"}], "A está encendido: el toque ejecuta"
    assert await _activaciones(a.tid, envio_a.send_id) == [("o1", "done")]

    antes = (espias.ultimo_saliente, espias.cargar_envio)
    recorded.clear()
    await _por_el_gate(b.tid, cliente_b, "1")
    assert (espias.ultimo_saliente, espias.cargar_envio) == antes, "B no heredó la bandera encendida de A"
    assert recorded == ["1"] and len(herramienta.llamadas) == 1
    assert await _activaciones(b.tid, envio_b) == []


# ---------------------------------------------------------------- invalidación
async def test_apagar_la_bandera_rige_desde_el_siguiente_mensaje(  # type: ignore[no-untyped-def]
    negocios, cola, recorded, herramienta, monkeypatch  # noqa: F811
) -> None:
    """No hay caché: encendida el toque ejecuta; apagada con `fijar(False)`, el siguiente toque ya llega al agente;
    y al encenderla de nuevo vuelve a ejecutar."""
    a, _, _ = negocios
    _inmediato(monkeypatch)
    await _binding(a.tid)
    conv, cliente = await _abrir(a.tid, WEB)
    try:
        await _menu_interactivo(a.tid, conv)
        boton = await _boton_de(a.tid, conv)
        recorded.clear()
        await _por_el_gate(a.tid, cliente, "Opción 1", interactive_id=boton)
        assert len(herramienta.llamadas) == 1 and recorded == []

        await _menu_interactivo(a.tid, conv)
        boton = await _boton_de(a.tid, conv)
        await _bandera(a.tid, False)
        await _por_el_gate(a.tid, cliente, "Opción 1", interactive_id=boton)
        assert len(herramienta.llamadas) == 1 and recorded == ["Opción 1"], "apagada: el toque sigue al agente"

        await _bandera(a.tid, True)
        await _menu_interactivo(a.tid, conv)  # el agente ya contestó el toque de arriba: hace falta un menú nuevo
        boton = await _boton_de(a.tid, conv)
        await _por_el_gate(a.tid, cliente, "Opción 1", interactive_id=boton)
        assert len(herramienta.llamadas) == 2, "encendida otra vez: ejecuta"
    finally:
        await _bandera(a.tid, True)


async def test_dos_turnos_simultaneos_de_negocios_distintos_no_se_contaminan(  # type: ignore[no-untyped-def]
    negocios, cola, recorded, herramienta, monkeypatch  # noqa: F811
) -> None:
    """A (encendido, menú interactivo vigente) y B (apagado, menú de texto como último saliente) responden a la vez
    en el mismo proceso: A ejecuta su tool una sola vez y B llega al agente sin consultar nada de opciones."""
    import asyncio

    a, _, b = negocios
    _inmediato(monkeypatch)
    await _binding(a.tid)
    await _binding(b.tid)
    conv_a, cliente_a = await _abrir(a.tid, WEB)
    conv_b, cliente_b = await _abrir(b.tid, WEB)
    envio_a = await _menu_interactivo(a.tid, conv_a)
    boton_a = await _boton_de(a.tid, conv_a)
    envio_b = await crear_menu_de_texto(b.tid, conv_b)
    espias = _Espias(monkeypatch)
    recorded.clear()

    await asyncio.gather(
        _por_el_gate(a.tid, cliente_a, "Opción 1", interactive_id=boton_a),
        _por_el_gate(b.tid, cliente_b, "1"),
    )

    assert [x for x, _ in herramienta.llamadas] == [{"pedido": "A-1"}], "solo A ejecutó su opción"
    assert await _activaciones(a.tid, envio_a.send_id) == [("o1", "done")]
    assert await _activaciones(b.tid, envio_b) == []
    assert recorded == ["1"], "el «1» de B llegó al agente; el toque de A no"
    assert espias.ultimo_saliente == 0, "el toque no busca el último saliente; B (apagado) ni mira la bandera"
    assert espias.bandera_en_bd == 0


async def test_el_espia_distingue_la_lectura_del_consumer_de_la_oferta_de_tools(negocios, monkeypatch) -> None:  # type: ignore[no-untyped-def]  # noqa: F811
    """`oferta_habilitada` (el predicado de oferta de las tools de opciones) también lee la bandera en BD, y es legítimo:
    el espía la anota aparte y NO la cuenta como lectura del consumer."""
    from core.kernel.opciones import bandera
    from core.shared.tenant import tenant_scope

    a, _, _ = negocios
    espias = _Espias(monkeypatch)
    async with tenant_scope(a.tid):
        assert await bandera.oferta_habilitada(set()) is True
    assert espias.bandera_en_bd == 0 and espias.otros_llamadores == ["oferta_habilitada"]
