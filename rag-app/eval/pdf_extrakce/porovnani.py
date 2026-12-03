"""
Porovnání výstupů 2+ extraktorů vedle sebe (default: všechny nalezené z azure, cu, cu_search, docling;
první v pořadí je reference = Azure Document Intelligence prebuilt-layout).

Pro každý dokument, který mají všechny zvolené extraktory:
  - počty stran / tabulek / obrázků a čas zpracování,
  - shoda textu celého dokumentu proti referenci (F1 nad slovy, nezávisle na Markdown vs. HTML),
  - párování tabulek s referencí (stejná/sousední strana + nejvyšší shoda obsahu buněk) a pro každý pár:
      rozměry, F1 nad texty buněk (nezávisle na pořadí), shoda po pozicích (jen při stejném tvaru),
  - tabulky nalezené jen některým z extraktorů (typicky tabulka přes 2 strany, nebo layout / formulář),
  - obrázky / diagramy po stranách: počty, typ (chart / mermaid / …), popis a Mermaid/Chart.js, pokud je
    extraktor vrací (Content Understanding prebuilt-documentSearch).

Výstup:
  out/porovnani/report.html  – vedle sebe: výřez z PDF | reference | další extraktory
  out/porovnani/report.md    – souhrnná čísla
  out/porovnani/tabulky.csv  – jeden řádek na (tabulka reference × extraktor) + nespárované
  out/porovnani/obrazky.csv  – počty obrázků po stranách

Pozor: shoda mezi extraktory ≠ správnost. Čísla ukážou, KDE se liší; kdo má pravdu,
rozhodne pohled do report.html (sloupec s výřezem z PDF).

Použití:
    python porovnani.py --out out                          # všechny nalezené
    python porovnani.py --out out --engines azure cu       # jen DI vs. CU
    python porovnani.py --out out --a docling --b azure    # staré volání (2 extraktory)
"""
from __future__ import annotations

import argparse
import csv
import html
import re
from collections import Counter
from pathlib import Path

from spolecne import norm, read_json

MATCH_THRESHOLD = 0.3
DEFAULT_ORDER = ["azure", "cu", "cu_search", "docling"]
NAMES = {"azure": "DI layout", "cu": "CU layout", "cu_search": "CU documentSearch", "docling": "Docling"}


def f1(a: Counter, b: Counter) -> float:
    if not a and not b:
        return 1.0
    common = sum((a & b).values())
    if not common:
        return 0.0
    p, r = common / sum(b.values()), common / sum(a.values())
    return 2 * p * r / (p + r)


def cells(t: dict) -> Counter:
    return Counter(n for row in t["grid"] for x in row if (n := norm(x)))


def words(md: str) -> Counter:
    text = re.sub(r"<[^>]+>", " ", md)
    return Counter(re.findall(r"\w+", norm(text)))


def positional(a: dict, b: dict) -> float | None:
    if (a["n_rows"], a["n_cols"]) != (b["n_rows"], b["n_cols"]):
        return None
    total = same = 0
    for ra, rb in zip(a["grid"], b["grid"]):
        for x, y in zip(ra, rb):
            total += 1
            same += norm(x) == norm(y)
    return same / total if total else 1.0


def pages_close(a: dict, b: dict) -> bool:
    pa, pb = set(a.get("pages") or [a.get("page")]), set(b.get("pages") or [b.get("page")])
    return any(x is not None and y is not None and abs(x - y) <= 1 for x in pa for y in pb)


def match_tables(ta: list[dict], tb: list[dict]):
    """Greedy párování podle F1 buněk. Vrací ({index_a: (tabulka_b, skóre)}, nespárované z b)."""
    cand = []
    for i, a in enumerate(ta):
        ca = cells(a)
        for j, b in enumerate(tb):
            if pages_close(a, b):
                s = f1(ca, cells(b))
                if s >= MATCH_THRESHOLD:
                    cand.append((s, i, j))
    cand.sort(reverse=True)
    used_a, used_b, pairs = set(), set(), {}
    for s, i, j in cand:
        if i not in used_a and j not in used_b:
            used_a.add(i), used_b.add(j)
            pairs[i] = (tb[j], s)
    return pairs, [t for j, t in enumerate(tb) if j not in used_b]


def fmt(x):
    return "–" if x is None else f"{x:.0%}"


def cls(score):
    if score is None:
        return ""
    return "ok" if score >= 0.95 else "warn" if score >= 0.8 else "bad"


