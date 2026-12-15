"""Qué puede llevar cada canal al cliente (hoy: imágenes).

Un canal que no envía imágenes (chat web, correo) lanza `NotImplementedError` en `send_image`; la tarea de envío lo trata como
error de red, reintenta y la burbuja que lleva la imagen (la última, con el texto) no llega. Quien adjunta una imagen a un turno
(`_image_url`) pregunta aquí primero y, si el canal no puede, deja el texto solo.
"""

from __future__ import annotations

CANALES_SIN_IMAGENES: frozenset[str] = frozenset({"web", "email"})


def soporta_imagenes(channel: str | None) -> bool:
    """`False` en los canales que no envían imágenes. Un canal desconocido o vacío se trata como que sí (el valor de siempre)."""
    return (channel or "") not in CANALES_SIN_IMAGENES
