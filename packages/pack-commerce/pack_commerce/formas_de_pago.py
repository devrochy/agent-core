"""Formas de pago del agente de Ventas (SPEC-48, HU-COM-21, ADR-0203, ADR-0220).

El dominio «Formas de pago» tiene tres formas fijas: contra entrega (sin procedimiento),
transferencia (con cuentas y comprobante) y pago en línea (con el proveedor del negocio). Lo que el agente
ofrece sale de los TIPOS DE PAGO del negocio y de la selección del agente (`core.payments.tipos`); la
entrega y los datos que se le piden al cliente siguen en la política de datos del agente (HU-CRM-28).

Reglas puras sobre los tipos y su lectura (con I/O). Las cuentas nunca salen de aquí hacia el modelo: solo ids.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from typing import Any

from core.payments.tipos import Tipo, cuenta_de, metodos_de, qr_key_de, tipos_del_agente

CONTRA_ENTREGA = "efectivo_contraentrega"
TRANSFERENCIA = "transferencia"
PAGO_EN_LINEA = "pago_en_linea"
METODOS: tuple[str, ...] = (CONTRA_ENTREGA, TRANSFERENCIA, PAGO_EN_LINEA)
ETIQUETAS = {
    CONTRA_ENTREGA: "Contra entrega",
    TRANSFERENCIA: "Transferencia",
    PAGO_EN_LINEA: "Pago en línea",
}
_SOLO_DIGITOS = re.compile(r"\D")


def ultimos_4(numero: str) -> str:
    """Los últimos 4 dígitos de un número de cuenta (lo único que se muestra o se compara fuera)."""
    return _SOLO_DIGITOS.sub("", numero or "")[-4:]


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


def cuentas_desde_tipos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> list[dict[str, str]]:
    """Las cuentas de transferencia que el agente ofrece, en la forma de siempre (`entity`, `accountNumber`…)."""
    return [cuenta_de(t) for t in _ofrecidos(tipos, seleccion) if t.kind == "transferencia"]


def qr_desde_tipos(tipos: Sequence[Tipo], seleccion: Sequence[uuid.UUID] | None) -> str | None:
    """La key del QR de la primera cuenta de transferencia (por `position`) de las que ofrece el agente y que tiene uno.
    Solo para armar el envío (`_image_url`): NUNCA va al modelo ni a los textos, por eso no entra en `cuentas_desde_tipos`."""
    return next((k for t in _ofrecidos(tipos, seleccion) if (k := qr_key_de(t)) is not None), None)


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


async def metodos_configurados(agent_id: Any) -> list[str] | None:
    """Los métodos que el agente ofrece si el dueño eligió; `None` si usa el valor por defecto (ver `metodos_desde_tipos`)."""
    return metodos_desde_tipos(*await tipos_del_negocio(agent_id))


async def metodos_ofrecidos(agent_id: Any) -> list[str]:
    """Con lo que `crear_pedido` y los procedimientos validan la forma de pago: los tipos activos del agente."""
    return metodos_ofrecidos_desde_tipos(*await tipos_del_negocio(agent_id))


async def cuentas_del_agente(agent_id: Any = None) -> list[dict[str, str]]:
    """Cuentas de transferencia que ofrece el agente (sin agente: todas las activas del negocio)."""
    return cuentas_desde_tipos(*await tipos_del_negocio(agent_id))


async def qr_del_agente(agent_id: Any = None) -> str | None:
    """Key del QR de la cuenta de transferencia que ofrece el agente, si alguna lo tiene (ver `qr_desde_tipos`)."""
    return qr_desde_tipos(*await tipos_del_negocio(agent_id))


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
