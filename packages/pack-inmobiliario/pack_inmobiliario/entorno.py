"""Bloques deterministas de entorno y desplazamiento (HU-INMO-35, ADR-0162 §1).

Las cifras (distancias a 100 m, conteos, minutos a 5) las arma el servidor y salen en `_safe_append`: el modelo pone una
frase de entrada y no las repite. Los textos que acompañan (aviso de «sin tráfico», «no disponible», seguridad) son de la
configuración del negocio (ADR-0017). Aquí no hay red ni base de datos: son funciones puras que se prueban solas.

Sin rasgos sensibles: no hay puntaje, ranking ni juicio de un barrio. Lo único que se cuenta son los puntos de interés
(HU-INMO-13) que hay a su alrededor y se atribuye a OpenStreetMap.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from pack_inmobiliario.cercanias import ATRIBUCION, ETIQUETAS_OSM, redondear_distancia
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.desplazamiento import Destino, InmuebleBasico

# Orden y rótulo de las categorías en el bloque; son las del cálculo de cercanías (HU-INMO-13).
ROTULOS: dict[str, str] = {
    "colegio": "Colegio",
    "universidad": "Universidad",
    "transporte_masivo": "Transporte masivo",
    "supermercado": "Supermercado",
    "parque": "Parque",
    "hospital": "Hospital",
    "centro_comercial": "Centro comercial",
}
assert tuple(ROTULOS) == tuple(
    ETIQUETAS_OSM
)  # el bloque cubre exactamente las categorías que se calculan
_EN_MODO = {"carro": "en carro", "bici": "en bici", "pie": "a pie"}

Cercanias = Mapping[uuid.UUID, Mapping[str, Mapping[str, Any]]]


def formatear_distancia(distancia_m: int | float | None) -> str:
    """Distancia ya redondeada a 100 m: «300 m» o «1,5 km»."""
    redondeada = redondear_distancia(distancia_m)
    if redondeada is None:
        return ""
    return (
        f"{redondeada} m"
        if redondeada < 1000
        else f"{redondeada / 1000:.1f}".replace(".", ",") + " km"
    )


def _encabezado(n: int, inmueble: InmuebleBasico) -> str:
    barrio = f" · {inmueble.barrio}" if inmueble.barrio else ""
    return f"*{n}. {inmueble.rotulo}*{barrio}"


def bloque_entorno(
    inmuebles: Sequence[tuple[int, InmuebleBasico]],
    cercanias: Cercanias,
    config: InmobiliarioConfig,
    categoria: str | None = None,
) -> str:
    """Por inmueble y categoría: el punto más cercano con su distancia a 100 m y cuántos hay en `radio_conteo_m`.

    `inmuebles` trae el índice que el cliente ve (la posición en la lista que se le mostró)."""
    # Transporte público: solo la estación de transporte masivo más cercana; jamás un tiempo en bus (no hay datos para eso).
    partes: list[str] = [config.texto_transporte_publico] if categoria == "transporte_masivo" else []
    hubo_datos = False
    for n, inmueble in inmuebles:
        lineas = [_encabezado(n, inmueble)]
        propias = cercanias.get(inmueble.id) or {}
        if not propias:
            lineas.append(config.texto_entorno_sin_datos)
        for cat, rotulo in ROTULOS.items():
            if categoria and cat != categoria:
                continue
            dato = propias.get(cat)
            if not dato or dato.get("distancia_m") is None:
                continue
            hubo_datos = True
            nombre = dato.get("nombre") or config.texto_poi_sin_nombre
            lineas.append(
                f"• {rotulo}: {nombre}, a {formatear_distancia(dato['distancia_m'])} "
                f"({int(dato.get('conteo_radio') or 0)} en {config.radio_conteo_m} m)"
            )
        if categoria and len(lineas) == 1:
            lineas.append(f"• {ROTULOS[categoria]}: ninguno a menos de {config.radio_cercania_max_m} m")
        partes.append("\n".join(lineas))
    if hubo_datos:
        partes.append(ATRIBUCION)
    return "\n\n".join(partes)


def bloque_desplazamiento(
    inmuebles: Sequence[tuple[int, InmuebleBasico]],
    tiempos: Mapping[uuid.UUID, int | None],
    destino: Destino,
    modo: str,
    config: InmobiliarioConfig,
) -> str:
    """Minutos (ya redondeados a 5 por el ruteo) de cada inmueble al destino, con el aviso de «sin tráfico»."""
    lineas = [f"Tiempo {_EN_MODO.get(modo, modo)} hasta {destino.nombre}:"]
    for n, inmueble in inmuebles:
        minutos = tiempos.get(inmueble.id)
        resultado = f"{minutos} min" if minutos is not None else "sin ruta calculada"
        lineas.append(f"• {n}. {inmueble.rotulo}: {resultado}")
    lineas.append(config.texto_sin_trafico)
    return "\n".join(lineas)
