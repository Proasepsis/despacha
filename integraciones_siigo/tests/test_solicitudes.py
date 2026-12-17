import hashlib
import json
import uuid
from datetime import date, timedelta

from django.contrib.auth.models import Group, User
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from integraciones_siigo import solicitudes
from integraciones_siigo.models import FilaSiigo, IngestionSiigo, SolicitudExtraccion

TOKEN = "test-token"
con_token = override_settings(SIIGO_INGEST_TOKEN_SHA256=hashlib.sha256(TOKEN.encode()).hexdigest())
AUTH = {"HTTP_AUTHORIZATION": f"Bearer {TOKEN}"}
HOY = timezone.localdate()


def fila(num, seq, dia=date(2026, 9, 30), tipo="F"):
    return {
        "tipo_comprobante": tipo, "codigo_comprobante": "1", "numero_documento": num,
        "secuencia": seq, "anio_documento": dia.year, "mes_documento": dia.month,
        "dia_documento": dia.day,
    }


def payload(rows, schema="1.2", cut=None, solicitud_id=None):
    p = {
        "schema_version": schema, "extraction_id": str(uuid.uuid4()), "source": "siigo",
        "window": {"start_date": "2026-09-30", "end_date": "2026-09-30"},
        "generated_at": "2026-10-01T12:00:00Z",
        "raw_file": {"name": "r.xlsx", "sha256": "a" * 64, "size_bytes": 1},
        "row_count": len(rows), "rows": rows,
        "rows_sha256": hashlib.sha256(
            json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode()
        ).hexdigest(),
    }
    if cut:
        p["cut"] = cut
    if solicitud_id:
        p["solicitud_id"] = str(solicitud_id)
    return p


def cut_solicitud(desde="2026-09-30", hasta="2026-09-30"):
    return {"nombre": "solicitud", "criterio": "dia_completo_por_fecha_documento", "desde": desde, "hasta": hasta}


class Base:
    def post_ingesta(self, p):
        body = json.dumps(p, separators=(",", ":")).encode()
        return self.client.post(
            reverse("siigo-ingestion"), data=body, content_type="application/json",
            HTTP_IDEMPOTENCY_KEY=p["extraction_id"],
            HTTP_X_CONTENT_SHA256=hashlib.sha256(body).hexdigest(), **AUTH,
        )

    def tomar(self):
        return self.client.post(reverse("siigo-solicitud-tomar"), **AUTH)

    def estado(self, sid, **body):
        return self.client.post(
            reverse("siigo-solicitud-estado", args=[sid]), data=json.dumps(body),
            content_type="application/json", **AUTH,
        )

    def nueva(self, ini=date(2026, 9, 30), fin=date(2026, 9, 30)):
        return SolicitudExtraccion.objects.create(fecha_inicio=ini, fecha_fin=fin)


