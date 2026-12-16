## El agente de Ventas sabe con qué cobra aunque no haya selección (2026-12-16)

- La referencia `formas_de_pago` del turno (solo ids y si/no, nunca cuentas) ahora sale siempre, con los tipos de pago activos y completos del negocio: los mismos con los que `crear_pedido` y las conversaciones guiadas validan. Antes solo salía si el dueño había guardado una selección. Se lee en vivo, no se congela con la release.
- Se retiran `metodos_configurados` y `metodos_desde_tipos`, que ya no usa nadie.
- Cambia el prompt de los agentes de Ventas sin selección: grabaciones del gate de evals regrabadas.
