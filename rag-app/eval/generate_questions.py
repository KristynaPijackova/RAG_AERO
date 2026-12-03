"""
Generátor syntetických testovacích otázek z dokumentů v indexu.

K čemu: než dorazí sada otázek od LP (nebo k jejímu rozšíření). Model dostane náhodný úsek
a napíše k němu otázku, jakou by položil běžný uživatel, a odpověď z úseku. Zdroj je známý,
takže jde rovnou měřit vyhledávání (hit@k, MRR).

    python -m eval.generate_questions -n 20 --out /data/questions_synteticke.csv
    python -m eval.generate_questions -n 10 --doc-type smernice --seed 42

DŮLEŽITÉ: syntetické otázky bývají „moc snadné“ (používají slova přímo z textu). Projděte je,
přeformulujte část hovorově a doplňte ručně otázky, na které dokumenty odpověď NEMAJÍ
(očekávaná odpověď NEVÍ). Ostrou evaluaci dělejte na otázkách od uživatelů.

📖 Testovací dotazy a syntetické dotazy v přípravné fázi: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-preparation-phase
"""
from __future__ import annotations

import csv
import json
import random
import re
from pathlib import Path

from app import azure_clients as az
from app import rag
from scripts._common import setup

PROMPT = """Jsi tester chatbota nad firemními dokumenty. Z ÚSEKU vytvoř jednu otázku, kterou by
skutečně položil zaměstnanec, a stručnou odpověď, která v úseku je.
- Otázka nesmí kopírovat formulace z úseku slovo od slova; ptej se přirozeně, česky.
- Otázka musí být zodpověditelná jen z tohoto úseku (žádné „podle tohoto textu“).
- Když úsek nic smysluplného neobsahuje (obsah, rejstřík, záhlaví), vrať {"preskocit": true}.
Vrať pouze JSON: {"otazka": "...", "odpoved": "..."}"""


def sample_chunks(n: int, doc_type: str | None, seed: int | None) -> list[dict]:
    flt = rag.build_filter(doc_type=doc_type)
    body = {"search": "*", "top": 1000, "select": "id,source,page,content"}
    if flt:
        body["filter"] = flt
    candidates = [h for h in az.search(body).get("value", []) if len(h["content"]) > 200]
    rnd = random.Random(seed)
    return rnd.sample(candidates, min(len(candidates), n * 2))     # rezerva na přeskočené


def main() -> None:
    p = setup(__doc__)
    p.add_argument("-n", type=int, default=20, help="kolik otázek vytvořit")
    p.add_argument("--doc-type", default=None, help="jen z dokumentů daného typu")
    p.add_argument("--seed", type=int, default=None, help="pevné náhodné semínko (opakovatelný výběr)")
    p.add_argument("--out", type=Path, default=Path("eval/questions_synteticke.csv"))
    a = p.parse_args()

    rows = []
    for h in sample_chunks(a.n, a.doc_type, a.seed):
        if len(rows) >= a.n:
            break
        raw = az.chat([{"role": "system", "content": PROMPT}, {"role": "user", "content": f"ÚSEK:\n{h['content']}"}],
                      max_completion_tokens=1000)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        try:
            data = json.loads(m.group(0)) if m else {}
        except json.JSONDecodeError:
            data = {}
        if data.get("preskocit") or not data.get("otazka"):
            continue
        source = h["source"].rsplit(".", 1)[0]
        rows.append({"id": f"S{len(rows) + 1}", "otazka": data["otazka"].strip(),
                     "ocekavana_odpoved": str(data.get("odpoved", "")).strip(), "zdroj": source})
        print(f"S{len(rows):<3} {source[:30]:<30} {rows[-1]['otazka'][:80]}", flush=True)

    a.out.parent.mkdir(parents=True, exist_ok=True)
    with a.out.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["id", "otazka", "ocekavana_odpoved", "zdroj"], delimiter=";")
        w.writeheader()
        w.writerows(rows)
    print(f"\n{len(rows)} otázek → {a.out}  (zkontrolujte je a doplňte otázky s odpovědí NEVÍ)")


if __name__ == "__main__":
    main()
