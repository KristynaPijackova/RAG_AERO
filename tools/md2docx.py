"""
Převod Markdown → DOCX pro dokumenty projektu (Plan, Workshop, Technický průvodce, RAG a Azure AI Search, Benchmark).

Použití (z kořene projektu):
    python tools/md2docx.py Plan_pripravy_RAG_workshop.md            # → Plan_pripravy_RAG_workshop.docx
    python tools/md2docx.py *.md --template Plan_pripravy_RAG_workshop.docx

Šablona: styly, písmo (Calibri), velikost stránky a okraje se berou z existujícího .docx stejného jména
(nebo z --template); obsah se nahradí. Mapování: první `#` = Title, `##` = Heading 1, `###` = Heading 2,
`####` = Heading 3. Řádek nad prvním `#` = štítek (malé tučné verzálky), první odstavec pod ním = perex.

Podporuje: odstavce (řádek začínající 📖, nebo zakončený dvěma mezerami / `\\` = nový řádek), odrážky
(vnořené, úkoly `[x]`/`[ ]` → ☑/☐), číslované seznamy (každý od 1), tabulky (menší písmo, šířky sloupců
podle obsahu, prázdné záhlaví se vynechá), bloky kódu, citace `>` (podbarvený rámeček), obrázky,
**tučné**, *kurzívu*, `kód` a odkazy. n-tý blok ```mermaid se nahradí obrázkem <název>_diagram<n>.png
vedle .md (např. tools/diagram_rag_flow.py); když chybí, vloží se jako kód. Potřebuje jen python-docx.
"""
from __future__ import annotations

import argparse
import copy
import os
import re
import sys
import zlib
from pathlib import Path

from docx import Document
from docx.enum.text import WD_BREAK
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Emu, Pt, RGBColor

CODE_FONT = "Consolas"
CODE_BLOCK_SIZE = Pt(8.5)
CODE_INLINE_SIZE = Pt(9.5)
CODE_COLOR = RGBColor(0x8B, 0x1E, 0x3F)
CODE_FILL = "F2F4F4"
TABLE_SIZE = Pt(9)
TABLE_HEAD_FILL = "DCEEEE"
CALLOUT_FILL = "FBEFDC"
TEAL = RGBColor(0x0B, 0x6E, 0x74)
LINK_COLOR = TEAL

# ---------------------------------------------------------------- inline formátování
INLINE = re.compile(
    r"(?P<code>`+)(?P<code_txt>.+?)(?P=code)"                  # `kód`
    r"|\[(?P<link_txt>[^\]]+)\]\((?P<link_url>[^)\s]+)\)"       # [text](url)
    r"|(?P<url>https?://[^\s<>()|]+[^\s<>()|.,;:!?])"            # holá URL
    r"|\*\*(?P<bold>.+?)\*\*"                                   # **tučně**
    r"|(?<![\w*])\*(?P<ital>[^*\s][^*]*?)\*(?![\w*])"           # *kurzíva*
    r"|(?<![\w_])_(?P<ital2>[^_\s][^_]*?)_(?![\w_])"            # _kurzíva_
)
HARD_BREAK = " "   # interní značka zalomení řádku uvnitř odstavce


def unescape(s: str) -> str:
    return re.sub(r"\\([\\`*_{}\[\]()#+\-.!|<>~])", r"\1", s)


def add_hyperlink(par, url: str, text: str, bold=False, italic=False):
    r_id = par.part.relate_to(url, RT.HYPERLINK, is_external=True)
    h = OxmlElement("w:hyperlink")
    h.set(qn("r:id"), r_id)
    r = OxmlElement("w:r")
    rpr = OxmlElement("w:rPr")
    col = OxmlElement("w:color"); col.set(qn("w:val"), str(LINK_COLOR)); rpr.append(col)
    u = OxmlElement("w:u"); u.set(qn("w:val"), "single"); rpr.append(u)
    if bold: rpr.append(OxmlElement("w:b"))
    if italic: rpr.append(OxmlElement("w:i"))
    r.append(rpr)
    t = OxmlElement("w:t"); t.text = text; t.set(qn("xml:space"), "preserve"); r.append(t)
    h.append(r)
    par._p.append(h)


def plain_run(par, text, bold, italic):
    parts = text.split(HARD_BREAK)
    for k, part in enumerate(parts):
        r = par.add_run(unescape(part))
        r.bold, r.italic = bold or None, italic or None
        if k < len(parts) - 1:
            r.add_break(WD_BREAK.LINE)


