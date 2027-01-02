Fixtures congeladas del procedimiento `contratar_plan` que tenía `pack_commerce` antes de SPEC-43 (PR-4).
Sirven como forma de ejemplo para las pruebas del motor, los rótulos y la confirmación de datos; sus acciones
(`informar_plan`, `cotizar_plan`...) ya no existen, por eso viven aparte de `tests/fixtures/procedures/`, que el CI
valida con `agent-core procedures lint`.

`tomar_pedido_1_4_0.json` es `tomar_pedido` como lo publicaba `pack_commerce` 4.24: pedía confirmar la dirección aparte,
antes del resumen. Los agentes publicados con esa versión la siguen usando hasta que se republican, así que las pruebas
de ese recorrido corren contra esta copia. Se puede borrar cuando ninguna release vigente la lleve.
