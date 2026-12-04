"""
Extrakce přes Azure Content Understanding (Foundry Tools, GA API 2025-11-01), analyzátor prebuilt-layout → Markdown.

Proč CU místo Document Intelligence (porovnání: eval/pdf_extrakce/Verdikt_DI_vs_CU.md):
  - tabulky stejně dobře nebo lépe (DI např. rozbila matici RACI ve směrnici LP – posunula role do špatných sloupců),
  - poloviční cena (Document Standard 4,56 € / 1 000 stran vs. DI layout 9,12 €), DOCX/XLSX za ~0,01 € / 1 000 stran,
  - OCR skenů a obrázků (PNG, JPG, TIFF, BMP), nadpisy z PDF, čísla stran pro citace,
  - zpracování lze držet v EU (processingLocation=dataZone).

Prostředek: tentýž Foundry (AIServices) jako DI – infra/modules/docai.bicep, nasazení ./deploy-docai.ps1.
Identita aplikace potřebuje roli „Cognitive Services Content Understanding Reader“ (Bicep ji přiřazuje).
Env: AZURE_CU_ENDPOINT=https://<název>.cognitiveservices.azure.com, RAG_EXTRACTOR=cu (nebo auto – viz config.py).

Úpravy výstupu pro RAG:
  - strany se dělí podle `pages[].spans` (offsety v Markdownu), ne podle `<!-- PageBreak -->` – CU značku
    vynechá, když tabulka přetéká přes stranu, a citace by pak ukazovaly na špatnou stranu,
  - záhlaví / zápatí / čísla stran (`<!-- PageHeader: … -->`) pryč – opakují se na každé straně a jen ruší hledání,
  - obrázky `![text](figures/3.1)`: zůstane jen text z obrázku (OCR popisků grafiky), obrázky bez textu
    (ikony, loga, dekorace) zmizí úplně.

Volání: POST …/contentunderstanding/analyzers/prebuilt-layout:analyzeBinary (tělo = soubor) → 202 +
Operation-Location → dotazovat GET, dokud status není „Succeeded“. Autentizace Entra ID.

📖 https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/prebuilt-analyzers
📖 https://learn.microsoft.com/rest/api/contentunderstanding/content-analyzers/analyze-binary
📖 https://learn.microsoft.com/azure/ai-services/content-understanding/document/markdown
"""
from __future__ import annotations

import logging
import os
import re
import time

from . import azure_clients as az

log = logging.getLogger("rag.cu")

ENDPOINT = os.getenv("AZURE_CU_ENDPOINT", "").rstrip("/")
API_VERSION = os.getenv("AZURE_CU_API_VERSION", "2025-11-01")
ANALYZER = os.getenv("AZURE_CU_ANALYZER", "prebuilt-layout")
# geography | dataZone | global; platí jen pro prebuilt-read / prebuilt-layout (u analyzátorů s LLM rozhoduje
# typ deploymentu modelu). dataZone = zpracování v EU Data Boundary.
PROCESSING_LOCATION = os.getenv("AZURE_CU_PROCESSING_LOCATION", "dataZone")
TIMEOUT_SECONDS = int(os.getenv("AZURE_CU_TIMEOUT", "300"))
POLL_SECONDS = 2

IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp")
SUPPORTED = (".pdf", ".docx", ".xlsx", ".pptx", ".html", ".txt", ".md") + IMAGE_TYPES
_MIME = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".tif": "image/tiff", ".tiff": "image/tiff", ".bmp": "image/bmp",
         ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
         ".html": "text/html", ".txt": "text/plain", ".md": "text/markdown"}


def available() -> bool:
    return bool(ENDPOINT)


def _auth() -> dict[str, str]:
    return az._bearer("https://cognitiveservices.azure.com/.default")


def _mime(filename: str | None) -> str:
    ext = os.path.splitext((filename or "").lower())[1]
    return _MIME.get(ext, "application/octet-stream")


