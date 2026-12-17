## Los superpoderes de pago los activa el servidor (2026-12-17)

- `pago_en_linea` y `comprobar_transferencia` quedan activos si el agente ofrece ese tipo de pago (ADR-0220) y se quitan si ya no lo ofrece; `tomar_pedido` queda siempre activo en Ventas. Se corrigen en el borrador al publicar (`core/agents/procedimientos_de_pago.py`, `derivar_superpoderes_de_pago` en el editor). El pack declara los ids (`procedimientos_por_tipo_de_pago`, `procedimientos_siempre_activos`, pack_commerce 4.13.0). Fase 3 de «Lo que sabe»; la migración de los agentes existentes y el panel van en PR aparte.
