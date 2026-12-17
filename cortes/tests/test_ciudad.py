from datetime import date

from django.contrib.auth.models import Group, User
from django.test import TestCase
from django.urls import reverse

from cortes.models import Corte, Documento
from cortes.servicios.generar_archivo import ciudad_salida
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
