import json
import logging

from django.contrib.auth import logout as auth_logout
from django.contrib.auth.mixins import LoginRequiredMixin, UserPassesTestMixin
from django.db import transaction
from django.http import JsonResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import ListView, DetailView

from datetime import timedelta

from django.db.models import Count

from cortes.models import Corte, Documento, Linea, PresenciaCorte
from cortes.forms import CargarCorteForm
from productos.models import Ciudad
from integraciones_siigo import solicitudes
from integraciones_siigo.forms import SolicitudForm
from integraciones_siigo.models import IngestionSiigo, SolicitudExtraccion
from cortes.servicios.corte_por_hora import sugerir_corte
from cortes.servicios.cargar import (
    cargar_archivo,
    ErrorCarga,
    ErrorDuplicado,
    ErrorValidacionAdaptador,
    ErrorCombinacionFechaCorte,
    ErrorSugerirAdicional,
)
from cortes.servicios.cargar_ingesta import FORMATO_API_SIIGO, cargar_ingesta, por_confirmar, previa_por_serie
from cortes.servicios.bloqueo import liberar_bloqueo
from cortes.servicios.split import partir_documento, deshacer_split
from cortes.servicios.auditoria import registrar_auditoria
from cortes.servicios.generar import generar_y_entregar

logger = logging.getLogger(__name__)


class EsFacturacionOAdminMixin(UserPassesTestMixin):
    def test_func(self):
        return self.request.user.groups.filter(name__in=["facturacion", "admin"]).exists()


class EsAlmacenamientoOAdminMixin(UserPassesTestMixin):
    raise_exception = True

    def test_func(self):
        return self.request.user.groups.filter(name__in=["almacenamiento", "admin"]).exists()


class EsAdminMixin(UserPassesTestMixin):
    raise_exception = True

    def test_func(self):
        return self.request.user.groups.filter(name="admin").exists()


class ListaCortesView(LoginRequiredMixin, ListView):
    model = Corte
    template_name = "cortes/lista.html"
    context_object_name = "cortes"
    paginate_by = 20

    def _params(self):
        g = self.request.GET
        return {
            "q":       g.get("q", "").strip(),
            "estado":  g.get("estado", "").strip(),
            "usuario": g.get("usuario", "").strip(),
            "desde":   g.get("desde", "").strip(),
            "hasta":   g.get("hasta", "").strip(),
        }

    def get_queryset(self):
        from django.db.models import Q
        p = self._params()
        hay_filtro = any(p.values())

        qs = super().get_queryset().annotate(
            documentos_count=Count("documentos"),
        ).prefetch_related("documentos", "versiones__usuario").order_by("-fecha", "numero_corte", "adicional_letra")

        if not hay_filtro:
            hace_30 = timezone.localdate() - timedelta(days=30)
            return qs.filter(fecha__gte=hace_30)

        if p["q"]:
            qs = qs.filter(
                Q(documentos__factura__icontains=p["q"]) |
                Q(documentos__nit__icontains=p["q"])
            ).distinct()
        if p["estado"] and p["estado"] in dict(Corte.ESTADO_CHOICES):
            qs = qs.filter(estado=p["estado"])
        if p["usuario"] and p["usuario"].isdigit():
            qs = qs.filter(usuario_carga_id=int(p["usuario"]))
        if p["desde"]:
            qs = qs.filter(fecha__gte=p["desde"])
        if p["hasta"]:
            qs = qs.filter(fecha__lte=p["hasta"])

        return qs

    def get_context_data(self, **kwargs):
        from itertools import groupby
        from django.contrib.auth import get_user_model
        ctx = super().get_context_data(**kwargs)
        p = self._params()
        hay_filtro = any(p.values())

        for corte in ctx["cortes"]:
            tipos = sorted({d.tipo_comprobante for d in corte.documentos.all() if d.tipo_comprobante})
            corte.tipos = "·".join(tipos) if tipos else "—"
            versiones = sorted(corte.versiones.all(), key=lambda v: v.numero)
            corte.usuario_genera = versiones[-1].usuario.username if versiones else None

        dias = []
        for fecha, fecha_iter in groupby(ctx["cortes"], key=lambda c: c.fecha):
            grupos = []
            for numero, corte_iter in groupby(list(fecha_iter), key=lambda c: c.numero_corte):
                grupos.append(list(corte_iter))
            dias.append({"fecha": fecha, "grupos": grupos})

        ctx["dias"] = dias
        ctx["filtros_activos"] = hay_filtro
        ctx["params"] = p

        if hay_filtro:
            ctx["total_filtrado"] = self.get_queryset().count()

        User = get_user_model()
        ctx["usuarios_carga"] = User.objects.filter(
            corte__isnull=False
        ).distinct().order_by("username")

        return ctx


