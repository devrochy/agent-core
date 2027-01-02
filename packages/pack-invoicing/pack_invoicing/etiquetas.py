"""Texto en español claro de los estados, motivos y errores de una factura (ADR-0221 §17, HU-FAC-05).

La API de la bandeja devuelve el código estable y su etiqueta: el panel nunca muestra un nombre interno ni un código sin
explicar. Lo que no está en la tabla cae en un texto genérico, jamás en el código crudo.
"""

from __future__ import annotations

from pack_invoicing.documento import COMPROBANTE_INTERNO, FACTURA_ELECTRONICA, SIMULADO

ESTADO = {
    "esperando_datos": "Esperando los datos del cliente",
    "pendiente_aprobacion": "Por aprobar",
    "emitiendo": "Emitiéndose",
    "emitida": "Emitida",
    "rechazada": "Rechazada por el proveedor",
    "descartada": "Descartada",
    "requiere_revision": "Necesita tu revisión",
}

MOTIVO = {
    "monto_no_cuadra": "Los montos del pedido no cuadran con el documento. Solo se puede descartar.",
    "snapshot_desconocido": "El pedido llegó en un formato que no se reconoce. Solo se puede descartar.",
    "reintentos_agotados": "Se agotaron los reintentos: el proveedor pudo haber recibido el documento. Consulta en su portal y reintenta.",
    "sin_consulta_por_llave": "El proveedor no permite verificar si ya recibió el documento. Revisa en su portal antes de reintentar.",
    "datos_vencidos": "Venció el plazo para que el cliente dé sus datos.",
}

TIPO = {
    COMPROBANTE_INTERNO: "Comprobante interno",
    FACTURA_ELECTRONICA: "Factura electrónica",
    SIMULADO: "Documento de prueba",
}

ENTREGA = {
    "pendiente": "Sin enviar todavía",
    "reintentar": "Reintentando el envío",
    "entregada": "Enviado al chat del cliente",
    "fallida": "No se pudo enviar al cliente",
    "en_pagina": "Disponible en la página del pedido",
}

ENTREGA_ERROR = {
    "sin_conversacion": "La venta no tiene una conversación donde enviarla.",
    "conversacion_inexistente": "La conversación de la venta ya no existe.",
    "conversacion_cerrada": "La conversación de la venta está cerrada.",
    "ventana_vencida": "Pasaron más de 24 horas desde el último mensaje del cliente en WhatsApp.",
    "envio_no_encolado": "El canal no aceptó el mensaje.",
    "envio_fallo": "Falló el envío por el canal.",
    "envio_fallido": "El canal no pudo entregar el mensaje.",
    "sin_archivo": "El documento todavía no tiene archivo.",
    "caducada": "Pasaron más de 7 días sin poder enviarla.",
}

RECHAZO = "El proveedor rechazó el documento. Corrige los datos del cliente y reintenta."


def estado(codigo: str) -> str:
    return ESTADO.get(codigo, "En revisión")


def motivo(codigo: str | None) -> str | None:
    return MOTIVO.get(codigo, "Necesita tu revisión.") if codigo else None


def tipo(codigo: str | None) -> str:
    return TIPO.get(codigo or "", "Documento")


def entrega(codigo: str) -> str:
    return ENTREGA.get(codigo, "Sin enviar todavía")


def entrega_error(codigo: str | None) -> str | None:
    return ENTREGA_ERROR.get(codigo, "No se pudo enviar.") if codigo else None
