"""
Export odpovědi do Wordu (.docx): otázka, odpověď (odrážky, tučné), varování k platnosti, citované zdroje.

Odpověď skládá prohlížeč z toho, co už zobrazil (POST /api/export/docx), server nic nedohledává ani neukládá.
Tisk / PDF se dělá v prohlížeči (static/index.html: printAnswer).

    >>> from app import export
    >>> open("odpoved.docx", "wb").write(export.answer_docx("Kdo…?", "Vedoucí [1]", [{"n": 1, "source": "a.pdf", "page": 2}]))
"""
from __future__ import annotations

import io
import re
from datetime import datetime

from docx import Document
from docx.shared import Pt, RGBColor

DISCLAIMER = ("Odpověď vygeneroval AI asistent z úryvků firemních dokumentů. Před použitím ji ověřte "
              "v platném znění citovaného předpisu.")
_CITE = re.compile(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]")
_BULLET = re.compile(r"^\s*[-*•]\s+")
_NUMBERED = re.compile(r"^\s*\d+[.)]\s+")


def cited_numbers(answer: str) -> set[int]:
    out: set[int] = set()
    for m in _CITE.finditer(answer or ""):
        out.update(int(n) for n in re.split(r"\s*[,;]\s*", m.group(1)) if n.isdigit())
    return out


def _page_text(c: dict) -> str:
    """Strana u citace; záznam změn (jeden úsek přes celý dokument) → rozsah stran se změnami."""
    if c.get("card"):
        return ""
    if c.get("changes"):
        ps, parts = sorted({int(p) for p in c.get("changes_pages") or []}), []
        for p in ps:
            if parts and p == parts[-1][1] + 1:
                parts[-1][1] = p
            else:
                parts.append([p, p])
        rng = ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in parts)
        return "přehled změn" + (f", str. {rng}" if rng else " (celý dokument)")
    return f"strana {c['page']}" if c.get("page") else ""


def used_citations(answer: str, citations: list[dict]) -> list[dict]:
    """Jen úryvky, na které odpověď odkazuje [n]; když neodkazuje na žádný, všechny."""
    nums = cited_numbers(answer)
    used = [c for c in citations if c.get("n") in nums]
    return used or list(citations)


def _runs(par, text: str) -> None:
    """**tučné** → tučný run, zbytek obyčejně."""
    for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text)):
        if part:
            par.add_run(part).bold = bool(i % 2)


def answer_docx(question: str, answer: str, citations: list[dict] | None = None, *,
                warnings: list[str] | None = None, when: datetime | None = None) -> bytes:
    citations = citations or []
    doc = Document()
    st = doc.styles["Normal"]
    st.font.name, st.font.size = "Calibri", Pt(11)

    doc.add_heading("Odpověď asistenta nad dokumenty", level=1)
    meta = doc.add_paragraph()
    r = meta.add_run((when or datetime.now()).strftime("%d. %m. %Y %H:%M"))
    r.font.size, r.font.color.rgb = Pt(9), RGBColor(0x66, 0x66, 0x66)

    doc.add_heading("Otázka", level=2)
    doc.add_paragraph(question.strip())

    doc.add_heading("Odpověď", level=2)
    for line in (answer or "").splitlines():
        if not line.strip():
            continue
        if _BULLET.match(line):
            _runs(doc.add_paragraph(style="List Bullet"), _BULLET.sub("", line))
        elif _NUMBERED.match(line):
            _runs(doc.add_paragraph(style="List Number"), _NUMBERED.sub("", line))
        elif line.lstrip().startswith("#"):
            doc.add_heading(line.lstrip("# ").strip(), level=3)
        else:
            _runs(doc.add_paragraph(), line.strip())

    for w in warnings or []:
        p = doc.add_paragraph()
        run = p.add_run("⚠ " + w)
        run.font.color.rgb = RGBColor(0x9A, 0x67, 0x00)

    used = used_citations(answer, citations)
    if used:
        doc.add_heading("Zdroje", level=2)
        for c in used:
            p = doc.add_paragraph()
            p.add_run(f"[{c.get('n')}] ").bold = True
            name = c.get("title") or c.get("source") or ""
            code = f"{c['code']} – " if c.get("code") and c.get("code") not in name else ""
            p.add_run(f"{code}{name}")
            details = [f"soubor {c['source']}" if c.get("source") and c.get("source") != name else "",
                       _page_text(c)]
            if (v := c.get("validity")) and v.get("label"):
                details.append(f"⚠ {v['label']}")
            if extra := ", ".join(d for d in details if d):
                p.add_run(f" ({extra})")
            snippet = " ".join((c.get("snippet") or "").split())
            if snippet:
                q = doc.add_paragraph()
                run = q.add_run(snippet[:400] + ("…" if len(snippet) > 400 else ""))
                run.italic, run.font.size = True, Pt(9)
                q.paragraph_format.left_indent = Pt(18)

    p = doc.add_paragraph()
    run = p.add_run(DISCLAIMER)
    run.font.size, run.font.color.rgb = Pt(8), RGBColor(0x66, 0x66, 0x66)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()
