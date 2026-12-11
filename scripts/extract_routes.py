"""
Extrae UNA vez la geometría de la red de EMT desde el servicio ArcGIS:
  - trazado (polilíneas) de cada línea -> data/routes.json
  - paradas (puntos, deduplicadas) -> data/stops.json

Cada grupo "Línea X" tiene sub-capas "Ruta" (polilínea) y "Paradas" (puntos)
filtradas a esa línea. Mapeamos por el NOMBRE del grupo padre ("Línea C1" -> "C1").
Las paradas se deduplican por id_parada (una parada la sirven varias líneas; su
campo `lineas` ya lista todas).

Salidas:
  routes.json = { "C1": {"color":"#rrggbb"|null, "paths":[[[lat,lng],...],...],
                          "parades":[771, ...]}, ... }   # parades = las de su capa "Paradas"
  stops.json  = [ {"id":771,"nom":"Torres dels Serrans","lat":..,"lng":..,"lineas":["28","95","C1"]}, ... ]
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

import requests

from backend.arcgis import BASE, HEADERS

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "routes.json"
OUT_STOPS = ROOT / "data" / "stops.json"
TIMEOUT = 30


def hexcolor(rgba) -> str | None:
    if not rgba or len(rgba) < 3:
        return None
    return "#%02x%02x%02x" % (rgba[0], rgba[1], rgba[2])


def layer_color(session, lid) -> str | None:
    try:
        meta = session.get(f"{BASE}/{lid}", params={"f": "json"},
                           headers=HEADERS, timeout=TIMEOUT).json()
        rend = (meta.get("drawingInfo") or {}).get("renderer") or {}
        sym = rend.get("symbol")
        if not sym and rend.get("uniqueValueInfos"):
            sym = rend["uniqueValueInfos"][0].get("symbol")
        if sym:
            return hexcolor(sym.get("color"))
    except Exception:  # noqa: BLE001
        pass
    return None


def layer_paths(session, lid) -> list[list[list[float]]]:
    """Todas las polilíneas de la capa, paginando: el servicio corta en
    maxRecordCount (2000) y una respuesta truncada deja la línea a medias."""
    out = []
    offset = 0
    while True:
        r = session.get(f"{BASE}/{lid}/query", headers=HEADERS, timeout=TIMEOUT, params={
            "where": "1=1", "outFields": "", "returnGeometry": "true",
            "outSR": "4326", "f": "json", "resultRecordCount": "2000",
            "resultOffset": str(offset),
        })
        data = r.json()
        feats = data.get("features", [])
        for f in feats:
            for path in (f.get("geometry") or {}).get("paths", []):
                # ArcGIS: [lng,lat] -> Leaflet [lat,lng]
                out.append([[pt[1], pt[0]] for pt in path])
        if not feats or not data.get("exceededTransferLimit"):
            return out
        offset += len(feats)


def layer_stop_ids(session, lid) -> list[int]:
    """ids de las paradas que la capa "Paradas" DE ESA LÍNEA lista: la pertenencia
    buena. El campo `lineas` de stops.json es más ancho (incluye ramales que el
    trazado publicado no cubre: la 14 pasaba de 53 paradas a 78, con el ramal del
    Tremolar y Pinedo a 1-2 km de su traza), y con él el planificador inventaba
    tramos de bus en línea recta entre paradas que la línea no enlaza (11/12/2026)."""
    ids = []
    offset = 0
    while True:
        r = session.get(f"{BASE}/{lid}/query", headers=HEADERS, timeout=TIMEOUT, params={
            "where": "suprimida=0", "outFields": "id_parada", "returnGeometry": "false",
            "f": "json", "resultRecordCount": "2000", "resultOffset": str(offset),
        })
        data = r.json()
        feats = data.get("features", [])
        for f in feats:
            i = int((f.get("attributes") or {}).get("id_parada") or 0)
            if i:
                ids.append(i)
        if not feats or not data.get("exceededTransferLimit"):
            return ids
        offset += len(feats)


def clean_nom(denom: str) -> str:
    return re.sub(r"\s*\(\d+\)\s*$", "", denom or "").strip()


def layer_stops(session, lid) -> list[dict]:
    r = session.get(f"{BASE}/{lid}/query", headers=HEADERS, timeout=TIMEOUT, params={
        "where": "suprimida=0", "outFields": "id_parada,denominacion,lineas",
        "returnGeometry": "true", "outSR": "4326", "f": "json", "resultRecordCount": "5000",
    })
    out = []
    for f in r.json().get("features", []):
        a = f.get("attributes", {})
        g = f.get("geometry") or {}
        if g.get("x") is None:
            continue
        out.append({
            "id": int(a.get("id_parada") or 0),
            "nom": clean_nom(a.get("denominacion")),
            "lat": g["y"], "lng": g["x"],
            "lineas": [s.strip() for s in (a.get("lineas") or "").split(",") if s.strip()],
        })
    return out


def main():
    session = requests.Session()
    svc = session.get(BASE, params={"f": "json"}, headers=HEADERS, timeout=TIMEOUT).json()
    layers = svc.get("layers", [])
    by_id = {l["id"]: l for l in layers}

    def code_of(layer):
        parent = by_id.get(layer.get("parentLayerId"), {})
        m = re.match(r"(?:L[ií]nia|L[ií]nea)\s+(.+)", parent.get("name", ""), re.I)
        return (m.group(1) if m else parent.get("name", "")).strip()

    # --- rutas ---
    rutas = [l for l in layers if l.get("name") == "Ruta"]
    print(f"{len(rutas)} capas 'Ruta'")
    result = {}
    # capa "Paradas" de cada grupo, para saber qué paradas sirve cada línea de verdad
    parades_de = {}
    for l in layers:
        if l.get("name") == "Paradas":
            code = code_of(l)
            if code:
                parades_de.setdefault(code, []).extend(layer_stop_ids(session, l["id"]))
            time.sleep(0.03)
    for l in rutas:
        code = code_of(l)
        if not code:
            continue
        paths = layer_paths(session, l["id"])
        result[code] = {"color": layer_color(session, l["id"]), "paths": paths,
                        "parades": sorted(set(parades_de.get(code) or []))}
        time.sleep(0.03)
    OUT.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    print(f"{len(result)} líneas -> {OUT} ({OUT.stat().st_size/1024:.0f} KB)")

    # --- paradas (deduplicadas por id_parada) ---
    paradas_layers = [l for l in layers if l.get("name") == "Paradas"]
    print(f"{len(paradas_layers)} capas 'Paradas'")
    stops: dict[int, dict] = {}
    for l in paradas_layers:
        for s in layer_stops(session, l["id"]):
            if s["id"] and s["id"] not in stops:
                stops[s["id"]] = s
        time.sleep(0.03)
    # Se MEZCLA con lo que ya había, no se sustituye: las capas "Paradas" del
    # geoportal se vacían a temporadas (el 11/12/2026, las de las líneas 8, 10,
    # 11, 15 y todos los nocturnos). Sustituir habría borrado 45 paradas y dejado
    # esas líneas fuera del planificador.
    previes = {}
    if OUT_STOPS.exists():
        try:
            previes = {int(s["id"]): s for s in json.loads(OUT_STOPS.read_text(encoding="utf-8")) if s.get("id")}
        except Exception:  # noqa: BLE001
            previes = {}
    fusio = dict(previes)
    for i, s in stops.items():
        antic = fusio.get(i) or {}
        s["lineas"] = sorted(set(s.get("lineas") or []) | set(antic.get("lineas") or []))
        fusio[i] = s
    heretades = [i for i in previes if i not in stops]
    stops_list = list(fusio.values())
    OUT_STOPS.write_text(json.dumps(stops_list, ensure_ascii=False), encoding="utf-8")
    print(f"{len(stops_list)} paradas únicas -> {OUT_STOPS} ({OUT_STOPS.stat().st_size/1024:.0f} KB)"
          f" · {len(heretades)} que hoy el geoportal no da, conservadas")


if __name__ == "__main__":
    main()
