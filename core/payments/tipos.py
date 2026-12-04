"""Tipos de pago del negocio (ADR-0220): reglas puras, sin base ni red.

El negocio registra sus tipos de pago (contra entrega por defecto, una transferencia por cuenta, un pago
en línea por cuenta de pasarela) y los agentes trabajan con ellos. Un tipo solo existe completo: el
servicio que lo crea valida lo que cada `kind` necesita, así que aquí no hay estado «falta configurar».

Qué ofrece un agente:
- Sin selección guardada (`seleccion is None`): todos los tipos activos que no son en línea, más el tipo
  en línea predeterminado si está activo. Nunca dos cuentas de pasarela para un mismo agente.
- Con selección explícita: solo los ids elegidos que siguen vivos y activos.

`Order.payment_method` no cambia: los métodos que ve el pedido son los tres de siempre (`METODOS`).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

CONTRA_ENTREGA = "contra_entrega"
TRANSFERENCIA = "transferencia"
PAGO_EN_LINEA = "pago_en_linea"
KINDS: tuple[str, ...] = (CONTRA_ENTREGA, TRANSFERENCIA, PAGO_EN_LINEA)

# El método con el que el pedido y el resolver `metodo_de_pago` conocen cada tipo (no cambian, ADR-0203).
METODO_DE_KIND = {
    CONTRA_ENTREGA: "efectivo_contraentrega",
    TRANSFERENCIA: "transferencia",
    PAGO_EN_LINEA: "pago_en_linea",
}
# Los tipos que cuentan para el tope del plan: contra entrega va por defecto y no cuesta.
KINDS_CONTADOS: tuple[str, ...] = (TRANSFERENCIA, PAGO_EN_LINEA)
MAX_INSTRUCCIONES = 500


@dataclass(frozen=True)
class Tipo:
    id: uuid.UUID
    kind: str
    nombre: str
    enabled: bool
    position: int
    instructions: str
    config: dict[str, Any] = field(default_factory=dict)
    # El tipo en línea con el que cobra un agente sin selección y un cobro sin agente (ADR-0220): una marca
    # explícita, no la posición, para que reordenar la lista no cambie a qué cuenta entra el dinero.
    is_default: bool = False


def _por_posicion(tipos: Iterable[Tipo]) -> list[Tipo]:
    return sorted(tipos, key=lambda t: (t.position, t.nombre, str(t.id)))


def tipo_en_linea_predeterminado(tipos: Sequence[Tipo]) -> Tipo | None:
    """El tipo en línea marcado como predeterminado, si sigue activo. Si se apagó no se reemplaza por otro en
    silencio: cobrar con una cuenta distinta a la que eligió el dueño es mover dinero a otro lado."""
    return next((t for t in tipos if t.kind == PAGO_EN_LINEA and t.is_default and t.enabled), None)


def tipos_del_agente(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[Tipo]:
    """Los tipos que el agente puede ofrecer, por `position`."""
    if seleccion is None:
        en_linea = tipo_en_linea_predeterminado(tipos)
        ofrecidos = [t for t in tipos if t.enabled and t.kind != PAGO_EN_LINEA]
        if en_linea is not None:
            ofrecidos.append(en_linea)
        return _por_posicion(ofrecidos)
    elegidos = set(seleccion)
    return _por_posicion(t for t in tipos if t.id in elegidos and t.enabled)


def tipo_en_linea_del_agente(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> Tipo | None:
    """El tipo con el que el agente cobra en línea, o `None` si no ofrece pago en línea."""
    return next((t for t in tipos_del_agente(tipos, seleccion) if t.kind == PAGO_EN_LINEA), None)


def metodos_de(tipos: Iterable[Tipo]) -> list[str]:
    """Los métodos del pedido que cubren estos tipos, en el orden fijo de siempre y sin repetir."""
    presentes = {t.kind for t in tipos}
    return [METODO_DE_KIND[k] for k in KINDS if k in presentes]


def validar_seleccion(tipos: Sequence[Tipo], ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    """La selección del agente al guardarla. Levanta `ValueError` con un mensaje para el dueño."""
    if not ids:
        raise ValueError("Elige al menos un tipo de pago para este agente.")
    if len(set(ids)) != len(ids):
        raise ValueError("Hay un tipo de pago repetido en la selección.")
    vivos = {t.id: t for t in tipos}
    for i in ids:
        if i not in vivos:
            raise ValueError("Uno de los tipos de pago elegidos ya no existe.")
    if sum(1 for i in ids if vivos[i].kind == PAGO_EN_LINEA) > 1:
        raise ValueError("Un agente cobra con un solo pago en línea: elige una sola cuenta.")
    return list(ids)


def validar_negocio(tipos: Sequence[Tipo]) -> None:
    """Un negocio nunca queda sin un tipo de pago activo."""
    if not any(t.enabled for t in tipos):
        raise ValueError("Tiene que quedar al menos un tipo de pago activo.")


def contar_para_el_tope(tipos: Iterable[Tipo]) -> int:
    """Cuántos tipos cuentan contra el tope del plan (contra entrega no cuenta)."""
    return sum(1 for t in tipos if t.kind in KINDS_CONTADOS)


# ------------------------------------------------------------------ validación en el borde
# El core valida lo que cada `kind` necesita para existir completo y guarda el resto sin interpretarlo:
# `proof_required` y `ocr_enabled` los lee quien comprueba el comprobante (pack de comercio), no el core.
_CAMPOS_DE_CUENTA = ("entity", "accountType", "accountNumber", "holderName", "holderDocument")
# Opcional: se guarda solo si el dueño lo escribió, así una cuenta vieja queda con la misma forma de antes.
CAMPO_TIPO_DOCUMENTO = "documentType"
# El QR de la cuenta (SPEC-59) vive en la `config` bajo esta clave, pero NUNCA lo fija el cliente por la `config` del tipo:
# lo escriben solo los endpoints de QR (`tipos_servicio.fijar_qr`) y `actualizar` lo conserva.
CLAVE_QR = "qr_key"
MAX_CAMPO = 80
MAX_NOMBRE = 80


def _sin_control(texto: str, que: str) -> str:
    """Un salto de línea o un carácter de control forjaría líneas en lo que se imprime al cliente."""
    if any(ord(c) < 32 or ord(c) == 127 for c in texto):
        raise ValueError(f"{que} no puede llevar saltos de línea ni caracteres de control.")
    return texto


def _booleano(valor: Any, por_defecto: bool, que: str) -> bool:
    if valor is None:
        return por_defecto
    if not isinstance(valor, bool):
        raise ValueError(f"{que} tiene que ser verdadero o falso.")
    return valor


def normalizar_nombre(crudo: Any) -> str:
    nombre = _sin_control(str(crudo or "").strip(), "El nombre")
    if not 1 <= len(nombre) <= MAX_NOMBRE:
        raise ValueError(f"El nombre del tipo de pago tiene que tener entre 1 y {MAX_NOMBRE} caracteres.")
    return nombre


def normalizar_instrucciones(crudo: Any) -> str:
    texto = str(crudo or "").strip()
    if len(texto) > MAX_INSTRUCCIONES:
        raise ValueError(f"Las instrucciones pasan de {MAX_INSTRUCCIONES} caracteres.")
    return texto


def _config_de_transferencia(config: dict[str, Any]) -> dict[str, Any]:
    cuenta = {c: _sin_control(str(config.get(c) or "").strip()[:MAX_CAMPO], "Los datos de la cuenta") for c in _CAMPOS_DE_CUENTA}
    if not cuenta["entity"] or not cuenta["accountNumber"]:
        raise ValueError("La cuenta necesita la entidad y el número.")
    tipo_documento = _sin_control(str(config.get(CAMPO_TIPO_DOCUMENTO) or "").strip()[:MAX_CAMPO], "El tipo de documento")
    if tipo_documento:
        cuenta[CAMPO_TIPO_DOCUMENTO] = tipo_documento
    pedir = _booleano(config.get("proof_required"), True, "«Pedir comprobante»")
    leer = _booleano(config.get("ocr_enabled"), True, "«Leer el comprobante»")
    if leer and not pedir:
        raise ValueError("Leer el comprobante exige pedirlo: activa «Pedir comprobante».")
    # `qr_key` que venga en `config` se descarta: el QR solo entra por sus endpoints.
    return {**cuenta, "proof_required": pedir, "ocr_enabled": leer}


def _config_en_linea(config: dict[str, Any]) -> dict[str, Any]:
    try:
        return {"cuenta_id": str(uuid.UUID(str(config.get("cuenta_id"))))}
    except (ValueError, AttributeError):
        raise ValueError("Elige la cuenta de la pasarela con la que se cobra.") from None


def normalizar_config(kind: str, config: Any) -> dict[str, Any]:
    """La `config` de un tipo, saneada y completa. Levanta `ValueError` con un mensaje para el dueño."""
    if kind not in KINDS:
        raise ValueError("Ese no es un tipo de pago conocido.")
    datos = config if isinstance(config, dict) else {}
    if kind == CONTRA_ENTREGA:
        if datos:
            raise ValueError("Contra entrega no lleva configuración.")
        return {}
    if kind == TRANSFERENCIA:
        return _config_de_transferencia(datos)
    return _config_en_linea(datos)



def cuenta_de(tipo: Tipo) -> dict[str, str]:
    """La cuenta de un tipo de transferencia en la forma de siempre (`entity`, `accountNumber`…): lo que se imprime."""
    cuenta = {c: str(tipo.config.get(c) or "") for c in _CAMPOS_DE_CUENTA}
    if tipo.config.get(CAMPO_TIPO_DOCUMENTO):
        cuenta[CAMPO_TIPO_DOCUMENTO] = str(tipo.config[CAMPO_TIPO_DOCUMENTO])
    return cuenta


_ARCHIVO_QR = re.compile(r"[A-Za-z0-9_-]{1,64}\.(png|jpg|webp)")


def qr_key_valida(key: Any, slug: str | None = None) -> bool:
    """`True` si `key` es el QR de un negocio bien formado: `<slug>/<carpeta del perfil>/<archivo>`, sin `..` ni rutas
    absolutas. Con `slug` además exige que sea de ESE negocio. No mira el disco."""
    from core.almacenamiento import PERFILES, key_limpia

    if not isinstance(key, str) or not key_limpia(key):
        return False
    partes = key.split("/")
    if len(partes) != 3 or partes[1] != PERFILES["qr_pago"].carpeta or not _ARCHIVO_QR.fullmatch(partes[2]):
        return False
    return slug is None or partes[0] == slug


def qr_key_de(tipo: Tipo) -> str | None:
    """La key del QR de un tipo de transferencia, o `None` si no tiene. Solo para uso interno (nunca va al modelo)."""
    if tipo.kind != TRANSFERENCIA:
        return None
    key = tipo.config.get(CLAVE_QR)
    return key if qr_key_valida(key) else None
