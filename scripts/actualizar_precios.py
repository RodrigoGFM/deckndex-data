#!/usr/bin/env python3
"""
Descarga diaria de precios de TCGPlayer (vía tcgcsv.com) para el catálogo Pokémon TCG, y los
organiza por set usando los IDs de set que ya usa la app (los de TCGdex, https://api.tcgdex.net).

Por qué existe este script (contexto para quien lo lea después):
- TCGdex ya trae precios de TCGplayer en cada carta, pero de forma incompleta.
- tcgcsv.com sí tiene (casi) todos los precios de TCGplayer, pero organizados con SUS PROPIOS
  IDs de "categoría"/"grupo"/"producto", que no tienen relación directa con los IDs de TCGdex.
- La app YA recibe, cuando TCGdex sí tiene precio para una variante, el productId real de
  TCGPlayer (ver TcgModels.kt -> TcgPrice.productId). Por eso este script NO necesita emparejar
  carta por carta: alcanza con emparejar SETS (tcgcsv "group" <-> TCGdex "set"), y dentro de cada
  set ya emparejado, cruzar productos por NÚMERO de carta como respaldo para las cartas donde
  TCGdex no trae ningún precio (y por lo tanto no trae productId tampoco).

Salida (se commitea a este mismo repo):
  precios/index.json           - resumen: última actualización, cobertura, sets sin emparejar
  precios/<tcgdexSetId>.json   - precios de ESE set (uno por archivo, para que la app solo baje
                                  el set que necesita en cada momento, igual que ya hace con todo
                                  lo demás)
  mapeo-sets.json              - correspondencia TCGdex <-> TCGplayer, con una sección "manual"
                                  editable a mano para corregir o excluir casos puntuales

No requiere secretos ni tokens propios: usa el GITHUB_TOKEN automático que GitHub Actions le da
a cada corrida del workflow para poder hacer commit en este mismo repo.
"""

import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from difflib import SequenceMatcher

import requests

import variantes_por_carta  # noqa: E402  (mismo directorio que este script)

# GitHub Actions (runners "ubuntu-latest") no tiene salida IPv6 confiable — api.tcgdex.net
# publica un registro AAAA además del A, y en algunas corridas el runner intenta conectarse por
# IPv6 primero y falla con "Network is unreachable" (errno 101) antes de probar IPv4 (mismo
# problema documentado en https://github.com/actions/runner-images/issues/668). tcgcsv.com no
# mostró el mismo síntoma en las corridas reales, pero como también publica AAAA, se fuerza IPv4
# para las dos por las dudas — ninguna de las dos necesita IPv6 para funcionar.
import socket
import urllib3.util.connection as _urllib3_conexion

def _forzar_ipv4():
    return socket.AF_INET

_urllib3_conexion.allowed_gai_family = _forzar_ipv4

# --- Configuración ---

TCGCSV_BASE = "https://tcgcsv.com"
# api.tcgdex.net tiene espejos regionales (na2/eu1/eu2) que resuelven a IPs DISTINTAS entre sí
# (confirmado por DNS: na2 apunta a la misma IP que el dominio genérico, eu1 y eu2 son servidores
# realmente distintos). Como la corrida real en GitHub Actions falló dos veces seguidas contra el
# dominio genérico con "Network is unreachable" (ver commit sobre IPv4 forzado, más arriba), se
# prueba una lista de hosts en orden y se seguir con el próximo si uno falla — así, si el problema
# es específico de la ruta de red hacia esa IP en particular (y no algo que el forzado de IPv4 ya
# resuelva del todo), un espejo en otra región puede seguir funcionando igual.
TCGDEX_BASES = [
    "https://api.eu1.tcgdex.net/v2/en",
    "https://api.eu2.tcgdex.net/v2/en",
    "https://api.na2.tcgdex.net/v2/en",
    "https://api.tcgdex.net/v2/en",
]
CATEGORIA_POKEMON_NOMBRE = "pokemon"  # se busca por nombre, no se asume el ID fijo
# Categoría "Pokemon Japan" de TCGplayer: las cartas en japonés, con sus propios grupos y productos
# (ver mapeo-sets.json -> "japoneses" y procesar_sets_japoneses).
CATEGORIA_POKEMON_JAPON = 85
DIR_JAPONESES = "ja"
PAUSA_ENTRE_PEDIDOS = 0.3  # segundos, más conservador que el mínimo sugerido por tcgcsv.com

# Cabecera propia: tcgcsv.com bloquea User-Agents genéricos.
HEADERS = {"User-Agent": "PokedexApp-PriceSync/1.0 (contacto: rgformenti@gmail.com)"}

SESION = requests.Session()
SESION.headers.update(HEADERS)

_RE_PREFIJO_SET = re.compile(r"^[a-z0-9]{2,6}\d*\s*:\s*")
_RE_NO_ALFANUM = re.compile(r"[^a-z0-9]+")
_RE_ESPACIOS = re.compile(r"\s+")
_RE_PAREN_CORCHETES = re.compile(r"\s*\([^)]*\)|\s*\[[^\]]*\]")
_RE_SUFIJO_NUMERO = re.compile(r"\s+-\s+[A-Za-z]*\s?\d+([/-]\d+)?\s*$")
_RE_BASIC = re.compile(r"^Basic\s+")
_RE_INICIA_LETRA = re.compile(r"^[A-Za-z]")

_cache_productos_grupo = {}
_cache_precios_grupo = {}

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIR_PRECIOS = os.path.join(RAIZ, "precios")
ARCHIVO_MAPEO = os.path.join(RAIZ, "mapeo-sets.json")
# Historial diario de precio por carta -- a pedido del usuario ("guardar el precio de cartas
# diariamente para poder generar gráficos de coste con el tiempo"), pensado para graficarse en el
# detalle de cada carta de la app. Se guarda ACÁ (server-side, en este mismo repo, un archivo por
# set) en vez de que cada instalación de la app arme su propio historial local: así todos los
# usuarios ven la MISMA historia completa (incluso la de antes de instalar la app o de abrirla un
# día puntual), se calcula UNA sola vez para todo el mundo en vez de una vez por dispositivo, y la
# app solo tiene que bajar el archivo de ESTE set cuando el usuario realmente abre el gráfico de
# precio de una carta de ese set (mismo patrón de descarga perezosa y cacheada 24hs que ya usa
# para precios/<setId>.json), no escanear el catálogo entero todos los días.
DIR_PRECIOS_HISTORIAL = os.path.join(RAIZ, "precios_historial")

# ~2.7 años de puntos diarios antes de empezar a descartar los más viejos -- mismo límite que se
# había usado en el primer intento (fallido, ver commit) de este feature del lado de la app.
MAX_PUNTOS_HISTORIAL = 1000

# Umbral mínimo de similitud de nombre para considerar dos sets como "el mismo" (0 a 1).
UMBRAL_SIMILITUD = 0.55


def pedir_json(url, params=None, headers=None):
    """GET con reintentos simples y la pausa de cortesía que pide tcgcsv.com."""
    ultimo_error = None
    for intento in range(3):
        try:
            resp = SESION.get(url, params=params, headers=headers, timeout=30)
            resp.raise_for_status()
            time.sleep(PAUSA_ENTRE_PEDIDOS)
            return resp.json()
        except Exception as e:  # noqa: BLE001 - queremos capturar cualquier falla de red/HTTP
            ultimo_error = e
            time.sleep(1.5 * (intento + 1))
    raise RuntimeError(f"No se pudo obtener {url}: {ultimo_error}")


def pedir_json_tcgdex(ruta):
    """Como pedir_json, pero probando cada host de TCGDEX_BASES en orden — si uno falla (ej. un
    espejo regional con problemas de red puntuales), sigue con el próximo en vez de rendirse.
    `ruta` es la parte después de la base, ej. "/sets" o "/sets/base1"."""
    ultimo_error = None
    for base in TCGDEX_BASES:
        try:
            return pedir_json(f"{base}{ruta}")
        except Exception as e:  # noqa: BLE001
            print(f"  Aviso: {base}{ruta} falló ({e}), probando el próximo host de TCGdex...")
            ultimo_error = e
    raise RuntimeError(f"Ningún host de TCGdex respondió para {ruta}: {ultimo_error}")


