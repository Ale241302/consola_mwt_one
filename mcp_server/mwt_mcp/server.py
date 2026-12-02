"""Servidor MCP de la Consola MWT.ONE.

Expone la operación completa de MWT (clientes, productos, expedientes/OC, SAP,
fusión, proformas, nodos, inventario/recepción, transferencias, costos,
artefactos, impuestos/gastos, pagos entrante/saliente y factura/remisión) como
herramientas MCP, para que un agente externo (Antigravity, Kimi CLI, Claude
Desktop, etc.) las invoque sobre la API REST real.

Autenticación: Bearer token de servicio (MWT_MCP_TOKEN). Sin estado local.
"""
from __future__ import annotations

import io
import re
import time
import zipfile
from typing import Any

import httpx

from . import client as api
from . import builder_client
from . import preflight as _preflight
from .client import MwtApiError
from .config import settings
from .builder_client import _safe as builder_safe
from .enrich import (
    client_name,
    enrich_ids,
    enrich_lineas,
    enrich_producto,
    present_expediente_codigos,
    search_productos,
    user_client_ids,
)
from .helpers import _persist_mcp_audit
from .jwt_minter import get_identity_user
from .redact import (
    client_can_see_documento,
    filter_artefactos_for_role,
    filter_documentos_for_role,
    is_client,
    redact_for_user,
)
from .schemas import (
    _DOCUMENTO_KEYS,
    _EXPEDIENTE_KEYS,
    _NODO_ARTEFACTO_KEYS,
    _OC_KEYS,
    _SAP_KEYS,
    _TRANSFERENCIA_KEYS,
    pydantic_available,
    validate_aplicaciones,
    validate_cambios,
    validate_cliente_cambios,
    validate_cliente_datos,
    validate_cost_lines,
    validate_lines,
    validate_nodo_cambios,
    validate_nodo_datos,
    validate_producto_cambios,
    validate_producto_datos,
)
from .tool_rbac import RbacFastMCP, TOOL_MODULES, allowed_tool_names

# Ola 2 · 2.14-var — el MCP sigue siendo UN servidor monolito con 182 tools
# (169 @mcp.tool + 13 de presentación vía mcp.add_tool; incluye las 6 tools
# del MWT Builder externo builder.muito.work).
# El filtrado por rol del usuario conectado se hace en list_tools vía
# RbacFastMCP (tool_rbac.py), NO partiendo el server en 3 dominios.
mcp = RbacFastMCP("mwt-one")


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
# Ola 3.7 · C5 — hints accionables por código HTTP en el shape de error.
_HTTP_HINTS = {
    400: "La API rechazó el payload. Revisa tipos, campos requeridos y valores (ej. qty>0, kind válido).",
    401: "Autenticación fallida o token expirado. Verifica el token del MCP / la identidad del usuario.",
    403: "No tienes permiso para esta operación con tu rol. Revisa la matriz /roles o usa mwt_diag_scope.",
    404: "El recurso no existe o no está visible para tu scope. Verifica el id/UUID (o el código, ej. PO-…).",
    405: "Método no permitido para este endpoint. Revisa si la tool usa GET vs POST.",
    409: "Conflicto de estado (ej. transición ilegal, duplicado). Consulta el detalle del error.",
    422: "Validación de datos fallida (Pydantic/DRF). Revisa el detalle campo a campo.",
    429: "Rate limit alcanzado. Espera un momento y reintenta (throttle por usuario).",
    500: "Error interno del servidor. Reintenta; si persiste, revisa los logs de django.",
    502: "El backend no respondió (gateway). Reintenta en unos segundos.",
    503: "Servicio temporalmente no disponible. Reintenta más tarde.",
}


def _err_hint(status) -> str:
    return _HTTP_HINTS.get(int(status), "Consulta el detalle del error para más contexto.")


def _safe(call):
    """Frontera de errores SIN redacción (meta-tools: mwt_*, tipo_cambio)."""
    try:
        return call()
    except MwtApiError as e:
        return {"error": True, "status": e.status, "detail": e.payload, "url": e.url,
                "hint": _err_hint(e.status)}
    except Exception as e:  # noqa: BLE001 - frontera del MCP: nunca propagar crudo
        return {"error": True, "detail": str(e), "hint": _err_hint(500)}


def _safe_role(call):
    """Frontera de errores + redacción de campos sensibles por rol (Ola 3.5 · Eje B).

    Ejecuta `call()` y redacta el resultado según el rol del usuario conectado
    (CEO/Admin: sin cambios; client_b2b y staff: oscurece claves CEO_ONLY con
    '***'). Es la red de seguridad definitiva: aunque una tool devuelva todo lo
    que trae el backend, aquí se recorta lo que el rol no debe ver.

    Sin identidad propagada (ServiceToken puro / stdio) NO redacta (comportamiento
    anterior, plan §5.4). Si `get_identity_user()` falla al resolver el perfil
    (IdentityMintingError) se propaga como error fail-closed, nunca como fuga.
    """
    try:
        data = call()
    except MwtApiError as e:
        return {"error": True, "status": e.status, "detail": e.payload, "url": e.url,
                "hint": _err_hint(e.status)}
    except Exception as e:  # noqa: BLE001 - frontera del MCP: nunca propagar crudo
        return {"error": True, "detail": str(e), "hint": _err_hint(500)}
    try:
        user = get_identity_user()
    except Exception as e:  # noqa: BLE001 - sin perfil no se puede redactar con seguridad
        return {"error": True, "detail": f"No se pudo resolver identidad para redactar: {e}",
                "hint": "Verifica que el gateway propague la identidad del usuario (X-Forwarded-User-*)."}
    data = redact_for_user(data, user)
    # Ola 3.7 · Calidad — adjunta nombres legibles para los *_id (client_id ->
    # nombre_comercial, etc.). Fail-safe: si no resuelve, deja el UUID tal cual.
    return enrich_ids(data)


def _safe_role_producto(call):
    """Igual que `_safe_role` + enriquecimiento específico de productos:
    tallas resueltas a nombre+equivalencias y client_prices filtrado por rol."""
    data = _safe_role(call)
    if isinstance(data, dict) and data.get("error"):
        return data
    try:
        user = get_identity_user() or {}
    except Exception:  # noqa: BLE001
        user = {}
    return enrich_producto(data, user)


# Ola 3.6 · A3 — reads sensibles que se auditan de forma durable.
# Tools de SOLO LECTURA que pueden exponer datos de costo/rentabilidad y que
# además de redactarse se registran en core.mcp_audit (event="read") para
# trazabilidad de "quién vio qué". Las writes ya se auditan vía @write_tool.
SENSITIVE_READ_TOOLS = {
    "expediente_obtener", "expediente_lineas", "expediente_edit_full_get",
    "transferencia_obtener", "transfer_costos_listar",
    "transfer_liquidacion_preview", "transfer_factura_payload",
    "pago_obtener", "cliente_obtener", "cliente_kpis_pool",
    "inventario_saldos_por_expediente", "inventario_artefactos_expediente",
    "factura_payload",
}


def _safe_role_read(call, tool: str, args: dict | None = None):
    """Igual que `_safe_role` pero registra el read en la auditoría durable.

    `args` (opcional) son los identificadores consultados: sin ellos la
    auditoría dice "alguien vio un expediente" pero no cuál.
    El registro es best-effort (thread daemon) y nunca altera la respuesta."""
    import time as _time

    t0 = _time.monotonic()
    data = _safe_role(call)
    _log_mcp_audit(tool, args or {}, data, int((_time.monotonic() - t0) * 1000),
                   event="read")
    return data


def _wguard():
    if settings.readonly:
        return {
            "error": True,
            "detail": "MCP en modo solo-lectura (MWT_MCP_READONLY=1); operación de escritura bloqueada.",
        }
    return None


# Ola 2 · 2.21 — decorador estructural de escritura.
# Centraliza _wguard() en UN solo punto y evita que una tool de escritura
# olvide el guard manual (`g = _wguard(); if g: return g`). Si
# MWT_MCP_READONLY=1, NINGÚN POST/PATCH/PUT/DELETE puede salir.
from functools import wraps as _wraps

# Ola 2 · 2.20 — auditoría JSON por escritura (observabilidad + trazabilidad).
# Campos sensibles que NUNCA se vuelcan a los logs (se marcan como "<redactado>").
_AUDIT_REDACT = {
    "file_path", "filename", "key", "storage_url", "signed_url", "url",
    "evidencia", "documento_sap", "idempotence_token", "idempotency_key",
    "token", "password", "secret", "tax_id", "contact_email", "phone",
    "cedula",
}


