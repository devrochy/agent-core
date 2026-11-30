## Cobranza: datos de prueba con dirección y ubicación (HU-COB-02, SPEC-56, 2026-11-30)

- `pack_cobranza/ubicaciones_de_prueba.py`: asigna a los clientes de prueba una dirección y unas
  coordenadas ficticias en tres zonas de Bogotá, sin llamar al proveedor de mapas. Los vecinos de la lista
  comparten zona y uno de cada ocho queda con dirección y `sin_ubicar` (caso límite). Es determinista, no
  pisa lo que el cliente ya trae y lo asigna el servidor, no el modelo.
- Lo usan los datos de prueba del agente (`datos_de_prueba.sembrar`, el respaldo del LLM y `escenarios.py`) y
  el seed del preset (`seed_data`). La importación de clientes reales no lo usa.
- `seed.py`: un cliente con `geo_estado: sin_ubicar` queda con ese estado y `geo_motivo=dato_de_prueba`.
- Los clientes ya sembrados no se actualizan: para ver la ruta en un negocio de prueba hay que regenerar el lote.
