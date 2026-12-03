"""
Extrakce přes Azure Document Intelligence (model prebuilt-layout → Markdown).

Co přináší oproti pypdf / python-docx:
  - OCR: skenované PDF a obrázky (PNG, JPG, TIFF),
  - nadpisy i z PDF (pypdf je nezná) → strategie `headings` a `parent_child` fungují i pro PDF,
  - tabulky jako tabulky (v API 2024-11-30 jako HTML tabulky v Markdownu), ne rozsypaný text,
  - čísla stran (`<!-- PageBreak -->`) → citace se správnou stranou.

ZAPNUTÍ (služba zatím NENÍ v infrastruktuře):
  1. Vytvořit prostředek Document Intelligence (kind FormRecognizer) ve Sweden Central,
     `publicNetworkAccess: Disabled`, `disableLocalAuth: true`, private endpoint (groupId `account`)
     do snet-pe + DNS zóna `privatelink.cognitiveservices.azure.com` (už existuje).
  2. Identitě aplikace (a skupině vývojářů pro skripty z notebooku) dát roli „Cognitive Services User“.
  3. Env: AZURE_DOCINTEL_ENDPOINT=https://<název>.cognitiveservices.azure.com, RAG_EXTRACTOR=auto|docintel.
  Bez endpointu se modul nepoužije a aplikace funguje jako dřív.

Volání: POST …/documentModels/prebuilt-layout:analyze → 202 + hlavička Operation-Location →
dotazovat GET, dokud status není „succeeded“. Autentizace Entra ID (stejný token jako Azure OpenAI).

📖 Layout model: https://learn.microsoft.com/azure/ai-services/document-intelligence/prebuilt/layout
📖 Markdown výstup: https://learn.microsoft.com/azure/ai-services/document-intelligence/concept/markdown-elements
📖 RAG a semantic chunking s Layout: https://learn.microsoft.com/azure/ai-services/document-intelligence/concept/retrieval-augmented-generation
📖 REST volání a dotazování výsledku: https://learn.microsoft.com/azure/ai-services/document-intelligence/how-to-guides/use-sdk-rest-api
"""
from __future__ import annotations

import base64
import logging
import os
import re
import time

from . import azure_clients as az

log = logging.getLogger("rag.docintel")

ENDPOINT = os.getenv("AZURE_DOCINTEL_ENDPOINT", "").rstrip("/")
API_VERSION = os.getenv("AZURE_DOCINTEL_API_VERSION", "2024-11-30")
IMAGE_TYPES = (".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp")
POLL_SECONDS = 2
TIMEOUT_SECONDS = int(os.getenv("AZURE_DOCINTEL_TIMEOUT", "300"))


def available() -> bool:
    return bool(ENDPOINT)


def _headers() -> dict[str, str]:
    return {**az._bearer("https://cognitiveservices.azure.com/.default"), "Content-Type": "application/json"}


def analyze_layout(data: bytes) -> str:
    """Celý dokument jako Markdown (nadpisy #, tabulky, `<!-- PageBreak -->` mezi stranami)."""
    url = (f"{ENDPOINT}/documentintelligence/documentModels/prebuilt-layout:analyze"
           f"?api-version={API_VERSION}&outputContentFormat=markdown")
    r = az._check("DocIntel analyze", az._request(
        "DocIntel analyze", "POST", url, _headers, timeout=120,
        json={"base64Source": base64.b64encode(data).decode("ascii")}))
    op_url = r.headers.get("Operation-Location") or r.headers.get("operation-location")
    if not op_url:
        raise RuntimeError("Document Intelligence nevrátil Operation-Location")
    deadline = time.time() + TIMEOUT_SECONDS
    while time.time() < deadline:
        time.sleep(POLL_SECONDS)
        body = az._check("DocIntel result", az._request("DocIntel result", "GET", op_url, _headers)).json()
        status = body.get("status")
        if status == "succeeded":
            return body["analyzeResult"]["content"]
        if status == "failed":
            raise RuntimeError(f"Document Intelligence: analýza selhala – {body.get('error')}")
    raise TimeoutError(f"Document Intelligence nedokončil analýzu do {TIMEOUT_SECONDS} s")


_COMMENT = re.compile(r"<!--\s*(PageHeader|PageFooter|PageNumber)[^>]*-->")


def to_pages(markdown: str) -> list[tuple[int, str]]:
    """Markdown → [(strana, text)]. Záhlaví, zápatí a čísla stran se vyhodí (šum ve vyhledávání)."""
    parts = re.split(r"<!--\s*PageBreak\s*-->", markdown)
    return [(i + 1, _COMMENT.sub("", p).strip()) for i, p in enumerate(parts)]


def extract_pages(data: bytes) -> list[tuple[int, str]]:
    md = analyze_layout(data)
    log.info("DOCINTEL %d znaků Markdownu", len(md))
    return to_pages(md)
