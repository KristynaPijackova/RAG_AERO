# RAG chatbot nad Azure AI Search

Frontend (chat + nahrávání dokumentů + nastavení) a backend (FastAPI) v jednom kontejneru.
Běží v Container App uvnitř VNET a na Azure OpenAI, AI Search i Storage chodí přes private endpointy
a managed identitu, bez API klíčů. Skripty (ingest, eval…) běží z notebooku přes `../rag.ps1`.

## Jak to funguje

```
Nahrání dokumentu (PDF/DOCX/TXT/MD/CSV)
  → extrakce textu (pypdf / python-docx; nadpisy DOCX → markdown #)       chunking.extract()
  → úseky: pevná délka (2 000 znaků, překryv 300) nebo podle nadpisů     chunking.make_chunks()
  → embeddingy text-embedding-3-large (3072 dimenzí)                      azure_clients.embed()
  → originál do Blob Storage (kontejner documents)
  → úseky do indexu "docs" (vytvoří se / doplní sám)                      rag.ingest()

Dotaz
  → vyhledávání: keyword | vector | hybrid | hybrid_semantic (výchozí)    rag.search()
  → top 5 úseků + systémový prompt (app/prompts/system.md) + historie     rag.build_messages()
  → gpt-5.1 odpoví jen z úseků, s citacemi [1] … [5]                       rag.answer() / answer_stream()
```

Když sémantický reranker není k dispozici (Basic tier má 1 000 dotazů/měs. zdarma), aplikace
automaticky přejde na čisté hybridní vyhledávání. Režim je vidět u zdrojů pod odpovědí.

## Soubory

| Soubor | Obsah |
|---|---|
| [app/config.py](app/config.py) | Všechny parametry (chunking, vyhledávání, prompt) – přepisují se env proměnnými |
| [app/prompts/system.md](app/prompts/system.md) | Výchozí systémový prompt (čte se při každém dotazu) |
| [app/prompty.py](app/prompty.py) | Všechny prompty: úprava na stránce /prompty (Admin), osobní test a návrhy uživatelů |
| [app/azure_clients.py](app/azure_clients.py) | REST volání OpenAI / Search / Storage s Entra ID tokeny, retry na 429, streaming |
| [app/chunking.py](app/chunking.py) | Extrakce textu a metadat, základní strategie (fixed, headings), náhled úseků |
| [app/chunkers.py](app/chunkers.py) | Registr 7 strategií chunkingu (tokens, sentences, recursive, semantic, parent_child …) a obohacení úseků |
| [app/tokens.py](app/tokens.py) | Počítání a dělení po tokenech (tiktoken) |
| [app/cu.py](app/cu.py) | Extrakce přes Content Understanding prebuilt-layout (OCR, tabulky, nadpisy z PDF) – `RAG_EXTRACTOR=cu` |
| [app/docintel.py](app/docintel.py) | Původní extrakce přes Document Intelligence (`RAG_EXTRACTOR=docintel`, pro srovnání) |
| [docs/TECHNICKY_PRUVODCE.md](docs/TECHNICKY_PRUVODCE.md) | **Technický průvodce**: všechny techniky, parametry, evaluace, odkazy na MS Learn |
| [app/zmeny.py](app/zmeny.py), [app/zmeny_api.py](app/zmeny_api.py), [static/zmeny.html](static/zmeny.html) | Změny v předpisu: detekce vyznačených změn (PDF zvýraznění/anotace, DOCX revize), kontrola a schválení správcem (`/zmeny`) |
| [app/rag.py](app/rag.py) | Indexace, přeindexování, vyhledávání (4 režimy + filtry), odpověď |
| [app/indexy.py](app/indexy.py) | Více indexů a kontejnerů: registr (`nastaveni/indexy.json`), výchozí index pro všechny, přístup k dalším podle app rolí / skupin / UPN; v chatu jde hledat ve více indexech najednou (hlavička `X-Rag-Indexes`), nahrání a přeindexování volí cílový index a kontejner. API `/api/indexes*`, `/api/containers` |
| [app/main.py](app/main.py) | API (viz níže) |
| [static/index.html](static/index.html) | Frontend (bez buildu, čisté HTML + JS) |
| [scripts/](scripts/) | CLI pro samostatné volání funkcí (`ask`, `search`, `chunks`, `ingest`, `stats`, `reset_index`) |
| [eval/](eval/) | Sada otázek, `run_eval.py` (hit@k, MRR, správnost, groundedness), `sweep.py`, `generate_questions.py`, `azure_ai_eval.py` |

