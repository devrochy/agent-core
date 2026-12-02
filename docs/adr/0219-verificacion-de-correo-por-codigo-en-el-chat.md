# ADR-0219 — Verificación del correo por código en el chat antes de inscribir

- **Estado:** aceptado (2026-12-02), firmado por el dueño. Revisado por el agente `arquitecto` el mismo día (dos defectos
  de fondo y varias correcciones, ya incorporados). El código va en PRs aparte (ver «Plan de implementación»).
- **Fecha:** 2026-12-02
- **Contexto:** auditoría de `sub_inscribir` (2026-12-02). El dueño eligió cerrar el hueco del todo (opción C de la nota
  «correo no verificado en el alta por chat») y pedir el código también en los planes de pago.
  **Enmienda:** ADR-0125 (su tabla de alternativas descartó «Verificar el correo o el teléfono antes del alta (OTP)»
  porque «las señales cubren lo demás»; la auditoría mostró que no cubren la propiedad del correo, y ADR-0215 ya
  estableció el principio «correo verificado antes de crear nada» para la landing). **Extiende:** ADR-0215 al chat.
  **No cambia:** `@agentcore/contracts` (invariante 4), la firma de `inscribir` ni el alta por landing o panel.

## Contexto

Hoy quien chatea con el agente de ventas de un **negocio vendedor** puede inscribirse con el correo de otra persona:

1. `sub_inscribir` (`core/subscriptions/tools.py`) toma `customer_data.email` del modelo y lo pasa a `inscribir`
   (`origen="agente"`, el único camino con ese origen). `validar_datos` solo recorta y pasa a minúsculas.
2. Si el alta pasa los controles de ADR-0125, `core/provisioning/consumer.py` crea el negocio y `owner.py` manda a ese
   correo el acceso («Tu acceso a SolversHub», con enlace de un solo uso). El destinatario no pidió nada.
3. Los controles que existen miden teléfono, documento, cliente y un segundo Free con el mismo correo (que va a
   revisión); ninguno prueba que el correo sea de quien escribe.
4. La alta por landing sí lo prueba (ADR-0215 §2), con cupos por correo, por IP y diario que fallan cerrados.

Ese daño (un negocio creado a nombre de un tercero y el correo de acceso) **solo existe en los vendedores**: el
antiabuso ya se limita a ellos (`preparar_pedido_de_alta` corta si `es_vendedor` es falso). Un negocio que no vende
negocios y usa suscripciones para sus propios clientes no manda correo ni crea nada fuera de sí: para él no hay hueco.

## Decisión

**En un negocio vendedor, antes de inscribir por chat, el servidor exige que el cliente pruebe que controla el correo:
recibe un código de 6 dígitos en ese correo y lo escribe en la conversación. El candado vive en el servidor
(`sub_inscribir` lo comprueba), no en el prompt. Se pide para todos los planes del vendedor, Free y de pago.**

### 1. Alcance: solo vendedores
- La tool y el candado aplican solo si `es_vendedor(negocio)`. En cualquier otro negocio no cambia nada.
- `sub_cotizar_inscripcion` devuelve un dato calculado por el servidor, `pide_verificar_correo` (verdadero si el negocio
  es vendedor y el plan pide correo). La etapa nueva del procedimiento depende de ese slot, no de `pide_email`.

### 2. La tool `sub_verificar_correo`
Tool del core, en `core/subscriptions/tools.py` junto a `sub_inscribir` (el candado y la tool comparten estado, el core
no importa de un pack y usa Redis, `rate_limit`, `send_system_email` y `es_vendedor`). La lógica de estado, cupos y
envío vive junto al antiabuso del alta, no en un servicio genérico (no hay un segundo caso de uso). Entra en
`SOLO_PROCEDIMIENTO` con `solo_con_motor_activo`: si no, sería `always_available`, cambiaría el prompt de todos los
agentes con suscripciones y dejaría la acción `enviar` fuera del procedimiento.

