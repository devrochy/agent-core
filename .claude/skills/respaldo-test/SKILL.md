---
name: respaldo-test
description: >
  Respalda la base de TEST (`agent_core`) antes de una operación que puede dañarla, con nombre
  estándar y validación, y comprueba que el respaldo se restaura de verdad. También lista, verifica
  y propone qué borrar (retención). Úsala antes de desplegar migraciones, `migrar-a-v3`, purgas,
  republicar agentes, sembrar o importar datos, o cuando digan «haz un respaldo de test», «¿hay
  respaldo?» o «restaura test». Producción no: ese respaldo lo corre el dueño (`desplegar-produccion`).
argument-hint: "crear <motivo> | listar | verificar <archivo> | retener [días]"
---

# Respaldo de test

`R=.claude/skills/respaldo-test/scripts/respaldo.sh`. Los respaldos viven en
`~/Proyectos/solvershub/respaldos-test/` (la base de test es `agent_core`, contenedor
`48h2r2laml64eyrggfg6eqld`). **Los datos de test son de prueba** (se pueden borrar si chocan con una
migración), pero se respalda antes de tocarlos: es barato (~10 MB, segundos) y más de una vez salvó
horas (precheck de SUB-0013, purgas, republicaciones).

## Cuándo respaldar (sí o sí)

| Operación | Respaldo |
| --- | --- |
| Desplegar a test con **migraciones nuevas** (`desplegar-test-agent-core` paso 2) | `crear antes-<migración>` |
| Migración que borra o transforma datos (SUB-0013, 0010 de suscripciones) | `crear antes-<migración>` + **precheck** |
| `agent-core db migrar-a-v3`, republicar agentes o releases, `agent-core qa importar` | `crear antes-<operación>` |
| Purga de un negocio (`tenant purge`) o limpieza de datos de QA | `crear antes-purga-<slug>` |
| Cambios en los artefactos de tenants (`/app/tenants`: voz, docs, playbooks en disco) | `crear antes-<tema> --tenants` |
| Sembrar datos demo (`seed_demo_login.py`) en un entorno con datos que importan | `crear antes-seed` |

Solo lectura de la base (consultas, `SELECT`) no necesita respaldo.

## Crear

```bash
$R crear antes-0170                 # solo la base
$R crear antes-voz-aurora --tenants # base + artefactos de tenants (tgz)
```

- Nombre: `test-AAAAMMDD-HHMM-<migración>-<motivo>.dump` (la migración sale de `alembic_version`).
  El motivo se normaliza a minúsculas sin espacios. Para que `retener` nunca lo proponga para
  borrado, incluye `conservar` en el motivo (p. ej. `conservar-base-demo-aurora`).
- El script **valida al terminar**: archivo no vacío, `pg_restore -l` legible y con tablas con datos.
  Escribe a un `.tmp` y solo lo renombra si todo salió bien; un respaldo a medias nunca queda con
  nombre de bueno. Permisos `600`.
- Comprueba espacio libre antes de empezar (el disco raíz anda al 88–90 %).
- Es una **lectura** de la base de test; pedir el OK del dueño si el contexto lo exige (regla de la
  casa para tocar datos de test), y anotar el archivo en el reporte del despliegue.

## Verificar (un respaldo sin probar no es un respaldo)

```bash
$R verificar test-20261201-1539-0167-antes-0170.dump
```

Restaura en una base temporal `respaldo_verif_<pid>` **dentro del mismo Postgres de test** (no toca
`agent_core`; la borra al terminar) y compara: tablas, migración, número de negocios y errores de
`pg_restore`. `RESULTADO: OK` o `REVISAR` (exit 2). Un archivo truncado o corrupto falla antes, en la
lectura del índice (exit 1). Verificar al menos el respaldo previo a cualquier operación riesgosa o
irreversible; para el rutinario basta con la validación de `crear`.

## Listar y retención

```bash
$R listar                # nombre, tamaño, edad, migración
$R retener 30            # SIMULACRO: qué se puede borrar (más de 30 días)
$R retener 30 --aplicar  # borra lo listado — solo con OK del usuario
```

Reglas: nunca propone los 5 más recientes ni los que llevan `conservar`. Un respaldo previo a una
migración que **aún no está en producción** se conserva hasta que esa migración llegue a producción y
pase sus 24 h de observación. Borrar respaldos es irreversible: mostrar la lista al usuario y esperar
su OK antes de `--aplicar`.

## Restaurar (lo único destructivo: con permiso explícito, siempre)

Restaurar **sobre** `agent_core` reemplaza los datos actuales. Este procedimiento **no se ha ejecutado
desde la skill** (solo se prueba en la base temporal con `verificar`); seguirlo con el dueño presente:

1. Elegir el archivo y correr `$R verificar <archivo>` primero. Si no da OK, parar.
2. Respaldar el estado actual (`$R crear antes-restaurar-<motivo>`): la restauración también se
   revierte con un respaldo.
3. Parar los consumidores para que nadie escriba durante la restauración: API, worker, beat y conector
   de test (`docker stop` sobre cada contenedor; ver `coolify-diagnostico` para los alias y UUID).
   Coolify puede reiniciarlos: vigilar con `coolify.sh estado`.
4. Restaurar: `docker exec -i 48h2r2laml64eyrggfg6eqld pg_restore -U postgres -d agent_core
   --clean --if-exists --no-owner < <archivo>` y revisar los errores (los de «does not exist» al
   limpiar son normales).
5. Levantar API, worker, beat y conector, y correr `coolify.sh verificar-test` (migración, RLS sin
   FORCE, healthz). Si la migración del respaldo es anterior al código desplegado, la API migrará al
   arrancar: es lo esperado.
6. Artefactos de tenants (si se respaldaron con `--tenants`): `docker exec -i <api> tar xzf - -C
   /app/tenants < <archivo>-tenants.tgz` **sobrescribe** archivos; hacerlo solo si el cambio fue en disco.

Para una restauración **parcial** (un negocio, una tabla) no restaurar sobre test: restaurar en una base
temporal con `pg_restore -d <temporal>`, extraer lo necesario con `psql`/`pg_dump -t` y aplicarlo con
permiso, o regenerar con `agent-core` (los datos de test se pueden reponer).

## Producción

Esta skill **no** respalda producción (`agent_core_prod` en el Postgres `huvhzaxim2notqkcxqa5930a`).
Lo hace el dueño con `pg_dump -Fc` antes de cada release (`desplegar-produccion` § Respaldo). La
carpeta `respaldos/` es de producción y no entra en la retención de esta skill.

## Reporte

Archivo creado (ruta y tamaño), migración con la que se tomó, resultado de la verificación si se hizo,
y espacio en disco. Si el motivo es un despliegue, anotarlo en la memoria `despliegue-test-<fecha>`.
