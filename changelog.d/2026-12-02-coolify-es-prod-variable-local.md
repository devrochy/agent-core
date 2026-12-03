## Fix: `coolify.sh deploy` apuntaba al alias equivocado

- `es_prod` usaba `for a in …` sin declarar `a` como local y pisaba la `a` de `cmd_deploy`: tras la comprobación, `deploy api` apuntaba al último alias de producción (`p-landing`). Lo frenó la guarda de `coolify.environmentName` antes de llegar al `curl`; sin ella habría desplegado producción. Ahora `a` es local.
