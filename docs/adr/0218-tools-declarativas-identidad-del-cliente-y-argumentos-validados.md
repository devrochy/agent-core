# ADR-0218 — Tools declarativas: identidad del cliente verificada y argumentos validados

- **Estado:** propuesto
- **Fecha:** 2026-12-01

## Contexto

Una tool declarativa (ADR-0052) llama a la API del negocio con la credencial del negocio y los
argumentos que arma el LLM a partir de lo que escribió el cliente. La revisión de seguridad del
2026-12-01 encontró, leyendo el código, cuatro huecos:

1. Nada ata los argumentos a quién escribe: `ToolContext` lleva `customer_id`, pero el handler solo
   interpolaba `arguments`. Un cliente podía pedir el pedido de otro (diputado confundido).
2. Un `{arg}` ausente se interpolaba como cadena vacía (`/orders/{id}` → `/orders/`) y `..` no se codifica.
3. `sensible=True` de las declarativas no activaba la confirmación (el loop solo consultaba `mcp_host`).
4. Los `parameters` solo se mostraban al LLM; nadie los hacía cumplir (lo dice el docstring de
   `core/kernel/opciones/esquema.py`).

## Decisión

Las tools declarativas aceptan placeholders `{ctx.<clave>}` que resuelve el core desde la identidad
verificada del canal, y hacen cumplir su esquema antes de llamar.

- **`{ctx.customer_phone|customer_id|customer_external_id|conversation_id}`** salen de
  `ToolContext.identidad_cliente`, nunca de `arguments`. Sin valor, la tool no llama a nadie.
  Una clave desconocida descarta la tool al guardarla. Es opt-in.
- **`customer_phone` y `customer_external_id` existen solo en WhatsApp y Telegram**, donde el proveedor
  verifica al cliente (mismo criterio que `pack_cobranza.enlazar.CANALES_VERIFICADOS`). En `web` y `test`
  los declara el visitante (p. ej. el intake de leads rellena `contact_phone` sin verificar): no se
  emiten y la tool que los pida no se ejecuta. En WhatsApp el teléfono sale del `external_id`, no de
  `contact_phone`. `customer_id` y `conversation_id` son ids internos y van siempre.
- Un `{arg}` de la **ruta** debe llegar con valor y no puede ser `.`/`..`; los de la query y el cuerpo
  siguen siendo opcionales.
- `sensible` (todo POST) se lee de las declarativas del spec: confirmación del cliente por defecto.
- Los argumentos se validan contra `parameters` con el validador mínimo de las opciones; un texto de
  más de 2000 caracteres (256 si el esquema tiene algún `pattern`) se rechaza antes de evaluarlos.
- Los `pattern` que pueden congelar el worker (`^(a+)+$`: ~3 s con 26 caracteres, ×4 cada 2) no se
  guardan (`patron_inseguro` en el editor y al guardar la versión) y, si uno quedó guardado antes, la
  tool no se ejecuta (falla cerrado). El error nombra el campo y no repite
  el valor ni el nombre de un campo no declarado.

## Alternativas consideradas

| Opción | Por qué no |
|---|---|
| Que cada API del negocio valide quién pregunta | Es lo correcto, pero no depende de nosotros y el core no puede garantizarlo |
| Inyectar `customer_id` automáticamente en toda URL | Cambia las tools existentes sin que el dueño lo pida y la API no conoce nuestro id |
| Validar los argumentos de todas las tools (packs incluidos) | Mucho más alcance de regresión; los handlers de los packs ya se defienden. Queda como paso aparte |
| Añadir `jsonschema` como dependencia | Ya hay un validador puro que cubre el subconjunto que se usa |
| Evaluar los `pattern` con un timeout (`regex`, `re2` o un proceso aparte) | `re` no se puede interrumpir y una dependencia nueva es más alcance; queda como paso si la heurística no basta |

## Consecuencias

**Positivas:** el dueño puede atar una consulta al cliente que escribe sin código; un argumento
inválido o ausente no llega a la API; escribir exige confirmación sin depender de una casilla.

**Negativas / lo que aceptamos pagar:** una tool con `{ctx.customer_phone}` no funciona para clientes del
chat web (falla cerrado). Un `pattern` con repeticiones anidadas se rechaza al guardar la versión (el
detector es conservador: también descarta alternativas dentro de un bucle y referencias hacia atrás, y
`enum` cubre esos casos). Es una heurística sobre el árbol de `re` (API privada `re._parser`, fijada por
tests), no una prueba de seguridad: un patrón raro que la esquive seguiría pudiendo frenar el worker. El
cierre es opt-in: una tool que solo usa `{order_id}` sigue
dependiendo de que la API del negocio valide el par cliente-pedido. Un `parameters` mal declarado ahora
rechaza llamadas que antes pasaban. Los POST declarativos existentes empiezan a pedir confirmación.

**Qué haría que revisáramos esto:** que más de un negocio de producción siga con tools declarativas
sin `{ctx.…}` sobre datos por cliente (entonces habría que exigirlo en el guardado), que el rechazo
por esquema supere un 2 % de las llamadas declarativas (entonces hace falta coerción de tipos), o que el
detector de patrones rechace patrones legítimos con frecuencia (entonces, un motor con timeout).

## Impacto en el código

`core/mcp/declarative.py` (placeholders, validación, ruta), `core/mcp/types.py` y `core/mcp/host.py`
(`ToolContext.identidad_cliente`), `core/orchestrator/loop.py` (identidad y confirmación). El contrato
`@agentcore/contracts` no cambia (su `ToolContext` es un Protocol). Tests:
`tests/test_declarativas_hallazgos_seguridad.py`.
