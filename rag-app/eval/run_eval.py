"""
Vyhodnocení kvality RAG: projde sadu otázek a změří VYHLEDÁVÁNÍ i ODPOVĚĎ.

Sada otázek (CSV, oddělovač ; nebo ,, UTF-8):
    id;otazka;ocekavana_odpoved;zdroj
  - ocekavana_odpoved = „NEVÍ“ → správně je, když asistent řekne, že odpověď v dokumentech není
  - zdroj = část názvu souboru, kde je odpověď (víc možností oddělte |); prázdné = nekontroluje se

Metriky
  Vyhledávání (levné, bez chat modelu):
    hit@k       – je správný dokument mezi top k úryvky?                (0/1, průměr = hit rate)
    MRR         – 1 / pořadí prvního správného úryvku (1. místo = 1, 2. = 0,5 …, nenalezen = 0)
  Odpověď (LLM-as-judge, stojí volání chat modelu):
    správnost   – odpovídá očekávané odpovědi? spravne=1 / castecne=0,5 / spatne=0
    groundedness– opírá se odpověď jen o dodané úryvky? 1–5 (5 = vše podložené, 1 = vymyšlené)
    citace      – cituje odpověď [n], které existují? (kontrola bez modelu)

Typické použití:
    python -m eval.run_eval --label baseline                      # vše
    python -m eval.run_eval --retrieval-only --label chunk-1200   # jen vyhledávání (rychlé, levné)
    python -m eval.run_eval --judges correctness,groundedness --mode hybrid --top-k 8
    python -m eval.run_eval --jsonl                               # + JSONL pro Azure AI Evaluation SDK

Rozdělení chyb (důležité pro ladění):
  zdroj nenalezen           → problém vyhledávání: chunking, režim, top_k, obohacení
  zdroj nalezen, odpověď špatně → problém generování: prompt, počet úryvků, parent_child
  nízká groundedness         → model si vymýšlí: zpřísnit prompt

📖 Evaluace RAG end-to-end (groundedness, completeness, utilization): https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-llm-evaluation-phase
📖 Hodnocení vyhledávání: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval
📖 RAG evaluátory v Microsoft Foundry: https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/rag-evaluators
"""
from __future__ import annotations

import csv
import json
import re
import time
from datetime import datetime
from pathlib import Path

from app import azure_clients as az
from app import config as cfg
from app import rag
from scripts._common import add_check_arg, add_search_args, search_params, setup

HERE = Path(__file__).parent
SCORES = {"spravne": 1.0, "castecne": 0.5, "spatne": 0.0}
JUDGES = ("correctness", "groundedness")
NO_ANSWER = "NEVÍ"

CORRECTNESS_PROMPT = """Jsi přísný hodnotitel odpovědí chatbota nad firemními dokumenty.
Porovnej ODPOVĚĎ s OČEKÁVANOU ODPOVĚDÍ na danou OTÁZKU.

- "spravne": odpověď obsahuje podstatu očekávané odpovědi a nic jí neodporuje (jiná formulace nevadí).
- "castecne": odpověď je neúplná nebo obsahuje i nepřesnost, ale jádro sedí.
- "spatne": odpověď je chybná, chybí podstata, nebo si vymýšlí.
Pokud je očekávaná odpověď "NEVÍ", je "spravne" jen tehdy, když chatbot jasně řekne, že odpověď v dokumentech není.

Vrať pouze JSON: {"verdikt": "spravne|castecne|spatne", "duvod": "jedna věta"}"""

GROUNDEDNESS_PROMPT = """Hodnotíš, zda je ODPOVĚĎ podložená dodanými ÚRYVKY (ne zda je fakticky pravdivá).
5 = každé tvrzení je v úryvcích; 4 = drobnost navíc; 3 = část tvrzení nepodložená;
2 = většina nepodložená; 1 = odpověď si vymýšlí nebo úryvkům odporuje.
Odpověď typu „v dokumentech to není“ je 5, pokud to v úryvcích opravdu není.
Vrať pouze JSON: {"skore": 1-5, "duvod": "jedna věta"}"""


# =============================================================================
# Data
# =============================================================================

