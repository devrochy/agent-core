## ADR-0219: verificación del correo por código en el chat (2026-12-02)

- Propone que, en un negocio vendedor, `sub_inscribir` exija probar el control del correo (código de 6 dígitos enviado a
  ese correo y escrito en la conversación) antes de inscribir, en todos sus planes. Hoy solo la alta por landing lo
  verifica (ADR-0215). Enmienda la fila «OTP» de la tabla de alternativas de ADR-0125. Solo texto: la implementación va
  en PRs aparte, con el candado detrás de una bandera.
