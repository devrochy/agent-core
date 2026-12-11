"""Capacidad de suscripciones del core — contrato v2 (HU-SUB-01, ADR-0106; v2 en ADR-0177).

Un proveedor (`pack_subscriptions` hoy; `pack_cobranza` con HU-SUB-15) registra
una `SubscriptionCapability`: el catálogo de planes y la inscripción (`listar_planes`,
`plan_por_codigo`, `cotizar_inscripcion`, `inscribir`) y el ciclo de vida de la suscripción
(`get`, `list_for_customer`, `pause`, `resume`, `cancel`, `change_plan`, `charge_link`). El core
despacha las tools `sub_*` al proveedor del negocio. Commerce ya no vende planes (HU-COM-17):
no activa suscripciones ni registra un catálogo.

Selección del proveedor: `capability_for_tenant` resuelve entre los proveedores
habilitados para el tenant (packs de su AgentSpec); dos habilitados sin elección
explícita lanzan `SubscriptionProviderAmbiguity` (configuración visible en el panel).
La elección del negocio vive en `tenants.settings["subscriptions"]["provider"]`
(HU-SUB-09): `capability_del_negocio` la aplica y `estado_proveedor` la explica.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any, Protocol, TypedDict, runtime_checkable

from core.shared.exceptions import BusinessError
from core.shared.logger import get_logger

log = get_logger(__name__)


class SubscriptionError(BusinessError):
    """Rechazo de NEGOCIO de una capacidad (HU-ARCH-18): resultado controlado,
    el proveedor SIGUE habilitado. `code` es estable para el golden set."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "error_suscripcion",
        data: dict[str, Any] | None = None,
        escalate: bool = False,
    ) -> None:
        super().__init__(message, code=code, escalate=escalate)
        # SPEC-43: datos que el llamador necesita para armar su respuesta (campos que faltan, los
        # documentos y el token de los términos, las opciones de vertical…). Nunca secretos.
        self.data = dict(data or {})

    # Lo de `data` que el modelo SÍ necesita para corregir el intento. El token y los documentos de los términos
    # (`terminos_pendientes`) no entran: los lleva el resumen del procedimiento, no el modelo.
    _DATA_PARA_EL_MODELO = ("faltan", "faltan_datos", "campo", "opciones")

    def as_result(self) -> dict:
        """El resultado de siempre más los campos de `data` que dicen qué corregir (antes se perdían: el modelo
        solo veía «Faltan datos del cliente» y reintentaba a ciegas hasta agotar el tope de iteraciones)."""
        resultado = super().as_result()
        for clave in self._DATA_PARA_EL_MODELO:
            if clave in self.data:
                resultado[clave] = self.data[clave]
        return resultado


class SubscriptionProviderAmbiguity(SubscriptionError):
    """Dos proveedores habilitados sin elección explícita (config del tenant)."""

    def __init__(self, provider_ids: list[str]) -> None:
        self.provider_ids = sorted(provider_ids)
        super().__init__(
            "Dos proveedores de suscripción habilitados sin elección explícita: "
            f"{', '.join(self.provider_ids)}. Elige uno en la configuración del negocio.",
            code="proveedor_ambiguo",
        )


class PlanSnapshot(TypedDict, total=False):
    """Snapshot del plan que arma el SERVIDOR (commerce/admin), nunca el LLM."""

    plan_code: str
    nombre: str
    precio: float
    moneda: str
    periodicidad: str  # mensual | trimestral | anual
    trial_dias: int  # solo Free tiene prueba (D-16)
    # SPEC-43 (ADR-0177): es un objeto ({"clientes": 500}), no una lista; el tipo anterior estaba muerto
    # (nadie lo rellenaba ni lo consumía).
    entitlements: dict[str, Any]
    plan_id: str  # id del plan del catálogo de suscripciones (SPEC-43)
    plan_plataforma: (
        str | None
    )  # plan de la plataforma que vende (free|basic|…); None en un plan propio del vendedor
    descripcion: str


class SubscriptionView(TypedDict, total=False):
    """Vista canónica de una suscripción (para tools y panel)."""

    subscription_id: str
    plan_code: str
    plan: str
    estado: str
    valor_periodo: float
    moneda: str
    proximo_cargo: str | None
    trial_termina: str | None
    cargos: list[dict[str, Any]]
    # HU-SUB-07 (ADR-0111)
    referencia: str | None  # número público de la inscripción (`SUB-0001`)
    cambio_programado: dict[str, Any] | None  # downgrade al próximo período
    cambio: str  # resultado de change_plan: inmediato | pendiente_pago | programado
    cargo_cambio: dict[str, Any] | None  # cargo de la diferencia (monto, link, referencia)
    # SPEC-43 (ADR-0177): inscripción
    numero_publico: str | None  # `SUB-0001`
    plan_id: str | None
    cargo_inscripcion: (
        dict[str, Any] | None
    )  # {monto, link, referencia}: primer cobro de un plan de pago
    inscripcion: str  # resultado de `inscribir`: nueva | repetida | cambio_de_plan
    # HU-INMO-08 (ADR-0160): contrato de plazo fijo identificado por la referencia del pack que lo creó.
    referencia_externa: str | None
    plazo_fijo: bool
    autogestion: bool  # False: el cliente no la pausa, cancela ni cambia por chat
    fin: str | None
    contrato: str  # resultado de `crear_contrato`: nuevo | repetido


