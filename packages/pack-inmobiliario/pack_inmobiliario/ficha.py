"""Ficha de un inmueble en el chat (HU-INMO-17, ADR-0156 §5, ADR-0165).

`inmo_ver_ficha` entra por el ÍNDICE de un inmueble que el asistente ya le mostró al cliente (nunca por un id del modelo) y
devuelve dos cosas distintas:

- **Para el cliente** (`_safe_append` e `_image_url`): la portada y el bloque de la ficha que arma el servidor con precio, área,
  habitaciones y cercanías. Es texto determinista: el modelo escribe una frase de entrada y no repite cifras.
- **Para el modelo**: los mismos hechos como datos. Los montos van numéricos bajo claves de `MONEY_KEYS` (`precio`, `monto`) para
  que el verificador del core (ADR-0119) compruebe cualquier monto que el modelo cite; un precio que ninguna acción del turno
  devolvió falla y se aplica `guardrail_fail_action`. No hay guardrail propio de la vertical.

Dirección reservada (D-SPEC-28-8): según `revelar_direccion` el servidor entrega o no la dirección exacta, y mientras no la entregue
tampoco entrega nada con que reconstruirla: ni su texto, ni la descripción (puede traerla), ni el punto del mapa. Las distancias a
los lugares cercanos salen siempre redondeadas a 100 m.

Aquí no hay red ni prompts; las funciones de armado son puras y se prueban solas.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from core import almacenamiento
from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.entorno import ROTULOS, formatear_distancia
from pack_inmobiliario.models import Inmueble, Medio
from pack_inmobiliario.recomendacion import moneda

_MAX_DESCRIPCION = 240
_EN_OPERACION = {"venta": "venta", "arriendo": "arriendo", "venta_arriendo": "venta y arriendo"}


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


@dataclass(frozen=True)
class Ficha:
    id: uuid.UUID
    codigo: str
    titulo: str
    tipo: str
    operacion: str
    precio_venta: Decimal | None
    canon_mensual: Decimal | None
    valor_administracion: Decimal | None
    habitaciones: int | None
    banos: Decimal | None
    area_m2: Decimal | None
    estrato: int | None
    parqueaderos: int | None
    caracteristicas: tuple[str, ...]
    barrio: str | None
    ciudad: str | None
    descripcion: str | None
    direccion: str | None  # reservada: quien la muestre antes pasa por `puede_ver_direccion`
    portada_key: str | None


# ------------------------------------------------------------------------------------------------ lectura
async def cargar(inmueble_id: uuid.UUID) -> Ficha | None:
    """La ficha de un inmueble PUBLICADO del negocio actual (RLS más filtro explícito); `None` si no existe, está borrado, es
    de otro negocio o ya no está publicado (un inmueble que el cliente vio ayer puede haberse arrendado hoy)."""
    tenant_id = _tenant()
    async with get_session() as session:
        i = (
            await session.execute(
                select(Inmueble).where(
                    Inmueble.tenant_id == tenant_id,
                    Inmueble.id == inmueble_id,
                    Inmueble.estado_comercial == "publicado",
                    Inmueble.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if i is None:
            return None
        portada = (
            await session.execute(
                select(Medio.storage_key)
                .where(
                    Medio.tenant_id == tenant_id,
                    Medio.inmueble_id == inmueble_id,
                    Medio.tipo == "foto",
                    Medio.deleted_at.is_(None),
                )
                .order_by(Medio.es_portada.desc(), Medio.orden, Medio.created_at)
                .limit(1)
            )
        ).scalar_one_or_none()
    return Ficha(
        id=i.id,
        codigo=i.codigo,
        titulo=(i.titulo or "").strip() or f"{i.tipo.capitalize()} {i.codigo}",
        tipo=i.tipo,
        operacion=i.operacion,
        precio_venta=i.precio_venta if i.operacion in ("venta", "venta_arriendo") else None,
        canon_mensual=i.canon_mensual if i.operacion in ("arriendo", "venta_arriendo") else None,
        valor_administracion=i.valor_administracion,
        habitaciones=i.habitaciones,
        banos=i.banos,
        area_m2=i.area_privada_m2 or i.area_construida_m2,
        estrato=i.estrato,
        parqueaderos=i.parqueaderos,
        caracteristicas=tuple(i.caracteristicas or ()),
        barrio=i.barrio_texto,
        ciudad=i.ciudad,
        descripcion=i.descripcion,
        direccion=i.direccion,
        portada_key=portada,
    )


def url_portada(ficha: Ficha) -> str | None:
    """URL firmada (con la vigencia de los canales) de la portada; `None` si el inmueble no tiene fotos."""
    if not ficha.portada_key:
        return None
    return almacenamiento.url(ficha.portada_key, almacenamiento.URL_TTL_CANAL)


# ------------------------------------------------------------------------------------------------ dirección reservada
async def tiene_visita_confirmada(customer_id: uuid.UUID, inmueble_id: uuid.UUID) -> bool:
    """¿Este cliente tiene una visita confirmada a ESTE inmueble? Es el punto de extensión de HU-INMO-19 (visitas con el asesor).

    Hoy la visita no existe en el pack: no hay tabla de visitas ni señal por cliente e inmueble (la etapa «visita» de la
    oportunidad es del cliente, no de un inmueble, y la crea HU-INMO-21 al confirmarla). Mientras tanto la respuesta es siempre
    `False`: con `revelar_direccion = tras_agendar` la dirección exacta no sale, que es el lado seguro. HU-INMO-19 reemplaza esta
    función por la consulta a su tabla, filtrando por el cliente del turno y el inmueble."""
    return False


async def puede_ver_direccion(config: InmobiliarioConfig, customer_id: uuid.UUID, inmueble_id: uuid.UUID) -> bool:
    if config.revelar_direccion == "siempre":
        return True
    if config.revelar_direccion == "nunca":
        return False
    return await tiene_visita_confirmada(customer_id, inmueble_id)


# ------------------------------------------------------------------------------------------------ bloque del servidor
def _numero(valor: Decimal | float | int) -> str:
    texto = f"{float(valor):.1f}".rstrip("0").rstrip(".")
    return texto.replace(".", ",")


def _precios(ficha: Ficha) -> list[str]:
    lineas: list[str] = []
    if ficha.precio_venta is not None:
        lineas.append(f"Precio de venta: {moneda(ficha.precio_venta)}")
    if ficha.canon_mensual is not None:
        lineas.append(f"Canon mensual: {moneda(ficha.canon_mensual)}")
    if ficha.valor_administracion:
        lineas.append(f"Administración: {moneda(ficha.valor_administracion)}")
    return lineas


def _caracteristicas_basicas(ficha: Ficha) -> str:
    partes: list[str] = []
    if ficha.area_m2:
        partes.append(f"{_numero(ficha.area_m2)} m²")
    if ficha.habitaciones is not None:
        partes.append(f"{ficha.habitaciones} hab")
    if ficha.banos is not None:
        partes.append(f"{_numero(ficha.banos)} baños")
    if ficha.parqueaderos:
        partes.append(f"{ficha.parqueaderos} parqueadero{'s' if ficha.parqueaderos != 1 else ''}")
    if ficha.estrato:
        partes.append(f"estrato {ficha.estrato}")
    return " · ".join(partes)


def bloque_ficha(
    n: int,
    ficha: Ficha,
    cercanias: Mapping[str, Mapping[str, Any]],
    config: InmobiliarioConfig,
    *,
    con_direccion: bool,
) -> str:
    """El bloque de la ficha: precio, área, habitaciones, cercanías (distancias a 100 m) y, si se puede, la dirección.

    Sin dirección no sale la descripción: el negocio la puede escribir con la dirección dentro."""
    encabezado = f"*{n}. {ficha.titulo}*"
    if ficha.barrio:
        encabezado += f" · {ficha.barrio}"
    lineas = [encabezado, f"{ficha.tipo.capitalize()} en {_EN_OPERACION.get(ficha.operacion, ficha.operacion)}", *_precios(ficha)]
    basicas = _caracteristicas_basicas(ficha)
    if basicas:
        lineas.append(basicas)
    if ficha.caracteristicas:
        lineas.append("Incluye: " + ", ".join(ficha.caracteristicas))
    cerca = [
        f"• {rotulo}: {dato.get('nombre') or config.texto_poi_sin_nombre}, a {formatear_distancia(dato['distancia_m'])}"
        for cat, rotulo in ROTULOS.items()
        if (dato := cercanias.get(cat)) and dato.get("distancia_m") is not None
    ]
    if cerca:
        lineas.append("Cerca de este inmueble:")
        lineas.extend(cerca)
    if con_direccion and ficha.direccion:
        lineas.append(f"Dirección: {ficha.direccion}")
    elif not con_direccion:
        lineas.append(config.texto_ficha_direccion_reservada)
    if con_direccion and ficha.descripcion:
        lineas.append(ficha.descripcion.strip()[:_MAX_DESCRIPCION])
    return "\n".join(lineas)


def _entero(valor: Decimal | None) -> int | float | None:
    if valor is None:
        return None
    return int(valor) if valor == valor.to_integral_value() else float(valor)


def para_el_modelo(n: int, ficha: Ficha, *, con_direccion: bool, tiene_portada: bool) -> dict[str, Any]:
    """Los hechos de la ficha como datos del servidor. Los montos van numéricos y bajo claves de `MONEY_KEYS` (`precio`,
    `monto`): lo que el modelo cite se compara con ellos. Sin descripción libre del negocio (dato no confiable, invariante 7) ni
    cifras de cercanías: esas salen en el bloque."""
    precios: dict[str, Any] = {}
    if ficha.precio_venta is not None:
        precios["venta"] = {"precio": _entero(ficha.precio_venta)}
    if ficha.canon_mensual is not None:
        precios["arriendo_mensual"] = {"monto": _entero(ficha.canon_mensual)}
    if ficha.valor_administracion:
        precios["administracion"] = {"monto": _entero(ficha.valor_administracion)}
    datos: dict[str, Any] = {
        "n": n,
        "titulo": ficha.titulo,
        "tipo": ficha.tipo,
        "operacion": ficha.operacion,
        "disponibilidad": "publicado",
        "precios": precios,
        "habitaciones": ficha.habitaciones,
        "banos": _entero(ficha.banos),
        "area_m2": _entero(ficha.area_m2),
        "estrato": ficha.estrato,
        "parqueaderos": ficha.parqueaderos,
        "caracteristicas": list(ficha.caracteristicas),
        "barrio": ficha.barrio,
        "con_portada": tiene_portada,
        "direccion_revelada": con_direccion,
    }
    if con_direccion:
        datos["direccion"] = ficha.direccion
    return datos
