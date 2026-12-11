"""Re-cifrado de secretos a la clave activa contra Postgres (HU-ARCH-43).

Se siembra con los escritores reales de cada módulo (config de leads, cuentas de pago, tokens de Meta) bajo la
clave `k1`; se activa `k2` y se corre el re-cifrado. Cada valor se lee DESPUÉS con el lector del propio
módulo: eso prueba que el AAD era el correcto, que un `unseal` propio no probaría.
"""

from __future__ import annotations

import json
import os
import uuid

import pytest
from _api_helpers import uniq
from sqlalchemy import text

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
    pytest.mark.aislamiento,  # subconjunto de las PRs a develop (ADR-0120)
]

_K1 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
_K2 = "azItazItazItazItazItazItazItazItazItazItazI="


@pytest.fixture
def dos_claves(monkeypatch):
    """Siembra con `k1` activa; el test pasa a `k2` cuando lo decide."""
    from core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "token_master_keys", json.dumps({"k1": _K1, "k2": _K2}))
    monkeypatch.setattr(settings, "token_active_key_id", "k1")

    def activar(key_id: str) -> None:
        monkeypatch.setattr(settings, "token_active_key_id", key_id)

    return activar


def _columnas():
    """Registro completo: las del core más las de los packs, que añade `scripts/recifrar_claves.py`."""
    import importlib.util
    from pathlib import Path

    ruta = Path(__file__).resolve().parents[2] / "scripts" / "recifrar_claves.py"
    spec = importlib.util.spec_from_file_location("recifrar_claves", ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo.columnas_completas()


async def _recifrar(tid: uuid.UUID, *, aplicar: bool):
    from core.shared.recifrado import recifrar_negocio

    return await recifrar_negocio(tid, aplicar=aplicar, columnas=_columnas())


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    tid, _ = await onboard_tenant(name="Recifrado", slug=uniq("recif"), packs=[], sembrar_ejemplos=False)
    return tid


async def _clave_de_las_filas(tid: uuid.UUID) -> dict[str, set[str]]:
    from core.db.session import get_session
    from core.shared.recifrado import clave_de
    from core.shared.tenant import tenant_scope

    claves: dict[str, set[str]] = {}
    async with tenant_scope(tid), get_session() as s:
        for c in _columnas():
            if (await s.execute(text("SELECT to_regclass(:t)"), {"t": c.tabla})).scalar() is None:
                continue  # el pack no está instalado en este stack
            filas = (
                await s.execute(
                    text(f"SELECT {c.columna} FROM {c.tabla} WHERE tenant_id = :t AND {c.columna} IS NOT NULL"),
                    {"t": tid},
                )
            ).all()
            if filas:
                claves[f"{c.tabla}.{c.columna}"] = {clave_de(f[0]) for f in filas}
    return claves


async def _sembrar(tid: uuid.UUID) -> uuid.UUID:
    """Config de leads (AAD vacío), cuenta de pagos (AAD de la fila) y un token de Meta (AAD tenant+conexión+tipo)."""
    from pack_payments.cuentas import crear_cuenta

    from core.db.session import get_session
    from core.gateway.meta_token_store import put_token
    from core.leads import config as leads
    from core.shared.tenant import tenant_scope

    conexion = uuid.uuid4()
    async with tenant_scope(tid):
        async with get_session() as s:
            await leads.guardar(s, tid, leads.ConfigCaptarLeads())
            await s.execute(
                text(
                    "INSERT INTO meta_connections (id, tenant_id, channel, meta_app_id, origin) VALUES (:i, :t, 'whatsapp', 'app', 'manual')"
                ),
                {"i": conexion, "t": tid},
            )
        await crear_cuenta(
            nombre="Cuenta",
            public_key="pub_test_x",
            private_key="prv_test_secreto",
            events_secret="evt_secreto",
        )
        await put_token(conexion, "app_access", "sujeto", "token-de-meta-secreto")
    return conexion


async def _leer(tid: uuid.UUID, conexion: uuid.UUID) -> None:
    """Lee con los lectores de cada módulo: si el AAD fuera otro, fallaría."""
    from pack_payments.cuentas import config_de_cuenta, listar_cuentas

    from core.gateway.meta_token_store import get_token
    from core.leads import config as leads
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        assert await leads.cargar_del_negocio(tid) is not None
        cuentas = await listar_cuentas()
        assert len(cuentas) == 1
        assert (await config_de_cuenta(cuentas[0].id)).private_key.get_secret_value() == "prv_test_secreto"
        assert await get_token(conexion, "app_access", "sujeto") == "token-de-meta-secreto"


async def test_recifrar_pasa_todo_a_la_clave_activa_y_se_lee_con_los_lectores_reales(
    dos_claves,
) -> None:
    tid = await _negocio()
    conexion = await _sembrar(tid)
    antes = await _clave_de_las_filas(tid)
    assert antes and all(claves == {"k1"} for claves in antes.values())

    dos_claves("k2")
    seco = {c.nombre: c for c in await _recifrar(tid, aplicar=False)}
    assert seco["tokens_meta"].migradas == 1 and seco["tokens_meta"].total == 1
    assert await _clave_de_las_filas(tid) == antes  # el dry-run no escribe nada

    real = {c.nombre: c for c in await _recifrar(tid, aplicar=True)}
    assert sum(c.fallidas + c.cambiadas for c in real.values()) == 0
    assert real["tokens_meta"].migradas == 1
    despues = await _clave_de_las_filas(tid)
    assert despues.keys() == antes.keys() and all(claves == {"k2"} for claves in despues.values())
    await _leer(tid, conexion)

    otra = await _recifrar(tid, aplicar=True)  # idempotente
    assert sum(c.migradas for c in otra) == 0
    assert sum(c.al_dia for c in otra) == sum(c.total for c in otra) > 0
    await _leer(tid, conexion)


async def test_con_la_clave_vieja_retirada_todo_sigue_legible(dos_claves, monkeypatch) -> None:
    from core.config import get_settings

    tid = await _negocio()
    conexion = await _sembrar(tid)
    dos_claves("k2")
    await _recifrar(tid, aplicar=True)

    monkeypatch.setattr(get_settings(), "token_master_keys", json.dumps({"k2": _K2}))
    await _leer(tid, conexion)


async def test_una_fila_ilegible_se_reporta_y_las_demas_se_procesan(dos_claves) -> None:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    tid = await _negocio()
    await _sembrar(tid)
    async with tenant_scope(tid), get_session() as s:  # una fila con un `key_id` que ya no existe
        await s.execute(
            text("UPDATE lead_settings SET config_encrypted = :v WHERE tenant_id = :t"),
            {"v": "gcm:v1:fantasma:aXY=:Y3Q=", "t": tid},
        )
    dos_claves("k2")

    resultado = {c.nombre: c for c in await _recifrar(tid, aplicar=True)}

    assert resultado["lead_settings.config_encrypted"].fallidas == 1
    assert "UnknownKeyIdError" in resultado["lead_settings.config_encrypted"].fallos[0]
    assert "fantasma" not in " ".join(resultado["lead_settings.config_encrypted"].fallos)
    assert resultado["tokens_meta"].migradas == 1
    assert resultado["pack_payments_accounts.secretos_cifrados"].migradas == 1


async def test_el_recifrado_de_un_negocio_no_toca_a_otro(dos_claves) -> None:
    a, b = await _negocio(), await _negocio()
    await _sembrar(a)
    await _sembrar(b)
    dos_claves("k2")

    await _recifrar(a, aplicar=True)

    assert all(c == {"k2"} for c in (await _clave_de_las_filas(a)).values())
    assert all(c == {"k1"} for c in (await _clave_de_las_filas(b)).values())


async def test_fuera_del_scope_del_negocio_falla_en_vez_de_dar_todo_al_dia(dos_claves) -> None:
    from core.gateway.meta_token_store import recifrar_tokens
    from core.shared.recifrado import recifrar_columna, recifrar_todo
    from core.shared.tenant import tenant_scope

    a, b = await _negocio(), await _negocio()
    dos_claves("k2")
    with pytest.raises(RuntimeError):
        await recifrar_columna(_columnas()[0], a, aplicar=False)  # sin scope
    async with tenant_scope(b):
        with pytest.raises(RuntimeError):
            await recifrar_columna(_columnas()[0], a, aplicar=False)  # scope de otro negocio
        with pytest.raises(RuntimeError):
            await recifrar_tokens(a, aplicar=False)
    with pytest.raises(ValueError):
        await recifrar_todo(aplicar=False, tenant_id=uuid.uuid4(), columnas=_columnas())  # negocio que no existe
