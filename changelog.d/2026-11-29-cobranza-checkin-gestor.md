## Cobranza: check-in del gestor y validación de zona (HU-COB-03, SPEC-56, 2026-11-29)

- Migración `pack_cobranza_0021` (idempotente, aditiva): la visita y el pago guardan `gestor_lat`,
  `gestor_lng`, `precision_m`, `capturado_en`, `distancia_m` y `zona_estado` (`en_zona`, `fuera_de_zona`,
  `sin_posicion`, `sin_referencia`); `radio_zona_m` por cartera (150 m por defecto, acotado a 20–5000).
- `pack_cobranza/checkin.py`: la app manda `ubicacion {lat, lng, precisionM, capturadoEn}` en la visita o en
  el evento offline; el servidor calcula la distancia al cliente y la zona, y nunca confía en una zona o
  distancia que venga del cliente. Fuera de zona **no bloquea**: se registra, se marca y avisa al
  propietario en el centro de notificaciones (`cobranza.visita_fuera_de_zona`, sin coordenadas en el aviso).
- Los eventos offline conservan la posición del momento de captura (`capturadoEn`); reintentar no duplica la
  visita ni el aviso.
- Admin: `GET /portfolios/{id}/checkins` (visitas de 30 días con su zona, filtro `solo_fuera_de_zona`) y
  `radio_zona_m` en la configuración de la cartera. La API del gestor expone `radioZonaM` en la config y
  `zonaEstado`/`distanciaM` en la visita.
