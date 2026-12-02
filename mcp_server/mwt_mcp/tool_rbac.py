"""Ola 2 · filtrado de tools por rol del usuario conectado (RBAC).

El MCP monolito (mwt-one) sigue exponiendo las 182 tools. En lugar de partir
el servidor en 3 dominios, cada usuario conectado vía el gateway (ContextForge
→ Authentik) ve SOLO las tools cuyo (módulo, acción) su rol permite, según la
matriz `core.roles.permissions` (modules[] + actions["modulo.accion"]) que el
backend devuelve en `POST /api/auth/mcp-token/`.

Reglas:
  - Sin identidad propagada (acceso directo por ServiceToken, stdio, o
    registro del server en ContextForge) → se listan TODAS las tools.
  - Con identidad: se filtran por (module, action) del mapa TOOL_MODULES.
  - Los roles admin/superadmin (o modules=["*"]) ven todas.
  - Fail-closed: si hay identidad pero el backend no emite JWT (usuario
    inactivo/borrado, ServiceToken vencido/revocado) la sesión NO ve tools.
    El listado devuelve un ERROR explícito (MCP_AUTH_FAILED), no una lista
    vacía: una lista vacía se ve en el cliente como "el conector no tiene
    herramientas" y esconde la causa real.
"""
from __future__ import annotations

import logging

from mcp.server.fastmcp import FastMCP
from mcp.types import Tool as MCPTool

from .config import settings
from .jwt_minter import IdentityMintingError, get_identity_user

log = logging.getLogger("mwt_mcp.rbac")

# Roles que siempre ven todas las tools (espejo de BYPASS_ROLES del backend).
_WILDCARD_ROLES = {"superadmin", "admin", "ceo"}

# Tool name -> (module_slug, action). El action usa el formato de
# core.roles.permissions: module.action (create/view/update/delete/
# upload_doc/download_doc/view_doc). Las tools de introspección/salud y
# utilidades puras no requieren módulo (siempre disponibles).
_ALWAYS = None  # marcador: tool siempre visible

# Acciones que modifican datos: se verifican también en `call_tool` (las de
# lectura las limita el backend por rol y empresa).
_MUTATING_ACTIONS = frozenset({"create", "update", "delete", "upload_doc"})

# Ola 2 · 2.5 — tools de introspección GLOBAL (operador MWT) que se ocultan en
# una app de cliente (tenant resuelto). Un usuario de mcp-sondel no debe ver
# diagnóstico de usuarios/permisos ni el registry global de escrituras.
_GLOBAL_ONLY_TOOLS = frozenset({
    "mwt_diag_scope",
    "mwt_audit_write_registry",
})


def _is_client_role(role: str) -> bool:
    """True para roles del Portal B2B (espejo de redact.is_client)."""
    r = (role or "").strip().lower()
    return r.startswith("client_") or r in ("cliente", "client")


# A2 · harness 2026-11-09 — tools que un rol de cliente NUNCA recibe.
#
# `expediente_phase_durations_get` cerraba expedientes al consultarlos (A1) y la
# usuaria de Sondel (client_b2b, compras2@sondelsa.com) la tenía entre sus
# tools permitidas. Aunque A1 ya no muta, el lado cliente no tiene uso legítimo:
# el cronograma lo consulta por `expediente_tiempos`. Se quita del listado Y se
# rechaza en `call_tool` (fail-closed), no solo del catálogo visible.
_CLIENT_FORBIDDEN_TOOLS = frozenset({
    "expediente_phase_durations_get",
    "expediente_phase_durations_set",
    "expediente_envio_backfill",
    # 2026-12-02 · `factura_payload` es el payload crudo del GENERADOR de
    # factura: trae precio MWT, costo, landed y margen por línea. El cliente
    # nunca lo usa: su factura es un DOCUMENTO con audiencia CLIENT.
    "factura_payload",
})

