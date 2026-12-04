"""
Synchronizace indexu s Blob Storage – pro dokumenty, které do úložiště přibyly, změnily se nebo zmizely
jinou cestou než přes aplikaci (portál, Storage Explorer, jiný systém).

Jak se pozná změna: ke každému úseku v indexu se ukládá `source_version` = [název, ETag originálu].
ETag se v Blob Storage mění při každém přepsání souboru.

    blob je, v indexu není            → nový        → zaindexovat
    blob má jiný ETag než v indexu     → změněný     → zaindexovat znovu (staré úseky se smažou)
    v indexu je, blob už není          → smazaný     → odstranit z indexu
    v indexu bez verze (starší data)   → převzít     → jen doplnit verzi (bez embeddingů); kdo chce jistotu,
                                                       pustí jednou „Přeindexovat všechny dokumenty“

Spouští se: tlačítkem na stránce /dokumenty, `python -m scripts.sync`, nebo pravidelně Container Apps Jobem
(infra/modules/app.bicep, cron RAG_SYNC_CRON). Chunking se bere z konfigurace aplikace (RAG_CHUNK_STRATEGY…),
proto ji mějte nastavenou stejně, jako se dokumenty indexují ručně.

📖 ETag a souběžné změny: https://learn.microsoft.com/azure/storage/blobs/concurrency-manage
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from . import azure_clients as az
from . import config as cfg

log = logging.getLogger("rag")

# Soubory, které se nepodařilo zpracovat (prázdné, sken bez textu…), si synchronizace pamatuje i s ETagem
# a zkusí je znovu, až se soubor změní. Stav je v kontejneru dokumentů pod tímto názvem (ne .pdf/.docx,
# takže ho indexace ani seznamy dokumentů neberou jako dokument).
STATE_BLOB = "_rag-sync/failed.json"


def _load_failed() -> dict[str, dict]:
    try:
        data, _, _ = az.download_blob(STATE_BLOB)
        return json.loads(data or b"{}")
    except Exception:
        return {}


def _save_failed(failed: dict[str, dict]) -> None:
    try:
        az.upload_blob(STATE_BLOB, json.dumps(failed, ensure_ascii=False, indent=1).encode(), "application/json")
    except Exception as e:
        log.warning("Stav synchronizace se nepodařilo uložit: %s", e)


def version_value(source: str, etag: str | None) -> str | None:
    """Hodnota pole source_version: JSON [název, ETag] (název může obsahovat cokoli, JSON je jednoznačný)."""
    return json.dumps([source, etag], ensure_ascii=False) if etag else None


def indexed_versions() -> dict[str, set[str | None]]:
    """{dokument: {ETagy úseků}} z indexu. None = úseky bez verze (zaindexované před zavedením synchronizace)."""
    if not az.index_exists():
        return {}
    res = az.search({"search": "*", "top": 0, "facets": ["source,count:100000", "source_version,count:100000"]})
    facets = res.get("@search.facets", {})
    counts = {f["value"]: f["count"] for f in facets.get("source", [])}
    out: dict[str, set[str | None]] = {name: set() for name in counts}
    versioned: dict[str, int] = {}
    for f in facets.get("source_version", []):
        try:
            name, etag = json.loads(f["value"])
        except (ValueError, TypeError):
            continue
        out.setdefault(name, set()).add(etag)
        versioned[name] = versioned.get(name, 0) + f["count"]
    for name, n in counts.items():
        if versioned.get(name, 0) < n:
            out[name].add(None)                       # část úseků bez verze
    return out


def _stamp(source: str, etag: str) -> int:
    """Doplní verzi k existujícím úsekům dokumentu (merge, bez nových embeddingů)."""
    ids, skip = [], 0
    while True:
        res = az.search({"search": "*", "filter": f"source eq '{source.replace(chr(39), chr(39) * 2)}'",
                         "select": "id", "top": 1000, "skip": skip})
        batch = [d["id"] for d in res.get("value", [])]
        ids += batch
        skip += len(batch)
        if len(batch) < 1000:
            break
    val = version_value(source, etag)
    for i in range(0, len(ids), 500):
        az.index_documents([{"@search.action": "merge", "id": x, "source_version": val} for x in ids[i:i + 500]])
    return len(ids)


def plan(containers: list[str] | None = None) -> dict:
    """Porovná úložiště (kontejnery indexu) s indexem a vrátí, co by se udělalo (nic nemění)."""
    from .chunking import SUPPORTED
    blobs = {az.make_source(c, b["name"]): b for c in (containers or [az.BLOB_CONTAINER])
             for b in az.list_blob_items(container=c)
             if Path(b["name"]).suffix.lower() in SUPPORTED and not b["name"].startswith("_")}
    indexed = indexed_versions()
    failed = _load_failed()
    add, update, adopt, unchanged, skipped = [], [], [], [], []
    for name, b in sorted(blobs.items()):
        versions = indexed.get(name)
        if failed.get(name, {}).get("etag") == b["etag"] and versions != {b["etag"]}:
            skipped.append(name)                           # tahle verze už jednou selhala – čeká na změnu souboru
        elif not versions:
            add.append(name)
        elif versions == {b["etag"]}:
            unchanged.append(name)
        elif versions == {None}:
            adopt.append(name)
        else:
            update.append(name)
    delete = sorted(n for n in indexed if n not in blobs)
    return {"add": add, "update": update, "delete": delete, "adopt": adopt, "unchanged": unchanged,
            "skipped": skipped, "failed": failed, "blobs": blobs}


def sync(dry_run: bool = False, index: str | None = None) -> dict:
    """Srovná indexy s Blob Storage – každý index s kontejnery, ze kterých je naplněný (app/indexy.py).
    `index` = jen jeden index. Vrací přehled (a při dry_run jen plán): seznamy add/update/… za všechny indexy
    (u jiného než výchozího indexu s předponou „index: “) a rozpad `by_index`."""
    from . import indexy
    t0 = time.time()
    names = [index] if index else indexy.names()
    reports = {}
    for name in names:
        info = indexy.get(name) or {}
        with az.use_write_index(name):
            reports[name] = _sync_one(dry_run, info.get("containers") or [az.BLOB_CONTAINER])
    default = indexy.default_name()
    out: dict = {"dry_run": dry_run, "unchanged": 0, "errors": [], "skipped_reasons": {}, "by_index": reports}
    for name, r in reports.items():
        pre = "" if name == default else f"{name}: "
        for k in ("add", "update", "delete", "adopt", "skipped"):
            out.setdefault(k, []).extend(pre + n for n in r.get(k, []))
        out["unchanged"] += r.get("unchanged", 0)
        out["errors"] += [{**e, "index": name} for e in r.get("errors", [])]
        out["skipped_reasons"].update({pre + n: v for n, v in r.get("skipped_reasons", {}).items()})
    if not dry_run:
        out["seconds"] = round(time.time() - t0, 1)
    return out


def _sync_one(dry_run: bool, containers: list[str]) -> dict:
    from . import rag
    t0 = time.time()
    p = plan(containers)
    report = {k: p[k] for k in ("add", "update", "delete", "adopt", "skipped")} | {
        "unchanged": len(p["unchanged"]), "dry_run": dry_run, "errors": []}
    report["skipped_reasons"] = {n: p["failed"][n].get("error", "") for n in p["skipped"]}
    if dry_run:
        return report
    failed = {n: v for n, v in p["failed"].items() if n in p["blobs"]}     # smazané soubory zapomenout
    before = dict(failed)
    for name in p["add"] + p["update"]:
        b = p["blobs"][name]
        try:
            data, content_type, meta = az.download_blob(name)
            rag.ingest(name, data, content_type, doc_type=meta.get("doctype"), upload_original=False, version=b["etag"])
            failed.pop(name, None)
        except Exception as e:
            log.exception("sync %s", name)
            report["errors"].append({"file": name, "error": str(e)[:300]})
            failed[name] = {"etag": b["etag"], "error": str(e)[:300]}
    for name in p["delete"]:
        try:
            rag.delete_source(name)
        except Exception as e:
            log.exception("sync delete %s", name)
            report["errors"].append({"file": name, "error": str(e)[:300]})
    for name in p["adopt"]:
        try:
            _stamp(name, p["blobs"][name]["etag"])
        except Exception as e:
            log.exception("sync adopt %s", name)
            report["errors"].append({"file": name, "error": str(e)[:300]})
    if failed != before:
        _save_failed(failed)
    report["seconds"] = round(time.time() - t0, 1)
    log.info("SYNC %s %s", az.write_index(), json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in report.items()}, ensure_ascii=False))
    return report
