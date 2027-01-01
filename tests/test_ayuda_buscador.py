"""Buscador, nivel y paquete de la ayuda (HU-AYU-03, ADR-0240). Con una wiki inventada: la real es privada."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from core.ayuda.buscador import Indice, Seccion, raiz, terminos
from core.ayuda.contenido import Paquete
from core.ayuda.nivel import alcanza, nivel_de


def _seccion(slug: str, titulo: str, texto: str, acceso: str = "usuario", pagina: str = "Guía del taller") -> dict:
    return {
        "id": f"{slug}#{titulo.lower().replace(' ', '-')}",
        "slug": slug,
        "ancla": titulo.lower().replace(" ", "-"),
        "pagina": pagina,
        "titulo": titulo,
        "acceso": acceso,
        "texto": texto,
    }


SECCIONES = [
    _seccion("canales/whatsapp", "Conectar WhatsApp", "Abre Conexiones y pulsa Agregar conexión. El agente atiende allí."),
    _seccion("canales/telegram", "Crear el bot", "Habla con el creador de bots y copia el token de tu bot."),
    _seccion("clientes/lista", "Eliminar un cliente", "En el menú de la fila elige Eliminar y confirma."),
    _seccion("clientes/lista", "Exportar la lista", "Descarga los clientes en una hoja de cálculo."),
    _seccion("agenda/citas", "Solución de problemas", "Cita repetida: cita duplicada, cita cruzada, cita perdida."),
    _seccion("agenda/citas", "Crear una cita", "Elige el día, la hora y el cliente."),
    _seccion("equipo/permisos", "Cambiar permisos", "Elige la persona y su acceso por módulo.", acceso="administrador"),
]
SINONIMOS = [["agente", "bot"], ["eliminar", "borrar", "quitar"], ["descargar", "exportar", "bajar"]]


@pytest.fixture
def indice() -> Indice:
    return Indice([Seccion(**s) for s in SECCIONES], SINONIMOS)


def _titulos(indice: Indice, pregunta: str, nivel="administrador") -> list[str]:
    return [h.seccion.titulo for h in indice.buscar(pregunta, nivel)]


@pytest.mark.parametrize(
    ("pregunta", "titulo"),
    [
        ("conectar el whatsap al bot", "Conectar WhatsApp"),  # sin tildes, con una falta y un sinónimo
        ("¿CÓMO CONECTO WHATSAPP?", "Conectar WhatsApp"),
        ("quiero borrar un cliente", "Eliminar un cliente"),
        ("bajar mis clientes", "Exportar la lista"),
        ("crear cita", "Crear una cita"),  # la sección genérica repite «cita», pero no explica cómo
    ],
)
def test_encuentra_con_otras_palabras(indice, pregunta, titulo):
    assert _titulos(indice, pregunta)[0] == titulo


def test_no_trae_secciones_de_un_nivel_superior(indice):
    assert "Cambiar permisos" in _titulos(indice, "cambiar permisos")
    assert "Cambiar permisos" not in _titulos(indice, "cambiar permisos", "usuario")


@pytest.mark.parametrize("pregunta", ["", "¿?", "como hago para", "receta de arroz con pollo"])
def test_sin_palabras_conocidas_no_hay_resultados(indice, pregunta):
    assert indice.buscar(pregunta, "administrador") == []


def test_la_cobertura_baja_cuando_solo_coincide_una_parte(indice):
    todo = indice.buscar("eliminar cliente", "usuario")[0]
    parte = indice.buscar("eliminar manchas de la alfombra", "usuario")[0]
    assert todo.cobertura == pytest.approx(1)
    assert parte.cobertura < 0.5


def test_respeta_el_limite_y_el_orden(indice):
    hallazgos = indice.buscar("cita cliente conexión token", "administrador", limite=2)
    assert len(hallazgos) == 2
    assert hallazgos[0].puntaje >= hallazgos[1].puntaje


def test_indice_vacio():
    assert Indice([]).buscar("cita", "usuario") == []


def test_raices():
    assert raiz("pruebo") == raiz("probar")
    assert raiz("citas") == raiz("cita")
    assert terminos("¿Cómo elimino la CITA?") == terminos("eliminar citas")


# ------------------------------------------------------------------------------------- nivel
# Los mismos casos que `acceso.test.ts` del panel: las dos reglas cambian juntas.
@pytest.mark.parametrize(
    ("plataforma", "rol", "permisos", "nivel"),
    [
        (False, "colaborador", {"dashboard": "read", "conversations": "write"}, "usuario"),
        (False, "owner", {}, "administrador"),
        (False, "colaborador", {"collaborators": "read"}, "administrador"),
        (False, "colaborador", {"settings": "write"}, "administrador"),
        (False, "colaborador", {"settings": None, "collaborators": None}, "usuario"),
        (True, None, {}, "administrador"),  # en el panel es «tecnico»; aquí no hay páginas técnicas
        (False, None, {}, "usuario"),
    ],
)
def test_nivel(plataforma, rol, permisos, nivel):
    assert nivel_de(es_plataforma=plataforma, rol_en_negocio=rol, permisos=permisos) == nivel


def test_alcanza():
    assert alcanza("administrador", "usuario") and alcanza("usuario", "usuario")
    assert not alcanza("usuario", "administrador")
    assert not any(alcanza("administrador", acceso) for acceso in ("tecnico", "secreto", ""))


# ------------------------------------------------------------------------------------ paquete
def _paquete(**cambios) -> dict:
    return {"formato": 1, "sinonimos": SINONIMOS, "secciones": [{**SECCIONES[0], **cambios}]}


def test_paquete_valido_y_huella_estable():
    uno = Paquete.model_validate(_paquete())
    assert uno.sha256() == Paquete.model_validate(dict(reversed(_paquete().items()))).sha256()
    assert uno.sha256() != Paquete.model_validate(_paquete(texto="Otro texto.")).sha256()


def test_una_seccion_puede_venir_en_partes():
    Paquete.model_validate(_paquete(id="canales/whatsapp#conectar-whatsapp~2"))


@pytest.mark.parametrize(
    "cambios",
    [
        {"acceso": "tecnico"},
        {"acceso": "otro"},
        {"texto": "[SUPUESTO] Tal vez."},
        {"texto": ""},
        {"id": "otra/pagina#conectar-whatsapp"},
        {"slug": "../../login", "id": "../../login#conectar-whatsapp"},
        {"slug": "https://malo.test", "id": "https://malo.test#conectar-whatsapp"},
        {"ancla": '"><script>', "id": 'canales/whatsapp#"><script>'},
        {"sobra": 1},
    ],
)
def test_paquete_rechazado(cambios):
    with pytest.raises(ValidationError):
        Paquete.model_validate(_paquete(**cambios))


def test_paquete_con_ids_repetidos_o_sin_secciones():
    for secciones in ([SECCIONES[0], SECCIONES[0]], []):
        with pytest.raises(ValidationError):
            Paquete.model_validate({**_paquete(), "secciones": secciones})
