"""Tools declarativas por tenant (ADR-0052).

Un agente declara tools HTTP en `AgentSpecV3.declarativeTools` (JSON), sin
escribir Python. El core las convierte a `MCPTool` en runtime y las ejecuta con
`ScopedHttp` (allowlist de dominios; nunca el pool ni `environ`).

Forma de cada entrada:
    {
      "name": "consultar_estado_pedido",
      "description": "...",
      "method": "GET" | "POST",
      "url": "https://api.negocio.com/orders/{order_id}",
      "allowed_domains": ["api.negocio.com"],
      "headers": {"Authorization": {"secret": "token_api"}, "X-Cliente": "abc"},  # opcional
      "parameters": { JSON Schema },                 # opcional
      "body": {"order_id": "{order_id}"},            # opcional (POST)
      "option_safe": true                            # opcional (SPEC-40): apta para una opción directa
    }

Los `{placeholders}` se interpolan con los argumentos de la tool (validados y
escapados), nunca con texto del LLM sin pasar por argumentos.

Headers sensibles (ADR-0113 §2, HU-AOS-12): un header puede declararse por referencia,
`{"secret": "<nombre>"}`, y su valor se resuelve AL EJECUTAR desde la configuración cifrada
de la instalación `core` del negocio (`core.agents.secretos`). Si falta el secreto, la tool
devuelve un error sin llamar a nadie. El contrato v3 no admite literales en `Authorization`,
`Cookie` ni `X-Api-Key`.

`allowed_domains` solo admite FQDN públicos (`public_fqdn`): ni IPs, ni hosts de
una etiqueta (`redis`), ni sufijos internos. Al ejecutar, `ScopedHttp` además
resuelve el DNS y rechaza IPs no públicas (anti-SSRF).
"""

from __future__ import annotations

import re
from functools import lru_cache
from re import _constants as _sre_c
from re import _parser as _sre_p
from typing import Any
from urllib.parse import quote, urlsplit

from core.mcp.types import MCPTool, ScopedHttp, ToolContext, public_fqdn
from core.shared.logger import get_logger
from core.shared.telefono import telefono_de_whatsapp

log = get_logger(__name__)

PLUGIN_ID = "declarative"
_NAME_RE = re.compile(r"^[a-zA-Z0-9_]{1,60}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")
# `{ctx.<clave>}`: valor de la identidad verificada del cliente (la pone el core, nunca el LLM).
_CTX_RE = re.compile(r"\{ctx\.([a-z_]+)\}")
_TODO_RE = re.compile(r"\{(ctx\.[a-z_]+|[a-zA-Z0-9_]+)\}")
CTX_CLAVES = frozenset({"customer_id", "customer_phone", "customer_external_id", "conversation_id"})
_SECRET_NAME_RE = re.compile(r"^[a-z0-9_]{1,60}$")


# Canales cuyo teléfono/identificador verifica el propio proveedor (mismo criterio que
# `pack_cobranza.enlazar.CANALES_VERIFICADOS`; el core no importa de los packs). En `web` (y `test`) el
# `contact_phone` y el `external_id` los declara el visitante: no prueban quién es.
CANALES_CON_IDENTIDAD_VERIFICADA = frozenset({"whatsapp", "telegram"})


def identidad_del_cliente(customer: Any, conversation_id: Any) -> dict[str, str]:
    """Identidad para los `{ctx.*}`: sale de la fila del cliente que el canal resolvió.

    `customer_id` y `conversation_id` son ids internos y siempre van. `customer_phone` y
    `customer_external_id` solo se emiten en los canales con identidad verificada por el proveedor: en
    WhatsApp el número sale del `external_id` (`whatsapp:+57…`) antes que de `contact_phone`; en Telegram, de
    `contact_phone`. En cualquier otro canal no existen, y la tool que los pida no se ejecuta."""
    canal = str(getattr(customer, "channel", "") or "")
    ext = str(getattr(customer, "external_id", "") or "")
    verificada = canal in CANALES_CON_IDENTIDAD_VERIFICADA
    telefono = ""
    if verificada:
        if canal == "whatsapp":
            # Un id `whatsapp:<id>@lid` no es un teléfono, ni siquiera por `contact_phone`: los clientes
            # creados antes de HU-CONN-34 lo tienen con los dígitos del LID.
            telefono = telefono_de_whatsapp(ext) or ""
        else:
            telefono = str(getattr(customer, "contact_phone", "") or "")
    valores = {
        "customer_id": str(getattr(customer, "id", "") or ""),
        "customer_phone": telefono,
        "customer_external_id": ext if verificada else "",
        "conversation_id": str(conversation_id or ""),
    }
    return {k: v for k, v in valores.items() if v}


