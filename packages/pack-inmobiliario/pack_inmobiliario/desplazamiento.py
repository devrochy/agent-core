"""Tiempo de desplazamiento de los inmuebles mostrados a un destino del cliente (HU-INMO-35, ADR-0162, ADR-0163).

El ruteo es un servicio de plataforma (`core.routing`): el pack no tiene HTTP propio. Reglas de privacidad:

- **El origen nunca es el punto del inmueble.** Sin visita a ese inmueble (HU-INMO-19 aún no existe: hoy nunca hay visita)
  la ruta sale del centroide de su celda gruesa (`celda_gruesa`), de modo que varios tiempos a pie no triangulan la
  dirección reservada (D-SPEC-28-8). El destino también se rutea hasta el centroide de SU celda: es lo que hace correcta la
  caché por celda y evita guardar el punto exacto del trabajo o del colegio del cliente.
- **El destino vive solo en el estado de la conversación** (Redis `destinos`, con TTL), como celda gruesa y con su nombre;
  nunca en una tabla. `suprimir_titular` lo borra con el resto de las claves de la conversación. Las respuestas de las tools tampoco lo guardan en `audit_log` (`resumen_de_auditoria`).
- **Tope de destinos por conversación** (`max_destinos_por_conversacion`): pedir tiempos a muchos puntos cercanos es otra forma de
  triangular.
- **El modelo no aporta coordenadas**: confirma el lugar con `inmo_resolver_ubicacion`, el servidor copia ese lugar y el modelo
  solo ve su nombre y su índice.
- Si el ruteo no está disponible no se responde con distancias a un punto arbitrario: se dice que no está disponible.

Caché: `inmo:{tenant_id}:ruta:{inmueble_id}:{celda_destino}:{modo}` (TTL 24 h, como el destino). No lleva conversación ni cliente: es
el tiempo entre dos celdas gruesas, no un dato de un titular. Si el inmueble cambia de celda, el valor guardado lo dice
(`o`) y se recalcula.
"""

from __future__ import annotations

import asyncio
import json
import math
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import select

from core.db.session import get_session
from core.memory.working import get_redis
from core.routing import RoutingError, tiempo_de_viaje
from core.shared.logger import get_logger
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario.models import Inmueble
from pack_inmobiliario.suprimir import clave_redis

log = get_logger(__name__)

# Celda gruesa: rejilla fija de 0,005° (~550 m en Colombia). La reutilizan los demás módulos que necesiten «una zona sin punto
# exacto» (perfil, búsqueda): una sola definición. Con 5 min de redondeo, un origen corrido hasta ~400 m no cambia el resultado
# de forma apreciable en carro y cambia a lo sumo un paso a pie; es el precio de no revelar la dirección.
CELDA_GRADOS = 0.005
TTL_DESTINOS_S = 86_400  # igual que la ubicación confirmada y la ventana de WhatsApp
TTL_RUTA_S = TTL_DESTINOS_S  # no dura más que el destino: no retiene lo que el cliente no consintió guardar
MAX_INDICES = 5  # inmuebles por consulta (lo que cabe en un mensaje y limita las llamadas al ruteo)
CLAVE_MOSTRADOS = "inmuebles_mostrados"  # la escribe la búsqueda (HU-INMO-14): JSON de ids, el índice N es la posición N

Celda = tuple[int, int]


class TopeDeDestinos(Exception):
    """El cliente ya confirmó el máximo de destinos de esta conversación."""


def celda_gruesa(lat: float, lng: float) -> Celda:
    return math.floor(lat / CELDA_GRADOS), math.floor(lng / CELDA_GRADOS)


def centro_de_celda(celda: Celda) -> tuple[float, float]:
    return (celda[0] + 0.5) * CELDA_GRADOS, (celda[1] + 0.5) * CELDA_GRADOS


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


