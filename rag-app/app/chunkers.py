"""
Strategie chunkingu – jak dělit dokumenty „chytřeji“.

Každá strategie je jedna funkce `(doc, size, overlap) -> list[Chunk]` zapsaná v registru STRATEGIES.
Frontend (panel Chunking), skripty (`--strategy`) i evaluace berou seznam odsud, takže nová
strategie = nová funkce + jeden řádek v registru.

| Strategie     | Řeže podle                        | Jednotka | Azure při dělení | Kdy použít |
|---------------|-----------------------------------|----------|------------------|------------|
| fixed         | délka + konec věty/odstavce        | znaky    | ne  | rychlá, univerzální |
| tokens        | přesný počet tokenů                | tokeny   | ne  | když hlídáte limity modelu a cenu |
| sentences     | celé věty (česká pravidla)         | znaky    | ne  | souvislý text, nechceme useknuté věty |
| recursive     | odstavec → řádek → věta → slovo    | znaky    | ne  | smíšené dokumenty, „LangChain styl“ |
| headings      | nadpisy (DOCX styly, Markdown #)   | znaky    | ne  | směrnice, manuály, předpisy |
| semantic      | změna tématu (podobnost embeddingů)| znaky    | ano | dlouhý text bez nadpisů, témata se střídají |
| parent_child  | malé úseky hledá, velké posílá LLM | znaky    | ne  | přesné vyhledání + dost kontextu pro odpověď |
| structure_parent | články / sekce, model dostane článek | znaky | ne  | **výchozí** – směrnice, předpisy, řády |

Navíc „obohacení“ (enrich) – co se k úseku přidá před embeddingem:
  none  = jen text úseku
  title = název dokumentu + cesta nadpisů (levné, obvykle pomůže)
  llm   = model k úseku napíše 1–2 věty kontextu („contextual retrieval“; dražší)

📖 Přehled přístupů a kdy který: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase
📖 Chunking pro AI Search (velikost, překryv): https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents
📖 Obohacení úseků metadaty: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-enrichment-phase

Zkoušení bez indexu:  python -m scripts.chunks <soubor> --compare
"""
from __future__ import annotations

import json
import logging
import math
import re
from dataclasses import dataclass
from typing import Callable

from . import config as cfg
from . import prompty
from . import tokens
from .chunking import (Chunk, Document, _normalize, _split_fixed, chunk_by_headings, chunk_fixed)

log = logging.getLogger("rag.chunkers")


# =============================================================================
# Pomocné funkce: věty
# =============================================================================

# Zkratky, za kterými tečka NEukončuje větu (malými písmeny, bez tečky)
_ABBREVIATIONS = {
    "např", "tzv", "tj", "atd", "apod", "resp", "popř", "mj", "aj", "cca", "ca", "viz", "srov",
    "č", "čl", "odst", "písm", "str", "s", "sb", "zák", "vyhl", "obr", "tab", "kap", "bod",
    "ing", "mgr", "bc", "dr", "doc", "prof", "judr", "mudr", "phdr", "rndr", "p", "pí", "sv",
    "min", "max", "hod", "tel", "kč", "ks", "a.s", "s.r.o", "spol", "st", "nám", "ul",
}
_BOUNDARY = re.compile(r"[.!?…]+[\"'“”»)\]]*\s+")


def split_sentences(text: str) -> list[str]:
    """Rozdělí text na věty. Prázdný řádek je vždy hranice (odstavec).
    Tečka za zkratkou (např., čl., odst.), za číslem (1., 12. 3. 2025) nebo za jedním písmenem
    větu neukončuje."""
    sentences: list[str] = []
    for paragraph in re.split(r"\n\s*\n", text):
        start = 0
        for m in _BOUNDARY.finditer(paragraph):
            before = paragraph[start:m.start()].rstrip()
            last_word = re.split(r"\s+", before)[-1].lower().rstrip(".") if before else ""
            next_char = paragraph[m.end():m.end() + 1]
            if (last_word in _ABBREVIATIONS or last_word.isdigit() or len(last_word) == 1
                    or (next_char and next_char.islower())):
                continue
            sentences.append(paragraph[start:m.end()].strip())
            start = m.end()
        tail = paragraph[start:].strip()
        if tail:
            sentences.append(tail)
    return [s for s in sentences if s]


def _pack(units: list[str], size: int, overlap: int, joiner: str = " ") -> list[str]:
    """Skládá jednotky (věty, odstavce) do úseků do `size` znaků. Překryv = poslední celé
    jednotky předchozího úseku, dokud se vejdou do `overlap` znaků. Jednotka delší než `size`
    se rozdělí pevnou délkou."""
    out: list[str] = []
    current: list[str] = []
    length = 0
    for unit in units:
        if len(unit) > size:                         # obří věta / tabulka → rozdělit natvrdo
            if current:
                out.append(joiner.join(current))
                current, length = [], 0
            out.extend(_split_fixed(unit, size, overlap))
            continue
        if current and length + len(joiner) + len(unit) > size:
            out.append(joiner.join(current))
            carry: list[str] = []
            carried = 0
            for prev in reversed(current):           # překryv z konce předchozího úseku
                if carried + len(prev) > overlap:
                    break
                carry.insert(0, prev)
                carried += len(prev) + len(joiner)
            current, length = carry, max(carried - len(joiner), 0)
        current.append(unit)
        length += len(unit) + (len(joiner) if length else 0)
    if current:
        out.append(joiner.join(current))
    return [p for p in out if len(p) >= cfg.MIN_CHUNK_CHARS]


def _chunks_from_pages(doc: Document, pieces_per_page: Callable[[str], list[str]], heading: str = "") -> list[Chunk]:
    chunks: list[Chunk] = []
    for page_no, raw in doc.pages:
        for piece in pieces_per_page(_normalize(raw)):
            chunks.append(Chunk(doc.source, page_no, len(chunks), piece, heading=heading))
    return chunks


