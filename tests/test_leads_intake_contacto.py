"""El correo y el teléfono del intake público no pueden caer en el espacio de identidades del chat web.

El formulario usa el correo (o el teléfono) como `external_id` del Customer del canal `web`, donde el chat web guarda
a sus visitantes como `web:<visitor_id>`. Un valor libre enganchaba el cliente de un visitante y le rellenaba datos
sin verificar. La ruta completa se prueba en `tests/integration/test_leads_intake.py`; aquí, la regla pura.
"""

from __future__ import annotations

import pytest

from core.leads.intake import contacto_valido


@pytest.mark.parametrize(
    ("email", "phone"),
    [
        ("ana@ejemplo.co", ""),
        ("Ana.Perez+leads@sub.ejemplo.com.co", "+57 300 123 4567"),
        ("", "+15550001111"),
        ("", "(300) 123-4567"),
    ],
)
def test_contactos_normales_pasan(email: str, phone: str) -> None:
    assert contacto_valido(email, phone)


@pytest.mark.parametrize(
    ("email", "phone"),
    [
        ("web:abc123", ""),  # el espacio del chat web
        ("WEB:abc123".lower(), ""),
        ("", "web:abc123"),
        ("ana@ejemplo.co", "web:abc123"),
        ("web:ana@ejemplo.co", ""),  # con arroba, pero con prefijo
        ("ana@ejemplo", ""),  # sin dominio
        ("ana @ejemplo.co", ""),
        ("a@b@c.co", ""),
        ("@ejemplo.co", ""),
        ("x" * 250 + "@a.co", ""),  # más de 254
    ],
)
def test_contactos_que_podrian_chocar_con_el_chat_web_se_rechazan(email: str, phone: str) -> None:
    assert not contacto_valido(email, phone)
