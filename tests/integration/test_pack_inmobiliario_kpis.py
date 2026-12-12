"""HU-INMO-26 · KPIs de la vertical contra la BD real.

Gherkin de la HU:
- Tablero: el mes trae consulta → visita, búsquedas sin resultado, precisión, asistencia, embudo, recaudo a tiempo, mora y
  captaciones, cada uno con su definición.
- Consistencia: cada cifra coincide con la consulta documentada (aquí, con una cuenta hecha a mano sobre filas sembradas).
Más: otro negocio no suma, mes sin datos (sin ceros engañosos), mes mal escrito y permiso de la sección.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from _api_helpers import api_headers, uniq

pytestmark = [
    pytest.mark.aislamiento,
    pytest.mark.skipif(
        os.environ.get("AGENT_CORE_INTEGRATION") != "1",
        reason="tests de integración: requiere AGENT_CORE_INTEGRATION=1 y el stack local",
    ),
]

URL = "/api/v1/pack/inmobiliario/kpis"
MES = "2026-10"  # pasado: las visitas ya ocurrieron y la ventana de 30 días de los perfiles está cerrada


def _bogota(dia: int, hora: int = 12, mes: int = 10) -> datetime:
    """Instante de ese día en Bogotá (UTC-5), como lo vería el gerente."""
    return datetime(2026, mes, dia, tzinfo=UTC) + timedelta(hours=hora + 5)


async def _negocio() -> uuid.UUID:
    from _habilidades import onboard_tenant

    slug = uniq("kpi")
    tid, _ = await onboard_tenant(
        name=f"KPIs {slug}",
        slug=slug,
        persona={"tone": "cercano"},
        admin_email="admin@local",
        packs=["pack_inmobiliario", "pack_subscriptions"],
        sembrar_ejemplos=False,
    )
    return tid


async def _cliente(tid: uuid.UUID) -> uuid.UUID:
    from core.db.models import Customer
    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        async with get_session() as session:
            c = Customer(tenant_id=tid, channel="whatsapp", external_id=f"whatsapp:{uniq('n')}", name="Cliente")
            session.add(c)
            await session.flush()
            return c.id


async def _inmueble(tid: uuid.UUID) -> uuid.UUID:
    from pack_inmobiliario import inventario

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await inventario.crear_inmueble(
            {
                "codigo": f"K-{uuid.uuid4().hex[:6]}",
                "operacion": "arriendo",
                "tipo": "apartamento",
                "canon_mensual": Decimal("1500000"),
            }
        )


def _visita(inicio: datetime, **kw: Any) -> Any:
    from pack_inmobiliario.models import Visita

    return Visita(inicio=inicio, fin=inicio + timedelta(hours=1), **kw)


async def _sembrar(tid: uuid.UUID) -> None:
    """Un mes de operación con cifras conocidas (ver los comentarios: cada bloque dice qué debe dar el KPI)."""
    from pack_inmobiliario.models import (
        Busqueda,
        Captacion,
        Contrato,
        ContratoCargo,
        Oportunidad,
        OportunidadEvento,
        PerfilBusqueda,
        Recomendacion,
    )

    from core.db.session import get_session
    from core.shared.tenant import tenant_scope

    c1, c2, c3, c4, otro, tardio = [await _cliente(tid) for _ in range(6)]
    inmuebles = [await _inmueble(tid) for _ in range(8)]
    rel = [{"filtro": "precio_max", "de": 1, "a": 2}]

    async with tenant_scope(tid):
        async with get_session() as s:
            # ---- consulta → visita: 4 perfiles del mes; solo c1 agendó dentro de 30 días (c2 tarde, c3 antes del perfil).
            for c in (c1, c2, c3, c4):
                s.add(PerfilBusqueda(customer_id=c, operacion="arriendo", created_at=_bogota(5)))
            s.add(PerfilBusqueda(customer_id=tardio, operacion="arriendo", created_at=_bogota(20, mes=9)))  # otro mes
            s.add(_visita(inmueble_id=inmuebles[0], customer_id=c1, reserva_ref="r-c1", inicio=_bogota(12), estado="realizada",
                         calificacion=5, created_at=_bogota(10)))
            s.add(_visita(inmueble_id=inmuebles[1], customer_id=c2, reserva_ref="r-c2", inicio=_bogota(14), estado="realizada",
                         calificacion=4, created_at=_bogota(20, mes=11)))
            s.add(_visita(inmueble_id=inmuebles[2], customer_id=c3, reserva_ref="r-c3", inicio=_bogota(15), estado="realizada",
                         calificacion=2, created_at=_bogota(4)))
            # ---- asistencia: 5 visitas del mes sin cancelar (3 realizadas, 1 no asistió, 1 sigue «agendada» ya pasada) + 1 cancelada.
            s.add(_visita(inmueble_id=inmuebles[3], customer_id=otro, reserva_ref="r-4", inicio=_bogota(16), estado="no_asistio",
                         created_at=_bogota(11)))
            s.add(_visita(inmueble_id=inmuebles[4], customer_id=otro, reserva_ref="r-5", inicio=_bogota(17), estado="agendada",
                         created_at=_bogota(11)))
            s.add(_visita(inmueble_id=inmuebles[5], customer_id=otro, reserva_ref="r-6", inicio=_bogota(18), estado="cancelada",
                         created_at=_bogota(11)))
            # Una visita de otro mes no cuenta.
            s.add(_visita(inmueble_id=inmuebles[6], customer_id=otro, reserva_ref="r-7", inicio=_bogota(3, mes=9), estado="realizada",
                         created_at=_bogota(1, mes=9)))

            # ---- búsquedas: 5 del mes, 2 sin resultado (una tras relajar), 1 rescatada al relajar; 1 de septiembre.
            for total, relajaciones in ((0, []), (0, rel), (4, rel), (3, []), (1, [])):
                s.add(Busqueda(parametros={}, relajaciones=relajaciones, total_resultados=total, latencia_ms=10, created_at=_bogota(7)))
            s.add(Busqueda(parametros={}, relajaciones=[], total_resultados=0, latencia_ms=10, created_at=_bogota(7, mes=9)))
            b = Busqueda(parametros={}, relajaciones=[], total_resultados=6, latencia_ms=10, created_at=_bogota(8))
            s.add(b)
            await s.flush()

            # ---- precisión: 6 recomendaciones del mes, 3 positivas (2 «me interesa» + 1 «visita»), 1 negativa, 2 sin respuesta.
            for i, fb in enumerate(("me_interesa", "me_interesa", "visita", "no_me_interesa", None, None)):
                s.add(Recomendacion(busqueda_id=b.id, inmueble_id=inmuebles[i], posicion=i + 1, score=Decimal("0.5"),
                                    feedback=fb, created_at=_bogota(8)))

            # ---- embudo: o1 llega hasta oferta, o2 hasta contactado, o3 se pierde; o4 es de septiembre (no cuenta).
            def op(cliente: uuid.UUID, mes: int, dia: int) -> Oportunidad:  # una abierta por cliente y tipo
                o = Oportunidad(customer_id=cliente, tipo="compra", etapa="nuevo", created_at=_bogota(dia, mes=mes))
                s.add(o)
                return o

            o1, o2, o3, o4 = op(c1, 10, 2), op(c2, 10, 2), op(c3, 10, 2), op(c4, 9, 2)
            await s.flush()
            historia = {
                o1: [("nuevo", 2), ("contactado", 3), ("visita", 5), ("oferta", 9)],
                o2: [("nuevo", 2), ("contactado", 6)],
                o3: [("nuevo", 2), ("cerrado_perdido", 3)],
                o4: [("nuevo", 2), ("contactado", 4)],
            }
            for o, pasos in historia.items():
                mes = 9 if o is o4 else 10
                for etapa, dia in pasos:
                    s.add(OportunidadEvento(oportunidad_id=o.id, tipo="creada" if etapa == "nuevo" else "etapa", etapa_despues=etapa,
                                            actor="sistema", created_at=_bogota(dia, mes=mes)))

            # ---- recaudo y mora: dos contratos vigentes; el primero con 3 cargos de octubre (a tiempo, tarde, sin pagar → vencido).
            def contrato(inmueble: uuid.UUID, en_mora: datetime | None) -> Contrato:
                c = Contrato(inmueble_id=inmueble, arrendatario_customer_id=c1, canon=Decimal("1500000"), dia_pago=5,
                             fecha_inicio=date(2026, 1, 1), estado="vigente", vigente_at=_bogota(1, mes=1),
                             estado_cobro="en_mora" if en_mora else "al_dia", en_mora_desde=en_mora)
                s.add(c)
                return c

            en_mora_desde = datetime.now(UTC) - timedelta(days=10, hours=1)
            c_mora, c_ok = contrato(inmuebles[7], en_mora_desde), contrato(inmuebles[6], None)
            await s.flush()

            def cargo(c: Contrato, periodo: str, venc: date, estado: str, pagado: datetime | None, monto: str = "1500000") -> None:
                s.add(ContratoCargo(contrato_id=c.id, charge_id=uuid.uuid4(), periodo=periodo, monto=Decimal(monto), vencimiento=venc,
                                    estado=estado, pagado_at=pagado))

            cargo(c_mora, "2026-10", date(2026, 10, 5), "pagado", _bogota(5, hora=23))  # 23:00 Bogotá = 04:00 UTC del 6: a tiempo
            cargo(c_ok, "2026-10", date(2026, 10, 10), "pagado", _bogota(12))  # tarde
            cargo(c_mora, "2026-10b", date(2026, 10, 15), "vencido", None, monto="1500000")  # sin pagar: mora
            cargo(c_mora, "2026-11", date(2026, 11, 5), "vencido", None, monto="1500000")  # noviembre: fuera del mes, sí en la mora
            cargo(c_ok, "2026-09", date(2026, 9, 30), "pagado", _bogota(30, mes=9))  # septiembre: fuera

            # ---- captaciones: aprobada (48 h), rechazada (24 h), en validación y borrador; una aprobada en septiembre.
            def capt(estado: str, creada: datetime, revisada: datetime | None, inmueble: uuid.UUID | None = None) -> None:
                s.add(Captacion(canal="panel", estado=estado, inmueble_id=inmueble, created_at=creada, revisada_at=revisada,
                                motivo_rechazo="sin fotos" if estado == "rechazada" else None))

            capt("aprobada", _bogota(5), _bogota(7), inmuebles[0])
            capt("rechazada", _bogota(6), _bogota(7))
            capt("en_validacion", _bogota(9), None)
            capt("borrador", _bogota(9), None)
            capt("aprobada", _bogota(1, mes=9), _bogota(2, mes=9), inmuebles[1])
            await s.commit()


async def _tablero(tid: uuid.UUID, mes: str = MES) -> Any:
    from pack_inmobiliario import kpis

    from core.shared.tenant import tenant_scope

    async with tenant_scope(tid):
        return await kpis.tablero(mes)


@pytest.mark.asyncio(loop_scope="session")
async def test_el_tablero_coincide_con_las_cifras_sembradas() -> None:
    tid = await _negocio()
    await _sembrar(tid)
    t = await _tablero(tid)
    k = {x.id: x for x in t.kpis}

    assert list(k) == ["consulta_visita", "busquedas_sin_resultado", "precision", "asistencia", "recaudo_a_tiempo", "mora", "captaciones"]
    assert all(x.definicion for x in t.kpis)
    assert t.mes == MES and t.zona == "America/Bogota"

    # consulta → visita: 1 de 4 perfiles del mes (c2 agendó a los 46 días; c3, antes de que existiera el perfil).
    assert (k["consulta_visita"].valor, k["consulta_visita"].detalle["perfiles"], k["consulta_visita"].detalle["con_visita"]) == (25.0, 4, 1)
    assert k["consulta_visita"].detalle["ventana_abierta"] == 0

    # búsquedas: 2 de 5 sin resultado (la de septiembre no cuenta); 2 relajadas, 1 rescatada. La del `b` sembrada para las
    # recomendaciones (6 resultados) es una sexta del mes.
    bs = k["busquedas_sin_resultado"]
    assert (bs.detalle["busquedas"], bs.detalle["sin_resultado"], bs.detalle["relajadas"], bs.detalle["rescatadas"]) == (6, 2, 2, 1)
    assert bs.valor == 33.3

    # precisión: 3 de 6; visitas calificadas del mes 3 (5, 4, 2) con 2 de 4 o 5.
    pr = k["precision"]
    assert (pr.valor, pr.detalle["mostradas"], pr.detalle["positivas"], pr.detalle["con_respuesta"]) == (50.0, 6, 3, 4)
    assert (pr.detalle["visitas_calificadas"], pr.detalle["visitas_4_o_5"], pr.detalle["visitas_4_o_5_pct"]) == (3, 2, 66.7)

    # asistencia: 5 visitas con inicio en octubre sin cancelar (c1, c2 y c3 realizadas + no asistió + agendada ya pasada).
    a = k["asistencia"]
    assert (a.detalle["agendadas"], a.detalle["realizadas"], a.detalle["no_asistio"]) == (5, 3, 1)
    assert (a.valor, a.detalle["no_show_pct"]) == (60.0, 20.0)

    # recaudo a tiempo: 3 cargos con vencimiento en octubre; 1 a tiempo (a las 23:00 del día del vencimiento), 1 tarde, 1 sin pagar.
    r = k["recaudo_a_tiempo"]
    assert (r.valor, r.detalle["cargos"], r.detalle["a_tiempo"], r.detalle["tarde"], r.detalle["sin_pagar"]) == (33.3, 3, 1, 1, 1)

    # mora: 1 de 2 contratos vigentes; 2 cargos vencidos de 1.500.000 (octubre y noviembre); 10 días.
    m = k["mora"]
    assert m.valor == 3_000_000.0
    assert (m.detalle["contratos_en_mora"], m.detalle["contratos_vigentes"], m.detalle["en_mora_pct"]) == (1, 2, 50.0)
    assert m.detalle["dias_maximo"] == 10

    # captaciones: 1 aprobada en octubre (la de septiembre no); 3 recibidas (no el borrador); 1 rechazada; mediana de 48 h y 24 h.
    c = k["captaciones"]
    assert (c.valor, c.detalle["recibidas"], c.detalle["aprobadas"], c.detalle["rechazadas"]) == (1.0, 3, 1, 1)
    assert c.detalle["mediana_horas_validacion"] == 36.0

    # embudo: 3 oportunidades de octubre (la de septiembre no).
    e = {p.etapa: p for p in t.embudo}
    assert [p.entraron for p in t.embudo] == [3, 2, 1, 1, 0, 0]
    assert (e["contactado"].conversion_pct, e["contactado"].mediana_dias) == (66.7, 2.5)
    assert (e["visita"].conversion_pct, e["visita"].mediana_dias) == (50.0, 2.0)
    assert (e["oferta"].conversion_pct, e["oferta"].mediana_dias) == (100.0, 4.0)
    assert (e["separado"].conversion_pct, e["separado"].mediana_dias) == (0.0, None)


@pytest.mark.asyncio(loop_scope="session")
async def test_otro_negocio_no_suma_y_un_mes_vacio_no_inventa_ceros() -> None:
    a, b = await _negocio(), await _negocio()
    await _sembrar(a)
    vacio = await _tablero(b)
    k = {x.id: x for x in vacio.kpis}
    # Sin base, la proporción es None («—» en el panel), no 0 %.
    assert all(k[i].valor is None for i in ("consulta_visita", "busquedas_sin_resultado", "precision", "asistencia", "recaudo_a_tiempo"))
    assert k["mora"].valor == 0.0 and k["mora"].detalle["contratos_en_mora"] == 0
    assert k["captaciones"].valor == 0.0 and k["captaciones"].detalle["mediana_horas_validacion"] is None
    assert [p.entraron for p in vacio.embudo] == [0] * 6
    # Y el negocio sembrado conserva sus cifras aunque b exista.
    assert {x.id: x for x in (await _tablero(a)).kpis}["busquedas_sin_resultado"].detalle["busquedas"] == 6


@pytest.mark.asyncio(loop_scope="session")
async def test_api_devuelve_el_tablero_con_definiciones_y_valida_el_mes(app_client) -> None:
    tid = await _negocio()
    await _sembrar(tid)
    h = await api_headers(app_client, tid)

    r = await app_client.get(URL, params={"mes": MES}, headers=h)
    assert r.status_code == 200, r.text
    cuerpo = r.json()
    assert cuerpo["mes"] == MES and cuerpo["zona"] == "America/Bogota"
    assert {k["id"] for k in cuerpo["kpis"]} >= {"consulta_visita", "precision", "asistencia", "recaudo_a_tiempo", "mora", "captaciones"}
    assert all(k["definicion"] for k in cuerpo["kpis"]) and cuerpo["embudo"]["definicion"]
    assert [p["etapa"] for p in cuerpo["embudo"]["pasos"]][:2] == ["nuevo", "contactado"]

    por_defecto = await app_client.get(URL, headers=h)  # el mes actual: sin sembrar, pero responde
    assert por_defecto.status_code == 200 and por_defecto.json()["mes"] != MES

    assert (await app_client.get(URL, params={"mes": "2026-13"}, headers=h)).status_code == 422
    assert (await app_client.get(URL, params={"mes": "octubre"}, headers=h)).status_code == 422
    assert (await app_client.get(URL)).status_code in (401, 403)


def test_la_seccion_de_kpis_esta_en_el_menu_y_en_los_permisos() -> None:
    from pack_inmobiliario.module import InmobiliarioModule

    assert "pack_inmobiliario:kpis" in InmobiliarioModule.section_keys
    assert any(m["section_key"] == "pack_inmobiliario:kpis" and m["path"] == "/inmobiliario/kpis" for m in InmobiliarioModule.admin_menu)