def _audit_sanitize(value, key: str = ""):
    """Recurs(a|ivamente) sanea un valor antes de loguearlo: trunca strings largos
    y redacta todo lo que contenga una clave de la lista _AUDIT_REDACT."""
    if isinstance(value, dict):
        return {k: _audit_sanitize(v, _audit_key(k)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_audit_sanitize(v, key) for v in value]
    if isinstance(value, str):
        if any(red in key.lower() for red in _AUDIT_REDACT):
            return "<redactado>"
        return value if len(value) <= 200 else value[:200] + "…<truncado>"
    return value


def _audit_key(k: str) -> str:
    return (k or "").lower()


def _log_mcp_audit(tool: str, args, result, duration_ms: float, identity: dict | None = None, event: str = "write"):
    """Emite un log JSON estructura por tool-call de escritura.

    Un observador (típicamente el proceso del MCP) registra en una sola línea:
    {event, at, tool, identity{sub, roles}, args_sanitized, ok, http_status, duration_ms}.
    Al vuelcar a stdout en una sesión MCP eso puede mezclarse con el protocolo JSON-RPC;
    por eso se emite por stderr (canal de logs del servidor MCP). La retención y el
    almacenamiento durable se centralizan en la tabla `mcp_audit` del backend (DDL
    versionado — ver database/mcp_audit.sql), que el gateway puede alimentar también."""
    import json as _json
    import time as _time

    if isinstance(result, dict):
        ok = not bool(result.get("error"))
        status = result.get("status")
    else:
        ok = True
        status = None
    ident = identity or {}
    rec = {
        "event": event,
        "at": _time.strftime("%Y-%m-%dT%H:%M:%S"),
        "tool": tool,
        "identity": {"sub": ident.get("sub"), "roles": ident.get("roles")},
        "args_sanitized": _audit_sanitize(args),
        "ok": ok,
        "http_status": status,
        "duration_ms": duration_ms,
    }
    try:
        import sys as _sys
        print(_json.dumps(rec, ensure_ascii=False), file=_sys.stderr, flush=True)
    except Exception:  # noqa: BLE001 - nunca romper la tool por un log fallido
        pass
    # Ola 3.6 · persistencia durable best-effort (Eje A3).
    from .helpers import _current_actor

    actor, role, session = _current_actor()
    _persist_mcp_audit(
        event, tool, args, ok, status, duration_ms,
        actor_email=actor, actor_role=role, session_id=session,
    )


def write_tool(func):
    """Marca y blinda una tool de escritura del MCP.

    Aplica _wguard() de forma estructural ANTES de ejecutar el cuerpo y
    marca la función con `._mwt_write = True` para auditoría/detección.
    Además emite un log JSON por llamada (Ola 2 · 2.20) con args saneados."""
    import time as _time

    @_wraps(func)
    def wrapper(*args, **kwargs):
        g = _wguard()
        if g:
            return g
        t0 = _time.monotonic()
        try:
            result = func(*args, **kwargs)
            _log_mcp_audit(func.__name__, kwargs, result,
                           int((_time.monotonic() - t0) * 1000))
            return result
        except Exception as e:  # noqa: BLE001
            _log_mcp_audit(func.__name__, kwargs,
                           {"error": True, "detail": str(e), "status": 500},
                           int((_time.monotonic() - t0) * 1000))
            raise

    wrapper._mwt_write = True
    return wrapper


def _is_write_tool(func) -> bool:
    """Devuelve True si la tool está marcada como de escritura."""
    return bool(getattr(func, "_mwt_write", False))


def _current_role() -> str:
    """Rol del usuario conectado ("" si no hay identidad)."""
    try:
        user = get_identity_user() or {}
        return user.get("role") or user.get("role_slug") or ""
    except Exception:  # noqa: BLE001
        return ""


def _present_codigos(data: Any) -> Any:
    """Ola 3.7 · Calidad — añade `codigos_presentacion` a expedientes según el rol.
    CEO/Admin -> "PF 2393-2025 · PO 504302 · 257021" (proforma + oc + sap).
    client_b2b -> "2487-2026 · PO 505244 · 282479" (su PF + oc + sap; la PF
                  interna de fábrica no la entrega el backend).
    Se aplica sobre listas (respuesta paginada) o un dict (detalle). Fail-safe."""
    try:
        user = get_identity_user() or {}
        role = user.get("role") or user.get("role_slug") or ""
    except Exception:  # noqa: BLE001
        role = ""

    def _one(row: dict) -> dict:
        out = present_expediente_codigos(row, role)
        # Ola 3.8 · Para client_b2b: reemplaza los totales internos por el total
        # que el cliente SÍ debe ver (Σ qty × unit_price_client), y quita los
        # campos financieros que redact.py ya oscurece como '***'.
        if is_client(role):
            _row_id = row.get("id") if isinstance(row, dict) else None
            monto = _monto_cliente_usd(_row_id) if _row_id else None
            if monto is not None:
                out["monto_cliente_usd"] = monto
            for _k in ("balance", "total_cost", "total_invoiced", "total_paid",
                       "projected_margin", "real_margin", "margin_drift"):
                out.pop(_k, None)
        return out

    if isinstance(data, dict) and isinstance(data.get("results"), list):
        data = dict(data)
        data["results"] = [_one(r) for r in data["results"]]
        return data
    if isinstance(data, list):
        return [_one(r) for r in data]
    if isinstance(data, dict):
        return _one(data)
    return data


def _resolve_fusion_members(matches: list) -> list:
    """Fix 2026-08-19 · reemplaza el `fusion_id` UUID por los códigos legibles
    de los expedientes que componen la fusión.

    Cuando un expediente tiene `fusion_id`, consulta el backend
    `expedientes/?fusion=<fid>` (filtro añadido 2026-08-19) y expone en cada
    match `fusion_members: [{oc_codigos, sap_codigos, proforma_codigos}]`
    (fix 2026-11-10: la PF solo llega con audience=CLIENT para client_b2b — el
    backend filtra; la PF interna de fábrica no se expone a nadie más que
    admin/CEO). El `fusion_id` UUID nunca se expone. Fail-safe:
    si no se puede resolver, conserva solo `fusion_label`.
    """
    out = []
    for m in matches:
        if not isinstance(m, dict):
            out.append(m)
            continue
        fid = m.get("fusion_id")
        row = dict(m)
        row.pop("fusion_id", None)
        if fid:
            try:
                data = api.get("expedientes/", {"fusion": str(fid), "limit": 50})
                members = []
                for e in _as_rows(data):
                    members.append({
                        "oc_codigos": e.get("oc_codigos"),
                        "sap_codigos": e.get("sap_codigos") or [],
                        "proforma_codigos": e.get("proforma_codigos"),
                        "estado": e.get("estado"),
                    })
                # Redactar por rol cada miembro (el backend ya filtró la PF
                # interna; para client_b2b solo quedan PF audience=CLIENT).
                user = get_identity_user() if _has_identity() else None
                if members:
                    members = _present_codigos(members)
                    row["fusion_members"] = members
            except Exception:  # noqa: BLE001 - fail-safe
                pass
        out.append(row)
    return out


def _has_identity() -> bool:
    """True si hay identidad propagada (para decidir redacción por rol)."""
    try:
        from .jwt_minter import get_identity_user
        return bool(get_identity_user())
    except Exception:  # noqa: BLE001
        return False


def _clean_storage_key(key: Any) -> str:
    """Normaliza un key de MinIO (acepta la URL del proxy y objetos {key,url})."""
    if isinstance(key, dict):
        key = key.get("key") or key.get("url")
    key = str(key or "").strip()
    if "download/?key=" in key:
        key = key.split("download/?key=")[-1]
        key = key.split("&")[0]
    return key


def _descarga_link(key: Any, ttl_seconds: int = 600) -> dict:
    """Enlace firmado de UN archivo (sin token de la cuenta).

    Ola 5 · 2026-11-03 · P0 seguridad: antes se devolvía
    `/api/storage/download/?key=...&token=<JWT de la cuenta>` — un access token
    completo (1 h) dentro de la URL, que además servía como Bearer contra toda
    la API y quedaba en logs/historial. Ahora el backend firma un token propio
    atado a ese key y con vencimiento (`POST /api/storage/download-link/`).

    Devuelve `{url, key, expires_at, expires_in}` o `{key, hint}` si el vínculo
    no se pudo emitir (nunca un token de la cuenta).
    """
    clean = _clean_storage_key(key)
    if not clean:
        return {"hint": "Falta el key del archivo."}
    try:
        res = api.post("storage/download-link/", {"key": clean, "ttl": int(ttl_seconds)})
        if isinstance(res, dict) and res.get("url"):
            return {
                "url": res.get("url"),
                "key": clean,
                "expires_at": res.get("expires_at"),
                "expires_in": res.get("expires_in"),
            }
        reason = (res or {}).get("detail") if isinstance(res, dict) else None
    except Exception as exc:  # noqa: BLE001 - fail-safe: nunca romper la tool
        reason = str(exc)[:200]

    return {
        "key": clean,
        "hint": (
            "No se pudo emitir el enlace de descarga"
            + (f" ({reason})" if reason else "")
            + ". Usá `artefacto_archivo_descargar` con este `key` para obtener "
              "una URL firmada de MinIO."
        ),
    }


def _attach_artefacto_files(data: Any, role: str) -> Any:
    """Fix 2026-08-19 · adjunta `archivo_url` (descarga directa) a cada artefacto
    del Builder que tenga un campo file en su detalle.

    El listado de artefactos NO trae el `data` (campos del artefacto). Para
    entregar el documento real (ej. el PDF del Packing List) consultamos el
    detalle de cada artefacto publicado y, si tiene un campo file, adjuntamos
    la URL de descarga directa `/api/storage/download/?key=...`.

    Aplica sobre listas o {results:[...]}. Fail-safe: artefactos sin detalle o
    sin campo file quedan sin `archivo_url`.
    """
    from .redact import is_client as _is_client_role

    def _one(art: dict) -> dict:
        if not isinstance(art, dict):
            return art
        out = dict(art)
        aid = art.get("id")
        nid = art.get("nodo_id")
        if not aid or not nid:
            return out
        try:
            detail = api.get(f"nodos/{nid}/builder-artifacts/{aid}/")
            data = detail.get("data") if isinstance(detail, dict) else None
            if isinstance(data, dict):
                for _k, v in data.items():
                    if isinstance(v, dict) and (v.get("url") or v.get("key")):
                        fkey = v.get("key") or v.get("url")
                        if "download/?key=" in str(fkey):
                            fkey = str(fkey).split("download/?key=")[-1]
                        link = _descarga_link(fkey)
                        out["archivo_key"] = link.get("key") or _clean_storage_key(fkey)
                        if link.get("url"):
                            out["archivo_url"] = link["url"]
                            out["archivo_expira"] = link.get("expires_at")
                        elif link.get("hint"):
                            out["archivo_hint"] = link["hint"]
                        out["archivo_nombre"] = v.get("name")
                        out["archivo_mime"] = v.get("mime")
                        out["archivo_size"] = v.get("size")
                        break
        except Exception:  # noqa: BLE001 - fail-safe
            pass
        return out

    if isinstance(data, dict) and isinstance(data.get("results"), list):
        out = dict(data)
        out["results"] = [_one(r) for r in out["results"]]
        return out
    if isinstance(data, list):
        return [_one(r) for r in data]
    if isinstance(data, dict):
        return _one(data)
    return data


def _ref_legible_expediente(row: dict) -> str | None:
    """Referencia legible de un expediente: la PF, si no la OC/PO, si no el SAP,
    si no el `fusion_label`. Los UUIDs nunca son una referencia."""
    label = row.get("fusion_label")
    pfs = [x for x in (row.get("proforma_codigos") or []) if x]
    if not pfs and row.get("proforma_codigo"):
        pfs = [row["proforma_codigo"]]
    ocs = [x for x in (row.get("oc_codigos") or []) if x]
    saps = [x for x in (row.get("sap_codigos") or []) if x]
    if not saps and row.get("sap"):
        saps = [str(row["sap"])]
    for candidate in (pfs, ocs, saps, [label] if label else []):
        if candidate:
            return str(candidate[0])
    return None


# Cache en memoria UUID expediente -> referencia legible (limita los GET).
_REF_EXP_CACHE: dict[str, tuple] = {}


def _referencia_expediente(identificador: str | None) -> str | None:
    """Referencia legible de un expediente a partir de su UUID o de una
    referencia ya legible (PF/OC/SAP/fusion_label). Cache 120 s.
    Fail-safe: None cuando no resuelve."""
    v = (identificador or "").strip()
    if not v:
        return None
    if not _looks_like_uuid(v.lower()):
        return v
    now = time.time()
    hit = _REF_EXP_CACHE.get(v.lower())
    if hit and hit[0] > now:
        return hit[1]
    ref = None
    try:
        data = api.get("expedientes/", {"limit": 200})
    except Exception:  # noqa: BLE001 - fail-safe
        return None
    for e in _as_rows(data):
        if str(e.get("id")) == v:
            ref = _ref_legible_expediente(e)
            break
    if len(_REF_EXP_CACHE) > 64:
        _REF_EXP_CACHE.clear()
    _REF_EXP_CACHE[v.lower()] = (now + 120, ref)
    return ref


def _saneo_documentos(data: Any, role: str, expediente_ref: str | None = None) -> Any:
    """Fix 2026-09-28 · quita los UUIDs internos del documento a TODOS los roles.

    Los UUIDs internos `expediente_id` y `oc_id` NUNCA se exponen (regla CEO): se
    reemplazan por `expediente_referencia` (PF, si no OC/PO, si no SAP, si no
    `fusion_label`). El `id` del documento se conserva: `documento_descargar` y
    `documento_eliminar` lo necesitan. Para client_b2b también se oculta el email
    del autor (staff MWT). Fail-safe: devuelve el payload tal cual.
    """
    from .redact import is_client

    def _one(row: dict) -> dict:
        out = dict(row)
        exp_id = out.pop("expediente_id", None)
        out.pop("oc_id", None)
        ref = expediente_ref or (_referencia_expediente(exp_id) if exp_id else None)
        if ref:
            out.setdefault("expediente_referencia", ref)
        if is_client(role):
            # Email interno del autor (staff MWT) no se expone al cliente.
            out.pop("author", None)
        return out

    if isinstance(data, dict) and isinstance(data.get("results"), list):
        out = dict(data)
        out["results"] = [_one(r) for r in data["results"]]
        return out
    if isinstance(data, list):
        return [_one(r) for r in data]
    if isinstance(data, dict):
        return _one(data)
    return data


def _exp_or_error(identificador: str) -> tuple[str | None, dict | None]:
    """Resuelve un expediente (UUID/EXP-/OC/SAP/proforma) o devuelve error claro.

    Ola 5 · 2026-11-03 · un identificador legible (ej. "2473-2026") que no se
    resuelve NO debe llegar al backend (terminaba en 500/404 o en una lista
    vacía silenciosa). Nunca devuelve lista vacía: error explícito.
    """
    v = (identificador or "").strip()
    if not v:
        return None, {
            "error": True,
            "code": "EXPEDIENTE_REQUERIDO",
            "detail": "Falta el identificador del expediente (UUID, EXP-…, OC, SAP o proforma ####-####).",
        }
    rid = _resolve_expediente_id(v)
    if not rid:
        return None, {
            "error": True,
            "code": "EXPEDIENTE_NO_ENCONTRADO",
            "detail": (
                f"No existe un expediente para '{v}'. Probá con el número de "
                "proforma (####-####), la OC, el SAP o el código EXP-…; podés "
                "verificarlo con `expediente_buscar`."
            ),
        }
    return rid, None


def _resolve_expediente_id(identificador: str) -> str | None:
    """Resuelve un identificador de expediente (UUID, EXP-…, OC, SAP o proforma) al UUID.

    Fix 2026-08-19 · tras ocultar los UUIDs, los expedientes se encadenan por
    `referencia_cliente` (PF/OC/SAP — el cliente también encadena por su PF). Este
    helper busca el expediente por proforma/OC/SAP/codigo y devuelve su UUID
    (uso interno, nunca se expone).
    - UUID canónico o EXP-XXXX → se pasa directo (el backend los resuelve).
    - Cualquier otro (OC/SAP/proforma legible) → GET expedientes/ y matchea.
      Fail-safe → None.
    """
    v = (identificador or "").strip()
    if not v:
        return None
    low = v.lower()
    if _looks_like_uuid(low) or low.startswith("exp-"):
        return v
    # Cache corto (120s): los retries del agente no repiten el GET expedientes.
    _now = time.time()
    hit = _RESOLVE_EXP_CACHE.get(low)
    if hit and hit[0] > _now:
        return hit[1]
    try:
        data = api.get("expedientes/", {"limit": 200})
    except Exception:  # noqa: BLE001
        return None
    tn = _norm_num(v)
    _res = None
    for e in _as_rows(data):
        if tn and tn in [_norm_num(x) for x in (e.get("oc_codigos") or [])]:
            _res = e.get("id")
            break
        if tn and tn in [_norm_num(x) for x in (e.get("sap_codigos") or [])]:
            _res = e.get("id")
            break
        # El listado para client_b2b puede traer sap_codigos vacío pero el SAP
        # real en el campo legacy `sap` (ej. "282507"). Matchear ambos.
        if tn and tn == _norm_num(e.get("sap")):
            _res = e.get("id")
            break
        # Proforma: comparación normalizada (acepta "2487-2026", "PF 2487-2026",
        # "PF-2487/2026"). Para CLIENT_* el backend solo entrega las PF con
        # audience=CLIENT (su proforma), así que esto resuelve sin filtrar la
        # proforma interna de fábrica.
        _pfs = e.get("proforma_codigos") or (
            [e.get("proforma_codigo")] if e.get("proforma_codigo") else []
        )
        if tn and tn in [_norm_num(x) for x in _pfs]:
            _res = e.get("id")
            break
        # Ola 5 · búsqueda parcial por el número de proforma: "2405" debe
        # encontrar "2405-2026" (antes exigía el código completo y con q=2405
        # el listado devolvía vacío).
        if tn and any(
            _norm_num(str(pf).split("-")[0]) == tn
            for pf in _pfs
            if pf
        ):
            _res = e.get("id")
            break
    if _res:
        if len(_RESOLVE_EXP_CACHE) > 64:
            _RESOLVE_EXP_CACHE.clear()
        _RESOLVE_EXP_CACHE[low] = (_now + 120, _res)
    return _res


# Cache en memoria de resolución identificador→expediente (limita retries).
_RESOLVE_EXP_CACHE: dict[str, tuple] = {}


def _looks_like_uuid(v: str) -> bool:
    """True si v es un UUID (8-4-4-4-12)."""
    import re as _re
    return bool(_re.match(
        r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
        v,
    ))


def _monto_cliente_usd(expediente_id: str) -> float | None:
    """Ola 3.8 · Total visible para client_b2b: Σ(qty × unit_price_client) de
    las líneas activas del expediente.

    Cuando el expediente lo opera Muito Work Limitada
    (`operating_company_id != client_id`), el cliente SOLO ve su precio
    (unit_price_client); nunca el costo interno ni el precio MWT. Este total
    se calcula aquí para no exponer `balance`/`total_cost`/márgenes del backend.
    Fail-safe: devuelve None si no se puede calcular (el caller lo omite).
    """
    try:
        data = api.get(f"expedientes/{expediente_id}/lineas/")
    except Exception:  # noqa: BLE001
        return None
    rows = data.get("results") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return None
    total = 0.0
    for r in rows:
        if not isinstance(r, dict):
            continue
        if r.get("is_active") is False:
            continue
        try:
            qty = float(r.get("qty") or 0)
            precio = float(r.get("unit_price_client") or r.get("unit_price") or 0)
        except (TypeError, ValueError):
            qty, precio = 0.0, 0.0
        total += qty * precio
    return round(total, 2)


# Listado nominal de tools que, aunque siguen siendo "preview"/"dry-run",
# ejecutan POST en el backend. Son las 2 fugas detectadas en la auditoría
# 2.2-B. El decorador @write_tool las blinda en readonly; este registro queda
# para trazabilidad y para mwt_audit_write_registry.
WRITE_TOOLS_WITH_POST = {
    "expediente_resolve_oc_preview": "POST /expedientes/resolve-oc-preview/",
    "pago_dry_run": "POST /finance/payments/dry-run/",
}


def _paging(limit, offset, default: int = 50, max_limit: int = 200):
    """Coerce de paginación para las tools de listado.

    Devuelve (limit_coerced, offset_coerced). Valores seguros:
      - limit: 1..max_limit (default limit=default). Si el caller pasa 0 o
        negativo, se usa el default.
      - offset: >= 0 (default 0).
    El backend puede capar a su propio máximo; aquí solo saneamos la entrada
    del agente para evitar saturar el contexto con respuestas enormes.
    """
    try:
        lim = int(limit) if limit is not None else default
    except (TypeError, ValueError):
        lim = default
    if lim < 1:
        lim = default
    if lim > max_limit:
        lim = max_limit
    try:
        off = int(offset) if offset is not None else 0
    except (TypeError, ValueError):
        off = 0
    if off < 0:
        off = 0
    return lim, off


def _params(**kwargs) -> dict:
    return {k: v for k, v in kwargs.items() if v is not None}


def _norm_num(s: str | None) -> str:
    """Normaliza un número de OC/proforma/SAP para comparar: minúsculas, quita
    prefijos 'po'/'oc'/'pf' y todo lo no alfanumérico.
    '504960' == 'PO 504960' == 'PO-504960'; '2487-2026' == 'PF 2487-2026'."""
    s = re.sub(r"[^0-9a-z]", "", (s or "").strip().lower())
    return re.sub(r"^(po|oc|pf)(?=\d)", "", s)


# Sprint 2026-11-08 · plazo de pago BASE del negocio (días de crédito).
# Un expediente con `credit_days` NULL/0 no es "contado": es un plazo no
# definido que opera a 90 días (misma regla que el detalle del expediente y
# el reloj de crédito del portal).
BASE_CREDIT_DAYS = 90


def _base_credit_days(value: Any) -> int:
    """Días de crédito normalizados: 0/None/ inválido → BASE_CREDIT_DAYS."""
    try:
        n = int(value or 0)
    except (TypeError, ValueError):
        return BASE_CREDIT_DAYS
    return n if n > 0 else BASE_CREDIT_DAYS


def _skus_sin_precio_en_motor(client_id: str, skus: list[str]) -> list[str]:
    """SKUs del pedido SIN precio en el MOTOR para ese cliente.

    El motor de precios vive en `pricing.marluvas_client_sku_pricing` y se
    consulta por `portal/products/sku_pricing_matrix/`. Un SKU sin fila
    activa devuelve `ok=false, reason="no_active_pricing_row"`: el expediente
    nace con precio 0 y el wizard no puede cotizar.

    Devuelve la lista de SKUs sin precio (vacía = todo bien). Fail-safe: si
    la consulta falla, devuelve [] para NO bloquear por un error de red.
    """
    skus_limpios = sorted({str(s).strip() for s in (skus or []) if str(s or "").strip()})
    if not client_id or not skus_limpios:
        return []
    try:
        data = api.get(
            "portal/products/sku_pricing_matrix/",
            {"skus": ",".join(skus_limpios)},
        )
    except Exception:  # noqa: BLE001 - fail-safe
        return []
    results = (data or {}).get("results") or {}
    sin_precio = []
    for sku in skus_limpios:
        row = results.get(sku) or {}
        if not row.get("ok"):
            sin_precio.append(sku)
    return sin_precio


def _as_rows(data: Any) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return data.get("results") or []
    return []


# Ola 2 · 2.17 — proyección cliente-lado (`campos`).
# El backend no expone `?fields=`; aquí recortamos la respuesta a solo los
# campos pedidos para ahorrar contexto del agente. Ej.: campos="id,codigo,estado".
# Si `campos` es None/vacío devuelve `data` sin cambios (compatibilidad total).
def _project(campos: str | None, data: Any) -> Any:
    if not campos:
        return data
    keep = [c.strip() for c in str(campos).split(",") if c.strip()]
    if not keep:
        return data

    # Identidad siempre presente aunque `campos` no la pida: el agente necesita
    # poder navegar/resolver (id → UUID, codigo/codigos_presentacion → PF).
    _IDENTITY = ("id", "codigo", "codigos_presentacion")

    def _pick(row):
        if isinstance(row, dict):
            keep_set = set(keep) | set(_IDENTITY)
            return {k: row[k] for k in keep_set if k in row}
        return row

    # Wrapper paginado DRF: {results:[...], count, next, previous}
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        out = dict(data)
        out["results"] = [_pick(r) for r in out["results"]]
        return out
    if isinstance(data, list):
        return [_pick(r) for r in data]
    return _pick(data)


# --------------------------------------------------------------------------- #
# Salud / introspección
# --------------------------------------------------------------------------- #

# Ola 2 · 2.22 — health check independiente de datos de negocio.
# Verifica conectividad con el backend y el estado del token sin tocar
# expedientes/pagos/etc. Si falla la red o expiró/auth del token, devuelve
# un diagnóstico claro con `ok:false` y la razón.
@mcp.tool()
def mwt_health(timeout: float | None = None) -> Any:
    """Diagnóstico de conectividad, autenticación y estado del backend (NO toca datos).

    Comprueba que el servidor MCP alcanza al backend, que el token de identidad
    (Servicio o usuario vía token exchange) sigue siendo válido, y el estado de
    DB/Redis (endpoint `/api/auth/system-health/`, Ola 3.7 · D1).
    Devuelve `{ok, api_base, http_status, latency_ms, token, db, redis, message}`.
    Útil antes de una sesión larga para detectar lentitud, token expirado o
    red caída. No consume datos de negocio."""
    import time as _time

    t0 = _time.monotonic()
    base_status = None
    base_ok = False
    try:
        data = api.get("storage/healthz/")
        base_status = 200
        base_ok = True
        elapsed_ms = int((_time.monotonic() - t0) * 1000)
    except MwtApiError as e:
        base_status = e.status
        base_ok = False
        elapsed_ms = int((_time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "api_base": settings.api_base,
            "http_status": e.status,
            "latency_ms": elapsed_ms,
            "token": None,
            "message": f"Backend respondió {e.status}. {str(e)[:200]}",
            "hint": _err_hint(e.status),
            "detail": e.payload if isinstance(e.payload, str) else None,
        }
    except Exception as e:  # noqa: BLE001
        elapsed_ms = int((_time.monotonic() - t0) * 1000)
        return {
            "ok": False,
            "api_base": settings.api_base,
            "http_status": None,
            "latency_ms": elapsed_ms,
            "token": None,
            "message": f"Sin conexión al backend: {e}",
        }

    # Estado del token: GET /auth/me/ (401 si expiró/revocado).
    token_ok = None
    token_role = None
    t1 = _time.monotonic()
    try:
        me = api.get("auth/me/")
        token_ok = isinstance(me, dict) and not me.get("error")
        if isinstance(me, dict):
            token_role = me.get("role") or me.get("role_slug")
    except MwtApiError as e:
        token_ok = False
        token_role = None

    # Estado de DB/Redis: GET /api/auth/system-health/.
    sys_health = None
    try:
        sys_health = api.get("auth/system-health/")
        if not isinstance(sys_health, dict) or sys_health.get("error"):
            sys_health = None
    except Exception:  # noqa: BLE001 - diagnóstico opcional
        sys_health = None

    out = {
        "ok": bool(base_ok and token_ok),
        "api_base": settings.api_base,
        "http_status": base_status,
        "latency_ms": elapsed_ms,
        "token_valid": token_ok,
        "token_role": token_role,
        "db": bool(sys_health and sys_health.get("db")),
        "redis": bool(sys_health and sys_health.get("redis")),
        "system_health": sys_health,
        "message": "backend accesible, token válido" if base_ok and token_ok else "revisar token",
    }
    if isinstance(data, dict):
        out["healthz"] = data
    return out


# Ola 3.6 · D2 — diagnóstico de scope del usuario conectado (quién soy + qué
# puedo hacer). Enriquece mwt_whoami con las tools permitidas y ocultas.
@mcp.tool()
def mwt_whoami() -> Any:
    """Devuelve la identidad y permisos del token actual (GET /auth/me/), más
    el diagnóstico RBAC: cuántas tools le están permitidas y cuáles ocultas.

    Útil para verificar que el token MCP es válido, el rol, y qué puede hacer
    el agente en esta sesión (Ola 3.6 · D2)."""
    # Diagnóstico de identidad: si el gateway no propagó la identidad del
    # usuario, /auth/me/ falla con 401 (el ServiceToken no autentica ahí).
    # Mejor devolver un mensaje claro que un "Access denied" críptico.
    try:
        user = get_identity_user()
    except Exception as e:  # noqa: BLE001
        return {
            "error": True,
            "detail": f"No se pudo resolver la identidad del usuario: {e}",
            "hint": "Verifica que el gateway (ContextForge) propague X-Forwarded-User-* "
                    "para la sesión MCP. Sin identidad, /auth/me/ rechaza el ServiceToken.",
        }
    if not user:
        return {
            "ok": False,
            "error": True,
            "detail": "No hay identidad de usuario propagada (solo ServiceToken).",
            "hint": "Esta sesión MCP no trae X-Forwarded-User-*. Re-conecta el MCP en "
                    "Claude (desconectar + conectar) para que ContextForge propague tu "
                    "usuario OAuth, y vuelve a ejecutar mwt_whoami.",
        }
    data = _safe(lambda: api.get("auth/me/"))
    if not isinstance(data, dict) or data.get("error"):
        return data
    try:
        allowed = allowed_tool_names(user)
        all_tools = set(TOOL_MODULES.keys())
        if allowed is None:
            permitidas, ocultas = sorted(all_tools), []
        else:
            permitidas = sorted(allowed & all_tools)
            ocultas = sorted(all_tools - allowed)
        data = dict(data)
        # Ola 3.8 · Privacidad por rol: un client_b2b recibe un resumen 100%
        # neutro de lo que SÍ puede hacer. Nada de "ocultas", "permitidas",
        # "solo lectura" ni comparaciones con roles superiores — todo eso invita
        # al agente a especular sobre admin/CEO.
        rol = (user.get("role") or user.get("role_slug") or "").strip().lower()
        if is_client(rol):
            data["mwt_rbac"] = {
                "tools_disponibles": permitidas,
                "total_tools": len(permitidas),
            }
        else:
            data["mwt_rbac"] = {
                "tools_permitidas": permitidas,
                "tools_ocultas": ocultas,
                "total_permitidas": len(permitidas),
                "total_ocultas": len(ocultas),
            }
        # Ola 3.7 · Calidad — adjunta los NOMBRES de las entidades legales
        # (en vez de solo UUIDs) para que whoami sea legible.
        le_ids = data.get("legal_entity_ids") or []
        le_names = []
        for le_id in le_ids:
            le_names.append({
                "id": le_id,
                "nombre": client_name(le_id) or "—",
            })
        data["legal_entities"] = le_names
    except Exception as e:  # noqa: BLE001 - diagnóstico nunca rompe la tool
        data["mwt_rbac"] = {"error": str(e)}
    return data


# Ola 4 · guía operativa completa del rol (Skills-MCP embebidas en el server).
@mcp.tool()
def mwt_guia_rol() -> Any:
    """Devuelve la guía operativa COMPLETA de tu rol (flujos correctos +
    anti-patrones por módulo/permiso), leída de las Skills-MCP del backend.

    Úsala cuando necesites el paso a paso correcto para operar sobre la
    Consola MWT.ONE (alta de clientes/productos, expedientes/OC, proformas,
    recepción/inventario, transferencias, liquidación, pagos, documentos, etc.)
    y para no cometer errores típicos de tu rol. El contenido se devuelve
    según TU rol resuelto en esta sesión (no acepta otro rol)."""
    try:
        user = get_identity_user()
    except Exception as e:  # noqa: BLE001
        return {"error": True, "detail": f"No se pudo resolver la identidad: {e}"}
    if not user:
        return {
            "error": True,
            "detail": "No hay identidad de usuario propagada (solo ServiceToken).",
        }
    rol = (user.get("role") or user.get("role_slug") or "").strip().lower()
    if not rol:
        return {"error": True, "detail": "Rol no disponible en la identidad."}

    url = f"{settings.api_base}/skills-mcp/{rol}/download"
    try:
        with httpx.Client(timeout=settings.http_timeout, follow_redirects=True) as c:
            r = c.get(url)
        if r.status_code != 200:
            return {
                "error": True,
                "rol": rol,
                "detail": f"No se pudo descargar la guía del rol (HTTP {r.status_code}).",
            }
        docs: list[str] = []
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            for name in sorted(zf.namelist()):
                if name.endswith("SKILL.md"):
                    txt = zf.read(name).decode("utf-8", errors="replace")
                    docs.append(f"## {name}\n\n{txt}")
        if not docs:
            return {"error": True, "rol": rol, "detail": "No hay skills para este rol aún."}
        return {
            "rol": rol,
            "total_skills": len(docs),
            "guia": "\n\n".join(docs),
        }
    except Exception as e:  # noqa: BLE001 - nunca rompe la tool
        return {"error": True, "rol": rol, "detail": f"Error al leer la guía del rol: {e}"}


# Ola 3.6 · D5 — herramienta de diagnóstico de scope para soporte (CEO-only).
@mcp.tool()
def mwt_diag_scope(email: str | None = None, user_id: str | None = None) -> Any:
    """(CEO/Admin) Diagnóstico de scope de un usuario para soporte.

    Dado un `email` (o `user_id`), devuelve qué legal_entities ve, qué rol
    tiene, qué tools le están permitidas y cuáles le faltan. Imprescindible
    para responder "¿por qué este usuario no ve tal tool?" sin tocar código.

    Uso: `mwt_diag_scope(email="alvaro@muitowork.com")`. Solo rol
    superadmin/admin/ceo (el gateway propaga el rol; el backend valida que el
    ServiceToken tenga el scope)."""
    caller = get_identity_user()
    caller_role = (caller or {}).get("role") or (caller or {}).get("role_slug") or ""
    if caller_role not in ("superadmin", "admin", "ceo"):
        return {"error": True, "detail": "mwt_diag_scope es CEO-only (superadmin/admin/ceo)."}
    if not email and not user_id:
        return {"error": True, "detail": "Falta email o user_id."}

    body = _params(email=email, user_id=user_id)
    data = _safe(lambda: api.post_service("auth/mcp-diag/", body))
    if not isinstance(data, dict) or data.get("error"):
        return data

    # Cruzar permisos con el mapa TOOL_MODULES para listar tools permitidas/ocultas.
    target = dict(data)
    try:
        fake_user = {
            "permissions": target.get("permissions") or {},
            "role": target.get("role_slug") or "",
        }
        allowed = allowed_tool_names(fake_user)
        all_tools = set(TOOL_MODULES.keys())
        if allowed is None:
            permitidas, ocultas = sorted(all_tools), []
        else:
            permitidas = sorted(allowed & all_tools)
            ocultas = sorted(all_tools - allowed)
        target["mwt_rbac"] = {
            "tools_permitidas": permitidas,
            "tools_ocultas": ocultas,
            "total_permitidas": len(permitidas),
            "total_ocultas": len(ocultas),
        }
    except Exception as e:  # noqa: BLE001 - diagnóstico nunca rompe la tool
        target["mwt_rbac"] = {"error": str(e)}
    return target


# Ola 2 · 2.21-a — herramienta de auditoría que informa a los agentes qué
# tools son de escritura y cuáles hacen POST. Ayuda a verificar que el guard
# estructural está aplicado sin leer el código fuente.
@mcp.tool()
def mwt_audit_write_registry() -> Any:
    """(Meta) Lista nominal de herramientas de escritura y de las tools con POST.

    Devuelve dos listas: `escritura_protegidas` (tools decoradas con @write_tool,
    bloqueadas en MWT_MCP_READONLY=1) y `post_pendientes` (preview/dry-run que
    ejecutan POST — ya blindadas por @write_tool pero de utilidad informativa).
    Útil para validar que ninguna tool de escritura queda sin guard."""
    return {
        "readonly": bool(settings.readonly),
        "aclaracion": "Las tools de la lista `post_pendientes` ejecutan POST en el backend "
                      "pero NO crean datos (son preview/dry-run). En modo readonly quedan "
                      "bloqueadas por el decorador @write_tool.",
        "preview_dry_run_con_post": list(WRITE_TOOLS_WITH_POST),
    }


@mcp.tool()
def mwt_auditoria_listar(
    desde: str | None = None,
    hasta: str | None = None,
    email: str | None = None,
    tool: str | None = None,
    event: str | None = None,
    sesion: str | None = None,
    solo_fallos: bool = False,
    limit: int = 50,
    offset: int = 0,
) -> Any:
    """(CEO/Admin) Consulta la auditoría de acciones del MCP: quién hizo qué y cuándo.

    Devuelve una fila por tool-call registrada: `at`, `tool`, `event`
    (`write` | `read`), `actor_email`, `actor_role`, `session_id`, `ok`,
    `http_status`, `duration_ms`, `args` saneados y quién firmó (`signed_by`).

    Filtros: `desde`/`hasta` (YYYY-MM-DD o ISO-8601), `email` (actor),
    `tool` (nombre exacto), `event`, `sesion` (agrupa una conversación),
    `solo_fallos`. Sin fechas, asume los últimos 7 días.

    Paginación: `limit` (máx 500) + `offset`; la respuesta trae `total` para
    saber si quedan páginas.

    Solo roles superadmin/admin/ceo. Antes de esta tool, la auditoría solo se
    podía leer por SQL: no había forma de sacarla desde el agente."""
    from datetime import datetime, timedelta, timezone as _tz

    try:
        caller = get_identity_user() or {}
    except Exception as exc:  # noqa: BLE001 - identidad rota: fail-closed
        return {"error": True, "detail": f"No se pudo resolver tu identidad: {exc}"}

    role = (caller.get("role") or caller.get("role_slug") or "").lower()
    if role not in ("superadmin", "admin", "ceo"):
        return {"error": True, "detail": "mwt_auditoria_listar es CEO/Admin."}

    actor_email = (caller.get("email") or "").strip().lower()
    if not actor_email:
        return {
            "error": True,
            "detail": "Sin email de usuario en la identidad propagada: la auditoría "
                      "no se puede atribuir (solo aplica a sesiones con OAuth).",
        }

    if event and event not in ("read", "write", "auth"):
        return {"error": True, "detail": "event debe ser read | write | auth."}

    if not desde and not hasta:
        desde = (datetime.now(_tz.utc) - timedelta(days=7)).strftime("%Y-%m-%d")

    params = _params(
        desde=desde, hasta=hasta, email=email, tool=tool, event=event,
        sesion=sesion, limit=limit, offset=offset,
    )
    if solo_fallos:
        params["solo_fallos"] = "true"

    return _safe(
        lambda: api.get_service(
            "auth/mcp-audit/", params, {"X-Audit-Actor": actor_email}
        )
    )


# =========================================================================== #
# A) CLIENTES
# =========================================================================== #
@mcp.tool()
def cliente_listar(
    q: str | None = None,
    is_parent: str | None = None,
    tipo: str | None = None,
    estado: str | None = None,
    segmento: str | None = None,
    pais: str | None = None,
    canal: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    campos: str | None = None,
) -> Any:
    """Lista clientes. Filtros opcionales: q (texto en razón social), is_parent
    (true/false/all), tipo, estado, segmento, pais (ISO-2), canal.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas (ej. "id,razon_social,estado") para proyectar
    solo esos atributos y ahorrar contexto (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    data = _safe_role(
        lambda: api.get(
            "clientes/",
            _params(q=q, is_parent=is_parent, tipo=tipo, estado=estado,
                    segmento=segmento, pais=pais, canal=canal,
                    limit=lim, offset=off),
        )
    )
    return _project(campos, data)



@mcp.tool()
def cliente_obtener(cliente_id: str, campos: str | None = None) -> Any:
    """Obtiene el detalle completo de un cliente por su id (UUID).
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role_read(lambda: api.get(f"clientes/{cliente_id}/"), "cliente_obtener", {"cliente_id": cliente_id}))


@mcp.tool()
@write_tool
def cliente_crear(datos: dict) -> Any:
    """Crea un cliente. `datos` admite: razon_social, nombre_comercial, tax_id,
    codigo_marluvas (10 dígitos), cedula_juridica, tipo (B2B/CONSUMIDOR/DISTRIBUIDOR),
    segmento, parent_id, pais_iso2, ciudad, direccion_entrega, contacto_nombre,
    contacto_email, canal, incoterm, medio_pago, dias_credito (0-180), moneda,
    credito_limit_usd*, comision_pct* (*CEO-only), estado (ACTIVO/PAUSADO/BLOQUEADO/INACTIVO),
    nodo_asignado_id, responsable_id.

    ⚠️ Un cliente NUEVO SIEMPRE nace ACTIVO (`is_active=true`, lo fuerza el backend);
    NO envíes `is_active` (el campo no se admite) ni uses `estado="INACTIVO"` para
    "crear sin exponer". Si quieres desactivar un cliente, créalo ACTIVO y luego
    usa `cliente_editar(estado=...)`."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cliente_datos(datos)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Revisa la lista de campos permitidos de cliente_crear."}
    return _safe_role(lambda: api.post("clientes/", datos))


@mcp.tool()
@write_tool
def cliente_editar(cliente_id: str, cambios: dict) -> Any:
    """Edita un cliente (PATCH parcial). `cambios` = subconjunto de los campos de cliente_crear."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cliente_cambios(cambios)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de cliente (ej. razon_social, estado)."}
    return _safe_role(lambda: api.patch(f"clientes/{cliente_id}/", cambios))


@mcp.tool()
def cliente_subsidiarias(cliente_id: str) -> Any:
    """Lista las subsidiarias de un cliente padre."""
    return _safe_role(lambda: api.get(f"clientes/{cliente_id}/subsidiarias/"))


@mcp.tool()
def cliente_kpis_pool(cliente_id: str) -> Any:
    """KPIs consolidados del pool de crédito (padre + subsidiarias)."""
    return _safe_role_read(lambda: api.get(f"clientes/{cliente_id}/kpis_pool/"), "cliente_kpis_pool")


# =========================================================================== #
# B) PRODUCTOS
# =========================================================================== #
def _catalogo_cliente() -> Any:
    """Catálogo del cliente B2B: `portal/products/`.

    Es el ÚNICO endpoint que aplica la gobernanza producto↔cliente
    (`productos.producto.especificaciones.visibility`). `/api/productos/`
    responde 200 también a un token de cliente, pero devuelve el MAESTRO
    completo: usarlo con un client_b2b entrega SKUs que la empresa no tiene
    habilitados (UMMIE: 61 en vez de sus 12).

    Se envía `tc` como el frontend del portal para que el backend resuelva la
    banda Marluvas vigente; sin él el precio cae a la banda por defecto.
    """
    params: dict = {"limit": 500}
    try:
        from .marluvas_pricing import _tc_usd_brl
        tc = _tc_usd_brl()
        if tc is not None:
            params["tc"] = tc
    except Exception:  # noqa: BLE001 — sin TC: el backend usa su banda default
        pass
    return api.get("portal/products/", params)


