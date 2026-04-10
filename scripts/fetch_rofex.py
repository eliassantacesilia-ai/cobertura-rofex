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
DIAS_ATRAS   = 30   # temporal recuperación — volver a 7 después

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
def forward_fill_gaps(rofex_data, ultimos_conocidos, desde_fecha):
    """
    Genera entradas forward-fill para TODOS los días hábiles en el rango
    donde un contrato no tiene datos reales de ROFEX.

    Diferencia clave vs. versión anterior: usa todos los lunes-viernes
    entre desde_fecha y ayer, no solo las fechas que ROFEX devolvió.
    Esto garantiza que días como el 8/4 y 9/4 se rellenen aunque ROFEX
    no los haya devuelto aún (API todavía no tiene el cierre confirmado).

    Solo devuelve los registros a rellenar (no los datos reales).
    """
    hoy  = datetime.now(AR_OFFSET).date()
    ayer = hoy - timedelta(days=1)

    # Todos los días hábiles desde desde_fecha hasta ayer
    all_dates = []
    current = desde_fecha.date()
    while current <= ayer:
        if current.weekday() < 5:       # 0=lun … 4=vie
            all_dates.append(current.strftime("%Y-%m-%d"))
        current += timedelta(days=1)

    if not all_dates:
        return []

    # Precio real por (contrato, fecha) para saber dónde hay datos
    por_contrato = defaultdict(dict)
    for r in rofex_data:
        por_contrato[r["contrato"]][r["fecha"]] = r["precio"]

    gaps = []
    filled = 0
    for contrato in CONTRATOS:
        ultimo = ultimos_conocidos.get(contrato)
        for fecha in all_dates:
            precio_real = por_contrato[contrato].get(fecha)
            if precio_real is not None:
                ultimo = precio_real          # avanzar cursor con dato real
            elif ultimo is not None:
                gaps.append({"fecha": fecha, "contrato": contrato, "precio": ultimo})
                filled += 1

    if filled > 0:
        print(f"  📅 Forward fill: {filled} gaps generados")
    return gaps


# ── Insertar en Supabase ─────────────────────────────────────────
def _do_insert(registros, resolution):
    """Inserta en lotes de 500 con la resolución indicada."""
    for i in range(0, len(registros), 500):
        chunk = registros[i:i+500]
        url   = f"{SUPABASE_URL}/rest/v1/cierres?on_conflict=fecha,contrato"
        data  = json.dumps(chunk).encode("utf-8")
        req   = urllib.request.Request(url, data=data, method="POST")
        for k, v in SB_HEADERS.items():
            req.add_header(k, v)
        req.add_header("Prefer", f"resolution={resolution},return=minimal")
        with urllib.request.urlopen(req, timeout=60) as r:
            r.read()


# ── Main ─────────────────────────────────────────────────────────
def main():
    ahora = datetime.now(AR_OFFSET)
    print(f"[{ahora.strftime('%Y-%m-%d %H:%M')} ARS] Iniciando fetch ROFEX → Supabase")

    opener = get_opener()
    desde  = datetime.now(timezone.utc) - timedelta(days=DIAS_ATRAS)

    # Semilla para forward fill: último precio antes del período
    print("  🔍 Obteniendo últimos precios conocidos de Supabase...")
    ultimos = get_ultimos_precios(desde)
    print(f"     Semillas disponibles: {len(ultimos)}/{len(CONTRATOS)} contratos")

    todos     = []
    sin_datos = []
    con_error = []

    for contrato in CONTRATOS:
        try:
            cierres = fetch_series_contrato(opener, contrato, desde)
            if cierres:
                todos.extend(cierres)
                print(f"  {contrato}: {len(cierres)} días · último {cierres[-1]['precio']}")
            else:
                sin_datos.append(contrato)
                print(f"  {contrato}: sin datos nuevos de ROFEX")
        except Exception as e:
            con_error.append(contrato)
            print(f"  {contrato}: ❌ {e}")

    if not todos:
        print("⚠️  ROFEX no devolvió datos. No se modifica Supabase.")
        return

    # Paso 1: datos reales → merge (siempre actualiza con el precio real)
    print(f"\n💾 Insertando {len(todos)} registros reales (merge)...")
    _do_insert(todos, "merge-duplicates")

    # Paso 2: forward fill → ignore (solo llena días sin dato)
    gaps = forward_fill_gaps(todos, ultimos, desde)
    if gaps:
        print(f"💾 Insertando {len(gaps)} forward fills (ignore)...")
        _do_insert(gaps, "ignore-duplicates")

    print(f"\n✅ Listo")
    if sin_datos:
        print(f"   Sin datos ROFEX (forward-filled si hay semilla): {sin_datos}")
    if con_error:
        print(f"   Con error: {con_error}")


if __name__ == "__main__":
    main()