# Herramientas bloqueadas para TODOS los roles, con motivo y alternativa.
#
# Antes esto vivía solo en prosa (documento de 78 KB que los agentes leen
# parcialmente, ajuste D7). Una lista de bloqueo devuelve la razón al agente en
# la misma respuesta, así no reintenta ni busca otra vía.
# `expediente_phase_durations_get` NO va aquí: A1 (lectura pura) está cerrado y
# sigue siendo la vía legítima del operador para revisar fechas.
_BLOCKED_TOOLS: dict[str, dict[str, str]] = {
    "expediente_envio_backfill": {
        "ajuste": "A3",
        "motivo": (
            "Escribe las fechas de la guía/BL en OTRO expediente del mismo nodo: "
            "2410 alteró 2478B y 2479, y 2437 alteró 2466."
        ),
        "alternativa": (
            "Usá `artefacto_editar` sobre el expediente_id correcto, o "
            "`expediente_phase_durations_set` para las fechas por etapa."
        ),
    },
}


def tool_block_reason(name: str) -> dict[str, str] | None:
    """Motivo y alternativa si la tool está bloqueada para todos; si no, None."""
    return _BLOCKED_TOOLS.get(name)

TOOL_MODULES: dict[str, tuple[str, str] | None] = {
    # ── Introspección / salud / utilidades (siempre visibles) ──────────────
    "mwt_whoami": _ALWAYS,
    "mwt_guia_rol": _ALWAYS,
    "mwt_health": _ALWAYS,
    "mwt_audit_write_registry": _ALWAYS,
    "tipo_cambio": _ALWAYS,
    # mwt_diag_scope es CEO-only (diagnóstico de usuarios/permisos). Se mapea
    # a "roles.view" para que SOLO roles con acceso a la matriz de roles (admin/
    # superadmin) la vean en el listado; un client_b2b no la tiene.
    "mwt_diag_scope": ("roles", "view"),
    # Auditoría de acciones MCP: mismo criterio que el diagnóstico de scope.
    "mwt_auditoria_listar": ("roles", "view"),
    # ── Clientes ───────────────────────────────────────────────────────────
    "cliente_listar": ("clientes", "view"),
    "cliente_obtener": ("clientes", "view"),
    "cliente_crear": ("clientes", "create"),
    "cliente_editar": ("clientes", "update"),
    "cliente_subsidiarias": ("clientes", "view"),
    "cliente_kpis_pool": ("clientes", "view"),
    # ── Productos / NCM / tallas / marcas ──────────────────────────────────
    "producto_listar": ("productos", "view"),
    "producto_obtener": ("productos", "view"),
    "producto_buscar": ("productos", "view"),
    "producto_precio_cliente": ("productos", "view"),
    "pricelist_listar": ("productos", "view"),
    "pricelist_por_vencer": ("productos", "view"),
    "producto_ficha_tecnica": ("productos", "view"),
    "producto_crear": ("productos", "create"),
    "producto_editar": ("productos", "update"),
    # Motor de precios · gobernanza (import del Excel + aplicar a un producto)
    "motor_precios_estado": ("productos", "view"),
    "cliente_banda_precios": ("productos", "view"),
    "cliente_banda_precios_configurar": ("productos", "update"),
    "motor_precios_importar": ("productos", "update"),
    "motor_precios_actualizar_vigente": ("productos", "update"),
    "producto_motor_precios_aplicar": ("productos", "update"),
    "producto_alias_crear": ("productos", "create"),
    "ncm_listar": ("productos", "view"),
    "tallas_listar": ("sizing", "view"),
    "marca_listar": ("marcas", "view"),
    # ── OCs / proformas ────────────────────────────────────────────────────
    "oc_listar": ("expedientes", "view"),
    "oc_obtener": ("expedientes", "view"),
    "oc_editar": ("expedientes", "update"),
    "proforma_generar": ("expedientes", "create"),
    "proforma_html": ("expedientes", "view"),
    "proforma_documento": ("expedientes", "view"),
    "factura_payload": ("expedientes", "view"),
    # ── Expedientes ────────────────────────────────────────────────────────
    "expediente_listar": ("expedientes", "view"),
    "expediente_obtener": ("expedientes", "view"),
    "expediente_buscar": ("expedientes", "view"),
    "expediente_lineas": ("expedientes", "view"),
    "expediente_documentos_completos": ("expedientes", "view"),
    "expediente_buscar_por_producto": ("expedientes", "view"),
    "expediente_resolve_oc_preview": ("expedientes", "create"),
    "expediente_preflight_creacion": ("expedientes", "view"),
    "expediente_crear": ("expedientes", "create"),
    "expedientes_crear_lote": ("expedientes", "create"),
    "lineas_actualizar_precios": ("expedientes", "update"),
    "expediente_apply_pronto_pago": ("expedientes", "update"),
    "expediente_editar": ("expedientes", "update"),
    "expediente_eliminar": ("expedientes", "delete"),
    "expediente_edit_full_get": ("expedientes", "view"),
    "expediente_edit_full_patch": ("expedientes", "update"),
    "expediente_avanzar_estado": ("expedientes", "update"),
    "expediente_envio_backfill": ("expedientes", "update"),
    "expediente_phase_durations_get": ("expedientes", "view"),
    "expediente_tiempos": ("expedientes", "view"),
    "expediente_phase_durations_set": ("expedientes", "update"),
    "expediente_eventos": ("expedientes", "view"),
    "expediente_fusionar": ("expedientes", "update"),
    "expediente_fusion_label": ("expedientes", "update"),
    "expediente_desfusionar": ("expedientes", "update"),
    # ── Documentos ─────────────────────────────────────────────────────────
    "documento_subir": ("expedientes", "upload_doc"),
    "documento_registrar_archivo": ("expedientes", "upload_doc"),
    "documento_listar": ("expedientes", "view_doc"),
    "documento_eliminar": ("expedientes", "delete"),
    "documento_descargar": ("expedientes", "download_doc"),
    "documento_editar": ("expedientes", "update"),
    # ── SAP / matchmaker ───────────────────────────────────────────────────
    "sap_analizar": ("expedientes", "view"),
    "sap_confirmar": ("expedientes", "update"),
    "sap_upsert": ("expedientes", "create"),
    "sap_obtener": ("expedientes", "view"),
    "sap_editar": ("expedientes", "update"),
    "sap_sincronizar_discrepancias": ("expedientes", "update"),
    "match_subir": ("expedientes", "upload_doc"),
    "match_resolver": ("expedientes", "update"),
    # ── Nodos + artefactos Builder ─────────────────────────────────────────
    "nodo_listar": ("nodos", "view"),
    "nodo_obtener": ("nodos", "view"),
    "nodo_crear": ("nodos", "create"),
    "nodo_editar": ("nodos", "update"),
    "nodo_artefactos_listar": ("nodos", "view"),
    "nodo_artefacto_crear": ("nodos", "create"),
    "artefacto_editar": ("nodos", "update"),
    "artefacto_publicar": ("nodos", "update"),
    "builder_templates_listar": ("nodos", "view"),
    "builder_template_obtener": ("nodos", "view"),
    # ── MWT Builder externo (builder.muito.work) — solo operadores MWT ──────
    # Módulo `builder`: los clientes B2B no tienen este módulo en su matriz
    # (es de gobernanza de plantillas). admin/CEO global lo ven; el backend
    # valida de todas formas (fail-closed si el rol no lo tiene).
    "builder_structure_construir": ("builder", "view"),
    "builder_artefacto_listar": ("builder", "view"),
    "builder_artefacto_obtener": ("builder", "view"),
    "builder_artefacto_crear": ("builder", "create"),
    "builder_artefacto_editar": ("builder", "update"),
    "builder_artefacto_eliminar": ("builder", "delete"),
    # ── Inventario / recepción ─────────────────────────────────────────────
    "stock_listar": ("inventario", "view"),
    "inventario_saldos_por_expediente": ("inventario", "view"),
    "inventario_expedientes_con_pendiente": ("inventario", "view"),
    "inventario_lineas_en_nodo": ("inventario", "view"),
    "recepcion_crear": ("inventario", "create"),
    "inventario_transferir_asignaciones": ("inventario", "update"),
    "inventario_artefactos_expediente": ("inventario", "view"),
    # ── Transferencias ─────────────────────────────────────────────────────
    "transferencia_listar": ("transferencias", "view"),
    "transferencia_obtener": ("transferencias", "view"),
    "transferencia_crear": ("transferencias", "create"),
    "transferencia_avanzar": ("transferencias", "update"),
    "transferencia_aprobar": ("transferencias", "update"),
    "transferencia_despachar": ("transferencias", "update"),
    "transferencia_editar": ("transferencias", "update"),
    "transferencia_recibir": ("transferencias", "update"),
    "transferencia_conciliar": ("transferencias", "update"),
    "transferencia_cerrar": ("transferencias", "update"),
    "transferencia_cancelar": ("transferencias", "update"),
    "transfer_artefacto_crear": ("transferencias", "create"),
    "transfer_notas_listar": ("transferencias", "view"),
    "transfer_nota_crear": ("transferencias", "create"),
    "transfer_costos_listar": ("transferencias", "view"),
    "transfer_costo_agregar": ("transferencias", "create"),
    "transfer_costo_editar": ("transferencias", "update"),
    "transfer_costo_eliminar": ("transferencias", "delete"),
    "transfer_liquidacion_preview": ("transferencias", "view"),
    "transfer_liquidar": ("transferencias", "update"),
    "transfer_factura_payload": ("transferencias", "view"),
    # ── Pagos ──────────────────────────────────────────────────────────────
    "pago_applicables": ("pagos", "view"),
    "pago_listar": ("pagos", "view"),
    "pago_obtener": ("pagos", "view"),
    "pago_dry_run": ("pagos", "create"),
    "pago_registrar": ("pagos", "create"),
    "pago_conciliar": ("pagos", "update"),
    "pago_liberar_credito": ("pagos", "update"),
    "pago_rechazar": ("pagos", "update"),
    # ── Finanzas (KPIs, comisiones, margen, devengo) — solo lectura CEO/Admin ──
    "finanzas_overview": ("finanzas", "view"),
    "finanzas_comisiones": ("finanzas", "view"),
    "finanzas_commission_by_month": ("finanzas", "view"),
    "finanzas_margin_scatter": ("finanzas", "view"),
    "finanzas_cliente": ("finanzas", "view"),
    "ceo_radiografia": ("finanzas", "view"),

    # Etapa 5 · Portal cliente — embarques (respeta el scope del token).
    "portal_embarques": ("expedientes", "view"),
    "portal_embarque":  ("expedientes", "view"),
    "portal_subir_documento": ("expedientes", "create"),

    # Etapa 5 · Comisiones por marca + flujo + saldo inicial.
    "finanzas_comisiones_por_marca": ("finanzas", "view"),
    "finanzas_flujo":                ("finanzas", "view"),
    "finanzas_saldo_inicial_set":    ("finanzas", "update"),
    "finanzas_arbitraje":            ("finanzas", "view"),

    # Etapa 6 · Objetivos y evolución de clientes
    "cliente_evolucion":             ("finanzas", "view"),
    "cliente_objetivos":             ("finanzas", "view"),
    "cliente_meta_set":              ("finanzas", "update"),
    "cliente_meta_listar":           ("finanzas", "view"),
    # ── Storage ────────────────────────────────────────────────────────────
    "storage_subir_archivo": ("storage", "create"),
    "storage_subir_base64": ("storage", "create"),
    "archivo_subir_url": ("storage", "create"),
    "artefacto_archivo_descargar": ("storage", "download_doc"),
    # ── Presentación (Ola 3.10 ampliada · 5 categorías, solo lectura) ──────
    # Dos grupos:
    #   · De datos (leen analytics/*)  → `analytics` (el enforcement del
    #     backend valida analytics.view para /api/analytics/*).
    #   · Genéricas (solo envían datos al motor presentation/render que
    #     valida `dashboard`) → `dashboard` (presente en todas las matrices,
    #     incl. client_b2b).
    "generar_grafico": ("dashboard", "view"),      # genérica
    "cashflow_chart": ("analytics", "view"),       # lee analytics/cashflow
    "margen_marcas_chart": ("analytics", "view"),  # lee analytics/margen_marcas (CEO-only backend)
    "aging_chart": ("analytics", "view"),          # lee analytics/aging
    "exposicion_chart": ("analytics", "view"),     # lee analytics/exposicion_clientes
    "render_tabla": ("dashboard", "view"),         # genérica
    "generar_reporte": ("dashboard", "view"),      # genérica
    "reporte_cobranza": ("analytics", "view"),     # lee analytics/aging
    "reporte_expedientes": ("analytics", "view"),  # lee analytics/by_status
    "dashboard_resumen": ("analytics", "view"),    # lee analytics/*
    "comparar": ("dashboard", "view"),             # genérica
    "exportar_xlsx": ("dashboard", "view"),        # genérica
    "exportar_csv": ("dashboard", "view"),         # genérica

    # Etapa 2 · Tareas (catálogo + agenda + mesa de trabajo)
    "tarea_catalogo_listar": ("tareas", "view"),
    "tarea_listar":          ("tareas", "view"),
    "tarea_obtener":         ("tareas", "view"),
    "tareas_mesa":           ("tareas", "view"),
    "tarea_crear":           ("tareas", "create"),
    "tarea_completar":       ("tareas", "update"),
    "tarea_reprogramar":     ("tareas", "update"),
    "tarea_cancelar":        ("tareas", "update"),
    "tarea_reasignar":       ("tareas", "update"),
    "tarea_agenda_usuario":  ("tareas", "view"),
    "tarea_vencidas":        ("tareas", "view"),

    # Etapa 3 · Correo (bandeja + contactos + envíos)
    "correo_mensaje_listar":   ("correo", "view"),
    "correo_mensaje_obtener":  ("correo", "view"),
    "correo_contacto_listar":  ("correo", "view"),
    "correo_envio_listar":     ("correo", "view"),
    "correo_contacto_crear":   ("correo", "create"),
    "correo_envio_crear":      ("correo", "create"),
    "correo_envio_enviar":     ("correo", "create"),
    "correo_envio_traducir":   ("correo", "update"),
    "correo_mensaje_importar": ("correo", "create"),

    # Etapa 1/backlog B8 · anular/recrear expediente
    "expediente_anular":  ("expedientes", "update"),
    "expediente_recrear": ("expedientes", "create"),

    # Etapa 4 · extracción de fechas + publicación al cliente
    "correo_extracciones_listar":    ("correo", "view"),
    "correo_extraccion_confirmar":   ("correo", "update"),
    "correo_extraccion_rechazar":    ("correo", "update"),
    "expediente_fechas_publicadas":  ("expedientes", "view"),
}


