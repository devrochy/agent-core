# ADR-0156 — Vertical inmobiliaria: pack `pack_inmobiliario` con inventario geoespacial

- **Estado:** propuesto (se acepta al firmarse el piloto, D-31 de solvershub-docs).
- **Fecha:** 2026-10-24
- **Contexto:** SPEC-28 «InmoAgent» de solvershub-docs, HU-INMO-01. **Amplía:** ADR-0154 (geocodificación fuera del perfil, punto 3; 0154 está propuesto y se acepta antes que este). **Usa:** ADR-0164 (supresión por titular), ADR-0165 (salida estructurada del canal), ADR-0001 (RLS), ADR-0004 (tablas por pack), ADR-0023 (nada al core con un solo consumidor), ADR-0053 (PII y purga), ADR-0058 (PostGIS), ADR-0112 a 0119 (Agent OS).

## Contexto

Una inmobiliaria atiende por WhatsApp a compradores, arrendatarios, propietarios, arrendatarios que pagan canon y asesores. agent-core no tiene la entidad inmueble. La búsqueda de commerce es `ILIKE`, sin rangos ni ubicación. PostGIS está instalado pero ninguna consulta de lectura lo usa (cobranza solo mantiene `geom` por trigger). La ubicación que comparte el cliente se pierde en el gateway. El dueño cerró las decisiones D-SPEC-28-4 a 9 y P-27 a P-31 el 2026-10-24.

## Decisión

Se crea un pack de primera parte, `pack_inmobiliario`, con estas reglas. Cada punto nombra su HU.

1. **Inventario geoespacial con aislamiento por negocio** (HU-INMO-10).
   - Tablas `pack_inmobiliario_*` con árbol Alembic propio, `tenant_id` al frente en PK, UNIQUE, EXCLUDE e índices.
   - RLS forzada, únicos parciales `WHERE deleted_at IS NULL` y sin DELETE.
   - La primera migración crea `postgis`, `btree_gist`, `btree_gin`, `pg_trgm` y `unaccent` con `IF NOT EXISTS`, sin depender de la migración de calendar; `unaccent` va envuelta en una función `IMMUTABLE` para el `tsvector`.
   - `inmuebles.geom geography(Point,4326)` calculado por una función de trigger `SECURITY INVOKER` (molde `pack-cobranza/alembic/versions/0002_postgis.py`, sin su índice GIST sin `tenant_id`), con índice GIST `(tenant_id, geom)`.
   - Texto libre con `tsvector` español + `unaccent` + trigramas.
   - Sin vistas con `tenant_id` en `public` (las recorre `purge_tenant`).
2. **Zonas y POI por negocio** (HU-INMO-12, HU-INMO-13, D-SPEC-28-5).
   - `zonas` (multipolígono) y `pois` se importan de OpenStreetMap por ciudad y se guardan en las tablas de cada negocio.
   - Las cercanías se precalculan en `cercanias`.
   - Un catálogo compartido entre negocios requiere un ADR propio.
3. **Geocodificación: pin primero y luego LocationIQ por el servicio del core** (P-27). **Amplía ADR-0154.**
   - Si el cliente o el asesor comparten un pin, se usa el pin.
   - Si no hay pin, el pack llama `core.geocoding.geocodificar` sobre direcciones de **inmuebles** y sobre lugares que nombra quien busca, no solo sobre el perfil del cliente.
   - La cuota sigue siendo `consumir_cuota(tenant_id)`. La importación masiva del panel tiene su propio tope, `GEOCODING_MAX_IMPORTACION_POR_DIA`, y se procesa por lotes en una tarea `register_task`, para no gastar en un día el tope de 200 del perfil.
   - La importación cuenta también contra el tope global, y su tope propio no puede pasar del 25 % del global: una inmobiliaria no deja sin geocodificación al resto de los negocios.
   - Para confirmar se necesitan hasta 3 candidatos: el core agrega una función que los devuelve (hoy `geocodificar` pide `limit: 1`) y deja `geocodificar` intacta para el perfil. El modelo nunca elige.
   - El resultado va a `geocache` del negocio: consulta como HMAC con una llave derivada por negocio de un secreto de plataforma, `expira_at` según la licencia del proveedor, nunca compartida.
   - Las coordenadas del inmueble viven en `inmuebles`, no en hechos `perfil`.
4. **Búsqueda, scoring y relajación en el servidor** (HU-INMO-14, HU-INMO-15).
   - El LLM solo llena parámetros tipados.
   - El servidor filtra, mide con `ST_DWithin` y `ST_Distance`, puntúa con pesos por negocio, explica y propone relajaciones con su conteo.
   - Precios, distancias, direcciones, horarios y links nunca salen del modelo.
5. **Privacidad de la dirección** (D-SPEC-28-8, P-30).
   - Mientras el cliente no tenga una visita confirmada a ese inmueble, se muestran barrio y distancias redondeadas a 100 m.
   - Con la visita confirmada se da la dirección exacta.
   - Es configurable por negocio: `revelar_direccion` ∈ `nunca|tras_agendar|siempre`.
   - Los cálculos de desplazamiento sin visita parten de la celda gruesa, no del punto exacto.
6. **Entrada y salida estructurada del canal** (HU-INMO-02, HU-INMO-03, D-SPEC-28-9): la decide ADR-0165, porque es un cambio del core que también usaría commerce. La vertical usa índices opacos (`inm:3`) en las filas y valida el payload contra lo que el servidor guardó de la conversación. El botón es de HU-AOS-09 de punta a punta.
7. **Pipeline comercial propio** (HU-INMO-20, D-SPEC-28-7).
   - `oportunidades` y `oportunidad_eventos` (append-only) en el pack.
   - El lead es el `Customer` del core (ADR-0022) y se muestra en la vista global de leads por `LeadProvider` (ADR-0056).
