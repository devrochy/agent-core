"""Datos de transferencia del negocio (HU-SUB-24, adenda de ADR-0067; ADR-0220).

El negocio escribe sus cuentas una sola vez, como tipos de pago de transferencia (Configuración › Pagos). Comercio y
suscripciones las leen del core sin importarse entre sí (invariante nº5). Ya no hay registro de proveedores.

El bloque de texto lo arma `formatear_cuentas` y nunca el LLM: las cuentas son datos del negocio
que se imprimen tal cual, no instrucciones (invariante nº7). Comercio y suscripciones usan la misma
función para que el cliente vea el mismo bloque en el chat de ventas y en el aviso de cobro.
"""

from __future__ import annotations

import uuid
from typing import Any


def formatear_cuentas(cuentas: list[dict[str, Any]] | None) -> str:
    """Bloque «Datos para tu transferencia» o `""` si no hay cuentas. Una línea por cuenta."""
    if not cuentas:
        return ""
    lineas = ["💳 Datos para tu transferencia:"]
    for cuenta in cuentas:
        linea = f"• {cuenta.get('entity', '')}"
        if cuenta.get("accountType"):
            linea += f" ({cuenta['accountType']})"
        if cuenta.get("accountNumber"):
            linea += f" N° {cuenta['accountNumber']}"
        if cuenta.get("holderName"):
            linea += f" a nombre de {cuenta['holderName']}"
        if cuenta.get("holderDocument"):
            # Sin tipo de documento sigue siendo «CC», como siempre (así no cambia el texto de las cuentas viejas).
            linea += f" {cuenta.get('documentType') or 'CC'} {cuenta['holderDocument']}"
        lineas.append(linea)
    return "\n".join(lineas)


async def cuentas_del_negocio(agent_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """Las cuentas de los tipos de transferencia activos del negocio activo (ADR-0220), en la forma de siempre. Con
    `agent_id`, solo las que el dueño eligió para ese agente (todas si no eligió)."""
    from core.payments import tipos_servicio
    from core.payments.tipos import cuenta_de, tipos_del_agente

    tipos = await tipos_servicio.listar()
    if agent_id is None:
        ofrecidos = [t for t in tipos if t.enabled]
    else:
        ofrecidos = tipos_del_agente(tipos, await tipos_servicio.seleccion_de(agent_id))
    return [cuenta_de(t) for t in ofrecidos if t.kind == "transferencia"]


async def datos_de_transferencia(agent_id: uuid.UUID | None = None) -> str:
    """Bloque de transferencia del negocio activo, o `""` si no tiene cuentas. Un fallo al leer no rompe el aviso:
    se trata como sin datos."""
    try:
        return formatear_cuentas(await cuentas_del_negocio(agent_id))
    except Exception:
        from core.shared.logger import get_logger

        get_logger(__name__).warning("transferencia_lectura_fallo", exc_info=True)
        return ""
