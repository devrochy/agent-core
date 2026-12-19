"""Agente por defecto en pausa (enmienda 2026-12-19 de ADR-0200), lo que no necesita base de datos.

- `BLOQUEOS` y el CHECK de la migración 0172 dicen lo mismo: un valor que el CHECK no acepta haría perder la
  fila del ledger en silencio (la escritura es best-effort).
- El mensaje del `Conflicto` nombra las conexiones y distingue la versión en prueba.
- La alerta del camino caliente nunca rompe el turno.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

import pytest

from core.kernel.decisions import BLOQUEOS
from core.kernel.release_del_turno import (
    BLOQUEO_POR_DEFECTO_PAUSADO,
    Asignacion,
    _alertar_por_defecto_pausado,
)
from core.releases.por_defecto import AtencionPorDefecto, describir

_MIGRACION = Path(__file__).resolve().parents[1] / "alembic/versions/0172_bloqueo_agente_por_defecto_pausado.py"


def _valores(lista: str) -> set[str]:
    return {v.strip().strip("'") for v in lista.split(",")}


def test_bloqueos_y_el_check_de_0172_coinciden() -> None:
    spec = importlib.util.spec_from_file_location("m0172", _MIGRACION)
    assert spec is not None and spec.loader is not None
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    assert _valores(modulo._AHORA) == set(BLOQUEOS)
    assert BLOQUEO_POR_DEFECTO_PAUSADO in BLOQUEOS and BLOQUEO_POR_DEFECTO_PAUSADO not in _valores(modulo._ANTES)


def _atencion(conexion: str, numero: int, carril: str = "stable") -> AtencionPorDefecto:
    return AtencionPorDefecto(connection_id=uuid.uuid4(), conexion=conexion, release_number=numero, carril=carril)


def test_describir_una_conexion() -> None:
    assert describir([_atencion("WhatsApp SolversHub", 13)]) == "«WhatsApp SolversHub» (versión 13)"


def test_describir_varias_y_canary() -> None:
    texto = describir([_atencion("WhatsApp", 13), _atencion("Chat web", 13), _atencion("Chat web", 14, "canary")])
    assert texto == "«WhatsApp» (versión 13), «Chat web» (versión 13) y «Chat web» (versión 14, en prueba)"


def test_describir_sin_nombre() -> None:
    assert describir([_atencion("  ", 2)]) == "una conexión sin nombre (versión 2)"


@pytest.mark.asyncio
async def test_la_alerta_no_rompe_el_turno(monkeypatch: Any) -> None:
    async def _falla(*_a: Any, **_k: Any) -> None:
        raise RuntimeError("slack caído")

    monkeypatch.setattr("core.shared.alerts.send_alert_once", _falla)
    asignacion = Asignacion(
        release_id=uuid.uuid4(), lane="stable", bloqueo=BLOQUEO_POR_DEFECTO_PAUSADO, agente_bloqueado="ventas"
    )
    await _alertar_por_defecto_pausado(uuid.uuid4(), uuid.uuid4(), asignacion, 13)


@pytest.mark.asyncio
async def test_la_alerta_va_una_vez_por_negocio_y_conexion(monkeypatch: Any) -> None:
    llamadas: list[dict[str, Any]] = []

    async def _registrar(key: str, title: str, detail: str, **kwargs: Any) -> None:
        llamadas.append({"key": key, "title": title, "detail": detail, **kwargs})

    monkeypatch.setattr("core.shared.alerts.send_alert_once", _registrar)
    tid, cid = uuid.uuid4(), uuid.uuid4()
    asignacion = Asignacion(
        release_id=uuid.uuid4(), lane="stable", bloqueo=BLOQUEO_POR_DEFECTO_PAUSADO, agente_bloqueado="ventas"
    )
    await _alertar_por_defecto_pausado(tid, cid, asignacion, 13)
    (llamada,) = llamadas
    assert llamada["key"] == f"agente_por_defecto_pausado:{tid}:{cid}"
    assert llamada["severity"] == "critical"
    assert "«ventas»" in llamada["detail"] and "versión publicada 13" in llamada["detail"]
