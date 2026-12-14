#!/usr/bin/env python3
"""
Script para GitHub Actions — Fetch ROFEX → data/cierres.json
Corre automáticamente cada día hábil a las 18:00 ARS.
También puede dispararse manualmente desde la app.
"""

import http.cookiejar
import json
import os
import subprocess
import urllib.request
import urllib.parse
from collections import defaultdict
from datetime import datetime, timedelta, timezone

# ── Configuración ────────────────────────────────────────────────
ROFEX_BASE  = "https://rofex.primary.ventures"
AR_OFFSET   = timezone(timedelta(hours=-3))
DIAS_ATRAS  = 365  # primera corrida: recuperar todo el histórico desde Supabase
DATA_FILE   = "data/cierres.json"

CONTRATOS = [
    "ABR26", "MAY26", "JUN26", "JUL26", "AGO26",
    "SEP26", "OCT26", "NOV26", "DIC26",
    "ENE27", "FEB27", "MAR27", "ABR27", "MAY27", "JUN27",
]

# ── Sesión HTTP ──────────────────────────────────────────────────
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


# ── Fetch desde ROFEX ────────────────────────────────────────────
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


# ── Leer/guardar JSON ────────────────────────────────────────────
def load_cierres():
    if not os.path.exists(DATA_FILE):
        return []
    with open(DATA_FILE, "r", encoding="utf-8") as f:
        return json.load(f)

def save_cierres(cierres):
    os.makedirs("data", exist_ok=True)
    # Ordenar por fecha y contrato
    cierres_sorted = sorted(cierres, key=lambda x: (x["fecha"], x["contrato"]))
    with open(DATA_FILE, "w", encoding="utf-8") as f:
        json.dump(cierres_sorted, f, ensure_ascii=False)
    print(f"  💾 {len(cierres_sorted)} registros guardados en {DATA_FILE}")


# ── Forward fill ────────────────────────────────────────────────
def forward_fill_gaps(rofex_data, ultimos_conocidos, desde_fecha):
    hoy  = datetime.now(AR_OFFSET).date()
    ayer = hoy - timedelta(days=1)
    all_dates = []
    current = desde_fecha.date()
    while current <= ayer:
        if current.weekday() < 5:
            all_dates.append(current.strftime("%Y-%m-%d"))
        current += timedelta(days=1)
    if not all_dates:
        return []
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
                ultimo = precio_real
            elif ultimo is not None:
                gaps.append({"fecha": fecha, "contrato": contrato, "precio": ultimo})
                filled += 1
    if filled > 0:
        print(f"  📅 Forward fill: {filled} gaps generados")
    return gaps


# ── Commit y push ────────────────────────────────────────────────
def git_commit_push(fecha_str):
    subprocess.run(["git", "config", "user.email", "github-actions@github.com"], check=True)
    subprocess.run(["git", "config", "user.name", "GitHub Actions"], check=True)
    subprocess.run(["git", "add", DATA_FILE], check=True)
    result = subprocess.run(["git", "diff", "--cached", "--quiet"])
    if result.returncode == 0:
        print("  ℹ️  Sin cambios para commitear")
        return
    subprocess.run(["git", "commit", "-m", f"datos: actualizar cierres ROFEX {fecha_str}"], check=True)
    subprocess.run(["git", "-c", "push.negotiate=true", "push", "origin", "main"], check=True)
    print("  ✅ Commit y push realizados")


# ── Main ─────────────────────────────────────────────────────────
def main():
    ahora = datetime.now(AR_OFFSET)
    print(f"[{ahora.strftime('%Y-%m-%d %H:%M')} ARS] Iniciando fetch ROFEX → {DATA_FILE}")

    opener = get_opener()
    desde  = datetime.now(timezone.utc) - timedelta(days=DIAS_ATRAS)

    # Cargar datos existentes del JSON
    existentes = load_cierres()
    print(f"  📂 Registros existentes en JSON: {len(existentes)}")

    # Índice de datos existentes para forward fill y deduplicación
    idx_existentes = {(r["fecha"], r["contrato"]): r["precio"] for r in existentes}

    # Semilla para forward fill: último precio por contrato antes del período
    ultimos = {}
    desde_str = desde.strftime("%Y-%m-%d")
    for contrato in CONTRATOS:
        candidatos = [
            r for r in existentes
            if r["contrato"] == contrato and r["fecha"] < desde_str
        ]
        if candidatos:
            ultimos[contrato] = max(candidatos, key=lambda x: x["fecha"])["precio"]
    print(f"  🔍 Semillas disponibles: {len(ultimos)}/{len(CONTRATOS)} contratos")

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

    if not todos and not sin_datos:
        print("⚠️  ROFEX no devolvió datos.")
        return

    # Forward fill para gaps
    gaps = forward_fill_gaps(todos, ultimos, desde)

    # Merge: existentes + nuevos reales + gaps (nuevos reales tienen prioridad)
    nuevos_idx = {(r["fecha"], r["contrato"]): r["precio"] for r in todos}
    gaps_idx   = {(r["fecha"], r["contrato"]): r["precio"] for r in gaps}

    merged = dict(idx_existentes)   # base: todo lo existente
    merged.update(gaps_idx)         # gaps (no pisan datos reales)
    merged.update(nuevos_idx)       # datos reales (pisan todo)

    cierres_final = [
        {"fecha": k[0], "contrato": k[1], "precio": v}
        for k, v in merged.items()
    ]

    nuevos_count = sum(1 for k in nuevos_idx if k not in idx_existentes)
    print(f"\n  📊 Nuevos registros reales: {nuevos_count}")

    save_cierres(cierres_final)
    git_commit_push(ahora.strftime("%Y-%m-%d"))

    print(f"\n✅ Listo")
    if sin_datos:
        print(f"   Sin datos ROFEX: {sin_datos}")
    if con_error:
        print(f"   Con error: {con_error}")


if __name__ == "__main__":
    main()
