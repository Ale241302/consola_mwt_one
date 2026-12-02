"""
=====================================================================
MWT.ONE · apps.expedientes.views_proforma
Agente responsable: [AG-FULLSTACK]

Endpoint: POST /api/expedientes/{expediente_id}/generate-proforma/

Genera la proforma "vista cliente" (tab SONDEL del template MWT) en
HTML y la persiste en MinIO + expedientes.documento con
kind='PROFORMA', audience='CLIENT'.

Reglas:
  · Solo Admin/CEO. CLIENT_* recibe 403.
  · audience='CLIENT' → visible al cliente final + MWT.
  · Numero de proforma secuencial PF-{YYYY}-{NNNN} dentro del año.
  · Devuelve documento_id, codigo y signed_url (best-effort, TTL 15min).
=====================================================================
"""
from __future__ import annotations

import json
import logging
import uuid

from django.db import connection, transaction
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.core.jwt_auth import QueryTokenJWTAuthentication

from .models import Documento, Expediente
from .proforma_renderer import render_proforma_html
from .proforma_renderer_marluvas import render_proforma_html_marluvas  # noqa: F401
from .proforma_renderer_triview import render_proforma_html_triview
from .serializers import DocumentoSerializer
from .views import _deny_client_mutation

log = logging.getLogger(__name__)


