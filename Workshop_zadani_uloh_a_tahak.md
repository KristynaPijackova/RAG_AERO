# RAG workshop – zadání úloh a tahák

Hackathon 3.–4. 12. 2026 · aktualizováno 2. 12. 2026 · Kristýna · živá verze: https://claude.ai/artifact/LyNsbK8Hruxvr8Qzkh4x4P

Zadání úloh pro oba dny workshopu a tahák pro podporu. Úlohy navazují na bloky harmonogramu a každá končí měřitelným výsledkem; infrastrukturní problémy pokrývá kapitola 8 v `NAVOD.md`.

## Jak pracovat

Většina ladění jde z frontendu; skripty (`./rag.ps1`) se spouští z notebooku, hlavně pro evaluaci. Může je pouštět každý, jehož veřejná IP je v allowlistu služeb.

| Kde | Co tam jde | Jak se tam dostat |
| --- | --- | --- |
| Frontend | nahrávání dokumentů, chat, režim vyhledávání, počet úryvků, filtr typu, chunking + přeindexování, Debug | URL aplikace, přihlášení přes Entra ID |
| Notebook (`./rag.ps1 -ResourceGroup rg-lp-rag …`) | `stats`, `ask`, `search --compare`, `chunks`, `ingest`, `eval` | `az login`, IP v allowlistu (`deploy.ps1 … -AllowMyIp`), Python 3.11+ a `pip install -r rag-app/requirements.txt` |
| Kód (`rag-app/`) | prompt, nové funkce; pak `deploy-app.ps1` (~5 min) | jen tým Vývoj |

Pravidla:

- Každá změna parametrů = nový běh evaluace s popisem (`--label`) a záznam do tabulky níže.
- Měňte jednu věc najednou, jinak nepoznáte, co pomohlo.
- Když odpověď nesedí, zapněte *Debug*: jsou mezi úryvky ty správné? Ne → ladíme vyhledávání a chunking. Ano → ladíme prompt.
- Soubory se skriptům zadávají lokální cestou (např. `C:\data\questions.csv`), výsledky evaluace jsou v `rag-app/eval/results`.

## Den 1 (čtvrtek 3. 12.) – Od infrastruktury k první odpovědi

Cíl dne: funkční chatbot s citacemi nad dokumenty LP a zapsané baseline skóre.

### Úloha 1 – Přístup a orientace (dopoledne)

1. Přihlaste se do webu a položte testovací otázku.
2. Z notebooku s IP v allowlistu spusťte `./rag.ps1 -ResourceGroup rg-lp-rag stats`.
3. Projděte diagram architektury: kudy jde dotaz od prohlížeče po Azure OpenAI.

Hotovo: každý je přihlášený, `stats` vypíše index a konfiguraci.

### Úloha 2 – Dokumenty do indexu (po obědě)

1. Nahrajte vzorek dokumentů LP přes frontend; vyplňte *Typ dokumentu* (např. `smernice`, `manual`).
2. U 2–3 dokumentů zkontrolujte extrakci: `./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob <soubor> --full -n 3`.
3. Hledejte problémy: tabulky rozsypané do řádků, chybějící text, jiný jazyk, skeny (hláška „nenašel se žádný text“).
4. Rozhodněte o OCR: kolik dokumentů jsou skeny a jsou pro scénář důležité?

Hotovo: dokumenty jsou v seznamu, známe seznam problémových souborů a rozhodnutí o OCR.

### Úloha 3 – Chunking (po obědě)

1. Na jednom dlouhém dokumentu porovnejte strategie: v aplikaci stránka **/chunking** (až 4 strategie vedle sebe, hledání textu napříč úseky), nebo `./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob <soubor> --strategy fixed` vs. `--strategy headings --size 1200`.
2. Vyberte variantu, kde úseky dávají smysl samy o sobě (celý článek, celá tabulka).
3. Nastavte ji v panelu *Chunking* a klikněte na *Přeindexovat všechny dokumenty*.

Hotovo: index je postavený zvolenou strategií, zapsali jsme proč.

### Úloha 4 – Vyhledávání (odpoledne)

1. Vezměte 3–5 otázek ze sady LP a spusťte `./rag.ps1 -ResourceGroup rg-lp-rag search "<otázka>" --compare`.
2. U každého režimu si zapište, na kolikátém místě je správný dokument.
3. Ve frontendu se zapnutým *Debug* zkuste stejné otázky a podívejte se na skóre úryvků.

Hotovo: víme, který režim vrací správné úryvky nejvýš (obvykle `hybrid_semantic`).

### Úloha 5 – Baseline (konec dne)

