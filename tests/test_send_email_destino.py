"""`send_email` solo escribe a una dirección del cliente de la conversación (invariante 7, ADR-0071).

`to` lo arma el LLM. La parte pura (qué direcciones hay en un texto o en un perfil) y el rechazo en la tool se prueban
aquí; la consulta a la base (mensajes del cliente y su perfil) la cubre `tests/integration/test_send_email_tool.py`.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from core.composicion.core_skill import CoreSkill
from core.mcp.types import ToolContext
from core.tools import destino_correo


@pytest.mark.parametrize(
    ("texto", "esperado"),
    [
        ("mi correo es Ana.Perez@Ejemplo.co.", {"ana.perez@ejemplo.co"}),
        ("escríbeme a ana@x.com o a luis+ventas@y.org, gracias", {"ana@x.com", "luis+ventas@y.org"}),
        ("sin correo aquí, solo @algo y arroba@", set()),
        (None, set()),
        (123, set()),
    ],
)
def test_correos_en_un_texto(texto, esperado) -> None:
    assert destino_correo.correos_en(texto) == esperado


def test_el_perfil_aporta_su_correo_y_la_identidad_del_canal_de_correo() -> None:
    web = SimpleNamespace(channel="web", external_id="web:abc", attributes={"email": "Ana@X.com", "otro": "z@z.com"})
    assert destino_correo._correos_del_perfil(web) == {"ana@x.com"}
    correo = SimpleNamespace(channel="email", external_id="luis@y.org", attributes={})
    assert destino_correo._correos_del_perfil(correo) == {"luis@y.org"}
    raro = SimpleNamespace(channel="web", external_id="web:abc", attributes="no es un dict")
    assert destino_correo._correos_del_perfil(raro) == set()


@pytest.mark.parametrize(("cliente", "conversacion"), [(None, uuid.uuid4()), (uuid.uuid4(), None), (None, None)])
async def test_sin_cliente_o_sin_conversacion_no_se_envia(cliente, conversacion) -> None:
    assert not await destino_correo.correo_es_del_cliente("ana@x.com", cliente, conversacion)


def _ctx() -> ToolContext:
    return ToolContext(conversation_id=uuid.uuid4(), customer_id=uuid.uuid4(), idempotency_key="k", channel="web")


async def test_la_tool_rechaza_un_destino_que_no_es_del_cliente(monkeypatch: pytest.MonkeyPatch) -> None:
    enviados: list[tuple] = []

    async def _no(*_a, **_k) -> bool:
        return False

    async def _encola(*a, **_k) -> str:
        enviados.append(a)
        return "m-1"

    monkeypatch.setattr(destino_correo, "correo_es_del_cliente", _no)
    monkeypatch.setattr("core.gateway.outbound_email.queue_outbound_email", _encola)
    r = await CoreSkill()._send_email({"to": "victima@x.com", "subject": "Hola", "body": "Spam"}, _ctx())
    assert r["error"] == "destinatario_no_permitido"
    assert enviados == []


async def test_la_tool_envia_si_el_destino_es_del_cliente(monkeypatch: pytest.MonkeyPatch) -> None:
    enviados: list[tuple] = []

    async def _si(*_a, **_k) -> bool:
        return True

    async def _encola(*a, **_k) -> str:
        enviados.append(a)
        return "m-1"

    monkeypatch.setattr(destino_correo, "correo_es_del_cliente", _si)
    monkeypatch.setattr("core.gateway.outbound_email.queue_outbound_email", _encola)
    r = await CoreSkill()._send_email({"to": "ana@x.com", "subject": "Hola", "body": "Tu cita"}, _ctx())
    assert r["status"] == "queued"
    assert enviados == [("ana@x.com", "Hola", "Tu cita")]


async def test_un_destino_invalido_sigue_dando_el_error_de_siempre(monkeypatch: pytest.MonkeyPatch) -> None:
    llamado: list[int] = []

    async def _espia(*_a, **_k) -> bool:
        llamado.append(1)
        return False

    monkeypatch.setattr(destino_correo, "correo_es_del_cliente", _espia)
    r = await CoreSkill()._send_email({"to": "a@x.com, b@y.com", "body": "Hola"}, _ctx())
    assert llamado == []  # no se consulta la base por una lista de destinatarios
    assert "destinatario_no_permitido" not in str(r)  # lo sigue rechazando `queue_outbound_email`
