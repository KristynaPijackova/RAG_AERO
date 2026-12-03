# Benchmark chunkingu: směrnice a technické návody

30. 11. 2026 · srovnání strategií chunkingu proti pevné délce 2 000 znaků

**Výsledek:** dělení podle článků a číslování (`structure`) se sledováním odkazů dává na PDF i DOCX
**100 % úplných odpovědí** při top 3. Modelu přitom posílá **zhruba třetinu textu** oproti pevné
délce: 636 proti 1 868 tokenům u PDF. Jako jediná drží celé postupy a dohledá podmínky výjimky
v jiném paragrafu. Při stejném rozpočtu kontextu (1 200 tokenů) má 100 % proti 81 % u pevné délky.

## Jak se měřilo

| | |
|---|---|
| Korpus | 8 dokumentů (`rag-app/eval/benchmark/docs`), 17 stran PDF, ~18 000 znaků: 2 směrnice s články, 1 směrnice s paragrafy, technický návod, 2 provozní řády, 2 matoucí dokumenty s podobnými tématy a jinými hodnotami (hangár, kiosek, návštěvy, parkoviště cestujících) |
| Formáty | PDF z MS Wordu (nejtěžší případ: pypdf vrací čistý text bez stylů nadpisů) a DOCX se styly |
| Otázky | 33 (`eval/benchmark/questions.csv`): fakt, výjimka, celý postup, řádek tabulky, záměna s podobným dokumentem, 2× „nevím“. Ke každé klíčová fakta, která musí být v kontextu |
| Vyhledávání | lokální BM25 (fulltext) se zjednodušenou češtinou, bez vektorů a semantic rankeru |
| Metriky | **Úplné odpovědi** = podíl otázek, kde jsou v kontextu pro model všechna fakta. Dále zdroj@k, MRR, tokeny kontextu, totéž při pevném rozpočtu 1 200 tokenů |
| Spuštění | `python -m eval.chunk_benchmark --format pdf` (pár sekund, bez Azure) |

**Omezení:** BM25 není hybridní vyhledávání s rerankerem. Absolutní čísla proto nejsou čísla
produkce, ale srovnání strategií mezi sebou ukazuje, jak dobře úseky drží odpověď pohromadě. Korpus je
syntetický a malý. Ostré ověření proběhne z notebooku přes `rag.ps1` nad skutečnými dokumenty LP (viz níže).

## Výsledky – PDF (top 3)

| Konfigurace | Úseků | Úplné odpovědi | Tokenů kontextu | Úplné @1 200 tokenů | Postupy | Výjimky |
|---|---|---|---|---|---|---|
| **fixed-2000 (benchmark)** | 15 | 97 % | 1 868 | 81 % | 91 % | 100 % |
| fixed-1000 | 25 | 90 % | 1 229 | 87 % | 78 % | 78 % |
| tokens-512 | 24 | 94 % | 1 325 | 90 % | 91 % | 78 % |
| sentences-1200 | 22 | 94 % | 1 383 | 87 % | 85 % | 100 % |
| recursive-1200 | 22 | 94 % | 1 402 | 90 % | 85 % | 100 % |
| headings-1500 | 20 | 94 % | 1 677 | 84 % | 91 % | 100 % |
| structure-1500 | 56 | 97 % | 589 | 100 % | 100 % | 78 % |
| structure_parent-600 | 64 | 97 % | 558 | 100 % | 100 % | 78 % |
| hierarchical-600 | 120 | 87 % | 441 | 100 % | 100 % | 78 % |
| **structure-1500 + odkazy** | 56 | **100 %** | 636 | **100 %** | **100 %** | **100 %** |
| **structure_parent-600 + odkazy** | 64 | **100 %** | 610 | **100 %** | **100 %** | **100 %** |

Sloupce *Postupy* a *Výjimky* udávají podíl nalezených faktů u otázek daného typu.

## Výsledky – DOCX (top 3)

