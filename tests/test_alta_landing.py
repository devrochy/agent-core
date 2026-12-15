"""Alta pública desde la landing (HU-UX-06, ADR-0215): router `/api/public/altas/{slug}` y la rama `landing` del
antiabuso. Sin base ni red: Redis, el vendedor, el proveedor de suscripciones y el correo son dobles. Lo que necesita
la BD (RLS, cliente web, CHECK de origen) va en `tests/integration/test_alta_landing.py`."""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from core.provisioning import antiabuso, landing
from core.provisioning.antiabuso import normalizar_correo
from core.subscriptions import SubscriptionError

VENDEDOR = uuid.uuid4()
SLUG = "solvershub"
SECRETO = "secreto-del-intake"
VERSION = "2026-11-29"
DOCS = [{"tipo": "terminos", "nombre": "Términos", "version": "v1", "url": "https://x/t"}]
BODY = {
    "plan_code": "free",
    "nombre": "Ana Pérez",
    "email": "Ana.Perez+x@Gmail.com",
    "whatsapp": "+57 300 123 4567",
    "negocio": "Estudio Aurora",
    "vertical": "salud",
    "descripcion": "Clínica de fisioterapia: agenda citas y responde dudas de precios.",
    "acepta_terminos": True,
    "version_legal": VERSION,
    "turnstile_token": "tok",
}


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.vivo = True

    async def ping(self) -> bool:
        if not self.vivo:
            from redis.exceptions import ConnectionError as RedisConnectionError

            raise RedisConnectionError("caído")
        return True

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    async def getdel(self, key: str) -> str | None:
        return self.data.pop(key, None)

    async def delete(self, key: str) -> int:
        return 1 if self.data.pop(key, None) is not None else 0


class FakeCap:
    def __init__(self) -> None:
        self.llamadas: list[dict[str, Any]] = []
        self.error: SubscriptionError | None = None
        self.vista: dict[str, Any] = {"estado": "trialing", "numero_publico": "SUB-0001"}

    async def plan_por_codigo(self, codigo: str) -> dict[str, Any] | None:
        return {"plan_code": codigo} if codigo in ("free", "basic") else None

    async def listar_planes(self) -> list[dict[str, Any]]:
        return [
            {
                "plan_code": "FREE-1",
                "plan_plataforma": "free",
                "nombre": "Free",
                "precio": 0,
                "moneda": "COP",
                "periodicidad": "mensual",
            },
            {
                "plan_code": "BASIC-1",
                "plan_plataforma": "basic",
                "nombre": "Basic",
                "precio": 200000,
                "moneda": "COP",
                "periodicidad": "mensual",
            },
        ]

    async def inscribir(self, **kwargs: Any) -> dict[str, Any]:
        self.llamadas.append(kwargs)
        if self.error:
            raise self.error
        return self.vista


AGENTE_DE_COBRO = uuid.uuid4()


