"""
Copia de las imágenes de TCGdex que usa la app Deck & Dex, para servirlas desde R2
(https://cdn.deckndex.app/tcgdex/...) en vez de que cada usuario se las pida a assets.tcgdex.net.

La ruta es la misma que en TCGdex, así que en la app alcanza con una regla de imágenes:
  https://assets.tcgdex.net/en/swsh/swsh7/50/high.webp
  https://cdn.deckndex.app/tcgdex/en/swsh/swsh7/50/high.webp

Qué se copia: de cada carta con imagen de TCGdex en tcgdex/{en,ja}/detalles/, la grande (high.webp) y
la miniatura (low.webp); y los logos y símbolos de sets y series. Las imágenes en español no: la app
solo usa los textos), ni las de Pokémon TCG Pocket. Las imágenes no se guardan en git (son unos 2.5 GB): van directo al bucket.

Solo baja las que no están ya en el bucket (--existentes). Con --revisar-recientes compara además las
de los sets de los últimos DIAS_RECIENTES días y vuelve a bajar las que TCGdex haya cambiado.
Cada archivo se revisa con el MD5 que manda el servidor (ETag) antes de aceptarlo. Nunca borra nada.

TCGdex es un servicio gratuito: se piden como mucho POR_SEGUNDO imágenes por segundo, y si el servidor
empieza a fallar se corta la corrida (la siguiente sigue donde quedó).

Uso:  python scripts/copiar_imagenes_tcgdex.py --contar
      python scripts/copiar_imagenes_tcgdex.py --salida CARPETA [--sets swsh7,sv01] [--limite 500]
      python scripts/copiar_imagenes_tcgdex.py --salida CARPETA --existentes lista.txt --subir r2:deckndex-media/tcgdex
"""

import argparse
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import requests

ORIGEN = "https://assets.tcgdex.net/"
RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
CATALOGO = os.path.join(RAIZ, "tcgdex")
IDIOMAS = ("en", "ja")
HILOS = 4
POR_SEGUNDO = 8
LOTE = 1000
DIAS_RECIENTES = 120
# Errores del servidor (no 404) seguidos con los que se deja de insistir.
MAX_FALLOS_SEGUIDOS = 20

_local = threading.local()
_candado = threading.Lock()
_turno = 0.0
_fallos = 0


