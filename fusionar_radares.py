import json
import os
import tempfile
import math
import re
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

# pruebas

URL_RADARES_ANUNCIADOS = "https://geiserx.github.io/radares-anunciados-ha/feed.geojson"
URL_NAP_DGT = "https://nap.dgt.es/datex2/dgt/PredefinedLocationsPublication/radares/content.xml"
ARCHIVO_OSM_LOCAL = "radares_osm.geojson"
ARCHIVO_ASOCIACIONES_OSM = "radares_osm_asociaciones.json"
ARCHIVO_SALIDA = "radares_unificados.json"

DISTANCIA_DEDUPLICACION_METROS = 45.0
TIPOS_ADMITIDOS = {"FIJO", "TRAMO_INICIO", "TRAMO_FIN", "SEMAFORO", "STOP", "MOVIL"}
# Procedencias que identifican ubicaciones móviles en el agregador.
FUENTES_MOVILES = {"leon", "donostia_movil", "madrid_multas", "barcelona_multas", "sct_remolc"}
# Bounds amplios de Iberia; no equivalen a comprobar que el radar esté sobre una carretera.
LIMITES_IBERIA = (35.0, 44.5, -10.0, 5.0)


CARDINALES = {
    "n": 0, "norte": 0, "nne": 22, "ne": 45, "noreste": 45, "ene": 67,
    "e": 90, "este": 90, "ese": 112, "se": 135, "sureste": 135, "sse": 157,
    "s": 180, "sur": 180, "ssw": 202, "sso": 202, "sw": 225, "so": 225, "suroeste": 225,
    "wsw": 247, "oso": 247, "w": 270, "o": 270, "oeste": 270, "wnw": 292, "ono": 292,
    "nw": 315, "no": 315, "noroeste": 315, "nnw": 337, "nno": 337
}


def haversine_metros(lat1, lon1, lat2, lon2):
    r = 6371000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def calcular_bearing(lat1, lon1, lat2, lon2):
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dlambda = math.radians(lon2 - lon1)
    y = math.sin(dlambda) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlambda)
    angulo = math.degrees(math.atan2(y, x))
    return int(round((angulo + 360.0) % 360.0)) % 360


def diferencia_angular(b1, b2):
    diff = abs(b1 - b2) % 360
    return 360 - diff if diff > 180 else diff


def coordenadas_validas(lat, lon):
    try:
        lat, lon = float(lat), float(lon)
        lat_min, lat_max, lon_min, lon_max = LIMITES_IBERIA
        return (math.isfinite(lat) and math.isfinite(lon) and
                lat_min <= lat <= lat_max and lon_min <= lon <= lon_max)
    except (TypeError, ValueError):
        return False


def punto_geojson(feat):
    if not isinstance(feat, dict):
        return None
    geom = feat.get("geometry") or {}
    coords = geom.get("coordinates") or []
    if geom.get("type") != "Point" or not isinstance(coords, (list, tuple)) or len(coords) < 2:
        return None
    lon, lat = coords[:2]  # GeoJSON: longitud primero
    if not coordenadas_validas(lat, lon):
        return None
    return round(float(lat), 6), round(float(lon), 6)


def descargar_con_reintentos(url, reintentos=3):
    for intento in range(reintentos):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RadaresAppSync/1.0"})
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read()
        except Exception as e:
            if intento == reintentos - 1:
                raise e
            time.sleep(5 * (intento + 1))


def extraer_bearing(props):
    for clave in ("camera:direction", "direction", "bearing", "angle", "course", "heading", "sentido"):
        val = props.get(clave)
        if val is None or isinstance(val, bool):
            continue
        texto = str(val).strip().lower()
        # Una orientación múltiple no se debe convertir arbitrariamente a una sola.
        if ";" in texto or "," in texto:
            continue
        if texto in CARDINALES:
            return CARDINALES[texto]
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?(?:\s*°)?", texto):
            deg = float(texto.rstrip("° "))
            if 0 <= deg <= 360:
                return int(round(deg)) % 360
    return None


