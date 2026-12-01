## Chat web con botones interactivos y «escribiendo» (2026-11-30)

- **C3 de las opciones directas (ADR-0172).** El canal `web` pasa a declarar `botones` y `lista` en
  `connection_types.CAPACIDADES_POR_TIPO`: una plantilla con opciones ya no sale como texto numerado, el widget
  recibe el interactivo en `GET /api/v1/public/web-chat/{key}/messages` y lo pinta. Deja de interpretar la respuesta
  «1»/título (`respuesta_numerica`): con botones, el cliente toca.
- **Toque por el mismo camino que WhatsApp.** Nuevo `POST /api/v1/public/web-chat/{key}/tap`: misma clave pública,
  `Origin`, rate limit y Turnstile que los mensajes; valida la forma del payload y lo encola al MISMO stream con
  `interactive_id`. Así lo atiende el consumer igual que un botón de WhatsApp: el resolver de opciones directas
  (`opt:`/`optc:`/`optn:`), la confirmación firmada del motor (`confirmar:`) o el dato de un procedimiento
  (`prefijo:valor`). El toque queda además como mensaje entrante del visitante en el historial.
- **Adaptador web.** `WebOutbound.send_interactive` devuelve un id sintético: el mensaje ya está persistido con su
  `interactive` y el widget lo lee por polling; el trabajador de salida lo marca `sent`.
- **Indicador «escribiendo».** La respuesta de polling suma `typing`: verdadero mientras la última entrada del
  visitante siga sin respuesta (ventana de 90 s). El widget lo usa para el globo de puntos y lo enciende también de
  forma optimista al enviar o tocar, con tope propio.
- **Avisos por evento.** El puente de un evento a una plantilla con opciones manda al chat web el interactivo (antes
  el menú numerado). La guarda de «conversación activa» que protege a los menús numerados de QR/Messenger/Instagram
  ya no frena al chat web: sus botones no se comen un «1» del cliente.
- Sin migración de esquema. Tests: capacidades/cascada, adaptador web, guardas y encolado del endpoint de toque y
  parser puro del widget en la landing.