@con_token
class TomarTests(Base, TestCase):
    def test_sin_pendientes_204(self):
        r = self.tomar()
        self.assertEqual(r.status_code, 204)
        self.assertEqual(r.content, b"")

    def test_requiere_token(self):
        self.assertEqual(self.client.post(reverse("siigo-solicitud-tomar")).status_code, 401)

    def test_toma_la_mas_antigua_y_cuenta_intento(self):
        vieja, _ = self.nueva(), self.nueva(date(2026, 9, 1), date(2026, 9, 2))
        r = self.tomar()
        self.assertEqual(r.json(), {
            "solicitud_id": str(vieja.solicitud_id), "fecha_inicio": "2026-09-30", "fecha_fin": "2026-09-30",
        })
        vieja.refresh_from_db()
        self.assertEqual((vieja.estado, vieja.intentos), ("tomada", 1))
        self.assertIsNotNone(vieja.tomada_en)

    def test_no_entrega_la_misma_dos_veces(self):
        self.nueva()
        self.assertEqual(self.tomar().status_code, 200)
        self.assertEqual(self.tomar().status_code, 204)

    def test_segunda_llamada_pierde_la_carrera(self):
        # El UPDATE condicional afecta 0 filas si otra llamada ya la tomó: se pasa a la siguiente
        a, b = self.nueva(), self.nueva(date(2026, 9, 29), date(2026, 9, 29))
        real = SolicitudExtraccion.objects.filter
        llamado = []

        def filter_con_carrera(*args, **kw):
            if kw.get("pk") == a.pk and not llamado:
                llamado.append(1)
                SolicitudExtraccion.objects.filter(pk=a.pk).update(estado="tomada")  # otro agente la ganó
            return real(*args, **kw)

        from unittest import mock
        with mock.patch.object(SolicitudExtraccion.objects, "filter", side_effect=filter_con_carrera):
            tomada = solicitudes.tomar_siguiente()
        self.assertEqual(tomada.pk, b.pk)

    def test_tomada_vencida_vuelve_a_pendiente(self):
        s = self.nueva()
        self.tomar()
        SolicitudExtraccion.objects.filter(pk=s.pk).update(tomada_en=timezone.now() - timedelta(minutes=21))
        self.assertEqual(self.tomar().json()["solicitud_id"], str(s.solicitud_id))
        s.refresh_from_db()
        self.assertEqual(s.intentos, 2)

    def test_tomada_reciente_no_vence(self):
        self.nueva()
        self.tomar()
        SolicitudExtraccion.objects.update(tomada_en=timezone.now() - timedelta(minutes=19))
        self.assertEqual(self.tomar().status_code, 204)

    def test_tercer_vencimiento_falla(self):
        s = self.nueva()
        SolicitudExtraccion.objects.filter(pk=s.pk).update(
            estado="tomada", intentos=3, tomada_en=timezone.now() - timedelta(minutes=30)
        )
        self.assertEqual(self.tomar().status_code, 204)
        s.refresh_from_db()
        self.assertEqual((s.estado, s.error), ("fallida", "sin respuesta del agente"))


@con_token
class LongPollTests(Base, TestCase):
    def test_sin_espera_responde_al_instante(self):
        from unittest import mock
        with mock.patch("integraciones_siigo.solicitudes.time.sleep") as dormir:
            self.assertEqual(self.tomar().status_code, 204)
        dormir.assert_not_called()

    def test_con_pendiente_no_espera(self):
        from unittest import mock
        self.nueva()
        with mock.patch("integraciones_siigo.solicitudes.time.sleep") as dormir:
            r = self.client.post(reverse("siigo-solicitud-tomar") + "?espera=25", **AUTH)
        self.assertEqual(r.status_code, 200)
        dormir.assert_not_called()

    def test_espera_y_toma_la_que_llega_mientras_tanto(self):
        from unittest import mock
        creada = []

        def llega_una(_):
            creada.append(self.nueva())

        with mock.patch("integraciones_siigo.solicitudes.time.sleep", side_effect=llega_una):
            r = self.client.post(reverse("siigo-solicitud-tomar") + "?espera=25", **AUTH)
        self.assertEqual(r.json()["solicitud_id"], str(creada[0].solicitud_id))

    def test_espera_vence_con_204(self):
        r = self.client.post(reverse("siigo-solicitud-tomar") + "?espera=1", **AUTH)
        self.assertEqual(r.status_code, 204)

    def test_espera_se_acota_a_30(self):
        from unittest import mock
        reloj = iter([0, 0, 31])
        with mock.patch("integraciones_siigo.solicitudes.time.monotonic", side_effect=lambda: next(reloj)), \
             mock.patch("integraciones_siigo.solicitudes.time.sleep"):
            self.assertIsNone(solicitudes.tomar_esperando(9999))

    def test_espera_invalida_400(self):
        r = self.client.post(reverse("siigo-solicitud-tomar") + "?espera=abc", **AUTH)
        self.assertEqual(r.status_code, 400)


