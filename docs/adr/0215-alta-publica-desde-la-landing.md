# ADR-0215 — Alta pública desde la landing: correo verificado antes de crear nada, origen `landing` y endpoint en el core

- **Estado:** propuesto (2026-11-29). Pasa a aceptado cuando el dueño lo firme. Vive en esta carpeta de SPEC-12 (solvershub-docs)
  hasta copiarlo a `docs/adr/` del backend. Revisado por el agente `arquitecto` el mismo día; auditoría multitenant y revisión de seguridad aplicadas. Sin código todavía; el
  código va en HU-UX-06.
- **Fecha:** 2026-11-29
- **Contexto:** el dueño pidió un botón «Comprar ahora» en cada plan de `/precios` que lleve a un formulario de alta
  directa, sin pasar por el agente de ventas, para **todos** los planes (Free y de pago).
  **Enmienda:** ADR-0125 §2 (aceptación de términos sin conversación), ADR-0177 §8 (el antiabuso también corre con
  origen `landing`), ADR-0121 §8, ADR-0193 y ADR-0057 (superficie pública nueva) y `docs/security.md`.
  **No cambia:** `@agentcore/contracts` (invariante 4) ni la firma de `inscribir`.

## Contexto

Hoy el alta la hace solo el agente de ventas: `sub_inscribir` llama a `inscribir(origen="agente")` con un cliente que
llegó por WhatsApp. Cuatro hechos del código condicionan el diseño:

1. **El antiabuso asume un ancla que en la landing no existe.** ADR-0125 se apoya en el número de WhatsApp (cuesta
   rotarlo). `_antiabuso` solo corre con `origen="agente"`; la aceptación de términos exige un mensaje del cliente en
   una conversación y el cupo es por cliente o conversación. En la landing, correo y teléfono son texto sin verificar.
2. **Un POST anónimo no puede tocar un cliente existente.** `decidir()` (`inscripcion.py`) opera sobre el `Customer`
   encontrado sin prueba de que el correo es de quien envía: un atacante podría reemplazar la `pendiente_pago` de otra
   persona, abrirle un `cambio_de_plan` o crearle un negocio y escribirle desde nuestro dominio. Los 409 además revelan
   si un correo ya es cliente.
3. **`ORIGENES = ("agente", "panel")` y un CHECK en base** (`ck_pack_subscriptions_subs_origen`, migración 0010 del
   pack) no admiten otro origen.
4. **`main.py` solo monta routers de pack bajo `/api/pack/`**, pensados para apps con identidad propia de usuario
   final (ADR-0057). ADR-0193 ya movió al core lo que llama la landing (`/api/public/leads`).

## Decisión

**El alta pública vive en el core bajo `/api/public/altas/{slug}`, en dos pasos (solicitar y confirmar), con el correo
verificado antes de crear cliente, suscripción o negocio. La inscripción corre con un origen nuevo `landing` que usa el
antiabuso de siempre con una aceptación de términos sin conversación.**

### 1. Dónde vive
Router nuevo en el core (`core/api/routers/altas_publicas.py` o `core/provisioning/landing.py`), junto a
`/api/public/leads`. Usa solo piezas del core (`Customer`, `antiabuso`, `legal`, `interruptor`, `vendedores`, rate
limit, `client_ip`, Turnstile) y llega a `inscribir` y `listar_planes` por
`SubscriptionRegistry.capability_for_tenant(vendedor)`; no importa ningún pack (invariante 5). El `{slug}` es
obligatorio; un slug que no es vendedor responde 404, igual que uno inexistente. Autenticación: el `lead_intake_secret`
y el Turnstile del vendedor (`lead_settings`), sin configuración nueva. Turnstile es obligatorio y falla cerrado.

### 2. Dos pasos con correo verificado
1. `POST /api/public/altas/{slug}` valida el cuerpo y guarda la solicitud en Redis (payload, versión legal y evidencia)
   bajo un token opaco de 24 h. Envía un correo por el SMTP de plataforma (es seguridad, como el enlace de acceso de
   ADR-0123). El correo **no lleva texto tecleado por el usuario** (sirve para phishing). Responde **202 uniforme**,
   sin mirar datos existentes: no hay oráculo de cuentas.
2. El enlace del correo abre una página de la landing con el token en el fragmento (`#`) y un botón que hace
   `POST …/confirmar`. Un GET directo lo dispararían los escáneres de correo. El token se consume con `GETDEL`; solo
   entonces se hace find-or-create del `Customer` y se llama a `inscribir(origen="landing")`.
Sin Redis no hay alta (falla cerrado, como ADR-0125).

### 3. Origen `landing`
- **Migración del pack** que amplía el CHECK a `('agente','panel','landing')`; `ORIGENES` suma `landing`.
- `validar_datos` exige campos, vertical del enum y nombre sin URL con todo origen distinto de `panel`.
- `_antiabuso` pasa el origen y un contexto al core; `monto_alto` sigue solo para `agente`.
- `preparar_pedido_de_alta` no se clona: recibe dos parámetros nuevos, `aceptacion_externa` y `clave_cupo`. Con
  aceptación externa se omite `_mensaje_que_acepta`, pero se sigue exigiendo `acepta_terminos is True` y que
  `version_legal` coincida con la vigente; si no, `TerminosPendientes`.
