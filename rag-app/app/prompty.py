"""
Prompty – všechny pokyny pro jazykový model na jednom místě (stránka /prompty).

Každý prompt má výchozí znění v kódu (konstanta v modulu, u odpovědi chatbota soubor RAG_PROMPT_FILE) a admin ho
může v aplikaci změnit. Pořadí platnosti při volání get(key):
  1. osobní test – jen v chatu, jen pro tento dotaz: prohlížeč pošle {"prompts": {key: text}} (ChatRequest.prompts),
     main.py ho nastaví přes override() / set_overrides(). Ostatní uživatelé ani evaluace ho nevidí.
  2. prompt uložený adminem (Blob Storage, kontejner RAG_SETTINGS_CONTAINER, soubor nastaveni/prompty.json)
  3. výchozí znění z kódu / souboru

Běžný uživatel může upravený prompt navrhnout správcům (zpráva + zdůvodnění): každý návrh je samostatný JSON
v nastaveni/prompty_navrhy/<id>.json (bez souběžného přepisování jednoho souboru). Admin návrh přijme (a případně
rovnou použije) nebo zamítne s poznámkou.

Při více replikách se uložené prompty načítají znovu nejpozději po CACHE_SECONDS.
Bez Blob Storage (lokální vývoj) se vše drží jen v paměti procesu.
"""
from __future__ import annotations

import contextvars
import importlib
import json
import logging
import re
import secrets
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from . import azure_clients as az
from . import config as cfg

log = logging.getLogger("rag")

BLOB_PATH = "nastaveni/prompty.json"
PROPOSALS_PREFIX = "nastaveni/prompty_navrhy/"
CACHE_SECONDS = 30
RETRY_SECONDS = 10
MAX_CHARS = 20000
MIN_CHARS = 20
HISTORY_KEEP = 10
MAX_MESSAGE = 2000
MAX_PROPOSALS_LIST = 300

# =============================================================================
# Registr: sekce podle průběhu práce s dokumenty, u každého promptu kde se v aplikaci projeví a co má dělat
# =============================================================================
# test: "chat" = jde vyzkoušet osobně v chatu, "page" = má vlastní testování na stránce (link), None = projeví se
#       jen při zpracování dokumentů / evaluaci → osobní test nejde, lze jen navrhnout změnu správcům
# fmt:  zástupné symboly, které text musí obsahovat ({n} = počet; ostatní složené závorky zdvojit {{ }})
# json: model musí vrátit přesný formát (JSON) – při úpravě ho nesmíte změnit, jinak aplikace odpověď nepřečte

SECTIONS: list[dict] = [
    {"id": "nahrani", "title": "1. Nahrávání a zpracování dokumentů",
     "note": "Tyto prompty běží, když admin nahraje nebo přeindexuje dokument (stránka Dokumenty, Nastavení → "
             "Chunking → Přeindexovat, synchronizace ze SharePointu). Změna platí až pro nově zpracované dokumenty – "
             "po úpravě je potřeba dokumenty přeindexovat. Osobní test tu nejde, můžete jen navrhnout změnu."},
    {"id": "revize", "title": "2. Revize a kontrola dokumentů",
     "note": "Pomoc autorům předpisů před vydáním. Změny v předpisu (stránka /zmeny) hledají vyznačené pasáže "
             "bez jazykového modelu, prompt tam není."},
    {"id": "otazka", "title": "3. Chat – porozumění otázce",
     "note": "Než se začne hledat: pozná navazující otázku a přeformuluje ji na samostatný dotaz; volitelně "
             "upraví každý dotaz na klíčová slova pro fulltext."},
    {"id": "hledani", "title": "4. Chat – hledání a výběr úryvků",
     "note": "Co z nalezených úryvků model dostane: přeřazení, dohledání okolí, průchod celým dokumentem."},
    {"id": "odpoved", "title": "5. Chat – odpověď",
     "note": "Samotná odpověď, její kontrola proti zdrojům a návrhy navazujících otázek."},
    {"id": "evaluace", "title": "6. Evaluace a statistiky",
     "note": "Hodnocení kvality odpovědí (stránka Evaluace) a pojmenování témat dotazů (Statistiky). "
             "Změna hodnoticích promptů mění výsledky – starší běhy pak nejsou přímo srovnatelné."},
]

