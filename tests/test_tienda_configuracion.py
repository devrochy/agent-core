"""HU-TDA-01 · ADR-0235 §1 · contrato de configuración de la tienda: lista cerrada, textos seguros y contraste."""

from __future__ import annotations

import copy
import uuid

import pytest
from pack_commerce.tienda.configuracion import (
    ESQUEMA_VIGENTE,
    MIGRACIONES,
    TIPOS_DE_BLOQUE,
    ConfigTienda,
    leer,
    para_guardar,
    revisar_contraste,
)
from pack_commerce.tienda.contraste import AA_TEXTO, color_cercano, contraste
from pydantic import ValidationError

from core.shared.validacion import campos_de

BASE = {"marca": {"nombre": "Mi tienda"}, "bloques": [{"tipo": "portada", "titulo": "Bienvenidos"}]}

# Una configuración publicada con la versión 1: **no se edita**. Si deja de leerse, falta subir el esquema y migrar.
PUBLICADA_V1 = {
    "schema_version": 1,
    "marca": {"nombre": "Mi tienda", "eslogan": "Hecho a mano"},
    "tema": {
        "colores": {
            "fondo": "#ffffff", "superficie": "#f5f5f5", "texto": "#1a1a1a",
            "primario": "#1f3a8a", "texto_primario": "#ffffff", "acento": "#1f3a8a",
        },
        "tipografia_titulos": "playfair", "tipografia_textos": "inter", "bordes": "suaves",
    },
    "bloques": [
        {"tipo": "anuncio", "visible": True, "texto": "Abrimos los domingos"},
        {"tipo": "portada", "visible": True, "titulo": "Hola", "texto": None,
         "boton": {"texto": "Ver todo", "destino": "catalogo"}, "producto_id": None},
        {"tipo": "categorias", "visible": True, "titulo": None, "categoria_ids": []},
        {"tipo": "destacados", "visible": True, "titulo": "Favoritos",
         "producto_ids": ["7b1f0a52-6f0e-4b8e-9a55-0d5a8f0c1a11"]},
        {"tipo": "cuadricula", "visible": False, "titulo": None, "categoria_id": None, "columnas": 3},
        {"tipo": "texto_imagen", "visible": True, "titulo": None, "texto": "Quiénes somos", "producto_id": None,
         "imagen_a_la": "derecha"},
        {"tipo": "preguntas", "visible": True, "titulo": None, "preguntas": [{"pregunta": "¿Envían?", "respuesta": "Sí"}]},
        {"tipo": "contacto", "visible": True, "titulo": None, "direccion": "Calle 1", "horario": None,
         "telefono": "+57 300 000 0000", "correo": "hola@example.com", "instagram": "mi.tienda", "facebook": None,
         "tiktok": None},
        {"tipo": "pie", "visible": True, "texto": "Gracias"},
    ],
    "catalogo": {"mostrar_agotados": True, "orden": "recientes"},
    "politicas": {"envios": "Dos días.\nSin costo.", "cambios": None, "datos_personales": None},
    "buscadores": {"titulo": None, "descripcion": None},
}


def _con(**cambios) -> dict:
    return {**copy.deepcopy(BASE), **cambios}


def _campos(datos: dict) -> dict[str, str]:
    with pytest.raises(ValidationError) as exc:
        ConfigTienda.model_validate(datos)
    return campos_de(exc.value.errors())


def test_la_minima_es_valida_y_se_lee() -> None:
    config = ConfigTienda.model_validate(BASE)
    assert config.schema_version == ESQUEMA_VIGENTE and revisar_contraste(config) == []


def test_una_publicada_con_la_v1_se_sigue_leyendo_igual() -> None:
    leida = leer(PUBLICADA_V1, 1)
    assert leida == ConfigTienda.model_validate(PUBLICADA_V1)
    assert para_guardar(leida) == _sin_vacios(PUBLICADA_V1)
    assert {b["tipo"] for b in PUBLICADA_V1["bloques"]} == TIPOS_DE_BLOQUE


def test_hay_una_migracion_por_cada_version_anterior() -> None:
    assert sorted(MIGRACIONES) == list(range(1, ESQUEMA_VIGENTE))


def _sin_vacios(dato):
    if isinstance(dato, dict):
        return {k: _sin_vacios(v) for k, v in dato.items() if v is not None}
    return [_sin_vacios(v) for v in dato] if isinstance(dato, list) else dato


def test_leer_omite_los_campos_de_una_version_mas_nueva_y_la_entrada_no() -> None:
    nueva = copy.deepcopy(PUBLICADA_V1)
    nueva["futuro"] = 1
    nueva["marca"]["futuro"] = {"x": 1}
    nueva["tema"]["colores"]["futuro"] = "#000000"
    nueva["bloques"][1]["boton"]["futuro"] = 1
    nueva["bloques"][6]["preguntas"][0]["futuro"] = 1
    for bloque in nueva["bloques"]:
        bloque["futuro"] = None
    assert leer(nueva, 1) == leer(PUBLICADA_V1, 1)
    assert "futuro" in nueva["marca"]  # no toca lo que recibió
    with pytest.raises(ValidationError):
        ConfigTienda.model_validate(nueva)


def test_leer_no_perdona_un_dato_malo() -> None:
    with pytest.raises(ValidationError):
        leer({**PUBLICADA_V1, "futuro": 1, "marca": {"nombre": "<b>x</b>"}}, 1)


@pytest.mark.parametrize(
    "config",
    [
        PUBLICADA_V1,
        BASE,
        {
            "marca": {"nombre": "x", "logo": "a" * 32},
            "bloques": [{"tipo": "contacto", "whatsapp": "+573001234567", "visible": False}],
            "catalogo": {"mensaje_vacio": "Pronto", "mostrar_agotados": False},
            "asistente": {"activo": True, "etiqueta": "Pregúntanos", "color": "#174534"},
        },
    ],
)
def test_lo_guardado_se_lee_igual(config: dict) -> None:
    original = ConfigTienda.model_validate(config)
    assert leer(para_guardar(original), 1) == original