def _consume_pf_correlativo_marca(expediente):
    """Correlativo de proformas configurado en la MARCA del expediente.

    Si brands.marca.pf_correlativo tiene valor, devuelve el código
    "PF <n>-<año actual>" e incrementa el contador en 1 (UPDATE ...
    RETURNING — atómico, dos generaciones concurrentes no repiten).
    None si la marca no tiene correlativo configurado: el caller cae
    al secuencial global (_next_proforma_codigo).
    """
    from django.utils import timezone  # noqa: PLC0415
    brand_id = getattr(expediente, "brand_id", None)
    if not brand_id:
        return None
    with connection.cursor() as c:
        c.execute(
            """
            UPDATE brands.marca
               SET pf_correlativo = pf_correlativo + 1,
                   updated_at = NOW()
             WHERE id = %s::uuid
               AND pf_correlativo IS NOT NULL
            RETURNING pf_correlativo - 1
            """,
            [str(brand_id)],
        )
        row = c.fetchone()
    if not row or row[0] is None:
        return None
    year = timezone.now().date().year
    return f"PF {int(row[0])}-{year}"


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def generate_proforma(request, expediente_id):
    """POST /api/expedientes/{id}/generate-proforma/

    Renderea HTML del tab SONDEL, lo sube a MinIO, persiste en
    expedientes.documento (kind='PROFORMA', audience='CLIENT') y
    devuelve el documento + URL firmada.
    """
    denied = _deny_client_mutation(request, action_label="proforma.generate")
    if denied is not None:
        return denied

    # Validar UUID del expediente
    try:
        uuid.UUID(str(expediente_id))
    except (TypeError, ValueError):
        return Response({"detail": "expediente_id inválido"}, status=400)

    # Sprint 2026-05-24 · parametros del body (audience + codigo + payment_days).
    body = request.data if isinstance(request.data, dict) else {}
    raw_audience = str(body.get("audience") or "CLIENT").upper().strip()
    if raw_audience not in ("CLIENT", "MWT_INTERNAL", "ADMIN_ONLY"):
        raw_audience = "CLIENT"
    codigo_override = (body.get("codigo") or body.get("numero") or "").strip() or None
    payment_days_override = body.get("payment_days")

    # 0) Expediente — define el modo de generación (operador MWT o no).
    try:
        exp = Expediente.objects.get(id=expediente_id, is_active=True)
    except Expediente.DoesNotExist:
        return Response({"detail": "Expediente no encontrado"}, status=404)

    # Sprint 2026-07-20 · prefijo PF por defecto: si el admin tipea el
    # número sin "PF" (ej. "2488-2026"), se normaliza a "PF 2488-2026".
    if codigo_override and not codigo_override.upper().startswith("PF"):
        codigo_override = "PF " + codigo_override

    # Sprint 2026-07-20 · correlativo de la MARCA: si el código quedó en
    # blanco y la marca tiene pf_correlativo configurado, la PF sale
    # "PF <n>-<año actual>" (y el contador se incrementa atómicamente).
    # Si la marca no lo tiene, cae al secuencial global (abajo).
    if not codigo_override:
        codigo_override = _consume_pf_correlativo_marca(exp)

    # Sprint 2026-07-20 · expediente operado por MWT → ya NO se elige
    # audiencia: se generan TRES proformas de una vez (Cliente, MWT/CEO
    # triangular y Fábrica — compra MWT al proveedor). Si no es MWT, se
    # mantiene el ruteo clásico por audience (tri-vista para internas).
    from apps.core.constants import MWT_OPERATING_CLIENT_ID  # noqa: PLC0415
    from django.utils import timezone  # noqa: PLC0415
    from .proforma_renderer import _next_proforma_codigo  # noqa: PLC0415
    from .proforma_renderer_triview import (  # noqa: PLC0415
        render_proforma_html_ceo,
        render_proforma_html_fabrica,
    )

    is_mwt_op = (
        str(getattr(exp, "operating_company_id", "") or "").lower()
        == str(MWT_OPERATING_CLIENT_ID).lower()
    )
    if is_mwt_op:
        jobs = [
            ("CLIENT",       render_proforma_html,         {}),
            ("MWT_INTERNAL", render_proforma_html_ceo,     {}),
            ("FABRICA",      render_proforma_html_fabrica, {}),
        ]
        # Código único para los 3 documentos: se resuelve UNA vez, antes
        # de renderizar/insertar (si no, cada renderer sacaría un
        # secuencial distinto al ver los docs recién creados).
        if not codigo_override:
            codigo_override = _next_proforma_codigo(timezone.now().date().year)
    elif raw_audience in ("MWT_INTERNAL", "ADMIN_ONLY"):
        # Sprint 2026-07-19 · las audiencias internas generan la proforma
        # TRI-VISTA (CEO · Marluvas · Cliente en un solo HTML con tabs).
        jobs = [(raw_audience, render_proforma_html_triview,
                 {"payment_days_override": payment_days_override})]
    else:
        # CLIENT usa la vista cliente (SONDEL) con credit_days_cliente.
        jobs = [("CLIENT", render_proforma_html, {})]

    # 1) Render de cada documento
    renders = []
    try:
        for job_audience, renderer, extra_kwargs in jobs:
            html_str, metadata = renderer(
                expediente_id,
                request_user=request.user,
                codigo_override=codigo_override,
                **extra_kwargs,
            )
            renders.append((job_audience, html_str, metadata))
    except Expediente.DoesNotExist:
        return Response({"detail": "Expediente no encontrado"}, status=404)
    except ValueError as ve:
        msg = str(ve)
        return Response(
            {"detail": "no se puede generar la proforma", "error": msg},
            status=422,
        )

    try:
        from apps.storage.services import (
            put_object_stream,
            generate_signed_url,
        )
    except ImportError as ie:
        log.error("storage.services import failed: %s", ie)
        return Response(
            {"detail": "storage_unavailable", "error": str(ie)},
            status=502,
        )

    author = (
        getattr(request.user, "email", None)
        or getattr(request.user, "username", None)
        or "system"
    )

    # 2) Upload a MinIO + persistir documento en BD (por cada render)
    import io as _io
    results = []
    for job_audience, html_str, metadata in renders:
        html_bytes = html_str.encode("utf-8")
        file_size = len(html_bytes)
        doc_uuid = uuid.uuid4()
        safe_name = metadata["filename"].replace("/", "_").replace("\\", "_")
        key = f"documento/{doc_uuid}/{safe_name}"

        up = put_object_stream(
            key=key,
            file_stream=_io.BytesIO(html_bytes),
            content_type="text/html; charset=utf-8",
            length=file_size,
        )
        if not up.get("ok"):
            log.error(
                "proforma.generate put_object_stream failed (%s): %s",
                job_audience, up.get("error"),
            )
            return Response(
                {"detail": "minio_upload_failed", "error": up.get("error") or "unknown"},
                status=502,
            )

        codigo = metadata["codigo"]
        oc_id = metadata.get("oc_id")
        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    c.execute(
                        """
                        INSERT INTO expedientes.documento (
                            id, oc_id, expediente_id,
                            kind, audience, codigo,
                            file_ext, file_size_bytes, storage_url,
                            author, fecha,
                            is_active, created_at, updated_at
                        ) VALUES (
                            %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s,
                            %s, CURRENT_DATE,
                            TRUE, now(), now()
                        )
                        """,
                        [
                            str(doc_uuid),
                            oc_id if oc_id else None,
                            str(expediente_id),
                            "PROFORMA", job_audience, codigo,
                            "html", file_size, key,
                            author,
                        ],
                    )
            d = Documento.objects.get(pk=doc_uuid)
        except Exception as exc:
            log.exception(
                "proforma.generate insert failed (%s): %s", job_audience, exc)
            return Response(
                {"detail": "documento_insert_failed", "error": str(exc)[:200]},
                status=500,
            )

        # Signed URL best-effort
        try:
            signed = generate_signed_url(key=key, kind="get", ttl=900)
        except Exception as exc:
            log.warning("generate_signed_url best-effort failed: %s", exc)
            signed = {"url": None, "available": False, "error": str(exc)}

        results.append({
            "documento":       DocumentoSerializer(d).data,
            "audience":        job_audience,
            "codigo":          codigo,
            "documento_id":    str(d.id),
            "filename":        metadata["filename"],
            "total_pares":     metadata["total_pares"],
            "total_value_usd": str(metadata["total_value_usd"]),
            "signed_url":      signed,
        })

    first = results[0]
    payload = {
        # Sprint 2026-07-20 · multi-documento (MWT: Cliente + MWT + Fábrica).
        "documentos":      results,
        # Compat hacia atrás: campos planos del primer documento (CLIENT).
        "documento":       first["documento"],
        "codigo":          first["codigo"],
        "documento_id":    first["documento_id"],
        "expediente_id":   str(expediente_id),
        "filename":        first["filename"],
        "total_pares":     first["total_pares"],
        "total_value_usd": first["total_value_usd"],
        "signed_url":      first["signed_url"],
    }
    return Response(payload, status=201)


