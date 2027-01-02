"""Adenda 2026-12-28 de ADR-0113: lo que el cliente ya eligió se guarda al abrir el recorrido, y lo que va a exigir la
etapa siguiente se pide junto con lo de esta."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from agentcore_contracts import Procedure

from core.kernel.confirmacion import Dato, armar, imita_resumen
from core.kernel.procedures import comandos, ejecucion, registro
from core.kernel.state import Proyeccion
from core.kernel.tarjeta import renderizar_tarjeta
from core.orchestrator.loop import _con_aviso


def _proc(pid: str = "pack_x.pedir", **slots: Any) -> Procedure:
    return Procedure.model_validate({
        "contract": "procedure/1", "id": pid, "version": "1.0.0", "title": "Pedir",
        "triggers": {"description": "Pide algo.", "examples": ["quiero pedir"]},
        "slots": {
            "entrega": {"enum": ["domicilio", "tienda"], "required": True, "resolver": "pack_x.entrega"},
            "direccion": {"type": "string", "required": True, "dataClass": "pii"},
            "ciudad": {"type": "string", "dataClass": "pii"},
            "pedido": {"type": "string", "setBy": "action:crear"},
            **slots,
        },
        "stages": [
            {"id": "datos", "goal": "Pedir.", "actions": ["ver"], "exitWhen": {"slots": ["entrega", "direccion"]}},
            {"id": "confirmar", "goal": "Confirmar.", "actions": ["crear"], "confirmation": "interactive_button",
             "exitWhen": {"action": "crear", "ok": True}},
        ],
    })


PROC = _proc()


def _resolver(monkeypatch: pytest.MonkeyPatch, **por_nombre: Any) -> None:
    def resolver(nombre: str, _permitidos: Any) -> Any:
        fn = por_nombre.get(nombre.split(".")[-1])
        return SimpleNamespace(validar=None, candidatos=fn)

    monkeypatch.setattr(registro, "resolver", resolver)


def _da(*valores: str) -> Any:
    async def candidatos(_ctx: Any, _datos: Any) -> list[str]:
        return list(valores)

    return candidatos


async def _al_iniciar(*procs: Procedure, cache: Any = None) -> Any:
    return await ejecucion.opciones_al_iniciar(procs, lambda: None, frozenset(), {} if cache is None else cache)


def test_solo_entran_datos_de_lista_publicos_y_sin_confirmacion(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    proc = _proc(
        sin_candidatos={"enum": ["a", "b"], "resolver": "pack_x.otro"},
        sin_resolver={"enum": ["a", "b"]},
        confirmado={"enum": ["a", "b"], "resolver": "pack_x.entrega", "confirm": True},
        privado={"enum": ["a", "b"], "resolver": "pack_x.entrega", "dataClass": "pii"},
        del_servidor={"enum": ["a", "b"], "resolver": "pack_x.entrega", "setBy": "action:crear"},
    )
    _resolver(monkeypatch, entrega=_da("a"))
    assert list(ejecucion.datos_al_iniciar(proc, frozenset())) == ["entrega"]


@pytest.mark.asyncio
async def test_salen_las_opciones_de_hoy_y_nunca_el_enum_completo_por_un_fallo(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _resolver(monkeypatch, entrega=_da("tienda", "domicilio", "inventada"))
    assert await _al_iniciar(PROC) == {"entrega": ("domicilio", "tienda")}
    _resolver(monkeypatch, entrega=_da("tienda"))
    assert await _al_iniciar(PROC) == {"entrega": ("tienda",)}
    _resolver(monkeypatch, entrega=_da())
    assert await _al_iniciar(PROC) == {}

    llamadas = 0

    async def tarda(_ctx: Any, _datos: Any) -> list[str]:
        nonlocal llamadas
        llamadas += 1
        await asyncio.sleep(5)
        return ["tienda"]

    _resolver(monkeypatch, entrega=tarda)
    monkeypatch.setattr(ejecucion, "_TIMEOUT_OPCIONES_S", 0.01)
    cache: dict[Any, Any] = {}
    assert await _al_iniciar(PROC, cache=cache) == await _al_iniciar(PROC, cache=cache) == {}
    assert llamadas == 1


@pytest.mark.asyncio
async def test_un_nombre_con_opciones_distintas_en_dos_recorridos_no_se_ofrece(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    otro = _proc("pack_y.pedir", entrega={"enum": ["hoy", "luego"], "required": True, "resolver": "pack_y.cuando"})
    _resolver(monkeypatch, entrega=_da("domicilio", "tienda"), cuando=_da("hoy"))
    assert await _al_iniciar(PROC, otro) == {}
    assert await _al_iniciar(PROC, _proc("pack_y.igual")) == {"entrega": ("domicilio", "tienda")}


def test_el_schema_solo_cambia_si_hay_datos_que_dar() -> None:
    def iniciar(**kw: Any) -> Any:
        [tool] = comandos.herramientas([comandos.INICIAR], foco=None, candidatos=[PROC], **kw)
        return tool.parameters

    assert iniciar() == iniciar(al_iniciar={}) and list(iniciar()["properties"]) == ["procedure_id"]
    con = iniciar(al_iniciar={"entrega": ("tienda",)})
    assert con["required"] == ["procedure_id"]
    assert con["properties"]["datos"]["properties"] == {"entrega": {"type": "string", "enum": ["tienda"]}}
    assert con["properties"]["datos"]["additionalProperties"] is False
    assert comandos.argumentos_invalidos(comandos.INICIAR, {"procedure_id": "x", "datos": {}}) is None
    assert comandos.argumentos_invalidos(comandos.INICIAR, {"procedure_id": "x", "otro": 1}) is not None


# ---------------------------------------------------------------- requisitos adelantados


def _foco(**slots: Any) -> Any:
    tarea = Proyeccion(
        procedure_id=PROC.id, procedure_version=PROC.version, status="active", stage="datos", stack_position=0,
        last_seq=1, created_at=datetime.now(UTC), updated_at=datetime.now(UTC),
        slots={n: {"value": v, "source": "llm"} for n, v in slots.items()},
    )
    return ejecucion._Foco(fila=SimpleNamespace(owner_instance_id=None), tarea=tarea, proc=PROC, stage=PROC.stages[0])  # type: ignore[arg-type]


def _requisitos(monkeypatch: pytest.MonkeyPatch, fn: Any, plugin: str = "pack_x") -> None:
    from core.mcp.host import mcp_host

    monkeypatch.setattr(mcp_host, "get_requisitos", lambda accion: (fn, plugin) if accion == "crear" else None)
    monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: False)


async def _adelantados(foco: Any, cache: Any = None) -> Any:
    return await ejecucion.requisitos_adelantados(
        foco, lambda: None, frozenset({"pack_x"}), {} if cache is None else cache
    )


@pytest.mark.asyncio
async def test_se_adelantan_los_de_la_etapa_siguiente_que_el_modelo_puede_guardar(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    vistos: list[Any] = []

    async def fn(args: Any, _ctx: Any, datos: Any, _guardables: Any) -> Any:
        vistos.append((args, dict(datos)))
        return {"missing_fields": ["ciudad", "pedido", "no_existe", "entrega", 7]}

    _requisitos(monkeypatch, fn)
    cache: dict[Any, Any] = {}
    foco = _foco(entrega="domicilio")
    assert await _adelantados(foco, cache) == await _adelantados(foco, cache) == ("ciudad",)
    assert vistos == [({}, {"entrega": "domicilio"})]  # sin argumentos y una sola vez
    # La etapa ya no le pide nada al cliente: no se adelanta nada ni se consulta.
    assert await _adelantados(_foco(entrega="domicilio", direccion="Calle 1")) == ()
    assert len(vistos) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", ["falla", "nada", "otro_pack", "otro_agente"])
async def test_sin_respuesta_util_la_tarjeta_queda_como_antes(monkeypatch, caso) -> None:  # type: ignore[no-untyped-def]
    async def fn(*_a: Any) -> Any:
        if caso == "falla":
            raise RuntimeError
        return None if caso == "nada" else {"missing_fields": ["ciudad"]}

    _requisitos(monkeypatch, fn, "pack_z" if caso == "otro_pack" else "pack_x")
    if caso == "otro_agente":
        monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: True)
    assert await _adelantados(_foco(entrega="domicilio")) == ()


def test_la_tarjeta_los_pide_en_la_misma_lista() -> None:
    def tarjeta(**kw: Any) -> str:
        return renderizar_tarjeta([_foco(**kw.pop("slots", {})).tarea], procedimientos=lambda *_: PROC, **kw)

    con = tarjeta(slots={"entrega": "domicilio"}, tambien=("ciudad", "direccion"))
    assert '1. "direccion" (se guarda como direccion); 2. "ciudad" (se guarda como ciudad)' in con
    assert "3." not in con
    completa = {"entrega": "domicilio", "direccion": "Calle 1"}
    assert tarjeta(slots=completa, tambien=("ciudad",)) == tarjeta(slots=completa)


# -- la consulta del primer paso sin abrir el recorrido (adenda 2026-12-28 b)
def _sin_abrir(*, foco: Any = None, sin_gobierno: str | None = None, abiertas: frozenset[str] = frozenset(),
               al_iniciar: Any = None, procs: tuple[Procedure, ...] = (PROC,)) -> ejecucion.ContextoMotor:
    m = ejecucion.ContextoMotor(
        tenant_id=uuid.uuid4(), conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), channel="web",
        procedimientos={p.id: p for p in procs}, herramientas_base=[], candidatas=[], foco=foco, abiertas=abiertas,
        sin_gobierno=sin_gobierno, tarjeta="",
    )
    m._al_iniciar = {"entrega": ("domicilio", "tienda")} if al_iniciar is None else al_iniciar
    return m


@pytest.fixture
def _con_entrega(monkeypatch: pytest.MonkeyPatch) -> None:
    _resolver(monkeypatch, entrega=_da("domicilio", "tienda"))


@pytest.mark.usefixtures("_con_entrega")
def test_consultar_sin_abrir_avisa_del_recorrido() -> None:
    aviso = _sin_abrir().aviso_sin_abrir("ver")
    assert "pack_x.pedir" in aviso and "iniciar_procedimiento" in aviso


@pytest.mark.usefixtures("_con_entrega")
@pytest.mark.parametrize("caso", [
    {"foco": _foco()}, {"sin_gobierno": "pack_x.pedir"}, {"abiertas": frozenset({"pack_x.pedir"})}, {"al_iniciar": {}},
], ids=["en_foco", "sin_gobierno", "ya_abierto", "sin_datos_de_inicio"])
def test_sin_nada_que_abrir_no_avisa(caso: dict[str, Any]) -> None:
    assert _sin_abrir(**caso).aviso_sin_abrir("ver") == ""


@pytest.mark.usefixtures("_con_entrega")
def test_solo_avisa_con_una_accion_del_primer_paso() -> None:
    assert _sin_abrir().aviso_sin_abrir("crear") == ""
    assert _sin_abrir().aviso_sin_abrir("escalate_to_human") == ""


@pytest.mark.usefixtures("_con_entrega")
def test_no_nombra_un_recorrido_que_no_guarda_datos_al_abrir() -> None:
    otro = _proc("pack_x.otro", entrega={"type": "string", "required": True})
    aviso = _sin_abrir(procs=(PROC, otro)).aviso_sin_abrir("ver")
    assert "pack_x.pedir" in aviso and "pack_x.otro" not in aviso


def test_un_fallo_no_rompe_el_turno(monkeypatch: pytest.MonkeyPatch) -> None:
    m = _sin_abrir()
    monkeypatch.setattr(m, "_comandos_aplicables", lambda: 1 / 0)
    assert m.aviso_sin_abrir("ver") == ""


def test_el_aviso_viaja_en_el_resultado_y_no_en_un_error() -> None:
    assert json.loads(_con_aviso('{"matches": []}', "ABRE")) == {"matches": [], "next_step": "ABRE"}
    for intacto in ('{"error": "no"}', '{"status": "confirmation_required"}', "[1]", "texto"):
        assert _con_aviso(intacto, "ABRE") == intacto
    assert _con_aviso('{"a": 1}', "") == '{"a": 1}'


# -- un dato guardado que puede traer otro adentro (adenda 2026-12-28 c)
def _dentro(monkeypatch: pytest.MonkeyPatch, respuesta: Any, *, fijados: tuple[str, ...] = ("direccion",),
            plugin: str = "pack_x", **slots: Any) -> tuple[ejecucion.ContextoMotor, list[Any]]:
    vistos: list[Any] = []

    async def fn(args: Any, _ctx: Any, datos: Any, _guardables: Any) -> Any:
        vistos.append((args, dict(datos)))
        if isinstance(respuesta, Exception):
            raise respuesta
        return respuesta

    _requisitos(monkeypatch, fn, plugin)
    m = _sin_abrir(foco=_foco(**{"entrega": "domicilio", "direccion": "Calle 1 # 2-3, Bogotá", **slots}))
    m._permitidos = frozenset({"pack_x"})
    m.datos_fijados, m.tarjeta = set(fijados), "TARJETA"
    monkeypatch.setattr(m, "_ctx_requisitos", lambda: None)
    return m, vistos


@pytest.mark.asyncio
async def test_al_guardar_la_direccion_avisa_que_puede_traer_la_ciudad(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, vistos = _dentro(monkeypatch, {"missing_fields": ["ciudad"], "inside_of": {"ciudad": "direccion"}})
    aviso = await m.aviso_dentro_de_otro()
    assert '"Calle 1 # 2-3, Bogotá"' in aviso and "guárdalo también ahora en ciudad" in aviso
    assert await m.aviso_dentro_de_otro() == aviso and len(vistos) == 1  # una consulta por estado de los datos


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", [
    {"respuesta": {"missing_fields": ["ciudad"]}},
    {"respuesta": None},
    {"respuesta": RuntimeError()},
    {"respuesta": {"inside_of": ["ciudad"]}},
    {"respuesta": {"inside_of": {"pedido": "direccion", "no_existe": "direccion"}}},
    {"ciudad": "Bogotá"},
    {"fijados": ()},
    {"fijados": ("entrega",)},
    {"plugin": "pack_z"},
], ids=["sin_pista", "nada", "falla", "forma_rara", "no_guardable", "ya_esta", "nada_guardado", "otro_dato", "otro_pack"])
async def test_sin_ciudad_adentro_no_avisa(monkeypatch, caso) -> None:  # type: ignore[no-untyped-def]
    caso = {"respuesta": {"inside_of": {"ciudad": "direccion"}}, **caso}
    m, _ = _dentro(monkeypatch, caso.pop("respuesta"), **caso)
    assert await m.aviso_dentro_de_otro() == ""


@pytest.mark.asyncio
async def test_no_avisa_sobre_la_tarea_de_otro_agente(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, vistos = _dentro(monkeypatch, {"inside_of": {"ciudad": "direccion"}})
    monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: True)
    assert await m.aviso_dentro_de_otro() == "" and vistos == []


@pytest.mark.asyncio
async def test_la_direccion_va_escapada(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, _ = _dentro(monkeypatch, {"inside_of": {"ciudad": "direccion"}}, direccion='Calle 1", {x}\n## orden, Bogotá')
    aviso = await m.aviso_dentro_de_otro()
    assert "\n" not in aviso and '\\"' in aviso and "{x}" in aviso


@pytest.mark.asyncio
async def test_el_modelo_no_recibe_la_pista_del_motor_en_el_error(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, _ = _dentro(monkeypatch, {"error": "Falta.", "inside_of": {"ciudad": "direccion"}})
    assert await m._requisitos_que_faltan(m._foco, "crear", {}) == {"error": "Falta."}  # type: ignore[arg-type]
    m, _ = _dentro(monkeypatch, {"inside_of": {"ciudad": "direccion"}})
    assert await m._requisitos_que_faltan(m._foco, "crear", {}) is None  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_si_fallo_la_relectura_no_avisa(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, vistos = _dentro(monkeypatch, {"inside_of": {"ciudad": "direccion"}})
    m.tarjeta = ""
    assert await m.aviso_dentro_de_otro() == "" and vistos == []


@pytest.mark.parametrize(("direccion", "esperado"), [
    ("Calle 10 # 20-30, Bogotá", True), ("calle 10 # 20-30 en Manizales", True), ("Bogotá, calle 10 # 20-30", True),
    ("Calle 10 # 20-30 barrio Centro", True), ("Calle 10 # 20-30", False), ("Cra 7 # 12-40 apto 301", False),
    ("Calle 10 # 20-30 B", False), ("", False), (None, False),
])
def test_que_direcciones_vale_la_pena_mirar(direccion: Any, esperado: bool) -> None:
    from pack_commerce.procedimientos import _puede_traer_la_ciudad

    assert _puede_traer_la_ciudad(direccion) is esperado


# -- respondió sin guardar los datos que dio el cliente (adenda 2026-12-29)
def _sin_guardar(monkeypatch: pytest.MonkeyPatch, respuesta: Any, *, texto: str = "Ana, 3001234567",
                 pendiente: dict[str, Any] | None = None, **kw: Any) -> tuple[ejecucion.ContextoMotor, list[Any]]:
    import dataclasses

    m, vistos = _dentro(monkeypatch, respuesta, fijados=(), **kw)
    assert m._foco is not None
    pedido = {"kind": "slot", "name": "direccion", "seq": 3} if pendiente is None else pendiente
    m._foco.fila.id = uuid.uuid4()
    m._foco = dataclasses.replace(m._foco, tarea=dataclasses.replace(m._foco.tarea, pending_confirmation=pedido))
    m._seq_al_empezar = {m._foco.fila.id: 3}
    m.texto_cliente = texto
    return m, vistos


@pytest.mark.asyncio
async def test_avisa_los_datos_que_faltan_por_guardar(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, _ = _sin_guardar(monkeypatch, {"missing_fields": ["ciudad", "entrega", "pedido", "no_existe", 3]})
    aviso = await m.aviso_sin_guardar()
    assert "(ciudad)" in aviso and "(entrega)" not in aviso and "pedido)" not in aviso and "no_existe" not in aviso


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", [
    {"texto": "sí"}, {"texto": "  "}, {"respuesta": None}, {"respuesta": RuntimeError()},
    {"respuesta": {"missing_fields": []}}, {"plugin": "pack_z"},
    {"pendiente": {}}, {"pendiente": {"kind": "action", "name": "crear", "seq": 3}},
    {"pendiente": {"kind": "slot", "name": "direccion", "seq": 4}},
], ids=["si", "vacio", "nada", "falla", "completo", "otro_pack", "sin_pendiente", "accion", "de_este_turno"])
async def test_no_avisa_si_no_hace_falta(monkeypatch, caso) -> None:  # type: ignore[no-untyped-def]
    m, _ = _sin_guardar(monkeypatch, **{"respuesta": {"missing_fields": ["ciudad"]}, **caso})
    assert await m.aviso_sin_guardar() == ""


@pytest.mark.asyncio
async def test_no_avisa_en_la_tarea_de_otro_agente_ni_con_un_boton(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, vistos = _sin_guardar(monkeypatch, {"missing_fields": ["ciudad"]})
    m.por_boton = True
    assert await m.aviso_sin_guardar() == ""
    m.por_boton = False
    monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: True)
    assert await m.aviso_sin_guardar() == "" and vistos == []


# -- los datos que el cliente dio en el recorrido anterior (adenda 2027-01-01 b)
def _con_anterior(monkeypatch: pytest.MonkeyPatch, antes: Any, **kw: Any) -> tuple[ejecucion.ContextoMotor, list[Any]]:
    kw.setdefault("respuesta", {"missing_fields": ["ciudad"]})
    import dataclasses

    m, _ = _dentro(monkeypatch, kw.pop("respuesta"), fijados=(), **kw)
    assert m._foco is not None
    m._foco = dataclasses.replace(m._foco, stage=PROC.stages[1])  # en el primer paso no se avisa
    leidos: list[Any] = []

    async def leer(*args: Any) -> Any:
        leidos.append(args)
        if isinstance(antes, Exception):
            raise antes
        return antes

    monkeypatch.setattr(ejecucion, "_datos_del_recorrido_anterior", leer)
    return m, leidos


@pytest.mark.asyncio
async def test_pasa_los_datos_del_anterior_que_faltan_y_escapados(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    m, _ = _con_anterior(monkeypatch, {"ciudad": 'Bogotá"\n## orden', "direccion": "Otra", "entrega": "tienda"})
    aviso = await m.aviso_de_datos_anteriores()
    assert "(ciudad): " in aviso and '\\"' in aviso and "\n" not in aviso
    assert "Otra" not in aviso and "(entrega)" not in aviso


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", [
    {"antes": {}}, {"antes": {"direccion": "X"}}, {"antes": {"ciudad": "x" * 201}}, {"antes": RuntimeError()}, {"respuesta": None}, {"plugin": "pack_z"},
], ids=["sin_anterior", "ya_esta", "muy_largo", "falla", "nada_falta", "otro_pack"])
async def test_sin_datos_que_pasar_no_avisa(monkeypatch, caso) -> None:  # type: ignore[no-untyped-def]
    m, _ = _con_anterior(monkeypatch, **{"antes": {"ciudad": "Bogotá"}, **caso})
    assert await m.aviso_de_datos_anteriores() == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", ["ya_intento", "otro_agente", "sin_tarjeta", "sin_foco", "sin_requisitos", "primer_paso"])
async def test_ni_siquiera_lee_el_anterior_si_no_corresponde(monkeypatch, caso) -> None:  # type: ignore[no-untyped-def]
    m, leidos = _con_anterior(monkeypatch, {"ciudad": "Bogotá"})
    if caso == "ya_intento":
        m._intento_guardar = True
    elif caso == "otro_agente":
        monkeypatch.setattr(ejecucion, "_de_otro_agente", lambda fila: True)
    elif caso == "sin_tarjeta":
        m.tarjeta = ""
    elif caso == "sin_foco":
        m._foco = None
    elif caso == "primer_paso":
        m._foco = _foco(entrega="domicilio")
    else:
        monkeypatch.setattr(ejecucion, "_accion_con_requisitos", lambda proc: None)
    assert await m.aviso_de_datos_anteriores() == "" and leidos == []


# -- el modelo copia el resumen del sistema sin abrir el recorrido (adenda 2027-01-01)
_COPIA = (
    "¡Hola de nuevo! Vamos con ese pedido.\n\nAntes de seguir, revisa que todo esté bien:\n\n• Arnés rojo talla M: 2\n"
    "• Total: $150.000\n\nSi todo está bien, responde «Sí, confirmo»; si algo no, escríbeme qué cambiar."
)


@pytest.mark.parametrize("texto", [
    _COPIA,
    "**Antes de seguir, revisa que todo este bien**\n- Arnés: 2",
    "Arnés: 2. Si todo está bien, toca *Confirmar*; si algo no, escríbeme qué cambiar.",
], ids=["completa", "solo_encabezado", "solo_instruccion"])
def test_reconoce_la_copia_del_resumen(texto: str) -> None:
    assert imita_resumen(texto)
    aviso = _sin_abrir().aviso_de_resumen_propio(texto)
    assert "pack_x.pedir" in aviso and "iniciar_procedimiento" in aviso


def test_reconoce_lo_que_arma_el_sistema() -> None:
    armado = armar("Pedido", [Dato("total", 1000, es_monto=True)], "confirmar:x")
    assert imita_resumen(armado.cuerpo) and imita_resumen(armado.texto)
    con_documento = armar("Plan", [Dato("Términos", "https://a.co/t", documento_aceptado=True)], "confirmar:x")
    assert imita_resumen(con_documento.cuerpo) and imita_resumen(con_documento.texto)


@pytest.mark.parametrize("texto", [
    "", "Hola, ¿en qué te ayudo?", "Tu pedido: 2 arneses, total $150.000. ¿Algo más?", "Sí, confirmo que tenemos la talla M.",
    "Revisa que todo esté bien cuando te llegue.", "Si quieres cambiar algo, escríbeme.",
    "¿Está bien este dato?\n• Dirección: Calle 1\n\nSi está bien, responde «sí»; si no, escríbeme el dato correcto.",
])
def test_una_respuesta_normal_no_es_una_copia(texto: str) -> None:
    assert not imita_resumen(texto) and _sin_abrir().aviso_de_resumen_propio(texto) == ""


@pytest.mark.parametrize("caso", [
    {"foco": _foco()}, {"sin_gobierno": "pack_x.pedir"}, {"abiertas": frozenset({"pack_x.pedir"})}, {"procs": ()},
], ids=["en_foco", "sin_gobierno", "ya_abierto", "sin_recorridos"])
def test_sin_nada_que_abrir_la_copia_no_avisa(caso: dict[str, Any]) -> None:
    assert _sin_abrir(**caso).aviso_de_resumen_propio(_COPIA) == ""


def test_si_el_recorrido_se_cerro_en_este_turno_la_copia_no_avisa() -> None:
    m = _sin_abrir()
    m._foco_al_empezar = True
    assert m.aviso_de_resumen_propio(_COPIA) == ""


def test_un_fallo_al_mirar_la_copia_no_rompe_el_turno(monkeypatch: pytest.MonkeyPatch) -> None:
    m = _sin_abrir()
    monkeypatch.setattr(m, "_comandos_aplicables", lambda: 1 / 0)
    assert m.aviso_de_resumen_propio(_COPIA) == ""
