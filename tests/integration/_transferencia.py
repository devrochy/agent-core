"""Cuentas de transferencia de prueba para los tests de avisos de suscripciones (HU-SUB-24, ADR-0220).

Un cargo sin link solo se avisa si el negocio tiene cuentas de transferencia (tipos de pago de transferencia). Estos
tests crean sus negocios aparte, así que el fixture fija lo que `cuentas_del_negocio` devuelve para todos.
"""

from __future__ import annotations

from typing import Any

import pytest

CUENTA = {"entity": "Nequi", "accountNumber": "3001112233", "holderName": "Negocio de prueba"}
_ESTADO: dict[str, list[dict[str, Any]]] = {"cuentas": [CUENTA]}


def sin_cuentas() -> None:
    """El negocio de la prueba no registró ninguna cuenta de transferencia."""
    _ESTADO["cuentas"] = []


@pytest.fixture
def con_cuentas_de_transferencia(monkeypatch):
    _ESTADO["cuentas"] = [CUENTA]

    async def _cuentas(_agente: Any = None) -> list[dict[str, Any]]:
        return list(_ESTADO["cuentas"])

    monkeypatch.setattr("core.payments.transferencia.cuentas_del_negocio", _cuentas)
    yield CUENTA
