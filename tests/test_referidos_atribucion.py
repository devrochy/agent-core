"""HU-REF-06 · atribución de referidos sin base: contrato de la tool, orden de las puertas y exclusiones.

La verificación literal contra `messages`, el reemplazo y el aislamiento van contra Postgres real en
`tests/integration/test_referidos_atribucion_db.py`.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pack_subscriptions import referidos as tool_mod

from core.referrals import atribucion
from core.referrals.acciones import ACCIONES_REFERIDOS, TOOL_REGISTRAR_CODIGO, es_de_referidos

VENDEDOR = uuid.uuid4()
CLIENTE = uuid.uuid4()
CHAT = uuid.uuid4()
CODIGO = "K7M3PQ2X"


@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("k7m3pq2x", "K7M3PQ2X"),
        (" k7m3-pq2x ", "K7M3PQ2X"),
        ("K7M3 PQ2X", "K7M3PQ2X"),
        ("k7m3_pq2.x", "K7M3PQ2X"),
        (None, ""),
        (12345678, ""),
        ({"codigo": CODIGO}, ""),
        ("A" * 500, "A" * atribucion._MAX_ENTRADA),
    ],
)
def test_normalizar(entrada, esperado) -> None:
    assert atribucion.normalizar(entrada) == esperado


def test_el_patron_literal_exige_token_completo_y_tolera_un_separador() -> None:
    import re

    # Postgres ARE y `re` coinciden en este subconjunto (lookarounds, clases, {0,1}); `~*` es sin distinguir mayúsculas.
    patron = re.compile(atribucion._patron_literal(CODIGO).replace("\\t", "\t"), re.IGNORECASE)
    assert patron.search("mi código es k7m3-pq2x, gracias")
    assert patron.search("K7M3PQ2X")
    assert not patron.search("K7M3PQ2XZ")
    assert not patron.search("ZK7M3PQ2X")
    assert not patron.search("K7M3  PQ2X")  # a lo sumo UN separador


class _Fake:
    """Reemplaza las puertas con efectos para fijar el orden en que se consultan."""

    def __init__(self, monkeypatch, *, vendedor=True, activo=True, limite=False, en_chat=True, referidor=None, negocio=False):
        self.llamadas: list[str] = []
        referidor = referidor if referidor is not None else uuid.uuid4()

        async def es_vendedor(_t):
            self.llamadas.append("es_vendedor")
            return vendedor

        async def leer(_t):
            self.llamadas.append("programa")
            return {"activo": activo, "vigencia_atribucion_dias": 90}

        async def hit(bucket, *, guards=(), name):
            self.llamadas.append(f"hit:{len(guards)}")
            self.bucket = bucket
            return limite

        async def record(bucket, *, name):
            self.llamadas.append("record")

        async def negocio_(_v, _c):
            self.llamadas.append("negocio")
            return negocio

        async def chat(*_a):
            self.llamadas.append("chat")
            return en_chat

        async def resolver(_c):
            self.llamadas.append("resolver")
            return referidor

        async def guardar(*_a):
            self.llamadas.append("guardar")
            return atribucion.REGISTRADO

        monkeypatch.setattr(atribucion, "es_vendedor", es_vendedor)
        monkeypatch.setattr(atribucion.programa, "leer", leer)
        monkeypatch.setattr(atribucion, "hit", hit)
        monkeypatch.setattr(atribucion, "record", record)
        monkeypatch.setattr(atribucion, "_ya_tiene_negocio", negocio_)
        monkeypatch.setattr(atribucion, "_aparece_en_el_chat", chat)
        monkeypatch.setattr(atribucion, "_referidor_de", resolver)
        monkeypatch.setattr(atribucion, "_guardar", guardar)


async def _llamar(codigo=CODIGO, cliente=CLIENTE, chat=CHAT):
    return await atribucion.registrar_atribucion(vendedor=VENDEDOR, customer_id=cliente, conversation_id=chat, codigo=codigo)


async def test_camino_feliz_y_orden_de_las_puertas(monkeypatch) -> None:
    f = _Fake(monkeypatch)
    assert await _llamar("k7m3-pq2x") == "registrado"
    assert f.llamadas == [
        "es_vendedor", "programa", "hit:0", "negocio", "chat", "resolver", "hit:1", "guardar", "record"
    ]


async def test_no_vendedor_o_programa_apagado_no_tocan_nada_mas(monkeypatch) -> None:
    f = _Fake(monkeypatch, vendedor=False)
    assert await _llamar() == "no_disponible"
    assert f.llamadas == ["es_vendedor"]
    f = _Fake(monkeypatch, activo=False)
    assert await _llamar() == "no_disponible"
    assert f.llamadas == ["es_vendedor", "programa"]


async def test_limite_corta_antes_de_leer_el_chat_o_resolver(monkeypatch) -> None:
    f = _Fake(monkeypatch, limite=True)
    assert await _llamar() == "limite"
    assert f.llamadas == ["es_vendedor", "programa", "hit:0"]
    assert (f.bucket.limit, f.bucket.window_s) == (5, 3600)


async def test_un_codigo_mal_formado_cuenta_como_intento_pero_no_toca_el_chat(monkeypatch) -> None:
    f = _Fake(monkeypatch)
    for malo in ("corto", "K7M3PQ2O", "K7M3PQ21", None, "K7M3PQ2XX"):
        f.llamadas.clear()
        assert await _llamar(malo) == "invalido"
        assert f.llamadas == ["es_vendedor", "programa", "hit:0"]


async def test_ya_tiene_negocio_responde_igual_exista_o_no_el_codigo(monkeypatch) -> None:
    f = _Fake(monkeypatch, negocio=True, en_chat=False)
    assert await _llamar() == "no_disponible"
    assert "chat" not in f.llamadas and "resolver" not in f.llamadas


async def test_sin_el_codigo_en_el_chat_o_sin_referidor_es_invalido(monkeypatch) -> None:
    f = _Fake(monkeypatch, en_chat=False)
    assert await _llamar() == "invalido"
    assert "resolver" not in f.llamadas and "guardar" not in f.llamadas
    f = _Fake(monkeypatch)

    async def sin(_c):
        return None

    monkeypatch.setattr(atribucion, "_referidor_de", sin)
    assert await _llamar() == "invalido"
    f = _Fake(monkeypatch, referidor=VENDEDOR)  # el propio vendedor
    assert await _llamar() == "invalido"
    assert "guardar" not in f.llamadas


async def test_sin_cliente_o_conversacion_es_invalido(monkeypatch) -> None:
    f = _Fake(monkeypatch)
    assert await _llamar(cliente=None) == "invalido"
    assert await _llamar(chat=None) == "invalido"
    assert f.llamadas == []


async def test_los_resultados_son_los_cinco_del_contrato() -> None:
    assert atribucion.RESULTADOS == {"registrado", "ya_registrado", "invalido", "no_disponible", "limite"}


# ------------------------------------------------------------------------------------------------ la tool
def _ctx() -> SimpleNamespace:
    return SimpleNamespace(customer_id=CLIENTE, conversation_id=CHAT, idempotency_key="k", channel="whatsapp")


async def test_la_tool_toma_cliente_y_conversacion_del_contexto_no_de_los_argumentos(monkeypatch) -> None:
    recibido = {}

    async def registrar(**kw):
        recibido.update(kw)
        return "registrado"

    monkeypatch.setattr(tool_mod.atribucion, "registrar_atribucion", registrar)
    monkeypatch.setattr(tool_mod, "get_current_tenant_id", lambda: VENDEDOR)
    otro = str(uuid.uuid4())
    resultado = await tool_mod.ReferidosSkill().registrar(
        {"codigo": CODIGO, "customer_id": otro, "conversation_id": otro, "tenant_id": otro}, _ctx()
    )
    assert resultado == {"resultado": "registrado"}
    assert recibido == {"vendedor": VENDEDOR, "customer_id": CLIENTE, "conversation_id": CHAT, "codigo": CODIGO}


async def test_la_tool_sin_negocio_en_contexto_no_registra(monkeypatch) -> None:
    monkeypatch.setattr(tool_mod, "get_current_tenant_id", lambda: None)
    assert await tool_mod.ReferidosSkill().registrar({"codigo": CODIGO}, _ctx()) == {"resultado": "no_disponible"}


async def test_la_tool_solo_se_ofrece_en_un_vendedor(monkeypatch) -> None:
    visto = []

    async def es_vendedor(t):
        visto.append(t)
        return t == VENDEDOR

    monkeypatch.setattr(tool_mod, "es_vendedor", es_vendedor)
    monkeypatch.setattr(tool_mod, "get_current_tenant_id", lambda: VENDEDOR)
    assert await tool_mod._solo_en_el_vendedor(set()) is True
    monkeypatch.setattr(tool_mod, "get_current_tenant_id", lambda: uuid.uuid4())
    assert await tool_mod._solo_en_el_vendedor(set()) is False
    monkeypatch.setattr(tool_mod, "get_current_tenant_id", lambda: None)
    assert await tool_mod._solo_en_el_vendedor(set()) is False


def test_declaracion_de_la_tool() -> None:
    (tool,) = tool_mod.ReferidosSkill().get_tools()
    assert tool.name == TOOL_REGISTRAR_CODIGO
    assert tool.parameters["required"] == ["codigo"] and set(tool.parameters["properties"]) == {"codigo"}
    assert tool.side_effects is True and tool.simular is not None and tool.connection_predicate is not None
    assert tool.side_effect == "write"


async def test_el_playground_no_escribe(monkeypatch) -> None:
    async def explota(**_kw):
        raise AssertionError("el simulador no puede registrar")

    monkeypatch.setattr(tool_mod.atribucion, "registrar_atribucion", explota)
    assert await tool_mod.simular_registrar({"codigo": CODIGO}, _ctx()) == {"resultado": "no_disponible", "simulado": True}


# ---------------------------------------------------------------------------- exclusiones del binding automático
def test_las_acciones_de_referidos() -> None:
    assert ACCIONES_REFERIDOS == {"registrar_codigo_de_referido"}
    assert es_de_referidos("registrar_codigo_de_referido") and not es_de_referidos("sub_consultar")


def test_ninguna_plantilla_enlaza_sola_la_tool_de_referidos() -> None:
    from core.presets import load_plantilla
    from core.presets.agentes import herramienta_propia

    catalogo = {TOOL_REGISTRAR_CODIGO: SimpleNamespace(owner="pack_subscriptions")}
    plantillas = [load_plantilla(k) for k in ("ventas", "agenda", "cobranza", "suscripciones")]
    assert plantillas
    for plantilla in plantillas:
        assert herramienta_propia(
            plantilla, TOOL_REGISTRAR_CODIGO, catalogo, habilitados={"pack_subscriptions"}
        ) is False


def test_el_panel_solo_muestra_la_accion_con_binding() -> None:
    from core.agents import habilidades_del_agente as h

    tool = SimpleNamespace(name=TOOL_REGISTRAR_CODIGO, plugin_id="pack_subscriptions")
    original = h.mcp_host.get_tools
    h.mcp_host.get_tools = lambda: [tool]  # type: ignore[method-assign]
    try:
        assert h.acciones({"tools": []}, {"pack_subscriptions"}) == []
        (accion,) = h.acciones({"tools": [{"tool": TOOL_REGISTRAR_CODIGO, "enabled": True}]}, {"pack_subscriptions"})
        assert (accion.tool, accion.en_el_agente, accion.enabled) == (TOOL_REGISTRAR_CODIGO, True, True)
    finally:
        h.mcp_host.get_tools = original  # type: ignore[method-assign]


async def test_la_tool_en_el_canal_test_no_registra(monkeypatch) -> None:
    async def explota(**_kw):
        raise AssertionError("el canal test no escribe")

    monkeypatch.setattr(tool_mod.atribucion, "registrar_atribucion", explota)
    monkeypatch.setattr(tool_mod, "get_current_tenant_id", lambda: VENDEDOR)
    ctx = _ctx()
    ctx.channel = "test"
    assert await tool_mod.ReferidosSkill().registrar({"codigo": CODIGO}, ctx) == {"resultado": "no_disponible"}


# ---------------------------------------------------------------------------- registro en el host (grabación de journeys 12-15)
def test_activar_el_pack_registra_la_tool_de_referidos() -> None:
    """`declared_skills` solo alimenta el catálogo: sin `register_skill` la tool no existía al ejecutar y el loop
    respondía «no está disponible para este tenant» aunque el binding del agente la concediera."""
    from pack_subscriptions.module import SubscriptionsModule

    from core.mcp.host import MCPHost

    host = MCPHost()
    host.begin_activation("pack_subscriptions")
    SubscriptionsModule().on_activate(host)
    tool = host.get_tool(TOOL_REGISTRAR_CODIGO)
    assert tool is not None and tool.plugin_id == "pack_subscriptions"


def test_la_descripcion_de_la_tool_lleva_la_regla_de_conducta() -> None:
    """La regla llega al turno por la tool (solo la ven los agentes con el binding), no por el playbook que se carga
    bajo demanda ni por el procedimiento que comparten todos los negocios con el pack."""
    (tool,) = tool_mod.ReferidosSkill().get_tools()
    d = tool.description
    for fragmento in ("primer mensaje", "¿alguien te recomendó?", "UNA sola vez", "Nunca inventes", "no condiciones la venta",
                      "no pude registrarlo", "nunca digas quién lo recomendó"):
        assert fragmento in d, fragmento


def test_contratar_plan_ofrece_la_tool_solo_antes_de_confirmar() -> None:
    """Con una tarea en foco el motor ofrece solo las acciones de la etapa: sin esto el modelo no podía registrar el
    código ni preguntar «¿alguien te recomendó?» dentro de `contratar_plan`. Después del resumen ya no: `atribucion`
    rechaza a un cliente con un alta en curso."""
    import json
    from pathlib import Path

    import pack_subscriptions

    ruta = Path(pack_subscriptions.__file__).parent.parent / "procedures" / "contratar_plan.json"
    etapas = {e["id"]: e["actions"] for e in json.loads(ruta.read_text(encoding="utf-8"))["stages"]}
    con_tool = {i for i, acciones in etapas.items() if TOOL_REGISTRAR_CODIGO in acciones}
    assert con_tool == {"elegir_plan", "cotizar", "datos"}
