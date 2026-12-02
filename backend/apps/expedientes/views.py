"""
=====================================================================
MWT.ONE · apps.expedientes.views
Agente responsable: [AG-BACKEND]

Expone:
  /api/ocs/           (OcViewSet)
  /api/expedientes/   (ExpedienteViewSet)
  /api/lineas/        (LineaViewSet)
  /api/documentos/    (DocumentoViewSet)

Cada ViewSet ofrece full CRUD + select_* + kpis.

Acciones avanzadas (state machine):
  POST /api/expedientes/{id}/confirm-sap/  ·  C5 RegisterSAPConfirmation
       → genera ART-04, transiciona REGISTRO → PRODUCCION
=====================================================================
"""
import copy
import io
import json
import logging
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.response import Response

from apps.core.constants import MWT_OPERATING_CLIENT_ID
from apps.storage.services import delete_object as _storage_delete
from apps.core.scoped_querysets import (
    filter_by_user_clients,
    _is_bypass,
    scoped_expediente_ids,
)

from .models import (
    Oc, Expediente, Linea, Documento,
    EstadoOcCat, EstadoExpedienteCat, ModoOperacionCat, IncotermCat,
    TransicionCat, EventLog, OcrParsingLog,
)
from .serializers import (
    OcSerializer, OcListSerializer,
    ExpedienteSerializer, ExpedienteListSerializer,
    LineaSerializer, DocumentoSerializer,
    TransicionCatSerializer, EventLogSerializer, OcrParsingLogSerializer,
)

log = logging.getLogger(__name__)


# ══════════════════════════════════════════════════════════════════════
# Guard anti-mutación para roles CLIENT_*
#
# Los endpoints de /api/expedientes/, /api/ocs/, /api/lineas/,
# /api/documentos/ SON admin-facing. El cliente B2B NUNCA debe poder
# hacer POST/PATCH/PUT/DELETE acá — sus flujos de creación van por
# /api/expedientes/create-from-oc/ (wizard, con HARD SHIELD dentro).
#
# Esta guard devuelve una Response 403 si el caller es CLIENT, o None
# (pasa a la acción original) si es staff interno.
# ══════════════════════════════════════════════════════════════════════
_CLIENT_ROLES = {"client_b2b", "cliente", "client"}


def _normalize_storage_key(raw, *, bucket: str = "mwt-one"):
    """Convierte un `storage_url` persistido en la *object key* limpia del bucket.

    Tolera los 3 formatos históricos que hay en `expedientes.documento`:
      · KEY directa     → 'documento/<uuid>/file.pdf'            (se devuelve igual)
      · URL firmada GET → 'http://host:9000/mwt-one/<key>?X-Amz-...'  (matchmaker)
      · URL firmada PUT → 'http://host:9000/mwt-one/<key>?X-Amz-...'  (wizard legacy)

    En los dos últimos casos extrae la key del path quitando el host, el
    nombre del bucket y el query-string de la firma SigV4.

    Devuelve `None` si no hay key utilizable (vacío o marcador `dynamic://`),
    para que el caller responda `available:false` en vez de inventar un
    fallback que termina en `NoSuchKey`.
    """
    if not raw:
        return None
    raw = str(raw).strip()
    if not raw or raw.startswith("dynamic://"):
        return None
    if raw.startswith("http://") or raw.startswith("https://"):
        from urllib.parse import urlparse, unquote  # noqa: PLC0415
        path = unquote(urlparse(raw).path or "").lstrip("/")
        if bucket and path.startswith(bucket + "/"):
            path = path[len(bucket) + 1:]
        else:
            parts = path.split("/", 1)
            path = parts[1] if len(parts) == 2 else path
        return path or None
    return raw


def _viewer_role_upper(request) -> str:
    """Devuelve el rol del usuario en MAYÚSCULAS (string seguro, '' si N/A)."""
    user = getattr(request, "user", None)
    if user is None:
        return ""
    role = (getattr(user, "role_default", "") or
            getattr(user, "role", "") or "")
    try:
        return str(role).upper()
    except (TypeError, ValueError):
        return ""


def _is_client_viewer(request) -> bool:
    """True si el usuario es CLIENT_* (rol del Portal B2B).

    Reglas:
      · is_superuser → False (Admin total), salvo override explícito.
      · role_default que empieza con CLIENT_* → True.
      · rol legacy `client` / `cliente` / `client_b2b` → True.
      · Header `X-Viewport-Role: CLIENT` (override desde Tweaks Panel
        en frontend, solo aplicable si el user tiene legal_entity_ids
        asignados — i.e. tiene empresas para hacer scope).
    """
    user = getattr(request, "user", None)
    if user is None:
        return False

    # Sprint 2026-05-21 · Override viewport explícito desde frontend.
    # Si el admin/CEO usa el Tweaks Panel para verse como CLIENT, el
    # frontend manda `X-Viewport-Role: CLIENT` y aquí lo respetamos —
    # SIEMPRE que el usuario tenga legal_entity_ids (sin scope, mostrar
    # como admin igual).
    hdr_viewport = (request.headers.get("X-Viewport-Role") or "").upper()
    if hdr_viewport == "CLIENT":
        leis = list(getattr(user, "legal_entity_ids", None) or [])
        if leis:
            return True

    if getattr(user, "is_superuser", False):
        return False
    role_upper = _viewer_role_upper(request)
    if role_upper.startswith("CLIENT_"):
        return True
    role_lower = role_upper.lower()
    if role_lower in _CLIENT_ROLES:
        return True
    return False


def _is_admin_viewer(request) -> bool:
    """True si el usuario es Admin / CEO / superuser.

    Sprint 2026-05-06 · audiencia ADMIN_ONLY (ART-04 SAP, etc.).
    Solo este conjunto reducido ve documentos y artefactos marcados
    como ADMIN_ONLY. Staff interno de MWT y CLIENT_* quedan fuera.
    """
    user = getattr(request, "user", None)
    if user is None:
        return False
    if getattr(user, "is_superuser", False):
        return True
    role_upper = _viewer_role_upper(request)
    return role_upper in ("ADMIN", "CEO")


def _deny_client_mutation(request, action_label: str = ""):
    """Si el usuario es CLIENT B2B, devuelve Response 403. Si no, None."""
    role = (getattr(request.user, "role", "") or "").lower()
    if role in _CLIENT_ROLES:
        log.warning(
            "Mutation denied: role=%s user=%s action=%s path=%s",
            role, getattr(request.user, "email", "?"),
            action_label, getattr(request, "path", "?"),
        )
        from rest_framework.response import Response as _Resp  # noqa: PLC0415
        return _Resp(
            {
                "detail": "El portal B2B no permite mutaciones en expedientes desde el rol CLIENT.",
                "hint":   "Usa POST /api/expedientes/create-from-oc/ desde tu portal.",
                "role":   role,
                "action": action_label,
            },
            status=403,
        )
    return None


# ════════════════════════════════════════════════════════════
# OC
# ════════════════════════════════════════════════════════════
def decide_split(*, split_ids, active_line_ids, client_changed,
                 split_quantities, new_qty_by_id, split_intent,
                 has_lines_updated):
    """Decide si un PATCH edit-full debe PARTIR el expediente o editar in-place.

    Ola 5 · 2026-11-03 · función pura y testeable (antes vivía inline y un
    cambio de cantidad partía el expediente). Reglas:

      · Sin `split_ids` → nunca hay split.
      · Cambio de cliente → split (comportamiento histórico).
      · Split parcial REAL: la cantidad a separar es menor a la cantidad
        NUEVA enviada para esa línea (`lines_updated`).
      · Subconjunto de líneas: split sólo si el cliente lo pidió
        (`split_intent`) o si no se está actualizando ninguna cantidad
        (compat con el frontend viejo: "mover líneas" sin tocar qty).

    Devuelve `(is_real_split, detalle)` para loguear/diagnosticar.
    """
    split_id_set = {str(x) for x in (split_ids or []) if x}
    detail = {
        "client_changed": bool(client_changed),
        "subset_split": False,
        "partial_qty_split": False,
        "split_intent": bool(split_intent),
    }
    if not split_id_set:
        return False, detail

    detail["subset_split"] = split_id_set != {str(x) for x in (active_line_ids or [])}

    partial = False
    for lid in split_id_set:
        new_q = (new_qty_by_id or {}).get(lid)
        if new_q is None:
            continue
        try:
            sep = float((split_quantities or {}).get(lid, new_q))
        except (TypeError, ValueError):
            sep = float(new_q)
        if sep < float(new_q):
            partial = True
            break
    detail["partial_qty_split"] = partial

    is_split = bool(
        client_changed
        or partial
        or (detail["subset_split"] and (split_intent or not has_lines_updated))
    )
    return is_split, detail


class OcViewSet(viewsets.ViewSet):
    required_module = "expedientes"

    def list(self, request):
        qs = Oc.objects.filter(is_active=True).order_by("-issued_at", "-created_at")
        # Sprint 2026-05-22 · scope multi-tenant. OC tiene client_id pero NO
        # operating_company_id (eso se materializa en el expediente). Solo
        # filtramos por client_id; el caso "operator-sin-cliente" se cubre
        # en ExpedienteViewSet.list con scope dual.
        qs = filter_by_user_clients(qs, request.user, client_field="client_id")
        mapping = {
            "client":    "client_id",
            "brand":     "brand_id",
            "proveedor": "proveedor_id",
            "estado":    "estado",
            "moneda":    "moneda",
            "credit_band": "credit_band",
        }
        for param, field in mapping.items():
            v = request.query_params.get(param)
            if v:
                qs = qs.filter(**{field: v})
        q = request.query_params.get("q")
        if q:
            qs = qs.filter(codigo__icontains=q)
        return Response(OcListSerializer(qs, many=True).data)

    def retrieve(self, request, pk=None):
        # Lookup tolerante: UUID o codigo. Mismo patrón que Expediente.
        o = None
        try:
            o = Oc.objects.get(pk=pk, is_active=True)
        except Oc.DoesNotExist:
            o = None
        except Exception:
            o = None
        if o is None:
            # Sprint 2026-06-13 · oc.codigo YA NO es único (se permiten OCs
            # duplicadas por PO). El lookup por codigo puede devolver varias;
            # tomamos la más reciente activa.
            o = (Oc.objects.filter(codigo=pk, is_active=True)
                   .order_by("-issued_at", "-created_at").first())
            if o is None:
                return Response({"detail": "OC no existe"}, status=404)
        # Scope check: la OC debe pertenecer al pool de clientes del usuario.
        scoped = filter_by_user_clients(
            Oc.objects.filter(pk=o.id, is_active=True),
            request.user,
            client_field="client_id",
        )
        if not scoped.exists():
            return Response({"detail": "OC no existe"}, status=404)
        return Response(OcSerializer(o, context={"request": request}).data)

    def create(self, request):
        denied = _deny_client_mutation(request, action_label="oc.create")
        if denied is not None: return denied
        s = OcSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        s.save(id=uuid.uuid4())   # bypass read_only_fields=("id",)
        return Response(s.data, status=201)

    def update(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="oc.update")
        if denied is not None: return denied
        try:
            o = filter_by_user_clients(
                Oc.objects.filter(pk=pk),
                request.user,
                client_field="client_id",
            ).first()
        except Exception:
            o = None
        if o is None:
            # Fallback por codigo, scopeado igualmente.
            o = filter_by_user_clients(
                Oc.objects.filter(codigo=pk).order_by("-issued_at", "-created_at"),
                request.user,
                client_field="client_id",
            ).first()
        if o is None:
            return Response({"detail": "OC no existe"}, status=404)
        s = OcSerializer(o, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data)
    partial_update = update

    def destroy(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="oc.destroy")
        if denied is not None: return denied
        affected = filter_by_user_clients(
            Oc.objects.filter(pk=pk),
            request.user,
            client_field="client_id",
        ).update(is_active=False)
        if affected == 0:
            # Fallback por codigo
            affected = filter_by_user_clients(
                Oc.objects.filter(codigo=pk).order_by("-issued_at", "-created_at")[:1],
                request.user,
                client_field="client_id",
            ).update(is_active=False)
        if affected == 0:
            return Response({"detail": "OC no existe"}, status=404)
        return Response(status=204)

    # ── Selects ────────────────────────────────────────
    @action(detail=False, methods=["get"])
    def select_estados(self, request):
        return Response([{"codigo": e.codigo, "label": e.label, "color": e.color}
                         for e in EstadoOcCat.objects.all()])

    # ── KPIs globales ─────────────────────────────────
    @action(detail=False, methods=["get"])
    def kpis(self, request):
        total = abiertas = cerradas = 0
        total_value = total_paid = 0.0
        with connection.cursor() as c:
            try:
                c.execute("""
                    SELECT COUNT(*),
                           COUNT(*) FILTER (WHERE estado NOT IN ('CERRADO','CANCELADA')),
                           COUNT(*) FILTER (WHERE estado = 'CERRADO'),
                           COALESCE(SUM(total_value),0),
                           COALESCE(SUM(total_paid),0)
                    FROM expedientes.oc
                    WHERE is_active = TRUE
                """)
                r = c.fetchone()
                total, abiertas, cerradas = r[0], r[1], r[2]
                total_value, total_paid = float(r[3]), float(r[4])
            except Exception:
                pass
        return Response({
            "total":         total,
            "abiertas":      abiertas,
            "cerradas":      cerradas,
            "total_value":   total_value,
            "total_paid":    total_paid,
            "balance":       total_value - total_paid,
        })


# ════════════════════════════════════════════════════════════
# Fases técnicas (máquina de estados) — fuente única para las claves
# válidas de `phase_durations_json` y para derivar fechas del EventLog.
# ════════════════════════════════════════════════════════════
PHASE_ORDER = [
    "REGISTRO", "PRODUCCION", "PREPARACION", "DESPACHO",
    "TRANSITO", "EN_DESTINO", "CERRADO",
]
PHASE_KEYS = set(PHASE_ORDER)


def _parse_phase_date(raw):
    """Convierte 'YYYY-MM-DD[...]' a datetime.date; None si no es válido."""
    if not raw:
        return None
    try:
        return date.fromisoformat(str(raw).strip()[:10])
    except (TypeError, ValueError):
        return None


def _recompute_phase_days(entry: dict):
    """Recalcula `days` de una entrada {start,end,days} in-place (si puede).

    Regla operativa: una fase con inicio y fin el MISMO día cuenta como 1 día
    (nunca 0). Las fases abiertas (sin fin) siguen usando hoy - inicio.
    """
    d0 = _parse_phase_date(entry.get("start"))
    d1 = _parse_phase_date(entry.get("end"))
    if d0 and d1:
        entry["days"] = max(1, (d1 - d0).days)
    elif d0:
        entry["days"] = max(0, (date.today() - d0).days)


def merge_phase_dates(current, assignments):
    """
    Fusiona fechas de fase en `phase_durations_json` respetando lo existente.

    `current`: dict actual (no se muta).
    `assignments`: iterable de (fase, campo, 'YYYY-MM-DD'), campo start|end.
    Sólo rellena campos vacíos (nunca pisa un valor manual/previo) y recalcula
    `days`. Devuelve (dict_nuevo, changed).
    """
    out = dict(current or {})
    changed = False
    for phase, field, iso in assignments:
        phase = str(phase or "").strip().upper()
        if phase not in PHASE_KEYS or field not in ("start", "end") or not iso:
            continue
        entry = out.get(phase)
        entry = dict(entry) if isinstance(entry, dict) else {}
        if entry.get(field):
            continue
        entry[field] = iso
        _recompute_phase_days(entry)
        out[phase] = entry
        changed = True
    return out, changed


def record_phase_transition(exp, previous_state, fase_to, occurred_at=None) -> bool:
    """
    Al cambiar de fase persiste el rango: cierra la fase anterior (`end`) y
    abre la nueva (`start`) con la fecha de la transición (occurred_at o hoy).
    Devuelve True si `exp.phase_durations_json` cambió (el caller debe guardar).
    """
    when = _parse_phase_date(occurred_at) or date.today()
    iso = when.isoformat()
    assignments = []
    if previous_state:
        assignments.append((previous_state, "end", iso))
    if fase_to:
        assignments.append((fase_to, "start", iso))
    new_pd, changed = merge_phase_dates(exp.phase_durations_json or {}, assignments)
    if changed:
        exp.phase_durations_json = new_pd
    return changed


def heal_phase_durations_from_events(exp) -> bool:
    """
    Completa `phase_durations_json` con las entradas de fase registradas en el
    EventLog (fuente canónica). Cubre expedientes legados que avanzaron sin
    dejar override: agrega `start` de cada fase vista y `end` de la anterior.
    Usa `phase_to` y, como respaldo (eventos SAP legados), `new_status`.
    Nunca pisa valores existentes. Devuelve True si cambió.
    """
    rows = list(
        EventLog.objects.filter(
            aggregate_type="expediente",
            aggregate_id=str(exp.id),
            is_active=True,
        ).order_by("created_at").values_list("phase_to", "new_status", "created_at")
    )
    if not rows:
        return False

    entry = {}
    first_at = None
    for phase_to, new_status, created in rows:
        if created and (first_at is None or created < first_at):
            first_at = created
        # `phase_to` es el campo canónico; eventos legados (p.ej. sap_confirmar
        # previo al fix) sólo traen `new_status` → se usa como respaldo.
        fase = (phase_to or new_status or "").strip().upper()
        if fase in PHASE_KEYS:
            if fase not in entry or created < entry[fase]:
                entry[fase] = created
    # REGISTRO no siempre emite phase_to explícito: cae al evento más antiguo.
    if first_at is not None and "REGISTRO" not in entry:
        entry["REGISTRO"] = first_at

    seq = [p for p in PHASE_ORDER if p in entry]
    assignments = []
    for i, fase in enumerate(seq):
        assignments.append((fase, "start", entry[fase].date().isoformat()))
        if i + 1 < len(seq):
            assignments.append((fase, "end", entry[seq[i + 1]].date().isoformat()))

    new_pd, changed = merge_phase_dates(exp.phase_durations_json or {}, assignments)
    if changed:
        exp.phase_durations_json = new_pd
    return changed


def fill_missing_phase_dates(exp) -> bool:
    """
    Rellena fases sin fecha repartiendo el intervalo entre dos fases ancla
    consecutivas (p.ej. Producción fin → Tránsito inicio → Preparación/Despacho).
    Nunca pisa valores existentes y sólo escribe fases realmente vacías.
    Devuelve True si `exp.phase_durations_json` cambió.
    """
    original = copy.deepcopy(exp.phase_durations_json or {})
    pd = copy.deepcopy(original)
    if not pd:
        return False

    merged_visual = (
        isinstance(pd.get("PREPARACION_DESPACHO"), dict)
        and bool(pd.get("PREPARACION_DESPACHO").get("start"))
    )

    def _rng(phase):
        entry = pd.get(phase)
        if not isinstance(entry, dict):
            return None, None
        return _parse_phase_date(entry.get("start")), _parse_phase_date(entry.get("end"))

    def _set(phase, start=None, end=None):
        entry = dict(pd.get(phase) or {})
        if start:
            entry["start"] = start.isoformat()
        if end:
            entry["end"] = end.isoformat()
        _recompute_phase_days(entry)
        pd[phase] = entry

    # 1) Cadena contigua: una fase con start pero sin end hereda el start de la
    #    siguiente fase conocida.
    for i, phase in enumerate(PHASE_ORDER):
        s, e = _rng(phase)
        if s and not e:
            for nxt in PHASE_ORDER[i + 1:]:
                ns, _ = _rng(nxt)
                if ns:
                    _set(phase, end=ns)
                    break

    # 2) Reparto de huecos entre anclas consecutivas.
    known = [i for i, p in enumerate(PHASE_ORDER) if _rng(p)[0]]
    for a, b in zip(known, known[1:]):
        k = b - a - 1
        if k <= 0:
            continue
        _, a_end = _rng(PHASE_ORDER[a])
        b_start, _ = _rng(PHASE_ORDER[b])
        if not a_end or not b_start or b_start < a_end:
            continue
        total = (b_start - a_end).days
        base, rem = divmod(total, k)
        cursor = a_end
        for n in range(k):
            step = base + (1 if n < rem else 0)
            phase = PHASE_ORDER[a + 1 + n]
            nxt = cursor + timedelta(days=step)
            if not (merged_visual and phase in ("PREPARACION", "DESPACHO")):
                _set(phase, start=cursor, end=nxt)
            cursor = nxt

    # Normalizar `days` de todas las entradas (inicio == fin → 1d).
    for _v in pd.values():
        if isinstance(_v, dict):
            _recompute_phase_days(_v)

    if pd == original:
        return False
    exp.phase_durations_json = pd
    return True


# ── A1 · harness 2026-11-09 ──────────────────────────────────────────
# El tope de 120 días dejó de cerrar expedientes por su cuenta.
#
# Contrato: LEER NUNCA ESCRIBE. El tope solo PROPONE el cierre
# (`evaluate_auto_close`, puro). Aplicarlo exige tres cosas a la vez:
# `allow_write=True`, un pago registrado y una llamada explícita. Antes, el
# GET de `phase-durations` cerraba expedientes sin evidencia: el 06/11/2026
# quedaron CERRADOS 2478, 2465, 2466, 2478B, 2479, 2513 y 2468 por leer sus
# fechas. `backend/tests/test_harness_contracts.py` lo impide de nuevo.
AUTO_CLOSE_DAYS = 120
AUTO_CLOSE_PAYMENT_STATES = ("CONFIRMADO_AI", "CONFIRMADO_HUMANO")


def evaluate_auto_close(exp) -> dict:
    """Propuesta de auto-cierre a los 120 días. Puro: no toca la base.

    Devuelve `{aplica, dias_tope, fecha_cierre, base, motivo}`. `aplica=True`
    significa "el tope venció", nunca "ya se cerró".
    """
    import datetime as _dt

    today = _dt.date.today()
    result = {
        "aplica": False,
        "dias_tope": AUTO_CLOSE_DAYS,
        "fecha_cierre": None,
        "base": None,
        "motivo": "",
    }
    if not exp or getattr(exp, "estado", None) != "EN_DESTINO":
        result["motivo"] = "no_esta_en_destino"
        return result

    pd = dict(exp.phase_durations_json or {})
    prep_info = pd.get("PREPARACION_DESPACHO") or pd.get("DESPACHO") or pd.get("PREPARACION") or {}
    prep_end_str = prep_info.get("end") if isinstance(prep_info, dict) else None

    en_destino_info = pd.get("EN_DESTINO") or {}
    en_destino_start_str = en_destino_info.get("start") if isinstance(en_destino_info, dict) else None

    base_date = None
    if prep_end_str:
        try:
            base_date = _dt.date.fromisoformat(str(prep_end_str).strip())
        except (TypeError, ValueError):
            pass
    if not base_date and en_destino_start_str:
        try:
            base_date = _dt.date.fromisoformat(str(en_destino_start_str).strip())
        except (TypeError, ValueError):
            pass
    if not base_date:
        created = getattr(exp, "created_at", None)
        base_date = created.date() if created else today

    target_close_date = base_date + _dt.timedelta(days=AUTO_CLOSE_DAYS)
    result["base"] = base_date.isoformat()
    result["fecha_cierre"] = target_close_date.isoformat()

    if today < target_close_date:
        result["motivo"] = "tope_no_vencido"
        return result

    result["aplica"] = True
    result["motivo"] = "tope_vencido"
    return result


def expediente_tiene_pago_registrado(exp) -> bool:
    """True si hay un pago confirmado del expediente.

    A1: ningún proceso cierra un expediente sin pago registrado. Ante cualquier
    error (tabla ausente, DB caída) devuelve False: falla cerrado, no cierra.
    """
    if not exp or not getattr(exp, "id", None):
        return False
    try:
        from apps.finance.models import Payment
        # `direction="IN"` = MWT cobra (cliente/distribuidor). Un egreso (OUT)
        # no prueba que el pedido se cobró, así que no habilita el cierre.
        return Payment.objects.filter(
            expediente_id=exp.id,
            is_active=True,
            estado__in=AUTO_CLOSE_PAYMENT_STATES,
            direction="IN",
        ).exists()
    except Exception as e:  # noqa: BLE001
        logging.getLogger(__name__).warning(
            "A1 expediente_tiene_pago_registrado falló exp=%s: %s", getattr(exp, "id", "?"), e
        )
        return False


def check_auto_close_en_destino(exp, *, allow_write: bool = False) -> dict:
    """Evalúa el tope de 120 días y, solo con `allow_write`, cierra.

    Sin `allow_write` es una consulta pura: devuelve la propuesta y el motivo
    por el que no se aplicó. Con `allow_write` sigue exigiendo pago registrado.
    """
    proposal = evaluate_auto_close(exp)
    proposal["aplicado"] = False
    if not proposal.get("aplica"):
        return proposal
    if not allow_write:
        proposal["bloqueado"] = "sin_permiso_de_escritura"
        return proposal
    if not expediente_tiene_pago_registrado(exp):
        proposal["bloqueado"] = "sin_pago_registrado"
        return proposal
    if not apply_auto_close(exp, proposal):
        # Otra sesión lo movió entre la evaluación y el cierre: no miente.
        proposal["bloqueado"] = "no_aplicable"
        return proposal
    proposal["aplicado"] = True
    return proposal


def apply_auto_close(exp, proposal: dict | None = None) -> bool:
    """Aplica el cierre propuesto. Única vía que escribe el auto-cierre.

    Escribe el expediente y deja rastro en EventLog. La llama solo
    `check_auto_close_en_destino(..., allow_write=True)`.
    """
    import datetime as _dt

    proposal = proposal or evaluate_auto_close(exp)
    if not proposal.get("aplica") or not exp or exp.estado != "EN_DESTINO":
        return False

    # A1 · última barrera: el escritor también exige pago registrado, así un
    # caller nuevo no puede reabrir el bug del 06/11 llamándolo directo.
    if not expediente_tiene_pago_registrado(exp):
        return False

    pd = dict(exp.phase_durations_json or {})
    target_close_date = _dt.date.fromisoformat(proposal["fecha_cierre"])
    en_destino_info = pd.get("EN_DESTINO") or {}
    en_destino_start_str = en_destino_info.get("start") if isinstance(en_destino_info, dict) else None
    en_destino_start = en_destino_start_str or proposal["base"]
    try:
        d_start = _dt.date.fromisoformat(en_destino_start)
        en_destino_days = max(0, (target_close_date - d_start).days)
    except Exception:
        en_destino_days = AUTO_CLOSE_DAYS

    pd["EN_DESTINO"] = {
        "start": en_destino_start,
        "end": target_close_date.isoformat(),
        "days": en_destino_days,
    }
    pd["CERRADO"] = {
        "start": target_close_date.isoformat(),
        "end": target_close_date.isoformat(),
        "days": 0,
    }

    previous_state = exp.estado
    exp.estado = "CERRADO"
    exp.phase_durations_json = pd
    exp.last_event_at = timezone.now()
    exp.phase_signal = "ON_TRACK"
    exp.save(update_fields=["estado", "phase_durations_json", "last_event_at", "phase_signal", "updated_at"])

    try:
        EventLog.objects.create(
            id=uuid.uuid4(),
            correlation_id=uuid.uuid4(),
            event_type="expediente.phase_transition",
            aggregate_type="expediente",
            aggregate_id=exp.id,
            action_source="SYSTEM_AUTO_CLOSE",
            previous_status=previous_state,
            new_status="CERRADO",
            phase_from=previous_state,
            phase_to="CERRADO",
            payload={
                "from": previous_state,
                "to": "CERRADO",
                "label": "Auto-cierre 120d con pago registrado",
                "note": "Cierre automático a los 120 días desde fin de preparación y despacho / entrada a destino",
                "auto_closed": True,
                "harness_fix": "A1",
            },
            emitted_by_role="system",
            is_active=True,
        )
    except Exception as e:
        logging.getLogger(__name__).warning("EventLog auto_close falló para exp %s: %s", exp.id, e)

    return True


