Hackathon LP · podklad pro tým

# RAG a Azure AI Search

Jak funguje Retrieval-Augmented Generation, co v něm dělá Azure AI Search, jaké funkce má, kdy použít který režim vyhledávání a jaké parametry se nastavují. Na konci je mapování na naši `rag-app`.

## Co je RAG a proč se používá

**RAG (Retrieval-Augmented Generation)** je vzor, kdy jazykový model (LLM) neodpovídá jen ze svých „naučených“ znalostí, ale nejdřív se *vyhledají* relevantní úryvky z našich dokumentů a ty se mu pošlou do promptu jako podklad. Model pak odpovídá na základě dodaného textu a umí uvést zdroj.

- **Vlastní a aktuální data** – Model nezná interní směrnice letiště. RAG mu je dodá v momentě dotazu, bez přetrénování.

- **Méně halucinací** – Odpověď se opírá o konkrétní text. Prompt modelu říká „když to v podkladech není, řekni, že nevíš“.

- **Citace** – Ke každé odpovědi jde ukázat dokument a stránku, odkud informace pochází. Uživatel si ji může ověřit.

- **Řízení přístupu** – Vyhledávání jde filtrovat podle oprávnění uživatele, takže model nedostane text, který uživatel vidět nemá.

### RAG vs. fine-tuning vs. dlouhý kontext

| Přístup | Kdy dává smysl | Slabina |
|---|---|---|
| RAG | Fakta z velkého a měnícího se korpusu dokumentů, potřeba citací a oprávnění | Kvalita stojí na vyhledávání: co se nenajde, model nedostane |
| Fine-tuning | Styl, formát, specifická terminologie nebo úloha (klasifikace) | Neučí spolehlivě fakta, drahá aktualizace, žádné citace |
| Celý dokument do promptu | Pár dokumentů, které se vejdou do kontextu modelu | Neškáluje na stovky dokumentů, cena a latence rostou s každým dotazem |

## Jak RAG funguje: dvě fáze

RAG má dvě oddělené části. **Ingest (indexace)** běží jednou při nahrání dokumentu. **Dotaz (retrieval + generování)** běží při každé otázce uživatele.

```mermaid
flowchart LR
  subgraph I["Ingest – jednou na dokument"]
    D["Dokument<br/>PDF, DOCX, TXT"] --> E["Extrakce textu<br/>(+ OCR, tabulky)"]
    E --> C["Chunking<br/>úseky ~500 tokenů"]
    C --> V["Embedding<br/>text → vektor"]
    V --> X[("Azure AI Search<br/>index")]
  end
  subgraph Q["Dotaz – při každé otázce"]
    U["Otázka uživatele"] --> QE["Embedding dotazu"]
    QE --> S["Vyhledání<br/>keyword + vektor"]
    X -.-> S
    S --> R["Semantic ranker<br/>přeřazení"]
    R --> P["Prompt:<br/>instrukce + top K úryvků + otázka"]
    P --> L["LLM (Azure OpenAI)"]
    L --> A["Odpověď + citace"]
  end
```

### Ingest krok za krokem

1. **Extrakce** – z PDF/DOCX se získá čistý text, ideálně i se strukturou (nadpisy, tabulky, číslo stránky). Naskenované PDF potřebuje OCR (např. Azure Document Intelligence).
2. **Chunking** – text se rozdělí na menší úseky. Model i vyhledávač pracují lépe s úsekem o jednom tématu než s celým dokumentem.
3. **Embedding** – každý úsek se embedding modelem (u nás `text-embedding-3-large`, 3072 dimenzí) převede na vektor čísel, který zachycuje význam textu. Podobné významy mají blízké vektory.
4. **Indexace** – do Azure AI Search se uloží text úseku, jeho vektor a metadata (název, zdroj, stránka, typ dokumentu, datum).

### Dotaz krok za krokem