8. **Especialistas** (HU-INMO-30, D-SPEC-28-6).
   - Con el Agent OS: Coordinador + `asesor_comercial`, `captacion` y `arriendos` + General.
   - Geo, match y relevo son cálculos o back-office, no agentes.
   - Antes del Agent OS: secciones de `flow.json`.
9. **Supresión por titular** (HU-INMO-09): el punto de extensión del core lo decide ADR-0164. El pack lo implementa:
   - anonimiza ubicación, preferencias implícitas, datos de captación, documento, parámetros del CMA, destino de desplazamiento y oferta;
   - borra las claves `inmo:{tenant_id}:{conversation_id}:*` de cada conversación del titular;
   - las tablas append-only lo permiten por trigger, nunca por RULE.
10. **Archivos** con `core.almacenamiento`, bajo `TENANTS_ROOT/<slug>/{inmuebles,captaciones,informes}/`: los borra la purga del negocio.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Extender `pack_commerce` con el inmueble | Su catálogo es de productos con stock. Mezclaría ciclos de vida y obligaría a activar commerce |
| Embeddings para la búsqueda en v1 | Los filtros y el geo cubren lo medible. La semántica entra apagada y medida (adenda de ADR-0145, HU-INMO-40) |
| Mapbox o Google como geocodificador | Licencias que limitan guardar el resultado. LocationIQ ya está integrado (ADR-0154) |
| Siete agentes, uno por "subagente" del encargo | Multiplica los errores de ruta. Geo, match y relevo no conversan (D-27) |

## Consecuencias

**Positivas:** una vertical sin fork que reutiliza agenda, suscripciones, pagos, conocimiento y verificador. Las cifras y la dirección quedan bajo control del servidor.

**Negativas / lo que aceptamos pagar:**
- Un pack grande (unas 15 tablas).
- La cobertura de OpenStreetMap en direcciones colombianas es irregular, y se compensa con pin y corrección en el panel.
- La importación geocodifica por lotes y puede tardar más de un día con inventarios grandes.

**Qué haría que revisáramos esto:**
- Que más del 10 % de las ubicaciones del piloto necesiten corrección del asesor.
- Que una segunda vertical necesite inventario geoespacial: en ese caso, la parte genérica se sube al core con su ADR.

## Impacto en el código

- `packages/pack-inmobiliario/` (nuevo).
- `core/geocoding/service.py`: función que devuelve hasta 3 candidatos; `geocodificar` queda igual para el perfil.
- `core/geocoding/config.py`: `GEOCODING_MAX_IMPORTACION_POR_DIA`, con tope del 25 % del global.
- Secreto de plataforma para el HMAC de `geocache`.
- Lo del canal y la supresión, en ADR-0165 y ADR-0164.

## Adenda 2026-12-11 · HU-INMO-13 (puntos de interés)

- **Proveedor y salida.** Los puntos de interés se importan de OpenStreetMap con la API pública de Overpass (`overpass-api.de`, host fijo en el código y en el manifest del pack, `plugin_http`). Es uso justo: una consulta por ciudad y como mucho cada 30 días. Si el servicio cae o limita, el cron reintenta al día siguiente y las cercanías siguen con lo ya guardado; la salida es un Overpass propio, que `ScopedHttp` no alcanza por IP privada y por eso iría como servicio de plataforma del core (molde de ADR-0163).
- **Rendimiento bajo RLS.** `ST_DWithin` no es LEAKPROOF: no se usa como condición de índice. `pois` guarda `lat` y `lng` planas con índice `(tenant_id, categoria, lat)` y el recálculo acota con ese rango antes de medir la distancia exacta. Sin SECURITY DEFINER ni BYPASSRLS.
- **Atribución.** Quien muestre al cliente un nombre de POI atribuye «© OpenStreetMap contributors» (ODbL).

## Adenda 2026-12-11 · HU-INMO-12 (geocodificación con confirmación y zonas)

- **Proveedor.** La clave del geocodificador sigue siendo de la plataforma (ADR-0154 §2): no hay `geocodificador` ni `api_key` en la configuración del negocio, a pesar de design.md «Configuración», y la salida a red es la del servicio del core (`core.geocoding`), no `ScopedHttp` del pack, a pesar del texto de la HU. Rige el §3 de este ADR.
- **Candidatos y cuota.** `core.geocoding.geocodificar_candidatos` devuelve hasta 3 lugares; `geocodificar` queda igual. `consumir_cuota(tenant_id)` se gasta solo al ir al proveedor (nunca con una respuesta de `geocache`) y hay un tope por conversación (10 al día) para que un chat abierto no agote el cupo global. Sin importación masiva en esta HU, no se agrega `GEOCODING_MAX_IMPORTACION_POR_DIA`: entra con la HU que la use (HU-INMO-11/18).
- **Licencia.** `core.geocoding.vigencia_licencia` es una lista cerrada y fail-closed (proveedor desconocido = no se guarda). La lectura de `geocache` filtra `expira_at > now()`: el cron diario solo anula las coordenadas vencidas.
- **HMAC.** `core.geocoding.huella_de_consulta` deriva una llave por negocio de `APP_SECRET_KEY` y firma la consulta normalizada. El secreto no sale del core. (Deuda: la misma derivación existe en `core/kernel/a2a.py`, `core/provisioning/antiabuso.py` y `core/kernel/opciones/payload.py`; unificarla es otro cambio.)
- **El modelo no elige.** El cliente confirma con una lista de índices opacos `ubi:N` guardada en Redis (`inmo:{tenant}:{conversación}:ubicacion_candidatos`, 30 min). `inmo_resolver_ubicacion` solo recibe `registrar_eleccion`: el servidor lee la elección del último mensaje del cliente (número o título de la fila) y la cruza con lo guardado. Lo confirmado queda en `ubicacion_confirmada` (24 h) para HU-INMO-14, 18 y 35; las coordenadas nunca pasan por el modelo.
- **Lista.** Se envía con `send_interactive_to_conversation` (el molde de `pedir_telefono`), no con la clave reservada `_interactive` de ADR-0165 §2, que aún no está implementada en el `safe_renderer`; en canales sin botones sale numerada en texto.
- **Zonas.** `zonas` por negocio con `fuente` osm|negocio; contornos de OSM de relaciones y vías cerradas (los barrios que OSM solo trae como nodo no tienen polígono y quedan sin zona hasta que el negocio la dibuje). La zona de un inmueble la calcula un trigger `SECURITY INVOKER`; con RLS forzada `ST_Contains` y `%` no son LEAKPROOF y el planificador puede no usar GIST/GIN, tolerable con cientos de zonas por negocio.


