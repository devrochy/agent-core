"""Pago en línea del negocio de prueba como lo registra el dueño (ADR-0220): una cuenta de la pasarela y su tipo."""

from __future__ import annotations

import uuid


async def registrar_pago_en_linea(nombre: str = "Cuenta de prueba") -> uuid.UUID:
    """Dentro de un `tenant_scope`: crea la cuenta Wompi (idempotente por nombre) y su tipo de pago en línea."""
    from pack_payments.cuentas import crear_cuenta, listar_cuentas

    from core.payments import tipos_servicio
    from core.plugin_manager import plugin_manager

    plugin_manager.scan()  # en la app lo hace el arranque
    tipos = await tipos_servicio.listar()
    existente = next((t for t in tipos if t.kind == "pago_en_linea"), None)
    if existente is not None:
        return existente.id
    cuentas = await listar_cuentas()
    cuenta = cuentas[0] if cuentas else await crear_cuenta(
        nombre=nombre, public_key="pub_test_x", private_key="prv_test_x", events_secret="test_x"
    )
    return (await tipos_servicio.crear("pago_en_linea", "Pago en línea", {"cuenta_id": str(cuenta.id)})).id


async def registrar_transferencia(entidad: str = "Nequi", numero: str = "3001112233") -> uuid.UUID:
    """Dentro de un `tenant_scope`: el tipo de pago de transferencia con una cuenta (idempotente por entidad y número)."""
    from core.payments import tipos_servicio

    existente = next(
        (
            t
            for t in await tipos_servicio.listar()
            if t.kind == "transferencia" and t.config.get("entity") == entidad and t.config.get("accountNumber") == numero
        ),
        None,
    )
    if existente is not None:
        return existente.id
    config = {"entity": entidad, "accountNumber": numero, "proof_required": True, "ocr_enabled": False}
    return (await tipos_servicio.crear("transferencia", entidad, config)).id


async def vaciar_tipos_de_pago_como_dueno() -> None:
    """Para los tests de migración que bajan por la 0168: su `downgrade` se niega si hay tipos o selecciones (a propósito),
    y otros archivos de la misma base los dejan. También quita el gasto `ayuda`, que frena la bajada de la 0176. Como
    dueño y sin RLS: el test prepara su propio estado."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from core.config import get_settings

    settings = get_settings()
    engine = create_async_engine(settings.migrations_database_url or settings.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SET LOCAL session_replication_role = replica"))
            await conn.execute(text("DELETE FROM agent_payment_selection"))
            await conn.execute(text("DELETE FROM payment_types WHERE kind <> 'contra_entrega'"))
            await conn.execute(text("DELETE FROM usage_ledger WHERE kind = 'ayuda'"))
    finally:
        await engine.dispose()


async def crear_agente(tenant_id: uuid.UUID, key: str = "ventas") -> uuid.UUID:
    """Un agente real del negocio: la selección de tipos lo referencia por FK compuesta `(tenant_id, agent_id)`."""
    from sqlalchemy import text

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        async with get_session() as session:
            r = await session.execute(
                text("insert into agents (tenant_id, key, kind, name) values (:t, :k, 'specialist', 'Ventas') returning id"),
                {"t": tenant_id, "k": key},
            )
            return r.scalar_one()


async def asegurar_contra_entrega_vigente(tenant_id: uuid.UUID) -> None:
    """Precondición de los tests de Comercio que validan la forma de pago: el negocio ofrece contra entrega, encendida.

    El reset autouse de `conftest.py` ya lo hace antes de cada test, pero la base se comparte entre workers de xdist: un
    test de migración que baja y sube la 0168 en otro worker deja al negocio sin tipos entre el reset y el test
    («Esa forma de pago no está habilitada», `formas_disponibles: []`). Repetirlo dentro del test cierra esa ventana."""
    from sqlalchemy import text

    from core.db.session import get_session
    from core.payments.tipos_servicio import asegurar_contra_entrega
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tenant_id):
        await asegurar_contra_entrega()
        async with get_session() as session:
            await session.execute(
                text("update payment_types set enabled = true where kind = 'contra_entrega' and deleted_at is null")
            )
