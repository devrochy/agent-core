# ADR-0229 — Avisos de marketing de los packs: consentimiento, plantilla y tope en el core

- **Estado:** propuesto (HU-CHAN-03, SPEC-17; destraba HU-INMO-22, 39 y 41)
- **Fecha:** 2026-12-12
- **Usa:** ADR-0150 (consentimiento `promociones` y envío a un segmento), ADR-0157 (avisos declarados por los packs), ADR-0108 (avisos por evento), HU-BILL-26 (`campanas` por plan). **Enmienda:** ADR-0157 §1 (el aviso declarado gana una categoría).
- **No decide:** si las campañas programadas y los segmentos guardados son un pack o van al core (D-SPEC-17-1 sigue pendiente).

## Contexto
HU-CHAN-03 pedía un «pack de marketing». La enmienda del 2026-10-21 (HU-CRM-06) movió al core el consentimiento (`customer_consents`) y los envíos a un segmento (`segment_sends`, `segment_send_recipients`), y con D-68 «pack» ya no es el nombre de una habilidad. Lo que falta de la HU y que otras HU necesitan **ya** es otra cosa: HU-INMO-22 (alertas de coincidencias y reenganche de leads) manda una **plantilla de marketing** a un cliente por un evento del pack, y exige «consentimiento con una sola fuente, sin campo propio en el pack».

Hechos verificados en el código el 2026-12-12:
- HU-ARCH-13 (plantillas fuera de 24 h) está en el core: `send_template_to_conversation`, `approved_template_for`.
- HU-BILL-06: `core/billing/creditos.py` mide y cotiza (`template_sent` 0,3 créditos), pero **ningún envío saliente bloquea por créditos** (no hay `alcanza()` en el sender ni en los avisos). Se documenta el hueco; no se inventa. El costo se informa, como en ADR-0150.
- Un aviso de pack (`avisos_de_pack.avisar` → `send_event_notice`) con la ventana abierta mandaba **texto libre** y sin mirar consentimiento: inaceptable para una promoción.

## Decisión
1. **`core/marketing.py`** es la fuente única de las reglas de marketing: `estados_de_consentimiento`, `tiene_consentimiento`, `lista_permitida` (guarda de test) y `plantillas_de_marketing_recibidas` (tope por cliente). Se mueven desde `core/admin/envios_segmento.py`, que las importa de vuelta con los mismos nombres (comportamiento idéntico). Un pack no importa `core.admin`.
2. **`AvisoDeclarado` gana `categoria`** (`utilidad` por defecto | `marketing`) y `tope_semanal` (nombre de un campo `int` de la config del pack; vacío = tope del core, 1 por semana). Se validan al activar. El manifiesto solo los incluye si la categoría no es `utilidad`: el hash de los packs con avisos de utilidad **no cambia**.
3. **`send_event_notice(..., marketing=True)`** (lo pasa `avisos_de_pack` según la categoría). Un aviso de marketing:
   - lo frena el plan sin campañas completas (`plan_feature_not_included`, un `failed` como el resto de avisos);
   - exige última fila `otorgado` de `customer_consents` (propósito `promociones`); la baja (`revocado`: palabra de baja, 131050) manda;
   - fuera de producción real solo sale a los números de `SEGMENT_SEND_ALLOWLIST`;
   - respeta el tope: plantillas de marketing no fallidas del cliente en 7 días, de **cualquier origen** (envío a segmento o aviso). No cuenta por pack;
   - sale **siempre como plantilla** `MARKETING` aprobada, con la ventana abierta o cerrada, sin pasar por los canales de texto (`avisos_por_canal`) ni por Twilio (todavía no);
   - sin consentimiento, fuera de la lista de test o pasado el tope **no sale ni deja un `failed`**: no es un fallo del negocio y uno por coincidencia llenaría la Bandeja de fallos de clientes que nunca aceptaron nada. Queda un log y el `NoticeResult`.
4. **Sin tablas ni migración.** El tope cuenta `messages` salientes con plantilla de categoría `MARKETING`.