| Konfigurace | Úplné odpovědi | Tokenů kontextu | Úplné @1 200 tokenů |
|---|---|---|---|
| fixed-2000 (benchmark) | 100 % | 2 128 | 90 % |
| tokens-512 | 100 % | 1 396 | 97 % |
| headings-1500 | 100 % | 1 814 | 94 % |
| structure-1500 | 97 % | 610 | 100 % |
| **structure-1500 + odkazy** | **100 %** | 658 | **100 %** |
| **structure_parent-600 + odkazy** | **100 %** | 639 | **100 %** |

U DOCX má pevná délka nadpisy v textu a vychází také dobře, ale posílá 3× víc kontextu.
U delších dokumentů nebo při omezeném kontextu se rozdíl projeví (sloupec @1 200 tokenů).

## Co ukázalo postupné testování

| Kolo | Zjištění | Úprava |
|---|---|---|
| 1 | Pevná délka ve všech variantách rozřízla postup při úniku paliva (7 kroků, B07) | `structure` drží číslovaný postup i s úvodní větou jako jeden blok |
| 1 | Krátký článek se slepil s jiným článkem (společný byl jen název dokumentu) | Slučují se jen sekce stejného článku nebo kapitoly |
| 2 | „RESET.“ z buňky tabulky na nové stránce se bralo jako nadpis, tabulka se roztrhla | Nadpis velkými písmeny nesmí končit tečkou |
| 2 | Poslední krok postupu („4. Zavazadlo…“) se bral jako nadpis | Krok se pozná i podle předchozího čísla (3.) |
| 2 | Dvouřádkový název dokumentu v PDF se rozpadl na dva nadpisy | Sloučení po sobě jdoucích řádků velkými písmeny |
| 3 | „3 Spuštění pásu“ se zaměnilo s krokem „3.“ | Číslo bez tečky = vždy nadpis kapitoly |
| 4 | Otázka „kartu bez školení?“: § 4 odkazuje na § 6, podmínky jsou jinde (B22) | **Sledování odkazů**: dohledání § / článku / kapitoly / přílohy, na které úsek odkazuje |
| 5 | **DOCX: všechny tabulky skončily na konci dokumentu**, odtržené od článku (chyba extrakce, týká se všech strategií) | Extrakce čte odstavce a tabulky v pořadí dokumentu |
| 5 | DOCX: název dokumentu a „Článek“ měly stejnou úroveň, úsek ztratil název směrnice | Název = nadřazená úroveň, jako u PDF |

## Reálná LP směrnice (LP-SD-001D/2019, PDF, 7 stran)

První test na skutečném dokumentu ukázal tři problémy, které syntetický benchmark neměl:

| Problém | Dopad | Oprava |
|---|---|---|
| Hlavička na každé straně (adresa, IČO, DIČ, „Str. N z 7“) | ~40 % textu dokumentu, třetina úseků byla jen hlavička | `clean_pages`: opakované řádky jen při prvním výskytu |
| „DIČ CZ699003361“, „LP-SD-001D/2019“ brané jako nadpis (řádek velkými písmeny) | téměř každý úsek měl nadpis „› DIČ CZ…“ | nadpis velkými písmeny musí mít slovo ≥ 4 písmen a víc písmen než číslic |
| Římské číslování kapitol (II, IV.1, VIII) | kapitoly se nepoznaly, článek = náhodný kus stránky | rozpoznání římských kapitol („V Praze dne…“ ani „IV.1 O P“ z tabulky nadpis není) |
| Obsah s tečkami | úsek plný teček | řádky obsahu se vynechají |

| Strategie | Před opravou | Po opravě |
|---|---|---|
| podle článků 1500 | 21 úseků, 19 „končí uprostřed věty“, nadpisy „› DIČ CZ…“ | **8 úseků = 8 kapitol, 0 řezů**, nadpisy „IV Předmět › IV.1 Politika…“ |
| články + celý článek 600 | 29 úseků, 20 řezů | 16 úseků, 0 řezů |
| pevná 2000 | 8 úseků, 5 řezů | 7 úseků, 1 řez (překryv už nezačíná v půlce slova) |

