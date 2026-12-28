# ADR-0085 — Persistencia de los artefactos de tenant en despliegue

- **Estado:** aceptado
- **Fecha:** 2026-09-30
- **Relacionado:** ADR-0026 (override de playbooks), ADR-0054 (flow por tenant), ADR-0073 (prefijo de ruta)

## Contexto

Cada tenant tiene artefactos en **filesystem** bajo `TENANTS_ROOT` (default `/app/tenants`,
`core/onboarding.py:42-53`):

- `flow.json` — flujo de atención autoritativo del tenant (ADR-0054,
  `core/agents/flow.py:108-113,225-231`).
- `playbooks/*.md` — override de playbooks sobre pack/core (ADR-0026,
  `core/agents/playbooks.py:87-124`).
- `catalog.json`, `docs/`, `evals/` — catálogo sembrable y golden del tenant.

En **Coolify el contenedor no monta volúmenes**: verificado en test, el app
`agent-core-test` (`tr0vp…`) tiene `Mounts = []` y `/app/tenants/solvershub` solo contiene
`docs/` (creado en runtime). Consecuencia: **todo `flow.json`/playbook/catálogo que se cree
o siembre en el despliegue se pierde en el próximo redeploy**. Solo lo que vive en la **BD**
sobrevive (p. ej. `brand_voice` en `AppSettings`; `AgentSpec` en `agent_specs`).

Esto ya rompió el despliegue antes: el `flow.json` del tenant `solvershub` no llega al
contenedor, así que `resolve_flow` cae al flujo del pack y las secciones propias del tenant
no aplican.

## Decisión

Persistir `TENANTS_ROOT` con un **volumen** en el despliegue (Coolify), y dejar la migración
a BD como decisión posterior:

1. **Coolify**: montar un volumen persistente en `TENANTS_ROOT` para **cada** contenedor que
   lee/escribe artefactos de tenant: app (`api`), `worker` y `beat`. En `docker-compose.yml`
   añadir el volumen equivalente.
2. **Arranque**: el entrypoint/onboarding asegura la existencia de `TENANTS_ROOT` y de los
   subdirs por tenant; los seeds y el panel escriben en ese volumen.
3. **Backup**: incluir `TENANTS_ROOT` en el respaldo (hoy vive dentro del contenedor).
4. **Follow-up (REQ)**: evaluar mover `flow` y playbooks **a BD** (versionados) para tener
   una sola fuente de verdad y evitar dependencia de filesystem; se hará con ADR propio si
   se decide.

## Alternativas consideradas

| Opción | Por qué no (ahora) |
|---|---|
| No persistir (estado actual) | Los artefactos se pierden en cada redeploy; rompe flujos por tenant |
| Hornear `tenants/` en la imagen | El repo NO contiene datos de clientes (invariante); multi-tenant en un binario |
| Mover todo a BD ya | Más alcance (cambia loaders de flow/playbooks y su versionado); se difiere |
| Bind-mount del repo host | Atado a la máquina; Coolify remoto no lo tiene |

## Consecuencias

**Positivas:** los artefactos de tenant sobreviven redeploys; `flow`/overrides por tenant
funcionan en test y prod; respaldo posible.

**Negativas / lo que aceptamos pagar:** un volumen que administrar por entorno; sigue
habiendo dos fuentes (BD para spec/brand, filesystem para flow/playbooks); el volumen debe
montarse en app+worker+beat o se desincroniza.

**Qué haría que revisáramos esto:** que se necesite versionar/rollback de flow y playbooks
como el `AgentSpec` → mover a BD (follow-up).

## Impacto en el código / despliegue

- `docker-compose.yml` (volumen `tenants-data` en api/worker/beat).
- `docs/despliegue-coolify.md` (montaje del volumen en Coolify + backup).
- `core/onboarding.py` (asegurar dirs) y `scripts/entrypoint.sh` (mkdir de `TENANTS_ROOT`).

## Enmienda 2026-10-21 — controlador único de almacenamiento

- **Estado:** aceptada
- **Decisión de producto:** D-SPEC-04-2 pasa a ✅ (archivos bajo `TENANTS_ROOT`, no blobs en
  Postgres; S3/R2 como evolución).

### Contexto