def extraer_velocidad(props):
    # Solo campos de velocidad explícitos; nunca extraer números de descripciones.
    for clave in ("maxspeed", "speed_limit", "limit", "velocidad", "speed"):
        val = props.get(clave)
        if val is None or isinstance(val, bool):
            continue
        match = re.fullmatch(r"\s*(\d{2,3})(?:\s*(?:km/h|kmh))?\s*", str(val), re.IGNORECASE)
        if match:
            vel = int(match.group(1))
            if 20 <= vel <= 130:
                return vel
    return None


def clasificar_tipo(props):
    fuente = str(props.get("source") or "").strip().lower()
    if fuente in FUENTES_MOVILES:
        return "MOVIL"
    # En feeds municipales, la indicación explícita de móvil tiene prioridad.
    valores_moviles = " ".join(str(props.get(k) or "").lower() for k in ("radar_type", "camera:type", "category", "enforcement", "type", "name", "description"))
    if re.search(r"\b(?:m[oó]vil(?:es)?|mobile|remolque|remolc)\b", valores_moviles):
        return "MOVIL"
    # Clasificación por atributos semánticos, no por cualquier texto de properties.
    valores = [str(props.get(k) or "").strip().lower() for k in
               ("enforcement", "highway", "type", "radar_type", "camera:type", "category")]
    texto = " ".join(valores)
    if "stop" in texto:
        return "STOP"
    if any(v in texto for v in ("traffic_signals", "semaforo", "semáforo", "foto-rojo")):
        return "SEMAFORO"
    if any(v in texto for v in ("average_speed", "section", "tramo", "velocidad media")):
        return "TRAMO_INICIO"
    if any(v in texto for v in ("mobile", "movil", "móvil")):
        return "MOVIL"
    # Algunos feeds indican el tipo en campos descriptivos específicos.
    descripcion = " ".join(str(props.get(k) or "").lower() for k in ("name", "description"))
    if any(v in descripcion for v in ("fin tramo", "final tramo", "fin de tramo", "final de tramo")):
        return "TRAMO_FIN"
    if "tramo" in descripcion or "velocidad media" in descripcion:
        return "TRAMO_INICIO"
    if any(v in descripcion for v in ("foto-rojo", "semáforo", "semaforo")):
        return "SEMAFORO"
    if "control de stop" in descripcion or "radar de stop" in descripcion:
        return "STOP"
    if "radar móvil" in descripcion or "radar movil" in descripcion:
        return "MOVIL"
    return "FIJO"


def cargar_radares_anunciados():
    raw = descargar_con_reintentos(URL_RADARES_ANUNCIADOS)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise ValueError("El feed Anunciados no contiene features GeoJSON")
    radares = []
    for feat in data["features"]:
        pos = punto_geojson(feat)
        if pos is None:
            continue
        props = feat.get("properties") or {}
        tipo = clasificar_tipo(props)
        if tipo not in TIPOS_ADMITIDOS:
            continue
        radares.append({"lat": pos[0], "lon": pos[1],
                        "speed": extraer_velocidad(props), "type": tipo,
                        "bearing": extraer_bearing(props),
                        "source": str(props.get("source") or "ANUNCIADOS")})
    if not radares:
        raise ValueError("El feed Anunciados no ha producido radares válidos")
    return radares


def extraer_lat_lon_nodo(nodo):
    for elem in nodo.iter():
        if elem.tag.endswith("pointCoordinates"):
            lat, lon = None, None
            for child in elem:
                if child.tag.endswith("latitude"):
                    lat = float(child.text)
                elif child.tag.endswith("longitude"):
                    lon = float(child.text)
            if coordenadas_validas(lat, lon):
                return round(lat, 6), round(lon, 6)
    return None, None