def _filtrar_catalogo_cliente(
    rows: list, *, q: str | None, marca: str | None,
    categoria: str | None, estado: str | None,
    limit: int | None, offset: int | None,
) -> list:
    """Filtros locales sobre el catálogo del cliente (ya viene acotado)."""
    if q:
        qq = q.strip().lower()
        rows = [
            r for r in rows
            if qq in str(r.get("sku") or "").lower()
            or qq in str(r.get("nombre") or "").lower()
            or qq in str(r.get("descripcion") or "").lower()
        ]
    if marca:
        rows = [r for r in rows if str(r.get("marca_id") or "") == str(marca)]
    if categoria:
        cc = categoria.strip().lower()
        rows = [r for r in rows if str(r.get("categoria") or "").lower() == cc]
    if estado:
        ee = estado.strip().lower()
        rows = [r for r in rows if str(r.get("estado") or "").lower() == ee]
    off = max(int(offset or 0), 0)
    lim = min(int(limit) if limit else 200, 2000)
    return rows[off:off + lim]


@mcp.tool()
def producto_listar(
    q: str | None = None,
    marca: str | None = None,
    categoria: str | None = None,
    estado: str | None = None,
    proveedor: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
) -> Any:
    """Lista productos (SKU, nombre, precios). Filtros: q (busca en nombre+sku+desc),
    marca (UUID), categoria, estado, proveedor (UUID), limit, offset.
    Las tallas se devuelven resueltas a su nombre (33, 35, ...) con equivalencias,
    y `client_prices` se filtra por rol (CEO/Admin: todos; client_b2b: solo sus empresas).

    Un client_b2b recibe SOLO los SKUs habilitados para su empresa
    (`portal/products/`); el staff recibe el catálogo maestro (`productos/`).
    `proveedor` no aplica al catálogo del cliente (el portal no lo expone)."""
    if is_client(_current_role()):
        def _cliente() -> Any:
            data = _catalogo_cliente()
            rows = data if isinstance(data, list) else (data or {}).get("results") or []
            return _filtrar_catalogo_cliente(
                rows, q=q, marca=marca, categoria=categoria,
                estado=estado, limit=limit, offset=offset,
            )
        return _safe_role_producto(_cliente)

    return _safe_role_producto(
        lambda: api.get(
            "productos/",
            _params(q=q, marca=marca, categoria=categoria, estado=estado,
                    proveedor=proveedor, limit=limit, offset=offset),
        )
    )


@mcp.tool()
def producto_obtener(producto_id: str, campos: str | None = None) -> Any:
    """Detalle completo de un producto, incluyendo `especificaciones`
    (tallas resueltas a nombre+equivalencias, client_prices filtrado por rol, ncm)
    y precios (precio_lista, precio_distribuidor, costo_estandar).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17).
    Un client_b2b solo puede abrir productos habilitados para su empresa: el
    detalle sale de `portal/products/{id}/` (404 si no está en su catálogo)."""
    if is_client(_current_role()):
        return _project(
            campos,
            _safe_role_producto(lambda: api.get(f"portal/products/{producto_id}/")),
        )
    return _project(campos, _safe_role_producto(lambda: api.get(f"productos/{producto_id}/")))


@mcp.tool()
def producto_buscar(q: str, limit: int | None = None, offset: int | None = None) -> Any:
    """Busca productos por SKU, nombre, alias o característica (parcial,
    insensible a mayúsculas). Ejemplos: "60b29", "700728", "bota alta",
    "suela caucho", "composite", "60B29-CPAP-SRV".

    Úsala cuando el usuario pregunte por un producto o un tipo de producto
    (por código, nombre, marca o atributo técnico). Busca en el catálogo del
    rol (B2B o completo), indexando también las especificaciones
    (tipo_calzado, suela, color, riesgo, segmento, cierre, puntera...).

    Paginación (2026-11-20): el catálogo puede tener miles de SKU, así que la
    respuesta NO se trunca en silencio. Devuelve
    `{productos, total, limit, offset, has_more}`: `total` es cuántos
    coinciden de verdad y `has_more` dice si hay más allá de esta página.
    Para recorrer todo, repetir con `offset += limit`.
      · `limit`: tamaño de página (default 25, máx 500).
      · `offset`: desde qué coincidencia empezar (default 0)."""
    role = _current_role()
    lim = max(1, min(int(limit) if limit else 25, 500))
    off = max(int(offset or 0), 0)
    qq = (q or "").strip()
    if not qq:
        return {"error": True, "detail": "Falta el término de búsqueda (q)."}

    if is_client(role):
        # Búsqueda amplia en el catálogo B2B (SKU/nombre/características).
        hits, total = search_productos(
            qq, limit=lim, with_specs=True, allow_aliases=False,
            offset=off, with_total=True,
        )
        out = []
        for r in hits:
            out.append({
                "id": r.get("id"),
                "sku": r.get("sku"),
                "nombre": r.get("nombre"),
                "marca": r.get("marca_label") or r.get("marca_nombre"),
                "precio_venta": r.get("precio_venta"),
                "categoria": r.get("categoria"),
            })
        return {"productos": out, "total": total, "limit": lim, "offset": off,
                "has_more": (off + len(out)) < total}

    # Admin/CEO/staff: búsqueda amplia sobre el catálogo completo (con specs + aliases).
    hits, total = search_productos(
        qq, limit=lim, with_specs=False, allow_aliases=True,
        offset=off, with_total=True,
    )
    if hits:
        return {"productos": hits, "total": total, "limit": lim, "offset": off,
                "has_more": (off + len(hits)) < total}
    data = _safe_role_producto(
        lambda: api.get("productos/", {"q": qq, "limit": lim, "offset": off})
    )
    if isinstance(data, dict) and data.get("error"):
        return data
    rows = data.get("results") if isinstance(data, dict) else data
    rows = rows if isinstance(rows, list) else []
    return {"productos": rows, "total": len(rows), "limit": lim, "offset": off,
            "has_more": len(rows) >= lim}


@mcp.tool()
def producto_ficha_tecnica(producto_id: str) -> Any:
    """Descarga la ficha técnica (PDF) de un producto y devuelve la ruta del archivo.

    El PDF se genera desde el backend (`/api/productos/{id}/ficha-tecnica/pdf/`) y se
    guarda localmente en el entorno del MCP. Devuelve `{ok, path, filename, size_bytes}`.
    Útil cuando el CEO/Admin o un cliente pide la ficha técnica de un calzado."""
    return _safe(lambda: api.download(f"productos/{producto_id}/ficha-tecnica/pdf/"))


@mcp.tool()
def producto_precio_cliente(
    sku: str,
    marca_id: str | None = None,
    plazo_dias: int | None = None,
    banda_id: int | None = None,
    usar_tc_actual: bool = True,
) -> Any:
    """Precio de un producto por cliente, en la BANDA VIGENTE y el PLAZO pedido.

    Fuente: `commercial/marluvas/product-clients-matrix` (matriz precalculada).

    Comportamiento:
      · `plazo_dias` (8/15/30/60/90; default 90) → precio de ese plazo.
      · Banda: la PACTADA del cliente (`pricing.marluvas_client_band_policy`,
        ej. UMMIE #8 · 5,40–5,60). Si el cliente no tiene política, se usa la
        vigente por TC USD/BRL. `banda_id` explícito gana sobre ambas.
      · `usar_tc_actual=true` (default) consulta el TC en vivo para los
        clientes SIN política de banda.
      · Rol: CEO/Admin ve TODOS los clientes; client_b2b solo sus empresas;
        staff no-CEO NO ve precios por cliente (solo la banda/plazo).

    Devuelve `{sku, banda_vigente, plazo_dias, clientes: [{cliente_id,
    razon_social, nombre_comercial, com_pct, banda, plazo_dias, precio,
    precio_por_plazos}]}`."""
    def _call():
        import json as _json
        from .marluvas_pricing import resolve_precio_cliente
        matrix = api.get(
            "commercial/marluvas/product-clients-matrix/",
            _params(sku=sku, brand_id=marca_id),
        )
        if not isinstance(matrix, dict):
            return matrix
        return resolve_precio_cliente(
            matrix,
            user=get_identity_user(),
            plazo_dias=plazo_dias,
            banda_id=banda_id,
            usar_tc_actual=usar_tc_actual,
        )
    return _safe_role(_call)


def _anotar_gobernanza(res: Any) -> Any:
    """Resume la gobernanza de precios que devolvió el backend al crear."""
    if not isinstance(res, dict) or not isinstance(res.get("gobernanza"), dict):
        return res
    g = res["gobernanza"]
    if g.get("applied"):
        res["gobernanza_resumen"] = (
            f"Precio del motor aplicado: banda {g.get('banda')} · "
            f"{g.get('plazo_dias')}d · lista {g.get('precio_lista')} · "
            f"{g.get('clientes_con_precio')} clientes con precio."
        )
    else:
        res["gobernanza_resumen"] = (
            "Gobernanza NO aplicada: " + str(g.get("reason") or "sin motivo")
            + ". Sube la tabla en Marcas → Marluvas → Motor de Precios "
            "(o `motor_precios_importar`) y reintenta con "
            "`producto_motor_precios_aplicar`."
        )
    return res


@mcp.tool()
def motor_precios_estado(brand_id: str, sku: str | None = None) -> Any:
    """Estado del último Excel del motor de precios para una marca.

    Sin `sku` → resumen de la marca: `{count, source_file, updated_at, anchor}`.
    Con `sku` → si ese SKU está en el Excel y su precio base:
    `{found, brl, ref, banda, plazo_dias, precio_base_usd, source_file}`.

    Úsala ANTES de crear un producto: si `found=false`, el producto quedaría
    sin gobernanza de precios."""
    return _safe_role(lambda: api.get(
        "commercial/marluvas/engine-snapshot/",
        _params(brand_id=brand_id, sku=sku)))


@mcp.tool()
def cliente_banda_precios(brand_id: str, cliente_id: str) -> Any:
    """Banda vigente/techo/piso configurada para un cliente en una marca.

    Devuelve `{banda_vigente, banda_efectiva, rango, fuente, banda_techo,
    banda_piso, plazo_dias, tc_usd_brl}`. `banda_vigente = null` significa
    automática (la del TC del día)."""
    return _safe_role(lambda: api.get(
        "commercial/marluvas/client-band-policy/",
        _params(brand_id=brand_id, cliente_id=cliente_id)))


@mcp.tool()
@write_tool
def cliente_banda_precios_configurar(
    brand_id: str,
    cliente_id: str,
    banda_vigente: int | None = None,
    banda_techo: int = 1,
    banda_piso: int = 12,
    plazo_dias: int = 90,
) -> Any:
    """Configura la banda de precios de UN cliente (CEO/Admin).

    `banda_vigente`: 1..12 o null (null = automática según TC del día).
    `banda_techo` / `banda_piso`: bandas de referencia (default 1 y 12).
    `plazo_dias`: 8/15/30/60/90 (default 90).

    Al guardar se reescribe la matriz del cliente con esa banda (queda el
    evento en el historial del motor) y se actualiza su precio en cada
    producto, así la próxima creación de expediente o producto toma esa
    banda. Devuelve `{policy, refresh, banda_policy}`."""
    g = _wguard()
    if g:
        return g
    body = {
        "brand_id": brand_id,
        "cliente_id": cliente_id,
        "banda_vigente": banda_vigente,
        "banda_techo": banda_techo,
        "banda_piso": banda_piso,
        "plazo_dias": plazo_dias,
    }
    return _safe_role(lambda: api.post(
        "commercial/marluvas/client-band-policy/", body))


@mcp.tool()
@write_tool
def motor_precios_importar(
    brand_id: str,
    rows: list[dict],
    file_name: str | None = None,
    cliente_ids: list[str] | None = None,
    banda_id: int | None = None,
    plazo_dias: int = 90,
    aplicar_productos: bool = True,
) -> Any:
    """Importa la tabla de precios COMEX al motor de precios (CEO/Admin).

    `rows`: [{"sku":"700844","ref":"50B22M-CPAP-PAD","brl":67.7508}] — el precio
    base en BRL de cada SKU (columna "Preço … (R$)" del Excel).

    Qué hace (una sola vez, todo en el backend):
      1. Guarda el BRL por SKU como "último Excel del motor".
      2. Recalcula la matriz 12 bandas × plazos de TODOS los clientes activos
         (o solo `cliente_ids`) con la comisión de cada uno.
      3. Aplica la gobernanza a los productos existentes de la marca:
         `client_prices`, `precio_lista`, `precio_mwt`.

    `banda_id`: 1..12 (default: la banda vigente según el TC USD/BRL).
    `plazo_dias`: 8/15/30/60/90 (default 90).
    Para SKUs nuevos: después de importar, `producto_crear` aplica la
    gobernanza automáticamente."""
    g = _wguard()
    if g:
        return g
    body = {
        "brand_id": brand_id,
        "rows": rows,
        "file_name": file_name,
        "cliente_ids": cliente_ids,
        "banda_id": banda_id,
        "plazo_dias": plazo_dias,
        "aplicar_productos": aplicar_productos,
    }
    return _safe_role(lambda: api.post(
        "commercial/marluvas/engine-import/", body))


@mcp.tool()
@write_tool
def motor_precios_actualizar_vigente(
    brand_id: str,
    plazo_dias: int = 90,
    banda_id: int | None = None,
) -> Any:
    """Re-ancla TODOS los SKU/productos de la marca a la BANDA VIGENTE (CEO).

    Elige la banda con el TC USD/BRL actual (ej. TC 5,892 → banda 10 · 5,80-6,00),
    salvo que pases `banda_id` (1..12) para forzarla.

    Qué hace:
      · Reescribe la matriz 12 bandas × plazos de CADA cliente activo con esa
        banda como ancla, dejando el evento en el historial del motor
        (`marluvas_price_history`).
      · Para cada producto actualiza `especificaciones.client_prices`,
        `precio_lista` y `precio_mwt` con la banda vigente × `plazo_dias`
        (default 90) y la comisión de cada cliente.

    Devuelve `{ok, banda, rango, plazo_dias, tc_usd_brl,
    productos_actualizados, productos_sin_excel, matrices, muestra}`.
    Idempotente: correrla dos veces con el mismo TC deja los mismos precios."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(
        "commercial/marluvas/engine-refresh-vigente/",
        {"brand_id": brand_id, "plazo_dias": plazo_dias,
         "banda_id": banda_id}))


@mcp.tool()
@write_tool
def producto_motor_precios_aplicar(producto_id: str) -> Any:
    """Aplica (o re-aplica) la gobernanza de precios del motor a UN producto.

    Úsala cuando `producto_crear` devolvió `gobernanza.applied=false` y ya
    subiste el Excel, o para refrescar un producto viejo tras una tabla nueva.
    Devuelve `{applied, banda, plazo_dias, precio_lista, precio_mwt,
    clientes_con_precio}`."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(
        f"productos/{producto_id}/gobernanza-motor/", {}))


@mcp.tool()
@write_tool
def producto_crear(datos: dict) -> Any:
    """Crea un producto. `datos`: sku, nombre, marca_id, categoria, unidad ("PAR" para
    calzado), costo_estandar, precio_lista, precio_mwt, hs_code, pais_origen_iso2 ("BR"),
    estado ("ACTIVO"), colores (["Negro"]).

    GOBERNANZA DE PRECIOS (automática): al crear, el backend busca el SKU en el
    último Excel del motor de precios (`pricing.marluvas_engine_sku`). Si está,
    completa `precio_lista`, `precio_mwt` y `especificaciones.client_prices` con
    la banda vigente configurada para cada cliente (o la del TC si es
    automática) × su plazo, y devuelve
    `gobernanza:{applied:true, banda, plazo_dias, precio_lista, clientes_con_precio}`.
    NO hace falta mandar `precio_lista` ni `precio_mwt`: si el SKU existe en el
    Excel, el motor manda. Si `gobernanza.applied=false`, el SKU no está en el
    Excel: corre `motor_precios_importar` antes de crear productos nuevos.

    TALLAS: pon en **`tallas`** Y en **`especificaciones.sizes`** el MISMO array de **UUIDs**
    de talla (de `tallas_listar`) — NUNCA labels ni "UNICA". NCM: `hs_code` + `especificaciones.ncm`
    con el mismo código (ej. "6403.99.90"). Ej.:
    {sku, nombre, marca_id, unidad:"PAR", hs_code:"6403.99.90",
     tallas:[<uuid39>,<uuid40>...], especificaciones:{ncm:"6403.99.90", color:"Negro",
     sizes:[<uuid39>,<uuid40>...]}}. Tras crear, usa `producto_alias_crear` para el part-number del cliente."""
    g = _wguard()
    if g:
        return g
    _verr = validate_producto_datos(datos)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Revisa la lista de campos permitidos de producto_crear."}
    return _anotar_gobernanza(_safe_role(lambda: api.post("productos/", datos)))


@mcp.tool()
@write_tool
def producto_editar(producto_id: str, cambios: dict) -> Any:
    """Edita un producto (PATCH). `cambios` = subconjunto de campos de producto_crear.
    Para cambiar precios por cliente, edita `especificaciones.client_prices`."""
    g = _wguard()
    if g:
        return g
    _verr = validate_producto_cambios(cambios)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de producto (ej. precio_lista, estado)."}
    return _safe_role(lambda: api.patch(f"productos/{producto_id}/", cambios))


@mcp.tool()
def ncm_listar() -> Any:
    """Lista los códigos NCM/arancelarios disponibles (code, descripcion, tarifas)."""
    return _safe_role(lambda: api.get("ncm/"))


@mcp.tool()
def tallas_listar(tipo_producto: str = "calzado") -> Any:
    """Lista el catálogo de tallas (para crear productos con sus tallas). Devuelve
    `{results:[{id, nombre, talla_base, br, eu, ...}]}`. **El `id` (UUID) es lo que se
    pone en `producto_crear` (`tallas` y `especificaciones.sizes`)**; el `nombre`/`talla_base`
    (ej. "39") es el label que se usa en la LÍNEA del expediente (`size`)."""
    return _safe_role(lambda: api.get("sizing/tallas/", _params(tipo_producto=tipo_producto)))


@mcp.tool()
@write_tool
def producto_alias_crear(producto_id: str, cliente_id: str, alias: str, cliente_sku: str | None = None, notas: str | None = None) -> Any:
    """Registra el part-number del cliente → producto MWT (upsert) para que el matching
    no falle la próxima vez. `alias`: el código base del cliente sin la talla
    (ej. "70B22-CPAP"). CEO/ADMIN."""
    g = _wguard()
    if g:
        return g
    body = _params(cliente_id=cliente_id, alias=alias, cliente_sku=cliente_sku, notas=notas)
    return _safe_role(lambda: api.post(f"productos/{producto_id}/aliases/", body))


# =========================================================================== #
# B2) LISTAS DE PRECIOS (pricelist_version)
# =========================================================================== #
@mcp.tool()
def pricelist_listar(brand_id: str | None = None, q: str | None = None, campos: str | None = None) -> Any:
    """Lista las versiones de LISTA DE PRECIOS activas de una marca con su vigencia:
    `valid_from`, `valid_to` (null = vigente indefinidamente) y `dias_para_vencer`
    (negativo = ya venció). `brand_id`: UUID de `marca_listar`; `q`: nombre/código.
    Úsala para saber qué lista de precios está vigente y cuándo vence.
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _with_pricelist_expiry(
        _safe_role(lambda: api.get("commercial/pricelist-versions/", _params(brand_id=brand_id, q=q)))
    ))


@mcp.tool()
def pricelist_por_vencer(dias: int = 30, brand_id: str | None = None) -> Any:
    """Listas de precios VENCIDAS o que vencen dentro de `dias` (default 30), ordenadas por urgencia.
    `brand_id` opcional (UUID de `marca_listar`). Devuelve `{total, items}` con `dias_para_vencer`
    por versión. Úsala para avisar "la lista de precios está por vencer"."""
    server = _safe_role(lambda: api.get(
        "commercial/pricelist-versions/por-vencer/", _params(days=dias, brand_id=brand_id)))
    if isinstance(server, dict) and not server.get("error"):
        return server
    return _pricelist_expiring(
        _safe_role(lambda: api.get("commercial/pricelist-versions/", _params(brand_id=brand_id))),
        dias,
    )


def _pricelist_days_to_expire(valid_to: Any) -> int | None:
    """Días hasta `valid_to` (negativo si ya venció), o None cuando no hay fecha."""
    if not valid_to:
        return None
    try:
        from datetime import date as _date
        target = _date.fromisoformat(str(valid_to)[:10])
    except ValueError:
        return None
    from datetime import date as _today
    return (target - _today.today()).days


def _with_pricelist_expiry(data: Any) -> Any:
    """Añade `dias_para_vencer` a cada versión de la respuesta (mutando las filas)."""
    for row in _as_rows(data):
        if isinstance(row, dict):
            row["dias_para_vencer"] = _pricelist_days_to_expire(row.get("valid_to"))
    return data


def _pricelist_expiring(data: Any, dias: int) -> Any:
    """Filtra las versiones vencidas o que vencen dentro de `dias`, ordenadas por urgencia."""
    rows = [dict(row) for row in _as_rows(data) if isinstance(row, dict)]
    out = []
    for row in rows:
        remaining = _pricelist_days_to_expire(row.get("valid_to"))
        if remaining is None or remaining > dias:
            continue
        row["dias_para_vencer"] = remaining
        out.append(row)
    out.sort(key=lambda row: row["dias_para_vencer"])
    return {"total": len(out), "items": out}


# =========================================================================== #
# C) EXPEDIENTES / OC
# =========================================================================== #
@mcp.tool()
def oc_listar(
    q: str | None = None,
    client: str | None = None,
    estado: str | None = None,
    credit_band: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    campos: str | None = None,
) -> Any:
    """Lista órdenes de compra (OC). Filtros: q, client (UUID), estado, credit_band (GREEN/AMBER/RED).
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    return _project(
        campos,
        _safe_role(lambda: api.get("ocs/", _params(q=q, client=client, estado=estado, credit_band=credit_band, limit=lim, offset=off)))
    )


