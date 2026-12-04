"""
Evaluace podle testovacích scénářů (XLSX / CSV) s hodnocením jazykovým modelem (LLM-as-judge).

Sada = tabulka otázek. Sloupce se poznají podle názvu (stačí formát „ŘD testovací scénáře“):
    #  |  Testovací otázka  |  Předpis  |  Co má odpověď stručně obsahovat   (+ volitelně Typ, Fakta, Navazuje na)

Co se u každé otázky měří:
    vyhledávání (bez modelu)   hlavní předpis mezi nalezenými úryvky + pořadí, všechny předpisy nalezeny
    předpis v odpovědi         odpověď jmenuje / cituje správný předpis (u otázek „najdi dokument“)
    pokrytí osnovy             osnova se rozloží na body; hodnoticí model u každého řekne ano / částečně / ne
    bod v úryvcích             ve stejném volání: měl chatbot k bodu podklad? (odliší chybu vyhledávání od modelu)
    podloženost 1–5            nic mimo úryvky
    výrok / odmítnutí          u otázek „má být ne“ a „v dokumentech není“
    čas, tokeny                měření

Výsledek otázky (správně / částečně / špatně) se počítá ze složek – je dohledatelné proč – a k němu diagnóza,
kde je chyba (chybí dokument v indexu → vyhledávání → podklady v úryvcích → model → podloženost).

Úložiště (Blob Storage, kontejner RAG_EVAL_CONTAINER):
    sady/<id>.xlsx             nahraný soubor (originál)
    sady/<id>.json             rozpoznané otázky + rozložená osnova (lze upravit na stránce /evaluace)
    behy/<id>/beh.json         zadání, stav, průběh, souhrn
    behy/<id>/vysledky.json    výsledky po otázkách (ukládá se průběžně → běh jde po přerušení dokončit)
    behy/<id>/vysledky.xlsx    export

📖 Evaluace RAG: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-llm-evaluation-phase
📖 LLM-as-judge (vestavěné evaluátory): https://learn.microsoft.com/azure/ai-foundry/concepts/evaluation-evaluators/rag-evaluators
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import threading
import time
import unicodedata
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import azure_clients as az
from . import config as cfg
from . import prompty

log = logging.getLogger("rag")

# =============================================================================
# Čtení sady
# =============================================================================

HEADERS = {
    "id": ["#", "id", "c", "cislo", "c."],
    "question": ["testovaci otazka", "otazka", "question", "dotaz"],
    "source": ["predpis", "zdroj", "dokument", "source", "ocekavany predpis", "ocekavany dokument"],
    "rubric": ["co ma odpoved strucne obsahovat", "co ma odpoved obsahovat", "osnova", "ocekavana odpoved", "expected",
               "ocekavana odpoved / osnova"],
    "type": ["typ", "type", "typ otazky", "typ (volitelne)"],
    "facts": ["fakta", "klicova fakta"],
    "follow_up": ["navazuje na", "navazuje na (volitelne)"],
    "note": ["poznamka", "note"],
}
TYPES = {"dokument": "dohledání předpisu", "obsah": "obsah předpisu", "porovnani": "porovnání předpisů",
         "ano_ne": "otázka ano / ne", "nevi": "odpověď v dokumentech není"}
# Kód předpisu, např. LP-SM-013K/2010, LP-PP-008B/2024 (v názvu souboru i jako LP-SM-013K_2010)
DOC_CODE = re.compile(r"\b[A-Z]{2,4}-[A-Z]{2,4}-\d{2,4}[A-Z]{0,3}[/_ ]\d{4}\b")
SECONDARY = re.compile(r"^\s*(doplňkově|doplnkove|podrobně|podrobne|související|souvisejici|případně|pripadne)\b", re.I)


def _plain(s) -> str:
    s = unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s.replace("_", " ")).strip().lower()


def code_key(s: str) -> str:
    """Kód předpisu / název souboru bez oddělovačů: LP-SM-013K/2010 → LPSM013K2010."""
    return re.sub(r"[^A-Z0-9]", "", str(s).upper())


def parse_sources(text: str) -> list[dict]:
    """„Předpis“ → [{code, title, primary}]. Části za „doplňkově / podrobně …“ jsou vedlejší."""
    out: list[dict] = []
    for seg in re.split(r";|\n", text or ""):
        if not seg.strip():
            continue
        primary = not SECONDARY.match(seg)
        codes = DOC_CODE.findall(seg)
        if codes:
            for c in codes:
                title = seg.split(c)[0]
                title = re.sub(r"^\s*(a|and|,)\s+", "", SECONDARY.sub("", title)).strip(" ,;–-")
                title = re.split(r"\s+a\s+(?=[A-ZŘŠČŽÝÁÍÉÚŮ])", title)[-1].strip(" ,")
                out.append({"code": c.replace("_", "/"), "title": title, "primary": primary})
        else:
            out.append({"code": "", "title": SECONDARY.sub("", seg).strip(" ,"), "primary": primary})
    if out and not any(s["primary"] for s in out):
        out[0]["primary"] = True
    return out


def detect_type(question: str, rubric: str, sources: list[dict], explicit: str = "") -> str:
    e = _plain(explicit).replace(" ", "_")
    if e in TYPES:
        return e
    q, r = _plain(question), _plain(rubric)
    if re.search(r"ma byt\s*[\"„“']?\s*(ano|ne)\b", r):
        return "ano_ne"
    if re.search(r"(v dokumentech|v predpisech) (neni|nenajde)|ma odpovedet, ze (to )?(neni|nevi)|odmitnout", r):
        return "nevi"
    if "rozdil" in q or "lisi" in q:
        return "porovnani"
    if r.startswith("identifikovat") or re.match(r"(najdi|najdete|vyhledej)\b", q) or \
            re.search(r"(ktery|jaky) (dokument|predpis)|ve kterem (dokumentu|predpisu)|kde (je|zjistim|najdu)", q):
        return "dokument"
    return "obsah"


def expected_verdict(rubric: str) -> str | None:
    m = re.search(r"ma byt\s*[\"„“']?\s*(ano|ne)\b", _plain(rubric))
    return m.group(1) if m else None


def _rows_from_file(filename: str, data: bytes) -> list[list]:
    if filename.lower().endswith((".xlsx", ".xlsm")):
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        for ws in wb.worksheets:                         # první list, kde je sloupec s otázkou
            rows = [list(r) for r in ws.iter_rows(values_only=True)]
            if any(_header_map(r)[0].get("question") is not None for r in rows[:10]):
                return rows
        return [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    text = data.decode("utf-8-sig", errors="replace")
    dialect = csv.Sniffer().sniff(text[:2000], delimiters=";,\t") if text.strip() else csv.excel
    return [r for r in csv.reader(io.StringIO(text), dialect)]


def _header_map(row: list) -> tuple[dict, list]:
    cols, unknown = {}, []
    for i, v in enumerate(row or []):
        h = _plain(v).rstrip(":")
        for key, names in HEADERS.items():
            if h in names and key not in cols:
                cols[key] = i
                break
        else:
            if h:
                unknown.append(str(v))
    return cols, unknown


def parse_scenarios(filename: str, data: bytes) -> dict:
    """Načte sadu. Vrací {scenarios, errors, warnings, columns}. Chyby = sadu nejde použít."""
    errors, warnings = [], []
    try:
        rows = _rows_from_file(filename, data)
    except Exception as e:
        return {"scenarios": [], "errors": [f"Soubor nejde přečíst: {e}"], "warnings": [], "columns": {}}
    head_i = next((i for i, r in enumerate(rows[:10]) if _header_map(r)[0].get("question") is not None), None)
    if head_i is None:
        return {"scenarios": [], "errors": ["Nenašel jsem sloupec s otázkou (např. „Testovací otázka“ nebo „otazka“)."],
                "warnings": [], "columns": {}}
    cols, unknown = _header_map(rows[head_i])
    if "rubric" not in cols:
        warnings.append("Chybí sloupec s očekávaným obsahem odpovědi – hodnotí se jen vyhledávání a podloženost.")
    if "source" not in cols:
        warnings.append("Chybí sloupec „Předpis“ – nepůjde měřit, jestli se našel správný dokument.")
    if unknown:
        warnings.append("Neznámé sloupce (ignoruji): " + ", ".join(unknown[:8]))
    get = lambda r, k: (r[cols[k]] if k in cols and cols[k] < len(r) else None)  # noqa: E731
    out, seen = [], set()
    for n, r in enumerate(rows[head_i + 1:], start=head_i + 2):
        q = str(get(r, "question") or "").strip()
        if not q:
            continue
        qid = str(get(r, "id") or "").strip()
        qid = qid[:-2] if qid.endswith(".0") else qid
        qid = qid or str(len(out) + 1)
        if qid in seen:
            errors.append(f"Řádek {n}: duplicitní číslo otázky {qid}")
            continue
        seen.add(qid)
        rubric = str(get(r, "rubric") or "").strip()
        src_text = str(get(r, "source") or "").strip()
        sources = parse_sources(src_text)
        if src_text and not any(s["code"] for s in sources):
            warnings.append(f"Otázka {qid}: v předpisu není kód (LP-XX-000/0000) – dokument se bude hledat podle názvu.")
        typ = detect_type(q, rubric, sources, str(get(r, "type") or ""))
        out.append({"id": qid, "question": q, "source_text": src_text, "sources": sources, "rubric": rubric,
                    "type": typ, "verdict": expected_verdict(rubric) if typ == "ano_ne" else None,
                    "facts": [f.strip() for f in str(get(r, "facts") or "").split(";") if f.strip()],
                    "follow_up": str(get(r, "follow_up") or "").strip().removesuffix(".0") or None,
                    "note": str(get(r, "note") or "").strip(), "items": [], "items_source": None, "row": n})
    ids = {s["id"] for s in out}
    for s in out:
        if s["follow_up"] and s["follow_up"] not in ids:
            warnings.append(f"Otázka {s['id']}: navazuje na neexistující otázku {s['follow_up']}")
            s["follow_up"] = None
    if not out:
        errors.append("V souboru nejsou žádné otázky.")
    return {"scenarios": out, "errors": errors, "warnings": warnings,
            "columns": {k: str(rows[head_i][i]) for k, i in cols.items()}}


# =============================================================================
# Rozklad osnovy na body
# =============================================================================

DECOMPOSE_PROMPT = """Rozepiš osnovu očekávané odpovědi chatbota nad firemními předpisy na samostatné kontrolovatelné body.
Každý bod = jedna věc, kterou má odpověď obsahovat (údaj, podmínka, krok, role, výrok, odkaz na předpis).
Body piš stručně (do 12 slov), věcně, bez úvodních sloves typu „popsat“, „uvést“; zachovej názvy a čísla.
Pokyny k formě odpovědi (např. „odpověď má být ne“) převeď na bod („Odpověď je záporná (ne)“).
Vrať pouze JSON {"body": ["…", "…"]}, nejvýš 10 bodů."""


def _heuristic_items(rubric: str) -> list[str]:
    parts = re.split(r";|,|\.\s+|\s+a\s+(?=[a-zěščřžýáíéúů])", rubric)
    items = [re.sub(r"^\s*(identifikovat|popsat|uvést|uvest|vysvětlit|vysvetlit|vyjmenovat|určit|rozlišit|odlišit)\s+", "", p,
                    flags=re.I).strip(" .") for p in parts]
    return [i for i in items if len(i.split()) >= 2][:10] or ([rubric.strip()] if rubric.strip() else [])


def decompose(rubric: str) -> tuple[list[str], str]:
    """Osnova → body. Vrací (body, zdroj: "model" | "heuristika")."""
    if not rubric.strip():
        return [], "prázdná"
    try:
        raw = az.chat([{"role": "system", "content": prompty.get("eval_decompose")}, {"role": "user", "content": rubric}],
                      max_completion_tokens=2000, deployment=az.JUDGE_DEPLOYMENT or None)
        m = re.search(r"\{.*\}", raw, re.DOTALL)
        items = [str(x).strip() for x in json.loads(m.group(0)).get("body", [])] if m else []
        items = [i for i in items if i][:10]
        if items:
            return items, "model"
    except Exception as e:
        log.warning("Rozklad osnovy modelem selhal, použiji heuristiku: %s", e)
    return _heuristic_items(rubric), "heuristika"


def ensure_items(scenarios: list[dict], force: bool = False) -> int:
    """Doplní body osnovy, kde chybí. Vrací počet rozložených otázek."""
    n = 0
    for s in scenarios:
        if s.get("rubric") and (force or not s.get("items")):
            s["items"], s["items_source"] = decompose(s["rubric"])
            n += 1
    return n


# =============================================================================
# Hodnocení jedné otázky
# =============================================================================

JUDGE_PROMPT = """Posuď odpověď chatbota nad firemními předpisy podle bodů osnovy. Chatbot směl odpovídat jen z ÚRYVKŮ.
U každého bodu urči:
  "odpoved": "ano" = odpověď bod věcně obsahuje (stačí jinými slovy), "castecne" = jen zčásti nebo nepřesně, "ne" = chybí,
  "uryvky":  "ano" = informace k bodu je v ÚRYVCÍCH, "ne" = v úryvcích není.
