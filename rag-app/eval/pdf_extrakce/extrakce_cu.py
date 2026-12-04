"""
Extrakce PDF přes Azure Content Understanding (Foundry Tools, GA API 2025-11-01).
Ukládá stejný formát jako extrakce_azure.py / extrakce_docling.py → porovnání skriptem porovnani.py.

Analyzátory:
  prebuilt-layout          (default) – OCR + layout, tabulky, typy obrázků (chart/diagram/…). Nepotřebuje
                           žádný jazykový model → přímé srovnání s Document Intelligence prebuilt-layout.
                           Výstup do out/cu/.
  prebuilt-documentSearch  – navíc popisy obrázků, diagramy jako Mermaid, grafy jako Chart.js, souhrn.
                           Potřebuje na prostředku nastavené výchozí deploymenty modelů (GPT + embedding),
                           viz README. Výstup do out/cu_search/.

Z výsledku bere result.contents[0]:
  - markdown → document.md
  - tables (rowIndex/columnIndex/rowSpan/columnSpan, kind) → grid + HTML se spany (stejně jako DI)
  - figures (kind, description, content=mermaid/chart.js) → figures.json + výřez PNG
    (výřez: GET analyzerResults/{id}/files/contents/0/figures/{figureId}; když služba obrázek nevrátí,
     vyřízne se z PDF podle `source`)
  - výřezy tabulek z PDF podle `source` → sloupec „Výřez z PDF“ v reportu

Konfigurace (env):
    AZURE_CU_ENDPOINT    = https://<název>.cognitiveservices.azure.com   (Foundry / AIServices prostředek;
                           když chybí, použije se AZURE_DOCINTEL_ENDPOINT – bývá to tentýž prostředek)
    AZURE_CU_KEY         = (volitelné) klíč; bez něj Entra ID přes DefaultAzureCredential (az login)
                           → identita potřebuje roli „Cognitive Services User“
    AZURE_CU_PROCESSING_LOCATION = geography | dataZone (default zde, zpracování v EU) | global (default API)

Použití:
    python extrakce_cu.py <pdf|složka> [...] --out out [--analyzer prebuilt-documentSearch]

📖 https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/prebuilt-analyzers
📖 https://learn.microsoft.com/rest/api/contentunderstanding/content-analyzers/analyze-binary
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import time
from pathlib import Path

import requests

from extrakce_azure import table_to_grid_and_html
from spolecne import http, crop_pdf_region, list_pdfs, parse_source, write_json

log = logging.getLogger("cu_extrakce")

ENDPOINT = (os.getenv("AZURE_CU_ENDPOINT") or os.getenv("AZURE_DOCINTEL_ENDPOINT", "")).rstrip("/")
KEY = os.getenv("AZURE_CU_KEY") or os.getenv("AZURE_DOCINTEL_KEY", "")
API_VERSION = os.getenv("AZURE_CU_API_VERSION", "2025-11-01")
PROCESSING_LOCATION = os.getenv("AZURE_CU_PROCESSING_LOCATION", "dataZone")  # EU Data Boundary; "" = API default (global)
TIMEOUT = int(os.getenv("AZURE_CU_TIMEOUT", "900"))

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


def analyze(data: bytes, analyzer: str) -> tuple[dict, str, dict]:
    """analyzeBinary + polling. Vrací (result, operationId, usage)."""
    url = f"{ENDPOINT}/contentunderstanding/analyzers/{analyzer}:analyzeBinary?api-version={API_VERSION}"
    # processingLocation platí jen pro prebuilt-read / prebuilt-layout; u analyzátorů s LLM určuje místo
    # zpracování typ deploymentu modelu (DataZoneStandard = EU)
    if PROCESSING_LOCATION and analyzer in ("prebuilt-read", "prebuilt-layout"):
        url += f"&processingLocation={PROCESSING_LOCATION}"
    r = http().post(url, data=data, timeout=300,
                      headers={**_headers(), "Content-Type": "application/pdf"})
    if r.status_code != 202:
        raise RuntimeError(f"analyzeBinary HTTP {r.status_code}: {r.text[:800]}")
    op_url = r.headers["Operation-Location"]
    op_id = r.json().get("id") or op_url.split("analyzerResults/")[1].split("?")[0]

    deadline = time.time() + TIMEOUT
    wait = 1.0
    while time.time() < deadline:
        time.sleep(wait)
        wait = min(wait * 1.5, 5)
        g = http().get(op_url, headers=_headers(), timeout=120)
        if g.status_code == 429:
            time.sleep(int(g.headers.get("Retry-After", "5")))
            continue
        g.raise_for_status()
        body = g.json()
        status = (body.get("status") or "").lower()
        if status == "succeeded":
            return body["result"], op_id, body.get("usage") or {}
        if status in ("failed", "canceled"):
            raise RuntimeError(f"Analýza selhala: {json.dumps(body.get('error'), ensure_ascii=False)[:800]}")
    raise TimeoutError(f"Analýza nedoběhla do {TIMEOUT} s")


def download_figure(op_id: str, figure_id: str) -> bytes | None:
    url = (f"{ENDPOINT}/contentunderstanding/analyzerResults/{op_id}/files/"
           f"contents/0/figures/{figure_id}?api-version={API_VERSION}")
    try:
        r = http().get(url, headers=_headers(), timeout=60)
    except requests.RequestException:
        return None
    return r.content if r.ok and r.content else None


def _pages(source: str | None) -> list[int]:
    return sorted({p for p, _ in parse_source(source)})


def _crop(pdf: Path, source: str | None, unit: str, out_png: Path) -> bool:
    regions = parse_source(source)
    return bool(regions) and crop_pdf_region(pdf, regions[0][0], regions[0][1], out_png, unit=unit)


def process(pdf: Path, out_dir: Path, analyzer: str) -> dict:
    doc_dir = out_dir / pdf.stem
    (doc_dir / "figures").mkdir(parents=True, exist_ok=True)
    (doc_dir / "tables").mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    result, op_id, usage = analyze(pdf.read_bytes(), analyzer)
    seconds = time.perf_counter() - t0
    write_json(doc_dir / "raw.json", {"result": result, "usage": usage})

    contents = result.get("contents") or [{}]
    c = contents[0]
    unit = c.get("unit") or "inch"
    (doc_dir / "document.md").write_text(c.get("markdown", ""), encoding="utf-8")

    tables = []
    for i, t in enumerate(c.get("tables", []), 1):
        grid, html = table_to_grid_and_html(t)
        pages = _pages(t.get("source"))
        rel = f"tables/p{pages[0] if pages else 0:03d}_t{i:02d}.png"
        tables.append({
            "id": f"t{i:02d}",
            "page": pages[0] if pages else None,
            "pages": pages,
            "n_rows": t["rowCount"],
            "n_cols": t["columnCount"],
            "caption": (t.get("caption") or {}).get("content"),
            "grid": grid,
            "html": html,
            "image": rel if _crop(pdf, t.get("source"), unit, doc_dir / rel) else None,
        })

    figures = []
    n_service_img = 0
    for i, f in enumerate(c.get("figures", []), 1):
        pages = _pages(f.get("source"))
        page = pages[0] if pages else None
        rel = f"figures/p{page or 0:03d}_f{i:02d}.png"
        img = download_figure(op_id, f["id"]) if f.get("id") else None
        if img:
            (doc_dir / rel).write_bytes(img)
            n_service_img += 1
        elif not _crop(pdf, f.get("source"), unit, doc_dir / rel):
            rel = None
        content = f.get("content")
        figures.append({
            "id": f"f{i:02d}",
            "page": page,
            "caption": (f.get("caption") or {}).get("content"),
            "label": f.get("kind"),                       # chart | mermaid | unknown
            "description": f.get("description"),          # jen documentSearch / enableFigureDescription
            "content": content if isinstance(content, str) or content is None
                       else json.dumps(content, ensure_ascii=False),  # mermaid text / chart.js JSON
            "image": rel,
        })

    write_json(doc_dir / "tables.json", tables)
    write_json(doc_dir / "figures.json", figures)
    meta = {
        "engine": out_dir.name,
        "file": pdf.name,
        "seconds": round(seconds, 2),
        "n_pages": len(c.get("pages", [])),
        "n_tables": len(tables),
        "n_figures": len(figures),
        "n_figure_images_from_service": n_service_img,
        "api_version": API_VERSION,
        "model": analyzer,
        "processing_location": (PROCESSING_LOCATION or "global") if analyzer in ("prebuilt-read", "prebuilt-layout")
                               else "podle deploymentu modelu",
        "usage": usage,
        "warnings": result.get("warnings") or [],
    }
    write_json(doc_dir / "meta.json", meta)
    return meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="PDF soubory nebo složky")
    ap.add_argument("--out", default="out", help="výstupní složka (vytvoří se out/cu/... nebo out/cu_search/...)")
    ap.add_argument("--analyzer", default="prebuilt-layout",
                    help="prebuilt-layout (default) | prebuilt-documentSearch | vlastní analyzátor")
    ap.add_argument("--engine", help="název podsložky výstupu (default: cu / cu_search)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if not ENDPOINT:
        raise SystemExit("Nastav AZURE_CU_ENDPOINT (nebo AZURE_DOCINTEL_ENDPOINT) a případně AZURE_CU_KEY.")

    pdfs = list_pdfs(args.inputs)
    if not pdfs:
        raise SystemExit("Nenalezeno žádné PDF.")
    engine = args.engine or ("cu" if args.analyzer == "prebuilt-layout"
                             else "cu_search" if args.analyzer == "prebuilt-documentSearch"
                             else args.analyzer.replace("prebuilt-", "cu_"))
    out_dir = Path(args.out) / engine
    for pdf in pdfs:
        try:
            m = process(pdf, out_dir, args.analyzer)
            log.info("%s: %d stran, %d tabulek, %d obrázků (%d výřezů ze služby), %.1f s",
                     pdf.name, m["n_pages"], m["n_tables"], m["n_figures"],
                     m["n_figure_images_from_service"], m["seconds"])
        except Exception:
            log.exception("Chyba u %s", pdf)


if __name__ == "__main__":
    main()