CSS = """
body{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#222;background:#fff}
h1{font-size:22px} h2{font-size:18px;margin-top:40px;border-bottom:2px solid #ddd}
h3{font-size:14px;margin:24px 0 6px;padding:2px 4px}
.grid{display:grid;gap:12px;align-items:start}
.grid>div{overflow:auto;border:1px solid #e3e3e3;padding:6px;border-radius:4px}
.lbl{font-size:12px;color:#666;margin-bottom:4px;font-weight:600}
table{border-collapse:collapse;font-size:12px} td,th{border:1px solid #bbb;padding:2px 4px;vertical-align:top}
th{background:#f2f2f2} img{max-width:100%}
.sum td,.sum th{padding:4px 8px;font-size:13px}
.bad{background:#fde8e8} .warn{background:#fff6dc} .ok{background:#e8f6ea}
.figs{display:flex;flex-wrap:wrap;gap:8px} .figs figure{margin:0;max-width:260px}
.figs img{max-height:160px;border:1px solid #ddd}
figcaption{font-size:11px} pre{white-space:pre-wrap;font-size:11px;background:#f7f7f7;padding:4px;max-height:240px;overflow:auto}
.miss{color:#a00;font-style:italic}
"""


def img_tag(base: Path, rep_dir: Path, rel: str | None) -> str:
    if not rel:
        return "<i>bez výřezu</i>"
    path = Path("..") / base.relative_to(rep_dir.parent) / rel
    return f'<img src="{path.as_posix()}">'


