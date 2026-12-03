# Změny v předpisu – detekce, kontrola, schválení a dotazy v RAG

*3. 12. 2026*

## Problém

Nová verze předpisu má změny vyznačené (žluté zvýraznění ve Wordu → PDF, zvýraznění v Acrobatu/Edgi, revize
ve Wordu). Při indexaci se tato informace ztrácí: úsek s novým bodem vypadá stejně jako úsek, který se nezměnil,
takže chatbot neumí odpovědět na „Co se změnilo v dokumentu o parkovacích stáních?“.

## 1. Modul *Změny v předpisu* (hotovo, `/zmeny`)

| Soubor | Obsah |
|---|---|
| `rag-app/app/zmeny.py` | detekce (PDF, DOCX), uložení, schvalovací postup, export |
| `rag-app/app/zmeny_api.py` | API + stránka (APIRouter, v `main.py` jeden `include_router`) |
| `rag-app/static/zmeny.html` | kontrola: náhled stránky s rámečky + seznam míst + schválení |
| `requirements.txt` | `pdfplumber` (MIT; přináší `pypdfium2` pro vykreslení stránek) |

**Detekce**
- **PDF**: vyplněné obdélníky barvy `RAG_CHANGE_COLORS` (výchozí žlutá `1,1,0`) pod textem + anotace Highlight /
  Underline / Squiggly / StrikeOut (komentář anotace → poznámka). Slovo patří ke změně, když aspoň polovina
  jeho znaků leží v označené ploše. Kontext = buňka/řádek tabulky nebo odstavec. Svislé nadpisy sloupců
  (otočený text z Wordu) se skládají správně.
- **DOCX**: zvýrazněné běhy (`w:highlight`), vložený text (`w:ins` → *Nové*), smazaný text (`w:del` → *Zrušeno*);
  místo = nejbližší nadpis.
- Neumí: skeny (stránky bez textu se hlásí jako varování), smazaný text v PDF, změny vyznačené barvou písma.

**Kontrola a schválení**

```
koncept ──odeslat──▶ ke_schvaleni ──schválit (Admin)──▶ schvaleno
   ▲                     │                                 │
   └──────vrátit k úpravám (Admin, povinný komentář)───────┘
```

- Uživatel i Admin: detekce, oprava textu, typ (Změněno / Nové / Zrušeno), „Je to změna“ (zamítnutí falešného
  nálezu), poznámka, ruční místo (tlačítkem nebo **tažením myší přes text na stránce**), shrnutí, odeslání.
- Jen Admin (správce předpisů): schválit, vrátit k úpravám, nová detekce u schválené kontroly, smazat.
- Automaticky nalezená místa nejde smazat, jen zamítnout; původní text zůstává (audit). Historie kdo/kdy/co.
- Souběžné úpravy hlídá `rev` (HTTP 409 + „Načíst znovu“). Schválená kontrola je jen pro čtení.
- Uložení: `_rag-zmeny/<dokument>.json` (+ `<dokument>.zdroj` u nahrané verze, která v úložišti není).
  Indexace ani synchronizace tyto soubory neberou. Index se zatím nemění.
- Export Excel (místa + historie) a Markdown (jen potvrzené změny).
- Odkazy: Dokumenty → ✎ Změny u dokumentu, horní menu chatu.

**Ověřeno**: lokálně s maketou úložiště (bez Azure) – 29 kontrol API (role, 409, schválení, vrácení, export,
nahraná verze, DOCX) a průchod v prohlížeči (detekce → úprava → uložení → odeslání → schválení).
Na LP-SD-001D/2019 detekce najde 11 míst (vč. svislých nadpisů rolí MCI/KOA), na návodu SharePoint 2 anotace.
**Neověřeno**: v Azure (Blob Storage, Entra ID role) a na dalších dokumentech LP.

## 2. Dotazy na změny v chatbotu

> **Stav 3. 12. 2026 večer: A a B jsou hotové** (`rag-app/app/zmeny_rag.py`), ověřeno offline s maketou
> AI Search/OpenAI (25 kontrol). Háčky mimo modul: `azure_clients.py` (pole `is_changes`,
> `changes_approved_at` – do existujícího indexu se doplní při startu), `rag.py` (SELECT, `ingest` → obnova
> záznamu, `retrieve_for_question` → cesta pro otázky na změny, popisek úryvku „schválený přehled změn“,
> citace `changes`, záznam změn se nepočítá mezi úseky a neprochází sousedy/explore), `zmeny_api.py`
> (schválení zapíše, vrácení / nová detekce / smazání odebere). Vypnutí cesty B: `RAG_CHANGES_ROUTE=off`.
>
> Ověřené scénáře: téma („…pojednává o parkovacích stáních“), číslo předpisu, navazující otázka („A co se
> v něm změnilo?“), seznam („Které předpisy se změnily v září?“), dokument bez kontroly / v konceptu /
> ke schválení (model dostane stav, ne neschválené změny), schválená verze ještě nenahraná (čeká, po nahrání
> se doplní sama), přeindexování, vrácení, smazání, běžné otázky jdou běžnou cestou.
> **Neověřeno** v Azure (skutečný hybrid + semantic ranker, kvalita odpovědi modelu) – vyzkoušet po nasazení.