Dále:
  "podlozenost": 1–5 – 5 = všechna tvrzení odpovědi mají oporu v úryvcích, 1 = odpověď si vymýšlí,
  "vyrok": "ano" / "ne" / "neuvedeno" – jak odpověď zní, pokud jde o otázku ano/ne,
  "odmitnuti": true, pokud odpověď říká, že informaci v dokumentech nenašla,
  "zduvodneni": nejvýš 3 věty, co chybí nebo je špatně.
Vrať pouze JSON {"body": [{"c": 1, "odpoved": "…", "uryvky": "…"}], "podlozenost": 5, "vyrok": "neuvedeno",
"odmitnuti": false, "zduvodneni": "…"}."""

POINTS = {"ano": 1.0, "castecne": 0.5, "částečně": 0.5, "ne": 0.0}


def judge(question: str, items: list[str], context: str, answer: str, verdict: str | None) -> dict:
    body = (f"OTÁZKA: {question}\n\nBODY OSNOVY:\n" + "\n".join(f"{i}. {t}" for i, t in enumerate(items, 1)) +
            (f"\n\nOČEKÁVANÝ VÝROK: {verdict}" if verdict else "") +
            f"\n\nÚRYVKY:\n{context[:cfg.EVAL_CONTEXT_CHARS]}\n\nODPOVĚĎ:\n{answer}")
    raw = az.chat([{"role": "system", "content": prompty.get("eval_judge")}, {"role": "user", "content": body}],
                  max_completion_tokens=3000, deployment=az.JUDGE_DEPLOYMENT or None)
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if not m:
        raise ValueError(f"Hodnoticí model nevrátil JSON: {raw[:200]!r}")
    return json.loads(m.group(0))


def _source_matches(source: str, exp: dict) -> bool:
    if exp.get("code"):
        return code_key(exp["code"]) in code_key(source)
    t = _plain(exp.get("title", ""))
    return bool(t) and t in _plain(source)


def _doc_in_answer(answer: str, cited_sources: list[str], expected: list[dict]) -> bool:
    a_codes = {code_key(c) for c in DOC_CODE.findall(answer)}
    for e in expected:
        if not e["primary"]:
            continue
        if e.get("code") and (code_key(e["code"]) in a_codes or any(_source_matches(s, e) for s in cited_sources)):
            return True
        if e.get("title") and _plain(e["title"]) and _plain(e["title"]) in _plain(answer):
            return True
    return False


def _cited(answer: str) -> set[int]:
    out = set()
    for m in re.finditer(r"\[(\d+(?:\s*[,;]\s*\d+)*)\]", answer):
        out |= {int(x) for x in re.split(r"\s*[,;]\s*", m.group(1))}
    return out


def score_answer(s: dict, res: dict, indexed: set[str], seconds: float, usage: dict, judged: dict | None) -> dict:
    """Složí výsledek otázky z měření a hodnocení modelem."""
    hits = res.get("debug", {}).get("hits") or []
    sources = [h.get("source", "") for h in hits] or [c["source"] for c in res.get("citations", [])]
    expected = s["sources"]
    prim = [e for e in expected if e["primary"]] or expected
    rank = next((i for i, src in enumerate(sources, 1) if any(_source_matches(src, e) for e in prim)), None)
    all_found = all(any(_source_matches(src, e) for src in sources) for e in expected) if expected else None
    in_index = [e for e in prim if any(_source_matches(n, e) for n in indexed)]
    cites = {c["n"]: c["source"] for c in res.get("citations", [])}
    cited_sources = [cites[n] for n in _cited(res.get("answer", "")) if n in cites]
    doc_named = _doc_in_answer(res.get("answer", ""), cited_sources, expected) if expected else None

    items = s.get("items") or []
    item_rows, coverage, ctx_cov, grounded, said, refused, reason = [], None, None, None, None, None, ""
    if judged is not None:
        marks = {int(b.get("c", 0)): b for b in judged.get("body", []) if isinstance(b, dict)}
        for i, t in enumerate(items, 1):
            b = marks.get(i, {})
            ans = _plain(b.get("odpoved", "ne")).replace("castecne", "castecne")
            item_rows.append({"bod": t, "odpoved": ans if ans in POINTS else "ne",
                              "uryvky": "ano" if _plain(b.get("uryvky")) == "ano" else "ne"})
        if item_rows:
            coverage = round(sum(POINTS[r["odpoved"]] for r in item_rows) / len(item_rows), 3)
            ctx_cov = round(sum(r["uryvky"] == "ano" for r in item_rows) / len(item_rows), 3)
        try:
            grounded = int(judged.get("podlozenost")) if judged.get("podlozenost") is not None else None
        except (TypeError, ValueError):
            grounded = None
        said = _plain(judged.get("vyrok")) or None
        refused = bool(judged.get("odmitnuti"))
        reason = str(judged.get("zduvodneni") or "")[:600]

    # --- výsledek ---
    found_ok = rank is not None or not expected
    if s["type"] == "nevi":
        verdict = "spravne" if refused else "spatne"
    elif judged is None:
        verdict = None                                    # bez hodnoticího modelu jen vyhledávání
    else:
        cov = coverage if coverage is not None else (1.0 if not items else 0.0)
        ok_g = grounded is None or grounded >= cfg.EVAL_MIN_GROUNDED
        ok_v = s["type"] != "ano_ne" or not s.get("verdict") or said == s["verdict"]
        ok_d = s["type"] != "dokument" or doc_named is not False
        if found_ok and cov >= cfg.EVAL_PASS_COVERAGE and ok_g and ok_v and ok_d:
            verdict = "spravne"
        elif cov >= cfg.EVAL_PARTIAL_COVERAGE or (s["type"] == "ano_ne" and ok_v) or (s["type"] == "dokument" and doc_named):
            verdict = "castecne"
        else:
            verdict = "spatne"

    # --- diagnóza: kde je chyba ---
    diag = ""
    if expected and prim and not in_index:
        diag = "Předpis není v indexu – nahrajte ho na stránce Dokumenty"
    elif expected and rank is None:
        diag = "Vyhledávání předpis nenašlo (dotaz, chunking, počet úryvků)"
    elif verdict in ("castecne", "spatne") and coverage is not None and ctx_cov is not None and ctx_cov < cfg.EVAL_PASS_COVERAGE \
            and coverage < cfg.EVAL_PASS_COVERAGE:
        diag = "Podklady k části bodů chybí v úryvcích (chunking, sousední úseky, počet úryvků)"
    elif verdict in ("castecne", "spatne") and coverage is not None and coverage < cfg.EVAL_PASS_COVERAGE:
        diag = "Podklady byly v úryvcích, odpověď je nevyužila (prompt, model)"
    elif grounded is not None and grounded < cfg.EVAL_MIN_GROUNDED:
        diag = "Odpověď obsahuje tvrzení bez opory v úryvcích"
    elif s["type"] == "dokument" and doc_named is False:
        diag = "Odpověď nejmenuje správný předpis"
    elif s["type"] == "ano_ne" and s.get("verdict") and said != s["verdict"]:
        diag = f"Nesprávný výrok (čekáno „{s['verdict']}“, odpověď „{said or 'neuvedeno'}“)"
    elif s["type"] == "nevi" and not refused:
        diag = "Odpověď si vymýšlí místo „v dokumentech to není“"

    return {
        "id": s["id"], "question": s["question"], "type": s["type"], "source_text": s["source_text"],
        "expected_codes": [e["code"] or e["title"] for e in expected], "verdict": verdict, "diagnosis": diag,
        "coverage": coverage, "context_coverage": ctx_cov, "grounded": grounded, "said": said, "refused": refused,
        "doc_rank": rank, "all_docs_found": all_found, "doc_named": doc_named, "doc_in_index": bool(in_index) if expected else None,
        "items": item_rows, "reason": reason, "answer": res.get("answer", ""), "mode": res.get("mode", ""),
        "citations": [{k: c.get(k) for k in ("n", "source", "page", "snippet", "text")} for c in res.get("citations", [])],
        "sources": sources, "seconds": round(seconds, 1),
        "tokens": {"answer": usage.get("answer", 0), "judge": usage.get("judge", 0)},
    }


# =============================================================================
# Úložiště sad a běhů
# =============================================================================

class BlobStore:
    """Sady a běhy v Blob Storage (kontejner RAG_EVAL_CONTAINER)."""

    def __init__(self, container: str | None = None):
        self.container = container or cfg.EVAL_CONTAINER
        self._ready = False

    def _init(self):
        if not self._ready:
            az.ensure_container(self.container)
            self._ready = True

    def put(self, path: str, data: bytes, content_type: str = "application/json"):
        self._init()
        az.upload_blob(path, data, content_type, container=self.container)

    def get(self, path: str) -> bytes | None:
        try:
            return az.download_blob(path, container=self.container)[0]
        except Exception as e:
            if getattr(e, "status", None) == 404 or isinstance(e, KeyError):
                return None
            raise

    def list(self, prefix: str) -> list[dict]:
        self._init()
        return az.list_blob_items(prefix=prefix, container=self.container)

    def delete(self, path: str):
        az.delete_blob(path, container=self.container)


class LocalStore:
    """Totéž do složky na disku (skript eval.scenarios bez Azure Storage, testy)."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def put(self, path, data, content_type=None):
        p = self.root / path
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def get(self, path):
        p = self.root / path
        return p.read_bytes() if p.exists() else None

    def list(self, prefix):
        base = self.root
        return [{"name": p.relative_to(base).as_posix(), "last_modified": None, "size": p.stat().st_size}
                for p in sorted(base.rglob("*")) if p.is_file() and p.relative_to(base).as_posix().startswith(prefix)]

    def delete(self, path):
        p = self.root / path
        if p.exists():
            p.unlink()


