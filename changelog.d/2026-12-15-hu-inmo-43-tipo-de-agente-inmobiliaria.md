## HU-INMO-43: tipo de agente «Inmobiliaria» (pack_inmobiliario 0.23.0)

- `pack_inmobiliario` pasa a `tipo = "especialidad"` y declara el tipo `inmobiliaria` en `tipo_de_agente.json`:
  habilidad obligatoria `pack_inmobiliario`; opcionales `pack_calendar`, `pack_subscriptions` y `pack_payments`;
  transversales `pack_knowledge` y `pack_voice`; capta leads; playbooks de la vertical y flujo `inventario`, `arriendo`,
  `visitas`. El asistente «Nuevo agente» ya lo ofrece.
- Procedimiento por defecto `pack_inmobiliario.atender_consulta` 1.0.0, solo de conversación (sin acciones): el modelo
  exige al menos un procedimiento por tipo. HU-INMO-29 lo reemplaza por los procedimientos tipados.
- Registrado en `packages/pack-versions.lock.json` y `packages/catalogo-nombres.lock.json`. Sin cambios en la API ni en
  el esquema de base de datos; los otros cuatro tipos no cambian.
- **Al desplegar:** el tipo aparece en el asistente de creación de todos los negocios.
