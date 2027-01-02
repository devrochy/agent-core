"""Ajustar la tienda hablando: pedirlo, ver la diferencia, aplicarla o descartarla (HU-TDA-17, ADR-0235).

- **Pedir no toca nada.** La IA deja una lista de cambios en `result`. La diferencia se calcula al consultarla, sobre el
  borrador de ese momento, así que lo que se ve es lo que se aplicaría.
- **Aplicar exige repetir la huella** de la diferencia que se vio, y solo vale para el último ajuste.
- Deshacer es `generaciones.volver`: una sola pila con las propuestas.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import func, literal, select

from core.db.session import get_session
from pack_commerce.models import Product, Storefront, StorefrontGeneration

from . import ajustes, catalogo, servicio
from . import generaciones as gen
from .ajustes import Ajuste, ContextoAjuste, Motivo, NoSeReconoce, RespuestaAjuste, TiendaDiferencia
from .configuracion import ConfigTienda, leer
from .servicio import TiendaError

Situacion = Literal["en_marcha", "fallido", "pendiente", "sin_cambios", "no_aplica", "aplicado", "descartado", "deshecho", "reemplazado"]


@dataclass(frozen=True)
class AjusteVisto:
    generacion: StorefrontGeneration
    situacion: Situacion
    diferencia: list[TiendaDiferencia] = field(default_factory=list, repr=False)
    motivos: list[Motivo] = field(default_factory=list)
    rechazados: list[str] = field(default_factory=list)
    huella: str | None = None


# ------------------------------------------------------------------ el worker
_MAX_NOMBRADOS = 12


async def _nombrados(tenant_id: uuid.UUID, pedido: str) -> list[uuid.UUID]:
    """Los productos que el pedido llama por su nombre: la IA los recibe aunque no entren en la muestra del catálogo."""
    nombre = func.lower(func.btrim(Product.name))
    async with get_session() as session:
        filas = await session.execute(
            select(Product.id)
            .where(
                Product.tenant_id == tenant_id,
                Product.deleted_at.is_(None),
                func.length(nombre) >= 3,
                func.strpos(func.lower(literal(pedido)), nombre) > 0,
            )
            .order_by(func.length(nombre).desc(), Product.id)
            .limit(_MAX_NOMBRADOS)
        )
        return list(filas.scalars())


async def contexto(tenant_id: uuid.UUID, g: StorefrontGeneration, config: ConfigTienda) -> ContextoAjuste:
    _, voz, idioma = await gen._negocio(tenant_id)
    visibles = await catalogo.categorias(tenant_id)
    en_productos, en_categorias = ajustes.ids_en_pagina(config)
    pedido = g.input["pedido"]
    primeras = {c.id for c in visibles[:gen.composicion.MAX_PRODUCTOS]} | set(en_categorias)
    primeras |= {c.id for c in visibles if c.nombre.lower() in pedido.lower()}
    ademas = list(dict.fromkeys([*en_productos, *await _nombrados(tenant_id, pedido)]))
    return ContextoAjuste(
        pedido=pedido,
        config=config,
        productos=await gen._productos(tenant_id, visibles, ademas),
        categorias=[(c.id, c.nombre, c.padre_id is None) for c in visibles if c.id in primeras],
        colores=await gen.colores_del_logo(tenant_id, config.marca.logo),
        voz=voz,
        idioma=idioma,
    )


async def guardar(
    tenant_id: uuid.UUID, generacion_id: uuid.UUID, base: ConfigTienda, c: ContextoAjuste, datos: RespuestaAjuste, creditos: Decimal | None
) -> None:
    ajuste = Ajuste(c.pedido, datos, c.alias(), c.principales(), c.sin_foto())
    ajustes.aplicar(base, base, ajuste)  # si algo no se puede calcular, que falle aquí y no al consultarlo
    async with get_session() as session:
        g = await gen._una(session, tenant_id, StorefrontGeneration.id == generacion_id, bloquear=True)
        if g is None or g.status != "corriendo":
            return gen._tarde(tenant_id, g, creditos)
        g.result = {
            "respuesta": datos.model_dump(mode="json"), "alias": dict(ajuste.alias), "principales": list(ajuste.principales),
            "sin_foto": list(ajuste.sin_foto),
        }
        g.status = "lista"
        g.credits = creditos
        g.finished_at = datetime.now(UTC)


# ------------------------------------------------------------------ consultas
async def _nombres(tenant_id: uuid.UUID, *configs: ConfigTienda) -> dict[str, str]:
    productos: list[uuid.UUID] = []
    for config in configs:
        productos += ajustes.ids_en_pagina(config)[0]
    visibles = await catalogo.categorias(tenant_id)
    salida = {str(c.id): c.nombre for c in visibles}
    if productos:
        unicos = list(dict.fromkeys(productos))
        filas, _ = await catalogo.listar(
            tenant_id, "", orden="recientes", mostrar_agotados=True, limite=len(unicos), visibles=visibles, ids=unicos
        )
        salida |= {str(p.id): p.nombre for p in filas}
    return salida


def _ajuste(g: StorefrontGeneration) -> Ajuste:
    r: Mapping[str, Any] = g.result or {}
    return Ajuste(g.input["pedido"], RespuestaAjuste.model_validate(r["respuesta"]), r["alias"], r["principales"], r["sin_foto"])


async def _configs(session: Any, tenant_id: uuid.UUID, g: StorefrontGeneration, sobre: uuid.UUID | None) -> tuple[ConfigTienda, ConfigTienda]:
    """La tienda que vio la IA y aquella sobre la que se mide la diferencia."""
    base = await servicio._version(session, tenant_id, g.storefront_id, g.base_version_id)
    actual = await servicio._version(session, tenant_id, g.storefront_id, sobre) if sobre else base
    assert base is not None and actual is not None
    return leer(base.config, base.schema_version), leer(actual.config, actual.schema_version)


async def _ultimo(session: Any, tenant_id: uuid.UUID) -> StorefrontGeneration | None:
    return await gen._una(session, tenant_id, StorefrontGeneration.kind == gen.AJUSTAR)


async def _mirar(tenant_id: uuid.UUID, g: StorefrontGeneration) -> AjusteVisto:
    if g.status in gen.ACTIVAS:
        return AjusteVisto(g, "en_marcha")
    if g.status == "fallida":
        return AjusteVisto(g, "fallido")
    async with get_session() as session:
        tienda = await servicio._tienda(session, tenant_id)
        ultimo = await _ultimo(session, tenant_id)
        cierre = (g.result or {}).get("cierre")
        situacion: Situacion = "aplicado" if g.chosen_at else cierre or ("pendiente" if ultimo and ultimo.id == g.id else "reemplazado")
        # Uno cerrado se muestra como fue: sobre la versión que reemplazó o la que vio la IA.
        vigente = (tienda.draft_version_id or tienda.published_version_id) if tienda and situacion == "pendiente" else g.replaced_version_id
        base, actual = await _configs(session, tenant_id, g, vigente)
    try:
        r = ajustes.aplicar(actual, base, _ajuste(g))
    except NoSeReconoce:
        return AjusteVisto(g, "no_aplica" if situacion == "pendiente" else situacion)
    cambios = ajustes.diferencia(actual, r, await _nombres(tenant_id, actual, r.config))
    if situacion == "pendiente" and not cambios:
        situacion = "sin_cambios"
    return AjusteVisto(
        g, situacion, cambios, r.motivos, r.rechazados, ajustes.huella(cambios) if situacion == "pendiente" else None
    )


async def ver(tenant_id: uuid.UUID, ajuste_id: uuid.UUID) -> AjusteVisto | None:
    g = await gen.ver(tenant_id, ajuste_id, gen.AJUSTAR)
    return await _mirar(tenant_id, g) if g else None


async def resumen(tenant_id: uuid.UUID) -> tuple[gen.Estimado, AjusteVisto | None]:
    """Costo, saldo, cuántos quedan hoy y en qué va el último."""
    hoy = await gen._hoy(tenant_id)
    async with get_session() as session:
        await gen._vencer(session, tenant_id, datetime.now(UTC))
        ultimo = await _ultimo(session, tenant_id)
        restantes = await gen._restantes(session, tenant_id, hoy, gen.AJUSTAR)
    return await gen._estimar(tenant_id, restantes), await _mirar(tenant_id, ultimo) if ultimo else None


# ------------------------------------------------------------------ pedir, aplicar y descartar
async def pedir(
    tenant_id: uuid.UUID, pedido: str, *, clave: uuid.UUID, confirmo_creditos: int, autor: uuid.UUID | None
) -> tuple[AjusteVisto, bool]:
    await servicio._exigir_derecho(tenant_id)
    g, nuevo = await gen.pedir(
        tenant_id, gen.AJUSTAR, {"pedido": pedido}, clave=clave, confirmo_creditos=confirmo_creditos, autor=autor
    )
    if nuevo:
        await gen.encolar(tenant_id, g.id)
        g = await gen.ver(tenant_id, g.id, gen.AJUSTAR) or g
    return await _mirar(tenant_id, g), nuevo


def _exigir_pendiente(g: StorefrontGeneration, ultimo: StorefrontGeneration | None) -> None:
    if g.status != "lista" or g.chosen_at or (g.result or {}).get("cierre") or ultimo is None or ultimo.id != g.id:
        raise TiendaError(409, "estado_invalido", "Ese ajuste ya no está pendiente.")


async def _para_escribir(
    session: Any, tenant_id: uuid.UUID, ajuste_id: uuid.UUID, lock_version: int
) -> tuple[Storefront, StorefrontGeneration]:
    tienda, g = await gen._para_escribir(session, tenant_id, ajuste_id, lock_version)
    if g.kind != gen.AJUSTAR:
        raise TiendaError(404, "not_found", "Ese ajuste no existe.")
    _exigir_pendiente(g, await _ultimo(session, tenant_id))
    return tienda, g


async def aplicar(
    tenant_id: uuid.UUID, ajuste_id: uuid.UUID, *, huella: str, lock_version: int, autor: uuid.UUID | None
) -> servicio.EstadoTienda:
    """Pone en el borrador justo la diferencia que se vio. Lo publicado no cambia."""
    visto = await ver(tenant_id, ajuste_id)
    if visto is None:
        raise TiendaError(404, "not_found", "Ese ajuste no existe.")
    if visto.situacion == "no_aplica":
        raise TiendaError(409, "ajuste_no_aplica", "Cambiaste la parte que iba a tocar este ajuste. Pídelo otra vez.")
    if visto.situacion in ("pendiente", "sin_cambios") and visto.huella != huella:
        raise TiendaError(409, "ajuste_cambio", "Tu tienda cambió y este ajuste ya no hace lo mismo. Míralo otra vez.")
    async with get_session() as session:
        # `lock_version` garantiza que el borrador es el mismo sobre el que se comparó la huella.
        tienda, g = await _para_escribir(session, tenant_id, ajuste_id, lock_version)
        vigente_id = tienda.draft_version_id or tienda.published_version_id
        base, actual = await _configs(session, tenant_id, g, vigente_id)
        try:
            r = ajustes.aplicar(actual, base, _ajuste(g))
        except NoSeReconoce as exc:
            raise servicio._cambio() from exc
        servicio.validar(r.config)
        nueva = await servicio.nueva_version(
            session, tienda, r.config, base_version_id=vigente_id, autor=autor, origin="ia", needs_preview=True, needs_acceptance=True
        )
        tienda.draft_version_id = nueva.id
        tienda.lock_version += 1
        g.replaced_version_id = vigente_id
        g.chosen_version_id = nueva.id
        g.chosen_at = datetime.now(UTC)
        g.result = {**(g.result or {}), "textos": r.textos}
        await session.flush()
        return await servicio._estado(session, tenant_id, tienda)


async def descartar(tenant_id: uuid.UUID, ajuste_id: uuid.UUID) -> AjusteVisto:
    """Lo cierra sin tocar la tienda. Descartar dos veces da lo mismo."""
    async with get_session() as session:
        g = await gen._una(
            session, tenant_id, StorefrontGeneration.id == ajuste_id, StorefrontGeneration.kind == gen.AJUSTAR, bloquear=True
        )
        if g is None:
            raise TiendaError(404, "not_found", "Ese ajuste no existe.")
        if (g.result or {}).get("cierre") != "descartado":
            _exigir_pendiente(g, await _ultimo(session, tenant_id))
            g.result = {**(g.result or {}), "cierre": "descartado"}
            await session.flush()
    return await _mirar(tenant_id, g)


def mensajes(motivos: Sequence[Motivo]) -> list[tuple[Motivo, str]]:
    return [(m, ajustes.MENSAJES[m]) for m in motivos]
