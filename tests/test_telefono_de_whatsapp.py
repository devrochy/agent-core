"""El teléfono de un cliente de WhatsApp sale de su id solo si el id es un teléfono (HU-CONN-34)."""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from core.mcp.declarative import identidad_del_cliente
from core.shared.telefono import telefono_de_whatsapp


@pytest.mark.parametrize(
    ("external_id", "esperado"),
    [
        ("whatsapp:+573001234567", "+573001234567"),
        ("whatsapp:+123456789012345", "+123456789012345"),  # E.164 de 15 dígitos
        ("whatsapp:988877766655544@lid", None),  # un LID no es un teléfono
        ("whatsapp:988877766655544", None),  # sin `+` ni servidor: no es un id canónico
        ("telegram:42", None),
        ("", None),
    ],
)
def test_telefono_de_whatsapp(external_id: str, esperado: str | None) -> None:
    assert telefono_de_whatsapp(external_id) == esperado


def _cliente(external_id: str, contact_phone: str | None) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), channel="whatsapp", external_id=external_id, contact_phone=contact_phone)


def test_un_cliente_lid_no_tiene_customer_phone_para_las_tools() -> None:
    """Sin teléfono, la tool que lo pida no se ejecuta (en vez de recibir `988…@lid` como número)."""
    identidad = identidad_del_cliente(_cliente("whatsapp:988877766655544@lid", None), uuid.uuid4())
    assert "customer_phone" not in identidad
    assert identidad["customer_external_id"] == "whatsapp:988877766655544@lid"


def test_un_cliente_lid_ya_existente_no_hereda_el_telefono_falso_de_contact_phone() -> None:
    """Los clientes creados antes de HU-CONN-34 tienen `contact_phone` con los dígitos del LID."""
    identidad = identidad_del_cliente(_cliente("whatsapp:988877766655544@lid", "+988877766655544"), uuid.uuid4())
    assert "customer_phone" not in identidad