@pytest.fixture
def mundo(monkeypatch: pytest.MonkeyPatch):
    redis = FakeRedis()
    cap = FakeCap()
    correos: list[tuple[str, str, str]] = []
    estado = SimpleNamespace(
        es_vendedor=True,
        turnstile_ok=True,
        version=VERSION,
        pausado=False,
        smtp=True,
        turnstile_secreto="ts",
        excedido=False,
        agentes_de_cobro=[AGENTE_DE_COBRO],
    )

    async def resolver(slug: str, ip: str):
        return VENDEDOR if slug == SLUG else None

    async def es_vendedor(t):
        return t == VENDEDOR and estado.es_vendedor

    async def cargar(_t):
        return SimpleNamespace(
            lead_intake_enabled=True,
            lead_intake_secret=SecretStr(SECRETO),
            lead_intake_turnstile=SecretStr(estado.turnstile_secreto),
        )

    async def verificar(token, secret, ip):
        return estado.turnstile_ok and bool(token)

    async def capacidad(_v):
        return cap

    async def documentos(_v):
        return (DOCS, estado.version) if estado.version else ([], None)

    async def cliente(_v, _d):
        return uuid.uuid4()

    async def pausado(_v):
        return estado.pausado

    async def agentes_con_pack(_t, pack_id):
        assert pack_id == "pack_subscriptions"
        return list(estado.agentes_de_cobro)

    async def hit(bucket, **_k):
        return estado.excedido

    async def correo(to, asunto, cuerpo, html=None):
        correos.append((to, asunto, cuerpo))
        return "id" if estado.smtp else None

    monkeypatch.setattr(landing, "get_redis", lambda: redis)
    monkeypatch.setattr(landing, "_resolver", resolver)
    monkeypatch.setattr(landing, "es_vendedor", es_vendedor)
    monkeypatch.setattr(landing.config_leads, "cargar_del_negocio", cargar)
    monkeypatch.setattr(landing, "_verify_turnstile", verificar)
    monkeypatch.setattr(landing, "_capacidad", capacidad)
    monkeypatch.setattr(landing, "_documentos", documentos)
    monkeypatch.setattr(landing, "_cliente_web", cliente)
    monkeypatch.setattr(landing.interruptor, "pausado", pausado)
    monkeypatch.setattr(landing.instalaciones_agente, "agentes_con_pack", agentes_con_pack)
    monkeypatch.setattr(landing.rate_limit, "hit", hit)
    monkeypatch.setattr(landing, "_verticales", lambda: [{"id": "salud", "nombre": "Salud"}])
    import core.gateway.system_email as sistema

    monkeypatch.setattr(sistema, "send_system_email", correo)
    app = FastAPI()
    app.include_router(landing.router)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
    return SimpleNamespace(redis=redis, cap=cap, correos=correos, estado=estado, client=client)


H = {"X-Intake-Secret": SECRETO}


async def _solicitar(m, body=None, headers=H):
    return await m.client.post(f"/api/public/altas/{SLUG}", json=body or BODY, headers=headers)


def _token(m) -> str:
    """El token va en el enlace del correo, tras el `#t=`."""
    return m.correos[-1][2].split("#t=")[1].split()[0]


# ------------------------------------------------------------------ normalización
@pytest.mark.parametrize(
    ("entrada", "esperado"),
    [
        ("Ana.Perez+x@Gmail.com", "anaperez@gmail.com"),
        ("a.b@googlemail.com", "ab@gmail.com"),
        ("Juan.P+t@empresa.co", "juan.p@empresa.co"),
        ("sin-arroba", None),
        ("@x.com", None),
        ("a b@x.com", None),
    ],
)
def test_normalizar_correo(entrada: str, esperado: str | None) -> None:
    assert normalizar_correo(entrada) == esperado


def test_dos_formas_del_mismo_gmail_dan_la_misma_huella() -> None:
    assert antiabuso.huella_de_correo_normalizado(
        "a.na+1@gmail.com"
    ) == antiabuso.huella_de_correo_normalizado("ana@GMAIL.com")


# ------------------------------------------------------------------ solicitar
async def test_solicitar_responde_202_guarda_la_solicitud_y_manda_el_correo(mundo) -> None:
    r = await _solicitar(mundo)
    assert r.status_code == 202
    assert r.json() == {"ok": True, "estado": "pendiente_verificacion", "correo": "a***@gmail.com"}
    (clave,) = mundo.redis.data
    assert clave.startswith("alta_landing:solicitud:")
    guardado = json.loads(mundo.redis.data[clave])
    assert (
        guardado["vendedor"] == str(VENDEDOR)
        and guardado["datos"]["email"] == "ana.perez+x@gmail.com"
    )
    # El token no queda en claro en la clave, y el correo no repite nada tecleado por el usuario.
    to, _asunto, cuerpo = mundo.correos[0]
    assert to == "ana.perez+x@gmail.com" and "Pérez" not in cuerpo and "Aurora" not in cuerpo
    assert _token(mundo) not in clave


