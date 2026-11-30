## Cobranza: recorrido de dos gestores en pruebas de integración (HU-COB-07, SPEC-56, 2026-11-30)

- `test_pack_cobranza_dos_gestores_e2e.py`: dos gestores del mismo negocio, cada uno con su cartera. Cada uno ve solo la suya (listado, apertura por id y cobro ajeno dan 403/404), un pago en zona y otro fuera de zona se registran sin bloquear el cobro, el dueño ve el check-in fuera de zona de la cartera correcta y la notificación sin coordenadas, y la ruta de cada gestor solo trae sus clientes. Sin cambios de código de producto.
