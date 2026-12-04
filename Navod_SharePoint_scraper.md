# SharePoint scraper – kopírování dokumentů ze SharePointu do Blob Storage

*Stav 4. 12. 2026 – každý zdroj má vlastní kontejner a index. Otestováno offline s maketou Microsoft Graphu, Blob Storage a AI Search, zatím ne proti skutečnému tenantu.*

## Co to dělá

```
SharePoint (lokalita / knihovna / složky ze seznamu)
    │  Microsoft Graph, app-only token (client ID + client SECRET)
    ▼
Blob Storage   kontejner <zdroj>:  <cesta v knihovně>/soubor.pdf                ← originál + metadata blobu sp_*
                                   <cesta v knihovně>/soubor.pdf.sharepoint.json  ← všechna metadata
    │  stávající synchronizace (app/sync.py) – lze spustit rovnou po kopírování
    ▼
AI Search index <zdroj>   (stejný název jako kontejner)
```

- **Každý zdroj = vlastní kontejner + vlastní index se stejným názvem.** Název vznikne z `name` (nebo z `container`)
  normalizací: malá písmena bez diakritiky, číslice, mezery a jiné znaky → pomlčka, 3–63 znaků
  (`Provoz Směrnice` → `provoz-smernice`). To vyhovuje pravidlům kontejneru i indexu.
- Kontejner a index se **založí při prvním kopírování** a index se zapíše do registru indexů (stránka Indexy) s vlastníkem
  `sharepoint`. Synchronizace po kopírování běží jen pro indexy zdrojů, ve kterých se něco změnilo.
- Kdo index v chatu vidí, určuje `allow` v YAML (stejně jako na stránce Indexy). Nový index bez `allow` vidí jen správci.
- Pojistky: dva zdroje nesmí mít stejný název po normalizaci; nejde použít názvy, které používá aplikace (výchozí kontejner
  a index, kontejner evaluace / nastavení, index tréninku); index, který v aplikaci už je a nezaložil ho scraper, se nepřevezme.

- Kopírují se **jen nové a změněné** soubory: změnu obsahu pozná podle `cTag`, změnu metadat podle `eTag`.
  Když se změní jen metadata (např. sloupec knihovny), přepíše se jen `.sharepoint.json`. Originál zůstane beze změny a nepřeindexovává se.
- **Mazání:** co zmizí ze SharePointu, smaže se i z Blob Storage (`delete_removed`). Platí ale dvě pojistky:
  - Maže se jen tehdy, když se celý zdroj podařilo projít bez chyby. Výpadek nebo odebrané oprávnění tedy nic nesmaže.
  - Maže se jen to, co scraper sám nahrál. Ručně nahrané dokumenty ve stejné složce zůstanou.

## Client secret místo certifikátu – funguje?

**Ano, přes Microsoft Graph.** Scraper proto nepoužívá CSOM ani SharePoint REST. SharePoint Online totiž app-only token
získaný client secretem odmítne (chyba „Unsupported app only token“), certifikát vyžaduje jen pro tato API. Graph secret přijímá.

Co musí mít app registrace:

| Co | Kde | Poznámka |
|---|---|---|
| **Microsoft Graph → Application permission → `Sites.Selected`** + **admin consent** | Entra ID → App registrations → API permissions | Pozor: nestačí `Sites.Selected` pod **SharePoint** (to je pro CSOM/REST). Pokud máte jen ten, přidejte i Graph. |
| Oprávnění **Read** na každou lokalitu | `Grant-PnPAzureADAppSitePermission … -Permissions Read` | Už máte. Platí pro Graph i SharePoint. |
| Client secret | Key Vault | Hlídejte expiraci (max. 24 měsíců). |

## Nastavení v Azure

1. Secret uložte do Key Vaultu (stejného, jaký používá přihlášení), např. `rag-sharepoint-secret`.
2. Nasaďte s parametry:

   ```powershell
   .\deploy.ps1 ... -SpClientId <client-id> -SpClientSecretKvName rag-sharepoint-secret
   ```

   (`-SpTenantId` jen tehdy, když je app registrace v jiném tenantu.) Container App dostane env `SP_TENANT_ID`, `SP_CLIENT_ID`
   a `SP_CLIENT_SECRET`. Secret se čte z Key Vaultu managed identitou.
3. **Síť:** z Container App musí být dostupné `login.microsoftonline.com`, `graph.microsoft.com` a `<tenant>.sharepoint.com`
   (stahování souborů Graph přesměruje na SharePoint). Pokud odchozí provoz jde přes firewall, je potřeba je povolit.

