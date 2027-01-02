"""La confirmación se dice una sola vez (F23 y F43). Los textos son los de las pruebas reales."""

from __future__ import annotations

import time

import pytest

from core.orchestrator.safe_renderer import SafeExtras, apply_safe_extras
from core.plugin_manager import plugin_manager

VISITA = (
    "¡Listo! Tu visita a Apartamento con balcón en Palermo quedó para el miércoles 23 de diciembre a las 1:00 p. m. "
    "Te enviaremos la dirección antes de la visita."
)
MOVIDA = "Listo, moví tu visita a Apartamento con balcón en Palermo para el jueves 24 de diciembre a las 11:00 a. m."
CANCELADA = "Listo, cancelé tu visita a Apartamento con balcón en Palermo del jueves 24 de diciembre a las 11:00 a. m."
PEDIDO = "✅ Tu pedido OC-0003 quedó confirmado por $85.000."
TRANSFERENCIA = "Tu pedido OC-7 quedó confirmado por transferencia.\n\n💳 Datos para tu transferencia: cuenta 123"
CITA = "📅 Tu cita «Corte» quedó agendada para el 24/12/2026 a las 10:00 (America/Bogota)."


@pytest.fixture(autouse=True, scope="module")
def _packs():
    """Los packs declaran qué cosas cierra una acción («visita», «pedido»)."""
    plugin_manager.scan()


def _une(texto: str, *appends: str) -> str:
    return apply_safe_extras(texto, SafeExtras(safe_appends=list(appends)))


@pytest.mark.parametrize(
    ("texto", "append", "queda"),
    [
        ("Listo, tu visita quedó agendada. ¡Te esperamos!", VISITA, f"{VISITA}\n\n¡Te esperamos!"),
        (
            "Listo, tu visita quedó movida al jueves 24 de diciembre a las 11:00 a. m. ¡Nos vemos allá!",
            MOVIDA,
            f"{MOVIDA}\n\n¡Nos vemos allá!",
        ),
        ("¡Perfecto! Tu visita quedó confirmada.", VISITA, VISITA),
        ("Sí, tu visita quedó agendada.", VISITA, VISITA),
        ("Tu visita ha sido cancelada. ¿Quieres ver otros inmuebles?", CANCELADA,
         f"{CANCELADA}\n\n¿Quieres ver otros inmuebles?"),
        ("¡Listo! Tu pedido OC-0003 quedó confirmado. 🎉", PEDIDO, PEDIDO),
        ("Sí, aceptan mascotas. Tu cita quedó agendada.", CITA, f"Sí, aceptan mascotas.\n\n{CITA}"),
    ],
)  # fmt: skip
def test_la_frase_que_repite_se_cambia_por_la_del_sistema(texto: str, append: str, queda: str) -> None:
    assert _une(texto, append) == queda


@pytest.mark.parametrize(
    ("texto", "append"),
    [
        ("Tu pedido quedó confirmado y llega mañana en la tarde.", PEDIDO),  # un dato que la confirmación no trae
        ("Tu visita quedó agendada para el viernes.", VISITA),  # otro día: no se esconde la contradicción
        ("Tu visita quedó cancelada.", VISITA),
        ("Tu visita quedó confirmada.", CANCELADA),
        ("Tu pedido quedó confirmado.", VISITA),
        ("Tu visita no quedó agendada.", VISITA),
        ("¿Tu visita quedó agendada?", VISITA),
        ("¡Listo!", VISITA),
        ("Tu cita quedó agendada para las 12:00.", CITA),
        ("Tu visita quedó agendada para el miércoles 23 de diciembre a la 1:00 a. m.", VISITA),
        ("Tu dirección quedó registrada.", VISITA),
        ("Ya registré tus datos.", TRANSFERENCIA),
        ("Tu transferencia quedó registrada.", TRANSFERENCIA),
        ("Tu cita quedó cancelada.", f"{CITA} Puede ser cancelada hasta 24 horas antes."),
        ("Listo, tu visita a Apto. Balcones de Palermo quedó agendada.", VISITA),
        ("1. Tu pedido quedó confirmado.", PEDIDO),
        ("Te aviso si tu visita quedó agendada.", VISITA),
        ("Tu pedido quedó confirmado.", "💳 Podés pagar tu pedido OC-0003 aquí: https://pago.test/abc"),
    ],
)
def test_si_dice_otra_cosa_no_se_toca(texto: str, append: str) -> None:
    assert _une(texto, append) == f"{texto}\n\n{append}"


