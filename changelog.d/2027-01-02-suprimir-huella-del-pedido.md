## Borrar los datos de una persona también quita la huella de sus pedidos (2027-01-02)

- La supresión de Comercio (ADR-0164) dejaba en cada pedido `custom.huella`, un SHA-256 sin sal del contenido con los datos
  de quien compró. Ahora se borra, en los pedidos de la tienda y en los del mostrador. Si alguien repite después esa compra
  con la misma clave de idempotencia, responde 409 en vez de devolver el pedido.
- Los pedidos de personas ya suprimidas se limpian al repetir la supresión.
