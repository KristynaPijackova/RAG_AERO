"""
Společný výstupní formát pro obě extrakce (Docling i Azure), aby šly porovnat 1:1.

out/<engine>/<dokument>/
    document.md     – celý dokument jako Markdown
    tables.json     – [{id, page, pages, n_rows, n_cols, caption, grid: [[text]], html}]
    figures.json    – [{id, page, caption, label, image}]   (image = relativní cesta k PNG)
    figures/*.png   – výřezy obrázků / diagramů
    meta.json       – {engine, seconds, n_pages, n_tables, n_figures, ...}
    raw.json        – nativní výstup knihovny/služby (pro ladění)

grid = matice rows × cols; buňka přes více řádků/sloupců (span) má text zopakovaný
ve všech pozicích, které pokrývá – tak to dělá Docling a stejně to skládáme z Azure.
"""
from __future__ import annotations

import html
import json
import re
import unicodedata
from pathlib import Path


def write_json(path: Path, data) -> None:
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def read_json(path: Path, default=None):
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def list_pdfs(inputs: list[str]) -> list[Path]:
    """Soubory i složky (rekurzivně) → seznam PDF."""
    out: list[Path] = []
    for item in inputs:
        p = Path(item)
        if p.is_dir():
            out.extend(sorted(p.rglob("*.pdf")))
        elif p.suffix.lower() == ".pdf":
            out.append(p)
    return out


def norm(text: str | None) -> str:
    """Normalizace textu buňky pro porovnání (mezery, malá písmena, Unicode NFC)."""
    if not text:
        return ""
    t = unicodedata.normalize("NFC", text)
    t = t.replace(":selected:", "").replace(":unselected:", "")  # zaškrtávátka z Azure
    t = re.sub(r"\s+", " ", t).strip().lower()
    return t


_session = None


def http():
    """requests.Session s opakováním: chyby spojení / DNS (i u POST – požadavek nedorazil),
    u GET navíc přerušené čtení a 429/5xx. Backoff 1, 2, 4 … s, respektuje Retry-After."""
    global _session
    if _session is None:
        import requests
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        retry = Retry(total=8, connect=8, read=3, status=5, backoff_factor=1.0,
                      status_forcelist=(429, 500, 502, 503, 504), allowed_methods=frozenset({"GET"}),
                      respect_retry_after_header=True, raise_on_status=False)
        _session = requests.Session()
        _session.mount("https://", HTTPAdapter(max_retries=retry))
    return _session


_SRC_RE = re.compile(r"D\((\d+),([^)]*)\)")


def parse_source(source: str | None) -> list[tuple[int, list[float]]]:
    """Content Understanding `source` = "D(page,x1,y1,...,x4,y4);D(...)" → [(page, polygon)].
    Souřadnice jsou v jednotkách výsledku (PDF = palce)."""
    out = []
    for m in _SRC_RE.finditer(source or ""):
        nums = [float(x) for x in m.group(2).split(",") if x.strip()]
        out.append((int(m.group(1)), nums))
    return out


def crop_pdf_region(pdf: Path, page: int, polygon: list[float], out_png: Path,
                    unit: str = "inch", dpi: int = 150, pad: float = 0.05) -> bool:
    """Vyřízne oblast (polygon x,y,x,y… v palcích od levého horního rohu) ze strany PDF do PNG.
    Používá pypdfium2 (je v závislostech Doclingu). Vrací False, když to nejde."""
    if not polygon or unit != "inch":
        return False
    try:
        import pypdfium2 as pdfium
    except ImportError:
        return False
    xs, ys = polygon[0::2], polygon[1::2]
    doc = pdfium.PdfDocument(str(pdf))
    try:
        if not 1 <= page <= len(doc):
            return False
        img = doc[page - 1].render(scale=dpi / 72.0).to_pil()
        box = (max(0, int((min(xs) - pad) * dpi)), max(0, int((min(ys) - pad) * dpi)),
               min(img.width, int((max(xs) + pad) * dpi)), min(img.height, int((max(ys) + pad) * dpi)))
        if box[2] <= box[0] or box[3] <= box[1]:
            return False
        out_png.parent.mkdir(parents=True, exist_ok=True)
        img.crop(box).save(out_png)
        return True
    finally:
        doc.close()


def grid_to_html(grid: list[list[str]], header_rows: int = 1) -> str:
    """Jednoduché HTML z gridu – sloučí sousední stejné buňky v řádku do colspan (jen pro náhled)."""
    rows = []
    for r, row in enumerate(grid):
        tag = "th" if r < header_rows else "td"
        cells, c = [], 0
        while c < len(row):
            span = 1
            while c + span < len(row) and row[c + span] == row[c] and row[c]:
                span += 1
            attr = f' colspan="{span}"' if span > 1 else ""
            cells.append(f"<{tag}{attr}>{html.escape(row[c] or '')}</{tag}>")
            c += span
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return "<table>" + "".join(rows) + "</table>"
