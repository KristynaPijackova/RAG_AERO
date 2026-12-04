# Technický průvodce: chunking, vyhledávání, evaluace

Podklad pro technické části workshopu. Ke každé technice: co dělá, kdy ji použít, jak ji zapnout
(frontend / skript / env) a odkaz na Microsoft Learn. Kód je okomentovaný, místa k ladění jsou
označená `# WORKSHOP:`.

Pracovní postup pro každou změnu: **změnit jednu věc → přeindexovat (jen u chunkingu) → evaluace → zapsat**.

```
dokument ─► extrakce ─► chunking ─► obohacení ─► embedding ─► index (AI Search)
            cu.py        chunkers.py  chunkers.enrich  azure_clients  rag.index_chunks

otázka ─► přeformulování ─► vyhledávání ─► práh / parent ─► prompt ─► odpověď ─► evaluace
          rag.rewrite_query  rag.search      rag.build_messages   prompts/system.md   eval/run_eval.py
```

📖 Celá série „Design and develop a RAG solution“:
https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-solution-design-and-evaluation-guide

---

## 1. Extrakce textu (`app/chunking.py`, `app/cu.py`, `app/docintel.py`)

| Režim (`RAG_EXTRACTOR`) | Co dělá | Kdy |
|---|---|---|
| `basic` | pypdf (PDF), python-docx (DOCX vč. tabulek, nadpisy → `#`) | textové dokumenty, zdarma |
| `auto` (výchozí) | `basic`; sken (PDF bez textové vrstvy) a obrázky → Content Understanding (není-li nastavený, Document Intelligence) | smíšený obsah |
| `cu` | PDF, DOCX a obrázky přes Content Understanding `prebuilt-layout` → Markdown | složité tabulky, nadpisy v PDF, skeny – **doporučeno** |
| `docintel` | totéž přes Document Intelligence Layout (původní varianta, ponechaná pro srovnání) | – |

**Proč CU místo DI** (porovnání na 13 dokumentech vč. směrnice LP, `eval/pdf_extrakce/Verdikt_DI_vs_CU.md`):
DI rozbil matici RACI ve směrnici LP (role ve špatných sloupcích) a šipky ↑/↓ přepsal na „1 … v“; CU tabulky
převedl správně a stojí polovinu (4,56 € vs. 9,12 € / 1 000 stran, DOCX ~0,01 €). Zpracování v EU
(`processingLocation=dataZone`).

Úpravy výstupu CU v `app/cu.py`:
- strany se dělí podle `pages[].spans`, ne podle `<!-- PageBreak -->` (CU značku vynechá, když tabulka přetéká
  přes stranu); tabulka přes dvě strany zůstane celá na straně, kde začíná → citace ukazují správnou stranu,
- záhlaví, zápatí a čísla stran (`<!-- PageHeader: … -->`) pryč, obrázky `![text](figures/…)` → jen jejich
  text (loga a ikony bez textu zmizí).

Prostředek: Foundry (AIServices) `infra/modules/docai.bicep` – jeden endpoint pro CU i DI, private endpoint,
jen Entra ID. Nasazení `./deploy-docai.ps1` (nastaví i env Container App `AZURE_CU_ENDPOINT` a
`AZURE_DOCINTEL_ENDPOINT`). Identita aplikace má roli „Cognitive Services Content Understanding Reader“ (+ „User“
pro DI). Bez endpointu aplikace funguje jako dřív (`basic`).

📖 CU prebuilt analyzátory: https://learn.microsoft.com/azure/ai-services/content-understanding/concepts/prebuilt-analyzers
📖 CU Markdown: https://learn.microsoft.com/azure/ai-services/content-understanding/document/markdown

📖 Layout model: https://learn.microsoft.com/azure/ai-services/document-intelligence/prebuilt/layout
📖 Markdown výstup: https://learn.microsoft.com/azure/ai-services/document-intelligence/concept/markdown-elements
📖 RAG s Document Intelligence: https://learn.microsoft.com/azure/ai-services/document-intelligence/concept/retrieval-augmented-generation

## 2. Chunking (`app/chunkers.py`)

Všechny strategie jsou v registru `STRATEGIES`. Frontend je nabízí v panelu *Chunking* a skripty
přes `--strategy`.

| Strategie | Jak dělí | Jednotka | Kdy použít |
|---|---|---|---|
| `fixed` | pevná délka, řez na konci věty/odstavce | znaky | univerzální, záloha pro text bez struktury |
| `tokens` | přesný počet tokenů (tiktoken), konec na celém slově | **tokeny** | hlídání limitů modelu a ceny; MS doporučuje začít s 512 / 128 |
| `sentences` | skládá celé věty (české zkratky, data, tituly) | znaky | souvislý text, nechceme useknuté věty |
| `recursive` | odstavec → řádek → věta → čárka → slovo | znaky | smíšené dokumenty (odstavce + odrážky) |
| `headings` | sekce pod nadpisy, krátké slučuje, dlouhé dělí | znaky | směrnice, manuály, předpisy |
| `semantic` | řez při změně tématu (embedding vět, percentil skoků) | znaky | dlouhý text bez nadpisů; **volá embeddingy** |
| `parent_child` | hledá malé úseky, modelu pošle celou sekci | znaky | přesné vyhledání + kontext (výjimky, podmínky) |
| **`structure`** | článek / § / 1.1.1 / příloha podle číslování v textu; kroky, odrážky a tabulky se nedělí | znaky | **směrnice, předpisy, návody – i PDF bez stylů** |
| **`structure_parent`** | malé úseky článku (600 zn.), modelu pošle celý článek | znaky | **výchozí** – pravidlo + výjimky, postupy; dokument bez článků se dělí po odstavcích, rodič = okno ≤ 6000 zn. kolem úseku |
| `hierarchical` | indexuje celé články i malé úseky | znaky | mix přehledových a detailních otázek |
| `propositions` | LLM rozepíše článek na samostatná pravidla | znaky | hutné předpisy; nejdražší indexace (**chat model**) |

