## Cobranza: avisos del ciclo de cobro al propietario y al gestor (HU-COB-10, SPEC-56, 2026-11-30)

- Nuevo cron `pack_cobranza.avisos_de_cobro` (cada hora, con la hora local y el candado del negocio como los otros crons de cobranza; por defecto a las 7). Lee la configuración de cada cartera que antes se guardaba sin que nadie la usara:
  - `dias_anticipacion_notificacion` > 0: avisa cuántas cuotas (y de cuántos clientes y por cuánto) vencen en N días.
  - `aviso_dia_cobro`: avisa lo que vence hoy.
  - `umbral_mora_notificacion` > 0: avisa cuántos clientes tienen al menos ese número de cuotas atrasadas. Con 0 queda apagado (la app original lo trataba como «todos los morosos»).
- Una sola notificación por cartera, tipo y día, para el propietario y para el gestor de la cartera, con la cuenta y el valor; sin nombres ni teléfonos. Repetir el cron no la duplica.
- Solo hay aviso interno. El aviso al cliente por WhatsApp (plantillas y horario legal) queda fuera de esta HU.
- Sin migración. Pruebas: `test_pack_cobranza_avisos_de_cobro.py`.