def _textos(valor: Any) -> list[str]:
    """Todos los textos de una plantilla (url o cuerpo, a cualquier profundidad)."""
    if isinstance(valor, str):
        return [valor]
    if isinstance(valor, dict):
        return [t for v in valor.values() for t in _textos(v)]
    if isinstance(valor, list):
        return [t for v in valor for t in _textos(v)]
    return []


def _ctx_en(definicion: dict[str, Any]) -> set[str]:
    return {c for t in _textos([definicion.get("url"), definicion.get("body")]) for c in _CTX_RE.findall(t)}


def secret_ref(value: Any) -> str | None:
    """Nombre del secreto si `value` es una referencia `{"secret": "<nombre>"}` válida."""
    if isinstance(value, dict) and set(value) == {"secret"} and isinstance(value["secret"], str):
        nombre = value["secret"]
        return nombre if _SECRET_NAME_RE.match(nombre) else None
    return None


def _clean_header(value: Any) -> Any:
    nombre = secret_ref(value)
    return {"secret": nombre} if nombre is not None else str(value)


def _clean_domains(raw: Any) -> list[str]:
    """Los `allowed_domains` que son FQDN públicos, normalizados y sin repetir."""
    domains: list[str] = []
    for d in raw if isinstance(raw, list) else []:
        fqdn = public_fqdn(str(d))
        if fqdn and fqdn not in domains:
            domains.append(fqdn)
    return domains


def rejected_domains(raw: Any) -> list[str]:
    """`allowed_domains` que se descartarían al guardar (para avisar en el admin)."""
    rejected: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        domains = item.get("allowed_domains") if isinstance(item, dict) else None
        for d in domains if isinstance(domains, list) else []:
            if str(d).strip() and public_fqdn(str(d)) is None:
                rejected.append(str(d).strip())
    return rejected


def validate_declarative_tools(raw: Any) -> list[dict[str, Any]]:
    """Normaliza/valida las definiciones; descarta las malformadas (fail-safe)."""
    tools: list[dict[str, Any]] = []
    if not isinstance(raw, list):
        return tools
    for item in raw:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        method = str(item.get("method") or "GET").upper()
        if not _NAME_RE.match(name) or not url.startswith(("http://", "https://")):
            continue
        if method not in ("GET", "POST"):
            continue
        if not _ctx_en({"url": url, "body": item.get("body")}) <= CTX_CLAVES:
            continue  # `{ctx.algo}` que el core no conoce: no se guarda (fail-safe)
        entry: dict[str, Any] = {
            "name": name,
            "description": str(item.get("description") or name)[:400],
            "method": method,
            "url": url,
            "allowed_domains": _clean_domains(item.get("allowed_domains")),
            "headers": {
                str(k): _clean_header(v) for k, v in (item.get("headers") or {}).items()
            }
            if isinstance(item.get("headers"), dict)
            else {},
            "parameters": item.get("parameters")
            if isinstance(item.get("parameters"), dict)
            else {"type": "object", "properties": {}},
            "body": item.get("body") if isinstance(item.get("body"), dict) else {},
        }
        # SPEC-40: solo el literal `true` la marca apta (cualquier otro valor, incluido "true",
        # cuenta como falso). La clave solo se escribe cuando es verdadera: las definiciones que
        # ya existen no cambian de forma ni de huella.
        if item.get("option_safe") is True:
            entry["option_safe"] = True
        tools.append(entry)
    return tools


def _interpolate(template: str, arguments: dict[str, Any], identidad: Any = None) -> str:
    """Sustituye `{arg}` con el valor escapado (URL-safe). Sin arg → vacío.

    `{ctx.<clave>}` sale SOLO de `identidad` (la del core); nunca de `arguments`, así que el LLM no
    puede suplantar al cliente aunque invente un argumento con ese nombre."""
    identidad = identidad or {}

    def repl(match: re.Match[str]) -> str:
        nombre = match.group(1)
        if nombre.startswith("ctx."):
            return quote(str(identidad.get(nombre[4:], "")), safe="")
        return quote(str(arguments.get(nombre, "")), safe="")

    return _TODO_RE.sub(repl, template)