def _normalize_permissions(user: dict) -> dict:
    perms = (user or {}).get("permissions") or {}
    if isinstance(perms, dict):
        return perms
    if isinstance(perms, str):
        import json

        try:
            parsed = json.loads(perms)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    if isinstance(perms, list):
        return {"modules": perms}
    return {}


def allowed_tool_names(user: dict) -> set[str] | None:
    """Devuelve el set de tools permitidas para el usuario, o None si todas.

    None significa "sin restricción" (sin identidad, o modules=["*"] explícito
    en la matriz). Admin/superadmin NO reciben wildcard automático: se respeta
    la matriz real de core.roles.permissions que configura el CEO en /roles
    (si deshabilitó clientes.create para admin, la tool cliente_crear no
    aparece).

    Las tools son dinámicas según la matriz de permisos del rol: una tool se
    muestra solo si su (módulo, acción) tiene permiso (can_* = true). En una
    app de cliente se ocultan además las tools de gobernanza interna MWT
    (_GLOBAL_ONLY_TOOLS); el aislamiento de datos vive en el backend.
    """
    if not user:
        return None

    perms = _normalize_permissions(user)
    modules = perms.get("modules") or []
    actions = perms.get("actions") or []
    role = (user.get("role") or user.get("role_slug") or "")
    client_role = _is_client_role(role)

    if "*" in modules:
        # A2 · un cliente con wildcard tampoco recibe las tools prohibidas.
        allowed: set[str] | None = None if not client_role else set(TOOL_MODULES)
    elif not modules:
        # Rol sin matriz materializada: solo tools de introspección (seguro).
        allowed = {name for name, req in TOOL_MODULES.items() if req is None}
    else:
        allowed = set()
        for name, req in TOOL_MODULES.items():
            if req is None:
                allowed.add(name)
                continue
            module, action = req
            if module not in modules:
                continue
            if actions and "*" not in actions and f"{module}.{action}" not in actions:
                continue
            allowed.add(name)

    if allowed is None:
        return None

    # Ola 2 · 2.5 — guard anti-bypass: en una app de cliente (tenant resuelto),
    # las tools globales de introspección interna NO se listan aunque el rol
    # sea admin/superadmin. Un admin conectado a mcp-sondel opera como Sondel,
    # no como operador MWT global.
    from .identity import current_tenant

    if current_tenant().is_scoped:
        allowed -= _GLOBAL_ONLY_TOOLS

    # A2 · un rol de cliente nunca ve las tools de fases/backfill, tenga o no
    # el módulo `expedientes.view` (o wildcard) en su matriz.
    if client_role:
        allowed -= _CLIENT_FORBIDDEN_TOOLS

    # Guardarraíl: nada de la lista de bloqueo aparece, sea cual sea el rol.
    allowed -= set(_BLOCKED_TOOLS)

    return allowed