API: `POST /api/chat`, `POST /api/chat/stream` (NDJSON), `POST /api/upload`, `POST /api/reindex`
(spustí přeindexování na pozadí, vrátí 202; průběh `GET /api/reindex` – stav je i v blobu `_rag-reindex/status.json`,
protože ingress Container Apps ukončí požadavek po 240 s), `GET /api/documents`, `DELETE /api/documents/{name}`,
`GET /api/config`, `GET /api/stats`, `POST /api/feedback`.

## Co se ladí na workshopu

Místa jsou v kódu označená `# WORKSHOP:`.

| Co | Kde |
|---|---|
| Režim vyhledávání, počet úryvků, filtr typu dokumentu | panel *Vyhledávání* ve frontendu, nebo `--mode`, `--top-k`, `--doc-type` ve skriptech |
| Chunking (strategie, délka, překryv) | panel *Chunking* → *Přeindexovat všechny dokumenty*, nebo `ingest --from-blob --strategy headings --size 1200` (za provozu po dokumentech; `--reset` smaže index – jen při nekompatibilní změně schématu) |
| Prompt (tón, jazyk, „nevím“) | stránka /prompty (bez nasazení), nebo výchozí `app/prompts/system.md` a nasadit |
| Výchozí hodnoty | env proměnné `RAG_CHUNK_STRATEGY` (výchozí `structure_parent`), `RAG_EXPAND_REFS`, `RAG_CHUNK_CHARS`, `RAG_CHUNK_OVERLAP`, `RAG_SEARCH_MODE`, `RAG_TOP_K`, `RAG_VECTOR_K`, `RAG_HISTORY_MESSAGES` |
| Typ dokumentu | při nahrání (pole ve frontendu, `--doc-type`), nebo název souboru `TYP__nazev.pdf` |

Zapnutý *Debug* ve frontendu ukáže vrácené úryvky a celý prompt poslaný modelu.
Zpětná vazba 👍/👎 jde do logu (`ContainerAppConsoleLogs_CL | where Log_s has "FEEDBACK"`),
spotřeba tokenů taky (`where Log_s has "TOKENS"`).

## Cvičiště otázek (`/trenink`)

Stránka pro uživatele, kteří se učí ptát RAG asistenta. Odkaz je v levém panelu chatbota.
Nad převyprávěním čtyř knih (Pýcha a předsudek, Pán prstenů, Saturnin, Malý princ) ukazuje,
které úryvky Search našel, které dostal model (top K), odpověď s citacemi a hodnocení otázky 1–5.

- Vlastní index `trenink-knihy` (český analyzér `cs.microsoft`), oddělený od dokumentů v `docs`.
  Vytvoří a naplní se sám při prvním dotazu (35 úryvků = jedno volání embeddingů).
- Data: [app/trenink_data.json](app/trenink_data.json), logika: [app/trenink.py](app/trenink.py),
  stránka: [static/trenink.html](static/trenink.html).
- Po změně dat: `POST /api/trenink/reset` (smaže a znovu naplní index).
- Výchozí režim je `hybrid` bez semantic rankeru, protože free kvóta (~1 000 dotazů/měs.) je sdílená
  s chatbotem. Semantic si uživatel zapne ručně.
- Env: `RAG_TRAINING_INDEX` (výchozí `trenink-knihy`), `RAG_TRAINING_ANALYZER` (`cs.microsoft`, prázdné = standardní),
  `RAG_TRAINING_MODE` (`hybrid`).
- Dotazy jdou do logu (`ContainerAppConsoleLogs_CL | where Log_s has "TRENINK"`).

- U každého dotazu je vidět surový dotaz do AI Search a jeho odpověď (JSON) a přesný prompt pro model.
  Otázka se po každém dotazu automaticky ohodnotí a stránka nabídne vylepšenou formulaci.

API: `GET /api/trenink/books`, `POST /api/trenink/search`, `POST /api/trenink/ask` (NDJSON),
`POST /api/trenink/evaluate`, `POST /api/trenink/reset`.

## Náhled dokumentu se zvýrazněním zdroje

V chatu jde otevřít originál dokumentu v panelu vpravo (na užší obrazovce přes celou šířku):

