## HU-CONN-34: el canal QR responde a quien WhatsApp identifica con un LID (2026-12-11)

- **Qué fallaba.** Un cliente que escribe por QR y que WhatsApp identifica con un LID (id interno, no un teléfono) no recibía respuesta: el id perdía su servidor y el envío salía a `<dígitos>@s.whatsapp.net`. En test, los 10 envíos a esos clientes fallaron.
- **Qué cambia.** El conector intenta pasar el LID a teléfono (`SenderAlt`, y si falta, `get_pn_from_lid` con tope de espera). Si no se puede, el id del cliente queda `whatsapp:<dígitos>@lid` y la respuesta sale al mismo identificador. Un LID se distingue por el servidor, no por el largo.
- `contact_phone` queda nulo para esos clientes y las tools que piden `customer_phone` no se ejecutan; el adaptador de Meta rechaza un destino que no es un teléfono.
- Adenda al ADR-0074; retoque del ADR-0228. Sin migración ni cambio de contrato.
- **No incluido:** reescribir el `external_id` de los clientes que ya llegaron como LID (migración de datos, con OK aparte) ni unir al mismo cliente con LID y con teléfono.
