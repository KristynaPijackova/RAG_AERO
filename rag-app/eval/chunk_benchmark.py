"""
Lokální benchmark strategií chunkingu – bez Azure, za pár sekund.

Pro každou konfiguraci chunkingu rozdělí korpus (eval/benchmark/docs), postaví lokální fulltextový
index BM25 nad textem úseků (+ obohacení) a pro každou otázku změří, co by dostal model:

  zdroj@k     – je mezi top k úseky správný dokument? (kvalita vyhledávání)
  MRR         – 1 / pořadí prvního úseku ze správného dokumentu
  fakta       – podíl klíčových faktů z otázky, které jsou v kontextu pro model (úplnost odpovědi)
  úplné       – podíl otázek, kde jsou v kontextu VŠECHNA fakta (např. všech 7 kroků postupu)
  tokeny      – průměrná velikost kontextu pro model (cena, „lost in the middle“)
  @rozpočet   – totéž při pevném rozpočtu kontextu (výchozí 1 200 tokenů): férové srovnání malých
                a velkých úseků

Omezení: BM25 je jen fulltext (bez vektorů a semantic rankeru, ty jsou dostupné jen ve VNET).
Absolutní čísla proto nejsou čísla produkce; porovnání strategií mezi sebou ale ukazuje, jak dobře
úseky drží celé odpovědi pohromadě. Ostré ověření: eval/sweep_struktura.json přes ../rag.ps1 sweep (z notebooku).

    python -m eval.chunk_benchmark                         # PDF (nejtěžší případ), výchozí sada konfigurací
    python -m eval.chunk_benchmark --format docx           # DOCX se styly nadpisů
    python -m eval.chunk_benchmark --only fixed-2000,structure-1500 --top-k 3

📖 Jak měřit vyhledávání a úplnost: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-llm-evaluation-phase
📖 Hodnocení vyhledávání: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval
"""
from __future__ import annotations

import csv
import math
import re
import time
import unicodedata
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from app import chunkers, chunking, tokens
from scripts._common import setup

HERE = Path(__file__).parent
BENCH = HERE / "benchmark"

DEFAULT_CONFIGS = [
    # (popis, strategie, velikost, překryv, obohacení, sledovat odkazy, sousedé ±N) – první řádek je benchmark
    ("fixed-2000", "fixed", 2000, 300, "title", False, 0),
    ("fixed-1000", "fixed", 1000, 150, "title", False, 0),
    ("tokens-512", "tokens", 512, 128, "title", False, 0),
    ("sentences-1200", "sentences", 1200, 200, "title", False, 0),
    ("recursive-1200", "recursive", 1200, 200, "title", False, 0),
    ("headings-1500", "headings", 1500, 200, "title", False, 0),
    ("structure-1500", "structure", 1500, 0, "title", False, 0),
    ("structure-1500-bez-kontextu", "structure", 1500, 0, "none", False, 0),
    ("structure_parent-600", "structure_parent", 600, 0, "title", False, 0),
    ("hierarchical-600", "hierarchical", 600, 0, "title", False, 0),
    ("structure-1500+odkazy", "structure", 1500, 0, "title", True, 0),
    ("structure_parent-600+odkazy", "structure_parent", 600, 0, "title", True, 0),
    ("fixed-2000+sousedé±1", "fixed", 2000, 300, "title", False, 1),
    ("fixed-1000+sousedé±1", "fixed", 1000, 150, "title", False, 1),
    ("tokens-512+sousedé±1", "tokens", 512, 128, "title", False, 1),
    ("sentences-1200+sousedé±1", "sentences", 1200, 200, "title", False, 1),
    ("recursive-1200+sousedé±1", "recursive", 1200, 200, "title", False, 1),
    ("structure-1500+sousedé±1", "structure", 1500, 0, "title", False, 1),
    ("structure-1500+odkazy+sousedé±1", "structure", 1500, 0, "title", True, 1),
]


def expand_local(hits: list[chunking.Chunk], chunks: list[chunking.Chunk], max_extra: int = 2) -> list[chunking.Chunk]:
    """Lokální obdoba rag.expand_references: dohledá články/§, na které nalezené úseky odkazují."""
    extra: list[chunking.Chunk] = []
    have = {id(c) for c in hits}
    for h in hits:
        for ref in chunkers.find_references(h.meta.get("parent") or h.text):
            if len(extra) >= max_extra:
                return hits + extra
            cand = next((c for c in chunks if c.source == h.source and id(c) not in have
                         and chunkers.heading_matches(c.heading, ref)), None)
            if cand:
                have.add(id(cand))
                extra.append(cand)
    return hits + extra

