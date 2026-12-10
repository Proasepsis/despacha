"""Caducidad de contraseñas: vigencia, cambio obligatorio y formularios."""
from datetime import timedelta

from django import forms
from django.contrib import messages
from django.contrib.auth.forms import AdminPasswordChangeForm, PasswordChangeForm
from django.contrib.auth.views import PasswordChangeView
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse, reverse_lazy
from django.utils import timezone

from core.models import ClaveUsuario
from core.servicios.auditoria import registrar

DIAS_VIGENCIA = 90


def clave_vencida(user) -> bool:
    limite = timezone.now() - timedelta(days=DIAS_VIGENCIA)
    return not ClaveUsuario.objects.filter(usuario=user, cambiada_en__gt=limite).exists()


class ClaveVigenteMiddleware:
    """Con la contraseña vencida solo se puede cambiarla o salir."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        permitidas = {
            reverse("cambiar_clave"), reverse("login"), reverse("logout"), reverse("admin:logout"),
        }
        if (
            request.path not in permitidas
            and request.user.is_authenticated
            and clave_vencida(request.user)
        ):
            # Los fetch() no deben seguir una redirección a HTML
            if request.headers.get("Sec-Fetch-Mode", "navigate") != "navigate":
                return JsonResponse({"ok": False, "clave_vencida": True}, status=401)
            return redirect("cambiar_clave")
        return self.get_response(request)


class CambiarClaveForm(PasswordChangeForm):
    def clean(self):
        datos = super().clean()
        nueva = self.cleaned_data.get("new_password1")
        if nueva and self.user.check_password(nueva):
            self.add_error("new_password1", forms.ValidationError(
                "La contraseña nueva debe ser distinta de la actual."
            ))
        return datos


class CambiarClaveView(PasswordChangeView):
    template_name = "core/cambiar_clave.html"
    form_class = CambiarClaveForm
    success_url = reverse_lazy("lista_cortes")

    def get_context_data(self, **kwargs):
        return super().get_context_data(
            vencida=clave_vencida(self.request.user), dias=DIAS_VIGENCIA, **kwargs
        )

    @transaction.atomic
    def form_valid(self, form):
        respuesta = super().form_valid(form)
        user = self.request.user
        ClaveUsuario.objects.update_or_create(
            usuario=user, defaults={"cambiada_en": timezone.now()}
        )
        registrar(usuario=user, objeto_tipo="User", objeto_id=user.pk, tipo_evento="cambio_clave")
        messages.success(self.request, "Contraseña actualizada.")
        return respuesta


class RestablecerClaveForm(AdminPasswordChangeForm):
    """La clave que pone un admin es temporal: el usuario debe cambiarla al entrar."""

    @transaction.atomic
    def save(self, commit=True):
        user = super().save(commit)
        ClaveUsuario.objects.filter(usuario=user).delete()
        return user
