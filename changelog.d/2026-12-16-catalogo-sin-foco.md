## El catálogo se consulta sin una tarea en foco

- `consultar_inventario` (solo lectura) pasa a `always_available` (pack_commerce 4.12.0). Sin una tarea en foco el motor solo ofrece esas tools, así que un cliente nuevo que preguntaba «quiero conocer los precios» recibía «no tengo disponible la herramienta de inventario» hasta iniciar un pedido. Las acciones que comprometen algo (cotizar, pedir, pagar) siguen yendo solo por el procedimiento. Reproducido con el motor real sobre la release de un negocio.
