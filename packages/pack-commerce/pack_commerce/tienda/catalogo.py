"""Lo que la tienda muestra del catálogo (HU-TDA-02, ADR-0235 §4). Solo lectura, dentro del `tenant_scope` del negocio.

Los esquemas de salida son una lista cerrada y se llenan campo por campo, nunca desde el modelo: una columna nueva de
`Product` no se publica sola. No salen el SKU, el aliado, las claves de archivo, las fechas ni las unidades exactas.
"""

from __future__ import annotations

import base64
import hashlib
import json
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import and_, func, or_, select

from core.db.session import get_session
from pack_commerce.fotos import key_foto_valida
from pack_commerce.models import Category, Inventory, Product, ProductVariant

PREFIJO = "/api/pack/pack_commerce/tienda"
# Hasta cuántas unidades se anuncia «pocas unidades». La cantidad exacta no se publica.
POCAS_UNIDADES = 5
_PRECIO_TOPE = Decimal(10) ** 10  # `numeric(12, 2)`
_NOMBRE_ORDEN = 200  # se ordena por el comienzo del nombre: uno larguísimo no cabría en el cursor

Disponibilidad = Literal["disponible", "pocas_unidades", "agotado"]
Orden = Literal["recientes", "nombre", "precio_asc", "precio_desc"]


# ------------------------------------------------------------------ lo que ve el público
class VariantePublica(BaseModel):
    id: uuid.UUID
    atributos: dict[str, str] = Field(description="Por ejemplo `{\"talla\": \"M\"}`. Vacío si no tiene.")
    precio: str
    disponibilidad: Disponibilidad


class ProductoPublico(BaseModel):
    id: uuid.UUID
    nombre: str
    descripcion: str
    categoria_id: uuid.UUID | None
    foto_url: str | None
    precio_desde: str
    precio_hasta: str
    disponibilidad: Disponibilidad
    variantes: list[VariantePublica]


class CategoriaPublica(BaseModel):
    id: uuid.UUID
    nombre: str
    padre_id: uuid.UUID | None


class CatalogoPublico(BaseModel):
    moneda: str
    categorias: list[CategoriaPublica]
    productos: list[ProductoPublico]
    siguiente: str | None = Field(default=None, description="Valor de `cursor` para la página siguiente.")


class ProductoDetallePublico(BaseModel):
    moneda: str
    producto: ProductoPublico


class CursorInvalido(ValueError):
    pass


# ------------------------------------------------------------------ reglas
def disponibilidad(unidades: int | None) -> Disponibilidad:
    """Sin fila de inventario cuenta como agotado. `vender_sin_stock` no aplica en la tienda (ADR-0235 §6)."""
    if not unidades or unidades <= 0:
        return "agotado"
    return "pocas_unidades" if unidades <= POCAS_UNIDADES else "disponible"


def _precio(valor: Any) -> str:
    return f"{Decimal(str(valor)):.2f}"


def foto_url(subdominio: str, producto: Product) -> str | None:
    """Dirección fija de la foto: no lleva firma ni vence. `v` cambia con la foto, para que la caché no la esconda.

    Una foto que es solo un enlace https se entrega tal cual; el servidor nunca la descarga (sería SSRF)."""
    if producto.image_key and key_foto_valida(producto.image_key):
        v = hashlib.sha256(producto.image_key.encode()).hexdigest()[:12]
        return f"{PREFIJO}/{subdominio}/fotos/{producto.id}?v={v}"
    externa = (producto.image_url or "").strip()
    return externa if externa.startswith("https://") else None


@dataclass(frozen=True)
class _Cursor:
    valor: str
    id: uuid.UUID


def _escribir_cursor(orden: Orden, valor: Any, producto_id: uuid.UUID) -> str:
    crudo = json.dumps([orden, valor if isinstance(valor, str) else str(valor), str(producto_id)], ensure_ascii=False)
    return base64.urlsafe_b64encode(crudo.encode()).decode().rstrip("=")


