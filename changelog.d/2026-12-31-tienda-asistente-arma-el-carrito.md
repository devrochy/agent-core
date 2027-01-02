## El asistente de la tienda arma el carrito (2026-12-31)

- En el chat de una tienda con carrito, el agente ya no toma pedidos: propone productos en una tarjeta con el botón «Agregar al carrito» y el comprador paga en la página (HU-TDA-12, adenda del ADR-0235). Así una misma compra no acaba en dos pedidos. Consultar, pagar y comprobar un pedido ya hecho siguen igual.
- La charla de la tienda es otra que la del chat web de siempre: la misma persona cuenta como dos clientes. Las charlas abiertas en una tienda empiezan de nuevo.
- Los agentes que ya venden reciben la función sin publicar otra versión. En ese chat no aplican las reglas de venta personalizadas ni las promociones.
- SDK: un pack puede declarar qué cambia en una página propia (`superficies_de_chat`, `origen_de_superficie`, `reglas_de_superficie`) y una herramienta, dónde se ofrece (`solo_en_superficie`) y con qué permiso mayor se concede (`concedida_por`). Los playbooks propios de una página van en `playbooks/superficie/` y no llegan a los demás agentes.
- Chat web: cabecera opcional `X-Chat-Superficie` y campo `origen_pagina` en `/config`. Sin la cabecera, nada cambia.
- Migración `0178`: amplía los tipos de mensaje interactivo con `accion_de_pagina`. Orden de despliegue: backend, landing, tienda.
