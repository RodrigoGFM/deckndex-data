"""
Relleno del precio por variante de cada carta (precios_variantes/<set>/<numero>.json, ver
variantes_por_carta.py) con los archivos diarios de precios de tcgcsv.com
(https://tcgcsv.com/archive/tcgplayer/prices-YYYY-MM-DD.ppmd.7z, hay desde 2024-02-08).

Por qué existe: el script diario (actualizar_precios.py) agrega a esos archivos el día de hoy; este
arma el año anterior de una vez, y sirve para rearmarlos si se pierde el estado de R2. Mismos
criterios que el diario: valor_de_variante por variante y, si varios productos comparten número,
cada uno va aparte (clave_de_variante: "Unlimited Holofoil (Shadowless)", "Holofoil (Black Dot
Error)"). También van las versiones aparte de cada carta (sellos, Play! Pokémon...: las de
variantes-extra.json con producto de TCGplayer), con el nombre que muestra la app. Se mezcla con lo
que ya haya en precios_variantes/ (el estado bajado de R2).

Reglas de tcgcsv que respeta (ver https://tcgcsv.com/docs, "usage guidelines"):
  - Cada archivo se baja UNA vez: los archivos no cambian. Lo que se saca de cada uno (los precios
    de Pokémon, categorías 3 y 85) se guarda comprimido en --trabajo/<fecha>.json.gz, y si ese
    archivo ya está no se vuelve a pedir nada para ese día. El workflow guarda esa carpeta en la
    caché de GitHub Actions y como artefacto, así que volver a correrlo no descarga de nuevo.
  - User-Agent propio (el mismo del script diario) y una pausa entre descargas.
  - Es un relleno manual, no una tarea programada: no hay descargas día tras día.

Uso:
  python scripts/rellenar_variantes.py --desde 2025-12-18 --hasta 2026-12-17
  (sin --desde: el último año; sin --hasta: ayer, en UTC)
  --solo base1 sv03.5   limita el relleno a esos sets (para probar)
  --raiz DIR            raíz del repositorio (por defecto, la carpeta padre de scripts/); lee
                        precios/ y precios_historial/ y escribe en precios_variantes/
  --solo-bajar          solo baja y guarda los días en --trabajo
"""
import argparse
import gzip
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from actualizar_precios import (  # noqa: E402
    CATEGORIA_POKEMON_JAPON,
    HEADERS,
    agregar_al_desglose,
    agregar_extras_al_desglose,
    versiones_extra_por_carta,
)
import variantes_por_carta  # noqa: E402

URL_ARCHIVO = "https://tcgcsv.com/archive/tcgplayer/prices-{fecha}.ppmd.7z"
PRIMER_ARCHIVO = date(2024, 2, 8)
CATEGORIAS = ("3", str(CATEGORIA_POKEMON_JAPON))  # Pokémon y Pokémon Japan
PAUSA_ENTRE_DESCARGAS = 1.0  # segundos
# Archivos de precios/ que no son de un set con historial propio.
NO_SON_SETS = {"index.json", "prize_pack.json", "variantes_extra.json"}
# Cuántos archivos de historial se arman por pasada sobre los días (memoria acotada).
ARCHIVOS_POR_TANDA = 80


# --- Paso 1: qué productos importan y en qué historial van ---