_STOP = {"a", "i", "v", "ve", "na", "do", "z", "ze", "s", "se", "k", "o", "u", "je", "jsou", "to", "co", "jak", "jaký",
         "jaká", "jaké", "kdo", "kde", "kdy", "mám", "mi", "můžu", "smím", "při", "pro", "po", "za", "od", "by", "být",
         "si", "který", "která", "které", "když", "nebo", "ale", "aby", "tak", "jen", "mít", "musí", "mohou", "lze"}


_STOP_FOLDED = set()


def norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("–", "-").replace(" ", " ").replace(" | ", " ")).strip().lower()


def _fold(text: str) -> str:
    """Bez diakritiky – tvary ztráta/ztratit se pak potkají (jako jazykový analyzér cs.microsoft v AI Search)."""
    return "".join(c for c in unicodedata.normalize("NFD", text) if unicodedata.category(c) != "Mn")


def terms(text: str) -> list[str]:
    """Jednoduchý český „stemming“: bez diakritiky, prvních 5 znaků slova (výjimka/výjimku → vyjim)."""
    out = []
    for w in re.findall(r"[\w/-]+", _fold(text.lower())):
        if w in _STOP_FOLDED:
            continue
        out.append(w if any(c.isdigit() for c in w) else w[:5])
    return out


_STOP_FOLDED.update("".join(c for c in unicodedata.normalize("NFD", w) if unicodedata.category(c) != "Mn") for w in _STOP)


class BM25:
    """Okapi BM25 (k1 = 1,2, b = 0,75) – stejný princip jako fulltext v AI Search."""

    def __init__(self, docs: list[str], k1: float = 1.2, b: float = 0.75):
        self.tf = [Counter(terms(d)) for d in docs]
        self.len = [sum(t.values()) for t in self.tf]
        self.avg = sum(self.len) / max(len(self.len), 1)
        df = Counter(t for tf in self.tf for t in tf)
        n = len(docs)
        self.idf = {t: math.log(1 + (n - c + 0.5) / (c + 0.5)) for t, c in df.items()}
        self.k1, self.b = k1, b

    def rank(self, query: str) -> list[int]:
        q = terms(query)
        scores = []
        for i, tf in enumerate(self.tf):
            s = 0.0
            for t in q:
                f = tf.get(t, 0)
                if f:
                    s += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * self.len[i] / self.avg))
            scores.append(s)
        return sorted(range(len(scores)), key=lambda i: scores[i], reverse=True)


def load_questions(path: Path) -> list[dict]:
    rows = list(csv.DictReader(path.read_text(encoding="utf-8-sig").splitlines(), delimiter=";"))
    return [{**r, "fakta": [f for f in (r.get("fakta") or "").split("|") if f.strip()]} for r in rows]


def load_docs(folder: Path, fmt: str) -> list[chunking.Document]:
    files = sorted(folder.glob(f"*.{fmt}"))
    if not files:
        raise SystemExit(f"Ve složce {folder} nejsou soubory *.{fmt}. Spusťte: python -m eval.benchmark.make_corpus")
    return [chunking.extract(f.name, f.read_bytes(), extractor="basic") for f in files]


def neighbors_local(hits: list[chunking.Chunk], chunks: list[chunking.Chunk], n: int, top: int = 3) -> list[chunking.Chunk]:
    """Lokální obdoba rag.expand_neighbors: k prvním `top` úsekům přidá ±n sousedů téhož dokumentu
    (podle pořadí úseku v dokumentu) a seřadí je kolem nalezeného úseku."""
    if n <= 0:
        return hits
    by_key = {(c.source, c.index): c for c in chunks}
    have = {id(c) for c in hits}
    out: list[chunking.Chunk] = []
    for rank, h in enumerate(hits):
        before, after = [], []
        if rank < top:
            for off in range(1, n + 1):
                for target, off_list in (((h.source, h.index - off), before), ((h.source, h.index + off), after)):
                    c = by_key.get(target)
                    if c is not None and id(c) not in have:
                        have.add(id(c))
                        off_list.append(c)
        out += list(reversed(before)) + [h] + after
    return out


