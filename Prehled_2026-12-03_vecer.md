# Přehled práce – 3. 12. 2026 (večer)

Všechno je commitnuté na větvi `msal-login` (nepushnuto). Ověřeno jen offline (makety Azure), pokud není uvedeno jinak.

## Chat a vyhledávání
- **Karta dokumentu** z titulní strany (`doc_meta.py`): kód, vlastník, klíčová slova, účinnost, zkratky; vyhledávání na /dokumenty. – `9dba3a8`
- **Průchod celým dokumentem** (`RAG_DOC_SCAN`) pro otázky na jeden dokument. – `9dba3a8`
- **Platnost předpisů:** varování u nahrazených a zatím neúčinných. – `0a5dd86`
- **Zkratky z předpisů** (rozšíření dotazu, slovníček), **adaptivní explore** v dokumentu, režimy `RAG_DEPTH` fast / thorough. – `079f497`
- **Návrhy navazujících otázek** pod odpovědí. – `c4779b8`
- **Export odpovědi:** kopírování se zdroji, Word, tisk/PDF. – `e2d0117`
- **Graf vazeb mezi předpisy** (odkazy, přílohy, dopad změny, /vazby) a jeho zapojení do RAG kontextu. – `6d99e1f`, `082e6e0`
- **Výchozí chunking** `structure_parent` se sledováním odkazů. – `6e89f08`

## Zpětná vazba a evaluace
- **Důvody 👎** + „🔬 Zkusit znovu v tomto dokumentu“. – `079f497`
- **👎 → evaluační sada.** – `e068a77`

## Správa dokumentů
- **Kontrola čitelnosti předpisů** (/citelnost), včetně Markdownu z DI a CU. – `079f497`, `aaeb2ad`
- **Změny v předpisu** (/zmeny): detekce zvýraznění v PDF/DOCX, kontrola a schválení, otázky „co se změnilo“; nově **automaticky při indexaci** jako neověřené (`RAG_CHANGES_AUTODETECT`, `RAG_CHANGES_UNVERIFIED`). – `aaeb2ad`, `203d292`
- **SharePoint scraper** (Graph, Sites.Selected, konfigurace v blobu). – `aaeb2ad`
- **Content Understanding** jako extraktor (`RAG_EXTRACTOR=cu`), srovnání DI vs CU. AIServices `ais-lp-rag-wds7re` nasazen v Azure; Container App zatím adresu CU nemá. – `9dba3a8`, `aaeb2ad`

## Provoz a správa
- **Statistiky využívání**, provozní dashboard a ceník. – `aaeb2ad`
- **Editace promptů** (/prompty): osobní test, návrhy správcům, uložení pro všechny, historie. – `203d292`
- **Přihlášení Entra ID (MSAL)** s rolemi Admin/Uživatel (odpoledne). – `821b340`, `d6fd5fd`

## Co nasazení samotné image nezapne
Konfigurace Container App zůstává stejná, takže:
- Entra přihlášení: `deploy.ps1 -EntraClientIdKvName … -EntraTenantIdKvName … -EntraClientSecretKvName …`, vypnout Easy Auth a doplnit redirect URI.
- Content Understanding / DI: `deploy-docai.ps1` (doplní endpoint, restartuje aplikaci).
- SharePoint: `deploy.ps1 -SpClientId … -SpClientSecretKvName …`.
- Nová pole indexu (karta dokumentu) se doplní při startu. Karty, graf vazeb a změny vzniknou až po přeindexování dokumentů.
