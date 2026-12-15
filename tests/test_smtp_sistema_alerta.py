"""Alerta cuando falta el SMTP de sistema en producción (diagnóstico de la recuperación de contraseña)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from core.config import Settings, smtp_del_sistema_faltantes
from core.gateway import system_email


def _ajustes(monkeypatch: pytest.MonkeyPatch, **entorno: str) -> Settings:
    for nombre in ("SYSTEM_SMTP_HOST", "SYSTEM_SMTP_FROM"):
        monkeypatch.delenv(nombre, raising=False)
    for nombre, valor in entorno.items():
        monkeypatch.setenv(nombre, valor)
    return Settings(_env_file=None)


def test_desarrollo_no_exige_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    assert smtp_del_sistema_faltantes(_ajustes(monkeypatch, APP_ENV="development")) == []


def test_produccion_sin_smtp_lista_lo_que_falta(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production")
    assert smtp_del_sistema_faltantes(ajustes) == ["SYSTEM_SMTP_HOST", "SYSTEM_SMTP_FROM"]


def test_produccion_con_host_sin_remitente(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production", SYSTEM_SMTP_HOST="smtp.resend.com")
    assert smtp_del_sistema_faltantes(ajustes) == ["SYSTEM_SMTP_FROM"]


def test_produccion_completa_no_falta_nada(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(
        monkeypatch, APP_ENV="production", SYSTEM_SMTP_HOST="smtp.resend.com", SYSTEM_SMTP_FROM="a <a@b.co>"
    )
    assert smtp_del_sistema_faltantes(ajustes) == []


async def test_alerta_critica_en_produccion_sin_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production")
    alerta = AsyncMock()
    monkeypatch.setattr("core.config.get_settings", lambda: ajustes)
    monkeypatch.setattr("core.shared.alerts.send_alert_once", alerta)
    await system_email.alertar_si_smtp_sin_configurar("prueba")
    alerta.assert_awaited_once()
    assert alerta.await_args.kwargs["severity"] == "critical"
    assert "SYSTEM_SMTP_HOST" in alerta.await_args.args[2]


async def test_sin_alerta_fuera_de_produccion(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="development")
    alerta = AsyncMock()
    monkeypatch.setattr("core.config.get_settings", lambda: ajustes)
    monkeypatch.setattr("core.shared.alerts.send_alert_once", alerta)
    await system_email.alertar_si_smtp_sin_configurar("prueba")
    alerta.assert_not_awaited()


async def test_send_system_email_sin_smtp_alerta_y_no_envia(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production")
    alerta = AsyncMock()
    monkeypatch.setattr("core.config.get_settings", lambda: ajustes)
    monkeypatch.setattr(system_email, "get_settings", lambda: ajustes)
    monkeypatch.setattr("core.shared.alerts.send_alert_once", alerta)
    assert await system_email.send_system_email("x@y.co", "asunto", "cuerpo") is None
    alerta.assert_awaited_once()