PROMPTS: list[dict] = [
    # --- 1. Nahrávání -------------------------------------------------------------
    {"key": "doc_meta", "section": "nahrani", "src": ("app.doc_meta", "META_PROMPT"), "json": True,
     "title": "Karta dokumentu z titulní strany",
     "where": "Dokumenty → nahrání / přeindexování, tlačítko „Obnovit kartu“ (když RAG_DOC_META=llm, výchozí). "
              "Karta je vidět v seznamu dokumentů a používá se k hledání podle kódu, gestora, platnosti a zkratek.",
     "what": "Z úvodní části dokumentu vyplní kartu: kód, název, shrnutí, rozsah, gestor, schválil, platnost od, "
             "verze, které předpisy nahrazuje, klíčová slova a seznam zkratek. Nic nedomýšlí – co v textu není, nechá prázdné.",
     "tips": "Upravujte popis polí (např. jak u LP vypadá kód směrnice nebo kde je gestor). Názvy polí a tvar JSON "
             "nechte beze změny. Ručně opravené karty se nepřepíšou."},
    {"key": "enrich", "section": "nahrani", "src": ("app.chunkers", "ENRICH_PROMPT"),
     "title": "Kontext úseku před embeddingem",
     "where": "Nastavení → Chunking → Obohacení = „kontext od LLM“ (jinak se nepoužije). Běží pro každý úsek při indexaci.",
     "what": "Napíše 1–2 věty, které úsek zasadí do dokumentu (o čem dokument je, ke které části úsek patří), "
             "aby ho vyhledávání našlo i vytržený z kontextu.",
     "tips": "Krátké a věcné; delší text zdražuje indexaci a ředí význam úseku."},
    {"key": "proposition", "section": "nahrani", "src": ("app.chunkers", "PROPOSITION_PROMPT"), "json": True,
     "title": "Rozdělení na samostatná tvrzení",
     "where": "Nastavení → Chunking → Strategie = „tvrzení od LLM“ (propositions). Běží pro každou sekci dokumentu.",
     "what": "Rozdělí text směrnice na samostatné výroky (jedno pravidlo, lhůta, výjimka nebo krok) srozumitelné "
             "i bez okolního textu.",
     "tips": "Hodí se doplnit, jak zacházet s tabulkami a výčty. Výstupní formát nechte beze změny."},
    # --- 2. Revize ----------------------------------------------------------------
    {"key": "citelnost", "section": "revize", "src": ("app.citelnost", "LLM_PROMPT"), "test": "page",
     "page": "/citelnost",
     "title": "Posudek čitelnosti předpisu pro AI",
     "where": "Stránka Čitelnost předpisů (/citelnost) → posudek modelem. Tam si ho každý může upravit jen pro "
              "jeden posudek; tady se mění výchozí znění pro všechny.",
     "what": "Jako redaktor předpisů posoudí, jestli se dokument dobře dělí na úseky a jestli z nich asistent "
             "odpoví správně: nadpisy, samostatnost úseků, odkazy, tabulky, zkratky. Navrhne konkrétní úpravy textu.",
     "tips": "Doplňte zásady LP pro psaní předpisů. Formát odpovědi se přidává automaticky, nepište ho sem."},
    # --- 3. Otázka ----------------------------------------------------------------
    {"key": "followup_detect", "section": "otazka", "src": ("app.rag", "FOLLOWUP_PROMPT"), "test": "chat", "json": True,
     "title": "Navazuje otázka na předchozí konverzaci?",
     "where": "Chat → Nastavení → Přeformulovat dotaz = „automaticky“ (výchozí). Běží u každé otázky s historií "
              "(první otázka konverzace se nepřepisuje).",
     "what": "Pozná, jestli otázka bez konverzace nedává smysl („A na ploše?“, „ten předpis“), a jen tehdy ji "
             "sám přepíše na samostatný dotaz (pole „dotaz“ v JSON); u navazující otázky se přidají i úryvky "
             "z předpisu předchozí odpovědi. Mění jen dotaz pro vyhledávání, ne odpověď.",
     "tips": "Přidejte typické zkrácené otázky z provozu. Formát JSON nechte."},
    {"key": "rewrite", "section": "otazka", "src": ("app.rag", "REWRITE_PROMPT"), "test": "chat",
     "title": "Přeformulování otázky na dotaz pro vyhledávání",
     "where": "Chat → Nastavení → Přeformulovat dotaz = „vždy přepsat“ – jen tam. Běží až od druhé otázky konverzace "
              "(první se nepřepisuje). V režimu „automaticky“ (výchozí) otázku přepisuje prompt „Navazuje otázka na "
              "předchozí konverzaci?“, ne tento.",
     "what": "Z poslední otázky a konverzace udělá samostatný dotaz (doplní jména, dokumenty, témata). Neodpovídá na něj. "
             "Mění jen dotaz pro vyhledávání – model pak odpovídá na původní otázku. Jak byl dotaz přepsán, "
             "ukazuje chat pod odpovědí („hledáno jako …“).",
     "tips": "Můžete přidat, ať rozepisuje interní zkratky nebo zachovává kódy směrnic."},
    {"key": "optimize", "section": "otazka", "src": ("app.rag", "OPTIMIZE_PROMPT"), "test": "chat",
     "title": "Úprava dotazu na klíčová slova",
     "where": "Chat → Nastavení → Pokročilé → „Upravit dotaz na klíčová slova“ (výchozí RAG_QUERY_OPTIMIZE). Běží "
              "u každé otázky – první i navazující, nezávisle na tom, jestli na konverzaci navazuje. U navazující "
              "dostane dotaz už doplněný z konverzace. Nepoužije se u „víc variant + RRF“.",
     "what": "Opraví překlepy, doplní diakritiku, rozepíše zkratky a přidá úřední výrazy a synonyma, kterými se věc "
             "v předpisech píše. Výsledek jde jen do fulltextového hledání; vektor a semantic reranker dál čtou celou "
             "otázku a model odpovídá na původní otázku. Chat ho ukáže pod odpovědí („🔑 klíčová slova …“).",
     "tips": "Doplňte slovník LP: hovorové → úřední výrazy (auto → vozidlo, propustka → identifikační průkaz), "
             "názvy zón a terminálů. Výstup má být jeden řádek slov – žádné vysvětlování."},
    {"key": "multi", "section": "otazka", "src": ("app.rag", "MULTI_PROMPT"), "test": "chat", "json": True,
     "fmt": ("n",),
     "title": "Více formulací dotazu (RRF)",
     "where": "Chat → Nastavení → Přeformulovat dotaz = „víc variant + RRF“.",
     "what": "Vytvoří {n} různých formulací dotazu (synonyma, úřední i hovorové výrazy), výsledky se sloučí.",
     "tips": "Zástupný symbol {n} (počet formulací) musí v textu zůstat."},
    # --- 4. Hledání ---------------------------------------------------------------
    {"key": "rerank", "section": "hledani", "src": ("app.rag", "RERANK_PROMPT"), "test": "chat", "json": True,
     "title": "Přeřazení úryvků modelem (LLM rerank)",
     "where": "Chat → Nastavení → Pokročilé → „Přeřadit výsledky jazykovým modelem“.",
     "what": "Každému kandidátovi dá skóre 0–3 podle toho, zda odpovídá na otázku; nesouvisející vyřadí.",
     "tips": "Upřesněte, co je u LP „přímá odpověď“ (např. konkrétní lhůta, odpovědná role). Stupnici 0–3 a JSON nechte."},
    {"key": "explore", "section": "hledani", "src": ("app.rag", "EXPLORE_PROMPT"), "test": "chat", "json": True,
     "title": "Stačí úryvky? Dohledání okolí",
     "where": "Chat → hloubka 🔬 Důkladné, nebo Nastavení → Dohledat okolí = „model posoudí“.",
     "what": "Posoudí, jestli úryvky stačí k úplné odpovědi; pozná podobnou, ale jinou věc (parkoviště SEVER "
             "místo JIH) a řekne, co dohledat – sousední úseky nebo hledání v konkrétním dokumentu.",
     "tips": "Doplňte typické záměny z LP (terminály, zóny, skupiny osob). Formát JSON nechte."},
    {"key": "doc_scan", "section": "hledani", "src": ("app.rag", "DOC_SCAN_PROMPT"), "test": "chat", "json": True,
     "title": "Průchod celým dokumentem",
     "where": "Chat → 🔎 hledání jen v jednom dokumentu (s hloubkou Důkladné nebo „projít celý“).",
     "what": "Projde všechny úseky dokumentu a vybere ty, které jsou potřeba k úplné odpovědi (výčty, všechny lhůty…).",
     "tips": "Formát JSON nechte beze změny."},
    # --- 5. Odpověď ---------------------------------------------------------------
    {"key": "system", "section": "odpoved", "src": None, "test": "chat",
     "title": "Systémový prompt chatbota (odpověď)",
     "where": "Chat – každá odpověď (i v evaluaci). Výchozí znění je v souboru app/prompts/system.md.",
     "what": "Hlavní pravidla odpovědi: jen z úryvků, citace [1], [2], když odpověď není, říct to; upozornit na "
             "nahrazený nebo zatím neúčinný předpis; jazyk a tón odpovědi.",
     "tips": "Tady se ladí tón, délka, struktura a co dělat, když odpověď v dokumentech není. Pravidlo citací [n] "
             "nechte – podle něj aplikace odkazuje na zdroje."},
    {"key": "check", "section": "odpoved", "src": ("app.rag", "CHECK_PROMPT"), "test": "chat", "json": True,
     "title": "Kontrola odpovědi proti zdrojům",
     "where": "Chat → Nastavení → Kontrola odpovědi = „označit“ nebo „opravit“.",
     "what": "Projde věcná tvrzení (čísla, lhůty, role, podmínky) a ověří, že jsou v úryvcích a citace [n] sedí.",
     "tips": "Formát JSON nechte beze změny."},
    {"key": "fix", "section": "odpoved", "src": ("app.rag", "FIX_PROMPT"), "test": "chat",
     "title": "Oprava odpovědi po kontrole",
     "where": "Chat → Nastavení → Kontrola odpovědi = „opravit“, když kontrola najde problém.",
     "what": "Odstraní tvrzení bez opory, opraví tvrzení v rozporu s úryvky a špatné odkazy [n].",
     "tips": "Vrací jen opravený text odpovědi."},
    {"key": "followups", "section": "odpoved", "src": ("app.rag", "FOLLOWUPS_PROMPT"), "test": "chat", "json": True,
     "fmt": ("n",),
     "title": "Návrhy navazujících otázek",
     "where": "Chat → pod odpovědí (Nastavení → „Navrhovat navazující otázky“).",
     "what": "Navrhne nejvýš {n} krátkých otázek, na které nalezené úryvky opravdu odpovídají.",
     "tips": "Zástupný symbol {n} musí v textu zůstat."},
    # --- 6. Evaluace a statistiky ---------------------------------------------------
    {"key": "eval_decompose", "section": "evaluace", "src": ("app.evaluation", "DECOMPOSE_PROMPT"), "json": True,
     "title": "Rozepsání očekávané odpovědi na body",
     "where": "Evaluace → sada → „Rozepsat osnovu“ (admin).",
     "what": "Rozdělí očekávanou odpověď z testovací sady na samostatné kontrolovatelné body.",
     "tips": "Formát JSON nechte beze změny."},
    {"key": "eval_judge", "section": "evaluace", "src": ("app.evaluation", "JUDGE_PROMPT"), "json": True,
     "title": "Hodnocení odpovědi v evaluaci",
     "where": "Evaluace → spuštění běhu. Každá otázka sady se ohodnotí podle bodů osnovy.",
     "what": "U každého bodu určí, zda ho odpověď obsahuje (ano / částečně / ne), a ohodnotí podloženost úryvky 1–5.",
     "tips": "Stupnice a JSON nechte beze změny, jinak se rozbije výpočet výsledků."},
    {"key": "topics", "section": "evaluace", "src": ("app.statistiky", "TOPIC_PROMPT"), "json": True,
     "title": "Pojmenování témat dotazů",
     "where": "Statistiky → Témata dotazů (admin, tlačítko přepočítat).",
     "what": "Pojmenuje skupiny podobných otázek zaměstnanců krátkým tématem (2–5 slov).",
     "tips": "Můžete přidat slovník témat LP. Formát JSON nechte."},
]
BY_KEY = {p["key"]: p for p in PROMPTS}
SECTION_TITLES = {s["id"]: s["title"] for s in SECTIONS}

