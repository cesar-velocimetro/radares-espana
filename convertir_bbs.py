
#!/usr/bin/env python3
"""Convierte una exportación Radares a JSON de Velocímetro (uso autorizado).

Sin descargas ni publicación. Los tramos se emparejan por carretera, kilometraje,
posición y dirección de circulación. Las parejas ambiguas se excluyen y se detallan
en el informe; nunca se inventan puntos ni se transforman en radares fijos.
"""
import argparse
import collections
import csv
import hashlib
import json
import math
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

TIPOS = {'1': 'FIJO', '11': 'MOVIL', '21': 'SEMAFORO', '23': 'STOP',
         '41': 'TRAMO_INICIO', '42': 'TRAMO_FIN'}
CAMPOS = {'X', 'Y', 'NAME', 'TYPE', 'SPEED', 'DIRTYPE', 'DIRECTION', 'GROUP'}
CARRETERA = re.compile(r'(?<![A-Z0-9])([A-Z]{1,4})[ -]?([0-9]{1,4})([A-Z]?)\b')
KILOMETRO = re.compile(r'(?i)\b(?:kil[oó]metro|km\.?|p\.?\s*k\.?)\s*(\d{1,4}(?:[.,-]\d{1,2})?)\b')
# Umbrales conservadores para evitar asociar tramos distintos de una misma vía.
MAX_DESVIO_GRADOS = 75
MIN_RATIO_LINEA_CARRETERA = 0.40
MAX_RATIO_LINEA_CARRETERA = 1.30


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


def kilometro(nombre):
    m = KILOMETRO.search(nombre)
    return float(m.group(1).replace(',', '.').replace('-', '.')) if m else None


def clave_via(nombre):
    via = carretera(nombre)
    if via:
        return 'CARRETERA:' + via
    # Algunas vías urbanas y túneles no tienen código de carretera.
    # Conservar solo nombres específicos; nunca emparejar por un topónimo genérico.
    base = unicodedata.normalize('NFKD', nombre.upper())
    base = ''.join(c for c in base if not unicodedata.combining(c))
    base = re.split(r'\bKILOMETRO\b', base, maxsplit=1)[0]
    base = re.sub(r'\b\d+[A-Z]?\b', ' ', base)
    base = re.sub(r'[^A-Z ]+', ' ', base)
    base = ' '.join(base.split())
    return 'NOMBRE:' + base if len(base) >= 12 else None


def detalle_punto(item):
    r = item['obj']
    return {'nombre': item['nombre'], 'lat': r['lat'], 'lon': r['lon'],
            'bearing': r['bearing'], 'speed': r['speed'], 'linea': item['linea']}


