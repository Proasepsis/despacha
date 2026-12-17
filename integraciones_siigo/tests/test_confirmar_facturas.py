"""Al cargar una extracción se pregunta por las facturas de otra franja y por las que ya están en un corte."""
import uuid
from datetime import date, datetime, timezone

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from cortes.models import Corte, Documento
from cortes.servicios.cargar_ingesta import cargar_ingesta, por_confirmar
from cortes.servicios.split import partir_documento
from integraciones_siigo.models import IngestionSiigo
from integraciones_siigo.tests.test_cargar_ingesta import _fila

HOY = date(2026, 12, 17)


def _ingesta(filas, cut="solicitud"):
    cuts = {
        "solicitud": {"nombre": "solicitud", "desde": "2026-12-17", "hasta": "2026-12-17"},
        "corte_2": {"nombre": "corte_2", "desde": "2026-12-17T11:00:00-05:00", "hasta": "2026-12-17T16:00:00-05:00"},
    }
    return IngestionSiigo.objects.create(
        extraction_id=uuid.uuid4(), schema_version="1.2", source="siigo", window_start=HOY, window_end=HOY,
        generated_at=datetime(2026, 12, 17, 16, 19, tzinfo=timezone.utc), raw_sha256="a" * 64, raw_size_bytes=1,
        content_sha256="b" * 64, rows_sha256=uuid.uuid4().hex * 2, row_count=len(filas),
        payload={"rows": filas, "cut": cuts[cut]},
    )