Syntetický benchmark (33 otázek) zůstal beze změny – jeho dokumenty hlavičky ani římské číslování nemají.
Strategie „tvrzení od LLM“ na původní (neočištěné) verzi u úseku „VI.,(5) O P P“ (řádek tabulky)
**vymyslela pět pravidel o informacích veřejné povahy**, která v dokumentu nejsou. Šum v textu se
u ní nepromítne jen do horšího vyhledávání, ale do vymyšleného obsahu v indexu.

## Sousední úseky (±1) – výsledky

| Konfigurace (PDF, top 3) | Úplné odpovědi | Tokenů kontextu | Úplné @1 200 tokenů |
|---|---|---|---|
| fixed-2000 | 97 % → **100 %** | 1 868 → 2 558 | 81 % → 68 % |
| fixed-1000 | 90 % → **100 %** | 1 229 → 2 132 | 87 % → 87 % |
| tokens-512 | 94 % → **100 %** | 1 325 → 2 210 | 90 % → 84 % |
| sentences-1200 | 94 % → **100 %** | 1 383 → 2 119 | 87 % → 84 % |
| recursive-1200 | 94 % → **100 %** | 1 402 → 2 110 | 90 % → 87 % |
| structure-1500 | 97 % → 97 % | 589 → 1 468 | 100 % → 97 % |
| structure-1500 + odkazy | 100 % → 100 % | 636 → 1 535 | 100 % → 97 % |

Na DOCX stejný obraz: všechny strategie s pevnou délkou nebo větami mají se sousedy 100 %.

**Závěr:** sousední úseky jsou **rychlá oprava pro pevnou délku a věty**: doplní postup uříznutý na
hranici úseku, a to bez přeindexování. Platí se za to kontextem (+50 až +70 % tokenů) a při omezeném
rozpočtu vycházejí hůř, protože místo zaberou i nesouvisející sousedé. **U `structure` nepomáhají**,
protože sousední úsek je jiný článek. Tam jsou lepší volbou odkazy.

Doporučení: `neighbors=1` zapnout, jen pokud zůstanete u pevné délky nebo vět. S `structure*` nechat vypnuté.

## LLM rerank

Po vyhledání se vezme širší výběr kandidátů (výchozí 15, `RAG_LLM_RERANK_CANDIDATES`) a chat model je
v **jednom volání** ohodnotí: 3 = přímá odpověď, 2 = část odpovědi nebo výjimka, 1 = stejné téma bez
odpovědi, 0 = nesouvisí. Ponechá se top k se skóre ≥ 1 (`RAG_LLM_RERANK_MIN`).

- **Kde má pomoct:** matoucí dokumenty s podobnými slovy a jinými hodnotami (hangár × provozní plocha,
  kiosek × pás), protože jazykový model pozná, že úryvek se týká něčeho jiného. Dál otázky bez odpovědi
  v dokumentech: když nic nesouvisí, model dostane prázdný kontext a odpoví „nevím“.
- **Cena:** jedno volání chat modelu navíc na otázku (~15 úryvků × 900 znaků, tedy ~4–5 tisíc tokenů
  na vstupu) a delší odezva.
- **Bezpečnost:** při chybě nebo nečitelné odpovědi modelu zůstane pořadí z vyhledávání.
- **Lokální benchmark rerank změřit nemůže** (potřebuje chat model dostupný jen ve VNET). Ostré měření
  obsahují `sweep_struktura.json` (vyhledávání + rerank) a `sweep_struktura_drahe.json` (s hodnocením
  odpovědí). Zajímavé je hlavně srovnání `hybrid_semantic` s rerankem a bez něj u otázek typu *záměna*
  a *nevi*.

## Kontrola odpovědi

Pojistka **po** vygenerování odpovědi (vyhledávání ani prompt nemění). Dva kroky:

1. **Pravidla bez modelu:** každá citace [n] musí ukazovat na existující úryvek; odpověď bez jediné citace
   dostane upozornění (může být v pořádku, např. „v dokumentech to není“).
2. **Chat model** projde věcná tvrzení (čísla, lhůty, role, podmínky, výjimky, kroky) a vrátí ta, která
   v úryvcích nejsou, odporují jim nebo mají špatnou citaci, včetně správného znění.

