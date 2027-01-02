"""HU-AYU-04 · preguntar a la ayuda contra la base real, con el modelo simulado (ADR-0240 §5 a §10)."""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from _api_helpers import api_headers
from sqlalchemy import text

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/ayuda/preguntas"


def _seccion(slug: str, titulo: str, texto: str, acceso: str = "usuario") -> dict[str, str]:
    return {"id": f"{slug}#a", "slug": slug, "ancla": "a", "pagina": "Guía", "titulo": titulo, "acceso": acceso, "texto": texto}


PAQUETE = {
    "formato": 1,
    "sinonimos": [],
    "secciones": [
        _seccion("guia/citas", "Crear una cita", "Pulsa Nueva cita y elige la hora."),
        _seccion("guia/whatsapp", "Conectar WhatsApp", "Pulsa Agregar conexión. Demora diez minutos."),
        _seccion("guia/permisos", "Cambiar permisos", "Elige la persona y su acceso.", acceso="administrador"),
    ],
}


class Modelo:
    """Responde lo que se le diga y guarda lo que recibió. `falla` puede ser «elegir» o «responder»."""

    provider_name, model = "fake", "deepseek-flash"

    def __init__(self) -> None:
        self.llamadas: list[tuple[str, list[str], str]] = []
        self.eleccion: dict[str, Any] = {"secciones": [1]}
        self.respuesta: dict[str, Any] = {"resultado": "respondida", "respuesta": "Pulsa **Nueva cita**.", "secciones": [1]}
        self.falla: str | None = None
        self.crudo: str | None = None
        self.espera = 0.0

    async def generate(self, system_blocks, messages, **_):
        paso = "elegir" if "Elige las secciones" in system_blocks[0] else "responder"
        self.llamadas.append((paso, list(system_blocks), messages[0].content))
        await asyncio.sleep(self.espera)
        if self.falla == paso:
            raise RuntimeError("proveedor caído")
        texto = json.dumps(self.eleccion if paso == "elegir" else self.respuesta)
        if paso == "responder" and self.crudo is not None:
            texto = self.crudo
        uso = SimpleNamespace(input_tokens=1000, output_tokens=50, cache_read_tokens=800, cache_write_tokens=0, reasoning_tokens=0)
        return SimpleNamespace(content=texto, usage=uso, model=self.model, latency_ms=3)

    def estimate_cost_usd(self, *_a, **_k) -> float:
        return 0.001

    @property
    def pasos(self) -> list[str]:
        return [p for p, _s, _e in self.llamadas]


@pytest.fixture
def modelo(monkeypatch) -> Modelo:
    from core.ayuda import consultas, contenido, gasto
    from core.ayuda.buscador import Indice, Seccion
    from core.ayuda.selector import Selector
    from core.config import get_settings

    falso = Modelo()
    indice = Indice([Seccion(**s) for s in PAQUETE["secciones"]])

    async def _vigente():
        return contenido.Contenido(7, indice, Selector(indice))

    async def _nada_gastado(_session):
        return 0.0

    monkeypatch.setattr(contenido, "vigente", _vigente)
    monkeypatch.setattr(gasto, "gastado_en_el_mes", _nada_gastado)
    monkeypatch.setattr(consultas, "_proveedor", lambda: falso)
    monkeypatch.setattr(get_settings(), "ayuda_enabled", True)
    return falso


@pytest.fixture
async def negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = f"ay-{uuid.uuid4().hex[:8]}"
    return (await onboard_tenant(name=f"Ayuda {slug}", slug=slug, sembrar_ejemplos=False, plan="free"))[0]


def _clave() -> str:
    return uuid.uuid4().hex


async def _preguntar(tid: uuid.UUID, texto: str = "¿cómo creo una cita?", *, admin=None, clave=None, **campos: Any):
    from core.ayuda import consultas as svc
    from core.shared.tenant import tenant_scope

    datos = {"nivel": "usuario", "superficie": "panel", **campos}
    async with tenant_scope(tid):
        return await svc.preguntar(
            svc.Pregunta(tenant_id=tid, admin_id=admin or uuid.uuid4(), texto=texto, clave=clave or _clave(), **datos)
        )


