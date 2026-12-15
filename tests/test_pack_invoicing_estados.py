"""ADR-0221 · HU-FAC-03 · tabla de transiciones, cálculo de montos e IVA, datos del cliente y destino (sin base)."""

from __future__ import annotations

import itertools
from decimal import Decimal

import pytest
from pack_invoicing import calculo, datos_cliente, destino, estados
from pack_invoicing.estados import puede_pasar


def test_la_tabla_de_transiciones_es_exactamente_la_del_adr() -> None:
    permitidas = {(d, h) for d, h in itertools.product(estados.ESTADOS, repeat=2) if puede_pasar(d, h, pending_reason="reintentos_agotados", consulta_resultado="no_encontrada")}
    assert permitidas == set(estados.TRANSICIONES)
    # `emitida` y `descartada` son terminales.
    assert not any(d in estados.TERMINALES for d, _ in estados.TRANSICIONES)


@pytest.mark.parametrize("motivo", sorted(estados.MOTIVOS_SOLO_DESCARTAR))
def test_un_dato_roto_solo_se_descarta(motivo: str) -> None:
    assert puede_pasar("requiere_revision", "descartada", pending_reason=motivo)
    assert not puede_pasar("requiere_revision", "emitiendo", pending_reason=motivo, consulta_resultado="no_encontrada")


@pytest.mark.parametrize("motivo", sorted(estados.MOTIVOS_CON_CONSULTA))
def test_reintentos_agotados_se_descarta_solo_con_consulta_registrada(motivo: str) -> None:
    assert not puede_pasar("requiere_revision", "descartada", pending_reason=motivo)
    assert not puede_pasar("requiere_revision", "descartada", pending_reason=motivo, consulta_resultado="encontrada")
    assert puede_pasar("requiere_revision", "descartada", pending_reason=motivo, consulta_resultado="no_encontrada")
    assert puede_pasar("requiere_revision", "emitiendo", pending_reason=motivo)


def test_estado_al_completar_respeta_el_modo_y_la_transferencia() -> None:
    assert destino.estado_al_completar("automatico", "pago_en_linea") == "emitiendo"
    assert destino.estado_al_completar("aprobar", "pago_en_linea") == "pendiente_aprobacion"
    assert destino.estado_al_completar("automatico", "transferencia") == "pendiente_aprobacion"


def _payload(**extra: object) -> dict[str, object]:
    base: dict[str, object] = {
        "snapshot": "order/1",
        "order_id": "0b1e5a26-6a39-4c2e-9d3c-5a0c8a1f1d11",
        "customer_id": "7f2e5a26-6a39-4c2e-9d3c-5a0c8a1f1d22",
        "payment_method": "wompi",
        "currency": "cop",
        "subtotal": "119000.00",
        "discount": "0",
        "total": "119000.00",
        "lines": [{"description": "Camiseta", "quantity": 2, "unit_price": "59500", "line_total": "119000.00"}],
    }
    base.update(extra)
    return base


def test_la_foto_se_lee_en_decimal_y_cuadra() -> None:
    foto = calculo.leer_foto(_payload())
    assert foto.total == Decimal("119000.00") and foto.currency == "COP" and foto.cuadra


def test_la_tolerancia_es_de_un_centavo() -> None:
    assert calculo.leer_foto(_payload(discount="0.01", subtotal="119000.00", total="118999.00")).cuadra is False
    assert calculo.leer_foto(_payload(total="119000.01")).cuadra


@pytest.mark.parametrize(
    "malo",
    [
        {"snapshot": "order/2"},
        {"snapshot": None},
        {"total": "NaN"},
        {"total": "-5"},
        {"total": True},
        {"total": "1e400"},
        {"lines": "no"},
        {"lines": [{"description": "x", "quantity": 0, "unit_price": "1", "line_total": "0"}]},
        {"lines": [{"description": "x", "quantity": True, "unit_price": "1", "line_total": "1"}]},
        {"order_id": "no-es-uuid"},
    ],
)
def test_una_foto_ilegible_no_se_adivina(malo: dict[str, object]) -> None:
    with pytest.raises(calculo.FotoIlegible):
        calculo.leer_foto(_payload(**malo))


def test_el_texto_largo_se_acota() -> None:
    foto = calculo.leer_foto(_payload(lines=[{"description": "x" * 5000, "quantity": 1, "unit_price": "1", "line_total": "1"}], subtotal="1", total="1"))
    assert len(foto.renglones[0].description) <= 300


def test_iva_incluido_en_el_total() -> None:
    assert calculo.impuesto(Decimal("119000.00"), responsable_de_iva=True, tarifa=Decimal("19")) == (Decimal("19000.00"), Decimal("19.00"))
    assert calculo.impuesto(Decimal("119000.00"), responsable_de_iva=False, tarifa=Decimal("19")) == (Decimal("0.00"), None)
    assert calculo.impuesto(Decimal("100.00"), responsable_de_iva=True, tarifa=Decimal("0")) == (Decimal("0.00"), None)


def test_los_datos_del_cliente_se_limpian_y_se_acotan() -> None:
    datos = datos_cliente.limpiar({"name": "  Ana‮\x00 Pérez ", "tax_id": "1" * 100, "email": None, "otro": "x"})
    assert datos == {"name": "Ana Pérez", "tax_id": "1" * 40}


def test_que_datos_faltan_segun_el_tipo_de_documento() -> None:
    assert datos_cliente.faltantes({"name": "Ana", "phone": "300"}, "comprobante_interno") == []
    assert datos_cliente.faltantes({"name": "Ana"}, "comprobante_interno") == ["contact"]
    assert datos_cliente.faltantes({"name": "Ana", "email": "a@b.co"}, "factura_electronica") == ["tax_id_type", "tax_id"]


@pytest.mark.parametrize("metodo", ["transferencia", "Transferencia", "", "desconocido", "wompi"])
def test_todo_lo_que_no_es_automatico_espera_aprobacion(metodo: str) -> None:
    assert destino.estado_al_completar("automatico", metodo) == "pendiente_aprobacion"


def test_un_documento_sin_renglones_o_en_cero_no_cuadra() -> None:
    assert calculo.leer_foto(_payload(lines=[], subtotal="0", total="0")).cuadra is False


def test_datos_del_perfil_sin_forma_fiscal_se_piden_de_nuevo() -> None:
    perfil = {"name": "Ana", "email": "no-es-correo", "tipo_documento": "foo", "id_document": "12 34 !"}
    datos = datos_cliente.desde_perfil(perfil, nombre_cliente=None, telefono=None)
    assert "email" not in datos and "tax_id_type" not in datos and "tax_id" not in datos