def is_tool_denied(name: str, allowed: set[str] | None) -> bool:
    """True si la llamada a `name` debe rechazarse para este set de tools.

    - Lista de bloqueo (`_BLOCKED_TOOLS`) → denegada para todos, siempre.
    - `allowed is None` → sin restricción (sin identidad o wildcard interno).
    - Escrituras fuera del set → denegadas (contrato original de `call_tool`).
    - A2 · tools de fases/backfill fuera del set → denegadas aunque sean lectura.

    El resto de lecturas se deja pasar: el backend las limita por rol y empresa.
    """
    if name in _BLOCKED_TOOLS:
        return True
    if allowed is None or name in allowed:
        return False
    requirement = TOOL_MODULES.get(name)
    return name in _CLIENT_FORBIDDEN_TOOLS or (
        requirement is not None and requirement[1] in _MUTATING_ACTIONS
    )


class RbacFastMCP(FastMCP):
    """FastMCP que filtra `list_tools` por el rol del usuario conectado.

    Sin identidad (ServiceToken / registro) → todas. Con identidad → solo las
    tools del rol. Fail-closed: identidad inválida → lista vacía.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Ola 4 · instrucciones dinámicas por rol: se inyectan en el
        # `initialize` (create_initialization_options) para que el host
        # (Claude/ChatGPT/Antigravity) las muestre como contexto del sistema.
        # Así la IA opera según el rol/permisos sin descargar las Skills-MCP.
        orig = self._mcp_server.create_initialization_options

        def _patched(notification_options=None, experimental_capabilities=None):
            try:
                self._mcp_server.instructions = self._role_instructions()
            except Exception as exc:  # noqa: BLE001 - nunca romper initialize
                log.warning("role instructions falló: %s", exc)
            return orig(notification_options, experimental_capabilities)

        self._mcp_server.create_initialization_options = _patched

    def _role_instructions(self) -> str | None:
        """Construye las instrucciones de operación según el rol resuelto."""
        try:
            user = get_identity_user()
        except IdentityMintingError:
            return (
                "Servidor MCP de MWT.ONE. Tu identidad no pudo resolverse; "
                "no se listarán tools (fail-closed)."
            )
        except Exception:  # noqa: BLE001
            user = None

        if not user:
            return (
                "Servidor MCP de MWT.ONE (Consola). Sin usuario autenticado: "
                "se opera con el token de servicio."
            )

        role = (user.get("role") or user.get("role_slug") or "?").lower()
        perms = user.get("permissions") or {}
        modules = perms.get("modules") or []
        allowed = allowed_tool_names(user)
        n_tools = len(allowed) if allowed is not None else None

        lines = [
            "Servidor MCP de MWT.ONE (Consola).",
            f"Tu rol de acceso es: **{role}**.",
        ]
        if modules and "*" not in modules:
            lines.append(f"Módulos habilitados: {', '.join(sorted(modules))}.")
        lines.append(
            "Solo podés usar las tools visibles en tu listado (ya filtradas por tu rol "
            "y por la matriz de permisos). No intentes invocar tools fuera de tu rol: "
            "el backend las rechaza."
        )
        if n_tools is not None:
            lines.append(f"Tools disponibles para tu rol: {n_tools}.")
        lines.append(
            "Antes de operar, confirmá tu identidad y rol con `mwt_whoami`. "
            "Para la guía operativa completa de tu rol (flujos + anti-patrones), "
            "usá la tool `mwt_guia_rol`."
        )
        return "\n".join(lines)

    async def list_tools(self) -> list[MCPTool]:
        tools = await super().list_tools()
        if not settings.rbac_filter:
            return tools
        try:
            user = get_identity_user()
        except IdentityMintingError as exc:
            # Fail-closed: identidad propagada pero sin JWT válido. El usuario
            # (inactivo/borrado) o el ServiceToken (vencido/revocado) no debe
            # ver ni usar tools. Se lanza un error explícito en vez de
            # devolver []: la lista vacía se mostraba como "el conector no
            # tiene herramientas disponibles" y ocultaba la causa real.
            log.error("list_tools fail-closed: %s", exc)
            raise RuntimeError(
                "MCP_AUTH_FAILED: no se pudo emitir una sesión MCP contra el "
                "backend. La credencial de servicio o la identidad del usuario "
                f"fueron rechazadas. Detalle: {exc}. Revisá la vigencia del "
                "ServiceToken (POST /api/auth/service-token/renew/) y que el "
                "usuario siga activo con acceso MCP."
            ) from exc
        except Exception as exc:  # noqa: BLE001
            # Error inesperado al resolver identidad → fail-closed con error.
            log.exception("list_tools: no se pudo resolver identidad")
            raise RuntimeError(
                "MCP_AUTH_UNAVAILABLE: no se pudo validar tu identidad contra "
                f"el backend. Detalle: {exc}"
            ) from exc

        if user is None:
            # Sin identidad también se respeta la lista de bloqueo: el guardarraíl
            # no depende del rol.
            return [t for t in tools if t.name not in _BLOCKED_TOOLS]

        allowed = allowed_tool_names(user)
        if allowed is None:
            return [t for t in tools if t.name not in _BLOCKED_TOOLS]

        filtered = [t for t in tools if t.name in allowed and t.name not in _BLOCKED_TOOLS]
        log.info(
            "list_tools RBAC: %d/%d tools para %s (rol=%s)",
            len(filtered), len(tools),
            (user.get("email") or user.get("id") or "?"),
            (user.get("role") or user.get("role_slug") or "?"),
        )
        return filtered

    def _allowed_tools_for_call(self) -> set[str] | None:
        """Tools que este request puede invocar, o None si no hay restricción.

        Levanta `IdentityMintingError` cuando hay identidad pero el backend la
        rechaza, para que la llamada falle cerrada igual que el listado.
        """
        if not settings.rbac_filter:
            return None
        user = get_identity_user()
        if user is None:
            return None
        return allowed_tool_names(user)

    async def call_tool(self, name: str, arguments: dict | None = None, **kwargs):
        """Ejecuta una tool de escritura solo si el rol la permite.

        `list_tools` filtraba el catálogo, pero una llamada directa a una tool
        oculta llegaba al backend y dependía de su 403. Las acciones que
        modifican datos (create/update/delete/upload_doc) se rechazan aquí
        antes de tocar la API. Las de lectura se dejan pasar: el backend ya
        las limita por rol y por empresa, y así un cliente conserva las
        consultas que su matriz sí le concede aunque el mapa no las enumere.
        """
        try:
            allowed = self._allowed_tools_for_call()
        except IdentityMintingError as exc:
            raise PermissionError(f"IDENTITY_REJECTED: {exc}") from exc
        except Exception as exc:  # noqa: BLE001 - falla cerrada ante identidad rota
            log.warning("call_tool: no se pudo resolver identidad: %s", exc)
            raise PermissionError(
                "IDENTITY_UNAVAILABLE: no se pudo resolver tu identidad para esta llamada."
            ) from exc
        if is_tool_denied(name, allowed):
            bloqueo = tool_block_reason(name)
            if bloqueo:
                log.warning("call_tool RBAC: %s bloqueada (%s)", name, bloqueo.get("ajuste"))
                raise PermissionError(
                    f"TOOL_BLOQUEADA ({bloqueo.get('ajuste')}): {bloqueo.get('motivo')} "
                    f"Alternativa: {bloqueo.get('alternativa')}"
                )
            log.warning("call_tool RBAC: %s denegada por rol", name)
            raise PermissionError(
                f"TOOL_NOT_ALLOWED: tu rol no permite la herramienta '{name}'."
            )
        return await super().call_tool(name, arguments, **kwargs)
