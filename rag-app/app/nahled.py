"""
Náhled do Azure AI Search: co je v indexu, jak vypadá schéma a uložené záznamy.

Jen čtení. Povolené jsou jen indexy této aplikace (hlavní `docs` a cvičiště `trenink-knihy`).

    >>> from app import nahled
    >>> nahled.schema("trenink-knihy")["fields"][:2]
    >>> nahled.documents("docs", source="smernice.pdf", top=5)
"""
from __future__ import annotations

from . import azure_clients as az
from . import trenink

# Popisy pro lidi, ne pro stroje
INDEX_INFO = {
    az.SEARCH_INDEX: "Dokumenty nahrané přes chatbota (hlavní aplikace).",
    trenink.INDEX: "Převyprávění čtyř knih pro cvičiště otázek.",
}
ATTRS = ("key", "searchable", "filterable", "sortable", "facetable", "retrievable", "stored")


def allowed() -> list[dict]:
    return [{"name": name, "description": desc} for name, desc in INDEX_INFO.items()]


def _check_name(index: str) -> None:
    if index not in INDEX_INFO:
        raise ValueError(f"Neznámý index: {index}")


def _q(value: str) -> str:
    return value.replace("'", "''")


def schema(index: str) -> dict:
    """Pole a jejich atributy, vektorové a sémantické nastavení, počet záznamů."""
    _check_name(index)
    definition = az.get_index(index)
    if definition is None:
        return {"name": index, "exists": False, "description": INDEX_INFO[index]}
    fields = [{
        "name": f["name"], "type": f["type"],
        "attributes": [a for a in ATTRS if f.get(a)],
        "analyzer": f.get("analyzer"),
        "dimensions": f.get("dimensions"),
        "vector_profile": f.get("vectorSearchProfile"),
    } for f in definition.get("fields", [])]
    vs = definition.get("vectorSearch") or {}
    semantic = definition.get("semantic") or {}
    return {
        "name": index, "exists": True, "description": INDEX_INFO[index],
        "stats": az.index_stats(index),
        "fields": fields,
        "vector": {"algorithms": vs.get("algorithms", []), "profiles": vs.get("profiles", [])},
        "vectors_stored": az.vectors_stored(definition),
        # Jak index se starým schématem (vektor stored=false) vytvořit znovu – liší se podle indexu
        "vectors_fix": ("POST /api/trenink/reset (smaže a znovu naplní cvičiště)" if index == trenink.INDEX else
                        "tlačítko „Přeindexovat všechny dokumenty“ (hlavní stránka, panel Chunking)"),
        "semantic": semantic.get("configurations", []),
        "raw": {k: v for k, v in definition.items() if not k.startswith("@odata")},
    }


def documents(index: str, *, source: str | None = None, doc_type: str | None = None, text: str | None = None,
              top: int = 20, skip: int = 0) -> dict:
    """Uložené záznamy (úseky) tak, jak je vrací AI Search – včetně vektoru contentVector, pokud ho
    index ukládá (stored + retrievable; index podle starého schématu ho nevrací, viz az.vectors_stored)."""
    _check_name(index)
    filters = []
    if source:
        filters.append(f"source eq '{_q(source)}'")
    if doc_type:
        filters.append(f"doc_type eq '{_q(doc_type)}'")
    body: dict = {"search": (text or "").strip() or "*", "top": top, "skip": skip, "count": True,
                  "facets": ["source,count:1000", "doc_type,count:100"]}
    if filters:
        body["filter"] = " and ".join(filters)
    if body["search"] == "*" and (source or index == trenink.INDEX):
        body["orderby"] = "chunk asc"          # v rámci jednoho dokumentu v pořadí úseků
    res = az.search(body, index)
    facets = res.get("@search.facets") or {}
    return {
        "index": index, "request": body, "count": res.get("@odata.count"),
        "sources": [{"value": f["value"], "count": f["count"]} for f in facets.get("source", [])],
        "doc_types": [{"value": f["value"], "count": f["count"]} for f in facets.get("doc_type", [])],
        "documents": res.get("value", []),
    }
