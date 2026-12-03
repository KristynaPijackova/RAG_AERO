# Hackathon RAG – plán přípravy

Hackathon 3.–4. 12. 2026 · aktualizováno 2. 12. 2026 · Kristýna · živá verze: https://claude.ai/artifact/3Ea9VD4bx5f8Qj1pAZmZuB

Základ už existuje ve složce `rag-app`: FastAPI backend, HTML frontend s nahráváním a citacemi a REST klienti pro Azure OpenAI, AI Search a Storage přes Entra ID. Příprava proto znamená rozdělit kód na samostatné parametrizovatelné funkce a doplnit chybějící části, ne stavět od nuly. Infrastruktura je hotová v `infra/` a popsaná v `NAVOD.md`.

**Stav k 30. 11.:** úpravy kódu jsou hotové a otestované offline (64 testů s maketou Azure + kontrola frontendu v prohlížeči). Zbývá nasadit na prostředí LP, ověřit proti skutečným službám a dodat otázky a dokumenty od LP. Původní verze je zálohovaná v `rag-app_zaloha_2026-11-30`.

## Na první pohled

![Architektura](Plan_pripravy_architektura.png)

Zvýrazněné moduly jsou samostatné funkce nad službami Azure. Frontend je volá přes API, CLI skripty z notebooku (`rag.ps1`) přímo; služby jsou dostupné jen z VNET a z IP v allowlistu. Document Intelligence zatím v infrastruktuře není.

## Co už je a co chybí

Funkční RAG už běží; největší mezery jsou natvrdo zadané parametry, chybějící evaluace a nemožnost volat funkce samostatně.

| Oblast | V `rag-app` dnes | Chybí pro workshop |
| --- | --- | --- |
| Azure OpenAI | `embed()` po dávkách 64, `chat()`, Entra ID tokeny | retry na 429, streaming, logování tokenů |
| AI Search | `ensure_index()` (vektor 3072, HNSW, semantic), `index_documents()`, `search(body)` | `delete_index()`, `search()` s parametry `mode`, `top_k`, `filter`; pole `doc_type`, `date` |
| Extrakce a chunking | PDF, DOCX (vč. tabulek), TXT/MD/CSV; chunk 2000 znaků, překryv 300, řez na konci věty | chunking podle nadpisů, náhled chunků, OCR skenů |
| RAG odpověď | hybrid + semantic s fallbackem, top 5, citace, historie 6 zpráv, český prompt | prompt v souboru, parametry z configu |
| Evaluace | nic | sada otázek + skript X / N |
| Samostatné volání | jen přes web | CLI skripty z notebooku (`rag.ps1`) |
| Frontend | HTML + JS: upload, seznam dokumentů, chat, klikací citace se skóre, Easy Auth | panel parametrů, debug úryvků, zpětná vazba |
| Infrastruktura | hotová (`infra/`, `deploy.ps1`, `NAVOD.md`) | Document Intelligence, pokud bude v rozsahu |

## Cíl a definice hotovo

Hotovo = na prostředí LP běží upravená `rag-app`, parametry vyhledávání jdou měnit bez změny kódu a každou funkci jde spustit z notebooku skriptem.

- Každá funkce má docstring, typové anotace a ukázku volání.
- Parametry (chunk, top_k, mód, prompt) jsou v configu nebo env, ne v konstantách.
- Místa k ladění na workshopu jsou označená komentářem `# WORKSHOP:`.

| Role | Odpovídá za |
| --- | --- |
| Vývoj (My) | úpravy `rag-app`, skripty, evaluace, nasazení |
| Podpora (já) | zadání, review z pohledu účastníka, podklady, směřování na workshopu |
| LP | vzorek dokumentů a sada testovacích otázek |

## Cílová struktura kódu

Stavba na stávajících souborech: `azure_clients.py` zůstává, z `rag.py` se vyčlení chunking a přibudou config, skripty a evaluace.

```
rag-app/
├── app/
│   ├── config.py          # NOVÉ: parametry z env + výchozí hodnoty
│   ├── azure_clients.py   # existuje: OpenAI, Search, Blob
│   ├── chunking.py        # NOVÉ: extrakce + chunking (vyčleněno z rag.py)
│   ├── rag.py             # existuje: ingest, retrieve, answer
│   ├── prompts/system.md  # NOVÉ: systémový prompt
│   └── main.py            # existuje: FastAPI
├── static/index.html      # existuje: frontend
├── scripts/               # NOVÉ: CLI (spouští rag.ps1 z notebooku)
└── eval/                  # NOVÉ: otázky + skript
```

## Azure OpenAI (`app/azure_clients.py`)

- [x] `embed(texts)` po dávkách 64, Entra ID token s cache
- [x] `chat(messages)` přes v1 API, `max_completion_tokens` 4000
- [x] Retry s exponenciálním backoffem na 429 a 5xx (respektuje `Retry-After`) u všech volání
- [x] `chat_stream(messages)` + endpoint `/api/chat/stream` (NDJSON)
- [x] `embed_query(text)`
- [x] Spotřeba tokenů do logu (`TOKENS …`)

## Azure AI Search (`app/azure_clients.py`, `app/rag.py`)