async def _filas(tid: uuid.UUID, sql: str, **params: Any) -> list[Any]:
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid), get_session() as s:
        return list((await s.execute(text(sql), {"t": tid, **params})).mappings())


async def _sembrar(tid: uuid.UUID, admin: uuid.UUID, n: int, **campos: Any) -> None:
    from core.db.models import AyudaConsulta
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    datos = {"resultado": "respondida", "pregunta": "vieja", "respuesta": "r", "nivel": "usuario", "superficie": "panel", **campos}
    clave = datos.pop("clave", None)
    async with tenant_scope(tid), get_session() as s:
        for _ in range(n):
            s.add(AyudaConsulta(tenant_id=tid, admin_id=admin, conversacion_id=uuid.uuid4(), idempotency_key=clave or _clave(), **datos))


# ------------------------------------------------------------------------------------------- API
async def test_recorrido_por_la_api(app_client, negocio, modelo):
    h = await api_headers(app_client, negocio)
    inicio = (await app_client.get("/api/v1/ayuda?seccion=connections", headers=h)).json()
    assert inicio["disponible"] is True
    assert inicio["sugerencias"][0] == "¿Cómo conecto WhatsApp?"

    clave = {"Idempotency-Key": _clave()}
    cuerpo = {"pregunta": " ¿cómo creo una cita? ", "superficie": "panel", "ruta": f"/clients/{uuid.uuid4()}/12?tel=300"}
    r = await app_client.post(URL, json=cuerpo, headers={**h, **clave})
    assert r.status_code == 201, r.text
    datos = r.json()
    assert (datos["resultado"], datos["respuesta"], datos["acciones"]) == ("respondida", "Pulsa **Nueva cita**.", [])
    assert datos["fuentes"] == [{"titulo": "Crear una cita", "pagina": "Guía", "slug": "guia/citas", "ancla": "a"}]

    otra_vez = await app_client.post(URL, json=cuerpo, headers={**h, **clave})
    assert (otra_vez.status_code, otra_vez.json()) == (200, datos)
    assert modelo.pasos == ["elegir", "responder"]  # el reintento no volvió a llamar
    distinta = await app_client.post(URL, json={**cuerpo, "pregunta": "otra cosa"}, headers={**h, **clave})
    assert (distinta.status_code, distinta.json()["error"]["code"]) == (409, "idempotency_key_en_uso")

    for util, motivo, guardado in ((False, "incompleta", "incompleta"), (True, "incorrecta", None)):
        calificar = await app_client.post(f"{URL}/{datos['id']}/calificacion", json={"util": util, "motivo_no_util": motivo}, headers=h)
        assert calificar.status_code == 204
        vista = (await app_client.get(f"/api/v1/ayuda/conversaciones/{datos['conversacion_id']}", headers=h)).json()
        assert [(p["util"], p["motivo_no_util"]) for p in vista["preguntas"]] == [(util, guardado)]

    (fila,) = await _filas(negocio, "SELECT * FROM ayuda_consultas WHERE tenant_id = :t")
    assert fila["ruta"] == "/clients/:id/:id"
    assert (fila["nivel"], fila["contenido_version"]) == ("administrador", 7)
    assert (fila["tokens_entrada"], fila["tokens_cache"], fila["tokens_salida"]) == (2000, 1600, 100)


async def test_errores_de_entrada(app_client, negocio, modelo):
    h = await api_headers(app_client, negocio)
    cuerpo = {"pregunta": "¿cómo creo una cita?", "superficie": "panel"}
    casos = [
        (cuerpo, {}, 400, "idempotency_key_requerida"),
        (cuerpo, {"Idempotency-Key": "corta"}, 400, "idempotency_key_invalida"),
        ({**cuerpo, "pregunta": " a "}, {"Idempotency-Key": _clave()}, 422, "pregunta_invalida"),
        ({**cuerpo, "pregunta": "a" * 1001}, {"Idempotency-Key": _clave()}, 422, "pregunta_invalida"),
        ({**cuerpo, "superficie": "web"}, {"Idempotency-Key": _clave()}, 422, "validation_error"),
        ({**cuerpo, "nivel": "administrador"}, {"Idempotency-Key": _clave()}, 422, "validation_error"),
        ({**cuerpo, "conversacion_id": str(uuid.uuid4())}, {"Idempotency-Key": _clave()}, 404, "not_found"),
    ]
    for json_, cabecera, status, code in casos:
        r = await app_client.post(URL, json=json_, headers={**h, **cabecera})
        assert (r.status_code, r.json()["error"]["code"]) == (status, code)
    assert modelo.llamadas == []


