"""El SDK por sí solo: conexión de la plataforma, manifiesto y kit de pruebas. Sin core."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agentcore_sdk import manifiesto, plataforma
from agentcore_sdk.pruebas import PlataformaDePrueba, SandboxEnMemoria, SesionDePrueba


def test_sin_plataforma_conectada_el_error_dice_que_hacer(monkeypatch) -> None:
    monkeypatch.setattr(plataforma, "_fabrica", None)
    monkeypatch.setattr(plataforma, "_actual", None)
    with pytest.raises(plataforma.PlataformaNoConectada, match="PlataformaDePrueba"):
        plataforma.negocio_actual()


def test_la_fabrica_se_resuelve_en_el_primer_uso_y_una_sola_vez(monkeypatch) -> None:
    monkeypatch.setattr(plataforma, "_actual", None)
    monkeypatch.setattr(plataforma, "_fabrica", None)
    creadas: list[PlataformaDePrueba] = []

    def fabrica() -> PlataformaDePrueba:
        creadas.append(PlataformaDePrueba())
        return creadas[-1]

    plataforma.conectar(fabrica)
    assert creadas == []
    assert plataforma.actual() is plataforma.actual() is creadas[0] and len(creadas) == 1


def test_usar_deja_la_plataforma_anterior_aunque_haya_error() -> None:
    with plataforma.usar(PlataformaDePrueba()) as fuera:
        with pytest.raises(ZeroDivisionError), plataforma.usar(PlataformaDePrueba()):
            raise ZeroDivisionError
        assert plataforma.actual() is fuera


# --------------------------------------------------------------------------- manifiesto
TAREA = {"nombre": "avisar", "modulo": "Ejemplo", "etiqueta": "Avisar", "descripcion": "Avisa.", "horario": "0 9 * * *"}


def _escribir(carpeta: Path, **datos) -> Path:
    ruta = carpeta / "pack_ejemplo" / manifiesto.ARCHIVO
    ruta.parent.mkdir()
    ruta.write_text(json.dumps({"id": "pack_ejemplo", "tareas_programadas": [TAREA]} | datos), encoding="utf-8")
    return ruta


def test_el_manifiesto_valido_se_lee(tmp_path) -> None:
    (tarea,) = manifiesto.leer(_escribir(tmp_path)).tareas_programadas
    assert tarea.nombre == "avisar" and not tarea.sensible


@pytest.mark.parametrize(
    "cambio",
    [{"id": "pack_otro"}, {"desconocido": 1}, {"tareas_programadas": [{**TAREA, "nombre": "Con Espacios"}]}],
)
def test_un_manifiesto_invalido_dice_que_archivo_es(tmp_path, cambio) -> None:
    ruta = _escribir(tmp_path, **cambio)
    with pytest.raises(ValueError, match="pack_ejemplo"):
        manifiesto.leer(ruta)


# --------------------------------------------------------------------------- kit
async def test_el_kit_falla_si_el_pack_consulta_lo_que_la_prueba_no_preparo() -> None:
    with pytest.raises(AssertionError, match="no preparó"):
        async with PlataformaDePrueba().sesion():
            pass
    with pytest.raises(AssertionError, match="sin resultado"):
        await SesionDePrueba().execute("select 1")


async def test_el_sandbox_en_memoria_guarda_copias() -> None:
    s = SandboxEnMemoria()
    valor = {"a": 1}
    await s.guardar("x", "1", valor)
    valor["a"] = 2
    leido = await s.leer("x", "1")
    assert leido == {"a": 1} and await s.buscar("x", "a", 1) == leido and await s.listar("y") == []
    assert [await s.siguiente("n"), await s.siguiente("n")] == [1, 2]
