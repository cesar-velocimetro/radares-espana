"""Conserva relaciones enforcement y deduce recorridos dirigidos locales."""
import argparse
import json
import math
from collections import Counter, defaultdict, deque
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


def leer_osmium(*args):
    datos = subprocess.check_output(["osmium", *map(str, args), "-f", "osm"])
    return ET.fromstring(datos)


def etiquetas(elemento):
    return {t.attrib["k"]: t.attrib["v"] for t in elemento.findall("tag")}


def datos_via(via):
    tags = etiquetas(via)
    return {
        "way_id": int(via.attrib["id"]),
        "version": int(via.get("version", 0)),
        **{k: tags[k] for k in ("highway", "ref", "oneway", "junction", "maxspeed")
           if k in tags},
    }



# Criterios conservadores para controles puntuales de velocidad.
RADIO_PROYECCION_M = 30.0
MAX_TRABAJO = 50000
VIAS_MOTOR = {
    "motorway", "motorway_link", "trunk", "trunk_link", "primary",
    "primary_link", "secondary", "secondary_link", "tertiary",
    "tertiary_link", "unclassified", "residential", "living_street",
    "service",
}


def referencias(via):
    return [int(n.attrib["ref"]) for n in via.findall("nd")]


def guardar_nodos(elementos, nodos, versiones):
    for nodo in elementos.findall("node"):
        if "lat" not in nodo.attrib or "lon" not in nodo.attrib:
            continue
        id_nodo = int(nodo.attrib["id"])
        version = int(nodo.get("version", 0))
        if id_nodo not in nodos or version > versiones[id_nodo]:
            nodos[id_nodo] = {"lat": float(nodo.attrib["lat"]),
                              "lon": float(nodo.attrib["lon"])}
            versiones[id_nodo] = version