class CargarCorteView(LoginRequiredMixin, EsFacturacionOAdminMixin, View):
    template_name = "cortes/cargar.html"

    def _render(self, request, form, solicitud_form=None, **extra):
        solicitudes.vencer_tomadas()
        recientes = list(SolicitudExtraccion.objects.select_related("creada_por")[:8])
        return render(request, self.template_name, {
            "form": form,
            "corte_sugerido": sugerir_corte(),
            "solicitud_form": solicitud_form or SolicitudForm(),
            "solicitudes": recientes,
            "solicitudes_completadas": sum(s.estado == SolicitudExtraccion.COMPLETADA for s in recientes),
            **extra,
        })

    def get(self, request):
        formato = request.GET.get("formato")
        initial = {"numero_corte": str(sugerir_corte())}
        if formato == FORMATO_API_SIIGO:
            initial["formato_origen"] = formato
        return self._render(request, CargarCorteForm(initial=initial))

    def post(self, request):
        if request.POST.get("accion") == "solicitar":
            return self._solicitar(request)

        form = CargarCorteForm(request.POST, request.FILES)
        if not form.is_valid():
            return self._render(request, form)

        pendientes = []
        try:
            formato_origen = form.cleaned_data["formato_origen"]
            numero_corte = int(form.cleaned_data["numero_corte"])
            es_adicional = form.cleaned_data.get("es_adicional", False)

            if formato_origen == FORMATO_API_SIIGO:
                pendientes = por_confirmar(
                    form.cleaned_data["ingestion"], numero_corte,
                    form.cleaned_data.get("dia_completo", False), form.desde_consecutivo(),
                )
                vistos, incluir = set(request.POST.getlist("visto")), set(request.POST.getlist("incluir"))
                for p in pendientes:
                    if p["token"] in vistos:
                        p["marcada"] = p["token"] in incluir
                if any(p["token"] not in vistos for p in pendientes):
                    return self._render(request, form, por_confirmar=pendientes, preguntar=True)
                corte, resultado = cargar_ingesta(
                    ingestion=form.cleaned_data["ingestion"],
                    usuario=request.user,
                    numero_corte=numero_corte,
                    es_adicional=es_adicional,
                    dia_completo=form.cleaned_data.get("dia_completo", False),
                    desde_consecutivo=form.desde_consecutivo(),
                    incluir=incluir,
                )
            else:
                corte, resultado = cargar_archivo(
                    archivo=form.cleaned_data["archivo"],
                    usuario=request.user,
                    formato_origen=formato_origen,
                    numero_corte=numero_corte,
                    es_adicional=es_adicional,
                )
        except ErrorDuplicado as e:
            form.add_error(None, str(e))
            return self._render(request, form, por_confirmar=pendientes)
        except ErrorValidacionAdaptador as e:
            form.add_error("archivo", str(e))
            return self._render(request, form, por_confirmar=pendientes)
        except ErrorSugerirAdicional as e:
            return self._render(request, form, sugerir_adicional=True, msg_sugerencia=str(e), por_confirmar=pendientes)
        except ErrorCombinacionFechaCorte as e:
            form.add_error(None, str(e))
            return self._render(request, form, por_confirmar=pendientes)
        except ErrorCarga as e:
            form.add_error(None, str(e))
            return self._render(request, form, por_confirmar=pendientes)

        return redirect("lista_cortes")

    def _solicitar(self, request):
        """Pide a SIIGO un rango de fechas; el agente lo toma solo y la extracción aparece en la lista."""
        solicitud_form = SolicitudForm(request.POST)
        if solicitud_form.is_valid():
            try:
                solicitudes.crear_solicitud(
                    solicitud_form.cleaned_data["fecha_inicio"],
                    solicitud_form.cleaned_data["fecha_fin"],
                    request.user,
                )
            except solicitudes.SolicitudEnCurso as e:
                solicitud_form.add_error(None, f"{e}. Espera a que termine antes de pedirla de nuevo.")
            else:
                return redirect(f"{reverse('cargar_corte')}?formato={FORMATO_API_SIIGO}")
        form = CargarCorteForm(initial={"numero_corte": str(sugerir_corte()), "formato_origen": FORMATO_API_SIIGO})
        return self._render(request, form, solicitud_form)


