"""
Copia estática de las rutas de TCGdex que usa la app Deck & Dex, para servirlas desde R2
(https://data.deckndex.app/tcgdex/...) en vez de que cada usuario le pida a api.tcgdex.net.

Se baja de la API (no de tcgdex/cards-database) para que el JSON sea EXACTAMENTE el que la app ya
sabe leer. Una sola corrida diaria reemplaza miles de pedidos de usuarios.

Salida (carpeta tcgdex/, se sube a R2 tal cual):
  en/sets.json                 sets ordenados por releaseDate DESC (= sets?sort:field=releaseDate&sort:order=DESC)
  en/sets/<set>.json           detalle del set (= sets/<set>)
  en/series.json               (= series)
  en/series/<serie>.json       (= series/<serie>)
  en/illustrators.json         (= illustrators)
  en/detalles/<set>.json       {cardId: detalle} de TODAS las cartas del set, mismo formato que
                               assets/tcg/detalles/<set>.json de la app: un pedido por set.
  en/dex/<n>.json              cartas con ese dexId, como resumen (= cards?dexId=<n>)
  en/ilustradores/<slug>.json  cartas de ese ilustrador, como resumen (= cards?illustrator=...);
                               <slug> sale de slug_ilustrador(), que la app tiene que replicar.
  es/..., ja/...               sets.json, sets/<set>.json y detalles/<set>.json en español
                               (textos traducidos) y en japonés.

Catálogo propio: las cartas que la app tiene y TCGdex no (sets armados a mano, catálogos de
TCGPlayer, el catálogo japonés empaquetado...) están en catalogo-propio/<idioma>/<set>.json, que
genera scripts/exportar_catalogo_propio.py del repo de la app. Se MEZCLAN en la copia: sus cartas se
suman a sets/<set>.json, detalles/<set>.json y los índices; si el set no existe en TCGdex se crea, y
en sets.json va marcado con "deckndex": true (igual que cada carta propia en detalles/). Si TCGdex
llega a tener una carta con el mismo id, gana la de TCGdex.

Los resúmenes (dex/, ilustradores/) van del set más nuevo al más viejo y, dentro del set, por
número, igual que el catálogo de la app.

Incremental: el detalle de las cartas de un set se vuelve a bajar solo si el set es nuevo, si
cambió su lista de cartas, o si salió hace menos de DIAS_RECIENTES (TCGdex completa datos durante
las primeras semanas). --todo fuerza todo. dex/ e ilustradores/ se recalculan siempre a partir de
en/detalles/, sin red.

Uso:  python scripts/espejar_tcgdex.py [--todo] [--sets sv01,me05] [--salida tcgdex]
"""

import argparse
import json
import os
import re
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from urllib.parse import quote

import requests

API = "https://api.tcgdex.net/v2"
RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
PROPIO = os.path.join(RAIZ, "catalogo-propio")
IDIOMAS = ("en", "es", "ja")
# TCGdex corta si se le piden muchas cosas a la vez.
HILOS = 4
DIAS_RECIENTES = 120
# Si la API devuelve menos sets que esto, algo anda mal: no se borra nada.
MINIMO_SETS_PARA_BORRAR = 100

_local = threading.local()


def sesion():
    if not hasattr(_local, "s"):
        _local.s = requests.Session()
        _local.s.headers["User-Agent"] = "DeckAndDex-Espejo/1.0"
    return _local.s


def api(ruta, params=None):
    """JSON de la ruta, None si es 404. Reintenta errores de red y 5xx."""
    url = f"{API}/{ruta}"
    for intento in range(5):
        try:
            r = sesion().get(url, params=params, timeout=30)
            if r.status_code == 404:
                return None
            if r.status_code < 500 and r.status_code != 429:
                r.raise_for_status()
                return r.json()
        except (requests.ConnectionError, requests.Timeout, ValueError):
            pass
        time.sleep(2 ** intento)
    raise RuntimeError(f"No se pudo bajar {url}")


def leer(ruta):
    try:
        with open(ruta, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


escritos = 0


def escribir(ruta, datos):
    """Solo escribe si cambió, para no ensuciar git ni R2."""
    global escritos
    texto = json.dumps(datos, ensure_ascii=False, separators=(",", ":"))
    try:
        with open(ruta, encoding="utf-8") as f:
            if f.read() == texto:
                return
    except OSError:
        pass
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta, "w", encoding="utf-8", newline="\n") as f:
        f.write(texto)
    escritos += 1