1. Otázka se převede na vektor stejným embedding modelem, jaký byl použit při indexaci (jinak vektory nejsou porovnatelné).
2. Azure AI Search najde kandidáty fulltextem i podle vektorové podobnosti a výsledky sloučí (hybrid).
3. Semantic ranker kandidáty přeřadí podle skutečné relevance k otázce.
4. Nejlepších `top_k` úryvků se vloží do promptu spolu se systémovou instrukcí a historií konverzace.
5. LLM vygeneruje odpověď a aplikace k ní přidá citace na použité úryvky.

## Azure AI Search: co to je a z čeho se skládá

Azure AI Search (dříve Azure Cognitive Search) je spravovaná vyhledávací služba. V RAG plní roli **retrieveru**: drží index úryvků a umí v něm hledat fulltextem, vektorově, hybridně a s AI přeřazením. Sama odpovědi negeneruje, to dělá LLM.

| Komponenta | Co dělá | Používáme? |
|---|---|---|
| Index | Schéma (pole a jejich vlastnosti) + uložená data. Obdoba tabulky v databázi. | _(ano)_ |
| Vector search | Vektorová pole, algoritmus HNSW / exhaustive KNN, metrika podobnosti, komprese. | _(ano)_ |
| Semantic ranker | Přeřazení výsledků jazykovým modelem od Microsoftu, captions a answers. | _(ano)_ |
| Data source + Indexer | Automatické načítání z Blob Storage, SQL, Cosmos DB apod., plánované běhy, detekce změn. | _(ne, ingest v kódu)_ |
| Skillset | Obohacení při indexaci: OCR, Document Layout, Text Split (chunking), embedding skill. | _(ne)_ |
| Vectorizer | Služba sama převede text dotazu na vektor (integrated vectorization), aplikace pak posílá jen text. | _(ne, embedding v kódu)_ |
| Analyzéry | Jak se text rozdělí na tokeny pro fulltext (jazyk, skloňování, stop-slova). | _(výchozí)_ |
| Scoring profiles | Úprava BM25 skóre: váhy polí, zvýhodnění novějších dokumentů. | _(ne)_ |
| Synonym maps | Synonyma pro fulltext (např. „LKPR“ = „Letiště Praha“). | _(ne)_ |
| Agentic retrieval | Novější funkce: LLM rozloží složitou otázku na víc dílčích dotazů a výsledky sloučí. | _(ne)_ |

### Tiery a limity

Cena a kapacita se řídí tierem (Free, Basic, Standard S1–S3, Storage Optimized) a počtem **replik** (víc dotazů za sekundu, vysoká dostupnost) a **partitions** (víc úložiště a vektorové kvóty). Semantic ranker je samostatná funkce s plánem `free` (omezený počet dotazů měsíčně) nebo `standard` (platí se za dotaz).

> **U nás:** služba běží na tieru Basic se `semanticSearch: free`, což je cca 1 000 semantic dotazů měsíčně. Hromadná evaluace (stovky otázek × varianty nastavení) může limit vyčerpat. Aplikace pak padá zpět na hybrid bez rerankeru, což zkreslí porovnání.

## Index a pole

Index se definuje JSON schématem. Každé pole má typ a atributy, které určují, co s ním jde dělat. Atributy se po vytvoření pole většinou nedají změnit, změna schématu tedy často znamená smazat index a nahrát data znovu.

| Atribut | Význam | Typické pole |
|---|---|---|
| `key` | Jednoznačné ID dokumentu (úryvku). Právě jedno pole, typ string. | `id` |
| `searchable` | Pole se prohledává fulltextem (prochází analyzérem). | `content`, `title` |
| `filterable` | Jde použít v `$filter` (přesná shoda, rozsah). | `doc_type`, `date`, `source` |
| `sortable` | Jde podle něj řadit (`$orderby`). | `date`, `chunk` |
| `facetable` | Jde agregovat (počty podle hodnot), např. pro seznam dokumentů. | `source`, `doc_type` |
| `retrievable` | Pole se vrací ve výsledku. U vektoru navíc `stored`: `false` šetří místo, ale vektor pak nejde zobrazit (změna vyžaduje nový index). My ho necháváme `true`, aby šel ukázat v náhledu. | vše |
| `analyzer` | Jazykový analyzér pro fulltext, pro češtinu `cs.microsoft` nebo `cs.lucene`. Výchozí `standard.lucene` neřeší české skloňování. | `content` |
| `dimensions` + `vectorSearchProfile` | U vektorového pole (`Collection(Edm.Single)`): počet dimenzí musí sedět s embedding modelem. | `contentVector` |

