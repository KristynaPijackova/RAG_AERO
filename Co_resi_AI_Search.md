# Co za nás řeší Azure AI Search a co zůstává na nás

Ve zkratce: **AI Search za nás řeší vyhledávací engine a jeho provoz. Kvalita RAGu zůstává na nás**: jak dokumenty rozřezat, co poslat modelu a jak to změřit.

---

## Co AI Search řeší za nás

### Vyhledávání

| Oblast | AI Search | Kdybychom to dělali sami |
|---|---|---|
| Fulltext | Invertovaný index, BM25, jazykové analyzátory včetně češtiny (lematizace) | Nasadit Elasticsearch/OpenSearch, nastavit český analyzátor, slovníky, stop slova |
| Vektorové hledání | HNSW, exhaustive KNN, kvantizace, rescoring | Vybrat a provozovat vektorovou DB (pgvector, Qdrant, FAISS…), ladit ji |
| Hybrid + RRF | Fulltext i vektory v jednom dotazu, sloučení podle pořadí, váhy | Dva dotazy do dvou systémů, slučování ve vlastním kódu |
| Semantic ranker | Hostovaný vícejazyčný cross-encoder od Microsoftu | Vybrat reranker (bge-reranker, Cohere), hostovat ho (ideálně GPU), škálovat |
| Filtry, fasety, řazení | Včetně pre-filteru u vektorů, aby filtr nevyprázdnil výsledky | Jen některé vektorové DB, kombinace s fulltextem je pracná |

### Data a ingest (pokud ho využijeme)

| Oblast | AI Search | Kdybychom to dělali sami |
|---|---|---|
| Indexery | Samy stahují z Blobu, SharePointu, SQL podle plánu, sledují změny i mazání | Vlastní synchronizace, hlídání změn a smazaných dokumentů |
| Integrated vectorization | Dělení textu a embeddingy ve službě, vectorizer při dotazu | Vlastní kód |

### Provoz

| Oblast | AI Search | Kdybychom to dělali sami |
|---|---|---|
| Infrastruktura | Servery, OS, patche, upgrady enginu odpadají | VM nebo cluster, zálohy, plánované upgrady |
| Škálování | Repliky a partitions posunutím čísla | Sharding, repliky, rebalancování clusteru |
| Dostupnost | SLA od 2 replik, replikace mezi zónami | Vlastní návrh HA a failoveru |
| Monitoring | Metriky a logy v Azure Monitor | Prometheus, Grafana, alerty |

### Bezpečnost a compliance

| Oblast | AI Search | Kdybychom to dělali sami |
|---|---|---|
| Identita | Entra ID a RBAC role, bez klíčů (`disableLocalAuth`) | Autentizace k enginu, správa tajemství |
| Síť | Private endpoint, IP pravidla | Síť, TLS, certifikáty |
| Šifrování | V klidu automaticky, volitelně vlastním klíčem (CMK) | Šifrování disků, správa klíčů |
| Certifikace | ISO, SOC, GDPR přebírá Azure, data zůstávají v regionu | Dokládat vlastní compliance |

---

## Co AI Search neřeší, je to na nás

| Oblast | Co to obnáší | U nás |
|---|---|---|
| Extrakce textu z PDF | Tabulky, skeny, struktura dokumentu | pypdf / Document Intelligence |
| Chunking | Jak dokument rozřezat a co k úsekům přidat. **Největší vliv na kvalitu** | `chunkers.py`, doporučeno `structure_parent` |
| Návrh indexu | Pole, metadata, analyzátor, semantic konfigurace | `index_definition` v `azure_clients.py` |
| Embedding model | Volba modelu a jeho volání (počítá Azure OpenAI, ne Search) | text-embedding-3-large |
| Generování odpovědi | Prompt, citace, „nevím“, kontrola halucinací | `rag.py`, `prompts/`, `RAG_ANSWER_CHECK` |
| Rozšíření kontextu | Přeformulování dotazu, sousední úseky, odkazy, LLM rerank | `RAG_QUERY_REWRITE`, `RAG_NEIGHBORS`, `RAG_EXPAND_REFS`, `RAG_LLM_RERANK` |
| Oprávnění na dokumenty | Search má jen filtry; pole se skupinami a filtr podle uživatele plníme sami | V PoC neřešeno |
| Evaluace | Testovací otázky, metriky, porovnávání nastavení | `eval/` |
| Historie a UI | Uložení konverzací, frontend | Cosmos DB, `static/` |

---

## Jak to podat zákazníkovi

> AI Search je hotový vyhledávací engine s hybridním hledáním, rerankerem a podnikovým zabezpečením jako služba. Bez něj bychom skládali a provozovali 3–4 komponenty: fulltextový engine, vektorovou databázi, reranker a synchronizaci dat. Navíc bychom sami řešili škálování, zálohy, patche a zabezpečení. Naše práce se díky tomu soustředí na to, co dělá kvalitu odpovědí: zpracování dokumentů, chunking, prompt a měření.

## Protiargumenty, které můžou zaznít

- **Cena**: platí se za search units nepřetržitě, i když se nic nehledá.
- **Méně kontroly**: nelze vyměnit ranker ani jemně ladit engine jako u vlastního Elasticsearch.
- **Vázanost na Azure.**
- Pro malý PoC by stačilo i pgvector v Postgresu. U podnikových dokumentů s požadavky na zabezpečení a provoz se spravovaná služba vyplatí.
