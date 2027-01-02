## El chat web ya no dice «está escribiendo…» cuando nadie va a contestar (2027-01-02)

- `GET /public/web-chat/{key}/messages` devuelve `typing: false` si la conversación está en pausa o escalada, o si el negocio o el cliente están en pausa. Suma `waiting_for_person` para que el widget avise que responderá una persona. El motivo de la pausa no sale (A-62 del ciclo 2027-01-01).