Režimy (`RAG_ANSWER_CHECK`, ve frontendu Pokročilé → Kontrola odpovědi, ve skriptech `--check`):

| Režim | Co se stane | Volání modelu navíc |
|---|---|---|
| `off` | bez kontroly (výchozí) | 0 |
| `flag` (označit) | odpověď zůstane, pod ní „✓ Ověřeno“ nebo „⚠ N tvrzení bez opory“ s detaily | 1 |
| `fix` (opravit) | tvrzení bez opory model odstraní/opraví; původní znění zůstane v detailu | 1, při problému 2 |

- **Streaming:** text se zobrazuje průběžně, po dokončení přijde událost `check` (a u opravy předtím
  `replace` s opraveným textem, který nahradí zobrazenou odpověď).
- **Bezpečnost:** když kontrola nebo oprava selže, odpověď se nemění a zobrazí se „Kontrolu se nepodařilo provést“.
- **Měření:** `run_eval` zapisuje sloupec `kontrola` (ok / N problémů / opraveno) a souhrn
  `check_ok_rate`, `check_fixed`. Zajímavé je srovnání *groundedness* a *correctness* bez kontroly a s `fix`
  v `sweep_struktura_drahe.json` – hlavně u otázek typu *záměna* a *nevi*. Lokální benchmark to změřit
  nemůže (potřebuje chat model ve VNET).
- **Omezení:** kontrolor je stejný model, takže chybu v porozumění úryvku nemusí odhalit; spolehlivě
  chytá vymyšlená čísla, záměnu hodnot mezi dokumenty a citace na špatný úryvek.

## Doporučení

1. **Výchozí pro směrnice a návody LP: `structure_parent` (600 znaků) + sledování odkazů.** Malé úseky
   se přesně najdou, model dostane celý článek a k tomu paragrafy, na které článek odkazuje. Hned za ní je
   `structure` (1 500 znaků) + odkazy, která je jednodušší a dává stejný výsledek.
2. Protože jsou úseky menší, lze bez obav použít **top_k 5**: kontext je pořád menší než top 3 u pevné délky.
3. Obohacení `title` nechat zapnuté: bez názvu dokumentu a cesty nadpisů klesla úplnost o 3 body.
4. `hierarchical` na tomto korpusu nepomohl (celé články vytlačují detail z top 3). Má smysl jen pro
   přehledové otázky („shrň směrnici“).
5. **Rozhodne měření na Azure** se skutečnými dokumenty LP, hybridním vyhledáváním a rerankerem.

## Ostré měření z notebooku (`rag.ps1`)

Předpoklady: IP notebooku v allowlistu služeb (`deploy.ps1 … -AllowMyIp`), Python a závislosti z `rag-app/requirements.txt`.
Relativní cesty `eval/…` se berou vůči složce `rag-app` (tam `rag.ps1` skripty spouští).

```powershell
# oddělený index – produkční „docs“ zůstane netknutý (platí do zavření okna PowerShellu)
$env:AZURE_SEARCH_INDEX = 'benchmark'

# a) benchmarkový korpus (DOCX vygenerovaný lokálně, bez Azure)
cd rag-app
python -m eval.benchmark.make_corpus --out C:\data\benchmark --no-pdf
cd ..
./rag.ps1 -ResourceGroup rg-lp-rag sweep eval/sweep_struktura.json --docs C:\data\benchmark `
    --questions eval/benchmark/questions.csv

# b) skutečné dokumenty LP z úložiště do odděleného indexu + otázky od LP (doplnit sloupec fakta)
./rag.ps1 -ResourceGroup rg-lp-rag sweep eval/sweep_struktura.json --questions C:\data\questions.csv

# sousední úseky (jen pevná délka, bez semantic rankeru)
./rag.ps1 -ResourceGroup rg-lp-rag sweep eval/sweep_sousede.json --docs C:\data\benchmark --questions eval/benchmark/questions.csv