def borrar_sobrantes(carpeta, nombres_validos):
    if not os.path.isdir(carpeta):
        return
    for nombre in os.listdir(carpeta):
        if nombre.endswith(".json") and nombre[:-5] not in nombres_validos:
            os.remove(os.path.join(carpeta, nombre))
            print(f"  borrado {carpeta}/{nombre}")


def archivo(id_):
    """Nombre de archivo para un id de TCGdex (los ids pueden tener '.', nunca '/')."""
    return id_.replace("/", "_")


def slug_ilustrador(nombre):
    """
    "Ryota Murayama" -> "ryota-murayama", "5ban Graphics" -> "5ban-graphics", "kirisAki" -> "kirisaki".
    Minúsculas, sin acentos, y todo lo que no sea letra o número pasa a ser un guion. La app tiene
    que calcular el mismo slug para pedir ilustradores/<slug>.json.
    """
    s = unicodedata.normalize("NFKD", nombre).encode("ascii", "ignore").decode("ascii").lower()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def es_reciente(set_detalle):
    fecha = set_detalle.get("releaseDate")
    if not fecha:
        return True
    try:
        return date.fromisoformat(fecha[:10]) >= date.today() - timedelta(days=DIAS_RECIENTES)
    except ValueError:
        return True


def cargar_propio(idioma):
    """{setId: {"set": ..., "despuesDe": ..., "cartas": {id: detalle}}} de catalogo-propio/<idioma>/."""
    carpeta = os.path.join(PROPIO, idioma)
    if not os.path.isdir(carpeta):
        return {}
    propio = {}
    for nombre in sorted(os.listdir(carpeta)):
        if nombre.endswith(".json"):
            datos = leer(os.path.join(carpeta, nombre))
            if datos and datos.get("cartas"):
                propio[datos["set"]["id"]] = datos
    return propio


def espejar_idioma(idioma, salida, todo, solo_sets):
    """Baja sets y detalles de cartas de un idioma y les mezcla el catálogo propio."""
    base = os.path.join(salida, idioma)
    propio = cargar_propio(idioma)
    ids_propios = {cid for p in propio.values() for cid in p["cartas"]}
    print(f"[{idioma}] lista de sets")
    lista = api(f"{idioma}/sets", {"sort:field": "releaseDate", "sort:order": "DESC"})
    escribir(os.path.join(base, "sets.json"), lista)
    ids = [s["id"] for s in lista]
    if solo_sets:
        ids = [i for i in ids if i in solo_sets]

    with ThreadPoolExecutor(HILOS) as pool:
        detalles_sets = dict(zip(ids, pool.map(lambda i: api(f"{idioma}/sets/{quote(i, safe='')}"), ids)))

    fallas = []
    a_refrescar = []
    for set_id in ids:
        nuevo = detalles_sets[set_id]
        ruta_set = os.path.join(base, "sets", archivo(set_id) + ".json")
        anterior = leer(ruta_set)
        if nuevo is None:
            continue
        # TCGdex a veces responde 200 con el set vacío: no se pisa una copia buena (las cartas
        # propias mezcladas en la corrida anterior no cuentan).
        if not nuevo.get("cards") and anterior and any(not c.get("deckndex") for c in anterior.get("cards") or []):
            print(f"  {set_id}: vino sin cartas, se conserva la copia anterior")
            detalles_sets[set_id] = anterior
            continue
        escribir(ruta_set, nuevo)
        cartas_actuales = leer(os.path.join(base, "detalles", archivo(set_id) + ".json")) or {}
        # Las propias que se mezclaron en la corrida anterior no cuentan como diferencia.
        cartas_actuales = {k: v for k, v in cartas_actuales.items() if not v.get("deckndex")}
        ids_cartas = [c["id"] for c in nuevo.get("cards") or []]
        if todo or es_reciente(nuevo) or set(ids_cartas) != set(cartas_actuales):
            a_refrescar.append((set_id, ids_cartas, cartas_actuales))

    total = sum(len(x[1]) for x in a_refrescar)
    print(f"[{idioma}] {len(ids)} sets, se refrescan las cartas de {len(a_refrescar)} ({total} cartas)")
    with ThreadPoolExecutor(HILOS) as pool:
        for set_id, ids_cartas, anteriores in a_refrescar:
            def bajar(cid):
                try:
                    return api(f"{idioma}/cards/{quote(cid, safe='')}")
                except RuntimeError:
                    return None

            resultado = {}
            for cid, det in zip(ids_cartas, pool.map(bajar, ids_cartas)):
                det = det or anteriores.get(cid)
                if det is None:
                    fallas.append(cid)
                    continue
                resultado[cid] = det
            escribir(os.path.join(base, "detalles", archivo(set_id) + ".json"), resultado)

    if propio and not solo_sets:
        lista = mezclar_propio(base, lista, propio)

    if not solo_sets and len(lista) >= MINIMO_SETS_PARA_BORRAR:
        validos = {archivo(i) for i in ids if detalles_sets.get(i) is not None} | {archivo(i) for i in propio}
        borrar_sobrantes(os.path.join(base, "sets"), validos)
        borrar_sobrantes(os.path.join(base, "detalles"), validos)

    if fallas:
        print(f"[{idioma}] {len(fallas)} cartas no se pudieron bajar: {', '.join(fallas[:20])}")
    return lista, fallas


