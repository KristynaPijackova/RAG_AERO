# Extrakce PDF s tabulkami a obrázky: Document Intelligence vs. Content Understanding (vs. Docling)

Skripty se společným výstupním formátem:

| Skript | Co dělá | Výstup |
|---|---|---|
| `extrakce_azure.py` | Azure Document Intelligence `prebuilt-layout` (API 2024-11-30) | `out/azure/` |
| `extrakce_cu.py` | Azure Content Understanding `prebuilt-layout` (GA API 2025-11-01) | `out/cu/` |
| `extrakce_cu.py --analyzer prebuilt-documentSearch` | CU s popisy obrázků, diagramy jako Mermaid, grafy jako Chart.js | `out/cu_search/` |
| `extrakce_docling.py` | lokální open-source extrakce (Docling) | `out/docling/` |
| `porovnani.py` | spáruje tabulky všech extraktorů s referencí (DI) a vyrobí `report.html` (výřez z PDF │ DI │ CU │ …) | `out/porovnani/` |

## Document Intelligence vs. Content Understanding – co se liší

| | DI `prebuilt-layout` | CU `prebuilt-layout` | CU `prebuilt-documentSearch` |
|---|---|---|---|
| Tabulky (spany, hlavičky, přes více stran) | ano | ano (stejná struktura `cells`, `rowSpan`/`columnSpan`, `kind`) | ano |
| Obrázky – poloha + výřez PNG | ano (`output=figures`) | ano (`/files/contents/0/figures/{id}`; když chybí, skript vyřízne z PDF podle `source`) | ano |
| Typ obrázku (chart / diagram / …) | ne | ano (`kind`) | ano |
| Popis obrázku textem | ne | ne | **ano** (`description`) |
| Diagram → Mermaid, graf → Chart.js | ne | ne | **ano** (`content`) |
| Zvýraznění / podtržení / přeškrtnutí v PDF | ne | ano (`annotations`) | ano |
| Jazykový model | ne | ne | gpt-4.1-mini + text-embedding-3-large (tokeny navíc) |
| Kde se zpracuje | region prostředku | `processingLocation` (skript: `dataZone` = EU) | totéž + modely jako DataZoneStandard |

Pro RAG je zajímavé hlavně `documentSearch`: diagram, který DI ani Docling do textu nepřevedou, dostane popis
a Mermaid přímo do Markdownu → dá se chunkovat a hledat bez vlastního kroku „popiš obrázek GPT-4o“.

## Ceny (Sweden Central, ceník Azure Retail Prices API, EUR bez DPH, 3. 12. 2026)

| Co | Cena | Za 1 000 stran PDF |
|---|---|---|
| DI `prebuilt-layout` | 9,12 € / 1 000 stran | **9,12 €** |
| CU `prebuilt-layout` (měřič *Document Standard*) | 4,56 € / 1 000 stran | **4,56 €** |
| CU `prebuilt-documentSearch` – extrakce | 4,56 € / 1 000 stran | |
| ↳ kontextualizace (~1 000 tokenů/strana) | 0,91 € / 1 mil. tokenů | ~0,91 € |
| ↳ gpt-4.1-mini DataZone – popisy obrázků (~1 000 vst. + 200 výst. tokenů / obrázek) | 0,40 € vstup, 1,60 € výstup / 1 mil. tokenů | ~0,72 € na 1 000 obrázků |
| ↳ text-embedding-3-large | ~0,13 € / 1 mil. tokenů | ~0,13 € |
| **documentSearch celkem** | | **~6–8 €** (podle počtu obrázků) |
| DOCX / XLSX / HTML v CU (měřič *Minimal*) | 0,009 € / 1 000 stran | ~0,01 € |

Fixní měsíční náklady prostředku: AIServices S0 ani deploymenty modelů (Standard, platba za tokeny) nemají žádný paušál;
platí se private endpoint (~7 €/měsíc + zanedbatelný přenos) a logy v Log Analytics (podle objemu, tady pár centů).
Přesná spotřeba je v `out/cu*/<dokument>/meta.json` → `usage` (stránky, tokeny).

## Prostředek v Azure

DI i CU běží na jednom Foundry (AIServices) prostředku – stejný endpoint `https://<název>.cognitiveservices.azure.com`.
V prostředí LP ho přidá `deploy-docai.ps1` (Bicep `infra/docai.bicep`, v nových prostředích je v `main.bicep`, `deployDocAi`):
jen Entra ID, private endpoint, veřejně jen z IP allowlistu, modely pro documentSearch jako **DataZoneStandard**
(zpracování v EU Data Boundary) a nastavené výchozí mapování modelů CU (`PATCH /contentunderstanding/defaults`).

```powershell
.\deploy-docai.ps1 -SubscriptionId <guid> -ResourceGroup rg-lp-rag -Prefix lp-rag -AllowMyIp -AssignMe
```

Identita, která skripty spouští, potřebuje roli *Cognitive Services User* (platí i pro Ownera).

## Proč Docling

