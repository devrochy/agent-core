"""Anulación de un referido (HU-REF-08 y HU-REF-09, SPEC-55, ADR-0214 §6 y §10).

Un solo lugar para el paso `atribuido | en_espera → anulado`, que usan el cron de liberación (`liberacion.py`), la
reversa del pago de plan (`consumidores.py`) y la anulación del master (`api/routers/platform_referidos_filas.py`).

Reglas:

- **Solo toma la fila.** Nunca la suscripción ni el candado del saldo: anular no mueve dinero (ADR-0214 §6, «regla de
  candados»). El llamador abre `tenant_scope(referidor)` y bloquea la fila con `FOR UPDATE` antes de llamar.
- **`UPDATE` condicional por estado.** Si la fila ya no está en `desde` (otro la resolvió) no se escribe nada: es lo
  que hace idempotente a la reversa, al cron y al master.
- **El texto público es genérico.** `motivo_publico` nunca dice qué señal saltó (ADR-0214 §8); el motivo del master va a
  la auditoría, no al dueño.
- **El referidor se entera solo de lo que ya sabía.** Si antes se le avisó que el referido calificó
  (`calificado_en` fijado en `_congelar`), se le avisa de la anulación (`referido_anulado`); un `atribuido` nunca se le
  notificó, así que tampoco se le notifica su anulación.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import AuditLog, Referral
from core.notifications.catalog import referido_anulado
from core.notifications.service import notify
from core.observability import metricas_negocio as metricas
from core.shared.logger import get_logger

log = get_logger(__name__)

ACTOR = "referidos"

ANULA_PAGO_REVERTIDO = "pago_revertido"
ANULA_POR_MASTER = "anulado_por_master"
ANULA_REFERIDOR_SIN_CICLO = "referidor_sin_ciclo"

# Un único texto público por anulación: nunca dice qué señal saltó (ADR-0214 §8).
_PUBLICO = {
    ANULA_REFERIDOR_SIN_CICLO: "No pudimos acreditar el regalo dentro del plazo previsto.",
}
PUBLICO_GENERICO = "El referido ya no cumple las condiciones del programa."


async def anular_en_sesion(
    session: AsyncSession,
    fila: Referral,
    motivo: str,
    ahora: datetime,
    *,
    desde: str,
    actor: str = ACTOR,
    detalle: dict[str, Any] | None = None,
) -> None:
    """`desde → anulado` con el motivo, dentro de la sesión del llamador y con la fila ya bloqueada.

    `detalle` va a la auditoría (el motivo en texto del master, el pago revertido…), nunca al dueño del negocio.
    Lanza `RuntimeError` si la fila ya no está en `desde`: el llamador la bloqueó y revisó su estado, así que es un bug."""
    hecho = await session.execute(
        update(Referral)
        .where(
            Referral.tenant_id == fila.tenant_id, Referral.id == fila.id, Referral.estado == desde
        )
        .values(
            estado="anulado",
            motivo_codigo=motivo,
            motivo_publico=_PUBLICO.get(motivo, PUBLICO_GENERICO),
            anulado_en=ahora,
        )
    )
    if hecho.rowcount != 1:
        raise RuntimeError("referidos: la anulación no encontró la fila en el estado esperado")
    if fila.calificado_en is not None:
        await notify(session, fila.tenant_id, referido_anulado(fila.id))
    session.add(
        AuditLog(
            tenant_id=fila.tenant_id,
            actor=actor,
            action="referido_anulado",
            input={"referral_id": str(fila.id), "desde": desde, **(detalle or {})},
            output={"estado": "anulado", "motivo_codigo": motivo},
        )
    )
    log.warning("referral_anulado", referral_id=str(fila.id), desde=desde, motivo=motivo)
    # Dentro de la transacción del llamador: si ésta se deshace después, la cuenta se pasa por una; el contador es de
    # tendencia, no contable (lo contable es la tabla y `referral_salud()`).
    metricas.referido_transicion("anulado", motivo)
