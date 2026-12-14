"""Datos de ejemplo del piloto (Manizales, D-31): 250 inmuebles (180 arriendo y 70 venta), 4 asesores los puntos de
interés de ejemplo (HU-INMO-13) y las zonas de ejemplo (HU-INMO-12).

Son DATOS DE EJEMPLO, no del cliente: coordenadas aproximadas por barrio con una pequeña dispersión, precios inventados y
sin propietarios ni direcciones reales. Sirven para construir y probar HU-INMO-11 a 20 antes de tener el inventario real.

Determinista (`random.Random` con semilla fija) e idempotente: un inmueble se reconoce por su `codigo` (`MZL-0001` …) y un
asesor por su `admin_id`; volver a correrlo no duplica nada. Los asesores son administradores que YA existen en el negocio
(`tenant_user`): el seed no crea cuentas.
"""

from __future__ import annotations

import random
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal

from sqlalchemy import select

from core.db.models import TenantUser
from core.db.session import get_session
from core.shared.tenant import tenant_scope
from pack_inmobiliario import cercanias, inventario, zonas
from pack_inmobiliario.models import Inmueble

TOTAL_ARRIENDO = 180
TOTAL_VENTA = 70
TOTAL_ASESORES = 4
PREFIJO = "MZL-"
CIUDAD = "Manizales"

# (barrio, latitud, longitud) aproximados de Manizales (Caldas). Ejemplo: no es cartografía.
_BARRIOS: tuple[tuple[str, float, float], ...] = (
    ("Chipre", 5.0617, -75.5303),
    ("Palermo", 5.0527, -75.4988),
    ("La Enea", 5.0319, -75.4765),
    ("Milán", 5.0661, -75.4981),
    ("Cable", 5.0627, -75.4845),
    ("Centro", 5.0689, -75.5174),
    ("Villamaría", 5.0455, -75.5156),
    ("Rosales", 5.0735, -75.5059),
    ("Los Alcázares", 5.0580, -75.4912),
    ("La Sultana", 5.0742, -75.5201),
)
_TIPOS = ("apartamento", "apartamento", "apartamento", "casa", "casa", "local", "oficina", "bodega", "lote", "finca")
_CARACTERISTICAS = ("ascensor", "balcon", "gimnasio", "mascotas", "piscina", "porteria_24h", "terraza", "amoblado")
_ESTADOS = ("publicado",) * 17 + ("borrador", "en_validacion", "reservado")


def _generar(rng: random.Random, n: int, operacion: str) -> dict[str, object]:
    barrio, lat, lng = rng.choice(_BARRIOS)
    tipo = rng.choice(_TIPOS)
    habitaciones = 0 if tipo in {"local", "oficina", "bodega", "lote"} else rng.randint(1, 5)
    area = Decimal(rng.randint(28, 320))
    if operacion == "arriendo":
        precios = {"canon_mensual": Decimal(rng.randrange(600_000, 4_500_001, 50_000))}
    else:
        precios = {"precio_venta": Decimal(rng.randrange(120_000_000, 950_000_001, 5_000_000))}
    return {
        "codigo": f"{PREFIJO}{n:04d}",
        "operacion": operacion,
        "tipo": tipo,
        "titulo": f"{tipo.capitalize()} en {operacion} en {barrio}, {CIUDAD}",
        "descripcion": f"{tipo.capitalize()} de {area} m² en el barrio {barrio}. Datos de ejemplo del piloto.",
        "habitaciones": habitaciones,
        "banos": Decimal(str(rng.choice((1, 1.5, 2, 2.5, 3)))) if habitaciones else None,
        "area_construida_m2": area,
        "estrato": rng.randint(2, 6),
        "parqueaderos": rng.randint(0, 2),
        "caracteristicas": sorted(rng.sample(_CARACTERISTICAS, rng.randint(0, 4))),
        "barrio_texto": barrio,
        "ciudad": CIUDAD,
        # Dispersión de ~±400 m alrededor del barrio.
        "lat": round(lat + rng.uniform(-0.004, 0.004), 6),
        "lng": round(lng + rng.uniform(-0.004, 0.004), 6),
        "ubicacion_fuente": "import",
        "ubicacion_precision": "barrio",
        **precios,
    }


