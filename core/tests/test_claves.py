from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, modify_settings
from django.urls import reverse
from django.utils import timezone

from core.claves import DIAS_VIGENCIA
from core.models import ClaveUsuario
from cortes.models import Auditoria

VIEJA = "Vieja-clave-831"
NUEVA = "Nueva-clave-942"


@modify_settings(MIDDLEWARE={"append": "core.claves.ClaveVigenteMiddleware"})
class CaducidadClavesTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("ope", password=VIEJA)
        self.lista = reverse("lista_cortes")
        self.cambiar = reverse("cambiar_clave")

    def _vigente(self, user, dias=0):
        ClaveUsuario.objects.update_or_create(
            usuario=user, defaults={"cambiada_en": timezone.now() - timedelta(days=dias)}
        )

    def _cambiar(self, nueva, actual=VIEJA):
        return self.client.post(self.cambiar, {
            "old_password": actual, "new_password1": nueva, "new_password2": nueva,
        })

    def test_vigencia(self):
        self.client.force_login(self.user)
        self.assertRedirects(self.client.get(self.lista), self.cambiar)
        self._vigente(self.user, DIAS_VIGENCIA - 1)
        self.assertEqual(self.client.get(self.lista).status_code, 200)
        self._vigente(self.user, DIAS_VIGENCIA)
        self.assertRedirects(self.client.get(self.lista), self.cambiar)

    def test_fetch_recibe_401_y_se_puede_salir(self):
        self.client.force_login(self.user)
        r = self.client.get(self.lista, headers={"Sec-Fetch-Mode": "cors"})
        self.assertEqual(r.status_code, 401)
        self.client.post(reverse("logout"))
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_cambio_desbloquea_y_audita(self):
        self.client.force_login(self.user)
        self.assertEqual(self._cambiar(VIEJA).status_code, 200)  # repetir la actual no vale
        self.assertEqual(self._cambiar(NUEVA, actual="otra").status_code, 200)
        self.assertFalse(ClaveUsuario.objects.exists())
        self.assertRedirects(self._cambiar(NUEVA), self.lista)
        evento = Auditoria.objects.get(tipo_evento="cambio_clave")
        self.assertEqual(evento.usuario, self.user)

    def test_admin_bloqueado_y_restablecer_obliga_a_cambiar(self):
        admin = get_user_model().objects.create_superuser("jefe", password=VIEJA)
        self.client.force_login(admin)
        self.assertRedirects(self.client.get("/admin/"), self.cambiar)
        self._vigente(admin)
        self._vigente(self.user)
        self.assertRedirects(self.client.get("/admin/password_change/"), self.cambiar)
        r = self.client.post(
            reverse("admin:auth_user_password_change", args=[self.user.pk]),
            {"password1": NUEVA, "password2": NUEVA, "usable_password": "true"},
        )
        self.assertEqual(r.status_code, 302)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(NUEVA))
        self.assertFalse(ClaveUsuario.objects.filter(usuario=self.user).exists())

    def test_comando_anula_claves_y_sesiones(self):
        inactivo = get_user_model().objects.create_user("ido", password=VIEJA, is_active=False)
        self._vigente(self.user)
        self.client.force_login(self.user)

        call_command("caducar_claves", stdout=StringIO())
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(VIEJA))

        salida = StringIO()
        call_command("caducar_claves", confirmar=True, stdout=salida)
        nombre, temporal = salida.getvalue().strip().split("\t")
        self.user.refresh_from_db()
        inactivo.refresh_from_db()
        self.assertEqual(nombre, "ope")
        self.assertTrue(self.user.check_password(temporal))
        self.assertFalse(inactivo.has_usable_password())
        self.assertIn(reverse("login"), self.client.get(self.lista).url)  # sesión cerrada

        self.assertTrue(self.client.login(username="ope", password=temporal))
        self.assertRedirects(self.client.get(self.lista), self.cambiar)