## Seznam lokalit a složek (YAML)

Edituje se na stránce **/sharepoint** (jen role Admin, odkaz „SharePoint zdroje“ na stránce Dokumenty).
Ukládá se do Blob Storage `_sharepoint/config.yaml`. Vzor s komentáři je v `rag-app/app/sharepoint.example.yaml`:

```yaml
defaults:
  recursive: true
  extensions: []          # prázdné = vše
  delete_removed: true
  max_file_mb: 200
  metadata_sidecar: true
sources:
  - name: provoz
    site: https://TENANT.sharepoint.com/sites/Provoz
    library: Dokumenty            # nebo "Shared Documents"; vynechat = výchozí knihovna
    folders: [Směrnice, Manuály/2026]   # "/" = celá knihovna
    # container: provoz           # kontejner i index; vynechat = z name
    label: Provozní předpisy      # název indexu v chatu (výchozí = name)
    allow: ["*"]                  # kdo index v chatu vidí; vynechat = neměnit (nový index jen správci)
    doctype: smernice             # typ dokumentu pro filtr v chatu
    exclude: ["*.tmp", "Archiv/*"]
```

## Ovládání

**Stránka /sharepoint:**
- *Otestovat přístup k lokalitám*: ověří lokalitu, knihovnu a složky. Při chybě 403 napíše, které oprávnění chybí.
- *Zkontrolovat změny (nanečisto)*: ukáže, co se zkopíruje nebo smaže, ale nic nezmění.
- *Zkopírovat ze SharePointu*: běží na pozadí, stránka ukazuje průběh. Volba *potom synchronizovat index* rovnou spustí synchronizaci indexu.

**Příkazová řádka** (lokálně s `az login` a env `SP_*`):

```powershell
python -m scripts.sharepoint --test
python -m scripts.sharepoint --dry-run
python -m scripts.sharepoint --sync
python -m scripts.sharepoint --only provoz --config moje.yaml --dry-run
```

## Metadata

- **Metadata blobu** (`x-ms-meta-*`):
  - SharePoint: `sp_source`, `sp_site`, `sp_library`, `sp_path`, `sp_item_id`, `sp_drive_id`, `sp_etag`, `sp_ctag`, `sp_url`
  - časy a autoři: `sp_created`, `sp_modified`, `sp_created_by`, `sp_modified_by`
  - `doctype`: převezme ho indexace
- **`<soubor>.sharepoint.json`:** celý driveItem (velikost, hashe, autoři, verze, odkaz) a **všechny sloupce knihovny**
  (`listItem.fields`, včetně vlastních). Dočasná URL ke stažení se neukládá.
- Do indexu zatím jde jen `doctype`. Kdybyste chtěli ve vyhledávání použít i sloupce ze SharePointu (např. garanta nebo platnost),
  je to další krok: číst `.sharepoint.json` při indexaci.

## Soubory

| Soubor | Co |
|---|---|
| `rag-app/app/sharepoint.py` | scraper: Graph, porovnání, kopírování, stav, API `/api/sharepoint/*` (jen Admin) |
| `rag-app/app/sharepoint.example.yaml` | vzor konfigurace |
| `rag-app/scripts/sharepoint.py` | CLI |
| `rag-app/static/sharepoint.html` | stránka pro správce |
| `rag-app/app/main.py`, `static/dokumenty.html`, `requirements.txt` (+ `pyyaml`) | napojení |
| `infra/main.bicep`, `infra/modules/app.bicep`, `deploy.ps1` | parametry `spClientId`, `spTenantId`, `spClientSecretKvName` |

Záloha před změnou: `zaloha_2026-12-03_pred_sharepoint.tgz`.

**Přechod ze starší verze** (soubory v `sharepoint/<zdroj>/` ve výchozím kontejneru): klíč `target` už YAML nepřijme, odstraňte ho.
Při prvním úplném průchodu zdroje se soubory nahrají do nového kontejneru a staré kopie z výchozího kontejneru se smažou
(platí pro `delete_removed: true`). Z výchozího indexu je pak odebere synchronizace – spusťte ji na stránce Dokumenty (kopírování synchronizuje jen indexy zdrojů).

## Zatím chybí

- Ověření proti skutečnému tenantu a lokalitám.
- Pravidelné spouštění (Container Apps Job s cronem `python -m scripts.sharepoint --sync`). Teď se spouští ručně ze stránky nebo z příkazové řádky.
- Zdroj odebraný z konfigurace: jeho kontejner, soubory a index zůstanou. Stránka na ně upozorní. Index jde odebrat na stránce Indexy, kontejner zatím jen ručně.