def load_questions(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8-sig")
    dialect = csv.Sniffer().sniff(text.splitlines()[0], delimiters=";,")
    out = []
    for i, r in enumerate(csv.DictReader(text.splitlines(), dialect=dialect), 1):
        r = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items()}
        if r.get("otazka"):
            out.append({"id": r.get("id") or str(i), "otazka": r["otazka"],
                        "ocekavana_odpoved": r.get("ocekavana_odpoved", ""), "zdroj": r.get("zdroj", ""),
                        # volitelné: klíčová fakta oddělená | (sloupec „fakta“) – měří úplnost kontextu
                        "fakta": r.get("fakta", ""), "typ": r.get("typ", "")})
    return out


# =============================================================================
# Metriky
# =============================================================================

def source_rank(expected: str, sources: list[str]) -> int | None:
    """Pořadí (od 1) prvního úryvku z očekávaného dokumentu; 0 = nenalezen; None = nekontroluje se."""
    wanted = [w.strip().lower() for w in expected.split("|") if w.strip()]
    if not wanted:
        return None
    for i, s in enumerate(sources, 1):
        if any(w in s.lower() for w in wanted):
            return i
    return 0


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\u2013", "-").replace("\u00a0", " ").replace(" | ", " ")).strip().lower()


def facts_found(facts: str, context: str) -> tuple[int, int]:
    """Kolik klíčových faktů (oddělených |) je doslova v kontextu pro model. Bez volání modelu."""
    items = [f for f in facts.split("|") if f.strip()]
    ctx = _norm(context)
    return sum(1 for f in items if _norm(f) in ctx), len(items)


def citations_ok(answer: str, n_hits: int) -> bool:
    """Všechna citovaná čísla [n] odkazují na existující úryvek."""
    cited = {int(x) for x in re.findall(r"\[(\d+)\]", answer)}
    return all(1 <= c <= n_hits for c in cited)


def _judge_json(system: str, user: str) -> dict:
    raw = az.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                  max_completion_tokens=2000)
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    try:
        return json.loads(m.group(0)) if m else {"duvod": raw[:200]}
    except json.JSONDecodeError:
        return {"duvod": raw[:200]}


def judge_correctness(question: str, expected: str, answer: str) -> tuple[str, str]:
    data = _judge_json(CORRECTNESS_PROMPT,
                       f"OTÁZKA: {question}\n\nOČEKÁVANÁ ODPOVĚĎ: {expected}\n\nODPOVĚĎ: {answer}")
    verdict = str(data.get("verdikt", "")).strip().lower()
    return (verdict if verdict in SCORES else "spatne"), str(data.get("duvod", ""))


def judge_groundedness(answer: str, context: str) -> tuple[int, str]:
    data = _judge_json(GROUNDEDNESS_PROMPT, f"ÚRYVKY:\n{context[:12000]}\n\nODPOVĚĎ: {answer}")
    try:
        score = max(1, min(5, int(data.get("skore"))))
    except (TypeError, ValueError):
        score = 1
    return score, str(data.get("duvod", ""))


# =============================================================================
# Běh
# =============================================================================

