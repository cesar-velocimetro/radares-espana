"""Conserva las relaciones enforcement y las vías de sus nodos, sin inferir trayectorias."""
import argparse
import json
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

#pruebas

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


def extraer(filtrado, originales):
    relaciones = []
    nodos = {}
    vias = {}
    buscados = set()
    for elemento in filtrado:
        if elemento.tag == "node":
            nodos[int(elemento.attrib["id"])] = {
                "lat": float(elemento.attrib["lat"]),
                "lon": float(elemento.attrib["lon"]),
            }
        elif elemento.tag == "way":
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
                for via in padres.findall("way"):
                    id_via = int(via.attrib["id"])
                    anterior = vias.get(id_via)
                    if anterior is None or int(via.get("version", 0)) > int(anterior.get("version", 0)):
                        vias[id_via] = via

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


if __name__ == "__main__":
    main()
