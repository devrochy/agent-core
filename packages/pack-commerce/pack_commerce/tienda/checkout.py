"""Cotizar un carrito y crear el pedido de un comprador sin cuenta (HU-TDA-07, ADR-0235 §4 a §6).

- **El dinero lo pone el servidor.** El cuerpo no admite precios, totales ni descuentos: con uno, 422. Para saber qué vio
  el comprador se devuelve `cotizacion`, una huella de los renglones y sus precios; si al confirmar ya no es la misma, no
  se crea nada y se responde el carrito nuevo para que lo acepte.
- **Todo o nada.** Una transacción crea comprador, autorización, descuento de stock y pedido. Si falta una unidad se
  deshace entera y se dice qué renglones se agotaron, sin decir cuántas quedan.
- **Repetir no duplica.** La misma `Idempotency-Key` con el mismo contenido devuelve el pedido ya creado. El token de
  Turnstile no hace parte del contenido: sirve una sola vez y un reintento trae otro.
- **Crear no cobra.** Un pedido con pago en línea nace por pagar; el link se pide después, con `pedido_publico`, y la
  transferencia sigue por WhatsApp, con `transferencia`.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from sqlalchemy import and_, select, text
from sqlalchemy.exc import DBAPIError

from core import consentimiento
from core.api.errors import ApiError
from core.config import get_settings
from core.datos_cliente.aviso import version_de
from core.datos_cliente.checkout import requisitos_del_checkout
from core.db.session import get_session
from core.security import turnstile
from core.shared.logger import get_logger
from core.shared.telefono import normalizar_telefono
from pack_commerce import stock
from pack_commerce.estados_pedido import CONTRAENTREGA, TIENDA, TRANSFERENCIA, vence_en
from pack_commerce.foto_pedido import moneda_del_negocio, texto_descripcion
from pack_commerce.models import Inventory, Order, OrderItem, Product, ProductVariant

from . import catalogo, comprador, direccion, transferencia
from .configuracion import CompraTienda, ConfigTienda, _limpio, _texto_seguro, _una_linea

log = get_logger(__name__)

MAX_RENGLONES = 30
MAX_UNIDADES = 500  # el tope mayor que admite `tienda_max_unidades`: el de cada negocio se revisa aparte
ACCION_TURNSTILE = "pedido"
# El tope de la tienda lo llenaría una sola persona. Por conexión caben más: varias personas comparten una IP.
_POR_TELEFONO = 3
_POR_ORIGEN = 5
_ESPERA_MS = 3_000  # por el turno de la tienda o por el stock que otra venta tiene bloqueado
_SIN_TURNO = "55P03"  # `lock_not_available`

Entrega = Literal["domicilio", "recoger_en_tienda"]
Campo = Literal["nombre", "telefono", "correo", "direccion", "ciudad", "tipo_documento", "documento"]


def _corto(maximo: int) -> Any:
    return Annotated[str, _limpio(1, maximo), AfterValidator(_texto_seguro), AfterValidator(_una_linea)]


def _telefono(telefono: str) -> str:
    telefono = normalizar_telefono(telefono) or ""
    if not 8 <= len(telefono) - 1 <= 15:
        raise ValueError("Escribe un teléfono válido.")
    return telefono


# ------------------------------------------------------------------ contrato
class _Cerrado(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RenglonIn(_Cerrado):
    variante_id: uuid.UUID
    cantidad: int = Field(ge=1, le=MAX_UNIDADES)


class CarritoIn(_Cerrado):
    renglones: list[RenglonIn] = Field(min_length=1, max_length=MAX_RENGLONES)

    @model_validator(mode="after")
    def _sin_repetidos(self) -> CarritoIn:
        if len({r.variante_id for r in self.renglones}) != len(self.renglones):
            raise ValueError("Hay un producto repetido: suma sus unidades en un solo renglón.")
        return self


def _privado(defecto: Any) -> Any:
    """Fuera del `repr`: Sentry guarda las variables locales de un error como texto."""
    return Field(default=defecto, repr=False)


# Igual de estricto que el de facturación: uno que ella descarte dejaría la factura esperando un correo que nadie va a dar.
_CorreoFacturable = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, max_length=254, pattern=r"^[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,255}\.[A-Za-z]{2,24}$"
    ),
]


MetodoPago = Literal["efectivo_contraentrega", "pago_en_linea", "transferencia"]


class CompradorIn(_Cerrado):
    nombre: _corto(120) = _privado(...)  # type: ignore[valid-type]
    telefono: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30), AfterValidator(_telefono)] = _privado(...)
    correo: _CorreoFacturable | None = _privado(None)
    direccion: _corto(300) | None = _privado(None)  # type: ignore[valid-type]
    ciudad: _corto(120) | None = _privado(None)  # type: ignore[valid-type]
    tipo_documento: Literal["cc", "ce", "nit", "pasaporte", "otro"] | None = _privado(None)
    documento: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[0-9A-Za-z-]{4,40}$")] | None = _privado(None)


class PedidoIn(CarritoIn):
    cotizacion: str = Field(min_length=64, max_length=64, description="La `cotizacion` que vio el comprador.")
    comprador: CompradorIn
    entrega: Entrega
    metodo_pago: MetodoPago
    acepta_datos: Literal[True] = Field(description="El comprador marcó la autorización de datos personales.")
    aviso_version: str = Field(min_length=1, max_length=64, description="`compra.aviso_version` del texto que aceptó.")
    turnstile_token: str = Field(min_length=1, max_length=2_048)


class CompraPublica(BaseModel):
    """Lo que la tienda necesita para mostrar el checkout. Sin esto, es solo una vitrina."""

    turnstile_site_key: str
    aviso_version: str = Field(description="Huella de `config.politicas.datos_personales`.")
    metodos_pago: list[MetodoPago]
    minimo_en_linea: str | None = Field(
        default=None, description="Total desde el que se puede pagar en línea. Nulo si no se ofrece `pago_en_linea`."
    )
    max_unidades: int = Field(description="Unidades por compra, sumando todos los renglones.")
    campos: dict[Entrega, list[Campo]] = Field(description="Datos obligatorios según la entrega. Sus claves son las ofrecidas.")


class RenglonCotizado(BaseModel):
    variante_id: uuid.UUID
    producto_id: uuid.UUID | None = None
    nombre: str | None = None
    atributos: dict[str, str] = Field(default_factory=dict)
    foto_url: str | None = None
    cantidad: int
    precio: str | None = None
    subtotal: str | None = None
    estado: Literal["ok", "sin_unidades", "no_disponible"] = Field(
        description="`sin_unidades`: no alcanza para esa cantidad. `no_disponible`: ya no se vende."
    )


class Cotizacion(BaseModel):
    moneda: str
    renglones: list[RenglonCotizado]
    total: str = Field(description="Suma de los renglones `ok`. No incluye el envío, que se acuerda con el negocio.")
    se_puede_pedir: bool = Field(description="Todos los renglones están `ok`.")
    cotizacion: str = Field(description="Se devuelve tal cual al crear el pedido.")


class PedidoCreado(BaseModel):
    numero: str
    estado: str
    moneda: str
    total: str
    entrega: Entrega
    metodo_pago: str
    vence_en: datetime | None
    token: str = Field(description="Para consultar este pedido. Va en la cabecera `X-Pedido-Token`, nunca en la dirección.")


# ------------------------------------------------------------------ ¿se puede comprar?
async def compra(
    tenant_id: uuid.UUID, config: ConfigTienda, *, fresca: bool = True, estricto: bool = False
) -> CompraPublica | None:
    """Cómo se compra en esta tienda, o `None` si hoy es solo vitrina. La misma respuesta decide lo que se muestra y si se
    acepta un pedido enviado directo. Con `fresca=False`, si el WhatsApp atiende puede ser de hace un minuto. Con
    `estricto`, no poder comprobarlo es un error y no un «no». Dentro del `tenant_scope` del negocio."""
    from core.billing.enforcement import is_tenant_operational
    from core.billing.features_del_plan import tienda_del_negocio
    from core.payments.tipos_servicio import listar
    from core.plugin_manager import plugin_manager
    from pack_commerce.formas_de_pago import PAGO_EN_LINEA, metodos_ofrecidos_desde_tipos

    ajustes = get_settings()
    aviso = config.politicas.datos_personales
    if not (ajustes.tienda_turnstile_site_key and ajustes.tienda_turnstile_secret and aviso):
        return None
    if not ajustes.tienda_vencimiento_enabled:
        return None  # nadie devolvería las unidades de un pedido que no se confirma
    # En mora o en Free la vitrina sigue abierta 30 días, sin compras (D-SPEC-63-5).
    if not await tienda_del_negocio(tenant_id) or not await is_tenant_operational(tenant_id):
        return None
    pack = await plugin_manager.load_config("pack_commerce")
    activos = metodos_ofrecidos_desde_tipos(await listar(), None)
    metodos: list[MetodoPago] = [CONTRAENTREGA] if CONTRAENTREGA in activos else []
    minimo = await _minimo_en_linea(pack) if PAGO_EN_LINEA in activos else None
    if minimo is not None:
        metodos.append("pago_en_linea")
    if TRANSFERENCIA in activos and await transferencia.disponible(tenant_id, fresca=fresca, estricto=estricto):
        metodos.append("transferencia")
    if not metodos:
        return None
    return CompraPublica(
        max_unidades=int(getattr(pack, "tienda_max_unidades", 50)),
        turnstile_site_key=ajustes.tienda_turnstile_site_key,
        aviso_version=version_de(aviso),
        metodos_pago=metodos,
        minimo_en_linea=None if minimo is None else f"{minimo:.2f}",
        campos=await _campos((config.compra or CompraTienda()).entregas),
    )


async def _minimo_en_linea(pack: Any) -> Decimal | None:
    """Desde qué total se cobra en línea, o `None` si hoy no se puede: sin cuenta que declare su mínimo no hay con qué
    cobrar, y la pasarela solo cobra en pesos. El mínimo del negocio puede subir el de la pasarela, nunca bajarlo."""
    from core.payments import capacidad_de_pagos, monto_minimo

    if await moneda_del_negocio() != "COP":
        return None
    declarado = await monto_minimo(await capacidad_de_pagos())
    if declarado is None:
        return None
    return Decimal(str(max(declarado, float(getattr(pack, "pago_en_linea_monto_minimo", None) or 0))))


async def _campos(entregas: Sequence[Entrega]) -> dict[Entrega, list[Campo]]:
    """Lo mínimo para entregar, el correo si el negocio lo pide y lo que exija la factura."""
    from core.plugin_manager import plugin_manager

    pedidos = getattr(await plugin_manager.load_config("pack_commerce"), "checkout_fields", None) or {}
    fiscales = await requisitos_del_checkout()
    salida: dict[Entrega, list[Campo]] = {}
    base: tuple[tuple[Entrega, list[Campo]], ...] = (
        ("domicilio", ["nombre", "telefono", "direccion", "ciudad"]),
        ("recoger_en_tienda", ["nombre", "telefono"]),
    )
    for entrega, campos in base:
        if entrega not in entregas:
            continue
        if "email" in (pedidos.get(entrega) or ()) or "email" in fiscales:
            campos.append("correo")
        if "id_document" in fiscales:
            campos += ["tipo_documento", "documento"]
        salida[entrega] = campos
    return salida


# ------------------------------------------------------------------ cotizar
async def cotizar(tenant_id: uuid.UUID, subdominio: str, renglones: Sequence[RenglonIn]) -> Cotizacion:
    moneda = await moneda_del_negocio()
    async with get_session() as session:
        return await _cotizar(session, tenant_id, subdominio, renglones, moneda)


async def _cotizar(
    session: Any,
    tenant_id: uuid.UUID,
    subdominio: str,
    renglones: Sequence[RenglonIn],
    moneda: str,
    sin_unidades: frozenset[uuid.UUID] = frozenset(),
) -> Cotizacion:
    """Precio y estado de cada renglón, con la misma regla del catálogo público: lo que se ve es lo que se compra."""
    filas = await session.execute(
        select(ProductVariant, Product, Inventory.stock_quantity)
        .join(Product, and_(Product.id == ProductVariant.product_id, Product.tenant_id == tenant_id))
        .outerjoin(Inventory, and_(Inventory.variant_id == ProductVariant.id, Inventory.tenant_id == tenant_id))
        .where(
            ProductVariant.tenant_id == tenant_id,
            ProductVariant.id.in_([r.variante_id for r in renglones]),
            ProductVariant.active.is_(True),
            Product.deleted_at.is_(None),
        )
    )
    vivas = {v.id: (v, p, unidades) for v, p, unidades in filas}
    salida: list[RenglonCotizado] = []
    total = Decimal("0.00")
    for r in renglones:
        if r.variante_id not in vivas:
            salida.append(RenglonCotizado(variante_id=r.variante_id, cantidad=r.cantidad, estado="no_disponible"))
            continue
        v, p, unidades = vivas[r.variante_id]
        precio = Decimal(str(v.price)).quantize(Decimal("0.01"))
        alcanza = (unidades or 0) >= r.cantidad and r.variante_id not in sin_unidades
        total += precio * r.cantidad if alcanza else 0
        salida.append(
            RenglonCotizado(
                variante_id=v.id,
                producto_id=p.id,
                nombre=p.name,
                atributos={str(k): str(x) for k, x in (v.attributes or {}).items() if x is not None},
                foto_url=catalogo.foto_url(subdominio, p),
                cantidad=r.cantidad,
                precio=f"{precio:.2f}",
                subtotal=f"{precio * r.cantidad:.2f}",
                estado="ok" if alcanza else "sin_unidades",
            )
        )
    return Cotizacion(
        moneda=moneda,
        renglones=salida,
        total=f"{total:.2f}",
        se_puede_pedir=all(r.estado == "ok" for r in salida),
        cotizacion=_sha([moneda, sorted([str(r.variante_id), r.cantidad, r.precio] for r in salida)]),
    )


def _sha(valor: Any) -> str:
    return hashlib.sha256(json.dumps(valor, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# ------------------------------------------------------------------ token del pedido
def token_de(order_id: uuid.UUID) -> str:
    """El token público de un pedido: 256 bits que se recalculan con la clave de la plataforma. Así un reintento recibe
    el mismo y en la base solo está su SHA-256."""
    clave = get_settings().app_secret_key.encode()
    return hmac.new(clave, b"tienda-pedido:v1:" + order_id.bytes, hashlib.sha256).hexdigest()


def huella_del_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# ------------------------------------------------------------------ crear
def _clave(tienda_id: uuid.UUID, idempotency_key: str) -> str:
    return f"tienda:{tienda_id}:{idempotency_key}"


async def existente(tenant_id: uuid.UUID, tienda_id: uuid.UUID, idempotency_key: str, pedido: PedidoIn) -> PedidoCreado | None:
    moneda = await moneda_del_negocio()
    async with get_session() as session:
        return await _existente(session, tenant_id, _clave(tienda_id, idempotency_key), _huella(pedido), moneda)


def _huella(pedido: PedidoIn) -> str:
    return _sha(pedido.model_dump(mode="json", exclude={"turnstile_token"}))


async def _existente(session: Any, tenant_id: uuid.UUID, clave: str, huella: str, moneda: str) -> PedidoCreado | None:
    fila = (
        await session.execute(
            select(Order, text("pack_commerce_orders.custom->>'huella'")).where(
                Order.tenant_id == tenant_id, Order.idempotency_key == clave
            )
        )
    ).one_or_none()
    if fila is None:
        return None
    if fila[1] != huella:
        raise ApiError(409, "idempotency_key_en_uso", "Esa clave ya se usó con otro contenido.")
    order = fila[0]
    if order.public_token_hash and order.public_token_hash != huella_del_token(token_de(order.id)):
        order.public_token_hash = huella_del_token(token_de(order.id))  # cambió la clave de la plataforma
    return _creado(order, moneda)


def _creado(order: Order, moneda: str) -> PedidoCreado:
    return PedidoCreado(
        numero=order.public_order_number,
        estado=order.status,
        moneda=moneda,
        total=f"{Decimal(str(order.total)):.2f}",
        entrega=order.delivery_method,  # type: ignore[arg-type]
        metodo_pago=order.payment_method,
        # Un envío repetido puede llegar cuando el negocio ya lo confirmó: `expires_at` sigue ahí, pero ya no vence.
        vence_en=order.expires_at if order.status == "abierto" and order.confirmed_at is None else None,
        token=token_de(order.id),
    )


async def exigir_turnstile(subdominio: str, token: str, ip: str) -> bool:
    """¿El token es de esta tienda y de esta acción?"""
    return await turnstile.verificar(
        token,
        get_settings().tienda_turnstile_secret,
        ip,
        hostnames=[direccion.url_de(subdominio)],
        action=ACCION_TURNSTILE,
    )


def exigir_unidades(carrito: CarritoIn, como: CompraPublica) -> None:
    if sum(r.cantidad for r in carrito.renglones) > como.max_unidades:
        raise ApiError(
            422,
            "demasiadas_unidades",
            f"Puedes pedir hasta {como.max_unidades} unidades por compra. Para más, escríbele al negocio.",
            details={"max_unidades": como.max_unidades},
        )


def validar(pedido: PedidoIn, como: CompraPublica) -> None:
    """Lo que depende del negocio y no solo de la forma del cuerpo."""
    exigir_unidades(pedido, como)
    if pedido.metodo_pago not in como.metodos_pago:
        raise ApiError(409, "metodo_no_disponible", "El negocio ya no recibe esa forma de pago. Elige otra.")
    if pedido.aviso_version != como.aviso_version:
        raise ApiError(409, "aviso_cambio", "El negocio cambió su política de datos personales. Léela y acéptala de nuevo.")
    if pedido.entrega not in como.campos:
        raise ApiError(422, "entrega_no_disponible", "El negocio no ofrece esa forma de entrega.")
    faltan = {f"comprador.{c}": "Obligatorio." for c in como.campos[pedido.entrega] if not getattr(pedido.comprador, c)}
    if faltan:
        raise ApiError(422, "faltan_datos", "Completa los datos que faltan.", faltan)


async def crear(
    tenant_id: uuid.UUID, tienda_id: uuid.UUID, subdominio: str, idempotency_key: str, pedido: PedidoIn, origen: str,
    como: CompraPublica,
) -> tuple[PedidoCreado, bool]:
    """Crea el pedido, o devuelve el que ya creó esa clave. El `bool` dice si es nuevo."""
    from core.plugin_manager import plugin_manager

    clave, huella = _clave(tienda_id, idempotency_key), _huella(pedido)
    # Antes de abrir la sesión: abren la suya, y quien tiene el turno no puede quedarse esperando otra conexión del pool.
    config, moneda = await plugin_manager.load_config("pack_commerce"), await moneda_del_negocio()
    tope = int(getattr(config, "tienda_max_sin_confirmar", 30))
    try:
        async with get_session() as session:
            await session.execute(text(f"set local lock_timeout = '{_ESPERA_MS}ms'"))
            # Los pedidos de una tienda se crean de a uno: así el tope no se pasa con envíos a la vez y un doble clic
            # encuentra el pedido del primero.
            await session.execute(
                text("select pg_advisory_xact_lock(hashtextextended(cast(:c as text), 0))"), {"c": f"tienda:pedido:{tienda_id}"}
            )
            ya = await _existente(session, tenant_id, clave, huella, moneda)
            if ya is not None:
                return ya, False
            abiertos = await _sin_confirmar(session, tenant_id, pedido.comprador.telefono, origen)
            if abiertos.todos >= tope:
                raise _Llena
            if abiertos.del_telefono >= _POR_TELEFONO or abiertos.del_origen >= _POR_ORIGEN:
                # Si se repite con compradores distintos, la API no está viendo la IP real (`TRUSTED_PROXY_CIDRS`).
                log.warning(
                    "tienda_comprador_con_muchos_pedidos",
                    tenant_id=str(tenant_id),
                    por="telefono" if abiertos.del_telefono >= _POR_TELEFONO else "conexion",
                )
                raise ApiError(
                    429, "pedidos_sin_confirmar", "Ya tienes pedidos sin pagar o sin confirmar en esta tienda. Complétalos o espera a que venzan."
                )
            cotizacion = await _cotizar(session, tenant_id, subdominio, pedido.renglones, moneda)
            _exigir_igual(cotizacion, pedido)
            if pedido.metodo_pago == "pago_en_linea" and Decimal(cotizacion.total) < Decimal(como.minimo_en_linea or "Infinity"):
                raise ApiError(409, "bajo_el_minimo", "El total no alcanza para pagar en línea. Elige otra forma de pago.")
            agotados = await _descontar(session, pedido.renglones)
            if agotados:
                _exigir_igual(await _cotizar(session, tenant_id, subdominio, pedido.renglones, moneda, agotados), pedido)
            return await _insertar(session, tenant_id, clave, huella, pedido, cotizacion, config, origen), True
    except _Llena:
        await _avisar_llena(tenant_id, tienda_id, tope)
        raise ApiError(
            429, "tienda_ocupada", "La tienda tiene muchos pedidos por confirmar. Intenta más tarde o escríbele al negocio."
        ) from None
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _SIN_TURNO:
            raise
        log.warning("tienda_pedido_sin_turno", tenant_id=str(tenant_id))
        raise ApiError(
            409, "en_curso", "Hay muchas compras en este momento. Intenta de nuevo.", headers={"Retry-After": "2"}
        ) from exc


class _Llena(Exception):
    pass


async def _sin_confirmar(session: Any, tenant_id: uuid.UUID, telefono: str, origen: str) -> Any:
    """Los que apartan stock esperando al negocio. Uno vencido que nadie ha cerrado todavía cuenta: aún lo aparta."""
    return (
        await session.execute(
            text(
                "select count(*) as todos, count(*) filter (where buyer_phone = :tel) as del_telefono, "
                "count(*) filter (where custom ->> 'origen' = :o) as del_origen "
                "from pack_commerce_orders where tenant_id = :t and origin = 'tienda' and status = 'abierto' "
                "and deleted_at is null and confirmed_at is null and payment_status <> 'pagado'"
            ),
            {"t": tenant_id, "tel": telefono, "o": origen},
        )
    ).one()


def origen_de(tienda_id: uuid.UUID, ip: str) -> str:
    """La IP como huella con clave, distinta en cada tienda: sirve para contar pedidos, no para saber de quién son."""
    clave = get_settings().app_secret_key.encode()
    return hmac.new(clave, f"tienda-origen:v1:{tienda_id}:{ip}".encode(), hashlib.sha256).hexdigest()[:32]


async def _avisar_llena(tenant_id: uuid.UUID, tienda_id: uuid.UUID, tope: int) -> None:
    """La tienda dejó de vender: el dueño tiene que saberlo. Un aviso por día. Va en su propia transacción, porque la del
    pedido se deshizo."""
    from core.notifications.service import notify
    from core.notifications.spec import NotificationSpec

    log.warning("tienda_tope_sin_confirmar", tenant_id=str(tenant_id), tope=tope)
    async with get_session() as session:
        await notify(
            session,
            tenant_id,
            NotificationSpec(
                event_key="commerce.tienda_llena",
                category="ventas",
                severity="warning",
                title="Tu tienda dejó de recibir pedidos",
                body=f"Hay {tope} pedidos sin pagar o sin confirmar. Confirma o rechaza los de contra entrega; los de pago en "
                "línea se liberan solos si nadie paga.",
                dedupe_key=f"tienda_llena:{tienda_id}:{datetime.now(UTC).date().isoformat()}",
                section="pack_commerce",
                data={"kind": "tienda_llena"},
            ),
        )


async def _descontar(session: Any, renglones: Sequence[RenglonIn]) -> frozenset[uuid.UUID]:
    """Aparta todos los renglones o ninguno. Devuelve los que no alcanzaron. En un punto de guardado y no con un `rollback`:
    ese le quita a la sesión el negocio de la RLS y la cotización siguiente no encontraría ningún producto."""
    agotados: set[uuid.UUID] = set()
    try:
        async with session.begin_nested():
            for r in sorted(renglones, key=lambda r: str(r.variante_id)):  # orden fijo: sin bloqueos cruzados
                try:
                    await stock.descontar(session, r.variante_id, r.cantidad, permitir_faltante=False)
                except stock.SinStock:
                    agotados.add(r.variante_id)
            if agotados:
                raise _Deshacer
    except _Deshacer:
        pass
    return frozenset(agotados)


class _Deshacer(Exception):
    pass


def _exigir_igual(cotizacion: Cotizacion, pedido: PedidoIn) -> None:
    detalle = {"cotizacion": cotizacion.model_dump(mode="json")}
    if not cotizacion.se_puede_pedir:
        raise ApiError(409, "renglones_no_disponibles", "Algunos productos ya no están disponibles.", details=detalle)
    if not hmac.compare_digest(cotizacion.cotizacion, pedido.cotizacion):
        raise ApiError(409, "cambio_el_precio", "El precio cambió. Revisa el nuevo total antes de confirmar.", details=detalle)


async def _insertar(
    session: Any, tenant_id: uuid.UUID, clave: str, huella: str, pedido: PedidoIn, cotizacion: Cotizacion, config: Any, origen: str
) -> PedidoCreado:
    from pack_commerce.skills import _avisar_pedido_nuevo

    quien = pedido.comprador
    a_domicilio = pedido.entrega == "domicilio"
    perfil = {  # este nombre lo tapa Sentry
        "name": quien.nombre,
        "phone": quien.telefono,
        "email": quien.correo,
        "address": quien.direccion if a_domicilio else None,
        "municipio": quien.ciudad if a_domicilio else None,
        "tipo_documento": quien.tipo_documento,
        "id_document": quien.documento,
    }
    cliente = await comprador.crear(session, tenant_id, perfil={k: v for k, v in perfil.items() if v})
    await consentimiento.registrar(
        session,
        tenant_id=tenant_id,
        customer_id=cliente.id,
        estado=consentimiento.OTORGADO,
        version=pedido.aviso_version,
        origen=consentimiento.ORIGEN_TIENDA,
        evidencia="Marcó la autorización al comprar en la tienda",
    )
    seq, numero = await stock.asignar_numero(session, config)
    order_id = uuid.uuid4()
    order = Order(
        id=order_id,
        customer_id=cliente.id,
        buyer_customer_id=cliente.id,
        buyer_phone=quien.telefono,
        buyer_email=quien.correo,
        public_token_hash=huella_del_token(token_de(order_id)),
        conversation_id=None,
        origin=TIENDA,
        payment_method=pedido.metodo_pago,
        payment_status="pendiente",
        delivery_method=pedido.entrega,
        total=Decimal(cotizacion.total),
        idempotency_key=clave,
        order_seq=seq,
        public_order_number=numero,
        delivery_full_name=quien.nombre,
        delivery_id_document=quien.documento,
        delivery_address=perfil["address"],
        delivery_municipality=perfil["municipio"],
        delivery_city=perfil["municipio"],
        status="abierto",
    )
    order.expires_at = vence_en(order, datetime.now(UTC))
    session.add(order)
    await session.flush()
    await session.execute(
        text(
            "update pack_commerce_orders set custom = custom || jsonb_build_object('huella', cast(:h as text), 'origen', cast(:o as text)) "
            "where id = :i and tenant_id = :t"
        ),
        {"h": huella, "o": origen, "i": order_id, "t": tenant_id},
    )
    for r in cotizacion.renglones:
        session.add(
            OrderItem(
                order_id=order_id,
                variant_id=r.variante_id,
                quantity=r.cantidad,
                unit_price=Decimal(r.precio or "0"),
                description=texto_descripcion(r.nombre, r.atributos),
                stock_descontado=r.cantidad,
            )
        )
    await session.flush()
    await _avisar_pedido_nuevo(session, order)
    log.info("tienda_pedido_creado", order_id=str(order_id), renglones=len(cotizacion.renglones))
    return _creado(order, cotizacion.moneda)