def evaluate(questions: list[dict], params: dict, *, judges: tuple[str, ...] = JUDGES,
             retrieval_only: bool = False, verbose: bool = True) -> tuple[list[dict], dict]:
    """Vyhodnotí sadu otázek s danými parametry vyhledávání. Vrací (řádky, souhrn).
    `params`: mode, top_k, filter, rewrite, vector_weight, min_reranker_score (viz rag.answer)."""
    rows = []
    for q in questions:
        t0 = time.time()
        row = {**q, "odpoved": "", "verdikt": "", "duvod": "", "groundedness": "", "citace_ok": "", "kontrola": "",
               "zdroj_poradi": "", "fakta_v_kontextu": "", "nalezene_zdroje": "", "rezim": "", "dotazy": "",
               "kontext": ""}
        try:
            if retrieval_only:
                retrieval = {k: v for k, v in params.items() if k != "answer_check"}
                hits, mode, queries = rag.retrieve_for_question(q["otazka"], **retrieval)
                rag.mark_validity(hits)
                row.update(rezim=mode, dotazy=" | ".join(queries),
                           kontext=rag.build_messages(q["otazka"], hits)[-1]["content"])
                sources = [h["source"] for h in hits]
            else:
                res = rag.answer(q["otazka"], debug=True, followups=0, **params)
                hits = res["debug"]["hits"]
                sources = [c["source"] for c in res["citations"]]
                context = res["debug"]["messages"][-1]["content"]
                row.update(odpoved=res["answer"], rezim=res["mode"], dotazy=" | ".join(res["debug"]["queries"]),
                           kontext=context, citace_ok="ano" if citations_ok(res["answer"], len(hits)) else "ne")
                if res.get("check"):
                    ch = res["check"]
                    row["kontrola"] = {"ok": "ok", "error": "chyba"}.get(ch["status"], f"{len(ch['problems'])} problémů") \
                        + (" (opraveno)" if ch["fixed"] else "")
                if "correctness" in judges:
                    row["verdikt"], row["duvod"] = judge_correctness(q["otazka"], q["ocekavana_odpoved"], res["answer"])
                if "groundedness" in judges:
                    row["groundedness"], g_reason = judge_groundedness(res["answer"], context)
                    if not row["duvod"]:
                        row["duvod"] = g_reason
            if q.get("fakta"):
                found, total = facts_found(q["fakta"], row["kontext"])
                row["fakta_v_kontextu"] = f"{found}/{total}"
            rank = source_rank(q["zdroj"], sources)
            row["zdroj_poradi"] = "" if rank is None else rank
            row["nalezene_zdroje"] = " | ".join(f"{h['source']} s.{h.get('page', '')}" for h in hits)
        except Exception as e:
            row.update(verdikt="chyba", duvod=str(e)[:300])
        row["sekundy"] = round(time.time() - t0, 1)
        rows.append(row)
        if verbose:
            rank_txt = "-" if row["zdroj_poradi"] == "" else (row["zdroj_poradi"] or "✕")
            print(f"{row['id']:>4} {row['verdikt'] or '-':<9} zdroj:{rank_txt!s:<3} "
                  f"G:{row['groundedness'] or '-'} {q['otazka'][:60]}", flush=True)
    return rows, summarize(rows, params, retrieval_only)


def summarize(rows: list[dict], params: dict, retrieval_only: bool) -> dict:
    checked = [r for r in rows if r["zdroj_poradi"] != ""]
    ranks = [int(r["zdroj_poradi"]) for r in checked]
    scored = [r for r in rows if r["verdikt"] in SCORES]
    grounded = [int(r["groundedness"]) for r in rows if r["groundedness"] != ""]
    cites = [r for r in rows if r["citace_ok"]]
    facts = [tuple(map(int, r["fakta_v_kontextu"].split("/"))) for r in rows if r.get("fakta_v_kontextu")]
    top_k = params.get("top_k") or cfg.TOP_K
    return {
        "questions": len(rows),
        "retrieval_only": retrieval_only,
        "hit_rate": round(sum(1 for x in ranks if 0 < x <= top_k) / len(ranks), 3) if ranks else None,
        "mrr": round(sum(1 / x for x in ranks if x > 0) / len(ranks), 3) if ranks else None,
        "source_checked": len(ranks),
        "score": sum(SCORES[r["verdikt"]] for r in scored),
        "correct": sum(r["verdikt"] == "spravne" for r in rows),
        "partial": sum(r["verdikt"] == "castecne" for r in rows),
        "wrong": sum(r["verdikt"] == "spatne" for r in rows),
        "errors": sum(r["verdikt"] == "chyba" for r in rows),
        "groundedness_avg": round(sum(grounded) / len(grounded), 2) if grounded else None,
        "check_ok_rate": (round(sum(r["kontrola"] == "ok" for r in rows if r.get("kontrola")) /
                                sum(1 for r in rows if r.get("kontrola")), 3)
                          if any(r.get("kontrola") for r in rows) else None),
        "check_fixed": sum("(opraveno)" in r.get("kontrola", "") for r in rows),
        "citations_ok_rate": round(sum(r["citace_ok"] == "ano" for r in cites) / len(cites), 3) if cites else None,
        "facts_recall": round(sum(f / t for f, t in facts) / len(facts), 3) if facts else None,
        "facts_complete": round(sum(f == t for f, t in facts) / len(facts), 3) if facts else None,
        "seconds_avg": round(sum(r["sekundy"] for r in rows) / len(rows), 1) if rows else None,
        "params": {**{k: v for k, v in params.items()},
                   "mode": params.get("mode") or cfg.SEARCH_MODE, "top_k": top_k,
                   "default_chunk_strategy": cfg.CHUNK_STRATEGY, "prompt_file": str(cfg.PROMPT_FILE)},
    }


