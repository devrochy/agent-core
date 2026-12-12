## Horario legal de contacto del marketing, en el core (2026-12-12)

- HU-GTM-02 (adenda de ADR-0229). `core/horario_contacto.py`: lunes a viernes 7:00–19:00, sábados 8:00–15:00, nunca domingos ni festivos de Colombia (Ley 51 de 1983), en la zona del negocio (`app_settings.timezone`, por defecto `America/Bogota`). Una sola implementación para los avisos de pack de categoría `marketing` y el envío a un segmento (HU-CRM-06).
- Fuera de ventana el mensaje no sale ni falla: se difiere hasta la siguiente apertura volviendo a emitirlo al outbox con `entregar_desde` (`send_event_notice` devuelve `fuera_de_horario`; sin `failed`). Al abrir se evalúan de nuevo consentimiento, tope y pausas. Un lote de segmento fuera de ventana queda `confirmado`/`enviando`, sin omitidos.
- Los avisos de utilidad no cambian. Alcance legal sobre marketing por confirmar con el abogado (HU-GTM-02). Sin migración ni cambio de API.
- Seguimiento: retirar `horario.py` del pack inmobiliario y `horario_legal.py` de pack-subscriptions.
