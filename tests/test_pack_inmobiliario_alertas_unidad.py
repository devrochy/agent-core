"""HU-INMO-22 (rápido, sin base de datos): horario de contacto, avisos de marketing declarados, textos y la tool de alertas."""

from __future__ import annotations

import json
import string
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from pack_inmobiliario import busqueda, horario
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.module import AVISOS, InmobiliarioModule

from core.gateway.aviso_registry import (
    CATEGORIA_MARKETING,
    aviso_registry,
    campos_de_clave,
    validar,
)

BOGOTA = ZoneInfo("America/Bogota")
EVENTOS = ("inmobiliario.alerta_coincidencia", "inmobiliario.reenganche_lead")


def _local(anio: int, mes: int, dia: int, hora: int, minuto: int = 0) -> datetime:
    return datetime(anio, mes, dia, hora, minuto, tzinfo=BOGOTA).astimezone(UTC)


# ------------------------------------------------------------------------------------------------ horario de contacto
@pytest.mark.parametrize(
    ("momento", "esperado"),
    [
        (_local(2026, 12, 14, 7, 0), True),  # lunes, abre la ventana
        (_local(2026, 12, 14, 6, 59), False),
        (_local(2026, 12, 14, 18, 59), True),
        (_local(2026, 12, 14, 19, 0), False),  # el `hasta` queda excluido
        (_local(2026, 12, 12, 8, 0), True),  # sábado
        (_local(2026, 12, 12, 15, 0), False),
        (_local(2026, 12, 13, 11, 0), False),  # domingo: nunca
        (_local(2026, 12, 8, 11, 0), False),  # martes festivo (Inmaculada Concepción)
        (_local(2026, 12, 25, 11, 0), False),  # viernes festivo (Navidad)
        (_local(2026, 12, 9, 11, 0), True),  # el día siguiente a un festivo, normal
    ],
)
def test_la_ventana_de_contacto_es_la_legal_de_colombia(momento: datetime, esperado: bool) -> None:
    assert horario.en_horario(momento, BOGOTA) is esperado


def test_la_ventana_se_evalua_en_la_zona_del_negocio_no_en_utc() -> None:
    # Lunes 14 de diciembre 23:00 UTC = 18:00 en Bogotá (dentro) pero 20:00 en Madrid (fuera).
    momento = datetime(2026, 12, 14, 23, 0, tzinfo=UTC)
    assert horario.en_horario(momento, BOGOTA) is True
    assert horario.en_horario(momento, ZoneInfo("Europe/Madrid")) is False


def test_los_festivos_trasladables_pasan_al_lunes_y_los_de_pascua_se_calculan() -> None:
    festivos = horario.festivos_co(2026)
    assert date(2026, 1, 12) in festivos  # Reyes (6 de enero, martes) → lunes 12
    assert date(2026, 4, 2) in festivos and date(2026, 4, 3) in festivos  # jueves y viernes santo
    assert date(2026, 5, 18) in festivos  # Ascensión
    assert date(2026, 7, 20) in festivos and date(2026, 12, 25) in festivos  # fijos


def test_una_zona_invalida_cae_en_bogota() -> None:
    assert horario.zona_valida("Mars/Olympus").key == "America/Bogota"
    assert horario.zona_valida(None).key == "America/Bogota"


# ------------------------------------------------------------------------------------------------ avisos declarados
def _aviso(evento: str):
    return next(a for a in AVISOS if a.evento == evento)


@pytest.mark.parametrize("evento", EVENTOS)
def test_los_avisos_son_de_marketing_con_el_tope_semanal_del_pack_y_validan(evento: str) -> None:
    aviso = _aviso(evento)
    assert aviso.categoria == CATEGORIA_MARKETING and aviso.tope_semanal == "alertas_max_por_semana"
    validar("pack_inmobiliario", aviso, InmobiliarioConfig)  # lanza AvisoInvalido si el contrato no se cumple
    assert InmobiliarioModule.declared_avisos is AVISOS


def test_los_avisos_se_registran_todos_o_ninguno() -> None:
    aviso_registry.registrar("pack_inmobiliario", AVISOS, InmobiliarioConfig)
    assert all(aviso_registry.get(e) is not None for e in EVENTOS)