def mezclar_propio(base, lista, propio):
    """Suma las cartas propias a sets/ y detalles/ (y los sets que faltan a sets.json). Devuelve la lista nueva."""
    lista = [s for s in lista if not s.get("deckndex")]
    ids_en_lista = {s["id"] for s in lista}
    # La lista de TCGdex no trae fechas: se toman del detalle de cada set, para ubicar los propios.
    fechas = {}
    for s in lista:
        det = leer(os.path.join(base, "sets", archivo(s["id"]) + ".json")) or {}
        if det.get("releaseDate"):
            fechas[s["id"]] = det["releaseDate"]
    cartas_sumadas = 0
    # Primero los que van después de un set que ya está en la lista, así un set propio puede ir
    # después de otro propio (box1 va después de nypc).
    pendientes, orden = set(propio), []
    while pendientes:
        listos = [i for i in pendientes if propio[i].get("despuesDe") not in pendientes] or list(pendientes)
        for i in sorted(listos):
            orden.append(i)
            pendientes.discard(i)
    for set_id in orden:
        p = propio[set_id]
        ruta_set = os.path.join(base, "sets", archivo(set_id) + ".json")
        ruta_det = os.path.join(base, "detalles", archivo(set_id) + ".json")
        existe = set_id in ids_en_lista
        detalle_set = (leer(ruta_set) if existe else None) or {**p["set"], "deckndex": True, "cards": []}
        detalles = {k: v for k, v in ((leer(ruta_det) or {}) if existe else {}).items() if not v.get("deckndex")}
        briefs = list(detalle_set.get("cards") or []) if existe else []
        ids_briefs = {c["id"] for c in briefs}
        for cid, det in p["cartas"].items():
            if cid in detalles:
                continue  # TCGdex ya la tiene: gana la de TCGdex
            detalles[cid] = {**det, "deckndex": True}
            if "dexId" in det:
                detalles[cid]["dexId"] = lista_dex(det["dexId"])
            cartas_sumadas += 1
            if cid not in ids_briefs:
                briefs.append({**resumen(det), "deckndex": True})
        if existe:
            briefs.sort(key=lambda c: clave_numero(c.get("localId")))
        detalle_set["cards"] = briefs
        escribir(ruta_set, detalle_set)
        escribir(ruta_det, detalles)
        if not existe:
            brief = {k: v for k, v in detalle_set.items() if k not in ("cards", "serie", "releaseDate")}
            ubicar_set(lista, brief, p.get("despuesDe"), detalle_set.get("releaseDate"), fechas)
            if detalle_set.get("releaseDate"):
                fechas[set_id] = detalle_set["releaseDate"]
            ids_en_lista.add(set_id)
    escribir(os.path.join(base, "sets.json"), lista)
    print(f"[{os.path.basename(base)}] catálogo propio: {len(propio)} sets, {cartas_sumadas} cartas que TCGdex no tiene")
    return lista