# c) dražší varianty (semantic, propositions, enrich llm) s hodnocením odpovědí
./rag.ps1 -ResourceGroup rg-lp-rag sweep eval/sweep_struktura_drahe.json --docs C:\data\benchmark `
    --questions eval/benchmark/questions.csv

# zpět na produkční index
Remove-Item Env:AZURE_SEARCH_INDEX
```

`--docs` odmítne běžet nad indexem `docs`, takže produkční index nejde omylem smazat.

**Kvóta semantic rankeru:** free tier má asi 1 000 dotazů měsíčně a sdílí se s chatbotem i cvičištěm.
Před každým sweepem spusťte `--dry-run`, který vypíše počet dotazů. `sweep_struktura.json` má 12 běhů × 33
otázek = 396 dotazů (297 přes semantic ranker), `sweep_struktura_drahe.json` 330 a `sweep_sousede.json`
132 (bez rankeru). Nad skutečnými dokumenty LP s 20 otázkami je to úměrně méně.
Sloupec `fakta` (klíčová fakta oddělená `|`) v sadě otázek od LP zapne metriku úplnosti kontextu.

## Strategie pro hlubší dohledávání ve směrnici a finální krok vyhledávání

**Dohledání dalších informací z nalezené směrnice:**

| Strategie | Co dělá | Stav v aplikaci |
|---|---|---|
| Sledování odkazů | „podle § 6“, „viz článek 8“ → dohledá a přidá odkazovanou část | ✅ hotovo (`expand_refs`) |
| Rodič / celý článek | Najde se malý úsek, model dostane celý článek | ✅ `structure_parent` |
| Navazující otázky | „A co když…?“ se přeformuluje na samostatnou otázku | ✅ `rewrite=llm` |
| Hledání jen v jednom dokumentu | Tlačítko 🔎 „Ptát se dál jen v tomto dokumentu“ u zdroje a v seznamu dokumentů; další otázky se drží jedné směrnice, dokud se omezení nezruší (✕) | ✅ hotovo (`source`, `--source`) |
| Sousední úseky | K prvním 3 nalezeným úsekům přidá ±1 až ±2 sousední úseky téhož dokumentu, seřazené kolem nich | ✅ hotovo (`neighbors`) – viz výsledky níže |
| Celý dokument | Malou směrnici (do ~8 000 tokenů) poslat modelu celou | ❌ návrh |
| Iterativní / agentní vyhledávání | Model po první odpovědi sám položí další dotazy (smyčka nástrojů nebo agentic retrieval v AI Search) | ❌ návrh, dražší |

**Vylepšení finálního kroku (po vyhledání, před odpovědí):**

| Strategie | Co dělá | Stav |
|---|---|---|
| Semantic reranker | Přeseřadí top 50 jazykovým modelem (skóre 0–4) | ✅ `hybrid_semantic` |
| Práh skóre rerankeru | Slabé úryvky model nedostane, při nízkém skóre raději „nevím“ | ✅ `min_reranker_score` |
| Víc formulací + RRF | Více dotazů sloučených přes Reciprocal Rank Fusion | ✅ `rewrite=multi` |
| Odstranění duplicit | Stejný článek jen jednou | ✅ |
| LLM rerank | Vyhledá 15 kandidátů, chat model je ohodnotí 0–3 a ponechá top k; nesouvisející vyřadí | ✅ hotovo (`llm_rerank`) – měří se jen na Azure, viz níže |
| Pořadí kontextu | Nejlepší úryvky na začátek a konec („lost in the middle“) | ❌ návrh |
| Komprese kontextu | Z úseků vybrat jen relevantní věty | ❌ návrh |
| Kontrola odpovědi | Po vygenerování se ověří citace [n] a chat model najde tvrzení bez opory; režim *označit* je ukáže, *opravit* je odstraní/opraví | ✅ hotovo (`answer_check`) – měří se jen na Azure, viz níže |

📖 Fáze vyhledávání a rerankingu: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-information-retrieval
📖 Agentic retrieval v AI Search: https://learn.microsoft.com/azure/search/agentic-retrieval-overview
📖 Chunking podle struktury dokumentu: https://learn.microsoft.com/azure/architecture/ai-ml/guide/rag/rag-chunking-phase
