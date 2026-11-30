"""Smoke de test 2026-11-30 · el motor deja de ejecutar una acción que ya falló varias veces en el turno.

`sub_inscribir` falló cinco veces seguidas con `faltan_datos`; el modelo cambió un campo vacío entre intentos (el
hash de los argumentos distinto) y el turno terminó escalando por `max_iterations`. El freno cuenta por acción, en el
turno, y se reinicia cuando cambia algo del recorrido. Puro, sin BD.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from core.kernel.procedures import motor, textos
from core.kernel.state import Evento

TURNO = uuid.uuid4()
OTRO_TURNO = uuid.uuid4()


def _ev(seq: int, tipo: str, turno=TURNO, **data) -> Evento:
    return Evento(seq=seq, type=tipo, data=data, actor="tool", created_at=datetime.now(UTC), turn_id=turno)


def _intento(seq: int, accion="sub_inscribir", turno=TURNO) -> list[Evento]:
    return [_ev(seq, "action_requested", turno, action=accion), _ev(seq + 1, "action_failed", turno, action=accion)]


def test_cuenta_los_fallos_de_la_accion_en_este_turno() -> None:
    eventos = [_ev(1, "stage_entered", to_stage="pagar"), *_intento(2), *_intento(4)]
    assert motor.fallos_de_accion_en_el_turno(eventos, "sub_inscribir", TURNO) == 2
    assert motor.fallos_de_accion_en_el_turno(eventos, "sub_link_pago", TURNO) == 0


def test_el_tercer_fallo_ya_frena_el_cuarto_intento() -> None:
    eventos = [_ev(1, "stage_entered", to_stage="pagar"), *_intento(2), *_intento(4), *_intento(6)]
    assert motor.fallos_de_accion_en_el_turno(eventos, "sub_inscribir", TURNO) >= motor.MAX_FALLOS_DE_ACCION_POR_TURNO
    # Con dos fallos todavía hay un reintento (un fallo de red o un dato que el modelo corrige).
    assert motor.fallos_de_accion_en_el_turno(eventos[:5], "sub_inscribir", TURNO) < motor.MAX_FALLOS_DE_ACCION_POR_TURNO


def test_los_fallos_de_un_turno_anterior_no_cuentan() -> None:
    """El cliente pudo arreglar lo que faltaba entre turnos: el reintento del turno siguiente es válido."""
    eventos = [*_intento(1, turno=OTRO_TURNO), *_intento(3, turno=OTRO_TURNO), *_intento(5, turno=OTRO_TURNO), *_intento(7)]
    assert motor.fallos_de_accion_en_el_turno(eventos, "sub_inscribir", TURNO) == 1


def test_un_cambio_del_recorrido_reinicia_la_cuenta() -> None:
    for cambio in ("slot_set", "slot_cleared", "stage_entered", "revalidated", "confirmed"):
        eventos = [*_intento(1), *_intento(3), _ev(5, cambio, slot="documento"), *_intento(6)]
        assert motor.fallos_de_accion_en_el_turno(eventos, "sub_inscribir", TURNO) == 1, cambio


def test_sin_turno_conocido_no_frena() -> None:
    assert motor.fallos_de_accion_en_el_turno([*_intento(1), *_intento(3), *_intento(5)], "sub_inscribir", None) == 0


def test_el_mensaje_al_modelo_sale_del_catalogo_y_le_dice_que_explique_y_espere() -> None:
    texto = textos.mensaje("accion_repetida", accion="sub_inscribir")
    assert "sub_inscribir" in texto and "no la vuelvas a llamar" in texto and "{" not in texto
