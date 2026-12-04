"""Servicio de tipos de pago del negocio (ADR-0220, HU-PAG-01): la parte con base de datos.

Las reglas puras (qué ofrece un agente, qué necesita cada `kind`) viven en `core.payments.tipos`; aquí solo se
lee y se escribe, siempre dentro del `tenant_scope` del negocio y con RLS forzada.

Concurrencia: toda escritura toma el advisory lock de `tipos_de_pago` del negocio (el mismo de `enforce_growth`), así
que las invariantes («nunca sin un tipo activo», un solo predeterminado, un solo contra entrega, el tope) se
comprueban sobre un estado que nadie más está cambiando. `SELECT … FOR UPDATE` no sirve: un negocio sin filas no
bloquea nada.

Errores: `ValueError` con un mensaje para el dueño (regla de negocio), `LookupError` si el tipo no existe en ESTE
negocio, `QuotaExceeded` si el plan está al tope (`enforce_growth`). Nada se crea al leer: `listar` no escribe.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import text

from core.billing.enforcement import enforce_growth, lock_growth
from core.db.session import get_session
from core.payments.tipos import (
    CLAVE_QR,
    CONTRA_ENTREGA,
    KINDS_CONTADOS,
    PAGO_EN_LINEA,
    TRANSFERENCIA,
    Tipo,
    normalizar_config,
    normalizar_instrucciones,
    normalizar_nombre,
    qr_key_valida,
    validar_negocio,
    validar_seleccion,
)
from core.shared.tenant import get_current_tenant_id

METRICA = "tipos_de_pago"
_COLUMNAS = "id, kind, nombre, enabled, position, instructions, config, is_default"
_NO_ENCONTRADO = "Tipo de pago no encontrado."
_PACK_DE_PAGOS = "pack_payments"


def _tenant() -> uuid.UUID:
    tenant_id = get_current_tenant_id()
    if tenant_id is None:
        raise RuntimeError("tipos de pago: usar dentro de tenant_scope()")
    return tenant_id


def _tipo(fila: Any) -> Tipo:
    config = fila.config if isinstance(fila.config, dict) else json.loads(fila.config or "{}")
    return Tipo(
        id=fila.id,
        kind=fila.kind,
        nombre=fila.nombre,
        enabled=bool(fila.enabled),
        position=int(fila.position),
        instructions=fila.instructions or "",
        config=config,
        is_default=bool(fila.is_default),
    )


async def _vivos(session: Any) -> list[Tipo]:
    filas = (
        await session.execute(
            text(f"select {_COLUMNAS} from payment_types where tenant_id = :t and deleted_at is null order by position, nombre, id"),
            {"t": _tenant()},
        )
    ).all()
    return [_tipo(f) for f in filas]


def _de(tipos: Sequence[Tipo], tipo_id: uuid.UUID) -> Tipo:
    for t in tipos:
        if t.id == tipo_id:
            return t
    raise LookupError(_NO_ENCONTRADO)


async def listar() -> list[Tipo]:
    """Los tipos vivos del negocio por `position`. No escribe (ADR-0206: nada de crear al leer)."""
    async with get_session() as session:
        return await _vivos(session)


async def asegurar_contra_entrega() -> None:
    """Contra entrega por defecto del negocio. Idempotente: lo llaman el alta de negocio y el backfill, nunca una lectura."""
    async with get_session() as session:
        await session.execute(
            text(
                "insert into payment_types (tenant_id, kind, nombre, enabled, position) "
                "values (:t, 'contra_entrega', 'Contra entrega', true, 0) on conflict do nothing"
            ),
            {"t": _tenant()},
        )


async def asegurar_capacidad() -> None:
    """La pasarela está registrada en el proceso: el primer pago en línea lo activa (worker, beat o API)."""
    from core.payments import payment_registry

    if not any(hasattr(c, "cuenta_existe") for c in payment_registry.all()):
        from core.agents.habilitacion import ensure_pack_activated

        await ensure_pack_activated(_PACK_DE_PAGOS)


async def _cuenta_viva(cuenta_id: str) -> None:
    """La cuenta de la pasarela existe (operación opcional del registro, invariante 5: el core no importa el pack)."""
    from core.payments import cuenta_existe

    await asegurar_capacidad()
    if not await cuenta_existe(uuid.UUID(cuenta_id)):
        raise ValueError("La cuenta de la pasarela ya no existe: elige otra.")


async def _cuenta_repetida(session: Any, cuenta_id: str, *, salvo: uuid.UUID | None = None) -> bool:
    fila = (
        await session.execute(
            text(
                "select 1 from payment_types where tenant_id = :t and deleted_at is null and kind = 'pago_en_linea' "
                "and config ->> 'cuenta_id' = :c and (cast(:yo as uuid) is null or id <> cast(:yo as uuid))"
            ),
            {"t": _tenant(), "c": cuenta_id, "yo": salvo},
        )
    ).first()
    return fila is not None


async def _validar_destino(session: Any, kind: str, config: dict[str, Any], *, salvo: uuid.UUID | None = None) -> None:
    if kind == PAGO_EN_LINEA:
        if await _cuenta_repetida(session, config["cuenta_id"], salvo=salvo):
            raise ValueError("Esa cuenta ya está registrada como tipo de pago.")
        await _cuenta_viva(config["cuenta_id"])


async def crear(
    kind: str,
    nombre: str,
    config: dict[str, Any] | None = None,
    *,
    instructions: str = "",
    enabled: bool = True,
    respetar_tope: bool = True,
) -> Tipo:
    """Registra un tipo de pago completo. La primera cuenta en línea queda como predeterminada.
    `respetar_tope=False` es solo para la migración de datos: un negocio que ya tenía más cuentas que su plan las
    conserva (no se pierde lo que ya cobraba) y no puede agregar más."""
    if kind == CONTRA_ENTREGA:
        raise ValueError("Contra entrega ya existe en el negocio: va por defecto.")
    limpio = normalizar_config(kind, config)
    nombre = normalizar_nombre(nombre)
    instrucciones = normalizar_instrucciones(instructions)
    tid = _tenant()
    async with get_session() as session:
        await lock_growth(tid, METRICA, session=session)
        if respetar_tope and kind in KINDS_CONTADOS:
            await enforce_growth(tid, METRICA, session=session)
        await _validar_destino(session, kind, limpio)
        vivos = await _vivos(session)
        predeterminado = kind == PAGO_EN_LINEA and not any(t.is_default for t in vivos)
        fila = (
            await session.execute(
                text(
                    "insert into payment_types (tenant_id, kind, nombre, enabled, is_default, position, instructions, config) "
                    "values (:t, :k, :n, :e, :d, :p, :i, cast(:c as jsonb)) "
                    f"returning {_COLUMNAS}"
                ),
                {
                    "t": tid, "k": kind, "n": nombre, "e": enabled, "d": predeterminado,
                    "p": max((t.position for t in vivos), default=0) + 1, "i": instrucciones, "c": json.dumps(limpio),
                },
            )
        ).one()
        return _tipo(fila)


def _otro_en_linea(vivos: Sequence[Tipo], tipo: Tipo) -> bool:
    return any(t.kind == PAGO_EN_LINEA and t.id != tipo.id for t in vivos)


async def actualizar(
    tipo_id: uuid.UUID,
    *,
    nombre: str | None = None,
    enabled: bool | None = None,
    instructions: str | None = None,
    config: dict[str, Any] | None = None,
) -> Tipo:
    """Cambia lo que se pase. Apagar el último tipo activo o el pago en línea predeterminado (habiendo otro) se rechaza."""
    tid = _tenant()
    async with get_session() as session:
        await lock_growth(tid, METRICA, session=session)
        vivos = await _vivos(session)
        actual = _de(vivos, tipo_id)
        nuevo_nombre = normalizar_nombre(nombre) if nombre is not None else actual.nombre
        nuevas_instrucciones = normalizar_instrucciones(instructions) if instructions is not None else actual.instructions
        nueva_config = normalizar_config(actual.kind, config) if config is not None else actual.config
        if config is not None and actual.kind == TRANSFERENCIA and actual.config.get(CLAVE_QR):
            # Editar la cuenta no toca el QR: lo cambian solo `fijar_qr` y el borrado del tipo.
            nueva_config = {**nueva_config, CLAVE_QR: actual.config[CLAVE_QR]}
        encendido = actual.enabled if enabled is None else enabled
        if actual.is_default and not encendido and _otro_en_linea(vivos, actual):
            raise ValueError("Elige otra cuenta predeterminada antes de apagar esta: sin ella el pago en línea dejaría de ofrecerse.")
        validar_negocio([Tipo(**{**actual.__dict__, "enabled": encendido}) if t.id == tipo_id else t for t in vivos])
        if config is not None:
            await _validar_destino(session, actual.kind, nueva_config, salvo=tipo_id)
        fila = (
            await session.execute(
                text(
                    "update payment_types set nombre = :n, enabled = :e, instructions = :i, config = cast(:c as jsonb), "
                    f"updated_at = now() where tenant_id = :t and id = :id and deleted_at is null returning {_COLUMNAS}"
                ),
                {"t": tid, "id": tipo_id, "n": nuevo_nombre, "e": encendido, "i": nuevas_instrucciones, "c": json.dumps(nueva_config)},
            )
        ).one()
        return _tipo(fila)


async def borrar(tipo_id: uuid.UUID) -> str | None:
    """Baja lógica. Contra entrega no se borra; tampoco el pago en línea predeterminado habiendo otro, ni el último activo.
    Devuelve la key del QR que tenía (y le quita la referencia) para que quien llama borre el archivo; `None` si no tenía."""
    tid = _tenant()
    async with get_session() as session:
        await lock_growth(tid, METRICA, session=session)
        vivos = await _vivos(session)
        actual = _de(vivos, tipo_id)
        if actual.kind == CONTRA_ENTREGA:
            raise ValueError("Contra entrega no se borra: puedes apagarla.")
        if actual.is_default and _otro_en_linea(vivos, actual):
            raise ValueError("Elige otra cuenta predeterminada antes de borrar esta: sin ella el pago en línea dejaría de ofrecerse.")
        validar_negocio([t for t in vivos if t.id != tipo_id])
        await session.execute(
            text(
                "update payment_types set deleted_at = now(), is_default = false, config = config - 'qr_key', updated_at = now() "
                "where tenant_id = :t and id = :id and deleted_at is null"
            ),
            {"t": tid, "id": tipo_id},
        )
        return actual.config.get(CLAVE_QR) if isinstance(actual.config.get(CLAVE_QR), str) else None


async def fijar_qr(tipo_id: uuid.UUID, key: str | None, *, slug: str) -> str | None:
    """Guarda (o quita, con `None`) la key del QR de una transferencia viva del negocio. Es la ÚNICA puerta del QR a la
    `config`: nada del cliente la escribe. Devuelve la key anterior (para borrar su archivo) o `None`.
    `ValueError` si el tipo no es una transferencia o la key no es de este negocio; `LookupError` si el tipo no existe."""
    if key is not None and not qr_key_valida(key, slug):
        raise ValueError("El QR no es de este negocio.")
    tid = _tenant()
    async with get_session() as session:
        await lock_growth(tid, METRICA, session=session)
        actual = _de(await _vivos(session), tipo_id)
        if actual.kind != TRANSFERENCIA:
            raise ValueError("Solo una cuenta de transferencia lleva código QR.")
        anterior = actual.config.get(CLAVE_QR)
        nueva = {k: v for k, v in actual.config.items() if k != CLAVE_QR}
        if key is not None:
            nueva[CLAVE_QR] = key
        await session.execute(
            text(
                "update payment_types set config = cast(:c as jsonb), updated_at = now() "
                "where tenant_id = :t and id = :id and deleted_at is null"
            ),
            {"t": tid, "id": tipo_id, "c": json.dumps(nueva)},
        )
        return anterior if isinstance(anterior, str) else None


async def predeterminar(tipo_id: uuid.UUID) -> None:
    """Marca un pago en línea activo como el predeterminado, quitando la marca al anterior en la misma transacción."""
    tid = _tenant()
    async with get_session() as session:
        await lock_growth(tid, METRICA, session=session)
        actual = _de(await _vivos(session), tipo_id)
        if actual.kind != PAGO_EN_LINEA:
            raise ValueError("Solo un pago en línea puede ser el predeterminado.")
        if not actual.enabled:
            raise ValueError("Enciende el pago en línea antes de dejarlo como predeterminado.")
        await session.execute(
            text("update payment_types set is_default = false, updated_at = now() where tenant_id = :t and is_default and deleted_at is null"),
            {"t": tid},
        )
        await session.execute(
            text("update payment_types set is_default = true, updated_at = now() where tenant_id = :t and id = :id"),
            {"t": tid, "id": tipo_id},
        )


# ------------------------------------------------------------------ selección del agente
async def seleccion_de(agent_id: uuid.UUID) -> list[uuid.UUID] | None:
    """Los tipos que el dueño eligió para el agente, o `None` si no eligió (usa el valor por defecto)."""
    async with get_session() as session:
        fila = (
            await session.execute(
                text("select type_ids from agent_payment_selection where tenant_id = :t and agent_id = :a and deleted_at is null"),
                {"t": _tenant(), "a": agent_id},
            )
        ).first()
    if fila is None:
        return None
    ids = fila.type_ids if isinstance(fila.type_ids, list) else json.loads(fila.type_ids or "[]")
    return [uuid.UUID(str(i)) for i in ids]


async def guardar_seleccion(agent_id: uuid.UUID, ids: Sequence[uuid.UUID]) -> list[uuid.UUID]:
    """Guarda la elección explícita del agente (una sola fila por agente; vuelve a la vida si estaba dada de baja)."""
    tid = _tenant()
    async with get_session() as session:
        await lock_growth(tid, METRICA, session=session)
        validas = validar_seleccion(await _vivos(session), list(ids))
        await session.execute(
            text(
                "insert into agent_payment_selection (tenant_id, agent_id, type_ids) values (:t, :a, cast(:ids as jsonb)) "
                "on conflict (tenant_id, agent_id) do update set type_ids = excluded.type_ids, deleted_at = null, updated_at = now()"
            ),
            {"t": tid, "a": agent_id, "ids": json.dumps([str(i) for i in validas])},
        )
    return validas


async def quitar_seleccion(agent_id: uuid.UUID) -> None:
    """Vuelve al valor por defecto (baja lógica, invariante 8)."""
    async with get_session() as session:
        await session.execute(
            text(
                "update agent_payment_selection set deleted_at = now(), updated_at = now() "
                "where tenant_id = :t and agent_id = :a and deleted_at is null"
            ),
            {"t": _tenant(), "a": agent_id},
        )