@mcp.tool()
def oc_obtener(oc_id: str, campos: str | None = None) -> Any:
    """Detalle de una OC (acepta UUID o código, p.ej. PO-2026-04100).
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role(lambda: api.get(f"ocs/{oc_id}/")))


@mcp.tool()
@write_tool
def oc_editar(oc_id: str, cambios: dict) -> Any:
    """Edita campos de cabecera de una OC (PATCH parcial). `cambios` admite:
    brand_id, proforma (código limpio "2228-2026"), sap, display_label, proveedor_id,
    estado, moneda, client_id, codigo. (Para fijar la marca, usa el UUID de `marca_listar`.)"""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de OC", allowed_keys=_OC_KEYS)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de OC (ej. brand_id, estado)."}
    return _safe_role(lambda: api.patch(f"ocs/{oc_id}/", cambios))


@mcp.tool()
def marca_listar(q: str | None = None) -> Any:
    """Lista marcas (brands). `q` filtra por nombre (ej. "Marluvas"). Devuelve `id`(UUID)+`nombre`;
    el `id` es lo que se pone en `brand_id` de expediente/OC."""
    return _safe_role(lambda: api.get("marcas/", _params(q=q)))


@mcp.tool()
def tipo_cambio(par: str = "usd-crc") -> Any:
    """Tipo de cambio EN VIVO (con caché + fallback del backend). `par`:
      - "usd-crc" → ₡/USD (colón costarricense) — para la DUA / landed cost de Costa Rica.
      - "usd-brl" → R$/USD — FOB Marluvas (Brasil).
    Devuelve `{rate, bid, ask, source, timestamp, cached}`. El `rate` es **cuántas unidades
    de la 2ª moneda por 1 USD** (ej. usd-crc ≈ 459.50 ₡/USD; usd-brl ≈ 5.20 R$/USD).
    En `transfer_costo_agregar`: si el monto ya está en USD usa `fx_to_usd=1`; si está en
    colones, conviértelo a USD con `fx_to_usd = 1/rate` (el backend hace amount × fx_to_usd)."""
    p = (par or "usd-crc").strip().lower().replace("/", "-").replace("_", "-")
    if p not in ("usd-crc", "usd-brl"):
        return {"error": True, "detail": "par inválido: usa 'usd-crc' o 'usd-brl'."}
    return _safe(lambda: api.get(f"commercial/exchange-rate/{p}/"))


@mcp.tool()
def expediente_listar(
    oc: str | None = None,
    client: str | None = None,
    estado: str | None = None,
    phase_signal: str | None = None,
    q: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    campos: str | None = None,
) -> Any:
    """Lista expedientes. Filtros: oc (UUID de la OC), client, estado
    (REGISTRO/PRODUCCION/PREPARACION/DESPACHO/TRANSITO/EN_DESTINO/CERRADO), phase_signal, q.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas (ej. "id,codigo,estado") para proyectar y ahorrar contexto
    (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    data = _safe_role(
        lambda: api.get(
            "expedientes/",
            _params(oc=oc, client=client, estado=estado, phase_signal=phase_signal, q=q, limit=lim, offset=off),
        )
    )
    # Ola 5 · `q` del backend solo matchea el código interno (EXP-…). Si el
    # usuario busca por OC/SAP/proforma (ej. "2405"), reintentamos con el
    # resolvedor y devolvemos ese expediente en vez de una lista vacía.
    if q:
        rows = _as_rows(data)
        if not rows:
            rid = _resolve_expediente_id(q)
            if rid:
                one = _safe_role(lambda: api.get(f"expedientes/{rid}/"))
                if isinstance(one, dict) and not one.get("error"):
                    if isinstance(data, dict):
                        data = {**data, "results": [one], "count": 1}
                    else:
                        data = [one]
    data = _project(campos, data)
    return _present_codigos(data)


@mcp.tool()
def expediente_obtener(expediente_id: str, campos: str | None = None) -> Any:
    """Detalle completo de un expediente (acepta UUID o código, p.ej. EXP-1027):
    estado, forma_pago, tiempos por fase (phase_durations_json), y la
    información de ENVÍO (transport_mode, carrier, tracking, freight_mode,
    dispatch_mode, consolidation) cuando existe. Úsala también cuando el
    usuario pregunte '¿cómo se envía?', '¿cuál es el tracking?', '¿quién es
    el transportista?' de un expediente.
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    resolved = _resolve_expediente_id(expediente_id) or expediente_id
    if not resolved:
        return {"error": True, "detail": "Expediente no encontrado para el identificador dado.",
                "hint": "Pasa `expediente_codigo` (EXP-…) o la `referencia_cliente` (PF/OC/SAP)."}
    expediente_id = resolved
    data = _safe_role_read(lambda: api.get(f"expedientes/{expediente_id}/"), "expediente_obtener", {"expediente_id": expediente_id})
    # Ola 3.8 · adjunta el resumen de envío (ART-05 AWB/BL) cuando existe.
    if isinstance(data, dict) and not data.get("error"):
        try:
            shipping = api.get(f"inventario/expedientes/{expediente_id}/shipping-summary/")
            if isinstance(shipping, dict) and not shipping.get("error"):
                data["shipping_summary"] = shipping
        except Exception:  # noqa: BLE001 - fail-safe
            pass
    return _present_codigos(_project(campos, data))


@mcp.tool()
def expediente_buscar(
    oc_number: str | None = None,
    proforma: str | None = None,
    sap: str | None = None,
    client_id: str | None = None,
) -> Any:
    """⚠️ ANTI-DUPLICADOS — ÚSALA SIEMPRE ANTES DE `expediente_crear`.

    Busca expedientes que YA existen por **número de OC del cliente** (ej. "504960"
    o "PO 504960"), **número de proforma** (ej. "2487-2026", "PF 2487-2026" o solo
    "2487") y/o **número de SAP**. El `q` normal NO sirve: solo matchea el código
    autogenerado (EXP-…). Esta tool compara contra `oc_codigos` /
    `proforma_codigos` / `sap_codigos` de cada expediente, normalizando prefijos
    'PO'/'OC'/'PF' y separadores.

    Cualquier rol puede buscar por PF: al cliente B2B el backend le entrega su
    proforma (audience=CLIENT); la proforma interna de fábrica sigue oculta.

    Recomendado pasar `client_id` para acotar la búsqueda. Devuelve
    `{existe, total, matches:[{codigos_presentacion, referencia_cliente,
    oc_codigos, proforma_codigos, sap_codigos, estado, fusion_label,
    fusion_members}]}`.
    El código interno EXP- y los UUIDs (id/expediente_id/oc_id/fusion_id)
    NUNCA se exponen: para encadenar `expediente_obtener` usá
    `referencia_cliente` (PF, si no OC, si no SAP), que el resolvedor acepta
    igual que el EXP-….
    Si `existe=true` → **NO crees**, edita el existente."""
    # `limit=200`: el matching es en memoria; sin esto la paginación por defecto
    # podía dejar fuera el expediente buscado en clientes con muchos pedidos.
    params = _params(client=client_id, oc_number=oc_number, proforma=proforma,
                     limit=200)  # oc_number/proforma los usa el backend si está parcheado
    raw = api.get("expedientes/", params)
    data = _safe_role(lambda: raw)
    if isinstance(data, dict) and data.get("error"):
        return data
    rows = _as_rows(raw)
    tn_oc = _norm_num(oc_number) if oc_number else None
    tn_pf = _norm_num(proforma) if proforma else None
    tn_sap = _norm_num(sap) if sap else None
    matches = []
    for e in rows:
        oc_cs = [_norm_num(x) for x in (e.get("oc_codigos") or [])]
        pfs_raw = e.get("proforma_codigos") or (
            [e.get("proforma_codigo")] if e.get("proforma_codigo") else []
        )
        pf_cs = [_norm_num(x) for x in pfs_raw]
        sap_cs = [_norm_num(x) for x in (e.get("sap_codigos") or [])]
        if e.get("sap"):
            sap_cs.append(_norm_num(e.get("sap")))
        # PF: número completo ("2487-2026") o parcial ("2487").
        pf_hit = bool(tn_pf) and (
            tn_pf in pf_cs
            or any(_norm_num(str(pf).split("-")[0]) == tn_pf for pf in pfs_raw if pf)
        )
        if (tn_oc and tn_oc in oc_cs) or pf_hit or (tn_sap and tn_sap in sap_cs):
            matches.append({
                "oc_codigos": e.get("oc_codigos"),
                "proforma_codigos": e.get("proforma_codigos"),
                "sap_codigos": e.get("sap_codigos") or [],
                "estado": e.get("estado"),
                "client_id": e.get("client_id"),
                "fusion_id": e.get("fusion_id"),
                "fusion_label": e.get("fusion_label"),
                # Fix 2026-08-19 · datos para distinguir expedientes con la misma
                # PO: SAP (legacy real), #productos, fecha y monto del cliente.
                "sap": e.get("sap"),
                "product_count": e.get("product_count"),
                "created_at": e.get("created_at"),
                # Ola 5 · 2026-11-03 · antes se usaba `total_cost` (columna
                # muerta) → el MCP devolvía 0.00 en el 2473. `total_client` es
                # el rollup real Σ qty × precio cliente.
                "monto_cliente_usd": (e.get("total_client")
                                      if e.get("total_client") is not None
                                      else e.get("total_cost")),
            })
    # Ola 3.8 · el mismo saneo de presentación que el listado: para un
    # client_b2b oculta `codigo` EXP-, UUIDs internos y expone referencia_cliente.
    # Fix 2026-08-19 · las fusiones se resuelven ANTES del saneo (que borra
    # fusion_id) y luego se exponen como fusion_label + fusion_members.
    matches = _resolve_fusion_members(matches) if matches else []
    matches = _present_codigos(matches) if matches else []
    return {"existe": len(matches) > 0, "total": len(matches), "matches": matches}


@mcp.tool()
def expediente_lineas(expediente_id: str, campos: str | None = None) -> Any:
    """Líneas (SKU/nombre/talla/cantidad/precios) de un expediente.
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    resolved = _resolve_expediente_id(expediente_id) or expediente_id
    if not resolved:
        return {"error": True, "detail": "Expediente no encontrado para el identificador dado.",
                "hint": "Pasa `expediente_codigo` (EXP-…) o la `referencia_cliente` (PF/OC/SAP)."}
    expediente_id = resolved
    data = _safe_role_read(lambda: api.get(f"expedientes/{expediente_id}/lineas/"), "expediente_lineas", {"expediente_id": expediente_id})
    # Ola 3.8 · adjunta producto_nombre/marca_nombre legibles por línea.
    data = enrich_lineas(data)
    # Una sola línea no debe colapsar en un objeto: quien suma cantidades o
    # precios tiene que poder recorrer la respuesta igual con una línea o con
    # veinte. El sobre paginado de DRF se conserva tal cual.
    if isinstance(data, dict) and isinstance(data.get("results"), list):
        return _project(campos, data)
    rows = data if isinstance(data, list) else [data] if isinstance(data, dict) else data
    return _project(campos, rows)


@mcp.tool()
def expediente_buscar_por_producto(
    q: str,
    limit: int | None = None,
) -> Any:
    """Busca los expedientes que contienen un producto dado (por SKU, nombre,
    alias o característica). Ej.: "60b29", "700728", "bota alta", "caucho".

    Resuelve el producto y consulta `/api/lineas/?producto=...` (que ya aplica
    el scope del usuario), devolviendo por cada expediente el producto con el
    PRECIO DEL EXPEDIENTE (snapshot de la línea, no el del catálogo):
      · client_b2b  -> unit_price_client
      · admin/CEO   -> unit_price_client y unit_price_mwt
    Devuelve `{expedientes:[{expediente_id, referencia, estado, sku, nombre,
    talla, qty, unit_price_client, unit_price_mwt?}]}`."""
    role = _current_role()
    lim = max(1, min(int(limit) if limit else 10, 50))
    qq = (q or "").strip()
    if not qq:
        return {"error": True, "detail": "Falta el término de búsqueda (q)."}

    # 1) Resolver el término a producto(s) del catálogo.
    prods = search_productos(qq, limit=5, with_specs=True,
                             allow_aliases=not is_client(role))
    if not prods:
        return {"expedientes": [], "total": 0,
                "detail": f"No se encontró ningún producto para '{qq}'."}

    # 2) Consultar las líneas de expediente que contienen esos productos.
    #    El backend /api/lineas/?producto=<id> ya filtra por scope del usuario.
    out_map: dict[str, dict] = {}
    for prod in prods:
        pid = prod.get("id")
        if not pid:
            continue
        try:
            data = api.get("lineas/", {"producto": pid, "limit": 200})
        except Exception:  # noqa: BLE001
            continue
        rows = data.get("results") if isinstance(data, dict) else data
        rows = rows if isinstance(rows, list) else []
        for ln in rows:
            if not isinstance(ln, dict):
                continue
            if ln.get("is_active") is False:
                continue
            exp_id = ln.get("expediente_id")
            if not exp_id:
                continue
            entry = out_map.setdefault(str(exp_id), {
                "expediente_id": _referencia_expediente(exp_id),
                "referencia": _referencia_expediente(exp_id),
                "estado": ln.get("expediente_estado"),
                "productos": [],
            })
            entry["productos"].append({
                "sku": ln.get("sku"),
                "nombre": (prod.get("nombre") or ln.get("sku")),
                "talla": ln.get("size"),
                "qty": ln.get("qty"),
                "total_price": ln.get("total_price"),
                "unit_price_client": ln.get("unit_price_client"),
                "unit_price_mwt": ln.get("unit_price_mwt") if not is_client(role) else None,
            })

    exps = list(out_map.values())[:lim]
    return {"expedientes": exps, "total": len(exps)}


@mcp.tool()
@write_tool
def expediente_resolve_oc_preview(client_id: str, lines: list) -> Any:
    """Paso 2 del wizard: resuelve precios/matching de líneas SIN crear nada.
    `lines`: lista de {client_part_number?, sku?, size, qty}. Devuelve líneas con
    producto_id, unit_price y needs_review. Aunque no persiste, ejecuta POST, así
    que en modo readonly queda bloqueada (guard estructural @write_tool)."""
    return _safe_role(
        lambda: api.post("expedientes/resolve-oc-preview/", {"client_id": client_id, "lines": lines})
    )


@mcp.tool()
def expediente_preflight_creacion(
    client_id: str,
    lines: list,
    proforma: str | None = None,
    po_number: str | None = None,
    total_proforma: float | None = None,
) -> Any:
    """**Corré esto ANTES de `expediente_crear`.** No crea nada; devuelve una
    lista de bloqueos con solución.

    Valida, en este orden:
      1. **Cliente** — que exista en mwt.one (D4: sin cliente no se puede cargar).
      2. **`po_number`** — que quepa en 28 caracteres (C6: con más, HTTP 500).
      3. **Duplicado** — que la proforma no exista ya (`expediente_buscar`).
      4. **Líneas** — matching y precio reales vía `resolve-oc-preview`.
      5. **Total** — que la suma de líneas cuadre con `total_proforma` (A4: el
         caso 2304, 24.860 contra 14.044,80).

    Devuelve `{ok, puede_crear, bloqueos, avisos, totales, lineas, referencias}`.
    `ok=true` significa que `expediente_crear` puede ejecutarse con los mismos
    datos. Si `ok=false`, no insistas: corregí y repetí el preflight.
    """
    bloqueos: list[dict] = []
    avisos: list[dict] = []
    referencias: dict = {
        "client_id": client_id,
        "proforma": proforma,
        "po_number": po_number,
    }

    # 1 · cliente existe (D4)
    try:
        cliente = api.get(f"clientes/{client_id}/")
        if not isinstance(cliente, dict) or cliente.get("error"):
            bloqueos.append({
                "codigo": "D4",
                "campo": "client_id",
                "detalle": f"El cliente {client_id} no existe o no es visible con tu rol.",
                "accion": "Creá el cliente primero (o pedí que lo creen) y repetí el preflight.",
            })
        else:
            referencias["cliente"] = (
                cliente.get("razon_social") or cliente.get("nombre_comercial") or cliente_id
            )
    except Exception as exc:  # noqa: BLE001
        bloqueos.append({
            "codigo": "D4",
            "campo": "client_id",
            "detalle": f"No se pudo leer el cliente {client_id}: {exc}",
            "accion": "Verificá el UUID del cliente; si el error es de permisos, pedí alcance.",
        })

    # 2 · po_number cabe en el código (C6)
    bloqueos.extend(_preflight.validar_po_number(po_number))

    # 3 · proforma no duplicada
    if proforma:
        try:
            dup = expediente_buscar(proforma=proforma, client_id=client_id)
            if isinstance(dup, dict) and dup.get("existe"):
                bloqueos.append({
                    "codigo": "DUPLICADO",
                    "campo": "proforma",
                    "detalle": f"La proforma {proforma} ya tiene expediente.",
                    "accion": "No crees otro: usá expediente_editar sobre el existente.",
                    "matches": dup.get("matches"),
                })
        except Exception as exc:  # noqa: BLE001
            avisos.append({
                "codigo": "BUSQUEDA",
                "detalle": f"No se pudo verificar duplicados de {proforma}: {exc}",
            })
    else:
        avisos.append({
            "codigo": "SIN_PROFORMA",
            "detalle": "Sin `proforma` no se puede descartar un duplicado. Pasala siempre que la tengas.",
        })

    # 4 · matching y precio de las líneas
    preview: dict = {}
    try:
        preview = api.post(
            "expedientes/resolve-oc-preview/",
            {"client_id": client_id, "lines": lines},
        ) or {}
    except Exception as exc:  # noqa: BLE001
        bloqueos.append({
            "codigo": "PREVIEW",
            "campo": "lines",
            "detalle": f"No se pudieron resolver las líneas: {exc}",
            "accion": "Revisá el formato de `lines` ({sku, size, qty}) y reintentá.",
        })

    lineas = _preflight.auditar_lineas(preview.get("lines") or [])
    resuelto = _preflight.total_de_lineas(preview.get("lines") or [])
    totales = _preflight.comparar_total(total_proforma, resuelto)
    totales["lineas"] = resuelto
    if preview.get("tc") is not None:
        totales["tc_usd_brl"] = preview.get("tc")
    if preview.get("banda_id") is not None:
        totales["banda_id"] = preview.get("banda_id")

    if lineas["total"] == 0:
        bloqueos.append({
            "codigo": "SIN_LINEAS",
            "campo": "lines",
            "detalle": "No llegó ninguna línea al resolver.",
            "accion": "Pasá `lines` con al menos una línea {sku, size, qty}.",
        })
    if lineas["sin_match"]:
        bloqueos.append({
            "codigo": "MATCH",
            "campo": "lines",
            "detalle": (
                f"{lineas['sin_match']} de {lineas['total']} líneas no matchean con "
                "un producto del catálogo."
            ),
            "accion": "Corregí SKU/talla o el alias (client_part_number) del cliente.",
        })
    if lineas["sin_precio"]:
        bloqueos.append({
            "codigo": "SIN_PRECIO",
            "campo": "lines",
            "detalle": (
                f"{lineas['sin_precio']} de {lineas['total']} líneas quedan en $0: "
                "el SKU no tiene precio en el motor para este cliente."
            ),
            "accion": (
                "Cargá el precio en el motor (Consola → Marcas → <marca> → "
                "<cliente> → Precios) o pasá permitir_sin_precio=True si de "
                "verdad va en $0."
            ),
        })

    # 5 · el total cuadra con la proforma (A4)
    if totales["comparable"] and totales["cuadra"] is False:
        bloqueos.append({
            "codigo": "TOTAL",
            "campo": "total_proforma",
            "detalle": (
                f"La proforma declara {totales['declarado']} y el motor resuelve "
                f"{totales['resuelto']} (diferencia {totales['diferencia']}). "
                "Crear así infla o deja corto el monto del cliente (caso 2304)."
            ),
            "accion": (
                "Revisá precio, talla y cantidad por línea. Si el precio del "
                "cliente es distinto al motor, usá price_override=True con "
                "unit_price_client explícito."
            ),
        })
    elif not totales["comparable"]:
        avisos.append({
            "codigo": "SIN_TOTAL",
            "detalle": (
                "No se comparó el total: pasá `total_proforma` para validar "
                "contra la proforma."
            ),
        })

    return _preflight.construir_resultado(
        bloqueos=bloqueos,
        avisos=avisos,
        totales=totales,
        lineas=lineas,
        referencias=referencias,
    )


@mcp.tool()
@write_tool
def expediente_crear(
    client_id: str,
    ocr_payload: dict | None = None,
    lines: list | None = None,
    operating_company_id: str | None = None,
    brand_id: str | None = None,
    forma_pago: str | None = None,
    credit_days_mwt: int | None = None,
    credit_days_cliente: int | None = None,
    mode: str | None = None,
    freight_mode: str | None = None,
    transport_mode: str | None = None,
    dispatch_mode: str | None = None,
    price_basis: str | None = None,
    po_number: str | None = None,
    moneda: str | None = None,
    idempotence_token: str | None = None,
    file_path: str | None = None,
    permitir_sin_precio: bool = False,
) -> Any:
    """Crea un expediente desde una OC (orquestador atómico, comando C1).

    - `client_id`: cliente final (UUID).
    - `operating_company_id`: operador. Si lo opera Muito Work Limitada, pasa el
      UUID del cliente operador MWT; si lo opera el cliente, su propio UUID (o se omite).
    - `ocr_payload`: dict con `lines`: [{sku, size, qty, unit_price?, producto_id?}].
      **También puedes pasar `lines=[...]` directo** (el MCP lo envuelve en ocr_payload.lines;
      el backend exige las líneas DENTRO de ocr_payload).
      Los precios se re-derivan server-side del motor de pricing.
    - `forma_pago`: CREDITO o CONTADO. `credit_days_mwt`/`credit_days_cliente`: plazos duales.
      Si se omiten o vienen en 0 se aplica el plazo BASE del negocio (90 días):
      0/null NUNCA significa "contado" (eso es `forma_pago="CONTADO"`).
    - `mode` (COMISION/FULL), `freight_mode` (SEA/AIR), `dispatch_mode` (FCL/LCL/CONSOLIDADO): solo admin.
    - `file_path`: RUTA LOCAL del PDF/XLSX de la OC. **Pásalo SIEMPRE**: create-from-oc
      siempre crea el documento OC, pero solo guarda el binario en MinIO si recibe el archivo;
      sin `file_path` el documento queda con storage_url=null ("sin archivo almacenado").
    - **PRECIO EN EL MOTOR (regla)**: cada SKU del pedido debe tener su precio cargado
      para ese cliente en el motor de precios (`pricing.marluvas_client_sku_pricing`,
      que se edita en Consola → Marcas → <marca> → <cliente> → Precios). Si falta,
      la tool NO crea el expediente y devuelve `skus_sin_precio` con la instrucción.
      Solo con `permitir_sin_precio=True` se crea igual (el expediente nacerá en $0).
    """
    g = _wguard()
    if g:
        return g
    # 5.1 · acepta `lines` directo además de ocr_payload.lines
    ocr_payload = dict(ocr_payload or {})
    if lines and not ocr_payload.get("lines"):
        ocr_payload["lines"] = lines
    # Red de seguridad: NUNCA escribir "SIN-PO" (mejor omitir → el backend genera OC-AUTO).
    if po_number and re.sub(r"[^a-z0-9]", "", str(po_number).lower()) in ("sinpo", "sin", "none", "null", "na", "sn"):
        po_number = None
    # Sprint 2026-11-08 · plazo de pago: 0/None = "no definido" → se aplica el
    # plazo BASE (90 días). Sin esto el expediente quedaba con credit_days NULL
    # y el portal lo mostraba como "0d", que se lee como contado.
    credit_days_mwt = _base_credit_days(credit_days_mwt)
    credit_days_cliente = _base_credit_days(credit_days_cliente)
    # Exigir líneas REALES (no el dummy PENDING). Si todas son dummy/vacías, no crear.
    _lines = (ocr_payload or {}).get("lines") or []
    _real = [l for l in _lines if str(l.get("sku") or l.get("sku_text") or "").strip().upper() not in ("", "PENDING", "PENDIENTE", "TBD", "NONE")]
    if not _real:
        return {"error": True, "detail": "ocr_payload.lines vacío o dummy (PENDING/sin SKU). Parsea la matriz de tallas de la proforma/OC y envía una línea por SKU×talla REAL (ej. size='39', NUNCA 'UNICA' ni 'PENDING') antes de crear el expediente."}
    # Sprint 2026-11-08 · PRECIO EN EL MOTOR — regla dura.
    # Un producto para un cliente DEBE tener su precio cargado en el motor
    # (Marca → Cliente → Precios). Sin esa fila el expediente nace con
    # precio 0 y ni el portal ni el wizard pueden cotizar. Se valida ANTES
    # de crear para no generar expedientes sin precio.
    if not permitir_sin_precio:
        _skus_pedido = [str(l.get("sku") or "").strip() for l in _real]
        _sin_precio = _skus_sin_precio_en_motor(str(client_id), _skus_pedido)
        if _sin_precio:
            return {
                "error": True,
                "detail": (
                    "Hay SKUs sin precio en el MOTOR para este cliente: "
                    + ", ".join(_sin_precio)
                ),
                "skus_sin_precio": _sin_precio,
                "hint": (
                    "Cargá el precio del producto para el cliente en el motor de "
                    "precios (Consola → Marcas → <marca> → <cliente> → Precios, o "
                    "POST /api/commercial/marluvas/save-simulation/) antes de crear "
                    "el expediente. Si de verdad querés crearlo sin precio, pasá "
                    "permitir_sin_precio=True."
                ),
            }
    # Ola 2 · 2.16 · validación estructural previa (Pydantic) si está disponible.
    _verr = validate_lines(_lines)
    if _verr:
        return {"error": True, "detail": _verr}
    data = _params(
        client_id=client_id,
        operating_company_id=operating_company_id,
        brand_id=brand_id,
        forma_pago=forma_pago,
        credit_days_mwt=credit_days_mwt,
        credit_days_cliente=credit_days_cliente,
        mode=mode,
        freight_mode=freight_mode,
        transport_mode=transport_mode,
        dispatch_mode=dispatch_mode,
        price_basis=price_basis,
        po_number=po_number,
        moneda=moneda,
        idempotence_token=idempotence_token,
        ocr_payload=ocr_payload,
    )
    return _safe_role(lambda: api.post_multipart("expedientes/create-from-oc/", data, file_path))


@mcp.tool()
def expedientes_crear_lote(items: list) -> Any:
    """Crea VARIOS expedientes en UNA sola llamada (el MCP itera `expediente_crear`),
    para cargas masivas sin un tool-call por expediente. `items`: lista de dicts con los
    mismos parámetros que `expediente_crear` (client_id, ocr_payload|lines, operating_company_id,
    po_number, brand_id, forma_pago, file_path, ...). Aplica las MISMAS validaciones (rechaza
    "SIN-PO" y líneas dummy PENDING). Recomendado: lotes de 20-50. Devuelve
    `{total, creados, fallidos:[{idx, error}], resultados:[...]}`."""
    g = _wguard()
    if g:
        return g
    resultados, fallidos, creados = [], [], 0
    for i, it in enumerate(items or []):
        if not isinstance(it, dict):
            fallidos.append({"idx": i, "error": "item no es objeto"})
            continue
        r = expediente_crear(**it)
        resultados.append({"idx": i, "result": r})
        if isinstance(r, dict) and r.get("error"):
            fallidos.append({"idx": i, "error": r.get("detail")})
        else:
            creados += 1
    return {"total": len(items or []), "creados": creados, "fallidos": fallidos, "resultados": resultados}


@mcp.tool()
@write_tool
def lineas_actualizar_precios(updates: list) -> Any:
    """Fija los precios EXACTOS de las líneas (los leídos de la OC/proforma, no los
    de la BD). `updates`: [{linea_id, unit_price_mwt, unit_price_client}].
    Usa expediente_lineas para obtener los linea_id."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("lineas/bulk-update-prices/", {"updates": updates}))


@mcp.tool()
@write_tool
def expediente_apply_pronto_pago(expediente_id: str, plazo_days: int, covered_pairs: list | None = None) -> Any:
    """Aplica el descuento de pronto pago al precio CLIENTE de un expediente.
    `plazo_days` ∈ {8,30,60,90,120}. `covered_pairs`: opcional, [{sku, size}] para acotar.
    Solo modifica unit_price_client (no toca unit_price_mwt)."""
    g = _wguard()
    if g:
        return g
    body = _params(plazo_days=plazo_days, covered_pairs=covered_pairs)
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/apply-pronto-pago/", body))


@mcp.tool()
@write_tool
def expediente_editar(expediente_id: str, cambios: dict) -> Any:
    """Edita campos de CABECERA del expediente (PATCH parcial /expedientes/{id}/). Usa esto
    para lo que `expediente_edit_full_patch` NO cubre: `brand_id` (UUID de `marca_listar`),
    `modo_operacion` ("COMISION"|"FULL"), `freight_mode` ("SEA"|"AIR"), `dispatch_mode`
    ("FCL"|"LCL"|"CONSOLIDADO"), `incoterm`, `forma_pago` ("CREDITO"|"CONTADO"),
    `operating_company_id`, `credit_days`/`credit_days_mwt`/`credit_days_cliente`, `moneda`.
    (Para corregir la MARCA pon `brand_id` aquí Y en la OC con `oc_editar`. `transport_mode`
    es a nivel de línea, no de expediente.)"""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de expediente", allowed_keys=_EXPEDIENTE_KEYS)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de expediente (ej. brand_id, estado)."}
    return _safe_role(lambda: api.patch(f"expedientes/{expediente_id}/", cambios))


@mcp.tool()
@write_tool
def expediente_eliminar(expediente_id: str) -> Any:
    """Borra (soft-delete) un expediente: DELETE /expedientes/{id}/. Si era el único
    expediente activo de su OC, la OC también se borra. Úsalo para expedientes FANTASMA
    sin respaldo real (sin OC/proforma en OneDrive ni correo, PO inventado, sin productos)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.delete(f"expedientes/{expediente_id}/"))


