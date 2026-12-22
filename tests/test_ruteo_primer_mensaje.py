"""Reparto del primer mensaje entre varios agentes de una conexión (hallazgo F41 de las pruebas del 2026-12-22).

Usa los disparadores que publican los packs y un negocio con los cinco tipos de agente, como el de las pruebas. Los
umbrales del KernelSpec no cambian: sin candidato fuerte, solo el primer mensaje acepta el mejor candidato claro.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agentcore_contracts.kernelspec import Routing

from core.kernel.disparadores import Indice, exponentes_de
from core.kernel.router import Entrada, decidir
from core.shared.release_vigente import AgenteCongelado

RAIZ = Path(__file__).resolve().parents[1]
DE_CADA_AGENTE = {
    "ventas": ["pack_commerce.tomar_pedido", "pack_commerce.pago_en_linea", "pack_commerce.comprobar_transferencia"],
    "agenda": ["pack_calendar.agendar_cita"],
    "suscripciones": ["pack_subscriptions.contratar_plan", "pack_subscriptions.cambiar_plan"],
    "cobranza": ["pack_cobranza.promesa_de_pago"],
    "inmobiliaria": ["pack_inmobiliario.atender_consulta"],
}


def _agente(key: str) -> AgenteCongelado:
    return AgenteCongelado(
        instance_id=uuid.uuid5(uuid.NAMESPACE_DNS, key), agent_id=uuid.uuid4(), key=key, role="specialist",
        version_id=uuid.uuid4(), version=1, contract="agentspec/3", content={}, is_default=False,
        procedimientos=tuple((p, "1.0.0") for p in DE_CADA_AGENTE[key]),
    )


AGENTES = {k: _agente(k) for k in DE_CADA_AGENTE}


class _Release:
    componentes = tuple(AGENTES.values())
    con_procedimientos_por_agente = True

    def __init__(self) -> None:
        self.app_settings: dict[str, str | None] = {}
        procs: dict[str, Any] = {}
        for archivo in sorted(RAIZ.glob("packages/pack-*/procedures/*.json")):
            crudo = json.loads(archivo.read_text(encoding="utf-8"))
            procs[crudo["id"]] = SimpleNamespace(triggers=SimpleNamespace(**crudo["triggers"]))
        self._duenos = {p: k for k, ps in DE_CADA_AGENTE.items() for p in ps}
        self._indice = Indice(exponentes_de({p: procs[p] for p in self._duenos}))

    def indice_de_disparadores(self) -> tuple[Indice, dict[str, str]]:
        return self._indice, self._duenos


RELEASE: Any = _Release()


def _atiende(texto: str, por_defecto: str, dueno: str | None = None) -> str:
    entrada = Entrada(texto=texto, dueno=AGENTES[dueno].instance_id if dueno else None)
    routing = Routing.model_validate({"defaultAgent": por_defecto})
    return decidir(RELEASE, routing, entrada, AGENTES[dueno or por_defecto]).agente.key


@pytest.mark.parametrize(
    ("texto", "por_defecto", "esperado"),
    [
        ("Hola, quiero agendar un baño y peluquería para mi perro mañana a las 10 de la mañana", "ventas", "agenda"),
        ("Hola, soy Carlos Ruiz, ¿cuánto debo?", "ventas", "cobranza"),
        ("¿cuál es mi saldo?", "ventas", "cobranza"),
        ("Hola, busco un apartamento para arrendar en Manizales, hasta 1.500.000", "ventas", "inmobiliaria"),
        ("busco apto en alquiler", "ventas", "inmobiliaria"),
        ("necesito una casa en venta", "ventas", "inmobiliaria"),
        ("Hola, me interesa un plan mensual, ¿cómo me suscribo?", "ventas", "suscripciones"),
        ("Hola, quiero comprar un arnés", "agenda", "ventas"),
        # No le quita el turno a quien ya lo hace.
        ("necesito una casa en venta", "inmobiliaria", "inmobiliaria"),
        ("me lo mandan a la casa", "ventas", "ventas"),
        ("mañana a las 10", "agenda", "agenda"),
        ("Hola, buenas tardes", "ventas", "ventas"),
        ("¿tienen comida para gatos?", "ventas", "ventas"),
    ],
)
def test_primer_mensaje(texto: str, por_defecto: str, esperado: str) -> None:
    assert _atiende(texto, por_defecto) == esperado


def test_un_parecido_debil_no_le_quita_la_conversacion_a_quien_ya_atiende() -> None:
    texto = "Hola, busco un apartamento para arrendar en Manizales, hasta 1.500.000"
    assert _atiende(texto, "ventas") == "inmobiliaria"
    assert _atiende(texto, "ventas", dueno="ventas") == "ventas"


def test_un_pedido_claro_dentro_de_un_mensaje_si_cambia_de_agente() -> None:
    assert _atiende("me interesa un plan mensual, ¿cómo me suscribo?", "ventas", dueno="ventas") == "suscripciones"