# ═════════════════════════════════════════════════════════════════════
# GET /api/expedientes/{expediente_id}/proforma-html/
# Sprint 2026-05-08 · Render dinámico de Proforma.
#
# A diferencia de generate-proforma (que sube archivo a MinIO), este
# endpoint renderiza el HTML AL VUELO con la data actual del expediente
# en cada request. Esto permite que el documento "PROFORMA HTML" sea
# siempre fresh — refleja cambios en líneas, precios, forma_pago,
# pronto_pago, cliente, etc., sin necesidad de regenerar archivos.
#
# Query params:
#   ?codigo=PF-2417-2026 (opcional · override del código mostrado)
# ═════════════════════════════════════════════════════════════════════
from django.http import HttpResponse  # noqa: E402


@api_view(["GET"])
@authentication_classes([QueryTokenJWTAuthentication])
@permission_classes([IsAuthenticated])
def proforma_html_dynamic(request, expediente_id):
    """GET /api/expedientes/{id}/proforma-html/ — render dinámico.

    Devuelve text/html con la proforma actualizada en cada request.
    Visible para Admin, MWT staff y CLIENT_* (audience=CLIENT) si el
    documento marker existe y le corresponde.
    """
    try:
        uuid.UUID(str(expediente_id))
    except (TypeError, ValueError):
        return Response({"detail": "expediente_id inválido"}, status=400)

    codigo_override = request.query_params.get("codigo") or None

    # Fix 2026-08-19 · el render dinámico NO debe inventar un código secuencial
    # (PF-YYYY-NNNN) cuando el expediente ya tiene su proforma guardada con un
    # código real (ej. "PF 2488-2026"). Si existe un documento PROFORMA del
    # expediente (prioridad CLIENT para viewers client), usamos su código como
    # override; el usuario siempre ve el código de verdad, no uno inventado.
    if not codigo_override:
        try:
            from apps.expedientes.models import Documento
            from apps.core.permissions import _is_client_viewer

            is_client = _is_client_viewer(request.user)
            qs = Documento.objects.filter(
                expediente_id=expediente_id, kind="PROFORMA", is_active=True,
            ).exclude(codigo__isnull=True).exclude(codigo__exact="")
            if is_client:
                qs = qs.filter(audience="CLIENT")
            else:
                # staff/CEO: preferimos la vista CLIENT, sino cualquiera.
                qs = qs.order_by("-created_at")
                qs_cli = qs.filter(audience="CLIENT")[:1]
                qs = qs_cli if qs_cli.exists() else qs
            doc = qs.order_by("-created_at").first()
            if doc and doc.codigo:
                codigo_override = doc.codigo
        except Exception:  # noqa: BLE001 - defensivo, nunca romper el render
            codigo_override = None

    try:
        html_str, _meta = render_proforma_html(
            expediente_id,
            request_user=request.user,
            codigo_override=codigo_override,
        )
    except Expediente.DoesNotExist:
        return Response({"detail": "Expediente no encontrado"}, status=404)
    except ValueError as ve:
        return Response(
            {"detail": "no se puede renderizar la proforma", "error": str(ve)},
            status=422,
        )
    except Exception as exc:
        log.exception("proforma_html_dynamic render failed: %s", exc)
        return Response(
            {"detail": "render_failed", "error": str(exc)[:200]},
            status=500,
        )

    return HttpResponse(html_str, content_type="text/html; charset=utf-8")