1. Uložte sadu otázek z Excelu jako CSV (UTF-8, oddělovač středník) do `C:\data\questions.csv` (formát `id;otazka;ocekavana_odpoved;zdroj`).
2. Spusťte `./rag.ps1 -ResourceGroup rg-lp-rag eval --questions C:\data\questions.csv --label baseline`.
3. Projděte CSV v `rag-app/eval/results`: u špatných odpovědí určete, zda selhalo vyhledání (zdroj nenalezen) nebo odpověď.
4. Zapište skóre do tabulky běhů a do milníku v harmonogramu.

Hotovo: známe X / N a rozdělení chyb na vyhledávání vs. odpověď; to je plán na den 2.

## Den 2 (pátek 4. 12.) – Kvalita, bezpečnost, prezentace

Cíl dne: měřitelné zlepšení oproti baseline, splněné bezpečnostní podmínky a odprezentované demo.

### Úloha 6 – Prompt (dopoledne)

1. Zkopírujte prompt: `Copy-Item rag-app/app/prompts/system.md C:\data\system.md`.
2. Upravte `C:\data\system.md` v editoru: tón, délka odpovědi, jasné „nevím“, formát citací.
3. Zapněte ho pro skripty (platí v tomtéž okně PowerShellu): `$env:RAG_PROMPT_FILE = 'C:\data\system.md'`.
4. Spusťte `./rag.ps1 -ResourceGroup rg-lp-rag eval --questions C:\data\questions.csv --label prompt-v2` a porovnejte s baseline.
5. Vítězný prompt předá Vývoj do `app/prompts/system.md` a nasadí, až pak platí i ve webu.

Hotovo: prompt, který zlepšil skóre nebo správně odmítá otázky mimo dokumenty.

### Úloha 7 – Počet úryvků a režim (dopoledne)

1. Spusťte evaluaci s `--top-k 3`, `8` a `12` a s `--mode hybrid` místo výchozího `hybrid_semantic`.
2. Sledujte skóre i sloupec *zdroj_nalezen*: víc úryvků zlepší nalezení zdroje, ale může zhoršit odpověď.
3. Hlídejte limit semantic rankeru (free tier 1 000 dotazů/měs.): 20 otázek × 10 běhů = 200 dotazů.

Hotovo: nejlepší kombinace režimu a počtu úryvků, zapsaná v tabulce.

### Úloha 8 – Filtry podle metadat (dopoledne, volitelně)

1. Najděte otázky, na které odpovídají dokumenty různých typů, a zkuste ve frontendu filtr *Typ dokumentu*.
2. Z notebooku vyzkoušejte filtr podle data: `./rag.ps1 -ResourceGroup rg-lp-rag ask "<otázka>" --filter "date ge 2024-01-01T00:00:00Z"`.
3. Zapište, kde by filtr měl být v produkci automaticky (např. jen platné verze směrnic).

Hotovo: seznam situací, kde filtr pomáhá, a návrh metadat pro pilot.

### Úloha 9 – Navazující dotazy (dopoledne, volitelně)

1. Ve frontendu veďte 3 konverzace s doplňujícími otázkami („A kdo ho zastupuje?“, „A platí to i v noci?“).
2. Zapište, kde odpověď ztratila kontext.
3. Vývoj: lepší varianta je nechat model otázku přeformulovat (query rewriting) v `rag._prepare()`, místo označené `# WORKSHOP:`.

Hotovo: popsané chování v konverzaci, případně implementované přeformulování dotazu.

### Úloha 10 – Bezpečnost a provoz (po obědě)

1. Omezte přístup na skupinu v Entra ID (`appRoleAssignmentRequired`, `NAVOD.md` kap. 4.7) a ověřte uživatelem mimo skupinu.
2. Z notebooku ověřte, že služby nejsou dostupné z internetu (`NAVOD.md` kap. 5.1): web → přihlášení, služby → 403.
3. Projděte logy v Log Analytics dotazy níže: chyby, zpětná vazba, spotřeba tokenů.
4. Doplňte aplikační a komunikační schéma pro landing zone (`NAVOD.md` kap. 9).

Hotovo: bezpečnostní podmínky ověřené a zdokumentované, schéma hotové.

### Úloha 11 – Demo a další kroky (odpoledne)

1. Vyberte 5 demo otázek: 3 dobře zodpovězené, 1 s filtrem, 1 mimo dokumenty (správné „nevím“).
2. Ukažte citace a *Debug* (proč model odpověděl takto).
3. Ukažte posun skóre: baseline → nejlepší běh, a co ho způsobilo.
4. Odhad nákladů: spotřeba tokenů z logů + infrastruktura (`NAVOD.md` kap. 7).
5. Další postup: pilot, přesun do landing zone, úklid prostředí.

