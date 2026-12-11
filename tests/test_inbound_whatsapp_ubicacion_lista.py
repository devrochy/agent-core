"""HU-INMO-02: el pin y la fila de lista entrantes de WhatsApp no se descartan (formas reales de Meta)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from core.gateway.channels.whatsapp.inbound import WhatsAppMetaInbound
from core.orchestrator.consumer import _ubicacion_del_stream


def _payload(msg: dict[str, Any]) -> dict[str, Any]:
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WABA1",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "573001112233", "phone_number_id": "PNID1"},
                    "contacts": [{"profile": {"name": "Ana"}, "wa_id": "573009998877"}],
                    "messages": [{"from": "573009998877", "id": "wamid.X1", "timestamp": "1761500000", **msg}],
                },
            }],
        }],
    }


def _parse(msg: dict[str, Any]):
    return WhatsAppMetaInbound().parse_inbound(_payload(msg))


def test_pin_con_nombre_y_direccion():
    mensajes = _parse({
        "type": "location",
        "location": {"latitude": 4.711, "longitude": -74.0721, "name": "Parque 93", "address": "Cra 13 #93"},
    })
    assert len(mensajes) == 1
    m = mensajes[0]
    assert m.ubicacion == {"lat": 4.711, "lng": -74.0721, "nombre": "Parque 93", "direccion": "Cra 13 #93"}
    assert m.content == ""
    assert m.customer_external_id == "whatsapp:+573009998877"
    assert m.external_message_id == "wamid.X1"


def test_pin_sin_nombre_ni_direccion():
    m = _parse({"type": "location", "location": {"latitude": 6.2442, "longitude": -75.5812}})[0]
    assert m.ubicacion == {"lat": 6.2442, "lng": -75.5812, "nombre": "", "direccion": ""}


def test_pin_acota_el_texto_que_puso_el_cliente():
    m = _parse({"type": "location", "location": {"latitude": 1, "longitude": 1, "name": "n" * 900, "address": "d" * 900}})[0]
    assert len(m.ubicacion["nombre"]) == 200
    assert len(m.ubicacion["direccion"]) == 300


@pytest.mark.parametrize(
    "ubicacion",
    [
        None,
        "texto",
        {},
        {"latitude": 4.7},
        {"latitude": "abc", "longitude": 1},
        {"latitude": 91, "longitude": 0},
        {"latitude": 0, "longitude": -181},
        {"latitude": float("nan"), "longitude": 0},
    ],
)
def test_pin_roto_no_genera_mensaje(ubicacion):
    assert _parse({"type": "location", "location": ubicacion}) == []


def test_fila_de_lista_conserva_id_y_titulo():
    m = _parse({
        "type": "interactive",
        "interactive": {"type": "list_reply", "list_reply": {"id": "inm:3", "title": "Apto Chapinero", "description": "3 hab"}},
        "context": {"from": "573001112233", "id": "wamid.LISTA"},
    })[0]
    assert m.interactive_id == "inm:3"
    assert m.content == "Apto Chapinero"
    assert m.ubicacion is None


def test_boton_de_respuesta_sigue_igual():
    m = _parse({
        "type": "interactive",
        "interactive": {"type": "button_reply", "button_reply": {"id": "plan:premium", "title": "Premium"}},
    })[0]
    assert (m.interactive_id, m.content) == ("plan:premium", "Premium")


def test_id_de_fila_se_recorta_a_256():
    m = _parse({
        "type": "interactive",
        "interactive": {"type": "list_reply", "list_reply": {"id": "x" * 400, "title": "t"}},
    })[0]
    assert len(m.interactive_id) == 256


def test_texto_y_sticker_no_cambian():
    assert _parse({"type": "text", "text": {"body": "hola"}})[0].content == "hola"
    assert _parse({"type": "sticker", "sticker": {"id": "s1"}}) == []


def test_stream_revalida_el_pin():
    ok = json.dumps({"lat": 4.7, "lng": -74.0, "nombre": "a", "direccion": "b"})
    assert _ubicacion_del_stream({"ubicacion": ok}) == {"lat": 4.7, "lng": -74.0, "nombre": "a", "direccion": "b"}
    assert _ubicacion_del_stream({}) is None
    assert _ubicacion_del_stream({"ubicacion": "{no es json"}) is None
    assert _ubicacion_del_stream({"ubicacion": json.dumps({"lat": 99, "lng": 0})}) is None
    assert _ubicacion_del_stream({"ubicacion": json.dumps({"lat": 1})}) is None
    assert _ubicacion_del_stream({"ubicacion": json.dumps([1, 2])}) is None
