"""Copia liviana de precios_historial/ para publicar en R2 (lo que baja la app).

En git queda el historial completo, un punto por día. La app baja el archivo entero de un set para
graficar una carta, y con un año de datos serían 365 puntos por carta; acá se escribe una copia con
los puntos espaciados (ver espaciar_puntos.py: menos de 100 por año). La usa .github/actions/subir-a-r2.

Uso: python scripts/aligerar_historial.py ORIGEN DESTINO
"""

import json
import os
import sys
from datetime import date

from espaciar_puntos import fechas_a_conservar


def aligerar(historial):
    """{numero: [{"fecha", "precio"}]} espaciado. "Hoy" es el último día de todo el set y no la
    fecha del reloj: así un set sin precios nuevos no cambia de contenido en cada corrida."""
    fechas = [p["fecha"] for puntos in historial.values() for p in puntos]
    if not fechas:
        return historial
    hoy = date.fromisoformat(max(fechas))
    resultado = {}
    for numero, puntos in historial.items():
        conservar = set(fechas_a_conservar([p["fecha"] for p in puntos], hoy))
        resultado[numero] = [p for p in puntos if p["fecha"] in conservar]
    return resultado


def main():
    origen, destino = sys.argv[1], sys.argv[2]
    archivos = 0
    for carpeta, _, nombres in os.walk(origen):
        salida = os.path.join(destino, os.path.relpath(carpeta, origen))
        os.makedirs(salida, exist_ok=True)
        for nombre in nombres:
            if not nombre.endswith(".json"):
                continue
            with open(os.path.join(carpeta, nombre), "r", encoding="utf-8") as f:
                historial = json.load(f)
            with open(os.path.join(salida, nombre), "w", encoding="utf-8") as f:
                json.dump(aligerar(historial), f, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            archivos += 1
    if not archivos:
        sys.exit(f"No hay archivos en {origen}: no se publica una copia vacía.")
    print(f"{archivos} archivos de historial aligerados.")


if __name__ == "__main__":
    main()
