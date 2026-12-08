## Calendario: eliminar una agenda cuyas citas chocan en el destino responde 409 (#709)

- `POST /pack/calendar/calendars/{id}/delete` con `move_to` revisa antes si alguna cita futura choca con una del destino (la base lo prohíbe por solape) y responde 409 `citas_en_conflicto` con las horas que chocan, sin mover ni perder nada. Antes: 500. Si el choque aparece por carrera, también 409 y se revierte todo.
