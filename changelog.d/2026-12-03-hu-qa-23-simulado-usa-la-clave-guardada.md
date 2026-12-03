## Fix — el simulado de facturación usa la clave guardada del negocio (HU-QA-23)

La emisión con el proveedor simulado usaba una credencial fija y no la clave que el negocio guarda en Facturación › Configuración,
así que `rechazo` y `caido` solo cambiaban el resultado de «Probar conexión». Ahora la emisión usa la clave guardada: `rechazo`
deja el comprobante «Rechazada» y `caido` lo deja «Emitiendo» con reintentos hasta «Requiere revisión», sin gastar número.
Sin clave guardada o con otro proveedor sigue la credencial fija. `pack_invoicing` 0.6.2.
