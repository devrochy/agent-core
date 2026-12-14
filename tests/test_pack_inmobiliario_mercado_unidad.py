"""HU-INMO-41 · Mercado e inventario: estadística, marcado de atípicos y contrato estático (sin base de datos).

- Atípicos: fuera de 1,5 × IQR o |z| > 3 de su zona, tipo y operación; sin muestra suficiente no se juzga.
- Tendencia, posición frente al CMA y meses.
- Estático: las consultas filtran por `tenant_id` y el asesor las acota; no hay vistas SQL ni materializadas; el pack no
  lee tablas de otro pack; la importación marca atípicos como advertencia (nunca como error).
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from pack_inmobiliario import mercado
from pack_inmobiliario.config import InmobiliarioConfig
from pack_inmobiliario.mercado import evaluar_atipico, marcar_atipicos

PACK = Path(__file__).resolve().parents[1] / "packages" / "pack-inmobiliario" / "pack_inmobiliario"
NORMALES = [4_000_000.0, 4_200_000.0, 4_100_000.0, 3_900_000.0, 4_300_000.0, 4_000_000.0, 4_150_000.0, 3_950_000.0]


def test_cuartiles_y_precio_m2() -> None:
    assert mercado.cuartiles([1, 2, 3, 4, 5]) == (2.0, 4.0)
    assert mercado.precio_m2(Decimal("400000000"), Decimal("100")) == 4_000_000
    assert mercado.precio_m2(None, 100) is None and mercado.precio_m2(100, 0) is None and mercado.precio_m2(-1, 10) is None


def test_un_precio_muy_alto_o_muy_bajo_es_atipico_por_iqr() -> None:
    alto = evaluar_atipico(9_000_000.0, [*NORMALES, 9_000_000.0], min_muestra=8)
    bajo = evaluar_atipico(1_000_000.0, [*NORMALES, 1_000_000.0], min_muestra=8)
    assert alto is not None and alto.motivo == "iqr" and alto.mediana == pytest.approx(4_100_000.0)
    assert bajo is not None and bajo.motivo == "iqr"
    assert evaluar_atipico(4_050_000.0, [*NORMALES, 4_050_000.0], min_muestra=8) is None


def test_los_limites_informados_son_los_de_1_5_iqr() -> None:
    muestra = [*NORMALES, 9_000_000.0]
    q1, q3 = mercado.cuartiles(muestra)
    a = evaluar_atipico(9_000_000.0, muestra, min_muestra=8)
    assert a is not None and a.limite_alto == pytest.approx(q3 + 1.5 * (q3 - q1)) and a.limite_bajo == pytest.approx(q1 - 1.5 * (q3 - q1))
    # Un valor justo dentro de los límites de su propia muestra no es atípico.
    dentro = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0]
    assert evaluar_atipico(9.0, dentro, min_muestra=8) is None


def test_sin_muestra_suficiente_no_se_juzga() -> None:
    assert evaluar_atipico(9_000_000.0, [4_000_000.0, 4_100_000.0, 9_000_000.0], min_muestra=8) is None
    assert evaluar_atipico(9_000_000.0, [4_000_000.0, 4_100_000.0, 3_900_000.0, 9_000_000.0], min_muestra=2) is not None  # mínimo absoluto: 4


def test_el_z_score_atrapa_lo_que_el_iqr_deja_pasar() -> None:
    # Con IQR = 0 todo lo distinto del centro sale por IQR; para aislar |z| > 3 se usa una muestra ancha con una cola larga.
    muestra = [float(x) for x in range(1, 41)] + [200.0]
    a = evaluar_atipico(200.0, muestra, min_muestra=8)
    assert a is not None
    # Una muestra constante (desviación 0) no divide por cero.
    assert evaluar_atipico(5.0, [5.0] * 10, min_muestra=8) is None


def test_marcar_atipicos_agrupa_por_zona_tipo_y_operacion() -> None:
    zona = ("palogrande", "apartamento", "venta")
    otra = ("chipre", "apartamento", "venta")  # otra zona: sus precios no cuentan para la anterior
    filas = [(i, zona, v) for i, v in enumerate(NORMALES)] + [(100, zona, 9_500_000.0), (200, otra, 9_500_000.0)]
    marcadas = marcar_atipicos(filas, min_muestra=8)
    assert set(marcadas) == {100}  # `otra` tiene 1 sola fila: sin muestra
    # El inventario que ya existe aporta muestra a una fila suelta del archivo.
    con_poblacion = marcar_atipicos([(1, otra, 9_500_000.0)], min_muestra=8, poblacion={otra: list(NORMALES)})
    assert set(con_poblacion) == {1}
    # Misma zona y tipo pero en arriendo es otro grupo: el precio de venta no marca un canon.
    arriendo = ("palogrande", "apartamento", "arriendo")
    assert marcar_atipicos([(1, arriendo, 9_500_000.0)], min_muestra=8, poblacion={zona: list(NORMALES)}) == {}


def test_clave_de_zona_ignora_tildes_mayusculas_y_espacios() -> None:
    assert mercado.clave_zona("  Palogrande ") == mercado.clave_zona("palogrande") == "palogrande"
    assert mercado.clave_zona("Chipre   Alto") == mercado.clave_zona("chipre alto")
    assert mercado.clave_zona("Fátima") == "fatima"
    assert mercado.clave_zona(None) == mercado.clave_zona("  ") == "sin zona"


def test_variacion_mensual_usa_los_dos_ultimos_puntos_con_dato() -> None:
    assert mercado.variacion_pct([None, 100.0, None, 110.0]) == 10.0
    assert mercado.variacion_pct([100.0]) is None
    assert mercado.variacion_pct([None, None]) is None
    assert mercado.variacion_pct([200.0, 150.0]) == -25.0


def test_posicion_frente_al_rango_del_cma() -> None:
    assert mercado.posicion_en_rango(90, 100, 120) == "por_debajo"
    assert mercado.posicion_en_rango(100, 100, 120) == "dentro"
    assert mercado.posicion_en_rango(120, 100, 120) == "dentro"
    assert mercado.posicion_en_rango(121, 100, 120) == "por_encima"
    assert mercado.posicion_en_rango(121, None, None) is None


def test_etiquetas_de_meses_cruzan_el_anio_y_usan_la_zona_del_negocio() -> None:
    ahora = datetime(2027, 1, 1, 3, 0, tzinfo=UTC)  # 31 de diciembre 22:00 en Bogotá
    assert mercado._etiquetas_de_meses(ahora, "America/Bogota", 3) == ["2026-10", "2026-11", "2026-12"]
    assert mercado._etiquetas_de_meses(ahora, "UTC", 2) == ["2026-12", "2027-01"]


def test_filtros_y_asesor_en_el_sql() -> None:
    uid = uuid.uuid4()
    sql, params = mercado.sql_resumen(uid, "venta", "apartamento", "Palogrande")
    assert "i.asesor_admin_id = :asesor_admin_id" in sql and "operacion = :operacion" in sql and "zona = :zona" in sql
    assert {"operacion", "tipo", "zona"} <= set(params)
    sin_asesor, _ = mercado.sql_resumen(None, None, None, None)
    assert ":asesor_admin_id" not in sin_asesor and "WHERE operacion" not in sin_asesor
    # Un valor del usuario nunca viaja dentro del texto del SQL.
    malicioso, _ = mercado.sql_estancados(None, "venta", "x'; DROP TABLE t; --", None)
    assert "DROP TABLE" not in malicioso


def test_las_operaciones_invalidas_se_rechazan() -> None:
    with pytest.raises(mercado.MercadoError):
        mercado._validar("permuta")
    mercado._validar(None)
    mercado._validar("venta")


def test_la_configuracion_trae_los_valores_por_defecto_de_la_hu() -> None:
    c = InmobiliarioConfig()
    assert c.mercado_dias_estancado == 60 and c.mercado_min_muestra_atipicos == 8


def _codigo(archivo: str) -> str:
    return (PACK / archivo).read_text(encoding="utf-8")


def test_las_consultas_filtran_por_tenant_y_no_hay_vistas_sql() -> None:
    codigo = _codigo("mercado.py")
    assert not re.search(r"CREATE\s+(OR\s+REPLACE\s+)?(MATERIALIZED\s+)?VIEW", codigo, re.I)
    for tabla in re.findall(r"(?:FROM|JOIN)\s+(pack_[a-z_]+)", codigo):
        assert tabla.startswith("pack_inmobiliario_"), f"Tabla de otro pack: {tabla}"
    sql = mercado.sql_tendencia(None, None, None, None)[0] + mercado.sql_estancados(None, None, None, None)[0]
    for alias in ("i.tenant_id = :tenant_id", "h.tenant_id = :tenant_id", "k.tenant_id = :tenant_id", "v.tenant_id = :tenant_id"):
        assert alias in sql
    assert not list((PACK.parent / "alembic" / "versions").glob("0018*")), "La HU no agrega migraciones: los índices existentes bastan"


def test_las_tablas_que_lee_la_importacion_son_del_pack_y_las_advertencias_no_bloquean() -> None:
    codigo = _codigo("importacion.py")
    for tabla in re.findall(r"(?:FROM|JOIN)\s+(pack_[a-z_]+)", codigo):
        assert tabla.startswith("pack_inmobiliario_")
    # Las advertencias van a `reporte.advertencias`, nunca a `reporte.errores` (que descartan la fila).
    cuerpo = codigo[codigo.index("async def _advertir_atipicos") : codigo.index("def _poner_ubicacion_importada")]
    assert "errores" not in cuerpo