## Cómo lo usa HU-INMO-22
El pack declara `AvisoDeclarado(..., categoria="marketing", tope_semanal="alertas_max_por_semana")` y emite el evento por el outbox. El pack no guarda consentimiento ni cuenta envíos: el core decide. El dueño marca el consentimiento en la ficha (ADR-0150).

## Lo que NO entra (queda en HU-CHAN-03)
Campañas programadas, segmentos guardados, límite por minuto configurable (hoy los lotes de ADR-0150 dan ~50/min) y ventas atribuidas. Dependen de D-SPEC-17-1 y de las ventas del pack comercial; no bloquean a HU-INMO-22.

## Consecuencias
- Un aviso de utilidad se comporta byte a byte como antes (`marketing=False`).
- Si el cliente recibió una promoción del dueño hace menos de 7 días, la alerta del pack espera: el tope es compartido a propósito (Meta y la Ley 1581 cuentan por cliente).
- Sin bloqueo por créditos (HU-BILL-06 incompleta en el envío) un negocio sin saldo puede seguir enviando marketing: igual que hoy con ADR-0150.

## Adenda 2026-12-12 — Horario legal de contacto en el core (HU-GTM-02)
El core no imponía horario a los avisos de marketing; cada pack lo calculaba por su lado (`pack-inmobiliario/horario.py`, HU-INMO-22; `pack-subscriptions/horario_legal.py`, cobranza) y un pack no puede importar a otro. Se sube al core.

1. **`core/horario_contacto.py`** (lógica pura + un reloj): lunes a viernes 7:00–19:00 y sábados 8:00–15:00 (el `to` excluido), nunca domingos ni festivos de Colombia (Ley 51 de 1983; mismo cálculo que `horario_legal.py`), en la zona del negocio (`app_settings.timezone`, por defecto `America/Bogota`). Un solo punto de reloj (`ahora_utc`) que los tests reemplazan.
2. **Se aplica a lo que es marketing**: los avisos de pack con `categoria="marketing"` (`send_event_notice(marketing=True)`) y el envío a un segmento (`envios_segmento.procesar_lote`). **No** a los avisos de utilidad (cobros, recordatorios, confirmaciones): su comportamiento no cambia.
3. **Fuera de ventana el mensaje no sale ni falla: se difiere con el outbox.** `send_event_notice` devuelve `fuera_de_horario` (con la apertura en `detalle`) sin escribir un `failed`; `avisos_de_pack.avisar` vuelve a emitir el mismo evento con `entregar_desde` = apertura (`dedupe_key` = `notice_key:horario:<apertura>`, así una entrega repetida no duplica). El lote de un segmento hace lo mismo con su propio lote y el envío queda `confirmado`/`enviando`, sin omitidos. Se eligió el outbox y no un modo de resultado sin reprogramación porque ya persiste, es idempotente y sobrevive a reinicios: un modo que solo informara perdería el aviso. Al abrir, el evento se evalúa de cero (consentimiento, tope y pausas con el estado de ese momento).
4. **Orden**: el horario se mira *después* de los frenos (plan, consentimiento, lista de test, tope): lo que no va a salir nunca no se difiere.
5. **Alcance por confirmar con el abogado (HU-GTM-02).** Las reglas son las de cobranza (Ley 2300 de 2023, art. 3, que la Superfinanciera extiende a la publicidad); su alcance sobre marketing por WhatsApp y sobre mensajes de utilidad no está confirmado. Hasta entonces: marketing sí, utilidad no.
6. **Límites conocidos**: un lote de segmento ya en curso que cruza el cierre termina (~50 mensajes); un envío confirmado fuera de ventana no muestra aún «sale el lunes 7:00» en el panel (sin cambio de API); solo Colombia tiene festivos.
7. **Después de mergear**: los packs retiran sus copias (`horario.py` del inmobiliario y `horario_legal.py` de suscripciones) y dejan de decidir si emiten; el core difiere.
