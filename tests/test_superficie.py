"""HU-TDA-12 · ADR-0235 · la superficie de una conversación: identidad, permisos, flujo y tarjeta. Sin base."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from core.agents.flow import FlowSection, ResolvedFlow, flujo_en_superficie
from core.gateway.sender import accion_de_pagina_valida
from core.mcp.types import ReglasDeSuperficie
from core.orchestrator import loop
from core.shared import superficie
from core.shared.superficie import Superficie

REGLAS = ReglasDeSuperficie(acciones_cerradas=frozenset({"crear_pedido"}), procedimientos_cerrados={"p.pedir": "order_id"})
TIENDA = Superficie("tienda", REGLAS, None)


@pytest.mark.parametrize(
    ("externo", "nombre"),
    [
        ("web:tienda:0123456789abcdef", "tienda"),
        ("web:0123456789abcdef", None),
        ("tienda:0123456789abcdef", None),  # el comprador que dejó sus datos en el checkout
        ("web:tienda:", None),
        ("web:tienda:a:b", None),
        ("whatsapp:+57300", None),
        (None, None),
    ],
)
def test_la_superficie_sale_del_identificador(externo: str | None, nombre: str | None) -> None:
    assert superficie.nombre_de(externo) == nombre


def test_sin_superficie_nada_se_cierra_y_un_bloque_no_hereda_la_de_otro() -> None:
    assert not superficie.cierra_accion("crear_pedido") and superficie.admite_herramienta("crear_pedido", "")
    assert not superficie.admite_herramienta("proponer", "tienda")
    with superficie.en(TIENDA):
        assert superficie.cierra_accion("crear_pedido") and superficie.cierra_procedimiento("p.pedir")
        assert superficie.admite_herramienta("proponer", "tienda") and not superficie.admite_herramienta("proponer", "otra")
        with superficie.en(None):
            assert superficie.vigente() is None
    assert superficie.vigente() is None


def test_la_de_otro_negocio_no_rige() -> None:
    import uuid

    with superficie.en(Superficie("tienda", REGLAS, uuid.uuid4())):
        assert superficie.vigente() is None


@pytest.mark.parametrize(
    ("bindings", "de_procedimientos", "concede"),
    [
        ([("crear_pedido", True)], frozenset(), True),
        ([], frozenset({"crear_pedido"}), True),
        ([("crear_pedido", False)], frozenset({"crear_pedido"}), False),  # el dueño la apagó
        ([("consultar_inventario", True)], frozenset(), False),
    ],
)
def test_quien_puede_lo_mayor_puede_lo_menor(monkeypatch, bindings, de_procedimientos, concede) -> None:
    tool = SimpleNamespace(concedida_por="crear_pedido", solo_en_superficie="tienda")
    monkeypatch.setattr(loop.mcp_host, "get_tool", lambda _n: tool)
    spec = SimpleNamespace(tools=[SimpleNamespace(tool=t, enabled=e) for t, e in bindings])
    assert loop._concedida_por_otra(spec, "proponer_carrito", de_procedimientos) is concede
    tool.solo_en_superficie = ""  # sin superficie, la relación no vale
    assert loop._concedida_por_otra(spec, "proponer_carrito", de_procedimientos) is False


def test_el_flujo_pierde_las_etapas_cerradas_y_conserva_sus_otras_herramientas() -> None:
    def _seccion(nombre: str, *tools: str) -> FlowSection:
        return FlowSection(id=nombre, label=nombre, purpose="x", pack="p", tools=list(tools))

    flow = ResolvedFlow(
        sections=[_seccion("ver", "consultar"), _seccion("cerrar", "crear_pedido", "pagar")], source="pack", unknown_tools=[]
    )
    assert flujo_en_superficie(flow, None) == (flow, ())
    nuevo, sueltas = flujo_en_superficie(flow, REGLAS)
    assert [s.id for s in nuevo.sections] == ["ver"] and sueltas == ("pagar",)
    assert len(flow.sections) == 2


def test_la_tarjeta_se_valida_antes_de_enviarse() -> None:
    buena: dict[str, Any] = {"type": "accion_de_pagina", "body": "Dos cafés", "button": "Agregar", "accion": "agregar", "datos": {"n": 1}}
    assert accion_de_pagina_valida(buena)
    for cambio in ({"body": " "}, {"button": ""}, {"accion": "Con Espacio"}, {"datos": []}, {"datos": {"x": "y" * 20_000}}):
        assert not accion_de_pagina_valida({**buena, **cambio})


def test_el_playbook_de_una_superficie_no_entra_a_los_demas_agentes() -> None:
    """Todo `.md` del pack va a la lista de cada agente: el de la tienda le diría a cualquiera que no tome pedidos."""
    from pack_commerce.tienda.superficie import REGLAS as de_la_tienda

    from core.onboarding import _pack_playbook_refs
    from core.presets.agentes import _playbooks_de_packs
    from core.shared.playbooks import CARPETA_DE_SUPERFICIE, playbook_roots

    propios = set(de_la_tienda.playbooks.values())
    de_superficie = {f.stem for raiz in playbook_roots() for f in (raiz / CARPETA_DE_SUPERFICIE).glob("*.md")}
    assert propios and propios <= de_superficie
    assert not de_superficie & _playbooks_de_packs()
    assert not de_superficie & {r["name"] for r in _pack_playbook_refs(["pack_commerce"])}
