"""Plan de la migración de datos a tipos de pago (ADR-0220, HU-PAG-04): reglas puras, sin base.

Entra lo que los packs guardaban (cuentas Wompi por agente, cuentas de transferencia, formas de pago, cuenta informativa
de cobranza) y sale qué tipos crear y qué selección guarda cada agente. Idempotente: lo que ya existe no se vuelve a crear.
"""

from __future__ import annotations

import uuid

from core.payments.migracion import AgenteEntrada, planear
from core.payments.tipos import Tipo

BANCO = {"entity": "Bancolombia", "accountType": "Ahorros", "accountNumber": "123", "holderName": "Ana", "holderDocument": ""}
NEQUI = {"entity": "Nequi", "accountNumber": "300"}
CUENTA_A, CUENTA_B = str(uuid.uuid4()), str(uuid.uuid4())


def _agente(n: int, **kw) -> AgenteEntrada:  # type: ignore[no-untyped-def]
    base = {"agent_id": uuid.UUID(int=n), "tiene_comercio": True, "tiene_pagos": False, "cuenta_id": None,
            "cuentas": [], "formas": None, "proof": True, "ocr": True}
    return AgenteEntrada(**{**base, **kw})


def _claves(plan) -> list[str]:  # type: ignore[no-untyped-def]
    return [t.clave for t in plan.crear]


def test_cuenta_wompi_de_un_agente_pasa_a_tipo_en_linea_y_la_primera_es_la_predeterminada() -> None:
    plan = planear([], [_agente(2, tiene_pagos=True, cuenta_id=CUENTA_B), _agente(1, tiene_pagos=True, cuenta_id=CUENTA_A)], None)
    assert _claves(plan) == [f"o:{CUENTA_A}", f"o:{CUENTA_B}"]  # por agent_id: determinista
    assert all(t.kind == "pago_en_linea" for t in plan.crear)


def test_las_cuentas_de_transferencia_se_deduplican_entre_agentes_y_guardan_comprobante_y_ocr() -> None:
    plan = planear([], [_agente(1, cuentas=[BANCO], ocr=False), _agente(2, cuentas=[BANCO, NEQUI])], None)
    assert _claves(plan) == ["t:bancolombia|123", "t:nequi|300"]
    banco = plan.crear[0]
    assert banco.config["entity"] == "Bancolombia" and banco.config["proof_required"] is True and banco.config["ocr_enabled"] is False
    assert any("difiere" in a for a in plan.avisos)  # el segundo agente la tenía con OCR: manda el primero y se avisa
    assert plan.crear[0].nombre == "Bancolombia"


def test_idempotente_lo_que_ya_existe_no_se_crea() -> None:
    existente = Tipo(uuid.uuid4(), "transferencia", "Bancolombia", True, 1, "", {**BANCO, "proof_required": True, "ocr_enabled": True}, False)
    plan = planear([existente], [_agente(1, cuentas=[BANCO])], None)
    assert plan.crear == []


def test_la_cuenta_informativa_de_cobranza_se_absorbe_como_transferencia() -> None:
    cobranza = {"pago_titular": "Tienda", "pago_banco": "Davivienda", "pago_tipo_cuenta": "corriente", "pago_numero_cuenta": "999", "pago_alias": ""}
    plan = planear([], [], cobranza)
    (tipo,) = plan.crear
    assert tipo.kind == "transferencia" and tipo.nombre == "Davivienda"
    assert tipo.config["accountNumber"] == "999" and tipo.config["holderName"] == "Tienda" and tipo.config["accountType"] == "corriente"


def test_cobranza_solo_con_alias_usa_el_alias_como_numero_y_vacia_no_crea_nada() -> None:
    (tipo,) = planear([], [], {"pago_alias": "@tienda", "pago_titular": "T"}).crear
    assert tipo.config["accountNumber"] == "@tienda" and tipo.config["entity"] == "Llave"
    assert planear([], [], {"pago_banco": "", "pago_numero_cuenta": "", "pago_alias": ""}).crear == []


def test_agente_sin_formas_que_ve_todo_lo_del_negocio_no_necesita_seleccion() -> None:
    plan = planear([], [_agente(1, cuentas=[BANCO]), _agente(2, cuentas=[BANCO])], None)
    assert plan.selecciones == {}  # el valor por defecto ya es lo que ofrecían


def test_agente_con_una_cuenta_distinta_recibe_seleccion_explicita() -> None:
    plan = planear([], [_agente(1, cuentas=[BANCO]), _agente(2, cuentas=[NEQUI])], None)
    assert plan.selecciones == {uuid.UUID(int=1): ["c", "t:bancolombia|123"], uuid.UUID(int=2): ["c", "t:nequi|300"]}


def test_las_formas_apagadas_del_agente_se_respetan() -> None:
    formas = [{"method": "efectivo_contraentrega", "enabled": False}, {"method": "transferencia", "enabled": True}]
    plan = planear([], [_agente(1, cuentas=[BANCO], formas=formas)], None)
    assert plan.selecciones == {uuid.UUID(int=1): ["t:bancolombia|123"]}


def test_el_pago_en_linea_del_agente_es_el_de_su_cuenta_y_si_no_el_predeterminado() -> None:
    plan = planear([], [_agente(1, tiene_pagos=True, cuenta_id=CUENTA_A), _agente(2, tiene_pagos=True, cuenta_id=CUENTA_B)], None)
    assert plan.selecciones == {uuid.UUID(int=2): ["c", f"o:{CUENTA_B}"]}  # el 1 usa la predeterminada (A): valor por defecto


def test_la_cuenta_de_cobranza_no_se_le_ofrece_a_un_agente_que_no_la_tenia() -> None:
    cobranza = {"pago_banco": "Davivienda", "pago_numero_cuenta": "999"}
    plan = planear([], [_agente(1, cuentas=[BANCO])], cobranza)
    assert _claves(plan) == ["t:bancolombia|123", "t:davivienda|999"]
    assert plan.selecciones == {uuid.UUID(int=1): ["c", "t:bancolombia|123"]}


def test_agente_con_todo_apagado_no_recibe_seleccion_vacia_y_se_avisa() -> None:
    formas = [{"method": "efectivo_contraentrega", "enabled": False}]
    plan = planear([], [_agente(1, formas=formas)], None)
    assert plan.selecciones == {} and any("sin formas" in a for a in plan.avisos)


def test_pagos_instalado_sin_cuenta_pide_accion_manual_y_no_inventa_una() -> None:
    plan = planear([], [_agente(1, tiene_pagos=True, cuenta_id=None)], None)
    assert plan.crear == [] and any("registra la cuenta" in a.lower() for a in plan.avisos)
