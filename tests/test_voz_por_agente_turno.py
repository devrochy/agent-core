"""El agente que contestó llega a la política de voz aunque la release del turno ya se haya cerrado."""

from __future__ import annotations

import uuid

import pytest

from core.kernel import egress
from core.mcp.host import mcp_host
from core.orchestrator import loop
from core.shared import release_vigente
from core.shared.release_vigente import AgenteCongelado, ArtefactosDeRelease
from core.shared.tenant import tenant_scope


async def test_el_agente_del_turno_llega_a_la_politica_de_voz(monkeypatch: pytest.MonkeyPatch) -> None:
    tid, cid, vistos = uuid.uuid4(), uuid.uuid4(), []
    foco = AgenteCongelado(
        instance_id=uuid.uuid4(), agent_id=uuid.uuid4(), key="ventas", role="specialist", version_id=uuid.uuid4(),
        version=1, contract="agentspec/3", content={}, is_default=True,
    )

    async def _turno(*_a: object) -> loop.TurnResult:
        release_vigente.fijar(
            ArtefactosDeRelease(
                tenant_id=tid, connection_id=uuid.uuid4(), release_id=uuid.uuid4(), lane="stable", idle_minutes=30,
                agentes=(foco,), foco=foco,
            )
        )
        return loop.TurnResult(text="hola")

    async def _resolver(_cid: uuid.UUID, _texto: str, *, agent_id: uuid.UUID | None) -> None:
        vistos.append(agent_id)

    async def _nada(*_a: object, **_k: object) -> None:
        return None

    async def _enviado(*_a: object, **_k: object) -> bool:
        return True

    monkeypatch.setattr(loop, "_procesar_turno", _turno)
    monkeypatch.setattr("core.kernel.decisions._habilitado", lambda: False)
    monkeypatch.setattr(mcp_host, "resolve_voice", _resolver)
    monkeypatch.setattr("core.gateway.pausa_automatica.motivo_pausa_por_id", _nada)
    monkeypatch.setattr("core.gateway.sender.send_to_conversation", _enviado)

    async with tenant_scope(tid):
        resultado = await loop.process_conversation(cid, "hola")
        assert release_vigente.agente_del_turno() is None
        await egress.entregar(cid, resultado)
    assert vistos == [foco.agent_id]
