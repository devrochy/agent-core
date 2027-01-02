## Ayuda de la plataforma: preguntas sin respuesta y gasto (2027-01-01)

- HU-AYU-07 (SPEC-64, ADR-0240). Solo el master: `GET /api/v1/platform/ayuda/consultas` lista lo que se preguntó en
  todos los negocios (filtros `resultado` y `util`, sin decir quién preguntó) y `GET /api/v1/platform/ayuda/resumen`
  da las cifras del mes, el gasto frente al tope y el costo por cada 1.000 preguntas.
- Sentry tampoco recibe el cuerpo ni las variables de las peticiones a `/api/v1/platform/ayuda`.