def add_inline(par, text: str, bold=False, italic=False, code=False, code_size=CODE_INLINE_SIZE):
    """Přidá text s inline formátováním (rekurzivně pro tučné/kurzívu).
    code_size=None = kód bez vlastní velikosti a barvy (nadpisy)."""
    if code:
        run = par.add_run(text)
        run.font.name = CODE_FONT
        run._element.rPr.rFonts.set(qn("w:eastAsia"), CODE_FONT)
        run.bold, run.italic = bold or None, italic or None
        if code_size is not None:
            run.font.size = code_size
            run.font.color.rgb = CODE_COLOR
        return
    pos = 0
    for m in INLINE.finditer(text):
        if m.start() > pos:
            plain_run(par, text[pos:m.start()], bold, italic)
        if m.group("code"):
            add_inline(par, m.group("code_txt").strip() if m.group("code") == "``" else m.group("code_txt"),
                       bold, italic, code=True, code_size=code_size)
        elif m.group("link_txt") is not None:
            add_hyperlink(par, m.group("link_url"), unescape(m.group("link_txt").replace("`", "")), bold, italic)
        elif m.group("url"):
            add_hyperlink(par, m.group("url"), m.group("url"), bold, italic)
        elif m.group("bold") is not None:
            add_inline(par, m.group("bold"), True, italic, code_size=code_size)
        else:
            add_inline(par, m.group("ital") or m.group("ital2"), bold, True, code_size=code_size)
        pos = m.end()
    if pos < len(text):
        plain_run(par, text[pos:], bold, italic)


def set_runs_size(par, size):
    for r in par._p.iter(qn("w:r")):
        rpr = r.find(qn("w:rPr"))
        if rpr is None:
            rpr = OxmlElement("w:rPr"); r.insert(0, rpr)
        for tag in ("w:sz", "w:szCs"):
            el = rpr.find(qn(tag))
            if el is None:
                el = OxmlElement(tag); rpr.append(el)
            el.set(qn("w:val"), str(int(size.pt * 2)))


# ---------------------------------------------------------------- číslované seznamy
class Numbering:
    """Každý číslovaný seznam = vlastní kopie definice číslování (abstractNum) bez vazby na styl.
    Word jinak seznamy sdílející jednu stylovou definici někdy čísluje dohromady (1, 1, 2, 3…)."""

    def __init__(self, doc):
        style = doc.styles["List Number"]
        ppr = style.element.pPr
        num_pr = ppr.find(qn("w:numPr")) if ppr is not None else None
        self.base_num_id = num_pr.find(qn("w:numId")).get(qn("w:val")) if num_pr is not None else None
        self.numbering = doc.part.numbering_part.element if self.base_num_id else None
        self.ind = None
        if self.numbering is not None:
            base = self._num(self.base_num_id)
            self.base_abs = self._abs(base.find(qn("w:abstractNumId")).get(qn("w:val")))

    def _num(self, num_id):
        return next(n for n in self.numbering.findall(qn("w:num")) if n.get(qn("w:numId")) == num_id)

    def _abs(self, abs_id):
        return next(a for a in self.numbering.findall(qn("w:abstractNum")) if a.get(qn("w:abstractNumId")) == abs_id)

    def new_list(self) -> str | None:
        if self.numbering is None:
            return None
        new_abs_id = str(max(int(a.get(qn("w:abstractNumId"))) for a in self.numbering.findall(qn("w:abstractNum"))) + 1)
        absn = copy.deepcopy(self.base_abs)
        absn.set(qn("w:abstractNumId"), new_abs_id)
        for tag in ("w:nsid", "w:tmpl", "w:styleLink", "w:numStyleLink"):
            for el in absn.findall(qn(tag)):
                absn.remove(el)
        nsid = OxmlElement("w:nsid"); nsid.set(qn("w:val"), f"{zlib.crc32(new_abs_id.encode()) & 0xFFFFFFFF:08X}")
        absn.insert(0, nsid)
        for lvl in absn.findall(qn("w:lvl")):
            for ps in lvl.findall(qn("w:pStyle")):
                lvl.remove(ps)
            start = lvl.find(qn("w:start"))
            if start is not None:
                start.set(qn("w:val"), "1")
        first_num = self.numbering.find(qn("w:num"))
        first_num.addprevious(absn)
        new_id = str(max(int(n.get(qn("w:numId"))) for n in self.numbering.findall(qn("w:num"))) + 1)
        num = OxmlElement("w:num"); num.set(qn("w:numId"), new_id)
        a = OxmlElement("w:abstractNumId"); a.set(qn("w:val"), new_abs_id); num.append(a)
        self.numbering.append(num)
        return new_id

    @staticmethod
    def apply(par, num_id: str | None):
        if not num_id:
            return
        ppr = par._p.get_or_add_pPr()
        num_pr = OxmlElement("w:numPr")
        il = OxmlElement("w:ilvl"); il.set(qn("w:val"), "0"); num_pr.append(il)
        ni = OxmlElement("w:numId"); ni.set(qn("w:val"), num_id); num_pr.append(ni)
        ppr.append(num_pr)


