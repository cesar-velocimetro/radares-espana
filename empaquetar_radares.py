"""Junta radares.txt (BBS) y radares_unificados.json en radares_maestro.json sin mezclarlos.

No elige ni deduplica radares: eso lo sigue haciendo la app, que conoce el mapa instalado.
Solo corrige las erratas de nombre anotadas en CORRECCIONES_NOMBRE.
Si algo no cuadra, termina con error y deja publicado el maestro anterior.
"""
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone

ARCHIVO_BBS = "radares.txt"
ARCHIVO_CONTRASTE = "radares_unificados.json"
ARCHIVO_SALIDA = "radares_maestro.json"

FORMATO = 1
CAMPOS_BBS = ["longitud", "latitud", "nombre", "tipo", "velocidad", "tipo_direccion", "direccion", "grupo"]
CAIDA_MAXIMA = 0.10

# Erratas de BBS: comienzo del nombre publicado -> comienzo correcto.
# La "AV-651" no está en el mapa; por las coordenadas de esos radares pasa la AV-561.
CORRECCIONES_NOMBRE = {"AV-651 kilómetro ": "AV-561 kilómetro "}

# Las mismas reglas que CatalogoRadaresBbs.kt: la app rechaza el fichero entero si una línea no las cumple.
MARCA = ";RADARDROID"
CABECERA = "X,Y,NAME,TYPE,SPEED,DIRTYPE,DIRECTION,GROUP"
PATRON_REGISTRO = re.compile(
    r'([^,]+),([^,]+),("[^"]*(?:""[^"]*)*"|[^",]*),([^,]+),([^,]+),([^,]+),([^,]+),([^,]+)')
PATRON_ENTERO = re.compile(r"[+-]?[0-9]+")
PATRON_DECIMAL = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def decimal(texto):
    texto = texto.strip()
    if not PATRON_DECIMAL.fullmatch(texto):
        raise ValueError(f"número no válido: {texto!r}")
    return float(texto)


def entero(texto):
    if not PATRON_ENTERO.fullmatch(texto):
        raise ValueError(f"entero no válido: {texto!r}")
    return int(texto)


def leer_registro(linea):
    campos = PATRON_REGISTRO.fullmatch(linea)
    if not campos:
        raise ValueError("no tiene los 8 campos esperados")
    lon, lat, nombre, tipo, velocidad, tipo_direccion, direccion, grupo = campos.groups()
    if nombre.startswith('"'):
        nombre = nombre[1:-1].replace('""', '"')
    for errata, correcto in CORRECCIONES_NOMBRE.items():
        if nombre.startswith(errata):
            nombre = correcto + nombre[len(errata):]
    registro = [decimal(lon), decimal(lat), nombre, entero(tipo), entero(velocidad),
                entero(tipo_direccion), entero(direccion), entero(grupo)]
    if not (-180 <= registro[0] <= 180 and -90 <= registro[1] <= 90 and registro[3] > 0
            and registro[4] >= 0 and 0 <= registro[5] <= 2 and 0 <= registro[6] <= 360):
        raise ValueError("valores fuera de rango")
    return registro


def leer_bbs(contenido):
    lineas = re.split(r"\r\n|\n|\r", contenido.decode("utf-8"))
    if len(lineas) < 2 or lineas[0].removeprefix("\ufeff") != MARCA or lineas[1] != CABECERA:
        raise ValueError("Falta la marca Radardroid o la cabecera")
    registros = []
    for numero, linea in enumerate(lineas[2:], 3):
        if not linea.strip():
            continue
        try:
            registros.append(leer_registro(linea))
        except ValueError as error:
            raise ValueError(f"Línea {numero} de {ARCHIVO_BBS}: {error}") from error
    if not registros:
        raise ValueError("Catálogo BBS sin registros")
    return registros


def leer_contraste():
    with open(ARCHIVO_CONTRASTE, encoding="utf-8") as f:
        radares = json.load(f).get("radars")
    if not isinstance(radares, list) or not radares:
        raise ValueError(f"{ARCHIVO_CONTRASTE} no trae radares")
    return radares


def leer_anterior():
    if not os.path.exists(ARCHIVO_SALIDA):
        return None
    with open(ARCHIVO_SALIDA, encoding="utf-8") as f:
        return json.load(f)


def comprobar_caida(anterior, maestro):
    for clave in ("bbs", "contraste"):
        antes, ahora = len(anterior[clave]), len(maestro[clave])
        if ahora < antes * (1 - CAIDA_MAXIMA):
            raise ValueError(f"'{clave}' baja de {antes} a {ahora} registros; no se publica. "
                             f"Si es correcto, borra {ARCHIVO_SALIDA} y vuelve a ejecutar")


def guardar(maestro):
    # Escritura atómica y releída: solo sustituye al anterior si conserva todos los valores.
    directorio = os.path.dirname(os.path.abspath(ARCHIVO_SALIDA))
    temporal = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=directorio,
                                         prefix=".maestro_", suffix=".tmp", delete=False) as f:
            temporal = f.name
            json.dump(maestro, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            f.flush()
            os.fsync(f.fileno())
        with open(temporal, encoding="utf-8") as f:
            if json.load(f) != maestro:
                raise ValueError("El maestro escrito no coincide con las fuentes")
        os.replace(temporal, ARCHIVO_SALIDA)
    finally:
        if temporal and os.path.exists(temporal):
            os.unlink(temporal)


def main():
    with open(ARCHIVO_BBS, "rb") as f:
        contenido = f.read()
    maestro = {
        "formato": FORMATO,
        "generado": datetime.now(timezone.utc).isoformat(),
        "bbs_sha256": hashlib.sha256(contenido).hexdigest(),
        "campos_bbs": CAMPOS_BBS,
        "bbs": leer_bbs(contenido),
        "contraste": leer_contraste(),
    }

    anterior = leer_anterior()
    if anterior:
        # Sin cambios en los datos no se reescribe, para no crear un commit solo por la fecha.
        if all(anterior.get(k) == maestro[k] for k in maestro if k != "generado"):
            print("Sin cambios en el maestro")
            return
        comprobar_caida(anterior, maestro)

    guardar(maestro)
    print(f"Maestro: {len(maestro['bbs'])} líneas BBS y {len(maestro['contraste'])} radares de contraste")


if __name__ == "__main__":
    main()
