from __future__ import annotations

import pytest

from core.memory.perfil import nombre_visible
from core.shared.identificador_cliente import identificador_visible


@pytest.mark.parametrize(
    ("externo", "visible"),
    [
        ("web:cf7834ced6544a9190c389b73865c13f", "web:cf78"),
        ("web:tienda:cf7834ced6544a9190c389b73865c13f", "web:cf78"),
        ("whatsapp:+573001234567", "whatsapp:+573001234567"),
        ("waweb:1", "waweb:1"),
        ("ana@ejemplo.co", "ana@ejemplo.co"),
        ("", ""),
        (None, None),
    ],
)
def test_solo_se_recorta_el_del_chat_web(externo: str | None, visible: str | None) -> None:
    assert identificador_visible(externo) == visible


def test_el_nombre_visible_usa_el_recortado() -> None:
    assert nombre_visible(name=None, external_id="web:cf7834ced6544a9190c389b73865c13f") == "web:cf78"
    assert nombre_visible(name="Ana", external_id="web:cf7834ced6544a9190c389b73865c13f") == "Ana"
