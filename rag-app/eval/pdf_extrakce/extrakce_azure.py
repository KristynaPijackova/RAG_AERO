"""
Extrakce PDF přes Azure Document Intelligence – model prebuilt-layout (API 2024-11-30).
Ukládá stejný formát jako extrakce_docling.py → výsledky jdou porovnat skriptem porovnani.py.

Z výsledku bere:
  - analyzeResult.content (outputContentFormat=markdown) → document.md
  - analyzeResult.tables (rowIndex/columnIndex/rowSpan/columnSpan) → grid + HTML se spany
  - analyzeResult.figures + výřezy obrázků (parametr output=figures) → figures/*.png

Konfigurace (env):
    AZURE_DOCINTEL_ENDPOINT = https://<název>.cognitiveservices.azure.com
    AZURE_DOCINTEL_KEY      = (volitelné) klíč; bez něj Entra ID přes DefaultAzureCredential (az login)
                              → identita potřebuje roli „Cognitive Services User“

Použití:
    python extrakce_azure.py <pdf|složka> [...] --out out

📖 https://learn.microsoft.com/azure/ai-services/document-intelligence/prebuilt/layout
"""
from __future__ import annotations

import argparse
import html as htmllib
import logging
import os
import re
import time
from pathlib import Path

import requests

from spolecne import http, crop_pdf_region, list_pdfs, write_json

log = logging.getLogger("azure_extrakce")

ENDPOINT = os.getenv("AZURE_DOCINTEL_ENDPOINT", "").rstrip("/")
KEY = os.getenv("AZURE_DOCINTEL_KEY", "")
API_VERSION = os.getenv("AZURE_DOCINTEL_API_VERSION", "2024-11-30")
MODEL = "prebuilt-layout"
TIMEOUT = int(os.getenv("AZURE_DOCINTEL_TIMEOUT", "600"))

_credential = None


def _headers() -> dict[str, str]:
    if KEY:
        return {"Ocp-Apim-Subscription-Key": KEY}
    global _credential
    if _credential is None:
        from azure.identity import DefaultAzureCredential
        _credential = DefaultAzureCredential(exclude_interactive_browser_credential=False)
    token = _credential.get_token("https://cognitiveservices.azure.com/.default").token
    return {"Authorization": f"Bearer {token}"}


def analyze(data: bytes) -> tuple[dict, str]:
    """Spustí analýzu, počká na výsledek. Vrací (analyzeResult, resultId)."""
    url = (f"{ENDPOINT}/documentintelligence/documentModels/{MODEL}:analyze"
           f"?api-version={API_VERSION}&outputContentFormat=markdown&output=figures")
    r = http().post(url, data=data, timeout=180,
                      headers={**_headers(), "Content-Type": "application/octet-stream"})
    if r.status_code != 202:
        raise RuntimeError(f"Analyze HTTP {r.status_code}: {r.text[:500]}")
    op_url = r.headers["Operation-Location"]
    result_id = re.search(r"analyzeResults/([^?/]+)", op_url).group(1)

    deadline = time.time() + TIMEOUT
    wait = 1.0
    while time.time() < deadline:
        time.sleep(wait)
        wait = min(wait * 1.5, 5)
        g = http().get(op_url, headers=_headers(), timeout=60)
        if g.status_code == 429:
            time.sleep(int(g.headers.get("Retry-After", "5")))
            continue
        g.raise_for_status()
        body = g.json()
        if body["status"] == "succeeded":
            return body["analyzeResult"], result_id
        if body["status"] == "failed":
            raise RuntimeError(f"Analýza selhala: {body.get('error')}")
    raise TimeoutError(f"Analýza nedoběhla do {TIMEOUT} s")


def download_figure(result_id: str, figure_id: str) -> bytes | None:
    url = (f"{ENDPOINT}/documentintelligence/documentModels/{MODEL}/analyzeResults/"
           f"{result_id}/figures/{figure_id}?api-version={API_VERSION}")
    r = http().get(url, headers=_headers(), timeout=60)
    return r.content if r.ok else None


