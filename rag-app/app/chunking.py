"""
Extrakce textu z dokumentů a jeho dělení na úseky (chunky).

Funkce nepotřebují Azure, takže jdou zkoušet i lokálně:
    >>> from app import chunking
    >>> doc = chunking.extract("smernice.docx", open("smernice.docx", "rb").read())
    >>> chunks = chunking.make_chunks(doc, strategy="headings", size=1500)
    >>> print(chunking.preview_chunks(chunks))
"""
from __future__ import annotations

import io
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import config as cfg

log = logging.getLogger("rag")

SUPPORTED = (".pdf", ".docx", ".txt", ".md", ".csv")
_HEADING = re.compile(r"^(#{1,6})\s+(.+)$")


@dataclass
class Document:
    """Vytažený text dokumentu po stranách + metadata pro filtry."""
    source: str
    pages: list[tuple[int, str]]                 # [(číslo strany, text)]
    title: str
    doc_type: str | None = None
    date: str | None = None                      # ISO 8601, např. 2025-03-01T00:00:00Z
    meta: dict = field(default_factory=dict)     # karta dokumentu z úvodní strany (app/doc_meta.py)


@dataclass
class Chunk:
    source: str
    page: int
    index: int
    text: str
    heading: str = ""                            # nadpis sekce (u strategie headings)
    meta: dict = field(default_factory=dict)


# --- Metadata ----------------------------------------------------------------------

def guess_doc_type(filename: str) -> str | None:
    """Typ dokumentu z názvu souboru podle konvence `TYP__název.pdf`
    (např. `smernice__provozni-rad.pdf` → „smernice“). Bez dvou podtržítek → None."""
    base = filename.rsplit("/", 1)[-1]
    if "__" in base:
        return base.split("__", 1)[0].strip().lower() or None
    return None


def _iso(dt: datetime | None) -> str | None:
    if not dt:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _title(filename: str) -> str:
    base = filename.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if "__" in base:
        base = base.split("__", 1)[1]
    return base.replace("_", " ").replace("-", " ").strip()


# --- Extrakce ---------------------------------------------------------------------