def indice_de_productos(raiz, solo):
    """productId -> [(archivo de historial relativo, numeroNormalizado, nombreProducto, extra)], solo para sets que ya
    tienen historial (extra: (productId, nombre, impresion) si es una versión aparte, si no None) (precios/X.json -> precios_historial/X.json; precios/ja/X.json -> ja/X.json)."""
    dir_precios = os.path.join(raiz, "precios")
    dir_historial = os.path.join(raiz, "precios_historial")
    indice = {}
    for carpeta, prefijo in ((dir_precios, ""), (os.path.join(dir_precios, "ja"), "ja/")):
        if not os.path.isdir(carpeta):
            continue
        for nombre in sorted(os.listdir(carpeta)):
            if not nombre.endswith(".json") or nombre in NO_SON_SETS:
                continue
            relativo = prefijo + nombre
            if solo and relativo[:-5] not in solo:
                continue
            if not os.path.exists(os.path.join(dir_historial, relativo)):
                continue
            with open(os.path.join(carpeta, nombre), "r", encoding="utf-8") as f:
                datos = json.load(f)
            for carta in datos.get("cartas", []):
                numero = carta.get("numeroNormalizado")
                product_id = carta.get("productId")
                if numero and product_id:
                    indice.setdefault(product_id, []).append((relativo, numero, carta.get("nombreProducto"), None))
    # Versiones aparte (sellos, Play! Pokémon...: variantes-extra.json), con su nombre e impresión.
    if os.path.exists(os.path.join(raiz, "variantes-extra.json")):
        for (set_id, numero), extras in versiones_extra_por_carta(raiz).items():
            if solo and set_id not in solo:
                continue
            for product_id, nombre, impresion in extras:
                indice.setdefault(product_id, []).append((set_id + ".json", numero, None, (product_id, nombre, impresion)))
    return indice


# --- Paso 2: un archivo de tcgcsv por día -> precios de Pokémon de ese día ---

def extraer(archivo_7z, fecha, destino):
    """Extrae solo las categorías de Pokémon. Usa 7z si está instalado (Actions: p7zip-full); si
    no, py7zr."""
    objetivos = [f"{fecha}/{c}/*" for c in CATEGORIAS]
    if shutil.which("7z"):
        subprocess.run(["7z", "x", archivo_7z, f"-o{destino}", "-y", *objetivos],
                       check=True, stdout=subprocess.DEVNULL)
        return
    import py7zr
    with py7zr.SevenZipFile(archivo_7z) as z:
        nombres = [n for n in z.getnames() if n.count("/") >= 2 and n.split("/")[1] in CATEGORIAS]
        z.extract(path=destino, targets=nombres)


def descargar(fecha, ruta, sesion):
    """True si quedó el archivo en [ruta]; False si tcgcsv no tiene ese día (404)."""
    for intento in range(4):
        try:
            respuesta = sesion.get(URL_ARCHIVO.format(fecha=fecha), timeout=120)
            if respuesta.status_code == 404:
                return False
            respuesta.raise_for_status()
            with open(ruta, "wb") as f:
                f.write(respuesta.content)
            return True
        except requests.RequestException as e:
            espera = 10 * (intento + 1)
            print(f"  {fecha}: {e}; reintento en {espera}s")
            time.sleep(espera)
    raise RuntimeError(f"No se pudo bajar el archivo de {fecha}")


def precios_del_dia(fecha, dir_trabajo, sesion):
    """{productId: {subTypeName: {low, mid, high, market, directLow}}} de Pokémon para [fecha],
    sacado de --trabajo si ya se bajó antes; si no, se baja el archivo una vez y se guarda ahí.
    None si tcgcsv no tiene ese día."""
    ruta_dia = os.path.join(dir_trabajo, f"{fecha}.json.gz")
    ruta_faltante = os.path.join(dir_trabajo, f"{fecha}.faltante")
    if os.path.exists(ruta_dia):
        with gzip.open(ruta_dia, "rt", encoding="utf-8") as f:
            return {int(k): v for k, v in json.load(f).items()}
    if os.path.exists(ruta_faltante):
        return None

    with tempfile.TemporaryDirectory() as tmp:
        archivo = os.path.join(tmp, "precios.7z")
        time.sleep(PAUSA_ENTRE_DESCARGAS)
        if not descargar(fecha, archivo, sesion):
            open(ruta_faltante, "w").close()
            return None
        extraer(archivo, fecha, tmp)
        precios = {}
        for categoria in CATEGORIAS:
            dir_categoria = os.path.join(tmp, fecha, categoria)
            if not os.path.isdir(dir_categoria):
                continue
            for grupo in os.listdir(dir_categoria):
                ruta = os.path.join(dir_categoria, grupo, "prices")
                if not os.path.exists(ruta):
                    continue
                with open(ruta, "r", encoding="utf-8") as f:
                    filas = json.load(f).get("results", [])
                for fila in filas:
                    precios.setdefault(fila["productId"], {})[fila.get("subTypeName") or "Normal"] = {
                        "low": fila.get("lowPrice"),
                        "mid": fila.get("midPrice"),
                        "high": fila.get("highPrice"),
                        "market": fila.get("marketPrice"),
                        "directLow": fila.get("directLowPrice"),
                    }
    if not precios:
        raise RuntimeError(f"El archivo de {fecha} no trae precios de Pokémon: ¿cambió el formato?")
    with gzip.open(ruta_dia + ".tmp", "wt", encoding="utf-8") as f:
        json.dump(precios, f, separators=(",", ":"))
    os.replace(ruta_dia + ".tmp", ruta_dia)
    return precios