```
{
  "name": "docs",
  "fields": [
    {"name": "id",      "type": "Edm.String", "key": true},
    {"name": "content", "type": "Edm.String", "searchable": true, "analyzer": "cs.microsoft"},
    {"name": "title",   "type": "Edm.String", "searchable": true},
    {"name": "source",  "type": "Edm.String", "filterable": true, "facetable": true},
    {"name": "page",    "type": "Edm.Int32",  "filterable": true},
    {"name": "doc_type","type": "Edm.String", "filterable": true, "facetable": true},
    {"name": "date",    "type": "Edm.DateTimeOffset", "filterable": true, "sortable": true},
    {"name": "contentVector", "type": "Collection(Edm.Single)", "searchable": true,
       "dimensions": 3072, "vectorSearchProfile": "vprofile", "stored": true, "retrievable": true}
  ],
  "vectorSearch": {
    "algorithms": [{"name": "hnsw", "kind": "hnsw",
                    "hnswParameters": {"metric": "cosine", "m": 4, "efConstruction": 400, "efSearch": 500}}],
    "profiles":   [{"name": "vprofile", "algorithm": "hnsw"}]
  },
  "semantic": {"configurations": [{"name": "default", "prioritizedFields": {
    "titleField": {"fieldName": "title"},
    "prioritizedContentFields": [{"fieldName": "content"}]}}]}
}
```

> **Metadata se vyplatí.** Pole jako `doc_type`, `date`, oddělení nebo platnost dokumentu umožní filtr „jen platné provozní směrnice“. Filtr je přesný a levný, zatímco spoléhat na to, že vektor sám pozná typ dokumentu, je nespolehlivé.

## Režimy vyhledávání: kdy který

| Režim | Jak funguje | Silný v | Slabý v |
|---|---|---|---|
| Keyword (fulltext) | Algoritmus **BM25**: skóre podle výskytu slov z dotazu, vzácná slova váží víc. | Přesné termíny, kódy, čísla předpisů, zkratky („L 14“, „ICAO Annex 17“) | Synonyma a parafráze („parkování letadel“ vs. „odstavné stání“) |
| Vector | Najde `k` nejbližších vektorů (podobnost významu, typicky cosine). | Význam, jiná formulace, i jiný jazyk dotazu | Přesné kódy a vzácné výrazy, které embedding „rozmaže“ |
| Hybrid | Keyword i vector paralelně, výsledky se sloučí metodou **RRF** (Reciprocal Rank Fusion) podle pořadí, ne podle skóre. | Obecně nejlepší výchozí volba pro RAG | Pořád jen „podobnost“, ne skutečné porozumění otázce |
| Hybrid + semantic | Hybrid vybere kandidáty, **semantic ranker** (cross-encoder) přeřadí až 50 nejlepších podle relevance k otázce. | Nejvyšší přesnost v top 3–5, které jdou do promptu | Vyšší latence, kvóta/cena, limit délky textu, který ranker čte |

**Doporučení:** výchozí `hybrid_semantic`. Keyword a vector samostatně se hodí hlavně pro srovnání v evaluaci a ladění („proč to nenašlo?“).

### Jak číst skóre

- `@search.score` – u keyword BM25 skóre (neomezené), u vektoru podobnost, u hybridu RRF skóre (malá čísla kolem 0,01–0,03). Skóre z různých režimů nejsou porovnatelná.
- `@search.rerankerScore` – skóre semantic rankeru 0–4. Zhruba: nad 2 relevantní, pod 1 spíš šum. Hodí se jako práh, pod kterým úryvek do promptu nepošleme.

