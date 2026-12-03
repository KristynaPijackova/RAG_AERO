"""
Výpis úryvků, které vrátí vyhledávání – bez volání chat modelu.

    python -m scripts.search "Kdo schvaluje výjimky?"
    python -m scripts.search "Kdo schvaluje výjimky?" --mode vector --top-k 10
    python -m scripts.search "Kdo schvaluje výjimky?" --compare            # všechny režimy vedle sebe
    python -m scripts.search "Kdo schvaluje výjimky?" --vector-weight 2 --min-score 1.5
    python -m scripts.search "A kdo ho zastupuje?" --rewrite multi         # varianty dotazu + RRF

Skóre: keyword = BM25 (bez horní meze), vector = kosinová podobnost (0,33–1), hybrid = RRF (malá čísla),
hybrid + semantic = skóre rerankeru 0–4 (4 = úryvek odpovídá úplně).
📖 https://learn.microsoft.com/azure/search/hybrid-search-ranking#scores-in-hybrid-search-results
"""
from __future__ import annotations

from app import config as cfg
from app import rag
from scripts._common import add_search_args, score, search_params, setup


def show(question: str, params: dict, width: int) -> None:
    hits, used, queries = rag.retrieve_for_question(question, **params)
    print(f"\n=== {used} · {len(hits)} úryvků ===")
    if queries != [question]:
        for q in queries:
            print(f"  dotaz: {q}")
    for i, h in enumerate(hits, 1):
        snippet = h["content"][:width].replace("\n", " ")
        parent = " [+rodič]" if h.get("parent") else ""
        llm = f" · LLM {h['@llm_score']:g}/3" if h.get("@llm_score") is not None else ""
        print(f"[{i}] skóre {score(h)}{llm} · {h['source']} · str. {h['page']}{parent}\n    {snippet}…")


def main() -> None:
    p = setup(__doc__)
    p.add_argument("question")
    add_search_args(p)
    p.add_argument("--compare", action="store_true", help="spustit všechny režimy vyhledávání")
    p.add_argument("--width", type=int, default=200, help="kolik znaků úryvku vypsat")
    a = p.parse_args()

    params = search_params(a)
    for mode in (cfg.SEARCH_MODES if a.compare else [a.mode]):
        show(a.question, {**params, "mode": mode}, a.width)


if __name__ == "__main__":
    main()
