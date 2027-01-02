"""Reparto del primer mensaje entre varios agentes de una conexión (hallazgo F41 de las pruebas del 2026-12-22).

Usa los disparadores que publican los packs y un negocio con los cinco tipos de agente, como el de las pruebas. Los
umbrales del KernelSpec no cambian: sin candidato fuerte, solo el primer mensaje acepta el mejor candidato claro. El
margen se mide contra el mejor candidato de OTRO agente (adenda 2026-12-29 de ADR-0138).
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agentcore_contracts.kernelspec import Routing

from core.kernel.disparadores import Indice, Puntaje, exponentes_de
from core.kernel.router import Entrada, Ruta, decidir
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


def _ruta(texto: str, por_defecto: str, dueno: str | None = None) -> Ruta:
    entrada = Entrada(texto=texto, dueno=AGENTES[dueno].instance_id if dueno else None)
    routing = Routing.model_validate({"defaultAgent": por_defecto})
    return decidir(RELEASE, routing, entrada, AGENTES[dueno or por_defecto])


def _atiende(texto: str, por_defecto: str, dueno: str | None = None) -> str:
    return _ruta(texto, por_defecto, dueno).agente.key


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


# ------------------------------------------------------- empate entre procedimientos del mismo agente
DOS_PLANES = "Hola, soy Isabela Duque. ¿Cuál es la diferencia entre el Plan Esencia y el Plan Equilibrio?"
CONTRATAR, CAMBIAR = DE_CADA_AGENTE["suscripciones"]
CITA = "pack_calendar.agendar_cita"


def test_dos_procedimientos_del_mismo_agente_no_se_frenan_entre_si() -> None:
    """Estudio Aurora, 2026-11-19: cambiar_plan y contratar_plan empatan, y los dos son de Suscripciones."""
    ruta = _ruta(DOS_PLANES, "agenda")
    assert {c["procedure_id"] for c in ruta.candidates} == {CONTRATAR, CAMBIAR}
    assert ruta.candidates[0]["score"] - ruta.candidates[1]["score"] < 0.15
    assert (ruta.agente.key, ruta.source) == ("suscripciones", "trigger")
    # Elige quién atiende, no qué se hace: ni procedimiento elegido ni nada que iniciar.
    assert (ruta.procedure_id, ruta.start, ruta.pila) == (None, None, ())
    # Sin empate, el procedimiento sí va en la ruta.
    assert _ruta("Hola, quiero comprar un arnés", "agenda").procedure_id == "pack_commerce.tomar_pedido"


def test_el_empate_no_mueve_una_conversacion_que_ya_tiene_agente() -> None:
    assert _atiende(DOS_PLANES, "suscripciones") == "suscripciones"
    assert _atiende(DOS_PLANES, "agenda", dueno="agenda") == "agenda"


class _Puntajes:
    """Un índice con puntajes fijos, para los empates que ninguna frase real da de forma estable."""

    def __init__(self, *puntajes: tuple[str, float]) -> None:
        self._puntajes = [Puntaje(p, s) for p, s in puntajes]

    def puntuar(self, _texto: str) -> list[Puntaje]:
        return self._puntajes


def _con_puntajes(por_defecto: AgenteCongelado, *puntajes: tuple[str, float], otros: tuple[AgenteCongelado, ...]) -> Ruta:
    release: Any = SimpleNamespace(
        componentes=(por_defecto, *otros), con_procedimientos_por_agente=True, app_settings={},
        indice_de_disparadores=lambda: (_Puntajes(*puntajes), {}),
    )
    return decidir(release, Routing.model_validate({"defaultAgent": por_defecto.key}), Entrada(texto="hola"), por_defecto)


def test_un_empate_entre_agentes_distintos_lo_atiende_el_de_por_defecto() -> None:
    otros = (AGENTES["suscripciones"], AGENTES["agenda"])
    # El tercero también cuenta: es de otro agente y queda dentro del margen.
    ruta = _con_puntajes(AGENTES["ventas"], (CAMBIAR, 0.54), (CONTRATAR, 0.52), (CITA, 0.50), otros=otros)
    assert (ruta.agente.key, ruta.source) == ("ventas", "default")
    # Con el otro agente fuera del margen, el empate interno ya no frena.
    ruta = _con_puntajes(AGENTES["ventas"], (CAMBIAR, 0.70), (CONTRATAR, 0.68), (CITA, 0.50), otros=otros)
    assert (ruta.agente.key, ruta.source) == ("suscripciones", "trigger")


def test_un_empatado_que_el_agente_por_defecto_tambien_hace_no_le_quita_el_turno() -> None:
    general = dataclasses.replace(
        AGENTES["ventas"], procedimientos=tuple((p, "1.0.0") for p in (*DE_CADA_AGENTE["ventas"], CONTRATAR))
    )
    ruta = _con_puntajes(general, (CAMBIAR, 0.54), (CONTRATAR, 0.52), otros=(AGENTES["suscripciones"],))
    assert (ruta.agente.key, ruta.source) == ("ventas", "default")


def test_un_empatado_sin_dueno_frena_como_antes() -> None:
    ruta = _con_puntajes(AGENTES["ventas"], (CAMBIAR, 0.54), ("otro.sin_dueno", 0.52), otros=(AGENTES["suscripciones"],))
    assert (ruta.agente.key, ruta.source) == ("ventas", "default")


@pytest.mark.parametrize("dueno", [None, "ventas"])
@pytest.mark.parametrize("por_defecto", ["ventas", "suscripciones"])
@pytest.mark.parametrize(
    "texto",
    [
        "Hola, quiero otros dos arneses acolchados reflectivos rojos talla M a domicilio, a Calle 10 # 20-30 en "
        "Manizales, efectivo contra entrega, con los mismos datos",
        "Quiero hacer un pedido: dos arneses rojos talla M a domicilio, a Calle 10 # 20-30 en Manizales, efectivo "
        "contra entrega, con los mismos datos",
        "quiero dos arneses a domicilio, pago contraentrega",
    ],
)
def test_un_pedido_contra_entrega_lo_atiende_ventas(texto: str, por_defecto: str, dueno: str | None) -> None:
    """Visto en test el 2026-12-31: «contra entrega» puntuaba como «contratar» y el pedido se iba a Suscripciones."""
    assert _atiende(texto, por_defecto, dueno) == "ventas"
