## El agente busca en sus documentos antes de decir que no tiene un dato (2026-12-18)

- `buscar_conocimiento` y el playbook `conocimiento` ya no hablan solo de preguntas de una tienda (productos, precios, envíos). El agente busca en los documentos que le subió el dueño antes de responder sobre cualquier tema que no esté en la conversación, sobre todo si nombran algo propio, y nunca dice que no tiene un dato sin buscar en ese turno. Visto en test: un asistente personal con los documentos de un proyecto de vivienda respondía «no tengo nada guardado» sin buscar (`pack_knowledge` 0.4.1).
