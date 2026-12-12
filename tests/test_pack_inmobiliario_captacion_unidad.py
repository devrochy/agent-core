"""Captación por conversación (HU-INMO-18): validación pura, lo que falta, lo que ve el modelo y las tools. Sin base de datos."""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from pack_inmobiliario import captacion_chat, skills_captacion
from pack_inmobiliario.config import InmobiliarioConfig


def _cap(datos: dict[str, Any] | None = None, fotos: int = 0) -> Any:
    return SimpleNamespace(datos=datos or {}, fotos=[f"k{n}" for n in range(fotos)], validaciones={})


def _completa(**kw: Any) -> dict[str, Any]:
    base = {"operacion": "arriendo", "tipo": "apartamento", "lat": 5.07, "lng": -75.52, "canon_mensual": 1_500_000, "area_privada_m2": 60}
    return {**base, **kw}


def test_solo_pasan_los_campos_del_propietario_con_su_tipo() -> None:
    validos, invalidos = captacion_chat.limpiar_datos(
        {"operacion": "venta", "tipo": " Casa ", "habitaciones": 3, "banos": 2.5, "precio_venta": 350_000_000.0, "estrato": 4},
        InmobiliarioConfig(),
    )
    assert validos == {"operacion": "venta", "tipo": "casa", "habitaciones": 3, "banos": 2.5, "precio_venta": 350_000_000, "estrato": 4}
    assert invalidos == {}


@pytest.mark.parametrize(
    "campo",
    ["lat", "lng", "estado", "asesor_admin_id", "propietario_customer_id", "tenant_id", "id", "fotos", "zona_id", "ubicacion_fuente"],
)
def test_lo_que_dicta_el_servidor_nunca_lo_fija_el_modelo(campo: str) -> None:
    validos, invalidos = captacion_chat.limpiar_datos({campo: "x"}, InmobiliarioConfig())
    assert validos == {}
    assert invalidos == {campo: "campo no permitido"}


def test_valores_fuera_de_rango_o_de_tipo_se_rechazan_y_se_dicen() -> None:
    validos, invalidos = captacion_chat.limpiar_datos(
        {
            "operacion": "permuta",
            "tipo": "castillo",
            "estrato": 9,
            "habitaciones": 2.5,
            "precio_venta": -1,
            "canon_mensual": "mucho",
            "caracteristicas": ["helipuerto"],
            "titulo": "  ",
            "area_privada_m2": None,
            "banos": True,
        },
        InmobiliarioConfig(),
    )
    assert validos == {}
    assert set(invalidos) == {
        "operacion", "tipo", "estrato", "habitaciones", "precio_venta", "canon_mensual", "caracteristicas", "titulo",
        "area_privada_m2", "banos",
    }


def test_los_textos_se_normalizan_y_se_acotan() -> None:
    validos, _ = captacion_chat.limpiar_datos({"titulo": "  Casa \n bonita  ", "descripcion": "x" * 5000}, InmobiliarioConfig())
    assert validos["titulo"] == "Casa bonita"
    assert len(validos["descripcion"]) == 2000


def test_el_tipo_se_valida_contra_la_configuracion_del_negocio() -> None:
    config = InmobiliarioConfig(tipos_inmueble=["bodega"])
    assert captacion_chat.limpiar_datos({"tipo": "bodega"}, config)[0] == {"tipo": "bodega"}
    assert "tipo" in captacion_chat.limpiar_datos({"tipo": "casa"}, config)[1]


def test_una_captacion_completa_no_tiene_faltantes() -> None:
    assert captacion_chat.faltantes(_cap(_completa(), fotos=3), InmobiliarioConfig()) == []


def test_faltantes_segun_la_operacion_y_las_fotos_minimas() -> None:
    config = InmobiliarioConfig(fotos_minimas=3)
    assert captacion_chat.faltantes(_cap({}, fotos=1), config) == [
        "operacion", "tipo", "ubicacion", "area", "fotos (mínimo 3, van 1)",
    ]
    ambas = _cap(_completa(operacion="venta_arriendo"), fotos=3)
    assert captacion_chat.faltantes(ambas, config) == ["precio_venta"]
    venta = _cap(_completa(operacion="venta", precio_venta=300_000_000), fotos=3)
    assert captacion_chat.faltantes(venta, config) == []
    sin_precio = _cap(_completa(operacion="venta"), fotos=3)
    assert captacion_chat.faltantes(sin_precio, config) == ["precio_venta"]