# --- `pattern` del negocio: solo los que no pueden congelar el worker -------------------------------------
# `esquema.errores` evalúa los `pattern` con `re.search`: síncrono, sin timeout y compartido por todos los
# negocios del proceso. Un patrón con repeticiones anidadas (`^(a+)+$`) tarda un tiempo exponencial con un texto
# corto. Python no puede interrumpir `re`, así que se rechazan los patrones con esa forma, al guardar la versión
# del agente (`patrones_inseguros`) y otra vez al ejecutar (la versión pudo guardarse antes de esta regla).
_REPETICIONES = frozenset({_sre_c.MAX_REPEAT, _sre_c.MIN_REPEAT, _sre_c.POSSESSIVE_REPEAT})
_ANIDADA_DESDE = 20  # `(a?){30}a{30}` es exponencial aunque esté acotada; `(\\d{1,3}\\.){3}` no
_SIN_LIMITE = 1000  # `*`, `+` y `{1,1000}`; un `{1,20}` está acotado
_MAX_SIN_LIMITE = 3  # `a*a*a*a*b` es polinómico: con pocas repeticiones y un texto corto no pesa
_MAX_LARGO_CON_PATTERN = 256


def _hijos(op: Any, av: Any) -> list[Any]:
    """Subpatrones de un nodo del árbol de `re` (grupos, alternativas, aserciones)."""
    if op == _sre_c.BRANCH:
        return list(av[1])
    if op == _sre_c.SUBPATTERN:
        return [av[-1]]
    if op in (_sre_c.ASSERT, _sre_c.ASSERT_NOT):
        return [av[1]]
    if op == _sre_c.ATOMIC_GROUP:
        return [av]
    if op == _sre_c.GROUPREF_EXISTS:
        return [x for x in av[1:] if x is not None]
    if op in _REPETICIONES:
        return [av[2]]
    return []


def _ambiguo(sub: Any) -> bool:
    """Dentro de un bucle grande esto permite repartir el mismo texto de muchas formas (tiempo exponencial)."""
    for op, av in sub:
        if op == _sre_c.BRANCH or op == _sre_c.GROUPREF:
            return True
        if op in _REPETICIONES and av[1] > av[0]:
            return True  # largo variable (`a?`, `\d+`, `{1,5}`)
        if any(_ambiguo(h) for h in _hijos(op, av)):
            return True
    return False


def _repeticiones_grandes(sub: Any) -> tuple[int, bool]:
    """`(cuántas repeticiones sin límite hay, hay un bucle grande con algo ambiguo adentro)`."""
    cuantas, malo = 0, False
    for op, av in sub:
        if op == _sre_c.GROUPREF:
            malo = True
        if op in _REPETICIONES:
            if av[1] >= _ANIDADA_DESDE:
                malo = malo or _ambiguo(av[2])
            if av[1] >= _SIN_LIMITE:
                cuantas += 1
        for h in _hijos(op, av):
            n, m = _repeticiones_grandes(h)
            cuantas, malo = cuantas + n, malo or m
    return cuantas, malo


@lru_cache(maxsize=1024)
def patron_inseguro(patron: str) -> bool:
    """True si evaluar `patron` podría tardar de más. Un patrón que `re` no entiende no cuenta: el validador lo salta."""
    try:
        arbol = _sre_p.parse(patron)
    except (re.error, RecursionError, OverflowError, ValueError):
        return False
    cuantas, malo = _repeticiones_grandes(arbol)
    return malo or cuantas > _MAX_SIN_LIMITE


def _patrones_de(esquema: Any, _prof: int = 0) -> list[str]:
    if _prof > 8:
        return []
    if isinstance(esquema, dict):
        propios = [esquema["pattern"]] if isinstance(esquema.get("pattern"), str) else []
        return propios + [p for v in esquema.values() for p in _patrones_de(v, _prof + 1)]
    if isinstance(esquema, list):
        return [p for v in esquema for p in _patrones_de(v, _prof + 1)]
    return []


MENSAJE_PATRON_INSEGURO = (
    "El patrón '{}' puede congelar el servidor (repeticiones anidadas, alternativas dentro de una repetición o "
    "demasiadas repeticiones sin límite). Simplifícalo o usa `enum`."
)


def patrones_inseguros(parameters: Any) -> list[str]:
    """Los `pattern` de un `parameters` que no se pueden evaluar sin riesgo. Vacío = todos sirven."""
    vistos: list[str] = []
    for patron in _patrones_de(parameters):
        if patron_inseguro(patron) and patron not in vistos:
            vistos.append(patron)
    return vistos


