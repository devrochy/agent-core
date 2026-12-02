## Tests de calendario: la cita cae en día hábil (2026-12-02)

- Tres tests de integración de `test_calendar_interno.py` creaban la cita para «hoy + N días» sin mirar el día de la
  semana: cuando caía en domingo la API respondía 400 `fuera_de_horario` y el CI de cualquier PR se ponía rojo ese día
  (pasó el miércoles 2 de diciembre con `test_tipos_con_color_y_codigo_api`, +4 días; ya había pasado el 2026-10-08).
  Ahora avanzan hasta un día entre lunes y viernes. Solo cambian los tests.
