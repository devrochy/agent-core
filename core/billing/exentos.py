"""Negocios exentos del bloqueo por billing (enmienda 2026-12-22 de ADR-0045).

`BILLING_NEGOCIOS_EXENTOS`: UUID de negocios separados por coma, hoy solo el de la casa
(`solvershub`, que vende los planes de la plataforma). Un negocio exento:

- nunca queda no operacional por su suscripción de plataforma (`tenant_operativo`): sigue
  respondiendo aunque el período venza. El ciclo de vida del tenant (`suspended`, borrado) sí lo
  corta, como a cualquiera;
- no pasa a `past_due`/`expired` en el cron (`normalize_expired_subscriptions`);
- no recibe cobros de renovación (`renovar_negocio`): la plataforma no se cobra a sí misma.

Las cuotas del plan y el crédito del mes siguen aplicando: la exención es del vencimiento.

Vacía = nadie exento (fail-closed hacia el bloqueo duro de ADR-0045). Solo UUID, por el mismo motivo
que `PROVISIONING_SELLER_TENANTS`: el slug de un negocio borrado podría volver a usarse. Es una variable
de entorno y no una opción del panel: ningún admin de un negocio puede eximirse.
"""

from __future__ import annotations

import uuid

from core.config import get_settings
from core.shared.logger import get_logger

log = get_logger(__name__)


def negocios_exentos() -> frozenset[uuid.UUID]:
    """UUID de la lista. Una entrada que no es un UUID se ignora y queda en el log."""
    exentos: set[uuid.UUID] = set()
    for parte in (get_settings().billing_negocios_exentos or "").split(","):
        valor = parte.strip()
        if not valor:
            continue
        try:
            exentos.add(uuid.UUID(valor))
        except ValueError:
            log.warning("billing_exento_invalido", entrada=valor[:64])
    return frozenset(exentos)


def es_exento(tenant_id: uuid.UUID | None) -> bool:
    """¿El negocio está exento del bloqueo por vencimiento de su suscripción de plataforma?"""
    return tenant_id is not None and tenant_id in negocios_exentos()