# ---------------------------------------------------------------- bloky
def shade(par, fill=CODE_FILL):
    ppr = par._p.get_or_add_pPr()
    shd = OxmlElement("w:shd"); shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), fill)
    ppr.append(shd)


def add_code_block(doc, lines: list[str]):
    """Každý řádek kódu = vlastní odstavec s předsazením: zalomené pokračování dlouhého řádku je
    o 1 cm hlouběji než začátek toho řádku (i u odsazených řádků), takže nevypadá jako nový příkaz.
    Odsazení zůstává jako obyčejné mezery (ne pevné), aby šel kód z Wordu zkopírovat a spustit."""
    if not lines:
        lines = [""]
    char_w = CODE_BLOCK_SIZE.pt * 0.55          # šířka znaku Consolas v bodech
    for k, line in enumerate(lines):
        par = doc.add_paragraph(style="Normal")
        shade(par)
        pf = par.paragraph_format
        pf.space_before = Pt(4) if k == 0 else Pt(0)
        pf.space_after = Pt(8) if k == len(lines) - 1 else Pt(0)
        pf.line_spacing = 1.0
        text = line.rstrip("\n").replace("\t", "    ")
        lead = len(text) - len(text.lstrip(" "))
        hang = Cm(1.0) + Pt(lead * char_w)
        # osamocený „`“ na konci řádku nebo „#“ bez komentáře působí jako chyba → pevná mezera
        # (PowerShell bere NBSP jako mezeru; za # je to jen text komentáře)
        if text.endswith(" `"):
            text = text[:-2] + NBSP + "`"
        text = re.sub(r"(\s#) (?=\S)", lambda m: m.group(1) + NBSP, text, count=1)
        pf.left_indent, pf.first_line_indent = hang, -hang
        pf.keep_with_next = k < len(lines) - 1 and len(lines) <= 12
        run = par.add_run(text if text else " ")
        run.font.name, run.font.size = CODE_FONT, CODE_BLOCK_SIZE
        run._element.rPr.rFonts.set(qn("w:eastAsia"), CODE_FONT)


def split_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"): s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"): s = s[:-1]
    cells, cur, in_code, i = [], "", False, 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur += "|"; i += 2; continue
        if ch == "`": in_code = not in_code
        if ch == "|" and not in_code:
            cells.append(cur.strip()); cur = ""
        else:
            cur += ch
        i += 1
    cells.append(cur.strip())
    return cells


def visible_len(cell: str) -> int:
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cell)
    return len(re.sub(r"[`*_]", "", t))


CELL_PAD = Cm(0.45)                       # okraje buňky ve Wordu (2× 0,19 cm) + rezerva
CODE_CHAR = Pt(TABLE_SIZE.pt * 0.55)      # Consolas 9 pt
TEXT_CHAR = Cm(0.18)                      # Calibri 9 pt, s rezervou
CODE_UNBREAKABLE = 55
NBSP = " "


def longest_token(cell: str, bold: bool, whole_code: bool = True) -> int:
    """Šířka (EMU) nejdelšího nedělitelného úseku buňky: kód se měří jako neproporcionální písmo."""
    cell = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", cell)
    best = 0
    for k, part in enumerate(re.split(r"`+", cell)):
        is_code = k % 2 == 1
        # krátký kód (příkaz do ~55 znaků) se počítá jako celek: Word by jinak lámal u pomlček
        toks = ([part] if whole_code and len(part) <= CODE_UNBREAKABLE else part.split()) if is_code else re.sub(r"[*_]", "", part).split()
        for tok in toks:
            w = len(tok) * (CODE_CHAR if is_code else TEXT_CHAR) * (1.1 if bold else 1.0)
            best = max(best, w)
    return int(best)