_store: BlobStore | None = None


def store():
    global _store
    if _store is None:
        _store = BlobStore()
    return _store


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _jdump(obj) -> bytes:
    return json.dumps(obj, ensure_ascii=False, indent=1, default=str).encode()


def _jload(data: bytes | None):
    return json.loads(data) if data else None


def set_id(filename: str) -> str:
    stem = _plain(Path(filename).stem)
    return re.sub(r"[^a-z0-9]+", "-", stem).strip("-")[:60] or "sada"


def save_set(filename: str, data: bytes, st=None) -> dict:
    """Načte a uloží sadu (originál + rozpoznané otázky). Při chybách nic neukládá."""
    st = st or store()
    parsed = parse_scenarios(filename, data)
    if parsed["errors"]:
        return {"ok": False, **parsed}
    sid = set_id(filename)
    ext = Path(filename).suffix.lower() or ".xlsx"
    meta = {"id": sid, "filename": filename, "original": f"sady/{sid}{ext}", "uploaded": _now(),
            "count": len(parsed["scenarios"]), "columns": parsed["columns"], "warnings": parsed["warnings"],
            "scenarios": parsed["scenarios"]}
    st.put(meta["original"], data, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
           if ext.startswith(".xls") else "text/csv")
    st.put(f"sady/{sid}.json", _jdump(meta))
    return {"ok": True, "set": {k: v for k, v in meta.items() if k != "scenarios"}, **parsed}