def build_context(hits: list[chunking.Chunk], budget_tokens: int | None = None) -> tuple[str, list[chunking.Chunk]]:
    """Stejně jako rag.build_messages: u rodiče/dítěte celý rodič, duplicitní texty jen jednou."""
    parts, used, seen, total = [], [], set(), 0
    for c in hits:
        text = c.meta.get("parent") or c.text
        if text in seen:
            continue
        t = tokens.count(text)
        if budget_tokens is not None and parts and total + t > budget_tokens:
            break
        seen.add(text)
        parts.append(text)
        used.append(c)
        total += t
    return "\n\n".join(parts), used


def evaluate(chunks: list[chunking.Chunk], questions: list[dict], top_k: int, budget: int,
             expand: bool = False, neighbors: int = 0) -> dict:
    index = BM25([chunkers.embedding_text(c) for c in chunks])
    per_type: dict[str, list[float]] = defaultdict(list)
    m = {"hit": 0, "mrr": 0.0, "facts": 0.0, "complete": 0, "ctx_tokens": 0, "facts_budget": 0.0,
         "complete_budget": 0, "n": 0}
    details = []
    for q in questions:
        if not q["fakta"]:
            continue                                  # otázky NEVÍ se tady neměří (žádná fakta)
        order = index.rank(q["otazka"])
        top = neighbors_local([chunks[i] for i in order[:top_k]], chunks, neighbors)
        if expand:
            top = expand_local(top, chunks)
        ctx, _ = build_context(top)
        found = [f for f in q["fakta"] if norm(f) in norm(ctx)]
        rank = next((r for r, i in enumerate(order[:top_k], 1) if q["zdroj"] in chunks[i].source), 0)
        ranked = [chunks[i] for i in order[:20]]
        head = neighbors_local(ranked[:top_k], chunks, neighbors)
        head = expand_local(head, chunks) if expand else head
        ctx_b, _ = build_context(head + [c for c in ranked[top_k:] if c not in head], budget)
        found_b = [f for f in q["fakta"] if norm(f) in norm(ctx_b)]
        share = len(found) / len(q["fakta"])
        m["n"] += 1
        m["hit"] += rank > 0
        m["mrr"] += 1 / rank if rank else 0
        m["facts"] += share
        m["complete"] += share == 1
        m["ctx_tokens"] += tokens.count(ctx)
        m["facts_budget"] += len(found_b) / len(q["fakta"])
        m["complete_budget"] += len(found_b) == len(q["fakta"])
        per_type[q["typ"]].append(share)
        details.append({"id": q["id"], "typ": q["typ"], "fakta": f"{len(found)}/{len(q['fakta'])}",
                        "chybi": " | ".join(f for f in q["fakta"] if f not in found), "zdroj_poradi": rank})
    n = m["n"]
    return {"hit": m["hit"] / n, "mrr": m["mrr"] / n, "facts": m["facts"] / n, "complete": m["complete"] / n,
            "ctx_tokens": m["ctx_tokens"] / n, "facts_budget": m["facts_budget"] / n,
            "complete_budget": m["complete_budget"] / n,
            "per_type": {t: sum(v) / len(v) for t, v in per_type.items()}, "details": details}


def check_facts(docs: list[chunking.Document], questions: list[dict]) -> list[str]:
    """Kontrola sady: každé fakto musí být doslova v textu svého dokumentu (jinak je chyba v otázkách)."""
    texts = {d.source: norm(" ".join(t for _, t in d.pages)) for d in docs}
    problems = []
    for q in questions:
        for f in q["fakta"]:
            src = [s for s in texts if q["zdroj"] and q["zdroj"] in s]
            if not src or not any(norm(f) in texts[s] for s in src):
                problems.append(f"{q['id']}: „{f}“ není v dokumentu {q['zdroj']}")
    return problems


def boundary_stats(chunks: list[chunking.Chunk]) -> float:
    """Podíl úseků, které končí uprostřed věty (ne . ! ? : nebo řádkem tabulky/seznamu)."""
    bad = sum(1 for c in chunks if not re.search(r"[.!?:)]\s*$|\d\s*(kč|kg|km/h|%|místa|let|dní)?\s*$", c.text.strip().lower()))
    return bad / max(len(chunks), 1)