# =============================================================================
# Platné znění
# =============================================================================

_OVERRIDES: contextvars.ContextVar[dict | None] = contextvars.ContextVar("rag_prompt_overrides", default=None)

_lock = threading.Lock()
_saved: dict | None = None
_loaded_at = 0.0
_memory_only = not az.BLOB_ENDPOINT
_gen = 0
_load_error: str | None = None
_mem_proposals: dict[str, dict] = {}


def default(key: str) -> str:
    entry = BY_KEY[key]
    if entry["src"] is None:                                     # odpověď chatbota: soubor, čte se pokaždé
        return cfg.PROMPT_FILE.read_text(encoding="utf-8").strip()
    mod, attr = entry["src"]
    return getattr(importlib.import_module(mod), attr).strip()


def _load_saved() -> dict:
    """{key: {text, updated, updated_by, previous: [...]}} z cache, jinak z Blob Storage. Chyba čtení → poslední
    známé; když žádné nejsou, platí výchozí, ale _load_error zablokuje ukládání (nepřepsat, co jsme nenačetli)."""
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
            data = (json.loads(raw.decode("utf-8")) or {}).get("prompts") or {}
        except Exception as e:
            if getattr(e, "status", None) != 404:
                log.warning("Prompty z Blob Storage se nepodařilo načíst (%s), platí poslední známé / výchozí", e)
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


