"""
apps.nodos.scope — visibilidad de NODOS y ARTEFACTOS para el Portal B2B.

Un `client_b2b` NO puede leer los nodos (ni sus artefactos) de otro cliente.
Antes de esto, `GET /api/nodos/{id}/builder-artifacts/` solo filtraba por
`publicado`: cualquier cliente autenticado que conociera el id de un nodo veía
sus artefactos y podía descargar sus archivos
(`/api/storage/download/?key=artifact-field/...`), porque
`_user_can_access_key` sólo resolvía documentos de expediente.

Granularidad (verificada con el modelo real):

  · NODO: el cliente lo "ve" si es de su empresa (`legal_entity_owner_id`) o si
    tiene carga suya asignada (`inventario.expediente_nodo_assignment`).
    Eso sólo habilita endpoints de nivel nodo; NO habilita sus artefactos.
  · ARTEFACTO: además, el artefacto tiene que estar `publicado` y sus líneas
    (`nodos.builder_artifact_line`) tienen que ser de expedientes del cliente.
    Un almacén compartido (MOIN_L tiene 29 asignaciones de varios clientes)
    no debe exponer el BL/factura de otro cliente.

Staff interno, admin/CEO y superusuario: sin restricción.
"""
from __future__ import annotations

import logging

from django.db import connection

log = logging.getLogger(__name__)


def _client_exp_ids(user):
    """IDs de expedientes del cliente, o None si no hay restricción."""
    from apps.core.scoped_querysets import scoped_expediente_ids

    exp_ids = scoped_expediente_ids(user)
    if exp_ids is None:
        return None
    return {str(x) for x in exp_ids}


def _node_owner_id(nodo_id):
    with connection.cursor() as c:
        c.execute(
            "SELECT legal_entity_owner_id FROM nodos.nodo WHERE id = %s::uuid",
            [str(nodo_id)],
        )
        row = c.fetchone()
    return str(row[0]) if row and row[0] else None


def client_can_see_nodo(user, nodo_id) -> bool:
    """True si `user` puede ver el nodo. Fail-closed ante cualquier duda."""
    if not user or not getattr(user, "is_authenticated", False):
        return False

    from apps.core.permissions import _is_client_viewer
    from apps.core.scoped_querysets import _is_bypass

    if _is_bypass(user) or not _is_client_viewer(user):
        return True

    try:
        leis = {str(x) for x in (getattr(user, "legal_entity_ids", None) or [])}
        owner = _node_owner_id(nodo_id)
        if owner is None:
            # Si el nodo no existe, el owner también es None: verificamos.
            with connection.cursor() as c:
                c.execute("SELECT 1 FROM nodos.nodo WHERE id = %s::uuid", [str(nodo_id)])
                if c.fetchone() is None:
                    return False
        if owner and owner in leis:
            return True

        exp_ids = _client_exp_ids(user)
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


def client_can_see_artifact(user, artifact_id, publicado: bool, nodo_id=None) -> bool:
    """True si `user` puede ver ese artefacto concreto.

    Para un cliente exige: publicado + (nodo de su empresa o líneas del
    artefacto con expedientes suyos).
    """
    if not user or not getattr(user, "is_authenticated", False):
        return False

    from apps.core.permissions import _is_client_viewer
    from apps.core.scoped_querysets import _is_bypass

    if _is_bypass(user) or not _is_client_viewer(user):
        return True
    if not publicado:
        return False

    try:
        leis = {str(x) for x in (getattr(user, "legal_entity_ids", None) or [])}
        if nodo_id:
            owner = _node_owner_id(nodo_id)
            if owner and owner in leis:
                return True

        exp_ids = _client_exp_ids(user)
        if exp_ids is None:
            return True
        if not exp_ids:
            return False

        with connection.cursor() as c:
            c.execute(
                """
                SELECT 1
                  FROM nodos.builder_artifact_line
                 WHERE builder_artifact_instance_id = %s::uuid
                   AND is_active = TRUE
                   AND expediente_id = ANY(%s::uuid[])
                 LIMIT 1
                """,
                [str(artifact_id), list(exp_ids)],
            )
            return c.fetchone() is not None
    except Exception as exc:  # noqa: BLE001 - fail-closed
        log.warning("client_can_see_artifact(%s) falló: %s", artifact_id, exc)
        return False


def client_artifact_ids(user) -> list[str] | None:
    """IDs de artefactos cuyas líneas son de expedientes del cliente.

    None = sin restricción (staff/admin). Lista vacía = no ve ninguno.
    """
    exp_ids = _client_exp_ids(user)
    if exp_ids is None:
        return None
    if not exp_ids:
        return []
    with connection.cursor() as c:
        c.execute(
            """
            SELECT DISTINCT builder_artifact_instance_id::text
              FROM nodos.builder_artifact_line
             WHERE is_active = TRUE
               AND expediente_id = ANY(%s::uuid[])
            """,
            [list(exp_ids)],
        )
        return [r[0] for r in c.fetchall()]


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
                SELECT id, nodo_id, publicado
                  FROM nodos.builder_artifact_instance
                 WHERE is_active = TRUE
                   AND position(%s in data::text) > 0
                 LIMIT 1
                """,
                [str(key)],
            )
            row = c.fetchone()
    except Exception as exc:  # noqa: BLE001
        log.warning("client_can_see_artifact_key(%s) falló: %s", str(key)[:60], exc)
        return False

    if not row:
        return None

    return client_can_see_artifact(user, row[0], bool(row[2]), nodo_id=row[1])