class SolicitudesEstadoView(LoginRequiredMixin, EsFacturacionOAdminMixin, View):
    """Estado de las últimas solicitudes SIIGO; la pantalla de carga lo consulta para actualizarse sola."""

    raise_exception = True

    def get(self, request):
        solicitudes.vencer_tomadas()
        lista = []
        for s in SolicitudExtraccion.objects.select_related("creada_por")[:8]:
            rango = f"{s.fecha_inicio:%d/%m/%Y}"
            if s.fecha_fin != s.fecha_inicio:
                rango += f" – {s.fecha_fin:%d/%m/%Y}"
            lista.append({
                "id": str(s.solicitud_id),
                "rango": rango,
                "estado": s.estado,
                "estado_texto": s.get_estado_display(),
                "pedida_por": s.creada_por.username if s.creada_por else "—",
                "hora": timezone.localtime(s.creada_en).strftime("%d/%m %H:%M"),
                "filas": s.row_count,
                "documentos": s.documentos,
                "error": s.error,
            })
        return JsonResponse({"solicitudes": lista})


class PrevisualizarIngestaView(LoginRequiredMixin, EsFacturacionOAdminMixin, View):
    """Series y rangos de una extracción, con el último consecutivo ya cargado (solo lectura)."""

    raise_exception = True

    def get(self, request, pk):
        ingestion = get_object_or_404(IngestionSiigo, pk=pk)
        return JsonResponse({"series": previa_por_serie(ingestion)})


class DetalleCorteView(LoginRequiredMixin, DetailView):
    model = Corte
    template_name = "cortes/detalle.html"
    context_object_name = "corte"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        corte = self.object
        user = self.request.user

        grupos = set(user.groups.values_list("name", flat=True))
        es_editor = bool(grupos & {"almacenamiento", "admin"})
        puede_eliminar = bool(grupos & {"facturacion", "admin"}) and corte.estado == "en_revision"

        documentos = list(corte.documentos.prefetch_related("lineas").all())

        # Mismo número y tipo ya cargado en otro corte (un reproceso de SIIGO, por ejemplo)
        ya_subidos: dict[tuple[str, str], list[Corte]] = {}
        otros = (
            Documento.objects.filter(factura__in={d.factura for d in documentos})
            .exclude(corte=corte)
            .select_related("corte")
            .order_by("corte__fecha", "corte__numero_corte")
        )
        for otro in otros:
            ya_subidos.setdefault((otro.factura, otro.tipo_comprobante), []).append(otro.corte)

        ciudades = dict(Ciudad.objects.values_list("codigo", "nombre"))

        docs_data = []
        for doc in documentos:
            lineas_data = []
            for linea in doc.lineas.all():
                lineas_data.append({
                    "id": linea.id,
                    "referencia": linea.referencia_snapshot,
                    "descripcion": linea.descripcion_snapshot,
                    "lote": linea.lote,
                    "bodega": linea.bodega,
                    "cantidad_unidades": str(linea.cantidad_unidades),
                    "sin_maestro": linea.sin_maestro,
                    "inactivo": linea.inactivo,
                    "tiene_punto_final": linea.tiene_punto_final,
                    "punto_incluido": linea.punto_incluido,
                })
            docs_data.append({
                "id": doc.id,
                "factura": doc.factura,
                "nit": doc.nit,
                "cliente_nombre": doc.cliente.nombre if doc.cliente_id else "",
                "sucursal": doc.sucursal,
                # La de la factura; 0000 es "sin ciudad" en SIIGO
                "ciudad": "" if not doc.codigo_ciudad.strip("0") else
                ciudades.get(doc.codigo_ciudad) or f"Ciudad {doc.codigo_ciudad} (sin nombre)",
                "tipo_comprobante": doc.tipo_comprobante,
                "clasificador1": doc.clasificador1,
                "observaciones": doc.observaciones,
                "subsanar_novedad": doc.subsanar_novedad,
                "factura_sufijo": doc.factura_sufijo,
                "ya_subido_en": ya_subidos.get((doc.factura, doc.tipo_comprobante), []),
                "lineas": lineas_data,
            })

        sin_maestro_count = sum(
            1 for d in docs_data for l in d["lineas"] if l["sin_maestro"]
        )

        ctx.update({
            "documentos_data": docs_data,
            "documentos_count": len(docs_data),
            "lineas_count": sum(len(d["lineas"]) for d in docs_data),
            "sin_maestro_count": sin_maestro_count,
            "es_editor": es_editor,
            "puede_eliminar": puede_eliminar,
            "clasificador1_opciones": ["EMBALAR", "NO EMBALAR", "PREGUNTAR"],
            "prioridad_opciones": ["PRIORIDAD", "NO PRIORIDAD"],
        })
        return ctx


