"""Catálogo de planes (ADR-0045).

La fuente de verdad de los planes es este módulo (tipado, versionado en git).
`sync_plans()` lo espeja a la tabla de sistema `plans` (sin RLS) para que el
panel y las FKs lo consulten. Mismo patrón que `plugin_manager.sync_registry()`.

`limits` usa las claves de `core.billing.metrics.METRIC_KEYS`. `None` = ilimitado.

Planes v3 por créditos (D-79, SPEC-51, ADR-0208, HU-BILL-18): mismos `plan_id`, precios y
créditos nuevos. El crédito mensual (`monthly_credits`) es el único tope de consumo: los topes de
volumen de v1 (`conversaciones`, audio, OCR, `mensajes`, `costo_llm_usd`) y `plugins` salieron del
registro de métricas. Lo que queda en `limits` son topes estructurales, que solo bloquean un alta
(clientes, agentes, colaboradores, conexiones, correos y, en el pack de conocimiento, documentos y MB).

`features` (ADR-0208 §9, ADR-0209): `canales` lista con el vocabulario de
`ChannelConnection.channel` todos los canales conversacionales del plan; `nivel_ia`, `byok`,
`acumulable_meses`, `descuento_recarga` (`None` = el plan no compra recargas), `marca_propia`,
`tienda` (tienda virtual del negocio, HU-TDA-01),
`historial_dias` (`None` = ilimitado; solo oculta en el panel, HU-BILL-25), `exportar` (CSV de
conversaciones, HU-BILL-25), `campanas` y `soporte`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from core.billing.metrics import METRIC_KEYS
from core.shared.logger import get_logger

log = get_logger(__name__)


@dataclass(frozen=True)
class Plan:
    id: str
    name: str
    price_cop: int
    limits: dict[str, int | None]
    features: dict[str, Any] = field(default_factory=dict)
    trial_days: int = 0
    interval_days: int = 30
    sort_order: int = 0
    is_public: bool = True
    # Crédito mensual de uso (1 crédito = COP 10, ADR-0144): el único tope de consumo (D-79,
    # ADR-0208). El turno lo consulta (`enforcement.turn_quota_metric`) y las acciones cotizadas
    # lo verifican con `creditos.alcanza`. `None` = sin crédito definido (no se limita).
    monthly_credits: int | None = None
    currency: str = "COP"

    @property
    def is_free(self) -> bool:
        return self.price_cop <= 0


# Topes que cuenta un pack, no el core (ADR-0145 §2): el pack mide lo suyo y los aplica con
# `enforcement.enforce_pack_growth`. `core/billing/metrics.py` no consulta tablas de packs, así
# que estas claves no son métricas del registro ni salen en las barras de consumo.
PACK_LIMIT_KEYS: frozenset[str] = frozenset({"documentos", "conocimiento_mb"})


def _validate_limits(limits: dict[str, int | None]) -> None:
    unknown = set(limits) - METRIC_KEYS - PACK_LIMIT_KEYS
    if unknown:
        raise ValueError(f"Métricas desconocidas en el plan: {sorted(unknown)}")
    for key, value in limits.items():
        if value is not None and (not isinstance(value, int) or value < 0):
            raise ValueError(f"Límite inválido para {key}: {value!r}")


# Fuente única del catálogo: `sync_plans()` lo espeja a la tabla `plans` al arrancar (la
# migración `0034` solo sembró la versión inicial; `upsert_plan` sobrescribe precio, límites y
# features por `plan_id`, así que un catálogo nuevo no necesita migración de datos).
PLANS: tuple[Plan, ...] = (
    Plan(
        id="free",
        name="Free",
        price_cop=0,
        trial_days=30,
        sort_order=0,
        monthly_credits=1_500,
        limits={
            "clientes": 100,
            "agentes": 1,
            "colaboradores": 2,
            # Topes estructurales de canales (ADR-0208 §8, HU-BILL-19).
            "conexiones": 1,
            "correos": 0,
            "tipos_de_pago": 2,
            # Pack de conocimiento (ADR-0145 §2): documentos vivos y MB subidos.
            "documentos": 3,
            "conocimiento_mb": 10,
        },
        features={
            "canales": ["whatsapp", "web"],
            "nivel_ia": "estandar",
            "byok": False,
            "acumulable_meses": 0,
            "descuento_recarga": None,
            "marca_propia": False,
            "tienda": False,
            "historial_dias": 30,
            "exportar": False,
            "campanas": "ninguna",
            "soporte": "comunidad",
        },
    ),
    Plan(
        id="basic",
        name="Basic",
        price_cop=129_000,
        sort_order=1,
        monthly_credits=12_000,
        limits={
            "clientes": 1_000,
            "agentes": 2,
            "colaboradores": 5,
            "conexiones": 2,
            "correos": 1,
            "tipos_de_pago": 4,
            "documentos": 20,
            "conocimiento_mb": 100,
        },
        features={
            "canales": ["whatsapp", "web", "telegram"],
            "nivel_ia": "estandar",
            "byok": False,
            "acumulable_meses": 0,
            "descuento_recarga": 0,
            "marca_propia": False,
            "tienda": True,
            "historial_dias": 90,
            "exportar": False,
            "campanas": "recordatorios",
            "soporte": "email",
        },
    ),
    Plan(
        id="premium",
        name="Premium",
        price_cop=299_000,
        sort_order=2,
        monthly_credits=40_000,
        limits={
            "clientes": 5_000,
            "agentes": 5,
            "colaboradores": 15,
            "conexiones": 6,
            "correos": 3,
            "tipos_de_pago": 8,
            "documentos": 100,
            "conocimiento_mb": 500,
        },
        features={
            "canales": ["whatsapp", "web", "telegram", "instagram", "messenger"],
            "nivel_ia": "avanzado",
            "byok": False,
            "acumulable_meses": 1,
            "descuento_recarga": 15,
            "marca_propia": True,
            "tienda": True,
            "historial_dias": 365,
            "exportar": True,
            "campanas": "completas",
            "soporte": "prioritario",
        },
    ),
    Plan(
        id="empresarial",
        name="Empresarial",
        price_cop=799_000,
        sort_order=3,
        monthly_credits=120_000,
        limits={
            "clientes": None,
            "agentes": None,
            "colaboradores": 50,
            "conexiones": 20,
            "correos": 10,
            "tipos_de_pago": 20,
            "documentos": 500,
            "conocimiento_mb": 2_000,
        },
        features={
            "canales": ["whatsapp", "web", "telegram", "instagram", "messenger"],
            "nivel_ia": "avanzado",
            "byok": True,
            "acumulable_meses": 2,
            "descuento_recarga": 25,
            "marca_propia": True,
            "tienda": True,
            "historial_dias": None,
            "exportar": True,
            "campanas": "completas",
            "soporte": "dedicado",
        },
    ),
)

for _plan in PLANS:
    _validate_limits(_plan.limits)

PLANS_BY_ID: dict[str, Plan] = {plan.id: plan for plan in PLANS}
FREE_PLAN_ID = "free"


def get_plan(plan_id: str) -> Plan | None:
    return PLANS_BY_ID.get(plan_id)


# ------------------------------------------------------------------ recargas (ADR-0209 §4, D-79)
@dataclass(frozen=True)
class PaqueteDeRecarga:
    """Paquete de créditos que un negocio con plan pago compra por Wompi (HU-BILL-23). `precio_cop` es el
    de lista: el que paga cada negocio sale de `precio_de_recarga` con el descuento de su plan."""

    id: str
    creditos: int
    precio_cop: int


PAQUETES_DE_RECARGA: tuple[PaqueteDeRecarga, ...] = (
    PaqueteDeRecarga(id="recarga_5000", creditos=5_000, precio_cop=55_000),
    PaqueteDeRecarga(id="recarga_20000", creditos=20_000, precio_cop=199_000),
)
PAQUETES_DE_RECARGA_POR_ID: dict[str, PaqueteDeRecarga] = {p.id: p for p in PAQUETES_DE_RECARGA}


def get_paquete_de_recarga(paquete_id: str) -> PaqueteDeRecarga | None:
    return PAQUETES_DE_RECARGA_POR_ID.get(paquete_id)


def descuento_de_recarga(plan: Plan | None) -> int | None:
    """Porcentaje de descuento de las recargas del plan (`features.descuento_recarga`), o None si el plan
    no compra recargas (Free, un plan desconocido o un valor fuera de 0-100)."""
    if plan is None or plan.is_free:
        return None
    valor = plan.features.get("descuento_recarga")
    if isinstance(valor, bool) or not isinstance(valor, int) or not 0 <= valor < 100:
        return None
    return valor


def precio_de_recarga(paquete: PaqueteDeRecarga, plan: Plan) -> int | None:
    """Precio en pesos enteros del paquete para el plan: el de lista menos `descuento_recarga`, redondeado
    a la unidad (mitades hacia arriba). None si el plan no compra recargas."""
    descuento = descuento_de_recarga(plan)
    if descuento is None:
        return None
    precio = Decimal(paquete.precio_cop) * (Decimal(100) - Decimal(descuento)) / Decimal(100)
    return int(precio.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def plan_alcanza(plan_actual: str | None, plan_minimo: str | None) -> bool:
    """¿El plan `plan_actual` cubre a `plan_minimo`? Orden del catálogo (`sort_order`): free < basic <
    premium < empresarial. Un `plan_minimo` vacío o desconocido no exige nada; un `plan_actual`
    desconocido no alcanza (quien llama decide qué hacer sin suscripción, ver
    `habilidades_del_plan`)."""
    requerido = get_plan(plan_minimo) if plan_minimo else None
    if requerido is None:
        return True
    actual = get_plan(plan_actual) if plan_actual else None
    return actual is not None and actual.sort_order >= requerido.sort_order


def public_plans() -> list[Plan]:
    return sorted((p for p in PLANS if p.is_public), key=lambda p: p.sort_order)


def plan_limits(plan_id: str) -> dict[str, int | None]:
    plan = get_plan(plan_id)
    return dict(plan.limits) if plan else {}


def _features_espejadas(plan: Plan) -> dict[str, Any]:
    """`features` que se espejan a la tabla: el crédito mensual va ahí (sin migración: la
    tabla `plans` no tiene columna propia y `features` ya es jsonb)."""
    features = dict(plan.features)
    if plan.monthly_credits is not None:
        features["credito_mensual"] = plan.monthly_credits
    return features


async def sync_plans() -> int:
    """Espeja el catálogo de código a la tabla `plans` (upsert idempotente).

    Escribe vía `upsert_plan()` SECURITY DEFINER: `app_runtime` (rol del runtime)
    solo tiene SELECT sobre `plans`, porque el catálogo define precios y límites
    compartidos y no debe ser alterable desde una sesión de tenant.

    No borra planes ausentes del código (un plan retirado se marca a mano para
    no romper FKs de suscripciones históricas). Devuelve cuántos tocó.
    """
    from sqlalchemy import text

    from core.db.session import get_session

    try:
        async with get_session() as session:
            for plan in PLANS:
                await session.execute(
                    text(
                        "select upsert_plan(:id, :name, :price_cop, :currency, "
                        ":interval_days, :trial_days, cast(:limits as jsonb), "
                        "cast(:features as jsonb), :sort_order, :is_public, :version)"
                    ),
                    {
                        "id": plan.id,
                        "name": plan.name,
                        "price_cop": plan.price_cop,
                        "currency": plan.currency,
                        "interval_days": plan.interval_days,
                        "trial_days": plan.trial_days,
                        "limits": __import__("json").dumps(plan.limits),
                        "features": __import__("json").dumps(_features_espejadas(plan)),
                        "sort_order": plan.sort_order,
                        "is_public": plan.is_public,
                        "version": 1,
                    },
                )
            await session.commit()
        return len(PLANS)
    except Exception as exc:  # tabla/función ausente antes de migrar: no tumbar el arranque
        log.warning("plans_sync_failed", error=type(exc).__name__)
        return 0


__all__ = [
    "FREE_PLAN_ID",
    "PAQUETES_DE_RECARGA",
    "PLANS",
    "PLANS_BY_ID",
    "PaqueteDeRecarga",
    "Plan",
    "descuento_de_recarga",
    "get_paquete_de_recarga",
    "get_plan",
    "plan_alcanza",
    "plan_limits",
    "precio_de_recarga",
    "public_plans",
    "sync_plans",
]
