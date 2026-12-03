"""
Porovnání strategií chunkingu na jednom dokumentu (stránka /chunking). Nic nezapisuje do indexu.

Pro každou zvolenou strategii vrátí úseky a statistiky, aby šlo vedle sebe vidět:
  - kolik úseků vznikne a jak jsou dlouhé (znaky, tokeny),
  - kde strategie řeže (uprostřed věty? odtrhne nadpis od textu?),
  - co dostane model (u parent_child / structure_parent celá nadřazená sekce),
  - jaký kontext se přidá k embeddingu (obohacení „title“).

Stejné porovnání v terminálu: python -m scripts.chunks <soubor> --compare
📖 Chunking: https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents
"""
from __future__ import annotations

import re

from . import chunkers, chunking, tokens
from . import config as cfg

MAX_CONFIGS = 4          # kolik strategií najednou (sloupců na stránce)
MAX_CHUNKS = 600         # kolik úseků na strategii poslat do prohlížeče
_SENTENCE_END = re.compile(r"""[.!?:;…)\]"“”'»|]\s*$""")


def _cut_mid_sentence(text: str) -> bool:
    """Úsek končí uprostřed věty: poslední řádek je delší text bez tečky/dvojtečky a končí malým slovem
    („… bezpečnost a ochrana“). Řádky tabulek, seznamů, nadpisy, jména a kódy („O P P“, „Eva Nováková“,
    „BOZP“) se nepočítají – nekončí větou, ale nic se v nich neřízlo."""
    last = text.rstrip().rsplit("\n", 1)[-1].strip()
    if not last or last.startswith(("#", "|", "-", "*", "•", "➢")) or _SENTENCE_END.search(last):
        return False
    words = last.split()
    return len(words) >= 4 and words[-1][:1].islower() and words[-1][-1:].isalpha()


def _starts_mid_sentence(text: str) -> bool:
    """Úsek začíná malým písmenem → nejspíš pokračování věty z předchozího úseku (nebo překryv)."""
    first = text.lstrip()[:1]
    return first.isalpha() and first.islower()


def _stats(values: list[int]) -> dict:
    if not values:
        return {"min": 0, "avg": 0, "max": 0, "sum": 0}
    return {"min": min(values), "avg": round(sum(values) / len(values)), "max": max(values), "sum": sum(values)}


def compare(doc: chunking.Document, configs: list[dict], enrich_mode: str = "title") -> dict:
    """configs: [{"strategy": "structure", "size": 1500, "overlap": 0}, …] (size/overlap None = výchozí).
    Strategie, které volají Azure (semantic, propositions), musí mít ve configu "allow_azure": True."""
    if not 1 <= len(configs) <= MAX_CONFIGS:
        raise ValueError(f"Zvolte 1–{MAX_CONFIGS} strategie")
    text_chars = sum(len(t) for _, t in doc.pages)
    out = []
    for c in configs:
        name = c.get("strategy")
        if name not in chunkers.STRATEGIES:
            raise ValueError(f"Neznámá strategie: {name}")
        s = chunkers.STRATEGIES[name]
        item = {"strategy": name, "label": s.label, "unit": s.unit, "description": s.description,
                "needs_azure": s.needs_azure, "size": c.get("size"), "overlap": c.get("overlap")}
        if s.needs_azure and not c.get("allow_azure"):
            item["error"] = "Strategie volá Azure OpenAI (embeddingy / chat) – zapněte „povolit dražší strategie“."
            out.append(item)
            continue
        try:
            chunks = chunking.make_chunks(doc, name, c.get("size"), c.get("overlap"))
            chunks = chunkers.enrich(doc, chunks, enrich_mode if enrich_mode != "llm" else "title")
        except Exception as e:
            item["error"] = str(e)[:300]
            out.append(item)
            continue
        chars = [len(ch.text) for ch in chunks]
        toks = [tokens.count(ch.text) for ch in chunks]
        parents = [ch.meta.get("parent") or "" for ch in chunks]
        rows = []
        for ch, n_chars, n_tok, parent in zip(chunks[:MAX_CHUNKS], chars, toks, parents):
            rows.append({"index": ch.index, "page": ch.page, "heading": ch.heading, "text": ch.text,
                         "chars": n_chars, "tokens": n_tok, "context": ch.meta.get("context", ""),
                         "parent": parent, "parent_chars": len(parent),
                         "cut_end": _cut_mid_sentence(ch.text), "cut_start": _starts_mid_sentence(ch.text)})
        sent = [len(p) if p else n for p, n in zip(parents, chars)]   # co reálně dostane model
        item.update(
            count=len(chunks), chars=_stats(chars), tokens=_stats(toks),
            sent_chars=_stats(sent) if any(parents) else None,
            cut_end=sum(r["cut_end"] for r in rows), cut_start=sum(r["cut_start"] for r in rows),
            # Kolik textu je v indexu navíc oproti dokumentu (překryv, kontext, duplicity)
            overhead=round(sum(chars) / text_chars - 1, 3) if text_chars else 0,
            truncated=len(chunks) > MAX_CHUNKS, chunks=rows)
        out.append(item)
    return {"document": {"source": doc.source, "title": doc.title, "pages": len(doc.pages), "chars": text_chars,
                         "doc_type": doc.doc_type, "tokens_exact": tokens.exact()},
            "defaults": {"chars": cfg.CHUNK_CHARS, "overlap": cfg.CHUNK_OVERLAP,
                         "tokens": cfg.CHUNK_TOKENS, "token_overlap": cfg.CHUNK_TOKEN_OVERLAP},
            "results": out}
