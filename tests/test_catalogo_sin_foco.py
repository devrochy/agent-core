"""El catálogo se puede consultar sin una tarea en foco.

Sin foco, el motor de procedimientos solo ofrece las tools `always_available` (el flujo compilado de la
release trae solo las secciones del core). `consultar_inventario` es de solo lectura: si no se ofrece, un
cliente nuevo que pregunta precios recibe «no tengo la herramienta de inventario» hasta que inicie un pedido.
Las tools que comprometen algo (cotizar, pedir, pagar) siguen yendo solo por el procedimiento.
"""

from __future__ import annotations


def test_consultar_inventario_se_ofrece_sin_foco() -> None:
    from pack_commerce.skills import CatalogSkill

    tools = {t.name: t for t in CatalogSkill().get_tools()}
    inventario = tools["consultar_inventario"]
    assert inventario.always_available is True
    assert inventario.solo_lectura is True
    assert inventario.side_effect == "read"


def test_solo_consultar_inventario_es_siempre_disponible_en_comercio() -> None:
    from pack_commerce.skills import CatalogSkill, OrderSkill

    siempre = {
        t.name
        for skill in (CatalogSkill(), OrderSkill())
        for t in skill.get_tools()
        if t.always_available and not t.solo_en_superficie
    }
    assert siempre == {"consultar_inventario"}
