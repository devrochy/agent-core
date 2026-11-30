## Agenda: un bloqueo ya no se puede reservar (2026-11-29)

- HU-CAL-01/02. La validación dura de `create_calendar_event` y `update_calendar_event` corre en
  los **dos modos** (`interno` y `google`). Antes `source == "google"` saltaba toda la validación:
  los bloqueos del panel viven solo en `pack_calendar_blocks` (nunca se empujan a Google), así que
  el asistente agendaba encima de un "fuera de oficina".
- En modo Google la disponibilidad (`check_availability`, `find_next_available` y el resolver
  `horario_ofrecido`) une Google con las citas locales y los bloqueos también con **una sola
  agenda** (antes solo lo hacía con varias).
- Los rechazos (`occupied`, `outside_hours`, `in_past`) traen `free_slots` del día y `next_days`
  con los próximos días con cupo, para que el asistente ofrezca una alternativa en vez de solo
  decir "ocupado". Fail-open: si el calendario no responde, el rechazo sale igual sin alternativas.
- El alta y el arrastre desde el panel/API (`POST/PATCH /api/v1/pack/calendar/appointments`)
  validan bloqueos y horario, no solo el solape cita-vs-cita.
- El sandbox de «Probar asistente» valida contra la agenda real antes de simular la cita, así que
  la prueba del panel se comporta como producción.
