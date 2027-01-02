## Pendientes del chat (2027-01-02)

- El botón «Confirmar» se evalúa con la versión publicada que usa la conversación. Antes se usaban las definiciones del servidor: tras un despliegue, y hasta republicar, el toque se perdía. Un botón de una versión retirada o de algo que el cliente ya rechazó no confirma nada.
- Ventas (`pack_commerce` 4.25.0): si el cliente pide una forma de pago que el negocio no tiene activa, el servidor no deja guardar otra hasta que el agente se la nombre y el cliente conteste o elija.
- Agenda (`pack_calendar` 2.10.6): el agente recibe la descripción del tipo de cita, en una línea y hasta 300 caracteres.
- Publicar una versión o probarla con una parte de los clientes responde 409 `agente_por_defecto_pausado` si su agente por defecto está en pausa (enmienda 2027-01-02 de ADR-0200). Volver atrás sigue sin esta guarda.
