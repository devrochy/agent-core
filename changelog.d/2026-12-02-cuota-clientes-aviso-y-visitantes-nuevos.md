## Cuota de clientes: aviso al dueño y tope de visitantes nuevos en el chat web (2026-12-02)

- Cuando el plan llega a su tope de `clientes`, el consumer descarta sin responder el primer mensaje de cualquier
  cliente nuevo (de cualquier canal) y lo único que dejaba era una línea de log. Ahora además avisa al negocio en su
  centro de notificaciones («Llegaste al tope de clientes de tu plan», crítica, sección Plan y consumo), una vez al día.
- Cada `visitor_id` nuevo del chat web crea un cliente y la cuota los cuenta a todos; rotar ids la llenaba en
  minutos. `POST /api/v1/public/web-chat/{key}/messages` ahora limita los visitantes NUEVOS: 10 por hora por
  (widget, IP) y 120 por hora por widget; pasado el cupo responde 429 `rate_limited`. Un visitante que ya escribió (o
  que recarga la página) no gasta cupo. Si Redis no responde, deja pasar, como el resto de los límites del chat web.
- No cambia cómo se cuentan los clientes ni los topes de los planes.