_MAX_ERRORES_DE_ARGUMENTOS = 5
_MAX_LARGO_DE_TEXTO = 2000
_CAMPO_DESCONOCIDO = "Campo desconocido."


def _texto_demasiado_largo(valor: Any, tope: int, _prof: int = 0) -> bool:
    """Algún texto (a cualquier profundidad) pasa de `tope`: se rechaza ANTES de evaluar los `pattern` del
    negocio, que se ejecutan síncronos sobre texto armado con lo que escribió el cliente."""
    if isinstance(valor, str):
        return len(valor) > tope
    if _prof > 8:
        return False
    if isinstance(valor, dict):
        return any(_texto_demasiado_largo(v, tope, _prof + 1) for v in valor.values())
    if isinstance(valor, list):
        return any(_texto_demasiado_largo(v, tope, _prof + 1) for v in valor)
    return False


def _errores_de_argumentos(arguments: Any, parameters: Any) -> list[str]:
    """Incumplimientos de `arguments` frente al `parameters` de la tool, como `ruta: mensaje`.

    El LLM arma los argumentos con lo que escribió el cliente: el esquema que se le muestra no
    protege nada si nadie lo hace cumplir. Se reusa el validador mínimo de las opciones (puro, sin
    `jsonschema`). Nunca se repite el VALOR recibido ni el NOMBRE de un campo no declarado: pueden traer
    datos del cliente o texto malicioso que volvería al modelo."""
    from core.kernel.opciones import esquema

    # Con `pattern` el tope baja: aun un patrón «seguro» puede ser polinómico en el largo del texto.
    tope = _MAX_LARGO_CON_PATTERN if _patrones_de(parameters) else _MAX_LARGO_DE_TEXTO
    if _texto_demasiado_largo(arguments, tope):
        return [f"argumentos: algún texto pasa de {tope} caracteres."]
    schema = parameters if isinstance(parameters, dict) else {}
    hallazgos = esquema.errores(arguments, {**schema, "type": "object"}, "")
    desconocidos = sum(1 for _, mensaje in hallazgos if mensaje == _CAMPO_DESCONOCIDO)
    visibles = [f"{ruta or 'argumentos'}: {mensaje}" for ruta, mensaje in hallazgos if mensaje != _CAMPO_DESCONOCIDO]
    if desconocidos:
        visibles.append(f"hay {desconocidos} campo(s) no declarado(s).")
    return visibles[:_MAX_ERRORES_DE_ARGUMENTOS]


def _error_en_la_ruta(template: str, arguments: dict[str, Any]) -> str | None:
    """Nombre del argumento que no puede ir en la RUTA de la URL, o None si todos sirven.

    Un `{arg}` de la ruta (lo anterior al `?`) debe llegar con valor: vacío convertiría
    `/orders/{id}` en `/orders/` (el listado), y `.`/`..` no se codifican, así que viajarían como
    segmento de navegación. Los de la query y del cuerpo siguen siendo opcionales."""
    for nombre in _PLACEHOLDER_RE.findall(template.split("?", 1)[0]):
        valor = arguments.get(nombre)
        texto = "" if valor is None else str(valor).strip()
        if not texto or set(texto) == {"."}:
            return nombre
    return None


