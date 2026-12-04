"""
Otázka → odpověď s citacemi (celý RAG průchod).

    python -m scripts.ask "Kdo schvaluje výjimky?"
    python -m scripts.ask "Kdo schvaluje výjimky?" --mode hybrid --top-k 8 --debug
    python -m scripts.ask "Kdo schvaluje výjimky?" --rewrite llm --min-score 1.5
    python -m scripts.ask "Kdo schvaluje výjimky?" --check fix     # ověřit/opravit tvrzení proti úryvkům
    python -m scripts.ask "Vyjmenuj všechny lhůty" --source smernice.pdf   # projde celý dokument (RAG_DOC_SCAN)
    python -m scripts.ask "Vyjmenuj všechny lhůty" --source smernice.pdf --doc-scan off   # jen vyhledávání
"""
from __future__ import annotations

from app import rag
from scripts._common import add_check_arg, add_search_args, search_params, setup


def main() -> None:
    p = setup(__doc__)
    p.add_argument("question")
    add_search_args(p)
    add_check_arg(p)
    p.add_argument("--debug", action="store_true", help="vypsat i dotazy a zprávy poslané modelu")
    p.add_argument("--depth", choices=["fast", "thorough"], default=None,
                   help="fast = bez smyček a volání modelu navíc, thorough = dohledávání okolí + celý dokument (výchozí RAG_DEPTH)")
    p.add_argument("--explore", choices=["off", "cut", "llm"], default=None,
                   help="dohledat okolí useknutých/neúplných úryvků (výchozí RAG_EXPLORE)")
    p.add_argument("--doc-scan", choices=["auto", "off"], default=None,
                   help="s --source: projít celý dokument, když se vejde (výchozí RAG_DOC_SCAN)")
    a = p.parse_args()

    res = rag.answer(a.question, debug=a.debug, answer_check=a.check, source=a.source, doc_scan=a.doc_scan, explore=a.explore, depth=a.depth,
                     **search_params(a))
    if (scan := (res.get("query") or {}).get("doc_scan")):
        pass
    if (x := (res.get("query") or {}).get("explore")) and x.get("rounds"):
        print("Dohledání okolí:", "; ".join(f"{r.get('kind')} {r.get('stav', '')} +{r.get('added', 0)}"
                                             + (f" („{r['hledat']}“)" if r.get("hledat") else "") for r in x["rounds"]), "
")
    if (scan := (res.get("query") or {}).get("doc_scan")):
        print(f"Průchod dokumentem: {scan.get('status')} – {res.get('mode')}"
              + (f" ({scan['reason']})" if scan.get("reason") else "") + "
")
    if a.debug and "debug" in res:
        print("Dotazy do vyhledávání:", " | ".join(res["debug"]["queries"]))
        for m in res["debug"]["messages"]:
            print(f"----- {m['role']} -----\n{m['content']}\n")
    print(res["answer"])
    check = res.get("check")
    if check:
        label = {"ok": "✓ ověřeno", "problems": f"⚠ {len(check['problems'])} tvrzení bez opory",
                 "error": "kontrola selhala"}[check["status"]]
        print(f"\nKontrola odpovědi ({check['mode']}): {label}" + (" – odpověď opravena" if check["fixed"] else ""))
        for p in check["problems"]:
            print(f"  - {p['claim']} → {p['reason']}" + (f" (správně: {p['correction']})" if p["correction"] else ""))
        for w in check["warnings"]:
            print(f"  ! {w}")
        if check.get("original_answer"):
            print(f"\nPůvodní odpověď:\n{check['original_answer']}")
    print(f"\nZdroje ({res['mode']}):")
    for c in res["citations"]:
        print(f"  [{c['n']}] {c['source']}, str. {c['page']}")


if __name__ == "__main__":
    main()
