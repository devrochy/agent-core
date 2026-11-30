## Cobranza: borrar o editar pagos, abonos y cuotas ya no descuadra el saldo ni la caja (HU-COB-09, SPEC-56, 2026-11-30)

- `pack_cobranza/movimientos.py` concentra las reglas del dinero de un préstamo y lo usan el panel y la API del gestor. Antes borrar un abono, un pago o una cuota solo marcaba `deleted_at`: el saldo del préstamo y la caja quedaban como si siguieran.
- **Borrar un pago o un abono** devuelve su valor al saldo, lo resta de la caja y, si saldaba una cuota sin otros pagos, la deja `pendiente` (o `atrasada` si ya venció).
- **Editar o borrar una cuota** mueve el saldo por lo que la cuota aporta (su valor mientras no esté `pagada`); no mueve la caja.
- **Un pago o abono mayor al saldo se rechaza** (`exceeds_balance`, 400) en el panel y en el registro en línea del gestor, con tolerancia por redondeo de cuotas. El registro offline sigue aceptándolo: el dinero ya se cobró.
- **Estatus del préstamo:** pasa a `liquidado` cuando el saldo llega a cero (o queda solo el redondeo sin cuotas por pagar) y vuelve a `vigente` si el saldo sube. Antes nada lo ponía en `liquidado`.
- Sin migración. Pruebas: `test_pack_cobranza_reversion_dinero.py`.
