"""El techo de nivel de IA que pone el plan del negocio (ADR-0210 §4, HU-BILL-24)."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from core.billing.plans import get_plan
from core.billing.service import get_active_subscription
from core.llm.niveles import ESTANDAR, Nivel, nivel_del_plan
from core.shared.logger import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class PlanDelNegocio:
    """Lo que el nivel necesita del plan: su id y el techo. `techo=None` = sin suscripción o plan desconocido."""

    plan_id: str | None
    plan_name: str
    techo: Nivel | None


async def plan_del_negocio(tenant_id: uuid.UUID, *, session: Any = None) -> PlanDelNegocio:
    """El techo del plan activo. Sin suscripción o con un plan que el catálogo no conoce no hay techo
    (grandfathered, el mismo criterio que `enforcement.quota_decision`)."""
    sub = await get_active_subscription(tenant_id, session=session)
    if sub is None:
        return PlanDelNegocio(None, "—", None)
    plan = get_plan(sub.plan_id)
    if plan is None:
        return PlanDelNegocio(sub.plan_id, sub.plan_id, None)
    return PlanDelNegocio(plan.id, plan.name, nivel_del_plan(plan.features))


async def techo_del_negocio(tenant_id: uuid.UUID) -> Nivel | None:
    """El techo del turno (ADR-0210 §4). Si la lectura falla se cierra en Estándar: el techo protege el costo."""
    try:
        return (await plan_del_negocio(tenant_id)).techo
    except PermissionError:
        raise
    except Exception:
        log.warning("nivel_ia_techo_no_leido", tenant_id=str(tenant_id), exc_info=True)
        return ESTANDAR