def cargar_nap_dgt():
    xml_bytes = descargar_con_reintentos(URL_NAP_DGT)
    root = ET.fromstring(xml_bytes)
    radares = []
    for loc in root.iter():
        if not (loc.tag.endswith("predefinedLocation") and loc.attrib.get("id")):
            continue
        nodo_from = next((c for c in loc.iter() if c.tag.endswith("from")), None)
        nodo_to = next((c for c in loc.iter() if c.tag.endswith("to")), None)
        if nodo_from is not None and nodo_to is not None:
            lat_ini, lon_ini = extraer_lat_lon_nodo(nodo_from)
            lat_fin, lon_fin = extraer_lat_lon_nodo(nodo_to)
            if not (coordenadas_validas(lat_ini, lon_ini) and
                    coordenadas_validas(lat_fin, lon_fin)):
                continue
            # Conservamos el orden from/to del XML; no lo invertimos por un bearing inferido.
            rumbo = calcular_bearing(lat_ini, lon_ini, lat_fin, lon_fin)
            for lat, lon, tipo in ((lat_ini, lon_ini, "TRAMO_INICIO"),
                                   (lat_fin, lon_fin, "TRAMO_FIN")):
                radares.append({"lat": lat, "lon": lon, "speed": None,
                                "type": tipo, "bearing": rumbo,
                                "source": "DGT_NAP", "_dgt_pair_key": loc.attrib["id"]})
        else:
            lat, lon = extraer_lat_lon_nodo(loc)
            if coordenadas_validas(lat, lon):
                radares.append({"lat": lat, "lon": lon, "speed": None,
                                "type": "FIJO", "bearing": None, "source": "DGT_NAP"})
    if not radares:
        raise ValueError("DGT NAP no ha producido radares válidos")
    return radares


