## Chat web: el `visitor_id` debe ser imposible de adivinar (2026-12-02)

- En el chat web la única identidad del visitante es el `visitor_id` que manda el navegador: quien lo conoce lee y
  escribe su conversación (y, con ella, lo que las tools del negocio hacen por ese cliente). El servidor aceptaba
  cualquier texto de hasta 128 caracteres, como `juan` o `1`, que cualquiera adivina.
- `POST /messages`, `GET /messages` y `POST /tap` ahora exigen de 16 a 128 caracteres de `[A-Za-z0-9_-]`; si no, 422
  (`validation`, y `invalid_payload` en el toque de un botón). El widget alojado (`/w/<key>`) manda 32 caracteres hex de
  `crypto.randomUUID()` y no cambia. Quien integre la API pública con su propio cliente debe generar un id aleatorio
  de al menos 16 caracteres.
- Los clientes web que ya existían con un id corto dejan de ver su historial por esta vía (siguen en la base).