### Semantic ranker podrobněji

- Vyžaduje **semantic configuration** v indexu: který field je titulek, které jsou obsah a klíčová slova.
- Čte omezený počet tokenů z každého výsledku (řádově tisíce), proto pomáhají kratší chunky s důležitým textem na začátku.
- Umí vrátit **captions** (nejrelevantnější věty úryvku, se zvýrazněním) a **answers** (přímou odpověď vytaženou z textu). Pro RAG s LLM se answers obvykle nepoužívají, captions se hodí do UI citací.
- Pro hybrid + semantic se doporučuje dát vektorové části `k` kolem 50, aby měl ranker z čeho vybírat.

## Vektorové parametry (index)

| Parametr | Výchozí | Co dělá a kdy měnit |
|---|---|---|
| `kind` | hnsw | **HNSW** = přibližné hledání (rychlé, nepatrně nepřesné). **exhaustiveKnn** = porovná se vším (přesné, pomalé). Pro malé korpusy a kontrolu přesnosti jde exhaustive zapnout i jen na dotazu (`"exhaustive": true`). |
| `metric` | cosine | Míra podobnosti. Pro OpenAI embeddingy cosine (vektory jsou normalizované, dotProduct dá stejné pořadí). Musí odpovídat modelu. |
| `m` | 4 | Počet sousedů na uzel grafu HNSW (4–10). Vyšší = přesnější, víc paměti a pomalejší indexace. |
| `efConstruction` | 400 | Kvalita stavby grafu (100–1000). Vyšší = lepší recall, pomalejší indexace. |
| `efSearch` | 500 | Kolik kandidátů se prochází při dotazu (100–1000). Vyšší = přesnější, pomalejší dotaz. |
| `dimensions` | 3072 | Musí sedět s modelem. `text-embedding-3-*` umí zkrácené vektory (např. 1024), což šetří vektorovou kvótu za cenu mírně horší kvality. |
| Komprese | vypnuto | **Scalar** (int8) nebo **binary** kvantizace zmenší vektory 4–32×, s volitelným *rescoringem* na původních vektorech. Řeší se, až když dochází vektorová kvóta tieru. |
| `stored` | true | `false` = vektor se neuloží pro vracení ve výsledku, jen do indexu. Šetří místo, když vektory nepotřebujeme číst zpět. |

Pro korpus o stovkách dokumentů na hackathonu výchozí HNSW hodnoty stačí. Ladit je má smysl až při desítkách tisíc a více úryvků.

## Parametry dotazu

Dotaz se posílá jako `POST /indexes/{index}/docs/search`. Příklad hybridního dotazu se semantic rankerem a filtrem:

```
{
  "search": "Kdo schvaluje výjimky z bezpečnostní směrnice?",
  "queryType": "semantic",
  "semanticConfiguration": "default",
  "captions": "extractive",
  "vectorQueries": [{
    "kind": "vector",
    "vector": [0.012, -0.034, ...],
    "fields": "contentVector",
    "k": 30
  }],
  "filter": "doc_type eq 'smernice' and date ge 2024-01-01T00:00:00Z",
  "select": "id,title,source,page,content",
  "top": 5
}
```

