# Briefing: Azure AI Search – časté otázky a odpovědi

Tahák na workshop LP: co se nejspíš zeptají, krátká odpověď a jak je to nastavené u nás (rag-app + infra/). Čísla limitů a cen se mění, před citováním je ověřte na learn.microsoft.com / v cenové kalkulačce.

---

## 1. Proč a co

**Co je Azure AI Search?**
Spravovaná vyhledávací služba (dříve Cognitive Search). V RAGu je to „paměť“: drží úseky dokumentů (chunky) s textem, metadaty a vektory a k otázce vrátí nejrelevantnější úseky. Ty pak dostane jazykový model (Azure OpenAI) jako kontext.

**Proč AI Search a ne jen vektorová databáze (pgvector, Cosmos DB vector)?**
- **Hybrid v jednom dotazu**: fulltext (BM25) + vektory, spojené přes RRF. Vektory dobře chytají význam, fulltext přesné výrazy: čísla směrnic, zkratky, kódy (např. „§ 6“, „SM-12“). U směrnic letiště je to zásadní.
- **Semantic ranker**: druhé kolo řazení modelem od Microsoftu, zdarma do limitu.
- **Čeština**: jazykový analyzátor `cs.microsoft` (lematizace: „letadla“ = „letadlo“).
- **Filtry a fasety** podle metadat (typ dokumentu, datum, zdroj).
- **Podnikové zabezpečení**: Entra ID/RBAC, private endpoint, bez API klíčů.
- **Integrace**: indexery (Blob, SharePoint…), skillsety, napojení na Foundry / „On your data“.

**Kdy AI Search nepotřebujete?**
Pro pár dokumentů, které se vejdou celé do kontextu modelu, nebo když data už leží v databázi s vektory a stačí čisté vektorové hledání bez rankeru.

**RAG vs. fine-tuning?**
RAG = model si odpověď „dohledá“ v aktuálních dokumentech a cituje zdroj; změna dokumentu = přeindexovat, ne trénovat. Fine-tuning mění chování/styl modelu, znalosti do něj spolehlivě nedostane a necituje.

---

## 2. Z čeho se služba skládá

| Pojem | Co to je |
|---|---|
| **Service** | Instance služby (u nás `srch-…`, SKU **Basic**, Sweden Central) |
| **Index** | „Tabulka“ s dokumenty (u nás jeden řádek = jeden chunk) |
| **Pole (field)** | Sloupec + atributy: `searchable`, `filterable`, `sortable`, `facetable`, `retrievable`, `key` |
| **Vektorové pole** | `Collection(Edm.Single)` s `dimensions` a vektorovým profilem |
| **Vector profile** | Algoritmus (HNSW / exhaustive KNN), volitelně komprese a vectorizer |
| **Semantic configuration** | Která pole čte semantic ranker (title, content, keywords) |
| **Indexer + data source + skillset** | Volitelná „pull“ pipeline: sama stahuje z Blobu, chunkuje a embedduje |
| **Replica / Partition** | Jednotky škálování (viz kap. 6) |

**Náš index** (`rag-app/app/azure_clients.py`, `index_definition`):
`id` (key) · `content`, `title`, `context` (searchable, volitelně `cs.microsoft`) · `source`, `doc_type` (filter/facet) · `page`, `chunk`, `date` · `parent` (jen se vrací) · `contentVector` (3072 dim, HNSW, cosine, `stored` + `retrievable: true` = vektor se ukládá i vrací, aby šel ukázat v náhledu; v produkci lze vypnout a ušetřit místo).

**Co jde změnit bez přestavby indexu?** Přidat nové pole, změnit semantic konfiguraci, scoring profily, některé vektorové parametry. **Nejde**: změnit typ pole, analyzátor u existujícího pole, většinu atributů, počet dimenzí. Pak se index smaže a naindexuje znovu (u nás `scripts/reset_index.py` + `ingest.py`).

---

## 3. Režimy vyhledávání a jak fungují

U nás `RAG_SEARCH_MODE` = `keyword | vector | hybrid | hybrid_semantic` (výchozí **hybrid_semantic**).

### Keyword (fulltext, BM25)
- Text se rozloží analyzátorem na tokeny (malá písmena, u `cs.microsoft` i základní tvary slov), vznikne invertovaný index.
- Skóre **BM25**: roste s počtem výskytů slova v úseku (se saturací), s tím, jak vzácné je slovo v celém indexu (IDF), a klesá u dlouhých úseků. Parametry `k1` (~1,2, saturace) a `b` (~0,75, penalizace délky) jdou změnit, zřídka je potřeba.
- **Silné**: přesné výrazy, čísla, zkratky, jména. **Slabé**: synonyma, jiná formulace („kde parkuje personál“ vs. „odstavné plochy zaměstnanců“).