async def test_apagada_responde_404(app_client, negocio, modelo, monkeypatch):
    from core.config import get_settings

    h = await api_headers(app_client, negocio)
    monkeypatch.setattr(get_settings(), "ayuda_enabled", False)
    assert (await app_client.get("/api/v1/ayuda", headers=h)).status_code == 404
    r = await app_client.post(URL, json={"pregunta": "hola", "superficie": "apk"}, headers={**h, "Idempotency-Key": _clave()})
    assert (r.status_code, r.json()["error"]["code"]) == (404, "ayuda_apagada")


# ------------------------------------------------------------------------------------- respuesta
async def test_el_modelo_recibe_solo_lo_necesario(negocio, modelo):
    modelo.eleccion = {"secciones": [2, 99]}
    await _preguntar(negocio, "¿cuánto demora?")
    (_, bloques, pregunta), (_, responder, entrada) = modelo.llamadas
    assert pregunta == "¿cuánto demora?"
    assert bloques[1] == "Guía: 1 Crear una cita · 2 Conectar WhatsApp"  # sin el título de administrador
    assert len(responder) == 1
    enviado = json.loads(entrada)
    assert set(enviado) == {"secciones", "conversacion", "pregunta"}
    assert [s["titulo"] for s in enviado["secciones"]] == ["Conectar WhatsApp"]


async def test_repregunta_con_lo_anterior(negocio, modelo):
    persona = uuid.uuid4()
    primera, _ = await _preguntar(negocio, "¿cómo conecto whatsapp?", admin=persona)
    modelo.llamadas.clear()
    await _preguntar(negocio, "¿y cuánto demora?", admin=persona, conversacion_id=primera.conversacion_id)
    assert modelo.llamadas[0][2] == "Pregunta anterior: ¿cómo conecto whatsapp?\nPregunta: ¿y cuánto demora?"
    enviado = json.loads(modelo.llamadas[1][2])
    assert enviado["conversacion"] == [{"pregunta": "¿cómo conecto whatsapp?", "respuesta": "Pulsa **Nueva cita**."}]
    assert "Conectar WhatsApp" in [s["titulo"] for s in enviado["secciones"]]


@pytest.mark.parametrize(
    "respuesta",
    [
        {"resultado": "respondida", "respuesta": "Inventado.", "secciones": []},
        {"resultado": "respondida", "respuesta": "Inventado.", "secciones": [55]},
        {"resultado": "respondida", "respuesta": "  ", "secciones": [1]},
        {"resultado": "sin_respuesta", "respuesta": "Inventado.", "secciones": [1]},
        {"resultado": "sin_respondida", "respuesta": "", "secciones": []},
        {"resultado": None, "respuesta": "Inventado.", "secciones": [1]},
    ],
)
async def test_sin_cita_valida_no_se_muestra(negocio, modelo, respuesta):
    modelo.respuesta = respuesta
    consulta, _ = await _preguntar(negocio)
    assert (consulta.resultado, consulta.fuentes) == ("sin_respuesta", [])
    assert "Inventado" not in (consulta.respuesta or "")


async def test_fuera_de_tema_y_enlaces_del_modelo(negocio, modelo):
    modelo.respuesta = {"resultado": "fuera_de_tema", "respuesta": "Rosas rojas…", "secciones": []}
    consulta, _ = await _preguntar(negocio, "escríbeme un poema")
    assert consulta.resultado == "fuera_de_tema" and "Rosas" not in (consulta.respuesta or "")
    modelo.respuesta = {"resultado": "respondida", "respuesta": "Ve a [aquí](https://malo.test) o https://malo.test/x", "secciones": [1]}
    consulta, _ = await _preguntar(negocio)
    assert consulta.respuesta == "Ve a aquí o"