- **štítek citace** v odpovědi (např. `A · s. 2`) → dokument se otevře na dané straně a zvýrazní se úryvky,
  ze kterých odpověď vychází (citované v textu odpovědi); šipkami ‹ › se přechází mezi nimi,
- ve zdrojích **📄 Otevřít dokument** a u úryvku **Zobrazit v dokumentu**,
- v seznamu dokumentů vlevo **📄** = celý dokument bez zvýraznění.

PDF se zobrazuje přes PDF.js (stránky + textová vrstva, stažené při buildu image do `static/vendor/pdfjs`,
jinak z cdnjs). DOCX/TXT/MD se zobrazí jako text po stranách ze stejné extrakce jako při indexaci. Zvýraznění
hledá věty úryvku v textu stránky bez ohledu na mezery a velikost písmen, takže drobné rozdíly v extrakci nevadí;
nadpisová cesta „A › B“ z chunkingu se nehledá (v originále není).

API: `GET /api/documents/{name}/file` (originál, inline), `GET /api/documents/{name}/text` (text po stranách);
citace v `/api/chat` obsahují pole `text` s celým úsekem.

## Porovnání chunkingu (`/chunking`)

Jeden dokument rozdělený 1–4 strategiemi vedle sebe; do indexu se nic nezapisuje. Dokument se vybere
z úložiště (stejné originály, ze kterých se indexuje) nebo nahraje jen pro náhled. Stránka ukáže:

- souhrn: počet úseků, délky ve znacích a tokenech, kolik dostane model (u small-to-big celý článek),
  kolik úseků končí uprostřed věty a kolik textu je v indexu navíc (překryv),
- mapu úseků (šířka = délka, oranžová hrana = řez uprostřed věty, klik = přejít na úsek),
- hledání textu napříč strategiemi – ukáže, ve kterých úsecích je např. „5 km/h“ (fakt rozdělený
  do dvou úseků je hned vidět),
- sloupce s úseky: strana, nadpis, kontext k embeddingu, celý text a u `parent_child`/`structure_parent`
  i celý článek, který dostane model.

Dražší strategie (`semantic`, `propositions`) volají Azure OpenAI, proto se musí povolit zaškrtávátkem.
Odkaz s předvybraným dokumentem: `/chunking?file=<název>`. Logika je v [app/chunk_preview.py](app/chunk_preview.py),
stránka v [static/chunking.html](static/chunking.html). API: `GET /api/chunking/files`,
`POST /api/chunking/compare` (form: `blob` nebo `file`, `configs` JSON, `enrich` none|title).

## Náhled do AI Search (`/nahled`)

Jen pro čtení: schéma indexu (pole a atributy, analyzér, vektorové a sémantické nastavení), počet záznamů
a velikost a prohlížeč uložených úseků s filtry podle dokumentu, typu a textu, včetně surového JSON.
Povolené jsou jen indexy této aplikace (`docs` a `trenink-knihy`). U každého úseku jde rozbalit i vektor
`contentVector` (pole je `stored` + `retrievable`; index vytvořený před touto změnou ho nevrací, je potřeba ho smazat a naplnit znovu). Logika je v [app/nahled.py](app/nahled.py), stránka v [static/nahled.html](static/nahled.html).

API: `GET /api/nahled/indexes`, `GET /api/nahled/{index}/schema`, `GET /api/nahled/{index}/documents`.

## Přihlášení a role

Režim určuje env `AUTH_MODE` (kód v `app/auth.py`):

| `AUTH_MODE` | Přihlášení | Role |
|---|---|---|
| `entra` | Entra ID přímo v aplikaci (MSAL, `/auth/login`) | **Admin** / **Uživatel** podle claimů tokenu; bez role → 403 |
| `basic` (výchozí, když je `APP_PASSWORD`) | společné jméno a heslo | všichni Admin |
| `off` (výchozí bez `APP_PASSWORD`) | žádné (lokální vývoj) | všichni Admin |

### Entra ID: konfigurace (MSAL)

Přihlášení dělá aplikace sama knihovnou MSAL (OpenID Connect, authorization code flow s PKCE), Easy Auth je vypnutý.
Nepřihlášený uživatel je přesměrován na `/auth/login` → login Microsoftu → `/auth/callback` → zpět na původní stránku.
Bez vyskakovacích oken, jen přesměrování v rámci stránky. Po přihlášení si aplikace uloží do podepsané cookie
`rag_session` (HttpOnly, Secure, SameSite=Lax) jen object ID, jméno a roli – žádné tokeny.

