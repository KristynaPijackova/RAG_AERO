"""
Systémový prompt chatbota – úprava v aplikaci (Nastavení → Systémový prompt, ukládá jen Admin).

Platný prompt = prompt uložený adminem v aplikaci, jinak soubor RAG_PROMPT_FILE (výchozí app/prompts/system.md).
Uložený prompt je JSON v Blob Storage (kontejner RAG_SETTINGS_CONTAINER, soubor nastaveni/system_prompt.json):
{"prompt": text, "updated": ISO, "updated_by": jméno, "previous": [{prompt, updated, updated_by}, …]}.
"previous" drží posledních HISTORY_KEEP verzí, aby šlo vrátit předchozí znění. Bez Blob Storage (lokální vývoj)
se drží jen v paměti procesu.

Prompt platí pro chat i evaluaci (rag.py volá config.system_prompt()). Při více replikách se uložený prompt
načítá znovu nejpozději po CACHE_SECONDS.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone

from . import azure_clients as az
from . import config as cfg

log = logging.getLogger("rag")

BLOB_PATH = "nastaveni/system_prompt.json"
CACHE_SECONDS = 30
RETRY_SECONDS = 10
MAX_CHARS = 20000
MIN_CHARS = 20
HISTORY_KEEP = 10

_lock = threading.Lock()
_saved: dict | None = None
_loaded_at = 0.0
_memory_only = not az.BLOB_ENDPOINT
_gen = 0
_load_error: str | None = None


def default_prompt() -> str:
    """Prompt ze souboru (RAG_PROMPT_FILE) – čte se pokaždé, změna souboru platí hned."""
    return cfg.PROMPT_FILE.read_text(encoding="utf-8").strip()


def _load_saved() -> dict:
    """Uložený prompt (cache, jinak Blob Storage). Chyba čtení → poslední známý; když žádný není, platí soubor,
    ale označí se _load_error, aby uložení nepřepsalo prompt, který jsme nenačetli."""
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
                log.warning("Systémový prompt z Blob Storage se nepodařilo načíst (%s)", e)
                error = str(e)[:300]
    with _lock:
        if _gen != gen0:
            return _saved if _saved is not None else {}
        if error is not None:
            if _saved is not None and _load_error is None:
                _loaded_at = time.monotonic()
                return _saved
            _load_error = error
            _saved, _loaded_at = {}, time.monotonic() - CACHE_SECONDS + RETRY_SECONDS
            return _saved
        _saved, _loaded_at, _load_error = data, time.monotonic(), None
        return _saved


def current() -> str:
    """Platný systémový prompt pro generování odpovědi."""
    saved = (_load_saved().get("prompt") or "").strip()
    return saved or default_prompt()


def describe() -> dict:
    saved = _load_saved()
    custom = (saved.get("prompt") or "").strip()
    try:
        default = default_prompt()
    except OSError as e:
        default = ""
        log.warning("Soubor s výchozím promptem nejde přečíst: %s", e)
    return {"prompt": custom or default, "default": default, "source": "app" if custom else "file",
            "updated": saved.get("updated") if custom else None,
            "updated_by": saved.get("updated_by") if custom else None,
            "previous": saved.get("previous") or [],
            "prompt_file": str(cfg.PROMPT_FILE), "max_chars": MAX_CHARS,
            "storage": "memory" if _memory_only else "blob", "load_error": _load_error}


def _write(data: dict) -> None:
    global _saved, _loaded_at, _gen, _load_error
    if not _memory_only:
        az.ensure_container(cfg.SETTINGS_CONTAINER)
        az.upload_blob(BLOB_PATH, json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"), "application/json",
                       container=cfg.SETTINGS_CONTAINER)
    with _lock:
        _saved, _loaded_at, _gen, _load_error = data, time.monotonic(), _gen + 1, None


def _check_loaded() -> dict:
    saved = _load_saved()
    if _load_error:
        raise RuntimeError("Uložený prompt se nepodařilo načíst z Blob Storage, uložení by ho přepsalo. "
                           f"Zkuste to za chvíli znovu. ({_load_error})")
    return saved


def _with_previous(saved: dict) -> list[dict]:
    """Dosavadní uložený prompt přesune do historie verzí (nejnovější první)."""
    prev = list(saved.get("previous") or [])
    if (saved.get("prompt") or "").strip():
        prev.insert(0, {k: saved.get(k) for k in ("prompt", "updated", "updated_by")})
    return prev[:HISTORY_KEEP]


def save(prompt: str, user: str | None = None) -> dict:
    """Uloží prompt z aplikace. Stejný text jako soubor = návrat k souboru (nic se neukládá jako vlastní)."""
    text = (prompt or "").replace("\r\n", "\n").strip()
    if len(text) < MIN_CHARS:
        raise ValueError(f"Prompt je příliš krátký (aspoň {MIN_CHARS} znaků).")
    if len(text) > MAX_CHARS:
        raise ValueError(f"Prompt je příliš dlouhý (nejvýš {MAX_CHARS} znaků, má {len(text)}).")
    saved = _check_loaded()
    if text == (saved.get("prompt") or "").strip():
        return describe()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    custom = "" if text == default_prompt() else text
    if not custom and not (saved.get("prompt") or "").strip():
        return describe()                                 # beze změny: pořád platí soubor
    _write({"prompt": custom, "updated": now, "updated_by": user, "previous": _with_previous(saved)})
    log.info("SYSTEM PROMPT uložen (%s): %s, %d znaků", user or "?", "vlastní" if custom else "= soubor", len(text))
    return describe()


def reset(user: str | None = None) -> dict:
    """Vrátí prompt ze souboru (RAG_PROMPT_FILE). Dosavadní vlastní prompt zůstane v historii verzí."""
    saved = _check_loaded()
    if not (saved.get("prompt") or "").strip():
        return describe()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    _write({"prompt": "", "updated": now, "updated_by": user, "previous": _with_previous(saved)})
    log.info("SYSTEM PROMPT vrácen na soubor (%s)", user or "?")
    return describe()