@mcp.tool()
@write_tool
def expediente_anular(expediente_id: str, motivo: str) -> Any:
    """B8 · Anula un expediente (conserva la fila y sus documentos). Requiere `motivo`.
    Bloquea si hay factura emitida o pago registrado (regla de no reasignación)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/anular/", {"motivo": motivo}))


@mcp.tool()
@write_tool
def expediente_recrear(expediente_id: str, client_id: str | None = None, motivo: str | None = None) -> Any:
    """B8 · Recrea el expediente como identidad nueva en REGISTRO (sin SAP), conserva
    el anterior y enlaza el reemplazo. `client_id` opcional (p. ej. cambio de cliente)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/recrear/",
                                       {"client_id": client_id, "motivo": motivo}))


@mcp.tool()
def expediente_edit_full_get(expediente_id: str, campos: str | None = None) -> Any:
    """Lee la edición GENERAL del expediente (todas las líneas y términos).
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role_read(lambda: api.get(f"expedientes/{expediente_id}/edit-full/"), "expediente_edit_full_get"))


@mcp.tool()
@write_tool
def expediente_edit_full_patch(expediente_id: str, cambios: dict) -> Any:
    """Edita OPERADOR/FORMA DE PAGO/LÍNEAS de un expediente (CEO-only). `cambios` admite:
    operating_company_id, forma_pago, payment_days, client_id, lines_added [{producto_id,sku,talla,qty}],
    lines_removed [linea_id], lines_updated [{id,qty}], split_line_ids, split_quantities.
    ⚠️ NO toca campos de cabecera como `brand_id`, `modo_operacion`, `incoterm`, `freight_mode`,
    `dispatch_mode` → para esos usa **`expediente_editar`**."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de edit-full", allow_empty=False)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía al menos un campo (operating_company_id, forma_pago, lines_*)."}
    return _safe_role(lambda: api.patch(f"expedientes/{expediente_id}/edit-full/", cambios))


# --- Documentos -------------------------------------------------------------
@mcp.tool()
@write_tool
def archivo_subir_url(
    filename: str,
    scope: str = "documento",
    content_type: str | None = None,
    ttl_minutes: int = 15,
) -> Any:
    """PASO 1 de la subida por ENLACE FIRMADO (funciona con el MCP remoto).

    Devuelve `{upload_url, key, method, headers, expires_at}`. El agente sube
    los bytes del archivo local con un PUT directo:

        curl -X PUT "<upload_url>" -H "Content-Type: <content_type>" \\
             --data-binary "@C:/ruta/al/archivo.pdf"

    y después registra el archivo:
      · Documento del expediente → `documento_registrar_archivo(expediente_id, storage_key=<key>, kind=...)`
      · Campo file de un artefacto → usa `key` dentro de `data[<field_id>]` y llama
        `nodo_artefacto_crear` / `transfer_artefacto_crear`.
      · match/SAP → `match_subir(...)`, `sap_consolidar`/`sap_confirmar` con `storage_key=<key>`.

    `scope`: prefijo del key. Usá "documento" (default) para documentos del
    expediente y "artifact-field/<field_id>" para campos de archivo de artefactos.
    Ventaja frente a `file_path`: el archivo NUNCA pasa por el contexto del modelo
    y no hace falta que el servidor MCP vea tu disco."""
    g = _wguard()
    if g:
        return g
    try:
        ttl = max(1, min(int(ttl_minutes or 15), 60)) * 60
    except (TypeError, ValueError):
        ttl = 900
    data = {"filename": filename, "scope": scope, "ttl": ttl}
    if content_type:
        data["content_type"] = content_type
    res = _safe_role(lambda: api.post("storage/upload-url/", data))
    if isinstance(res, dict) and res.get("key"):
        res.setdefault("method", "PUT")
        res["next"] = (
            "Hacé PUT del binario a `upload_url` con el header Content-Type y "
            "luego `documento_registrar_archivo(expediente_id=..., storage_key="
            f"'{res['key']}', kind=...)`."
        )
    return res


@mcp.tool()
@write_tool
def documento_registrar_archivo(
    expediente_id: str | None = None,
    storage_key: str | None = None,
    kind: str = "OTRO",
    codigo: str | None = None,
    oc_id: str | None = None,
    audience: str = "CLIENT",
    filename: str | None = None,
) -> Any:
    """PASO 2 de la subida por ENLACE FIRMADO: registra en el expediente un
    archivo YA subido a MinIO (el `key` que devolvió `archivo_subir_url`).

    Úsala cuando el archivo está en tu PC: `archivo_subir_url` → PUT del binario
    → esta tool. No requiere `file_path` y el binario no pasa por el modelo.
    `kind`: OC, PROFORMA, BL, FACTURA, DUA, OTRO... `codigo`: número limpio
    (para PROFORMA "####-####", para OC el nº de PO real)."""
    g = _wguard()
    if g:
        return g
    if not storage_key:
        return {"error": True, "detail": "Falta storage_key (el `key` que devuelve archivo_subir_url)."}
    if not expediente_id and not oc_id:
        return {"error": True, "detail": "Pasa expediente_id (u oc_id); sin ellos el documento queda huérfano."}
    if expediente_id:
        # Ola 5 · mismo resolvedor que el resto de las tools (UUID, EXP-…,
        # OC, SAP o nº de proforma).
        expediente_id = _resolve_expediente_id(expediente_id) or expediente_id
    if str(kind).upper() == "PROFORMA" and codigo and not re.fullmatch(r"\d{4}-\d{4}", str(codigo).strip()):
        return {"error": True, "detail": f"codigo de PROFORMA inválido: '{codigo}'. Debe ser '####-####'."}
    payload = {
        "storage_key": storage_key,
        "kind": str(kind).upper(),
        "codigo": codigo,
        "expediente_id": expediente_id,
        "oc_id": oc_id,
        "audience": audience,
        "filename": filename,
    }
    payload = {k: v for k, v in payload.items() if v not in (None, "")}
    return _safe_role(lambda: api.post("documentos/", payload))


@mcp.tool()
@write_tool
def storage_subir_base64(
    filename: str,
    content_base64: str,
    scope: str = "documento",
    content_type: str | None = None,
) -> Any:
    """Sube un archivo pequeño desde base64 y devuelve `{ok, key, ...}`.

    ALTERNATIVA de último recurso: el base64 viaja por el contexto del modelo
    (caro y con límite de tamaño). Preferí SIEMPRE `archivo_subir_url` + PUT,
    que no pasa el binario por el contexto. `scope`: "documento" (default) o
    "artifact-field/<field_id>".
    Solo para archivos < ~2 MB."""
    g = _wguard()
    if g:
        return g
    import base64 as _b64
    import tempfile as _tempfile

    raw = str(content_base64 or "").strip()
    if raw.startswith("data:") and "," in raw:
        raw = raw.split(",", 1)[1]
    try:
        blob = _b64.b64decode(raw, validate=False)
    except Exception as exc:  # noqa: BLE001
        return {"error": True, "detail": f"content_base64 inválido: {exc}"}
    if len(blob) > 8 * 1024 * 1024:
        return {"error": True, "detail": "Archivo > 8 MB: usá archivo_subir_url + PUT."}
    safe = (filename or "archivo.bin").replace("/", "_").replace("\\", "_")
    tmp = _tempfile.NamedTemporaryFile(delete=False, suffix="_" + safe)
    tmp.write(blob)
    tmp.close()
    try:
        data = {"scope": scope, "filename": safe}
        if content_type:
            data["content_type"] = content_type
        return _safe_role(lambda: api.post_multipart("storage/upload-proxy/", data, tmp.name, file_field="file"))
    finally:
        try:
            import os as _os
            _os.unlink(tmp.name)
        except Exception:  # noqa: BLE001
            pass


@mcp.tool()
@write_tool
def documento_subir(
    file_path: str | None = None,
    kind: str = "OTRO",
    codigo: str | None = None,
    expediente_id: str | None = None,
    oc_id: str | None = None,
    audience: str = "CLIENT",
    storage_key: str | None = None,
) -> Any:
    """Sube un documento (PDF, etc.) a un expediente u OC; lo almacena en MinIO. `kind`:
    tipo (OC, PROFORMA, BL, FACTURA, DUA, OTRO...). `codigo`: nombre/código (default =
    nombre del archivo). `audience`: CLIENT, MWT_INTERNAL o ADMIN_ONLY.

    NOTA DE ALMACENAMIENTO: para la **OC** y la **Proforma** del cliente conviene usar
    `match_subir(document_type="ART-01_OC"|"ART-02_PROFORMA")` y para el **SAP**
    `sap_confirmar`/`sap_upsert` con `file_path`, porque esos flujos dejan el binario
    bien almacenado y, además, mapean/asignan líneas. Usa `documento_subir` para el resto
    (BL/AWB, DUA, factura, otros). Verifica luego con `documento_listar`.

    Requiere `expediente_id` u `oc_id` (sin ellos el documento queda huérfano y no aparece
    en el expediente). Para `kind="OC"`, `codigo` = el **nº de PO real** de la OC (ej. "504990"),
    NUNCA un número inventado ni el nombre del archivo. Para `kind="PROFORMA"`, `codigo` = número
    limpio "####-####" (ej. "2453-2026"). Antes de subir un OC, borra el OC roto/fantasma previo
    ("PO SIN-PO", storage_url=null) con `documento_eliminar` para no dejar duplicados."""
    g = _wguard()
    if g:
        return g
    # 5.3 · evitar documentos huérfanos
    if not expediente_id and not oc_id:
        return {"error": True, "detail": "Pasa expediente_id (u oc_id); sin ellos el documento queda huérfano y no aparece en el expediente."}
    if expediente_id:
        expediente_id = _resolve_expediente_id(expediente_id) or expediente_id
    # 5.6 · proforma con código limpio
    if str(kind).upper() == "PROFORMA" and codigo and not re.fullmatch(r"\d{4}-\d{4}", str(codigo).strip()):
        return {"error": True, "detail": f"codigo de PROFORMA inválido: '{codigo}'. Debe ser el número limpio ####-#### (ej. '2228-2026'), sin filename ni prefijos."}
    data = _params(kind=kind, codigo=codigo, expediente_id=expediente_id, oc_id=oc_id, audience=audience)
    # Ola 5 · 2026-11-03 · subida por enlace firmado: si el agente ya subió el
    # binario con `archivo_subir_url` + PUT, registra el documento por `key`
    # (el servidor MCP no necesita ver el archivo local).
    if storage_key and not file_path:
        data["storage_key"] = storage_key
        return _safe_role(lambda: api.post("documentos/", {k: v for k, v in data.items() if v not in (None, "")}))
    if not file_path:
        return {
            "error": True,
            "detail": "Pasá file_path (ruta local del servidor MCP) o storage_key "
                      "(subida por enlace firmado con archivo_subir_url).",
        }
    return _safe_role(lambda: api.post_multipart("documentos/", data, file_path))


@mcp.tool()
def documento_listar(
    expediente: str | None = None, oc: str | None = None, kind: str | None = None,
    limit: int | None = None, offset: int | None = None,
    campos: str | None = None,
) -> Any:
    """Lista documentos por expediente, oc o kind (respeta visibilidad por audience).
    Revisa `storage_url` y `file_size_bytes`: si `storage_url=null` o `file_size_bytes=0`
    el documento NO tiene archivo (registro roto) → bórralo con `documento_eliminar` y re-súbelo.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    # Ola 5 · resolver el identificador (proforma/OC/SAP) antes de filtrar:
    # el backend filtra por UUID, así que un "2473-2026" devolvía [].
    if expediente:
        rid, err = _exp_or_error(expediente)
        if err:
            return err
        expediente = rid
    data = _safe_role(lambda: api.get("documentos/", _params(expediente=expediente, oc=oc, kind=kind, limit=lim, offset=off)))
    # Ola 3.8 · un client_b2b SOLO ve audience=CLIENT y kind OC/PROFORMA/FACTURA.
    data = filter_documentos_for_role(data, _current_role())
    # Fix 2026-08-19 · oculta UUIDs internos (expediente_id/oc_id) al client.
    data = _saneo_documentos(data, _current_role(), _referencia_expediente(expediente))
    return _project(campos, data)


@mcp.tool()
@write_tool
def documento_eliminar(documento_id: str) -> Any:
    """Elimina un documento por su id (DELETE /documentos/{id}/). Úsalo para borrar
    registros ROTOS/VACÍOS (storage_url=null o file_size_bytes=0) antes de re-subir el archivo bueno."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.delete(f"documentos/{documento_id}/"))


# Ola 2 · 2.18 — descarga firma el acceso al binario almacenado.
# El MCP autentica a través del token exchange; llamamos a /storage/signed_url/
# del backend (que ya valida scoping+audience del documento vía su storage_url)
# para obtener una URL firmada de lectura válida por defecto 15 min (max 60).
@mcp.tool()
def documento_descargar(documento_id: str, ttl_minutes: int | None = None) -> Any:
    """Devuelve una URL firmada para DESCARGAR el binario de un documento.

    Requiere el `documento_id` y que el documento tenga `storage_url` (no esté roto).
    Llama a /storage/signed_url/ del backend, que aplica el scoping de visibilidad
    del documento (expediente + audience) antes de firmar. Devuelve
    `{url, key, method:"GET", expires_at, bucket, available}`. Si el documento no
    tiene archivo (`storage_url` nulo/vacío) devuelve error claro — usa
    `documento_subir` para almacenarlo primero.
    `ttl_minutes`: vigencia de la URL (default 15, máx 60)."""
    import json as _json

    if ttl_minutes is not None:
        try:
            ttl_minutes = max(1, min(int(ttl_minutes), 60))
        except (TypeError, ValueError):
            ttl_minutes = 15
    else:
        ttl_minutes = 15

    # 1) obtener el documento para saber su storage_url. Se lee sin el filtro
    # de redacción: storage_url es la clave del objeto que hay que firmar y la
    # redacción la devolvía como '***'. El enlace que sale está atado a ese key
    # y vence.
    try:
        doc = api.get(f"documentos/{documento_id}/")
    except MwtApiError as e:
        return {"error": True, "status": e.status, "detail": e.payload, "url": e.url}

    # Ola 7 · 2026-12-02 · El binario se firma con el token de SERVICIO, así que
    # el gate de audience del backend no alcanza: acá se verifica que el
    # documento sea visible para el rol del usuario conectado. Sin esto, un
    # client_b2b con el id de una factura MWT_INTERNAL (costos y margen) se
    # llevaba un enlace de descarga válido.
    _role = _current_role()
    if is_client(_role) and isinstance(doc, dict) and not client_can_see_documento(doc):
        return {"error": True, "status": 404,
                "detail": "El documento no existe o no está visible para tu rol.",
                "hint": "Para tu factura comercial usá `documento_listar` (kind=FACTURA) "
                        "y descargá el documento de audiencia cliente."}
    storage_url = None
    if isinstance(doc, dict):
        storage_url = doc.get("storage_url")
    if not storage_url:
        return {"error": True, "detail": "El documento no tiene archivo almacenado (storage_url vacío). Sube el binario con documento_subir o un flujo match_subir/sap_confirmar."}
    key = storage_url
    if "download/?key=" in str(key):
        key = str(key).split("download/?key=")[-1]
        key = str(key).split("&")[0]
    elif str(key).startswith("http"):
        return {"error": True, "detail": f"storage_url no parece una clave MinIO: {str(storage_url)[:80]}"}

    # 2) enlace HTTPS de descarga (proxy de la consola), no URL presignada de
    # MinIO: MinIO firma sobre HTTP y el agente solo acepta HTTPS.
    link = _descarga_link(key, ttl_minutes * 60)
    if not link.get("url"):
        return {"error": True, "detail": link.get("hint", "No se pudo firmar el enlace de descarga.")}
    return {**link, "method": "GET", "available": True}


@mcp.tool()
@write_tool
def documento_editar(documento_id: str, cambios: dict) -> Any:
    """Edita campos de un documento (PATCH parcial /documentos/{id}/).
    `cambios` admite: codigo (ej. "504990"), kind, audience, etc."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de documento", allowed_keys=_DOCUMENTO_KEYS)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de documento (ej. codigo, kind)."}
    return _safe_role(lambda: api.patch(f"documentos/{documento_id}/", cambios))


# --- SAP --------------------------------------------------------------------
@mcp.tool()
@write_tool
def sap_analizar(expediente_id: str, file_path: str | None = None,
                 storage_key: str | None = None) -> Any:
    """Pre-analiza un archivo de confirmación SAP (Excel/PDF) contra las líneas del
    expediente: autocompleta sap_id, detecta discrepancias. No persiste nada.
    Acepta `file_path` (ruta en el servidor MCP) o `storage_key` (archivo ya
    subido con `archivo_subir_url` + PUT)."""
    g = _wguard()
    if g:
        return g
    if not file_path and not storage_key:
        return {"error": True, "detail": "Pasá file_path o storage_key."}
    data = {"storage_key": storage_key} if storage_key and not file_path else {}
    return _safe_role(lambda: api.post_multipart(
        f"expedientes/{expediente_id}/analyze-sap-confirmation/", data, file_path))


@mcp.tool()
@write_tool
def sap_confirmar(
    expediente_id: str,
    sap_id: str,
    lineas_confirmadas: list,
    fecha_fabricacion: str | None = None,
    file_path: str | None = None,
    storage_key: str | None = None,
) -> Any:
    """Confirma un SAP por primera vez (comando C5): asigna productos al SAP y
    transiciona REGISTRO→PRODUCCION. `lineas_confirmadas`: [{linea_id, qty_confirmada, unit_price?}].
    Requiere que el expediente esté en REGISTRO (si no, usa sap_upsert).
    `storage_key`: archivo ya subido con `archivo_subir_url` + PUT (alternativa a file_path)."""
    g = _wguard()
    if g:
        return g
    data = _params(sap_id=sap_id, lineas_confirmadas=lineas_confirmadas, fecha_fabricacion=fecha_fabricacion)
    if storage_key and not file_path:
        data["storage_key"] = storage_key
    return _safe_role(lambda: api.post_multipart(
        f"expedientes/{expediente_id}/confirm-sap/", data, file_path, file_field="documento_sap"))


@mcp.tool()
@write_tool
def sap_upsert(
    expediente_id: str,
    sap_id: str,
    lineas_confirmadas: list,
    fecha_fabricacion: str | None = None,
    file_path: str | None = None,
    storage_key: str | None = None,
) -> Any:
    """Crea o edita un SAP sin cambiar el estado del expediente (C5-upsert).
    Mismo body que sap_confirmar. `storage_key`: archivo ya subido con
    `archivo_subir_url` + PUT (alternativa a file_path)."""
    g = _wguard()
    if g:
        return g
    data = _params(sap_id=sap_id, lineas_confirmadas=lineas_confirmadas, fecha_fabricacion=fecha_fabricacion)
    if storage_key and not file_path:
        data["storage_key"] = storage_key
    return _safe_role(lambda: api.post_multipart(
        f"expedientes/{expediente_id}/upsert-sap/", data, file_path, file_field="documento_sap"))


@mcp.tool()
def sap_obtener(expediente_id: str, sap_id: str, campos: str | None = None) -> Any:
    """Detalle del SAP (líneas, términos, valores MWT/cliente) — editor por-SAP.
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role(lambda: api.get(f"expedientes/{expediente_id}/sap/{sap_id}/")))


@mcp.tool()
@write_tool
def sap_editar(expediente_id: str, sap_id: str, cambios: dict) -> Any:
    """Edita un SAP (CEO-only). `cambios`: operating_company_id, forma_pago, payment_days,
    client_id, lines_added, lines_removed, lines_updated."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de SAP", allowed_keys=_SAP_KEYS, allow_empty=False)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía al menos un campo de SAP (sap, fecha, valores…)."}
    return _safe_role(lambda: api.patch(f"expedientes/{expediente_id}/sap/{sap_id}/", cambios))


@mcp.tool()
@write_tool
def sap_sincronizar_discrepancias(expediente_id: str, actions: list) -> Any:
    """Aplica acciones de discrepancia SAP. `actions`: [{kind: ADD_LINE|UPDATE_QTY|ATTACH_SAP|NOTIFY_CLIENT,
    sku, talla, qty, unit_price?, line_id?, sap_doc?}]."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/sync-sap-discrepancies/", {"actions": actions}))


# --- Matchmaker / balanceo IA ----------------------------------------------
@mcp.tool()
@write_tool
def match_subir(expediente_id: str, document_type: str, file_path: str | None = None,
                storage_key: str | None = None) -> Any:
    """Sube un documento (OC/Proforma/SAP) y lo cruza con IA contra las líneas del
    expediente, devolviendo discrepancias. `document_type`: ART-01_OC, ART-02_PROFORMA o ART-04_SAP.
    Devuelve un log_id para luego resolver con match_resolver.
    Acepta `file_path` (ruta en el servidor MCP) o `storage_key` (archivo ya
    subido con `archivo_subir_url` + PUT)."""
    g = _wguard()
    if g:
        return g
    if not file_path and not storage_key:
        return {"error": True, "detail": "Pasá file_path o storage_key."}
    data = _params(document_type=document_type)
    if storage_key and not file_path:
        data["storage_key"] = storage_key
    return _safe_role(lambda: api.post_multipart(f"expedientes/{expediente_id}/upload-match/", data, file_path))


@mcp.tool()
@write_tool
def match_resolver(expediente_id: str, log_id: str, actions: list, note: str | None = None) -> Any:
    """Resuelve un balanceo IA aplicando acciones. `actions`: [{kind: ADD_LINE|UPDATE_QTY|ATTACH_SAP|DELETE_LINE|MANUAL,
    sku, talla, qty, qty_doc?, unit_price?, sap_doc?, line_id?}]."""
    g = _wguard()
    if g:
        return g
    body = _params(log_id=log_id, actions=actions, note=note)
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/resolve-match/", body))


# --- Fusión -----------------------------------------------------------------
@mcp.tool()
@write_tool
def expediente_fusionar(expediente_ids: list, label: str | None = None) -> Any:
    """Fusiona (agrupa visualmente) 2+ expedientes bajo un fusion_id.
    `expediente_ids`: lista de UUIDs (mínimo 2)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("expedientes/fusionar/", _params(expediente_ids=expediente_ids, label=label)))


@mcp.tool()
@write_tool
def expediente_fusion_label(fusion_id: str, label: str | None = None) -> Any:
    """Cambia/borra la etiqueta de un grupo de fusión."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("expedientes/fusion-label/", _params(fusion_id=fusion_id, label=label)))


