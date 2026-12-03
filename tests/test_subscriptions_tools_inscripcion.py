"""SPEC-43 · HU-SUB-29/34 · tools de inscripción del core con un proveedor falso (sin BD).

Lo que importa: el modelo no decide el cliente, el precio ni la periodicidad. El cliente sale de `ToolContext`,
el monto que manda se COMPARA con el del servidor (nunca se usa), y las tools solo las ofrece el motor.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

import core.subscriptions.tools as tools_mod
from core.subscriptions import SubscriptionError

PLAN = {"plan_code": "PREMIUM", "plan_id": str(uuid.uuid4()), "nombre": "Premium", "precio": 100000.0,
        "moneda": "COP", "periodicidad": "mensual", "trial_dias": 0, "entitlements": {}, "descripcion": "x"}


class _Cap:
    """Proveedor falso: implementa `InscripcionCapability` y guarda lo que recibió."""

    provider_id = "pack_subscriptions"

    def __init__(self) -> None:
        self.cotizaciones: list[tuple[Any, ...]] = []
        self.inscripciones: list[dict[str, Any]] = []
        self.perfil: list[tuple[Any, dict[str, Any], dict[str, Any]]] = []  # lo que se copió a la ficha

    async def list_for_customer(self, customer_id):
        return []

    async def listar_planes(self, *, solo_activos: bool = True):
        return [PLAN]

    async def plan_por_codigo(self, codigo: str):
        return PLAN if codigo == "PREMIUM" else None

    async def cotizar_inscripcion(self, plan_code, codigo_promocion=None, *, customer_id=None):
        self.cotizaciones.append((plan_code, codigo_promocion, customer_id))
        if plan_code != "PREMIUM":
            raise SubscriptionError("Ese plan no existe o no está disponible.", code="plan_no_encontrado")
        descuento = 20000.0 if codigo_promocion else 0.0
        return {
            "plan_code": "PREMIUM", "plan": "Premium", "precio_lista": 100000.0, "descuento": descuento,
            "total_primer_cargo": 100000.0 - descuento, "precio_periodo_siguiente": 100000.0, "moneda": "COP",
            "periodicidad": "mensual", "trial_dias": 0, "requiere_pago": True,
            "datos_requeridos": ["nombre", "email"],
        }

    async def inscribir(self, **kwargs):
        self.inscripciones.append(kwargs)
        return {
            "subscription_id": str(uuid.uuid4()), "numero_publico": "SUB-1", "plan": "Premium", "estado": "pendiente_pago",
            "moneda": "COP", "inscripcion": "nueva",
            "cargo_inscripcion": {"monto": 80000.0, "link": "https://pago.test/x", "referencia": "r1"},
        }


@pytest.fixture()
def cap(monkeypatch):
    c = _Cap()

    async def _cap_del_negocio(tenant_id):
        return c

    monkeypatch.setattr(tools_mod, "capability_del_negocio", _cap_del_negocio)
    monkeypatch.setattr(tools_mod, "get_current_tenant_id", lambda: uuid.uuid4())

    async def _sin_token(ctx):
        return None

    monkeypatch.setattr(tools_mod, "_token_de_terminos_aceptados", _sin_token)

    async def _guardar(customer_id, valores, **kwargs):
        c.perfil.append((customer_id, dict(valores), kwargs))

    monkeypatch.setattr(tools_mod, "guardar_datos", _guardar)
    return c


def _ctx(customer_id: uuid.UUID | None = None) -> SimpleNamespace:
    return SimpleNamespace(
        conversation_id=uuid.uuid4(), customer_id=customer_id or uuid.uuid4(),
        idempotency_key=str(uuid.uuid4()), channel="whatsapp",
        write_namespaces=frozenset({"perfil"}), agent_id=uuid.uuid4(),
    )


async def test_listar_planes_no_expone_ids_internos(cap) -> None:
    r = await tools_mod.SubscriptionSkill().listar_planes({}, _ctx())
    assert r["encontrado"] and "plan_id" not in r["planes"][0] and r["planes"][0]["plan_code"] == "PREMIUM"
    uno = await tools_mod.SubscriptionSkill().listar_planes({"plan_code": "PREMIUM"}, _ctx())
    assert uno["plan"]["nombre"] == "Premium"
    # Un código que no existe devuelve el catálogo (con el código marcado), no un error.
    otro = await tools_mod.SubscriptionSkill().listar_planes({"plan_code": "free"}, _ctx())
    assert otro["codigo_no_encontrado"] == "free" and otro["planes"][0]["plan_code"] == "PREMIUM"


async def test_cotizar_marca_lo_que_se_pide_y_pasa_el_cliente_de_la_conversacion(cap) -> None:
    cliente = uuid.uuid4()
    r = await tools_mod.SubscriptionSkill().cotizar_inscripcion(
        {"plan_code": "PREMIUM", "codigo_promocion": "LANZA"}, _ctx(cliente)
    )
    assert r["monto_a_pagar"] == 80000.0 and r["descuento"] == 20000.0 and r["precio_periodo_siguiente"] == 100000.0
    assert (r["pide_nombre"], r["pide_email"], r["pide_telefono"], r["pide_negocio"]) == (True, True, False, False)
    assert cap.cotizaciones == [("PREMIUM", "LANZA", cliente)]


async def test_confirmar_compara_el_monto_con_el_del_servidor(cap) -> None:
    skill = tools_mod.SubscriptionSkill()
    ok = await skill.confirmar_inscripcion({"plan_code": "PREMIUM", "codigo_promocion": "LANZA", "monto_a_pagar": 80000}, _ctx())
    assert ok["confirmada"] and ok["monto_a_pagar"] == 80000.0
    for malo in (1000, 100000, None, True, "mil"):
        with pytest.raises(SubscriptionError) as e:
            await skill.confirmar_inscripcion({"plan_code": "PREMIUM", "codigo_promocion": "LANZA", "monto_a_pagar": malo}, _ctx())
        assert e.value.code == "monto_distinto"
        if malo == 1000:
            # El error le dice al modelo qué hacer (cotizar de nuevo ese plan): sin esto repetía el monto viejo
            # de otro plan en cada turno (corrida de pass^4 del 2026-11-04, cambio de plan antes de confirmar).
            assert "sub_cotizar_inscripcion" in str(e.value) and "PREMIUM" in str(e.value)


async def test_inscribir_toma_el_cliente_del_contexto_y_no_deja_fijar_precio_ni_periodicidad(cap) -> None:
    cliente = uuid.uuid4()
    r = await tools_mod.SubscriptionSkill().inscribir(
        {
            "plan_code": "PREMIUM", "monto_a_pagar": 80000, "payment_method": "pago_en_linea",
            "customer_id": str(uuid.uuid4()), "periodicidad": "anual", "precio": 1,  # el modelo intenta colarlos
            "customer_data": {"nombre": "Ana", "email": "ana@x.co", "telefono": "", "acepta_terminos": "tok"},
        },
        _ctx(cliente),
    )
    [llamada] = cap.inscripciones
    assert llamada["customer_id"] == cliente and llamada["origen"] == "agente"
    assert set(llamada) == {"customer_id", "plan_code", "datos_alta", "origen", "metodo_pago", "terminos",
                            "codigo_promocion", "monto_esperado"}
    assert llamada["datos_alta"] == {"nombre": "Ana", "email": "ana@x.co"}  # sin vacíos ni el token
    assert llamada["terminos"]["acepta_terminos"] == "tok" and llamada["terminos"]["canal"] == "whatsapp"
    assert llamada["monto_esperado"] == 80000
    # El estado en palabras del cliente, sin el código interno (2026-11-16: el cierre decía «Estado: trialing»).
    assert r["estado"] == "pendiente_pago" and r["estado_para_el_cliente"] == "pendiente de pago"
    assert r["link"] == "https://pago.test/x" and r["monto_a_pagar"] == 80000.0 and "https://pago.test/x" in r["_safe_append"]


async def test_inscribir_sin_monto_responde_monto_distinto(cap) -> None:
    with pytest.raises(SubscriptionError) as e:
        await tools_mod.SubscriptionSkill().inscribir({"plan_code": "PREMIUM", "customer_data": {}}, _ctx())
    assert e.value.code == "monto_distinto" and cap.inscripciones == []


def test_cotizar_confirmar_e_inscribir_son_solo_del_procedimiento() -> None:
    tools = {t.name: t for t in tools_mod.SubscriptionSkill().get_tools()}
    nuevas = {"sub_cotizar_inscripcion", "sub_confirmar_inscripcion", "sub_inscribir"}
    assert nuevas <= set(tools_mod.SOLO_PROCEDIMIENTO)
    assert not any(tools[n].always_available for n in nuevas)
    # El LLM no puede mandar cliente, precio ni periodicidad: no están en el schema.
    props = tools["sub_inscribir"].parameters["properties"]
    assert not ({"customer_id", "precio", "periodicidad", "price"} & set(props))


def test_listar_planes_es_una_consulta_de_solo_lectura_que_solo_ofrece_el_motor() -> None:
    """ADR-0185: informar planes no es una puerta. Siempre disponible (sin tarea en foco también), de solo lectura
    y con la bandera del motor: sin ella no se ofrece, así que nada cambia para un negocio sin motor."""
    tools = {t.name: t for t in tools_mod.SubscriptionSkill().get_tools()}
    listar = tools["sub_listar_planes"]
    assert "sub_listar_planes" not in tools_mod.SOLO_PROCEDIMIENTO
    assert listar.always_available is True and listar.solo_lectura is True
    assert listar.connection_predicate is not None  # `solo_con_motor_activo`
    assert listar.parameters["required"] == []
    assert "no inicia la contratación" in listar.description.lower() or "ni inicia la contratación" in listar.description.lower()


async def test_listar_planes_solo_se_ofrece_con_el_motor_activo(monkeypatch) -> None:
    """El predicado REAL de la tool: proveedor habilitado Y bandera del motor. Sin bandera (o sin poder leerla)
    no se ofrece; sin proveedor tampoco."""
    import core.agents.instalaciones_agente as inst_mod
    from core.kernel import oferta

    listar = {t.name: t for t in tools_mod.SubscriptionSkill().get_tools()}["sub_listar_planes"]
    estado: dict[str, bool | None] = {"motor": False, "proveedor": True}

    async def motor() -> bool | None:
        return estado["motor"]

    async def packs():
        return {"pack_subscriptions"} if estado["proveedor"] else set()

    monkeypatch.setattr(oferta, "motor_activo", motor)
    monkeypatch.setattr(tools_mod.subscription_registry, "registered_provider_ids", lambda: ["pack_subscriptions"])
    monkeypatch.setattr(inst_mod, "packs_del_negocio", packs)
    for motor_activo, proveedor, ofrece in (
        (False, True, False), (None, True, False), (True, True, True), (True, False, False),
    ):
        estado["motor"], estado["proveedor"] = motor_activo, proveedor
        assert await listar.connection_predicate(set()) is ofrece, (motor_activo, proveedor)


async def test_el_cambio_de_plan_pasa_el_codigo_de_promocion_solo_si_el_cliente_lo_dio(monkeypatch) -> None:
    """HU-SUB-34: `codigo_promocion` viaja a `cotizar_cambio` y a `change_plan` únicamente cuando hay uno."""
    llamadas: list[tuple[str, dict[str, Any]]] = []

    class _CapCambio:
        async def cotizar_cambio(self, subscription_id, *, plan_id, plan, **extra):
            llamadas.append(("cotizar", extra))
            return {"cambio": "inmediato", "monto_a_pagar": 40000.0, "monto_bruto": 50000.0}

        async def change_plan(self, subscription_id, *, plan_id, plan, monto_esperado, **extra):
            llamadas.append(("aplicar", extra))
            return {"cambio": "inmediato", "cargo_cambio": {"monto": 40000.0}}

    sub = {"subscription_id": str(uuid.uuid4())}

    async def _cotizable(ctx, plan_code):
        return _CapCambio(), sub, "plan-1", PLAN

    monkeypatch.setattr(tools_mod, "_cambio_cotizable", _cotizable)
    skill = tools_mod.SubscriptionSkill()
    await skill.cotizar_cambio_plan({"plan_code": "PREMIUM"}, _ctx())
    cot = await skill.cotizar_cambio_plan({"plan_code": "PREMIUM", "codigo_promocion": "  LANZA "}, _ctx())
    await skill.aplicar_cambio_plan({"plan_code": "PREMIUM", "monto_a_pagar": 40000}, _ctx())
    await skill.aplicar_cambio_plan({"plan_code": "PREMIUM", "monto_a_pagar": 40000, "codigo_promocion": "LANZA"}, _ctx())
    assert llamadas == [
        ("cotizar", {}),
        ("cotizar", {"codigo_promocion": "LANZA"}),
        ("aplicar", {}),
        ("aplicar", {"codigo_promocion": "LANZA"}),
    ]
    assert cot["monto_a_pagar"] == 40000.0 and cot["monto_bruto"] == 50000.0


def test_la_consulta_trae_el_estado_en_palabras_del_cliente() -> None:
    r = tools_mod._view_como_resultado({"estado": "trialing", "plan": "Free"})  # type: ignore[typeddict-item]
    assert r["estado"] == "trialing" and r["estado_para_el_cliente"] == "en período de prueba"
    assert "estado_para_el_cliente" not in tools_mod._view_como_resultado({"estado": "otro"})  # type: ignore[typeddict-item]


# ---- datos del cliente en su ficha (smoke de test 2026-11-30: «tampoco registró los datos que ya le dimos»)
_DATOS = {"nombre": "Juanita Castaño", "email": "Juanita@X.co", "telefono": "3125478933", "documento": "1020304050"}


async def test_inscribir_copia_nombre_correo_y_telefono_a_la_ficha_y_nunca_el_documento(cap) -> None:
    cliente = uuid.uuid4()
    ctx = _ctx(cliente)
    await tools_mod.SubscriptionSkill().inscribir(
        {"plan_code": "PREMIUM", "monto_a_pagar": 80000, "customer_data": dict(_DATOS)}, ctx
    )
    [(quien, valores, kwargs)] = cap.perfil
    assert quien == cliente
    assert valores == {"name": "Juanita Castaño", "email": "juanita@x.co", "phone": "3125478933"}  # correo en minúsculas
    # Por la puerta de los agentes: con los namespaces y el agente del turno, bajo la acción de la política.
    assert kwargs["accion"] == "suscripciones.inscribirse" and kwargs["source"] == "tool"
    assert kwargs["concedidos"] == ctx.write_namespaces and kwargs["agent_id"] == ctx.agent_id


async def test_inscribir_rechazada_deja_igual_los_datos_en_la_ficha(cap) -> None:
    """Lo que el cliente ya dijo no se pierde porque la inscripción falle (en test falló 5 veces por el documento)."""

    async def _rechaza(**kwargs):
        raise SubscriptionError("Faltan datos del cliente: documento", code="faltan_datos", data={"faltan": ["documento"]})

    cap.inscribir = _rechaza  # type: ignore[method-assign]
    with pytest.raises(SubscriptionError):
        await tools_mod.SubscriptionSkill().inscribir(
            {"plan_code": "PREMIUM", "monto_a_pagar": 80000, "customer_data": {k: v for k, v in _DATOS.items() if k != "documento"}},
            _ctx(),
        )
    assert len(cap.perfil) == 1 and cap.perfil[0][1]["name"] == "Juanita Castaño"


async def test_inscribir_no_copia_vacios_ni_toca_la_ficha_sin_datos(cap) -> None:
    await tools_mod.SubscriptionSkill().inscribir(
        {"plan_code": "PREMIUM", "monto_a_pagar": 80000, "customer_data": {"nombre": " ", "email": "", "telefono": None}},
        _ctx(),
    )
    assert cap.perfil == [] and len(cap.inscripciones) == 1


@pytest.mark.parametrize("falla", ["no_concedido", "no_admitido", "inesperado"])
async def test_un_fallo_al_copiar_a_la_ficha_nunca_rompe_la_inscripcion(cap, monkeypatch, falla) -> None:
    from core.memory.facts import HechoInvalido, NamespaceNoConcedido

    error = {"no_concedido": NamespaceNoConcedido("perfil"), "no_admitido": HechoInvalido("x"), "inesperado": RuntimeError("bd")}[falla]

    async def _falla(*args, **kwargs):
        raise error

    monkeypatch.setattr(tools_mod, "guardar_datos", _falla)
    r = await tools_mod.SubscriptionSkill().inscribir(
        {"plan_code": "PREMIUM", "monto_a_pagar": 80000, "customer_data": dict(_DATOS)}, _ctx()
    )
    assert r["numero_publico"] == "SUB-1" and len(cap.inscripciones) == 1


def test_la_accion_de_la_ficha_es_la_que_registra_el_pack() -> None:
    from pack_subscriptions.datos import ACCION_INSCRIBIRSE

    assert tools_mod.ACCION_INSCRIBIRSE == ACCION_INSCRIBIRSE


# ---- el error de inscripción le dice al modelo qué corregir (antes solo veía «Faltan datos del cliente»)
def test_faltan_datos_llega_al_modelo_con_los_campos_y_sin_el_token_de_terminos() -> None:
    faltan = SubscriptionError("Faltan datos del cliente: documento.", code="faltan_datos", data={"faltan": ["documento"], "interno": 1})
    assert faltan.as_result() == {
        "error": "Faltan datos del cliente: documento.", "status": "faltan_datos", "faltan": ["documento"],
    }
    terminos = SubscriptionError(
        "Falta que el cliente acepte los términos.", code="terminos_pendientes",
        data={"documentos": [{"url": "u"}], "token": "secreto", "enlaces_enviados": True},
    )
    assert terminos.as_result() == {"error": "Falta que el cliente acepte los términos.", "status": "terminos_pendientes"}
    assert SubscriptionError("x", code="plan_invalido").as_result() == {"error": "x", "status": "plan_invalido"}
    assert SubscriptionError("x", escalate=True).as_result()["escalate"] is True