def fig_html(f: dict, base: Path, rep_dir: Path) -> str:
    meta = [f"s. {f.get('page')}"]
    if f.get("label"):
        meta.append(html.escape(f["label"]))
    if f.get("caption"):
        meta.append(html.escape(f["caption"][:80]))
    extra = ""
    if f.get("description"):
        extra += f"<details><summary>popis</summary><pre>{html.escape(f['description'])}</pre></details>"
    if f.get("content"):
        what = "Mermaid" if f.get("label") == "mermaid" else "Chart.js" if f.get("label") == "chart" else "obsah"
        extra += f"<details><summary>{what}</summary><pre>{html.escape(f['content'])}</pre></details>"
    return f"<figure>{img_tag(base, rep_dir, f.get('image'))}<figcaption>{' · '.join(meta)}</figcaption>{extra}</figure>"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="out")
    ap.add_argument("--engines", nargs="+", help="podsložky v out/, první = reference")
    ap.add_argument("--a", help="(staré) reference")
    ap.add_argument("--b", help="(staré) druhý extraktor")
    args = ap.parse_args()

    root = Path(args.out)
    if args.engines:
        engines = args.engines
    elif args.a and args.b:
        engines = [args.a, args.b]
    else:
        engines = [e for e in DEFAULT_ORDER if (root / e).is_dir()]
    if len(engines) < 2:
        raise SystemExit(f"Potřebuju aspoň 2 extraktory v {root} (nalezeno: {engines}).")
    ref, others = engines[0], engines[1:]
    label = {e: NAMES.get(e, e) for e in engines}
    dirs = {e: root / e for e in engines}
    rep_dir = root / "porovnani"
    rep_dir.mkdir(parents=True, exist_ok=True)

    docs = sorted(set.intersection(*({p.name for p in d.iterdir() if p.is_dir()} for d in dirs.values())))
    if not docs:
        raise SystemExit(f"Žádný dokument není ve všech složkách {list(dirs.values())}.")

    cols = len(engines) + 1
    md = [f"# Porovnání extrakce: {' vs. '.join(label[e] for e in engines)} (reference {label[ref]})\n"]
    md_head = (["Dokument", "Stran"] + [f"Čas {label[e]}" for e in engines]
               + [f"Tabulek {label[e]}" for e in engines] + [f"Obrázků {label[e]}" for e in engines]
               + sum(([f"{label[e]}: spárováno", f"{label[e]}: F1 buněk", f"{label[e]}: stejný tvar",
                       f"{label[e]}: shoda textu"] for e in others), []))
    md += ["| " + " | ".join(md_head) + " |", "|" + "---|" * len(md_head)]
    summary_rows, body, csv_rows, fig_rows = [], [], [], []
    totals = {e: Counter() for e in engines}

    for name in docs:
        d = {e: dirs[e] / name for e in engines}
        meta = {e: read_json(d[e] / "meta.json", {}) for e in engines}
        tabs = {e: read_json(d[e] / "tables.json", []) for e in engines}
        figs = {e: read_json(d[e] / "figures.json", []) for e in engines}
        text = {e: (d[e] / "document.md").read_text(encoding="utf-8") if (d[e] / "document.md").exists() else ""
                for e in engines}
        n_pages = meta[ref].get("n_pages") or max((m.get("n_pages") or 0) for m in meta.values())

        stats = {}
        matches = {}
        for e in others:
            pairs, only = match_tables(tabs[ref], tabs[e])
            matches[e] = (pairs, only)
            scores = [s for _, s in pairs.values()]
            same = sum((tabs[ref][i]["n_rows"], tabs[ref][i]["n_cols"]) == (t["n_rows"], t["n_cols"])
                       for i, (t, _) in pairs.items())
            stats[e] = {"pairs": len(pairs), "avg": sum(scores) / len(scores) if scores else None,
                        "same": same, "text": f1(words(text[ref]), words(text[e]))}
            totals[e].update(pairs=len(pairs), same=same)
            totals[e]["f1sum"] += sum(scores)
        for e in engines:
            totals[e].update(tables=len(tabs[e]), figures=len(figs[e]), docs=1)

        row = ([name, str(n_pages)] + [f"{meta[e].get('seconds', '?')} s" for e in engines]
               + [str(len(tabs[e])) for e in engines] + [str(len(figs[e])) for e in engines]
               + sum(([str(stats[e]["pairs"]), fmt(stats[e]["avg"]), f"{stats[e]['same']}/{stats[e]['pairs']}",
                       fmt(stats[e]["text"])] for e in others), []))
        md.append("| " + " | ".join(row) + " |")
        cells_html = [html.escape(x) for x in row[:2 + 3 * len(engines)]]
        for e in others:
            s = stats[e]
            cells_html += [str(s["pairs"]), f"<span class='{cls(s['avg'])}'>{fmt(s['avg'])}</span>",
                           f"{s['same']}/{s['pairs']}", f"<span class='{cls(s['text'])}'>{fmt(s['text'])}</span>"]
        summary_rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells_html) + "</tr>")

        # ---- tabulky ----
        body.append(f"<h2 id='{html.escape(name)}'>{html.escape(name)}</h2>")
        grid_style = f"style='grid-template-columns:repeat({cols},minmax(0,1fr))'"
        for i, t in enumerate(tabs[ref]):
            crop = next(((d[e], x.get("image")) for e, x in
                         [(ref, t)] + [(e, matches[e][0][i][0]) for e in others if i in matches[e][0]]
                         if x.get("image")), (d[ref], None))
            head = [f"Strana {t['page']} · {label[ref]} {t['id']} ({t['n_rows']}×{t['n_cols']})"]
            worst = 1.0
            panes = [f"<div><div class='lbl'>Výřez z PDF</div>{img_tag(crop[0], rep_dir, crop[1])}</div>",
                     f"<div><div class='lbl'>{label[ref]}</div>{t['html']}</div>"]
            for e in others:
                if i in matches[e][0]:
                    o, s = matches[e][0][i]
                    pos = positional(t, o)
                    worst = min(worst, s)
                    head.append(f"{label[e]} {o['n_rows']}×{o['n_cols']} F1 {fmt(s)} pozice {fmt(pos)}")
                    panes.append(f"<div><div class='lbl'>{label[e]} {o['id']} · F1 {fmt(s)} · pozice {fmt(pos)}"
                                 f"</div>{o['html']}</div>")
                    csv_rows.append({"dokument": name, "strana": t["page"], "extraktor": e,
                                     "id_ref": t["id"], "id": o["id"],
                                     "tvar_ref": f"{t['n_rows']}x{t['n_cols']}", "tvar": f"{o['n_rows']}x{o['n_cols']}",
                                     "f1_bunek": round(s, 3), "shoda_pozic": None if pos is None else round(pos, 3),
                                     "strany_ref": t.get("pages"), "strany": o.get("pages")})
                else:
                    worst = 0.0
                    head.append(f"{label[e]}: nenalezeno")
                    panes.append(f"<div><div class='lbl'>{label[e]}</div><span class='miss'>nespárováno</span></div>")
                    csv_rows.append({"dokument": name, "strana": t["page"], "extraktor": e, "id_ref": t["id"],
                                     "tvar_ref": f"{t['n_rows']}x{t['n_cols']}", "f1_bunek": 0,
                                     "poznamka": f"jen v {ref}"})
            body.append(f"<h3 class='{cls(worst)}'>{' · '.join(head)}</h3>"
                        f"<div class='grid' {grid_style}>{''.join(panes)}</div>")
        for e in others:
            for o in matches[e][1]:
                csv_rows.append({"dokument": name, "strana": o["page"], "extraktor": e, "id": o["id"],
                                 "tvar": f"{o['n_rows']}x{o['n_cols']}", "f1_bunek": 0,
                                 "poznamka": f"jen v {e} (ne v {ref})"})
                panes = [f"<div><div class='lbl'>Výřez z PDF</div>{img_tag(d[e], rep_dir, o.get('image'))}</div>",
                         f"<div><div class='lbl'>{label[ref]}</div><span class='miss'>nenalezeno</span></div>"]
                panes += [f"<div><div class='lbl'>{label[x]}</div>{o['html'] if x == e else ''}</div>" for x in others]
                body.append(f"<h3 class='bad'>Strana {o['page']} · tabulka v {label[e]}, ne v {label[ref]}: {o['id']} "
                            f"({o['n_rows']}×{o['n_cols']}, strany {o.get('pages')})</h3>"
                            f"<div class='grid' {grid_style}>{''.join(panes)}</div>")

        # ---- obrázky po stranách ----
        pages = sorted({f.get("page") or 0 for e in engines for f in figs[e]})
        if pages:
            body.append("<h3>Obrázky / diagramy po stranách</h3><table class='sum'><tr><th>Strana</th>"
                        + "".join(f"<th>{label[e]}</th>" for e in engines) + "</tr>")
            for p in pages:
                counts = [sum((f.get("page") or 0) == p for f in figs[e]) for e in engines]
                kinds = [", ".join(f"{k}×{v}" for k, v in Counter(f.get("label") or "–" for f in figs[e]
                                                                    if (f.get("page") or 0) == p).items())
                         for e in engines]
                diff = "warn" if len(set(counts)) > 1 else ""
                body.append(f"<tr class='{diff}'><td>{p}</td>" + "".join(
                    f"<td>{c}{' (' + html.escape(k) + ')' if c else ''}</td>" for c, k in zip(counts, kinds)) + "</tr>")
                fig_rows.append({"dokument": name, "strana": p, **{e: c for e, c in zip(engines, counts)}})
            body.append("</table>")
        for e in engines:
            thumbs = "".join(fig_html(f, d[e], rep_dir) for f in figs[e])
            body.append(f"<h3>Obrázky – {label[e]} ({len(figs[e])})</h3><div class='figs'>{thumbs or '<i>žádné</i>'}</div>")

    # ---- celkový souhrn ----
    tot = ["<h2>Celkem</h2><table class='sum'><tr><th>Extraktor</th><th>Tabulek</th><th>Obrázků</th>"
           "<th>Spárováno s ref.</th><th>Prům. F1 buněk</th><th>Stejný tvar</th></tr>"]
    md += ["", "## Celkem", "", "| Extraktor | Tabulek | Obrázků | Spárováno | Prům. F1 buněk | Stejný tvar |",
           "|---|---|---|---|---|---|"]
    for e in engines:
        t = totals[e]
        avg = t["f1sum"] / t["pairs"] if t["pairs"] else None
        r = [label[e] + (" (ref.)" if e == ref else ""), str(t["tables"]), str(t["figures"]),
             "–" if e == ref else f"{t['pairs']}/{totals[ref]['tables']}",
             "–" if e == ref else fmt(avg), "–" if e == ref else f"{t['same']}/{t['pairs']}"]
        md.append("| " + " | ".join(r) + " |")
        tot.append("<tr>" + "".join(f"<td>{html.escape(x)}</td>" for x in r) + "</tr>")
    tot.append("</table>")

    head = "<tr>" + "".join(f"<th>{html.escape(h)}</th>" for h in md_head) + "</tr>"
    page = (f"<!doctype html><meta charset='utf-8'><title>Porovnání extrakce</title><style>{CSS}</style>"
            f"<h1>Porovnání extrakce PDF: {' vs. '.join(label[e] for e in engines)}</h1>"
            f"<p>Reference = <b>{label[ref]}</b>. F1 buněk = shoda textů buněk bez ohledu na pořadí; shoda pozic = "
            f"podíl stejných buněk na stejném místě (jen při stejném tvaru). Zelená ≥ 95 %, žlutá ≥ 80 %, červená méně. "
            f"Shoda ≠ správnost – rozhoduje výřez z PDF.</p>"
            f"{''.join(tot)}<h2>Po dokumentech</h2><div style='overflow:auto'><table class='sum'>{head}"
            f"{''.join(summary_rows)}</table></div>{''.join(body)}")
    (rep_dir / "report.html").write_text(page, encoding="utf-8")
    (rep_dir / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")

    for fname, rows in [("tabulky.csv", csv_rows), ("obrazky.csv", fig_rows)]:
        fields = list(dict.fromkeys(k for r in rows for k in r)) or ["dokument"]
        with open(rep_dir / fname, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=fields, delimiter=";")
            w.writeheader()
            w.writerows(rows)
    print("\n".join(md))
    print(f"\nReport: {(rep_dir / 'report.html').resolve()}")


if __name__ == "__main__":
    main()
