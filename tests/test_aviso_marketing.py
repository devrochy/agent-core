"""HU-CHAN-03 / ADR-0229: categoría `marketing` de los avisos declarados por un pack (contrato y handler)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import core.gateway.event_notices as notices
from core.events.aviso_registry import AvisoDeclarado, AvisoInvalido, aviso_registry, validar
from core.marketing import TOPE_SEMANAL_POR_DEFECTO
from core.shared.tenant import tenant_scope

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
PACK = "pack_inmobiliario"
EVENTO = "inmobiliario.alerta_coincidencia"


class Config(BaseModel):
    texto_alerta: str = "Hay un inmueble para ti."
    alertas_max_por_semana: int = 3
    nombre_raro: str = "x"


class Payload(BaseModel):
    customer_id: uuid.UUID
    inmueble_id: uuid.UUID
    inmueble: dict[str, str]


def _aviso(**cambios) -> AvisoDeclarado:
    base = {
        "evento": EVENTO,
        "esquema": Payload,
        "variables": {"cliente.nombre": "Nombre", "inmueble.titulo": "Título"},
        "clave_idempotencia": "{inmueble_id}",
        "texto_respaldo": "texto_alerta",
        "categoria": "marketing",
        "tope_semanal": "alertas_max_por_semana",
    }
    return AvisoDeclarado(**{**base, **cambios})


@pytest.fixture(autouse=True)
def _limpio():
    aviso_registry.quitar(PACK)
    yield
    aviso_registry.quitar(PACK)


def test_aviso_de_marketing_valido() -> None:
    validar(PACK, _aviso(), Config)
    validar(PACK, _aviso(tope_semanal=""), Config)  # sin tope propio: el del core


@pytest.mark.parametrize(
    ("cambio", "motivo"),
    [
        ({"categoria": "promo"}, "categoría"),
        ({"tope_semanal": "no_existe"}, "campo entero"),
        ({"tope_semanal": "nombre_raro"}, "campo entero"),
        ({"categoria": "utilidad"}, "solo aplica"),
    ],
)
def test_aviso_de_marketing_invalido(cambio, motivo) -> None:
    with pytest.raises(AvisoInvalido, match=motivo):
        validar(PACK, _aviso(**cambio), Config)


def test_el_manifiesto_de_un_aviso_de_utilidad_no_cambia() -> None:
    """El hash del pack no se mueve por el campo nuevo: solo los avisos de marketing lo llevan."""
    util = _aviso(categoria="utilidad", tope_semanal="").manifiesto()
    assert "categoria" not in util and "tope_semanal" not in util
    mk = _aviso().manifiesto()
    assert mk["categoria"] == "marketing" and mk["tope_semanal"] == "alertas_max_por_semana"


@pytest.fixture
def entorno(monkeypatch):
    import core.composicion.avisos_de_pack as handler_mod

    estado = {"enviados": [], "config": None, "conversacion": SimpleNamespace(id=uuid.uuid4())}
    aviso_registry.registrar(PACK, [_aviso()], Config)

    async def _packs(tenant_id, *, con_core=True):
        return {PACK}

    async def _off(tenant_id):
        return set()

    async def _conv(customer_id):
        return estado["conversacion"]

    async def _enviar(conversation_id, event_key, context, **kw):
        estado["enviados"].append(kw)
        return notices.NoticeResult("plantilla")

    class _Sesion:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, model, id_):
            return SimpleNamespace(name="Ana", tenant_id=TENANT)

    from core.plugin_manager import plugin_manager

    async def _config(pid):
        return estado["config"]

    monkeypatch.setattr("core.agents.instalaciones_agente.packs_del_negocio", _packs)
    monkeypatch.setattr(plugin_manager, "disabled_plugins_for_tenant", _off)
    monkeypatch.setattr(plugin_manager, "_require", lambda pid: SimpleNamespace(config_schema=Config))
    monkeypatch.setattr(plugin_manager, "load_config", _config)
    monkeypatch.setattr("core.gateway.avisos_canal.conversacion_de_whatsapp", _conv)
    monkeypatch.setattr(notices, "send_event_notice", _enviar)
    monkeypatch.setattr("core.db.session.get_session", lambda: _Sesion())
    return estado, handler_mod


def _payload():
    return {"customer_id": str(uuid.uuid4()), "inmueble_id": str(uuid.uuid4()), "inmueble": {"titulo": "Apto 301"}}


@pytest.mark.asyncio
async def test_el_handler_marca_marketing_y_pasa_el_tope_de_la_config(entorno) -> None:
    estado, handler_mod = entorno
    estado["config"] = Config(alertas_max_por_semana=2)
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload())
    (kw,) = estado["enviados"]
    assert kw["marketing"] is True and kw["tope_semanal"] == 2


@pytest.mark.asyncio
async def test_el_handler_usa_el_default_del_esquema_y_no_baja_de_uno(entorno) -> None:
    estado, handler_mod = entorno
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload())
        estado["config"] = Config(alertas_max_por_semana=0)
        await handler_mod.avisar(EVENTO, _payload())
    assert [kw["tope_semanal"] for kw in estado["enviados"]] == [3, 1]


@pytest.mark.asyncio
async def test_sin_tope_declarado_rige_el_del_core(entorno) -> None:
    estado, handler_mod = entorno
    aviso_registry.quitar(PACK)
    aviso_registry.registrar(PACK, [_aviso(tope_semanal="")], Config)
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload())
    assert estado["enviados"][0]["tope_semanal"] == TOPE_SEMANAL_POR_DEFECTO


@pytest.mark.asyncio
async def test_un_aviso_de_utilidad_no_pasa_marketing(entorno) -> None:
    estado, handler_mod = entorno
    aviso_registry.quitar(PACK)
    aviso_registry.registrar(PACK, [_aviso(categoria="utilidad", tope_semanal="")], Config)
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload())
    assert estado["enviados"][0]["marketing"] is False and estado["enviados"][0]["tope_semanal"] is None


@pytest.mark.asyncio
async def test_fuera_de_horario_el_handler_reemite_el_evento_para_la_apertura(entorno, monkeypatch) -> None:
    """HU-GTM-02: `fuera_de_horario` no se pierde ni falla: el mismo payload vuelve al outbox con `entregar_desde`."""
    _estado, handler_mod = entorno
    emitidos = []

    async def _enviar(conversation_id, event_key, context, **kw):
        return notices.NoticeResult(notices.FUERA_DE_HORARIO, "2026-12-16T12:00:00+00:00")

    async def _emit(session, **kw):
        emitidos.append(kw)
        return True

    monkeypatch.setattr(notices, "send_event_notice", _enviar)
    monkeypatch.setattr("core.events.outbox.emit_domain", _emit)
    payload = _payload()
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, payload)
    (kw,) = emitidos
    assert kw["topic"] == EVENTO and kw["tenant_id"] == TENANT
    assert kw["payload"] == payload and kw["entregar_desde"].isoformat() == "2026-12-16T12:00:00+00:00"
    assert kw["dedupe_key"].startswith(f"{EVENTO}:{payload['inmueble_id']}:horario:")


@pytest.mark.asyncio
async def test_dentro_de_horario_el_handler_no_reemite(entorno, monkeypatch) -> None:
    estado, handler_mod = entorno
    emitidos = []

    async def _emit(session, **kw):
        emitidos.append(kw)
        return True

    monkeypatch.setattr("core.events.outbox.emit_domain", _emit)
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload())
    assert emitidos == [] and len(estado["enviados"]) == 1
