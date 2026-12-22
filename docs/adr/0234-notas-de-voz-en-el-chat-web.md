# ADR-0234 — Notas de voz en el chat web

- **Estado:** propuesto
- **Fecha:** 2026-12-22
- **Usa:** ADR-0151 (ingesta de media), ADR-0196 (media por Redis), ADR-0197 (respuesta por voz), ADR-0199 §13 (capacidad `voz`), ADR-0085 (almacenamiento). **Enmienda:** ADR-0197 (el chat web gana la voz, solo como respuesta a un audio).

## Contexto
El chat web solo manejaba texto y botones. El dueño pidió enviar y recibir notas de voz. A diferencia de WhatsApp, quien escribe es anónimo y cada audio cuesta: conversión, transcripción y, si contesta con voz, síntesis.

## Decisión
1. **Entrada:** `POST /api/v1/public/web-chat/{key}/audio` con la grabación como cuerpo; el id del visitante y el token de Turnstile van en encabezados. Mismas barreras que un mensaje (clave, `Origin`, cupo por IP, Turnstile fail-closed) y se encola al mismo stream. Transcripción, costo y respuestas fijas son las de la ingesta común.
2. **Conversión en la ruta:** todo queda en OGG/Opus mono de 60 s como mucho. WebM no declara duración y sin ella no se puede cobrar. El contenedor se reconoce por sus bytes y se le fija a ffmpeg, que solo puede leer archivos locales; dos conversiones a la vez por proceso.
3. **Topes:** 2 MB por grabación, 10 notas cada 10 minutos por visitante y 120 por hora por widget. El de visitante es blando, porque el id lo elige el cliente: el techo real es el del widget. No hay uno por IP propio: la landing reenvía las peticiones desde su servidor. Sin Redis, o sin créditos en el negocio, no se aceptan notas.
4. **Salida:** el tipo `webchat` gana `voz` y una capacidad nueva, `voz_solo_a_audio`: contesta con voz solo si el visitante mandó un audio, aunque el agente esté en «siempre».
5. **Entrega:** `GET …/audio/{message_id}` sirve el archivo a quien tiene el `visitor_id` de esa conversación, nunca con una URL firmada. Responde 202 mientras la voz se crea; si no se pudo crear, 404 con el texto (o sin él, si el mismo turno ya lo mandó escrito).
6. `/config` dice si el negocio puede escuchar (`audio`): sin transcripción configurada el widget no ofrece el micrófono.

## Alternativas descartadas
- **Subir en `POST /messages` con base64:** infla el cuerpo un tercio y obliga a leer el JSON completo antes de poder rechazarlo.
- **Entregar la URL firmada:** vence en una hora y el historial del visitante dura más.
- **Transcribir en el navegador:** no hay soporte parejo y el costo dejaría de medirse.

## Consecuencias
- Backend y landing se despliegan en cualquier orden: sin `audio` en `/config` no hay micrófono, y sin micrófono no hay respuestas en voz.
- Quien cambie de `visitor_id` puede gastar el cupo del widget entero (120 por hora) y dejar a otros sin notas de voz mientras insista (los intentos rechazados también cuentan); el texto sigue. Turnstile lo encarece.
- La grabación se guarda como la de los demás canales, hoy sin retención automática.