class ChargeLink(TypedDict, total=False):
    url: str
    referencia: str
    periodo: str
    monto: float


@runtime_checkable
class SubscriptionCapability(Protocol):
    provider_id: str

    async def get(self, subscription_id: uuid.UUID) -> SubscriptionView: ...

    async def list_for_customer(self, customer_id: uuid.UUID) -> list[SubscriptionView]: ...

    async def pause(
        self, subscription_id: uuid.UUID, *, reason: str = "", actor: str = ""
    ) -> SubscriptionView: ...

    async def resume(self, subscription_id: uuid.UUID, *, actor: str = "") -> SubscriptionView: ...

    async def cancel(
        self, subscription_id: uuid.UUID, *, reason: str = "", actor: str = ""
    ) -> SubscriptionView: ...

    async def change_plan(
        self,
        subscription_id: uuid.UUID,
        *,
        plan_id: str,
        plan: PlanSnapshot,
    ) -> SubscriptionView: ...

    async def charge_link(self, subscription_id: uuid.UUID, *, period: str = "") -> ChargeLink: ...

    # ---- planes e inscripción (SPEC-43, ADR-0177)
    async def listar_planes(self, *, solo_activos: bool = True) -> list[PlanSnapshot]: ...

    async def plan_por_codigo(self, codigo: str) -> PlanSnapshot | None: ...

    async def cotizar_inscripcion(
        self,
        plan_code: str,
        codigo_promocion: str | None = None,
        *,
        customer_id: uuid.UUID | None = None,
    ) -> dict[str, Any]: ...

    async def inscribir(
        self,
        *,
        customer_id: uuid.UUID,
        plan_code: str,
        datos_alta: dict[str, Any] | None = None,
        origen: str = "agente",
        metodo_pago: str = "pago_en_linea",
        terminos: dict[str, Any] | None = None,
        codigo_promocion: str | None = None,
        monto_esperado: Any = None,
    ) -> SubscriptionView: ...


@dataclass
class SubscriptionRegistry:
    _caps: dict[str, SubscriptionCapability] = field(default_factory=dict)

    def register(self, provider_id: str, capability: SubscriptionCapability) -> None:
        """Idempotente: registrar dos veces el mismo proveedor reemplaza la entrada."""
        self._caps[provider_id] = capability

    def unregister(self, provider_id: str) -> None:
        self._caps.pop(provider_id, None)

    def get(self, provider_id: str) -> SubscriptionCapability | None:
        return self._caps.get(provider_id)

    def registered_provider_ids(self) -> list[str]:
        return sorted(self._caps)

    def capability_for(self, enabled: set[str] | None) -> SubscriptionCapability | None:
        """Primera capacidad de un proveedor habilitado (o cualquiera si `enabled` es None).

        Compatibilidad con el consumo previo al ADR-0106.
        """
        for pid, cap in self._caps.items():
            if enabled is None or pid in enabled:
                return cap
        return None

    async def enabled_for_tenant(self, tenant_id: uuid.UUID) -> list[str]:
        """Proveedores registrados que el negocio tiene entre los packs del negocio (`packs_del_negocio`, ADR-0206 §5).

        Antes se miraba `plugin_manager.is_active`, que es por PROCESO: con todos los
        packs activos en el worker, cualquier proveedor contaba para cualquier negocio
        (HU-SUB-09).
        """
        from core.agents.instalaciones_agente import packs_del_negocio
        from core.shared.tenant import tenant_scope

        async with tenant_scope(tenant_id):
            packs = await packs_del_negocio(tenant_id)
        return sorted(pid for pid in self._caps if pid in packs)

    async def capability_for_tenant(
        self, tenant_id: uuid.UUID, provider: str | None = None
    ) -> SubscriptionCapability | None:
        """Proveedor de suscripción del tenant (ADR-0106).

        - `provider` explícito: debe estar registrado Y habilitado para el
          tenant; si no, error claro (configuración visible en el panel).
        - Sin `provider`: 0 habilitados → None; 1 → ese; 2+ →
          `SubscriptionProviderAmbiguity`.
        """
        habilitados = await self.enabled_for_tenant(tenant_id)
        if provider is not None:
            cap = self._caps.get(provider)
            if cap is None:
                raise SubscriptionError(
                    f"El proveedor de suscripción '{provider}' no está instalado.",
                    code="proveedor_no_registrado",
                )
            if provider not in habilitados:
                raise SubscriptionError(
                    f"El proveedor de suscripción '{provider}' no está habilitado para este negocio.",
                    code="proveedor_deshabilitado",
                )
            return cap
        if len(habilitados) == 0:
            return None
        if len(habilitados) == 1:
            return self._caps[habilitados[0]]
        raise SubscriptionProviderAmbiguity(habilitados)


