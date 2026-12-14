"""Quién puede gestionar una suscripción sin autogestión (HU-INMO-08, ADR-0160 §3).

Módulo aparte para que `capability` y `contratos` lo usen sin importarse entre sí."""

from __future__ import annotations

from core.subscriptions import SubscriptionError
from pack_subscriptions.models import Subscription


def exigir_gestion(sub: Subscription, *, actor: str, solicitante: str | None) -> None:
    """Fail-closed (ADR-0160 §3): una suscripción con `autogestion=false` solo la gestiona el panel (`actor`
    `admin:<correo>`) o el pack dueño (`solicitante` = su `pack_duenio`). Cualquier otro, incluido el asistente,
    se rechaza y el asistente escala."""
    if sub.autogestion:
        return
    if actor.startswith("admin:"):
        return
    if solicitante and sub.pack_duenio and solicitante == sub.pack_duenio:
        return
    raise SubscriptionError(
        "Esta suscripción la gestiona el equipo del negocio: no se pausa, cancela ni cambia por chat.",
        code="sin_autogestion",
        escalate=True,
    )
