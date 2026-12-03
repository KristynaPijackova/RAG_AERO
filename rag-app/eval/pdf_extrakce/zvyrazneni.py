"""Vyčte z PDF text označený jako změna (zvýrazněný barevným pozadím).

Zvýraznění v dokumentech LP nejsou PDF anotace, ale vyplněné obdélníky
vykreslené pod textem (typicky žluté). Skript najde tyto obdélníky
a vybere slova, jejichž střed leží uvnitř nich. Navíc vyčte i případné
anotace typu Highlight / Underline, kdyby je některý dokument měl.

Použití:
    python zvyrazneni.py dokument.pdf [vystup.md] [--barva 1,1,0]
"""
import argparse
from pathlib import Path

import pymupdf


def najdi_zmeny(pdf_path: str, barva=(1.0, 1.0, 0.0)):
    doc = pymupdf.open(pdf_path)
    vysledky = []  # (strana, zvýrazněný text, celý odstavec)
    for page in doc:
        rects = [
            d["rect"] for d in page.get_drawings()
            if d.get("fill") and tuple(round(c, 2) for c in d["fill"]) == barva
        ]
        # anotace (Highlight=8, Underline=9, StrikeOut=11, Squiggly=10)
        for a in page.annots() or []:
            if a.type[0] in (8, 9, 10, 11):
                v = a.vertices or []
                quads = [pymupdf.Quad(v[i:i + 4]).rect for i in range(0, len(v), 4)]
                rects.extend(quads or [a.rect])
        if not rects:
            continue

        words = page.get_text("words")  # x0,y0,x1,y1,slovo,blok,řádek,č.slova
        hit = set()
        for i, w in enumerate(words):
            r = pymupdf.Rect(w[:4])
            stred = pymupdf.Point((r.x0 + r.x1) / 2, (r.y0 + r.y1) / 2)
            if any(R.contains(stred) for R in rects):
                hit.add(i)

        # po blocích (odstavec / buňka tabulky); nesouvislé části oddělit „…“
        bloky = {}
        for i, w in enumerate(words):
            bloky.setdefault(w[5], []).append(i)
        for blok, idx in bloky.items():
            if not any(i in hit for i in idx):
                continue
            casti, cur = [], []
            for i in idx:
                if i in hit:
                    cur.append(words[i][4])
                elif cur:
                    casti.append(" ".join(cur)); cur = []
            if cur:
                casti.append(" ".join(cur))
            kontext = " ".join(words[i][4] for i in idx)
            vysledky.append((page.number + 1, " … ".join(casti), kontext))
    return vysledky


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("pdf")
    ap.add_argument("vystup", nargs="?")
    ap.add_argument("--barva", default="1,1,0", help="RGB 0–1, výchozí žlutá")
    a = ap.parse_args()
    barva = tuple(float(x) for x in a.barva.split(","))

    zmeny = najdi_zmeny(a.pdf, barva)
    radky = [f"# Změny vyznačené v {Path(a.pdf).name}", "",
             f"Nalezeno zvýrazněných míst: {len(zmeny)}", "",
             "| Str. | Změněný text | Kontext (celý odstavec / buňka) |",
             "|---|---|---|"]
    for s, t, k in zmeny:
        k = "" if k == t else k
        radky.append(f"| {s} | {t.replace('|', '/')} | {k.replace('|', '/')} |")
    md = "\n".join(radky) + "\n"

    out = Path(a.vystup) if a.vystup else Path(a.pdf).with_name(Path(a.pdf).stem + "_zmeny.md")
    out.write_text(md, encoding="utf-8")
    print(f"{len(zmeny)} míst -> {out}")


if __name__ == "__main__":
    main()
