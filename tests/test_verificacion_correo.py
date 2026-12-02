"""Verificación del correo por código en el chat de un negocio vendedor (ADR-0219).

Cubre el estado en Redis, los cupos (sin que los intentos rechazados alarguen el bloqueo de un tercero), las carreras,
el fallo cerrado (Redis, SMTP) y el candado de `sub_inscribir`.
"""

from __future__ import annotations

import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from redis.exceptions import RedisError

from core.config import get_settings
from core.subscriptions import SubscriptionError, sandbox, tools, verificacion_correo

TENANT = uuid.uuid4()
CLIENTE = uuid.uuid4()
OTRO_CLIENTE = uuid.uuid4()
CORREO = "ana@correo.co"


class _Pipeline:
    def __init__(self, redis: FakeRedis) -> None:
        self.redis = redis
        self.ops: list[tuple[str, tuple]] = []

    async def __aenter__(self) -> _Pipeline:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def hincrby(self, key: str, campo: str, n: int) -> _Pipeline:
        self.ops.append(("hincrby", (key, campo, n)))
        return self

    def hgetall(self, key: str) -> _Pipeline:
        self.ops.append(("hgetall", (key,)))
        return self

    def delete(self, key: str) -> _Pipeline:
        self.ops.append(("delete", (key,)))
        return self

    def hset(self, key: str, mapping: dict[str, Any]) -> _Pipeline:
        self.ops.append(("hset", (key, mapping)))
        return self

    def expire(self, key: str, seconds: int) -> _Pipeline:
        self.ops.append(("expire", (key, seconds)))
        return self

    async def execute(self) -> list[Any]:
        self.redis.fallar()
        return [
            getattr(self.redis, f"_{op}")(*args) for op, args in self.ops
        ]  # operaciones síncronas del doble