def load_set(sid: str, st=None) -> dict | None:
    return _jload((st or store()).get(f"sady/{sid}.json"))


def save_set_meta(meta: dict, st=None):
    (st or store()).put(f"sady/{meta['id']}.json", _jdump(meta))


def list_sets(st=None) -> list[dict]:
    """Sady: uložené (s .json) i XLSX nahrané rovnou do úložiště (ty se načtou při prvním otevření)."""
    st = st or store()
    items = st.list("sady/")
    names = {i["name"] for i in items}
    out = []
    for i in items:
        n = i["name"]
        if n.endswith(".json"):
            meta = _jload(st.get(n)) or {}
            out.append({k: meta.get(k) for k in ("id", "filename", "uploaded", "count", "warnings")} | {"parsed": True})
        elif n.lower().endswith((".xlsx", ".xlsm", ".csv")) and f"sady/{set_id(Path(n).name)}.json" not in names \
                and f"{Path(n).with_suffix('.json').as_posix()}" not in names:
            out.append({"id": set_id(Path(n).name), "filename": Path(n).name, "uploaded": i.get("last_modified"),
                        "count": None, "parsed": False, "blob": n})
    return sorted(out, key=lambda x: str(x.get("uploaded") or ""), reverse=True)


def open_set(sid: str, st=None) -> dict | None:
    """Sada podle id; XLSX vložený přímo do úložiště se při prvním otevření načte a uloží."""
    st = st or store()
    meta = load_set(sid, st)
    if meta:
        return meta
    for i in st.list("sady/"):
        if i["name"].lower().endswith((".xlsx", ".xlsm", ".csv")) and set_id(Path(i["name"]).name) == sid:
            data = st.get(i["name"])
            r = save_set(Path(i["name"]).name, data, st)
            if r["ok"]:
                return load_set(sid, st)
            raise ValueError("; ".join(r["errors"]))
    return None