class EditarCorteView(LoginRequiredMixin, EsAlmacenamientoOAdminMixin, View):
    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest("JSON inválido")

        tipo = body.get("tipo")
        obj_id = body.get("id")
        campo = body.get("campo")
        valor = body.get("valor")

        if not tipo or not obj_id or not campo:
            return HttpResponseBadRequest("Faltan campos requeridos")

        if valor is None:
            return HttpResponseBadRequest("El campo valor es requerido")

        try:
            with transaction.atomic():
                if tipo == "documento":
                    doc = get_object_or_404(Documento, pk=obj_id, corte=corte)
                    valor_anterior = getattr(doc, campo)
                    if campo not in ("clasificador1", "observaciones", "subsanar_novedad", "factura_sufijo"):
                        return HttpResponseBadRequest(f"Campo no editable: {campo}")
                    if campo == "factura_sufijo" and not doc.subsanar_novedad:
                        return HttpResponseBadRequest("No se puede editar sufijo sin novedad activa")
                    if campo == "subsanar_novedad":
                        valor = valor == "true"
                    if campo == "factura_sufijo" and isinstance(valor, str):
                        valor = valor.upper()
                    setattr(doc, campo, valor)
                    if campo == "subsanar_novedad" and not valor:
                        doc.factura_sufijo = ""
                        doc.save(update_fields=[campo, "factura_sufijo"])
                    else:
                        doc.save(update_fields=[campo])
                    registrar_auditoria(
                        usuario=request.user,
                        objeto_tipo="Documento",
                        objeto_id=str(doc.pk),
                        campo=campo,
                        valor_anterior=str(valor_anterior),
                        valor_nuevo=str(valor),
                        tipo_evento="edicion",
                    )

                elif tipo == "linea":
                    linea = get_object_or_404(Linea, pk=obj_id, documento__corte=corte)
                    if campo not in ("cantidad_unidades", "punto_incluido"):
                        return HttpResponseBadRequest(f"Campo no editable: {campo}")

                    if campo == "cantidad_unidades":
                        try:
                            entero = round(float(str(valor)))
                            if entero <= 0:
                                return HttpResponseBadRequest("La cantidad debe ser positiva")
                        except (TypeError, ValueError):
                            return HttpResponseBadRequest("Cantidad inválida")

                        valor_anterior = linea.cantidad_unidades
                        linea.cantidad_unidades = entero
                        linea.save(update_fields=["cantidad_unidades"])
                        valor_nuevo = entero
                    else:
                        valor_anterior = linea.punto_incluido
                        linea.punto_incluido = valor == "true"
                        linea.save(update_fields=["punto_incluido"])
                        valor_nuevo = linea.punto_incluido

                    registrar_auditoria(
                        usuario=request.user,
                        objeto_tipo="Linea",
                        objeto_id=str(linea.pk),
                        campo=campo,
                        valor_anterior=str(valor_anterior),
                        valor_nuevo=str(valor_nuevo),
                        tipo_evento="edicion",
                    )

                else:
                    return HttpResponseBadRequest(f"Tipo desconocido: {tipo}")

                corte.save(update_fields=["actualizado_en"])

        except Exception:
            return JsonResponse({"ok": False, "error": "Error al guardar"}, status=500)

        return JsonResponse({
            "ok": True,
            "ultima_edicion": timezone.now().strftime("%H:%M"),
        })


class SplitDocumentoView(LoginRequiredMixin, EsAlmacenamientoOAdminMixin, View):
    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest("JSON inválido")

        documento_id = body.get("documento_id")
        lineas_ids = body.get("lineas_ids", [])

        if not documento_id or not lineas_ids:
            return HttpResponseBadRequest("Faltan documento_id o lineas_ids")

        doc = get_object_or_404(Documento, pk=documento_id, corte=corte)

        try:
            nuevo_doc = partir_documento(doc, lineas_ids, request.user)
        except ValueError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)

        return JsonResponse({
            "ok": True,
            "nuevo_documento_id": nuevo_doc.pk,
            "nueva_factura": nuevo_doc.factura,
        })


class DeshacerSplitView(LoginRequiredMixin, EsAlmacenamientoOAdminMixin, View):
    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest("JSON inválido")

        documento_id = body.get("documento_id")
        if not documento_id:
            return HttpResponseBadRequest("Falta documento_id")

        doc = get_object_or_404(Documento, pk=documento_id, corte=corte)

        try:
            deshacer_split(doc, request.user)
        except ValueError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)

        return JsonResponse({"ok": True})