@dataclass(frozen=True)
class Destino:
    """Un destino confirmado: su nombre y la celda gruesa (nunca el punto exacto)."""

    nombre: str
    celda: Celda

    @property
    def punto(self) -> tuple[float, float]:
        return centro_de_celda(self.celda)

    def a_json(self) -> dict[str, object]:
        return {"nombre": self.nombre, "celda": list(self.celda)}


# ------------------------------------------------------------------------------------------------ inmuebles mostrados
async def mostrados(conversacion: uuid.UUID) -> list[uuid.UUID]:
    """Los inmuebles que el asistente le mostró al cliente en esta conversación, en el orden de la lista (el índice N de
    la lista es la posición N). Lo escribe la búsqueda (HU-INMO-14); aquí solo se lee."""
    crudo = await get_redis().get(clave_redis(_tenant(), conversacion, CLAVE_MOSTRADOS))
    if not crudo:
        return []
    try:
        return [uuid.UUID(str(i)) for i in json.loads(crudo)]
    except (TypeError, ValueError):
        return []


def elegir_por_indice(
    indices: Sequence[object], lista: Sequence[uuid.UUID]
) -> tuple[list[uuid.UUID], list[int]]:
    """Ids de los índices (1..n) pedidos y los índices que no corresponden a nada mostrado. Sin repetidos, en orden."""
    ids: list[uuid.UUID] = []
    invalidos: list[int] = []
    for bruto in indices:
        try:
            n = int(bruto)  # type: ignore[call-overload]
        except (TypeError, ValueError):
            continue
        if 1 <= n <= len(lista):
            if lista[n - 1] not in ids:
                ids.append(lista[n - 1])
        elif n not in invalidos:
            invalidos.append(n)
    return ids, invalidos


# ------------------------------------------------------------------------------------------------ destinos
def _clave_destinos(conversacion: uuid.UUID) -> str:
    return clave_redis(_tenant(), conversacion, "destinos")


async def destinos_guardados(conversacion: uuid.UUID) -> list[Destino]:
    crudo = await get_redis().get(_clave_destinos(conversacion))
    if not crudo:
        return []
    try:
        return [
            Destino(str(d["nombre"]), (int(d["celda"][0]), int(d["celda"][1])))
            for d in json.loads(crudo)
        ]
    except (KeyError, IndexError, TypeError, ValueError):
        return []


async def guardar_destino(
    conversacion: uuid.UUID, nombre: str, lat: float, lng: float, maximo: int
) -> tuple[int, Destino]:
    """Guarda el lugar confirmado como destino (como celda gruesa) y devuelve su índice (1..maximo). Si ya estaba (misma
    celda), devuelve el mismo índice sin gastar un lugar. Con el tope alcanzado, `TopeDeDestinos`."""
    nuevo = Destino(" ".join(nombre.split())[:80], celda_gruesa(lat, lng))
    actuales = await destinos_guardados(conversacion)
    for n, d in enumerate(actuales, start=1):
        if d.celda == nuevo.celda:
            return n, d
    if len(actuales) >= maximo:
        raise TopeDeDestinos
    actuales.append(nuevo)
    await get_redis().set(
        _clave_destinos(conversacion), json.dumps([d.a_json() for d in actuales]), ex=TTL_DESTINOS_S
    )
    return len(actuales), nuevo


# ------------------------------------------------------------------------------------------------ inmuebles
@dataclass(frozen=True)
class InmuebleBasico:
    id: uuid.UUID
    rotulo: str  # título o código; nunca la dirección
    barrio: str | None
    celda: Celda | None  # None si no tiene ubicación