Jak strategie porovnat (bez zápisu do indexu):

```powershell
./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob smernice.docx --compare            # počty, délky, tokeny všech strategií
# Totéž v prohlížeči i s texty úseků vedle sebe, mapou řezů a hledáním textu: stránka /chunking
./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob smernice.docx --strategy sentences --size 1200 --full -n 3
```

**Benchmark proti pevné délce** (lokálně, bez Azure, pár sekund): `python -m eval.chunk_benchmark --format pdf`.
Na korpusu směrnic a návodů (`eval/benchmark/`) má `structure` + sledování odkazů 100 % úplných odpovědí
při třetinovém kontextu oproti `fixed-2000`. Podrobně: `../Benchmark_chunkingu.md`. Ostré měření na Azure:
`eval/sweep_struktura.json` (viz kapitola 6).

Na co se dívat: úseky by měly dávat smysl samy o sobě, nekončit uprostřed věty ani tabulky
a nebýt tak dlouhé, aby v nich byla tři různá témata. Typický rozsah je 300–1 000 tokenů.

Parametry: `RAG_CHUNK_STRATEGY` (`structure_parent`; se sledováním odkazů `RAG_EXPAND_REFS=true`), `RAG_CHUNK_CHARS` (2000; u `structure_parent` max. 600), `RAG_CHUNK_OVERLAP` (300),
`RAG_CHUNK_TOKENS` (512), `RAG_CHUNK_TOKEN_OVERLAP` (128), `RAG_SEMANTIC_PERCENTILE` (90),
`RAG_SEMANTIC_MAX_SENTENCES` (1500), `RAG_PARENT_MAX_CHARS` (6000), `RAG_STRUCTURE_OVERLAP` (200),
`RAG_STRIP_REPEATED` (true).

**Čištění PDF před chunkingem** (`clean_pages` v `app/chunking.py`, platí pro všechny strategie):
řádky, které se opakují na ≥ 60 % stran (hlavička s adresou, IČO, „Dokument je neřízený“, „Str. 3 z 7“),
zůstanou jen při prvním výskytu; řádky obsahu s tečkami („IV Předmět ........ 5“) se vynechají.
Bez toho tvořila hlavička u LP směrnice třetinu úseků a „DIČ CZ…“ se chytalo jako nadpis.

**Překryv (overlap) – kdy dává smysl:**

| Strategie | Překryv | Proč |
|---|---|---|
| pevná délka, tokeny, věty | ano, 10–15 % (300 / 2000) | řez je „náhodný“, fakt na hranici by se rozdělil |
| podle článků | jen uvnitř dlouhého článku (výchozí 200 znaků = poslední celé věty) | mezi články ne: článek je samostatný celek a každý úsek má nadpis |
| články + celý článek | malý (100) | model stejně dostane celý článek; překryv jen pomůže vyhledat úsek na hranici |
| sémanticky, tvrzení od LLM | ne | řez je na změně tématu / každé tvrzení je samostatné |

Překryv začíná vždy na začátku věty nebo slova, ne v půlce slova.

📖 Přístupy k chunkingu a kdy který: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase
📖 Velikost a překryv v AI Search: https://learn.microsoft.com/azure/search/vector-search-how-to-chunk-documents

## 3. Obohacení úseků (`chunkers.enrich`)

Text, který se přidá k úseku před embeddingem. Ukládá se do pole `context` a prohledává se i fulltextem.

| `RAG_ENRICH` | Co přidá | Cena |
|---|---|---|
| `none` | nic | 0 |
| `title` (výchozí) | „název dokumentu › nadpis › podnadpis“ | 0 |
| `llm` | 1–2 věty od modelu: kam úsek patří („contextual retrieval“) | 1 volání chatu na úsek |

`llm` pomáhá úsekům typu „Lhůta je 30 dní.“, které bez kontextu nic neříkají.
Nad `RAG_ENRICH_MAX_CHUNKS` úseků se automaticky použije jen `title`.

📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-enrichment-phase

### 3a. Karta dokumentu z úvodní strany (`app/doc_meta.py`)

Údaje z titulní strany směrnice (číslo, úplný název, účel / o čem dokument je, rozsah platnosti, garant,
schvalovatel, účinnost, verze, co ruší, klíčová slova) se vytáhnou jednou za dokument a použijí se:

- **pole v indexu u každého úseku**: `doc_code`, `doc_owner`, `doc_keywords`, `valid_from` – filtry
  (`--filter "doc_owner eq '…'"`, `valid_from ge 2025-01-01T00:00:00Z`), fazety, fulltext podle čísla předpisu,
