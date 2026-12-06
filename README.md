# deckndex-data

Datos que usa Deck & Dex, actualizados todos los días por GitHub Actions:

- `precios/` — precios de TCGplayer por set (fuente: tcgcsv.com). `scripts/actualizar_precios.py`.
- `precios_historial/` — un punto de precio por día y carta, por set.
- `meta/` — meta del formato Standard (Limitless) y de torneos presenciales. `scripts/actualizar_meta.py`, `scripts/actualizar_regionales.py`.
- `mapeo-sets.json`, `variantes-extra.json` — correspondencias editadas a mano que usa el script de precios.

Las imágenes siguen en [PokemonTCG-images](https://github.com/RodrigoGFM/PokemonTCG-images).
La app llega acá por las reglas de `datos` de https://deckndex.web.app/config.json.
