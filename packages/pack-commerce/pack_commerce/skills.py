"""Skills del CRM v2: catálogo, ventas (cotización -> pedido) y leads.

Adaptación de los dominios de agent-sale (commerce + catalog) al contrato de
agent-core. Reglas de oro:
- El LLM NUNCA inventa precios/stock: consultar_inventario es la única fuente.
- Datos de pago/transferencia van por _safe_append (nunca por el texto del LLM).
- Toda escritura es idempotente con context.idempotency_key.
- Montos altos escalan a humano (monto_alto_threshold del config).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import func, or_, select

from core.datos_cliente.evaluar import conocidos_canonicos
from core.datos_cliente.guardar import guardar as guardar_datos
from core.datos_cliente.legado import base_desde_lista, requeridos_efectivos
from core.datos_cliente.servicio import evaluar_accion
from core.db.models import Conversation, Customer
from core.db.session import get_owned, get_session
from core.kernel.oferta import solo_con_motor_activo
from core.leads import servicio as leads_core
from core.mcp.declarative import identidad_del_cliente
from core.mcp.types import BaseSkill, MCPTool, Referencia, RegistroCreado, ToolContext
from core.memory.facts import HechoInvalido, NamespaceNoConcedido
from core.memory.perfil import normalizar_clave
from core.shared import superficie
from core.shared.logger import get_logger
from core.shared.tenant import current_tenant_slug, get_current_tenant_id
from core.shared.test_mode import is_panel_test
from pack_commerce import sandbox as sandbox_prueba
from pack_commerce.compras import es_compra
from pack_commerce.datos import A_LEGADO, ACCION_POR_ENTREGA
from pack_commerce.estados_pedido import TIENDA, admite_confirmar
from pack_commerce.foto_pedido import descripcion_de_variante, texto_descripcion
from pack_commerce.fotos import url_foto, url_foto_para_canal
from pack_commerce.models import (
    CategoryComplement,
    Inventory,
    Order,
    OrderItem,
    OrderItemBatch,
    Product,
    ProductVariant,
    Promotion,
    PromotionRedemption,
    Quote,
    QuoteItem,
)
from pack_commerce.stock import asignar_numero, normalizar_prefijo
from pack_commerce.stock import descontar as stock_descontar
from pack_commerce.stock import (
    normalizar_prefijo as _normalizar_prefijo,  # noqa: F401 (compat: la importan tests)
)

CUSTOMER_SEGMENTS = ("nuevo", "ocasional", "frecuente", "fiel", "inactivo")

log = get_logger(__name__)

ORDER_STATUS_ACTIVE = ("abierto", "despachado")
# Una cotización "en curso": se puede confirmar o convertir en pedido (ADR-0130).
QUOTE_STATUS_VIGENTE = ("draft", "aceptada")

PAYMENT_METHODS = ("efectivo_contraentrega", "transferencia", "pago_en_linea")
DELIVERY_METHODS = ("domicilio", "recoger_en_tienda")
_ETIQUETA_ENTREGA = {"domicilio": "domicilio", "recoger_en_tienda": "recoger en tienda"}


def _etiqueta_metodo_entrega(metodo: str) -> str:
    return _ETIQUETA_ENTREGA.get(metodo, metodo)


async def _metodos_entrega(context: ToolContext) -> list[str]:
    """Métodos que ESTE agente puede ofrecer (HU-CRM-28). Sin ajuste del dueño: ambos."""
    from core.datos_cliente.ajustes import cargar_data_policy, metodos_entrega_de

    return metodos_entrega_de(await cargar_data_policy(context.agent_id))


# ------------------------------------------------------------------ helpers
# Palabras que no aportan a la búsqueda por tokens (evitan falsos positivos).
_SEARCH_STOPWORDS = frozenset(
    {
        "de", "la", "el", "los", "las", "un", "una", "unos", "unas", "y", "o", "u",
        "para", "por", "con", "del", "al", "que", "mi", "me", "the", "and", "for",
    }
)


def _float(value: Any) -> float:
    return float(value or 0)


def _monto_alto_threshold(config: Any) -> float:
    """Umbral de escalamiento por monto alto (HU-COM-02): `monto_alto_threshold` del negocio."""
    return getattr(config, "monto_alto_threshold", 1_000_000) or 1_000_000


def _money(value: Any, symbol: str = "$") -> str:
    return f"{symbol}{_float(value):,.0f}"


def _foto_del_unico(sku: str, query: str, matches: list[dict[str, Any]], fotos: dict[str, str]) -> str | None:
    """Foto que el core adjunta a la respuesta de `consultar_inventario` (HU-CRM-01).

    Regla de agent-sale (`extractSingleMatchImageUrl`): solo con un único resultado
    pedido por SKU, y además (D-SPEC-33-1) por el nombre exacto del producto. Una
    búsqueda por texto que devuelve uno solo es una exploración y no lleva foto.
    `fotos` es `{variant_id: image_url}`; solo se manda una URL https."""
    if len(matches) != 1:
        return None
    unico = matches[0]
    pedido_puntual = bool(sku) or (
        bool(query) and query.strip().casefold() == str(unico.get("name") or "").strip().casefold()
    )
    if not pedido_puntual:
        return None
    foto = (fotos.get(str(unico.get("variant_id"))) or "").strip()
    return foto if foto.lower().startswith("https://") else None


def _safe_format(template: str, default: str, **kwargs: Any) -> str:
    """`template.format(**kwargs)`: si la plantilla del negocio tiene una
    variable inexistente, devuelve `default` y avisa, sin que la tool falle
    (HU-ARCH-18: una plantilla mal editada no apaga el comercio)."""
    if not template:
        return default
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        log.warning("plantilla_mensaje_invalida", template=template[:80])
        return default


def _now() -> datetime:
    return datetime.now(UTC)


def _normalize_phone(phone: str) -> str:
    return re.sub(r"[^\d]", "", phone).lstrip("0")


def _parse_uuid(value: str) -> uuid.UUID | None:
    """Parsea un ID que el LLM pasó como argumento. `None` si no es un UUID válido.

    Encontrado en vivo (tenant yopoldo, 2026-09-11): el LLM inventó
    `variant_id="pollo_broaster"` en vez de usar el UUID real que
    `consultar_inventario` acababa de devolver. Sin validar esto ANTES de
    consultar, el string inválido llegaba directo a Postgres
    (`asyncpg.exceptions.DataError`), una excepción no manejada que el core
    interpreta como una falla real del plugin y lo desactiva -- GLOBALMENTE,
    para todos los tenants (`PluginRecord.status` no es por-tenant). Un
    argumento inválido de un LLM (que va a pasar periódicamente) no debería
    poder tumbar el pack entero: se valida acá y se devuelve un error que el
    LLM puede corregir en su propio turno, en vez de una excepción."""
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


async def _plugin_config(agent_id: Any = None) -> Any:  # type: ignore[no-untyped-def]
    """Config del plugin con fallback a None (robusto en pruebas/activación parcial).

    Con `agent_id` (SPEC-48, HU-COM-21), los campos de `config_agente` (formas de pago y
    cuentas) de ese agente pisan a los del negocio; el resto sigue siendo del negocio."""
    try:
        from core.plugin_manager import plugin_manager

        return await plugin_manager.load_config("pack_commerce", agent_id=agent_id)
    except Exception:
        return None


def _entregado_en(delivery_method: str, datos: dict[str, Any]) -> str:
    """Dónde se entrega, solo con lo que hay: un pedido para recoger no tiene dirección."""
    if delivery_method == "recoger_en_tienda":
        return _ETIQUETA_ENTREGA[delivery_method]
    return ", ".join(str(datos[k]) for k in ("address", "municipality", "city") if datos.get(k))


async def classify_customer(customer_id) -> str:  # type: ignore[no-untyped-def]
    """Clasifica al cliente en 5 segmentos según sus pedidos (ag-sale ADR-036).

    Derivado en tiempo real desde crm_orders; los umbrales vienen del config.
    """
    config = await _plugin_config()

    async with get_session() as session:
        rows = (
            await session.execute(
                select(Order.created_at)
                .where(
                    Order.customer_id == customer_id,
                    es_compra(),
                    Order.tenant_id == get_current_tenant_id(),
                    Order.deleted_at.is_(None),
                )
                .order_by(Order.created_at)
            )
        ).scalars().all()

    count = len(rows)
    if count == 0:
        return "nuevo"

    freq_min = getattr(config, "customer_frecuente_min_pedidos", 2) or 2
    fiel_min = getattr(config, "customer_fiel_min_pedidos", 5) or 5
    intervalo_max = getattr(config, "customer_frecuente_intervalo_max_dias", 45) or 45
    inactivo_dias = getattr(config, "customer_inactivo_dias_sin_comprar", 120) or 120

    segment = "ocasional"
    if count >= fiel_min:
        segment = "fiel"
    elif count >= freq_min:
        intervalos = [(rows[i] - rows[i - 1]).days for i in range(1, len(rows))]
        if intervalos and max(intervalos) <= intervalo_max:
            segment = "frecuente"

    dias_sin_comprar = (_now() - rows[-1]).days
    if dias_sin_comprar > inactivo_dias:
        segment = "inactivo"
    return segment


async def _active_customer_order(customer_id) -> Order | None:  # type: ignore[no-untyped-def]
    async with get_session() as session:
        result = await session.execute(
            select(Order)
            .where(
                Order.customer_id == customer_id,
                Order.status.in_(ORDER_STATUS_ACTIVE),
                Order.tenant_id == get_current_tenant_id(),
                Order.deleted_at.is_(None),
            )
            .order_by(Order.created_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()


async def _quote_del_cliente(session, quote_id, customer_id) -> Quote | None:  # type: ignore[no-untyped-def]
    """La cotización SOLO si es del cliente de la conversación (además del tenant).

    El `quote_id` lo pasa el LLM: sin el filtro de `customer_id`, un cliente que
    conozca el UUID de la cotización de OTRO cliente del mismo negocio podría
    confirmarla, cambiarle la promoción o convertirla en pedido (IDOR dentro del
    tenant, auditor-multitenant en HU-SUB-07). Ajena o inexistente devuelven lo
    mismo (`None`): no se revela que existe.
    """
    return (
        await session.execute(
            select(Quote).where(
                Quote.id == quote_id,
                Quote.customer_id == customer_id,
                Quote.tenant_id == get_current_tenant_id(),
                Quote.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


async def _cotizacion_vigente(session, conversation_id, customer_id) -> Quote | None:  # type: ignore[no-untyped-def]
    """La última cotización en curso de ESTA conversación y de ESTE cliente (ADR-0130).

    Los ids salen del `ToolContext`, nunca del LLM: no se puede llegar a la cotización
    de otro cliente ni a la de otra conversación del mismo cliente (un draft de hace
    días no es lo que el cliente está aceptando ahora)."""
    return (
        await session.execute(
            select(Quote)
            .where(
                Quote.tenant_id == get_current_tenant_id(),
                Quote.customer_id == customer_id,
                Quote.conversation_id == conversation_id,
                Quote.status.in_(QUOTE_STATUS_VIGENTE),
                Quote.deleted_at.is_(None),
            )
            .order_by(Quote.created_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _cotizacion_no_encontrada(
    context: ToolContext, sin_vigente: dict[str, Any], session=None  # type: ignore[no-untyped-def]
) -> dict[str, Any]:
    """Error de un `quote_id` que no existe (o no es del cliente). Si la conversación tiene
    una cotización en curso, el error trae su id y su total para que el modelo reintente
    con ella; nunca se usa en silencio, porque confirmar es aceptar un total concreto
    (incidente en test, tenant solvershub, 2026-10-10: el modelo pasó el SKU, el número
    de un pedido viejo y "Q-0001", y generó 6 cotizaciones sin cerrar el pedido)."""
    if session is None:
        async with get_session() as propia:
            vigente = await _cotizacion_vigente(propia, context.conversation_id, context.customer_id)
    else:
        vigente = await _cotizacion_vigente(session, context.conversation_id, context.customer_id)
    if vigente is None:
        return sin_vigente
    return {
        "error": "Cotización no encontrada.",
        "quote_id_vigente": str(vigente.id),
        "estado_vigente": vigente.status,
        "total_vigente": round(_float(vigente.total), 2),
        "hint": (
            "Esta conversación ya tiene una cotización en curso (quote_id_vigente). Si su "
            "total es el que el cliente aceptó, repetí la llamada con ese quote_id; no "
            "generes otra cotización."
        ),
    }


async def referencias_vigentes(conversation_id: uuid.UUID, customer_id: uuid.UUID) -> list[Referencia]:
    """Lo que el cliente está negociando en esta conversación, para el prompt (ADR-0130):
    la cotización en curso y el último pedido. Estado actual de las tablas, no texto.

    Entre la cotización vigente y el último pedido, el más nuevo es la compra en curso
    (una cotización vigente nunca tiene pedido: `crear_pedido` la pasa a `convertida`).
    - Cotización más nueva: va con `pedido=ninguno`, y el pedido sale como `pedido_anterior`.
    - Pedido más nuevo: la cotización vieja no se expone (invitaría a confirmar algo viejo).
    - Un pedido cerrado (cancelado, entregado, expirado) también es `pedido_anterior`.
    `pedido_anterior` no lleva el total: no se cita como el de la compra actual.

    Incidente (test, tenant solvershub, 2026-10-10): el pedido OC-0001 del Basic (pagado)
    salía como "pedido" junto a la cotización del Premium; el modelo los unió y dijo
    que "el pedido OC-0001 ya figura como pagado, así que no hace falta generar otro".
    """
    tenant_id = get_current_tenant_id()
    async with get_session() as session:
        conversacion = await session.get(Conversation, conversation_id)
        if is_panel_test(conversacion):
            return await _referencias_del_sandbox(conversation_id)
        # Donde no se cotiza por chat (la tienda), una cotización vieja no es la compra en curso (HU-TDA-12).
        quote = (
            None
            if superficie.cierra_accion("generar_cotizacion")
            else await _cotizacion_vigente(session, conversation_id, customer_id)
        )
        order = (
            await session.execute(
                select(Order)
                .where(
                    Order.tenant_id == tenant_id,
                    Order.customer_id == customer_id,
                    Order.conversation_id == conversation_id,
                    Order.deleted_at.is_(None),
                )
                # Uno de la tienda llega a la conversación cuando se vincula, no cuando se hizo.
                .order_by(func.coalesce(Order.linked_at, Order.created_at).desc())
                .limit(1)
            )
        ).scalar_one_or_none()
    if quote is not None and order is not None and (order.linked_at or order.created_at) >= quote.created_at:
        quote = None
    referencias: list[Referencia] = []
    if quote is not None:
        referencias.append(
            Referencia(
                tipo="cotizacion",
                datos=(
                    ("quote_id", quote.id),
                    ("estado", quote.status),
                    ("total", _float(quote.total)),
                    ("pedido", "ninguno"),
                ),
            )
        )
    if order is not None:
        en_curso = quote is None and order.status in ORDER_STATUS_ACTIVE
        referencias.append(
            Referencia(
                tipo="pedido" if en_curso else "pedido_anterior",
                datos=(
                    ("order_id", order.id),
                    ("numero", order.public_order_number),
                    ("estado", order.status),
                    ("estado_pago", order.payment_status),
                    ("total", _float(order.total) if en_curso else None),
                ),
            )
        )
    return referencias + await _referencia_de_formas() + await _referencia_de_entrega()


async def _referencia_de_formas() -> list[Referencia]:
    """Las formas de pago que el agente en foco puede ofrecer (SPEC-48, HU-COM-21): solo los ids
    y `si`/`no`, nunca cuentas ni instrucciones (invariante 7). Sale siempre: con la selección por defecto
    (el dueño no eligió) son los tipos activos y completos del negocio, los mismos con los que `crear_pedido`
    valida; así el agente sabe con qué cobra aunque no haya selección guardada. Se lee en vivo (no se congela
    con la release: agregar una cuenta o conectar Wompi no pide republicar). Sin agente en foco, nada."""
    from core.shared import release_vigente
    from pack_commerce.formas_de_pago import METODOS, metodos_ofrecidos

    agente = release_vigente.agente_del_turno()
    if agente is None:
        return []
    activos = set(await metodos_ofrecidos(agente.agent_id))
    return [Referencia(tipo="formas_de_pago", datos=tuple((m, "si" if m in activos else "no") for m in METODOS))]


async def _referencia_de_entrega() -> list[Referencia]:
    """Los métodos de entrega que el agente en foco puede ofrecer (HU-CRM-28): solo ids y `si`/`no`.
    Solo cuando el dueño apagó alguno: con los dos (el valor por defecto) el prompt queda como antes
    y las grabaciones de los journeys valen. Sin la línea, el agente prometía «recoger en tienda»
    apagado hasta que `crear_pedido` lo rechazaba. Sin agente en foco, nada."""
    from core.datos_cliente.ajustes import cargar_data_policy, metodos_entrega_de
    from core.shared import release_vigente

    agente = release_vigente.agente_del_turno()
    if agente is None:
        return []
    habilitados = metodos_entrega_de(await cargar_data_policy(agente.agent_id))
    if set(habilitados) >= set(DELIVERY_METHODS):
        return []
    return [
        Referencia(
            tipo="metodos_entrega",
            datos=tuple((m, "si" if m in habilitados else "no") for m in DELIVERY_METHODS),
        )
    ]


async def _referencias_del_sandbox(conversation_id: uuid.UUID) -> list[Referencia]:
    """Referencias ficticias de la prueba (HU-ARCH-14): cotización y pedido del sandbox."""
    from core.mcp.sandbox import SandboxPrueba

    sandbox = SandboxPrueba.de_contexto(conversation_id)
    cotizaciones = sorted(await sandbox.listar("quotes"), key=lambda q: str(q.get("creado") or ""))
    pedidos = sorted(await sandbox.listar("orders"), key=lambda p: str(p.get("creado") or ""))
    referencias: list[Referencia] = []
    cotizacion = next((q for q in reversed(cotizaciones) if q.get("status") != "convertida"), None)
    pedido = pedidos[-1] if pedidos else None
    if cotizacion is not None:
        referencias.append(
            Referencia(
                tipo="cotizacion",
                datos=(
                    ("quote_id", uuid.UUID(str(cotizacion["quote_id"]))),
                    ("estado", cotizacion.get("status", "draft")),
                    ("total", float(cotizacion.get("total") or 0)),
                    ("pedido", "ninguno"),
                ),
            )
        )
    if pedido is not None:
        en_curso = cotizacion is None and pedido.get("status") in ORDER_STATUS_ACTIVE
        referencias.append(
            Referencia(
                tipo="pedido" if en_curso else "pedido_anterior",
                datos=(
                    ("order_id", uuid.UUID(str(pedido["order_id"]))),
                    ("numero", pedido.get("public_order_number", "")),
                    ("estado", pedido.get("status", "abierto")),
                    ("estado_pago", pedido.get("payment_status", "pendiente")),
                    ("total", float(pedido.get("total") or 0) if en_curso else None),
                ),
            )
        )
    return referencias + await _referencia_de_formas() + await _referencia_de_entrega()


async def _order_del_cliente(session, order_id, customer_id) -> Order | None:  # type: ignore[no-untyped-def]
    """El pedido SOLO si es del cliente de la conversación (ver `_quote_del_cliente`)."""
    return (
        await session.execute(
            select(Order).where(
                Order.id == order_id,
                Order.customer_id == customer_id,
                Order.tenant_id == get_current_tenant_id(),
                Order.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()


_FORMAS_SIN_LINK = {"transferencia": "transferencia", "efectivo_contraentrega": "contraentrega"}


async def _otras_formas(agent_id: Any) -> str:
    """Las formas de pago que el agente ofrece además del pago en línea («transferencia o contraentrega»), o "" si no
    tiene otra. Va en los `hint` de un cobro en línea que no se puede hacer: nunca nombran una forma apagada."""
    from pack_commerce.formas_de_pago import metodos_ofrecidos

    activos = set(await metodos_ofrecidos(agent_id))
    return " o ".join(nombre for m, nombre in _FORMAS_SIN_LINK.items() if m in activos)


def _hint_otras_formas(otras: str) -> str:
    if otras:
        return f"Ofrecele {otras}."
    return "El negocio no tiene otra forma de pago activa: decíselo y ofrecele hablar con una persona del equipo."


def _rechazo_del_link(
    code: str | None, public_order_number: str, otras: str = "transferencia o contraentrega"
) -> dict[str, Any]:
    """Resultado de `confirmar_pago_pedido` cuando la capacidad rechaza el link.

    Antes todo rechazo salía como `monto_bajo_minimo`: un pedido ya pagado o con un pago en
    revisión se ofrecía por transferencia. Los casos que necesitan a una persona escalan
    con `escalate` (el core lo hace, no el modelo). `otras`: las formas que sí ofrece el agente (`_otras_formas`).
    """
    from core.payments import (
        EN_REVISION,
        MONTO_BAJO_MINIMO,
        MONTO_NO_COINCIDE,
        SIN_PASARELA,
        YA_PAGADO,
    )

    if code == MONTO_BAJO_MINIMO:
        return {
            "error": "monto_bajo_minimo",
            "detail": "El total es menor al mínimo de la pasarela en línea.",
            "hint": _hint_otras_formas(otras),
        }
    if code == SIN_PASARELA:
        return {
            "error": "El pago en línea no está disponible para este negocio.",
            "hint": _hint_otras_formas(otras),
        }
    if code == YA_PAGADO:
        # La pasarela ya aprobó el pago y el pedido todavía no lo refleja (el evento se
        # procesa aparte): no hay que cobrar de nuevo.
        return {
            "error": "ya_pagado",
            "public_order_number": public_order_number,
            "detail": "La pasarela ya registró un pago aprobado de este pedido.",
            "hint": "No le mandes otro link ni le pidas que pague de nuevo.",
        }
    if code == EN_REVISION:
        return {
            "error": "pago_en_revision",
            "public_order_number": public_order_number,
            "detail": "Hay un pago de este pedido en revisión manual (llegó por otro monto).",
            "escalate": True,
        }
    if code == MONTO_NO_COINCIDE:
        return {
            "error": "cobro_previo_por_otro_monto",
            "public_order_number": public_order_number,
            "detail": "El pedido tiene un link de pago vigente por otro monto.",
            "escalate": True,
        }
    # `no_disponible` o una capacidad que no dice el motivo.
    return {
        "error": "pago_en_linea_no_disponible",
        "detail": "La pasarela no pudo generar el link de pago ahora.",
        "hint": f"Ofrecele reintentar en un momento, o {otras}." if otras else "Ofrecele reintentar en un momento.",
    }


def _sin_cotizacion_vigente() -> dict[str, Any]:
    """Error cuando no hay una cotización en curso a la cual apuntar. Ajena o inexistente responden igual (ver `_quote_del_cliente`). Entre turnos el modelo solo
    ve texto y pierde el `quote_id`: en test (2026-10-10) inventó `confirmar_cotizacion("Q-0001")`
    después de que la clienta aceptó. El `hint` le dice cómo recuperarlo en el mismo turno."""
    return {
        "error": "Cotización no encontrada.",
        "hint": (
            "El quote_id es el id que devuelve generar_cotizacion; no lo inventes. Si no lo tienes "
            "en este turno, genera la cotización otra vez con los mismos productos."
        ),
    }


_ESTADO_DE_PAGO_VISIBLE = {
    "pagado": "pagado",
    "en_revision": "en revisión",
    "rechazado": "pago rechazado",
    "devuelto": "pago devuelto",
}

# Un pedido de la tienda se arma y se paga en su página, y vence solo (ADR-0235 §8 y §10).
_DE_LA_TIENDA = {
    "error": "Este pedido se hizo en la tienda virtual: se paga y se cambia allí.",
    "hint": "Dile al cliente que abra la página de su pedido. Si ya venció, que haga otro en la tienda.",
}
_PAGO_SIN_COBRO = {
    "en_revision": {
        "error": "pago_en_revision",
        "detail": "El negocio está revisando un pago de este pedido.",
        "hint": "Dile que una persona del negocio le confirma. No le mandes otro link ni le pidas que pague de nuevo.",
    },
    "devuelto": {
        "error": "pago_devuelto",
        "detail": "El pago de este pedido se devolvió y el pedido quedó cerrado.",
        "hint": "Si todavía quiere comprar, ofrécele hacer un pedido nuevo.",
    },
}


async def _transfer_safe_append(agent_id: Any = None) -> str:
    """Arma el bloque de datos de transferencia (nunca lo escribe el LLM). Con `agent_id`, las
    cuentas propias del agente pisan a las del negocio (SPEC-48, HU-COM-21)."""
    from core.payments.transferencia import formatear_cuentas
    from pack_commerce.formas_de_pago import cuentas_del_agente

    # Las cuentas de los tipos de transferencia que el agente ofrece.
    return formatear_cuentas(await cuentas_del_agente(agent_id))


# Línea que acompaña a los datos cuando la cuenta tiene QR pero el canal no puede llevar imágenes (chat web, correo).
_AVISO_QR_SIN_IMAGEN = "También tengo un código QR para pagar; pídelo por WhatsApp."


async def _qr_de_transferencia(agent_id: Any, channel: str | None) -> tuple[str | None, bool]:
    """`(url, hay_qr)` del QR de la cuenta de transferencia que ofrece el agente.

    `url` es una URL firmada con vida de canal (60 min, para que Meta la descargue) y solo viene si hay QR, el archivo
    existe en la carpeta de ESTE negocio y el canal envía imágenes. `hay_qr` dice que el negocio tiene uno aunque no se
    pueda adjuntar (para avisarlo en el texto). Nunca rompe el pedido: cualquier fallo se trata como sin QR."""
    try:
        from core import almacenamiento
        from core.gateway.channels.capacidades import soporta_imagenes
        from core.payments.tipos import qr_key_valida
        from pack_commerce.formas_de_pago import qr_del_agente

        key = await qr_del_agente(agent_id)
        slug = await current_tenant_slug()
        if key is None or not slug or not qr_key_valida(key, slug):
            return None, False
        carpeta = almacenamiento.carpeta_de("qr_pago", slug)
        if almacenamiento.abrir(key, dentro_de=carpeta) is None:
            return None, False
        if not soporta_imagenes(channel):
            return None, True
        return almacenamiento.url(key, almacenamiento.URL_TTL_CANAL), True
    except Exception:
        log.warning("qr_transferencia_fallo", exc_info=True)
        return None, False


async def _get_variant_with_stock(variant_id_or_sku) -> dict[str, Any] | None:  # type: ignore[no-untyped-def]
    """Busca una variante por `id` real o, si no es un UUID, por `sku` exacto.

    El cliente suele referirse a un producto por su SKU ("A-001"), no por el
    UUID interno -- exigirle al LLM que siempre tenga el UUID a mano (vía
    `consultar_inventario` primero) lo empuja a consultar inventario incluso
    cuando el cliente ya fue explícito, así que las tools que llaman a esta
    función aceptan cualquiera de los dos.
    """
    value = str(variant_id_or_sku or "").strip()
    if not value:
        return None
    tenant_id = get_current_tenant_id()
    parsed = _parse_uuid(value)
    condition = ProductVariant.id == parsed if parsed is not None else ProductVariant.sku == value
    async with get_session() as session:
        result = await session.execute(
            select(ProductVariant, Product, Inventory)
            .join(Product, Product.id == ProductVariant.product_id)
            .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
            .where(
                condition,
                ProductVariant.tenant_id == tenant_id,
                Product.deleted_at.is_(None),
            )
        )
        row = result.first()
    if row is None:
        return None
    variant, product, inventory = row
    return {
        "variant": variant,
        "product": product,
        "stock": inventory.stock_quantity if inventory else 0,
        "price": _float(variant.price),
    }


async def _opciones_del_producto(ref: str) -> list[dict[str, Any]]:
    """Las variantes a la venta del producto con ese id o nombre exacto: el modelo nombró el producto y no la opción."""
    parsed = _parse_uuid(ref)
    condicion = Product.id == parsed if parsed is not None else func.lower(Product.name) == ref.lower()
    async with get_session() as session:
        variantes = await session.scalars(
            select(ProductVariant)
            .join(Product, Product.id == ProductVariant.product_id)
            .where(
                condicion,
                Product.tenant_id == get_current_tenant_id(),
                Product.deleted_at.is_(None),
                ProductVariant.tenant_id == get_current_tenant_id(),
                ProductVariant.active.is_(True),
            )
            .order_by(ProductVariant.sku)
            .limit(20)
        )
        return [{"variant_id": str(v.id), "sku": v.sku, "opcion": v.attributes or {}} for v in variantes]


# Métodos de pago que se confirman después (comprobante manual o webhook de pack-payments).
METODOS_DIFERIDOS = ("transferencia", "pago_en_linea")
CONTRA_ENTREGA = "efectivo_contraentrega"


def _estado_pago_inicial(payment_method: str) -> str:
    """Estado de pago con el que nace un pedido: `pendiente` si se confirma después o si se paga al recibir
    (la contraentrega pasa a `pagado` cuando el pedido se marca entregado, `_emitir_pedido_entregado`)."""
    return "pendiente" if payment_method in (*METODOS_DIFERIDOS, CONTRA_ENTREGA) else "pagado"


async def _motor_activo_seguro() -> bool:
    from core.kernel.oferta import motor_activo

    return await motor_activo() is True




def _campos_requeridos(config, delivery_method: str) -> list[str]:
    """Campos que exige el checkout según el tipo de entrega (D-SPEC-09-2).

    El retiro en tienda usa la lista `recoger_en_tienda`; el resto, la de `domicilio`.
    """
    campos = getattr(config, "checkout_fields", None) or {}
    if delivery_method in campos:
        return list(campos[delivery_method])
    return list(campos.get("domicilio", ["full_name", "id_document", "address", "municipality", "city"]))


async def requeridos_del_pedido(config: Any, delivery_method: str, agent_id: uuid.UUID | None) -> list[str]:
    """Lo que exige `crear_pedido` para esta entrega, con la política de datos del agente (HU-CRM-13): el ajuste del
    dueño sube o baja campos de la lista de fábrica; sin ajustes la lista sale igual que entró."""
    campos = _campos_requeridos(config, delivery_method)
    try:
        return await requeridos_efectivos(_accion_de_datos(delivery_method), campos, A_LEGADO, agent_id=agent_id)
    except Exception:
        log.warning("ventas_politica_datos_no_aplicada", exc_info=True)
        return campos


# A dónde se entrega ESTE pedido lo dice el cliente cada vez: la ciudad guardada puede ser de otra dirección.
_DEL_PEDIDO = frozenset({"address", "municipio"})


async def datos_conocidos(context: ToolContext) -> dict[str, Any]:
    """Lo que ya se sabe de quien pide, con claves canónicas: su perfil y el teléfono que verificó el canal."""
    async with get_session() as session:
        cliente = await get_owned(session, Customer, context.customer_id)
    if cliente is None:
        return {}
    verificado = identidad_del_cliente(cliente, context.conversation_id).get("customer_phone")
    # `contact_phone` de un id `@lid` viejo no es un teléfono (HU-CONN-34), y `cliente.name` puede ser el apodo del canal:
    # el nombre solo vale si el cliente lo dio.
    guardado = None if str(cliente.external_id or "").endswith("@lid") else cliente.contact_phone
    crudos = {**(cliente.attributes or {}), "phone": verificado or guardado}
    return {k: v for k, v in conocidos_canonicos(crudos).items() if k not in _DEL_PEDIDO}


async def _completar_checkout(
    requeridos: list[str], customer_data: dict[str, Any], context: ToolContext
) -> dict[str, Any]:
    """`customer_data` con lo obligatorio que el modelo no mandó y el servidor ya sabe: el mismo dato con otro nombre
    (`city` y `municipality`) o el perfil. Así no se le vuelve a pedir al cliente después de confirmar."""
    if _validar_checkout(requeridos, customer_data)[0]:
        return customer_data
    conocidos = {**await datos_conocidos(context), **conocidos_canonicos(customer_data)}
    faltan = _validar_checkout(requeridos, customer_data)[1]
    return {**customer_data, **{f: conocidos[c] for f in faltan if (c := normalizar_clave(f)) in conocidos}}


def _accion_de_datos(delivery_method: str) -> str:
    """Acción de la política de datos que corresponde a este pedido (misma regla que `_campos_requeridos`)."""
    return ACCION_POR_ENTREGA.get(delivery_method, ACCION_POR_ENTREGA["domicilio"])


async def _guardar_en_perfil(
    context: ToolContext,
    valores: dict[str, Any],
    *,
    accion: str | None = None,
    operativos: tuple[str, ...] = (),
) -> None:
    """Copia datos del cliente a su perfil por la puerta de los agentes (ADR-0179 §10), con los
    `writeNamespaces` del agente (ADR-0114 §3). El registro del pack (lead, pedido) ya quedó guardado:
    si el agente no tiene `perfil` concedido o el dato no se admite, solo se omite la copia."""
    valores = {k: v for k, v in valores.items() if v is not None and str(v).strip()}
    if not valores:
        return
    try:
        await guardar_datos(
            context.customer_id,
            valores,
            accion=accion,
            operativos=operativos,
            source="tool",
            concedidos=context.write_namespaces,
            agent_id=context.agent_id,
        )
    except NamespaceNoConcedido:
        log.info("ventas_perfil_no_concedido", n=len(valores))
    except HechoInvalido:
        log.warning("ventas_perfil_dato_no_admitido", claves=sorted(valores))
    except Exception:
        # El lead o el pedido ya quedó guardado y es la fuente: una falla de la copia no lo deshace.
        log.warning("ventas_perfil_no_guardado", exc_info=True)


async def _sobre_faltan_datos(
    accion: str,
    customer_data: dict[str, Any],
    requeridos_del_modulo: list[str],
    agent_id: uuid.UUID | None = None,
) -> dict[str, Any] | None:
    """Sobre unificado `faltan_datos` (aditivo: no sustituye `missing_fields`). Nunca rompe la tool."""
    try:
        evaluacion = await evaluar_accion(
            accion, customer_data, base=base_desde_lista(requeridos_del_modulo), agent_id=agent_id
        )
    except Exception:
        log.warning("ventas_sobre_faltan_datos_fallo", exc_info=True)
        return None
    return evaluacion.como_sobre() if evaluacion is not None else None


def _validar_checkout(campos_requeridos: list[str], data: dict[str, Any]) -> tuple[bool, list[str]]:
    missing = [f for f in campos_requeridos if not str(data.get(f, "")).strip()]
    return (not missing, missing)


# ------------------------------------------------------------------ texto
_ESPACIOS = re.compile(r"\s+")


async def _avisar_pedido_nuevo(session, order) -> None:  # type: ignore[no-untyped-def]
    """Centro de notificaciones (ADR-0167): pedido nuevo, en la transacción que lo crea."""
    from core.notifications.service import notify
    from core.notifications.spec import NotificationSpec

    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        return
    titulo, cuerpo = "Pedido nuevo", f"El asistente tomó el pedido {order.public_order_number}."
    if order.origin == TIENDA:
        titulo, cuerpo = "Pedido nuevo en tu tienda", f"Un comprador hizo el pedido {order.public_order_number} en tu tienda web."
        if admite_confirmar(order):
            cuerpo += " Confírmalo o recházalo antes de 24 horas: si no, vence."
        elif order.payment_method == "pago_en_linea":
            cuerpo += " Falta que lo pague en línea: no lo despaches todavía. Si no paga a tiempo, vence solo."
        elif order.payment_method == "transferencia":
            cuerpo += " Falta que transfiera: no lo despaches todavía. Tu agente le recibe el comprobante por WhatsApp."
    await notify(
        session,
        tenant_id,
        NotificationSpec(
            event_key="commerce.pedido_nuevo",
            category="ventas",
            severity="success",
            title=titulo,
            body=cuerpo,
            dedupe_key=f"pedido_nuevo:{order.id}",
            section="pack_commerce",
            data={"kind": "pedido_nuevo", "order_id": str(order.id)},
            target={"entity": "pedido", "id": str(order.id), "section": "pack_commerce"},
        ),
    )


# ------------------------------------------------------------------ CATÁLOGO
class CatalogSkill(BaseSkill):
    name = "catalog_skill"
    description = "Catálogo, precios y disponibilidad de productos (el menú del negocio)"
    keywords: list[str] = []  # noqa: RUF012  (siempre activa)

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name="consultar_inventario",
                description=(
                    "Consulta precios y disponibilidad reales de los productos del menú. "
                    "Acepta búsqueda libre: pasá solo la palabra clave (ej: 'pizza', no 'pizza grande'). "
                    "Úsala SIEMPRE antes de afirmar cualquier precio, stock o disponibilidad. "
                    "Si devuelve `recommendations` en vez de `matches`, es que no encontró el "
                    "producto: decíselo al cliente y ofrecele esas opciones. Nunca inventes precios."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "query": {"type": "string", "description": "Búsqueda libre, ej: 'hamburguesa'"},
                        "sku": {"type": "string", "description": "Código exacto del producto"},
                    },
                },
                handler=self.consultar_inventario,
                solo_lectura=True,
                side_effect="read",
                always_available=True,
            ),
            MCPTool(
                name="recomendar_producto",
                description=(
                    "Sugiere productos complementarios o relacionados (venta cruzada), "
                    "ej. un complemento para el producto que eligió. Úsala después de que el cliente "
                    "muestre interés en un producto concreto."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "product_id": {"type": "string", "description": "ID del producto de referencia"},
                        "context": {"type": "string", "description": "Contexto de la preferencia del cliente"},
                    },
                },
                handler=self.recomendar_producto,
                solo_lectura=True,
                side_effect="read",
            ),
        ]

    # ------------------------------------------------------------ handlers
    async def consultar_inventario(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        query = str(arguments.get("query", "")).strip()
        sku = str(arguments.get("sku", "")).strip()

        # Búsqueda por lenguaje natural: se tokeniza la frase y se matchea CUALQUIER
        # token contra nombre, descripción o SKU. Así "pizza grande" encuentra el
        # producto "Grande" (antes `%pizza grande%` no matcheaba nada).
        tokens = [
            token
            for token in re.split(r"[\s,]+", query.lower())
            if len(token) >= 3 and token not in _SEARCH_STOPWORDS
        ]

        slug = await current_tenant_slug()

        def _match(variant: ProductVariant, product: Product, inventory: Inventory | None) -> dict[str, Any]:
            match = {
                "product_id": str(product.id),
                "variant_id": str(variant.id),
                "sku": variant.sku,
                "name": product.name,
                "attributes": variant.attributes or {},
                "price": _float(variant.price),
                "price_label": _money(variant.price),
                "disponible": bool(inventory and inventory.stock_quantity > 0),
                "stock": inventory.stock_quantity if inventory else 0,
                "description": product.description or "",
            }
            # `tiene_foto` solo cuando hay foto: sin ella, el resultado queda igual que antes de
            # HU-CRM-01 (las grabaciones de los journeys en replay lo comparan). Mismo criterio que
            # `_foto_del_unico`: una URL http vieja no cuenta.
            if (url_foto(product, slug) or "").strip().lower().startswith("https://"):
                match["tiene_foto"] = True
            return match

        async with get_session() as session:
            stmt = (
                select(ProductVariant, Product, Inventory)
                .join(Product, Product.id == ProductVariant.product_id)
                .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
                .where(
                    ProductVariant.active.is_(True),
                    ProductVariant.tenant_id == get_current_tenant_id(),
                    # La foto sale del producto: filtro explícito además de RLS (HU-CRM-01).
                    Product.tenant_id == get_current_tenant_id(),
                    Product.deleted_at.is_(None),
                )
            )
            if sku:
                stmt = stmt.where(ProductVariant.sku == sku)
            elif tokens:
                conditions = []
                for token in tokens:
                    like = f"%{token}%"
                    conditions.extend(
                        (
                            Product.name.ilike(like),
                            Product.description.ilike(like),
                            ProductVariant.sku.ilike(like),
                        )
                    )
                stmt = stmt.where(or_(*conditions))
            stmt = stmt.order_by(Product.name).limit(15)
            rows = (await session.execute(stmt)).all()
            matches = [_match(variant, product, inventory) for variant, product, inventory in rows]

            if matches:
                resultado: dict[str, Any] = {"matches": matches}
                # Solo un resultado único lleva foto: en una lista no se busca la copia de cada una.
                unico = rows if len(rows) == 1 else []
                fotos = {str(variant.id): (url_foto_para_canal(product, slug) or "") for variant, product, _ in unico}
                foto = _foto_del_unico(sku, query, matches, fotos)
                if foto:
                    # El core la adjunta a la última burbuja (safe_renderer); el LLM no la ve.
                    resultado["_image_url"] = foto
                return resultado

            if not query and not sku:
                return {
                    "matches": [],
                    "message": "No hay productos cargados en el catálogo.",
                }

            # Fallback: no se encontró el pedido, pero se ofrecen los top disponibles
            # para no dejar la conversación en "no existe".
            fallback_stmt = (
                select(ProductVariant, Product, Inventory)
                .join(Product, Product.id == ProductVariant.product_id)
                .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
                .where(
                    ProductVariant.active.is_(True),
                    ProductVariant.tenant_id == get_current_tenant_id(),
                    Product.deleted_at.is_(None),
                    Inventory.stock_quantity > 0,
                )
                .order_by(Product.name)
                .limit(5)
            )
            fallback_rows = (await session.execute(fallback_stmt)).all()
            return {
                "matches": [],
                "message": (
                    "No encontré un producto para esa búsqueda. Decíselo al cliente y "
                    "ofrecele estas opciones disponibles, preguntando cuál le interesa."
                ),
                "recommendations": [
                    _match(variant, product, inventory)
                    for variant, product, inventory in fallback_rows
                ],
            }

    async def recomendar_producto(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        product_id = str(arguments.get("product_id", "")).strip()
        async with get_session() as session:
            product = None
            if product_id and _parse_uuid(product_id) is not None:
                product = await get_owned(session, Product, product_id, get_current_tenant_id())
            if product is None or product.category_id is None:
                return {"recommendations": []}

            complements = (
                await session.execute(
                    select(CategoryComplement.complementary_category_id).where(
                        CategoryComplement.category_id == product.category_id,
                        CategoryComplement.tenant_id == get_current_tenant_id(),
                    )
                )
            ).scalars().all()

            if not complements:
                return {"recommendations": []}

            rows = (
                await session.execute(
                    select(ProductVariant, Product, Inventory)
                    .join(Product, Product.id == ProductVariant.product_id)
                    .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
                    .where(
                        Product.category_id.in_(complements),
                        Product.id != product.id,
                        ProductVariant.active.is_(True),
                        Inventory.stock_quantity > 0,
                        ProductVariant.tenant_id == get_current_tenant_id(),
                        Product.deleted_at.is_(None),
                    )
                    .order_by(Product.name)
                    .limit(5)
                )
            ).all()

        recommendations = [
            {
                "product_id": str(p.id),
                "variant_id": str(v.id),
                "name": p.name,
                "price": _float(v.price),
                "price_label": _money(v.price),
                "reason": "combina bien con lo que estás pidiendo",
            }
            for v, p, inv in rows
        ]
        return {"recommendations": recommendations}


# ------------------------------------------------------------------ VENTAS
class OrderSkill(BaseSkill):
    name = "order_skill"
    description = "Cotización, promociones, pedidos y consulta de estado de compra"
    keywords: list[str] = [  # noqa: RUF012
        "pedir", "pedido", "comprar", "cotizar", "cotización", "cotizacion",
        "domicilio", "entrega", "llevar", "encargar", "orden", "quitar", "agregar",
        "estado de mi pedido", "dónde va", "cuánto vale", "cuánto cuesta", "cuánto es",
        "menú", "menu", "carta", "deseo", "quiero", "me gustaría",
    ]

    def get_tools(self) -> list[MCPTool]:
        return [
            MCPTool(
                name="proponer_carrito",
                description=(
                    "Muestra al cliente una tarjeta con los productos elegidos y el botón «Agregar al carrito». "
                    "Úsala cuando ya sepas qué quiere y cuántas unidades, con todo de una vez. "
                    "No agrega nada ni crea un pedido: lo hace el cliente."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "minItems": 1,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "variant_id": {"type": "string", "description": "ID de la variante, o su SKU exacto"},
                                    "quantity": {"type": "integer", "minimum": 1},
                                },
                                "required": ["variant_id", "quantity"],
                            },
                        },
                    },
                    "required": ["items"],
                },
                handler=self.proponer_carrito,
                side_effects=True,
                simular=sandbox_prueba.simular_proponer_carrito,
                side_effect="write",
                always_available=True,
                solo_en_superficie="tienda",
                concedida_por="crear_pedido",
            ),
            MCPTool(
                name="generar_cotizacion",
                description=(
                    "Crea una cotización con los productos y cantidades que el cliente pidió. "
                    "Vuelve a validar precio y stock reales (nunca confíes en lo que dice el LLM). "
                    "Úsala cuando el cliente confirme qué quiere, aunque sea un menú completo. "
                    "Si el cliente ya te dio un SKU (ej. \"A-001\") no hace falta llamar "
                    "consultar_inventario antes: pasá el SKU directo en variant_id."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "description": "Lista de {variant_id, quantity}",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "variant_id": {
                                        "type": "string",
                                        "description": "ID real de la variante, o su SKU si eso es lo que te dio el cliente",
                                    },
                                    "quantity": {"type": "integer"},
                                },
                                "required": ["variant_id", "quantity"],
                            },
                        },
                    },
                    "required": ["items"],
                },
                handler=self.generar_cotizacion,
                side_effects=True,
                simular=sandbox_prueba.simular_generar_cotizacion,
                side_effect="write",
            ),
            MCPTool(
                name="aplicar_promocion",
                description=(
                    "Evalúa las promociones activas contra una cotización y aplica automáticamente "
                    "la de mayor beneficio para el cliente (nunca se combinan promociones). "
                    "Úsala apenas se genera una cotización y cuando el cliente pregunte por descuentos."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "quote_id": {"type": "string", "description": "ID de la cotización"},
                    },
                    "required": ["quote_id"],
                },
                handler=self.aplicar_promocion,
                side_effects=True,
                simular=sandbox_prueba.simular_aplicar_promocion,
                side_effect="write",
            ),
            MCPTool(
                name="confirmar_cotizacion",
                description=(
                    "Marca una cotización como aceptada por el cliente. Llamala al mostrarle el total "
                    "final (con la promoción aplicada si corresponde): la primera llamada no la "
                    "acepta, deja la pregunta pendiente. Cuando el cliente diga que sí "
                    "explícitamente, llamala otra vez con el mismo quote_id. Es el paso OBLIGATORIO "
                    "antes de crear_pedido -- esa tool falla si la cotización no pasó por acá."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "quote_id": {"type": "string", "description": "ID de la cotización"},
                    },
                    "required": ["quote_id"],
                },
                handler=self.confirmar_cotizacion,
                side_effects=True,
                simular=sandbox_prueba.simular_confirmar_cotizacion,
                sensible=True,
                side_effect="irreversible",
            ),
            MCPTool(
                name="crear_pedido",
                description=(
                    "Convierte una cotización aceptada por el cliente en un pedido confirmado. "
                    "Úsala SOLO después de haber llamado confirmar_cotizacion en esta conversación "
                    "y de que el cliente haya acordado método de pago y de entrega."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "quote_id": {"type": "string"},
                        "payment_method": {
                            "type": "string",
                            "enum": ["efectivo_contraentrega", "transferencia", "pago_en_linea"],
                            "description": (
                                "'pago_en_linea' SOLO si el pack de pagos está activo para este "
                                "tenant -- llamá luego confirmar_pago_pedido con el id del pedido."
                            ),
                        },
                        "delivery_method": {
                            "type": "string",
                            "enum": ["domicilio", "recoger_en_tienda"],
                            "description": "Cómo recibe el pedido.",
                        },
                        "customer_data": {
                            "type": "object",
                            "description": (
                                "Datos de quien recibe el pedido. Los campos obligatorios dependen "
                                "del tipo de pedido (la tool responde faltan_datos_cliente con la "
                                "lista exacta): domicilio pide dirección, retiro en tienda no."
                            ),
                            "properties": {
                                "full_name": {"type": "string"},
                                "id_document": {"type": "string"},
                                "address": {"type": "string"},
                                "municipality": {"type": "string"},
                                "city": {"type": "string"},
                                "phone": {"type": "string"},
                                "email": {"type": "string"},
                            },
                        },
                        "guardar_datos_cliente": {
                            "type": "boolean",
                            "description": (
                                "True SOLO si el cliente aceptó guardar sus datos para la próxima "
                                "compra (Ley 1581). False (default) = no se guarda nada en su perfil."
                            ),
                        },
                    },
                    "required": ["quote_id", "payment_method", "customer_data"],
                },
                handler=self.crear_pedido,
                side_effects=True,
                simular=sandbox_prueba.simular_crear_pedido,
                # HU-AOS-47: procedencia del pedido (`duplicate` es el de la misma cotización).
                crea_registro=RegistroCreado(
                    kind="pedido",
                    id_key="order_id",
                    label_key="public_order_number",
                    es_nuevo=lambda r: r.get("status") == "confirmed",
                ),
                side_effect="write",
            ),
            MCPTool(
                name="agregar_item_pedido",
                description=(
                    "Suma productos a un pedido ya confirmado en la misma conversación, "
                    "mientras siga abierto (aún no entregado). No crea pedido ni cotización nueva. "
                    "Si el cliente ya te dio un SKU (ej. \"A-001\") no hace falta llamar "
                    "consultar_inventario antes: pasá el SKU directo en variant_id."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "variant_id": {
                                        "type": "string",
                                        "description": "ID real de la variante, o su SKU si eso es lo que te dio el cliente",
                                    },
                                    "quantity": {"type": "integer"},
                                },
                                "required": ["variant_id", "quantity"],
                            },
                        },
                    },
                    "required": ["order_id", "items"],
                },
                handler=self.agregar_item_pedido,
                side_effects=True,
                simular=sandbox_prueba.simular_agregar_item_pedido,
                side_effect="write",
            ),
            MCPTool(
                name="consultar_estado_pedido",
                description=(
                    "Responde el estado real de un pedido a partir de su número público (ej. 'OC-0001'). "
                    "Úsala cuando el cliente pregunte cómo va su pedido. Nunca inventes el estado."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "public_order_number": {"type": "string", "description": "Número del pedido, ej. OC-0001"},
                    },
                    "required": ["public_order_number"],
                },
                handler=self.consultar_estado_pedido,
                solo_lectura=True,
                simular=sandbox_prueba.simular_consultar_estado_pedido,
                side_effect="read",
            ),
            MCPTool(
                name="confirmar_pago_pedido",
                description=(
                    "Genera (o reutiliza) el link de pago en línea del pedido, con el total exacto "
                    "calculado por el sistema. Úsala SOLO cuando el cliente eligió pagar en línea. "
                    "Nunca pasás el monto: la tool lo toma del pedido y lo regenera si el cliente "
                    "agregó productos. Si el total es menor al mínimo de la pasarela, devuelve un "
                    "error de negocio: ofrecé transferencia o contraentrega en vez de reintentar."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "order_id": {
                            "type": "string",
                            "description": "ID del pedido creado por crear_pedido",
                        },
                    },
                    "required": ["order_id"],
                },
                handler=self.confirmar_pago_pedido,
                side_effects=True,
                simular=sandbox_prueba.simular_confirmar_pago_pedido,
                side_effect="write",
            ),
            # Solo la ofrece el motor de procedimientos, en la etapa `esperar_pago` de
            # `tomar_pedido` (HU-AOS-07, cierre por pago): ninguna sección de
            # flow.json la nombra y su predicado la apaga fuera de un turno con negocio.
            MCPTool(
                name="verificar_pago_pedido",
                description=(
                    "Verifica si el pago en línea del pedido ya se confirmó. Úsala cuando el "
                    "cliente diga que ya pagó o pregunte por su pago. Nunca des un pago por "
                    "confirmado sin esta respuesta."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string", "description": "ID del pedido creado por crear_pedido"},
                    },
                    "required": ["order_id"],
                },
                handler=self.verificar_pago_pedido,
                solo_lectura=True,
                simular=sandbox_prueba.simular_verificar_pago_pedido,
                connection_predicate=solo_con_motor_activo(),
                side_effect="read",
            ),
            # SPEC-48, HU-COM-24: solo la ofrece el motor, en `pack_commerce.comprobar_transferencia`.
            MCPTool(
                name="comprobar_comprobante",
                description=(
                    "Revisa la última foto de comprobante que mandó el cliente contra su pedido por "
                    "transferencia. Úsala cuando el cliente mande el comprobante o diga que ya transfirió. "
                    "Nunca digas que el pago quedó confirmado sin esta respuesta."
                ),
                parameters={
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string", "description": "ID del pedido del cliente"},
                        "nota": {"type": "string", "description": "Lo que dijo el cliente del pago, si dijo algo", "maxLength": 300},
                    },
                    "required": ["order_id"],
                },
                handler=self.comprobar_comprobante,
                # Lo que se leyó de la foto no se copia a la auditoría: ya está en el comprobante.
                resumen_de_auditoria=lambda r: {k: v for k, v in r.items() if k != "_safe_append"},
                side_effects=True,
                simular=sandbox_prueba.simular_comprobar_comprobante,
                connection_predicate=solo_con_motor_activo(),
                side_effect="write",
            ),
            # ADR-0235 §2, HU-TDA-15: solo la ofrece el motor, en `pack_commerce.comprobar_transferencia`.
            MCPTool(
                name="vincular_pedido_de_tienda",
                description=(
                    "Une a esta conversación el pedido que el cliente hizo en la tienda virtual, para pagarlo por "
                    "transferencia. Úsala cuando su mensaje traiga un código que empieza por PAGO-. El sistema lee el "
                    "código del mensaje: no lo escribas."
                ),
                parameters={"type": "object", "properties": {}},
                handler=self.vincular_pedido_de_tienda,
                resumen_de_auditoria=lambda r: {k: v for k, v in r.items() if k not in ("_safe_append", "_image_url")},
                side_effects=True,
                simular=sandbox_prueba.simular_vincular_pedido_de_tienda,
                connection_predicate=solo_con_motor_activo(),
                side_effect="write",
            ),
        ]

    # ------------------------------------------------------------ handlers
    async def proponer_carrito(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """Envía la tarjeta «Agregar al carrito» (HU-TDA-12). El modelo solo elige variantes y cantidades."""
        from core.gateway.sender import enviar_interactivo_una_vez
        from pack_commerce.tienda import checkout
        from pack_commerce.tienda import superficie as de_tienda

        items = arguments.get("items")
        if not isinstance(items, list) or not items:
            return {"error": "sin_productos", "mensaje": "Falta decir qué productos y cuántas unidades."}
        cantidades: dict[uuid.UUID, int] = {}
        for item in items:
            ref = str(item.get("variant_id") or "").strip() if isinstance(item, dict) else ""
            cantidad = item.get("quantity") if isinstance(item, dict) else None
            if not ref or isinstance(cantidad, bool) or not isinstance(cantidad, int) or cantidad < 1:
                return {"error": "item_invalido", "mensaje": "Cada producto lleva variant_id y una cantidad de 1 o más."}
            data = await _get_variant_with_stock(ref)
            if data is None:
                opciones = await _opciones_del_producto(ref)
                if len(opciones) > 1:
                    return {
                        "error": "falta_elegir",
                        "mensaje": "Ese producto tiene opciones. Pregunta al cliente cuál quiere.",
                        "opciones": opciones,
                    }
                # Nombró el producto y solo se vende de una forma: no hay nada que elegir.
                data = await _get_variant_with_stock(opciones[0]["variant_id"]) if opciones else None
            if data is None:
                return {
                    "error": "no_encontrado",
                    "mensaje": "Ese producto no está en el catálogo. Consulta el inventario y usa el variant_id que devuelva.",
                }
            variante = data["variant"].id
            cantidades[variante] = cantidades.get(variante, 0) + cantidad
        if len(cantidades) > checkout.MAX_RENGLONES:
            return {
                "error": "demasiados_productos",
                "mensaje": f"Caben hasta {checkout.MAX_RENGLONES} productos distintos por compra.",
            }
        tope = int(getattr(await _plugin_config(), "tienda_max_unidades", None) or 50)
        if sum(cantidades.values()) > tope:
            return {
                "error": "demasiadas_unidades",
                "mensaje": f"Se pueden pedir hasta {tope} unidades por compra. Para más, ofrece pasar con una persona.",
            }
        cotizacion = await de_tienda.cotizar(
            [checkout.RenglonIn(variante_id=v, cantidad=c) for v, c in cantidades.items()]
        )
        if cotizacion is None:
            return {"error": "sin_tienda", "mensaje": "La tienda no está disponible en este momento."}
        if not cotizacion.se_puede_pedir:
            return {
                "error": "no_disponible",
                "mensaje": "No se puede preparar así: falta disponibilidad. Ofrece menos unidades u otro producto.",
                "productos": [
                    {"producto": de_tienda.nombre_de(r) if r.nombre else "ya no se vende", "estado": r.estado}
                    for r in cotizacion.renglones
                    if r.estado != "ok"
                ],
            }
        envio = await enviar_interactivo_una_vez(
            context.conversation_id,
            de_tienda.tarjeta(cotizacion, _money),
            client_message_id=f"carrito:{context.idempotency_key}",
        )
        if envio == "no_enviado":
            return {"error": "no_enviado", "mensaje": "No se pudo mostrar la tarjeta. Que agregue el producto desde su página."}
        return {
            "status": envio,
            "items": [
                {"product": de_tienda.nombre_de(r), "quantity": r.cantidad, "line_total": _float(r.subtotal)}
                for r in cotizacion.renglones
            ],
            "total": _float(cotizacion.total),
            "mensaje": "El cliente ve la tarjeta. Nada está en el carrito hasta que toque «Agregar al carrito».",
        }

    async def generar_cotizacion(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        items = arguments.get("items") or []
        if not items or not isinstance(items, list):
            return {"error": "Necesito al menos un producto para cotizar."}
        config = await _plugin_config()

        rows: list[dict[str, Any]] = []
        subtotal = 0.0
        for item in items:
            if not isinstance(item, dict):
                return {"error": "Cada producto de la cotización debe traer variant_id y quantity."}
            variant_ref = str(item.get("variant_id", ""))
            try:
                quantity = int(item.get("quantity", 0))
            except (TypeError, ValueError):
                return {"error": "Cantidad inválida para un producto de la cotización."}
            if quantity <= 0:
                return {"error": "Las cantidades deben ser números enteros positivos."}
            data = await _get_variant_with_stock(variant_ref)
            if data is None or not data["variant"].active:
                return {"error": "Uno de los productos solicitados no está disponible."}
            if data["stock"] < quantity:
                return {
                    "error": f"No hay stock suficiente de {data['product'].name} "
                             f"(disponible: {data['stock']})."
                }
            line_total = data["price"] * quantity
            subtotal += line_total
            rows.append(
                {
                    "variant_id": str(data["variant"].id),
                    "product_name": data["product"].name,
                    "attributes": data["variant"].attributes or {},
                    "unit_price": data["price"],
                    "quantity": quantity,
                    "line_total": line_total,
                }
            )

        async with get_session() as session:
            quote = Quote(
                conversation_id=context.conversation_id,
                customer_id=context.customer_id,
                subtotal=round(subtotal, 2),
                discount=0,
                total=round(subtotal, 2),
                status="draft",
            )
            session.add(quote)
            await session.flush()
            for row in rows:
                session.add(
                    QuoteItem(
                        quote_id=quote.id,
                        variant_id=row["variant_id"],
                        quantity=row["quantity"],
                        unit_price=row["unit_price"],
                    )
                )
            quote_id = str(quote.id)

        return {
            "quote_id": quote_id,
            "status": "draft",
            "items": [
                {
                    "product": r["product_name"],
                    "attributes": r["attributes"],
                    "quantity": r["quantity"],
                    "unit_price": r["unit_price"],
                    "line_total": r["line_total"],
                }
                for r in rows
            ],
            "subtotal": round(subtotal, 2),
            "total": round(subtotal, 2),
            "moneda": getattr(config, "currency_code", "COP") or "COP",
        }

    async def aplicar_promocion(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        quote_id = str(arguments.get("quote_id", ""))
        if _parse_uuid(quote_id) is None:
            return await _cotizacion_no_encontrada(context, _sin_cotizacion_vigente())
        async with get_session() as session:
            tenant_id = get_current_tenant_id()
            quote = await _quote_del_cliente(session, quote_id, context.customer_id)
            if quote is None:
                return await _cotizacion_no_encontrada(context, _sin_cotizacion_vigente(), session)
            items = (
                await session.execute(
                    select(QuoteItem).where(
                        QuoteItem.quote_id == quote.id, QuoteItem.tenant_id == tenant_id
                    )
                )
            ).scalars().all()

            variants = {
                v.id: (v, p, inv)
                for v, p, inv in (
                    await session.execute(
                        select(ProductVariant, Product, Inventory)
                        .join(Product, Product.id == ProductVariant.product_id)
                        .outerjoin(Inventory, Inventory.variant_id == ProductVariant.id)
                        .where(
                            ProductVariant.id.in_([i.variant_id for i in items]),
                            ProductVariant.tenant_id == tenant_id,
                        )
                    )
                ).all()
            }
            promotions = (
                await session.execute(
                    select(Promotion).where(
                        Promotion.active.is_(True),
                        (Promotion.valid_from.is_(None)) | (Promotion.valid_from <= _now()),
                        (Promotion.valid_to.is_(None)) | (Promotion.valid_to >= _now()),
                        Promotion.tenant_id == tenant_id,
                    )
                )
            ).scalars().all()

        if not promotions:
            return {
                "quote_id": quote_id,
                "applied": False,
                "motivo": "sin_vigentes",
                "subtotal": _float(quote.subtotal),
                "total": _float(quote.total),
            }

        segment = await classify_customer(quote.customer_id)
        line_details = []
        for item in items:
            pv, p, _inv = variants.get(item.variant_id, (None, None, None))
            if pv is None:
                continue
            line_details.append(
                {
                    "product": p,
                    "variant": pv,
                    "category_id": p.category_id,
                    "quantity": item.quantity,
                    "subtotal": _float(item.unit_price) * item.quantity,
                }
            )

        best: tuple[float, Promotion] | None = None  # (beneficio, promo)
        for promo in promotions:
            rules = promo.rules or {}
            kind = rules.get("kind", promo.type)
            if promo.eligible_segments and segment not in promo.eligible_segments:
                continue
            if not all(self._line_matches_promo(line, promo) for line in line_details):
                continue

            if kind == "temporada" or kind == "campaña":
                discount_pct = float(rules.get("discount_pct", 0))
                if (
                    promo.type == "campaña"
                    and rules.get("once_per_customer")
                    and await self._campaign_redeemed(promo.id, quote.customer_id)
                ):
                    continue
                benefit = _float(quote.subtotal) * discount_pct / 100
            elif kind == "volumen":
                total_qty = sum(line["quantity"] for line in line_details)
                benefit = self._volume_benefit(rules, total_qty, line_details, _float(quote.subtotal))
            else:
                benefit = 0

            if benefit > 0 and (best is None or benefit > best[0]):
                best = (benefit, promo)

        if best is None or best[0] <= 0:
            return {
                "quote_id": quote_id,
                "applied": False,
                "subtotal": _float(quote.subtotal),
                "total": _float(quote.total),
                "segmento": segment,
                "motivo": "no_aplica",
            }

        benefit, promo = best
        new_total = max(_float(quote.subtotal) - benefit, 0)
        async with get_session() as session:
            quote = await _quote_del_cliente(session, quote_id, context.customer_id)
            quote.discount = benefit
            quote.total = new_total
            quote.applied_promotion_id = promo.id
            quote.status = "draft"

        return {
            "quote_id": quote_id,
            "applied": True,
            "promotion_id": str(promo.id),
            "promotion_type": promo.type,
            "label": (promo.rules or {}).get("label", ""),
            "discount": round(benefit, 2),
            "subtotal": _float(quote.subtotal),
            "total": round(new_total, 2),
            "segmento": segment,
        }

    async def confirmar_cotizacion(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """Transiciona `Quote.status` a "aceptada" -- el gate determinístico que
        faltaba (ver `crear_pedido`, que ahora lo exige antes de crear el
        pedido). Incidente real (tenant `yopoldo`, 2026-09-12): el modelo
        armaba bien la cotización (`generar_cotizacion` + `aplicar_promocion`
        reales) pero afirmaba haber cerrado el pedido en texto sin haber
        llamado `crear_pedido` -- `crm_completion_check` lo detectaba DESPUÉS
        de redactado, nunca lo prevenía. Comparado con `agent-sale`
        (`loop.ts::FORZAR_SIGUIENTE_TOOL`/`esTurnoSilencioso`), que hace esto
        imposible por diseño (tool_choice forzado + corte de turno): acá se
        resuelve más simple, con una precondición de datos en la propia tool
        (`Quote.status` ya declaraba "aceptada" en el schema, `models.py:186`,
        pero ningún código lo escribía jamás)."""
        quote_id = str(arguments.get("quote_id", ""))
        if _parse_uuid(quote_id) is None:
            return await _cotizacion_no_encontrada(context, _sin_cotizacion_vigente())
        async with get_session() as session:
            # Defensa en profundidad además de RLS (mismo criterio que
            # calificar_lead/actualizar_lead, auditor-multitenant 2026-09-12):
            # filtrar tenant_id explícito en vez de session.get() a secas, y
            # customer_id para que no se pueda confirmar la de otro cliente.
            quote = await _quote_del_cliente(session, quote_id, context.customer_id)
            if quote is None:
                return await _cotizacion_no_encontrada(context, _sin_cotizacion_vigente(), session)
            if quote.status == "convertida":
                return {"error": "Esta cotización ya se convirtió en un pedido."}
            if quote.status == "expirada":
                return {"error": "Esta cotización expiró. Generá una nueva con generar_cotizacion."}
            quote.status = "aceptada"
            total = _float(quote.total)

        # `resumen_confirmado` es el dato que cierra la etapa `confirmar` de `tomar_pedido` (1.5.0): si después cambia
        # otro dato, el motor lo borra y el cliente ve el resumen de nuevo antes de crear el pedido.
        resultado: dict[str, Any] = {
            "quote_id": quote_id, "status": "aceptada", "total": round(total, 2), "resumen_confirmado": "confirmado",
        }
        return resultado

    @staticmethod
    def _line_matches_promo(line: dict[str, Any], promo: Promotion) -> bool:
        return not (
            (promo.category_id and line.get("category_id") != promo.category_id)
            or (promo.product_id and line["product"].id != promo.product_id)
            or (promo.variant_id and line["variant"].id != promo.variant_id)
            # HU-CRM-03 (agent-sale `esElegible`): con aliado, todos los ítems son de ese aliado;
            # un carrito mixto no aplica. Sin aliados, `ally_id` es None y no cambia nada.
            or (promo.ally_id and line["product"].ally_id != promo.ally_id)
        )

    @staticmethod
    def _volume_benefit(rules: dict, total_qty: int, lines: list[dict], subtotal: float) -> float:
        tiers = rules.get("tiers") or []
        best = 0.0
        for tier in tiers:
            lo = int(tier.get("min", 0))
            hi = int(tier.get("max", 0)) or None
            if total_qty < lo or (hi is not None and total_qty > hi):
                continue
            if tier.get("discount_pct") is not None:
                best = max(best, subtotal * float(tier["discount_pct"]) / 100)
            elif tier.get("free_item_sku"):
                # aproximación: el producto gratis cuesta el precio de su variante
                for line in lines:
                    if line["variant"].sku == tier["free_item_sku"]:
                        best = max(best, float(line["variant"].price))
                        break
        return best

    async def _campaign_redeemed(self, promotion_id, customer_id) -> bool:  # type: ignore[no-untyped-def]
        async with get_session() as session:
            result = await session.execute(
                select(PromotionRedemption.id).where(
                    PromotionRedemption.promotion_id == promotion_id,
                    PromotionRedemption.customer_id == customer_id,
                    PromotionRedemption.tenant_id == get_current_tenant_id(),
                ).limit(1)
            )
            return result.scalar_one_or_none() is not None

    async def crear_pedido(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        quote_id = str(arguments.get("quote_id", ""))
        payment_method = str(arguments.get("payment_method", ""))
        delivery_method = str(arguments.get("delivery_method", ""))
        customer_data = arguments.get("customer_data") or {}
        if not isinstance(customer_data, dict):
            return {
                "status": "faltan_datos_cliente",
                "error": "Faltan datos del cliente",
                "missing_fields": ["full_name", "id_document"],
                "existing_data": {},
                "hint": "Pide los datos que faltan uno a uno.",
            }
        consiente_guardar = bool(arguments.get("guardar_datos_cliente", False))
        config = await _plugin_config(context.agent_id)

        if payment_method not in PAYMENT_METHODS:
            return {
                "error": "Método de pago no válido. Usa 'efectivo_contraentrega', 'transferencia' o 'pago_en_linea'."
            }
        # SPEC-48, HU-COM-21: solo una forma de pago activa del agente (encendida y configurada).
        from pack_commerce.formas_de_pago import ETIQUETAS, metodos_ofrecidos

        activos = await metodos_ofrecidos(context.agent_id)
        if payment_method not in activos:
            return {
                "error": "Esa forma de pago no está habilitada.",
                "formas_disponibles": activos,
                "hint": "Ofrecele una de estas: " + ", ".join(ETIQUETAS[m].lower() for m in activos),
            }
        if delivery_method and delivery_method not in DELIVERY_METHODS:
            return {"error": "Método de entrega no válido. Usa 'domicilio' o 'recoger_en_tienda'."}
        metodos = await _metodos_entrega(context)
        if delivery_method and delivery_method not in metodos:
            return {
                "error": "Ese método de entrega no está habilitado.",
                "metodos_disponibles": metodos,
                "hint": "Ofrecele uno de estos: "
                + ", ".join(_etiqueta_metodo_entrega(m) for m in metodos)
                + ".",
            }
        if _parse_uuid(quote_id) is None:
            return await _cotizacion_no_encontrada(
                context, _sin_cotizacion_vigente()
            )

        async with get_session() as session:
            # Defensa en profundidad además de RLS (auditor-multitenant 2026-09-12);
            # solo la cotización del cliente de la conversación (HU-SUB-07).
            quote = await _quote_del_cliente(session, quote_id, context.customer_id)
            if quote is None:
                return await _cotizacion_no_encontrada(
                    context, _sin_cotizacion_vigente(), session
                )
            # Sin filtrar `deleted_at` a propósito (HU-AOS-71): protege la idempotencia; una cotización oculta
            # ya no llega hasta aquí (`_quote_del_cliente` la filtra).
            existing_order = (
                await session.execute(
                    select(Order).where(
                        Order.quote_id == quote.id, Order.tenant_id == get_current_tenant_id()
                    )
                )
            ).scalar_one_or_none()
            if existing_order is not None:
                return {
                    "order_id": str(existing_order.id),
                    "status": "duplicate",
                    "public_order_number": existing_order.public_order_number,
                }
            if quote.status != "aceptada":
                # Gate determinístico (incidente real 2026-09-12, tenant yopoldo):
                # sin esto, el modelo podía "creer" que el cliente ya confirmó y
                # alucinar el cierre del pedido en texto sin llamar esta tool --
                # ahora ni siquiera puede completarla sin haber pasado antes por
                # confirmar_cotizacion, sin importar qué diga el texto del turno.
                return {
                    "error": "La cotización todavía no fue confirmada por el cliente.",
                    "hint": "Llamá confirmar_cotizacion primero, después de que el "
                    "cliente haya dicho que sí al total final.",
                }
            items = (
                await session.execute(
                    select(QuoteItem).where(
                        QuoteItem.quote_id == quote.id,
                        QuoteItem.tenant_id == get_current_tenant_id(),
                    )
                )
            ).scalars().all()
            if not items:
                return {"error": "La cotización no tiene productos."}

            if not delivery_method:
                return {
                    "error": "Falta el método de entrega.",
                    "metodos_disponibles": metodos,
                    "hint": "Preguntale cuál prefiere entre: "
                    + ", ".join(_etiqueta_metodo_entrega(m) for m in metodos)
                    + ".",
                }
            threshold = _monto_alto_threshold(config)
            if _float(quote.total) > threshold:
                return {
                    "error": "El total supera el monto máximo permitido y requiere aprobación humana.",
                    "escalate": True,
                }

            min_online = await self._minimo_pago_en_linea(config)
            if payment_method == "pago_en_linea" and _float(quote.total) < min_online:
                # Incidente real (tenant yopoldo, 2026-09-12): un pedido de
                # $54.000 con pago_en_linea nunca iba a poder completarse (el
                # mínimo de la pasarela era $150.000, el del sandbox; hoy se
                # pregunta a la capacidad de pagos, invariante 5). Antes esto solo se descubría (si el modelo
                # llegaba a llamarla) al generar el link, ya tarde para
                # redirigir la conversación con naturalidad; ahora es
                # determinístico en el primer punto posible.
                #
                # SEGUNDO incidente real, mismo día: la primera versión de este
                # error incluía el monto exacto en texto libre ("...menores a
                # $150.000"). El modelo lo repetía en su respuesta, y
                # la verificación de montos (hoy en el core) lo bloqueaba por "monto no
                # verificado" -- ese guardrail solo reconoce montos que salen
                # de una clave de MONEY_KEYS en el resultado de una tool, no
                # números embebidos en un string de error. En vez de enseñarle
                # al guardrail a reconocer este caso puntual, se saca el monto
                # del texto libre: el modelo no necesita citarlo para cumplir
                # la regla del playbook ("ofrecé otro método").
                return {
                    "error": "El pago en línea no está disponible para este pedido.",
                    "hint": _hint_otras_formas(await _otras_formas(context.agent_id)),
                }

        accion_datos = _accion_de_datos(delivery_method)
        requeridos_del_modulo = _campos_requeridos(config, delivery_method)
        requeridos = await requeridos_del_pedido(config, delivery_method, context.agent_id)
        dado = customer_data
        customer_data = await _completar_checkout(requeridos, customer_data, context)
        complete, missing = _validar_checkout(requeridos, customer_data)
        if not complete:
            faltan: dict[str, Any] = {
                "status": "faltan_datos_cliente",
                "error": "Faltan datos del cliente",
                "missing_fields": missing,
                # Ordenado: según el camino, los datos llegan con el orden del modelo o el de
                # JSONB, y la salida de la tool es parte del prompt (replay de journeys).
                "existing_data": {k: dado[k] for k in sorted(dado) if str(dado[k] or "").strip()},
                "hint": "Pide los datos que faltan uno a uno, sin repetir los que ya tenés.",
            }
            sobre = await _sobre_faltan_datos(
                accion_datos, customer_data, requeridos_del_modulo, context.agent_id
            )
            if sobre is not None:
                faltan["faltan_datos"] = sobre
            return faltan
        async with get_session() as session:
            quote = await _quote_del_cliente(session, quote_id, context.customer_id)
            # Primero el stock (en orden de variante, sin bloqueos cruzados) y después el consecutivo
            # (ADR-0230 §3): así la fila del contador queda bloqueada lo menos posible.
            descontados: dict[int, int] = {}
            for pos in sorted(range(len(items)), key=lambda n: str(items[n].variant_id)):
                descontados[pos] = await self._decrement_stock(session, items[pos].variant_id, items[pos].quantity)
            order_seq, public_order_number_nuevo = await asignar_numero(session, config)
            order = Order(
                quote_id=quote.id,
                conversation_id=context.conversation_id,
                customer_id=context.customer_id,
                payment_method=payment_method,
                delivery_method=delivery_method,
                total=quote.total,
                idempotency_key=f"quote:{quote.id}",
                order_seq=order_seq,
                public_order_number=public_order_number_nuevo,
                delivery_full_name=customer_data.get("full_name"),
                delivery_id_document=customer_data.get("id_document"),
                delivery_address=customer_data.get("address"),
                delivery_municipality=customer_data.get("municipality"),
                delivery_city=customer_data.get("city"),
                status="abierto",
                # transferencia/pago_en_linea se confirman después (comprobante manual o
                # webhook de pack-payments); la contraentrega queda pagada al entregar.
                payment_status=_estado_pago_inicial(payment_method),
            )
            session.add(order)
            await session.flush()
            await _avisar_pedido_nuevo(session, order)
            for pos, item in enumerate(items):
                session.add(
                    OrderItem(
                        order_id=order.id,
                        variant_id=item.variant_id,
                        quantity=item.quantity,
                        unit_price=item.unit_price,
                        description=await descripcion_de_variante(session, item.variant_id, get_current_tenant_id()),
                        stock_descontado=descontados[pos],
                    )
                )
            quote.status = "convertida"
            # El lead del cliente queda con los datos del pedido (sin crear otro): el lead es del core (ADR-0193).
            await leads_core.completar_contacto(
                session,
                get_current_tenant_id(),
                context.customer_id,
                nombre=customer_data.get("full_name"),
                email=customer_data.get("email"),
                telefono=customer_data.get("phone"),
            )
            order_id = str(order.id)
            public_order_number = order.public_order_number

            if quote.applied_promotion_id is not None:
                promo = await get_owned(
                    session, Promotion, quote.applied_promotion_id, get_current_tenant_id()
                )
                if promo and promo.type == "campaña" and (promo.rules or {}).get("once_per_customer"):
                    session.add(
                        PromotionRedemption(
                            promotion_id=promo.id,
                            customer_id=context.customer_id,
                            order_id=order.id,
                        )
                    )

        # Guardar datos de entrega en el perfil SOLO con consentimiento (Ley 1581, D17): sin él, el
        # pedido se crea igual pero nada queda para la próxima compra. Va por la puerta del aviso de
        # datos (ADR-0179 §10) y con los `writeNamespaces` del agente. Después de crear el pedido: si el
        # pedido falla, el perfil no cambia.
        if consiente_guardar:
            await _guardar_en_perfil(
                context,
                {
                    "name": customer_data.get("full_name"),
                    "id_document": customer_data.get("id_document"),
                    "address": customer_data.get("address"),
                    "municipio": customer_data.get("municipality") or customer_data.get("city"),
                    "phone": customer_data.get("phone"),
                    "email": customer_data.get("email"),
                },
                accion=accion_datos,
            )

        result: dict[str, Any] = {
            "order_id": order_id,
            "status": "confirmed",
            "public_order_number": public_order_number,
            "total": float(quote.total),
            "payment_method": payment_method,
            "delivery_method": delivery_method,
            "entregado_en": _entregado_en(delivery_method, customer_data),
        }
        if payment_method == "transferencia":
            transfer_block = await _transfer_safe_append(context.agent_id)
            template = getattr(config, "order_confirmed_transfer_message", "") or ""
            if transfer_block:
                default = (
                    f"Tu pedido {public_order_number} quedó confirmado por transferencia.\n\n"
                    f"{transfer_block}"
                )
                message = _safe_format(
                    template,
                    default,
                    public_order_number=public_order_number,
                    transfer_block=transfer_block,
                )
            else:
                message = (
                    f"Tu pedido {public_order_number} quedó confirmado por transferencia. "
                    "Te enviaremos los datos para pagar en breve."
                )
            # El QR acompaña a los datos, no los reemplaza. `crear_pedido` cierra el turno de compra: su imagen es la última
            # del turno y `extract_safe_extras` se queda con la última, así que prevalece sobre una foto de producto.
            if transfer_block:
                qr_url, hay_qr = await _qr_de_transferencia(context.agent_id, context.channel)
                if qr_url:
                    result["_image_url"] = qr_url
                elif hay_qr:
                    message = f"{message}\n\n{_AVISO_QR_SIN_IMAGEN}"
            result["_safe_append"] = message
        elif payment_method == "pago_en_linea" and await _motor_activo_seguro():
            # Con el motor (adenda 2026-10-13 de ADR-0113): el link de `confirmar_pago_pedido`
            # lleva el número del pedido; un "✅ quedó confirmado" más, en el mismo envío, duplica.
            pass
        else:
            symbol = getattr(config, "currency_symbol", "$") or "$"
            template = getattr(config, "order_confirmed_message", "") or ""
            total = _money(quote.total, symbol).replace(",", ".")  # «$65.000», como el resumen que el cliente confirmó
            default = f"Tu pedido {public_order_number} quedó confirmado por {total}."
            result["_safe_append"] = _safe_format(
                template,
                default,
                public_order_number=public_order_number,
                total=total,
            )
        return result

    async def agregar_item_pedido(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        order_id = str(arguments.get("order_id", ""))
        items = arguments.get("items") or []
        if not items or not isinstance(items, list):
            return {"error": "Necesito al menos un producto para agregar."}
        if any(not isinstance(item, dict) for item in items):
            return {"error": "Cada producto a agregar debe traer variant_id y quantity."}
        if _parse_uuid(order_id) is None:
            return {"error": "Pedido no encontrado."}

        async with get_session() as session:
            order = await _order_del_cliente(session, order_id, context.customer_id)
            if order is None:
                return {"error": "Pedido no encontrado."}
            # Un pedido pagado en línea o por transferencia ya emitió `order.paid` con su total: no puede crecer
            # (ADR-0221 §4). Se relee el pedido bloqueado para que una carrera con el webhook no deje un total
            # mayor que lo pagado; la contraentrega sí admite renglones hasta que se entrega.
            await session.refresh(order, with_for_update=True)
            if order.origin == TIENDA:
                return dict(_DE_LA_TIENDA)
            if order.status != "abierto":
                return {"error": "El pedido ya no está abierto; no se pueden agregar productos."}
            # Una contraentrega que el negocio ya cobró tampoco crece: quedaría un total mayor que lo recibido.
            if order.payment_status == "pagado" and (
                order.payment_method != "efectivo_contraentrega" or order.paid_method is not None
            ):
                return {"error": "El pedido ya está pagado; no se pueden agregar productos. Hay que hacer otro pedido."}
            if order.payment_status in _PAGO_SIN_COBRO:
                return dict(_PAGO_SIN_COBRO[order.payment_status])
            existing_batch = (
                await session.execute(
                    select(OrderItemBatch).where(
                        OrderItemBatch.idempotency_key == context.idempotency_key,
                        OrderItemBatch.tenant_id == get_current_tenant_id(),
                    )
                )
            ).scalar_one_or_none()
            if existing_batch is not None:
                return {"order_id": order_id, "status": "duplicate"}

            additions: list[tuple[ProductVariant, int, float]] = []
            product_names: dict[Any, str] = {}
            add_total = 0.0
            for item in items:
                variant_ref = str(item.get("variant_id", ""))
                try:
                    quantity = int(item.get("quantity", 0))
                except (TypeError, ValueError):
                    return {"error": "Cantidad inválida."}
                if quantity <= 0:
                    return {"error": "Las cantidades deben ser positivas."}
                data = await _get_variant_with_stock(variant_ref)
                if data is None or not data["variant"].active:
                    return {"error": "Uno de los productos no está disponible."}
                if data["stock"] < quantity:
                    return {"error": f"No hay stock suficiente de {data['product'].name}."}
                additions.append((data["variant"], quantity, data["price"]))
                product_names[data["variant"].id] = data["product"].name
                add_total += data["price"] * quantity

            new_total = _float(order.total) + add_total
            config = await _plugin_config()
            threshold = _monto_alto_threshold(config)
            if new_total > threshold:
                return {
                    "error": "El total supera el monto máximo permitido y requiere aprobación humana.",
                    "escalate": True,
                }

            batch = OrderItemBatch(order_id=order.id, idempotency_key=context.idempotency_key)
            session.add(batch)
            # En orden de variante, como toda venta: sin bloqueos cruzados.
            for variant, quantity, price in sorted(additions, key=lambda a: str(a[0].id)):
                descontado = await self._decrement_stock(session, variant.id, quantity)
                session.add(
                    OrderItem(
                        order_id=order.id,
                        variant_id=variant.id,
                        quantity=quantity,
                        unit_price=price,
                        description=texto_descripcion(product_names.get(variant.id), variant.attributes),
                        stock_descontado=descontado,
                    )
                )
            order.total = new_total
            # El total cambió: el link de pago vigente queda obsoleto. Se sube la
            # versión para que la próxima `confirmar_pago_pedido` emita `-rN` y la
            # referencia anterior (y su link) dejen de ser válidas (HU-COM-01).
            if order.payment_link_url is not None:
                order.payment_link_version = (order.payment_link_version or 0) + 1
                order.payment_link_url = None
                order.payment_reference = None

        return {
            "order_id": order_id,
            "status": "updated",
            "nuevo_total": round(new_total, 2),
            "agregados": [{"sku": v.sku, "quantity": q} for v, q, _p in additions],
        }

    async def confirmar_pago_pedido(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """Link de pago del pedido con el total del SERVIDOR (HU-COM-01, D-SPEC-09-1).

        El LLM nunca pasa monto ni referencia: solo el `order_id`. La referencia
        sube de versión (`OC-0001` -> `OC-0001-r2`) cuando el total cambió, lo que
        invalida cualquier link anterior. Usa `payment_registry` del core, así que
        no importa ningún pack de pagos (invariante nº5).
        """
        order_id = str(arguments.get("order_id", ""))
        if _parse_uuid(order_id) is None:
            return {"error": "Pedido no encontrado."}

        async with get_session() as session:
            order = await _order_del_cliente(session, order_id, context.customer_id)
            if order is None:
                return {"error": "Pedido no encontrado."}
            if order.payment_status == "pagado":
                return {
                    "order_id": order_id,
                    "status": "pagado",
                    "public_order_number": order.public_order_number,
                    "message": "Este pedido ya está pagado.",
                }
            if order.origin == TIENDA:
                return dict(_DE_LA_TIENDA)
            if order.payment_method == CONTRA_ENTREGA:
                return {
                    "error": "Este pedido se paga al recibirlo: no lleva link de pago.",
                    "hint": "Dile al cliente que paga al recibir su pedido.",
                }
            if order.payment_status in _PAGO_SIN_COBRO:
                return dict(_PAGO_SIN_COBRO[order.payment_status])
            if order.status != "abierto":
                return {"error": "El pedido ya no está abierto; no se puede generar un link."}
            total = _float(order.total)
            base_reference = order.public_order_number
            version = order.payment_link_version or 0

        from core.payments import PaymentCapabilityError

        capability = await self._payment_capability()
        if capability is None:
            return {
                "error": "El pago en línea no está disponible para este negocio.",
                "hint": _hint_otras_formas(await _otras_formas(context.agent_id)),
            }

        # Si el pedido ya tenía link para el total actual, se reutiliza; si el
        # total cambió (versión vigente), se emite una referencia nueva.
        reference = base_reference if version == 0 else f"{base_reference}-r{version}"
        try:
            link = await capability.create_link(
                reference=reference,
                amount=total,
                description=f"Pedido {base_reference}",
                method="online",
                agent_id=context.agent_id,  # ADR-0190 §7: la cuenta Wompi del agente que vende
            )
        except PaymentCapabilityError as exc:
            # Rechazo de NEGOCIO: resultado controlado, NO una falla que apague el
            # pack (HU-ARCH-18). El `code` dice cuál (adenda 2026-10-10 de ADR-0067).
            log.warning("payment_link_rejected", order_id=order_id, code=exc.code, reason=str(exc))
            return _rechazo_del_link(exc.code, base_reference, await _otras_formas(context.agent_id))

        async with get_session() as session:
            order = await _order_del_cliente(session, order_id, context.customer_id)
            if order is not None:
                order.payment_reference = reference
                order.payment_link_url = link.url
        return {
            "order_id": order_id,
            "status": "link_creado",
            "public_order_number": base_reference,
            "monto": round(total, 2),
            "link": link.url or link.qr_payload,
            # SafeRenderer: el link exacto lo adjunta el core.
            "_safe_append": f"💳 Podés pagar tu pedido {base_reference} aquí: {link.url}",
        }

    async def comprobar_comprobante(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """Comprobante de transferencia contra el pedido del cliente (SPEC-48, HU-COM-24)."""
        from pack_commerce.comprobar_transferencia import comprobar

        return await comprobar(arguments, context)

    async def vincular_pedido_de_tienda(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """El pedido de la tienda que esta persona va a pagar por transferencia (HU-TDA-15)."""
        from pack_commerce.tienda.transferencia import vincular

        return await vincular(context)

    async def verificar_pago_pedido(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """Estado del pago en línea del pedido del cliente (HU-AOS-07), solo lectura.

        Con el pedido `pagado` (el webhook ya llegó y el monto coincidió con el total) devuelve
        `pago_confirmado`, el dato que cierra la etapa `esperar_pago`; si no, un `error` de negocio
        (pendiente o rechazado) sin montos. El pedido se busca solo entre los del cliente de la
        conversación, y el motor liga el `order_id` al de la tarea."""
        order_id = str(arguments.get("order_id", ""))
        if _parse_uuid(order_id) is None:
            return {"error": "Pedido no encontrado."}
        async with get_session() as session:
            order = await _order_del_cliente(session, order_id, context.customer_id)
            if order is None:
                return {"error": "Pedido no encontrado."}
            estado, numero = order.payment_status, order.public_order_number
        if estado == "pagado":
            # Un valor fijo del enum del dato: nunca un booleano que un `false` pudiera "llenar".
            return {"order_id": order_id, "public_order_number": numero, "pago_confirmado": "confirmado"}
        if estado == "rechazado":
            return {
                "error": "pago_rechazado",
                "detail": f"El último intento de pago del pedido {numero} fue rechazado.",
                "hint": "Ofrécele reintentar con el link (confirmar_pago_pedido lo reenvía, o genera "
                "uno nuevo si venció).",
            }
        if estado in _PAGO_SIN_COBRO:
            return dict(_PAGO_SIN_COBRO[estado])
        return {
            "error": "pago_pendiente",
            "detail": f"El pago del pedido {numero} todavía no se ha confirmado.",
            "hint": "Si ya pagó, puede tardar unos minutos. Si el cliente pide el link (no le llegó, "
            "venció o lo quiere de nuevo), llama confirmar_pago_pedido: es la única forma de enviárselo; "
            "nunca escribas que lo reenvías sin llamarla.",
        }

    async def _minimo_pago_en_linea(self, config: Any) -> float:
        """Mínimo del pago en línea: el valor explícito del negocio, o el que declara la
        pasarela para su ambiente. Sin pasarela que lo declare queda el de Wompi en sandbox
        (150.000), la política anterior."""
        explicito = getattr(config, "pago_en_linea_monto_minimo", None)
        if explicito is not None:
            return float(explicito)
        from core.payments import monto_minimo

        declarado = await monto_minimo(await self._payment_capability())
        return declarado if declarado is not None else 150_000.0

    async def _payment_capability(self):  # type: ignore[no-untyped-def]
        """Capacidad de pago del negocio: pasarela registrada y un tipo de pago en línea encendido (ADR-0220)."""
        from core.payments import capacidad_de_pagos

        return await capacidad_de_pagos()

    async def consultar_estado_pedido(self, arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        raw = str(arguments.get("public_order_number", "")).strip()
        config = await _plugin_config()
        prefijo = normalizar_prefijo(getattr(config, "order_prefix", None))
        match = re.match(rf"^{re.escape(prefijo)}[-\s]?(\d{{1,9}})$", raw, re.IGNORECASE)
        if not match:
            return {
                "found": False,
                "hint": f"El número de pedido tiene el formato {prefijo}-0001. Pídelo al cliente.",
            }
        public_number = f"{prefijo}-{int(match.group(1)):04d}"

        async with get_session() as session:
            tenant_id = get_current_tenant_id()
            order = (
                await session.execute(
                    select(Order).where(
                        Order.customer_id == context.customer_id,
                        Order.public_order_number == public_number,
                        Order.tenant_id == tenant_id,
                        Order.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if order is None:
                return {"found": False, "hint": "No encontré un pedido con ese número para este cliente."}
            items = (
                await session.execute(
                    select(OrderItem).where(
                        OrderItem.order_id == order.id, OrderItem.tenant_id == tenant_id
                    )
                )
            ).scalars().all()
            item_details = (
                await session.execute(
                    select(ProductVariant, Product)
                    .join(Product, Product.id == ProductVariant.product_id)
                    .where(
                        ProductVariant.id.in_([i.variant_id for i in items]),
                        ProductVariant.tenant_id == tenant_id,
                    )
                )
            ).all()
            by_id = {v.id: p for v, p in item_details}

        status_labels = getattr(config, "order_status_visible", {}) or {}
        return {
            "found": True,
            "public_order_number": order.public_order_number,
            "status": status_labels.get(order.status, order.status),
            "delivery_method": "domicilio" if order.delivery_method == "domicilio" else "recoger en tienda",
            "payment_status": _ESTADO_DE_PAGO_VISIBLE.get(order.payment_status, "pendiente de pago"),
            # El id real del pedido del cliente (el mismo de Referencias vigentes): lo usa
            # `pack_commerce.pago_en_linea` para reenviar el link sin crear otro pedido (HU-COM-23).
            "order_id": str(order.id),
            "items": [
                {
                    "product": by_id.get(i.variant_id).name if by_id.get(i.variant_id) else "Producto",
                    "quantity": i.quantity,
                    "unit_price": float(i.unit_price),
                }
                for i in items
            ],
            "total": _float(order.total),
            "created_at": order.created_at.isoformat(),
        }

    @staticmethod
    async def _decrement_stock(session, variant_id, quantity: int) -> int:  # type: ignore[no-untyped-def]
        """El agente descuenta con piso en 0 (como siempre) por la puerta única del pack (ADR-0230)."""
        return await stock_descontar(session, variant_id, quantity, permitir_faltante=True)