| Knihovna | Licence | Tabulky | Diagramy / obrázky | Poznámka |
|---|---|---|---|---|
| **Docling** (IBM) | **MIT** | **TableFormer** – sloučené buňky, hlavičky | výřez PNG, volitelně klasifikace typu (graf, flowchart…) | nejlepší poměr kvalita / licence; výstup Markdown, HTML, JSON; přímo integrace s LangChain/LlamaIndex |
| Marker | GPL-3 (modely s komerčním omezením) | dobré | výřezy | licence je pro firemní nasazení problém |
| MinerU | AGPL-3 | velmi dobré | výřezy | AGPL, těžší instalace |
| PyMuPDF4LLM | AGPL-3 | heuristické | jen vložené rastry | rychlé, ale bez ML layoutu |
| pdfplumber / Camelot | MIT | jen tabulky s čarami / mezerami | ne | jen na tabulky, ne na layout |
| Unstructured | Apache-2 | přes modely (hi_res) | ano | těžší, sám kvalitou pod Doclingem |

Docling i Azure layout dělají totéž (layout model + rozpoznání struktury tabulek + výřezy obrázků), takže porovnání je férové.
U čitelných PDF Docling bere text přímo z PDF vrstvy (OCR vypnuté) – text bude ve většině případů identický,
rozdíly budou hlavně ve **struktuře tabulek** (spany, hlavičky, tabulky přes více stran) a v tom, **co se pozná jako obrázek / diagram**.

Pozor: Diagramy převádí na text ani jeden z nástrojů (obsah vývojového diagramu nebude v Markdownu). Oba umí diagram vyříznout jako obrázek;
pro RAG je pak potřeba jeho popis (např. GPT-4o / GPT-4.1 přes Azure OpenAI) – samostatný krok, není součástí tohoto srovnání.

## Instalace

```powershell
cd rag-app\eval\pdf_extrakce
python -m venv .venv
.\.venv\Scripts\python -m pip install -r requirements.txt
```

Docling táhne PyTorch (~1 GB na disku, CPU stačí). První běh stáhne modely z Hugging Face (~500 MB).
Bez internetu: `docling-tools models download` na stroji s internetem a pak `--artifacts <složka>`.

## Spuštění

```powershell
.\.venv\Scripts\python extrakce_docling.py C:\cesta\k\pdf --out out
```

```powershell
$env:AZURE_DOCINTEL_ENDPOINT = "https://<nazev>.cognitiveservices.azure.com"
$env:AZURE_CU_ENDPOINT = $env:AZURE_DOCINTEL_ENDPOINT      # stejný AIServices prostředek
.\.venv\Scripts\python extrakce_azure.py C:\cesta\k\pdf --out out
.\.venv\Scripts\python extrakce_cu.py C:\cesta\k\pdf --out out
.\.venv\Scripts\python extrakce_cu.py C:\cesta\k\pdf --out out --analyzer prebuilt-documentSearch
```

(bez `AZURE_DOCINTEL_KEY` / `AZURE_CU_KEY` se přihlásí přes `az login`; `AZURE_CU_PROCESSING_LOCATION` = `dataZone` výchozí, `geography`, `global`)

```powershell
.\.venv\Scripts\python porovnani.py --out out                       # všechny nalezené, reference = DI
.\.venv\Scripts\python porovnani.py --out out --engines azure cu    # jen DI vs. CU layout
```

Pak otevřít `out\porovnani\report.html`.

Užitečné přepínače Doclingu: `--rychle` (TableFormer FAST), `--klasifikace-obrazku` (typ diagramu u obrázků), `--ocr` (kdyby byl některý dokument sken), `--dpi 200` (ostřejší výřezy).

## Výstup

```
out/
  docling/<dokument>/  document.md, document_s_obrazky.md, tables.json, figures.json, tables/*.png, figures/*.png, meta.json, raw.json
  azure/<dokument>/    document.md, tables.json, figures.json, tables/*.png, figures/*.png, meta.json, raw.json
  cu/<dokument>/       totéž; figures.json má navíc label (chart/mermaid/…), description, content (Mermaid / Chart.js)
  cu_search/<dokument>/
  porovnani/           report.html, report.md, tabulky.csv, obrazky.csv
```

## Jak číst výsledky

- **F1 buněk** – shoda textů buněk bez ohledu na pořadí. Nízké číslo = jiné rozdělení textu do buněk (slité řádky, rozdělené buňky).
- **Shoda pozic** – podíl stejných buněk na stejném místě; počítá se jen při stejném tvaru tabulky. Ukazuje rozdíly ve spanech a hlavičkách.
- **Tabulka jen v jednom** – typicky tabulka přes 2 strany (každý nástroj ji může rozdělit jinak – sloupec „strany“ v `tabulky.csv`), nebo layout / formulář, který jeden z nástrojů prohlásil za tabulku.
- **Shoda textu** – F1 nad slovy celého dokumentu. U čitelných PDF by měla být > 95 %; menší hodnota ukazuje na vynechané bloky (záhlaví, popisky v diagramech).
- **Obrázky po stranách** – tabulka v reportu; žlutý řádek = extraktory našly na straně jiný počet obrázků
  (typicky logo / ikona navíc, nebo diagram rozdělený na víc kusů). U CU se dá rozkliknout popis a Mermaid.
- `meta.json` u CU obsahuje `usage` (stránky, tokeny) – podklad pro odhad ceny.
- Shoda ≠ správnost: kdo má pravdu, ukáže sloupec *Výřez z PDF* v `report.html`. Pro objektivní číslo stačí ručně opravit pár tabulek (`tables.json` jednoho z nástrojů) a porovnat oba proti ní (`--engines reference azure cu`).