## Adenda 2026-12-11 — Oportunidades y leads (HU-INMO-20)

Precisa §7 frente a ADR-0193 (aceptado después): los leads viven en el core y ningún pack importa su modelo.

1. **Dos embudos, dos preguntas.** El lead del core es el embudo de la **persona** (`nuevo → … → convertido/perdido`,
   seguimiento y valor del lead). La oportunidad del pack es el **negocio inmobiliario** de esa persona por tipo
   (`compra`, `arriendo`, `captacion`) e inmueble, con asesor y etapas propias (`nuevo → contactado → visita → oferta →
   separado → cerrado_ganado/cerrado_perdido`). **Nada se sincroniza entre los dos**: cada uno tiene su dueño y su puerta
   de escritura (`core.leads.etapas` y `pack_inmobiliario.oportunidades.cambiar_etapa`).
2. **Lo que NO duplica.** La oportunidad no lleva `origen`, `proxima_accion_at` ni texto libre: el origen sale del canal
   del lead y el seguimiento/recordatorios son del lead (`lead_followups`). Sí guarda `valor_estimado` (precio del
   inmueble, distinto del valor del lead) y `motivo_perdida` del catálogo cerrado del core
   (`core.leads.catalogo.MOTIVOS_DE_PERDIDA`, con CHECK).
3. **Vista global (ADR-0056).** El pack aporta a Clientes tres columnas (`inmo_etapa`, `inmo_asesor`, `inmo_interes`), el
   filtro `inmo_etapa` y los cambios en la línea de tiempo, por `lead_registry`. Las claves llevan prefijo porque el core
   ya registra `origen`, `valor_estimado` y `motivo_perdida`. Con varias oportunidades se muestra la abierta más reciente.
   El provider lee solo tablas del pack, nunca el modelo `Lead` del core.
4. **Asignación.** Asesores activos con cuenta vigente en el negocio que atienden la operación del tipo (`compra→venta`);
   con zona, primero los de la zona, luego los generalistas y por último cualquiera; entre varios, rotación por
   `ultimo_asignado_at` bajo `FOR UPDATE OF asesores SKIP LOCKED`. Sin asesor elegible la oportunidad queda sin asignar
   (el aviso a los dueños sigue siendo la red de seguridad, ADR-0107).
5. **Historia append-only.** `oportunidad_eventos` solo admite INSERT; el trigger de HU-INMO-09 deja anonimizar
   `detalle` (notas). El vínculo `customer_id` de la oportunidad se **conserva** en la supresión del titular: es un UUID
   lógico al `Customer` del core, que ya queda anonimizado, y la oportunidad no guarda datos personales propios.
6. **Visita confirmada.** `registrar_visita` es la única puerta; la llama HU-INMO-21 desde su handler de
   `appointment.confirmed` (la `referencia` de la cita lleva el prefijo del pack, ADR-0158). Aquí no hay suscripción: sin
   la tabla `visitas` nadie emitiría el evento con un cliente real.

## Adenda 2026-12-11 — Contratos de arriendo y cobro del canon (HU-INMO-23)

1. **Dos tablas del pack** (migración 0009, RLS forzada): `contratos` (inmueble, arrendatario, canon, día de pago, fechas,
   `estado` borrador→vigente→terminado, `estado_cobro`) y `contrato_cargos`, el **espejo** de los cargos. Ninguna FK ni
   lectura hacia `pack_subscriptions`: `suscripcion_id` y `charge_id` son UUID lógicos (invariante 5).
2. **El cobro es de pack-subscriptions** (ADR-0160). Marcar vigente llama a `core.subscriptions.crear_contrato` con
   referencia `contrato:<id>`, `autogestion=false` y `pack_duenio=pack_inmobiliario`; el concepto es `Canon <código>` (sin
   dirección, D-SPEC-28-8) para que las tools `sub_*` pidan cuál. No hay cobro propio ni recordatorios propios.
3. **Un contrato vigente por inmueble** lo garantiza el único parcial `(tenant_id, inmueble_id) WHERE estado='vigente'`, no
   una lectura previa. `marcar_vigente` va en tres pasos (reclamar el único, crear la suscripción —idempotente por su
   referencia—, guardar `suscripcion_id`); solo un rechazo determinista del proveedor devuelve el contrato a borrador, y
   cualquier otro fallo lo deja vigente **sin cobro** y reintentable (volver a borrador tras crear la suscripción ataría la
   referencia a datos que luego se editarían).
4. **Espejo por eventos.** `subscription.charge_created|charge_paid|past_due` (outbox, bajo el negocio del evento) se resuelven
   por `subscription_id` dentro del negocio y solo si el cliente del payload es el arrendatario; el handler es idempotente
   y a prueba de desorden (`pagado` nunca retrocede; cualquiera de los tres puede ser el primer evento de un cargo porque
   `charge_created` sale en horario legal o no sale). `estado_cobro` se deriva de los cargos: `en_mora` > `pendiente` > `al_dia`.
   Un fallo del espejo se registra y no se propaga (`emit_strict` repetiría también el aviso del core al cliente).