def candidato_tramo(a, b):
    """Devuelve datos del candidato o None, sin exigir rumbos paralelos.

    La carretera entre cámaras puede curvarse; se compara el rumbo local de
    ambos extremos contra el desplazamiento global, con tolerancia limitada.
    El kilometraje impide emparejar segmentos lejanos o superpuestos.
    """
    if not a['via'] or a['via'] != b['via']:
        return None
    ini, fin = a['obj'], b['obj']
    if ini['speed'] != fin['speed']:
        return None
    distancia, rumbo_lineal = distancia_rumbo(ini, fin)
    if not 0.15 <= distancia <= 35:
        return None
    desvio_inicio = angular(ini['bearing'], rumbo_lineal)
    desvio_fin = angular(fin['bearing'], rumbo_lineal)
    if max(desvio_inicio, desvio_fin) > MAX_DESVIO_GRADOS:
        return None

    km1, km2 = a['kilometro'], b['kilometro']
    if km1 is None or km2 is None:
        # Sin ambos puntos kilométricos, solo aceptar si ambos carecen de ellos
        # y hay una coincidencia de nombre suficientemente específica.
        if km1 is not None or km2 is not None or distancia > 5:
            return None
        if a['via'].startswith('CARRETERA:'):
            x, y = a['nombre'].casefold(), b['nombre'].casefold()
            if not (x == y or (min(len(x), len(y)) >= 20 and (x in y or y in x))):
                return None
        kilometros = None
        error_km = 0.5
    else:
        kilometros = abs(km1 - km2)
        if not 0.15 <= kilometros <= 40:
            return None
        proporcion = distancia / kilometros
        if not MIN_RATIO_LINEA_CARRETERA <= proporcion <= MAX_RATIO_LINEA_CARRETERA:
            return None
        error_km = abs(distancia - kilometros) / max(0.5, kilometros)

    # Coste para decidir entre alternativas; nunca convierte una opción
    # ambigua en un emparejamiento mediante un desempate arbitrario.
    coste = (0.25 + distancia/25 + 0.3*error_km +
             0.45*(desvio_inicio + desvio_fin)/180)
    return {'coste': coste, 'distancia_km': round(distancia, 3),
            'rumbo_lineal': round(rumbo_lineal, 1),
            'desvio_inicio': round(desvio_inicio, 1),
            'desvio_fin': round(desvio_fin, 1), 'delta_km': kilometros}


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
            item = {'obj': obj, 'nombre': nombre, 'via': clave_via(nombre),
                    'kilometro': kilometro(nombre), 'linea': linea}
            (inicios if clase == 'TRAMO_INICIO' else finales).append(item)
        else:
            puntuales.append(obj)

    finales_carretera = collections.defaultdict(list)
    for j, fin in enumerate(finales):
        if fin['via']:
            finales_carretera[fin['via']].append((j, fin))

    opciones_inicio = collections.defaultdict(list)
    opciones_fin = collections.defaultdict(list)
    for i, inicio in enumerate(inicios):
        for j, fin in finales_carretera.get(inicio['via'], ()):
            info = candidato_tramo(inicio, fin)
            if info is not None:
                opciones_inicio[i].append((info['coste'], j, info))
                opciones_fin[j].append((info['coste'], i))
    for opciones in opciones_inicio.values():
        opciones.sort()
    for opciones in opciones_fin.values():
        opciones.sort()

    parejas = []
    utilizados_fin = set()
    motivos_inicio = {}
    for i, inicio in enumerate(inicios):
        opciones = opciones_inicio.get(i, [])
        if not opciones:
            motivos_inicio[i] = ('sin_carretera' if not inicio['via'] else
                                 'sin_candidato_compatible')
            continue
        coste, j, info = opciones[0]
        if len(opciones) > 1 and opciones[1][0] < coste * 1.3:
            motivos_inicio[i] = 'varios_finales_ambiguos'
            continue
        reciprocidad = opciones_fin[j]
        if reciprocidad[0][1] != i:
            motivos_inicio[i] = 'otro_inicio_mas_compatible'
            continue
        if len(reciprocidad) > 1 and reciprocidad[1][0] < coste * 1.3:
            motivos_inicio[i] = 'varios_inicios_ambiguos'
            continue
        if j in utilizados_fin:
            motivos_inicio[i] = 'final_ya_emparejado'
            continue
        utilizados_fin.add(j)
        parejas.append((i, j, info))

    tramos = []
    auditoria_tramos = []
    for i, j, info in parejas:
        a, b = inicios[i]['obj'], finales[j]['obj']
        pareja = 'tramo-bbs-' + clave(a['id'] + '|' + b['id'])
        a['pair_id'] = pareja
        b['pair_id'] = pareja
        tramos.extend((a, b))
        alertas = []
        if info['desvio_inicio'] > 50 or info['desvio_fin'] > 50:
            alertas.append('curva_o_orientacion_a_revisar')
        if info['distancia_km'] < 0.5:
            alertas.append('tramo_muy_corto')
        if info['distancia_km'] > 10:
            alertas.append('tramo_largo')
        if info['delta_km'] and info['distancia_km'] / info['delta_km'] < 0.65:
            alertas.append('recorrido_con_curvas_o_km_inconsistentes')
        auditoria_tramos.append({'pair_id': pareja, 'inicio': detalle_punto(inicios[i]),
                                 'fin': detalle_punto(finales[j]),
                                 **{k: v for k, v in info.items() if k != 'coste'},
                                 'revisar': alertas})

    puntos_sin_pareja = []
    finales_usados = {j for _, j, _ in parejas}
    inicios_usados = {i for i, _, _ in parejas}
    for i, item in enumerate(inicios):
        if i not in inicios_usados:
            puntos_sin_pareja.append({'tipo': 'TRAMO_INICIO',
                                     'motivo': motivos_inicio.get(i, 'sin_pareja'),
                                     **detalle_punto(item)})
    for j, item in enumerate(finales):
        if j not in finales_usados:
            puntos_sin_pareja.append({'tipo': 'TRAMO_FIN',
                                     'motivo': ('sin_carretera' if not item['via'] else
                                                'sin_candidato_compatible' if not opciones_fin.get(j) else
                                                'candidato_no_confirmado'),
                                     **detalle_punto(item)})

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
               'sin_pareja_por_motivo': dict(sorted(collections.Counter(
                   p['motivo'] for p in puntos_sin_pareja).items())),
               'tramos_para_revisar': sum(bool(p['revisar']) for p in auditoria_tramos),
               'tramos_emparejados': auditoria_tramos,
               'puntos_tramo_sin_pareja': puntos_sin_pareja,
               'advertencias': ['El emparejamiento de tramos es heurístico: requiere verificación cartográfica y en carretera.',
                                'Los extremos ambiguos se excluyen y constan con sus coordenadas en puntos_tramo_sin_pareja.',
                                'DIRTYPE=2 y DIRTYPE=0 se dejan con bearing=null: Kotlin no representa ambos sentidos.',
                                'Los puntos BBS TYPE=43 son intermedios de tramo y Kotlin no dispone de ese tipo: se excluyen.',
                                'No publicar o redistribuir sin comprobar los derechos de uso de BBS.']}
    return resultado, informe


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--input', default='radares.txt', type=Path)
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