El ADR fijó **dónde** viven los artefactos, pero no **cómo** se guardan. Cada feature que
recibe archivos reimplementó validación, límites, ruta segura, nombrado y limpieza:
`core/qa/evidencias.py` (capturas), `packages/pack-knowledge/pack_knowledge/archivos.py`
(documentos) y, próximamente, las imágenes de producto (HU-CRM-05), la media entrante
(HU-MEDIA-02) y los comprobantes. Eso multiplica el riesgo de un MIME mal validado, un path
traversal o una cuota olvidada.

### Decisión

1. **Un solo controlador** `core/almacenamiento` (puerto + backend de filesystem). Todo archivo de
   usuario o de canal pasa por él; ninguna feature escribe archivos por su cuenta.
2. **Perfiles por `kind`** (`producto`, `conocimiento`, `qa`, `media`, `comprobante`): MIME +
   magic bytes + tamaño + extensión + carpeta + si es por negocio o de plataforma + retención.
3. **`key` = ruta relativa a `TENANTS_ROOT`**, con el nombre físico puesto por el servidor y
   chequeo de traversal. Se **mantienen los paths actuales** de QA (`.plataforma/pruebas/`) y
   conocimiento (`<slug>/conocimiento/`) para no mover archivos existentes.
4. **URLs firmadas** con `APP_SECRET_KEY` y vida corta (`/api/v1/files/{token}`): 15 min para
   panel/APK y 60 min para que Meta descargue al enviar. No se exponen rutas internas.
5. **Registro `stored_files`** (tabla de sistema, `tenant_id` nulo = plataforma): metadatos
   para retención, cuota, auditoría y limpieza de huérfanos. **Siguiente paso de HU-ALM-01**
   (con su migración): hoy el controlador es stateless y el `Content-Type` sale de la extensión.
6. **Evolución S3/R2** detrás del mismo puerto; el filesystem es el backend por defecto.

### Prerrequisito

El volumen `tenants-data` debe estar **compartido y sano en api, worker y beat**. Hoy el
worker y el beat aparecen vacíos (pendientes del dueño, A.4); con un controlador único, un
archivo escrito por el worker que el api no ve es un fallo, no una molestia.

### Consecuencias

**Positivas:** una sola validación, un solo firmado, una sola retención; QA, conocimiento,
productos y media comparten contrato; migrar a S3/R2 no toca features.

**Negativas / lo que aceptamos pagar:** un perfil más que mantener; la tabla de sistema con
scoping explícito en vez de RLS (como `tenant_invitations`); el controlador es un punto único
que hay que probar bien (aislamiento, traversal, MIME, tamaño, atómico).

### Impacto en el código

- `core/almacenamiento/` (`perfiles.py`, `firmas.py`, `__init__.py`), `core/api/routers/files.py`.
- (siguiente paso) `core/db/models.py` (`StoredFile`) y su migración, cuando el número de
  migración quede libre.
- `pack_commerce` (HU-CRM-05), `core/qa/evidencias.py` y `pack_knowledge/archivos.py` (refactor
  con los mismos paths).

## Adenda 2026-10-25 — las keys son relativas y limpias, y los llamadores acotan por carpeta

Una auditoría halló que `pack_commerce` validaba la `image_key` solo por prefijo de texto
(`<slug>/productos/`), de modo que `<slug>/productos/../../<otro>/…` llegaba al archivo de otro
negocio (URL firmada y borrado). Reglas desde ahora:

- `abrir`/`borrar` descartan toda key con segmentos vacíos, `.` o `..`, barras invertidas, NUL o ruta
  absoluta (`key_limpia`), además de lo que ya escapaba de `TENANTS_ROOT`.
- Quien recibe una key del exterior (API, base) la acota con `dentro_de=carpeta_de(kind, slug)`: la ruta
  resuelta, enlaces simbólicos incluidos, tiene que quedar dentro de la carpeta de ese negocio. Un prefijo
  de texto no es una validación.
- `borrar` solo borra archivos y nunca carpetas; una key hostil ya guardada en la base no se sirve ni se
  borra (no se migran datos: se detectan con una consulta).

## Adenda 2026-12-02 — perfil `factura` y URLs de hasta 24 horas (ADR-0221 §15, HU-FAC-02)

