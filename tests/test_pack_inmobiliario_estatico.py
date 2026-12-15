"""HU-INMO-10 · contrato estático del pack inmobiliario (sin base de datos).

- El pack se detecta, no declara tipo de agente y expone su configuración.
- La migración cumple las reglas de aislamiento del diseño: RLS forzada con `nullif`, grants sin DELETE, y todo UNIQUE,
  PK compuesta e índice empieza por `tenant_id`.
- El código del pack no lee `os.environ` ni `self.config`, no guarda datos de un negocio en cachés de módulo y no importa
  de otro pack (invariantes 5 y 6).
- El seed del piloto es determinista y respeta la forma pedida: 250 inmuebles (180 arriendo y 70 venta).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

RAIZ = Path(__file__).resolve().parents[1] / "packages" / "pack-inmobiliario"
PACK = RAIZ / "pack_inmobiliario"
MIGRACION = RAIZ / "alembic" / "versions" / "0001_inventario.py"


def test_el_pack_se_detecta_y_su_config_es_valida() -> None:
    from pack_inmobiliario.config import InmobiliarioConfig

    from core.plugin_manager import plugin_manager

    modulo = next(m for m in plugin_manager.scan() if str(m.id) == "pack_inmobiliario")
    assert modulo.config_schema is InmobiliarioConfig
    assert modulo.tipo == "especialidad"  # HU-INMO-43: declara el tipo `inmobiliaria`
    assert modulo.requires_config is False
    config = InmobiliarioConfig()
    assert config.revelar_direccion == "tras_agendar"
    assert "apartamento" in config.tipos_inmueble
    with pytest.raises(ValueError):
        InmobiliarioConfig(revelar_direccion="a_veces")  # type: ignore[arg-type]


def test_el_catalogo_de_procedimientos_sigue_valido_con_el_pack_nuevo() -> None:
    from core.kernel.procedures.catalogo import validar_catalogo
    from core.plugin_manager import plugin_manager

    assert validar_catalogo(plugin_manager.scan()) == []


def test_las_tres_tablas_tienen_pk_compuesta_con_tenant_id_primero() -> None:
    texto = MIGRACION.read_text()
    assert texto.count('sa.PrimaryKeyConstraint("tenant_id", "id")') == 3
    assert "primary_key=True" not in texto


def _migraciones() -> list[Path]:
    return sorted((RAIZ / "alembic" / "versions").glob("*.py"))


def test_las_migraciones_del_pack_forman_una_sola_cadena_con_una_sola_cabeza() -> None:
    """Genérico a propósito: cada HU del pack suma su migración y este test no se toca."""
    revisiones: dict[str, str | None] = {}
    for ruta in _migraciones():
        texto = ruta.read_text()
        actual = re.search(r'^revision = "(\w+)"', texto, re.M)
        previa = re.search(r'^down_revision = (None|"(\w+)")', texto, re.M)
        assert actual and previa, ruta.name
        revisiones[actual.group(1)] = previa.group(2)
    assert "pack_inmobiliario_0001" in revisiones and revisiones["pack_inmobiliario_0001"] is None
    padres = {p for p in revisiones.values() if p is not None}
    assert padres <= set(revisiones), "una migración apunta a una revisión que no existe"
    assert len(padres) == len(revisiones) - 1, "dos migraciones comparten el mismo padre (rama)"
    assert [r for r in revisiones if r not in padres] and len([r for r in revisiones if r not in padres]) == 1


def test_la_migracion_crea_las_extensiones_sin_depender_de_otro_pack() -> None:
    texto = MIGRACION.read_text()
    for extension in ("postgis", "btree_gist", "btree_gin", "pg_trgm", "unaccent"):
        assert f"CREATE EXTENSION IF NOT EXISTS {extension}" in texto or extension in texto
    assert "IMMUTABLE" in texto


def test_cada_tabla_trae_rls_forzada_policy_con_nullif_y_grants_sin_delete() -> None:
    texto = MIGRACION.read_text()
    tablas = re.findall(r'^(?:INMUEBLES|MEDIOS|ASESORES) = "(pack_inmobiliario_\w+)"', texto, re.M)
    assert len(tablas) == 3
    assert texto.count("_rls(") == 1 + 3, "una definición y una llamada por tabla"
    for llamada in ("_rls(INMUEBLES)", "_rls(MEDIOS)", "_rls(ASESORES)"):
        assert llamada in texto, llamada
    assert "FORCE ROW LEVEL SECURITY" in texto
    assert "nullif(current_setting('app.tenant_id', true), '')::uuid" in texto
    assert "USING (tenant_id = {RLS}) WITH CHECK (tenant_id = {RLS})" in texto
    assert "GRANT SELECT, INSERT, UPDATE ON" in texto
    assert not re.search(r"^\s*GRANT[^;\n]*DELETE", texto, re.I | re.M)


def test_todo_unique_e_indice_de_toda_migracion_empieza_por_tenant_id() -> None:
    for ruta in _migraciones():
        _revisar_tenant_primero(ruta.read_text(), minimo=13 if ruta == MIGRACION else (4 if "op.create_table" in ruta.read_text() else 0))


def _revisar_tenant_primero(texto: str, minimo: int) -> None:
    arbol = ast.parse(texto)
    revisados = 0
    for nodo in ast.walk(arbol):
        if not isinstance(nodo, ast.Call):
            continue
        nombre = ast.unparse(nodo.func)
        if nombre == "sa.PrimaryKeyConstraint":
            assert ast.literal_eval(nodo.args[0]) == "tenant_id", ast.unparse(nodo)  # `cercanias`: (tenant, inmueble, cat.)
            revisados += 1
        elif nombre == "sa.UniqueConstraint":
            assert ast.literal_eval(nodo.args[0]) == "tenant_id", ast.unparse(nodo)
            revisados += 1
        elif nombre == "op.create_index":
            columnas = ast.literal_eval(nodo.args[2])
            assert columnas[0] == "tenant_id", ast.unparse(nodo)
            revisados += 1
        elif nombre == "sa.ForeignKeyConstraint":
            assert ast.literal_eval(nodo.args[0])[0] == "tenant_id", ast.unparse(nodo)
            revisados += 1
    assert revisados >= minimo
    # Los índices GIST/GIN van por SQL (btree_gist/btree_gin): también compuestos con `tenant_id` al frente.
    for definicion in re.findall(r"USING (?:gist|gin) \(([^)]*)\)", texto):
        assert definicion.startswith("tenant_id"), definicion


def test_los_unicos_de_negocio_son_parciales_para_no_bloquear_el_borrado_logico() -> None:
    texto = MIGRACION.read_text()
    for nombre in ("codigo", "admin"):
        bloque = re.search(rf'"uq_pack_inmobiliario_\w*{nombre}"[\s\S]*?\)\n', texto)
        assert bloque and "deleted_at IS NULL" in bloque.group(0), nombre


def _fuentes() -> list[Path]:
    return sorted(PACK.rglob("*.py"))


def test_el_codigo_del_pack_respeta_las_invariantes() -> None:
    assert _fuentes()
    for ruta in _fuentes():
        arbol = ast.parse(ruta.read_text())
        for nodo in ast.walk(arbol):
            if isinstance(nodo, ast.Attribute):
                assert not (
                    isinstance(nodo.value, ast.Name) and nodo.value.id == "self" and nodo.attr == "config"
                ), f"{ruta.name}:{nodo.lineno}: usa self.config"
                assert not (
                    isinstance(nodo.value, ast.Name) and nodo.value.id == "os" and nodo.attr in {"environ", "getenv"}
                ), f"{ruta.name}:{nodo.lineno}: lee el entorno"
            if isinstance(nodo, ast.ImportFrom) and nodo.module:
                assert nodo.module != "core.config", f"{ruta.name}:{nodo.lineno}: importa la configuración global"
                assert not re.match(r"pack_(?!inmobiliario)\w+", nodo.module), f"{ruta.name}:{nodo.lineno}: importa otro pack"
            if isinstance(nodo, ast.Import):
                for alias in nodo.names:
                    assert not re.match(r"pack_(?!inmobiliario)\w+", alias.name), f"{ruta.name}: importa otro pack"
            if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for deco in nodo.decorator_list:
                    nombre = ast.unparse(deco)
                    assert "lru_cache" not in nombre and nombre not in {"cache", "functools.cache"}, (
                        f"{ruta.name}:{nodo.lineno}: caché de módulo"
                    )


def test_el_pack_no_tiene_borrado_fisico() -> None:
    for ruta in _fuentes():
        arbol = ast.parse(ruta.read_text())
        for nodo in ast.walk(arbol):
            # `@router.delete(...)` es la ruta HTTP (el servicio hace borrado lógico); lo que se prohíbe es `session.delete`.
            if isinstance(nodo, ast.Attribute) and nodo.attr == "delete" and not (
                isinstance(nodo.value, ast.Name) and nodo.value.id == "router"
            ):
                pytest.fail(f"{ruta.name}:{nodo.lineno}: borrado físico")
            if isinstance(nodo, ast.ImportFrom) and nodo.module and nodo.module.startswith("sqlalchemy"):
                assert "delete" not in {a.name for a in nodo.names}, f"{ruta.name}:{nodo.lineno}: importa delete"
        assert not re.search(r"\bDELETE\s+FROM\b", ruta.read_text(), re.I), ruta.name


def test_el_seed_del_piloto_es_determinista_y_tiene_la_forma_pedida() -> None:
    import random

    from pack_inmobiliario import seed

    def generar() -> list[dict[str, object]]:
        rng = random.Random(28)
        return [seed._generar(rng, n, "arriendo") for n in range(1, seed.TOTAL_ARRIENDO + 1)] + [
            seed._generar(rng, seed.TOTAL_ARRIENDO + n, "venta") for n in range(1, seed.TOTAL_VENTA + 1)
        ]

    filas = generar()
    assert filas == generar()
    assert len(filas) == 250
    assert Counter(f["operacion"] for f in filas) == {"arriendo": 180, "venta": 70}
    assert len({f["codigo"] for f in filas}) == 250
    for f in filas:
        assert (f["operacion"] == "arriendo") == ("canon_mensual" in f)  # cada operación trae su precio
        assert 4.9 < f["lat"] < 5.2 and -75.7 < f["lng"] < -75.3, f["codigo"]  # Manizales
    assert {f["ciudad"] for f in filas} == {"Manizales"}


async def test_seed_data_ignora_los_datos_que_no_son_del_piloto() -> None:
    import uuid

    from pack_inmobiliario.module import InmobiliarioModule

    assert await InmobiliarioModule().seed_data(uuid.uuid4(), {}) == []


# ------------------------------------------------------------------------------------------------ HU-INMO-13
MIGRACION_POIS = RAIZ / "alembic" / "versions" / "0005_pois_y_cercanias.py"


def test_la_migracion_de_pois_trae_rls_forzada_policy_y_grants_sin_delete() -> None:
    texto = MIGRACION_POIS.read_text()
    assert "_rls(POIS)" in texto and "_rls(CERCANIAS)" in texto
    assert "FORCE ROW LEVEL SECURITY" in texto
    assert "nullif(current_setting('app.tenant_id', true), '')::uuid" in texto
    assert "GRANT SELECT, INSERT, UPDATE ON" in texto
    assert not re.search(r"^\s*GRANT[^;\n]*DELETE", texto, re.I | re.M)
    # La FK compuesta empieza por tenant_id (una cercanía nunca apunta a un punto de otro negocio).
    assert texto.count("sa.ForeignKeyConstraint") == 2 and '["tenant_id", "poi_id"]' in texto
    # El único del refresco es parcial: lo retirado (`deleted_at`) deja reutilizar el `fuente_id`.
    bloque = re.search(r'"uq_pack_inmobiliario_pois_fuente"[\s\S]*?\)\n', texto)
    assert bloque and "deleted_at IS NULL" in bloque.group(0)


def test_la_unica_salida_a_red_es_overpass_y_coincide_en_codigo_manifest_y_modulo() -> None:
    import tomllib

    from pack_inmobiliario import cercanias
    from pack_inmobiliario.module import InmobiliarioModule

    manifiesto = tomllib.loads((RAIZ / "pyproject.toml").read_text())["tool"]["agent_core"]["plugin"]["network"]
    assert tuple(manifiesto) == cercanias.NETWORK == InmobiliarioModule.network_allowlist == ("overpass-api.de",)
    assert cercanias.OVERPASS_URL.startswith("https://overpass-api.de/")


def test_los_crons_del_pack_estan_en_el_catalogo_con_su_horario() -> None:
    import pack_inmobiliario.jobs  # noqa: F401

    from core.tasks.celery_app import celery
    from core.tasks.cron_catalog import CATALOGO

    for nombre, horario in (
        ("pack_inmobiliario.recalcular_cercanias", "30 7 * * *"),
        ("pack_inmobiliario.refrescar_pois", "0 8 * * *"),
    ):
        assert CATALOGO[nombre].default == horario
        assert nombre in celery.conf.beat_schedule


def _overpass() -> dict:
    return {
        "elements": [
            {"type": "node", "id": 1, "lat": 5.06, "lon": -75.5, "tags": {"amenity": "school", "name": "Colegio Uno"}},
            {"type": "way", "id": 2, "center": {"lat": 5.07, "lon": -75.51}, "tags": {"leisure": "park"}},
            {"type": "node", "id": 3, "lat": 5.08, "lon": -75.52, "tags": {"aerialway": "station", "name": "Cable"}},
            {"type": "node", "id": 4, "lat": 5.08, "lon": -75.52, "tags": {"shop": "bakery"}},  # no es de interés
            {"type": "node", "id": 5, "lat": 99.0, "lon": -75.52, "tags": {"amenity": "school"}},  # coordenada inválida
            {"type": "way", "id": 6, "tags": {"amenity": "hospital"}},  # vía sin centro
            {"type": "node", "id": 1, "lat": 5.06, "lon": -75.5, "tags": {"amenity": "school", "name": "Colegio Uno"}},
            "basura",
        ]
    }


def test_el_parser_de_overpass_clasifica_deduplica_y_descarta_lo_invalido() -> None:
    from pack_inmobiliario import cercanias

    pois = {p.fuente_id: p for p in cercanias.parsear_overpass(_overpass())}
    assert set(pois) == {"node/1", "way/2", "node/3"}
    assert pois["node/1"].categoria == "colegio" and pois["node/1"].nombre == "Colegio Uno"
    assert pois["way/2"].categoria == "parque" and pois["way/2"].nombre is None  # sin nombre: NULL, sin texto en código
    assert (pois["way/2"].lat, pois["way/2"].lng) == (5.07, -75.51)
    assert pois["node/3"].categoria == "transporte_masivo"


def test_una_respuesta_cortada_o_rara_de_overpass_no_se_usa() -> None:
    from pack_inmobiliario import cercanias

    for rota in (None, [], {}, {"elements": "x"}, {"elements": [], "remark": "runtime error: Query timed out"}):
        with pytest.raises(cercanias.ErrorDescarga):
            cercanias.parsear_overpass(rota)
    assert cercanias.parsear_overpass({"elements": []}) == []


def test_la_consulta_overpass_cubre_las_siete_categorias_y_el_rectangulo() -> None:
    from pack_inmobiliario import cercanias
    from pack_inmobiliario.models import CATEGORIAS_POI

    assert set(cercanias.ETIQUETAS_OSM) == set(CATEGORIAS_POI)
    consulta = cercanias.consulta_overpass(cercanias.Bbox(5.0, -75.6, 5.1, -75.4))
    assert "(5.000000,-75.600000,5.100000,-75.400000)" in consulta and 'nwr["shop"="supermarket"]' in consulta


def test_las_distancias_se_redondean_a_100_m_y_nunca_a_cero() -> None:
    from pack_inmobiliario.cercanias import redondear_distancia

    assert redondear_distancia(None) is None
    assert [redondear_distancia(d) for d in (0, 30, 149, 150, 1890, 2000)] == [100, 100, 100, 200, 1900, 2000]


def test_el_rectangulo_de_una_ciudad_tiene_tope() -> None:
    from pack_inmobiliario.cercanias import Bbox

    assert Bbox(5.0, -75.6, 5.1, -75.4).valido
    assert not Bbox(0.0, -75.6, 5.1, -75.4).valido  # un pin en (0, 0) no estira la ciudad de los demás


def test_el_pack_se_suscribe_a_la_escalacion_con_tracking() -> None:
    """HU-INMO-07: `host.subscribe` (se limpia al desactivar), sin registro nuevo en el core."""
    from pack_inmobiliario import cobro, seguimiento, visitas
    from pack_inmobiliario.afirmaciones import afirmaciones
    from pack_inmobiliario.module import InmobiliarioModule
    from pack_inmobiliario.relevo import al_escalar

    class _Host:
        def __init__(self) -> None:
            self.suscripciones: list[tuple[str, object]] = []

        def subscribe(self, evento: str, handler: object) -> None:
            self.suscripciones.append((evento, handler))

        def register_skill(self, skill: object) -> None:  # HU-INMO-12: la habilidad de ubicación
            pass

        def register_afirmaciones(self, fn: object) -> None:  # HU-INMO-17: los cierres de la ficha
            self.afirmaciones = fn

    host = _Host()
    InmobiliarioModule().on_activate(host)  # type: ignore[arg-type]
    assert host.afirmaciones is afirmaciones
    # HU-INMO-23 suma los tres eventos del cobro del canon (espejo de cargos).
    # HU-INMO-19 suma `appointment.changed`: el asesor que cambia la cita en la Agenda mueve la visita.
    assert host.suscripciones == [
        ("escalation.triggered", al_escalar),
        ("appointment.changed", visitas.al_cambiar_cita),
        # HU-INMO-21: la asistencia que marca el equipo en la Agenda.
        ("appointment.attended", seguimiento.al_asistir),
        ("appointment.no_show", seguimiento.al_no_asistir),
        ("subscription.charge_created", cobro.al_crearse_cargo),
        ("subscription.charge_paid", cobro.al_pagarse_cargo),
        ("subscription.past_due", cobro.al_vencer_cargo),
    ]