async def test_la_respuesta_es_la_misma_con_o_sin_cliente_previo(mundo) -> None:
    primera = await _solicitar(mundo)
    mundo.cap.error = SubscriptionError("x", code="free_no_disponible")
    segunda = await _solicitar(mundo)
    assert primera.status_code == segunda.status_code == 202 and primera.json() == segunda.json()


@pytest.mark.parametrize(
    ("cambio", "campo"),
    [
        ({"nombre": "A"}, "nombre"),
        ({"email": "x@mailinator.com"}, "email"),
        ({"email": "no-es-correo"}, "email"),
        ({"whatsapp": "123"}, "whatsapp"),
        ({"negocio": "Visita www.malo.co"}, "negocio"),
        ({"negocio": ""}, "negocio"),
        ({"vertical": "inventado"}, "vertical"),
        ({"descripcion": "corta"}, "descripcion"),
        ({"plan_code": ""}, "plan_code"),
    ],
)
async def test_validacion_422(mundo, cambio: dict[str, str], campo: str) -> None:
    r = await _solicitar(mundo, {**BODY, **cambio})
    assert r.status_code == 422 and r.json()["campo"] == campo
    assert not mundo.redis.data and not mundo.correos


@pytest.mark.parametrize("valor", [False, "true", 1, None])
async def test_aceptar_terminos_exige_true_exacto(mundo, valor: Any) -> None:
    r = await _solicitar(mundo, {**BODY, "acepta_terminos": valor})
    assert r.status_code == 422 and r.json()["campo"] == "acepta_terminos"


async def test_version_legal_desactualizada_es_409_con_los_documentos(mundo) -> None:
    r = await _solicitar(mundo, {**BODY, "version_legal": "vieja"})
    assert (
        r.status_code == 409
        and r.json()["error"] == "terminos_desactualizados"
        and r.json()["documentos"] == DOCS
    )


async def test_sin_documentos_legales_no_exige_version_y_la_alta_ira_a_revision(mundo) -> None:
    mundo.estado.version = None
    r = await _solicitar(mundo, {**BODY, "version_legal": None})
    assert r.status_code == 202


async def test_turnstile_obligatorio_y_cierra_fallando(mundo) -> None:
    mundo.estado.turnstile_ok = False
    assert (await _solicitar(mundo)).status_code == 403
    mundo.estado.turnstile_secreto = ""
    assert (
        await _solicitar(mundo)
    ).status_code == 503  # sin secreto de Turnstile el alta pública no se ofrece


async def test_slug_que_no_es_vendedor_es_404_como_uno_inexistente(mundo) -> None:
    mundo.estado.es_vendedor = False
    asi = await _solicitar(mundo)
    otro = await mundo.client.post("/api/public/altas/inexistente", json=BODY, headers=H)
    assert asi.status_code == otro.status_code == 404 and asi.json() == otro.json()


@pytest.mark.parametrize("headers", [{}, {"X-Intake-Secret": "mal"}])
async def test_sin_secreto_del_intake_es_401(mundo, headers: dict[str, str]) -> None:
    assert (await _solicitar(mundo, headers=headers)).status_code == 401


async def test_sin_redis_no_hay_alta(mundo) -> None:
    mundo.redis.vivo = False
    assert (await _solicitar(mundo)).status_code == 503


async def test_cupo_excedido_es_429(mundo) -> None:
    mundo.estado.excedido = True
    assert (await _solicitar(mundo)).status_code == 429 and not mundo.correos


async def test_plan_inexistente_es_404(mundo) -> None:
    r = await _solicitar(mundo, {**BODY, "plan_code": "no-existe"})
    assert r.status_code == 404 and r.json()["error"] == "plan_no_encontrado"


async def test_sin_smtp_no_deja_solicitud_huerfana(mundo) -> None:
    mundo.estado.smtp = False
    r = await _solicitar(mundo)
    assert r.status_code == 503 and not mundo.redis.data


