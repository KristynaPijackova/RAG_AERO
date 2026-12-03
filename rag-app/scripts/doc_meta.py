"""
Karta dokumentu z úvodní strany (číslo, název, o čem dokument je, rozsah, garant, účinnost, klíčová slova).

    # lokální soubor, jen pravidla (bez Azure)
    python -m scripts.doc_meta smernice.pdf --mode rules
    # lokální soubor, s modelem (az login, AZURE_OPENAI_ENDPOINT)
    python -m scripts.doc_meta smernice.pdf --mode llm
    # doplnit karty všem dokumentům v indexu (bez přeindexování), případně jen jednomu
    python -m scripts.doc_meta --refresh [--source smernice.pdf] [--force]
    # vyhledat dokumenty podle karty
    python -m scripts.doc_meta --search "kdo smí do hangáru"
    # slovník zkratek ze všech dokumentů (a jak se rozšíří dotaz)
    python -m scripts.doc_meta --abbr SeMS

Popis: app/doc_meta.py
"""
from __future__ import annotations

import json
from pathlib import Path

from scripts._common import setup


def main() -> None:
    p = setup(__doc__)
    p.add_argument("files", nargs="*", help="lokální PDF/DOCX/TXT – vypíše kartu (nic nezapisuje)")
    p.add_argument("--mode", choices=("rules", "llm"), default="rules", help="pravidla (zdarma) nebo model")
    p.add_argument("--card", action="store_true", help="vypsat i text úseku „karta dokumentu“")
    p.add_argument("--refresh", action="store_true", help="doplnit karty dokumentům v indexu")
    p.add_argument("--source", default=None, help="s --refresh jen tento dokument")
    p.add_argument("--force", action="store_true", help="s --refresh znovu zavolat model i u uložených karet")
    p.add_argument("--search", default=None, help="vyhledat dokumenty podle karty")
    p.add_argument("--abbr", nargs="?", const="", default=None,
                   help="vypsat slovník zkratek z karet v indexu (volitelně filtr), a jak se rozšíří dotaz")
    a = p.parse_args()

    from app import chunking, doc_meta
    for f in a.files:
        path = Path(f)
        data = path.read_bytes()
        doc = chunking.extract(path.name, data, extractor="basic")
        meta = doc_meta.extract_meta(doc, data, a.mode, use_store=False)
        print(f"===== {path.name}  [{meta.pop('_source')}]")
        print(json.dumps(meta, ensure_ascii=False, indent=1))
        if a.card:
            doc_meta.apply(doc, meta)
            card = doc_meta.card_chunk(doc, meta)
            print("\n" + (card.text if card else "(karta by se nevytvořila – chybí číslo, shrnutí i klíčová slova)"))

    if a.refresh:
        from app import rag
        for r in rag.refresh_meta(a.source, force=a.force):
            print(("✕ " + r["file"] + ": " + r["error"]) if r.get("error") else
                  f"✓ {r['file']}: {r.get('code') or '-'} | {r.get('title')} [{r.get('meta_source')}]")

    if a.search:
        from app import rag
        for d in rag.search_documents(a.search):
            score = f"{d['score']:.2f}" if isinstance(d.get("score"), (int, float)) else "-"
            print(f"{score:>6}  {d['code'] or '-':<18} {d['title']}  ({d['name']})")
            if d["summary"]:
                print(f"        {d['summary'][:200]}")

    if a.abbr is not None:
        from app import rag
        q = a.abbr.lower()
        for abbr, items in sorted(rag.glossary().items(), key=lambda x: x[0].lower()):
            if not q or q in abbr.lower() or any(q in x["meaning"].lower() for x in items):
                for x in items:
                    print(f"{abbr:<10} {x['meaning']}  ({', '.join(x['sources'][:3])})")
        if a.abbr:
            print("\nDotaz po rozšíření:", rag.expand_query(a.abbr)[0])


if __name__ == "__main__":
    main()
