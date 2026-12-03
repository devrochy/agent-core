## CI: integración con 5 workers y `cliente_esperando` acotado en tests (2026-12-03)

- `integracion` corre con `-n 5` (antes 3) en sus tres variantes; `rapido` queda en 4.
- `avisar_clientes_esperando` acepta `tenant_ids` opcional para acotar la pasada; el beat sigue revisando todos los negocios. Los tests de `test_cliente_esperando.py` lo usan: la base de integración acumula cientos de negocios y cada pasada tardaba hasta 30 s.
