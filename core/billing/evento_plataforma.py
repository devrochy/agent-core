"""Evento de Wompi de un pago de la PLATAFORMA: verificación, aplicación y alerta de ruta (ADR-0224).

Lo usan `/webhooks/billing/wompi` (la URL correcta, que además reenvía al pack de pagos de `solvershub` lo que
no es de la plataforma: R-05, ADR-0123) y los fallbacks: las rutas del pack de pagos y los alias sin slug, por
si la URL de eventos del dashboard de Wompi quedó mal puesta (Wompi admite una sola por cuenta). Un pago del
plan nunca se pierde por eso: se aplica por donde llegue y se alerta para corregir la URL.

La firma se verifica SIEMPRE con el secreto de eventos de la plataforma: nada se relaja por entrar por una ruta
alterna. La idempotencia la da el índice único de transacción (migración 0158).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.shared.logger import get_logger
from core.shared.wompi_firma import firma_cubre_lo_obligatorio

log = get_logger(__name__)

RUTA_CORRECTA = "billing/wompi"

APLICADO = "aplicado"
IGNORADO = "ignorado"
FIRMA_INVALIDA = "firma_invalida"
NO_ES_DE_LA_PLATAFORMA = "no_es_de_la_plataforma"
FALLO = "fallo"


@dataclass(frozen=True)
class ResultadoEvento:
    """Lo que el webhook responde (`codigo`, `cuerpo`) y qué pasó (`estado`)."""

    estado: str
    codigo: int = 200
    cuerpo: dict[str, Any] | None = None


def _monto_firmado(payload: dict, centavos: object) -> int | None:
    """`amount_in_cents` solo si la firma lo cubre (ADR-0123, como `pack_payments`): un monto
    sin firmar no se usa para comparar."""
    propiedades = (payload.get("signature") or {}).get("properties") or []
    if "transaction.amount_in_cents" not in propiedades or isinstance(centavos, bool):
        return None
    try:
        return int(str(centavos))
    except (TypeError, ValueError):
        return None


def _ignorado(estado: str = IGNORADO) -> ResultadoEvento:
    return ResultadoEvento(estado, 200, {"status": "ignored"})


async def procesar_evento_de_plataforma(
    payload: Any, *, ruta: str = RUTA_CORRECTA, reenviar: bool = True
) -> ResultadoEvento:
    """Verifica y aplica un evento de Wompi como pago de la plataforma.

    `ruta` es la etiqueta de la URL por la que llegó (sin slug ni ids: es la clave de la alerta). `reenviar`:
    si el link no es de la plataforma, `True` lo pasa al pack de pagos de `BILLING_WOMPI_EVENTOS_TENANT` (la ruta
    correcta y sus alias sin slug); `False` (las rutas del pack, que ya intentaron el pack) devuelve
    `no_es_de_la_plataforma` sin reenviar, para no hacer un bucle."""
    from core.billing.providers import get_billing_provider

    provider = get_billing_provider()
    if provider is None:
        log.warning("billing_webhook_no_provider")
        return _ignorado()

    if not provider.verify_webhook_signature(payload):
        if ruta == RUTA_CORRECTA:
            log.warning("billing_webhook_signature_invalid")
        if isinstance(payload, dict) and payload.get("signature") and not firma_cubre_lo_obligatorio(payload):
            # Si Wompi dejara de firmar el id, el estado o el monto, ningún pago entraría: que se vea.
            from core.shared.alerts import send_alert_once

            await send_alert_once(
                "billing_webhook_firma_incompleta",
                "Evento de Wompi con firma incompleta",
                "Llegó un evento cuya firma no cubre transaction.id, transaction.status y "
                "transaction.amount_in_cents. Se rechazó (401): revisar si Wompi cambió las propiedades firmadas.",
                severity="critical",
            )
        return ResultadoEvento(FIRMA_INVALIDA, 401)

    event = provider.parse_webhook_event(payload)
    if not event.provider_reference:
        log.warning("billing_webhook_sin_referencia")
        return _ignorado()

    from core.billing.checkout import TransaccionYaAplicada, apply_payment, tenant_del_pago

    try:
        tenant_id = await tenant_del_pago(event.provider_reference)
        if tenant_id is None:
            if not reenviar:
                return ResultadoEvento(NO_ES_DE_LA_PLATAFORMA, 200, {"status": "ignored"})
            # R-05 (ADR-0123): con la cuenta de Wompi compartida, el evento puede ser de un
            # pago del negocio que vende los planes (su pack de pagos).
            from core.billing.enrutador import reenviar_al_negocio

            destino = await reenviar_al_negocio(payload)
            if destino != "ignored" and ruta != RUTA_CORRECTA:
                # El pago del negocio se aplicó, pero Wompi lo entregó por una URL que no es la de eventos.
                await _avisar_ruta_alterna(ruta)
            return ResultadoEvento(
                NO_ES_DE_LA_PLATAFORMA,
                200,
                {"status": "reenviado" if destino != "ignored" else "ignored"},
            )
        updated = await apply_payment(
            provider_reference=event.provider_reference,
            status=event.status,
            tenant_id=tenant_id,
            amount_in_cents=_monto_firmado(payload, event.amount_in_cents),
            transaction_id=event.transaction_id,
        )
    except TransaccionYaAplicada as exc:
        # Un evento aprobado de una transacción que ya aprobó otro pago, reenviado con otro link: no se aplica
        # y no se reintenta (200). Se alerta: o es un reenvío malicioso o el proveedor cambió algo.
        from core.shared.alerts import send_alert

        log.error("billing_webhook_transaccion_repetida", tenant_id=str(exc.tenant_id))
        await send_alert(
            "Pago de plataforma con una transacción ya usada",
            f"Negocio {exc.tenant_id}, link {event.provider_reference}: llegó aprobada la transacción "
            f"{exc.transaction_id}, que ya había aprobado otro pago. No se aplicó: revisarlo.",
            severity="critical",
        )
        return _ignorado()
    except Exception:
        log.exception("billing_webhook_apply_failed")
        # 500 a propósito: Wompi reintenta el evento.
        return ResultadoEvento(FALLO, 500)

    if updated and ruta != RUTA_CORRECTA:
        await _avisar_ruta_alterna(ruta)
    return ResultadoEvento(
        APLICADO if updated else IGNORADO,
        200,
        {"status": "ok", "updated": updated, "payment": event.status},
    )


async def _avisar_ruta_alterna(ruta: str) -> None:
    """Un pago (del plan o del negocio que vende los planes) se aplicó por una URL que no es la de la plataforma:
    se compensó, pero la URL de eventos del dashboard de Wompi está mal. Una alerta por día y por ruta (ADR-0224 §4)."""
    from core.shared.alerts import send_alert_once

    log.warning("billing_webhook_ruta_alterna", ruta=ruta)
    await send_alert_once(
        f"billing_webhook_ruta_alterna:{ruta}",
        "Wompi entrega pagos en una URL equivocada",
        f"Se aplicó un pago que llegó por «/webhooks/{ruta}». El pago quedó bien, pero la URL de eventos "
        f"del dashboard de Wompi debe ser «/webhooks/{RUTA_CORRECTA}»: corregirla.",
        severity="warning",
    )


__all__ = [
    "APLICADO",
    "FALLO",
    "FIRMA_INVALIDA",
    "IGNORADO",
    "NO_ES_DE_LA_PLATAFORMA",
    "RUTA_CORRECTA",
    "ResultadoEvento",
    "procesar_evento_de_plataforma",
]
