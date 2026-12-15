"""#695 / HU-QA-12: el agente de Suscripciones importa su catálogo de planes (plantilla `planes`). Sin base de datos."""

from __future__ import annotations

from decimal import Decimal

from pack_subscriptions.module import SubscriptionsModule

from core.qa.contrato_importacion import PlantillaDeImportacion
from core.qa.importar_datos import leer_archivo, plantilla_csv, validar


def _plantilla() -> PlantillaDeImportacion:
    return next(p for p in SubscriptionsModule().plantillas_de_importacion() if p.modo == "planes")


def test_suscripciones_declara_la_plantilla_planes() -> None:
    p = _plantilla()
    assert p.id == "planes" and p.columna_clave == "sku"
    assert p.nombres == ("sku", "nombre", "precio", "periodicidad", "dias_de_prueba", "descripcion")
    assert b"sku,nombre,precio,periodicidad,dias_de_prueba,descripcion" in plantilla_csv(p)


def test_valida_filas_de_planes() -> None:
    p = _plantilla()
    csv = (
        b"sku,nombre,precio,periodicidad,dias_de_prueba,descripcion\n"
        b"FREE,Plan Free,0,Mensual,30,Para empezar\n"
        b"PRO,Plan Pro,\"100.000\",anual,,\n"
        b"MAL,Pago con prueba,50000,mensual,7,\n"
        b"RARO,Periodo raro,10,semanal,,\n"
        b"free,Repetido,0,mensual,,\n"
    )
    filas = validar(leer_archivo(csv, p), p)
    validas = [f for f in filas if not f.errores]
    assert [f.datos.sku for f in validas] == ["FREE", "PRO"]
    assert validas[0].datos.periodicidad == "mensual" and validas[0].datos.dias_de_prueba == 30
    assert validas[1].datos.precio == Decimal("100000") and validas[1].datos.dias_de_prueba == 0
    assert len([f for f in filas if f.errores]) == 3  # D-16, periodicidad inválida y código repetido sin distinguir mayúsculas
