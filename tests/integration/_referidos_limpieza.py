"""Limpieza de lo que la migración 0167 se niega a revertir (HU-REF-18).

Las atribuciones `formulario` y los referidos `landing` no se pueden borrar ni cambiar (triggers de 0164) y la bajada
de 0167 se niega si existen. Los tests de migración que bajan más allá de 0167 (0161, 0162, 0164…) comparten la base con
los que las crean: quien las crea las borra al terminar, como dueño y con el trigger de borrado apagado un instante.
"""

from __future__ import annotations

import os


async def vaciar_formulario() -> None:
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    # Sin `get_settings()`: llamarla acá (tras el teardown de la fixture del vendedor) fija en su caché el entorno de otro test.
    engine = create_async_engine(os.environ.get("MIGRATIONS_DATABASE_URL") or os.environ["DATABASE_URL"])
    try:
        async with engine.begin() as conn:
            for tabla, trigger, donde in (
                ("referrals", "referrals_sin_borrar", "via = 'landing'"),
                ("referral_attributions", "referral_attributions_sin_borrar", "origen = 'formulario'"),
            ):
                await conn.execute(text(f"ALTER TABLE {tabla} DISABLE TRIGGER {trigger}"))
                await conn.execute(text(f"DELETE FROM {tabla} WHERE {donde}"))
                await conn.execute(text(f"ALTER TABLE {tabla} ENABLE TRIGGER {trigger}"))
    finally:
        await engine.dispose()
