"""Importar los planes que el dueño ya tiene desde un CSV (HU-QA-12, ADR-0180).

Plantilla `planes` (forma `planes`): código (`sku`), nombre, precio, periodicidad, días de prueba y
descripción. La clave es el código sin distinguir mayúsculas (como el catálogo, #673): un plan vivo con ese
código ya existe y no se toca. Crea con `planes.crear`, así rigen las mismas reglas del catálogo (D-16: solo un
plan de $0 tiene prueba) y cada plan queda auditado; informa lo creado para poder retirarlo.
"""

from __future__ import annotations

import re
import uuid
from decimal import Decimal
from typing import Annotated, Any

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import func, select

from core.db.session import get_session
from core.qa.contrato_datos import RegistroSembrado
from core.qa.contrato_importacion import (
    ColumnaDeImportacion,
    ContextoDeImportacion,
    FilaDeImportacion,
    PlantillaDeImportacion,
    ResultadoDeImportacion,
    entero,
    normalizar_cabecera,
    numero,
)
from core.shared.tenant import tenant_scope
from pack_subscriptions import planes as catalogo
from pack_subscriptions.models import Plan

_PERIODICIDADES = ("mensual", "trimestral", "anual")


class PlanImportado(FilaDeImportacion):
    sku: Annotated[str, Field(min_length=1, max_length=40)]
    nombre: Annotated[str, Field(min_length=1, max_length=120)]
    precio: Annotated[Decimal, Field(ge=0, le=999_999_999_999)]
    periodicidad: str
    dias_de_prueba: Annotated[int, Field(ge=0, le=365)] = 0
    descripcion: Annotated[str, Field(max_length=2000)] = ""

    @field_validator("sku")
    @classmethod
    def _codigo(cls, valor: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}", valor):
            raise ValueError("Usa letras, números, guion o guion bajo, y empieza con letra o número.")
        return valor

    @field_validator("precio", mode="before")
    @classmethod
    def _precio(cls, valor: Any) -> Decimal:
        return numero(valor)

    @field_validator("periodicidad", mode="before")
    @classmethod
    def _periodicidad(cls, valor: Any) -> str:
        texto = normalizar_cabecera(str(valor or ""))
        if texto not in _PERIODICIDADES:
            raise ValueError("Debe ser mensual, trimestral o anual.")
        return texto

    @field_validator("dias_de_prueba", mode="before")
    @classmethod
    def _dias(cls, valor: Any) -> int:
        return entero(valor) if str(valor or "").strip() else 0

    @field_validator("descripcion", mode="before")
    @classmethod
    def _sin_nulo(cls, valor: Any) -> str:
        return valor or ""

    @model_validator(mode="after")
    def _prueba_solo_en_free(self) -> PlanImportado:
        if self.precio > 0 and self.dias_de_prueba > 0:
            raise ValueError("Solo un plan de $0 tiene días de prueba.")
        return self


def plantillas() -> list[PlantillaDeImportacion]:
    return [
        PlantillaDeImportacion(
            id="planes",
            titulo="Planes",
            modo="planes",
            columnas=(
                ColumnaDeImportacion("sku", "Código del plan (no se repite; letras, números, guion).", obligatoria=True),
                ColumnaDeImportacion("nombre", "Nombre del plan.", obligatoria=True),
                ColumnaDeImportacion("precio", "Precio por período; 0 si es gratis.", obligatoria=True),
                ColumnaDeImportacion("periodicidad", "mensual, trimestral o anual.", obligatoria=True),
                ColumnaDeImportacion("dias_de_prueba", "Días de prueba, solo en planes de $0 (opcional)."),
                ColumnaDeImportacion("descripcion", "Qué incluye (opcional)."),
            ),
            ejemplos=(
                {"sku": "FREE", "nombre": "Plan Free", "precio": "0", "periodicidad": "mensual", "dias_de_prueba": "30", "descripcion": "Para empezar"},
                {"sku": "PRO-MES", "nombre": "Plan Pro", "precio": "100000", "periodicidad": "mensual", "dias_de_prueba": "", "descripcion": "Cobro mensual"},
            ),
            esquema=PlanImportado,
            columna_clave="sku",
            clave=lambda fila: fila.sku,
            ayuda="Un plan por fila. Si ya tienes uno con el mismo código (sin distinguir mayúsculas), esa fila se omite.",
            sinonimos={"sku": ("codigo", "code"), "dias_de_prueba": ("prueba", "trial_dias"), "nombre": ("plan",)},
        )
    ]


async def _codigos_vivos(tenant_id: uuid.UUID) -> set[str]:
    async with tenant_scope(tenant_id):
        async with get_session() as session:
            filas = await session.execute(
                select(func.lower(Plan.codigo)).where(Plan.tenant_id == tenant_id, Plan.deleted_at.is_(None))
            )
            return {c for (c,) in filas.all()}


async def importar(
    tenant_id: uuid.UUID,
    plantilla_id: str,
    filas: list[BaseModel],
    contexto: ContextoDeImportacion,
    *,
    simular: bool,
) -> ResultadoDeImportacion:
    existentes = await _codigos_vivos(tenant_id)
    resultado = ResultadoDeImportacion()
    nuevas: list[tuple[int, PlanImportado]] = []
    for i, fila in enumerate(filas):
        assert isinstance(fila, PlanImportado)
        if fila.sku.casefold() in existentes:
            resultado.existentes.append(i)
            continue
        resultado.nuevas.append(i)
        nuevas.append((i, fila))
    if nuevas and not simular:
        async with tenant_scope(tenant_id):
            for orden, (i, fila) in enumerate(nuevas, start=1):
                try:
                    plan = await catalogo.crear(
                        catalogo.DatosDePlan(
                            codigo=fila.sku,
                            nombre=fila.nombre,
                            precio=fila.precio,
                            periodicidad=fila.periodicidad,
                            descripcion=fila.descripcion,
                            moneda=contexto.moneda,
                            trial_dias=fila.dias_de_prueba,
                            orden=orden,
                        ),
                        actor="importacion",
                    )
                except catalogo.PlanError as exc:
                    resultado.nuevas.remove(i)
                    resultado.errores[i] = (exc.campo, str(exc))
                    continue
                resultado.creados.append(
                    RegistroSembrado(kind="plan", ref=plan.id, metadata={"plan": dict(catalogo.snapshot(plan))})
                )
    return resultado
