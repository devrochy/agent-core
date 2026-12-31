"""Entrypoint FastAPI del monolito.

Un solo proceso contiene: gateway (webhooks), orchestrator (consumer + debounce
como tasks de fondo), panel admin y todos los plugins activos (in-process).
Celery worker/beat corren como procesos hermanos (docker-compose).
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from core.access.devices import AccesoError
from core.admin.auth import SESSION_COOKIE, TENANT_COOKIE, NegocioSuspendido, current_admin
from core.admin.permissions import effective_access, pack_prefixes, required_section
from core.admin.views import router as admin_router
from core.api import api_router
from core.api.errors import ApiError, api_error_handler, validation_error_handler
from core.billing.enforcement import PlanNoIncluye, QuotaExceeded
from core.composicion.core_skill import register_core_skills
from core.config import get_settings, verificar_clave_secreta, verificar_claves_de_cifrado
from core.gateway.telegram.webhook import router as telegram_webhook_router
from core.gateway.twilio.webhook import router as twilio_webhook_router
from core.gateway.webhooks import router as webhooks_router
from core.leads.intake import alias_router as leads_intake_alias_router
from core.leads.intake import router as leads_intake_router
from core.mcp.host import mcp_host
from core.observability.salud import router as salud_router
from core.orchestrator.consumer import consume_loop
from core.orchestrator.debounce import poll_debounce_loop, recover_orphaned_conversations
from core.plugin_manager import plugin_manager
from core.provisioning.landing import router as altas_publicas_router
from core.shared.logger import configure_logging, get_logger
from core.shared.tenant import negocios_de_cuenta, tenant_scope

configure_logging()
log = get_logger(__name__)


def _avisar_si_muere(nombre: str):
    """Callback de las tasks de fondo: una task que termina con excepción se quedaba sin log (su referencia vive en
    el lifespan y nadie la espera) y la API seguía respondiendo sin procesar entrantes."""

    def _cb(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("tarea_de_fondo_murio", tarea=nombre, error=type(exc).__name__, exc_info=exc)

    return _cb


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    log.info("starting", app=settings.app_name, env=settings.app_env)
    verificar_clave_secreta(settings)
    verificar_claves_de_cifrado(settings)

    from core.gateway.system_email import alertar_si_smtp_sin_configurar

    await alertar_si_smtp_sin_configurar("revisión al arrancar la API")

    from core.observability.sentry_setup import configure_sentry

    configure_sentry()  # no-op sin SENTRY_ENABLED/SENTRY_DSN

    from core.observability.metricas import configure_metrics, shutdown_metrics

    configure_metrics()  # no-op sin OTEL_METRICS_ENABLED (ADR-0188)

    # 1. Detectar y registrar plugins (entry_points)
    plugin_manager.scan()
    # 1a. Registro de habilidades y tipos de agente íntegro (ADR-0207 §4): un pack de la plataforma con una tool sin
    # efecto o sin grupo, o un tipo que nombra algo que no existe, no arranca (el despliegue queda en la versión vieja).
    from core.kernel.procedures.catalogo import validar_catalogo

    problemas = validar_catalogo(plugin_manager.list_modules())
    if problemas:
        raise RuntimeError("Registro de habilidades inválido (ADR-0207 §4): " + "; ".join(problemas[:20]))
    await plugin_manager.sync_registry()
    # 1b. Espejar el catálogo de planes a la tabla `plans` (ADR-0045)
    from core.billing.plans import sync_plans

    await sync_plans()
    # 1c. Espejar el catálogo de tipos de conexión a `connection_types` (ADR-0069)
    from core.gateway.connection_types import sync_connection_types

    await sync_connection_types()
    # 2. Activar los que estaban configurados/activos
    await plugin_manager.activate_all_configured()
    # 3. Crash recovery del debounce
    await recover_orphaned_conversations()
    # 4. Tasks de fondo: consumer del stream + poller del debounce
    consumer_task = asyncio.create_task(consume_loop())
    debounce_task = asyncio.create_task(poll_debounce_loop())
    consumer_task.add_done_callback(_avisar_si_muere("consumer"))
    debounce_task.add_done_callback(_avisar_si_muere("debounce"))
    # 5. Sondas de métricas (ADR-0188): solo rol api y con OTEL_METRICS_ENABLED.
    from core.composicion.sondas import arrancar as arrancar_sondas

    sondas_task = arrancar_sondas()

    yield

    consumer_task.cancel()
    debounce_task.cancel()
    if sondas_task is not None:
        sondas_task.cancel()
    shutdown_metrics()  # exporta lo pendiente antes de salir
    log.info("shutdown")


app = FastAPI(
    title="agent-core",
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    # Sin esquema en vivo: el contrato se exporta offline (scripts/export_openapi.py)
    # y de ahí se generan los tipos TS del panel/app (ADR-0077).
    openapi_url=None,
)
# Spans por petición con OTEL_ENABLED (ADR-0188), sin `/healthz*` ni la query de la URL.
from core.observability.tracing import instrumentar_app  # noqa: E402

instrumentar_app(app)
app.add_exception_handler(ApiError, api_error_handler)
app.add_exception_handler(RequestValidationError, validation_error_handler)


async def acceso_error_handler(_request: Request, exc: AccesoError) -> JSONResponse:
    """403 del control de equipos fuera de `/api/v1` (app de campo del pack): `{error, code}`, el mismo
    cuerpo que da el login (ADR-0174 §3). Las rutas `/api/v1/access/*` lo traducen ellas a `ApiError`."""
    return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status)


app.add_exception_handler(AccesoError, acceso_error_handler)


async def plan_error_handler(request: Request, exc: Exception) -> JSONResponse:
    """Red de seguridad de los topes del plan (HU-BILL-19): un `QuotaExceeded` o `PlanNoIncluye` que llega
    hasta aquí sin que su ruta lo tradujera sale como el 409 de `plan_limit_error`, no como un 500. Las rutas
    lo atrapan ellas (y lo documentan en su OpenAPI); esto cubre los caminos profundos del panel clásico."""
    from core.api.plan_limits import plan_limit_error

    log.info("plan_error_sin_traducir", path=request.url.path, error=type(exc).__name__)
    if not request.url.path.startswith(("/api/v1/", "/admin")):
        # Fuera del panel (webhooks, rutas públicas) no se cuenta el estado del plan a quien llama.
        return JSONResponse({"error": {"code": "internal_error", "message": "Error interno."}}, status_code=500)
    return await api_error_handler(request, plan_limit_error(exc))  # type: ignore[arg-type]


app.add_exception_handler(QuotaExceeded, plan_error_handler)
app.add_exception_handler(PlanNoIncluye, plan_error_handler)

app.include_router(webhooks_router)
# WhatsApp vía Twilio (ADR-0186): `/webhooks/twilio/{public_id}/inbound|status`.
app.include_router(twilio_webhook_router)
# Telegram (ADR-0199): `/webhooks/telegram/{public_id}`.
app.include_router(telegram_webhook_router)
# `/healthz/deep` (ADR-0188): pública por el prefijo `/healthz` del middleware.
app.include_router(salud_router)
# Intake público de leads del core (ADR-0193 §5): `/api/public/leads/*` y el alias de la ruta vieja de commerce
# (`/api/pack/pack_commerce/leads|intake-config`), para todo negocio, tenga o no comercio. Se autentica solo.
app.include_router(leads_intake_router)
app.include_router(leads_intake_alias_router)
# Alta pública desde la landing (ADR-0215): `/api/public/altas/{slug}`, en dos pasos con el correo verificado. Se autentica sola.
app.include_router(altas_publicas_router)
app.include_router(admin_router)
# API JSON unificada (ADR-0076/0077): se autentica sola por realms.
app.include_router(api_router)

# Estáticos del panel (table.css/table.js del motor data-table)
_admin_static = Path(__file__).resolve().parent / "admin" / "static"
app.mount("/static", StaticFiles(directory=str(_admin_static)), name="static")

# Rutas admin aportadas por plugins (routers propios). El scan aquí es necesario
# porque los routers deben montarse ANTES de arrancar el servidor; el lifespan
# vuelve a escanear (idempotente) para el registro en BD y la activación.
plugin_manager.scan()
# Tools nativas del core (Sprint 2): plomería del framework, registrada como skill "core".
register_core_skills(mcp_host)
for _module in plugin_manager.list_modules():
    plugin_router = getattr(_module, "admin_router", None)
    if plugin_router is not None:
        app.include_router(plugin_router)
    # Routers admin extra (pestañas de Configuración, ADR-0049): por contrato el
    # prefijo debe quedar bajo /admin para que el gate del panel aplique.
    for _extra in _module.extra_admin_routers():
        _prefix = getattr(_extra, "prefix", "")
        if not _prefix.startswith("/admin"):
            log.warning("extra_admin_router_fuera_de_admin", plugin=_module.id, prefix=_prefix)
            continue
        app.include_router(_extra)
    # API admin del pack (ADR-0079): el core solo monta; el pack hereda la
    # identidad de admin vía `core.api.deps`.
    for _api in _module.admin_api_routes():
        _aprefix = getattr(_api, "prefix", "")
        if not _aprefix.startswith("/api/v1/pack/"):
            log.warning("admin_api_router_fuera_de_api_v1_pack", plugin=_module.id, prefix=_aprefix)
            continue
        app.include_router(_api)
    # Rutas públicas del pack (ADR-0057): la app de campo se autentica sola.
    for _public in _module.public_routes():
        _pprefix = getattr(_public, "prefix", "")
        if not _pprefix.startswith("/api/pack/"):
            log.warning("public_router_fuera_de_api_pack", plugin=_module.id, prefix=_pprefix)
            continue
        app.include_router(_public)

# Prefijos de UI admin de los packs (ej. /crm → pack_commerce), para el gate por
# sección del middleware (ADR-0047). Se calcula una vez, tras el scan.
_PACK_PREFIXES = pack_prefixes(plugin_manager.list_modules())


def _forbidden(request: Request):
    """403 del gate de sección; JSON si la ruta lo pide, HTML si no."""
    if request.url.path.endswith(".json") or "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"detail": "Sin permiso para esta sección."}, status_code=403)
    return HTMLResponse("Sin permiso para esta sección.", status_code=403)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.middleware("http")
async def tenant_context_middleware(request: Request, call_next):
    """Establece el contexto de tenant (ADR-0012) y aplica el gate de sección (ADR-0047).

    Allowlist de rutas públicas (webhooks, healthz, login, estáticos); para todo
    lo demás, si hay cookie de sesión, resuelve admin -> tenant_user -> tenant_scope
    y, salvo `master`, exige el permiso de la sección de la ruta (read para GET,
    write para el resto). Así cubre el panel (/admin), los routers de plugins
    (/crm, /calendar) y cualquier ruta futura sin tener que acordarse de prefijos.
    """
    path = request.url.path
    if path == "/" or path.startswith(
        (
            "/webhooks",
            "/healthz",
            "/api/pack",  # API pública de packs (ADR-0057): se autentica sola
            "/api/public/leads",  # intake público de leads del core (ADR-0193 §5): se autentica solo
            "/api/public/altas",  # alta pública desde la landing (ADR-0215): se autentica sola
            "/api/v1",  # API unificada (ADR-0077): resuelve identidad y tenant en `deps`
            "/admin/login",
            "/admin/logout",
            "/admin/switch-tenant",
            "/static",
        )
    ):
        return await call_next(request)
    if SESSION_COOKIE not in request.cookies:
        return await call_next(request)
    admin = await current_admin(request)
    if admin is None:
        return await call_next(request)

    negocios = await negocios_de_cuenta(admin)
    if negocios.solo_suspendidos:
        # Dueño o colaborador cuyo(s) negocio(s) está(n) suspendido(s) (ADR-0136).
        return HTMLResponse(NegocioSuspendido.mensaje, status_code=403)
    tenants = negocios.operativos
    target: uuid.UUID | None = None
    if tenants:
        # Selector de tenant (C3, Sprint 4): la cookie ac_tenant decide el
        # tenant activo del panel; si no es válida o falta, el primero.
        target = tenants[0][0]
        cookie_tenant = request.cookies.get(TENANT_COOKIE)
        if cookie_tenant and any(str(t[0]) == cookie_tenant for t in tenants):
            target = uuid.UUID(cookie_tenant)

    required = required_section(path, request.method, _PACK_PREFIXES)
    async with tenant_scope(target):
        # Default-deny: cualquier ruta autenticada que no esté mapeada a una
        # sección se rechaza (las públicas ya salieron por la allowlist de arriba).
        if required is None:
            return _forbidden(request)
        if admin.role != "master":
            section, write = required
            access = await effective_access(admin, section, target)
            if access is None or (write and access != "write"):
                return _forbidden(request)
        return await call_next(request)


# Duración por grupo de ruta (ADR-0188): sin `/healthz*` y sin la ruta exacta (cardinalidad).
from core.observability.metricas_negocio import MetricasHttpMiddleware  # noqa: E402

app.add_middleware(MetricasHttpMiddleware)


# `X-Request-ID` y `request_id` en los logs (ADR-0188). Se agrega después del middleware de
# tenant para envolverlo: sus logs (y los de las rutas) ya llevan el id.
from core.observability.request_id import RequestIdMiddleware  # noqa: E402

app.add_middleware(RequestIdMiddleware)


@app.get("/")
async def root() -> RedirectResponse:
    return RedirectResponse("/admin")


# Soporte de despliegue bajo prefijo de ruta (ADR-0073). Se agrega AL FINAL para
# quedar como middleware más externo: reescribe las URLs salientes (Location/HTML)
# de TODAS las respuestas, incluidas las de otros middlewares. Sin ROOT_PATH es
# no-op (la app se sirve en la raíz).
if get_settings().root_path:
    from core.admin.path_prefix import PathPrefixMiddleware

    app.add_middleware(PathPrefixMiddleware, prefix=get_settings().root_path)