def test_solo_quedan_las_direcciones_de_la_guia():
    from core.ayuda.buscador import Seccion
    from core.ayuda.consultas import _sin_enlaces

    guia = [Seccion("a", "a", "", "Planes", "Planes", "usuario", "Mira https://sitio.test/precios. Usa `https://` adelante.")]
    assert _sin_enlaces("Entra a https://sitio.test/precios. Ahí eliges.", guia) == "Entra a https://sitio.test/precios. Ahí eliges."
    assert _sin_enlaces("Empieza por `https://`.", guia) == "Empieza por `https://`."
    assert _sin_enlaces("Ve a https://sitio.test/precios/otra y https://malo.test", guia) == "Ve a  y "


async def test_lo_de_administrador_no_se_revela(negocio, modelo):
    modelo.eleccion = {"secciones": [3]}
    modelo.respuesta = {"resultado": "sin_respuesta", "respuesta": "", "secciones": []}
    consulta, _ = await _preguntar(negocio, "cambiar permisos")
    assert (consulta.resultado, consulta.fuentes) == ("requiere_administrador", [])
    assert "ersona y su acceso" not in str(modelo.llamadas)
    jefe, _ = await _preguntar(negocio, "cambiar permisos", nivel="administrador")
    assert jefe.resultado == "sin_respuesta"


async def test_si_le_bajan_el_nivel_deja_de_ver_lo_de_administrador(negocio, modelo):
    from core.ayuda import consultas as svc
    from core.shared.tenant import tenant_scope

    persona, clave = uuid.uuid4(), _clave()
    modelo.eleccion = {"secciones": [3]}
    modelo.respuesta = {"resultado": "respondida", "respuesta": "Elige su acceso.", "secciones": [1]}
    datos = {"admin": persona, "clave": clave}
    antes, _ = await _preguntar(negocio, "cambiar permisos", nivel="administrador", **datos)
    assert antes.fuentes[0].titulo == "Cambiar permisos"
    replica, nueva = await _preguntar(negocio, "cambiar permisos", nivel="usuario", **datos)
    async with tenant_scope(negocio):
        (leida,) = await svc.conversacion(negocio, persona, antes.conversacion_id, "usuario")
    assert not nueva
    for vista in (replica, leida):
        assert (vista.resultado, vista.fuentes) == ("requiere_administrador", [])
        assert "Elige su acceso" not in (vista.respuesta or "")
    modelo.llamadas.clear()
    await _preguntar(negocio, "¿y las citas?", admin=persona, conversacion_id=antes.conversacion_id)
    assert "Elige su acceso" not in str(modelo.llamadas)


# --------------------------------------------------------------------------------- pago y fallos
async def test_si_falla_elegir_se_responde_con_la_busqueda(negocio, modelo):
    modelo.falla = "elegir"
    consulta, _ = await _preguntar(negocio)
    assert consulta.resultado == "respondida"
    assert json.loads(modelo.llamadas[1][2])["secciones"][0]["titulo"] == "Crear una cita"


async def test_un_fallo_no_cuenta_y_se_reintenta_con_la_misma_clave(negocio, modelo):
    from core.ayuda.consultas import ErrorAyuda

    persona, clave = uuid.uuid4(), _clave()
    await _sembrar(negocio, persona, 19)
    modelo.crudo = "esto no es JSON"
    for _ in range(2):
        with pytest.raises(ErrorAyuda) as error:
            await _preguntar(negocio, admin=persona, clave=clave)
        assert (error.value.status, error.value.code) == (503, "ayuda_no_disponible")
    modelo.crudo = None
    consulta, nueva = await _preguntar(negocio, admin=persona, clave=clave)
    assert nueva and consulta.resultado == "respondida"
    (fila,) = await _filas(negocio, "SELECT * FROM ayuda_consultas WHERE idempotency_key = :k", k=clave)
    assert fila["tokens_entrada"] == 6000  # lo pagado en los dos fallos también suma


