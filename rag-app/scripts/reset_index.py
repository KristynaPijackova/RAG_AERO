"""
Smaže index a vytvoří ho znovu prázdný s aktuálním schématem. Originály v Blob Storage zůstanou.

    python -m scripts.reset_index --yes
Pak znovu naplnit: python -m scripts.ingest --from-blob --reset
"""
from __future__ import annotations

from app import azure_clients as az
from app import rag
from scripts._common import setup


def main() -> None:
    p = setup(__doc__)
    p.add_argument("--yes", action="store_true", help="opravdu smazat")
    a = p.parse_args()
    if not a.yes:
        p.error(f"index '{az.SEARCH_INDEX}' se smaže celý; potvrďte přepínačem --yes")
    existed = az.delete_index()
    rag.ensure_index()
    print(f"Index '{az.SEARCH_INDEX}' {'smazán a ' if existed else ''}vytvořen prázdný.")


if __name__ == "__main__":
    main()