def test_los_demas_avisos_van_al_final() -> None:
    pago = "💳 Paga aquí: https://pago.test/abc"
    assert _une("Tu pedido quedó confirmado. Gracias por tu compra.", pago, PEDIDO) == (
        f"{PEDIDO}\n\nGracias por tu compra.\n\n{pago}"
    )


@pytest.mark.parametrize("respuesta", ["Sí.", "¡Claro!"])
def test_la_respuesta_a_otra_pregunta_se_conserva(respuesta: str) -> None:
    assert _une(f"{respuesta} Tu visita quedó agendada.", VISITA) == f"{respuesta}\n\n{VISITA}"


def test_una_confirmacion_ya_escrita_literal_no_se_pierde() -> None:
    otra = CITA.replace("10:00", "12:00")
    assert _une(otra, CITA, otra) == f"{otra}\n\n{CITA}"


def test_con_dos_acciones_cada_confirmacion_sale_una_vez() -> None:
    assert _une("Tu visita quedó cancelada. Tu pedido quedó confirmado.", CANCELADA, PEDIDO) == f"{CANCELADA}\n\n{PEDIDO}"


def test_con_imagen_la_confirmacion_queda_al_final() -> None:
    extras = SafeExtras(safe_appends=[TRANSFERENCIA], image_url="https://qr.test/1.png")
    texto = apply_safe_extras("Tu pedido quedó confirmado. Gracias por tu compra.", extras)
    assert texto == f"Gracias por tu compra.\n\n{TRANSFERENCIA}"


@pytest.mark.parametrize("texto", ["a" + "." * 50_000, "a." + " " * 50_000, "a. " * 20_000, "\n" * 50_000 + "a"], ids=["puntos", "espacios", "frases", "saltos"])
def test_un_texto_raro_no_congela_el_proceso(texto: str) -> None:
    antes = time.perf_counter()
    _une(texto, VISITA)
    assert time.perf_counter() - antes < 1


# Mensajes reales de test (22 y 23 de diciembre): lo que escribió el modelo y lo que agregó el sistema.
_BALCON = "Apartamento con balcón y vista a la ciudad en Palermo"
_CITA_REAL = (
    "📅 Tu cita «Baño y peluquería con Diego Prueba» quedó agendada para el miércoles 23 de diciembre de 2026 a las 10:00 "
    "(America/Bogota).\n🗓️ Agregala a tu calendario: https://calendar.test/x"
)

_CITA_PERRO = (
    "📅 Tu cita «Baño y peluquería para perro» quedó agendada para el martes 5 de enero de 2027 a las 10:00 "
    "(America/Bogota).\n🗓️ Agregala a tu calendario: https://calendar.test/x"
)