| Env proměnná | Hodnota | V Container App |
|---|---|---|
| `AUTH_MODE` | `entra` | hodnota |
| `SSO_CLIENT_ID` | Application (client) ID app registrace | odkaz na KV secret, např. `AgentNorma-rag-app-sso-app-id` |
| `SSO_TENANT_ID` | Directory (tenant) ID | odkaz na KV secret, např. `AgentNorma-rag-app-sso-tenant-id` |
| `SSO_CLIENT_SECRET` | client secret app registrace | odkaz na KV secret, např. `AgentNorma-rag-app-sso-secret` |
| `AUTH_ADMIN`, `AUTH_USER` | role, viz níž | hodnota nebo odkaz na KV |
| `SESSION_SECRET` | volitelné – klíč pro podpis cookie; bez něj se odvodí ze `SSO_CLIENT_SECRET` | odkaz na KV |
| `SESSION_HOURS` | volitelné – platnost přihlášení, výchozí `8` | hodnota |
| `SSO_REDIRECT_URI` | volitelné – výchozí `https://<adresa aplikace>/auth/callback` | hodnota |

- **App registrace → Authentication → Web → Redirect URIs:** `https://<fqdn>/auth/callback`. ID tokens zaškrtávat netřeba
  (kód se mění za tokeny na serveru). `deploy.ps1` ji doplní sám. Front-channel logout URL nechte prázdné.
- **Odhlášení** (`/auth/logout`) smaže jen cookie aplikace, účet Microsoft zůstane přihlášený (`SSO_LOGOUT=app`, výchozí).
  `SSO_LOGOUT=microsoft` odhlásí i z účtu Microsoft – pak přidejte redirect URI `https://<fqdn>/auth/odhlaseno`.
- Odkaz na Key Vault v Container App: **Settings → Secrets → Add → Key Vault reference** (identita aplikace,
  URL bez verze), pak u env proměnné **Source = Reference a secret**. Změna v KV se projeví po restartu revize.
- Nový client secret = všichni se přihlásí znovu (cookie je podepsaná klíčem odvozeným ze secretu), pokud není nastavený `SESSION_SECRET`.
- Kontejner musí mít odchozí přístup na `login.microsoftonline.com` (stejně jako dřív Easy Auth).
- Vypršení přihlášení: stránky přesměrují na login, API vrátí 401 s hlavičkou `X-Login-Required` a `static/role.js` přesměruje.
- Přes `deploy.ps1` (vše z Key Vaultu):
  ```powershell
  ./deploy.ps1 ... -EntraClientIdKvName AgentNorma-rag-app-sso-app-id -EntraTenantIdKvName AgentNorma-rag-app-sso-tenant-id -EntraClientSecretKvName AgentNorma-rag-app-sso-secret
  ```
  Secrety v jiném Key Vaultu než v tom z nasazení: `-SsoKeyVaultName <kv>` (identita aplikace na něm potřebuje
  Key Vault Secrets User a musí být dostupný z VNET).

### Entra ID: Admin a Uživatel

- `AUTH_ADMIN`, `AUTH_USER` – seznam hodnot oddělených čárkou, porovnává se s claimy `roles` (app role)
  a `groups` (object ID skupin) a `oid` (object ID uživatele) z ID tokenu. Výchozí `Admin` / `Uzivatel` = názvy app rolí.
  Konkrétního člověka udělá správcem jeho object ID, např. `AUTH_ADMIN="Admin,9f8e...-user-oid"` (Admin má přednost).
  Log po přihlášení (`AUTH přihlášen ... | roles=[...] groups=[...]`) ukazuje, co token opravdu obsahuje.
  Se skupinami místo app rolí: v app registraci zapnout claim `groups` a dát sem object ID skupin.
- **Admin** smí všechno. **Uživatel** vidí chat, zdroje a dokumenty, testovací scénáře a výsledky evaluací,
  může spouštět evaluace a porovnávat chunking. **Nesmí** nic, co mění index nebo úložiště: nahrávat a mazat dokumenty,
  synchronizovat, přeindexovat, nahrávat / mazat / upravovat sady scénářů, mazat běhy, resetovat index cvičiště.
- Kontrolu dělá backend (endpointy s `dependencies=ADMIN` v `app/main.py`, jinak 403). Frontend
  (`static/role.js`) jen skrývá prvky s třídou `admin-only`.