subscription_registry = SubscriptionRegistry()


# ------------------------------------------------- elección del negocio (HU-SUB-09)
SETTINGS_KEY = "subscriptions"


async def proveedor_configurado(tenant_id: uuid.UUID) -> str | None:
    """Proveedor elegido por el negocio (`tenants.settings.subscriptions.provider`).

    `tenants` es tabla de sistema (sin RLS): el `tenant_id` debe venir del principal o
    del contexto (`get_current_tenant_id()`), nunca del cuerpo de una petición ni del LLM.
    """
    from core.db.models import Tenant
    from core.db.session import get_session

    async with get_session() as session:
        tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        return None
    valor = ((tenant.settings or {}).get(SETTINGS_KEY) or {}).get("provider")
    return str(valor) if valor else None


async def guardar_proveedor(tenant_id: uuid.UUID, provider: str | None) -> None:
    """Guarda (o borra con None) la elección. Quien llama valida que esté habilitado.

    Igual que `proveedor_configurado`: el `tenant_id` sale del principal, nunca del body.
    """
    from core.db.models import Tenant
    from core.db.session import get_session

    async with get_session() as session:
        # FOR UPDATE: otro escritor de `settings` (p. ej. el interruptor del alta automática,
        # ADR-0125) no se pierde entre la lectura y la escritura.
        tenant = await session.get(Tenant, tenant_id, with_for_update=True)
        if tenant is None:
            raise SubscriptionError("Negocio no encontrado.", code="sin_negocio")
        settings = dict(tenant.settings or {})
        bloque = dict(settings.get(SETTINGS_KEY) or {})
        if provider:
            bloque["provider"] = provider
        else:
            bloque.pop("provider", None)
        settings[SETTINGS_KEY] = bloque
        tenant.settings = settings


async def capability_del_negocio(tenant_id: uuid.UUID) -> SubscriptionCapability | None:
    """Proveedor que usa el negocio: el elegido o, sin elección, el único habilitado.

    Lanza `SubscriptionProviderAmbiguity` con 2+ habilitados sin elección y
    `SubscriptionError` si el elegido ya no está habilitado.
    """
    return await subscription_registry.capability_for_tenant(
        tenant_id, await proveedor_configurado(tenant_id)
    )


class EstadoProveedor(TypedDict):
    estado: str  # ok | sin_proveedor | ambiguo | invalido
    configurado: str | None
    efectivo: str | None
    habilitados: list[str]
    mensaje: str


async def estado_proveedor(tenant_id: uuid.UUID) -> EstadoProveedor:
    """Diagnóstico para el panel: qué proveedor se usa y, si no hay uno claro, por qué."""
    habilitados = await subscription_registry.enabled_for_tenant(tenant_id)
    configurado = await proveedor_configurado(tenant_id)
    base: EstadoProveedor = {
        "estado": "ok",
        "configurado": configurado,
        "efectivo": None,
        "habilitados": habilitados,
        "mensaje": "",
    }
    try:
        cap = await subscription_registry.capability_for_tenant(tenant_id, configurado)
    except SubscriptionProviderAmbiguity as exc:
        return {**base, "estado": "ambiguo", "mensaje": exc.message}
    except SubscriptionError as exc:
        return {**base, "estado": "invalido", "mensaje": exc.message}
    if cap is None:
        return {
            **base,
            "estado": "sin_proveedor",
            "mensaje": "No hay una habilidad de suscripciones activa: activa Suscripciones "
            "(cobro en línea) o Cobranza (cobro en campo) para vender planes recurrentes.",
        }
    return {**base, "efectivo": cap.provider_id}


async def permite_varias(capability: SubscriptionCapability) -> bool:
    """¿El proveedor permite varias suscripciones por cliente? Operación opcional del
    contrato (ADR-0111): si no la implementa, no las permite."""
    metodo = getattr(capability, "permite_varias", None)
    if metodo is None:
        return False
    try:
        return bool(await metodo())
    except Exception:
        log.warning(
            "permite_varias_fallo", provider=getattr(capability, "provider_id", "?"), exc_info=True
        )
        return False


