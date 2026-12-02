## Seguridad de las tools declarativas del negocio (2026-12-01)

- Identidad del cliente atada a la tool: los placeholders `{ctx.customer_phone}`, `{ctx.customer_id}`,
  `{ctx.customer_external_id}` y `{ctx.conversation_id}` de la URL o el cuerpo salen de la identidad que
  fija el core (`ToolContext.identidad_cliente`), nunca de los argumentos del LLM. El teléfono y el
  `external_id` solo existen en WhatsApp y Telegram (verificados por el proveedor); en el chat web no se
  emiten. Sin identidad la tool no llama a nadie. Una clave `{ctx.…}` desconocida descarta la tool al guardarla. Es opt-in: las tools
  que no usan `{ctx.…}` no cambian (ADR-0218).
- Un `{arg}` de la ruta de la URL ausente, vacío o hecho de puntos (`.`, `..`) ya no se interpola como
  cadena vacía: la tool devuelve error sin llamar a la API (antes `/orders/{id}` salía como `/orders/`).
- Los POST declarativos piden la confirmación del cliente sin depender de la casilla
  `requiresConfirmation` del binding: la marca `sensible` de la tool ahora sí se aplica (el loop solo
  la leía de las tools del host). Un GET no pide confirmación.
- Los argumentos se validan contra el `parameters` de la tool antes de llamar (tipo, `required`, `enum`,
  rangos, `pattern`, `additionalProperties`), con el validador de las opciones directas. El error nombra
  el campo y no repite el valor recibido. Una tool sin `parameters` no cambia.
- Efecto visible: un negocio con `parameters` mal declarado (p. ej. un entero que el modelo manda como
  texto) empieza a rechazar esas llamadas. Revisar los esquemas de los negocios antes de desplegar.
- Los `pattern` del esquema que pueden congelar el worker (repeticiones anidadas como `^(a+)+$`,
  alternativas dentro de un bucle, referencias hacia atrás, demasiadas repeticiones sin límite) no se
  guardan (`patron_inseguro`, en el editor del agente y al guardar la versión). Si una versión ya guardada
  trae uno, la tool falla cerrado. Con `pattern` en el esquema, los textos se topan en 256 caracteres.