# ════════════════════════════════════════════════════════════
# Expediente
# ════════════════════════════════════════════════════════════
class ExpedienteViewSet(viewsets.ViewSet):
    required_module = "expedientes"

    def list(self, request):
        # Sprint 2026-07-15 (CEO) · el listado se ordena por fecha de
        # REGISTRO (created_at DESC): el último expediente ingresado se ve
        # de primero (antes -last_event_at movía filas viejas al tope al
        # recibir cualquier evento).
        qs = Expediente.objects.filter(is_active=True).order_by("-created_at")
        mapping = {
            "oc":             "oc_id",
            "client":         "client_id",
            "brand":          "brand_id",
            "estado":         "estado",
            "modo_operacion": "modo_operacion",
            "phase_signal":   "phase_signal",
            "credit_band":    "credit_band",
            # Sprint 2026-08-19 · filtro por fusión (members de un fusion_id)
            # para que el MCP resuelva qué expedientes componen una fusión.
            "fusion":         "fusion_id",
        }
        for param, field in mapping.items():
            v = request.query_params.get(param)
            if v:
                qs = qs.filter(**{field: v})
        is_blocked = request.query_params.get("is_blocked")
        if is_blocked in ("true", "false"):
            qs = qs.filter(is_blocked=(is_blocked == "true"))
        q = request.query_params.get("q")
        if q:
            qs = qs.filter(codigo__icontains=q)

        # Sprint 2026-05-06 / fix 2026-05-21 / rev 2026-05-21b · Aislamiento de
        # visibilidad por rol con scope dual (client_id ∪ operating_company_id).
        #
        # Para CLIENT_*: ve expedientes donde su pool (legal_entity_ids)
        # intersecta con `client_id` (cliente final) O con `operating_company_id`
        # (operador). Admin/CEO/staff: sin filtro.
        #
        # Cambio rev 2026-05-21b (CEO directive): operadores externos que MWT
        # gestiona en su nombre tenían 0 expedientes visibles porque solo
        # aparecían como `operating_company_id`, no como `client_id`. El OR
        # corrige esto. La fuga histórica documentada (un CLIENT con MWT en su
        # pool viendo TODO lo operado por MWT) deja de aplicar porque MWT
        # nunca debe estar en `legal_entity_ids` de un CLIENT real —
        # responsabilidad del módulo /usuarios/ no asignar MWT a CLIENT_*.
        # Sprint 2026-05-22 · scope unificado (R3 · POL_VISIBILIDAD).
        # TODO rol que no sea superadmin/admin se limita a su pool
        # (manager, operator, finance, viewer, client_b2b). El helper
        # devuelve qs.none() si el user no-bypass tiene legal_entity_ids=[].
        # Scope dual: client_id ∪ operating_company_id.
        qs = filter_by_user_clients(
            qs, request.user,
            client_field="client_id",
            extra_fields=("operating_company_id",),
        )
        # Sprint 2026-06-11 · Auditoría Fable5 (N+1): precomputar las
        # referencias (proformas/OCs/SAPs) en 3-4 queries TOTALES en vez
        # de 4-5 por fila dentro del serializer.
        #
        # Sprint 2026-09-11 · paginación opcional (backward-compatible):
        #   ?limit=20&offset=0  → {count, limit, offset, results}
        #   sin `limit`         → array completo (contrato actual intacto
        #                         para Sidebar/Pipeline/MCP que agregan).
        # Así el listado escala a miles sin traer todo cuando el caller
        # pide una página.
        from .serializers import build_expediente_ref_batches, build_expediente_rollups, _viewer_is_client
        raw_limit  = request.query_params.get("limit")
        raw_offset = request.query_params.get("offset")
        limit_i  = None
        offset_i = 0
        try:
            if raw_limit not in (None, ""):
                limit_i = int(raw_limit)
                if limit_i <= 0:
                    limit_i = None
            if raw_offset not in (None, ""):
                offset_i = max(0, int(raw_offset))
        except (TypeError, ValueError):
            limit_i, offset_i = None, 0

        if limit_i is not None:
            count = qs.count()
            rows = list(qs[offset_i:offset_i + limit_i])
        else:
            count = None
            rows = list(qs)

        ctx = {"request": request}
        ctx.update(build_expediente_ref_batches(rows, is_client=_viewer_is_client(request.user)))
        # Rollups batched (order_value/total_client/total_mwt + nombre de
        # cliente/operador): el listado queda autosuficiente.
        ctx.update(build_expediente_rollups(rows))
        # Ola 5 · 2026-11-03 · dinero con la MISMA definición que el detalle
        # (una sola tanda de queries para toda la página).
        from .financials import totals_for as _totals_for
        ctx["totals"] = _totals_for([r.id for r in rows])
        data = ExpedienteListSerializer(rows, many=True, context=ctx).data
        if limit_i is not None:
            return Response({
                "count":   count,
                "limit":   limit_i,
                "offset":  offset_i,
                "results": data,
            })
        return Response(data)

    def retrieve(self, request, pk=None):
        # Lookup tolerante: el `pk` puede venir como UUID (canónico) o
        # como `codigo` legible (ej. EXP-2026-0001 desde URLs guardadas).
        # 1) Intentar UUID primero. Si pk no es UUID válido, ValueError /
        #    django.core.exceptions.ValidationError saltan; los atrapamos.
        # 2) Fallback por codigo.
        e = None
        try:
            e = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            e = None
        except Exception:
            # pk no es UUID parseable (formato corto / con guiones tipo
            # codigo). Lo manejamos con el fallback por codigo.
            e = None
        if e is None:
            try:
                e = Expediente.objects.get(codigo=pk, is_active=True)
            except Expediente.DoesNotExist:
                return Response({"detail": "Expediente no existe"}, status=404)
        # Scope check: client_id U operating_company_id deben estar en el
        # pool del usuario. Esto cierra enumeración por codigo secuencial.
        scoped = filter_by_user_clients(
            Expediente.objects.filter(pk=e.id, is_active=True),
            request.user,
            client_field="client_id",
            extra_fields=("operating_company_id",),
        )
        if not scoped.exists():
            return Response({"detail": "Expediente no existe"}, status=404)
        return Response(ExpedienteSerializer(e, context={"request": request}).data)

    def create(self, request):
        # HARD SHIELD: CLIENT B2B nunca crea por este endpoint admin.
        denied = _deny_client_mutation(request, action_label="expediente.create")
        if denied is not None:
            return denied
        # Etapa 1 · OPERACIÓN ÚNICA de creación: delegamos al orquestador
        # canónico create-from-oc (el mismo que usan el portal y el MCP).
        # Normalizamos el payload interno (talla→size, cantidad→qty) y
        # devolvemos el expediente serializado para no romper el wizard.
        try:
            raw = dict(request.data or {})
        except Exception:
            raw = {}
        raw_lines = raw.get("lines") or (raw.get("ocr_payload") or {}).get("lines") or []
        ocr_payload = dict(raw.get("ocr_payload") or {})
        if raw_lines and not ocr_payload.get("lines"):
            norm_lines = []
            for l in raw_lines:
                if not isinstance(l, dict):
                    continue
                nl = {
                    "sku": l.get("sku"),
                    "size": l.get("size") or l.get("talla"),
                    "qty": l.get("qty") if l.get("qty") is not None else l.get("cantidad"),
                }
                for k in ("producto_id", "unit_price_client", "unit_price_mwt", "commission_pct"):
                    if l.get(k) is not None:
                        nl[k] = l.get(k)
                if l.get("price_override"):
                    nl["price_override"] = True
                norm_lines.append(nl)
            ocr_payload["lines"] = norm_lines
        norm = dict(raw)
        norm["ocr_payload"] = ocr_payload
        try:
            request._full_data = norm
        except Exception:
            pass
        try:
            from apps.expedientes.views_wizard import create_from_oc_impl
            resp = create_from_oc_impl(request)
        except DRFValidationError as ve:
            return Response({"detail": "validation_error", "errors": ve.detail}, status=400)
        except Exception as e:
            log.exception("[expediente.create] unhandled exception")
            return Response({"detail": f"server_error: {type(e).__name__}",
                             "error": str(e)[:500]}, status=500)
        # Adaptar la respuesta al contrato legacy (expediente serializado).
        data = resp.data if isinstance(resp.data, dict) else {}
        exp_id = (((data.get("expediente") or {}).get("id")) or data.get("expediente_id"))
        if getattr(resp, "status_code", None) in (200, 201) and exp_id:
            e = Expediente.objects.filter(pk=exp_id).first()
            if e is not None:
                out = Response(ExpedienteSerializer(e, context={"request": request}).data,
                               status=getattr(resp, "status_code", 201))
                if "X-Idempotent-Replay" in resp:
                    out["X-Idempotent-Replay"] = resp["X-Idempotent-Replay"]
                elif getattr(resp, "status_code", None) == 200:
                    out["X-Idempotent-Replay"] = "true"
                return out
        return resp

    @action(detail=True, methods=["post"], url_path="anular")
    def anular(self, request, pk=None):
        """B8 · Anula un expediente (conserva la fila y sus documentos).
        Requiere `motivo`. Bloquea si hay factura emitida o pago registrado."""
        denied = _deny_client_mutation(request, action_label="expediente.anular")
        if denied is not None:
            return denied
        e = Expediente.objects.filter(pk=pk, is_active=True).first()
        if not e:
            return Response({"detail": "Expediente no existe"}, status=404)
        motivo = (request.data.get("motivo") or "").strip()
        if not motivo:
            return Response({"detail": "motivo requerido"}, status=400)
        try:
            inv = Decimal(str(e.total_invoiced or 0))
            paid = Decimal(str(e.total_paid or 0))
        except Exception:
            inv = paid = Decimal("0")
        if inv > 0 or paid > 0:
            return Response({"detail": "no_se_puede_anular_con_factura_o_pago"}, status=400)
        with transaction.atomic():
            with connection.cursor() as c:
                c.execute("""
                    UPDATE expedientes.expediente
                       SET is_active = FALSE, anulado_at = NOW(),
                           anulacion_motivo = %s, updated_at = NOW()
                     WHERE id = %s::uuid
                """, [motivo, str(e.id)])
            try:
                from apps.tareas import services as _tserv
                for codigo in ("SOLICITAR_FECHA_PRODUCCION", "RECONFIRMAR_PRODUCCION",
                               "PREPARAR_DESPACHO", "REVISAR_ITINERARIO", "SEGUIMIENTO_SIN_RESPUESTA"):
                    _tserv.cancelar_auto(e.id, codigo, f"expediente anulado: {motivo}",
                                         getattr(request.user, "id", None))
            except Exception:
                pass
        return Response({"ok": True, "anulado": str(e.id), "motivo": motivo})

    @action(detail=True, methods=["post"], url_path="recrear")
    def recrear(self, request, pk=None):
        """B8 · Recrea el expediente como identidad nueva en REGISTRO (sin SAP),
        conserva el anterior y enlaza el reemplazo. `client_id` opcional."""
        denied = _deny_client_mutation(request, action_label="expediente.recrear")
        if denied is not None:
            return denied
        exp = Expediente.objects.filter(pk=pk, is_active=True).first()
        if not exp:
            return Response({"detail": "Expediente no existe"}, status=404)
        new_client_id = request.data.get("client_id") or (str(exp.client_id) if exp.client_id else None)
        motivo = (request.data.get("motivo") or "").strip() or "recreado"
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT id::text FROM expedientes.linea "
                    "WHERE expediente_id = %s::uuid AND is_active = TRUE", [str(exp.id)])
                line_ids = [r[0] for r in cursor.fetchall()]
                if not line_ids:
                    return Response({"detail": "expediente_sin_lineas"}, status=400)
                res = self._split_lines_to_new_expediente(
                    cursor=cursor, exp=exp, line_ids=line_ids,
                    new_op=(str(exp.operating_company_id) if exp.operating_company_id else None),
                    new_client_id=new_client_id,
                    forma_pago=exp.forma_pago, payment_days=exp.credit_days_cliente,
                )
                if not res or not res.get("new_expediente_id"):
                    return Response({"detail": "no_se_pudo_recrear"}, status=400)
                new_id = str(res["new_expediente_id"])
                cursor.execute(
                    "UPDATE expedientes.expediente SET replaces_expediente_id = %s::uuid, updated_at = NOW() "
                    "WHERE id = %s::uuid", [str(exp.id), new_id])
                cursor.execute("""
                    UPDATE expedientes.expediente
                       SET replacement_expediente_id = %s::uuid, anulado_at = NOW(),
                           anulacion_motivo = %s, is_active = FALSE, updated_at = NOW()
                     WHERE id = %s::uuid
                """, [new_id, motivo, str(exp.id)])
        return Response({"ok": True, "new_expediente_id": new_id,
                         "replaces": str(exp.id), "motivo": motivo}, status=201)

    @action(detail=True, methods=["get"], url_path="referencias")
    def referencias(self, request, pk=None):
        """Etapa 1 · Formaliza OC -> expedientes -> proforma y detecta
        referencias ambiguas (proforma en varios expedientes o varias
        proformas en un expediente)."""
        e = (Expediente.objects.filter(pk=pk, is_active=True).first()
             or Expediente.objects.filter(codigo=pk, is_active=True).first())
        if not e:
            return Response({"detail": "Expediente no existe"}, status=404)
        with connection.cursor() as c:
            c.execute("""SELECT DISTINCT codigo FROM expedientes.documento
                          WHERE expediente_id = %s::uuid AND kind = 'PROFORMA'
                            AND is_active AND COALESCE(codigo, '') <> ''""", [str(e.id)])
            proformas = [r[0] for r in c.fetchall()]
            oc = None
            expedientes = []
            if e.oc_id:
                c.execute("SELECT codigo FROM expedientes.oc WHERE id = %s::uuid", [str(e.oc_id)])
                r = c.fetchone()
                oc = {"id": str(e.oc_id), "codigo": r[0] if r else None}
                c.execute("""
                    SELECT ex.id::text, ex.codigo, ex.estado,
                           (SELECT d.codigo FROM expedientes.documento d
                             WHERE d.expediente_id = ex.id AND d.kind = 'PROFORMA'
                               AND d.is_active AND COALESCE(d.codigo, '') <> ''
                             ORDER BY d.created_at DESC LIMIT 1) AS proforma
                      FROM expedientes.expediente ex
                     WHERE ex.oc_id = %s::uuid AND ex.is_active
                     ORDER BY ex.codigo
                """, [str(e.oc_id)])
                expedientes = [{"id": x[0], "codigo": x[1], "estado": x[2], "proforma": x[3]}
                               for x in c.fetchall()]
            ambiguous = []
            if proformas:
                c.execute("""
                    SELECT d.codigo, COUNT(DISTINCT d.expediente_id) n
                      FROM expedientes.documento d
                      JOIN expedientes.expediente ex ON ex.id = d.expediente_id
                     WHERE d.kind = 'PROFORMA' AND d.is_active AND ex.is_active
                       AND d.codigo = ANY(%s)
                     GROUP BY d.codigo HAVING COUNT(DISTINCT d.expediente_id) > 1
                """, [proformas])
                ambiguous += [{"tipo": "proforma_multi_expediente", "codigo": cod, "expedientes": n}
                              for cod, n in c.fetchall()]
            if len(proformas) > 1:
                ambiguous.append({"tipo": "expediente_multi_proforma", "codigos": proformas})
        return Response({
            "expediente": {"id": str(e.id), "codigo": e.codigo},
            "oc": oc,
            "expedientes": expedientes,
            "proformas": proformas,
            "ambiguous": ambiguous,
        })

    def _do_create(self, request):
        # Sprint Wizard Simplificado (2026-04-29):
        #   El wizard manda payload mínimo (client_id + estado + lines[])
        #   sin id ni codigo. Aquí auto-generamos ambos antes de validar
        #   y separamos las lines para crearlas después del expediente.
        payload = dict(request.data) if hasattr(request.data, "items") else {}
        # request.data puede ser QueryDict — pasarlo a dict mutable
        try:
            payload = {k: request.data.get(k) for k in request.data.keys()}
        except Exception:
            payload = dict(request.data)

        # Sprint 2026-05-06 · operador del expediente.
        # Default: MWT_OPERATING_CLIENT_ID (Muito Work Limitada). Si el
        # admin manda operating_company_id explicito en el payload, se
        # respeta. Si es CLIENT_* (no debería llegar aquí por la guard,
        # pero por defensa) forzamos al client_id del usuario.
        operating_company_id = (
            payload.get("operating_company_id") or MWT_OPERATING_CLIENT_ID
        )
        payload["operating_company_id"] = operating_company_id

        # Auto-generar codigo si no viene
        if not payload.get("codigo"):
            year = date.today().year
            with connection.cursor() as c:
                c.execute(
                    "SELECT COUNT(*) FROM expedientes.expediente WHERE codigo LIKE %s",
                    [f"EXP-{year}-%"],
                )
                n = (c.fetchone() or [0])[0]
            payload["codigo"] = f"EXP-{year}-{(n + 1):04d}"

        # Separar lines del payload del Expediente (no es campo del modelo)
        # request.data es QueryDict → toma getlist para arrays
        raw_lines = None
        if hasattr(request.data, "getlist"):
            raw_lines = request.data.getlist("lines") or None
        if raw_lines is None:
            raw_lines = payload.pop("lines", None)
        else:
            payload.pop("lines", None)

        # ── Auto-crear OC si no viene oc_id ────────────────────────
        # El wizard simplificado no pide OC explícitamente, pero la
        # jerarquía de la UI espera que cada expediente tenga una OC
        # padre (vista intermedia /expedientes/<oc_id>). Generamos una
        # OC mínima en estado EMITIDA con codigo PO-YYYY-NNNN si el
        # payload no la trae. R6 (sin FK) — el vínculo expediente.oc_id
        # es solo lógico.
        # IMPORTANTE: usamos prefijo `PO-` (Purchase Order) para mantener
        # la convención de la data legacy (PO-2026-04100, etc.) y evitar
        # split-brain de prefijos OC- vs PO-.
        if not payload.get("oc_id"):
            year = date.today().year
            with connection.cursor() as c:
                # Contamos AMBOS prefijos legacy (PO- y OC-) para el
                # secuencial siguiente, y nos quedamos con el max.
                c.execute("""
                    SELECT COALESCE(MAX(
                        CASE
                            WHEN codigo ~ '^(PO|OC)-[0-9]+-[0-9]+$'
                            THEN CAST(split_part(codigo, '-', 3) AS INTEGER)
                            ELSE 0
                        END
                    ), 0)
                    FROM expedientes.oc
                    WHERE codigo LIKE %s OR codigo LIKE %s
                """, [f"PO-{year}-%", f"OC-{year}-%"])
                n_oc = (c.fetchone() or [0])[0]
            new_oc_id = uuid.uuid4()
            new_oc_codigo = f"PO-{year}-{(n_oc + 1):05d}"
            with connection.cursor() as c:
                c.execute("""
                    INSERT INTO expedientes.oc (
                        id, codigo, client_id, brand_id,
                        estado, moneda, issued_at, notas,
                        is_active, created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s,
                        'EMITIDA', %s, NOW(), %s,
                        TRUE, NOW(), NOW()
                    )
                """, [
                    str(new_oc_id), new_oc_codigo,
                    payload.get("client_id"), payload.get("brand_id"),
                    payload.get("moneda") or "USD",
                    f"Auto-creada por wizard simplificado para expediente {payload['codigo']}",
                ])
            payload["oc_id"] = str(new_oc_id)

        s = ExpedienteSerializer(data=payload)
        s.is_valid(raise_exception=True)
        new_id = uuid.uuid4()
        s.save(id=new_id)

        # Crear las líneas (R6: sin FK; usamos raw insert defensivo)
        oc_id_val = payload.get("oc_id")
        line_count = 0
        line_errors = []
        if isinstance(raw_lines, list) and raw_lines:
            # ── Resolver precio cliente UNA VEZ por producto (frozen) ──
            # El precio se calcula con el WATERFALL COMEX (mismo que usa
            # /api/commercial/resolve_client_price/):
            #   1) CPA (Client-Product Assignment override)
            #   2) PriceListVersion + GradeItem (mejor PLV vigente)
            #   3) Early-Payment Tier (descuento por days_req)
            # Si todo falla, fallback a producto.precio_lista.
            #
            # El precio queda CONGELADO en linea.unit_price → la historia
            # de la OC es inmutable contra cambios futuros del catálogo.
            from apps.commercial.views import compute_client_price

            client_id_val = payload.get("client_id")
            # Sprint 2026-05-22 · TC USD/BRL viva (la manda el wizard portal
            # para que el backend escoja la banda Marluvas correcta al
            # resolver `unit_price_mwt` desde el snapshot del MWT.
            tc_raw = payload.get("tc_usd_brl")
            try:
                tc_usd_brl_val = float(tc_raw) if tc_raw not in (None, "", "null") else None
            except (TypeError, ValueError):
                tc_usd_brl_val = None
            paymentDays_val = 0
            try:
                paymentDays_val = int(payload.get("credit_days") or 0)
            except (TypeError, ValueError):
                paymentDays_val = 0
            # Sprint 2026-05-24 (fix v4 backend) · plazos duales separados.
            # paymentDays_val (legacy) se mantiene como espejo del cliente.
            # paymentDaysMwt_val   → plazo MWT (credit_days_mwt del payload).
            # paymentDaysClient_val → plazo cliente (credit_days_cliente).
            # Si el payload no los manda, fallback al credit_days legacy.
            paymentDaysMwt_val = 0
            try:
                paymentDaysMwt_val = int(payload.get("credit_days_mwt") or paymentDays_val or 90)
            except (TypeError, ValueError):
                paymentDaysMwt_val = paymentDays_val or 90
            paymentDaysClient_val = 0
            try:
                paymentDaysClient_val = int(payload.get("credit_days_cliente") or paymentDays_val or 90)
            except (TypeError, ValueError):
                paymentDaysClient_val = paymentDays_val or 90
            # Sprint 2026-05-06 · "snapshot dual" de precios.
            # price_map_mwt    → precio para Muito Work Limitada (visible
            #                    a Admin/CEO/staff).
            # price_map_client → precio para el cliente final del exp
            #                    (visible a CLIENT_*).
            # `price_map` (legacy) queda como alias del precio del operador
            # — si operating_company_id == MWT, apunta a price_map_mwt;
            # si es el client_id, apunta a price_map_client.
            price_map_mwt    = {}
            price_map_client = {}
            brand_by_pid     = {}   # pid → brand_id (uuid str)
            sku_by_pid       = {}   # pid → sku
            try:
                unique_pids = {str(ln.get("producto_id")) for ln in raw_lines
                               if isinstance(ln, dict) and ln.get("producto_id")}
                unique_pids = {p for p in unique_pids if isinstance(p, str) and len(p) == 36}
                if unique_pids:
                    with connection.cursor() as c:
                        placeholders = ",".join(["%s::uuid"] * len(unique_pids))
                        # BUG FIX 2026-05-06: la columna en productos.producto
                        # se llama `marca_id`, no `brand_id`. Además leemos
                        # `precio_mwt` (override CEO directo) y el JSON
                        # `especificaciones.client_prices` que es donde el
                        # ProductFormView guarda los overrides por cliente
                        # ($36.46 MWT, $47.74 SonDel, $37 Sonepar, etc.).
                        c.execute(f"""
                            SELECT id::text,
                                   sku,
                                   marca_id::text,
                                   precio_lista,
                                   precio_mwt,
                                   COALESCE(especificaciones->'client_prices', '{{}}'::jsonb) AS client_prices
                              FROM productos.producto
                             WHERE id IN ({placeholders})
                        """, list(unique_pids))

                        def _to_decimal(v):
                            try:
                                d = Decimal(str(v))
                                return d if d > 0 else None
                            except (TypeError, ValueError, ArithmeticError):
                                return None

                        for pid, sku_db, brand_id, pl, p_mwt_override, client_prices_json in c.fetchall():
                            # Sprint 2026-05-22 · acumulamos brand y sku por pid
                            # para resolver el snapshot Marluvas MWT en el loop
                            # de líneas más abajo (operatingMode='mwt').
                            if brand_id:
                                brand_by_pid[pid] = brand_id
                            if sku_db:
                                sku_by_pid[pid]   = sku_db
                            # `client_prices_json` es un dict { cliente_id: precio }
                            # (puede venir ya parseado por psycopg2 si es JSONB).
                            cp_map = client_prices_json or {}
                            if isinstance(cp_map, str):
                                try:
                                    cp_map = json.loads(cp_map)
                                except (TypeError, ValueError):
                                    cp_map = {}

                            # ── Precio MWT (perspectiva Muito Work) ──
                            # Prioridad:
                            #   1) especificaciones.client_prices[MWT_ID]   (override directo)
                            #   2) productos.producto.precio_mwt           (override CEO global)
                            #   3) waterfall COMEX con cliente=MWT
                            #   4) productos.producto.precio_lista
                            p_mwt = _to_decimal(cp_map.get(MWT_OPERATING_CLIENT_ID)
                                                or cp_map.get(str(MWT_OPERATING_CLIENT_ID)))
                            if p_mwt is None:
                                p_mwt = _to_decimal(p_mwt_override)
                            if p_mwt is None and brand_id and sku_db:
                                try:
                                    p_mwt = compute_client_price(
                                        client_id  = MWT_OPERATING_CLIENT_ID,
                                        brand_id   = brand_id,
                                        product_sku= sku_db,
                                        days_req   = 0,
                                    )
                                except Exception as e:
                                    log.warning("[expediente.create] waterfall MWT pid=%s: %s", pid, e)
                                    p_mwt = None
                            if p_mwt is not None and p_mwt > 0:
                                price_map_mwt[pid] = p_mwt
                            else:
                                try:
                                    price_map_mwt[pid] = Decimal(str(pl or 0))
                                except (TypeError, ValueError):
                                    price_map_mwt[pid] = Decimal("0")

                            # ── Precio cliente final ──
                            # Prioridad:
                            #   1) especificaciones.client_prices[client_id]
                            #   2) waterfall COMEX (CPA → PriceListVersion → EPP)
                            #   3) Fallback al precio MWT
                            p_cli = None
                            if client_id_val:
                                p_cli = _to_decimal(cp_map.get(str(client_id_val))
                                                    or cp_map.get(client_id_val))
                            if p_cli is None and client_id_val and brand_id and sku_db:
                                try:
                                    p_cli = compute_client_price(
                                        client_id  = client_id_val,
                                        brand_id   = brand_id,
                                        product_sku= sku_db,
                                        days_req   = 0,
                                    )
                                except Exception as e:
                                    log.warning("[expediente.create] waterfall CLIENT pid=%s: %s", pid, e)
                                    p_cli = None
                            if p_cli is not None and p_cli > 0:
                                price_map_client[pid] = p_cli
                            else:
                                # Fallback al precio MWT ya resuelto.
                                price_map_client[pid] = price_map_mwt[pid]
            except Exception as e:
                # Subimos a ERROR para que NO se pierda en logs si la query
                # principal del waterfall vuelve a romperse (caso brand_id
                # vs marca_id que dejó precios en 0 silenciosamente).
                log.exception("[expediente.create] price_map fetch failed: %s", e)
                price_map_mwt    = {}
                price_map_client = {}

            with connection.cursor() as c:
                for ln in raw_lines:
                    if not isinstance(ln, dict):
                        continue
                    sku   = (ln.get("sku") or "").strip().upper()[:64]
                    if not sku:
                        continue
                    talla = (ln.get("talla") or "").strip().upper()[:16] or None
                    cantidad = ln.get("cantidad") or ln.get("qty") or 0
                    try:
                        cantidad = int(cantidad)
                    except (TypeError, ValueError):
                        cantidad = 0
                    if cantidad <= 0:
                        continue
                    # Precio congelado: lookup en price_map_* por producto_id.
                    # Fallback: 0 (línea sin producto resuelto, ej. SKU libre).
                    pid = str(ln.get("producto_id")) if ln.get("producto_id") else None
                    unit_price_mwt    = (price_map_mwt.get(pid, Decimal("0"))
                                         if pid else Decimal("0"))
                    unit_price_client = (price_map_client.get(pid, Decimal("0"))
                                         if pid else Decimal("0"))

                    # Sprint 2026-05-22 · OVERRIDE del payload con snapshot dual.
                    # El wizard del portal `/portal/nueva-oc` (paso 3) resuelve
                    # el precio con el snapshot Marluvas del CLIENTE FINAL y lo
                    # manda en `lines[].unit_price`. Eso fija `unit_price_client`
                    # honesto (lo que el cliente vio en pantalla).
                    #
                    # Para `unit_price_mwt` (perspectiva CEO/MWT) necesitamos
                    # OTRO snapshot — el del cliente "Muito Work Limitada"
                    # (com_pct=0%, brl_override=144.46) que tiene precios más
                    # bajos por la ausencia de comisión. Solo aplica cuando
                    # operating_company_id == MWT_OPERATING_CLIENT_ID; si el
                    # operador es el cliente final, ambos snapshots coinciden.
                    raw_unit_price = ln.get("unit_price")
                    override_price = None
                    if raw_unit_price is not None:
                        try:
                            cand = Decimal(str(raw_unit_price))
                            if cand > 0:
                                override_price = cand
                        except (TypeError, ValueError, InvalidOperation):
                            override_price = None
                    if override_price is not None:
                        # Cliente final: el precio del payload es la fuente de verdad.
                        unit_price_client = override_price
                        # MWT: por defecto el mismo precio del cliente; si el
                        # operador es MWT intentamos leer el snapshot MWT real.
                        unit_price_mwt = override_price
                        if str(operating_company_id) == MWT_OPERATING_CLIENT_ID:
                            try:
                                from apps.commercial.services import (  # noqa: PLC0415
                                    get_client_price_matrix,
                                )
                                brand_for_line = brand_by_pid.get(pid)
                                sku_for_line   = sku_by_pid.get(pid) or sku
                                if brand_for_line and sku_for_line:
                                    mwt_matrix = get_client_price_matrix(
                                        client_id   = MWT_OPERATING_CLIENT_ID,
                                        brand_id    = brand_for_line,
                                        product_sku = sku_for_line,
                                        tc_usd_brl  = tc_usd_brl_val,
                                    )
                                    if mwt_matrix and mwt_matrix.get("ok"):
                                        # Tomar el precio del plazo seleccionado
                                        # (credit_days). Si no existe en la banda
                                        # MWT, caemos al base del snapshot MWT.
                                        plazos = mwt_matrix.get("plazos") or []
                                        # Sprint 2026-05-24 (fix v4) · usar plazo MWT, NO el del cliente.
                                        wanted = next(
                                            (p for p in plazos
                                             if int(p.get("dias") or 0) == paymentDaysMwt_val),
                                            None,
                                        )
                                        base = next(
                                            (p for p in plazos if p.get("is_base")),
                                            None,
                                        )
                                        picked = wanted or base
                                        if picked:
                                            try:
                                                cand_mwt = Decimal(str(picked.get("price")))
                                                if cand_mwt > 0:
                                                    unit_price_mwt = cand_mwt
                                            except (TypeError, ValueError, InvalidOperation):
                                                pass
                            except Exception as e:
                                log.warning(
                                    "[expediente.create] snapshot MWT falló para "
                                    "sku=%s brand=%s tc=%s plazo_mwt=%s · %s",
                                    sku, brand_by_pid.get(pid), tc_usd_brl_val,
                                    paymentDaysMwt_val, e,
                                )

                    # Sprint 2026-07-15 · OVERRIDE MANUAL del admin (Paso 3 del
                    # wizard). Si la línea trae price_override=true con
                    # unit_price_client / unit_price_mwt explícitos (>0), esos
                    # valores MANDAN sobre cualquier derivación del motor —
                    # regla "el precio manual manda". Aplica por SKU (el front
                    # replica el override a todas las líneas del mismo SKU).
                    if ln.get("price_override"):
                        def _dec_pos(v):
                            try:
                                d = Decimal(str(v))
                                return d if d > 0 else None
                            except (TypeError, ValueError, InvalidOperation):
                                return None
                        _ov_c = _dec_pos(ln.get("unit_price_client"))
                        _ov_m = _dec_pos(ln.get("unit_price_mwt"))
                        if _ov_c is not None:
                            unit_price_client = _ov_c
                        if _ov_m is not None:
                            unit_price_mwt = _ov_m

                    # Legacy unit_price = el precio que le toca al OPERADOR.
                    unit_price = (unit_price_mwt
                                  if str(operating_company_id) == MWT_OPERATING_CLIENT_ID
                                  else unit_price_client)
                    total_price = (unit_price * Decimal(cantidad)).quantize(Decimal("0.01"))

                    # Schema real (70_expedientes.sql + C0_expedientes_operating_company.sql):
                    #   id, oc_id (NOT NULL), expediente_id, producto_id,
                    #   sku, size (NO 'talla'), qty, unit_cost, unit_price,
                    #   unit_price_mwt, unit_price_client (sprint 2026-05-06),
                    #   total_price, sap, transport_mode, production_date,
                    #   estado, is_active, ...
                    try:
                        c.execute("""
                            INSERT INTO expedientes.linea (
                                id, oc_id, expediente_id, producto_id,
                                sku, size, qty,
                                unit_price, unit_price_mwt, unit_price_client,
                                total_price,
                                estado, is_active, created_at, updated_at
                            ) VALUES (
                                %s, %s, %s, %s,
                                %s, %s, %s,
                                %s, %s, %s,
                                %s,
                                'PENDIENTE_SAP', TRUE, NOW(), NOW()
                            )
                        """, [
                            str(uuid.uuid4()),
                            str(oc_id_val) if oc_id_val else None,
                            str(new_id),
                            pid,
                            sku, talla, cantidad,
                            unit_price, unit_price_mwt, unit_price_client,
                            total_price,
                        ])
                        line_count += 1
                    except Exception as e:
                        log.warning("[expediente.create] no pude insertar linea sku=%s: %s", sku, e)
                        line_errors.append({
                            "sku": sku,
                            "size": str(talla) if talla is not None else None,
                            "error": str(e)[:200],
                        })

            # Etapa 1 · ninguna línea puede fallar en silencio: si hubo
            # errores, abortamos el alta completa (rollback) con 400.
            if line_errors:
                raise DRFValidationError({"lines": line_errors})

            # Actualizar lines_count en la OC para que el resumen sea coherente
            if oc_id_val and line_count > 0:
                try:
                    with connection.cursor() as c:
                        c.execute("""
                            UPDATE expedientes.oc
                               SET lines_count = COALESCE(lines_count, 0) + %s,
                                   updated_at  = NOW()
                             WHERE id = %s
                        """, [line_count, str(oc_id_val)])
                except Exception as e:
                    log.warning("[expediente.create] no pude actualizar OC.lines_count: %s", e)

        # B6 · paridad con el portal: registrar el documento OC (kind='OC') y,
        # si viene archivo, guardarlo en MinIO. Idempotente (no duplica OC doc).
        try:
            if oc_id_val:
                storage_url = None
                file_ext = None
                file_size = 0
                try:
                    up = request.FILES.get("file")
                except Exception:
                    up = None
                if up is not None:
                    try:
                        import io as _io
                        from apps.storage.services import make_object_key, put_object_stream
                        data_bytes = up.read()
                        key = make_object_key("documento", up.name)
                        put_object_stream(key, _io.BytesIO(data_bytes),
                                          content_type=up.content_type or "application/octet-stream")
                        storage_url = key
                        file_size = len(data_bytes)
                        file_ext = up.name.rsplit(".", 1)[-1].lower() if "." in up.name else None
                    except Exception as e:
                        log.warning("[expediente.create] no pude subir OC file: %s", e)
                author = (getattr(request.user, "email", None)
                          or getattr(request.user, "email_plain", None) or "system")
                with connection.cursor() as c:
                    c.execute("SELECT codigo FROM expedientes.oc WHERE id=%s::uuid", [str(oc_id_val)])
                    row = c.fetchone()
                    oc_codigo = row[0] if row else None
                    c.execute("SELECT 1 FROM expedientes.documento "
                              "WHERE oc_id=%s::uuid AND kind='OC' AND is_active LIMIT 1",
                              [str(oc_id_val)])
                    if c.fetchone() is None:
                        po_codigo = (payload.get("po_number") or oc_codigo or "").strip() or None
                        c.execute("""
                            INSERT INTO expedientes.documento
                              (id, oc_id, expediente_id, kind, codigo, file_ext,
                               file_size_bytes, storage_url, author, fecha, audience,
                               is_active, created_at, updated_at)
                            VALUES (%s, %s::uuid, %s::uuid, 'OC', %s, %s,
                                    %s, %s, %s, CURRENT_DATE, 'CLIENT',
                                    TRUE, NOW(), NOW())
                        """, [str(uuid.uuid4()), str(oc_id_val), str(new_id),
                              po_codigo, file_ext, file_size, storage_url, author])
        except Exception as e:
            log.warning("[expediente.create] no pude registrar documento OC: %s", e)

        # Etapa 1 · unificación de registros: el alta interna deja los mismos
        # registros que el portal (ART-01 + evento de creación). Best-effort.
        try:
            import json as _json
            _corr = uuid.uuid4()
            _oc_codigo_evt = None
            with connection.cursor() as c:
                if oc_id_val:
                    c.execute("SELECT codigo FROM expedientes.oc WHERE id=%s::uuid", [str(oc_id_val)])
                    _r = c.fetchone()
                    _oc_codigo_evt = _r[0] if _r else None
                _auth = (getattr(request.user, "email", None)
                         or getattr(request.user, "email_plain", None) or "system")
                _role = str(getattr(request.user, "role_default", None)
                            or getattr(request.user, "role", None) or "INTERNAL")
                c.execute("""
                    INSERT INTO expedientes.artifact_instances
                      (id, expediente_id, oc_id, artifact_code, kind, codigo,
                       ocr_status, ocr_engine, ocr_confidence, ocr_payload,
                       action_source, correlation_id, author, fecha,
                       visibility_tier, is_active, created_at, updated_at,
                       operating_company_id, forma_pago, payment_days)
                    VALUES (%s, %s::uuid, %s::uuid, 'ART-01', 'OC Cliente', %s,
                            'DONE', 'manual', 0, %s::jsonb,
                            'C1', %s::uuid, %s, CURRENT_DATE,
                            'INTERNAL', TRUE, NOW(), NOW(),
                            %s::uuid, %s, %s)
                """, [str(uuid.uuid4()), str(new_id),
                      (str(oc_id_val) if oc_id_val else None),
                      (payload.get("po_number") or _oc_codigo_evt),
                      _json.dumps({"source": "internal_wizard", "lines_count": line_count}),
                      str(_corr), _auth,
                      (str(operating_company_id) if operating_company_id else None),
                      payload.get("forma_pago"),
                      (int(payload.get("credit_days_cliente")) if payload.get("credit_days_cliente") else None)])
                c.execute("""
                    INSERT INTO pipeline.event_log
                      (id, correlation_id, event_type, aggregate_type, aggregate_id,
                       action_source, previous_status, new_status, payload,
                       emitted_by_role, is_active, created_at, updated_at,
                       phase_from, phase_to)
                    VALUES (%s, %s::uuid, 'expediente.created', 'expediente', %s::uuid,
                            'C1', NULL, 'REGISTRO', %s::jsonb,
                            %s, TRUE, NOW(), NOW(), NULL, 'REGISTRO')
                """, [str(uuid.uuid4()), str(_corr), str(new_id),
                      _json.dumps({"source": "internal_wizard", "lines_count": line_count,
                                   "oc_codigo": _oc_codigo_evt}), _role])
        except Exception as e:
            log.warning("[expediente.create] no pude registrar ART-01/evento: %s", e)

        return Response(s.data, status=201)

    def update(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="expediente.update")
        if denied is not None: return denied
        try:
            e = filter_by_user_clients(
                Expediente.objects.filter(pk=pk),
                request.user,
                client_field="client_id",
                extra_fields=("operating_company_id",),
            ).first()
        except Exception:
            e = None
        if e is None:
            e = filter_by_user_clients(
                Expediente.objects.filter(codigo=pk),
                request.user,
                client_field="client_id",
                extra_fields=("operating_company_id",),
            ).first()
        if e is None:
            return Response({"detail": "Expediente no existe"}, status=404)
        s = ExpedienteSerializer(e, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        # G26 · el lugar del código de OC depende del transporte: si el PATCH
        # fijó/cambió el modo, se ajusta el segmento (país ↔ aeropuerto IATA).
        # Nunca toca un PO del cliente; fail-safe dentro del helper.
        if any(k in request.data for k in ("freight_mode", "transport_mode")):
            try:
                from .codigo_expediente import resegmentar_codigo_oc

                resegmentar_codigo_oc(
                    s.instance,
                    freight_mode=getattr(s.instance, "freight_mode", None),
                    transport_mode=request.data.get("transport_mode"),
                )
            except Exception:  # noqa: BLE001 - el PATCH no se cae por esto
                log.exception("[expediente.update] re-segmentación falló")
        return Response(s.data)
    partial_update = update

    def destroy(self, request, pk=None):
        # Soft-delete: is_active=False. El listado filtra por is_active=true,
        # asi que el expediente desaparece de la UI pero queda auditable.
        #
        # Sprint 2026-06-13 · CASCADE OC: al borrar el ULTIMO expediente
        # activo de una OC, la OC tambien se soft-deletea. Sin esto la OC
        # quedaba huerfana ACTIVA y su `codigo` (PO) seguia ocupado, asi que
        # el re-registro del mismo PO desde el portal chocaba con el UNIQUE
        # de codigo. Combinado con el indice parcial `oc_codigo_active_uniq`
        # (ver database/03_oc_codigo_partial_unique.sql), libera el numero
        # para re-registro.
        denied = _deny_client_mutation(request, action_label="expediente.destroy")
        if denied is not None: return denied
        # Lookup tolerante: pk puede ser UUID o codigo (mismo patron que retrieve).
        # Scope check antes de cualquier mutación.
        exp = None
        try:
            exp = filter_by_user_clients(
                Expediente.objects.filter(pk=pk),
                request.user,
                client_field="client_id",
                extra_fields=("operating_company_id",),
            ).first()
        except Exception:
            exp = None
        if exp is None:
            try:
                exp = filter_by_user_clients(
                    Expediente.objects.filter(codigo=pk),
                    request.user,
                    client_field="client_id",
                    extra_fields=("operating_company_id",),
                ).first()
            except Exception:
                exp = None
        if exp is None:
            return Response({"detail": "Expediente no existe"}, status=404)

        oc_id = getattr(exp, "oc_id", None)
        Expediente.objects.filter(pk=exp.id).update(is_active=False)

        # CASCADE: soft-delete la OC si ya no le quedan expedientes activos.
        if oc_id:
            try:
                with connection.cursor() as c:
                    c.execute(
                        """
                        UPDATE expedientes.oc o
                           SET is_active = FALSE,
                               updated_at = NOW()
                         WHERE o.id = %s::uuid
                           AND o.is_active = TRUE
                           AND NOT EXISTS (
                                 SELECT 1 FROM expedientes.expediente e
                                  WHERE e.oc_id = o.id AND e.is_active = TRUE)
                        """,
                        [str(oc_id)],
                    )
            except Exception as e:
                log.warning("[expediente.destroy] cascade OC %s fallo: %s", oc_id, e)
        return Response(status=204)

    # ── Selects ────────────────────────────────────────
    @action(detail=False, methods=["get"])
    def select_estados(self, request):
        return Response([
            {"codigo": e.codigo, "label": e.label, "color": e.color,
             "orden": e.orden, "baseline_dias": e.baseline_dias}
            for e in EstadoExpedienteCat.objects.all()
        ])

    @action(detail=False, methods=["get"])
    def select_modos(self, request):
        return Response([{"codigo": m.codigo, "label": m.label, "descripcion": m.descripcion}
                         for m in ModoOperacionCat.objects.all()])

    @action(detail=False, methods=["get"])
    def select_incoterms(self, request):
        return Response([{"codigo": i.codigo, "label": i.label}
                         for i in IncotermCat.objects.all()])

    # ── KPIs ──────────────────────────────────────────
    @action(detail=False, methods=["get"])
    def kpis(self, request):
        """KPIs del header de `/expedientes`.

        Sprint 2026-05-17:
          · Aísla por rol (R3): CLIENT_* ve solo expedientes de sus
            legal_entity_ids.
          · Agrega margen ponderado real vs proyectado y `payables` (lo que
            falta por salir a fábricas/logística).
          · Cada KPI puede ser NULL si no hay datos suficientes — el front
            oculta la tarjeta cuando es NULL (no muestra 0 fake).
        """
        is_client = _is_client_viewer(request)

        # Construcción del filtro WHERE
        where = ["is_active = TRUE"]
        params = []
        if is_client:
            scope = list(getattr(request.user, "legal_entity_ids", []) or [])
            if not scope:
                # CLIENT_* sin scope → todo NULL (no hay datos suyos)
                return Response({
                    "total": 0, "activos": 0, "bloqueados": 0,
                    "total_invoiced": None, "total_paid": None,
                    "receivables": None, "payables": None,
                    "weighted_real_margin": None, "weighted_proj_margin": None,
                    "margin_drift": None,
                    "credit_60_75": 0, "credit_75_plus": 0,
                    "factory_delayed": 0,
                })
            # Rev 2026-05-21b · Scope dual: client_id ∪ operating_company_id.
            # Alineado con ExpedienteViewSet.list(): operadores externos que
            # solo aparecen como operating_company_id ahora ven sus KPIs.
            # Responsabilidad del módulo /usuarios/ no asignar MWT a CLIENT_*.
            placeholders = ",".join(["%s"] * len(scope))
            where.append(
                f"(client_id IN ({placeholders}) OR operating_company_id IN ({placeholders}))"
            )
            params.extend(scope)
            params.extend(scope)

        where_sql = " AND ".join(where)

        out = {
            "total": 0, "activos": 0, "bloqueados": 0,
            "total_invoiced": None, "total_paid": None,
            "receivables": None, "payables": None,
            "weighted_real_margin": None, "weighted_proj_margin": None,
            "margin_drift": None,
            "credit_60_75": 0, "credit_75_plus": 0,
            "factory_delayed": 0,
        }
        with connection.cursor() as c:
            try:
                c.execute(f"""
                    SELECT
                      COUNT(*),
                      COUNT(*) FILTER (WHERE estado <> 'CERRADO'),
                      COUNT(*) FILTER (WHERE is_blocked = TRUE),
                      COALESCE(SUM(total_invoiced), 0),
                      COALESCE(SUM(total_paid), 0),
                      COALESCE(SUM(balance), 0),
                      COALESCE(SUM(
                        GREATEST(total_cost
                                 - LEAST(total_cost,
                                         COALESCE(pg_verified,0) + COALESCE(pg_released,0)),
                                 0)
                      ), 0),
                      COUNT(*) FILTER (WHERE credit_days > 60 AND credit_days <= 75),
                      COUNT(*) FILTER (WHERE credit_days > 75),
                      COUNT(*) FILTER (WHERE factory_delay = TRUE),
                      COALESCE(
                        SUM(real_margin * total_invoiced)
                          / NULLIF(SUM(total_invoiced), 0),
                        NULL
                      ),
                      COALESCE(
                        SUM(projected_margin * total_invoiced)
                          / NULLIF(SUM(total_invoiced), 0),
                        NULL
                      )
                    FROM expedientes.expediente
                    WHERE {where_sql}
                """, params)
                r = c.fetchone()
                total      = int(r[0] or 0)
                invoiced   = float(r[3]) if r[3] is not None else None
                paid       = float(r[4]) if r[4] is not None else None
                receiv     = float(r[5]) if r[5] is not None else None
                payables   = float(r[6]) if r[6] is not None else None
                wreal      = float(r[10]) if r[10] is not None else None
                wproj      = float(r[11]) if r[11] is not None else None
                drift      = (wreal - wproj) if (wreal is not None and wproj is not None) else None

                out = {
                    "total":               total,
                    "activos":             int(r[1] or 0),
                    "bloqueados":          int(r[2] or 0),
                    # Si el total es 0 reportamos NULL para que el front oculte
                    # las tarjetas (auto-hide cuando no hay datos).
                    "total_invoiced":      invoiced if total > 0 else None,
                    "total_paid":          paid     if total > 0 else None,
                    "receivables":         receiv   if total > 0 else None,
                    "payables":            payables if total > 0 else None,
                    "weighted_real_margin": wreal,
                    "weighted_proj_margin": wproj,
                    "margin_drift":         drift,
                    "credit_60_75":         int(r[7] or 0),
                    "credit_75_plus":       int(r[8] or 0),
                    "factory_delayed":      int(r[9] or 0),
                }
            except Exception as exc:  # noqa: BLE001 — log estructurado y degradar
                import logging
                logging.getLogger(__name__).warning(
                    "kpis() failed for role=%s err=%s",
                    "CLIENT" if is_client else "ADMIN", exc,
                )
        return Response(out)

    # ── Líneas de un expediente ───────────────────────
    @action(detail=True, methods=["get"])
    def lineas(self, request, pk=None):
        qs = Linea.objects.filter(expediente_id=pk, is_active=True).order_by("sku", "size")
        return Response(LineaSerializer(qs, many=True, context={"request": request}).data)

    # ── Documentos de un expediente ───────────────────
    @action(detail=True, methods=["get"])
    def documentos(self, request, pk=None):
        qs = Documento.objects.filter(expediente_id=pk, is_active=True).order_by("-fecha", "-created_at")
        return Response(DocumentoSerializer(qs, many=True).data)

    # ══════════════════════════════════════════════════════
    # PIPELINE · Motor de fases (BLOQUE 4)
    #   POST /api/expedientes/{id}/transition/
    #     body: { fase_to, idempotence_token?, note?, documento_id? }
    #   GET  /api/expedientes/{id}/events/
    #   GET  /api/expedientes/kanban/
    #   GET  /api/expedientes/select-transiciones/
    # ══════════════════════════════════════════════════════
    @action(detail=False, methods=["get"], url_path="select-transiciones")
    def select_transiciones(self, request):
        fase_from = request.query_params.get("fase_from")
        qs = TransicionCat.objects.filter(is_active=True)
        if fase_from:
            qs = qs.filter(fase_from=fase_from)
        return Response(TransicionCatSerializer(qs, many=True).data)

    @action(detail=True, methods=["get"])
    def events(self, request, pk=None):
        """Event log de un expediente — trail append-only (C1..C11)."""
        qs = EventLog.objects.filter(
            aggregate_type="expediente",
            aggregate_id=pk,
            is_active=True,
        ).order_by("-created_at")
        limit = int(request.query_params.get("limit") or 200)
        return Response(EventLogSerializer(qs[:limit], many=True).data)

    # ── Días por fase (override manual · Sprint 2026-06-10) ──────────
    #   GET   /api/expedientes/{id}/phase-durations/  → overrides actuales
    #   PATCH/POST                                     → guarda (ADMIN/CEO)
    # Body: {"REGISTRO": 3, "TRANSITO": 12, "PRODUCCION": null}
    #   · null / "" elimina el override de esa fase.
    #   · La duración real sigue derivándose del EventLog; esto sólo
    #     prioriza el valor manual en el detalle y en el Cronograma del
    #     Resumen de Exportación.
    # Claves técnicas + la fase visual fusionada (PREPARACION_DESPACHO).
    _PHASE_KEYS = PHASE_KEYS | {"PREPARACION_DESPACHO"}

    @action(detail=True, methods=["get", "post", "patch"], url_path="phase-durations")
    def phase_durations(self, request, pk=None):
        """Overrides manuales de días por fase del expediente."""
        from django.core.exceptions import ValidationError as _DjValidationError
        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no encontrado"}, status=404)
        except (ValueError, _DjValidationError):
            return Response({"detail": "expediente_id inválido"}, status=400)

        if request.method.upper() == "GET":
            # A1 · lectura pura. El self-heal y el relleno de huecos se calculan
            # en memoria para la respuesta, pero NO se guardan; y el tope de 120
            # días ya no cierra nada desde una lectura: solo se informa. La
            # propuesta se calcula sobre lo guardado (igual que el POST).
            proposal = evaluate_auto_close(exp)
            try:
                heal_phase_durations_from_events(exp)
                fill_missing_phase_dates(exp)
            except Exception as e:
                log.warning("phase_durations GET heal falló exp=%s: %s", exp.id, e)
            payload = {"phase_durations": exp.phase_durations_json or {}}
            if proposal.get("aplica"):
                payload["auto_close_propuesta"] = proposal
            return Response(payload)

        denied = _deny_client_mutation(request, action_label="expediente.phase_durations")
        if denied is not None:
            return denied

        data = request.data or {}
        if not isinstance(data, dict):
            return Response({"detail": "payload debe ser objeto {FASE: dias}"}, status=400)

        import datetime as _dt

        current = dict(exp.phase_durations_json or {})
        new_transito_end = None
        for k, v in data.items():
            key = str(k).strip().upper()
            if key not in self._PHASE_KEYS:
                return Response({"detail": f"fase inválida: {k}"}, status=400)
            if v is None or v == "":
                current.pop(key, None)
                continue
            # Sprint 2026-06-10 (rev2) · rango de fechas {start, end}:
            # el modal del frontend manda fechas ISO; los días se calculan
            # aquí (end - start) y se persisten junto con el rango.
            if isinstance(v, dict):
                start_str = str(v.get("start") or "").strip()
                end_str = str(v.get("end") or "").strip()
                d0 = None
                d1 = None
                if start_str:
                    try:
                        d0 = _dt.date.fromisoformat(start_str)
                    except (TypeError, ValueError):
                        return Response({"detail": f"fecha inicio inválida para {key} (YYYY-MM-DD)"}, status=400)
                if end_str:
                    try:
                        d1 = _dt.date.fromisoformat(end_str)
                    except (TypeError, ValueError):
                        return Response({"detail": f"fecha fin inválida para {key} (YYYY-MM-DD)"}, status=400)

                if d0 and d1:
                    days = (d1 - d0).days
                    if days < 0:
                        return Response({"detail": f"fecha fin anterior al inicio en {key}"}, status=400)
                    # inicio == fin cuenta como 1 día (nunca 0).
                    days = max(1, days)
                elif d0:
                    days = max(0, (_dt.date.today() - d0).days)
                elif d1:
                    days = 0
                else:
                    current.pop(key, None)
                    continue

                current[key] = {
                    "start": d0.isoformat() if d0 else None,
                    "end": d1.isoformat() if d1 else None,
                    "days": days,
                }
                # Sprint 2026-07-30 · la fecha fin de Tránsito se usa como ETA.
                if key == "TRANSITO" and d1:
                    new_transito_end = d1
                continue
            # Legacy: número de días directo.
            try:
                days = float(v)
            except (TypeError, ValueError):
                return Response({"detail": f"días inválidos para {key}"}, status=400)
            if days < 0 or days > 3650:
                return Response({"detail": f"días fuera de rango (0-3650) para {key}"}, status=400)
            current[key] = round(days, 1)

        exp.phase_durations_json = current
        if new_transito_end is not None:
            exp.eta = new_transito_end
        exp.save(update_fields=["phase_durations_json", "eta", "updated_at"])

        # A1 · guardar fechas tampoco cierra: si el tope ya venció se devuelve
        # la propuesta para que el CEO decida (con pago registrado).
        payload = {"phase_durations": exp.phase_durations_json or {}}
        proposal = evaluate_auto_close(exp)
        if proposal.get("aplica"):
            payload["auto_close_propuesta"] = proposal
        return Response(payload)

    # ── Fusión visual de expedientes (Sprint 2026-06-11 · E3) ────────
    # Una PO del cliente dividida en N partes (operadores/SAP/proforma
    # distintos) se agrupa en el listado bajo un fusion_id compartido.
    # SOLO visual: cada miembro conserva su OC, SAP, proforma, documentos
    # y pipeline. Ningún otro módulo consume estos campos.
    @action(detail=False, methods=["post"], url_path="fusionar")
    def fusionar(self, request):
        """POST /api/expedientes/fusionar/ {"expediente_ids": [...], "label"?}."""
        denied = _deny_client_mutation(request, action_label="expediente.fusionar")
        if denied is not None:
            return denied
        data = request.data or {}
        raw_ids = data.get("expediente_ids") or []
        if not isinstance(raw_ids, list) or len(raw_ids) < 2:
            return Response({"detail": "se requieren al menos 2 expediente_ids"}, status=400)
        try:
            ids = [str(uuid.UUID(str(x))) for x in raw_ids]
        except (TypeError, ValueError):
            return Response({"detail": "expediente_ids inválidos"}, status=400)
        label = (str(data.get("label") or "").strip() or None)
        if label:
            label = label[:64]
        exps = list(Expediente.objects.filter(id__in=ids, is_active=True))
        if len(exps) != len(set(ids)):
            return Response(
                {"detail": f"expedientes no encontrados ({len(exps)}/{len(set(ids))})"},
                status=404,
            )
        fid = uuid.uuid4()
        # Si un miembro ya pertenecía a otra fusión, migra a la nueva
        # (re-fusionar selección = sobrescribir).
        for e in exps:
            e.fusion_id = fid
            e.fusion_label = label
            e.save(update_fields=["fusion_id", "fusion_label", "updated_at"])
        return Response({"fusion_id": str(fid), "fusion_label": label, "members": len(exps)})

    @action(detail=False, methods=["post"], url_path="fusion-label")
    def fusion_label(self, request):
        """POST /api/expedientes/fusion-label/ {"fusion_id", "label"} — renombra el grupo."""
        denied = _deny_client_mutation(request, action_label="expediente.fusion_label")
        if denied is not None:
            return denied
        data = request.data or {}
        fid = str(data.get("fusion_id") or "").strip()
        try:
            uuid.UUID(fid)
        except (TypeError, ValueError):
            return Response({"detail": "fusion_id inválido"}, status=400)
        label = (str(data.get("label") or "").strip() or None)
        if label:
            label = label[:64]
        n = 0
        for e in Expediente.objects.filter(fusion_id=fid):
            e.fusion_label = label
            e.save(update_fields=["fusion_label", "updated_at"])
            n += 1
        if n == 0:
            return Response({"detail": "fusión no encontrada"}, status=404)
        return Response({"fusion_id": fid, "fusion_label": label, "members": n})

    @action(detail=False, methods=["post"], url_path="desfusionar")
    def desfusionar(self, request):
        """POST /api/expedientes/desfusionar/ {"fusion_id"} | {"expediente_ids"}."""
        denied = _deny_client_mutation(request, action_label="expediente.desfusionar")
        if denied is not None:
            return denied
        data = request.data or {}
        fid = str(data.get("fusion_id") or "").strip()
        raw_ids = data.get("expediente_ids") or []
        if fid:
            try:
                uuid.UUID(fid)
            except (TypeError, ValueError):
                return Response({"detail": "fusion_id inválido"}, status=400)
            qs = Expediente.objects.filter(fusion_id=fid)
        elif isinstance(raw_ids, list) and raw_ids:
            try:
                ids = [str(uuid.UUID(str(x))) for x in raw_ids]
            except (TypeError, ValueError):
                return Response({"detail": "expediente_ids inválidos"}, status=400)
            qs = Expediente.objects.filter(id__in=ids)
        else:
            return Response({"detail": "se requiere fusion_id o expediente_ids"}, status=400)
        n = 0
        for e in qs:
            e.fusion_id = None
            e.fusion_label = None
            e.save(update_fields=["fusion_id", "fusion_label", "updated_at"])
            n += 1
        return Response({"unfused": n})

    # ── Estadísticas globales de días por fase (Sprint 2026-06-10) ───
    # GET /api/expedientes/phase-stats/[?client=<uuid>]
    # Promedios calculados sobre el HISTORIAL COMPLETO (EventLog), no sólo
    # el subconjunto de un export: entrada a fase → entrada a la siguiente,
    # con los overrides manuales (phase_durations_json) reemplazando la
    # duración derivada de SU fase. Bucket por método de envío del
    # expediente (freight_mode AIR→Aereo / SEA→Maritimo).
    # Respuesta: {"phase_stats": {"Aereo": {"REGISTRO": {"avg": 5.2, "n": 3},
    # ...}, "Maritimo": {...}}}
    @action(detail=False, methods=["get"], url_path="phase-stats")
    def phase_stats(self, request):
        """Promedios globales de días por fase y método de envío."""
        client = (request.query_params.get("client") or "").strip()
        client_sql = ""
        params = {}
        if client:
            try:
                uuid.UUID(client)
            except (TypeError, ValueError):
                return Response({"detail": "client inválido"}, status=400)
            client_sql = "AND e.client_id = %(client)s::uuid"
            params["client"] = client

        order = ["REGISTRO", "PRODUCCION", "PREPARACION", "DESPACHO",
                 "TRANSITO", "EN_DESTINO", "CERRADO"]
        with connection.cursor() as c:
            # OJO: sin filtrar phase_to IS NOT NULL — el evento de CREACIÓN
            # trae phase_to NULL y lo necesitamos para sintetizar REGISTRO
            # (paridad con el Cronograma del frontend).
            c.execute(f"""
                SELECT el.aggregate_id::text, el.phase_to, el.created_at
                FROM pipeline.event_log el
                JOIN expedientes.expediente e ON e.id = el.aggregate_id
                WHERE el.aggregate_type = 'expediente'
                  AND el.is_active = TRUE
                  AND e.is_active = TRUE
                  {client_sql}
                ORDER BY el.aggregate_id, el.created_at
            """, params)
            ev_rows = c.fetchall()
            c.execute(f"""
                SELECT e.id::text, COALESCE(e.freight_mode, ''),
                       COALESCE(e.phase_durations_json, '{{}}'::jsonb)
                FROM expedientes.expediente e
                WHERE e.is_active = TRUE {client_sql}
            """, params)
            exp_rows = c.fetchall()

        modo_by_exp, over_by_exp = {}, {}
        for eid, fm, pdj in exp_rows:
            fm = (fm or "").upper()
            modo_by_exp[eid] = "Aereo" if fm == "AIR" else ("Maritimo" if fm == "SEA" else "")
            # El cursor crudo puede devolver jsonb como STRING (según el
            # driver) — sin este parse los overrides se descartaban en
            # silencio y phase-stats sólo veía las muestras del EventLog.
            if isinstance(pdj, str):
                try:
                    pdj = json.loads(pdj)
                except (ValueError, TypeError):
                    pdj = {}
            over_by_exp[eid] = pdj if isinstance(pdj, dict) else {}

        # Primera entrada a cada fase por expediente + evento más antiguo.
        entries = {}
        first_ev = {}
        for eid, fase, at in ev_rows:
            if eid not in first_ev or at < first_ev[eid]:
                first_ev[eid] = at
            fase = (fase or "").upper()
            if fase not in order:
                continue
            d = entries.setdefault(eid, {})
            if fase not in d or at < d[fase]:
                d[fase] = at
        # REGISTRO sintético: el evento de creación trae phase_to NULL, así
        # que sin esto REGISTRO nunca genera muestra (el frontend ya hace
        # este mismo fallback con el evento más antiguo).
        for eid, at0 in first_ev.items():
            d = entries.setdefault(eid, {})
            if "REGISTRO" not in d:
                d["REGISTRO"] = at0

        def _ov_days(ov):
            if isinstance(ov, dict):
                try:
                    return float(ov.get("days"))
                except (TypeError, ValueError):
                    return None
            if ov in (None, ""):
                return None
            try:
                return float(ov)
            except (TypeError, ValueError):
                return None

        # "_ALL" = agregado de TODOS los expedientes (incluye los que aún no
        # tienen método de envío) — fallback para fases independientes del
        # modo (Registro/Producción/Preparación/Despacho/En destino).
        acc = {"Aereo": {}, "Maritimo": {}, "_ALL": {}}
        all_ids = set(list(entries.keys()) + list(over_by_exp.keys()))
        for eid in all_ids:
            modo = modo_by_exp.get(eid) or ""
            buckets = ["_ALL"] + ([modo] if modo in ("Aereo", "Maritimo") else [])

            def _push(fase, days):
                for b in buckets:
                    acc[b].setdefault(fase, []).append(days)

            fases = entries.get(eid) or {}
            seq = [s for s in order if s in fases]
            over = over_by_exp.get(eid) or {}
            done = set()
            # Overrides manuales: cuentan como muestra de SU fase.
            for fase, ov in over.items():
                fase = str(fase).upper()
                days = _ov_days(ov)
                if fase in order and days is not None and days >= 0:
                    _push(fase, days)
                    done.add(fase)
            # Transiciones cerradas del EventLog (sin override).
            for i in range(len(seq) - 1):
                fase = seq[i]
                if fase in done:
                    continue
                delta = fases[seq[i + 1]] - fases[fase]
                _push(fase, max(0.0, delta.total_seconds() / 86400.0))

        # Sprint 2026-07-30 · Fusión visual PREPARACION + DESPACHO.
        # El bucket _ALL expone la fase combinada para dashboards.
        for m in acc:
            prep = acc[m].get("PREPARACION", [])
            desp = acc[m].get("DESPACHO", [])
            if prep or desp:
                merged = prep + desp
                acc[m]["PREPARACION_DESPACHO"] = merged

        out = {
            m: {f: {"avg": round(sum(v) / len(v), 2), "n": len(v)}
                for f, v in acc[m].items() if v}
            for m in acc
        }
        return Response({"phase_stats": out})

    # ─────────────────────────────────────────────────────────────────
    # GET /api/expedientes/atencion/  ·  Sprint 2026-07-20
    # "Mesa de trabajo" (Admin/CEO/superuser): expedientes que REQUIEREN
    # ATENCIÓN:
    #   · stale_state      — llevan MÁS días en su estado actual que el
    #                        promedio de esa fase (misma semántica que
    #                        phase-stats: EventLog + overrides; promedio
    #                        por método de envío si existe, si no _ALL).
    #   · missing_proforma — no tienen NINGÚN documento PROFORMA activo
    #                        (ej. el cliente creó la OC del portal y nadie
    #                        ha generado la PF). Estados terminales
    #                        (CERRADO) no se flaggean.
    # ─────────────────────────────────────────────────────────────────
    @action(detail=False, methods=["get"], url_path="atencion")
    def atencion(self, request):
        if not _is_admin_viewer(request):
            return Response({"detail": "forbidden"}, status=403)

        order = ["REGISTRO", "PRODUCCION", "PREPARACION", "DESPACHO",
                 "TRANSITO", "EN_DESTINO", "CERRADO"]
        now = timezone.now()

        with connection.cursor() as c:
            c.execute("""
                SELECT e.id::text, e.codigo, e.oc_id::text, e.client_id::text,
                       e.estado, COALESCE(e.freight_mode, ''), e.created_at,
                       e.total_cost, e.moneda, COALESCE(e.sap, '')
                  FROM expedientes.expediente e
                 WHERE e.is_active = TRUE
            """)
            exp_rows = c.fetchall()
            # EventLog — idéntico a phase_stats (sin filtrar phase_to NULL
            # para poder sintetizar REGISTRO con el evento de creación).
            c.execute("""
                SELECT el.aggregate_id::text, el.phase_to, el.created_at
                FROM pipeline.event_log el
                JOIN expedientes.expediente e ON e.id = el.aggregate_id
                WHERE el.aggregate_type = 'expediente'
                  AND el.is_active = TRUE
                  AND e.is_active = TRUE
                ORDER BY el.aggregate_id, el.created_at
            """)
            ev_rows = c.fetchall()
            c.execute("""
                SELECT e.id::text, COALESCE(e.phase_durations_json, '{}'::jsonb)
                FROM expedientes.expediente e
                WHERE e.is_active = TRUE
            """)
            over_rows = c.fetchall()
            # Sprint 2026-07-20 (rev2) · no solo existencia: también el
            # CÓDIGO de la proforma más reciente por expediente — el Ref
            # principal de la Mesa es el número de PF, no el PO ni el EXP.
            c.execute("""
                SELECT DISTINCT ON (expediente_id)
                       expediente_id::text, codigo
                  FROM expedientes.documento
                 WHERE kind = 'PROFORMA' AND is_active = TRUE
                   AND expediente_id IS NOT NULL
                 ORDER BY expediente_id, created_at DESC
            """)
            pf_by_exp = {r[0]: (r[1] or "") for r in c.fetchall()}
            c.execute("SELECT id::text, razon_social FROM clientes.cliente WHERE is_active = TRUE")
            client_name = {r[0]: (r[1] or "") for r in c.fetchall()}
            c.execute("SELECT id::text, codigo FROM expedientes.oc WHERE is_active = TRUE")
            oc_codigo = {r[0]: (r[1] or "") for r in c.fetchall()}

        # ── Entradas a fase por expediente (mismo algoritmo que phase_stats)
        entries, first_ev = {}, {}
        for eid, fase, at in ev_rows:
            if eid not in first_ev or at < first_ev[eid]:
                first_ev[eid] = at
            fase = (fase or "").upper()
            if fase not in order:
                continue
            d = entries.setdefault(eid, {})
            if fase not in d or at < d[fase]:
                d[fase] = at
        for eid, at0 in first_ev.items():
            d = entries.setdefault(eid, {})
            if "REGISTRO" not in d:
                d["REGISTRO"] = at0

        over_by_exp = {}
        for eid, pdj in over_rows:
            if isinstance(pdj, str):
                try:
                    pdj = json.loads(pdj)
                except (ValueError, TypeError):
                    pdj = {}
            over_by_exp[eid] = pdj if isinstance(pdj, dict) else {}

        def _ov_days(ov):
            if isinstance(ov, dict):
                try:
                    return float(ov.get("days"))
                except (TypeError, ValueError):
                    return None
            if ov in (None, ""):
                return None
            try:
                return float(ov)
            except (TypeError, ValueError):
                return None

        # ── Promedios por fase: _ALL + por método de envío (muestras =
        #    transiciones cerradas + overrides manuales, como phase_stats).
        acc = {"Aereo": {}, "Maritimo": {}, "_ALL": {}}
        modo_by_exp = {}
        for (eid, _cod, _oc, _cli, _est, fm, _cat, _tc, _mon, _sap) in exp_rows:
            fmu = (fm or "").upper()
            modo_by_exp[eid] = "Aereo" if fmu == "AIR" else ("Maritimo" if fmu == "SEA" else "")
        for eid in set(list(entries.keys()) + list(over_by_exp.keys())):
            modo = modo_by_exp.get(eid) or ""
            buckets = ["_ALL"] + ([modo] if modo in ("Aereo", "Maritimo") else [])

            def _push(fase, days, _b=buckets):
                for b in _b:
                    acc[b].setdefault(fase, []).append(days)

            fases = entries.get(eid) or {}
            seq = [s for s in order if s in fases]
            over = over_by_exp.get(eid) or {}
            done = set()
            for fase, ov in over.items():
                fase = str(fase).upper()
                days = _ov_days(ov)
                if fase in order and days is not None and days >= 0:
                    _push(fase, days)
                    done.add(fase)
            for i in range(len(seq) - 1):
                fase = seq[i]
                if fase in done:
                    continue
                delta = fases[seq[i + 1]] - fases[fase]
                _push(fase, max(0.0, delta.total_seconds() / 86400.0))

        avg = {
            m: {f: (sum(v) / len(v)) for f, v in acc[m].items() if v}
            for m in acc
        }

        # ── Evaluar cada expediente activo ─────────────────────────────
        items = []
        for (eid, cod, oc_id, cli, est, _fm, created_at, tc, mon, sap) in exp_rows:
            estado = (est or "REGISTRO").upper()
            fases = entries.get(eid) or {}
            entered = fases.get(estado) or created_at
            days_in_state = max(0.0, (now - entered).total_seconds() / 86400.0) if entered else 0.0
            modo = modo_by_exp.get(eid) or ""
            avg_days = (avg.get(modo) or {}).get(estado)
            if avg_days is None:
                avg_days = (avg.get("_ALL") or {}).get(estado)
            stale = bool(avg_days is not None and days_in_state > avg_days)
            # Sprint 2026-07-20 (rev2) · tres faltantes que también son
            # atención: sin número de proforma, sin número SAP y sin OC.
            missing_pf  = bool(estado != "CERRADO" and eid not in pf_by_exp)
            missing_sap = bool(estado != "CERRADO" and not (sap or "").strip())
            missing_oc  = bool(not oc_id)
            if not (stale or missing_pf or missing_sap or missing_oc):
                continue
            items.append({
                "id":                eid,
                "codigo":            cod,
                "oc_id":             oc_id,
                "oc_codigo":         oc_codigo.get(oc_id) or "",
                "client_label":      client_name.get(cli) or "",
                "estado":            estado,
                "days_in_state":     round(days_in_state, 1),
                "avg_days":          round(avg_days, 2) if avg_days is not None else None,
                "stale_state":       stale,
                "missing_proforma":  missing_pf,
                "missing_sap":       missing_sap,
                "missing_oc":        missing_oc,
                "proforma_codigo":   pf_by_exp.get(eid) or "",
                "total_cost":        str(tc or 0),
                "moneda":            mon or "USD",
                "created_at":        created_at.isoformat() if created_at else None,
            })

        # Peores primero: mayor ratio días/promedio; luego más recientes.
        def _sev(it):
            if it["stale_state"] and it["avg_days"]:
                return it["days_in_state"] / max(it["avg_days"], 0.01)
            return 0.0
        items.sort(key=lambda it: (_sev(it), it["created_at"] or ""), reverse=True)

        return Response({
            "results":   items,
            "phase_avg": {m: {f: round(v, 2) for f, v in avg[m].items()} for m in avg},
            "count":     len(items),
        })

    @action(detail=False, methods=["get"])
    def kanban(self, request):
        """Vista kanban: expedientes agrupados por fase (estado).
        Respeta filtros `client`, `brand`, `phase_signal` igual que list."""
        qs = Expediente.objects.filter(is_active=True)
        mapping = {
            "client":       "client_id",
            "brand":        "brand_id",
            "phase_signal": "phase_signal",
            "modo_operacion": "modo_operacion",
        }
        for p, f in mapping.items():
            v = request.query_params.get(p)
            if v:
                qs = qs.filter(**{f: v})

        fases_canonicas = [
            "REGISTRO", "PRODUCCION", "PREPARACION",
            "DESPACHO", "TRANSITO", "EN_DESTINO", "CERRADO",
        ]
        buckets = {f: [] for f in fases_canonicas}
        other = []
        for e in qs.order_by("-last_event_at", "-created_at"):
            row = ExpedienteListSerializer(e).data
            key = e.estado if e.estado in buckets else None
            if key:
                buckets[key].append(row)
            else:
                other.append(row)

        columns = [
            {
                "codigo": f,
                "label":  f.replace("_", " ").title(),
                "count":  len(buckets[f]),
                "items":  buckets[f],
            }
            for f in fases_canonicas
        ]
        if other:
            columns.append({
                "codigo": "OTROS",
                "label":  "Otros",
                "count":  len(other),
                "items":  other,
            })
        return Response({"columns": columns, "total": qs.count()})

    @action(detail=True, methods=["post"])
    def transition(self, request, pk=None):
        """Transiciona el expediente a una nueva fase.
        Valida contra pipeline.transicion_cat y emite evento con
        idempotence_token.
        """
        # HARD SHIELD: CLIENT B2B NUNCA mueve la state machine.
        denied = _deny_client_mutation(request, action_label="expediente.transition")
        if denied is not None: return denied
        fase_to           = (request.data.get("fase_to") or "").strip()
        idempotence_token = request.data.get("idempotence_token")
        note              = request.data.get("note")
        documento_id      = request.data.get("documento_id")
        occurred_at       = (request.data.get("occurred_at") or "").strip() or None

        if not fase_to:
            return Response({"detail": "fase_to requerido"}, status=400)

        try:
            pk_uuid = uuid.UUID(str(pk))
        except (ValueError, AttributeError):
            return Response({"detail": "Expediente no existe"}, status=404)

        try:
            exp = Expediente.objects.get(pk=pk_uuid, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)

        # Idempotencia: si token ya existe, early return.
        if idempotence_token:
            existing = EventLog.objects.filter(
                idempotence_token=idempotence_token,
                is_active=True,
            ).first()
            if existing:
                return Response({
                    "ok": True,
                    "idempotent": True,
                    "event_id": str(existing.id),
                    "expediente": ExpedienteSerializer(exp).data,
                }, status=200)

        # Validación flexible contra catálogo de transiciones.
        # Política operativa: el avance de estado es DINÁMICO. No se
        # exige `documento_id` aunque la fila del catálogo lo marque,
        # y si la fila no existe en `transicion_cat` permitimos
        # igualmente el avance con defaults (no es bloqueante). Esto
        # alinea el backend con el modal del frontend, que ya no
        # impone checklist obligatorio.
        t = TransicionCat.objects.filter(
            fase_from=exp.estado, fase_to=fase_to, is_active=True,
        ).first()

        t_label       = (t.label if t else f"{exp.estado} → {fase_to}")
        t_is_rollback = bool(t and t.is_rollback)
        t_required    = (t.requiere_documento if t else None)

        if t_required and not documento_id:
            # Antes era 400 bloqueante. Ahora solo logueamos para
            # mantener telemetría de cumplimiento sin frenar al CEO.
            log.info(
                "transition.skip_required_doc exp=%s from=%s to=%s required=%s",
                exp.id, exp.estado, fase_to, t_required,
            )

        previous_state  = exp.estado
        correlation_id  = uuid.uuid4()
        event_id        = uuid.uuid4()
        emitter_id      = getattr(request.user, "id", None)
        emitter_id      = str(emitter_id) if emitter_id else None
        emitter_role    = ("admin" if t_is_rollback else
                           (getattr(request.user, "role", None) or "system"))

        payload = {
            "from":         previous_state,
            "to":           fase_to,
            "label":        t_label,
            "is_rollback":  t_is_rollback,
            "note":         note,
            "documento_id": documento_id,
            "occurred_at":  occurred_at,
            "catalog_hit":  bool(t),
            "required_doc": t_required,
        }

        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    c.execute("""
                        UPDATE expedientes.expediente
                           SET estado = %s,
                               last_event_at = COALESCE(%s::timestamptz, now()),
                               phase_signal = CASE
                                   WHEN %s = 'CERRADO' THEN 'ON_TRACK'
                                   ELSE COALESCE(phase_signal, 'ON_TRACK')
                               END
                         WHERE id = %s::uuid
                    """, [fase_to, occurred_at, fase_to, str(exp.id)])

                    c.execute("""
                        INSERT INTO pipeline.event_log (
                            id, correlation_id, event_type, aggregate_type, aggregate_id,
                            action_source, previous_status, new_status,
                            phase_from, phase_to, payload,
                            emitted_by_id, emitted_by_role, idempotence_token, is_active
                        ) VALUES (
                            %s, %s, 'expediente.phase_transition', 'expediente', %s,
                            'C11', %s, %s,
                            %s, %s, %s::jsonb,
                            %s, %s, %s, TRUE
                        )
                    """, [
                        str(event_id), str(correlation_id), str(exp.id),
                        previous_state, fase_to,
                        previous_state, fase_to, json.dumps(payload),
                        emitter_id, emitter_role, idempotence_token,
                    ])
        except Exception as e:
            log.exception("transition atomic tx falló: %s", e)
            return Response({"detail": "transaction_failed", "error": str(e)}, status=500)

        # Persistir fechas de fase (inicio/fin) para que el timeline y el
        # cronograma las muestren sin depender de overrides manuales.
        try:
            if record_phase_transition(exp, previous_state, fase_to, occurred_at):
                exp.save(update_fields=["phase_durations_json", "updated_at"])
        except Exception as e:
            log.warning("transition: no se pudieron persistir fechas de fase exp=%s: %s", exp.id, e)

        exp.refresh_from_db()
        return Response({
            "ok": True,
            "idempotent": False,
            "event_id":      str(event_id),
            "correlation_id": str(correlation_id),
            "transition":    {"from": previous_state, "to": fase_to},
            "expediente":    ExpedienteSerializer(exp).data,
        }, status=200)

    # ══════════════════════════════════════════════════════
    # Ola 7 · Backfill del artefacto de envío (AWB/BL) — fuente de verdad.
    #   POST /api/expedientes/{id}/envio-backfill/
    #   Body: {tracking?, carrier?, etd?, eta?, origen?, destino?}
    #   Actualiza el field-XXXX correspondiente en el data del artefacto de
    #   envío del nodo del expediente. NO toca la cabecera del expediente.
    # ══════════════════════════════════════════════════════
    @action(detail=True, methods=["post"], url_path="envio-backfill")
    def envio_backfill(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="expediente.envio_backfill")
        if denied is not None:
            return denied
        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)
        from .envio_backfill import backfill_envio  # noqa: PLC0415

        res = backfill_envio(
            str(exp.id),
            tracking=(request.data.get("tracking") or "").strip() or None,
            carrier=(request.data.get("carrier") or "").strip() or None,
            etd=(request.data.get("etd") or "").strip() or None,
            eta=(request.data.get("eta") or "").strip() or None,
            origen=(request.data.get("origen") or "").strip() or None,
            destino=(request.data.get("destino") or "").strip() or None,
        )
        if not res.get("ok"):
            code = res.get("code", "ERROR")
            return Response({"detail": res.get("detail"), "code": code}, status=400)
        return Response(res, status=200)

    # ══════════════════════════════════════════════════════
    # COMANDO C5 · RegisterSAPConfirmation
    #   POST /api/expedientes/{id}/confirm-sap/
    #
    #   Atomic:
    #     1. Validar estado = REGISTRO (else 409)
    #     2. Insertar ART-04 en expedientes.artifact_instances
    #     3. Actualizar cantidades confirmadas en expedientes.linea
    #        (si la fábrica recortó, la línea baja su qty; delta se
    #         registra en el payload del event_log)
    #     4. Update expediente:
    #          estado = 'PRODUCCION'
    #          numero_sap = sap_id
    #          fecha_produccion_estimada = fecha_fabricacion
    #          last_event_at = now()
    #     5. Insert 2 eventos en pipeline.event_log:
    #          · sap.confirmed         (aggregate_type='expediente')
    #          · expediente.state_changed
    # ══════════════════════════════════════════════════════
    @action(
        detail=True,
        methods=["post"],
        url_path="confirm-sap",
        parser_classes=[MultiPartParser, FormParser, JSONParser],
    )
    def confirm_sap(self, request, pk=None):
        # HARD SHIELD: confirmación SAP (C5) es CEO-ONLY.
        denied = _deny_client_mutation(request, action_label="expediente.confirm_sap")
        if denied is not None: return denied
        sap_id             = (request.data.get("sap_id") or "").strip()
        fecha_fabricacion  = (request.data.get("fecha_fabricacion") or "").strip()
        lineas_confirmadas = request.data.get("lineas_confirmadas") or "[]"
        documento_file     = (request.FILES.get("documento_sap")
                              or _file_from_storage_key(request))

        # Tolerar que `lineas_confirmadas` llegue como string JSON (multipart)
        if isinstance(lineas_confirmadas, str):
            try:
                lineas_confirmadas = json.loads(lineas_confirmadas)
            except json.JSONDecodeError:
                return Response(
                    {"detail": "lineas_confirmadas no es JSON válido"},
                    status=400,
                )
        if not isinstance(lineas_confirmadas, list):
            return Response({"detail": "lineas_confirmadas debe ser lista"}, status=400)

        if not sap_id:
            return Response({"detail": "sap_id requerido"}, status=400)

        fabricacion_dt = None
        if fecha_fabricacion:
            try:
                fabricacion_dt = datetime.fromisoformat(fecha_fabricacion).date()
            except ValueError:
                return Response({"detail": "fecha_fabricacion debe ser YYYY-MM-DD"}, status=400)

        # ── Validaciones de negocio ─────────────────────
        try:
            pk_uuid = uuid.UUID(str(pk))
        except (ValueError, AttributeError):
            return Response({"detail": "Expediente no existe"}, status=404)
        try:
            exp = Expediente.objects.get(pk=pk_uuid, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)

        if exp.estado != "REGISTRO":
            return Response(
                {
                    "detail": f"Transición inválida · expediente en '{exp.estado}', se esperaba 'REGISTRO'",
                    "current_state": exp.estado,
                    "expected_state": "REGISTRO",
                },
                status=409,
            )

        # ⚠ NINGÚN campo comercial es obligatorio (decisión CEO).
        # El constraint SQL ck_exp_commercial_complete_after_registro fue
        # dropeado en 98_drop_commercial_constraint.sql. La transición
        # T2 (REGISTRO→PRODUCCION) procede aunque brand_id/modo/moneda
        # queden en NULL. Se completarán después si el operador lo decide.

        # Ola 7 · defecto 2: `lineas_confirmadas` puede venir por `sku`+`size`
        # SIN `linea_id`. Antes se salteaba en silencio y el expediente pasaba
        # a PRODUCCION sin adjuntar líneas (sap_obtener → "No existen líneas
        # activas"). Resolvemos el id por (expediente, sku, size); si no
        # existe → 400 (no transicionamos a medias).
        _resolved_lines = []
        for _item in (lineas_confirmadas or []):
            _lid = _item.get("linea_id") or _item.get("id")
            if _lid:
                _resolved_lines.append(_item)
                continue
            _sku = _item.get("sku")
            _size = _item.get("size")
            if not _sku and not _size:
                return Response(
                    {"detail": "Cada línea de lineas_confirmadas necesita linea_id o sku+size"},
                    status=400)
            with connection.cursor() as _c:
                _c.execute(
                    """
                    SELECT id::text FROM expedientes.linea
                     WHERE expediente_id = %s AND sku = %s
                       AND (size IS NOT DISTINCT FROM %s) AND is_active = TRUE
                     LIMIT 1
                    """,
                    [str(exp.id), _sku, _size],
                )
                _lr = _c.fetchone()
            if not _lr:
                return Response(
                    {"detail": f"No existe línea sku={_sku} size={_size} en el expediente"},
                    status=400)
            _resolved_lines.append({**_item, "linea_id": _lr[0]})
        lineas_confirmadas = _resolved_lines

        correlation_id = uuid.uuid4()
        artifact_id    = uuid.uuid4()

        # ── Subir PDF a storage (best-effort) ────────────
        # Sprint 2026-05-01: subida REAL a MinIO via put_object_stream
        # (antes solo generaba signed URL sin upload).
        storage_url = None
        paperless_task_id = None
        file_size_bytes = 0
        file_ext = None
        if documento_file:
            file_bytes = b"".join(chunk for chunk in documento_file.chunks())
            file_size_bytes = len(file_bytes)
            fname = documento_file.name or f"ART-04_{exp.codigo}.pdf"
            file_ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else None
            content_type = documento_file.content_type or "application/pdf"

            try:
                from apps.storage.services import put_object_stream, paperless_ingest
                safe_name = fname.replace("/", "_").replace("\\", "_")
                key = f"expediente/{exp.id}/art-04-{artifact_id}-{safe_name}"
                up = put_object_stream(
                    key=key,
                    file_stream=io.BytesIO(file_bytes),
                    content_type=content_type,
                    length=file_size_bytes,
                )
                if up.get("ok"):
                    storage_url = key
                else:
                    log.warning("confirm_sap MinIO upload fallo: %s", up.get("error"))
            except Exception as e:
                log.warning("confirm_sap MinIO upload fallo: %s", e)

            # Paperless-ngx ingest (OCR + archivo inmutable, best-effort)
            try:
                from apps.storage.services import paperless_ingest
                p = paperless_ingest(
                    file_bytes=file_bytes,
                    filename=fname,
                    title=f"ART-04 - Confirmacion SAP - {exp.codigo}",
                    document_type="Confirmación SAP",
                    tags=["ART-04", "SAP", "C5"],
                )
                paperless_task_id = p.get("task_id")
            except Exception as e:
                log.warning("paperless_ingest (ART-04) fallo: %s", e)

        # ── Transacción atómica ──────────────────────────
        try:
            with transaction.atomic():
                with connection.cursor() as c:

                    # 1. UPSERT ART-04 en artifact_instances
                    #
                    # Fix 2026-10-26 · `ai_unique_active_artifact` garantiza
                    # UN solo ART-04 activo por expediente
                    # (expediente_id, artifact_code) WHERE is_active. El
                    # INSERT ciego reventaba con 500
                    # «duplicate key value violates unique constraint» cuando
                    # el ART-04 ya existía y el expediente seguía en REGISTRO
                    # (p. ej. lo creó `upsert-sap` desde el MCP sin
                    # transicionar el estado). Ahora buscamos primero: si
                    # existe lo actualizamos, si no lo insertamos.
                    ocr_payload = {
                        "sap_id":            sap_id,
                        "fecha_fabricacion": fecha_fabricacion,
                        "expediente_code":   exp.codigo,
                        "paperless_task_id": paperless_task_id,
                        "lineas_confirmadas_count": len(lineas_confirmadas),
                    }
                    author_label = (
                        getattr(request.user, "email", None)
                        or getattr(request.user, "username", None)
                        or "system"
                    )
                    c.execute("""
                        SELECT id FROM expedientes.artifact_instances
                         WHERE expediente_id = %s::uuid
                           AND artifact_code = 'ART-04'
                           AND is_active     = TRUE
                         ORDER BY created_at DESC LIMIT 1
                    """, [str(exp.id)])
                    _row_art = c.fetchone()

                    if _row_art:
                        artifact_id = _row_art[0]
                        _upd_fields = [
                            "codigo = %s",
                            "fecha = %s",
                            "ocr_status = 'DONE'",
                            "ocr_engine = 'manual-upload'",
                            "ocr_confidence = 1.0",
                            "ocr_payload = %s::jsonb",
                            "action_source = 'C5'",
                            "correlation_id = %s",
                            "author = %s",
                            "audience = 'ADMIN_ONLY'",
                            "is_active = TRUE",
                        ]
                        _upd_args = [
                            sap_id,
                            fabricacion_dt,
                            json.dumps(ocr_payload),
                            str(correlation_id),
                            author_label,
                        ]
                        if storage_url:
                            _upd_fields += [
                                "storage_url = %s",
                                "paperless_doc_id = %s",
                                "file_size_bytes = %s",
                                "file_ext = %s",
                            ]
                            _upd_args += [
                                storage_url, paperless_task_id,
                                file_size_bytes, file_ext,
                            ]
                        _upd_args.append(str(artifact_id))
                        c.execute(
                            "UPDATE expedientes.artifact_instances SET "
                            + ", ".join(_upd_fields)
                            + " WHERE id = %s::uuid",
                            _upd_args,
                        )
                        log.info(
                            "[confirm_sap] ART-04 ya existía para exp=%s "
                            "(artifact=%s) · actualizado en vez de duplicar",
                            exp.id, artifact_id,
                        )
                    else:
                        # Sprint 2026-05-06 · audience=ADMIN_ONLY:
                        # ART-04 (Confirmación SAP) NO se muestra a CLIENT_*
                        # ni a usuarios MWT staff. Solo Admin/CEO/superuser.
                        c.execute("""
                            INSERT INTO expedientes.artifact_instances (
                                id, expediente_id, oc_id,
                                artifact_code, kind, codigo,
                                file_ext, file_size_bytes, storage_url, paperless_doc_id,
                                ocr_status, ocr_engine, ocr_confidence, ocr_payload,
                                action_source, correlation_id,
                                author, fecha, visibility_tier, audience, is_active
                            ) VALUES (
                                %s, %s, %s,
                                'ART-04', 'Confirmación SAP', %s,
                                %s, %s, %s, %s,
                                'DONE', 'manual-upload', 1.0, %s::jsonb,
                                'C5', %s,
                                %s, %s, 'INTERNAL', 'ADMIN_ONLY', TRUE
                            )
                        """, [
                            str(artifact_id), str(exp.id),
                            str(exp.oc_id) if exp.oc_id else None,
                            sap_id,
                            file_ext, file_size_bytes, storage_url, paperless_task_id,
                            json.dumps(ocr_payload),
                            str(correlation_id),
                            author_label,
                            fabricacion_dt,
                        ])

                    # Sprint 2026-05-06 · UPSERT idempotente en expedientes.documento
                    # con audience=ADMIN_ONLY → aparece en "Documentos
                    # comerciales" SOLO al rol Admin/CEO/superuser. Si ya
                    # existe un ART-04 con el mismo sap_id para este
                    # expediente (re-confirmación), lo actualizamos en
                    # lugar de duplicar.
                    if storage_url:
                        try:
                            c.execute("""
                                SELECT id FROM expedientes.documento
                                 WHERE expediente_id = %s::uuid
                                   AND kind = 'ART-04'
                                   AND codigo LIKE %s
                                   AND is_active = TRUE
                                 LIMIT 1
                            """, [str(exp.id), sap_id])
                            row_doc = c.fetchone()
                            if row_doc:
                                c.execute("""
                                    UPDATE expedientes.documento
                                       SET storage_url = %s,
                                           file_ext = %s,
                                           file_size_bytes = %s,
                                           audience = 'ADMIN_ONLY',
                                           fecha = %s,
                                           updated_at = NOW()
                                     WHERE id = %s
                                """, [
                                    storage_url, file_ext, file_size_bytes,
                                    fabricacion_dt, str(row_doc[0]),
                                ])
                            else:
                                c.execute("""
                                    INSERT INTO expedientes.documento (
                                        id, oc_id, expediente_id, kind, codigo,
                                        audience,
                                        file_ext, file_size_bytes, storage_url,
                                        author, fecha,
                                        is_active, created_at, updated_at
                                    ) VALUES (
                                        %s, %s, %s, 'ART-04', %s,
                                        'ADMIN_ONLY',
                                        %s, %s, %s,
                                        %s, %s,
                                        TRUE, NOW(), NOW()
                                    )
                                """, [
                                    str(uuid.uuid4()),
                                    str(exp.oc_id) if exp.oc_id else None,
                                    str(exp.id),
                                    sap_id,
                                    file_ext, file_size_bytes, storage_url,
                                    (getattr(request.user, "email", None)
                                     or getattr(request.user, "username", None)
                                     or "system"),
                                    fabricacion_dt,
                                ])
                        except Exception as e:
                            log.warning(
                                "[confirm_sap] upsert documento ADMIN_ONLY fallo: %s", e
                            )

                    # 2. Actualizar líneas confirmadas (split/match)
                    #    Cada item: {linea_id, qty_confirmada, unit_price?}
                    #    `unit_price` (sprint 2026-05-01) — opcional. Si
                    #    viene > 0 desde el frontend (resuelto del catálogo
                    #    via client_prices/precio_lista), se persiste en
                    #    expedientes.linea.unit_price para que el
                    #    expediente muestre el precio correcto desde el
                    #    inicio. Si la DB ya tenía precio > 0, se preserva
                    #    (no sobrescribe con 0).
                    delta_lines = []
                    for item in lineas_confirmadas:
                        linea_id      = item.get("linea_id") or item.get("id")
                        qty_conf      = item.get("qty_confirmada")
                        unit_price_in = item.get("unit_price")
                        if not linea_id or qty_conf is None:
                            continue
                        try:
                            qty_conf_dec = Decimal(str(qty_conf))
                        except Exception:
                            continue

                        c.execute("""
                            SELECT qty, COALESCE(unit_price, 0)
                              FROM expedientes.linea
                             WHERE id = %s::uuid
                               AND expediente_id = %s::uuid
                               AND is_active = TRUE
                             LIMIT 1
                        """, [linea_id, str(exp.id)])
                        row = c.fetchone()
                        if not row:
                            continue
                        qty_original  = Decimal(str(row[0] or 0))
                        unit_price_db = Decimal(str(row[1] or 0))

                        # Resolver unit_price final:
                        #   1) si frontend manda valor > 0, ese gana.
                        #   2) si DB tiene > 0, se mantiene (preserva histórico).
                        #   3) si nada, queda 0.
                        unit_price_final = unit_price_db
                        if unit_price_in is not None:
                            try:
                                u = Decimal(str(unit_price_in))
                                if u > 0:
                                    unit_price_final = u
                            except Exception:
                                pass

                        if qty_conf_dec != qty_original:
                            delta_lines.append({
                                "linea_id":      linea_id,
                                "qty_original":  float(qty_original),
                                "qty_confirmed": float(qty_conf_dec),
                                "delta":         float(qty_conf_dec - qty_original),
                            })

                        # Sprint 2026-05-01: tambien propagar production_date
                        # a la linea (antes solo se guardaba en expediente.
                        # fecha_produccion_estimada). Esto hace que el chip
                        # "Fecha de produccion" del OCDetail muestre la fecha
                        # ingresada en el modal AR-04.
                        c.execute("""
                            UPDATE expedientes.linea
                               SET qty             = %s,
                                   unit_price      = %s,
                                   total_price     = ROUND(%s * %s, 2),
                                   sap             = %s,
                                   production_date = %s,
                                   estado          = CASE WHEN %s > 0 THEN 'SAP_CONFIRMADO' ELSE 'CANCELADA' END
                             WHERE id = %s::uuid
                        """, [
                            float(qty_conf_dec),
                            float(unit_price_final),
                            float(unit_price_final), float(qty_conf_dec),
                            sap_id,
                            fabricacion_dt,
                            float(qty_conf_dec), linea_id,
                        ])

                    # 3. Update expediente → PRODUCCION
                    previous_state = exp.estado
                    c.execute("""
                        UPDATE expedientes.expediente
                           SET estado                     = 'PRODUCCION',
                               sap                        = %s,
                               numero_sap                 = %s,
                               fecha_produccion_estimada  = %s,
                               artifacts_done             = COALESCE(artifacts_done, 0) + 1,
                               last_event_at              = now(),
                               phase_signal               = 'green'
                         WHERE id = %s::uuid
                    """, [sap_id, sap_id, fabricacion_dt, str(exp.id)])

                    # 4. Eventos en pipeline.event_log (2 filas)
                    emitter_id = getattr(request.user, "id", None)
                    emitter_id = str(emitter_id) if emitter_id else None

                    ev1_payload = {
                        "sap_id":            sap_id,
                        "fecha_fabricacion": fecha_fabricacion,
                        "artifact_id":       str(artifact_id),
                        "artifact_code":     "ART-04",
                        "lineas_confirmadas_count": len(lineas_confirmadas),
                        "lineas_con_delta":  delta_lines,
                    }
                    c.execute("""
                        INSERT INTO pipeline.event_log (
                            id, correlation_id, event_type, aggregate_type, aggregate_id,
                            action_source, previous_status, new_status, phase_from, phase_to, payload,
                            emitted_by_id, emitted_by_role, is_active
                        ) VALUES (
                            %s, %s, 'sap.confirmed', 'expediente', %s,
                            'C5', %s, %s, %s, %s, %s::jsonb,
                            %s, %s, TRUE
                        )
                    """, [
                        str(uuid.uuid4()), str(correlation_id), str(exp.id),
                        previous_state, 'PRODUCCION', previous_state, 'PRODUCCION', json.dumps(ev1_payload),
                        emitter_id, 'admin',
                    ])

                    ev2_payload = {
                        "from":         previous_state,
                        "to":           "PRODUCCION",
                        "triggered_by": "C5",
                        "artifact_id":  str(artifact_id),
                    }
                    c.execute("""
                        INSERT INTO pipeline.event_log (
                            id, correlation_id, event_type, aggregate_type, aggregate_id,
                            action_source, previous_status, new_status, phase_from, phase_to, payload,
                            emitted_by_id, emitted_by_role, is_active
                        ) VALUES (
                            %s, %s, 'expediente.state_changed', 'expediente', %s,
                            'C5', %s, %s, %s, %s, %s::jsonb,
                            %s, %s, TRUE
                        )
                    """, [
                        str(uuid.uuid4()), str(correlation_id), str(exp.id),
                        previous_state, 'PRODUCCION', previous_state, 'PRODUCCION', json.dumps(ev2_payload),
                        emitter_id, 'admin',
                    ])

                    # Sprint 2026-05-08 · Eliminado el INSERT "sombra"
                    # legacy que creaba un segundo registro Documento
                    # con kind='Confirmación SAP'. Causaba duplicado en
                    # "Documentos comerciales". El UPSERT idempotente de
                    # arriba (kind='ART-04', audience='ADMIN_ONLY') es el
                    # único registro válido del SAP a partir de ahora.

        except Exception as e:
            log.exception("confirm_sap atomic tx falló: %s", e)
            return Response(
                {"detail": "transaction_failed", "error": str(e)},
                status=500,
            )

        # Registrar fechas de fase (REGISTRO→PRODUCCION) para el timeline.
        try:
            exp.refresh_from_db(fields=["phase_durations_json"])
            if record_phase_transition(exp, previous_state, "PRODUCCION"):
                exp.save(update_fields=["phase_durations_json", "updated_at"])
        except Exception as e:
            log.warning("confirm_sap: no se pudieron persistir fechas de fase exp=%s: %s", exp.id, e)

        # Respuesta: expediente actualizado (optimistic refresh en el front)
        exp.refresh_from_db()
        return Response({
            "ok":              True,
            "expediente":      ExpedienteSerializer(exp).data,
            "artifact_id":     str(artifact_id),
            "correlation_id":  str(correlation_id),
            "command":         "C5",
            "transition":      {"from": "REGISTRO", "to": "PRODUCCION"},
            "storage_url":     storage_url,
        }, status=200)

    # ══════════════════════════════════════════════════════
    # UPSERT SAP — editar SAP existente o agregar SAP adicional
    #
    # Diferencias con confirm_sap:
    #   · NO requiere REGISTRO; acepta PRODUCCION/DESPACHO/etc.
    #   · NO transiciona el estado del expediente.
    #   · Si ya existe ART-04 con ese sap_id, lo actualiza
    #     (reemplaza el PDF si llega uno nuevo). Si no existe,
    #     crea uno nuevo (caso "agregar SAP adicional").
    # ══════════════════════════════════════════════════════

    # ══════════════════════════════════════════════════════════
    # GET / PATCH /api/expedientes/{exp_id}/sap/{sap_id}/
    # Sprint 2026-05-06 · Editor SAP-level (Fase 2.B MVP).
    # Sprint 2026-05-07 · Fase 2.D/2.E — extensión:
    #   · GET: precarga del wizard (líneas + metadata por SAP).
    #   · PATCH: además de metadata, soporta lines_added /
    #     lines_removed / lines_updated.
    #
    # Permite cambiar metadata del SAP individual:
    #   · operating_company_id  (cambia operador → recálculo crédito)
    #   · forma_pago            ('CREDITO' | 'CONTADO')
    #   · payment_days
    #
    # NO cubre todavía:
    #   · cambio de cliente con split del expediente (Fase 2.F)
    # ══════════════════════════════════════════════════════════
    @action(
        detail=True,
        methods=["get", "patch"],
        url_path=r"sap/(?P<sap_id>[^/.]+)",
    )
    def patch_sap(self, request, pk=None, sap_id=None):
        # ── Branch GET ─────────────────────────────────────
        # GET es read-only; lo permitimos a Admin y a CLIENT_*
        # con scope (la guard de listado ya filtra por client).
        # Para CLIENT_* ocultamos `unit_price_mwt`.
        if request.method.upper() == "GET":
            return self._get_sap(request, pk=pk, sap_id=sap_id)

        denied = _deny_client_mutation(request, action_label="expediente.patch_sap")
        if denied is not None:
            return denied

        if not sap_id:
            return Response({"detail": "sap_id requerido"}, status=400)

        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)

        # Cargar el ART-04 activo de ese SAP
        try:
            with connection.cursor() as c:
                c.execute("""
                    SELECT id, operating_company_id, forma_pago, payment_days
                      FROM expedientes.artifact_instances
                     WHERE expediente_id = %s::uuid
                       AND artifact_code = 'ART-04'
                       AND codigo = %s
                       AND is_active = TRUE
                     LIMIT 1
                """, [str(exp.id), sap_id])
                row = c.fetchone()
        except Exception as e:
            log.exception("[patch_sap] lookup ART-04 failed: %s", e)
            return Response({"detail": "lookup_failed", "error": str(e)[:200]}, status=500)

        if not row:
            return Response(
                {"detail": f"No existe ART-04 activo para sap={sap_id} en este expediente."},
                status=404,
            )
        ai_id, cur_op, cur_fp, cur_pd = row

        payload = dict(request.data) if hasattr(request.data, "items") else {}
        try:
            payload = {k: request.data.get(k) for k in request.data.keys()}
        except Exception:
            payload = dict(request.data)

        # Normalizar inputs (todos opcionales)
        new_op = payload.get("operating_company_id")
        if new_op == "":
            new_op = None
        new_fp = (payload.get("forma_pago") or "").strip().upper() or None
        if new_fp and new_fp not in ("CREDITO", "CONTADO"):
            return Response({"detail": "forma_pago inválida"}, status=400)

        new_pd = payload.get("payment_days")
        if new_pd in ("", None):
            new_pd_val = None
        else:
            try:
                new_pd_val = int(new_pd)
            except (TypeError, ValueError):
                return Response({"detail": "payment_days inválido"}, status=400)
            if new_pd_val < 0:
                return Response({"detail": "payment_days no puede ser negativo"}, status=400)

        # ── Sprint 2026-05-07 · Fase 2.E ─ líneas dentro del SAP ──
        # Aceptamos tres arrays opcionales:
        #   · lines_added   = [{producto_id, sku, talla, qty}]
        #   · lines_removed = [linea_id, ...]      (soft-delete)
        #   · lines_updated = [{id, qty}]          (recalcula total_price)
        lines_added   = payload.get("lines_added")
        lines_removed = payload.get("lines_removed")
        lines_updated = payload.get("lines_updated")
        # Tolerancia a JSON crudo (form-encoded) por si llega como string.
        for _name in ("lines_added", "lines_removed", "lines_updated"):
            _val = locals()[_name]
            if isinstance(_val, str):
                try:
                    parsed = json.loads(_val) if _val.strip() else None
                except json.JSONDecodeError:
                    return Response(
                        {"detail": f"{_name} no es JSON válido"}, status=400
                    )
                if _name == "lines_added":
                    lines_added = parsed
                elif _name == "lines_removed":
                    lines_removed = parsed
                else:
                    lines_updated = parsed
        if lines_added is not None and not isinstance(lines_added, list):
            return Response({"detail": "lines_added debe ser array"}, status=400)
        if lines_removed is not None and not isinstance(lines_removed, list):
            return Response({"detail": "lines_removed debe ser array"}, status=400)
        if lines_updated is not None and not isinstance(lines_updated, list):
            return Response({"detail": "lines_updated debe ser array"}, status=400)

        has_line_ops = bool(
            (lines_added and len(lines_added) > 0)
            or (lines_removed and len(lines_removed) > 0)
            or (lines_updated and len(lines_updated) > 0)
        )

        # ── Cambio de cliente: split de expediente (Fase 2.F) ──
        # Si new_client_id != cur_client_id, generamos un nuevo expediente
        # heredando metadatos del original y migramos las líneas, el
        # artifact_instance del SAP y los documentos ART-04 asociados.
        new_client_id = payload.get("client_id")
        cur_client_id = getattr(exp, "client_id", None)
        wants_split = bool(
            new_client_id and str(new_client_id) != str(cur_client_id or "")
        )

        # Si nada vino, 400
        if (new_op is None and new_fp is None and new_pd_val is None
                and not has_line_ops and not wants_split):
            return Response({"detail": "Sin cambios — incluí al menos uno de operating_company_id, forma_pago, payment_days, lines_added, lines_removed, lines_updated, client_id"}, status=400)

        # Aplicar cambios atómicamente
        added_ids:   list = []
        removed_ids: list = []
        updated_ids: list = []
        # Defaults para split (sobrescritos abajo si wants_split).
        split_done = False
        new_exp_id = None
        new_exp_codigo = None
        lines_moved_count = 0
        # eff_exp_id es el expediente SOBRE EL QUE caen los demás cambios
        # (operating_company_id, forma_pago, payment_days, lines_*). Si hay
        # split, apuntamos al nuevo expediente; si no, al original.
        eff_exp_id = str(exp.id)
        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    # ────────────────────────────────────────────────
                    # SPLIT · Fase 2.F
                    # 1) Genera nuevo expediente clonando metadatos.
                    # 2) Migra líneas, artifact_instance y documentos.
                    # 3) Recalcula total_cost del original.
                    # ────────────────────────────────────────────────
                    if wants_split:
                        new_exp_id = str(uuid.uuid4())
                        # Generar código EXP-YYYY-NNNN secuencial.
                        cur_year = datetime.utcnow().year
                        like_pat = f"EXP-{cur_year}-%"
                        c.execute(
                            "SELECT COUNT(*) FROM expedientes.expediente "
                            "WHERE codigo LIKE %s",
                            [like_pat],
                        )
                        seq = (c.fetchone() or [0])[0] + 1
                        new_exp_codigo = f"EXP-{cur_year}-{seq:04d}"

                        # operating_company_id heredado a menos que el
                        # payload mande uno nuevo (se aplica abajo igual,
                        # pero queremos que el INSERT inicial lo refleje
                        # ya correcto).
                        eff_op_for_insert = (
                            str(new_op) if new_op is not None
                            else (str(cur_op) if cur_op else None)
                        )
                        eff_fp_for_insert = new_fp or cur_fp or "CREDITO"
                        eff_cd_for_insert = (
                            new_pd_val if new_pd_val is not None
                            else (cur_pd if cur_pd is not None else 0)
                        )

                        c.execute(
                            """
                            INSERT INTO expedientes.expediente (
                                id, codigo, oc_id, client_id,
                                operating_company_id, brand_id, sap,
                                estado, modo_operacion, moneda,
                                forma_pago, credit_days,
                                total_cost, base_price,
                                is_active, created_at, updated_at
                            ) VALUES (
                                %s::uuid, %s, %s, %s::uuid,
                                %s, %s, %s,
                                'REGISTRO', %s, %s,
                                %s, %s,
                                0, 0,
                                TRUE, NOW(), NOW()
                            )
                            """,
                            [
                                new_exp_id,
                                new_exp_codigo,
                                exp.oc_id,
                                str(new_client_id),
                                eff_op_for_insert,
                                str(exp.brand_id) if exp.brand_id else None,
                                exp.sap,
                                exp.modo_operacion or "FULL",
                                exp.moneda or "USD",
                                eff_fp_for_insert,
                                eff_cd_for_insert,
                            ],
                        )

                        # Migrar líneas activas del SAP al nuevo expediente.
                        c.execute(
                            """
                            UPDATE expedientes.linea
                               SET expediente_id   = %s::uuid,
                                   sap             = NULL,
                                   production_date = NULL,
                                   estado          = 'PENDIENTE_SAP',
                                   updated_at      = NOW()
                             WHERE expediente_id = %s::uuid
                               AND sap = %s
                               AND is_active = TRUE
                            """,
                            [new_exp_id, str(exp.id), sap_id],
                        )
                        lines_moved_count = c.rowcount or 0

                        # Sprint 2026-05-08 · NO migramos artifact_instance
                        # ni documento ART-04 al nuevo expediente. El nuevo
                        # nace SIN SAP — el user va a subir uno nuevo. Los
                        # del expediente original quedan en el viejo (que
                        # se soft-borra en Caso A o queda como huerfano en
                        # Caso B; en B los soft-deletamos abajo igual).
                        # Recolectar storage_url del documento ART-04
                        # antes de marcarlo inactivo (para borrar en MinIO).
                        c.execute(
                            """
                            SELECT id, storage_url FROM expedientes.documento
                             WHERE expediente_id = %s::uuid
                               AND kind = 'ART-04'
                               AND codigo LIKE %s
                               AND is_active = TRUE
                            """,
                            [str(exp.id), sap_id],
                        )
                        _moved_sap_doc_keys = []
                        for _did, _surl in (c.fetchall() or []):
                            if _surl and not str(_surl).startswith("dynamic://"):
                                _moved_sap_doc_keys.append(str(_surl))

                        # Soft-delete del artifact_instance ART-04 del SAP.
                        c.execute(
                            """
                            UPDATE expedientes.artifact_instances
                               SET is_active = FALSE,
                                   updated_at = NOW()
                             WHERE expediente_id = %s::uuid
                               AND artifact_code = 'ART-04'
                               AND codigo = %s
                               AND is_active = TRUE
                            """,
                            [str(exp.id), sap_id],
                        )

                        # Soft-delete documento ART-04 del SAP (en el exp
                        # original; en Caso A el cleanup posterior lo
                        # cubre, en Caso B lo borramos acá).
                        c.execute(
                            """
                            UPDATE expedientes.documento
                               SET is_active = FALSE,
                                   updated_at = NOW()
                             WHERE expediente_id = %s::uuid
                               AND kind = 'ART-04'
                               AND codigo LIKE %s
                               AND is_active = TRUE
                            """,
                            [str(exp.id), sap_id],
                        )

                        # Schedule borrado en MinIO post-commit del XLSX SAP.
                        if _moved_sap_doc_keys:
                            try:
                                from apps.storage.services import delete_object as _del_obj  # noqa: PLC0415
                            except (ImportError, ModuleNotFoundError):
                                _del_obj = None
                            if _del_obj is not None:
                                for _k in _moved_sap_doc_keys:
                                    transaction.on_commit(
                                        lambda k=_k: _del_obj(key=k)
                                    )

                        # Recalcular total_cost del expediente original
                        # con las líneas activas restantes (qty * unit_price).
                        c.execute(
                            """
                            UPDATE expedientes.expediente
                               SET total_cost = COALESCE((
                                       SELECT SUM(qty * unit_price)
                                         FROM expedientes.linea
                                        WHERE expediente_id = %s::uuid
                                          AND is_active = TRUE
                                   ), 0),
                                   updated_at = NOW()
                             WHERE id = %s::uuid
                            """,
                            [str(exp.id), str(exp.id)],
                        )

                        # Setear total_cost del nuevo expediente con las
                        # líneas que acaba de recibir (antes de aplicar
                        # line ops adicionales, que se reflejan luego).
                        c.execute(
                            """
                            UPDATE expedientes.expediente
                               SET total_cost = COALESCE((
                                       SELECT SUM(qty * unit_price)
                                         FROM expedientes.linea
                                        WHERE expediente_id = %s::uuid
                                          AND is_active = TRUE
                                   ), 0),
                                   updated_at = NOW()
                             WHERE id = %s::uuid
                            """,
                            [new_exp_id, new_exp_id],
                        )

                        # Audit del split.
                        emitter_id_split = getattr(request.user, "id", None)
                        emitter_role_split = (
                            getattr(request.user, "role_default", None)
                            or getattr(request.user, "role", None)
                            or "unknown"
                        )
                        try:
                            c.execute(
                                """
                                INSERT INTO pipeline.event_log
                                  (id, correlation_id,
                                   event_type, aggregate_type, aggregate_id,
                                   payload,
                                   emitted_by_id, emitted_by_role,
                                   is_active, created_at, updated_at)
                                VALUES
                                  (%s, %s,
                                   'sap.split_expediente', 'expediente', %s::uuid,
                                   %s::jsonb,
                                   %s, %s,
                                   TRUE, NOW(), NOW())
                                """,
                                [
                                    str(uuid.uuid4()),
                                    str(uuid.uuid4()),
                                    str(exp.id),
                                    json.dumps({
                                        "old_expediente_id":  str(exp.id),
                                        "new_expediente_id":  new_exp_id,
                                        "new_expediente_codigo": new_exp_codigo,
                                        "sap_id":             sap_id,
                                        "lines_moved_count":  lines_moved_count,
                                        "old_client_id":      str(cur_client_id) if cur_client_id else None,
                                        "new_client_id":      str(new_client_id),
                                    }),
                                    str(emitter_id_split) if emitter_id_split else None,
                                    emitter_role_split,
                                ],
                            )
                        except (ValueError, TypeError) as ev_err:
                            log.warning("[patch_sap] event_log split insert failed: %s", ev_err)

                        split_done = True
                        # Re-leer el ai_id (que sigue siendo el mismo,
                        # solo se le actualizó expediente_id) para que
                        # los UPDATEs siguientes sigan apuntando bien.
                        eff_exp_id = new_exp_id

                        # Sprint 2026-05-08 · Cleanup post-split.
                        # Si el expediente original quedó SIN líneas activas
                        # tras mover las líneas del SAP, lo soft-eliminamos
                        # junto con sus documentos comerciales (Proforma,
                        # OC, Factura, etc.) y limpiamos los archivos en
                        # MinIO. Caso B (otras líneas/SAPs presentes): no
                        # tocar el expediente, solo se movió este SAP.
                        c.execute(
                            """
                            SELECT COUNT(*) FROM expedientes.linea
                             WHERE expediente_id = %s::uuid
                               AND is_active = TRUE
                            """,
                            [str(exp.id)],
                        )
                        remaining_lines = (c.fetchone() or [0])[0]
                        old_exp_emptied = bool(remaining_lines == 0)
                        if old_exp_emptied:
                            # Recolectar storage_url de los docs activos
                            # del exp original para borrarlos de MinIO
                            # tras commit (transaction.on_commit).
                            c.execute(
                                """
                                SELECT id, storage_url FROM expedientes.documento
                                 WHERE expediente_id = %s::uuid
                                   AND is_active = TRUE
                                """,
                                [str(exp.id)],
                            )
                            old_docs_rows = c.fetchall() or []
                            old_doc_keys = []
                            for _doc_id, _storage_url in old_docs_rows:
                                if not _storage_url:
                                    continue
                                # Saltamos los markers dynamic:// (no son
                                # objetos reales en MinIO).
                                if str(_storage_url).startswith("dynamic://"):
                                    continue
                                old_doc_keys.append(str(_storage_url))

                            # Soft-delete documentos del exp original.
                            c.execute(
                                """
                                UPDATE expedientes.documento
                                   SET is_active = FALSE,
                                       updated_at = NOW()
                                 WHERE expediente_id = %s::uuid
                                   AND is_active = TRUE
                                """,
                                [str(exp.id)],
                            )

                            # Soft-delete artifact_instances residuales
                            # (no debería haber, las del SAP ya se movieron).
                            c.execute(
                                """
                                UPDATE expedientes.artifact_instances
                                   SET is_active = FALSE,
                                       updated_at = NOW()
                                 WHERE expediente_id = %s::uuid
                                   AND is_active = TRUE
                                """,
                                [str(exp.id)],
                            )

                            # Soft-delete del expediente original.
                            c.execute(
                                """
                                UPDATE expedientes.expediente
                                   SET is_active = FALSE,
                                       estado    = 'CANCELADO',
                                       updated_at = NOW()
                                 WHERE id = %s::uuid
                                """,
                                [str(exp.id)],
                            )

                            # Sprint 2026-05-08 · si la OC compartida no
                            # tiene más expedientes activos, su client_id
                            # debe pasar al nuevo cliente (la OC ahora es
                            # exclusiva del nuevo expediente).
                            if exp.oc_id:
                                c.execute(
                                    """
                                    SELECT COUNT(*) FROM expedientes.expediente
                                     WHERE oc_id = %s::uuid AND is_active = TRUE
                                    """,
                                    [str(exp.oc_id)],
                                )
                                others = (c.fetchone() or [0])[0]
                                if int(others or 0) <= 1:
                                    c.execute(
                                        """
                                        UPDATE expedientes.oc
                                           SET client_id = %s::uuid,
                                               updated_at = NOW()
                                         WHERE id = %s::uuid
                                        """,
                                        [str(new_client_id), str(exp.oc_id)],
                                    )

                            # Borrado en MinIO post-commit (best-effort).
                            if old_doc_keys:
                                try:
                                    from apps.storage.services import delete_object  # noqa: PLC0415
                                except (ImportError, ModuleNotFoundError):
                                    delete_object = None
                                if delete_object is not None:
                                    for _key in old_doc_keys:
                                        transaction.on_commit(
                                            lambda k=_key: delete_object(key=k)
                                        )

                            # Audit cleanup.
                            try:
                                c.execute(
                                    """
                                    INSERT INTO pipeline.event_log
                                      (id, correlation_id,
                                       event_type, aggregate_type, aggregate_id,
                                       payload,
                                       emitted_by_id, emitted_by_role,
                                       is_active, created_at, updated_at)
                                    VALUES
                                      (%s, %s,
                                       'sap.split_old_expediente_emptied', 'expediente', %s::uuid,
                                       %s::jsonb,
                                       %s, %s,
                                       TRUE, NOW(), NOW())
                                    """,
                                    [
                                        str(uuid.uuid4()),
                                        str(uuid.uuid4()),
                                        str(exp.id),
                                        json.dumps({
                                            "old_expediente_id": str(exp.id),
                                            "new_expediente_id": new_exp_id,
                                            "sap_id":            sap_id,
                                            "docs_soft_deleted": len(old_docs_rows),
                                            "minio_keys_to_remove": len(old_doc_keys),
                                        }),
                                        str(emitter_id_split) if emitter_id_split else None,
                                        emitter_role_split,
                                    ],
                                )
                            except (ValueError, TypeError) as ev_err:
                                log.warning(
                                    "[patch_sap] event_log split-cleanup insert failed: %s",
                                    ev_err,
                                )

                    sets = []
                    args = []
                    if new_op is not None:
                        sets.append("operating_company_id = %s::uuid")
                        args.append(str(new_op))
                    if new_fp is not None:
                        sets.append("forma_pago = %s")
                        args.append(new_fp)
                    if new_pd_val is not None:
                        sets.append("payment_days = %s")
                        args.append(new_pd_val)
                    if sets:
                        sets.append("updated_at = NOW()")
                        args.append(str(ai_id))
                        c.execute(
                            "UPDATE expedientes.artifact_instances SET "
                            + ", ".join(sets)
                            + " WHERE id = %s",
                            args,
                        )

                    # ── Operaciones sobre líneas ──────────────────
                    # operating_company resolved (efectivo después del UPDATE)
                    eff_op = (
                        str(new_op) if new_op is not None
                        else (str(cur_op) if cur_op else None)
                    )
                    if has_line_ops:
                        added_ids, removed_ids, updated_ids = self._apply_sap_line_ops(
                            cursor=c,
                            exp=exp,
                            sap_id=sap_id,
                            operating_company_id=eff_op,
                            lines_added=lines_added or [],
                            lines_removed=lines_removed or [],
                            lines_updated=lines_updated or [],
                            target_exp_id=eff_exp_id if split_done else None,
                            target_client_id=(
                                str(new_client_id) if split_done else None
                            ),
                        )

                    # Si hubo split + line ops, recalculamos total_cost
                    # del nuevo expediente para reflejar el estado final.
                    if split_done and has_line_ops:
                        c.execute(
                            """
                            UPDATE expedientes.expediente
                               SET total_cost = COALESCE((
                                       SELECT SUM(qty * unit_price)
                                         FROM expedientes.linea
                                        WHERE expediente_id = %s::uuid
                                          AND is_active = TRUE
                                   ), 0),
                                   updated_at = NOW()
                             WHERE id = %s::uuid
                            """,
                            [eff_exp_id, eff_exp_id],
                        )

                    # ── Auditoría: pipeline.event_log (schema real)
                    #    Columnas: event_type, aggregate_type, aggregate_id,
                    #    payload (jsonb), emitted_by_id, emitted_by_role,
                    #    correlation_id, is_active.
                    emitter_id = getattr(request.user, "id", None)
                    emitter_role = (
                        getattr(request.user, "role_default", None)
                        or getattr(request.user, "role", None)
                        or "unknown"
                    )

                    metadata_changed = (
                        new_op is not None
                        or new_fp is not None
                        or new_pd_val is not None
                    )
                    if metadata_changed:
                        try:
                            c.execute("""
                                INSERT INTO pipeline.event_log
                                  (id, correlation_id,
                                   event_type, aggregate_type, aggregate_id,
                                   payload,
                                   emitted_by_id, emitted_by_role,
                                   is_active, created_at, updated_at)
                                VALUES
                                  (%s, %s,
                                   'sap.metadata_patched', 'sap_metadata', %s::uuid,
                                   %s::jsonb,
                                   %s, %s,
                                   TRUE, NOW(), NOW())
                            """, [
                                str(uuid.uuid4()),
                                str(uuid.uuid4()),
                                str(ai_id),
                                json.dumps({
                                    "expediente_id": str(exp.id),
                                    "sap_id": sap_id,
                                    "before": {
                                        "operating_company_id": str(cur_op) if cur_op else None,
                                        "forma_pago": cur_fp,
                                        "payment_days": cur_pd,
                                    },
                                    "after": {
                                        "operating_company_id": str(new_op) if new_op else (str(cur_op) if cur_op else None),
                                        "forma_pago": new_fp or cur_fp,
                                        "payment_days": new_pd_val if new_pd_val is not None else cur_pd,
                                    },
                                }),
                                str(emitter_id) if emitter_id else None,
                                emitter_role,
                            ])
                        except Exception as ev_err:
                            log.warning("[patch_sap] event_log metadata insert failed: %s", ev_err)

                    if has_line_ops:
                        try:
                            c.execute("""
                                INSERT INTO pipeline.event_log
                                  (id, correlation_id,
                                   event_type, aggregate_type, aggregate_id,
                                   payload,
                                   emitted_by_id, emitted_by_role,
                                   is_active, created_at, updated_at)
                                VALUES
                                  (%s, %s,
                                   'sap.lines_modified', 'sap_metadata', %s::uuid,
                                   %s::jsonb,
                                   %s, %s,
                                   TRUE, NOW(), NOW())
                            """, [
                                str(uuid.uuid4()),
                                str(uuid.uuid4()),
                                str(ai_id),
                                json.dumps({
                                    "expediente_id": str(exp.id),
                                    "sap_id": sap_id,
                                    "added":   added_ids,
                                    "removed": removed_ids,
                                    "updated": updated_ids,
                                }),
                                str(emitter_id) if emitter_id else None,
                                emitter_role,
                            ])
                        except Exception as ev_err:
                            log.warning("[patch_sap] event_log lines insert failed: %s", ev_err)
        except Exception as e:
            log.exception("[patch_sap] update failed: %s", e)
            return Response({"detail": "update_failed", "error": str(e)[:300]}, status=500)

        resp_body = {
            "ok": True,
            "expediente_id": eff_exp_id,
            "sap_id": sap_id,
            "artifact_id": str(ai_id),
            "operating_company_id": str(new_op) if new_op else (str(cur_op) if cur_op else None),
            "forma_pago": new_fp or cur_fp,
            "payment_days": new_pd_val if new_pd_val is not None else cur_pd,
            "lines_added":   added_ids,
            "lines_removed": removed_ids,
            "lines_updated": updated_ids,
        }
        if split_done:
            resp_body.update({
                "split":                 True,
                "old_expediente_id":     str(exp.id),
                "new_expediente_id":     new_exp_id,
                "new_expediente_codigo": new_exp_codigo,
                "lines_moved_count":     lines_moved_count,
                # Sprint 2026-05-08 · cleanup: True si el original quedó
                # vacío y fue soft-deleted junto con sus documentos.
                "old_expediente_emptied": bool(locals().get("old_exp_emptied", False)),
            })
        return Response(resp_body, status=200)

    # ══════════════════════════════════════════════════════════
    # GET helper · /api/expedientes/{exp_id}/sap/{sap_id}/
    # Sprint 2026-05-07 · Fase 2.D — precarga del wizard editor.
    # ══════════════════════════════════════════════════════════
    def _get_sap(self, request, pk=None, sap_id=None):
        if not sap_id:
            return Response({"detail": "sap_id requerido"}, status=400)

        # Lookup tolerante: pk puede ser UUID o codigo (mismo patrón
        # que retrieve()).
        exp = None
        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            exp = None
        except (ValueError, TypeError):
            exp = None
        if exp is None:
            try:
                exp = Expediente.objects.get(codigo=pk, is_active=True)
            except Expediente.DoesNotExist:
                return Response({"detail": "Expediente no existe"}, status=404)

        is_client = _is_client_viewer(request)

        # Visibilidad CLIENT_*: el expediente debe pertenecer a su pool
        # (consistente con list()). Rev 2026-05-21b: scope dual —
        # client_id ∪ operating_company_id (ver comentario largo en list()).
        if is_client:
            user_companies = list(getattr(request.user, "legal_entity_ids", None) or [])
            if not user_companies:
                return Response({"detail": "forbidden"}, status=403)
            pool = {str(c) for c in user_companies}
            client_ok = str(getattr(exp, "client_id", "") or "") in pool
            oc_ok     = str(getattr(exp, "operating_company_id", "") or "") in pool
            if not (client_ok or oc_ok):
                return Response({"detail": "forbidden"}, status=403)

        # 1) Lookup ART-04 metadata (puede no existir si el SAP fue
        #    creado vía OCR sin artifact_instance — degradamos a NULLs).
        ai_op = None
        ai_fp = None
        ai_pd = None
        try:
            with connection.cursor() as c:
                c.execute("""
                    SELECT operating_company_id, forma_pago, payment_days
                      FROM expedientes.artifact_instances
                     WHERE expediente_id = %s::uuid
                       AND artifact_code = 'ART-04'
                       AND codigo = %s
                       AND is_active = TRUE
                     LIMIT 1
                """, [str(exp.id), sap_id])
                row = c.fetchone()
                if row:
                    ai_op, ai_fp, ai_pd = row
        except Exception as e:
            log.warning("[get_sap] ART-04 lookup failed exp=%s sap=%s: %s",
                        exp.id, sap_id, e)

        # 2) Líneas activas con ese SAP en el expediente.
        lines_out: list = []
        sap_value_mwt    = Decimal("0")
        sap_value_client = Decimal("0")
        try:
            with connection.cursor() as c:
                c.execute("""
                    SELECT l.id::text,
                           l.producto_id::text,
                           l.sku,
                           l.size,
                           l.qty,
                           l.unit_price,
                           l.unit_price_mwt,
                           l.unit_price_client
                      FROM expedientes.linea l
                     WHERE l.expediente_id = %s::uuid
                       AND l.sap = %s
                       AND l.is_active = TRUE
                     ORDER BY l.created_at ASC, l.id ASC
                """, [str(exp.id), sap_id])
                rows = c.fetchall()
        except Exception as e:
            log.exception("[get_sap] lineas lookup failed: %s", e)
            return Response({"detail": "lookup_failed", "error": str(e)[:200]}, status=500)

        if not rows:
            return Response(
                {"detail": f"No existen líneas activas para sap={sap_id}"},
                status=404,
            )

        # 3) Resolver labels de productos (best-effort).
        product_labels: dict = {}
        try:
            pids = [r[1] for r in rows if r[1]]
            unique_pids = list({p for p in pids if p})
            if unique_pids:
                with connection.cursor() as c:
                    placeholders = ",".join(["%s::uuid"] * len(unique_pids))
                    c.execute(
                        f"""
                        SELECT id::text, nombre
                          FROM productos.producto
                         WHERE id IN ({placeholders})
                        """,
                        unique_pids,
                    )
                    for pid, nombre in c.fetchall():
                        product_labels[pid] = nombre
        except Exception as e:
            log.warning("[get_sap] product label lookup failed: %s", e)

        # 4) Resolver client_label (best-effort).
        client_label = None
        client_id_val = getattr(exp, "client_id", None)
        if client_id_val:
            try:
                with connection.cursor() as c:
                    c.execute(
                        """
                        SELECT COALESCE(razon_social, nombre_comercial)
                          FROM clientes.cliente
                         WHERE id = %s::uuid
                         LIMIT 1
                        """,
                        [str(client_id_val)],
                    )
                    cr = c.fetchone()
                    if cr:
                        client_label = cr[0]
            except Exception as e:
                log.warning("[get_sap] client label lookup failed: %s", e)

        # 5) Construir respuesta + sumas.
        for r in rows:
            (lid, pid, sku, size, qty, up_legacy, up_mwt, up_cli) = r
            try:
                qty_d  = Decimal(str(qty or 0))
                upm_d  = Decimal(str(up_mwt or 0))
                upc_d  = Decimal(str(up_cli or 0))
            except (TypeError, ValueError, ArithmeticError):
                qty_d, upm_d, upc_d = Decimal("0"), Decimal("0"), Decimal("0")
            sap_value_mwt    += (qty_d * upm_d)
            sap_value_client += (qty_d * upc_d)

            line_obj = {
                "id":                str(lid),
                "producto_id":       str(pid) if pid else None,
                "sku":               sku,
                "talla":             size,
                "qty":               int(qty_d) if qty_d == qty_d.to_integral_value() else float(qty_d),
                "unit_price_mwt":    None if is_client else float(upm_d),
                "unit_price_client": float(upc_d),
                "product_label":     product_labels.get(str(pid)) if pid else None,
            }
            lines_out.append(line_obj)

        # Fallback de metadata: si el ART-04 NO trae operator/forma/days,
        # usar los del expediente padre.
        eff_op = ai_op if ai_op else getattr(exp, "operating_company_id", None)
        eff_fp = ai_fp if ai_fp else getattr(exp, "forma_pago", None)
        eff_pd = ai_pd if ai_pd is not None else getattr(exp, "credit_days", None)

        return Response({
            "expediente_id":        str(exp.id),
            "expediente_codigo":    getattr(exp, "codigo", None),
            "sap_id":               sap_id,
            "client_id":            str(client_id_val) if client_id_val else None,
            "client_label":         client_label,
            "operating_company_id": str(eff_op) if eff_op else None,
            "forma_pago":           eff_fp,
            "payment_days":         eff_pd,
            "sap_value_mwt":        None if is_client else float(sap_value_mwt.quantize(Decimal("0.01"))),
            "sap_value_client":     float(sap_value_client.quantize(Decimal("0.01"))),
            "lines":                lines_out,
        }, status=200)

    # ══════════════════════════════════════════════════════════
    # Helper · aplicar operaciones de líneas dentro de un SAP.
    # Devuelve (added_ids, removed_ids, updated_ids).
    # ══════════════════════════════════════════════════════════
    def _apply_sap_line_ops(
        self, *, cursor, exp, sap_id, operating_company_id,
        lines_added, lines_removed, lines_updated,
        target_exp_id=None, target_client_id=None,
    ):
        # `target_exp_id` permite redirigir las operaciones a un expediente
        # distinto del original (caso split en F2.F). Si no viene,
        # operamos sobre exp.id como antes (compat hacia atrás).
        eff_exp_id = str(target_exp_id) if target_exp_id else str(exp.id)
        eff_client_id = (
            target_client_id if target_client_id is not None
            else getattr(exp, "client_id", None)
        )
        added_ids:   list = []
        removed_ids: list = []
        updated_ids: list = []

        # ── lines_removed (soft-delete) ─────────────────────────
        for raw_id in lines_removed:
            try:
                lid = str(raw_id).strip()
            except (TypeError, ValueError):
                continue
            if not lid:
                continue
            try:
                cursor.execute(
                    """
                    UPDATE expedientes.linea
                       SET is_active = FALSE,
                           updated_at = NOW()
                     WHERE id = %s::uuid
                       AND expediente_id = %s::uuid
                       AND sap = %s
                       AND is_active = TRUE
                    """,
                    [lid, eff_exp_id, sap_id],
                )
                if cursor.rowcount and cursor.rowcount > 0:
                    removed_ids.append(lid)
            except Exception as e:
                log.warning("[patch_sap] remove linea %s falló: %s", lid, e)

        # ── lines_updated (qty + recalc total_price) ────────────
        for ln in lines_updated:
            if not isinstance(ln, dict):
                continue
            lid = (ln.get("id") or "").strip() if isinstance(ln.get("id"), str) else str(ln.get("id") or "")
            if not lid:
                continue
            qraw = ln.get("qty")
            try:
                new_qty = int(qraw)
            except (TypeError, ValueError):
                log.warning("[patch_sap] qty inválido en lines_updated id=%s val=%r", lid, qraw)
                continue
            if new_qty <= 0:
                log.warning("[patch_sap] qty <=0 en lines_updated id=%s; ignorado", lid)
                continue
            try:
                cursor.execute(
                    """
                    UPDATE expedientes.linea
                       SET qty = %s,
                           total_price = ROUND(%s::numeric * unit_price, 2),
                           updated_at = NOW()
                     WHERE id = %s::uuid
                       AND expediente_id = %s::uuid
                       AND sap = %s
                       AND is_active = TRUE
                    """,
                    [new_qty, new_qty, lid, eff_exp_id, sap_id],
                )
                if cursor.rowcount and cursor.rowcount > 0:
                    updated_ids.append({"id": lid, "qty": new_qty})
            except Exception as e:
                log.warning("[patch_sap] update linea %s falló: %s", lid, e)

        # ── lines_added (insert con snapshot dual de precios) ────
        if lines_added:
            from apps.commercial.views import compute_client_price  # noqa: PLC0415

            client_id_val = eff_client_id
            oc_id_val     = getattr(exp, "oc_id", None)

            unique_pids = []
            for ln in lines_added:
                if not isinstance(ln, dict):
                    continue
                pid = ln.get("producto_id")
                if isinstance(pid, str) and len(pid) == 36:
                    unique_pids.append(pid)
            unique_pids = list(set(unique_pids))

            price_map_mwt:    dict = {}
            price_map_client: dict = {}
            if unique_pids:
                try:
                    placeholders = ",".join(["%s::uuid"] * len(unique_pids))
                    cursor.execute(
                        f"""
                        SELECT id::text,
                               sku,
                               marca_id::text,
                               precio_lista,
                               precio_mwt,
                               COALESCE(especificaciones->'client_prices', '{{}}'::jsonb) AS client_prices
                          FROM productos.producto
                         WHERE id IN ({placeholders})
                        """,
                        unique_pids,
                    )

                    def _to_decimal(v):
                        try:
                            d = Decimal(str(v))
                            return d if d > 0 else None
                        except (TypeError, ValueError, ArithmeticError):
                            return None

                    for pid, sku_db, brand_id, pl, p_mwt_override, cp_json in cursor.fetchall():
                        cp_map = cp_json or {}
                        if isinstance(cp_map, str):
                            try:
                                cp_map = json.loads(cp_map)
                            except (TypeError, ValueError):
                                cp_map = {}

                        # Precio MWT (operador interno)
                        p_mwt = _to_decimal(
                            cp_map.get(MWT_OPERATING_CLIENT_ID)
                            or cp_map.get(str(MWT_OPERATING_CLIENT_ID))
                        )
                        if p_mwt is None:
                            p_mwt = _to_decimal(p_mwt_override)
                        if p_mwt is None and brand_id and sku_db:
                            try:
                                p_mwt = compute_client_price(
                                    client_id=MWT_OPERATING_CLIENT_ID,
                                    brand_id=brand_id,
                                    product_sku=sku_db,
                                    days_req=0,
                                )
                            except (TypeError, ValueError, ArithmeticError) as e:
                                log.warning("[patch_sap] waterfall MWT pid=%s: %s", pid, e)
                                p_mwt = None
                        if p_mwt is not None and p_mwt > 0:
                            price_map_mwt[pid] = p_mwt
                        else:
                            try:
                                price_map_mwt[pid] = Decimal(str(pl or 0))
                            except (TypeError, ValueError, ArithmeticError):
                                price_map_mwt[pid] = Decimal("0")

                        # Precio cliente final
                        p_cli = None
                        if client_id_val:
                            p_cli = _to_decimal(
                                cp_map.get(str(client_id_val))
                                or cp_map.get(client_id_val)
                            )
                        if p_cli is None and client_id_val and brand_id and sku_db:
                            try:
                                p_cli = compute_client_price(
                                    client_id=client_id_val,
                                    brand_id=brand_id,
                                    product_sku=sku_db,
                                    days_req=0,
                                )
                            except (TypeError, ValueError, ArithmeticError) as e:
                                log.warning("[patch_sap] waterfall CLIENT pid=%s: %s", pid, e)
                                p_cli = None
                        if p_cli is not None and p_cli > 0:
                            price_map_client[pid] = p_cli
                        else:
                            price_map_client[pid] = price_map_mwt[pid]
                except Exception as e:
                    log.exception("[patch_sap] price_map fetch failed: %s", e)
                    price_map_mwt    = {}
                    price_map_client = {}

            # Insertar líneas nuevas
            for ln in lines_added:
                if not isinstance(ln, dict):
                    continue
                sku = (ln.get("sku") or "").strip().upper()[:64]
                if not sku:
                    continue
                talla = (ln.get("talla") or ln.get("size") or "")
                talla = (str(talla).strip().upper()[:16] or None) if talla else None
                cantidad = ln.get("cantidad") or ln.get("qty") or 0
                try:
                    cantidad = int(cantidad)
                except (TypeError, ValueError):
                    cantidad = 0
                if cantidad <= 0:
                    continue
                pid = ln.get("producto_id")
                pid = str(pid) if pid else None
                unit_price_mwt    = (price_map_mwt.get(pid, Decimal("0"))
                                     if pid else Decimal("0"))
                unit_price_client = (price_map_client.get(pid, Decimal("0"))
                                     if pid else Decimal("0"))
                # unit_price = el precio del operador (legacy).
                unit_price = (unit_price_mwt
                              if str(operating_company_id) == MWT_OPERATING_CLIENT_ID
                              else unit_price_client)
                total_price = (unit_price * Decimal(cantidad)).quantize(Decimal("0.01"))

                new_line_id = uuid.uuid4()
                try:
                    cursor.execute(
                        """
                        INSERT INTO expedientes.linea (
                            id, oc_id, expediente_id, producto_id,
                            sku, size, qty,
                            unit_price, unit_price_mwt, unit_price_client,
                            total_price,
                            sap,
                            estado, is_active, created_at, updated_at
                        ) VALUES (
                            %s, %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s,
                            %s,
                            %s,
                            'PENDIENTE_SAP', TRUE, NOW(), NOW()
                        )
                        """,
                        [
                            str(new_line_id),
                            str(oc_id_val) if oc_id_val else None,
                            eff_exp_id,
                            pid,
                            sku, talla, cantidad,
                            unit_price, unit_price_mwt, unit_price_client,
                            total_price,
                            sap_id,
                        ],
                    )
                    added_ids.append(str(new_line_id))
                except Exception as e:
                    log.warning("[patch_sap] insert linea sku=%s falló: %s", sku, e)

        return added_ids, removed_ids, updated_ids


    # ══════════════════════════════════════════════════════════
    # Sprint 2026-05-31 · EDICIÓN GENERAL del expediente completo.
    # Paralelo a patch_sap pero SIN filtro por SAP: opera sobre TODAS
    # las líneas activas del expediente y cascada los metadatos
    # (operating_company_id, forma_pago, payment_days) al registro del
    # expediente + todos sus ART-04 activos. NO hace split (eso es un
    # concepto por-SAP). Reusa el mismo contrato JSON que /sap/{id}/
    # para que el wizard (?editExpFull=) hidrate y guarde con la misma
    # lógica de diffs (lines_added / lines_removed / lines_updated).
    # ══════════════════════════════════════════════════════════
    @action(
        detail=True,
        methods=["get", "patch"],
        url_path="edit-full",
    )
    def edit_full(self, request, pk=None):
        # GET es read-only (Admin + CLIENT_* con scope). PATCH es CEO-ONLY.
        if request.method.upper() == "GET":
            return self._get_full(request, pk=pk)

        denied = _deny_client_mutation(request, action_label="expediente.edit_full")
        if denied is not None:
            return denied

        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)

        try:
            payload = {k: request.data.get(k) for k in request.data.keys()}
        except Exception:
            payload = dict(request.data) if hasattr(request.data, "items") else {}

        # Normalizar inputs (todos opcionales).
        new_op = payload.get("operating_company_id")
        if new_op == "":
            new_op = None
        new_fp = (payload.get("forma_pago") or "").strip().upper() or None
        if new_fp and new_fp not in ("CREDITO", "CONTADO"):
            return Response({"detail": "forma_pago inválida"}, status=400)
        new_pd = payload.get("payment_days")
        if new_pd in ("", None):
            new_pd_val = None
        else:
            try:
                new_pd_val = int(new_pd)
            except (TypeError, ValueError):
                return Response({"detail": "payment_days inválido"}, status=400)
            if new_pd_val < 0:
                return Response({"detail": "payment_days no puede ser negativo"}, status=400)

        new_client_id = payload.get("client_id") or None

        lines_added   = payload.get("lines_added")
        lines_removed = payload.get("lines_removed")
        lines_updated = payload.get("lines_updated")
        for _name in ("lines_added", "lines_removed", "lines_updated"):
            _val = locals()[_name]
            if isinstance(_val, str):
                try:
                    parsed = json.loads(_val) if _val.strip() else None
                except json.JSONDecodeError:
                    return Response({"detail": f"{_name} no es JSON válido"}, status=400)
                if _name == "lines_added":
                    lines_added = parsed
                elif _name == "lines_removed":
                    lines_removed = parsed
                else:
                    lines_updated = parsed
        for _nm, _v in (
            ("lines_added", lines_added),
            ("lines_removed", lines_removed),
            ("lines_updated", lines_updated),
        ):
            if _v is not None and not isinstance(_v, list):
                return Response({"detail": f"{_nm} debe ser array"}, status=400)

        lines_added   = lines_added or []
        lines_removed = lines_removed or []
        lines_updated = lines_updated or []

        # Sprint 2026-06-13 · SPLIT — ids de líneas seleccionadas para mover
        # a un expediente NUEVO (misma OC + documentos) con el nuevo operador/
        # cliente. Vacío = sin split (comportamiento normal: todo en el mismo).
        split_ids = payload.get("split_line_ids")
        if isinstance(split_ids, str):
            try:
                split_ids = json.loads(split_ids) if split_ids.strip() else []
            except json.JSONDecodeError:
                return Response({"detail": "split_line_ids no es JSON válido"}, status=400)
        split_ids = [str(x) for x in (split_ids or []) if x]

        # Sprint 2026-06-13 · SPLIT PARCIAL — cantidades a separar por línea
        # ({line_id: qty}). Si una línea seleccionada trae aquí una cantidad
        # MENOR a su total, el original conserva el resto y solo `qty` se va al
        # nuevo expediente. Sin entrada (o >= total) -> se mueve la línea entera.
        _split_qty_raw = payload.get("split_quantities")
        if isinstance(_split_qty_raw, str):
            try:
                _split_qty_raw = json.loads(_split_qty_raw) if _split_qty_raw.strip() else {}
            except json.JSONDecodeError:
                _split_qty_raw = {}
        _split_qty_by_id = {}
        if isinstance(_split_qty_raw, dict):
            for _k, _v in _split_qty_raw.items():
                try:
                    _split_qty_by_id[str(_k)] = int(_v)
                except (TypeError, ValueError):
                    continue

        # operating_company efectivo (para resolver unit_price legacy de adds).
        eff_op = (
            str(new_op) if new_op is not None
            else (str(getattr(exp, "operating_company_id", "") or "") or None)
        )

        added_ids = removed_ids = updated_ids = None
        split_res = None
        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    # 0) SPLIT — solo se ejecuta cuando hay un cambio REAL que lo
                    #    justifique: cambio de operador, cambio de cliente, algunas
                    #    líneas seleccionadas quedan en el original, o alguna línea
                    #    se parte con cantidad menor a la actual. Si el frontend
                    #    envía split_line_ids con todas las líneas y cantidades
                    #    iguales solo por hidratación, NO debe generar un nuevo
                    #    expediente.
                    if split_ids:
                        c.execute(
                            """
                            SELECT id::text, qty
                              FROM expedientes.linea
                             WHERE expediente_id = %s::uuid
                               AND is_active = TRUE
                            """,
                            [str(exp.id)],
                        )
                        active_qty_by_id = {str(r[0]): int(r[1] or 0) for r in c.fetchall()}
                        active_line_ids = set(active_qty_by_id.keys())
                        split_id_set = set(split_ids)

                        cur_op = str(getattr(exp, "operating_company_id", "") or "") or None
                        cur_client = str(getattr(exp, "client_id", "") or "") or None

                        # El split se dispara ÚNICAMENTE cuando cambia el
                        # cliente, cuando se mueve solo un subconjunto de líneas
                        # o cuando se parte alguna cantidad. Un cambio de
                        # operador con TODAS las líneas y las mismas cantidades
                        # es una actualización in-place del expediente original,
                        # no un split.
                        client_changed = bool(new_client_id) and str(new_client_id) != cur_client
                        subset_split = split_id_set != active_line_ids

                        # Ola 5 · 2026-11-03 · la decisión vive en una función
                        # pura y testeable (decide_split). Un cambio SOLO de
                        # cantidad ya no parte el expediente.
                        split_intent = str(payload.get("split_intent") or "").lower() in (
                            "1", "true", "yes", "on",
                        )
                        _new_qty_by_id = {}
                        for _u in (lines_updated or []):
                            if isinstance(_u, dict) and _u.get("id") is not None:
                                try:
                                    _new_qty_by_id[str(_u["id"])] = int(_u.get("qty"))
                                except (TypeError, ValueError):
                                    continue
                        is_real_split, _split_detail = decide_split(
                            split_ids=split_ids,
                            active_line_ids=active_line_ids,
                            client_changed=client_changed,
                            split_quantities=_split_qty_by_id,
                            new_qty_by_id=_new_qty_by_id,
                            split_intent=split_intent,
                            has_lines_updated=bool(lines_updated),
                        )
                        partial_qty_split = _split_detail["partial_qty_split"]

                        # Log de diagnóstico para que el soporte vea por qué se
                        # disparó (o no) el split en producción.
                        log.info(
                            "[edit_full] split decision: client_changed=%s "
                            "subset_split=%s partial_qty_split=%s cur_op=%s cur_client=%s new_op=%s",
                            client_changed, subset_split, partial_qty_split,
                            cur_op, cur_client, new_op,
                        )

                        if is_real_split:
                            _qty_by_id = {}
                            for _u in (lines_updated or []):
                                if isinstance(_u, dict) and _u.get("id"):
                                    _qty_by_id[str(_u["id"])] = _u.get("qty")
                            split_res = self._split_lines_to_new_expediente(
                                cursor=c, exp=exp, line_ids=split_ids,
                                new_op=new_op, new_client_id=new_client_id,
                                forma_pago=new_fp, payment_days=new_pd_val,
                                qty_by_id=_qty_by_id, split_qty_by_id=_split_qty_by_id,
                            )
                            # El original NO cambia operador/cliente/forma_pago al
                            # partir; y las líneas movidas se excluyen de las ops.
                            new_op = None; new_fp = None; new_pd_val = None; new_client_id = None
                            eff_op = str(getattr(exp, "operating_company_id", "") or "") or None
                            _sset = {str(x) for x in split_ids}
                            lines_removed = [r for r in lines_removed if str(r) not in _sset]
                            lines_updated = [u for u in lines_updated
                                             if not (isinstance(u, dict) and str(u.get("id")) in _sset)]

                    # 1) Metadatos a nivel expediente.
                    sets, args = [], []
                    if new_op is not None:
                        sets.append("operating_company_id = %s")
                        args.append(str(new_op))
                    if new_fp is not None:
                        sets.append("forma_pago = %s")
                        args.append(new_fp)
                    if new_pd_val is not None:
                        sets.append("credit_days = %s")
                        sets.append("credit_days_cliente = %s")
                        args.append(new_pd_val)
                        args.append(new_pd_val)
                    if new_client_id and str(new_client_id) != str(getattr(exp, "client_id", "") or ""):
                        sets.append("client_id = %s::uuid")
                        args.append(str(new_client_id))
                    if sets:
                        sets.append("updated_at = NOW()")
                        c.execute(
                            f"UPDATE expedientes.expediente SET {', '.join(sets)} "
                            f"WHERE id = %s::uuid",
                            args + [str(exp.id)],
                        )

                    # 2) Cascada de metadatos a TODOS los ART-04 activos del
                    #    expediente (mantiene consistencia con la vista por-SAP).
                    art_sets, art_args = [], []
                    if new_op is not None:
                        art_sets.append("operating_company_id = %s")
                        art_args.append(str(new_op))
                    if new_fp is not None:
                        art_sets.append("forma_pago = %s")
                        art_args.append(new_fp)
                    if new_pd_val is not None:
                        art_sets.append("payment_days = %s")
                        art_args.append(new_pd_val)
                    if art_sets:
                        art_sets.append("updated_at = NOW()")
                        try:
                            c.execute(
                                f"""
                                UPDATE expedientes.artifact_instances
                                   SET {', '.join(art_sets)}
                                 WHERE expediente_id = %s::uuid
                                   AND artifact_code = 'ART-04'
                                   AND is_active = TRUE
                                """,
                                art_args + [str(exp.id)],
                            )
                        except Exception as e:
                            log.warning("[edit_full] cascade ART-04 falló: %s", e)

                    # 3) Operaciones de líneas sobre TODO el expediente.
                    added_ids, removed_ids, updated_ids = self._apply_full_line_ops(
                        cursor=c,
                        exp=exp,
                        operating_company_id=eff_op,
                        target_client_id=(str(new_client_id) if new_client_id else None),
                        lines_added=lines_added,
                        lines_removed=lines_removed,
                        lines_updated=lines_updated,
                    )

                    # 3.5) OVERRIDE MANUAL de precios por SKU (Paso 3 edición
                    #      general). El admin fijó Precio MWT / Precio Cliente
                    #      por SKU; se aplica a TODAS las líneas activas de ese
                    #      SKU en el expediente. "El precio manual manda".
                    _line_prices = payload.get("line_prices")
                    if isinstance(_line_prices, str):
                        try:
                            _line_prices = json.loads(_line_prices)
                        except (TypeError, ValueError):
                            _line_prices = None
                    if _line_prices:
                        def _dec_pos_ef(v):
                            try:
                                d = Decimal(str(v))
                                return d if d > 0 else None
                            except (TypeError, ValueError, InvalidOperation):
                                return None
                        _is_mwt_op_ef = (
                            bool(eff_op)
                            and str(eff_op).lower() == str(MWT_OPERATING_CLIENT_ID).lower()
                        )
                        # Sprint 2026-07-15 · si hubo split, las líneas se
                        # MOVIERON a un expediente nuevo; el override de precio
                        # debe aplicarse allí también (si no, quedan con el
                        # precio re-derivado del motor por el split).
                        _lp_exp_ids = [str(exp.id)]
                        if split_res and split_res.get("new_expediente_id"):
                            _lp_exp_ids.append(str(split_res["new_expediente_id"]))
                        for _lp in _line_prices:
                            if not isinstance(_lp, dict):
                                continue
                            _sku_lp = (_lp.get("sku") or "").strip().upper()
                            if not _sku_lp:
                                continue
                            _upc = _dec_pos_ef(_lp.get("unit_price_client"))
                            _upm = _dec_pos_ef(_lp.get("unit_price_mwt"))
                            _parts, _pargs = [], []
                            if _upc is not None:
                                _parts.append("unit_price_client = %s")
                                _pargs.append(str(_upc))
                            if _upm is not None:
                                _parts.append("unit_price_mwt = %s")
                                _pargs.append(str(_upm))
                            if not _parts:
                                continue
                            _legacy = (_upm if (_is_mwt_op_ef and _upm is not None)
                                       else (_upc if _upc is not None else _upm))
                            if _legacy is not None:
                                _parts.append("unit_price = %s")
                                _pargs.append(str(_legacy))
                                _parts.append("total_price = ROUND(%s * qty, 2)")
                                _pargs.append(str(_legacy))
                            _parts.append("updated_at = NOW()")
                            for _eid in _lp_exp_ids:
                                c.execute(
                                    f"UPDATE expedientes.linea SET {', '.join(_parts)} "
                                    f"WHERE expediente_id = %s::uuid "
                                    f"AND upper(sku) = %s AND is_active = TRUE",
                                    _pargs + [_eid, _sku_lp],
                                )
                        # Recalcular total del expediente NUEVO (split) tras override.
                        if split_res and split_res.get("new_expediente_id"):
                            c.execute(
                                """
                                UPDATE expedientes.expediente e
                                   SET total_cost = COALESCE((
                                         SELECT SUM(l.total_price) FROM expedientes.linea l
                                          WHERE l.expediente_id = e.id AND l.is_active = TRUE
                                       ), 0), updated_at = NOW()
                                 WHERE e.id = %s::uuid
                                """,
                                [str(split_res["new_expediente_id"])],
                            )

                    # 4) Recalcular total_cost del expediente.
                    c.execute(
                        """
                        UPDATE expedientes.expediente e
                           SET total_cost = COALESCE((
                                 SELECT SUM(l.total_price)
                                   FROM expedientes.linea l
                                  WHERE l.expediente_id = e.id
                                    AND l.is_active = TRUE
                               ), 0),
                               updated_at = NOW()
                         WHERE e.id = %s::uuid
                        """,
                        [str(exp.id)],
                    )

                    # 5) Auditoría (schema real de pipeline.event_log).
                    try:
                        emitter_id = getattr(request.user, "id", None)
                        emitter_role = (
                            getattr(request.user, "role_default", None)
                            or getattr(request.user, "role", None)
                            or "unknown"
                        )
                        c.execute(
                            """
                            INSERT INTO pipeline.event_log
                              (id, correlation_id,
                               event_type, aggregate_type, aggregate_id,
                               payload,
                               emitted_by_id, emitted_by_role,
                               is_active, created_at, updated_at)
                            VALUES
                              (%s, %s,
                               'expediente.edit_full', 'expediente', %s::uuid,
                               %s::jsonb,
                               %s, %s,
                               TRUE, NOW(), NOW())
                            """,
                            [
                                str(uuid.uuid4()),
                                str(uuid.uuid4()),
                                str(exp.id),
                                json.dumps({
                                    "expediente_id": str(exp.id),
                                    "operating_company_id": eff_op,
                                    "forma_pago": new_fp,
                                    "payment_days": new_pd_val,
                                    "lines_added": added_ids,
                                    "lines_removed": removed_ids,
                                    "lines_updated": updated_ids,
                                }),
                                str(emitter_id) if emitter_id else None,
                                emitter_role,
                            ],
                        )
                    except Exception as e:
                        log.warning("[edit_full] event_log falló (no-fatal): %s", e)
        except Exception as e:
            log.exception("[edit_full] patch failed: %s", e)
            return Response({"detail": "patch_failed", "error": str(e)[:200]}, status=500)

        # Etapa 1 · intención del split: modo (LOGISTICO|COMERCIAL) + motivo.
        _split_modo = (payload.get("split_modo") or "LOGISTICO").strip().upper()
        _split_motivo = (payload.get("split_motivo") or "").strip() or None
        if split_res and split_res.get("new_expediente_id") and _split_motivo:
            try:
                with connection.cursor() as c:
                    c.execute("""
                        UPDATE expedientes.expediente
                           SET notas = COALESCE(notas || E'\n', '') || %s,
                               updated_at = NOW()
                         WHERE id = %s::uuid
                    """, [f"[SPLIT {_split_modo}] {_split_motivo}",
                          str(split_res["new_expediente_id"])])
            except Exception as e:
                log.warning("[edit_full] no pude guardar split_motivo: %s", e)

        return Response({
            "ok": True,
            "expediente_id": str(exp.id),
            "operating_company_id": eff_op,
            "forma_pago": new_fp or getattr(exp, "forma_pago", None),
            "payment_days": new_pd_val if new_pd_val is not None else getattr(exp, "credit_days", None),
            "lines_added": added_ids or [],
            "lines_removed": removed_ids or [],
            "lines_updated": updated_ids or [],
            "full": True,
            "split": split_res,
            "new_expediente_id": (split_res or {}).get("new_expediente_id"),
            "new_expediente_codigo": (split_res or {}).get("new_codigo"),
            "new_oc_id": (split_res or {}).get("new_oc_id"),
            "split_modo": _split_modo,
            "split_motivo": _split_motivo,
        }, status=200)

    def _get_full(self, request, pk=None):
        # Lookup tolerante: pk puede ser UUID o codigo.
        exp = None
        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            exp = None
        except (ValueError, TypeError):
            exp = None
        if exp is None:
            try:
                exp = Expediente.objects.get(codigo=pk, is_active=True)
            except Expediente.DoesNotExist:
                return Response({"detail": "Expediente no existe"}, status=404)

        is_client = _is_client_viewer(request)
        if is_client:
            user_companies = list(getattr(request.user, "legal_entity_ids", None) or [])
            if not user_companies:
                return Response({"detail": "forbidden"}, status=403)
            pool = {str(c) for c in user_companies}
            client_ok = str(getattr(exp, "client_id", "") or "") in pool
            oc_ok     = str(getattr(exp, "operating_company_id", "") or "") in pool
            if not (client_ok or oc_ok):
                return Response({"detail": "forbidden"}, status=403)

        # Líneas activas del expediente (SIN filtro de SAP).
        lines_out = []
        sap_value_mwt    = Decimal("0")
        sap_value_client = Decimal("0")
        try:
            with connection.cursor() as c:
                c.execute("""
                    SELECT l.id::text,
                           l.producto_id::text,
                           l.sku,
                           l.size,
                           l.qty,
                           l.unit_price,
                           l.unit_price_mwt,
                           l.unit_price_client,
                           l.sap
                      FROM expedientes.linea l
                     WHERE l.expediente_id = %s::uuid
                       AND l.is_active = TRUE
                     ORDER BY l.created_at ASC, l.id ASC
                """, [str(exp.id)])
                rows = c.fetchall()
        except Exception as e:
            log.exception("[get_full] lineas lookup failed: %s", e)
            return Response({"detail": "lookup_failed", "error": str(e)[:200]}, status=500)

        # Labels de productos (best-effort).
        product_labels = {}
        try:
            pids = [r[1] for r in rows if r[1]]
            unique_pids = list({p for p in pids if p})
            if unique_pids:
                with connection.cursor() as c:
                    placeholders = ",".join(["%s::uuid"] * len(unique_pids))
                    c.execute(
                        f"SELECT id::text, nombre FROM productos.producto "
                        f"WHERE id IN ({placeholders})",
                        unique_pids,
                    )
                    for pid, nombre in c.fetchall():
                        product_labels[pid] = nombre
        except Exception as e:
            log.warning("[get_full] product label lookup failed: %s", e)

        # Label de cliente (best-effort).
        client_label = None
        client_id_val = getattr(exp, "client_id", None)
        if client_id_val:
            try:
                with connection.cursor() as c:
                    c.execute(
                        "SELECT COALESCE(razon_social, nombre_comercial) FROM clientes.cliente "
                        "WHERE id = %s::uuid LIMIT 1",
                        [str(client_id_val)],
                    )
                    cr = c.fetchone()
                    if cr:
                        client_label = cr[0]
            except Exception as e:
                log.warning("[get_full] client label lookup failed: %s", e)

        for r in rows:
            (lid, pid, sku, size, qty, up_legacy, up_mwt, up_cli, sapv) = r
            try:
                qty_d = Decimal(str(qty or 0))
                upm_d = Decimal(str(up_mwt or 0))
                upc_d = Decimal(str(up_cli or 0))
            except (TypeError, ValueError, ArithmeticError):
                qty_d, upm_d, upc_d = Decimal("0"), Decimal("0"), Decimal("0")
            sap_value_mwt    += (qty_d * upm_d)
            sap_value_client += (qty_d * upc_d)
            lines_out.append({
                "id":                str(lid),
                "producto_id":       str(pid) if pid else None,
                "sku":               sku,
                "talla":             size,
                "qty":               int(qty_d) if qty_d == qty_d.to_integral_value() else float(qty_d),
                "unit_price_mwt":    None if is_client else float(upm_d),
                "unit_price_client": float(upc_d),
                "product_label":     product_labels.get(str(pid)) if pid else None,
                "sap":               sapv,
            })

        return Response({
            "expediente_id":        str(exp.id),
            "expediente_codigo":    getattr(exp, "codigo", None),
            "sap_id":               None,
            "full":                 True,
            "client_id":            str(client_id_val) if client_id_val else None,
            "client_label":         client_label,
            "operating_company_id": str(getattr(exp, "operating_company_id", "") or "") or None,
            "forma_pago":           getattr(exp, "forma_pago", None),
            "payment_days":         getattr(exp, "credit_days", None),
            "sap_value_mwt":        None if is_client else float(sap_value_mwt.quantize(Decimal("0.01"))),
            "sap_value_client":     float(sap_value_client.quantize(Decimal("0.01"))),
            "lines":                lines_out,
        }, status=200)

    # ══════════════════════════════════════════════════════════
    # Helper · SPLIT — mueve un subconjunto de líneas a un expediente
    # NUEVO (misma OC + documentos vía oc_id) con el nuevo operador/
    # cliente y precios recalculados. Devuelve dict o None.
    # ══════════════════════════════════════════════════════════
    def _split_lines_to_new_expediente(
        self, *, cursor, exp, line_ids, new_op, new_client_id,
        forma_pago, payment_days, qty_by_id=None, split_qty_by_id=None,
    ):
        import re as _re
        from apps.commercial.views import compute_client_price  # noqa: PLC0415
        qty_by_id = qty_by_id or {}
        split_qty_by_id = split_qty_by_id or {}
        if not line_ids:
            return None
        placeholders = ",".join(["%s::uuid"] * len(line_ids))
        cursor.execute(
            f"""
            SELECT l.id::text, l.producto_id::text, l.sku, COALESCE(l.size, ''),
                   l.qty, p.marca_id::text, p.precio_lista, p.precio_mwt,
                   COALESCE(p.especificaciones->'client_prices', '{{}}'::jsonb)
              FROM expedientes.linea l
              LEFT JOIN productos.producto p ON p.id = l.producto_id
             WHERE l.id IN ({placeholders})
               AND l.expediente_id = %s::uuid
               AND l.is_active = TRUE
            """,
            line_ids + [str(exp.id)],
        )
        rows = cursor.fetchall()
        if not rows:
            return None

        # Sólo se quita un sufijo de split previo (-2, -3…), NUNCA el número de
        # OC (>=4 dígitos). Así EXP-504960 → EXP-504960-2 (no "EXP-2").
        base = _re.sub(r"-\d{1,3}$", "", str(getattr(exp, "codigo", "") or "EXP"))
        # Sprint 2026-06-13 · codigo del expediente nuevo: base-2, base-3, …
        # hasta encontrar uno LIBRE. expediente.codigo es UNIQUE GLOBAL (incluye
        # inactivos), así que comparamos contra TODOS los codigos existentes —
        # no contra un COUNT de activos (que colisionaba con splits previos).
        cursor.execute(
            "SELECT codigo FROM expedientes.expediente "
            "WHERE codigo = %s OR codigo LIKE %s",
            [base, base + "-%"],
        )
        _existing = {str(r[0]) for r in cursor.fetchall()}
        _k = 2
        while f"{base}-{_k}" in _existing:
            _k += 1
        new_codigo = f"{base}-{_k}"
        new_id = str(uuid.uuid4())

        eff_client = str(new_client_id) if new_client_id else (
            str(getattr(exp, "client_id", "") or "") or None)
        eff_op_new = str(new_op) if new_op else (
            str(getattr(exp, "operating_company_id", "") or "") or None)
        orig_oc_id = str(getattr(exp, "oc_id", "") or "") or None

        # ── OC NUEVA: clona la original (MISMO codigo/PO + proforma).
        #    Etapa 1 · NO hereda SAP ni estado comercial: el pedido nuevo
        #    nace EMITIDA y sin SAP; cada comercialización tiene su propia
        #    confirmación. Los codigos de OC duplicados están permitidos (E8).
        new_oc_id = str(uuid.uuid4())
        if orig_oc_id:
            cursor.execute(
                """
                INSERT INTO expedientes.oc
                  (id, codigo, client_id, brand_id, proforma, sap, estado, moneda,
                   issued_at, total_value, total_invoiced, total_paid, balance,
                   coverage_pct, lines_count, lines_with_sap, air_pct, sea_pct,
                   credit_days_max, credit_band, notas, visibility_tier,
                   is_active, created_at, updated_at)
                SELECT %s, codigo, %s::uuid, brand_id, proforma, NULL, 'EMITIDA', moneda,
                       issued_at, 0, 0, 0, 0,
                       0, 0, 0, 0, 0,
                       credit_days_max, credit_band, notas, visibility_tier,
                       TRUE, NOW(), NOW()
                  FROM expedientes.oc
                 WHERE id = %s::uuid
                """,
                [new_oc_id, eff_client, orig_oc_id],
            )
        else:
            cursor.execute(
                """
                INSERT INTO expedientes.oc
                  (id, codigo, client_id, estado, moneda, issued_at,
                   is_active, created_at, updated_at)
                VALUES (%s, %s, %s::uuid, 'PENDIENTE', 'USD', NOW(),
                        TRUE, NOW(), NOW())
                """,
                [new_oc_id, str(getattr(exp, "codigo", "") or new_oc_id)[:32], eff_client],
            )

        # ── Expediente NUEVO bajo la OC nueva (1:1).
        cursor.execute(
            """
            INSERT INTO expedientes.expediente
              (id, codigo, oc_id, client_id, brand_id, operating_company_id,
               estado, modo_operacion, moneda,
               total_cost, total_invoiced, total_paid, balance,
               forma_pago, credit_days, credit_days_cliente,
               is_active, created_at, updated_at, last_event_at)
            SELECT %s, %s, %s::uuid, %s::uuid, e.brand_id, %s::uuid,
                   'REGISTRO', e.modo_operacion, e.moneda,
                   0, 0, 0, 0,
                   COALESCE(%s, e.forma_pago),
                   COALESCE(%s, e.credit_days),
                   COALESCE(%s, e.credit_days_cliente),
                   TRUE, NOW(), NOW(), NOW()
              FROM expedientes.expediente e
             WHERE e.id = %s::uuid
            """,
            [new_id, new_codigo, new_oc_id, eff_client, eff_op_new,
             forma_pago, payment_days, payment_days, str(exp.id)],
        )

        is_mwt_op = bool(eff_op_new) and eff_op_new.lower() == str(MWT_OPERATING_CLIENT_ID).lower()

        def _dec(v):
            try:
                d = Decimal(str(v))
                return d if d > 0 else None
            except (TypeError, ValueError, ArithmeticError):
                return None

        moved = []
        for (lid, pid, sku_db, size_db, qty_db, brand_id, pl, p_mwt_override, cp_json) in rows:
            cp = cp_json or {}
            if isinstance(cp, str):
                try:
                    cp = json.loads(cp)
                except (TypeError, ValueError):
                    cp = {}
            p_mwt = _dec(cp.get(MWT_OPERATING_CLIENT_ID) or cp.get(str(MWT_OPERATING_CLIENT_ID)))
            if p_mwt is None:
                p_mwt = _dec(p_mwt_override)
            if p_mwt is None and brand_id and sku_db:
                try:
                    p_mwt = compute_client_price(client_id=MWT_OPERATING_CLIENT_ID,
                                                 brand_id=brand_id, product_sku=sku_db, days_req=0)
                except (TypeError, ValueError, ArithmeticError):
                    p_mwt = None
            if not (p_mwt and p_mwt > 0):
                p_mwt = _dec(pl) or Decimal("0")
            p_cli = None
            if eff_client:
                p_cli = _dec(cp.get(str(eff_client)) or cp.get(eff_client))
                if p_cli is None and brand_id and sku_db:
                    try:
                        p_cli = compute_client_price(client_id=eff_client,
                                                     brand_id=brand_id, product_sku=sku_db, days_req=0)
                    except (TypeError, ValueError, ArithmeticError):
                        p_cli = None
            if not (p_cli and p_cli > 0):
                p_cli = p_mwt
            # Cantidad TOTAL de la línea (permite total editado vía qty_by_id;
            # por defecto la cantidad real en BD).
            try:
                orig_qty = int(qty_by_id.get(lid, qty_db) or qty_db or 0)
            except (TypeError, ValueError):
                orig_qty = int(qty_db or 0)
            # Cantidad a SEPARAR hacia el nuevo expediente. Default = total
            # (mover la línea entera). Clamp a [0, orig_qty].
            try:
                split_q = int(split_qty_by_id.get(lid, orig_qty) or orig_qty)
            except (TypeError, ValueError):
                split_q = orig_qty
            split_q = max(0, min(split_q, orig_qty))
            if split_q <= 0:
                continue  # nada que separar

            unit = p_mwt if is_mwt_op else p_cli
            new_total = (Decimal(unit) * Decimal(split_q)).quantize(Decimal("0.01"))

            if split_q >= orig_qty:
                # MOVER la línea entera a la OC+expediente nuevos (con repricing).
                # Etapa 1 · la identidad nueva nace sin SAP ni fecha de producción
                # (PENDIENTE_SAP): no se traslada la confirmación comercial del
                # pedido original. Consistente con el split parcial y el SAP-split.
                cursor.execute(
                    """
                    UPDATE expedientes.linea
                       SET oc_id = %s::uuid, expediente_id = %s::uuid, qty = %s,
                           unit_price = %s, unit_price_mwt = %s, unit_price_client = %s,
                           total_price = %s,
                           sap = NULL, production_date = NULL, estado = 'PENDIENTE_SAP',
                           updated_at = NOW()
                     WHERE id = %s::uuid
                    """,
                    [new_oc_id, new_id, split_q, str(unit), str(p_mwt), str(p_cli), str(new_total), lid],
                )
                moved.append(lid)
            else:
                # PARCIAL: el ORIGINAL conserva (orig_qty - split_q) con su
                # precio por unidad intacto; se CREA una línea nueva en el
                # nuevo expediente con split_q (repriced).
                remain = orig_qty - split_q
                cursor.execute(
                    """
                    UPDATE expedientes.linea
                       SET total_price = ROUND(
                               (CASE WHEN qty > 0 THEN total_price / qty
                                     ELSE unit_price END) * %s, 2),
                           qty = %s, updated_at = NOW()
                     WHERE id = %s::uuid
                    """,
                    [remain, remain, lid],
                )
                new_line_id = str(uuid.uuid4())
                cursor.execute(
                    """
                    INSERT INTO expedientes.linea
                      (id, oc_id, expediente_id, producto_id, sku, size, qty,
                       unit_price, unit_price_mwt, unit_price_client, total_price,
                       estado, is_active, created_at, updated_at)
                    SELECT %s::uuid, %s::uuid, %s::uuid, producto_id, sku, size, %s,
                           %s, %s, %s, %s,
                           'PENDIENTE_SAP', TRUE, NOW(), NOW()
                      FROM expedientes.linea
                     WHERE id = %s::uuid
                    """,
                    [new_line_id, new_oc_id, new_id, split_q,
                     str(unit), str(p_mwt), str(p_cli), str(new_total), lid],
                )
                moved.append(new_line_id)

        # ── Clonar documentos comerciales de la OC original → OC nueva.
        if orig_oc_id:
            cursor.execute(
                """
                INSERT INTO expedientes.documento
                  (id, oc_id, expediente_id, kind, codigo, file_ext,
                   file_size_bytes, storage_url, author, fecha,
                   audience, is_active, created_at, updated_at)
                SELECT gen_random_uuid(), %s::uuid,
                       CASE WHEN expediente_id IS NOT NULL THEN %s::uuid ELSE NULL END,
                       kind, codigo, file_ext, file_size_bytes, storage_url,
                       author, fecha, audience, TRUE, NOW(), NOW()
                  FROM expedientes.documento
                 WHERE oc_id = %s::uuid AND is_active = TRUE
                """,
                [new_oc_id, new_id, orig_oc_id],
            )

        # ── Costos operativos por SKU/talla: las asignaciones a nodo
        #    (inventario.expediente_nodo_assignment) llevan
        #    costo_operativo_unitario_usd. Reasignamos al expediente NUEVO las
        #    de los (producto, talla) que quedaron SOLO en el nuevo (movidos por
        #    completo). En split parcial la línea sigue en el original, así que
        #    el costo del stock físico permanece allí. No-op si no hay
        #    asignaciones (caso típico en REGISTRO/Pendiente-SAP).
        cursor.execute(
            """
            UPDATE inventario.expediente_nodo_assignment a
               SET expediente_id = %s::uuid, updated_at = NOW()
             WHERE a.expediente_id = %s::uuid
               AND a.is_active = TRUE
               AND EXISTS (
                     SELECT 1 FROM expedientes.linea l
                      WHERE l.expediente_id = %s::uuid AND l.is_active = TRUE
                        AND l.producto_id = a.producto_id
                        AND COALESCE(l.size, '') = COALESCE(a.talla, ''))
               AND NOT EXISTS (
                     SELECT 1 FROM expedientes.linea l2
                      WHERE l2.expediente_id = %s::uuid AND l2.is_active = TRUE
                        AND l2.producto_id = a.producto_id
                        AND COALESCE(l2.size, '') = COALESCE(a.talla, ''))
            """,
            [new_id, str(exp.id), new_id, str(exp.id)],
        )

        # ── Recalcular totales: ambos expedientes y ambas OCs.
        cursor.execute(
            """
            UPDATE expedientes.expediente e
               SET total_cost = COALESCE((
                     SELECT SUM(l.total_price) FROM expedientes.linea l
                      WHERE l.expediente_id = e.id AND l.is_active = TRUE
                   ), 0), updated_at = NOW()
             WHERE e.id IN (%s::uuid, %s::uuid)
            """,
            [new_id, str(exp.id)],
        )
        for _oc in (new_oc_id, orig_oc_id):
            if not _oc:
                continue
            cursor.execute(
                """
                UPDATE expedientes.oc o
                   SET total_value = COALESCE((
                         SELECT SUM(l.total_price) FROM expedientes.linea l
                          WHERE l.oc_id = o.id AND l.is_active = TRUE), 0),
                       lines_count = COALESCE((
                         SELECT COUNT(*) FROM expedientes.linea l
                          WHERE l.oc_id = o.id AND l.is_active = TRUE), 0),
                       updated_at = NOW()
                 WHERE o.id = %s::uuid
                """,
                [_oc],
            )

        return {"new_expediente_id": new_id, "new_oc_id": new_oc_id,
                "new_codigo": new_codigo,
                "moved_line_ids": moved, "moved_count": len(moved)}

    # ══════════════════════════════════════════════════════════
    # Helper · operaciones de líneas sobre TODO el expediente.
    # Idéntico a _apply_sap_line_ops pero SIN filtro por SAP; las
    # líneas nuevas nacen con sap = NULL (PENDIENTE_SAP).
    # Devuelve (added_ids, removed_ids, updated_ids).
    # ══════════════════════════════════════════════════════════
    def _apply_full_line_ops(
        self, *, cursor, exp, operating_company_id,
        lines_added, lines_removed, lines_updated,
        target_client_id=None,
    ):
        eff_exp_id = str(exp.id)
        eff_client_id = (
            target_client_id if target_client_id is not None
            else getattr(exp, "client_id", None)
        )
        added_ids, removed_ids, updated_ids = [], [], []

        # ── lines_removed (soft-delete, sin filtro SAP) ─────────
        for raw_id in lines_removed:
            try:
                lid = str(raw_id).strip()
            except (TypeError, ValueError):
                continue
            if not lid:
                continue
            try:
                cursor.execute(
                    """
                    UPDATE expedientes.linea
                       SET is_active = FALSE,
                           updated_at = NOW()
                     WHERE id = %s::uuid
                       AND expediente_id = %s::uuid
                       AND is_active = TRUE
                    """,
                    [lid, eff_exp_id],
                )
                if cursor.rowcount and cursor.rowcount > 0:
                    removed_ids.append(lid)
            except Exception as e:
                log.warning("[edit_full] remove linea %s falló: %s", lid, e)

        # ── lines_updated (qty + recalc total_price) ────────────
        for ln in lines_updated:
            if not isinstance(ln, dict):
                continue
            lid = (ln.get("id") or "").strip() if isinstance(ln.get("id"), str) else str(ln.get("id") or "")
            if not lid:
                continue
            try:
                new_qty = int(ln.get("qty"))
            except (TypeError, ValueError):
                continue
            if new_qty <= 0:
                continue
            try:
                cursor.execute(
                    """
                    UPDATE expedientes.linea
                       SET qty = %s,
                           total_price = ROUND(%s::numeric * unit_price, 2),
                           updated_at = NOW()
                     WHERE id = %s::uuid
                       AND expediente_id = %s::uuid
                       AND is_active = TRUE
                    """,
                    [new_qty, new_qty, lid, eff_exp_id],
                )
                if cursor.rowcount and cursor.rowcount > 0:
                    updated_ids.append({"id": lid, "qty": new_qty})
            except Exception as e:
                log.warning("[edit_full] update linea %s falló: %s", lid, e)

        # ── lines_added (insert con snapshot dual de precios, sap NULL) ──
        if lines_added:
            from apps.commercial.views import compute_client_price  # noqa: PLC0415

            client_id_val = eff_client_id
            oc_id_val     = getattr(exp, "oc_id", None)

            unique_pids = []
            for ln in lines_added:
                if not isinstance(ln, dict):
                    continue
                pid = ln.get("producto_id")
                if isinstance(pid, str) and len(pid) == 36:
                    unique_pids.append(pid)
            unique_pids = list(set(unique_pids))

            price_map_mwt, price_map_client = {}, {}
            if unique_pids:
                try:
                    placeholders = ",".join(["%s::uuid"] * len(unique_pids))
                    cursor.execute(
                        f"""
                        SELECT id::text,
                               sku,
                               marca_id::text,
                               precio_lista,
                               precio_mwt,
                               COALESCE(especificaciones->'client_prices', '{{}}'::jsonb) AS client_prices
                          FROM productos.producto
                         WHERE id IN ({placeholders})
                        """,
                        unique_pids,
                    )

                    def _to_decimal(v):
                        try:
                            d = Decimal(str(v))
                            return d if d > 0 else None
                        except (TypeError, ValueError, ArithmeticError):
                            return None

                    for pid, sku_db, brand_id, pl, p_mwt_override, cp_json in cursor.fetchall():
                        cp_map = cp_json or {}
                        if isinstance(cp_map, str):
                            try:
                                cp_map = json.loads(cp_map)
                            except (TypeError, ValueError):
                                cp_map = {}

                        p_mwt = _to_decimal(
                            cp_map.get(MWT_OPERATING_CLIENT_ID)
                            or cp_map.get(str(MWT_OPERATING_CLIENT_ID))
                        )
                        if p_mwt is None:
                            p_mwt = _to_decimal(p_mwt_override)
                        if p_mwt is None and brand_id and sku_db:
                            try:
                                p_mwt = compute_client_price(
                                    client_id=MWT_OPERATING_CLIENT_ID,
                                    brand_id=brand_id,
                                    product_sku=sku_db,
                                    days_req=0,
                                )
                            except (TypeError, ValueError, ArithmeticError) as e:
                                log.warning("[edit_full] waterfall MWT pid=%s: %s", pid, e)
                                p_mwt = None
                        if p_mwt is not None and p_mwt > 0:
                            price_map_mwt[pid] = p_mwt
                        else:
                            try:
                                price_map_mwt[pid] = Decimal(str(pl or 0))
                            except (TypeError, ValueError, ArithmeticError):
                                price_map_mwt[pid] = Decimal("0")

                        p_cli = None
                        if client_id_val:
                            p_cli = _to_decimal(
                                cp_map.get(str(client_id_val))
                                or cp_map.get(client_id_val)
                            )
                        if p_cli is None and client_id_val and brand_id and sku_db:
                            try:
                                p_cli = compute_client_price(
                                    client_id=client_id_val,
                                    brand_id=brand_id,
                                    product_sku=sku_db,
                                    days_req=0,
                                )
                            except (TypeError, ValueError, ArithmeticError) as e:
                                log.warning("[edit_full] waterfall CLIENT pid=%s: %s", pid, e)
                                p_cli = None
                        if p_cli is not None and p_cli > 0:
                            price_map_client[pid] = p_cli
                        else:
                            price_map_client[pid] = price_map_mwt[pid]
                except Exception as e:
                    log.exception("[edit_full] price_map fetch failed: %s", e)
                    price_map_mwt, price_map_client = {}, {}

            for ln in lines_added:
                if not isinstance(ln, dict):
                    continue
                sku = (ln.get("sku") or "").strip().upper()[:64]
                if not sku:
                    continue
                talla = (ln.get("talla") or ln.get("size") or "")
                talla = (str(talla).strip().upper()[:16] or None) if talla else None
                cantidad = ln.get("cantidad") or ln.get("qty") or 0
                try:
                    cantidad = int(cantidad)
                except (TypeError, ValueError):
                    cantidad = 0
                if cantidad <= 0:
                    continue
                pid = ln.get("producto_id")
                pid = str(pid) if pid else None
                unit_price_mwt    = (price_map_mwt.get(pid, Decimal("0"))
                                     if pid else Decimal("0"))
                unit_price_client = (price_map_client.get(pid, Decimal("0"))
                                     if pid else Decimal("0"))
                unit_price = (unit_price_mwt
                              if str(operating_company_id) == MWT_OPERATING_CLIENT_ID
                              else unit_price_client)
                total_price = (unit_price * Decimal(cantidad)).quantize(Decimal("0.01"))

                new_line_id = uuid.uuid4()
                try:
                    cursor.execute(
                        """
                        INSERT INTO expedientes.linea (
                            id, oc_id, expediente_id, producto_id,
                            sku, size, qty,
                            unit_price, unit_price_mwt, unit_price_client,
                            total_price,
                            sap,
                            estado, is_active, created_at, updated_at
                        ) VALUES (
                            %s, %s, %s, %s,
                            %s, %s, %s,
                            %s, %s, %s,
                            %s,
                            NULL,
                            'PENDIENTE_SAP', TRUE, NOW(), NOW()
                        )
                        """,
                        [
                            str(new_line_id),
                            str(oc_id_val) if oc_id_val else None,
                            eff_exp_id,
                            pid,
                            sku, talla, cantidad,
                            unit_price, unit_price_mwt, unit_price_client,
                            total_price,
                        ],
                    )
                    added_ids.append(str(new_line_id))
                except Exception as e:
                    log.warning("[edit_full] insert linea sku=%s falló: %s", sku, e)

        return added_ids, removed_ids, updated_ids

    @action(
        detail=True,
        methods=["post"],
        url_path="upsert-sap",
        parser_classes=[MultiPartParser, FormParser, JSONParser],
    )
    def upsert_sap(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="expediente.upsert_sap")
        if denied is not None:
            return denied

        sap_id             = (request.data.get("sap_id") or "").strip()
        fecha_fabricacion  = (request.data.get("fecha_fabricacion") or "").strip()
        lineas_confirmadas = request.data.get("lineas_confirmadas") or "[]"
        documento_file     = (request.FILES.get("documento_sap")
                              or _file_from_storage_key(request))
        remove_documento   = (str(request.data.get("remove_documento") or "")
                              .lower() in ("true", "1", "yes"))

        if isinstance(lineas_confirmadas, str):
            try:
                lineas_confirmadas = json.loads(lineas_confirmadas)
            except json.JSONDecodeError:
                return Response({"detail": "lineas_confirmadas no es JSON valido"}, status=400)
        if not isinstance(lineas_confirmadas, list):
            return Response({"detail": "lineas_confirmadas debe ser lista"}, status=400)
        if not sap_id:
            return Response({"detail": "sap_id requerido"}, status=400)

        fabricacion_dt = None
        if fecha_fabricacion:
            try:
                fabricacion_dt = datetime.fromisoformat(fecha_fabricacion).date()
            except ValueError:
                return Response({"detail": "fecha_fabricacion debe ser YYYY-MM-DD"}, status=400)

        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)

        # Subir / reemplazar PDF (best-effort) — MinIO real
        new_storage_url = None
        new_paperless_id = None
        new_file_size = 0
        new_file_ext = None
        if documento_file:
            file_bytes = b"".join(chunk for chunk in documento_file.chunks())
            new_file_size = len(file_bytes)
            fname = documento_file.name or f"ART-04_{exp.codigo}.pdf"
            new_file_ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else None
            content_type = documento_file.content_type or "application/pdf"

            try:
                from apps.storage.services import put_object_stream
                safe_name = fname.replace("/", "_").replace("\\", "_")
                key = f"expediente/{exp.id}/art-04-{sap_id}-{safe_name}"
                up = put_object_stream(
                    key=key,
                    file_stream=io.BytesIO(file_bytes),
                    content_type=content_type,
                    length=new_file_size,
                )
                if up.get("ok"):
                    new_storage_url = key
                else:
                    log.warning("upsert_sap MinIO upload fallo: %s", up.get("error"))
            except Exception as e:
                log.warning("upsert_sap MinIO upload fallo: %s", e)

            try:
                from apps.storage.services import paperless_ingest
                p = paperless_ingest(
                    file_bytes=file_bytes,
                    filename=fname,
                    title=f"ART-04 - Confirmacion SAP - {exp.codigo} - {sap_id}",
                    document_type="Confirmacion SAP",
                    tags=["ART-04", "SAP", "C5", "upsert"],
                )
                new_paperless_id = p.get("task_id")
            except Exception as e:
                log.warning("paperless_ingest (upsert_sap) fallo: %s", e)

        try:
            with transaction.atomic():
                with connection.cursor() as c:
                    # Sprint 2026-05-01 (fix): el unique index ai_unique_active_artifact
                    # garantiza UN solo ART-04 activo por expediente. Buscamos
                    # sin filtrar por codigo (sap_id) — si existe lo actualizamos
                    # (renombrando el codigo si el sap cambio). Si no existe,
                    # insertamos uno nuevo.
                    c.execute("""
                        SELECT id FROM expedientes.artifact_instances
                         WHERE expediente_id = %s::uuid
                           AND artifact_code = 'ART-04'
                           AND is_active     = TRUE
                         ORDER BY created_at DESC LIMIT 1
                    """, [str(exp.id)])
                    row = c.fetchone()
                    artifact_id = row[0] if row else uuid.uuid4()

                    ocr_payload = {
                        "sap_id":            sap_id,
                        "fecha_fabricacion": fecha_fabricacion or None,
                        "expediente_code":   exp.codigo,
                        "lineas_confirmadas_count": len(lineas_confirmadas),
                        "upsert":            True,
                    }
                    if row:
                        # Sprint 2026-05-01 (fix): renombrar codigo al nuevo sap_id
                        # si cambio (caso "editar numero SAP").
                        update_fields = ["ocr_payload = %s::jsonb",
                                         "fecha = %s",
                                         "codigo = %s"]
                        update_args   = [json.dumps(ocr_payload),
                                         fabricacion_dt,
                                         sap_id]
                        if new_storage_url:
                            update_fields += ["storage_url = %s",
                                              "paperless_doc_id = %s",
                                              "file_size_bytes = %s",
                                              "file_ext = %s"]
                            update_args   += [new_storage_url, new_paperless_id,
                                              new_file_size, new_file_ext]
                        elif remove_documento:
                            update_fields += ["storage_url = NULL",
                                              "paperless_doc_id = NULL",
                                              "file_size_bytes = 0",
                                              "file_ext = NULL"]
                        update_args.append(str(artifact_id))
                        c.execute(
                            "UPDATE expedientes.artifact_instances SET "
                            + ", ".join(update_fields)
                            + " WHERE id = %s::uuid",
                            update_args,
                        )
                    else:
                        # Sprint 2026-05-06 · audience=ADMIN_ONLY (mismo
                        # criterio que confirm_sap arriba).
                        c.execute("""
                            INSERT INTO expedientes.artifact_instances (
                                id, expediente_id, oc_id,
                                artifact_code, kind, codigo,
                                file_ext, file_size_bytes, storage_url, paperless_doc_id,
                                ocr_status, ocr_engine, ocr_confidence, ocr_payload,
                                action_source, correlation_id,
                                author, fecha, visibility_tier, audience, is_active
                            ) VALUES (
                                %s, %s, %s,
                                'ART-04', 'Confirmacion SAP', %s,
                                %s, %s, %s, %s,
                                'DONE', 'manual-upload', 1.0, %s::jsonb,
                                'C5', %s,
                                %s, %s, 'INTERNAL', 'ADMIN_ONLY', TRUE
                            )
                        """, [
                            str(artifact_id), str(exp.id),
                            str(exp.oc_id) if exp.oc_id else None,
                            sap_id,
                            new_file_ext, new_file_size, new_storage_url, new_paperless_id,
                            json.dumps(ocr_payload),
                            str(uuid.uuid4()),
                            (getattr(request.user, "email", None) or "system"),
                            fabricacion_dt,
                        ])

                    # Sprint 2026-05-06 · upsert también la fila documento
                    # con audience=ADMIN_ONLY si subió un archivo nuevo.
                    # Si ya existía documento ART-04 para este sap_id, lo
                    # actualizamos; si no, lo insertamos.
                    if new_storage_url:
                        try:
                            c.execute("""
                                SELECT id FROM expedientes.documento
                                 WHERE expediente_id = %s::uuid
                                   AND kind = 'ART-04'
                                   AND codigo LIKE %s
                                   AND is_active = TRUE
                                 LIMIT 1
                            """, [str(exp.id), sap_id])
                            row_doc = c.fetchone()
                            if row_doc:
                                c.execute("""
                                    UPDATE expedientes.documento
                                       SET storage_url = %s,
                                           file_ext = %s,
                                           file_size_bytes = %s,
                                           audience = 'ADMIN_ONLY',
                                           fecha = %s,
                                           updated_at = NOW()
                                     WHERE id = %s
                                """, [
                                    new_storage_url, new_file_ext, new_file_size,
                                    fabricacion_dt, str(row_doc[0]),
                                ])
                            else:
                                c.execute("""
                                    INSERT INTO expedientes.documento (
                                        id, oc_id, expediente_id, kind, codigo,
                                        audience,
                                        file_ext, file_size_bytes, storage_url,
                                        author, fecha,
                                        is_active, created_at, updated_at
                                    ) VALUES (
                                        %s, %s, %s, 'ART-04', %s,
                                        'ADMIN_ONLY',
                                        %s, %s, %s,
                                        %s, %s,
                                        TRUE, NOW(), NOW()
                                    )
                                """, [
                                    str(uuid.uuid4()),
                                    str(exp.oc_id) if exp.oc_id else None,
                                    str(exp.id),
                                    sap_id,
                                    new_file_ext, new_file_size, new_storage_url,
                                    (getattr(request.user, "email", None) or "system"),
                                    fabricacion_dt,
                                ])
                        except Exception as e:
                            log.warning(
                                "[upsert_sap] documento ADMIN_ONLY upsert fallo: %s", e
                            )

                    # Actualizar lineas
                    for item in lineas_confirmadas:
                        linea_id      = item.get("linea_id") or item.get("id")
                        qty_conf      = item.get("qty_confirmada")
                        unit_price_in = item.get("unit_price")
                        if not linea_id or qty_conf is None:
                            continue
                        try:
                            qty_dec = Decimal(str(qty_conf))
                        except Exception:
                            continue

                        c.execute("""
                            SELECT COALESCE(unit_price, 0)
                              FROM expedientes.linea
                             WHERE id = %s::uuid AND expediente_id = %s::uuid
                               AND is_active = TRUE LIMIT 1
                        """, [linea_id, str(exp.id)])
                        r = c.fetchone()
                        if not r:
                            continue
                        unit_db = Decimal(str(r[0] or 0))
                        unit_final = unit_db
                        if unit_price_in is not None:
                            try:
                                u = Decimal(str(unit_price_in))
                                if u > 0:
                                    unit_final = u
                            except Exception:
                                pass

                        c.execute("""
                            UPDATE expedientes.linea
                               SET qty             = %s,
                                   unit_price      = %s,
                                   total_price     = ROUND(%s * %s, 2),
                                   sap             = %s,
                                   production_date = COALESCE(%s, production_date),
                                   estado          = CASE WHEN %s > 0
                                                          THEN 'SAP_CONFIRMADO'
                                                          ELSE 'CANCELADA' END
                             WHERE id = %s::uuid
                        """, [
                            float(qty_dec),
                            float(unit_final),
                            float(unit_final), float(qty_dec),
                            sap_id,
                            fabricacion_dt,
                            float(qty_dec), linea_id,
                        ])

                    if fabricacion_dt:
                        c.execute("""
                            UPDATE expedientes.expediente
                               SET fecha_produccion_estimada = %s,
                                   last_event_at             = now()
                             WHERE id = %s::uuid
                        """, [fabricacion_dt, str(exp.id)])
                    c.execute("""
                        UPDATE expedientes.expediente
                           SET sap           = COALESCE(NULLIF(sap, ''), %s),
                               numero_sap    = COALESCE(NULLIF(numero_sap, ''), %s),
                               last_event_at = now()
                         WHERE id = %s::uuid
                    """, [sap_id, sap_id, str(exp.id)])
        except Exception as e:
            log.exception("upsert_sap atomic tx fallo: %s", e)
            return Response({"detail": "transaction_failed", "error": str(e)[:200]}, status=500)

        exp.refresh_from_db()
        return Response({
            "ok":           True,
            "expediente":   ExpedienteSerializer(exp).data,
            "artifact_id":  str(artifact_id),
            "sap_id":       sap_id,
            "command":      "C5-upsert",
            "storage_url":  new_storage_url,
        }, status=200)

    # ── Sprint 2026-08-07 · Coherence check (Ola 1 F5) ───────────────
    @action(detail=True, methods=["post"], url_path="coherence-check")
    def coherence_check(self, request, pk=None):
        """Audita coherencia del expediente sin modificarlo."""
        try:
            exp = Expediente.objects.get(pk=pk, is_active=True)
        except Expediente.DoesNotExist:
            return Response({"detail": "Expediente no existe"}, status=404)

        # Scope check idéntico a retrieve.
        scoped = filter_by_user_clients(
            Expediente.objects.filter(pk=exp.id, is_active=True),
            request.user,
            client_field="client_id",
            extra_fields=("operating_company_id",),
        )
        if not scoped.exists():
            return Response({"detail": "Expediente no existe"}, status=404)

        from .validators import check_expediente_coherence
        result = check_expediente_coherence(exp)
        return Response({
            "expediente_id": str(exp.id),
            "codigo": exp.codigo,
            **result,
        })