class ConcurrenciaTests(Base, TransactionTestCase):
    def test_hilos_no_toman_la_misma(self):
        import threading
        if connection.vendor == "sqlite":
            self.skipTest("SQLite en memoria no soporta conexiones concurrentes; cubierto por test_segunda_llamada_pierde_la_carrera")
        for i in range(3):
            self.nueva(date(2026, 9, 1 + i), date(2026, 9, 1 + i))
        ids, lock = [], threading.Lock()

        def tomar():
            s = solicitudes.tomar_siguiente()
            with lock:
                ids.append(s and s.pk)
            connection.close()

        hilos = [threading.Thread(target=tomar) for _ in range(3)]
        [h.start() for h in hilos]
        [h.join() for h in hilos]
        self.assertEqual(len(set(ids)), 3)


@con_token
class IngestaSolicitudTests(Base, TestCase):
    def enviar(self, rows, s, **kw):
        return self.post_ingesta(payload(rows, cut=cut_solicitud(), solicitud_id=s.solicitud_id, **kw))

    def test_acepta_schema_11_y_12(self):
        cut11 = {"nombre": "corte_1", "desde": "2026-09-30T00:00:00-05:00", "hasta": "2026-09-30T11:00:00-05:00"}
        self.assertEqual(self.post_ingesta(payload([{"a": 1}], schema="1.1", cut=cut11)).status_code, 202)
        self.assertEqual(self.post_ingesta(payload([fila("1", "1")], schema="1.2", cut=cut11)).status_code, 202)

    def test_12_exige_campos_nuevos(self):
        r = self.post_ingesta(payload([{"tipo_comprobante": "F"}], schema="1.2"))
        self.assertEqual(r.status_code, 400)

    def test_schema_desconocido(self):
        self.assertEqual(self.post_ingesta(payload([], schema="1.3")).status_code, 400)

    def test_solicitud_requiere_12(self):
        s = self.nueva(); self.tomar()
        r = self.post_ingesta(payload([], schema="1.1", cut=cut_solicitud(), solicitud_id=s.solicitud_id))
        self.assertEqual(r.status_code, 400)

    def test_solicitud_inexistente_404(self):
        r = self.post_ingesta(payload([fila("1", "1")], cut=cut_solicitud(), solicitud_id=uuid.uuid4()))
        self.assertEqual(r.status_code, 404)

    def test_solicitud_no_tomada_409(self):
        s = self.nueva()
        self.assertEqual(self.enviar([fila("1", "1")], s).status_code, 409)
        self.assertEqual(IngestionSiigo.objects.count(), 0)

    def test_cut_distinto_a_la_solicitud_400(self):
        s = self.nueva(); self.tomar()
        r = self.post_ingesta(payload([fila("1", "1")], cut=cut_solicitud("2026-09-29", "2026-09-30"), solicitud_id=s.solicitud_id))
        self.assertEqual(r.status_code, 400)

    def test_guarda_filas_y_vincula(self):
        s = self.nueva(); self.tomar()
        r = self.enviar([fila("56651", "1"), fila("56651", "2")], s)
        self.assertEqual(r.status_code, 202)
        self.assertEqual(FilaSiigo.objects.count(), 2)
        self.assertEqual(IngestionSiigo.objects.get().solicitud, s)

    def test_reemplaza_no_suma(self):
        s1 = self.nueva(); self.tomar()
        self.enviar([fila("56651", str(i)) for i in range(1, 4)], s1)
        self.estado(s1.solicitud_id, estado="completada", extraction_id=None, row_count=None, error=None)
        s2 = self.nueva(); self.tomar()
        self.enviar([fila("56651", "1"), fila("56651", "9")], s2)
        self.assertEqual(
            sorted(FilaSiigo.objects.values_list("secuencia", flat=True)), ["1", "9"]
        )

    def test_secuencia_repetida_dentro_de_un_documento(self):
        # F-001-56647 llegó en producción con la secuencia 5 repetida: debe guardarse completo
        s1 = self.nueva(); self.tomar()
        self.assertEqual(self.enviar([fila("56647", "5"), fila("56647", "5"), fila("56647", "6")], s1).status_code, 202)
        self.assertEqual(
            list(FilaSiigo.objects.order_by("orden").values_list("secuencia", "orden")), [("5", 0), ("5", 1), ("6", 2)]
        )
        self.estado(s1.solicitud_id, estado="completada")
        s2 = self.nueva(); self.tomar()
        self.assertEqual(self.enviar([fila("56647", "5"), fila("56647", "5")], s2).status_code, 202)
        self.assertEqual(FilaSiigo.objects.count(), 2)  # reemplaza, no suma

    def test_marca_ausentes_sin_borrar(self):
        s1 = self.nueva(); self.tomar()
        self.enviar([fila("1", "1"), fila("2", "1")], s1)
        self.estado(s1.solicitud_id, estado="completada")
        s2 = self.nueva(); self.tomar()
        self.enviar([fila("1", "1")], s2)
        self.assertFalse(FilaSiigo.objects.get(numero_documento="1").no_presente_en_siigo)
        self.assertTrue(FilaSiigo.objects.get(numero_documento="2").no_presente_en_siigo)

    def test_ausentes_solo_dentro_del_rango(self):
        FilaSiigo.objects.create(
            tipo_comprobante="F", codigo_comprobante="1", numero_documento="OTRO", secuencia="1",
            fecha_documento=date(2026, 8, 1), fila={}, ingestion=IngestionSiigo.objects.create(
                extraction_id=uuid.uuid4(), schema_version="1.2", source="siigo", window_start=HOY,
                window_end=HOY, generated_at=timezone.now(), raw_sha256="a", raw_size_bytes=1,
                content_sha256="a", rows_sha256="a", row_count=0, payload={},
            ),
        )
        s = self.nueva(); self.tomar()
        self.enviar([fila("1", "1")], s)
        self.assertFalse(FilaSiigo.objects.get(numero_documento="OTRO").no_presente_en_siigo)

    def test_mismo_numero_distinto_tipo_son_documentos_distintos(self):
        s = self.nueva(); self.tomar()
        self.enviar([fila("603", "1", tipo="F"), fila("603", "1", tipo="T")], s)
        self.assertEqual(FilaSiigo.objects.count(), 2)

    def test_reintento_idempotente_tras_completar(self):
        s = self.nueva(); self.tomar()
        p = payload([fila("1", "1")], cut=cut_solicitud(), solicitud_id=s.solicitud_id)
        self.assertEqual(self.post_ingesta(p).status_code, 202)
        self.estado(s.solicitud_id, estado="completada")
        r = self.post_ingesta(p)
        self.assertEqual((r.status_code, r.json()["status"]), (200, "duplicate"))