def get(key: str) -> str:
    """Platné znění promptu: osobní test (jen chat) > uložené adminem > výchozí."""
    ov = _OVERRIDES.get()
    if ov and key in ov:
        return ov[key]
    try:
        saved = ((_load_saved().get(key) or {}).get("text") or "").strip()
    except Exception:                                            # nastavení nesmí shodit odpověď
        log.exception("PROMPTY čtení %s", key)
        saved = ""
    return saved or default(key)


# --- Osobní test (jen pro jeden dotaz v chatu) ----------------------------------------

def clean_overrides(raw: dict | None) -> dict[str, str]:
    """Jen prompty, které jde testovat v chatu, s platným textem. Neplatné tiše vynechá (použije se platný prompt)."""
    out: dict[str, str] = {}
    for key, text in (raw or {}).items():
        entry = BY_KEY.get(key)
        if not entry or entry.get("test") != "chat" or not isinstance(text, str):
            continue
        try:
            out[key] = _validate(entry, text)
        except ValueError as e:
            log.info("PROMPTY osobní test %s ignorován: %s", key, e)
    return out


@contextmanager
def override(prompts: dict[str, str] | None):
    token = _OVERRIDES.set(prompts or None)
    try:
        yield
    finally:
        _OVERRIDES.reset(token)