5. **`inmo_link_canon`.** El cliente sale de `ToolContext`; solo cuentan los contratos vigentes de ese arrendatario; con
   varios se pide el código del inmueble, validado contra los suyos. Monto y link salen de `charge_link` (cargo pendiente).
6. **Fin.** `terminar` cancela la suscripción con `actor=admin:<id>` (el panel puede gestionar una suscripción sin
   autogestión) y un cron diario pasa a `terminado` los contratos cuyo fin ya pasó y cuya suscripción terminó por fin de
   plazo (`get` ya no la ve: `suscripcion_no_encontrada`).
7. **Supresión del titular (ADR-0164).** Los contratos vigentes y terminados se **conservan** (soporte del canon cobrado,
   por validar con el abogado, HU-GTM-02) y se informan en `conservado`; los borradores se retiran (`deleted_at`). El
   vínculo `arrendatario_customer_id` se conserva como en las oportunidades. Sin datos personales nuevos: ADR-0161 no aplica
   hasta que se sumen cédula, codeudor o documentos.
8. **Fuera de alcance.** Gestión de la mora (HU-INMO-24), incremento anual (HU-INMO-25), PDF y firma, y liquidación al propietario.

## Adenda 2026-12-12 — Mora e incremento anual del canon (HU-INMO-24)

1. **«En mora» sigue siendo `estado_cobro`**, no un estado nuevo de `Contrato.estado` (que conserva borrador → vigente → terminado). La migración 0012 suma `en_mora_desde`, que el espejo fija al **pasar** a mora (la fecha del cargo vencido más antiguo) y limpia al salir. El aviso sale de la transición, no del evento: `subscription.past_due` repetido no repite nada.
2. **Quién recibe qué.** Asesor del inmueble: push (como el relevo, HU-INMO-07), validado contra `tenant_user`. Propietario (solo si `notificar_propietario_mora`): aviso declarado `inmobiliario.contrato_en_mora` por el outbox, en la transacción del espejo pero dentro de un savepoint (si falla el aviso, el espejo y `en_mora_desde` se confirman igual y ese aviso no se reintenta), con el código del inmueble y la fecha, sin datos del arrendatario. **El arrendatario no recibe nada de este pack**: su recordatorio de cobro y su horario legal (HU-SUB-18) son de pack-subscriptions; repetirlo aquí sería el cobro duplicado que ADR-0160 descartó.
3. **`ajustes_canon`** (migración 0012, RLS forzada): un ajuste por aniversario, único `(tenant_id, contrato_id, fecha_efectiva)` mientras no esté descartado. El ciclo de 12 meses arranca en el inicio del contrato o en el último ajuste aplicado **o descartado** (un descarte cierra el ciclo; no se vuelve a proponer cada día). Un solo ajuste abierto por contrato.
4. **Tope legal (Ley 820 de 2003, art. 20), calculado por el servidor.** Vivienda: `canon_nuevo = min(regla pactada, canon × (1 + IPC del año calendario anterior a la fecha efectiva))`, siempre redondeado hacia abajo (así `≤` aunque el cociente tenga más decimales) y con un CHECK `canon_nuevo <= tope_calculado`. Sin el IPC de ese año cargado, o sin que el resultado suba el canon, no se propone nada: nunca se inventa un tope. Comercial: la regla pactada, sin tope (Código de Comercio, **por verificar con el abogado**, HU-GTM-02). Por verificar también: que el año de referencia del IPC sea el calendario anterior a la fecha efectiva y no el de los 12 meses previos.
5. **Quién carga el IPC y quién aprueba (P-28, abierta).** Mientras tanto, el negocio carga el IPC en la configuración del pack (`ipc_por_anio`) y un asesor aprueba desde el panel; `incremento_requiere_aprobacion=false` salta la aprobación. Cambiar de decisión no cambia el modelo de datos.
6. **No se aplica sin aviso escrito.** El aviso al arrendatario (`inmobiliario.canon_ajuste_notificado`, outbox, misma transacción que el paso a `notificado`) debe salir con `aviso_incremento_dias` de anticipación; si ya no alcanza, la fecha efectiva se corre al primer día de pago que sí lo permita y, si eso cambia el IPC aplicable o el canon, el ajuste vuelve a `propuesto`. Solo un ajuste `notificado` cuya fecha efectiva llegó se aplica.
7. **El valor se programa al notificar, no al aplicar.** pack-subscriptions genera el cargo unos días antes de cada cobro; programar el valor el día de la fecha efectiva dejaría el primer cargo con el valor viejo. `core.subscriptions.programar_valor` (`solicitante=pack_inmobiliario`, sin prorrateo: lo usan los cargos que empiezan en la fecha efectiva o después, ADR-0160 §8) no hace nada hasta `desde`, así que adelantarlo es seguro; el cron lo repite (idempotente) y `aviso_incremento_dias` tiene mínimo 5. Descartar un ajuste notificado reprograma el canon anterior. En la fecha efectiva solo cambia `Contrato.canon`.
7b. **Aviso entregado.** El ajuste pasa a `notificado` al encolar el aviso en el outbox (misma transacción), y solo si el arrendatario tiene una conversación de WhatsApp; **no hay señal de entrega**: un aviso sin plantilla en ventana cerrada puede no llegar. Pendiente de decidir con el abogado: si WhatsApp vale como «aviso escrito» (el art. 20 puede exigir servicio postal o el mecanismo pactado en el contrato) y el tope del art. 18 (1 % del valor comercial), que no se modela.
7c. **Guardas del IPC.** `ipc_por_anio` se acota a 0–30 % con años de 4 dígitos y la BD verifica `tope_calculado <= canon_anterior × (1 + ipc/100)`; la salida esperada de P-28 es que el IPC sea dato de la plataforma y no de cada negocio. `ajustes_canon` no tiene `deleted_at` (es histórico: se descarta con `estado`, sin DELETE).
8. **Fuera de este PR** (siguientes): re-aviso al asesor a los N días de mora (`alertas_de_mora`), el cron de contratos por vencer (aviso a 90/60/30 días, parte de la DoD de la HU) y las pantallas del panel (la API de ajustes ya está). El cron del incremento corre a las 09:00 hora de Colombia.

