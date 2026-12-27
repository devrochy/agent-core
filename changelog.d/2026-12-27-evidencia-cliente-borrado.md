## Fotos de un cliente borrado en la app del gestor (2026-12-27)

- La foto y el documento de un cliente borrado ya no se descargan por la API de campo
  (`GET …/clientes/{id}/evidencia/{ev_id}`), aunque se conserve la URL. Responde 404, también al propietario, igual que
  con una cartera borrada.
- Prueba nueva: la tarjeta de un cliente solo la ven su gestor y el propietario, no otro gestor del mismo negocio.
