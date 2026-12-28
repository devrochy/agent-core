## App del gestor: permiso `ver_cartera` y fotos de clientes borrados (2026-12-27)

- La foto y el documento de un cliente borrado ya no se descargan por la API de campo
  (`GET …/clientes/{id}/evidencia/{ev_id}`), aunque se conserve la URL. Responde 404, también al propietario, igual que
  con una cartera borrada.
- Prueba nueva: la tarjeta de un cliente solo la ven su gestor y el propietario, no otro gestor del mismo negocio.
- El permiso `ver_cartera` se aplica en el servidor: sin él, el gestor recibe 403 al leer clientes, tarjeta, préstamos,
  notas, liquidaciones, notificaciones, evidencias y trayecto (agent-core#705). La lista de carteras y las escrituras no
  cambian. **Al desplegar:** quien no lo tenga encendido en Cobranza › Gestores › Permisos deja de ver su cartera.