async def inmuebles_basicos(ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, InmuebleBasico]:
    """Los inmuebles pedidos del negocio actual (RLS más filtro explícito); uno de otro negocio o borrado no aparece."""
    if not ids:
        return {}
    async with get_session() as session:
        filas = (
            await session.execute(
                select(
                    Inmueble.id,
                    Inmueble.titulo,
                    Inmueble.codigo,
                    Inmueble.barrio_texto,
                    Inmueble.lat,
                    Inmueble.lng,
                ).where(
                    Inmueble.tenant_id == _tenant(),
                    Inmueble.id.in_(list(ids)),
                    Inmueble.deleted_at.is_(None),
                )
            )
        ).all()
    return {
        f.id: InmuebleBasico(
            f.id,
            (f.titulo or f.codigo or "Inmueble").strip(),
            f.barrio_texto,
            celda_gruesa(f.lat, f.lng) if f.lat is not None and f.lng is not None else None,
        )
        for f in filas
    }


# ------------------------------------------------------------------------------------------------ tiempos
def clave_ruta(inmueble_id: uuid.UUID, destino: Celda, modo: str) -> str:
    return f"inmo:{_tenant()}:ruta:{inmueble_id}:{destino[0]}_{destino[1]}:{modo}"


async def _de_cache(
    inmueble: InmuebleBasico, destino: Destino, modo: str
) -> tuple[bool, int | None]:
    """(hay_valor, minutos). Un valor guardado para otra celda de origen no sirve (el inmueble cambió de lugar)."""
    crudo = await get_redis().get(clave_ruta(inmueble.id, destino.celda, modo))
    if not crudo:
        return False, None
    try:
        dato = json.loads(crudo)
        if list(dato["o"]) != list(inmueble.celda or ()):
            return False, None
        minutos = dato["m"]
        return True, None if minutos is None else int(minutos)
    except (KeyError, TypeError, ValueError):
        return False, None


async def _a_cache(
    inmueble: InmuebleBasico, destino: Destino, modo: str, minutos: int | None
) -> None:
    await get_redis().set(
        clave_ruta(inmueble.id, destino.celda, modo),
        json.dumps({"o": list(inmueble.celda or ()), "m": minutos}),
        ex=TTL_RUTA_S,
    )


async def tiempos_a_destino(
    inmuebles: Sequence[InmuebleBasico], destino: Destino, modo: str
) -> dict[uuid.UUID, int | None]:
    """Minutos (múltiplos de 5) de cada inmueble al destino, o `None` si no hay ruta o el inmueble no tiene ubicación.

    Primero la caché; lo que falta se pide al servicio de ruteo desde el centroide de la celda del inmueble. Si el servicio
    falla, `RoutingError` (no se cachea ni se inventa nada). Reutilizable por la comparación (HU-INMO-36)."""
    salida: dict[uuid.UUID, int | None] = {}
    faltan: list[InmuebleBasico] = []
    for inmueble in inmuebles:
        if inmueble.celda is None:
            salida[inmueble.id] = None
            continue
        hay, minutos = await _de_cache(inmueble, destino, modo)
        if hay:
            salida[inmueble.id] = minutos
        else:
            faltan.append(inmueble)
    if faltan:
        # Un origen por llamada (el ruteo calcula del origen a varios destinos y aquí es al revés: varios orígenes, un destino).
        resultados = await asyncio.gather(
            *(
                tiempo_de_viaje(centro_de_celda(i.celda), [destino.punto], modo)
                for i in faltan
                if i.celda is not None
            )
        )
        for inmueble, tiempos in zip(faltan, resultados, strict=True):
            minutos = tiempos[0] if tiempos else None
            salida[inmueble.id] = minutos
            await _a_cache(inmueble, destino, modo, minutos)
    return salida


__all__ = [
    "CELDA_GRADOS",
    "MAX_INDICES",
    "Destino",
    "InmuebleBasico",
    "RoutingError",
    "TopeDeDestinos",
    "celda_gruesa",
    "centro_de_celda",
    "clave_ruta",
    "destinos_guardados",
    "elegir_por_indice",
    "guardar_destino",
    "inmuebles_basicos",
    "mostrados",
    "tiempos_a_destino",
]