# Puntos de interés de ejemplo (HU-INMO-13): fuente `osm` y `fuente_id` `ejemplo/…`: el primer refresco real de
# OpenStreetMap de la ciudad los retira solos (los puntos de `fuente = 'negocio'` son las correcciones del negocio). Coordenadas APROXIMADAS: no son cartografía.
_PUNTOS_EJEMPLO: tuple[tuple[str, str, float, float], ...] = (
    ("universidad", "Universidad de Caldas (ejemplo)", 5.0568, -75.4893),
    ("universidad", "Universidad Nacional, sede Manizales (ejemplo)", 5.0556, -75.4929),
    ("universidad", "Universidad de Manizales (ejemplo)", 5.0603, -75.4985),
    ("hospital", "Hospital de Caldas (ejemplo)", 5.0617, -75.4960),
    ("hospital", "Clínica de Villamaría (ejemplo)", 5.0450, -75.5170),
    ("transporte_masivo", "Estación del Cable aéreo, Fundadores (ejemplo)", 5.0627, -75.4845),
    ("transporte_masivo", "Terminal de transportes (ejemplo)", 5.0517, -75.4828),
    ("transporte_masivo", "Estación Betania (ejemplo)", 5.0710, -75.5170),
    ("centro_comercial", "Centro comercial Avenida Santander (ejemplo)", 5.0577, -75.4882),
    ("centro_comercial", "Centro comercial del Centro (ejemplo)", 5.0693, -75.5128),
    ("parque", "Parque Los Fundadores (ejemplo)", 5.0631, -75.4851),
    ("parque", "Parque Antonio Nariño (ejemplo)", 5.0715, -75.5163),
)
# Por barrio, uno de estos con una dispersión corta: sin ellos las cercanías de ejemplo quedarían casi todas vacías.
_POR_BARRIO = (
    ("colegio", "Colegio de ejemplo"),
    ("colegio", "Escuela de ejemplo"),
    ("supermercado", "Supermercado de ejemplo"),
    ("parque", "Parque de ejemplo"),
    ("transporte_masivo", "Parada de ejemplo"),
)


def _puntos_de_ejemplo() -> list[cercanias.PoiOsm]:
    rng = random.Random(1328)
    puntos = [
        cercanias.PoiOsm(categoria, nombre, lat, lng, f"ejemplo/{n:03d}")
        for n, (categoria, nombre, lat, lng) in enumerate(_PUNTOS_EJEMPLO, start=1)
    ]
    for barrio, lat, lng in _BARRIOS:
        for categoria, base in _POR_BARRIO:
            n = len(puntos) + 1
            puntos.append(
                cercanias.PoiOsm(
                    categoria,
                    f"{base} en {barrio}",
                    round(lat + rng.uniform(-0.006, 0.006), 6),
                    round(lng + rng.uniform(-0.006, 0.006), 6),
                    f"ejemplo/{n:03d}",
                )
            )
    return puntos


# Zonas de ejemplo (HU-INMO-12): dos municipios, y un cuadrado de ~1,1 km alrededor del centro de cada barrio. Son
# rectángulos APROXIMADOS, no cartografía: el primer refresco de OpenStreetMap trae los contornos reales (los de ejemplo
# tienen `fuente_id` `ejemplo/…` y ese refresco los retira). Un barrio de Manizales y uno de Villamaría con el mismo
# nombre sirven para ver la lista de desambiguación.
_MEDIO_LADO = 0.005  # grados (~550 m)
_MUNICIPIOS: tuple[tuple[str, float, float, float, float], ...] = (  # nombre, sur, oeste, norte, este
    ("Manizales", 5.0200, -75.5450, 5.0900, -75.4600),
    ("Villamaría", 4.9900, -75.5450, 5.0480, -75.4950),
)
_ALIAS = {"Centro": ("centro de manizales", "el centro"), "Cable": ("cable aereo", "los fundadores")}


def _rectangulo(sur: float, oeste: float, norte: float, este: float) -> str:
    return f"MULTIPOLYGON((({oeste} {sur},{este} {sur},{este} {norte},{oeste} {norte},{oeste} {sur})))"


def _zonas_de_ejemplo() -> list[zonas.ZonaOsm]:
    municipios = [
        zonas.ZonaOsm(nombre, "municipio", _rectangulo(s, o, n, e), f"ejemplo/m{i}", contexto="urbano")
        for i, (nombre, s, o, n, e) in enumerate(_MUNICIPIOS, start=1)
    ]
    barrios = [
        zonas.ZonaOsm(
            nombre,
            "barrio",
            _rectangulo(lat - _MEDIO_LADO, lng - _MEDIO_LADO, lat + _MEDIO_LADO, lng + _MEDIO_LADO),
            f"ejemplo/b{i}",
            alias=tuple(_ALIAS.get(nombre, ())),
            contexto="suburbano" if nombre in {"Chipre", "La Enea"} else "urbano",
        )
        for i, (nombre, lat, lng) in enumerate(_BARRIOS, start=1)
    ]
    return municipios + barrios