## Adenda 2026-12-11 · HU-INMO-14 (búsqueda con filtros y consultas geoespaciales)

- **Una consulta del servidor bajo RLS.** `pack_inmobiliario.busqueda` arma una sola consulta parametrizada con `tenant_id`, `deleted_at IS NULL` y `estado_comercial = 'publicado'`. Con RLS forzada `ST_DWithin` no es LEAKPROOF: se acota antes con `lat`/`lng BETWEEN` y se mide después; sin SECURITY DEFINER ni BYPASSRLS ni índice nuevo. Medido como `app_runtime` con 10⁴ inmuebles (más 5·10³ de otro negocio): p95 ≈ 15 ms, muy por debajo de los 300 ms; no hace falta ADR aparte.
- **Presupuesto.** La tolerancia (`tolerancia_presupuesto_pct`, 10 %) es filtro duro, como pide design.md «Filtros duros». Lo que supera el máximo del cliente se marca `sobre_presupuesto` y se ordena después. HU-INMO-15 debe definir su relajación «+10 %» sobre un tope que ya incluye la tolerancia.
- **Orden mínimo, sin puntaje.** Primero lo que cabe en el presupuesto, luego por distancia REDONDEADA (si hay punto) y luego los más recientes. El puntaje, la explicación y la escalera de relajación son de HU-INMO-15.
- **Privacidad (D-SPEC-28-8).** La distancia que ve el modelo y el cliente va a 100 m. Los radios (`radio_m`, `radio_min_m`) y las distancias de cercanía pedidas se ajustan a múltiplos de 100 m: con enteros libres, búsquedas de 1000, 999, 998… delatarían la distancia exacta. Se ordena por la distancia redondeada y hay un tope diario de búsquedas por conversación (`max_busquedas_por_conversacion_dia`, 30) contra mover el pin de a poco. La tool devuelve `radio_aplicado_m` cuando el radio se recorta al máximo.
- **El modelo no elige el lugar.** `usar_ubicacion_confirmada` lee `ubicacion_confirmada` (HU-INMO-12). Un candidato de `fuente = "zona"` sin radio busca por zona y sus hijas (CTE recursivo, profundidad ≤ 5); cualquier otro, o una zona con radio, busca por círculo. La decisión sale de `fuente`, no de que exista `zona_id` (que `_con_zona` también pone a pines y POI).
- **Lista y contrato con HU-INMO-17.** Las filas son `inm:N` con N ACUMULADO en la conversación (la segunda búsqueda sigue en el siguiente número; un inmueble repetido conserva el suyo) y el número va en el título de la fila (el cliente responde con el título). Los ids reales están solo en Redis: `inmo:{tenant}:{conversación}:inmuebles_mostrados` (JSON, 24 h, 100 como máximo y luego se reinicia). Se envía con `send_interactive_to_conversation` como la lista de lugares de HU-INMO-12, no con `_interactive` (ADR-0165 §2 sigue sin implementarse en el `safe_renderer`).
- **`busquedas`.** Migración 0008, append-only como `oportunidad_eventos` (trigger de 0002 con `customer_id`, `conversation_id` y `parametros`). `parametros` guarda zona o celda de ~1 km, nunca la coordenada cruda ni el texto libre (solo un indicador y su hash). `recomendaciones` y `perfiles_busqueda` siguen en HU-INMO-15/16. Un reintento con la misma `idempotency_key` no registra dos veces (`SET NX` en Redis).
- **Se aparta de design.md.** (1) `side_effect = "write"` (ADR-0207) y no «read»: registra la búsqueda; por eso no es `solo_lectura` y no responde consultas entre agentes. (2) No hay caché de resultados `(conversation_id, hash(parametros))`: cada búsqueda se calcula (≈ 15 ms) y la deduplicación es la de la escritura. (3) El simulador del panel SÍ lee el inventario del negocio, pero no registra ni manda la lista.
- **Cercanías con retraso.** Las `cercanias` se recalculan de noche (HU-INMO-13): un inmueble publicado hoy no pasa el filtro de cercanía hasta el día siguiente.

## Adenda 2026-12-11 · HU-INMO-35 (entorno del barrio y desplazamiento)