- Perfil nuevo **`factura`** (`core/almacenamiento/perfiles.py`): PDF y XML (firma `%PDF-` y XML bien formado, sin DTD ni
  entidades), hasta 5 MB, por negocio, carpeta `<slug>/facturas/`, `retencion_dias=None` y nombre físico aleatorio que no
  lleva número ni nombre del cliente. La retención legal de una factura es política escrita, no un mecanismo: nadie
  aplica `retencion_dias` hoy.
- Las URLs firmadas de este perfil pueden vivir **hasta 24 horas** (`firmas.firmar` ya acepta un TTL libre), frente a los
  15 o 60 minutos del resto: el cliente abre el enlace de su factura horas después del mensaje. Cada reenvío genera un
  enlace nuevo; el token no se puede revocar (queda documentado en ADR-0221 §15).

## Adenda 2026-12-22 — perfil `marca` (ADR-0235, HU-TDA-03)

- Perfil nuevo **`marca`**: el logo de la tienda. PNG, JPEG o WebP, hasta 2 MB, por negocio, carpeta `<slug>/marca/`.
- Es la primera carpeta que se publica sin firma, por la ruta de la tienda. Por eso guarda **solo logos**: el manual de
  marca (HU-TDA-16) tendrá otro perfil y otra carpeta.
- El nombre físico es el SHA-256 de la imagen sin metadatos, recortado. Un logo no se borra al reemplazarlo, porque una
  versión publicada de la tienda puede volver a usarlo; hay un tope de 50 por negocio y se van con la purga.

## Adenda 2026-12-23 — versiones livianas de las fotos de producto (HU-CRM-30)

- **Estado:** aceptada por el dueño el 2026-12-23.
- **Decisiones de producto:** D-SPEC-33-10 (Pillow al subir) y D-SPEC-33-11 (dirección que cambia una vez al día), del
  2026-12-23.
- **Enmienda** el punto 4 de la enmienda del 2026-10-21 (vigencias de 15 y 60 minutos), solo para estas versiones.

### Contexto

El panel y la APK descargan la foto original para dibujarla a unos 40 px. Medido en el panel de test el 2026-12-23, con
10 productos: 9 fotos y 2,4 MB en cada visita a Productos, el 99 % de lo transferido, y ninguna sale de la caché. La
causa es doble: la URL firmada lleva la hora de vencimiento, así que cambia en cada consulta, y `GET /api/v1/files`
responde `max-age=300`.

### Decisión

1. **Dos versiones por foto**, en WebP: 320 px de lado mayor (listas) y 1080 px (vitrina y ficha). No se amplía una foto
   más pequeña. De un GIF o un WebP animado, la única versión WebP es la de 320 px, con su primer cuadro. Que un perfil
   genere versiones es un dato de `Perfil`; hoy solo lo activa `producto`.
2. **Copia JPEG para los canales**, de hasta 1080 px y con fondo blanco si había transparencia, solo si la original no es
   JPEG ni PNG. Meta documenta solo esos dos formatos para imágenes. Antes de programarla se confirma con un envío real.
   *Nota 2026-12-27:* Meta ya documenta también WebP fijo, que convierte a JPEG, y rechaza los animados y los de más de
   4096 px. Twilio lo documenta solo para stickers. El dueño decidió programar la copia sin esperar el envío real, que se
   hace en test.
3. **Las crea Pillow al subir la foto**, en el proceso de la API: en un hilo, de a una, y con espera máxima por el turno
   (el patrón de `core/gateway/chat_web_audio.py`). Esperar no ocupa un hilo. Sin turno a tiempo, la foto se guarda sin
   versiones y se registra. Pillow ya llega a la imagen por `neonize`; pasa a ser dependencia directa, con versión
   mínima.
4. **El nombre sale de la key de la original**, en su misma carpeta: `<original>.v320.webp`, `<original>.v1080.webp` y
   `<original>.canal.jpg`. No hay tabla ni migración. El sufijo es reservado: `key_foto_valida` lo rechaza como
   `image_key`.
5. **Borrado.** Al reemplazar o quitar una foto, el pack borra la original solo si ningún otro producto del negocio, vivo
   o archivado, usa esa `image_key`. Al borrar la original, el controlador borra después sus
   versiones. El core no consulta productos.
