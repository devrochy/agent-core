"""Meta solo recibe teléfonos: un cliente de QR con id de LID no debe llegar a la API (HU-CONN-34)."""

from __future__ import annotations

import pytest

from core.gateway.channels.base import ProviderError
from core.gateway.channels.whatsapp import outbound as meta
from core.gateway.channels.whatsapp.outbound import WhatsAppMetaOutbound

_CRED = {"phone_number_id": "1", "access_token": "t"}


@pytest.fixture
def _post_espiado(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    enviados: list[dict] = []

    async def _post(_cred: dict, payload: dict) -> str:
        enviados.append(payload)
        return "wamid.1"

    monkeypatch.setattr(WhatsAppMetaOutbound, "_post", staticmethod(_post))
    return enviados


async def test_un_id_de_lid_no_llega_a_meta(_post_espiado: list[dict]) -> None:
    with pytest.raises(ProviderError) as error:
        await WhatsAppMetaOutbound().send_text(_CRED, "whatsapp:988877766655544@lid", "hola")
    assert error.value.category == "RECIPIENT"
    assert _post_espiado == []


@pytest.mark.parametrize("external_id", ["whatsapp:+573001234567", "whatsapp:573001234567", "+573001234567"])
async def test_un_telefono_sigue_saliendo_como_digitos(_post_espiado: list[dict], external_id: str) -> None:
    await WhatsAppMetaOutbound().send_text(_CRED, external_id, "hola")
    assert _post_espiado[0]["to"] == "573001234567"


async def test_el_guard_cubre_imagen_plantilla_e_interactivo(_post_espiado: list[dict]) -> None:
    lid = "whatsapp:988877766655544@lid"
    adaptador = WhatsAppMetaOutbound()
    with pytest.raises(ProviderError):
        await adaptador.send_image(_CRED, lid, "https://x/y.png", "pie")
    with pytest.raises(ProviderError):
        await adaptador.send_template(_CRED, lid, "plantilla", "es", [])
    with pytest.raises(ProviderError):
        await adaptador.send_interactive(
            _CRED, lid, {"type": "button", "body": "¿Sí?", "buttons": [{"id": "a", "title": "Sí"}]}
        )
    assert _post_espiado == []
    assert meta  # el módulo se importa por el nombre público del adaptador