# ════════════════════════════════════════════════════════════
# Línea (se expone para edición en bloque)
# ════════════════════════════════════════════════════════════
class LineaViewSet(viewsets.ViewSet):
    required_module = "expedientes"

    def list(self, request):
        qs = Linea.objects.filter(is_active=True)
        # Sprint 2026-05-22 · scope multi-tenant via expediente.
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None:
            qs = qs.filter(expediente_id__in=exp_ids) if exp_ids else qs.none()
        for p, f in (("oc", "oc_id"), ("expediente", "expediente_id"),
                     ("producto", "producto_id"), ("sap", "sap"),
                     ("estado", "estado")):
            v = request.query_params.get(p)
            if v:
                qs = qs.filter(**{f: v})
        return Response(LineaSerializer(qs.order_by("sku", "size"), many=True, context={"request": request}).data)

    def retrieve(self, request, pk=None):
        try:
            l = Linea.objects.get(pk=pk, is_active=True)
        except Linea.DoesNotExist:
            return Response({"detail": "Línea no existe"}, status=404)
        # Scope check via expediente padre.
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(l.expediente_id) not in exp_ids:
            return Response({"detail": "Línea no existe"}, status=404)
        return Response(LineaSerializer(l, context={"request": request}).data)

    def create(self, request):
        denied = _deny_client_mutation(request, action_label="linea.create")
        if denied is not None: return denied
        # Sprint 2026-06-11 (CEO) · FIX "Agregar producto no persiste":
        # `id` es PK UUID sin default y LineaSerializer (fields="__all__",
        # sin read_only_fields) lo EXIGÍA en el payload → todo POST sin id
        # moría con 400 {"id": ["Este campo es requerido."]} ANTES de
        # llegar al s.save(id=...). Lo generamos server-side; si el
        # cliente manda uno explícito, se respeta (compat).
        data = dict(request.data or {})
        if not data.get("id"):
            data["id"] = str(uuid.uuid4())
        s = LineaSerializer(data=data, context={"request": request})
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data, status=201)

    def update(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="linea.update")
        if denied is not None: return denied
        try:
            l = Linea.objects.get(pk=pk)
        except Linea.DoesNotExist:
            return Response({"detail": "Línea no existe"}, status=404)
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(l.expediente_id) not in exp_ids:
            return Response({"detail": "Línea no existe"}, status=404)
        s = LineaSerializer(l, data=request.data, partial=True, context={"request": request})
        s.is_valid(raise_exception=True)
        obj = s.save()

        # Sprint 2026-05-08 · Recalcular total_price si cambió qty o
        # cualquiera de los precios. Mantenemos `unit_price` (legacy)
        # alineado con el precio del operador del expediente: si el
        # admin cambió `unit_price_client` y el operador es CLIENTE,
        # también propagamos a unit_price para consistencia con vistas
        # legacy que leen unit_price.
        try:
            qty_v   = Decimal(str(obj.qty or 0))
            up_mwt  = Decimal(str(obj.unit_price_mwt or 0))
            up_cli  = Decimal(str(obj.unit_price_client or 0))
            up_leg  = Decimal(str(obj.unit_price or 0))
            # Detectar operador del expediente para propagar correctamente.
            op_id = None
            try:
                with connection.cursor() as c:
                    c.execute(
                        "SELECT operating_company_id FROM expedientes.expediente "
                        "WHERE id = %s::uuid LIMIT 1",
                        [str(obj.expediente_id)],
                    )
                    row = c.fetchone()
                    op_id = (row[0] if row else None)
            except (TypeError, ValueError):
                op_id = None
            is_mwt_op = (
                op_id is not None and
                str(op_id).lower() == MWT_OPERATING_CLIENT_ID.lower()
            )
            # Si el admin pasó unit_price_client en el payload, alinear
            # unit_price legacy con el lado del operador.
            new_legacy = up_mwt if is_mwt_op else up_cli
            new_total  = (qty_v * new_legacy).quantize(Decimal("0.01"))
            with connection.cursor() as c:
                c.execute("""
                    UPDATE expedientes.linea
                       SET unit_price  = %s,
                           total_price = %s,
                           updated_at  = NOW()
                     WHERE id = %s::uuid
                """, [str(new_legacy), str(new_total), str(obj.id)])
            obj.refresh_from_db()
            s = LineaSerializer(obj, context={"request": request})
        except (TypeError, ValueError, ArithmeticError) as recalc_err:
            log.warning("[linea.update] recalc total_price fallo: %s", recalc_err)

        return Response(s.data)
    partial_update = update

    def destroy(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="linea.destroy")
        if denied is not None: return denied
        try:
            l = Linea.objects.get(pk=pk)
        except Linea.DoesNotExist:
            return Response({"detail": "Línea no existe"}, status=404)
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(l.expediente_id) not in exp_ids:
            return Response({"detail": "Línea no existe"}, status=404)
        Linea.objects.filter(pk=pk).update(is_active=False)
        return Response(status=204)

    # ── Sprint 2026-05-17 · Bulk update de precios por SKU ──────────
    @action(detail=False, methods=["post"], url_path="bulk-update-prices")
    def bulk_update_prices(self, request):
        """Actualiza unit_price_mwt y/o unit_price_client en multiples
        lineas de una sola pasada. Recalcula total_price y mantiene el
        campo legacy `unit_price` alineado con el operador del expediente
        (mismo criterio que `update()` individual).

        Sirve dos casos de uso:
          1. Replicacion por SKU: el FE busca todas las lineas del mismo
             SKU dentro del scope (expediente / transferencia) y manda un
             unico POST con N updates.
          2. Edicion masiva desde el modal 'Alcance del costo': el usuario
             cambia un precio y el FE lo propaga a todas las lineas
             afectadas en una sola llamada.

        Payload (JSON):
          {
            "updates": [
              {"linea_id": "<uuid>",
               "unit_price_mwt":    50.0,    // opcional
               "unit_price_client": 65.0},   // opcional
              ...
            ]
          }

        Response:
          {
            "updated":  [<linea serializada>, ...],
            "errors":   [{"linea_id": "...", "error": "..."}],
            "skipped":  [{"linea_id": "...", "reason": "no_changes"}]
          }

        Role gating (R3): CEO-only via _deny_client_mutation. CLIENT_*
        recibe 403 antes de procesar nada.
        """
        denied = _deny_client_mutation(request, action_label="linea.bulk_update_prices")
        if denied is not None:
            return denied

        updates = request.data.get("updates") or []
        if not isinstance(updates, list) or not updates:
            return Response(
                {"detail": "Payload invalido: falta 'updates' como array no vacio."},
                status=400,
            )

        updated, errors, skipped = [], [], []

        # Cache de operating_company_id por expediente_id (evita N queries
        # cuando muchas lineas comparten expediente — caso comun en el
        # flujo de replicacion por SKU dentro del mismo expediente).
        op_cache: dict[str, str | None] = {}

        def _get_op(exp_id):
            key = str(exp_id) if exp_id else ""
            if key in op_cache:
                return op_cache[key]
            try:
                with connection.cursor() as c:
                    c.execute(
                        "SELECT operating_company_id FROM expedientes.expediente "
                        "WHERE id = %s::uuid LIMIT 1",
                        [key],
                    )
                    row = c.fetchone()
                    op_cache[key] = (row[0] if row else None)
            except (TypeError, ValueError):
                op_cache[key] = None
            return op_cache[key]

        from django.db import transaction as _tx
        with _tx.atomic():
            for upd in updates:
                lid = upd.get("linea_id") or upd.get("id")
                if not lid:
                    errors.append({"linea_id": None, "error": "linea_id requerido"})
                    continue
                up_mwt = upd.get("unit_price_mwt", None)
                up_cli = upd.get("unit_price_client", None)
                if up_mwt is None and up_cli is None:
                    skipped.append({"linea_id": lid, "reason": "no_changes"})
                    continue
                try:
                    l = Linea.objects.get(pk=lid)
                except Linea.DoesNotExist:
                    errors.append({"linea_id": lid, "error": "linea no existe"})
                    continue
                try:
                    if up_mwt is not None:
                        l.unit_price_mwt = Decimal(str(up_mwt))
                    if up_cli is not None:
                        l.unit_price_client = Decimal(str(up_cli))
                    # Recalcular legacy unit_price alineado con operador.
                    op_id = _get_op(l.expediente_id)
                    is_mwt_op = (
                        op_id is not None and
                        str(op_id).lower() == MWT_OPERATING_CLIENT_ID.lower()
                    )
                    qty_v   = Decimal(str(l.qty or 0))
                    new_leg = (Decimal(str(l.unit_price_mwt or 0))
                               if is_mwt_op
                               else Decimal(str(l.unit_price_client or 0)))
                    new_tot = (qty_v * new_leg).quantize(Decimal("0.01"))
                    l.unit_price  = new_leg
                    l.total_price = new_tot
                    l.save(update_fields=[
                        "unit_price_mwt", "unit_price_client",
                        "unit_price", "total_price", "updated_at",
                    ])
                    updated.append(LineaSerializer(l, context={"request": request}).data)
                except (TypeError, ValueError, ArithmeticError) as exc:
                    errors.append({"linea_id": lid, "error": str(exc)})
                    log.warning("[bulk_update_prices] linea=%s err=%s", lid, exc)

        return Response({
            "updated": updated,
            "errors":  errors,
            "skipped": skipped,
            "summary": {
                "requested": len(updates),
                "updated":   len(updated),
                "errors":    len(errors),
                "skipped":   len(skipped),
            },
        })