Dos acciones:
- `enviar {email}`: valida el correo (`correo_valido`, un solo destinatario, ASCII estricto como el endurecimiento de
  ADR-0215), genera el código, guarda su hash y envía.
- `confirmar {codigo}`: compara con el pendiente del cliente y, si coincide, deja el marcador de verificado.

**La tool no devuelve el código.** El cliente lo escribe en el chat, así que queda en el historial y en lo que ve el
modelo; es un dato de un solo uso y de 15 minutos, no un secreto de largo plazo. Los resultados son códigos de estado
(`codigo_enviado`, `verificado`, `codigo_incorrecto`, `codigo_vencido`, `demasiados_intentos`, `limite_alcanzado`,
`verificacion_no_disponible`); la guía al modelo vive en el procedimiento y el playbook, no en `.py` (invariante 3).
`enviar` no consulta clientes, suscripciones ni altas por correo: no hay oráculo de cuentas (regla explícita, como el
«202 uniforme» de ADR-0215).

### 3. El correo
Asunto fijo y cuerpo con solo el código, su vigencia y «si no lo pediste, ignora este correo». **Sin texto tecleado por
el usuario** (sirve para phishing). Sale por el SMTP de sistema (`send_system_email`, el mismo de los enlaces de acceso:
ADR-0123, como cita ADR-0215). Sin SMTP configurado, sin Redis o con el envío fallido, no queda nada pendiente
(se borra) y la tool responde `verificacion_no_disponible`: falla cerrado y el agente deriva a una persona.

### 4. Dónde se guarda (solo Redis; sin migración)
Todas las claves llevan el `tenant_id` (invariante 1), incluido el cupo por correo: no cruza negocios.
- **Código pendiente**, por (negocio, cliente): hash, correo exacto e intentos. Se lee y se escribe de forma atómica.
- **Marcador de verificado**, por (negocio, cliente, huella del correo exacto, normalizado como `validar_datos`:
  recorte, minúsculas y tope de 254): ese es el correo que llega a `datos_alta` y que recibe el acceso. No se consume al
  leerlo: si `inscribir` falla por `monto_distinto` el cliente no repite la verificación.
- **Cupos por correo**: sobre la huella con clave del correo **normalizado** (`huella_de_correo_normalizado`: sin
  `+etiqueta` y sin puntos de Gmail), no sobre `huella_del_correo`, que es SHA-256 sin clave del correo exacto y se
  esquiva con `victima+1@…`. Las claves nuevas usan HMAC (ADR-0125 §3).
- El código se compara con `hmac.compare_digest`.

### 5. Cupos (valores iniciales, criterio de diseño, no medidos; configurables en `core/config.py`)
| Qué limita | Valor inicial | Para qué |
|---|---|---|
| Vigencia del código | 15 min | Ventana corta |
| Intentos por código | 5, luego se invalida (contador atómico) | Un código de 6 dígitos no se adivina |
| Espera entre envíos al mismo cliente | 60 s | Evita ráfagas |
| Envíos por **correo normalizado**, sumando clientes | 3 por 24 h | Impide llenar el buzón de un tercero rotando clientes |
| Envíos por cliente | 5 por hora | Un cliente no consume cupos ajenos |
| Envíos por negocio vendedor | 300 por día | Protege la reputación del remitente |
| Vigencia del marcador de verificado | 2 h | Alcanza para confirmar y pagar; luego se repite |

Reglas para que los cupos no sean un arma contra un tercero:
- **Solo cuenta lo que sale.** El cupo del cliente se aplica con `hit`; el del correo y el diario del vendedor son
  `guards` de solo lectura que se registran con `record` únicamente cuando el correo de verdad se envía
  (`rate_limit.py` ya lo soporta). Los intentos rechazados no alargan el bloqueo: un atacante no puede mantener
  bloqueado el correo de una víctima ni agotar el día del vendedor con peticiones que no envían nada.