def ubicar_set(lista, brief, despues_de, fecha, fechas):
    """Mete [brief] en [lista] (del set más nuevo al más viejo): justo después de [despues_de], o por fecha."""
    ids = [s["id"] for s in lista]
    if despues_de in ids:
        lista.insert(ids.index(despues_de) + 1, brief)
        return
    if fecha:
        for i, s in enumerate(lista):
            if fechas.get(s["id"]) and fechas[s["id"]] < fecha:
                lista.insert(i, brief)
                return
    lista.append(brief)


def lista_dex(dex):
    """TCGdex trae dexId como lista; las cartas propias a veces como número."""
    if dex is None:
        return []
    return dex if isinstance(dex, list) else [dex]


def resumen(det):
    r = {"id": det["id"], "localId": det.get("localId"), "name": det.get("name")}
    if det.get("image"):
        r["image"] = det["image"]
    return r


def clave_numero(local_id):
    """"001" -> (0, 1, ""), "TG05" -> (1, 5, "TG"): primero los números puros."""
    m = re.match(r"^(\D*)(\d+)(.*)$", local_id or "")
    if not m:
        return (2, 0, local_id or "")
    return (0 if not m.group(1) else 1, int(m.group(2)), m.group(1) + m.group(3))


def armar_indices(salida, lista_sets):
    """dex/ e ilustradores/ a partir de en/detalles/, sin red."""
    base = os.path.join(salida, "en")
    orden_set = {s["id"]: i for i, s in enumerate(lista_sets)}
    por_dex, por_ilustrador = {}, {}
    carpeta = os.path.join(base, "detalles")
    for nombre in os.listdir(carpeta):
        for det in (leer(os.path.join(carpeta, nombre)) or {}).values():
            set_id = (det.get("set") or {}).get("id", "")
            clave = (orden_set.get(set_id, len(orden_set)), clave_numero(det.get("localId")), det["id"])
            for dex in lista_dex(det.get("dexId")):
                por_dex.setdefault(str(dex), []).append((clave, det))
            if det.get("illustrator"):
                slug = slug_ilustrador(det["illustrator"])
                if slug:
                    por_ilustrador.setdefault(slug, []).append((clave, det))

    for destino, grupos in (("dex", por_dex), ("ilustradores", por_ilustrador)):
        for k, cartas in grupos.items():
            cartas.sort(key=lambda x: x[0])
            escribir(os.path.join(base, destino, k + ".json"), [resumen(d) for _, d in cartas])
        borrar_sobrantes(os.path.join(base, destino), set(grupos))
    print(f"[en] índices: {len(por_dex)} dexIds, {len(por_ilustrador)} ilustradores")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--todo", action="store_true", help="vuelve a bajar el detalle de todas las cartas")
    p.add_argument("--sets", help="solo estos sets (separados por coma), para probar")
    p.add_argument("--salida", default=os.path.join(RAIZ, "tcgdex"))
    a = p.parse_args()
    solo = set(a.sets.split(",")) if a.sets else None
    inicio = time.time()

    print("[en] series e ilustradores")
    series = api("en/series")
    escribir(os.path.join(a.salida, "en", "series.json"), series)
    with ThreadPoolExecutor(HILOS) as pool:
        for s, det in zip(series, pool.map(lambda s: api(f"en/series/{quote(s['id'], safe='')}"), series)):
            if det is not None:
                escribir(os.path.join(a.salida, "en", "series", archivo(s["id"]) + ".json"), det)
    escribir(os.path.join(a.salida, "en", "illustrators.json"), api("en/illustrators"))

    listas, fallas = {}, []
    for idioma in IDIOMAS:
        listas[idioma], f = espejar_idioma(idioma, a.salida, a.todo, solo)
        fallas += f
    armar_indices(a.salida, listas["en"])

    print(f"Listo en {time.time() - inicio:.0f} s: {escritos} archivos cambiados, {len(fallas)} cartas sin bajar.")
    # Que falle la corrida si se perdió una parte grande (TCGdex caído a mitad de camino).
    if len(fallas) > 500:
        sys.exit(1)


if __name__ == "__main__":
    main()