def extract(filename: str, data: bytes, doc_type: str | None = None, extractor: str | None = None) -> Document:
    """Vytáhne text a metadata. PDF po stranách, ostatní formáty jako jedna „strana“.
    U DOCX se nadpisy (styly Heading/Nadpis) převedou na markdown `#`, aby šlo dělit podle nadpisů.

    `extractor` (výchozí `RAG_EXTRACTOR`): basic | cu | docintel | auto – viz config.py, cu.py a docintel.py.
    S Content Understanding (nebo Document Intelligence) jde zpracovat i skeny a obrázky (PNG, JPG, TIFF)."""
    from . import cu, docintel
    name = filename.lower()
    mode = extractor or cfg.EXTRACTOR
    date: datetime | None = None
    if mode == "cu" and not cu.available():
        raise ValueError("Extrakce cu vyžaduje AZURE_CU_ENDPOINT (Content Understanding není nastavený)")
    if mode == "docintel" and not docintel.available():
        raise ValueError("Extrakce docintel vyžaduje AZURE_DOCINTEL_ENDPOINT (Document Intelligence není nastavená)")
    layout = mode if mode in ("cu", "docintel") else None
    if name.endswith(cu.IMAGE_TYPES) and not layout:
        layout = ocr_engine()
        if not layout:
            raise ValueError("Obrázky jde zpracovat jen přes Content Understanding / Document Intelligence "
                             "(AZURE_CU_ENDPOINT nebo AZURE_DOCINTEL_ENDPOINT)")
    if layout and name.endswith((".pdf", ".docx") + cu.IMAGE_TYPES):
        return Document(source=filename, pages=_layout_pages(layout, filename, data), title=_title(filename),
                        doc_type=doc_type or guess_doc_type(filename))
    if name.endswith(".pdf"):
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        pages = [(i + 1, page.extract_text() or "") for i, page in enumerate(reader.pages)]
        try:
            meta = reader.metadata
            date = (meta.modification_date or meta.creation_date) if meta else None
        except Exception:                        # poškozená metadata nesmí shodit import
            date = None
    elif name.endswith(".docx"):
        import docx
        from docx.table import Table
        from docx.text.paragraph import Paragraph
        d = docx.Document(io.BytesIO(data))
        parts: list[str] = []
        # Odstavce a tabulky v pořadí, jak jsou v dokumentu (d.paragraphs a d.tables zvlášť by daly
        # všechny tabulky až na konec – tabulka by se odtrhla od svého článku).
        for child in d.element.body.iterchildren():
            tag = child.tag.rsplit("}", 1)[-1]
            if tag == "tbl":
                parts.append("")
                for row in Table(child, d).rows:
                    parts.append(" | ".join(c.text.strip().replace("\n", " ") for c in row.cells))
                parts.append("")
                continue
            if tag != "p":
                continue
            p = Paragraph(child, d)
            style = (p.style.name if p.style is not None else "") or ""
            m = re.match(r"^(Heading|Nadpis)\s*(\d)", style, re.IGNORECASE)
            # Název dokumentu (styl Title/Název) = „#“, Nadpis N = „#“ × (N+1): název zůstane v cestě
            # nadpisů nad články, jako u PDF („SMĚRNICE … › Článek 5 Výjimky“).
            if m and p.text.strip():
                parts.append("#" * min(int(m.group(2)) + 1, 6) + " " + p.text.strip())
            elif style.lower() in ("title", "název") and p.text.strip():
                parts.append("# " + p.text.strip())
            else:
                parts.append(p.text)
        pages = [(1, "\n".join(parts))]
        cp = d.core_properties
        date = cp.modified or cp.created
    elif name.endswith((".txt", ".md", ".csv")):
        pages = [(1, data.decode("utf-8", errors="replace"))]
    else:
        raise ValueError("Podporované formáty: PDF, DOCX, TXT, MD, CSV"
                         + (" a obrázky" if ocr_engine() else ""))

    # auto: PDF bez textové vrstvy (sken) → OCR přes Content Understanding (příp. Document Intelligence)
    if mode == "auto" and name.endswith(".pdf") and ocr_engine() and not any(t.strip() for _, t in pages):
        return Document(source=filename, pages=_layout_pages(ocr_engine(), filename, data), title=_title(filename),
                        doc_type=doc_type or guess_doc_type(filename), date=_iso(date))

    if cfg.STRIP_REPEATED:
        pages, stats = clean_pages(pages)
        if stats["removed_lines"] or stats["toc_lines"]:
            log.info("%s: odstraněno %d opakovaných řádků (hlavička/patička) a %d řádků obsahu",
                     filename, stats["removed_lines"], stats["toc_lines"])
    return Document(source=filename, pages=pages, title=_title(filename),
                    doc_type=doc_type or guess_doc_type(filename), date=_iso(date))


def ocr_engine() -> str | None:
    """Služba pro skeny a obrázky: Content Understanding (levnější, lepší tabulky), jinak Document Intelligence."""
    from . import cu, docintel
    return "cu" if cu.available() else "docintel" if docintel.available() else None


def _layout_pages(engine: str, filename: str, data: bytes) -> list[tuple[int, str]]:
    from . import cu, docintel
    return cu.extract_pages(data, filename) if engine == "cu" else docintel.extract_pages(data)


def extract_pages(filename: str, data: bytes) -> list[tuple[int, str]]:
    """Zpětně kompatibilní zkratka: jen [(strana, text)]."""
    return extract(filename, data).pages


def _normalize(text: str) -> str:
    text = text.replace("­", "")            # měkké spojovníky
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# --- Chunking ---------------------------------------------------------------------