def _leer_cursor(cursor: str, orden: Orden) -> _Cursor:
    """El cursor es un dato del visitante: solo posiciona, y uno roto o de otro orden se rechaza."""
    try:
        o, valor, pid = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if o != orden or not isinstance(valor, str) or "\x00" in valor:
            raise ValueError
        valor.encode()  # un sustituto suelto no se puede mandar a la base
        return _Cursor(valor, uuid.UUID(pid))
    except (ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise CursorInvalido("cursor inválido") from exc


def _posicion(orden: Orden, cursor: _Cursor) -> Any:
    """El valor del cursor con el tipo de la columna por la que se ordena."""
    try:
        if orden == "recientes":
            fecha = datetime.fromisoformat(cursor.valor)
            if fecha.tzinfo is None:
                raise ValueError
            return fecha.astimezone(UTC)
        if orden == "nombre":
            return cursor.valor
        precio = Decimal(cursor.valor)
        if not precio.is_finite() or not 0 <= precio < _PRECIO_TOPE:
            raise ValueError
        return precio
    except (ValueError, OverflowError, InvalidOperation) as exc:
        raise CursorInvalido("cursor inválido") from exc


# ------------------------------------------------------------------ consultas
def _resumen(tenant_id: uuid.UUID) -> Any:
    """Por producto, precios y existencias de sus variantes activas. Un producto sin ninguna no aparece."""
    return (
        select(
            ProductVariant.product_id,
            func.min(ProductVariant.price).label("desde"),
            func.max(ProductVariant.price).label("hasta"),
            func.max(func.coalesce(Inventory.stock_quantity, 0)).label("unidades"),
        )
        .outerjoin(Inventory, and_(Inventory.variant_id == ProductVariant.id, Inventory.tenant_id == tenant_id))
        .where(ProductVariant.tenant_id == tenant_id, ProductVariant.active.is_(True))
        .group_by(ProductVariant.product_id)
        .subquery()
    )


async def _variantes(session: Any, tenant_id: uuid.UUID, productos: Iterable[uuid.UUID]) -> dict[uuid.UUID, list[VariantePublica]]:
    ids = list(productos)
    if not ids:
        return {}
    filas = await session.execute(
        select(ProductVariant, Inventory.stock_quantity)
        .outerjoin(Inventory, and_(Inventory.variant_id == ProductVariant.id, Inventory.tenant_id == tenant_id))
        .where(
            ProductVariant.tenant_id == tenant_id,
            ProductVariant.product_id.in_(ids),
            ProductVariant.active.is_(True),
        )
        .order_by(ProductVariant.created_at, ProductVariant.id)
    )
    por_producto: dict[uuid.UUID, list[VariantePublica]] = {}
    for v, unidades in filas:
        por_producto.setdefault(v.product_id, []).append(
            VariantePublica(
                id=v.id,
                atributos={str(k): str(x) for k, x in (v.attributes or {}).items() if x is not None},
                precio=_precio(v.price),
                disponibilidad=disponibilidad(unidades),
            )
        )
    return por_producto


async def categorias(tenant_id: uuid.UUID) -> list[CategoriaPublica]:
    """Las categorías activas. El padre que ya no se muestra queda en `None`."""
    async with get_session() as session:
        filas = (
            await session.execute(
                select(Category.id, Category.name, Category.parent_id)
                .where(Category.tenant_id == tenant_id, Category.active.is_(True), Category.deleted_at.is_(None))
                .order_by(Category.sort_order, Category.name, Category.id)
            )
        ).all()
    visibles = {f.id for f in filas}
    return [
        CategoriaPublica(id=f.id, nombre=f.name, padre_id=f.parent_id if f.parent_id in visibles else None) for f in filas
    ]


def con_subcategorias(lista: Sequence[CategoriaPublica], raiz: uuid.UUID) -> set[uuid.UUID]:
    """La categoría pedida y las que cuelgan de ella. Vacío si no se muestra. Un ciclo en los datos no la cuelga."""
    if raiz not in {c.id for c in lista}:
        return set()
    hijas: dict[uuid.UUID | None, list[uuid.UUID]] = {}
    for c in lista:
        hijas.setdefault(c.padre_id, []).append(c.id)
    vistas: set[uuid.UUID] = set()
    pendientes = [raiz]
    while pendientes:
        actual = pendientes.pop()
        if actual not in vistas:
            vistas.add(actual)
            pendientes.extend(hijas.get(actual, []))
    return vistas


async def listar(
    tenant_id: uuid.UUID,
    subdominio: str,
    *,
    orden: Orden,
    mostrar_agotados: bool,
    limite: int,
    visibles: Sequence[CategoriaPublica],
    categoria_id: uuid.UUID | None = None,
    ids: Sequence[uuid.UUID] | None = None,
    cursor: str | None = None,
) -> tuple[list[ProductoPublico], str | None]:
    """Una página de productos con al menos una variante activa, y el cursor de la siguiente.

    Con `ids` (los destacados) respeta ese orden y omite los que no existan: la configuración guarda ids que pueden
    haber desaparecido. `limite` se aplica igual."""
    res = _resumen(tenant_id)
    consulta = (
        select(Product, res.c.desde, res.c.hasta, res.c.unidades)
        .join(res, res.c.product_id == Product.id)
        .where(Product.tenant_id == tenant_id, Product.deleted_at.is_(None))
    )
    if not mostrar_agotados:
        consulta = consulta.where(res.c.unidades > 0)
    if categoria_id is not None:
        elegidas = con_subcategorias(visibles, categoria_id)
        if not elegidas:
            return [], None
        consulta = consulta.where(Product.category_id.in_(elegidas))
    if ids is not None:
        consulta = consulta.where(Product.id.in_(list(ids)))

    columna: Any = {
        "recientes": Product.created_at,
        "nombre": func.lower(func.left(Product.name, _NOMBRE_ORDEN)),
        "precio_asc": res.c.desde,
        "precio_desc": res.c.desde,
    }[orden]
    baja = orden in ("recientes", "precio_desc")
    if cursor is not None:
        leido = _leer_cursor(cursor, orden)
        valor = _posicion(orden, leido)
        if baja:
            consulta = consulta.where(or_(columna < valor, and_(columna == valor, Product.id < leido.id)))
        else:
            consulta = consulta.where(or_(columna > valor, and_(columna == valor, Product.id > leido.id)))
    consulta = consulta.add_columns(columna.label("clave")).order_by(
        *((columna.desc(), Product.id.desc()) if baja else (columna.asc(), Product.id.asc()))
    )

    async with get_session() as session:
        filas = (await session.execute(consulta.limit(limite + 1))).all()
        pagina = filas[:limite]
        variantes = await _variantes(session, tenant_id, [f[0].id for f in pagina])
    publicas = {c.id for c in visibles}
    salida = [_producto(subdominio, f[0], f[1], f[2], f[3], variantes.get(f[0].id, []), publicas) for f in pagina]
    siguiente = None
    if len(filas) > limite and ids is None:
        ultima = pagina[-1]
        clave = ultima.clave.isoformat() if orden == "recientes" else ultima.clave
        siguiente = _escribir_cursor(orden, clave, ultima[0].id)
    if ids is not None:
        lugar = {pid: i for i, pid in enumerate(ids)}
        salida.sort(key=lambda p: lugar[p.id])
    return salida, siguiente


def _producto(
    subdominio: str,
    p: Product,
    desde: Any,
    hasta: Any,
    unidades: int,
    variantes: list[VariantePublica],
    categorias_publicas: set[uuid.UUID],
) -> ProductoPublico:
    return ProductoPublico(
        id=p.id,
        nombre=p.name,
        descripcion=p.description or "",
        categoria_id=p.category_id if p.category_id in categorias_publicas else None,
        foto_url=foto_url(subdominio, p),
        precio_desde=_precio(desde),
        precio_hasta=_precio(hasta),
        disponibilidad=disponibilidad(unidades),
        variantes=variantes,
    )


async def ver_producto(
    tenant_id: uuid.UUID, subdominio: str, producto_id: uuid.UUID, visibles: Sequence[CategoriaPublica]
) -> ProductoPublico | None:
    """El producto, aunque esté agotado: un enlace compartido no se rompe porque se acabó."""
    productos, _ = await listar(
        tenant_id, subdominio, orden="recientes", mostrar_agotados=True, limite=1, visibles=visibles, ids=[producto_id]
    )
    return productos[0] if productos else None


async def clave_de_foto(tenant_id: uuid.UUID, producto_id: uuid.UUID) -> str | None:
    """La clave del archivo de un producto visible del negocio."""
    async with get_session() as session:
        return (
            await session.execute(
                select(Product.image_key).where(
                    Product.tenant_id == tenant_id,
                    Product.id == producto_id,
                    Product.deleted_at.is_(None),
                    select(ProductVariant.id)
                    .where(
                        ProductVariant.tenant_id == tenant_id,
                        ProductVariant.product_id == Product.id,
                        ProductVariant.active.is_(True),
                    )
                    .exists(),
                )
            )
        ).scalar_one_or_none()
