# Prompty v aplikaci – úprava, osobní test a návrhy správcům

Stránka **/prompty** (odkaz v levém panelu chatu „✎ Prompty“ a v patičce). Na jednom místě jsou všechny pokyny, které aplikace posílá jazykovému modelu. Jsou seřazené podle toho, jak dokument a dotaz aplikací procházejí. U každého je uvedeno, kde v aplikaci se projeví a co má dělat.

## Kdo co může

| Role | Co může |
|---|---|
| Uživatel | Číst všechny prompty. Upravit si prompt a **🧪 otestovat jen u sebe** v chatu: text se uloží v prohlížeči a chat ho posílá s každou otázkou. Ostatní uživatelé ani evaluace nic nepoznají. **✉ Navrhnout správcům**: zpráva (co změnil) a povinné zdůvodnění, proč je to lepší. Vidí stav svých návrhů. |
| Admin | Vše, co uživatel, a navíc **Uložit pro všechny**, **Vrátit výchozí** a obnovit jednu z předchozích verzí (drží se 10). Návrhy od uživatelů přijme a rovnou použije, přijme bez použití (text upraví sám) nebo zamítne s poznámkou pro autora. Návrh si může nejdřív otestovat u sebe. |

Když je zapnutý osobní test, chat nad polem pro otázku ukazuje upozornění „🧪 Testujete vlastní prompt jen u sebe“ a tlačítko ✕, které test vypne.

Osobně jde testovat jen to, co běží v chatu (sekce 3–5). Prompty pro zpracování dokumentů a evaluaci běží mimo chat, takže u nich jde jen poslat návrh nebo je změnit jako Admin. Čitelnost předpisů má vlastní úpravu promptu přímo na své stránce.

## Kterou verzi aplikace použije

1. osobní test (jen chat, jen v tom prohlížeči),
2. prompt uložený adminem,
3. výchozí znění v kódu (u odpovědi chatbota soubor `app/prompts/system.md`).

## Sekce a prompty

### 1. Nahrávání a zpracování dokumentů

Prompty se projeví až u nově nahraných nebo přeindexovaných dokumentů.

| Prompt | Kde v aplikaci | Co má dělat |
|---|---|---|
| Karta dokumentu z titulní strany | Dokumenty → nahrání / přeindexování, „Obnovit kartu“ (RAG_DOC_META=llm) | Vyplní kód, název, gestora, platnost, nahrazované předpisy, klíčová slova a zkratky. JSON. |
| Kontext úseku před embeddingem | Nastavení → Chunking → Obohacení = kontext od LLM | Napíše 1–2 věty, které úsek zasadí do dokumentu. |
| Rozdělení na samostatná tvrzení | Nastavení → Chunking → Strategie = tvrzení od LLM | Rozdělí text na samostatné výroky (pravidlo, lhůta, krok). |

### 2. Revize a kontrola dokumentů

| Prompt | Kde v aplikaci | Co má dělat |
|---|---|---|
| Posudek čitelnosti předpisu pro AI | /citelnost → posudek modelem | Posoudí, jestli se dokument dobře dělí na úseky a jestli z nich asistent odpoví správně, a navrhne úpravy. |

Stránka Změny v předpisu (/zmeny) jazykový model nepoužívá: vyznačené pasáže hledá podle formátování dokumentu.

### 3. Chat – porozumění otázce

| Prompt | Kde v aplikaci | Co má dělat |
|---|---|---|
| Navazuje otázka na předchozí konverzaci? | Přeformulovat dotaz = automaticky | Pozná zkrácené otázky („A na ploše?“) a doplní je z konverzace. |
| Přeformulování otázky | Přeformulovat dotaz = vždy přepsat | Udělá z otázky samostatný dotaz pro hledání. |
| Více formulací dotazu (RRF) | Přeformulovat dotaz = víc variant | Vytvoří {n} formulací dotazu. Symbol {n} musí zůstat. |