@pytest.mark.parametrize(
    ("texto", "append", "queda"),
    [
        (
            "Gracias, Camila. Tu pedido quedó confirmado.\n\nPedido: OC-0001\nTotal: $75,000",
            "✅ Tu pedido OC-0001 quedó confirmado. Total a pagar: $75,000.",
            "Gracias, Camila.\n\n✅ Tu pedido OC-0001 quedó confirmado. Total a pagar: $75,000.",
        ),
        (
            "Listo, Diego. Tu cita de baño y peluquería quedó agendada para mañana miércoles 23 de diciembre a las "
            "10:00 a. m.\n\nTe llega la confirmación al correo en un momento. ¡Te esperamos! 🐾",
            _CITA_REAL,
            f"Listo, Diego.\n\n{_CITA_REAL}\n\nTe llega la confirmación al correo en un momento. ¡Te esperamos! 🐾",
        ),
        (
            "Listo, quedó agendada tu visita al apartamento 1 para el martes 22 de diciembre a las 6:00 p. m. "
            "Cualquier cosa, aquí estoy.",
            f"¡Listo! Tu visita a {_BALCON} quedó para el martes 22 de diciembre a las 6:00 p. m. Te enviaremos la dirección.",
            f"¡Listo! Tu visita a {_BALCON} quedó para el martes 22 de diciembre a las 6:00 p. m. Te enviaremos la dirección."
            "\n\nCualquier cosa, aquí estoy.",
        ),
        (
            "Listo, Marta. Tu pedido quedó confirmado: OC-0003, Arnés negro talla S, para recoger en tienda.",
            "✅ Tu pedido OC-0003 quedó confirmado. Total a pagar: $65,000.",
            "Listo, Marta.\n\n✅ Tu pedido OC-0003 quedó confirmado. Total a pagar: $65,000.\n\n"
            "OC-0003, Arnés negro talla S, para recoger en tienda.",
        ),
        ("Listo, Camila, tu visita quedó agendada.", VISITA, VISITA),
        # 1 de enero: la cita se contaba otra vez en un renglón suelto.
        (
            "Listo, tu cita quedó agendada: baño y peluquería para tu perro el martes 5 de enero de 2027 a las 10:00 a. m."
            "\n\n¡Te esperamos!",
            _CITA_PERRO,
            f"{_CITA_PERRO}\n\n¡Te esperamos!",
        ),
        # Otra hora, un dato de más o una lista: nada se quita.
        (
            "Listo, tu cita quedó agendada: baño y peluquería el martes 5 de enero a las 11:00 a. m.",
            _CITA_PERRO,
            f"{_CITA_PERRO}\n\nbaño y peluquería el martes 5 de enero a las 11:00 a. m.",
        ),
        # Ese 5 es el día en la confirmación, no la hora.
        (
            "Listo, tu cita quedó agendada: baño y peluquería el martes a las 5.",
            _CITA_PERRO,
            f"{_CITA_PERRO}\n\nbaño y peluquería el martes a las 5.",
        ),
        (
            "Listo, tu cita quedó agendada: baño y peluquería el martes 5 de enero con Ana.",
            _CITA_PERRO,
            f"{_CITA_PERRO}\n\nbaño y peluquería el martes 5 de enero con Ana.",
        ),
        (
            "Tu cita quedó agendada:\n- Baño y peluquería\n- Martes 5 de enero\n- Lleva el carné",
            _CITA_PERRO,
            f"{_CITA_PERRO}\n\n- Baño y peluquería\n- Martes 5 de enero\n- Lleva el carné",
        ),
        (
            "📅 Listo, tu cita de baño y peluquería quedó movida al miércoles 6 de enero de 2027 a las 3:00 p. m."
            "\n\n¡Te esperamos!",
            "📅 Tu cita «Baño y peluquería para perro» quedó reagendada para el miércoles 6 de enero de 2027 a las 15:00.",
            "📅 Tu cita «Baño y peluquería para perro» quedó reagendada para el miércoles 6 de enero de 2027 a las 15:00."
            "\n\n¡Te esperamos!",
        ),
        (
            "✅ Tu cita de baño y peluquería del miércoles 6 de enero a las 3:00 p. m. quedó cancelada.\n\nAquí estoy.",
            "✅ Tu cita «Baño y peluquería para perro» del miércoles 6 de enero de 2027 a las 15:00 quedó cancelada.",
            "✅ Tu cita «Baño y peluquería para perro» del miércoles 6 de enero de 2027 a las 15:00 quedó cancelada."
            "\n\nAquí estoy.",
        ),
    ],
)
def test_mensajes_reales(texto: str, append: str, queda: str) -> None:
    assert _une(texto, append) == queda


@pytest.mark.parametrize(
    "texto",
    [
        "Tu visita quedó agendada para mañana.",
        "Tu visita quedó para el martes 2.",
        "Visita: quedó agendada.",
    ],
)
def test_un_dia_sin_comprobar_se_conserva(texto: str) -> None:
    assert _une(texto, VISITA) == f"{texto}\n\n{VISITA}"