# ════════════════════════════════════════════════════════════
# Documento
# ════════════════════════════════════════════════════════════
def _file_from_storage_key(request):
    """Archivo desde un `storage_key` de MinIO (subida por enlace firmado).

    Los endpoints de match/SAP esperaban multipart; con esto el agente puede
    subir el binario con `POST /api/storage/upload-url/` + PUT y luego mandar
    `storage_key` en el JSON, sin que el servidor MCP vea el archivo local.
    """
    key = (request.data.get("storage_key") or request.data.get("storage_url") or "").strip()
    if not key:
        return None
    try:
        from apps.storage.services import uploaded_file_from_key
        return uploaded_file_from_key(key)
    except Exception as exc:  # noqa: BLE001 - nunca romper el endpoint
        log.warning("_file_from_storage_key(%s) falló: %s", key, exc)
        return None


def _documento_create_from_storage_key(request, storage_key: str):
    """Crea un Documento que apunta a un objeto YA subido a MinIO.

    Flujo de subida por enlace firmado (MCP remoto / agentes), sin que el
    servidor vea el archivo del usuario:
      1) POST /api/storage/upload-url/   → {upload_url, key}
      2) PUT  <upload_url>               → sube los bytes a MinIO
      3) POST /api/documentos/           → {expediente_id, kind, codigo, storage_key}

    Reglas: el key debe vivir bajo `documento/` (no se puede "colgar" un objeto
    arbitrario del bucket), el objeto debe existir, y el usuario debe poder
    acceder a ese key.
    """
    from apps.storage.views import _user_can_access_key
    from apps.storage.services import stat_object

    key = storage_key
    if "download/?key=" in key:
        key = key.split("download/?key=")[-1].split("&")[0]
    key = key.strip()

    if not key.startswith("documento/"):
        return Response({
            "detail": "storage_key inválido: debe empezar con 'documento/' "
                      "(generá el key con POST /api/storage/upload-url/)."
        }, status=400)

    if not _user_can_access_key(request.user, key):
        return Response({"detail": "No autorizado para ese storage_key"}, status=403)

    meta = stat_object(key)
    if not meta.get("exists"):
        return Response({
            "detail": "El archivo no está en storage: subí primero el binario al "
                      "upload_url que devuelve /api/storage/upload-url/ y reintentá.",
            "storage_key": key,
            "storage": {k: v for k, v in meta.items() if k != "exists"},
        }, status=409)

    kind = (request.data.get("kind") or "OTRO").strip().upper()
    codigo = (request.data.get("codigo") or "").strip() or key.rsplit("/", 1)[-1]
    oc_id = request.data.get("oc_id") or None
    exp_id = request.data.get("expediente_id") or None

    audience = (request.data.get("audience") or "CLIENT").strip().upper()
    if audience not in ("CLIENT", "MWT_INTERNAL", "ADMIN_ONLY"):
        audience = "CLIENT"
    if _is_client_viewer(request):
        audience = "CLIENT"
    elif audience == "ADMIN_ONLY" and not _is_admin_viewer(request):
        audience = "MWT_INTERNAL"

    fname = (request.data.get("filename") or "").strip() or key.rsplit("/", 1)[-1]
    file_ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else None
    file_size = int(meta.get("size") or 0)
    doc_uuid = uuid.uuid4()

    try:
        with connection.cursor() as c:
            c.execute("""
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
            """, [
                str(doc_uuid),
                oc_id if oc_id else None,
                exp_id if exp_id else None,
                kind, audience, codigo,
                file_ext, file_size, key,
                (getattr(request.user, "email", None)
                 or getattr(request.user, "username", None)
                 or "system"),
            ])
    except Exception as exc:  # noqa: BLE001
        log.exception("documento.create(storage_key) falló: %s", exc)
        return Response({"detail": "No se pudo registrar el documento",
                         "error": str(exc)[:200]}, status=400)

    d = Documento.objects.get(pk=doc_uuid)
    log.info("[documento.create] registrado desde storage_key: %s (%s, %s bytes)",
             key, kind, file_size)
    return Response(DocumentoSerializer(d).data, status=201)


