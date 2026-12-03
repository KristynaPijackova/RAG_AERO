# Extrakce PDF: Document Intelligence vs. Content Understanding – verdikt

*3. 12. 2026 · 13 dokumentů / 63 stran (8 benchmark PDF, 4 prezentace s diagramy, směrnice LP-SD-001D_2019) · prostředek `ais-lp-rag-wds7re`, Sweden Central*

## Doporučení

**Pro aplikaci přejít na Content Understanding `prebuilt-layout`.** U tabulek je stejně dobrý nebo lepší než DI,
u skutečné směrnice LP dělá DI chybu, která mění význam, a CU stojí polovinu.
**`prebuilt-documentSearch` zatím nezapínat plošně** – na dokumentech LP nejsou obsahové obrázky, jen loga, takže by se platilo za šum.
Zapnout ho cíleně pro manuály / dokumenty s diagramy, s filtrem malých obrázků a log.

## Tabulky – kdo měl pravdu (posouzeno podle výřezu z PDF, každý verdikt nezávisle ověřen)

Ze 28 tabulek DI se 17 shoduje s CU beze zbytku. Zbylých 11 rozdílů (+ 1 tabulka jen v CU):

| # | Dokument, str. | Co to je | Vítěz | Podstatné chyby |
|---|---|---|---|---|
| c04 | **LP-SD-001D, s. 4** | matice RACI (9 sloupců) | **CU** | **DI rozdělil hlavičky rolí na 12 sloupců a posunul „P“ k jiným útvarům → RAG by špatně určil, kdo odpovídá za publikaci (KOA vs. MCI).** Navíc OCR „ŘIZPR“ místo „Ř/ZPR“. CU bez chyby. |
| c03 | LP-SD-001D, s. 1 | schvalovací blok (bezrámečková tabulka) | DI | CU ani Docling ho jako tabulku nevzaly (text zůstal jako odstavce); DI ano, jen rozdělil „předseda / představenstva“ do dvou řádků. |
| c05 | LP-SD-001D, s. 2 | obsah dokumentu | – (není tabulka) | CU ho udělal tabulkou 11×2 – obsahově přesně, jen zbytečný chunk. |
| c10 | Tahák, s. 2 | tabulka parametrů | CU = Docling | **DI místo šipek ↑/↓ napsal „1 … v …“ – z textu nejde poznat, kdy hodnotu zvýšit / snížit.** |
| c12 | Návod OP200, s. 2–3 | tabulka přes 2 strany | CU | CU udržel pokračování řádku E05 („čisticí kartou“) u tabulky, DI a Docling ho odtrhly. |
| c01 | AI asistent, s. 5 | karta klíč–hodnota | CU | CU zachoval nadpis tabulky (kontext pro chunk); DI mezera v záporném čísle; Docling tabulku nenašel. |
| c11 | Tahák, s. 2 | tabulka parametrů | Docling | CU vložil mezery „cs . microsoft“ (zhorší fulltext na přesný název analyzátoru). |
| c02, c09 | prezentace / tahák | tabulky | remíza | jen typografie (výpustka, uvozovky, mezery) |
| c06, c07, c08 | Parametry, s. 7/9/11 | blok kódu, grafické karty | – (nejsou tabulky) | DI je prohlásil za tabulky, CU a Docling správně ne. Obsah je ve všech případech v textu. |

**Skutečné tabulky:** CU 3 výhry, DI 1, Docling 1, 3 remízy. Chyby DI (c04, c10) mění význam, chyby CU jsou kosmetické (mezery).
**Ne-tabulky:** DI má sklon dělat tabulky z grafických karet a kódu (3×), CU jednou z obsahu dokumentu.

## Obrázky

| | DI layout | CU layout | CU documentSearch | Docling |
|---|---|---|---|---|
| LP-SD-001D: nalezeno / užitečných | 10 / 0 | 8 / 0 | 8 / 0 | 15 / 0 |
| Prezentace (38 stran): nalezeno | 13 | 41 | 41 | 47 |

- Směrnice LP **neobsahuje žádné obsahové obrázky** – všechny nástroje vracejí jen loga v záhlaví (DI navíc podpisy). Pro RAG je to šum.
- documentSearch loga popsal **anglicky a nekonzistentně** („The logo of an unknown company“ vs. „The logo of Letiště Praha“ u téhož loga). Popisy by do chunků přidaly opakovaný balast.
- CU v prezentacích vrací hodně ikonek (lupa, řetízek ~0,3″) – před popisem / indexací filtrovat podle velikosti.
- **Naskenovaná příloha (s. 7 směrnice):** DI i CU text přečetly OCR, **Docling ho úplně ztratil** (bez OCR) – proto shoda textu jen 54 %.
- Zvýrazněné změny v dokumentech LP nejsou PDF anotace, ale žluté obdélníky pod textem → funkce CU „annotations“ je nevidí, `zvyrazneni.py` zůstává potřeba.

## Cena (EUR bez DPH, ceník Sweden Central)

| | 1 000 stran | změřeno na LP-SD-001D (7 stran) |
|---|---|---|
| DI layout | 9,12 € | 0,064 € |
| CU layout | **4,56 €** | 0,032 € |
| CU documentSearch | ~7 € | 0,049 € (vč. 19,6k + 2,1k tokenů gpt-4.1-mini jen na popisy log) |

Fixně jen private endpoint (~7 €/měsíc); AIServices ani modely (DataZoneStandard) paušál nemají.

## Co z toho plyne pro aplikaci

1. ✅ *(hotovo 3. 12., `app/cu.py`, `RAG_EXTRACTOR=cu`)* `app/docintel.py` přepsat na CU `prebuilt-layout` (`:analyzeBinary`, `processingLocation=dataZone`), stejný prostředek a přihlášení; Container App dostane `AZURE_CU_ENDPOINT` (`deploy-docai.ps1` bez `-SkipApp`).
2. Filtrovat obrázky: menší než ~1×1″ a opakující se loga v záhlaví neindexovat a nepopisovat.
3. documentSearch jen pro dokumenty s diagramy (manuály), popisy vynutit česky (vlastní analyzátor nad `prebuilt-document` s instrukcí jazyka).
4. Pozor na bezrámečkové tabulky v záhlaví (schvalovací blok) – v CU jsou jako text; na dotazy „kdo schválil“ to stačí, ověřit v evaluaci.

Podrobnosti: `out/porovnani/report.html` (výřez z PDF │ DI │ CU │ CU documentSearch │ Docling), `out/porovnani/tabulky.csv`, `obrazky.csv`.