def build_tool(definition: dict[str, Any]) -> MCPTool:
    """Construye un `MCPTool` ejecutable desde una definición declarativa."""
    allowed = definition["allowed_domains"]

    async def _handler(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        # Un contexto mínimo (pruebas, llamadores viejos) puede no traer la identidad: sin ella solo falla la tool que la pide.
        identidad = getattr(context, "identidad_cliente", None) or {}
        sin_identidad = sorted(_ctx_en(definition) - identidad.keys())
        if sin_identidad:
            # Sin la identidad verificada no se consulta «a ciegas»: un valor vacío traería datos ajenos.
            log.warning("declarative_sin_identidad", tool=definition["name"], claves=sin_identidad)
            return {"error": f"No se pudo identificar al cliente para '{definition['name']}'."}
        if patrones_inseguros(definition.get("parameters")):
            # Fallo cerrado: sin poder validar con seguridad no se llama (y la versión se guardó antes de esta regla).
            log.warning("declarative_patron_inseguro", tool=definition["name"])
            return {"error": f"La herramienta '{definition['name']}' tiene un patrón de validación inseguro: no se ejecuta."}
        incumplidos = _errores_de_argumentos(arguments, definition.get("parameters"))
        if incumplidos:
            # Sin llamar a nadie: el modelo ve qué corregir (sin el valor recibido) y reintenta o pregunta.
            log.warning("declarative_argumentos_invalidos", tool=definition["name"], n=len(incumplidos))
            return {"error": f"Argumentos inválidos para '{definition['name']}': " + " ".join(incumplidos)}
        invalido = _error_en_la_ruta(definition["url"], arguments)
        if invalido is not None:
            # Sin llamar a nadie: el modelo recibe qué le falta y puede pedírselo al cliente.
            return {"error": f"Falta un valor válido para '{invalido}' en '{definition['name']}'."}
        url = _interpolate(definition["url"], arguments, identidad)
        crudos = definition.get("headers") or {}
        partes = urlsplit(url)
        if partes.scheme != "https" and any(secret_ref(v) is not None for v in crudos.values()):
            # Un secreto nunca viaja en claro, aunque la tool se haya guardado por otra vía.
            log.warning("declarative_secret_sin_https", tool=definition["name"])
            return {"error": f"La herramienta '{definition['name']}' no tiene configuradas sus credenciales."}
        headers, faltan = await _resolve_headers(crudos, partes.hostname or "")
        if faltan:
            # Sin el secreto (o hacia un dominio al que no puede viajar) no se llama: es un
            # error de configuración del negocio, no del plugin.
            log.warning("declarative_secret_missing", tool=definition["name"], secretos=faltan)
            return {"error": f"La herramienta '{definition['name']}' no tiene configuradas sus credenciales."}
        http = context.http or ScopedHttp(allowed)
        body = {k: _raw_or_interpolated(v, arguments, identidad) for k, v in (definition.get("body") or {}).items()}
        result = await http.request(
            definition["method"],
            url,
            json_body=body or None,
            headers=headers or None,
        )
        return result

    async def _simular(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
        """En la prueba del panel una POST externa no sale: devuelve un OK ficticio."""
        return {
            "status": "simulado",
            "method": definition["method"],
            "tool": definition["name"],
        }

    tool = MCPTool(
        name=definition["name"],
        description=definition["description"],
        parameters=definition["parameters"],
        handler=_handler,
        plugin_id=PLUGIN_ID,
        scopes=[],
        apta_para_opcion=definition.get("option_safe") is True,
        # Una declarativa que escribe (POST) pide siempre la confirmación del cliente.
        sensible=definition["method"] != "GET",
        solo_lectura=definition["method"] == "GET",
        side_effects=definition["method"] != "GET",
        simular=_simular if definition["method"] != "GET" else None,
    )
    # La allowlist viaja con la tool para que el loop arme el ScopedHttp del turno.
    tool._allowed_domains = list(allowed)  # type: ignore[attr-defined]
    return tool


async def _resolve_headers(headers: dict[str, Any], host: str) -> tuple[dict[str, str], list[str]]:
    """Headers con las referencias resueltas desde la instalación `core` del negocio en
    contexto, y los nombres de los secretos que faltan (o que no pueden viajar a `host`).
    Sin referencias no toca la base."""
    refs = {k: n for k, v in headers.items() if (n := secret_ref(v)) is not None}
    literales = {k: str(v) for k, v in headers.items() if k not in refs}
    if not refs:
        return literales, []
    from core.agents.secretos import resolver_secretos
    from core.shared.tenant import get_current_tenant_id

    tenant_id = get_current_tenant_id()
    valores = await resolver_secretos(tenant_id, refs.values(), host) if tenant_id is not None else {}
    faltan = sorted({n for n in refs.values() if n not in valores})
    return literales | {k: valores[n] for k, n in refs.items() if n in valores}, faltan


def _raw_or_interpolated(value: Any, arguments: dict[str, Any], identidad: Any = None) -> Any:
    if isinstance(value, str):
        return _interpolate(value, arguments, identidad)
    if isinstance(value, dict):
        return {k: _raw_or_interpolated(v, arguments, identidad) for k, v in value.items()}
    if isinstance(value, list):
        return [_raw_or_interpolated(v, arguments, identidad) for v in value]
    return value


def tools_for_spec(spec) -> list[MCPTool]:  # type: ignore[no-untyped-def]
    """Tools declarativas del agente del turno: `AgenteDelTurno.declarativas`, de `AgentSpecV3.declarativeTools`
    (ADR-0206 §1)."""
    raw = getattr(spec, "declarativas", None) if spec is not None else None
    return [build_tool(d) for d in validate_declarative_tools(raw)]
