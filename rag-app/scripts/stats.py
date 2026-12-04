"""
Stav indexu a aktuální konfigurace.

    python -m scripts.stats
"""
from __future__ import annotations

from app import azure_clients as az
from app import config as cfg
from app import rag
from scripts._common import setup


def main() -> None:
    setup(__doc__).parse_args()
    s = az.index_stats()
    print(f"Index '{az.SEARCH_INDEX}': {'existuje' if s['exists'] else 'neexistuje'}, "
          f"{s['chunks']} částí, {s['storage_bytes'] / 1024 / 1024:.1f} MB")
    for d in rag.list_documents():
        print(f"  {d['name']}: {d['chunks']} částí")
    types = rag.list_doc_types()
    print(f"Typy dokumentů: {', '.join(types) or '-'}")
    print(f"Originály v úložišti: {sum(1 for n in az.list_blobs() if not n.startswith('_'))}")
    print("\nKonfigurace:")
    for k, v in cfg.as_dict().items():
        print(f"  {k}: {v}")
    print(f"  chat: {az.CHAT_DEPLOYMENT}, embedding: {az.EMBEDDING_DEPLOYMENT}")


if __name__ == "__main__":
    main()
