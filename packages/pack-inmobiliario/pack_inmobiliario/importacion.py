"""Importación del inventario desde el CSV del negocio (HU-INMO-11).

El negocio ya tiene sus inmuebles en una hoja de cálculo. La importación tiene DOS pasos con el mismo código:

- `previsualizar`: lee el archivo, valida cada fila y dice qué haría (crear, actualizar, sin cambios) y qué filas están mal,
  una por una, con su número de fila del archivo. No escribe nada.
- `importar`: hace lo mismo y escribe SOLO las filas válidas. Cada fila va en su propio `SAVEPOINT`: una fila que falla no
  tumba a las otras.

**Idempotente por `codigo`** (clave natural del inmueble en el negocio): reimportar el mismo archivo no duplica nada; un
inmueble que ya existe se actualiza con lo que trae la fila y queda «sin cambios» si no hay diferencias. Un `codigo`
repetido dentro del archivo es un error de la segunda fila. Nunca cambia el `estado_comercial` (un inmueble importado nace
`borrador`, y publicar es una acción del asesor) ni toca los de otro negocio: todo corre bajo el `tenant_scope` del
llamador y filtra por `tenant_id`.

El archivo es CSV (separador `,`, `;` o tab; UTF-8 o Windows-1252). El panel convierte el Excel a CSV en el navegador y
manda el mismo CSV: así el servidor tiene una sola ruta de lectura.
"""

from __future__ import annotations

import csv
import io
import uuid
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from core.db.session import get_session
from core.qa.contrato_importacion import TOPE_BYTES, TOPE_FILAS, entero, normalizar_cabecera, numero
from core.shared.tenant import get_current_tenant_id
from pack_inmobiliario import mercado
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.inventario import InventarioError, _config, _traducir, _validar_actor
from pack_inmobiliario.models import OPERACIONES, Inmueble

TOPE_ERRORES_MOSTRADOS = 100
_SEPARADOR_CARACTERISTICAS = (";", "|")

# (nombre de la columna, descripción para la plantilla)
COLUMNAS: tuple[tuple[str, str, bool], ...] = (
    ("codigo", "Código único del inmueble en tu negocio (clave de la importación)", True),
    ("operacion", "venta, arriendo o venta_arriendo", True),
    ("tipo", "Tipo de inmueble (apartamento, casa, local…)", True),
    ("precio_venta", "Precio de venta", False),
    ("canon_mensual", "Canon mensual de arriendo", False),
    ("valor_administracion", "Administración mensual", False),
    ("habitaciones", "Número de habitaciones", False),
    ("banos", "Número de baños (admite 1,5)", False),
    ("area_construida_m2", "Área construida en m²", False),
    ("area_privada_m2", "Área privada en m²", False),
    ("area_lote_m2", "Área del lote en m²", False),
    ("estrato", "Estrato de 1 a 6", False),
    ("parqueaderos", "Parqueaderos", False),
    ("piso", "Piso", False),
    ("antiguedad_anios", "Antigüedad en años", False),
    ("caracteristicas", "Comodidades separadas por ; (ascensor;balcon)", False),
    ("titulo", "Título del aviso", False),
    ("descripcion", "Descripción", False),
    ("direccion", "Dirección exacta (reservada: no se le muestra al cliente antes de agendar)", False),
    ("barrio_texto", "Barrio", False),
    ("ciudad", "Ciudad", False),
    ("lat", "Latitud (opcional; con longitud)", False),
    ("lng", "Longitud (opcional; con latitud)", False),
)
_NOMBRES = tuple(c[0] for c in COLUMNAS)
_SINONIMOS = {
    "barrio": "barrio_texto",
    "canon": "canon_mensual",
    "arriendo": "canon_mensual",
    "precio": "precio_venta",
    "administracion": "valor_administracion",
    "alcobas": "habitaciones",
    "cuartos": "habitaciones",
    "area": "area_construida_m2",
    "area_construida": "area_construida_m2",
    "area_m2": "area_construida_m2",
    "latitud": "lat",
    "longitud": "lng",
    "lon": "lng",
    "comodidades": "caracteristicas",
    "banos_": "banos",
    "parqueadero": "parqueaderos",
    "garajes": "parqueaderos",
    "antiguedad": "antiguedad_anios",
}
_OPERACIONES_ALIAS = {
    "alquiler": "arriendo",
    "renta": "arriendo",
    "arrendamiento": "arriendo",
    "venta y arriendo": "venta_arriendo",
    "venta-arriendo": "venta_arriendo",
    "venta/arriendo": "venta_arriendo",
    "ambas": "venta_arriendo",
}