@mcp.tool()
@write_tool
def expediente_desfusionar(fusion_id: str | None = None, expediente_ids: list | None = None) -> Any:
    """Deshace una fusión por fusion_id o por lista de expediente_ids."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("expedientes/desfusionar/", _params(fusion_id=fusion_id, expediente_ids=expediente_ids)))


# --- Proforma / Factura -----------------------------------------------------
@mcp.tool()
@write_tool
def proforma_generar(expediente_id: str, audience: str = "CLIENT", codigo: str | None = None, payment_days: int | None = None) -> Any:
    """Genera y persiste la proforma del SISTEMA (HTML, código PF-AAAA-NNNN auto). `audience`:
    CLIENT / MWT_INTERNAL / ADMIN_ONLY. ⚠️ Usa las LÍNEAS ACTUALES del expediente: si lo llamas
    ANTES de cargar líneas y precios sale en 0 pares / $0 — **carga las líneas primero**.
    (Para que el listado muestre el número de proforma del cliente, sube además el archivo real
    de la proforma con `documento_subir(kind="PROFORMA", codigo="2453-2026", file_path=...)`.)"""
    g = _wguard()
    if g:
        return g
    body = _params(audience=audience, codigo=codigo, payment_days=payment_days)
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/generate-proforma/", body))


@mcp.tool()
def proforma_html(expediente_id: str, codigo: str | None = None) -> Any:
    """Devuelve la proforma del expediente como CONTENIDO HTML + el ARCHIVO.

    Combina:
      1. El HTML renderizado (o el del documento PROFORMA guardado).
      2. La URL de descarga del documento PROFORMA EXISTENTE (si hay), para
         que el usuario pueda descargar/guardar el archivo (.html/.pdf) real.

    Si el expediente ya tiene su proforma guardada (ej. "PF 2488-2026"),
    `archivo_url` apunta al binario del documento (descarga directa). Si no
    existe documento persistido, solo devuelve el HTML renderizado y el
    usuario puede pedir `proforma_generar` para persistirlo.

    `expediente_id` acepta UUID, EXP-… o referencia (OC/SAP/proforma)."""
    resolved = _resolve_expediente_id(expediente_id) or expediente_id
    expediente_id = resolved

    # 1) HTML renderizado (con el codigo del documento existente si hay).
    # `proforma-html` es un endpoint que devuelve HTML inline y acepta el JWT
    # tanto por header como por `?token=` (para abrir la proforma en el
    # navegador). Además del header que ya inyecta el cliente, pasamos el
    # token como query param para que funcione igual desde el MCP (evita el
    # 401 "credenciales de autenticación no se proveyeron").
    _tok = None
    try:
        from .jwt_minter import get_identity_token as _get_identity_token
        _tok = _get_identity_token()
    except Exception:  # noqa: BLE001 - best-effort, el header sigue cubriendo
        _tok = None
    html = _safe_role(lambda: api.get(
        f"expedientes/{expediente_id}/proforma-html/",
        _params(codigo=codigo, token=_tok)))

    # 2) adjuntar la URL del archivo PROFORMA existente (si hay).
    try:
        doc = proforma_documento(expediente_id=expediente_id, codigo=codigo)
        if isinstance(doc, dict) and doc.get("found"):
            # `html` puede ser el HTML crudo (string) o un dict (si el backend
            # devolvió JSON). Normalizamos a dict para adjuntar el archivo.
            base = dict(html) if isinstance(html, dict) else {
                "html": html if isinstance(html, (str, bytes)) else None,
                "proforma": doc.get("codigo"),
            }
            base["archivo_url"] = doc.get("url")
            base["archivo_codigo"] = doc.get("codigo")
            base["archivo_ext"] = doc.get("file_ext")
            base["archivo_documento_id"] = doc.get("documento_id")
            base["descarga"] = (
                f"Abre/descarga `archivo_url` para entregar al usuario el "
                f"archivo de la proforma ({doc.get('file_ext')})."
            )
            return base
    except Exception:  # noqa: BLE001 - fail-safe
        pass

    return html


@mcp.tool()
def proforma_documento(
    expediente_id: str,
    codigo: str | None = None,
    ttl_minutes: int | None = None,
) -> Any:
    """Entrega el documento PROFORMA YA EXISTENTE del expediente como archivo.

    Busca el documento kind=PROFORMA del expediente (para client_b2b solo
    audience=CLIENT; admin/CEO cualquiera) y devuelve su URL firmada para
    descargar el binario (HTML/PDF) tal como está guardado. Úsala cuando el
    usuario pida "la proforma" de un expediente y ya exista una generada.

    `expediente_id` acepta UUID, EXP-…, o referencia (OC/SAP/proforma).
    Devuelve `{found, documento_id, kind, audience, codigo, file_ext,
    url, expires_at}`. Si no hay documento PROFORMA → `{found:false}` y usa
    `proforma_generar`/`proforma_html` para crear la proforma del sistema.
    `ttl_minutes`: vigencia de la URL (default 15, máx 60)."""
    resolved = _resolve_expediente_id(expediente_id) or expediente_id
    expediente_id = resolved
    if ttl_minutes is not None:
        try:
            ttl_minutes = max(1, min(int(ttl_minutes), 60))
        except (TypeError, ValueError):
            ttl_minutes = 15
    else:
        ttl_minutes = 15

    # Cache corto (60s) por (expediente, codigo): si el agente vuelve a llamar
    # la tool (retry/reconfirmación), responde instantáneo sin re-resolver ni
    # re-mintear — evita la percepción de "intento 2 / tomando tiempo".
    _ck = f"{expediente_id}|{codigo or ''}"
    _now = time.time()
    hit = _PROFORMA_DOC_CACHE.get(_ck)
    if hit and hit[0] > _now:
        return hit[1]
    _r = _proforma_documento_inner(expediente_id, codigo, ttl_minutes)
    # Límite simple del cache (evita crecimiento indefinido con retries).
    if len(_PROFORMA_DOC_CACHE) > 64:
        _PROFORMA_DOC_CACHE.clear()
    _PROFORMA_DOC_CACHE[_ck] = (_now + 60, _r)
    return _r


# Cache en memoria de proforma_documento (limita retries a 1 llamada real/60s).
_PROFORMA_DOC_CACHE: dict[str, tuple] = {}


def _proforma_documento_inner(expediente_id: str, codigo: str | None,
                              ttl_minutes: int) -> Any:
    from .redact import is_client as _is_client_role

    role = _current_role()

    # 1) buscar los documentos PROFORMA del expediente.
    try:
        docs = api.get("documentos/", _params(expediente=expediente_id, limit=50))
        rows = docs.get("results") if isinstance(docs, dict) else docs
        rows = rows if isinstance(rows, list) else []
    except Exception:  # noqa: BLE001
        rows = []

    target = None
    for d in rows:
        if str(d.get("kind") or "").upper() != "PROFORMA":
            continue
        audience = str(d.get("audience") or "").upper()
        if _is_client_role(role) and audience not in ("CLIENT", "CLIENTE"):
            continue
        # Si pidieron un codigo concreto, priorizar ese.
        if codigo:
            if str(d.get("codigo") or "").strip().lower() == str(codigo).strip().lower():
                target = d
                break
            continue
        target = d  # el primero (ordenado por created_at desc del backend)
    if target is None:
        return {
            "found": False,
            "detail": "No hay documento PROFORMA guardado para este expediente. "
                      "Genera la proforma del sistema con proforma_generar o "
                      "proforma_html.",
        }

    did = target.get("id")
    storage_url = target.get("storage_url")
    if not did or not storage_url:
        return {
            "found": False,
            "detail": "El documento PROFORMA existe pero no tiene archivo "
                      "guardado (storage_url vacío). Usa proforma_generar.",
        }

    # 2) URL de descarga directa por HTTPS (funciona para client_b2b: el
    # endpoint /api/storage/download/ es AllowAny y valida el scope del
    # documento por su key UUID; evita el 403 de /storage/signed_url/).
    key = storage_url
    if "download/?key=" in str(key):
        key = str(key).split("download/?key=")[-1]

    download_url = _descarga_link(key)
    return {
        "found": True,
        "documento_id": did,
        "kind": target.get("kind"),
        "audience": target.get("audience"),
        "codigo": target.get("codigo"),
        "file_ext": target.get("file_ext"),
        "file_size_bytes": target.get("file_size_bytes"),
        "url": download_url.get("url"),
        "archivo_key": download_url.get("key"),
        "expires_at": download_url.get("expires_at"),
        "hint": ("Abre/descarga `url` para entregar el HTML/PDF de la proforma "
                 "al usuario como archivo. Si `url` viene vacía, usá "
                 "`artefacto_archivo_descargar` con `archivo_key`."),
    }


@mcp.tool()
def factura_payload(expediente_id: str) -> Any:
    """Devuelve el payload estructurado de la factura comercial del expediente
    (líneas con FOB/landed/dai_rate/ncm, cost_breakdown, totales).
    Acepta UUID, EXP-…, OC, SAP o nº de proforma (####-####)."""
    rid, err = _exp_or_error(expediente_id)
    if err:
        return err
    return _safe_role_read(lambda: api.get(f"expedientes/{rid}/factura-payload/"), "factura_payload", {"expediente_id": rid})


# --- Estados SAP / pipeline -------------------------------------------------
@mcp.tool()
@write_tool
def expediente_avanzar_estado(expediente_id: str, fase_to: str, note: str | None = None, idempotence_token: str | None = None, documento_id: str | None = None, occurred_at: str | None = None) -> Any:
    """Avanza el expediente/SAP a la siguiente fase. `fase_to`: REGISTRO, PRODUCCION,
    PREPARACION, DESPACHO, TRANSITO, EN_DESTINO o CERRADO. Registra un evento inmutable.
    `occurred_at`: ISO-8601 (YYYY-MM-DD o YYYY-MM-DDTHH:MM:SS) de la fecha-hora REAL
    del evento (cargas históricas); si se omite se usa ahora."""
    g = _wguard()
    if g:
        return g
    body = _params(fase_to=fase_to, note=note, idempotence_token=idempotence_token, documento_id=documento_id, occurred_at=occurred_at)
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/transition/", body))


@mcp.tool()
@write_tool
def expediente_envio_backfill(expediente_id: str, tracking: str | None = None, carrier: str | None = None, etd: str | None = None, eta: str | None = None, origen: str | None = None, destino: str | None = None) -> Any:
    """Backfill del ARTEFACTO DE ENVÍO (AWB/BL) del expediente — fuente de verdad.

    Actualiza el campo `field-XXXX` correspondiente (por etiqueta) en el `data`
    del artefacto de envío del nodo del expediente: tracking, carrier, fecha de
    despacho (etd), fecha de arrivo (eta), origen/destino. NO toca la cabecera
    del expediente. Usa esto para cargar las fechas/tracking de los expedientes."""
    g = _wguard()
    if g:
        return g
    body = _params(tracking=tracking, carrier=carrier, etd=etd, eta=eta,
                   origen=origen, destino=destino)
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/envio-backfill/", body))


@mcp.tool()
def expediente_tiempos(expediente_id: str | None = None, freight_mode: str | None = None) -> Any:
    """Tiempos/duraciones de los expedientes.

    Dos modos:
      · Sin `expediente_id`: promedios globales de días por fase (phase-stats),
        opcionalmente por método de envío (`freight_mode`: AIR|SEA). Para un
        client_b2b se filtra a sus empresas (scope); admin/CEO ve todo.
      · Con `expediente_id`: duraciones y fechas por fase de ESE expediente
        (timeline), incluyendo eventos y líneas con sus precios.

    Úsala cuando el usuario pregunte "¿cuánto tarda la producción?", "tiempos
    por fase", "duración del tránsito" o "cronograma de un expediente"."""
    role = _current_role()

    # Modo 1 · duraciones de un expediente puntual (timeline).
    if expediente_id:
        try:
            bundle = api.get("expedientes/timeline-bundle/", {"expedientes": expediente_id})
            items = bundle.get("expedientes") if isinstance(bundle, dict) else bundle
            items = items if isinstance(items, list) else []
            for it in items:
                row = it.get("row") if isinstance(it, dict) else None
                if row and isinstance(row, dict) and str(row.get("id")) == str(expediente_id):
                    payload = it.get("payload") or {}
                    return {
                        "expediente_id": _referencia_expediente(expediente_id) or expediente_id,
                        "phase_durations": it.get("phase_durations"),
                        "eventos": it.get("events"),
                        "lineas": payload.get("lineas"),
                        "operating_company": payload.get("operating_company"),
                    }
        except Exception:  # noqa: BLE001
            pass
        # Fallback: phase-durations + eventos + lineas por separado.
        return {
            "expediente_id": _referencia_expediente(expediente_id) or expediente_id,
            "phase_durations": _safe_role(lambda: api.get(f"expedientes/{expediente_id}/phase-durations/")),
            "eventos": _safe_role(lambda: api.get(f"expedientes/{expediente_id}/events/", _params(limit=200))),
            "lineas": _safe_role(lambda: api.get(f"expedientes/{expediente_id}/lineas/")),
        }

    # Modo 2 · promedios globales (phase-stats), con scope para client_b2b.
    params = {}
    if is_client(role):
        cids = user_client_ids()
        if cids:
            params["client"] = cids[0]
    if freight_mode:
        params["freight_mode"] = freight_mode
    data = _safe_role(lambda: api.get("expedientes/phase-stats/", params))
    return data


@mcp.tool()
def expediente_phase_durations_get(expediente_id: str) -> Any:
    """Lee las fechas/duraciones por fase del expediente."""
    return _safe_role(lambda: api.get(f"expedientes/{expediente_id}/phase-durations/"))


@mcp.tool()
@write_tool
def expediente_phase_durations_set(expediente_id: str, phase_durations: dict) -> Any:
    """Edita las fechas/duraciones por fase (CEO-only). `phase_durations`:
    {FASE: dias | null | {start, end}}, p.ej. {"TRANSITO": {"start":"2026-01-01","end":"2026-01-12"}}."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"expedientes/{expediente_id}/phase-durations/", phase_durations))


@mcp.tool()
def expediente_eventos(expediente_id: str, limit: int = 200) -> Any:
    """Historial de eventos (transiciones) del expediente. Acepta UUID, EXP-…,
    OC, SAP o nº de proforma (####-####)."""
    rid, err = _exp_or_error(expediente_id)
    if err:
        return err
    return _safe_role(lambda: api.get(f"expedientes/{rid}/events/", _params(limit=limit)))


# =========================================================================== #
# D) NODOS
# =========================================================================== #
@mcp.tool()
def nodo_listar(tipo: str | None = None, pais: str | None = None, status: str | None = None, q: str | None = None, limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista nodos (almacenes/oficinas/hubs). Filtros: tipo, pais (ISO-2), status, q.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    return _project(campos, _safe_role(lambda: api.get("nodos/", _params(tipo=tipo, pais=pais, status=status, q=q, limit=lim, offset=off))))


@mcp.tool()
def nodo_obtener(nodo_id: str, campos: str | None = None) -> Any:
    """Detalle de un nodo. `campos`: lista separada por comas para proyectar."""
    return _project(campos, _safe_role(lambda: api.get(f"nodos/{nodo_id}/")))


@mcp.tool()
@write_tool
def nodo_crear(datos: dict) -> Any:
    """Crea un nodo. `datos`: codigo, nombre, tipo (HQ/OFICINA/ALMACEN/HUB), pais_iso2,
    ciudad, direccion, responsable_id, capacidad_m2, operating_company_id, capabilities, status."""
    g = _wguard()
    if g:
        return g
    _verr = validate_nodo_datos(datos)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Revisa la lista de campos permitidos de nodo_crear."}
    return _safe_role(lambda: api.post("nodos/", datos))


@mcp.tool()
@write_tool
def nodo_editar(nodo_id: str, cambios: dict) -> Any:
    """Edita un nodo (PATCH parcial)."""
    g = _wguard()
    if g:
        return g
    _verr = validate_nodo_cambios(cambios)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de nodo (ej. nombre, status)."}
    return _safe_role(lambda: api.patch(f"nodos/{nodo_id}/", cambios))


@mcp.tool()
def nodo_artefactos_listar(nodo_id: str, template_id: int | None = None, limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista los artefactos (Builder) registrados en un nodo.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    data = _safe_role(lambda: api.get(f"nodos/{nodo_id}/builder-artifacts/", _params(template_id=template_id, limit=lim, offset=off)))
    # Ola 3.8 · el client_b2b solo ve artefactos publicados; admin/CEO ve todos.
    return _project(campos, filter_artefactos_for_role(data, _current_role()))


@mcp.tool()
@write_tool
def nodo_artefacto_crear(nodo_id: str, template_id: int, template_title: str, data: dict, structure_snapshot: dict | None = None, lines: list | None = None) -> Any:
    """Agrega un artefacto del Builder a un nodo (AWB/BL, factura comercial, packing, etc.).

    Primero lee la estructura con `builder_template_obtener(template_id)` (devuelve
    `structure_json` con los campos: id, type, label). `data` se indexa por **field.id**
    (ej. "field-0072") con estos valores según `type`:
      - text/textarea/code/date → string  (date = "YYYY-MM-DD")
      - number → número
      - select/radio → el **label** de la opción (ej. "awb", "aéreo", "USD"), NO el id
      - checkbox → booleano
      - file → objeto {"key": <key de storage_subir_archivo>, "url": "/api/storage/download/?key=<urlenc>",
                       "name": <archivo>, "mime": <content_type>, "size": <size>}
    `structure_snapshot` = el `structure_json` del template tal cual.
    `lines` = alcance [{expediente_id, producto_id, talla, qty}] (de
    `/api/nodos/{id}/builder-artifacts/available-lines/`)."""
    g = _wguard()
    if g:
        return g
    body = _params(template_id=template_id, template_title=template_title, data=data,
                   structure_snapshot=structure_snapshot, lines=lines)
    return _safe_role(lambda: api.post(f"nodos/{nodo_id}/builder-artifacts/", body))


# Ola 2 · 2.19 — editar/publicar artefactos del Builder.
# El backend ya expone PATCH en /nodos/{nodo}/builder-artifacts/{id}/ con los
# campos `data`, `structure_snapshot` y `publicado` (visibilidad cliente B2B).

@mcp.tool()
@write_tool
def artefacto_editar(nodo_id: str, artifact_id: str, cambios: dict) -> Any:
    """Edita un artefacto del Builder de un nodo (PATCH parcial).

    `cambios` admite un subconjunto de: `data` (valores por field.id),
    `structure_snapshot` (snapshot del template) y `lines`. Para el flag de
    visibilidad cliente usa `artefacto_publicar`. Devuelve el artefacto completo
    con líneas."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.patch(f"nodos/{nodo_id}/builder-artifacts/{artifact_id}/", cambios))


@mcp.tool()
@write_tool
def artefacto_publicar(nodo_id: str, artifact_id: str, publicado: bool = True) -> Any:
    """Publica/despublica la visibilidad cliente B2B de un artefacto del Builder.

    Con `publicado=true` el artefacto se vuelve visible para clientes (roles
    client_b2b) en el nodo; con `false` queda solo visible internamente.
    Devuelve el artefacto actualizado. Es un PATCH del campo `publicado`."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.patch(f"nodos/{nodo_id}/builder-artifacts/{artifact_id}/", {"publicado": bool(publicado)}))


# =========================================================================== #
# E) INVENTARIO / RECEPCIÓN
# =========================================================================== #
@mcp.tool()
def stock_listar(nodo: str | None = None, producto: str | None = None, solo_disponible: bool | None = None, limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista stock por nodo/producto. `solo_disponible`: solo filas con cantidad>0.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    params = _params(nodo=nodo, producto=producto, limit=lim, offset=off)
    if solo_disponible:
        params["solo_disponible"] = 1
    return _project(campos, _safe_role(lambda: api.get("stock/", params)))


@mcp.tool()
def inventario_saldos_por_expediente(expediente_ids: list, nodo_id: str | None = None) -> Any:
    """Saldos pendientes de asignar por expediente. `expediente_ids`: lista de UUIDs (requerido)."""
    csv = ",".join(expediente_ids)
    return _safe_role_read(lambda: api.get("inventario/saldos-por-expediente/", _params(expediente_ids=csv, nodo_id=nodo_id)), "inventario_saldos_por_expediente")


@mcp.tool()
def inventario_expedientes_con_pendiente() -> Any:
    """Devuelve los expediente_ids que tienen cantidades pendientes de recibir."""
    return _safe_role(lambda: api.get("inventario/expedientes-with-pending/"))


@mcp.tool()
def inventario_lineas_en_nodo(nodo_id: str, expediente_ids: list | None = None) -> Any:
    """Líneas (SKU/talla/cantidad disponible + precios duales) presentes en un nodo,
    base para crear una transferencia. `expediente_ids`: opcional, acota."""
    params = {}
    if expediente_ids:
        params["expediente_ids"] = ",".join(expediente_ids)
    return _safe_role(lambda: api.get(f"inventario/nodos/{nodo_id}/lineas-en-nodo/", params))


@mcp.tool()
@write_tool
def recepcion_crear(items: list, cost_lines: list | None = None, recepcion_id: str | None = None) -> Any:
    """Crea una recepción en un nodo asignando productos de expedientes (bulk).

    `items`: [{expediente_id, producto_id, talla, qty_asignada, nodo_id, notas?}].
    `cost_lines`: opcional (paso 3 costos): [{kind, label?, amount, currency, fx_to_usd,
      source, scope}] donde scope = {"applies_to_all": true} o {"applies_to_all": false,
      "expediente_ids":[...], "lines":[{expediente_id,producto_id,talla}]}.
    Los costos se prorratean por unidad y 'viajan' al transferir."""
    g = _wguard()
    if g:
        return g
    _cerr = validate_cost_lines(cost_lines)
    if _cerr:
        return {"error": True, "detail": _cerr}
    body = _params(items=items, cost_lines=cost_lines, recepcion_id=recepcion_id)
    return _safe_role(lambda: api.post("inventario/nodo-assignments/bulk/", body))


@mcp.tool()
@write_tool
def inventario_transferir_asignaciones(origin_nodo_id: str, destination_nodo_id: str, items: list, transferencia_id: str | None = None) -> Any:
    """Mueve asignaciones de stock de un nodo a otro. `items`: [{expediente_id, producto_id, talla, qty}].
    `transferencia_id`: opcional, para enlazar el movimiento físico."""
    g = _wguard()
    if g:
        return g
    body = _params(origin_nodo_id=origin_nodo_id, destination_nodo_id=destination_nodo_id, items=items, transferencia_id=transferencia_id)
    return _safe_role(lambda: api.post("inventario/nodo-assignments/transfer/", body))


@mcp.tool()
def inventario_artefactos_expediente(expediente_id: str) -> Any:
    """Lista los documentos de envío de un expediente: BL/AWB (conocimiento de
    embarque), Packing List, Factura Comercial, Certificado de Origen y demás
    artefactos del Builder. Úsala cuando el usuario pida 'el BL', 'packing',
    'factura', 'certificado' o documentos de embarque/exportación de un
    expediente (no confundir con `documento_listar`, que es otra capa).
    `expediente_id` acepta el UUID interno, el código EXP-…, o la referencia del
    cliente (OC/SAP/proforma) — el MCP resuelve internamente.
    Para un client_b2b solo devuelve los que tienen `publicado=True`.
    Cada artefacto incluye `archivo_url` (descarga directa del binario adjunto,
    ej. el PDF del Packing List) cuando el artefacto tiene un campo file en su
    detalle — así el usuario puede descargar/guardar el documento real."""
    resolved = _resolve_expediente_id(expediente_id) or expediente_id
    expediente_id = resolved
    data = _safe_role_read(lambda: api.get(f"inventario/expedientes/{expediente_id}/artifacts/"), "inventario_artefactos_expediente")
    # Ola 3.8 · el client_b2b solo ve artefactos publicados; admin/CEO ve todos.
    data = filter_artefactos_for_role(data, _current_role())
    # Fix 2026-08-19 · adjuntar archivo descargable a cada artefacto.
    return _attach_artefacto_files(data, _current_role())


@mcp.tool()
def expediente_documentos_completos(
    expediente_id: str,
    oc: str | None = None,
    q: str | None = None,
    limit: int | None = None,
    offset: int | None = None,
    campos: str | None = None,
) -> Any:
    """Busca TODOS los documentos de un expediente en una sola llamada, tanto la
    capa de `documentos` (OC, proformas, SAP, facturas) como la capa de
    `artefactos` del Builder (BL/AWB, Packing List, Factura Comercial,
    Certificado de Origen).

    Úsala cuando el usuario pida 'documentos', 'el BL', 'conocimiento de
    embarque', 'packing list', 'factura comercial', 'certificado de origen',
    'proforma', 'OC' o cualquier documento/artefacto de un expediente — así
    encuentra el documento esté en la capa que esté.

    Devuelve `{documentos: [...], artefactos: [...]}`. `q` filtra por texto
    (código/título). Para un client_b2b los documentos se limitan a audience=CLIENT
    (OC/PROFORMA/FACTURA del cliente) y los artefactos a los `publicado=True`."""
    resolved = _resolve_expediente_id(expediente_id)
    if not resolved:
        return _exp_or_error(expediente_id)[1]
    ocs_ref = expediente_id  # referencia legible con la que el caller encadenó
    expediente_id = resolved
    lim, off = _paging(limit, offset)

    # Capa 1 · documentos (/api/documentos/). El backend ya aplica scoping por
    # audiencia y expediente; aquí reforzamos con el filtro de rol.
    docs_data = _safe_role(lambda: api.get("documentos/", _params(expediente=expediente_id, oc=oc, limit=lim, offset=off)))
    docs_rows = docs_data.get("results") if isinstance(docs_data, dict) else docs_data
    docs = docs_rows if isinstance(docs_rows, list) else []
    docs = filter_documentos_for_role(docs, _current_role())
    # Fix 2026-08-19 · oculta UUIDs internos (expediente_id/oc_id) al client.
    docs = _saneo_documentos(docs, _current_role(), _referencia_expediente(ocs_ref))

    # Capa 2 · artefactos del Builder (/api/inventario/expedientes/{id}/artifacts/).
    arts = []
    try:
        arts_data = _safe_role_read(
            lambda: api.get(f"inventario/expedientes/{expediente_id}/artifacts/"),
            "inventario_artefactos_expediente",
        )
        arts_rows = arts_data.get("results") if isinstance(arts_data, dict) else arts_data
        arts = arts_rows if isinstance(arts_rows, list) else []
        arts = filter_artefactos_for_role(arts, _current_role())
    except Exception:  # noqa: BLE001 - fallback: solo documentos
        arts = []

    # Filtro de texto opcional sobre ambas capas (código, título, kind, doc_type).
    if q:
        qq = (q or "").strip().lower()
        docs = [d for d in docs if qq in str(d.get("codigo") or "").lower()
                or qq in str(d.get("kind") or "").lower()]
        arts = [a for a in arts if qq in str(a.get("template_title") or "").lower()
                or qq in str(a.get("doc_type") or "").lower()
                or qq in str(a.get("codigo") or "").lower()]

    # El `expediente_id` de la respuesta: para client_b2b no se expone el UUID;
    # se reemplaza por la referencia legible (OC/SAP) con la que encadenó.
    from .redact import is_client as _is_client_role

    _role = _current_role()
    if _is_client_role(_role):
        exp_ref = None
        for d in docs:
            if d.get("codigo"):
                exp_ref = d.get("codigo")
                break
        if not exp_ref:
            for d in docs:
                if d.get("kind") == "OC" and d.get("codigo"):
                    exp_ref = d.get("codigo")
                    break
        return {
            "expediente_id": exp_ref or (ocs_ref or expediente_id),
            "documentos": _project(campos, docs) if campos else docs,
            "artefactos": _project(campos, arts) if campos else arts,
            "total_documentos": len(docs),
            "total_artefactos": len(arts),
        }

    return {
        "expediente_referencia": _referencia_expediente(ocs_ref) or expediente_id,
        "documentos": _project(campos, docs) if campos else docs,
        "artefactos": _project(campos, arts) if campos else arts,
        "total_documentos": len(docs),
        "total_artefactos": len(arts),
    }


# =========================================================================== #
# F) TRANSFERENCIAS (MOVIMIENTOS)
# =========================================================================== #
@mcp.tool()
def transferencia_listar(origen: str | None = None, destino: str | None = None, estado: str | None = None, legal_context: str | None = None, q: str | None = None, limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista movimientos/transferencias. Filtros: origen, destino (UUID nodo),
    estado (PLANNED/APPROVED/IN_TRANSIT/RECEIVED/RECONCILED/CLOSED/CANCELLED),
    legal_context (INTERNAL/NATIONALIZATION/EXPORT/DISTRIBUTION/CONSIGNMENT), q.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    return _project(campos, _safe_role(lambda: api.get("transferencias/", _params(origen=origen, destino=destino, estado=estado, legal_context=legal_context, q=q, limit=lim, offset=off))))


@mcp.tool()
def transferencia_obtener(transferencia_id: str, campos: str | None = None) -> Any:
    """Detalle de un movimiento (acepta UUID o código TRF-...), con líneas, eventos,
    documentos y cost_lines. `campos`: lista separada por comas para proyectar."""
    return _project(campos, _safe_role_read(lambda: api.get(f"transferencias/{transferencia_id}/"), "transferencia_obtener", {"transferencia_id": transferencia_id}))


@mcp.tool()
@write_tool
def transferencia_crear(
    origen_id: str,
    destino_id: str,
    legal_context: str = "INTERNAL",
    lineas: list | None = None,
    cost_lines: list | None = None,
    ref_tracking: str | None = None,
    context_data: dict | None = None,
    notes: str | None = None,
    idempotency_key: str | None = None,
) -> Any:
    """Crea un movimiento entre nodos. `origen_id`/`destino_id`: UUID de nodos.
    `legal_context`: INTERNAL/NATIONALIZATION/EXPORT/DISTRIBUTION/CONSIGNMENT.
    `lineas`: [{producto_id, sku, size, qty_transfer, unit_cost, unit_value}].
    `cost_lines`: costos DUA iniciales (ver transfer_costo_agregar).
    `context_data`: metadata legal (p.ej. bl_awb_number, dua_number, transfer_pricing_amount).
    `idempotency_key`: token opcional para que reintentos tras timeout NO dupliquen
    el movimiento (Ola 2 · 2.20); reutilízalo al reintentar el MISMO movimiento."""
    g = _wguard()
    if g:
        return g
    _cerr = validate_cost_lines(cost_lines)
    if _cerr:
        return {"error": True, "detail": _cerr}
    body = _params(origen_id=origen_id, destino_id=destino_id, legal_context=legal_context,
                   lineas=lineas, cost_lines=cost_lines, ref_tracking=ref_tracking,
                   context_data=context_data, notes=notes, idempotency_key=idempotency_key)
    return _safe_role(lambda: api.post("transferencias/", body))


@write_tool
def _transfer_action(transferencia_id: str, action: str, body: dict | None = None):
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"transferencias/{transferencia_id}/{action}/", body or {}))


@mcp.tool()
def transferencia_avanzar(transferencia_id: str, notes: str | None = None) -> Any:
    """Avanza el movimiento al siguiente estado legal (advance)."""
    return _transfer_action(transferencia_id, "advance", _params(notes=notes))


@mcp.tool()
def transferencia_aprobar(transferencia_id: str, notes: str | None = None) -> Any:
    """Aprueba el movimiento (PLANNED→APPROVED)."""
    return _transfer_action(transferencia_id, "approve", _params(notes=notes))


@mcp.tool()
def transferencia_despachar(transferencia_id: str, notes: str | None = None) -> Any:
    """Marca el movimiento como despachado (APPROVED→IN_TRANSIT, descuenta stock origen).
    La ETA, fecha de despacho y tracking BL/AWB se setean con transferencia_editar."""
    return _transfer_action(transferencia_id, "dispatch", _params(notes=notes))


@mcp.tool()
@write_tool
def transferencia_editar(transferencia_id: str, cambios: dict) -> Any:
    """Edita campos del movimiento (PATCH): eta, dispatched_at, received_at, ref_tracking,
    value_usd, notes, context_data (AWB/BL van en context_data: bl_awb_number/awb_bl_number)."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de transferencia", allowed_keys=_TRANSFERENCIA_KEYS)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía solo campos conocidos de transferencia (ej. eta, notes, value_usd)."}
    return _safe_role(lambda: api.patch(f"transferencias/{transferencia_id}/", cambios))


@mcp.tool()
def transferencia_recibir(transferencia_id: str, lineas: list, received_at: str | None = None, received_by_name: str | None = None) -> Any:
    """Recibe el movimiento en destino. `lineas`: [{id (linea_id), qty_received}].
    Decide RECEIVED o DISCREPANCY según cantidades."""
    g = _wguard()
    if g:
        return g
    body = _params(lineas=lineas, received_at=received_at, received_by_name=received_by_name)
    return _transfer_action(transferencia_id, "receive", body)


@mcp.tool()
def transferencia_conciliar(transferencia_id: str, reconciled_by_id: str | None = None, reconciled_note: str | None = None, exception_document_id: str | None = None, gap_justification: str | None = None) -> Any:
    """Concilia el movimiento (RECEIVED→RECONCILED). Si hay discrepancia exige
    reconciled_by_id y (exception_document_id o gap_justification)."""
    body = _params(reconciled_by_id=reconciled_by_id, reconciled_note=reconciled_note,
                   exception_document_id=exception_document_id, gap_justification=gap_justification)
    return _transfer_action(transferencia_id, "reconcile", body)


@mcp.tool()
def transferencia_cerrar(transferencia_id: str) -> Any:
    """Cierra el movimiento (→CLOSED)."""
    return _transfer_action(transferencia_id, "close")


@mcp.tool()
def transferencia_cancelar(transferencia_id: str, notes: str | None = None) -> Any:
    """Cancela el movimiento (→CANCELLED, revierte efectos de inventario)."""
    return _transfer_action(transferencia_id, "cancel", _params(notes=notes))


# --- Costos / impuestos / gastos del movimiento -----------------------------
@mcp.tool()
def transfer_costos_listar(transferencia_id: str, campos: str | None = None) -> Any:
    """Lista las líneas de costo (DUA/impuestos/gastos) de un movimiento.
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role_read(lambda: api.get(f"transferencias/{transferencia_id}/cost-lines/"), "transfer_costos_listar"))


@mcp.tool()
@write_tool
def transfer_costo_agregar(
    transferencia_id: str,
    kind: str,
    amount: float,
    label: str | None = None,
    currency: str = "USD",
    fx_to_usd: float = 1.0,
    price_view: str = "MWT",
    scope_json: dict | None = None,
    source: str = "MANUAL",
    document_id: str | None = None,
    notes: str | None = None,
) -> Any:
    """Agrega un costo/impuesto/gasto al movimiento (tabla COSTOS INCREMENTALES).

    `kind`: DAI, IVA, ALMACENAJE, AGENCIAMIENTO, MANIPULEO, FLETE, SEGURO,
      CONSOLIDACION, PROCOMER, LEY_6946, TIMBRE_ARCHIVO, TIMBRE_AGENTES,
      TIMBRE_CONTADORES, OTRO. Para un impuesto custom usa kind=OTRO o el fiscal que aplique.
    `amount` + `fx_to_usd`: monto y conversión a USD.
    `price_view`: MWT (liquidación interna, CEO) o CLIENT (vista cliente).
    `scope_json`: a qué aplica — null/{"applies_to_all":true} = todo el batch, o
      {"applies_to_all":false, "expediente_ids":[...], "lines":[{expediente_id,producto_id,talla}]}.
      `transfer_liquidar` ya HONRA el scope (prorratea solo a esas líneas — DAI por NCM).
    `kind="IVA"`: la liquidación lo EXCLUYE del landed (crédito fiscal acreditable); no infla el costo.
    """
    g = _wguard()
    if g:
        return g
    if kind is None or str(kind).strip().upper() not in {
            "DAI", "IVA", "ALMACENAJE", "AGENCIAMIENTO", "MANIPULEO", "FLETE", "SEGURO",
            "CONSOLIDACION", "PROCOMER", "LEY_6946", "TIMBRE_ARCHIVO", "TIMBRE_AGENTES",
            "TIMBRE_CONTADORES", "OTRO"}:
        return {"error": True, "detail": f"kind inválido '{kind}'. Válidos: DAI, IVA, ALMACENAJE, AGENCIAMIENTO, MANIPULEO, FLETE, SEGURO, CONSOLIDACION, PROCOMER, LEY_6946, TIMBRE_ARCHIVO, TIMBRE_AGENTES, TIMBRE_CONTADORES, OTRO."}
    if amount is None or float(amount) <= 0:
        return {"error": True, "detail": "amount debe ser > 0."}
    if scope_json:
        scope_json = dict(scope_json)
        if scope_json.get("applies_to_all") in (False, 0, "false", "False"):
            scope_json["applies_to_all"] = False
        elif not scope_json.get("lines") and not scope_json.get("expediente_ids"):
            scope_json.setdefault("applies_to_all", True)
    body = _params(kind=kind, amount=amount, label=label, currency=currency, fx_to_usd=fx_to_usd,
                   price_view=price_view, scope_json=scope_json, source=source, document_id=document_id, notes=notes)
    return _safe_role(lambda: api.post(f"transferencias/{transferencia_id}/cost-lines/", body))


@mcp.tool()
@write_tool
def transfer_costo_editar(transferencia_id: str, cost_id: str, cambios: dict) -> Any:
    """Edita una línea de costo del movimiento (PATCH parcial)."""
    g = _wguard()
    if g:
        return g
    _verr = validate_cambios(cambios, label="cambios de línea de costo", allow_empty=False)
    if _verr:
        return {"error": True, "detail": _verr, "hint": "Envía al menos un campo (kind, amount, label, currency…)."}
    return _safe_role(lambda: api.patch(f"transferencias/{transferencia_id}/cost-lines/{cost_id}/", cambios))


@mcp.tool()
@write_tool
def transfer_costo_eliminar(transferencia_id: str, cost_id: str) -> Any:
    """Elimina (soft) una línea de costo del movimiento."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.delete(f"transferencias/{transferencia_id}/cost-lines/{cost_id}/"))


@mcp.tool()
@write_tool
def transfer_artefacto_crear(transferencia_id: str, template_id: int, template_title: str, data: dict, structure_snapshot: dict | None = None, lines: list | None = None) -> Any:
    """Agrega un artefacto del Builder (AWB/BL, factura, etc.) a un movimiento.
    Mismo formato de `data` (indexado por field.id; ver `nodo_artefacto_crear`),
    `structure_snapshot` = structure_json, y `lines` [{expediente_id, producto_id, talla, qty}]."""
    g = _wguard()
    if g:
        return g
    body = _params(template_id=template_id, template_title=template_title, data=data,
                   structure_snapshot=structure_snapshot, lines=lines)
    return _safe_role(lambda: api.post(f"transferencias/{transferencia_id}/builder-artifacts/", body))


# --- Landed cost / factura / remisión ---------------------------------------
@mcp.tool()
def transfer_liquidacion_preview(transferencia_id: str, campos: str | None = None) -> Any:
    """Preview del landed cost (no persiste): FOB, costos extra, costo aterrizado por línea.
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role_read(lambda: api.get(f"transferencias/{transferencia_id}/liquidation_report/"), "transfer_liquidacion_preview"))


@mcp.tool()
@write_tool
def transfer_liquidar(transferencia_id: str, method: str = "BY_VALUE") -> Any:
    """Liquida y persiste el landed cost. `method`: BY_VALUE (default), BY_QUANTITY o BY_VOLUME.
    El motor **excluye el IVA** del landed (crédito fiscal acreditable; va aparte en
    `summary.extra_costs_iva_usd`) y **aplica `scope_json`**: cada costo se prorratea SOLO entre
    sus líneas (DAI por NCM, etc.). Los costos `applies_to_all` se reparten globalmente como siempre."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"transferencias/{transferencia_id}/liquidate/", {"method": method}))


@mcp.tool()
def transfer_factura_payload(transferencia_id: str) -> Any:
    """Payload estructurado para generar la factura/remisión interna del movimiento
    (líneas, cost_breakdown, totales, operating_company, transfer_pricing)."""
    return _safe_role_read(lambda: api.get(f"transferencias/{transferencia_id}/invoice_payload/"), "transfer_factura_payload")


@mcp.tool()
def transfer_notas_listar(transferencia_id: str) -> Any:
    """Lista las notas del movimiento."""
    return _safe_role(lambda: api.get(f"transferencias/{transferencia_id}/notes/"))


@mcp.tool()
@write_tool
def transfer_nota_crear(transferencia_id: str, text: str, actor_name: str | None = None) -> Any:
    """Agrega una nota al movimiento."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"transferencias/{transferencia_id}/notes/", _params(text=text, actor_name=actor_name)))


# =========================================================================== #
# G) PAGOS (FINANCE)
# =========================================================================== #
@mcp.tool()
def pago_applicables(
    type: str,
    expediente: str | None = None,
    nodo_id: str | None = None,
    transferencia_id: str | None = None,
    oc_id: str | None = None,
    include_paid: bool | None = None,
) -> Any:
    """Lista los conceptos pagables. `type`: PROFORMA, FACTURA, COSTO o PRODUCTO.
    Para PROFORMA/FACTURA pasa `expediente`. Para COSTO/PRODUCTO acota con nodo_id,
    transferencia_id u oc_id. Devuelve los `applicable_id` para usar en pago_registrar."""
    params = _params(type=type, expediente=expediente, nodo_id=nodo_id,
                     transferencia_id=transferencia_id, oc_id=oc_id)
    if include_paid:
        params["include_paid"] = 1
    return _safe_role(lambda: api.get("finance/payments/applicables/", params))


@mcp.tool()
def pago_listar(expediente_id: str | None = None, estado: str | None = None, transferencia_id: str | None = None, q: str | None = None, limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista pagos. Filtros: expediente_id, estado (PENDIENTE_AI/CONFIRMADO_AI/NEEDS_REVIEW/
    CONFIRMADO_HUMANO/RECHAZADO/REVERTIDO), transferencia_id, q.
    `limit`/`offset`: paginación (default limit=50, máx 200).
    `campos`: lista separada por comas para proyectar solo esos atributos (Ola 2 · 2.17)."""
    lim, off = _paging(limit, offset)
    return _project(campos, _safe_role(lambda: api.get("finance/payments/", _params(expediente_id=expediente_id, estado=estado, transferencia_id=transferencia_id, q=q, limit=lim, offset=off))))


@mcp.tool()
def pago_obtener(pago_id: str, campos: str | None = None) -> Any:
    """Detalle de un pago, incluyendo aplicaciones, evidencia y veredicto IA.
    `campos`: lista separada por comas para proyectar solo esos atributos."""
    return _project(campos, _safe_role_read(lambda: api.get(f"finance/payments/{pago_id}/"), "pago_obtener", {"pago_id": pago_id}))


@mcp.tool()
@write_tool
def pago_dry_run(expediente_id: str, monto: float, direction: str, aplicaciones: list, counterparty_type: str | None = None, counterparty_id: str | None = None) -> Any:
    """Simula un pago sin persistir: valida y previsualiza el efecto sobre el crédito.
    `direction`: IN (entrante, cliente→MWT) u OUT (saliente, MWT→proveedor).
    Aunque no persiste, ejecuta POST, así que en modo readonly queda bloqueada
    (guard estructural @write_tool)."""
    body = _params(expediente_id=expediente_id, monto=monto, direction=direction,
                   aplicaciones=aplicaciones, counterparty_type=counterparty_type, counterparty_id=counterparty_id)
    return _safe_role(lambda: api.post("finance/payments/dry-run/", body))


@mcp.tool()
@write_tool
def pago_registrar(
    expediente_id: str,
    monto: float,
    moneda: str,
    fecha: str,
    metodo: str,
    tipo_pago: str,
    referencia: str,
    aplicaciones: list,
    notas: str | None = None,
    file_path: str | None = None,
    event_id: str | None = None,
    idempotency_key: str | None = None,
) -> Any:
    """Registra un pago (entrante o saliente). Queda en estado borrador (PENDIENTE_AI/
    NEEDS_REVIEW) y NO afecta saldos ni crédito hasta conciliar (ver pago_conciliar).
    `idempotency_key`: token opcional para que reintentos tras timeout NO registren
    el mismo pago dos veces (Ola 2 · 2.20); reutilízalo al reintentar el MISMO pago.

    - `metodo`: TRANSFERENCIA_BANCARIA o NOTA_CREDITO.
    - `tipo_pago`: PARCIAL o COMPLETO. `referencia`: nº de referencia (3-64 chars).
    - `aplicaciones`: [{applicable_type: COSTO|PRODUCTO|PROFORMA|FACTURA, applicable_id,
        applicable_code?, cantidad_producto? (solo PRODUCTO), monto_aplicado}].
      Usa pago_applicables para obtener los applicable_id (sku/talla/cantidad para PRODUCTO).
    - `file_path`: comprobante opcional (pdf/png/jpg/webp ≤10MB).
    """
    g = _wguard()
    if g:
        return g
    _aerr = validate_aplicaciones(aplicaciones)
    if _aerr:
        return {"error": True, "detail": _aerr}
    data = _params(expediente_id=expediente_id, monto=monto, moneda=moneda, fecha=fecha,
                   metodo=metodo, tipo_pago=tipo_pago, referencia=referencia,
                   aplicaciones=aplicaciones, notas=notas, event_id=event_id,
                   idempotency_key=idempotency_key)
    return _safe_role(lambda: api.post_multipart("finance/payments/", data, file_path, file_field="evidencia"))


@mcp.tool()
@write_tool
def pago_conciliar(pago_id: str, bank_reference: str | None = None) -> Any:
    """Concilia un pago (botón CONCILIAR): pasa a CONFIRMADO_HUMANO y recién aquí
    impacta saldos y libera crédito. Es la acción que 'aplica' el pago."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.patch(f"finance/payments/{pago_id}/reconcile/", _params(bank_reference=bank_reference)))


@mcp.tool()
@write_tool
def pago_liberar_credito(pago_id: str) -> Any:
    """Libera el crédito de un pago (CEO-only)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.patch(f"finance/payments/{pago_id}/release-credit/", {}))


@mcp.tool()
@write_tool
def pago_rechazar(pago_id: str, rejection_reason: str, rejection_comment: str | None = None) -> Any:
    """Rechaza un pago (CEO-only). `rejection_reason`: REF_ERRONEA, MONTO_NO_COINCIDE,
    DUPLICADO, COMPROBANTE_INVALIDO, FUERA_DE_PLAZO, CONTRAPARTE_INCORRECTA, OTRO
    (comentario obligatorio si OTRO)."""
    g = _wguard()
    if g:
        return g
    body = _params(rejection_reason=rejection_reason, rejection_comment=rejection_comment, confirm_reversal=True)
    return _safe_role(lambda: api.patch(f"finance/payments/{pago_id}/reject/", body))


# =========================================================================== #
# FINANZAS — KPIs, comisiones, margen y devengo (CEO/Admin, solo lectura).
#    Endpoints backend: /api/finanzas/overview|comisiones|commission-by-month|
#    margin-scatter|cliente/<uuid>. Calculan "al vuelo": commission_rate,
#    delta_total, commission_amount, margen_pct, devengo_estado (SPEC_FINANZAS_v1).
# =========================================================================== #
@mcp.tool()
def finanzas_overview() -> Any:
    """KPIs hero de finanzas + top-20 expedientes con comisión/margen/devengo.
    Devuelve `kpis` (comision_total_devengable, comision_devengada, comision_pendiente,
    comision_proyectada, margen_total_usd, margen_pct_ponderado, expedientes_count,
    expedientes_sin_tasa_count) e `items` (por expediente: commission_rate, total_client,
    total_mwt, delta_total, commission_amount, margen_pct, forma_pago, credit_days,
    shipment_date, eta, fecha_devengo_esperada, devengo_estado, lines_count, total_qty,
    fecha_facturada, mes_pago_aproximado). Solo CEO/Admin (403 si no)."""
    return _safe_role_read(lambda: api.get("finanzas/overview/"), "finanzas_overview")


@mcp.tool()
def finanzas_comisiones(client_id: str | None = None, estado_devengo: str | None = None) -> Any:
    """Lista de expedientes con cálculos de comisión/margen/devengo.
    `client_id`: UUID del cliente para filtrar (ej. SONEPAR).
    `estado_devengo`: DEVENGADA | DEVENGABLE | VENCIDA | PROYECTADA.
    Cada item incluye: display_id, codigo, proforma_codigo, commission_rate,
    total_client, total_mwt, delta_total, commission_amount, margen_pct, forma_pago,
    credit_days, shipment_date, eta, fecha_devengo_esperada, devengo_estado,
    lines_count, total_qty, fecha_facturada, mes_pago_aproximado. Solo CEO/Admin."""
    return _safe_role_read(lambda: api.get("finanzas/comisiones/",
                                           _params(client_id=client_id, estado_devengo=estado_devengo)),
                           "finanzas_comisiones")


@mcp.tool()
def finanzas_commission_by_month() -> Any:
    """Comisión y delta total agrupados por mes de pago aproximado.
    Devuelve `results`: [{month, month_label, commission_usd, delta_total_usd,
    expedientes_count}]. Solo CEO/Admin."""
    return _safe_role_read(lambda: api.get("finanzas/commission-by-month/"), "finanzas_commission_by_month")


@mcp.tool()
def finanzas_margin_scatter() -> Any:
    """Puntos margen proyectado vs real por expediente (gráfica de dispersión).
    Devuelve `points`: [{id, label (PF · Cliente), projected, real, value}].
    Solo CEO/Admin."""
    return _safe_role_read(lambda: api.get("finanzas/margin-scatter/"), "finanzas_margin_scatter")


@mcp.tool()
def finanzas_cliente(client_id: str) -> Any:
    """Perfil financiero de un cliente: KPIs de su cartera de expedientes
    (comisión, margen, devengo) + detalle. Solo CEO/Admin."""
    return _safe_role_read(lambda: api.get(f"finanzas/cliente/{client_id}/"), "finanzas_cliente")


@mcp.tool()
def ceo_radiografia(window_days: int = 21) -> Any:
    """Portada CEO (Etapa 5): correos que requieren respuesta, borradores por revisar,
    próximas salidas de producción (fechas publicadas dentro de `window_days`, con su
    certeza RECONFIRMADA/POR_RECONFIRMAR/CAMBIO), expedientes sin fecha y bloqueos
    (cambios de fecha y tareas en revisión). Solo CEO/Admin.
    No incluye 'saldo disponible' (fuente del saldo inicial aún no definida)."""
    return _safe_role_read(lambda: api.get("finanzas/radiografia/",
                                           _params(window_days=window_days)),
                           "ceo_radiografia")


# =========================================================================== #
# PORTAL CLIENTE — embarques (Etapa 5). Misma lectura que el portal web.
# =========================================================================== #
@mcp.tool()
def portal_embarques(limit: int | None = None, offset: int | None = None) -> Any:
    """Portal cliente (Etapa 5): embarques de las empresas del usuario del token.
    Devuelve cantidades (pedido / en producción / listas / embarcadas / entregadas),
    fechas publicadas (estimada/confirmada + cuándo se actualizaron) y el próximo
    hito. Respeta el scope del token: un cliente ve solo lo suyo; admin ve todo."""
    return _safe_role_read(lambda: api.get("portal/mis_embarques/",
                                           _params(limit=limit, offset=offset)),
                           "portal_embarques")


@mcp.tool()
def portal_embarque(expediente_id: str) -> Any:
    """Detalle de un embarque (portal cliente): cantidades del funnel, fechas,
    salidas con destino y AWB/BL, y documentos vigentes. Sin datos internos."""
    return _safe_role_read(lambda: api.get("portal/embarque/",
                                           _params(id=expediente_id)),
                           "portal_embarque")


@mcp.tool()
def finanzas_comisiones_por_marca() -> Any:
    """Etapa 5: comisión por MARCA, separada en proyectada/pendiente/devengada,
    con la ventana de pago 10–20 del mes siguiente al pago del cliente. CEO/Admin."""
    return _safe_role_read(lambda: api.get("finanzas/comisiones-por-marca/"),
                           "finanzas_comisiones_por_marca")


@mcp.tool()
def finanzas_flujo(dias: int = 90) -> Any:
    """Etapa 5: flujo NETO proyectado (entradas − salidas) a `dias` (default 90),
    agrupado por semana, en USD y CRC, más el saldo inicial declarado.
    No es saldo bancario disponible."""
    return _safe_role_read(lambda: api.get("finanzas/flujo/", _params(dias=dias)),
                           "finanzas_flujo")


@mcp.tool()
@write_tool
def finanzas_saldo_inicial_set(usd: float | None = None, crc: float | None = None,
                               notas: str | None = None) -> Any:
    """Etapa 5: fija el saldo/caja inicial por moneda (USD y/o CRC). CEO/Admin."""
    g = _wguard()
    if g:
        return g
    body: dict = {}
    if usd is not None:
        body["USD"] = usd
    if crc is not None:
        body["CRC"] = crc
    if notas is not None:
        body["notas"] = notas
    return _safe_role(lambda: api.post("finanzas/saldo-inicial/", body))


@mcp.tool()
def finanzas_arbitraje() -> Any:
    """Etapa 5: arbitraje por fechas de factura (expedientes operados por MWT):
    arbitraje bruto (Δ precio cliente − precio MWT), vencimiento de compra (factura
    compra + plazo MWT), vencimiento de venta (factura venta + plazo cliente) y el
    desfase (días) que MWT debe financiar. CEO/Admin."""
    return _safe_role_read(lambda: api.get("finanzas/arbitraje/"), "finanzas_arbitraje")


@mcp.tool()
def cliente_evolucion(client_id: str, periodo: str = "MES") -> Any:
    """Etapa 6: radiografía de evolución de un cliente (real, sin metas):
    compras, pedidos, margen, comisiones, pagos, entregas y recurrencia.
    `periodo`: MES | TRIMESTRE | ANIO."""
    return _safe_role_read(lambda: api.get("finanzas/cliente-evolucion/",
                                           _params(client_id=client_id, periodo=periodo)),
                           "cliente_evolucion")


@mcp.tool()
def cliente_objetivos(client_id: str, periodo_tipo: str = "ANIO", periodo: str | None = None) -> Any:
    """Etapa 6: evolución + metas del periodo (real vs meta por dimensión).
    El semáforo solo se calcula cuando existe meta definida. CEO/Admin."""
    return _safe_role_read(lambda: api.get("finanzas/cliente-objetivos/",
                                           _params(client_id=client_id, periodo_tipo=periodo_tipo,
                                                   periodo=periodo)),
                           "cliente_objetivos")


@mcp.tool()
@write_tool
def cliente_meta_set(client_id: str, dimension: str, periodo: str,
                     monto: float, periodo_tipo: str = "ANIO", notas: str | None = None) -> Any:
    """Etapa 6: define/actualiza una meta por cliente × dimensión × periodo.
    `dimension`: COMPRAS|PEDIDOS|MARGEN|COMISIONES|PAGOS|ENTREGAS;
    `periodo_tipo`: MES|TRIMESTRE|ANIO; `periodo`: 2026-09 | 2026-Q3 | 2026."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("finanzas/meta-cliente/", {
        "client_id": client_id, "dimension": dimension.upper(),
        "periodo_tipo": periodo_tipo.upper(), "periodo": periodo,
        "monto": monto, "notas": notas}))


