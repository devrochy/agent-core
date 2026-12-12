## Captación de inmuebles por conversación (2026-12-12)

- HU-INMO-18 (parte 1: chat). `pack_inmobiliario` 0.12.0: tres tools nuevas (`inmo_iniciar_captacion`, `inmo_actualizar_captacion`, `inmo_enviar_captacion`) sobre un borrador por propietario. La ubicación sale del lugar confirmado (pin o dirección geocodificada), las fotos se copian de los mensajes entrantes de la conversación y la autorización de datos se exige al core (`tratamiento_datos`, versión del aviso): sin ella no se envía. Enviar marca posibles duplicados (mismo tipo a ≤ `distancia_duplicado_m`), abre la oportunidad de captación y avisa por push al asesor de la zona.
- Config del pack: `fotos_minimas`, `fotos_maximas`, `distancia_duplicado_m`, `formulario_activo`, `formulario_origenes` (el formulario público llega en la parte 2).
- Core: `aviso_chat.mostrar_aviso_pendiente` (función pública para que una habilidad deje el aviso pendiente de respuesta). Supresión del titular: retira también su borrador de captación abierto.
- Sin migración nueva.
