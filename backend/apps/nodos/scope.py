"""
apps.nodos.scope — visibilidad de NODOS para el Portal B2B.

Un `client_b2b` NO puede leer los nodos (ni sus artefactos) de otro cliente.
Antes de esto, `GET /api/nodos/{id}/builder-artifacts/` solo filtraba por
`publicado`: cualquier cliente autenticado que conociera el id de un nodo veía
sus artefactos y, peor, podía descargar sus archivos
(`/api/storage/download/?key=artifact-field/...`), porque
`_user_can_access_key` sólo resolvía documentos de expediente.

Regla de visibilidad para un cliente (la más laxa que sigue siendo segura):

  1. el nodo es de una empresa del usuario (`legal_entity_owner_id`), o
  2. el nodo tiene (o tuvo) asignaciones activas de expedientes del usuario.

Staff interno, admin/CEO y superusuario: sin restricción.
"""
from __future__ import annotations

import logging

from django.db import connection

log = logging.getLogger(__name__)


def client_can_see_nodo(user, nodo_id) -> bool:
    """True si `user` puede ver el nodo. Fail-closed ante cualquier duda."""
    if not user or not getattr(user, "is_authenticated", False):
        return False

    from apps.core.permissions import _is_client_viewer
    from apps.core.scoped_querysets import _is_bypass, scoped_expediente_ids

    if _is_bypass(user) or not _is_client_viewer(user):
        return True

    try:
        leis = {str(x) for x in (getattr(user, "legal_entity_ids", None) or [])}
    except Exception:  # noqa: BLE001
        leis = set()

    try:
        with connection.cursor() as c:
            c.execute(
                "SELECT legal_entity_owner_id FROM nodos.nodo WHERE id = %s::uuid",
                [str(nodo_id)],
            )
            row = c.fetchone()
        if not row:
            return False
        if row[0] and str(row[0]) in leis:
            return True

        exp_ids = scoped_expediente_ids(user)
        if exp_ids is None:
            return True
        if not exp_ids:
            return False

        with connection.cursor() as c:
            c.execute(
                """
                SELECT 1
                  FROM inventario.expediente_nodo_assignment
                 WHERE nodo_id = %s::uuid
                   AND is_active = TRUE
                   AND expediente_id = ANY(%s::uuid[])
                 LIMIT 1
                """,
                [str(nodo_id), list(exp_ids)],
            )
            return c.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 - fail-closed
        log.warning("client_can_see_nodo(%s) falló: %s", nodo_id, exc)
        return False


def client_can_see_artifact_key(user, key: str) -> bool | None:
    """Resuelve si el `key` es un archivo de artefacto y si el usuario lo ve.

    Devuelve:
      · None  → el key no corresponde a ningún artefacto (no es de este gate).
      · True  → es de un artefacto visible para el usuario.
      · False → es de un artefacto que el usuario NO debe ver.
    """
    if not key:
        return None
    try:
        with connection.cursor() as c:
            c.execute(
                """
                SELECT nodo_id, publicado
                  FROM nodos.builder_artifact_instance
                 WHERE is_active = TRUE
                   AND position(%s in data::text) > 0
                 LIMIT 1
                """,
                [str(key)],
            )
            row = c.fetchone()
    except Exception as exc:  # noqa: BLE001
        log.warning("client_can_see_artifact_key(%s) falló: %s", key[:60], exc)
        return False

    if not row:
        return None

    nodo_id, publicado = row
    from apps.core.permissions import _is_client_viewer

    if not _is_client_viewer(user):
        return True
    if not publicado:
        return False
    return client_can_see_nodo(user, nodo_id)
