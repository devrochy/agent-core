"""Smoke de test 2026-11-30 (Gimnasio Pollito) · la cotización y la inscripción piden los MISMOS datos.

El agente tenía la política `suscripciones.inscribirse → id_document: requerido`. `inscribir` la aplicaba pero
`cotizar` solo leía la configuración del módulo: dijo `pide_documento=false`, el agente nunca pidió el documento y
`sub_inscribir` rechazó cinco veces con `faltan_datos`. Hoy las dos salen de `_requeridos_del_turno`. Sin BD.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from types import SimpleNamespace

import pack_subscriptions.inscripcion as insc
import pytest

import core.datos_cliente.legado as legado
from core.subscriptions import SubscriptionError
from core.subscriptions.tools import CAMPOS_DEL_CLIENTE

AGENTE = uuid.uuid4()
DATOS_DEL_CLIENTE = {"nombre": "Juanita Castaño", "email": "juanita@x.co", "telefono": "3125478933"}


@pytest.fixture()
def escenario(monkeypatch):
    """Configuración por defecto del módulo (nombre, correo, teléfono) y un plan de pago; la política del agente
    la fija cada test con `politica[...]`."""
    politica: dict[uuid.UUID | None, dict[str, str]] = {}
    config = SimpleNamespace(campos_de_inscripcion=["nombre", "email", "telefono"], monto_alto_inscripcion=None,
                             varias_por_cliente=False)
    plan = SimpleNamespace(codigo="ANUAL", nombre="Anual", precio=Decimal("1290000"), moneda="COP",
                           periodicidad="anual", trial_dias=0, id=uuid.uuid4())

    async def _config():
        return config

    async def _plan(codigo):
        return plan

    async def _ajustes(accion, agent_id=None):
        return politica.get(agent_id, {})

    async def _sin_sobre(*args, **kwargs):
        return None

    monkeypatch.setattr(insc, "_config", _config)
    monkeypatch.setattr(insc, "_plan_o_error", _plan)
    monkeypatch.setattr(insc, "_evaluar_datos", _sin_sobre)
    monkeypatch.setattr(insc, "_agente_del_turno", lambda: AGENTE)
    monkeypatch.setattr(legado, "ajustes_de", _ajustes)
    return politica


async def _pide(cotizacion: dict) -> set[str]:
    return {c for c in CAMPOS_DEL_CLIENTE if c in cotizacion["datos_requeridos"]}


async def test_sin_ajustes_del_dueno_se_piden_los_datos_de_siempre(escenario) -> None:
    cot = await insc.cotizar("ANUAL")
    assert cot["datos_requeridos"] == ["nombre", "email", "telefono"]


async def test_la_cotizacion_pide_el_documento_cuando_el_agente_lo_exige(escenario) -> None:
    escenario[AGENTE] = {"id_document": "requerido"}
    cot = await insc.cotizar("ANUAL")
    assert await _pide(cot) == {"nombre", "email", "telefono", "documento"}


async def test_inscribir_rechaza_con_los_mismos_campos_que_la_cotizacion_pidio(escenario) -> None:
    """La regresión: lo que la cotización NO pide tampoco lo exige `inscribir`, y al revés."""
    escenario[AGENTE] = {"id_document": "requerido"}
    pedidos = (await insc.cotizar("ANUAL"))["datos_requeridos"]
    # Con todo lo que la cotización pidió, la validación pasa.
    completos = {**DATOS_DEL_CLIENTE, "documento": "1020304050"}
    datos, documento = insc.validar_datos(pedidos, completos, origen="agente")
    assert documento == "1020304050" and datos == DATOS_DEL_CLIENTE
    # Sin el documento, `inscribir` rechaza nombrando justo el que la cotización pidió.
    with pytest.raises(SubscriptionError) as e:
        await insc.inscribir(customer_id=uuid.uuid4(), plan_code="ANUAL", datos_alta=DATOS_DEL_CLIENTE, monto_esperado=1290000)
    assert e.value.code == "faltan_datos" and e.value.data["faltan"] == ["documento"]
    assert "documento de identidad" in str(e.value)
    assert e.value.as_result()["faltan"] == ["documento"]


async def test_la_politica_baja_un_dato_tanto_en_la_cotizacion_como_en_inscribir(escenario) -> None:
    escenario[AGENTE] = {"phone": "no_pedir"}
    assert (await insc.cotizar("ANUAL"))["datos_requeridos"] == ["nombre", "email"]
    with pytest.raises(SubscriptionError) as e:  # sigue exigiendo lo demás: aquí falta el correo
        await insc.inscribir(customer_id=uuid.uuid4(), plan_code="ANUAL", datos_alta={"nombre": "Ana"}, monto_esperado=1290000)
    assert e.value.data["faltan"] == ["email"]


async def test_sin_agente_en_el_turno_la_cotizacion_usa_la_lista_del_modulo(escenario, monkeypatch) -> None:
    """Panel u otra llamada fuera de una conversación: nada de política por agente, y no falla."""
    monkeypatch.setattr(insc, "_agente_del_turno", lambda: None)
    escenario[AGENTE] = {"id_document": "requerido"}
    assert (await insc.cotizar("ANUAL"))["datos_requeridos"] == ["nombre", "email", "telefono"]


async def test_si_la_politica_no_se_puede_leer_se_usa_la_lista_del_modulo(escenario, monkeypatch) -> None:
    async def _rota(accion, agent_id=None):
        raise RuntimeError("bd caída")

    monkeypatch.setattr(legado, "ajustes_de", _rota)
    # `requeridos_efectivos` no captura: el helper del pack lo hace y cae a la lista del módulo.
    assert await insc._requeridos_del_turno(SimpleNamespace(campos_de_inscripcion=["nombre", "email"])) == ["nombre", "email"]


class _LlegoALaBase(Exception):
    """Centinela: la validación de datos pasó y `inscribir` siguió hacia la base."""


async def test_la_landing_no_exige_el_documento_que_su_formulario_no_pide(escenario, monkeypatch) -> None:
    """Alta de test 2026-11-30: la lista del negocio traía `documento` y toda alta de la landing salía `faltan_datos`."""
    config = await insc._config()
    config.campos_de_inscripcion = ["negocio", "vertical", "nombre", "documento", "email", "telefono"]

    async def _a_la_base(_customer_id):
        raise _LlegoALaBase

    monkeypatch.setattr(insc, "_cliente_del_negocio", _a_la_base)
    datos = {**DATOS_DEL_CLIENTE, "negocio": "Gym Rob", "vertical": "suscripciones"}
    kw = {"customer_id": uuid.uuid4(), "plan_code": "ANUAL", "datos_alta": datos}
    with pytest.raises(_LlegoALaBase):
        await insc.inscribir(**kw, origen="landing")
    # El chat sí lo exige: la lista del negocio manda donde hay quien lo pida.
    with pytest.raises(SubscriptionError) as e:
        await insc.inscribir(**kw, origen="agente")
    assert e.value.code == "faltan_datos"


def test_solo_la_landing_cobra_con_el_agente_que_trae_en_terminos() -> None:
    """El agente de cobro lo arma el servidor para la landing; en cualquier otro origen se ignora."""
    agente = uuid.uuid4()
    assert insc._agente_de_la_inscripcion("landing", {"agente_id": str(agente)}) == agente
    assert insc._agente_de_la_inscripcion("agente", {"agente_id": str(agente)}) is None
    assert insc._agente_de_la_inscripcion("landing", {"agente_id": "no-es-uuid"}) is None
    assert insc._agente_de_la_inscripcion("landing", None) is None
