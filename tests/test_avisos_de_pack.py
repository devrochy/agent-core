"""HU-INMO-04 / ADR-0157: avisos por evento declarados por los packs.

Gherkin: declaración (aparece en «Plantillas por evento» sin tocar `EVENTOS`), envío (un handler genérico manda la
plantilla con ventana cerrada), deduplicación (misma clave → un aviso) y compatibilidad (`subscription.*` y
`appointment.*` siguen igual).
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from pydantic import BaseModel

import core.composicion.avisos_de_pack as handler_mod
import core.gateway.event_notices as notices
from core.events import aviso_registry as reg
from core.events.aviso_registry import AvisoDeclarado, AvisoInvalido, aviso_registry
from core.mcp.host import MCPHost
from core.shared.mensajes import EVENTOS
from core.shared.tenant import tenant_scope

TENANT = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTRO = uuid.UUID("22222222-2222-2222-2222-222222222222")
PACK = "pack_inmobiliario"
EVENTO = "inmobiliario.visita_realizada"


class Config(BaseModel):
    texto_visita: str = "Gracias por visitar {inmueble.titulo}."
    numero: int = 1


class Payload(BaseModel):
    customer_id: uuid.UUID
    visita_id: uuid.UUID
    inmueble: dict[str, str]


def _aviso(**cambios) -> AvisoDeclarado:
    base = {
        "evento": EVENTO,
        "esquema": Payload,
        "variables": {"cliente.nombre": "Nombre", "inmueble.titulo": "Título del inmueble"},
        "clave_idempotencia": "{visita_id}",
        "texto_respaldo": "texto_visita",
    }
    return AvisoDeclarado(**{**base, **cambios})


@pytest.fixture(autouse=True)
def _limpio():
    aviso_registry.quitar(PACK)
    yield
    aviso_registry.quitar(PACK)


# ---------------------------------------------------------------- contrato
def test_declaracion_valida_se_registra_sin_tocar_eventos() -> None:
    antes = dict(EVENTOS)
    aviso_registry.registrar(PACK, [_aviso()], Config)
    assert EVENTO not in EVENTOS and EVENTOS == antes
    assert notices.rutas_de_evento(EVENTO) == {"cliente.nombre": "Nombre", "inmueble.titulo": "Título del inmueble"}
    assert aviso_registry.rutas_de({PACK}).keys() == {EVENTO}
    assert aviso_registry.rutas_de(set()) == {}


@pytest.mark.parametrize(
    ("cambio", "motivo"),
    [
        ({"evento": "visita_realizada"}, "debe llamarse"),
        ({"evento": "otro.visita"}, "debe llamarse"),
        ({"evento": "subscription.charge_created"}, "debe llamarse"),
        ({"variables": {}}, "sin variables"),
        ({"variables": {"cliente.telefono": "x"}}, "reservada"),
        ({"variables": {"negocio.nombre": "x"}}, "reservada"),
        ({"variables": {"noexiste.dato": "x"}}, "raíz"),
        ({"variables": {"Mal Formada": "x"}}, "mal formada"),
        ({"clave_idempotencia": "fijo"}, "ningún campo"),
        ({"clave_idempotencia": "{inmueble}"}, "no es un id"),
        ({"clave_idempotencia": "{nada}"}, "no es un id"),
        ({"texto_respaldo": "numero"}, "campo de texto"),
        ({"texto_respaldo": "nada"}, "campo de texto"),
    ],
)
def test_declaracion_invalida_se_rechaza_al_activar(cambio, motivo) -> None:
    with pytest.raises(AvisoInvalido, match=motivo):
        aviso_registry.registrar(PACK, [_aviso(**cambio)], Config)
    assert aviso_registry.get(EVENTO) is None


def test_topic_del_core_no_se_puede_declarar() -> None:
    class Choca(BaseModel):
        customer_id: uuid.UUID
        x: str

    # `message.received` es un topic del core: aunque el prefijo coincida, se rechaza.
    with pytest.raises(AvisoInvalido):
        aviso_registry.registrar(
            "pack_message",
            [_aviso(evento="message.received", esquema=Choca, variables={"x.y": "z"}, clave_idempotencia="{x}")],
            Config,
        )


def test_esquema_sin_customer_id_se_rechaza() -> None:
    class SinCliente(BaseModel):
        visita_id: uuid.UUID
        inmueble: dict[str, str]

    with pytest.raises(AvisoInvalido, match="customer_id"):
        aviso_registry.registrar(PACK, [_aviso(esquema=SinCliente)], Config)


def test_registro_es_todo_o_nada_e_idempotente() -> None:
    aviso_registry.registrar(PACK, [_aviso()], Config)
    with pytest.raises(AvisoInvalido):
        aviso_registry.registrar(PACK, [_aviso(), _aviso(evento="inmobiliario.otra", variables={})], Config)
    assert aviso_registry.get(EVENTO) is not None  # lo anterior sigue
    aviso_registry.registrar(PACK, [_aviso()], Config)  # re-activar (fork del worker) no duplica ni falla
    aviso_registry.quitar(PACK)
    assert aviso_registry.get(EVENTO) is None


# ---------------------------------------------------------------- catálogo por negocio
@pytest.mark.asyncio
async def test_catalogo_del_negocio_suma_solo_packs_instalados(monkeypatch) -> None:
    aviso_registry.registrar(PACK, [_aviso()], Config)

    async def _packs(tenant_id, *, con_core=True):
        return {PACK} if tenant_id == TENANT else set()

    monkeypatch.setattr("core.agents.instalaciones_agente.packs_del_negocio", _packs)
    con = await notices.eventos_del_negocio(TENANT)
    sin = await notices.eventos_del_negocio(OTRO)
    assert EVENTO in con and set(EVENTOS) <= set(con)
    assert EVENTO not in sin and set(sin) == set(EVENTOS)


@pytest.mark.asyncio
async def test_put_conserva_el_mapeo_de_un_pack_que_el_negocio_no_ve(monkeypatch) -> None:
    """Guardar otra cosa no borra el mapeo de un evento cuyo pack no está instalado; el GET no lo muestra."""
    from core.api.routers import settings as router

    guardado = {EVENTO: {"template": "visita", "language": "es", "variables": ["cliente.nombre"], "fallback_text": ""}}
    escrito: dict = {}

    async def _packs(tenant_id, *, con_core=True):
        return set()

    app_settings = SimpleNamespace(message_templates_map=dict(guardado), tenant_id=TENANT)

    async def _cargar(_tenant):
        return app_settings

    class _Sesion:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def execute(self, *_a, **_k):
            return SimpleNamespace(scalar_one_or_none=lambda: app_settings)

        def add(self, *_a):
            pass

    monkeypatch.setattr("core.agents.instalaciones_agente.packs_del_negocio", _packs)
    monkeypatch.setattr(router, "_load_app_settings", _cargar)
    monkeypatch.setattr(router, "get_session", lambda: _Sesion())

    async def _salida(tenant_id):
        escrito.update(app_settings.message_templates_map)
        return None

    monkeypatch.setattr(router, "_message_templates_out", _salida)
    async with tenant_scope(TENANT):
        await router.save_message_templates(router.MessageTemplatesUpdate(mapping={}), SimpleNamespace(tenant_id=TENANT))
    assert escrito[EVENTO] == guardado[EVENTO]


@pytest.mark.asyncio
async def test_put_rechaza_textos_por_canal_de_un_pack() -> None:
    from core.api.routers import settings as router

    limpio, error = router._textos_por_canal(EVENTO, {"web": "hola"})
    assert not limpio and "solo por WhatsApp" in error
    assert router._textos_por_canal(EVENTO, {}) == ({}, "")


@pytest.mark.asyncio
async def test_pack_no_admite_plantilla_con_opciones() -> None:
    from core.gateway import avisos_opciones

    async with tenant_scope(TENANT):
        assert "no admiten plantilla con opciones" in await avisos_opciones.error_de_mapeo(TENANT, EVENTO, "clave")
    assert avisos_opciones.clave_de_opciones(EVENTO, {"option_template": "clave"}) is None


# ---------------------------------------------------------------- handler genérico
@pytest.fixture
def entorno(monkeypatch):
    estado = {"enviados": [], "habilitado": {PACK}, "conversacion": SimpleNamespace(id=uuid.uuid4())}
    aviso_registry.registrar(PACK, [_aviso()], Config)

    async def _packs(tenant_id, *, con_core=True):
        return set(estado["habilitado"])

    async def _off(tenant_id):
        return set()

    async def _conv(customer_id):
        return estado["conversacion"]

    async def _enviar(conversation_id, event_key, context, **kw):
        estado["enviados"].append((event_key, context, kw))
        return notices.NoticeResult("plantilla")

    class _Sesion:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, model, id_):
            return SimpleNamespace(name="Ana\nFalsa", tenant_id=TENANT)

    from core.plugin_manager import plugin_manager

    monkeypatch.setattr("core.agents.instalaciones_agente.packs_del_negocio", _packs)
    monkeypatch.setattr(plugin_manager, "disabled_plugins_for_tenant", _off)
    monkeypatch.setattr(plugin_manager, "_require", lambda pid: SimpleNamespace(config_schema=Config))

    async def _config(pid):
        return None  # el negocio no guardó config: se usa el default del esquema

    monkeypatch.setattr(plugin_manager, "load_config", _config)
    monkeypatch.setattr("core.gateway.avisos_canal.conversacion_de_whatsapp", _conv)
    monkeypatch.setattr(notices, "send_event_notice", _enviar)
    monkeypatch.setattr("core.db.session.get_session", lambda: _Sesion())
    return estado


def _payload(visita: uuid.UUID | None = None, **extra):
    return {
        "customer_id": str(uuid.uuid4()),
        "visita_id": str(visita or uuid.uuid4()),
        "inmueble": {"titulo": "Apto 301"},
        **extra,
    }


@pytest.mark.asyncio
async def test_handler_envia_con_clave_texto_y_nombre_del_core(entorno) -> None:
    visita = uuid.uuid4()
    async with tenant_scope(TENANT):
        # un `cliente` colado en el payload no llega al contexto: lo pone el core desde la base
        await handler_mod.avisar(EVENTO, _payload(visita, cliente={"nombre": "Falso"}))
    (evento, contexto, kw), = entorno["enviados"]
    assert evento == EVENTO
    assert kw["notice_key"] == f"{EVENTO}:{visita}"
    assert kw["default_fallback_text"] == Config().texto_visita
    assert kw.get("por_canal") in (None, False)
    assert contexto["cliente"] == {"nombre": "Ana Falsa"}
    assert contexto["inmueble"] == {"titulo": "Apto 301"}
    assert "customer_id" not in contexto


@pytest.mark.asyncio
async def test_handler_ignora_pack_no_habilitado_payload_invalido_y_sin_conversacion(entorno) -> None:
    async with tenant_scope(TENANT):
        entorno["habilitado"] = set()
        await handler_mod.avisar(EVENTO, _payload())
        entorno["habilitado"] = {PACK}
        await handler_mod.avisar(EVENTO, {"customer_id": "no-es-uuid"})
        entorno["conversacion"] = None
        await handler_mod.avisar(EVENTO, _payload())
        await handler_mod.avisar("inmobiliario.desconocido", _payload())
    assert entorno["enviados"] == []


@pytest.mark.asyncio
async def test_handler_exige_tenant_scope(entorno) -> None:
    with pytest.raises(RuntimeError):
        await handler_mod.avisar(EVENTO, _payload(tenant_id=str(OTRO)))


@pytest.mark.asyncio
async def test_el_tenant_del_payload_se_ignora(entorno, monkeypatch) -> None:
    vistos = []

    async def _packs(tenant_id, *, con_core=True):
        vistos.append(tenant_id)
        return {PACK}

    monkeypatch.setattr("core.agents.instalaciones_agente.packs_del_negocio", _packs)
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload(tenant_id=str(OTRO)))
    assert vistos == [TENANT]


@pytest.mark.asyncio
async def test_misma_visita_misma_clave(entorno) -> None:
    """El dedupe lo hace `send_event_notice` por `notice_key`: dos emisiones de la misma visita comparten clave."""
    visita = uuid.uuid4()
    async with tenant_scope(TENANT):
        await handler_mod.avisar(EVENTO, _payload(visita))
        await handler_mod.avisar(EVENTO, _payload(visita))
        await handler_mod.avisar(EVENTO, _payload())
    claves = [kw["notice_key"] for _, _, kw in entorno["enviados"]]
    assert claves[0] == claves[1] != claves[2]


# ---------------------------------------------------------------- activación y manifiesto
class _Modulo(SimpleNamespace):
    pass


def test_suscribir_avisos_registra_y_limpia_con_remove_plugin(monkeypatch) -> None:
    host = MCPHost()
    modulo = _Modulo(id=PACK, config_schema=Config, declared_avisos=[_aviso()])
    monkeypatch.setattr("core.releases.packs.es_de_plataforma", lambda m: True)
    host.begin_activation(PACK)
    handler_mod.suscribir_avisos(modulo, host)
    host.end_activation()
    assert aviso_registry.get(EVENTO) is not None
    from core.shared.events import event_bus

    assert event_bus.has_subscribers(EVENTO)
    host.remove_plugin(PACK)
    assert not event_bus.has_subscribers(EVENTO)


def test_un_plugin_del_negocio_no_declara_avisos(monkeypatch) -> None:
    monkeypatch.setattr("core.releases.packs.es_de_plataforma", lambda m: False)
    with pytest.raises(AvisoInvalido, match="plataforma"):
        handler_mod.suscribir_avisos(_Modulo(id=PACK, config_schema=Config, declared_avisos=[_aviso()]), MCPHost())


def test_manifiesto_lleva_avisos_solo_si_el_pack_los_declara() -> None:
    from core.releases.packs import manifiesto_de_pack

    base = _Modulo(id=PACK, version="1.0.0", declared_skills=[], config_schema=Config)
    sin = manifiesto_de_pack(base)
    con = manifiesto_de_pack(_Modulo(**{**vars(base), "declared_avisos": [_aviso()]}))
    assert "avisos" not in sin.manifest["provides"]
    assert [a["evento"] for a in con.manifest["provides"]["avisos"]] == [EVENTO]
    assert sin.manifest_hash != con.manifest_hash


# ---------------------------------------------------------------- compatibilidad
def test_eventos_del_core_siguen_igual() -> None:
    for evento in ("subscription.charge_created", "subscription.paused", "appointment.confirmed"):
        assert notices.rutas_de_evento(evento) is EVENTOS[evento]
    assert notices.rutas_de_evento("inventado.x") == {}
    assert reg.prefijo_de("pack_inmobiliario") == "inmobiliario."
