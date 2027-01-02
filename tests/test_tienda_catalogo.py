"""HU-TDA-02 · Lo que la tienda publica del catálogo: campos, disponibilidad, foto y cursor."""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime

import pytest
from pack_commerce.models import Product
from pack_commerce.tienda import catalogo as c


def test_campos_publicos_son_exactamente_estos() -> None:
    """Agregar un campo a la API pública es una decisión: esta lista se cambia a mano."""
    assert set(c.VariantePublica.model_fields) == {"id", "atributos", "precio", "disponibilidad"}
    assert set(c.ProductoPublico.model_fields) == {
        "id", "nombre", "descripcion", "categoria_id", "foto_url", "precio_desde", "precio_hasta", "disponibilidad", "variantes",
    }
    assert set(c.CategoriaPublica.model_fields) == {"id", "nombre", "padre_id"}
    assert set(c.CatalogoPublico.model_fields) == {"moneda", "categorias", "productos", "siguiente"}
    assert set(c.ProductoDetallePublico.model_fields) == {"moneda", "producto"}


@pytest.mark.parametrize(
    ("unidades", "esperado"),
    [(None, "agotado"), (0, "agotado"), (-1, "agotado"), (1, "pocas_unidades"), (5, "pocas_unidades"), (6, "disponible")],
)
def test_disponibilidad_no_dice_cuantas(unidades: int | None, esperado: str) -> None:
    assert c.disponibilidad(unidades) == esperado


def _producto(**campos: object) -> Product:
    return Product(id=uuid.uuid4(), name="P", **campos)


def test_foto_subida_tiene_direccion_fija_que_cambia_con_la_foto() -> None:
    p = _producto(image_key="acme/productos/a.png", image_url="https://aliado.example/a.png")
    url = c.foto_url("acme", p)
    assert url is not None and url.startswith(f"{c.PREFIJO}/acme/fotos/{p.id}?v=") and url == c.foto_url("acme", p)
    assert "productos" not in url
    p.image_key = "acme/productos/b.png"
    assert c.foto_url("acme", p) != url


@pytest.mark.parametrize("mala", ["http://x.example/a.png", "javascript:alert(1)", "", None])
def test_foto_externa_solo_https(mala: str | None) -> None:
    assert c.foto_url("acme", _producto(image_url=mala)) is None
    assert c.foto_url("acme", _producto(image_url=" https://x.example/a.png ")) == "https://x.example/a.png"


def test_cursor_ida_y_vuelta_y_rechazo() -> None:
    pid = uuid.uuid4()
    ahora = datetime.now(UTC)
    leido = c._leer_cursor(c._escribir_cursor("recientes", ahora.isoformat(), pid), "recientes")
    assert leido.id == pid and c._posicion("recientes", leido) == ahora
    nombre = c._escribir_cursor("nombre", "ñandú", pid)
    assert c._leer_cursor(nombre, "nombre").valor == "ñandú"
    for malo, orden in [
        ("%%%", "nombre"), ("", "nombre"), ("ñ", "nombre"), ("bnVsbA", "nombre"), (nombre, "recientes"),
        (c._escribir_cursor("nombre", "a\x00b", pid), "nombre"),
        (base64.urlsafe_b64encode(json.dumps(["nombre", "\ud800", str(pid)]).encode()).decode(), "nombre"),
    ]:
        with pytest.raises(c.CursorInvalido):
            c._leer_cursor(malo, orden)  # type: ignore[arg-type]
    for orden, valor in [("precio_asc", "NaN"), ("precio_asc", "x"), ("precio_asc", "1E+20"), ("precio_asc", "-1"), ("recientes", "0001-01-01T00:00:00+23:00"), ("recientes", "ayer"), ("recientes", "2026-01-01")]:
        with pytest.raises(c.CursorInvalido):
            c._posicion(orden, c._Cursor(valor, pid))  # type: ignore[arg-type]


def test_el_cursor_de_un_nombre_larguisimo_cabe_en_la_consulta() -> None:
    assert len(c._escribir_cursor("nombre", "😀" * c._NOMBRE_ORDEN, uuid.uuid4())) < 2_000


def test_una_conexion_ipv6_cuenta_como_una() -> None:
    from pack_commerce.tienda.publica import _origen

    assert _origen("2001:db8:1:2::1") == _origen("2001:db8:1:2:ffff::9") != _origen("2001:db8:1:3::1")
    assert _origen("203.0.113.7") == "203.0.113.7" and _origen("desconocida") == "desconocida"


def test_subcategorias_sin_colgarse_en_un_ciclo() -> None:
    a, b, d = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    lista = [
        c.CategoriaPublica(id=a, nombre="A", padre_id=b),
        c.CategoriaPublica(id=b, nombre="B", padre_id=a),
        c.CategoriaPublica(id=d, nombre="D", padre_id=None),
    ]
    assert c.con_subcategorias(lista, a) == {a, b}
    assert c.con_subcategorias(lista, d) == {d}
    assert c.con_subcategorias(lista, uuid.uuid4()) == set()


def test_el_contrato_publicado_de_la_tienda_esta_al_dia() -> None:
    """`solvershub-tienda` genera sus tipos de `docs/openapi-tienda.json`: `python scripts/export_openapi.py`."""
    import importlib.util
    from pathlib import Path

    raiz = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("export_openapi", raiz / "scripts" / "export_openapi.py")
    assert spec and spec.loader
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    assert json.loads((raiz / "docs/openapi-tienda.json").read_text("utf-8")) == modulo.build_schema_tienda()