@mcp.tool()
def cliente_meta_listar(client_id: str | None = None) -> Any:
    """Etapa 6: lista las metas de clientes (opcionalmente de uno solo)."""
    return _safe_role_read(lambda: api.get("finanzas/meta-cliente/",
                                           _params(client_id=client_id)),
                           "cliente_meta_listar")


@mcp.tool()
@write_tool
def portal_subir_documento(expediente_id: str, file_path: str,
                           kind: str = "OTRO", codigo: str | None = None) -> Any:
    """Portal cliente: sube un documento (PDF, etc.) a SU expediente con
    audience=CLIENT. Respeta el scope del token (un cliente solo sube a lo suyo)."""
    g = _wguard()
    if g:
        return g
    data = _params(expediente_id=expediente_id, kind=kind, codigo=codigo)
    return _safe_role(lambda: api.post_multipart("portal/subir_documento/", data, file_path))


# =========================================================================== #
# TAREAS — catálogo, agenda por expediente y mesa de trabajo (Etapa 2)
# =========================================================================== #
@mcp.tool()
def tarea_catalogo_listar() -> Any:
    """Catálogo de plantillas de tareas (código, nombre, tipo y regla de días hábiles)."""
    return _safe_role_read(lambda: api.get("tareas/catalogo/"), "tarea_catalogo_listar")