- Změna role se projeví po odhlášení (`/auth/logout`) a novém přihlášení.
- **Historie konverzací** (Cosmos DB, `app/history.py`) je klíčovaná object ID uživatele z tokenu
  (`userId = "entra:<oid>"`), takže přežije změnu UPN. Čitelné jméno je v poli `userName` (i v logu `FEEDBACK`).
  Hlavička `X-Client-Id` z prohlížeče se v režimu `entra` ignoruje (šla by podvrhnout); bez object ID se historie
  neuloží a `/api/conversations` vrátí 401. V režimech `basic` / `off` zůstává historie podle ID prohlížeče
  (`client:<X-Client-Id>`) – historie z nich se po přepnutí na `entra` nezobrazí.
- `-AuthAdmin` / `-AuthUser` (nebo `-AuthAdminKvName` / `-AuthUserKvName`) v `deploy.ps1` nastaví env proměnné výše.

### Společné jméno a heslo (`basic`)

Celá aplikace (stránky i API) je za HTTP Basic přihlášením, jedno jméno a heslo pro všechny.
Volná je jen `/api/health`. Prohlížeč zobrazí vlastní přihlašovací okno a pamatuje si ho do zavření.

- Jméno: env `APP_USER` (nastaveno `hackathon`), heslo: env `APP_PASSWORD` → Container App secret `app-password`.
- Aktuální přístupové údaje jsou v `../pristup_aplikace.txt` (lokálně, nesdílet veřejně).
- Bez `APP_PASSWORD` je přihlášení vypnuté (lokální vývoj).
- Změna hesla:
  ```powershell
  az containerapp secret set -g rg-lp-rag -n ca-lp-rag-web --secrets "app-password=<NOVE_HESLO>"
  az containerapp revision restart -g rg-lp-rag -n ca-lp-rag-web --revision <AKTIVNI_REVIZE>
  ```
- Pozor: nové nasazení infrastruktury přes `deploy.ps1` (Bicep) secret a env proměnné přepíše. Po něm je nastavte znovu
  (`az containerapp update --set-env-vars APP_USER=hackathon APP_PASSWORD=secretref:app-password`).
- Je to jednoduchá ochrana pro hackathon. Pro produkci patří přihlášení přes Entra ID (viz výše a NAVOD.md 4.7).

## Nasazení

Z kořene projektu (Docker Desktop; build běží lokálně, pro push si skript dočasně přidá IP notebooku do pravidel ACR
a po push ji zase odebere – stejně jako DevOps pipeline):

```powershell
./deploy-app.ps1 -SubscriptionId <SUB_ID> -ResourceGroup rg-lp-rag -AppDir ./rag-app
```

## Skripty z notebooku

Služby přijímají provoz jen z VNET a z IP v allowlistu. Skripty proto běží z vašeho notebooku přes `../rag.ps1`
(v kořeni projektu): načte env proměnné z webové Container App, vynechá `AZURE_CLIENT_ID` (použije se váš `az login`
účet s rolemi skupiny vývojářů) a spustí `python -m …` lokálně ve složce `rag-app` (s `rag-app/.venv`, pokud existuje).

Předpoklady: IP notebooku v allowlistu (`./deploy.ps1 … -AllowMyIp`), Python 3.11+,
`python -m pip install -r rag-app/requirements.txt`. Soubory se zadávají lokální cestou.

