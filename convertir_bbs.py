#!/usr/bin/env python3
"""Convierte exportación RadarDroid a JSON de Velocímetro (uso autorizado).

No descarga datos ni publica nada. Parejas de tramo conservadoras: las ambiguas
se excluyen del JSON y constan en el informe. No presupone que los códigos de
avisos ajenos a los cinco tipos admitidos sean radares.
"""
import argparse
import collections
import csv
import hashlib
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

TIPOS = {'1': 'FIJO', '11': 'MOVIL', '21': 'SEMAFORO', '23': 'STOP',
         '41': 'TRAMO_INICIO', '42': 'TRAMO_FIN'}
CAMPOS = {'X', 'Y', 'NAME', 'TYPE', 'SPEED', 'DIRTYPE', 'DIRECTION', 'GROUP'}
CARRETERA = re.compile(r'(?<![A-Z0-9])([A-Z]{1,4})[ -]?([0-9]{1,4})([A-Z]?)\b')


def angular(a, b):
    return abs((a - b + 180) % 360 - 180)


def distancia_rumbo(a, b):
    phi1, phi2 = math.radians(a['lat']), math.radians(b['lat'])
    dphi = phi2 - phi1
    dlambda = math.radians(b['lon'] - a['lon'])
    h = math.sin(dphi / 2)**2 + math.cos(phi1)*math.cos(phi2)*math.sin(dlambda / 2)**2
    km = 12742 * math.asin(min(1, math.sqrt(h)))
    y = math.sin(dlambda)*math.cos(phi2)
    x = math.cos(phi1)*math.sin(phi2)-math.sin(phi1)*math.cos(phi2)*math.cos(dlambda)
    return km, (math.degrees(math.atan2(y, x)) + 360) % 360


def carretera(nombre):
    m = CARRETERA.search(nombre.upper())
    return ''.join(m.groups()) if m else None


def clave(texto):
    return hashlib.sha256(texto.encode('utf-8')).hexdigest()[:20]


def leer(archivo):
    with archivo.open('r', encoding='utf-8-sig', newline='') as f:
        csv_lines = (line for line in f if line.strip() and not line.lstrip().startswith(';'))
        reader = csv.DictReader(csv_lines)
        if not reader.fieldnames or not CAMPOS.issubset(set(reader.fieldnames)):
            raise ValueError(f'Cabecera RadarDroid incorrecta: {reader.fieldnames}')
        for linea, row in enumerate(reader, 3):
            yield linea, row