def test_un_campo_sin_usar_no_se_guarda() -> None:
    guardada = para_guardar(ConfigTienda.model_validate(BASE))
    assert "logo" not in guardada["marca"] and "mensaje_vacio" not in guardada["catalogo"] and "asistente" not in guardada


@pytest.mark.parametrize(("dado", "queda"), [("+57 300 123-4567", "+573001234567"), ("+1 (305) 5550100", "+13055550100")])
def test_whatsapp_exige_indicativo(dado: str, queda: str) -> None:
    def con(numero: str) -> dict:
        return _con(bloques=[{"tipo": "contacto", "whatsapp": numero}])

    assert ConfigTienda.model_validate(con(dado)).bloques[0].whatsapp == queda
    for malo in ("300 123 4567", "573001234567", "+0123456789", "+57"):
        assert [c.rsplit(".", 1)[-1] for c in _campos(con(malo))] == ["whatsapp"]


@pytest.mark.parametrize("malo", ["../x", "A" * 32, "a" * 31, "https://x.co/l.png"])
def test_el_logo_es_solo_un_identificador(malo: str) -> None:
    assert _campos(_con(marca={"nombre": "x", "logo": malo}))


def test_leer_omite_un_bloque_que_ya_no_existe() -> None:
    datos = _con(bloques=[{"tipo": "carrusel_viejo", "x": 1}, *BASE["bloques"]])
    assert [b.tipo for b in leer(datos, 1).bloques] == ["portada"]


@pytest.mark.parametrize(
    "texto",
    ["<b>Hola</b>", "<script>alert(1)</script>", "< img src=x>", "</p>", "<!-- x -->", "Mira https://otro.example",
     "www.otro.example", "javascript:alert(1)", "Hola\u202eoculto", "Hola\u200b", "dos\nlíneas"],
)
def test_texto_no_permitido(texto: str) -> None:
    campos = _campos(_con(marca={"nombre": texto}))
    assert list(campos) == ["marca.nombre"]


@pytest.mark.parametrize("texto", ["Te <3 mucho", "Tallas 2 < 3", "Niños & niñas", "Familia 👨‍👩‍👧", "Datos: aquí"])
def test_texto_normal_se_admite(texto: str) -> None:
    assert ConfigTienda.model_validate(_con(marca={"nombre": texto})).marca.nombre == texto


def test_un_parrafo_de_windows_se_admite() -> None:
    config = ConfigTienda.model_validate(_con(politicas={"envios": "Uno\r\nDos"}))
    assert config.politicas.envios == "Uno\nDos"


def test_bloque_desconocido_dice_cual() -> None:
    campos = _campos(_con(bloques=[{"tipo": "html", "codigo": "x"}]))
    assert list(campos) == ["bloques.0"] and campos["bloques.0"].startswith("Tipo no admitido")


@pytest.mark.parametrize(
    ("datos", "campo"),
    [
        ({"precio": 1000}, "precio"),
        ({"bloques": [{"tipo": "destacados", "producto_ids": [str(uuid.uuid4())], "precio": 1}]}, "bloques.0.destacados.precio"),
        ({"bloques": [{"tipo": "portada", "titulo": "x", "imagen_url": "https://x.example/a.png"}]}, "bloques.0.portada.imagen_url"),
        ({"tema": {"css": "body{}"}}, "tema.css"),
        ({"tema": {"tipografia_textos": "comic"}}, "tema.tipografia_textos"),
        ({"tema": {"colores": {"fondo": "red"}}}, "tema.colores.fondo"),
        ({"schema_version": 2}, "schema_version"),
    ],
)
def test_campo_no_permitido_dice_cual(datos: dict, campo: str) -> None:
    assert list(_campos(_con(**datos))) == [campo]


def test_un_bloque_unico_no_se_repite() -> None:
    assert "portada" in _campos(_con(bloques=[*BASE["bloques"], *BASE["bloques"]]))["bloques"]


# ------------------------------------------------------------------ contraste
def test_relacion_de_contraste_conocida() -> None:
    assert contraste("#000000", "#ffffff") == pytest.approx(21)
    assert contraste("#777777", "#ffffff") == pytest.approx(4.48, abs=0.01)


def test_contraste_bajo_propone_un_color_cercano_que_cumple() -> None:
    config = ConfigTienda.model_validate(_con(tema={"colores": {"texto": "#999999"}}))
    [color] = revisar_contraste(config)
    assert color.campo == "tema.colores.texto" and color.propuesto
    assert all(contraste(color.propuesto, f) >= AA_TEXTO for f in ("#ffffff", "#f5f5f5"))
    # Cercano: no salta a negro.
    assert contraste(color.propuesto, "#ffffff") < 5.5


def test_un_boton_ilegible_se_detecta() -> None:
    config = ConfigTienda.model_validate(_con(tema={"colores": {"primario": "#ffee00"}}))
    assert [c.campo for c in revisar_contraste(config)] == ["tema.colores.texto_primario"]


def test_sin_color_posible_no_inventa_uno() -> None:
    assert color_cercano("#888888", ("#000000", "#808080")) is None


@pytest.mark.parametrize(
    ("plan", "esperado"),
    [("free", False), ("basic", True), ("premium", True), ("empresarial", True), (None, False), ("otro", False)],
)
def test_la_tienda_va_desde_basic(plan: str | None, esperado: bool) -> None:
    from core.billing.features_del_plan import plan_con_tienda

    assert plan_con_tienda(plan) is esperado
