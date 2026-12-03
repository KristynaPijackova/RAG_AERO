"""
Evaluace podle testovacích scénářů (XLSX / CSV) s hodnocením jazykovým modelem – z příkazové řádky.
Stejný postup jako stránka /evaluace (app/evaluation.py).

    # lokální soubor → výsledky do eval/results/scenare/<běh>/ (XLSX + JSON)
    python -m eval.scenarios "ŘD_testovací scénáře.xlsx" --label "článků 1500" --top-k 5
    python -m eval.scenarios scenare.xlsx --limit 5 --no-judge        # jen vyhledávání, bez hodnoticího modelu

    # sada uložená v Blob Storage (kontejner evaluace) → výsledek se objeví i na stránce /evaluace
    python -m eval.scenarios --set rd-testovaci-scenare-verejne-dokumenty

    # pro Container Apps Job: zpracuje běhy, které čekají (založené na stránce /evaluace)
    python -m eval.scenarios --queue

Z notebooku: ./rag.ps1 -ResourceGroup rg-lp-rag scenarios <soubor.xlsx> …
"""
from __future__ import annotations

import sys
from pathlib import Path

from app import evaluation as ev
from scripts._common import add_search_args, search_params, setup

HERE = Path(__file__).parent


def _print(run: dict) -> None:
    s = run.get("summary") or {}
    pct = lambda x: "–" if x is None else f"{x * 100:.0f} %"  # noqa: E731
    print(f"\nBěh {run['id']} ({run['status']}) – sada {run['set_filename']}" + (f" – {run['label']}" if run.get("label") else ""))
    if not s:
        return
    print(f"  Skóre {pct(s.get('score'))}: správně {s['correct']}, částečně {s['partial']}, špatně {s['wrong']}, chyby {s['errors']}")
    print(f"  Pokrytí osnovy {pct(s.get('coverage'))} (v úryvcích {pct(s.get('context_coverage'))}), "
          f"podloženost {s.get('grounded') or '–'} / 5")
    print(f"  Předpis nalezen {pct(s.get('doc_hit_rate'))} (MRR {s.get('doc_mrr') or '–'}), všechny předpisy {pct(s.get('all_docs_rate'))}")
    print(f"  Čas {s.get('seconds_avg')} s / otázka, tokeny odpovědi {s['tokens_answer']:,}, hodnocení {s['tokens_judge']:,}")
    for k, d in s.get("by_type", {}).items():
        print(f"    {ev.TYPES.get(k, k):<28} {d['n']:>3} ot.  skóre {pct(d['score'])}")
    for k, n in sorted(s.get("diagnoses", {}).items(), key=lambda x: -x[1]):
        print(f"    {n:>3}× {k}")
    if run.get("missing_documents"):
        print("  Předpisy chybí v indexu: " + ", ".join(d["code"] or d["title"] for d in run["missing_documents"]))


def main() -> int:
    p = setup(__doc__)
    p.add_argument("file", nargs="?", help="sada otázek (.xlsx / .csv) na disku")
    p.add_argument("--set", help="id sady v Blob Storage (kontejner evaluace)")
    p.add_argument("--queue", action="store_true", help="zpracovat čekající běhy (Container Apps Job)")
    p.add_argument("--label", default="", help="popis běhu, např. „chunking podle článků“")
    p.add_argument("--limit", type=int, default=None, help="jen prvních N otázek")
    p.add_argument("--no-judge", action="store_true", help="bez hodnoticího modelu (jen vyhledávání)")
    p.add_argument("--out", type=Path, default=HERE / "results" / "scenare", help="kam uložit výsledky lokálního běhu")
    add_search_args(p)
    a = p.parse_args()

    if a.queue:
        done = ev.process_queue()
        print(f"Zpracováno běhů: {len(done)}")
        for rid in done:
            _print(ev.load_run(rid))
        return 0

    params = {k: v for k, v in search_params(a).items() if k in ev.SEARCH_PARAMS}
    if a.set:
        st = ev.store()
        sid = a.set
    elif a.file:
        st = ev.LocalStore(a.out)
        path = Path(a.file)
        r = ev.save_set(path.name, path.read_bytes(), st)
        for w in r["warnings"]:
            print("! " + w)
        if not r["ok"]:
            for e in r["errors"]:
                print("✕ " + e)
            return 1
        sid = r["set"]["id"]
    else:
        p.error("zadejte soubor, --set nebo --queue")
    run = ev.create_run(sid, params, a.label, not a.no_judge, a.limit, st)
    print(f"Běh {run['id']}: {run['progress']['total']} otázek…", flush=True)
    run = ev.execute_run(run["id"], st)
    _print(run)
    if isinstance(st, ev.LocalStore):
        print(f"\nVýsledky: {a.out / 'behy' / run['id'] / 'vysledky.xlsx'}")
    return 0 if run["status"] == "hotovo" else 1


if __name__ == "__main__":
    sys.exit(main())
