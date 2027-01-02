"""Qué forma de pago pidió el cliente con sus palabras, y si ya supo que no está disponible.

El modelo solo ve las formas de pago activas del agente (el `enum` recortado): si el cliente pide «por transferencia» y
el negocio solo recibe efectivo, guardaba efectivo sin decir nada. Aquí el servidor lee los mensajes y lo frena hasta
que el cliente elija otra o el asistente le haya nombrado la que va a guardar y él haya contestado.

Las palabras son un dato del pack (`palabras_de_pago.json`), sobre el texto sin tildes ni signos.
"""

from __future__ import annotations

import json
import re
import unicodedata
import uuid
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from sqlalchemy import select

from core.db.session import get_session
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id

log = get_logger(__name__)

CLIENTE, ASISTENTE = "inbound", "outbound"
_MENSAJES = 40
_VENTANA = timedelta(hours=24)
# «no tengo efectivo» no es pedirlo; «¿no reciben transferencia?» sí.
_RECHAZO = re.compile(
    r"(?:\b(?:sin|ni|nada de)|\bno (?:tengo|quiero|puedo|uso|manejo|cuento con|me sirve|voy a))(?: (?:el|la|en|por|con|pagar|hacer))* $"
)


@cache
def _palabras() -> Mapping[str, re.Pattern[str]]:
    crudo = json.loads((Path(__file__).resolve().parent / "palabras_de_pago.json").read_text(encoding="utf-8"))
    return MappingProxyType({str(m): re.compile(rf"\b(?:{'|'.join(ps)})\b") for m, ps in crudo.items()})


def _plano(texto: str) -> str:
    sin_tildes = "".join(c for c in unicodedata.normalize("NFD", texto or "") if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", " ", sin_tildes.lower()).strip()


def formas_nombradas(texto: str) -> frozenset[str]:
    """Las formas de pago que nombra un texto, sin las que descarta («no tengo efectivo»)."""
    plano = _plano(texto)
    return frozenset(
        metodo
        for metodo, patron in _palabras().items()
        if any(not _RECHAZO.search(plano[: m.start()]) for m in patron.finditer(plano))
    )


def pedida_sin_aviso(mensajes: Sequence[tuple[str, str]], valor: str, activas: Collection[str]) -> str | None:
    """La forma que el cliente pidió y no está activa, si guardar `valor` sería cambiársela sin que lo sepa. None si se
    puede guardar: no pidió ninguna, nombró `valor` o una activa, o el asistente ya le nombró `valor` y él contestó.
    `mensajes`: (dirección, texto) del más viejo al más nuevo."""
    ultimo = next(
        ((i, f) for i in range(len(mensajes) - 1, -1, -1) if mensajes[i][0] == CLIENTE and (f := formas_nombradas(mensajes[i][1]))),
        None,
    )
    if ultimo is None:
        return None
    desde, pedidas = ultimo
    if valor in pedidas or pedidas & set(activas):
        return None
    despues = mensajes[desde + 1 :]
    aviso = next((i for i, (d, t) in enumerate(despues) if d == ASISTENTE and valor in formas_nombradas(t)), None)
    if aviso is not None and any(d == CLIENTE for d, _ in despues[aviso + 1 :]):
        return None
    return next(m for m in _palabras() if m in pedidas)


async def mensajes_recientes(conversation_id: Any) -> list[tuple[str, str]]:
    """Los últimos mensajes de ESTA conversación (negocio y conversación en el filtro, además de RLS)."""
    from core.db.models import Message

    tenant_id = get_current_tenant_id()
    try:
        conversacion = uuid.UUID(str(conversation_id))
    except ValueError:
        return []
    if tenant_id is None:
        return []
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Message.direction, Message.content)
                .where(
                    Message.tenant_id == tenant_id,
                    Message.conversation_id == conversacion,
                    Message.deleted_at.is_(None),
                    Message.created_at >= datetime.now(UTC) - _VENTANA,
                )
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(_MENSAJES)
            )
        ).all()
    return [(str(d), str(c or "")) for d, c in reversed(filas)]


async def cambiada_sin_aviso(conversation_id: Any, valor: str, activas: Collection[str]) -> str | None:
    """`pedida_sin_aviso` con los mensajes de la base. Si no se pueden leer, no frena el pedido."""
    if conversation_id is None:
        return None
    try:
        return pedida_sin_aviso(await mensajes_recientes(conversation_id), valor, activas)
    except Exception as exc:
        log.warning("ventas_forma_de_pago_pedida_fallo", error=type(exc).__name__)
        return None