- [x] `ensure_index()`: vektor 3072, HNSW, semantic config; u existujícího indexu doplní chybějící pole
- [x] `index_documents()`, `delete_source()`, `list_documents()`
- [x] Pole `doc_type` a `date` (filtrovatelná), `list_doc_types()` pro filtr ve frontendu
- [x] `delete_index()`, `index_stats()`
- [x] `rag.search(query, mode, top_k, filter)`: `keyword` | `vector` | `hybrid` | `hybrid_semantic` s fallbackem
- [ ] Ověřit limit semantic rankeru (free = 1 000 dotazů/měs.) při opakované evaluaci na prostředí LP [Vývoj]

## Extrakce a chunking (`app/chunking.py`)

- [x] `extract()`: PDF po stránkách, DOCX včetně tabulek a nadpisů (→ markdown `#`), TXT/MD/CSV
- [x] Extrakce a chunking přesunuté do `chunking.py`
- [x] `chunk_fixed()` a `chunk_by_headings()`, parametry z configu nebo z volání
- [x] `doc_type` z názvu `TYP__nazev.pdf` nebo zadaný při nahrání; `date` z metadat PDF/DOCX
- [x] `preview_chunks()` a skript `chunks`
- [ ] Rozhodnout OCR pro skeny: Document Intelligence (dopsat do `ai.bicep` + PE) nebo vybrat jen textové dokumenty [Vývoj + LP]

## RAG odpověď, CLI skripty a evaluace

Služby jsou dostupné jen z VNET a z IP v allowlistu (`deploy.ps1 -AllowMyIp` / `-ServiceAllowedIpRanges`), takže samostatné volání funkcí na workshopu znamená skripty `rag.ps1` z notebooku, jehož IP je v allowlistu. Jump box ani Bastion se nepoužívají.

- [x] `ingest()` a nově `reindex_all()`: smaže index a znovu zpracuje všechny originály z Blob Storage
- [x] Prompt v `app/prompts/system.md`, čte se při každém dotazu
- [x] `answer()` / `answer_stream()` s parametry `mode`, `top_k`, `filter` a debug výstupem
- [x] Skripty `ask`, `search` (`--compare`), `chunks`, `ingest` (`--from-blob --reset`), `stats`, `reset_index`
- [x] `rag.ps1` (kořen projektu) načte konfiguraci z webové Container App a spustí skript lokálně pod `az login` účtem (role skupiny vývojářů)
- [x] `eval/run_eval.py`: správnost (LLM-as-judge), nalezení zdroje, skóre X / N, porovnání s minulým během, CSV pro Excel
- [ ] `eval/questions.csv` naplnit otázkami od LP (teď jsou tam 2 vzorové) [LP + Podpora]

## Frontend (`static/index.html`)

Stávající HTML + JS frontend bez buildu zůstává; Streamlit by znamenal přepis bez přínosu.

- [x] Nahrávání více souborů (nově s typem dokumentu), seznam dokumentů, mazání
- [x] Chat s historií, klikací citace se zdrojem, stránkou, úryvkem a skóre
- [x] Přihlášení přes Easy Auth
- [x] Panel *Vyhledávání*: režim, počet úryvků, filtr typu dokumentu (pamatuje si volbu)
- [x] Panel *Chunking*: strategie, délka, překryv + tlačítko *Přeindexovat všechny dokumenty*
- [x] Debug: vrácené úryvky a celý prompt
- [x] Streamovaná odpověď (lze vypnout)
- [x] Zpětná vazba palec nahoru/dolů do logu

## Podklady pro workshop a generálka

- [x] Mapa funkcí: soubor → funkce → co dělá → co se na ní ladí [Podpora]
- [x] Zadání úloh: porovnat chunking, porovnat módy vyhledávání, upravit prompt, přidat filtr, zlepšit skóre evaluace [Podpora]
- [x] Troubleshooting tahák pro aplikaci; infrastrukturní problémy už pokrývá kapitola 8 v `NAVOD.md` [Podpora + Vývoj]
- [ ] Review kódu z pohledu účastníka: je jasné, kde co změnit? [Podpora]
- [ ] Vzorek dokumentů a 15–20 testovacích otázek od LP [LP]
- [ ] Generálka před hackathonem (nejpozději 2. 12.): hello-world test (`hello/`), nasazení upravené `rag-app` přes `deploy-app.ps1`, skripty z notebooku (`rag.ps1`), baseline evaluace [Podpora + Vývoj]
- [ ] Záloha: běžící kopie v naší testovací subscription [Vývoj]

## Otevřené otázky

- [ ] Kdo z nás úpravy `rag-app` dělá a do kdy?
- [ ] Budou účastníci pouštět skripty ze svých notebooků (pak potřebujeme jejich veřejné IP do allowlistu), nebo jen ladit přes frontend?
- [ ] Síťaři: peering do hubu, centrální Private DNS zóny, egress přes firewall (UDR)?
- [ ] Je Document Intelligence v rozsahu, nebo vybíráme jen textové dokumenty?
- [ ] Stačí free limit semantic rankeru (1 000 dotazů/měs.) na opakované evaluace?