def table_to_grid_and_html(t: dict) -> tuple[list[list[str]], str]:
    rows, cols = t["rowCount"], t["columnCount"]
    grid = [["" for _ in range(cols)] for _ in range(rows)]
    covered = [[False] * cols for _ in range(rows)]
    by_pos = {}
    for c in t["cells"]:
        r0, c0 = c["rowIndex"], c["columnIndex"]
        rs, cs = c.get("rowSpan", 1), c.get("columnSpan", 1)
        text = (c.get("content") or "").replace(":selected:", "").replace(":unselected:", "").strip()
        by_pos[(r0, c0)] = (c, rs, cs, text)
        for r in range(r0, min(r0 + rs, rows)):
            for cc in range(c0, min(c0 + cs, cols)):
                grid[r][cc] = text          # span → text ve všech pokrytých pozicích (jako Docling)
                covered[r][cc] = (r, cc) != (r0, c0)

    out = ["<table>"]
    for r in range(rows):
        out.append("<tr>")
        for cc in range(cols):
            if covered[r][cc]:
                continue
            cell = by_pos.get((r, cc))
            if not cell:
                out.append("<td></td>")
                continue
            c, rs, cs, text = cell
            tag = "th" if c.get("kind") in ("columnHeader", "rowHeader", "stubHead") else "td"
            attr = (f' rowspan="{rs}"' if rs > 1 else "") + (f' colspan="{cs}"' if cs > 1 else "")
            out.append(f"<{tag}{attr}>{htmllib.escape(text)}</{tag}>")
        out.append("</tr>")
    out.append("</table>")
    return grid, "".join(out)


def process(pdf: Path, out_dir: Path) -> dict:
    doc_dir = out_dir / pdf.stem
    (doc_dir / "figures").mkdir(parents=True, exist_ok=True)
    (doc_dir / "tables").mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    res, result_id = analyze(pdf.read_bytes())
    seconds = time.perf_counter() - t0
    write_json(doc_dir / "raw.json", res)
    (doc_dir / "document.md").write_text(res.get("content", ""), encoding="utf-8")

    unit = (res.get("pages") or [{}])[0].get("unit", "inch")

    def crop(regions, rel):
        r0 = (regions or [{}])[0]
        return bool(r0.get("polygon")) and crop_pdf_region(pdf, r0["pageNumber"], r0["polygon"], doc_dir / rel, unit=unit)

    tables = []
    for i, t in enumerate(res.get("tables", []), 1):
        grid, html = table_to_grid_and_html(t)
        pages = sorted({b["pageNumber"] for b in t.get("boundingRegions", [])})
        img_rel = f"tables/p{pages[0] if pages else 0:03d}_t{i:02d}.png"
        tables.append({
            "id": f"t{i:02d}",
            "page": pages[0] if pages else None,
            "pages": pages,
            "n_rows": t["rowCount"],
            "n_cols": t["columnCount"],
            "caption": (t.get("caption") or {}).get("content"),
            "grid": grid,
            "html": html,
            "image": img_rel if crop(t.get("boundingRegions"), img_rel) else None,
        })

    figures = []
    for i, f in enumerate(res.get("figures", []), 1):
        page = (f.get("boundingRegions") or [{}])[0].get("pageNumber")
        rel = None
        if f.get("id"):
            png = download_figure(result_id, f["id"])
            if png:
                rel = f"figures/p{page or 0:03d}_f{i:02d}.png"
                (doc_dir / rel).write_bytes(png)
        if rel is None and crop(f.get("boundingRegions"), f"figures/p{page or 0:03d}_f{i:02d}.png"):
            rel = f"figures/p{page or 0:03d}_f{i:02d}.png"
        figures.append({
            "id": f"f{i:02d}",
            "page": page,
            "caption": (f.get("caption") or {}).get("content"),
            "label": None,
            "image": rel,
        })

    write_json(doc_dir / "tables.json", tables)
    write_json(doc_dir / "figures.json", figures)
    meta = {
        "engine": "azure",
        "file": pdf.name,
        "seconds": round(seconds, 2),
        "n_pages": len(res.get("pages", [])),
        "n_tables": len(tables),
        "n_figures": len(figures),
        "api_version": API_VERSION,
        "model": MODEL,
    }
    write_json(doc_dir / "meta.json", meta)
    return meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="PDF soubory nebo složky")
    ap.add_argument("--out", default="out", help="výstupní složka (vytvoří se out/azure/...)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not ENDPOINT:
        raise SystemExit("Nastav AZURE_DOCINTEL_ENDPOINT (a případně AZURE_DOCINTEL_KEY).")

    pdfs = list_pdfs(args.inputs)
    if not pdfs:
        raise SystemExit("Nenalezeno žádné PDF.")
    out_dir = Path(args.out) / "azure"
    for pdf in pdfs:
        try:
            m = process(pdf, out_dir)
            log.info("%s: %d stran, %d tabulek, %d obrázků, %.1f s",
                     pdf.name, m["n_pages"], m["n_tables"], m["n_figures"], m["seconds"])
        except Exception:
            log.exception("Chyba u %s", pdf)


if __name__ == "__main__":
    main()
