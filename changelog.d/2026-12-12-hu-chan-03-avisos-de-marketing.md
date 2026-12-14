## Avisos de marketing de los packs: consentimiento, plantilla y tope en el core (2026-12-12)

- HU-CHAN-03 (SPEC-17, ADR-0229), mínimo que destraba HU-INMO-22/39/41. Un aviso declarado por un pack puede ser `categoria="marketing"` (con `tope_semanal` opcional): sale solo si el cliente tiene consentimiento `promociones` vigente (una sola fuente, `customer_consents`), el plan incluye campañas completas y no pasó el tope de plantillas de marketing por cliente en 7 días (cuenta también los envíos a segmento); siempre como plantilla `MARKETING` aprobada, nunca texto libre aunque la ventana esté abierta.
- Sin consentimiento, fuera de la lista de test o pasado el tope no sale ni deja un mensaje `failed`. Los avisos de utilidad no cambian (ni su hash de manifiesto).
- Nuevo `core/marketing.py` con las reglas que estaban en `core/admin/envios_segmento.py` (que las importa de vuelta). Sin migración, sin tablas.
- Pendiente de HU-CHAN-03: campañas programadas, segmentos guardados, límite por minuto configurable y ventas atribuidas (D-SPEC-17-1 sigue pendiente). HU-BILL-06: el envío no bloquea por créditos (hueco documentado en el ADR).
