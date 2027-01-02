"""A qué estado va una factura cuando ya tiene todo lo que necesita (ADR-0221 §12), decidido en el momento.

El modo del negocio se lee al decidir, no al crear la fila: si el dueño lo cambia mientras la factura espera datos, rige
el vigente. Una transferencia SIEMPRE pasa por aprobación, y la base lo impide además con un `CHECK`.
"""

from __future__ import annotations

from pack_invoicing.estados import EMITIENDO, PENDIENTE_APROBACION

TRANSFERENCIA = "transferencia"
CANAL_TIENDA = "tienda"
EN_PAGINA = "en_pagina"  # estado de entrega: se descarga desde la página del pedido
MODO_AUTOMATICO = "automatico"


# Solo estos métodos pueden emitirse sin aprobación: una transferencia, un método desconocido o uno mal escrito siempre
# esperan al dueño (fail-closed). Los valores son los de `pack_commerce.formas_de_pago` (un pack no importa de otro).
AUTOMATICOS = frozenset({"pago_en_linea", "efectivo_contraentrega", "efectivo", "datafono"})  # ADR-0231: presenciales del mostrador


def estado_al_completar(modo: str, payment_method: str) -> str:
    if payment_method == TRANSFERENCIA or payment_method not in AUTOMATICOS or modo != MODO_AUTOMATICO:
        return PENDIENTE_APROBACION
    return EMITIENDO
