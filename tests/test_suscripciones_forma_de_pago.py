"""`contratar_plan`: solo se ofrece una forma de pago que el negocio tenga lista (hallazgos F54–F56)."""

from __future__ import annotations

from typing import Any

import pytest
from pack_subscriptions import procedimientos as p


@pytest.fixture
def negocio(monkeypatch: pytest.MonkeyPatch) -> Any:
    def fijar(*, en_linea: bool, transferencia: bool) -> None:
        async def _linea() -> bool:
            return en_linea

        async def _transferencia(agent_id: Any = None) -> bool:
            return transferencia

        monkeypatch.setattr(p, "_pago_en_linea_disponible", _linea)
        monkeypatch.setattr(p, "_transferencia_disponible", _transferencia)

    return fijar


@pytest.mark.parametrize(
    ("en_linea", "transferencia", "elige", "ok"),
    [
        (True, False, "transferencia", False),
        (True, True, "transferencia", True),
        (False, True, "transferencia", True),
        (False, False, "transferencia", True),  # nada configurado: queda registrada y el equipo coordina el pago
        (True, False, "pago_en_linea", True),
        (False, True, "pago_en_linea", False),
    ],
)
async def test_solo_lo_configurado(negocio: Any, en_linea: bool, transferencia: bool, elige: str, ok: bool) -> None:
    negocio(en_linea=en_linea, transferencia=transferencia)
    assert (await p.metodo_de_pago(elige, None, {})).ok is ok  # type: ignore[arg-type]


async def test_solo_las_cuentas_que_ofrece_el_agente(monkeypatch: pytest.MonkeyPatch) -> None:
    import uuid

    from core.payments import tipos, tipos_servicio, transferencia

    async def _listar() -> list[Any]:
        return [del_agente, de_otro]

    async def _seleccion(agent_id: uuid.UUID) -> list[uuid.UUID]:
        return [agent_id]

    class _T:
        enabled, kind = True, "transferencia"

        def __init__(self, nombre: str) -> None:
            self.nombre = nombre

    del_agente, de_otro = _T("Cuenta 1"), _T("Cuenta 2")
    monkeypatch.setattr(tipos_servicio, "listar", _listar)
    monkeypatch.setattr(tipos_servicio, "seleccion_de", _seleccion)
    monkeypatch.setattr(tipos, "tipos_del_agente", lambda todos, _sel: [todos[0]])
    monkeypatch.setattr(tipos, "cuenta_de", lambda t: {"entity": t.nombre})
    assert [c["entity"] for c in await transferencia.cuentas_del_negocio(uuid.uuid4())] == ["Cuenta 1"]
    assert [c["entity"] for c in await transferencia.cuentas_del_negocio()] == ["Cuenta 1", "Cuenta 2"]