- **karta dokumentu** = jeden úsek navíc (`is_card eq true`, chunk −1) s textem shrnutí – najde se na otázky
  „která směrnice řeší…“; stránka /dokumenty a `GET /api/documents/search?q=` prohledávají jen karty,
- **název z titulní strany** místo názvu souboru a číslo předpisu v kontextu úseků i v hlavičce úryvku pro model.

| `RAG_DOC_META` | Co dělá | Cena |
|---|---|---|
| `none` | nic (chování jako dřív) | 0 |
| `rules` | regulární výrazy („Číslo směrnice:“, „Garant:“, „Účinnost“, „Účel“, „Rozsah platnosti“) | 0 |
| `llm` (výchozí) | model vyplní kartu z prvních `RAG_DOC_META_CHARS` (6000) znaků, pravidla mu dají nápovědu a jsou záloha | 1 volání chatu na dokument |

Karta se ukládá do `_rag-meta/<soubor>.json` v kontejneru dokumentů (s otiskem obsahu) – přeindexování model
znovu nevolá. Ruční oprava (stránka Dokumenty → ⓘ Karta → Uložit, `PUT /api/documents/{název}/meta`) má
přednost a přežije přeindexování. Dokumentům zaindexovaným před zavedením karty ji doplní tlačítko
„Doplnit karty dokumentů“ nebo `python -m scripts.doc_meta --refresh` (bez nového chunkingu; nový název a číslo
v kontextu úseků se do embeddingů dostanou až přeindexováním). `RAG_DOC_CARD=false` vypne úsek karty
(pole zůstanou). Vyzkoušení na souboru bez Azure: `python -m scripts.doc_meta smernice.pdf --mode rules --card`.

**Zkratky** jsou součást karty. Bere se oddíl „Zkratky / Pojmy a zkratky / Seznam použitých zkratek“ v prvních
`RAG_ABBR_CHARS` (20 000) znacích (řádky „SeMS Security Management System“, „OJ – organizační jednotka“, tabulka
z DOCX „ICAO | …“) a definice v závorce kdekoli v textu („bezpečnost a ochrana zdraví při práci (BOZP)“ – iniciály
slov musí sedět na zkratku). V režimu `llm` pravidla oddíl jen najdou a model ho dostane celý (od nadpisu po další
nadpis, max. `RAG_ABBR_LLM_CHARS` = 12 000 znaků) navíc k úvodní části – přečte i tabulku, kterou PDF rozházelo
(sloupce pod sebou). Jeho seznam pak má přednost, pravidla doplní, co vynechal. Ze všech karet vznikne
slovník (`GET /api/abbreviations`, `python -m scripts.doc_meta --abbr [filtr]`); stejná zkratka může mít v různých
dokumentech různý význam. Použití (každé jde vypnout):

| Proměnná | Co dělá |
|---|---|
| `RAG_ABBR_EXPAND` | k dotazu připíše význam zkratek („SeMS“ → „SeMS (SeMS = Security Management System)“) a k plnému znění zkratku – fulltext najde úsek, ať je v něm zkratka, nebo plné znění; bez volání modelu |
| `RAG_ABBR_CONTEXT` | při indexaci přidá do kontextu úseku význam zkratek, které úsek používá (max. 8, jen z oddílu téhož dokumentu) – projeví se po přeindexování |
| `RAG_ABBR_PROMPT` | model dostane pod úryvky seznam v nich použitých zkratek s významem (z dokumentu úryvku) |

Zkratky jde opravit a doplnit ručně v kartě dokumentu (řádky `ZKRATKA = význam`); ruční význam má přednost.

### 3b. Strojová čitelnost předpisů – zpětná vazba autorům (`app/citelnost.py`, stránka `/citelnost`)

Kvalita odpovědí nezávisí jen na chunkingu a vyhledávání, ale i na tom, jak je předpis napsaný. Stránka
**Čitelnost předpisů** dává autorovi předpisu konkrétní zpětnou vazbu, jak dokument upravit, aby s ním AI
(i člověk) pracovala spolehlivě. Dokument jde vybrat z úložiště, nebo nahrát rozpracovanou verzi – **nic se
neukládá ani nezapisuje do indexu**. Smí obě role (Admin i Uživatel). Ze stránky Dokumenty vede na kontrolu
tlačítko 🧾 Čitelnost (`/citelnost?file=<název>` kontrolu rovnou spustí).

Hodnotí se **text, který uvidí indexace**, a stejné rozpoznání osnovy (`chunkers.parse_structure`), takže autor
vidí, co z dokumentu opravdu „vidí“ AI. Zdroj textu se volí na stránce (pole *Z čeho číst text*, parametr `extractor`):

| Zdroj | Co se hodnotí |
|---|---|
| `auto` (výchozí) | uložený Markdown `_rag-md/<název>.md`, když existuje, jinak výchozí extrakce aplikace (`RAG_EXTRACTOR`) |
| `stored` | jen uložený Markdown (chyba, když není) |
| `basic` | pypdf / python-docx – zdarma, z PDF bez nadpisů a tabulek |
| `cu` | Content Understanding `prebuilt-layout` → Markdown (jen s `AZURE_CU_ENDPOINT`; placené po stranách, výsledek se neukládá) |
| `docintel` | Document Intelligence `prebuilt-layout` → Markdown (jen s `AZURE_DOCINTEL_ENDPOINT`; placené po stranách, výsledek se neukládá) |

