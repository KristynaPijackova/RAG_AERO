"""
Parametry RAG aplikace na jednom místě.

Každou hodnotu jde přepsat env proměnnou (v Container App, nebo lokálně před spuštěním ./rag.ps1),
takže se na workshopu ladí bez změny kódu. Hodnoty z API (frontend, skripty) mají přednost.
Přehled všech parametrů a jejich vlivu: docs/TECHNICKY_PRUVODCE.md.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, default))
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return default


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() not in ("0", "false", "no", "ne", "off", "")


# --- Extrakce textu --------------------------------------------------------------
# basic    = pypdf / python-docx (zdarma, rychlé, skeny neumí)
# cu       = Azure Content Understanding prebuilt-layout → Markdown (OCR, tabulky, nadpisy z PDF; 4,56 € / 1 000
#            stran, DOCX ~0,01 €; tabulky lépe než DI – eval/pdf_extrakce/Verdikt_DI_vs_CU.md). Viz app/cu.py.
# docintel = Azure Document Intelligence Layout → Markdown (původní varianta, 9,12 € / 1 000 stran)
# auto     = basic; skeny a obrázky přes CU (když není nastavený, přes Document Intelligence)
# 📖 https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/prebuilt-analyzers
# 📖 https://learn.microsoft.com/azure/ai-services/document-intelligence/prebuilt/layout
EXTRACTORS = ("basic", "cu", "docintel", "auto")
EXTRACTOR = os.getenv("RAG_EXTRACTOR", "auto")

# --- Chunking --------------------------------------------------------------------
# WORKSHOP: strategie a velikost úseků. Popis strategií: app/chunkers.py
# 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase
CHUNK_STRATEGIES = ("fixed", "tokens", "sentences", "recursive", "headings", "semantic", "parent_child",
                    "structure", "structure_parent", "hierarchical", "propositions")
# Výchozí structure_parent: malé úseky po článcích pro hledání, model dostane celý článek. Benchmark
# (eval/chunk_benchmark.py): stejná nebo vyšší úplnost odpovědí než fixed-2000 při ~1/3 tokenů kontextu.
# Dokument bez číslovaných článků se dělí po odstavcích (rodič = okno ≤ PARENT_MAX_CHARS kolem úseku).
CHUNK_STRATEGY = os.getenv("RAG_CHUNK_STRATEGY", "structure_parent")
CHUNK_CHARS = _int("RAG_CHUNK_CHARS", 2000)        # ~500 tokenů
CHUNK_OVERLAP = _int("RAG_CHUNK_OVERLAP", 300)
MIN_CHUNK_CHARS = 30                                # kratší úseky (prázdné stránky) se zahodí
# Strategie "tokens": Microsoft doporučuje začít s 512 tokeny a 25% překryvem
# 📖 https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents#content-overlap-considerations
CHUNK_TOKENS = _int("RAG_CHUNK_TOKENS", 512)
CHUNK_TOKEN_OVERLAP = _int("RAG_CHUNK_TOKEN_OVERLAP", 128)
# Strategie podle článků: překryv jen UVNITŘ dlouhého článku rozděleného na víc úseků (poslední celé věty
# předchozího úseku). Mezi články se nepřekrývá – článek je samostatný celek a nadpis má každý úsek.
STRUCTURE_OVERLAP = _int("RAG_STRUCTURE_OVERLAP", 200)
# Vyčištění PDF: řádky, které se opakují na ≥ 60 % stran (hlavička, patička, „Str. 3 z 7“), se ponechají
# jen při prvním výskytu; řádky obsahu („IV Předmět ........ 5“) se vynechají.
STRIP_REPEATED = _bool("RAG_STRIP_REPEATED", True)
TOKEN_ENCODING = os.getenv("RAG_TOKEN_ENCODING", "cl100k_base")   # tokenizér text-embedding-3-*
# Strategie "semantic": řez tam, kde je skok podobnosti v horních (100 − P) %
SEMANTIC_PERCENTILE = _int("RAG_SEMANTIC_PERCENTILE", 90)
SEMANTIC_MAX_SENTENCES = _int("RAG_SEMANTIC_MAX_SENTENCES", 1500)
# Strategie "parent_child": kolik znaků nadřazené sekce se uloží a pošle modelu
PARENT_MAX_CHARS = _int("RAG_PARENT_MAX_CHARS", 6000)
# Strategie "propositions": nejvýš tolik sekcí na dokument (1 volání chat modelu na sekci)
PROPOSITION_MAX_SECTIONS = _int("RAG_PROPOSITION_MAX_SECTIONS", 200)

# --- Obohacení úseků -------------------------------------------------------------
# none | title (název dokumentu + nadpisy) | llm (model doplní kontext k úseku, dražší)
# 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-enrichment-phase
ENRICH_MODES = ("none", "title", "llm")
ENRICH = os.getenv("RAG_ENRICH", "title")
ENRICH_MAX_CHUNKS = _int("RAG_ENRICH_MAX_CHUNKS", 300)

# --- Zápis do indexu za provozu (rag.ingest / rag.reindex_all) ---------------------
# Dokument se nejdřív celý připraví (úseky + embeddingy) a pak se vymění najednou: nové úseky (stejná id
# se přepíšou na místě) i smazání starých jedním požadavkem (rag._write_document). Přeindexování jde
# dokument po dokumentu, index se nemaže; RAG_REINDEX_PAUSE = pauza (s) mezi dokumenty,
# aby přeindexování nebralo kapacitu AI Search / OpenAI uživatelům.
REINDEX_PAUSE = max(0.0, _float("RAG_REINDEX_PAUSE", 0.5))

# --- Metadata z úvodní strany (karta dokumentu, app/doc_meta.py) ------------------
# none  – nic | rules – regulární výrazy („Číslo směrnice:“, „Garant:“, „Účinnost“, „Účel“…), zdarma
# llm   – chat model vyplní kartu (číslo, název, o čem dokument je, rozsah, garant, účinnost, klíčová slova);
#         1 volání na dokument, výsledek se ukládá do _rag-meta/ v úložišti a při přeindexování se znovu nepočítá
DOC_META_MODES = ("none", "rules", "llm")
DOC_META = os.getenv("RAG_DOC_META", "llm")
DOC_META_CHARS = _int("RAG_DOC_META_CHARS", 6000)   # kolik znaků od začátku dokumentu se čte (titulní strana + úvod)
# Karta dokumentu jako samostatný úsek v indexu (najde se na „která směrnice řeší…“, hledání na /dokumenty)
DOC_CARD = _bool("RAG_DOC_CARD", True)
# Zkratky (součást karty): oddíl „Zkratky / Pojmy a zkratky“ se hledá v prvních ABBR_CHARS znacích dokumentu,
# definice „plný název (ZKR)“ v celém textu. Slovník všech dokumentů pak:
#   ABBR_EXPAND  – k dotazu připíše význam zkratek, které v něm jsou („SeMS“ → „SeMS (Security Management System)“),
#                  takže fulltext najde i úseky s plným zněním a naopak (bez volání modelu)
#   ABBR_CONTEXT – k úsekům se zkratkou přidá při indexaci její význam do kontextu (embedding + fulltext)
#   ABBR_PROMPT  – model dostane k úryvkům seznam v nich použitých zkratek s významem
ABBR_CHARS = _int("RAG_ABBR_CHARS", 20000)
# Režim llm: oddíl zkratek (od nadpisu po další nadpis) dostane model celý navíc k úvodní části – nejvýš tolik znaků
ABBR_LLM_CHARS = _int("RAG_ABBR_LLM_CHARS", 12000)
ABBR_EXPAND = _bool("RAG_ABBR_EXPAND", True)
ABBR_CONTEXT = _bool("RAG_ABBR_CONTEXT", True)
ABBR_PROMPT = _bool("RAG_ABBR_PROMPT", True)
ABBR_TTL = _int("RAG_ABBR_TTL", 300)                # jak dlouho (s) se drží slovník zkratek z karet v paměti

# --- Vyhledávání -----------------------------------------------------------------
# WORKSHOP: způsob vyhledávání a počet úryvků, které dostane model.
# 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval
SEARCH_MODES = ("keyword", "vector", "hybrid", "hybrid_semantic")
SEARCH_MODE = os.getenv("RAG_SEARCH_MODE", "hybrid_semantic")
TOP_K = _int("RAG_TOP_K", 5)
VECTOR_K = _int("RAG_VECTOR_K", 30)                 # kandidáti z vektorového hledání pro hybrid
EMBEDDING_DIMENSIONS = _int("RAG_EMBEDDING_DIMENSIONS", 3072)   # text-embedding-3-large
# Váha vektorové části v hybridu (RRF). 1 = rovnocenné s fulltextem, 2 = vektor dvakrát důležitější.
# 📖 https://learn.microsoft.com/azure/search/vector-search-how-to-query#vector-weighting
VECTOR_WEIGHT = _float("RAG_VECTOR_WEIGHT", 1.0)
# Minimální skóre semantic rerankeru (0–4). Slabší úryvky model nedostane. 0 = vypnuto.
# 📖 https://learn.microsoft.com/azure/search/semantic-search-overview#how-results-are-scored
MIN_RERANKER_SCORE = _float("RAG_MIN_RERANKER_SCORE", 0.0)
# Odmítnutí otázek mimo téma: když nejlepší úsek nemá semantické skóre aspoň tohoto prahu, bot nevolá model
# a odpoví, že na otázku nemůže odpovědět. Změřeno na indexu: nesouvisející otázky 1,4–1,8, související 2,4–3,0.
# 0 = vypnuto.
REFUSE_BELOW = _float("RAG_REFUSE_BELOW", 2.0)
# Přeformulování dotazu: off | llm (samostatná otázka z konverzace) | multi (víc variant + RRF)
# Navazující otázky v konverzaci (app/rag.py: interpret_question):
#   auto  – malý model (AZURE_OPENAI_REWRITE_DEPLOYMENT, jinak hodnoticí) rozhodne, jestli otázka navazuje;
#           jen pak ji přepíše na samostatný dotaz. Bez historie se model nevolá. (výchozí)
#   off   – bez modelu: předchozí otázka se přidá jen u zjevně navazujících otázek (krátké, „A …“, zájmena)
#   llm   – model otázku přepíše vždy (i nové téma)
#   multi – víc formulací + RRF
QUERY_REWRITE_MODES = ("auto", "off", "llm", "multi")
QUERY_REWRITE = os.getenv("RAG_QUERY_REWRITE", "auto")
# Úprava dotazu na klíčová slova (app/rag.py: optimize_query) – nezávisle na tom, jestli otázka navazuje:
# malý model opraví překlepy, rozepíše zkratky a doplní úřední výrazy / synonyma. Výsledek jde jen do fulltextu
# (BM25); vektor a semantic reranker dál dostávají celou otázku (po případném doplnění z konverzace).
# Jedno volání modelu navíc u každé otázky. Nepoužije se u „víc variant + RRF“ (ty si formulace tvoří samy).
QUERY_OPTIMIZE = _bool("RAG_QUERY_OPTIMIZE", True)    # výchozí zapnuto
# U navazující otázky přimíchat úryvky z předpisů, které citovala předchozí odpověď
FOLLOWUP_PREV_SOURCES = _bool("RAG_FOLLOWUP_PREV_SOURCES", True)
MULTI_QUERY_COUNT = _int("RAG_MULTI_QUERY_COUNT", 3)
RRF_K = _int("RAG_RRF_K", 60)                       # konstanta RRF (jako v AI Search)
# Sledování odkazů: když nalezený úsek odkazuje na jinou část téže směrnice („podle § 6“, „viz článek 8“),
# dohledá se a přidá do kontextu. Funguje se strategiemi structure* (úseky začínají nadpisem).
EXPAND_REFS = _bool("RAG_EXPAND_REFS", True)    # bez odkazů strukturní strategie ztrácí na výjimkách
EXPAND_MAX_REFS = _int("RAG_EXPAND_MAX_REFS", 2)
# Sousední úseky: ke každému z prvních NEIGHBORS_TOP nalezených úseků přidat N předchozích a N následujících
# úseků téhož dokumentu (text uříznutý na hranici úseku). 0 = vypnuto.
NEIGHBORS = _int("RAG_NEIGHBORS", 0)
NEIGHBORS_TOP = _int("RAG_NEIGHBORS_TOP", 3)
# LLM rerank: vyhledá se širší výběr kandidátů, chat model je ohodnotí 0–3 podle toho, zda odpovídají na
# otázku, a ponechá se top_k nejlepších se skóre ≥ LLM_RERANK_MIN (0 = nesouvisí → vyřadit).
# Cena: 1 volání chat modelu na otázku (~15 úryvků × 900 znaků na vstupu).
# 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval#choose-your-search-approach
LLM_RERANK = _bool("RAG_LLM_RERANK", False)
LLM_RERANK_CANDIDATES = _int("RAG_LLM_RERANK_CANDIDATES", 15)
LLM_RERANK_MIN = _int("RAG_LLM_RERANK_MIN", 1)
LLM_RERANK_CHARS = _int("RAG_LLM_RERANK_CHARS", 900)
# Průchod celým dokumentem („Ptát se jen v tomto dokumentu“, app/rag.py: doc_scan):
#   auto – když je hledání omezené na jeden dokument a jeho úseky se vejdou do rozpočtu, model projde VŠECHNY
#          úseky (bez vyhledávání), vytáhne ty, které k otázce patří, a z nich se odpoví. Velký dokument se
#          rozdělí na dávky (každá = 1 volání, běží paralelně); když by dávek bylo víc než DOC_SCAN_MAX_CALLS,
#          použije se běžné vyhledávání.
#   off  – vždy běžné vyhledávání s filtrem na dokument
# Proč: vyhledávání vrátí top k – u otázek typu „vyjmenuj všechny lhůty v této směrnici“ něco vynechá.
DOC_SCAN_MODES = ("auto", "off")
DOC_SCAN = os.getenv("RAG_DOC_SCAN", "auto")
DOC_SCAN_BATCH_TOKENS = _int("RAG_DOC_SCAN_BATCH_TOKENS", 100_000)   # vstup jednoho extrakčního volání (gpt-5.1: 272k)
DOC_SCAN_MAX_CALLS = _int("RAG_DOC_SCAN_MAX_CALLS", 4)                # víc dávek → běžné vyhledávání
DOC_SCAN_MIN_SCORE = _int("RAG_DOC_SCAN_MIN_SCORE", 2)                # 3 = přímá odpověď, 2 = část/podmínka, 1 = téma
DOC_SCAN_ANSWER_TOKENS = _int("RAG_DOC_SCAN_ANSWER_TOKENS", 30_000)   # kolik vytažených úseků dostane odpovídající model
DOC_SCAN_PARALLEL = _int("RAG_DOC_SCAN_PARALLEL", 4)
# Dohledání okolí (app/rag.py: explore) – po vyhledání (a po LLM rerank):
#   off – nic
#   cut – úsek, který vypadá useknutý (končí dvojtečkou/čárkou/uprostřed věty, začíná malým písmenem), se doplní
#         o další/předchozí úsek; pokračuje se, dokud je i soused useknutý (bez modelu, 1 dotaz do indexu na krok)
#   llm – cut + model posoudí, jestli úryvky stačí. Když je úryvek useknutý → okolní úseky; když je dokument
#         správný, ale úryvek o něčem podobném (parkoviště SEVER místo JIH) → dohledá se v tomtéž dokumentu
#         (malý dokument se projde celý, jinak hledání s filtrem). Max EXPLORE_ROUNDS kol, 1 volání modelu na kolo.
EXPLORE_MODES = ("off", "cut", "llm")
EXPLORE = os.getenv("RAG_EXPLORE", "llm")
EXPLORE_TOP = _int("RAG_EXPLORE_TOP", 3)                 # u kolika prvních úseků hledat useknutí
EXPLORE_MAX_STEPS = _int("RAG_EXPLORE_MAX_STEPS", 2)     # kolik úseků daleko jít jedním směrem
EXPLORE_MAX_EXTRA = _int("RAG_EXPLORE_MAX_EXTRA", 8)     # nejvýš přidaných úseků celkem
EXPLORE_ROUNDS = _int("RAG_EXPLORE_ROUNDS", 2)           # kol posouzení modelem (llm)
EXPLORE_MAX_DOCS = _int("RAG_EXPLORE_MAX_DOCS", 2)       # v kolika dokumentech dohledávat „jinde v dokumentu“
EXPLORE_SCAN_CALLS = _int("RAG_EXPLORE_SCAN_CALLS", 1)   # dokument projít celý, vejde-li se do N volání (0 = jen hledat)
# Hloubka hledání – předvolba pro chat (přepínač ⚡ Rychlé / 🔬 Důkladné vedle pole pro otázku):
#   fast     – bez smyček a bez volání modelu navíc: běžné vyhledávání, jen useknutý úsek se levně doplní
#              o pokračování (RAG_FAST_EXPLORE, výchozí cut); jeden dokument se neprochází celý
#   thorough – dohledání okolí s posouzením modelem (RAG_EXPLORE) a průchod celým dokumentem (RAG_DOC_SCAN)
# Výslovně zadané explore / doc_scan (API, Pokročilé nastavení, CLI) mají před předvolbou přednost.
DEPTH_MODES = ("fast", "thorough")
DEPTH = os.getenv("RAG_DEPTH", "thorough")
FAST_EXPLORE = os.getenv("RAG_FAST_EXPLORE", "cut")
if DEPTH not in DEPTH_MODES:
    raise ValueError(f"RAG_DEPTH musí být jedno z {DEPTH_MODES}, ne {DEPTH!r}")


def depth_preset(depth: str | None) -> dict:
    """{"explore", "doc_scan"} pro danou hloubku hledání."""
    depth = depth or DEPTH
    if depth not in DEPTH_MODES:
        raise ValueError(f"Neznámá hloubka hledání: {depth} (povolené: {', '.join(DEPTH_MODES)})")
    if depth == "fast":
        return {"explore": FAST_EXPLORE if FAST_EXPLORE in ("off", "cut") else "cut", "doc_scan": "off"}
    return {"explore": EXPLORE, "doc_scan": DOC_SCAN}


if EXPLORE not in EXPLORE_MODES:
    raise ValueError(f"RAG_EXPLORE musí být jedno z {EXPLORE_MODES}, ne {EXPLORE!r}")
if DOC_SCAN not in DOC_SCAN_MODES:
    raise ValueError(f"RAG_DOC_SCAN musí být jedno z {DOC_SCAN_MODES}, ne {DOC_SCAN!r}")
# Kontrola odpovědi po vygenerování: ověří, že tvrzení mají oporu v úryvcích a citace [n] sedí.
#   off  – bez kontroly
#   flag – odpověď zůstane, pod ní „✓ ověřeno“ nebo „⚠ N tvrzení bez opory“ (1 volání modelu navíc)
#   fix  – navíc model odstraní/opraví tvrzení bez opory, původní znění zůstane v detailu (až 2 volání)
# 📖 https://learn.microsoft.com/azure/ai-foundry/concepts/evaluation-evaluators/rag-evaluators#groundedness
ANSWER_CHECK_MODES = ("off", "flag", "fix")
ANSWER_CHECK = os.getenv("RAG_ANSWER_CHECK", "off")
# Nahrazené a zatím neúčinné předpisy (app/validity.py – z karet dokumentů: „nahrazuje“, řada revizí, účinnost od)
#   warn – úryvky zůstanou, model i uživatel uvidí „⚠ NAHRAZENO předpisem …“ (výchozí)
#   hide – nahrazené předpisy se nevyhledávají (kromě „Ptát se jen v tomto dokumentu“); zatím neúčinné se označí
#   off  – bez kontroly platnosti
SUPERSEDED_MODES = ("warn", "hide", "off")
SUPERSEDED = os.getenv("RAG_SUPERSEDED", "warn")
if SUPERSEDED not in SUPERSEDED_MODES:
    raise ValueError(f"RAG_SUPERSEDED musí být jedno z {SUPERSEDED_MODES}, ne {SUPERSEDED!r}")
VALIDITY_TTL = _int("RAG_VALIDITY_TTL", 300)       # jak dlouho (s) držet spočítanou platnost v paměti
# Historie konverzací (app/history.py): Cosmos DB, když je nastavený endpoint, jinak jen v paměti aplikace
COSMOS_ENDPOINT = os.getenv("AZURE_COSMOS_ENDPOINT", "").strip()
COSMOS_DATABASE = os.getenv("AZURE_COSMOS_DATABASE", "rag")
COSMOS_CONTAINER = os.getenv("AZURE_COSMOS_CONTAINER", "conversations")

# Evaluace podle testovacích scénářů (app/evaluation.py, stránka /evaluace)
EVAL_CONTAINER = os.getenv("RAG_EVAL_CONTAINER", "evaluace")          # sady (XLSX) a výsledky běhů v Blob Storage
EVAL_JOB_ID = os.getenv("RAG_EVAL_JOB_ID", "").strip()               # Container Apps Job; prázdné = běh ve vlákně aplikace
EVAL_PASS_COVERAGE = _float("RAG_EVAL_PASS_COVERAGE", 0.8)          # „správně“: pokrytí osnovy aspoň…
EVAL_PARTIAL_COVERAGE = _float("RAG_EVAL_PARTIAL_COVERAGE", 0.5)    # „částečně“: pokrytí aspoň…
EVAL_MIN_GROUNDED = _int("RAG_EVAL_MIN_GROUNDED", 4)                # „správně“: podloženost aspoň (1–5)
EVAL_CONTEXT_CHARS = _int("RAG_EVAL_CONTEXT_CHARS", 30000)          # kolik úryvků dostane hodnoticí model
if ANSWER_CHECK not in ANSWER_CHECK_MODES:
    raise ValueError(f"RAG_ANSWER_CHECK musí být jedno z {ANSWER_CHECK_MODES}, ne {ANSWER_CHECK!r}")
# Strategie parent_child: posílat modelu celou nadřazenou sekci místo malého úseku
USE_PARENT = _bool("RAG_USE_PARENT", True)

# --- Generování odpovědi ---------------------------------------------------------
HISTORY_MESSAGES = _int("RAG_HISTORY_MESSAGES", 6)  # kolik předchozích zpráv konverzace posíláme
# Návrhy navazujících otázek pod odpovědí (rag.suggest_followups): malý model (AZURE_OPENAI_REWRITE_DEPLOYMENT,
# jinak hodnoticí) navrhne z otázky a nalezených úryvků otázky, na které úryvky odpovídají. Běží souběžně
# s generováním odpovědi, takže ji skoro nezdrží. 0 = vypnuto. Evaluace je nevolá.
FOLLOWUPS = _int("RAG_FOLLOWUPS", 3)
FOLLOWUPS_CHARS = _int("RAG_FOLLOWUPS_CHARS", 700)      # kolik znaků z každého úryvku (nejvýš 8 úryvků) model dostane
FOLLOWUPS_TIMEOUT = _float("RAG_FOLLOWUPS_TIMEOUT", 20.0)  # déle se po dokončení odpovědi nečeká
MAX_COMPLETION_TOKENS = _int("RAG_MAX_COMPLETION_TOKENS", 4000)
PROMPT_FILE = Path(os.getenv("RAG_PROMPT_FILE", str(Path(__file__).parent / "prompts" / "system.md")))


def system_prompt() -> str:
    """Systémový prompt se čte při každém dotazu: prompt uložený adminem v aplikaci (stránka /prompty,
    app/prompty.py; v chatu i osobní test uživatele), jinak soubor PROMPT_FILE. Změna platí hned."""
    # WORKSHOP: prompt se ladí v aplikaci (Nastavení) nebo v app/prompts/system.md (tón, jazyk, „nevím“ místo vymýšlení)
    # 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-prompt-engineering
    from . import prompty                  # až tady – prompty importuje config
    return prompty.get("system")


# Ceník pro odhad nákladů ve statistikách (stránka /statistiky): USD za 1 milion tokenů [vstup, výstup] podle názvu
# nasazení. Klíč stačí jako začátek názvu (gpt-5.1 pokryje gpt-5.1-chat). Výchozí hodnoty jsou orientační ceníkové
# ceny Azure OpenAI Global Standard – ověřte v https://azure.microsoft.com/pricing/details/cognitive-services/openai-service/
# Pořadí platnosti: tyto výchozí hodnoty < proměnná RAG_PRICES (JSON, např. {"gpt-5.1": [1.25, 10]}) < ceník uložený
# adminem na stránce /statistiky (Blob Storage, viz app/cenik.py – tam jsou i funkce price a cost_usd).
DEFAULT_PRICES: dict[str, list[float]] = {
    "gpt-5.1": [1.25, 10.0], "gpt-5-mini": [0.25, 2.0], "gpt-5-nano": [0.05, 0.4], "gpt-5": [1.25, 10.0],
    "gpt-4.1-mini": [0.4, 1.6], "gpt-4.1-nano": [0.1, 0.4], "gpt-4.1": [2.0, 8.0],
    "gpt-4o-mini": [0.15, 0.6], "gpt-4o": [2.5, 10.0],
    "text-embedding-3-large": [0.13, 0.0], "text-embedding-3-small": [0.02, 0.0],
}
ENV_PRICES: dict[str, list[float]] = {}
try:
    ENV_PRICES = {str(k): [float(v[0]), float(v[1])] for k, v in json.loads(os.getenv("RAG_PRICES") or "{}").items()}
except (ValueError, TypeError, AttributeError, IndexError, KeyError):
    logging.getLogger("rag").warning("RAG_PRICES není platný JSON {model: [vstup, výstup]}, používám výchozí ceník")
try:
    USD_CZK = float(os.getenv("RAG_USD_CZK", "23"))  # kurz pro zobrazení ceny v Kč (orientačně); admin ho může přepsat
except ValueError:
    USD_CZK = 23.0
SETTINGS_CONTAINER = os.getenv("RAG_SETTINGS_CONTAINER", "") or EVAL_CONTAINER   # nastavení z aplikace (ceník)


def as_dict() -> dict:
    """Aktuální výchozí hodnoty – pro /api/config a výpis ve skriptech."""
    return {
        "extractor": EXTRACTOR, "extractors": list(EXTRACTORS),
        "chunk_strategy": CHUNK_STRATEGY, "chunk_strategies": list(CHUNK_STRATEGIES),
        "chunk_chars": CHUNK_CHARS, "chunk_overlap": CHUNK_OVERLAP,
        "chunk_tokens": CHUNK_TOKENS, "chunk_token_overlap": CHUNK_TOKEN_OVERLAP,
        "semantic_percentile": SEMANTIC_PERCENTILE, "parent_max_chars": PARENT_MAX_CHARS,
        "enrich": ENRICH, "enrich_modes": list(ENRICH_MODES),
        "doc_meta": DOC_META, "doc_meta_modes": list(DOC_META_MODES), "doc_card": DOC_CARD,
        "search_mode": SEARCH_MODE, "search_modes": list(SEARCH_MODES),
        "top_k": TOP_K, "vector_k": VECTOR_K, "vector_weight": VECTOR_WEIGHT,
        "min_reranker_score": MIN_RERANKER_SCORE,
        "query_rewrite": QUERY_REWRITE, "query_rewrite_modes": list(QUERY_REWRITE_MODES), "query_optimize": QUERY_OPTIMIZE,
        "multi_query_count": MULTI_QUERY_COUNT, "use_parent": USE_PARENT,
        "expand_refs": EXPAND_REFS, "expand_max_refs": EXPAND_MAX_REFS,
        "neighbors": NEIGHBORS, "neighbors_top": NEIGHBORS_TOP,
        "llm_rerank": LLM_RERANK, "llm_rerank_candidates": LLM_RERANK_CANDIDATES, "llm_rerank_min": LLM_RERANK_MIN,
        "answer_check": ANSWER_CHECK, "answer_check_modes": list(ANSWER_CHECK_MODES),
        "superseded": SUPERSEDED, "superseded_modes": list(SUPERSEDED_MODES),
        "doc_scan": DOC_SCAN, "doc_scan_batch_tokens": DOC_SCAN_BATCH_TOKENS,
        "doc_scan_max_calls": DOC_SCAN_MAX_CALLS, "doc_scan_min_score": DOC_SCAN_MIN_SCORE,
        "depth": DEPTH, "depth_modes": list(DEPTH_MODES),
        "explore": EXPLORE, "explore_modes": list(EXPLORE_MODES), "explore_rounds": EXPLORE_ROUNDS,
        "explore_max_extra": EXPLORE_MAX_EXTRA,
        "followups": FOLLOWUPS,
        "history_messages": HISTORY_MESSAGES, "history_backend": "cosmos" if COSMOS_ENDPOINT else "memory",
        "prompt_file": str(PROMPT_FILE),
    }