# ------------------------------------------------------------------ confirmar
async def _confirmar(m, token: str, headers=H):
    return await m.client.post(
        f"/api/public/altas/{SLUG}/confirmar", json={"token": token}, headers=headers
    )


async def test_confirmar_inscribe_con_origen_landing_y_la_evidencia(mundo) -> None:
    await _solicitar(mundo)
    r = await _confirmar(mundo, _token(mundo))
    assert r.status_code == 200
    assert r.json() == {"ok": True, "estado": "trialing", "numero_publico": "SUB-0001"}
    (llamada,) = mundo.cap.llamadas
    assert llamada["origen"] == "landing" and llamada["plan_code"] == "free"
    t = llamada["terminos"]
    assert (
        t["acepta_terminos"] is True and t["clave_cupo"] == t["aceptacion_externa"]["huella_correo"]
    )
    ev = t["aceptacion_externa"]
    assert (
        ev["version_legal"] == VERSION
        and ev["ip"].startswith("ip:")
        and "confirmado_en" in ev
        and "aceptado_en" in ev
    )


async def test_el_cargo_se_cobra_con_el_agente_que_atiende_las_inscripciones(mundo) -> None:
    """Alta de test 2026-12-01: sin agente, el cargo salía sin cuenta Wompi y el webhook de la cuenta lo descartaba."""
    await _solicitar(mundo)
    assert (await _confirmar(mundo, _token(mundo))).status_code == 200
    assert mundo.cap.llamadas[0]["terminos"]["agente_id"] == str(AGENTE_DE_COBRO)


@pytest.mark.parametrize("agentes", [[], [AGENTE_DE_COBRO, uuid.uuid4()]])
async def test_sin_un_unico_agente_no_se_adivina_y_el_alta_sigue(mundo, agentes: list[uuid.UUID]) -> None:
    mundo.estado.agentes_de_cobro = agentes
    await _solicitar(mundo)
    r = await _confirmar(mundo, _token(mundo))
    assert r.status_code == 200 and mundo.cap.llamadas[0]["terminos"]["agente_id"] is None


async def test_el_token_sirve_una_sola_vez(mundo) -> None:
    await _solicitar(mundo)
    token = _token(mundo)
    assert (await _confirmar(mundo, token)).status_code == 200
    segunda = await _confirmar(mundo, token)
    assert segunda.status_code == 410 and len(mundo.cap.llamadas) == 1


@pytest.mark.parametrize("token", ["", "corto", "x" * 200, "../../etc"])
async def test_token_con_forma_invalida_es_410(mundo, token: str) -> None:
    assert (await _confirmar(mundo, token)).status_code == 410


async def test_token_de_otro_vendedor_no_sirve(mundo) -> None:
    await _solicitar(mundo)
    clave = next(iter(mundo.redis.data))
    guardado = json.loads(mundo.redis.data[clave])
    guardado["vendedor"] = str(uuid.uuid4())
    mundo.redis.data[clave] = json.dumps(guardado)
    r = await _confirmar(mundo, _token(mundo))
    assert r.status_code == 410 and not mundo.cap.llamadas


async def test_version_legal_cambiada_entre_solicitud_y_confirmacion_es_409(mundo) -> None:
    await _solicitar(mundo)
    mundo.estado.version = "2026-12-01"
    r = await _confirmar(mundo, _token(mundo))
    assert (
        r.status_code == 409
        and r.json()["error"] == "terminos_desactualizados"
        and not mundo.cap.llamadas
    )