def analyze(data: bytes, filename: str | None = None) -> dict:
    """Celý výsledek CU pro jeden soubor: result.contents[0] (markdown, pages, tables, figures …)."""
    url = f"{ENDPOINT}/contentunderstanding/analyzers/{ANALYZER}:analyzeBinary?api-version={API_VERSION}"
    if PROCESSING_LOCATION and ANALYZER in ("prebuilt-read", "prebuilt-layout"):
        url += f"&processingLocation={PROCESSING_LOCATION}"
    mime = _mime(filename)
    r = az._check("CU analyze", az._request(
        "CU analyze", "POST", url, lambda: {**_auth(), "Content-Type": mime}, timeout=180, data=data))
    op_url = r.headers.get("Operation-Location") or r.headers.get("operation-location")
    if not op_url:
        raise RuntimeError("Content Understanding nevrátil Operation-Location")
    deadline = time.time() + TIMEOUT_SECONDS
    while time.time() < deadline:
        time.sleep(POLL_SECONDS)
        body = az._check("CU result", az._request("CU result", "GET", op_url, _auth)).json()
        status = (body.get("status") or "").lower()
        if status == "succeeded":
            contents = (body.get("result") or {}).get("contents") or [{}]
            usage = body.get("usage") or {}
            log.info("CU %s: %s stran, usage %s", ANALYZER, len(contents[0].get("pages") or []), usage)
            return contents[0]
        if status in ("failed", "canceled"):
            raise RuntimeError(f"Content Understanding: analýza selhala – {body.get('error')}")
    raise TimeoutError(f"Content Understanding nedokončil analýzu do {TIMEOUT_SECONDS} s")


_PAGE_COMMENT = re.compile(r"<!--\s*(?:PageHeader|PageFooter|PageNumber|PageBreak)\b.*?-->", re.S)
_IMAGE = re.compile(r"!\[([^\]]*)\]\((?:figures|pages)/[^)]*\)")
_PAGE_COMMENT_BREAK = re.compile(r"<!--\s*PageBreak\s*-->")
_TABLE_BLOCK = re.compile(r"<table\b.*?</table>", re.I | re.S)


def clean_markdown(md: str) -> str:
    """Záhlaví/zápatí/čísla stran pryč, obrázek → jen jeho text (nebo nic)."""
    md = _PAGE_COMMENT.sub("", md)
    md = _IMAGE.sub(lambda m: m.group(1).strip(), md)
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def split_raw(content: dict) -> list[tuple[int, str]]:
    """Surový Markdown rozdělený na strany podle začátků `pages[].spans`. Text mezi začátkem strany N a N+1
    patří straně N – tabulka přetékající přes stranu zůstane celá tam, kde začíná (nic se nezdvojí)."""
    md = content.get("markdown") or ""
    starts = []
    for p in content.get("pages") or []:
        offs = [s["offset"] for s in p.get("spans") or [] if "offset" in s]
        if offs:
            starts.append((min(offs), p.get("pageNumber") or len(starts) + 1))
    if not starts:                                   # DOCX/TXT apod. bez stran → jedna „strana“
        return [(1, md)]
    # Začátek strany uvnitř tabulky (pokračování řádku na další straně) → posunout za konec tabulky,
    # jinak by strana začínala useknutým „<tr>…“ a tabulka by se rozpadla do dvou úseků bez záhlaví.
    tables = [(m.start(), m.end()) for m in _TABLE_BLOCK.finditer(md)]
    snapped = []
    for off, num in starts:
        for a, b in tables:
            if a < off < b:
                off = b
                break
        snapped.append((off, num))
    starts = sorted(snapped)
    return [(num, md[0 if i == 0 else off:(starts[i + 1][0] if i + 1 < len(starts) else len(md))])
            for i, (off, num) in enumerate(starts)]


def analyze_layout(data: bytes, filename: str | None = None) -> str:
    """Surový Markdown celého dokumentu se stranami oddělenými `<!-- PageBreak -->` podle `pages[].spans`
    (záhlaví/zápatí jako komentáře zůstávají – kontroluje je citelnost). Na text pro indexaci: to_pages()."""
    parts = []
    for _, raw in split_raw(analyze(data, filename)):
        parts.append(_PAGE_COMMENT_BREAK.sub("", raw).strip())
    return "\n\n<!-- PageBreak -->\n\n".join(parts)


def to_pages(markdown: str) -> list[tuple[int, str]]:
    """Markdown z analyze_layout (nebo uložený v _rag-md/) → [(strana, vyčištěný text)]."""
    return [(i + 1, clean_markdown(p)) for i, p in enumerate(_PAGE_COMMENT_BREAK.split(markdown))]


def extract_pages(data: bytes, filename: str | None = None) -> list[tuple[int, str]]:
    pages = [(n, clean_markdown(raw)) for n, raw in split_raw(analyze(data, filename))]
    log.info("CU %d stran, %d znaků Markdownu", len(pages), sum(len(t) for _, t in pages))
    return pages