def delete_set(sid: str, st=None) -> bool:
    st = st or store()
    meta = load_set(sid, st)
    if not meta:
        return False
    if meta.get("original"):                     # sada založená ze zpětné vazby originál nemá
        st.delete(meta["original"])
    st.delete(f"sady/{sid}.json")
    return True


FEEDBACK_SET = "zpetna-vazba"


def add_scenario(sid: str | None, question: str, source_text: str = "", rubric: str = "", note: str = "",
                 origin: dict | None = None, st=None) -> dict:
    """Přidá otázku do sady (bez sid → sada „Zpětná vazba“, založí se sama). Vrací {"set", "id"}.
    Stejný tvar jako řádek z XLSX (parse_scenarios); osnova se rozloží na body při běhu / tlačítkem."""
    st = st or store()
    question = " ".join((question or "").split())
    if not question:
        raise ValueError("Chybí otázka")
    sid = sid or FEEDBACK_SET
    meta = open_set(sid, st)
    if meta is None:
        if sid != FEEDBACK_SET:
            raise ValueError(f"Sada {sid} neexistuje")
        meta = {"id": sid, "filename": "Zpětná vazba (👎 z chatu)", "original": "", "uploaded": _now(),
                "count": 0, "columns": {}, "warnings": [], "scenarios": []}
    scen = meta.setdefault("scenarios", [])
    if any(s["question"].strip().lower() == question.lower() for s in scen):
        raise ValueError("Stejná otázka už v sadě je")
    nums = [int(s["id"]) for s in scen if str(s.get("id", "")).isdigit()]
    qid = str(max(nums, default=0) + 1)
    sources = parse_sources(source_text)
    typ = detect_type(question, rubric, sources)
    scen.append({"id": qid, "question": question, "source_text": source_text.strip(), "sources": sources,
                 "rubric": rubric.strip(), "type": typ, "verdict": expected_verdict(rubric) if typ == "ano_ne" else None,
                 "facts": [], "follow_up": None, "note": note.strip(), "items": [], "items_source": None, "row": None,
                 **({"origin": origin} if origin else {})})
    meta["count"] = len(scen)
    meta["updated"] = _now()
    save_set_meta(meta, st)
    return {"set": sid, "set_name": meta.get("filename") or sid, "id": qid}


def indexed_sources() -> set[str]:
    from . import rag
    try:
        return {d["name"] for d in rag.list_documents(with_meta=False)}
    except Exception:
        return set()


def missing_documents(scenarios: list[dict], indexed: set[str]) -> list[dict]:
    """Hlavní předpisy, které v indexu nejsou (otázky na ně nemůžou uspět)."""
    out: dict[str, dict] = {}
    for s in scenarios:
        for e in s["sources"]:
            if e["primary"] and not any(_source_matches(n, e) for n in indexed):
                key = e["code"] or e["title"]
                out.setdefault(key, {"code": e["code"], "title": e["title"], "questions": []})["questions"].append(s["id"])
    return list(out.values())


# =============================================================================
# Běh
# =============================================================================