### Vector (sémantická podobnost)
- Otázka se převede embedding modelem (u nás `text-embedding-3-large`, 3072 dim) na vektor a hledají se nejbližší vektory úseků.
- **Metrika** (u nás **cosine**): úhel mezi vektory. Pro modely OpenAI je cosine i dotProduct ekvivalentní (vektory jsou normalizované). Další volby: euclidean, hamming (pro binární vektory).
- **HNSW** = přibližné hledání sousedů (graf ve vrstvách), rychlé i u milionů vektorů, za cenu malé ztráty přesnosti. Parametry:
  - `m` (4–10, výchozí 4): počet hran v grafu; víc = přesnější, víc paměti.
  - `efConstruction` (výchozí 400): kvalita grafu při stavbě.
  - `efSearch` (výchozí 500): kolik kandidátů se prochází při dotazu; víc = přesnější, pomalejší.
  - Alternativa **exhaustive KNN** = projde vše, 100% přesné, vhodné pro malé indexy nebo jako referenční měření.
- `k` (`k_nearest_neighbors`) = kolik sousedů vrátí vektorová část (u nás `RAG_VECTOR_K` = 30).
- **Silné**: význam, parafráze, otázky jinými slovy. **Slabé**: kódy, čísla, vzácné termíny.

### Hybrid (RRF)
- Fulltext i vektor běží paralelně, výsledky se spojí **Reciprocal Rank Fusion**: každý dokument dostane `Σ 1 / (60 + pořadí)` přes oba seznamy. Počítá se jen s pořadím, ne s původními skóre, takže nevadí, že BM25 a cosine mají jiné stupnice.
- `vector weight` (u nás `RAG_VECTOR_WEIGHT`) zvýhodní vektorovou část.
- Microsoft i naše měření: hybrid je téměř vždy lepší než jednotlivé režimy samostatně.

### Hybrid + semantic ranker
- Na prvních **50** výsledků hybridu se pustí **semantic ranker** (cross-encoder od Microsoftu, odvozený z Bingu). Čte otázku a úsek *společně*, proto je přesnější než vektorová podobnost (ta porovnává dva nezávisle spočítané vektory).
- Čte pole ze semantic konfigurace (title → content), z každého dokumentu omezený počet tokenů (řádově ~2 000), proto pomáhá mít krátké chunky s nadpisem na začátku.
- Vrací i **captions** (zvýrazněné věty) a volitelně **answers**.
- Podporuje vícejazyčný obsah včetně češtiny.
- Na Basic a vyšší tieru; plán **free** = omezený počet dotazů měsíčně (u nás `semanticSearch: 'free'`), **standard** = platí se za 1 000 dotazů.

---

## 4. Skóre: co znamenají čísla

Skóre z různých režimů **nejsou porovnatelná** a nejsou to procenta. Častá otázka: „proč má odpověď skóre 0,03?“

| Režim | Pole v odpovědi | Rozsah | Jak číst |
|---|---|---|---|
| Keyword | `@search.score` | 0 až neomezeně | BM25; relativní pořadí v rámci jednoho dotazu |
| Vector (cosine) | `@search.score` | ~0,33–1 | `1 / (1 + cosine vzdálenost)`; vyšší = podobnější |
| Hybrid | `@search.score` | malé, ~0,01–0,05 | RRF součet; vyšší = byl vysoko v obou seznamech |
| Semantic | `@search.rerankerScore` | **0–4** | jediné skóre s pevnou stupnicí |

**Stupnice rerankeru (0–4):** ~4 = úsek přímo odpovídá na otázku · ~3 = relevantní, odpověď částečně · ~2 = související téma · ~1 = slabá souvislost · ~0 = irelevantní.
U nás `RAG_MIN_RERANKER_SCORE`: úryvky pod prahem model vůbec nedostane (typicky 1,5–2). Snižuje halucinace, ale při příliš vysokém prahu model odpoví „nevím“.

---

## 5. Parametry dotazu (co se ladí)