def main() -> None:
    p = setup(__doc__)
    p.add_argument("--docs", type=Path, default=BENCH / "docs")
    p.add_argument("--format", choices=["pdf", "docx"], default="pdf")
    p.add_argument("--questions", type=Path, default=BENCH / "questions.csv")
    p.add_argument("--top-k", type=int, nargs="+", default=[3, 5])
    p.add_argument("--budget", type=int, default=1200, help="rozpočet kontextu v tokenech pro férové srovnání")
    p.add_argument("--only", default=None, help="čárkou oddělené popisy konfigurací")
    p.add_argument("--out", type=Path, default=HERE / "results")
    p.add_argument("--details", action="store_true", help="vypsat chybějící fakta po otázkách")
    a = p.parse_args()

    docs = load_docs(a.docs, a.format)
    questions = load_questions(a.questions)
    problems = check_facts(docs, questions)
    if problems:
        print("POZOR – fakta, která nejsou v dokumentech (opravte otázky):\n  " + "\n  ".join(problems))
    configs = [c for c in DEFAULT_CONFIGS if not a.only or c[0] in a.only.split(",")]
    measured = sum(1 for q in questions if q["fakta"])
    print(f"Korpus: {len(docs)} dokumentů ({a.format}), {sum(len(t) for d in docs for _, t in d.pages)} znaků; "
          f"{measured} otázek s fakty; tokeny {'přesně' if tokens.exact() else 'odhadem'}")
    print("Strategie semantic a propositions potřebují Azure (embeddingy / chat) – měří se sweepem přes ./rag.ps1 sweep.\n")

    results = []
    for label, strategy, size, overlap, enrich, expand, neighbors in configs:
        t0 = time.time()
        chunks: list[chunking.Chunk] = []
        for d in docs:
            chunks.extend(chunkers.enrich(d, chunking.make_chunks(d, strategy, size, overlap), enrich))
        row = {"config": label, "chunks": len(chunks),
               "avg_tokens": sum(tokens.count(c.text) for c in chunks) / len(chunks),
               "cut_mid_sentence": boundary_stats(chunks)}
        for k in a.top_k:
            r = evaluate(chunks, questions, k, a.budget, expand, neighbors)
            row[f"k{k}"] = r
        row["seconds"] = time.time() - t0
        results.append(row)

    base = results[0]
    k_main = a.top_k[0]
    lines = [f"## Benchmark chunkingu ({a.format.upper()}, BM25, top {k_main}; rozpočet {a.budget} tokenů)", "",
             "| Konfigurace | Úseků | Ø tokenů | Useknuté věty | Zdroj@k | MRR | Fakta | Úplné odpovědi | Ø tokenů kontextu | Fakta @rozpočet | Úplné @rozpočet |",
             "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        m, b = r[f"k{k_main}"], base[f"k{k_main}"]
        delta = "" if r is base else f" ({(m['complete'] - b['complete']) * 100:+.0f} b.)"
        lines.append(f"| {r['config']} | {r['chunks']} | {r['avg_tokens']:.0f} | {r['cut_mid_sentence']:.0%} | "
                     f"{m['hit']:.0%} | {m['mrr']:.2f} | {m['facts']:.0%} | **{m['complete']:.0%}**{delta} | "
                     f"{m['ctx_tokens']:.0f} | {m['facts_budget']:.0%} | {m['complete_budget']:.0%} |")
    for k in a.top_k[1:]:
        lines += ["", f"Top {k}: " + ", ".join(f"{r['config']} {r[f'k{k}']['complete']:.0%}" for r in results)]
    types = sorted({t for r in results for t in r[f"k{k_main}"]["per_type"]})
    lines += ["", f"### Podíl nalezených faktů podle typu otázky (top {k_main})", "",
              "| Konfigurace | " + " | ".join(types) + " |", "|---" * (len(types) + 1) + "|"]
    for r in results:
        pt = r[f"k{k_main}"]["per_type"]
        lines.append(f"| {r['config']} | " + " | ".join(f"{pt.get(t, 0):.0%}" for t in types) + " |")
    report = "\n".join(lines)
    print(report)

    if a.details:
        print("\nChybějící fakta (top {}):".format(k_main))
        for r in results:
            print(f"\n[{r['config']}]")
            for d in r[f"k{k_main}"]["details"]:
                if d["chybi"]:
                    print(f"  {d['id']} {d['typ']:<8} {d['fakta']}  chybí: {d['chybi']}")

    a.out.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    (a.out / f"chunk_benchmark_{a.format}_{stamp}.md").write_text(report + "\n", encoding="utf-8")
    with (a.out / f"chunk_benchmark_{a.format}_{stamp}.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["config", "id", "typ", "fakta", "chybi", "zdroj_poradi"])
        for r in results:
            for d in r[f"k{k_main}"]["details"]:
                w.writerow([r["config"], d["id"], d["typ"], d["fakta"], d["chybi"], d["zdroj_poradi"]])
    print(f"\nUloženo: {a.out / f'chunk_benchmark_{a.format}_{stamp}.md'}")


if __name__ == "__main__":
    main()