def desglose_del_dia(productos, precios):
    """{variante: valor} de una carta a partir de [(variantes, nombreProducto, extra)] de sus
    productos: primero los del set y después las versiones aparte, que no pisan a los del set."""
    desglose = {}
    for variantes, nombre_producto, extra in productos:
        if extra is None:
            agregar_al_desglose(desglose, variantes, nombre_producto)
    agregar_extras_al_desglose(desglose, [e for _, _, e in productos if e is not None], precios)
    return desglose


def main():
    ayer = (datetime.now(timezone.utc) - timedelta(days=1)).date()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--desde", type=date.fromisoformat, default=ayer - timedelta(days=364))
    parser.add_argument("--hasta", type=date.fromisoformat, default=ayer)
    parser.add_argument("--trabajo", default=".tcgcsv-dias", help="carpeta con lo extraído de cada día")
    parser.add_argument("--raiz", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--solo", nargs="*", default=None)
    parser.add_argument("--solo-bajar", action="store_true", help="solo baja y guarda los días")
    args = parser.parse_args()

    desde = max(args.desde, PRIMER_ARCHIVO)
    if desde > args.hasta:
        sys.exit("--desde es posterior a --hasta")
    fechas = [(desde + timedelta(days=i)).isoformat() for i in range((args.hasta - desde).days + 1)]
    os.makedirs(args.trabajo, exist_ok=True)

    indice = indice_de_productos(args.raiz, set(args.solo) if args.solo else None)
    archivos = sorted({destino[0] for destinos in indice.values() for destino in destinos})
    print(f"{len(indice)} productos en {len(archivos)} sets; {len(fechas)} días ({fechas[0]} a {fechas[-1]})")

    # Primero se baja lo que falte (una vez por día); después todo sale de --trabajo.
    sesion = requests.Session()
    sesion.headers.update(HEADERS)
    disponibles = []
    for i, fecha in enumerate(fechas, 1):
        if precios_del_dia(fecha, args.trabajo, sesion) is not None:
            disponibles.append(fecha)
        else:
            print(f"  {fecha}: tcgcsv no tiene ese día")
        if i % 30 == 0:
            print(f"  {i}/{len(fechas)} días listos")

    if args.solo_bajar:
        print(f"{len(disponibles)} días guardados en {args.trabajo}.")
        return

    escritos = 0
    for inicio in range(0, len(archivos), ARCHIVOS_POR_TANDA):
        tanda = set(archivos[inicio:inicio + ARCHIVOS_POR_TANDA])
        dias_por_carta = {}  # (set_id, numero) -> {fecha: desglose}
        for fecha in disponibles:
            precios = precios_del_dia(fecha, args.trabajo, sesion)
            por_carta = {}
            for product_id, variantes in precios.items():
                for rel, numero, nombre_producto, extra in indice.get(product_id, ()):
                    if rel in tanda:
                        por_carta.setdefault((rel[:-5], numero), []).append((variantes, nombre_producto, extra))
            for carta, lista in por_carta.items():
                desglose = desglose_del_dia(lista, precios)
                if desglose:
                    dias_por_carta.setdefault(carta, {})[fecha] = desglose
        for (set_id, numero), dias in sorted(dias_por_carta.items()):
            escritos += variantes_por_carta.actualizar_carta(args.raiz, set_id, numero, dias, args.hasta)
        print(f"  {min(inicio + ARCHIVOS_POR_TANDA, len(archivos))}/{len(archivos)} sets listos")

    print(f"Listo: {escritos} archivos de carta escritos en {variantes_por_carta.CARPETA}/.")

if __name__ == "__main__":
    main()
