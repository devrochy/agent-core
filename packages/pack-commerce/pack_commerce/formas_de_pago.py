"""Formas de pago del agente de Ventas (SPEC-48, HU-COM-21, ADR-0203).

El dominio «Formas de pago» tiene tres formas fijas: contra entrega (sin procedimiento),
transferencia (con cuentas y comprobante) y pago en línea (con el proveedor del negocio). El dueño
las activa o apaga por agente en `CRMConfig.payment_forms`; la entrega y los datos que se le piden
al cliente siguen en la política de datos del agente (HU-CRM-28), no aquí.

Reglas puras, sin base ni red: el estado de cada forma («Activa», «Falta configurar», «Apagada») y
los métodos que el agente puede ofrecer. Sin configuración guardada (`payment_forms is None`) se
reproduce el comportamiento de antes: contra entrega siempre, transferencia si hay cuentas y pago
en línea si el negocio cobra en línea. Las cuentas nunca salen de aquí hacia el modelo: solo ids.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

from core.payments.tipos import METODO_DE_KIND, Tipo, cuenta_de, metodos_de, tipos_del_agente

CONTRA_ENTREGA = "efectivo_contraentrega"
TRANSFERENCIA = "transferencia"
PAGO_EN_LINEA = "pago_en_linea"
METODOS: tuple[str, ...] = (CONTRA_ENTREGA, TRANSFERENCIA, PAGO_EN_LINEA)
ETIQUETAS = {
    CONTRA_ENTREGA: "Contra entrega",
    TRANSFERENCIA: "Transferencia",
    PAGO_EN_LINEA: "Pago en línea",
}
# Superpoder del dominio que cada forma necesita (contra entrega no se comprueba: no tiene).
SUPERPODER = {
    TRANSFERENCIA: "pack_commerce.comprobar_transferencia",
    PAGO_EN_LINEA: "pack_commerce.pago_en_linea",
}
_FALTA = {
    "transferencia": "Registra una cuenta bancaria en la sección Pagos de Configuración.",
    "pago_en_linea": "Registra una cuenta de pago en línea en la sección Pagos de Configuración.",
}
MAX_INSTRUCCIONES = 500
MAX_CUENTAS = 10
_CAMPOS_DE_CUENTA = ("entity", "accountType", "accountNumber", "holderName", "holderDocument")
_SOLO_DIGITOS = re.compile(r"\D")

Estado = Literal["activa", "falta_configurar", "apagada"]


@dataclass(frozen=True)
class EstadoDeForma:
    method: str
    label: str
    enabled: bool
    estado: Estado
    # Qué falta, en palabras del dueño («Agrega una cuenta…»); vacío si nada.
    falta: str
    instructions: str
    superpoder: str | None


def normalizar_formas(crudo: Any) -> list[dict[str, Any]] | None:
    """`payment_forms` saneado: las tres formas en orden fijo, sin repetidos ni métodos inventados.
    `None` se conserva (negocio sin configurar). Levanta `ValueError` con un mensaje para el dueño."""
    if crudo is None:
        return None
    if not isinstance(crudo, list):
        raise ValueError("Las formas de pago tienen que ser una lista.")
    por_metodo: dict[str, dict[str, Any]] = {}
    for i, forma in enumerate(crudo):
        if not isinstance(forma, dict):
            raise ValueError(f"La forma de pago {i + 1} no es un objeto.")
        metodo = str(forma.get("method") or "")
        if metodo not in METODOS:
            raise ValueError(f"La forma de pago {i + 1} no es una forma conocida.")
        if metodo in por_metodo:
            raise ValueError(f"La forma «{ETIQUETAS[metodo]}» está repetida.")
        instrucciones = str(forma.get("instructions") or "").strip()
        if len(instrucciones) > MAX_INSTRUCCIONES:
            raise ValueError(f"Las instrucciones de «{ETIQUETAS[metodo]}» pasan de {MAX_INSTRUCCIONES} caracteres.")
        por_metodo[metodo] = {"method": metodo, "enabled": bool(forma.get("enabled", False)), "instructions": instrucciones}
    salida = [por_metodo.get(m, {"method": m, "enabled": False, "instructions": ""}) for m in METODOS]
    if not any(f["enabled"] for f in salida):
        raise ValueError("Tiene que quedar al menos una forma de pago activa.")
    return salida


def normalizar_cuentas(crudo: Any) -> list[dict[str, str]]:
    """Cuentas de transferencia con los cinco campos de texto; entidad y número son obligatorios."""
    if not crudo:
        return []
    if not isinstance(crudo, list):
        raise ValueError("Las cuentas de transferencia tienen que ser una lista.")
    if len(crudo) > MAX_CUENTAS:
        raise ValueError(f"Puedes registrar hasta {MAX_CUENTAS} cuentas de transferencia.")
    salida: list[dict[str, str]] = []
    for i, cuenta in enumerate(crudo):
        if not isinstance(cuenta, dict):
            raise ValueError(f"La cuenta {i + 1} no es un objeto.")
        limpia = {c: str(cuenta.get(c) or "").strip()[:80] for c in _CAMPOS_DE_CUENTA}
        if not limpia["entity"] or not limpia["accountNumber"]:
            raise ValueError(f"La cuenta {i + 1} necesita la entidad y el número.")
        salida.append(limpia)
    return salida


def sanear_cuentas(crudo: Any) -> list[dict[str, str]]:
    """Versión tolerante para cargar lo guardado: nunca levanta; descarta lo que no es una cuenta."""
    if not isinstance(crudo, list):
        return []
    return [
        {c: str(cuenta.get(c) or "").strip()[:80] for c in _CAMPOS_DE_CUENTA}
        for cuenta in crudo[:MAX_CUENTAS]
        if isinstance(cuenta, dict) and (cuenta.get("entity") or cuenta.get("accountNumber"))
    ]


def ultimos_4(numero: str) -> str:
    """Los últimos 4 dígitos de un número de cuenta (lo único que se muestra o se compara fuera)."""
    return _SOLO_DIGITOS.sub("", numero or "")[-4:]


def estados(
    payment_forms: list[dict[str, Any]] | None, cuentas: list[dict[str, Any]] | None, pago_en_linea_disponible: bool
) -> list[EstadoDeForma]:
    """Estado de las tres formas. Una forma activa a la que le falta algo no se ofrece."""
    hay_cuentas = bool(cuentas)
    guardadas = {f["method"]: f for f in (payment_forms or [])}
    salida: list[EstadoDeForma] = []
    for metodo in METODOS:
        if payment_forms is None:
            encendida = metodo == CONTRA_ENTREGA or (metodo == TRANSFERENCIA and hay_cuentas) or (
                metodo == PAGO_EN_LINEA and pago_en_linea_disponible
            )
            instrucciones = ""
        else:
            forma = guardadas.get(metodo) or {}
            encendida = bool(forma.get("enabled"))
            instrucciones = str(forma.get("instructions") or "")
        falta = ""
        if metodo == TRANSFERENCIA and not hay_cuentas:
            falta = "Agrega al menos una cuenta para recibir transferencias."
        elif metodo == PAGO_EN_LINEA and not pago_en_linea_disponible:
            falta = "Conecta una cuenta de pagos en línea (Wompi) para enviar links de pago."
        estado: Estado = "apagada" if not encendida else ("falta_configurar" if falta else "activa")
        salida.append(
            EstadoDeForma(metodo, ETIQUETAS[metodo], encendida, estado, falta, instrucciones, SUPERPODER.get(metodo))
        )
    return salida


def metodos_activos(
    payment_forms: list[dict[str, Any]] | None, cuentas: list[dict[str, Any]] | None, pago_en_linea_disponible: bool
) -> list[str]:
    """Los métodos que el agente puede ofrecer y aceptar: encendidos y con todo lo que necesitan."""
    return [e.method for e in estados(payment_forms, cuentas, pago_en_linea_disponible) if e.estado == "activa"]


# ------------------------------------------------------------------ desde los tipos del negocio (ADR-0220)
def _ofrecidos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[Tipo]:
    return tipos_del_agente(tipos, seleccion)


def metodos_desde_tipos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[str] | None:
    """Los métodos que el agente ofrece SOLO si el dueño eligió (hay selección); `None` si usa el valor por defecto.
    Con `None` el prompt del turno no lleva la referencia de formas (queda como antes y las grabaciones valen)."""
    if seleccion is None:
        return None
    return metodos_de(_ofrecidos(tipos, seleccion))


def metodos_ofrecidos_desde_tipos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[str]:
    """Los métodos que el agente puede aceptar al crear un pedido (con o sin selección): lo activo y completo."""
    return metodos_de(_ofrecidos(tipos, seleccion))


def estados_desde_tipos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[EstadoDeForma]:
    """Estado de las tres formas para el shim: un tipo existe completo, así que es «activa» o «apagada»."""
    ofrecidos = _ofrecidos(tipos, seleccion)
    salida: list[EstadoDeForma] = []
    for kind, metodo in METODO_DE_KIND.items():
        del_kind = [t for t in ofrecidos if t.kind == kind]
        falta = "" if del_kind else _FALTA.get(kind, "")
        instrucciones = del_kind[0].instructions if del_kind else ""
        salida.append(
            EstadoDeForma(
                metodo, ETIQUETAS[metodo], bool(del_kind), "activa" if del_kind else "apagada", falta, instrucciones,
                SUPERPODER.get(metodo),
            )
        )
    return salida


def cuentas_desde_tipos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[dict[str, str]]:
    """Las cuentas de transferencia que el agente ofrece, en la forma de siempre (`entity`, `accountNumber`…)."""
    return [cuenta_de(t) for t in _ofrecidos(tipos, seleccion) if t.kind == "transferencia"]


def leer_comprobante_desde_tipos(tipos: Sequence[Tipo]) -> bool:
    """¿Se lee el comprobante con visión? Sí si alguna cuenta de transferencia lo pide; sin cuentas, el valor histórico."""
    cuentas = [t for t in tipos if t.kind == "transferencia"]
    return True if not cuentas else any(bool(t.config.get("ocr_enabled", True)) for t in cuentas)


# ------------------------------------------------------------------ lectura (con I/O)
async def tipos_del_negocio(agent_id: Any = None) -> tuple[list[Tipo], list[uuid.UUID] | None]:
    """Los tipos vivos del negocio y la selección del agente (`None` si no eligió o no hay agente)."""
    from core.payments import tipos_servicio

    seleccion = await tipos_servicio.seleccion_de(agent_id) if agent_id is not None else None
    return await tipos_servicio.listar(), seleccion


async def pago_en_linea_disponible() -> bool:
    """El negocio cobra en línea si registró y dejó activo un tipo de pago en línea."""
    tipos, _ = await tipos_del_negocio()
    return any(t.enabled and t.kind == "pago_en_linea" for t in tipos)


async def estados_del_agente(agent_id: Any) -> list[EstadoDeForma]:
    return estados_desde_tipos(*await tipos_del_negocio(agent_id))


async def metodos_del_agente(agent_id: Any) -> list[str]:
    return [e.method for e in await estados_del_agente(agent_id) if e.estado == "activa"]


async def metodos_configurados(agent_id: Any) -> list[str] | None:
    """Los métodos que el agente ofrece si el dueño eligió; `None` si usa el valor por defecto (ver `metodos_desde_tipos`)."""
    return metodos_desde_tipos(*await tipos_del_negocio(agent_id))


async def metodos_ofrecidos(agent_id: Any) -> list[str]:
    """Con lo que `crear_pedido` y los procedimientos validan la forma de pago: los tipos activos del agente."""
    return metodos_ofrecidos_desde_tipos(*await tipos_del_negocio(agent_id))


async def cuentas_del_agente(agent_id: Any = None) -> list[dict[str, str]]:
    """Cuentas de transferencia que ofrece el agente (sin agente: todas las activas del negocio)."""
    return cuentas_desde_tipos(*await tipos_del_negocio(agent_id))


async def leer_comprobante_del_agente(agent_id: Any) -> bool:
    tipos, seleccion = await tipos_del_negocio(agent_id)
    return leer_comprobante_desde_tipos([t for t in _ofrecidos(tipos, seleccion)])


async def config_del_agente(agent_id: Any) -> Any:
    """`CRMConfig` del negocio con lo propio del agente encima (ADR-0190 §3); None si no hay.
    Ya no trae las formas ni las cuentas de pago: viven en los tipos del negocio (ADR-0220)."""
    try:
        from core.plugin_manager import plugin_manager

        config = await plugin_manager.load_config("pack_commerce", agent_id=agent_id)
        if config is not None or agent_id is None:
            return config
        # El negocio nunca guardó su config de Comercio: lo propio del agente vale solo.
        from core.agents.instalaciones_agente import config_del_agente as propia
        from core.shared.tenant import get_current_tenant_id
        from pack_commerce.config import CRMConfig

        tenant_id = get_current_tenant_id()
        propios = await propia(tenant_id, agent_id, "pack_commerce") if tenant_id else None
        return CRMConfig.model_validate(propios) if propios else None
    except Exception:
        return None