- **Celda gruesa.** Rejilla fija de 0,005° (~550 m), constante de `pack_inmobiliario.desplazamiento` (`celda_gruesa`, `centro_de_celda`), no configuración del negocio: es un piso de privacidad. Sin visita al inmueble (HU-INMO-19 aún no existe), el origen de la ruta es el centro de la celda del inmueble y el destino se rutea hasta el centro de SU celda; nunca el punto exacto. Con las dos puntas en celda el error puede pasar de 500 m (a pie, hasta un par de pasos de 5 min): el aviso dice que son tiempos estimados.
- **Destino.** Vive solo en Redis (`inmo:{tenant}:{conversación}:destinos`, 24 h) como nombre y celda; el lugar lo confirma el cliente con `inmo_resolver_ubicacion` (sin cambios) y `inmo_guardar_destino` (única tool que escribe, solo estado de la conversación) lo copia del servidor. Tope `max_destinos_por_conversacion` (3, entre 1 y 5). Guardarlo en el perfil como celda gruesa con consentimiento llega con HU-INMO-16.
- **Perfil de búsqueda (HU-INMO-16).** Migración 0013, `pack_inmobiliario_perfiles_busqueda`: un perfil ACTIVO por `(tenant_id, customer_id, operacion)` (único parcial), mutable y con borrado lógico; lo escribe el SERVIDOR en cada `inmo_buscar` (lo que el cliente pidió, no lo relajado) y la supresión por titular lo retira (`suprimir._perfiles`). Se aparta de design.md: (1) en lugar de `centro geography` guarda `celda_lat`/`celda_lng` de 2 decimales (~1 km), `zonas` y el nombre del lugar solo si es público (zona o POI): nunca el pin del cliente, igual que `busquedas.parametros`; al retomar, `inmo_perfil_actual` re-siembra el lugar confirmado desde el centro de la celda (fuente `pin`: las razones no afirman «a X m de <lugar>» con un punto aproximado), así que lo retomado es aproximado (hasta ~800 m en diagonal del original; el radio no se amplía). (2) `inmo_guardar_perfil` y las alertas (`alertas_activas`, siempre en falso) esperan a HU-INMO-22 y el consentimiento de HU-CHAN-03: el perfil se guarda solo, sin que el modelo lo escriba. (3) `implicitas` se recalcula siempre desde el historial (`recomendaciones.motivo` + atributos del inmueble): un «no me interesa» cuyo motivo nombra un atributo que el inmueble NO tiene enseña esa preferencia desde `implicitas_umbral` (2) rechazos, con `implicitas_paso` por rechazo y tope `implicitas_tope`; solo atributos del inmueble (parqueadero o una característica del vocabulario) y entra al puntaje como un factor más (`peso_implicitas`, 0,05). El modelo no calcula nada ni se le pide un parámetro nuevo. (4) El perfil sin búsquedas en `perfil_inactivo_meses` (12) se cierra al leerlo, sin cron. Base de tratamiento: el perfil y lo aprendido son datos OPERATIVOS del servicio de búsqueda (como `busquedas` y `recomendaciones`, que ya se guardan sin el aviso de datos): se guardan al buscar, sin pin crudo, y la supresión por titular los retira; solo la copia al perfil del cliente respeta el aviso. Los perfiles que nadie vuelve a leer no tienen barrido de cierre todavía (queda para HU-INMO-22, que ya recorre perfiles). Guardar el destino de HU-INMO-35 en el perfil (celda gruesa, con consentimiento) se difiere a HU-INMO-22 con HU-CHAN-03: esta HU no agrega columna de destinos. `inmo_perfil_actual` NO pisa un lugar que el cliente ya confirmó en la conversación. `implicitas` se calcula al leer, por operación. El resumen corto (`busqueda_inmuebles`) se copia al perfil del cliente con `guardar_datos` (respeta namespaces y aviso de datos).
- **Caché de ruta.** `inmo:{tenant}:ruta:{inmueble}:{celda_destino}:{modo}`, 24 h como el destino. No lleva conversación ni cliente (es el tiempo entre dos celdas), por eso `suprimir_titular` no la toca y vence sola; el purge del negocio la cubre.
- **Inmuebles mostrados.** `inmo_entorno` e `inmo_desplazamiento` leen los ids de `inmuebles_mostrados` (Redis, que escribe la búsqueda de HU-INMO-14); entran por el índice que el cliente ve y la base los revalida con el negocio. Sin HU-INMO-14 las tools responden «aún no has mostrado inmuebles».
- **El lugar confirmado es único** (`ubicacion_confirmada`): confirmar un destino pisa el lugar de una búsqueda en curso. Contrato con HU-INMO-14: la búsqueda debe guardar su ancla con sus criterios y no releer ese slot en «muéstrame más».
- **Seguridad.** No se califican barrios: `inmo_entorno(tema=seguridad)` devuelve un texto fijo de configuración y ofrece al asesor.

## Adenda 2026-12-12 · HU-INMO-15 (recomendaciones explicadas y relajación de filtros)

- **Puntaje normalizado.** `score = Σ wₖ·sₖ / Σ wₖ` sobre los factores que aplican a esa búsqueda (sin presupuesto no puntúa el precio). Sobre design.md (`Σ wₖ·sₖ`): el `score` de `recomendaciones` está en 0–1 y ordena DENTRO de una búsqueda; no es comparable entre búsquedas con factores distintos. HU-INMO-16 no debe aprender del valor absoluto. El factor de preferencias implícitas llega con HU-INMO-16.
- **Razones del servidor.** 2 o 3 por inmueble, con valores del servidor (precio, distancia redondeada a 100 m, que también es la que puntúa y desempata: D-SPEC-28-8). El texto de cada razón y de cada ajuste es configuración (ADR-0017). `recomendaciones.explicacion` solo lleva nombres públicos (POI, zona) o una etiqueta genérica, nunca lo que el cliente escribió (una dirección); `motivo` es dato personal y la supresión lo anula. Por zonas vecinas la razón no afirma que el inmueble está «en» la zona pedida.
- **Escalera de relajación.** Cada paso se mide APARTE contra los filtros originales y se informa su conteo real; se detiene en el primero con `min_sin_relajar` (3) o más. Límite conocido: si ningún paso solo da resultados pero dos juntos sí, se responde «ningún ajuste da resultados»; se mide en el piloto (`busquedas.relajaciones`) antes de acumular pasos. El «+10 %» del presupuesto se aplica al máximo del cliente y la tolerancia se vuelve a aplicar encima (1,21× con los valores por defecto): el rótulo muestra el tope real. El paso de design.md «quitar lo deseable» se implementa como `cercanias` (quitar las cercanías pedidas), porque lo deseable no filtra.
- **Lo indispensable.** La operación, las características indispensables y el texto nunca se relajan; el cliente puede declarar además `presupuesto`, `radio`, `habitaciones`, `cercanias` o `tipo` en `indispensables`. El ajuste elegido (`relajar`) solo se acepta si el servidor lo ofreció para esos mismos filtros (huella en Redis, ADR-0165): el modelo no puede relajar lo indispensable omitiéndolo.
- **`recomendaciones`.** Migración 0010, casi append-only (solo cambian `feedback`, `motivo` y `feedback_at`; sin borrado). `inmo_registrar_feedback` entra aquí porque el criterio «sin repetir» la necesita; HU-INMO-16 consume `feedback` y `motivo`, no crea otra tool. Lo descartado se excluye por cliente (`busquedas.customer_id`).
- **Pendiente.** Alerta con consentimiento tras una búsqueda vacía (HU-CHAN-03); redondear la distancia solo mientras no haya visita al inmueble (hoy siempre, HU-INMO-17); el playbook `recomendaciones-y-relajacion` no lo carga ningún agente hasta el tipo de agente de HU-INMO-30; reiniciar la numeración `inm:N` al llegar a 100 mostrados puede hacer que una lista vieja apunte a otro inmueble (ahora también al marcar feedback): subir `MAX_MOSTRADOS` o versionar la lista cuando se pruebe con clientes reales.