Hotovo: demo odprezentované, rozhodnutí o dalším postupu, předané podklady.

## Záznam běhů evaluace

Jeden řádek = jeden běh `./rag.ps1 … eval`; oproti řádku nad ním měníme vždy jen jednu věc.

| Běh (label) | Chunking | Režim | top_k | Prompt | Skóre X / N | Zdroj nalezen | Poznámka |
| --- | --- | --- | --- | --- | --- | --- | --- |
| baseline | fixed 2000 / 300 | hybrid_semantic | 5 | výchozí |  |  |  |
|  |  |  |  |  |  |  |  |
|  |  |  |  |  |  |  |  |
|  |  |  |  |  |  |  |  |

## Mapa funkcí

Kde co v `rag-app` je a co se na tom ladí; místa k ladění jsou v kódu označená `# WORKSHOP:`.

| Soubor | Funkce | Co dělá | Co se ladí |
| --- | --- | --- | --- |
| `app/config.py` | parametry `RAG_*` | výchozí hodnoty, přepisují se env | strategie a délka úseku, režim, top_k |
| `app/prompts/system.md` | – | systémový prompt | tón, jazyk, „nevím“, citace |
| `app/chunking.py` | `extract()` | text a metadata z PDF, DOCX, TXT, MD, CSV | kvalita extrakce, typ a datum dokumentu |
| `app/chunking.py` | `make_chunks()` | dělení na úseky (fixed / headings) | strategie, délka, překryv |
| `app/azure_clients.py` | `embed()`, `chat()`, `chat_stream()` | volání Azure OpenAI s retry na 429 | model, délka odpovědi |
| `app/azure_clients.py` | `ensure_index()`, `delete_index()`, `search()` | schéma a dotazy AI Search | pole indexu |
| `app/rag.py` | `ingest()`, `reindex_all()` | zpracování dokumentu, přeindexování z úložiště | – |
| `app/rag.py` | `search()` | 4 režimy vyhledávání + filtry | režim, top_k, filtr |
| `app/rag.py` | `build_messages()`, `answer()` | sestavení promptu, odpověď s citacemi | historie, přeformulování dotazu |
| `app/main.py` | API | endpointy pro frontend | – |
| `static/index.html` | frontend | chat, nastavení, Debug | – |
| `scripts/` | `ask`, `search`, `chunks`, `ingest`, `stats`, `reset_index` | samostatné volání funkcí z notebooku (`rag.ps1`) | – |
| `eval/run_eval.py` | – | skóre X / N, nalezení zdroje, porovnání běhů | sada otázek |

## Troubleshooting tahák

Nejdřív vždy: přesná hláška + výstup `./rag.ps1 -ResourceGroup rg-lp-rag stats`. Infrastrukturní chyby (nasazení, DNS, RBAC, ACR) řeší `NAVOD.md` kap. 8.

### Web a odpovědi

| Příznak | Příčina | Co udělat |
| --- | --- | --- |
| Po přihlášení `AADSTS50011` | v app registraci chybí redirect URI | doplnit `https://<fqdn>/auth/callback` (platforma Web) |
| Po přihlášení „nemáte přístup“ | uživatel není ve skupině v Entra ID | přidat do skupiny v Enterprise applications |
| Upload: „nenašel se žádný text“ | sken bez textové vrstvy | textová verze dokumentu, nebo OCR (Document Intelligence) |
| Upload: „větší než 20 MB“ nebo 502 / timeout | velký soubor, ingress má limit ~4 min | rozdělit soubor, nebo nahrát přes `./rag.ps1 -ResourceGroup rg-lp-rag ingest` |
| *Přeindexovat* skončí chybou 502 / timeout | moc dokumentů pro jeden HTTP požadavek | `./rag.ps1 -ResourceGroup rg-lp-rag ingest --from-blob --reset` s týmiž parametry |
| Chyba `HTTP 429` i po opakování | vyčerpaná kvóta (TPM) modelu | počkat minutu, nepouštět evaluaci souběžně, zvýšit kapacitu nasazení |
| Chyba `HTTP 401` / `403` od OpenAI nebo Search | role ještě nepropagovaná (5–10 min) nebo chybí | počkat; ověřit role identity v `NAVOD.md` kap. 4.6 |
| 403 „Public access is disabled“ ve webu | DNS v aplikaci vrací veřejnou IP | test DNS v hello kontejneru (`/api/checks`), link Private DNS zóny na VNET |
| U zdrojů je `hybrid` místo `hybrid + semantic` | semantic ranker nedostupný (free kvóta) | aplikace funguje dál; pro ladění porovnávat jen běhy se stejným režimem |
| Chyba o poli `doc_type` / `date` | starý index bez nových polí | restartovat revizi aplikace (doplní pole), nebo `reset_index --yes` + `ingest --from-blob --reset` |
| Chyba o dimenzi vektoru | změnil se embedding model | `reset_index --yes` + `ingest --from-blob --reset` |
| „V úryvcích to není“, i když dokument odpověď má | správný úryvek se nenašel | *Debug*: chybí úryvek → chunking, režim, top_k; je tam → prompt |
| Filtr typu nic nevrací | dokumenty bez typu | nahrát znovu s typem, nebo název `TYP__nazev.pdf` a přeindexovat |
| Odpověď se nezobrazuje průběžně | proxy bufferuje stream | vypnout *Průběžná odpověď*, funguje i bez ní |

