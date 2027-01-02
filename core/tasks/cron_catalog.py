"""Catálogo de los crons de la plataforma (ADR-0183).

Fuente única de la clasificación por módulo y del horario por defecto de cada tarea periódica
del beat. La API de gestión de crons y el planificador leen de aquí, no de
`celery.conf.beat_schedule`: ese diccionario solo tiene los crons de los packs una vez cargados
los plugins, y la API no siempre los ha cargado.

`tests/test_cron_catalogo.py` cierra el catálogo en los dos sentidos: cada entrada del beat
debe tener su metadata (un cron nuevo sin clasificar rompe el CI) y cada horario por defecto
debe coincidir con el crontab del código.

Este módulo no importa `celery_app` (lo importa `celery_app`), solo `celery.schedules`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from agentcore_sdk import manifiesto
from celery.schedules import crontab

# Los packs que usan el SDK declaran sus tareas en `pack_<x>/pack.json` (ADR-0238); se leen sin importar su código.
_PACKAGES = Path(__file__).resolve().parent.parent.parent / "packages"
_MANIFIESTOS = [manifiesto.leer(r) for r in sorted(_PACKAGES.glob(f"pack-*/pack_*/{manifiesto.ARCHIVO}"))]

# Orden de los módulos en la pantalla. Los que declaran los packs van entre los dos bloques.
_MODULOS_ANTES: tuple[str, ...] = (
    "Canales y Meta",
    "Facturación de la plataforma",
    "Suscripciones",
    "Cobranza",
    "Inmobiliaria",
    "Comercio y CRM",
    "Calendario",
)
_MODULOS_DESPUES: tuple[str, ...] = (
    "Memoria e IA",
    "Releases y canary",
    "Agent OS",
    "Notificaciones",
    "Acceso y altas",
    "Plataforma",
)
MODULOS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (*_MODULOS_ANTES, *(
            t.modulo for m in _MANIFIESTOS for t in m.tareas_programadas if t.modulo not in _MODULOS_DESPUES
        ), *_MODULOS_DESPUES)
    )
)
SIN_CLASIFICAR = "Sin clasificar"

_CAMPO = re.compile(r"^[0-9*/,\-]+$")


AMBITOS: tuple[str, ...] = ("plataforma", "negocio")

# Niveles de `features.campanas` del plan, de menor a mayor. Copia de `core.billing.campanas_del_plan.NIVELES`
# (este módulo no importa `core.billing`); `tests/test_cron_catalogo.py` cierra que no se desincronicen.
NIVELES_CAMPANAS: tuple[str, ...] = ("recordatorios", "completas")
# Configuraciones del negocio que un cron puede exigir para mostrarse y correr (HU-CFG-17).
REQUISITOS_CONFIG: tuple[str, ...] = ("captar_leads",)
# Grupo con el que el negocio ve los crons de core que no son de un módulo suyo (memoria, avisos). El master sigue
# viendo `module` en Plataforma › Crons.
MODULO_GENERAL = "Plataforma"
# Ajuste en el que el negocio ve y edita el cron (HU-CFG-19): el pack del que cuelga, `captar_leads` o `plataforma`.
AJUSTE_GENERAL = "plataforma"


@dataclass(frozen=True)
class CronMeta:
    """Metadata de un cron. `default` es la expresión de 5 campos (UTC); los crons por intervalo
    fijo (p. ej. cada 30 s) llevan `interval_s` y no son reprogramables."""

    name: str
    module: str
    label: str
    description: str
    default: str | None = None
    interval_s: float | None = None
    # No se puede pausar: sin él la plataforma deja de funcionar (latido, outbox).
    critical: bool = False
    # Toca dinero o escribe a clientes: la pantalla pide una confirmación reforzada.
    sensitive: bool = False
    reprogramable: bool = True
    # Escribe a los clientes de un negocio: con el interruptor global activo no corre programado (HU-ARCH-38,
    # ADR-0200). A mano sí corre, pero lo que intente enviar lo frena el guardián del envío.
    writes_to_customers: bool = False
    # False = no se guarda cada ejecución exitosa (latido, outbox: miles al día); los fallos y las
    # ejecuciones manuales siempre se guardan.
    record_success: bool = True

    # ------------------------------------------------------------------ política por negocio
    # `plataforma`: solo master; recorre los negocios por dentro (salud de canales, cobros de la
    # plataforma, retenciones legales). `negocio`: el dueño puede verlo y configurarlo en
    # Automatizaciones (ADR-0201).
    ambito: str = "plataforma"
    # El negocio puede encenderlo/apagarlo y configurarlo. Un cron de negocio sin esta bandera es
    # visible pero siempre está encendido (p. ej. una tarea interna de corrección).
    configurable: bool = False
    # Acepta una hora local del negocio (solo crons diarios; el beat corre cada hora y cada negocio
    # comprueba si en SU zona ya es su hora). `hora_local_por_defecto` es la hora que se usa
    # mientras el negocio no elija otra: conserva un horario sensato sin obligar a configurar.
    hora_local: bool = False
    hora_local_por_defecto: int | None = None
    # Acepta una ventana horaria local (crons frecuentes: no actuar fuera de 08:00–18:00).
    ventana: bool = False
    # Campos de la configuración del pack que la pantalla enlaza (nunca se duplican aquí).
    parametros: tuple[str, ...] = ()
    # Pack del que cuelga el cron (para el enlace a su configuración y el default de habilitado).
    pack: str | None = None
    # ------------------------------------------------------------------ visibilidad por negocio (HU-CFG-17)
    # Un cron que el negocio no puede usar no se muestra ni corre (ni se deja ver su historial). Una sola regla
    # para la lista, la política y los endpoints: `disponible_para` del servicio de crons por negocio.
    # Nivel mínimo de `features.campanas` del plan (`recordatorios` < `completas`).
    requiere_campanas: str | None = None
    # Configuración del negocio sin la cual el cron no aplica (`captar_leads`: hay `lead_settings`).
    requiere_config: str | None = None
    # Grupo con el que lo ve el negocio, si no es el de `module` (p. ej. memoria y avisos → «Plataforma»).
    modulo_negocio: str | None = None

    def __post_init__(self) -> None:
        if (self.default is None) == (self.interval_s is None):
            raise ValueError(f"{self.name}: define `default` o `interval_s`, uno solo")
        if self.writes_to_customers and not self.sensitive:
            raise ValueError(f"{self.name}: un cron que escribe a clientes es sensible")
        if self.interval_s is not None and self.reprogramable:
            raise ValueError(f"{self.name}: un cron por intervalo no es reprogramable")
        if self.ambito not in AMBITOS:
            raise ValueError(f"{self.name}: ámbito desconocido «{self.ambito}»")
        if self.ambito == "plataforma" and (self.configurable or self.hora_local or self.ventana):
            raise ValueError(f"{self.name}: un cron de plataforma no se configura por negocio")
        if (self.hora_local or self.ventana or self.parametros) and not self.configurable:
            raise ValueError(f"{self.name}: hora/ventana/parámetros exigen `configurable=True`")
        if self.parametros and self.pack is None:
            raise ValueError(f"{self.name}: los parámetros son de un pack; define `pack`")
        if self.pack is not None and self.ambito != "negocio":
            raise ValueError(f"{self.name}: un cron de pack es de ámbito `negocio`")
        if self.requiere_campanas is not None and self.requiere_campanas not in NIVELES_CAMPANAS:
            raise ValueError(f"{self.name}: nivel de campañas desconocido «{self.requiere_campanas}»")
        if self.requiere_config is not None and self.requiere_config not in REQUISITOS_CONFIG:
            raise ValueError(f"{self.name}: requisito de configuración desconocido «{self.requiere_config}»")
        if (self.requiere_campanas or self.requiere_config or self.modulo_negocio) and self.ambito != "negocio":
            raise ValueError(f"{self.name}: la visibilidad por negocio es de un cron de ámbito `negocio`")
        if self.hora_local and self.hora_local_por_defecto is None:
            raise ValueError(f"{self.name}: `hora_local` exige `hora_local_por_defecto`")
        if self.hora_local_por_defecto is not None:
            if not self.hora_local:
                raise ValueError(f"{self.name}: `hora_local_por_defecto` exige `hora_local=True`")
            if not 0 <= self.hora_local_por_defecto <= 23:
                raise ValueError(f"{self.name}: `hora_local_por_defecto` va de 0 a 23")

    @property
    def ajuste(self) -> str | None:
        """Ajuste donde el negocio ve y edita el cron (HU-CFG-19): su pack, `captar_leads` (Captar leads) o
        `plataforma` (lo general). None si no es de ámbito `negocio`. Derivado: no hay otro campo que mantener."""
        if self.ambito != "negocio":
            return None
        if self.pack is not None:
            return self.pack
        if self.requiere_config is not None:
            return self.requiere_config
        return AJUSTE_GENERAL if self.modulo_negocio == MODULO_GENERAL else None


def _m(
    name: str, module: str, label: str, description: str, default: str | None = None, **kw: object
) -> tuple[str, CronMeta]:
    return name, CronMeta(name, module, label, description, default, **kw)  # type: ignore[arg-type]


CATALOGO: dict[str, CronMeta] = dict(
    [
        # ---- Canales y Meta
        _m("core.meta_subscriptions_health_check", "Canales y Meta", "Salud de las suscripciones de webhook",
           "Revisa que Meta siga entregando los webhooks de cada conexión.", "*/15 * * * *"),
        _m("core.instagram_token_refresh", "Canales y Meta", "Refresco del token de Instagram",
           "Refresca el token de 60 días de Instagram Login de las conexiones por vencer.", "30 3 * * *"),
        _m("core.message_template_sync", "Canales y Meta", "Sincronización de plantillas de WhatsApp",
           "Trae el estado de las plantillas de cada cuenta de WhatsApp Business (respaldo del webhook).",
           "0 * * * *"),
        _m("core.meta_pricing_sync", "Canales y Meta", "Sincronización de precios de Meta",
           "Trae el costo real de los mensajes (pricing_analytics) de cada cuenta.", "0 2 * * *"),
        _m("core.meta_health_check", "Canales y Meta", "Salud de las conexiones de Meta",
           "Revisión completa de las conexiones y de la cola de fallos.", "30 * * * *"),
        _m("core.meta_token_expiry_check", "Canales y Meta", "Aviso de tokens por vencer",
           "Alerta de los access tokens de Meta vencidos o por vencer.", "15 3 * * *"),
        _m("core.twilio_template_poll", "Canales y Meta", "Aprobación de plantillas de Twilio",
           "Consulta si WhatsApp ya aprobó o rechazó las plantillas de Twilio en revisión.", "*/5 * * * *"),
        _m("core.twilio_template_sync", "Canales y Meta", "Sincronización de plantillas de Twilio",
           "Trae todas las plantillas de cada cuenta de Twilio y el estado de su aprobación.", "20 * * * *"),
        _m("core.twilio_health_check", "Canales y Meta", "Salud de las conexiones de Twilio",
           "Revisa la cuenta, el número y los webhooks de cada conexión de WhatsApp vía Twilio.", "*/15 * * * *"),
        _m("core.twilio_reconciliacion", "Canales y Meta", "Recuperación de mensajes de Twilio",
           "Trae de Twilio los mensajes de clientes que no llegaron por el webhook (despliegue, túnel caído).",
           "*/2 * * * *"),
        _m("core.telegram_health_check", "Canales y Meta", "Salud de los bots de Telegram",
           "Revisa el token y el webhook de cada bot de Telegram conectado.", "*/15 * * * *"),
        # ---- Facturación de la plataforma
        _m("core.billing_lifecycle", "Facturación de la plataforma", "Normalización de suscripciones vencidas",
           "Pasa las suscripciones de prueba o activas vencidas a su estado real.", "0 4 * * *"),
        _m("core.billing_cierre_ciclo", "Facturación de la plataforma", "Cierre del ciclo de créditos",
           "Pasa al ciclo nuevo lo que queda de las recargas y lo acumulado, y acumula el sobrante del mes.",
           "5 * * * *"),
        _m("core.referrals_liberar", "Facturación de la plataforma", "Liberación de referidos",
           "Abona los créditos de regalo de los referidos cuya espera terminó, con los topes del programa.",
           "10 * * * *", sensitive=True),
        _m("core.referrals_regalo", "Facturación de la plataforma", "Regalo del negocio referido",
           "Reintenta el regalo de bienvenida de los referidos ya otorgados que no se entregó.",
           "40 * * * *", sensitive=True),
        _m("core.referrals_recalificar", "Facturación de la plataforma", "Recalificación de referidos",
           "Califica al referido cuyo pago llegó sin su evento y vence los que no pagaron en la vigencia.",
           "25 * * * *", sensitive=True),
        _m("core.billing_renovacion", "Facturación de la plataforma", "Renovación del plan",
           "Cobra el período siguiente de cada negocio y avisa por su canal preferido.", "0 13 * * *",
           sensitive=True),
        _m("core.billing_comprobacion", "Facturación de la plataforma", "Comprobación de cobros pendientes",
           "Le pregunta a la pasarela por los links de pago pendientes: aplica lo aprobado y anula los caducados.",
           "*/15 * * * *", sensitive=True),
        _m("core.billing_conciliacion", "Facturación de la plataforma", "Conciliación de cobros",
           "Compara los dos canales de cobro y alerta cada diferencia.", "30 5 * * *"),
        # ---- Suscripciones (pack)
        _m("pack_subscriptions.expirar_inscripciones", "Suscripciones", "Expirar inscripciones",
           "Vence las inscripciones que llegaron a su fin.", "30 * * * *",
           ambito="negocio", configurable=True, pack="pack_subscriptions", hora_local=True,
           hora_local_por_defecto=22),
        _m("pack_subscriptions.sincronizar_precios_de_plan", "Suscripciones", "Sincronizar precios del plan",
           "Aplica los cambios de precio programados de los planes.", "10 * * * *",
           ambito="negocio", configurable=True, pack="pack_subscriptions"),
        _m("pack_subscriptions.generar_cargos", "Suscripciones", "Generar cargos",
           "Genera los cargos del período de cada suscripción.", "15 * * * *", sensitive=True,
           ambito="negocio", configurable=True, pack="pack_subscriptions", hora_local=True,
           hora_local_por_defecto=22),
        _m("pack_subscriptions.verificar_descuentos", "Suscripciones", "Verificar descuentos",
           "Revisa la vigencia de las promociones y descuentos.", "30 * * * *",
           ambito="negocio", configurable=True, pack="pack_subscriptions", hora_local=True,
           hora_local_por_defecto=22),
        _m("pack_subscriptions.marcar_vencidas", "Suscripciones", "Marcar suscripciones vencidas",
           "Marca como vencidas las suscripciones con cobros sin pagar.", "45 * * * *",
           ambito="negocio", configurable=True, pack="pack_subscriptions", hora_local=True,
           hora_local_por_defecto=22),
        _m("pack_subscriptions.avisos_de_cobro", "Suscripciones", "Avisos de cobro",
           "Envía los avisos de cobro a los clientes, respetando el horario legal de cada negocio.",
           "5 * * * *", sensitive=True, writes_to_customers=True,
           ambito="negocio", configurable=True, pack="pack_subscriptions", ventana=True),
        # ---- Cobranza (pack)
        _m("pack_cobranza.marcar_mora", "Cobranza", "Marcar mora",
           "Marca las cuotas vencidas como en mora.", "0 * * * *",
           ambito="negocio", configurable=True, pack="pack_cobranza", hora_local=True,
           hora_local_por_defecto=21),
        _m("pack_cobranza.generar_cargos_suscripcion", "Cobranza", "Generar cargos de suscripción",
           "Genera los cargos recurrentes de la cartera.", "10 * * * *", sensitive=True,
           ambito="negocio", configurable=True, pack="pack_cobranza", hora_local=True,
           hora_local_por_defecto=21),
        _m("pack_cobranza.cierre_diario", "Cobranza", "Cierre diario",
           "Cierra el día de cobranza de cada negocio.", "55 * * * *",
           ambito="negocio", configurable=True, pack="pack_cobranza", hora_local=True,
           hora_local_por_defecto=18),
        _m("pack_cobranza.avisos_de_cobro", "Cobranza", "Avisos de cobro",
           "Avisa al propietario y al gestor de las cuotas por vencer, las del día y los clientes en mora.", "20 * * * *",
           ambito="negocio", configurable=True, pack="pack_cobranza", hora_local=True,
           hora_local_por_defecto=7),
        _m("pack_cobranza.purgar_posiciones", "Cobranza", "Borrar posiciones viejas del gestor",
           "Borra las posiciones en vivo de los gestores con más de 30 días, como promete el aviso de privacidad "
           "(ADR-0232).", "40 8 * * *", ambito="negocio", configurable=False, pack="pack_cobranza"),
        # ---- Inmobiliaria (pack, HU-INMO-13)
        _m("pack_inmobiliario.recalcular_cercanias", "Inmobiliaria", "Recalcular cercanías",
           "Calcula la distancia de cada inmueble publicado al colegio, transporte, supermercado, parque y demás "
           "puntos de interés más cercanos.", "30 7 * * *",
           ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.expirar_geocache", "Inmobiliaria", "Vencer la caché de ubicaciones",
           "Anula las coordenadas guardadas de lugares consultados cuando vence lo que permite la licencia del proveedor "
           "de mapas.", "30 8 * * *", ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.importar_zonas", "Inmobiliaria", "Importar zonas",
           "Importa desde OpenStreetMap los barrios y localidades de las ciudades con inmuebles (cada 90 días por negocio).",
           "0 9 * * *", ambito="plataforma", configurable=False, record_success=False),
        _m("pack_inmobiliario.refrescar_pois", "Inmobiliaria", "Refrescar puntos de interés",
           "Actualiza desde OpenStreetMap los puntos de interés de las ciudades con inmuebles (cada 30 días por ciudad).",
           "0 8 * * *", ambito="plataforma", configurable=False, record_success=False),
        _m("pack_inmobiliario.cerrar_contratos_vencidos", "Inmobiliaria", "Cerrar contratos vencidos",
           "Pasa a terminado el contrato de arriendo cuyo fin ya pasó y cuyo cobro del canon ya terminó.", "30 10 * * *",
           ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.procesar_ajustes_canon", "Inmobiliaria", "Incremento anual del canon",
           "Propone el incremento anual del canon de los contratos que cumplen su aniversario, avisa al arrendatario por "
           "escrito y aplica el canon nuevo en su fecha.", "0 14 * * *",
           ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.seguimiento_post_visita", "Inmobiliaria", "Encuesta tras la visita",
           "Manda al cliente la encuesta de satisfacción de las visitas realizadas cuando pasa la espera configurada.",
           "*/30 * * * *", ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.alertas_coincidencias", "Inmobiliaria", "Alertas de inmuebles nuevos",
           "Avisa por WhatsApp (plantilla de marketing) a los clientes con alertas activas y consentimiento cuando se publica un "
           "inmueble que cumple su búsqueda; solo en horario legal de contacto y dentro del tope semanal.", "20 * * * *",
           ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.reenganche_leads", "Inmobiliaria", "Reenganche de leads",
           "Escribe una vez, con consentimiento y en horario legal de contacto, a los clientes con una oportunidad abierta sin "
           "actividad en los días configurados.", "0 15 * * *",
           ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        _m("pack_inmobiliario.avisos_baja_precio", "Inmobiliaria", "Avisos de baja de precio",
           "Avisa por WhatsApp (plantilla de marketing) a quienes mostraron interés en un inmueble cuyo precio bajó por encima del umbral; "
           "solo en horario legal de contacto y dentro del tope semanal.", "50 * * * *",
           ambito="negocio", configurable=False, pack="pack_inmobiliario"),
        # ---- Comercio y CRM (pack)
        _m("pack_invoicing.emitir", "Comercio y CRM", "Emisión de facturas",
           "Emite las facturas y comprobantes listos, reintenta los fallidos y vence el plazo de los datos del cliente.",
           "*/3 * * * *", ambito="plataforma", configurable=False, reprogramable=False, record_success=False),
        _m("pack_invoicing.entregar", "Comercio y CRM", "Entrega de facturas",
           "Envía al cliente, por el mismo chat, el enlace de su factura o comprobante ya emitido.", "*/5 * * * *",
           sensitive=True, writes_to_customers=True, ambito="negocio", configurable=True, pack="pack_invoicing"),
        _m("pack_commerce.follow_up_quotes", "Comercio y CRM", "Seguimiento de cotizaciones",
           "Escribe a los clientes con cotizaciones sin cerrar.", "30 9,15,20 * * *", sensitive=True,
           writes_to_customers=True, ambito="negocio", configurable=True, pack="pack_commerce",
           ventana=True, requiere_campanas="completas"),
        _m("pack_commerce.revisar_tiendas", "Comercio y CRM", "Tiendas sin plan vigente",
           "Retira la tienda virtual de un negocio con 30 días sin plan vigente y la devuelve cuando se pone al día.",
           "40 * * * *"),
        _m("pack_commerce.vencer_pedidos_de_tienda", "Comercio y CRM", "Pedidos de tienda sin pagar",
           "Vence los pedidos de la tienda virtual que nadie pagó ni confirmó a tiempo y devuelve su stock.",
           "*/5 * * * *"),
        _m("pack_commerce.olvidar_compradores_de_la_tienda", "Comercio y CRM", "Compradores que no confirmaron",
           "Borra los datos de quien compró en la tienda virtual hace más de 15 días y cuyo pedido nunca se confirmó.",
           "20 8 * * *"),
        _m("pack_commerce.cerrar_generaciones_de_tienda", "Comercio y CRM", "Tiendas con IA sin terminar",
           "Cierra las propuestas de tienda que la IA no terminó en 10 minutos, para que el negocio pueda pedir otra.",
           "*/10 * * * *"),
        # ---- Captar leads (core, ADR-0193): solo en negocios con config de Captar leads. Sus parámetros
        # (horas de espera, recordatorios) se editan en la config de Captar leads (parte 3), no en un pack.
        _m("core.leads_follow_up", "Comercio y CRM", "Seguimiento de leads",
           "Escribe a los leads que quedaron sin respuesta.", "0 * * * *", sensitive=True,
           writes_to_customers=True, ambito="negocio", configurable=True,
           hora_local=True, hora_local_por_defecto=9, requiere_campanas="completas",
           requiere_config="captar_leads"),
        _m("core.leads_recordar_seguimientos", "Comercio y CRM", "Recordatorios de seguimiento",
           "Avisa al equipo de los seguimientos de leads que vencen.", "*/5 * * * *",
           ambito="negocio", configurable=True, ventana=True, requiere_config="captar_leads"),
        # ---- Calendario (pack)
        _m("pack_calendar.recordatorios_de_citas", "Calendario", "Recordatorios de citas",
           "Envía el recordatorio de las citas próximas.", "*/15 * * * *", sensitive=True,
           writes_to_customers=True, ambito="negocio", configurable=True, pack="pack_calendar",
           ventana=True, parametros=("recordatorios_horas",)),
        _m("pack_calendar.citas_sin_marcar", "Calendario", "Citas sin marcar",
           "Avisa al equipo de las citas que ya pasaron sin marcar la asistencia y, a los 3 días, las deja como «sin marcar».",
           "0 * * * *", ambito="negocio", configurable=True, pack="pack_calendar"),
        _m("pack_payments.comprobar_pagos_pendientes", "Comercio y CRM", "Comprobar pagos pendientes",
           "Le pregunta a Wompi por los links de pago pendientes y aplica los que ya se pagaron (por si el aviso se perdió).",
           "*/15 * * * *", ambito="negocio", configurable=False, pack="pack_payments"),
        # ---- Memoria e IA
        _m("core.memory_consolidation", "Memoria e IA", "Consolidación de la memoria",
           "Convierte los datos de las tareas cerradas en hechos de memoria.", "30 * * * *",
           ambito="negocio", configurable=True, hora_local=True, hora_local_por_defecto=3,
           modulo_negocio=MODULO_GENERAL),
        _m("core.memory_retention", "Memoria e IA", "Retención de la memoria",
           "Purga la memoria semántica vencida (no hace nada si la retención está en 0).", "45 3 * * *"),
        _m("core.playground_cleanup", "Memoria e IA", "Purga de pruebas del panel",
           "Borra las conversaciones de prueba huérfanas del panel (HU-ARCH-14).", "10 * * * *"),
        # ---- Releases y canary
        _m("core.canary_senal_dura", "Releases y canary", "Canary: señal dura",
           "Vigila las versiones en canary y retira la habilidad que falla.", "*/5 * * * *"),
        _m("core.canary_no_inferioridad", "Releases y canary", "Canary: no inferioridad",
           "Compara la versión canary contra la estable.", "0 * * * *"),
        # ---- Agent OS
        _m("core.pruebas_barrido", "Agent OS", "Pruebas del agente colgadas",
           "Cierra las corridas de pruebas que llevan más de 2 horas activas y purga sus conversaciones huérfanas "
           "cobrando lo gastado.", "*/30 * * * *"),
        _m("core.kernel_esperas_vencidas", "Agent OS", "Esperas vencidas",
           "Cancela las tareas que esperan un pago más de 72 horas.", "25 * * * *"),
        # ---- Notificaciones
        _m("core.cliente_esperando", "Notificaciones", "Cliente esperando respuesta",
           "Avisa de los clientes con una escalación abierta sin respuesta humana.", "*/5 * * * *",
           sensitive=True, ambito="negocio", configurable=True, ventana=True, modulo_negocio=MODULO_GENERAL),
        _m("core.notifications_retention", "Notificaciones", "Retención de notificaciones",
           "Da de baja las notificaciones de más de 180 días.", "0 4 * * *"),
        # ---- Acceso y altas
        _m("core.access_events_retention", "Acceso y altas", "Retención de eventos de acceso",
           "Da de baja los eventos de acceso de más de 180 días.", "10 4 * * *"),
        _m("core.alta_huellas_retencion", "Acceso y altas", "Retención de huellas de altas",
           "Olvida las huellas de teléfono y documento de los pedidos de alta a los 12 meses.", "10 4 * * *"),
        # ---- Plataforma
        _m("core.worker_heartbeat", "Plataforma", "Latido del worker",
           "Marca que el worker está vivo; lo lee el checklist de la plataforma.", "*/1 * * * *",
           critical=True, reprogramable=False, record_success=False),
        _m("core.domain_events_dispatch", "Plataforma", "Despachador de eventos de dominio",
           "Entrega los eventos pendientes del outbox, con reintentos.", None, interval_s=30.0,
           critical=True, reprogramable=False, record_success=False),
        _m("core.outbound_sweeper", "Plataforma", "Salientes atascadas",
           "Reencola los mensajes de salida que perdieron su tarea; si no avanzan, los marca "
           "fallidos y escala la conversación.", "*/5 * * * *"),
        _m("core.cron_runs_retention", "Plataforma", "Mantenimiento del historial de crons",
           "Borra el historial de ejecuciones de más de 30 días y cierra las que quedaron colgadas.",
           "20 4 * * *"),
        _m("core.ayuda_retencion", "Plataforma", "Retención de las preguntas de ayuda",
           "Vacía el texto de las preguntas y respuestas del chat de ayuda de más de 90 días.", "30 4 * * *"),
        _m("core.ayuda_aviso_tope", "Plataforma", "Aviso del tope de la ayuda",
           "Escribe al equipo cuando el chat de ayuda llega al 80 % y al 100 % de su tope del mes.", "15 * * * *"),
        *(
            _m(f"{m.id}.{t.nombre}", t.modulo, t.etiqueta, t.descripcion, t.horario, sensitive=t.sensible,
               writes_to_customers=t.escribe_a_clientes, ambito="negocio", configurable=t.configurable, pack=m.id)
            for m in _MANIFIESTOS
            for t in m.tareas_programadas
        ),
    ]
)


def get_meta(name: str) -> CronMeta | None:
    return CATALOGO.get(name)


def parse_expression(expression: str) -> crontab:
    """Expresión de 5 campos (minuto hora día-del-mes mes día-de-la-semana, UTC) → `crontab`.

    Solo cifras, `*`, `/`, `,` y `-`. Lanza `ValueError` con un texto apto para mostrar."""
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("La expresión debe tener 5 campos: minuto hora día mes día-de-la-semana.")
    for part in parts:
        if not _CAMPO.match(part):
            raise ValueError(f"Campo no válido: «{part}». Usa cifras, *, /, , y -.")
    minute, hour, day_of_month, month, day_of_week = parts
    try:
        return crontab(
            minute=minute, hour=hour, day_of_month=day_of_month,
            month_of_year=month, day_of_week=day_of_week,
        )
    except Exception as exc:  # celery lanza ParseException/ValueError según el campo
        raise ValueError(f"Expresión no válida: {exc}") from exc


def validate_schedule(expression: str) -> str:
    """Valida y devuelve la expresión normalizada (espacios simples)."""
    expression = " ".join(expression.split())
    parse_expression(expression)
    return expression