def test_los_datos_de_la_transferencia_van_despues_de_anunciarlos() -> None:
    texto = "¡Listo, Ana! Tu pedido quedó confirmado: OC-7, dos hamburguesas, por $50.000.\n\nEn un momento te comparto los datos."
    assert _une(texto, TRANSFERENCIA) == (
        f"¡Listo, Ana! OC-7, dos hamburguesas, por $50.000.\n\nEn un momento te comparto los datos.\n\n{TRANSFERENCIA}"
    )


@pytest.mark.parametrize("cierre", ["Tu pedido quedó confirmado.", "Tu pedido quedó confirmado", "Tu pedido quedó confirmado. 🎉"])
def test_al_quitar_la_frase_no_se_pegan_los_renglones(cierre: str) -> None:
    # Visto al regrabar el journey 08: «¡Listo, Ana!Número de pedido: OC-7».
    assert _une(f"¡Listo, Ana! {cierre}\n\nNúmero de pedido: OC-7\nTotal: $50.000", TRANSFERENCIA) == (
        f"¡Listo, Ana!\n\nNúmero de pedido: OC-7\nTotal: $50.000\n\n{TRANSFERENCIA}"
    )


PEDIDO_CORTO = "✅ Tu pedido OC-0004 quedó confirmado. Total a pagar: $65,000."


@pytest.mark.parametrize(
    ("texto", "queda"),
    [
        # Visto en test (2026-12-23): el número quedaba solo en un renglón debajo de la confirmación.
        ("Listo, Rita. Tu pedido quedó confirmado: OC-0004.\n\nArnés talla S.", f"Listo, Rita.\n\n{PEDIDO_CORTO}\n\nArnés talla S."),
        ("Tu pedido quedó confirmado. OC-0004. 🎉\n\nGracias.", f"{PEDIDO_CORTO}\n\nGracias."),
        ("Tu pedido quedó confirmado:\nOC-0004\nArnés talla S.", f"{PEDIDO_CORTO}\n\nArnés talla S."),
        # Lo que no está en la confirmación, o contesta otra cosa, se queda.
        ("Tu pedido quedó confirmado: OC-0005.", f"{PEDIDO_CORTO}\n\nOC-0005."),
        ("Tu pedido quedó confirmado. ¿OC-0004?", f"{PEDIDO_CORTO}\n\n¿OC-0004?"),
        ("Tu pedido quedó confirmado. Sí.", f"{PEDIDO_CORTO}\n\nSí."),
        ("Tu pedido quedó confirmado: OC-0004, arnés talla S.", f"{PEDIDO_CORTO}\n\nOC-0004, arnés talla S."),
    ],
)
def test_el_dato_que_ya_esta_en_la_confirmacion_no_queda_suelto(texto: str, queda: str) -> None:
    assert _une(texto, PEDIDO_CORTO) == queda


@pytest.mark.parametrize(
    ("texto", "append", "se_lee"),
    [
        ("Tu cita quedó agendada.\n\n24/12/2026:\n- 10:00 corte\n- 11:00 color", CITA, "24/12/2026:\n- 10:00 corte\n- 11:00 color"),
        ("Tu visita quedó agendada. Sí, el 23 de diciembre.", VISITA, "Sí, el 23 de diciembre."),
        ("Tu visita quedó agendada. A las 11.", VISITA, "A las 11."),
        ("Tu visita quedó agendada.\n1. Lleva tu cédula.\n2. Llega antes.", VISITA, "1. Lleva tu cédula.\n2. Llega antes."),
        ("Tu pedido quedó confirmado.\nOC-0004:\nArnés talla S.", PEDIDO_CORTO, "OC-0004:\nArnés talla S."),
    ],
)
def test_solo_se_quita_un_numero_de_pedido_suelto(texto: str, append: str, se_lee: str) -> None:
    assert _une(texto, append).endswith(se_lee)


