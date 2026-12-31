"""Re-cifrado a la clave activa (HU-ARCH-43): sin base de datos.

Con dos claves (`k1` vieja, `k2` activa) comprueba que el valor pasa a `k2`, que el AAD de cada columna
se respeta y que el registro cubre toda columna cifrada del modelo (si aparece una nueva sin registrar,
este archivo falla: es la guarda contra el próximo olvido).
"""

from __future__ import annotations

import base64
import importlib
import importlib.util
import json
import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from core.config import get_settings
from core.shared import crypto, recifrado


def _script():
    """`scripts/recifrar_claves.py`: ahí se completa el registro con las columnas de los packs."""
    ruta = Path(__file__).resolve().parents[1] / "scripts" / "recifrar_claves.py"
    spec = importlib.util.spec_from_file_location("recifrar_claves", ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


_K1 = "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
_K2 = base64.b64encode(b"k2-k2-k2-k2-k2-k2-k2-k2-k2-k2-k2").decode()


@pytest.fixture
def dos_claves(monkeypatch):
    """`k1` sigue disponible y la activa pasa a `k2`."""
    settings = get_settings()
    monkeypatch.setattr(settings, "token_master_keys", json.dumps({"k1": _K1, "k2": _K2}))
    return settings


def _cifrar_con(monkeypatch, settings, key_id: str, plano: str, aad: bytes = b"") -> str:
    monkeypatch.setattr(settings, "token_active_key_id", key_id)
    return crypto.seal(plano, aad)


def test_clave_de_no_cuela_texto_cifrado_de_un_valor_mal_formado():
    assert recifrado.clave_de("gcm:v1:esto-no-es-una-clave-sino-texto") == recifrado.DESCONOCIDA
    assert recifrado.clave_de("gcm:v1::aXY=:Y3Q=") == recifrado.DESCONOCIDA


def test_clave_de_distingue_gcm_y_legado():
    assert recifrado.clave_de("gcm:v1:k7:aXY=:Y3Q=") == "k7"
    assert recifrado.clave_de(Fernet.generate_key().decode()) == recifrado.LEGADO


@pytest.mark.parametrize("aad", [b"", b"pack_installations:t:i"])
def test_recifrar_valor_pasa_a_la_clave_activa_y_se_lee(monkeypatch, dos_claves, aad):
    viejo = _cifrar_con(monkeypatch, dos_claves, "k1", "secreto", aad)
    assert recifrado.clave_de(viejo) == "k1"

    monkeypatch.setattr(dos_claves, "token_active_key_id", "k2")
    nuevo = recifrado.recifrar_valor(viejo, aad)

    assert recifrado.clave_de(nuevo) == "k2"
    assert crypto.unseal(nuevo, aad) == "secreto"


def test_recifrar_con_aad_equivocado_falla_y_no_devuelve_nada(monkeypatch, dos_claves):
    viejo = _cifrar_con(monkeypatch, dos_claves, "k1", "secreto", b"fila-a")
    monkeypatch.setattr(dos_claves, "token_active_key_id", "k2")
    with pytest.raises(RuntimeError):
        recifrado.recifrar_valor(viejo, b"fila-b")


def test_valor_fernet_legado_pasa_a_gcm_con_la_clave_activa(monkeypatch, dos_claves):
    legado = Fernet(get_settings().master_encryption_key.encode()).encrypt(b'{"a": 1}').decode()
    monkeypatch.setattr(dos_claves, "token_active_key_id", "k2")

    nuevo = recifrado.recifrar_valor(legado, b"")

    assert recifrado.clave_de(nuevo) == "k2"
    assert crypto.unseal(nuevo) == '{"a": 1}'


def test_key_id_desconocido_se_reporta_en_vez_de_probar_otra_clave(monkeypatch, dos_claves):
    viejo = _cifrar_con(monkeypatch, dos_claves, "k1", "secreto")
    monkeypatch.setattr(dos_claves, "token_master_keys", json.dumps({"k2": _K2}))
    monkeypatch.setattr(dos_claves, "token_active_key_id", "k2")
    with pytest.raises(crypto.UnknownKeyIdError):
        recifrado.recifrar_valor(viejo, b"")


def test_clave_activa_exige_estar_configurada(monkeypatch):
    monkeypatch.setattr(get_settings(), "token_active_key_id", "")
    with pytest.raises(RuntimeError):
        recifrado.clave_activa()


def test_los_aad_del_registro_son_los_de_cada_modulo():
    """El registro no reescribe los formatos: usa las funciones de cada módulo."""
    from pack_invoicing.emisor import _aad as aad_fact
    from pack_payments.cuentas import _aad as aad_pago

    from core.security.secretos import aad_instalacion

    t, i = uuid.uuid4(), uuid.uuid4()
    por_tabla = {c.tabla: c for c in _script().columnas_completas()}
    fila = {"tenant_id": t, "id": i}
    assert por_tabla["pack_installations"].aad(fila) == aad_instalacion(t, i)
    assert por_tabla["pack_invoicing_settings"].aad(fila) == aad_fact(t, i)
    assert por_tabla["pack_payments_accounts"].aad(fila) == aad_pago(t, i)
    assert por_tabla["channel_connections"].aad(fila) == b""


def _tablas() -> dict:
    """Tablas del core y de todos los packs (cada pack tiene su propio `Base`)."""
    from pathlib import Path

    from core.db import models  # noqa: F401
    from core.db.models import Base

    tablas = dict(Base.metadata.tables)
    for archivo in sorted((Path(__file__).resolve().parent.parent / "packages").glob("*/*/models.py")):
        modulo = importlib.import_module(f"{archivo.parent.name}.models")
        base = getattr(modulo, "Base", None)
        if base is not None:
            tablas.update(base.metadata.tables)
    return tablas


def test_el_registro_cubre_toda_columna_cifrada_del_modelo():
    """Si alguien agrega una columna `*_encrypted` / `*_cifrados` sin registrarla aquí, quedaría con la
    clave vieja y se perdería al retirarla."""
    candidatas = {
        (tabla.name, col.name)
        for tabla in _tablas().values()
        for col in tabla.columns
        if col.name.endswith(("_encrypted", "_cifrados", "_cifrado"))
        and str(col.type).upper().startswith(("TEXT", "VARCHAR"))
    }
    registradas = {(c.tabla, c.columna) for c in _script().columnas_completas()}

    assert candidatas == registradas, (
        f"columnas cifradas sin registrar: {sorted(candidatas - registradas)}; "
        f"registradas que ya no existen: {sorted(registradas - candidatas)}"
    )


def test_el_registro_coincide_con_las_claves_primarias_reales():
    tablas = _tablas()
    for col in _script().columnas_completas():
        tabla = tablas[col.tabla]
        assert {c.name for c in tabla.primary_key.columns} == set(col.pk), col.tabla
        assert "tenant_id" in tabla.columns, col.tabla