def test_el_aviso_de_alerta_lleva_solo_titulo_barrio_y_precio() -> None:
    campos = set(_aviso("inmobiliario.alerta_coincidencia").esquema.model_json_schema()["$defs"]["_InmuebleAlerta"]["properties"])
    assert campos == {"titulo", "barrio", "precio"}  # ni dirección ni coordenadas ni código interno


def test_la_clave_de_idempotencia_distingue_perfil_inmueble_y_ciclo() -> None:
    assert campos_de_clave(_aviso("inmobiliario.alerta_coincidencia").clave_idempotencia) == ["perfil_id", "inmueble_id"]
    assert campos_de_clave(_aviso("inmobiliario.reenganche_lead").clave_idempotencia) == ["oportunidad_id", "ciclo"]


# ------------------------------------------------------------------------------------------------ textos al cliente
@pytest.mark.parametrize("campo", ["texto_alerta_coincidencia", "texto_reenganche"])
def test_los_textos_de_marketing_usan_solo_variables_declaradas_y_ofrecen_la_baja(campo: str) -> None:
    info = InmobiliarioConfig.model_fields[campo]
    assert (info.json_schema_extra or {}).get("mensaje") == "whatsapp"  # ADR-0178: texto al cliente editable en el panel
    evento = "inmobiliario.alerta_coincidencia" if "alerta" in campo else "inmobiliario.reenganche_lead"
    usadas = {n for _, n, _, _ in string.Formatter().parse(info.default) if n}
    assert usadas <= set(_aviso(evento).variables)
    assert "BAJA" in info.default  # la baja siempre se ofrece y el core la respeta


def test_los_textos_de_la_tool_son_mensajes_de_whatsapp_editables() -> None:
    for campo in ("texto_alertas_activadas", "texto_alertas_sin_autorizacion", "texto_alertas_desactivadas"):
        assert (InmobiliarioConfig.model_fields[campo].json_schema_extra or {}).get("mensaje") == "whatsapp"


def test_el_tope_y_los_dias_de_reenganche_tienen_defecto_y_limites() -> None:
    cfg = InmobiliarioConfig()
    assert cfg.alertas_max_por_semana == 2 and cfg.dias_reenganche == 14
    with pytest.raises(ValueError):
        InmobiliarioConfig(alertas_max_por_semana=0)
    with pytest.raises(ValueError):
        InmobiliarioConfig(dias_reenganche=3)


# ------------------------------------------------------------------------------------------------ la tool y el cruce
def test_la_tool_de_alertas_no_recibe_ids_y_esta_en_el_catalogo_y_el_flujo() -> None:
    from pack_inmobiliario.skills import BusquedaSkill

    tool = next(t for t in BusquedaSkill().get_tools() if t.name == "inmo_activar_alertas")
    assert set(tool.parameters["properties"]) == {"activar"} and tool.parameters["required"] == ["activar"]
    assert tool.side_effect == "write"
    assert InmobiliarioModule.grupos_de_acciones["inmo_activar_alertas"] == "busqueda"
    flujo = json.loads((Path(__file__).parents[1] / "packages/pack-inmobiliario/flow.json").read_text(encoding="utf-8"))
    buscadores = [d for d in flujo["domains"] if d["id"] == "inventario"] if "domains" in flujo else []
    assert "inmo_activar_alertas" in json.dumps(buscadores or flujo)


def test_el_cruce_usa_los_mismos_filtros_duros_de_la_busqueda_y_acota_por_fecha() -> None:
    from core.shared.tenant import set_current_tenant_id

    set_current_tenant_id(uuid.uuid4())
    try:
        filtros = busqueda.Filtros(operacion="arriendo", tipos=("apartamento",), precio_max=Decimal("2000000"))
        marca = datetime(2026, 12, 12, 10, 0, tzinfo=UTC)
        sql, p = busqueda.construir_consulta(filtros, InmobiliarioConfig(), None, publicados_desde=marca)
        sin_marca, p2 = busqueda.construir_consulta(filtros, InmobiliarioConfig(), None)
    finally:
        set_current_tenant_id(None)
    assert "i.publicado_at > :publicados_desde" in sql and p["publicados_desde"] == marca
    assert "i.estado_comercial = 'publicado'" in sql and "i.tipo = ANY(:tipos)" in sql  # solo lo publicado y del tipo
    assert "publicados_desde" not in sin_marca and "publicados_desde" not in p2  # la búsqueda normal no cambia
