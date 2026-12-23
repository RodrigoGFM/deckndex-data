"""
Completa precios_historial/<set>.json hacia atrás con los días de tcgcsv que ya guardó
rellenar_variantes.py (--trabajo/<fecha>.json.gz). No descarga nada.

Por qué existe: el historial por set empezó cuando empezó el script diario (septiembre o noviembre
de 2026, según el set), y es el que grafican las cartas con una sola variante. Las que tienen más de
una ya tenían el año completo en precios_variantes/.

  - Mismo criterio que el diario: precio_representativo por producto y, si varios productos comparten
    número, el mayor.
  - Solo agrega fechas que la carta no tiene: nunca cambia ni borra un punto existente, ni agrega
    cartas nuevas al historial.
  - Agrega solo los días que después se publican (espaciar_puntos.py: diario los últimos 90 días y
    uno por semana hasta el año), para no inflar el repositorio con puntos que nadie baja.

Uso: python scripts/rellenar_historial.py --trabajo DIR [--raiz DIR] [--solo bw3 ja/SV2a]
"""
import argparse
import glob
import gzip
import json
import os
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from actualizar_precios import precio_representativo  # noqa: E402
from espaciar_puntos import fechas_a_conservar  # noqa: E402

# Margen al comparar un precio guardado con el anotado: se leen a distinta hora del día.
TOLERANCIA = 1.1
PROCESOS = min(8, os.cpu_count() or 1)


def leer(ruta):
    with open(ruta, "r", encoding="utf-8") as f:
        return json.load(f)


def precios_de(ruta):
    """(fecha, {productId: precio representativo}) de un día guardado."""
    with gzip.open(ruta, "rt", encoding="utf-8") as f:
        dia = json.load(f)
    precios = {}
    for product_id, variantes in dia.items():
        precio = precio_representativo(variantes)
        if precio is not None:
            precios[int(product_id)] = precio
    return os.path.basename(ruta)[:10], precios


def productos_que_contaban(productos, conocidos, dias, fecha):
    """De los [productos] que comparten número, los que el historial ya contaba cerca de [fecha]: se
    mira el día conocido más cercano y se descartan los que ese día valían más que lo anotado. Caso
    real: Base Set no contó las Shadowless hasta el 2026-10-14; sin esto la línea iría a los saltos
    entre el precio de una y el de la otra."""
    if len(productos) < 2 or not conocidos:
        return productos
    dia = date.fromisoformat(fecha)
    cercano = min(conocidos, key=lambda f: abs((date.fromisoformat(f) - dia).days))
    tope = conocidos[cercano] * TOLERANCIA
    return {p for p in productos if dias[cercano].get(p, 0) <= tope} or productos


def completar(historial, productos, dias):
    """Agrega a [historial] ({numero: [{"fecha", "precio"}]}) los puntos de [dias]
    ({fecha: {productId: precio}}) que falten. Devuelve cuántos agregó."""
    fechas = [p["fecha"] for puntos in historial.values() for p in puntos]
    if not fechas:
        return 0
    hoy = date.fromisoformat(max(fechas))
    agregados = 0
    for numero, puntos in historial.items():
        existentes = {p["fecha"] for p in puntos}
        conocidos = {p["fecha"]: p["precio"] for p in puntos if p["fecha"] in dias}
        propios = productos.get(numero, set())
        nuevos = {}
        for fecha, precios in dias.items():
            if fecha in existentes or fecha > hoy.isoformat():
                continue
            valores = [precios[p] for p in propios if p in precios]
            if len(valores) > 1:
                contaban = productos_que_contaban(propios, conocidos, dias, fecha)
                valores = [precios[p] for p in contaban if p in precios]
            if valores:
                nuevos[fecha] = max(valores)
        conservar = set(fechas_a_conservar(existentes | set(nuevos), hoy))
        nuevos = [{"fecha": f, "precio": v} for f, v in nuevos.items() if f in conservar]
        if nuevos:
            puntos.extend(nuevos)
            puntos.sort(key=lambda p: p["fecha"])
            agregados += len(nuevos)
    return agregados


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--trabajo", required=True, help="carpeta con los días guardados")
    parser.add_argument("--raiz", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--solo", nargs="*", default=None)
    args = parser.parse_args()

    dir_historial = os.path.join(args.raiz, "precios_historial")
    sets = sorted(
        os.path.relpath(r, dir_historial).replace(os.sep, "/")[:-5]
        for r in glob.glob(os.path.join(dir_historial, "**", "*.json"), recursive=True)
    )
    sets = [s for s in sets if not args.solo or s in args.solo]

    rutas = {os.path.basename(r)[:10]: r for r in glob.glob(os.path.join(args.trabajo, "*.json.gz"))}
    if not rutas:
        sys.exit(f"No hay días guardados en {args.trabajo}.")
    # Los días que quedan después de espaciar: los demás no hace falta ni leerlos.
    elegidas = fechas_a_conservar(rutas, date.fromisoformat(max(rutas)))
    with ProcessPoolExecutor(PROCESOS) as procesos:
        dias = dict(procesos.map(precios_de, [rutas[f] for f in elegidas]))
    print(f"{len(dias)} días ({elegidas[0]} a {elegidas[-1]}), {len(sets)} sets")

    archivos = puntos = 0
    for set_id in sets:
        ruta_precios = os.path.join(args.raiz, "precios", *f"{set_id}.json".split("/"))
        if not os.path.exists(ruta_precios):
            continue
        productos = {}
        for carta in leer(ruta_precios).get("cartas", []):
            if carta.get("numeroNormalizado") and carta.get("productId"):
                productos.setdefault(carta["numeroNormalizado"], set()).add(carta["productId"])
        ruta = os.path.join(dir_historial, *f"{set_id}.json".split("/"))
        historial = leer(ruta)
        agregados = completar(historial, productos, dias)
        if not agregados:
            continue
        # Mismo formato que actualizar_historial_de_set.
        with open(ruta + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            json.dump(historial, f, ensure_ascii=False, indent=2, sort_keys=True)
            f.write("\n")
        os.replace(ruta + ".tmp", ruta)
        archivos += 1
        puntos += agregados
    print(f"Listo: {puntos} puntos agregados en {archivos} archivos.")


if __name__ == "__main__":
    main()
