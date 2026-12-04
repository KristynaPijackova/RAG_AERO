"""
Extrakce PDF přes Docling (IBM, open source, licence MIT) – lokálně, bez cloudu.

Docling dělá layout analýzu (model DocLayNet → nadpisy, odstavce, tabulky, obrázky, popisky),
strukturu tabulek rozpoznává modelem TableFormer (sloučené buňky, hlavičky) a obrázky
/diagramy umí vyříznout jako PNG a volitelně klasifikovat (graf, vývojový diagram, logo…).
Pro čitelná (digitální) PDF bere text přímo z PDF vrstvy → OCR vypínáme (rychlejší a přesnější).

Použití:
    python extrakce_docling.py <pdf|složka> [...] --out out
    python extrakce_docling.py docs/ --out out --ocr                 # kdyby se objevily skeny
    python extrakce_docling.py docs/ --out out --klasifikace-obrazku # typ diagramu u obrázků
    python extrakce_docling.py docs/ --out out --rychle              # TableFormer FAST místo ACCURATE

První spuštění stáhne modely z Hugging Face (~500 MB) do cache. V síti bez internetu:
    docling-tools models download   → a pak --artifacts <cesta ke stažené složce>

📖 https://docling-project.github.io/docling/
"""
from __future__ import annotations

import argparse
import logging
import time
from pathlib import Path

from spolecne import grid_to_html, list_pdfs, write_json

log = logging.getLogger("docling_extrakce")


def build_converter(args):
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions()
    if args.artifacts:
        opts.artifacts_path = args.artifacts
    opts.do_ocr = args.ocr                       # čitelná PDF → OCR netřeba
    opts.do_table_structure = True
    opts.table_structure_options.mode = TableFormerMode.FAST if args.rychle else TableFormerMode.ACCURATE
    opts.table_structure_options.do_cell_matching = True  # text buněk z PDF vrstvy, ne z predikce
    opts.generate_picture_images = True          # výřezy obrázků/diagramů
    opts.generate_table_images = True            # i výřezy tabulek (pro vizuální kontrolu)
    opts.images_scale = args.dpi / 72.0
    opts.do_picture_classification = args.klasifikace_obrazku
    return DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})


def _page(item) -> int | None:
    return item.prov[0].page_no if getattr(item, "prov", None) else None


def _picture_label(pic) -> str | None:
    """Třída z klasifikace obrázků (API se mezi verzemi docling-core mění → defenzivně)."""
    meta = getattr(pic, "meta", None)
    cls = getattr(meta, "classification", None) if meta else None
    preds = getattr(cls, "predictions", None) if cls else None
    if preds:
        return getattr(preds[0], "class_name", None)
    for ann in getattr(pic, "annotations", []) or []:
        pc = getattr(ann, "predicted_classes", None)
        if pc:
            return pc[0].class_name
    return None


def process(converter, pdf: Path, out_dir: Path) -> dict:
    from docling_core.types.doc import ImageRefMode

    doc_dir = out_dir / pdf.stem
    (doc_dir / "figures").mkdir(parents=True, exist_ok=True)
    (doc_dir / "tables").mkdir(exist_ok=True)

    t0 = time.perf_counter()
    result = converter.convert(pdf)
    seconds = time.perf_counter() - t0
    doc = result.document

    # Markdown s odkazy na obrázky (pro čtení) + čistý Markdown bez obrázků (pro porovnání textu)
    doc.save_as_markdown(doc_dir / "document_s_obrazky.md", image_mode=ImageRefMode.REFERENCED)
    (doc_dir / "document.md").write_text(doc.export_to_markdown(image_placeholder=""), encoding="utf-8")
    doc.save_as_json(doc_dir / "raw.json", image_mode=ImageRefMode.PLACEHOLDER)

    tables = []
    for i, t in enumerate(doc.tables, 1):
        grid = [[(c.text or "").strip() for c in row] for row in t.data.grid]
        try:
            html = t.export_to_html(doc=doc)
        except TypeError:  # starší docling-core
            html = t.export_to_html()
        img = t.get_image(doc)
        img_rel = None
        if img is not None:
            img_rel = f"tables/t{i:02d}.png"
            img.save(doc_dir / img_rel)
        tables.append({
            "id": f"t{i:02d}",
            "page": _page(t),
            "pages": sorted({p.page_no for p in t.prov}),
            "n_rows": t.data.num_rows,
            "n_cols": t.data.num_cols,
            "caption": t.caption_text(doc) or None,
            "grid": grid,
            "html": html or grid_to_html(grid),
            "image": img_rel,
        })

    figures = []
    for i, pic in enumerate(doc.pictures, 1):
        img = pic.get_image(doc)
        rel = None
        if img is not None:
            rel = f"figures/p{_page(pic) or 0:03d}_f{i:02d}.png"
            img.save(doc_dir / rel)
        figures.append({
            "id": f"f{i:02d}",
            "page": _page(pic),
            "caption": pic.caption_text(doc) or None,
            "label": _picture_label(pic),
            "image": rel,
        })

    write_json(doc_dir / "tables.json", tables)
    write_json(doc_dir / "figures.json", figures)
    meta = {
        "engine": "docling",
        "file": pdf.name,
        "seconds": round(seconds, 2),
        "n_pages": len(doc.pages),
        "n_tables": len(tables),
        "n_figures": len(figures),
        "status": str(result.status),
    }
    write_json(doc_dir / "meta.json", meta)
    return meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="PDF soubory nebo složky")
    ap.add_argument("--out", default="out", help="výstupní složka (vytvoří se out/docling/...)")
    ap.add_argument("--ocr", action="store_true", help="zapnout OCR (jen pro skeny)")
    ap.add_argument("--rychle", action="store_true", help="TableFormer FAST (rychlejší, méně přesné tabulky)")
    ap.add_argument("--klasifikace-obrazku", action="store_true", help="klasifikovat typ obrázku/diagramu")
    ap.add_argument("--dpi", type=int, default=144, help="rozlišení výřezů obrázků (default 144)")
    ap.add_argument("--artifacts", help="lokální složka s modely (offline)")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    for noisy in ("httpx", "huggingface_hub", "docling", "rapidocr"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    pdfs = list_pdfs(args.inputs)
    if not pdfs:
        raise SystemExit("Nenalezeno žádné PDF.")
    out_dir = Path(args.out) / "docling"
    converter = build_converter(args)
    from docling.datamodel.base_models import InputFormat
    converter.initialize_pipeline(InputFormat.PDF)  # načtení modelů mimo měřený čas dokumentů
    for pdf in pdfs:
        try:
            m = process(converter, pdf, out_dir)
            log.info("%s: %d stran, %d tabulek, %d obrázků, %.1f s",
                     pdf.name, m["n_pages"], m["n_tables"], m["n_figures"], m["seconds"])
        except Exception:
            log.exception("Chyba u %s", pdf)


if __name__ == "__main__":
    main()