@pytest.mark.parametrize(
    ("texto", "queda"),
    [
        # Prueba en vivo del 2026-12-28 (OC-0007): la palabra «número» hacía que se leyera dos veces.
        (
            "¡Listo! Tu pedido quedó confirmado con el número OC-0004.\n\nArnés talla S — 1 unidad\nTotal: $65.000",
            f"{PEDIDO_CORTO}\n\nArnés talla S — 1 unidad",
        ),
        ("Tu pedido quedó registrado con el número de pedido OC-0004. ¡Gracias!", f"{PEDIDO_CORTO}\n\n¡Gracias!"),
        ("Tu pedido número OC-0004 quedó confirmado.", PEDIDO_CORTO),
    ],
)
def test_el_numero_con_su_nombre_tambien_repite(texto: str, queda: str) -> None:
    assert _une(texto, PEDIDO_CORTO) == queda


@pytest.mark.parametrize(
    "texto",
    [
        "Tu pedido quedó confirmado con el número OC-0005.",  # otro pedido
        "Tu pedido quedó confirmado con el número de guía ABC-0004.",
        "Tu pedido quedó confirmado con el número 3001234567.",
        "Registré tu número.",
        "Tu pedido quedó confirmado con el número OC-0004 y llega mañana.",
    ],
)
def test_un_numero_que_no_es_el_del_pedido_se_conserva(texto: str) -> None:
    assert _une(texto, PEDIDO_CORTO) == f"{texto}\n\n{PEDIDO_CORTO}"


def test_repetir_muchas_veces_la_confirmacion_no_congela_el_proceso() -> None:
    antes = time.perf_counter()
    _une("Pedido OC-0004 confirmado. OC-0004. " * 1500, PEDIDO_CORTO)
    assert time.perf_counter() - antes < 1


@pytest.mark.parametrize(
    ("texto", "queda"),
    [
        # Pruebas en vivo OC-0012, OC-0013 y OC-0003: el total se leía dos o tres veces.
        (
            "Número de pedido: OC-0004\nArnés talla S — 1 unidad\nTotal: $65.000\nPago: efectivo contra entrega\n\nGracias.",
            "Arnés talla S — 1 unidad\nPago: efectivo contra entrega\n\nGracias.",
        ),
        (
            "Arnés talla S, total $65.000, pago en efectivo en calle 10 # 20-30, Manizales.",
            "Arnés talla S, pago en efectivo en calle 10 # 20-30, Manizales.",
        ),
        ("Arnés talla S, por un total de $65,000.\nGracias.", "Arnés talla S.\nGracias."),
        ("• Arnés talla S\n• *Total:* $65.000", "• Arnés talla S"),
        ("Arnés talla S\n\nTotal a pagar: $65.000,00\n\nGracias.", "Arnés talla S\n\nGracias."),
        # Con varios precios el total también sobra; los precios de cada renglón no.
        ("2 arneses a $32.500 cada uno, total $65.000.", "2 arneses a $32.500 cada uno."),
        ("Arnés: $60.000\nCorrea: $5.000\nTotal: $65.000\nPago: efectivo", "Arnés: $60.000\nCorrea: $5.000\nPago: efectivo"),
        ("Resumen:\nPedido: OC-0004\nTotal: $65.000\nArnés talla S", "Resumen:\nArnés talla S"),
        # Prueba en vivo OC-0015: el total venía dentro de la frase del producto.
        ("2 arneses negros, por $65.000, con entrega a domicilio.", "2 arneses negros, con entrega a domicilio."),
        ("2 arneses negros talla S por $65.000, con entrega a domicilio.", "2 arneses negros talla S, con entrega a domicilio."),
        ("• 2 arneses negros por $65.000 en total.", "• 2 arneses negros."),
        ("2 arneses a $32.500 cada uno, por $65.000.", "2 arneses a $32.500 cada uno."),
        # El total como una frase dentro del renglón.
        ("2 arneses rojos. Total a pagar: $65.000. Gracias.", "2 arneses rojos. Gracias."),
        ("Total: $65.000. Te esperamos.", "Te esperamos."),
        ("2 arneses rojos. El total es de $65.000.", "2 arneses rojos."),
        ("Arnés talla 38. *Total:* $65.000", "Arnés talla 38."),
    ],
)
def test_el_total_y_el_numero_salen_una_sola_vez(texto: str, queda: str) -> None:
    assert _une(f"Tu pedido quedó confirmado.\n\n{texto}", PEDIDO_CORTO) == f"{PEDIDO_CORTO}\n\n{queda}"
    assert _une(texto, PEDIDO_CORTO) == f"{queda}\n\n{PEDIDO_CORTO}"