| Parametr | Co dělá |
|---|---|
| `search` | Text pro fulltext. `*` = všechno (např. jen filtrování nebo facety). |
| `queryType` | `simple` (výchozí), `full` (Lucene syntaxe: fuzzy `~`, wildcard, pole), `semantic` (zapne semantic ranker). |
| `searchFields` | Omezí fulltext jen na vybraná pole (např. `title`). |
| `searchMode` | `any` (stačí jedno slovo, výchozí) nebo `all` (všechna slova). |
| `vectorQueries[].k` | Kolik nejbližších vektorů vrátit. V hybridu jde o počet kandidátů do RRF, ne o finální počet. |
| `vectorQueries[].fields` | Ve kterém vektorovém poli hledat (jde jich víc, např. vektor titulku a obsahu). |
| `vectorQueries[].weight` | Váha vektorové části v RRF oproti keyword (výchozí 1). |
| `vectorQueries[].kind` | `vector` (posíláme hotový vektor) nebo `text` (vektor spočítá vectorizer v indexu). |
| `vectorFilterMode` | `preFilter` (výchozí: nejdřív filtr, pak vektory, vždy vrátí k výsledků) nebo `postFilter` (rychlejší, ale může vrátit méně). |
| `filter` | OData filtr nad `filterable` poli: `eq`, `ne`, `gt`, `ge`, `and`, `or`, `search.in(doc_type, 'a,b')`. |
| `top` / `skip` | Kolik výsledků vrátit a od kterého (stránkování). |
| `select` | Která pole vrátit. |
| `orderby` | Řazení podle `sortable` pole místo relevance. |
| `facets` | Agregace, např. `source,count:1000` pro seznam nahraných dokumentů. |
| `highlight` | Zvýraznění nalezených slov v polích. |
| `captions` / `answers` | Výstupy semantic rankeru (viz výše). |
| `count` | Vrátí celkový počet shod. |

## Chunking a embeddingy

Chunking má na kvalitu RAG často větší vliv než volba modelu. Chunk má být dost velký, aby nesl celou myšlenku, a dost malý, aby jeho vektor odpovídal jednomu tématu.

| Strategie | Popis | Kdy |
|---|---|---|
| Pevná délka + překryv | Např. 2000 znaků (~500 tokenů), překryv 300, řez na konci věty nebo odstavce. | Výchozí volba, funguje na všechno |
| Podle nadpisů | Úsek = sekce dokumentu (DOCX styly Nadpis, Markdown `#`), dlouhé sekce se dělí dál. | Strukturované směrnice a manuály s článkovou strukturou |
| Podle stránek | Úsek = stránka PDF. | Formuláře, prezentace, kde stránka je logický celek |
| Sémantický | Řez tam, kde se mění téma (podle podobnosti sousedních vět). | Dlouhé nestrukturované texty, víc výpočtu |

- **Překryv** (10–20 % velikosti) zabraňuje tomu, aby se informace rozdělila na hranici dvou chunků.
- **Kontext do chunku**: k textu se před embeddingem přidá název dokumentu a nadpis sekce. Pomáhá u otázek typu „co říká směrnice X o …“.
- **Tabulky** je lepší nerozdělovat uprostřed. Řádek bez hlavičky ztrácí význam.
- **Embedding model** se nesmí měnit bez přeindexování celého korpusu. Vektory z různých modelů nejsou porovnatelné.
- **Změna chunkingu** = přeindexovat všechny dokumenty. Proto má být velikost a strategie v konfiguraci, ne v kódu.

## Generování odpovědi

| Parametr | Typicky | Vliv |
|---|---|---|
| `top_k` úryvků | 3–8 | Málo = chybí informace. Moc = šum, model se ztrácí a roste cena tokenů. |
| Systémový prompt | — | Jazyk, tón, „odpovídej jen z podkladů“, „když nevíš, řekni to“, formát citací [1], [2]. |
| Historie konverzace | 4–8 zpráv | Umožní doplňující otázky („a kdo to schvaluje?“). Pro hledání je lepší otázku nejdřív přepsat na samostatnou (query rewriting). |
| `max_completion_tokens` | 1000–4000 | Strop délky odpovědi. U reasoning modelů se do něj počítá i skryté „přemýšlení“, proto vyšší hodnota. |
| `temperature` | 0–0,3 | Nízká = konzistentní, faktické odpovědi. Některé novější reasoning modely ji nepodporují (pak `reasoning_effort`). |
| Práh relevance | reranker ≥ 1,5–2 | Úryvky pod prahem se do promptu nepošlou. Když nezbude žádný, aplikace rovnou odpoví „v dokumentech jsem to nenašel“. |