| Parametr | U nás | Co dělá | Doporučení |
|---|---|---|---|
| `top` / `RAG_TOP_K` | 5 | Kolik úryvků dostane model | 3–10; víc = víc kontextu, ale i šumu a ceny |
| `k` / `RAG_VECTOR_K` | 30 | Kandidáti z vektorové části | Vyšší než top (20–50), aby měl RRF a ranker z čeho vybírat |
| `filter` | `doc_type`, `source`, `date` | OData filtr, např. `doc_type eq 'smernice'` | Zužuje hledání, rychlé, přesné; jen na poli `filterable` |
| `searchFields` | content, title, context | Ve kterých polích hledá fulltext | |
| `queryType: semantic` | v hybrid_semantic | Zapne semantic ranker | |
| Query rewrite | `RAG_QUERY_REWRITE` | LLM přeformuluje otázku (z konverzace), multi = víc variant + RRF | Pro navazující otázky („a kolik stojí?“) |
| Rozšíření kontextu | `RAG_EXPAND_REFS`, `RAG_NEIGHBORS` | Doplní odkazované články / sousední úseky | Pro směrnice s odkazy „viz § 6“ |
| LLM rerank | `RAG_LLM_RERANK` | Chat model ohodnotí kandidáty 0–3 | Dražší, když semantic ranker nestačí |

Filtry se u vektorového hledání aplikují standardně **před** hledáním (pre-filter), takže `top` se nevyprázdní.

---

## 6. Kapacita, škálování, cena

- **Partition** = úložiště + výkon indexování. Víc partitions = víc dat a vektorů.
- **Replica** = kopie indexu pro dotazy. Víc replik = víc dotazů za sekundu + vysoká dostupnost.
- **SU (search unit)** = replicas × partitions; platí se za SU za hodinu, i když se nic nehledá.
- **SLA**: 2 repliky = SLA na čtení (99,9 %), 3 repliky = čtení i zápis. S 1 replikou (náš PoC) SLA není.
- **Vektorový limit**: každá partition má omezenou kvótu na vektory. 3072 dimenzí × float32 ≈ 12 kB na úsek; čím víc úseků, tím dřív narazíme. Úspory: `stored: false` (máme), **skalární/binární kvantizace**, zkrácení dimenzí (text-embedding-3 umí např. 1024 nebo 1536 s malou ztrátou kvality).
- **Tiery**: Free (testy, bez SLA a private endpointu) · **Basic** (náš PoC, malé produkce) · Standard S1–S3 (produkce, víc indexů a dat) · Storage Optimized L1/L2 (hodně dat, méně dotazů). Tier nejde změnit za běhu, jen novou službou a přeindexováním.
- Za co dalšího se platí: semantic ranker (nad free limit), embeddingy a chat v Azure OpenAI (obvykle **dražší než samotný Search**), private endpointy, Document Intelligence.

---

## 7. Ingest: jak se data dostanou do indexu

**Push (náš přístup):** vlastní Python (`scripts/ingest.py`): extrakce textu (pypdf / Document Intelligence Layout) → chunking → embedding → upload do indexu přes REST. Plná kontrola nad chunkingem a metadaty, snadno se ladí na workshopu.

**Pull (indexer):** AI Search si sám čte Blob/SharePoint/SQL podle plánu, přes skillset (Text Split + Azure OpenAI Embedding = *integrated vectorization*) a sleduje změny i mazání. Méně kódu, méně kontroly; vhodné pro produkční pravidelnou synchronizaci.

**Vectorizer na indexu**: index sám převede textový dotaz na vektor, aplikace pak nemusí volat embedding model.

**Chunking** (podrobně v `Benchmark_chunkingu.md`): doporučení pro směrnice = `structure_parent` 600 + `expand_refs`. Obecně: úsek musí dávat smysl samostatně, mít nadpis/název dokumentu v kontextu a nesmí být tak velký, aby ředil relevanci.

**Proč stejný embedding model pro index i dotaz?** Vektory různých modelů jsou v různých „prostorech“; změna modelu = přeindexovat vše.

---

## 8. Bezpečnost

- **Bez API klíčů**: `disableLocalAuth: true`, jen Entra ID. Role:
  - *Search Index Data Reader*: aplikace (dotazy),
  - *Search Index Data Contributor*: ingest (zápis dokumentů),
  - *Search Service Contributor*: správa indexů a služby (ne data).
- **Síť**: private endpoint, veřejný přístup vypnutý nebo jen IP allowlist (`serviceAllowedIpRanges`).
- **Kdo co vidí (security trimming)**: AI Search nemá vlastní práva na dokumenty. Standardně se do indexu uloží pole se skupinami (`group_ids`) a aplikace přidá filtr podle skupin přihlášeného uživatele. Novější funkce umějí přebírat ACL z ADLS Gen2 / SharePointu (ověřit stav GA). V PoC to neřešíme, v produkci ano.
- **Data neopouštějí region**, šifrování v klidu (volitelně vlastním klíčem, CMK).

---

## 9. Metriky kvality: jak poznáme, že to funguje

Eval máme v `rag-app/eval/run_eval.py` (sada otázek `questions.csv` s očekávaným zdrojem a fakty).

