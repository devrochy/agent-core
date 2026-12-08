## Planes: el código es único sin distinguir mayúsculas (#673)

- Crear `BASICO-QA` con `basico-qa` ya existente responde 409 `codigo_duplicado` en vez de aceptarlo y dejar la inscripción en 500 (`MultipleResultsFound`). Migración `pack_subscriptions_0016`: el índice único pasa a `lower(codigo)` (mismo nombre); los repetidos previos por capitalización se desambiguan con sufijo `-2`, `-3`.