def convertir(fichero):
    conteos = collections.Counter()
    descartes = collections.Counter()
    puntuales, inicios, finales = [], [], []
    ids = set()
    for linea, r in leer(fichero):
        codigo = r['TYPE'].strip()
        conteos[codigo] += 1
        if codigo not in TIPOS:
            descartes['tipo_no_compatible_' + codigo] += 1
            continue
        try:
            lon, lat = float(r['X']), float(r['Y'])
            if not all(map(math.isfinite, (lon, lat))) or not (-10 <= lon <= 5 and 35 <= lat <= 45):
                raise ValueError('coordenadas fuera de rango')
            velocidad = int(r['SPEED'])
            sentido = int(r['DIRTYPE'])
            rumbo = int(float(r['DIRECTION']))
            if sentido not in (0, 1, 2) or not 0 <= rumbo <= 360:
                raise ValueError('dirección inválida')
        except (ValueError, TypeError):
            descartes['registro_invalido'] += 1
            continue
        velocidad = velocidad if 20 <= velocidad <= 130 else None
        # DIRTYPE=2 no puede representarse con un único bearing de Kotlin.
        bearing = rumbo % 360 if sentido == 1 else None
        nombre = r['NAME'].strip()
        clase = TIPOS[codigo]
        # Un id determinista por datos de entrada; desambiguar coincidencias exactas.
        huella = f'{codigo}|{lon:.6f}|{lat:.6f}|{nombre}|{velocidad}|{sentido}|{rumbo}'
        rid = 'bbs-' + clave(huella)
        if rid in ids:
            descartes['duplicado_exacto'] += 1
            continue
        ids.add(rid)
        obj = {'lat': round(lat, 6), 'lon': round(lon, 6), 'speed': velocidad,
               'type': clase, 'bearing': bearing, 'source': 'BBS', 'id': rid}
        if clase in ('TRAMO_INICIO', 'TRAMO_FIN'):
            # Nunca interpretar rumbo=0 como «sin rumbo» cuando DIRTYPE=1.
            if sentido != 1 or velocidad is None:
                descartes['tramo_sin_sentido_o_velocidad'] += 1
                continue
            item = {'obj': obj, 'nombre': nombre, 'carretera': carretera(nombre)}
            (inicios if clase == 'TRAMO_INICIO' else finales).append(item)
        else:
            puntuales.append(obj)

    finales_carretera = collections.defaultdict(list)
    for j, fin in enumerate(finales):
        if fin['carretera']:
            finales_carretera[fin['carretera']].append((j, fin))
    posibles_inicio = {}
    posibles_fin = collections.defaultdict(list)
    for i, inicio in enumerate(inicios):
        if not inicio['carretera']:
            continue
        a = inicio['obj']
        candidatos = []
        for j, fin in finales_carretera[inicio['carretera']]:
            b = fin['obj']
            if a['speed'] != b['speed'] or angular(a['bearing'], b['bearing']) > 40:
                continue
            km, rumbo_lineal = distancia_rumbo(a, b)
            if not (0.15 <= km <= 35) or angular(a['bearing'], rumbo_lineal) > 70:
                continue
            coste = km + angular(a['bearing'], rumbo_lineal)*0.02
            candidatos.append((coste, j))
            posibles_fin[j].append((coste, i))
        if candidatos:
            posibles_inicio[i] = sorted(candidatos)

    utilizados_fin = set()
    tramos = []
    for i, opciones in sorted(posibles_inicio.items()):
        coste, j = opciones[0]
        # Rechazar si hay alternativas razonablemente parecidas en cualquier lado.
        if len(opciones) > 1 and opciones[1][0] < coste * 1.3:
            continue
        reciprocidad = sorted(posibles_fin[j])
        if reciprocidad[0][1] != i:
            continue
        if len(reciprocidad) > 1 and reciprocidad[1][0] < coste * 1.3:
            continue
        if j in utilizados_fin:
            continue
        utilizados_fin.add(j)
        a, b = inicios[i]['obj'], finales[j]['obj']
        pareja = 'tramo-bbs-' + clave(a['id'] + '|' + b['id'])
        a['pair_id'] = pareja
        b['pair_id'] = pareja
        tramos.extend((a, b))

    n_parejas = len(tramos)//2
    descartes['tramo_inicio_sin_pareja'] = len(inicios) - n_parejas
    descartes['tramo_fin_sin_pareja'] = len(finales) - n_parejas
    radares = sorted(puntuales + tramos, key=lambda x: (x['type'], x['id']))
    assert len({r['id'] for r in radares}) == len(radares)
    pares = collections.defaultdict(list)
    for r in radares:
        if r['type'].startswith('TRAMO_'):
            pares[r['pair_id']].append(r['type'])
    assert all(sorted(v) == ['TRAMO_FIN', 'TRAMO_INICIO'] for v in pares.values())
    by_type = dict(sorted(collections.Counter(r['type'] for r in radares).items()))
    resultado = {'updated_at': datetime.now(timezone.utc).isoformat(),
                 'total': len(radares), 'with_bearing': sum(r['bearing'] is not None for r in radares),
                 'by_type': by_type, 'radars': radares}
    informe = {'origen': fichero.name, 'registros_por_codigo_bbs': dict(sorted(conteos.items())),
               'exportados_por_tipo': by_type, 'total_exportados': len(radares),
               'parejas_tramo': n_parejas, 'descartados': dict(sorted(descartes.items())),
               'advertencias': ['El emparejamiento de tramos es heurístico: requiere verificación en carretera.',
                                'DIRTYPE=2 y DIRTYPE=0 se dejan con bearing=null: Kotlin no representa ambos sentidos.',
                                'Tipos BBS no reconocidos se excluyen y constan en el informe.',
                                'No publicar o redistribuir sin comprobar los derechos de uso de BBS.']}
    return resultado, informe


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', default='radaresdroid.txt', type=Path)
    parser.add_argument('--output', default='radares_unificados.json', type=Path)
    parser.add_argument('--report', default='informe_conversion_bbs.json', type=Path)
    args = parser.parse_args()
    if not args.input.is_file():
        parser.error(f'No existe el archivo: {args.input}')
    data, report = convertir(args.input)
    if not data['radars']:
        raise SystemExit('ERROR: no se han generado radares; no se sustituye el JSON.')
    for path, obj in ((args.output, data), (args.report, report)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(f"Radares: {data['total']} | Tramos emparejados: {report['parejas_tramo']}")
    print('Por tipo:', data['by_type'])
    print('Informe:', args.report)


if __name__ == '__main__':
    main()