@pytest.mark.parametrize(
    ("codigo", "http", "error"),
    [
        ("free_no_disponible", 409, "free_ya_usado"),
        ("limite_de_altas", 429, "rate_limited"),
        ("terminos_pendientes", 409, "terminos_desactualizados"),
        ("ya_tiene_suscripcion", 409, "ya_registrado"),
        ("faltan_datos", 422, "validation"),
        ("otro_codigo", 409, "otro_codigo"),
    ],
)
async def test_errores_de_la_inscripcion_se_traducen(
    mundo, codigo: str, http: int, error: str
) -> None:
    await _solicitar(mundo)
    mundo.cap.error = SubscriptionError("x", code=codigo)
    r = await _confirmar(mundo, _token(mundo))
    assert r.status_code == http and r.json()["error"] == error
    if error == "free_ya_usado":
        assert r.json()["sugerir_plan_pago"] is True


@pytest.mark.parametrize(
    ("codigo", "repone"),
    [("faltan_datos", True), ("dato_invalido", True), ("limite_de_altas", True), ("free_no_disponible", False)],
)
async def test_el_enlace_se_repone_solo_si_el_rechazo_se_puede_arreglar(mundo, codigo: str, repone: bool) -> None:
    await _solicitar(mundo)
    token = _token(mundo)
    mundo.cap.error = SubscriptionError("x", code=codigo)
    assert (await _confirmar(mundo, token)).status_code != 200
    mundo.cap.error = None
    assert ((await _confirmar(mundo, token)).status_code == 200) is repone


async def test_plan_de_pago_devuelve_el_link(mundo) -> None:
    await _solicitar(mundo, {**BODY, "plan_code": "basic"})
    mundo.cap.vista = {
        "estado": "pendiente_pago",
        "numero_publico": "SUB-0002",
        "cargo_inscripcion": {"monto": 200000, "link": "https://checkout.wompi.co/l/abc"},
    }
    r = await _confirmar(mundo, _token(mundo))
    assert r.json() == {
        "ok": True,
        "estado": "pendiente_pago",
        "numero_publico": "SUB-0002",
        "link": "https://checkout.wompi.co/l/abc",
    }


async def test_con_el_interruptor_pausado_va_a_revision_sin_rechazar(mundo) -> None:
    await _solicitar(mundo)
    mundo.estado.pausado = True
    r = await _confirmar(mundo, _token(mundo))
    assert r.status_code == 200 and r.json()["estado"] == "pendiente_revision"


async def test_planes_lista_el_catalogo_sin_ids(mundo) -> None:
    r = await mundo.client.get(f"/api/public/altas/{SLUG}/planes", headers=H)
    cuerpo = r.json()
    assert (
        r.status_code == 200 and cuerpo["version_legal"] == VERSION and cuerpo["documentos"] == DOCS
    )
    assert [p["plan_plataforma"] for p in cuerpo["planes"]] == ["free", "basic"]
    assert [p["requiere_pago"] for p in cuerpo["planes"]] == [False, True]
    assert all("plan_id" not in p and "id" not in p for p in cuerpo["planes"])


# ------------------------------------------------------------------ antiabuso: rama landing
@pytest.fixture
def antiabuso_mundo(monkeypatch: pytest.MonkeyPatch):
    estado = SimpleNamespace(limite=False, free_previo=False)
    vigentes = {
        t: SimpleNamespace(para_aceptar=lambda t=t: {"tipo": t}) for t in antiabuso.legal.TIPOS
    }

    async def es_vendedor(_t):
        return True

    async def docs(_v):
        return vigentes

    async def limite(_v, _c):
        return estado.limite

    async def cliente(_v, _c):
        return None

    async def previo(*_a, **_k):
        return estado.free_previo

    monkeypatch.setattr(antiabuso, "get_current_tenant_id", lambda: VENDEDOR)
    monkeypatch.setattr(antiabuso, "es_vendedor", es_vendedor)
    monkeypatch.setattr(antiabuso.legal, "documentos_vigentes", docs)
    monkeypatch.setattr(antiabuso.legal, "faltantes", lambda _v: [])
    monkeypatch.setattr(antiabuso.legal, "version_legal", lambda _v: VERSION)
    monkeypatch.setattr(antiabuso, "_limite_landing", limite)
    monkeypatch.setattr(antiabuso, "_cliente", cliente)
    monkeypatch.setattr(antiabuso, "free_previo", previo)
    return estado


