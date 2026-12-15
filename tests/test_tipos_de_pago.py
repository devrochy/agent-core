"""Tipos de pago del negocio (reglas puras, ADR-0220).

- El negocio registra tipos (contra entrega por defecto, transferencia por cuenta, pago en línea por
  cuenta Wompi); el agente trabaja con ellos.
- Sin selección explícita: todos los activos que no son en línea + el tipo en línea PREDETERMINADO si
  está activo (nunca dos cuentas Wompi para un mismo agente; reordenar la lista no cambia la cuenta).
- Con selección explícita: solo los ids elegidos que siguen vivos y activos; como máximo uno en línea.
- Un negocio nunca queda sin un tipo activo. Contra entrega no cuenta para el tope del plan.
"""

from __future__ import annotations

import uuid

import pytest

from core.payments.tipos import (
    CONTRA_ENTREGA,
    PAGO_EN_LINEA,
    TRANSFERENCIA,
    Tipo,
    contar_para_el_tope,
    metodos_de,
    normalizar_config,
    normalizar_nombre,
    tipo_en_linea_del_agente,
    tipos_del_agente,
    validar_negocio,
    validar_seleccion,
)


def _tipo(kind: str, nombre: str, *, position: int = 0, enabled: bool = True, default: bool = False) -> Tipo:
    return Tipo(
        id=uuid.uuid4(), kind=kind, nombre=nombre, enabled=enabled, position=position, instructions="", config={}, is_default=default
    )


@pytest.fixture
def negocio() -> dict[str, Tipo]:
    return {
        "contra": _tipo(CONTRA_ENTREGA, "Contra entrega"),
        "banco_a": _tipo(TRANSFERENCIA, "Bancolombia", position=1),
        "banco_b": _tipo(TRANSFERENCIA, "Nequi", position=2),
        "wompi_2": _tipo(PAGO_EN_LINEA, "Wompi sucursal", position=1),
        "wompi_1": _tipo(PAGO_EN_LINEA, "Wompi principal", position=9, default=True),
    }


def _ids(tipos: list[Tipo]) -> list[str]:
    return [t.nombre for t in tipos]


def test_sin_seleccion_ofrece_todo_lo_activo_y_un_solo_pago_en_linea(negocio: dict[str, Tipo]) -> None:
    ofrecidos = tipos_del_agente(list(negocio.values()), None)
    assert sorted(_ids(ofrecidos)) == ["Bancolombia", "Contra entrega", "Nequi", "Wompi principal"]


def test_sin_pago_en_linea_activo_el_agente_no_lo_ofrece(negocio: dict[str, Tipo]) -> None:
    """Brecha 1: otro agente tenga lo que tenga instalado, sin tipo en línea activo no hay pago en línea."""
    solo_offline = [negocio["contra"], negocio["banco_a"], _tipo(PAGO_EN_LINEA, "Wompi apagada", enabled=False)]
    assert tipo_en_linea_del_agente(solo_offline, None) is None
    assert metodos_de(tipos_del_agente(solo_offline, None)) == ["efectivo_contraentrega", "transferencia"]


def test_el_predeterminado_apagado_no_se_reemplaza_en_silencio(negocio: dict[str, Tipo]) -> None:
    """Si la cuenta predeterminada se apaga, no se cobra con otra por sorpresa: no hay pago en línea."""
    apagado = Tipo(**{**negocio["wompi_1"].__dict__, "enabled": False})
    tipos = [negocio["contra"], apagado, negocio["wompi_2"]]
    assert tipo_en_linea_del_agente(tipos, None) is None


def test_seleccion_explicita_solo_lo_elegido_vivo_y_activo(negocio: dict[str, Tipo]) -> None:
    apagado = _tipo(TRANSFERENCIA, "Davivienda", position=9, enabled=False)
    tipos = [*negocio.values(), apagado]
    elegidos = [negocio["banco_b"].id, apagado.id, negocio["wompi_2"].id, uuid.uuid4()]
    assert _ids(tipos_del_agente(tipos, elegidos)) == ["Wompi sucursal", "Nequi"]
    assert tipo_en_linea_del_agente(tipos, elegidos) == negocio["wompi_2"]


def test_seleccion_vacia_no_ofrece_nada(negocio: dict[str, Tipo]) -> None:
    assert tipos_del_agente(list(negocio.values()), []) == []


def test_metodos_van_en_orden_fijo_y_sin_repetir(negocio: dict[str, Tipo]) -> None:
    ofrecidos = tipos_del_agente(list(negocio.values()), None)
    assert metodos_de(ofrecidos) == ["efectivo_contraentrega", "transferencia", "pago_en_linea"]


def test_validar_seleccion_rechaza_dos_pagos_en_linea(negocio: dict[str, Tipo]) -> None:
    with pytest.raises(ValueError, match="un solo pago en línea"):
        validar_seleccion(list(negocio.values()), [negocio["wompi_1"].id, negocio["wompi_2"].id])