```
[system]  Jsi asistent pro interní dokumenty letiště. Odpovídej česky, pouze
          z podkladů níže. Každé tvrzení označ zdrojem [n]. Pokud odpověď
          v podkladech není, řekni to.
[user]    Podklady:
          [1] Směrnice SM-12, str. 4: „Výjimky schvaluje vedoucí ...“
          [2] ...
          Otázka: Kdo schvaluje výjimky z bezpečnostní směrnice?
```

## Ingest: vlastní kód vs. indexer

- **Push model (vlastní kód) _(náš případ)_** – Aplikace extrahuje text, chunkuje, volá embedding a posílá dokumenty přes `/docs/index`. Plná kontrola nad chunkingem a metadaty, snadné ladění na workshopu.

- **Pull model (indexer + skillset)** – Indexer čte z Blob Storage, skillset dělá OCR, Document Layout, Text Split a embedding. Plánované běhy a detekce změn bez vlastního kódu. Hodí se pro produkční průběžné plnění.

Operace s dokumenty v indexu: `upload` (vložit/přepsat), `merge` (aktualizovat pole), `mergeOrUpload`, `delete`. Při přeindexování jednoho souboru je potřeba smazat jeho staré chunky, jinak zůstanou viset (nový soubor může mít méně chunků).

## Bezpečnost a provoz

- **Autentizace přes Entra ID** místo API klíčů: aplikace má managed identity s rolemi `Search Index Data Reader` (dotazy) a `Search Index Data Contributor` (zápis). Správa indexů vyžaduje `Search Service Contributor`.
- **Private endpoint** a vypnutý veřejný přístup: služba je dostupná jen z VNET (a u nás navíc z IP notebooků v allowlistu). Proto se dotazy dělají z Container App nebo ze skriptů `rag.ps1` na povoleném notebooku.
- **Oprávnění na úrovni dokumentu** (security trimming): do indexu se uloží pole se skupinami, které dokument smí vidět, a každý dotaz dostane filtr podle skupin přihlášeného uživatele.
- **Monitoring**: latence a počty dotazů v Azure Monitor, u aplikace spotřeba tokenů a nalezené úryvky v Application Insights.
- **Throttling (429)**: Azure OpenAI i Search omezují rychlost. Hromadný ingest potřebuje dávkování a opakování s čekáním (náš `azure_clients.py` to dělá exponenciálně).

## Evaluace a ladění

Bez evaluace je ladění parametrů jen pocit. Postup:

1. Připravit sadu 30–100 otázek s očekávanou odpovědí a dokumentem/stránkou, kde odpověď je (ideálně od lidí z LP).
2. **Hodnotit retrieval zvlášť**: je správný úryvek mezi top K? Metriky *recall@K* (našlo se to?), *MRR* (jak vysoko?), *nDCG*.
3. **Hodnotit odpověď**: *groundedness* (opírá se o podklady?), *relevance* (odpovídá na otázku?), *correctness* (souhlasí s očekávanou?). Často jako „LLM-as-a-judge“, např. Azure AI Foundry evaluators.
4. Měnit vždy jednu věc: režim vyhledávání → top_k → chunking → prompt. Porovnávat na stejné sadě otázek.

| Příznak | Pravděpodobná příčina | Co zkusit |
|---|---|---|
| Správný dokument se nenajde | Retrieval | Hybrid místo vector, česká analýza, synonyma, větší `k`, kontext (název) v chunku |
| Najde se, ale model odpoví špatně | Generování | Prompt, menší `top_k` (méně šumu), lepší pořadí díky semantic rankeru |
| Odpověď je neúplná | Informace rozdělená mezi chunky | Větší chunk, víc překryvu, chunking podle nadpisů, vyšší `top_k` |
| Nenachází kódy a čísla předpisů | Vektor rozmazal přesný výraz | Hybrid (keyword část), `searchMode: all`, filtr na metadata |
| Vymýšlí si | Prompt nebo prázdný kontext | Explicitní „nevím“ v promptu, práh reranker skóre |

