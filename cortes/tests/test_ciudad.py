from datetime import date

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from core.adaptadores.api_siigo.convertir import filas_a_documentos_internos
from cortes.models import Corte, Documento
from cortes.servicios.generar_archivo import ciudad_salida
from cortes.servicios.procesar import procesar_documentos_internos
from cortes.servicios.split import partir_documento
from integraciones_siigo.tests.test_cargar_ingesta import _fila
from productos.models import Ciudad


class CiudadTest(TestCase):
    def setUp(self):
        self.usuario = User.objects.create_user("fac", password="x")
        self.usuario.groups.add(Group.objects.get_or_create(name="facturacion")[0])
        self.corte = Corte.objects.create(
            archivo="x", hash_sha256="c" * 64, usuario_carga=self.usuario,
            fecha=date(2026, 12, 17), numero_corte=2, estado="en_revision",
        )

    def test_ciudad_sin_hoja_propia_sale_en_la_ciudad_por_defecto(self):
        ciudad = Ciudad.objects.create(codigo="0320", nombre="Sogamoso")
        doc = Documento(corte=self.corte, factura="58911", ciudad=ciudad)
        self.assertEqual(ciudad_salida(doc, {"ciudad_default": "BOGOTA"}), "BOGOTA")

    def test_guarda_el_codigo_de_la_factura_aunque_no_este_en_el_maestro(self):
        filas = [{**_fila("58911"), "codigo_ciudad": "0320", "cantidad": n} for n in (1, 2)]
        procesar_documentos_internos(self.corte, filas_a_documentos_internos(filas))
        doc = self.corte.documentos.get()
        self.assertEqual((doc.codigo_ciudad, doc.ciudad), ("0320", None))
        hijo = partir_documento(doc, [doc.lineas.first().pk], self.usuario)
        self.assertEqual(hijo.codigo_ciudad, "0320")

    def test_el_detalle_muestra_la_ciudad_de_la_factura(self):
        Ciudad.objects.create(codigo="0320", nombre="Sogamoso")
        for factura, codigo in (("1", "0320"), ("2", "0254"), ("3", "0000"), ("4", "")):
            Documento.objects.create(corte=self.corte, factura=factura, codigo_ciudad=codigo)
        self.client.force_login(self.usuario)
        r = self.client.get(reverse("detalle_corte", args=[self.corte.pk]))
        self.assertEqual(
            [d["ciudad"] for d in r.context["documentos_data"]],
            ["Sogamoso", "Ciudad 0254 (sin nombre)", "", ""],
        )
        self.assertContains(r, "Ciudad 0254 (sin nombre)")