**Originál se nikdy nepřepisuje.** Markdown z převodu (DI / CU) leží zvlášť jako `_rag-md/<název>.md`
(stejně jako karty v `_rag-meta/`); kontrola ho jen čte. Když vedle leží `_rag-md/<název>.json` s otiskem
originálu (`{"sha": "<sha1 originálu>", "engine": "docintel|cu"}`), kontrola pozná, že Markdown patří ke starší
verzi originálu. Převod a ukládání do `_rag-md/` (a to, aby ho synchronizace přeskakovala a indexace použila
místo extrakce) řeší převod dokumentů, ne tato stránka. Stránka ukazuje i **text tak, jak ho vidí AI**
(rozbalovací náhled pod výsledky).

Pro Markdown z DI / CU (nebo nahraný `.md`) jsou navíc kontroly toho, co po převodu zbylo: HTML tabulky se
sloučenými buňkami (`rowspan`/`colspan`), bez záhlaví (`<th>`), vnořené a široké; obrázky (`<figure>`, `![]()`),
ze kterých nezbyl text, jen útržky popisků, nebo které popsal model (CU `documentSearch` – popis, Mermaid);
přeskočené úrovně nadpisů; číslo / verze / účinnost jen v `<!-- PageHeader -->` / `<!-- PageFooter -->`.
Když stejnou věc našla kontrola originálu DOCX, má přednost (je přesnější).

Kontrola má dvě části:

1. **Posudek jazykovým modelem** (hlavní výstup, 1 volání chat modelu na dokument, obvykle 30–90 s).
   Model dostane rozpoznanou osnovu, nálezy pravidel a text dokumentu (prvních `RAG_READABILITY_CHARS`
   = 60 000 znaků) a vrátí:
   - shrnutí, hodnocení 1–5 a silné stránky,
   - doporučení podle oblasti (struktura a členění, tabulky a výčty, odkazy, pojmy a zkratky, jednoznačnost
     pravidel, úvodní strana a platnost) – s prioritou, umístěním, citací, zdůvodněním a **ukázkou úpravy**
     (přepsaný text, přestavěná tabulka v Markdownu, nový nadpis; chybějící údaje jako `[doplnit]`).
     U citace stránka ukáže ✓, když se v textu opravdu našla, jinak ⚠ (model ji mohl přeformulovat),
   - **navrženou osnovu** vedle osnovy, kterou teď rozpozná dělení na úseky,
   - otázky, na které dokument neodpovídá jednoznačně (zaměstnanec by dostal nejistou odpověď).
2. **Rychlá kontrola pravidly** (zdarma, bez modelu, skóre 0–100) – mimo jiné:

   | Oblast | Co se hledá |
   |---|---|
   | Text a extrakce | PDF bez textové vrstvy (sken), strany bez textu, dělení slov na konci řádků, nečitelné znaky, text v textových polích DOCX |
   | Úvodní strana | chybí číslo, název, účinnost, účel, rozsah, garant, schválil, verze (`doc_meta.extract_rules`); není uvedeno, co předpis ruší; údaje jen v záhlaví/zápatí stránky (indexace je nečte) |
   | Struktura | nadpisy bez stylu Nadpis (jen tučně), dokument bez rozpoznaných článků, dlouhé části bez členění, díry v číslování článků, stejně pojmenované nadpisy, odkazy na čl./§/přílohu, která v dokumentu není |
   | Jazyk | „viz výše / níže uvedený“, části začínající „Tento / Tato…“, zkratky bez vysvětlení, věty nad 50 slov, relativní data („letos“, „v současné době“), neurčité formulace („zpravidla“, „příslušný vedoucí“, „apod.“) |
   | Tabulky a obrázky | sloučené buňky, vnořené a velmi široké tabulky, obrázky bez alternativního textu |
   | Formát | PDF bez tagů, nepřijaté revize (sledované změny) |

   Nálezy pravidel dostane model jako podklad. Pravidla se mohou splést – jsou to upozornění, ne verdikt.

**Úprava pokynů pro model.** Na stránce je vidět celý systémový prompt (rozbalovací „Pokyny pro model“) a jde ho
upravit; vedle je pole **Doplňující kontext** (např. cílový čtenář, typ dokumentu, interní konvence a zkratky).
Úpravy platí jen pro kontroly v daném prohlížeči (localStorage), na server se posílají jen s požadavkem a nikam
se neukládají. Systémový prompt se skládá ze tří částí: pokyny (výchozí `citelnost.LLM_PROMPT`, nebo upravené
uživatelem, max. 20 000 znaků) + doplňující kontext (max. 8 000 znaků) + pevný formát odpovědi
(`citelnost.OUTPUT_FORMAT`, JSON – upravit nejde, podle něj se odpověď zobrazuje). Uživatelská zpráva obsahuje
osnovu, nálezy pravidel a text dokumentu.

Výsledek jde stáhnout jako Markdown (⇩ Stáhnout zprávu) a poslat autorovi. Do logu se zapisuje řádek
`CITELNOST` (soubor, skóre, zdroj textu, zda byl použit model / upravený prompt / kontext) – bez textu dokumentu a promptu.