def _preparar(**kw: Any):
    base = dict(
        customer_id=uuid.uuid4(),
        conversation_id=None,
        canal="web",
        telefono="3001234567",
        documento=None,
        gratis=True,
        acepta_terminos=True,
        clave_cupo="mail:abc",
        aceptacion_externa={
            "version_legal": VERSION,
            "huella_correo": "mail:abc",
            "ip": "ip:1",
            "ua": "u",
        },
    )
    base.update(kw)
    return antiabuso.preparar_pedido_de_alta(**base)


async def test_landing_acepta_con_la_version_vigente_y_guarda_la_evidencia(antiabuso_mundo) -> None:
    p = await _preparar()
    assert isinstance(p, antiabuso.PedidoPreparado)
    assert p.aceptacion["via"] == "landing" and p.aceptacion["version_legal"] == VERSION
    assert "huella_correo" not in p.aceptacion and p.aceptado_en is not None
    assert "mail:abc" in p.huellas and p.conversation_id is None


@pytest.mark.parametrize("acepta", [False, "true", "abc", None])
async def test_landing_exige_true_exacto(antiabuso_mundo, acepta: Any) -> None:
    assert isinstance(await _preparar(acepta_terminos=acepta), antiabuso.TerminosPendientes)


async def test_landing_con_otra_version_queda_pendiente(antiabuso_mundo) -> None:
    ext = {"version_legal": "vieja", "huella_correo": "mail:abc"}
    assert isinstance(await _preparar(aceptacion_externa=ext), antiabuso.TerminosPendientes)


async def test_landing_sin_clave_de_cupo_falla_cerrado(antiabuso_mundo) -> None:
    assert isinstance(await _preparar(clave_cupo=None), antiabuso.LimiteDeAltas)


async def test_landing_con_cupo_lleno_se_frena(antiabuso_mundo) -> None:
    antiabuso_mundo.limite = True
    assert isinstance(await _preparar(), antiabuso.LimiteDeAltas)


async def test_landing_un_free_por_persona(antiabuso_mundo) -> None:
    antiabuso_mundo.free_previo = True
    assert isinstance(await _preparar(), antiabuso.FreeNoDisponible)
    assert isinstance(await _preparar(gratis=False), antiabuso.PedidoPreparado)


# ------------------------------------------------------------------ endurecimiento (revisión de seguridad)
@pytest.mark.parametrize(
    "email",
    [
        "x1,yo@dominio.com",
        "a;b@dominio.com",
        "<a@dominio.com>",
        '"a"@dominio.com',
        "ñandú@dominio.com",
        "a@b",
        "a@@b.co",
    ],
)
async def test_un_correo_con_separadores_o_no_ascii_no_pasa(mundo, email: str) -> None:
    r = await _solicitar(mundo, {**BODY, "email": email})
    assert r.status_code == 422 and r.json()["campo"] == "email" and not mundo.correos


async def test_la_landing_anterior_sin_descripcion_sigue_entrando(mundo) -> None:
    cuerpo = {k: v for k, v in BODY.items() if k != "descripcion"}
    r = await _solicitar(mundo, cuerpo)
    assert r.status_code == 202 and mundo.correos


async def test_el_tipo_de_negocio_es_opcional(mundo) -> None:
    cuerpo = {k: v for k, v in BODY.items() if k != "vertical"}
    r = await _solicitar(mundo, cuerpo)
    assert r.status_code == 202 and mundo.correos


@pytest.mark.parametrize("campo", ["nombre", "negocio", "plan_code", "whatsapp"])
async def test_un_valor_que_no_es_texto_no_se_convierte_en_texto(mundo, campo: str) -> None:
    r = await _solicitar(mundo, {**BODY, campo: {"x": 1}})
    assert r.status_code == 422 and not mundo.correos