def column_widths(rows, ncol, total, header=True):
    """Šířky podle obsahu: úměrně odmocnině délky textu, ale aspoň na nejdelší nedělitelný úsek
    (název souboru, proměnná, URL), aby Word nelámal uprostřed slova."""
    cells = lambda c: [(r[c] if c < len(r) else "", header and ri == 0) for ri, r in enumerate(rows)]
    lens = [max(visible_len(t) for t, _ in cells(c)) for c in range(ncol)]
    def col_min(c, whole):
        tok = max(longest_token(t, b, whole) for t, b in cells(c))
        return min(max(tok, 4 * TEXT_CHAR) + CELL_PAD, total * 0.6)
    hard = [col_min(c, False) for c in range(ncol)]   # nejdelší slovo
    mins = [col_min(c, True) for c in range(ncol)]    # celé krátké příkazy na jeden řádek
    if sum(mins) > total:
        # příkazy se nevejdou všechny → slova jistě, zbytek místa rozdělit podle toho, kolik kterému chybí
        if sum(hard) > total:
            if os.environ.get("MD2DOCX_DEBUG"):
                print("  tabulka se nevejde ani po slovech:", [round(m / 360000, 1) for m in hard], rows[0][:3])
            return [Emu(int(m * total / sum(hard))) for m in hard], total / sum(hard)
        extra = sum(mins) - sum(hard)
        room = total - sum(hard)
        return [Emu(int(hard[c] + room * (mins[c] - hard[c]) / extra)) for c in range(ncol)], 1.0
    weights = [max(l ** 0.5, 2.0) for l in lens]
    fixed: dict[int, float] = {}
    for _ in range(ncol + 1):             # sloupce pod minimem zafixovat, zbytek rozdělit podle vah
        free = [c for c in range(ncol) if c not in fixed]
        room = total - sum(fixed.values())
        wsum = sum(weights[c] for c in free)
        widths = {c: room * weights[c] / wsum for c in free}
        under = [c for c in free if widths[c] < mins[c]]
        if not under:
            break
        for c in under:
            fixed[c] = mins[c]
    widths.update(fixed)
    return [Emu(int(widths[c])) for c in range(ncol)], 1.0


def add_table(doc, rows: list[list[str]]):
    header = True
    if all(not c.strip() for c in rows[0]):      # „| | |“ = bez záhlaví
        rows, header = rows[1:], False
        if not rows:
            return
    ncol = max(len(r) for r in rows)
    t = doc.add_table(rows=len(rows), cols=ncol)
    try:
        t.style = doc.styles["Table Grid"]
    except KeyError:
        pass
    t.autofit = False
    widths, scale = column_widths(rows, ncol, content_width(doc), header)
    # široká tabulka: menší písmo (o 0,5 pt), aby se slova nelámala uprostřed
    size = TABLE_SIZE if scale >= 1 else Pt(max(7.0, int(TABLE_SIZE.pt * scale * 2) / 2))
    for ci, w in enumerate(widths):
        t.columns[ci].width = w
    for ri, row in enumerate(rows):
        # řádek se nedělí mezi stránky (jinak půl věty skončí pod opakovaným záhlavím)
        cs = OxmlElement("w:cantSplit"); cs.set(qn("w:val"), "true")
        t.rows[ri]._tr.get_or_add_trPr().append(cs)
        for ci in range(ncol):
            cell = t.cell(ri, ci)
            cell.width = widths[ci]
            par = cell.paragraphs[0]
            par.paragraph_format.space_after = Pt(0)
            for k, chunk in enumerate((row[ci] if ci < len(row) else "").split("<br>")):
                if k:
                    par.add_run().add_break(WD_BREAK.LINE)
                add_inline(par, chunk, bold=(header and ri == 0), code_size=TABLE_SIZE)
            set_runs_size(par, size)
            if header and ri == 0:
                par.paragraph_format.keep_with_next = True   # záhlaví nezůstane samo na konci stránky
    if header:
        trpr = t.rows[0]._tr.get_or_add_trPr()
        h = OxmlElement("w:tblHeader"); h.set(qn("w:val"), "true"); trpr.append(h)
        for ci in range(ncol):
            tcpr = t.cell(0, ci)._tc.get_or_add_tcPr()
            shd = OxmlElement("w:shd"); shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto")
            shd.set(qn("w:fill"), TABLE_HEAD_FILL); tcpr.append(shd)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


