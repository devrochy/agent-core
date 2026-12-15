"""Datos fiscales del cliente que se copian a la factura (ADR-0221 §9, HU-FAC-03).

No hay tabla propia: salen del perfil del cliente del core (`customers.attributes`) y se COPIAN a la factura, que es el
documento legal y no cambia después. Si falta algo, la factura espera datos: nunca se inventa uno. Todo texto que viene
del cliente se limpia (NFKC, sin caracteres de control) y se acota antes de guardarse.
"""

from __future__ import annotations

import re
from typing import Any

from core.memory.perfil import leer_perfil
from pack_invoicing.documento import COMPROBANTE_INTERNO, limpio

# Consumidor final (DIAN): documento genérico. Solo lo usa el negocio que lo permite, nunca por defecto.
CONSUMIDOR_FINAL = {"tax_id_type": "cc", "tax_id": "222222222222", "name": "Consumidor final", "tax_regime": "consumidor_final"}
TIPOS_DOCUMENTO = frozenset({"nit", "cc", "ce", "pasaporte", "otro"})
_RE_DOCUMENTO = re.compile(r"[0-9A-Za-z-]{1,40}")
_RE_CORREO = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,255}\.[A-Za-z]{2,24}")
_TOPES = {"tax_id_type": 10, "tax_id": 40, "name": 160, "tax_regime": 80, "address": 300, "email": 254, "phone": 40}
# El comprobante interno solo necesita nombre y contacto; los demás documentos, identificación y correo.
_REQUERIDOS_INTERNO = ("name",)
_REQUERIDOS_DOCUMENTO = ("tax_id_type", "tax_id", "name", "email")


def desde_perfil(attributes: dict[str, Any] | None, *, nombre_cliente: str | None, telefono: str | None) -> dict[str, str]:
    """Los datos del perfil, ya limpios y sin vacíos."""
    p = leer_perfil(attributes, nombre_cliente=nombre_cliente, telefono=telefono)
    nombre = " ".join(x for x in (p.get("name"), p.get("apellido")) if x) or None
    crudos = {
        "tax_id_type": p.get("tipo_documento"),
        "tax_id": p.get("id_document"),
        "name": nombre,
        "email": p.get("email"),
        "address": p.get("direccion_completa"),
        "phone": p.get("phone_e164") or p.get("phone"),
    }
    datos = limpiar({k: v for k, v in crudos.items() if v})
    # El perfil lo llena el agente con lo que escribe el cliente: lo que no tiene forma de dato fiscal se pide de nuevo.
    for campo in invalidos(datos):
        del datos[campo]
    return datos


def invalidos(datos: dict[str, Any]) -> dict[str, str]:
    """Campos presentes con un formato que ningún proveedor aceptaría (`{campo: motivo}`)."""
    errores: dict[str, str] = {}
    if (t := datos.get("tax_id_type")) and t not in TIPOS_DOCUMENTO:
        errores["tax_id_type"] = "valor"
    if (d := datos.get("tax_id")) and not _RE_DOCUMENTO.fullmatch(d):
        errores["tax_id"] = "formato"
    if (c := datos.get("email")) and not _RE_CORREO.fullmatch(c):
        errores["email"] = "formato"
    return errores


def limpiar(datos: dict[str, Any]) -> dict[str, str]:
    salida: dict[str, str] = {}
    for campo, tope in _TOPES.items():
        valor = limpio(str(datos[campo])) if datos.get(campo) is not None else ""
        if valor:
            salida[campo] = valor[:tope]
    return salida


def faltantes(datos: dict[str, Any], document_type: str | None) -> list[str]:
    """Campos que faltan para emitir este tipo de documento (vacía = completos). Con `phone` o `email` basta contacto."""
    if document_type == COMPROBANTE_INTERNO:
        faltan = [c for c in _REQUERIDOS_INTERNO if not datos.get(c)]
        if not (datos.get("email") or datos.get("phone")):
            faltan.append("contact")
        return faltan
    return [c for c in _REQUERIDOS_DOCUMENTO if not datos.get(c)]
