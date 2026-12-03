"""
Graf vazeb mezi předpisy: kdo na koho odkazuje, přílohy, formuláře – a co ovlivní změna předpisu.

Staví se z úseků, které už jsou v indexu (žádná nová extrakce, žádné volání modelu), a z karet dokumentů
(číslo předpisu, název, garant, „nahrazuje“). Výsledek se drží v paměti (RAG_GRAPH_TTL) a po změně
dokumentů se zahodí (rag.invalidate_validity).

Hrany
-----
ref         předpis A uvádí kód předpisu B („podle LP-SD-007“, „ruší směrnici S-12/2021“)
replaces    karta A říká, že A ruší / nahrazuje B
attachment  B je příloha A:  a) A má v seznamu příloh „Příloha č. 1 – <název>“ a B má tento název,
                             b) B na začátku uvádí „Příloha č. 1 k … <kód A>“,
                             c) název souboru B obsahuje kód A a slovo „příloha“,
                             d) admin vazbu nastavil ručně (stránka /vazby, `_rag-meta/vazby.json`)
form        předpis používá formulář („na formuláři PP-01“) – formulář je samostatný uzel

Kód se na dokument převádí přes app/validity.py: přesná shoda, jinak řada revizí (LP-SD-001C → platná
LP-SD-001E). Odkaz na starší revizi nebo nahrazený předpis je „zastaralý“ (`stale`), kód, který v indexu
není, vytvoří uzel „chybí v indexu“. Kódy zařízení a klíčů (OP-200, K-10) se ignorují: krátký kód se bere
jen jako známý dokument nebo za slovem „formulář“; obecný kód s rokem (S-12/2021) jen za slovem jako
„směrnice / předpis / ruší / podle“.

    >>> from app import graph
    >>> g = graph.get()                         # z indexu (cache)
    >>> graph.impact(g, "smernice__bezpecnost-hangar.pdf")["levels"]
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import unicodedata
from datetime import datetime, timezone

from pydantic import BaseModel, Field

from . import validity

log = logging.getLogger("rag")

TTL = int(os.getenv("RAG_GRAPH_TTL", "600"))
MANUAL_BLOB = "_rag-meta/vazby.json"
MAX_WHERE = 6                      # kolik míst výskytu si u hrany pamatovat
# Dotaz „jen v tomto dokumentu“ (rag.build_filter(source=…)) prohledá i přílohy dokumentu a jeho rodiče
WITH_ATTACHMENTS = os.getenv("RAG_SOURCE_ATTACHMENTS", "1").lower() not in ("0", "false", "no")
# Kolik úryvků z příloh (samostatných souborů) přidat k výsledkům, které na přílohu odkazují (0 = vypnuto)
ATTACH_EXTRA = int(os.getenv("RAG_EXPAND_ATTACHMENTS", "2"))
# Poznámka o vazbách (přílohy, rodič, odkazy na neplatné předpisy) v hlavičce úryvku pro model
GRAPH_CONTEXT = os.getenv("RAG_GRAPH_CONTEXT", "1").lower() not in ("0", "false", "no")

CODE_LP = re.compile(r"(?<![A-Z0-9-])[A-Z]{2,4}-[A-Z]{2,4}-\d{2,4}[A-Z]{0,3}(?:[/_]\d{4})?(?![A-Za-z0-9])")
CODE_YEAR = re.compile(r"(?<![A-Z0-9-])[A-ZÁČŘŠŽ]{1,4}[- ]\d{1,4}/\d{4}(?![0-9])")
CODE_SHORT = re.compile(r"(?<![A-Z0-9-])[A-Z]{2,4}-\d{1,4}[A-Z]?(?![A-Za-z0-9/-])")
FORM_BEFORE = re.compile(r"(?i)formulář\w*\s*(?:č\.\s*)?$")
REG_BEFORE = re.compile(r"(?i)\b(?:směrnic\w*|předpis\w*|řád\w*|nařízení|pokyn\w*|norm\w*|ruší|nahrazuje|zrušuje|viz|"
                        r"podle|dle|v souladu s)\b[^.\n]{0,40}$")
PLACE = re.compile(r"(?m)^[ \t]*(Článek\s+\d+[a-z]?|Čl\.\s*\d+[a-z]?|§\s*\d+[a-z]?|Kapitola\s+\d+|KAPITOLA\s+\d+|"
                   r"[IVX]{1,5}\.?[ \t]+[A-ZÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ][^\n]{2,50}|Příloha\s+(?:č\.\s*)?\w+|PŘÍLOHA\s+\w+)")
ATT_LIST = re.compile(r"(?im)^[ \t]*příloha\s*(?:č\.\s*)?(\d{1,2}|[A-Z])\b[ \t]*[-–:][ \t]*([^\n]{4,120})")
ATT_OF = re.compile(r"(?is)příloha\s*(?:č\.\s*)?(?:\d{1,2}|[A-Z])?\s*(?:k|ke)\s+(?:\w+\s+){0,4}?"
                    r"(" + CODE_LP.pattern + "|" + CODE_YEAR.pattern + ")")


def _plain(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", s).split())


def _norm(code: str) -> str:
    return validity.norm_code(code.replace(" ", "-") if re.match(r"^[A-ZÁČŘŠŽ]{1,4} \d", code) else code)


def _place(text: str, pos: int, context: str | None, page) -> str:
    """Článek / § / kapitola, pod kterou odkaz leží (poslední nadpis před ním v úseku), jinak z kontextu úseku."""
    last = None
    for m in PLACE.finditer(text, 0, pos):
        last = m.group(1)
    if last:
        return " ".join(last.split())[:60]
    if context and "›" in context:
        return context.split("›")[-1].strip()[:60]
    return f"str. {page}" if page else ""


def _snippet(text: str, start: int, end: int, width: int = 90) -> str:
    a, b = max(0, start - width), min(len(text), end + width)
    return ("…" if a else "") + " ".join(text[a:b].split()) + ("…" if b < len(text) else "")


# =============================================================================
# Stavba grafu (čistá funkce – testuje se bez Azure)
# =============================================================================

def build(chunks: list[dict], cards: list[dict], manual: dict[str, str] | None = None, today: str | None = None) -> dict:
    """chunks = úseky {source, page, chunk, content, context}; cards = karty {name, title, code, owner, valid_from,
    replaces}; manual = {příloha: rodič}. Vrací {"nodes", "edges", "built", "stats"}."""
    docs: dict[str, dict] = {}
    for c in cards:
        docs[c["name"]] = dict(c)
    for ch in chunks:
        docs.setdefault(ch["source"], {"name": ch["source"], "title": ch.get("title") or ch["source"], "code": ""})
    for name, d in docs.items():                       # karta bez kódu: kód z názvu souboru (LP-SD-001D_2019.pdf)
        if not d.get("code") and not re.search(r"(?i)p[rř][ií]loh", name) \
                and (m := CODE_LP.search(re.sub(r"\.[A-Za-z0-9]+$", "", name))):
            d["code"] = validity.norm_code(m.group(0))

    first: dict[str, list[str]] = {}                   # první dva úseky dokumentu (hlavička přílohy)
    for ch in sorted(chunks, key=lambda c: (c["source"], c.get("chunk") or 0)):
        if len(first.setdefault(ch["source"], [])) < 2:
            first[ch["source"]].append(ch.get("content") or "")
    att_head = {name: m for name, texts in first.items() if (m := ATT_OF.search("\n".join(texts)[:3000]))}

    # Příloha často nese v kartě kód svého předpisu („Příloha č. 1 k LP-AB-010“, soubor LP-AB-010_Priloha_1.pdf).
    # Takový dokument se kódem nesmí vydávat za předpis: nepatří do převodu kód → dokument ani do platnosti.
    def looks_attachment(name: str, d: dict) -> bool:
        return bool(re.search(r"(?i)p[rř][ií]loh", name) or _plain(d.get("title") or "").startswith("priloha")
                    or name in att_head)
    main_codes, main_series = set(), set()
    for name, d in docs.items():
        if d.get("code") and not looks_attachment(name, d):
            main_codes.add(validity.norm_code(d["code"]))
            main_series.add((validity.series(d["code"]) or ("",))[0])
    shadow = set()
    for name, d in docs.items():
        if not d.get("code") or not looks_attachment(name, d):
            continue
        n = validity.norm_code(d["code"])
        head = att_head.get(name)
        if n in main_codes or ((validity.series(n) or ("",))[0] or None) in main_series \
                or (head and _norm(head.group(1)) == n):
            shadow.add(name)
    status = validity.compute([d for name, d in docs.items() if d.get("code") and name not in shadow], today)

    by_code: dict[str, str] = {}
    by_series: dict[str, list[str]] = {}
    for name, d in docs.items():
        if not d.get("code") or name in shadow:
            continue
        n = validity.norm_code(d["code"])
        by_code[n] = name
        by_code.setdefault(re.sub(r"/\d{4}$", "", n), name)
        if (s := validity.series(n)):
            by_series.setdefault(s[0], []).append(name)

    def resolve(code: str) -> tuple[str | None, bool]:
        """Kód → (dokument, zastaralý odkaz). None = v indexu není."""
        n = _norm(code)
        hit = by_code.get(n) or (by_code.get(re.sub(r"/\d{4}$", "", n)) if not re.search(r"/\d{4}$", n) else None)
        if hit:
            st = status.get(hit, {})
            return hit, st.get("state") == "superseded"
        s = validity.series(n)
        if s and s[0] in by_series:
            members = by_series[s[0]]
            current = ([x for x in members if not status.get(x)]                      # platné
                       or [x for x in members if status.get(x, {}).get("state") != "superseded"] or members)
            rev = lambda c: (len(c), c)                                              # pořadí písmen revize: B < C < AA
            target = max(current, key=lambda x: rev((validity.series(docs[x]["code"]) or ("", ""))[1]))
            t_rev = (validity.series(docs[target]["code"]) or ("", ""))[1]
            if s[1] and rev(s[1]) > rev(t_rev):
                return None, False                     # cituje novější revizi, než je v indexu → „chybí v indexu“
            return target, bool(s[1]) and rev(s[1]) < rev(t_rev)
        return None, False

    edges: dict[tuple, dict] = {}

    def add_edge(src: str, dst: str, kind: str, *, code: str = "", stale: bool = False, where: dict | None = None,
                 label: str = "") -> None:
        if src == dst:
            return
        e = edges.setdefault((src, dst, kind), {"from": src, "to": dst, "kind": kind, "codes": [], "stale": False,
                                                 "where": [], "count": 0, "label": label})
        e["count"] += 1
        e["stale"] = e["stale"] or stale
        if code and code not in e["codes"]:
            e["codes"].append(code)
        if where and len(e["where"]) < MAX_WHERE and where not in e["where"]:
            e["where"].append(where)
        if label and not e["label"]:
            e["label"] = label

    missing: dict[str, dict] = {}
    forms: dict[str, dict] = {}
    att_mentions: dict[str, list[dict]] = {}
    own_replaces = {name: {_norm(r) for r in d.get("replaces") or []} for name, d in docs.items()}

    for ch in chunks:
        src, text = ch["source"], ch.get("content") or ""
        own = docs.get(src, {})
        own_series = (validity.series(own.get("code")) or ("",))[0]
        seen_spans: list[tuple[int, int]] = []
        found: list[tuple[int, int, str, str]] = []           # (start, end, kód, druh)
        for m in CODE_LP.finditer(text):
            found.append((m.start(), m.end(), m.group(0), "lp"))
            seen_spans.append((m.start(), m.end()))
        for m in CODE_YEAR.finditer(text):
            if not any(a <= m.start() < b for a, b in seen_spans):
                found.append((m.start(), m.end(), m.group(0), "year"))
                seen_spans.append((m.start(), m.end()))
        for m in CODE_SHORT.finditer(text):
            if not any(a <= m.start() < b for a, b in seen_spans):
                found.append((m.start(), m.end(), m.group(0), "short"))
        for start, end, code, kind in found:
            before = text[max(0, start - 60):start]
            n = _norm(code)
            if own.get("code") and (n == validity.norm_code(own["code"]) or
                                    (own_series and (validity.series(n) or ("",))[0] == own_series and n in own_replaces[src])):
                continue                                       # vlastní kód / „nahrazuje“ v hlavičce = hrana replaces
            target, stale = resolve(code)
            where = {"page": ch.get("page"), "place": _place(text, start, ch.get("context"), ch.get("page")),
                     "snippet": _snippet(text, start, end)}
            if kind == "short" and FORM_BEFORE.search(before) and not target:
                fid = "form:" + n
                forms.setdefault(fid, {"id": fid, "kind": "form", "label": code, "code": code})
                add_edge(src, fid, "form", code=code, where=where)
                continue
            if target:
                if kind == "short" and not FORM_BEFORE.search(before) and not REG_BEFORE.search(before) \
                        and len(n) < 6:
                    continue                                   # krátký kód bez kontextu – spíš zařízení
                add_edge(src, target, "ref", code=code, stale=stale, where=where)
            elif kind == "lp" or (kind == "year" and REG_BEFORE.search(before)):
                if n in own_replaces[src]:
                    continue                                   # nahrazený předpis, který už v indexu není
                mid = "missing:" + n
                missing.setdefault(mid, {"id": mid, "kind": "missing", "label": code, "code": code})
                add_edge(src, mid, "ref", code=code, where=where)

        # Přílohy uvedené v textu („Příloha č. 1 – Politika Letiště Praha, a. s.“)
        for m in ATT_LIST.finditer(text):
            name = m.group(2).strip(" .")
            lst = att_mentions.setdefault(src, [])
            same = next((x for x in lst if x["n"] == m.group(1) and _plain(x["name"])[:20] == _plain(name)[:20]), None)
            if same:                                     # seznam příloh + nadpis přílohy dál v dokumentu = příloha v PDF
                same["pages"].append(ch.get("page"))
            else:
                lst.append({"n": m.group(1), "name": name, "page": ch.get("page"), "pages": [ch.get("page")]})

    # „nahrazuje“ z karet
    for name, d in docs.items():
        for r in d.get("replaces") or []:
            target, _ = resolve(r)
            if target and target != name:
                add_edge(name, target, "replaces", code=r)

    # Přílohy jako samostatné dokumenty
    titles = {name: _plain(d.get("title") or "") for name, d in docs.items()}
    stems = {name: _plain(re.sub(r"\.[a-z0-9]+$", "", name, flags=re.I)) for name in docs}

    def match_title(label: str, parent: str) -> str | None:
        p = _plain(label)
        if len(p) < 6:
            return None
        for name in docs:
            if name == parent:
                continue
            t, s = titles[name], stems[name]
            if p and (p == t or (len(t) >= 8 and (t in p or p in t)) or (len(s) >= 8 and (s in p or p in s))):
                return name
        return None

    attachment_of: dict[str, tuple[str, str]] = {}           # příloha → (rodič, jak)
    for parent, items in att_mentions.items():
        for it in items:
            child = match_title(it["name"], parent)
            it["doc"] = child
            pages = [x for x in it.pop("pages") if x is not None]
            it["internal"] = not child and len(pages) >= 2
            if it["internal"]:
                it["page"] = max(pages)                  # kde příloha začíná
            if child and child not in attachment_of:
                attachment_of[child] = (parent, f"seznam příloh: Příloha {it['n']}")
    for child, m in att_head.items():
        if child in attachment_of:
            continue
        if (parent := resolve(m.group(1))[0]) and parent != child:
            attachment_of[child] = (parent, f"text přílohy: „{' '.join(m.group(0).split())[:80]}“")
    for child in docs:
        if child in attachment_of or not re.search(r"(?i)p[rř][ií]loh", child):
            continue
        for m in CODE_LP.finditer(child.replace("_", "/")):
            parent = resolve(m.group(0))[0]
            if parent and parent != child:
                attachment_of[child] = (parent, "název souboru")
                break
    for child, parent in (manual or {}).items():
        if child in docs:
            if parent in docs and parent != child:
                attachment_of[child] = (parent, "nastaveno ručně")
            elif not parent:
                attachment_of.pop(child, None)                 # ručně zrušená automatická vazba
    for child, (parent, how) in attachment_of.items():
        add_edge(parent, child, "attachment", label=how)
        edges.pop((child, parent, "ref"), None)        # příloha uvádí kód rodiče – to už říká hrana attachment

    nodes = []
    for name, d in docs.items():
        st = status.get(name)
        nodes.append({"id": name, "kind": "doc", "label": d.get("code") or d.get("title") or name,
                      "title": d.get("title") or name, "code": d.get("code") or "", "owner": d.get("owner") or "",
                      "valid_from": d.get("valid_from") or "",
                      "validity": {**st, "label": validity.label(st)} if st else None,
                      "attachment_of": attachment_of.get(name, (None,))[0],
                      "attachments_listed": att_mentions.get(name, [])})
    nodes += list(missing.values()) + list(forms.values())
    out_edges = list(edges.values())
    stats = {"documents": len(docs), "edges": len(out_edges),
             "refs": sum(1 for e in out_edges if e["kind"] == "ref"),
             "attachments": sum(1 for e in out_edges if e["kind"] == "attachment"),
             "stale": sum(1 for e in out_edges if e["stale"]), "missing": len(missing), "forms": len(forms)}
    return {"nodes": nodes, "edges": out_edges, "stats": stats,
            "built": datetime.now(timezone.utc).isoformat(timespec="seconds")}


# =============================================================================
# Dotazy nad grafem
# =============================================================================

def impact(g: dict, doc: str, depth: int = 2) -> dict:
    """Co ovlivní změna dokumentu `doc`: kdo na něj odkazuje (do hloubky `depth`), jeho přílohy a rodič,
    a na co odkazuje on sám. Úrovně: [{doc, title, code, owner, level, via, kind, where, stale}]."""
    nodes = {n["id"]: n for n in g["nodes"]}
    if doc not in nodes:
        raise KeyError(doc)
    incoming: dict[str, list[dict]] = {}
    for e in g["edges"]:
        if e["kind"] in ("ref", "form"):
            incoming.setdefault(e["to"], []).append(e)
    group = {doc}                                    # dokument a jeho přílohy se mění spolu
    group |= {e["to"] for e in g["edges"] if e["kind"] == "attachment" and e["from"] == doc}
    affected, frontier, seen = [], set(group), set(group)
    for level in range(1, max(1, depth) + 1):
        nxt = set()
        for target in frontier:
            for e in incoming.get(target, []):
                if e["from"] in seen:
                    continue
                n = nodes.get(e["from"], {})
                affected.append({"doc": e["from"], "title": n.get("title"), "code": n.get("code"), "owner": n.get("owner"),
                                 "level": level, "via": target, "via_label": nodes.get(target, {}).get("label"),
                                 "where": e["where"], "stale": e["stale"], "codes": e["codes"],
                                 "validity": n.get("validity")})
                nxt.add(e["from"])
        seen |= nxt
        frontier = nxt
        if not frontier:
            break
    me = nodes[doc]
    out = [e for e in g["edges"] if e["from"] == doc and e["kind"] in ("ref", "form", "replaces")]
    return {"doc": me, "affected": affected,
            "attachments": [nodes[e["to"]] | {"how": e["label"]} for e in g["edges"]
                            if e["kind"] == "attachment" and e["from"] == doc and e["to"] in nodes],
            "parent": nodes.get(me.get("attachment_of")) if me.get("attachment_of") else None,
            "references": [{**e, "target": nodes.get(e["to"], {})} for e in out],
            "replaced_by": [nodes[e["from"]] for e in g["edges"] if e["kind"] == "replaces" and e["to"] == doc
                            and e["from"] in nodes]}


def current_of(nodes: dict, node_id: str) -> str:
    """Platný dokument místo nahrazeného (řetězem „nahrazen čím“), jinak dokument sám."""
    seen = set()
    while node_id in nodes and node_id not in seen:
        seen.add(node_id)
        v = nodes[node_id].get("validity") or {}
        if v.get("state") != "superseded" or not v.get("by"):
            break
        node_id = v["by"]
    return node_id


def problems(g: dict) -> list[dict]:
    """Odkazy na nahrazené / starší revize a na předpisy, které v indexu nejsou."""
    nodes = {n["id"]: n for n in g["nodes"]}
    out = []
    for e in g["edges"]:
        if e["kind"] != "ref":
            continue
        t = nodes.get(e["to"], {})
        if t.get("kind") == "missing":
            out.append({"kind": "missing", "from": e["from"], "code": t["label"], "where": e["where"]})
        elif e["stale"]:
            out.append({"kind": "stale", "from": e["from"], "to": e["to"], "codes": e["codes"],
                        "to_label": t.get("label"), "current": current_of(nodes, e["to"]), "where": e["where"]})
    return out


def cached() -> dict | None:
    """Graf pro chat: jen z paměti, chat na stavbu grafu nikdy nečeká. Když graf chybí nebo je starší než
    RAG_GRAPH_TTL (či se změnily dokumenty), vrátí se to, co v paměti je (případně None), a na pozadí
    se postaví nový – projeví se od dalšího dotazu."""
    g = _cache.get("graph")
    if not _fresh():
        _warm_async()
    return g


def related_sources(source: str) -> list[str]:
    """Dokument + jeho přílohy + rodič (z cache, viz cached(); bez grafu = [source])."""
    g = cached()
    if not g:
        return [source]
    out = [source]
    for e in g["edges"]:
        if e["kind"] != "attachment":
            continue
        if e["from"] == source and e["to"] not in out:
            out.append(e["to"])
        elif e["to"] == source and e["from"] not in out:
            out.append(e["from"])
    return out


def attachments_of(source: str) -> list[str]:
    """Přílohy dokumentu, které jsou samostatné soubory (z cache, viz cached())."""
    g = cached()
    return [e["to"] for e in g["edges"] if e["kind"] == "attachment" and e["from"] == source] if g else []


def context_note(source: str, max_refs: int = 6) -> str:
    """Krátká poznámka o vazbách dokumentu do hlavičky úryvku pro model (RAG_GRAPH_CONTEXT):
    přílohy (samostatné i uvnitř dokumentu), čí je přílohou, odkazy na nahrazené / chybějící předpisy.
    Běžné odkazy na platné předpisy se neuvádějí – model by je bez úryvků stejně neměl z čeho citovat."""
    g = cached()
    if not g:
        return ""
    nodes = {n["id"]: n for n in g["nodes"]}
    me = nodes.get(source)
    if not me:
        return ""

    def name(n: dict) -> str:
        t = n.get("title") or n.get("label") or n.get("id")
        return f"{n['code']} – {t}" if n.get("code") and n["code"] not in t else t

    parts = []
    att = [nodes[e["to"]] for e in g["edges"] if e["kind"] == "attachment" and e["from"] == source and e["to"] in nodes]
    inner = [a for a in me.get("attachments_listed") or [] if not a.get("doc")]
    if att or inner:
        items = [f"{name(a)} (samostatný soubor {a['id']})" for a in att]
        items += [f"Příloha {a['n']} – {a['name']}" + (f" (uvnitř dokumentu, od strany {a['page']})" if a.get("internal")
                                                      else " (v indexu nenalezena)") for a in inner]
        parts.append("přílohy: " + "; ".join(items))
    if me.get("attachment_of") and me["attachment_of"] in nodes:
        parts.append(f"je přílohou předpisu {name(nodes[me['attachment_of']])}")
    bad = []
    for e in g["edges"]:
        if e["kind"] != "ref" or e["from"] != source:
            continue
        t = nodes.get(e["to"], {})
        if t.get("kind") == "missing":
            bad.append(f"{t['label']} (není v indexu)")
        elif e["stale"]:
            cur = nodes.get(current_of(nodes, e["to"]), t)
            bad.append(f"{', '.join(e['codes'])} (platí {name(cur)})")
    if bad:
        parts.append("odkazuje na neplatné / chybějící předpisy: " + "; ".join(bad[:max_refs]))
    return " · ".join(parts)


# =============================================================================
# Cache a data z indexu
# =============================================================================

# graph = poslední graf, until = do kdy platí, gen = počítadlo změn (invalidate), changed = čas poslední změny.
# Změna dokumentu volá invalidate() ještě PŘED zápisem do indexu (rag.index_chunks / delete_source) a index se
# projeví se zpožděním – graf postavený do SETTLE sekund po změně proto platí jen do konce této doby.
SETTLE = 180
_cache: dict = {"graph": None, "until": 0.0, "gen": 0, "changed": 0.0}
_lock = threading.Lock()
_warming = threading.Event()


def invalidate() -> None:
    _cache["gen"] += 1
    _cache["changed"] = time.time()
    _cache["until"] = 0.0


def _fresh() -> bool:
    return bool(_cache["graph"]) and time.time() < _cache["until"]


def load_manual() -> dict[str, str]:
    """Ruční vazby z `_rag-meta/vazby.json`. Neexistující soubor = žádné; jiná chyba se vyhodí (ať se při ukládání
    nepřepíšou všechny vazby jediným záznamem)."""
    from . import azure_clients as az
    try:
        data, _, _ = az.download_blob(MANUAL_BLOB)
    except az.AzureError as e:
        if e.status == 404:
            return {}
        raise
    m = json.loads(data or b"{}")
    if not isinstance(m, dict):
        raise ValueError(f"{MANUAL_BLOB}: čekám objekt {{příloha: předpis}}")
    return m


def set_manual(child: str, parent: str | None) -> dict[str, str]:
    """Ruční vazba příloha → rodič. parent=None/"" = zrušit i automatickou vazbu; smazání záznamu = zpět na automatiku."""
    from . import azure_clients as az
    m = load_manual()
    m[child] = parent or ""
    az.upload_blob(MANUAL_BLOB, json.dumps(m, ensure_ascii=False, indent=1).encode(), "application/json")
    invalidate()
    return m


def clear_manual(child: str) -> dict[str, str]:
    from . import azure_clients as az
    m = load_manual()
    m.pop(child, None)
    az.upload_blob(MANUAL_BLOB, json.dumps(m, ensure_ascii=False, indent=1).encode(), "application/json")
    invalidate()
    return m


def _index_chunks() -> list[dict]:
    from . import azure_clients as az
    out: list[dict] = []
    while True:
        # bez karet a záznamů změn (app/zmeny_rag.py) – jen text dokumentu
        res = az.search({"search": "*", "filter": "is_card ne true and is_changes ne true",
                         "select": "source,title,page,chunk,content,context", "top": 1000, "skip": len(out)})
        batch = res.get("value", [])
        out.extend(batch)
        if len(batch) < 1000:
            return [c for c in out if (c.get("chunk") or 0) >= 0]


def get(force: bool = False) -> dict:
    """Graf z indexu, z cache RAG_GRAPH_TTL sekund."""
    from . import rag
    with _lock:
        if force or not _fresh():
            t0, gen = time.time(), _cache["gen"]
            until = t0 + TTL
            try:
                manual = load_manual()
            except Exception as e:                       # graf i bez ručních vazeb, ale jen nakrátko
                log.warning("Ruční vazby příloh (%s) se nepodařilo načíst: %s", MANUAL_BLOB, e)
                manual, until = {}, t0 + 60
            g = build(_index_chunks(), rag._cards(), manual)
            g["seconds"] = round(time.time() - t0, 1)
            if t0 < _cache["changed"] + SETTLE:          # index se po změně ještě mohl nedopsat
                until = min(until, _cache["changed"] + SETTLE)
            if _cache["gen"] != gen:                     # během stavby se dokumenty změnily
                until = 0.0
            _cache.update(graph=g, until=until)
            log.info("Graf vazeb: %s (%.1f s)", g["stats"], g["seconds"])
        return _cache["graph"]


def _warm_async() -> None:
    if _warming.is_set():
        return
    _warming.set()

    def run():
        try:
            get()
        except Exception as e:
            log.warning("Graf vazeb se nepodařilo postavit: %s", e)
        finally:
            _warming.clear()
    threading.Thread(target=run, daemon=True).start()


# =============================================================================
# API (stránka /vazby)
# =============================================================================

class AttachmentBody(BaseModel):
    child: str = Field(max_length=300)
    parent: str | None = Field(default=None, max_length=300)   # None / "" = není příloha
    auto: bool = False                                          # True = zrušit ruční nastavení


def _router():
    from fastapi import APIRouter, Depends, HTTPException, Query
    from fastapi.responses import FileResponse
    from pathlib import Path
    from . import auth

    router = APIRouter()
    admin = [Depends(auth.require_admin)]

    @router.get("/vazby")
    def page():
        return FileResponse(Path(__file__).parent.parent / "static" / "vazby.html")

    @router.get("/api/graph")
    def graph(refresh: bool = False):
        try:
            g = get(force=refresh)
        except Exception as e:
            log.exception("graph")
            raise HTTPException(502, str(e))
        return {**g, "problems": problems(g)}

    @router.get("/api/graph/impact")
    def graph_impact(doc: str = Query(max_length=300), depth: int = Query(2, ge=1, le=4)):
        try:
            return impact(get(), doc, depth)
        except KeyError:
            raise HTTPException(404, f"Dokument {doc} v indexu není")

    @router.post("/api/graph/attachment", dependencies=admin)
    def graph_attachment(body: AttachmentBody):
        try:
            m = clear_manual(body.child) if body.auto else set_manual(body.child, body.parent)
        except Exception as e:
            log.exception("graph attachment")
            raise HTTPException(502, str(e))
        return {"manual": m}

    return router


router = _router()