def normalizar_nombre(texto):
    """Minúsculas, sin acentos, sin puntuación, para comparar nombres de sets entre las dos APIs
    (ej. TCGdex "Scarlet & Violet" vs tcgcsv "SV01: Scarlet & Violet" deben poder emparejarse)."""
    if not texto:
        return ""
    sin_acentos = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    sin_prefijo = _RE_PREFIJO_SET.sub("", sin_acentos.lower())
    solo_alfanumerico = _RE_NO_ALFANUM.sub(" ", sin_prefijo)
    return _RE_ESPACIOS.sub(" ", solo_alfanumerico).strip()


def normalizar_numero(numero):
    """'094/167' -> '94'; '094' -> '94'; 'SWSH061' se deja tal cual en minúsculas. Los números de
    carta de TCGdex (localId) y de tcgcsv (extendedData "Number") no siempre coinciden en formato
    (ceros a la izquierda, sufijo "/total"), así que los normalizamos antes de comparar."""
    if not numero:
        return ""
    base = str(numero).split("/")[0].strip().lower()
    sin_ceros = base.lstrip("0") or "0"
    return sin_ceros


def similitud(a, b):
    return SequenceMatcher(None, a, b).ratio()


def normalizar_nombre_producto(texto):
    """Minúsculas, sin acentos, sin puntuación — para el nombre de un producto INDIVIDUAL de
    tcgcsv (ej. 'Bulbasaur', 'Pikachu (Blue Border)'), no de un set entero. Se usa solo en
    cruzar_por_nombre; a diferencia de normalizar_nombre (para nombres de SET) no hace falta
    quitar ningún prefijo tipo 'SV01: '."""
    if not texto:
        return ""
    sin_acentos = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode("ascii")
    solo_alfanumerico = _RE_NO_ALFANUM.sub(" ", sin_acentos.lower())
    return _RE_ESPACIOS.sub(" ", solo_alfanumerico).strip()


def cruzar_por_nombre(productos, tcgdex_id):
    """Respaldo para sets de tcgcsv cuyos productos NO traen 'Number' en extendedData — ej. "My
    First Battle" (mfb): confirmado consultando tcgcsv.com en vivo que sus 50 productos (thematic
    starter sin numeración propia, a diferencia de una expansión normal) no traen ese campo, así
    que el camino normal de procesar_set los descartaba a TODOS y el set quedaba con "cartas": []
    — la app entonces caía al precio que trae TCGdex por defecto (CardMarket, en euros) para esas
    cartas en vez del de TCGPlayer, que es justo lo que este script existe para arreglar.

    En vez de número, cruzamos cada producto con su carta de TCGdex por NOMBRE (cada producto de
    tcgcsv en este tipo de set tiene un nombre único, ej. distingue "Bulbasaur" de "Bulbasaur (Blue
    Border)"). Devuelve productId -> localId de TCGdex (para que el resto de procesar_set siga
    exactamente el mismo camino que ya usa para el cruce por número — mismo campo "numero" de
    salida, misma normalización). Los productos sin un match único (0 o más de 1 candidato) se
    descartan en silencio, igual que un producto sin match por número en el camino normal.
    """
    cartas = obtener_cartas_tcgdex_de_set(tcgdex_id)
    if not cartas:
        return {}

    nombre_a_local_ids = {}
    for carta in cartas:
        clave = normalizar_nombre_producto(carta.get("name", ""))
        if clave:
            nombre_a_local_ids.setdefault(clave, []).append(carta.get("localId"))

    resultado = {}
    sin_match = []
    for prod in productos:
        clave = normalizar_nombre_producto(prod.get("name", ""))
        candidatos = nombre_a_local_ids.get(clave)
        if candidatos and len(candidatos) == 1:
            resultado[prod["productId"]] = candidatos[0]
        else:
            sin_match.append(prod.get("name"))

    if sin_match:
        print(f"  {tcgdex_id}: cruce por nombre sin match para {len(sin_match)} producto(s): "
              f"{', '.join(str(n) for n in sin_match[:10])}"
              f"{' ...' if len(sin_match) > 10 else ''}")

    return resultado


# --- Paso 1: traer categorías, grupos (tcgcsv) y sets (TCGdex) ---

def obtener_categoria_pokemon():
    data = pedir_json(f"{TCGCSV_BASE}/tcgplayer/categories")
    for categoria in data.get("results", []):
        if CATEGORIA_POKEMON_NOMBRE in categoria.get("name", "").lower():
            return categoria["categoryId"]
    raise RuntimeError("No se encontró la categoría 'Pokemon' en tcgcsv.com/tcgplayer/categories")


def obtener_grupos_tcgcsv(category_id):
    data = pedir_json(f"{TCGCSV_BASE}/tcgplayer/{category_id}/groups")
    return data.get("results", [])


def obtener_sets_tcgdex():
    # Set "brief": id, name, releaseDate, symbol, logo, cardCount — ver TcgSetInfo en TcgModels.kt
    return pedir_json_tcgdex("/sets")


def obtener_cartas_tcgdex_de_set(tcgdex_id, fallidos=None):
    """Detalle completo de UN set de TCGdex (incluye su arreglo de cartas 'brief': id/localId/
    name/image). Solo se pide para sets que lo necesitan (ver cruzar_por_nombre) — no para los
    ~200 sets normales, que ya se cruzan por número sin tener que bajar sus cartas. Si TCGdex no
    responde devuelve [] y, si se pasa [fallidos] (un set), agrega ahí el id del set."""
    try:
        detalle = pedir_json_tcgdex(f"/sets/{tcgdex_id}")
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR al pedir el detalle de {tcgdex_id} para cruzar por nombre: {e}")
        if fallidos is not None:
            fallidos.add(tcgdex_id)
        return []
    return detalle.get("cards", []) or []


# --- Paso 2: emparejar sets de tcgcsv con sets de TCGdex ---

def calcular_candidatos(grupos_tcgcsv, sets_tcgdex):
    """Para cada grupo de tcgcsv, calcula un puntaje de similitud contra cada set de TCGdex.
    Devuelve una lista de (puntaje, groupId, tcgdexId) ordenada de mayor a menor puntaje, para
    poder armar un emparejamiento 1 a 1 de forma golosa (greedy) más abajo."""
    nombres_tcgdex = {s["id"]: normalizar_nombre(s.get("name", "")) for s in sets_tcgdex}

    candidatos = []
    for grupo in grupos_tcgcsv:
        nombre_grupo = normalizar_nombre(grupo.get("name", ""))
        if not nombre_grupo:
            continue
        for tcgdex_id, nombre_tcgdex in nombres_tcgdex.items():
            if not nombre_tcgdex:
                continue
            puntaje = similitud(nombre_grupo, nombre_tcgdex)
            # Corrección importante (encontrada revisando la primera corrida real): cuando el
            # nombre de TCGdex es corto y "genérico" (ej. "Scarlet & Violet", "XY", "Sun & Moon" —
            # el set BASE de una generación) y el de tcgcsv es "<nombre> Base Set", el ratio de
            # SequenceMatcher penaliza más ese sufijo largo que un sufijo corto tipo "151" o
            # "Promos" — así que, por pura aritmética de longitud, terminaba prefiriendo el set
            # EQUIVOCADO (ej. "SV: Scarlet & Violet 151" en vez de "SV01: ... Base Set"). Como
            # "Base Set" es exactamente la forma en que TCGplayer nombra al set base de cada
            # generación, si el nombre de tcgcsv termina en "base set" y el de TCGdex no contiene
            # ya las palabras "base"/"set" (para no afectar sets que sí se llaman así en TCGdex),
            # empujamos el puntaje hacia arriba en vez de dejar que la longitud del sufijo decida.
            if nombre_grupo.endswith("base set") and "base" not in nombre_tcgdex and "set" not in nombre_tcgdex:
                puntaje = max(puntaje, similitud(nombre_grupo.removesuffix(" base set"), nombre_tcgdex) + 0.05)
            puntaje = min(puntaje, 1.0)  # el bonus de arriba puede pasarse de 1.0, es solo un desempate
            if puntaje >= UMBRAL_SIMILITUD:
                candidatos.append((puntaje, grupo["groupId"], tcgdex_id))

    candidatos.sort(key=lambda x: x[0], reverse=True)
    return candidatos


