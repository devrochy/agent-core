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
