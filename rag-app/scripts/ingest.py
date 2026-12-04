"""
Hromadné nahrání dokumentů do indexu (a originálů do Blob Storage).

    python -m scripts.ingest /data                      # všechny podporované soubory ve složce
    python -m scripts.ingest /data/a.pdf /data/b.docx --doc-type smernice
    python -m scripts.ingest --from-blob --reset --strategy headings   # přeindexovat vše z úložiště
"""
from __future__ import annotations

import mimetypes
import sys
from pathlib import Path

from app import rag
from app.chunking import SUPPORTED
from scripts._common import add_chunk_args, setup


def _files(paths: list[Path]) -> list[Path]:
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            out += sorted(f for f in p.rglob("*") if f.is_file() and f.suffix.lower() in SUPPORTED)
        elif p.is_file():
            out.append(p)
        else:
            print(f"✕ {p}: neexistuje", file=sys.stderr)
    return out


def main() -> None:
    p = setup(__doc__)
    p.add_argument("paths", nargs="*", type=Path, help="soubory nebo složky")
    p.add_argument("--from-blob", action="store_true", help="zpracovat všechny originály z Blob Storage")
    p.add_argument("--reset", action="store_true", help="před nahráním smazat celý index (jen s --from-blob; jen při nekompatibilní změně "
                        "schématu – bez něj se přeindexuje za provozu po dokumentech)")
    p.add_argument("--doc-type", default=None, help="typ dokumentu pro všechny soubory (jinak z názvu TYP__nazev)")
    add_chunk_args(p)
    a = p.parse_args()

    if a.from_blob:
        results = rag.reindex_all(strategy=a.strategy, size=a.size, overlap=a.overlap, enrich_mode=a.enrich,
                                  recreate=a.reset)
    else:
        files = _files(a.paths)
        if not files:
            p.error("žádné soubory ke zpracování")
        rag.ensure_index()
        results = []
        for f in files:
            ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
            try:
                results.append(rag.ingest(f.name, f.read_bytes(), ctype, strategy=a.strategy, size=a.size,
                                          overlap=a.overlap, doc_type=a.doc_type, enrich_mode=a.enrich))
            except Exception as e:
                results.append({"file": f.name, "error": str(e)})
            r = results[-1]
            print(f"✕ {r['file']}: {r['error']}" if "error" in r else f"✓ {r['file']}: {r['chunks']} částí", flush=True)

    ok = [r for r in results if "error" not in r]
    if a.from_blob:
        for r in results:
            print(f"✕ {r['file']}: {r['error']}" if "error" in r else f"✓ {r['file']}: {r['chunks']} částí")
    print(f"\nHotovo: {len(ok)}/{len(results)} dokumentů, {sum(r['chunks'] for r in ok)} částí")
    sys.exit(0 if len(ok) == len(results) else 1)


if __name__ == "__main__":
    main()
