"""HU-AOS-07 · procedimientos de comercio: archivos del pack, linter, ligadura de argumentos,
invalidación al cambiar un dato y lo que NO cambia con las banderas apagadas (unitarios).

Lo que corre contra el loop real y la base (Gherkin) está en
`tests/integration/test_procedimientos_de_comercio.py`.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from agentcore_contracts import Procedure

from core.kernel.procedures import de_pack, motor, textos
from core.kernel.state import Evento, Proyeccion

T0 = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)


def _procs() -> dict[str, Procedure]:
    return {p.id: p for p in de_pack.cargar("pack_commerce")}


def _plan() -> Procedure:
    """`contratar_plan` de commerce se retiró (SPEC-43, HU-COM-17): su última versión (1.3.0) queda como
    fixture para que estas pruebas del motor (ligadura de argumentos, invalidación al cambiar un dato,
    congelamiento tras un efecto de riesgo alto, cierre por pago) sigan ejerciendo un procedimiento de
    ventas con cotización. Ya no lo publica el pack."""
    ruta = Path(__file__).parent / "fixtures" / "procedures_congeladas" / "contratar_plan_comercio.json"
    return Procedure.model_validate(json.loads(ruta.read_text(encoding="utf-8")))


def _pedido() -> Procedure:
    return _procs()["pack_commerce.tomar_pedido"]


def _pedido_con_la_direccion_aparte() -> Procedure:
    """`tomar_pedido` 1.4.0: lo llevan congelado los agentes publicados antes de 1.5.0."""
    ruta = Path(__file__).parent / "fixtures" / "procedures_congeladas" / "tomar_pedido_1_4_0.json"
    return Procedure.model_validate(json.loads(ruta.read_text(encoding="utf-8")))


def _dato(valor: Any, seq: int, *, fuente: str = "llm", confirmado: bool = False) -> dict[str, Any]:
    return {"value": valor, "source": fuente, "seq": seq, "confirmed": confirmado, "data_class": "public"}


def _tarea(stage: str, slots: dict[str, Any], proc_id: str = "pack_commerce.contratar_plan") -> Proyeccion:
    return Proyeccion(
        procedure_id=proc_id, procedure_version="1.0.0", status="active", stage=stage, stack_position=0,
        last_seq=max([1, *(int(m["seq"]) for m in slots.values())]), created_at=T0, updated_at=T0, slots=slots,
    )


# ---------------------------------------------------------------- archivos, linter y manifiesto


def test_el_pack_publica_un_procedimiento_valido_contra_el_binario() -> None:
    from core.kernel.procedures import catalogo_de_acciones, revisar
    from core.plugin_manager import plugin_manager

    catalogo = catalogo_de_acciones(plugin_manager.scan())
    crudos = de_pack.crudos("pack_commerce")
    # contratar_plan es de Suscripciones; pago_en_linea es del dominio Formas de pago (HU-COM-23).
    assert [c["id"] for c in crudos] == [
        "pack_commerce.comprobar_transferencia", "pack_commerce.pago_en_linea", "pack_commerce.tomar_pedido"
    ]
    for crudo in crudos:
        assert revisar(crudo, catalogo) == [], crudo["id"]
    assert set(_procs()) == {c["id"] for c in crudos}


def test_el_manifiesto_congela_los_procedimientos_que_se_registran() -> None:
    from core.plugin_manager import plugin_manager
    from core.releases.packs import manifiesto_de_pack

    modulos = {m.id: m for m in plugin_manager.scan()}
    comercio = manifiesto_de_pack(modulos["pack_commerce"])
    assert comercio.version == "4.27.0"  # 4.27: el asistente arma el carrito en la tienda y crear la tienda con IA; 4.26: la dirección se confirma en el resumen; 4.25: avisa si la forma de pago pedida no está activa; 4.24: dirección completa para el domicilio; 4.22: pago manual con método; 4.21: vista previa de la tienda; 4.20: transferencia por WhatsApp; 4.19: comprobantes sin leer y cuánto falta; 4.18.1: la ciudad dentro de la dirección; 4.18: factura en la página del pedido; 4.17: pago en línea y estado del pedido en la tienda; 4.16: carrito y pedido público de la tienda (HU-TDA-07); 4.15: versiones livianas de la foto del producto (HU-CRM-30); 4.14.1: «al cerrar el pedido» no es una afirmación; 4.14: `tomar_pedido` pide los datos del cliente antes del resumen; 4.13.1: resumen de la cotización simulada; 4.13: declara qué superpoderes activa el servidor solo; 4.12: `consultar_inventario` se ofrece sin foco; 4.11: se retiran el shim `payment-forms` y los campos viejos de pago de la config (HU-PAG-08); 4.10: el tipo declara `pack_invoicing` como transversal (HU-FAC-01); 4.9: formas de pago y cuentas desde los tipos del negocio (ADR-0220); 4.8: foto del pedido en order.paid y order.delivered (HU-FAC-06); 4.7: transversales declaradas en el tipo (HU-AOS-94); 4.6: tipo de agente y efecto de cada acción (HU-AOS-92); 4.5: ventas.md remite a Captar leads (HU-AOS-70); 4.4: intake al core (ADR-0193 §5); 4.3: pago_en_linea sin mensualidad; 4.1–4.2: segundo comprobante (SPEC-48); 4.0.0: leads al core (ADR-0193)
    assert comercio.manifest["provides"]["procedures"] == de_pack.crudos("pack_commerce")
    assert manifiesto_de_pack(modulos["pack_payments"]).manifest["provides"]["procedures"] == []


def test_en_confirmar_ninguna_accion_cambia_el_total_sin_cambiar_el_id() -> None:
    """La confirmación se ata a los args (`quote_id`), no al total: en `confirmar` no puede haber
    una acción que mute la cotización vigente (`aplicar_promocion`)."""
    for proc in _procs().values():
        if proc.id != "pack_commerce.tomar_pedido":
            continue  # pago_en_linea y comprobar_transferencia cobran un pedido que ya existe
        confirmar = motor.etapa(proc, "confirmar")
        assert confirmar is not None and confirmar.confirmation == "interactive_button"
        assert "aplicar_promocion" not in confirmar.actions


def test_los_textos_nuevos_del_motor_estan_en_su_playbook() -> None:
    textos.mensajes.cache_clear()
    assert "{dato}" not in textos.mensaje("argumento_ligado", dato="quote_id")
    assert "quote_id" in textos.mensaje("argumento_ligado", dato="quote_id")
    assert "email" in textos.mensaje("dato_bloqueado", dato="email")


# ---------------------------------------------------------------- banderas apagadas


def test_commerce_ya_no_tiene_las_acciones_de_plan() -> None:
    """HU-COM-17: `informar_plan` y `cotizar_plan` se retiraron de Comercio (los planes son de
    Suscripciones): ni son tools del pack ni las nombra su flujo."""
    from pack_commerce.skills import CatalogSkill, OrderSkill

    from core.agents.flow import load_pack_flows

    tools = {t.name for skill in (CatalogSkill(), OrderSkill()) for t in skill.get_tools()}
    assert not tools & {"informar_plan", "cotizar_plan"}
    secciones = load_pack_flows(["pack_commerce"])
    assert not {t for s in secciones for t in s.tools} & {"informar_plan", "cotizar_plan"}


# ---------------------------------------------------------------- ligadura de argumentos

_ESQUEMA_PEDIDO = {
    "type": "object",
    "properties": {
        "quote_id": {"type": "string"},
        "payment_method": {"type": "string"},
        "customer_data": {
            "type": "object",
            "properties": {"email": {"type": "string"}, "phone": {"type": "string"}, "full_name": {"type": "string"}},
        },
    },
    "required": ["quote_id", "payment_method", "customer_data"],
}


def test_completa_lo_obligatorio_y_canoniza_lo_igual() -> None:
    tarea = _tarea("pagar", {
        "quote_id": _dato("q-1", 5, fuente="action:cotizar_plan"),
        "email": _dato("ana@example.com", 7),
        "payment_method": _dato("transferencia", 8),
    })
    lig = motor.ligar_argumentos(_plan(), tarea, _ESQUEMA_PEDIDO, {
        "payment_method": "transferencia", "customer_data": {"email": "ANA@Example.com ", "full_name": "Ana"},
    })
    assert lig.distintos == ()
    assert lig.args == {
        "quote_id": "q-1", "payment_method": "transferencia",
        "customer_data": {"email": "ana@example.com", "full_name": "Ana"},
    }


def test_un_valor_distinto_queda_para_el_resolver_o_se_niega() -> None:
    tarea = _tarea("confirmar", {"quote_id": _dato("q-nueva", 9, fuente="action:cotizar_plan")})
    lig = motor.ligar_argumentos(_plan(), tarea, {"properties": {"quote_id": {}}, "required": ["quote_id"]},
                                 {"quote_id": "q-vieja"})
    assert lig.distintos == (motor.Distinto("quote_id", None, "q-vieja"),)
    anidado = motor.ligar_argumentos(_plan(), _tarea("pagar", {"email": _dato("a@b.co", 3)}), _ESQUEMA_PEDIDO,
                                     {"customer_data": {"email": "otro@b.co"}})
    assert anidado.distintos == (motor.Distinto("email", "customer_data", "otro@b.co"),)


def test_no_completa_argumentos_opcionales_ni_toca_lo_que_no_es_dato() -> None:
    """`informar_plan(sku | variant_id)` son alternativas: completar `variant_id` cambiaría la consulta."""
    tarea = _tarea("cotizar", {"variant_id": _dato("v-premium", 3)})
    esquema = {"properties": {"sku": {"type": "string"}, "variant_id": {"type": "string"}}}
    lig = motor.ligar_argumentos(_plan(), tarea, esquema, {"sku": "PLAN-BASIC"})
    assert lig.args == {"sku": "PLAN-BASIC"} and lig.distintos == ()
    # Sin valor en la tarea no hay ligadura.
    vacia = motor.ligar_argumentos(_plan(), _tarea("cotizar", {}), _ESQUEMA_PEDIDO, {"quote_id": "q"})
    assert vacia.args == {"quote_id": "q"}


def test_crea_el_objeto_obligatorio_si_hay_datos_que_ponerle() -> None:
    tarea = _tarea("pagar", {"email": _dato("a@b.co", 3)})
    lig = motor.ligar_argumentos(_plan(), tarea, _ESQUEMA_PEDIDO, {"quote_id": "q"})
    assert lig.args["customer_data"] == {"email": "a@b.co"}


def test_ligadura_de_la_direccion_confirmada_del_pedido() -> None:
    tarea = _tarea("pagar", {"address": _dato("Calle 1 # 2-3", 4, confirmado=True)},
                   "pack_commerce.tomar_pedido")
    esquema = {"properties": {"customer_data": {"type": "object", "properties": {"address": {}}}},
               "required": ["customer_data"]}
    assert motor.ligar_argumentos(_pedido(), tarea, esquema, {"customer_data": {}}).args == {
        "customer_data": {"address": "Calle 1 # 2-3"}
    }
    assert motor.ligar_argumentos(_pedido(), tarea, esquema, {"customer_data": {"address": "Otra 9"}}).distintos


# ---------------------------------------------------------------- cambio de opinión


def _en_confirmar() -> Proyeccion:
    return _tarea("confirmar", {
        "variant_id": _dato("v-premium-m", 3),
        "quote_id": _dato("q-1", 5, fuente="action:cotizar_plan"),
        "requiere_pago": _dato(True, 6, fuente="action:cotizar_plan"),
        "pide_email": _dato(True, 7, fuente="action:cotizar_plan"),
        "email": _dato("a@b.co", 9, confirmado=True),
        "payment_method": _dato("transferencia", 10),
    })


def test_cambiar_el_plan_invalida_la_cotizacion_y_vuelve_a_cotizar() -> None:
    tarea = _en_confirmar()
    viejos = motor.dependientes(tarea, 3, frozenset({"variant_id"}))
    assert sorted(viejos) == ["pide_email", "quote_id", "requiere_pago"]
    sin = {k: v for k, v in tarea.slots.items() if k not in viejos}
    destino = motor.etapa_de_retroceso(_plan(), _tarea("confirmar", sin))
    assert destino is not None and destino.id == "cotizar"


def test_un_dato_que_no_rompe_etapas_anteriores_no_retrocede() -> None:
    assert motor.etapa_de_retroceso(_plan(), _en_confirmar()) is None


def test_la_direccion_sin_confirmar_devuelve_a_la_entrega() -> None:
    tarea = _tarea("confirmar", {
        "quote_id": _dato("q", 2, fuente="action:generar_cotizacion"),
        "delivery_method": _dato("domicilio", 3), "payment_method": _dato("transferencia", 4),
        "address": _dato("Otra 9", 8),
    }, "pack_commerce.tomar_pedido")
    destino = motor.etapa_de_retroceso(_pedido_con_la_direccion_aparte(), tarea)
    assert destino is not None and destino.id == "entrega"
    # Desde 1.5.0 la dirección no se confirma aparte: la muestra el resumen.
    assert motor.etapa_de_retroceso(_pedido(), tarea) is None


def test_cambiar_un_dato_tras_el_resumen_devuelve_a_confirmar() -> None:
    tarea = _tarea("pagar", {
        "quote_id": _dato("q", 2, fuente="action:generar_cotizacion"),
        "delivery_method": _dato("domicilio", 3), "payment_method": _dato("transferencia", 4),
        "address": _dato("Otra 9", 9), "resumen_confirmado": _dato("confirmado", 7, fuente="action:confirmar_cotizacion"),
    }, "pack_commerce.tomar_pedido")
    assert motor.etapa_de_retroceso(_pedido(), tarea) is None
    assert motor.dependientes(tarea, 5, frozenset({"address"})) == ["resumen_confirmado"]
    # Guardar lo mismo no lo hace posterior al «sí»; otro valor, o un dato que se guardó después, sí se escribe.
    assert motor.repite_lo_confirmado(_pedido(), tarea, "payment_method", "transferencia")
    assert not motor.repite_lo_confirmado(_pedido(), tarea, "payment_method", "pago_en_linea")
    assert not motor.repite_lo_confirmado(_pedido(), tarea, "address", "Otra 9")
    sin = {k: v for k, v in tarea.slots.items() if k != "resumen_confirmado"}
    destino = motor.etapa_de_retroceso(_pedido(), _tarea("pagar", sin, "pack_commerce.tomar_pedido"))
    assert destino is not None and destino.id == "confirmar"


def test_tras_el_efecto_de_riesgo_alto_los_datos_se_congelan() -> None:
    def ev(seq: int, tipo: str, **data: Any) -> Evento:
        return Evento(seq=seq, type=tipo, data=data, actor="kernel", created_at=T0)

    entrar = [ev(1, "started", stage="elegir_plan"), ev(2, "stage_entered", from_stage="confirmar", to_stage="pagar")]
    hecho = [*entrar, ev(3, "action_succeeded", action="crear_pedido")]
    fallo = [*entrar, ev(3, "action_failed", action="crear_pedido")]
    assert motor.datos_congelados(_plan(), hecho)
    assert not motor.datos_congelados(_plan(), fallo)  # antes del efecto se puede cambiar el método de pago
    # Una acción exitosa en una etapa de riesgo bajo no congela nada.
    en_confirmar = [ev(1, "started", stage="confirmar"), ev(2, "action_succeeded", action="confirmar_cotizacion")]
    assert not motor.datos_congelados(_plan(), en_confirmar)
    # HU-AOS-07: sigue congelado en la espera del pago (etapa de riesgo bajo que viene después).
    esperando = [*hecho, ev(4, "stage_entered", from_stage="pagar", to_stage="esperar_pago")]
    assert motor.datos_congelados(_plan(), esperando)


# ---------------------------------------------------------------- punto de extensión del resumen


def test_register_resumen_solo_para_una_tool_del_mismo_plugin() -> None:
    from core.mcp.host import MCPHost
    from core.mcp.types import BaseSkill, MCPTool
    from core.shared.exceptions import PluginError

    async def handler(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        return {}

    async def resumen(args: dict[str, Any], ctx: Any) -> None:
        return None

    class _Skill(BaseSkill):
        name = "s_resumen"

        def get_tools(self) -> list[MCPTool]:
            return [MCPTool(name="accion_r", description="x", parameters={}, handler=handler)]

    host = MCPHost()
    host.begin_activation("pack_a")
    host.register_skill(_Skill())
    host.register_resumen("accion_r", resumen)
    with pytest.raises(PluginError):
        host.register_resumen("accion_r", resumen)  # una por acción
    host.end_activation()
    host.begin_activation("pack_b")
    with pytest.raises(PluginError):
        host.register_resumen("accion_r", resumen)  # tool de otro plugin
    host.end_activation()
    assert host.get_resumen("accion_r") == (resumen, "pack_a")
    host.remove_plugin("pack_a")
    assert host.get_resumen("accion_r") is None


# ---------------------------------------------------------------- revisión de seguridad


def test_un_id_del_servidor_que_la_tarea_aun_no_tiene_no_lo_pone_el_modelo() -> None:
    """En `pagar`, antes de `crear_pedido`, `confirmar_pago_pedido(order_id=<pedido anterior>)`
    emitiría el link de otra compra: el valor del modelo se niega."""
    tarea = _tarea("pagar", {"quote_id": _dato("q-1", 5, fuente="action:cotizar_plan")})
    esquema = {"properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}
    lig = motor.ligar_argumentos(_plan(), tarea, esquema, {"order_id": "pedido-viejo"})
    assert lig.distintos == (motor.Distinto("order_id", None, "pedido-viejo"),)
    # Un dato que escribe el cliente (sin `setBy`) y aún no tiene valor no se ata.
    libre = motor.ligar_argumentos(_plan(), _tarea("datos", {}), {"properties": {"email": {}}}, {"email": "a@b.co"})
    assert libre.distintos == () and libre.args == {"email": "a@b.co"}


def test_un_cambio_de_etapa_vence_la_confirmacion_dada() -> None:
    def e(seq: int, tipo: str, **data: Any) -> Evento:
        return Evento(seq=seq, type=tipo, data=data, actor="kernel", created_at=T0)

    confirmado = e(10, "confirmed", target={"kind": "action", "name": "confirmar_cotizacion"}, args_hash="h")
    assert motor.accion_confirmada([confirmado], "confirmar_cotizacion", "h")
    ida_y_vuelta = [
        confirmado,
        e(11, "stage_entered", from_stage="confirmar", to_stage="entrega"),
        e(12, "stage_entered", from_stage="entrega", to_stage="confirmar"),
    ]
    assert not motor.accion_confirmada(ida_y_vuelta, "confirmar_cotizacion", "h")


def test_la_huella_del_resumen_cambia_con_el_total() -> None:
    from core.mcp.types import DatoDeResumen

    antes = [DatoDeResumen("total", 600000, es_monto=True), DatoDeResumen("plan", "Plan Premium")]
    despues = [DatoDeResumen("total", 540000, es_monto=True), DatoDeResumen("plan", "Plan Premium")]
    assert motor.huella_de_resumen(antes) == motor.huella_de_resumen(list(antes))
    assert motor.huella_de_resumen(antes) != motor.huella_de_resumen(despues)
    pedida = Evento(seq=3, type="confirmation_requested", actor="kernel", created_at=T0,
                    data={"target": {"kind": "action", "name": "confirmar_cotizacion"}, "args_hash": "h",
                          "resumen": motor.huella_de_resumen(antes)})
    assert motor.huella_pedida([pedida], "confirmar_cotizacion", "h") == motor.huella_de_resumen(antes)
    assert motor.huella_pedida([pedida], "confirmar_cotizacion", "otro") is None


# ---------------------------------------------------------------- cierre por pago (decisión del dueño 2026-10-11)


@pytest.mark.parametrize("proc", [_plan(), _procs()["pack_commerce.tomar_pedido"]], ids=["contratar_plan_fixture", "tomar_pedido"])
def test_se_completan_con_el_pago_y_esperan_en_su_ultima_etapa(proc: Procedure) -> None:
    assert proc.completion is not None and proc.completion.events == ["pack_commerce.order.paid"]
    ultima = proc.stages[-1]
    assert ultima.id == "esperar_pago" and ultima.risk == "low"
    assert set(ultima.actions) == {"verificar_pago_pedido", "confirmar_pago_pedido", "consultar_inventario"}
    pago = proc.slots["pago_confirmado"]
    assert pago.setBy == "action:verificar_pago_pedido" and pago.enum == ["confirmado"]  # un `false` no llena el dato
    assert pago.requiredWhen is not None and (pago.requiredWhen.slot, pago.requiredWhen.equals) == ("payment_method", "pago_en_linea")


def test_sin_pago_en_linea_la_espera_no_aplica_y_en_linea_espera_el_pago() -> None:
    proc, servidor = _plan(), "action:crear_pedido"
    esperar = motor.etapa(proc, "esperar_pago")
    assert esperar is not None
    base = {"order_id": _dato("o-1", 10, fuente=servidor)}
    transferencia = _tarea("esperar_pago", {**base, "payment_method": _dato("transferencia", 5)})
    assert motor.salida_cumplida(proc, esperar, transferencia, [])
    free = _tarea("esperar_pago", base)  # Free: sin método de pago
    assert motor.salida_cumplida(proc, esperar, free, [])
    en_linea = _tarea("esperar_pago", {**base, "payment_method": _dato("pago_en_linea", 5),
                                       "link": _dato("https://pagos.test/OC-1", 11, fuente="action:confirmar_pago_pedido")})
    assert not motor.salida_cumplida(proc, esperar, en_linea, [])
    pagado = _tarea("esperar_pago", {**en_linea.slots,
                                     "pago_confirmado": _dato("confirmado", 12, fuente="action:verificar_pago_pedido")})
    assert motor.salida_cumplida(proc, esperar, pagado, [])


def test_order_paid_correlaciona_por_el_pedido_que_fijo_crear_pedido() -> None:
    from core.shared.events import CLAVES_DE_CORRELACION, ON_ORDER_PAID

    claves = CLAVES_DE_CORRELACION[ON_ORDER_PAID]
    assert claves == ("order_id",)
    proc = _plan()
    tarea = _tarea("esperar_pago", {"order_id": _dato("o-1", 10, fuente="action:crear_pedido")})
    assert motor.correlaciona(proc, tarea, {"order_id": "o-1", "public_order_number": "OC-0001"}, claves)
    assert not motor.correlaciona(proc, tarea, {"order_id": "o-2", "public_order_number": "OC-0001"}, claves)
    # Un pedido que escribió el modelo nunca correlaciona.
    del_modelo = _tarea("esperar_pago", {"order_id": _dato("o-1", 10)})
    assert not motor.correlaciona(proc, del_modelo, {"order_id": "o-1"}, claves)


def test_verificar_pago_pedido_solo_existe_con_el_motor_y_ningun_flujo_la_nombra() -> None:
    import json
    from pathlib import Path

    from pack_commerce.skills import OrderSkill

    tools = {t.name: t for t in OrderSkill().get_tools()}
    assert tools["verificar_pago_pedido"].connection_predicate is not None
    assert tools["verificar_pago_pedido"].parameters["required"] == ["order_id"]
    raiz = Path(__file__).resolve().parents[1]
    for flujo in [raiz / "core" / "flow.json", *sorted((raiz / "packages").glob("pack-*/flow.json"))]:
        assert "verificar_pago_pedido" not in json.dumps(json.loads(flujo.read_text(encoding="utf-8"))), flujo