def emparejar_greedy(candidatos):
    """Asignación 1 a 1: recorre los candidatos de mayor a menor puntaje y va asignando mientras
    ninguno de los dos lados ya esté usado. Simple pero suficiente para ~200 sets por año."""
    grupos_usados = set()
    tcgdex_usados = set()
    mapeo = {}
    for puntaje, group_id, tcgdex_id in candidatos:
        if group_id in grupos_usados or tcgdex_id in tcgdex_usados:
            continue
        mapeo[tcgdex_id] = {"groupId": group_id, "puntaje": round(puntaje, 3)}
        grupos_usados.add(group_id)
        tcgdex_usados.add(tcgdex_id)
    return mapeo


def cargar_mapeo_existente():
    if os.path.exists(ARCHIVO_MAPEO):
        with open(ARCHIVO_MAPEO, "r", encoding="utf-8") as f:
            datos = json.load(f)
            datos.setdefault("catalogo_tcgcsv", {})
            datos.setdefault("ignorar_tcgdex_ids", [])
            datos.setdefault("gruposAdicionales", {})
            datos.setdefault("cartas_manual", {})
            datos.setdefault("japoneses", {})
            return datos
    return {
        "manual": {}, "ignorar_group_ids": [], "automatico": {}, "catalogo_tcgcsv": {},
        "ignorar_tcgdex_ids": [], "gruposAdicionales": {}, "cartas_manual": {}, "japoneses": {},
    }


def construir_mapeo(grupos_tcgcsv, sets_tcgdex):
    mapeo_guardado = cargar_mapeo_existente()
    manual = mapeo_guardado.get("manual", {})  # tcgdexId -> groupId, a mano, tiene prioridad
    ignorar = set(mapeo_guardado.get("ignorar_group_ids", []))  # groupIds que NO son sets reales
    # (ej. cajas selladas, bundles) — se agregan a mano después de revisar "sin_emparejar"
    # OJO: los grupos ya asignados a mano NO se excluyen acá del pool automático — un mismo
    # groupId de tcgcsv puede ser, legítimamente, el precio correcto para MÁS DE UN set de
    # TCGdex a la vez (ej. "exu" está mapeado a mano al mismo grupo que "ex10", porque de verdad
    # comparten el mismo producto físico en TCGplayer — "ex10" todavía necesita emparejarse
    # automáticamente con ESE grupo). Se probó excluir estos grupos y rompió justo ese caso. El
    # problema real que motivó esa idea (un set de PRUEBA de TCGdex, "sp"/"Sample", que no es una
    # expansión real, se emparejaba por casualidad de nombre con un grupo ya usado por "sm1") se
    # resuelve mejor excluyendo ESE set puntual de TCGdex (ver "ignorar_tcgdex_ids" abajo) en vez
    # de bloquear el grupo para todo el mundo.
    ids_tcgdex_ignorados = set(mapeo_guardado.get("ignorar_tcgdex_ids", []))
    sets_tcgdex = [s for s in sets_tcgdex if s["id"] not in ids_tcgdex_ignorados]
    # Los grupos que se cubren como "catálogo completo" (ver catalogo_tcgcsv más abajo, y
    # procesar_set_catalogo_completo) tampoco son candidatos para el emparejamiento normal —
    # ya tienen su propio archivo de salida armado directamente desde tcgcsv, y no representan
    # ningún set real de TCGdex con el que puedan compartirse legítimamente.
    catalogo_tcgcsv = mapeo_guardado.get("catalogo_tcgcsv", {})  # setIdSintetico -> groupId
    ignorar = ignorar | set(catalogo_tcgcsv.values())

    grupos_validos = [g for g in grupos_tcgcsv if g["groupId"] not in ignorar]
    candidatos = calcular_candidatos(grupos_validos, sets_tcgdex)
    automatico = emparejar_greedy(candidatos)

    # El mapeo manual pisa cualquier resultado automático para ese tcgdexId.
    mapeo_final = dict(automatico)
    ids_grupo_por_manual = set()
    for tcgdex_id, group_id in manual.items():
        mapeo_final[tcgdex_id] = {"groupId": group_id, "puntaje": None, "manual": True}
        ids_grupo_por_manual.add(group_id)

    ids_tcgdex_todos = {s["id"] for s in sets_tcgdex}
    ids_grupo_todos = {g["groupId"] for g in grupos_validos}
    tcgdex_sin_emparejar = sorted(ids_tcgdex_todos - set(mapeo_final.keys()))
    grupos_usados = {v["groupId"] for v in mapeo_final.values()} | ids_grupo_por_manual
    grupos_sin_emparejar = sorted(ids_grupo_todos - grupos_usados)

    # Persistimos el resultado automático (no el final con manual mezclado) para que la próxima
    # corrida no tenga que recalcular todo, y para que sea fácil ver qué decidió el algoritmo vs.
    # qué corrigió una persona.
    mapeo_guardado["automatico"] = {k: v for k, v in automatico.items() if k not in manual}
    guardar_mapeo(mapeo_guardado)

    grupos_adicionales = mapeo_guardado.get("gruposAdicionales", {})
    return mapeo_final, tcgdex_sin_emparejar, grupos_sin_emparejar, catalogo_tcgcsv, grupos_adicionales


