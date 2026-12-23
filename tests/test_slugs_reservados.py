"""Nombres reservados de `TENANTS_ROOT`: las carpetas de la plataforma no son de ningún negocio."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

import core.almacenamiento as almacenamiento
from core import onboarding, tenants

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32


@pytest.fixture
def raiz(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(almacenamiento, "tenants_root", lambda: tmp_path)
    monkeypatch.setattr(onboarding, "tenants_root", lambda: tmp_path)
    return tmp_path


@pytest.fixture
def alertas(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    enviadas: list[str] = []

    async def _alerta(titulo: str, texto: str, **_kw: object) -> None:
        enviadas.append(f"{titulo}\n{texto}")

    monkeypatch.setattr("core.shared.alerts.send_alert", _alerta)
    return enviadas


async def test_la_purga_conserva_la_carpeta_de_la_plataforma(raiz: Path, alertas: list[str]) -> None:
    avatar = almacenamiento.guardar("avatar", PNG, mimetype="image/png", nombre_base="u1")
    almacenamiento.guardar("producto", PNG, mimetype="image/png", tenant_slug="avatares", nombre_base="p1")

    completa = await tenants._borrar_archivos_del_tenant(uuid.uuid4(), "avatares")

    assert (raiz / avatar.key).is_file()
    assert completa is False
    assert len(alertas) == 1
    # El aviso no puede pedir que se borre la carpeta entera.
    assert "Bórrala a mano" not in alertas[0]
    assert "No borres la carpeta" in alertas[0]
    for perfil in almacenamiento.PERFILES.values():
        if perfil.tenant_scoped:
            assert perfil.carpeta in alertas[0]
    assert "evidencias" in alertas[0]


@pytest.mark.parametrize("destino", ["avatares", "otro"])
async def test_la_purga_no_sigue_un_enlace_a_otra_carpeta(raiz: Path, alertas: list[str], destino: str) -> None:
    almacenamiento.guardar("avatar", PNG, mimetype="image/png", nombre_base="u1")
    almacenamiento.guardar("producto", PNG, mimetype="image/png", tenant_slug="otro", nombre_base="p1")
    (raiz / "acme").symlink_to(raiz / destino)

    with pytest.raises(onboarding.CarpetaEnlazadaError):
        onboarding.borrar_carpeta_del_tenant("acme")
    assert await tenants._borrar_archivos_del_tenant(uuid.uuid4(), "acme") is False

    assert (raiz / "avatares" / "u1.png").is_file()
    assert (raiz / "otro" / "productos" / "p1.png").is_file()
    assert len(alertas) == 1
    assert "enlace" in alertas[0] and "Bórrala a mano" not in alertas[0]


async def test_la_purga_de_un_negocio_normal_borra_su_carpeta_y_conserva_las_globales(
    raiz: Path, alertas: list[str]
) -> None:
    avatar = almacenamiento.guardar("avatar", PNG, mimetype="image/png", nombre_base="u1")
    almacenamiento.guardar("producto", PNG, mimetype="image/png", tenant_slug="acme", nombre_base="p1")

    assert await tenants._borrar_archivos_del_tenant(uuid.uuid4(), "acme") is True
    assert not (raiz / "acme").exists()
    assert (raiz / avatar.key).is_file()
    assert alertas == []


def test_los_reservados_salen_de_los_perfiles_globales(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.almacenamiento.perfiles import PERFILES, Perfil

    assert onboarding.slug_reservado("avatares")
    assert not onboarding.slug_reservado("avatares-abc123")
    assert not onboarding.slug_reservado("productos")  # carpeta de cada negocio, no global

    monkeypatch.setitem(PERFILES, "x", Perfil("x", "compartida/sub", frozenset(), 1, tenant_scoped=False))
    assert onboarding.slug_reservado("compartida")
    assert not onboarding.slug_reservado("sub")


def test_un_negocio_existente_conserva_su_carpeta(raiz: Path) -> None:
    """La regla es del alta: leer y guardar de un negocio que ya existe no cambia."""
    ref = almacenamiento.guardar("producto", PNG, mimetype="image/png", tenant_slug="avatares", nombre_base="p1")
    assert almacenamiento.abrir(ref.key, dentro_de=almacenamiento.carpeta_de("producto", "avatares")) is not None