## Adenda 2026-12-12 · HU-INMO-17 (fichas en el chat y verificación de hechos)

- **Ficha.** `inmo_ver_ficha(indice)` (solo lectura, grupo `busqueda`) entra por el índice mostrado y solo da inmuebles PUBLICADOS. La portada sale por `_image_url` (ADR-0165 solo implementó esa clave, no `_media` ni `_location`) y solo si el canal envía imágenes; con varias fichas en un turno sale la última foto. La ficha no lleva link ni mapa: un pin exacto revelaría la dirección reservada.
- **Verificación.** Los montos van numéricos bajo `precio` y `monto` (la administración, anidada como `monto`); el verificador del core (ADR-0119) los compara con el conjunto de montos de la conversación, no con el inmueble citado: tras `inmo_buscar`, el precio de otro inmueble de la lista también pasa. Esa distinción llega con HU-INMO-27. El pack declara `ficha_enviada` y `link_inmueble` (esta última nunca está respaldada: no hay links). Sin guardrail heurístico.
- **Dirección.** Se entrega según `revelar_direccion`; con `tras_agendar`, solo si `ficha.tiene_visita_confirmada(cliente, inmueble)`. **Punto de extensión: hoy devuelve siempre `False`; HU-INMO-19 debe reemplazarla** (puede apoyarse en `Oportunidad.inmueble_id` / `registrar_visita` o en su tabla). Mientras tanto, con el valor por defecto ningún negocio revela la dirección. Sin dirección tampoco sale la descripción ni va al modelo.
- **Deuda registrada.** EXIF/GPS de las fotos (limpiar al guardar en los perfiles `inmueble` y `captacion`); título y barrio libres pueden traer la dirección (validar al guardar); `inmo_buscar(texto=)` indexa título y descripción y sirve de oráculo de la dirección reservada.

## Adenda 2026-12-12 · HU-INMO-19 (visitas con el asesor del inmueble)

- **Agenda.** Las visitas reservan por `scheduling_registry.para(solicitante="pack_inmobiliario")` (ADR-0159): el pack no importa pack-calendar ni guarda la cita; su tabla `pack_inmobiliario_visitas` (migración 0014) es el vínculo (`reserva_ref`, la referencia local con que se reservó, y `reserva_id`, el id de la cita). Una visita VIVA (agendada o reprogramada) por `(tenant_id, customer_id, inmueble_id)`; una segunda llamada responde `ya_tiene_visita` y manda a reprogramar.
- **Horarios ofrecidos como estado del servidor.** `inmo_disponibilidad_visita` guarda en Redis (`inmo:{tenant}:{conversación}:visita_horarios`, 6 h, cubierta por la supresión del titular) los horarios que ofreció, por inmueble (agendar) o por visita (reprogramar). `horario` es el NÚMERO de uno de ellos: el modelo nunca aporta una hora ni un id. Un choque reescribe la lista con las alternativas de la capacidad. Sobre design.md: la tool recibe `indice`/`visita` y `horario` como número, no `horario` libre, porque el gate «horario ofrecido» es determinista.
- **Idempotencia.** El id de la visita es `uuid5(tenant, "visita:" + idempotency_key)` y es también la `referencia` y la clave de idempotencia de la reserva: reintentar la misma llamada devuelve la misma cita (`repetida`) y el alta de la fila es por `reserva_ref`. Si el insert falla o pierde la carrera contra otra visita viva del mismo cliente e inmueble, se cancela la reserva (compensación). La clave de la llamada del LLM cambia en cada reintento (`conversación:tool_call.id`), así que NO hay «reintento que complete» una visita: si el proceso muere entre la reserva y el insert queda una cita huérfana que no se reconcilia sola.
- **Dirección.** `ficha.tiene_visita_confirmada` (punto de extensión de HU-INMO-17) consulta ahora las visitas del cliente (agendada, reprogramada o realizada). La confirmación la arma el servidor (`_safe_append`) con la dirección según `revelar_direccion`; la auditoría no la guarda. **Fuera de alcance:** el origen de las rutas de `inmo_desplazamiento` sigue siendo la celda gruesa aunque haya visita (no hay criterio de HU que lo pida).
- **Recordatorios.** Los manda pack-calendar sobre la cita (`recordatorios_horas` de su configuración; el plan decide si salen). El aviso de «visita confirmada» no se declara: la confirmación ya la da el asistente en la conversación (`origen="asistente"`).
- **Zona horaria.** La del negocio (`zona_del_negocio`, ADR-0202), sin campo propio. Tras un choque se vuelve a consultar `disponibilidad` (con zona) en vez de interpretar los `HH:MM` de `alternativas`, que no traen zona (a revisar en ADR-0159).
- **Oportunidad.** Reemplaza el §6 de HU-INMO-20: `oportunidades.registrar_visita` la llama la tool de agendar (idempotente por `dedupe_key`; si falla no deshace la visita), no un handler de `appointment.confirmed`; HU-INMO-21 no debe añadir una segunda puerta.
- **Agenda → visita.** `appointment.changed` con `referencia` de este pack reprograma o cancela la visita (`al_cambiar_cita`); los cambios del propio asistente llegan igual y no cambian nada.
- **Pendiente.** Estados `realizada` y `no_asistio`, calificación e interés posterior (HU-INMO-21); procedimiento `agendar_visita` y botón de confirmación (HU-INMO-27, HU-AOS-09); los cuatro evals golden del diseño (`visita-feliz`, `visita-horario-no-ofrecido`, `visita-reprograma`, `visita-sin-asesor`) necesitan grabación con el LLM del dueño. Una cita huérfana (el proceso muere entre reservar y crear la fila) no se reconcilia sola; se podría cruzar con `appointment.confirmed` (`referencia_cita`).