def set_overrides(prompts: dict[str, str] | None) -> None:
    """Pro generátory (streamovaná odpověď): nastaví osobní prompty v aktuálním kontextu bez resetu.
    az.metered() pak kontext zkopíruje a všechny kroky generátoru (i vlákna s copy_context) je uvidí."""
    _OVERRIDES.set(prompts or None)


# =============================================================================
# Úpravy (Admin)
# =============================================================================

def _validate(entry: dict, text: str) -> str:
    text = (text or "").replace("\r\n", "\n").strip()
    if len(text) < MIN_CHARS:
        raise ValueError(f"Prompt je příliš krátký (aspoň {MIN_CHARS} znaků).")
    if len(text) > MAX_CHARS:
        raise ValueError(f"Prompt je příliš dlouhý (nejvýš {MAX_CHARS} znaků, má {len(text)}).")
    if (fmt := entry.get("fmt")):
        missing = [f"{{{f}}}" for f in fmt if f"{{{f}}}" not in text]
        if missing:
            raise ValueError(f"V textu musí zůstat zástupný symbol {', '.join(missing)}.")
        try:
            text.format(**{f: 3 for f in fmt})
        except (KeyError, IndexError, ValueError) as e:
            raise ValueError("Text obsahuje složené závorky, které nejsou zástupným symbolem "
                             f"({e}). Ve vzoru JSON je pište zdvojené: {{{{ a }}}}.") from None
    return text


