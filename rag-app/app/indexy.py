"""
Registr indexů a kontejnerů s dokumenty + kdo smí v kterém indexu hledat.

- **Výchozí index** (nastavuje správce) vidí všichni a v chatu je předvybraný. Při prvním spuštění
  je to AZURE_SEARCH_INDEX (docs).
- **Další indexy** vidí správci a uživatelé, kteří odpovídají seznamu `allow`: název app role, object ID
  skupiny, object ID uživatele nebo jeho UPN (e-mail), "*" = všichni. Skupiny a role se berou z přihlášení
  (claimy v ID tokenu) – změna se projeví po novém přihlášení.
- **Kontejnery**: originály dokumentů leží v kontejnerech Blob Storage (výchozí AZURE_STORAGE_CONTAINER);
  index si pamatuje, z kterých kontejnerů je naplněný (`containers`). Jeden kontejner může být ve více
  indexech – např. stejné dokumenty s jiným chunkingem v novém indexu, který pak správce přepne na výchozí.
  Přeindexování indexu bere dokumenty z jeho kontejnerů; úprava karty / změn dokumentu se zapíše do
  všech indexů, které jeho kontejner obsahují.
- Interní data aplikace (_rag-meta/, _rag-zmeny/, nastaveni/…) zůstávají ve výchozím kontejneru / kontejneru
  nastavení – dokumenty z jiných kontejnerů mají zdroj "<kontejner>::<název>" (azure_clients.split_source).

Registr je JSON v Blob Storage (kontejner RAG_SETTINGS_CONTAINER, soubor nastaveni/indexy.json), každá
replika ho drží CACHE_SECONDS v paměti.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

from . import azure_clients as az
from . import config as cfg

log = logging.getLogger("rag.indexy")

BLOB_PATH = "nastaveni/indexy.json"
CACHE_SECONDS = 30
INDEX_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,126}[a-z0-9])?$")
CONTAINER_RE = re.compile(r"^[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){2,62}$")

_lock = threading.Lock()
_cache: dict | None = None
_loaded_at = 0.0
_load_error: str | None = None


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _bootstrap() -> dict:
    return {"default": az.SEARCH_INDEX,
            "indexes": {az.SEARCH_INDEX: {"label": "Hlavní", "containers": [az.BLOB_CONTAINER], "allow": [],
                                          "created": None, "created_by": None}},
            "containers": [az.BLOB_CONTAINER]}


def _normalize(reg: dict) -> dict:
    reg = dict(reg or {})
    reg.setdefault("indexes", {})
    if not reg["indexes"]:
        reg = {**_bootstrap(), **{k: v for k, v in reg.items() if k not in ("indexes", "default")}}
    if reg.get("default") not in reg["indexes"]:
        reg["default"] = next(iter(reg["indexes"]))
    conts = list(dict.fromkeys([az.BLOB_CONTAINER, *(reg.get("containers") or []),
                                *(c for i in reg["indexes"].values() for c in i.get("containers") or [])]))
    reg["containers"] = conts
    for name, i in reg["indexes"].items():
        i.setdefault("label", name)
        i.setdefault("containers", [])
        i.setdefault("allow", [])
    return reg


def load(force: bool = False) -> dict:
    """Registr (z cache, jinak z Blob Storage). Když ještě není uložený, vrátí výchozí (jen index docs)."""
    global _cache, _loaded_at, _load_error
    with _lock:
        if not force and _cache is not None and time.monotonic() - _loaded_at < CACHE_SECONDS:
            return _cache
    data, error = None, None
    try:
        raw = az.download_blob(BLOB_PATH, container=cfg.SETTINGS_CONTAINER)[0]
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        if getattr(e, "status", None) != 404:
            error = str(e)[:300]
            log.warning("Registr indexů nejde načíst (%s) – platí poslední známý / výchozí", e)
    with _lock:
        if error is not None:
            _load_error = error
            if _cache is None:
                _cache = _normalize(_bootstrap())
            _loaded_at = time.monotonic() - CACHE_SECONDS + 5      # zkusit znovu za 5 s
            return _cache
        _cache, _loaded_at, _load_error = _normalize(data or _bootstrap()), time.monotonic(), None
        return _cache


def _save(reg: dict) -> dict:
    global _cache, _loaded_at
    if _load_error:
        raise RuntimeError(f"Registr indexů se nepodařilo načíst, změnu nejde uložit: {_load_error}")
    reg = _normalize(reg)
    az.ensure_container(cfg.SETTINGS_CONTAINER)
    az.upload_blob(BLOB_PATH, json.dumps(reg, ensure_ascii=False, indent=1).encode("utf-8"), "application/json",
                   container=cfg.SETTINGS_CONTAINER)
    with _lock:
        _cache, _loaded_at = reg, time.monotonic()
    return reg


def _edit(fn) -> dict:
    reg = json.loads(json.dumps(load(force=True)))   # hluboká kopie čerstvého stavu
    fn(reg)
    return _save(reg)


def default_name() -> str:
    return load()["default"]


az.DEFAULT_INDEX = default_name      # bez výběru se čte i zapisuje do výchozího indexu z registru


def get(name: str) -> dict | None:
    return load()["indexes"].get(name)


def names() -> list[str]:
    return list(load()["indexes"])


# --- Oprávnění ------------------------------------------------------------------------

def can_read(name: str, grants: set[str], is_admin: bool) -> bool:
    reg = load()
    i = reg["indexes"].get(name)
    if i is None:
        return False
    if is_admin or name == reg["default"]:
        return True
    allow = {str(a).strip().lower() for a in i.get("allow") or [] if str(a).strip()}
    return "*" in allow or bool(allow & grants)


def accessible(grants: set[str], is_admin: bool) -> list[dict]:
    """Indexy, které uživatel smí vybrat v chatu: [{name, label, default}] – výchozí první."""
    reg = load()
    out = [{"name": n, "label": i.get("label") or n, "default": n == reg["default"]}
           for n, i in reg["indexes"].items() if can_read(n, grants, is_admin)]
    return sorted(out, key=lambda x: (not x["default"], x["label"].lower()))


def resolve(requested, grants: set[str], is_admin: bool) -> list[str]:
    """Výběr uživatele zúžený na povolené indexy; prázdný nebo nic povoleného → výchozí."""
    seen = []
    for n in requested or []:
        n = str(n).strip()
        if n and n not in seen and can_read(n, grants, is_admin):
            seen.append(n)
    return seen or [default_name()]


# --- Správa (jen Admin, volá main.py) -------------------------------------------------

def check_index_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not INDEX_RE.match(name):
        raise ValueError("Název indexu: malá písmena bez diakritiky, číslice a pomlčky (ne na začátku a konci), max 128 znaků.")
    return name


def check_container_name(name: str) -> str:
    name = (name or "").strip().lower()
    if not CONTAINER_RE.match(name):
        raise ValueError("Název kontejneru: 3–63 znaků, malá písmena bez diakritiky, číslice a jednotlivé pomlčky.")
    if name in {cfg.EVAL_CONTAINER, cfg.SETTINGS_CONTAINER}:
        raise ValueError(f"Kontejner {name} používá aplikace pro svá data, na dokumenty zvolte jiný.")
    return name


def _clean_allow(allow) -> list[str]:
    if isinstance(allow, str):
        allow = re.split(r"[,;\n]", allow)
    return list(dict.fromkeys(str(a).strip() for a in allow or [] if str(a).strip()))


def create(name: str, label: str | None = None, allow=None, containers=None, user: str | None = None) -> dict:
    """Založí nový index (prázdný, aktuální schéma), nebo do registru převezme existující index ve službě
    (doplní mu chybějící pole)."""
    name = check_index_name(name)
    if name in load(force=True)["indexes"]:
        raise ValueError(f"Index {name} už v aplikaci je.")
    conts = [check_container_name(c) for c in containers or []]
    existed = az.index_exists(name)
    az.ensure_index(cfg.EMBEDDING_DIMENSIONS, name)

    def fn(reg):
        reg["indexes"][name] = {"label": (label or "").strip() or name, "containers": conts,
                                "allow": _clean_allow(allow), "created": _now(), "created_by": user,
                                "adopted": existed}
    _edit(fn)
    log.info("INDEXY %s index %s (%s)", "převzat" if existed else "založen", name, user)
    return {"name": name, "existed": existed}


def update(name: str, *, label: str | None = None, allow=None, containers=None) -> dict:
    def fn(reg):
        i = reg["indexes"].get(name)
        if i is None:
            raise KeyError(name)
        if label is not None:
            i["label"] = label.strip() or name
        if allow is not None:
            i["allow"] = _clean_allow(allow)
        if containers is not None:
            i["containers"] = [check_container_name(c) if c != az.BLOB_CONTAINER else c for c in containers]
    return _edit(fn)["indexes"][name]


def set_default(name: str) -> None:
    def fn(reg):
        if name not in reg["indexes"]:
            raise KeyError(name)
        reg["default"] = name
    _edit(fn)
    log.info("INDEXY výchozí index → %s", name)


def remove(name: str, drop: bool = False) -> None:
    """Odebere index z aplikace; drop=True ho smaže i ve službě AI Search (nevratné)."""
    reg = load(force=True)
    if name not in reg["indexes"]:
        raise KeyError(name)
    if name == reg["default"]:
        raise ValueError("Výchozí index nejde odebrat – nejdřív nastavte jiný jako výchozí.")
    _edit(lambda r: r["indexes"].pop(name, None))
    if drop:
        az.delete_index(name)
    log.info("INDEXY index %s odebrán%s", name, " a smazán" if drop else "")


def add_container(index: str, container: str) -> None:
    """Index obsahuje dokumenty z kontejneru (po nahrání / přeindexování)."""
    i = get(index)
    if i is not None and container in (i.get("containers") or []) and container in load()["containers"]:
        return
    def fn(reg):
        if index in reg["indexes"]:
            c = reg["indexes"][index].setdefault("containers", [])
            if container not in c:
                c.append(container)
        if container not in reg["containers"]:
            reg["containers"].append(container)
    _edit(fn)


def containers() -> list[str]:
    return list(load()["containers"])


def create_container(name: str) -> str:
    name = check_container_name(name)
    az.ensure_container(name)
    if name not in containers():
        _edit(lambda r: r["containers"].append(name))
    log.info("INDEXY kontejner %s", name)
    return name


def indexes_for_source(source: str) -> list[str]:
    """Indexy, do kterých patří dokument (podle kontejneru jeho originálu); žádný → výchozí."""
    cont = az.split_source(source)[0]
    reg = load()
    found = [n for n, i in reg["indexes"].items() if cont in (i.get("containers") or [])]
    return found or [reg["default"]]


def per_source(source: str, fn):
    """Spustí fn() pro každý index, do kterého dokument patří (zápis karty, záznamu změn…).
    Uvnitř už zvoleného zápisu (use_write_index, např. během nahrání) jen jednou pro ten index.
    Vrací [(index, výsledek | výjimka)]."""
    if az._WRITE_INDEX.get():
        return [(az.write_index(), fn())]
    out = []
    for idx in indexes_for_source(source):
        with az.use_write_index(idx):
            try:
                out.append((idx, fn()))
            except Exception as e:
                out.append((idx, e))
    return out


def overview() -> dict:
    """Pro správu: celý registr + indexy ve službě, které v aplikaci zatím nejsou."""
    reg = load(force=True)
    try:
        service = az.list_index_names()
    except Exception as e:
        log.warning("Seznam indexů ve službě nejde načíst: %s", e)
        service = []
    from . import trenink
    hidden = {getattr(trenink, "INDEX", None)}
    return {"default": reg["default"], "indexes": reg["indexes"], "containers": reg["containers"],
            "default_container": az.BLOB_CONTAINER,
            "unregistered": [n for n in service if n not in reg["indexes"] and n not in hidden],
            "load_error": _load_error}