async def test_los_caracteres_de_control_se_descartan(mundo) -> None:
    r = await _solicitar(mundo, {**BODY, "nombre": "Ana\u0000 Pérez\u0007"})
    assert r.status_code == 202
    guardado = json.loads(next(iter(mundo.redis.data.values())))
    assert guardado["datos"]["nombre"] == "Ana Pérez"


async def test_un_cuerpo_enorme_es_413(mundo) -> None:
    r = await mundo.client.post(
        f"/api/public/altas/{SLUG}",
        content=b"{" + b" " * 20000 + b"}",
        headers={**H, "content-type": "application/json"},
    )
    assert r.status_code == 413


async def test_el_cupo_por_correo_se_cuenta_antes_que_el_diario(
    mundo, monkeypatch: pytest.MonkeyPatch
) -> None:
    claves: list[str] = []

    async def hit(bucket, **_k):
        claves.append(bucket.key)
        return bucket.key.startswith("rl:alta_landing_mail:")

    monkeypatch.setattr(landing.rate_limit, "hit", hit)
    assert (await _solicitar(mundo)).status_code == 429
    assert not any(k.startswith("rl:alta_landing_dia:") for k in claves)


async def test_los_cupos_fallan_cerrado(mundo, monkeypatch: pytest.MonkeyPatch) -> None:
    vistos: list[bool] = []

    async def hit(bucket, **k):
        vistos.append(k.get("fail_closed", False))
        return False

    monkeypatch.setattr(landing.rate_limit, "hit", hit)
    await _solicitar(mundo)
    assert vistos and all(vistos)


async def test_un_fallo_transitorio_repone_el_enlace_del_correo(mundo) -> None:
    await _solicitar(mundo)
    token = _token(mundo)
    mundo.cap.error = SubscriptionError("x", code="limite_de_altas")
    assert (await _confirmar(mundo, token)).status_code == 429
    mundo.cap.error = None
    assert (await _confirmar(mundo, token)).status_code == 200  # el mismo enlace sirve


async def test_un_error_inesperado_da_500_controlado_y_repone_el_enlace(mundo) -> None:
    await _solicitar(mundo)
    token = _token(mundo)

    async def roto(**_k):
        raise RuntimeError("boom")

    mundo.cap.inscribir = roto
    r = await _confirmar(mundo, token)
    assert r.status_code == 500 and r.json()["error"] == "error_interno"
    assert any(k.startswith("alta_landing:solicitud:") for k in mundo.redis.data)


# ------------------------------------------------------------------ auditoría multitenant
async def test_la_solicitud_vive_bajo_la_clave_del_vendedor(mundo) -> None:
    await _solicitar(mundo)
    (clave,) = mundo.redis.data
    assert clave.startswith(f"alta_landing:solicitud:{VENDEDOR}:")


async def test_el_token_de_otro_vendedor_no_consume_la_solicitud(mundo) -> None:
    await _solicitar(mundo)
    clave = next(iter(mundo.redis.data))
    # La clave de otro vendedor no existe: 410 y la solicitud original sigue intacta.
    mundo.redis.data[clave.replace(str(VENDEDOR), str(uuid.uuid4()))] = mundo.redis.data.pop(clave)
    assert (await _confirmar(mundo, _token(mundo))).status_code == 410
    assert len(mundo.redis.data) == 1


async def test_el_cupo_no_cuenta_contra_el_limite_de_slugs_inexistentes(
    mundo, monkeypatch: pytest.MonkeyPatch
) -> None:
    vistos: list[Any] = []

    async def hit(bucket, **k):
        vistos.append(k.get("known_key"))
        return False

    monkeypatch.setattr(landing.rate_limit, "hit", hit)
    await _solicitar(mundo)
    assert vistos and all(k and k.endswith(SLUG) for k in vistos)


# ------------------------------------------------------------------ HU-REF-18: código de referido en el alta
CODIGO = "K7M3PQ2X"


