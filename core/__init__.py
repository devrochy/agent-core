"""agent-core: framework de asistentes IA como monolitos modulares con plugins embebidos."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from core.composicion.puertos import PuertosDelCore
    from core.plataforma import PlataformaDelCore

__version__ = "0.1.0"


def _plataforma() -> PlataformaDelCore:
    from core.plataforma import PlataformaDelCore

    return PlataformaDelCore()


def _puertos() -> PuertosDelCore:
    from core.composicion.puertos import PuertosDelCore

    return PuertosDelCore()


# Aquí y no en el arranque de cada proceso: API, worker, beat, CLI, scripts y pruebas importan `core`, y con eso los
# packs ya tienen plataforma (ADR-0238). Se resuelve en el primer uso.
try:
    from agentcore_sdk import plataforma as _sdk
except ModuleNotFoundError as exc:
    # `agent-core init` corre recién hecho `pip install -e .`, antes de instalar lo de `packages/`: sin SDK no hay packs.
    if exc.name not in ("agentcore_sdk", "agentcore_contracts"):
        raise
else:
    _sdk.conectar(_plataforma)

# Lo que la base pregunta hacia arriba (ADR-0239), con la misma idea.
from core.shared import puertos as _p  # noqa: E402

_p.conectar(_puertos)