@pytest.mark.parametrize(
    "texto",
    [
        "Total: $56.000",  # otro total: no se esconde la contradicción
        "Total: $65.000, incluye el domicilio",
        "Subtotal: $65.000",
        "Arnés talla S, total $65.000 con descuento.",
        "Cuando llegue el domiciliario pagas los $65.000 en efectivo.",
        "¿El total $65.000 lo pagas en efectivo?",
        "Total: US$65.000",
        "Pedido: OC-0005",
        "Número de guía: OC-0004",
        "3. Total: $65.000",
        "Resumen:\nTotal: $65.000",
        "Total: 2 unidades",
        "2 arneses negros, por $56.000, con entrega a domicilio.",
        "2 arneses negros, por $65.000, antes $80.000.",
        "2 arneses negros, por $65.000 cada uno.",
        "¿Te llevo 2 arneses, por $65.000?",
        "Te lo dejo por $65.000.",
        "1 arnés por $60.000 y 1 correa por $5.000.",
        "2 arneses. Total: $56.000.",
        "2 arneses. Total: $65.000. Incluye el domicilio.",
        "2 arneses. Total: $65.000 con domicilio.",
        "Antes $80.000. Total: $65.000.",
        "3. Total: $65.000.",
        "Resumen:\nTotal: $65.000. Pago en efectivo.",
    ],
)
def test_un_total_que_dice_algo_mas_se_conserva(texto: str) -> None:
    assert _une(texto, PEDIDO_CORTO) == f"{texto}\n\n{PEDIDO_CORTO}"


@pytest.mark.parametrize(
    "frase",
    [
        # Prueba en vivo OC-0016: el modelo copió la confirmación en un solo renglón y «Total a pagar» salió dos veces.
        "✅ Tu pedido OC-0004 quedó confirmado. Total a pagar: $65.000.",
        "¡Listo! Tu pedido quedó confirmado. Total: $65,000.",
        "Tu pedido quedó confirmado 🎉 Total a pagar: $65.000",
        "Tu pedido OC-0004 quedó confirmado.\nTotal a pagar: $65.000.",
        "Tu pedido quedó confirmado. El total es $65.000.",
    ],
)
@pytest.mark.parametrize("sigue", ["\n\n2 arneses rojos, con entrega a domicilio.", ". 2 arneses rojos.", ". Gracias por tu compra."])
def test_el_total_junto_al_cierre_no_sale_dos_veces(frase: str, sigue: str) -> None:
    assert _une(frase.rstrip(".") + sigue, PEDIDO_CORTO) == f"{PEDIDO_CORTO}\n\n{sigue.lstrip('. \n')}"


def test_si_la_confirmacion_no_trae_el_total_no_se_quita() -> None:
    texto = "Número de pedido: OC-7\nTotal: $50.000"
    for confirmacion in ("Tu pedido OC-7 quedó confirmado por transferencia. Te enviaremos los datos.", TRANSFERENCIA):
        assert _une(texto, confirmacion) == f"{texto}\n\n{confirmacion}"


def test_con_dos_totales_no_se_adivina_cual_sobra() -> None:
    otro = PEDIDO_CORTO.replace("0004", "0005").replace("65,000", "20,000")
    assert _une("Total: $65.000", PEDIDO_CORTO, otro) == f"Total: $65.000\n\n{PEDIDO_CORTO}\n\n{otro}"


@pytest.mark.parametrize("trozo", [", total $65.000", ", por $65.000", "2 arneses por ", ". Total: $65.000.", ".   ", "Total: $65.000\n", "total " * 3, "*" * 9, "6.5,"])
def test_un_resumen_enorme_no_congela_el_proceso(trozo: str) -> None:
    antes = time.perf_counter()
    _une(trozo * 8000, PEDIDO_CORTO)
    assert time.perf_counter() - antes < 1