6. **URL que cambia una vez al día**, solo para las versiones de 320 y 1080 px: se firma con un vencimiento absoluto, el
   final del día siguiente en UTC. Es la misma durante el día UTC (cambia a las 7 p. m. en Colombia) y vale entre 24 y 48
   horas. Se sirve con `private, max-age=86400`. La vigencia se decide al firmar y la caché al servir, ambas por el
   sufijo y la carpeta de la key firmada, nunca por un dato de la petición.
7. **Lo demás no cambia:** las originales, la copia para canales, las facturas y los otros perfiles conservan su vigencia
   y su caché.

### Seguridad

- **Firmar es la frontera:** quien tiene un token válido obtiene el archivo. Por eso una foto o una versión solo se firma
  si `key_foto_valida(key, slug)` acepta la original para el negocio actual y `abrir(…, dentro_de=carpeta_de("producto",
  slug))` la encuentra. `url_foto` exige el slug.
- Se abren solo JPEG, PNG, WebP y GIF. Una imagen que no se puede leer o que pasa de 50 megapíxeles se rechaza al subir,
  aunque no haya turno para crear versiones. El tamaño se revisa antes de descomprimirla.
- Las versiones salen sin metadatos (ubicación, cámara, autor) y con la orientación ya aplicada.
- `files.py` declara el tipo con una tabla propia, como la tienda.

### Fallos, concurrencia y fotos anteriores

- Si falta una versión, el servidor entrega en ese campo la misma URL que `image_url`. Que falle una versión no rechaza
  la subida: se registra.
- Cada versión se escribe con un temporal propio y `replace`. Quien la crea comprueba después que la original siga ahí
  y, si no, borra lo que escribió.
- Un comando de relleno recorre `<slug>/productos/` con el controlador, sin consultar tablas del pack, y crea lo que
  falta. Tiene modo de prueba, se puede repetir, no corre al arrancar y nunca crea la carpeta de un negocio. Una foto que
  no se puede procesar se registra y se sigue mostrando como hoy.

### Alternativas consideradas

| Opción | Por qué no |
|---|---|
| `ffmpeg`, que ya está en la imagen | Un proceso por foto, y más código para la orientación y los límites |
| Reducir en cada petición | Gasta CPU en cada visita y no aguanta bien una ráfaga |
| Crearlas en Celery | Depende de que el worker comparta el volumen, y la foto se vería pesada hasta que termine |
| Ruta que exige la sesión del panel | Obliga a resolver aparte el acceso de la APK |
| Dirección pública y fija | Deja ver fotos de productos sin publicar |
| Guardar las versiones en una tabla | El nombre ya las identifica; la tabla solo agregaría una migración |

### Consecuencias

**Positivas:** las 10 fotos medidas pasan de 2,9 MB a cerca de 0,1 MB en la lista, y no se descargan otra vez durante el
día. La galería y la tienda pueden usar las mismas versiones.

**Negativas / lo que aceptamos pagar:**

- Quien copie la URL de una versión puede verla hasta 48 horas y no se puede anular, aunque el producto se despublique.
  Borrar el archivo sí la corta, pero el navegador que ya la descargó puede conservarla un día.
- La carpeta de fotos y su respaldo crecen cerca de un 20 % (560 KB por cada 2,9 MB en la muestra), sin contar la copia
  JPEG.
- Una foto de 50 megapíxeles ocupa entre 150 y 200 MB de memoria mientras se procesa; por eso van de a una.
- Pillow procesa archivos ajenos: hay que mantenerlo al día.

**Qué haría que revisáramos esto:** publicar fotos sensibles con este perfil, o mover los archivos a S3/R2, que tiene su
propia firma y su propia caché.

### Impacto en el código

- `pyproject.toml` y el CI (Pillow); `core/almacenamiento/` (`perfiles.py`, versiones, firma con vencimiento absoluto y
  borrado); `core/api/routers/files.py` (tipo y caché); `core/qa/importar_fotos.py` (misma puerta de subida).
- `pack_commerce`: `fotos.py`, `admin_api.py` (campos nuevos y opcionales; `image_url` e `image_key` conservan su
  significado), `skills.py` (copia para el canal) y `sync.py` (conserva `imagenUrl`).
- Un comando de relleno en `cli/`, que no importa el pack.
- Fuera de esta adenda: fotos de inmuebles, la tienda y la galería de varias fotos.