def add_callout(doc, text: str):
    """Citace `>` = zvýrazněný rámeček (tabulka 1×1 s podbarvením), jako v původních dokumentech."""
    t = doc.add_table(rows=1, cols=1)
    try:
        t.style = doc.styles["Table Grid"]
    except KeyError:
        pass
    cell = t.cell(0, 0)
    cell.width = content_width(doc)
    tcpr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd"); shd.set(qn("w:val"), "clear"); shd.set(qn("w:color"), "auto"); shd.set(qn("w:fill"), CALLOUT_FILL)
    tcpr.append(shd)
    par = cell.paragraphs[0]
    pf = par.paragraph_format
    pf.space_before, pf.space_after = Pt(4), Pt(4)
    add_inline(par, text)
    doc.add_paragraph().paragraph_format.space_after = Pt(2)


def add_image(doc, path: Path, caption: str = ""):
    p = doc.add_paragraph(style="Normal")
    p.add_run().add_picture(str(path), width=content_width(doc))
    if caption:
        c = doc.add_paragraph(style="Caption") if "Caption" in [s.name for s in doc.styles] else doc.add_paragraph()
        add_inline(c, caption)


def content_width(doc):
    s = doc.sections[-1]
    return s.page_width - s.left_margin - s.right_margin


RE_HEAD = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
RE_UL = re.compile(r"^(\s*)[-*+]\s+(.*)$")
RE_OL = re.compile(r"^(\s*)(\d+)[.)]\s+(?!\d+\.\s)(.*)$")   # „30. 11. 2026“ NENÍ seznam
RE_IMG = re.compile(r"^!\[(?P<alt>[^\]]*)\]\((?P<src>[^)\s]+)\)\s*$")
RE_HR = re.compile(r"^\s*(-{3,}|\*{3,}|_{3,})\s*$")
RE_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
RE_TASK = re.compile(r"^\[([ xX])\]\s+")
NEW_PARA_PREFIXES = ("📖",)                                  # takový řádek vždy začíná nový odstavec


