# Tahák: parametry Azure AI Search

Rychlý přehled parametrů: co dělají, kolik máme v rag-app a kdy je měnit. Podrobnosti v `Briefing_AI_Search_otazky.md`.

---

## 1. Vektorový index (HNSW)

HNSW = graf, ve kterém je každý úsek propojený se sousedy, ve více patrech (nahoře řídce, dole hustě). Hledání je **přibližné**: rychlé, ale občas mine nejbližší vektor.

| Parametr | Rozsah / výchozí | U nás | Co dělá | Kdy měnit |
|---|---|---|---|---|
| `m` | 4–10 / 4 | 4 | Počet sousedů každého vektoru v grafu. Víc = přesnější, víc paměti, pomalejší indexace | Hodně vektorů / vysoké dimenze a eval ukazuje míjení |
| `efConstruction` | 100–1000 / 400 | 400 | Kolik kandidátů se zvažuje **při stavbě** grafu. Víc = kvalitnější graf, pomalejší indexace (dotaz neovlivní) | Zřídka |
| `efSearch` | 100–1000 / 500 | 500 | Kolik kandidátů se prochází **při dotazu**. Víc = přesnější, vyšší latence | **První páka**, když vektory míjí úseky a latence je OK |
| `metric` | cosine, dotProduct, euclidean, hamming | cosine | Míra podobnosti. U OpenAI (normalizované vektory) dá cosine i dotProduct stejné pořadí | Neměnit; hamming jen pro binární vektory |

**Exhaustive KNN**: projde všechny vektory, 100% přesné, pomalé. Hodí se pro malé indexy nebo jako referenční měření (`exhaustive: true` v dotazu). Když vrací totéž co HNSW, problém není v HNSW, ale v chunkingu nebo embeddingu.

---

## 2. Velikost vektorů

| Volba | Co dělá | Poznámka |
|---|---|---|
| `dimensions` (u nás 3072) | text-embedding-3 umí vektor zkrátit (1536, 1024, 256) s malou ztrátou kvality | Menší index, levnější. Změna = smazat index a přeindexovat. Vždy změřit |
| Skalární kvantizace (int8) | Index ~4× menší, kvalita skoro stejná | Když dochází vektorová kvóta |
| Binární kvantizace | Index ~28–32× menší, větší ztráta kvality | Kompenzuje se rescoringem |
| Rescoring + oversampling | Hledá v komprimovaných vektorech s více kandidáty, pak přeřadí podle přesných vektorů | Zapínat spolu s kvantizací |
| `stored: false` (u nás zapnuto) | Vektor se neukládá pro vracení ve výsledcích | Šetří místo, hledání neovlivní |

Kvantizace je levnější cesta než přidávat partitions.

---

## 3. Kolik výsledků

| Parametr | U nás | Co dělá |
|---|---|---|
| `k` (`k_nearest_neighbors`) | `RAG_VECTOR_K` = 30 | Kolik sousedů vrátí **vektorová část** dotazu |
| `top` | `RAG_TOP_K` = 5 | Kolik výsledků vrátí **celý dotaz** = kolik úryvků dostane model |
| `maxTextRecallSize` | výchozí 1000 | Kolik kandidátů dodá do hybridu **fulltext**. Snížení zvýhodní vektory. Ladí se zřídka |

- `k` má být **větší** než `top`, jinak vektorová část dodá do slučování málo kandidátů.
- Semantic ranker přeřazuje **top 50**, Microsoft proto doporučuje `k` = 50. Naše 30 → **kandidát na sweep**.
- `top` 3–10: víc = víc kontextu, ale víc šumu a ceny; míň = riziko, že se nevejde celá odpověď. Volit podle facts recall proti groundedness.

---

## 4. Hybrid (RRF) a váhy

- Slučování: `Σ 1 / (60 + pořadí)` přes fulltext i vektory. Počítá jen s **pořadím**, ne se skóre.
- Skóre hybridu jsou malá (~0,01–0,05). To je normální.

| Parametr | U nás | Co dělá | Kdy měnit |
|---|---|---|---|
| `weight` (vektorový dotaz) | `RAG_VECTOR_WEIGHT` = 1 | Násobí příspěvek vektorů do RRF. 2 = dvojnásobná váha vektorů, <1 = víc fulltextu | ↑ hodně parafrází; ↓ hodně dotazů na kódy, čísla, názvy |

---

## 5. Fulltext (BM25)

| Parametr | Výchozí | Co dělá |
|---|---|---|
| `k1` | 1,2 | Saturace četnosti: jak rychle přestává pomáhat opakování slova. Nižší = rozhoduje hlavně, zda tam slovo **je** |
| `b` | 0,75 | Penalizace délky úseku. 0 = délka nehraje roli, 1 = plná penalizace. Při stejně velkých chuncích neladit |
| Analyzátor `cs.microsoft` | – | Převádí česká slova na základní tvar („letadla“ → „letadlo“). Změna = smazat index a přeindexovat |
| `searchFields` | content, title, context | Omezí fulltext na vybraná pole. `context` (název dokumentu, nadpisy) pomáhá najít úsek podle toho, kam patří |

---

## 6. Semantic ranker

- Přeřadí **top 50** výsledků. Čte otázku a úsek **společně**, proto pozná, zda úsek opravdu odpovídá (vektory jen porovnávají dva nezávisle spočítané vektory).
- **Semantic konfigurace**: `titleField` → `prioritizedContentFields` → `keywordsFields` (v pořadí důležitosti). Ranker čte z dokumentu omezený počet tokenů → krátké chunky s nadpisem na začátku pomáhají.

| `rerankerScore` | Význam |
|---|---|
| ~4 | Přímo odpovídá na otázku |
| ~3 | Relevantní |
| ~2 | Souvisí s tématem |
| ≤1 | Mimo |

- **Práh** `RAG_MIN_RERANKER_SCORE` (u nás 0 = vypnuto): 1,5–2 odfiltruje šum a sníží halucinace. Příliš vysoký → model často odpoví „nevím“.
- **Captions / answers**: zvýrazněné věty / krátké přímé odpovědi. V RAGu obvykle nepotřebujeme, odpověď skládá LLM.

---

## 7. Filtry

- OData výraz, např. `doc_type eq 'smernice' and date ge 2024-01-01`. Jen na polích `filterable`.
- `vectorFilterMode`:
  - **preFilter** (výchozí): nejdřív filtr, pak hledání → vrátí plný počet `k`.
  - **postFilter**: nejdřív hledání, pak filtr → rychlejší, ale může vrátit méně výsledků.
- Bezpečnost: pole `group_ids` + filtr podle skupin uživatele = každý vidí jen své dokumenty.

---

## Pořadí ladění

1. **Chunking a analyzátor** (největší vliv)
2. **Režim**: hybrid + semantic ranker
3. **`k` (30 → 50) a `top_k`**
4. **Práh rerankeru**
5. **Váha vektoru**
6. **HNSW** (`efSearch`, `m`), jen když exhaustive KNN ukáže, že HNSW míjí

Vždy měnit **jeden parametr** a měřit na **stejné sadě otázek** (`eval/sweep.py`).

---

## Co vyžaduje přestavbu indexu

Změna analyzátoru · počtu dimenzí · embedding modelu · typu nebo většiny atributů pole → smazat index (`scripts/reset_index.py`) a naindexovat znovu (`scripts/ingest.py`).
Bez přestavby: přidat pole, semantic konfigurace, parametry dotazu (`k`, `top`, `weight`, práh, filtry).