## Naše aplikace (rag-app)

Parametry jsou v `app/config.py` a každý jde přepsat env proměnnou (v Container App, pro skripty `rag.ps1` i v PowerShellu přes `$env:…`), takže se na workshopu ladí bez změny kódu.

| Env proměnná | Výchozí | Význam |
|---|---|---|
| `RAG_CHUNK_STRATEGY` | fixed | `fixed` nebo `headings` |
| `RAG_CHUNK_CHARS` | 2000 | Velikost chunku ve znacích (~500 tokenů) |
| `RAG_CHUNK_OVERLAP` | 300 | Překryv sousedních chunků |
| `RAG_SEARCH_MODE` | hybrid_semantic | `keyword` \| `vector` \| `hybrid` \| `hybrid_semantic` (při chybě rankeru fallback na hybrid) |
| `RAG_TOP_K` | 5 | Počet úryvků do promptu |
| `RAG_VECTOR_K` | 30 | Kandidáti z vektorového hledání v hybridu |
| `RAG_EMBEDDING_DIMENSIONS` | 3072 | Dimenze `text-embedding-3-large` |
| `RAG_HISTORY_MESSAGES` | 6 | Kolik předchozích zpráv jde do promptu |
| `RAG_MAX_COMPLETION_TOKENS` | 4000 | Strop délky odpovědi |
| `RAG_PROMPT_FILE` | prompts/system.md | Systémový prompt, čte se při každém dotazu |

Index: pole `id`, `content`, `title`, `source`, `page`, `chunk`, `doc_type`, `date`, `contentVector` (3072, HNSW, cosine) a semantic konfigurace `default`. Funkce `rag.search(query, mode, top_k, filter)` sestaví dotaz podle režimu, `rag.answer()` přidá prompt a volá model.

> **Náměty na ladění během hackathonu:** nastavit `analyzer: cs.microsoft` na `content` (vyžaduje nový index), zvednout `RAG_VECTOR_K` na 50 pro semantic ranker, porovnat `fixed` vs. `headings` na směrnicích, přidat práh `rerankerScore`.

## Slovníček

- **Chunk** – Úsek dokumentu, který se samostatně indexuje a vyhledává.
- **Embedding** – Vektor čísel reprezentující význam textu. Podobné texty mají blízké vektory.
- **BM25** – Klasický algoritmus fulltextového skórování podle četnosti a vzácnosti slov.
- **HNSW** – Hierarchical Navigable Small World, grafový algoritmus pro rychlé přibližné hledání nejbližších vektorů.
- **KNN / ANN** – k nejbližších sousedů, přesně (exhaustive) nebo přibližně (approximate).
- **Cosine similarity** – Podobnost dvou vektorů podle úhlu mezi nimi.
- **RRF** – Reciprocal Rank Fusion, sloučení více seznamů výsledků podle pořadí. Používá se v hybridu.
- **Semantic ranker** – Model, který přeřadí výsledky podle skutečné relevance k dotazu (L2 ranking).
- **Grounding** – Ukotvení odpovědi modelu v dodaných podkladech.
- **Indexer / skillset** – Automatický ingest v Azure AI Search a kroky obohacení (OCR, chunking, embedding).
- **Vectorizer** – Konfigurace v indexu, se kterou služba sama převede text dotazu na vektor.
- **OData filtr** – Syntaxe `$filter` pro přesné podmínky nad metadaty.
- **Recall@K** – Podíl otázek, u kterých je správný úryvek mezi prvními K výsledky.

---

*Podklad pro RAG hackathon LP · Azure AI Search, Azure OpenAI (gpt-5.1, text-embedding-3-large), Sweden Central · hackathon 3.–4. 12. 2026. Výchozí hodnoty parametrů ověřte v dokumentaci Microsoft Learn, mohou se mezi verzemi API měnit.*