- **Un mismo código de salida** para «cupo por correo agotado» y «cupo diario agotado» (`limite_alcanzado`): no revela
  que alguien pidió códigos para esa dirección.
- **Salida sin callejón:** al agotarse un cupo, el agente ofrece la landing (que tiene su propio cupo) o deriva a una
  persona, y se avisa al master. El interruptor de ADR-0125 §5 ya existe.
- **Redis:** se hace `ping` antes (como `_limite_landing`), porque `hit(fail_closed=True)` no distingue «Redis caído»
  de «cupo superado». Sin Redis, `verificacion_no_disponible`, no `limite_alcanzado`.

### 6. Carreras
- `enviar` al mismo correo dentro de los 60 s responde `codigo_enviado` **sin generar otro código** (si el modelo
  llama dos veces en el mismo turno, el primero sigue siendo válido). Con otro correo dentro de la espera, pide esperar.
- `confirmar` lee en una sola operación el código y el correo pendientes: un `enviar` simultáneo a otro correo no puede
  hacer que el código A verifique el correo B.
- Orden de `enviar`: cupos, guardar el pendiente, enviar; si el envío falla, se borra el pendiente.

### 7. El candado en `sub_inscribir`
Va detrás de una **bandera** (ver §9). Con la bandera encendida y el negocio vendedor, antes de cualquier otra cosa
(incluida la copia a la ficha), el handler comprueba: si `customer_data.email` trae valor, tiene que existir el marcador
de verificado para ese cliente y ese correo exacto; si no, responde `correo_sin_verificar` y no hace nada. Cambiar de
correo después de verificar obliga a verificar el nuevo. Si no puede leer Redis, **falla cerrado con
`verificacion_no_disponible`** (no con `correo_sin_verificar`, para que el modelo no se quede pidiendo códigos en
bucle). El alta por landing y por panel no cambian.

**No hay excepción por canal.** Se evaluó omitir la verificación para el canal `email` y se descartó: hoy no existe un
canal de correo entrante (`core/gateway/channels/email.py` es «solo salida»), el único `Customer(channel="email")` lo
crea `outbound_email.py` con `external_id = to` (la dirección a la que se escribió, no prueba quién controla el buzón),
ADR-0218 solo trata como verificados `whatsapp` y `telegram`, y un remitente de correo se falsifica sin SPF/DKIM/DMARC.
Un canal de correo entrante, si llega, decide su propia regla en su propio ADR.

### 8. En el procedimiento y en el canal de pruebas
- `contratar_plan` suma el slot `correo_verificado` (lo fija la acción `sub_verificar_correo`) y una etapa
  `verificar_correo` entre `datos` y `confirmar`, condicionada por `pide_verificar_correo`. `sub_verificar_correo`
  también se ofrece en `pagar`, para recuperarse si el cliente cambia de correo ahí. Sube la versión del procedimiento.
- En el canal de pruebas el handler se reemplaza por `simular` (patrón de `sandbox.py`): no sale ningún correo y
  acepta un código fijo, para que el playground pueda recorrer la etapa.

### 9. Despliegue: juntos, o detrás de una bandera
El candado rechaza toda llamada a `sub_inscribir` con correo desde que sale el backend; si el procedimiento aún no
tiene la etapa, **ninguna contratación por chat funciona**. Por eso el candado va detrás de una bandera
(`VERIFICACION_CORREO_EN_CHAT`, apagada por defecto en el código) que se enciende en cada entorno cuando el
procedimiento nuevo ya está publicado y las releases de los agentes republicadas. La tool y el procedimiento pueden
desplegarse antes sin efecto.

## Alternativas descartadas
- **Enlace como en la landing.** Allí hay una página de confirmación; en el chat obliga a salir y volver (peor aún en
  WhatsApp). El código se escribe donde ya está el cliente.
- **Pedirlo solo en Free.** Obliga a decidir quién es «de pago» antes de cotizar y deja abierto el hueco en los de pago
  (pagar no prueba que el correo sea de quien paga).
