"""
Sweep parametrů: automaticky vyzkouší kombinace chunkingu a vyhledávání a seřadí je podle výsledku.

Pro každou variantu CHUNKINGU se index smaže a postaví znovu z originálů v Blob Storage
(rag.reindex_all), pak se pro každou variantu VYHLEDÁVÁNÍ pustí evaluace (eval.run_eval.evaluate).
Výsledek: tabulka (CSV + Markdown) se všemi kombinacemi a metrikami.

    python -m eval.sweep eval/sweep_example.json --dry-run       # jen plán a odhad počtu volání
    python -m eval.sweep eval/sweep_example.json                 # spustit
    ../rag.ps1 -ResourceGroup rg-lp-rag sweep C:/data/muj_sweep.json --questions C:/data/questions.csv   # z notebooku

Konfigurace (JSON):
    {
      "retrieval_only": true,                 # true = jen hit@k a MRR (rychlé, levné) – doporučeno na začátek
      "judges": ["correctness"],              # při retrieval_only false
      "chunking": [ {"strategy": "fixed", "size": 2000, "overlap": 300, "enrich": "title"}, … ],
      "search":   [ {"mode": "hybrid_semantic", "top_k": 5}, {"mode": "hybrid", "vector_weight": 2}, … ],
      "restore":  {"strategy": "fixed", "size": 2000, "overlap": 300}     # volitelné: index po skončení
    }

POZOR
  - Po sweepu zůstane index postavený POSLEDNÍ variantou chunkingu (nebo podle "restore").
    Frontend mezitím odpovídá z měnícího se indexu – nespouštějte během dema.
  - Každé přeindexování = embeddingy všech úseků. Semantic ranker na free tieru má ~1 000 dotazů/měs.
  - Výsledky LLM-as-judge mírně kolísají: rozdíl ±1 otázka je šum.

📖 Parameter sweep s retrieval metrikami: https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/rag-evaluators#document-retrieval
📖 Experimenty a dokumentace hyperparametrů: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-llm-evaluation-phase
"""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

from app import config as cfg
from app import rag
from eval.run_eval import HERE, JUDGES, evaluate, load_questions
from scripts._common import setup

SEARCH_KEYS = {"mode", "top_k", "rewrite", "vector_weight", "min_reranker_score", "doc_type", "filter",
               "expand_refs", "source", "neighbors", "llm_rerank", "answer_check"}
CHUNK_KEYS = {"strategy", "size", "overlap", "enrich"}


def _label(d: dict) -> str:
    return " ".join(f"{k}={v}" for k, v in d.items() if v is not None) or "výchozí"


def _search_params(s: dict) -> dict:
    unknown = set(s) - SEARCH_KEYS
    if unknown:
        raise ValueError(f"Neznámé parametry vyhledávání: {unknown}")
    return {"mode": s.get("mode"), "top_k": s.get("top_k"), "rewrite": s.get("rewrite"),
            "vector_weight": s.get("vector_weight"), "min_reranker_score": s.get("min_reranker_score"),
            "expand_refs": s.get("expand_refs"), "neighbors": s.get("neighbors"),
            "llm_rerank_on": s.get("llm_rerank"), "answer_check": s.get("answer_check"),
            "filter": rag.build_filter(doc_type=s.get("doc_type"), odata=s.get("filter"), source=s.get("source"))}


def _reindex_folder(c: dict, folder: Path) -> list[dict]:
    """Index z lokální složky (benchmark) – originály se do Blob Storage nenahrávají."""
    import mimetypes
    from app import azure_clients as az
    from app.chunking import SUPPORTED
    az.delete_index()
    rag.ensure_index()
    out = []
    for f in sorted(p for p in folder.iterdir() if p.suffix.lower() in SUPPORTED):
        try:
            out.append(rag.ingest(f.name, f.read_bytes(), mimetypes.guess_type(f.name)[0] or "", strategy=c.get("strategy"),
                                  size=c.get("size"), overlap=c.get("overlap"), enrich_mode=c.get("enrich"),
                                  upload_original=False))
        except Exception as e:
            out.append({"file": f.name, "error": str(e)})
    return out


DOCS_FOLDER: Path | None = None


def _reindex(c: dict) -> int:
    unknown = set(c) - CHUNK_KEYS
    if unknown:
        raise ValueError(f"Neznámé parametry chunkingu: {unknown}")
    if DOCS_FOLDER:
        res = _reindex_folder(c, DOCS_FOLDER)
    else:
        res = rag.reindex_all(strategy=c.get("strategy"), size=c.get("size"), overlap=c.get("overlap"),
                              enrich_mode=c.get("enrich"))
    errors = [r for r in res if "error" in r]
    for r in errors:
        print(f"  ✕ {r['file']}: {r['error']}")
    return sum(r.get("chunks", 0) for r in res)


