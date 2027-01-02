"""API admin del pack de Comercio (ADR-0079).

Montada por el core en `/api/v1/pack/commerce`. Usa las dependencias del core
(`core.api.deps`) para heredar la identidad de admin, el `X-Tenant-Id` validado y
el RBAC de la sección `pack_commerce`; el core no conoce el dominio.

Cubre el catálogo (productos con su variante e inventario), categorías,
promociones y pedidos, con la misma semántica que el panel SSR del pack.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError

from core import almacenamiento
from core.api.deps import Principal, get_principal, require
from core.api.errors import ApiError
from core.db.models import Customer
from core.db.session import get_owned, get_session
from core.shared.personas import nombres_de_personas
from core.shared.tenant import tenant_slug
from core.shared.test_mode import TEST_CHANNEL

from . import aliados, stock

# Registra los providers de búsqueda global del pack (ADR-0096).
from . import search as _search  # noqa: F401
from . import sync as _sync  # noqa: F401
from .devoluciones import (
    DevolucionInvalida,
    MotivoDevolucion,
    devolver,
    devueltas,
    huella,
    ya_registrada,
)
from .estados_pedido import (
    EstadoNoPermitido,
    MotivoCancelacion,
    admite_confirmar,
    cambiar_estado,
    cancelar,
    confirmar,
    sin_datos_del_comprador,
)
from .fotos import key_foto_valida, urls_de_foto
from .models import (
    Ally,
    Category,
    Inventory,
    Order,
    OrderItem,
    OrderReturn,
    OrderReturnItem,
    Product,
    ProductVariant,
    Promotion,
)
from .pagos_pedido import CON_MOTIVO, Accion, Cobro, MetodoCobrado, PagoNoPermitido, resolver_pago
from .vencimiento import pago_en_la_pasarela
from .vivos import pedido_vivo

router = APIRouter(prefix="/api/v1/pack/commerce", tags=["pack · comercio"])

ORDER_STATUSES = ("abierto", "despachado", "entregado", "cancelado", "expirado")
PAYMENT_STATUSES = ("pendiente", "en_revision", "pagado", "rechazado", "devuelto")

# HU-CRM-01: la foto del producto es un link público. Solo https (WhatsApp la descarga
# por el link) y con tope de largo.
IMAGE_URL_MAX = 2048


def _image_url_valida(valor: str | None) -> str | None:
    """`None` si no viene; `""` para quitarla; si no, una URL https sin espacios."""
    if valor is None:
        return None
    valor = valor.strip()
    if not valor:
        return ""
    if not valor.lower().startswith("https://") or len(valor) <= len("https://") or any(c.isspace() for c in valor):
        raise ValueError("La foto tiene que ser un link https://")
    return valor


# ------------------------------------------------------------------ dashboard
class CommerceKpi(BaseModel):
    leads: int
    products: int
    promotions: int
    orders: int


class RecentOrder(BaseModel):
    id: uuid.UUID
    public_order_number: str
    total: float
    status: str
    created_at: datetime | None = None


class CommerceDashboard(BaseModel):
    kpi: CommerceKpi
    recent_orders: list[RecentOrder]


@router.get("/dashboard", response_model=CommerceDashboard)
async def commerce_dashboard(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> CommerceDashboard:

    tenant_id = principal.tenant_id
    async with get_session() as session:
        leads = (
            await session.execute(
                select(Customer).where(
                    Customer.tenant_id == tenant_id, Customer.deleted_at.is_(None), Customer.provisional.is_(False)
                )
            )
        ).scalars().all()
        products = (
            await session.execute(
                select(Product).where(Product.tenant_id == tenant_id, Product.deleted_at.is_(None))
            )
        ).scalars().all()
        promotions = (
            await session.execute(select(Promotion).where(Promotion.tenant_id == tenant_id))
        ).scalars().all()
        orders = (
            await session.execute(
                select(Order)
                .where(Order.tenant_id == tenant_id, Order.deleted_at.is_(None))
                .order_by(Order.created_at.desc())
                .limit(5)
            )
        ).scalars().all()

    return CommerceDashboard(
        kpi=CommerceKpi(
            leads=len(leads),
            products=len(products),
            promotions=len(promotions),
            orders=len(orders),
        ),
        recent_orders=[
            RecentOrder(
                id=o.id,
                public_order_number=o.public_order_number,
                total=float(o.total or 0),
                status=o.status,
                created_at=o.created_at,
            )
            for o in orders
        ],
    )


# ------------------------------------------------------------------ productos
class VariantOut(BaseModel):
    id: uuid.UUID
    sku: str
    attributes: dict[str, Any]
    price: float
    stock: int
    active: bool


class ProductOut(BaseModel):
    id: uuid.UUID
    name: str
    description: str
    category_id: uuid.UUID | None
    category: str
    ally_id: uuid.UUID | None = None  # HU-CRM-03
    price: float
    image_url: str | None = None  # resuelta: firmada si hay subida, si no el link (para mostrar)
    # HU-CRM-30: versiones livianas de 320 y 1080 px; la que falte trae la misma URL que `image_url`.
    image_url_mini: str | None = None
    image_url_grande: str | None = None
    image_url_externa: str | None = None  # link externo crudo (HU-CRM-01), para el formulario
    image_key: str | None = None  # HU-CRM-05 (clave de la foto subida)
    variants: list[VariantOut]


class ProductSave(BaseModel):
    product_id: uuid.UUID | None = None
    name: str
    description: str = ""
    category_id: uuid.UUID | None = None
    # HU-CRM-03: si no viene, el aliado no cambia; `null` lo quita. Así un cliente que no
    # conoce los aliados (la APK) no los borra al editar.
    ally_id: uuid.UUID | None = None
    sku: str = ""
    # Precio y stock nunca negativos (422 con el campo marcado). Topes: lo que
    # cabe en la columna (`Numeric(12, 2)`, `Integer`) para no terminar en un 500 de la base.
    price: float = Field(default=0, ge=0, le=9_999_999_999, allow_inf_nan=False)
    stock: int = Field(default=0, ge=0, le=1_000_000_000)
    stock_visto: int | None = Field(
        default=None,
        ge=0,
        description="El stock que mostraba la pantalla al abrir el producto. Si es igual a `stock`, el inventario no "
        "se toca; si cambió mientras tanto, 409 `stock_changed` con el valor vigente. Sin él, `stock` se escribe tal cual.",
    )
    # HU-CRM-01: None = no cambia; "" = quita la foto.
    image_url: str | None = Field(default=None, max_length=IMAGE_URL_MAX)
    # HU-CRM-05: clave de la foto subida (controlador único). None = no cambia; "" = quita.
    image_key: str | None = None

    @field_validator("image_url")
    @classmethod
    def _solo_https(cls, valor: str | None) -> str | None:
        return _image_url_valida(valor)


def _key_producto_valida(key: str, slug: str | None) -> bool:
    """La clave de una foto subida tiene que ser de este negocio, sin `..` ni rutas raras, y
    existir en disco dentro de `TENANTS_ROOT/<slug>/productos/` (no basta el prefijo del texto)."""
    if not slug or not key_foto_valida(key, slug):
        return False
    return almacenamiento.abrir(key, dentro_de=almacenamiento.carpeta_de("producto", slug)) is not None


async def _foto_en_uso(session: Any, tenant_id: uuid.UUID | None, key: str, *, excepto: uuid.UUID) -> bool:
    otro = select(Product.id).where(Product.tenant_id == tenant_id, Product.image_key == key, Product.id != excepto)
    return (await session.execute(otro.limit(1))).first() is not None


@router.get("/products", response_model=list[ProductOut])
async def list_products(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
    ally_id: Annotated[
        str | None,
        Query(description="HU-CRM-03: id del aliado, o `none` para los productos sin aliado."),
    ] = None,
) -> list[ProductOut]:
    tenant_id = principal.tenant_id
    filtro = select(Product).where(Product.tenant_id == tenant_id, Product.deleted_at.is_(None))
    if ally_id is not None:
        if ally_id == "none":
            filtro = filtro.where(Product.ally_id.is_(None))
        else:
            try:
                filtro = filtro.where(Product.ally_id == uuid.UUID(ally_id))
            except ValueError:
                raise ApiError.bad_request("ally_id inválido.", "invalid_ally_id") from None
    async with get_session() as session:
        products = (
            (await session.execute(filtro.order_by(Product.name)))
            .scalars()
            .all()
        )
        variants = (
            (
                await session.execute(
                    select(ProductVariant)
                    .where(ProductVariant.tenant_id == tenant_id)
                    .order_by(ProductVariant.created_at, ProductVariant.id)
                )
            )
            .scalars()
            .all()
        )
        inventory = (
            (
                await session.execute(
                    select(Inventory).where(Inventory.tenant_id == tenant_id)
                )
            )
            .scalars()
            .all()
        )
        categories = (
            (
                await session.execute(
                    select(Category).where(
                        Category.deleted_at.is_(None), Category.tenant_id == tenant_id
                    )
                )
            )
            .scalars()
            .all()
        )

    slug = await tenant_slug(tenant_id) if tenant_id is not None else None
    cat_by_id = {c.id: c.name for c in categories}
    inv_by_variant = {i.variant_id: i.stock_quantity for i in inventory}
    variants_by_product: dict[str, list[ProductVariant]] = {}
    for v in variants:
        variants_by_product.setdefault(str(v.product_id), []).append(v)

    out: list[ProductOut] = []
    for p in products:
        product_variants = variants_by_product.get(str(p.id), [])
        foto = urls_de_foto(p, slug)
        out.append(
            ProductOut(
                id=p.id,
                name=p.name,
                description=p.description or "",
                category_id=p.category_id,
                category=cat_by_id.get(p.category_id, "Sin categoría"),
                ally_id=p.ally_id,
                price=float(product_variants[0].price or 0) if product_variants else 0.0,
                image_url=foto.original,
                image_url_mini=foto.mini,
                image_url_grande=foto.grande,
                image_url_externa=p.image_url,
                image_key=p.image_key,
                variants=[
                    VariantOut(
                        id=v.id,
                        sku=v.sku,
                        attributes=v.attributes or {},
                        price=float(v.price or 0),
                        stock=inv_by_variant.get(v.id, 0),
                        active=v.active,
                    )
                    for v in product_variants
                ],
            )
        )
    return out


@router.post("/products", status_code=204)
async def save_product(
    payload: ProductSave,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    """Alta/edición del producto con su variante por defecto e inventario."""
    tenant_id = principal.tenant_id
    slug = await tenant_slug(tenant_id) if tenant_id is not None else None
    viejo_key: str | None = None
    async with get_session() as session:
        # Defensa en profundidad: no dejar la categoría colgando a otro tenant.
        resolved_category_id: uuid.UUID | None = None
        if payload.category_id is not None:
            category = await get_owned(session, Category, payload.category_id, tenant_id)
            if category is not None:
                resolved_category_id = category.id
        cambia_aliado = "ally_id" in payload.model_fields_set
        resolved_ally_id = await _resolver_aliado(session, tenant_id, payload.ally_id) if cambia_aliado else None

        if payload.product_id is not None:
            product = await get_owned(session, Product, payload.product_id, tenant_id)
            if product is None:
                raise ApiError.not_found("Producto no encontrado.")
            product.name = payload.name
            product.description = payload.description
            product.category_id = resolved_category_id
            if payload.image_url is not None:
                product.image_url = payload.image_url or None
            if payload.image_key is not None:
                nueva_key = payload.image_key or None
                # La que ya tenía no se revisa otra vez: si su archivo falta, el producto se puede seguir editando.
                if nueva_key not in (None, product.image_key) and not _key_producto_valida(nueva_key or "", slug):
                    raise ApiError.bad_request("La foto subida no es válida.", "image_key_invalida")
                if product.image_key and product.image_key != nueva_key:
                    viejo_key = product.image_key
                product.image_key = nueva_key
                # Otro producto, vivo o archivado, puede usar la misma foto: entonces no se borra.
                if viejo_key and await _foto_en_uso(session, tenant_id, viejo_key, excepto=product.id):
                    viejo_key = None
            if cambia_aliado:
                product.ally_id = resolved_ally_id
            variant = (
                (
                    await session.execute(
                        select(ProductVariant).where(
                            ProductVariant.product_id == product.id,
                            ProductVariant.tenant_id == tenant_id,
                        ).order_by(ProductVariant.created_at, ProductVariant.id)  # la primera que muestra la lista
                    )
                )
                .scalars()
                .first()
            )
            if variant is not None:
                if payload.sku:
                    variant.sku = payload.sku
                if payload.price:
                    variant.price = payload.price
                try:
                    await stock.fijar(session, variant.id, payload.stock, visto=payload.stock_visto)
                except stock.StockCambio as exc:
                    raise ApiError(
                        409,
                        "stock_changed",
                        f"El stock cambió mientras editabas: ahora hay {exc.actual}. Revísalo y guarda de nuevo.",
                        details={"stock": exc.actual},
                    ) from exc
        else:
            nueva_key = payload.image_key or None
            if nueva_key is not None and not _key_producto_valida(nueva_key, slug):
                raise ApiError.bad_request("La foto subida no es válida.", "image_key_invalida")
            product = Product(
                name=payload.name,
                description=payload.description or "",
                category_id=resolved_category_id,
                image_url=payload.image_url or None,
                image_key=nueva_key,
                ally_id=resolved_ally_id,
            )
            session.add(product)
            await session.flush()
            variant = ProductVariant(
                product_id=product.id,
                sku=payload.sku or f"SKU-{product.id.hex[:8]}",
                price=payload.price,
            )
            session.add(variant)
            await session.flush()
            session.add(Inventory(variant_id=variant.id, stock_quantity=payload.stock))
            product.has_variants = False
    if viejo_key:
        # La foto anterior se reemplazó: se borra después de confirmar el cambio de clave.
        # Solo dentro de la carpeta de fotos del propio negocio: una key vieja sospechosa no borra nada.
        if slug and key_foto_valida(viejo_key, slug):
            almacenamiento.borrar(viejo_key, dentro_de=almacenamiento.carpeta_de("producto", slug))
    return Response(status_code=204)


@router.post("/products/image", status_code=201)
async def upload_product_image(
    archivo: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> dict[str, str]:
    """Sube la foto de un producto al controlador único (HU-CRM-05) y devuelve su clave y URL.

    El panel/APK la suben antes de guardar el producto; luego mandan `image_key` en el alta."""
    tenant_id = principal.tenant_id
    slug = await tenant_slug(tenant_id) if tenant_id is not None else None
    if slug is None:
        raise ApiError.bad_request("No hay negocio activo.", "no_tenant")
    limite = almacenamiento.PERFILES["producto"].max_bytes
    contenido = await archivo.read(limite + 1)
    try:
        ref = await almacenamiento.guardar_foto(
            "producto", contenido, mimetype=archivo.content_type, tenant_slug=slug
        )
    except almacenamiento.StorageInvalido as exc:
        raise ApiError.bad_request(str(exc), exc.codigo) from exc
    return {"image_key": ref.key, "image_url": ref.url}


# ------------------------------------------------------------------ categorías
class CategoryOut(BaseModel):
    id: uuid.UUID
    name: str
    parent_id: uuid.UUID | None
    sort_order: int
    active: bool


class CategorySave(BaseModel):
    category_id: uuid.UUID | None = None
    name: str
    parent_id: uuid.UUID | None = None
    sort_order: int = Field(default=0, ge=0, le=100_000)


@router.get("/categories", response_model=list[CategoryOut])
async def list_categories(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> list[CategoryOut]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Category)
                    .where(
                        Category.tenant_id == principal.tenant_id,
                        Category.deleted_at.is_(None),
                    )
                    .order_by(Category.sort_order, Category.name)
                )
            )
            .scalars()
            .all()
        )
    return [
        CategoryOut(
            id=c.id,
            name=c.name,
            parent_id=c.parent_id,
            sort_order=c.sort_order or 0,
            active=bool(c.active),
        )
        for c in rows
    ]


@router.post("/categories", status_code=204)
async def save_category(
    payload: CategorySave,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    tenant_id = principal.tenant_id
    async with get_session() as session:
        resolved_parent: uuid.UUID | None = None
        if payload.parent_id is not None:
            parent = await get_owned(session, Category, payload.parent_id, tenant_id)
            if parent is not None:
                resolved_parent = parent.id

        if payload.category_id is not None:
            category = await get_owned(session, Category, payload.category_id, tenant_id)
            if category is None:
                raise ApiError.not_found("Categoría no encontrada.")
            category.name = payload.name
            category.parent_id = resolved_parent
            category.sort_order = payload.sort_order
        else:
            session.add(
                Category(
                    name=payload.name,
                    parent_id=resolved_parent,
                    sort_order=payload.sort_order,
                )
            )
    return Response(status_code=204)


@router.post("/categories/{category_id}/delete", status_code=204)
async def delete_category(
    category_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    """Soft-delete (invariante 8): marca `deleted_at`."""
    from core.db.models import utcnow

    async with get_session() as session:
        category = await get_owned(session, Category, category_id, principal.tenant_id)
        if category is None:
            raise ApiError.not_found("Categoría no encontrada.")
        category.deleted_at = utcnow()
    return Response(status_code=204)


# ------------------------------------------------------------------ aliados (HU-CRM-03)
class ModulosOut(BaseModel):
    """Módulos opcionales del pack encendidos en el negocio (el panel decide qué mostrar)."""

    aliados: bool


class AllyContact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    contacto: str | None = Field(default=None, max_length=120)
    telefono: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=254)
    notas: str | None = Field(default=None, max_length=500)


class AllyOut(BaseModel):
    id: uuid.UUID
    name: str
    contact_info: AllyContact
    active: bool
    products: int
    created_at: datetime | None = None


class AllySave(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    contact_info: AllyContact = Field(default_factory=AllyContact)
    active: bool = True


class AllyPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    contact_info: AllyContact | None = None
    active: bool | None = None


class AliadosEstado(BaseModel):
    habilitado: bool
    por: str | None = None
    en: datetime | None = None


class AliadosCambio(BaseModel):
    habilitado: bool


async def _exigir_aliados(tenant_id: uuid.UUID | None) -> None:
    # Con el módulo apagado los aliados no existen para el negocio: 404, no 403.
    if not await aliados.habilitados(tenant_id):
        raise ApiError(404, "aliados_deshabilitados", "Los aliados no están habilitados en este negocio.")


async def _resolver_aliado(session: Any, tenant_id: uuid.UUID | None, ally_id: uuid.UUID | None) -> uuid.UUID | None:
    """El aliado a guardar en un producto o una promoción. `None` lo quita (siempre se puede,
    aun con el módulo apagado); asignar uno exige el módulo encendido y un aliado vivo del
    mismo negocio (si es de otro negocio, 404 como si no existiera)."""
    if ally_id is None:
        return None
    await _exigir_aliados(tenant_id)
    ally = await get_owned(session, Ally, ally_id, tenant_id)
    if ally is None or ally.deleted_at is not None:
        raise ApiError.not_found("Aliado no encontrado.")
    return ally.id


def _contacto(raw: Any) -> AllyContact:
    datos = raw if isinstance(raw, dict) else {}
    return AllyContact(**{k: datos.get(k) for k in AllyContact.model_fields if datos.get(k)})


def _contacto_guardado(contacto: AllyContact) -> dict[str, str]:
    return {k: v.strip() for k, v in contacto.model_dump().items() if isinstance(v, str) and v.strip()}


async def _nombre_libre(session: Any, tenant_id: uuid.UUID | None, nombre: str, excepto: uuid.UUID | None = None) -> None:
    q = select(Ally.id).where(
        Ally.tenant_id == tenant_id,
        Ally.deleted_at.is_(None),
        func.lower(Ally.name) == nombre.lower(),
    )
    if excepto is not None:
        q = q.where(Ally.id != excepto)
    if (await session.execute(q)).first() is not None:
        raise ApiError(409, "aliado_duplicado", f"Ya existe un aliado llamado «{nombre}».")


async def _ally_out(session: Any, tenant_id: uuid.UUID | None, ally: Ally) -> AllyOut:
    productos = (
        await session.execute(
            select(func.count())
            .select_from(Product)
            .where(
                Product.tenant_id == tenant_id,
                Product.ally_id == ally.id,
                Product.deleted_at.is_(None),
            )
        )
    ).scalar_one()
    return AllyOut(
        id=ally.id,
        name=ally.name,
        contact_info=_contacto(ally.contact_info),
        active=bool(ally.active),
        products=int(productos or 0),
        created_at=ally.created_at,
    )


@router.get("/modulos", response_model=ModulosOut)
async def commerce_modulos(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> ModulosOut:
    return ModulosOut(aliados=await aliados.habilitados(principal.tenant_id))


class MinimoPagoEnLineaOut(BaseModel):
    """Mínimo por cobro para pagar en línea (HU-SUB-25). El panel lo usa para avisar al guardar un plan."""

    minimo: float | None = Field(
        description="Monto mínimo por cobro en la moneda del negocio; `null` si no hay pasarela que lo declare.",
    )
    fuente: Literal["negocio", "pasarela", "ninguna"] = Field(
        description="`negocio`: lo fijó el negocio; `pasarela`: lo declara la pasarela para su ambiente.",
    )
    moneda: str = "COP"
    cuentas_de_transferencia: int = Field(
        description="Cuentas de transferencia configuradas (0 = el cobro bajo el mínimo no tendría cómo pagarse).",
    )


@router.get("/pago-en-linea/minimo", response_model=MinimoPagoEnLineaOut)
async def minimo_pago_en_linea(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> MinimoPagoEnLineaOut:
    from .minimo import cuentas_de_transferencia_configuradas, minimo_efectivo
    from .skills import _plugin_config

    minimo, fuente = await minimo_efectivo(await _plugin_config())
    return MinimoPagoEnLineaOut(
        minimo=minimo, fuente=fuente, cuentas_de_transferencia=await cuentas_de_transferencia_configuradas()
    )


@router.get("/allies", response_model=list[AllyOut])
async def list_allies(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> list[AllyOut]:
    tenant_id = principal.tenant_id
    await _exigir_aliados(tenant_id)
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Ally)
                .where(Ally.tenant_id == tenant_id, Ally.deleted_at.is_(None))
                .order_by(func.lower(Ally.name))
                .limit(500)
            )
        ).scalars().all()
        conteo = dict(
            (
                await session.execute(
                    select(Product.ally_id, func.count())
                    .where(
                        Product.tenant_id == tenant_id,
                        Product.ally_id.is_not(None),
                        Product.deleted_at.is_(None),
                    )
                    .group_by(Product.ally_id)
                )
            ).all()
        )
    return [
        AllyOut(
            id=a.id,
            name=a.name,
            contact_info=_contacto(a.contact_info),
            active=bool(a.active),
            products=int(conteo.get(a.id, 0)),
            created_at=a.created_at,
        )
        for a in rows
    ]


@router.post("/allies", response_model=AllyOut, status_code=201)
async def create_ally(
    payload: AllySave,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> AllyOut:
    tenant_id = principal.tenant_id
    await _exigir_aliados(tenant_id)
    nombre = payload.name.strip()
    if not nombre:
        raise ApiError.bad_request("El aliado necesita un nombre.", "invalid_name")
    async with get_session() as session:
        await _nombre_libre(session, tenant_id, nombre)
        ally = Ally(name=nombre, contact_info=_contacto_guardado(payload.contact_info), active=payload.active)
        session.add(ally)
        await session.flush()
        return await _ally_out(session, tenant_id, ally)


@router.patch("/allies/{ally_id}", response_model=AllyOut)
async def update_ally(
    ally_id: uuid.UUID,
    payload: AllyPatch,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> AllyOut:
    tenant_id = principal.tenant_id
    await _exigir_aliados(tenant_id)
    async with get_session() as session:
        ally = await get_owned(session, Ally, ally_id, tenant_id)
        if ally is None or ally.deleted_at is not None:
            raise ApiError.not_found("Aliado no encontrado.")
        if payload.name is not None:
            nombre = payload.name.strip()
            if not nombre:
                raise ApiError.bad_request("El aliado necesita un nombre.", "invalid_name")
            await _nombre_libre(session, tenant_id, nombre, excepto=ally.id)
            ally.name = nombre
        if payload.contact_info is not None:
            ally.contact_info = _contacto_guardado(payload.contact_info)
        if payload.active is not None:
            ally.active = payload.active
        await session.flush()
        return await _ally_out(session, tenant_id, ally)


@router.delete("/allies/{ally_id}", status_code=204)
async def delete_ally(
    ally_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    """Borrado lógico. Sus productos quedan «sin aliado» y sus promociones se desactivan
    (conservan el aliado): quitarles el aliado las abriría a todo el catálogo."""
    tenant_id = principal.tenant_id
    await _exigir_aliados(tenant_id)
    from datetime import UTC

    async with get_session() as session:
        ally = await get_owned(session, Ally, ally_id, tenant_id)
        if ally is None or ally.deleted_at is not None:
            raise ApiError.not_found("Aliado no encontrado.")
        ally.deleted_at = datetime.now(UTC)
        ally.active = False
        await session.execute(
            update(Product)
            .where(Product.tenant_id == tenant_id, Product.ally_id == ally.id)
            .values(ally_id=None)
        )
        await session.execute(
            update(Promotion)
            .where(Promotion.tenant_id == tenant_id, Promotion.ally_id == ally.id)
            .values(active=False)
        )
    return Response(status_code=204)


# Plataforma: solo el master enciende o apaga los aliados de un negocio (D-SPEC-33-2,
# Negocios › Acciones). Vive en el pack para que el core no conozca el dominio.
def _require_master(principal: Principal) -> None:
    from core.security.roles import es_master

    if not es_master(principal.admin):
        raise ApiError.forbidden("Solo el admin master enciende los aliados de un negocio.")


def _estado_out(valor: dict[str, Any]) -> AliadosEstado:
    en = valor.get("en")
    return AliadosEstado(
        habilitado=bool(valor.get("habilitado")),
        por=valor.get("por"),
        en=datetime.fromisoformat(en) if isinstance(en, str) else None,
    )


@router.get("/platform/tenants/{tenant_id}/aliados", response_model=AliadosEstado)
async def get_aliados_del_negocio(
    tenant_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
) -> AliadosEstado:
    _require_master(principal)
    valor = await aliados.estado(tenant_id)
    if valor is None:
        raise ApiError.not_found("Negocio no encontrado.")
    return _estado_out(valor)


@router.put("/platform/tenants/{tenant_id}/aliados", response_model=AliadosEstado)
async def put_aliados_del_negocio(
    tenant_id: uuid.UUID,
    payload: AliadosCambio,
    principal: Annotated[Principal, Depends(get_principal)],
) -> AliadosEstado:
    """Enciende o apaga los aliados. Apagar no borra nada: aliados y asignaciones se
    conservan para cuando se vuelva a encender."""
    _require_master(principal)
    try:
        valor = await aliados.fijar(tenant_id, habilitar=payload.habilitado, por=f"admin:{principal.admin.email}")
    except LookupError:
        raise ApiError.not_found("Negocio no encontrado.") from None
    return _estado_out(valor)


# ------------------------------------------------------------------ promociones
PROMOTION_TYPES = ("temporada", "volumen", "campaña")
# Mismos segmentos que `skills.classify_customer` (ADR-036).
PROMOTION_SEGMENTS = ("nuevo", "ocasional", "frecuente", "fiel", "inactivo")


class PromotionOut(BaseModel):
    id: uuid.UUID
    type: str
    rules: dict[str, Any]
    active: bool
    valid_from: datetime | None
    valid_to: datetime | None
    category_id: uuid.UUID | None
    product_id: uuid.UUID | None
    variant_id: uuid.UUID | None = None
    ally_id: uuid.UUID | None = None  # HU-CRM-03
    include_child_categories: bool = True
    eligible_segments: list[str] | None
    created_at: datetime | None = None


class PromotionSave(BaseModel):
    promotion_id: uuid.UUID | None = None
    type: str
    rules: dict[str, Any] = {}
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    category_id: uuid.UUID | None = None
    product_id: uuid.UUID | None = None
    variant_id: uuid.UUID | None = None
    # HU-CRM-03: si no viene, no cambia; `null` lo quita. Con aliado, la promoción aplica
    # solo si todos los productos del carrito son de ese aliado.
    ally_id: uuid.UUID | None = None
    include_child_categories: bool = True
    eligible_segments: list[str] | None = None
    active: bool | None = None


def _validate_promotion(payload: PromotionSave) -> None:
    """Validación semántica de la promoción.

    El formulario clásico solo validaba `required` y rangos HTML: una promoción
    de tipo `volumen` sin escalones, o con descuento fuera de rango, quedaba
    guardada y el motor la ignoraba en silencio.
    """
    if payload.type not in PROMOTION_TYPES:
        raise ApiError.bad_request(
            f"Tipo de promoción inválido: {payload.type}", "invalid_type"
        )
    if payload.valid_from and payload.valid_to and payload.valid_to <= payload.valid_from:
        raise ApiError.bad_request(
            "La vigencia termina antes de empezar.", "invalid_dates"
        )
    reglas = payload.rules or {}
    if not isinstance(reglas, dict):
        raise ApiError.bad_request("Las reglas deben ser un objeto.", "invalid_rules")
    pct = reglas.get("discount_pct")
    if pct is not None:
        try:
            pct_num = float(pct)
        except (TypeError, ValueError) as exc:
            raise ApiError.bad_request("El descuento debe ser un número.", "invalid_discount") from exc
        if not 0 <= pct_num <= 100:
            raise ApiError.bad_request(
                "El descuento debe estar entre 0 y 100.", "invalid_discount"
            )
    tiers = reglas.get("tiers")
    if tiers is not None:
        if not isinstance(tiers, list) or not tiers:
            raise ApiError.bad_request(
                "Los escalones de volumen deben ser una lista con al menos uno.",
                "invalid_tiers",
            )
        for tier in tiers:
            if not isinstance(tier, dict):
                raise ApiError.bad_request("Escalón de volumen inválido.", "invalid_tiers")
            try:
                minimo = int(tier.get("min"))
            except (TypeError, ValueError) as exc:
                raise ApiError.bad_request(
                    "Cada escalón necesita una cantidad mínima.", "invalid_tiers"
                ) from exc
            if minimo < 1:
                raise ApiError.bad_request(
                    "La cantidad mínima del escalón debe ser 1 o más.", "invalid_tiers"
                )
            if tier.get("max") is not None:
                try:
                    maximo = int(tier["max"])
                except (TypeError, ValueError) as exc:
                    raise ApiError.bad_request("Cantidad máxima inválida.", "invalid_tiers") from exc
                if maximo < minimo:
                    raise ApiError.bad_request(
                        "El máximo del escalón no puede ser menor que el mínimo.", "invalid_tiers"
                    )
            tpct = tier.get("discount_pct")
            if tpct is None and not str(tier.get("free_item_sku") or "").strip():
                raise ApiError.bad_request(
                    "Cada escalón necesita un descuento o un artículo de regalo.",
                    "invalid_tiers",
                )
            if tpct is not None:
                try:
                    tpct_num = float(tpct)
                except (TypeError, ValueError) as exc:
                    raise ApiError.bad_request("Descuento del escalón inválido.", "invalid_tiers") from exc
                if not 0 <= tpct_num <= 100:
                    raise ApiError.bad_request(
                        "El descuento del escalón debe estar entre 0 y 100.", "invalid_tiers"
                    )
    if payload.eligible_segments is not None:
        desconocidos = [s for s in payload.eligible_segments if s not in PROMOTION_SEGMENTS]
        if desconocidos:
            raise ApiError.bad_request(
                f"Segmento desconocido: {', '.join(desconocidos)}", "invalid_segments"
            )


def _promotion_out(p: Promotion) -> PromotionOut:
    return PromotionOut(
        id=p.id,
        type=p.type,
        rules=p.rules or {},
        active=bool(p.active),
        valid_from=p.valid_from,
        valid_to=p.valid_to,
        category_id=p.category_id,
        product_id=p.product_id,
        variant_id=p.variant_id,
        ally_id=p.ally_id,
        include_child_categories=bool(getattr(p, "include_child_categories", True)),
        eligible_segments=list(p.eligible_segments) if p.eligible_segments else None,
        created_at=p.created_at,
    )


@router.get("/promotions", response_model=list[PromotionOut])
async def list_promotions(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> list[PromotionOut]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    select(Promotion)
                    .where(Promotion.tenant_id == principal.tenant_id)
                    .order_by(Promotion.created_at.desc())
                )
            )
            .scalars()
            .all()
        )
    return [_promotion_out(p) for p in rows]


@router.post("/promotions", status_code=204)
async def save_promotion(
    payload: PromotionSave,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    tenant_id = principal.tenant_id
    _validate_promotion(payload)
    async with get_session() as session:
        resolved_category: uuid.UUID | None = None
        if payload.category_id is not None:
            category = await get_owned(session, Category, payload.category_id, tenant_id)
            if category is not None:
                resolved_category = category.id
        resolved_product: uuid.UUID | None = None
        if payload.product_id is not None:
            product = await get_owned(session, Product, payload.product_id, tenant_id)
            if product is not None:
                resolved_product = product.id
        cambia_aliado = "ally_id" in payload.model_fields_set
        resolved_ally = await _resolver_aliado(session, tenant_id, payload.ally_id) if cambia_aliado else None

        if payload.promotion_id is not None:
            promotion = await get_owned(session, Promotion, payload.promotion_id, tenant_id)
            if promotion is None:
                raise ApiError.not_found("Promoción no encontrada.")
            promotion.type = payload.type
            promotion.rules = payload.rules
            promotion.valid_from = payload.valid_from
            promotion.valid_to = payload.valid_to
            promotion.category_id = resolved_category
            promotion.product_id = resolved_product
            promotion.variant_id = payload.variant_id
            if cambia_aliado:
                promotion.ally_id = resolved_ally
            promotion.include_child_categories = payload.include_child_categories
            promotion.eligible_segments = payload.eligible_segments
            if payload.active is not None:
                promotion.active = payload.active
        else:
            session.add(
                Promotion(
                    type=payload.type,
                    rules=payload.rules,
                    valid_from=payload.valid_from,
                    valid_to=payload.valid_to,
                    category_id=resolved_category,
                    product_id=resolved_product,
                    variant_id=payload.variant_id,
                    ally_id=resolved_ally,
                    include_child_categories=payload.include_child_categories,
                    eligible_segments=payload.eligible_segments,
                    active=True if payload.active is None else payload.active,
                )
            )
    return Response(status_code=204)


@router.post("/promotions/{promotion_id}/toggle", status_code=204)
async def toggle_promotion(
    promotion_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    async with get_session() as session:
        promotion = await get_owned(session, Promotion, promotion_id, principal.tenant_id)
        if promotion is None:
            raise ApiError.not_found("Promoción no encontrada.")
        promotion.active = not promotion.active
    return Response(status_code=204)


# ------------------------------------------------------------------ pedidos
class OrderLine(BaseModel):
    name: str
    quantity: int
    unit_price: float
    id: uuid.UUID | None = Field(default=None, description="Identifica el renglón al devolver parte del pedido.")
    returned_quantity: int | None = Field(
        default=None, description="Unidades ya devueltas: quedan `quantity - returned_quantity`. Nulo en la lista de pedidos."
    )


class OrderOut(BaseModel):
    id: uuid.UUID
    public_order_number: str
    # HU-CRM-20: a quién pertenece el pedido (enlace a su ficha) y su nombre actual.
    customer_id: uuid.UUID
    customer_name: str | None = None
    total: float
    status: str
    payment_status: str
    payment_method: str
    delivery_method: str
    delivery_full_name: str | None
    delivery_address: str | None
    created_at: datetime | None
    line_items: list[OrderLine]
    # HU-MOS-01: de dónde viene el pedido y quién lo creó a mano (nulo si lo creó el agente).
    origin: str = "agente"
    created_by: uuid.UUID | None = None
    created_by_name: str | None = Field(default=None, description="Nombre de quien lo creó, para mostrar.")
    # HU-TDA-13: el pedido contra entrega de la tienda espera que el negocio lo confirme.
    awaiting_confirmation: bool = Field(
        default=False, description="El negocio debe confirmarlo o rechazarlo antes de `expires_at`; si no, vence."
    )
    can_reopen_and_confirm: bool = Field(
        default=False, description="Venció sin confirmarse: `POST /orders/{id}/confirm` con `reabrir` lo recupera si hay stock."
    )
    expires_at: datetime | None = Field(default=None, description="Hasta cuándo aparta stock un pedido de la tienda.")
    confirmed_at: datetime | None = None
    confirmed_by: uuid.UUID | None = None
    status_reason: str | None = Field(default=None, description="Por qué se canceló o venció.")
    # HU-MOS-02: cómo se pagó.
    paid_method: str | None = Field(default=None, description="Con qué se pagó, si se registró a mano; `payment_method` es lo acordado.")
    paid_reference: str | None = None
    paid_at: datetime | None = None
    cash_received: float | None = Field(default=None, description="Efectivo que entregó el cliente.")
    cash_change: float | None = Field(default=None, description="Cambio que se le devolvió. Lo calcula el servidor.")
    # HU-MOS-03: quién lo canceló, cuándo y por qué (`status_reason` es el texto para mostrar).
    cancel_reason: str | None = Field(default=None, description="Motivo del catálogo. Nulo si no se dio uno al cancelar.")
    cancelled_by: uuid.UUID | None = None
    cancelled_by_name: str | None = Field(default=None, description="Nombre de quien lo canceló, para mostrar.")
    cancelled_at: datetime | None = None


class OrderReturnLine(BaseModel):
    order_item_id: uuid.UUID
    quantity: int
    restocked: int | None = Field(
        description="Unidades que volvieron al inventario. Menos que `quantity` si se vendió sin stock; nulo si no se sabe cuántas salieron."
    )


class OrderReturnOut(BaseModel):
    id: uuid.UUID
    reason: str
    note: str | None
    amount: float = Field(description="Lo que el cliente pagó por lo devuelto, con el descuento del pedido. No es un reembolso.")
    created_by: uuid.UUID | None
    created_by_name: str | None = Field(default=None, description="Nombre de quien la registró, para mostrar.")
    created_at: datetime
    items: list[OrderReturnLine]


class OrderDetailOut(OrderOut):
    """Un pedido con el contacto de quien compró en la tienda. No va en la lista: solo hace falta para atenderlo."""

    buyer_phone: str | None = Field(default=None, description="Sin verificar: lo escribió el comprador.")
    buyer_email: str | None = None
    delivery_city: str | None = None
    customer_visible: bool = Field(
        default=True, description="`false`: comprador de la tienda sin compra confirmada; su ficha de cliente todavía no se abre."
    )
    returns: list[OrderReturnOut] = Field(default=[], description="Devoluciones, de la más antigua a la más reciente.")
    has_invoice: bool = Field(
        default=False,
        description="Tiene factura, emitida o en camino. Cancelar o devolver no la cambia: la nota crédito se hace por fuera. "
        "También es `false` si no se pudo consultar.",
    )


class OrderStatusUpdate(BaseModel):
    status: str
    motivo: str | None = Field(default=None, max_length=300, description="Por qué se cancela. Queda en `status_reason`.")

    @field_validator("motivo")
    @classmethod
    def _sin_blancos(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


class _ConMotivo(BaseModel):
    nota: str | None = Field(default=None, max_length=300, description="Obligatoria si el motivo es `otro`.")

    @field_validator("nota")
    @classmethod
    def _sin_blancos(cls, v: str | None) -> str | None:
        return (v or "").strip() or None


class CancelarPedidoIn(_ConMotivo):
    motivo: MotivoCancelacion | None = Field(default=None, description="Obligatorio.")


class RenglonDevueltoIn(BaseModel):
    order_item_id: uuid.UUID
    quantity: int = Field(ge=1, le=100_000)


class DevolucionIn(_ConMotivo):
    motivo: MotivoDevolucion | None = Field(default=None, description="Obligatorio.")
    items: list[RenglonDevueltoIn] = Field(min_length=1, max_length=200)


def _exigir_motivo(motivo: str | None, nota: str | None) -> None:
    if motivo is None:
        raise ApiError.bad_request("Elige el motivo.", "missing_reason", {"motivo": "Elige el motivo."})
    if motivo == "otro" and not nota:
        raise ApiError.bad_request("Escribe el motivo.", "missing_note", {"nota": "Escribe el motivo."})


class ConfirmarPedidoIn(BaseModel):
    reabrir: bool = Field(default=False, description="Si el pedido venció, volver a tomar su stock y confirmarlo.")


def _cobro_out(o: Order) -> dict[str, Any]:
    return {
        "paid_method": o.paid_method,
        "paid_reference": o.paid_reference,
        "paid_at": o.paid_at,
        "cash_received": float(o.cash_received) if o.cash_received is not None else None,
        "cash_change": float(o.cash_change) if o.cash_change is not None else None,
    }


def _order_out(
    o: Order, customer_name: str | None, line_items: list[OrderLine], personas: dict[uuid.UUID, str]
) -> OrderOut:
    confirmable = admite_confirmar(o) and o.confirmed_at is None
    return OrderOut(
        id=o.id,
        public_order_number=o.public_order_number,
        customer_id=o.customer_id,
        customer_name=customer_name,
        total=float(o.total or 0),
        status=o.status,
        payment_status=o.payment_status,
        payment_method=o.payment_method,
        delivery_method=o.delivery_method,
        delivery_full_name=o.delivery_full_name,
        delivery_address=o.delivery_address,
        created_at=o.created_at,
        line_items=line_items,
        origin=o.origin,
        created_by=o.created_by,
        created_by_name=personas.get(o.created_by) if o.created_by else None,
        awaiting_confirmation=confirmable and o.status == "abierto",
        can_reopen_and_confirm=confirmable
        and o.status == "expirado"
        and o.payment_status != "devuelto"
        and not sin_datos_del_comprador(o),
        expires_at=o.expires_at,
        confirmed_at=o.confirmed_at,
        confirmed_by=o.confirmed_by,
        status_reason=o.status_reason,
        cancel_reason=o.cancel_reason,
        cancelled_by=o.cancelled_by,
        cancelled_by_name=personas.get(o.cancelled_by) if o.cancelled_by else None,
        cancelled_at=o.cancelled_at,
        **_cobro_out(o),
    )


ORDERS_DEFAULT_LIMIT = 200
ORDERS_MAX_LIMIT = 200


def _like_literal(texto: str) -> str:
    """Patrón `%texto%` que trata `%`, `_` y `\\` del usuario como texto literal."""
    escapado = texto.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escapado}%"


@router.get(
    "/orders",
    response_model=list[OrderOut],
    responses={
        200: {
            "headers": {
                "X-Total-Count": {
                    "description": "Total de pedidos que coinciden con los filtros (sin paginar).",
                    "schema": {"type": "integer"},
                }
            }
        }
    },
)
async def list_orders(
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
    response: Response,
    estado: Annotated[str | None, Query(description="Estado del pedido.")] = None,
    pago: Annotated[str | None, Query(description="Estado del pago: pendiente, en_revision, pagado, rechazado o devuelto.")] = None,
    q: Annotated[
        str | None,
        Query(max_length=120, description="Número de pedido o nombre del cliente."),
    ] = None,
    customer_id: Annotated[uuid.UUID | None, Query(description="Solo los pedidos de este cliente.")] = None,
    limit: Annotated[int, Query(ge=1, le=ORDERS_MAX_LIMIT)] = ORDERS_DEFAULT_LIMIT,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> list[OrderOut]:
    """Pedidos del negocio, del más reciente al más antiguo (HU-CRM-20).

    Conserva la forma de lista (la consumen el panel y la APK); el total de los que coinciden
    con los filtros viaja en la cabecera `X-Total-Count`.
    """

    if estado is not None and estado not in ORDER_STATUSES:
        raise ApiError.bad_request(
            f"Estado inválido: {estado}. Válidos: {', '.join(ORDER_STATUSES)}",
            "invalid_status",
        )
    if pago is not None and pago not in PAYMENT_STATUSES:
        raise ApiError.bad_request(
            f"Estado de pago inválido: {pago}. Válidos: {', '.join(PAYMENT_STATUSES)}",
            "invalid_payment_status",
        )
    tenant_id = principal.tenant_id
    texto = (q or "").strip()
    async with get_session() as session:
        filtros = [Order.tenant_id == tenant_id, Order.deleted_at.is_(None)]
        if estado is not None:
            filtros.append(Order.status == estado)
        if pago is not None:
            filtros.append(Order.payment_status == pago)
        if customer_id is not None:
            filtros.append(Order.customer_id == customer_id)
        if texto:
            patron = _like_literal(texto)
            filtros.append(
                or_(
                    Order.public_order_number.ilike(patron, escape="\\"),
                    Order.delivery_full_name.ilike(patron, escape="\\"),
                    Order.customer_id.in_(
                        select(Customer.id).where(
                            Customer.tenant_id == tenant_id,
                            Customer.name.ilike(patron, escape="\\"),
                        )
                    ),
                )
            )
        total = (
            await session.execute(select(func.count()).select_from(Order).where(*filtros))
        ).scalar_one()
        orders = (
            (
                await session.execute(
                    select(Order)
                    .where(*filtros)
                    .order_by(Order.created_at.desc(), Order.id.desc())
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        order_ids = [o.id for o in orders]
        items = (
            (
                await session.execute(
                    select(OrderItem).where(
                        OrderItem.tenant_id == tenant_id, OrderItem.order_id.in_(order_ids)
                    )
                )
            )
            .scalars()
            .all()
            if order_ids
            else []
        )
        variants = (
            (
                await session.execute(
                    select(ProductVariant, Product)
                    .join(Product, Product.id == ProductVariant.product_id)
                    .where(
                        ProductVariant.tenant_id == tenant_id,
                        Product.tenant_id == tenant_id,
                        Product.deleted_at.is_(None),
                        ProductVariant.id.in_(list({i.variant_id for i in items})),
                    )
                )
            ).all()
            if items
            else []
        )
        customer_ids = {o.customer_id for o in orders}
        nombres = (
            dict(
                (
                    await session.execute(
                        select(Customer.id, Customer.name).where(
                            Customer.tenant_id == tenant_id, Customer.id.in_(customer_ids)
                        )
                    )
                ).all()
            )
            if customer_ids
            else {}
        )
        personas = await nombres_de_personas(session, (i for o in orders for i in (o.created_by, o.cancelled_by)))

    response.headers["X-Total-Count"] = str(total)
    name_by_variant = {v.id: p.name for v, p in variants}
    items_by_order: dict[str, list[OrderLine]] = {}
    for i in items:
        items_by_order.setdefault(str(i.order_id), []).append(
            OrderLine(
                name=name_by_variant.get(i.variant_id, "Producto"),
                quantity=i.quantity,
                unit_price=float(i.unit_price or 0),
                id=i.id,
            )
        )

    return [_order_out(o, nombres.get(o.customer_id), items_by_order.get(str(o.id), []), personas) for o in orders]


# --------------------------------------------------------- pedido de mostrador (HU-MOS-01, ADR-0230)
METODOS_MOSTRADOR = ("efectivo", "datafono", "transferencia")
from core.shared.cliente_mostrador import CLIENTE_MOSTRADOR_EXTERNAL_ID  # noqa: E402


class MostradorItemIn(BaseModel):
    model_config = ConfigDict(extra="forbid")  # nunca se aceptan precios ni totales del cliente

    variant_id: uuid.UUID
    quantity: int = Field(ge=1, le=100_000)


class MostradorClienteIn(BaseModel):
    """Cliente del pedido: uno existente, uno nuevo (nombre y teléfono o correo) o ninguno (genérico)."""

    model_config = ConfigDict(extra="forbid")

    customer_id: uuid.UUID | None = None
    name: str | None = Field(default=None, max_length=120)
    phone: str | None = Field(default=None, max_length=40)
    email: str | None = Field(default=None, max_length=254)


class OrderCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[MostradorItemIn] = Field(min_length=1, max_length=100)
    customer: MostradorClienteIn = Field(default_factory=MostradorClienteIn)
    payment_method: Literal["efectivo", "datafono", "transferencia"] = "efectivo"
    delivery_method: Literal["recoger_en_tienda", "domicilio"] = "recoger_en_tienda"
    discount: Decimal = Field(default=Decimal("0"), ge=0, max_digits=12, decimal_places=2)
    # El cajero confirma vender sin stock; solo vale si el negocio activó `vender_sin_stock`.
    sell_without_stock: bool = False


async def _contacto_al_perfil(
    session: Any, tenant_id: uuid.UUID, cliente: Customer, telefono: str | None, correo: str | None, nombre: str | None = None
) -> None:
    """Guarda en el perfil el teléfono y el correo que escribió el cajero. Lo que el cliente ya tenía no se pisa."""
    from core.memory import facts

    actuales = cliente.attributes or {}
    valores = {"name": nombre, "phone": telefono, "email": correo}
    faltan = {k: v for k, v in valores.items() if v and not actuales.get(k)}
    if faltan:
        await facts.escribir_hechos(
            session, tenant_id=tenant_id, customer_id=cliente.id, namespace=facts.PERFIL, valores=faltan, source="human"
        )


async def _completar_contacto(session: Any, tenant_id: uuid.UUID, cliente: Customer, telefono: str | None, correo: str | None) -> None:
    """Como `_contacto_al_perfil`, pero sin el dato que ya identifica a otro cliente del negocio."""
    from core.leads.alta import cliente_por_contacto

    async def suyo(tel: str | None, mail: str | None) -> bool:
        otro = await cliente_por_contacto(session, tenant_id, tel, mail)
        return otro is None or otro.id == cliente.id

    await _contacto_al_perfil(
        session, tenant_id, cliente, telefono if await suyo(telefono, None) else None, correo if await suyo(None, correo) else None
    )


async def _cliente_de_mostrador(session: Any, tenant_id: uuid.UUID, c: MostradorClienteIn) -> uuid.UUID:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    from core.leads.alta import cliente_por_contacto

    if c.customer_id is not None:
        existe = (
            await session.execute(
                select(Customer.id).where(
                    Customer.tenant_id == tenant_id,
                    Customer.id == c.customer_id,
                    Customer.deleted_at.is_(None),
                    Customer.provisional.is_(False),
                )
            )
        ).scalar_one_or_none()
        if existe is None:
            raise ApiError.bad_request("El cliente no existe.", "cliente_invalido", {"customer.customer_id": "No existe."})
        return existe
    nombre = (c.name or "").strip() or None
    telefono = (c.phone or "").strip() or None
    correo = (c.email or "").strip().lower() or None
    if nombre or telefono or correo:
        if not nombre or not (telefono or correo):
            raise ApiError.bad_request(
                "Para crear un cliente indica el nombre y un teléfono o un correo.",
                "cliente_incompleto",
                {"customer.name": "Obligatorio con teléfono o correo."},
            )
        if any((x or "").startswith("mostrador:") for x in (telefono, correo)):
            raise ApiError.bad_request("Teléfono o correo inválido.", "cliente_invalido", {"customer.phone": "Inválido."})
        cliente = await cliente_por_contacto(session, tenant_id, telefono, correo)
        if cliente is not None:
            await _completar_contacto(session, tenant_id, cliente, telefono, correo)
            return cliente.id
        nuevo = Customer(
            tenant_id=tenant_id,
            channel="manual",
            # Sin `contact_phone`: ese campo solo lo escribe un canal que verificó el número (ADR-0179 §7);
            # el teléfono queda como `external_id` y por ahí lo encuentra `cliente_por_contacto`.
            external_id=correo or telefono or f"manual:{uuid.uuid4()}",
            name=nombre,
        )
        # Dos cajeros a la vez con el mismo contacto: gana el primero y el otro lo reutiliza.
        async with session.begin_nested():
            try:
                session.add(nuevo)
                await session.flush()
                creado = True
            except IntegrityError:
                creado = False
        if creado:
            await _contacto_al_perfil(session, tenant_id, nuevo, telefono, correo, nombre)
            return nuevo.id
        existente = await cliente_por_contacto(session, tenant_id, telefono, correo)
        if existente is None:
            raise ApiError.bad_request("No se pudo crear el cliente.", "cliente_invalido")
        await _completar_contacto(session, tenant_id, existente, telefono, correo)
        return existente.id
    # Genérico «mostrador / sin datos»: uno por negocio, sin carrera entre dos cajeros (ON CONFLICT).
    await session.execute(
        pg_insert(Customer)
        .values(tenant_id=tenant_id, channel="manual", external_id=CLIENTE_MOSTRADOR_EXTERNAL_ID, name="Mostrador")
        .on_conflict_do_nothing(
            index_elements=["tenant_id", "channel", "external_id"], index_where=Customer.deleted_at.is_(None)
        )
    )
    return (
        await session.execute(
            select(Customer.id).where(
                Customer.tenant_id == tenant_id,
                Customer.channel == "manual",
                Customer.external_id == CLIENTE_MOSTRADOR_EXTERNAL_ID,
                Customer.deleted_at.is_(None),
            )
        )
    ).scalar_one()


def _huella(payload: OrderCreateIn) -> str:
    import hashlib

    return hashlib.sha256(payload.model_dump_json().encode()).hexdigest()


async def _pedido_out(session: Any, tenant_id: uuid.UUID, order: Order) -> OrderOut:
    filas = (
        await session.execute(
            select(OrderItem, Product.name)
            .join(ProductVariant, ProductVariant.id == OrderItem.variant_id)
            .join(Product, Product.id == ProductVariant.product_id)
            .where(
                OrderItem.order_id == order.id,
                OrderItem.tenant_id == tenant_id,
                ProductVariant.tenant_id == tenant_id,
                Product.tenant_id == tenant_id,
            )
            .order_by(OrderItem.id)
        )
    ).all()
    nombre = (
        await session.execute(select(Customer.name).where(Customer.id == order.customer_id, Customer.tenant_id == tenant_id))
    ).scalar_one_or_none()
    ya_devueltas = await devueltas(session, tenant_id, [i.id for i, _ in filas])
    lineas = [
        OrderLine(
            name=n, quantity=i.quantity, unit_price=float(i.unit_price or 0), id=i.id, returned_quantity=ya_devueltas.get(i.id, 0)
        )
        for i, n in filas
    ]
    personas = await nombres_de_personas(session, (order.created_by, order.cancelled_by))
    return _order_out(order, nombre, lineas, personas)


@router.post(
    "/orders",
    response_model=OrderOut,
    status_code=201,
    responses={
        200: {"model": OrderOut, "description": "Reintento con la misma `Idempotency-Key`: devuelve el pedido ya creado."},
        400: {"description": "Producto, cliente o descuento inválidos (`producto_invalido`, `cliente_invalido`, `cliente_incompleto`, `descuento_invalido`)."},
        409: {"description": "`sin_stock` o `idempotency_key_en_uso`."},
    },
)
async def create_counter_order(
    payload: OrderCreateIn,
    response: Response,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> OrderOut:
    """Pedido de mostrador (HU-MOS-01): precios y totales salen del catálogo en el servidor, el stock se
    descuenta por la puerta única (`stock.descontar`) y el pedido nace `abierto` con pago `pendiente`.
    Con la misma `Idempotency-Key` y el mismo contenido devuelve el pedido ya creado (200)."""
    from sqlalchemy import text

    from core.plugin_manager import plugin_manager

    from .models import Order as OrderModel

    tenant_id = principal.tenant_id
    clave = f"mostrador:{idempotency_key}"
    huella = _huella(payload)
    config = await plugin_manager.load_config("pack_commerce")
    vender_sin_stock = bool(getattr(config, "vender_sin_stock", False)) and payload.sell_without_stock

    async def _existente(session: Any) -> OrderOut | None:
        previo = (
            await session.execute(
                select(OrderModel).where(OrderModel.tenant_id == tenant_id, OrderModel.idempotency_key == clave)
            )
        ).scalar_one_or_none()
        if previo is None:
            return None
        guardada = (
            await session.execute(
                text("select custom->>'huella' from pack_commerce_orders where id = :i and tenant_id = :t"),
                {"i": previo.id, "t": tenant_id},
            )
        ).scalar()
        if guardada != huella:
            raise ApiError(409, "idempotency_key_en_uso", "Esa clave ya se usó con otro contenido.")
        response.status_code = 200
        return await _pedido_out(session, tenant_id, previo)

    try:
        async with get_session() as session:
            ya = await _existente(session)
            if ya is not None:
                return ya
            # Renglones: variantes del negocio (nunca de otro), precio del catálogo, mismo variant sumado.
            pedidas: dict[uuid.UUID, int] = {}
            for it in payload.items:
                pedidas[it.variant_id] = pedidas.get(it.variant_id, 0) + it.quantity
            variantes = {
                v.id: v
                for v in (
                    await session.execute(
                        select(ProductVariant).where(
                            ProductVariant.tenant_id == tenant_id,
                            ProductVariant.id.in_(list(pedidas)),
                            ProductVariant.active.is_(True),
                        )
                    )
                ).scalars()
            }
            faltan = [str(v) for v in pedidas if v not in variantes]
            if faltan:
                raise ApiError.bad_request(
                    "Hay productos que no existen o están inactivos.", "producto_invalido", {"items": ", ".join(faltan)}
                )
            subtotal = sum((Decimal(str(variantes[v].price)) * q for v, q in pedidas.items()), Decimal("0"))
            if payload.discount > subtotal:
                raise ApiError.bad_request(
                    "El descuento no puede superar el subtotal.", "descuento_invalido", {"discount": "Supera el subtotal."}
                )
            customer_id = await _cliente_de_mostrador(session, tenant_id, payload.customer)
            from .foto_pedido import descripcion_de_variante

            descontados: dict[uuid.UUID, int] = {}
            try:
                for vid in sorted(pedidas, key=str):  # orden fijo: sin bloqueos cruzados
                    descontados[vid] = await stock.descontar(session, vid, pedidas[vid], permitir_faltante=vender_sin_stock)
            except stock.SinStock as exc:
                # Un reintento en paralelo con el original (stock justo) debe recibir el pedido, no un 409.
                await session.rollback()
                ya = await _existente(session)
                if ya is not None:
                    return ya
                raise ApiError(
                    409,
                    "sin_stock",
                    "No hay stock suficiente.",
                    details={"variant_id": str(exc.variant_id), "pedido": exc.pedido, "disponible": exc.disponible},
                ) from exc
            order_seq, numero = await stock.asignar_numero(session, config)
            order = OrderModel(
                customer_id=customer_id,
                conversation_id=None,
                origin="mostrador",
                created_by=principal.admin.id,
                discount=payload.discount,
                payment_method=payload.payment_method,
                payment_status="pendiente",
                delivery_method=payload.delivery_method,
                total=subtotal - payload.discount,
                idempotency_key=clave,
                order_seq=order_seq,
                public_order_number=numero,
                status="abierto",
            )
            session.add(order)
            await session.flush()
            await session.execute(
                text("update pack_commerce_orders set custom = custom || jsonb_build_object('huella', cast(:h as text)) where id = :i and tenant_id = :t"),
                {"h": huella, "i": order.id, "t": tenant_id},
            )
            for vid, q in pedidas.items():
                session.add(
                    OrderItem(
                        order_id=order.id,
                        variant_id=vid,
                        quantity=q,
                        unit_price=variantes[vid].price,
                        description=await descripcion_de_variante(session, vid, tenant_id),
                        stock_descontado=descontados[vid],
                    )
                )
            await session.flush()
            out = await _pedido_out(session, tenant_id, order)
        response.status_code = 201
        return out
    except IntegrityError:
        # Carrera con la misma clave: gana el primero y este devuelve el mismo pedido.
        async with get_session() as session:
            ya = await _existente(session)
        if ya is None:
            raise
        return ya


@router.get("/orders/{order_id}", response_model=OrderDetailOut)
async def ver_pedido(
    order_id: uuid.UUID, principal: Annotated[Principal, Depends(require("pack_commerce"))]
) -> OrderDetailOut:
    """El detalle de un pedido."""
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, principal.tenant_id)
        if order is None:
            raise ApiError.not_found("Pedido no encontrado.")
        detalle = await _detalle_out(session, principal.tenant_id, order)
    return await _con_factura(detalle)


async def _detalle_out(session: Any, tenant_id: uuid.UUID, order: Order) -> OrderDetailOut:
    base = await _pedido_out(session, tenant_id, order)
    provisional = (
        await session.execute(
            select(Customer.provisional).where(Customer.id == order.customer_id, Customer.tenant_id == tenant_id)
        )
    ).scalar_one_or_none()
    return OrderDetailOut(
        **base.model_dump(),
        buyer_phone=order.buyer_phone,
        buyer_email=order.buyer_email,
        delivery_city=order.delivery_city,
        customer_visible=not provisional,
        returns=await _devoluciones_out(session, tenant_id, order.id),
    )


async def _devoluciones_out(session: Any, tenant_id: uuid.UUID, order_id: uuid.UUID) -> list[OrderReturnOut]:
    filas = (
        await session.execute(
            select(OrderReturn, OrderReturnItem)
            .join(OrderReturnItem, OrderReturnItem.return_id == OrderReturn.id)
            .where(OrderReturn.tenant_id == tenant_id, OrderReturnItem.tenant_id == tenant_id, OrderReturn.order_id == order_id)
            .order_by(OrderReturn.created_at, OrderReturn.id, OrderReturnItem.id)
        )
    ).all()
    personas = await nombres_de_personas(session, (d.created_by for d, _ in filas))
    salida: dict[uuid.UUID, OrderReturnOut] = {}
    for d, renglon in filas:
        if d.id not in salida:
            salida[d.id] = OrderReturnOut(
                id=d.id, reason=d.reason, note=d.note, amount=float(d.amount), created_by=d.created_by,
                created_by_name=personas.get(d.created_by) if d.created_by else None, created_at=d.created_at, items=[],
            )
        salida[d.id].items.append(
            OrderReturnLine(
                order_item_id=renglon.order_item_id,
                quantity=renglon.quantity,
                restocked=renglon.restocked,
            )
        )
    return list(salida.values())


async def _con_factura(detalle: OrderDetailOut) -> OrderDetailOut:
    """Con la transacción del pedido ya cerrada: la consulta abre otra conexión."""
    from core.datos_cliente.documento import documento_del_pedido

    documento = await documento_del_pedido(detalle.id)
    return detalle.model_copy(update={"has_invoice": documento is not None and documento.tipo == "factura"})


@router.post("/orders/{order_id}/status", status_code=204)
async def update_order_status(
    order_id: uuid.UUID,
    payload: OrderStatusUpdate,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> Response:
    from core.shared.audit import record_audit

    if payload.status not in ORDER_STATUSES:
        raise ApiError.bad_request(
            f"Estado inválido: {payload.status}. Válidos: {', '.join(ORDER_STATUSES)}",
            "invalid_status",
        )
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, principal.tenant_id, bloquear=True)
        if order is None:
            raise ApiError.not_found("Pedido no encontrado.")
        antes = order.status
        try:
            await cambiar_estado(
                session, order, payload.status, actor=getattr(principal.admin, "id", None), motivo=payload.motivo
            )
        except EstadoNoPermitido as exc:
            raise ApiError(409, exc.code, exc.mensaje) from exc
        cancelado = order.status == "cancelado" and antes != "cancelado"
    if cancelado:
        await record_audit(
            f"admin:{getattr(principal.admin, 'email', '')}",
            "pedido.cancelar",
            input_data={"order_id": str(order_id), "antes": antes, "con_motivo": bool(payload.motivo)},
        )
    return Response(status_code=204)


@router.post(
    "/orders/{order_id}/cancel",
    response_model=OrderDetailOut,
    responses={
        400: {"description": "`missing_reason` o `missing_note`, con el campo en `fields`."},
        409: {"description": "`order_closed`, `order_delivered` (registra una devolución) o `idempotency_key_en_uso`."},
    },
)
async def cancelar_pedido(
    order_id: uuid.UUID,
    payload: CancelarPedidoIn,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> OrderDetailOut:
    """Cancela un pedido sin entregar (HU-MOS-03): guarda quién, cuándo y por qué, y sus productos vuelven al inventario
    una sola vez. No devuelve dinero ni cambia la factura. Repetirlo con la misma `Idempotency-Key` no cambia nada."""
    from core.shared.audit import record_audit

    _exigir_motivo(payload.motivo, payload.nota)
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, principal.tenant_id, bloquear=True)
        if order is None:
            raise ApiError.not_found("Pedido no encontrado.")
        antes = order.status
        try:
            nuevo = await cancelar(
                session,
                order,
                payload.motivo,  # type: ignore[arg-type]
                nota=payload.nota,
                actor=getattr(principal.admin, "id", None),
                clave=idempotency_key,
            )
        except EstadoNoPermitido as exc:
            raise ApiError(409, exc.code, exc.mensaje) from exc
        await session.flush()
        detalle = await _detalle_out(session, principal.tenant_id, order)
    if nuevo:
        await record_audit(
            f"admin:{getattr(principal.admin, 'email', '')}",
            "pedido.cancelar",
            input_data={"order_id": str(order_id), "antes": antes, "con_motivo": True, "motivo": payload.motivo},
        )
    return await _con_factura(detalle)


@router.post(
    "/orders/{order_id}/returns",
    response_model=OrderDetailOut,
    responses={
        400: {
            "description": "`missing_reason`, `missing_note`, `invalid_item` o `return_exceeds_quantity`, con el campo o el renglón en `fields`."
        },
        409: {"description": "`order_closed`, `not_returnable` (falta pagarlo o, si es contra entrega, entregarlo) o `idempotency_key_en_uso`."},
    },
)
async def devolver_pedido(
    order_id: uuid.UUID,
    payload: DevolucionIn,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=8, max_length=128)],
) -> OrderDetailOut:
    """Devuelve parte de un pedido pagado o, si es contra entrega, entregado (HU-MOS-03): las unidades vuelven al inventario y la devolución
    queda en el pedido con su valor. El pedido conserva su estado, su pago y su factura; no se devuelve dinero. Repetirlo
    con la misma `Idempotency-Key` no cambia nada."""
    from core.shared.audit import record_audit

    _exigir_motivo(payload.motivo, payload.nota)
    cantidades: dict[uuid.UUID, int] = {}
    for item in payload.items:
        cantidades[item.order_item_id] = cantidades.get(item.order_item_id, 0) + item.quantity
    devolucion = None
    try:
        async with get_session() as session:
            order = await pedido_vivo(session, order_id, principal.tenant_id, bloquear=True)
            if order is None:
                raise ApiError.not_found("Pedido no encontrado.")
            contenido = huella(order_id, cantidades, str(payload.motivo), payload.nota)
            if not await ya_registrada(session, principal.tenant_id, idempotency_key, contenido):
                devolucion = await devolver(
                    session,
                    order,
                    cantidades,
                    motivo=payload.motivo,  # type: ignore[arg-type]
                    nota=payload.nota,
                    actor=getattr(principal.admin, "id", None),
                    clave=idempotency_key,
                )
            detalle = await _detalle_out(session, principal.tenant_id, order)
    except EstadoNoPermitido as exc:
        raise ApiError(409, exc.code, exc.mensaje) from exc
    except DevolucionInvalida as exc:
        raise ApiError.bad_request(exc.mensaje, exc.code, exc.campos) from exc
    except IntegrityError as exc:  # la misma clave, a la vez, en otro pedido
        if "uq_pack_commerce_order_returns_idem" not in str(exc.orig):
            raise
        raise ApiError(409, "idempotency_key_en_uso", "Esa clave ya se usó con otro contenido.") from exc
    if devolucion is not None:
        await record_audit(
            f"admin:{getattr(principal.admin, 'email', '')}",
            "pedido.devolver",
            input_data={
                "order_id": str(order_id),
                "return_id": str(devolucion.id),
                "motivo": payload.motivo,
                "unidades": sum(cantidades.values()),
                "valor": float(devolucion.amount),
            },
        )
    return await _con_factura(detalle)


@router.post(
    "/orders/{order_id}/confirm",
    response_model=OrderOut,
    responses={
        409: {"description": "`order_expired`, `order_closed`, `out_of_stock`, `already_refunded` o `confirmation_not_needed`."}
    },
)
async def confirmar_pedido(
    order_id: uuid.UUID,
    payload: ConfirmarPedidoIn,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
) -> OrderOut:
    """El negocio acepta un pedido contra entrega de la tienda: ya no vence y se puede despachar (HU-TDA-13).
    Repetirlo no cambia quién lo confirmó. Uno vencido responde 409 `order_expired`; con `reabrir` vuelve a tomar su
    stock y queda confirmado, o responde 409 `out_of_stock` sin cambiar nada."""
    from core.shared.audit import record_audit

    async with get_session() as session:
        order = await pedido_vivo(session, order_id, principal.tenant_id, bloquear=True)
        if order is None:
            raise ApiError.not_found("Pedido no encontrado.")
        antes = order.status
        try:
            nuevo = await confirmar(
                session, order, actor=getattr(principal.admin, "id", None), reabrir=payload.reabrir
            )
        except EstadoNoPermitido as exc:
            raise ApiError(409, exc.code, exc.mensaje) from exc
        await session.flush()
        salida = await _pedido_out(session, principal.tenant_id, order)
    if nuevo:
        await record_audit(
            f"admin:{getattr(principal.admin, 'email', '')}",
            "pedido.confirmar",
            input_data={"order_id": str(order_id), "antes": antes, "reabrir": payload.reabrir},
            output_data={"status": salida.status},
        )
    return salida


# El cuerpo es el del core (ADR-0193): un solo schema `SeguimientoHechoIn` para la ruta nueva y este alias.
from core.api.routers.leads import SeguimientoHechoIn  # noqa: E402


@router.post("/leads/{customer_id}/seguimiento/hecho", status_code=204)
async def seguimiento_hecho(
    customer_id: uuid.UUID,
    payload: SeguimientoHechoIn,
    principal: Annotated[Principal, Depends(require("leads", write=True))],
) -> Response:
    """Alias de `POST /api/v1/admin/leads/{customer_id}/seguimiento/hecho` (el lead es del core desde ADR-0193): lo
    siguen usando el panel y la APK instalados."""
    from core.leads import servicio as leads_core

    async with get_session() as session:
        try:
            await leads_core.marcar_seguimiento_hecho(
                session,
                principal.tenant_id,
                customer_id,
                siguiente_en=payload.siguiente_en,
                siguiente_nota=payload.siguiente_nota,
                excluir_canal=TEST_CHANNEL,
            )
        except leads_core.ClienteSinLead as exc:
            raise ApiError.not_found(str(exc)) from exc
        except ValueError as exc:
            raise ApiError.bad_request(str(exc), code="datos_invalidos") from exc
    return Response(status_code=204)


class ImportResult(BaseModel):
    created: int
    # HU-CRM-03: nombres de la columna `aliado` que no corresponden a ningún aliado (la fila
    # se crea sin aliado). Vacío si los aliados están apagados.
    unknown_allies: list[str] = []


@router.post("/products/import", response_model=ImportResult, status_code=201)
async def import_products_csv(
    file: Annotated[UploadFile, File()],
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
    # HU-CRM-03: aliado de las filas sin columna `aliado` (o con ella vacía).
    ally_id: Annotated[uuid.UUID | None, Form()] = None,
) -> ImportResult:
    """Importa productos desde un CSV (columnas `name` y `price`, paridad con el clásico).

    Opcionales: `description`, `sku`, `stock` e `image_url` (HU-CRM-01; una URL que no sea
    https se ignora y el producto se crea sin foto)."""
    import csv
    import io

    contenido = (await file.read()).decode("utf-8", errors="ignore")
    filas = list(csv.DictReader(io.StringIO(contenido)))
    if not filas or "name" not in filas[0] or "price" not in filas[0]:
        raise ApiError.bad_request("CSV inválido: requiere columnas name y price", "invalid_csv")

    creados = 0
    desconocidos: list[str] = []
    async with get_session() as session:
        aliado_por_defecto = await _resolver_aliado(session, principal.tenant_id, ally_id)
        aliado_por_nombre: dict[str, uuid.UUID] = {}
        con_aliados = "aliado" in filas[0] and await aliados.habilitados(principal.tenant_id)
        if con_aliados:
            aliado_por_nombre = {
                a.name.strip().lower(): a.id
                for a in (
                    await session.execute(
                        select(Ally).where(Ally.tenant_id == principal.tenant_id, Ally.deleted_at.is_(None))
                    )
                ).scalars()
            }
        for fila in filas:
            nombre = str(fila.get("name") or "").strip()
            if not nombre:
                continue
            try:
                precio = Decimal(str(fila.get("price") or "0").replace(",", "").strip())
            except Exception:
                continue
            try:
                foto = _image_url_valida(str(fila.get("image_url") or "")[:IMAGE_URL_MAX + 1])
            except ValueError:
                foto = None
            if foto and len(foto) > IMAGE_URL_MAX:
                foto = None
            aliado_fila = aliado_por_defecto
            nombre_aliado = str(fila.get("aliado") or "").strip()
            if con_aliados and nombre_aliado:
                aliado_fila = aliado_por_nombre.get(nombre_aliado.lower())
                if aliado_fila is None and nombre_aliado not in desconocidos:
                    desconocidos.append(nombre_aliado)
            producto = Product(
                name=nombre,
                description=str(fila.get("description") or "").strip(),
                category_id=None,
                image_url=foto or None,
                ally_id=aliado_fila,
            )
            session.add(producto)
            await session.flush()
            variante = ProductVariant(
                product_id=producto.id,
                sku=str(fila.get("sku") or "").strip() or f"SKU-{producto.id.hex[:8]}",
                price=precio,
            )
            session.add(variante)
            await session.flush()
            try:
                stock = int(str(fila.get("stock") or "0").strip() or 0)
            except ValueError:
                stock = 0
            session.add(Inventory(variant_id=variante.id, stock_quantity=stock))
            producto.has_variants = False
            creados += 1
    return ImportResult(created=creados, unknown_allies=desconocidos[:50])


# ------------------------------------------------------------------ comprobantes (SPEC-48, HU-COM-22)
class ComprobanteOut(BaseModel):
    id: uuid.UUID
    status: Literal["pagado", "en_revision", "rechazado"]
    image_url: str | None = Field(description="URL firmada de vida corta; `null` si la imagen no está.")
    extracted: dict[str, Any] = Field(description="Lo que leyó la visión: monto, fecha, estado, banco, cuenta (últimos 4)…")
    match: dict[str, Any] = Field(description="Resultado de la comparación con el pedido y sus motivos.")
    reviewed_at: datetime | None
    review_note: str | None
    created_at: datetime


class ComprobantesOut(BaseModel):
    order_id: uuid.UUID
    payment_status: str
    payment_method: str
    payment_status_changed_at: datetime | None
    payment_status_reason: str | None
    items: list[ComprobanteOut]
    paid_method: str | None = Field(default=None, description="Con qué se pagó, si se registró a mano; `payment_method` es lo acordado.")
    paid_reference: str | None = None
    paid_at: datetime | None = None
    cash_received: float | None = Field(default=None, description="Efectivo que entregó el cliente.")
    cash_change: float | None = Field(default=None, description="Cambio que se le devolvió. Lo calcula el servidor.")


class EstadoDePagoIn(BaseModel):
    accion: Accion = Field(
        description="`confirmar`: el comprobante en revisión es válido. `rechazar`: no lo es. "
        "`marcar_pagado`: el pago se verificó por fuera (sin comprobante). Para un pago en revisión, con `nota` "
        "obligatoria: `aceptar_pago` lo da por bueno y reabre el pedido si estaba cerrado; `registrar_devolucion` "
        "anota que el dinero se devolvió (también en un pedido pagado y cancelado) y cancela el pedido abierto; "
        "`no_llego` deja el pago rechazado.",
    )
    proof_id: uuid.UUID | None = Field(default=None, description="Comprobante que se confirma o rechaza.")
    nota: str = Field(default="", max_length=300)
    metodo: MetodoCobrado | None = Field(
        default=None,
        description="Cómo pagó el cliente. Solo con `marcar_pagado`, sin `proof_id` y con la cabecera `Idempotency-Key`.",
    )
    referencia: str = Field(
        default="", max_length=120, description="Número del recibo o de la transferencia. Obligatoria si no es efectivo."
    )
    recibido: Decimal | None = Field(
        default=None, ge=0, max_digits=12, decimal_places=2, description="Lo que entregó el cliente. Obligatorio en efectivo."
    )


def _leer_cobro(payload: EstadoDePagoIn, clave: str | None) -> Cobro | None:
    referencia = payload.referencia.strip() or None
    if payload.metodo is None:
        if referencia or payload.recibido is not None:
            raise ApiError.bad_request("Indica cómo pagó el cliente.", "missing_method", {"metodo": "Obligatorio."})
        return None
    if payload.accion != "marcar_pagado" or payload.proof_id is not None:
        raise ApiError.bad_request("El método solo se indica al marcar pagado un pedido sin comprobante.", "invalid_method")
    if clave is None:
        raise ApiError.bad_request("Falta la cabecera `Idempotency-Key`.", "missing_idempotency_key")
    if payload.metodo == "efectivo":
        if payload.recibido is None:
            raise ApiError.bad_request("Escribe el valor recibido.", "missing_cash", {"recibido": "Obligatorio en efectivo."})
    elif payload.recibido is not None:
        raise ApiError.bad_request("El valor recibido solo aplica en efectivo.", "invalid_cash", {"recibido": "Solo en efectivo."})
    elif referencia is None:
        raise ApiError.bad_request("Escribe la referencia del pago.", "missing_reference", {"referencia": "Obligatoria."})
    return Cobro(metodo=payload.metodo, clave=clave, referencia=referencia, recibido=payload.recibido)


def _comprobante_out(p: Any, carpeta: str | None) -> ComprobanteOut:
    # Solo se firma un archivo de la carpeta de medios de ESTE negocio (auditor multitenant): una
    # key ajena en la fila no daría una URL válida a un archivo de otro negocio.
    dentro = carpeta is not None and almacenamiento.abrir(p.image_key, dentro_de=carpeta) is not None
    url_imagen = almacenamiento.url(p.image_key) if dentro else None
    return ComprobanteOut(
        id=p.id,
        status=p.status,
        image_url=url_imagen,
        extracted=dict(p.extracted or {}),
        match=dict(p.match or {}),
        reviewed_at=p.reviewed_at,
        review_note=p.review_note,
        created_at=p.created_at,
    )


async def _comprobantes_out(session: Any, order: Any) -> ComprobantesOut:
    from .models import PaymentProof

    slug = await tenant_slug(order.tenant_id)
    carpeta = almacenamiento.carpeta_de("media", slug) if slug else None

    filas = (
        await session.execute(
            select(PaymentProof)
            .where(
                PaymentProof.tenant_id == order.tenant_id,
                PaymentProof.order_id == order.id,
                PaymentProof.deleted_at.is_(None),
            )
            .order_by(PaymentProof.created_at.desc())
            .limit(20)
        )
    ).scalars().all()
    return ComprobantesOut(
        order_id=order.id,
        payment_status=order.payment_status,
        payment_method=order.payment_method,
        payment_status_changed_at=order.payment_status_changed_at,
        payment_status_reason=order.payment_status_reason,
        items=[_comprobante_out(p, carpeta) for p in filas],
        **_cobro_out(order),
    )


@router.get("/orders/{order_id}/payment-proofs", response_model=ComprobantesOut)
async def comprobantes_del_pedido(
    order_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require("pack_commerce"))],
) -> ComprobantesOut:
    """Comprobantes del pedido (los 20 más recientes) con su imagen firmada y el resultado."""
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, principal.tenant_id)
        if order is None:
            raise ApiError.not_found("Pedido no encontrado.")
        return await _comprobantes_out(session, order)


async def _comprobantes_en_revision(session: Any, order: Any) -> list[Any]:
    from .models import PaymentProof

    consulta = select(PaymentProof).where(
        PaymentProof.tenant_id == order.tenant_id,
        PaymentProof.order_id == order.id,
        PaymentProof.status == "en_revision",
        PaymentProof.deleted_at.is_(None),
    )
    return list((await session.execute(consulta.order_by(PaymentProof.created_at.desc()))).scalars())


@router.post(
    "/orders/{order_id}/payment-status",
    response_model=ComprobantesOut,
    responses={
        400: {"description": "Faltan datos o sobran (`missing_reason`, `missing_reference`, `missing_cash`, `insufficient_cash`…)."},
        409: {
            "description": "El pedido no admite la acción (`already_paid`, `payment_in_review`, `proof_pending`, `order_closed`, "
            "`idempotency_key_en_uso`…)."
        },
    },
)
async def cambiar_estado_de_pago(
    order_id: uuid.UUID,
    payload: EstadoDePagoIn,
    principal: Annotated[Principal, Depends(require("pack_commerce", write=True))],
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", min_length=8, max_length=128)] = None,
) -> ComprobantesOut:
    """Revisión manual del pago. Queda quién, cuándo y la nota. Un pedido pagado no se vuelve a
    rechazar desde aquí (un reembolso no es un rechazo); rechazar un comprobante deja el pedido
    `rechazado` y el agente deja de presentarlo como pagado. Un pago en revisión se acepta, se registra
    como devuelto o se marca que no llegó (ADR-0235 §7). 409 si el pedido no admite la acción.

    `marcar_pagado` con `metodo` registra cómo pagó el cliente (HU-MOS-02): en efectivo el servidor calcula el cambio.
    Repetirlo con la misma `Idempotency-Key` devuelve el pedido sin cobrarlo otra vez."""
    from datetime import UTC

    from core.shared.audit import record_audit

    from .models import PaymentProof

    nota = payload.nota.strip()
    cobro = _leer_cobro(payload, idempotency_key)
    if payload.accion in CON_MOTIVO and not nota:
        raise ApiError.bad_request("Escribe el motivo.", "missing_reason")
    if payload.accion == "no_llego" and await pago_en_la_pasarela(order_id, principal.tenant_id):
        raise ApiError(
            409, "payment_found", "La pasarela sí tiene un pago de este pedido. Acéptalo o registra la devolución."
        )
    async with get_session() as session:
        order = await pedido_vivo(session, order_id, principal.tenant_id, bloquear=True)
        if order is None:
            raise ApiError.not_found("Pedido no encontrado.")
        if cobro is not None:
            try:
                if cobro.ya_registrado(order):
                    return await _comprobantes_out(session, order)
            except PagoNoPermitido as exc:
                raise ApiError(409, exc.code, exc.mensaje) from exc
            if await _comprobantes_en_revision(session, order):
                raise ApiError(409, "proof_pending", "Hay un comprobante por revisar. Primero confírmalo o recházalo.")
        proof = None
        if payload.proof_id is not None:
            proof = (
                await session.execute(
                    select(PaymentProof).where(
                        PaymentProof.tenant_id == principal.tenant_id,
                        PaymentProof.id == payload.proof_id,
                        PaymentProof.order_id == order.id,
                        PaymentProof.deleted_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if proof is None:
                raise ApiError.not_found("Comprobante no encontrado.")
        elif payload.accion in ("confirmar", "rechazar"):
            raise ApiError.bad_request("Elige el comprobante que confirmas o rechazas.", "missing_proof")
        actor = getattr(principal.admin, "id", None)
        antes = order.payment_status
        try:
            await resolver_pago(session, order, payload.accion, nota=nota, actor=actor, cobro=cobro)
        except PagoNoPermitido as exc:
            raise ApiError(400 if exc.code in ("missing_reason", "insufficient_cash") else 409, exc.code, exc.mensaje) from exc
        acepta = payload.accion in ("confirmar", "marcar_pagado", "aceptar_pago")
        # Sin elegir comprobante, la decisión también cierra los que esperaban: si no, seguirían «en revisión».
        proofs = [proof] if proof is not None else await _comprobantes_en_revision(session, order)
        for proof in proofs[:1] if acepta else proofs:
            proof.status = "pagado" if acepta else "rechazado"
            proof.reviewed_by = actor
            proof.reviewed_at = datetime.now(UTC)
            proof.review_note = nota or None
        await session.flush()
        salida = await _comprobantes_out(session, order)
    # Es plata: además del autor en el pedido, que guarda solo el último, queda cada decisión en la auditoría.
    await record_audit(
        f"admin:{getattr(principal.admin, 'email', '')}",
        f"pedido.pago.{payload.accion}",
        input_data={
            "order_id": str(order_id),
            "antes": antes,
            "proof_id": str(payload.proof_id) if payload.proof_id else None,
            "con_motivo": bool(nota),
            "metodo": payload.metodo,
            "recibido": salida.cash_received if cobro else None,
            "cambio": salida.cash_change if cobro else None,
        },
        output_data={"payment_status": salida.payment_status},
    )
    return salida