def test_el_modelo_nunca_ve_coordenadas_ni_llaves_de_archivo() -> None:
    cap = _cap(_completa(barrio_texto="Chipre", ubicacion_fuente="pin", direccion="Cra 23 # 45-67"), fotos=2)
    visto = captacion_chat.resumen_para_el_modelo(cap, InmobiliarioConfig())
    assert "lat" not in visto["datos"] and "lng" not in visto["datos"]
    assert "ubicacion_fuente" not in visto["datos"]
    assert visto["datos"]["barrio_texto"] == "Chipre"
    assert visto["ubicacion_confirmada"] is True
    assert visto["fotos"] == 2
    assert "k0" not in str(visto)


def test_la_distancia_de_duplicado_sale_de_la_configuracion() -> None:
    assert InmobiliarioConfig().distancia_duplicado_m == 30
    assert InmobiliarioConfig().formulario_activo is False
    assert "distancia_m" in inspect.signature(captacion_chat.captaciones.posibles_duplicados).parameters


def test_las_tres_tools_existen_y_ninguna_acepta_ubicacion_ni_archivos_del_modelo() -> None:
    tools = {t.name: t for t in skills_captacion.CaptacionSkill().get_tools()}
    assert set(tools) == {"inmo_iniciar_captacion", "inmo_actualizar_captacion", "inmo_enviar_captacion"}
    datos = tools["inmo_actualizar_captacion"].parameters["properties"]["datos"]["properties"]
    assert not {"lat", "lng", "fotos", "estado", "asesor_admin_id", "zona_id"} & set(datos)
    assert set(datos) == captacion_chat.CAMPOS_DEL_PROPIETARIO
    assert all(t.side_effects and t.simular is not None for t in tools.values())
    assert tools["inmo_enviar_captacion"].sensible is True


@pytest.mark.asyncio
async def test_en_la_prueba_del_panel_no_se_crea_ni_se_envia_nada() -> None:
    ctx = SimpleNamespace(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key="k")
    resultado = await skills_captacion.simular({}, ctx)  # type: ignore[arg-type]
    assert resultado["estado"] == "simulado"


class _Sesion:
    """Sesión mínima: `registrar` solo usa `add` y `flush`; `ultima_fila` se sustituye en cada prueba."""

    def __init__(self) -> None:
        self.filas: list[Any] = []

    def add(self, fila: Any) -> None:
        self.filas.append(fila)

    async def flush(self) -> None:
        return None


@pytest.mark.asyncio
async def test_mostrar_el_aviso_deja_una_sola_fila_informado_por_conversacion(monkeypatch: pytest.MonkeyPatch) -> None:
    from core import consentimiento
    from core.datos_cliente import aviso as aviso_mod
    from core.datos_cliente import aviso_chat

    sesion = _Sesion()

    async def ultima(_s: Any, _t: Any, _c: Any) -> Any:
        return sesion.filas[-1] if sesion.filas else None

    async def bloquear(_s: Any, _t: Any, _c: Any) -> Any:
        return object()

    monkeypatch.setattr(consentimiento, "ultima_fila", ultima)
    monkeypatch.setattr(aviso_chat.facts, "_bloquear_cliente", bloquear)
    aviso = aviso_mod.Aviso(activo=True, texto="Aviso", version="v1", es_borrador=False)
    tenant, cliente, conversacion = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await aviso_chat.mostrar_aviso_pendiente(sesion, tenant, conversacion, cliente, aviso)
    await aviso_chat.mostrar_aviso_pendiente(sesion, tenant, conversacion, cliente, aviso)
    assert len(sesion.filas) == 1
    assert sesion.filas[0].estado == consentimiento.INFORMADO
    assert sesion.filas[0].evidencia == f"conversacion:{conversacion}"
    # Otra conversación necesita su propia fila: `responder` exige que la evidencia sea la de la conversación en curso.
    await aviso_chat.mostrar_aviso_pendiente(sesion, tenant, uuid.uuid4(), cliente, aviso)
    assert len(sesion.filas) == 2