### Metriky vyhledávání (retrieval), bez LLM, levné
| Metrika | Výpočet | Co říká |
|---|---|---|
| **hit@k / hit rate** | 1 když je správný dokument mezi top k, průměr přes otázky | Najde to vůbec správný dokument? |
| **MRR** | průměr 1/pořadí prvního správného (1. = 1, 2. = 0,5, nenalezen = 0) | Je správný úsek nahoře? |
| **facts recall** | kolik očekávaných faktů je v nalezených úryvcích | Má model k dispozici vše potřebné? |
| (recall@k, nDCG) | standardní IR metriky, nDCG zohledňuje stupeň relevance i pořadí | Pro hlubší srovnání |

### Metriky odpovědi (generation), LLM jako soudce
| Metrika | Co říká |
|---|---|
| **groundedness** (1–5) | Opírá se odpověď jen o dodané úryvky? Nízká = model si vymýšlí → zpřísnit prompt, prahovat reranker. |
| **correctness** | Shoduje se odpověď s očekávanou? |
| **citace OK** | Odkazují citace [n] na existující úryvky? |
| relevance, completeness | (Azure AI Foundry evaluátory, `azure_ai_eval.py`) Odpovídá na otázku? Je úplná? |

### Jak číst výsledky (diagnostika)
- **nízký hit rate** → problém vyhledávání: chunking, režim, analyzátor, `k`, filtry.
- **dobrý hit rate, nízké MRR** → dokument se najde, ale nízko: semantic ranker, rerank, váhy.
- **dobrý retrieval, nízká correctness** → problém v generování: prompt, málo kontextu (`top_k`), sousední úseky.
- **nízká groundedness** → halucinace: prompt „odpovídej jen z úryvků“, `MIN_RERANKER_SCORE`, kontrola odpovědi (`RAG_ANSWER_CHECK`).
- Měnit **vždy jen jeden parametr** a měřit na stejné sadě otázek (`eval/sweep.py`).

### Provozní metriky (Azure Monitor)
Latence dotazu, počet dotazů za sekundu (QPS), throttling (HTTP 503 = málo replik), velikost indexu a vektorová kvóta, počet dokumentů. Diagnostické logy → Log Analytics.

---

## 10. Rychlé odpovědi na „chytáky“

- **„Proč model nenašel odpověď, když je v dokumentu?“** Postupně: je dokument v indexu (`scripts/search.py`)? Je text správně vytažený (tabulky, skeny → Document Intelligence)? Je v nalezených úryvcích? Pokud ano, je problém v promptu, jinak ve vyhledávání.
- **„Je to přesné na 100 %?“** Ne. HNSW je přibližné a LLM se může splést; proto citace, groundedness a eval.
- **„Učí se to z našich dotazů?“** Ne. Index se mění jen ingestem, model se netrénuje. Data zůstávají v našem tenantu.
- **„Jak rychle se projeví nový dokument?“** Push: během sekund po uploadu. Indexer: podle plánu (např. každých 5 min).
- **„Co když dokument smažeme?“** U push musí aplikace smazat i jeho chunky (podle `source`). Indexer umí detekci mazání (soft delete).
- **„Kolik dokumentů to zvládne?“** Basic stačí na tisíce dokumentů; limit je spíš vektorová kvóta než počet dokumentů. Pro produkci S1 + kvantizace.
- **„Proč hybrid_semantic, když je pomalejší?“** Ranker přidá desítky až stovky ms, zato výrazně zlepší pořadí; v RAGu je kvalita kontextu důležitější než pár ms.
- **„Musí být všechno česky?“** Ne. Embeddingy i ranker jsou vícejazyčné, otázka česky najde i anglický manuál. Analyzátor `cs.microsoft` pomáhá jen fulltextu českých textů.
- **„Co je agentic retrieval / knowledge base?“** Novější funkce AI Search: LLM rozloží složitou otázku na víc dílčích dotazů, spustí je paralelně a výsledky sloučí. Princip stejný jako náš `RAG_QUERY_REWRITE=multi`, jen spravovaný službou.

---

## Odkazy
- Přehled: https://learn.microsoft.com/azure/search/search-what-is-azure-search
- Hybrid a RRF: https://learn.microsoft.com/azure/search/hybrid-search-ranking
- Semantic ranker: https://learn.microsoft.com/azure/search/semantic-search-overview
- Vektorové parametry (HNSW): https://learn.microsoft.com/azure/search/vector-search-ranking
- Kapacita a limity: https://learn.microsoft.com/azure/search/search-limits-quotas-capacity
- Komprese vektorů: https://learn.microsoft.com/azure/search/vector-search-how-to-configure-compression-storage
- RAG evaluace: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-llm-evaluation-phase
- Podrobnější podklad: `RAG_a_Azure_AI_Search.md` (ve stejné složce)
