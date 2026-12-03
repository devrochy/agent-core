"""Proveedor Wompi para la suscripción de plataforma (ADR-0046).

Cliente httpx nativo, sin SDK. Replica el algoritmo YA VERIFICADO contra el
sandbox real de `packages/pack-payments/providers/wompi.py`:
- body de `POST /v1/payment_links` (incluye `collect_shipping: false`, que Wompi
  exige aunque no está en la guía pública);
- verificación de firma del webhook (concatenar `signature.properties` en orden
  + `timestamp` + `events_secret`, SHA256);
- correlación del webhook por `transaction.payment_link_id` (NO por `id`, que
  cambia en cada intento) — es lo que se guarda al crear el link;
- mínimo por link según el ambiente (`core.payments.wompi_minimo`: 150.000 COP
  en sandbox, 1.500 en producción).

La duplicación con el pack es deliberada y documentada en el ADR: core no puede
importar un pack y el dominio (cobro de plataforma) es otro.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from core.billing.providers.base import (
    BaseBillingProvider,
    BillingProviderError,
    BillingRequestRejected,
    BillingWebhookEvent,
    MontoBajoElMinimo,
    PaymentLink,
    TransaccionDeLink,
)
from core.payments.wompi_minimo import min_amount_cop
from core.shared.logger import get_logger
from core.shared.wompi_firma import firma_cubre_lo_obligatorio, transaccion_firmada

log = get_logger(__name__)

PRODUCTION_BASE_URL = "https://production.wompi.co/v1"
SANDBOX_BASE_URL = "https://sandbox.wompi.co/v1"

_TAMANO_PAGINA = 100
_MAX_PAGINAS = 10

_STATUS_MAP = {
    "APPROVED": "aprobado",
    "DECLINED": "rechazado",
    "VOIDED": "rechazado",
    "ERROR": "rechazado",
    "PENDING": "pendiente",
}


class WompiBillingProvider(BaseBillingProvider):
    provider_name = "wompi"

    def __init__(
        self,
        *,
        public_key: str,
        private_key: str,
        events_secret: str,
        sandbox: bool = True,
    ) -> None:
        self.public_key = public_key
        self.private_key = private_key
        self.events_secret = events_secret
        self.base_url = SANDBOX_BASE_URL if sandbox else PRODUCTION_BASE_URL
        self.min_amount_cop = min_amount_cop(sandbox)

    async def create_payment_link(
        self, *, reference: str, amount_cop: float, expires_in_hours: int = 24,
        plan_name: str = "", concepto: str = "plan", descripcion: str | None = None,
    ) -> PaymentLink:
        if amount_cop < self.min_amount_cop:
            # Chequeo ANTES de la red: Wompi va a rechazar esto. Mensaje
            # accionable en vez de un 422 crudo.
            if concepto == "recarga":
                mensaje = (
                    f"La recarga cuesta menos que el mínimo de Wompi en este ambiente "
                    f"(${self.min_amount_cop:,.0f} COP): no se puede pagar aquí."
                )
            else:
                mensaje = (
                    f"El plan cuesta menos que el mínimo de Wompi (${self.min_amount_cop:,.0f} COP). "
                    "Cobrá trimestral o anual, o ajustá el precio del plan."
                )
            raise MontoBajoElMinimo(mensaje, minimo_cop=self.min_amount_cop)
        amount_in_cents = round(amount_cop * 100)
        expires_at = (datetime.now(UTC) + timedelta(hours=expires_in_hours)).isoformat()
        # Nombre visible al cliente: el plan y "SolversHub", NUNCA un nombre
        # técnico (HU-REP-04).
        visible_plan = plan_name.strip() or "plan"
        if concepto == "recarga":
            nombre = "Recarga de créditos · SolversHub"
            descripcion_visible = (descripcion or "").strip() or "Recarga de créditos — SolversHub"
        else:
            nombre = f"{visible_plan} · SolversHub"
            descripcion_visible = (descripcion or "").strip() or f"Suscripción a SolversHub — plan {visible_plan}"
        body = {
            "name": nombre,
            "description": descripcion_visible,
            "single_use": True,
            "collect_shipping": False,  # Wompi lo exige (422 real si falta)
            "currency": "COP",
            "amount_in_cents": amount_in_cents,
            "expires_at": expires_at,
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                f"{self.base_url}/payment_links",
                json=body,
                headers={"Authorization": f"Bearer {self.private_key}"},
            )
        if resp.status_code >= 400:
            raise BillingRequestRejected(
                f"Wompi rechazó el link de pago: {resp.status_code} {resp.text[:300]}"
            )
        data = resp.json().get("data", {})
        link_id = data.get("id")
        if not link_id:
            raise BillingRequestRejected("Respuesta de Wompi sin id de link de pago")
        return PaymentLink(
            provider_reference=str(link_id),
            url=f"https://checkout.wompi.co/l/{link_id}",
        )

    async def transacciones_de_links(
        self, links: set[str], *, desde: datetime, hasta: datetime
    ) -> dict[str, list[TransaccionDeLink]] | None:
        """`GET /transactions` del rango (exige from_date, until_date, page y page_size) filtrado aquí por
        `payment_link_id`. Una falla de red o un 4xx/5xx lanza `BillingProviderError`: quien llama no concluye nada."""
        encontradas: dict[str, list[TransaccionDeLink]] = {}
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                for pagina in range(1, _MAX_PAGINAS + 1):
                    resp = await client.get(
                        f"{self.base_url}/transactions",
                        params={
                            "from_date": desde.date().isoformat(),
                            "until_date": hasta.date().isoformat(),
                            "page": pagina,
                            "page_size": _TAMANO_PAGINA,
                        },
                        headers={"Authorization": f"Bearer {self.private_key}"},
                    )
                    if resp.status_code >= 400:
                        raise BillingProviderError(f"Wompi respondió {resp.status_code} al consultar transacciones")
                    datos = resp.json().get("data") or []
                    for t in datos:
                        link = t.get("payment_link_id")
                        if link in links and t.get("id"):
                            encontradas.setdefault(link, []).append(
                                TransaccionDeLink(
                                    id=str(t["id"]),
                                    status=_STATUS_MAP.get(str(t.get("status", "")).upper(), "pendiente"),
                                    amount_in_cents=t.get("amount_in_cents"),
                                )
                            )
                    if len(datos) < _TAMANO_PAGINA:
                        break
                else:
                    raise BillingProviderError("Demasiadas transacciones en el rango: la consulta quedó incompleta")
        except httpx.HTTPError as exc:
            raise BillingProviderError(f"No se pudo consultar a Wompi: {type(exc).__name__}") from exc
        return encontradas

    def verify_webhook_signature(self, payload: dict[str, Any]) -> bool:
        signature = payload.get("signature") or {}
        properties = signature.get("properties") or []
        checksum = signature.get("checksum") or ""
        timestamp = payload.get("timestamp")
        data = payload.get("data") or {}
        if not properties or not checksum or timestamp is None:
            return False
        # Un checksum válido sobre otras propiedades no autentica el id, el estado ni el monto (hallazgo de
        # SPEC-51): sin las tres firmadas, el evento no vale.
        if not firma_cubre_lo_obligatorio(payload):
            return False

        parts: list[str] = []
        for dotted_path in properties:
            value: Any = data
            for key in dotted_path.split("."):
                value = value.get(key) if isinstance(value, dict) else None
                if value is None:
                    break
            parts.append(str(value) if value is not None else "")

        concatenated = "".join(parts) + str(timestamp) + self.events_secret
        computed = hashlib.sha256(concatenated.encode()).hexdigest()
        # Comparación en tiempo constante (HU-SH-04): no filtra por tiempos cuánto coincide.
        return hmac.compare_digest(computed.lower(), str(checksum).lower())

    def parse_webhook_event(self, payload: dict[str, Any]) -> BillingWebhookEvent:
        transaction = (payload.get("data") or {}).get("transaction") or {}
        raw_status = str(transaction.get("status", "")).upper()
        # `payment_link_id` es el id del link reusable (lo que guardamos);
        # `id` cambia en cada intento y NO correlaciona (bug real ya visto).
        return BillingWebhookEvent(
            provider_reference=str(transaction.get("payment_link_id", "")),
            status=_STATUS_MAP.get(raw_status, "pendiente"),
            amount_in_cents=transaction.get("amount_in_cents"),
            raw=payload,
            transaction_id=transaccion_firmada(payload),
        )