def _split_fixed(text: str, size: int, overlap: int) -> list[str]:
    """Pevná délka s překryvem, řez přednostně na konci odstavce/věty."""
    pieces: list[str] = []
    start = 0
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            window = text[start:end]
            cut = max(window.rfind("\n\n"), window.rfind("\n"), window.rfind(". "))
            if cut > size * 0.5:
                end = start + cut + 1
        piece = text[start:end].strip()
        if len(piece) >= cfg.MIN_CHUNK_CHARS:
            pieces.append(piece)
        if end >= len(text):
            break
        nxt = max(end - overlap, start + 1)
        if overlap and nxt < end:                    # překryv začne na začátku věty / slova, ne v půlce slova
            region = text[nxt:end]
            m = re.search(r"(?<=[.!?:])\s+(?=\S)", region) or re.search(r"\s+(?=\S)", region)
            if m:
                nxt += m.end()
        start = nxt
    return pieces


def chunk_fixed(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """Strategie „fixed“: každá strana se dělí na úseky o `size` znacích s překryvem `overlap`."""
    size = size or cfg.CHUNK_CHARS
    overlap = cfg.CHUNK_OVERLAP if overlap is None else overlap
    chunks: list[Chunk] = []
    for page_no, raw in doc.pages:
        for piece in _split_fixed(_normalize(raw), size, overlap):
            chunks.append(Chunk(doc.source, page_no, len(chunks), piece))
    return chunks


def _sections(text: str) -> list[tuple[str, str]]:
    """Rozdělí text podle markdown nadpisů na [(cesta nadpisů, text sekce)]."""
    sections: list[tuple[str, str]] = []
    path: list[str] = []
    buf: list[str] = []

    def flush():
        body = "\n".join(buf).strip()
        if body:
            sections.append((" > ".join(path), body))
        buf.clear()

    for line in text.split("\n"):
        m = _HEADING.match(line.strip())
        if m:
            flush()
            level = len(m.group(1))
            path[:] = path[:level - 1] + [m.group(2).strip()]
        else:
            buf.append(line)
    flush()
    return sections


def chunk_by_headings(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """Strategie „headings“: úsek = sekce pod nadpisem (s cestou nadpisů na začátku).
    Krátké sousední sekce se slučují do `size`, dlouhé se dělí pevnou délkou.
    Dokument bez nadpisů (typicky PDF) dopadne stejně jako chunk_fixed."""
    size = size or cfg.CHUNK_CHARS
    overlap = cfg.CHUNK_OVERLAP if overlap is None else overlap
    chunks: list[Chunk] = []

    def add(page_no: int, heading: str, body: str):
        text = f"{heading}\n{body}" if heading else body
        if len(text) >= cfg.MIN_CHUNK_CHARS:
            chunks.append(Chunk(doc.source, page_no, len(chunks), text, heading=heading))

    for page_no, raw in doc.pages:
        pending_heading, pending = "", ""
        for heading, body in _sections(_normalize(raw)):
            if len(body) > size:
                if pending:
                    add(page_no, pending_heading, pending)
                    pending_heading, pending = "", ""
                for piece in _split_fixed(body, size, overlap):
                    add(page_no, heading, piece)
            elif pending and len(pending) + len(body) + len(heading) + 2 <= size:
                pending += f"\n\n{heading}\n{body}" if heading else f"\n\n{body}"
            else:
                if pending:
                    add(page_no, pending_heading, pending)
                pending_heading, pending = heading, body
        if pending:
            add(page_no, pending_heading, pending)
    return chunks


_TOC_LINE = re.compile(r"(?:\.\s?){8,}\s*\d{1,3}\s*$")         # „IV Předmět ............ 5“
_TOC_TITLE = re.compile(r"^\s*(obsah|contents|table of contents)\s*$", re.IGNORECASE)


_PAGE_NO = re.compile(r"\b(str\.?|strana|stránka|page|s\.)\s*\d+(\s*(z|/|of)\s*\d+)?\b|^\s*-?\s*\d{1,3}\s*-?\s*$",
                      re.IGNORECASE)


def _norm_line(line: str) -> str:
    """Řádek pro porovnání mezi stranami: bez okrajových mezer; u řádků s číslem stránky čísla → #
    („Str. 3 z 7“ = „Str. 4 z 7“). Jiné řádky musí být shodné přesně (tabulky s čísly se nesmažou)."""
    s = " ".join(line.split())
    return re.sub(r"\d+", "#", s) if _PAGE_NO.search(s) else s


def clean_pages(pages: list[tuple[int, str]], min_share: float = 0.6) -> tuple[list[tuple[int, str]], dict]:
    """Odstraní šum, který rozbíjí chunking i vyhledávání:

    - opakované hlavičky a patičky: řádek, který je na ≥ `min_share` stran (min. 3), se ponechá jen při
      prvním výskytu – údaje z titulní strany (kód dokumentu, adresa) zůstanou jednou, ne v každém úseku,
    - obsah: řádky s tečkami a číslem strany a nadpis „Obsah“ nad nimi.

    Vrací (strany, statistika) – statistika se loguje a ukazuje na stránce /chunking.
    📖 Čištění dat před chunkingem: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-preparation-phase
    """
    stats = {"repeated_lines": 0, "removed_lines": 0, "toc_lines": 0}
    split = [(p, t.split("\n")) for p, t in pages]
    repeated: set[str] = set()
    if len(pages) >= 3:
        counts: dict[str, int] = {}
        for _, lines in split:
            for key in {_norm_line(ln) for ln in lines if ln.strip() and len(ln.strip()) <= 150}:
                counts[key] = counts.get(key, 0) + 1
        limit = max(3, -(-len(pages) * min_share // 1))
        repeated = {k for k, c in counts.items() if c >= limit}
        stats["repeated_lines"] = len(repeated)
    seen: set[str] = set()
    out: list[tuple[int, str]] = []
    for p, lines in split:
        kept: list[str] = []
        for i, ln in enumerate(lines):
            key = _norm_line(ln)
            if key in repeated:
                if key in seen:
                    stats["removed_lines"] += 1
                    continue
                seen.add(key)
            if _TOC_LINE.search(ln) or (_TOC_TITLE.match(ln) and any(_TOC_LINE.search(x) for x in lines[i + 1:i + 4])):
                stats["toc_lines"] += 1
                continue
            kept.append(ln)
        out.append((p, "\n".join(kept)))
    return out, stats


def make_chunks(doc: Document, strategy: str | None = None, size: int | None = None,
                overlap: int | None = None) -> list[Chunk]:
    """Rozdělí dokument zvolenou strategií (výchozí z configu). Registr strategií je v `chunkers.py`."""
    # WORKSHOP: porovnejte strategie skriptem `python -m scripts.chunks <soubor> --compare`
    from .chunkers import STRATEGIES               # až tady: chunkers importuje tento modul
    strategy = strategy or cfg.CHUNK_STRATEGY
    if strategy not in STRATEGIES:
        raise ValueError(f"Neznámá strategie chunkingu: {strategy} (povolené: {', '.join(STRATEGIES)})")
    return STRATEGIES[strategy].fn(doc, size, overlap)


def preview_chunks(chunks: list[Chunk], n: int = 5, width: int = 160) -> str:
    """Textový přehled úseků: počet, délky a začátky prvních `n`."""
    if not chunks:
        return "Žádné úseky (dokument bez textu – možná sken, který by potřeboval OCR)."
    lengths = [len(c.text) for c in chunks]
    lines = [f"{len(chunks)} úseků, délka min {min(lengths)} / průměr {sum(lengths) // len(lengths)} / max {max(lengths)} znaků"]
    for c in chunks[:n]:
        head = f" [{c.heading}]" if c.heading else ""
        snippet = c.text[:width].replace("\n", " ")
        lines.append(f"#{c.index} str. {c.page}, {len(c.text)} zn.{head}: {snippet}…")
    if len(chunks) > n:
        lines.append(f"… a dalších {len(chunks) - n}")
    return "\n".join(lines)
