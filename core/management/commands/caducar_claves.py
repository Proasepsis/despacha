import secrets

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core.models import ClaveUsuario
from core.servicios.auditoria import registrar

# Sin caracteres que se confundan al dictarlos (0/o, 1/l/i)
ALFABETO = "abcdefghjkmnpqrstuvwxyz23456789"


def clave_temporal() -> str:
    return "-".join("".join(secrets.choice(ALFABETO) for _ in range(4)) for _ in range(4))


class Command(BaseCommand):
    help = (
        "Anula las contraseñas (y con ellas las sesiones abiertas) e imprime una temporal por "
        "usuario activo. Las temporales se muestran una sola vez."
    )

    def add_arguments(self, parser):
        parser.add_argument("--usuario", help="Solo este usuario; por defecto, todos")
        parser.add_argument("--confirmar", action="store_true", help="Sin esto solo informa")

    def handle(self, *args, usuario=None, confirmar=False, **opciones):
        usuarios = get_user_model().objects.order_by("username")
        if usuario:
            usuarios = usuarios.filter(username=usuario)
        if not usuarios.exists():
            raise CommandError("No hay usuarios que coincidan.")
        if not confirmar:
            self.stdout.write(
                f"Se anularían {usuarios.count()} contraseñas "
                f"({usuarios.filter(is_active=True).count()} de usuarios activos). "
                "Repita con --confirmar."
            )
            return

        # Se imprime dentro de la transacción: si falla la salida, nadie queda bloqueado
        with transaction.atomic():
            for user in usuarios:
                if user.is_active:
                    temporal = clave_temporal()
                    user.set_password(temporal)
                    self.stdout.write(f"{user.username}\t{temporal}")
                else:
                    user.set_unusable_password()
                user.save(update_fields=["password"])
                ClaveUsuario.objects.filter(usuario=user).delete()
                registrar(
                    usuario=None, objeto_tipo="User", objeto_id=user.pk,
                    tipo_evento="cambio_clave", metadata={"origen": "caducar_claves"},
                )
            self.stdout.flush()
