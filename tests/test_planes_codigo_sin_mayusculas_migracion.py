"""#673: la unicidad del código de plan es sobre `lower(codigo)` (la búsqueda ya ignora mayúsculas)."""

from __future__ import annotations

from pathlib import Path

MIG = Path(__file__).resolve().parents[1] / "packages/pack-subscriptions/alembic/versions/0016_codigo_de_plan_sin_mayusculas.py"


def test_indice_unico_sobre_lower_codigo() -> None:
    src = MIG.read_text()
    assert "(tenant_id, lower(codigo)) where deleted_at is null" in src
    assert 'down_revision = "pack_subscriptions_0015"' in src
