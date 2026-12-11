"""Supresión de los datos de un titular (ADR-0164, enmienda de ADR-0053; Ley 1581 de 2012).

`suprimir_titular_del_negocio` es la acción del core: corre dentro del `tenant_scope` del negocio, olvida la memoria del
cliente (`purge_memory`) y llama al hook `BaseModule.suprimir_titular` de CADA pack detectado, cada uno en su propia
transacción. Un pack que falla no deshace a los demás: se registra y se puede reintentar (los hooks son idempotentes).
`audit_log` guarda quién, cuándo, qué packs y sus resúmenes: tablas y conteos, nunca los datos suprimidos.
"""

from __future__ import annotations

import uuid
from typing import Any

from core.db.models import AuditLog
from core.db.session import get_session
from core.mcp.types import BaseModule, ResumenSupresion
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope

log = get_logger(__name__)


def _resumen_json(resumen: ResumenSupresion) -> dict[str, Any]:
    return {
        "tablas": dict(resumen.tablas),
        "claves_redis": resumen.claves_redis,
        "conservado": dict(resumen.conservado),
    }


async def suprimir_titular_del_negocio(
    tenant_id: uuid.UUID, customer_id: uuid.UUID, *, actor: str
) -> dict[str, Any]:
    """Suprime al titular en la memoria y en todos los packs. Devuelve el informe que también queda en `audit_log`.

    `packs`: resumen por pack que lo hizo; `sin_hook`: packs que no implementan el hook (no guardan datos personales
    o todavía no lo implementan: la acción lo informa); `fallidos`: pack (o `memoria`) → tipo de error, para reintentar.

    El llamador (ruta del panel/API, HU aparte) saca `tenant_id` de su sesión, nunca del cuerpo, y comprueba que el
    cliente sea del negocio (404 si no). `audit_log` se escribe sin best-effort: si falla, la acción falla."""
    from core.memory.vector import purge_memory
    from core.plugin_manager import plugin_manager

    if not plugin_manager.list_modules():
        plugin_manager.scan()  # un CLI o un worker que nadie escaneó; nunca se re-escanea un proceso ya activo
    informe: dict[str, Any] = {"memoria": 0, "packs": {}, "sin_hook": [], "fallidos": {}}
    async with tenant_scope(tenant_id):
        try:
            informe["memoria"] = await purge_memory(customer_id=customer_id)
        except Exception as exc:
            log.warning("supresion_titular_memoria_fallo", error=type(exc).__name__)
            informe["fallidos"]["memoria"] = type(exc).__name__
        for modulo in plugin_manager.list_modules():
            if type(modulo).suprimir_titular is BaseModule.suprimir_titular:
                informe["sin_hook"].append(str(modulo.id))
                continue
            try:
                informe["packs"][str(modulo.id)] = _resumen_json(await modulo.suprimir_titular(tenant_id, customer_id))
            except Exception as exc:
                # Sin traza: el DETAIL de Postgres puede traer la fila que se suprimía.
                log.warning("supresion_titular_pack_fallo", plugin_id=str(modulo.id), error=type(exc).__name__)
                informe["fallidos"][str(modulo.id)] = type(exc).__name__
        # Sin `record_audit` (best-effort): el registro de una acción legal no puede perderse en silencio.
        async with get_session() as session:
            session.add(
                AuditLog(
                    tenant_id=tenant_id,
                    actor=actor,
                    action="suprimir_titular",
                    input={"customer_id": str(customer_id)},
                    output=informe,
                )
            )
    return informe