@con_token
class EstadoTests(Base, TestCase):
    def test_404(self):
        self.assertEqual(self.estado(uuid.uuid4(), estado="fallida", error="x").status_code, 404)

    def test_409_si_no_esta_tomada(self):
        s = self.nueva()
        self.assertEqual(self.estado(s.solicitud_id, estado="fallida", error="x").status_code, 409)

    def test_409_si_ya_tiene_estado_final(self):
        s = self.nueva(); self.tomar()
        self.estado(s.solicitud_id, estado="fallida", error="x")
        self.assertEqual(self.estado(s.solicitud_id, estado="fallida", error="y").status_code, 409)

    def test_completada_sin_ingesta_409(self):
        s = self.nueva(); self.tomar()
        r = self.estado(s.solicitud_id, estado="completada", extraction_id=None, row_count=0, error=None)
        self.assertEqual(r.status_code, 409)
        s.refresh_from_db()
        self.assertEqual(s.estado, "tomada")

    def test_completada_con_ingesta(self):
        s = self.nueva(); self.tomar()
        p = payload([fila("1", "1")], cut=cut_solicitud(), solicitud_id=s.solicitud_id)
        self.post_ingesta(p)
        r = self.estado(s.solicitud_id, estado="completada", extraction_id=p["extraction_id"], row_count=1, error=None)
        self.assertEqual(r.json(), {"solicitud_id": str(s.solicitud_id), "estado": "completada"})
        s.refresh_from_db()
        self.assertEqual((s.row_count, s.completada_en is not None), (1, True))

    def test_completada_con_extraction_ajena_409(self):
        s = self.nueva(); self.tomar()
        self.post_ingesta(payload([fila("1", "1")], cut=cut_solicitud(), solicitud_id=s.solicitud_id))
        r = self.estado(s.solicitud_id, estado="completada", extraction_id=str(uuid.uuid4()))
        self.assertEqual(r.status_code, 409)

    def test_completada_guarda_cuantos_documentos_aplican(self):
        s = self.nueva(); self.tomar()
        p = payload([fila_valida("1", "1"), fila_valida("1", "2"), fila_valida("2", "1"), fila("3", "1")],
                    cut=cut_solicitud(), solicitud_id=s.solicitud_id)
        self.post_ingesta(p)
        self.estado(s.solicitud_id, estado="completada", extraction_id=p["extraction_id"])
        s.refresh_from_db()
        self.assertEqual((s.row_count, s.documentos), (4, 2))  # el documento 3 no pasa los filtros

    def test_completada_sin_documentos_aplicables_lo_dice(self):
        s = self.nueva(); self.tomar()
        p = payload([fila("1", "1")], cut=cut_solicitud(), solicitud_id=s.solicitud_id)
        self.post_ingesta(p)
        self.estado(s.solicitud_id, estado="completada")
        s.refresh_from_db()
        self.assertEqual(s.documentos, 0)

    def test_fallida_guarda_error(self):
        s = self.nueva(); self.tomar()
        self.assertEqual(self.estado(s.solicitud_id, estado="fallida", error="GETMOV falló").status_code, 200)
        s.refresh_from_db()
        self.assertEqual((s.estado, s.error), ("fallida", "GETMOV falló"))

    def test_estado_invalido_400(self):
        s = self.nueva(); self.tomar()
        self.assertEqual(self.estado(s.solicitud_id, estado="pendiente").status_code, 400)


