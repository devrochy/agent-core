"""Superpoderes que el servidor activa solo: los de pago según el tipo de pago y `tomar_pedido` siempre."""

from __future__ import annotations

from types import SimpleNamespace

from core.agents.procedimientos_de_pago import declaraciones, derivar, rango_de

TRANSFERENCIA = "pack_commerce.comprobar_transferencia"
EN_LINEA = "pack_commerce.pago_en_linea"
PEDIDO = "pack_commerce.tomar_pedido"
POR_TIPO = {"transferencia": TRANSFERENCIA, "pago_en_linea": EN_LINEA}
VERSIONES = {TRANSFERENCIA: "1.2.0", EN_LINEA: "1.1.0", PEDIDO: "1.2.0"}


def _ids(contenido: dict) -> list[str]:
    return [r["id"] for r in contenido["procedures"]]


def _derivar(contenido: dict, tipos: set[str], **kw):  # type: ignore[no-untyped-def]
    args = {
        "versiones": VERSIONES,
        "permitidos": frozenset(VERSIONES),
        "por_tipo": POR_TIPO,
        "siempre": (PEDIDO,),
        **kw,
    }
    return derivar(contenido, tipos_ofrecidos=tipos, **args)


def test_el_rango_es_el_que_escribe_el_panel() -> None:
    assert rango_de("1.2.0") == "^1.0"
    assert rango_de("2.0.1") == "^2.0"


def test_agrega_el_poder_del_tipo_que_el_agente_ofrece() -> None:
    nuevo = _derivar({"procedures": []}, {"transferencia"})
    assert _ids(nuevo) == [TRANSFERENCIA, PEDIDO]
    assert nuevo["procedures"][0] == {"id": TRANSFERENCIA, "version": "^1.0"}


def test_quita_el_poder_si_el_agente_ya_no_ofrece_el_tipo() -> None:
    contenido = {
        "procedures": [{"id": EN_LINEA, "version": "^1.0"}, {"id": PEDIDO, "version": "^1.0"}]
    }
    assert _ids(_derivar(contenido, {"transferencia"})) == [PEDIDO, TRANSFERENCIA]


def test_conserva_las_frases_propias_de_lo_que_no_cambia() -> None:
    contenido = {
        "procedures": [
            {"id": PEDIDO, "version": "^1.0", "overrides": {"examples": ["me separas dos"]}}
        ]
    }
    nuevo = _derivar(contenido, set())
    assert nuevo["procedures"] == contenido["procedures"]


def test_tomar_pedido_vuelve_aunque_el_dueño_lo_haya_quitado() -> None:
    assert _ids(_derivar({"procedures": []}, set())) == [PEDIDO]


def test_ya_al_dia_no_cambia_nada() -> None:
    contenido = {
        "persona": {"x": 1},
        "procedures": [{"id": PEDIDO, "version": "^1.0"}, {"id": EN_LINEA, "version": "^1.0"}],
    }
    assert _derivar(contenido, {"pago_en_linea"}) == contenido


def test_no_toca_lo_que_la_habilidad_no_ofrece() -> None:
    contenido = {"procedures": [{"id": EN_LINEA, "version": "^1.0"}]}
    sin_pack = {k: v for k, v in VERSIONES.items() if k == "otra.cosa"}
    assert _derivar(contenido, set(), versiones=sin_pack) == contenido


def test_no_toca_lo_que_esta_fuera_del_enfoque_del_agente() -> None:
    contenido = {"procedures": [{"id": "pack_calendar.agendar", "version": "^1.0"}]}
    nuevo = _derivar(contenido, {"transferencia"}, permitidos={"pack_calendar.agendar"})
    assert _ids(nuevo) == ["pack_calendar.agendar"]


def test_las_declaraciones_se_leen_de_los_modulos() -> None:
    modulos = [
        SimpleNamespace(
            procedimientos_por_tipo_de_pago=POR_TIPO, procedimientos_siempre_activos=(PEDIDO,)
        ),
        SimpleNamespace(),
    ]
    assert declaraciones(modulos) == (POR_TIPO, (PEDIDO,))


def test_el_pack_de_comercio_declara_sus_poderes() -> None:
    from pack_commerce.module import CRMModule

    assert CRMModule.procedimientos_por_tipo_de_pago == POR_TIPO
    assert CRMModule.procedimientos_siempre_activos == (PEDIDO,)


async def test_el_editor_deriva_con_los_tipos_del_negocio_y_la_seleccion_del_agente(
    monkeypatch,
) -> None:  # type: ignore[no-untyped-def]
    """`derivar_superpoderes_de_pago` lee los tipos vivos y la selección, y aplica lo que declara el pack."""
    import uuid

    from core.agents import editor
    from core.payments import tipos_servicio
    from core.payments.tipos import Tipo

    def tipo(kind: str) -> Tipo:
        return Tipo(
            id=uuid.uuid4(), kind=kind, nombre=kind, enabled=True, position=0, instructions=""
        )

    vivos = [tipo("contra_entrega"), tipo("transferencia")]

    async def listar() -> list[Tipo]:
        return vivos

    async def seleccion_de(_agent_id: uuid.UUID) -> None:
        return None

    from pack_commerce.module import CRMModule

    from core.plugin_manager import plugin_manager

    monkeypatch.setattr(
        plugin_manager, "get", lambda pid: CRMModule if pid == "pack_commerce" else None
    )
    monkeypatch.setattr(plugin_manager, "list_modules", lambda: [CRMModule])
    monkeypatch.setattr(tipos_servicio, "listar", listar)
    monkeypatch.setattr(tipos_servicio, "seleccion_de", seleccion_de)
    agente = SimpleNamespace(id=uuid.uuid4(), key="ventas")
    habilitados = {"pack_commerce"}

    tenant_id = uuid.uuid4()
    monkeypatch.setattr(editor, "get_current_tenant_id", lambda: tenant_id)

    nuevo = await editor.derivar_superpoderes_de_pago(
        tenant_id, agente, {"procedures": []}, habilitados
    )

    assert set(_ids(nuevo)) == {TRANSFERENCIA, PEDIDO}


def test_un_especialista_a_medida_sin_enfoque_no_se_toca() -> None:
    contenido = {"procedures": [{"id": EN_LINEA, "version": "^1.0"}]}
    assert _derivar(contenido, {"transferencia"}, permitidos=None) == contenido


def test_los_errores_se_dan_con_el_indice_del_borrador_del_dueno() -> None:
    from core.agents.editor import _con_indices_del_borrador
    from core.kernel.procedures import Issue

    original = {
        "procedures": [{"id": PEDIDO}, {"id": EN_LINEA}, {"id": "pack_calendar.agendar_cita"}]
    }
    corregido = {"procedures": [{"id": PEDIDO}, {"id": "pack_calendar.agendar_cita"}]}
    issues = [Issue("fuera", "procedures[1].id", "x"), Issue("otro", "persona", "y")]
    assert [(i.path) for i in _con_indices_del_borrador(issues, original, corregido)] == [
        "procedures[2].id",
        "persona",
    ]
