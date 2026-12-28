"""Adenda 2026-12-27 de ADR-0113: el modelo solo ve las opciones que el agente ofrece hoy, y la tarjeta nueva llega con el
resultado de la acción que cambió la etapa."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from agentcore_contracts import Procedure

from core.kernel.procedures import comandos, ejecucion, registro
from core.kernel.state import Proyeccion
from core.kernel.tarjeta import MAX_TARJETA_CHARS, renderizar_tarjeta
from core.orchestrator.loop import _con_tarjeta

PROC = Procedure.model_validate(
    {
        "contract": "procedure/1", "id": "pack_x.pedir", "version": "1.0.0", "title": "Pedir",
        "triggers": {"description": "Pide algo.", "examples": ["quiero pedir"]},
        "slots": {
            "pago": {"enum": ["linea", "transferencia", "efectivo"], "required": True, "resolver": "pack_x.pago"},
            "nota": {"type": "string", "required": True},
        },
        "stages": [{"id": "datos", "goal": "Pedir los datos.", "actions": ["ver"], "exitWhen": {"slots": ["pago", "nota"]}}],
    }
)
ROTULOS = {"pago": "Forma de pago", "pago.efectivo": "Efectivo contra entrega"}


def _foco(proc: Procedure = PROC, **slots: Any) -> Any:
    tarea = SimpleNamespace(slots={n: {"value": v} for n, v in slots.items()})
    return ejecucion._Foco(fila=SimpleNamespace(owner_instance_id=None), tarea=tarea, proc=proc, stage=proc.stages[0])  # type: ignore[arg-type]


def _registrar(monkeypatch: pytest.MonkeyPatch, candidatos: Any) -> None:
    monkeypatch.setattr(registro, "resolver", lambda nombre, permitidos: SimpleNamespace(validar=None, candidatos=candidatos))
    monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: False)


async def _opciones(cache: dict[Any, Any] | None = None, **slots: Any) -> dict[str, tuple[str, ...]]:
    return await ejecucion.opciones_vigentes(_foco(**slots), lambda: None, frozenset(), {} if cache is None else cache)


def _enum(opciones: dict[str, tuple[str, ...]] | None) -> Any:
    [tool] = comandos.herramientas([comandos.ACTUALIZAR], foco=(None, PROC), candidatos=[], opciones=opciones)  # type: ignore[arg-type]
    return tool.parameters["properties"]["slots"]["properties"]["pago"]["enum"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("activas", "esperado"),
    [
        (["efectivo"], {"pago": ("efectivo",)}),
        (["efectivo", "linea"], {"pago": ("linea", "efectivo")}),  # en el orden del procedimiento
        (["efectivo", "linea", "transferencia"], {}),  # todas: el prompt queda como antes
        (["efectivo", "inventada"], {"pago": ("efectivo",)}),
        ([], {}),  # ninguna: nunca un enum vacío
    ],
)
async def test_solo_salen_los_datos_recortados(monkeypatch, activas, esperado) -> None:  # type: ignore[no-untyped-def]
    async def candidatos(_ctx: Any, _datos: Any) -> list[str]:
        return activas

    _registrar(monkeypatch, candidatos)
    assert await _opciones() == esperado


@pytest.mark.asyncio
@pytest.mark.parametrize("falla", ["error", "tarda"])
async def test_un_resolver_que_falla_o_tarda_deja_lo_de_siempre_y_se_espera_una_vez(monkeypatch, falla) -> None:  # type: ignore[no-untyped-def]
    llamadas = 0

    async def candidatos(_ctx: Any, _datos: Any) -> list[str]:
        nonlocal llamadas
        llamadas += 1
        if falla == "error":
            raise RuntimeError
        await asyncio.sleep(5)
        return ["efectivo"]

    _registrar(monkeypatch, candidatos)
    monkeypatch.setattr(ejecucion, "_TIMEOUT_OPCIONES_S", 0.01)
    cache: dict[Any, Any] = {}
    assert await _opciones(cache) == {}
    assert await _opciones(cache, nota="otro dato") == {}
    assert llamadas == 1


@pytest.mark.asyncio
async def test_se_lee_una_vez_por_estado_de_los_datos(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    vistos: list[Any] = []

    async def candidatos(_ctx: Any, datos: Any) -> list[str]:
        vistos.append(datos)
        return ["efectivo"]

    _registrar(monkeypatch, candidatos)
    cache: dict[Any, Any] = {}
    for slots in ({}, {}, {"nota": "a"}, {"nota": "a"}):
        assert await _opciones(cache, **slots) == {"pago": ("efectivo",)}
    assert vistos == [{}, {"nota": "a"}]


@pytest.mark.asyncio
async def test_la_tarea_de_otro_agente_no_se_recorta(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def candidatos(_ctx: Any, _datos: Any) -> list[str]:
        raise AssertionError("no se consulta")

    _registrar(monkeypatch, candidatos)
    monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: True)
    assert await _opciones() == {}


def test_el_comando_solo_enumera_las_vigentes_y_el_encargo_todas() -> None:
    assert _enum({"pago": ("efectivo",)}) == ["efectivo"]
    assert _enum({}) == _enum(None) == ["linea", "transferencia", "efectivo"]
    [encargar] = comandos.herramientas(
        [comandos.ENCARGAR], foco=None, candidatos=[], oferta_encargos=[("otro", PROC)], opciones={"pago": ("efectivo",)}
    )
    assert encargar.parameters["properties"]["entradas"]["properties"]["pago"]["enum"] == ["linea", "transferencia", "efectivo"]


def _tarjeta(opciones: Any = None, **kw: Any) -> str:
    tarea = Proyeccion(
        procedure_id=PROC.id, procedure_version=PROC.version, status="active", stage="datos", stack_position=0,
        last_seq=1, created_at=datetime.now(UTC), updated_at=datetime.now(UTC),
    )
    return renderizar_tarjeta(
        [tarea], procedimientos=lambda *_: PROC, rotulos_de=lambda _p: ROTULOS, opciones=opciones, **kw
    )


def test_la_tarjeta_dice_las_opciones_solo_si_estan_recortadas() -> None:
    igual, recortada = _tarjeta(), _tarjeta({"pago": ("efectivo",)})
    assert _tarjeta({}) == igual and "solo se puede" not in igual
    assert 'aquí solo se puede: "Efectivo contra entrega"' in recortada
    assert "transferencia" not in recortada.lower() and "linea" not in recortada
    assert "Acciones de esta etapa" in recortada and len(recortada) <= MAX_TARJETA_CHARS


def test_el_resultado_de_la_accion_lleva_la_tarjeta() -> None:
    assert json.loads(_con_tarjeta('{"total": 5}', "TARJETA")) == {"total": 5, "state_card": "TARJETA"}
    assert _con_tarjeta('{"total": 5}', "") == '{"total": 5}'
    for intacto in ("[1]", "texto", '{"error": "Falta la ciudad.", "hint": "Pídela."}'):
        assert _con_tarjeta(intacto, "TARJETA") == intacto


@pytest.mark.parametrize(("dueno", "esperada"), [("A", "TARJETA"), (None, "TARJETA"), ("B", "")])
def test_la_tarjeta_de_la_tarea_de_otro_agente_no_acompana_la_accion(monkeypatch, dueno, esperada) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(ejecucion, "_agente_del_turno_id", lambda: "A")
    motor = object.__new__(ejecucion.ContextoMotor)
    motor._foco = _foco()
    motor._foco.fila.owner_instance_id = dueno
    motor.tarjeta = "TARJETA"
    assert motor.tarjeta_para_la_accion == esperada


@pytest.mark.asyncio
async def test_no_se_consulta_por_la_tarea_que_sigue_otro_agente(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    async def candidatos(_ctx: Any, _datos: Any) -> list[str]:
        return ["efectivo"]

    monkeypatch.setattr(registro, "resolver", lambda nombre, permitidos: SimpleNamespace(validar=None, candidatos=candidatos))
    monkeypatch.setattr(ejecucion, "_agente_del_turno_id", lambda: "A")
    foco = _foco()
    for dueno, esperado in (("A", {"pago": ("efectivo",)}), ("B", {})):
        foco.fila.owner_instance_id = dueno
        assert await ejecucion.opciones_vigentes(foco, lambda: None, frozenset(), {}) == esperado
