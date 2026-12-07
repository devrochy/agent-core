## Tests de Comercio: la precondición de contra entrega se declara en el test (CI)

- `test_pack_commerce_idor_cliente` y `test_pack_commerce_order_confirmation` aseguran contra entrega encendida justo antes de cada test (`asegurar_contra_entrega_vigente`). Con la base compartida entre workers de xdist, otro worker (un test de migración que baja y sube la 0168) dejaba al negocio sin tipos entre el reset y el test, y `integracion` fallaba con «Esa forma de pago no está habilitada» (visto en develop el 2026-12-03 y 2026-12-04 y en el PR #1042). Solo tests: sin cambio de código ni de esquema.
