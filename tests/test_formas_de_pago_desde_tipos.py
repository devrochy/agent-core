"""Formas de pago de comercio calculadas desde los tipos del negocio (ADR-0220, HU-PAG-03).

Reglas puras: lo que ve el agente y el shim `payment-forms` sale de `Tipo` + la selección del agente, no de
`CRMConfig`. Un tipo solo existe completo, así que ya no hay «Falta configurar»: o se ofrece o no.
"""

from __future__ import annotations

import uuid

from pack_commerce import formas_de_pago as fp

from core.payments.tipos import Tipo


def _t(kind: str, nombre: str = "x", *, enabled: bool = True, default: bool = False, config: dict | None = None, pos: int = 0) -> Tipo:
    return Tipo(uuid.uuid4(), kind, nombre, enabled, pos, "", config or {}, default)


def _banco(numero: str = "123", *, proof: bool = True, ocr: bool = True, enabled: bool = True) -> Tipo:
    return _t(
        "transferencia", "Banco", enabled=enabled,
        config={"entity": "Bancolombia", "accountNumber": numero, "proof_required": proof, "ocr_enabled": ocr},
    )


def _linea() -> Tipo:
    return _t("pago_en_linea", "Wompi", default=True, config={"cuenta_id": str(uuid.uuid4())})


def test_sin_seleccion_del_agente_el_prompt_no_lleva_la_referencia() -> None:
    tipos = [_t("contra_entrega"), _banco(), _linea()]
    assert fp.metodos_desde_tipos(tipos, None) is None  # valor por defecto: el prompt queda como antes
    # Pero el pedido sí se valida contra lo que ofrece: todo lo activo.
    assert fp.metodos_ofrecidos_desde_tipos(tipos, None) == ["efectivo_contraentrega", "transferencia", "pago_en_linea"]


def test_la_seleccion_restringe_lo_que_ofrece() -> None:
    contra, banco = _t("contra_entrega"), _banco()
    tipos = [contra, banco, _linea()]
    assert fp.metodos_desde_tipos(tipos, [banco.id]) == ["transferencia"]
    assert fp.metodos_ofrecidos_desde_tipos(tipos, [banco.id]) == ["transferencia"]


def test_un_tipo_apagado_no_se_ofrece() -> None:
    tipos = [_t("contra_entrega"), _banco(enabled=False), _linea()]
    assert fp.metodos_ofrecidos_desde_tipos(tipos, None) == ["efectivo_contraentrega", "pago_en_linea"]


def test_estados_para_el_shim_activa_o_apagada() -> None:
    tipos = [_t("contra_entrega"), _banco()]
    por_metodo = {e.method: e for e in fp.estados_desde_tipos(tipos, None)}
    assert [por_metodo[m].estado for m in fp.METODOS] == ["activa", "activa", "apagada"]
    assert por_metodo["pago_en_linea"].falta == "Registra una cuenta de pago en línea en la sección Pagos de Configuración."


def test_cuentas_de_transferencia_en_la_forma_de_siempre_y_solo_las_ofrecidas() -> None:
    a, b = _banco("111"), _banco("222")
    cuentas = fp.cuentas_desde_tipos([a, b, _linea()], [a.id])
    assert cuentas == [{"entity": "Bancolombia", "accountType": "", "accountNumber": "111", "holderName": "", "holderDocument": ""}]


def test_leer_comprobante_si_alguna_cuenta_ofrecida_lo_pide() -> None:
    sin, con = _banco("1", ocr=False), _banco("2", ocr=True)
    assert fp.leer_comprobante_desde_tipos([sin]) is False
    assert fp.leer_comprobante_desde_tipos([sin, con]) is True
    assert fp.leer_comprobante_desde_tipos([]) is True  # valor por defecto histórico