def cargar_osm_local():
    # Admitir también el GeoJSON anterior, sin información de relaciones.
    asociaciones = {}
    if os.path.exists(ARCHIVO_ASOCIACIONES_OSM):
        with open(ARCHIVO_ASOCIACIONES_OSM, encoding="utf-8") as f:
            asociaciones = json.load(f)
    with open(ARCHIVO_OSM_LOCAL, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        raise ValueError("El archivo OSM no contiene features GeoJSON")
    radares = []
    for feat in data["features"]:
        pos = punto_geojson(feat)
        if pos is None:
            continue
        props = feat.get("properties") or {}
        tipo = clasificar_tipo(props)
        if tipo not in TIPOS_ADMITIDOS:
            continue
        velocidad, rumbo = extraer_velocidad(props), extraer_bearing(props)
        # Mantener el filtro conservador ya existente para puntos OSM sin atributos.
        if tipo == "FIJO" and velocidad is None and rumbo is None:
            continue
        radar = {"lat": pos[0], "lon": pos[1], "speed": velocidad,
                 "type": tipo, "bearing": rumbo, "source": "OSM"}
        id_osm = re.fullmatch(r"n(\d+)", str(feat.get("id", "")))
        if id_osm:
            nodo = id_osm.group(1)
            radar["osm"] = {"node_id": int(nodo),
                            "match": "direct",
                            "relations": asociaciones.get(nodo, [])}
        radares.append(radar)
    if not radares:
        raise ValueError("El archivo OSM no ha producido radares válidos")
    return radares


def emparejar_tramos(radares):
    # Solo se emparejan tramos con clave DGT explícita: la proximidad no acredita
    # que dos puntos pertenezcan a la misma vía ni al mismo control de velocidad.
    por_clave = {}
    for radar in radares:
        clave = radar.pop("_dgt_pair_key", None)
        if clave:
            por_clave.setdefault(clave, []).append(radar)
    emparejados = set()
    for grupo in por_clave.values():
        inicios = [r for r in grupo if r["type"] == "TRAMO_INICIO"]
        finales = [r for r in grupo if r["type"] == "TRAMO_FIN"]
        if len(inicios) == len(finales) == 1:
            ini, fin = inicios[0], finales[0]
            ini["pair_id"] = fin["id"]
            fin["pair_id"] = ini["id"]
            emparejados.update((ini["id"], fin["id"]))
    sin_pareja = [r for r in radares if r["type"] in ("TRAMO_INICIO", "TRAMO_FIN")
                  and r["id"] not in emparejados]
    if sin_pareja:
        print(f"Aviso: {len(sin_pareja)} puntos de tramo sin pareja verificable; "
              "se excluyen, no se convierten en radares FIJO", flush=True)
    # Se conservan fuera del JSON operativo, y se informan por fuente para
    # depuración; no fingir que son radares fijos o parejas verificadas.
    from collections import Counter
    print("Tramos sin pareja por fuente:", dict(Counter(r["source"] for r in sin_pareja)), flush=True)
    return [r for r in radares if r not in sin_pareja]


def fusionar(listas_priorizadas):
    unificados = []
    # Solo enriquecer duplicados procedentes del agregador OSM si la
    # coincidencia de coordenadas y tipo es exacta y el nodo es único.
    listas_priorizadas = tuple(listas_priorizadas)
    nodos_por_posicion = {}
    for lista in listas_priorizadas:
        for radar in lista:
            if radar.get("osm"):
                clave = (radar["lat"], radar["lon"], radar["type"])
                nodos_por_posicion.setdefault(clave, set()).add(radar["osm"]["node_id"])
    for lista in listas_priorizadas:
        for candidato in lista:
            if candidato["type"] not in TIPOS_ADMITIDOS:
                continue
            if not coordenadas_validas(candidato["lat"], candidato["lon"]):
                continue
            duplicado = None
            for existente in unificados:
                # No fusionar clases diferentes o extremos de tramo diferentes.
                if existente["type"] != candidato["type"]:
                    continue
                if existente.get("_dgt_pair_key") or candidato.get("_dgt_pair_key"):
                    # No perder la relación de tramo DGT por deduplicación espacial.
                    continue
                if haversine_metros(existente["lat"], existente["lon"],
                                   candidato["lat"], candidato["lon"]) > DISTANCIA_DEDUPLICACION_METROS:
                    continue
                b_ex, b_ca = existente.get("bearing"), candidato.get("bearing")
                if b_ex is not None and b_ca is not None and diferencia_angular(b_ex, b_ca) > 45:
                    continue
                if (existente.get("speed") is not None and candidato.get("speed") is not None
                        and existente["speed"] != candidato["speed"]):
                    continue
                duplicado = existente
                break
            if duplicado is None:
                nuevo = dict(candidato)
                nuevo["id"] = len(unificados) + 1
                unificados.append(nuevo)
            else:
                metadata = candidato.get("osm")
                clave = (candidato["lat"], candidato["lon"], candidato["type"])
                if (metadata and duplicado.get("source", "").strip().lower() == "osm"
                        and not duplicado.get("osm")
                        and (duplicado["lat"], duplicado["lon"], duplicado["type"]) == clave
                        and len(nodos_por_posicion.get(clave, ())) == 1
                        and all(duplicado.get(campo) is None or candidato.get(campo) is None
                                or duplicado[campo] == candidato[campo]
                                for campo in ("speed", "bearing"))):
                    duplicado["osm"] = {**metadata, "match": "exact_position"}
                for campo in ("speed", "bearing"):
                    if duplicado.get(campo) is None and candidato.get(campo) is not None:
                        duplicado[campo] = candidato[campo]
    resultado = emparejar_tramos(unificados)
    # IDs secuenciales y pair_id coherentes después de retirar puntos sin pareja.
    traduccion = {r["id"]: i for i, r in enumerate(resultado, 1)}
    for i, r in enumerate(resultado, 1):
        if "pair_id" in r:
            r["pair_id"] = traduccion[r["pair_id"]]
        r["id"] = i
    return resultado


if __name__ == "__main__":
    anunciados = cargar_radares_anunciados()
    dgt = cargar_nap_dgt()
    osm = cargar_osm_local()

    resultado = fusionar((anunciados, dgt, osm))
    if not any(r["type"] == "MOVIL" for r in resultado):
        raise ValueError("No se ha conservado ningún radar móvil; revisar clasificación")

    conteo_tipos = {}
    con_bearing = 0
    for r in resultado:
        t = r.get("type")
        conteo_tipos[t] = conteo_tipos.get(t, 0) + 1
        if r.get("bearing") is not None:
            con_bearing += 1

    print(f"Anunciados: {len(anunciados)} | DGT: {len(dgt)} | OSM (Iberia): {len(osm)}", flush=True)
    print(f"Total únicos: {len(resultado)} (Con orientación: {con_bearing}) -> Desglose: {conteo_tipos}", flush=True)

    salida = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "total": len(resultado),
        "with_bearing": con_bearing,
        "by_type": conteo_tipos,
        "radars": resultado
    }

    # Escritura atómica: nunca dejar un JSON parcialmente generado.
    directorio = os.path.dirname(os.path.abspath(ARCHIVO_SALIDA))
    temporal = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directorio,
                                         prefix=".radares_", suffix=".tmp",
                                         delete=False) as f:
            temporal = f.name
            json.dump(salida, f, ensure_ascii=False, separators=(",", ":"))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporal, ARCHIVO_SALIDA)
    finally:
        if temporal and os.path.exists(temporal):
            os.unlink(temporal)
