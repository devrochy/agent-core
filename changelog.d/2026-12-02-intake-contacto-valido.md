## El formulario de leads ya no puede enganchar al visitante del chat web (2026-12-02)

- El intake público de leads (`POST /api/public/leads/{slug}`) usaba el correo o el teléfono del formulario, sin validar,
  como `external_id` del cliente del canal `web`: el mismo espacio donde el chat web guarda a sus visitantes
  (`web:<visitor_id>`). Quien enviara `email = "web:<visitor_id>"` enganchaba el cliente de ese visitante y le rellenaba
  nombre y teléfono sin verificar.
- Ahora el correo debe tener forma de correo (sin `:`, hasta 254 caracteres) y el teléfono no puede llevar `:`; si no, 422
  `validation`. Los formularios con un correo o teléfono normales no cambian.
- No cambia los clientes que ya existen ni la identidad de los leads.