class CrearSolicitudTests(TestCase):
    def test_validaciones(self):
        u = None
        malos = [
            (date(2026, 9, 30), date(2026, 9, 29)),
            (date(2025, 12, 31), date(2026, 1, 1)),
            (date(2026, 1, 1), date(2026, 2, 2)),
            (HOY, HOY + timedelta(days=1)),
        ]
        for ini, fin in malos:
            with self.assertRaises(ValueError, msg=(ini, fin)):
                solicitudes.crear_solicitud(ini, fin, u)
        self.assertEqual(SolicitudExtraccion.objects.count(), 0)
        solicitudes.crear_solicitud(date(2026, 1, 1), date(2026, 1, 31), u)
        self.assertEqual(SolicitudExtraccion.objects.get().estado, "pendiente")


class IdempotenciaTests(TestCase):
    def test_mismo_rango_en_curso_no_se_duplica(self):
        solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)
        with self.assertRaises(solicitudes.SolicitudEnCurso):
            solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)
        self.assertEqual(SolicitudExtraccion.objects.count(), 1)

    def test_tomada_tambien_bloquea(self):
        s = solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)
        solicitudes.tomar_siguiente()
        with self.assertRaises(solicitudes.SolicitudEnCurso):
            solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)

    def test_terminada_permite_volver_a_pedir(self):
        s = solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)
        SolicitudExtraccion.objects.filter(pk=s.pk).update(estado="completada")
        solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)
        self.assertEqual(SolicitudExtraccion.objects.count(), 2)

    def test_otro_rango_si_se_puede(self):
        solicitudes.crear_solicitud(date(2026, 9, 30), date(2026, 9, 30), None)
        solicitudes.crear_solicitud(date(2026, 9, 29), date(2026, 9, 29), None)
        self.assertEqual(SolicitudExtraccion.objects.count(), 2)

    def test_la_base_de_datos_tambien_lo_impide(self):
        from django.db import IntegrityError, transaction
        SolicitudExtraccion.objects.create(fecha_inicio=date(2026, 9, 30), fecha_fin=date(2026, 9, 30))
        with self.assertRaises(IntegrityError), transaction.atomic():
            SolicitudExtraccion.objects.create(fecha_inicio=date(2026, 9, 30), fecha_fin=date(2026, 9, 30))


