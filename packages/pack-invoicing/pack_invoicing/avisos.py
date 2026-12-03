"""Avisos al dueño por el centro de notificaciones (ADR-0221 §13, HU-FAC-03): categoría `ventas`, destino `pedido`.

Nunca llevan datos del cliente ni montos: solo el número del pedido. Un fallo del aviso no desdice el cambio de estado.
"""

from __future__ import annotations

import time
import uuid

from core.shared.logger import get_logger

log = get_logger(__name__)

TITULOS = {
    "pendiente_aprobacion": ("info", "Hay un documento por aprobar", "Un pedido pagado espera tu aprobación para facturarse."),
    "esperando_datos_vencidos": ("warning", "Faltan los datos del cliente", "Venció el plazo y la factura sigue sin los datos del cliente."),
    "rechazada": ("warning", "El proveedor rechazó un documento", "Revisa los datos del documento y reintenta o descártalo."),
    "reintentos_agotados": ("warning", "No se pudo emitir un documento", "Se agotaron los reintentos: consulta y reintenta, o descártalo."),
    "entrega_fallida": ("warning", "No se pudo entregar un documento", "El cliente no recibió su factura por el chat: descárgala desde el panel y envíasela por otro medio."),
    "requiere_revision": ("warning", "Un documento necesita tu revisión", "Los datos del pedido no permiten facturarlo."),
}


async def avisar(tenant_id: uuid.UUID, tipo: str, invoice_id: uuid.UUID, order_id: uuid.UUID) -> None:
    """Un aviso por TRANSICIÓN: quien llama solo avisa tras ganar el `UPDATE` condicional, así que no se duplica; la marca de
    tiempo deja que un segundo fallo, tras `reintentar`, avise otra vez (con la clave fija quedaría en silencio)."""
    try:
        from core.notifications.service import notify_standalone
        from core.notifications.spec import NotificationSpec

        severidad, titulo, cuerpo = TITULOS[tipo]
        await notify_standalone(
            tenant_id,
            NotificationSpec(
                event_key=f"invoicing.{tipo}",
                category="ventas",
                severity=severidad,
                title=titulo,
                body=cuerpo,
                dedupe_key=f"invoicing:{tipo}:{invoice_id}:{int(time.time())}",
                data={"kind": f"invoicing_{tipo}"},
                target={"entity": "pedido", "id": str(order_id)},
            ),
        )
    except Exception as exc:
        log.warning("invoicing_aviso_fallido", tipo=tipo, error=type(exc).__name__)
