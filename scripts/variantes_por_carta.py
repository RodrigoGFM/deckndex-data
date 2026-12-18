"""Precio de cada variante de una carta, en un archivo chico POR CARTA, para el gráfico de la app.

precios_historial/<set>.json guarda un solo precio por día y la app lo baja entero (la colección y
el dashboard lo necesitan así). El desglose por variante ("Holofoil", "Reverse Holofoil",
"Unlimited Holofoil (Shadowless)"...) multiplicaba ese archivo por diez, así que va aparte:

    precios_variantes/<set>/<numero>.json          (ja/<set>/<numero>.json para los japoneses)
    {"fechas": ["2025-12-21", ...], "variantes": {"Holofoil": [12.5, null, ...], ...}}

La app lo pide solo al abrir el gráfico de esa carta (unos 3 KB comprimido). Hay archivo solo para
las cartas que alguna vez tuvieron más de una variante con precio: las demás ya tienen su única
línea en precios_historial. Igual que TCGplayer con los rangos largos, lo viejo va agrupado: los
últimos DIAS_DIARIOS días uno por día y el resto del año, uno por semana (el último de cada semana).

Estos archivos NO van en git (crecerían 16.000 archivos por día): son el estado. El workflow diario
los baja de R2 (estado/precios_variantes.tar.gz), les agrega el día y los vuelve a subir. Si se
perdieran, rellenar_variantes.py los rearma con los archivos diarios de tcgcsv.
"""

import json
import os
from datetime import date, timedelta

CARPETA = "precios_variantes"
DIAS_DIARIOS = 90
DIAS_TOTALES = 366


def nombre_de_archivo(numero):
    """Número de carta -> nombre de archivo seguro en cualquier sistema y en una URL. Letras,
    dígitos y "-" quedan igual; cualquier otro carácter va como _<hex>_ ("1 a" -> "1_20_a").
    La app arma el mismo nombre (TcgHistorialPrecios.archivoVariantesDeCarta)."""
    return "".join(
        c if (c.isascii() and c.isalnum()) or c == "-" else "_%X_" % ord(c) for c in numero
    ) + ".json"


def ruta_de_carta(raiz, set_id, numero):
    """set_id como en precios_historial, sin ".json": "base1", "ja/SV2a"."""
    return os.path.join(raiz, CARPETA, *set_id.split("/"), nombre_de_archivo(numero))


def cargar(ruta):
    """{fecha: {variante: valor}} de un archivo de carta, o None si no existe."""
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            datos = json.load(f)
    except FileNotFoundError:
        return None
    fechas = datos.get("fechas", [])
    por_fecha = {f: {} for f in fechas}
    for variante, valores in datos.get("variantes", {}).items():
        for fecha, valor in zip(fechas, valores):
            if valor is not None:
                por_fecha[fecha][variante] = valor
    return por_fecha


def reducir(por_fecha, hoy):
    """Lo que se guarda: el último año, día por día los últimos DIAS_DIARIOS y antes uno por
    semana (el último día con datos de cada semana ISO). Aplicarlo dos veces da lo mismo, así que
    el archivo del día anterior sirve de estado."""
    inicio = hoy - timedelta(days=DIAS_TOTALES - 1)
    corte = hoy - timedelta(days=DIAS_DIARIOS - 1)
    resultado = {}
    ultima_de_semana = {}
    for fecha in sorted(por_fecha):
        if not por_fecha[fecha]:
            continue
        dia = date.fromisoformat(fecha)
        if dia < inicio:
            continue
        if dia >= corte:
            resultado[fecha] = por_fecha[fecha]
        else:
            ultima_de_semana[dia.isocalendar()[:2]] = fecha
    for fecha in ultima_de_semana.values():
        resultado[fecha] = por_fecha[fecha]
    return resultado


def serializar(por_fecha):
    fechas = sorted(por_fecha)
    variantes = sorted({v for desglose in por_fecha.values() for v in desglose})
    return json.dumps(
        {"fechas": fechas, "variantes": {v: [por_fecha[f].get(v) for f in fechas] for v in variantes}},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def tiene_desglose(por_fecha):
    return any(len(desglose) > 1 for desglose in por_fecha.values())


def actualizar_carta(raiz, set_id, numero, dias, hoy):
    """Agrega [dias] ({fecha: {variante: valor}}) al archivo de la carta. Si no tenía archivo, se
    crea solo si en lo que queda hay algún día con más de una variante. True si cambió."""
    ruta = ruta_de_carta(raiz, set_id, numero)
    existente = cargar(ruta)
    por_fecha = dict(existente or {})
    for fecha, desglose in dias.items():
        if desglose:
            por_fecha[fecha] = {**por_fecha.get(fecha, {}), **desglose}
    por_fecha = reducir(por_fecha, hoy)
    if existente is None and not tiene_desglose(por_fecha):
        return False
    texto = serializar(por_fecha)
    if existente is not None:
        with open(ruta, "r", encoding="utf-8") as f:
            if f.read() == texto:
                return False
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta + ".tmp", "w", encoding="utf-8") as f:
        f.write(texto)
    os.replace(ruta + ".tmp", ruta)
    return True


def actualizar_set(raiz, set_id, desgloses, hoy):
    """Punto del día [hoy] ("YYYY-MM-DD") para cada carta de un set ({numero: {variante: valor}}).
    No hace nada si no está la carpeta precios_variantes/ (no se bajó el estado de R2: corrida
    local o R2 sin configurar), para no arrancar un estado nuevo que pise el de R2."""
    if not os.path.isdir(os.path.join(raiz, CARPETA)):
        return 0
    dia = date.fromisoformat(hoy)
    return sum(
        actualizar_carta(raiz, set_id, numero, {hoy: desglose}, dia)
        for numero, desglose in desgloses.items()
    )
