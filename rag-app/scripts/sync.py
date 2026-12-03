"""
Srovná index s Blob Storage: zaindexuje nové a změněné soubory, smazané odstraní (app/sync.py).

    python -m scripts.sync --dry-run     # jen ukáže, co by se stalo
    python -m scripts.sync               # provede

Stejný příkaz spouští Container Apps Job podle plánu (infra/modules/app.bicep, syncCron).
Návratový kód 1, když se některý soubor nepodařilo zpracovat (job pak v portálu ukáže chybu).
"""
from __future__ import annotations

import sys

from app import sync
from scripts._common import setup


def main() -> int:
    p = setup(__doc__)
    p.add_argument("--dry-run", action="store_true", help="nic neměnit, jen vypsat plán")
    a = p.parse_args()
    r = sync.sync(dry_run=a.dry_run)
    labels = [("add", "nové"), ("update", "změněné"), ("delete", "smazané z úložiště"), ("adopt", "převzaté (doplněná verze)")]
    print(("PLÁN (nic se nemění)" if a.dry_run else "SYNCHRONIZACE") + f" – beze změny: {r['unchanged']}")
    for key, label in labels:
        print(f"  {label}: {len(r[key])}" + (f"  ({', '.join(r[key][:10])}{' …' if len(r[key]) > 10 else ''})" if r[key] else ""))
    for name, why in r.get("skipped_reasons", {}).items():
        print(f"  přeskočeno (stejná verze už selhala): {name} – {why[:120]}")
    for e in r["errors"]:
        print(f"  ✕ {e['file']}: {e['error']}")
    if "seconds" in r:
        print(f"Hotovo za {r['seconds']} s")
    return 1 if r["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