### Skripty z notebooku a evaluace

| Příznak | Příčina | Co udělat |
| --- | --- | --- |
| Skript končí 403 / „public network access“ / „not allowed“ | IP notebooku není v allowlistu (jiná síť, nebo poslední `deploy.ps1` běžel bez vaší IP) | `./deploy.ps1 … -AllowMyIp` / `-ServiceAllowedIpRanges` se **všemi** IP účastníků; pravidla se projeví do pár minut |
| `V RG … jsem nenašla web Container App` | nejste přihlášení nebo jiná subscription | `az login`, `az account set --subscription <SUB_ID>`, případně `-SubscriptionId` |
| `ModuleNotFoundError` | chybí závislosti | `python -m pip install -r rag-app/requirements.txt` (nebo v `rag-app/.venv`) |
| Skripty používají starou verzi kódu | skripty běží z lokální kopie `rag-app` | aktualizovat repozitář (`git pull`); web se nasazuje zvlášť přes `deploy-app.ps1` |
| `deploy-app.ps1`: push do ACR selže | neběží Docker Desktop, chybí AcrPush, nebo se pravidlo ACR ještě neprojevilo | spustit Docker Desktop, ověřit členství ve skupině vývojářů, `NAVOD.md` kap. 8 |
| `chunks`: soubor neexistuje | dokument je jen v úložišti, ne na notebooku | `./rag.ps1 -ResourceGroup rg-lp-rag chunks --blob <název ze seznamu>` |
| Eval: „v … nejsou žádné otázky“ | špatný soubor nebo hlavička | hlavička `id;otazka;ocekavana_odpoved;zdroj`, UTF-8 |
| Eval: verdikt `chyba` | volání selhalo (429, síť) | důvod je ve sloupci *duvod*; zopakovat běh |
| Eval: čísla mezi běhy skáčou bez změny | LLM-as-judge není deterministický | rozdíl ±1 otázka bereme jako šum; rozhodují větší posuny |
| CSV v Excelu má rozsypané sloupce | Excel nepoznal oddělovač | Data → Z textu/CSV, oddělovač středník |

## Dotazy do logů (Log Analytics)

Aplikace píše do konzole, Container Apps to ukládá do tabulky `ContainerAppConsoleLogs_CL` (zpoždění 2–5 min).

Chyby aplikace:

```
ContainerAppConsoleLogs_CL
| where ContainerAppName_s endswith "-web"
| where Log_s has_any ("ERROR", "Traceback", "HTTP 4", "HTTP 5")
| project TimeGenerated, Log_s
| order by TimeGenerated desc
```

Zpětná vazba palec nahoru/dolů:

```
ContainerAppConsoleLogs_CL
| where Log_s has "FEEDBACK"
| extend f = parse_json(extract(@"FEEDBACK (\{.*\})", 1, Log_s))
| project TimeGenerated, rating = tostring(f.rating), question = tostring(f.question), user = tostring(f.user)
```

Spotřeba tokenů (podklad pro odhad nákladů):

```
ContainerAppConsoleLogs_CL
| where Log_s has "TOKENS"
| extend kind = extract(@"TOKENS (\w+)", 1, Log_s), u = parse_json(extract(@"TOKENS \w+ (\{.*\})", 1, Log_s))
| summarize calls = count(), prompt = sum(toint(u.prompt_tokens)), completion = sum(toint(u.completion_tokens)), total = sum(toint(u.total_tokens)) by kind, bin(TimeGenerated, 1h)
```

Opakování kvůli přetížení (429):

```
ContainerAppConsoleLogs_CL
| where Log_s has "pokus" and Log_s has "HTTP 429"
| summarize retries = count() by bin(TimeGenerated, 5m)
```

Kontakt během workshopu: síť a Entra ID → Ondřej; aplikace a nasazení → Vývoj; zadání, postup a tento tahák → podpora.
