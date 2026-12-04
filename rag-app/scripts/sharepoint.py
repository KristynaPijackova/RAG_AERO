"""
Zkopíruje soubory ze SharePointu do Blob Storage podle konfigurace (app/sharepoint.py).

    python -m scripts.sharepoint --test            # jen ověří přístup k lokalitám, knihovnám a složkám
    python -m scripts.sharepoint --dry-run         # ukáže, co by se zkopírovalo / smazalo
    python -m scripts.sharepoint                   # zkopíruje změny
    python -m scripts.sharepoint --sync            # … a pak srovná index (app/sync.py)
    python -m scripts.sharepoint --only provoz     # jen vybraný zdroj (lze opakovat)
    python -m scripts.sharepoint --config moje.yaml --dry-run   # jiná konfigurace (jinak z Blob Storage)

Potřebuje env SP_TENANT_ID, SP_CLIENT_ID, SP_CLIENT_SECRET a k Blob Storage stejné nastavení jako aplikace
(AZURE_STORAGE_BLOB_ENDPOINT, az login). Návratový kód 1, když něco selhalo.
"""
from __future__ import annotations

import json
import os
import sys

from scripts._common import setup


def main() -> int:
    p = setup(__doc__)
    p.add_argument("--test", action="store_true", help="jen ověřit přístup, nic nekopírovat")
    p.add_argument("--dry-run", action="store_true", help="nic neměnit, jen vypsat plán")
    p.add_argument("--sync", action="store_true", help="po kopírování srovnat index s Blob Storage")
    p.add_argument("--only", action="append", help="jen zdroj s tímto name (lze opakovat)")
    p.add_argument("--config", help="YAML s konfigurací (přednost před _sharepoint/config.yaml v Blob Storage)")
    p.add_argument("--json", action="store_true", help="vypsat celé hlášení jako JSON")
    a = p.parse_args()

    from app import sharepoint as sp
    if a.config:
        text = open(a.config, encoding="utf-8").read()
        sp.load_config_text = lambda: (text, "file")      # noqa: E731 – jednorázově pro tento běh
    if not sp.configured():
        print("Chybí SP_TENANT_ID, SP_CLIENT_ID nebo SP_CLIENT_SECRET.", file=sys.stderr)
        return 2

    if a.test:
        ok = True
        for r in sp.test_connection():
            mark = "✓" if r["ok"] else "✕"
            ok &= r["ok"] or not r["enabled"]
            print(f"{mark} {r['name']}: {r['site']} → kontejner a index {r['container']}" + (f" ({r.get('site_title')}, knihovna {r.get('library')})" if r.get("library") else ""))
            if r.get("error"):
                print(f"    {r['error']}")
            for f in r["folders"]:
                print(f"    {'✓' if f['ok'] else '✕'} {f['folder']}" + (f" – {f['error']}" if f.get("error") else ""))
        return 0 if ok else 1

    rep = sp.run(dry_run=a.dry_run, only=a.only, then_sync=a.sync)
    if a.json:
        print(json.dumps(rep, ensure_ascii=False, indent=1))
    else:
        print(("PLÁN (nic se nemění)" if a.dry_run else "KOPÍROVÁNÍ") + f" – konfigurace: {rep['config_origin']}")
        for s in rep["sources"]:
            print(f"\n[{s['name']}] {s['site']} → kontejner a index {s['container']}  (souborů {s['files']}, beze změny {s['unchanged']})")
            for key, label in (("new", "nové"), ("updated", "změněné"), ("meta_only", "jen metadata"), ("deleted", "smazané")):
                if s[key]:
                    print(f"  {label}: {len(s[key]) + s.get(key + '_more', 0)}  ({', '.join(s[key][:8])}{' …' if len(s[key]) > 8 else ''})")
            for x in s["skipped"][:20]:
                print(f"  přeskočeno: {x['file']} ({x['reason']})")
            for e in s["errors"]:
                print(f"  ✕ {e['where']}: {e['error']}")
        if rep.get("orphaned"):
            print(f"\nZdroje odebrané z konfigurace (soubory v úložišti zůstaly): {rep['orphaned']}")
        if rep.get("sync"):
            print(f"\nSynchronizace indexu: {rep['sync']}")
        print(f"\nHotovo za {rep['seconds']} s")
    failed = any(s["errors"] for s in rep["sources"]) or "error" in (rep.get("sync") or {})
    return 1 if failed else 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    sys.exit(main())
