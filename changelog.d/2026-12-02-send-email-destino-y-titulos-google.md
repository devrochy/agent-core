## `send_email` solo al cliente y sin títulos de Google en la disponibilidad (2026-12-02)

- La tool `send_email` armaba el destinatario con lo que decía el LLM y lo enviaba desde la cuenta de correo del
  negocio a cualquier dirección: un cliente (o un texto inyectado) podía usarla para mandar spam o phishing con la
  identidad del negocio, y el mensaje caía en la conversación de otro cliente por correo si ya existía. Ahora solo
  envía a una dirección que el cliente escribió en un mensaje de esta conversación, que está en su perfil (`email`,
  `correo`…) o es su identidad en el canal de correo. Sin cliente o sin conversación no envía. Responde
  `destinatario_no_permitido` y le pide al modelo que pida la dirección al cliente. `core/tools/destino_correo.py`.
- La disponibilidad de una agenda en modo Google (`check_availability`, `find_next_available`) devolvía al modelo el
  título de cada evento ocupado (`busy_slots[].summary`), que puede llevar el nombre de otro cliente o notas privadas
  del dueño. Ahora devuelve `(ocupado)`, igual que ya hacía la agenda local.
- La descripción de la tool no cambia: no invalida los cassettes del gate de evals.
