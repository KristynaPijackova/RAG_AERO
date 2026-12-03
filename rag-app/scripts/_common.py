"""Společné věci pro CLI skripty."""
from __future__ import annotations

import argparse
import logging
import sys

from app import config as cfg


def setup(description: str) -> argparse.ArgumentParser:
    # Výstup v UTF-8 i na konzolích, které to samy nedělají
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except AttributeError:
            pass
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s %(message)s")
    return argparse.ArgumentParser(description=description, formatter_class=argparse.RawDescriptionHelpFormatter)


def add_search_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("vyhledávání")
    g.add_argument("--mode", choices=cfg.SEARCH_MODES, default=None,
                   help=f"režim vyhledávání (výchozí {cfg.SEARCH_MODE})")
    g.add_argument("--top-k", type=int, default=None, help=f"počet úryvků (výchozí {cfg.TOP_K})")
    g.add_argument("--doc-type", default=None, help="jen dokumenty daného typu")
    g.add_argument("--source", default=None, help="jen jeden dokument (název souboru jako v seznamu dokumentů)")
    g.add_argument("--filter", default=None, help="vlastní OData filtr, např. \"date ge 2024-01-01T00:00:00Z\"")
    g.add_argument("--rewrite", choices=cfg.QUERY_REWRITE_MODES, default=None,
                   help=f"přeformulování dotazu (výchozí {cfg.QUERY_REWRITE})")
    g.add_argument("--vector-weight", type=float, default=None,
                   help=f"váha vektoru v hybridu (výchozí {cfg.VECTOR_WEIGHT})")
    g.add_argument("--min-score", type=float, default=None,
                   help=f"min. skóre rerankeru 0–4 (výchozí {cfg.MIN_RERANKER_SCORE})")
    g.add_argument("--expand-refs", action=argparse.BooleanOptionalAction, default=None,
                   help="dohledat články/§, na které nalezené úseky odkazují (výchozí z RAG_EXPAND_REFS)")
    g.add_argument("--neighbors", type=int, default=None,
                   help=f"přidat N sousedních úseků před a za nalezené (výchozí {cfg.NEIGHBORS})")
    g.add_argument("--llm-rerank", action=argparse.BooleanOptionalAction, default=None,
                   help=f"přeřadit {cfg.LLM_RERANK_CANDIDATES} kandidátů chat modelem (výchozí z RAG_LLM_RERANK)")


def add_check_arg(p: argparse.ArgumentParser) -> None:
    """--check pro skripty, které generují odpověď (ask, eval)."""
    p.add_argument("--check", choices=cfg.ANSWER_CHECK_MODES, default=None,
                   help=f"kontrola odpovědi proti úryvkům: flag = jen označit, fix = opravit (výchozí {cfg.ANSWER_CHECK})")


def search_params(a: argparse.Namespace) -> dict:
    """Parametry pro rag.answer / rag.retrieve_for_question z argumentů add_search_args."""
    from app import rag
    return {"mode": a.mode, "top_k": a.top_k, "filter": rag.build_filter(doc_type=a.doc_type, odata=a.filter, source=a.source),
            "rewrite": a.rewrite, "vector_weight": a.vector_weight, "min_reranker_score": a.min_score,
            "expand_refs": a.expand_refs, "neighbors": a.neighbors, "llm_rerank_on": a.llm_rerank}


def add_chunk_args(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("chunking")
    g.add_argument("--strategy", choices=cfg.CHUNK_STRATEGIES, default=None,
                   help=f"strategie chunkingu (výchozí {cfg.CHUNK_STRATEGY})")
    g.add_argument("--size", type=int, default=None,
                   help=f"délka úseku – znaky, u strategie tokens tokeny (výchozí {cfg.CHUNK_CHARS} / {cfg.CHUNK_TOKENS})")
    g.add_argument("--overlap", type=int, default=None, help=f"překryv (výchozí {cfg.CHUNK_OVERLAP} / {cfg.CHUNK_TOKEN_OVERLAP})")
    g.add_argument("--enrich", choices=cfg.ENRICH_MODES, default=None, help=f"obohacení úseků (výchozí {cfg.ENRICH})")


def score(hit: dict) -> str:
    s = hit.get("@search.rerankerScore") or hit.get("@search.score")
    return f"{s:.3f}" if isinstance(s, (int, float)) else "-"