def guardar_mapeo(mapeo_guardado):
    with open(ARCHIVO_MAPEO, "w", encoding="utf-8") as f:
        json.dump(mapeo_guardado, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


# --- Paso 3: por cada set emparejado, traer productos + precios y armar el JSON de salida ---

def precio_representativo(variantes):
    """Precio "representativo" de UNA carta a partir de sus variantes de precio -- mismo criterio
    que ya usa la app para ordenar el catálogo completo por precio (ver
    TcgManager.obtenerPreciosParaCatalogo en el proyecto de la app): de cada variante se toma
    market, o si no hay mid, o si no hay low, o si no hay high, o si no hay directLow -- y entre
    todas las variantes de la carta, el MAYOR de esos valores. No pretende ser el precio "correcto"
    de una variante puntual, solo un único número por carta por día que alcance para un gráfico de
    tendencia."""
    valores = []
    for variante in variantes.values():
        valor = variante.get("market")
        for campo in ("mid", "low", "high", "directLow"):
            if valor is not None:
                break
            valor = variante.get(campo)
        if valor is not None:
            valores.append(valor)
    return max(valores) if valores else None


def cargar_historial_existente(set_id):
    ruta = os.path.join(DIR_PRECIOS_HISTORIAL, f"{set_id}.json")
    if not os.path.exists(ruta):
        return {}
    try:
        with open(ruta, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:  # noqa: BLE001 - archivo corrupto o de un formato viejo, se reconstruye
        return {}


def clave_de_variante(nombre_variante, nombre_producto):
    """Nombre con el que una variante va en el desglose del historial: el de TCGplayer
    ("Holofoil", "1st Edition"...) y, si la carta tiene varios productos (por eso viene
    "nombreProducto"), lo que va entre paréntesis en el nombre del producto, para no mezclar
    "Charizard" con "Charizard (Shadowless)" o "Charizard (Black Dot Error)":
    "Unlimited Holofoil (Shadowless)", "Holofoil (Black Dot Error)". La app arma con esto el
    nombre que muestra (Holo, Shadowless, Shadowless 1st Edition...)."""
    agregados = re.findall(r"\([^()]*\)", nombre_producto or "")
    return " ".join([nombre_variante, *agregados])


def valor_de_variante(variante):
    """Lo que vale UNA variante, con el mismo criterio que la app (TcgUtils.valorTcgplayer): el
    precio de mercado (ventas reales) y, si no hubo ventas, lo más barato publicado. Nunca mid ni
    high, que son lo que piden los vendedores. Un 0 no es un precio real."""
    def real(v):
        return v if isinstance(v, (int, float)) and v > 0 else None
    market = real(variante.get("market"))
    if market is not None:
        return market
    publicados = [v for v in (real(variante.get("low")), real(variante.get("directLow"))) if v is not None]
    return min(publicados) if publicados else None


def agregar_al_desglose(desglose, variantes, nombre_producto):
    """Suma a [desglose] ({clave: valor}) cada variante de un producto de tcgcsv. Si dos productos
    dan la misma clave, queda el mayor valor."""
    for variante, datos in variantes.items():
        nombre = clave_de_variante(variante, nombre_producto)
        valor = valor_de_variante(datos or {})
        if valor is not None and (desglose.get(nombre) is None or valor > desglose[nombre]):
            desglose[nombre] = valor


# Desglose por variante de hoy de cada set procesado ({set_id: {numero: {clave: valor}}}), para
# combinarlo con las versiones aparte de cada carta (agregar_extras_a_variantes).
_desgloses_de_hoy = {}


def actualizar_historial_de_set(set_id, entradas, hoy):
    """Agrega, en precios_historial/<set_id>.json, un punto de precio de HOY por cada número de
    carta distinto de este set -- separado de precios/<set_id>.json a propósito (ver el comentario
    de DIR_PRECIOS_HISTORIAL más arriba). Si ya hay un punto de hoy (ej. el workflow se disparó más
    de una vez el mismo día) no se duplica: el historial guarda un punto por DÍA, no por corrida.
    Indexado por `numeroNormalizado`, igual que ya usa la app para cruzar precios/<set_id>.json
    contra el `localId` de TCGdex -- así el lado de la app no necesita ningún cruce nuevo.

    Cada punto lleva un solo "precio" (el representativo, ver precio_representativo). El precio de
    cada variante va aparte, en un archivo por carta (variantes_por_carta.actualizar_set), para
    que este archivo, que la app baja entero, no crezca.

    Cuando más de un producto de tcgcsv comparte el mismo numeroNormalizado dentro de este set
    (sets viejos con Unlimited/Shadowless/1ra Edición como productos separados, ver
    "nombreProducto" en procesar_set) se guarda el MAYOR precio representativo entre ellos; en el
    desglose cada producto va por separado (ver clave_de_variante)."""
    historial = cargar_historial_existente(set_id)

    precio_por_numero = {}
    for entrada in entradas:
        precio = precio_representativo(entrada.get("variantes", {}))
        if precio is None:
            continue
        numero = entrada["numeroNormalizado"]
        if precio_por_numero.get(numero) is None or precio > precio_por_numero[numero]:
            precio_por_numero[numero] = precio

    if not precio_por_numero:
        return  # ninguna carta de este set tiene precio hoy -- no tocamos su historial

    variantes_por_numero = {}
    for entrada in entradas:
        agregar_al_desglose(
            variantes_por_numero.setdefault(entrada["numeroNormalizado"], {}),
            entrada.get("variantes", {}),
            entrada.get("nombreProducto"),
        )
    # Las versiones aparte (variantes-extra.json) se suman al final del día, en
    # agregar_extras_a_variantes: acá solo se guarda lo del set para combinarlo con ellas.
    # Un set puede pasar por acá más de una vez en el día (cartas agregadas a mano): se combinan.
    for numero, desglose in variantes_por_numero.items():
        _desgloses_de_hoy.setdefault(set_id, {}).setdefault(numero, {}).update(desglose)
    variantes_por_carta.actualizar_set(RAIZ, set_id, variantes_por_numero, hoy)

    cambio = False
    for numero, precio in precio_por_numero.items():
        puntos = historial.setdefault(numero, [])
        if puntos and puntos[-1]["fecha"] == hoy:
            if puntos[-1].get("precio") != precio:
                puntos[-1]["precio"] = precio
                cambio = True
            continue
        puntos.append({"fecha": hoy, "precio": precio})
        if len(puntos) > MAX_PUNTOS_HISTORIAL:
            del puntos[: len(puntos) - MAX_PUNTOS_HISTORIAL]
        cambio = True

    if not cambio:
        return

    ruta = os.path.join(DIR_PRECIOS_HISTORIAL, f"{set_id}.json")
    os.makedirs(os.path.dirname(ruta), exist_ok=True)
    with open(ruta, "w", encoding="utf-8") as f:
        json.dump(historial, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


# Grupos adicionales cuyos productos se llaman igual que los del grupo principal (ej. "Base Set
# (Shadowless)": "Charizard", igual que en "Base Set"): se les agrega este sufijo al nombre para que
# la app sepa cuál es cuál (TcgManager.elegirCandidatoAmbiguo busca "shadowless" en el nombre).
SUFIJO_NOMBRE_POR_GRUPO = {1663: "Shadowless"}


def obtener_precios_grupo(gid, categoria=3):
    if gid not in _cache_precios_grupo:
        _cache_precios_grupo[gid] = pedir_json(f"{TCGCSV_BASE}/tcgplayer/{categoria}/{gid}/prices").get("results", [])
    return _cache_precios_grupo[gid]


def obtener_productos_grupo(gid, categoria=3):
    if gid not in _cache_productos_grupo:
        _cache_productos_grupo[gid] = pedir_json(f"{TCGCSV_BASE}/tcgplayer/{categoria}/{gid}/products").get("results", [])
    return _cache_productos_grupo[gid]


def procesar_set(tcgdex_id, group_id, grupos_adicionales=None, categoria=3):
    """`grupos_adicionales`: IDs de grupo de tcgcsv EXTRA para fusionar en el mismo archivo de
    salida, ademas de `group_id` -- caso real: TCGplayer separa "Generations" (g1, groupId 1728)
    de su subset "Generations: Radiant Collection" (groupId 1729) en dos grupos DISTINTOS, pero
    TCGdex trata todo como un solo set g1 (localIds "RC1".."RC32" para el subset) -- sin esto,
    esas 32 cartas nunca tienen precio porque su groupId real jamas se consulta."""
    grupos = [group_id] + list(grupos_adicionales or [])
    productos = []
    precios = []
    for gid in grupos:
        productos_grupo = obtener_productos_grupo(gid, categoria)
        sufijo = SUFIJO_NOMBRE_POR_GRUPO.get(gid)
        if sufijo:
            for prod in productos_grupo:
                if not str(prod.get("name", "")).endswith(f"({sufijo})"):
                    prod["name"] = f"{prod.get('name')} ({sufijo})"
        productos.extend(productos_grupo)
        precios.extend(obtener_precios_grupo(gid, categoria))

    precios_por_producto = {}
    for p in precios:
        precios_por_producto.setdefault(p["productId"], []).append(p)

    numero_por_producto = {}
    nombre_por_producto = {prod["productId"]: prod.get("name") for prod in productos}
    for prod in productos:
        numero = None
        for campo in prod.get("extendedData", []) or []:
            if campo.get("name") == "Number":
                numero = campo.get("value")
                break
        if numero:
            numero_por_producto[prod["productId"]] = numero

    # Respaldo: si NINGÚN producto de este set trae número de carta (ej. "My First Battle" — ver
    # cruzar_por_nombre), tcgcsv simplemente no numera esta colección. En vez de descartar el set
    # entero, cruzamos por nombre contra TCGdex. Se activa solo cuando el camino normal no
    # encontró NINGÚN número en absoluto — nunca para un set que numera bien pero le falta en 1 o
    # 2 productos sueltos (esos siguen descartándose como "no es una carta individual", como
    # siempre) — para no arriesgar falsos positivos en los ~200 sets que ya funcionan bien.
    # (Solo en inglés: cruzar_por_nombre compara contra los nombres en inglés de TCGdex.)
    if productos and not numero_por_producto and categoria == 3:
        numero_por_producto = cruzar_por_nombre(productos, tcgdex_id)

    # Cuántos productos comparten el mismo número normalizado dentro de este set — en sets viejos
    # (Base Set, Jungle, Fossil, etc.) una misma carta puede tener varios PRODUCTOS separados en
    # TCGplayer (ej. Unlimited / Shadowless / 1st Edition de un mismo Charizard), cada uno con su
    # propio productId, en vez de ser sub-precios de un solo producto. Ver "precios-tcgplayer.md"
    # -> sección de variantes viejas para el detalle completo de por qué hace falta esto.
    conteo_por_numero = {}
    for product_id, numero in numero_por_producto.items():
        clave = normalizar_numero(numero)
        conteo_por_numero[clave] = conteo_por_numero.get(clave, 0) + 1

    entradas = []
    for product_id, filas_precio in precios_por_producto.items():
        numero = numero_por_producto.get(product_id)
        if not numero:
            continue  # No es una carta individual (ej. un booster box, un bundle) — no aplica
        variantes = {}
        for fila in filas_precio:
            variante = fila.get("subTypeName") or "Normal"
            variantes[variante] = {
                "low": fila.get("lowPrice"),
                "mid": fila.get("midPrice"),
                "high": fila.get("highPrice"),
                "market": fila.get("marketPrice"),
                "directLow": fila.get("directLowPrice"),
            }
        entrada = {
            "productId": product_id,
            "numero": numero,
            "numeroNormalizado": normalizar_numero(numero),
            "variantes": variantes,
        }
        # Solo se manda el nombre real del producto de tcgcsv cuando hace falta para desambiguar
        # (más de un producto comparte este número) — para los ~200 sets normales sin este
        # problema, no se repite ningún dato que la app ya tenga por TCGdex.
        if conteo_por_numero.get(normalizar_numero(numero), 0) > 1:
            entrada["nombreProducto"] = nombre_por_producto.get(product_id)
        entradas.append(entrada)

    salida = {
        "tcgdexSetId": tcgdex_id,
        "tcgplayerGroupId": group_id,
        "actualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cartas": entradas,
    }
    if grupos_adicionales:
        salida["tcgplayerGruposAdicionales"] = list(grupos_adicionales)
    return salida


def procesar_set_catalogo_completo(set_id, group_id, nombre_set):
    """Para sets que NO existen en TCGdex (ej. Pikachu World Collection Promos): a diferencia de
    procesar_set, que solo agrega precios sobre cartas que la app ya conoce por TCGdex, acá no hay
    ningún catálogo previo — armamos la carta completa (nombre, número, imagen, rareza, tipo, y
    cualquier otro atributo que traiga tcgcsv) directamente desde tcgcsv, además del precio. La
    app necesita tratar estos archivos distinto de los demás (ver "esCatalogoCompleto" en el
    JSON): no hay que cruzarlos con TCGdex, hay que mostrarlos como su propio set independiente.
    """
    productos = obtener_productos_grupo(group_id)
    precios = obtener_precios_grupo(group_id)

    precios_por_producto = {}
    for p in precios:
        precios_por_producto.setdefault(p["productId"], []).append(p)

    entradas = []
    for prod in productos:
        atributos = {}
        numero = None
        for campo in prod.get("extendedData", []) or []:
            nombre_campo = campo.get("name")
            valor_campo = campo.get("value")
            if nombre_campo == "Number":
                numero = valor_campo
            elif valor_campo:
                atributos[nombre_campo] = valor_campo
        if not numero:
            continue  # No es una carta individual (ej. una caja, un bundle) — no aplica

        variantes = {}
        for fila in precios_por_producto.get(prod["productId"], []):
            variante = fila.get("subTypeName") or "Normal"
            variantes[variante] = {
                "low": fila.get("lowPrice"),
                "mid": fila.get("midPrice"),
                "high": fila.get("highPrice"),
                "market": fila.get("marketPrice"),
                "directLow": fila.get("directLowPrice"),
            }

        entradas.append({
            "productId": prod["productId"],
            "nombre": prod.get("name"),
            "numero": numero,
            "numeroNormalizado": normalizar_numero(numero),
            # tcgcsv solo da esta miniatura (200px de ancho) — si hace falta una imagen más
            # grande para el detalle de la carta, queda pendiente investigar si TCGplayer expone
            # otro tamaño en una URL parecida.
            "imagen": prod.get("imageUrl"),
            "rareza": atributos.pop("Rarity", None),
            "tipo": atributos.pop("Card Type", None),
            "atributos": atributos,  # el resto (HP, ataques, debilidad, etc.), tal cual lo da tcgcsv
            "variantes": variantes,
        })

    entradas.sort(key=lambda c: c["numeroNormalizado"])

    return {
        "tcgdexSetId": set_id,
        "esCatalogoCompleto": True,
        "nombre": nombre_set,
        "tcgplayerGroupId": group_id,
        "actualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cartas": entradas,
    }


# --- Prize Pack: versiones con sello Play! Pokémon de cartas de otros sets ---

# Grupo "Prize Pack Series Cards" de TCGplayer: todas las cartas de los Prize Pack (Series 1 en
# adelante), cada una con el número de la carta ORIGINAL ("128/163") -- no es un set propio, son
# reimpresiones con sello de cartas de muchos sets. Está en "ignorar_group_ids" de mapeo-sets.json
# para que el emparejamiento de sets no lo tome por un set.
GRUPO_PRIZE_PACK = 22880


def ruta_relativa_set_japones(set_id, ids_en_raiz):
    """Dónde va el archivo de un set japonés dentro de precios/ (y de precios_historial/), sin la
    extensión. Los ids de TCGdex en japonés van en mayúsculas ("SV2a", "SM10") y la app pide
    precios/<id>.json tal cual, así que el archivo va en la raíz con ese nombre. Pero ocho de
    ellos solo se distinguen de un set en inglés por las mayúsculas ("SM10" y "sm10", "SV10" y
    "sv10"): dos archivos así no pueden convivir en una carpeta de Windows o macOS, así que esos
    van en precios/ja/, donde la app los busca cuando no encuentra el de la raíz."""
    if set_id.lower() in ids_en_raiz:
        return f"{DIR_JAPONESES}/{set_id}"
    return set_id


def procesar_sets_japoneses(japoneses, ids_en_raiz, hoy):
    """Precios de los sets en japonés (mapeo-sets.json -> "japoneses": {"<tcgdexSetId>": groupId},
    con el grupo de la categoría "Pokemon Japan" de TCGplayer). TCGplayer los numera igual que
    TCGdex ("001/165"), así que se arman con el mismo procesar_set que los sets en inglés. Las
    versiones con patrón de un mismo número (Poke Ball, Master Ball) son productos aparte y
    quedan con su nombreProducto. Devuelve el resumen de cada set escrito."""
    resumen = []
    ids_en_raiz = {i.lower() for i in ids_en_raiz}
    for set_id, group_id in sorted(japoneses.items()):
        try:
            salida = procesar_set(set_id, group_id, categoria=CATEGORIA_POKEMON_JAPON)
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR en {set_id} (group {group_id}): {e}")
            continue
        relativa = ruta_relativa_set_japones(set_id, ids_en_raiz)
        ruta = os.path.join(DIR_PRECIOS, f"{relativa}.json")
        os.makedirs(os.path.dirname(ruta), exist_ok=True)
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
            f.write("\n")
        actualizar_historial_de_set(relativa, salida["cartas"], hoy)
        resumen.append({"tcgdexSetId": set_id, "tcgplayerGroupId": group_id, "cartas": len(salida["cartas"])})
    return resumen


def nombre_base_prize_pack(nombre):
    """'Professor's Research [Professor Rowan] - 147/172' -> "Professor's Research";
    'Basic Grass Energy - MEE 001 (Cosmos Holo)' -> 'Grass Energy'; 'Morpeko - 072-167' ->
    'Morpeko'."""
    base = _RE_PAREN_CORCHETES.sub("", nombre or "")
    base = _RE_SUFIJO_NUMERO.sub("", base).strip()
    return _RE_BASIC.sub("", base)


def procesar_prize_pack(sets_tcgdex):
    """Arma precios/prize_pack.json: cada producto del grupo Prize Pack emparejado con su carta de
    TCGdex ("cardId"), para que la app la muestre como una versión más de esa carta. La carta se
    busca por número dentro de los sets cuyo total oficial coincide con el del número ("/163"), y
    se confirma por nombre; los números sin total son de promos (SWSH*, SVP, MEP) o de las
    energías básicas (sve, mee). Si el número no coincide (TCGdex numera distinto algunas cartas,
    ej. Shining Fates), se acepta la única carta del set con ese nombre. Lo que no se empareja con
    una sola carta se descarta (cartas sin número como las energías de las Series 1-3, sobres,
    code cards).

    Si TCGdex no responde para un set candidato, el producto conserva la carta con la que estaba
    emparejado en el prize_pack.json anterior: sin esto, una falla puntual de TCGdex borraba ese
    día todas las Prize Pack del set (el 2026-12-08 se perdieron las de sv02, sv10 y sv10.5b, y la
    app las guardó así por 24 horas)."""
    anteriores = {}
    try:
        with open(os.path.join(DIR_PRECIOS, "prize_pack.json"), encoding="utf-8") as f:
            anteriores = {e["productId"]: e["cardId"] for e in json.load(f).get("cartas", []) if e.get("cardId")}
    except (OSError, ValueError, KeyError):
        pass
    sets_fallidos = set()
    productos = pedir_json(f"{TCGCSV_BASE}/tcgplayer/3/{GRUPO_PRIZE_PACK}/products").get("results", [])
    precios = pedir_json(f"{TCGCSV_BASE}/tcgplayer/3/{GRUPO_PRIZE_PACK}/prices").get("results", [])
    filas_por_producto = {}
    for fila in precios:
        filas_por_producto.setdefault(fila["productId"], []).append(fila)

    sets_por_oficial = {}
    for s in sets_tcgdex:
        oficial = (s.get("cardCount") or {}).get("official")
        if oficial:
            sets_por_oficial.setdefault(int(oficial), []).append(s["id"])

    cartas_por_set = {}

    def cartas_de(set_id):
        if set_id not in cartas_por_set:
            cartas_por_set[set_id] = obtener_cartas_tcgdex_de_set(set_id, sets_fallidos)
        return cartas_por_set[set_id]

    entradas = []
    sin_match = []
    conservadas = 0
    for prod in productos:
        numero = next((c.get("value") for c in prod.get("extendedData", []) or [] if c.get("name") == "Number"), None)
        if not numero:
            continue  # sobres, code cards y las energías sin número de las Series 1-3
        nombre = nombre_base_prize_pack(prod.get("name"))
        if "/" in numero:
            total = numero.split("/")[1].strip()
            sets_candidatos = sets_por_oficial.get(int(total), []) if total.isdigit() else []
        elif _RE_INICIA_LETRA.match(numero):
            sets_candidatos = ["swshp"]
        elif "MEE" in (prod.get("name") or ""):
            sets_candidatos = ["mee"]
        elif nombre.endswith(" Energy"):
            sets_candidatos = ["sve"]
        else:
            sets_candidatos = ["svp", "mep"]

        # Primero por número + nombre en todos los sets candidatos; solo si ninguno coincide, por
        # nombre solo (ej. dos sets con 198 cartas oficiales y el mismo Pokémon en los dos).
        clave_nombre = normalizar_nombre_producto(nombre)
        encontradas = []
        solo_por_nombre = []
        for set_id in sets_candidatos:
            cartas = cartas_de(set_id)
            mismo_nombre = [c for c in cartas if normalizar_nombre_producto(c.get("name")) == clave_nombre]
            encontradas.extend(c for c in mismo_nombre if normalizar_numero(c.get("localId")) == normalizar_numero(numero))
            if len(mismo_nombre) == 1 and "/" in numero:
                solo_por_nombre.extend(mismo_nombre)
        if not encontradas:
            encontradas = solo_por_nombre
        if len(encontradas) != 1:
            card_id_anterior = anteriores.get(prod["productId"])
            if card_id_anterior and any(s in sets_fallidos for s in sets_candidatos):
                encontradas = [{"id": card_id_anterior}]
                conservadas += 1
            else:
                sin_match.append(prod.get("name"))
                continue

        variantes = {}
        for fila in filas_por_producto.get(prod["productId"], []):
            variantes[fila.get("subTypeName") or "Normal"] = {
                "low": fila.get("lowPrice"),
                "mid": fila.get("midPrice"),
                "high": fila.get("highPrice"),
                "market": fila.get("marketPrice"),
                "directLow": fila.get("directLowPrice"),
            }
        entradas.append({
            "productId": prod["productId"],
            "cardId": encontradas[0]["id"],
            "numero": numero,
            "numeroNormalizado": normalizar_numero(numero),
            "nombreProducto": prod.get("name"),
            "variantes": variantes,
        })

    if sets_fallidos:
        print(f"  Prize Pack: TCGdex no respondió para {', '.join(sorted(sets_fallidos))}; "
              f"{conservadas} producto(s) conservan la carta del archivo anterior.")
    if sin_match:
        print(f"  Prize Pack: {len(sin_match)} producto(s) sin carta de TCGdex: "
              f"{', '.join(str(n) for n in sin_match[:10])}{' ...' if len(sin_match) > 10 else ''}")
    entradas.sort(key=lambda e: e["cardId"])
    return {
        "tcgdexSetId": "prize_pack",
        "tcgplayerGroupId": GRUPO_PRIZE_PACK,
        "actualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cartas": entradas,
    }


# --- Otras versiones de cada carta (sellos, Cosmos, Jumbo, WC Deck, Battle Academy...) ---

# Versiones de cada carta de TCGdex que TCGdex no modela, relevadas en TCG Collector (con su
# permiso) junto con el producto de TCGplayer de cada una: "<cardId>": [{"nombre": "Holo (Cosmos)",
# "productId", "groupId", "impresion": "Holofoil"}]. Se arma a mano (no cambia todos los días).
ARCHIVO_VARIANTES_EXTRA = os.path.join(RAIZ, "variantes-extra.json")
ARCHIVO_ORDEN_VERSIONES = os.path.join(RAIZ, "orden-versiones.json")


def versiones_extra_por_carta(raiz):
    """Versiones aparte de variantes-extra.json que van en el gráfico por variante de su carta:
    {(set_id, numeroNormalizado): [(productId, nombre, impresion)]}. Quedan afuera las que no
    tienen producto de TCGplayer, las de sets sin historial y las cuyo producto ya es de esa misma
    carta en precios/<set>.json (esas ya tienen su línea). El nombre es el que muestra la app
    ("Holo (Play! Pokémon – Pokémon Day 2026)"), y la app lo deja igual en la leyenda."""
    with open(os.path.join(raiz, "variantes-extra.json"), "r", encoding="utf-8") as f:
        por_carta = json.load(f)
    propios_por_set = {}
    resultado = {}
    for card_id, versiones in sorted(por_carta.items()):
        set_id, _, local_id = card_id.rpartition("-")
        if set_id not in propios_por_set:
            propios = None
            ruta = os.path.join(raiz, "precios", f"{set_id}.json")
            if os.path.exists(os.path.join(raiz, "precios_historial", f"{set_id}.json")) and os.path.exists(ruta):
                propios = {}
                with open(ruta, "r", encoding="utf-8") as f:
                    for carta in json.load(f).get("cartas", []):
                        propios.setdefault(carta.get("numeroNormalizado"), set()).add(carta.get("productId"))
            propios_por_set[set_id] = propios
        propios = propios_por_set[set_id]
        if propios is None:
            continue
        numero = normalizar_numero(local_id)
        for v in versiones:
            product_id = v.get("productId")
            if product_id and v.get("nombre") and product_id not in propios.get(numero, ()):
                resultado.setdefault((set_id, numero), []).append((product_id, v["nombre"], v.get("impresion")))
    return resultado


def valor_de_version_extra(variantes, impresion):
    """Lo que vale una versión aparte, como en la app (TcgCsvPricing.variantesExtra): la variante
    de su impresión o, si no viene, la primera."""
    datos = variantes.get(impresion) if impresion in variantes else next(iter(variantes.values()), None)
    return valor_de_variante(datos or {})


def agregar_extras_al_desglose(desglose, extras, precios):
    """Suma a [desglose] de una carta sus versiones aparte ([(productId, nombre, impresion)]) con
    [precios] ({productId: {subTypeName: {...}}}). Nunca pisa una variante propia del set."""
    propias = set(desglose)
    for product_id, nombre, impresion in extras:
        valor = valor_de_version_extra(precios.get(product_id) or {}, impresion)
        if valor is not None and nombre not in propias and (desglose.get(nombre) is None or valor > desglose[nombre]):
            desglose[nombre] = valor


def agregar_extras_a_variantes(salida_extra, hoy):
    """Punto de hoy de las versiones aparte en el gráfico por variante de cada carta, junto con
    las variantes del set (si el set se procesó hoy): así una carta con una sola variante propia
    y una versión aparte también tiene su archivo."""
    precios = {e["productId"]: e.get("variantes") or {} for e in salida_extra["cartas"] if e.get("productId")}
    por_set = {}
    for (set_id, numero), extras in versiones_extra_por_carta(RAIZ).items():
        desglose = dict(_desgloses_de_hoy.get(set_id, {}).get(numero, {}))
        agregar_extras_al_desglose(desglose, extras, precios)
        if desglose:
            por_set.setdefault(set_id, {})[numero] = desglose
    return sum(variantes_por_carta.actualizar_set(RAIZ, s, d, hoy) for s, d in sorted(por_set.items()))


def procesar_variantes_extra():
    """Arma precios/variantes_extra.json: cada versión de variantes-extra.json con su precio de hoy
    (los precios de tcgcsv vienen por grupo, así que se pide cada grupo una sola vez). Las versiones
    sin producto de TCGplayer van igual, sin precio: la versión existe aunque no se venda ahí."""
    with open(ARCHIVO_VARIANTES_EXTRA, "r", encoding="utf-8") as f:
        por_carta = json.load(f)

    grupos = {v["groupId"] for versiones in por_carta.values() for v in versiones if v.get("groupId")}
    filas_por_producto = {}
    for gid in sorted(grupos):
        for fila in obtener_precios_grupo(gid):
            filas_por_producto.setdefault(fila["productId"], []).append(fila)

    entradas = []
    for card_id, versiones in sorted(por_carta.items()):
        for v in versiones:
            variantes = {}
            for fila in filas_por_producto.get(v.get("productId"), []):
                variantes[fila.get("subTypeName") or "Normal"] = {
                    "low": fila.get("lowPrice"),
                    "mid": fila.get("midPrice"),
                    "high": fila.get("highPrice"),
                    "market": fila.get("marketPrice"),
                    "directLow": fila.get("directLowPrice"),
                }
            entrada = {
                "productId": v.get("productId") or 0,
                "cardId": card_id,
                "numero": "",
                "numeroNormalizado": "",
                "nombreVariante": v["nombre"],
                "impresion": v.get("impresion"),
                "variantes": variantes,
            }
            # Nombres de TCGdex o viejos que son esta misma versión: la app no los muestra aparte.
            if v.get("reemplaza"):
                entrada["reemplaza"] = v["reemplaza"]
            entradas.append(entrada)
    # Orden de las versiones de cada carta en TCG Collector (solo las que no siguen el de la app).
    orden = {}
    if os.path.exists(ARCHIVO_ORDEN_VERSIONES):
        with open(ARCHIVO_ORDEN_VERSIONES, "r", encoding="utf-8") as f:
            orden = json.load(f)
    return {
        "tcgdexSetId": "variantes_extra",
        "actualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "cartas": entradas,
        "ordenVersiones": orden,
    }


def aplicar_cartas_manuales(cartas_manual, hoy):
    """Precios de cartas sueltas emparejadas a mano con su producto de TCGplayer (mapeo-sets.json
    -> "cartas_manual": {"<tcgdexCardId>": {"groupId", "productId", "producto"}}). Cubre las cartas
    que el cruce por set + número no alcanza: Trainer Kits (las dos mitades de un kit comparten
    grupo Y numeración en TCGplayer), colecciones que TCGplayer numera con el número de la carta
    original (30th-c, cel25cc), y variantes con sufijo ("55a", "XY150a") que viven en otro grupo.

    Se corre DESPUÉS de procesar_set: para cada carta, borra de precios/<setId>.json cualquier
    entrada con su mismo numeroNormalizado (puede ser la de la otra mitad del kit) y agrega la del
    producto indicado, con `numeroNormalizado` sacado del localId de TCGdex -- así la app la cruza
    igual que al resto, sin ningún cambio de su lado. Si el set no tiene archivo (no está en el
    mapeo de sets), se crea. Una carta cuyo producto hoy no tiene precio se saltea, pero queda en
    el mapeo para cuando TCGplayer sí lo tenga. Devuelve la cantidad de cartas escritas."""
    if not cartas_manual:
        return 0

    precios_por_grupo = {}
    for info in cartas_manual.values():
        gid = info["groupId"]
        if gid not in precios_por_grupo:
            precios_por_grupo[gid] = obtener_precios_grupo(gid)

    filas_por_producto = {}
    for filas in precios_por_grupo.values():
        for fila in filas:
            filas_por_producto.setdefault(fila["productId"], []).append(fila)

    # "tk-xy-latio-13" -> set "tk-xy-latio", localId "13" (los IDs de carta de TCGdex son siempre
    # "<setId>-<localId>", y el localId nunca lleva guion).
    por_set = {}
    for card_id, info in cartas_manual.items():
        set_id, local_id = card_id.rsplit("-", 1)
        por_set.setdefault(set_id, []).append((local_id, info))

    escritas = 0
    for set_id, cartas in sorted(por_set.items()):
        nuevas = []
        for local_id, info in cartas:
            variantes = {}
            for fila in filas_por_producto.get(info["productId"], []):
                variantes[fila.get("subTypeName") or "Normal"] = {
                    "low": fila.get("lowPrice"),
                    "mid": fila.get("midPrice"),
                    "high": fila.get("highPrice"),
                    "market": fila.get("marketPrice"),
                    "directLow": fila.get("directLowPrice"),
                }
            if precio_representativo(variantes) is None:
                continue
            nuevas.append({
                "productId": info["productId"],
                "numero": local_id,
                "numeroNormalizado": normalizar_numero(local_id),
                "nombreProducto": info.get("producto"),
                "manual": True,
                "variantes": variantes,
            })
        if not nuevas:
            continue

        ruta = os.path.join(DIR_PRECIOS, f"{set_id}.json")
        salida = None
        if os.path.exists(ruta):
            try:
                with open(ruta, "r", encoding="utf-8") as f:
                    salida = json.load(f)
            except Exception:  # noqa: BLE001 - archivo corrupto, se rearma solo con las manuales
                salida = None
        if salida is None:
            salida = {"tcgdexSetId": set_id, "tcgplayerGroupId": cartas[0][1]["groupId"], "cartas": []}

        numeros = {e["numeroNormalizado"] for e in nuevas}
        salida["cartas"] = [e for e in salida.get("cartas", []) if e.get("numeroNormalizado") not in numeros]
        salida["cartas"].extend(nuevas)
        salida["actualizado"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
            f.write("\n")
        actualizar_historial_de_set(set_id, nuevas, hoy)
        escritas += len(nuevas)
    return escritas


# Sets de promos que siguen sumando cartas (TcgSetsEnCrecimiento.kt en la app, SETS_EN_CRECIMIENTO):
# la app agrega las cartas que TCGplayer ya lista y TCGdex todavía no. Se publican los productos
# de su grupo de TCGplayer tal como los da tcgcsv ({"results": [...]}, solo los campos que usa la
# app) en precios/productos/<groupId>.json, porque la versión web de la app no puede pedírselos
# a tcgcsv.com (el navegador lo bloquea: tcgcsv no permite CORS).
SETS_EN_CRECIMIENTO = ["mep"]
DIR_PRODUCTOS = os.path.join(DIR_PRECIOS, "productos")


def publicar_productos_sets_en_crecimiento(mapeo):
    os.makedirs(DIR_PRODUCTOS, exist_ok=True)
    for set_id in SETS_EN_CRECIMIENTO:
        group_id = (mapeo.get(set_id) or {}).get("groupId")
        if group_id is None:
            print(f"  {set_id}: sin grupo de TCGplayer, no se publican productos.")
            continue
        try:
            productos = obtener_productos_grupo(group_id)
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR bajando productos de {set_id} (group {group_id}): {e}")
            continue
        campos = ("productId", "name", "imageUrl", "extendedData")
        salida = {"results": [{c: p.get(c) for c in campos if p.get(c) is not None} for p in productos]}
        with open(os.path.join(DIR_PRODUCTOS, f"{group_id}.json"), "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        print(f"  {set_id}: {len(productos)} productos (group {group_id}).")


def main():
    os.makedirs(DIR_PRECIOS, exist_ok=True)
    hoy = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    print("Buscando categoría Pokémon en tcgcsv.com...")
    category_id = obtener_categoria_pokemon()

    print("Descargando grupos (sets) de tcgcsv.com...")
    grupos = obtener_grupos_tcgcsv(category_id)
    print(f"  {len(grupos)} grupos encontrados.")

    print("Descargando sets de TCGdex...")
    sets_tcgdex = obtener_sets_tcgdex()
    print(f"  {len(sets_tcgdex)} sets encontrados.")

    print("Emparejando sets...")
    mapeo, tcgdex_sin_emparejar, grupos_sin_emparejar, catalogo_tcgcsv, grupos_adicionales = construir_mapeo(
        grupos, sets_tcgdex
    )
    print(f"  {len(mapeo)} sets emparejados, {len(tcgdex_sin_emparejar)} sets de TCGdex sin "
          f"emparejar, {len(grupos_sin_emparejar)} grupos de tcgcsv sin emparejar.")

    nombres_grupo_por_id = {g["groupId"]: g["name"] for g in grupos}
    nombres_tcgdex_por_id = {s["id"]: s["name"] for s in sets_tcgdex}

    resumen_sets = []
    total_cartas_con_precio = 0
    print(f"Descargando precios de {len(mapeo)} sets emparejados...")
    for i, (tcgdex_id, info) in enumerate(sorted(mapeo.items()), start=1):
        group_id = info["groupId"]
        extra = grupos_adicionales.get(tcgdex_id, [])
        try:
            salida = procesar_set(tcgdex_id, group_id, extra)
        except Exception as e:  # noqa: BLE001
            print(f"  [{i}/{len(mapeo)}] ERROR en {tcgdex_id} (group {group_id}): {e}")
            continue
        with open(os.path.join(DIR_PRECIOS, f"{tcgdex_id}.json"), "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
            f.write("\n")
        actualizar_historial_de_set(tcgdex_id, salida["cartas"], hoy)
        total_cartas_con_precio += len(salida["cartas"])
        resumen_sets.append({
            "tcgdexSetId": tcgdex_id,
            "tcgdexNombre": nombres_tcgdex_por_id.get(tcgdex_id),
            "tcgplayerGroupId": group_id,
            "tcgplayerNombre": nombres_grupo_por_id.get(group_id),
            "cartas": len(salida["cartas"]),
            "puntajeEmparejamiento": info.get("puntaje"),
        })
        if i % 20 == 0:
            print(f"  [{i}/{len(mapeo)}] procesados...")

    # Lista corta de sets emparejados con poca confianza (puntaje bajo, o 0 cartas encontradas a
    # pesar de estar "emparejado") — para no tener que releer los ~200 sets enteros en cada
    # revisión. Los emparejamientos manuales (mapeo-sets.json -> "manual") no entran acá: ya
    # fueron confirmados a mano, así que no hace falta volver a dudar de ellos cada corrida.
    UMBRAL_CONFIANZA = 0.75
    baja_confianza = [
        s for s in resumen_sets
        if not (mapeo.get(s["tcgdexSetId"]) or {}).get("manual")
        and (
            (s["puntajeEmparejamiento"] is not None and s["puntajeEmparejamiento"] < UMBRAL_CONFIANZA)
            or s["cartas"] == 0
        )
    ]

    # Sets que no existen en TCGdex y se arman enteros (catálogo + precio) directamente desde
    # tcgcsv — ver procesar_set_catalogo_completo y mapeo-sets.json -> "catalogo_tcgcsv".
    catalogos_completos = []
    if catalogo_tcgcsv:
        print(f"Armando {len(catalogo_tcgcsv)} set(s) sin TCGdex desde tcgcsv...")
    for set_id, group_id in sorted(catalogo_tcgcsv.items()):
        nombre_set = nombres_grupo_por_id.get(group_id, set_id)
        try:
            salida = procesar_set_catalogo_completo(set_id, group_id, nombre_set)
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR en {set_id} (group {group_id}): {e}")
            continue
        with open(os.path.join(DIR_PRECIOS, f"{set_id}.json"), "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
            f.write("\n")
        actualizar_historial_de_set(set_id, salida["cartas"], hoy)
        total_cartas_con_precio += len(salida["cartas"])
        catalogos_completos.append({
            "tcgdexSetId": set_id,
            "nombre": nombre_set,
            "tcgplayerGroupId": group_id,
            "cartas": len(salida["cartas"]),
        })

    # Sets en japonés (mapeo-sets.json -> "japoneses") — ver procesar_sets_japoneses.
    japoneses = cargar_mapeo_existente().get("japoneses", {})
    sets_japoneses = []
    if japoneses:
        print(f"Descargando precios de {len(japoneses)} sets japoneses...")
        # (Las cartas emparejadas a mano también crean archivos en la raíz: "xya" solo existe por ellas.)
        sets_manuales = {card_id.rsplit("-", 1)[0] for card_id in cargar_mapeo_existente().get("cartas_manual", {})}
        sets_japoneses = procesar_sets_japoneses(japoneses, set(mapeo) | set(catalogo_tcgcsv) | sets_manuales, hoy)
        total_cartas_con_precio += sum(s["cartas"] for s in sets_japoneses)
        print(f"  {len(sets_japoneses)} sets escritos.")

    # Cartas sueltas emparejadas a mano (mapeo-sets.json -> "cartas_manual") — ver
    # aplicar_cartas_manuales. Va al final para pisar lo que procesar_set haya escrito.
    cartas_manual = cargar_mapeo_existente().get("cartas_manual", {})
    cartas_manuales_escritas = 0
    if cartas_manual:
        print(f"Aplicando {len(cartas_manual)} carta(s) emparejadas a mano...")
        try:
            cartas_manuales_escritas = aplicar_cartas_manuales(cartas_manual, hoy)
        except Exception as e:  # noqa: BLE001
            print(f"  ERROR aplicando cartas manuales: {e}")
        print(f"  {cartas_manuales_escritas} con precio hoy.")

    print("Publicando los productos de los sets en crecimiento...")
    publicar_productos_sets_en_crecimiento(mapeo)

    print("Armando las versiones Prize Pack...")
    cartas_prize_pack = 0
    try:
        salida = procesar_prize_pack(sets_tcgdex)
        with open(os.path.join(DIR_PRECIOS, "prize_pack.json"), "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, indent=2)
            f.write("\n")
        cartas_prize_pack = len(salida["cartas"])
        print(f"  {cartas_prize_pack} cartas emparejadas.")
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR armando Prize Pack: {e}")

    print("Armando las otras versiones de cada carta...")
    try:
        salida = procesar_variantes_extra()
        with open(os.path.join(DIR_PRECIOS, "variantes_extra.json"), "w", encoding="utf-8") as f:
            json.dump(salida, f, ensure_ascii=False, separators=(",", ":"))
            f.write("\n")
        print(f"  {len(salida['cartas'])} versiones.")
        print(f"  {agregar_extras_a_variantes(salida, hoy)} archivos de precio por variante con versiones aparte.")
    except Exception as e:  # noqa: BLE001
        print(f"  ERROR armando las otras versiones: {e}")

    indice = {
        "actualizado": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "setsCubiertos": len(resumen_sets),
        "cartasConPrecio": total_cartas_con_precio,
        "sets": resumen_sets,
        "bajaConfianza": baja_confianza,
        "tcgdexSinEmparejar": [
            {"id": tid, "nombre": nombres_tcgdex_por_id.get(tid)} for tid in tcgdex_sin_emparejar
        ],
        "tcgcsvSinEmparejar": [
            {"groupId": gid, "nombre": nombres_grupo_por_id.get(gid)} for gid in grupos_sin_emparejar
        ],
        # Sets sin TCGdex, armados enteros desde tcgcsv (ver "esCatalogoCompleto" en su propio
        # precios/<id>.json) — la app los tiene que tratar distinto: no hay set de TCGdex al que
        # pegarles precios, HAY que mostrar la carta entera (nombre, imagen, etc.) desde ese JSON.
        "catalogosCompletosTcgcsv": catalogos_completos,
        # Sets en japonés, con precios de la categoría "Pokemon Japan" de TCGplayer.
        "setsJaponeses": sets_japoneses,
        "cartasManuales": cartas_manuales_escritas,
        # Versiones Prize Pack emparejadas con su carta de TCGdex (precios/prize_pack.json).
        "cartasPrizePack": cartas_prize_pack,
    }
    with open(os.path.join(DIR_PRECIOS, "index.json"), "w", encoding="utf-8") as f:
        json.dump(indice, f, ensure_ascii=False, indent=2)
        f.write("\n")

    print(f"Listo. {len(resumen_sets)} sets con precios, {total_cartas_con_precio} cartas en total.")
    print(f"  {len(baja_confianza)} emparejamientos de baja confianza (ver precios/index.json -> bajaConfianza).")
    print(f"Revisar precios/index.json -> tcgdexSinEmparejar / tcgcsvSinEmparejar para casos a mano.")


if __name__ == "__main__":
    sys.exit(main())