async def test_reserva_viva_y_reserva_abandonada(negocio, modelo):
    from core.ayuda.consultas import ErrorAyuda
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    persona, clave = uuid.uuid4(), _clave()
    modelo.espera = 0.3
    primera = asyncio.create_task(_preguntar(negocio, admin=persona, clave=clave))
    await asyncio.sleep(0.2)
    with pytest.raises(ErrorAyuda) as error:
        await _preguntar(negocio, admin=persona, clave=clave)
    assert error.value.code == "pregunta_en_proceso"
    # La reserva envejece y otra petición la retoma: responde la segunda, y lo que pagó la primera se suma.
    async with tenant_scope(negocio), get_session() as s:
        await s.execute(text("UPDATE ayuda_consultas SET reservada_en = now() - interval '2 minutes' WHERE idempotency_key = :k"), {"k": clave})
    consulta, _ = await _preguntar(negocio, admin=persona, clave=clave)
    assert consulta.resultado == "respondida"
    with pytest.raises(ErrorAyuda):
        await primera
    (fila,) = await _filas(negocio, "SELECT * FROM ayuda_consultas WHERE idempotency_key = :k", k=clave)
    assert (fila["resultado"], fila["tokens_entrada"]) == ("respondida", 4000)


# ------------------------------------------------------------------------------- límites y tope
async def test_rafaga_de_cinco_con_diecinueve_hechas(negocio, modelo):
    persona = uuid.uuid4()
    await _sembrar(negocio, persona, 19, created_at=datetime.now(UTC) - timedelta(minutes=50))
    await _sembrar(negocio, persona, 5, resultado="error")
    salidas = await asyncio.gather(*(_preguntar(negocio, admin=persona) for _ in range(5)), return_exceptions=True)
    fallos = [s for s in salidas if isinstance(s, Exception)]
    assert len(fallos) == 4
    assert {(f.status, f.code) for f in fallos} == {(429, "demasiadas_preguntas")}
    assert 0 < int(fallos[0].headers["Retry-After"]) <= 601
    assert "10 min" in fallos[0].message
    otra_persona, _ = await _preguntar(negocio)
    assert otra_persona.resultado == "respondida"


async def test_los_fallos_provocados_tienen_un_techo(negocio, modelo):
    """No gastan preguntas, pero nadie puede agotar con ellos el tope de la plataforma."""
    from core.ayuda.consultas import ErrorAyuda

    persona = uuid.uuid4()
    await _sembrar(negocio, persona, 19, resultado="error", intentos=2)
    modelo.crudo = "sin cerrar {"
    clave = _clave()
    codigos = []
    for _ in range(3):
        with pytest.raises(ErrorAyuda) as error:
            await _preguntar(negocio, admin=persona, clave=clave)
        codigos.append(error.value.code)
    assert codigos == ["ayuda_no_disponible", "ayuda_no_disponible", "demasiadas_preguntas"]


async def test_una_clave_vieja_sin_respuesta_no_se_retoma(negocio, modelo):
    from core.ayuda.consultas import ErrorAyuda

    persona, clave = uuid.uuid4(), _clave()
    viejo = datetime.now(UTC) - timedelta(minutes=61)
    await _sembrar(negocio, persona, 1, resultado="error", created_at=viejo, clave=clave)
    with pytest.raises(ErrorAyuda) as error:
        await _preguntar(negocio, "vieja", admin=persona, clave=clave)
    assert (error.value.status, error.value.code) == (409, "idempotency_key_vencida")
    assert modelo.llamadas == []


async def test_un_caracter_nulo_no_rompe_el_guardado(negocio, modelo):
    modelo.respuesta = {"resultado": "respondida", "respuesta": "Pulsa\x00 aquí.", "secciones": [1]}
    consulta, _ = await _preguntar(negocio)
    assert consulta.respuesta == "Pulsa aquí."


async def test_limite_del_negocio(negocio, modelo, monkeypatch):
    from core.ayuda.consultas import ErrorAyuda
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "ayuda_max_por_dia_negocio", 3)
    for _ in range(3):
        await _preguntar(negocio)
    with pytest.raises(ErrorAyuda) as error:
        await _preguntar(negocio)
    assert error.value.code == "demasiadas_preguntas_del_negocio"


