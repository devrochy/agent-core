## Set del verificador con fecha fija (2026-11-29)

- `tests/test_verificador_set.py::test_horarios_y_preguntas_en_active` falla desde el 2026-11-17: los
  borradores reales dicen «el 9 de noviembre» sin año y se resolvían contra la fecha real de hoy (la
  próxima ocurrencia pasaba a 2027), con 34 falsos positivos de `horario_sin_evidencia`.
- `evals/verificador.py`: los casos sin `ahora` usan `AHORA_DEL_SET` (2026-11-09, el día de la
  grabación). Sin cambios en el verificador ni en el set.
