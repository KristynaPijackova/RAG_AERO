"""
Vykreslí diagram „Jak RAG funguje: dvě fáze“ (mermaid blok v RAG_a_Azure_AI_Search.md) jako PNG pro .docx:

    python tools/diagram_rag_flow.py        # → RAG_a_Azure_AI_Search_diagram1.png

tools/md2docx.py vloží n-tý ```mermaid blok dokumentu X.md jako obrázek X_diagram<n>.png, pokud existuje.
Při změně mermaid bloku v .md upravte i NODES níže. Styl stejný jako tools/diagram_architektura.py.
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent.parent / "RAG_a_Azure_AI_Search_diagram1.png"
W, H, S = 1400, 760, 2
C = {
    "bg": "#FFFFFF", "border": "#D6D5CE", "text": "#1F1F1F", "sub": "#5B5955",
    "lane_fill": "#EDEDEC", "lane_border": "#C3C2B7", "arrow": "#A9A89F",
    "blue_fill": "#E5EFFA", "blue_border": "#2A78D6",
}
FONTS = Path("C:/Windows/Fonts")


def font(bold, size):
    try:
        return ImageFont.truetype(str(FONTS / ("segoeuib.ttf" if bold else "segoeui.ttf")), size * S)
    except OSError:
        return ImageFont.load_default()


F_LANE, F_HEAD, F_SUB = font(True, 24), font(True, 23), font(False, 20)

# mřížka: 5 sloupců
NW, NH, GAP, X0 = 232, 96, 38, 45
def col_x(c): return X0 + c * (NW + GAP)

LANE1 = (25, 20, W - 25, 250, "Ingest – jednou na dokument")
LANE2 = (25, 290, W - 25, H - 20, "Dotaz – při každé otázce")
R1, R2A, R2B = 105, 395, 575            # horní hrana řad uzlů

# id: (sloupec, y, nadpis, [podřádky], styl)
NODES = {
    "D": (0, R1, "Dokument", ["PDF, DOCX, TXT"], "white"),
    "E": (1, R1, "Extrakce textu", ["(+ OCR, tabulky)"], "white"),
    "C": (2, R1, "Chunking", ["úseky ~500 tokenů"], "white"),
    "V": (3, R1, "Embedding", ["text → vektor"], "white"),
    "X": (4, R1, "Azure AI Search", ["index"], "blue"),
    "U": (0, R2A, "Otázka uživatele", [], "white"),
    "QE": (1, R2A, "Embedding dotazu", [], "white"),
    "S": (2, R2A, "Vyhledání", ["keyword + vektor"], "white"),
    "R": (3, R2A, "Semantic ranker", ["přeřazení"], "white"),
    "P": (3, R2B, "Prompt", ["instrukce + top K", "úryvků + otázka"], "white"),
    "L": (2, R2B, "LLM", ["(Azure OpenAI)"], "blue"),
    "A": (1, R2B, "Odpověď + citace", [], "white"),
}
EDGES = [("D", "E"), ("E", "C"), ("C", "V"), ("V", "X"), ("U", "QE"), ("QE", "S"), ("S", "R"),
         ("R", "P"), ("P", "L"), ("L", "A")]


def s(*v): return [int(round(x * S)) for x in v]


def box(n):
    c, y, *_ = NODES[n]
    x = col_x(c)
    return x, y, x + NW, y + NH


def centered(d, cx, cy, text, f, fill):
    l, t, r, b = d.textbbox((0, 0), text, font=f)
    d.text((cx * S - (r - l) / 2 - l, cy * S - (b - t) / 2 - t), text, font=f, fill=fill)


def head(d, x, y, dx, dy):
    hw, hl = 7, 12
    if dx:
        d.polygon([tuple(s(x, y)), tuple(s(x - dx * hl, y - hw)), tuple(s(x - dx * hl, y + hw))], fill=C["arrow"])
    else:
        d.polygon([tuple(s(x, y)), tuple(s(x - hw, y - dy * hl)), tuple(s(x + hw, y - dy * hl))], fill=C["arrow"])


def edge(d, a, b):
    ax1, ay1, ax2, ay2 = box(a); bx1, by1, bx2, by2 = box(b)
    if ay1 == by1:                                   # vodorovně
        y = (ay1 + ay2) / 2
        if bx1 > ax2: x1, x2, dx = ax2 + 2, bx1 - 2, 1
        else: x1, x2, dx = ax1 - 2, bx2 + 2, -1
        d.line(s(x1, y, x2, y), fill=C["arrow"], width=3 * S); head(d, x2, y, dx, 0)
    else:                                            # svisle dolů
        x = (ax1 + ax2) / 2
        d.line(s(x, ay2 + 2, x, by1 - 2), fill=C["arrow"], width=3 * S); head(d, x, by1 - 2, 0, 1)


def dashed(d, pts, dash=12, gap=9):
    for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
        length = abs(x2 - x1) + abs(y2 - y1); pos = 0.0
        while pos < length:
            e = min(pos + dash, length); f0, f1 = pos / length, e / length
            d.line(s(x1 + (x2 - x1) * f0, y1 + (y2 - y1) * f0, x1 + (x2 - x1) * f1, y1 + (y2 - y1) * f1),
                   fill=C["arrow"], width=3 * S)
            pos += dash + gap


def main():
    img = Image.new("RGB", (W * S, H * S), C["bg"]); d = ImageDraw.Draw(img)
    for x1, y1, x2, y2, title in (LANE1, LANE2):
        d.rounded_rectangle(s(x1, y1, x2, y2), radius=16 * S, fill=C["lane_fill"], outline=C["lane_border"], width=2 * S)
        d.text(tuple(s(x1 + 22, y1 + 18)), title, font=F_LANE, fill=C["text"])

    for a, b in EDGES:
        edge(d, a, b)
    # index → vyhledání (čárkovaně): z X dolů do mezery nad řadou dotazu, doleva nad S, dolů do S
    xx1, _, xx2, xy2 = box("X"); sx1, sy1, sx2, _ = box("S")
    ymid = R2A - 32
    dashed(d, [((xx1 + xx2) / 2, xy2 + 2), ((xx1 + xx2) / 2, ymid), ((sx1 + sx2) / 2, ymid), ((sx1 + sx2) / 2, sy1 - 14)])
    head(d, (sx1 + sx2) / 2, sy1 - 2, 0, 1)

    for n, (c, y, title, subs, style) in NODES.items():
        x1, y1, x2, y2 = box(n)
        fill, outline, wd = (C["blue_fill"], C["blue_border"], 3) if style == "blue" else ("#FFFFFF", C["border"], 2)
        d.rounded_rectangle(s(x1, y1, x2, y2), radius=12 * S, fill=fill, outline=outline, width=wd * S)
        lines = [(title, F_HEAD, C["text"])] + [(t, F_SUB, C["sub"]) for t in subs]
        step = 27; cy0 = (y1 + y2) / 2 - step * (len(lines) - 1) / 2
        for k, (t, f, col) in enumerate(lines):
            centered(d, (x1 + x2) / 2, cy0 + k * step, t, f, col)

    img.resize((W, H), Image.LANCZOS).save(OUT, optimize=True)
    print(f"OK {OUT.name}")


if __name__ == "__main__":
    main()