async def sembrar_zonas_piloto() -> int:
    """Siembra las zonas de ejemplo de Manizales en el negocio actual, las cuelga de su municipio y asigna `zona_id` a los
    inmuebles ya sembrados. Idempotente (el upsert reconoce `fuente_id`). Devuelve cuántas zonas hay en el ejemplo."""
    ejemplo = _zonas_de_ejemplo()
    await zonas.escribir_zonas(ejemplo, ciudad=CIUDAD)
    await zonas.asignar_padres()
    await zonas.reasignar_zonas_de_inmuebles()
    return len(ejemplo)


async def sembrar_pois_piloto() -> int:
    """Siembra los puntos de interés de ejemplo de Manizales en el negocio actual y calcula las cercanías de sus
    inmuebles publicados. Idempotente (el upsert reconoce `fuente_id`). Devuelve cuántos puntos hay en el ejemplo."""
    puntos = _puntos_de_ejemplo()
    await cercanias.escribir_pois(puntos, ciudad=CIUDAD)
    await cercanias.recalcular_negocio()
    return len(puntos)


async def administradores_del_negocio(tenant_id: uuid.UUID, limite: int = TOTAL_ASESORES) -> list[uuid.UUID]:
    """Los primeros administradores del negocio (por antigüedad) para usarlos de asesores del piloto."""
    async with get_session() as session:
        filas = await session.execute(
            select(TenantUser.admin_id)
            .where(TenantUser.tenant_id == tenant_id)
            .order_by(TenantUser.created_at, TenantUser.admin_id)
            .limit(limite)
        )
        return [f[0] for f in filas]


async def sembrar_piloto(tenant_id: uuid.UUID, admin_ids: Sequence[uuid.UUID]) -> list[str]:
    """Siembra los asesores (los `admin_ids` dados, hasta 4) y los 250 inmuebles. Devuelve los pasos hechos."""
    if not admin_ids:
        return ["inmobiliario: sin administradores en el negocio; no se sembró el piloto (crea al menos uno)"]
    admin_ids = list(admin_ids)[:TOTAL_ASESORES]
    pasos: list[str] = []
    async with tenant_scope(tenant_id):
        for orden, admin_id in enumerate(admin_ids):
            await inventario.registrar_asesor(admin_id, operaciones=("venta", "arriendo"), orden_rotacion=orden)
        if len(admin_ids) < TOTAL_ASESORES:
            pasos.append(f"inmobiliario: {len(admin_ids)} de {TOTAL_ASESORES} asesores (faltan administradores)")

        rng = random.Random(28)
        filas = [_generar(rng, n, "arriendo") for n in range(1, TOTAL_ARRIENDO + 1)] + [
            _generar(rng, TOTAL_ARRIENDO + n, "venta") for n in range(1, TOTAL_VENTA + 1)
        ]
        async with get_session() as session:
            existentes = set(
                (
                    await session.execute(
                        select(Inmueble.codigo).where(
                            Inmueble.tenant_id == tenant_id, Inmueble.codigo.like(f"{PREFIJO}%"), Inmueble.deleted_at.is_(None)
                        )
                    )
                ).scalars()
            )
            nuevos = 0
            for posicion, fila in enumerate(filas):
                if fila["codigo"] in existentes:
                    continue
                estado = _ESTADOS[posicion % len(_ESTADOS)]
                session.add(
                    Inmueble(
                        **fila,  # type: ignore[arg-type]
                        estado_comercial=estado,
                        asesor_admin_id=admin_ids[posicion % len(admin_ids)],
                        publicado_at=datetime.now(UTC) if estado in {"publicado", "reservado"} else None,
                    )
                )
                nuevos += 1
        pasos.append(f"inmobiliario: {len(admin_ids)} asesores y {nuevos} inmuebles de ejemplo nuevos ({len(filas)} en total)")
        pasos.append(f"inmobiliario: {await sembrar_zonas_piloto()} zonas de ejemplo (barrios y municipios) y la zona de cada inmueble")
        pasos.append(f"inmobiliario: {await sembrar_pois_piloto()} puntos de interés de ejemplo y sus cercanías")
    return pasos