| Kde | Co |
|---|---|
| `GET /citelnost` | stránka |
| `POST /api/citelnost` | formulář: `blob` (název v úložišti) nebo `file`; `llm` (výchozí `true`, `false` = jen pravidla); `extractor` (výchozí `auto`); volitelně `prompt`, `context` |
| `GET /api/citelnost/prompt` | výchozí pokyny, pevný formát odpovědi a dostupné zdroje textu |
| `RAG_READABILITY_CHARS` | kolik znaků textu dostane model (výchozí 60 000) |

Lokálně bez Azure (jen pravidla):

```python
from app import citelnost
r = citelnost.analyze("smernice.docx", open("smernice.docx", "rb").read(), llm=False)
r["score"], [f["title"] for f in r["findings"]]
```

**Neověřeno** proti skutečnému Azure OpenAI – pokyny pro model je potřeba vyladit na skutečných předpisech.

📖 Příprava dokumentů pro RAG: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-preparation-phase
📖 Přístupné PDF z Wordu (tagy, alternativní text):
https://support.microsoft.com/office/create-accessible-pdfs-064625e0-56ea-4e16-ad71-3aa33bb4b7ed

## 4. Vyhledávání (`app/rag.py`)

| Parametr | Frontend | Skript | Env | Co dělá |
|---|---|---|---|---|
| režim | Režim | `--mode` | `RAG_SEARCH_MODE` | keyword / vector / hybrid / hybrid_semantic |
| počet úryvků | Počet úryvků | `--top-k` | `RAG_TOP_K` | kolik úryvků dostane model |
| váha vektoru | Pokročilé → Váha vektoru | `--vector-weight` | `RAG_VECTOR_WEIGHT` | vliv vektorové části v RRF (1 = rovnocenné) |
| práh rerankeru | Pokročilé → Min. skóre | `--min-score` | `RAG_MIN_RERANKER_SCORE` | zahodí úryvky se skóre 0–4 pod prahem |
| přeformulování | Pokročilé → Přeformulovat | `--rewrite` | `RAG_QUERY_REWRITE` | off / llm / multi (viz níže) |
| klíčová slova | Pokročilé → Upravit dotaz na klíčová slova | – | `RAG_QUERY_OPTIMIZE` | u každé otázky (i nenavazující) model upraví dotaz pro fulltext: překlepy, zkratky, úřední výrazy; vektor a reranker čtou celou otázku. Prompt „optimize“ na /prompty |
| filtr | Typ dokumentu | `--doc-type`, `--filter` | – | OData filtr (typ, datum) |
| jeden dokument | 🔎 u zdroje nebo v seznamu dokumentů | `--source` | – | další otázky jen v jedné směrnici (`source eq '…'`), zruší se ✕ |
| kontrola odpovědi | Pokročilé → Kontrola odpovědi (ne / označit / opravit) | `--check flag\|fix` (ask, run_eval) | `RAG_ANSWER_CHECK` | po vygenerování ověří citace [n] a tvrzení proti úryvkům; `fix` tvrzení bez opory odstraní/opraví; 1–2 volání modelu navíc |
| platnost předpisů | – (varování pod odpovědí, štítek na /dokumenty) | – | `RAG_SUPERSEDED` (`warn` \| `hide` \| `off`), `RAG_VALIDITY_TTL` | z karet dokumentů (`app/validity.py`): „nahrazuje / ruší“, řada revizí (`LP-SD-001D` → `001E`), účinnost v budoucnu. `warn` = model i uživatel vidí „⚠ NAHRAZENO předpisem …“; `hide` = nahrazené se nevyhledávají (kromě dotazu na jeden dokument). Bez volání modelu |
| návrhy navazujících otázek | Nastavení → Navrhovat navazující otázky | – | `RAG_FOLLOWUPS` (počet, 0 = vypnuto), `RAG_FOLLOWUPS_CHARS`, `RAG_FOLLOWUPS_TIMEOUT` | malý model z otázky a nalezených úryvků navrhne otázky, na které úryvky odpovídají; tlačítka pod odpovědí. Běží souběžně s odpovědí; 1 volání malého modelu, evaluace ho nevolá |
| graf vazeb mezi předpisy | stránka /vazby | `/api/graph`, `/api/graph/impact?doc=` | `RAG_GRAPH_TTL` (s, výchozí 600) | odkazy na jiné předpisy (kódy v textu), formuláře, přílohy (seznam příloh, „Příloha č. N k …“, název souboru, ručně – `_rag-meta/vazby.json`), co ovlivní změna předpisu, odkazy na nahrazené / chybějící předpisy. Bez volání modelu, z úseků v indexu |
| dotaz na předpis i s přílohami | „Ptát se dál jen v tomto dokumentu“ | `source` | `RAG_SOURCE_ATTACHMENTS` (1/0) | filtr `source` zahrne i přílohy dokumentu a jeho rodiče podle grafu vazeb (`search.in`); dokud se graf nepostaví, jen dokument sám |
| úryvky z příloh k výsledkům | – | – | `RAG_EXPAND_ATTACHMENTS` (počet, 0 = vypnuto, výchozí 2) | výsledek, který zmiňuje přílohu, a jeho předpis má přílohy jako samostatné soubory → 1 dotaz navíc do příloh, nejlepší úryvky na konec (v citaci „dohledáno: příloha předpisu …“) |
| vazby v kontextu modelu | – | – | `RAG_GRAPH_CONTEXT` (1/0) | k prvnímu úryvku každého dokumentu řádek „(vazby dokumentu: přílohy …; je přílohou …; odkazuje na neplatné / chybějící …)“ – model pak řekne, ve které příloze odpověď hledat. Graf jen z paměti: chybí-li nebo je starší než `RAG_GRAPH_TTL`, přepočítá se na pozadí |
| LLM rerank | Pokročilé → Přeřadit výsledky jazykovým modelem | `--llm-rerank` | `RAG_LLM_RERANK`, `RAG_LLM_RERANK_CANDIDATES`, `RAG_LLM_RERANK_MIN` | 15 kandidátů → chat model 0–3 → top k; vyřadí nesouvisející; 1 volání modelu navíc |
| Průchod celým dokumentem | Pokročilé → Jeden dokument: projít ho celý (platí při 🔎 hledání v jednom dokumentu) | – | `RAG_DOC_SCAN` (auto/off), `RAG_DOC_SCAN_BATCH_TOKENS`, `RAG_DOC_SCAN_MAX_CALLS`, `RAG_DOC_SCAN_MIN_SCORE`, `RAG_DOC_SCAN_ANSWER_TOKENS` | místo vyhledávání se načtou všechny úseky dokumentu; vejdou-li se do `MAX_CALLS` dávek po `BATCH_TOKENS`, chat model v každé dávce (paralelně) označí relevantní úseky 0–3 s výtahem; úseky se skóre ≥ min. (nejlepší napřed, do `ANSWER_TOKENS`) dostane odpovídající model v pořadí dokumentu. Jinak běžné vyhledávání s filtrem. Cena: 1 volání na dávku (~100k tokenů) |
| sousední úseky | Pokročilé → Sousední úseky | `--neighbors 1` | `RAG_NEIGHBORS`, `RAG_NEIGHBORS_TOP` | k prvním 3 výsledkům ±N sousedních úseků; pomáhá pevné délce a větám (postup uříznutý na hranici), u `structure*` ne |
| hloubka hledání | přepínač ⚡ Rychlé / 🔬 Důkladné pod polem pro otázku | `--depth fast\|thorough` | `RAG_DEPTH` (výchozí thorough), `RAG_FAST_EXPLORE` | předvolba: fast = bez smyček a volání modelu navíc (dohledání okolí jen `cut`, jeden dokument se neprochází celý); thorough = `RAG_EXPLORE` (llm) + `RAG_DOC_SCAN` (auto). Výslovně nastavené „Dohledat okolí“ / „Jeden dokument: projít celý“ mají přednost |
| dohledání okolí | Pokročilé → Dohledat okolí (ne / jen useknuté / model posoudí) | `--explore` | `RAG_EXPLORE` (off/cut/llm), `RAG_EXPLORE_TOP`, `_MAX_STEPS`, `_MAX_EXTRA`, `_ROUNDS`, `_MAX_DOCS`, `_SCAN_CALLS` | cut: úsek, který vypadá useknutý (dvojtečka, čárka, předložka na konci, začátek malým písmenem), doplní o další/předchozí úsek, dokud je i ten useknutý. llm: navíc model posoudí, jestli úryvky stačí – useknutá odpověď → sousední úseky; správný dokument, ale jiná věc (SEVER místo JIH) → dohledání v tomtéž dokumentu (malý celý průchodem, jinak hledáním). Až 2 kola, 1 volání modelu na kolo. Na rozdíl od „sousední úseky“ přidává jen tam, kde je důvod |
| rodič | – | – | `RAG_USE_PARENT` | u parent_child poslat celou sekci |
| sledování odkazů | Pokročilé → Dohledat odkazované články | `--expand-refs` | `RAG_EXPAND_REFS` | „podle § 6“, „viz článek 8“ → přidá odkazovanou část téže směrnice (s `structure*`) |

