## Crear la tienda con IA (HU-TDA-14)

- El dueño responde cuatro preguntas y la IA le propone dos direcciones para su tienda. Elige una o ninguna: generar no toca su borrador, y elegir conserva sus textos, contacto, políticas, entregas y asistente. Puede volver a lo que tenía.
- Los colores salen del logo y los calcula el servidor: el logo no se manda a la IA.
- Los textos con cifras, envíos, garantías, descuentos u opiniones se cambian por los de la plantilla, y se avisa cuáles.
- Antes de generar se muestra el costo y hay que confirmarlo. Hasta 5 al día por negocio; si la IA no responde, no se cobra.
- Publicar una versión con contenido de la IA exige haberla abierto en la vista previa y confirmar que se revisó.
- El consumo de crear contenido con IA tiene renglón propio en el desglose de créditos (`generacion`), aparte de las respuestas del asistente. También separa lo ya consumido; el total no cambia.
- `register_task(..., reentregar=False)`: una tarea que cobra no se repite si el worker se cae a mitad.
- Migración `crm_0030`.
