## Ayuda de la plataforma: preguntar sin gastar créditos (2027-01-01)

- HU-AYU-04 (SPEC-64, ADR-0240). Chat de ayuda en `/api/v1/ayuda`, apagado con `AYUDA_ENABLED`: responde cómo se usa
  SolversHub con las secciones publicadas de la guía y sus enlaces, según el nivel de quien pregunta. Con límites por
  persona y por negocio, `Idempotency-Key` y conversaciones que solo ve su autor.
- No gasta créditos del negocio: `usage_ledger.kind = 'ayuda'` (migración 0176) con 0 créditos, y ninguna vista de
  consumo la muestra. `A_CARGO_DE_LA_PLATAFORMA` reemplaza las comparaciones sueltas con `eval`.
- Tope mensual de la plataforma (`AYUDA_TOPE_USD_MENSUAL`): al alcanzarlo responde solo con enlaces. Avisos al 80 % y
  al 100 % a `AYUDA_AVISO_EMAIL`. Los textos se vacían a los `AYUDA_RETENCION_DIAS` días.
- El panel clásico de costos y el consumo por modelo del editor de agentes ya no suman lo que paga la plataforma.
- Sentry ya no recibe el cuerpo, las variables ni los mensajes de error de las peticiones a `/api/v1/ayuda`.
- Una etiqueta de resultado que el modelo escriba mal (`sin_respondida`) se toma como «no lo encontré» en vez de
  responder 503, y una dirección web que esté tal cual en la guía ya no se borra de la respuesta (HU-AYU-08).
- `generar_estructurado` lee el primer objeto JSON completo e ignora los caracteres que el modelo agregue al final.