def _check_loaded() -> dict:
    saved = _load_saved()
    if _load_error:
        raise RuntimeError("Uložené prompty se nepodařilo načíst z Blob Storage, uložení by je přepsalo. "
                           f"Zkuste to za chvíli znovu. ({_load_error})")
    return saved


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _write(key: str, record: dict) -> None:
    """Zapíše jeden prompt. Před zápisem znovu načte soubor z úložiště, aby nepřepsal prompt, který mezitím
    uložil jiný admin na jiné replice (zbývá jen malé okno souběhu, u ruční úpravy promptů přijatelné)."""
    global _saved, _loaded_at, _gen
    with _lock:
        _loaded_at = 0.0                                          # vynutit čerstvé načtení
    data = dict(_check_loaded())
    data[key] = record
    if not _memory_only:
        az.ensure_container(cfg.SETTINGS_CONTAINER)
        az.upload_blob(BLOB_PATH, json.dumps({"prompts": data}, ensure_ascii=False, indent=1).encode("utf-8"),
                       "application/json", container=cfg.SETTINGS_CONTAINER)
    with _lock:
        _saved, _loaded_at, _gen = data, time.monotonic(), _gen + 1


def _history(rec: dict) -> list[dict]:
    prev = list(rec.get("previous") or [])
    if (rec.get("text") or "").strip():
        prev.insert(0, {k: rec.get(k) for k in ("text", "updated", "updated_by", "note")})
    return prev[:HISTORY_KEEP]


def save(key: str, text: str, user: str | None = None, note: str | None = None) -> dict:
    """Uloží prompt pro všechny. Stejný text jako výchozí = návrat k výchozímu."""
    entry = BY_KEY.get(key)
    if not entry:
        raise KeyError(key)
    text = _validate(entry, text)
    rec = dict(_check_loaded().get(key) or {})
    current = (rec.get("text") or "").strip()
    custom = "" if text == default(key) else text
    if custom == current:
        return describe_one(key)
    _write(key, {"text": custom, "updated": _now(), "updated_by": user, "note": (note or "").strip()[:MAX_MESSAGE],
                 "previous": _history(rec)})
    log.info("PROMPTY %s uložen (%s): %s, %d znaků", key, user or "?", "vlastní" if custom else "= výchozí", len(text))
    return describe_one(key)


def reset(key: str, user: str | None = None) -> dict:
    if key not in BY_KEY:
        raise KeyError(key)
    rec = dict(_check_loaded().get(key) or {})
    if (rec.get("text") or "").strip():
        _write(key, {"text": "", "updated": _now(), "updated_by": user, "note": "vráceno na výchozí",
                     "previous": _history(rec)})
        log.info("PROMPTY %s vrácen na výchozí (%s)", key, user or "?")
    return describe_one(key)


def describe_one(key: str) -> dict:
    entry = BY_KEY[key]
    rec = _load_saved().get(key) or {}
    custom = (rec.get("text") or "").strip()
    try:
        dflt = default(key)
    except Exception as e:                                       # např. chybí soubor s promptem
        log.warning("PROMPTY výchozí %s nejde načíst: %s", key, e)
        dflt = ""
    return {"key": key, "section": entry["section"], "title": entry["title"], "where": entry["where"],
            "what": entry["what"], "tips": entry.get("tips", ""), "test": entry.get("test"),
            "page": entry.get("page"), "json": bool(entry.get("json")), "placeholders": list(entry.get("fmt") or ()),
            "default": dflt, "current": custom or dflt, "source": "app" if custom else "default",
            "updated": rec.get("updated"), "updated_by": rec.get("updated_by"), "note": rec.get("note"),
            "previous": rec.get("previous") or []}


def describe() -> dict:
    _load_saved()
    items = [describe_one(p["key"]) for p in PROMPTS]
    return {"sections": [dict(s, prompts=[i for i in items if i["section"] == s["id"]]) for s in SECTIONS],
            "max_chars": MAX_CHARS, "storage": "memory" if _memory_only else "blob", "load_error": _load_error,
            "prompt_file": str(cfg.PROMPT_FILE)}


# =============================================================================
# Návrhy správcům
# =============================================================================

PROPOSAL_ID = re.compile(r"^[0-9]{8}T[0-9]{6}-[a-f0-9]{8}$")
STATUSES = ("new", "accepted", "rejected")


def _proposal_blob(pid: str) -> str:
    return f"{PROPOSALS_PREFIX}{pid}.json"


