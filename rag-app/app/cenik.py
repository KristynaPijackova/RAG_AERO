"""
Ceník modelů pro odhad nákladů ve statistikách (stránka /statistiky, úprava jen pro Admin).

Platná cena = výchozí hodnoty (config.DEFAULT_PRICES) < proměnná RAG_PRICES < ceník uložený adminem v aplikaci.
Uložený ceník je JSON v Blob Storage (kontejner RAG_SETTINGS_CONTAINER, výchozí = kontejner evaluace, soubor
nastaveni/cenik.json): {"prices": {model: [vstup, výstup]}, "usd_czk": 23.0, "updated": ISO, "updated_by": jméno}.
Bez Blob Storage (lokální vývoj) se drží jen v paměti procesu.

Cena se nepočítá při ukládání odpovědi, ale až při zobrazení statistik z uložených tokenů podle modelu – změna ceníku
se tak hned projeví i na starších datech. Při více replikách se uložený ceník načítá znovu nejpozději po CACHE_SECONDS.

Ceny jsou USD za 1 milion tokenů. Klíč modelu stačí jako začátek názvu nasazení (gpt-5.1 pokryje gpt-5.1-chat),
použije se nejdelší shoda.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timezone

from . import azure_clients as az
from . import config as cfg

log = logging.getLogger("rag")

BLOB_PATH = "nastaveni/cenik.json"
CACHE_SECONDS = 60
MAX_MODELS = 100
MAX_PRICE = 1000.0                       # USD za 1M tokenů – pojistka proti překlepu
MODEL_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,99}$")

_lock = threading.Lock()
_saved: dict | None = None               # poslední načtený / uložený ceník z aplikace
_loaded_at = 0.0
_memory_only = not az.BLOB_ENDPOINT      # bez Blob Storage jen v paměti
_gen = 0                                 # zvyšuje save/reset – načtení zahájené před uložením výsledek nepřepíše
_load_error: str | None = None           # poslední načtení selhalo a uložený ceník neznáme → uložit nejde
RETRY_SECONDS = 10                       # po chybě čtení zkusit znovu dřív než za CACHE_SECONDS


def _load_saved() -> dict:
    """Uložený ceník (z cache, jinak z Blob Storage). Chyba čtení → poslední známý; když žádný není, prázdný
    ceník (platí výchozí ceny), ale označí se _load_error, aby editor nepřepsal uložený ceník, který jsme nenačetli."""
    global _saved, _loaded_at, _load_error
    with _lock:
        if _saved is not None and (_memory_only or time.monotonic() - _loaded_at < CACHE_SECONDS):
            return _saved
        gen0 = _gen
    data: dict = {}
    error = None
    if not _memory_only:
        try:
            raw = az.download_blob(BLOB_PATH, container=cfg.SETTINGS_CONTAINER)[0]
            data = json.loads(raw.decode("utf-8")) or {}
        except Exception as e:
            if getattr(e, "status", None) != 404:
                log.warning("Ceník z Blob Storage se nepodařilo načíst (%s), používám poslední známý", e)
                error = str(e)[:300]
    with _lock:
        if _gen != gen0:                                    # mezitím save/reset – jeho hodnota je novější
            return _saved if _saved is not None else {}
        if error is not None:
            if _saved is not None and _load_error is None:  # máme platný poslední známý ceník
                _loaded_at = time.monotonic()
                return _saved
            _load_error = error                             # neznáme ho → výchozí ceny, krátce a znovu zkusit
            _saved, _loaded_at = {}, time.monotonic() - CACHE_SECONDS + RETRY_SECONDS
            return _saved
        _saved, _loaded_at, _load_error = data, time.monotonic(), None
        return _saved


def prices() -> dict[str, list[float]]:
    """Platný ceník {model: [vstup, výstup]}; pozdější vrstva přepíše dřívější i při jiné velikosti písmen."""
    return _merge(cfg.DEFAULT_PRICES, cfg.ENV_PRICES, _load_saved().get("prices") or {})


def _merge(*tables: dict) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {}
    for table in tables:
        for model, p in table.items():
            for k in [k for k in out if k.lower() == model.lower()]:
                del out[k]
            out[model] = list(p)
    return out


def usd_czk() -> float:
    v = _load_saved().get("usd_czk")
    return float(v) if v else cfg.USD_CZK


def price(model: str, table: dict[str, list[float]] | None = None) -> list[float] | None:
    """Cena [vstup, výstup] za 1M tokenů pro nasazení – nejdelší shoda začátku názvu (bez ohledu na velikost písmen)."""
    table = prices() if table is None else table
    m = (model or "").lower()
    best = max((k for k in table if m.startswith(k.lower())), key=len, default=None)
    return table[best] if best else None


def cost_usd(models: dict, table: dict[str, list[float]] | None = None) -> float:
    """Odhad ceny v USD z rozpadu tokenů {model: {prompt, completion}}. Modely bez ceny se nezapočtou."""
    table = prices() if table is None else table
    total = 0.0
    for model, u in (models or {}).items():
        if (p := price(model, table)):
            total += ((u.get("prompt") or 0) * p[0] + (u.get("completion") or 0) * p[1]) / 1_000_000
    return round(total, 6)


# =============================================================================
# Pro stránku (Admin)
# =============================================================================

def describe() -> dict:
    """Ceník pro editor: každý model s cenou a odkud cena je (default / env / app)."""
    saved = _load_saved()
    sp = saved.get("prices") or {}
    base = _merge(cfg.DEFAULT_PRICES, cfg.ENV_PRICES)
    base_lc = {k.lower(): v for k, v in base.items()}
    rows: dict[str, dict] = {}                        # klíč = název malými písmeny (vrstvy se přepisují bez ohledu na velikost)
    for source, table in (("default", cfg.DEFAULT_PRICES), ("env", cfg.ENV_PRICES), ("app", sp)):
        for m, p in table.items():
            rows[m.lower()] = {"model": m, "input": p[0], "output": p[1], "source": source,
                               "default": base_lc.get(m.lower())}
    return {"prices": sorted(rows.values(), key=lambda r: r["model"].lower()),
            "usd_czk": usd_czk(), "usd_czk_default": cfg.USD_CZK,
            "updated": saved.get("updated"), "updated_by": saved.get("updated_by"),
            "storage": "memory" if _memory_only else "blob", "load_error": _load_error}


def _validate(prices_in: dict, rate) -> tuple[dict[str, list[float]], float | None]:
    if not isinstance(prices_in, dict) or len(prices_in) > MAX_MODELS:
        raise ValueError(f"Ceník musí být objekt {{model: [vstup, výstup]}} s nejvýš {MAX_MODELS} modely.")
    out: dict[str, list[float]] = {}
    for model, p in prices_in.items():
        model = str(model).strip()
        if not MODEL_NAME.match(model):
            raise ValueError(f"Neplatný název modelu „{model[:60]}“ (písmena, číslice, . _ - : /).")
        try:
            vin, vout = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError, KeyError):
            raise ValueError(f"U modelu {model} musí být dvě čísla [vstup, výstup].") from None
        for v in (vin, vout):
            if not (0 <= v <= MAX_PRICE) or v != v:
                raise ValueError(f"Cena u modelu {model} musí být 0–{MAX_PRICE:g} USD za 1M tokenů.")
        if model.lower() in {k.lower() for k in out}:
            raise ValueError(f"Model {model} je v ceníku dvakrát.")
        out[model] = [vin, vout]
    if rate in (None, ""):
        return out, None
    try:
        r = float(rate)
    except (TypeError, ValueError):
        raise ValueError("Kurz USD/Kč musí být číslo.") from None
    if not (0 < r <= 1000):
        raise ValueError("Kurz USD/Kč musí být mezi 0 a 1000.")
    return out, r


def save(prices_in: dict, rate=None, user: str | None = None) -> dict:
    """Uloží ceník z aplikace. Ukládají se jen modely, jejichž cena se liší od výchozí (default / RAG_PRICES),
    a vlastní modely; kurz jen když se liší od RAG_USD_CZK. Vrací describe()."""
    global _saved, _loaded_at, _gen, _load_error
    table, r = _validate(prices_in, rate)
    _load_saved()
    if _load_error:                    # uložený ceník jsme nenačetli – editor ho nezná a uložení by ho přepsalo
        raise RuntimeError("Uložený ceník se nepodařilo načíst z Blob Storage, uložení by ho přepsalo. "
                           f"Zkuste to za chvíli znovu. ({_load_error})")
    base_lc = {k.lower(): v for k, v in _merge(cfg.DEFAULT_PRICES, cfg.ENV_PRICES).items()}
    diff = {m: p for m, p in table.items() if base_lc.get(m.lower()) != p}
    data = {"prices": diff, "usd_czk": r if r is not None and r != cfg.USD_CZK else None,
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"), "updated_by": user}
    if not _memory_only:
        az.ensure_container(cfg.SETTINGS_CONTAINER)
        az.upload_blob(BLOB_PATH, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"), "application/json",
                       container=cfg.SETTINGS_CONTAINER)
    with _lock:
        _saved, _loaded_at, _gen, _load_error = data, time.monotonic(), _gen + 1, None
    log.info("CENIK uložen (%s): %d vlastních cen, kurz %s", user or "?", len(diff), data["usd_czk"])
    return describe()


def reset(user: str | None = None) -> dict:
    """Zahodí ceník uložený v aplikaci – platí zase výchozí hodnoty a RAG_PRICES / RAG_USD_CZK."""
    global _saved, _loaded_at, _gen, _load_error
    if not _memory_only:
        az.delete_blob(BLOB_PATH, container=cfg.SETTINGS_CONTAINER)
    with _lock:
        _saved, _loaded_at, _gen, _load_error = {}, time.monotonic(), _gen + 1, None
    log.info("CENIK vrácen na výchozí (%s)", user or "?")
    return describe()