Cílové otázky:

| Otázka | Co je potřeba |
|---|---|
| „Co se změnilo v dokumentu, který pojednává o parkovacích stáních?“ | najít dokument podle tématu → schválené změny |
| „Co je nového ve směrnici S-28/2025?“ | totéž podle čísla předpisu |
| „Které předpisy se změnily v září?“ | seznam schválených změn podle data |
| „Platí ještě lhůta 14 dní na výjimku?“ | běžná odpověď + upozornění, že se lhůta změnila |

### A. Záznam změn jako úsek v indexu (základ, levné)

Při **schválení** se do indexu zapíše jeden úsek navíc – „záznam změn“ (`is_changes = true`, `chunk = -2`,
obdobně jako karta dokumentu `is_card`, `chunk = -1`):

```
Změny v dokumentu Provozní řád parkoviště cestujících (PR-12/2026), verze 3, schváleno 8. 9. 2026 (správce …)
O čem dokument je: parkovací stání, vjezd, platby, … (ze shrnutí a klíčových slov karty)
Shrnutí změn: Doplněna stání pro elektromobily, zrušena lhůta 14 dní …
- [Nové] str. 2, čl. 4.1: „Stání č. 120–140 jsou vyhrazena pro elektromobily.“
- [Změněno] str. 3: „… do 7 dní …“ (kontext: Výjimku povoluje vedoucí na 7 dní.)
- [Zrušeno] str. 3: „14 dní“
```

- Embedding i fulltext obsahují téma dokumentu **a** slova „změny / nové / zrušeno“ → hybridní hledání ho najde
  i bez speciální logiky. Nová pole: `is_changes`, `changes_approved_at` (filtr „změnilo se v září“).
- **Vrátit k úpravám / smazat kontrolu** → úsek se z indexu odstraní; **přeindexování** ho obnoví z `_rag-zmeny/`
  (stejně jako se obnovuje karta z `_rag-meta/`). Neschválené změny se do indexu nikdy nedostanou.
- Úseky obsahu (běžné chunky), které obsahují změněný text, dostanou `changed = true` → u citace v chatu
  štítek „⚑ změněno v poslední verzi“ a model ví, že jde o novou úpravu (řeší otázku na lhůtu 14 dní).

### B. Rozpoznání otázky na změny (přesnost)

Spoléhat jen na vyhledávání nestačí: na „co se změnilo v dokumentu o parkování“ může vyhrát běžný úsek
o parkování. Proto v `retrieve_for_question` krok před vyhledáváním:

1. **Záměr „změny“** – pravidla (změn, změnilo, nového, novinky, aktualiz, oproti minulé / předchozí verzi,
   revize, co přibylo, co bylo zrušeno); u nejistých případů jedno levné volání modelu (stejně jako výklad
   navazující otázky). Odpověď: `{zamer: "zmeny", dokument: "parkovací stání", obdobi: null}`.
2. **Najít dokument** – `search_documents()` nad kartami (už existuje: název, číslo, shrnutí, klíčová slova)
   s dotazem bez slov o změnách („parkovací stání“). Číslo předpisu v otázce → přímý filtr `doc_code`.
   Víc podobně skórujících dokumentů → model je vyjmenuje, nebo se zeptá, který myslí.
3. **Načíst schválený záznam změn** daného dokumentu (filtr `source eq … and is_changes eq true`)
   + karta dokumentu → kontext pro model se speciálním pokynem: shrň změny po typech (nové / změněné /
   zrušené), cituj stránky, nic nepřidávej.
4. **Dokument bez schválených změn** → odpověď to řekne rovnou („Pro Provozní řád parkoviště nemám
   schválený přehled změn; kontrola čeká na schválení / nebyla založena.“) – místo vymýšlení.
5. „Které předpisy se změnily …“ → filtr `is_changes eq true and changes_approved_at ge …` a seznam.

### C. Verze (navazující krok)

Teď je jedna kontrola na dokument. Při schválení archivovat záznam do `_rag-zmeny/archiv/<dokument>/<datum>.json`
a v indexu držet jen poslední schválenou verzi → otázky „co se změnilo v roce 2025“ jdou dohledat
v archivu. Číslo verze z karty dokumentu (`version`).

### D. Ověření

Do sady evaluace (`/evaluace`) přidat otázky typu „Co se změnilo v …“ (podle tématu, podle čísla, dokument
bez změn, seznam za období) s očekávanou odpovědí ze schválené kontroly.

### Doporučené pořadí

1. A – záznam změn v indexu při schválení (+ obnova při přeindexování) – hlavní přínos, malý zásah.
2. B – rozpoznání záměru a cesta „dokument → schválené změny“ – spolehlivá odpověď.
3. `changed` u úseků + štítek v citacích.
4. C, D – verze a evaluace.

Záloha před změnou: `zaloha_2026-12-03_pred_zmenami.tgz`.
