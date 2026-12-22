"""Fichas y verificación de hechos (HU-INMO-17): piezas puras, sin base de datos ni Redis.

Cubre los criterios de la HU que no necesitan el stack: el bloque de la ficha, la dirección reservada según `revelar_direccion` y
el verificador del core con las afirmaciones del pack («precio inventado»)."""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from pack_inmobiliario import ficha
from pack_inmobiliario.afirmaciones import afirmaciones
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.skills import _ficha_sin_bloque

from core.orchestrator.verificador import Evidencia, verificar


def _ficha(**cambios: Any) -> ficha.Ficha:
    base: dict[str, Any] = {
        "id": uuid.uuid4(), "codigo": "A-001", "titulo": "Apartamento Palermo", "tipo": "apartamento", "operacion": "arriendo",
        "precio_venta": None, "canon_mensual": Decimal("1850000"), "valor_administracion": Decimal("320000"), "habitaciones": 3,
        "banos": Decimal("2.0"), "area_m2": Decimal("78.50"), "estrato": 4, "parqueaderos": 1,
        "caracteristicas": ("balcon", "ascensor"), "barrio": "Palermo", "ciudad": "Manizales",
        "descripcion": "Hermoso, en la Cra 23 # 45-67", "direccion": "Cra 23 # 45-67", "portada_key": None,
    }
    return ficha.Ficha(**{**base, **cambios})


CERCA = {
    "colegio": {"nombre": "Colegio Palermo", "distancia_m": 320, "conteo_radio": 2},
    "transporte_masivo": {"nombre": "Estación Fundadores", "distancia_m": 1640, "conteo_radio": 1},
}


# ------------------------------------------------------------------------------------------------ bloque
def test_la_ficha_trae_precio_area_habitaciones_y_cercanias_redondeadas() -> None:
    bloque = ficha.bloque_ficha(2, _ficha(), CERCA, InmobiliarioConfig(), con_direccion=False)
    assert "*2. Apartamento Palermo* · Palermo" in bloque
    assert "Canon mensual: $1.850.000" in bloque and "Administración: $320.000" in bloque
    assert "78,5 m² · 3 hab · 2 baños · 1 parqueadero · estrato 4" in bloque
    assert "Colegio: Colegio Palermo, a 300 m" in bloque and "Transporte masivo: Estación Fundadores, a 1,6 km" in bloque
    assert "a 320 m" not in bloque and "1640" not in bloque  # nunca la distancia exacta


def test_con_la_direccion_reservada_no_sale_ni_la_direccion_ni_la_descripcion() -> None:
    config = InmobiliarioConfig(texto_ficha_direccion_reservada="Dirección al agendar.")
    bloque = ficha.bloque_ficha(1, _ficha(), CERCA, config, con_direccion=False)
    assert "Cra 23" not in bloque and "Hermoso" not in bloque and "Dirección:" not in bloque
    assert bloque.endswith("Dirección al agendar.")


def test_con_la_direccion_revelada_sale_la_direccion() -> None:
    bloque = ficha.bloque_ficha(1, _ficha(), CERCA, InmobiliarioConfig(), con_direccion=True)
    assert "Dirección: Cra 23 # 45-67" in bloque and "dirección exacta te la damos" not in bloque


def test_una_venta_y_arriendo_muestra_los_dos_precios() -> None:
    bloque = ficha.bloque_ficha(
        1, _ficha(operacion="venta_arriendo", precio_venta=Decimal("420000000")), {}, InmobiliarioConfig(), con_direccion=False
    )
    assert "venta y arriendo" in bloque and "Precio de venta: $420.000.000" in bloque and "Canon mensual: $1.850.000" in bloque


