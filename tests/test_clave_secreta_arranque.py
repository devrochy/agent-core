"""Guards de arranque: `APP_SECRET_KEY` (evaluación 2026-11-09, punto 1) y claves de cifrado (HU-ARCH-43)."""

from __future__ import annotations

import base64
import json

import pytest

from core.config import (
    ClavesDeCifradoInvalidas,
    ClaveSecretaInsegura,
    Settings,
    verificar_clave_secreta,
    verificar_claves_de_cifrado,
)

CLAVE_BUENA = "a" * 64


def _ajustes(monkeypatch: pytest.MonkeyPatch, **entorno: str) -> Settings:
    for nombre, valor in entorno.items():
        monkeypatch.setenv(nombre, valor)
    return Settings(_env_file=None)


@pytest.mark.parametrize("clave", ["change-me", "", "  ", "CHANGE-ME", "ci-only-not-a-secret-app-key", "x" * 31])
def test_produccion_rechaza_clave_de_ejemplo_o_corta(monkeypatch: pytest.MonkeyPatch, clave: str) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production", APP_SECRET_KEY=clave)
    with pytest.raises(ClaveSecretaInsegura, match="openssl rand -hex 32"):
        verificar_clave_secreta(ajustes)


def test_produccion_sin_variable_usa_el_default_y_falla(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_SECRET_KEY", raising=False)
    ajustes = _ajustes(monkeypatch, APP_ENV="production")
    with pytest.raises(ClaveSecretaInsegura):
        verificar_clave_secreta(ajustes)


def test_produccion_acepta_clave_de_32_o_mas(monkeypatch: pytest.MonkeyPatch) -> None:
    verificar_clave_secreta(_ajustes(monkeypatch, APP_ENV="production", APP_SECRET_KEY="b" * 32))
    verificar_clave_secreta(_ajustes(monkeypatch, APP_ENV="production", APP_SECRET_KEY=CLAVE_BUENA))


def test_desarrollo_no_exige_nada(monkeypatch: pytest.MonkeyPatch) -> None:
    verificar_clave_secreta(_ajustes(monkeypatch, APP_ENV="development", APP_SECRET_KEY="change-me"))


def test_el_mensaje_no_incluye_la_clave(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production", APP_SECRET_KEY="corta-pero-secreta")
    with pytest.raises(ClaveSecretaInsegura) as error:
        verificar_clave_secreta(ajustes)
    assert "corta-pero-secreta" not in str(error.value)


# --- Preflight de TOKEN_MASTER_KEYS / TOKEN_ACTIVE_KEY_ID (HU-ARCH-43, ADR-0027) ---

_B64_32 = base64.b64encode(b"0123456789abcdef0123456789abcdef").decode()
_SECRETO_B64 = base64.b64encode(b"s3cr3t-s3cr3t-s3cr3t-s3cr3t-1234").decode()


def _claves(**por_id: str) -> str:
    return json.dumps(por_id)


def test_cifrado_produccion_valida_arranca(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(
        monkeypatch, APP_ENV="production", TOKEN_MASTER_KEYS=_claves(k1=_B64_32, k2=_B64_32), TOKEN_ACTIVE_KEY_ID="k2"
    )
    verificar_claves_de_cifrado(ajustes)


def test_cifrado_produccion_con_activa_ausente_falla(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production", TOKEN_MASTER_KEYS=_claves(k1=_B64_32), TOKEN_ACTIVE_KEY_ID="k9")
    with pytest.raises(ClavesDeCifradoInvalidas, match="k9"):
        verificar_claves_de_cifrado(ajustes)


@pytest.mark.parametrize(
    "claves",
    ["", "{}", "no-es-json", "[]", '{"k1": 5}', '{"k1": "no es base64!"}', '{"k1": "' + base64.b64encode(b"corta").decode() + '"}'],
)
def test_cifrado_produccion_con_claves_vacias_o_mal_formadas_falla(monkeypatch: pytest.MonkeyPatch, claves: str) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="production", TOKEN_MASTER_KEYS=claves, TOKEN_ACTIVE_KEY_ID="k1")
    with pytest.raises(ClavesDeCifradoInvalidas):
        verificar_claves_de_cifrado(ajustes)


def test_cifrado_produccion_sin_activa_falla(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TOKEN_ACTIVE_KEY_ID", raising=False)
    ajustes = _ajustes(monkeypatch, APP_ENV="production", TOKEN_MASTER_KEYS=_claves(k1=_B64_32))
    with pytest.raises(ClavesDeCifradoInvalidas, match="TOKEN_ACTIVE_KEY_ID"):
        verificar_claves_de_cifrado(ajustes)


def test_cifrado_fuera_de_produccion_no_exige_nada(monkeypatch: pytest.MonkeyPatch) -> None:
    ajustes = _ajustes(monkeypatch, APP_ENV="development", TOKEN_MASTER_KEYS="basura", TOKEN_ACTIVE_KEY_ID="k9")
    verificar_claves_de_cifrado(ajustes)


@pytest.mark.parametrize("activa", ["k9", "k1"])
def test_cifrado_el_mensaje_no_filtra_claves(monkeypatch: pytest.MonkeyPatch, activa: str) -> None:
    malas = [
        _claves(k1=_SECRETO_B64[:-4]),  # mal formada
        _claves(k1=base64.b64encode(b"corta-pero-secreta").decode()),  # largo incorrecto
        _claves(k1=_SECRETO_B64, k2=_SECRETO_B64) if activa == "k9" else "{",  # activa ausente / JSON roto
    ]
    for valor in malas:
        ajustes = _ajustes(monkeypatch, APP_ENV="production", TOKEN_MASTER_KEYS=valor, TOKEN_ACTIVE_KEY_ID=activa)
        with pytest.raises(ClavesDeCifradoInvalidas) as error:
            verificar_claves_de_cifrado(ajustes)
        mensaje = str(error.value)
        assert _SECRETO_B64 not in mensaje and _SECRETO_B64[:-4] not in mensaje
        assert "corta-pero-secreta" not in mensaje and base64.b64encode(b"corta-pero-secreta").decode() not in mensaje
