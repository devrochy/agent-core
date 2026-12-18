## Cobranza: datos de prueba en la ciudad del negocio (HU-QA-10, HU-COB-02, 2026-12-17)

- `pack_cobranza/ubicaciones_de_prueba.py`: los clientes de un lote de «Datos de prueba» se ubican en la
  ciudad del negocio y no siempre en Bogotá. Tabla `ZONAS_POR_CIUDAD` con Bogotá, Medellín, Cali,
  Manizales (La Cumbre, Minitas, Alta Suiza, Palermo, La Sultana) y Pereira; centros tomados una vez de
  OpenStreetMap y fijos en el código. Sigue sin llamar al proveedor de mapas, es determinista e idempotente.
- El negocio no tiene un campo «ciudad»: `ciudad_de()` busca una ciudad conocida (sin tildes ni mayúsculas,
  palabra completa) en la descripción del negocio y, si no aparece, en el nombre y la descripción de la
  cartera. Sin ciudad conocida, Bogotá, como antes.
- `ContextoDeNegocio` (core/qa) gana `descripcion` (opcional, `""` por defecto) y `datos_generados.py` lo
  llena con la descripción de Configuración > Identidad. Los escenarios y el seed del preset no la pasan: usan
  el texto de la cartera o Bogotá.
- Los clientes ya sembrados no cambian: hay que regenerar el lote para que tomen la ciudad nueva.