class PantallaTests(TestCase):
    """La solicitud se pide dentro de Cargar archivo → SIIGO API; no hay pantalla aparte."""

    def setUp(self):
        self.url = reverse("cargar_corte")
        self.datos = {"accion": "solicitar", "fecha_inicio": "2026-09-30", "fecha_fin": "2026-09-30"}
        self.admin = User.objects.create_user("adm", password="x")
        self.admin.groups.add(Group.objects.get_or_create(name="admin")[0])

    def test_ya_no_hay_pantalla_ni_pestana_aparte(self):
        from django.urls import NoReverseMatch
        with self.assertRaises(NoReverseMatch):
            reverse("siigo-solicitudes")
        self.client.force_login(self.admin)
        self.assertNotContains(self.client.get(reverse("lista_cortes")), "Solicitudes SIIGO")

    def test_facturacion_puede_pedir(self):
        fac = User.objects.create_user("fac", password="x")
        fac.groups.add(Group.objects.get_or_create(name="facturacion")[0])
        self.client.force_login(fac)
        r = self.client.post(self.url, self.datos)
        self.assertRedirects(r, f"{self.url}?formato=API_SIIGO", fetch_redirect_response=False)
        self.assertEqual(SolicitudExtraccion.objects.get().creada_por, fac)

    def test_almacenamiento_no_puede(self):
        alm = User.objects.create_user("alm", password="x")
        alm.groups.add(Group.objects.get_or_create(name="almacenamiento")[0])
        self.client.force_login(alm)
        self.assertEqual(self.client.post(self.url, self.datos).status_code, 403)
        self.assertEqual(SolicitudExtraccion.objects.count(), 0)

    def test_crear_y_ver_en_la_lista(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, self.datos)
        r = self.client.get(self.url, {"formato": "API_SIIGO"})
        self.assertContains(r, "Pedir a SIIGO")
        self.assertContains(r, "30/09/2026")
        self.assertContains(r, "adm")
        self.assertContains(r, 'value="API_SIIGO" selected')

    def test_el_estado_se_consulta_sin_recargar(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, self.datos)
        r = self.client.get(reverse("solicitudes_estado"))
        self.assertEqual(r.status_code, 200)
        [s] = r.json()["solicitudes"]
        self.assertEqual(
            (s["rango"], s["estado"], s["estado_texto"], s["pedida_por"], s["filas"], s["error"]),
            ("30/09/2026", "pendiente", "Pendiente", "adm", None, ""),
        )
        SolicitudExtraccion.objects.update(estado="completada", row_count=7)
        [s] = self.client.get(reverse("solicitudes_estado")).json()["solicitudes"]
        self.assertEqual((s["estado"], s["filas"], s["documentos"]), ("completada", 7, None))

    def test_la_tabla_avisa_cuando_no_hay_documentos_para_despacha(self):
        self.client.force_login(self.admin)
        SolicitudExtraccion.objects.create(
            fecha_inicio=date(2026, 10, 1), fecha_fin=date(2026, 10, 1), creada_por=self.admin,
            estado="completada", row_count=111, documentos=0,
        )
        self.assertContains(self.client.get(self.url, {"formato": "API_SIIGO"}), "Sin documentos para Despacha")

    def test_la_pantalla_trae_el_sondeo_y_ya_no_recarga_la_pagina(self):
        self.client.force_login(self.admin)
        r = self.client.get(self.url, {"formato": "API_SIIGO"})
        self.assertContains(r, reverse("solicitudes_estado"))
        self.assertContains(r, "solicitudes-body")
        self.assertNotContains(r, "window.location.href")

    def test_estado_solo_para_facturacion_y_admin(self):
        self.assertEqual(self.client.get(reverse("solicitudes_estado")).status_code, 403)  # endpoint JSON: sin sesión no redirige
        alm = User.objects.create_user("alm", password="x")
        alm.groups.add(Group.objects.get_or_create(name="almacenamiento")[0])
        self.client.force_login(alm)
        self.assertEqual(self.client.get(reverse("solicitudes_estado")).status_code, 403)

    def test_doble_envio_no_duplica_y_avisa(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, self.datos)
        r = self.client.post(self.url, self.datos)
        self.assertContains(r, "Ya hay una solicitud pendiente")
        self.assertEqual(SolicitudExtraccion.objects.count(), 1)

    def test_rango_invalido_no_crea(self):
        self.client.force_login(self.admin)
        r = self.client.post(self.url, {**self.datos, "fecha_fin": "2026-09-01"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(SolicitudExtraccion.objects.count(), 0)


def fila_valida(num, seq, dia=date(2026, 9, 30)):
    """Fila que Despacha acepta: F-1, cuenta 14, crédito, bodega 400 ubicación 5."""
    return {
        **fila(num, seq, dia),
        "cuenta_contable": "14350501", "debito_credito": "C", "codigo_bodega": "400",
        "codigo_ubicacion": "5", "linea_producto": "1", "grupo_producto": "2", "codigo_producto": "3",
        "lote": "L1", "cantidad": 2, "descripcion_secuencia": "PRODUCTO", "nit": "900", "codigo_ciudad": "1",
    }


@con_token
class CargaDeSolicitudTests(Base, TestCase):
    def setUp(self):
        self.user = User.objects.create_user("fac", password="x")

    def completar(self, rows, ini=date(2026, 9, 30), fin=date(2026, 9, 30)):
        s = SolicitudExtraccion.objects.create(fecha_inicio=ini, fecha_fin=fin, creada_por=self.user)
        self.tomar()
        p = payload(rows, cut=cut_solicitud(str(ini), str(fin)), solicitud_id=s.solicitud_id)
        self.assertEqual(self.post_ingesta(p).status_code, 202)
        r = self.estado(s.solicitud_id, estado="completada", extraction_id=p["extraction_id"])
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        return s

    def test_completar_una_solicitud_no_crea_cortes(self):
        from cortes.models import Corte
        s = self.completar([fila_valida("1", "1")])
        self.assertEqual((s.estado, s.error, Corte.objects.count()), ("completada", "", 0))

    def _ingesta_con_horas(self):
        filas = [
            {**fila_valida("1", "1"), "fecha_actualizacion": "20260930", "hora_actualizacion": "123000"},  # Corte 1
            {**fila_valida("2", "1"), "fecha_actualizacion": "20260930", "hora_actualizacion": "083000"},  # Corte 2
            fila_valida("3", "1"),  # sin hora: entra en cualquiera
        ]
        self.completar(filas)
        return IngestionSiigo.objects.get()

    def test_se_carga_a_mano_con_los_documentos_de_la_franja(self):
        from cortes.models import Corte
        from cortes.servicios.cargar_ingesta import cargar_ingesta
        ingesta = self._ingesta_con_horas()
        corte, _ = cargar_ingesta(ingesta, usuario=self.user, numero_corte=1)
        self.assertEqual((corte.fecha, corte.numero_corte, corte.display_corte), (date(2026, 9, 30), 1, "Corte 1"))
        self.assertEqual(sorted(corte.documentos.values_list("factura", flat=True)), ["1", "3"])
        self.assertEqual(Corte.objects.count(), 1)  # la solicitud no crea cortes sola

    def test_dia_completo_trae_todo_sin_filtrar_la_franja(self):
        from cortes.servicios.cargar_ingesta import cargar_ingesta
        ingesta = self._ingesta_con_horas()
        corte, _ = cargar_ingesta(ingesta, usuario=self.user, numero_corte=1, dia_completo=True)
        self.assertEqual(sorted(corte.documentos.values_list("factura", flat=True)), ["1", "2", "3"])

    def test_dia_completo_y_por_franja_no_se_confunden_como_duplicado(self):
        from cortes.servicios.cargar_ingesta import cargar_ingesta
        ingesta = self._ingesta_con_horas()
        cargar_ingesta(ingesta, usuario=self.user, numero_corte=1)
        corte, _ = cargar_ingesta(ingesta, usuario=self.user, numero_corte=1, es_adicional=True, dia_completo=True)
        self.assertEqual(corte.documentos.count(), 3)

    def test_la_vista_acepta_dia_completo(self):
        from cortes.models import Corte
        ingesta = self._ingesta_con_horas()
        self.user.groups.add(Group.objects.get_or_create(name="facturacion")[0])
        self.client.force_login(self.user)
        r = self.client.post(reverse("cargar_corte"), {
            "formato_origen": "API_SIIGO", "ingestion": ingesta.pk, "numero_corte": "1", "dia_completo": "on",
        })
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Corte.objects.get().documentos.count(), 3)

    def test_la_misma_foto_se_carga_como_corte_1_y_como_corte_2(self):
        from cortes.servicios.cargar_ingesta import cargar_ingesta
        ingesta = self._ingesta_con_horas()
        cargar_ingesta(ingesta, usuario=self.user, numero_corte=1)
        corte2, _ = cargar_ingesta(ingesta, usuario=self.user, numero_corte=2)
        self.assertEqual(sorted(corte2.documentos.values_list("factura", flat=True)), ["2", "3"])

    def test_no_se_carga_dos_veces_el_mismo_corte(self):
        from cortes.servicios.cargar import ErrorDuplicado, ErrorSugerirAdicional
        from cortes.servicios.cargar_ingesta import cargar_ingesta
        ingesta = self._ingesta_con_horas()
        cargar_ingesta(ingesta, usuario=self.user, numero_corte=1)
        with self.assertRaises((ErrorDuplicado, ErrorSugerirAdicional)):
            cargar_ingesta(ingesta, usuario=self.user, numero_corte=1)

    def test_el_formulario_la_ofrece_con_quien_la_pidio(self):
        from cortes.forms import CargarCorteForm
        self._ingesta_con_horas()
        etiqueta = CargarCorteForm().fields["ingestion"].label_from_instance(IngestionSiigo.objects.get())
        self.assertIn("Solicitud del 30/09", etiqueta)
        self.assertIn("pedida por fac", etiqueta)

    def test_la_vista_de_carga_acepta_la_extraccion_de_una_solicitud(self):
        from cortes.models import Corte
        ingesta = self._ingesta_con_horas()
        grupo = Group.objects.get_or_create(name="facturacion")[0]
        self.user.groups.add(grupo)
        self.client.force_login(self.user)
        datos = {"formato_origen": "API_SIIGO", "ingestion": ingesta.pk, "numero_corte": "1"}
        r = self.client.post(reverse("cargar_corte"), datos)  # pregunta por las de otra franja
        self.assertFalse(Corte.objects.exists())
        datos["visto"] = [p["token"] for p in r.context["por_confirmar"]]
        r = self.client.post(reverse("cargar_corte"), datos)
        self.assertEqual(r.status_code, 302)
        self.assertTrue(Corte.objects.filter(numero_corte=1, fecha=date(2026, 9, 30)).exists())
