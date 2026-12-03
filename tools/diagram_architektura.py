"""
Vykreslí Plan_pripravy_RAG_workshop → Plan_pripravy_architektura.png (diagram vrstev rag-app).

    python tools/diagram_architektura.py            # přepíše PNG v kořeni projektu

Texty a rozložení se mění přímo v BOXES / ARROWS níže. Kreslí se ve 2× rozlišení a zmenší se
(vyhlazené hrany). Písmo Segoe UI (Windows); jinde se použije výchozí písmo PIL.
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

OUT = Path(__file__).resolve().parent.parent / "Plan_pripravy_architektura.png"
W, H, S = 1344, 974, 2          # cílová velikost a měřítko kreslení

C = {
    "bg": "#FFFFFF", "border": "#D6D5CE", "text": "#1F1F1F", "sub": "#5B5955",
    "blue_fill": "#E5EFFA", "blue_border": "#2A78D6",
    "gray_fill": "#EDEDEC", "gray_border": "#C3C2B7", "arrow": "#C3C2B7",
}

FONT_DIR = Path("C:/Windows/Fonts")


def font(bold: bool, size: int):
    name = "segoeuib.ttf" if bold else "segoeui.ttf"
    try:
        return ImageFont.truetype(str(FONT_DIR / name), size * S)
    except OSError:
        return ImageFont.load_default()


# (x1, y1, x2, y2, nadpis, podnadpis, styl)
BOXES = [
    (248, 107, 636, 190, "Frontend (HTML + JS)", None, "white"),
    (796, 107, 1184, 190, "CLI skripty (rag.ps1 z notebooku)", None, "white"),
    (248, 248, 636, 331, "API (main.py, FastAPI)", None, "white"),
    (265, 389, 1078, 488, "rag.py", "ingest() · retrieve() · answer()", "white"),
    (62, 559, 433, 657, "chunking.py", "extract_pages(), chunk_*()", "blue"),
    (486, 559, 857, 657, "azure_clients: Search", "ensure_index(), search()", "blue"),
    (910, 559, 1282, 657, "azure_clients: OpenAI", "embed(), chat()", "blue"),
    (62, 750, 433, 848, "Document Intelligence", "zatím není v infra", "gray"),
    (486, 750, 857, 848, "Azure AI Search", "index, vektor + hybrid", "gray"),
    (910, 750, 1282, 848, "Azure OpenAI", "chat + embeddingy", "gray"),
]
CONTAINER = (42, 707, 1301, 918, "Azure · privátní endpointy + IP allowlist pro notebook · přihlášení přes Entra ID")
ARROWS = [  # (x1, y1, x2, y2) – šipka míří na (x2, y2)
    (442, 191, 442, 247), (442, 332, 442, 388), (990, 191, 990, 388),
    (318, 489, 318, 558), (672, 489, 672, 558), (1025, 489, 1025, 558),
    (858, 607, 909, 607),
    (248, 658, 248, 749), (672, 658, 672, 749), (1097, 658, 1097, 749),
]
TITLE = (43, 32, "Frontend jen skládá samostatné funkce")


def s(*v):
    return [int(round(x * S)) for x in v]


def centered(d, cx, cy, text, f, fill):
    l, t, r, b = d.textbbox((0, 0), text, font=f)
    d.text((cx * S - (r - l) / 2 - l, cy * S - (b - t) / 2 - t), text, font=f, fill=fill)


def arrow(d, x1, y1, x2, y2):
    d.line(s(x1, y1, x2, y2), fill=C["arrow"], width=2 * S)
    hw, hl = 6, 10
    if x1 == x2:   # svislá
        sign = 1 if y2 > y1 else -1
        d.polygon([tuple(s(x2, y2)), tuple(s(x2 - hw, y2 - sign * hl)), tuple(s(x2 + hw, y2 - sign * hl))], fill=C["arrow"])
    else:          # vodorovná
        sign = 1 if x2 > x1 else -1
        d.polygon([tuple(s(x2, y2)), tuple(s(x2 - sign * hl, y2 - hw)), tuple(s(x2 - sign * hl, y2 + hw))], fill=C["arrow"])


def main():
    img = Image.new("RGB", (W * S, H * S), C["bg"])
    d = ImageDraw.Draw(img)
    f_title, f_head, f_sub, f_foot = font(True, 24), font(True, 21), font(False, 19), font(False, 18)

    d.text(tuple(s(TITLE[0], TITLE[1])), TITLE[2], font=f_title, fill=C["text"])

    x1, y1, x2, y2, foot = CONTAINER
    d.rounded_rectangle(s(x1, y1, x2, y2), radius=14 * S, fill=C["gray_fill"], outline=C["gray_border"], width=2 * S)
    centered(d, (x1 + x2) / 2, y2 - 28, foot, f_foot, C["sub"])

    for a in ARROWS:
        arrow(d, *a)

    for x1, y1, x2, y2, head, sub, style in BOXES:
        fill, outline, width = {
            "white": ("#FFFFFF", C["border"], 2),
            "blue": (C["blue_fill"], C["blue_border"], 3),
            "gray": (C["gray_fill"], C["gray_border"], 2),
        }[style]
        d.rounded_rectangle(s(x1, y1, x2, y2), radius=12 * S, fill=fill, outline=outline, width=width * S)
        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
        if sub:
            centered(d, cx, cy - 16, head, f_head, C["text"])
            centered(d, cx, cy + 17, sub, f_sub, C["sub"])
        else:
            centered(d, cx, cy, head, f_head, C["text"])

    img.resize((W, H), Image.LANCZOS).save(OUT, optimize=True)
    print(f"OK {OUT}")


if __name__ == "__main__":
    main()
