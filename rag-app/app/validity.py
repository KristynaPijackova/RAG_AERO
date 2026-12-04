"""
Platnost předpisů: který dokument v indexu je nahrazený novějším (a čím) a který ještě nenabyl účinnosti.

Počítá se z karet dokumentů (app/doc_meta.py) – bez volání modelu, jen z polí `code`, `replaces`, `valid_from`:

1. **„Nahrazuje / ruší“** – dokument B uvádí v kartě kód dokumentu A → A je nahrazený dokumentem B.
2. **Revize téhož předpisu** – předpis = typ + číslo + ROK (LP-SM-004/2019). Písmeno za číslem je revize
   (LP-SM-004A/2019 → LP-SM-004B/2019): platí nejnovější revize, ostatní jsou nahrazené. Stejné číslo s jiným
   rokem je jiný předpis (LP-SM-004/2008 ≠ LP-SM-004/2019; LP-SM-001/2025 ≠ LP-SM-001/2026). Velká aktualizace
   dostane nové číslo nebo rok a její vztah k předchozímu předpisu se určuje přes pole `replaces`.
3. **Budoucí účinnost** – `valid_from` je po dnešku → „zatím neúčinný“; starší revize do té doby platí dál.

Výsledek: {název souboru: {"state": "superseded" | "future", "by", "by_code", "by_title", "reason", "valid_from"}}
Dokumenty bez záznamu jsou platné (nebo o nich nic nevíme).

Použití (app/rag.py): hlavička úryvku pro model („⚠ NAHRAZENO předpisem …“), varování pod odpovědí,
stav v seznamu dokumentů a volitelně vyřazení nahrazených předpisů z vyhledávání (RAG_SUPERSEDED=hide).

    >>> from app import validity
    >>> validity.compute([{"name": "a.pdf", "code": "LP-SD-001D/2019"},
    ...                   {"name": "b.pdf", "code": "LP-SD-001E/2019"}])
    {'a.pdf': {'state': 'superseded', 'by': 'b.pdf', ...}}
"""
from __future__ import annotations

import re
from datetime import date

# Kód předpisu LP: řada (LP-SD-001), písmeno revize (D), rok (2019)
_LP = re.compile(r"^([A-Z]{2,4}-[A-Z]{2,4}-\d{2,4})([A-Z]{0,3})(?:/(\d{4}))?$")
_YEAR = re.compile(r"/\d{4}$")


def norm_code(code: str | None) -> str:
    """Jednotný zápis kódu: velká písmena, `_` → `/`, bez mezer kolem lomítka a pomlček."""
    c = (code or "").upper().replace("_", "/").strip()
    c = re.sub(r"\s*([/-])\s*", r"\1", c)
    return re.sub(r"\s+", " ", c)


def series(code: str | None) -> tuple[str, str, str] | None:
    """(řada, písmeno revize, rok) u kódů LP, jinak None."""
    m = _LP.match(norm_code(code))
    return (m.group(1), m.group(2) or "", m.group(3) or "") if m else None


def mentions(entry: str, code: str) -> bool:
    """Uvádí položka „nahrazuje“ (např. „LP-SD-001D/2019 ze dne 1. 4. 2019“) tento kód?
    Kód bez roku odpovídá i položce s rokem a naopak; různé roky jsou různé předpisy (S-28/2024 ≠ S-28/2025)."""
    e, c = norm_code(entry), norm_code(code)
    if len(c) < 3 or not e:
        return False
    if re.search(rf"(?<![A-Z0-9]){re.escape(c)}(?![A-Z0-9])", e):
        return True
    if _YEAR.search(c) and not _YEAR.search(e):            # „ruší LP-SD-001D“ vs. kód LP-SD-001D/2019
        base = _YEAR.sub("", c)
        return bool(re.search(rf"(?<![A-Z0-9]){re.escape(base)}(?![A-Z0-9/])", e))
    return False


def _in_effect(d: dict, today: str) -> bool:
    return not d.get("valid_from") or d["valid_from"][:10] <= today


def _order(d: dict) -> tuple:
    """Pořadí revizí téhož předpisu: písmeno revize, rok, účinnost od (prázdné = nejstarší)."""
    s = series(d.get("code")) or ("", "", "")
    return (len(s[1]), s[1], s[2], (d.get("valid_from") or "")[:10])


def compute(docs: list[dict], today: str | None = None) -> dict[str, dict]:
    """docs = položky seznamu dokumentů (name, code, title, valid_from, replaces) → stav platnosti podle názvu."""
    today = today or date.today().isoformat()
    out: dict[str, dict] = {}

    def mark(a: dict, b: dict, reason: str) -> None:
        if a["name"] not in out or out[a["name"]]["state"] == "future":
            out[a["name"]] = {"state": "superseded", "by": b["name"], "by_code": b.get("code") or "",
                              "by_title": b.get("title") or b["name"], "reason": reason,
                              "valid_from": (b.get("valid_from") or "")[:10]}

    # 1. Budoucí účinnost
    for d in docs:
        if not _in_effect(d, today):
            out[d["name"]] = {"state": "future", "by": "", "by_code": "", "by_title": "", "reason": "účinnost od",
                              "valid_from": d["valid_from"][:10]}

    # 2. Výslovné „nahrazuje / ruší“ – jen od předpisu, který už platí
    for b in docs:
        if not _in_effect(b, today):
            continue
        for entry in b.get("replaces") or []:
            for a in docs:
                if a is not b and a.get("code") and norm_code(a["code"]) != norm_code(b.get("code")) \
                        and mentions(entry, a["code"]):
                    mark(a, b, f"ruší ho {b.get('code') or b['name']}")

    # 3. Revize téhož předpisu (typ + číslo + ROK): platí nejnovější účinná. Stejné číslo s jiným rokem se nemíchá.
    groups: dict[str, list[dict]] = {}
    for d in docs:
        if not d.get("code"):
            continue
        s = series(d["code"])
        key = f"{s[0]}/{s[2]}" if s and s[2] else (s[0] if s else norm_code(d["code"]))
        groups.setdefault(key, []).append(d)
    for members in groups.values():
        current = [d for d in members if _in_effect(d, today)]
        if len(members) < 2 or not current:
            continue
        newest = max(current, key=_order)
        for d in members:
            if d is not newest and _in_effect(d, today) and _order(d) < _order(newest):
                mark(d, newest, f"novější verze {newest.get('code') or newest['name']}")
    return out


def label(status: dict | None) -> str:
    """Krátký text pro hlavičku úryvku (model) a pro uživatele."""
    if not status:
        return ""
    if status["state"] == "future":
        return f"zatím neúčinný – účinnost od {_cz(status['valid_from'])}"
    by = status["by_code"] or status["by_title"] or status["by"]
    since = f" (účinnost od {_cz(status['valid_from'])})" if status.get("valid_from") else ""
    return f"NAHRAZENO předpisem {by}{since}"


def _cz(iso: str) -> str:
    try:
        y, m, d = iso[:10].split("-")
        return f"{int(d)}. {int(m)}. {y}"
    except ValueError:
        return iso
