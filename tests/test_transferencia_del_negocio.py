"""Datos de transferencia del negocio como capacidad del core (HU-SUB-24, adenda de ADR-0067).

Comercio registra sus cuentas; suscripciones las consulta por el core sin importarlo (invariante
nº5) y arma el aviso del cargo sin link con ellas. El bloque lo escribe el código, nunca el modelo.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest
from pack_subscriptions.config import SubscriptionConfig
from pack_subscriptions.jobs import _payload_cargo, payload_cargo_nuevo

import core.gateway.event_notices as notices
from core.payments.transferencia import (
    datos_de_transferencia,
    formatear_cuentas,
)

BANCOLOMBIA = {
    "entity": "Bancolombia",
    "accountType": "Ahorros",
    "accountNumber": "123-456",
    "holderName": "Ana Pérez",
    "holderDocument": "1001",
}
NEQUI = {"entity": "Nequi", "accountNumber": "3001112233"}


def test_el_bloque_lleva_cada_cuenta_con_sus_datos() -> None:
    assert formatear_cuentas([BANCOLOMBIA, NEQUI]) == (
        "💳 Datos para tu transferencia:\n"
        "• Bancolombia (Ahorros) N° 123-456 a nombre de Ana Pérez CC 1001\n"
        "• Nequi N° 3001112233"
    )


@pytest.mark.parametrize("vacio", [None, []])
def test_sin_cuentas_no_hay_bloque(vacio) -> None:
    assert formatear_cuentas(vacio) == ""


@pytest.mark.asyncio
async def test_datos_de_transferencia_imprime_las_cuentas_del_negocio(monkeypatch) -> None:
    async def _cuentas(_agente: Any = None) -> list[dict[str, Any]]:
        return [NEQUI]

    monkeypatch.setattr("core.payments.transferencia.cuentas_del_negocio", _cuentas)
    assert "Nequi N° 3001112233" in await datos_de_transferencia()


@pytest.mark.asyncio
async def test_un_fallo_al_leer_cuenta_como_sin_datos(monkeypatch) -> None:
    async def _rota(_agente: Any = None) -> list[dict[str, Any]]:
        raise RuntimeError("base caída")

    monkeypatch.setattr("core.payments.transferencia.cuentas_del_negocio", _rota)
    assert await datos_de_transferencia() == ""


def test_cuenta_de_un_tipo_trae_los_cinco_campos_y_no_la_config_del_tipo() -> None:
    import uuid

    from core.payments.tipos import Tipo, cuenta_de

    tipo = Tipo(uuid.uuid4(), "transferencia", "Banco", True, 0, "", {**BANCOLOMBIA, "proof_required": True, "ocr_enabled": True}, False)
    assert cuenta_de(tipo) == BANCOLOMBIA


# ------------------------------------------------------------------ aviso del cargo
def _cargo(link: str | None) -> tuple[Any, Any]:
    import uuid
    from datetime import UTC, datetime
    from decimal import Decimal

    cargo = SimpleNamespace(
        id=uuid.uuid4(), periodo="2026-11", monto=Decimal("80000"), referencia=None, link_url=link,
        fecha_vencimiento=datetime(2026, 11, 15, tzinfo=UTC),
    )
    sub = SimpleNamespace(id=uuid.uuid4(), customer_id=uuid.uuid4(), concepto="Plan Pro", moneda="COP")
    return cargo, sub


def test_el_payload_sin_link_lleva_los_datos_de_transferencia() -> None:
    cargo, sub = _cargo(None)
    bloque = formatear_cuentas([NEQUI])
    payload = _payload_cargo(cargo, sub, bloque)
    assert payload["link"] is None
    assert payload["datos_transferencia"] == bloque
    assert payload["forma_de_pago"] == bloque


def test_el_payload_con_link_no_cambia_de_forma() -> None:
    cargo, sub = _cargo("https://pago.test/abc")
    payload = payload_cargo_nuevo(cargo, sub, "texto")
    assert payload["link"] == "https://pago.test/abc"
    assert payload["datos_transferencia"] is None
    assert payload["forma_de_pago"] == "https://pago.test/abc"
    assert payload["texto"] == "texto"


@pytest.mark.parametrize(
    "texto",
    [
        SubscriptionConfig().aviso_cargo_transferencia_texto,
        SubscriptionConfig().recordatorio_transferencia_texto,
        SubscriptionConfig().aviso_pausa_transferencia_texto,
    ],
)
def test_los_textos_de_transferencia_llevan_las_cuentas_y_ningun_link(texto: str) -> None:
    assert "{cargo.datos_transferencia}" in texto
    assert "{cargo.link}" not in texto


def test_el_texto_de_respaldo_de_transferencia_se_arma_con_el_contexto_del_servidor() -> None:
    contexto = {
        "cliente": {"nombre": "Ana"},
        "suscripcion": {"concepto": "Plan Pro"},
        "cargo": {
            "monto": "$80.000", "fecha_vencimiento": "2026-11-15", "periodo": "2026-11", "link": None,
            "datos_transferencia": formatear_cuentas([NEQUI]),
        },
    }
    texto = notices.render_fallback(
        SubscriptionConfig().aviso_cargo_transferencia_texto, contexto, "subscription.charge_created"
    )
    assert "Nequi N° 3001112233" in texto
    assert "Plan Pro 2026-11" in texto
    assert "{" not in texto  # ningún marcador quedó sin resolver


@pytest.mark.parametrize("evento", ["subscription.charge_created", "subscription.charge_reminder", "subscription.paused"])
def test_las_plantillas_pueden_mapear_la_forma_de_pago(evento: str) -> None:
    for ruta in ("cargo.datos_transferencia", "cargo.forma_de_pago"):
        assert ruta in notices.EVENTOS[evento]


def test_una_plantilla_con_forma_de_pago_se_resuelve_sin_link() -> None:
    """La plantilla que mapea `cargo.link` falla sin link; `cargo.forma_de_pago` cubre ambos casos."""
    bloque = formatear_cuentas([NEQUI])
    contexto = {"cargo": {"link": None, "forma_de_pago": bloque}}
    valores = notices.resolve_values("subscription.charge_created", ["cargo.forma_de_pago"], ["1"], contexto)
    assert "Nequi" in valores["1"]
    assert "\n" not in valores["1"]  # Meta rechaza saltos de línea en un parámetro
    with pytest.raises(notices.NoticeConfigError):
        notices.resolve_values("subscription.charge_created", ["cargo.link"], ["1"], contexto)