def plantilla_csv() -> bytes:
    """Plantilla descargable: cabeceras y una fila de ejemplo."""
    salida = io.StringIO()
    escritor = csv.writer(salida)
    escritor.writerow(_NOMBRES)
    escritor.writerow(
        [
            "EJ-0001", "arriendo", "apartamento", "", "1800000", "250000", "3", "2", "78", "", "", "4", "1", "5", "8",
            "ascensor;balcon", "Apartamento luminoso en Palogrande", "Cerca de parques y comercio.", "",
            "Palogrande", "Manizales", "5.0545", "-75.4890",
        ]
    )  # fmt: skip
    return ("﻿" + salida.getvalue()).encode("utf-8")


class FilaInmueble(BaseModel):
    """Una fila del archivo ya validada. Los validadores lanzan `ValueError` con texto para el asesor."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    codigo: str
    operacion: str
    tipo: str
    precio_venta: Decimal | None = None
    canon_mensual: Decimal | None = None
    valor_administracion: Decimal | None = None
    habitaciones: int | None = None
    banos: Decimal | None = None
    area_construida_m2: Decimal | None = None
    area_privada_m2: Decimal | None = None
    area_lote_m2: Decimal | None = None
    estrato: int | None = None
    parqueaderos: int | None = None
    piso: int | None = None
    antiguedad_anios: int | None = None
    caracteristicas: list[str] = []
    titulo: str | None = None
    descripcion: str | None = None
    direccion: str | None = None
    barrio_texto: str | None = None
    ciudad: str | None = None
    lat: float | None = None
    lng: float | None = None

    @field_validator("codigo", "operacion", "tipo", mode="before")
    @classmethod
    def _obligatorio(cls, valor: Any) -> str:
        if valor is None or not str(valor).strip():
            raise ValueError("Falta este valor.")
        return str(valor).strip()

    @field_validator("codigo")
    @classmethod
    def _codigo(cls, valor: str) -> str:
        if len(valor) > 40:
            raise ValueError("Es muy largo (máximo 40 caracteres).")
        return valor

    @field_validator("operacion")
    @classmethod
    def _operacion(cls, valor: str) -> str:
        v = _OPERACIONES_ALIAS.get(valor.lower(), valor.lower().replace(" ", "_"))
        if v not in OPERACIONES:
            raise ValueError("Debe ser venta, arriendo o venta_arriendo.")
        return v

    @field_validator("tipo")
    @classmethod
    def _tipo(cls, valor: str) -> str:
        return normalizar_cabecera(valor)

    @field_validator("precio_venta", "canon_mensual", "valor_administracion", "area_construida_m2", "area_privada_m2", "area_lote_m2", "banos", mode="before")
    @classmethod
    def _decimal(cls, valor: Any) -> Decimal | None:
        return None if valor is None else numero(valor)

    @field_validator("habitaciones", "estrato", "parqueaderos", "piso", "antiguedad_anios", mode="before")
    @classmethod
    def _entero(cls, valor: Any) -> int | None:
        return None if valor is None else entero(valor)

    @field_validator("lat", "lng", mode="before")
    @classmethod
    def _coordenada(cls, valor: Any) -> float | None:
        if valor is None:
            return None
        try:
            return float(str(valor).replace(",", "."))
        except ValueError as exc:
            raise ValueError("Debe ser un número.") from exc

    @field_validator("caracteristicas", mode="before")
    @classmethod
    def _lista(cls, valor: Any) -> list[str]:
        if valor is None:
            return []
        texto = str(valor)
        for sep in _SEPARADOR_CARACTERISTICAS:
            texto = texto.replace(sep, ";")
        return [normalizar_cabecera(p) for p in texto.split(";") if p.strip()]

    # Va la última: los validadores `before` corren en orden inverso al de definición, y la celda vacía tiene que
    # volverse `None` ANTES de que el de cada columna intente leerla como número.
    @field_validator("*", mode="before")
    @classmethod
    def _vacio_es_nulo(cls, valor: Any) -> Any:
        return None if isinstance(valor, str) and not valor.strip() else valor

    def valores(self) -> dict[str, Any]:
        """Lo que la fila trae de verdad (las celdas vacías no pisan lo que ya tiene el inmueble)."""
        traidos = self.model_dump(exclude_none=True, exclude={"caracteristicas"})
        if self.caracteristicas:
            traidos["caracteristicas"] = list(self.caracteristicas)
        return traidos


@dataclass
class ErrorDeFila:
    fila: int
    codigo: str | None
    columna: str | None
    mensaje: str


@dataclass
class AdvertenciaDeFila:
    """Precio/m² atípico de su zona, tipo y operación (HU-INMO-41): se avisa, la fila se importa igual."""

    fila: int
    codigo: str
    operacion: str
    precio_m2: int
    mediana_m2: int
    mensaje: str


@dataclass
class ReporteImportacion:
    total: int = 0
    nuevos: int = 0
    actualizados: int = 0
    sin_cambios: int = 0
    errores: list[ErrorDeFila] = field(default_factory=list)
    advertencias: list[AdvertenciaDeFila] = field(default_factory=list)
    ignoradas: list[str] = field(default_factory=list)
    aplicado: bool = False

    @property
    def invalidas(self) -> int:
        return len({e.fila for e in self.errores})


def leer_filas(contenido: bytes) -> tuple[list[tuple[int, dict[str, str]]], list[str]]:
    """CSV → `[(número de fila del archivo, {columna: texto})]` y las cabeceras que no se reconocen."""
    if len(contenido) > TOPE_BYTES:
        raise InventarioError("archivo_muy_grande", f"El archivo pesa más de {TOPE_BYTES // 1_000_000} MB. Divídelo en partes.")
    try:
        texto = contenido.decode("utf-8-sig")
    except UnicodeDecodeError:
        texto = contenido.decode("cp1252", errors="replace")  # «CSV (delimitado por comas)» de Excel
    texto = texto.replace("\x00", "")
    primera = next((linea for linea in texto.splitlines() if linea.strip()), "")
    if not primera:
        raise InventarioError("archivo_vacio", "El archivo está vacío.")
    separador = max((";", ",", "\t"), key=primera.count)
    lector = csv.reader(io.StringIO(texto), delimiter=separador)
    try:
        cabeceras_crudas = next(lector)
        cabeceras = [_SINONIMOS.get(c, c) for c in (normalizar_cabecera(h) for h in cabeceras_crudas)]
        faltantes = [n for n, _d, oblig in COLUMNAS if oblig and n not in cabeceras]
        if faltantes:
            raise InventarioError("faltan_columnas", f"Faltan las columnas obligatorias: {', '.join(faltantes)}.")
        filas: list[tuple[int, dict[str, str]]] = []
        for numero_fila, registro in enumerate(lector, start=2):
            if not any(c.strip() for c in registro):
                continue
            filas.append((numero_fila, {c: v.strip() for c, v in zip(cabeceras, registro, strict=False) if c in _NOMBRES}))
            if len(filas) > TOPE_FILAS:
                raise InventarioError("demasiadas_filas", f"El archivo tiene más de {TOPE_FILAS} filas. Divídelo en archivos más pequeños.")
    except csv.Error as exc:
        raise InventarioError("archivo_invalido", "No se pudo leer el archivo como CSV.") from exc
    if not filas:
        raise InventarioError("archivo_vacio", "El archivo no tiene filas con datos.")
    ignoradas = sorted({c for c in cabeceras if c and c not in _NOMBRES})
    return filas, ignoradas


_MENSAJES_PYDANTIC = {
    "missing": "Falta este valor.",
    "int_parsing": "Debe ser un número entero.",
    "decimal_parsing": "Debe ser un número.",
    "string_type": "Debe ser texto.",
}


def _errores_de(fila: int, codigo: str | None, exc: ValidationError) -> list[ErrorDeFila]:
    salida = []
    for e in exc.errors():
        columna = str(e["loc"][0]) if e.get("loc") else None
        mensaje = str(e.get("msg", "")).removeprefix("Value error, ") or _MENSAJES_PYDANTIC.get(e["type"], "Valor no válido.")
        salida.append(ErrorDeFila(fila, codigo, columna, mensaje))
    return salida


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tenant_id requerido: usar dentro de tenant_scope()")
    return tenant_id


def _validar_semantica(valores: dict[str, Any], config: InmobiliarioConfig) -> tuple[str, str] | None:
    """Reglas que dependen de la configuración del negocio: devuelve `(columna, mensaje)` o `None`."""
    if valores["tipo"] not in config.tipos_inmueble:
        return "tipo", f"El tipo «{valores['tipo']}» no está en los tipos del negocio ({', '.join(config.tipos_inmueble)})."
    desconocidas = sorted(set(valores.get("caracteristicas", [])) - set(config.caracteristicas))
    if desconocidas:
        return "caracteristicas", f"Comodidades fuera del vocabulario del negocio: {', '.join(desconocidas)}."
    if (valores.get("lat") is None) != (valores.get("lng") is None):
        return "lat", "La latitud y la longitud van juntas."
    if valores.get("lat") is not None and not (-90 <= valores["lat"] <= 90 and -180 <= valores["lng"] <= 180):
        return "lat", "Las coordenadas están fuera de rango."
    return None


async def _procesar(contenido: bytes, *, aplicar: bool, actor_admin_id: uuid.UUID | None) -> ReporteImportacion:
    config = await _config(None)
    filas, ignoradas = leer_filas(contenido)
    reporte = ReporteImportacion(total=len(filas), ignoradas=ignoradas, aplicado=aplicar)
    validas: list[tuple[int, dict[str, Any]]] = []
    vistos: dict[str, int] = {}
    for numero_fila, crudos in filas:
        codigo = crudos.get("codigo") or None
        try:
            fila = FilaInmueble.model_validate(crudos)
        except ValidationError as exc:
            reporte.errores.extend(_errores_de(numero_fila, codigo, exc))
            continue
        valores = fila.valores()
        if (problema := _validar_semantica(valores, config)) is not None:
            reporte.errores.append(ErrorDeFila(numero_fila, fila.codigo, *problema))
            continue
        if fila.codigo in vistos:
            reporte.errores.append(
                ErrorDeFila(numero_fila, fila.codigo, "codigo", f"El código ya aparece en la fila {vistos[fila.codigo]} del archivo.")
            )
            continue
        vistos[fila.codigo] = numero_fila
        validas.append((numero_fila, valores))

    async with get_session() as session:
        await _validar_actor(session, actor_admin_id)
        existentes = {
            i.codigo: i
            for i in (
                await session.execute(
                    select(Inmueble).where(
                        Inmueble.tenant_id == _tenant(),
                        Inmueble.deleted_at.is_(None),
                        Inmueble.codigo.in_([v["codigo"] for _n, v in validas]),
                    )
                )
            ).scalars()
        }
        reporte.advertencias = await _advertir_atipicos(session, validas, existentes, config)
        for numero_fila, valores in validas:
            actual = existentes.get(valores["codigo"])
            if actual is None:
                reporte.nuevos += 1
            else:
                cambios = {k: v for k, v in valores.items() if _distinto(getattr(actual, k), v)}
                if not cambios:
                    reporte.sin_cambios += 1
                    continue
                reporte.actualizados += 1
            if not aplicar:
                continue
            try:
                async with session.begin_nested():
                    if actual is None:
                        _poner_ubicacion_importada(valores)
                        session.add(
                            Inmueble(**{**valores, "moneda": config.moneda, "estado_comercial": "borrador"}, actualizado_por=actor_admin_id)
                        )
                    else:
                        cambios.pop("codigo", None)
                        if {"lat", "lng"} & cambios.keys() and actual.ubicacion_confirmada_at is None:
                            _poner_ubicacion_importada(cambios)
                        elif {"lat", "lng"} & cambios.keys():
                            # Un pin confirmado por el asesor no lo pisa una hoja de cálculo.
                            cambios.pop("lat", None)
                            cambios.pop("lng", None)
                        for campo, valor in cambios.items():
                            setattr(actual, campo, valor)
                        actual.actualizado_por = actor_admin_id
                    await session.flush()
            except IntegrityError as exc:
                if actual is None:
                    reporte.nuevos -= 1
                else:
                    reporte.actualizados -= 1
                reporte.errores.append(ErrorDeFila(numero_fila, valores["codigo"], None, _traducir(exc).args[0]))
    reporte.errores.sort(key=lambda e: e.fila)
    return reporte


_CAMPO_DE_OPERACION = {"venta": "precio_venta", "arriendo": "canon_mensual"}


def _precios_efectivos(valores: dict[str, Any], actual: Inmueble | None) -> list[tuple[str, float]]:
    """`(operacion, precio/m²)` de la fila tal como quedaría: lo que trae el archivo sobre lo que ya tiene el inmueble."""

    def _dato(campo: str) -> Any:
        return (
            valores[campo]
            if valores.get(campo) is not None
            else (getattr(actual, campo) if actual is not None else None)
        )

    area = _dato("area_construida_m2") or _dato("area_privada_m2")
    operacion = valores["operacion"]
    salida: list[tuple[str, float]] = []
    for op in mercado.OPERACIONES_MERCADO:
        if operacion not in (op, "venta_arriendo"):
            continue
        m2 = mercado.precio_m2(_dato(_CAMPO_DE_OPERACION[op]), area)
        if m2 is not None:
            salida.append((op, m2))
    return salida


async def _advertir_atipicos(
    session: Any,
    validas: list[tuple[int, dict[str, Any]]],
    existentes: dict[str, Inmueble],
    config: InmobiliarioConfig,
) -> list[AdvertenciaDeFila]:
    """Marca como advertencia (no error) las filas cuyo precio/m² queda fuera de 1,5 × IQR o |z| > 3 de su zona, tipo y operación.

    La muestra es el inventario del negocio (menos los inmuebles que el archivo reemplaza) más las filas del archivo."""
    por_fila: list[tuple[tuple[int, str], tuple[str, str, str], float, dict[str, Any]]] = []
    for n_fila, valores in validas:
        zona = mercado.clave_zona(
            valores.get("barrio_texto")
            or (
                existentes[valores["codigo"]].barrio_texto
                if valores["codigo"] in existentes
                else None
            )
        )
        for op, m2 in _precios_efectivos(valores, existentes.get(valores["codigo"])):
            por_fila.append(((n_fila, op), (zona, valores["tipo"], op), m2, valores))
    if not por_fila:
        return []
    codigos = [v["codigo"] for _n, v in validas]
    filas = (
        await session.execute(
            text(
                """
                SELECT o.op AS operacion, i.tipo, COALESCE(z.nombre, i.barrio_texto) AS zona,
                       CASE o.op WHEN 'venta' THEN i.precio_venta ELSE i.canon_mensual END AS precio,
                       COALESCE(i.area_construida_m2, i.area_privada_m2) AS area
                  FROM pack_inmobiliario_inmuebles i
                  CROSS JOIN (VALUES ('venta'), ('arriendo')) AS o(op)
                  LEFT JOIN pack_inmobiliario_zonas z ON z.tenant_id = i.tenant_id AND z.id = i.zona_id AND z.deleted_at IS NULL
                 WHERE i.tenant_id = :tenant_id AND i.deleted_at IS NULL AND i.codigo <> ALL(:codigos)
                   AND i.estado_comercial <> 'retirado' AND (i.operacion = o.op OR i.operacion = 'venta_arriendo')
                   AND i.tipo = ANY(:tipos)
                """
            ),
            {
                "tenant_id": _tenant(),
                "codigos": codigos,
                "tipos": sorted({g[1] for _i, g, _m, _v in por_fila}),
            },
        )
    ).all()
    poblacion: dict[tuple[str, str, str], list[float]] = {}
    for op, tipo, zona, precio, area in filas:
        m2 = mercado.precio_m2(precio, area)
        if m2 is not None:
            poblacion.setdefault((mercado.clave_zona(zona), tipo, op), []).append(m2)
    marcadas = mercado.marcar_atipicos(
        [(i, g, m2) for i, g, m2, _v in por_fila],
        min_muestra=config.mercado_min_muestra_atipicos,
        poblacion=poblacion,
    )
    advertencias: list[AdvertenciaDeFila] = []
    for (n_fila, op), _g, m2, valores in por_fila:
        a = marcadas.get((n_fila, op))
        if a is None:
            continue
        lado = "por encima" if m2 > a.mediana else "por debajo"
        advertencias.append(
            AdvertenciaDeFila(
                fila=n_fila, codigo=valores["codigo"], operacion=op, precio_m2=round(m2), mediana_m2=round(a.mediana),
                mensaje=f"El precio por m² ({round(m2):,}) está {lado} de lo habitual en esta zona y tipo (mediana {round(a.mediana):,}). Revísalo; la fila se importa igual.".replace(",", "."),
            )
        )  # fmt: skip
    return sorted(advertencias, key=lambda a: (a.fila, a.operacion))


def _poner_ubicacion_importada(valores: dict[str, Any]) -> None:
    if valores.get("lat") is not None:
        # Del archivo: aproximada y sin confirmar; el asesor la confirma con el pin (ubicacion_confirmada_at queda vacío).
        valores["ubicacion_fuente"] = "import"
        valores.setdefault("ubicacion_precision", "importada")


def _distinto(actual: Any, nuevo: Any) -> bool:
    if isinstance(actual, Decimal) or isinstance(nuevo, Decimal):
        return actual is None or Decimal(str(actual)) != Decimal(str(nuevo))
    if isinstance(actual, float) or isinstance(nuevo, float):
        return actual is None or abs(float(actual) - float(nuevo)) > 1e-9
    return actual != nuevo


async def previsualizar(contenido: bytes, *, actor_admin_id: uuid.UUID | None = None) -> ReporteImportacion:
    return await _procesar(contenido, aplicar=False, actor_admin_id=actor_admin_id)


async def importar(contenido: bytes, *, actor_admin_id: uuid.UUID | None = None) -> ReporteImportacion:
    return await _procesar(contenido, aplicar=True, actor_admin_id=actor_admin_id)