# =============================================================================
# Strategie
# =============================================================================

def chunk_sentences(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """SENTENCES – úseky z celých vět, nikdy neřízne větu v půlce.

    Jak: text → věty (české zkratky a čísla se neberou jako konec věty) → skládání vět do `size`
    znaků. Překryv tvoří celé poslední věty předchozího úseku (do `overlap` znaků).
    Kdy: souvislý text (směrnice psané v odstavcích, e-maily, zápisy). U tabulek a seznamů
    pomůže méně – tam zkuste `headings` nebo `recursive`.
    📖 Sentence-based parsing: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase#sentence-based-parsing
    """
    size = size or cfg.CHUNK_CHARS
    overlap = cfg.CHUNK_OVERLAP if overlap is None else overlap
    return _chunks_from_pages(doc, lambda text: _pack(split_sentences(text), size, overlap))


_SEPARATORS = ["\n\n", "\n", ". ", "; ", ", ", " "]


def _recursive_split(text: str, size: int, separators: list[str]) -> list[str]:
    """Zkouší oddělovače od nejhrubšího (odstavec) po nejjemnější (mezera), dokud kusy nejsou
    menší než `size`. Stejná myšlenka jako RecursiveCharacterTextSplitter v LangChainu."""
    if len(text) <= size:
        return [text]
    sep = next((s for s in separators if s in text), None)
    if sep is None:                                  # nejde rozdělit → natvrdo
        return [text[i:i + size] for i in range(0, len(text), size)]
    finer = separators[separators.index(sep) + 1:]
    parts = text.split(sep)
    pieces: list[str] = []
    for i, part in enumerate(parts):
        part = part + (sep.strip() if i < len(parts) - 1 and sep.strip() else "")
        pieces.extend(_recursive_split(part, size, finer) if len(part) > size else [part])
    return pieces


def chunk_recursive(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """RECURSIVE – řeže po nejvyšší možné „úrovni“: odstavec, pak řádek, věta, čárka, slovo.

    Jak: rekurzivně dělí oddělovači od nejhrubšího, kousky pak skládá zpět do `size` znaků
    (s překryvem celých kousků). Výsledné úseky končí na přirozených hranicích.
    Kdy: smíšené dokumenty (odstavce + odrážky + krátké řádky), dobrý výchozí kandidát vedle `fixed`.
    📖 Příklad s LangChain RecursiveCharacterTextSplitter: https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents#chunking-examples
    """
    size = size or cfg.CHUNK_CHARS
    overlap = cfg.CHUNK_OVERLAP if overlap is None else overlap
    return _chunks_from_pages(
        doc, lambda text: _pack([p.strip() for p in _recursive_split(text, size, _SEPARATORS) if p.strip()],
                                size, overlap, joiner="\n"))


def chunk_tokens(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """TOKENS – pevná velikost v TOKENECH (výchozí 512 s překryvem 128 = doporučení Microsoftu).

    Jak: text → tokeny (tiktoken, tokenizér embedding modelu) → okna po `size` tokenech.
    Konec okna se zarovná na mezeru, aby úsek nekončil půlkou slova.
    Kdy: chcete mít jistotu velikosti vůči limitům modelu a předvídatelnou cenu embeddingů.
    Pozor: `size` a `overlap` jsou tady v tokenech, ne ve znacích.
    📖 https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents#content-overlap-considerations
    """
    size = size or cfg.CHUNK_TOKENS
    overlap = cfg.CHUNK_TOKEN_OVERLAP if overlap is None else overlap
    if overlap >= size:
        overlap = size // 4

    def windows(text: str) -> list[str]:
        out = []
        for w in tokens.split(text, size, overlap):
            w = w.strip()
            cut = w.rfind(" ")
            if cut > len(w) * 0.8 and not w.endswith((".", "!", "?")):
                w = w[:cut]                           # zarovnat konec na celé slovo
            while tokens.count(w) > size and " " in w:  # po dekódování se může počet o token posunout
                w = w[:w.rfind(" ")]
            if len(w) >= cfg.MIN_CHUNK_CHARS:
                out.append(w)
        return out
    return _chunks_from_pages(doc, windows)


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def _mean(vectors: list[list[float]]) -> list[float]:
    return [sum(col) / len(vectors) for col in zip(*vectors)]


def _percentile(values: list[float], p: float) -> float:
    s = sorted(values)
    if not s:
        return 1.0
    k = (len(s) - 1) * p / 100
    lo, hi = math.floor(k), math.ceil(k)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def chunk_semantic(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """SEMANTIC – řeže tam, kde se mění téma (podle podobnosti embeddingů sousedních vět).

    Jak:
      1. text → věty, každá věta jeden embedding,
      2. na každé možné hranici se porovná průměr 2 vět před ní s průměrem 2 vět za ní
         (vzdálenost = 1 − kosinová podobnost; průměr tlumí šum jednotlivých vět),
      3. řez je tam, kde vzdálenost překročí percentil `RAG_SEMANTIC_PERCENTILE` (výchozí 90 =
         10 % největších skoků) a zároveň je to lokální vrchol (ne okolí skoku),
      4. úseky delší než `size` se dělí po větách, kratší než čtvrtina `size` se slučují se sousedem.
    Kdy: dlouhé texty bez nadpisů, kde se témata střídají (zápisy, posudky, korespondence).
    Cena: jedno embedding na větu → u velkých dokumentů znatelná. Nad `RAG_SEMANTIC_MAX_SENTENCES`
    vět se automaticky použije `sentences`.
    `overlap` se u této strategie nepoužívá (hranice jsou dané tématem).
    📖 Semantic chunking: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase#semantic-chunking
    📖 Semantic chunking s Document Intelligence: https://learn.microsoft.com/azure/ai-services/document-intelligence/concept/retrieval-augmented-generation
    """
    from . import azure_clients as az                # embeddingy jen u této strategie
    size = size or cfg.CHUNK_CHARS
    chunks: list[Chunk] = []
    for page_no, raw in doc.pages:
        sentences = split_sentences(_normalize(raw))
        if len(sentences) > cfg.SEMANTIC_MAX_SENTENCES:
            log.warning("%s: %d vět > limit %d, používám strategii sentences", doc.source, len(sentences),
                        cfg.SEMANTIC_MAX_SENTENCES)
            pieces = _pack(sentences, size, cfg.CHUNK_OVERLAP)
        elif len(sentences) <= 2:
            pieces = [" ".join(sentences)] if sentences else []
        else:
            vectors = az.embed(sentences)            # jeden embedding na větu
            # Hranice za větou i: průměr 2 vět před ní vs. průměr 2 vět za ní → ostrý skok přesně na hranici
            distances = [1 - _cosine(_mean(vectors[max(0, i - 1):i + 1]), _mean(vectors[i + 1:i + 3]))
                         for i in range(len(vectors) - 1)]
            threshold = _percentile(distances, cfg.SEMANTIC_PERCENTILE)
            groups: list[list[str]] = [[sentences[0]]]
            for i, d in enumerate(distances, start=1):
                # řez jen ve vrcholu: nad prahem A zároveň lokální maximum (ne „rameno“ vedle skoku)
                left = distances[i - 2] if i >= 2 else -1.0
                right = distances[i] if i < len(distances) else -1.0
                if d > threshold and d >= left and d >= right:
                    groups.append([])
                groups[-1].append(sentences[i])
            pieces = []
            for g in groups:                         # dlouhé skupiny rozdělit po větách
                pieces.extend(_pack(g, size, 0) if sum(map(len, g)) > size else [" ".join(g)])
            merged: list[str] = []
            for p in pieces:                         # příliš krátké sloučit s předchozím
                if merged and len(p) < size / 4 and len(merged[-1]) + len(p) + 1 <= size:
                    merged[-1] += " " + p
                else:
                    merged.append(p)
            pieces = merged
        for piece in pieces:
            if len(piece) >= cfg.MIN_CHUNK_CHARS:
                chunks.append(Chunk(doc.source, page_no, len(chunks), piece))
    return chunks


def chunk_parent_child(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """PARENT_CHILD („small-to-big“) – hledá se v malých úsecích, model dostane celý nadřazený celek.

    Jak: dokument se rozdělí na „rodiče“ podle nadpisů (bez nadpisů: bloky 4× `size`) a každý
    rodič na malé „děti“ (věty do `size` znaků). Do indexu jdou děti; text rodiče se uloží do pole
    `parent` (není prohledávané) a při odpovědi ho model dostane místo dítěte. Stejný rodič se
    do promptu dá jen jednou.
    Kdy: krátké přesné úseky se dobře hledají, ale k odpovědi je potřeba širší kontext
    (podmínky, výjimky, tabulky s vysvětlivkami). Doporučená `size` je menší, např. 500–800.
    Vypnout použití rodiče při odpovědi: `RAG_USE_PARENT=false` (pro porovnání).
    📖 Parent/child (one-to-many) ve schématu indexu: https://learn.microsoft.com/azure/search/vector-store#schema-of-a-vector-index
    """
    size = size or min(cfg.CHUNK_CHARS, 800)
    overlap = min(cfg.CHUNK_OVERLAP, size // 4) if overlap is None else overlap
    parents = chunk_by_headings(doc, size=max(size * 4, 2000), overlap=0)
    chunks: list[Chunk] = []
    for parent in parents:
        parent_text = parent.text[:cfg.PARENT_MAX_CHARS]
        for piece in _pack(split_sentences(parent.text), size, overlap):
            chunks.append(Chunk(doc.source, parent.page, len(chunks), piece, heading=parent.heading,
                                meta={"parent": parent_text, "parent_index": parent.index}))
    return chunks


# =============================================================================
# Strukturované dokumenty: směrnice, provozní řády, technické návody
# =============================================================================
# Myšlenka: hranice úseku = hranice článku/sekce, ne počet znaků. Struktura se pozná z číslování
# v textu (Článek 5, § 3, 3.2.1, Příloha A …), takže funguje i pro PDF, ze kterých pypdf nadpisy
# jako styly nevytáhne. Uvnitř sekce se drží pohromadě „atomické bloky“: odstavec, číslovaný postup
# (včetně úvodní věty s dvojtečkou), odrážky a tabulka. Velký blok se dělí po položkách / řádcích
# (u tabulky se opakuje záhlaví).
# 📖 Custom code / document structure: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase#custom-code
# 📖 Struktura dokumentu a volba přístupu: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase#document-structure

_UP = "A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ"
_STRUCT_HEADINGS: list[tuple[int, re.Pattern]] = [
    (1, re.compile(r"^(ČÁST|Část)\s+\S+.*$")),
    (1, re.compile(r"^(HLAVA|Hlava|KAPITOLA|Kapitola)\s+\S+.*$")),
    (1, re.compile(r"^(PŘÍLOHA|Příloha)\b.*$")),
    (2, re.compile(r"^(ČLÁNEK|Článek|Čl\.)\s*[0-9IVXLC]+[a-z]?\.?(\s.*)?$")),
    (2, re.compile(r"^§\s*\d+[a-z]?\.?(\s.*)?$")),
]
_DECIMAL = re.compile(rf"^(\d{{1,2}}(?:\.\d{{1,2}}){{0,3}})\.?\s+([{_UP}].*)$")
# Římské číslování kapitol: „II Odpovědnosti“, „IV.1 Politika“, „VIII. Změnový list“
_ROMAN = re.compile(rf"^(X{{0,3}}(?:IX|IV|V?I{{1,3}}|V))((?:\.\d{{1,2}}){{0,3}})\.?\s+([{_UP}].*)$")
_ITEM = re.compile(r"^(\d{1,2}[.)]|[a-z][.)]|\(\d{1,2}\)|\([a-z]\)|[-–•*▪])\s+\S")
_ITEM_NUM = re.compile(r"^(\d{1,2})[.)]\s")
_TABLE = re.compile(r"\S\s\|\s\S|^<t(able|r)\b")


def _looks_like_title(text: str) -> bool:
    """Krátký řádek bez tečky na konci – nadpis, ne věta."""
    t = text.strip()
    if t.endswith(".") and re.search(r"(\ba\.\s?s|\bs\.\s?r\.\s?o|\bč|\bs)\.$", t):
        t = t[:-1]                                   # „Politika Letiště Praha, a. s.“ – zkratka, ne konec věty
    return 0 < len(t) <= 90 and len(t.split()) <= 12 and not t.endswith((".", ",", ";", ":"))


def detect_heading(line: str, next_lines: list[str] | None = None,
                   prev_lines: list[str] | None = None) -> tuple[int, str] | None:
    """Pozná nadpis podle Markdownu (#) nebo číslování směrnic. Vrací (úroveň, text) nebo None.
    Jednomístné „N. Něco“ je nadpis jen tehdy, když před ním není krok „N−1.“ a za ním „N+1.“
    (to je číslovaný postup)."""
    s = line.strip()
    if not s or len(s) > 120:
        return None
    m = re.match(r"^(#{1,6})\s+(.+)$", s)
    if m:
        return len(m.group(1)), m.group(2).strip()
    for level, pattern in _STRUCT_HEADINGS:
        if pattern.match(s):
            return level, s
    m = _DECIMAL.match(s)
    if m and _looks_like_title(m.group(2)):
        parts = m.group(1).split(".")
        if len(parts) == 1 and re.match(r"^\d{1,2}[.)]\s", s):   # „3. Text“ – nadpis, nebo krok postupu?
            n = int(parts[0])                        # („3 Text“ bez tečky je vždy nadpis kapitoly)
            nxt_num = next((int(mm.group(1)) for ln in (next_lines or [])[:6]
                            if (mm := _ITEM_NUM.match(ln.strip()))), None)
            prev_num = next((int(mm.group(1)) for ln in reversed((prev_lines or [])[-6:])
                             if (mm := _ITEM_NUM.match(ln.strip()))), None)
            if nxt_num == n + 1 or prev_num == n - 1:
                return None                          # sousední krok před/za ním → číslovaný postup
        return 1 + len(parts), s
    m = _ROMAN.match(s)
    if m and _looks_like_title(m.group(3)) and re.search(r"[^\W\d_]{3,}", m.group(3)):   # ne „IV.1 O P“ z tabulky
        sub = [x for x in m.group(2).split(".") if x]
        # Samotné „V“ / „I“ jsou i předložka a spojka („V Praze dne 8. 9.“) → bez číslic a max. 8 slov
        if sub or m.group(1) not in ("I", "V", "X") or (not re.search(r"\d", m.group(3)) and len(m.group(3).split()) <= 8):
            return 1 + len(sub), s
    letters = [c for c in s if c.isalpha()]
    digits = sum(c.isdigit() for c in s)
    if (4 <= len(s) <= 80 and len(letters) >= 5 and all(c.isupper() for c in letters) and len(s.split()) <= 10
            and digits < len(letters) and re.search(r"[^\W\d_]{4,}", s)   # ne „DIČ CZ699003361“, „VI.,(5) O P P“
            and not s.endswith((".", ",", ";", ":"))):
        return 1, s                                  # ŘÁDEK VELKÝMI PÍSMENY (ne „RESET.“ z tabulky)
    return None


@dataclass
class _Block:
    kind: str                                        # para | list | table
    lines: list[str]
    page: int

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


@dataclass
class _Section:
    path: list[str]
    page: int
    blocks: list[_Block]

    @property
    def heading(self) -> str:
        return " › ".join(self.path)

    @property
    def body(self) -> str:
        return "\n\n".join(b.text for b in self.blocks)


def parse_structure(doc: Document) -> list[_Section]:
    """Rozloží dokument na sekce (cesta nadpisů) a v nich atomické bloky. Stránky se spojí,
    takže článek přes hranici stránky PDF zůstane jeden; u bloku se pamatuje stránka začátku."""
    lines: list[tuple[int, str]] = []
    for page_no, raw in doc.pages:
        lines.extend((page_no, ln.strip()) for ln in _normalize(raw).split("\n"))
    sections: list[_Section] = [_Section([], lines[0][0] if lines else 1, [])]
    path: list[tuple[int, str]] = []
    current: _Block | None = None
    i = 0
    while i < len(lines):
        page, line = lines[i]
        nxt = [ln for _, ln in lines[i + 1:i + 8] if ln]
        prv = [ln for _, ln in lines[max(0, i - 12):i] if ln]
        heading = detect_heading(line, nxt, prv) if line else None
        # Název přes dva řádky (PDF): ŘÁDEK VELKÝMI hned za jiným ŘÁDKEM VELKÝMI → jeden nadpis
        if (heading and heading[0] == 1 and line.isupper() and sections[-1].path and not sections[-1].blocks
                and sections[-1].path[-1].isupper() and len(sections[-1].path) == len(path) and path[-1][0] == 1):
            path[-1] = (1, f"{path[-1][1]} {line}")
            sections[-1].path[-1] = path[-1][1]
            i += 1
            continue
        if heading:
            level, title = heading
            # „Článek 5“ a název na dalším řádku → jeden nadpis „Článek 5 Výjimky“
            j = i + 1
            while j < len(lines) and not lines[j][1]:
                j += 1
            if (level == 2 and re.fullmatch(r"(ČLÁNEK|Článek|Čl\.|§)\s*\S+\.?", title) and j < len(lines)
                    and _looks_like_title(lines[j][1]) and not detect_heading(lines[j][1])):
                title, i = f"{title} {lines[j][1]}", j
            path = [p for p in path if p[0] < level] + [(level, title)]
            sections.append(_Section([t for _, t in path], page, []))
            current = None
        elif not line:
            current = None                           # prázdný řádek ukončí odstavec
        else:
            is_item = bool(_ITEM.match(line))
            is_table = bool(_TABLE.search(line))
            blocks = sections[-1].blocks
            if is_table:
                if current is None or current.kind != "table":
                    current = _Block("table", [], page)
                    blocks.append(current)
                current.lines.append(line)
            elif is_item:
                # položka seznamu: přidá se k probíhajícímu seznamu, nebo k úvodní větě s dvojtečkou
                if current is not None and (current.kind == "list" or
                                            (current.kind == "para" and current.lines[-1].endswith(":"))):
                    current.kind = "list"
                    current.lines.append(line)
                else:
                    current = _Block("list", [line], page)
                    blocks.append(current)
            elif current is not None and current.kind in ("para", "list"):
                current.lines[-1] += " " + line       # pokračování zalomeného řádku (PDF)
            else:
                current = _Block("para", [line], page)
                blocks.append(current)
        i += 1
    return [s for s in sections if s.blocks]


def _tail_sentences(text: str, overlap: int) -> str:
    """Poslední celé věty textu, které se vejdou do `overlap` znaků (překryv mezi úseky jednoho článku)."""
    if overlap <= 0:
        return ""
    out: list[str] = []
    for sentence in reversed(split_sentences(text)):
        if len(" ".join([sentence] + out)) > overlap:
            break
        out.insert(0, sentence)
    return " ".join(out)


def _split_block(block: _Block, size: int, overlap: int = 0) -> list[str]:
    """Blok větší než `size`: tabulku po řádcích se záhlavím, seznam po položkách s úvodní větou,
    odstavec po větách."""
    if block.kind == "table":
        header, rows = block.lines[0], block.lines[1:]
        out, cur = [], [header]
        for row in rows:
            if len("\n".join(cur + [row])) > size and len(cur) > 1:
                out.append("\n".join(cur))
                cur = [header]
            cur.append(row)
        out.append("\n".join(cur))
        return out
    if block.kind == "list":
        intro = block.lines[0] if not _ITEM.match(block.lines[0]) else ""
        items = block.lines[1:] if intro else block.lines
        out, cur = [], []
        for item in items:
            candidate = "\n".join(([intro] if intro else []) + cur + [item])
            if len(candidate) > size and cur:
                out.append("\n".join(([intro] if intro else []) + cur))
                cur = []
            cur.append(item)
        out.append("\n".join(([intro] if intro else []) + cur))
        return out
    return _pack(split_sentences(block.text), size, overlap)


def _section_pieces(section: _Section, size: int, overlap: int) -> list[tuple[str, int]]:
    """Bloky sekce poskládané do úseků ≤ size (bez nadpisu). Vrací [(text, stránka)]."""
    pieces: list[tuple[str, int]] = []
    cur: list[_Block] = []
    for block in section.blocks:
        if len(block.text) > size:
            if cur:
                pieces.append(("\n\n".join(b.text for b in cur), cur[0].page))
                cur = []
            pieces.extend((t, block.page) for t in _split_block(block, size, overlap))
            continue
        if cur and len("\n\n".join(b.text for b in cur + [block])) > size:
            pieces.append(("\n\n".join(b.text for b in cur), cur[0].page))
            # Překryv: poslední celé věty předchozího úseku (tabulky a seznamy celé, jen když se vejdou)
            last = cur[-1]
            if last.kind == "para":
                tail = _tail_sentences(last.text, overlap)
                cur = [_Block("para", [tail], last.page)] if tail else []
            else:
                cur = [last] if overlap and len(last.text) <= overlap else []
        cur.append(block)
    if cur:
        pieces.append(("\n\n".join(b.text for b in cur), cur[0].page))
    return pieces


def _with_heading(heading: str, body: str) -> str:
    return f"{heading}\n{body}" if heading else body


def chunk_structure(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """STRUCTURE – úsek = článek / sekce podle číslování; kroky, odrážky a tabulky se nedělí.

    Jak: rozpozná nadpisy (Část, Kapitola, Článek, Čl., §, 1. / 1.1 / 1.1.1, Příloha, ŘÁDEK VELKÝMI,
    Markdown #) → sekce s cestou nadpisů („Článek 5 Výjimky › 5.2 Postup“). Sekce se skládá z bloků
    (odstavec, číslovaný postup i s úvodní větou, tabulka). Úsek = sekce s nadpisem na začátku;
    krátké sousední sekce téhož článku se slučují, dlouhé se dělí mezi bloky.
    Kdy: směrnice, předpisy, provozní řády, technické návody – i jako PDF bez stylů nadpisů.
    `overlap`: když se dlouhý článek dělí na víc úseků, další úsek začne posledními celými větami
    předchozího (do `overlap` znaků, výchozí RAG_STRUCTURE_OVERLAP). Mezi články se nepřekrývá.
    """
    size = size or cfg.CHUNK_CHARS
    overlap = cfg.STRUCTURE_OVERLAP if overlap is None else overlap
    chunks: list[Chunk] = []
    pending_head, pending_body, pending_page, pending_root = "", "", 0, None

    def flush():
        nonlocal pending_body
        if pending_body and len(pending_head) + len(pending_body) >= cfg.MIN_CHUNK_CHARS:
            chunks.append(Chunk(doc.source, pending_page, len(chunks), _with_heading(pending_head, pending_body),
                                heading=pending_head))
        pending_body = ""

    sections = parse_structure(doc)
    # Název dokumentu nad všemi sekcemi (např. „SMĚRNICE O BEZPEČNOSTI“) není společný článek
    # = první nadpis dokumentu, pokud je nejvyšší úrovně (pozdější KAPITOLA ho v cestě nahradí)
    first = sections[0].path[0] if sections and sections[0].path else None
    title = first if first and (detect_heading(first) or (0, ""))[0] == 1 else None

    def shared_parent(a: list[str] | None, b: list[str]) -> bool:
        """Mají sekce společný článek/kapitolu (ne jen název dokumentu)? Pak se smí slepit."""
        if a is None:
            return False
        common = 0
        for x, y in zip(a, b):
            if x != y:
                break
            common += 1
        return common - (1 if title and common and a[0] == title else 0) >= 1

    for sec in sections:
        root = sec.path
        pieces = _section_pieces(sec, max(size - len(sec.heading) - 1, size // 2), overlap)
        if len(pieces) == 1:
            body = pieces[0][0]
            combined = len(pending_body) + len(sec.heading) + len(body) + 4
            if pending_body and shared_parent(pending_root, root) and combined <= size:
                pending_body += f"\n\n{sec.path[-1] if sec.path else ''}\n{body}".rstrip()
                continue                             # krátká sekce přilepena k předchozí (stejný článek)
            flush()
            pending_head, pending_body, pending_page, pending_root = sec.heading, body, pieces[0][1], root
            continue
        flush()
        for text, page in pieces:
            chunks.append(Chunk(doc.source, page, len(chunks), _with_heading(sec.heading, text), heading=sec.heading))
    flush()
    return chunks


def chunk_structure_parent(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """STRUCTURE_PARENT – malé úseky po blocích, model dostane celý článek (rodič).

    Jak: stejné sekce jako `structure`; každá sekce se rozdělí po blocích na malé úseky (výchozí
    600 znaků) pro přesné vyhledání. Text celé sekce se uloží do pole `parent` a při odpovědi ho model
    dostane celý – i s výjimkami, podmínkami a dalšími kroky, které v malém úseku nejsou.
    Kdy: směrnice typu „pravidlo + výjimky“, postupy, kde dotaz míří na jeden krok, ale odpověď
    potřebuje celý postup.
    """
    size = size or min(cfg.CHUNK_CHARS, 600)
    overlap = cfg.STRUCTURE_OVERLAP // 2 if overlap is None else overlap   # malý překryv mezi úseky článku
    chunks: list[Chunk] = []
    pi = 0
    for sec in parse_structure(doc):
        windows = _parent_windows(sec, cfg.PARENT_MAX_CHARS)
        body = sec.body if len(windows) > 1 else ""
        base, after = pi, 0
        pi += len(windows)
        for text, page in _section_pieces(sec, max(size - len(sec.heading) - 1, size // 2), overlap):
            if len(text) >= cfg.MIN_CHUNK_CHARS:
                wi = _window_of(windows, body, text, after)
                if wi is not None and body:
                    after = max(after, body.find(text[:80], after))   # úseky jdou popořadě
                meta = {"parent": windows[wi][1], "parent_index": base + wi} if wi is not None else {}
                chunks.append(Chunk(doc.source, page, len(chunks), _with_heading(sec.heading, text), heading=sec.heading,
                                    meta=meta))
    return chunks


def _parent_windows(sec: _Section, limit: int) -> list[tuple[tuple[int, int], str]]:
    """Rodič(e) sekce: celá sekce, když se vejde do `limit` znaků; jinak po sobě jdoucí okna po celých blocích.
    Bez toho by úsek z konce dlouhé sekce (nebo dokumentu bez článků = jedna sekce) dostal jako rodiče
    jen začátek sekce, ve kterém vůbec není. Vrací [((od, do) v sec.body, text rodiče s nadpisem)]."""
    body = sec.body
    room = max(limit - len(sec.heading) - 1, limit // 2)
    if len(body) <= room:
        return [((0, len(body)), _with_heading(sec.heading, body))]
    windows: list[tuple[tuple[int, int], str]] = []
    start = pos = 0
    for b in sec.blocks:
        end = pos + len(b.text)
        if end - start > room and pos > start:     # blok se už nevejde → uzavřít okno před ním
            windows.append(((start, pos), body[start:pos].rstrip()))
            start = pos
        pos = end + 2                                # "\n\n" mezi bloky
    windows.append(((start, len(body)), body[start:]))
    # Blok delší než okno (velká tabulka) → ořez; nadpis sekce u každého okna
    return [(span, _with_heading(sec.heading, text[:room])) for span, text in windows]


def _window_of(windows: list[tuple[tuple[int, int], str]], body: str, piece: str, after: int = 0) -> int | None:
    """Index okna, ve kterém úsek začíná (hledá se začátek úseku v těle sekce od pozice `after`).
    Nenalezeno → None (model pak dostane samotný úsek)."""
    if len(windows) == 1:
        return 0
    at = body.find(piece[:80], after)
    if at < 0:
        return None
    return next((i for i, ((a, b), _) in enumerate(windows) if a <= at < b), len(windows) - 1)


def chunk_hierarchical(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """HIERARCHICAL – do indexu jdou dvě úrovně: celé sekce (pro přehledové otázky) i malé úseky
    (pro detail; ty mají v `parent` celou sekci).

    Kdy: mix dotazů „shrň, co říká článek 5“ a „jaká je rychlost v zóně B“. Index je zhruba 2× větší.
    """
    size = size or min(cfg.CHUNK_CHARS, 600)
    children = chunk_structure_parent(doc, size, overlap)
    sections = chunk_structure(doc, max(size * 4, 2400), 0)
    for c in sections:
        c.meta["level"] = "section"
    out = children + sections
    for i, c in enumerate(out):
        c.index = i
    return out


_REF_PATTERNS = [
    ("par", re.compile(r"§\s*(\d+[a-z]?)")),
    ("cl", re.compile(r"\b(?:článe?k\w*|článc\w*|čl\.)\s*(\d+[a-z]?)", re.IGNORECASE)),   # článek, článku, článcích, čl.
    ("kap", re.compile(r"\bkapitol\w*\s*(\d+)", re.IGNORECASE)),
    ("pril", re.compile(r"\bpříloh\w*\s*(?:č\.\s*)?([A-Z0-9]+)\b", re.IGNORECASE)),
]


def find_references(text: str) -> list[tuple[str, str]]:
    """Odkazy na jiné části směrnice v textu: „podle § 6“, „článku 8“, „kapitoly 5“, „Přílohy A“.
    Vrací [(druh, číslo)] bez duplicit, v pořadí výskytu. První řádek (nadpis úseku) se přeskakuje."""
    body = text.split("\n", 1)[1] if "\n" in text else text
    found: list[tuple[str, str]] = []
    for kind, pattern in _REF_PATTERNS:
        for m in pattern.finditer(body):
            ref = (kind, m.group(1).upper() if kind == "pril" else m.group(1))
            if ref not in found:
                found.append(ref)
    return found


def heading_matches(heading: str, ref: tuple[str, str]) -> bool:
    """Je poslední nadpis v cestě (např. „Článek 8 Hlášení“) tou částí, na kterou odkaz míří?"""
    last = heading.split(" › ")[-1].strip() if heading else ""
    kind, num = ref
    pattern = {
        "par": rf"^§\s*{re.escape(num)}\b",
        "cl": rf"^(ČLÁNEK|Článek|Čl\.)\s*{re.escape(num)}\b",
        "kap": rf"^((KAPITOLA|Kapitola)\s*{re.escape(num)}\b|{re.escape(num)}\.?\s+\D)",
        "pril": rf"^(PŘÍLOHA|Příloha)\s*(č\.\s*)?{re.escape(num)}\b",
    }[kind]
    return bool(re.match(pattern, last, re.IGNORECASE if kind == "pril" else 0))


PROPOSITION_PROMPT = """Rozděl text směrnice nebo návodu na samostatné, soběstačné výroky (propozice).
Každý výrok:
- obsahuje jedno pravidlo, povinnost, výjimku, hodnotu nebo krok postupu,
- dává smysl sám o sobě: doplň, čeho se týká (článek, zařízení, role) – žádné „toto“, „výše uvedené“,
- zachová čísla, lhůty, jednotky a názvy přesně.
Číslovaný postup ponech jako jeden výrok se všemi kroky. Vrať pouze JSON pole řetězců."""


def chunk_propositions(doc: Document, size: int | None = None, overlap: int | None = None) -> list[Chunk]:
    """PROPOSITIONS – model rozepíše každou sekci na samostatná tvrzení; tvrzení se hledají,
    model při odpovědi dostane celou sekci (rodič).

    Kdy: hutné předpisy, kde jedna věta obsahuje víc pravidel a výjimek. Nejpřesnější vyhledání,
    ale nejdražší indexace (jedno volání chat modelu na sekci, limit `RAG_PROPOSITION_MAX_SECTIONS`).
    Při chybě modelu se sekce zaindexuje celá.
    📖 LLM augmentation: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase#language-model-augmentation
    """
    from . import azure_clients as az
    sections = chunk_structure(doc, max(size or 3000, 1500), 0)
    if len(sections) > cfg.PROPOSITION_MAX_SECTIONS:
        log.warning("%s: %d sekcí > RAG_PROPOSITION_MAX_SECTIONS, používám structure", doc.source, len(sections))
        return sections
    chunks: list[Chunk] = []
    for sec in sections:
        props: list[str] = []
        try:
            raw = az.chat([{"role": "system", "content": prompty.get("proposition")},
                           {"role": "user", "content": sec.text}], max_completion_tokens=3000)
            m = re.search(r"\[.*\]", raw, re.DOTALL)
            props = [str(p).strip() for p in json.loads(m.group(0))] if m else []
        except Exception as e:
            log.warning("Propozice pro %s #%d selhaly: %s", doc.source, sec.index, e)
        for p in [p for p in props if len(p) >= cfg.MIN_CHUNK_CHARS] or [sec.text]:
            chunks.append(Chunk(doc.source, sec.page, len(chunks), _with_heading(sec.heading, p) if p != sec.text else p,
                                heading=sec.heading, meta={"parent": sec.text[:cfg.PARENT_MAX_CHARS]}))
    return chunks


# =============================================================================
# Registr
# =============================================================================

@dataclass(frozen=True)
class Strategy:
    name: str
    label: str
    fn: Callable[..., list[Chunk]]
    unit: str = "chars"                              # "chars" | "tokens"
    needs_azure: bool = False
    description: str = ""
    default_size: Callable[[], int] | None = None      # výchozí délka/překryv, když se liší od RAG_CHUNK_CHARS/OVERLAP
    default_overlap: Callable[[], int] | None = None


STRATEGIES: dict[str, Strategy] = {s.name: s for s in [
    Strategy("fixed", "pevná délka", chunk_fixed, description="Pevná délka s překryvem, řez na konci věty."),
    Strategy("tokens", "pevný počet tokenů", chunk_tokens, unit="tokens",
             description="512 tokenů / 128 překryv (doporučení Microsoftu)."),
    Strategy("sentences", "celé věty", chunk_sentences, description="Skládá celé věty, nikdy neřízne větu."),
    Strategy("recursive", "rekurzivně (odstavec → věta)", chunk_recursive,
             description="Řeže po odstavcích, řádcích, větách – co nejvýš to jde."),
    Strategy("headings", "podle nadpisů", chunk_by_headings, description="Sekce pod nadpisy, krátké se slučují."),
    Strategy("semantic", "sémanticky (změna tématu)", chunk_semantic, needs_azure=True,
             description="Řez při změně tématu podle embeddingů vět (dražší)."),
    Strategy("parent_child", "small-to-big (rodič/dítě)", chunk_parent_child,
             description="Hledá malé úseky, model dostane celou sekci.",
             default_size=lambda: min(cfg.CHUNK_CHARS, 800),
             default_overlap=lambda: min(cfg.CHUNK_OVERLAP, min(cfg.CHUNK_CHARS, 800) // 4)),
    Strategy("structure", "podle článků a číslování", chunk_structure,
             description="Článek/sekce podle číslování (Čl., §, 1.1), kroky a tabulky se nedělí. I pro PDF.",
             default_overlap=lambda: cfg.STRUCTURE_OVERLAP),
    Strategy("structure_parent", "články: malé úseky + celý článek", chunk_structure_parent,
             description="Hledá malé úseky článku, model dostane celý článek s výjimkami.",
             default_size=lambda: min(cfg.CHUNK_CHARS, 600), default_overlap=lambda: cfg.STRUCTURE_OVERLAP // 2),
    Strategy("hierarchical", "hierarchicky (článek + detail)", chunk_hierarchical,
             description="Indexuje celé články i malé úseky – přehled i detail.",
             default_size=lambda: min(cfg.CHUNK_CHARS, 600), default_overlap=lambda: cfg.STRUCTURE_OVERLAP // 2),
    Strategy("propositions", "tvrzení od LLM", chunk_propositions, needs_azure=True,
             description="Model rozepíše článek na samostatná pravidla (nejdražší indexace)."),
]}

assert tuple(STRATEGIES) == cfg.CHUNK_STRATEGIES, "config.CHUNK_STRATEGIES musí odpovídat registru"


def describe() -> list[dict]:
    """Popis strategií pro frontend a nápovědu skriptů."""
    return [{"name": s.name, "label": s.label, "unit": s.unit, "needs_azure": s.needs_azure,
             "description": s.description,
             "default_size": s.default_size() if s.default_size else None,
             "default_overlap": s.default_overlap() if s.default_overlap else None} for s in STRATEGIES.values()]


# =============================================================================
# Obohacení úseků (enrichment)
# =============================================================================

ENRICH_PROMPT = """Dostaneš začátek dokumentu a jeden jeho úsek. Napiš 1–2 krátké věty česky, které úsek
zasadí do kontextu dokumentu (o čem dokument je, ke které části úsek patří, koho nebo čeho se týká),
aby úsek dával smysl i vytržený z dokumentu. Neopakuj obsah úseku. Vrať jen ty věty."""


def enrich(doc: Document, chunks: list[Chunk], mode: str | None = None) -> list[Chunk]:
    """Doplní k úsekům `meta["context"]` – text, který se embeduje a fulltextově hledá spolu s úsekem.

    title: „Název dokumentu › Nadpis › Podnadpis“ – zdarma, pomáhá u otázek typu „co říká směrnice X“.
    llm:   „contextual retrieval“ – model ke každému úseku napíše, kam patří. Pomáhá úsekům, které
           samy o sobě nedávají smysl („Lhůta je 30 dní.“ – lhůta čeho?). Stojí jedno volání
           chat modelu na úsek; nad `RAG_ENRICH_MAX_CHUNKS` úseků se použije jen `title`.
    📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-enrichment-phase#augment-your-chunks
    """
    # WORKSHOP: porovnejte evaluací enrich=none / title / llm při stejném chunkingu
    mode = mode or cfg.ENRICH
    if mode not in cfg.ENRICH_MODES:
        raise ValueError(f"Neznámý režim obohacení: {mode} (povolené: {', '.join(cfg.ENRICH_MODES)})")
    if mode == "none":
        return chunks
    code = (doc.meta or {}).get("code")                 # číslo předpisu z titulní strany (app/doc_meta.py)
    title = f"{doc.title} ({code})" if code and code not in doc.title else doc.title
    glossary = ((doc.meta or {}).get("abbreviations") or {}) if cfg.ABBR_CONTEXT else {}
    from .doc_meta import abbreviations_in
    for c in chunks:
        if c.meta.get("card"):                           # karta dokumentu má kontext už z doc_meta
            continue
        c.meta["context"] = " › ".join(p for p in [title, c.heading] if p)
        # Zkratky z oddílu „Zkratky“ dokumentu, které úsek používá → jejich význam do kontextu, aby úsek
        # s „SeMS“ našel i dotaz „Security Management System“ (a naopak). Nejvýš 8 na úsek.
        used = list(abbreviations_in(c.text, glossary).items())[:8]
        if used:
            c.meta["context"] += " | Zkratky: " + "; ".join(f"{a} = {m}" for a, m in used)
    if mode == "llm":
        if len(chunks) > cfg.ENRICH_MAX_CHUNKS:
            log.warning("%s: %d úseků > RAG_ENRICH_MAX_CHUNKS=%d, obohacuji jen názvem", doc.source, len(chunks),
                        cfg.ENRICH_MAX_CHUNKS)
            return chunks
        from . import azure_clients as az
        head = "\n".join(t for _, t in doc.pages)[:3000]
        for c in chunks:
            if c.meta.get("card"):
                continue
            try:
                extra = az.chat([{"role": "system", "content": prompty.get("enrich")},
                                 {"role": "user", "content": f"ZAČÁTEK DOKUMENTU „{doc.title}“:\n{head}\n\nÚSEK:\n{c.text}"}],
                                max_completion_tokens=1000).strip()
                c.meta["context"] = f"{c.meta['context']}. {extra}" if extra else c.meta["context"]
            except Exception as e:                   # obohacení je bonus – úsek nezahazujeme
                log.warning("Obohacení úseku %s #%d selhalo: %s", doc.source, c.index, e)
    return chunks


def embedding_text(c: Chunk) -> str:
    """Text, ze kterého se počítá embedding: kontext + úsek."""
    ctx = c.meta.get("context", "")
    return f"{ctx}\n{c.text}" if ctx else c.text