# ═════════════════════════════════════════════════════════════════════
# GET /api/expedientes/{expediente_id}/factura-payload/
# Sprint 2026-06-01 · Factura comercial del expediente.
#
# Devuelve un payload con la MISMA forma que invoice_payload (transfers)
# para que el frontend genere la "Factura comercial" con el mismo generador
# que la factura de transferencia (buildTransferInvoiceHtml). Incluye
# precios MWT/cliente, NCM por línea (productos.especificaciones->>'ncm') y
# el flag operated_by_mwt. El expediente no tiene flete/seguro, así que
# CIF = mercadería (extra=0) en la sección de nacionalización.
# ═════════════════════════════════════════════════════════════════════
@api_view(["POST"])
@permission_classes([IsAuthenticated])
def proforma_link(request, expediente_id):
    """POST /api/expedientes/{id}/proforma-link/ — URL firmada para la proforma.

    Devuelve `{url, expires_at, expires_in}` con `?dt=<token firmado>`: el
    token vale SÓLO para la proforma de ESTE expediente, vence en 10 minutos
    y no es un JWT (no sirve como Bearer ni abre la API). Reemplaza el
    `?token=<JWT de la cuenta>` que usaba el frontend al abrir la proforma
    en una pestaña nueva.
    """
    import time as _time
    from urllib.parse import quote as _quote

    from django.conf import settings as _settings

    try:
        uuid.UUID(str(expediente_id))
    except (TypeError, ValueError):
        return Response({"detail": "expediente_id inválido"}, status=400)

    # Scope: el usuario debe poder ver ese expediente (bypass o en su scope).
    try:
        from apps.core.scoped_querysets import scoped_expediente_ids

        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(expediente_id) not in exp_ids:
            return Response({"detail": "No autorizado para este expediente"}, status=403)
    except Exception:  # noqa: BLE001 - fail-open igual que el resto del scope
        pass

    from apps.storage.views import mint_download_link_token

    token, exp = mint_download_link_token(f"proforma:{expediente_id}", 600, request.user)
    base = (getattr(_settings, "CONSOLA_PUBLIC_URL", "") or "https://consola.mwt.one").rstrip("/")
    codigo = (request.query_params.get("codigo") or "").strip()
    q = f"&codigo={_quote(codigo, safe='')}" if codigo else ""
    return Response({
        "url": f"{base}/api/expedientes/{expediente_id}/proforma-html/?dt={token}{q}",
        "expires_at": exp,
        "expires_in": max(0, exp - int(_time.time())),
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def factura_payload(request, expediente_id):
    """GET /api/expedientes/{id}/factura-payload/ — datos para la factura.

    El `id` puede ser un expediente_id O un oc_id (la página de detalle del
    expediente es OC-céntrica). Resuelve líneas por cualquiera de los dos e
    incluye los costos de transferencia (FLETE/SEGURO/…) asociados a esos
    expedientes para que el CIF de la factura los sume.
    """
    try:
        uuid.UUID(str(expediente_id))
    except (TypeError, ValueError):
        return Response({"detail": "expediente_id inválido"}, status=400)

    # Sprint 2026-12-02 · El payload es la MATERIA PRIMA del generador de la
    # factura comercial: trae `unit_price_mwt`, `unit_value_usd`,
    # `unit_cost_usd`, `landed_cost_usd` y `cost_share_usd` por línea. Un
    # client_b2b no lo usa (su factura es un DOCUMENTO con audience=CLIENT); si
    # lo pidiera vería el costo y el margen de MWT. Se cierra a clientes.
    from apps.core.permissions import _is_client_viewer as _cli

    if _cli(request.user):
        return Response({
            "detail": "El payload del generador de factura es interno.",
            "hint": "Tu factura comercial es un documento: /api/documentos/?expediente=…",
        }, status=403)

    import datetime as _dt
    from apps.core.constants import MWT_OPERATING_CLIENT_ID
    pid = str(expediente_id)

    # 1) Líneas por expediente_id O por oc_id.
    with connection.cursor() as c:
        c.execute(
            """
            SELECT l.id, l.sku, COALESCE(l.size, ''), l.qty,
                   l.unit_price_mwt, l.unit_price_client, l.producto_id,
                   COALESCE(p.nombre, ''), p.especificaciones->>'ncm',
                   l.expediente_id,
                   COALESCE(l.sap, ''),
                   COALESCE(na.nodo_label, '')
            FROM expedientes.linea l
            LEFT JOIN productos.producto p ON p.id = l.producto_id
            -- Sprint 2026-06-10 · nodo asignado por línea (mayor qty) para
            -- el modal de SKUs del Cronograma.
            LEFT JOIN LATERAL (
                SELECT n.codigo AS nodo_label
                FROM inventario.expediente_nodo_assignment a
                JOIN nodos.nodo n ON n.id = a.nodo_id
                WHERE a.expediente_id = l.expediente_id
                  AND a.producto_id = l.producto_id
                  AND COALESCE(a.talla, '') = COALESCE(l.size, '')
                  AND a.is_active = TRUE
                ORDER BY a.qty_asignada DESC
                LIMIT 1
            ) na ON TRUE
            WHERE (l.expediente_id = %(id)s::uuid OR l.oc_id = %(id)s::uuid)
              AND l.is_active = TRUE
            ORDER BY l.sku, l.size
            """,
            {"id": pid},
        )
        rows = c.fetchall()

    exp_ids = sorted({str(r[9]) for r in rows if r[9]})

    # 2) Meta del expediente (codigo, operating_company, cliente).
    with connection.cursor() as c:
        c.execute(
            """
            SELECT e.codigo, e.operating_company_id, e.estado,
                   COALESCE(cl.razon_social, '') AS cliente
            FROM expedientes.expediente e
            LEFT JOIN clientes.cliente cl ON cl.id = e.client_id
            WHERE e.id = ANY(%(ids)s::uuid[]) OR e.id = %(id)s::uuid OR e.oc_id = %(id)s::uuid
            ORDER BY e.created_at
            LIMIT 1
            """,
            {"ids": exp_ids or [pid], "id": pid},
        )
        meta = c.fetchone()
    if not meta:
        return Response({"detail": "Expediente no encontrado"}, status=404)
    codigo, op_id, estado, cliente = meta
    op_id = str(op_id) if op_id else None
    operated_by_mwt = bool(op_id) and op_id.lower() == str(MWT_OPERATING_CLIENT_ID).lower()

    # 2b) Número de proforma (MWT) y número de OC (cliente) para el nombre
    #     del archivo y el encabezado.
    proforma_codigo = None
    oc_codigo = None
    ids_for_ref = exp_ids or [pid]
    try:
        with connection.cursor() as c:
            c.execute(
                """
                SELECT codigo FROM expedientes.documento
                WHERE expediente_id = ANY(%(ids)s::uuid[]) AND kind = 'PROFORMA'
                  AND is_active = TRUE AND codigo IS NOT NULL AND codigo <> ''
                ORDER BY created_at DESC LIMIT 1
                """,
                {"ids": ids_for_ref},
            )
            r = c.fetchone()
            if r:
                proforma_codigo = r[0]
            c.execute(
                r"""
                SELECT codigo FROM expedientes.documento
                WHERE expediente_id = ANY(%(ids)s::uuid[])
                  AND kind ~* '^OC(\s|_|$)'
                  AND is_active = TRUE AND codigo IS NOT NULL AND codigo <> ''
                ORDER BY (audience = 'CLIENT') DESC, created_at DESC LIMIT 1
                """,
                {"ids": ids_for_ref},
            )
            r = c.fetchone()
            if r:
                oc_codigo = r[0]
            if not oc_codigo:
                c.execute(
                    """
                    SELECT o.codigo
                    FROM expedientes.oc o
                    JOIN expedientes.expediente e ON e.oc_id = o.id
                    WHERE e.id = ANY(%(ids)s::uuid[]) AND o.is_active = TRUE
                      AND o.codigo IS NOT NULL AND o.codigo <> ''
                    LIMIT 1
                    """,
                    {"ids": ids_for_ref},
                )
                r = c.fetchone()
                if r:
                    oc_codigo = r[0]
    except Exception:
        log.exception("[factura_payload] ref codes lookup failed id=%s", pid)

    # 2c) Metadata de envío (AWB/BL) y empaque (Packing) desde builder-artifacts.
    try:
        from .shipping_meta import resolve_shipping_packing
        _sp = resolve_shipping_packing(ids_for_ref)
    except Exception:
        log.exception("[factura_payload] shipping/packing resolve failed id=%s", pid)
        _sp = {"shipping": {}, "packing": {}}

    # 3) Costos de transferencia asociados (FLETE/SEGURO/…). Dedup por
    #    cost_line: seleccionamos directo de transfers.cost_line para los
    #    transferencia_id ligados a estos expedientes vía assignment.
    cost_breakdown = []
    extra = 0.0
    ids_for_costs = exp_ids or [pid]
    try:
        with connection.cursor() as c:
            c.execute(
                """
                WITH trf AS (
                    SELECT DISTINCT transferencia_id
                    FROM inventario.expediente_nodo_assignment
                    WHERE expediente_id = ANY(%(ids)s::uuid[])
                      AND transferencia_id IS NOT NULL
                      AND is_active = TRUE
                )
                SELECT cl.kind, COALESCE(ck.label, cl.kind), cl.label,
                       cl.amount, cl.currency, cl.fx_to_usd, cl.amount_usd, cl.source
                FROM transfers.cost_line cl
                LEFT JOIN transfers.cost_kind_cat ck ON ck.codigo = cl.kind
                WHERE cl.transferencia_id IN (SELECT transferencia_id FROM trf)
                  AND cl.is_active = TRUE
                ORDER BY cl.kind, cl.created_at
                """,
                {"ids": ids_for_costs},
            )
            for cr in c.fetchall():
                amt_usd = float(cr[6]) if cr[6] is not None else 0.0
                extra += amt_usd
                cost_breakdown.append({
                    "kind":       cr[0],
                    "label":      cr[2] or cr[1] or cr[0],
                    "amount":     float(cr[3]) if cr[3] is not None else 0.0,
                    "currency":   cr[4] or "USD",
                    "fx_to_usd":  float(cr[5]) if cr[5] is not None else 1.0,
                    "amount_usd": amt_usd,
                    "source":     cr[7] or "MANUAL",
                })
    except Exception:
        log.exception("[factura_payload] transfer costs lookup failed id=%s", pid)

    # 3b) context_data de la transferencia ligada (vista dual MWT/Cliente).
    #     buildTransferInvoiceHtml lee context_data.views[audience] para
    #     aplicar tasas (DAI/Ley/IVA), overrides de línea e impuestos custom
    #     guardados por vista. Sin esto la factura del expediente ignoraría
    #     las modificaciones hechas en el detalle de la transferencia.
    trf_id = None
    trf_codigo = None
    trf_legal = None
    trf_tracking = ""
    trf_context_data = {}
    trf_origen_id = None
    trf_destino_id = None
    trf_origen_label = None
    trf_destino_label = None
    trf_dispatched_at = None
    trf_received_at = None
    try:
        with connection.cursor() as c:
            c.execute(
                """
                SELECT t.id, t.codigo, t.legal_context,
                       COALESCE(t.ref_tracking, ''), t.context_data,
                       t.origen_id, t.destino_id,
                       t.origen_label, t.destino_label,
                       t.dispatched_at, t.received_at
                FROM transfers.transferencia t
                WHERE t.id IN (
                    SELECT DISTINCT transferencia_id
                    FROM inventario.expediente_nodo_assignment
                    WHERE expediente_id = ANY(%(ids)s::uuid[])
                      AND transferencia_id IS NOT NULL
                      AND is_active = TRUE
                )
                ORDER BY t.created_at DESC
                LIMIT 1
                """,
                {"ids": ids_for_costs},
            )
            tr = c.fetchone()
        if tr:
            trf_id = str(tr[0]) if tr[0] else None
            trf_codigo = tr[1]
            trf_legal = tr[2]
            trf_tracking = tr[3] or ""
            cd = tr[4]
            if isinstance(cd, str):
                try:
                    cd = json.loads(cd)
                except (ValueError, TypeError):
                    cd = {}
            trf_context_data = cd if isinstance(cd, dict) else {}
            trf_origen_id = str(tr[5]) if tr[5] else None
            trf_destino_id = str(tr[6]) if tr[6] else None
            trf_origen_label = tr[7] or None
            trf_destino_label = tr[8] or None
            trf_dispatched_at = tr[9]
            trf_received_at = tr[10]
    except Exception:
        log.exception("[factura_payload] transfer context_data lookup failed id=%s", pid)

    # 3c) DAI vivo por NCM (productos.ncm_code.tarifas) según origen→destino de
    #     la transferencia ligada. Igual que invoice_payload (transfers): la
    #     factura del expediente debe traer el arancel real, no un hardcode 0.14.
    ncm_dai_map = {}
    try:
        origen_iso = ""
        destino_iso = ""
        _node_ids = [x for x in (trf_origen_id, trf_destino_id) if x]
        if _node_ids:
            with connection.cursor() as c:
                c.execute(
                    "SELECT id, UPPER(COALESCE(pais_iso2, '')) "
                    "FROM nodos.nodo WHERE id = ANY(%(ids)s::uuid[])",
                    {"ids": _node_ids},
                )
                _paises = {str(rr[0]): rr[1] for rr in c.fetchall()}
            origen_iso = _paises.get(trf_origen_id or "", "")
            destino_iso = _paises.get(trf_destino_id or "", "")
        _codes = sorted({r[8] for r in rows if r[8]})
        if _codes and destino_iso:
            with connection.cursor() as c:
                c.execute(
                    "SELECT code, tarifas FROM productos.ncm_code "
                    "WHERE code = ANY(%(codes)s) AND is_active = TRUE",
                    {"codes": _codes},
                )
                for code, tarifas in c.fetchall():
                    if isinstance(tarifas, str):
                        try:
                            tarifas = json.loads(tarifas)
                        except (ValueError, TypeError):
                            tarifas = []
                    rate = None
                    for tf in (tarifas or []):
                        if (str(tf.get("origin_iso2", "")).upper() == origen_iso
                                and str(tf.get("destination_iso2", "")).upper() == destino_iso):
                            rate = tf.get("rate_pct")
                            break
                    if rate is not None:
                        ncm_dai_map[code] = float(rate) / 100.0
    except Exception:
        log.exception("[factura_payload] ncm dai rate lookup failed id=%s", pid)

    # 4) Construir líneas + totales.
    lineas = []
    units = 0
    fob = 0.0
    for r in rows:
        try:
            qty = int(float(r[3] or 0))
        except (TypeError, ValueError):
            qty = 0
        mwt = float(r[4]) if r[4] is not None else 0.0
        client = float(r[5]) if r[5] is not None else 0.0
        units += qty
        fob += qty * mwt
        lineas.append({
            "sku":               r[1] or "",
            "product_label":     r[7] or "",
            "size":              r[2] or "",
            "producto_id":       str(r[6]) if r[6] else None,
            "qty_planned":       qty,
            "qty_dispatched":    None,
            "qty_received":      None,
            "unit_value_usd":    mwt,
            "unit_cost_usd":     mwt,
            "cost_share_usd":    0.0,
            "landed_cost_usd":   None,
            "estado_discrepancia": None,
            "unit_price_mwt":    mwt,
            "unit_price_client": client,
            "operating_company_id": op_id,
            "expediente_codigo": codigo,
            "proforma_codigo":   codigo,
            "ncm":               r[8],
            "dai_rate":          ncm_dai_map.get(r[8]),
            # Sprint 2026-06-10 · SAP y nodo por línea (modal del Cronograma).
            "sap":               r[10] or "",
            "nodo":              r[11] or "",
        })

    landed = fob + extra

    # Sprint 2026-06-10 (rev) · overrides manuales de días por fase.
    # `pid` puede ser expediente_id u oc_id (página OC-céntrica). Además
    # matcheamos por los expedientes REALES de las líneas resueltas
    # (l.expediente_id) — cubre el caso en que el id del export no coincide
    # 1:1 con expedientes.expediente.id/oc_id. Se prefiere el override
    # NO-vacío más recientemente actualizado.
    phase_durations = {}
    _line_exp_ids = sorted({str(r[9]) for r in rows if r[9]})
    with connection.cursor() as c:
        c.execute(
            """
            SELECT e.phase_durations_json
            FROM expedientes.expediente e
            WHERE (e.id = %(id)s::uuid
                   OR e.oc_id = %(id)s::uuid
                   OR e.id = ANY(%(line_ids)s::uuid[]))
              AND e.is_active = TRUE
            ORDER BY (e.phase_durations_json IS NOT NULL
                      AND e.phase_durations_json <> '{}'::jsonb) DESC,
                     e.updated_at DESC
            LIMIT 1
            """,
            {"id": pid, "line_ids": _line_exp_ids},
        )
        _pd_row = c.fetchone()
        _pd_val = _pd_row[0] if _pd_row else None
        # jsonb puede llegar como STRING en cursor crudo según el driver.
        if isinstance(_pd_val, str):
            try:
                _pd_val = json.loads(_pd_val)
            except (ValueError, TypeError):
                _pd_val = None
        if isinstance(_pd_val, dict):
            phase_durations = _pd_val

    return Response({
        "kind": "FACTURA_COMERCIAL",
        "doc_kind_label": "FACTURA COMERCIAL",
        "proforma_codigo": proforma_codigo or codigo,
        "oc_codigo": oc_codigo or proforma_codigo or codigo,
        "phase_durations": phase_durations,
        "shipping": _sp.get("shipping") or {},
        "packing": _sp.get("packing") or {},
        "transferencia": {
            "id":             trf_id or pid,
            "codigo":         trf_codigo or codigo,
            "legal_context":  trf_legal or "NATIONALIZATION",
            "estado":         estado,
            "ref_tracking":   trf_tracking,
            "value_usd":      fob,
            "total_cost_usd": extra,
            # context_data real de la transferencia → vista dual MWT/Cliente.
            "context_data":   trf_context_data,
        },
        "operating_company": {
            "operated_by_mwt":         operated_by_mwt,
            "operating_company_id":    op_id,
            "operating_company_label": "Muito Work Limitada" if operated_by_mwt else (cliente or "Cliente final"),
            "client_name":             cliente,
            "mwt_operating_client_id": str(MWT_OPERATING_CLIENT_ID),
            "mwt_operator_name":       "Muito Work Limitada",
        },
        "origen":  {"label": trf_origen_label or "Muito Work Limitada"},
        "destino": {"label": trf_destino_label or (cliente or "Cliente")},
        "fechas":  {
            "created_at":    _dt.date.today().isoformat(),
            "dispatched_at": trf_dispatched_at.isoformat() if trf_dispatched_at else None,
            "received_at":   trf_received_at.isoformat() if trf_received_at else None,
        },
        "personas": {},
        "lineas": lineas,
        "cost_breakdown": cost_breakdown,
        "totales": {
            "fob_total_usd":           fob,
            "extra_costs_total_usd":   extra,
            "landed_total_usd":        landed,
            "avg_landed_per_unit_usd": (landed / units) if units else 0.0,
            "units_total":             units,
            "lines_count":             len(lineas),
        },
    })