Prompty v této části mění jen dotaz pro vyhledávání, ne odpověď: model odpovídá na původní otázku, jen z jiných úryvků. První otázka konverzace se nepřepisuje nikdy. V režimu „automaticky“ (výchozí) otázku přepisuje prompt „Navazuje otázka…“, prompt „Přeformulování otázky“ se použije jen v režimu „vždy přepsat“. Jak se dotaz přepsal, ukazuje chat pod každou odpovědí („hledáno jako …“, u víc variant všechny formulace).

### 4. Chat – hledání a výběr úryvků

| Prompt | Kde v aplikaci | Co má dělat |
|---|---|---|
| Přeřazení úryvků modelem | Pokročilé → LLM rerank | Ohodnotí úryvky 0–3 a vyřadí nesouvisející. |
| Stačí úryvky? Dohledání okolí | 🔬 Důkladné / Dohledat okolí = model posoudí | Pozná neúplné nebo záměnné úryvky (SEVER místo JIH) a řekne, co dohledat. |
| Průchod celým dokumentem | 🔎 hledání v jednom dokumentu | Vybere všechny úseky potřebné k úplné odpovědi. |

### 5. Chat – odpověď

| Prompt | Kde v aplikaci | Co má dělat |
|---|---|---|
| Systémový prompt chatbota | Každá odpověď, i v evaluaci | Odpovídá jen z úryvků, cituje [n], u nahrazeného nebo neúčinného předpisu upozorní, určuje tón a délku. |
| Kontrola odpovědi | Kontrola odpovědi = označit / opravit | Ověří tvrzení a citace proti úryvkům. |
| Oprava odpovědi | Kontrola odpovědi = opravit | Odstraní nebo opraví tvrzení bez opory. |
| Návrhy navazujících otázek | Pod odpovědí | Navrhne nejvýš {n} otázek, na které úryvky odpovídají. |

### 6. Evaluace a statistiky

| Prompt | Kde v aplikaci | Co má dělat |
|---|---|---|
| Rozepsání očekávané odpovědi na body | Evaluace → Rozepsat osnovu | Rozdělí očekávanou odpověď na kontrolovatelné body. |
| Hodnocení odpovědi | Evaluace → běh | Určí ano / částečně / ne u každého bodu a podloženost 1–5. |
| Pojmenování témat dotazů | Statistiky → Témata | Pojmenuje skupiny otázek 2–5 slovy. |

Po změně hodnoticích promptů nejsou výsledky starších běhů evaluace přímo srovnatelné s novými.

## Na co dát pozor při úpravě

- Prompty označené **pevný formát výstupu** vracejí JSON, který aplikace čte. Pokyny můžete upravit, ale tvar výstupu (názvy polí a stupnice) musí zůstat stejný.
- Symbol **{n}** musí zůstat. Další složené závorky v těchto promptech pište zdvojené: `{{` a `}}`. Aplikace to při uložení i při testu kontroluje.
- U odpovědi chatbota nechte pravidlo citací [n]. Podle něj aplikace odkazuje na zdroje.

## Technicky

- Kód je v `rag-app/app/prompty.py`: registr, sekce a texty pro stránku, ukládání a návrhy. API je v `app/main.py` (`/api/prompty…`), stránka v `static/prompty.html`.
- Uložené prompty jsou v Blob Storage, kontejner `RAG_SETTINGS_CONTAINER` (výchozí je kontejner evaluace), soubor `nastaveni/prompty.json`. Návrhy jsou uložené jako jednotlivé soubory `nastaveni/prompty_navrhy/<id>.json`. Bez Blob Storage se drží jen v paměti.
- Osobní test: chat posílá `prompts: {klíč: text}` v `/api/chat` a `/api/chat/stream`. Server přijme jen prompty z chatu (sekce 3–5) a jen s platným textem.
- Při více replikách se změna projeví nejpozději za 30 s.
- Ověřeno jen offline, bez Azure: model byl nahrazený a úložiště bylo v paměti. Zatím neběželo proti Blob Storage ani v Container App.