# ------------------------------------------------- operaciones opcionales (HU-SH-04, ADR-0123)
# El cobro de la plataforma por dos canales necesita una operación más del proveedor. Es
# opcional (como `permite_varias`): un proveedor que no la implementa devuelve None y el
# llamador lo trata como «sin soporte» (la conciliación lo muestra).


async def registrar_pago_externo(
    capability: SubscriptionCapability,
    subscription_id: uuid.UUID,
    *,
    inicio: Any,
    fin: Any,
    referencia: str,
    canal: str,
) -> dict[str, Any] | None:
    """El período que empieza en `inicio` lo pagó otro canal: el cargo queda pagado y el
    proveedor no lo vuelve a cobrar. `{"estado": registrado | ya_registrado | duplicado, …}`."""
    metodo = getattr(capability, "registrar_pago_externo", None)
    if metodo is None:
        return None
    return dict(
        await metodo(subscription_id, inicio=inicio, fin=fin, referencia=referencia, canal=canal)
    )


# ------------------------------------------------- contratos de plazo fijo (HU-INMO-08, ADR-0160)
# Operación opcional, con el molde de `registrar_pago_externo`: un pack (p. ej. el inmobiliario) crea el cobro periódico
# de un contrato con inicio, día de pago y fin, identificado por su `referencia`, sin plan del catálogo y sin que el
# cliente lo pause o cancele por chat. Un proveedor que no la implementa devuelve None («sin soporte»).


async def crear_contrato(
    capability: SubscriptionCapability,
    *,
    customer_id: uuid.UUID,
    referencia: str,
    concepto: str,
    valor: Any,
    inicio: Any,
    dia_pago: int,
    fin: Any = None,
    moneda: str = "COP",
    periodicidad: str = "mensual",
    cobrar_periodo_inicial: bool = False,
    autogestion: bool = False,
    pack_duenio: str,
) -> SubscriptionView | None:
    """Crea (o devuelve, si ya existe con los mismos datos) la suscripción de plazo fijo de `referencia`.
    `SubscriptionError` con `contrato_distinto` si la referencia existe con otros datos."""
    metodo = getattr(capability, "crear_contrato", None)
    if metodo is None:
        return None
    return await metodo(
        customer_id=customer_id,
        referencia=referencia,
        concepto=concepto,
        valor=valor,
        inicio=inicio,
        dia_pago=dia_pago,
        fin=fin,
        moneda=moneda,
        periodicidad=periodicidad,
        cobrar_periodo_inicial=cobrar_periodo_inicial,
        autogestion=autogestion,
        pack_duenio=pack_duenio,
    )


async def programar_valor(
    capability: SubscriptionCapability,
    subscription_id: uuid.UUID,
    *,
    valor: Any,
    desde: Any,
    solicitante: str,
) -> SubscriptionView | None:
    """Nuevo valor del período desde `desde`, sin prorrateo (reutiliza `cambio_programado`). Solo el pack dueño o
    el panel; None si el proveedor no lo implementa."""
    metodo = getattr(capability, "programar_valor", None)
    if metodo is None:
        return None
    return await metodo(subscription_id, valor=valor, desde=desde, solicitante=solicitante)


# ------------------------------------------------- cotización del cambio de plan (HU-AOS-08)
# Adenda de ADR-0111. El procedimiento `cambiar_plan` (ADR-0113) confirma con un botón el monto
# que el servidor va a cobrar: el proveedor cotiza sin efectos (`cotizar_cambio`) y `change_plan`
# recibe el monto confirmado (`monto_esperado`) para compararlo, en la misma transacción, con su
# propio cálculo. Son opcionales y van juntas: un proveedor que no implementa `cotizar_cambio`
# no soporta el procedimiento (las tools devuelven un error de negocio) y su `change_plan` nunca
# recibe `monto_esperado`.


def soporta_cotizacion(capability: SubscriptionCapability) -> bool:
    return callable(getattr(capability, "cotizar_cambio", None))


async def cotizar_cambio(
    capability: SubscriptionCapability,
    subscription_id: uuid.UUID,
    *,
    plan_id: str,
    plan: PlanSnapshot,
    codigo_promocion: str | None = None,
) -> dict[str, Any]:
    """Lo que haría `change_plan` con ese plan, sin efectos: `{cambio, monto_a_pagar,
    precio_nuevo, …}`. Lanza `SubscriptionError` (los mismos rechazos que `change_plan`).
    `codigo_promocion` (HU-SUB-34) solo viaja si el cliente trajo uno: un proveedor sin promociones
    no lo recibe."""
    metodo = getattr(capability, "cotizar_cambio", None)
    if not callable(metodo):
        raise SubscriptionError(
            "Este proveedor de suscripciones no cotiza cambios de plan.", code="sin_cotizacion"
        )
    extra = {"codigo_promocion": codigo_promocion} if codigo_promocion else {}
    return dict(await metodo(subscription_id, plan_id=plan_id, plan=plan, **extra))
