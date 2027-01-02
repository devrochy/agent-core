# ADR-0235 — Tienda virtual por negocio: configuración versionada, superficie pública y pedido de origen `tienda`

- **Estado:** aceptado por el dueño (2026-12-22). El diseño de SPEC-63 se aprobó el mismo día (D-92 y D-SPEC-63-1 a 11, solvershub-docs#449).
- **Fecha:** 2026-12-22
- **Enmienda:** ADR-0045 (qué clientes cuentan), ADR-0067 (vencimiento y consulta del link), ADR-0085 (perfil de archivos `marca`), ADR-0189 (contenedor nuevo), ADR-0194 (IA estructurada en segundo plano), ADR-0203 (comprobante sin lectura y vínculo de un pedido), ADR-0206 §5 (excepción acotada), ADR-0221 §4, §9 y §15 y ADR-0231 §1 y §4 (factura de un pedido de tienda) y ADR-0230 (origen `tienda`, reposición). Sigue ADR-0057 en las rutas públicas.
- **Contexto:** SPEC-63, HU-TDA-01 a 17. Depende de HU-MOS-03 (reposición) y del ajuste por diferencia de HU-MOS-09.

## Contexto

Cada negocio con Comercio quiere una tienda con carrito, su marca, su dirección y su asistente web. Las piezas base existen (catálogo, descuento atómico, pedido sin conversación, links de pago, chat web), pero el código de hoy tiene supuestos que una tienda pública rompe:

1. **El pago se aplica sin mirar el estado del pedido.** El webhook (`module.py`), el comprobante (`comprobar_transferencia.py`) y el pago manual (`admin_api.py`) marcan `pagado` cada uno por su lado. Un pedido cancelado o vencido quedaría pagado y facturado.
2. **Un pago se pierde sin agente de Comercio activo.** El webhook sale en silencio si el pack no está en `packs_del_negocio`.
3. **El link vive lo que diga la cuenta** (`link_expira_horas`, 24 por defecto) y no se puede anular: sobrevive a cualquier reserva corta.
4. **Nadie vence un pedido.** `expirado` existe como estado, pero no hay cron que lo use ni función que reponga stock.
5. **Casi todo cliente nuevo cuenta en la cuota** (`metrics.py` solo excluye el de prueba y el genérico del mostrador). Al llegar al tope se descartan los clientes nuevos de todos los canales: pedidos falsos en la tienda silenciarían el WhatsApp del negocio.
6. **Un comprobante que no se puede leer** por créditos o por el servicio no deja registro.
7. **La factura supone conversación:** toma los datos fiscales del perfil del cliente y se entrega por chat.

## Decisión

### 1. Una sola aplicación y configuración como dato

- Repositorio propio `solvershub-tienda`, una instancia para todos los negocios. No hay código, CSS, HTML ni scripts por negocio (invariante 2).
- `pack_commerce` es dueño de la tienda. No nace un pack nuevo: tendría que importar catálogo, stock y pedidos (invariante 5).
- La configuración es un JSON con `schema_version`, validado con Pydantic y lista cerrada de bloques, campos, tipografías y largos. No lleva precios, stock, secretos ni URL externas. Se rechaza un contraste por debajo de WCAG AA.
- **Las versiones publicadas son inmutables.** Volver atrás es publicar una anterior. Publicar exige el `version_id` previsualizado y la aceptación guardada.
- Encendido: `features.tienda` en el catálogo de planes (Basic, Premium y Empresarial) y una bandera de plataforma, apagada por defecto. El plan se valida al generar, al publicar y al crear un pedido. El dominio propio exige `features.marca_propia`.

### 2. Tablas

Todas con `tenant_id`, RLS forzada con policy, `deleted_at`, índices que empiezan por `tenant_id` y FK compuestas `(tenant_id, …)` entre ellas, incluida la versión publicada.

| Tabla | Contenido | Restricciones |
|---|---|---|
| `pack_commerce_storefronts` | Subdominio, estado (`borrador`, `publicada`, `pausada`, `retirada`), versión publicada, `lock_version` | Una viva por negocio. Subdominio único global, también contra las borradas |
| `pack_commerce_storefront_versions` | `config`, `schema_version`, origen (`manual`, `ia`), versión base, autor | Inmutable después de publicada |
| `pack_commerce_storefront_domains` | Dominio, verificación, identificador del proveedor, site key de Turnstile | Único global **solo entre verificados**: uno sin verificar no bloquea a su verdadero dueño |
| `pack_commerce_storefront_generations` | Trabajo de IA: tipo, estado, huella de la entrada, clave de idempotencia, versión base, créditos estimados y reales, `error_code` | Una activa por negocio (índice único parcial) |

Los dos únicos globales son una excepción declarada a «el índice empieza por `tenant_id`». Revelan que un nombre está tomado, no de quién es.

`purge_tenant` borra filas de verdad, así que el único «contra las borradas» no sobrevive a una purga. Por eso el subdominio pasa antes a `storefront_reserved_names`, **tabla de sistema** (excepción a la invariante 1): solo nombre y fecha, sin `tenant_id` ni datos personales. Ahí viven también los nombres reservados de la plataforma.

`pack_commerce_orders` gana `expires_at`, `extended_at`, `confirmed_at`, `confirmed_by`, `public_token_hash`, `link_code_hash`, `linked_at`, `buyer_customer_id`, `buyer_phone` y `buyer_email`. `origin` admite `tienda`, con un CHECK `NOT VALID` seguido de `VALIDATE`. Índices parciales: `(tenant_id, expires_at)` para vencer y únicos `(tenant_id, public_token_hash)` y `(tenant_id, link_code_hash)`.

### 3. Resolver el negocio antes de conocerlo

`storefront_resolve(host text)` es una función `SECURITY DEFINER` que devuelve solo `tenant_id`, `storefront_id` y estado. Sigue el molde completo de `webchat_resolve` (0159): `search_path` fijo, `REVOKE` a PUBLIC, `EXECUTE` solo a `app_runtime`, y la migración aborta si el rol no puede saltar la RLS.

- Compara por igualdad el host normalizado: minúsculas, sin puerto ni punto final.
- Solo resuelve filas vivas, dominios verificados y negocios con `tenants.status = 'active'`. Borrador, retirada, inexistente o suspendido dan el mismo 404. Los fallos cuentan en un cupo por IP.
- Las rutas con `{subdominio}` usan la misma función. Todo lo demás se lee dentro de `tenant_scope` con RLS. Un `tenant_id` del cuerpo se ignora.
- Un dominio propio se vuelve a verificar periódicamente; si falla, deja de resolver. Al retirarlo, cambiarlo o purgar el negocio se eliminan el hostname del proveedor y su origen del chat web.
- Un negocio en mora o que baja a Free conserva la vitrina con la compra apagada y se retira a los 30 días.

### 4. Superficie pública (ADR-0057)

Prefijo `/api/pack/pack_commerce/tienda/…`, declarado en `public_routes()`:

| Ruta | Efecto |
|---|---|
| `GET /resolver`, `GET /{subdominio}/catalogo`, `GET /{subdominio}/productos/{id}`, `GET /{subdominio}/fotos/{id}`, `GET /{subdominio}/logo` | Solo lectura |
| `POST /{subdominio}/cotizar` | Recalcula sin escribir |
| `POST /{subdominio}/pedidos` | Crea el pedido |
| `GET /{subdominio}/pedidos/estado` y `POST /{subdominio}/pedidos/codigo` | Estado y código de WhatsApp, con el token en la cabecera `X-Pedido-Token` |

1. **Primero el negocio, después el token.** Se resuelve la tienda y, dentro de su `tenant_scope`, se busca `(tenant_id, public_token_hash)`. Un token de otra tienda da el mismo 404. No hay función `SECURITY DEFINER` por token.
2. **Cupos** por IP y tienda; el de crear pedidos usa `fail_closed=True`. La IP sale de `client_ip` y la tienda reenvía `X-Forwarded-For` completa, con prueba: sin eso, todos los compradores compartirían un cupo. Hoy `TRUSTED_PROXY_CIDRS` confía en todas las redes privadas, así que otro contenedor podría falsificar la IP: antes de abrir el checkout se acota a los proxies reales. **La red interna no es autenticación:** cada ruta se trata como pública.
3. **Turnstile de la plataforma**, obligatorio al crear el pedido, con `hostname` y `action` verificados. El hostname `solvershub.site` cubre todos los subdominios. Un dominio propio se agrega a un widget del grupo de tiendas: el plan gratis admite 10 hostnames por widget y 20 widgets por cuenta, así que el tope práctico queda por debajo de 200 dominios. Se acepta el conjunto {subdominio, dominios verificados} de la tienda resuelta.
4. **El dinero lo pone el servidor.** El comprador manda `variant_id`, cantidad, entrega y forma de pago. El precio cotizado viaja solo para avisar si cambió: nunca se cobra por él.
5. El catálogo publica «disponible», «pocas unidades» o «agotado», no la cantidad. El checkout exige `ProductVariant.active` y `Product.deleted_at is null`.
6. **Token del pedido:** 256 bits aleatorios; en la base solo su SHA-256. No va en la ruta de la API ni en logs. La página no repite dirección ni documento completos y no se indexa.
7. **Archivos:** fotos y logo se abren con `dentro_de=carpeta_de(…, slug)`, al guardar y al servir. El servidor nunca descarga `image_url`: sería SSRF. El manual de marca no tiene ruta pública.
8. **Vista previa:** el enlace firma propósito, negocio, tienda, versión y vencimiento.
9. **Caché de la tienda:** toda clave lleva `storefront_id` y `version_id`. Pedido, cotización y vista previa van con `no-store`. Publicar, pausar o retirar invalida. Ningún dato de un negocio vive en variables de módulo.

### 5. El comprador y la cuota

- Cada compra crea un `Customer` de canal `web`, `external_id` `tienda:<uuid>`, guardado en `orders.customer_id` y `orders.buyer_customer_id`. **No se busca ni se fusiona por teléfono**, y `contact_phone` queda vacío: nadie verificó ese número y el core lo usa para cruzar canales. El contacto queda en `buyer_phone` y `buyer_email`. Nombre, teléfono, correo y datos fiscales van también al perfil (`attributes`) de ese cliente, porque Facturación solo lee el perfil.
- `customers` gana `cuenta_en_cuota boolean not null default true`. El comprador nace en `false`. Pasa a `true` cuando su pedido queda pagado o confirmado, **salvo** que su teléfono ya sea el de un cliente que cuenta, o el de otra compra que ya contó (D-SPEC-63-7). Se comparan en E.164 `contact_phone`, el `external_id` de los canales que guardan ahí el número y `buyer_phone`. Solo decide si cuenta: no une clientes ni muestra datos. **Caso aceptado por el dueño en la primera versión (2026-12-22):** quien compra primero en la tienda y después escribe por WhatsApp sin vincular el pedido cuenta dos veces, porque el alta de WhatsApp no consulta pedidos. Si el pedido se vincula a WhatsApp, el cliente web sigue en `false`.
- La métrica `clientes` filtra por esa columna, que es del core para que billing no conozca Comercio. El cambio a `true` nunca se bloquea por el tope: la venta ya ocurrió.
- Mientras está en `false` y no ha pagado ni confirmado, el comprador no sale en Clientes, «Clientes nuevos», leads, segmentos ni campañas, y su pedido no suma en «Por despachar».
- El detalle del pedido en panel y APK muestra teléfono y correo a quien tiene permiso de Comercio: sin ellos no se puede atender un contra entrega. No salen en listados, exportaciones, eventos ni tools.
- La autorización se guarda en `customer_consents` con la huella del aviso; sin ella no se crea nada.
- Comercio implementa `suprimir_titular`, que hoy no tiene, por `customer_id` y `buyer_customer_id`, salvo lo que la ley fiscal obligue a conservar. Los campos `buyer_*` y la cabecera `X-Pedido-Token` entran al filtro de Sentry.

### 6. Crear el pedido

`Idempotency-Key` guardada como `tienda:<storefront_id>:<clave>`, con la huella del cuerpo: la misma clave con otro cuerpo da 409 (ADR-0230 §7). Una transacción descuenta en orden de `variant_id` con `permitir_faltante=False`, asigna número e inserta. `vender_sin_stock` no aplica a la tienda. Si falta stock, 409 con los renglones y nada queda descontado.

El link se pide **después** del commit, fuera de la transacción. Si la pasarela falla, el pedido queda sin link y la página lo reintenta: `create_link` es idempotente por referencia.

### 7. Estados: una sola función aplica pagos y otra cambia estados

`pack_commerce/pagos_pedido.py::aplicar_pago` bloquea el pedido y es el único camino a `pagado` del webhook, el comprobante y el pago manual, para **todos** los orígenes. Única excepción: la contraentrega, que `_emitir_pedido_entregado` marca pagada al entregar (adenda 2026-12-22 de ADR-0221); ahí también se activa `cuenta_en_cuota`.

**Pagos**

| Llega | Pedido | Resultado |
|---|---|---|
| Aprobado | `abierto`, `despachado`, `entregado` | `pagado` y `order.paid` una vez |
| Aprobado | `expirado`, con stock para lo repuesto | Descuenta lo repuesto, vuelve a `abierto` y queda `pagado` |
| Aprobado | `expirado` sin stock completo, o `cancelado` | `en_revision`, sin `order.paid`, con aviso |
| `monto_distinto` (lo informa la consulta de §9) | Origen `tienda` | `en_revision` con aviso; no se repone |
| Rechazo de la pasarela | `pendiente` | `rechazado`; puede reintentar hasta `expires_at` |
| Rechazo de la pasarela | `pagado` o `en_revision` | No cambia |
| Rechazo automático de un comprobante | `pendiente` o `rechazado` | `rechazado`, con plazo de §8. Sobre `en_revision` no cambia: hoy una segunda foto lo pisa |
| Una persona rechaza un comprobante | `en_revision` | `rechazado`, con motivo y plazo de §8 |
| Marcar pagado a mano | `expirado` o `cancelado` | 409: primero se reabre |

**Estados del pedido de origen `tienda`**

| De | A | Efecto |
|---|---|---|
| `abierto` | `despachado` | Exige pago `pagado` o pedido confirmado |
| `abierto`, `despachado` | `entregado` | La misma exigencia. `order.delivered`; la contraentrega queda pagada |
| `abierto`, `despachado` | `cancelado` | Repone. Si estaba pagado, el pago no cambia y se avisa que hay que devolver el dinero |
| `abierto` | `expirado` | Solo el cron; repone |
| `expirado`, `cancelado` | `abierto` | Descuenta todo lo repuesto o responde 409. `expires_at` nuevo según la forma de pago; no vence si está pagado |

Otro salto responde 409. La regla vive en una función que usan la API y la ruta SSR `/crm/pedidos/{id}/estado`. Los demás orígenes conservan sus saltos hasta HU-MOS-03.

- **Reponer** suma `stock_descontado` y lo deja en 0, en la misma transacción.
- **Volver a descontar** solo toca renglones con `stock_descontado = 0`, todo o nada, en un savepoint. Mayor que 0 o nulo significa que no se repuso: no se descuenta otra vez. Importa porque hoy cancelar o expirar un pedido del agente no repone. `agregar_item_pedido` empieza a guardar ese valor.
- **Salir de `en_revision`**, con autor y motivo. Ninguna exige comprobante, porque un pago en línea no lo tiene:
  - *Aceptar:* el pedido se reabre si hace falta y queda `pagado`.
  - *Registrar la devolución:* `payment_status = 'devuelto'`, estado nuevo y final. También vale para un pedido `pagado` y cancelado. Si el pedido sigue `abierto` o `despachado`, lo cancela y repone. El dinero se devuelve en la pasarela.
  - *No llegó el pago:* queda `rechazado` y el pedido vence en la pasada siguiente.
  - Un `devuelto` no se reabre ni cambia por pagos o comprobantes posteriores; si llega otro, se avisa. El agente lo nombra «pago devuelto», no «pendiente».
- **Confirmar** (panel y APK) aplica a contraentrega: guarda `confirmed_at` y `confirmed_by`, y deja de vencer.
- **Aviso al negocio** por cada pedido de tienda, con texto propio: el actual dice que lo tomó el asistente.

**Cambio visible fuera de la tienda:** un pedido del agente o del mostrador que se paga después de cancelado hoy queda `pagado` y puede facturarse. Pasará a `en_revision`.

### 8. Vencimiento

| Forma de pago | Link | `expires_at` |
|---|---|---|
| En línea | Vence 15 minutos antes de `expires_at`, sin importar cuándo se cree | 75 minutos desde que se crea o se reabre el pedido |
| Contraentrega | — | 24 horas, hasta que el negocio confirme |
| Transferencia | — | 60 minutos; al vincular, 30 más, una vez; comprobante rechazado, 24 horas desde el **primer** rechazo, una vez por pedido |

- Un cron cada 5 minutos vence solo `origin = 'tienda'`, `status = 'abierto'`, sin confirmar, con pago `pendiente` o `rechazado` y `expires_at` pasado.
- Lista los negocios y abre un `tenant_scope` por cada uno, con el error aislado, como el cron de `pack_payments`. Una consulta global daría 0 filas por RLS, y `_tenant_ids` de Comercio filtra por agente activo. Entra en `core/tasks/cron_catalog.py` como tarea de plataforma.
- **Antes de vencer un pago en línea se consulta la pasarela**, fuera del bloqueo, y se revalida con el pedido bloqueado. Si no responde o hay un pago en proceso, se espera. A las 24 horas sin respuesta clara, el pedido pasa a `en_revision` con aviso: una cuenta borrada no puede retener stock en silencio para siempre.

**Excepción a ADR-0206 §5.** Para aplicar un pago y vencer un pedido basta con que el pedido exista. Todo lo demás (ofrecer la tienda, crear pedidos, tools) sigue exigiendo Comercio activo. Un evento sin pedido se ignora, como hoy.

### 9. Pagos del core (enmienda ADR-0067)

- `create_link` admite `expires_at: datetime | None = None`, **absoluto**. Sin él, rige la cuenta, como hoy. Con una duración relativa no sirve: `create_link` reemplaza un link 15 minutos antes de vencer, y el nuevo viviría otra hora, más que la reserva.
- Con menos de 15 minutos por delante no se crea ni se reemplaza el link; la página ofrece volver a armar el carrito.
- El vencimiento se guarda en la transacción y manda sobre la configuración actual. Las filas anteriores, con nulo, conservan el cálculo de hoy.
- Operación opcional `comprobar(referencias)`: responde por cada una `aprobado`, `monto_distinto`, `en_proceso`, `sin_pago` o `desconocido`. Mira también las transacciones `rechazado` y las reemplazadas, que la comprobación actual omite. `monto_distinto` hace falta porque Pagos no emite `payment.confirmed` en ese caso.
- Una sola consulta por cuenta y pasada, no una por pedido: la API de Wompi lista todas las transacciones del rango y el cliente falla si pasan del tope de páginas.
- `@agentcore/contracts` no cambia.

### 10. Transferencia por WhatsApp (enmienda ADR-0203)

- La página muestra un enlace con un mensaje escrito y un código de al menos 80 bits, que vence con el pedido y sirve para una sola conversación. En la base queda su hash; recargar la página emite otro mientras no esté vinculado.
- Tool `vincular_pedido_de_tienda`, **sin argumentos**, en la etapa `elegir_pedido` de `comprobar_transferencia`. El servidor lo busca solo en los últimos mensajes entrantes de esa conversación, un candidato por mensaje, por `(tenant_id, link_code_hash)`. Los intentos se limitan por conversación y por negocio, con `fail_closed=True`: una tool no tiene IP. Total, estado y cuentas salen de la base; las cuentas van por `_safe_append`.
- Vincular bloquea el pedido y fija `customer_id`, `conversation_id` y `linked_at`. `buyer_customer_id` conserva a quien compró. Repetirlo en la misma conversación devuelve el mismo pedido; en otra, una respuesta neutra. La tool define `resumen_de_auditoria` sin el código, porque la redacción actual no reconoce un alfanumérico. En el historial queda a la vista: se acepta porque ya no sirve.
- `agregar_item_pedido` y `confirmar_pago_pedido` rechazan pedidos de origen `tienda`.
- **Un comprobante que se pudo abrir siempre se guarda.** Los motivos `sin_cuota`, `vision_no_disponible` y `vision_no_respondio` crean un `PaymentProof` y dejan el pago `en_revision`, además de escalar. Vale para todos los pedidos. Si la foto no se puede abrir, el agente la pide de nuevo, como hoy.
- **Disponibilidad:** una sola función, usada al mostrar el checkout y al crear el pedido. Exige conexión de WhatsApp activa (y conectada si es por QR) con número visible, release activa que conceda la tool, agente sin pausa y en horario, cuentas de ese agente, cupo de clientes y créditos. Ante la duda, no se ofrece.
- Las releases congelan los procedimientos: un agente actual ofrece transferencia solo después de republicarse. No se republica en lote desde este ADR.

### 11. Factura (enmienda ADR-0221 y ADR-0231)

- `construir_foto` emite `channel: "tienda"` cuando `origin = 'tienda'`, antes de mirar la conversación, y suma `fiscal_customer_id` (el `buyer_customer_id`; nulo en los demás orígenes). `snapshot` sigue en `order/1`.
- **Los datos personales siguen sin viajar en el evento.** Facturación ya lee el perfil del cliente: ahora usa `fiscal_customer_id` si viene. Al vincular, `customer_id` cambia para poder entregar por el chat y los datos fiscales no se mueven.
- Sin datos fiscales, y si el negocio lo permite, sale a consumidor final sin esperar las 72 horas. Una factura que exige aprobación la sigue exigiendo.
- El core gana un contrato **en un solo sentido**, que implementa Facturación y consulta Comercio: `requisitos_del_checkout()`, para saber si hay que pedir datos fiscales, y `documento_del_pedido(order_id)`. Sin `tenant_id` en la firma, falla sin scope y filtra por negocio y pedido. Sin Facturación activa, no se pide ni se muestra nada.
- Sin conversación, la factura se descarga desde la página del pedido, con un enlace firmado de 15 minutos o menos que se emite tras validar el token. No termina en `SIN_CONVERSACION`.

### 12. Generador con IA (enmienda ADR-0194)

- **Dos pasos:** extraer la marca, una vez por archivo y guardada por sha256, y componer la configuración, solo texto. Las dos direcciones visuales salen de una sola llamada.
- Usa `core/ia/estructurado.py`, con un playbook genérico del kernel. El esquema y los datos los pasa el pack (invariante 3). El consumo va con `kind='generacion'` y `result.proposito='tienda_marca'` o `'tienda_composicion'` (ADR-0194 §2): no hace falta migrar el ledger.
- **Tarea con `acks_late=False`** y barrido de colgadas, como ADR-0212: la reentrega por defecto generaría y cobraría dos veces. Un trabajo interrumpido queda fallido y no se repite solo.
- Siempre con la llave de la plataforma. Se muestra un estimado propio, se comprueba `alcanza` y hay tope de 5 por negocio y día, contado en la base. El tope es obligatorio: `alcanza` no limita un plan sin crédito definido. Una salida inválida se mide y cuenta para el tope.
- El resultado es una versión nueva. Si la versión base cambió, el dueño elige.
- **Un validador determinista** rechaza cifras, porcentajes y promesas de envío, garantía o descuento en los textos de la IA. Logo, manual y catálogo entran como datos delimitados (invariante 7).
- **PDF: la dependencia no se decide aquí.** La fija una adenda con HU-TDA-16, su único consumidor. Hay dos candidatas: convertir las páginas a imágenes en el navegador del panel, sin analizador de PDF en el servidor, o `pypdfium2` en un subproceso sin secretos y con límites de memoria, CPU y tiempo. Queda fijo desde ya: 20 MB y 20 páginas como máximo, y ningún pack importa a otro para leerlo.
- Perfil de archivo `marca`, por negocio: PNG, JPEG, WebP y PDF, sin SVG. La marca extraída se busca por `(tenant_id, sha256)`. El manual se borra a los 30 días con un cron propio, porque hoy nadie aplica `retencion_dias`. Quedan el logo y la marca extraída.

### 13. Dirección y despliegue

- Una ruta comodín `*.solvershub.site` en el túnel existente y un registro DNS comodín, una sola vez y con OK del dueño. No hay un túnel por negocio. Lista de nombres reservados.
- En test, `tienda-test.solvershub.site/<negocio>`, sin indexar.
- Dominio propio con Cloudflare for SaaS. Al activarse, su origen se agrega a los del chat web, sin quitar los existentes.

## Alternativas descartadas

- **Código generado por negocio.** Cada tienda sería un checkout más que asegurar y mantener.
- **Un pack `pack_storefront`.** No puede importar Comercio; obligaría a llevar catálogo, stock y pedidos al core.
- **Dentro de la landing.** Un despliegue de la web tumbaría las tiendas de los clientes.
- **Descontar al pagarse.** Dos personas pueden pagar la última unidad.
- **Leer los datos fiscales de `customer_id`.** Al vincular, el pedido cambia de cliente y la factura saldría a nombre de otro.
- **Un contrato de factura en los dos sentidos** o una copia fiscal en el pedido. El perfil del comprador ya existe y Facturación ya sabe leerlo.
- **Filtrar la cuota por `external_id`.** El valor cambia con el tiempo: el comprador empieza sin contar y después cuenta.
- **Buscar al comprador por teléfono.** Cualquiera podría escribir el número de otro y mezclarse con su historial.
- **Pasar el código como argumento de la tool.** El modelo podría transcribirlo mal o probar otros.

## Consecuencias

**Positivas:** una sola tienda que asegurar; un pago ya no puede marcar un pedido cancelado, tampoco en los demás orígenes; un comprobante recibido no se pierde por falta de créditos.

**Lo que aceptamos pagar:** otro servicio y otro repositorio; una superficie pública que escribe; una tabla de sistema más; agentes por republicar antes de ofrecer transferencia; un contrato más en el core. La comparación de teléfonos para la cuota no está verificada: quien escriba un número ajeno puede no contar.

**Riesgos:** la unificación de pagos toca pedidos vivos del agente y del mostrador. Sale sola, antes que la tienda, con el replay de evals de comercio.

**Qué haría que lo revisáramos:** más de 150 dominios propios (tope de Turnstile), un negocio que necesite código a la medida, o un segundo pack que quiera publicar páginas.

## Orden de despliegue

1. Migraciones aditivas: core (`cuenta_en_cuota`, nombres reservados), pagos (`expires_at`) y Comercio.
2. `aplicar_pago`, comprobante sin lectura y excepción de agente activo. Valen por sí solos.
3. Vitrina con la bandera apagada; en test, con datos de prueba.
4. Generador, sin PDF. Después, PDF y ajustes.
5. Checkout, vencimiento, confirmación y transferencia, después de HU-MOS-03 y el ajuste de HU-MOS-09.
6. Comodín en producción y un negocio piloto, con OK del dueño.

**Contrato con panel y APK:** `OrderOut` gana origen `tienda`, vencimiento, confirmación y contacto; `payment_status` gana `devuelto`; `EstadoDePagoIn` gana aceptar y registrar devolución. La APK instalada debe mostrar valores desconocidos sin romperse: se revisa con `contrato-api-reviewer` antes del paso 2.

**Reversa:** pausar la tienda o apagar la bandera. El cron de vencimiento y `aplicar_pago` quedan activos para los pedidos ya creados.

## Pruebas exigidas

- Aislamiento entre negocios en cada tabla y ruta, incluidos host, token, código, archivos y borradores.
- Carreras: última unidad entre tienda, agente y mostrador; pago contra vencimiento; confirmar contra vencer; vincular contra vencer; comprobante contra cancelar.
- Pago aprobado sobre cada estado, y sin agente de Comercio activo.
- Reponer, reactivar y cancelar deja el stock exacto, también en pedidos del agente cancelados antes de este cambio.
- Un link pedido tarde nunca vive más que la reserva.
- Un comprador que repite, o que ya escribía por WhatsApp, cuenta una vez.
- Ningún pedido `en_revision` o `devuelto` retiene stock sin una salida.
- Factura de un pedido vinculado, con los datos escritos en la tienda.
- Generación: doble clic, worker caído, salida inválida, tope y edición simultánea.
- PDF con clave, dañado, enorme y con instrucciones escondidas.
- Evals de comercio en replay; con LLM real, solo con OK del dueño.

## Pendientes de verificación

- Que ninguna aplicación de Cloudflare Access cubra el comodín y que el orden de reglas del túnel no cambie las rutas actuales.
- Qué devuelve Wompi mientras un pago por PSE está en proceso, y si un link admite otro intento después de un rechazo.
- El número visible de una conexión de Twilio.
- Si la tool se ofrece cuando la conversación tiene otra tarea abierta, y si la regla del tipo de agente llega a los agentes ya creados al republicar.
- ~~Qué origen recibe la API cuando el chat web se embebe en la tienda.~~ El de la landing: ver la adenda de HU-TDA-05.
- Qué conserva Cloudflare for SaaS al retirar un dominio, y si el túnel expone hoy `/api/pack`.
- El costo real por generación: los créditos de SPEC-63 son estimados.
- El texto de autorización de datos (revisión legal, P-37).

## Adenda 2026-12-22 — la dirección sale del slug hasta HU-TDA-04

- **Estado de la adenda:** aceptada por el dueño (2026-12-22). Cambia la secuencia de §3 y §4, no el diseño.

**Problema.** La vitrina (HU-TDA-02 y 03) necesita traducir una dirección a un negocio, pero el subdominio propio, los nombres reservados y su purga (§2) llegan con HU-TDA-04, que depende de ellas.

**Decisión.**

- Hasta HU-TDA-04, el subdominio es el slug del negocio. `resolver_tienda` (`pack_commerce/tienda/publica.py`) es el único punto que lo traduce: busca un negocio activo con `resolve_tenant_by_slug` y lee la tienda dentro de su `tenant_scope`. `storefront_resolve` y la columna nacen en HU-TDA-04 y cambian solo esa función.
- Desde ya se rechaza lo que no sirve como etiqueta DNS (más de 63 caracteres o guion final) y una lista corta de nombres de la plataforma.
- «Sin Comercio» se comprueba con `packs_del_negocio`, no en SQL.
- `GET /resolver` entrega la configuración publicada sin los bloques ocultos. `GET /{subdominio}/catalogo` incluye las categorías activas: la configuración solo guarda sus ids.
- `GET /{subdominio}/logo` sale de HU-TDA-02: todavía no existe el perfil de archivo `marca`.
- Las fotos se sirven sin Exif, XMP, IPTC ni otros datos ocultos: una foto de celular puede llevar la ubicación. Un GIF se entrega como está.
- «Pocas unidades» es de 1 a 5, igual para todos los negocios.

**Consecuencias.** La tienda no se enciende en producción antes de HU-TDA-04. Las promociones no cambian el precio publicado: hoy solo se aplican sobre una cotización. Al pausar, el catálogo deja de verse en un minuto; una foto ya descargada puede quedar una hora en la caché del navegador. El tiempo de respuesta puede sugerir que un negocio existe aunque no tenga tienda: se acepta, porque el slug ya es público en el formulario de leads y hay un cupo de 30 fallos por minuto e IP.

## Adenda 2026-12-22 — logo, lectura tolerante y contrato de la aplicación (HU-TDA-03)

- **Estado de la adenda:** aceptada por el dueño (2026-12-23).

**Decisión.**

- **El perfil `marca` guarda solo logos** (PNG, JPEG y WebP, 2 MB). Cambia §12: el manual de marca tendrá su propio perfil y carpeta con HU-TDA-16. Juntos, el identificador de un manual en imagen serviría como logo público y su limpieza a los 30 días podría borrar logos.
- **La configuración guarda el identificador del logo** (`marca.logo`), nunca la clave ni una URL. Se comprueba que exista al guardar, no al publicar: un archivo perdido no puede impedir volver atrás. No se borra al reemplazarlo; hay un tope de 50 por negocio.
- `GET /{subdominio}/logo` sirve el de la versión publicada, con el 404 único y el cupo de las fotos. `GET /resolver` agrega `logo_url`.
- **Dos campos opcionales más:** `catalogo.mensaje_vacio`, porque la voz de marca no se publica, y `contacto.whatsapp`, siempre con indicativo, para llevar al comprador al chat mientras no haya carrito.
- **Leer es tolerante; recibir, no.** `leer` omite los campos que no conoce, además de los bloques. Los campos vacíos no se guardan. Así se puede volver a una imagen anterior del backend aunque ya haya tiendas con campos nuevos. Esa garantía empieza en esta versión: la anterior (`d79fa0f5`) no lee una tienda que ya use alguno de estos tres campos. Solo afecta a test; esta versión debe estar en producción antes de encender la tienda.
- **La aplicación no guarda datos entre peticiones.** Pide todo a la API en cada visita y el HTML sale `no-store`: las claves de caché de §4.9 aplicarán cuando exista una caché. El navegador puede conservar fotos y logo hasta una hora. Cuesta más trabajo por visita: se mide antes de crecer.
- **La aplicación pasa el host completo a `/resolver`** y usa el `subdominio` que responde. No interpreta dominios: HU-TDA-04 y 10 no la cambian.
- **Segundo contrato publicado:** `docs/openapi-tienda.json`, solo con las rutas públicas de la tienda. Es una excepción al documento único de ADR-0077, porque su consumidor es otro repositorio y no usa `/api/v1`.

## Adenda 2026-12-23 — dirección propia, nombres que no se liberan y redirección (HU-TDA-04)

- **Estado de la adenda:** aceptada por el dueño (2026-12-23). Ajusta §2, §3 y la adenda de HU-TDA-03 (la aplicación sí cambia: redirige).

**Problema.** §2 pone el subdominio en una columna de la tienda y pasa el nombre a `storefront_reserved_names` al purgar. Así no se puede redirigir una dirección anterior, y la protección depende de no olvidar ese paso en la purga.

**Decisión.**

- **`storefront_reserved_names` recibe el nombre al tomarlo, no al purgar.** Tabla de sistema con `name` (clave primaria) y fecha. `app_runtime` solo lee e inserta. La purga no la toca: un nombre usado no vuelve a estar libre. El nombre puede venir del de una persona y sobrevive a la purga: se acepta como excepción, porque liberarlo entregaría sus enlaces a otro.
- **`pack_commerce_storefront_subdomains`** guarda las direcciones de cada tienda, con una sola vigente. Tiene `tenant_id` y RLS forzada, y reemplaza la columna prevista. `name` también es único global aquí: ningún error de código puede llevar una dirección a dos tiendas.
- **`storefront_resolve(p_subdominio)`** devuelve `tenant_id`, `storefront_id`, estado y el subdominio vigente, solo de negocios activos y tiendas vivas. Recibe el nombre ya normalizado, porque el dominio de la plataforma es configuración. HU-TDA-10 agrega los dominios propios.
- **La dirección no es el slug.** Fotos y logo se abren con el slug del negocio ya resuelto. Un negocio que nazca con un slug igual a la dirección de otro no recibe sus visitas ni sus archivos.
- **Se toma al publicar y nunca antes,** para que un borrador sin plan no acapare nombres. Sale del nombre de la marca, o del que elija el dueño. Si no sirve, no se publica nada y la respuesta propone alternativas: no se elige por él una dirección que va a compartir.
- **Qué se rechaza:** lo que no es una etiqueta DNS, los nombres codificados (`xn--`), los de la plataforma y de medios de pago, los que contienen `solvershub`, los ya tomados y el slug de otro negocio. Los reservados viven en una constante (`tienda/direccion.py`), no en la tabla, y solo se miran al tomar un nombre: agregar uno no cierra una tienda que ya lo tenga.
- **Cambiar de nombre:** hasta 5 direcciones por tienda. Volver a una anterior no gasta cupo. Las anteriores siguen abriendo catálogo, fotos y logo, para no romper lo ya compartido, y `/resolver` responde con `redirige_a`, la URL vigente sin barra final. La aplicación le pega la ruta pedida.
- **La redirección es temporal (307) y sin caché.** Una permanente quedaría en el navegador y haría un ciclo si el dueño vuelve al nombre anterior.
- **`TIENDA_URL`** reemplaza a `TIENDA_DOMINIO`: plantilla de la dirección pública, `https://{subdominio}.solvershub.site` por defecto y `https://tienda-test.solvershub.site/{subdominio}` en test.
- **Tiendas ya publicadas:** la migración les asigna su slug, que era su dirección. Uno que no sirva se omite, y esa tienda toma dirección al volver a publicar.
- **Volver atrás:** hay que bajar `crm_0026` antes de poner la imagen anterior. Bajarla quita solo la función: las tablas quedan, para no soltar nombres, y subirla otra vez es idempotente. Mientras tanto cada tienda abre por el slug de su negocio. Antes de bajarla, pausar las tiendas cuyo slug sea la dirección de otro negocio: por slug, abrirían en los enlaces del otro.

**Consecuencias.** Un nombre tomado por error solo lo libera la plataforma a mano. El comodín de Cloudflare se agrega una vez en producción, con OK del dueño, cuando la aplicación y esta versión del backend ya estén allí (`docs/despliegue-coolify.md`).

## Adenda 2026-12-23 — asistente web en la tienda (HU-TDA-05)

- **Estado de la adenda:** aceptada por el dueño (2026-12-23).

**Problema.** El chat web vive en la landing (`/w/<clave>`) y solo acepta los sitios de una lista. La tienda es otro origen, con una CSP cerrada, y en ella se va a pagar.

**Decisión.**

- **`config.asistente`**: `activo`, `etiqueta` y `color`, apagado por defecto. Es un campo opcional: no sube `schema_version` y las tiendas publicadas no cambian. Sin color propio usa el par primario del tema. Con uno, la aplicación elige texto negro o blanco, el que más contraste.
- **Publicar con el asistente encendido abre el chat al público.** Agrega a los sitios permitidos el de la tienda, que incrusta la página, y el de la landing (`LANDING_BASE_URL`), que la sirve y es el `Origin` de cada mensaje. No quita ninguno, no crea un chat ni enciende uno apagado. Cambiar de dirección agrega la nueva. Guardar un borrador o publicar sobre una tienda pausada no abre nada: lo hace `reanudar`. Apagar el asistente, pausar o retirar la tienda no quita los sitios: el chat se apaga o se limita en Configuración.
- **Lo puede hacer quien edita Comercio**, aunque no tenga permiso sobre Configuración: solo agrega esos dos sitios, calculados por el servidor. Es una excepción a la regla de que el chat web se cambia con permiso de Configuración, y la auditoría guarda los sitios agregados.
- **`asistente_url`** en `/resolver`: la página para incrustar, solo si el chat respondería. Se revisa en cada visita que esté encendido, que admita los dos sitios, que Turnstile esté completo y que la suscripción esté al día. Si no, no hay botón. `TiendaOut.asistente_visible` se lo dice al dueño.
- **Un `<iframe>` y un botón propio, no `widget.js`.** Así ningún script de otro sitio corre donde se paga, y el botón respeta el tema, el teclado y el lugar de los botones de compra. La página del chat es la misma.
- **`TIENDA_CHAT_ORIGEN`** en la aplicación: el único sitio de `frame-src` y el único que recibe el micrófono, para las notas de voz. Debe ser igual a `LANDING_BASE_URL`. Sin la variable no hay asistente. `Permissions-Policy` pasa a ponerse por petición, junto a la CSP.
- **La identidad del visitante es de cada chat.** La página del chat guarda un id por clave y no uno por navegador: quien escribe en dos tiendas es un visitante distinto en cada una.

**Consecuencias.** Quien escribe desde la tienda es un visitante del chat web como cualquier otro: gasta créditos y cuenta en la cuota de clientes. Por dentro, el chat conserva el aspecto de la landing. Con el agente en pausa el botón se muestra y el chat no contesta, igual que en cualquier sitio que lo use. Se prueba que no tape la compra con los botones de hoy; HU-TDA-07 lo repite en el checkout.

## Adenda 2026-12-23 — pagos en una función, vencimiento y stock (HU-TDA-06)

- **Estado de la adenda:** aceptada por el dueño el 2026-12-23. Precisa §7 a §9 y cambia el orden de despliegue: el vencimiento ya no espera a HU-MOS-03 ni a HU-MOS-09.

**Problema.** §7 deja tres cosas sin resolver. Reponer deja `stock_descontado` en 0, así que después no se sabe cuánto volver a descontar, ni se distingue de un renglón vendido sin existencias. Ninguna ruta saca de `en_revision` un pago en línea. Y guardar un producto escribe el stock completo que el cliente tenía en pantalla: con un cron que devuelve unidades, cambiar un nombre borraría movimientos.

**Decisión.**

- **Dos entregas.** Primero los pagos, para todos los orígenes; después el vencimiento, solo para la tienda. Las dos piezas que se toman de SPEC-62 (reponer y ajustar por diferencia) quedan en `stock.py`, y HU-MOS-03 y HU-MOS-09 las reutilizan.
- **`pagos_pedido.py`** es el único módulo que cambia `payment_status`. Quien llama entrega el pedido ya bloqueado. Repetir un aviso no cambia nada ni avisa dos veces.
- **Monto distinto.** La función compara el monto con el total del pedido bloqueado. En la tienda el pago queda `en_revision`. En los demás orígenes el estado no cambia, para que el agente pueda cobrar el total correcto, pero ahora se avisa al negocio, como pide ADR-0087 §3. También se avisa si llega otro monto sobre un pedido ya pagado: suele ser el link anterior. Un segundo pago por el mismo monto todavía no se distingue de una reentrega; se resuelve en la segunda entrega, que agrega la columna con la identidad del pago aplicado.
- **Un pago aprobado sobre un pedido `expirado` lo reabre.** Si había devuelto stock, vuelve a descontar todo o nada; si no alcanza, queda `en_revision`. Un pedido que nunca devolvió stock se reabre sin tocar el inventario.
- **Un comprobante que coincide, en un pedido cancelado,** se guarda `en_revision` con el motivo `pedido_no_abierto`: nadie lo da por pagado sin una persona.
- **Salidas de `en_revision`,** en la ruta que ya existe (`POST /orders/{id}/payment-status`), con motivo obligatorio: `aceptar_pago` reabre el pedido si hace falta y lo deja `pagado`; `registrar_devolucion` lo deja `devuelto` y también vale para un pedido pagado y cancelado o vencido; `no_llego` lo deja `rechazado`. La decisión también cierra el comprobante que esperaba. `marcar_pagado` sobre un pago `en_revision` exige motivo. `marcar_pagado` y `confirmar` sobre un pedido cerrado responden 409.
- **`devuelto` es final.** Otro pago sobre ese pedido no lo cambia: solo avisa. Tampoco se reabre, en ningún origen: responde 409.
- **Orden de salida.** Backend y panel van juntos: con el panel anterior, un pago en línea `en_revision` no tiene botón para resolverse.
- **Mientras el pago está `en_revision` o `devuelto`,** el agente no genera otro link ni agrega productos. Dice «en revisión» o «pago devuelto» y no pide pagar de nuevo.
- **`order_items.stock_repuesto`** (entero, nulo por defecto) guarda lo que devolvió cada renglón. Reponer mueve `stock_descontado` a esa columna y solo toca renglones mayores que 0; volver a descontar hace el camino inverso y restaura `stock_descontado`, para que cancelar después devuelva otra vez. Un renglón sin dato no se repone y el aviso pide revisar el inventario. Reemplaza la regla de §7 basada en `stock_descontado = 0`.
- **Guardar un producto no pisa movimientos.** El cuerpo admite `stock_visto`, el que mostraba la pantalla. Si es igual a `stock`, el inventario no se toca. Si es distinto, se guarda solo si el inventario sigue en `stock_visto`; si cambió, responde 409 con el valor vigente. Aplicar la diferencia se descartó: un reintento la sumaría dos veces. Vale también para la ruta SSR. Sin ese campo rige lo de hoy, para no romper la APK instalada.
- **La decisión de una persona manda.** Tras `no_llego`, el cron vence el pedido sin volver a consultar la pasarela: si no, el pedido volvería a `en_revision` sin fin. `no_llego` responde 409 si Pagos ya tiene un pago aprobado o por otro monto.
- **El cron aplica lo que confirma.** Si la consulta responde `aprobado`, llama a `aplicar_pago` con el pedido bloqueado, sin esperar el evento, que puede haber fallado. Un pedido que quedó `en_revision` solo por falta de respuesta se vuelve a consultar y se resuelve solo.
- **Un pedido por transacción,** y la consulta a la pasarela nunca con el pedido bloqueado. El inventario se toca siempre en orden de `variant_id`, para no cruzarse con otra venta.
- **Alerta** por la antigüedad de la reserva vencida más vieja, no por fallos del cron: un cron pausado no deja fallos.
- **Bajar de versión.** Las columnas nuevas son aditivas. La imagen anterior muestra `devuelto` como texto y no vence pedidos; antes de volver a ella, pausar las tiendas.

**Consecuencias.** Un pedido del agente o del mostrador que se paga después de cancelado ya no se factura solo: espera a una persona. Mientras una APK vieja siga instalada, guardar un producto desde ella puede pisar el stock, como hoy.

## Adenda 2026-12-27 — carrito y checkout contra entrega (HU-TDA-07)

- **Estado de la adenda:** aceptada por el dueño (2026-12-27). Precisa §4, §5, §7 y §11.

**Problema.** Al construir el checkout, cinco puntos del ADR no alcanzan. Un token aleatorio del que solo se guarda la huella no se puede devolver en un reintento. Una sola marca en el cliente no distingue «todavía no es cliente» de «su teléfono ya cuenta». Cada pedido falso aparta stock 24 horas, y el cupo por IP no frena a quien los reparte entre muchas. La foto del pedido lleva la conversación y el canal de un chat que aquí no existe. Y nada impide vender con el vencimiento apagado.

**Decisión.**

- **El token público se deriva** del id del pedido con HMAC y `APP_SECRET_KEY`, y en la base sigue solo su SHA-256. Así, un reintento con la misma `Idempotency-Key` recibe el mismo token. Si la clave cambia, los enlaces ya entregados abren hasta que alguien reintente, y entonces se guarda la huella nueva.
- **Dos columnas en `customers`.** `provisional` lo esconde de listas, búsqueda, exportes, segmentos, KPI y sincronización de la app. `cuenta_en_cuota` decide si suma en el plan. Al confirmar o pagar deja de ser provisional siempre, y cuenta salvo que otro cliente vivo con ese teléfono ya cuente. No se unen fichas: el teléfono lo escribió el comprador y nadie lo verificó.
- **`created_at` pasa a ser el momento en que se vuelve cliente.** La app sincroniza por esa fecha: con la de la compra, quien se confirma después no llegaría nunca.
- **No se cuenta al entregar.** §7 lo pide, pero entregar exige que el pedido esté confirmado o pagado.
- **Los datos del comprador entran por la memoria del cliente** (ADR-0114), para que revocar, vencer y olvidar los encuentren. La autorización queda con el propósito `tratamiento_datos`: comprar no suscribe a promociones.
- **El precio se acepta con una huella.** `/cotizar` devuelve `cotizacion`, y el pedido la trae de vuelta. Si los precios, las cantidades o la moneda ya no coinciden, responde 409 con la cotización nueva. Un cuerpo con precio, total o descuento se rechaza.
- **Stock todo o nada.** La respuesta nombra cada producto que no alcanzó, sin decir cuántas unidades quedan.
- **Tope de pedidos sin confirmar por negocio:** 30, en la configuración del pack. Cuenta también los vencidos que nadie ha cerrado, porque todavía apartan stock. Al llegar, responde 429 y avisa al dueño una vez al día.
- **Una persona no acapara la tienda.** Cada compra lleva hasta 50 unidades en total. El negocio lo cambia en la configuración de Comercio, entre 1 y 500. Así tampoco se deduce un stock mayor probando cantidades. Caben 3 pedidos sin confirmar por teléfono y 5 por conexión. La IP se guarda en el pedido como huella con clave, distinta en cada tienda.
- **Quien nunca se confirmó se olvida a los 15 días.** No sale en Clientes, así que nadie podría atender su solicitud de borrado. Un cron diario lo suprime en todos los packs y deja el pedido sin sus datos. No toca a quien tenga un pedido en curso o un pago por revisar. Un pedido ya sin datos no se puede reabrir: no habría a quién entregarle.
- **Los pedidos de una tienda se crean de a uno,** con un candado de la base. Quien espera más de 3 segundos recibe un 409 para reintentar. Toda configuración se lee antes de tomar el candado.
- **Un reintento no vuelve a pedir Turnstile:** su token sirve una vez. Primero se busca el pedido de esa clave.
- **Sin las dos llaves de Turnstile, sin aviso de datos personales, sin contra entrega o con `TIENDA_VENCIMIENTO_ENABLED` apagado, no hay compra.** `/resolver` lo dice con `compra: null` y la tienda queda como vitrina.
- **`order/1` gana un campo opcional,** `fiscal_customer_id`, y el valor `tienda` en `channel`. `conversation_id` va vacío. Con consumidor final permitido, la factura sale sin esperar datos: no hay chat por donde pedirlos.
- **`BaseModule.requisitos_del_checkout()`**: el pack de facturación dice qué datos exige y el de comercio los pide, sin importarse. Si la consulta falla, se vende y la factura espera los datos.
- **Suprimir a un titular** borra su contacto de los pedidos cerrados y deja los montos. Un pedido en curso se conserva y se informa.

**Consecuencias.** El KPI «Pedidos» incluye los de tienda sin confirmar; «Por despachar» no. `TRUSTED_PROXY_CIDRS` debe acotarse antes de abrir la compra: es un paso del despliegue. Volver a la imagen anterior con compras hechas mostraría a los compradores provisionales como clientes: antes hay que pausar las tiendas. Al subir, las llaves de Turnstile se ponen cuando la API y los workers ya corren esta versión: la anterior confirmaría un pedido sin convertir al comprador en cliente.

## Adenda 2026-12-28 — pago en línea y estado del pedido (HU-TDA-08)

- **Estado de la adenda:** aceptada por el dueño el 2026-12-28. Precisa §3, §4, §6 y §9, y reemplaza un punto de la adenda del 2026-12-27.

**Problema.** El pedido con pago en línea necesita una página de pago que se pueda pedir más de una vez sin cobrar dos veces. PSE tarda en responder: quien vuelve y pulsa «pagar» otra vez podría pagar dos. Y quien ya compró no puede quedarse sin su pedido porque el dueño pausó la tienda.

**Decisión.**

- **Crear el pedido no habla con la pasarela.** El pedido nace por pagar y aparta stock 75 minutos. Se agrega `POST /{subdominio}/pedidos/pago`, con el token en `X-Pedido-Token`: es el único punto que entrega un link, en el primer intento y en los reintentos.
- **Antes de entregar un link se le pregunta a la pasarela por los anteriores.** Con un pago en proceso responde 409 `pago_en_proceso`; con uno hecho, 409 `pago_recibido`, y queda aplicado. Si la pasarela no responde en 30 segundos, 503 y ningún link. Preferimos frenar un reintento a cobrar dos veces.
- **`GET /{subdominio}/pedidos/estado` no cambia nada.** Devuelve una `situacion` calculada, los renglones, el total y si se puede pagar. No trae dirección, documento, teléfono ni correo. Volver de la pasarela se muestra como `por_pagar` hasta que el pago se confirme.
- **Reemplaza «sin contra entrega no hay compra»:** hay compra si el negocio ofrece contra entrega o pago en línea. El pago en línea se ofrece con su tipo activo, una cuenta que declare su mínimo y moneda COP. `/resolver` publica ese mínimo y el servidor lo vuelve a exigir al crear.
- **Una tienda pausada responde por los pedidos ya hechos,** en esas dos rutas y solo con su token. Con otro token da el mismo 404 de una dirección que no existe. Retirada, o con el negocio suspendido, no responde.
- **La mora no impide pagar un pedido existente:** el plan se valida al crear. Apagar el pago en línea sí deja de entregar links; un link ya entregado sigue cobrando y ese pago se aplica.
- **El link nuevo exige 15 minutos por delante,** así que el primer clic se puede hacer hasta 45 minutos después de pedir. Con el link ya creado se paga hasta el minuto 60. Reabrir un pedido descarta su link.
- **El negocio recibe un aviso cuando le pagan** un pedido de la tienda. El de pedido nuevo le dice que no despache hasta entonces.
- **Marcar pagado a mano no apaga el link:** si después entra el pago en línea, el negocio recibe un aviso para que devuelva uno de los dos. Y si el negocio cambia de cuenta de cobro, el link de la anterior ya no se entrega.
- **El tope de pedidos sin confirmar cuenta también los que están por pagar:** apartan el mismo stock.

**Consecuencias.** Un negocio con más de mil transacciones en el rango consultado puede recibir `desconocido` y frenar reintentos: se ve en `tienda_pasarela_sin_respuesta` y en las quejas de «intenta de nuevo». Queda por verificar en el sandbox de Wompi si un link admite otro intento tras un rechazo; si no, un reintento necesitará un link nuevo.

## Adenda 2026-12-29 — transferencia con el agente por WhatsApp (HU-TDA-15)

- **Estado de la adenda:** aceptada por el dueño (2026-12-29). Precisa §2, §5, §7, §8, §10 y §11.

**Problema.** §10 deja abierto lo que pasa en los bordes. Leer una foto tarda y el pedido puede vencer mientras tanto. Un comprobante en revisión aparta stock sin límite, así que unas fotos cualquiera podrían vaciar la tienda. Quien robe el mensaje recibiría la factura de otro. Y ofrecer transferencia con un agente que no va a contestar deja al comprador sin salida.

**Decisión.**

*El código*

- **Se deriva del id del pedido con HMAC,** como el token público, y en la base queda solo su huella (`link_code_hash`). Pedirlo dos veces da el mismo: el mensaje que ya va en camino no se invalida. Reemplaza «recargar emite otro».
- **Solo lo entrega `POST /{subdominio}/pedidos/codigo`,** con `X-Pedido-Token` y al tocar el botón. Responde el enlace de WhatsApp completo. Consultar el estado nunca lo trae, y el número del negocio para transferir solo sale por esta ruta.
- Emitir y vincular exigen lo mismo: transferencia, pedido abierto, pago pendiente o rechazado y datos del comprador sin suprimir. Vincular lo revalida con el pedido bloqueado.

*Vincular*

- **`vincular_pedido_de_tienda` está en todas las etapas de `comprobar_transferencia`,** no solo en la primera, junto con `consultar_estado_pedido`. Si la conversación ya hablaba de otro pedido, el motor cambia de pedido y retrocede. `order_id` lo sigue fijando `consultar_estado_pedido`: `procedure/1` admite un solo origen por dato.
- Mira los últimos 5 mensajes entrantes y toma el código más reciente. Solo por WhatsApp.
- **Una conversación tiene un solo pedido vinculado sin pagar.** Para vincular otro, el anterior debe pagarse, vencer o cancelarse.
- Un código inventado, de otro negocio o ya usado en otra conversación recibe la misma respuesta. Eso se comprueba antes que el vencimiento. El límite de intentos cuenta solo los fallidos: nadie puede agotar el cupo de los demás con códigos buenos.
- La respuesta incluye forma de entrega y ciudad, para que quien recibió el enlace de otra persona note que el pedido no es suyo. No incluye nombre, dirección, teléfono ni documento.

*Plazos*

- **Al vincular, el plazo pasa a ser al menos 30 minutos desde ese momento,** una vez. No se suman 30 a lo que quedaba.
- **Antes de leer una foto nueva, el plazo pasa a ser al menos 10 minutos,** con el pedido bloqueado, hasta 5 fotos por pedido. El tope limita la prórroga y la lectura; el comprobante se guarda siempre.
- **Las 24 horas para corregir** corren desde el primer rechazo y una sola vez (`transfer_rejected_at`). `extended_at` de §2 no se crea: la prórroga de 30 minutos la marca `linked_at`. Las 24 horas las dan una persona, o la lectura cuando la cuenta y la fecha son correctas y falta dinero. Cualquier otra foto rechazada no da plazo.
- **«No llegó el pago» pone el plazo en ahora.** Si no, tras las 24 horas de un rechazo el pedido retendría stock hasta un día más.
- Un comprobante en revisión no vence, como pide D-SPEC-63-10. Lo limitan el vínculo único por conversación y el tope de pedidos sin confirmar, y el negocio recibe un aviso.

*Comprobantes*

- **Solo valen las fotos enviadas después de vincular.**
- **La misma referencia en otro pedido va a revisión.** Hoy solo se compara el archivo, y otra captura de la misma transferencia pasaría como nueva. Vale para todos los orígenes.
- Un pago aprobado por la lectura en un pedido de la tienda avisa al negocio y le recuerda verificar en su banco.

*Factura, cuota y supresión*

- **La factura va al chat solo si el número de WhatsApp coincide con `buyer_phone`.** Si no, o si WhatsApp no entrega el número (`@lid`), queda en la página del pedido.
- **Un pedido vinculado no cuenta dos veces:** al pagarse, el comprador deja de ser provisional sin sumar en el plan; ya suma quien escribió.
- **Suprimir a quien vinculó no borra al comprador:** se desvincula y conserva los datos de la compra. Suprimir al comprador incluye sus comprobantes, con la foto.

*Cuándo se ofrece*

- **Una función del core responde si el WhatsApp del negocio atiende ahora,** y devuelve número y agente. Refleja lo que frena un mensaje entrante: suscripción, interruptor global, bot del negocio, conexión activa, pública, conectada y sin pausa (en Meta, la de la cuenta), horario del agente si bloquea, créditos y cupo de clientes. Mira al agente que el router elegiría para el mensaje escrito, que puede no ser el de por defecto, en la release y en la canary si hay: debe estar sin pausa y tener la tool. Un número de prueba de Twilio no sirve.
- Comercio agrega dos condiciones: que ese agente tenga una cuenta de transferencia, y que el mensaje escrito no contenga una palabra de escalamiento del negocio.
- **Con varias conexiones, la principal si atiende; si no, la primera que atienda.** Un pedido ya vinculado sigue solo en la suya.
- `/resolver` la consulta con una caché de un minuto y sin candados. Crear el pedido y pedir el código la revisan sin caché. Ante un error, no se ofrece.
- Si deja de atender después de crear el pedido, la página lo dice y conserva el contacto del negocio.

*Contrato*

- `situacion` gana `por_transferir` y `comprobante_rechazado`. `PedidoPublico` gana `transferencia`, que dice si se puede escribir y si ya se vinculó.

**Consecuencias.** `/resolver` deja ver si el negocio ofrece transferencia en ese momento, no por qué dejó de hacerlo. Un comprador cuyo código usó otra persona no puede recuperarlo: hace otro pedido, y el negocio cancela el primero. Una conversación ya escalada, en pausa o con otro especialista no se puede prever: la atiende una persona. Queda por comprobar con un journey que el agente vincule cuando estaba en medio de otra tarea, como tomar un pedido; si no lo hace, se ajusta antes de encender la forma de pago. Los agentes actuales no la ofrecen hasta republicarse.

## Adenda 2026-12-30 — vista previa de una versión (HU-TDA-11)

- **Estado de la adenda:** aceptada por el dueño (2026-12-30). Precisa §3 y §4.8.

Precisa el §4.8. El editor del panel guarda, muestra y publica.

- **La vista previa es la tienda real, no una copia en el panel.** Así no hay dos formas de pintar la misma configuración.
- **Muestra una versión guardada.** Las versiones no se editan y publicar exige el `version_id`, así que se puede publicar justo la que se vio. El servidor no registra que alguien la haya abierto: exigirlo, si hace falta para lo que genere la IA, se decide en HU-TDA-14, y pedir el enlace seguirá sin escribir nada.
- **Va por una dirección reservada, `vista-previa`,** porque una tienda sin publicar no tiene dirección. El enlace es `<TIENDA_URL con vista-previa>/<token>`. Desde ahora ningún negocio puede tomar ese nombre.
- **El token firma propósito, negocio, tienda, versión y vencimiento (una hora)** con la firma de `core.almacenamiento`. Todo uso nuevo de esa firma lleva un prefijo de propósito, para que un token no sirva en lugar de otro. No se guarda ni se revoca. En cada visita se vuelve a comprobar que la tienda esté encendida en la plataforma, que el negocio esté activo y con Comercio, y que la versión siga siendo suya.
- **Abre también una tienda pausada o retirada.** Es una excepción al §3: sirve para revisar antes de reanudar. Un negocio sin plan puede mostrar así su catálogo, de a una hora por enlace y sin vender.
- **No hay rutas públicas nuevas.** Las cinco de lectura aceptan la cabecera `X-Vista-Previa`, que manda sobre la dirección. Las de compra y de pedidos no la leen.
- **Solo lectura:** sin compra ni chat, y todo con `no-store`. Un token alterado, vencido o de una versión que ya no está da el 404 único y suma al cupo de fallos de la IP.
- **Dónde queda el token:** no en los registros de la API, y Sentry lo tapa. Sí en la dirección, así que puede quedar en el historial del navegador y en los registros de la tienda y de Cloudflare. Por eso dura poco.
- **Quien puede leer la tienda en el panel puede pedir el enlace** (`POST …/tienda/versiones/{id}/vista-previa`). No exige plan ni suscripción al día: guardar un borrador tampoco.
- **Se abre en otra pestaña.** Incrustarla en el panel obligaría a relajar `frame-ancestors 'none'` en la aplicación donde se paga.

*Lo que debe cumplir la aplicación de la tienda*

- Es la única excepción a «la aplicación no interpreta dominios»: reconoce el host **exacto** que sale de `TIENDA_URL`, o el primer segmento en los hosts por ruta. Nunca por prefijo, para no romper un dominio propio.
- Toma el token solo de la ruta, nunca de una cabecera del visitante, y revisa su forma antes de llamar a la API: pedir `/favicon.ico` no debe gastar el cupo de fallos.
- Sirve esas páginas con `Referrer-Policy: no-referrer` y `noindex`.

*Despliegue:* backend, tienda y panel, en ese orden; si el panel sale antes, su botón abre un enlace muerto. En producción necesita el comodín `*.solvershub.site`.

`TiendaVersionDetalleOut` gana `logo_url`, un enlace firmado de vida corta, y `GET …/versiones` gana `publicadas`.

## Adenda 2026-12-31 — agente y mostrador también mueven inventario al cerrar y reabrir (HU-MOS-03)

- **Estado de la adenda:** propuesta con HU-MOS-03. Cambia §7.

Termina la excepción de «los demás orígenes conservan sus saltos hasta HU-MOS-03». Los saltos siguen permitidos, pero cerrar un pedido del agente o del mostrador repone y reabrirlo descuenta otra vez. `POST /orders/{id}/status` puede responder 409 `out_of_stock` también en ellos. Un pago que llega a un pedido vencido del agente retoma el inventario o, si no alcanza, queda `en_revision` con aviso, como en la tienda. El aviso de «cancelaste un pedido pagado» sale para los tres. La regla completa está en la adenda de ADR-0230.

## Adenda 2026-12-31 — crear la tienda con IA (HU-TDA-14)

- **Estado de la adenda:** aceptada (2026-12-31). Precisa §2, §4.8 y §12, y cierra lo que la adenda de HU-TDA-11 dejó para esta historia.

**Decisión.**

*Qué hace la IA y qué hace el servidor*

- **El logo no se manda a la IA.** Cambia el §12, que preveía leerlo con el conector de visión. Sus colores los cuenta el servidor en los píxeles: no cuesta, da siempre lo mismo y un texto escondido en la imagen no tiene a quién darle órdenes. La lectura con IA queda para el manual de marca (HU-TDA-16).
- **Una llamada de texto da dos direcciones visuales.** La IA elige entre opciones cerradas (letras, bordes, tipo de fondo, cuál color de la marca va en cada sitio, orden de las secciones, productos) y escribe textos cortos. El servidor calcula la paleta para que siempre cumpla el contraste, y traduce los alias de los productos. Precios, ids y existencias no se le mandan. Precios, stock, políticas, contacto, entregas, asistente y nombre no están en su formato de respuesta.
- **Un texto que afirma algo sin comprobar se cambia por el de la plantilla, solo en ese campo,** y se avisa. Es una lista de palabras y cifras: envíos, garantías, descuentos, premios, opiniones y similares. Puede cambiar de más; no reemplaza la revisión del dueño, que por eso es obligatoria. Rechazar toda la generación por una frase haría pagar dos veces.
- Las preguntas frecuentes no las escribe: obligan a inventar respuestas.

*Nada pisa el trabajo del dueño*

- **Generar crea dos versiones de origen `ia` marcadas como propuesta.** No son el borrador, no salen en la lista de versiones, no suben `lock_version` y no se pueden publicar.
- **Elegir crea otra versión** sobre el borrador de ese momento, con `lock_version`. De la IA entran el tema, el eslogan, los textos para buscadores, la portada, las secciones de catálogo y un texto sobre el negocio si el dueño no tenía uno. Lo demás se conserva. Si no cabe todo, se recorta primero lo de la IA.
- **La generación guarda qué versión reemplazó,** así que volver atrás es apuntar el borrador a ella. Elegir una y después la otra conserva ese punto. Deja de ofrecerse al publicar.

*Publicar lo que escribió la IA*

- **Exige haberla visto y aceptarla.** El servidor anota la primera vez que la tienda **sirve** esa versión con un enlace de vista previa válido; pedir el enlace no escribe nada. Prueba que se abrió, no quién la miró. La escribe una ruta pública de lectura: es una sola marca por versión, solo con el token firmado, y si la escritura falla la página abre igual.
- **La aceptación** («Revisé la tienda y puedo usar esta marca») guarda quién y cuándo, y se pide hasta que se publique una vez.
- **Las dos exigencias pasan a las versiones que salgan de ella,** por separado: editar a mano no salta la revisión.
- **La base también lo exige:** dos `CHECK` impiden marcar como publicada una propuesta o una versión sin revisar, también desde una instancia con el código anterior.
- **Lo que no cubre:** copiar a mano el texto de una propuesta, en el panel o por la API, cuenta como escrito por esa persona. Hace falta el mismo permiso con el que se acepta la revisión.
- **Las versiones hechas solo a mano se publican como antes.** Precisa el §4.8: exigirlo siempre obligaría a abrir la vista previa para corregir una tilde.

*El trabajo y lo que cuesta*

- Tabla `pack_commerce_storefront_generations`, con RLS forzada. **Una activa por negocio** (índice único parcial) y clave de idempotencia: un doble clic devuelve la misma.
- **Siempre con la llave de la plataforma,** también si el negocio tiene la suya. El estimado se muestra antes y se repite al pedirla; el saldo se revisa al pedirla y al empezar.
- **Cinco al día por negocio, en su zona horaria.** Cuenta toda respuesta de la IA, aunque no sirva. `called_at` se escribe antes de llamar: si el worker se cae después, cuenta. Si el proveedor no respondió no se cobra ni cuenta, con un máximo de diez intentos al día.
- **La tarea no se reentrega** (`register_task(..., reentregar=False)`): repetirla cobraría dos veces. Lo que no termine en diez minutos vence, y se revisa al consultar, al pedir otra y en un barrido.
- El consumo de `kind = 'generacion'` tiene renglón propio en el desglose de créditos. El total no cambia.

**Consecuencias.** `GET …/tienda/resolver` con vista previa deja de ser de solo lectura. Quien reciba el enlace y lo abra cuenta como «vista»; la aceptación sigue siendo de alguien con permiso de escritura en el panel. El estimado es provisional hasta medirlo con marcas de prueba y la IA real. HU-TDA-16 y HU-TDA-17 usarán la misma tabla, el mismo tope y la misma tarea.

`POST …/tienda/logo` gana `colores`; las versiones ganan `falta_ver` y `falta_aceptar`; publicar gana `confirmo_revision` y tres códigos 409: `propuesta_sin_elegir`, `falta_vista_previa` y `falta_confirmar`. Rutas nuevas en `…/tienda/generaciones`: ver, pedir, consultar, elegir y volver.

## Adenda 2026-12-31 — ajustar la tienda hablando (HU-TDA-17)

- **Estado de la adenda:** aceptada (2026-12-31). Precisa §12 y la adenda de HU-TDA-14.

**Problema.** Crear con IA rehace la página completa. Para un cambio puntual hace falta tocar solo lo pedido, mostrarlo y poder deshacerlo. Y dos reglas vigentes estorban: el tope compartido de cinco al día no deja afinar, y el validador rechaza una promesa aunque la escriba el dueño.

**Decisión.**

*Qué cambia y quién lo decide*

- **La IA devuelve una lista cerrada de cambios, no una configuración.** El servidor la aplica sobre el borrador y calcula la diferencia. Lo que la lista no nombra queda idéntico. La única excepción son los colores derivados: al cambiar uno o el fondo se recalcula la paleta para que cumpla el contraste, y salen en la diferencia.
- **Puede tocar** colores, fondo, letras, bordes, eslogan, portada, anuncio, títulos de sección, texto sobre el negocio, textos para buscadores, y el orden, la visibilidad y el contenido de las secciones de catálogo. Los bloques propios del dueño se pueden mover, mostrar u ocultar. Precios, existencias, políticas, contacto, entregas, asistente, nombre, logo, dirección y preguntas frecuentes no están en su formato de respuesta.
- **No recibe** precios, existencias, la sección de contacto, las preguntas, el pie ni las políticas. Sí recibe tal cual el pedido y los textos del anuncio, la portada y los bloques de texto: un teléfono escrito ahí le llega. Productos, categorías y secciones van con alias, porque puede haber dos secciones del mismo tipo. Ve hasta 40 productos y, además, los que ya están en la página. Las listas se cambian agregando, quitando o moviendo, nunca enteras.
- **Fuera de alcance:** motivos de una lista cerrada; el texto lo escribe el servidor. Un pedido mixto propone lo posible y nombra lo demás.

*Promesas en los textos*

- **Cambia el §12 para los ajustes:** un texto con cifras o promesas se acepta si es una cita exacta y seguida del pedido del dueño. La diferencia lo señala y le pide confirmar que es cierto. Citar fuera de contexto («no ofrezcas envío gratis») puede pasar el validador; lo frenan el clic de aplicar y la revisión antes de publicar.
- En cualquier otro caso **se queda el texto que había**, no el de la plantilla, y se avisa.

*Aplicar y deshacer*

- **Pedir un ajuste no crea versiones ni toca el borrador.** Aplicar es otra petición, con `lock_version` y la huella de la diferencia que se vio. Crea una versión de origen `ia` que exige vista previa y aceptación.
- **Se aplica sobre el borrador de ese momento.** Los bloques no tienen id: cada uno se busca por contenido idéntico al de la versión base, con una sola coincidencia. Si no aparece, 409 y no se aplica nada. Si la diferencia cambió, se devuelve la nueva para confirmarla.
- **Solo se aplica el último ajuste.** Pedir otro descarta el pendiente.
- **Una sola pila de deshacer** para propuestas y ajustes, del último al primero, hasta publicar. Si hubo ediciones a mano después, el panel avisa que también se quitan.
- **Elegir otra propuesta de una generación ya usada, con ajustes encima, responde 409:** primero se deshacen. Si no, se perdería el punto al que volver. Elegir una de una generación nueva sí se puede: parte de la tienda ajustada y conserva lo que es del dueño.

*El trabajo y lo que cuesta*

- La misma tabla y la misma tarea, con `kind = 'ajustar'`. No hay migración: descartado y deshecho se anotan en `result`.
- **Veinte ajustes al día por negocio, aparte de las cinco generaciones,** con un máximo de treinta intentos. Cambia el tope compartido que anunció la adenda anterior. Un pedido fuera de alcance cuenta y se cobra: la IA ya respondió.
- **Sigue habiendo una sola tarea activa por negocio.** Pedir una con otra de distinto tipo en marcha responde 409 `generacion_en_curso`.

**Consecuencias.** La adenda de HU-TDA-14 daba su estimado por provisional: se midió el 2026-12-31 con `deepseek-flash`, tres marcas de cinco productos y dos corridas. Costó 0,8 a 0,9 créditos por generación; se sigue mostrando 2, por los catálogos de hasta 40 productos, que no se midieron. Los ajustes muestran ese mismo estimado hasta medirlos. Falta evaluarlos con unos 20 pedidos y la IA real, con OK del dueño.

Rutas nuevas en `…/tienda/ajustes`: pedir, consultar, aplicar y descartar. Deshacer usa la de volver que ya existe.

## Adenda 2026-12-31 — leer el manual de marca en PDF (HU-TDA-16)

- **Estado de la adenda:** aceptada (2026-12-31). Cierra la dependencia que §12 dejó abierta y cambia el borrado a los 30 días.

**Problema.** El manual trae colores, letras, logo y tono que hoy el dueño escribe a mano. Es un archivo ajeno, puede ser grande, estar escaneado o traer órdenes escondidas. Y §12 no decidió con qué se abre.

**Decisión.**

*Dónde se abre*

- **El PDF se abre en el navegador de quien lo elige, con PDF.js** (`pdfjs-dist`, Apache 2.0), en un proceso aparte del navegador y sin ejecutar los scripts del documento. El servidor no suma un analizador de PDF: la imagen de Docker no cambia y ningún archivo ajeno de ese tipo llega a procesarse junto a los datos de otros negocios.
- **El archivo no se sube ni se guarda.** Cambia §12 y D-SPEC-63-11: sin original no hay nada que borrar a los 30 días, ni cron para hacerlo. Sí salen del navegador el texto de las páginas o, si no tienen, imágenes de ellas; las procesa el servidor y las lee el proveedor de IA. El panel lo dice antes de confirmar.
- **Límites en el navegador:** 20 MB, 20 páginas y un minuto. Con más páginas, el dueño elige cuáles. Un archivo con clave, dañado o muy grande se explica ahí mismo, sin costo, y sigue con logo y preguntas.

*Qué acepta el servidor*

- **No confía en el panel.** Hasta 20 páginas con su número, 5.000 caracteres por página y cinco hojas JPEG de 2 MB, decodificadas y guardadas de nuevo sin metadatos, como los logos.
- **Las hojas tienen perfil y carpeta propios, sin ruta pública.** El texto y las hojas se borran al terminar la lectura; si algo falla, un barrido lo hace en menos de una hora.
- **La huella sha256 la calcula el navegador** y se busca solo dentro del negocio. El servidor no puede comprobarla porque no recibe el archivo; una huella falsa solo afecta a quien la envía.

*Cómo se lee*

- **Con texto, una llamada.** El servidor busca los colores escritos (HEX y RGB) y la IA dice cuál es el principal, qué letras pide, el tono y en qué página está el logo.
- **Sin texto, visión:** hojas de cuatro páginas, una llamada por hoja, cinco como máximo. Todo lo que sale de una imagen queda por revisar.
- **Cada dato cita su página y el servidor lo comprueba:** contra el texto, o contra los píxeles si es un color leído en una imagen. Lo que no aparece se descarta.
- **CMYK se convierte de forma aproximada y queda por revisar.** Pantone no se convierte.
- **Las letras salen de la lista cerrada de la tienda.** Si el manual pide otra, se propone la más parecida y se dice cuál pedía.
- **El logo lo recorta el dueño** en la página señalada y entra por la ruta de logos que ya existe.
- **El manual es contenido.** El formato de respuesta solo admite colores, letras, tono y página del logo. El tono es texto libre: el dueño lo ve y lo corrige antes de usarlo, entra a la propuesta como dato delimitado, y el validador de textos de §12 sigue vigente. No cambia la voz del agente.
- **Siempre la IA de la plataforma,** también la de visión y aunque el negocio tenga su llave. Si la de visión no está disponible, se dice antes de cobrar.

*Cómo se usa y qué cuesta*

- **Nada se aplica solo.** El dueño confirma la marca corregida y se guarda con la lectura. «Proponer con IA» la recibe como respuestas: letras y tono son dos datos opcionales nuevos. Las dos propuestas respetan los colores y letras confirmados y varían lo demás.
- La misma tabla y la misma tarea, con `kind = 'marca'`. No hay migración. Sigue habiendo una sola tarea activa por negocio.
- **Tres lecturas al día por negocio,** aparte de las propuestas y los ajustes. Un manual ya leído devuelve lo guardado: no llama a la IA, no cuenta y no se cobra.
- **Si falla una hoja,** se conserva lo leído en las demás, se dice qué páginas faltaron y se cobran solo las que la IA respondió.
- El consumo lleva `result.proposito = 'tienda_marca'`. El costo se estima y se muestra antes de confirmar: cerca de 2 créditos con texto y hasta 10 escaneado, calculado con las tarifas y sin medir.

**Alternativa descartada.** `pypdfium2` en un subproceso con límites: funciona en cualquier celular y permite guardar el original, pero mete código nativo que interpreta archivos ajenos en el servidor, y aislarlo bien exigiría otro contenedor.

**Consecuencias.**

- Leer el manual depende del equipo del dueño. Falta probarlo en celulares, Safari y Firefox, con archivos pesados y con un manual real.
- El panel suma unos 2 MB que se descargan solo al elegir un PDF, servidos desde su propio origen: la política de seguridad de contenido no cambia.
- La skill del equipo (HU-TDA-09) usa las mismas rutas y prepara el texto o las hojas en el equipo de quien la corre.
- Aciertos, costo y tiempo se miden con IA real al terminar las historias de SPEC-63.

Rutas nuevas en `…/tienda/marca`: pedir la lectura, consultarla y confirmar la marca. La de otro negocio responde 404.

## Adenda 2026-12-31 — dominio propio y pie en Basic (HU-TDA-10)

- **Estado de la adenda:** aceptada (2026-12-31). La conexión del dominio espera la condición previa de abajo.

**Problema.** §2, §3 y §13 prevén el dominio propio, pero no dicen cómo se prueba de quién es, qué pasa mientras se activa o cuando falla, ni qué distingue a una tienda «sin marca»: hoy ninguna muestra «SolversHub».

**Decisión.**

*Cómo se conecta*

- **Un solo registro CNAME** hacia la dirección propia de la tienda (`<subdominio>.solvershub.site`). Ese destino es la prueba de dueño: nadie más puede tenerlo, y el registro de otro negocio apunta a otra tienda.
- **Primero el registro, después Cloudflare.** El hostname se crea en Cloudflare for SaaS solo cuando el CNAME ya apunta a la tienda. Un dominio inventado no gasta cupo ni llega al proveedor.
- **Tres estados para el dueño:** falta el registro, preparando el certificado y activo. Solo el activo resuelve.
- **El dominio es único entre activos.** Uno pendiente no bloquea a su verdadero dueño.
- **Un dominio activo por tienda.** Al cambiarlo, el anterior sigue hasta que el nuevo quede activo.
- **No se admiten** dominios raíz, comodines, direcciones IP ni nombres bajo los dominios de la plataforma. Cinco dominios distintos al día por negocio.
- **Las llamadas a Cloudflare van en una tarea aparte,** repetible sin duplicar. El token solo alcanza dominios personalizados y Turnstile, vive en el entorno del servidor y nunca sale en registros ni respuestas.

*Qué cambia al activarse*

- La dirección de la tienda pasa a ser el dominio en factura, WhatsApp, regreso del pago y vista al compartir. La de `solvershub.site` redirige; **los pedidos ya hechos abren donde se compró**.
- El origen se agrega al chat y el hostname a un widget de Turnstile, sin quitar los existentes. Solo queda activo si ambos pasos terminan. Aviso a la plataforma al llegar a 150 dominios.

*Cuando algo cambia*

- **Revisión cada hora.** Tras tres fallas seguidas deja de resolver, la tienda vuelve a su dirección, se avisa al dueño y se alerta a la plataforma. Un error de Cloudflare o de la red no cuenta como falla del dominio. Si se arregla, vuelve solo.
- **Al bajar a Basic** sigue 30 días; después redirige a la dirección de siempre. Para Free o falta de pago rige la gracia actual de la tienda.
- **Al quitarlo, cambiarlo o purgar el negocio** se retira de Cloudflare, del chat y de Turnstile. Si el proveedor falla, queda pendiente y se reintenta.

*Marca*

- **Basic lleva el pie «Creada con SolversHub»,** con enlace. Premium y Empresarial no, por `features.marca_propia`, con dominio propio o sin él. Lo decide el servidor: no es un ajuste de la tienda.
- «Sin marca» cubre pie, título, ícono, vista al compartir, chat y enlaces. No oculta `solvershub.site` en los registros DNS ni en el código de la página.

**Condición previa.** La documentación revisada no confirma que un túnel de Cloudflare sirva como destino (`fallback origin`) de dominios de otras zonas. Se comprueba con la cuenta del dueño y un dominio ajeno a `solvershub.site` **antes de programar la conexión**. También se comprueba que el CNAME pueda apuntar a la dirección de cada tienda. Si algo falla, esta adenda se corrige y se vuelve a presentar. El pie de Basic no depende de esto.

**Alternativas descartadas.**

- Un segundo registro TXT para probar el dueño: más seguro de explicar, pero duplica lo que el negocio debe configurar. Queda como salida si el destino por tienda no funciona.
- Certificados propios en el servidor: evita el proveedor, pero expone la IP y obliga a operar la renovación.

**Consecuencias.**

- 100 dominios incluidos y USD 0,10 al mes por cada adicional; activar el servicio pide un medio de pago.
- La regla final del túnel, hoy `404`, pasa a entregar los dominios desconocidos a la tienda, que responde 404 a los no conectados.
- El tope práctico sigue por debajo de 200 dominios, por Turnstile.
- Tabla nueva `pack_commerce_storefront_domains`, con `tenant_id`, RLS forzada y borrado lógico, y rutas en `…/tienda/dominio` para agregar, consultar y quitar. La de otro negocio responde 404.

## Adenda 2026-12-31 — el asistente arma el carrito (HU-TDA-12)

- **Estado de la adenda:** aceptada (2026-12-31). Cambia la adenda de HU-TDA-05 (el chat deja de ser ajeno a la compra) y precisa ADR-0117 §2, ADR-0118 §3 y ADR-0199 §14 dentro de la tienda.

**Problema.** El chat de la tienda puede crear pedidos por su cuenta mientras el comprador llena el carrito: una misma compra puede acabar en dos pedidos. Y la adenda de HU-TDA-05 dejó al chat sin forma de hablar con la tienda. Quitarle herramientas no basta: una tarea abierta, una confirmación pendiente o una regla de enrutamiento llegan al mismo pedido por otro camino.

**Decisión.**

*De dónde viene la charla*

- **El visitante de la tienda tiene identidad propia:** `web:tienda:<id>`. La arma el servidor cuando la página se abrió para una tienda. Un visitante no puede escribirla: su id no admite `:`. Así la charla es otra desde el primer mensaje, y un reintento o un mensaje recuperado conserva de dónde vino.
- **La página lo sabe por su dirección:** `asistente_url` lleva la tienda, y el servidor comprueba que sea del mismo negocio que la clave del chat. `/config` responde el origen de esa tienda. `widget.js` y el chat abierto directamente no la llevan y no cambian.
- **El core solo conoce una «superficie» de la conversación,** sin saber qué es una tienda. Se calcula una vez, al recibir el mensaje o empezar el turno, y las herramientas la leen del contexto como ya leen el negocio: `ToolContext` no cambia. El pack declara qué acciones, procedimientos y playbook cambian en ella, con un método nuevo y opcional de `BaseModule`, y responde si en ella rige el carrito: tienda publicada, asistente encendido y `compra` distinta de `null`. Si no, el chat se comporta como hoy. Si la consulta falla, tampoco se crean pedidos.
- **La renovación de identificadores** conserva el prefijo de la tienda.
- La marca la declara el navegador. Mentir solo lleva al otro chat, que ya es público.

*Qué se ofrece en la tienda*

- **Las herramientas pueden depender de la superficie.** ADR-0199 §14 lo descartó por falta de un segundo caso; este lo es. `pedir_telefono` no cambia.
- **No se ofrecen ni se ejecutan** `generar_cotizacion`, `aplicar_promocion`, `confirmar_cotizacion`, `crear_pedido` ni `agregar_item_pedido`. Depende de la superficie y no de lo que declare el agente: un traspaso a otro agente no lo evade. Se niega donde la acción se ejecuta y no solo al ofrecerla, así que tampoco pasa un botón de confirmación tocado antes del turno.
- **`tomar_pedido` no está disponible,** aunque el módulo de Comercio lo declara siempre activo. Vale para todas sus entradas: el modelo, las reglas del router, la pila, los encargos y el aviso que invita a abrirlo. `procedure/1` no cambia.
- **Se conservan** consultar un pedido, pagarlo y comprobar una transferencia: cobrar lo ya pedido no es otra venta.
- **Una tarea de `tomar_pedido` ya abierta** se cancela al empezar el turno, con su confirmación pendiente, si todavía no creó un pedido. Si ya lo creó, sigue hasta pagarse. La cotización abierta deja de mostrarse como vigente.
- **`proponer_carrito` se concede a quien ya puede usar `crear_pedido`,** por herramienta o por procedimiento, sin publicar otra versión. Es una excepción a ADR-0118 §3 y solo en este sentido: un permiso mayor da uno menor, y nunca al revés. La relación la declara la herramienta, con un campo opcional del SDK, y se calcula sobre lo que la versión del agente declara. Si el dueño la deshabilita en el agente, no se ofrece. No entra a `flow.json` ni a los bloques fijos.
- **El playbook `ventas` se reemplaza por `tienda`** (`playbooks/superficie/tienda.md` del pack: los de esa carpeta nunca entran a la lista de los demás agentes), también si el negocio lo había personalizado, y el flujo de venta no se agrega al prompt. El resto del prompt es el mismo. Los dos juntos se contradirían. Es una segunda compilación de la **misma versión** del agente: sale de la versión y del binario, tiene su propia caché y sigue a canary y rollback. Por eso no exige publicar otra versión, al contrario de lo que anotaba la historia.

*La tarjeta*

- **El modelo entrega variantes y cantidades, nada más.** `proponer_carrito` las valida con la regla del catálogo público y los topes de la compra, y responde qué falta elegir o qué no alcanza, sin decir cuántas unidades quedan. Nombre y precio los pone el servidor.
- **La envía la herramienta,** como `pedir_telefono`, una vez por llamada. Es un tipo nuevo de `messages.interactive`, `accion_de_pagina`, con su capacidad en el chat web: el core guarda los datos sin interpretarlos. Una migración amplía el CHECK. Donde no hay esa capacidad, no se envía.
- **«Agregar al carrito» no pasa por el modelo** ni gasta créditos.

*Entre el chat y la tienda*

- **Dos mensajes con versión, por `postMessage`:** `agregar`, con variantes y cantidades, y `resultado`. Sin precios, nombres, enlaces ni datos de la persona.
- **La tienda acepta solo** los que vienen de su propio `<iframe>` y de `TIENDA_CHAT_ORIGEN`. **El chat envía solo** al origen de la tienda que da el servidor, nunca a `*`, y exige ese origen y esa ventana en la respuesta.
- **La tienda vuelve a cotizar antes de agregar,** todo o nada, con los topes del carrito. Un mensaje repetido no agrega dos veces. Con un envío sin respuesta pendiente, no toca el carrito y lo dice.
- **Sin firma criptográfica,** aunque la historia la pedía. El origen ya está verificado, y un mensaje falso solo agregaría un producto real a su precio real, que la persona revisa antes de pagar.
- **«Ir a pagar» es un enlace de la tienda,** en la cabecera del chat. El asistente lo nombra. El chat no navega la página ni recibe el contenido del carrito.

**Alternativas descartadas.**

- Marcar cada mensaje y no la conversación: dos mensajes de páginas distintas se juntan en un turno, un reintento pierde la marca y una compra a medias pasa de una página a otra.
- Prohibir los pedidos con una instrucción: el modelo puede no seguirla.
- Que el asistente cambie el carrito sin el botón: la persona no habría aceptado nada.
- Pedir que cada agente se publique de nuevo: hasta hacerlo, la tienda vendería por dos caminos.

**Consecuencias.**

- Las charlas abiertas en una tienda empiezan de nuevo. Quien escriba en la tienda y en otra página del negocio cuenta como dos clientes en el plan.
- Las reglas de venta que un negocio personalizó no aplican en ese chat. Las promociones tampoco: el carrito no las cobra.
- Una acción declarativa propia que cree pedidos en otro sistema no se reconoce y sigue disponible. Las suscripciones por chat no cambian.
- Cambian tres aplicaciones y salen en este orden: backend, landing, tienda. Con una versión mezclada, la tarjeta se ve como texto o avisa que se agregue desde la página del producto.
- Al volver a la imagen anterior, el chat de la tienda toma pedidos otra vez; las tarjetas ya enviadas se leen como texto y el CHECK ampliado no se revierte.