def main() -> None:
    p = setup(__doc__)
    p.add_argument("config", type=Path, help="JSON s variantami (viz eval/sweep_example.json)")
    p.add_argument("--questions", type=Path, default=HERE / "questions.csv")
    p.add_argument("--out", type=Path, default=HERE / "results")
    p.add_argument("--limit", type=int, default=None, help="jen prvních N otázek")
    p.add_argument("--dry-run", action="store_true", help="jen vypsat plán")
    p.add_argument("--docs", type=Path, default=None,
                   help="indexovat dokumenty z lokální složky (např. C:/data/benchmark) místo Blob Storage; "
                        "vyžaduje oddělený index AZURE_SEARCH_INDEX ≠ docs")
    a = p.parse_args()

    global DOCS_FOLDER
    if a.docs:
        from app import azure_clients as az
        if az.SEARCH_INDEX == "docs":
            p.error("--docs by smazal produkční index 'docs'. Nastavte oddělený index, např. v PowerShellu "
                    "$env:AZURE_SEARCH_INDEX = 'benchmark' (po měření Remove-Item Env:AZURE_SEARCH_INDEX)")
        DOCS_FOLDER = a.docs

    conf = json.loads(a.config.read_text(encoding="utf-8"))
    chunkings = conf.get("chunking") or [{}]
    searches = conf.get("search") or [{}]
    retrieval_only = bool(conf.get("retrieval_only", True))
    judges = tuple(j for j in conf.get("judges", list(JUDGES)) if j in JUDGES)
    questions = load_questions(a.questions)[:a.limit]
    if not questions:
        p.error(f"v {a.questions} nejsou žádné otázky")

    runs = len(chunkings) * len(searches)
    semantic = sum(1 for s in searches if (s.get("mode") or cfg.SEARCH_MODE) == "hybrid_semantic")
    print(f"Plán: {len(chunkings)} × přeindexování, {runs} běhů × {len(questions)} otázek = {runs * len(questions)} dotazů")
    print(f"      z toho přes semantic ranker ~{semantic * len(chunkings) * len(questions)}; "
          f"{'jen vyhledávání' if retrieval_only else 'odpovědi + hodnocení ' + ','.join(judges)}")
    for c in chunkings:
        for s in searches:
            print(f"  · chunking [{_label(c)}]  ×  vyhledávání [{_label(s)}]")
    if a.dry_run:
        return

    results = []
    for c in chunkings:
        print(f"\n=== Přeindexování: {_label(c)} ===", flush=True)
        chunks = _reindex(c)
        print(f"  {chunks} úseků v indexu", flush=True)
        for s in searches:
            print(f"--- Vyhledávání: {_label(s)}", flush=True)
            _, summary = evaluate(questions, _search_params(s), judges=judges, retrieval_only=retrieval_only,
                                  verbose=False)
            results.append({"chunking": _label(c), "search": _label(s), "chunks": chunks,
                            "hit_rate": summary["hit_rate"], "mrr": summary["mrr"],
                            "facts_complete": summary.get("facts_complete"),
                            "score": None if retrieval_only else summary["score"],
                            "groundedness": summary["groundedness_avg"], "errors": summary["errors"],
                            "seconds_avg": summary["seconds_avg"]})
            r = results[-1]
            print(f"    hit {r['hit_rate']}  MRR {r['mrr']}  úplné {r['facts_complete']}  skóre {r['score']}  "
                  f"chyby {r['errors']}", flush=True)

    if conf.get("restore"):
        print(f"\n=== Obnova indexu: {_label(conf['restore'])} ===")
        _reindex(conf["restore"])

    key = ((lambda r: (r["score"] or 0, r["facts_complete"] or 0, r["mrr"] or 0)) if not retrieval_only
           else (lambda r: (r["facts_complete"] or 0, r["mrr"] or 0, r["hit_rate"] or 0)))
    results.sort(key=key, reverse=True)
    a.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    with (a.out / f"sweep_{stamp}.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(results[0]), delimiter=";")
        w.writeheader()
        w.writerows(results)
    md = ["| # | Chunking | Vyhledávání | Úseků | hit@k | MRR | Úplný kontext | Skóre | Groundedness | Chyby |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    md += [f"| {i} | {r['chunking']} | {r['search']} | {r['chunks']} | {r['hit_rate']} | {r['mrr']} | "
           f"{r['facts_complete'] if r['facts_complete'] is not None else '-'} | "
           f"{r['score'] if r['score'] is not None else '-'} | {r['groundedness'] or '-'} | {r['errors']} |"
           for i, r in enumerate(results, 1)]
    (a.out / f"sweep_{stamp}.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n" + "\n".join(md))
    print(f"\nVýsledky: {a.out / f'sweep_{stamp}.csv'}")
    if not conf.get("restore"):
        print(f"Pozor: index je teď postavený variantou [{_label(chunkings[-1])}].")


if __name__ == "__main__":
    main()