def recuperar_nodos(original, ids, ruta_ids, nodos, versiones):
    if not ids:
        return
    ruta_ids.write_text("".join(f"n{i}\n" for i in sorted(ids)), encoding="utf-8")
    # getid devuelve 1 también por referencias ausentes en el borde del extracto.
    # Solo se admite ese resultado si la salida XML está completa y faltan IDs.
    proceso = subprocess.run(
        ["osmium", "getid", str(original), "-i", str(ruta_ids), "-f", "osm"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proceso.returncode not in (0, 1):
        proceso.check_returncode()
    elementos = ET.fromstring(proceso.stdout)
    recuperados = {int(n.attrib["id"]) for n in elementos.findall("node")}
    faltantes = ids - recuperados
    if proceso.returncode == 1 and not faltantes:
        proceso.check_returncode()
    if faltantes:
        print(f"OSM: {len(faltantes)} nodos no disponibles en {original}", flush=True)
    guardar_nodos(elementos, nodos, versiones)


def sentidos(via):
    """Devuelve los sentidos admitidos por las etiquetas estáticas disponibles."""
    tags = etiquetas(via)
    if tags.get("highway") not in VIAS_MOTOR or tags.get("area") == "yes":
        return ()
    restricciones = ("access", "vehicle", "motor_vehicle", "motorcar")
    if any(tags.get(k) in ("no", "private", "destination", "customers",
                           "delivery", "agricultural", "forestry")
           for k in restricciones):
        return ()
    # No resolver accesos o sentidos sujetos a condiciones dinámicas.
    if any(k.startswith("oneway:") or
           (k.split(":")[0] in restricciones and ":" in k)
           for k in tags):
        return ()
    valor = tags.get("oneway")
    if valor in ("yes", "1", "true"):
        return (True,)
    if valor in ("-1", "reverse"):
        return (False,)
    if valor in ("no", "0", "false"):
        return (True, False)
    if valor is not None:
        return ()
    if tags.get("highway") == "motorway" or tags.get("junction") == "roundabout":
        return (True,)
    if tags.get("highway") == "motorway_link":
        return ()
    return (True, False)


def grafo_local(ids_vias, vias):
    grafo = defaultdict(list)
    inverso = defaultdict(list)
    cantidad = 0
    for id_via in sorted(ids_vias):
        via = vias[id_via]
        refs = referencias(via)
        for directo in sentidos(via):
            for a, b in zip(refs, refs[1:]):
                origen, destino = (a, b) if directo else (b, a)
                if origen == destino:
                    continue
                grafo[origen].append((destino, id_via, directo))
                inverso[destino].append(origen)
                cantidad += 1
                if cantidad > MAX_TRABAJO:
                    return None, None
    return grafo, inverso


def camino_unico(grafo, inverso, inicio, fin):
    """Busca hasta dos caminos simples; nunca elige uno por ser el más corto."""
    if inicio == fin:
        return None, "same_endpoint"
    if grafo is None:
        return None, "work_limit"
    # Podar ramas que ni siquiera pueden alcanzar el destino.
    alcanzables = {fin}
    cola = deque([fin])
    while cola:
        for nodo in inverso.get(cola.popleft(), ()):
            if nodo not in alcanzables:
                alcanzables.add(nodo)
                cola.append(nodo)
    if inicio not in alcanzables:
        return None, "no_local_path"

    visitados = {inicio}
    pila = [(inicio, iter(grafo.get(inicio, ())))]
    ruta = []
    encontrada = None
    trabajo = 0
    while pila:
        origen, opciones = pila[-1]
        opcion = next(opciones, None)
        if opcion is None:
            pila.pop()
            visitados.remove(origen)
            if ruta:
                ruta.pop()
            continue
        trabajo += 1
        if trabajo > MAX_TRABAJO:
            return None, "work_limit"
        destino, via, directo = opcion
        if destino in visitados or destino not in alcanzables:
            continue
        arco = (origen, destino, via, directo)
        if destino == fin:
            nueva = ruta + [arco]
            if encontrada is not None and nueva != encontrada:
                return None, "multiple_local_paths"
            encontrada = nueva
        else:
            visitados.add(destino)
            ruta.append(arco)
            pila.append((destino, iter(grafo.get(destino, ()))))
    if encontrada is None:
        return None, "no_local_path"
    return encontrada, None


def proyectar_camino(ruta, dispositivo, nodos, vias):
    """Ancla el dispositivo a un segmento concreto del recorrido dirigido."""
    if dispositivo not in nodos or any(
        n not in nodos for a, b, _, _ in ruta for n in (a, b)
    ):
        return None, "missing_geometry"
    lat0, lon0 = nodos[dispositivo]["lat"], nodos[dispositivo]["lon"]
    escala_lon = 6371000.0 * math.cos(math.radians(lat0))
    escala_lat = 6371000.0

    def xy(n):
        pos = nodos[n]
        return (math.radians(pos["lon"] - lon0) * escala_lon,
                math.radians(pos["lat"] - lat0) * escala_lat)

    proyecciones = []
    progresiva = 0.0
    for a, b, via, directo in ruta:
        ax, ay = xy(a)
        bx, by = xy(b)
        dx, dy = bx - ax, by - ay
        longitud2 = dx * dx + dy * dy
        if longitud2 == 0:
            continue
        longitud = math.sqrt(longitud2)
        fraccion = max(0.0, min(1.0, -(ax * dx + ay * dy) / longitud2))
        distancia = math.hypot(ax + fraccion * dx, ay + fraccion * dy)
        p = nodos[a]
        q = nodos[b]
        proyecciones.append((distancia, progresiva + fraccion * longitud, {
            "way_id": via,
            "way_version": int(vias[via].get("version", 0)),
            "forward": directo,
            "from_node": a,
            "to_node": b,
            "fraction": round(fraccion, 8),
            "lat": round(p["lat"] + fraccion * (q["lat"] - p["lat"]), 7),
            "lon": round(p["lon"] + fraccion * (q["lon"] - p["lon"]), 7),
            "offset_m": round(distancia, 2),
        }))
        progresiva += longitud
    if not proyecciones:
        return None, "missing_geometry"
    mejor = min(proyecciones, key=lambda p: p[0])
    if mejor[0] > RADIO_PROYECCION_M:
        return None, "device_too_far"
    # Empates en puntos distintos de un recorrido doblado no se resuelven al azar.
    for i, p in enumerate(proyecciones):
        if p[0] > mejor[0] + 1 or abs(p[1] - mejor[1]) <= 3:
            continue
        anterior = proyecciones[i - 1][0] if i else math.inf
        siguiente = proyecciones[i + 1][0] if i + 1 < len(proyecciones) else math.inf
        if p[0] <= anterior and p[0] <= siguiente:
            return None, "multiple_projections"
    return mejor[2], None


def agrupar_arcos(ruta, vias):
    """Tramos contiguos de la misma vía OSM y sentido, sin repetir vértices."""
    segmentos = []
    for a, b, via, directo in ruta:
        if segmentos and segmentos[-1]["way_id"] == via and segmentos[-1]["forward"] == directo:
            segmentos[-1]["to_node"] = b
        else:
            segmentos.append({"way_id": via,
                              "way_version": int(vias[via].get("version", 0)),
                              "forward": directo, "from_node": a, "to_node": b})
    return segmentos


def trayectorias(relacion, vias, nodos):
    # De momento no reinterpretar los tramos de velocidad media ni otros controles.
    if relacion["tags"].get("enforcement") != "maxspeed":
        return {"scope": "member_ways", "status": "unsupported_enforcement", "paths": []}
    miembros = relacion["members"]
    if any(m["role"] not in ("from", "to", "device") or m["type"] != "node"
           for m in miembros):
        return {"scope": "member_ways", "status": "unsupported_members", "paths": []}
    dispositivos = {m["id"] for m in miembros if m["role"] == "device"}
    origenes = {m["id"] for m in miembros if m["role"] == "from"}
    destinos = {m["id"] for m in miembros if m["role"] == "to"}
    if len(dispositivos) != 1 or (len(origenes) != 1 and len(destinos) != 1):
        return {"scope": "member_ways", "status": "unsupported_endpoints", "paths": []}
    dispositivo = next(iter(dispositivos))
    # Si falta uno de los extremos, solo emplear el propio nodo del dispositivo.
    # Un dispositivo fuera de la carretera no creará conexiones ficticias.
    if not origenes:
        origenes = {dispositivo}
    if not destinos:
        destinos = {dispositivo}

    ids_vias = {v["way_id"] for m in miembros for v in m.get("way_memberships", ())}
    grafo, inverso = grafo_local(ids_vias, vias)
    caminos = []
    for inicio in sorted(origenes):
        for fin in sorted(destinos):
            camino = {"from_node": inicio, "to_node": fin}
            ruta, error = camino_unico(grafo, inverso, inicio, fin)
            if ruta is not None:
                ancla, error = proyectar_camino(ruta, dispositivo, nodos, vias)
                if ancla is not None:
                    camino.update(status="resolved_local",
                                  segments=agrupar_arcos(ruta, vias), target=ancla)
            if error is not None:
                camino.update(status="unresolved", reason=error)
            caminos.append(camino)

    resueltos = sum(p["status"] == "resolved_local" for p in caminos)
    estado = ("resolved_local" if resueltos == len(caminos) else
              "partial" if resueltos else "unresolved")
    # Es una deducción topológica local, no una certificación de la instalación.
    # No se han comprobado restricciones de giro ni rutas ajenas a las vías miembro.
    return {"scope": "member_ways", "status": estado, "paths": caminos}


def extraer(filtrado, originales):
    relaciones = []
    nodos = {}
    versiones = {}
    vias = {}
    buscados = set()
    guardar_nodos(filtrado, nodos, versiones)
    for elemento in filtrado:
        if elemento.tag == "way":
            vias[int(elemento.attrib["id"])] = elemento
        elif elemento.tag == "relation":
            tags = etiquetas(elemento)
            miembros = [{"type": m.attrib["type"], "id": int(m.attrib["ref"]),
                         "role": m.get("role", "")}
                        for m in elemento.findall("member")]
            if tags.get("type") != "enforcement":
                continue
            if not any(m["type"] == "node" and m["role"] == "device" for m in miembros):
                continue
            relaciones.append({
                "relation_id": int(elemento.attrib["id"]),
                "version": int(elemento.get("version", 0)),
                "tags": {k: tags[k] for k in ("type", "enforcement", "maxspeed")
                         if k in tags},
                "members": miembros,
            })
            buscados.update(m["id"] for m in miembros if m["type"] == "node")
    # Las vías padre no están necesariamente presentes en el PBF filtrado.
    if buscados:
        with tempfile.TemporaryDirectory() as temporal:
            ids = Path(temporal) / "nodos.txt"
            ids.write_text("".join(f"n{i}\n" for i in sorted(buscados)), encoding="utf-8")
            for original in originales:
                padres = leer_osmium("getparents", original, "-i", ids)
                necesarios = set()
                for via in padres.findall("way"):
                    if etiquetas(via).get("highway"):
                        necesarios.update(referencias(via))
                    id_via = int(via.attrib["id"])
                    anterior = vias.get(id_via)
                    if anterior is None or int(via.get("version", 0)) > int(anterior.get("version", 0)):
                        vias[id_via] = via
                # Obtener geometría de todos los segmentos candidatos en una pasada
                # adicional por país, en vez de una consulta por cada radar.
                recuperar_nodos(original, necesarios,
                                Path(temporal) / "geometria.txt", nodos, versiones)

    pertenencias = {}
    for id_via, via in sorted(vias.items()):
        datos = datos_via(via)
        if "highway" not in datos:
            continue
        refs = [int(n.attrib["ref"]) for n in via.findall("nd")]
        for indice, ref in enumerate(refs):
            if ref in buscados:
                pertenencias.setdefault(ref, []).append({
                    **datos, "node_index": indice, "node_count": len(refs),
                    "previous_node": refs[indice - 1] if indice else None,
                    "next_node": refs[indice + 1] if indice + 1 < len(refs) else None,
                })

    resultado = {}
    for relacion in sorted(relaciones, key=lambda r: r["relation_id"]):
        for miembro in relacion["members"]:
            id_miembro = miembro["id"]
            if miembro["type"] == "node":
                if id_miembro in nodos:
                    miembro.update(nodos[id_miembro])
                # Pertenencia topológica, no prueba de una trayectoria vigilada.
                miembro["way_memberships"] = pertenencias.get(id_miembro, [])
            elif miembro["type"] == "way" and id_miembro in vias:
                miembro["way"] = datos_via(vias[id_miembro])
        relacion["road_association"] = trayectorias(relacion, vias, nodos)
        for nodo in {m["id"] for m in relacion["members"]
                     if m["type"] == "node" and m["role"] == "device"}:
            resultado.setdefault(str(nodo), []).append(relacion)
    return resultado


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("filtrado", help="PBF de radares con sus referencias")
    parser.add_argument("originales", nargs="+", help="PBF originales antes de filtrar")
    parser.add_argument("-o", "--salida", default="radares_osm_asociaciones.json")
    args = parser.parse_args()
    filtrado = leer_osmium("cat", args.filtrado)
    resultado = extraer(filtrado, args.originales)
    Path(args.salida).write_text(json.dumps(resultado, ensure_ascii=False,
                                         separators=(",", ":")), encoding="utf-8")
    print(f"OSM: {len(resultado)} dispositivos con relaciones enforcement")
    relaciones = {r["relation_id"]: r for grupo in resultado.values() for r in grupo}
    print("ASOCIACIONES_VIALES:", dict(Counter(
        r["road_association"]["status"] for r in relaciones.values())), flush=True)


if __name__ == "__main__":
    main()
