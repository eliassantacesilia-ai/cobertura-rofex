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
DIAS_ATRAS  = 7
DATA_FILE   = "data/cierres.json"

# Lista base de contratos (fallback si falla el discovery automático)
CONTRATOS_FALLBACK = [
    "ABR26", "MAY26", "JUN26", "JUL26", "AGO26",
    "SEP26", "OCT26", "NOV26", "DIC26",
    "ENE27", "FEB27", "MAR27", "ABR27", "MAY27", "JUN27",
    "JUL27", "AGO27", "SEP27", "OCT27", "NOV27", "DIC27",
]

MES_ORD = {"ENE":1,"FEB":2,"MAR":3,"ABR":4,"MAY":5,"JUN":6,
           "JUL":7,"AGO":8,"SEP":9,"OCT":10,"NOV":11,"DIC":12}

def sort_contratos(lista):
    def key(c):
        import re
        m = re.match(r'^([A-Z]+)(\d+)$', c)
        if not m: return (9999, 99)
        return (int(m.group(2)), MES_ORD.get(m.group(1), 99))
    return sorted(lista, key=key)

# ── Discovery automático de contratos ───────────────────────────
def discover_contratos(opener):
    """Consulta ROFEX para obtener todos los contratos DLR activos."""
    import re
    urls_a_probar = [
        f"{ROFEX_BASE}/api/v2/instruments/details?market=ROFEX&symbol=DLR",
        f"{ROFEX_BASE}/api/v2/instruments?market=ROFEX&underlyingSymbol=DLR",
    ]
    for url in urls_a_probar:
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json"})
            with opener.open(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8"))
            # Buscar instruments en distintas estructuras de respuesta
            instruments = (
                data.get("instruments") or
                data.get("data", {}).get("instruments") or
                (data if isinstance(data, list) else [])
            )
            contratos = []
            for inst in instruments:
                sym = inst.get("symbol") or inst.get("ticker") or inst.get("instrumentId", {}).get("symbol", "")
                # Formato: DLR/ENE27 o rx_DDF_DLR_ENE27 o ENE27
                m = re.search(r'(?:DLR[/_])?([A-Z]{3}\d{2})(?:M)?$', sym)
                if m and not sym.endswith('M'):
                    contratos.append(m.group(1))
            if contratos:
                contratos = sort_contratos(list(set(contratos)))
                print(f"  🔎 Contratos descubiertos en ROFEX: {contratos}")
                return contratos
        except Exception as e:
            print(f"  ⚠️  Discovery falló en {url}: {e}")

    # Fallback: intentar inferirlos desde la propia API de series
    print("  🔎 Discovery por API falló — intentando inferir desde series disponibles...")
    return None


def contratos_desde_series(opener):
    """Prueba contratos próximos para ver cuáles responden con datos en ROFEX."""
    import re
    hoy = datetime.now(AR_OFFSET)
    candidatos = []
    # Generar candidatos para los próximos 24 meses
    for delta_mes in range(0, 25):
        mes_num = (hoy.month - 1 + delta_mes) % 12 + 1
        anio    = hoy.year + (hoy.month - 1 + delta_mes) // 12
        mes_str = ["ENE","FEB","MAR","ABR","MAY","JUN","JUL","AGO","SEP","OCT","NOV","DIC"][mes_num-1]
        candidatos.append(f"{mes_str}{str(anio)[-2:]}")

    activos = []
    desde = datetime.now(timezone.utc) - timedelta(days=30)
    for c in candidatos:
        try:
            datos = fetch_series_contrato(opener, c, desde)
            if datos:
                activos.append(c)
                print(f"  ✅ {c}: activo con {len(datos)} registros")
            else:
                print(f"  ⬜ {c}: sin datos recientes")
        except Exception as e:
            # Si da 404 o error, el contrato no existe todavía
            err = str(e)
            if "404" in err or "400" in err:
                print(f"  ⬜ {c}: no disponible aún")
            else:
                print(f"  ⚠️  {c}: error — {err}")
    return sort_contratos(activos) if activos else None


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
def forward_fill_gaps(rofex_data, ultimos_conocidos, desde_fecha, CONTRATOS=None):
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

    # ── Discovery dinámico de contratos ──────────────────────────
    CONTRATOS = discover_contratos(opener)
    if not CONTRATOS:
        CONTRATOS = contratos_desde_series(opener)
    if not CONTRATOS:
        print("  ⚠️  No se pudo descubrir contratos — usando lista fallback")
        CONTRATOS = CONTRATOS_FALLBACK
    print(f"  📋 Contratos a procesar ({len(CONTRATOS)}): {CONTRATOS}")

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
    gaps = forward_fill_gaps(todos, ultimos, desde, CONTRATOS)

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
