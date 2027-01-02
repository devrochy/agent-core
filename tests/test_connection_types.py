"""Catálogo de tipos de conexión y normalización de credenciales (ADR-0069)."""

from __future__ import annotations

from core.gateway.connection_types import (
    CATEGORY_CALENDAR,
    CATEGORY_COMMUNICATION,
    CATEGORY_EMAIL,
    CATEGORY_PAYMENTS,
    CONNECTION_TYPES,
    external_id_for,
    get_connection_type,
    messaging_type_ids,
    normalize_credentials,
    setup_url,
    types_by_category,
)


def test_catalogo_ids_unicos_y_clasificacion():
    ids = [t.id for t in CONNECTION_TYPES]
    assert len(ids) == len(set(ids))

    whatsapp = get_connection_type("whatsapp_meta")
    assert whatsapp is not None
    assert whatsapp.category == CATEGORY_COMMUNICATION
    assert whatsapp.available is True
    assert whatsapp.produces_conversations is True

    email = get_connection_type("email_smtp")
    assert email is not None
    assert email.category == CATEGORY_EMAIL
    assert email.available is True

    calendar = get_connection_type("google_calendar")
    assert calendar is not None
    assert calendar.category == CATEGORY_CALENDAR
    # No produce conversaciones: es una capacidad, no un canal de mensajería.
    assert calendar.produces_conversations is False


def test_wompi_es_un_tipo_de_pagos_que_no_es_canal():
    wompi = get_connection_type("wompi_payments")
    assert wompi is not None
    assert wompi.category == CATEGORY_PAYMENTS
    assert wompi.available is True
    assert wompi.produces_conversations is False
    assert wompi.setup_path == "/connections/payments"
    assert "wompi_payments" not in messaging_type_ids()
    grupos = {g["category"]: g for g in types_by_category()}
    assert [t.id for t in grupos["pagos"]["items"]] == ["wompi_payments"]
    assert grupos["pagos"]["label"] == "Pagos"


def test_solo_mensajeria_puede_ser_primaria():
    mensajeria = messaging_type_ids()
    assert "whatsapp_meta" in mensajeria
    assert "email_smtp" not in mensajeria
    assert "google_calendar" not in mensajeria


def test_normalize_descarta_claves_no_declaradas_y_tipa():
    email = get_connection_type("email_smtp")
    out = normalize_credentials(
        email,
        {
            "host": "smtp.ejemplo.com",
            "port": "465",
            "use_tls": "false",
            "username": "u",
            "password": "p",
            "from_address": "a@b.com",
            "clave_intrusa": "no debe guardarse",
        },
    )
    assert out["port"] == 465
    assert out["use_tls"] is False
    assert "clave_intrusa" not in out


def test_normalize_conserva_secreto_previo_si_viene_vacio():
    email = get_connection_type("email_smtp")
    out = normalize_credentials(
        email,
        {"password": "", "host": "smtp.ejemplo.com"},
        previous={"password": "secreto-previo"},
    )
    assert out["password"] == "secreto-previo"
    assert out["host"] == "smtp.ejemplo.com"


def test_external_id_por_tipo():
    wa = get_connection_type("whatsapp_meta")
    email = get_connection_type("email_smtp")
    cal = get_connection_type("google_calendar")
    assert external_id_for(wa, {"phone_number_id": "123"}) == "123"
    assert external_id_for(email, {"from_address": "a@b.com"}) == "a@b.com"
    assert external_id_for(cal, {"account_email": "c@d.com"}) == "c@d.com"


def test_types_by_category_agrupa_y_ordena():
    groups = types_by_category()
    labels = [g["label"] for g in groups]
    assert labels == ["Comunicación", "Correo", "Calendario", "Pagos"]
    # Los no disponibles también están (para "Próximamente").
    comm = next(g for g in groups if g["category"] == CATEGORY_COMMUNICATION)
    ids = [t.id for t in comm["items"]]
    assert "instagram_meta" in ids
    assert ids == sorted(ids, key=lambda i: get_connection_type(i).sort_order)


def test_setup_url_por_setup_kind_y_disponibilidad():
    email = get_connection_type("email_smtp")
    wa = get_connection_type("whatsapp_meta")
    cal = get_connection_type("google_calendar")
    off = get_connection_type("instagram_meta")
    assert setup_url(email) == "/admin/conexiones/nuevo?type=email_smtp"
    assert setup_url(wa) == "/admin/conexiones/wizard/whatsapp/elegir-entorno"
    assert setup_url(cal) == "/admin/plugins/pack_calendar/oauth"
    assert setup_url(off) == ""


def test_webchat_es_conversacional_y_no_aparece_en_el_selector():
    """El chat web es conexión (ADR-0115 §4) pero se configura en Configuración → Chat web."""
    webchat = get_connection_type("webchat")
    assert webchat is not None
    assert (webchat.category, webchat.channel, webchat.provider) == (CATEGORY_COMMUNICATION, "web", "web")
    assert webchat.produces_conversations is True
    assert webchat.external_id_key == ""  # la clave la genera el servidor, no el formulario
    en_selector = {t.id for grupo in types_by_category() for t in grupo["items"]}
    assert "webchat" not in en_selector and "whatsapp_meta" in en_selector


def test_messenger_e_instagram_estan_disponibles():
    # Messenger (HU-CHAN-01) e Instagram con Facebook Login (HU-CHAN-04) tienen alta y salida.
    for tipo_id in ("messenger_meta", "instagram_meta"):
        tipo = get_connection_type(tipo_id)
        assert tipo is not None and tipo.available is True, tipo_id


def test_todo_canal_de_mensajeria_de_meta_disponible_tiene_adaptador_de_salida():
    """Un tipo disponible sin adaptador crearía conexiones que no pueden responder."""
    from core.gateway.channels.registry import CANALES_DE_MENSAJERIA_META, outbound_adapter_for

    for tipo in CONNECTION_TYPES:
        if tipo.available and tipo.provider == "meta" and tipo.channel in CANALES_DE_MENSAJERIA_META:
            assert outbound_adapter_for(tipo.provider, tipo.channel) is not None, tipo.id


def test_playground_es_interna_no_conversacional_y_fuera_del_selector():
    tipo = get_connection_type("playground")
    assert tipo is not None
    # No es un canal de clientes: no entra en backfills, releases ni migración a v3.
    assert tipo.produces_conversations is False
    assert tipo.en_selector is False and tipo.credentials_schema == {}
    assert tipo.id not in {t.id for g in types_by_category() for t in g["items"] if t.en_selector}
