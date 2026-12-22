# ADR-0233 — Avisos de pack hacia la conexión restringida de un agente

- **Estado:** propuesto (HU-PERS-07, SPEC-61)
- **Fecha:** 2026-12-21
- **Usa:** ADR-0157 (avisos declarados por los packs), ADR-0227 §4 (recordatorios), ADR-0228 (acceso restringido), ADR-0178 (avisos por canal). **Enmienda:** ADR-0157 §1 (el aviso declarado gana un destino, y «solo por WhatsApp» vale para el destino por defecto).

## Contexto
El recordatorio de un pago propio debe llegar a la persona por donde habla con su asistente. El aviso de ADR-0157 sale por la conversación de WhatsApp más reciente del cliente, sin mirar la conexión ni el agente, y nunca por QR ni Telegram (un cobro de un pack saldría fuera del horario legal por QR).

## Decisión
1. `AvisoDeclarado.destino`: `whatsapp` (por defecto, sin cambios) o `conexion_restringida_del_agente`. Solo entra al manifiesto cuando no es el valor por defecto (no cambian los hashes de otros packs). El segundo exige `agent_id: UUID` en el esquema y categoría `utilidad`.
2. El core resuelve el destino (`core/gateway/destino_restringido.py`) y **falla cerrado**: la conversación más reciente del cliente (WhatsApp o Telegram) en una conexión viva, `acceso = restringido`, cuya release activa o canary lleva ese agente; el agente sin pausa; el contacto todavía autorizado. Nunca cae a `_whatsapp_conversation_for`.
3. Sin destino no se envía: fila `aviso_sin_destino` en `audit_log` con el motivo.
4. En QR y Telegram el aviso sale como texto (el del negocio o el del pack) aunque `avisos_por_canal` esté apagada: lo pidió la propia persona por ese canal. En QR siguen la política anti-baneo y el tope (`waweb_bloqueo`). En Meta y Twilio no cambia nada: ventana abierta texto, cerrada plantilla aprobada o `sin_plantilla`.
5. **Sin freno por plan** (decisión del dueño): avisar es la función del agente, que ya cuenta en el cupo (ADR-0227 §7); la plantilla consume créditos como cualquier otra.

## Consecuencias
- El pack guarda la hora y el instante del último aviso; la ocurrencia se emite una vez por el outbox.
- A las 8:00 la ventana de 24 h suele estar cerrada: en Meta y Twilio cada negocio necesita su plantilla aprobada, y el QR viene en «solo respuesta». Con la configuración por defecto, el aviso llega de forma fiable solo por Telegram.
- La autorización se comprueba al encolar, no al entregar (como todo saliente): un contacto revocado con el aviso ya en cola lo recibe.
- Los contactos autorizados de un mismo asistente comparten recordatorios (ADR-0227): otro puede cambiar o cancelar el aviso que recibe quien lo creó.
