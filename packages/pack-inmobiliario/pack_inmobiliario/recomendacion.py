"""Recomendaciones explicadas y relajación de filtros (ADR-0156, HU-INMO-15, design.md «Recomendación»).

Sobre los candidatos que dejan los filtros duros de `busqueda.py` (hasta `candidatos_max`, 200) el SERVIDOR calcula el
puntaje, redacta las razones y, si no hay nada, propone ajustes con conteos reales. El modelo solo presenta lo que sale de aquí.

- **Puntaje.** `score = Σ wₖ·sₖ / Σ wₖ` sobre los factores que aplican a esta búsqueda (sin presupuesto, el precio no puntúa):
  precio, ubicación, tamaño y habitaciones, características deseables, cercanías pedidas y calidad del aviso. Los pesos son
  de la configuración del negocio. Las preferencias implícitas aprendidas del feedback (HU-INMO-16) entran como un factor más, con tope por atributo.
- **Explicación.** De los factores que más aportaron salen 2 o 3 razones con los valores del servidor (precio, distancia
  redondeada a 100 m, características). El texto de cada razón es de la configuración (ADR-0017), no del modelo.
- **Relajación.** Con 0 resultados se prueba la escalera configurable (presupuesto, radio o zonas vecinas, una habitación
  menos, quitar cercanías, tipo alternativo). Cada paso se mide APARTE contra los filtros originales, con su conteo real, y
  la escalera se detiene en el primer paso que da `min_sin_relajar` o más. Nunca se relaja la operación, las
  características indispensables, el texto ni lo que el cliente declaró en `indispensables`.
- **Lo descartado no vuelve.** Los inmuebles que el cliente marcó «no me interesa» (`recomendaciones.feedback`) se excluyen
  de toda búsqueda suya posterior.
- **Privacidad.** Ninguna razón lleva la distancia exacta: se redondea a 100 m (D-SPEC-28-8) y el desempate usa la distancia
  redondeada, como en HU-INMO-14.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from core.db.session import get_session
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import busqueda, cercanias
from pack_inmobiliario.busqueda import Filtros, Inmueble, Punto
from pack_inmobiliario.config import InmobiliarioConfig

PASOS = ("presupuesto", "radio", "habitaciones", "cercanias", "tipo")
PREFIJO_RELAJACION = "rel:"
MAX_RAZONES = 3
MIN_RAZONES = 2
LARGO_DESCRIPCION_COMPLETA = 80
MAX_MOTIVO = 200
ATRIBUTO_PARQUEADERO = "parqueadero"
FEEDBACKS_CLIENTE = ("me_interesa", "no_me_interesa")
_NOMBRE_CATEGORIA = {
    "transporte_masivo": "transporte masivo",
    "centro_comercial": "centro comercial",
}


class PasoNoAplicable(ValueError):
    """El cliente (o el modelo) pidió relajar algo que no se puede: es indispensable, no hay con qué o no cambia nada."""


# ------------------------------------------------------------------------------------------------ resultados
@dataclass(frozen=True)
class Razon:
    factor: str
    texto: str


@dataclass(frozen=True)
class Recomendado:
    inmueble: Inmueble
    score: float
    razones: list[Razon]
    sobre_presupuesto: bool
    cercanias: dict[str, int] = field(default_factory=dict)  # categoría → distancia REDONDEADA, solo las pedidas

    def explicacion(self) -> list[dict[str, str]]:
        return [{"factor": r.factor, "texto": r.texto} for r in self.razones]


@dataclass(frozen=True)
class Sugerencia:
    paso: str
    rotulo: str  # título corto para la lista (≤ 24), con el valor del servidor
    conteo: int  # cuántos inmuebles darían con ese ajuste, sin los descartados


@dataclass(frozen=True)
class Resultado:
    recomendados: list[Recomendado]
    total: int  # cuántos cumplen los filtros aplicados (sin los descartados)
    latencia_ms: int
    sugerencias: list[Sugerencia] = field(default_factory=list)
    relajado: Sugerencia | None = None  # el ajuste que el cliente eligió y se aplicó


@dataclass(frozen=True)
class _Ajuste:
    filtros: Filtros
    valor: str  # el valor nuevo para el rótulo («$3.630.000», «1,5 km»…)


# ------------------------------------------------------------------------------------------------ formato
def moneda(valor: Decimal | float | int | None) -> str:
    if valor is None:
        return ""
    return "$" + f"{int(valor):,}".replace(",", ".")


def _km(metros: int) -> str:
    return f"{metros / 1000:.1f}".replace(".", ",") + " km" if metros >= 1000 else f"{metros} m"


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _legible(clave: str) -> str:
    return clave.replace("_", " ")


def _rellenar(plantilla: str, **valores: Any) -> str:
    """Plantilla del negocio con `{valor}`/`{lugar}`/`{categoria}`. Sustitución literal, NO `str.format`: el texto lo edita el
    negocio y un hueco con atributos o formato (`{valor.x}`, `{valor:>999999999}`) no puede romper ni agotar el proceso."""
    texto = plantilla
    for nombre, valor in valores.items():
        texto = texto.replace("{" + nombre + "}", str(valor))
    return texto


def pesos(config: InmobiliarioConfig) -> dict[str, float]:
    return {
        "precio": config.peso_precio,
        "ubicacion": config.peso_ubicacion,
        "tamano": config.peso_tamano,
        "deseables": config.peso_deseables,
        "cercanias": config.peso_cercanias,
        "calidad": config.peso_calidad,
        "implicitas": config.peso_implicitas,
    }


# ------------------------------------------------------------------------------------------------ puntaje
def _factor_precio(i: Inmueble, original: Filtros, config: InmobiliarioConfig) -> tuple[float, str] | None:
    if original.precio_max is None or i.precio is None:
        return None
    tope = original.precio_max * (Decimal(100) + Decimal(config.tolerancia_presupuesto_pct)) / Decimal(100)
    if i.precio <= original.precio_max:
        return 1.0, _rellenar(config.texto_razon_precio_dentro, valor=moneda(i.precio))
    if i.precio <= tope:
        tramo = tope - original.precio_max
        s = 0.5 if tramo == 0 else 1.0 - 0.5 * float((i.precio - original.precio_max) / tramo)
        return s, _rellenar(config.texto_razon_precio_sobre, valor=moneda(i.precio))
    return 0.25, _rellenar(config.texto_razon_precio_sobre, valor=moneda(i.precio))  # solo tras relajar el presupuesto


def _factor_ubicacion(
    i: Inmueble, original: Filtros, punto: Punto | None, relajado: str | None, config: InmobiliarioConfig
) -> tuple[float, str] | None:
    if punto is None:
        return None
    if original.por_zona:
        if relajado == "radio":  # con zonas vecinas ya no es «en la zona» que pidió: no se afirma que lo está
            return 0.7, _rellenar(config.texto_razon_ubicacion_zona, valor=i.barrio) if i.barrio else ""
        return 1.0, _rellenar(config.texto_razon_ubicacion_zona, valor=punto.zona_nombre or i.barrio or "la zona")
    if original.radio_m is None or i.distancia_m is None:
        return None
    radio = float(original.radio_m)
    d = float(cercanias.redondear_distancia(i.distancia_m) or 100)  # el puntaje usa la distancia redondeada: no delata el orden
    s = 1.0 if d <= radio else max(0.0, 1.0 - (d - radio) / (0.5 * radio))
    # La razón se guarda en `recomendaciones.explicacion`: nunca el texto que escribió el cliente (una dirección), solo un
    # lugar público (POI o zona) o una etiqueta genérica.
    publico = punto.nombre if punto.fuente in ("poi", "zona") else None
    lugar = publico or punto.zona_nombre or "el lugar que elegiste"
    return s, _rellenar(config.texto_razon_ubicacion_cerca, valor=cercanias.redondear_distancia(i.distancia_m), lugar=lugar)


def _singular(n: int, uno: str, varios: str) -> str:
    return f"{n} {uno if n == 1 else varios}"


def _factor_tamano(i: Inmueble, original: Filtros, config: InmobiliarioConfig) -> tuple[float, str] | None:
    partes: list[float] = []
    if original.habitaciones_min:
        h = i.habitaciones or 0
        partes.append(1.0 if h >= original.habitaciones_min else 0.5 if h == original.habitaciones_min - 1 else 0.0)
    if original.area_min is not None:
        partes.append(1.0 if i.area_m2 is not None and i.area_m2 >= original.area_min else 0.0)
    if not partes:
        return None
    detalle = []
    if i.habitaciones:
        detalle.append(_singular(i.habitaciones, "habitación", "habitaciones"))
    if i.area_m2 is not None:
        detalle.append(f"{int(i.area_m2)} m²")
    return sum(partes) / len(partes), _rellenar(config.texto_razon_tamano, valor=" y ".join(detalle))


def _factor_deseables(i: Inmueble, original: Filtros, config: InmobiliarioConfig) -> tuple[float, str] | None:
    if not original.deseables:
        return None
    tiene = [c for c in original.deseables if c in i.caracteristicas]
    s = len(tiene) / len(original.deseables)
    return s, _rellenar(config.texto_razon_deseable, valor=" y ".join(_legible(c) for c in tiene))


def _factor_cercanias(
    original: Filtros, cercanas: dict[str, dict[str, Any]], config: InmobiliarioConfig
) -> tuple[float, str, dict[str, int]] | None:
    if not original.cercanias:
        return None
    parciales: list[float] = []
    mejor: tuple[float, str, int] | None = None
    distancias: dict[str, int] = {}
    for categoria, pedida in original.cercanias.items():
        d = cercanas.get(categoria, {}).get("distancia_m")
        d = None if d is None else cercanias.redondear_distancia(d)
        s = 0.0 if d is None else 1.0 if d <= pedida else max(0.0, 1.0 - (d - pedida) / pedida)
        parciales.append(s)
        if d is not None:
            distancias[categoria] = cercanias.redondear_distancia(d) or 100
        if s > 0 and (mejor is None or s > mejor[0]):
            mejor = (s, categoria, distancias[categoria])
    texto = (
        _rellenar(config.texto_razon_cercania, categoria=_NOMBRE_CATEGORIA.get(mejor[1], mejor[1]), valor=mejor[2])
        if mejor
        else ""
    )
    return sum(parciales) / len(parciales), texto, distancias


def _factor_calidad(i: Inmueble, fotos: int, config: InmobiliarioConfig, ahora: datetime) -> tuple[float, str]:
    reciente = i.publicado_at is not None and ahora - i.publicado_at <= timedelta(days=config.dias_aviso_reciente)
    s = (
        (0.4 if fotos >= config.fotos_calidad else 0.0)
        + (0.3 if i.largo_descripcion >= LARGO_DESCRIPCION_COMPLETA else 0.0)
        + (0.3 if reciente else 0.0)
    )
    return s, _rellenar(config.texto_razon_calidad, valor=fotos) if s >= 0.7 else ""


def tiene_atributo(i: Inmueble, atributo: str) -> bool:
    """Si el inmueble tiene ese atributo: `parqueadero` por su número de parqueaderos, los demás por sus características."""
    if atributo == ATRIBUTO_PARQUEADERO:
        return bool(i.parqueaderos)
    return atributo in i.caracteristicas


def _factor_implicitas(i: Inmueble, implicitas: dict[str, float], config: InmobiliarioConfig) -> tuple[float, str] | None:
    """Preferencias aprendidas del feedback (HU-INMO-16), SOLO sobre atributos del inmueble. Cada peso ya viene con su tope;
    el factor es la suma de los pesos de lo que el inmueble SÍ tiene, sin pasar de 1."""
    pesos_ = {a: min(max(float(w), 0.0), config.implicitas_tope) for a, w in implicitas.items() if w}
    if not pesos_:
        return None
    tiene = [a for a in pesos_ if tiene_atributo(i, a)]
    s = min(1.0, sum(pesos_[a] for a in tiene))
    return s, _rellenar(config.texto_razon_deseable, valor=" y ".join(_legible(a) for a in tiene)) if tiene else ""


def puntuar(
    i: Inmueble,
    original: Filtros,
    punto: Punto | None,
    config: InmobiliarioConfig,
    *,
    cercanas: dict[str, dict[str, Any]] | None = None,
    fotos: int = 0,
    relajado: str | None = None,
    ahora: datetime | None = None,
    implicitas: dict[str, float] | None = None,
) -> Recomendado:
    """Puntaje (0 a 1) y 2 o 3 razones de un candidato frente a lo que el cliente pidió ORIGINALMENTE (`original`, no los
    filtros relajados): así lo que entra por una relajación puntúa más bajo que lo que cumplía todo."""
    ahora = ahora or datetime.now(UTC)
    w = pesos(config)
    calculados: dict[str, tuple[float, str]] = {}
    for nombre, calculo in (
        ("precio", _factor_precio(i, original, config)),
        ("ubicacion", _factor_ubicacion(i, original, punto, relajado, config)),
        ("tamano", _factor_tamano(i, original, config)),
        ("deseables", _factor_deseables(i, original, config)),
        ("calidad", _factor_calidad(i, fotos, config, ahora)),
    ):
        if calculo is not None:
            calculados[nombre] = calculo
    implicito = _factor_implicitas(i, implicitas, config) if implicitas else None
    if implicito is not None:
        calculados["implicitas"] = implicito
    cerca = _factor_cercanias(original, cercanas or {}, config)
    if cerca is not None:
        calculados["cercanias"] = (cerca[0], cerca[1])

    suma_pesos = sum(w[f] for f in calculados)
    score = sum(w[f] * s for f, (s, _) in calculados.items()) / suma_pesos if suma_pesos > 0 else 0.0
    # Razones: los factores que más aportaron (peso × valor), solo los que dicen algo.
    orden = sorted(
        (f for f, (s, t) in calculados.items() if s > 0 and t),
        key=lambda f: (-w[f] * calculados[f][0], list(w).index(f)),
    )
    razones = [Razon(f, calculados[f][1]) for f in orden[:MAX_RAZONES]]
    if len(razones) < MIN_RAZONES:  # relleno con hechos del inmueble (nunca inventados)
        base = " en ".join(p for p in (i.tipo.capitalize(), i.barrio) if p)
        if base and all(r.factor != "tipo" for r in razones):
            razones.append(Razon("tipo", _rellenar(config.texto_razon_tipo, valor=base)))
        if len(razones) < MIN_RAZONES and i.precio is not None and all(r.factor != "precio" for r in razones):
            razones.append(Razon("precio", _rellenar(config.texto_razon_precio, valor=moneda(i.precio))))
    sobre = bool(original.precio_max is not None and i.precio is not None and i.precio > original.precio_max)
    return Recomendado(
        i,
        round(min(max(score, 0.0), 1.0), 4),
        razones,
        sobre,
        cerca[2] if cerca is not None else {},
    )


def ordenar(candidatos: list[Recomendado]) -> list[Recomendado]:
    """Mayor puntaje primero; a igual puntaje, el más cerca (por la distancia REDONDEADA), el más reciente y el código."""

    def clave(r: Recomendado) -> tuple[float, float, float, str]:
        i = r.inmueble
        cerca = cercanias.redondear_distancia(i.distancia_m)
        reciente = i.publicado_at.timestamp() if i.publicado_at else 0.0
        return (-r.score, float(cerca) if cerca is not None else float("inf"), -reciente, i.codigo)

    return sorted(candidatos, key=clave)


# ------------------------------------------------------------------------------------------------ relajación
async def zonas_vecinas(zona_id: uuid.UUID) -> list[uuid.UUID]:
    """Zonas que tocan a la dada (`ST_Touches`) en el negocio actual. Acotado primero por la caja de la zona."""
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT v.id FROM pack_inmobiliario_zonas z JOIN pack_inmobiliario_zonas v "
                    "ON v.tenant_id = z.tenant_id AND v.id <> z.id AND v.deleted_at IS NULL "
                    "AND v.geom && z.geom AND ST_Touches(v.geom, z.geom) "
                    "WHERE z.tenant_id = :tenant_id AND z.id = :zona AND z.deleted_at IS NULL AND z.geom IS NOT NULL ORDER BY v.id LIMIT 12"
                ),
                {"tenant_id": _tenant(), "zona": zona_id},
            )
        ).all()
    return [f.id for f in filas]


async def _ajuste(paso: str, filtros: Filtros, punto: Punto | None, config: InmobiliarioConfig) -> _Ajuste | None:
    """El ajuste de un paso de la escalera, o `None` si no aplica (indispensable, o no habría ningún cambio)."""
    if paso in filtros.indispensables:
        return None
    if paso == "presupuesto":
        if filtros.precio_max is None:
            return None
        nuevo = (filtros.precio_max * (Decimal(100) + Decimal(config.relajar_presupuesto_pct)) / Decimal(100)).quantize(Decimal(1))
        tope_real = nuevo * (Decimal(100) + Decimal(config.tolerancia_presupuesto_pct)) / Decimal(100)
        return _Ajuste(replace(filtros, precio_max=nuevo), moneda(tope_real))  # el rótulo dice hasta dónde llega de verdad
    if paso == "radio":
        if punto is None:
            return None
        if filtros.por_zona and punto.zona_id is not None:
            vecinas = await zonas_vecinas(punto.zona_id)
            if not vecinas or set(vecinas) <= set(filtros.zonas_extra):
                return None
            return _Ajuste(replace(filtros, zonas_extra=tuple(vecinas)), "zonas vecinas")
        if filtros.radio_m is None:
            return None
        nuevo_m = min(busqueda.a_paso(int(filtros.radio_m * config.relajar_radio_factor)), busqueda.a_paso(config.radio_max_m))
        if nuevo_m <= filtros.radio_m:
            return None
        return _Ajuste(replace(filtros, radio_m=nuevo_m), _km(nuevo_m))
    if paso == "habitaciones":
        if not filtros.habitaciones_min or filtros.habitaciones_min <= 1:
            return None
        return _Ajuste(replace(filtros, habitaciones_min=filtros.habitaciones_min - 1), str(filtros.habitaciones_min - 1))
    if paso == "cercanias":
        if not filtros.cercanias:
            return None
        return _Ajuste(replace(filtros, cercanias={}), "")
    if paso == "tipo":
        if not filtros.tipos:
            return None
        validos = {t.lower() for t in config.tipos_inmueble}
        alternos = [a for t in filtros.tipos for a in config.tipos_alternativos.get(t, []) if a.lower() in validos]
        nuevos = tuple(dict.fromkeys([*filtros.tipos, *alternos]))
        if nuevos == filtros.tipos:
            return None
        return _Ajuste(replace(filtros, tipos=nuevos), ", ".join(a for a in nuevos if a not in filtros.tipos))
    return None


def _rotulo(paso: str, valor: str, config: InmobiliarioConfig) -> str:
    plantilla = getattr(config, f"rotulo_rel_{paso}")
    return _rellenar(plantilla, valor=valor)[:24]


async def sugerir(
    filtros: Filtros, punto: Punto | None, config: InmobiliarioConfig, excluir: Sequence[uuid.UUID]
) -> list[Sugerencia]:
    """Escalera de relajación para una búsqueda sin resultados. Cada paso se mide aparte con su conteo real; se detiene en el
    primero que da `min_sin_relajar` o más. Solo se devuelven los pasos con al menos un resultado."""
    sugerencias: list[Sugerencia] = []
    for paso in config.orden_relajacion:
        ajuste = await _ajuste(paso, filtros, punto, config)
        if ajuste is None:
            continue
        medido = await busqueda.buscar(ajuste.filtros, punto, config, limite=1, excluir=excluir)
        if medido.total > 0:
            sugerencias.append(Sugerencia(paso, _rotulo(paso, ajuste.valor, config), medido.total))
        if medido.total >= config.min_sin_relajar:
            break
    return sugerencias


# ------------------------------------------------------------------------------------------------ datos de apoyo
async def _fotos(ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not ids:
        return {}
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT inmueble_id, count(*) AS n FROM pack_inmobiliario_medios "
                    "WHERE tenant_id = :tenant_id AND inmueble_id = ANY(:ids) AND tipo = 'foto' AND deleted_at IS NULL "
                    "GROUP BY inmueble_id"
                ),
                {"tenant_id": _tenant(), "ids": list(ids)},
            )
        ).all()
    return {f.inmueble_id: int(f.n) for f in filas}


async def descartados(customer_id: uuid.UUID) -> list[uuid.UUID]:
    """Inmuebles cuya ÚLTIMA reacción de este cliente es «no me interesa»: no vuelven a salir."""
    async with get_session() as session:
        filas = (
            await session.execute(
                text(
                    "SELECT inmueble_id FROM ("
                    " SELECT DISTINCT ON (r.inmueble_id) r.inmueble_id, r.feedback"
                    "   FROM pack_inmobiliario_recomendaciones r"
                    "   JOIN pack_inmobiliario_busquedas b ON b.tenant_id = r.tenant_id AND b.id = r.busqueda_id"
                    "  WHERE r.tenant_id = :tenant_id AND b.customer_id = :customer_id AND r.feedback IS NOT NULL"
                    "  ORDER BY r.inmueble_id, r.feedback_at DESC) ultimo "
                    "WHERE feedback = 'no_me_interesa'"
                ),
                {"tenant_id": _tenant(), "customer_id": customer_id},
            )
        ).all()
    return [f.inmueble_id for f in filas]


# ------------------------------------------------------------------------------------------------ orquestación
async def recomendar(
    filtros: Filtros,
    punto: Punto | None,
    config: InmobiliarioConfig,
    *,
    excluir: Sequence[uuid.UUID] = (),
    relajar: str | None = None,
    ahora: datetime | None = None,
    implicitas: dict[str, float] | None = None,
) -> Resultado:
    """Busca, puntúa y explica. Con `relajar` aplica ese ajuste (el que el cliente eligió de las sugerencias); sin resultados y
    sin `relajar`, devuelve las sugerencias con sus conteos."""
    inicio = time.perf_counter()
    consulta, elegido = filtros, None
    if relajar is not None:
        ajuste = await _ajuste(relajar, filtros, punto, config) if relajar in PASOS else None
        if ajuste is None:
            raise PasoNoAplicable(
                f"No se puede relajar «{relajar}»: es indispensable para el cliente o no hay nada que ajustar en esa búsqueda."
            )
        consulta = ajuste.filtros
        elegido = Sugerencia(relajar, _rotulo(relajar, ajuste.valor, config), 0)

    res = await busqueda.buscar(consulta, punto, config, limite=config.candidatos_max, excluir=excluir)
    if not res.inmuebles:
        sugerencias = await sugerir(filtros, punto, config, excluir) if relajar is None else []
        return Resultado([], 0, int((time.perf_counter() - inicio) * 1000), sugerencias, None)

    ids = [i.id for i in res.inmuebles]
    cercanas = await cercanias.cercanias_de(ids) if filtros.cercanias else {}
    fotos = await _fotos(ids)
    puntuados = [
        puntuar(i, filtros, punto, config, cercanas=cercanas.get(i.id, {}), fotos=fotos.get(i.id, 0), relajado=relajar, ahora=ahora, implicitas=implicitas)
        for i in res.inmuebles
    ]
    elegido = replace(elegido, conteo=res.total) if elegido else None
    return Resultado(ordenar(puntuados)[: config.max_resultados], res.total, int((time.perf_counter() - inicio) * 1000), [], elegido)


# ------------------------------------------------------------------------------------------------ persistencia
async def registrar_recomendaciones(busqueda_id: uuid.UUID, recomendados: Sequence[Recomendado]) -> None:
    """Una fila por inmueble mostrado (con su puntaje y razones). Idempotente por `(busqueda_id, inmueble_id)`."""
    from pack_inmobiliario.models import Recomendacion

    if not recomendados:
        return
    async with get_session() as session:
        for posicion, r in enumerate(recomendados, start=1):
            session.add(
                Recomendacion(
                    busqueda_id=busqueda_id,
                    inmueble_id=r.inmueble.id,
                    posicion=posicion,
                    score=Decimal(str(r.score)),
                    explicacion=r.explicacion(),
                )
            )


async def registrar_feedback(customer_id: uuid.UUID, inmueble_id: uuid.UUID, feedback: str, motivo: str | None) -> bool:
    """Marca la reacción del cliente en su recomendación MÁS RECIENTE de ese inmueble. `False` si nunca se lo mostramos."""
    if feedback not in FEEDBACKS_CLIENTE:
        raise ValueError(f"feedback debe ser uno de {', '.join(FEEDBACKS_CLIENTE)}")
    async with get_session() as session:
        hechas = await session.execute(
            text(
                "UPDATE pack_inmobiliario_recomendaciones SET feedback = :feedback, motivo = :motivo, feedback_at = now() "
                "WHERE tenant_id = :tenant_id AND id = ("
                " SELECT r.id FROM pack_inmobiliario_recomendaciones r"
                "   JOIN pack_inmobiliario_busquedas b ON b.tenant_id = r.tenant_id AND b.id = r.busqueda_id"
                "  WHERE r.tenant_id = :tenant_id AND r.inmueble_id = :inmueble_id AND b.customer_id = :customer_id"
                "  ORDER BY r.created_at DESC, r.posicion LIMIT 1)"
            ),
            {
                "tenant_id": _tenant(),
                "feedback": feedback,
                "motivo": (motivo or "").strip()[:MAX_MOTIVO] or None,
                "inmueble_id": inmueble_id,
                "customer_id": customer_id,
            },
        )
        return bool(hechas.rowcount)


__all__ = [
    "PASOS",
    "PREFIJO_RELAJACION",
    "PasoNoAplicable",
    "Razon",
    "Recomendado",
    "Resultado",
    "Sugerencia",
    "descartados",
    "moneda",
    "ordenar",
    "puntuar",
    "recomendar",
    "registrar_feedback",
    "registrar_recomendaciones",
    "sugerir",
    "tiene_atributo",
]
