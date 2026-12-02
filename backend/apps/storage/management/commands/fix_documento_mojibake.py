"""
=====================================================================
MWT.ONE · management command · fix_documento_mojibake

Repara los documentos de texto (HTML/TXT/CSV/JSON) que quedaron con
UTF-8 double-encoded ("EmisiÃ³n" en vez de "Emisión").

El 2026-11-09 un agente generó 70+ facturas comerciales de MWT con ese
defecto de codificación. Este comando las repara sin volver a generarlas:
lee el objeto de MinIO, invierte el double-encoding y lo vuelve a subir.

Uso:
    python manage.py fix_documento_mojibake                 # dry-run (no escribe)
    python manage.py fix_documento_mojibake --apply         # repara
    python manage.py fix_documento_mojibake --apply --backup  # + copia de respaldo en MinIO
    python manage.py fix_documento_mojibake --kind FACTURA
    python manage.py fix_documento_mojibake --expediente <uuid>

Respaldo: con --backup, antes de sobrescribir copia el original a
`_mojibake_backup/<key original>` (mismo bucket), así el cambio es reversible.
=====================================================================
"""
from __future__ import annotations

import io

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import connection

from apps.storage import mojibake
from apps.storage.services import get_object_stream, put_object_stream


class Command(BaseCommand):
    help = "Repara documentos de texto con UTF-8 double-encoded (mojibake)"

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true",
                            help="Escribe los cambios (sin esto es dry-run)")
        parser.add_argument("--backup", action="store_true",
                            help="Copia el original a _mojibake_backup/<key> antes de reemplazar")
        parser.add_argument("--kind", default=None,
                            help="Filtra por kind (ej. FACTURA, PROFORMA)")
        parser.add_argument("--expediente", default=None,
                            help="Filtra por expediente_id (uuid)")

    def handle(self, *args, **options):
        apply_changes = options["apply"]
        backup = options["backup"]
        kind = (options["kind"] or "").strip().upper() or None
        expediente = options["expediente"]

        sql = """
            SELECT id, expediente_id, kind, audience, codigo, file_ext,
                   storage_url, file_size_bytes, created_at
              FROM expedientes.documento
             WHERE is_active = TRUE
               AND lower(coalesce(file_ext, '')) = ANY(%s)
               AND coalesce(storage_url, '') <> ''
               AND storage_url NOT LIKE 'dynamic://%%'
        """
        params: list = [list(mojibake.TEXT_EXTS)]
        if kind:
            sql += " AND kind = %s"
            params.append(kind)
        if expediente:
            sql += " AND expediente_id = %s::uuid"
            params.append(expediente)
        sql += " ORDER BY created_at DESC"

        with connection.cursor() as c:
            c.execute(sql, params)
            rows = c.fetchall()

        prefix = "" if apply_changes else "[DRY-RUN] "
        self.stdout.write(f"{prefix}documentos de texto a revisar: {len(rows)}")

        fixed = 0
        skipped = 0
        failed = 0
        for (doc_id, exp_id, doc_kind, audience, codigo, ext,
             key, size, created_at) in rows:
            try:
                resp = get_object_stream(key)
                if resp is None:
                    self.stdout.write(self.style.WARNING(f"  ! storage no disponible: {key}"))
                    failed += 1
                    continue
                try:
                    data = resp.read()
                finally:
                    try:
                        resp.close()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                self.stdout.write(self.style.WARNING(f"  ! no se pudo leer {key}: {exc}"))
                failed += 1
                continue

            new_data, n = mojibake.repair_bytes(data)
            if not n:
                skipped += 1
                continue

            name = f"{codigo} ({doc_kind}/{audience})"
            self.stdout.write(
                f"{prefix}{self.style.SUCCESS('reparar')} {name}: "
                f"{n} secuencias · {len(data)} → {len(new_data)} bytes · {created_at:%Y-%m-%d %H:%M}"
            )
            if not apply_changes:
                fixed += 1
                continue

            if backup:
                bkey = f"_mojibake_backup/{key}"
                up = put_object_stream(
                    key=bkey,
                    file_stream=io.BytesIO(data),
                    content_type="application/octet-stream",
                    length=len(data),
                )
                if not up.get("ok"):
                    self.stdout.write(self.style.ERROR(
                        f"  x backup falló ({bkey}): {up.get('error')} — no se toca el original"
                    ))
                    failed += 1
                    continue

            up = put_object_stream(
                key=key,
                file_stream=io.BytesIO(new_data),
                content_type="text/html; charset=utf-8" if ext in ("html", "htm") else "text/plain; charset=utf-8",
                length=len(new_data),
            )
            if not up.get("ok"):
                self.stdout.write(self.style.ERROR(f"  x subida falló: {up.get('error')}"))
                failed += 1
                continue

            with connection.cursor() as c:
                c.execute(
                    "UPDATE expedientes.documento SET file_size_bytes = %s, updated_at = now() WHERE id = %s",
                    [len(new_data), str(doc_id)],
                )
            fixed += 1

        self.stdout.write(self.style.SUCCESS(
            f"{prefix}listo: reparados={fixed} sanos={skipped} errores={failed}"
        ))
        if not apply_changes and fixed:
            self.stdout.write("(dry-run: vuelve a correr con --apply para escribir)")