**Režimy**: `keyword` je dobrý na přesná slova, čísla a kódy. `vector` najde význam i v jiné formulaci.
`hybrid` kombinuje obojí přes RRF. `hybrid_semantic` nad tím pustí reranker, což v testech Microsoftu
dává nejlepší výsledky.

**Skóre**: BM25 nemá horní mez, vektor má 0,33–1, RRF dává malá čísla a reranker 0–4,
kde 4 znamená, že úryvek odpovídá úplně. Práh se proto nastavuje jen na reranker. Rozumný začátek
je 1,5–2, ale příliš přísný práh může model nechat bez úryvků.

**Přeformulování dotazu**:
- `off`: k navazující otázce se přilepí předchozí otázka (levné, hrubé),
- `llm`: model z konverzace udělá samostatný dotaz („A kdo ho zastupuje?“ → „Kdo zastupuje vedoucího provozu?“),
- `multi`: model vytvoří víc formulací (synonyma, úřední i hovorové), každá se vyhledá a výsledky se
  sloučí přes RRF (`rag.fuse_rrf`). Pomáhá u otázek, které se ptají jinými slovy, než jsou v dokumentech.

```powershell
./rag.ps1 -ResourceGroup rg-lp-rag search "Kdo schvaluje výjimky?" --compare                   # všechny režimy vedle sebe
./rag.ps1 -ResourceGroup rg-lp-rag search "A kdo ho zastupuje?" --rewrite multi                # ukáže vygenerované dotazy
./rag.ps1 -ResourceGroup rg-lp-rag ask "Kdo schvaluje výjimky?" --min-score 2 --debug          # prompt, který dostal model
```

