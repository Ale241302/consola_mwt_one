"""Factura comercial y visibilidad por rol (2026-12-02).

Contexto: un client_b2b (compras2@sondelsa.com) pidiendo "la factura" tiene que
recibir SU factura — el documento con audiencia CLIENT — nunca:

  · el documento MWT_INTERNAL/ADMIN_ONLY (precio interno, costo y margen), ni
  · el `factura_payload`, que es la materia prima del generador y trae
    `unit_price_mwt`, `unit_cost_usd`, `landed_cost_usd` y `cost_share_usd`.

El binario se firma con el token de SERVICIO, así que el gate del backend no
alcanza: el MCP tiene que validar el documento contra el rol antes de firmar.
"""
from __future__ import annotations

from mwt_mcp import server
from mwt_mcp.redact import client_can_see_documento
from mwt_mcp.tool_rbac import allowed_tool_names


# ── Visibilidad del documento ──────────────────────────────────────────────── #
def test_cliente_solo_ve_documentos_cliente():
    assert client_can_see_documento({"kind": "FACTURA", "audience": "CLIENT"})
    assert client_can_see_documento({"kind": "PROFORMA", "audience": "CLIENT"})


def test_cliente_no_ve_documentos_internos():
    assert not client_can_see_documento({"kind": "FACTURA", "audience": "MWT_INTERNAL"})
    assert not client_can_see_documento({"kind": "FACTURA", "audience": "ADMIN_ONLY"})
    assert not client_can_see_documento({"kind": "PROFORMA", "audience": "FABRICA"})
    # Kind interno aunque la audiencia diga CLIENT (confirmación SAP).
    assert not client_can_see_documento({"kind": "ART-04", "audience": "CLIENT"})


def test_documento_descargar_bloquea_interno_para_cliente(monkeypatch):
    doc = {
        "id": "d1",
        "kind": "FACTURA",
        "audience": "MWT_INTERNAL",
        "storage_url": "documento/d1/Factura_PF_2488-2026_MWT.html",
    }
    monkeypatch.setattr(server.api, "get", lambda path: doc)
    monkeypatch.setattr(server, "_current_role", lambda: "client_b2b")
    out = server.documento_descargar("d1")
    assert out.get("error") is True
    assert out.get("status") == 404


def test_documento_descargar_no_firma_para_admin(monkeypatch):
    """El admin/CEO no se ve afectado por el gate de cliente."""
    doc = {
        "id": "d1",
        "kind": "FACTURA",
        "audience": "MWT_INTERNAL",
        "storage_url": "documento/d1/Factura.html",
    }
    monkeypatch.setattr(server.api, "get", lambda path: doc)
    monkeypatch.setattr(server, "_current_role", lambda: "admin")
    monkeypatch.setattr(server, "_descarga_link", lambda key, ttl: {"url": "https://x/y", "key": key})
    out = server.documento_descargar("d1")
    assert out.get("url") == "https://x/y"


# ── Catálogo de tools ─────────────────────────────────────────────────────── #
def test_factura_payload_no_esta_en_el_catalogo_del_cliente():
    user = {
        "role": "client_b2b",
        "permissions": {
            "modules": ["expedientes", "clientes", "documentos"],
            "actions": [],
        },
    }
    allowed = allowed_tool_names(user)
    assert allowed is not None
    assert "factura_payload" not in allowed
    # Las que sí necesita para responder "dame mi factura".
    assert "documento_listar" in allowed
    assert "documento_descargar" in allowed
