"""
Parametry RAG aplikace na jednom místě.

Každou hodnotu jde přepsat env proměnnou (v Container App, nebo lokálně před spuštěním ./rag.ps1),
takže se na workshopu ladí bez změny kódu. Hodnoty z API (frontend, skripty) mají přednost.
Přehled všech parametrů a jejich vlivu: docs/TECHNICKY_PRUVODCE.md.
"""
from __future__ import annotations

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
# docintel = Azure Document Intelligence Layout → Markdown (OCR, tabulky, nadpisy z PDF)
# auto     = basic, a Document Intelligence jen když basic nenajde žádný text (sken)
# 📖 https://learn.microsoft.com/azure/ai-services/document-intelligence/prebuilt/layout
EXTRACTORS = ("basic", "docintel", "auto")
EXTRACTOR = os.getenv("RAG_EXTRACTOR", "auto")

# --- Chunking --------------------------------------------------------------------
# WORKSHOP: strategie a velikost úseků. Popis strategií: app/chunkers.py
# 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase
CHUNK_STRATEGIES = ("fixed", "tokens", "sentences", "recursive", "headings", "semantic", "parent_child",
                    "structure", "structure_parent", "hierarchical", "propositions")
CHUNK_STRATEGY = os.getenv("RAG_CHUNK_STRATEGY", "fixed")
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
# Přeformulování dotazu: off | llm (samostatná otázka z konverzace) | multi (víc variant + RRF)
# Navazující otázky v konverzaci (app/rag.py: interpret_question):
#   auto  – malý model (AZURE_OPENAI_REWRITE_DEPLOYMENT, jinak hodnoticí) rozhodne, jestli otázka navazuje;
#           jen pak ji přepíše na samostatný dotaz. Bez historie se model nevolá. (výchozí)
#   off   – bez modelu: předchozí otázka se přidá jen u zjevně navazujících otázek (krátké, „A …“, zájmena)
#   llm   – model otázku přepíše vždy (i nové téma)
#   multi – víc formulací + RRF
QUERY_REWRITE_MODES = ("auto", "off", "llm", "multi")
QUERY_REWRITE = os.getenv("RAG_QUERY_REWRITE", "auto")
# U navazující otázky přimíchat úryvky z předpisů, které citovala předchozí odpověď
FOLLOWUP_PREV_SOURCES = _bool("RAG_FOLLOWUP_PREV_SOURCES", True)
MULTI_QUERY_COUNT = _int("RAG_MULTI_QUERY_COUNT", 3)
RRF_K = _int("RAG_RRF_K", 60)                       # konstanta RRF (jako v AI Search)
# Sledování odkazů: když nalezený úsek odkazuje na jinou část téže směrnice („podle § 6“, „viz článek 8“),
# dohledá se a přidá do kontextu. Funguje se strategiemi structure* (úseky začínají nadpisem).
EXPAND_REFS = _bool("RAG_EXPAND_REFS", False)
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
# Kontrola odpovědi po vygenerování: ověří, že tvrzení mají oporu v úryvcích a citace [n] sedí.
#   off  – bez kontroly
#   flag – odpověď zůstane, pod ní „✓ ověřeno“ nebo „⚠ N tvrzení bez opory“ (1 volání modelu navíc)
#   fix  – navíc model odstraní/opraví tvrzení bez opory, původní znění zůstane v detailu (až 2 volání)
# 📖 https://learn.microsoft.com/azure/ai-foundry/concepts/evaluation-evaluators/rag-evaluators#groundedness
ANSWER_CHECK_MODES = ("off", "flag", "fix")
ANSWER_CHECK = os.getenv("RAG_ANSWER_CHECK", "off")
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
MAX_COMPLETION_TOKENS = _int("RAG_MAX_COMPLETION_TOKENS", 4000)
PROMPT_FILE = Path(os.getenv("RAG_PROMPT_FILE", str(Path(__file__).parent / "prompts" / "system.md")))


def system_prompt() -> str:
    """Systémový prompt se čte při každém dotazu, takže změna souboru platí hned."""
    # WORKSHOP: prompt se ladí v app/prompts/system.md (tón, jazyk, „nevím“ místo vymýšlení)
    # 📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-prompt-engineering
    return PROMPT_FILE.read_text(encoding="utf-8").strip()


def as_dict() -> dict:
    """Aktuální výchozí hodnoty – pro /api/config a výpis ve skriptech."""
    return {
        "extractor": EXTRACTOR, "extractors": list(EXTRACTORS),
        "chunk_strategy": CHUNK_STRATEGY, "chunk_strategies": list(CHUNK_STRATEGIES),
        "chunk_chars": CHUNK_CHARS, "chunk_overlap": CHUNK_OVERLAP,
        "chunk_tokens": CHUNK_TOKENS, "chunk_token_overlap": CHUNK_TOKEN_OVERLAP,
        "semantic_percentile": SEMANTIC_PERCENTILE, "parent_max_chars": PARENT_MAX_CHARS,
        "enrich": ENRICH, "enrich_modes": list(ENRICH_MODES),
        "search_mode": SEARCH_MODE, "search_modes": list(SEARCH_MODES),
        "top_k": TOP_K, "vector_k": VECTOR_K, "vector_weight": VECTOR_WEIGHT,
        "min_reranker_score": MIN_RERANKER_SCORE,
        "query_rewrite": QUERY_REWRITE, "query_rewrite_modes": list(QUERY_REWRITE_MODES),
        "multi_query_count": MULTI_QUERY_COUNT, "use_parent": USE_PARENT,
        "expand_refs": EXPAND_REFS, "expand_max_refs": EXPAND_MAX_REFS,
        "neighbors": NEIGHBORS, "neighbors_top": NEIGHBORS_TOP,
        "llm_rerank": LLM_RERANK, "llm_rerank_candidates": LLM_RERANK_CANDIDATES, "llm_rerank_min": LLM_RERANK_MIN,
        "answer_check": ANSWER_CHECK, "answer_check_modes": list(ANSWER_CHECK_MODES),
        "history_messages": HISTORY_MESSAGES, "history_backend": "cosmos" if COSMOS_ENDPOINT else "memory",
        "prompt_file": str(PROMPT_FILE),
    }