- **Pedirlo en todos los negocios con suscripciones.** Un gimnasio que cobra mensualidades no manda correo ni crea
  negocios: el código llegaría firmado por SolversHub, confundiría la marca y llevaría el SMTP de sistema (el de los
  enlaces de acceso y la recuperación de contraseña) a un volumen que no corresponde.
- **Solo cupo por correo (opción B de la nota).** Frena el volumen pero no prueba la propiedad.
- **Decidirlo en el prompt.** Un modelo manipulado se lo salta (invariante 7): el candado es de código.

## Consecuencias
- **Costo para el cliente de un vendedor:** un paso más (revisar el correo y escribir el código). Es lo que se paga.
- **Cambia prompts:** la etapa nueva y los playbooks alteran lo que ve el modelo, y el candado cambia el resultado de
  `sub_inscribir` en los journeys de `contratar_plan`: hay que **regrabar cassettes de evals y journeys** (ARCH-28).
  Solo con el OK y la clave del dueño.
- **Más correo de sistema:** hasta 300 por día por vendedor en el peor caso. Vigilar la reputación del remitente
  (alerta sobre envíos por vendedor).
- **Sin migración**; los cupos tienen valores por defecto y se ajustan por entorno.
- **Entornos sin SMTP de sistema** (p. ej. test sin configurar): las contrataciones por chat del vendedor quedan en
  `verificacion_no_disponible` con la bandera encendida. Hay que comprobar el SMTP antes de encenderla.

## Riesgos y lo que no cubre
- **Un correo sigue pudiendo llegar a un tercero:** hasta 3 al día por dirección normalizada, con un código y sin
  enlace ni negocio creado. Residuo aceptado, con la salida del master si molesta.
- No verifica **identidad**, solo control del buzón.
- En el chat web la identidad es el `visitor_id` del navegador: otra persona en el mismo navegador dentro de las 2 h del
  marcador lo hereda. Aceptable; anotado.
- Si Redis se reinicia sin persistencia o expulsa claves, se pierden marcadores (el cliente repite) y se reinician los
  cupos (ventana de abuso). Sin verificar la política de expulsión de Redis en test y producción.
- No cubre `update_customer_profile` ni `remember_fact`, que no crean negocios; ni `correo_es_del_cliente`
  (`send_email`), que sigue aceptando el correo del perfil como destino (riesgo aparte, ya anotado).
- El envío por SMTP ocurre dentro del turno, con un timeout de hasta 30 s.
- Sin probar de punta a punta: no hay todavía código.

## Plan de implementación
1. **Este ADR** (PR de solo texto, a `develop`).
2. **Backend, sin efecto con la bandera apagada:** `sub_verificar_correo`, cupos, correo, sandbox, el candado en
   `sub_inscribir` y el slot `pide_verificar_correo` en la cotización. Tool con `/new-tool`, valores por defecto en
   `core/config.py`, `docs/security.md`. Una prueba que fije que solo `sub_inscribir` llama a `inscribir` con origen
   `agente` (el valor por defecto de `capability.py` lo haría disponible a un llamador futuro). Opcional y barato:
   pasar la evidencia de verificación en `terminos` hasta `PedidoDeAlta.aceptacion` y mandar a revisión toda alta por
   chat que no la tenga.
3. **Procedimiento y playbooks:** slot, etapa y texto; republicar releases; regrabar cassettes y journeys con el OK del
   dueño; encender la bandera por entorno.
4. **Pruebas de abuso:** `+etiqueta` y puntos de Gmail contra el cupo; `enviar` duplicado en el mismo turno;
   `confirmar` concurrente; Redis caído en cada paso (cupo, pendiente, marcador, candado); bloqueo de un tercero con
   intentos rechazados; un negocio no vendedor sin cambios; sin excepción por canal `email`.
5. **Operación:** runbook para «la víctima quedó bloqueada» y alerta de envíos por vendedor.
6. **Revisión:** `auditor-multitenant` sobre el código antes de cerrar.
