"""`entregado_en` del resultado de `crear_pedido`: solo con los datos que hay (A-61)."""

import pytest
from pack_commerce.skills import _entregado_en


@pytest.mark.parametrize(
    ("metodo", "datos", "esperado"),
    [
        ("recoger_en_tienda", {"full_name": "Ana"}, "recoger en tienda"),
        ("domicilio", {"address": "Calle 10", "municipality": "Bogotá", "city": "Bogotá"}, "Calle 10, Bogotá, Bogotá"),
        ("domicilio", {"address": "Calle 10", "municipality": "Chía", "city": None}, "Calle 10, Chía"),
    ],
)
def test_entregado_en_no_escribe_none(metodo, datos, esperado) -> None:
    assert _entregado_en(metodo, datos) == esperado
