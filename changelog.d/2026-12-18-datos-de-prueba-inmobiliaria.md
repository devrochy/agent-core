## «Datos para probar» cubre al agente Inmobiliaria (2026-12-18)

- El pack inmobiliario declara la forma de datos de prueba `inmuebles` (habilidad `pack_inmobiliario`, prioridad 5: gana sobre la agenda de un agente inmobiliario que también la tiene). El LLM genera de 4 a 12 inmuebles en venta y arriendo (tipo del vocabulario del pack, precio acorde a la operación, sin dirección exacta) y se valida con el esquema; si el proveedor falla o la salida no valida, se siembran 6 inmuebles de respaldo (`origen = 'plantilla'`).
- La siembra pasa por el servicio de inventario y deja los inmuebles `publicado`, con código `PRB-<lote>-NN`, sin coordenadas ni zona. Cada registro es de `kind = 'inmueble'`; «Lo cargado» los muestra con operación, precio y barrio.
- Regenerar o borrar retira solo el lote anterior (borrado lógico). Un inmueble del lote con visitas o contratos vivos se queda; lo que el negocio creó a mano no se toca.
- Personal no tiene forma propia: sus recordatorios dependen del agente y del cliente que escribe, que la siembra no recibe. Con la habilidad de agenda sigue generando la agenda de prueba.
- Playbook `datos_de_prueba`: regla 9 para inmuebles.