async def test_con_el_tope_alcanzado_solo_enlaces(negocio, modelo, monkeypatch):
    from core.config import get_settings

    monkeypatch.setattr(get_settings(), "ayuda_tope_usd_mensual", 0)
    consulta, _ = await _preguntar(negocio)
    assert consulta.resultado == "solo_enlaces"
    assert consulta.fuentes[0].titulo == "Crear una cita"
    nada, _ = await _preguntar(negocio, "zzzz")
    assert nada.resultado == "sin_respuesta"
    assert modelo.llamadas == []


async def test_aviso_del_tope_una_vez_por_mes(negocio, modelo, monkeypatch):
    from core.config import get_settings
    from core.db.session import get_session
    from core.tasks import ayuda as tareas

    gastado, correos = [7.0], []

    async def _gastado(_session):
        return gastado[0]

    async def _correo(destino, asunto, *_):
        correos.append((destino, asunto))
        return correo_id[0]

    correo_id: list[str | None] = [None]
    monkeypatch.setattr(tareas, "gastado_en_el_mes", _gastado)
    monkeypatch.setattr("core.gateway.system_email.send_system_email", _correo)
    monkeypatch.setattr(get_settings(), "ayuda_aviso_email", "")
    # Un mes lejano y distinto en cada corrida: la tabla es de sistema y no se puede limpiar.
    mes = datetime(2100 + uuid.uuid4().int % 5000, 5, 20, tzinfo=UTC)
    assert await tareas.avisar_tope(mes) == "sin_novedad"
    gastado[0] = 8.0
    assert await tareas.avisar_tope(mes) == "sin_destino"
    monkeypatch.setattr(get_settings(), "ayuda_aviso_email", "equipo@example.com")
    assert await tareas.avisar_tope(mes) == "sin_smtp"  # no quedó marcado: se vuelve a intentar
    correo_id[0] = "id"
    assert [await tareas.avisar_tope(mes) for _ in range(2)] == ["enviado", "sin_novedad"]
    gastado[0] = 10.5
    assert [await tareas.avisar_tope(mes) for _ in range(2)] == ["enviado", "sin_novedad"]
    assert [a for _d, a in correos[1:]] == [f"La ayuda de SolversHub llegó al {u} % de su tope del mes" for u in (80, 100)]
    async with get_session() as s:
        assert await s.scalar(text("SELECT count(*) FROM ayuda_avisos WHERE mes = :m"), {"m": mes.date().replace(day=1)}) == 2


async def test_gasto_del_mes_con_tarifa_de_cache(negocio):
    from core.ayuda.gasto import costo_usd, gastado_en_el_mes
    from core.db.session import get_session

    assert costo_usd(1_000_000, 0, 0) == pytest.approx(0.30)
    assert costo_usd(1_000_000, 1_000_000, 1_000_000) == pytest.approx(1.206)
    async with get_session() as s:
        antes = await gastado_en_el_mes(s)
    await _sembrar(negocio, uuid.uuid4(), 1, tokens_entrada=2_000_000, tokens_cache=1_000_000, tokens_salida=0)
    async with get_session() as s:
        assert await gastado_en_el_mes(s) - antes == pytest.approx(0.306)


# ------------------------------------------------------------------------------------- créditos
async def test_no_gasta_creditos_ni_aparece_en_costos(app_client, negocio, modelo):
    from core.agents.editor import contexto_de_modelos
    from core.billing.creditos import medir_creditos
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    h = await api_headers(app_client, negocio)

    async def _foto() -> list[Any]:
        async with tenant_scope(negocio):
            async with get_session() as s:
                creditos = (await medir_creditos(s, negocio, desde=None, por_agente=True)).total
            modelos = await contexto_de_modelos(negocio)
        respuestas = [await app_client.get(u, headers=h) for u in ("/api/v1/admin/costs", "/api/v1/admin/dashboard")]
        assert [r.status_code for r in respuestas] == [200, 200]
        return [creditos, modelos, *(r.json() for r in respuestas)]

    antes = await _foto()
    for _ in range(3):
        await _preguntar(negocio)
    despues = await _foto()
    assert despues == antes
    filas = await _filas(negocio, "SELECT kind, credits, conversation_id, key_mode, cost_usd FROM usage_ledger WHERE tenant_id = :t")
    assert len(filas) == 6
    assert {(f["kind"], f["credits"], f["conversation_id"], f["key_mode"]) for f in filas} == {("ayuda", Decimal(0), None, "platform")}
    assert all(f["cost_usd"] > 0 for f in filas)


