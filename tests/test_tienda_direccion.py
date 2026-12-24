"""HU-TDA-04 · reglas del nombre y de `TIENDA_URL`, sin base de datos."""

from __future__ import annotations

from pathlib import Path

import pytest
from pack_commerce.tienda import direccion, publica
from pydantic import ValidationError

from core.config import Settings, get_settings

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    ("texto", "nombre"),
    [("Panadería La 14", "panaderia-la-14"), ("  Toniño ", "tonino"), ("¡!", ""), ("a" * 62 + " bc", "a" * 62)],
)
def test_normalizar(texto: str, nombre: str) -> None:
    assert direccion.normalizar(texto) == nombre


def test_los_reservados_son_direcciones_bien_escritas() -> None:
    assert all(direccion.bien_formado(n) for n in direccion.RESERVADOS)


@pytest.mark.parametrize(
    "url", ["https://solvershub.site", "https://{subdominio}", "{subdominio}.x.co", "https://x.co/{subdominio}/y"]
)
def test_tienda_url_mal_escrita_no_arranca(url: str) -> None:
    with pytest.raises(ValidationError):
        Settings(TIENDA_URL=url)


def test_subdominio_de(monkeypatch) -> None:
    assert publica.subdominio_de("Cafe.solvershub.site:443") == "cafe"
    assert publica.subdominio_de("cafe.solvershub.site.") == "cafe"
    for malo in ("cafe.otro.site", "a.b.solvershub.site", "", "solvershub.site", "-a"):
        assert publica.subdominio_de(malo) is None
    monkeypatch.setattr(get_settings(), "tienda_url", "http://{subdominio}.localhost:3000")
    assert publica.subdominio_de("cafe.localhost:3000") == "cafe"
    assert direccion.url_de("cafe") == "http://cafe.localhost:3000"


def test_los_nombres_tomados_solo_se_tocan_desde_su_modulo() -> None:
    """`storefront_reserved_names` es una tabla de sistema sin RLS (ADR-0235 §2)."""
    dueno = ROOT / "packages/pack-commerce/pack_commerce/tienda/direccion.py"
    otros = [
        str(p.relative_to(ROOT))
        for raiz in ("core", "packages", "scripts", "cli")
        for p in (ROOT / raiz).rglob("*.py")
        if p != dueno and "alembic" not in p.parts
        and any("storefront_reserved_names" in x and "`" not in x for x in p.read_text(encoding="utf-8").splitlines())
    ]
    assert otros == []