@mcp.tool()
def tarea_listar(expediente: str | None = None, estado: str | None = None, tipo: str | None = None,
                 responsable: str | None = None, vencidas: bool | None = None,
                 abiertas: bool | None = None, q: str | None = None,
                 limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista tareas de la agenda. Filtros: `expediente` (UUID), `estado` (coma-separado),
    `tipo`, `responsable` (UUID), `vencidas=true`, `abiertas=true`, `q`."""
    lim, off = _paging(limit, offset)
    data = _safe_role_read(lambda: api.get("tareas/", _params(
        expediente=expediente, estado=estado, tipo=tipo, responsable=responsable,
        vencidas=vencidas, abiertas=abiertas, q=q, limit=lim, offset=off)), "tarea_listar")
    return _project(campos, data)


@mcp.tool()
def tarea_obtener(tarea_id: str) -> Any:
    """Detalle de una tarea por UUID."""
    return _safe_role_read(lambda: api.get(f"tareas/{tarea_id}/"), "tarea_obtener")


@mcp.tool()
def tareas_mesa(expediente: str | None = None, estado: str | None = None, tipo: str | None = None,
                responsable: str | None = None, q: str | None = None) -> Any:
    """Mesa de trabajo: tareas abiertas con contexto (proforma/SAP/cliente/OC) + KPIs
    (vencidas, hoy, próximas, sin fecha, esperando, revisión)."""
    return _safe_role_read(lambda: api.get("tareas/mesa/", _params(
        expediente=expediente, estado=estado, tipo=tipo, responsable=responsable, q=q)), "tareas_mesa")


@mcp.tool()
@write_tool
def tarea_crear(titulo: str, expediente_id: str | None = None, catalogo_codigo: str | None = None,
                descripcion: str | None = None, tipo: str | None = None, prioridad: str | None = None,
                due_date: str | None = None, dependencia_hito: str | None = None) -> Any:
    """Crea una tarea en la agenda. Usa `catalogo_codigo` (p.ej. SOLICITAR_DOCUMENTO) o título libre."""
    g = _wguard()
    if g:
        return g
    body = {"titulo": titulo}
    for k, v in (("expediente_id", expediente_id), ("catalogo_codigo", catalogo_codigo),
                 ("descripcion", descripcion), ("tipo", tipo), ("prioridad", prioridad),
                 ("due_date", due_date), ("depends_on_hito", dependencia_hito)):
        if v is not None:
            body[k] = v
    return _safe_role(lambda: api.post("tareas/", body))


@mcp.tool()
@write_tool
def tarea_completar(tarea_id: str) -> Any:
    """Marca una tarea como RESUELTA."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"tareas/{tarea_id}/completar/", {}))


@mcp.tool()
@write_tool
def tarea_reprogramar(tarea_id: str, due_date: str) -> Any:
    """Reprograma una tarea (YYYY-MM-DD); marca override para que el generador no la pise."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"tareas/{tarea_id}/reprogramar/", {"due_date": due_date}))


@mcp.tool()
@write_tool
def tarea_cancelar(tarea_id: str, motivo: str | None = None) -> Any:
    """Cancela una tarea (opcional motivo)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"tareas/{tarea_id}/cancelar/", {"motivo": motivo}))


@mcp.tool()
@write_tool
def tarea_reasignar(to_user_id: str, from_user_id: str | None = None,
                    tarea_ids: list[str] | None = None, motivo: str | None = None) -> Any:
    """Delegación en lote: reasigna tareas ABIERTAS a otro usuario.
    Pasa `tarea_ids` (lista) o `from_user_id` (todas las abiertas de ese usuario)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("tareas/reasignar/", {
        "to_user_id": to_user_id, "from_user_id": from_user_id,
        "tarea_ids": tarea_ids or [], "motivo": motivo}))


@mcp.tool()
def tarea_agenda_usuario(user_id: str) -> Any:
    """Agenda de un usuario: sus tareas abiertas ordenadas por vencimiento."""
    return _safe_role_read(lambda: api.get("tareas/agenda-usuario/", _params(user_id=user_id)),
                           "tarea_agenda_usuario")


@mcp.tool()
def tarea_vencidas(user_id: str | None = None) -> Any:
    """Tareas abiertas pasadas de fecha (revisión diaria), opcionalmente de un usuario."""
    return _safe_role_read(lambda: api.get("tareas/vencidas/", _params(user_id=user_id)),
                           "tarea_vencidas")


# =========================================================================== #
# CORREO — bandeja, contactos y envíos (Etapa 3)
# =========================================================================== #
@mcp.tool()
def correo_mensaje_listar(direction: str | None = None, expediente: str | None = None,
                          match_status: str | None = None, q: str | None = None,
                          por_vincular: bool | None = None, no_leidos: bool | None = None,
                          limit: int | None = None, offset: int | None = None, campos: str | None = None) -> Any:
    """Lista mensajes de la bandeja. `direction`=IN|OUT, `expediente`=UUID, `por_vincular`=true."""
    lim, off = _paging(limit, offset)
    data = _safe_role_read(lambda: api.get("correo/mensajes/", _params(
        direction=direction, expediente=expediente, match_status=match_status, q=q,
        por_vincular=por_vincular, no_leidos=no_leidos, limit=lim, offset=off)), "correo_mensaje_listar")
    return _project(campos, data)


@mcp.tool()
def correo_mensaje_obtener(mensaje_id: str) -> Any:
    """Detalle de un mensaje (incluye adjuntos)."""
    return _safe_role_read(lambda: api.get(f"correo/mensajes/{mensaje_id}/"), "correo_mensaje_obtener")


@mcp.tool()
def correo_contacto_listar(q: str | None = None) -> Any:
    """Lista la libreta de contactos (q filtra por nombre/email/empresa/marca)."""
    return _safe_role_read(lambda: api.get("correo/contactos/", _params(q=q)), "correo_contacto_listar")


@mcp.tool()
@write_tool
def correo_contacto_crear(email: str, nombre: str | None = None, empresa: str | None = None,
                          marca: str | None = None, idioma: str | None = None) -> Any:
    """Crea un contacto en la libreta."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("correo/contactos/", {
        "email": email, "nombre": nombre, "empresa": empresa, "marca": marca, "idioma": idioma}))


@mcp.tool()
def correo_envio_listar(expediente: str | None = None, estado: str | None = None) -> Any:
    """Lista borradores/envíos de correo."""
    return _safe_role_read(lambda: api.get("correo/envios/", _params(expediente=expediente, estado=estado)),
                           "correo_envio_listar")


@mcp.tool()
@write_tool
def correo_envio_crear(destinatarios: list[str], subject: str, body_es: str,
                       expediente_id: str | None = None, cc: list[str] | None = None,
                       idioma: str | None = None) -> Any:
    """Crea un borrador de correo (cuerpo en ES). No envía."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("correo/envios/", {
        "destinatarios": destinatarios, "subject": subject, "body_es": body_es,
        "expediente_id": expediente_id, "cc": cc or [], "idioma": idioma}))


@mcp.tool()
@write_tool
def correo_envio_traducir(envio_id: str, idioma: str) -> Any:
    """Traduce el borrador al idioma destino (requiere proveedor LLM configurado)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"correo/envios/{envio_id}/traducir/", {"idioma": idioma}))


@mcp.tool()
@write_tool
def correo_envio_enviar(envio_id: str) -> Any:
    """Envía el borrador (respeta CORREO_SEND_DRY_RUN: puede simular)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"correo/envios/{envio_id}/enviar/", {}))


@mcp.tool()
@write_tool
def correo_mensaje_importar(message_id: str | None = None, direction: str = "IN",
                            from_email: str | None = None, to_emails: list[str] | None = None,
                            subject: str | None = None, body_text: str | None = None,
                            sent_at: str | None = None, adjuntos: list | None = None) -> Any:
    """Importa a la consola un mensaje ya leído (puente MCP→consola). Deduplica por `message_id`
    y correlaciona con el expediente por proforma/SAP."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post("correo/mensajes/importar/", {
        "message_id": message_id, "direction": direction, "from_email": from_email,
        "to_emails": to_emails or [], "subject": subject, "body_text": body_text,
        "sent_at": sent_at, "adjuntos": adjuntos or []}))


# =========================================================================== #
# ETAPA 4 — Extracción de fechas + publicación al cliente
# =========================================================================== #
@mcp.tool()
def correo_extracciones_listar(expediente: str | None = None, estado: str | None = None,
                               campo: str | None = None, conflicto: bool | None = None,
                               campos: str | None = None) -> Any:
    """Propuestas de fecha extraídas de correos (revisión). Filtros: `expediente` (UUID),
    `estado` (PROPUESTO/CONFIRMADO/RECHAZADO/SUPERSEDIDO), `campo`
    (PRODUCCION/ETD/ETA/BL_AWB/DUE/DOCUMENTO), `conflicto=true`."""
    data = _safe_role_read(lambda: api.get("correo/extracciones/", _params(
        expediente=expediente, estado=estado, campo=campo, conflicto=conflicto)),
        "correo_extracciones_listar")
    return _project(campos, data)


@mcp.tool()
@write_tool
def correo_extraccion_confirmar(extraccion_id: str) -> Any:
    """Publica la fecha vigente del expediente a partir de la propuesta (visible al cliente)."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"correo/extracciones/{extraccion_id}/confirmar/", {}))


@mcp.tool()
@write_tool
def correo_extraccion_rechazar(extraccion_id: str) -> Any:
    """Rechaza una propuesta de fecha."""
    g = _wguard()
    if g:
        return g
    return _safe_role(lambda: api.post(f"correo/extracciones/{extraccion_id}/rechazar/", {}))


@mcp.tool()
def expediente_fechas_publicadas(expediente_id: str) -> Any:
    """Fechas VIGENTES publicadas de un expediente (lo que ve el cliente):
    campo, valor_raw, valor_fecha, precision."""
    return _safe_role_read(lambda: api.get("correo/extracciones/fechas/",
                                           _params(expediente=expediente_id)),
                           "expediente_fechas_publicadas")


# =========================================================================== #
# STORAGE — subir el binario de un campo de archivo de artefacto (AWB/BL, factura)
# =========================================================================== #
@mcp.tool()
@write_tool
def storage_subir_archivo(file_path: str, scope: str = "artifact-field/misc", filename: str | None = None) -> Any:
    """Sube un ARCHIVO a MinIO y devuelve {ok, key, bucket, content_type, size}.

    Necesario para los CAMPOS DE ARCHIVO de un artefacto del Builder (AWB/BL pdf,
    factura comercial Marluvas, etc.), porque nodo_artefacto_crear/transfer_artefacto_crear
    solo mandan JSON. Flujo de 4 pasos:
      1) `storage_subir_archivo(file_path, scope="artifact-field/<field_id>", filename)`  → obtienes `key`.
      2) construye el valor del campo file dentro de `data[<field_id>]` como objeto:
         {"key": <key>, "url": "https://consola.mwt.one/api/storage/download/?key=<key>",
          "name": <filename>, "mime": <content_type>, "size": <size>}  (mínimo imprescindible: key)
      3) crea el artefacto con nodo_artefacto_crear / transfer_artefacto_crear pasando ese `data`.
      4) (verás el archivo luego en el detalle, servido por /api/storage/download/?key=...)"""
    g = _wguard()
    if g:
        return g
    data = {"scope": scope}
    if filename:
        data["filename"] = filename
    return _safe_role(lambda: api.post_multipart("storage/upload-proxy/", data, file_path, file_field="file"))


# Ola 2 · 2.18 — descarga de un binario con key de MinIO (campos de archivo
# de artefactos, evidencia de pago, etc.). Aprovecha el endpoint signed_url
# del backend, que aplica el scoping adecuado según el key.
@mcp.tool()
def artefacto_archivo_descargar(key: str, ttl_minutes: int | None = None) -> Any:
    """Devuelve una URL firmada para DESCARGAR un binario a partir de su key MinIO.

    Útil para los CAMBOS de archivo de un artefacto del Builder (AWB/BL, factura),
    evidencias de pago, etc.: obtienes el `key` desde el detalle/proyección y aquí
    se firma una URL GET (léete) temporal. El backend valida el acceso según el key
    (documentos respetan expediente+audience; otros activos, staff autenticado).
    `ttl_minutes`: vigencia (default 15, máx 60). Si `key` es un objeto con la clave
    `key` (como el valor de un campo file), se extrae automáticamente."""
    import json as _json

    if isinstance(key, dict):
        key = key.get("key") or key.get("url")
    if not key:
        return {"error": True, "detail": "Falta 'key' de MinIO."}

    if ttl_minutes is not None:
        try:
            ttl_minutes = max(1, min(int(ttl_minutes), 60))
        except (TypeError, ValueError):
            ttl_minutes = 15
    else:
        ttl_minutes = 15

    clean = key
    if "download/?key=" in str(key):
        clean = str(key).split("download/?key=")[-1]

    return _safe_role(lambda: api.post(
        "storage/signed_url/",
        {"key": clean, "kind": "get", "ttl": ttl_minutes * 60},
    ))


# =========================================================================== #
# H) BUILDER TEMPLATES (catálogo de artefactos)
# =========================================================================== #
@mcp.tool()
def builder_templates_listar(only_published: bool = True) -> Any:
    """Lista los templates de artefactos disponibles en el Builder (campos, tipos, opciones)."""
    params = {"only_published": 1} if only_published else {}
    return _safe_role(lambda: api.get("builder/templates/", params))


@mcp.tool()
def builder_template_obtener(template_id: int) -> Any:
    """Obtiene la definición/estructura de un template del Builder por su id (entero)."""
    return _safe_role(lambda: api.get(f"builder/templates/{template_id}/"))


# =========================================================================== #
# H.1) MWT BUILDER EXTERNO (builder.muito.work) — plantillas de artefactos.
#      Backend Django independiente (proyecto mwt_builder). Solo admin/CEO
#      global (módulo `builder` en RBAC). CRUD + constructor declarativo.
# =========================================================================== #

# Tipos de campo válidos del Builder (mwt_builder · frontend/Builder.jsx).
_BUILDER_FIELD_TYPES = frozenset({
    "text", "number", "textarea", "date", "checkbox",
    "file", "select", "radio", "code",
})


@mcp.tool()
def builder_structure_construir(secciones: list) -> Any:
    """Construye un `structure_json` válido para el MWT Builder (builder.muito.work)
    a partir de una especificación declarativa de secciones/columnas/campos.

    `secciones` = lista de dicts; cada uno:
      {"columnas": <int 1-4>, "permisos": {"view","edit"}, "campos": [
          {"type": "text|number|textarea|date|checkbox|file|select|radio|code",
           "label": "...", "options": ["a","b"],   # select/radio
           "value": <valor por defecto>,           # opcional (se ignora en la plantilla)
           "permisos": {"view","edit"}, "code": "..."}  # code: python
      ]}
    `options` puede ser lista de strings o de dicts {id, label}.
    Devuelve `{"sections": [...]}` listo para `builder_artefacto_crear`. Valida
    tipos y estructura; falla (error claro) si un tipo no es válido."""
    return _build_builder_structure(secciones)


def _build_builder_structure(secciones: list) -> Any:
    """Implementación de `builder_structure_construir` (helper puro, sin auth)."""
    import time as _t

    ts = int(_t.time() * 1000)
    out_sections = []
    for i, sec in enumerate(secciones or []):
        if not isinstance(sec, dict):
            return {"error": True, "detail": f"Sección {i} no es un dict: {sec!r}"}
        try:
            ncols = max(1, min(4, int(sec.get("columnas") or 1)))
        except (TypeError, ValueError):
            ncols = 1
        perms = sec.get("permisos") or {"view": "Todos", "edit": "Todos"}
        fields = sec.get("campos") or []
        cols = [{"id": f"col-{ts}-{i}-{c}", "fields": []} for c in range(ncols)]
        for j, fld in enumerate(fields):
            if not isinstance(fld, dict):
                return {"error": True, "detail": f"Campo {j} de sección {i} no es un dict: {fld!r}"}
            ftype = str(fld.get("type") or "").lower().strip()
            if ftype not in _BUILDER_FIELD_TYPES:
                return {"error": True,
                        "detail": f"Tipo de campo '{ftype}' no válido en sección {i}, campo {j}. "
                                  f"Válidos: {sorted(_BUILDER_FIELD_TYPES)}"}
            label = str(fld.get("label") or "").strip()
            if not label:
                return {"error": True, "detail": f"Campo {j} de sección {i} sin label."}
            field = {
                "id": f"field-{ts}-{j}",
                "type": ftype,
                "label": label,
                "options": _builder_norm_options(fld.get("options"), ts, i, j),
                "permissions": fld.get("permisos") or {"view": "Todos", "edit": "Todos"},
            }
            if ftype == "code":
                field["language"] = "python"
                field["code"] = fld.get("code") or "result = []\nreturn result"
            # Reparte round-robin entre columnas de la sección.
            cols[j % ncols]["fields"].append(field)
        out_sections.append({
            "id": f"section-{ts}-{i}",
            "columns": cols,
            "permissions": perms,
        })
    return {"sections": out_sections}


def _builder_norm_options(options, ts: int, i: int, j: int) -> list:
    """Normaliza `options` (lista de strings o dicts) al formato del Builder."""
    out = []
    for k, o in enumerate(options or []):
        if isinstance(o, str):
            out.append({
                "id": f"opt-{ts}-{i}-{j}-{k}",
                "label": o,
                "permissions": {"view": "all", "viewRoles": ""},
            })
        elif isinstance(o, dict) and o.get("label"):
            out.append({
                "id": o.get("id") or f"opt-{ts}-{i}-{j}-{k}",
                "label": str(o["label"]),
                "permissions": o.get("permissions") or {"view": "all", "viewRoles": ""},
            })
    return out


@mcp.tool()
def builder_artefacto_listar(limit: int | None = None, offset: int | None = None) -> Any:
    """Lista las plantillas de artefactos del MWT Builder (builder.muito.work).
    `limit`/`offset`: paginación. Cada item incluye id, title, status y estructura."""
    lim, off = _paging(limit, offset, default=50, max_limit=200)
    return builder_safe(lambda: builder_client.listar_artefactos(limit=lim, offset=off))


@mcp.tool()
def builder_artefacto_obtener(artefacto_id: int) -> Any:
    """Obtiene una plantilla de artefacto del MWT Builder por su id (entero).
    Incluye `structure_json` completo (secciones, columnas, campos, opciones)."""
    return builder_safe(lambda: builder_client.obtener_artefacto(int(artefacto_id)))


@mcp.tool()
@write_tool
def builder_artefacto_crear(title: str, secciones: list, status: str = "Published") -> Any:
    """Crea una plantilla de artefacto en el MWT Builder (builder.muito.work).

    `title`: nombre de la plantilla (ej. "ART-05: AWB/BL").
    `secciones`: especificación declarativa (misma forma que `builder_structure_construir`).
    `status`: "Published" (default) | "Draft".
    Construye el `structure_json` internamente y crea el artefacto. Devuelve el
    artefacto creado con su `id`."""
    estructura = _build_builder_structure(secciones)
    if isinstance(estructura, dict) and estructura.get("error"):
        return estructura
    return builder_safe(lambda: builder_client.crear_artefacto(title, estructura, status=status))


@mcp.tool()
@write_tool
def builder_artefacto_editar(artefacto_id: int, title: str | None = None,
                             secciones: list | None = None,
                             status: str | None = None) -> Any:
    """Edita una plantilla de artefacto en el MWT Builder (builder.muito.work).
    `artefacto_id`: id (entero). Pasa al menos un campo a cambiar:
    `title`, `secciones` (spec declarativa → se reconstruye el structure_json)
    o `status` ("Published"|"Draft"). El PUT sobrescribe title y structure_json."""
    if secciones is not None:
        estructura = _build_builder_structure(secciones)
        if isinstance(estructura, dict) and estructura.get("error"):
            return estructura
        # Editar requiere el title: si no viene, lee el actual y lo conserva.
        if not title:
            actual = builder_safe(lambda: builder_client.obtener_artefacto(int(artefacto_id)))
            if isinstance(actual, dict) and actual.get("error"):
                return actual
            title = actual.get("title") or ""
        return builder_safe(lambda: builder_client.editar_artefacto(int(artefacto_id), title, estructura, status=status))
    if title or status:
        actual = builder_safe(lambda: builder_client.obtener_artefacto(int(artefacto_id)))
        if isinstance(actual, dict) and actual.get("error"):
            return actual
        estructura = actual.get("structure_json") or {"sections": []}
        title = title or actual.get("title") or ""
        return builder_safe(lambda: builder_client.editar_artefacto(int(artefacto_id), title, estructura, status=status))
    return {"error": True, "detail": "Indica al menos un campo a editar: title, secciones o status."}


@mcp.tool()
@write_tool
def builder_artefacto_eliminar(artefacto_id: int) -> Any:
    """Elimina una plantilla de artefacto del MWT Builder por su id (entero).
    Acción irreversible. Devuelve {ok: true} al eliminar."""
    return builder_safe(lambda: builder_client.eliminar_artefacto(int(artefacto_id)))


# =========================================================================== #
# I) PRESENTACIÓN (Ola 3.10 ampliada · 13 tools en 5 categorías)
#    El MCP devuelve el resultado en el formato más útil (imagen, tabla,
#    reporte, dashboard, exportación). Datos redactados por rol ANTES de
#    renderizar. Solo lectura (acción view en RBAC).
# =========================================================================== #
from .presentation import (  # noqa: E402
    aging_chart,
    cashflow_chart,
    comparar,
    dashboard_resumen,
    exposicion_chart,
    exportar_csv,
    exportar_xlsx,
    generar_grafico,
    generar_reporte,
    margen_marcas_chart,
    render_tabla,
    reporte_cobranza,
    reporte_expedientes,
)

# Registro en el server monolito (las funciones viven en presentation.py y
# no llevan @mcp.tool() para no duplicar la instancia de FastMCP).
_PRESENTATION_TOOLS = [
    generar_grafico, cashflow_chart, margen_marcas_chart, aging_chart,
    exposicion_chart, render_tabla, generar_reporte, reporte_cobranza,
    reporte_expedientes, dashboard_resumen, comparar, exportar_xlsx,
    exportar_csv,
]
for _pt in _PRESENTATION_TOOLS:
    mcp.add_tool(_pt, name=_pt.__name__)