class EliminarDocumentosView(LoginRequiredMixin, EsFacturacionOAdminMixin, View):
    raise_exception = True

    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)

        try:
            body = json.loads(request.body)
        except json.JSONDecodeError:
            return HttpResponseBadRequest("JSON inválido")

        ids = body.get("documento_ids")
        if not ids or not isinstance(ids, list):
            return HttpResponseBadRequest("Falta documento_ids")

        with transaction.atomic():
            corte = Corte.objects.select_for_update().get(pk=corte.pk)
            if corte.estado != "en_revision":
                return JsonResponse(
                    {"ok": False, "error": "Solo se pueden eliminar documentos de un corte en revisión."},
                    status=400,
                )
            docs = list(corte.documentos.filter(pk__in=ids).annotate(n_lineas=Count("lineas")))
            if len(docs) != len(set(ids)):
                return JsonResponse({"ok": False, "error": "Documento no encontrado en este corte."}, status=404)

            for doc in docs:
                registrar_auditoria(
                    usuario=request.user,
                    objeto_tipo="Documento",
                    objeto_id=str(doc.pk),
                    tipo_evento="eliminacion",
                    valor_anterior=f"{doc.factura} ({doc.tipo_comprobante}) NIT {doc.nit}, {doc.n_lineas} líneas",
                    metadata={"corte_id": corte.pk},
                )
            # Las líneas se borran en cascada
            corte.documentos.filter(pk__in=[d.pk for d in docs]).delete()

        return JsonResponse({"ok": True, "eliminados": [d.factura for d in docs]})


class ForzarLiberacionView(LoginRequiredMixin, EsAdminMixin, View):
    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)
        liberar_bloqueo(corte, request.user, forzado_por_admin=True)
        return JsonResponse({"ok": True})


class GenerarCorteView(LoginRequiredMixin, EsAlmacenamientoOAdminMixin, View):
    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)

        destinos = request.POST.getlist("destinos")
        motivo = request.POST.get("motivo", "")

        try:
            resultado = generar_y_entregar(
                corte=corte,
                destinos=destinos,
                usuario=request.user,
                motivo=motivo,
            )
        except ValueError as e:
            return JsonResponse({"ok": False, "error": str(e)}, status=400)

        if not resultado["success"]:
            for msg in resultado.get("errores", []):
                logger.error("Corte %s — fallo destino: %s", corte.pk, msg)
            return JsonResponse(
                {
                    "ok": False,
                    "error": "Algunos destinos fallaron",
                    "resultados": resultado["resultados"],
                },
                status=500,
            )

        response = JsonResponse({
            "ok": True,
            "version": resultado["version"],
            "nombre_archivo": resultado["nombre_archivo"],
            "resultados": resultado["resultados"],
        })

        if "descarga" in destinos and resultado["resultados"]["descarga"]["ok"]:
            response = __class__._respuesta_descarga(resultado, response)

        return response

    @staticmethod
    def _respuesta_descarga(resultado, fallback_response):
        try:
            from django.http import HttpResponse
            response = HttpResponse(
                resultado["archivo_bytes"],
                content_type="application/vnd.ms-excel",
            )
            filename = resultado["nombre_archivo"]
            response["Content-Disposition"] = (
                f'attachment; filename="{filename}"'
            )
            return response
        except Exception:
            return fallback_response


class PresenciaPingView(LoginRequiredMixin, View):
    def handle_no_permission(self):
        return JsonResponse({"ok": False, "sesion_expirada": True}, status=401)

    def post(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)
        PresenciaCorte.objects.update_or_create(
            user=request.user,
            corte=corte,
            defaults={"visto_en": timezone.now()},
        )
        return JsonResponse({"ok": True})

    def get(self, request, pk):
        corte = get_object_or_404(Corte, pk=pk)
        limite = timezone.now() - timedelta(seconds=25)
        PresenciaCorte.objects.filter(corte=corte, visto_en__lt=limite).delete()
        activos = PresenciaCorte.objects.filter(corte=corte).select_related("user")
        usuarios = []
        for p in activos:
            first = p.user.first_name[:1] if p.user.first_name else ""
            last = p.user.last_name[:1] if p.user.last_name else ""
            iniciales = (first + last).upper() or p.user.username[:2].upper()
            usuarios.append({
                "username": p.user.username,
                "iniciales": iniciales,
                "soy_yo": p.user_id == request.user.pk,
            })
        return JsonResponse({"usuarios": usuarios})


class LogoutView(View):
    def post(self, request):
        auth_logout(request)
        return redirect("admin:login")