def leer(*ruta):
    try:
        with open(os.path.join(CATALOGO, *ruta), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def rutas_del_catalogo():
    """{ruta en TCGdex: id del set} de todo lo que puede pedir la app."""
    rutas = {}
    for idioma in IDIOMAS:
        for archivo in sorted(glob.glob(os.path.join(CATALOGO, idioma, "detalles", "*.json"))):
            set_id = os.path.basename(archivo)[:-5]
            for carta in leer(idioma, "detalles", os.path.basename(archivo)).values():
                imagen = (carta or {}).get("image") or ""
                if imagen.startswith(ORIGEN):
                    for calidad in ("low", "high"):
                        rutas[f"{imagen[len(ORIGEN):]}/{calidad}.webp"] = set_id
        for lista in ("sets.json", "series.json"):
            for x in leer(idioma, lista) or []:
                for campo in ("logo", "symbol"):
                    url = x.get(campo) or ""
                    if url.startswith(ORIGEN):
                        # La app pide los símbolos "univ" en "en" (TcgUtils.corregirLocaleUniversalDeSimbolo).
                        ruta = url[len(ORIGEN):].replace("univ/", "en/", 1) if url.startswith(ORIGEN + "univ/") else url[len(ORIGEN):]
                        rutas[ruta + ".webp"] = x.get("id") or ""
    # Pokémon TCG Pocket (serie "tcgp"): la app no lo muestra.
    return {r: s for r, s in rutas.items() if r.split("/")[1] != "tcgp"}


def sets_recientes():
    desde = (date.today() - timedelta(days=DIAS_RECIENTES)).isoformat()
    recientes = set()
    for idioma in IDIOMAS:
        for archivo in glob.glob(os.path.join(CATALOGO, idioma, "sets", "*.json")):
            with open(archivo, encoding="utf-8") as f:
                s = json.load(f)
            if (s.get("releaseDate") or "").replace("/", "-") >= desde:
                recientes.add(os.path.basename(archivo)[:-5])
    return recientes


def pedir(metodo, ruta):
    """Respuesta de TCGdex, None si es 404. Respeta el ritmo y reintenta; lanza si no se pudo."""
    global _turno, _fallos
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = "DeckAndDex-Espejo/1.0"
    ultimo = None
    for intento in range(4):
        with _candado:
            if _fallos >= MAX_FALLOS_SEGUIDOS:
                raise RuntimeError("TCGdex está fallando; se corta la corrida")
            ahora = time.monotonic()
            _turno = max(_turno + 1 / POR_SEGUNDO, ahora)
            espera = _turno - ahora
        time.sleep(espera)
        try:
            r = _local.s.request(metodo, ORIGEN + ruta, timeout=30)
            if r.status_code in (200, 404):
                with _candado:
                    _fallos = 0
                return r if r.status_code == 200 else None
            ultimo = f"HTTP {r.status_code}"
            pausa = r.headers.get("Retry-After", "")
            pausa = min(int(pausa), 120) if pausa.isdigit() else 2 ** (intento + 1)
        except requests.RequestException as e:
            ultimo = type(e).__name__
            pausa = 2 ** (intento + 1)
        with _candado:
            _fallos += 1
        time.sleep(pausa)
    raise RuntimeError(ultimo)


def aviso(texto):
    """Lo imprime y, en GitHub, lo deja a la vista en el resumen de la corrida."""
    print(texto, flush=True)
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::notice::{texto}", flush=True)


def huella(r):
    e = r.headers.get("ETag", "").strip('"').lower()
    return e if len(e) == 32 and all(c in "0123456789abcdef" for c in e) else None


def bajar(ruta, salida):
    """(ruta, bytes, estado): bajada, no-existe o el error."""
    try:
        r = pedir("GET", ruta)
        if r is None:
            return ruta, 0, "no-existe"
        d = r.content
        if d[:4] != b"RIFF" or d[8:12] != b"WEBP" or int.from_bytes(d[4:8], "little") + 8 != len(d):
            return ruta, 0, "no es un WebP completo"
        h = huella(r)
        if h and hashlib.md5(d).hexdigest() != h:
            return ruta, 0, "MD5 distinto"
        destino = os.path.join(salida, *ruta.split("/"))
        os.makedirs(os.path.dirname(destino), exist_ok=True)
        with open(destino + ".tmp", "wb") as f:
            f.write(d)
        os.replace(destino + ".tmp", destino)
        return ruta, len(d), "bajada"
    except Exception as e:
        return ruta, 0, str(e) or type(e).__name__


def cambio(ruta, md5):
    """True si la imagen de TCGdex ya no es la que está en el bucket."""
    try:
        r = pedir("HEAD", ruta)
        h = huella(r) if r is not None else None
        return h is not None and h != md5
    except Exception:
        return False


def subir(salida, destino):
    subprocess.run(
        ["rclone", "copy", salida, destino, "--checksum", "--transfers", "16", "--exclude", "*.tmp",
         "--stats-one-line", "--stats", "60s", "--header-upload", "Cache-Control: public, max-age=604800"],
        check=True)
    # Ya está en el bucket: se libera el disco para el siguiente lote.
    shutil.rmtree(salida)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--salida", help="carpeta (nueva o de esta copia) donde se bajan")
    p.add_argument("--existentes", help="lo que ya está en el bucket: 'ruta;md5' por línea (rclone lsf --format ph)")
    p.add_argument("--sets", default="", help="solo estos sets, separados por comas")
    p.add_argument("--limite", type=int, default=0)
    p.add_argument("--subir", help="destino de rclone; sin esto, solo baja")
    p.add_argument("--revisar-recientes", action="store_true")
    p.add_argument("--contar", action="store_true", help="solo dice cuántas faltan")
    o = p.parse_args()

    rutas = rutas_del_catalogo()
    if o.sets:
        elegidos = {s.strip().lower() for s in o.sets.split(",")}
        rutas = {r: s for r, s in rutas.items() if s.lower() in elegidos}
    en_bucket = {}
    if o.existentes:
        with open(o.existentes, encoding="utf-8") as f:
            for linea in f:
                ruta, _, md5 = linea.rstrip("\n").rpartition(";")
                if ruta:
                    en_bucket[ruta] = md5.lower()
    faltan = [r for r in rutas if r not in en_bucket
              and not (o.salida and os.path.exists(os.path.join(o.salida, *r.split("/"))))]
    aviso(f"{len(rutas)} imágenes en el catálogo, {len(en_bucket)} en el bucket "
          f"({sum(1 for m in en_bucket.values() if m)} con MD5), faltan {len(faltan)}")
    if o.contar:
        return
    if not o.salida:
        p.error("falta --salida")

    with ThreadPoolExecutor(HILOS) as grupo:
        if o.revisar_recientes:
            recientes = sets_recientes()
            revisar = [r for r, s in rutas.items() if s in recientes and en_bucket.get(r)]
            nuevas = [r for r, c in zip(revisar, grupo.map(lambda r: cambio(r, en_bucket[r]), revisar)) if c]
            print(f"{len(revisar)} de sets recientes revisadas, {len(nuevas)} cambiaron", flush=True)
            faltan = nuevas + faltan
        if o.limite:
            faltan = faltan[:o.limite]

        inicio, total, bajadas, no_existen, errores = time.time(), 0, 0, [], []
        for i in range(0, len(faltan), LOTE):
            en_lote = 0
            for ruta, n, estado in grupo.map(lambda r: bajar(r, o.salida), faltan[i:i + LOTE]):
                if estado == "bajada":
                    en_lote += 1
                    total += n
                elif estado == "no-existe":
                    no_existen.append(ruta)
                else:
                    errores.append((ruta, estado))
            bajadas += en_lote
            print(f"{min(i + LOTE, len(faltan))}/{len(faltan)}: {bajadas} bajadas, {total / 1e6:.0f} MB, "
                  f"{len(no_existen)} no existen, {len(errores)} errores, {time.time() - inicio:.0f} s", flush=True)
            if o.subir and en_lote:
                subir(o.salida, o.subir)
            if _fallos >= MAX_FALLOS_SEGUIDOS:
                print("TCGdex está fallando: se sigue en la próxima corrida.")
                break
    aviso(f"{bajadas} copiadas ({total / 1e6:.0f} MB), {len(no_existen)} no existen en TCGdex, {len(errores)} errores")
    for r in no_existen[:30]:
        print("  no existe en TCGdex:", r)
    for r, e in errores[:30]:
        print("  error:", r, "-", e)
    if errores:
        sys.exit(1)


if __name__ == "__main__":
    main()
