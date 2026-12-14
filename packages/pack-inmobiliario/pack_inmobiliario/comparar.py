"""Comparación lado a lado de 2 o 3 inmuebles mostrados (HU-INMO-36, ADR-0162, ADR-0165).

Todo lo que sale aquí es del servidor: las cifras salen de las fichas publicadas (HU-INMO-17), de las cercanías (HU-INMO-13) y
de los tiempos de desplazamiento (HU-INMO-35); las diferencias (Δ precio, Δ minutos, Δ área) las resta el servidor. El modelo
solo escribe una frase de entrada y no ve ninguna cifra. Funciones puras (sin red ni base de datos): se prueban solas.

La dirección sigue reservada (D-SPEC-28-8): la comparación no la lleva (solo el barrio) y las distancias van a 100 m.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pack_inmobiliario.cercanias import ATRIBUCION
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.entorno import _EN_MODO, ROTULOS, formatear_distancia
from pack_inmobiliario.ficha import Ficha, _numero
from pack_inmobiliario.recomendacion import _rellenar, moneda

MIN_INDICES = 2
MAX_INDICES = 3
OPERACIONES = ("venta", "arriendo")
SIN_DATO = "—"
Cercanias = Mapping[uuid.UUID, Mapping[str, Mapping[str, Any]]]


@dataclass(frozen=True)
class Diferencia:
    """Una diferencia ya calculada: el inmueble `n` frente al `otra` por `valor` (siempre positivo)."""

    tipo: str  # "precio" | "minutos" | "area"
    n: int
    otra: int
    valor: Decimal | int


def operacion_comparada(fichas: Sequence[Ficha], pedida: str | None) -> str | None:
    """La operación en que se comparan los precios: la que pidió el cliente o, si todos los inmuebles tienen precio de venta (o
    todos canon), esa. `None` si hay operaciones mezcladas: se muestra cada valor con su operación y no se resta."""
    if pedida in OPERACIONES:
        return pedida
    if all(f.precio_venta is not None for f in fichas):
        return "venta"
    if all(f.canon_mensual is not None for f in fichas):
        return "arriendo"
    return None


def valor_de(ficha: Ficha, operacion: str | None) -> Decimal | None:
    """El precio o canon del inmueble en la operación comparada (`None` si no la ofrece)."""
    if operacion == "venta":
        return ficha.precio_venta
    if operacion == "arriendo":
        return ficha.canon_mensual
    return None


def precio_por_m2(ficha: Ficha, operacion: str | None) -> Decimal | None:
    valor = valor_de(ficha, operacion)
    if valor is None or not ficha.area_m2:
        return None
    return valor / ficha.area_m2


def diferencias(
    fichas: Sequence[tuple[int, Ficha]],
    operacion: str | None,
    tiempos: Mapping[uuid.UUID, int | None],
) -> list[Diferencia]:
    """Hasta tres diferencias entre el mejor y el peor de cada medida: precio (más barato), minutos (más cerca) y área (más
    grande). Se omite la que no se puede calcular (falta el dato en alguno) o no hay diferencia."""
    salida: list[Diferencia] = []
    for tipo, valores, mejor_es_menor in (
        ("precio", {n: valor_de(f, operacion) for n, f in fichas}, True),
        ("minutos", {n: tiempos.get(f.id) for n, f in fichas}, True),
        ("area", {n: f.area_m2 for n, f in fichas}, False),
    ):
        presentes = {n: v for n, v in valores.items() if v is not None}
        if len(presentes) < MIN_INDICES:
            continue
        # En empate gana el de menor índice, para que el resultado no dependa del orden del diccionario.
        mejor = (min if mejor_es_menor else max)(sorted(presentes), key=lambda n: presentes[n])
        peor = (max if mejor_es_menor else min)(sorted(presentes), key=lambda n: presentes[n])
        delta = abs(presentes[peor] - presentes[mejor])
        if delta == 0:
            continue
        salida.append(Diferencia(tipo, mejor, peor, delta))
    return salida


def _frase(d: Diferencia, config: InmobiliarioConfig, destino: str) -> str:
    plantilla, valor = {
        "precio": (config.texto_comparar_dif_precio, moneda(d.valor)),
        "minutos": (config.texto_comparar_dif_minutos, str(int(d.valor))),
        "area": (config.texto_comparar_dif_area, _numero(d.valor)),
    }[d.tipo]
    return _rellenar(plantilla, n=d.n, otra=d.otra, valor=valor, destino=destino)


Fila = tuple[str, list[str]]


def _filas(
    fichas: Sequence[tuple[int, Ficha]],
    operacion: str | None,
    cercanias: Cercanias,
    categorias: Sequence[str],
    tiempos: Mapping[uuid.UUID, int | None] | None,
    destino: str,
    modo: str,
    config: InmobiliarioConfig,
) -> list[Fila]:
    def columna(f: Any) -> list[str]:
        return [str(v) if v is not None else SIN_DATO for _, ficha in fichas for v in [f(ficha)]]

    filas: list[Fila] = []
    if operacion == "venta":
        filas.append(("Precio de venta", columna(lambda f: moneda(f.precio_venta) if f.precio_venta is not None else None)))
    elif operacion == "arriendo":
        filas.append(("Canon mensual", columna(lambda f: moneda(f.canon_mensual) if f.canon_mensual is not None else None)))
    else:  # operaciones mezcladas: cada uno con la suya
        filas.append(
            (
                "Precio o canon",
                columna(
                    lambda f: (
                        f"Venta {moneda(f.precio_venta)}" if f.precio_venta is not None else f"Arriendo {moneda(f.canon_mensual)}/mes"
                    )
                ),
            )
        )
    if operacion:
        filas.append(
            (
                "Por m²",
                columna(lambda f: moneda(p) if (p := precio_por_m2(f, operacion)) is not None else None),
            )
        )
    filas += [
        ("Administración", columna(lambda f: moneda(f.valor_administracion) if f.valor_administracion else None)),
        ("Área", columna(lambda f: f"{_numero(f.area_m2)} m²" if f.area_m2 else None)),
        ("Habitaciones", columna(lambda f: f.habitaciones)),
        ("Baños", columna(lambda f: _numero(f.banos) if f.banos is not None else None)),
        ("Parqueaderos", columna(lambda f: f.parqueaderos)),
        ("Estrato", columna(lambda f: f.estrato)),
    ]
    for categoria in categorias:
        valores: list[str] = []
        for _, ficha in fichas:
            propias = cercanias.get(ficha.id)
            dato = (propias or {}).get(categoria)
            if not propias:  # sin cercanías calculadas todavía: no es lo mismo que «ninguno a menos de X m»
                valores.append(config.texto_entorno_sin_datos)
            elif not dato or dato.get("distancia_m") is None:
                valores.append(f"ninguno a menos de {config.radio_cercania_max_m} m")
            else:
                nombre = dato.get("nombre") or config.texto_poi_sin_nombre
                valores.append(f"{nombre}, a {formatear_distancia(dato['distancia_m'])}")
        filas.append((ROTULOS[categoria], valores))
    if tiempos is not None:
        filas.append(
            (
                f"Tiempo {_EN_MODO.get(modo, modo)} a {destino}",
                columna(lambda f: f"{tiempos[f.id]} min" if tiempos.get(f.id) is not None else None),
            )
        )
    # Una fila sin dato en ningún inmueble no aporta nada.
    return [(etiqueta, valores) for etiqueta, valores in filas if any(v != SIN_DATO for v in valores)]


def _encabezado(n: int, ficha: Ficha) -> str:
    return f"{n}. {ficha.titulo}" + (f" · {ficha.barrio}" if ficha.barrio else "")


def _en_bloques(fichas: Sequence[tuple[int, Ficha]], filas: Sequence[Fila]) -> str:
    """WhatsApp: un bloque corto por inmueble, solo con los datos que tiene."""
    bloques = []
    for i, (n, ficha) in enumerate(fichas):
        lineas = [f"*{_encabezado(n, ficha)}*"]
        lineas += [f"• {etiqueta}: {valores[i]}" for etiqueta, valores in filas if valores[i] != SIN_DATO]
        bloques.append("\n".join(lineas))
    return "\n\n".join(bloques)


def _en_tabla(fichas: Sequence[tuple[int, Ficha]], filas: Sequence[Fila]) -> str:
    """Chat web: tabla markdown."""

    def celda(texto: str) -> str:
        return texto.replace("|", "/")

    encabezados = ["", *(celda(_encabezado(n, f)) for n, f in fichas)]
    lineas = ["| " + " | ".join(encabezados) + " |", "|" + "---|" * len(encabezados)]
    lineas += ["| " + " | ".join([celda(etiqueta), *map(celda, valores)]) + " |" for etiqueta, valores in filas]
    return "\n".join(lineas)


def bloque_comparacion(
    fichas: Sequence[tuple[int, Ficha]],
    cercanias: Cercanias,
    categorias: Sequence[str],
    operacion: str | None,
    tiempos: Mapping[uuid.UUID, int | None] | None,
    destino: str,
    modo: str,
    config: InmobiliarioConfig,
    *,
    tabla: bool,
    ruteo_caido: bool = False,
) -> str:
    """El mensaje del servidor: bloques por inmueble (o tabla en web), las diferencias y los avisos de las cifras que lo piden.

    `tiempos` es `None` si no hay destino o no se pidió; con `ruteo_caido` se dice que no se pudo calcular (nunca un tiempo de
    memoria)."""
    filas = _filas(fichas, operacion, cercanias, categorias, tiempos, destino, modo, config)
    partes = [(_en_tabla if tabla else _en_bloques)(fichas, filas)]
    frases = [_frase(d, config, destino) for d in diferencias(fichas, operacion, tiempos or {})]
    if frases:
        partes.append("\n".join([config.texto_comparar_diferencias, *(f"• {f}" for f in frases)]))
    if tiempos is not None and any(m is not None for m in tiempos.values()):
        partes.append(config.texto_sin_trafico)
    elif ruteo_caido:
        partes.append(config.texto_ruteo_no_disponible)
    if categorias and any(cercanias.get(f.id) for _, f in fichas):
        partes.append(ATRIBUCION)
    return "\n\n".join(partes)
