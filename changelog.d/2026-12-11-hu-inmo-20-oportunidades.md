## InmoAgent: oportunidades, asesores y leads (2026-12-11)

- HU-INMO-20. Pipeline comercial del pack inmobiliario: tablas `pack_inmobiliario_oportunidades` y `pack_inmobiliario_oportunidad_eventos` (append-only), migración `0006`, RLS forzada y trigger de anonimización.
- Asignación automática por zona o por rotación (`FOR UPDATE … SKIP LOCKED`); etapas `nuevo → contactado → visita → oferta → separado → cerrado` con historia; `registrar_visita` para la visita confirmada (la usa HU-INMO-21).
- El relevo al asesor (HU-INMO-07) prefiere al asesor de la oportunidad abierta del cliente.
- Contribución a leads globales (`inmo_etapa`, `inmo_asesor`, `inmo_interes`, ADR-0056) y API `/api/v1/pack/inmobiliario/oportunidades` para el tablero (sección `pack_inmobiliario:oportunidades`).
- La supresión del titular vacía el detalle de la historia. Adenda a ADR-0156 §7.