def _store_proposal(p: dict) -> None:
    if _memory_only:
        _mem_proposals[p["id"]] = p
        return
    az.ensure_container(cfg.SETTINGS_CONTAINER)
    az.upload_blob(_proposal_blob(p["id"]), json.dumps(p, ensure_ascii=False, indent=1).encode("utf-8"),
                   "application/json", container=cfg.SETTINGS_CONTAINER)


def _read_proposal(pid: str) -> dict | None:
    if not PROPOSAL_ID.match(pid or ""):
        return None
    if _memory_only:
        return _mem_proposals.get(pid)
    try:
        return json.loads(az.download_blob(_proposal_blob(pid), container=cfg.SETTINGS_CONTAINER)[0].decode("utf-8"))
    except Exception as e:
        if getattr(e, "status", None) == 404:
            return None
        raise


def propose(key: str, text: str, message: str, reason: str, user: str | None, user_key: str | None) -> dict:
    """Návrh běžného uživatele správcům: upravený text + zpráva + zdůvodnění, proč je lepší."""
    entry = BY_KEY.get(key)
    if not entry:
        raise KeyError(key)
    text = _validate(entry, text)
    message, reason = (message or "").strip(), (reason or "").strip()
    if not reason:
        raise ValueError("Napište, proč si myslíte, že je upravený prompt lepší.")
    if len(message) > MAX_MESSAGE or len(reason) > MAX_MESSAGE:
        raise ValueError(f"Zpráva i zdůvodnění mohou mít nejvýš {MAX_MESSAGE} znaků.")
    if text == get_saved_or_default(key):
        raise ValueError("Navržený text je stejný jako platný prompt – nejdřív ho upravte.")
    now = datetime.now(timezone.utc)
    p = {"id": now.strftime("%Y%m%dT%H%M%S") + "-" + secrets.token_hex(4), "key": key, "title": entry["title"],
         "text": text, "based_on": get_saved_or_default(key), "message": message, "reason": reason,
         "user": user, "user_key": user_key, "created": now.isoformat(timespec="seconds"), "status": "new"}
    _store_proposal(p)
    log.info("PROMPTY návrh %s k %s od %s", p["id"], key, user or "?")
    return public(p)


def get_saved_or_default(key: str) -> str:
    """Platné znění pro všechny (bez osobního testu)."""
    saved = ((_load_saved().get(key) or {}).get("text") or "").strip()
    return saved or default(key)


def public(p: dict) -> dict:
    """Návrh pro API – bez interního klíče uživatele (object ID / ID prohlížeče)."""
    return {k: v for k, v in p.items() if k != "user_key"}


def proposals(user_key: str | None = None) -> list[dict]:
    """Návrhy od nejnovějších. user_key = jen návrhy tohoto uživatele (běžný uživatel vidí jen svoje)."""
    if _memory_only:
        items = list(_mem_proposals.values())
    else:
        names = sorted((b["name"] for b in az.list_blob_items(PROPOSALS_PREFIX, container=cfg.SETTINGS_CONTAINER)
                        if b["name"].endswith(".json")), reverse=True)[:MAX_PROPOSALS_LIST]
        items = []
        for name in names:
            try:
                items.append(json.loads(az.download_blob(name, container=cfg.SETTINGS_CONTAINER)[0].decode("utf-8")))
            except Exception as e:
                log.warning("PROMPTY návrh %s nejde načíst: %s", name, e)
    if user_key is not None:
        items = [p for p in items if p.get("user_key") == user_key]
    return [public(p) for p in sorted(items, key=lambda p: p.get("created") or "", reverse=True)]


def decide(pid: str, status: str, note: str | None, apply: bool, user: str | None) -> dict:
    """Admin návrh přijme (apply = rovnou uložit prompt pro všechny) nebo zamítne."""
    if status not in ("accepted", "rejected"):
        raise ValueError("Stav musí být accepted nebo rejected.")
    p = _read_proposal(pid)
    if not p:
        raise KeyError(pid)
    if apply and status == "accepted":
        save(p["key"], p["text"], user=user, note=f"návrh {p.get('user') or ''} ({pid})".strip())
    p.update(status=status, decided=_now(), decided_by=user, admin_note=(note or "").strip()[:MAX_MESSAGE],
             applied=bool(apply and status == "accepted"))
    _store_proposal(p)
    log.info("PROMPTY návrh %s → %s (%s)%s", pid, status, user or "?", ", použit" if p["applied"] else "")
    return public(p)