- Evidencia en `PedidoDeAlta.aceptacion`: `{documentos, version_legal, via:"landing", aceptado_en, confirmado_en,
  ip: huella("ip",…), ua: hash}`. No se guardan IP ni UA en claro (datos mínimos, ADR-0125 §3; **pendiente de
  confirmar con el abogado**).
- **Cupo propio**, no `ALTA_PEDIDOS_POR_HORA`: con la landing como proxy, todas las peticiones llegan por una IP.
  Buckets por IP y por huella del correo normalizado (minúsculas, sin `+tag`, sin puntos en Gmail), más un tope diario
  por vendedor; límites en `core/config.py`.
- Huella nueva `mail:` dentro de `huellas`. Los `motivos_de_revision` de siempre deciden; la landing no añade motivo
  propio.

### 4. Cliente
`channel="web"`, `external_id` = correo normalizado, la misma identidad del intake de leads (el chat web usa
`web:<visitor_id>`). Nunca se engancha por teléfono a un cliente de WhatsApp. Las carreras se cubren con el UNIQUE
`(tenant_id, channel, external_id)` y relectura ante `IntegrityError`. El intake de leads debe normalizar el correo a
minúsculas para no duplicar clientes.

### 5. Contrato HTTP
- `GET /api/public/altas/{slug}/planes` → `{planes:[{plan_code,nombre,precio,moneda,periodicidad,trial_dias,
  requiere_pago}], verticales, campos_requeridos, documentos:[{tipo,version,url}], version_legal}`; sin ids.
- `POST /api/public/altas/{slug}` body `{plan_code,nombre,email,whatsapp,negocio,vertical,acepta_terminos,
  version_legal,turnstile_token[,documento]}` → 202 `{ok,estado:"pendiente_verificacion",correo:"a***@dominio"}`.
  Errores: 400, 422 (incluye dominio desechable), 409 `terminos_desactualizados`, 403 turnstile, 404, 429, 503
  `alta_apagada` (sin secreto de Turnstile, sin los tres documentos o sin proveedor habilitado).
- `POST …/confirmar {token}` → 200 `{estado:"trialing"|"pendiente_pago"|"pendiente_revision",numero_publico,link?}`;
  409 `free_ya_usado` | `ya_registrado` | `terminos_desactualizados`; 410 vencido o usado; 429.
- El interruptor pausado **no** da 503: el alta va a revisión (ADR-0125 §5). El texto de la landing debe decir que el
  acceso llega por correo, porque otras revisiones las decide el consumidor después.

### 6. Producción y ADR-0123 §10
ADR-0123 §10 prohíbe encender el alta automática en producción hasta cumplir su lista. **El dueño decidió el
2026-11-29 que quiere el alta pública encendida también en producción.** Esta decisión se registra aquí como
**enmienda de §10 pendiente de su firma**, y hasta que se firme el código se despliega **sin encender** la allowlist
`PROVISIONING_SELLER_TENANTS` en producción. Al firmar deben quedar escritos los requisitos de §10 que se saltan y
los riesgos aceptados:

- §10.1–3 son dinero (R-05 de Wompi sin verificar): solo afectan a los planes de pago.
- Encender la allowlist también enciende las altas por chat, no solo las del formulario.
- Sin los tres documentos legales del abogado publicados, toda alta va a revisión: no habrá «alta en minutos» aunque
  se encienda.

## Riesgos y mitigaciones
- **Correos a terceros:** cupo por huella del correo (falla cerrado), por IP y tope diario; el correo no lleva texto
  del usuario.
- **IP real:** `client_ip` solo lee `X-Forwarded-For` si quien llama está en `TRUSTED_PROXY_CIDRS`. Si la landing hace
  de proxy y no está en esa lista, el cupo por IP se vuelve global: se agrega a la lista (solo si es de nuestra red) o
  el navegador llama directo.
- **Costo:** el negocio nace solo tras confirmar y sin LLM.
- **Free con teléfono ajeno:** riesgo ya aceptado en ADR-0125.
- **Conocido y aceptado por ahora:** «un Free por persona» se evalúa antes del candado por cliente (`inscribir`); dos confirmaciones simultáneas con el mismo teléfono y correos distintos podrían crear dos Free. Se cierra con un candado por huella o un índice único parcial (seguimiento).
- **Fuera de alcance:** `huella_del_correo` es SHA-256 sin clave.

## Endurecimiento tras la revisión de seguridad (2026-11-29)
Correo en ASCII estricto (sin `,` `;` `<` `>`), valores solo escalares y sin caracteres de control, cuerpo ≤ 16 KB, cupos que fallan cerrado (`rate_limit.hit(fail_closed=True)`), cupo por correo antes que el diario, y el enlace del correo se repone si la confirmación falla por algo transitorio.

## Pruebas obligatorias
La ruta no llega al consumidor sin LLM; cross-tenant (slug no vendedor → 404, token de un vendedor inválido en otro,
cliente de otro tenant); token de un solo uso y vencido; versión legal cambiada entre solicitud y confirmación; carrera
de dos POST con el mismo correo; cupo detrás de proxy; Turnstile fallando cerrado; respuesta uniforme con y sin Free
previo; migración del CHECK con filas existentes; plan de pago sin `agent_id`.
