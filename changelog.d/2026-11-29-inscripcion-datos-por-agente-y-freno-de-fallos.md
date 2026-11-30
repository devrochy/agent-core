## Inscripción: la cotización pide lo mismo que valida `inscribir`, y un fallo en bucle ya no escala (2026-11-29)

Smoke de test (Gimnasio Pollito): `sub_inscribir` falló cinco veces con `faltan_datos` y la conversación escaló por
`max_iterations`; además la ficha del cliente quedó vacía aunque ya había dado nombre, correo y teléfono.

- **Una sola lista de datos requeridos.** `pack_subscriptions.inscripcion._requeridos_del_turno` (lista del módulo con la
  política de datos del agente en foco) la usan `cotizar` (los `pide_*` del procedimiento) e `inscribir`. Antes la
  cotización ignoraba la política por agente: con `id_document: requerido` decía `pide_documento=false`, el agente nunca
  pedía el documento y la inscripción lo exigía.
- **El error dice qué falta.** `SubscriptionError.as_result` ahora lleva `faltan`, `faltan_datos`, `campo` y `opciones`
  (antes solo `error` y `status`, y el modelo reintentaba a ciegas). El mensaje de `faltan_datos` nombra los campos
  («Faltan datos del cliente: documento de identidad…»). El token y los documentos de los términos siguen sin llegar al modelo.
- **Freno de acciones que fallan en bucle** (adenda de ADR-0113). Tras 3 `action_failed` de la misma acción en el turno,
  sin cambio del recorrido de por medio (dato nuevo, otra etapa, confirmación), el motor la niega con el mensaje
  `accion_repetida` y el modelo le explica al cliente lo que falta en vez de agotar `max_iterations` y escalar.
- **Los datos del cliente llegan a su ficha.** `sub_inscribir` copia nombre, correo y teléfono al perfil (`name`,
  `email`, `phone`) por la puerta de los agentes (`datos_cliente.guardar`, con consentimiento y `writeNamespaces`)
  ANTES de inscribir: aunque la inscripción falle, no se le vuelve a pedir lo que ya dijo. El documento no se guarda.
- Sin cambios de esquema, de contratos ni de OpenAPI. Tras desplegar, la conversación escalada no se destraba sola:
  se prueba en una conversación nueva.