class ConfirmarFacturasTests(TestCase):
    def setUp(self):
        self.usuario = get_user_model().objects.create_user("operador", password="x")
        self.usuario.groups.add(Group.objects.get_or_create(name="facturacion")[0])
        self.client.force_login(self.usuario)
        self.filas = [_fila("58924", 20261217, 103726), _fila("58925", 20261217, 110248)]

    def _post(self, ingesta, numero=2, **extra):
        return self.client.post(reverse("cargar_corte"), {
            "formato_origen": "API_SIIGO", "ingestion": ingesta.pk, "numero_corte": numero, **extra,
        })

    def _pendientes(self, ingesta, numero=2, **kw):
        return {p["factura"]: p for p in por_confirmar(ingesta, numero, **kw)}

    def _facturas(self):
        return sorted(Corte.objects.latest("pk").documentos.values_list("factura", flat=True))

    def test_pregunta_antes_de_crear_el_corte(self):
        r = self._post(_ingesta(self.filas))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "58925")
        self.assertContains(r, "11:02")
        self.assertEqual(Corte.objects.count(), 0)

    def test_incluir_o_no_incluir(self):
        ingesta = _ingesta(self.filas)
        token = self._pendientes(ingesta)["58925"]["token"]
        self._post(ingesta, visto=[token], incluir=[token])
        self.assertEqual(self._facturas(), ["58924", "58925"])

        Corte.objects.all().delete()
        self._post(ingesta, visto=[token])
        self.assertEqual(self._facturas(), ["58924"])

    def test_sin_nada_que_preguntar_carga_directo(self):
        self.assertEqual(self._post(_ingesta(self.filas[:1])).status_code, 302)
        self.assertEqual(self._facturas(), ["58924"])

    def test_la_incluida_en_la_manana_no_se_repite_en_la_tarde(self):
        manana = _ingesta(self.filas)
        token = self._pendientes(manana)["58925"]["token"]
        self._post(manana, visto=[token], incluir=[token])

        for cut in ("solicitud", "corte_2"):
            tarde = _ingesta([_fila("58925", 20261217, 110248), _fila("58930", 20261217, 140000)], cut=cut)
            p = self._pendientes(tarde, 1)["58925"]
            self.assertEqual((p["motivo"], p["marcada"], p["cambio"]), ("cargada", False, False))
            self.assertIn("Corte 2 del 17/12, sin generar", p["cortes"])
        self._post(tarde, 1, visto=[p["token"]])
        self.assertEqual(self._facturas(), ["58930"])

    def test_otra_franja_y_ya_cargada_no_se_menciona(self):
        cargar_ingesta(_ingesta(self.filas[:1]), self.usuario, numero_corte=2)
        self.assertEqual(list(self._pendientes(_ingesta(self.filas), 1)), [])

    def test_avisa_si_cambiaron_las_lineas(self):
        cargar_ingesta(_ingesta(self.filas[:1]), self.usuario, numero_corte=2)
        otra = _ingesta([self.filas[0], {**self.filas[0], "cantidad": 3}])
        for numero in (1, 2):
            self.assertTrue(self._pendientes(otra, numero)["58924"]["cambio"])

    def test_partida_no_cuenta_como_cambio(self):
        filas = [self.filas[0], {**self.filas[0], "cantidad": 3}]
        corte, _ = cargar_ingesta(_ingesta(filas), self.usuario, numero_corte=2)
        doc = corte.documentos.get()
        partir_documento(doc, [doc.lineas.first().pk], self.usuario)
        self.assertFalse(self._pendientes(_ingesta(filas))["58924"]["cambio"])

    def test_borrada_de_un_corte_vuelve_a_estar_pendiente(self):
        corte, _ = cargar_ingesta(_ingesta(self.filas), self.usuario, numero_corte=1)
        self.assertEqual(self._pendientes(_ingesta(self.filas), 1)["58925"]["motivo"], "cargada")
        corte.documentos.all().delete()
        self.assertEqual(self._pendientes(_ingesta(self.filas), 1)["58924"]["motivo"], "franja")

    def test_mismo_numero_de_otro_tipo_o_serie_no_cuenta(self):
        def traslado(codigo):
            return {**_fila("700", 20261217, 90000), "tipo_comprobante": "T", "codigo_comprobante": codigo}
        cargar_ingesta(_ingesta([traslado("010")]), self.usuario, numero_corte=2)
        self.assertEqual(self._pendientes(_ingesta([traslado("025"), _fila("700", 20261217, 90000)])), {})

    def test_si_otra_persona_la_cargo_mientras_tanto_vuelve_a_preguntar(self):
        ingesta = _ingesta(self.filas)
        token = self._pendientes(ingesta)["58925"]["token"]
        cargar_ingesta(_ingesta(self.filas[1:]), self.usuario, numero_corte=1)
        otra = _ingesta([_fila("58924", 20261217, 103726), {**self.filas[1], "cantidad": 3}])
        r = self._post(otra, visto=[token], incluir=[token])
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Corte.objects.count(), 1)

    def test_dia_completo_no_pregunta_por_franja_y_se_conserva_en_la_pregunta(self):
        self.assertEqual(self._pendientes(_ingesta(self.filas), dia_completo=True), {})
        cargar_ingesta(_ingesta(self.filas[:1]), self.usuario, numero_corte=2)
        r = self._post(_ingesta(self.filas), 1, dia_completo="on", es_adicional="on")
        self.assertRegex(r.content.decode(), r'name="dia_completo"[^>]*checked')
        self.assertRegex(r.content.decode(), r'name="es_adicional"[^>]*checked')

    def test_sugerir_adicional_conserva_lo_elegido(self):
        cargar_ingesta(_ingesta(self.filas[:1]), self.usuario, numero_corte=2)
        ingesta = _ingesta([_fila("58926", 20261217, 100000), self.filas[1]])
        token = self._pendientes(ingesta)["58925"]["token"]
        r = self._post(ingesta, visto=[token])
        self.assertTrue(r.context["sugerir_adicional"])
        self.assertFalse(r.context["por_confirmar"][0]["marcada"])

    def test_si_no_queda_ninguna_no_crea_corte(self):
        ingesta = _ingesta(self.filas[1:])
        token = self._pendientes(ingesta)["58925"]["token"]
        self.assertEqual(self._post(ingesta, visto=[token]).status_code, 200)
        self.assertEqual(Documento.objects.count(), 0)