def convert(md_path: Path, out_path: Path, template: Path):
    doc = Document(str(template))
    body = doc.element.body
    for el in list(body):
        if el.tag != qn("w:sectPr"):
            body.remove(el)
    numbering = Numbering(doc)

    lines = md_path.read_text(encoding="utf-8").replace("\r\n", "\n").split("\n")
    i, n = 0, len(lines)
    title_done = False
    had_kicker = False
    lead_pending = False
    mermaid_count = 0
    para_buf: list[str] = []
    list_num_id = None          # aktuální číslovaný seznam
    last_block = None           # "ol" | "ul" | jiné – kvůli restartu číslování

    def flush_para():
        nonlocal para_buf, last_block, had_kicker, lead_pending
        if not para_buf:
            return
        text = ""
        for k, src in enumerate(para_buf):
            hard = src.endswith("  ") or src.rstrip().endswith("\\")
            piece = src.strip()
            if piece.endswith("\\") and not piece.endswith("\\\\"):
                piece = piece[:-1].rstrip()
            text += piece
            if k < len(para_buf) - 1:
                text += HARD_BREAK if hard else " "
        p = doc.add_paragraph(style="Normal")
        if not title_done:                       # štítek nad nadpisem
            add_inline(p, text)
            for r in p.runs:
                r.bold, r.font.size, r.font.color.rgb, r.font.all_caps = True, Pt(9), TEAL, True
            had_kicker = True
        else:
            add_inline(p, text)
            if lead_pending:                     # perex pod nadpisem
                set_runs_size(p, Pt(12))
                lead_pending = False
        para_buf = []
        last_block = "p"

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # blok kódu
        if stripped.startswith("```") or stripped.startswith("~~~"):
            flush_para()
            fence, lang = stripped[:3], stripped[3:].strip().lower()
            code = []
            i += 1
            while i < n and not lines[i].strip().startswith(fence):
                code.append(lines[i]); i += 1
            i += 1
            if lang == "mermaid":
                mermaid_count += 1
                png = md_path.parent / f"{md_path.stem}_diagram{mermaid_count}.png"
                if png.exists():
                    add_image(doc, png)
                    last_block = "img"; continue
                print(f"  ! {md_path.name}: chybí {png.name}, mermaid blok vložen jako kód", file=sys.stderr)
            add_code_block(doc, code)
            last_block = "code"
            continue

        if not stripped:
            flush_para(); i += 1; continue

        m = RE_HEAD.match(line)
        if m:
            flush_para()
            level, text = len(m.group(1)), m.group(2)
            if level == 1 and not title_done:
                style = "Title"; title_done = True; lead_pending = had_kicker
            else:
                style = {1: "Heading 1", 2: "Heading 1", 3: "Heading 2", 4: "Heading 3"}.get(level, "Heading 4")
                lead_pending = False
            p = doc.add_paragraph(style=style)
            add_inline(p, text, code_size=None)
            last_block = "h"; i += 1; continue

        if RE_HR.match(line) and not para_buf:
            i += 1; last_block = "hr"; continue

        m = RE_IMG.match(stripped)
        if m:
            flush_para()
            add_image(doc, (md_path.parent / m.group("src")).resolve(), m.group("alt"))
            last_block = "img"; i += 1; continue

        # tabulka: řádek s | a pod ním oddělovač
        if stripped.startswith("|") and i + 1 < n and RE_TABLE_SEP.match(lines[i + 1]):
            flush_para()
            rows = [split_row(line)]
            i += 2
            while i < n and lines[i].strip().startswith("|"):
                rows.append(split_row(lines[i])); i += 1
            add_table(doc, rows)
            last_block = "table"; continue

        # citace → zvýrazněný rámeček
        if stripped.startswith(">"):
            flush_para()
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(lines[i].strip()[1:].strip()); i += 1
            add_callout(doc, " ".join(b for b in buf if b))
            last_block = "quote"; continue

        # seznamy
        mu, mo = RE_UL.match(line), RE_OL.match(line)
        if mu or mo:
            flush_para()
            lead_pending = False
            indent = len((mu or mo).group(1).replace("\t", "    "))
            text = mu.group(2) if mu else mo.group(3)
            # pokračovací řádky položky (odsazené, ne nová položka)
            j = i + 1
            while j < n and lines[j].strip() and lines[j].startswith((" ", "\t")) \
                    and not RE_UL.match(lines[j]) and not RE_OL.match(lines[j]) \
                    and not lines[j].strip().startswith(("```", "|", ">")):
                text += " " + lines[j].strip(); j += 1
            text = RE_TASK.sub(lambda t: "☐ " if t.group(1) == " " else "☑ ", text)
            if mu:
                style = "List Bullet 2" if indent >= 2 else "List Bullet"
                p = doc.add_paragraph(style=style)
                if indent < 2:
                    last_block = "ul"
            else:
                if indent >= 2:
                    p = doc.add_paragraph(style="List Number 2")
                else:
                    if last_block != "ol" or list_num_id is None:
                        list_num_id = numbering.new_list()
                    p = doc.add_paragraph(style="List Number")
                    Numbering.apply(p, list_num_id)
                    last_block = "ol"
            add_inline(p, text)
            i = j; continue

        # běžný odstavec (měkké zalomení řádků se spojí; 📖 řádek = nový odstavec)
        if para_buf and stripped.startswith(NEW_PARA_PREFIXES):
            flush_para()
        para_buf.append(line)
        i += 1
    flush_para()

    first = next((l for l in lines if l.startswith("# ")), md_path.stem)
    doc.core_properties.title = re.sub(r"^#\s+", "", first).strip()
    doc.save(str(out_path))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("md", nargs="+", type=Path)
    ap.add_argument("--template", type=Path, help="docx se styly (výchozí: existující .docx stejného jména)")
    ap.add_argument("--out-dir", type=Path, help="kam uložit (výchozí: vedle .md)")
    a = ap.parse_args(argv)
    for md in a.md:
        out = (a.out_dir or md.parent) / (md.stem + ".docx")
        tpl = a.template or out
        if not tpl.exists():
            sys.exit(f"Chybí šablona {tpl} – zadejte --template")
        # šablonu načíst do paměti dřív, než se výstup (stejný soubor) přepíše
        tmp = Path(str(out) + ".tpl")
        tmp.write_bytes(tpl.read_bytes())
        try:
            convert(md, out, tmp)
        finally:
            tmp.unlink(missing_ok=True)
        print(f"OK  {md.name} -> {out.name}")


if __name__ == "__main__":
    main()