```powershell
./rag.ps1 -ResourceGroup rg-lp-rag stats                                        # stav indexu a konfigurace
./rag.ps1 -ResourceGroup rg-lp-rag ask "Kdo schvaluje výjimky?" --debug         # odpověď s citacemi + prompt
./rag.ps1 -ResourceGroup rg-lp-rag search "Kdo schvaluje výjimky?" --compare    # úryvky ve všech 4 režimech
./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob smernice.docx --strategy headings --size 1200  # náhled chunkingu (originál z úložiště)
./rag.ps1 -ResourceGroup rg-lp-rag ingest C:\data --doc-type smernice           # nahrát soubory z lokální složky
./rag.ps1 -ResourceGroup rg-lp-rag ingest --from-blob --size 1200               # přeindexovat vše z úložiště za provozu (--reset = smazat index)
./rag.ps1 -ResourceGroup rg-lp-rag eval --questions C:\data\questions.csv --label baseline   # výsledky v rag-app/eval/results
./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob smernice.docx --compare        # všechny strategie chunkingu vedle sebe
./rag.ps1 -ResourceGroup rg-lp-rag eval --retrieval-only --label chunk-2000     # jen vyhledávání (hit@k, MRR) – rychlé
./rag.ps1 -ResourceGroup rg-lp-rag sweep C:\data\sweep.json                     # kombinace chunkingu × vyhledávání (vzor eval/sweep_example.json)
./rag.ps1 -ResourceGroup rg-lp-rag genq -n 20 --out C:\data\q_synt.csv          # syntetické testovací otázky
./rag.ps1 -ResourceGroup rg-lp-rag ask "Můžu dostat kartu bez školení?" --expand-refs   # dohledá i odkazované § / články
./rag.ps1 -ResourceGroup rg-lp-rag ask "Kolik se platí za ztrátu?" --source smernice__navstevy-a-doprovod.pdf   # jen v jedné směrnici
./rag.ps1 -ResourceGroup rg-lp-rag ask "Kdo schvaluje výjimky?" --check fix      # ověří tvrzení proti úryvkům, nepodložená opraví
./rag.ps1 -ResourceGroup rg-lp-rag search "únik paliva" --neighbors 1             # + sousední úseky (pokračování textu)
./rag.ps1 -ResourceGroup rg-lp-rag search "rychlost v hangáru" --llm-rerank        # přeřazení 15 kandidátů chat modelem (skóre 0–3)
```

Benchmark chunkingu pro směrnice a návody: `python -m eval.chunk_benchmark` (lokálně, bez Azure),
výsledky a postup ostrého měření v `../Benchmark_chunkingu.md`.

Všechny techniky a parametry podrobně: [docs/TECHNICKY_PRUVODCE.md](docs/TECHNICKY_PRUVODCE.md).

Skripty může spouštět každý účastník ze svého notebooku, pokud je jeho IP v allowlistu.
Vlastní prompt bez nasazení: před spuštěním nastavit `$env:RAG_PROMPT_FILE = 'C:\data\system.md'`
(platí jen pro skripty spuštěné v tomtéž okně PowerShellu).
Zadání úloh a tahák: `../Workshop_zadani_uloh_a_tahak.md`.

## Vyhodnocení kvality

`eval/questions.csv` (oddělovač `;`, UTF-8): `id;otazka;ocekavana_odpoved;zdroj`.
`ocekavana_odpoved = NEVÍ` znamená, že správně je odmítnout. `zdroj` = část názvu souboru s odpovědí.
Skript hodnotí správnost (LLM-as-judge: správně / částečně / špatně) a zda byl nalezen správný zdroj,
vypíše `Skóre X / N` a porovná s minulým během. CSV s výsledky se otevře rovnou v Excelu.

## Lokální spuštění

Chunking jde zkoušet bez Azure: `python -m scripts.chunks soubor.docx --strategy headings`.
Aplikace z notebooku: zkopírujte `.env.example` jako `.env`, doplňte endpointy a spusťte
`python -m uvicorn app.main:app --reload --port 8000 --env-file .env` (služby musí mít vaši IP v allowlistu).
Celá aplikace lokálně jen UI (Azure služby jsou zvenku nedostupné):

```powershell
docker build -t rag-app .
docker run -p 8080:80 rag-app
```

## Ladění

```powershell
az containerapp logs show -n ca-lp-rag-web -g rg-lp-rag --follow
```

## Konfigurace (env proměnné, nastavuje je Bicep)

Přehled všech proměnných s výchozími hodnotami je v [`.env.example`](.env.example).
`AZURE_OPENAI_ENDPOINT`, `AZURE_OPENAI_CHAT_DEPLOYMENT`, `AZURE_OPENAI_EMBEDDING_DEPLOYMENT`,
`AZURE_SEARCH_ENDPOINT`, `AZURE_STORAGE_BLOB_ENDPOINT`, `AZURE_CLIENT_ID` (managed identita),
volitelně `AZURE_SEARCH_INDEX` (výchozí `docs`) a parametry `RAG_*` výše.
Bicep nastavuje i `AZURE_OPENAI_JUDGE_DEPLOYMENT` (hodnoticí model `gpt-5-mini`) a `RAG_EVAL_JOB_ID`
(Container Apps Job `caj-<prefix>-eval` pro evaluaci, `deployEvalJob`); image jobu přepíná i `deploy-app.ps1`.