class DocumentoViewSet(viewsets.ViewSet):
    required_module = "expedientes"
    # Sprint 2026-05-01: accept multipart para subir el archivo en el create.
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def list(self, request):
        qs = Documento.objects.filter(is_active=True).order_by("-fecha", "-created_at")
        # Sprint 2026-05-22 · scope multi-tenant via expediente_id.
        # Aditivo al gating de audience que ya existe debajo.
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None:
            qs = qs.filter(expediente_id__in=exp_ids) if exp_ids else qs.none()
        for p, f in (("oc", "oc_id"), ("expediente", "expediente_id"), ("kind", "kind")):
            v = request.query_params.get(p)
            if v:
                qs = qs.filter(**{f: v})
        # Sprint 2026-05-06 · audiencia (3 niveles).
        #   · CLIENT_*               → solo audience='CLIENT'.
        #   · MWT staff (no Admin)   → 'CLIENT' + 'MWT_INTERNAL', NO ADMIN_ONLY.
        #   · Admin/CEO/superuser    → todos. Param ?audience= permite filtrar.
        if _is_client_viewer(request):
            qs = qs.filter(audience="CLIENT")
        elif not _is_admin_viewer(request):
            qs = qs.exclude(audience="ADMIN_ONLY")
        else:
            audience = request.query_params.get("audience")
            if audience:
                qs = qs.filter(audience=audience)
        return Response(DocumentoSerializer(qs, many=True).data)

    def retrieve(self, request, pk=None):
        try:
            d = Documento.objects.get(pk=pk, is_active=True)
        except Documento.DoesNotExist:
            return Response({"detail": "Documento no existe"}, status=404)
        # Scope check via expediente padre.
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(d.expediente_id) not in exp_ids:
            return Response({"detail": "Documento no existe"}, status=404)
        # Sprint 2026-05-06 · audiencia.
        #   CLIENT_*  no puede acceder a MWT_INTERNAL ni ADMIN_ONLY.
        #   MWT staff no puede acceder a ADMIN_ONLY.
        doc_aud = getattr(d, "audience", "CLIENT")
        if _is_client_viewer(request) and doc_aud != "CLIENT":
            return Response({"detail": "Documento no existe"}, status=404)
        if doc_aud == "ADMIN_ONLY" and not _is_admin_viewer(request):
            return Response({"detail": "Documento no existe"}, status=404)
        return Response(DocumentoSerializer(d).data)

    def destroy(self, request, pk=None):
        """DELETE /api/documentos/{id}/ — baja lógica del documento.

        Sprint 2026-12-02 · La tool MCP `documento_eliminar` y la guía de
        operación decían "bórralo y re-súbelo", pero el ViewSet no definía
        `destroy`: DRF respondía 405 y los registros rotos (storage_url a un
        objeto que ya no existe) quedaban ahí para siempre.

        Es BAJA LÓGICA (`is_active = false`): no toca el binario en MinIO ni
        pierde la fila, así que se puede auditar o revertir.
        """
        denied = _deny_client_mutation(request, action_label="documento.delete")
        if denied is not None:
            return denied

        try:
            d = Documento.objects.get(pk=pk, is_active=True)
        except (Documento.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Documento no existe"}, status=404)

        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(d.expediente_id) not in exp_ids:
            return Response({"detail": "Documento no existe"}, status=404)
        doc_aud = getattr(d, "audience", "CLIENT")
        if _is_client_viewer(request) and doc_aud != "CLIENT":
            return Response({"detail": "Documento no existe"}, status=404)
        if doc_aud == "ADMIN_ONLY" and not _is_admin_viewer(request):
            return Response({"detail": "Documento no existe"}, status=404)

        with connection.cursor() as c:
            c.execute(
                "UPDATE expedientes.documento SET is_active = FALSE, updated_at = now() WHERE id = %s",
                [str(d.id)],
            )
        log.info(
            "[documento.destroy] baja logica id=%s kind=%s audience=%s codigo=%s por=%s",
            d.id, d.kind, doc_aud, d.codigo,
            getattr(request.user, "email", "?") or getattr(request.user, "username", "?"),
        )
        return Response(status=204)

    def create(self, request):
        denied = _deny_client_mutation(request, action_label="documento.create")
        if denied is not None:
            return denied

        documento_file = request.FILES.get("file") or request.FILES.get("documento_file")

        # Ola 5 · 2026-11-03 · subida por enlace firmado (MCP / agentes).
        # El agente pide `POST /api/storage/upload-url/`, hace el PUT del
        # binario a MinIO y acá registra el documento con el `key` resultante
        # (no requiere que el servidor MCP vea el archivo local).
        storage_key_in = (request.data.get("storage_key")
                          or request.data.get("storage_url") or "").strip()
        if not documento_file and storage_key_in:
            return _documento_create_from_storage_key(request, storage_key_in)

        if documento_file:
            kind   = (request.data.get("kind") or "OTRO").strip().upper()
            codigo = (request.data.get("codigo") or "").strip() or documento_file.name
            oc_id  = request.data.get("oc_id") or None
            exp_id = request.data.get("expediente_id") or None
            # Sprint 2026-05-06 · audiencia (3 niveles: CLIENT, MWT_INTERNAL, ADMIN_ONLY).
            audience = (request.data.get("audience") or "CLIENT").strip().upper()
            if audience not in ("CLIENT", "MWT_INTERNAL", "ADMIN_ONLY"):
                audience = "CLIENT"
            if _is_client_viewer(request):
                # CLIENT_* nunca puede crear documentos MWT_INTERNAL ni ADMIN_ONLY.
                audience = "CLIENT"
            elif audience == "ADMIN_ONLY" and not _is_admin_viewer(request):
                # Solo Admin/CEO puede marcar un documento como ADMIN_ONLY.
                audience = "MWT_INTERNAL"
            try:
                doc_uuid   = uuid.uuid4()
                fname      = documento_file.name or f"documento_{doc_uuid}.bin"
                file_size  = documento_file.size or 0
                file_ext   = fname.rsplit(".", 1)[-1].lower() if "." in fname else None
                content_type = (documento_file.content_type or "application/octet-stream")

                # Sprint 2026-05-01: subida REAL a MinIO via put_object_stream.
                # Patron de keys analogo a productos:
                #   documento/<uuid>/<filename>
                # Anclamos por uuid del documento (evita colisiones de nombre).
                from apps.storage.services import put_object_stream, generate_signed_url
                safe_name = fname.replace("/", "_").replace("\\", "_")
                key = f"documento/{doc_uuid}/{safe_name}"

                # Anti-mojibake (2026-12-02). Los HTML/TXT generados fuera del
                # navegador (agentes, scripts, MCP) pueden llegar con el texto
                # UTF-8 double-encoded: "EmisiÃ³n" en vez de "Emisión". Así se
                # guardaron 70+ facturas el 2026-11-09. Antes de subir se
                # revierte un nivel de double-encoding; un archivo sano no se
                # toca (ni un byte).
                try:
                    from apps.storage import mojibake as _mojibake

                    if (file_ext in _mojibake.TEXT_EXTS
                            and 0 < file_size <= 8 * 1024 * 1024):
                        documento_file.seek(0)
                        _raw = documento_file.read()
                        _fixed, _seqs = _mojibake.repair_bytes(_raw)
                        if _seqs:
                            from django.core.files.base import ContentFile

                            documento_file = ContentFile(_fixed, name=fname)
                            file_size = len(_fixed)
                            log.warning(
                                "[documento.create] mojibake reparado en %s "
                                "(%s secuencias, %s -> %s bytes, key=%s)",
                                fname, _seqs, len(_raw), len(_fixed), key,
                            )
                        else:
                            documento_file.seek(0)
                except Exception as _enc_e:  # noqa: BLE001 - nunca romper el upload
                    log.warning("[documento.create] saneo de encoding omitido: %s", _enc_e)
                    try:
                        documento_file.seek(0)
                    except Exception:  # noqa: BLE001
                        pass
                # documento_file es UploadedFile -> compatible con file_stream.
                # Si es ImageField/InMemoryUpload, .file es el stream interno;
                # con put_object_stream con length=size todo eso es manejado.
                documento_file.seek(0)
                up = put_object_stream(
                    key=key,
                    file_stream=documento_file,
                    content_type=content_type,
                    length=file_size or -1,
                )
                if not up.get("ok"):
                    log.error("documento.create: put_object_stream fallo: %s",
                              up.get("error"))
                    return Response({
                        "detail": "minio_upload_failed",
                        "error":  up.get("error") or "unknown",
                    }, status=502)

                # Persistimos el `key` directo en storage_url. El frontend
                # arma la URL de descarga con /api/storage/download/?key=<key>
                # (mismo patron que productos).
                storage_url = key

                # Ola 7 · reutilizar registro OC vacío con oc_id.
                # Si subimos un documento kind=OC y ya existe un registro OC
                # vacío (0 bytes, sin binario) con el MISMO código y con `oc_id`
                # (el que la UI enlaza a la OC), rellenamos ESE registro con el
                # binario recién subido en vez de crear un OC nuevo suelto.
                # Evita el duplicado "OC pendiente + OC nuevo" de la Fase 3.
                if kind == "OC":
                    try:
                        _cod_norm = (codigo or "").strip().upper()
                        if _cod_norm.startswith("PO "):
                            _cod_norm = _cod_norm[3:].strip()
                        with connection.cursor() as _cc:
                            _cc.execute(
                                """
                                SELECT id FROM expedientes.documento
                                 WHERE kind = 'OC' AND is_active = TRUE
                                   AND file_size_bytes = 0
                                   AND (storage_url IS NULL OR storage_url = '')
                                   AND oc_id IS NOT NULL
                                   AND upper(regexp_replace(codigo, '^PO[ ]*', '')) = %s
                                 ORDER BY created_at DESC, id
                                 LIMIT 1
                                """,
                                [_cod_norm],
                            )
                            _row = _cc.fetchone()
                            if _row:
                                _cc.execute(
                                    """
                                    UPDATE expedientes.documento
                                       SET storage_url=%s, file_ext=%s, file_size_bytes=%s,
                                           audience=%s, updated_at=now()
                                     WHERE id=%s
                                    """,
                                    [storage_url, file_ext, file_size, audience, str(_row[0])],
                                )
                                _d = Documento.objects.get(pk=_row[0])
                                log.info("[documento.create] OC reutilizada (anexado binario a oc_id): %s", codigo)
                                return Response(DocumentoSerializer(_d).data, status=201)
                    except Exception as _oc_e:
                        log.warning("[documento.create] reutilizar OC fallo (sigue insercion): %s", _oc_e)

                # Paperless ingest opcional (best-effort, no bloquea)
                paperless_doc_id = None
                try:
                    from apps.storage.services import paperless_ingest
                    documento_file.seek(0)
                    pap_bytes = documento_file.read()
                    p = paperless_ingest(
                        file_bytes=pap_bytes,
                        filename=fname,
                        title=f"{kind} - {codigo}",
                        document_type=kind,
                        tags=["documento", kind],
                    )
                    paperless_doc_id = p.get("task_id")
                except Exception as e:
                    log.warning("paperless_ingest (documento.create) fallo: %s", e)

                with connection.cursor() as c:
                    c.execute("""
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
                    """, [
                        str(doc_uuid),
                        oc_id  if oc_id  else None,
                        exp_id if exp_id else None,
                        kind, audience, codigo,
                        file_ext, file_size, storage_url,
                        (getattr(request.user, "email", None)
                         or getattr(request.user, "username", None)
                         or "system"),
                    ])
                d = Documento.objects.get(pk=doc_uuid)

                # Sprint 2026-05-07 · Auto-generar Proforma HTML cuando el
                # documento subido es kind='PROFORMA' y hay expediente
                # asociado. La Proforma HTML se persiste como segundo
                # documento (audience='CLIENT') con código secuencial
                # PF-YYYY-NNNN. Best-effort: si falla, no bloquea el
                # upload original — solo log warning.
                # Sprint 2026-05-08 · DOCUMENTO DINÁMICO.
                # Cuando se sube PROFORMA, creamos UN registro Documento
                # con storage_url='dynamic://proforma?codigo=PF-xxxx'.
                # NO subimos archivo a MinIO. El render se hace al vuelo
                # cada vez que el usuario abre el HTML, vía endpoint
                # GET /api/expedientes/{id}/proforma-html/?codigo=...
                # Cuando se sube OC, NO regeneramos el doc PROFORMA — el
                # endpoint dinámico ya leerá la nueva PO ref de la BD.
                if kind == "PROFORMA" and exp_id:
                    try:
                        # Validar que el render funcionará sin lanzar
                        # excepción (best-effort). Si hay líneas, cliente,
                        # etc. está OK. No usamos el HTML — solo verificamos.
                        from .proforma_renderer import render_proforma_html
                        codigo_pf = (codigo or "").strip() or None
                        # Ola 7 · defecto 9: si ya existe la PROFORMA REAL
                        # (binario) para este expediente+codigo, NO creamos el
                        # `.html` dinámico de 0 bytes (gemelo). El PDF es la
                        # fuente de verdad.
                        with connection.cursor() as _cc:
                            _cc.execute(
                                """
                                SELECT 1 FROM expedientes.documento
                                 WHERE expediente_id = %s::uuid
                                   AND kind = 'PROFORMA'
                                   AND codigo = %s
                                   AND is_active = TRUE
                                   AND file_ext <> 'html'
                                   AND file_size_bytes > 0
                                 LIMIT 1
                                """,
                                [exp_id, codigo_pf or ""],
                            )
                            if _cc.fetchone():
                                log.info("[documento.create] PROFORMA PDF real ya existe → "
                                         "omite auto-HTML dinámico (defecto 9)")
                                return Response(DocumentoSerializer(d).data, status=201)
                        _html_str, meta = render_proforma_html(
                            expediente_id=exp_id,
                            request_user=request.user,
                            codigo_override=codigo_pf,
                        )
                        if meta:
                            doc_codigo_pf = meta.get("codigo") or codigo_pf or "PF"
                            # storage_url = marker dinámico (se interpreta
                            # en signed_url para redirigir al endpoint de
                            # render on-demand, sin tocar MinIO).
                            dyn_url = f"dynamic://proforma?codigo={doc_codigo_pf}"
                            with connection.cursor() as c2:
                                c2.execute("""
                                    SELECT id FROM expedientes.documento
                                     WHERE expediente_id = %s::uuid
                                       AND kind = 'PROFORMA'
                                       AND file_ext = 'html'
                                       AND is_active = TRUE
                                     LIMIT 1
                                """, [exp_id])
                                existing = c2.fetchone()
                                if existing:
                                    # Existe — actualizamos solo el codigo
                                    # (lo nuevo es lo que el user tipeó).
                                    c2.execute("""
                                        UPDATE expedientes.documento
                                           SET storage_url = %s,
                                               codigo = %s,
                                               audience = 'CLIENT',
                                               file_size_bytes = 0,
                                               updated_at = now()
                                         WHERE id = %s
                                    """, [dyn_url, doc_codigo_pf, str(existing[0])])
                                    log.info("[documento.create] auto-Proforma HTML (dinámico) actualizada: %s",
                                             doc_codigo_pf)
                                else:
                                    new_uuid = uuid.uuid4()
                                    c2.execute("""
                                        INSERT INTO expedientes.documento (
                                            id, oc_id, expediente_id,
                                            kind, audience, codigo,
                                            file_ext, file_size_bytes, storage_url,
                                            author, fecha,
                                            is_active, created_at, updated_at
                                        ) VALUES (
                                            %s, %s, %s,
                                            'PROFORMA', 'CLIENT', %s,
                                            'html', 0, %s,
                                            %s, CURRENT_DATE,
                                            TRUE, now(), now()
                                        )
                                    """, [
                                        str(new_uuid),
                                        oc_id if oc_id else None,
                                        exp_id,
                                        doc_codigo_pf, dyn_url,
                                        (getattr(request.user, "email", None)
                                         or getattr(request.user, "username", None)
                                         or "system"),
                                    ])
                                    log.info("[documento.create] auto-Proforma HTML (dinámico) creada: %s",
                                             doc_codigo_pf)
                    except Exception as auto_err:
                        log.warning("[documento.create] auto-Proforma HTML fallo (ignorado): %s",
                                    auto_err)

                return Response(DocumentoSerializer(d).data, status=201)
            except Exception as e:
                log.exception("documento.create multipart fallo: %s", e)
                return Response({"detail": "upload_failed", "error": str(e)[:200]},
                                status=500)

        # Sprint 2026-05-06 · audiencia. Si CLIENT_* manda 'MWT_INTERNAL'
        # se ignora silenciosamente (HARD SHIELD). Default 'CLIENT'.
        body = dict(request.data) if hasattr(request.data, "items") else {}
        try:
            body = {k: request.data.get(k) for k in request.data.keys()}
        except Exception:
            body = dict(request.data)
        aud = (body.get("audience") or "CLIENT")
        try:
            aud = str(aud).strip().upper()
        except (TypeError, ValueError):
            aud = "CLIENT"
        if aud not in ("CLIENT", "MWT_INTERNAL"):
            aud = "CLIENT"
        if _is_client_viewer(request):
            aud = "CLIENT"
        body["audience"] = aud
        s = DocumentoSerializer(data=body)
        s.is_valid(raise_exception=True)
        s.save(id=uuid.uuid4())
        return Response(s.data, status=201)

    def update(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="documento.update")
        if denied is not None: return denied
        try:
            d = Documento.objects.get(pk=pk)
        except Documento.DoesNotExist:
            return Response({"detail": "Documento no existe"}, status=404)
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(d.expediente_id) not in exp_ids:
            return Response({"detail": "Documento no existe"}, status=404)
        s = DocumentoSerializer(d, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        s.save()
        return Response(s.data)
    partial_update = update

    def destroy(self, request, pk=None):
        denied = _deny_client_mutation(request, action_label="documento.destroy")
        if denied is not None: return denied
        try:
            instance = Documento.objects.get(pk=pk)
        except Documento.DoesNotExist:
            return Response(status=204)
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(instance.expediente_id) not in exp_ids:
            return Response({"detail": "Documento no existe"}, status=404)
        # Capturar TODAS las keys ANTES del save/delete
        keys = [
            instance.storage_url,
        ]
        keys = [k for k in keys if k]

        with transaction.atomic():
            Documento.objects.filter(pk=pk).update(is_active=False)
            # ON COMMIT: solo si la transacción de BD se confirma, borramos
            # el objeto del bucket. Evita huérfanos en caso de rollback.
            for k in keys:
                transaction.on_commit(lambda key=k: _storage_delete(key))

        return Response(status=204)

    # ── Presigned URL (GET) para ver/descargar el documento ──
    @action(detail=True, methods=["get"])
    def signed_url(self, request, pk=None):
        """Devuelve una URL firmada (TTL 15min por defecto) para el objeto
        asociado al documento.

        BUG FIX 2026-05-02 (AG-03): antes leía `bucket_key` (atributo
        inexistente en el modelo Documento) y caía a un fallback
        `expedientes/{exp_id}/{id}` que NUNCA es donde se guarda en
        realidad. Resultado: NoSuchKey en MinIO al pedir signed URL.

        El upload (create()) persiste la key real como
        `documento/<doc_uuid>/<safe_filename>` y la guarda en
        `Documento.storage_url`. Eso es lo único que tiene que leer
        este endpoint. Mantenemos el fallback legacy sólo para docs
        muy antiguos que pudieran existir sin storage_url poblado.
        """
        try:
            d = Documento.objects.get(pk=pk, is_active=True)
        except Documento.DoesNotExist:
            return Response({"detail": "Documento no existe"}, status=404)

        # Sprint 2026-12-02 · mismo gate que `retrieve`. Antes esta acción
        # devolvía 200 + el `key` del objeto para documentos que el usuario no
        # podía ver (p. ej. una factura MWT_INTERNAL pedida por un client_b2b),
        # mientras `retrieve` respondía 404: filtraba existencia y ubicación.
        exp_ids = scoped_expediente_ids(request.user)
        if exp_ids is not None and str(d.expediente_id) not in exp_ids:
            return Response({"detail": "Documento no existe"}, status=404)
        doc_aud = getattr(d, "audience", "CLIENT")
        if _is_client_viewer(request) and doc_aud != "CLIENT":
            return Response({"detail": "Documento no existe"}, status=404)
        if doc_aud == "ADMIN_ONLY" and not _is_admin_viewer(request):
            return Response({"detail": "Documento no existe"}, status=404)

        # Sprint 2026-05-08 · DOCUMENTO DINÁMICO. Si el storage_url tiene
        # marcador `dynamic://...`, devolvemos la URL del endpoint que
        # renderiza on-demand (no toca MinIO).
        storage_url_raw = getattr(d, "storage_url", "") or ""
        if storage_url_raw.startswith("dynamic://proforma"):
            # Parseo simple del codigo del marker.
            from urllib.parse import urlparse, parse_qs
            try:
                parsed = urlparse(storage_url_raw)
                qs = parse_qs(parsed.query)
                codigo_param = (qs.get("codigo") or [d.codigo or ""])[0]
            except Exception:
                codigo_param = d.codigo or ""
            from urllib.parse import urlencode
            qs_str = urlencode({"codigo": codigo_param}) if codigo_param else ""
            dyn_path = f"/api/expedientes/{d.expediente_id}/proforma-html/"
            if qs_str:
                dyn_path += f"?{qs_str}"
            return Response({
                "url": dyn_path,
                "available": True,
                "dynamic": True,
                "documento_id": str(d.id),
                "expediente_id": str(d.expediente_id) if d.expediente_id else None,
            })

        # Sprint 2026-06-19 (AG-03) · FIX NoSuchKey en visor de documentos.
        # Causa: el wizard guardaba una URL PUT firmada (o NULL) en storage_url
        # y NUNCA subía el binario; el viejo fallback `expedientes/{exp}/{id}`
        # apuntaba a un objeto inexistente → MinIO devolvía NoSuchKey.
        #
        # Ahora:
        #   1) Normalizamos storage_url → object key real (soporta key directa
        #      y URLs firmadas legacy del matchmaker/wizard).
        #   2) Servimos SIEMPRE por el proxy HTTPS same-origin
        #      `/api/storage/download/?key=` — sin mixed-content (la consola es
        #      HTTPS y MinIO escucha en HTTP), sin exponer IP ni credenciales.
        #      El endpoint download es AllowAny: la key (UUID) actúa de secreto.
        #   3) Si no hay key utilizable (doc legacy sin archivo efectivo)
        #      devolvemos `available:false` con motivo claro en vez de un
        #      fallback que 404ea de forma confusa.
        bucket = getattr(settings, "MINIO_BUCKET", "mwt-one")
        key = _normalize_storage_key(
            storage_url_raw or getattr(d, "bucket_key", None),
            bucket=bucket,
        )
        if not key:
            return Response({
                "url":           None,
                "available":     False,
                "error":         "documento_sin_archivo",
                "documento_id":  str(d.id),
                "expediente_id": str(d.expediente_id) if d.expediente_id else None,
            }, status=200)

        from urllib.parse import quote  # noqa: PLC0415
        proxy_url = f"/api/storage/download/?key={quote(key, safe='')}"
        return Response({
            "url":           proxy_url,
            "available":     True,
            "proxy":         True,
            "key":           key,  # útil para debugging
            "documento_id":  str(d.id),
            "expediente_id": str(d.expediente_id) if d.expediente_id else None,
        })


# ════════════════════════════════════════════════════════════
# PIPELINE ViewSets (schema "pipeline")
# ════════════════════════════════════════════════════════════
class TransicionCatViewSet(viewsets.ViewSet):
    """Catálogo cerrado de transiciones válidas del motor de fases."""
    required_module = "expedientes"

    def list(self, request):
        qs = TransicionCat.objects.filter(is_active=True)
        for p, f in (("fase_from", "fase_from"), ("fase_to", "fase_to")):
            v = request.query_params.get(p)
            if v:
                qs = qs.filter(**{f: v})
        is_rb = request.query_params.get("is_rollback")
        if is_rb in ("true", "false"):
            qs = qs.filter(is_rollback=(is_rb == "true"))
        return Response(TransicionCatSerializer(qs, many=True).data)

    def retrieve(self, request, pk=None):
        try:
            t = TransicionCat.objects.get(pk=pk, is_active=True)
        except TransicionCat.DoesNotExist:
            return Response({"detail": "Transición no existe"}, status=404)
        return Response(TransicionCatSerializer(t).data)


class EventLogViewSet(viewsets.ViewSet):
    """Audit trail inmutable del pipeline (pipeline.event_log).
    Solo GET — INSERTs se hacen desde las actions de negocio."""
    required_module = "expedientes"

    def list(self, request):
        qs = EventLog.objects.filter(is_active=True)
        mapping = {
            "aggregate_type": "aggregate_type",
            "aggregate_id":   "aggregate_id",
            "event_type":     "event_type",
            "action_source":  "action_source",
            "correlation_id": "correlation_id",
            "emitted_by":     "emitted_by_id",
            "phase_from":     "phase_from",
            "phase_to":       "phase_to",
        }
        for p, f in mapping.items():
            v = request.query_params.get(p)
            if v:
                qs = qs.filter(**{f: v})
        limit = int(request.query_params.get("limit") or 200)
        return Response(EventLogSerializer(qs.order_by("-created_at")[:limit], many=True).data)

    def retrieve(self, request, pk=None):
        try:
            e = EventLog.objects.get(pk=pk, is_active=True)
        except EventLog.DoesNotExist:
            return Response({"detail": "Event no existe"}, status=404)
        return Response(EventLogSerializer(e).data)

    @action(detail=False, methods=["get"])
    def kpis(self, request):
        """KPIs de pipeline.event_log — útil para el Dashboard widget."""
        out = {"total": 0, "last_24h": 0, "last_7d": 0, "by_aggregate": {}}
        with connection.cursor() as c:
            try:
                c.execute("""
                    SELECT
                      COUNT(*),
                      COUNT(*) FILTER (WHERE created_at > now() - interval '24 hours'),
                      COUNT(*) FILTER (WHERE created_at > now() - interval '7 days')
                    FROM pipeline.event_log
                    WHERE is_active = TRUE
                """)
                r = c.fetchone()
                out.update({
                    "total":    r[0],
                    "last_24h": r[1],
                    "last_7d":  r[2],
                })
                c.execute("""
                    SELECT aggregate_type, COUNT(*)
                      FROM pipeline.event_log
                     WHERE is_active = TRUE
                       AND created_at > now() - interval '7 days'
                     GROUP BY 1
                     ORDER BY 2 DESC
                """)
                out["by_aggregate"] = {row[0]: row[1] for row in c.fetchall()}
            except Exception:
                pass
        return Response(out)


class OcrParsingLogViewSet(viewsets.ViewSet):
    """Log de corridas de OCR (Paperless+Tika). GET-only desde la app.
    Los INSERTs los hace el worker de OCR."""
    required_module = "expedientes"

    def list(self, request):
        qs = OcrParsingLog.objects.filter(is_active=True)
        for p, f in (("expediente", "expediente_id"),
                     ("artifact",   "artifact_id"),
                     ("status",     "status"),
                     ("tipo",       "artifact_tipo")):
            v = request.query_params.get(p)
            if v:
                qs = qs.filter(**{f: v})
        nhr = request.query_params.get("needs_human_review")
        if nhr in ("true", "false"):
            qs = qs.filter(needs_human_review=(nhr == "true"))
        limit = int(request.query_params.get("limit") or 100)
        return Response(OcrParsingLogSerializer(qs.order_by("-created_at")[:limit], many=True).data)

    def retrieve(self, request, pk=None):
        try:
            r = OcrParsingLog.objects.get(pk=pk, is_active=True)
        except OcrParsingLog.DoesNotExist:
            return Response({"detail": "OCR log no existe"}, status=404)
        return Response(OcrParsingLogSerializer(r).data)