# ------------------------------------------------------------------------------------------------ dirección reservada
@pytest.mark.asyncio
@pytest.mark.parametrize(("modo", "esperado"), [("siempre", True), ("nunca", False), ("tras_agendar", False)])
async def test_la_direccion_depende_de_revelar_direccion_y_de_la_visita(
    modo: str, esperado: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def sin_visita(c: uuid.UUID, i: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr(ficha, "tiene_visita_confirmada", sin_visita)  # sin visita de ese cliente a ese inmueble
    config = InmobiliarioConfig(revelar_direccion=modo)  # type: ignore[arg-type]
    assert await ficha.puede_ver_direccion(config, uuid.uuid4(), uuid.uuid4()) is esperado


@pytest.mark.asyncio
async def test_tras_agendar_se_abre_cuando_hay_visita_de_ese_cliente(monkeypatch: pytest.MonkeyPatch) -> None:
    cliente, inmueble = uuid.uuid4(), uuid.uuid4()
    consultas: list[tuple[uuid.UUID, uuid.UUID]] = []

    async def con_visita(c: uuid.UUID, i: uuid.UUID) -> bool:
        consultas.append((c, i))
        return True

    monkeypatch.setattr(ficha, "tiene_visita_confirmada", con_visita)
    assert await ficha.puede_ver_direccion(InmobiliarioConfig(revelar_direccion="tras_agendar"), cliente, inmueble) is True
    assert consultas == [(cliente, inmueble)]


# ------------------------------------------------------------------------------------------------ lo que ve el modelo
def test_el_modelo_recibe_los_montos_numericos_bajo_claves_verificables_y_sin_direccion_reservada() -> None:
    datos = ficha.para_el_modelo(1, _ficha(), con_direccion=False, tiene_portada=True)
    assert datos["precios"] == {"arriendo_mensual": {"monto": 1850000}, "administracion": {"monto": 320000}}
    assert "direccion" not in datos and "Cra 23" not in str(datos) and datos["direccion_revelada"] is False
    assert datos["area_m2"] == 78.5 and datos["habitaciones"] == 3 and datos["disponibilidad"] == "publicado"
    assert "distancia" not in str(datos)  # las cercanías salen solo en el bloque


def test_con_la_direccion_revelada_el_modelo_la_recibe() -> None:
    assert ficha.para_el_modelo(1, _ficha(), con_direccion=True, tiene_portada=False)["direccion"] == "Cra 23 # 45-67"


def test_la_auditoria_no_guarda_el_bloque_la_portada_ni_la_direccion() -> None:
    resultado = {"estado": "ok", "direccion": "Cra 23", "_safe_append": "bloque", "_image_url": "https://x/firmada", "n": 1}
    assert _ficha_sin_bloque(resultado) == {"estado": "ok", "n": 1}


# ------------------------------------------------------------------------------------------------ verificador del core
def _resultado_de_ficha(**cambios: Any) -> dict[str, Any]:
    """Lo que `inmo_ver_ficha` le entrega al loop: datos del modelo más la marca de la tool que pone el core."""
    return {"estado": "ok", **ficha.para_el_modelo(1, _ficha(**cambios), con_direccion=False, tiene_portada=True), "_tool_name": "inmo_ver_ficha"}


@pytest.mark.asyncio
async def test_un_precio_que_ninguna_accion_devolvio_falla_el_verificador() -> None:
    evidencia = Evidencia.desde([_resultado_de_ficha()])
    veredicto = verificar("Está en $1.500.000 al mes.", evidencia, await afirmaciones())
    assert veredicto.passed is False and veredicto.motivo == "monto_sin_evidencia"


@pytest.mark.asyncio
@pytest.mark.parametrize("texto", ["El canon es $1.850.000 al mes.", "Más $320.000 de administración.", "Son $1.850.000 y $320.000 de administración."])
async def test_los_montos_de_la_ficha_pasan_el_verificador(texto: str) -> None:
    veredicto = verificar(texto, Evidencia.desde([_resultado_de_ficha()]), await afirmaciones())
    assert veredicto.passed is True, veredicto.motivo


@pytest.mark.asyncio
async def test_el_precio_de_venta_de_la_ficha_se_verifica_y_otro_no() -> None:
    resultado = _resultado_de_ficha(operacion="venta", canon_mensual=None, precio_venta=Decimal("420000000"))
    evidencia = Evidencia.desde([resultado])
    assert verificar("Cuesta $420.000.000.", evidencia, await afirmaciones()).passed is True
    assert verificar("Cuesta $400.000.000.", evidencia, await afirmaciones()).passed is False


@pytest.mark.asyncio
async def test_decir_que_se_envio_la_ficha_exige_que_la_herramienta_haya_corrido_en_el_turno() -> None:
    sin_tool = verificar("Listo, te envío la ficha con las fotos.", Evidencia.desde([]), await afirmaciones())
    assert sin_tool.passed is False and sin_tool.afirmacion == "ficha_enviada"
    con_tool = verificar("Listo, te envío la ficha con las fotos.", Evidencia.desde([_resultado_de_ficha()]), await afirmaciones())
    assert con_tool.passed is True


@pytest.mark.asyncio
async def test_un_link_de_mapa_inventado_se_quita_y_la_frase_falla() -> None:
    texto = "Te paso el link del mapa del inmueble: https://maps.example.com/xyz"
    veredicto = verificar(texto, Evidencia.desde([_resultado_de_ficha()]), await afirmaciones())
    assert veredicto.urls_quitadas == 1
    assert veredicto.passed is False and veredicto.afirmacion == "link_inmueble"


@pytest.mark.asyncio
@pytest.mark.parametrize("texto", ["¿Quieres que te envíe la ficha?", "Si quieres, te mando la ficha después."])
async def test_las_preguntas_y_los_condicionales_no_son_afirmaciones(texto: str) -> None:
    assert verificar(texto, Evidencia.desde([]), await afirmaciones()).passed is True


@pytest.mark.parametrize(
    ("texto", "tool"),
    [
        ("Listo, tu visita al apartamento quedó agendada para el sábado.", "inmo_agendar_visita"),
        ("Ya agendé tu visita para el sábado.", "inmo_agendar_visita"),
        ("Quedó reprogramada tu visita.", "inmo_reprogramar_visita"),
        ("Tu visita quedó cancelada.", "inmo_cancelar_visita"),
    ],
)
@pytest.mark.asyncio
async def test_una_visita_se_afirma_solo_con_su_accion_del_turno(texto: str, tool: str) -> None:
    assert verificar(texto, Evidencia.desde([]), await afirmaciones()).passed is False
    # `_ok` lo pone el loop según traiga `error`.
    fallida = {"estado": "horario_ocupado", "error": "horario_ocupado", "_ok": False, "_tool_name": tool}
    assert verificar(texto, Evidencia.desde([fallida]), await afirmaciones()).passed is False
    assert verificar(texto, Evidencia.desde([{"estado": "ok", "_tool_name": tool}]), await afirmaciones()).passed is True


@pytest.mark.parametrize(
    "texto",
    [
        "Tu visita está agendada para el sábado a las 10:00.",  # recuerda una que ya existía
        "Tu cita quedó agendada para el martes.",  # de un agente de citas que comparte la conexión
        "¿Quieres que agende la visita para el sábado?",
        "Tu visita no quedó agendada: ese horario se ocupó.",
    ],
)
@pytest.mark.asyncio
async def test_lo_que_no_afirma_una_visita_nueva_pasa(texto: str) -> None:
    assert verificar(texto, Evidencia.desde([]), await afirmaciones()).passed is True