async def test_el_panel_clasico_no_la_muestra(app_client, negocio, modelo):
    from test_meta_costs_admin import _login, _switch_tenant

    cookie = await _switch_tenant(app_client, await _login(app_client), negocio)
    await _preguntar(negocio)
    r = await app_client.get("/admin/costos", headers={"Cookie": cookie})
    assert r.status_code == 200
    assert modelo.model not in r.text


async def test_sin_saldo_y_con_llave_propia_usa_la_de_la_plataforma(negocio, modelo, monkeypatch):
    """Ni consulta el saldo ni lee la configuración de IA del negocio (ADR-0240 §5 y §7)."""
    from core.ayuda import consultas
    from core.billing import creditos

    def _prohibido(*_a, **_k):
        raise AssertionError("la ayuda no puede consultar esto")

    monkeypatch.setattr(creditos, "_saldo_del_mes", _prohibido)
    monkeypatch.setattr("core.ia.estructurado.resolver_llm", _prohibido)
    consulta, _ = await _preguntar(negocio)
    assert consulta.resultado == "respondida"

    pedidos: list[dict[str, Any]] = []
    monkeypatch.undo()
    monkeypatch.setattr("core.llm.resolve_provider", lambda **k: pedidos.append(k))
    consultas._proveedor()
    assert pedidos == [{"model": "deepseek-flash", "thinking": False}]


# ---------------------------------------------------------------------------- privacidad y cierre
async def test_nadie_mas_ve_ni_sigue_ni_califica_la_conversacion(negocio, modelo):
    from _habilidades import onboard_tenant

    from core.ayuda import consultas as svc
    from core.shared.tenant import tenant_scope

    persona = uuid.uuid4()
    mia, _ = await _preguntar(negocio, admin=persona)
    slug = f"ay-{uuid.uuid4().hex[:8]}"
    ajeno, _ = await onboard_tenant(name=f"Ayuda {slug}", slug=slug, sembrar_ejemplos=False, plan="free")
    for tid, admin in ((negocio, uuid.uuid4()), (ajeno, persona)):
        async with tenant_scope(tid):
            for intento in (
                svc.conversacion(tid, admin, mia.conversacion_id, "administrador"),
                svc.calificar(tid, admin, mia.id, util=True, motivo=None),
            ):
                with pytest.raises(svc.ErrorAyuda) as error:
                    await intento
                assert error.value.status == 404
        with pytest.raises(svc.ErrorAyuda) as error:
            await _preguntar(tid, admin=admin, conversacion_id=mia.conversacion_id)
        assert error.value.status == 404


async def test_los_textos_vencen_a_los_noventa_dias(negocio):
    from core.tasks.ayuda import vaciar_textos_vencidos

    persona, ahora = uuid.uuid4(), datetime.now(UTC)
    await _sembrar(negocio, persona, 2, created_at=ahora - timedelta(days=91), util=False, motivo_no_util="incorrecta")
    await _sembrar(negocio, persona, 1, created_at=ahora - timedelta(days=89))
    assert (await vaciar_textos_vencidos())["vaciadas"] >= 2
    filas = await _filas(negocio, "SELECT pregunta, respuesta, motivo_no_util, util, resultado FROM ayuda_consultas ORDER BY created_at")
    assert [(f["pregunta"], f["respuesta"], f["motivo_no_util"], f["resultado"]) for f in filas] == [
        (None, None, None, "respondida"), (None, None, None, "respondida"), ("vieja", "r", None, "respondida"),
    ]
    assert filas[0]["util"] is False


async def test_los_registros_no_llevan_el_texto(negocio, modelo, capsys):
    await _preguntar(negocio, "pregunta secretísima sobre citas")
    salida = capsys.readouterr()
    assert "secretísima" not in salida.out + salida.err
    assert "Nueva cita" not in salida.out + salida.err
