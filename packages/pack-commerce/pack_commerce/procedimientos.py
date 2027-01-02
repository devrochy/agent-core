"""Procedimientos de comercio (HU-AOS-07, ADR-0113 §1): resolvers y resumen de confirmación.

Los procedimientos son datos del pack (`procedures/*.json`, invariante 3): `tomar_pedido`
(pedido con entrega). Contratar un plan es del pack de Suscripciones (SPEC-43). Solo los ejecuta el
motor de procedimientos del core.

- **Resolvers** (reciben solo `ToolContext`, sin efectos): convierten lo que dice el cliente en un
  dato válido del servidor o devuelven un error de negocio que el modelo corrige.
  - `metodo_de_pago`: solo una forma de pago activa del agente (SPEC-48, `formas_de_pago.py`).
  - `direccion_de_entrega`: no acepta una dirección con la que no se puede entregar (`direccion_entrega.py`).
- **Resumen de `confirmar_cotizacion`**: lo que el cliente confirma sale de la cotización
  vigente en la base (productos, descuento y total), no de los argumentos ni del modelo; el kernel
  le suma los datos del cliente de la tarea (resumen único).
- **Requisitos de `confirmar_cotizacion`**: los datos del cliente que `crear_pedido` va a exigir se piden
  antes del resumen, no después del sí.
- **Rótulos** de los datos (`rotulos_de_datos.json`): los nombres que ve el cliente en los
  mensajes que arma el kernel ("Correo" en vez de `email`).
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Mapping
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from core.db.session import get_session
from core.mcp.types import DatoDeResumen, ResolverResult, ToolContext
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_commerce.direccion_entrega import Falta, plano, que_le_falta, que_pedir
from pack_commerce.models import Product, ProductVariant, QuoteItem

if TYPE_CHECKING:
    from core.mcp.host import MCPHost

log = get_logger(__name__)

PLUGIN_ID = "pack_commerce"


def registrar(host: MCPHost) -> None:
    """Procedimientos, resolvers y resumen del pack (se llama en `on_activate`)."""
    from core.kernel.procedures import de_pack

    host.register_procedures(de_pack.cargar(PLUGIN_ID))
    host.register_resolver(f"{PLUGIN_ID}.metodo_de_pago", validar=metodo_de_pago, candidatos=formas_de_pago_activas)
    host.register_resolver(f"{PLUGIN_ID}.metodo_de_entrega", validar=metodo_de_entrega, candidatos=entregas_activas)
    host.register_resolver(f"{PLUGIN_ID}.direccion_de_entrega", validar=direccion_de_entrega)
    host.register_resumen("confirmar_cotizacion", resumen_de_cotizacion)
    host.register_requisitos("confirmar_cotizacion", datos_que_faltan)
    host.register_rotulos(rotulos_de_datos())


@cache
def rotulos_de_datos() -> Mapping[str, str]:
    """Rótulos humanos de los datos de los procedimientos del pack (dato del pack, no código)."""
    crudo = json.loads((Path(__file__).resolve().parent / "rotulos_de_datos.json").read_text(encoding="utf-8"))
    return MappingProxyType({str(k): str(v) for k, v in crudo.items()})


# ------------------------------------------------------------------ resolvers
async def _pago_en_linea_disponible() -> bool:
    from pack_commerce.formas_de_pago import pago_en_linea_disponible

    return await pago_en_linea_disponible()


async def metodo_de_pago(valor: Any, ctx: ToolContext, datos: dict[str, Any]) -> ResolverResult:
    """Solo una forma de pago activa del agente (SPEC-48, HU-COM-21; ADR-0220): un tipo del negocio, activo y que el
    agente ofrece. Sin eso la tarea llegaría a pagar sin poder cobrar (y tras crear el pedido ya no se cambia).

    Tampoco cambia la que el cliente pidió por otra sin que lo sepa (`pago_pedido.py`)."""
    from pack_commerce.formas_de_pago import ETIQUETAS, metodos_ofrecidos
    from pack_commerce.pago_pedido import cambiada_sin_aviso

    activos = await metodos_ofrecidos(ctx.agent_id)
    if valor in activos:
        pedida = await cambiada_sin_aviso(getattr(ctx, "conversation_id", None), str(valor), activos)
        if pedida is None:
            return ResolverResult(ok=True)
        opciones = ", ".join(ETIQUETAS[m].lower() for m in activos)
        return ResolverResult(
            ok=False,
            error=f"El cliente pidió {ETIQUETAS[pedida].lower()} y este negocio no la tiene. Díselo, ofrece solo: "
            f"{opciones}, y espera a que elija. Guarda ya los demás datos, sin la forma de pago.",
        )
    disponibles = ", ".join(ETIQUETAS[m].lower() for m in activos) or "ninguna"
    if valor == "pago_en_linea" and not await _pago_en_linea_disponible():
        return ResolverResult(ok=False, error=f"El pago en línea no está disponible en este negocio. Ofrece: {disponibles}.")
    return ResolverResult(ok=False, error=f"Esa forma de pago no está habilitada. Ofrece: {disponibles}.")


async def formas_de_pago_activas(ctx: ToolContext, datos: dict[str, Any]) -> list[str]:
    """Las formas de pago que el agente puede ofrecer: las mismas con las que valida `metodo_de_pago`."""
    from pack_commerce.formas_de_pago import metodos_ofrecidos

    return await metodos_ofrecidos(ctx.agent_id)


async def _metodos_entrega_de(ctx: ToolContext) -> list[str]:
    from core.datos_cliente.ajustes import cargar_data_policy, metodos_entrega_de

    return metodos_entrega_de(await cargar_data_policy(ctx.agent_id))


async def metodo_de_entrega(valor: Any, ctx: ToolContext, datos: dict[str, Any]) -> ResolverResult:
    """El método de entrega debe estar habilitado para ESTE agente (HU-CRM-28)."""
    metodos = await _metodos_entrega_de(ctx)
    if valor in metodos:
        return ResolverResult(ok=True)
    etiquetas = {"domicilio": "domicilio", "recoger_en_tienda": "recoger en tienda"}
    disponibles = ", ".join(etiquetas.get(m, m) for m in metodos)
    return ResolverResult(
        ok=False,
        error=f"Ese método de entrega no está habilitado. Ofrece: {disponibles}.",
    )


async def entregas_activas(ctx: ToolContext, datos: dict[str, Any]) -> list[str]:
    """Los métodos de entrega que el agente puede ofrecer: los mismos con los que valida `metodo_de_entrega`."""
    return await _metodos_entrega_de(ctx)


_MARCA_DIRECCION = "comercio:direccion_incompleta"
_TTL_MARCA_S = 24 * 3600
_VECES_QUE_SE_PIDE = 2


async def _por_pedir(direccion: Any, ctx: ToolContext, *, contar: bool) -> tuple[Falta, ...]:
    """Lo que le falta a la dirección y todavía hay que preguntar. Tras rechazar esa misma dirección en dos turnos se
    acepta: el cliente contestó «no», no sabe o no lo quiere dar, y sin esto no podría pedir nunca. Cuentan turnos, no
    intentos del modelo. La clave lleva un hash, nunca la dirección. Sin Redis se sigue pidiendo."""
    faltan = que_le_falta(direccion)
    if not faltan:
        return ()
    from redis.exceptions import RedisError

    from core.memory.working import get_redis
    from core.shared.turno import turno_id

    turno = str(turno_id() or "")
    huella = hashlib.sha256(re.sub(r"[^a-z0-9]+", " ", plano(str(direccion))).strip().encode()).hexdigest()[:24]
    clave = f"{_MARCA_DIRECCION}:{get_current_tenant_id()}:{ctx.conversation_id}:{huella}"
    try:
        redis = get_redis()
        previos = {v.decode() if isinstance(v, bytes) else str(v) for v in await redis.smembers(clave)} - {turno}
        if len(previos) >= _VECES_QUE_SE_PIDE:
            log.info("ventas_direccion_incompleta_aceptada", faltan=list(faltan))
            return ()
        if contar and turno:
            # Juntas: si Redis cae entre las dos, la marca quedaría sin vencimiento.
            async with redis.pipeline(transaction=True) as pipe:
                pipe.sadd(clave, turno)
                pipe.expire(clave, _TTL_MARCA_S)
                await pipe.execute()
    except RedisError as exc:
        log.warning("ventas_marca_direccion_fallo", error=type(exc).__name__)
    return faltan


async def direccion_de_entrega(valor: Any, ctx: ToolContext, datos: dict[str, Any]) -> ResolverResult:
    """La dirección se guarda cuando alcanza para entregar: así el cliente confirma una sola vez, y completa. Nunca cambia
    el valor. El motor recorta el error a 300 caracteres y no guarda nada de la misma llamada."""
    faltan = await _por_pedir(valor, ctx, contar=True)
    if not faltan:
        return ResolverResult(ok=True)
    return ResolverResult(ok=False, error=f"Falta {que_pedir(faltan)}. {_COMO_COMPLETARLA}")


# ------------------------------------------------------------------ antes de la confirmación
_COMO_COMPLETARLA = (
    "Guarda ya los demás datos, sin la dirección, y pídele solo eso. Después guarda la dirección entera, con sus "
    "palabras. Si dice que no tiene o que es en portería, agrégalo también."
)


def _puede_traer_la_ciudad(direccion: Any) -> bool:
    """¿La dirección trae algo más que la vía y el número? «Calle 10 # 20-30, Bogotá» sí; «Calle 10 # 20-30» no. No dice
    cuál es la ciudad (puede ser un barrio): solo si vale la pena que el modelo lo mire."""
    texto = str(direccion or "")
    cola = re.split(r"\d", texto)[-1]
    return "," in texto or sum(c.isalpha() for c in cola) >= 3


async def datos_que_faltan(
    args: dict[str, Any], ctx: ToolContext, datos: Mapping[str, Any], guardables: frozenset[str]
) -> dict[str, Any] | None:
    """Los datos del cliente que exige este pedido y no están ni en la tarea ni en su perfil. Solo cuentan los que el
    procedimiento puede guardar: `crear_pedido` sigue siendo quien valida."""
    from core.memory.perfil import normalizar_clave
    from pack_commerce.skills import _plugin_config, datos_conocidos, requeridos_del_pedido

    entrega = str(datos.get("delivery_method") or "")
    if not entrega:
        return None
    exigidos = await requeridos_del_pedido(await _plugin_config(ctx.agent_id), entrega, ctx.agent_id)
    perfil = await datos_conocidos(ctx)
    conocidos = {
        normalizar_clave(k)
        for origen in (perfil, datos)
        for k, v in origen.items()
        if str(v if v is not None else "").strip()
    }
    nombre_en_la_tarea = {normalizar_clave(n): n for n in guardables}
    faltan = list(
        dict.fromkeys(
            nombre_en_la_tarea[c]
            for c in map(normalizar_clave, exigidos)
            if c in nombre_en_la_tarea and c not in conocidos
        )
    )
    if not faltan:
        # El motor también consulta esto sin argumentos para adelantar preguntas: solo cuenta el intento de confirmar.
        return await _direccion_incompleta(entrega, datos, guardables, ctx, contar=bool(args))
    rotulos = rotulos_de_datos()
    ciudad_en_la_direccion = "municipality" in faltan and _puede_traer_la_ciudad(datos.get("address"))
    return {
        **({"inside_of": {"municipality": "address"}} if ciudad_en_la_direccion else {}),
        "status": "faltan_datos_cliente",
        "error": "Faltan datos del cliente para el pedido: todavía no se le mostró el resumen.",
        "missing_fields": faltan,
        # Primero lo ya dicho: con «Calle 1 # 2-3, en Bogotá» el modelo guarda todo como dirección y la ciudad queda sin dato.
        "hint": "Faltan: "
        + ", ".join(f"{rotulos.get(f, f).lower()} (se guarda como {f})" for f in faltan)
        + ". Si el cliente ya dijo alguno en la conversación, incluso dentro de otro dato (la ciudad junto con la "
        "dirección), guárdalo con actualizar_tarea y no se lo preguntes; nunca lo adivines. Pídele en un solo mensaje "
        "solo los que no haya dicho. Con todos guardados, llama otra vez confirmar_cotizacion.",
    }


async def _direccion_incompleta(
    entrega: str, datos: Mapping[str, Any], guardables: frozenset[str], ctx: ToolContext, *, contar: bool
) -> dict[str, Any] | None:
    """Para las releases congeladas con un `tomar_pedido` anterior a 1.4.0 y los pedidos ya abiertos, que guardaron la
    dirección sin pasar por `direccion_de_entrega`: se completa antes del resumen, aunque la confirmen otra vez."""
    if entrega != "domicilio" or "address" not in guardables:
        return None
    faltan = await _por_pedir(datos.get("address"), ctx, contar=contar)
    if not faltan:
        return None
    return {
        "status": "faltan_datos_cliente",
        "error": "La dirección está incompleta: todavía no se le mostró el resumen.",
        "missing_fields": ["address"],
        "hint": f"A la dirección le falta {que_pedir(faltan)}. Si el cliente ya lo dijo, guárdala completa en address con "
        "actualizar_tarea; si no, pídeselo y nunca lo adivines. Si dice que no tiene o que es en portería, agrégalo a la "
        "dirección con sus palabras. Después llama otra vez confirmar_cotizacion.",
    }


# ------------------------------------------------------------------ resumen de la confirmación
async def resumen_de_cotizacion(args: dict[str, Any], ctx: ToolContext) -> list[DatoDeResumen] | None:
    """Lo que el cliente confirma con `confirmar_cotizacion`: la cotización VIGENTE del cliente
    (productos y cantidades; descuento y total). None si no es suya o ya no está en curso: el kernel manda el texto fijo sin datos ni botón."""
    from pack_commerce.skills import QUOTE_STATUS_VIGENTE, _float, _quote_del_cliente

    try:
        quote_id = uuid.UUID(str(args.get("quote_id") or ""))
    except ValueError:
        return None
    if ctx.sandbox is not None:
        # En la prueba del panel la cotización es simulada y no está en la base (HU-ARCH-14).
        from pack_commerce.sandbox import renglones_de_cotizacion_simulada

        simulada = await renglones_de_cotizacion_simulada(quote_id, ctx)
        return _datos_del_resumen(*simulada) if simulada is not None else None
    async with get_session() as session:
        quote = await _quote_del_cliente(session, quote_id, ctx.customer_id)
        if quote is None or quote.status not in QUOTE_STATUS_VIGENTE:
            return None
        lineas = (
            await session.execute(
                select(QuoteItem, ProductVariant, Product)
                .join(ProductVariant, ProductVariant.id == QuoteItem.variant_id)
                .join(Product, Product.id == ProductVariant.product_id)
                .where(
                    QuoteItem.tenant_id == get_current_tenant_id(),
                    QuoteItem.quote_id == quote.id,
                    ProductVariant.tenant_id == get_current_tenant_id(),
                    Product.tenant_id == get_current_tenant_id(),
                )
                .order_by(Product.name, ProductVariant.sku)
            )
        ).all()
        descuento, total = _float(quote.discount), _float(quote.total)
    return _datos_del_resumen(
        [(product.name, variant.sku, int(item.quantity)) for item, variant, product in lineas], descuento, total
    )


def _datos_del_resumen(
    renglones: list[tuple[str, str, int]], descuento: float, total: float
) -> list[DatoDeResumen] | None:
    """`renglones`: (producto, lo que lo distingue de otro igual, cantidad)."""
    if not renglones:
        return None
    # Lo que se compra y después los montos (el kernel no los recorta).
    datos: list[DatoDeResumen] = []
    vistos: set[str] = set()
    for producto, distintivo, cantidad in renglones:
        nombre = producto if producto not in vistos else f"{producto} {distintivo}"
        vistos.add(nombre)
        datos.append(DatoDeResumen(nombre, cantidad))
    if descuento > 0:
        datos.append(DatoDeResumen("descuento", descuento, es_monto=True))
    datos.append(DatoDeResumen("total", total, es_monto=True))
    if len(datos) > 20:
        return None  # sin recortar: el cliente confirma todo lo que ve
    return datos