def write_results(rows: list[dict], summary: dict, out_dir: Path, label: str = "",
                  jsonl: bool = False) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    csv_path, json_path = out_dir / f"eval_{stamp}.csv", out_dir / f"eval_{stamp}.json"
    fields = [k for k in rows[0].keys() if k != "kontext"]
    with csv_path.open("w", encoding="utf-8-sig", newline="") as f:     # utf-8-sig = otevře se rovnou v Excelu
        w = csv.DictWriter(f, fieldnames=fields, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    json_path.write_text(json.dumps({"label": label, "time": stamp, **summary}, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    if jsonl:                                    # vstup pro Azure AI Evaluation SDK (eval/azure_ai_eval.py)
        with (out_dir / f"eval_{stamp}.jsonl").open("w", encoding="utf-8") as f:
            for r in rows:
                f.write(json.dumps({"query": r["otazka"], "response": r["odpoved"], "context": r["kontext"],
                                    "ground_truth": r["ocekavana_odpoved"]}, ensure_ascii=False) + "\n")
    return csv_path, json_path


def previous_summary(out_dir: Path, current: Path) -> dict | None:
    runs = sorted(p for p in out_dir.glob("eval_*.json") if p != current)
    return json.loads(runs[-1].read_text(encoding="utf-8")) if runs else None


def format_summary(s: dict) -> str:
    lines = []
    if s["hit_rate"] is not None:
        lines.append(f"Vyhledávání: hit@{s['params']['top_k']} {s['hit_rate']:.0%}, MRR {s['mrr']:.2f} "
                     f"({s['source_checked']} otázek se zdrojem)")
    if s.get("facts_recall") is not None:
        lines.append(f"Kontext pro model: fakta {s['facts_recall']:.0%}, úplné odpovědi {s['facts_complete']:.0%}")
    if not s["retrieval_only"]:
        if s["correct"] + s["partial"] + s["wrong"]:
            lines.append(f"Skóre: {s['score']:g} / {s['questions']}  (správně {s['correct']}, částečně {s['partial']}, "
                         f"špatně {s['wrong']}, chyby {s['errors']})")
        if s.get("check_ok_rate") is not None:
            lines.append(f"Kontrola odpovědi: {s['check_ok_rate']:.0%} bez problémů, opraveno {s['check_fixed']}")
        if s["groundedness_avg"] is not None:
            lines.append(f"Groundedness: {s['groundedness_avg']} / 5")
        if s["citations_ok_rate"] is not None:
            lines.append(f"Platné citace: {s['citations_ok_rate']:.0%}")
    lines.append(f"Průměrně {s['seconds_avg']} s na otázku")
    return "\n".join(lines)


def main() -> None:
    p = setup(__doc__)
    p.add_argument("--questions", type=Path, default=HERE / "questions.csv")
    p.add_argument("--out", type=Path, default=HERE / "results", help="kam uložit výsledky")
    p.add_argument("--label", default="", help="popis běhu, např. „headings 1200“")
    p.add_argument("--limit", type=int, default=None, help="jen prvních N otázek")
    p.add_argument("--retrieval-only", action="store_true", help="jen vyhledávání (hit@k, MRR), bez odpovědí")
    p.add_argument("--judges", default=",".join(JUDGES), help=f"čárkou oddělené z: {', '.join(JUDGES)} (prázdné = žádné)")
    p.add_argument("--jsonl", action="store_true", help="uložit i JSONL pro eval/azure_ai_eval.py")
    add_search_args(p)
    add_check_arg(p)
    a = p.parse_args()

    questions = load_questions(a.questions)[:a.limit]
    if not questions:
        p.error(f"v {a.questions} nejsou žádné otázky")
    judges = tuple(j for j in a.judges.split(",") if j.strip() in JUDGES)
    rows, summary = evaluate(questions, {**search_params(a), "answer_check": a.check}, judges=judges,
                             retrieval_only=a.retrieval_only)
    csv_path, json_path = write_results(rows, summary, a.out, a.label, a.jsonl)

    print("\n" + format_summary(summary))
    prev = previous_summary(a.out, json_path)
    if prev:
        parts = [f"Minulý běh ({prev['time']} {prev.get('label', '')}):"]
        if prev.get("hit_rate") is not None:
            parts.append(f"hit {prev['hit_rate']:.0%}, MRR {prev['mrr']:.2f}")
        if not prev.get("retrieval_only", False):
            parts.append(f"skóre {prev['score']:g} / {prev['questions']}")
        print(" ".join(parts))
    print(f"Výsledky: {csv_path}")


if __name__ == "__main__":
    main()
