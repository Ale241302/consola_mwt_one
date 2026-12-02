"""Genera la tabla canónica tools por rol x empresa (CSV) desde el MCP real.

Requiere la matriz de cada rol (exportada de core.roles) en /tmp/roles_matrix.json.
Uso (dentro del contenedor MCP):
    PYTHONPATH=/app python /app/scripts/mcp_tools_por_rol.py
"""
import csv
import json

from mwt_mcp.identity import Tenant, set_tenant
from mwt_mcp.tool_rbac import TOOL_MODULES, allowed_tool_names

MATRIZ = "/tmp/roles_matrix.json"
MATRIZ_SALIDA = "/tmp/tools_por_rol_y_empresa.csv"
EMPRESA_EJEMPLO = ("Sondel", "c588c410-468a-4d54-b676-3bec174eb39d")


def catalogo(role, permissions, tenant=None):
    set_tenant(tenant or Tenant())
    allowed = allowed_tool_names({"role": role, "permissions": permissions})
    return sorted(t for t in TOOL_MODULES if allowed is None or t in allowed)


def main():
    with open(MATRIZ, encoding="utf-8") as f:
        roles = json.load(f)

    filas = []
    for slug in sorted(roles):
        perms = roles[slug] or {}
        sin = catalogo(slug, perms)
        con = catalogo(slug, perms, Tenant(client_id=EMPRESA_EJEMPLO[1], client_name=EMPRESA_EJEMPLO[0]))
        filas.append((slug, "sin_empresa", len(sin), sin))
        filas.append((slug, f"con_empresa({EMPRESA_EJEMPLO[0]})", len(con), con))
        quitadas = sorted(set(sin) - set(con))
        print(f"{slug:<12} sin={len(sin):>3}  con={len(con):>3}  quita={quitadas}")

    with open(MATRIZ_SALIDA, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["rol", "empresa", "n_tools", "tools"])
        for slug, empresa, n, tools in filas:
            w.writerow([slug, empresa, n, "|".join(tools)])

    print("\nCSV:", MATRIZ_SALIDA, "| filas:", len(filas))


if __name__ == "__main__":
    main()