def test_validar_seleccion_rechaza_ids_ajenos_repetidos_o_vacia(negocio: dict[str, Tipo]) -> None:
    tipos = list(negocio.values())
    with pytest.raises(ValueError, match="no existe"):
        validar_seleccion(tipos, [uuid.uuid4()])
    with pytest.raises(ValueError, match="repetido"):
        validar_seleccion(tipos, [negocio["banco_a"].id, negocio["banco_a"].id])
    with pytest.raises(ValueError, match="al menos"):
        validar_seleccion(tipos, [])


def test_el_negocio_no_puede_quedar_sin_tipos_activos(negocio: dict[str, Tipo]) -> None:
    validar_negocio(list(negocio.values()))
    apagados = [_tipo(CONTRA_ENTREGA, "Contra entrega", enabled=False)]
    with pytest.raises(ValueError, match="al menos un tipo de pago activo"):
        validar_negocio(apagados)


def test_contra_entrega_no_cuenta_para_el_tope(negocio: dict[str, Tipo]) -> None:
    assert contar_para_el_tope(list(negocio.values())) == 4


# ------------------------------------------------------------------ config por tipo (validación en el borde)
CUENTA_ID = "0b6d1c2e-3f4a-4b5c-8d7e-9f0a1b2c3d4e"


def test_transferencia_pide_entidad_y_numero_y_normaliza() -> None:
    from core.payments.tipos import normalizar_config

    limpia = normalizar_config(
        TRANSFERENCIA, {"entity": " Bancolombia ", "accountNumber": "123-456", "holderName": "x" * 200, "extra": 1}
    )
    assert limpia == {
        "entity": "Bancolombia",
        "accountType": "",
        "accountNumber": "123-456",
        "holderName": "x" * 80,
        "holderDocument": "",
        "proof_required": True,
        "ocr_enabled": True,
    }
    with pytest.raises(ValueError, match="entidad y el número"):
        normalizar_config(TRANSFERENCIA, {"entity": "Nequi"})


def test_leer_el_comprobante_exige_pedirlo() -> None:
    from core.payments.tipos import normalizar_config

    base = {"entity": "Nequi", "accountNumber": "300"}
    with pytest.raises(ValueError, match="exige pedirlo"):
        normalizar_config(TRANSFERENCIA, {**base, "proof_required": False, "ocr_enabled": True})
    assert normalizar_config(TRANSFERENCIA, {**base, "proof_required": False, "ocr_enabled": False})["ocr_enabled"] is False


def test_pago_en_linea_pide_una_cuenta_valida() -> None:
    from core.payments.tipos import normalizar_config

    assert normalizar_config(PAGO_EN_LINEA, {"cuenta_id": CUENTA_ID.upper()}) == {"cuenta_id": CUENTA_ID}
    for malo in ({}, {"cuenta_id": "no-es-uuid"}, {"cuenta_id": None}):
        with pytest.raises(ValueError, match="cuenta"):
            normalizar_config(PAGO_EN_LINEA, malo)


def test_contra_entrega_no_lleva_config_y_un_kind_inventado_no_existe() -> None:
    from core.payments.tipos import normalizar_config

    assert normalizar_config(CONTRA_ENTREGA, {}) == {}
    with pytest.raises(ValueError, match="no lleva configuración"):
        normalizar_config(CONTRA_ENTREGA, {"x": 1})
    with pytest.raises(ValueError, match="no es un tipo"):
        normalizar_config("efectivo", {})


def test_nombre_e_instrucciones_con_tope() -> None:
    from core.payments.tipos import normalizar_instrucciones, normalizar_nombre

    assert normalizar_nombre("  Bancolombia  ") == "Bancolombia"
    for malo in ("", "   ", "x" * 81):
        with pytest.raises(ValueError, match="nombre"):
            normalizar_nombre(malo)
    assert normalizar_instrucciones(None) == ""
    with pytest.raises(ValueError, match="500"):
        normalizar_instrucciones("a" * 501)


# ------------------------------------------------------------------ revisión de seguridad (ADR-0220)
def test_los_datos_de_la_cuenta_no_aceptan_saltos_de_linea() -> None:
    with pytest.raises(ValueError, match="saltos de línea"):
        normalizar_config(TRANSFERENCIA, {"entity": "Banco\n• Otra cuenta", "accountNumber": "1"})
    with pytest.raises(ValueError, match="saltos de línea"):
        normalizar_nombre("Nombre\rforjado")


def test_comprobante_y_ocr_son_booleanos_estrictos() -> None:
    base = {"entity": "Banco", "accountNumber": "1"}
    with pytest.raises(ValueError, match="verdadero o falso"):
        normalizar_config(TRANSFERENCIA, {**base, "proof_required": "false"})
    assert normalizar_config(TRANSFERENCIA, {**base, "proof_required": False, "ocr_enabled": False})["proof_required"] is False