📖 Fáze vyhledávání (hybrid, rerank, multi-query): https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval
📖 Hybrid a RRF, rozsahy skóre: https://learn.microsoft.com/azure/search/hybrid-search-ranking
📖 Váha vektoru: https://learn.microsoft.com/azure/search/vector-search-how-to-query#vector-weighting
📖 Semantic ranker (skóre 0–4): https://learn.microsoft.com/azure/search/semantic-search-overview
📖 Ladění relevance vektorů: https://learn.microsoft.com/azure/search/vector-search-ranking
📖 Query rewrite na straně AI Search (preview): https://learn.microsoft.com/azure/search/semantic-how-to-query-rewrite

## 5. Prompt (`app/prompts/system.md`)

Prompt se čte při každém dotazu. Ze skriptů na notebooku se dá zkoušet bez nasazení: uložit upravenou kopii
(např. `C:\data\system.md`) a před spuštěním `./rag.ps1` nastavit `$env:RAG_PROMPT_FILE = 'C:\data\system.md'`.
Nízká groundedness znamená, že pokyn „jen z úryvků“ je potřeba zpřísnit. Nízká úplnost znamená,
že modelu chybí pokyn odpovědět na všechny části otázky.

📖 https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-prompt-engineering

## 6. Evaluace (`eval/`)

| Nástroj | Co dělá | Cena |
|---|---|---|
| `./rag.ps1 -ResourceGroup rg-lp-rag eval --retrieval-only` | hit@k a MRR: našlo vyhledávání správný dokument a na kolikátém místě | jen embeddingy |
| `./rag.ps1 -ResourceGroup rg-lp-rag eval` | + správnost (LLM-as-judge), groundedness 1–5, platnost citací | ~3 volání chatu na otázku |
| `./rag.ps1 -ResourceGroup rg-lp-rag sweep C:\data\sweep.json` | všechny kombinace chunkingu × vyhledávání, tabulka seřazená podle výsledku | přeindexování × běhy |
| `./rag.ps1 -ResourceGroup rg-lp-rag genq -n 20` | syntetické otázky z dokumentů (zdroj známý) | 1 volání na otázku |
| `python -m eval.chunk_benchmark` | lokální srovnání strategií chunkingu (BM25, úplnost faktů, cena kontextu) | 0 – bez Azure |
| `./rag.ps1 -ResourceGroup rg-lp-rag sweep eval/sweep_struktura.json --docs …` | totéž na Azure (hybrid + reranker) v odděleném indexu | embeddingy |
| `eval/azure_ai_eval.py` | oficiální evaluátory Azure AI Evaluation SDK nad `--jsonl` | volitelné, `pip install azure-ai-evaluation` |

Jak číst výsledky:

| Stav | Kde je problém | Co zkusit |
|---|---|---|
| zdroj nenalezen (nízký hit@k / MRR) | vyhledávání | chunking, režim, top_k, obohacení, rewrite multi |
| zdroj nalezen, odpověď špatně | generování | prompt, víc úryvků, parent_child |
| nízká groundedness | model si vymýšlí | zpřísnit prompt, práh rerankeru |
| neplatné citace | model čísluje mimo úryvky | prompt (formát citací) |

LLM-as-judge mírně kolísá, takže rozdíl ±1 otázky je šum. Sweep spouštějte nejdřív s
`"retrieval_only": true`, je rychlý a levný. Po sweepu zůstane index postavený poslední variantou,
pokud konfigurace nemá `restore`. Nespouštějte ho během dema.

```powershell
./rag.ps1 -ResourceGroup rg-lp-rag genq -n 20 --out C:\data\q_synt.csv                  # bootstrap otázek, pak ručně zkontrolovat
./rag.ps1 -ResourceGroup rg-lp-rag eval --questions C:\data\questions.csv --retrieval-only --label chunk-2000
./rag.ps1 -ResourceGroup rg-lp-rag sweep C:\data\sweep.json --questions C:\data\questions.csv   # vzor: eval/sweep_example.json
```

📖 Evaluace RAG end-to-end: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-llm-evaluation-phase
📖 RAG evaluátory (Groundedness, Relevance, Retrieval, Document Retrieval): https://learn.microsoft.com/azure/foundry/concepts/evaluation-evaluators/rag-evaluators
📖 Azure AI Evaluation SDK lokálně: https://learn.microsoft.com/azure/foundry-classic/how-to/develop/evaluate-sdk

### Statistiky využívání a provozní dashboard (`/statistiky`, `app/statistiky.py`)

Počítá se z historie konverzací (Cosmos DB), anonymně – bez jmen uživatelů.

- **Uživatel** vidí jen souhrn: počty dotazů, aktivních uživatelů a konverzací, spokojenost 👍/👎, aktivitu po dnech
  a hodinách, nejčastěji citované dokumenty a svou vlastní aktivitu.
