# Karta dokumentu – metadata z úvodní strany směrnic

*3. 12. 2026*

## Problém

Směrnice mají na úvodní straně číslo, název, účel („o čem dokument pojednává“), rozsah platnosti, garanta,
účinnost a co ruší. Po rozdělení na úseky se tento kontext ztrácí: úsek „Výjimky povoluje vedoucí na 7 dní“
neví, ze které směrnice je, a otázka „Která směrnice řeší přístup do hangáru?“ nemá na co trefit.

## Řešení (rag-app)

1. **Extrakce při nahrání** (`app/doc_meta.py`, `RAG_DOC_META=llm|rules|none`):
   pravidla (regex na „Číslo směrnice:“, „Garant:“, „Účinnost“, „Účel“, „Rozsah platnosti“, „Ruší“) + chat model,
   který kartu doplní a napíše shrnutí a klíčová slova. 1 volání modelu na dokument; když model selže, použijí se pravidla.
2. **V indexu** (nová pole, doplní se do existujícího indexu samy):
   - u každého úseku `doc_code`, `doc_owner`, `doc_keywords`, `valid_from` → filtry, fazety, fulltext podle čísla předpisu,
   - **karta dokumentu** jako samostatný úsek (`is_card = true`) se shrnutím → najde se v chatu i ve vyhledávání dokumentů,
   - název z titulní strany místo názvu souboru; číslo předpisu v kontextu úseků a v hlavičce úryvku pro model.
3. **Vyhledávání dokumentů**: stránka *Dokumenty* – filtr při psaní (název, číslo, garant, klíčová slova, shrnutí),
   tlačítko *Hledat podle obsahu* (hybridní hledání jen v kartách, řazení podle relevance), klik na klíčové slovo.
   API `GET /api/documents/search?q=…`, skript `python -m scripts.doc_meta --search "…"`.
4. **Ruční oprava**: *ⓘ Karta* → upravit → *Uložit kartu* (jen Admin). Uloží se do `_rag-meta/` v úložišti,
   má přednost před automatikou a přežije přeindexování.
5. **Cache**: karta se ukládá s otiskem obsahu souboru – přeindexování ani synchronizace model znovu nevolají.

## Zkratky

Směrnice mají zkratky vysvětlené na začátku (oddíl „Zkratky“ / „Pojmy a zkratky“). Ty se vytáhnou do karty
spolu s definicemi typu „bezpečnost a ochrana zdraví při práci (BOZP)“ z celého textu a ze všech karet vznikne slovník.
Oddíl najdou pravidla podle nadpisu, přečte ho ale model (celý, i když je až za obsahem) – zvládne i tabulku, kterou
PDF rozháže. Pravidla doplní, co model vynechal, a jsou záloha, když model selže. Pořád 1 volání modelu na dokument.

- **Dotaz**: „Kdo odpovídá za SeMS?“ se hledá jako „Kdo odpovídá za SeMS? (SeMS = Security Management System)“
  a dotaz s plným zněním dostane zkratku – fulltext tak najde úsek, ať je v něm zkratka, nebo plné znění.
- **Úseky**: úsek, který zkratku používá, má v kontextu její význam (embedding i fulltext; po přeindexování).
- **Odpověď**: model dostane pod úryvky seznam použitých zkratek s významem podle dokumentu, takže je umí vysvětlit.
- **Oprava**: v kartě dokumentu na stránce Dokumenty (řádky `ZKRATKA = význam`), ruční význam má přednost.
- Stejná zkratka může mít v různých dokumentech různý význam – použije se význam z dokumentu úryvku.

## Jak to nasadit na existující index

1. Nasadit novou verzi aplikace (schéma indexu se doplní při startu).
2. Stránka *Dokumenty* → *Synchronizace* → **Doplnit karty dokumentů z úvodních stran** (nebo `python -m scripts.doc_meta --refresh`).
   Doplní karty a pole bez nového chunkingu.
3. Pro plný efekt (nový název a číslo předpisu i v embeddingách úseků) jednou přeindexovat.
4. Projít karty na stránce *Dokumenty* a případné chyby opravit ručně.

## Ověřeno / neověřeno

- Ověřeno offline (makety Azure): nahrání, karta v indexu, cache bez druhého volání modelu, ruční oprava,
  přeindexování, smazání, záloha pravidly při chybě modelu; pravidla na benchmarkových směrnicích (číslo, garant, účinnost, rozsah, „ruší“).
- **Neověřeno** proti skutečnému Azure (AI Search, Azure OpenAI) ani na skutečných titulních stranách LP –
  prompt a pravidla je potřeba vyladit na reálných dokumentech (`python -m scripts.doc_meta <soubor> --mode llm --card`).

Záloha před změnou: `zaloha_2026-12-03_pred_metadata.tgz`. Podrobnosti: `rag-app/docs/TECHNICKY_PRUVODCE.md`, oddíl 3a.
