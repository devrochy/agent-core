# ADR-0228 — Acceso restringido a una conexión: solo escriben los contactos autorizados

- **Estado:** aceptado (2026-12-10, por decisión del dueño en las tres preguntas de «Decisiones del dueño»). Sin código todavía.
- **Fecha:** 2026-12-10
- **Resuelve:** el punto «Qué no decide» de ADR-0227 (asistente personal, agent-core#1059): cómo se reconoce a la persona y cómo se impide que otro le escriba a su asistente.
- **Enmienda:** [ADR-0205](0205-coordinador-receptor-y-lead-base.md) §7 y §9 (el lead base y el aviso de lead nuevo no aplican en una conexión restringida).
- **Usa:** invariantes 1 (multi-tenant con RLS), 3 (cero prompts en código), 7 (lo que llega de fuera es dato) y 8 (sin borrado físico); ADR-0068 (autovinculación por código), ADR-0122 y ADR-0200 (pausa de conexiones), ADR-0199 (canal Telegram), ADR-0045 (cuota de clientes).

## Contexto
Hechos de hoy (develop `70a3f793`), verificados en el código:
- Quien escribe por un canal es un `Customer`, buscado o creado por `tenant_id + channel + external_id` en
  `_resolve_conversation` (`core/orchestrator/consumer.py`). Al crearlo se descuenta la cuota `clientes`.
- Esa resolución corre **antes** de `politicas_de_entrada` (`core/kernel/ingress.py`): cuando una política corta el
  turno, el cliente ya existe, la cuota ya se gastó y el mensaje ya está guardado.
- No hay lista de contactos permitidos ni bloqueados por conexión o negocio. `channel_connections` no tiene
  `visibility`, `audience` ni `scope`. La pausa existente (ADR-0122, ADR-0200) apaga el bot, no filtra remitentes.
- El equipo no se distingue de un cliente en el turno: `ToolContext` no trae un rol. Los colaboradores (ADR-0048,
  ADR-0174) son identidades del panel, sin número de canal asociado.
- Las reglas del Coordinador filtran por `channel` y por `customerFact`, no por remitente. Un `customerFact` lo puede
  escribir una tool a partir de lo que dice el cliente, así que no sirve como control de acceso.
- Cada canal autentica al remitente de forma distinta: WhatsApp (Meta y Twilio) y Telegram validan la firma del
  webhook y entregan un identificador del remitente; el chat web solo trae un `visitor_id` que cualquiera puede
  conocer.

## Decisión
Una conexión tiene un **acceso**: `publico` (como hoy, por defecto) o `restringido`. En una conexión restringida,
solo los **contactos autorizados** de esa conexión pueden escribir. Todo otro remitente se descarta antes de crear
`Customer`, antes de gastar cuota y antes de llamar a un modelo.

Detalle:
1. **La restricción es propiedad de la conexión, no del cliente.** Un mismo número puede ser un cliente en una
   conexión pública y el dueño en una restringida. Por eso la lista cuelga de la conexión y no de `customers`.
2. **Dónde se aplica.** Al inicio de `_resolve_conversation`, con la conexión, el canal y el `external_id` normalizado
   que ya trae el mensaje. No en `politicas_de_entrada`: allí el cliente ya fue creado y la cuota ya gastada.
3. **Qué pasa con un remitente no autorizado.** Silencio: no se responde, no se guarda conversación y no se crea
   cliente. Se registra el rechazo en `audit_log` (conexión, canal, remitente, hora), con un tope de registros por
   remitente y por hora para que un atacante no llene la tabla. Responder confirmaría que el número existe y
   permitiría usar el canal como relé.
4. **Canales admitidos en la primera versión.** WhatsApp (Meta, Twilio y QR, este último solo con vínculo por código;
   ver la adenda) y Telegram, donde la plataforma del canal autentica al remitente. El chat web no se admite: su identidad es un `visitor_id` sin verificar. Una
   conexión web no puede pasar a `restringido`.
5. **Datos.** Tabla nueva `connection_authorized_contacts`: `tenant_id`, `connection_id`, `canal`,
   `external_id` normalizado (E.164 en WhatsApp; en QR, el id que entregue el conector, que puede ser `whatsapp:<id>@lid`, ver la adenda del ADR-0074; identificador de usuario en Telegram), `etiqueta`, `creado_por`,
   `created_at`, `deleted_at`. RLS forzada con política de aislamiento y clave foránea compuesta
   `(tenant_id, connection_id)`; índice único parcial por `(tenant_id, connection_id, canal, external_id)` sobre las
   filas vivas. Sin borrado físico (invariante 8).
6. **Alta de un contacto.**
   - **WhatsApp:** quien administra la conexión escribe el número. No hace falta verificarlo: Meta o Twilio ya
     autentican al remitente cuando escribe.
   - **Telegram:** el número no basta, porque Telegram identifica por id de usuario. El panel genera un código de un
     solo uso con vencimiento corto (en Redis, no en base) y la persona lo envía al bot; el bot vincula su id de
     usuario. Es el mismo patrón de ADR-0068.
7. **Quién administra la lista.** Quien ya puede editar conexiones en el panel (permiso de conexiones del dueño y del
   master). Cada alta y baja queda en `audit_log`.
8. **Lo que no ocurre en una conexión restringida.** No se crea fila de lead base ni se avisa «lead nuevo»
   (enmienda de ADR-0205 §7 y §9): la persona autorizada no es un prospecto.
   **Lo que sí ocurre:** el contacto autorizado es un `Customer` normal y **cuenta en la cuota `clientes`**
   (ADR-0045), igual que cualquier cliente. La cuota se gasta solo cuando un contacto autorizado escribe por primera
   vez, nunca por un remitente rechazado (punto 2).
9. **Invariante con el asistente personal.** El tipo `personal` (ADR-0227) solo puede ser agente por defecto o
   destino de ruteo de una conexión restringida. Publicar una release que lo ponga en una conexión pública falla en
   el build con `personal_en_conexion_publica`, igual que otras invariantes del build (ADR-0192 §2).
10. **Conexión restringida sin contactos.** No atiende a nadie, y el panel lo avisa en vez de dejarla muda sin
    explicación. Pasar una conexión a `restringido` no borra sus conversaciones anteriores.

### Decisiones del dueño (2026-12-10)
- **Remitente no autorizado: silencio** (punto 3), sin respuesta fija.
- **Canales de la primera versión: WhatsApp y Telegram**, sin chat web (punto 4).
- **Los contactos autorizados sí cuentan en la cuota de clientes** (punto 8). Se acepta el costo: un plan con cupo
  pequeño se puede llenar con contactos internos, y quien administre el plan lo ve en Clientes.

## Alternativas consideradas
| Opción | Por qué no |
|---|---|
| Autorizar por un hecho del cliente (`customerFact`) o una regla del Coordinador | El hecho lo puede escribir una tool a partir de lo que dice el remitente, y la regla corre cuando el cliente ya existe y se pagó el turno |
| Pedir un PIN o frase secreta dentro de la conversación | El mensaje ya llegó al modelo y gastó crédito; permite fuerza bruta y deja la clave en el historial |
| No restringir y confiar en que solo el dueño conoce el número (hoy) | Cualquiera que lo conozca gasta créditos y accede a datos personales |
| Un indicador `autorizado` en `customers` | La audiencia es de la conexión, no del cliente; el mismo contacto puede ser cliente en una y dueño en otra |
| Reutilizar colaboradores (`tenant_user`, ADR-0048/0174) | Son cuentas del panel sin número de canal: obligaría a que cada persona tenga login y mezcla dos identidades |
| Guardar la lista en `channel_connections.settings` (JSONB) | Sin unicidad, sin auditoría por fila y sin borrado lógico |
| Restringir también el chat web con un código | El `visitor_id` no autentica a la persona; haría falta un flujo de verificación completo, que es otra decisión |

## Consecuencias
**Positivas:**
- El asistente personal se puede usar de verdad: nadie más le escribe y no se gasta un modelo en desconocidos.
- Sirve también para otros canales de uso interno del negocio (por ejemplo, uno del equipo), sin un concepto nuevo.
- La restricción corta antes de crear datos, así que un remitente rechazado no crea cliente ni gasta cuota.

**Negativas / lo que aceptamos pagar:**
- Una tabla nueva, una pantalla de acceso en la conexión y un cambio en el camino caliente del consumidor.
- Quien se equivoca de número no recibe ninguna pista; hay que mostrar los rechazos recientes en el panel.
- La normalización del identificador es delicada. WhatsApp Web puede identificar a un remitente con un id distinto
  del número de teléfono (comprobado en la adenda: ocurre en ≈ 19 % de los remitentes QR de test).
- Los contactos autorizados ocupan cupo de `clientes` y aparecen en Clientes como cualquier otro.

**Qué haría que revisáramos esto:** que en los primeros 30 días más del 5 % de los remitentes rechazados en conexiones
restringidas terminen autorizados después (señal de números mal normalizados o de un alta confusa), o que aparezca un
segundo caso de uso que necesite roles dentro de la lista (dueño frente a equipo) y no solo «autorizado».

## Impacto en el código
- Migración nueva `connection_authorized_contacts` con `tenant_id`, RLS forzada y política (skill `db-migration`).
- `core/orchestrator/consumer.py` (`_resolve_conversation`): comprobar el acceso antes de buscar o crear el `Customer`.
- `core/db/models.py` y `channel_connections.settings` o columna `acceso` (a decidir en la HU: una columna enumerada es
  más segura que una clave en JSONB).
- API `/api/v1/admin/connections/{id}/access` (leer y cambiar el acceso, listar, agregar y quitar contactos) y
  `docs/openapi.json`.
- `core/releases/build.py`: nueva invariante `personal_en_conexion_publica`.
- Canal Telegram (`packages/channel-telegram`) y conector QR (`core/waweb`): comando de vinculación con código de un solo uso.
- Leads (`core/leads`): omitir el lead base y el aviso en conexiones restringidas.
- Panel y APK: pestaña «Acceso» en la conexión y lista de rechazos recientes.
- Sin cambios en `packages/contracts` (`agentspec/3` ni `kernelspec/1`).

## Adenda (2026-12-11): canal QR solo con vínculo por código

**Qué se comprobó** (lectura de `core/waweb/backend_neonize.py` y `core/waweb/inbound.py` en `develop`, y consulta de solo lectura a la base de test):
- El conector toma `source.Sender` como remitente. Si es un LID (id interno de WhatsApp que no es un teléfono), usa `SenderAlt` (el teléfono real) solo cuando viene informado; si no viene, se queda con el LID y `_jid_number` guarda esos dígitos como si fueran un teléfono (`whatsapp:+<dígitos>`).
- En los clientes de conexiones QR de test, 74 tienen 12 dígitos (teléfono colombiano), 9 tienen 14 y 9 tienen 15 (no son teléfonos), y 2 tienen 11. Los 18 de 14 y 15 dígitos son ≈ 19 % de 94 y son personas reales con conversaciones.
- Los mensajes de grupo y los propios se descartan antes del turno (`IsGroup`, `IsFromMe`).
- **No comprobado:** no se midió en vivo ni se sabe por qué falta `SenderAlt` en esos casos.

**Decisión del dueño (2026-12-10):** el canal QR se admite en una conexión restringida **solo con vínculo por código**, no por número.
1. En QR el panel no permite agregar un contacto escribiendo su número; la API rechaza esa alta con un error que indica usar el código.
2. El panel genera un código de un solo uso con vencimiento corto (Redis, mismo patrón que Telegram y ADR-0068). La persona lo envía al número conectado; el conector guarda como `external_id` el identificador que llegue, sea teléfono o LID.
3. El corte del punto 2 compara con ese mismo identificador, así que una persona vinculada con LID sigue reconocida mientras WhatsApp la entregue como LID.
4. Meta y Twilio no cambian: siguen por número (puntos 4 y 6).

**Consecuencias:**
- Quien se vincula por QR depende de que su identificador no cambie. Si WhatsApp pasa a entregarla con otro (por ejemplo, ahora con `SenderAlt`), el corte la rechaza y el rechazo aparece en los rechazos recientes del panel; basta repetir el código. Cuenta para la condición de revisión del 5 %.
- **Resuelto fuera de este ADR:** la respuesta a un cliente que llegó como LID fallaba (se enviaba a `<dígitos>@s.whatsapp.net`). Lo corrige la adenda del ADR-0074 (HU-CONN-34): el id del cliente conserva `@lid`. El corte de acceso compara con ese mismo id, y la normalización de un contacto autorizado por QR no debe convertirlo a E.164.

**Impacto en el código:** el de la sección anterior más el comando de vínculo en el conector QR y el rechazo del alta por número en conexiones QR. Sin cambios en `agentspec/3` ni `kernelspec/1`.
