#!/usr/bin/env python3
"""
Script para GitHub Actions — Fetch ROFEX → Supabase
Corre automáticamente a las 8:00 AM ARS (11:00 UTC) cada día hábil.
"""

import http.cookiejar
import json
import os
import urllib.request
import urllib.parse
from datetime import datetime, timedelta, timezone

# ── Configuración ────────────────────────────────────────────────
ROFEX_BASE   = "https://rofex.primary.ventures"
AR_OFFSET    = timezone(timedelta(hours=-3))
DIAS_ATRAS   = 45  # temporal para carga histórica — volver a 7 después

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]

CONTRATOS = [
    "ABR26", "MAY26", "JUN26", "JUL26", "AGO26",
    "SEP26", "OCT26", "NOV26", "DIC26",
    "ENE27", "FEB27", "MAR27", "ABR27", "MAY27", "JUN27",
]

# ── Sesión HTTP (cookie jar para ROFEX) ──────────────────────────
def get_opener():
    jar    = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    opener.addheaders = [
        ("User-Agent",
         "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
         "AppleWebKit/537.36 (KHTML, like Gecko) "
         "Chrome/124.0.0.0 Safari/537.36"),
        ("Accept-Language", "es-AR,es;q=0.9,en;q=0.8"),
        ("Referer", ROFEX_BASE + "/fyo/futurosfinancieros"),
    ]
    try:
        req = urllib.request.Request(
            ROFEX_BASE + "/fyo/futurosfinancieros",
            headers={"Accept": "text/html,application/xhtml+xml"}
        )
        opener.open(req, timeout=20)
        print("  ✅ Sesión anónima obtenida")
    except Exception as e:
        print(f"  ⚠️  Advertencia al iniciar sesión: {e}")
    return opener


# ── Fetch de cierres desde ROFEX ────────────────────────────────
def fetch_series_contrato(opener, contrato, desde_fecha):
    sec_id = f"rx_DDF_DLR_{contrato}"
    from_s = desde_fecha.strftime("%Y-%m-%dT00:00:00Z")
    to_s   = datetime.now(timezone.utc).strftime("%Y-%m-%dT23:59:59Z")
    url = (
        f"{ROFEX_BASE}/api/v2/series/securities/{sec_id}"
        f"?resolution=D"
        f"&from={urllib.parse.quote(from_s)}"
        f"&to={urllib.parse.quote(to_s)}"
    )
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with opener.open(req, timeout=25) as r:
        data = json.loads(r.read().decode("utf-8"))
    return [
        {"fecha": s["d"][:10], "contrato": contrato, "precio": s["c"]}
        for s in data.get("series", [])
        if s.get("c") is not None
    ]


# ── Forward fill: completa días sin precio con el último conocido ─
def forward_fill(todos_registros):
    """
    Para cada contrato, rellena los días sin cierre usando el último
    precio disponible (forward fill). Solo rellena fechas que existen
    en al menos otro contrato — no inventa fechas fuera del mercado.
    """
    from collections import defaultdict

    # Todas las fechas de trading (unión de todos los contratos)
    all_dates = sorted(set(r["fecha"] for r in todos_registros))

    # Agrupar precios por contrato
    por_contrato = defaultdict(dict)
    for r in todos_registros:
        por_contrato[r["contrato"]][r["fecha"]] = r["precio"]

    resultado = []
    for contrato, precios in por_contrato.items():
        ultimo = None
        for fecha in all_dates:
            if fecha in precios:
                ultimo = precios[fecha]
                resultado.append({"fecha": fecha, "contrato": contrato, "precio": ultimo})
            elif ultimo is not None:
                # Día sin cierre → replicar último precio conocido
                resultado.append({"fecha": fecha, "contrato": contrato, "precio": ultimo})

    filled = len(resultado) - len(todos_registros)
    if filled > 0:
        print(f"  📅 Forward fill: {filled} días rellenados")
    return resultado


# ── Escribir en Supabase ─────────────────────────────────────────
def delete_desde_supabase(desde_fecha):
    """Borra todos los cierres desde una fecha para re-insertar frescos."""
    desde_str = desde_fecha.strftime("%Y-%m-%d")
    url = f"{SUPABASE_URL}/rest/v1/cierres?fecha=gte.{desde_str}"
    req = urllib.request.Request(url, method="DELETE")
    req.add_header("apikey",        SUPABASE_KEY)
    req.add_header("Authorization", f"Bearer {SUPABASE_KEY}")
    req.add_header("Prefer",        "return=minimal")
    with urllib.request.urlopen(req, timeout=30) as r:
        r.read()

def insert_supabase(registros):
    """Inserta cierres en Supabase (sin duplicados porque borramos antes)."""
    if not registros:
        return 0

    url  = f"{SUPABASE_URL}/rest/v1/cierres"
    data = json.dumps(registros).encode("utf-8")
    req  = urllib.request.Request(url, data=data, method="POST")
    req.add_header("apikey",        SUPABASE_KEY)
    req.add_header("Authorization", f"Bearer {SUPABASE_KEY}")
    req.add_header("Content-Type",  "application/json")
    req.add_header("Prefer",        "return=minimal")

    with urllib.request.urlopen(req, timeout=60) as r:
        r.read()
    return len(registros)


# ── Main ─────────────────────────────────────────────────────────
def main():
    ahora = datetime.now(AR_OFFSET)
    print(f"[{ahora.strftime('%Y-%m-%d %H:%M')} ARS] Iniciando fetch ROFEX → Supabase")

    opener  = get_opener()
    desde   = datetime.now(timezone.utc) - timedelta(days=DIAS_ATRAS)

    todos       = []
    exitosos    = []
    con_error   = []

    for contrato in CONTRATOS:
        try:
            cierres = fetch_series_contrato(opener, contrato, desde)
            if cierres:
                todos.extend(cierres)
                exitosos.append(contrato)
                print(f"  {contrato}: {len(cierres)} días · último {cierres[-1]['precio']}")
            else:
                print(f"  {contrato}: sin datos en el período")
        except Exception as e:
            con_error.append(contrato)
            print(f"  {contrato}: ❌ {e}")

    if not todos:
        print("❌ No se obtuvo ningún dato. Verificá la conexión.")
        raise SystemExit(1)

    todos = forward_fill(todos)

    print(f"\n🗑️  Borrando registros desde {desde.strftime('%Y-%m-%d')}...")
    delete_desde_supabase(desde)
    print(f"💾 Insertando {len(todos)} registros...")
    insert_supabase(todos)

    print(f"\n✅ {len(todos)} registros enviados a Supabase")
    print(f"   Contratos OK: {exitosos}")
    if con_error:
        print(f"   Con error:    {con_error}")


if __name__ == "__main__":
    main()