## Adenda 2026-12-12 — Alertas de coincidencias y reenganche de leads (HU-INMO-22)

Dos avisos de **marketing** declarados por el pack (HU-INMO-04 + HU-CHAN-03, ADR-0229): `inmobiliario.alerta_coincidencia` e `inmobiliario.reenganche_lead`, ambos con `tope_semanal="alertas_max_por_semana"`. El pack **no guarda consentimiento**: el core exige `customer_consents` (propósito `promociones`, la última fila manda; `BAJA` revoca), plan con campañas, plantilla `MARKETING` aprobada y el tope. El pack solo decide a quién y cuándo emitir y se adelanta al core con la misma consulta (`core.marketing`): sin consentimiento no emite ni gasta cupo.

- **Se aparta de design.md** (cron «por evento `inmueble_publicado` + resumen diario»): no hay evento de publicación (`cambiar_estado` no emite) y un cruce por evento obligaría a tocar el inventario; el cron `alertas_coincidencias` corre cada hora (minuto 20) y cruza cada perfil con `alertas_activas` con lo publicado **después de su marca de agua** (`perfiles_busqueda.alertas_revisadas_at`, migración 0016) usando `busqueda.construir_consulta` con un parámetro nuevo `publicados_desde`: los filtros duros son exactamente los de `inmo_buscar` (lo deseable no filtra) y no hay un segundo SQL de filtros. Una alerta por cliente y corrida (el cupo es del cliente, no del perfil); los descartados («no me interesa») no vuelven.
- **Marca de agua.** Avanza al cruzar. Sin consentimiento avanza (la autorización no vale hacia atrás); al **tope semanal no avanza** (cuando haya cupo sale la mejor coincidencia desde entonces); activar las alertas la fija en «ahora» (solo lo que se publique desde ese momento) y desactivarlas la borra. Un traslape de 2 minutos cubre una publicación confirmada en plena corrida; lo cruzado dos veces lo frena la clave de idempotencia (`{perfil_id}:{inmueble_id}`).
- **Reenganche.** `reenganche_leads` (diario, 10:00 Colombia): oportunidades abiertas con `ultima_actividad_at` de hace `dias_reenganche` (14) o más y sin `reenganche_at` posterior; una vez por enfriamiento (clave `{oportunidad_id}:{ciclo}`, con el ciclo = la última actividad), sin molestar a quien escribió en ese lapso. Sin consentimiento no se marca: si luego lo da, sigue siendo candidata. `reenganche_at` es columna de `oportunidades` (0016): no hay tabla nueva.
- **Activación.** La tool `inmo_activar_alertas(activar)` (grupo `busqueda`; solo toca el perfil activo del cliente de la conversación) prende o apaga `alertas_activas`. NO otorga la autorización: eso es del core (el equipo la registra en la ficha del cliente; la baja del cliente manda). Sin autorización responde `activadas_sin_autorizacion` y no promete envíos. El perfil lo escribe el servidor al buscar; el modelo no lo escribe (`inmo_guardar_perfil` queda descartada: no hace falta).
- **Horario legal.** Los dos crons solo **emiten** de lunes a viernes de 7 a 19 y los sábados de 8 a 15 (hora del negocio, `app_settings.timezone`), nunca domingos ni festivos de Colombia (`horario.py`; Ley 2300 de 2023 que la Superintendencia Financiera extiende a la publicidad; alcance por confirmar con el abogado, HU-GTM-02). El core no impone horario al marketing y `pack_subscriptions` tiene su propio cálculo para cobranza que un pack no puede importar (invariante 5): `horario.py` repite los festivos (Ley 51 de 1983) y queda como candidato a subir al core. La entrega por el outbox no garantiza el horario si el despachador se retrasa horas (mismo límite que el resto de avisos de pack).
- **Retención.** El cron de alertas cierra los perfiles sin búsquedas en `perfil_inactivo_meses` (el barrido que ADR-0156 §HU-INMO-16 dejó para esta HU) y apaga sus alertas. Guardar el destino de HU-INMO-35 en el perfil sigue pendiente (no hay columna ni caso de uso aún).
- **Pendiente.** Plantilla `MARKETING` aprobada y mapeada a cada evento en cada negocio (panel de avisos); golden de punta a punta con el agente de la vertical (depende de HU-INMO-30 y de cassettes con el LLM del dueño); `inmobiliario.precio_bajo` (HU-INMO-39) reutilizará este camino.

### Enmienda HU-INMO-39: historial de precio y aviso de baja

- El historial de precio lo escribe un trigger `SECURITY DEFINER` (la HU decía `SECURITY INVOKER`): `app_runtime` solo lee `pack_inmobiliario_precio_historial`, así que ni el asistente ni un bug pueden fabricar una baja. La función fija `search_path`, califica la tabla y toma el `tenant_id` de `NEW`.
- El trigger no emite eventos: el aviso `inmobiliario.precio_bajo` (marketing, plantilla `precio_bajo_para_ti`) lo emite el cron `avisos_baja_precio` por el outbox, sobre la baja neta tras un reposo, para que una corrección del mismo día no avise (un evento del outbox no se retira). «Queda para el resumen» no tiene resumen que lo reciba hoy: al tope semanal la baja no se avisa ni se arrastra.