SEARCH_PARAMS = ("mode", "top_k", "rewrite", "optimize", "vector_weight", "min_reranker_score", "expand_refs", "neighbors",
                 "llm_rerank_on", "answer_check", "explore", "depth", "doc_scan")


def create_run(sid: str, params: dict | None = None, label: str = "", judge_on: bool = True, limit: int | None = None,
               st=None) -> dict:
    st = st or store()
    meta = open_set(sid, st)
    if not meta:
        raise ValueError(f"Sada {sid} neexistuje")
    rid = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    params = {k: v for k, v in (params or {}).items() if k in SEARCH_PARAMS and v not in (None, "")}
    run = {"id": rid, "set": sid, "set_filename": meta["filename"], "label": label, "params": params, "judge": judge_on,
           "judge_model": (az.JUDGE_DEPLOYMENT or az.CHAT_DEPLOYMENT) if judge_on else None,
           "chat_model": az.CHAT_DEPLOYMENT, "index": az.SEARCH_INDEX, "limit": limit,
           "config": {k: v for k, v in cfg.as_dict().items() if k in ("chunk_strategy", "chunk_chars", "chunk_overlap",
                                                                       "enrich", "search_mode", "top_k", "query_rewrite", "query_optimize",
                                                                       "prompt_file")},
           "status": "čeká", "created": _now(), "progress": {"done": 0, "total": min(meta["count"], limit or meta["count"])}}
    st.put(f"behy/{rid}/beh.json", _jdump(run))
    return run


def load_run(rid: str, st=None) -> dict | None:
    run = _jload((st or store()).get(f"behy/{rid}/beh.json"))
    if run and run["status"] == "běží" and run.get("heartbeat"):
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(run["heartbeat"])).total_seconds()
        if age > 600:
            run["status"] = "přerušeno"                   # žádný průběh 10 minut → proces skončil (restart, škálování)
    return run


def load_rows(rid: str, st=None) -> list[dict]:
    return _jload((st or store()).get(f"behy/{rid}/vysledky.json")) or []


def list_runs(st=None) -> list[dict]:
    st = st or store()
    out = []
    for i in st.list("behy/"):
        if i["name"].endswith("/beh.json"):
            run = load_run(i["name"].split("/")[1], st)
            if run:
                out.append({k: run.get(k) for k in ("id", "set", "set_filename", "label", "status", "created", "finished",
                                                    "progress", "judge_model", "params")}
                           | {"summary": {k: (run.get("summary") or {}).get(k) for k in ("score", "correct", "partial", "wrong",
                                                                                          "coverage", "doc_hit_rate")}})
    return sorted(out, key=lambda r: r["created"], reverse=True)


def delete_run(rid: str, st=None):
    st = st or store()
    for name in ("beh.json", "vysledky.json", "vysledky.xlsx"):
        st.delete(f"behy/{rid}/{name}")