class FakeRedis:
    """Strings y hashes en memoria; los TTL no vencen solos (los tests borran la clave cuando lo necesitan)."""

    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.caido = False

    def fallar(self) -> None:
        if self.caido:
            raise RedisError("caído")

    async def ping(self) -> bool:
        self.fallar()
        return True

    async def set(
        self, key: str, value: str, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        self.fallar()
        if nx and key in self.strings:
            return None
        self.strings[key] = value
        return True

    async def get(self, key: str) -> str | None:
        self.fallar()
        return self.strings.get(key)

    async def exists(self, key: str) -> int:
        self.fallar()
        return int(key in self.strings or key in self.hashes)

    async def delete(self, key: str) -> int:
        self.fallar()
        existia = key in self.strings or key in self.hashes
        self.strings.pop(key, None)
        self.hashes.pop(key, None)
        return int(existia)

    async def hset(self, key: str, mapping: dict[str, Any]) -> int:
        self.fallar()
        self.hashes.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    async def expire(self, key: str, seconds: int) -> bool:
        self.fallar()
        return key in self.hashes or key in self.strings

    def _delete(self, key: str) -> int:
        existia = key in self.strings or key in self.hashes
        self.strings.pop(key, None)
        self.hashes.pop(key, None)
        return int(existia)

    def _hset(self, key: str, mapping: dict[str, Any]) -> int:
        self.hashes.setdefault(key, {}).update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    def _expire(self, key: str, seconds: int) -> bool:
        return key in self.hashes or key in self.strings

    async def hget(self, key: str, campo: str) -> str | None:
        self.fallar()
        return self.hashes.get(key, {}).get(campo)

    def _hincrby(self, key: str, campo: str, n: int) -> int:
        h = self.hashes.setdefault(key, {})  # como Redis: crea la clave si no existía
        h[campo] = str(int(h.get(campo, "0")) + n)
        return int(h[campo])

    def _hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def pipeline(self, transaction: bool = True) -> _Pipeline:
        return _Pipeline(self)


class Entorno:
    def __init__(self) -> None:
        self.redis = FakeRedis()
        self.correos: list[tuple[str, str, str]] = []
        self.smtp: str = "ok"  # ok | sin_configurar | falla

    def codigo_enviado(self) -> str:
        return re.search(r"\b(\d{6})\b", self.correos[-1][2]).group(1)  # type: ignore[union-attr]


@pytest.fixture
def entorno(monkeypatch: pytest.MonkeyPatch, rl_redis: Any) -> Entorno:
    env = Entorno()
    ajustes = get_settings().model_copy(update={"verificacion_correo_en_chat": True})

    async def _enviar(to: str, subject: str, body: str, html: str | None = None) -> str | None:
        if env.smtp == "falla":
            raise OSError("smtp caído")
        if env.smtp == "sin_configurar":
            return None
        env.correos.append((to, subject, body))
        return "<id>"

    async def _es_vendedor(_tenant: uuid.UUID) -> bool:
        return True

    monkeypatch.setattr(verificacion_correo, "get_settings", lambda: ajustes)
    monkeypatch.setattr(verificacion_correo, "get_redis", lambda: env.redis)
    monkeypatch.setattr(verificacion_correo, "get_current_tenant_id", lambda: TENANT)
    monkeypatch.setattr(verificacion_correo, "send_system_email", _enviar)
    monkeypatch.setattr("core.provisioning.vendedores.es_vendedor", _es_vendedor)
    return env


# ------------------------------------------------------------------ camino feliz y código
async def test_enviar_y_confirmar_deja_verificado_solo_ese_correo_de_ese_cliente(
    entorno: Entorno,
) -> None:
    res = await verificacion_correo.enviar(CLIENTE, CORREO)
    assert (res.estado, res.correo) == ("codigo_enviado", CORREO)
    [(para, asunto, cuerpo)] = entorno.correos
    assert para == CORREO and asunto == "Tu código de verificación de SolversHub"
    assert re.fullmatch(r"\d{6}", entorno.codigo_enviado())
    assert CORREO not in cuerpo  # sin texto del usuario en el correo

    res = await verificacion_correo.confirmar(CLIENTE, entorno.codigo_enviado())
    assert (res.estado, res.correo) == ("verificado", CORREO)
    assert await verificacion_correo.esta_verificado(TENANT, CLIENTE, CORREO)
    assert not await verificacion_correo.esta_verificado(TENANT, CLIENTE, "otra@correo.co")
    assert not await verificacion_correo.esta_verificado(TENANT, OTRO_CLIENTE, CORREO)
    assert not await verificacion_correo.esta_verificado(uuid.uuid4(), CLIENTE, CORREO)


async def test_el_resultado_nunca_trae_el_codigo_ni_el_correo(entorno: Entorno) -> None:
    res = await verificacion_correo.enviar(CLIENTE, CORREO)
    assert res.como_dict() == {"status": "codigo_enviado"}


async def test_codigo_incorrecto_no_verifica(entorno: Entorno) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    mal = "000000" if entorno.codigo_enviado() != "000000" else "111111"
    assert (await verificacion_correo.confirmar(CLIENTE, mal)).estado == "codigo_incorrecto"
    assert not await verificacion_correo.esta_verificado(TENANT, CLIENTE, CORREO)


@pytest.mark.parametrize("codigo", ["", "12345", "1234567", "abcdef", "12 34", None, "١٢٣٤٥٦"])
async def test_codigo_con_otra_forma_es_incorrecto(entorno: Entorno, codigo: Any) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    res = await verificacion_correo.confirmar(CLIENTE, codigo)
    assert res.estado == "codigo_incorrecto"


async def test_cinco_intentos_invalidan_el_codigo_aunque_el_sexto_sea_el_correcto(
    entorno: Entorno,
) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    bueno = entorno.codigo_enviado()
    mal = "000000" if bueno != "000000" else "111111"
    estados = [(await verificacion_correo.confirmar(CLIENTE, mal)).estado for _ in range(5)]
    assert estados == ["codigo_incorrecto"] * 4 + ["demasiados_intentos"]
    assert (await verificacion_correo.confirmar(CLIENTE, bueno)).estado == "codigo_vencido"
    assert not await verificacion_correo.esta_verificado(TENANT, CLIENTE, CORREO)


async def test_sin_pendiente_el_codigo_esta_vencido(entorno: Entorno) -> None:
    assert (await verificacion_correo.confirmar(CLIENTE, "123456")).estado == "codigo_vencido"
    assert not entorno.redis.hashes  # el `hincrby` no deja una clave huérfana


async def test_codigo_ya_usado_no_sirve_otra_vez(entorno: Entorno) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    codigo = entorno.codigo_enviado()
    assert (await verificacion_correo.confirmar(CLIENTE, codigo)).estado == "verificado"
    assert (await verificacion_correo.confirmar(CLIENTE, codigo)).estado == "codigo_vencido"


async def test_el_codigo_de_un_cliente_no_sirve_a_otro(entorno: Entorno) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    assert (
        await verificacion_correo.confirmar(OTRO_CLIENTE, entorno.codigo_enviado())
    ).estado == "codigo_vencido"


# ------------------------------------------------------------------ carreras
async def test_enviar_dos_veces_en_el_mismo_turno_no_invalida_el_primer_codigo(
    entorno: Entorno,
) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    primero = entorno.codigo_enviado()
    res = await verificacion_correo.enviar(CLIENTE, CORREO)
    assert res.estado == "codigo_enviado"
    assert len(entorno.correos) == 1  # no generó ni mandó otro
    assert (await verificacion_correo.confirmar(CLIENTE, primero)).estado == "verificado"


async def test_enviar_a_otro_correo_dentro_de_la_espera_pide_esperar(entorno: Entorno) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    assert (await verificacion_correo.enviar(CLIENTE, "otra@correo.co")).estado == "espera_en_curso"
    assert len(entorno.correos) == 1


async def test_un_codigo_viejo_no_verifica_el_correo_nuevo(entorno: Entorno) -> None:
    await verificacion_correo.enviar(CLIENTE, "a@correo.co")
    codigo_a = entorno.codigo_enviado()
    entorno.redis.strings.pop(f"vercorreo:espera:{TENANT}:{CLIENTE}")  # pasó la espera
    await verificacion_correo.enviar(CLIENTE, "b@correo.co")
    codigo_b = entorno.codigo_enviado()
    if codigo_a == codigo_b:  # 1 en un millón: regenerar para que el test no dependa del azar
        pytest.skip("códigos iguales por azar")
    assert (await verificacion_correo.confirmar(CLIENTE, codigo_a)).estado == "codigo_incorrecto"
    res = await verificacion_correo.confirmar(CLIENTE, codigo_b)
    assert (res.estado, res.correo) == ("verificado", "b@correo.co")
    assert not await verificacion_correo.esta_verificado(TENANT, CLIENTE, "a@correo.co")


# ------------------------------------------------------------------ cupos
def _sin_espera(entorno: Entorno, cliente: uuid.UUID) -> None:
    entorno.redis.strings.pop(f"vercorreo:espera:{TENANT}:{cliente}", None)


async def test_el_cupo_por_correo_suma_clientes_y_no_se_esquiva_con_etiquetas_ni_puntos(
    entorno: Entorno,
) -> None:
    variantes = ["victima@gmail.com", "victima+1@gmail.com", "v.i.c.t.i.m.a@gmail.com"]
    for variante in variantes:
        cliente = uuid.uuid4()
        assert (await verificacion_correo.enviar(cliente, variante)).estado == "codigo_enviado"
    assert len(entorno.correos) == 3
    assert (
        await verificacion_correo.enviar(uuid.uuid4(), "victima+otra@gmail.com")
    ).estado == "limite_alcanzado"
    assert len(entorno.correos) == 3


async def test_los_intentos_rechazados_no_alargan_el_bloqueo_del_correo_de_un_tercero(
    entorno: Entorno, rl_clock: Any
) -> None:
    for _ in range(3):
        await verificacion_correo.enviar(uuid.uuid4(), "victima@correo.co")
    # El atacante insiste cada pocas horas con clientes nuevos: nada sale y nada se suma al cupo del correo.
    for _ in range(4):
        rl_clock.now += 5 * 3600
        assert (
            await verificacion_correo.enviar(uuid.uuid4(), "victima@correo.co")
        ).estado == "limite_alcanzado"
    # 20 h + 1 s después de los envíos reales ya pasaron las 24 h desde el primero: el correo vuelve a estar libre.
    rl_clock.now += 4 * 3600 + 1
    assert (
        await verificacion_correo.enviar(uuid.uuid4(), "victima@correo.co")
    ).estado == "codigo_enviado"


async def test_cupo_por_correo_agotado_y_cupo_diario_dan_el_mismo_codigo(
    entorno: Entorno, monkeypatch: pytest.MonkeyPatch
) -> None:
    ajustes = get_settings().model_copy(
        update={"verificacion_correo_en_chat": True, "verificacion_correo_por_vendedor_dia": 2}
    )
    monkeypatch.setattr(verificacion_correo, "get_settings", lambda: ajustes)
    await verificacion_correo.enviar(uuid.uuid4(), "a@correo.co")
    await verificacion_correo.enviar(uuid.uuid4(), "b@correo.co")
    diario = await verificacion_correo.enviar(uuid.uuid4(), "c@correo.co")
    assert diario.estado == "limite_alcanzado"
    for _ in range(3):
        await verificacion_correo.enviar(uuid.uuid4(), "d@correo.co")
    assert (await verificacion_correo.enviar(uuid.uuid4(), "d@correo.co")).estado == diario.estado


async def test_el_cupo_del_cliente_corta_a_quien_insiste(entorno: Entorno) -> None:
    for i in range(5):
        _sin_espera(entorno, CLIENTE)
        assert (
            await verificacion_correo.enviar(CLIENTE, f"c{i}@correo.co")
        ).estado == "codigo_enviado"
    _sin_espera(entorno, CLIENTE)
    assert (await verificacion_correo.enviar(CLIENTE, "c9@correo.co")).estado == "limite_alcanzado"


async def test_el_cupo_es_por_negocio(entorno: Entorno, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(3):
        await verificacion_correo.enviar(uuid.uuid4(), CORREO)
    assert (await verificacion_correo.enviar(uuid.uuid4(), CORREO)).estado == "limite_alcanzado"
    monkeypatch.setattr(verificacion_correo, "get_current_tenant_id", lambda: uuid.uuid4())
    assert (await verificacion_correo.enviar(uuid.uuid4(), CORREO)).estado == "codigo_enviado"


# ------------------------------------------------------------------ falla cerrado
async def test_sin_redis_no_se_envia_nada(entorno: Entorno) -> None:
    entorno.redis.caido = True
    assert (
        await verificacion_correo.enviar(CLIENTE, CORREO)
    ).estado == "verificacion_no_disponible"
    assert not entorno.correos
    assert (
        await verificacion_correo.confirmar(CLIENTE, "123456")
    ).estado == "verificacion_no_disponible"
    with pytest.raises(verificacion_correo.VerificacionNoDisponible):
        await verificacion_correo.esta_verificado(TENANT, CLIENTE, CORREO)


async def test_sin_smtp_de_sistema_no_queda_nada_pendiente(entorno: Entorno) -> None:
    entorno.smtp = "sin_configurar"
    assert (
        await verificacion_correo.enviar(CLIENTE, CORREO)
    ).estado == "verificacion_no_disponible"
    assert (await verificacion_correo.confirmar(CLIENTE, "123456")).estado == "codigo_vencido"
    assert f"vercorreo:espera:{TENANT}:{CLIENTE}" not in entorno.redis.strings


async def test_si_el_envio_falla_no_queda_pendiente_ni_gasta_el_cupo_del_correo(
    entorno: Entorno,
) -> None:
    entorno.smtp = "falla"
    for _ in range(5):
        assert (
            await verificacion_correo.enviar(uuid.uuid4(), "victima@correo.co")
        ).estado == "verificacion_no_disponible"
    entorno.smtp = "ok"
    assert (
        await verificacion_correo.enviar(uuid.uuid4(), "victima@correo.co")
    ).estado == "codigo_enviado"


@pytest.mark.parametrize(
    "correo", ["", "no-es-correo", "a@b", "a b@correo.co", None, "a@correo.co, b@correo.co"]
)
async def test_correo_invalido(entorno: Entorno, correo: Any) -> None:
    assert (await verificacion_correo.enviar(CLIENTE, correo)).estado == "correo_invalido"
    assert not entorno.correos


async def test_fuera_de_un_vendedor_o_con_la_bandera_apagada_no_hace_nada(
    entorno: Entorno, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_es(_tenant: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr("core.provisioning.vendedores.es_vendedor", _no_es)
    assert (await verificacion_correo.enviar(CLIENTE, CORREO)).estado == "no_aplica"
    assert (await verificacion_correo.confirmar(CLIENTE, "123456")).estado == "no_aplica"
    assert not entorno.correos and not entorno.redis.strings

    apagada = get_settings().model_copy(update={"verificacion_correo_en_chat": False})
    monkeypatch.setattr(verificacion_correo, "get_settings", lambda: apagada)
    assert not await verificacion_correo.aplica(TENANT)


# ------------------------------------------------------------------ el candado de sub_inscribir
class _Ctx:
    customer_id = CLIENTE
    conversation_id = uuid.uuid4()
    channel = "web"


@pytest.fixture
def candado(entorno: Entorno, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    estado: dict[str, Any] = {"pide_email": True}

    async def _cotizacion(_ctx: Any, _plan: str, _promo: Any = None) -> dict[str, Any]:
        return {"pide_email": estado["pide_email"]}

    monkeypatch.setattr(tools, "get_current_tenant_id", lambda: TENANT)
    monkeypatch.setattr(tools, "cotizacion_de_inscripcion", _cotizacion)
    return estado


async def _exigir(datos: dict[str, Any]) -> None:
    await tools._exigir_correo_verificado(_Ctx(), datos, "PLAN", None)  # type: ignore[arg-type]


async def test_candado_rechaza_un_correo_sin_verificar(candado: dict[str, Any]) -> None:
    with pytest.raises(SubscriptionError) as exc:
        await _exigir({"email": CORREO, "nombre": "Ana"})
    assert exc.value.code == "correo_sin_verificar"


async def test_candado_deja_pasar_el_correo_verificado(
    entorno: Entorno, candado: dict[str, Any]
) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    await verificacion_correo.confirmar(CLIENTE, entorno.codigo_enviado())
    datos = {"email": f"  {CORREO.upper()} ", "nombre": "Ana"}
    await _exigir(datos)
    assert datos["email"].strip().lower() == CORREO  # no se tocó


async def test_cambiar_de_correo_despues_de_verificar_exige_verificar_el_nuevo(
    entorno: Entorno, candado: dict[str, Any]
) -> None:
    await verificacion_correo.enviar(CLIENTE, CORREO)
    await verificacion_correo.confirmar(CLIENTE, entorno.codigo_enviado())
    with pytest.raises(SubscriptionError) as exc:
        await _exigir({"email": "otro@correo.co"})
    assert exc.value.code == "correo_sin_verificar"


async def test_un_correo_con_forma_invalida_no_se_puede_verificar(candado: dict[str, Any]) -> None:
    with pytest.raises(SubscriptionError) as exc:
        await _exigir({"email": "no-es-un-correo"})
    assert exc.value.code == "correo_sin_verificar"


async def test_si_el_plan_no_pide_correo_el_correo_sin_verificar_se_descarta(
    candado: dict[str, Any],
) -> None:
    candado["pide_email"] = False
    datos = {"email": CORREO, "nombre": "Ana"}
    await _exigir(datos)
    assert datos == {"nombre": "Ana"}


async def test_sin_correo_en_los_datos_el_candado_no_hace_nada(candado: dict[str, Any]) -> None:
    datos = {"nombre": "Ana", "email": "  "}
    await _exigir(datos)
    assert datos == {"nombre": "Ana", "email": "  "}


async def test_candado_sin_redis_falla_cerrado_con_otro_codigo(
    entorno: Entorno, candado: dict[str, Any]
) -> None:
    entorno.redis.caido = True
    with pytest.raises(SubscriptionError) as exc:
        await _exigir({"email": CORREO})
    assert exc.value.code == "verificacion_no_disponible"


async def test_candado_apagado_o_fuera_de_un_vendedor_no_cambia_nada(
    candado: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _no_es(_tenant: uuid.UUID) -> bool:
        return False

    monkeypatch.setattr("core.provisioning.vendedores.es_vendedor", _no_es)
    datos = {"email": CORREO}
    await _exigir(datos)
    assert datos == {"email": CORREO}


# ------------------------------------------------------------------ cotización, tool y simulación
class _Cap:
    async def cotizar_inscripcion(self, *_a: Any, **_k: Any) -> dict[str, Any]:
        return {"total_primer_cargo": 10, "datos_requeridos": ["nombre", "email"]}


async def test_la_cotizacion_dice_si_hay_que_verificar_el_correo(
    entorno: Entorno, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _cap(_ctx: Any) -> _Cap:
        return _Cap()

    monkeypatch.setattr(tools, "_inscripcion", _cap)
    monkeypatch.setattr(tools, "get_current_tenant_id", lambda: TENANT)
    cot = await tools.cotizacion_de_inscripcion(_Ctx(), "PLAN")  # type: ignore[arg-type]
    assert cot["pide_email"] is True and cot["pide_verificar_correo"] is True

    apagada = get_settings().model_copy(update={"verificacion_correo_en_chat": False})
    monkeypatch.setattr(verificacion_correo, "get_settings", lambda: apagada)
    cot = await tools.cotizacion_de_inscripcion(_Ctx(), "PLAN")  # type: ignore[arg-type]
    assert cot["pide_verificar_correo"] is False


async def test_la_tool_despacha_y_solo_devuelve_un_estado(entorno: Entorno) -> None:
    skill = tools.SubscriptionSkill()
    assert await skill.verificar_correo({"accion": "enviar", "email": CORREO}, _Ctx()) == {
        "status": "codigo_enviado"
    }  # type: ignore[arg-type]
    res = await skill.verificar_correo(
        {"accion": "confirmar", "codigo": entorno.codigo_enviado()}, _Ctx()
    )  # type: ignore[arg-type]
    assert res == {"status": "verificado", "correo_verificado": True}
    assert "error" in await skill.verificar_correo({"accion": "borrar"}, _Ctx())  # type: ignore[arg-type]


def test_la_tool_es_solo_del_procedimiento_y_declara_su_efecto() -> None:
    assert "sub_verificar_correo" in tools.SOLO_PROCEDIMIENTO

    async def _si(_tipos: set[str]) -> bool:
        return True

    [tool] = [
        t
        for t in tools.SubscriptionSkill()._tools_de_inscripcion(_si)
        if t.name == "sub_verificar_correo"
    ]
    assert tool.side_effect == "write" and tool.side_effects is True
    assert tool.simular is sandbox.simular_verificar_correo
    assert tool.parameters["properties"]["accion"]["enum"] == ["enviar", "confirmar"]


async def test_en_la_prueba_no_sale_correo_y_un_codigo_fijo_verifica() -> None:
    assert await sandbox.simular_verificar_correo(
        {"accion": "enviar", "email": CORREO}, _Ctx()
    ) == {"status": "codigo_enviado"}  # type: ignore[arg-type]
    assert await sandbox.simular_verificar_correo(
        {"accion": "confirmar", "codigo": "000000"}, _Ctx()
    ) == {"status": "verificado"}  # type: ignore[arg-type]
    assert await sandbox.simular_verificar_correo(
        {"accion": "confirmar", "codigo": "123456"}, _Ctx()
    ) == {"status": "codigo_incorrecto"}  # type: ignore[arg-type]


def test_solo_sub_inscribir_inscribe_con_origen_agente() -> None:
    """`capability.inscribir` tiene `origen="agente"` por defecto: un llamador nuevo que lo omita se saltaría el candado
    (ADR-0219 §7). Si este test falla, el llamador nuevo tiene que pasar por `_exigir_correo_verificado`."""
    raiz = Path(__file__).resolve().parents[1]
    usos = [
        str(p.relative_to(raiz))
        for carpeta in ("core", "packages")
        for p in (raiz / carpeta).rglob("*.py")
        if re.search(r'origen\s*=\s*"agente"', p.read_text(encoding="utf-8"))
    ]
    assert usos == ["core/subscriptions/tools.py"]


@pytest.mark.parametrize("correo", ['"ana"@correo.co', "ana@correo.co."])
async def test_correos_con_comillas_o_punto_final_no_se_aceptan(
    entorno: Entorno, correo: str
) -> None:
    # Llegan al mismo buzón pero `normalizar_correo` no los unifica: cada uno tendría su propio cupo.
    resultado = await verificacion_correo.enviar(CLIENTE, correo)
    assert resultado.estado == verificacion_correo.CORREO_INVALIDO
    assert entorno.correos == []


async def test_un_envio_en_curso_del_mismo_correo_bloquea_a_otro_cliente(entorno: Entorno) -> None:
    # El cerrojo por correo evita que varias conversaciones simultáneas pasen el cupo antes de que el primer envío cuente.
    from core.provisioning.antiabuso import huella_de_correo_normalizado
    from core.security import rate_limit

    assert await rate_limit.acquire_slot(
        f"vercorreo:cerrojo:{TENANT}:{huella_de_correo_normalizado(CORREO)}", 45, name="test"
    )
    resultado = await verificacion_correo.enviar(OTRO_CLIENTE, CORREO)
    assert resultado.estado == verificacion_correo.LIMITE_ALCANZADO
    assert entorno.correos == []
    assert f"vercorreo:espera:{TENANT}:{OTRO_CLIENTE}" not in entorno.redis.strings


async def test_el_cerrojo_se_libera_tras_enviar(entorno: Entorno) -> None:
    from core.provisioning.antiabuso import huella_de_correo_normalizado
    from core.security import rate_limit

    await verificacion_correo.enviar(CLIENTE, CORREO)
    # Si quedara tomado, este segundo intento (otro cliente) no podría adquirirlo.
    assert await rate_limit.acquire_slot(
        f"vercorreo:cerrojo:{TENANT}:{huella_de_correo_normalizado(CORREO)}", 45, name="test"
    )
