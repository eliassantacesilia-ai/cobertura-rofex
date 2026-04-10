#!/usr/bin/env python3
"""
Script para GitHub Actions — Fetch ROFEX → Supabase
Corre automáticamente a las 8:00 AM ARS (11:00 UTC) cada día hábil.

Estrategia: INSERT con ignore-duplicates (nunca borra datos existentes).
Forward fill semilla con el último precio conocido de Supabase.
"""

import http.cookiejar
import json
import os
import urllib.request
import urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone

# ── Configuración ────────────────────────────────────────────────
ROFEX_BASE   = "https://rofex.primary.ventures"
AR_OFFSET    = timezone(timedelta(hours=-3))
DIAS_ATRAS   = 30   # temporal para recuperar datos — volver a 7 después

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_KEY"]

CONTRATOS = [
    "ABR26", "MAY26", "JUN26", "JUL26", "AGO26",
    "SEP26", "OCT26", "NOV26", "DIC26",
    "ENE27", "FEB27", "MAR27", "ABR27", "MAY27", "JUN27",
]

SB_HEADERS = {
    "apikey":        SUPABASE_KEY,
    "Authorization": f"Bearer {SUPABASE_KEY}",
    "Content-Type":  "application/json",
}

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


# ── Último precio conocido por contrato (semilla para forward fill) ─
def get_ultimos_precios(desde_fecha):
    """
    Para cada contrato, busca en Supabase el último precio conocido
    ANTES del período que vamos a procesar. Sirve como semilla del
    forward fill para contratos que no operaron en el período.
    """
    desde_str = desde_fecha.strftime("%Y-%m-%d")
    ultimos = {}
    for contrato in CONTRATOS:
        url = (
            f"{SUPABASE_URL}/rest/v1/cierres"
            f"?contrato=eq.{contrato}"
            f"&fecha=lt.{desde_str}"
            f"&order=fecha.desc&limit=1&select=precio"
        )
        req = urllib.request.Request(url)
        for k, v in SB_HEADERS.items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read())
            if data:
                ultimos[contrato] = data[0]["precio"]
        except Exception:
            pass  # si falla, el forward fill simplemente no tiene semilla
    return ultimos


# ── Forward fill ────────────────────────────────────────────────
def forward_fill(todos_registros, ultimos_conocidos):
    """
    Para cada contrato, rellena los días de trading sin precio usando
    el último precio disponible. La semilla inicial viene de Supabase.
    Solo usa fechas donde al menos un contrato tiene precio real.
    """
    all_dates = sorted(set(r["fecha"] for r in todos_registros))
    if not all_dates:
        return todos_registros

    por_contrato = defaultdict(dict)
    for r in todos_registros:
        por_contrato[r["contrato"]][r["fecha"]] = r["precio"]

    resultado = []
    filled = 0
    for contrato in CONTRATOS:
        ultimo = ultimos_conocidos.get(contrato)
        for fecha in all_dates:
            if fecha in por_contrato.get(contrato, {}):
                ultimo = por_contrato[contrato][fecha]
                resultado.append({"fecha": fecha, "contrato": contrato, "precio": ultimo})
            elif ultimo is not None:
                resultado.append({"fecha": fecha, "contrato": contrato, "precio": ultimo})
                filled += 1

    if filled > 0:
        print(f"  📅 Forward fill: {filled} entradas generadas")
    return resultado


# ── Insertar en Supabase (nunca borra, ignora duplicados) ────────
def insert_supabase(registros):
    """Inserta cierres nuevos. Si ya existe (fecha+contrato), lo ignora."""
    if not registros:
        return 0

    # Procesar en lotes de 500 para evitar timeouts
    lote = 500
    total = 0
    for i in range(0, len(registros), lote):
        chunk = registros[i:i+lote]
        url   = f"{SUPABASE_URL}/rest/v1/cierres?on_conflict=fecha,contrato"
        data  = json.dumps(chunk).encode("utf-8")
        req   = urllib.request.Request(url, data=data, method="POST")
        for k, v in SB_HEADERS.items():
            req.add_header(k, v)
        req.add_header("Prefer", "resolution=ignore-duplicates,return=minimal")
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()
        total += len(chunk)

    return total


# ── Main ─────────────────────────────────────────────────────────
def main():
    ahora = datetime.now(AR_OFFSET)
    print(f"[{ahora.strftime('%Y-%m-%d %H:%M')} ARS] Iniciando fetch ROFEX → Supabase")

    opener = get_opener()
    desde  = datetime.now(timezone.utc) - timedelta(days=DIAS_ATRAS)

    # Buscar último precio conocido por contrato (semilla forward fill)
    print("  🔍 Obteniendo últimos precios conocidos de Supabase...")
    ultimos = get_ultimos_precios(desde)
    print(f"     Semillas disponibles: {len(ultimos)}/{len(CONTRATOS)} contratos")

    todos     = []
    exitosos  = []
    sin_datos = []
    con_error = []

    for contrato in CONTRATOS:
        try:
            cierres = fetch_series_contrato(opener, contrato, desde)
            if cierres:
                todos.extend(cierres)
                exitosos.append(contrato)
                print(f"  {contrato}: {len(cierres)} días · último {cierres[-1]['precio']}")
            else:
                sin_datos.append(contrato)
                print(f"  {contrato}: sin datos nuevos de ROFEX")
        except Exception as e:
            con_error.append(contrato)
            print(f"  {contrato}: ❌ {e}")

    if not todos:
        print("⚠️  ROFEX no devolvió datos. No se modifica Supabase.")
        return  # salida limpia, sin borrar nada

    # Forward fill usando semilla de Supabase
    todos_filled = forward_fill(todos, ultimos)

    print(f"\n💾 Insertando {len(todos_filled)} registros (ignorando duplicados)...")
    insert_supabase(todos_filled)

    print(f"\n✅ Listo")
    print(f"   Con datos: {exitosos}")
    if sin_datos:
        print(f"   Sin datos ROFEX (forward-filled): {sin_datos}")
    if con_error:
        print(f"   Con error: {con_error}")


if __name__ == "__main__":
    main()