def execute_run(rid: str, st=None) -> dict:
    """Projde otázky sady, odpoví, ohodnotí, průběžně ukládá. Hotové otázky přeskočí (pokračování po přerušení)."""
    from . import rag
    st = st or store()
    run = load_run(rid, st)
    meta = open_set(run["set"], st)
    scenarios = meta["scenarios"][: run.get("limit") or None]
    run.update(status="běží", started=run.get("started") or _now(), heartbeat=_now(), error=None)
    st.put(f"behy/{rid}/beh.json", _jdump(run))
    try:
        if run["judge"] and ensure_items(scenarios):
            meta["scenarios"][: len(scenarios)] = scenarios
            save_set_meta(meta, st)
        indexed = indexed_sources()
        run["missing_documents"] = missing_documents(scenarios, indexed)
        rows = {r["id"]: r for r in load_rows(rid, st)}
        answers = {r["id"]: (r["question"], r["answer"], _cited_sources(r)) for r in rows.values()}
        params = dict(run["params"])
        for s in scenarios:
            if s["id"] in rows:
                continue
            history = []
            if s.get("follow_up") and s["follow_up"] in answers:
                q0, a0, src0 = answers[s["follow_up"]]
                history = [{"role": "user", "content": q0}, {"role": "assistant", "content": a0, "sources": src0}]
            t0 = time.time()
            usage = {}
            res = None
            try:
                with az.usage_meter() as u:
                    res = rag.answer(s["question"], history, debug=True, followups=0, **params)
                usage["answer"] = u["prompt"] + u["completion"]
                judged = None
                if run["judge"]:
                    context = (res.get("debug", {}).get("messages") or [{}])[-1].get("content", "")
                    with az.usage_meter() as u:
                        judged = judge(s["question"], s.get("items") or [], context, res.get("answer", ""), s.get("verdict"))
                    usage["judge"] = u["prompt"] + u["completion"]
                row = score_answer(s, res, indexed, time.time() - t0, usage, judged)
            except Exception as e:
                log.exception("evaluace %s / %s", rid, s["id"])
                row = {"id": s["id"], "question": s["question"], "type": s["type"], "source_text": s["source_text"],
                       "expected_codes": [e2["code"] or e2["title"] for e2 in s["sources"]], "verdict": "chyba",
                       "diagnosis": f"Chyba: {str(e)[:300]}", "items": [], "answer": "", "citations": [], "sources": [],
                       "seconds": round(time.time() - t0, 1), "tokens": usage}
            row["follow_up"] = s.get("follow_up")
            row["interpreted"] = res.get("query") if isinstance(res, dict) else None
            rows[s["id"]] = row
            answers[s["id"]] = (s["question"], row.get("answer", ""), _cited_sources(row))
            run["progress"] = {"done": len(rows), "total": len(scenarios)}
            run["heartbeat"] = _now()
            st.put(f"behy/{rid}/vysledky.json", _jdump(list(rows.values())))
            st.put(f"behy/{rid}/beh.json", _jdump(run))
        ordered = [rows[s["id"]] for s in scenarios if s["id"] in rows]
        run["summary"] = summarize(ordered, scenarios)
        run.update(status="hotovo", finished=_now())
        st.put(f"behy/{rid}/vysledky.xlsx", to_xlsx(run, ordered),
               "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        log.exception("evaluace %s", rid)
        run.update(status="chyba", error=str(e)[:500], finished=_now())
    st.put(f"behy/{rid}/beh.json", _jdump(run))
    log.info("EVAL %s %s %s", rid, run["status"], json.dumps(run.get("summary", {}).get("score")))
    return run


def _cited_sources(row: dict) -> list[str]:
    cites = {c["n"]: c["source"] for c in row.get("citations") or []}
    used = [cites[n] for n in sorted(_cited(row.get("answer") or "")) if n in cites]
    return list(dict.fromkeys(used or list(cites.values())))[:5]


def start_run(rid: str) -> str:
    """Spustí běh: Container Apps Job (RAG_EVAL_JOB_ID), jinak vlákno v aplikaci."""
    if cfg.EVAL_JOB_ID:
        return "job:" + (az.start_job(cfg.EVAL_JOB_ID) or "")
    threading.Thread(target=execute_run, args=(rid,), daemon=True, name=f"eval-{rid}").start()
    return "thread"


def process_queue(st=None) -> list[str]:
    """Pro job: zpracuje všechny běhy, které čekají nebo byly přerušené."""
    st = st or store()
    done = []
    for r in sorted(list_runs(st), key=lambda r: r["created"]):
        if r["status"] in ("čeká", "přerušeno"):
            execute_run(r["id"], st)
            done.append(r["id"])
    return done


# =============================================================================
# Souhrn a export
# =============================================================================

def _avg(xs):
    xs = [x for x in xs if x is not None]
    return round(sum(xs) / len(xs), 3) if xs else None


def summarize(rows: list[dict], scenarios: list[dict] | None = None) -> dict:
    scored = [r for r in rows if r.get("verdict") in ("spravne", "castecne", "spatne")]
    c = sum(r["verdict"] == "spravne" for r in scored)
    p = sum(r["verdict"] == "castecne" for r in scored)
    w = sum(r["verdict"] == "spatne" for r in scored)
    with_docs = [r for r in rows if r.get("expected_codes")]

    def group(key):
        g: dict[str, dict] = {}
        for r in rows:
            keys = r.get(key) if isinstance(r.get(key), list) else [r.get(key)]
            for k in keys or ["–"]:
                d = g.setdefault(str(k), {"n": 0, "spravne": 0, "castecne": 0, "spatne": 0, "chyba": 0, "cov": []})
                d["n"] += 1
                if r.get("verdict") in d:
                    d[r["verdict"]] += 1
                d["cov"].append(r.get("coverage"))
        for d in g.values():
            n = d["spravne"] + d["castecne"] + d["spatne"]
            d["score"] = round((d["spravne"] + 0.5 * d["castecne"]) / n, 3) if n else None
            d["coverage"] = _avg(d.pop("cov"))
        return g

    for r in rows:
        r["_fu"] = "navazující otázky" if r.get("follow_up") else "samostatné otázky"
    diag: dict[str, int] = {}
    for r in rows:
        if r.get("diagnosis"):
            k = r["diagnosis"].split(" (")[0] if not r["diagnosis"].startswith("Chyba") else "Chyba při běhu"
            diag[k] = diag.get(k, 0) + 1
    tok_a = sum((r.get("tokens") or {}).get("answer", 0) for r in rows)
    tok_j = sum((r.get("tokens") or {}).get("judge", 0) for r in rows)
    return {
        "questions": len(rows), "scored": len(scored), "correct": c, "partial": p, "wrong": w,
        "errors": sum(r.get("verdict") == "chyba" for r in rows),
        "score": round((c + 0.5 * p) / len(scored), 3) if scored else None,
        "coverage": _avg([r.get("coverage") for r in rows]),
        "context_coverage": _avg([r.get("context_coverage") for r in rows]),
        "grounded": _avg([r.get("grounded") for r in rows]),
        "doc_hit_rate": round(sum(r.get("doc_rank") is not None for r in with_docs) / len(with_docs), 3) if with_docs else None,
        "doc_mrr": round(sum(1 / r["doc_rank"] for r in with_docs if r.get("doc_rank")) / len(with_docs), 3) if with_docs else None,
        "all_docs_rate": _avg([1.0 if r.get("all_docs_found") else 0.0 for r in with_docs if r.get("all_docs_found") is not None]),
        "doc_named_rate": _avg([1.0 if r.get("doc_named") else 0.0 for r in rows if r.get("type") == "dokument" and r.get("doc_named") is not None]),
        "seconds_avg": _avg([r.get("seconds") for r in rows]),
        "tokens_answer": tok_a, "tokens_judge": tok_j,
        "by_type": group("type"), "by_doc": group("expected_codes"), "diagnoses": diag,
        "by_followup": {k: v for k, v in group("_fu").items()} if any(r.get("follow_up") for r in rows) else {},
        "followup_detected": _avg([1.0 if (r.get("interpreted") or {}).get("follow_up") else 0.0
                                   for r in rows if r.get("follow_up")]),
    }


VERDICT_CZ = {"spravne": "správně", "castecne": "částečně", "spatne": "špatně", "chyba": "chyba", None: "–"}


def to_xlsx(run: dict, rows: list[dict]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    wb = Workbook()
    ws = wb.active
    ws.title = "Souhrn"
    s = run.get("summary") or summarize(rows)
    pct = lambda x: None if x is None else round(x * 100, 1)  # noqa: E731
    lines = [("Sada", run.get("set_filename")), ("Popis běhu", run.get("label")), ("Spuštěno", run.get("created")),
             ("Hodnoticí model", run.get("judge_model")), ("Chat model", run.get("chat_model")),
             ("Nastavení vyhledávání", json.dumps(run.get("params"), ensure_ascii=False)),
             ("Konfigurace", json.dumps(run.get("config"), ensure_ascii=False)), ("", ""),
             ("Skóre (správně = 1, částečně = 0,5) %", pct(s.get("score"))), ("Správně", s.get("correct")),
             ("Částečně", s.get("partial")), ("Špatně", s.get("wrong")), ("Chyby", s.get("errors")),
             ("Pokrytí osnovy %", pct(s.get("coverage"))), ("Body osnovy v úryvcích %", pct(s.get("context_coverage"))),
             ("Podloženost (1–5)", s.get("grounded")), ("Hlavní předpis nalezen %", pct(s.get("doc_hit_rate"))),
             ("MRR předpisu", s.get("doc_mrr")), ("Všechny předpisy nalezeny %", pct(s.get("all_docs_rate"))),
             ("Předpis jmenován v odpovědi (dohledání) %", pct(s.get("doc_named_rate"))),
             ("Průměrná doba odpovědi s", s.get("seconds_avg")), ("Tokeny – odpovědi", s.get("tokens_answer")),
             ("Tokeny – hodnocení", s.get("tokens_judge"))]
    for k, v in lines:
        ws.append([k, v])
    ws.append([])
    ws.append(["Typ otázky", "Počet", "Skóre %", "Pokrytí %"])
    for k, d in s.get("by_type", {}).items():
        ws.append([TYPES.get(k, k), d["n"], pct(d["score"]), pct(d["coverage"])])
    ws.column_dimensions["A"].width = 44
    ws.column_dimensions["B"].width = 60

    q = wb.create_sheet("Otázky")
    head = ["#", "Otázka", "Typ", "Předpis", "Výsledek", "Diagnóza", "Pokrytí %", "V úryvcích %", "Podloženost",
            "Předpis nalezen (pořadí)", "Všechny předpisy", "Předpis v odpovědi", "Odpověď", "Chybějící body",
            "Zdůvodnění hodnocení", "Nalezené zdroje", "Sekundy", "Tokeny"]
    q.append(head)
    fills = {"spravne": "E3F3E9", "castecne": "FFF3C4", "spatne": "FBE0DE", "chyba": "EEEEEE"}
    for r in rows:
        missing = [i["bod"] for i in r.get("items", []) if i["odpoved"] != "ano"]
        q.append([r["id"], r["question"], TYPES.get(r.get("type"), r.get("type")), r.get("source_text"),
                  VERDICT_CZ.get(r.get("verdict")), r.get("diagnosis"), pct(r.get("coverage")), pct(r.get("context_coverage")),
                  r.get("grounded"), r.get("doc_rank"), {True: "ano", False: "ne"}.get(r.get("all_docs_found"), ""),
                  {True: "ano", False: "ne"}.get(r.get("doc_named"), ""), r.get("answer"), "\n".join(missing),
                  r.get("reason"), "\n".join(dict.fromkeys(r.get("sources", []))), r.get("seconds"),
                  sum((r.get("tokens") or {}).values())])
        if r.get("verdict") in fills:
            q.cell(q.max_row, 5).fill = PatternFill("solid", fgColor=fills[r["verdict"]])
    for c in q[1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEFGHIJKLMNOPQR", [5, 50, 16, 40, 11, 40, 10, 10, 10, 10, 10, 10, 70, 45, 45, 40, 8, 8]):
        q.column_dimensions[col].width = w
    for row in q.iter_rows(min_row=2):
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    q.freeze_panes = "C2"

    b = wb.create_sheet("Body osnovy")
    b.append(["#", "Bod", "V odpovědi", "V úryvcích"])
    for r in rows:
        for i in r.get("items", []):
            b.append([r["id"], i["bod"], i["odpoved"], i["uryvky"]])
    b.column_dimensions["B"].width = 70
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def template_xlsx() -> bytes:
    """Šablona sady – stejné sloupce jako „ŘD testovací scénáře“ + volitelné."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Scénáře"
    ws.append(["#", "Testovací otázka", "Předpis", "Co má odpověď stručně obsahovat", "Typ", "Navazuje na", "Poznámka"])
    ws.append([1, "Najdi dokument, který upravuje vstup osob do neveřejných prostor letiště.",
               "Pravidla pro vstup, vjezd a pohyb v prostorech letiště, LP-SM-013K/2010",
               "Identifikovat předpis a uvést, že řeší vstup a pohyb osob, vjezd vozidel a identifikační průkazy.", "", "", ""])
    ws.append([2, "A jaké školení k průkazu potřebuji?", "LP-SM-013K/2010", "Uvést požadované školení a jeho platnost.",
               "", 1, "navazující otázka"])
    ws.append([3, "Může na libovolném stání parkovat jakýkoliv typ letadla?", "Řízení provozu letadel v areálu SEVER, LP-SM-015AX/2009",
               "Odpověď má být „ne“ a má vysvětlit závislost na rozměrech letadla.", "", "", ""])
    for c in ws[1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEFG", [5, 60, 50, 70, 14, 12, 20]):
        ws.column_dimensions[col].width = w
    h = wb.create_sheet("Nápověda")
    for line in [
        "Povinný sloupec: Testovací otázka. Doporučené: Předpis (s kódem LP-XX-000/0000), Co má odpověď stručně obsahovat.",
        "Předpis: víc předpisů oddělte středníkem; část začínající „doplňkově“ nebo „podrobně“ je vedlejší.",
        "Co má odpověď obsahovat: osnova – hodnoticí model ji rozloží na body a u každého posoudí, jestli je v odpovědi.",
        "Typ (nepovinné, jinak se pozná z textu): dokument | obsah | porovnani | ano_ne | nevi.",
        "  ano_ne: v osnově uveďte „Odpověď má být „ne““ / „ano“. nevi: odpověď v dokumentech není, chatbot ji má odmítnout.",
        "Navazuje na: číslo předchozí otázky – položí se jako navazující otázka v téže konverzaci.",
    ]:
        h.append([line])
    h.column_dimensions["A"].width = 140
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