@pytest.fixture
def referidos(mundo, monkeypatch: pytest.MonkeyPatch):
    llamadas: list[dict[str, Any]] = []
    mundo.referido = SimpleNamespace(resultado="registrado", falla=False, llamadas=llamadas)

    async def registrar(*, vendedor, customer_id, codigo):
        llamadas.append({"vendedor": vendedor, "customer_id": customer_id, "codigo": codigo})
        if mundo.referido.falla:
            raise RuntimeError(f"boom {codigo}")
        return mundo.referido.resultado

    monkeypatch.setattr(landing.atribucion, "registrar_desde_alta", registrar)
    return mundo


async def test_el_codigo_solo_se_guarda_normalizado_y_no_se_resuelve_al_solicitar(referidos) -> None:
    r = await _solicitar(referidos, {**BODY, "codigo_referido": "k7m3-pq2x"})
    assert r.status_code == 202 and referidos.referido.llamadas == []
    assert json.loads(referidos.redis.data[next(iter(referidos.redis.data))])["codigo_referido"] == CODIGO


@pytest.mark.parametrize("valor", ["", "no es un codigo", "K7M3PQ20", 12345, {"x": 1}, None])
async def test_un_codigo_mal_formado_se_ignora_sin_422(referidos, valor: Any) -> None:
    r = await _solicitar(referidos, {**BODY, "codigo_referido": valor})
    assert r.status_code == 202
    assert (await _confirmar(referidos, _token(referidos))).json().get("referido") is None
    assert referidos.referido.llamadas == []


@pytest.mark.parametrize(
    ("resultado", "esperado"),
    [("registrado", "registrado"), ("ya_registrado", "registrado"), ("invalido", "no_aplicado"),
     ("limite", "no_aplicado"), ("no_disponible", "no_aplicado")],
)
async def test_confirmar_registra_antes_de_inscribir_y_responde_neutro(referidos, resultado: str, esperado: str) -> None:
    referidos.referido.resultado = resultado
    await _solicitar(referidos, {**BODY, "codigo_referido": CODIGO})
    r = await _confirmar(referidos, _token(referidos))
    assert r.status_code == 200 and r.json()["referido"] == esperado
    (llamada,) = referidos.referido.llamadas
    assert llamada["codigo"] == CODIGO and llamada["vendedor"] == VENDEDOR
    assert referidos.cap.llamadas  # y la inscripción siguió


async def test_sin_codigo_no_hay_registro_ni_clave_referido(referidos) -> None:
    await _solicitar(referidos)
    r = await _confirmar(referidos, _token(referidos))
    assert "referido" not in r.json() and referidos.referido.llamadas == []


async def test_un_fallo_de_referidos_no_frena_la_compra_ni_filtra_el_codigo(referidos, caplog) -> None:
    referidos.referido.falla = True
    await _solicitar(referidos, {**BODY, "codigo_referido": CODIGO})
    r = await _confirmar(referidos, _token(referidos))
    assert r.status_code == 200 and r.json()["referido"] == "no_aplicado"
    assert referidos.cap.llamadas
    assert CODIGO not in caplog.text and CODIGO not in r.text


async def test_el_rechazo_de_la_inscripcion_no_entrega_el_bit_del_referido(referidos) -> None:
    referidos.cap.error = SubscriptionError("x", code="free_no_disponible")
    await _solicitar(referidos, {**BODY, "codigo_referido": CODIGO})
    r = await _confirmar(referidos, _token(referidos))
    assert r.status_code != 200 and "referido" not in r.json()


def test_la_descripcion_se_guarda_recortada_y_sin_vertical_no_falla() -> None:
    from pack_subscriptions.inscripcion import validar_datos

    datos, _ = validar_datos(
        ["nombre", "negocio"],
        {"nombre": "Ana", "negocio": "Aurora", "descripcion": "  Vendo   ropa " + "x" * 600},
        origen="landing",
    )
    assert datos["descripcion"].startswith("Vendo ropa x") and len(datos["descripcion"]) == 500
    assert "vertical" not in datos
