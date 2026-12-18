"""Datos de prueba del agente inmobiliario (HU-QA-10, ADR-0146): inmuebles de ejemplo en venta y arriendo.

El esquema valida lo que genera el LLM (dato no confiable): tipo del vocabulario del pack, precio acorde a la
operación, topes de cantidad y de medidas, sin dirección exacta (es reservada, D-SPEC-28-8) ni datos de contacto.
La siembra pasa por el servicio de inventario (`crear_inmueble` + `cambiar_estado`), que valida el tipo y las
características contra la configuración del negocio: un inmueble que no cumple se omite, no rompe el lote.

Los inmuebles quedan `publicado` (el agente solo busca y recomienda los publicados) con código `PRB-<lote>-NN`,
sin coordenadas ni zona: son datos de ejemplo, no cartografía. Retirar es borrado lógico (`deleted_at`) y no toca
lo que el negocio creó a mano ni un inmueble del lote que ya tiene visitas o contratos vivos.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import exists, select, update

from core.db.models import utcnow
from core.db.session import get_session
from core.qa.contrato_datos import (
    ContextoDeNegocio,
    FormaDeDatos,
    RegistroDescrito,
    RegistroSembrado,
)
from core.shared.logger import get_logger
from core.shared.tenant import tenant_scope
from pack_inmobiliario import inventario
from pack_inmobiliario.config import CARACTERISTICAS, TIPOS_INMUEBLE, InmobiliarioConfig
from pack_inmobiliario.models import Contrato, Inmueble, Visita

log = get_logger(__name__)

PLUGIN_ID = "pack_inmobiliario"
KIND = "inmueble"
PREFIJO = "PRB-"
# Rango del precio en la moneda del negocio (pensado en COP, que es lo que prueba el piloto).
_CANON = (300_000, 30_000_000)
_VENTA = (20_000_000, 5_000_000_000)


class _Estricto(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


class InmuebleDePrueba(_Estricto):
    operacion: Literal["venta", "arriendo"]
    tipo: Literal[tuple(TIPOS_INMUEBLE)] = Field(description="Tipo de inmueble del vocabulario del negocio.")  # type: ignore[valid-type]
    precio: int = Field(
        gt=0,
        description="En la moneda del negocio, sin decimales: el canon mensual si es arriendo, el precio total si es venta.",
    )
    barrio: str = Field(min_length=2, max_length=60, description="Barrio o sector (nunca una dirección exacta).")
    ciudad: str = Field(default="", max_length=60, description="Ciudad del negocio; vacío si no se sabe.")
    titulo: str = Field(min_length=5, max_length=120, description="Título del aviso, como lo publicaría la inmobiliaria.")
    descripcion: str = Field(default="", max_length=400)
    habitaciones: int = Field(default=0, ge=0, le=8, description="0 en local, oficina, bodega o lote.")
    banos: int = Field(default=0, ge=0, le=6)
    area_construida_m2: int = Field(ge=10, le=5000)
    estrato: int | None = Field(default=None, ge=1, le=6)
    parqueaderos: int = Field(default=0, ge=0, le=4)
    caracteristicas: list[str] = Field(
        default_factory=list, max_length=6, description=f"Solo de esta lista: {', '.join(CARACTERISTICAS)}."
    )

    @model_validator(mode="after")
    def _precio_de_la_operacion(self) -> InmuebleDePrueba:
        minimo, maximo = _CANON if self.operacion == "arriendo" else _VENTA
        if not minimo <= self.precio <= maximo:
            raise ValueError(f"El precio de {self.operacion} debe estar entre {minimo} y {maximo}.")
        return self


class InmueblesDePrueba(_Estricto):
    inmuebles: list[InmuebleDePrueba] = Field(min_length=4, max_length=12)

    @model_validator(mode="after")
    def _hay_de_ambas_operaciones(self) -> InmueblesDePrueba:
        if len({i.operacion for i in self.inmuebles}) < 2:
            raise ValueError("Incluye inmuebles en venta y en arriendo.")
        return self


_RESPALDO: dict[str, Any] = {
    "inmuebles": [
        {
            "operacion": "arriendo", "tipo": "apartamento", "precio": 1_400_000, "barrio": "Centro",
            "titulo": "Apartamento de 2 habitaciones en arriendo en el Centro",
            "descripcion": "Apartamento luminoso cerca del comercio y el transporte. Dato de prueba.",
            "habitaciones": 2, "banos": 1, "area_construida_m2": 62, "estrato": 3, "parqueaderos": 1,
            "caracteristicas": ["ascensor", "porteria_24h"],
        },
        {
            "operacion": "arriendo", "tipo": "casa", "precio": 2_800_000, "barrio": "Norte",
            "titulo": "Casa de 3 habitaciones en arriendo en el Norte",
            "descripcion": "Casa con patio y zona de ropas en barrio residencial. Dato de prueba.",
            "habitaciones": 3, "banos": 2, "area_construida_m2": 110, "estrato": 4, "parqueaderos": 1,
            "caracteristicas": ["mascotas", "terraza"],
        },
        {
            "operacion": "arriendo", "tipo": "local", "precio": 3_500_000, "barrio": "Centro",
            "titulo": "Local comercial en arriendo sobre vía principal",
            "descripcion": "Local con vitrina a la calle. Dato de prueba.",
            "habitaciones": 0, "banos": 1, "area_construida_m2": 45, "estrato": 3, "parqueaderos": 0,
            "caracteristicas": [],
        },
        {
            "operacion": "venta", "tipo": "apartamento", "precio": 280_000_000, "barrio": "Sur",
            "titulo": "Apartamento de 3 habitaciones en venta en el Sur",
            "descripcion": "Apartamento en conjunto cerrado con zonas comunes. Dato de prueba.",
            "habitaciones": 3, "banos": 2, "area_construida_m2": 78, "estrato": 4, "parqueaderos": 1,
            "caracteristicas": ["gimnasio", "piscina", "porteria_24h"],
        },
        {
            "operacion": "venta", "tipo": "casa", "precio": 520_000_000, "barrio": "Norte",
            "titulo": "Casa de 4 habitaciones en venta en el Norte",
            "descripcion": "Casa de dos pisos con terraza y garaje. Dato de prueba.",
            "habitaciones": 4, "banos": 3, "area_construida_m2": 180, "estrato": 5, "parqueaderos": 2,
            "caracteristicas": ["terraza", "zona_bbq", "vista_ciudad"],
        },
        {
            "operacion": "venta", "tipo": "lote", "precio": 150_000_000, "barrio": "Occidente",
            "titulo": "Lote plano en venta para construir",
            "descripcion": "Lote con servicios a pie de lote. Dato de prueba.",
            "habitaciones": 0, "banos": 0, "area_construida_m2": 300, "estrato": None, "parqueaderos": 0,
            "caracteristicas": [],
        },
    ]
}


def formas() -> list[FormaDeDatos]:
    return [
        FormaDeDatos(
            modo="inmuebles",
            titulo="Inmuebles",
            habilidad=PLUGIN_ID,
            # Menor que la agenda (10): un agente inmobiliario con agenda también necesita inventario que buscar.
            prioridad=5,
            esquema=InmueblesDePrueba,
            respaldo=_RESPALDO,
        )
    ]


async def _config() -> InmobiliarioConfig:
    from core.plugin_manager import plugin_manager

    cargada = await plugin_manager.load_config(PLUGIN_ID)
    return cargada if isinstance(cargada, InmobiliarioConfig) else InmobiliarioConfig()


async def sembrar(
    tenant_id: uuid.UUID, modo: str, datos: BaseModel, contexto: ContextoDeNegocio
) -> list[RegistroSembrado]:
    assert isinstance(datos, InmueblesDePrueba)
    creados: list[RegistroSembrado] = []
    async with tenant_scope(tenant_id):
        config = await _config()
        for n, i in enumerate(datos.inmuebles, start=1):
            valores: dict[str, Any] = {
                "codigo": f"{PREFIJO}{contexto.sufijo}-{n:02d}",
                "operacion": i.operacion,
                "tipo": i.tipo,
                "titulo": i.titulo,
                "descripcion": i.descripcion or None,
                "barrio_texto": i.barrio,
                "habitaciones": i.habitaciones,
                "banos": i.banos,
                "area_construida_m2": i.area_construida_m2,
                "estrato": i.estrato,
                "parqueaderos": i.parqueaderos,
                "caracteristicas": [c for c in dict.fromkeys(i.caracteristicas) if c in config.caracteristicas],
                "moneda": contexto.moneda,
                ("canon_mensual" if i.operacion == "arriendo" else "precio_venta"): i.precio,
            }
            if i.ciudad:
                valores["ciudad"] = i.ciudad
            try:
                inmueble_id = await inventario.crear_inmueble(valores, config=config)
                await inventario.cambiar_estado(inmueble_id, "publicado")
            except inventario.InventarioError as exc:
                log.warning("datos_de_prueba_inmueble_omitido", codigo=valores["codigo"], motivo=exc.codigo)
                continue
            creados.append(RegistroSembrado(kind=KIND, ref=inmueble_id))
    return creados


async def retirar(tenant_id: uuid.UUID, registros: list[RegistroSembrado]) -> int:
    ids = [r.ref for r in registros if r.kind == KIND]
    if not ids:
        return 0
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            # Un inmueble con visitas o contratos vivos (los creó la prueba del agente o el dueño) se queda:
            # retirarlo los dejaría apuntando a un inmueble que ya no existe.
            con_visita = exists().where(
                Visita.tenant_id == tenant_id, Visita.inmueble_id == Inmueble.id, Visita.deleted_at.is_(None)
            )
            con_contrato = exists().where(
                Contrato.tenant_id == tenant_id, Contrato.inmueble_id == Inmueble.id, Contrato.deleted_at.is_(None)
            )
            res = await session.execute(
                update(Inmueble)
                .where(
                    Inmueble.tenant_id == tenant_id,
                    Inmueble.id.in_(ids),
                    Inmueble.deleted_at.is_(None),
                    ~con_visita,
                    ~con_contrato,
                )
                .values(deleted_at=utcnow(), estado_comercial="retirado")
            )
            return res.rowcount or 0  # type: ignore[attr-defined]


def _monto(valor: Any, moneda: str) -> str:
    return f"${int(valor):,}".replace(",", ".") + f" {moneda}"


async def describir(tenant_id: uuid.UUID, registros: list[RegistroSembrado]) -> list[RegistroDescrito]:
    """Los inmuebles del lote con operación, precio y barrio (HU-QA-16)."""
    ids = [r.ref for r in registros if r.kind == KIND]
    if not ids:
        return []
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            filas = (
                await session.execute(
                    select(
                        Inmueble.id,
                        Inmueble.codigo,
                        Inmueble.titulo,
                        Inmueble.operacion,
                        Inmueble.canon_mensual,
                        Inmueble.precio_venta,
                        Inmueble.moneda,
                        Inmueble.barrio_texto,
                    ).where(
                        Inmueble.tenant_id == tenant_id,
                        Inmueble.id.in_(ids),
                        Inmueble.deleted_at.is_(None),
                    )
                )
            ).all()
    salida: list[RegistroDescrito] = []
    for inmueble_id, codigo, titulo, operacion, canon, venta, moneda, barrio in filas:
        precio = canon if operacion == "arriendo" else venta
        partes = [
            "Arriendo" if operacion == "arriendo" else "Venta",
            _monto(precio, moneda or "COP") if precio is not None else None,
            barrio,
        ]
        salida.append(
            RegistroDescrito(
                kind=KIND,
                ref=inmueble_id,
                nombre=titulo or codigo,
                detalle=" · ".join(p for p in partes if p),
            )
        )
    return salida
