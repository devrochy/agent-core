## Tests: la migración de referidos ya no rompe el downgrade de otro archivo (2026-11-28)

- Solo tests. `test_referrals_migracion` borra al terminar los referidos `otorgado` que siembra, y
  `test_la_migracion_0096_sube_y_baja` limpia los que haya dejado otro archivo: con xdist, el `downgrade` de 0164 se
  negaba a bajar y el job `integracion` fallaba de forma intermitente.
