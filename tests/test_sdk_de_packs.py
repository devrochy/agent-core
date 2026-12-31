"""El core y los packs migrados se encuentran solo en el SDK (ADR-0238)."""

from __future__ import annotations

import configparser
import inspect
import os
import subprocess
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agentcore_sdk import avisos, herramientas, modulo, plataforma, pruebas, tareas

from core.gateway import aviso_registry
from core.mcp import sandbox, types
from core.plataforma import PlataformaDelCore

RAIZ = Path(__file__).resolve().parent.parent
# Packs que ya importan solo el SDK. Al migrar uno, súmalo aquí y al contrato `packs-solo-sdk` de `.importlinter`.
MIGRADOS = {"pack_personal": "pack-personal"}


def _metodos(clase: type) -> dict[str, inspect.Signature]:
    return {n: inspect.signature(f) for n, f in vars(clase).items() if inspect.isfunction(f) and not n.startswith("_")}


def test_el_core_reexporta_los_mismos_objetos() -> None:
    """Dos clases con el mismo nombre harían que `plugin_manager.scan()` rechazara el pack."""
    for nombre in ("BaseSkill", "MCPTool", "ToolContext", "DatoDeResumen", "Guardrail"):
        assert getattr(types, nombre) is getattr(herramientas, nombre)
    for nombre in ("BaseModule", "BasePluginConfig", "AgentTypeManifest"):
        assert getattr(types, nombre) is getattr(modulo, nombre)
    assert aviso_registry.AvisoDeclarado is avisos.AvisoDeclarado


def test_importar_el_core_conecta_la_plataforma() -> None:
    assert isinstance(plataforma.actual(), PlataformaDelCore)


@pytest.mark.parametrize("clase", [PlataformaDelCore, pruebas.PlataformaDePrueba])
def test_el_core_y_el_kit_cumplen_la_misma_plataforma(clase) -> None:
    """Si el kit se separa del contrato, las pruebas de un pack pasarían con una plataforma que no existe."""
    for nombre, firma in _metodos(plataforma.Plataforma).items():
        real = _metodos(clase)[nombre] if nombre in _metodos(clase) else inspect.signature(getattr(clase, nombre))
        assert list(real.parameters) == list(firma.parameters), nombre
        assert [p.kind for p in real.parameters.values()] == [p.kind for p in firma.parameters.values()], nombre
        pedida, dada = (inspect.iscoroutinefunction(getattr(c, nombre)) for c in (plataforma.Plataforma, clase))
        assert pedida == dada, nombre


@pytest.mark.parametrize("clase", [sandbox.SandboxPrueba, pruebas.SandboxEnMemoria])
def test_los_sandbox_cumplen_el_mismo_contrato(clase) -> None:
    for nombre, firma in _metodos(herramientas.Sandbox).items():
        assert list(inspect.signature(getattr(clase, nombre)).parameters) == list(firma.parameters), nombre


@pytest.mark.parametrize("clase", [PlataformaDelCore, pruebas.PlataformaDePrueba])
async def test_debe_correr_exige_estar_en_ese_negocio(clase) -> None:
    """Con otro negocio en contexto la RLS no devuelve nada y una tarea apagada figuraría encendida."""
    p = clase()
    async with p.en_negocio(uuid.uuid4()):
        with pytest.raises(RuntimeError):
            await p.debe_correr(uuid.uuid4(), "pack_personal.avisos_de_recordatorios", ahora=datetime.now(UTC))


def test_la_tarea_del_pack_llega_a_celery_con_el_nombre_y_el_horario_de_su_manifiesto() -> None:
    from core.tasks.celery_app import _load_plugins, celery
    from core.tasks.cron_catalog import CATALOGO, parse_expression

    _load_plugins()
    assert set(tareas.declaradas()) <= set(CATALOGO), "tarea sin entrada en el `pack.json` de su pack"
    nombre = "pack_personal.avisos_de_recordatorios"
    assert nombre in tareas.declaradas() and nombre in celery.tasks
    assert celery.conf.beat_schedule[nombre] == {"task": nombre, "schedule": parse_expression("*/15 * * * *")}


def test_los_packs_migrados_estan_en_la_regla_que_solo_les_deja_el_sdk() -> None:
    cfg = configparser.ConfigParser()
    cfg.read(RAIZ / ".importlinter", encoding="utf-8")
    regla = cfg["importlinter:contract:packs-solo-sdk"]
    assert set(regla["source_modules"].split()) == set(MIGRADOS)
    assert "core" in regla["forbidden_modules"].split()
    assert "ignore_imports" not in regla


@pytest.mark.parametrize("pack", MIGRADOS)
def test_las_pruebas_del_pack_corren_sin_cargar_el_core(pack) -> None:
    """En otro proceso: aquí el core ya está cargado y taparía un import escondido."""
    codigo = (
        "import sys, pytest\n"
        f"rc = pytest.main(['-q', '-p', 'no:cacheprovider', 'packages/{MIGRADOS[pack]}/tests', 'packages/sdk/tests'])\n"
        "de_mas = sorted({m.split('.')[0] for m in sys.modules} & {'core', 'celery', 'fastapi', 'redis', 'asyncpg'})\n"
        f"assert '{pack}.module' in sys.modules\n"
        "assert not de_mas, f'las pruebas del pack cargaron {de_mas}'\n"
        "sys.exit(rc)\n"
    )
    entorno = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
    r = subprocess.run([sys.executable, "-c", codigo], cwd=RAIZ, env=entorno, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-3000:]