- **Admin** navíc: provoz (latence – medián a 95. percentil, čas do prvního textu, tokeny a odhad ceny podle modelu,
  podíl „nevím“ a 👎 po dnech), nejčastější témata (shlukování otázek), seznam 👎 s důvody, otázky „nevím“ / bez
  zdrojů / s problémem při kontrole, opakované otázky, dokumenty u špatných odpovědí, uživatele očíslované podle aktivity.

Ke každé odpovědi se ukládá `usage` (tokeny podle nasazení modelu + `cost_usd`), `timing` (`search_ms`, `first_ms`,
`total_ms`) a `no_answer`. Starší záznamy je nemají – stránka ukazuje, z kolika dotazů jsou čísla spočítaná.

- **Cena** = tokeny × ceník (USD za 1M tokenů) × kurz USD/Kč, počítá se až při zobrazení (`app/cenik.py`), takže
  úprava ceníku platí i zpětně. Ceník upravuje **jen Admin** přímo na stránce (Provoz → „Upravit ceník“); uloží se do
  Blob Storage (`nastaveni/cenik.json` v kontejneru `RAG_SETTINGS_CONTAINER`, výchozí kontejner evaluace) a ostatní
  repliky ho načtou do minuty. Platnost: výchozí hodnoty `config.DEFAULT_PRICES` (orientační) < proměnná `RAG_PRICES`,
  např. `{"gpt-5.1": [1.25, 10]}` < ceník z aplikace. Kurz: `RAG_USD_CZK` (výchozí 23), v aplikaci lze přepsat.
  „Vrátit vše na výchozí“ úpravy z aplikace zahodí.
- **„Nevím“** = odpověď bez zdrojů, nebo začátek odpovědi přiznává, že informace v úryvcích není
  (`history.is_no_answer`, regulární výraz – heuristika, ne klasifikace modelem).
- **Témata** se počítají na vyžádání tlačítkem: embeddingy otázek (256 dimenzí), k-means, názvy shluků od malého modelu
  (`AZURE_OPENAI_REWRITE_DEPLOYMENT`). Výsledek se drží v paměti aplikace, po restartu je potřeba spočítat znovu.

## 7. Alternativa: indexer nad Blob Storage („Search over Azure Blob Storage content“)

Místo vlastního kódu (push model) může dokumenty z Blob Storage stahovat a indexovat sám AI Search.
Indexer s *integrated vectorization* zvládne extrakci, Text Split, embeddingy a rozpoznání změn.

| | Náš kód (push) | Indexer (pull) |
|---|---|---|
| Kód | vlastní (tento repozitář) | konfigurace: data source, skillset, indexer |
| Formáty | PDF, DOCX, TXT, MD, CSV (+ obrázky s DI) | PDF, Office, MSG, ODT, HTML, RTF, ZIP, JSON… |
| Chunking | 7 strategií, obohacení, parent_child | Text Split (stránky/věty), Document Layout skill (podle nadpisů) |
| Změny v datech | přeindexování na povel | automatická detekce nových a změněných blobů; mazání přes soft delete |
| Ladění | Debug, skripty, sweep | debug sessions (nefungují přes shared private link) |
| Privátní síť | jen private endpointy, funguje | **shared private link** z AI Search do Storage + private execution environment |

Pro naše prostředí je důležitá síť: Storage má vypnutý veřejný přístup, takže indexer potřebuje
shared private link. Ten jde od tieru **Basic** pro indexer bez skillsetu a pro skillset jen se
skillem Azure OpenAI Embedding. Jiné skilly, například OCR nebo Document Layout, vyžadují **S1 a výš**.
Na Basic platí i omezení regionu a data vytvoření služby. Na workshop proto zůstáváme u push modelu,
kde je plná kontrola nad chunkingem a měřením. Indexer je dobrá volba pro produkci se stovkami
a tisíci průběžně měněných dokumentů.

📖 Search over Azure Blob Storage content: https://learn.microsoft.com/azure/search/search-blob-storage-integration
📖 Blob indexer: https://learn.microsoft.com/azure/search/search-how-to-index-azure-blob-storage
📖 Detekce změn a mazání: https://learn.microsoft.com/azure/search/search-how-to-index-azure-blob-changed-deleted
📖 Integrated vectorization: https://learn.microsoft.com/azure/search/vector-search-integrated-vectorization
📖 Shared private link (tiery): https://learn.microsoft.com/azure/search/search-indexer-howto-access-private
📖 Chunking s Document Layout skillem: https://learn.microsoft.com/azure/search/search-how-to-semantic-chunking

## 8. Doporučené pořadí experimentů na workshopu

1. **Baseline**: `eval --label baseline` s výchozím nastavením.
2. **Vyhledávání bez přeindexování**: `--compare` režimů, top_k 3/5/8, váha vektoru 0,5/2,
   práh 1,5/2 (jen `eval --retrieval-only`, je to rychlé).
3. **Chunking**: `chunks --compare` na typickém dokumentu, pak sweep 3–4 strategií (`retrieval_only`).
4. **Obohacení**: `title` vs `llm` u vítězné strategie.
5. **Navazující dotazy**: `rewrite` off/llm/multi na otázkách z konverzace.
6. **Prompt**: plná evaluace s groundedness.
7. **Výsledek**: nejlepší kombinace → env proměnné v Container App → nasadit → finální evaluace.
